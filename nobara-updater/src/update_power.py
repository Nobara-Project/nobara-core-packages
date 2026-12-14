"""Refuse to start an offline installation on a nearly empty battery."""
from __future__ import annotations

from pathlib import Path

POWER_SUPPLY = Path("/sys/class/power_supply")
# A charger may stop charging at a configured limit and report "Not charging".
CONNECTED = {"Charging", "Full", "Not charging"}


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def battery_percent(base: Path = POWER_SUPPLY) -> int | None:
    """System battery charge while running on battery; None on external power or without a battery."""
    try:
        supplies = sorted(base.iterdir())
    except OSError:
        return None
    levels = []
    for supply in supplies:
        kind = read(supply / "type")
        if kind != "Battery":
            if read(supply / "online") == "1":
                return None
            continue
        # Mice, keyboards and controllers report scope Device
        if read(supply / "scope") == "Device" or read(supply / "present") == "0":
            continue
        if read(supply / "status") in CONNECTED:
            return None
        capacity = read(supply / "capacity")
        if capacity.isdigit():
            levels.append(int(capacity))
    return round(sum(levels) / len(levels)) if levels else None


def low_battery(minimum: int, base: Path = POWER_SUPPLY) -> int | None:
    """The battery charge if it is below minimum and not charging, else None."""
    if minimum <= 0:
        return None
    percent = battery_percent(base)
    return percent if percent is not None and percent < minimum else None
