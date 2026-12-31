#!/usr/bin/python3
"""Root-only service entry point. The frozen copy survives self-updates."""
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
from pathlib import Path

if (Path(__file__).parent / "nobara_updater").is_dir():
    sys.path.insert(0, str(Path(__file__).parent))

from nobara_updater.update_state import PROXY_DIR, load_proxy_settings, STATE_DIR, TRIGGER, UpdateError, read_state, read_status, status_message, write_state, read_request
from nobara_updater import update_backend as backend
from nobara_updater.update_report import attach_log, capture_system_journal, record_failure, record_service_failure


# Removed Codec Wizard actions. An older updater's prepare service can
# upgrade itself to this version and then re-run the new worker with them.
LEGACY_ACTIONS = {"prepare-codecs": "prepare", "installer-codecs": "installer-update"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "refresh-pending", "schedule", "reboot", "cancel", "retry", "retry-recovery", "confirm-update", "abandon-recovery", "clean-cache", "execute", "finalize", "execute-live", "live-finalize", "recover", "confirm", "confirm-stopped", "offline-stopped", "restart", "status", "foreign-trigger", "own-trigger", "installer-update", "installer-finalize", "autologin-restore", "after-shutdown", "after-restart", *LEGACY_ACTIONS])
    parser.add_argument("--early-upgrade-complete", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--request", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.action = LEGACY_ACTIONS.get(args.action, args.action)
    if args.request and args.action != "prepare":
        parser.error("Package selection is only supported for preparation.")
    if os.geteuid() != 0:
        parser.error("This worker must run as root.")
    if args.action.startswith("installer-") and not backend.in_installer_root():
        parser.error("Installer actions require an actual chroot target.")
    if args.action.startswith("installer-"):
        # Also inherited by RPM scriptlets. Service configuration belongs to
        # the target filesystem, never to the live ISO's service manager.
        os.environ["SYSTEMD_OFFLINE"] = "1"
    if args.action in {"foreign-trigger", "own-trigger"}:
        owned = TRIGGER.is_symlink() and TRIGGER.resolve() == STATE_DIR.resolve()
        if args.action == "own-trigger":
            return 0 if owned else 1
        return 1 if owned or Path("/run/nobara-updater-offline").exists() else 0
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), RotatingFileHandler(STATE_DIR / "update.log", maxBytes=10 * 1024**2, backupCount=3)])
    if args.action == "status":
        print(json.dumps(read_status()))
        return 0
    if args.action == "autologin-restore":
        from nobara_updater.update_autologin import restore_autologin
        restore_autologin()
        return 0
    if args.action == "restart":
        # Offline mode must always end: any failure here falls back to a
        # normal restart (the unit also does so if this worker cannot run).
        try:
            backend.leave_offline_mode()
        except Exception:
            logging.exception("Could not leave offline mode normally; restarting.")
            return 1
        return 0
    if args.action in {"confirm-stopped", "offline-stopped"}:
        # systemd sets these for ExecStopPost, even if the main worker could
        # not run its exception handler. This hook must never block recovery
        # with a second failure or change the saved installation state.
        try:
            record_service_failure(read_state(), "confirm" if args.action == "confirm-stopped" else "execute",
                                   os.environ.get("SERVICE_RESULT", ""), os.environ.get("EXIT_CODE", ""),
                                   os.environ.get("EXIT_STATUS", ""))
        except Exception:
            logging.exception("Could not inspect stopped update service.")
        return 0
    if args.action == "confirm" and backend.offline_boot():
        # Another unit can pull multi-user.target, and with it this service,
        # into the offline update boot. Confirming there fails on the update
        # lock, and OnFailure recovery then stops the installation and rolls
        # back (rpm-sources#711). The updated system confirms after restarting.
        logging.info("This boot is installing the offline update; startup is confirmed after it restarts.")
        return 0
    packages = None
    request_loaded = False
    try:
        packages = read_request(args.request) if args.request else None
        request_loaded = bool(args.request)
        if args.request and not args.early_upgrade_complete:
            # Each service consumes its own credentials before self-upgrade;
            # the replacement interpreter inherits the environment.
            proxies = load_proxy_settings(PROXY_DIR / (args.request + ".json"))
            if proxies:
                logging.info("Using proxy settings from nobara-sync: %s", ", ".join(proxies))
        if args.action in {"prepare", "installer-update"} and not args.early_upgrade_complete:
            backend.upgrade_early(installer=args.action.startswith("installer-"))
            # Run the newly installed worker and modules before planning or
            # freezing an engine. The service remains the owner of this PID.
            os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", "/usr/libexec/nobara-update-worker",
                                         args.action, "--early-upgrade-complete", *(["--request", args.request] if args.request else [])])
            return 0
        if args.action in {"finalize", "recover", "confirm"}:
            try:
                attach_log(read_state())
            except Exception:
                logging.exception("Could not attach the persistent update log.")
        if args.action == "confirm":
            try:
                state = read_state()
                if state.get("status") == "awaiting-boot" and state.get("started"):
                    capture_system_journal(state, "confirmation")
            except Exception:
                logging.warning("Could not inspect startup state for journal collection.", exc_info=True)
        if args.action == "installer-update":
            backend.install_in_target()
        elif args.action == "installer-finalize":
            backend.finalize(installer=True)
        elif args.action == "live-finalize":
            backend.finalize(live=True)
        elif args.action == "execute-live":
            backend.execute_live()
        elif args.action == "prepare" and packages:
            backend.prepare(packages=packages)
        elif args.action == "refresh-pending":
            backend.refresh_pending()
        elif args.action == "recover":
            if backend.recover():
                # The same durable guard handles this path and the fallback
                # used if Python cannot run. No-op recovery must not reboot.
                backend.run(["systemctl", "--no-block", "start", "nobara-updater-fallback-reboot.service"])
        elif args.action in {"schedule", "reboot"}:
            backend.schedule(reboot=args.action == "reboot")
        elif args.action in {"after-shutdown", "after-restart"}:
            backend.set_power_off(args.action == "after-shutdown")
        else:
            {"prepare": backend.prepare, "cancel": backend.cancel, "retry": backend.retry_failed,
             "retry-recovery": backend.retry_recovery, "confirm-update": backend.confirm_update,
             "abandon-recovery": backend.abandon_recovery,
             "clean-cache": backend.clean_update_cache, "execute": backend.execute,
             "finalize": backend.finalize, "confirm": backend.confirm_boot}[args.action]()
        if args.action == "finalize":
            # Save the offline boot's journal before the service reboots. Its
            # /var/log may disappear from view if the next boot rolls back.
            try:
                state = read_state()
                if state.get("status") == "awaiting-boot":
                    capture_system_journal(state, "installation")
            except Exception:
                logging.warning("Could not inspect finalized state for journal collection.", exc_info=True)
        return 0
    except Exception as error:
        if isinstance(error, UpdateError):
            logging.error("Update %s failed: %s", args.action, error)
        else:
            logging.exception("Update %s failed", args.action)
        if args.action in {"execute", "finalize", "recover", "confirm"}:
            record_failure(read_state(), args.action, error)
        elif args.action == "prepare":
            state = read_state()
            # A rejected concurrent request must not report another job as a
            # failure; prepare records FAILED while holding the update lock.
            if state.get("status") == "failed" and (not state.get("started") or state.get("early_upgrade")) and state.get("error") == str(error):
                record_failure(state, "prepare", error)
        # Never replace another service's state on an ordinary client error
        # (for example scheduling while preparation still holds the lock).
        # Live actions record their failures while still holding the lock;
        # a rejected concurrent invocation must not overwrite their state.
        if args.action in {"execute", "finalize", "confirm", "installer-update", "installer-finalize"}:
            state = read_state()
            write_state(STATE_DIR, state, "failed", error=str(error))
        print(str(error), file=sys.stderr)
        if args.action == "recover" and isinstance(error, backend.NoRollbackError) and backend.power_off_requested():
            # The failure is recorded and the next start is a normal one. Do
            # not wait at the emergency shell that a failed unit would open.
            return 0 if backend.power_off() else 1
        if args.action == "confirm" and not state.get("recovery", {}).get("created"):
            # There is no recovery system to select. Preserve FAILED and its
            # report, but let an otherwise bootable desktop show the notice.
            return 0
        return 1
    finally:
        # A successful execv replaces this interpreter without running this
        # block, preserving input for the fresh worker. That worker removes
        # it on completion even if its frontend has disconnected.
        if request_loaded:
            try:
                (STATE_DIR / "requests" / (args.request + ".json")).unlink(missing_ok=True)
                (PROXY_DIR / (args.request + ".json")).unlink(missing_ok=True)
            except OSError:
                logging.warning("Could not remove completed update request %s.", args.request)



if __name__ == "__main__":
    sys.exit(main())
