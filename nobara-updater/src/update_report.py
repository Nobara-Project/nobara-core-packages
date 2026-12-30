"""Bounded diagnostics that survive rollback; publishing never uploads them."""
from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
import time

from .update_state import STATE_DIR, UpdateError, atomic_json, installation_finished
from .update_origins import annotate_failure

BOOT_REPORTS = Path("/boot/nobara-updater")
REPORTS = Path("/var/lib/nobara-updater-reports")
DKMS_LOG_ROOT = Path("/var/lib/dkms")
CMDLINE = Path("/proc/cmdline")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
LIMIT = 1024 * 1024
LOG = logging.getLogger(__name__)
PACKAGE_GUIDANCE = """How packages are handled
The updater uses DNF distro-sync, which can upgrade or downgrade packages
according to repository priorities, available versions, and dependencies.

Locally installed RPMs follow normal repository updates, including RPMs
installed from local files or URLs and packages with no recorded repository
origin. Distro-sync can upgrade, downgrade, or replace them through RPM
Obsoletes. A custom build with the same version as a repository package is
not automatically reinstalled. A local-only package is not removed merely
because no repository provides it. Repository priorities, explicit exclusions
and versionlocks, and dependency/removal checks still apply.
Source installations outside the RPM database are not managed or automatically
updated by DNF.

Third-party repository packages remain eligible for replacement by a Nobara
build. Repository priorities and dependencies still apply; a newer version
alone does not override repository priority. Conflicts can occur regardless
of which repository has higher priority.

When failure evidence identifies an affected local or third-party package,
this report names it and its recorded origin. Where an enabled Nobara
repository supplies a counterpart, the report also names that repository.
An unknown origin is reported as unverified. An unrelated local or third-party
package is not blamed merely because it is installed.
"""
SHARING_GUIDANCE = """Sharing logs
Save the .tar.gz report even when offline. Developers can extract README.txt
and update.log with an archive manager. When online, Upload logs sends the
text report to paste.nobaraproject.org using pbcli and gives you a link to
share. Nothing is uploaded automatically. Review the log before sharing;
it can contain package names, repository URLs and local file paths.
"""


def valid_job(job: str) -> str:
    if not isinstance(job, str) or not re.fullmatch(r"[a-f0-9]{32}", job):
        raise UpdateError("Invalid recovery report identifier.")
    return job


def report_directory(state: dict) -> Path:
    job = valid_job(state["job"])
    return (BOOT_REPORTS / job if state.get("recovery", {}).get("created")
            else STATE_DIR / "jobs" / job / "diagnostics")


def instructions(recovered: bool, started: bool, *, recovery_blocked: bool = False) -> str:
    if recovery_blocked:
        text = """Automatic recovery did not reach a confirmed recovered system.
Repeated automatic restarts have been stopped. The update is not confirmed,
and reaching the desktop does not mean that rollback succeeded.

What to do next
1. Save this report or upload its logs and share them with Nobara support.
   You can reopen it using System Update Recovery or nobara-sync recovery-report.
2. Preserve the recovery snapshots, boot entries and updater state. Do not
   delete state.json, create /system-update, or repeatedly rerun the update.
3. Run: sudo nobara-sync retry-recovery
   This checks the existing snapshot and archived boot images, repairs its
   boot entry and selects recovery. If it succeeds, save your work and restart
   normally (sudo reboot). It does not install packages or restart immediately.
4. If validation refuses the retry, or recovery still cannot be confirmed,
   share the refreshed report with support. Once recovery is confirmed, fix
   the original update problem there and run the updater again.

If installation finished but confirmation failed solely because the wrong
kernel booted, and you are now running the expected updated kernel on the
original root, sudo nobara-sync confirm-update can revalidate it. It requires
recorded successful installation validation and checks packages, boot files,
the running system and saved recovery before retiring rollback protection.
It refuses partial installations; see RECOVERY.md for the full procedure.

The original failure and recovery diagnostics are included below. Keep the
offline report bundle if an Internet connection is unavailable.
"""
    elif recovered:
        text = """The system update failed and the previous system was restored.
You can continue using this recovered system. The update did not complete.

What to do next
1. Read the error and update log below. System Update Recovery in the
   application menu reopens this report. You can also use:
   nobara-sync recovery-report
2. Fix the reported problem in this recovered system. It is now your active
   system, and your repairs remain part of it.
3. Open DNF App Center and run the updater again to prepare a fresh
   transaction. You can also run: sudo nobara-sync cli
4. Restart if the updater asks you to. The system automatically selects
   offline update mode and attempts installation.
5. If installation succeeds, it restarts into the updated system using the
   selected kernel. If installation or startup validation fails again and
   automatic rollback is available, it returns to the previous system.
6. If the same error persists, save this report or upload the logs and share
   them with Nobara support. Resolve the cause before repeating the update.

You normally do not need to select a boot entry manually. The normal entry
uses your restored system after recovery. Once boot is confirmed, unused
updater rollback snapshots and their recovery entries are removed; your
active system remains in place.
"""
    elif started:
        text = """The system update failed. No automatic rollback was performed.
Some packages may have changed; reaching the desktop does not confirm that the update completed.

What to do next
1. Read the error and update log below before making repairs.
2. Run sudo dnf5 check --dependencies --duplicates to check installed
   dependencies, conflicts, and duplicate versions without changing packages.
3. Repair the reported problem; save this report and ask Nobara support if
   you need help. After repairs, run: sudo nobara-sync retry-update
   This checks the RPM database and dependencies, preserves the failure
   report, and prepares a fresh transaction. It does not replay the old one.
4. Restart only if the updater asks you to. Rebooting alone does not repair
   or retry the failed installation. Do not delete state.json or manually
   create /system-update to bypass the failure.
"""
    else:
        text = """The system update stopped before package installation began. No rollback was needed.

What to do next
1. Read the error and update log below. Preparation can detect conflicts
   before packages change, so entering recovery is not necessary.
2. Fix the reported problem, then open DNF App Center and run the updater
   again. You can also run: sudo nobara-sync cli
3. Restart only if the updater asks you to after preparing the new update.
   If the same failure persists, save this report or upload the logs and
   share them with Nobara support.
"""
    return text + "\n" + PACKAGE_GUIDANCE + "\n" + SHARING_GUIDANCE


def tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - LIMIT))
            return stream.read(LIMIT).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def redact(text: str) -> str:
    # Keep useful diagnostics without publishing URL credentials or common
    # query-string secrets. This is not a guarantee of anonymity.
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", text)
    return re.sub(r"(?i)([?&](?:token|password|secret|key|api_key|access_token)=)[^&\s]+", r"\1[redacted]", text)


def arm_report(state: dict) -> None:
    """Called before RPM writes; use separate /boot when root can roll back."""
    directory = report_directory(state)
    atomic_json(directory / "failure.json", dict(
        job=state["job"], time=time.time(), phase="installation or startup",
        error="The update did not reach successful startup confirmation. It may have been interrupted.",
        source_release=state.get("source_release"), target_release=state.get("target_release"),
        package_origins=state.get("package_origins", [])))
    attach_log(state)


def attach_log(state: dict) -> None:
    if not state.get("job") or not state.get("started"):
        return
    path = report_directory(state) / "failure.log"
    if not path.parent.is_dir():
        return
    logger = logging.getLogger()
    if any(getattr(handler, "baseFilename", None) == str(path) for handler in logger.handlers):
        return
    handler = RotatingFileHandler(path, maxBytes=LIMIT, backupCount=1)
    os.chmod(path, 0o600)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)


def capture_build_logs(directory: Path) -> None:
    """Save only referenced DKMS make.log files before rollback loses them."""
    evidence = "\n".join(tail(directory / name) for name in ("failure.log.1", "failure.log"))
    if not evidence.strip():
        evidence = tail(STATE_DIR / "update.log")
    pattern = re.escape(str(DKMS_LOG_ROOT)) + r"/[A-Za-z0-9_.+/@:-]+/make\.log\b"
    paths = list(dict.fromkeys(re.findall(pattern, evidence)))[-8:]
    if not paths:
        return
    contents = bytearray()
    for filename in paths:
        path = Path(filename)
        try:
            # Never follow a build-directory symlink into unrelated files.
            if not path.resolve().is_relative_to(DKMS_LOG_ROOT.resolve()) or not path.is_file():
                continue
            text = tail(path)
        except OSError as error:
            text = f"Could not read build log: {error}\n"
        header = f"\nDKMS build log: {filename}\n".encode("utf-8")
        budget = LIMIT // len(paths) - len(header)
        if budget > 0:
            contents.extend(header)
            contents.extend(text.encode("utf-8")[-budget:])
    if contents:
        path = directory / "failure-build.log"
        path.write_bytes(contents)
        os.chmod(path, 0o600)


def capture_journal(path: Path) -> None:
    units = ["nobara-updater-prepare.service", "nobara-updater-live.service",
             "nobara-updater-offline.service", "nobara-updater-recovery.service", "nobara-updater-confirm.service"]
    command = ["journalctl", "-b", "--no-pager", "--no-hostname", "-o", "short-iso", "-n", "2000"]
    for unit in units:
        command.extend(["-u", unit])
    note = ""
    with tempfile.TemporaryFile() as output:
        try:
            subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, timeout=15, check=False)
        except subprocess.TimeoutExpired:
            note = "Journal collection timed out after 15 seconds; any partial output is included below.\n"
        except OSError as error:
            note = f"Journal collection was unavailable: {error}\n"
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - (LIMIT - len(note.encode("utf-8")))))
        journal = output.read(LIMIT).decode("utf-8", errors="replace")
    path.write_text(note + journal)
    os.chmod(path, 0o600)


def capture_system_journal(state: dict, phase: str, *, previous: bool = False) -> None:
    """Save boot context outside rollback, without publishing user-session logs.

    Boot offsets describe the journal that is visible now, not necessarily the
    boots that actually occurred: a restored /var/log can hide the failed boot.
    Resolve available offsets to IDs before collecting and label that limitation.
    This is diagnostic only; unavailable journals must never fail an update.
    """
    if not state.get("job"):
        return
    try:
        if phase not in {"installation", "confirmation", "failure", "report"}:
            raise ValueError("Invalid system journal phase")
        directory = report_directory(state)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = directory / (phase + "-system-journal.log")
        if destination.exists():
            return  # Preserve the first attempt, including across later reboots.

        def query(arguments, budget, timeout=2):
            note = ""
            with tempfile.TemporaryFile() as stream:
                try:
                    result = subprocess.run(["journalctl", "--no-pager", "--no-hostname", "--system", *arguments],
                                            stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, check=False,
                                            env=dict(os.environ, LC_ALL="C.UTF-8"))
                    if result.returncode:
                        note = f"[Journal query exited {result.returncode}; output may be unavailable.]\n"
                except subprocess.TimeoutExpired:
                    note = "[Journal collection timed out; partial output follows.]\n"
                except OSError as error:
                    note = f"[Journal collection unavailable: {error}]\n"
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - budget))
                contents = stream.read(budget).decode("utf-8", errors="replace")
            if size > budget:
                note += "[Earlier journal output omitted to limit report size.]\n"
            return note + (contents or "[No matching journal entries were available.]\n")

        try:
            current = BOOT_ID.read_text().strip().replace("-", "")
        except OSError:
            current = ""
        if not re.fullmatch(r"[a-f0-9]{32}", current):
            current = ""
        notes = [f"System boot journal excerpts: {phase}; job {state['job']}",
                 f"Captured at {time.strftime('%Y-%m-%dT%H:%M:%S%z')}; current boot ID: {current or 'unavailable'}",
                 "Includes kernel, system manager, updater, initramfs and login-manager messages.",
                 "User-session journals are excluded. Excerpts are limited by time, entry count and size."]
        boots = [(current or "0", "Current boot at collection time")]
        if previous:
            history = query(["--list-boots", "--quiet", "-n", "3"], 8192, timeout=1)
            notes += ["Available journal boot history:\n" + history,
                      "Previous entries are available journal history, not proof of which boot failed. "
                      "Rollback, volatile storage, rotation or a hard reset may leave the failed boot absent."]
            records = []
            for line in history.splitlines():
                fields = line.split(maxsplit=2)
                if (len(fields) >= 2 and re.fullmatch(r"-\d+", fields[0])
                        and re.fullmatch(r"[a-f0-9]{32}", fields[1]) and fields[1] != current):
                    records.append((int(fields[0]), fields[1]))
            for offset, identifier in sorted(set(records), reverse=True)[:2]:
                boots.append((identifier, f"Available previous boot (offset {offset} at collection time)"))

        matches = ["_TRANSPORT=kernel", "+", "_PID=1"]
        units = ("nobara-updater-offline.service", "nobara-updater-confirm.service", "nobara-updater-recovery.service",
                 "nobara-updater-fallback-reboot.service", "systemd-journald.service", "systemd-udevd.service",
                 "dracut-cmdline.service", "dracut-initqueue.service", "dracut-pre-mount.service",
                 "dracut-mount.service", "dracut-pre-pivot.service", "display-manager.service",
                 "plasmalogin.service", "sddm.service", "gdm.service", "lightdm.service")
        for unit in units:
            matches.extend(["+", "_SYSTEMD_UNIT=" + unit])
        budget = max(1024, (LIMIT - 16384) // len(boots))
        for identifier, label in boots:
            contents = query(["--boot=" + identifier, "-o", "short-iso", "-n", "4000", *matches], budget)
            # Kernel/dracut messages can repeat arbitrary boot arguments. Use
            # the same selector-only policy as the existing boot diagnostics.
            contents = re.sub(r"(?m)(^.*(?:[Cc]ommand line|command line parameters): ?)([^\n]*)",
                              lambda match: match[1] + boot_options(match[2]), contents)
            notes.append(f"\n{label}; boot ID/selector: {identifier}\n{contents}")
        contents = redact("\n".join(notes)).encode("utf-8")
        if len(contents) > LIMIT:
            marker = b"\n[Further journal output omitted to limit report size.]\n"
            contents = contents[:LIMIT - len(marker)] + marker
        # Write privately even if called outside the worker's restrictive umask.
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except Exception:
        LOG.warning("Could not collect system boot journals; preserving update/recovery behavior.", exc_info=True)


def boot_options(text: str) -> str:
    """Publish boot selectors, not arbitrary kernel arguments/secrets."""
    try:
        tokens = shlex.split(text)
    except ValueError:
        return "[unparseable boot options omitted]"
    allowed = {"root", "rootflags", "rootfstype", "rd.luks.uuid", "rd.lvm.lv", "resume",
               "resume_offset", "nobara.rollback", "systemd.unit", "rd.systemd.unit", "BOOT_IMAGE"}
    return shlex.join(token for token in tokens if token.partition("=")[0] in allowed
                      or token in {"ro", "rw", "noresume", "$kernelopts", "$tuned_params"})


def capture_boot_diagnostics(state: dict, phase: str, *, note: str | None = None) -> None:
    """Best-effort bounded boot evidence; never run a repair while collecting it."""
    if not state.get("job"):
        return
    try:
        if phase not in {"failure", "confirm", "recover", "current", "recovery-retry-before", "recovery-retry-after",
                         "confirmation-retry-before", "confirmation-retry-after",
                         "abandon-recovery-before", "abandon-recovery-after"}:
            raise ValueError("Invalid boot diagnostic phase")
        directory = report_directory(state)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = directory / (phase + "-boot.log")
        if phase in {"recovery-retry-before", "confirmation-retry-before", "abandon-recovery-before"} and destination.exists():
            return  # Keep the original broken selection across repeated requests.
        boot = BOOT_REPORTS.parent
        notes = ["Boot diagnostics (only boot-selection fields are included)"]
        if note:
            notes.append(note)

        def read(path, limit=16384):
            try:
                if path.is_symlink() or not path.is_file():
                    return "[missing or symlink]"
                with path.open("r", errors="replace") as stream:
                    return stream.read(limit)
            except OSError as error:
                return f"[unavailable: {error}]"

        def command(args):
            # Bound time and memory even if a boot tool is broken. Collection
            # uses read-only commands and does not consult arbitrary user files.
            with tempfile.TemporaryFile() as stream:
                try:
                    result = subprocess.run(args, stdout=stream, stderr=subprocess.DEVNULL, timeout=3, check=False)
                    if result.returncode:
                        return f"[command exited {result.returncode}]"
                except (OSError, subprocess.TimeoutExpired) as error:
                    return f"[unavailable: {error}]"
                stream.seek(0)
                return stream.read(16384).decode("utf-8", errors="replace")

        notes += ["Boot ID: " + read(BOOT_ID).strip(), "Kernel: " + os.uname().release,
                  "Kernel boot selectors: " + boot_options(read(CMDLINE)),
                  "Updater state: " + json.dumps({key: state[key] for key in
                      ("job", "status", "started", "recovery_blocked", "recovery_retry_ready", "trial_entry", "normal_boot_entry")
                      if key in state}),
                  "Saved recovery: " + json.dumps({key: state.get("recovery", {})[key] for key in
                      ("backend", "created", "uuid", "fsroot", "subvolume", "entry_id", "vg", "lv", "origin_uuid", "snapshot_uuid")
                      if key in state.get("recovery", {})})]
        for mount in ("/", "/boot", "/boot/efi"):
            notes.append("Mounted filesystem " + mount + ":\n" + command(
                ["findmnt", "--json", "--output", "TARGET,SOURCE,FSTYPE,UUID,FSROOT", "--mountpoint", mount]))
        environment = command(["grub2-editenv", str(boot / "grub2/grubenv"), "list"])
        notes.append("GRUB selection:")
        for line in environment.splitlines():
            key, _, value = line.partition("=")
            if key in {"saved_entry", "next_entry", "prev_saved_entry", "tmp_saved_entry", "nobara_fallback", "nobara_trial", "boot_success", "boot_indeterminate"}:
                notes.append(line)
            elif key in {"kernelopts", "tuned_params"}:
                notes.append(key + "=" + boot_options(value))
            elif line.startswith("["):
                notes.append(line)
        # Include both copies: package scripts may have rewritten only the
        # active BLS entry, and the firmware may load a different GRUB config.
        entries = sorted((boot / "loader/entries").glob("*.conf"))[:32]
        entries += [directory / "recovery-entry.conf", directory / "restored-entry.conf"]
        entries += sorted((directory / "disabled-entries").glob("*.conf"))[:16]
        for path in entries:
            if any(parent.is_symlink() for parent in path.parents if parent != boot):
                continue
            notes.append("Boot entry: " + str(path.relative_to(boot) if path.is_relative_to(boot) else path.name))
            for line in read(path).splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0] in {"title", "version", "linux", "initrd", "options"}:
                    notes.append(parts[0] + " " + (boot_options(parts[1]) if parts[0] == "options" else parts[1]))
                elif line.startswith("["):
                    notes.append(line)
        for vendor in ("fedora", "nobara"):
            path = boot / "efi/EFI" / vendor / "grub.cfg"
            notes.append(str(path.relative_to(boot)) + ":")
            for line in read(path).splitlines():
                if re.match(r"\s*(search\s|configfile\s|set\s+(?:prefix|root)=|\[)", line):
                    notes.append(line)
        # Whether GRUB honors saved_entry and the recovery fallback at all;
        # the fallback fragment comes late in a configuration of any length.
        notes.append("grub2/grub.cfg:")
        for line in read(boot / "grub2/grub.cfg", 1024**2).splitlines():
            if re.match(r"\s*(set\s+(?:default|timeout)=|blscfg\b|load_env\b|if \[ -n \"\$\{nobara_|# Nobara update fallback|\[)", line):
                notes.append(line.strip())
        notes.append("EFI boot selection:\n" + command(["efibootmgr"]))
        contents = redact("\n".join(notes))[:65536]
        destination.write_text(contents + "\n")
        os.chmod(destination, 0o600)
    except Exception:
        LOG.warning("Could not collect boot-selection diagnostics; preserving the original failure.", exc_info=True)


def record_failure(state: dict, phase: str, error: Exception) -> None:
    """Best effort only: diagnostics must never prevent recovery."""
    try:
        if not state.get("job"):
            return
        directory = report_directory(state)
        path = directory / "failure.json"
        report = json.loads(path.read_text()) if path.exists() else {"job": state["job"]}
        # Booting the interrupted installation can fail confirmation before
        # rollback succeeds. Preserve the original failure and its journal.
        secondary = phase in {"recover", "confirm"} and report.get("phase") not in {None, "installation or startup"}
        if secondary:
            report["recovery_error" if phase == "recover" else "confirmation_error"] = str(error)
        else:
            error = annotate_failure(error, state.get("package_origins", []))
            report.update(phase=phase, error=str(error), time=time.time(),
                          package_origins=state.get("package_origins", report.get("package_origins", [])),
                          package_conflicts=getattr(error, "package_conflicts", state.get("package_conflicts", [])))
        atomic_json(path, report)
        capture_boot_diagnostics(state, phase if phase in {"confirm", "recover"} else "failure")
        if not secondary and state.get("started"):
            try:
                capture_build_logs(directory)
            except Exception:
                LOG.warning("Could not collect DKMS build logs; preserving the update failure report.", exc_info=True)
        journal_name = f"failure-{phase}-journal.log" if secondary else "failure-journal.log"
        try:
            capture_journal(directory / journal_name)
        except Exception:
            LOG.warning("Could not collect the journal; preserving the update failure report.", exc_info=True)
        capture_system_journal(state, "failure")
        if not state.get("recovery", {}).get("created"):
            publish_failure(state)
        os.sync()
    except Exception:
        LOG.exception("Could not preserve update failure diagnostics.")


def record_service_failure(state: dict, phase: str, result: str, exit_code: str, exit_status: str) -> None:
    """ExecStopPost also runs after a timeout, signal, OOM kill or exec failure.

    Python's exception handler cannot record those failures. Save systemd's
    result and journal outside the root snapshot before OnFailure rolls back.
    Never replace a more useful error already recorded by the worker.
    """
    if result in {"", "success", "exec-condition"} or not state.get("job") or not state.get("started"):
        return
    if state.get("status") in {"complete", "recovered", "live-complete", "installer-complete"}:
        LOG.warning("Update already confirmed; service stopped during cleanup: %s (%s/%s).",
                    result, exit_code, exit_status)
        return
    if phase == "execute" and installation_finished(state):
        # The restart or shutdown the service requested stops it, sometimes
        # before its last command exits (nobara-core-packages#192).
        LOG.info("The update finished; its service was stopped by the requested restart (%s).", result)
        return
    try:
        directory = report_directory(state)
        path = directory / "failure.json"
        report = json.loads(path.read_text()) if path.exists() else {}
        unit = "nobara-updater-confirm.service" if phase == "confirm" else "nobara-updater-offline.service"
        message = f"{unit} stopped before completion: systemd result={result}, exit code={exit_code}, exit status={exit_status}."
        if result == "timeout":
            message += " The service exceeded its time limit; this does not by itself prove a package or kernel failure."
        LOG.error("%s", message)
        if report.get("phase") in {None, "installation or startup"}:
            record_failure(state, phase, UpdateError(message))
        else:
            # Preserve both the primary error and its journal, including when
            # finalization already reported a real package/boot-file failure.
            report["service_failure"] = dict(unit=unit, result=result, exit_code=exit_code, exit_status=exit_status)
            atomic_json(path, report)
            capture_boot_diagnostics(state, "confirm" if phase == "confirm" else "failure")
            capture_journal(directory / f"failure-{phase}-journal.log")
            capture_system_journal(state, "failure")
            if not state.get("recovery", {}).get("created"):
                publish_failure(state)
            os.sync()
    except Exception:
        LOG.exception("Could not preserve service failure diagnostics.")


def publish_recovery(job: str) -> dict:
    """Import from separate /boot into the restored system for desktop users."""
    capture_boot_diagnostics(dict(job=job, recovery={"created": True}), "current")
    return publish_report(job, BOOT_REPORTS / valid_job(job), recovered=True, started=True)


def publish_failure(state: dict) -> dict:
    capture_boot_diagnostics(state, "current")
    return publish_report(state["job"], report_directory(state), recovered=False,
                          started=bool(state.get("started")), error=state.get("error"),
                          recovery_blocked=bool(state.get("recovery_blocked")))


def publish_report(job: str, directory: Path, *, recovered: bool, started: bool, error: str | None = None,
                   recovery_blocked: bool = False) -> dict:
    job = valid_job(job)
    path = directory / "failure.json"
    report = json.loads(path.read_text()) if path.exists() else dict(
        error=error or "Detailed failure information was not saved by the previous updater.", phase="unknown")
    report.update(job=job, recovered=recovered, installation_started=started, active=True)
    if recovery_blocked:
        report.update(recovery_blocked=True, recovery_error=error)
    # This also runs when a hard reset bypassed the worker's exception handler.
    # Select storage from the report being imported, not the restored state.json.
    capture_system_journal(dict(job=job, recovery={"created": directory == BOOT_REPORTS / job}),
                           "report", previous=started)
    detail = "\n".join(tail(directory / name) for name in (
        "failure.log.1", "failure.log", "failure-build.log", "failure-journal.log",
        "failure-confirm-journal.log", "failure-execute-journal.log", "failure-recover-journal.log"))
    if not detail.strip():
        detail = "No separate failed-boot log was preserved. This updater log may be incomplete.\n" + tail(STATE_DIR / "update.log")
    failure_detail = detail
    detail += "\n" + "\n".join("\n" + name + "\n" + tail(directory / name) for name in (
        "failure-boot.log", "confirm-boot.log", "recover-boot.log", "recovery-retry-before-boot.log",
        "recovery-retry-after-boot.log", "confirmation-retry-before-boot.log",
        "confirmation-retry-after-boot.log", "current-boot.log") if (directory / name).is_file())
    detail += "\n" + "\n".join("\n" + name + "\n" + tail(directory / name) for name in (
        "installation-system-journal.log", "confirmation-system-journal.log", "failure-system-journal.log",
        "report-system-journal.log")
        if (directory / name).is_file())
    guidance = instructions(recovered, started, recovery_blocked=recovery_blocked)
    # A hard crash may bypass record_failure. Use the saved pre-update origin
    # inventory only for exact packages identified in the surviving error log.
    if not report.get("package_conflicts") and report.get("package_origins"):
        # Available boot history may describe an unrelated older failure.
        # It is context for humans, not evidence against this job's packages.
        evidence = "\n".join(line for line in failure_detail.splitlines()
                             if re.search(r"(?i)conflict|requires |nothing provides|scriptlet.*fail|error:", line))
        error = annotate_failure(UpdateError(report["error"] + "\n" + evidence), report["package_origins"])
        report["package_conflicts"] = getattr(error, "package_conflicts", [])
        if report["package_conflicts"]:
            from .update_origins import format_origins
            report["error"] += "\n\n" + format_origins(report["package_conflicts"])
    # The complete inventory is private context, not a list of culprits.
    report.pop("package_origins", None)
    text = redact(guidance + "\nFailure details\n" + json.dumps(report, indent=2) + "\n\nUpdate log\n" + detail)
    # These intentionally user-readable reports contain updater diagnostics,
    # not the private transaction state, full user journals, or credentials/configs.
    REPORTS.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chmod(REPORTS, 0o755)
    destination = REPORTS / job
    destination.mkdir(mode=0o755, exist_ok=True)
    os.chmod(destination, 0o755)
    for name, contents in (("README.txt", guidance), ("update.log", text)):
        (destination / name).write_text(contents)
        os.chmod(destination / name, 0o644)
    bundle = destination / "nobara-update-report.tar.gz"
    fd, temporary = tempfile.mkstemp(dir=destination)
    os.close(fd)
    try:
        with tarfile.open(temporary, "w:gz") as archive:
            for name in ("README.txt", "update.log"):
                archive.add(destination / name, arcname=name)
        os.chmod(temporary, 0o644)
        os.replace(temporary, bundle)
    finally:
        Path(temporary).unlink(missing_ok=True)
    atomic_json(REPORTS / "latest.json", json.loads(redact(json.dumps(report))))
    os.chmod(REPORTS / "latest.json", 0o644)
    os.sync()
    return report


def latest_report() -> dict | None:
    try:
        report = json.loads((REPORTS / "latest.json").read_text())
    except FileNotFoundError:
        return None
    job = valid_job(report["job"])
    directory = REPORTS / job
    return dict(report, log=str(directory / "update.log"), bundle=str(directory / "nobara-update-report.tar.gz"))


DKMS_NOTICE = "dkms-skipped.json"


def publish_dkms_notice(job: str, modules: list[dict]) -> None:
    """Tell the desktop which hand-installed DKMS modules a confirmed update skipped."""
    REPORTS.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chmod(REPORTS, 0o755)
    atomic_json(REPORTS / DKMS_NOTICE, dict(job=valid_job(job), modules=[
        {key: str(module[key]) for key in ("name", "version", "kernel")} for module in modules]))
    os.chmod(REPORTS / DKMS_NOTICE, 0o644)


def dkms_notice() -> dict | None:
    try:
        notice = json.loads((REPORTS / DKMS_NOTICE).read_text())
        valid_job(notice["job"])
        return notice if notice.get("modules") else None
    except (OSError, ValueError, KeyError, TypeError, UpdateError):
        return None


POSTPONED_NOTICE = "postponed.json"


def publish_postponed_notice(job: str, message: str) -> None:
    """Tell the desktop why offline mode returned without installing."""
    REPORTS.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chmod(REPORTS, 0o755)
    atomic_json(REPORTS / POSTPONED_NOTICE, dict(job=valid_job(job), message=str(message), time=time.time()))
    os.chmod(REPORTS / POSTPONED_NOTICE, 0o644)


def clear_postponed_notice() -> None:
    (REPORTS / POSTPONED_NOTICE).unlink(missing_ok=True)


def postponed_notice() -> dict | None:
    try:
        notice = json.loads((REPORTS / POSTPONED_NOTICE).read_text())
        valid_job(notice["job"])
        return notice if isinstance(notice.get("message"), str) and notice["message"] else None
    except (OSError, ValueError, KeyError, TypeError, UpdateError):
        return None


def resolve_notice() -> None:
    report = latest_report()
    if report and report.get("active"):
        report["active"] = False
        atomic_json(REPORTS / "latest.json", report)
        os.chmod(REPORTS / "latest.json", 0o644)


def upload_report(report: dict) -> str:
    """Only called following an explicit Upload action or CLI --upload."""
    result = subprocess.run(["pbcli", "--host", "https://paste.nobaraproject.org", "--timeout", "30"],
                            input=Path(report["log"]).read_text(), capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise UpdateError("Log upload failed. Save the report and share it when you have a connection.\n" + result.stderr[-1000:])
    urls = re.findall(r"https://(?:pb|paste)\.nobaraproject\.org/[^\s]+", result.stdout)
    if not urls:
        raise UpdateError("The upload did not return a Nobara log link. Your saved report is still available.")
    return urls[-1]
