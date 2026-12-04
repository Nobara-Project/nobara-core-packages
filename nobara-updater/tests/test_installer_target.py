"""Installer-target and media repository regression coverage."""
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_state as state, update_plan as planner

class MediaRepositoryTests(unittest.TestCase):
    def test_disabled_media_repository_is_enabled_for_the_default_codecs(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                base = Mock()
                repo = Mock()
                repo.get_id.return_value = "nobara-pikaos-additional"
                repo.get_config.return_value.get_baseurl_option.return_value.get_value.return_value = []
                option = repo.get_config.return_value.get_enabled_option.return_value
                option.get_value.return_value = enabled
                with patch.object(planner.base_api, "Base", return_value=base), \
                     patch.object(planner, "collect_package_origins", return_value=[]), \
                     patch.object(planner.rpm_api, "PackageQuery", return_value=MagicMock()), \
                     patch.object(planner.repo_api, "RepoQuery", return_value=[repo]), \
                     patch.object(planner.subprocess, "run", return_value=Mock(stdout="")):
                    result = planner.configure_base(Path("/unused-test-job"), "44")
                self.assertEqual(result.nobara_enable_media, not enabled)
                if enabled:
                    option.set.assert_not_called()
                else:
                    option.set.assert_called_once_with(True)

    def test_media_repository_hook_saves_the_enabled_setting(self):
        # "enable-codecs" is the same hook in jobs prepared for the removed Codec Wizard.
        for hook in ("enable-media-repository", "enable-codecs"):
            with self.subTest(hook=hook), patch.object(backend, "run") as run:
                backend.apply_hooks([hook])
            run.assert_called_once_with(["dnf5", "config-manager", "setopt", "nobara-pikaos-additional.enabled=1"])


class InstallerTargetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.job = self.root / "jobs" / ("a" * 32)
        self.job.mkdir(parents=True)
        (self.job / "transaction.json").write_text("{}")
        self.ready = dict(job="a" * 32, installer=True, started=False, fingerprint="fixture", target_release="44",
                          files={"transaction.json": state.file_digest(self.job / "transaction.json")},
                          migrations={"hooks": []}, packages=[])
        state.write_state(self.root, dict(self.ready), "ready")
        self.addCleanup(patch.stopall)
        patch.object(backend, "TRIGGER", self.root / "system-update").start()
        patch.object(backend, "in_installer_root", return_value=True).start()
        patch.object(backend, "rpm_fingerprint", return_value="fixture").start()
        patch.object(backend, "check_installed_system").start()

    def test_target_install_replays_once_then_reexecs_validation_without_services_or_snapshot(self):
        with patch.object(backend, "prepare") as prepare, patch.object(backend, "run") as run, \
             patch.object(backend, "create_recovery") as snapshot, patch.object(backend, "announce") as announce, \
             patch.object(backend.os, "execv") as execute:
            backend.install_in_target(self.root)
        prepare.assert_called_once_with(self.root, installer=True)
        self.assertEqual(run.call_count, 1)
        self.assertIn("replay", run.call_args.args[0])
        snapshot.assert_not_called()
        announce.assert_not_called()
        self.assertFalse((self.root / "system-update").exists())
        self.assertEqual(execute.call_args.args[1][-1], "installer-finalize")
        self.assertEqual(state.read_state(self.root)["status"], "validating")

    def test_target_install_failure_is_not_retried_and_keeps_started_marker(self):
        with patch.object(backend, "prepare"), \
             patch.object(backend, "run", side_effect=state.UpdateError("RPM failed")) as run, \
             patch.object(backend.os, "execv") as execute:
            with self.assertRaisesRegex(state.UpdateError, "RPM failed"):
                backend.install_in_target(self.root)
        self.assertEqual(run.call_count, 1)
        execute.assert_not_called()
        self.assertTrue(state.read_state(self.root)["started"])

    def test_desktop_root_cannot_use_installer_execution(self):
        with patch.object(backend, "in_installer_root", return_value=False), \
             patch.object(backend, "prepare") as prepare, patch.object(backend, "run") as run:
            with self.assertRaisesRegex(state.UpdateError, "actual chroot"):
                backend.install_in_target(self.root)
        prepare.assert_not_called()
        run.assert_not_called()

    def test_installer_jobs_cannot_be_scheduled_for_desktop_replay(self):
        with self.assertRaisesRegex(state.UpdateError, "installer transaction"):
            backend.schedule(self.root)
        self.assertFalse((self.root / "system-update").exists())

    def test_target_validation_returns_to_installer_and_allows_a_second_update_command(self):
        state.write_state(self.root, dict(self.ready), "validating", started=True)
        with patch.object(backend, "run") as run, patch.object(backend, "apply_hooks"), \
             patch.object(backend, "validate_boot", return_value=[]), patch.object(backend, "os_release", return_value="44"), \
             patch.object(backend, "announce") as announce, patch.object(backend, "SPLASH") as splash:
            backend.finalize(self.root, installer=True)
        self.assertEqual(state.read_state(self.root)["status"], "installer-complete")
        announce.assert_not_called()
        splash.start.assert_not_called()
        self.assertEqual([call.args[0] for call in run.call_args_list], [["dnf5", "--disable-repo=*", "check", "--dependencies", "--duplicates"]])
        # A later installer update must not be blocked by a pending desktop
        # reboot or the first installer's started marker.
        with patch.object(planner, "prepare_transaction", return_value={"empty": True}), \
             patch.object(backend, "probe_recovery") as probe:
            with patch.object(backend, "replay") as replay:
                backend.install_in_target(self.root)
        replay.assert_not_called()
        self.assertEqual(state.read_state(self.root)["status"], "installer-complete")
        self.assertEqual(state.read_state(self.root)["target_release"], "44")
        probe.assert_not_called()

    def test_service_enable_hooks_write_target_files_without_contacting_pid_one(self):
        with patch.object(backend, "run") as run:
            backend.apply_hooks(["enable-falcond"])
        run.assert_called_once_with(["systemctl", "--root=/", "enable", "falcond.service"])

    def test_plymouth_payload_repair_rebuilds_boot_images_during_finalization(self):
        ready = dict(self.ready, migrations={"hooks": ["plymouth-rebuild"]})
        state.write_state(self.root, ready, "validating", started=True)
        with patch.object(backend, "run"), patch.object(backend, "os_release", return_value="44"), \
             patch.object(backend, "validate_boot", return_value=[]) as validate:
            backend.finalize(self.root, installer=True)
        validate.assert_called_once_with([], rebuild_all=True, preserved_kernels=[])

    def test_chroot_detection_uses_explicit_probe_and_rejects_probe_errors(self):
        with patch.object(state.subprocess, "run", return_value=Mock(returncode=0, stderr="")) as run:
            self.assertTrue(state.in_installer_root())
            run.assert_called_once_with(["systemd-detect-virt", "--chroot"], capture_output=True, text=True)
        with patch.object(state.subprocess, "run", return_value=Mock(returncode=1, stderr="")):
            self.assertFalse(state.in_installer_root())
        with patch.object(state.subprocess, "run", return_value=Mock(returncode=2, stderr="probe failed")):
            with self.assertRaises(state.UpdateError):
                state.in_installer_root()


if __name__ == "__main__":
    unittest.main()
