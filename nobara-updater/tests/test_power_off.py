"""Shut down instead of restarting when an offline update has finished or failed."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import nobara_sync, update_backend as backend, update_worker as worker
from nobara_updater.update_state import UpdateError, read_state, status_message, write_state

JOB = "a" * 32
POWEROFF = ["systemctl", "--no-block", "poweroff"]
SOFT = ["systemctl", "--no-block", "soft-reboot"]
REBOOT = ["systemctl", "--no-block", "reboot"]


class PowerOffFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "state"
        self.root.mkdir()
        self.addCleanup(patch.stopall)
        self.marker = self.base / "poweroff"
        self.commands = []
        self.refused = ()
        patch.object(backend, "POWER_OFF", self.marker).start()
        patch.object(backend.subprocess, "run", side_effect=self.systemctl).start()
        patch.object(backend, "run", side_effect=self.commands.append).start()
        patch.object(backend, "prepare_soft_return", return_value=True).start()
        self.policy = patch.object(backend, "policy", return_value=dict(soft_reboot=True, min_battery_percent=20)).start()
        self.consume = patch.object(backend, "consume_trial").start()
        self.trial = patch.object(backend, "trial_boot").start()
        patch.object(backend, "SPLASH").start()
        self.announce = patch.object(backend, "announce").start()

    def systemctl(self, command, **_options):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 1 if command[-1] in self.refused else 0, "", "")

    def restarts(self):
        return [c for c in self.commands if c[-1] in {"poweroff", "reboot", "soft-reboot"}]


class ChoiceTests(PowerOffFixture):
    def test_off_by_default_and_saved_with_the_prepared_update(self):
        write_state(self.root, dict(job=JOB), "scheduled")
        self.assertFalse(nobara_sync.result_message(read_state(self.root))["power_off"])
        self.assertNotIn("shuts down", status_message(read_state(self.root)))
        backend.set_power_off(True, self.root)
        state = read_state(self.root)
        self.assertEqual(state["status"], "scheduled")
        self.assertTrue(nobara_sync.result_message(state)["power_off"])
        self.assertIn("shuts down", status_message(state))
        backend.set_power_off(False, self.root)
        self.assertFalse(nobara_sync.result_message(read_state(self.root))["power_off"])

    def test_only_an_update_waiting_for_a_restart_accepts_it(self):
        for status, fields in (("idle", {}), ("complete", {"started": True}), ("installing", {"started": True}),
                               ("ready", {"execution": {"mode": "live"}}), ("ready", {"installer": True})):
            with self.subTest(status=status, fields=fields):
                write_state(self.root, dict(fields, job=JOB), status)
                with self.assertRaises(UpdateError):
                    backend.set_power_off(True, self.root)
                self.assertNotIn("power_off", read_state(self.root))

    def test_command_reports_the_saved_choice(self):
        state = dict(status="scheduled", power_off=True)
        output = io.StringIO()
        with patch.object(nobara_sync, "in_installer_root", return_value=False), \
             patch.object(nobara_sync, "worker_action", return_value=True) as action, \
             patch.object(nobara_sync, "read_status", return_value=state), redirect_stdout(output):
            self.assertTrue(nobara_sync.dispatch(nobara_sync.parse_args(["after-update", "shutdown"])))
        action.assert_called_once_with("after-shutdown", nobara_sync.LOG)
        self.assertTrue(json.loads(output.getvalue().split(" ", 1)[1])["power_off"])


class ExecuteTests(PowerOffFixture):
    def execute(self, **fields):
        trigger = self.base / "system-update"
        trigger.symlink_to(self.root)
        write_state(self.root, dict(fields, job=JOB, files={}, fingerprint="x"), "scheduled")
        with patch.object(backend, "TRIGGER", trigger), patch.object(backend, "low_battery", return_value=None), \
             patch.object(backend, "verify_files", side_effect=UpdateError("changed")):
            with self.assertRaises(UpdateError):
                backend.execute(self.root)

    def test_marker_exists_before_the_first_check_that_can_fail(self):
        self.execute(power_off=True)
        self.assertTrue(self.marker.exists())

    def test_default_removes_a_stale_marker(self):
        self.marker.touch()
        self.execute()
        self.assertFalse(self.marker.exists())


class LeaveTests(PowerOffFixture):
    def leave(self, restart="soft"):
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": True, "entry_id": "rec"},
                                    trial_entry="updated", restart=restart, power_off=True), "awaiting-boot")
        backend.leave_offline_mode(self.root)

    def test_success_shuts_down_and_keeps_the_updated_system_armed(self):
        self.marker.touch()
        for restart in ("soft", "reboot"):
            with self.subTest(restart=restart):
                self.commands.clear()
                self.leave(restart)
                self.assertEqual(self.commands, [POWEROFF])
                self.consume.assert_not_called()
                self.assertEqual(read_state(self.root)["status"], "awaiting-boot")

    def test_refused_shutdown_restarts_normally(self):
        self.marker.touch()
        self.refused = ("poweroff",)
        self.leave()
        self.assertEqual(self.commands, [POWEROFF, REBOOT])
        self.consume.assert_not_called()

    def test_without_the_marker_it_restarts(self):
        self.leave()
        self.assertEqual(self.restarts(), [SOFT])

    def test_nothing_installed_also_shuts_down(self):
        self.marker.touch()
        for status, fields in (("ready", {"postponed": "The battery is at 12%."}), ("failed", {"error": "changed"})):
            with self.subTest(status=status):
                self.commands.clear()
                write_state(self.root, dict(fields, job=JOB, recovery={"created": False}), status)
                if status == "ready":
                    backend.leave_offline_mode(self.root)
                else:
                    with patch.object(backend, "offline_boot", return_value=True), \
                         patch.object(backend, "TRIGGER", self.base / "none"):
                        self.assertFalse(backend.recover(self.root))
                self.assertEqual(self.restarts(), [POWEROFF])


class RecoveryTests(PowerOffFixture):
    def test_snapshot_is_selected_before_shutting_down(self):
        self.marker.touch()
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": True, "entry_id": "rec"}), "failed")
        with patch.object(backend, "stop_recovery_loop", return_value=False), \
             patch.object(backend, "select_recovery") as select:
            self.assertTrue(backend.recover(self.root))
        select.assert_called_once()
        self.assertIn("Shutting down", self.announce.call_args.args[0])
        # The guarded helper shuts down once the fallback is verified
        self.assertEqual(self.restarts(), [])

    def worker_recover(self):
        write_state(self.root, dict(job=JOB, started=True, recovery={"created": False}), "failed", error="scriptlet")
        real = backend.recover
        with patch.object(worker, "STATE_DIR", self.root), patch.object(worker.os, "geteuid", return_value=0), \
             patch.object(worker.os, "umask"), patch.object(worker, "RotatingFileHandler"), \
             patch.object(worker.logging, "basicConfig"), patch.object(worker, "attach_log"), \
             patch.object(worker, "read_state", side_effect=lambda *a: read_state(self.root)), \
             patch.object(worker, "record_failure") as record, \
             patch.object(backend, "recover", side_effect=lambda: real(self.root)), \
             patch.object(sys, "argv", ["worker", "recover"]), redirect_stderr(io.StringIO()):
            code = worker.main()
        record.assert_called_once()
        return code

    def test_failure_without_a_snapshot_shuts_down_after_recording_it(self):
        self.marker.touch()
        self.assertEqual(self.worker_recover(), 0)
        self.assertEqual(self.restarts(), [POWEROFF])
        self.assertEqual(read_state(self.root)["status"], "interrupted")

    def test_failure_without_a_snapshot_stays_at_the_emergency_shell_by_default(self):
        self.assertEqual(self.worker_recover(), 1)
        self.assertEqual(self.restarts(), [])


if __name__ == "__main__":
    unittest.main()
