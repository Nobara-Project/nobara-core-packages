"""Keep automatic login working when offline mode ends with a soft reboot.

Login managers autologin only once per boot, and a soft reboot keeps both the
boot and /run:

- greetd (and tessel-login, which runs greetd) skips its initial_session
  while its runfile in /run exists.
- plasma-login-manager autologins only while systemd's SoftRebootsCount is
  0, unless Relogin is set. It rereads its configuration for every display,
  so a temporary drop-in with Relogin=true covers the first login after the
  update. nobara-updater-autologin.service removes it once that login has
  happened.
- GDM keeps its flag in memory, so it autologins again by itself.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time

LOG = logging.getLogger(__name__)

DISPLAY_MANAGER = Path("/etc/systemd/system/display-manager.service")
GREETD_CONFIGS = Path("/etc/greetd")
GREETD_RUNFILE = "/run/greetd.run"
PLM_CONFIG = Path("/etc/plasmalogin.conf")
PLM_CONFIG_DIRS = (Path("/usr/lib/plasmalogin/plasmalogin.conf.d"), Path("/etc/plasmalogin.conf.d"))
PLM_DROPIN = Path("/etc/plasmalogin.conf.d/zz-nobara-updater-autologin.conf")
TRUE = {"true", "1", "on", "yes"}


def display_manager() -> str:
    try:
        return Path(os.path.realpath(DISPLAY_MANAGER)).name
    except OSError:
        return ""


def greetd_runfiles() -> set[Path]:
    """Runfiles of every greetd configuration; only paths in /run are touched."""
    runfiles = {Path(GREETD_RUNFILE)}
    try:
        configs = sorted(GREETD_CONFIGS.glob("*.toml"))
    except OSError:
        configs = []
    for config in configs:
        try:
            text = config.read_text(errors="replace")
        except OSError:
            continue
        for match in re.finditer(r'^\s*runfile\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE):
            runfiles.add(Path(match.group(1)))
    return {path for path in runfiles if path.parent == Path("/run") or Path("/run") in path.parents}


def read_kconfig(path: Path) -> dict[str, dict[str, str]]:
    """Minimal KConfig reader: groups such as [Autologin] and [Autologin][seat0]."""
    groups: dict[str, dict[str, str]] = {}
    group = None
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return groups
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            group = line.replace("[$i]", "")
            groups.setdefault(group, {})
        elif group is not None and "=" in line:
            key, value = line.split("=", 1)
            groups[group][key.strip().split("[", 1)[0]] = value.strip()
    return groups


def plm_sources() -> list[Path]:
    """Lowest priority first, as plasma-login-manager merges them; the main file wins."""
    sources = []
    for directory in PLM_CONFIG_DIRS:
        try:
            sources.extend(sorted(path for path in directory.iterdir() if path.is_file() and path != PLM_DROPIN))
        except OSError:
            continue
    return [*sources, PLM_CONFIG]


def plm_autologin_groups() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Effective [Autologin] groups, and the ones the main file sets itself."""
    merged: dict[str, dict[str, str]] = {}
    main: dict[str, dict[str, str]] = {}
    for source in plm_sources():
        for group, values in read_kconfig(source).items():
            if group == "[Autologin]" or group.startswith("[Autologin]["):
                merged.setdefault(group, {}).update(values)
                if source == PLM_CONFIG:
                    main[group] = values
    return merged, main


def prepare_plm() -> bool:
    """Make the next plasma-login-manager start autologin. False: only a real reboot will."""
    merged, main = plm_autologin_groups()
    dropin = set()
    for group, values in merged.items():
        if not values.get("User"):
            continue
        # A seat group without its own Relogin uses the global value.
        owner = group if "Relogin" in values else "[Autologin]"
        if merged.get(owner, {}).get("Relogin", "false").lower() in TRUE:
            continue
        if "Relogin" in main.get(owner, {}):
            LOG.info("Automatic login is configured with Relogin=false in %s; restarting normally so it logs in.",
                     PLM_CONFIG)
            return False
        dropin.add(owner)
    if dropin:
        PLM_DROPIN.parent.mkdir(parents=True, exist_ok=True)
        text = ("# Written by nobara-updater so automatic login works after the update's soft reboot.\n"
                "# nobara-updater-autologin.service removes it after that login.\n")
        text += "".join(f"{group}\nRelogin=true\n" for group in sorted(dropin))
        temporary = PLM_DROPIN.with_name("." + PLM_DROPIN.name + ".tmp")
        temporary.write_text(text)
        temporary.chmod(0o644)
        temporary.replace(PLM_DROPIN)
        LOG.info("Automatic login will run after the soft reboot (%s).", PLM_DROPIN)
    return True


def prepare_soft_return() -> bool:
    """Prepare automatic login for a soft reboot out of offline mode.

    False means automatic login would not happen after a soft reboot, so the
    caller should restart normally instead.
    """
    try:
        for runfile in greetd_runfiles():
            runfile.unlink(missing_ok=True)
        if display_manager() == "plasmalogin.service":
            return prepare_plm()
    except Exception:
        LOG.warning("Could not prepare automatic login; restarting normally.", exc_info=True)
        try:
            PLM_DROPIN.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def seat_user_session() -> bool:
    try:
        result = subprocess.run(["loginctl", "list-sessions", "--json=short"], capture_output=True, text=True,
                                timeout=30)
        sessions = json.loads(result.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return any(session.get("seat") and session.get("class") == "user" for session in sessions)


def restore_autologin(wait: float = 120, interval: float = 2, clock=time.monotonic, sleep=time.sleep) -> None:
    """Remove the temporary drop-in once a user session started on a seat (or after a timeout)."""
    if not PLM_DROPIN.exists():
        return
    deadline = clock() + wait
    while not seat_user_session() and clock() < deadline:
        sleep(interval)
    PLM_DROPIN.unlink(missing_ok=True)
    LOG.info("Removed the temporary automatic login setting.")
