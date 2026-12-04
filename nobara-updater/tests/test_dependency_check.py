"""A dependency check killed by a signal is retried once (issue #164)."""
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_state as state

CHECK = ["dnf5", "--disable-repo=*", "check", "--dependencies", "--duplicates"]


def failure(code):
    error = state.UpdateError(f"dnf5 failed with exit code {code}:")
    error.returncode = code
    return error


class DependencyCheckTests(unittest.TestCase):
    def setUp(self):
        self.crash = patch.object(backend, "log_crash").start()
        self.addCleanup(patch.stopall)

    def test_a_crashed_check_is_run_again_and_its_crash_logged(self):
        with patch.object(backend, "run", side_effect=[failure(-11), None]) as run:
            backend.check_installed_packages()
        self.assertEqual([call.args[0] for call in run.call_args_list], [CHECK, CHECK])
        self.crash.assert_called_once_with("dnf5")

    def test_a_second_crash_still_fails(self):
        with patch.object(backend, "run", side_effect=[failure(-11), failure(-11)]), \
             self.assertRaises(state.UpdateError):
            backend.check_installed_packages()

    def test_reported_dependency_problems_are_not_retried(self):
        with patch.object(backend, "run", side_effect=failure(1)) as run, self.assertRaises(state.UpdateError):
            backend.check_installed_packages()
        run.assert_called_once()
        self.crash.assert_not_called()

    def test_run_records_the_exit_code(self):
        with self.assertRaises(state.UpdateError) as caught:
            backend.run([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"])
        self.assertEqual(caught.exception.returncode, -11)


class CrashReportTests(unittest.TestCase):
    def test_crash_report_is_logged_without_contacting_debuginfod(self):
        result = subprocess.CompletedProcess([], 0, "Signal: 11 (SEGV)\nStack trace ...", "")
        with patch.object(backend.shutil, "which", return_value="/usr/bin/coredumpctl"), \
             patch.object(backend.subprocess, "run", return_value=result) as run, \
             self.assertLogs(backend.LOG, "INFO") as logs:
            backend.log_crash("dnf5")
        self.assertEqual(run.call_args.args[0], ["coredumpctl", "--no-pager", "-1", "info", "/usr/bin/dnf5"])
        self.assertEqual(run.call_args.kwargs["env"]["DEBUGINFOD_URLS"], "")
        self.assertIn("Signal: 11", "\n".join(logs.output))

    def test_a_missing_or_failing_coredumpctl_is_harmless(self):
        with patch.object(backend.shutil, "which", return_value=None):
            backend.log_crash("dnf5")
        with patch.object(backend.shutil, "which", return_value="/usr/bin/coredumpctl"), \
             patch.object(backend.subprocess, "run", side_effect=subprocess.TimeoutExpired("coredumpctl", 60)):
            backend.log_crash("dnf5")


if __name__ == "__main__":
    unittest.main()
