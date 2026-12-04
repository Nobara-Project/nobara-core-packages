//! Pure construction of the fstab configuration nobara-automount hands to
//! udisks2. No D-Bus, no I/O here — everything is a deterministic function of
//! its inputs, so it is fully unit-testable.
//!
//! The mount point and options are chosen so the entry coexists cleanly with
//! udisks2 and the desktops that drive it (GNOME Disks, KDE, Nautilus,
//! Dolphin): see [`COEXIST_OPTS`]. Every entry we create carries the
//! [`MARKER`] option so we can recognise our own entries later via udisks's
//! `Configuration` property without a side-car state file.
//!
//! Inputs are validated here ([`build_profile`], [`valid_uuid`],
//! [`valid_user`]) because a malformed value would be written verbatim into
//! `/etc/fstab` by udisks: an empty filesystem type, for instance, shifts the
//! fstab fields so the generator produces a hard, no-`nofail` boot dependency —
//! i.e. an unbootable system — and the mangled line also loses our marker, so
//! the tool could neither see nor remove it afterwards.

/// Marker option written into every entry's option list. `x-*` options are
/// preserved by mount/systemd/udisks and ignored by the kernel, so this is a
/// durable, round-trip-safe tag identifying an entry as ours.
pub const MARKER: &str = "x-nobara-automount";

/// Where nobara mounts drives. Same parent udisks uses for removable media, so
/// the file managers show them in the usual place.
pub const MOUNT_ROOT: &str = "/run/media";

/// Options appended to every managed entry so KDE/GNOME + udisks cooperate:
/// - `nosuid`,`nodev`  — sane hardening for a data volume (note: *not* noexec,
///   so games/apps on the drive still run);
/// - `nofail`          — a missing device never blocks boot;
/// - `x-systemd.automount` — mount on first access and never a hard boot
///   dependency;
/// - `x-systemd.device-timeout=5s` — if the backing device is absent (unplugged,
///   reformatted, or a still-locked LUKS volume), accesses fail fast instead of
///   hanging for the 45–90s default device timeout;
/// - `x-gvfs-show`     — show it in Nautilus/Dolphin like any other volume.
pub const COEXIST_OPTS: &[&str] = &[
    "nosuid",
    "nodev",
    "nofail",
    "x-systemd.automount",
    "x-systemd.device-timeout=5s",
    "x-gvfs-show",
    MARKER,
];

const BASE_OPTS: &[&str] = &["rw", "noatime", "lazytime"];

/// Filesystem types we will configure, keyed by the *probed* type. Anything not
/// here is refused rather than written blindly into fstab.
pub fn is_supported_fstype(fstype: &str) -> bool {
    matches!(
        fstype.trim().to_ascii_lowercase().as_str(),
        "ext2" | "ext3" | "ext4" | "xfs" | "btrfs" | "f2fs" | "vfat" | "fat"
            | "fat32" | "exfat" | "ntfs" | "ntfs3" | "ntfs-3g" | "lowntfs-3g"
    )
}

/// A token safe to interpolate into an fstab `UUID=` source: non-empty, not a
/// path component (`.`/`..`/contains `/`), and restricted to the characters
/// real filesystem/LUKS/FAT/NTFS identifiers use.
pub fn valid_uuid(uuid: &str) -> bool {
    !uuid.is_empty()
        && uuid != "."
        && uuid != ".."
        && uuid
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | ':' | '.'))
}

/// A username safe to interpolate into the mount-point path: non-empty, not a
/// path component, no whitespace or control characters.
pub fn valid_user(user: &str) -> bool {
    !user.is_empty()
        && user != "."
        && user != ".."
        && !user.contains('/')
        && !user.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn safe_subvol(sv: &str) -> bool {
    !sv.is_empty()
        && !sv.chars().any(|c| c == ',' || c.is_whitespace() || c.is_control())
}

/// A filesystem type + mount options ready to drop into an fstab entry.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MountProfile {
    /// Filesystem type as it must appear in fstab (e.g. `ext4`, `lowntfs-3g`).
    pub fstype: String,
    /// Comma-joined option string.
    pub opts: String,
}

/// A fully resolved fstab entry (the six fstab fields). udisks turns this into
/// the `a{sv}` "fstab" configuration item (see the `udisks` module).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FstabItem {
    pub fsname: String,
    pub dir: String,
    pub fstype: String,
    pub opts: String,
    pub freq: i32,
    pub passno: i32,
}

/// Canonical mount point for a drive: `/run/media/<user>/<uuid>`.
pub fn mountpoint_for(user: &str, uuid: &str) -> String {
    format!("{MOUNT_ROOT}/{user}/{uuid}")
}

fn opt_name(opt: &str) -> &str {
    match opt.split_once('=') {
        Some((name, _)) => name,
        None => opt,
    }
}

/// Merge option lists preserving order and dropping duplicates *by name*, so we
/// never emit `nofail` twice. Earlier wins. (This dedups by option name only;
/// it does not reconcile semantically opposite options — callers must not feed
/// it both `rw` and `ro`. Our inputs never do.)
pub fn merge_opts<I, S>(groups: I) -> String
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut seen: Vec<String> = Vec::new();
    let mut out: Vec<String> = Vec::new();
    for g in groups {
        for opt in g.as_ref().split(',').filter(|o| !o.is_empty()) {
            let name = opt_name(opt).to_string();
            if seen.contains(&name) {
                continue;
            }
            seen.push(name);
            out.push(opt.to_string());
        }
    }
    out.join(",")
}

/// Build the mount profile for a filesystem, mirroring the tuning the old
/// Python `compute_mount_opts` used, plus the coexistence options. Returns an
/// error for a filesystem type we do not support, rather than letting an
/// unknown/empty type reach fstab.
///
/// `uid`/`gid` are applied only to filesystems that cannot express on-disk
/// ownership (vfat/exfat/ntfs); native Linux filesystems (ext*/xfs/btrfs/f2fs)
/// carry real ownership on disk and are left to it, exactly as a plain udisks
/// mount would. `btrfs_subvol` (e.g. `@`) is included when provided and safe.
pub fn build_profile(
    fstype: &str,
    uid: u32,
    gid: u32,
    btrfs_subvol: Option<&str>,
) -> Result<MountProfile, String> {
    let fs = fstype.trim().to_ascii_lowercase();
    if !is_supported_fstype(&fs) {
        return Err(format!("unsupported or missing filesystem type: {fstype:?}"));
    }

    let (fs_out, specific): (String, String) = match fs.as_str() {
        "ext2" | "ext3" | "ext4" | "xfs" => (fs.clone(), String::new()),
        "f2fs" => (
            fs.clone(),
            "compress_algorithm=zstd,compress_chksum,atgc,gc_merge".to_string(),
        ),
        "btrfs" => {
            let mut s =
                "compress-force=zstd,space_cache=v2,autodefrag,ssd_spread".to_string();
            if let Some(sv) = btrfs_subvol {
                // Don't silently drop an unsafe subvol: mounting the top level
                // instead would relocate the user's data (e.g. a Steam library).
                if !safe_subvol(sv) {
                    return Err(format!("unsafe btrfs subvolume name: {sv:?}"));
                }
                s.push_str(&format!(",subvol={sv}"));
            }
            (fs.clone(), s)
        }
        "vfat" | "fat" | "fat32" => (
            "vfat".to_string(),
            format!("uid={uid},gid={gid},utf8=1,umask=0022"),
        ),
        "exfat" => ("exfat".to_string(), format!("uid={uid},gid={gid},umask=0022")),
        // Use the ntfs-3g (FUSE, lowntfs-3g) driver, not the in-kernel ntfs3:
        // ntfs3 refuses a volume with the dirty bit set (common after a Windows
        // fast-startup/unsafe-unplug), which would silently fail to mount. The
        // 3g driver mounts those, matching the previous tool's behaviour. The
        // `-3g`/`lowntfs-3g` spellings are accepted so a migrated legacy entry
        // (which stored FSTYPE=lowntfs-3g) round-trips.
        "ntfs" | "ntfs3" | "ntfs-3g" | "lowntfs-3g" => (
            "lowntfs-3g".to_string(),
            format!("uid={uid},gid={gid},umask=0022"),
        ),
        other => return Err(format!("unsupported filesystem type: {other}")),
    };

    let base = BASE_OPTS.join(",");
    let coexist = COEXIST_OPTS.join(",");
    let opts = if specific.is_empty() {
        merge_opts([base.as_str(), coexist.as_str()])
    } else {
        merge_opts([base.as_str(), specific.as_str(), coexist.as_str()])
    };

    Ok(MountProfile { fstype: fs_out, opts })
}

/// Assemble the fstab entry for a drive given its profile. Callers must have
/// validated `uuid`/`user` ([`valid_uuid`]/[`valid_user`]); this asserts it in
/// debug builds as a backstop.
pub fn fstab_item(uuid: &str, user: &str, profile: &MountProfile) -> FstabItem {
    debug_assert!(valid_uuid(uuid), "invalid uuid reached fstab_item");
    debug_assert!(valid_user(user), "invalid user reached fstab_item");
    FstabItem {
        fsname: format!("UUID={uuid}"),
        dir: mountpoint_for(user, uuid),
        fstype: profile.fstype.clone(),
        opts: profile.opts.clone(),
        freq: 0,
        passno: 0,
    }
}

/// True if an fstab/crypttab option string is one nobara created.
pub fn is_managed(opts: &str) -> bool {
    opts.split(',').any(|o| o == MARKER)
}

/// Options for a nobara-managed `/etc/crypttab` entry (LUKS auto-unlock at
/// boot). Must be whitespace-free — udisks rejects whitespace in the options
/// field. `nofail` keeps an absent encrypted drive from stalling boot; `tries=1`
/// makes a wrong/stale stored key fail quietly instead of dropping to an
/// interactive passphrase prompt on every boot; and the marker lets us
/// recognise (and only remove) our own entry.
///
/// Deliberately NO `x-systemd.device-timeout`: unlike the fstab automount
/// (evaluated at first access), the cryptsetup service is evaluated at early
/// boot, and `nofail` already avoids a boot wait — a short timeout would only
/// make a slow-to-appear drive (HDD spin-up, USB enclosure) miss its unlock.
pub fn crypttab_opts() -> String {
    format!("luks,discard,nofail,tries=1,{MARKER}")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn profile(fs: &str) -> MountProfile {
        build_profile(fs, 1000, 1000, None).expect("supported fs")
    }

    #[test]
    fn mountpoint_is_uuid_scoped() {
        assert_eq!(
            mountpoint_for("tcrider", "ABCD-1234"),
            "/run/media/tcrider/ABCD-1234"
        );
    }

    #[test]
    fn merge_dedups_by_name_keeping_first() {
        let merged = merge_opts(["rw,noatime,nofail", "nofail,uid=1000,x-gvfs-show", "uid=2000"]);
        assert_eq!(merged, "rw,noatime,nofail,uid=1000,x-gvfs-show");
    }

    #[test]
    fn unsupported_or_empty_fstype_is_rejected() {
        assert!(build_profile("", 0, 0, None).is_err());
        assert!(build_profile("   ", 0, 0, None).is_err());
        assert!(build_profile("crypto_LUKS", 0, 0, None).is_err());
        assert!(build_profile("swap", 0, 0, None).is_err());
        assert!(build_profile("squashfs", 0, 0, None).is_err());
    }

    #[test]
    fn every_profile_is_coexistence_tagged() {
        for fs in ["ext4", "btrfs", "xfs", "f2fs", "vfat", "exfat", "ntfs"] {
            let p = profile(fs);
            assert!(is_managed(&p.opts), "{fs} missing marker: {}", p.opts);
            for needed in [
                "nofail",
                "x-systemd.automount",
                "x-systemd.device-timeout=5s",
                "x-gvfs-show",
            ] {
                assert!(
                    p.opts.split(',').any(|o| o == needed),
                    "{fs} missing {needed}: {}",
                    p.opts
                );
            }
            assert!(!p.opts.split(',').any(|o| o == "noexec"), "{fs} has noexec");
        }
    }

    #[test]
    fn native_fs_has_no_uid_option() {
        for fs in ["ext4", "xfs", "btrfs"] {
            let p = profile(fs);
            assert!(
                !p.opts.split(',').any(|o| o.starts_with("uid=")),
                "{fs} should not carry uid=: {}",
                p.opts
            );
        }
    }

    #[test]
    fn foreign_fs_carries_uid_gid() {
        for fs in ["vfat", "exfat", "ntfs"] {
            let p = profile(fs);
            assert!(p.opts.contains("uid=1000"), "{fs}: {}", p.opts);
            assert!(p.opts.contains("gid=1000"), "{fs}: {}", p.opts);
        }
    }

    #[test]
    fn ntfs_uses_fuse_driver_for_dirty_bit_safety() {
        // Every spelling, including the legacy env's FSTYPE=lowntfs-3g, resolves
        // to the FUSE driver so a migrated NTFS drive is not rejected.
        for fs in ["ntfs", "ntfs3", "ntfs-3g", "lowntfs-3g"] {
            assert_eq!(profile(fs).fstype, "lowntfs-3g", "{fs}");
            assert!(is_supported_fstype(fs), "{fs}");
        }
    }

    #[test]
    fn btrfs_subvol_included_only_when_safe() {
        assert!(build_profile("btrfs", 0, 0, Some("@"))
            .unwrap()
            .opts
            .contains("subvol=@"));
        assert!(!build_profile("btrfs", 0, 0, None)
            .unwrap()
            .opts
            .contains("subvol="));
        // An injected option must be rejected, not silently dropped (which would
        // relocate the mount to the top-level subvolume).
        assert!(build_profile("btrfs", 0, 0, Some("@,exec")).is_err());
        assert!(build_profile("btrfs", 0, 0, Some("@ bad")).is_err());
    }

    #[test]
    fn crypttab_opts_are_whitespace_free_and_marked() {
        let o = crypttab_opts();
        assert!(!o.chars().any(|c| c.is_whitespace()), "{o}");
        assert!(is_managed(&o), "{o}");
        assert!(o.split(',').any(|x| x == "nofail"), "{o}");
    }

    #[test]
    fn uuid_validation() {
        assert!(valid_uuid("f0ae54a5-5a47-466b-9a84-00a7a3e4c5de"));
        assert!(valid_uuid("2D21-7906"));
        assert!(valid_uuid("73DECD07391B8C1A"));
        assert!(!valid_uuid(""));
        assert!(!valid_uuid("."));
        assert!(!valid_uuid(".."));
        assert!(!valid_uuid("has/slash"));
        assert!(!valid_uuid("has space"));
    }

    #[test]
    fn user_validation() {
        assert!(valid_user("tcrider"));
        assert!(!valid_user(""));
        assert!(!valid_user(".."));
        assert!(!valid_user("a/b"));
        assert!(!valid_user("has space"));
    }

    #[test]
    fn fstab_item_uses_uuid_source_and_uuid_path() {
        let p = profile("ext4");
        let item = fstab_item("UUID123", "alice", &p);
        assert_eq!(item.fsname, "UUID=UUID123");
        assert_eq!(item.dir, "/run/media/alice/UUID123");
        assert_eq!(item.fstype, "ext4");
        assert_eq!(item.freq, 0);
        assert_eq!(item.passno, 0);
    }
}
