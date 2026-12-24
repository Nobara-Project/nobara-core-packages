"""Automatic login after the soft reboot that ends offline mode."""
import json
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
from nobara_updater import update_autologin as autologin, update_backend as backend
from nobara_updater.update_state import write_state

JOB = "a" * 32


class AutologinTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        self.etc = self.root / "etc"
        self.system = self.root / "usr/plasmalogin.conf.d"
        self.dropins = self.etc / "plasmalogin.conf.d"
        for directory in (self.etc / "greetd", self.system, self.dropins, self.etc / "systemd/system"):
            directory.mkdir(parents=True)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.main = self.etc / "plasmalogin.conf"
        self.dropin = self.dropins / "zz-nobara-updater-autologin.conf"
        self.dm = self.etc / "systemd/system/display-manager.service"
        patch.multiple(autologin, PLM_CONFIG=self.main, PLM_CONFIG_DIRS=(self.system, self.dropins),
                       PLM_DROPIN=self.dropin, DISPLAY_MANAGER=self.dm, GREETD_CONFIGS=self.etc / "greetd",
                       GREETD_RUNFILE=str(self.run_dir / "greetd.run")).start()
        # Runfiles are only removed from /run; the test's directory stands in for it.
        real_runfiles = autologin.greetd_runfiles

        def runfiles():
            with patch.object(autologin, "Path", side_effect=lambda value: (
                    self.run_dir if value == "/run" else Path(value))):
                return real_runfiles()
        patch.object(autologin, "greetd_runfiles", side_effect=runfiles).start()

    def use(self, unit):
        target = self.root / unit
        target.touch()
        self.dm.symlink_to(target)

    def test_greetd_runfile_is_removed_so_its_initial_session_runs(self):
        self.use("tessel-login.service")
        runfile = self.run_dir / "tessel-login.run"
        runfile.touch()
        (self.etc / "greetd/tessel-config.toml").write_text(
            '[general]\nrunfile = "%s"\n[initial_session]\nuser = "a"\n' % runfile)
        self.assertTrue(autologin.prepare_soft_return())
        self.assertFalse(runfile.exists())

    def test_greetd_never_removes_files_outside_run(self):
        outside = self.root / "keep.run"
        outside.touch()
        (self.etc / "greetd/config.toml").write_text('[general]\nrunfile = "%s"\n' % outside)
        autologin.prepare_soft_return()
        self.assertTrue(outside.exists())

    def test_plasma_login_autologin_gets_a_temporary_relogin(self):
        self.use("plasmalogin.service")
        self.main.write_text("[Autologin]\nUser=gamer\nSession=plasma\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertIn("[Autologin]\nRelogin=true\n", self.dropin.read_text())
        self.assertEqual(self.dropin.stat().st_mode & 0o777, 0o644)

    def test_user_from_a_dropin_counts_and_existing_relogin_needs_nothing(self):
        self.use("plasmalogin.service")
        (self.dropins / "kde_settings.conf").write_text("[Autologin]\nUser=gamer\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertTrue(self.dropin.exists())
        self.dropin.unlink()
        (self.system / "steamos.conf").write_text("[Autologin]\nRelogin=true\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertFalse(self.dropin.exists())

    def test_no_autologin_writes_nothing(self):
        self.use("plasmalogin.service")
        self.main.write_text("[General]\nNumlock=on\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertFalse(self.dropin.exists())

    def test_relogin_false_in_the_main_file_needs_a_real_restart(self):
        # The main file outranks every drop-in
        self.use("plasmalogin.service")
        self.main.write_text("[Autologin]\nRelogin=false\nUser=gamer\n")
        self.assertFalse(autologin.prepare_soft_return())
        self.assertFalse(self.dropin.exists())

    def test_seat_groups(self):
        self.use("plasmalogin.service")
        self.main.write_text("[Autologin][seat0]\nUser=gamer\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertEqual(self.dropin.read_text().count("Relogin=true"), 1)
        self.assertIn("[Autologin]\nRelogin=true", self.dropin.read_text())
        self.main.write_text("[Autologin][seat0]\nUser=gamer\nRelogin=false\n")
        self.assertFalse(autologin.prepare_soft_return())
        (self.dropins / "seat.conf").write_text("[Autologin][seat0]\nRelogin=false\n")
        self.main.write_text("[Autologin][seat0]\nUser=gamer\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertIn("[Autologin][seat0]\nRelogin=true", self.dropin.read_text())

    def test_other_display_managers_are_left_alone(self):
        self.use("gdm.service")
        self.main.write_text("[Autologin]\nUser=gamer\n")
        self.assertTrue(autologin.prepare_soft_return())
        self.assertFalse(self.dropin.exists())

    def test_restore_waits_for_a_seat_session_then_removes_the_dropin(self):
        self.dropin.write_text("[Autologin]\nRelogin=true\n")
        replies = iter([[{"seat": None, "class": "manager"}, {"seat": "seat0", "class": "greeter"}],
                        [{"seat": "seat0", "class": "user"}]])
        sleeps = []

        def loginctl(command, **_options):
            self.assertTrue(self.dropin.exists())
            return subprocess.CompletedProcess(command, 0, json.dumps(next(replies)), "")
        with patch.object(autologin.subprocess, "run", side_effect=loginctl):
            autologin.restore_autologin(sleep=sleeps.append)
        self.assertEqual(len(sleeps), 1)
        self.assertFalse(self.dropin.exists())

    def test_restore_gives_up_waiting(self):
        self.dropin.write_text("[Autologin]\nRelogin=true\n")
        now = [0.0]
        with patch.object(autologin.subprocess, "run", side_effect=OSError("no loginctl")):
            autologin.restore_autologin(wait=10, clock=lambda: now[0],
                                        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        self.assertFalse(self.dropin.exists())


class LeaveOfflineAutologinTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        self.commands = []
        patch.object(backend.subprocess, "run",
                     side_effect=lambda command, **_: (self.commands.append(command),
                                                       subprocess.CompletedProcess(command, 0))[1]).start()
        patch.object(backend, "run", side_effect=self.commands.append).start()
        self.consume = patch.object(backend, "consume_trial").start()
        self.trial = patch.object(backend, "trial_boot").start()
        self.prepare = patch.object(backend, "prepare_soft_return", return_value=True).start()
        marker = self.root / "offline-marker"
        patch.object(backend, "Path", side_effect=lambda value: marker if value == "/run/nobara-updater-offline"
                     else Path(value)).start()

    def leave(self):
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": True, "entry_id": "rec"},
                                    trial_entry="updated", restart="soft"), "awaiting-boot")
        backend.leave_offline_mode(self.root)

    def test_soft_return_prepares_autologin(self):
        self.leave()
        self.prepare.assert_called_once()
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "soft-reboot"])

    def test_autologin_that_needs_a_restart_keeps_the_trial_and_reboots(self):
        self.prepare.return_value = False
        self.leave()
        self.consume.assert_not_called()
        self.assertEqual(self.commands, [["systemctl", "--no-block", "reboot"]])

    def test_unchanged_failure_also_restarts_for_autologin(self):
        self.prepare.return_value = False
        with patch.object(backend, "policy", return_value=dict(soft_reboot=True)):
            backend.return_unchanged(self.root)
        self.assertNotIn(["systemctl", "--no-block", "soft-reboot"], self.commands)
        self.assertEqual(self.commands[-1], ["systemctl", "--no-block", "reboot"])


class AutologinUnitTests(unittest.TestCase):
    def test_unit_runs_only_while_the_dropin_exists(self):
        unit = (SOURCE.parent / "data/nobara-updater-autologin.service").read_text()
        self.assertIn("ConditionPathExists=" + str(autologin.PLM_DROPIN), unit)
        self.assertIn("After=display-manager.service", unit)
        self.assertIn("autologin-restore", unit)
        self.assertIn("graphical.target.wants/nobara-updater-autologin.service",
                      (SOURCE.parent / "Makefile").read_text())


if __name__ == "__main__":
    unittest.main()
