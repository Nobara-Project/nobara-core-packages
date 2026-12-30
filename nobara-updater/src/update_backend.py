"""System-service orchestration for prepared Nobara updates."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path

from .update_boot import INBOUND, inbound_kernel_versions, refresh_rescue_image, newest_updated_kernel, pin_kernel, kernel_entry, synchronize_boot_root, installed_boot_kernels, reconcile_recovered_kernels, retire_abandoned_kernels, abandoned_kernel_versions, retire_unreachable_kernels, module_tree_digest, ensure_grub_kernel, validate_grub_initramfs, eac_kernel
from .update_power import low_battery
from .update_autologin import prepare_soft_return
from .update_recovery import create_recovery, ensure_recovery_bootloader, probe_recovery, select_recovery, prune_recovery, trial_boot, consume_trial, confirm_trial, grub_environment, check_recovery_space, check_snapshot_swapfiles, restore_recovery_entry
from .update_report import (arm_report, publish_recovery, publish_failure, resolve_notice, publish_dkms_notice,
                            publish_postponed_notice, clear_postponed_notice)
from .update_origins import annotate_failure
from .update_progress import OfflineProgress, PackageProgress
from .update_state import (ACTIVE, STATE_DIR, TRIGGER, BootSpaceError, RecoveryUnusableError, UpdateError, atomic_json, file_digest,
                           in_installer_root, os_release, package_selection, read_state, rpm_fingerprint, status_message, update_lock,
                           verify_files, write_state, installation_finished)

LOG = logging.getLogger(__name__)
SPLASH = OfflineProgress()
ENGINE_FILES = ("update_state.py", "update_migrations.py", "update_plan.py", "update_policy.py", "update_boot.py", "update_recovery.py", "update_lvm.py", "update_btrfs.py", "update_backend.py", "update_report.py", "update_origins.py", "update_health.py", "update_repositories.py", "update_progress.py", "update_retention.py", "update_power.py", "update_autologin.py")
# nobara-repos is early too: its scriptlet restores the user's kernel family and
# NVIDIA branch, which the main plan must resolve against. A wrongly enabled
# branch can make the main transaction fail, so it could never arrive there.
EARLY_PACKAGES = ("nobara-updater", "drm-awaiter", "nobara-repos")


def announce(message: str, *, percent: int | None = None) -> None:
    LOG.info("%s", message)
    SPLASH.message(message, percent=percent)


def run(command: list[str]) -> None:
    LOG.info("Running: %s", " ".join(command))
    replaying = Path(command[0]).name == "dnf5" and "replay" in command
    progress = None
    if replaying and "--setopt=tsflags=test" not in command:
        path = Path(command[-1]) / "progress.json"
        if path.is_file():
            try:
                saved = json.loads(path.read_text())
                progress = PackageProgress(path.parent.name, saved["packages"], stage=saved["stage"])
            except (OSError, ValueError, TypeError, KeyError) as error:
                # Presentation metadata is optional; never fail a validated
                # RPM transaction because its progress description was lost.
                LOG.warning("Package progress details are unavailable: %s", error)
            if progress:
                progress.plan()
                for record in progress.records:
                    progress.package(record, "waiting-install")
    columns = str(max([120, *[len(record["nevra"]) + 90 for record in progress.records]])) if progress else "120"
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", bufsize=1,
                               # Our job state is private (umask 077), but DNF
                               # writes public system-state TOMLs and runs RPM
                               # scriptlets. Use normal package-manager modes.
                               umask=0o022 if Path(command[0]).name == "dnf5" else -1,
                               # Preserve complete NEVRAs in native DNF5 progress lines. Its
                               # default non-TTY width otherwise silently truncates them.
                               env=dict(os.environ, LC_ALL="C.UTF-8", FORCE_COLUMNS=columns, DNF5_FORCE_COLUMNS=columns))
    assert process.stdout is not None
    rpm_errors = deque(maxlen=20)
    last_lines = deque(maxlen=5)
    for line in process.stdout:
        LOG.info("%s", line.rstrip())
        if replaying:
            SPLASH.transaction_line(line)
            if progress:
                progress.transaction_line(line)
        if line.strip():
            last_lines.append(line.strip()[-1000:])
        # Native DNF5 can exit 0 after nonfatal RPM scriptlet failures. Its
        # C-locale callback diagnostics must also be treated as a failure.
        if "replay" in command and re.search(r"(?:[Ee]rror in .* scriptlet:|[Uu]npack error:|[Cc]pio error:|scriptlet failed, exit status)", line):
            rpm_errors.append(line.strip()[-2000:])
    process.stdout.close()
    if process.wait() != 0:
        details = dict.fromkeys([*rpm_errors, *last_lines])
        error = UpdateError(f"{command[0]} failed with exit code {process.returncode}:\n" + "\n".join(details))
        error.returncode = process.returncode
        raise error
    if rpm_errors:
        raise UpdateError("RPM reported installation errors:\n" + "\n".join(rpm_errors))
    if progress:
        for record in progress.records:
            progress.package(record, "applied", 1)


def job_directory(state: dict, root: Path = STATE_DIR) -> Path:
    identifier = state.get("job", "")
    if not re.fullmatch("[a-f0-9]{32}", identifier):
        raise UpdateError("Invalid saved update identifier.")
    return root / "jobs" / identifier


def policy() -> dict:
    path = Path("/etc/nobara-updater/offline.json")
    settings = {"require_recovery": False, "require_offline_recovery": False, "prepare_attempts": 3, "live_updates": True,
                "soft_reboot": True, "min_battery_percent": 20}
    if path.exists():
        settings.update(json.loads(path.read_text()))
    if not isinstance(settings["require_recovery"], bool):
        raise UpdateError("require_recovery must be true or false.")
    if not isinstance(settings["require_offline_recovery"], bool):
        raise UpdateError("require_offline_recovery must be true or false.")
    if not isinstance(settings["live_updates"], bool):
        raise UpdateError("live_updates must be true or false.")
    if not isinstance(settings["soft_reboot"], bool):
        raise UpdateError("soft_reboot must be true or false.")
    attempts = settings["prepare_attempts"]
    if not isinstance(attempts, int) or not 1 <= attempts <= 5:
        raise UpdateError("prepare_attempts must be between 1 and 5.")
    battery = settings["min_battery_percent"]
    if isinstance(battery, bool) or not isinstance(battery, int) or not 0 <= battery <= 100:
        raise UpdateError("min_battery_percent must be between 0 and 100.")
    return settings


def battery_message(percent: int) -> str:
    return (f"The battery is at {percent}%. Connect the charger before installing the system update; "
            "an update interrupted by an empty battery needs recovery.")


KEPT_DOWNLOAD_DAYS = 14
POWER_OFF = Path("/run/nobara-updater-poweroff")


def prune_payloads(root: Path, keep_job: str = "", *, keep_downloads: bool = False) -> None:
    """Discard obsolete download data; never remove recovery boot archives.

    keep_downloads keeps RPMs saved from a failed preparation for the next
    one, for KEPT_DOWNLOAD_DAYS.
    """
    jobs = root / "jobs"
    if jobs.is_symlink():
        raise UpdateError("Refusing cleanup through a symlinked jobs directory.")
    from .update_plan import REUSABLE_PACKAGES
    kept = root / REUSABLE_PACKAGES
    if kept.is_symlink():
        kept.unlink()
    elif kept.is_dir() and (not keep_downloads or time.time() - kept.stat().st_mtime > KEPT_DOWNLOAD_DAYS * 86400):
        shutil.rmtree(kept)
    for job in jobs.glob("*"):
        if (job.name == keep_job or not re.fullmatch(r"[a-f0-9]{32}", job.name)
                or job.is_symlink() or not job.is_dir() or job.is_mount()):
            continue
        for name in ("cache", "packages", "comps", "engine"):
            path = job / name
            if path.is_dir() and not path.is_symlink() and not path.is_mount():
                shutil.rmtree(path)


def cleanup_boot_archives(root: Path, state: dict, *, strict: bool = False) -> None:
    """Catch up on tarballs left by older workers without risking recovery."""
    from .update_recovery import prune_boot_archives
    try:
        if not strict and not any((root / "jobs").glob("*/boot.tar")) and not any((root / "jobs").glob("*/efi.tar")):
            return
        removed, kept = prune_boot_archives(state, root)
        LOG.info("Boot archive cleanup: removed %.1f MiB; kept %d archives referenced by recovery or boot data.",
                 removed / 1024**2, kept)
    except Exception:
        if strict:
            raise
        LOG.warning("Boot archive cleanup deferred; it will retry on a later boot or updater run.", exc_info=True)


def clean_update_cache(root: Path = STATE_DIR) -> None:
    """Explicit, locked cleanup; never prepare, cancel or confirm an update."""
    with update_lock(root):
        state = read_state(root)
        cleanup_boot_archives(root, state, strict=True)
        prune_payloads(root)
        LOG.info("Obsolete update downloads and boot archives cleaned. Job metadata and reports were retained.")


def reconcile_pending(root: Path, state: dict) -> None:
    """Reconcile an unstarted plan under update_lock; never retry RPM writes."""
    if state.get("status") not in {"ready", "scheduled"} or state.get("started"):
        return
    owned_trigger = TRIGGER.is_symlink() and TRIGGER.resolve() == root.resolve()
    if state.get("fingerprint") != rpm_fingerprint():
        if owned_trigger:
            TRIGGER.unlink()
        message = "Installed packages changed since preparation. Preparing a fresh update is required."
        write_state(root, state, "failed", error=message)
        LOG.warning("%s", message)
    elif state["status"] == "scheduled" and not owned_trigger:
        write_state(root, state, "ready")
        LOG.warning("The prepared update was not installed: its boot trigger is missing or belongs to another updater. Run the updater again to schedule it.")


def refresh_pending(root: Path = STATE_DIR) -> None:
    with update_lock(root):
        reconcile_pending(root, read_state(root))


def preparation_state(root: Path, *, installer: bool = False) -> dict:
    """Check eligibility under update_lock before any package changes."""
    if installer and not in_installer_root():
        raise UpdateError("Installer updates require an actual chroot target.")
    previous = read_state(root)
    if previous.get("status") in ACTIVE - {"preparing"}:
        raise UpdateError(status_message(previous))
    completed = {"complete", "live-complete", "recovered"} | ({"installer-complete"} if installer else set())
    if previous.get("started") and previous.get("status") not in completed:
        if not previous.get("recovery", {}).get("created"):
            raise UpdateError("The previous installation did not complete and no automatic rollback is available. Run nobara-sync recovery-report, repair the reported problem, then run sudo nobara-sync retry-update to validate repairs and prepare a fresh update.")
        raise UpdateError("The previous installation did not complete. Recover it before preparing another update.")
    if any(path.is_symlink() or path.exists() for path in (TRIGGER, Path("/etc/system-update"))):
        raise UpdateError("Another offline update is scheduled. Finish or cancel it first.")
    return previous


def upgrade_early(root: Path = STATE_DIR, *, installer: bool = False) -> None:
    """Update the preparation engine and initramfs helper before the main plan.

    The caller must start a fresh interpreter afterwards, including when RPM
    updated Python or its dependencies. Never use this from a frozen replay.
    """
    from .update_plan import prepare_early_transaction
    with update_lock(root):
        previous = preparation_state(root, installer=installer)
        if not installer and not maintain_btrfs_root(root, previous):
            from .update_btrfs import JOURNAL
            if (root / JOURNAL).exists():
                raise UpdateError("Finish the interrupted Btrfs root-layout repair before upgrading packages.")
            # Permit the narrow updater/helper upgrade to deliver a repair.
            # Main preparation must restore the layout before making a new job.
        cleanup_boot_archives(root, previous)
        prune_payloads(root)
        check_installed_system(preparing=True)
        before = rpm_fingerprint()
        state = dict(job=uuid.uuid4().hex, started=False, early_upgrade=True, installer=installer)
        job = job_directory(state, root)
        job.mkdir(parents=True, mode=0o700)
        write_state(root, state, "preparing")
        try:
            LOG.info("Checking early upgrades for %s before preparing the system update.", ", ".join(EARLY_PACKAGES))
            result = prepare_early_transaction(job, EARLY_PACKAGES)
            state["package_origins"] = result["package_origins"]
            if not result["empty"]:
                replay(job, test=True)
                if rpm_fingerprint() != before:
                    raise UpdateError("Installed packages changed during early upgrade preparation. Try again.")
                write_state(root, state, "installing-live", started=True)
                replay(job)
        except Exception as error:
            # Repository/solver failures with no RPM writes may be retried.
            # Partial installs (or an unreadable database) need explicit repair.
            changed = True
            try:
                changed = rpm_fingerprint() != before
            except Exception:
                pass
            write_state(root, state, "failed", started=state["started"] and changed,
                        error="Early updater/helper upgrade failed: " + str(error),
                        package_conflicts=getattr(error, "package_conflicts", []))
            raise UpdateError(state["error"]) from error
        # Preserve installer kernel-selection expectations and any confirmed
        # recovery cleanup state until the fresh worker makes the main plan.
        write_state(root, previous, previous["status"])



def recovery_requirements(settings: dict, boot_space: dict, inbound) -> dict:
    """The rollback layout for an offline update, or why there is none.

    Raises when a swapfile blocks the snapshot, when policy requires rollback
    and it is unavailable, or when /boot cannot hold recovery and the update.
    """
    recovery = probe_recovery()
    check_snapshot_swapfiles(recovery)
    if (settings["require_recovery"] or settings["require_offline_recovery"]) and not recovery["available"]:
        setting = "require_recovery" if settings["require_recovery"] else "require_offline_recovery"
        raise UpdateError(f"{recovery['reason']} This system requires automatic rollback for system updates "
                          f"({setting} in /etc/nobara-updater/offline.json). Restore what rollback needs, "
                          f"or set {setting} to false to update without automatic rollback. "
                          "See /usr/share/nobara-updater/RECOVERY.md.")
    if recovery["available"]:
        check_recovery_space(recovery, boot_space, incoming=inbound)
        # The trial boot and fallback only work if firmware reaches
        # /boot/grub2/grub.cfg. Repair a stale full EFI menu now, or explain
        # why not, instead of finding out offline (rpm-sources#704).
        ensure_recovery_bootloader(strict_efi=True)
    return recovery

def prepare(root: Path = STATE_DIR, *, installer: bool = False, packages: list[str] | None = None) -> None:
    from .update_plan import keep_downloads, prepare_transaction
    packages = package_selection(packages)
    with update_lock(root):
        previous = preparation_state(root, installer=installer)
        if not installer:
            if not maintain_btrfs_root(root, previous):
                raise UpdateError(
                    "Btrfs root-layout repair must finish before preparing another system update. "
                    "The recovered system remains usable, but creating another rollback snapshot "
                    "would extend its unresolved recovery chain. Review the preceding root-layout "
                    "error and share the updater log with Nobara support; do not delete recovery "
                    "subvolumes or switch to an old root manually.")
            cleanup_kernel_retention(previous)
        settings = policy()
        cleanup_boot_archives(root, previous)
        prune_payloads(root, keep_downloads=True)
        attempt, made_room = 0, False
        while attempt < settings["prepare_attempts"]:
            attempt += 1
            state = {"job": uuid.uuid4().hex, "started": False, "attempt": attempt, "installer": installer, "selection": packages}
            if installer and previous.get("status") == "installer-complete" and previous.get("boot_selection"):
                # The installer may run more than one update job. Preserve the
                # first job's kernel expectation across all of them.
                state["boot_selection"] = previous["boot_selection"]
            job = job_directory(state, root)
            job.mkdir(parents=True, mode=0o700)
            write_state(root, state, "preparing")
            try:
                check_installed_system(preparing=True)
                selection = {"packages": packages} if packages else {}
                precheck = None if installer else (
                    lambda boot_space, inbound: recovery_requirements(settings, boot_space, inbound))
                result = prepare_transaction(job, **selection, precheck=precheck,
                                             allow_live=settings["live_updates"] and not settings["require_recovery"])
                state["package_origins"] = result.get("package_origins", [])
                shutil.rmtree(job / "cache", ignore_errors=True)
                if result["empty"]:
                    if installer and previous.get("status") == "installer-complete":
                        # A no-op later installer job must retain first-boot
                        # confirmation of the transaction that changed the target.
                        write_state(root, previous, "installer-complete")
                    else:
                        write_state(root, state, "unchanged", **result)
                    return
                # Exercise the saved transaction with the exact native replay
                # path before promising installation on restart. RPM's test
                # flag checks it without running scriptlets or installing RPMs.
                replay(job, test=True)
                if result["fingerprint"] != rpm_fingerprint():
                    raise UpdateError("Installed packages changed during validation. Prepare the update again.")
                live = result.get("execution", {}).get("mode") == "live"
                if installer or live:
                    recovery = {"available": False, "reason": "Installer-owned target root." if installer else "Application update installed during this session."}
                    if not installer and settings["require_recovery"]:
                        raise UpdateError(recovery["reason"])
                else:
                    recovery = recovery_requirements(settings, result.get("boot_space", {}),
                                                     [(p["name"], p["nevra"]) for p in result.get("packages", [])
                                                      if p["action"] in INBOUND])
                if not installer and not live and not recovery["available"]:
                    LOG.warning("Automatic rollback is unavailable: %s", recovery["reason"])
                elif not installer and not live:
                    LOG.info("Automatic rollback is available for this system layout.")
                    if recovery.get("shared_mounts"):
                        LOG.info("Recovery will preserve current container data at: %s",
                                 ", ".join(mount["target"] for mount in recovery["shared_mounts"]))
                engine = job / "engine" / "nobara_updater"
                engine.mkdir(parents=True)
                for filename in ENGINE_FILES:
                    shutil.copy2(Path(__file__).with_name(filename), engine / filename)
                (engine / "__init__.py").touch()
                shutil.copy2(Path("/usr/libexec/nobara-update-worker"), job / "engine" / "worker.py")
                for path in (job / "engine").rglob("*"):
                    if path.is_file():
                        result["files"][str(path.relative_to(job))] = file_digest(path)
                # Payload and metadata must survive power loss before READY.
                for relative in result["files"]:
                    with (job / relative).open("rb") as stream:
                        os.fsync(stream.fileno())
                atomic_json(job / "plan.json", dict(result, recovery=recovery))
                result["files"]["plan.json"] = file_digest(job / "plan.json")
                os.sync()
                write_state(root, state, "ready", recovery=recovery, **result)
                LOG.info("%s", status_message(state))
                return
            except Exception as error:
                error = annotate_failure(error, state.get("package_origins", []))
                write_state(root, state, "failed", error=str(error),
                            package_conflicts=getattr(error, "package_conflicts", []))
                try:
                    keep_downloads(job)
                except Exception:
                    LOG.warning("Could not keep this attempt's downloads for the next one.", exc_info=True)
                if isinstance(error, BootSpaceError) and not installer and not made_room:
                    # Once per preparation: retire the kernels this update
                    # replaces, as few as the shortfall needs, then plan again.
                    made_room = True
                    if make_boot_room(previous, error):
                        shutil.rmtree(job, ignore_errors=True)
                        attempt -= 1
                        continue
                # Retry only preparation. Never rerun an RPM transaction on an
                # exception. Each retry gets fresh metadata and a separate job.
                if isinstance(error, UpdateError):
                    LOG.error("Preparation attempt %s failed: %s", attempt, error)
                else:
                    LOG.exception("Preparation attempt %s failed", attempt)
                if isinstance(error, UpdateError) or attempt == settings["prepare_attempts"]:
                    raise error
                # No package installation has occurred. Discard this incomplete
                # download so retries cannot exhaust disk with duplicate RPMs.
                shutil.rmtree(job)
                time.sleep(2)


def schedule(root: Path = STATE_DIR, *, reboot: bool = False) -> None:
    with update_lock(root):
        state = read_state(root)
        if state.get("installer"):
            raise UpdateError("An installer transaction cannot be scheduled as a desktop offline update.")
        if state.get("started") or state.get("status") not in {"ready", "scheduled"}:
            raise UpdateError("There is no prepared update ready to install.")
        reconcile_pending(root, state)
        if state["status"] == "failed":
            raise UpdateError(state["error"])
        job = job_directory(state, root)
        try:
            verify_files(job, state["files"])
            # Includes already prepared jobs and a second scheduling request:
            # swap may have changed since preparation finished.
            check_snapshot_swapfiles(state.get("recovery", {}))
        except UpdateError as error:
            if TRIGGER.is_symlink() and TRIGGER.resolve() == root.resolve():
                TRIGGER.unlink()
            write_state(root, state, "failed", error=str(error))
            raise
        alternate = Path("/etc/system-update")
        if alternate.exists() or alternate.is_symlink():
            raise UpdateError("Another offline updater has an /etc/system-update trigger. Finish or cancel that update first.")
        check_offline_service()
        if TRIGGER.is_symlink():
            if TRIGGER.resolve() != root.resolve():
                raise UpdateError("Another offline updater has already scheduled a transaction.")
        elif TRIGGER.exists():
            raise UpdateError("The system-update trigger is already in use.")
        else:
            TRIGGER.symlink_to(root)
        # If power is lost between symlink creation and this write, execute
        # also accepts READY, but only when our exact trigger is present.
        write_state(root, state, "scheduled", postponed=None)
        os.sync()
        try:
            clear_postponed_notice()
        except OSError:
            LOG.warning("Could not clear the postponement notice.", exc_info=True)
    if reboot:
        percent = low_battery(policy()["min_battery_percent"])
        if percent is not None:
            raise UpdateError(battery_message(percent) + " The update stays scheduled for the next restart.")
        # Nothing has changed yet, so the running kernel can always host the
        # installation: restart only userspace into offline mode.
        restart_system(soft=policy()["soft_reboot"])


def restart_system(*, soft: bool, block: bool = True) -> None:
    """Soft reboot (userspace only) if asked and possible, else a normal reboot."""
    options = [] if block else ["--no-block"]
    if soft:
        LOG.info("Running: systemctl %s", " ".join([*options, "soft-reboot"]))
        if subprocess.run(["systemctl", *options, "soft-reboot"]).returncode == 0:
            return
        LOG.warning("A soft reboot is not available; restarting normally.")
    run(["systemctl", *options, "reboot"])


def set_power_off(enabled: bool, root: Path = STATE_DIR) -> None:
    """Choose whether this update shuts the computer down instead of restarting.

    Saved with the prepared update, so every new update starts with it off.
    """
    with update_lock(root):
        state = read_state(root)
        if (state.get("started") or state.get("installer") or state.get("status") not in {"ready", "scheduled"}
                or state.get("execution", {}).get("mode") == "live"):
            raise UpdateError("There is no prepared update waiting for a restart.")
        write_state(root, state, state["status"], power_off=enabled)
    LOG.info("The computer will %s after the update.", "shut down" if enabled else "restart")


def power_off_requested() -> bool:
    """Whether this offline boot ends with a shutdown.

    execute() creates the marker in /run, so only the boot that installs the
    update can shut down. A later startup failure, which uses the same
    recovery path, restarts as usual.
    """
    return POWER_OFF.exists()


def power_off() -> bool:
    """Shut down at the end of offline mode; False if the caller must restart."""
    LOG.info("Shutting down after the update, as requested.")
    if subprocess.run(["systemctl", "--no-block", "poweroff"]).returncode == 0:
        return True
    LOG.warning("Could not shut down; restarting normally.")
    return False


def check_offline_service() -> None:
    """Refuse a restart promise if the boot target cannot run our service."""
    for unit, property_name, expected in (
        ("nobara-updater-offline.service", "LoadState", "loaded"),
        ("system-update.target", "Wants", "nobara-updater-offline.service"),
    ):
        result = subprocess.run(["systemctl", "show", "--value", "--property=" + property_name, unit],
                                capture_output=True, text=True, check=True, timeout=30)
        if expected not in result.stdout.split():
            raise UpdateError("The Nobara offline update service is missing, masked, or not connected to system-update.target. Reinstall nobara-updater before scheduling an update.")


def cancel(root: Path = STATE_DIR) -> None:
    with update_lock(root):
        state = read_state(root)
        if state.get("started") or state.get("status") not in {"ready", "scheduled", "failed", "unchanged"}:
            raise UpdateError("Only an update that has not started installing can be cancelled.")
        if TRIGGER.is_symlink() and TRIGGER.resolve() == root.resolve():
            TRIGGER.unlink()
        write_state(root, state, "idle")
        prune_payloads(root)


def check_installed_packages() -> None:
    # An installed Obsoletes relationship is not a broken dependency. In
    # particular, obsolete packages can survive a previous transition.
    # Let the transaction planner handle those; do not abort preparation or
    # roll back an otherwise healthy boot solely for an obsoleted leftover.
    command = ["dnf5", "--disable-repo=*", "check", "--dependencies", "--duplicates"]
    try:
        run(command)
    except UpdateError as error:
        # Killed by a signal, the check reached no verdict about the packages
        # (issue #164: SIGSEGV inside SQLite at varying sites). Keep the crash
        # details in the update log, which survives a rollback, and check
        # once more. A second crash still fails the update.
        if getattr(error, "returncode", 0) >= 0:
            raise
        LOG.warning("The dependency check crashed (signal %d) without a result. Checking once more.",
                    -error.returncode)
        log_crash(command[0])
        run(command)


def log_crash(program: str) -> None:
    """Copy systemd-coredump's report for the latest crash of a program into the log."""
    if shutil.which("coredumpctl") is None:
        return
    try:
        result = subprocess.run(["coredumpctl", "--no-pager", "-1", "info", "/usr/bin/" + program],
                                capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, LC_ALL="C.UTF-8", DEBUGINFOD_URLS=""))
    except (OSError, subprocess.SubprocessError) as error:
        LOG.warning("Could not read the crash report for %s: %s", program, error)
        return
    LOG.info("Crash report for %s:\n%s", program, (result.stdout or result.stderr).strip()[-20000:])


def check_installed_system(*, preparing: bool = False) -> None:
    LOG.info("Checking the installed RPM database before preparing updates.")
    run(["rpm", "--verifydb"])
    if not preparing:
        check_installed_packages()
    # During preparation the planner repairs missing dependencies in the
    # saved transaction and validates the complete final RPM set. Requiring
    # healthy dependencies here would prevent that repair from being planned.


def retry_failed(root: Path = STATE_DIR) -> None:
    """Explicit repair acknowledgement; never replay a partially applied plan."""
    with update_lock(root):
        state = read_state(root)
        if state.get("status") not in {"failed", "interrupted"} or not state.get("started"):
            raise UpdateError("There is no failed installation awaiting repair. Run nobara-sync cli normally.")
        if state.get("recovery", {}).get("created"):
            raise UpdateError("Recover the previous system first: run sudo nobara-sync retry-recovery, then restart when requested. After recovery, repair it and run nobara-sync cli. "
                              "If the saved recovery cannot be used, run sudo nobara-sync abandon-recovery instead to check and keep the running system.")
        if TRIGGER.exists() or TRIGGER.is_symlink():
            raise UpdateError("An offline update trigger is still present. Do not retry while an update is scheduled.")
        check_installed_system()
        # The failed job never reached finalize, which builds and checks the
        # modules, initramfs and boot entries of its kernels; a kernel whose
        # install scriptlet failed can lack them although the running one
        # boots. Rebuild and check them for every kernel, as finalize would.
        LOG.info("Rebuilding and checking boot files for every installed kernel.")
        skipped = validate_boot([], rebuild_all=True, preserved_kernels=state.get("preserved_kernels", []))
        if skipped:
            publish_dkms_notice(state["job"], skipped)
        # Retain the original state and all diagnostic files for support.
        atomic_json(job_directory(state, root) / "failed-state.json", state)
        write_state(root, {"previous_failed_job": state["job"], "repair_acknowledged": True,
                           "started": False}, "idle")
        LOG.info("RPM database, dependency and boot file checks passed. Preparing a fresh update is now allowed; the previous failure report is retained.")


def retry_recovery(root: Path = STATE_DIR) -> None:
    """Explicitly repair/reselect the saved system, never replay a failed RPM plan."""
    from .update_recovery import validate_saved_recovery, reserve_manual_recovery_attempt
    from .update_report import capture_boot_diagnostics
    if in_installer_root():
        raise UpdateError("Recovery retry is only available on an installed system.")
    with update_lock(root):
        state = read_state(root)
        if (state.get("status") not in {"failed", "interrupted", "recovering"}
                or not state.get("started") or not state.get("recovery", {}).get("created")):
            raise UpdateError("There is no interrupted installation with a saved recovery system to retry.")
        if any(path.exists() or path.is_symlink() for path in (TRIGGER, Path("/etc/system-update"))):
            raise UpdateError("An offline update trigger is still present. Resolve it before retrying recovery; do not create or delete triggers manually.")
        capture_boot_diagnostics(state, "recovery-retry-before")
        try:
            validate_saved_recovery(state["recovery"], state["job"])
            # Preserve the original failure even if the operator repeats this
            # command. The snapshot and failure journal remain untouched.
            saved = job_directory(state, root) / "recovery-retry-state.json"
            if not saved.exists():
                atomic_json(saved, state)
            reserve_manual_recovery_attempt(state["recovery"])
            select_recovery(state["recovery"], verify_images=True)
        except Exception as error:
            if state.get("recovery_retry_ready"):
                write_state(root, state, "interrupted", recovery_retry_ready=False)
            capture_boot_diagnostics(state, "recovery-retry-after", note=f"Recovery retry refused: {error}")
            try:
                publish_failure(state)
            except Exception:
                LOG.exception("Could not refresh the recovery failure report.")
            if isinstance(error, RecoveryUnusableError):
                raise UpdateError(f"Cannot retry recovery: {error} It cannot be booted. To keep the running system instead, "
                                  "run sudo nobara-sync abandon-recovery; it checks the installed packages and rebuilds "
                                  "the boot files first.") from error
            raise UpdateError(f"Cannot safely retry recovery: {error}. Preserve the saved recovery and share nobara-sync recovery-report with support.") from error
        write_state(root, state, "interrupted", recovery_blocked=True, recovery_retry_ready=True,
                    recovery_retry_boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
        capture_boot_diagnostics(state, "recovery-retry-after")
        try:
            publish_failure(state)
        except Exception:
            LOG.exception("Recovery was selected, but its report could not be refreshed.")
        LOG.info("%s", status_message(state))


def validate_completed_packages(packages: list[dict]) -> None:
    """Verify the saved result, allowing later same-architecture upgrades.

    In particular, installing an updater containing this repair must not make
    confirmation impossible. Missing packages, architecture substitutions and
    downgrades below the finalized versions still require investigation.
    """
    from libdnf5.rpm import rpmvercmp
    result = subprocess.run(["rpm", "-qa", "--qf", "%{NAME}|%{EPOCHNUM}|%{VERSION}|%{RELEASE}|%{ARCH}\n"],
                            check=True, text=True, capture_output=True)
    installed = {}
    for line in result.stdout.splitlines():
        name, epoch, version, release, arch = line.split("|")
        installed.setdefault((name, arch), []).append((epoch, version, release))

    def identity(item):
        name, ev, release_arch = item["nevra"].rsplit("-", 2)
        release, arch = release_arch.rsplit(".", 1)
        epoch, version = ev.split(":", 1) if ":" in ev else ("0", ev)
        if name != item["name"]:
            raise UpdateError("Invalid package identity in the saved update.")
        return (name, arch), (epoch, version, release)

    inbound = {identity(item) for item in packages if item["action"] in {"Install", "Upgrade", "Downgrade", "Reinstall"}}
    for item in packages:
        key, expected = identity(item)
        versions = installed.get(key, [])
        if (key, expected) in inbound:
            def at_least(version):
                return next((difference for a, b in zip(version, expected)
                             if (difference := rpmvercmp(a, b))), 0) >= 0
            if not any(at_least(version) for version in versions):
                raise UpdateError(f"The finalized package is missing or older than expected: {item['nevra']}.")
        elif item["action"] in {"Remove", "Replaced"} and expected in versions:
            raise UpdateError(f"A package removed by the finalized update is still installed: {item['nevra']}.")


def confirm_update(root: Path = STATE_DIR) -> None:
    """Explicitly revalidate a finalized update; never bless a partial replay."""
    from .update_boot import validate_running_entry
    from .update_recovery import validate_saved_recovery
    from .update_report import capture_boot_diagnostics
    if in_installer_root():
        raise UpdateError("Update confirmation is only available on an installed system.")
    with update_lock(root):
        state = read_state(root)
        if (state.get("status") not in {"failed", "interrupted", "awaiting-boot"} or not state.get("started")
                or state.get("installer") or state.get("execution", {}).get("mode") == "live"
                or not state.get("recovery", {}).get("created")):
            raise UpdateError("There is no unconfirmed offline installation with saved recovery to validate.")
        # finalize writes this only after hooks, boot images, exact inbound
        # RPMs, dependencies and release checks succeed. Failed replay/finalize
        # jobs have no receipt and must never be promoted by this command.
        if not re.fullmatch(r"[a-f0-9]{64}", state.get("installed_fingerprint", "")):
            raise UpdateError("No successful installation validation was recorded. Recover the saved system instead.")
        selection = state.get("boot_selection", {})
        if not selection.get("kernel") or not selection.get("entry"):
            raise UpdateError("The finalized update has no recorded kernel selection to verify.")
        if any(path.exists() or path.is_symlink() for path in (TRIGGER, Path("/etc/system-update"),
                                                              Path("/run/nobara-updater-offline"))):
            raise UpdateError("An offline update is scheduled or running. Confirmation is not available.")
        job = job_directory(state, root)
        capture_boot_diagnostics(state, "confirmation-retry-before")
        try:
            verify_files(job, state["files"])
            validate_saved_recovery(state["recovery"], state["job"])
            environment = grub_environment()
            if environment.get("nobara_fallback") not in {None, "", state["recovery"]["entry_id"]}:
                raise UpdateError("Another update's recovery is armed.")
            before = rpm_fingerprint()
            check_installed_system()
            validate_completed_packages(state["packages"])
            validate_running_update(state)
            validate_running_entry(selection["kernel"], selection["entry"])
            if rpm_fingerprint() != before:
                raise UpdateError("Installed packages changed during confirmation. Retry after package operations finish.")
            saved = job / "confirmation-retry-state.json"
            if not saved.exists():
                atomic_json(saved, state)
            # Cleanup can retire the private /boot archive. Publish the
            # original failure and retry evidence before permitting that.
            publish_failure(state)
            # All checks precede disarming fallback. Keep the snapshot, ticket
            # and original failure until confirmation has been persisted.
            confirm_trial(selection["entry"])
        except Exception as error:
            capture_boot_diagnostics(state, "confirmation-retry-after", note=f"Update confirmation refused: {error}")
            try:
                publish_failure(state)
            except Exception:
                LOG.exception("Could not refresh the update failure report.")
            raise UpdateError(f"Cannot safely confirm the updated system: {error}") from error
        write_state(root, state, "complete", recovery_blocked=False, recovery_retry_ready=False,
                    manually_confirmed=True, normal_boot_entry=selection["entry"], trial_entry=selection["entry"])
        capture_boot_diagnostics(state, "confirmation-retry-after")
        Path("/etc/nobara/newinstall").unlink(missing_ok=True)
        LOG.info("The installed update and running boot passed validation. Normal updating is available again.")
        cleanup_confirmed_update(root, state)


def abandon_recovery(root: Path = STATE_DIR) -> None:
    """Keep the running system after a failed update; retire its recovery.

    For an interrupted update whose recovery cannot boot. Nothing changes until
    the running system passes the RPM and boot checks; its boot files are then
    rebuilt for every kernel, because the interrupted job never validated them.
    """
    from .update_recovery import validate_saved_recovery
    from .update_boot import validate_running_entry
    from .update_report import capture_boot_diagnostics
    if in_installer_root():
        raise UpdateError("Abandoning recovery is only available on an installed system.")
    with update_lock(root):
        state = read_state(root)
        if (state.get("status") not in {"failed", "interrupted"} or not state.get("started")
                or state.get("installer") or state.get("execution", {}).get("mode") == "live"
                or not state.get("recovery", {}).get("created")):
            raise UpdateError("There is no interrupted installation with a saved recovery system to abandon.")
        if any(path.exists() or path.is_symlink() for path in (TRIGGER, Path("/etc/system-update"),
                                                              Path("/run/nobara-updater-offline"))):
            raise UpdateError("An offline update is scheduled or running. Abandoning recovery is not available.")
        if (Path("/etc/nobara-updater-recovery.json").exists()
                or "nobara.rollback=" in Path("/proc/cmdline").read_text()):
            raise UpdateError("This is the recovery system. Let its restore finish instead.")
        job = job_directory(state, root)
        capture_boot_diagnostics(state, "abandon-recovery-before")
        unusable = None
        try:
            try:
                verify_files(job, state["files"])
            except UpdateError as error:
                # Nothing from the prepared job is replayed or installed here:
                # the running system is checked on its own. Older updaters
                # could remove the job's engine files (nobara-core-packages#181).
                LOG.warning("%s The prepared update is not needed to keep the running system; continuing.", error)
            try:
                validate_saved_recovery(state["recovery"], state["job"])
            except RecoveryUnusableError as error:
                # The running root was identified; only the copy is damaged
                # (for example left incomplete when the disk filled up). That
                # is the case this command exists for. Cleanup retires it.
                unusable = str(error)
                LOG.warning("%s Keeping the running system instead.", unusable)
            environment = grub_environment()
            if environment.get("nobara_fallback") not in {None, "", state["recovery"]["entry_id"]}:
                raise UpdateError("Another update's recovery is armed.")
            before = rpm_fingerprint()
            check_installed_system()
            normal_entry = synchronize_boot_root()
            validate_boot([], rebuild_all=True, preserved_kernels=state.get("preserved_kernels", []))
            kernel = os.uname().release
            entry = normal_entry or kernel_entry(kernel)
            validate_running_entry(kernel, entry)
            if rpm_fingerprint() != before:
                raise UpdateError("Installed packages changed while abandoning recovery. Retry after package operations finish.")
            saved = job / "abandon-recovery-state.json"
            if not saved.exists():
                atomic_json(saved, state)
            # Cleanup can retire the private /boot archive. Publish the
            # original failure before permitting that.
            publish_failure(state)
            confirm_trial(entry)
        except Exception as error:
            capture_boot_diagnostics(state, "abandon-recovery-after", note=f"Abandoning recovery refused: {error}")
            try:
                publish_failure(state)
            except Exception:
                LOG.exception("Could not refresh the update failure report.")
            raise UpdateError(f"Cannot safely abandon recovery: {error}") from error
        selection = {"kernel": kernel, "entry": entry, "loader": "grub"}
        write_state(root, state, "complete", recovery_blocked=False, recovery_retry_ready=False,
                    abandoned_recovery=True, boot_selection=selection, normal_boot_entry=entry, trial_entry=entry,
                    **({"unusable_recovery": unusable} if unusable else {}))
        capture_boot_diagnostics(state, "abandon-recovery-after")
        Path("/etc/nobara/newinstall").unlink(missing_ok=True)
        LOG.info("Kept the running system and rebuilt its boot files. Run nobara-sync cli to finish updating it.")
        cleanup_confirmed_update(root, state)


def replay(job: Path, *, test: bool = False) -> None:
    # Every payload is local. Keep native DNF5 in its own process so a Python
    # or libdnf5 upgrade cannot replace modules used by an in-flight binding.
    # Disabling a configured repo leaves its object in DNF's sack. In 5.4.3
    # replay reuses it by repo_id, so bundled RPMs are treated as remote and
    # cacheonly fails. Load no repo definitions or plugins: replay then creates
    # COMMANDLINE repos for the saved IDs and reads the saved RPM paths.
    run(["dnf5", "--config=/dev/null", "--setopt=reposdir=", "--no-plugins",
         "--cacheonly", "--setopt=localpkg_gpgcheck=1",
         "--setopt=installonly_limit=0", "--setopt=clean_requirements_on_remove=0",
         "--setopt=tsflags=" + ("test" if test else ""),
         "-y", "replay", str(job)])


def install_in_target(root: Path = STATE_DIR) -> None:
    if not in_installer_root():
        raise UpdateError("Installer updates require an actual chroot target.")
    prepare(root, installer=True)
    with update_lock(root):
        state = read_state(root)
        if state.get("status") in {"unchanged", "installer-complete"}:
            return
        if state.get("status") != "ready" or not state.get("installer"):
            raise UpdateError("The installer transaction is not ready.")
        if TRIGGER.exists() or TRIGGER.is_symlink():
            raise UpdateError("An offline update is already scheduled in this target.")
        job = job_directory(state, root)
        verify_files(job, state["files"])
        if state["fingerprint"] != rpm_fingerprint():
            raise UpdateError("Installed target packages changed during preparation. Prepare the update again.")
        write_state(root, state, "installing", started=True)
        replay(job)
        write_state(root, state, "validating")
    # No systemd service, snapshot of the live media, /system-update trigger,
    # or reboot. Calamares waits for this fresh interpreter to finish.
    os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", str(job / "engine/worker.py"), "installer-finalize"])


def execute(root: Path = STATE_DIR) -> None:
    with update_lock(root):
        if not TRIGGER.is_symlink() or TRIGGER.resolve() != root.resolve():
            return
        state = read_state(root)
        if state.get("installer"):
            raise UpdateError("An installer transaction cannot be replayed by the boot service.")
        if state.get("status") not in {"ready", "scheduled"}:
            raise UpdateError("Unexpected offline update state; refusing to replay an interrupted installation.")
        # First, so that every later failure also honors the choice
        if state.get("power_off") is True:
            POWER_OFF.touch(mode=0o600)
        else:
            POWER_OFF.unlink(missing_ok=True)
        percent = low_battery(policy()["min_battery_percent"])
        if percent is not None:
            # Nothing has changed. Keep the prepared update, but unscheduled:
            # with the trigger, every restart on battery would come back here.
            TRIGGER.unlink()
            write_state(root, state, "ready", postponed=battery_message(percent))
            LOG.warning("%s Installation postponed.", state["postponed"])
            try:
                publish_postponed_notice(state["job"], state["postponed"])
            except Exception:
                LOG.warning("Could not publish the postponement notice.", exc_info=True)
            return
        job = job_directory(state, root)
        verify_files(job, state["files"])
        if state["fingerprint"] != rpm_fingerprint():
            TRIGGER.unlink()
            write_state(root, state, "failed", error="Installed packages changed after preparation. Prepare the update again.")
            raise UpdateError(state["error"])
        Path("/run/nobara-updater-offline").touch(mode=0o600)
        TRIGGER.unlink()
        SPLASH.start(release_upgrade=state.get("source_release") != state.get("target_release"))
        announce("Preparing recovery files. Keep the computer powered on.")
        recovery = create_recovery(job, state["recovery"], boot_space=state.get("boot_space", {}))
        # A soft return to the desktop keeps this kernel's loaded modules
        write_state(root, state, "installing", started=True, recovery=recovery, booted_kernel=os.uname().release,
                    booted_modules=module_tree_digest(os.uname().release))
        arm_report(state)
        trial_boot(recovery)
        announce("Installing the Nobara system update. Keep the computer powered on; this can take several minutes.", percent=5)
        # All RPMs are local, signatures remain required, and replay checks the
        # exact saved operations. No --ignore-installed/--skip-broken escape.
        replay(job)
        write_state(root, state, "validating")
    # A major update can replace Python and its libraries. Start the new
    # interpreter, using the frozen job engine, for all post-install work.
    os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", str(job / "engine/worker.py"), "finalize"])


def execute_live(root: Path = STATE_DIR) -> None:
    """Apply a prepared application-only transaction under service ownership."""
    if in_installer_root():
        raise UpdateError("Use the installer update path inside a target root.")
    with update_lock(root):
        state = read_state(root)
        if (state.get("status") != "ready" or state.get("started") or state.get("installer")
                or state.get("execution", {}).get("mode") != "live"
                or state.get("source_release") != state.get("target_release")
                or state.get("migrations", {}).get("hooks")):
            raise UpdateError("This prepared transaction requires offline installation.")
        if TRIGGER.exists() or TRIGGER.is_symlink():
            raise UpdateError("An offline update is already scheduled. Finish or cancel it first.")
        try:
            job = job_directory(state, root)
            verify_files(job, state["files"])
            if state["fingerprint"] != rpm_fingerprint():
                raise UpdateError("Installed packages changed after preparation. Prepare the update again.")
            write_state(root, state, "installing-live", started=True)
            LOG.info("Installing the verified application updates now.")
            replay(job)
            write_state(root, state, "validating-live")
        except Exception as error:
            write_state(root, state, "failed", error=str(error))
            raise
    try:
        os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", str(job / "engine/worker.py"), "live-finalize"])
    except Exception as error:
        with update_lock(root):
            write_state(root, state, "failed", error=str(error))
        raise


def select_nobara_theme(root: Path = Path("/")) -> dict | None:
    """Select the Nobara splash; return what restores the previous choice.

    None means nothing changed and the one-time marker must not be written,
    so a later update tries again. The boot images are rebuilt afterwards by
    validate_boot(), like for every plymouth-* hook.
    """
    from .update_migrations import (NOBARA_THEME, NOBARA_THEME_FILES, OLD_DEFAULT_THEME, PLYMOUTH_CONFIG,
                                    configured_plymouth_theme)
    missing = [filename for filename in NOBARA_THEME_FILES if not (root / filename.lstrip("/")).is_file()]
    if missing:
        LOG.warning("Keeping the current boot splash; the Nobara theme needs %s. A later update tries again.",
                    ", ".join(missing))
        return None
    theme = configured_plymouth_theme(root)
    if theme not in {"", OLD_DEFAULT_THEME}:
        LOG.info("Keeping the boot splash %s selected after preparation.", theme)
        return None
    config = root / PLYMOUTH_CONFIG.lstrip("/")
    previous = config.read_bytes() if config.is_file() else None
    try:
        run(["plymouth-set-default-theme", NOBARA_THEME])
        if configured_plymouth_theme(root) != NOBARA_THEME:
            raise UpdateError("plymouth-set-default-theme did not select the Nobara theme.")
    except Exception:
        LOG.exception("Could not select the Nobara boot splash; keeping the previous one.")
        restore_plymouth_config(config, previous)
        return None
    LOG.info("Selected the Nobara boot splash in place of %s.", theme or "the default")
    return dict(config=config, previous=previous, theme=theme)


def restore_plymouth_config(config: Path, previous: bytes | None) -> None:
    try:
        if previous is None:
            config.unlink(missing_ok=True)
        else:
            config.write_bytes(previous)
    except OSError:
        LOG.exception("Could not restore %s.", config)


def remove_rsyslog_logs(log_dir: Path = Path("/var/log"), state_dir: Path = Path("/var/lib/rsyslog")) -> None:
    """Delete the text logs rsyslog wrote, once it is removed; never fails the update.

    The journal holds the same messages. Only regular files with the names
    from Fedora's rsyslog.conf are deleted, never links or other logs.
    """
    from .update_migrations import RSYSLOG_LOGS
    if subprocess.run(["rpm", "-q", "--quiet", "rsyslog"]).returncode == 0:
        LOG.warning("rsyslog is still installed; keeping its logs.")
        return
    pattern = re.compile("(" + "|".join(map(re.escape, RSYSLOG_LOGS)) + r")(-\d{8}|\.\d+)?(\.(gz|xz|bz2|zst))?")
    freed = 0
    for path in sorted(log_dir.iterdir()) if log_dir.is_dir() else ():
        try:
            if pattern.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                freed += path.stat().st_size
                path.unlink()
        except OSError:
            LOG.warning("Could not remove %s.", path, exc_info=True)
    # imjournal's read position; the package leaves it behind.
    if state_dir.is_dir() and not state_dir.is_symlink():
        shutil.rmtree(state_dir, ignore_errors=True)
    LOG.info("Removed rsyslog's logs from %s (%.1f MiB); the journal keeps the same messages.", log_dir, freed / 1024**2)


def apply_hooks(hooks: list[str]) -> dict:
    """Apply migration hooks; return undo data of the one-time theme switch."""
    switched = {}
    for hook in hooks:
        if hook == "plasma-login":
            for source, target in ((Path("/etc/sddm.conf"), Path("/etc/plasmalogin.conf")),
                                   (Path("/etc/sddm.conf.d"), Path("/etc/plasmalogin.conf.d"))):
                if source.is_dir():
                    target.mkdir(exist_ok=True)
                    for file in source.iterdir():
                        if file.is_file() and not (target / file.name).exists():
                            shutil.copy2(file, target / file.name)
                elif source.is_file() and not target.exists():
                    shutil.copy2(source, target)
            run(["systemctl", "--root=/", "enable", "--force", "plasmalogin.service"])
        elif hook == "rsyslog-logs":
            remove_rsyslog_logs()
        elif hook == "enable-falcond":
            run(["systemctl", "--root=/", "enable", "falcond.service"])
        # "enable-codecs" came from the removed Codec Wizard opt-in.
        elif hook in {"enable-media-repository", "enable-codecs"}:
            run(["dnf5", "config-manager", "setopt", "nobara-pikaos-additional.enabled=1"])
        elif hook == "migrate-media-repository":
            from .update_repositories import persist_media_migration
            persist_media_migration(run)
        elif hook in {"nvidia", "nvidia-closed"}:
            text = "options nvidia-drm modeset=1 fbdev=1\n"
            if hook == "nvidia-closed":
                config = Path("/etc/nvidia/kernel.conf")
                if not config.is_file():
                    raise UpdateError("The NVIDIA module configuration is missing.")
                config.write_text(config.read_text().replace("MODULE_VARIANT=kernel-open", "MODULE_VARIANT=kernel"))
                text += "options nvidia NVreg_EnableGpuFirmware=0\n"
            Path("/etc/modprobe.d/nvidia-modeset.conf").write_text(text)
        elif hook == "plymouth-rebuild":
            # finalize() rebuilds boot images for every plymouth-* hook. Leave
            # the selected theme alone when only repairing fallback files.
            pass
        elif hook in {"plymouth-steamos", "plymouth-bgrt"}:
            run(["plymouth-set-default-theme", hook.removeprefix("plymouth-")])
            # Preserve the administrator's GRUB menu policy. Hiding recovery
            # entries automatically would undermine the recovery mechanism.
        elif hook == "plymouth-nobara":
            # Never fails the update: without the theme, or if selecting it
            # fails, the previous splash stays and finalize() rebuilds with it.
            switch = select_nobara_theme()
            if switch:
                switched[hook] = switch
        elif hook != "rocm-transition":
            raise UpdateError(f"Unknown migration hook: {hook}")
    return switched


def dkms_status_records(text: str) -> list[dict]:
    """Read DKMS package identities and states, excluding unrelated warnings."""
    pattern = re.compile(r"(?P<name>[^/,\s:]+)/(?P<version>[^,\s]+?)"
                         r"(?:,\s*(?P<kernel>[^,\s]+),\s*(?P<arch>[^,:\s]+))?"
                         r":\s*(?P<status>\S.*)")
    return [match.groupdict() for line in text.splitlines()
            if (match := pattern.fullmatch(line.strip()))]


DKMS_TREE = Path("/var/lib/dkms")
DKMS_SOURCES = Path("/usr/src")


def dkms_package_owned(name: str, version: str) -> bool:
    """Whether an RPM package supplies this DKMS module's source.

    Modules added by hand (an upstream install.sh, dkms add on a git
    checkout) aren't, and nothing updates them for new kernels.
    """
    paths = []
    for path in (DKMS_TREE / name / version / "source", DKMS_SOURCES / f"{name}-{version}"):
        try:
            if path.exists():
                paths.append(path.resolve())
        except OSError:
            continue
    return any(subprocess.run(["rpm", "-qf", "--quiet", str(path)], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0 for path in dict.fromkeys(paths))


def validate_boot(packages: list[dict], *, rebuild_all: bool = False, preserved_kernels=()) -> list[dict]:
    """Rebuild and check modules and boot files; return the skipped DKMS modules.

    A DKMS module that no package owns and that fails to build for a kernel
    is skipped for that kernel instead of failing the update: it keeps
    working on the kernels it already built for.
    """
    skipped = []
    kernels = set()
    incoming_boot_kernels = set()
    for item in packages:
        if item["action"] in {"Install", "Upgrade", "Reinstall", "Downgrade"} and item["name"] in {
                "kernel", "kernel-core", "kernel-modules", "kernel-modules-core",
                "kernel-eac", "kernel-eac-core", "kernel-eac-modules"}:
            # Ask RPM for the installed package version rather than parsing a
            # possibly epoch-qualified NEVRA with ambiguous hyphens.
            query = subprocess.run(["rpm", "-q", "--qf", "%{VERSION}-%{RELEASE}.%{ARCH}\n", item["nevra"]],
                                   capture_output=True, text=True, check=True)
            kernels.update(query.stdout.splitlines())
            # The EAC kernel is validated, but the update selects the normal one
            if item["name"] in {"kernel", "kernel-core"}:
                incoming_boot_kernels.update(query.stdout.splitlines())
    preserved = set(preserved_kernels)
    required = kernels | (set() if incoming_boot_kernels else {os.uname().release})
    if preserved & required:
        raise UpdateError("Cannot skip module and boot validation for the selected or updated kernel: "
                          + ", ".join(sorted(preserved & required)) + ". Prepare the update again from the kernel you intend to use.")
    modules_changed = any(item["action"] in {"Install", "Upgrade", "Reinstall", "Downgrade"}
                          and any(part in item["name"] for part in ("dkms", "akmod", "kmod", "dracut"))
                          for item in packages)
    if modules_changed or rebuild_all:
        # A running kernel can differ from the selected/default kernel.
        # Rebuild installed bootable kernels, except legacy fallbacks whose
        # unavailable development packages were identified during preparation.
        kernels.update(installed_boot_kernels())
    for kernel in sorted(kernels & preserved):
        LOG.warning("Leaving existing modules and boot files unchanged for retained kernel %s, as planned: matching development files are unavailable.", kernel)
    kernels -= preserved
    for kernel in sorted(kernels):
        if not re.fullmatch(r"[A-Za-z0-9_.+~-]+", kernel):
            raise UpdateError("Invalid target kernel version.")
        # EAC kernels load only Nobara-signed modules: DKMS and akmods don't
        # serve them (no development files), only the boot files are checked.
        if eac_kernel(kernel):
            LOG.info("Skipping DKMS and akmods for Easy Anti-Cheat kernel %s.", kernel)
        elif shutil.which("dkms"):
            environment = dict(os.environ, LC_ALL="C.UTF-8")
            architecture = os.uname().machine
            before = subprocess.run(["dkms", "status"], capture_output=True, text=True,
                                    check=True, env=environment).stdout
            records = dkms_status_records(before)
            expected = {record["name"] for record in records}
            if expected and not (Path("/usr/lib/modules") / kernel / "build/Makefile").is_file():
                raise UpdateError(f"Kernel development files are missing for {kernel}.")
            failure = None
            try:
                run(["dkms", "autoinstall", "-k", kernel])
            except UpdateError as error:
                # DKMS builds every module before reporting; decide below
                # whether the modules that failed may be skipped.
                failure = error
            after = subprocess.run(["dkms", "status", "-k", kernel, "-a", architecture],
                                   capture_output=True, text=True, check=True, env=environment).stdout
            detail = after.strip() or "No DKMS status entries were returned."
            LOG.info("DKMS status for %s (%s):\n%s", kernel, architecture, detail)
            # DKMS saves the original in-tree module when a driver replaces it.
            # That annotation is informational; missing/differing module files
            # and unknown annotations must still block boot validation. DKMS
            # itself resolves BUILT_MODULE_NAME/DEST_MODULE_NAME, so compare its
            # package identity rather than guessing a .ko name from the package.
            installed = {record["name"] for record in dkms_status_records(after)
                         if record["kernel"] == kernel and record["arch"] == architecture
                         and record["status"] in {"installed", "installed (Original modules exist)"}}
            missing = expected - installed
            versions = {name: sorted({record["version"] for record in records if record["name"] == name})
                        for name in missing}
            unowned = {name for name in missing
                       if not any(dkms_package_owned(name, version) for version in versions[name])}
            if missing - unowned:
                raise UpdateError(f"DKMS did not confirm a clean installed state for kernel {kernel}: "
                                  f"{', '.join(sorted(expected - installed))}\nReported DKMS status:\n{detail}")
            if failure and not missing:
                raise failure
            for name in sorted(missing):
                LOG.warning("Skipping DKMS module %s %s for kernel %s: it did not build, and no package "
                            "provides it, so nothing would update it. It keeps working on the kernels it "
                            "already built for.", name, ", ".join(versions[name]), kernel)
                skipped.extend(dict(name=name, version=version, kernel=kernel) for version in versions[name])
        if not eac_kernel(kernel) and shutil.which("akmods"):
            run(["akmods", "--force", "--kernels", kernel])
        if not eac_kernel(kernel) and subprocess.run(["rpm", "-q", "dkms-nvidia"], stdout=subprocess.DEVNULL,
                                                     stderr=subprocess.DEVNULL).returncode == 0:
            run(["modinfo", "-k", kernel, "nvidia"])
        ensure_grub_kernel(kernel, run)
        temporary = Path("/boot") / (".nobara-initramfs-" + kernel + ".img")
        try:
            # This backend selects GRUB split-image entries. A dracut config
            # requesting UEFI output must not silently turn the initrd into a UKI.
            run(["dracut", "--force", "--no-uefi", "--kver", kernel, str(temporary)])
            run(["lsinitrd", str(temporary)])
            os.replace(temporary, Path("/boot") / ("initramfs-" + kernel + ".img"))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Could not remove temporary initramfs %s.", temporary, exc_info=True)
        validate_grub_initramfs(kernel, run)
    os.sync()
    return skipped



MICROCODE_PACKAGES = {"microcode_ctl", "amd-ucode-firmware"}


def real_reboot_reasons(state: dict, *, running: str | None = None) -> list[str]:
    """Why the updated system needs a full restart; empty if a soft reboot is enough.

    A soft reboot restarts userspace on the running kernel with its loaded
    modules, sysctl state and microcode. It is used only when those still
    match the updated system.
    """
    running = running or os.uname().release
    reasons = []
    kernel = state.get("boot_selection", {}).get("kernel") or newest_updated_kernel(state.get("packages", []))
    if kernel and kernel != running:
        reasons.append(f"The updated system boots kernel {kernel}")
    if state.get("booted_kernel") != running:
        reasons.append("Installation ran on a different kernel than the one recorded")
    elif not state.get("booted_modules") or module_tree_digest(running) != state["booted_modules"]:
        reasons.append(f"Kernel modules for {running} changed")
    if state.get("source_release") != state.get("target_release"):
        reasons.append("Nobara release upgrade")
    if state.get("migrations", {}).get("hooks"):
        reasons.append("System configuration fixups")
    names = {p["name"] for p in state.get("packages", []) if p.get("action") != "Reason Change"}
    drivers = sorted(n for n in names if "nvidia" in n or n.startswith(("kmod-", "akmod-", "dkms-")) or n in {"dkms", "akmods"})
    if drivers:
        reasons.append("Kernel driver packages: " + ", ".join(drivers))
    if names & MICROCODE_PACKAGES:
        reasons.append("CPU microcode")
    if not policy()["soft_reboot"]:
        reasons.append("Soft reboots are disabled in /etc/nobara-updater/offline.json")
    return reasons


def leave_offline_mode(root: Path = STATE_DIR) -> None:
    """End offline mode after a successful installation: soft reboot or restart.

    /run survives a soft reboot. Clear what only offline mode may use, and
    use up the trial boot that GRUB would otherwise consume.
    """
    with update_lock(root):
        state = read_state(root)
        # Postponed before installing (low battery): nothing changed
        postponed = state.get("status") == "ready" and bool(state.get("postponed")) and not state.get("started")
        shutdown = power_off_requested()
        # A shutdown leaves the trial boot armed: GRUB starts the updated
        # system at the next power-on, as after a normal restart.
        soft = not shutdown and state.get("status") == "awaiting-boot" and state.get("restart") == "soft"
        if soft and not prepare_soft_return():
            # Automatic login only happens after a real restart. The trial
            # boot is still armed, so GRUB starts the updated system.
            soft = False
        if soft:
            try:
                consume_trial(state.get("recovery", {}))
                run(["systemctl", "unmask", "--runtime", "ctrl-alt-del.target", "packagekit.service"])
                Path("/run/nobara-updater-offline").unlink(missing_ok=True)
                write_state(root, state, state["status"], soft_returned=True)
            except Exception:
                LOG.warning("Could not prepare a soft reboot; restarting normally.", exc_info=True)
                soft = False
                rearm_trial(state)
    if postponed:
        return_unchanged(root)
        return
    if shutdown and power_off():
        return
    if soft:
        LOG.info("Returning to the updated system with a soft reboot.")
        if subprocess.run(["systemctl", "--no-block", "soft-reboot"]).returncode == 0:
            return
        LOG.warning("A soft reboot is not available; restarting normally.")
        with update_lock(root):
            rearm_trial(read_state(root))
    run(["systemctl", "--no-block", "reboot"])


def rearm_trial(state: dict) -> None:
    """Let GRUB boot the updated system once after all; without it, the saved system boots."""
    if not state.get("trial_entry") or not state.get("recovery", {}).get("created"):
        return
    try:
        trial_boot(state["recovery"], state["trial_entry"])
    except Exception:
        LOG.warning("Could not arm the updated system's boot; the saved system starts instead and the update "
                    "can be retried from there.", exc_info=True)


def finalize(root: Path = STATE_DIR, *, installer: bool = False, live: bool = False) -> None:
    if installer and not in_installer_root():
        raise UpdateError("Installer validation requires an actual chroot target.")
    with update_lock(root):
        state = read_state(root)
        if state.get("status") != ("validating-live" if live else "validating"):
            raise UpdateError("The update is not ready for post-install validation.")
        if bool(state.get("installer")) != installer:
            raise UpdateError("The saved transaction belongs to a different update mode.")
        if live and (installer or state.get("execution", {}).get("mode") != "live"
                     or state["source_release"] != state["target_release"] or state["migrations"]["hooks"]):
            raise UpdateError("The saved transaction is not eligible for live installation.")
        switched = {}
        try:
            job = job_directory(state, root)
            verify_files(job, state["files"])
            if live:
                LOG.info("Checking the installed application updates.")
            elif installer:
                LOG.info("Checking the updated system and building boot files. Keep the computer powered on.")
            else:
                # execute() execs a fresh interpreter after the transaction.
                # Restore the display state without resetting it to zero.
                SPLASH.start(release_upgrade=state["source_release"] != state["target_release"], percent=90)
                announce("Checking the updated system and building boot files. Keep the computer powered on.")
            switched = apply_hooks(state["migrations"]["hooks"])
            normal_entry = None
            if not live:
                if not installer:
                    # Feed the active root to dracut/kernel-install, including
                    # when this transaction runs from a prior recovery clone.
                    normal_entry = synchronize_boot_root()
                skipped = validate_boot(state["packages"], rebuild_all=any(hook.startswith("plymouth-") for hook in state["migrations"]["hooks"]),
                                        preserved_kernels=state.get("preserved_kernels", []))
                # Shown at the desktop once the updated system is confirmed.
                state["dkms_skipped"] = skipped
            # A successful DNF exit must actually have installed every planned
            # inbound RPM (including ordinary updates within the same release).
            for item in state["packages"]:
                if item["action"] in {"Install", "Upgrade", "Downgrade", "Reinstall"}:
                    run(["rpm", "-q", item["nevra"]])
            check_installed_packages()
            if os_release() != state["target_release"]:
                raise UpdateError("Installed release does not match the prepared release.")
            if not live:
                kernel = newest_updated_kernel(state["packages"])
                if kernel or normal_entry or state.get("preserved_kernels"):
                    kernel = kernel or os.uname().release
                    # A driver-only update can leave an obsolete fallback
                    # unchanged. Select the kernel we validated, even when
                    # GRUB was previously pinned to that legacy fallback.
                    # Pin only after all installation/driver/boot checks pass.
                    # Save the exact expectation for confirmation next boot.
                    # Keep recovery armed throughout validation. Package hooks
                    # may alter saved_entry, but our independent GRUB fallback
                    # remains active until the updated boot is confirmed.
                    selection = ({"kernel": kernel, "entry": kernel_entry(kernel), "loader": "grub"}
                                 if state.get("recovery", {}).get("created") else pin_kernel(kernel))
                    write_state(root, state, "validating", boot_selection=selection)
                    if normal_entry:
                        state["normal_boot_entry"] = selection["entry"]
            status = "live-complete" if live else ("installer-complete" if installer else "awaiting-boot")
            write_state(root, state, status, installed_fingerprint=rpm_fingerprint())
            if not live and not installer and state.get("recovery", {}).get("created"):
                entry = state.get("boot_selection", {}).get("entry") or Path(state["recovery"]["entry"]).stem
                write_state(root, state, status, trial_entry=entry)
                trial_boot(state["recovery"], entry)
            if not live and not installer:
                reasons = real_reboot_reasons(state)
                write_state(root, state, status, restart="reboot" if reasons else "soft", restart_reasons=reasons)
                LOG.info("Leaving offline mode with %s.", "a shutdown, as requested" if power_off_requested()
                         else "a restart: " + "; ".join(reasons) if reasons
                         else "a soft reboot: the running kernel and its modules are unchanged")
            if live:
                LOG.info("Application installation and validation finished.")
            elif installer:
                LOG.info("Target installation validated. Returning to the installer.")
            else:
                announce("Installation and boot-file validation finished. "
                         + ("Shutting down…" if power_off_requested() else "Restarting…"), percent=100)
            if isinstance(switched, dict) and "plymouth-nobara" in switched:
                # Last step: boot images now hold the theme. Never switch this
                # system again, even if somebody selects BGRT later on purpose.
                # A missing marker is harmless: the theme is no longer BGRT.
                from .update_migrations import NOBARA_THEME_MARKER
                try:
                    atomic_json(root / Path(NOBARA_THEME_MARKER).name,
                                dict(theme="nobara", previous=switched["plymouth-nobara"]["theme"] or "default"))
                except OSError:
                    LOG.warning("Could not record the boot splash migration.", exc_info=True)
            if "rsyslog-logs" in state["migrations"]["hooks"]:
                # Never remove rsyslog again once somebody reinstalls it.
                from .update_migrations import RSYSLOG_MARKER
                try:
                    atomic_json(root / Path(RSYSLOG_MARKER).name, dict(rsyslog="removed"))
                except OSError:
                    LOG.warning("Could not record the rsyslog removal.", exc_info=True)
            if "plasma-login" in state["migrations"]["hooks"]:
                # Never replace SDDM again once somebody reinstalls it.
                from .update_migrations import PLASMA_LOGIN_MARKER
                try:
                    atomic_json(root / Path(PLASMA_LOGIN_MARKER).name, dict(display_manager="plasmalogin"))
                except OSError:
                    LOG.warning("Could not record the Plasma Login migration.", exc_info=True)
            if not live and not installer:
                # Last step: from here on, the service being stopped by the
                # restart it requests is expected (installation_finished).
                write_state(root, state, status, finalized_job=state["job"])
        except Exception as error:
            if isinstance(switched, dict) and "plymouth-nobara" in switched:
                # Boot images may not have been rebuilt: return to the old theme.
                restore_plymouth_config(switched["plymouth-nobara"]["config"], switched["plymouth-nobara"]["previous"])
            if live:
                write_state(root, state, "failed", error=str(error))
            raise


def stop_recovery_loop(root: Path, state: dict) -> bool:
    from .update_recovery import recovery_reboot_attempted
    if not (state.get("started") and state.get("recovery", {}).get("created")):
        return False
    if not recovery_reboot_attempted(state["recovery"]):
        return False
    if (state.get("recovery_retry_ready") and state.get("recovery_retry_boot_id")
            == Path("/proc/sys/kernel/random/boot_id").read_text().strip()):
        # Re-running confirmation in this session must not lose the explicit
        # restart request. On a later boot, only the recovery marker can confirm.
        return True
    message = ("Automatic recovery did not reach a confirmed recovered system. "
               "Further automatic restarts have been stopped. The update is not confirmed; "
               "preserve the recovery snapshots and boot entries, open System Update Recovery "
               "or run nobara-sync recovery-report, and share the report with Nobara support.")
    write_state(root, state, "interrupted", recovery_blocked=True, recovery_retry_ready=False, error=message)
    LOG.error("%s", message)
    try:
        publish_failure(state)
    except Exception:
        LOG.exception("Could not publish the recovery failure report; automatic restarts remain stopped.")
    return True


class NoRollbackError(UpdateError):
    """Installation failed without a snapshot; only a normal start is left to try."""


NO_ROLLBACK_FAILURE = (
    "The update did not finish, and this system has no automatic rollback. The update will not "
    "run again: restart to start the system normally. Enter the root password and run systemctl "
    "reboot, or press Ctrl+Alt+Delete 7 times within 2 seconds. If the newest kernel does not "
    "start, choose an older one in the GRUB menu (press Esc while the computer starts if the menu "
    "is hidden). At the desktop, run nobara-sync recovery-report, then sudo nobara-sync "
    "retry-update after any repairs. Use recovery media only if no boot entry starts.")


def recover(root: Path = STATE_DIR) -> bool:
    """Return True only when a guarded recovery restart is needed."""
    if installation_finished(read_state(root)):
        # OnFailure after the offline service was stopped by the restart or
        # shutdown it requested itself (nobara-core-packages#192). The update
        # finished: never mark it interrupted or select the saved system, and
        # do not request another restart. The next boot confirms it.
        LOG.info("The update had finished installing; its service was stopped by the requested restart. "
                 "Nothing to recover.")
        return False
    if not recover_locked(root):
        if offline_boot():
            # Nothing was installed, but nothing else ends offline mode: the
            # trigger that system-update-cleanup.service needs is already gone.
            return_unchanged(root)
        return False
    return True


def offline_boot() -> bool:
    """Whether this boot (or soft reboot) is running the offline update target."""
    if Path("/run/nobara-updater-offline").exists():
        return True
    try:
        result = subprocess.run(["systemctl", "show", "--property=ActiveState", "--value", "system-update.target"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() in {"active", "activating"}


def return_unchanged(root: Path = STATE_DIR) -> None:
    """Leave offline mode after a failure before any package changed.

    No rollback or GRUB change is involved, so a soft reboot is safe; the
    desktop reports the saved failure.
    """
    if power_off_requested():
        LOG.warning("The update stopped before changing the system.")
        if power_off():
            return
        run(["systemctl", "--no-block", "reboot"])
        return
    LOG.warning("The update stopped before changing the system; returning to the desktop.")
    try:
        run(["systemctl", "unmask", "--runtime", "ctrl-alt-del.target", "packagekit.service"])
        Path("/run/nobara-updater-offline").unlink(missing_ok=True)
    except Exception:
        LOG.warning("Could not clear offline mode; restarting normally.", exc_info=True)
    else:
        if (policy()["soft_reboot"] and prepare_soft_return()
                and subprocess.run(["systemctl", "--no-block", "soft-reboot"]).returncode == 0):
            return
    run(["systemctl", "--no-block", "reboot"])


def recover_locked(root: Path) -> bool:
    with update_lock(root):
        state = read_state(root)
        if installation_finished(state):
            LOG.info("The update had finished installing; nothing to recover.")
            return False
        if state.get("status") in {"complete", "recovered", "live-complete"}:
            # A service timeout during optional cleanup must not roll back a
            # confirmed system, especially after its snapshot was retired.
            LOG.warning("Ignoring recovery request after successful confirmation; inspect the cleanup log instead.")
            return False
        if not state.get("started"):
            if TRIGGER.is_symlink() and TRIGGER.resolve() == root.resolve():
                TRIGGER.unlink()
            # A preparation/check failure leaves the original system usable.
            return False
        if stop_recovery_loop(root, state):
            return False
        recovery = state.get("recovery", {})
        if recovery.get("created"):
            SPLASH.recovery()
            announce("The update failed. Shutting down; the previous system starts when the computer is turned on."
                     if power_off_requested() else "The update failed. Restarting into the previous system.")
            write_state(root, state, "recovering")
            select_recovery(recovery)
            return True
        else:
            write_state(root, state, "interrupted", error=state.get("error", "Offline installation failed."))
            # execute() removed the trigger before installing, and confirm_boot
            # lets a failed update without rollback start normally. A restart
            # is all most of these failures need; recovery media is the last resort.
            raise NoRollbackError(NO_ROLLBACK_FAILURE)


def maintain_btrfs_root(root: Path, state: dict) -> bool:
    """Layout maintenance is optional; failure must not undo a confirmed boot."""
    from .update_btrfs import restore_root_layout
    try:
        restored = restore_root_layout(root, state)
        if restored:
            # A legacy completed job may already have retired all its rollback
            # snapshots. The displaced original root now needs cleanup too.
            recovery = dict(state.get("recovery", {}), created=True, uuid=restored["uuid"])
            write_state(root, state, state["status"], btrfs_root_layout=restored,
                        recovery=recovery, recovery_cleanup_complete=False)
        return True
    except Exception:
        LOG.exception("The system is usable, but its original Btrfs root layout could not be restored; maintenance will retry on the next boot or updater run.")
        return False


def cleanup_confirmed_update(root: Path, state: dict) -> None:
    """Cleanup failures never undo confirmation; retry them on a later boot."""
    if not maintain_btrfs_root(root, state):
        return
    if state.get("recovery_cleanup_complete"):
        cleanup_boot_archives(root, state)
        retain_kernels_once(root, state)
        refresh_rescue(root, state)
        return
    try:
        if state["status"] == "recovered":
            if not state.get("recovery_report"):
                # Do not discard the only failed-boot diagnostics if importing
                # them into the recovered root previously failed.
                report = publish_recovery(state["job"])
                write_state(root, state, "recovered", recovery_report=state["job"], failure_detail=report["error"])
        else:
            resolve_notice()
        if state["status"] == "recovered" and "abandoned_kernels" not in state:
            # prune_recovery removes the disabled entries listing them. Save
            # the list first, so a cleanup retried on a later boot has it too.
            write_state(root, state, "recovered", abandoned_kernels=abandoned_kernel_versions(state["job"]))
        prune_recovery(state.get("recovery", {}), state["job"], state_root=root)
        if state["status"] == "recovered":
            # The failed root is retired: its kernels' images only take /boot space
            try:
                retire_abandoned_kernels(state["job"], state.get("abandoned_kernels", []))
            except Exception:
                LOG.warning("Could not remove the failed update's kernel files from /boot; "
                            "remove them with kernel-install remove <version>.", exc_info=True)
        prune_payloads(root)
        write_state(root, state, state["status"], recovery_cleanup_complete=True)
        cleanup_boot_archives(root, state)
        retain_kernels_once(root, state)
        refresh_rescue(root, state)
    except Exception:
        LOG.exception("System boot confirmed, but recovery cleanup could not finish; it will retry on the next boot.")


def refresh_rescue(root: Path, state: dict) -> None:
    """Once per completed update with a new kernel: rescue image from the previous kernel.

    Runs after retention cleanup, so it never builds from a kernel about to
    be removed. Tried once per update: a failure leaves the current rescue
    image in place and is not repeated on every boot.
    """
    if state.get("status") != "complete" or state.get("rescue_refreshed"):
        return
    try:
        updated = inbound_kernel_versions(state.get("packages", []))
        if updated:
            refresh_rescue_image(updated)
    except Exception as error:
        LOG.warning("Kept the current rescue image; rebuilding it from the previous kernel failed: %s", error)
    write_state(root, state, state["status"], rescue_refreshed=True)


def prune_kernel_packages(*, obsolete_kernels=()) -> None:
    # execute() must not load libdnf5 into its parent interpreter before the
    # native replay process potentially upgrades that library and Python.
    from .update_retention import prune_kernel_packages as prune
    prune(obsolete_kernels=obsolete_kernels)


def free_boot_space(packages, shortfall: int) -> list[str]:
    from .update_retention import free_boot_space as free
    return free(packages, shortfall)


def kernel_cleanup_allowed(state: dict, *, recovered: bool = False) -> bool:
    """No installation, recovery or boot trial depends on the installed kernels.

    recovered also accepts a rolled-back system whose recovery cleanup is
    complete (checked below); routine retention leaves such systems alone.
    """
    status = state.get("status")
    if status not in {"complete", "unchanged", "live-complete", "idle"} | ({"recovered"} if recovered else set()) and not (
            status == "failed" and not state.get("started")):
        return False
    if state.get("recovery", {}).get("created") and not state.get("recovery_cleanup_complete"):
        return False
    if (TRIGGER.is_symlink() or TRIGGER.exists()
            or Path("/etc/nobara-updater-recovery.json").exists()):
        return False
    environment = grub_environment()
    return not (any(environment.get(key) for key in ("nobara_fallback", "nobara_trial", "next_entry"))
                or environment.get("saved_entry", "").startswith("nobara-recovery-"))


def cleanup_kernel_retention(state: dict) -> bool:
    """Keep installation/recovery protected; cleanup never invalidates a boot.

    Besides confirmed boots, this runs before every preparation, so systems
    that never completed an update with this policy (idle, or a preparation
    that failed before changing packages, e.g. for lack of /boot space)
    are brought to the retention policy before anything is planned. Returns
    whether the policy was applied.
    """
    try:
        if kernel_cleanup_allowed(state):
            prune_kernel_packages(obsolete_kernels=state.get("preserved_kernels", []))
            return True
    except Exception as error:
        LOG.warning("Old-kernel cleanup deferred; it will retry on a later boot or updater run: %s", error)
    return False


def retain_kernels_once(root: Path, state: dict) -> None:
    """Apply kernel retention once per confirmed job, not on every boot.

    A kernel installed by hand after that stays until the next update's
    preparation (nobara-core-packages#166).
    """
    if not state.get("kernel_retention_done") and cleanup_kernel_retention(state):
        write_state(root, state, state["status"], kernel_retention_done=True)


def make_boot_room(previous: dict, error: BootSpaceError) -> bool:
    """Retire the kernels an update replaces when /boot cannot hold it; True if any went."""
    try:
        # The update being prepared needs the room, also right after a
        # rollback, which is when unbootable kernels are left on /boot.
        if not kernel_cleanup_allowed(previous, recovered=True):
            return False
        # Kernels nothing can boot go first, such as those a rollback left on
        # /boot; then the kernels this update replaces, as few as still needed.
        before = shutil.disk_usage("/boot").free
        unreachable = retire_unreachable_kernels()
        remaining = error.shortfall - (shutil.disk_usage("/boot").free - before)
        if remaining <= 0:
            return bool(unreachable)
        return bool(free_boot_space(error.incoming, remaining)) or bool(unreachable)
    except Exception as failure:
        LOG.warning("Could not free /boot by retiring replaced kernels: %s", failure)
        return False


def confirm_boot(root: Path = STATE_DIR) -> None:
    with update_lock(root):
        state = read_state(root)
        from .update_btrfs import JOURNAL
        if ((root / JOURNAL).exists() and state.get("status") not in ACTIVE
                and (not state.get("started") or state.get("status") in {"complete", "recovered", "live-complete"})):
            if not maintain_btrfs_root(root, state):
                return
        marker = Path("/etc/nobara-updater-recovery.json")
        if marker.exists():
            recovery = json.loads(marker.read_text())
            # Only mark the snapshot's original job as recovered. Subsequent
            # updates from the recovered root have their own independent jobs.
            if state.get("job") == recovery["job"]:
                # Snapshot state predates create_recovery's return. /boot holds
                # the trusted entry copies even if RPM hooks rewrote active BLS.
                saved_recovery = dict(state.get("recovery", {}), created=True,
                                      entry_id="nobara-recovery-" + recovery["job"])
                # If validation fails here, preserve the real rollback state
                # and its /boot diagnostics instead of treating the snapshot's
                # pre-install state as an update that never started.
                write_state(root, state, "recovering", started=True, recovery=saved_recovery)
                restore_recovery_entry(saved_recovery)
                entry = (recovery["restored_entry"] if recovery.get("backend") == "lvm"
                         else "nobara-recovery-" + recovery["job"])
                if recovery.get("backend") != "lvm":
                    entry = synchronize_boot_root(recovery_entry=entry) or entry
                reconcile_recovered_kernels(recovery["job"], entry)
                confirm_trial(entry)
                try:
                    report = publish_recovery(recovery["job"])
                    state["failure_detail"] = report["error"]
                    state["recovery_report"] = recovery["job"]
                except Exception:
                    # Lack of report storage must not undo a successful recovery.
                    LOG.exception("System restored, but the recovery report could not be published.")
                write_state(root, state, "recovered", started=False, recovery_blocked=False, recovery_retry_ready=False,
                            recovery_boot=recovery, normal_boot_entry=entry, error="The previous system was restored.",
                            # The snapshot captured state before create_recovery
                            # returned and recorded created=True in the origin.
                            recovery=dict(state.get("recovery", {}), created=True,
                                          entry_id="nobara-recovery-" + recovery["job"]))
                marker.unlink()
                cleanup_confirmed_update(root, state)
                return
        if state.get("status") in {"complete", "recovered"}:
            # Upgrade the older behavior which left a confirmed Btrfs root
            # behind a "previous system" entry. Never override another job's
            # armed rollback/trial while repairing an already completed job.
            if not grub_environment().get("nobara_fallback"):
                if not state.get("normal_boot_entry"):
                    entry = synchronize_boot_root()
                    if entry:
                        confirm_trial(entry)
                        write_state(root, state, state["status"], normal_boot_entry=entry, trial_entry=entry)
                cleanup_confirmed_update(root, state)
            return
        if state.get("status") in {"unchanged", "live-complete"}:
            if maintain_btrfs_root(root, state):
                if state.get("btrfs_root_layout") and not state.get("recovery_cleanup_complete"):
                    cleanup_confirmed_update(root, state)
                else:
                    cleanup_boot_archives(root, state)
                    retain_kernels_once(root, state)
            return
        if stop_recovery_loop(root, state):
            return
        if state.get("status") in {"ready", "scheduled"} and not state.get("started"):
            reconcile_pending(root, state)
            return
        if state.get("status") in {"installing-live", "validating-live"}:
            phase = "Early updater/helper upgrade" if state.get("early_upgrade") else "Application installation"
            write_state(root, state, "interrupted", error=phase + " was interrupted. Inspect the update log before retrying.")
            # Application-only failure must not start the boot-recovery
            # service or force the otherwise usable desktop into emergency.
            LOG.error("%s", state["error"])
            publish_failure(state)
            return
        if state.get("status") in {"installing", "validating", "recovering"}:
            write_state(root, state, "interrupted", error="The previous update did not finish.")
            if state.get("recovery", {}).get("created"):
                raise UpdateError(state["error"])
        if state.get("status") in {"failed", "interrupted"} and not state.get("recovery", {}).get("created"):
            # With no rollback target, allow normal startup to continue and
            # surface the failure at the desktop. Keep started=True so a
            # partial transaction is not silently retried or called complete.
            publish_failure(state)
            LOG.error("%s", state.get("error", "The update did not complete."))
            return
        if state.get("status") not in {"awaiting-boot", "installer-complete"}:
            return
        validate_running_update(state)
        if state.get("trial_entry"):
            confirm_trial(state["trial_entry"])
        write_state(root, state, "complete")
        Path("/etc/nobara/newinstall").unlink(missing_ok=True)
        if state.get("dkms_skipped"):
            try:
                publish_dkms_notice(state["job"], state["dkms_skipped"])
            except OSError:
                LOG.warning("Could not save the notice about skipped DKMS modules.", exc_info=True)
        LOG.info("%s", status_message(state))
        cleanup_confirmed_update(root, state)


def validate_running_update(state: dict) -> None:
    """Normal startup checks, also required for an explicit confirmation retry."""
    if os_release() != state["target_release"]:
        raise UpdateError("The system booted into a different release than expected.")
    expected_kernel = state.get("boot_selection", {}).get("kernel")
    if expected_kernel and os.uname().release != expected_kernel:
        raise UpdateError(f"The system booted kernel {os.uname().release}, but this update selected {expected_kernel}.")
    # finalize() already checked every installed dependency and duplicate
    # before saving this inventory. Repeating DNF's per-package RPM checks
    # on a cold boot can take minutes on an HDD and used to exceed the
    # confirmation service's deadline. Reuse that result only if RPM can
    # still read the same complete inventory (including install times).
    LOG.info("Checking whether the installed package inventory changed since validation.")
    validated = state.get("installed_fingerprint")
    if validated and rpm_fingerprint() == validated:
        LOG.info("Installed packages match the inventory validated before restart.")
    else:
        LOG.info("Package inventory changed or no saved validation is available; checking dependencies again.")
        check_installed_packages()
    if not (Path("/usr/lib/modules") / os.uname().release).is_dir():
        raise UpdateError("Modules for the running kernel are missing.")
    # A desktop install must at least reach its login manager before its
    # recovery protection is retired. This does not certify every GPU or
    # application workload; those still need normal release testing.
    if Path("/etc/systemd/system/display-manager.service").exists() and booting_graphical():
        run(["systemctl", "is-active", "--quiet", "display-manager.service"])


def booting_graphical() -> bool:
    """Whether this boot is starting graphical.target.

    A headless install can keep its login manager enabled while booting
    multi-user.target (set as default or chosen on the kernel command line).
    systemd then never starts the login manager, which is not an update
    failure.

    Targets never report "activating". The confirmation service is wanted
    by multi-user.target, which graphical.target is ordered after, so during
    boot graphical.target is still inactive with only a queued start job.
    That job, not the active state, is what marks a graphical boot. An active
    graphical.target covers a later manual confirm-update.
    """
    try:
        result = subprocess.run(["systemctl", "show", "--value", "--property=ActiveState", "graphical.target"],
                                capture_output=True, text=True, check=True, timeout=30)
        state = result.stdout.strip()
        if state in {"active", "activating", "reloading"}:
            return True
        jobs = subprocess.run(["systemctl", "list-jobs", "--no-legend", "--no-pager", "graphical.target"],
                              capture_output=True, text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        LOG.warning("Could not read the boot target state; requiring the login manager: %s", error)
        return True
    # Lines are "JOB UNIT TYPE STATE"; a queued stop is not a graphical boot.
    if any(line.split()[1:3] == ["graphical.target", "start"] for line in jobs.stdout.splitlines()):
        return True
    LOG.info("This boot is not starting graphical.target (%s, no start job queued); "
             "the login manager check is skipped.", state or "unknown")
    return False
