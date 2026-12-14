"""Offline installation never starts on a nearly empty battery."""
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
from nobara_updater import update_backend as backend, update_power as power, update_report as report
from nobara_updater.update_state import UpdateError, read_state, status_message, write_state

JOB = "b" * 32


class SysfsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def supply(self, name, **values):
        path = self.base / name
        path.mkdir()
        for key, value in values.items():
            (path / key).write_text(str(value) + "\n")

    def test_discharging_laptop_battery_is_reported(self):
        self.supply("AC", type="Mains", online=0)
        self.supply("BAT0", type="Battery", scope="System", status="Discharging", capacity=12, present=1)
        self.assertEqual(power.battery_percent(self.base), 12)
        self.assertEqual(power.low_battery(20, self.base), 12)
        self.assertIsNone(power.low_battery(10, self.base))
        self.assertIsNone(power.low_battery(0, self.base))

    def test_external_power_or_charging_never_blocks(self):
        self.supply("BAT0", type="Battery", status="Discharging", capacity=5)
        self.supply("ADP1", type="Mains", online=1)
        self.assertIsNone(power.battery_percent(self.base))
        for status in ("Charging", "Full", "Not charging"):
            with self.subTest(status=status):
                (self.base / "ADP1/online").write_text("0\n")
                (self.base / "BAT0/status").write_text(status + "\n")
                self.assertIsNone(power.battery_percent(self.base))

    def test_desktops_and_peripheral_batteries_are_ignored(self):
        self.assertIsNone(power.battery_percent(self.base))
        self.supply("hidpp_battery_0", type="Battery", scope="Device", status="Discharging", capacity=3)
        self.supply("BAT1", type="Battery", status="Discharging", capacity=50, present=0)
        self.assertIsNone(power.battery_percent(self.base))
        self.assertIsNone(power.battery_percent(self.base / "missing"))

    def test_two_batteries_are_averaged(self):
        self.supply("BAT0", type="Battery", status="Discharging", capacity=10)
        self.supply("BAT1", type="Battery", status="Discharging", capacity=40)
        self.assertEqual(power.battery_percent(self.base), 25)


class PolicyTests(unittest.TestCase):
    def test_minimum_battery_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "offline.json"
            real = Path
            with patch.object(backend, "Path", side_effect=lambda value: path if value == "/etc/nobara-updater/offline.json" else real(value)):
                self.assertEqual(backend.policy()["min_battery_percent"], 20)
                for value in (0, 100, 35):
                    path.write_text(json.dumps({"min_battery_percent": value}))
                    self.assertEqual(backend.policy()["min_battery_percent"], value)
                for value in (-1, 101, True, "20", 20.5):
                    with self.subTest(value=value):
                        path.write_text(json.dumps({"min_battery_percent": value}))
                        with self.assertRaises(UpdateError):
                            backend.policy()


class PostponeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "state"
        self.root.mkdir()
        self.trigger = Path(temporary.name) / "system-update"
        self.trigger.symlink_to(self.root)
        self.addCleanup(patch.stopall)
        patch.object(backend, "TRIGGER", self.trigger).start()
        patch.object(backend, "policy", return_value=dict(min_battery_percent=20, soft_reboot=True)).start()
        self.low = patch.object(backend, "low_battery", return_value=12).start()
        self.verify = patch.object(backend, "verify_files").start()
        self.notice = patch.object(backend, "publish_postponed_notice").start()
        write_state(self.root, dict(job=JOB, files={}, fingerprint="x"), "scheduled")

    def test_low_battery_postpones_before_anything_changes(self):
        backend.execute(self.root)
        state = read_state(self.root)
        self.assertEqual(state["status"], "ready")
        self.assertIn("12%", state["postponed"])
        self.assertFalse(state.get("started"))
        # Without the trigger, a restart on battery cannot loop into offline mode
        self.assertFalse(self.trigger.is_symlink())
        self.verify.assert_not_called()
        self.notice.assert_called_once_with(JOB, state["postponed"])
        self.assertIn("not installed", status_message(state))

    def test_postponed_offline_mode_returns_to_the_desktop(self):
        backend.execute(self.root)
        with patch.object(backend, "return_unchanged") as unchanged, patch.object(backend, "run") as command:
            backend.leave_offline_mode(self.root)
        unchanged.assert_called_once_with(self.root)
        command.assert_not_called()

    def test_charged_battery_installs(self):
        self.low.return_value = None
        self.verify.side_effect = UpdateError("stop here")
        with self.assertRaises(UpdateError):
            backend.execute(self.root)
        self.verify.assert_called_once()
        self.notice.assert_not_called()

    def test_scheduling_clears_postponement_but_refuses_an_immediate_restart_on_battery(self):
        write_state(self.root, dict(job=JOB, files={}, postponed="old"), "ready")
        self.trigger.unlink()
        with patch.object(backend, "reconcile_pending"), patch.object(backend, "job_directory"), \
             patch.object(backend, "check_snapshot_swapfiles"), patch.object(backend, "check_offline_service"), \
             patch.object(backend, "clear_postponed_notice") as clear, \
             patch.object(backend, "restart_system") as restart, patch.object(backend.os, "sync"):
            with self.assertRaises(UpdateError) as raised:
                backend.schedule(self.root, reboot=True)
            self.assertIn("stays scheduled", str(raised.exception))
            restart.assert_not_called()
            self.assertEqual(read_state(self.root)["status"], "scheduled")
            self.assertIsNone(read_state(self.root)["postponed"])
            clear.assert_called_once()
            self.low.return_value = None
            backend.schedule(self.root, reboot=True)
            restart.assert_called_once_with(soft=True)


class NoticeTests(unittest.TestCase):
    def test_notice_round_trip(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(report, "REPORTS", Path(directory) / "reports"):
            self.assertIsNone(report.postponed_notice())
            report.publish_postponed_notice(JOB, "The battery is at 12%.")
            self.assertEqual(report.postponed_notice()["message"], "The battery is at 12%.")
            self.assertEqual((Path(directory) / "reports" / report.POSTPONED_NOTICE).stat().st_mode & 0o777, 0o644)
            report.clear_postponed_notice()
            self.assertIsNone(report.postponed_notice())


if __name__ == "__main__":
    unittest.main()
