"""Durable, root-owned state shared by the updater CLI and offline worker."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

STATE_DIR = Path("/var/lib/nobara-updater")
TRIGGER = Path("/system-update")
ACTIVE = {"preparing", "ready", "scheduled", "installing", "validating", "installing-live", "validating-live", "awaiting-boot", "recovering"}
# The variables curl reads when dnf.conf sets no proxy=. curl ignores
# upper-case HTTP_PROXY on purpose, so it is not passed on either.
PROXY_VARIABLES = ("http_proxy", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")
PROXY_SCHEMES = {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
# Proxy URLs can hold credentials: keep the handover on tmpfs, root-only.
PROXY_DIR = Path("/run/nobara-updater/proxies")


class UpdateError(RuntimeError):
    pass


class RecoveryUnusableError(UpdateError):
    """The saved rollback copy itself is missing or damaged.

    The running system and its identity checked out; only the copy cannot be
    booted, so keeping the running system remains a safe choice.
    """


class BootSpaceError(UpdateError):
    """/boot cannot hold this update; names the inbound packages and the shortfall."""

    def __init__(self, message: str, *, shortfall: int, incoming=()):
        super().__init__(message)
        self.shortfall = shortfall
        self.incoming = list(incoming)


def package_selection(packages) -> list[str] | None:
    """Only literal RPM names/name.arch, never globs, paths or CLI switches."""
    if packages is None:
        return None
    if not isinstance(packages, list) or not packages or len(packages) > 20000:
        raise UpdateError("Select at least one package, or request a complete system update.")
    if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.-]{0,254}", name) for name in packages):
        raise UpdateError("Invalid selected package name. Use literal RPM names or name.arch.")
    return sorted(set(packages))


def read_request(identifier: str, root: Path = STATE_DIR) -> list[str] | None:
    # A proxy-only full-system request has no package selection.
    if not re.fullmatch(r"[a-f0-9]{32}", identifier):
        raise UpdateError("Invalid update request identifier.")
    selection = package_selection(json.loads((root / "requests" / (identifier + ".json")).read_text())["packages"])
    return selection


def valid_proxy_setting(name: str, value: str) -> bool:
    """Accept a proxy URL or a no_proxy host list; refuse anything else."""
    if not isinstance(value, str) or not 0 < len(value) <= 2048:
        return False
    if name.lower() == "no_proxy":
        return re.fullmatch(r"[A-Za-z0-9.:*/%_\[\], -]+", value) is not None
    if not re.fullmatch(r"[!-~]+", value):
        return False
    try:
        # Like curl, read a proxy without a scheme as http://.
        url = urllib.parse.urlsplit(value if "://" in value else "http://" + value)
        port = url.port
    except ValueError:
        return False
    return (url.scheme in PROXY_SCHEMES and re.fullmatch(r"[A-Za-z0-9._:%-]+", url.hostname or "") is not None
            and port != 0 and url.path in {"", "/"} and not url.query and not url.fragment)


def proxy_settings(environ) -> tuple[dict[str, str], list[str]]:
    """Return the valid proxy variables in environ, and the names refused."""
    settings, refused = {}, []
    for name in PROXY_VARIABLES:
        value = environ.get(name)
        if value and valid_proxy_setting(name, value):
            settings[name] = value
        elif value:
            refused.append(name)
    return settings, refused


def load_proxy_settings(path: Path) -> list[str]:
    """Apply the proxy settings nobara-sync handed over; return their names.

    systemd starts the preparation services with the manager's environment,
    not the caller's. The file must be regular, owned by this user and
    inaccessible to other users. Only valid PROXY_VARIABLES are applied.
    The worker consumes its own handover; the environment survives early exec.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise UpdateError(f"Refusing proxy settings in {path}: {error.strerror}.") from error
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise UpdateError(f"Refusing proxy settings in {path}: not a private regular file.")
    with os.fdopen(fd) as stream:
        try:
            encoded = stream.read(32769)
            if len(encoded) > 32768:
                raise ValueError("proxy settings are too large")
            data = json.loads(encoded)
        except ValueError as error:
            raise UpdateError(f"Refusing proxy settings in {path}: {error}") from error
    if not isinstance(data, dict):
        raise UpdateError(f"Refusing proxy settings in {path}: unexpected format.")
    settings, _ = proxy_settings(data)
    os.environ.update(settings)
    path.unlink()
    return sorted(settings)


def soft_reboot_allowed(path: Path = Path("/etc/nobara-updater/offline.json")) -> bool:
    """soft_reboot from the update policy (default true); false if the policy is unreadable."""
    try:
        value = json.loads(path.read_text()).get("soft_reboot", True) if path.exists() else True
    except (OSError, ValueError, AttributeError):
        return False
    return value is True


def in_installer_root() -> bool:
    """Recognize an actual chroot, never infer one from a missing system bus."""
    result = subprocess.run(["systemd-detect-virt", "--chroot"], capture_output=True, text=True)
    if result.returncode not in {0, 1}:
        raise UpdateError("Could not determine whether this is an installer target root: " + result.stderr.strip())
    return result.returncode == 0


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_state(root: Path = STATE_DIR) -> dict:
    try:
        return json.loads((root / "state.json").read_text())
    except FileNotFoundError:
        return {"status": "idle"}


def read_status(root: Path = STATE_DIR) -> dict:
    """Read-only view: a saved label alone cannot promise an offline boot."""
    state = read_state(root)
    if state.get("status") == "scheduled" and not state.get("started"):
        if not (TRIGGER.is_symlink() and TRIGGER.resolve() == root.resolve()):
            return dict(state, status="ready", scheduling_error="The offline boot trigger is missing or belongs to another updater. Run nobara-sync cli again.")
    return state


def write_state(root: Path, state: dict, status: str, **fields) -> dict:
    state.update(fields, status=status, updated=time.time())
    atomic_json(root / "state.json", state)
    return state


@contextlib.contextmanager
def update_lock(root: Path = STATE_DIR):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise UpdateError("Another Nobara update operation is running.") from error
        yield


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory_digest(lines: str) -> str:
    return hashlib.sha256("\n".join(sorted(lines.splitlines())).encode()).hexdigest()


def rpm_fingerprint() -> str:
    result = subprocess.run(
        ["rpm", "-qa", "--qf", "%{NAME}|%{EPOCHNUM}|%{VERSION}|%{RELEASE}|%{ARCH}|%{INSTALLTIME}\n"],
        capture_output=True, text=True, check=True,
    )
    # Signature checks import repository keys as gpg-pubkey entries, even in
    # DNF test transactions. Keys are not installed software; counting them
    # made a fresh install's first key import look like a package change.
    return inventory_digest("\n".join(line for line in result.stdout.splitlines()
                                      if not line.startswith("gpg-pubkey|")))


def verify_files(job: Path, manifest: dict[str, str]) -> None:
    if not manifest or "transaction.json" not in manifest:
        raise UpdateError("The prepared transaction has no integrity manifest.")
    for relative, checksum in manifest.items():
        path = job / relative
        if not path.resolve().is_relative_to(job.resolve()) or path.is_symlink():
            raise UpdateError("Invalid path in the prepared transaction.")
        if not path.is_file() or file_digest(path) != checksum:
            raise UpdateError(f"Prepared update file is missing or changed: {relative}")


def os_release(path: Path = Path("/etc/os-release")) -> str:
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if key == "VERSION_ID" and separator:
            value = value.strip().strip('\"\'')
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value):
                return value
    raise UpdateError(f"Cannot determine the installed release from {path}.")


def installation_finished(state: dict) -> bool:
    """Offline installation and validation ended; only the restart is left.

    finalize records finalized_job as its last step. Stopping the offline
    service after that, by the restart or shutdown it requested itself, is
    not a failure and must never mark or roll back the update.
    """
    return (state.get("status") == "awaiting-boot" and bool(state.get("started"))
            and bool(state.get("job")) and state.get("finalized_job") == state.get("job"))


def status_message(state: dict) -> str:
    if state.get("recovery_retry_ready"):
        return "The saved recovery system is selected. Save your work and restart normally (sudo reboot); do not run another update until recovery is confirmed."
    if state.get("scheduling_error"):
        return state["scheduling_error"]
    status = state.get("status", "idle")
    if status == "ready" and state.get("postponed"):
        return (state["postponed"] + " The update was not installed. Connect the charger, then update again "
                "in DNF App Center or run sudo nobara-sync reboot.")
    messages = {
        "idle": "Check for system updates.",
        "preparing": "Preparing and downloading the complete system update…",
        "ready": ("Application updates are ready to install now." if state.get("execution", {}).get("mode") == "live"
                  else "System update is prepared. Run nobara-sync cli to schedule installation."),
        "scheduled": "System update will install on the next restart."
                     + (" The computer shuts down when it has finished." if state.get("power_off") is True else ""),
        "installing": "Installing the prepared system update. Please keep the computer powered on.",
        "validating": "Checking the updated system and preparing its boot files…",
        "awaiting-boot": "Installation finished. Restart to verify the updated system.",
        "installer-complete": "Updates installed and validated in the installer target. The installer can continue.",
        "installing-live": "Installing application updates. Please keep the computer powered on.",
        "validating-live": "Checking the installed application updates…",
        "live-complete": "Updates installed. Restart updated applications to use their new versions.",
        "complete": ("Recovery was abandoned and the running system kept. Run nobara-sync cli to finish updating it."
                     if state.get("abandoned_recovery") else "System update completed and startup checks passed."),
        "unchanged": "System packages are up to date.",
        "failed": "System update failed: " + state.get("error", "See the update log."),
        "interrupted": ("A system update was interrupted. Boot recovery before another update."
                        if state.get("recovery", {}).get("created") else
                        "A system update was interrupted. Read nobara-sync recovery-report; after repairing the problem, run sudo nobara-sync retry-update."),
        "recovering": "Restoring the previous system boot selection.",
        "recovered": "The previous system was restored. The update did not complete.",
    }
    message = messages.get(status, "Unknown update state; see the update log.")
    recovery = state.get("recovery", {})
    if (status in {"ready", "scheduled"} and state.get("execution", {}).get("mode") != "live"
            and not state.get("installer") and recovery.get("available") is False):
        # prepare() only logs this. Say it before the restart that installs.
        message += (" This system has no automatic rollback (" + recovery.get("reason", "unsupported layout").rstrip(".")
                    + "): if the update fails, the previous system cannot be restored automatically. See /usr/share/nobara-updater/RECOVERY.md.")
    return message
