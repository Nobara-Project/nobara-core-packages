"""Soft reboots into and out of offline mode, and when a real restart is needed."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_boot as boot, update_recovery as recovery
from nobara_updater import nobara_sync, update_state
from nobara_updater.update_state import UpdateError, read_state, write_state

JOB = "a" * 32
RUNNING = "7.3.8-201.nobara.fc44.x86_64"
NEW = "7.3.9-201.nobara.fc44.x86_64"
POLICY = dict(require_recovery=False, require_offline_recovery=False, prepare_attempts=3, live_updates=True,
              soft_reboot=True)


def done(command, code=0):
    return subprocess.CompletedProcess(command, code)


class RealRebootReasonTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(backend, "module_tree_digest", return_value="same").start()
        self.policy = patch.object(backend, "policy", return_value=dict(POLICY)).start()
        self.state = dict(booted_kernel=RUNNING, booted_modules="same", source_release="44", target_release="44",
                          migrations={"hooks": []}, boot_selection={"kernel": RUNNING},
                          packages=[dict(name="firefox", action="Upgrade", nevra="firefox-150-1.x86_64")])

    def reasons(self, **changes):
        return backend.real_reboot_reasons(dict(self.state, **changes), running=RUNNING)

    def test_unchanged_kernel_and_modules_return_with_a_soft_reboot(self):
        self.assertEqual(self.reasons(), [])

    def test_each_change_the_running_kernel_cannot_take_needs_a_restart(self):
        cases = {
            "boot_selection": {"kernel": NEW},
            "booted_kernel": "6.18.66-201.lts.nobara.fc44.x86_64",
            "booted_modules": None,
            "target_release": "45",
            "migrations": {"hooks": ["plasma-login"]},
            "packages": [dict(name="nvidia-driver-libs", action="Upgrade", nevra="x")],
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertTrue(self.reasons(**{key: value}))
        for name in ("kmod-xone-signed", "akmod-nvidia", "dkms", "dkms-openrazer", "microcode_ctl", "amd-ucode-firmware"):
            with self.subTest(name=name):
                self.assertTrue(self.reasons(packages=[dict(name=name, action="Upgrade", nevra="x")]))

    def test_changed_module_tree_needs_a_restart(self):
        backend.module_tree_digest.return_value = "rebuilt by dkms"
        self.assertIn(f"Kernel modules for {RUNNING} changed", self.reasons())

    def test_a_new_kernel_without_a_recorded_selection_needs_a_restart(self):
        with patch.object(backend, "newest_updated_kernel", return_value=NEW):
            self.assertTrue(self.reasons(boot_selection={}))

    def test_reason_changes_alone_do_not_count_as_driver_packages(self):
        self.assertEqual(self.reasons(packages=[dict(name="kmod-xone-signed", action="Reason Change", nevra="x")]), [])

    def test_policy_can_disable_soft_reboots(self):
        self.policy.return_value = dict(POLICY, soft_reboot=False)
        self.assertTrue(self.reasons())


class LeaveOfflineModeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        self.commands = []
        self.soft_code = 0
        patch.object(backend.subprocess, "run", side_effect=self.systemctl).start()
        patch.object(backend, "run", side_effect=lambda command: self.commands.append(command)).start()
        self.consume = patch.object(backend, "consume_trial").start()
        self.trial = patch.object(backend, "trial_boot").start()
        patch.object(backend, "prepare_soft_return", return_value=True).start()
        self.marker = self.root / "offline-marker"
        self.marker.touch()
        patch.object(backend, "Path", side_effect=lambda value: self.marker if value == "/run/nobara-updater-offline"
                     else Path(value)).start()

    def systemctl(self, command, **_options):
        self.commands.append(command)
        return done(command, self.soft_code if "soft-reboot" in command else 0)

    def leave(self, restart, status="awaiting-boot"):
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": True, "entry_id": "rec"},
                                    trial_entry="updated", restart=restart), status)
        backend.leave_offline_mode(self.root)

    def test_soft_return_consumes_the_trial_and_clears_offline_only_state(self):
        self.leave("soft")
        self.consume.assert_called_once()
        self.assertIn(["systemctl", "unmask", "--runtime", "ctrl-alt-del.target", "packagekit.service"], self.commands)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "soft-reboot"])
        self.assertTrue(read_state(self.root)["soft_returned"])
        self.trial.assert_not_called()

    def test_kernel_or_driver_changes_restart_normally(self):
        self.leave("reboot")
        self.consume.assert_not_called()
        self.assertEqual(self.commands, [["systemctl", "--no-block", "reboot"]])
        self.assertTrue(self.marker.exists())

    def test_unexpected_state_restarts_normally(self):
        self.leave("soft", status="failed")
        self.assertEqual(self.commands, [["systemctl", "--no-block", "reboot"]])

    def test_refused_soft_reboot_rearms_the_trial_and_restarts(self):
        self.soft_code = 1
        self.leave("soft")
        self.trial.assert_called_once_with({"created": True, "entry_id": "rec"}, "updated")
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "reboot"])

    def test_failed_preparation_for_a_soft_reboot_restarts_through_grub(self):
        self.consume.side_effect = UpdateError("grubenv is read-only")
        self.leave("soft")
        self.trial.assert_called_once()
        self.assertNotIn(["systemctl", "--no-block", "soft-reboot"], self.commands)
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "reboot"])

    def test_restart_happens_even_if_the_trial_cannot_be_rearmed(self):
        self.soft_code = 1
        self.trial.side_effect = UpdateError("grubenv is read-only")
        self.leave("soft")
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "reboot"])


class UnchangedFailureTests(unittest.TestCase):
    """A failure before installation must not leave the machine in offline mode."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        self.commands = []
        self.soft_code = 0
        self.target = "activating"
        patch.object(backend.subprocess, "run", side_effect=self.systemctl).start()
        patch.object(backend, "run", side_effect=lambda command: self.commands.append(command)).start()
        self.policy = patch.object(backend, "policy", return_value=dict(POLICY)).start()
        self.marker = self.root / "offline-marker"
        patch.object(backend, "Path", side_effect=lambda value: self.marker if value == "/run/nobara-updater-offline"
                     else Path(value)).start()
        patch.object(backend, "TRIGGER", self.root / "no-trigger").start()
        self.select = patch.object(backend, "select_recovery").start()
        patch.object(backend, "prepare_soft_return", return_value=True).start()
        write_state(self.root, dict(job=JOB, recovery={"created": False}), "failed",
                    error="Installed packages changed after preparation. Prepare the update again.")

    def systemctl(self, command, **_options):
        self.commands.append(command)
        if command[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(command, 0, self.target + "\n", "")
        return done(command, self.soft_code if "soft-reboot" in command else 0)

    def test_offline_mode_returns_to_the_desktop_with_a_soft_reboot(self):
        self.marker.touch()
        self.assertFalse(backend.recover(self.root))
        self.assertIn(["systemctl", "unmask", "--runtime", "ctrl-alt-del.target", "packagekit.service"], self.commands)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "soft-reboot"])
        self.assertEqual(read_state(self.root)["status"], "failed")
        self.select.assert_not_called()

    def test_failure_before_the_offline_marker_is_detected_from_the_target(self):
        # verify_files fails before execute() creates the marker
        self.assertFalse(backend.recover(self.root))
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "soft-reboot"])

    def test_refused_or_disabled_soft_reboot_restarts_normally(self):
        for soft_code, soft_reboot in ((1, True), (0, False)):
            with self.subTest(soft_code=soft_code, soft_reboot=soft_reboot):
                self.commands.clear()
                self.soft_code = soft_code
                self.policy.return_value = dict(POLICY, soft_reboot=soft_reboot)
                backend.recover(self.root)
                self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "reboot"])

    def test_normal_boot_never_restarts(self):
        # The confirmation unit also triggers recovery on an ordinary boot
        self.target = "inactive"
        self.assertFalse(backend.recover(self.root))
        self.assertEqual([c for c in self.commands if c[:2] != ["systemctl", "show"]], [])

    def test_started_installation_still_selects_the_snapshot(self):
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": True, "entry_id": "rec"}), "failed")
        with patch.object(backend, "stop_recovery_loop", return_value=False), \
             patch.object(backend, "SPLASH"), patch.object(backend, "announce"):
            self.assertTrue(backend.recover(self.root))
        self.select.assert_called_once()
        self.assertNotIn(["systemctl", "--no-block", "soft-reboot"], self.commands)


class RestartSystemTests(unittest.TestCase):
    def test_soft_reboot_falls_back_to_reboot(self):
        commands = []
        with patch.object(backend.subprocess, "run", side_effect=lambda c, **_o: commands.append(c) or done(c, 1)), \
             patch.object(backend, "run", side_effect=commands.append):
            backend.restart_system(soft=True)
        self.assertEqual(commands, [["systemctl", "soft-reboot"], ["systemctl", "reboot"]])

    def test_disabled_soft_reboot_restarts_directly(self):
        commands = []
        with patch.object(backend, "run", side_effect=commands.append):
            backend.restart_system(soft=False)
        self.assertEqual(commands, [["systemctl", "reboot"]])


class SoftRebootPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "offline.json"

    def test_default_is_on_and_only_true_counts(self):
        self.assertTrue(update_state.soft_reboot_allowed(self.path))
        for text, expected in (('{"soft_reboot": false}', False), ('{"soft_reboot": "yes"}', False),
                               ('{"soft_reboot": true}', True), ("not json", False), ("[]", False)):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.assertEqual(update_state.soft_reboot_allowed(self.path), expected)

    def test_result_offers_a_soft_reboot_only_for_a_scheduled_update(self):
        with patch.object(nobara_sync, "soft_reboot_allowed", return_value=True), \
             patch.object(nobara_sync, "status_message", return_value=""):
            self.assertTrue(nobara_sync.result_message(dict(status="scheduled"))["soft_reboot"])
            for state in (dict(status="awaiting-boot"), dict(status="ready"),
                          dict(status="scheduled", recovery_retry_ready=True)):
                with self.subTest(state=state):
                    self.assertFalse(nobara_sync.result_message(state)["soft_reboot"])


class ModuleTreeDigestTests(unittest.TestCase):
    def test_digest_changes_when_modules_change(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(boot, "MODULES", Path(directory)):
            tree = Path(directory) / RUNNING / "extra"
            tree.mkdir(parents=True)
            module = tree / "nvidia.ko.xz"
            module.write_bytes(b"old")
            (Path(directory) / RUNNING / "build").symlink_to("/usr/src/kernels/" + RUNNING)
            first = boot.module_tree_digest(RUNNING)
            self.assertEqual(first, boot.module_tree_digest(RUNNING))
            module.write_bytes(b"rebuilt")
            os.utime(module, ns=(1, 1))
            self.assertNotEqual(first, boot.module_tree_digest(RUNNING))
            with self.assertRaises(UpdateError):
                boot.module_tree_digest("../etc")


class ConsumeTrialTests(unittest.TestCase):
    def test_trial_is_unset_and_fallback_must_stay_armed(self):
        commands = []
        with patch.object(recovery.subprocess, "run", side_effect=lambda c, **_o: commands.append(c)), \
             patch.object(recovery, "grub_environment", return_value={"nobara_fallback": "rec"}):
            recovery.consume_trial({"created": True, "entry_id": "rec"})
        self.assertEqual(commands[0][-3:], ["unset", "nobara_trial", "next_entry"])
        for environment in ({"nobara_fallback": "rec", "nobara_trial": "updated"}, {}):
            with self.subTest(environment=environment), \
                 patch.object(recovery.subprocess, "run"), \
                 patch.object(recovery, "grub_environment", return_value=environment), \
                 self.assertRaises(UpdateError):
                recovery.consume_trial({"created": True, "entry_id": "rec"})


class PlymouthSoftRebootTests(unittest.TestCase):
    def test_splash_units_are_reset_by_every_soft_reboot(self):
        root = SOURCE.parent
        dropin = (root / "data/nobara-plymouth-soft-reboot.conf").read_text()
        self.assertIn("Conflicts=systemd-soft-reboot.service", dropin)
        self.assertIn("Before=systemd-soft-reboot.service", dropin)
        makefile = (root / "Makefile").read_text()
        self.assertIn("PLYMOUTH_UNITS := plymouth-start.service plymouth-read-write.service", makefile)
        self.assertIn("data/nobara-plymouth-soft-reboot.conf $(SYSTEMD_DIR)/$(unit).d/", makefile)
        # The offline unit waits for the restarted splash before driving it
        self.assertIn("plymouth-start.service", (root / "data/nobara-updater-offline.service").read_text())


class OfflineUnitTests(unittest.TestCase):
    def test_offline_mode_always_ends_even_if_the_worker_fails(self):
        unit = (SOURCE.parent / "data/nobara-updater-offline.service").read_text()
        self.assertIn("ExecStartPost=-/bin/sh -c '/usr/libexec/nobara-update-worker restart || "
                      "{ [ ! -e /run/nobara-updater-poweroff ] || exec /usr/bin/systemctl --no-block poweroff; "
                      "exec /usr/bin/systemctl --no-block reboot; }'", unit)
        self.assertNotIn("ExecStartPost=/usr/bin/systemctl --no-block reboot", unit)


if __name__ == "__main__":
    unittest.main()
