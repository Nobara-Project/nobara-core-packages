"""Compatibility tests against dnf-app-center's CLI result consumers."""
import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(os.environ.get("NOBARA_APP_CENTER_SOURCE", str(Path(__file__).resolve().parents[2] / "dnf-app-center")))


def functions_from_file(filename, names, class_name=None):
    tree = ast.parse((ROOT / "appcenter" / filename).read_text())
    nodes = tree.body
    if class_name:
        nodes = next(n for n in nodes if isinstance(n, ast.ClassDef) and n.name == class_name).body
    selected = [n for n in nodes if isinstance(n, ast.FunctionDef) and n.name in names]
    future = ast.parse("from __future__ import annotations").body
    module = ast.Module(body=future + selected, type_ignores=[])
    namespace = dict(json=json, os=os, subprocess=subprocess, emit=lambda *a, **k: None,
                     _looks_like_dependency_conflict=lambda lines: False)
    output_module = ROOT / "appcenter/update_output.py"
    if output_module.is_file():
        spec = importlib.util.spec_from_file_location("appcenter_update_output_test", output_module)
        output_api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(output_api)
        namespace["update_output"] = output_api
    exec(compile(module, filename, "exec"), namespace)
    return namespace


@unittest.skipUnless((ROOT / "appcenter/privileged_helper.py").is_file(), "dnf-app-center checkout unavailable")
class FrontendContractTests(unittest.TestCase):
    def test_catalog_reload_does_not_reconfirm_updates_or_retained_results(self):
        ns = functions_from_file("ui.py", {"_load_succeeded"}, "MainWindow")
        ns["GLib"] = Mock()
        for action in ("system-update", "update", "install", "remove"):
            for status in ("queued", "running", "done", "failed"):
                with self.subTest(action=action, status=status):
                    ns["GLib"].reset_mock()
                    item = types.SimpleNamespace(action=action, status=status)
                    window = Mock(queue_items=[item], queue_worker_running=False)
                    ns["_load_succeeded"](window, Mock(), Mock(), [], [], "")
                    ns["GLib"].idle_add.assert_not_called()
                    self.assertEqual(window.queue_items, [item])

    def test_confirmation_ignores_already_authorized_actions_and_finished_rpm_installs(self):
        ns = functions_from_file("ui.py", {"_prompt_install"}, "MainWindow")
        ns.update(Adw=Mock(), _=lambda text: text)
        for action in ("system-update", "update", "install", "remove", "install-rpms"):
            statuses = ("running", "done", "failed") if action == "install-rpms" else ("queued", "running", "done", "failed")
            for status in statuses:
                with self.subTest(action=action, status=status):
                    window = Mock(queue_items=[types.SimpleNamespace(action=action, status=status)], queue_worker_running=False)
                    self.assertFalse(ns["_prompt_install"](window))
                    window._start_queue_worker.assert_not_called()
        ns["Adw"].MessageDialog.assert_not_called()

    def test_catalog_reload_only_prompts_for_waiting_local_rpm_files(self):
        ns = functions_from_file("ui.py", {"_load_succeeded"}, "MainWindow")
        ns["GLib"] = Mock()
        item = types.SimpleNamespace(action="install-rpms", status="queued")
        window = Mock(queue_items=[item], queue_worker_running=False)
        ns["_load_succeeded"](window, Mock(), Mock(), [], [], "")
        ns["GLib"].idle_add.assert_called_once_with(window._prompt_install)
        ns["GLib"].reset_mock()
        window.queue_worker_running = True
        ns["_load_succeeded"](window, Mock(), Mock(), [], [], "")
        ns["GLib"].idle_add.assert_not_called()

    def test_local_rpm_confirmation_counts_files_and_cancel_preserves_update_results(self):
        ns = functions_from_file("ui.py", {"_prompt_install"}, "MainWindow")
        ns.update(Adw=Mock(), _=lambda text: text)
        completed = types.SimpleNamespace(action="system-update", status="done")
        pending = types.SimpleNamespace(action="install-rpms", status="queued", file_paths=["one.rpm", "two.rpm"])
        window = Mock(queue_items=[completed, pending], queue_worker_running=False)
        ns["_prompt_install"](window)
        dialog = ns["Adw"].MessageDialog.return_value
        self.assertEqual(ns["Adw"].MessageDialog.call_args.kwargs["body"],
                         "You have 2 RPM file(s) ready. Do you want to install them?")
        dialog.present.assert_called_once()
        # Cancel only the files covered by this dialog, preserving both the
        # update result and anything queued while the dialog was open.
        newer = types.SimpleNamespace(action="install-rpms", status="queued", file_paths=["later.rpm"])
        window.queue_items.append(newer)
        response = dialog.connect.call_args.args[1]
        response(dialog, "cancel")
        self.assertEqual(window.queue_items, [completed, newer])
        window._start_queue_worker.assert_not_called()
        window._refresh_queue_page.assert_called_once()

    def test_privileged_helper_reports_staging_instead_of_completed_installation(self):
        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result", "_run_system_update"})
        self.assertIn("_nobara_update_result", ns, "Apply the dnf-app-center integration patch")
        result = dict(status="scheduled", message="Restart to install.", reboot_required=True)
        process = Mock(stdout=io.StringIO("NOBARA_UPDATE_RESULT " + json.dumps(result) + "\n"))
        process.wait.return_value = 0
        events = []
        ns["emit"] = lambda event, **fields: events.append(dict(event=event, **fields))
        with patch.object(subprocess, "Popen", return_value=process):
            self.assertEqual(ns["_run_system_update"](), (True, "Restart to install."))
        self.assertIn(dict(event="update-status", **result), events)
        self.assertFalse(any(e["event"] == "log" and "NOBARA_UPDATE_RESULT" in e["message"] for e in events))

    def test_direct_root_backend_uses_same_staging_result(self):
        ns = functions_from_file("dnf_backend.py", {"_run_nobara_sync_cli"}, "DnfBackend")
        result = dict(status="scheduled", message="Restart to install.", reboot_required=True)
        process = Mock(stdout=io.StringIO("NOBARA_UPDATE_RESULT " + json.dumps(result) + "\n"))
        process.wait.return_value = 0
        events = []
        with patch.object(subprocess, "Popen", return_value=process):
            self.assertEqual(ns["_run_nobara_sync_cli"](Mock(), event_cb=events.append), (True, "Restart to install."))
        self.assertTrue(any(event["event"] == "update-status" for event in events))
        self.assertFalse(any(e["event"] == "log" and "NOBARA_UPDATE_RESULT" in e["message"] for e in events))

    def test_nonzero_exit_remains_failure_even_with_a_success_marker(self):
        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result", "_run_system_update"})
        process = Mock(stdout=io.StringIO('NOBARA_UPDATE_RESULT {"message":"Ready","status":"scheduled"}\n'))
        process.wait.return_value = 1
        with patch.object(subprocess, "Popen", return_value=process):
            ok, message = ns["_run_system_update"]()
            self.assertFalse(ok)
            self.assertNotIn("NOBARA_UPDATE_RESULT", message)

    def test_malformed_marker_does_not_crash_older_cli_compatibility(self):
        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result"})
        self.assertEqual(ns["_nobara_update_result"](["NOBARA_UPDATE_RESULT []", "NOBARA_UPDATE_RESULT bad"]), {})

    def test_helper_reports_live_completion_without_reboot(self):
        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result", "_run_system_update"})
        result = dict(status="live-complete", message="Applications updated.", reboot_required=False)
        process = Mock(stdout=io.StringIO("NOBARA_UPDATE_RESULT " + json.dumps(result) + "\n"))
        process.wait.return_value = 0
        events = []
        ns["emit"] = lambda event, **fields: events.append(dict(event=event, **fields))
        with patch.object(subprocess, "Popen", return_value=process):
            self.assertEqual(ns["_run_system_update"](), (True, result["message"]))
        self.assertIn(dict(event="update-status", **result), events)

    def test_result_event_shows_restart_banner_only_when_required_without_relogging(self):
        ns = functions_from_file("ui.py", {"_handle_queue_event"}, "MainWindow")
        window = Mock()
        item = types.SimpleNamespace(action="system-update", display_name="System Update")
        for required in (True, False):
            window.reset_mock()
            payload = dict(event="update-status", reboot_required=required, message="Update result")
            ns["_handle_queue_event"](window, item, payload)
            window.update_banner.set_revealed.assert_called_once_with(required)
            window.update_banner.set_title.assert_called_once_with("Update result")
            window._append_queue_log.assert_not_called()
            self.assertEqual(item.update_result, payload)

    def test_identical_consecutive_completion_messages_are_not_repeated(self):
        ns = functions_from_file("ui.py", {"_append_queue_log"}, "MainWindow")
        window = types.SimpleNamespace(queue_log_full=[], queue_logs=[])
        for _ in range(2):
            ns["_append_queue_log"](window, "System Update: Restart to install.")
        self.assertEqual(window.queue_log_full, ["System Update: Restart to install."])
        self.assertEqual(window.queue_logs, window.queue_log_full)

    def test_log_event_never_shows_raw_status_metadata(self):
        ns = functions_from_file("ui.py", {"_handle_queue_event"}, "MainWindow")
        window = Mock()
        item = types.SimpleNamespace(action="system-update", display_name="System Update")
        message = 'NOBARA_UPDATE_RESULT {"status":"scheduled","message":"Restart to install.","reboot_required":true}'
        ns["_handle_queue_event"](window, item, dict(event="log", message=message))
        self.assertEqual(item.message, "Restart to install.")
        window._append_queue_log.assert_called_once_with("System Update: Restart to install.")

    def test_display_filters_metadata_in_prefixed_multiline_logs_without_losing_errors(self):
        ns = functions_from_file("ui.py", {"_append_queue_log"}, "MainWindow")
        window = types.SimpleNamespace(queue_log_full=[], queue_logs=[])
        message = ('System Update: Preparation succeeded\n'
                   '2026-10-02 INFO \x1b[32mNOBARA_UPDATE_RESULT {"message":"Restart to install."}\x1b[0m\n'
                   'Actual error: network unavailable')
        ns["_append_queue_log"](window, message)
        text = "\n".join(window.queue_log_full)
        self.assertNotIn("NOBARA_UPDATE_RESULT", text)
        self.assertNotIn('"message"', text)
        self.assertIn("Restart to install.", text)
        self.assertIn("Actual error: network unavailable", text)

    def test_prefixed_results_keep_restart_event_and_stay_out_of_helper_logs(self):
        result = dict(status="scheduled", message="Restart to install.", reboot_required=True, automatic_recovery=True)
        for prefix in ("  ", "2026-10-02 INFO ", "System Update: \x1b[32m"):
            for helper in (True, False):
                with self.subTest(prefix=prefix, helper=helper):
                    process = Mock(stdout=io.StringIO(prefix + "NOBARA_UPDATE_RESULT " + json.dumps(result) + "\x1b[0m\n"))
                    process.wait.return_value = 0
                    events = []
                    if helper:
                        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result", "_run_system_update"})
                        ns["emit"] = lambda event, **fields: events.append(dict(event=event, **fields))
                        run = lambda: ns["_run_system_update"]()
                    else:
                        ns = functions_from_file("dnf_backend.py", {"_run_nobara_sync_cli"}, "DnfBackend")
                        run = lambda: ns["_run_nobara_sync_cli"](Mock(), event_cb=events.append)
                    with patch.object(subprocess, "Popen", return_value=process):
                        self.assertEqual(run(), (True, "Restart to install."))
                    self.assertIn(dict(event="update-status", **result), events)
                    self.assertFalse(any(e["event"] == "log" and "NOBARA_UPDATE_RESULT" in e["message"] for e in events))

    def test_failed_helper_hides_prefixed_metadata_without_claiming_success(self):
        ns = functions_from_file("privileged_helper.py", {"_nobara_update_result", "_run_system_update"})
        process = Mock(stdout=io.StringIO('  NOBARA_UPDATE_RESULT {"message":"Restart to install."}\nReal failure\n'))
        process.wait.return_value = 1
        events = []
        ns["emit"] = lambda event, **fields: events.append(dict(event=event, **fields))
        with patch.object(subprocess, "Popen", return_value=process):
            self.assertEqual(ns["_run_system_update"](), (False, "Real failure"))
        self.assertFalse(any(e["event"] == "update-status" for e in events))

    def test_malformed_metadata_is_not_displayed_and_does_not_crash(self):
        ns = functions_from_file("ui.py", {"_append_queue_log"}, "MainWindow")
        window = types.SimpleNamespace(queue_log_full=[], queue_logs=[])
        for payload in ("[]", "bad", '{"message":23}'):
            ns["_append_queue_log"](window, "System Update: NOBARA_UPDATE_RESULT " + payload)
        self.assertEqual(window.queue_log_full, [])

    def test_system_update_completion_refreshes_the_separate_tray_checker(self):
        ns = functions_from_file("ui.py", {"_queue_item_finished"}, "MainWindow")
        ns.update(Gio=Mock(), GLib=Mock())
        window = Mock()
        item = types.SimpleNamespace(action="system-update", display_name="System Update")
        ns["_queue_item_finished"](window, item, True, "Applications updated.")
        call = ns["Gio"].bus_get_sync.return_value.call
        call.assert_called_once()
        self.assertEqual(call.call_args.args[3], "RefreshUpdates")

    def test_completion_summary_and_toast_use_only_the_human_status_message(self):
        ns = functions_from_file("ui.py", {"_queue_item_finished"}, "MainWindow")
        ns.update(Gio=Mock(), GLib=Mock())
        window = Mock()
        item = types.SimpleNamespace(action="system-update", display_name="System Update")
        message = 'NOBARA_UPDATE_RESULT {"message":"Restart to install.","reboot_required":true}'
        ns["_queue_item_finished"](window, item, True, message)
        self.assertEqual(item.message, "Restart to install.")
        window._append_queue_log.assert_called_once_with("System Update: Restart to install.")
        window._show_toast.assert_called_once_with("Restart to install.")

    def test_external_package_change_refreshes_tray_before_next_scheduled_check(self):
        ns = functions_from_file("updater_service.py", {"schedule"}, "Updater")
        ns.update(load_updater_settings=lambda: {"enabled": True},
                  updater_interval_seconds=lambda settings: 21600,
                  time=types.SimpleNamespace(monotonic=lambda: 101),
                  _rpmdb_signature=lambda: ("new-rpmdb",))
        updater = Mock(_last_check_monotonic=100, _last_rpmdb_signature=("old-rpmdb",))
        self.assertTrue(ns["schedule"](updater))
        updater.refresh_updates.assert_called_once_with(False)

    def test_disabling_checker_while_check_runs_cannot_restore_tray_icon(self):
        ns = functions_from_file("updater_service.py", {"_apply_update_count"}, "Updater")
        ns.update(load_updater_settings=lambda: {"enabled": False},
                  _notifications_allowed=lambda settings: True)
        updater = Mock()
        ns["_apply_update_count"](updater, 10)
        updater.indicator.set_updates.assert_called_once_with(0)
        updater.notification.send.assert_called_once_with(0)


@unittest.skipUnless((ROOT / "appcenter/ui.py").is_file(), "dnf-app-center checkout unavailable")
class FrontendRebootTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions_from_file("ui.py", {"_can_reboot", "_on_reboot_clicked", "_request_restart", "_reboot_finished",
                                               "_reboot_failed", "_refresh_queue_page", "_latest_system_update",
                                               "_can_choose_power_off", "_refresh_power_off_switch",
                                               "_on_power_off_state_set", "_power_off_saved"}, "MainWindow")
        self.gio = types.SimpleNamespace(Subprocess=Mock(), SubprocessFlags=types.SimpleNamespace(STDOUT_PIPE=1, STDERR_PIPE=2))
        self.ns.update(Gio=self.gio, GLib=types.SimpleNamespace(Error=RuntimeError), _=lambda text: text)
        self.item = types.SimpleNamespace(action="system-update", status="done", update_result={"reboot_required": True})
        self.window = types.SimpleNamespace(queue_items=[self.item], queue_worker_running=False,
                                            _reboot_in_progress=False, reboot_button=Mock(),
                                            _power_off_pending=False, _power_off_syncing=False,
                                            power_off_switch=Mock(), update_banner=Mock(), backend=Mock(),
                                            _show_info_popup=Mock(), _show_toast=Mock())
        for name in ("_can_reboot", "_on_reboot_clicked", "_request_restart", "_reboot_finished", "_reboot_failed", "_refresh_queue_page",
                     "_latest_system_update", "_can_choose_power_off", "_refresh_power_off_switch",
                     "_on_power_off_state_set", "_power_off_saved"):
            setattr(self.window, name, types.MethodType(self.ns[name], self.window))

    def test_only_successful_explicit_reboot_result_enables_idle_button(self):
        for status in ("queued", "running", "failed", "done"):
            for required in (True, False, None, "true"):
                for busy in (True, False):
                    with self.subTest(status=status, required=required, busy=busy):
                        self.item.status = status
                        self.item.update_result = {"reboot_required": required}
                        self.window.queue_worker_running = busy
                        self.window._refresh_queue_page()
                        self.window.reboot_button.set_sensitive.assert_called_with(status == "done" and required is True and not busy)
        self.window.queue_worker_running = False
        self.item.update_result = {"reboot_required": True}
        for action in ("install", "remove", "system-update"):
            pending = types.SimpleNamespace(action=action, status="queued", update_result={})
            self.window.queue_items.append(pending)
            self.assertFalse(self.window._can_reboot())
            pending.status = "running"
            self.assertFalse(self.window._can_reboot())
            pending.status = "failed"
            self.assertEqual(self.window._can_reboot(), action != "system-update")
            self.window.queue_items.pop()
        self.window.queue_items.clear()
        self.assertFalse(self.window._can_reboot())

    def test_click_requires_idle_queue_and_does_not_request_reboot_twice(self):
        self.window.queue_worker_running = True
        self.window._on_reboot_clicked(None)
        self.gio.Subprocess.new.assert_not_called()
        self.window.queue_worker_running = False
        self.window._on_reboot_clicked(None)
        self.gio.Subprocess.new.assert_called_once_with(["systemctl", "reboot"], 3)
        process = self.gio.Subprocess.new.return_value
        process.communicate_utf8_async.assert_called_once_with(None, None, self.window._reboot_finished, False)
        self.window.reboot_button.set_sensitive.assert_called_with(False)
        self.window._on_reboot_clicked(None)
        self.gio.Subprocess.new.assert_called_once()
        process.communicate_utf8_finish.return_value = (True, "", "")
        process.get_successful.return_value = True
        self.window._reboot_finished(process, Mock())
        self.assertFalse(self.window._can_reboot())
        self.window._show_info_popup.assert_not_called()

    def test_reboot_failures_report_error_and_allow_retry(self):
        for failure in ("spawn", "inhibited", "communication"):
            with self.subTest(failure=failure):
                self.gio.Subprocess.new.side_effect = RuntimeError("Cannot launch") if failure == "spawn" else None
                self.window._on_reboot_clicked(None)
                if failure != "spawn":
                    process = self.gio.Subprocess.new.return_value
                    process.communicate_utf8_finish.return_value = (True, "", "Reboot inhibited")
                    process.communicate_utf8_finish.side_effect = RuntimeError("Communication failed") if failure == "communication" else None
                    process.get_successful.return_value = False
                    self.window._reboot_finished(process, Mock())
                self.assertTrue(self.window._can_reboot())
                self.window.reboot_button.set_sensitive.assert_called_with(True)
                self.assertEqual(self.window._show_info_popup.call_args.args[0], "Unable to reboot")

    def finish(self, process, ok, stderr="", soft=False):
        process.communicate_utf8_finish.return_value = (True, "", stderr)
        process.communicate_utf8_finish.side_effect = None
        process.get_successful.return_value = ok
        self.window._reboot_finished(process, Mock(), soft)

    def test_shutdown_switch_is_off_and_only_offered_for_a_scheduled_update(self):
        for result, offered, active in (
                ({"reboot_required": True, "status": "scheduled", "power_off": False}, True, False),
                ({"reboot_required": True, "status": "scheduled", "power_off": True}, True, True),
                ({"reboot_required": True, "status": "scheduled"}, False, False),  # older nobara-updater
                ({"reboot_required": True, "status": "awaiting-boot", "power_off": True}, False, False)):
            with self.subTest(result=result):
                self.item.update_result = result
                self.window._refresh_queue_page()
                self.window.power_off_switch.set_sensitive.assert_called_with(offered)
                self.window.power_off_switch.set_state.assert_called_with(active)

    def test_shutdown_choice_is_saved_before_a_restart_is_possible(self):
        self.item.update_result = {"reboot_required": True, "status": "scheduled", "power_off": False}
        self.ns["threading"] = types.SimpleNamespace(
            Thread=lambda target, daemon: types.SimpleNamespace(start=target))
        self.ns["GLib"].idle_add = Mock()
        for ok in (False, True):
            with self.subTest(ok=ok):
                self.window.backend.set_update_power_off.return_value = (ok, "message")
                self.assertTrue(self.window._on_power_off_state_set(self.window.power_off_switch, True))
                self.window.backend.set_update_power_off.assert_called_with(True)
                self.assertFalse(self.window._can_reboot())
                callback, *arguments = self.ns["GLib"].idle_add.call_args.args
                callback(*arguments)
                self.assertTrue(self.window._can_reboot())
                self.assertIs(self.item.update_result["power_off"], ok)
                self.window.power_off_switch.set_state.assert_called_with(ok)

    def test_shutdown_choice_needs_a_confirming_result(self):
        api = functions_from_file("ui.py", set(), "MainWindow")["update_output"]
        good = "NOBARA_UPDATE_RESULT " + json.dumps(dict(message="Saved.", power_off=True))
        for code, output, expected in ((0, good, (True, "Saved.")), (1, "No prepared update.", (False, "No prepared update.")),
                                       (0, good.replace("true", "false"), (False, "Saved."))):
            with self.subTest(output=output), patch.object(
                    api.subprocess, "run", return_value=subprocess.CompletedProcess([], code, output + "\n", "")) as run:
                self.assertEqual(api.set_power_off(True), expected)
                self.assertEqual(run.call_args.args[0], ["nobara-sync", "after-update", "shutdown"])

    def test_soft_reboot_is_used_when_the_updater_allows_it(self):
        self.item.update_result = {"reboot_required": True, "soft_reboot": True}
        self.window._on_reboot_clicked(None)
        self.gio.Subprocess.new.assert_called_once_with(["systemctl", "soft-reboot"], 3)
        process = self.gio.Subprocess.new.return_value
        process.communicate_utf8_async.assert_called_once_with(None, None, self.window._reboot_finished, True)
        self.finish(process, True, soft=True)
        self.window._show_toast.assert_called_once_with("Restart requested.")

    def test_unsupported_soft_reboot_falls_back_to_a_normal_restart(self):
        self.item.update_result = {"reboot_required": True, "soft_reboot": True}
        self.window._on_reboot_clicked(None)
        process = self.gio.Subprocess.new.return_value
        self.finish(process, False, "Unknown command verb soft-reboot.", soft=True)
        self.assertEqual(self.gio.Subprocess.new.call_args_list[-1].args[0], ["systemctl", "reboot"])
        self.window._show_info_popup.assert_not_called()

    def test_cancelled_or_inhibited_soft_reboot_is_not_retried_as_a_restart(self):
        for message in ("Access denied", "Interactive authentication required.", "Operation inhibited by \"KDE\""):
            with self.subTest(message=message):
                self.gio.Subprocess.new.reset_mock()
                self.window._reboot_in_progress = False
                self.item.update_result = {"reboot_required": True, "soft_reboot": True}
                self.window._on_reboot_clicked(None)
                self.finish(self.gio.Subprocess.new.return_value, False, message, soft=True)
                self.gio.Subprocess.new.assert_called_once()
                self.assertEqual(self.window._show_info_popup.call_args.args[0], "Unable to reboot")


if __name__ == "__main__":
    unittest.main()
