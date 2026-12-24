"""LVM recovery for ext4/XFS roots. Only classic, fully provisioned LVs.

Reserve a full origin's worth of changed blocks, including COW metadata.
Recovery runs from a pre-update initramfs, independent of installed Python.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

from .update_state import RecoveryUnusableError, UpdateError

RESERVE_TAG = "nobara.rollback.reserve"
SNAPSHOT_TAG = "nobara.rollback.snapshot"
# LV-level fields only: one segment field (such as segtype) turns the whole
# report into a segment report, one row per segment (lvmreport(7)), and LVs
# extended after creation have several (nobara-core-packages#170).
LV_FIELDS = "vg_name,vg_uuid,lv_name,lv_uuid,lv_path,lv_size,lv_attr,origin,origin_uuid,lv_tags,data_percent"
BOOT = Path("/boot")


def output(args):
    # LVM formats numbers for the locale: a decimal comma ("8,88") is not a
    # Decimal, so healthy snapshots were rejected (nobara-core-packages#169).
    environment = dict(os.environ, LC_ALL="C")
    return subprocess.run(args, check=True, text=True, capture_output=True, env=environment).stdout.strip()


def name(value):
    if not re.fullmatch(r"[A-Za-z0-9_+][A-Za-z0-9_.+-]{0,126}", value or ""):
        raise UpdateError("Invalid LVM volume name.")
    return value


def report(fields, *options):
    result = json.loads(output(["lvm", "lvs", *options, "--reportformat", "json", "--units", "b", "--nosuffix", "-o", fields]))
    rows = [row for kind in ("lv", "seg") for row in result["report"][0].get(kind, [])]
    return [{k: str(v).strip() for k, v in row.items()} for row in rows]


def inventory():
    """One row per LV. segtype is the type all of its segments share, else "mixed"."""
    rows = report(LV_FIELDS)
    if len({row["lv_uuid"] for row in rows}) != len(rows):
        raise UpdateError("LVM reported a logical volume more than once.")
    segments = {}
    for segment in report("lv_uuid,segtype", "--segments"):
        segments.setdefault(segment["lv_uuid"], set()).add(segment["segtype"])
    for row in rows:
        types = segments.get(row["lv_uuid"], set())
        row["segtype"] = types.pop() if len(types) == 1 else "mixed"
    return rows


def tags(row):
    return set(filter(None, row["lv_tags"].split(",")))


def snapshot_bytes(origin_bytes):
    # A 64 KiB exception chunk needs much less than 5% metadata. Round up to
    # 4 MiB; lvcreate can cap this to its own maximum COW size for the origin.
    extent = 4 * 1024**2
    return ((origin_bytes * 105 // 100 + 8 * 1024**2 + extent - 1) // extent) * extent


def owned_snapshots(rows, origin):
    return [r for r in rows if r["vg_uuid"] == origin["vg_uuid"]
            and r["origin_uuid"] == origin["lv_uuid"] and SNAPSHOT_TAG in tags(r)
            and re.fullmatch(r"nobara_rollback_[a-f0-9]{32}", r["lv_name"])]


def validate_saved_snapshot(layout, job, current):
    """Refuse missing, replaced, full or already-merging rollback volumes."""
    if current.get("fstype") not in {"ext4", "xfs"} or current["fstype"] != layout.get("fstype"):
        raise UpdateError("The running filesystem does not match the saved LVM recovery.")
    rows = inventory()
    origins = [row for row in rows if row["vg_uuid"] == layout.get("vg_uuid")
               and row["lv_uuid"] == layout.get("origin_uuid")]
    if len(origins) != 1:
        raise UpdateError("The saved recovery origin LV is missing or has changed identity.")
    origin = origins[0]
    if (origin["vg_name"] != name(layout.get("vg")) or origin["lv_name"] != name(layout.get("lv"))
            or origin["lv_path"] != layout.get("origin_path")
            or os.path.realpath(origin["lv_path"]) != os.path.realpath(current.get("source", ""))
            or origin["segtype"] != "linear" or not origin["lv_attr"].startswith("o")):
        raise UpdateError("The running root is not the saved LVM snapshot's original volume, or a merge is pending.")
    snapshots = [row for row in owned_snapshots(rows, origin)
                 if row["lv_name"] == "nobara_rollback_" + job]
    if layout.get("snapshot") != "nobara_rollback_" + job or not layout.get("snapshot_uuid"):
        raise UpdateError("The saved LVM rollback snapshot is not recorded for this update.")
    if not snapshots:
        raise RecoveryUnusableError("The saved LVM rollback snapshot is missing.")
    if len(snapshots) != 1 or snapshots[0]["lv_uuid"] != layout["snapshot_uuid"]:
        raise UpdateError("The saved LVM rollback snapshot has changed identity.")
    snapshot = snapshots[0]
    attributes = snapshot["lv_attr"]
    if attributes[:1] == "S":
        # A merge into the running root is pending; never set it aside.
        raise UpdateError("The LVM rollback snapshot is merging into the root volume.")
    try:
        usage = Decimal(snapshot["data_percent"])
        usable = usage.is_finite() and 0 <= usage < 100
    except ArithmeticError:
        usable = False
    # segtype describes the COW storage mapping, which is normally linear,
    # not the snapshot target layered over it. lv_attr identifies the classic
    # snapshot and its live health; UUIDs, origin and ownership were checked
    # above. Never accept a plain linear LV just because its segtype matches.
    if (len(attributes) != 10 or attributes[0] != "s" or attributes[4] not in {"a", "-"}
            or attributes[6] != "s" or attributes[8:] != "--"
            or snapshot["segtype"] not in {"linear", "snapshot"} or not usable):
        raise RecoveryUnusableError("The LVM rollback snapshot is full, invalid, or its health cannot be verified.")
    owner = BOOT / "nobara-updater" / job / "owner.json"
    if owner.is_symlink() or json.loads(owner.read_text()) != dict(owner="nobara-updater", job=job, backend="lvm"):
        raise UpdateError("Cannot verify ownership of the saved LVM recovery archive.")


def probe(root):
    if root["fstype"] not in {"ext4", "xfs"}:
        raise UpdateError("LVM recovery supports ext4 and XFS roots.")
    rows = inventory()
    matches = [r for r in rows if r["lv_path"] and os.path.realpath(r["lv_path"]) == os.path.realpath(root["source"])]
    if len(matches) != 1:
        raise UpdateError(f"The root filesystem is not on a supported LVM logical volume ({len(matches)} matching volumes).")
    origin = matches[0]
    if origin["segtype"] != "linear" or origin["origin"] or origin["lv_attr"][0] not in {"-", "o"}:
        raise UpdateError("Recovery currently requires a linear, fully provisioned root LV.")
    # Block rollback must not silently revert user documents created after
    # the snapshot. Installer-managed layouts always have a separate home LV.
    home = json.loads(output(["findmnt", "--json", "--mountpoint", "/home", "--output", "TARGET,SOURCE"]))["filesystems"][0]
    if home["target"] != "/home" or os.path.realpath(home["source"].split("[", 1)[0]) == os.path.realpath(root["source"].split("[", 1)[0]):
        raise UpdateError("LVM recovery requires a separate /home filesystem.")
    if not any(len(f := line.split()) >= 4 and f[1] == "/home" and "noauto" not in f[3].split(",")
               for line in Path("/etc/fstab").read_text().splitlines() if not line.lstrip().startswith("#")):
        raise UpdateError("LVM recovery requires a persistent /home mount.")
    vg, lv = name(origin["vg_name"]), name(origin["lv_name"])
    required = snapshot_bytes(int(Decimal(origin["lv_size"])))
    group = json.loads(output(["lvm", "vgs", "--reportformat", "json", "--units", "b", "--nosuffix", "-o", "vg_uuid,vg_free,vg_extent_size", vg]))["report"][0]["vg"][0]
    if group["vg_uuid"] != origin["vg_uuid"]:
        raise UpdateError("The root volume group identity changed.")
    extent = int(Decimal(group["vg_extent_size"]))
    required = (required + extent - 1) // extent * extent
    reserves = [r for r in rows if r["vg_uuid"] == origin["vg_uuid"] and r["lv_name"] == "nobara_reserve"
                and RESERVE_TAG in tags(r) and r["segtype"] == "linear" and r["lv_attr"][1] == "r"]
    snapshots = owned_snapshots(rows, origin)
    # Only one latest recovery is retained. A new update may reclaim the
    # previous recovery after the running system has been confirmed healthy.
    available = int(Decimal(group["vg_free"])) + sum(int(Decimal(r["lv_size"])) for r in reserves)
    # For classic snapshots lv_size reports the COW allocation (origin_size
    # is the virtual size). Thin snapshots are deliberately unsupported.
    available += sum(int(Decimal(r["lv_size"])) for r in snapshots)
    if available < required:
        raise UpdateError(f"LVM rollback needs {required / 1024**3:.1f} GiB of reserved/free volume-group space; {available / 1024**3:.1f} GiB is available.")
    if not Path("/usr/lib/dracut/modules.d/91nobara-rollback/module-setup.sh").is_file():
        raise UpdateError("The Nobara recovery initramfs module is missing.")
    return dict(backend="lvm", vg=vg, lv=lv, origin_uuid=origin["lv_uuid"], vg_uuid=origin["vg_uuid"],
                origin_path=origin["lv_path"], snapshot_bytes=required, fstype=root["fstype"],
                reclaim=[dict(name=r["lv_name"], uuid=r["lv_uuid"]) for r in reserves + snapshots])


def create(job, layout):
    from .update_recovery import boot_payloads, expand_bls, grub_variables, save_recovery_entry
    job_id = job.name
    vg, lv = name(layout["vg"]), name(layout["lv"])
    origin_path = vg + "/" + lv
    rows = inventory()
    origins = [r for r in rows if r["lv_uuid"] == layout["origin_uuid"] and r["vg_uuid"] == layout["vg_uuid"]]
    if len(origins) != 1 or origins[0]["lv_path"] != layout["origin_path"]:
        raise UpdateError("The root logical volume changed after preparation.")
    for old in layout["reclaim"]:
        match = [r for r in rows if r["vg_uuid"] == layout["vg_uuid"] and r["lv_uuid"] == old["uuid"] and r["lv_name"] == old["name"]]
        if len(match) != 1:
            raise UpdateError("Reserved recovery storage changed after preparation.")
        row = match[0]
        if row not in owned_snapshots(rows, origins[0]) and not (row["lv_name"] == "nobara_reserve" and RESERVE_TAG in tags(row) and row["lv_attr"][1] == "r"):
            raise UpdateError("Refusing to reclaim storage not owned by the updater.")
        output(["lvm", "lvremove", "--yes", vg + "/" + name(old["name"])])
        if old["name"].startswith("nobara_rollback_"):
            old_id = old["name"].removeprefix("nobara_rollback_")
            (BOOT / "loader/entries" / ("nobara-recovery-" + old_id + ".conf")).unlink(missing_ok=True)
    snap = "nobara_rollback_" + job_id
    # lvcreate suspends the origin while inserting the snapshot target.
    os.sync()
    output(["lvm", "lvcreate", "--snapshot", "--size", str(layout["snapshot_bytes"]) + "B", "--chunksize", "64K",
            "--name", snap, "--addtag", SNAPSHOT_TAG, origin_path])
    row = next(r for r in inventory() if r["vg_name"] == vg and r["lv_name"] == snap)
    if row["origin_uuid"] != layout["origin_uuid"] or row["lv_attr"][0] != "s":
        raise UpdateError("LVM did not create a valid root snapshot.")
    destination = BOOT / "nobara-updater" / job_id
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    from .update_state import atomic_json
    atomic_json(destination / "owner.json", {"owner": "nobara-updater", "job": job_id, "backend": "lvm"})
    entry = Path(layout["entry"])
    kernel = os.uname().release
    for source in boot_payloads(entry):
        shutil.copy2(source, destination / source.name)
    config = job / "lvm-recovery.conf"
    values = dict(job=job_id, vg=vg, origin=lv, origin_uuid=layout["origin_uuid"], snapshot=snap,
                  snapshot_uuid=row["lv_uuid"], restored_entry="nobara-restored-" + job_id)
    config.write_text("".join(f"NB_{key.upper()}={shlex.quote(value)}\n" for key, value in values.items()))
    image = destination / "recovery.img"
    subprocess.run(["dracut", "--force", "--no-hostonly-cmdline", "--kver", kernel, "--add", "nobara-rollback lvm crypt",
                    "--include", str(config), "/etc/nobara-rollback.conf", str(image)], check=True)
    subprocess.run(["lsinitrd", str(image)], check=True, stdout=subprocess.DEVNULL)
    options = None
    lines = []
    env = grub_variables()

    def root_options(value, variables):
        tokens = shlex.split(" ".join(expand_bls("options", value, variables)))
        tokens = [p for p in tokens if not p.startswith(("nobara.rollback=", "rd.lvm.lv=", "root=", "resume="))]
        return tokens + ["root=/dev/" + origin_path, "rd.lvm.lv=" + origin_path]

    for line in entry.read_text().splitlines():
        if not line.strip():
            continue  # GRUB stops reading an entry at a blank line
        fields = line.split(None, 1)
        if len(fields) != 2:
            lines.append(line)
            continue
        key, value = fields
        if key == "title":
            line = "title Nobara — previous kernel (" + job_id[:8] + ")"
        elif key in {"linux", "initrd"}:
            line = key + " " + " ".join("/" + str((destination / Path(p).name).relative_to(BOOT)) for p in expand_bls(key, value, env))
        elif key == "options":
            options = root_options(value, env)
            line = "options " + " ".join(options)
            if "$tuned_params" in value.split():
                # Keep the first restored boot identical to the saved system.
                # After confirmation, restore only the dynamic TuneD argument;
                # kernelopts must not later switch this entry to another root.
                dynamic = shlex.join(root_options(value, dict(env, tuned_params=""))) + " $tuned_params"
                atomic_json(destination / "bls-source.json", dict(options=dynamic, resolved_options=" ".join(options)))
        lines.append(line)
    if options is None:
        raise UpdateError("Recovery boot entry is missing root options.")
    # A separate normal entry keeps copied old boot files usable after merge.
    # Replace initrd in place: the source entry's own position is one GRUB reads
    recovery_lines, placed = [], False
    for line in lines:
        if line.startswith("initrd "):
            if not placed:
                recovery_lines.append("initrd /" + str(image.relative_to(BOOT)))
                placed = True
        elif line.startswith("options "):
            recovery_lines.append("options " + " ".join(options) + " noresume nobara.rollback=" + job_id)
        elif line.startswith("title "):
            # Distinct from the restored entry, which boots the root without merging the snapshot
            recovery_lines.append("title Nobara — restore previous system (" + job_id[:8] + ")")
        else:
            recovery_lines.append(line)
    if not placed:
        raise UpdateError("Recovery boot entry is missing an initrd line.")
    entry_id = "nobara-recovery-" + job_id
    result = dict(layout, created=True, entry_id=entry_id, snapshot=snap,
                  snapshot_uuid=row["lv_uuid"], restored_entry=values["restored_entry"])
    save_recovery_entry(result, "\n".join(recovery_lines) + "\n", restored_text="\n".join(lines) + "\n")
    os.sync()
    return result


def restore_tuned_options(job_id, origin):
    """Restore dynamic tuning only for a confirmed, updater-owned normal entry."""
    from .update_boot import write_boot_file
    directory = BOOT / "nobara-updater" / job_id
    source = directory / "bls-source.json"
    if not source.exists():
        return  # Older snapshots and entries without TuneD have no template.
    owner = directory / "owner.json"
    entry = BOOT / "loader/entries" / ("nobara-restored-" + job_id + ".conf")
    if (any(p.is_symlink() for p in (directory, source, owner, entry))
            or json.loads(owner.read_text()) != dict(owner="nobara-updater", job=job_id, backend="lvm")):
        raise UpdateError("Cannot verify ownership of the restored LVM boot entry.")
    record = json.loads(source.read_text())
    if (not isinstance(record, dict) or set(record) != {"options", "resolved_options"}
            or any(not isinstance(v, str) or "\n" in v or "\r" in v for v in record.values())):
        raise UpdateError("Invalid saved LVM boot options.")
    desired = record["options"]
    plain, count = re.subn(r"(?<!\S)\$tuned_params(?!\S)", "", desired)
    root = name(origin["vg_name"]) + "/" + name(origin["lv_name"])
    for value in (plain, record["resolved_options"]):
        tokens = shlex.split(value)
        if (count != 1 or "$" in value
                or [p for p in tokens if p.startswith("root=")] != ["root=/dev/" + root]
                or [p for p in tokens if p.startswith("rd.lvm.lv=")] != ["rd.lvm.lv=" + root]
                or any(p.startswith(("nobara.rollback=", "resume=")) for p in tokens)):
            raise UpdateError("Saved LVM boot options do not identify the confirmed root.")
    text = entry.read_text()
    current = re.findall(r"(?m)^options\s+(.+)$", text)
    if current == [desired]:
        return  # An interrupted cleanup can safely repeat this step.
    if current != [record["resolved_options"]]:
        logging.warning("Keeping manually changed boot options in %s; dynamic TuneD parameters were not restored.", entry.name)
        return
    # The archived initrds stay intact: TuneD's live overlay path may refer to
    # the boot-image archive while running the restored kernel.
    write_boot_file(entry, text=re.sub(r"(?m)^options\s+.+$", lambda _: "options " + desired, text))


def finish(layout, job_id, state_root=None):
    """Retire only this confirmed update's snapshot and restore its reserve.

    Classic snapshot origins suppress discards and add write amplification.
    Retention therefore ends after successful boot validation on LVM. Btrfs
    has different retention semantics and is handled separately.
    """
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise UpdateError("Invalid recovery job identifier.")
    from .update_recovery import grub_environment
    from .update_state import STATE_DIR
    state_root = STATE_DIR if state_root is None else state_root
    env = grub_environment()
    if env.get("nobara_fallback"):
        raise UpdateError("Cannot release recovery storage before boot confirmation.")
    rows = inventory()
    origins = [r for r in rows if r["lv_uuid"] == layout["origin_uuid"] and r["vg_uuid"] == layout["vg_uuid"]]
    if len(origins) != 1:
        raise UpdateError("Cannot verify the confirmed root LV.")
    vg = name(origins[0]["vg_name"])
    snapshots = [r for r in owned_snapshots(rows, origins[0]) if r["lv_name"] == "nobara_rollback_" + job_id]
    entry = BOOT / "loader/entries" / ("nobara-recovery-" + job_id + ".conf")
    if env.get("saved_entry") == entry.stem:
        raise UpdateError("Cannot retire the selected recovery entry.")
    if env.get("saved_entry") == "nobara-restored-" + job_id:
        restore_tuned_options(job_id, origins[0])
    # Remove the menu entry before its backing snapshot, so interruption
    # cannot leave a selectable destructive recovery without a snapshot.
    entry.unlink(missing_ok=True)
    os.sync()
    for snapshot in snapshots:
        if layout.get("snapshot_uuid") and snapshot["lv_uuid"] != layout["snapshot_uuid"]:
            raise UpdateError("The recovery snapshot identity changed.")
        output(["lvm", "lvremove", "--yes", vg + "/" + snapshot["lv_name"]])
    reserves = [r for r in inventory() if r["vg_uuid"] == layout["vg_uuid"] and r["lv_name"] == "nobara_reserve"]
    if reserves:
        if len(reserves) != 1 or RESERVE_TAG not in tags(reserves[0]) or reserves[0]["lv_attr"][1] != "r":
            raise UpdateError("The recovery reserve name is already in use.")
    else:
        output(["lvm", "lvcreate", "--yes", "--size", str(layout["snapshot_bytes"]) + "B", "--name", "nobara_reserve",
                "--permission", "r", "--zero", "n", "--wipesignatures", "n", "--addtag", RESERVE_TAG, vg])
    # Only paths carrying our ownership record are eligible for cleanup.
    # Keep the selected restored kernel/images after a rollback.
    for directory in (BOOT / "nobara-updater").glob("*"):
        if not re.fullmatch(r"[a-f0-9]{32}", directory.name) or directory.is_symlink():
            continue
        owner = directory / "owner.json"
        if not owner.is_file() or json.loads(owner.read_text()) != dict(owner="nobara-updater", job=directory.name, backend="lvm"):
            continue
        identifiers = ["nobara-recovery-" + directory.name, "nobara-restored-" + directory.name]
        # Keep the archives and boot images while another snapshot still
        # depends on them, even if it is not the selected entry.
        if any(r["lv_name"] == "nobara_rollback_" + directory.name for r in owned_snapshots(inventory(), origins[0])):
            continue
        archives = state_root / "jobs" / directory.name
        if not archives.is_symlink():
            for filename in ("boot.tar", "efi.tar"):
                (archives / filename).unlink(missing_ok=True)
        if env.get("saved_entry") in identifiers:
            continue
        for identifier in identifiers:
            (BOOT / "loader/entries" / (identifier + ".conf")).unlink(missing_ok=True)
        shutil.rmtree(directory)
    os.sync()
