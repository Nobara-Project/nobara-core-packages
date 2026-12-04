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

/// Filesystems that keep Unix owners on disk: a new one's top folder belongs to
/// root, so the user cannot write to it until they take ownership. FAT, exFAT
/// and NTFS are mounted with `uid=`/`gid=` instead and never need it.
pub fn stores_owners(fstype: &str) -> bool {
    matches!(
        fstype.trim().to_ascii_lowercase().as_str(),
        "ext2" | "ext3" | "ext4" | "xfs" | "btrfs" | "f2fs"
    )
}

/// Whether a mounted filesystem's top folder is in the user's way: it keeps
/// Unix owners, it is mounted read-write, and the user cannot write to its top
/// folder.
pub fn needs_ownership(fstype: &str, read_only: bool, writable: bool) -> bool {
    stores_owners(fstype) && !read_only && !writable
}

/// Whether to hand a mounted drive's top folder to the user automatically
/// (top folder only, no prompt): on top of [`needs_ownership`], the folder must
/// belong to root (never take a folder from another real user) and the drive
/// must not look like an operating-system root (`looks_like_os_root`: the
/// mount root has both `etc` and `usr` directories), whose `/` must stay root's.
pub fn should_auto_own(
    fstype: &str,
    read_only: bool,
    writable: bool,
    owner_uid: u32,
    looks_like_os_root: bool,
) -> bool {
    owner_uid == 0 && !looks_like_os_root && needs_ownership(fstype, read_only, writable)
}

/// Whether `dir` is exactly a managed mount point, `/run/media/<user>/<uuid>`
/// as [`mountpoint_for`] builds it (any valid user, since an entry may belong
/// to another account), and so safe to hand to a root `rmdir` once the drive is
/// off it. Anything else — a relative path, another parent, extra or missing
/// components, `.`/`..`, an empty component, a NUL — is refused.
pub fn is_removable_mount_dir(dir: &str) -> bool {
    if dir.contains('\0') {
        return false;
    }
    let Some(rest) = dir.strip_prefix(MOUNT_ROOT).and_then(|r| r.strip_prefix('/')) else {
        return false;
    };
    let parts: Vec<&str> = rest.split('/').collect();
    let [user, uuid] = parts.as_slice() else { return false };
    valid_user(user) && valid_uuid(uuid) && mountpoint_for(user, uuid) == dir
}

/// The packaged template that removes an unused mount folder
/// (`/usr/lib/systemd/system/nobara-automount-rmdir@.service`).
pub const RMDIR_TEMPLATE: &str = "nobara-automount-rmdir";

/// `systemd-escape --path` for an absolute path without `//`, `.` or `..`
/// components (which [`is_removable_mount_dir`] guarantees): drop the outer
/// slashes, `/` becomes `-`, ASCII letters, digits, `:`, `_` and `.` stay
/// (except a leading `.`), every other byte becomes `\xNN`.
pub fn escape_path(path: &str) -> String {
    let trimmed = path.trim_matches('/');
    if trimmed.is_empty() {
        return "-".to_string();
    }
    let mut out = String::with_capacity(trimmed.len());
    for (i, b) in trimmed.bytes().enumerate() {
        match b {
            b'/' => out.push('-'),
            b'.' if i == 0 => out.push_str("\\x2e"),
            b if b.is_ascii_alphanumeric() || matches!(b, b':' | b'_' | b'.') => {
                out.push(b as char)
            }
            b => out.push_str(&format!("\\x{b:02x}")),
        }
    }
    out
}

/// The `nobara-automount-rmdir@<escaped dir>.service` instance that removes
/// `dir`, or `None` if `dir` is not a managed mount point
/// ([`is_removable_mount_dir`]).
pub fn rmdir_unit_for(dir: &str) -> Option<String> {
    is_removable_mount_dir(dir).then(|| format!("{RMDIR_TEMPLATE}@{}.service", escape_path(dir)))
}

/// Decode the octal escapes (`\040` space, `\011` tab, `\012` newline, `\134`
/// backslash) the kernel uses for paths in `/proc/self/mountinfo`.
fn unescape_mountinfo(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\\'
            && i + 3 < b.len()
            && b[i + 1..i + 4].iter().all(|c| (b'0'..=b'7').contains(c))
        {
            let v = u32::from(b[i + 1] - b'0') * 64
                + u32::from(b[i + 2] - b'0') * 8
                + u32::from(b[i + 3] - b'0');
            out.push(v as u8);
            i += 4;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Whether `dir` is a mount point (of anything, autofs included) according to
/// the text of a `/proc/<pid>/mountinfo` file (field 5 is the mount point).
pub fn mountinfo_has_mount_point(mountinfo: &str, dir: &str) -> bool {
    mountinfo
        .lines()
        .filter_map(|l| l.split(' ').nth(4))
        .any(|mp| unescape_mountinfo(mp) == dir)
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
    fn ownership_is_offered_only_for_unix_filesystems_the_user_cannot_write() {
        for fs in ["ext4", "EXT3", "ext2", "btrfs", "xfs", "f2fs"] {
            assert!(stores_owners(fs), "{fs}");
            assert!(needs_ownership(fs, false, false), "{fs}");
            assert!(!needs_ownership(fs, false, true), "{fs} writable");
            assert!(!needs_ownership(fs, true, false), "{fs} read-only");
        }
        for fs in ["vfat", "exfat", "ntfs", "ntfs3", "", "swap", "crypto_LUKS"] {
            assert!(!stores_owners(fs), "{fs}");
            assert!(!needs_ownership(fs, false, false), "{fs}");
        }
    }

    #[test]
    fn auto_ownership_only_from_root_and_never_for_an_os_root() {
        assert!(should_auto_own("ext4", false, false, 0, false));
        assert!(should_auto_own("btrfs", false, false, 0, false));
        // Owned by another real user: never taken.
        assert!(!should_auto_own("ext4", false, false, 1001, false));
        // Looks like an installed system's root.
        assert!(!should_auto_own("ext4", false, false, 0, true));
        // Already writable, read-only, or no Unix owners.
        assert!(!should_auto_own("ext4", false, true, 0, false));
        assert!(!should_auto_own("ext4", true, false, 0, false));
        assert!(!should_auto_own("vfat", false, false, 0, false));
        assert!(!should_auto_own("ntfs", false, false, 0, false));
    }

    #[test]
    fn removable_mount_dir_is_exactly_a_managed_mount_point() {
        assert!(is_removable_mount_dir(
            "/run/media/tcrider/f0ae54a5-5a47-466b-9a84-00a7a3e4c5de"
        ));
        assert!(is_removable_mount_dir("/run/media/other/2D21-7906"));
        assert!(is_removable_mount_dir(&mountpoint_for("alice", "73DECD07391B8C1A")));
        for bad in [
            "",
            "/",
            "/run/media",
            "/run/media/",
            "/run/media/tcrider",
            "/run/media/tcrider/",
            "/run/media//UUID",
            "/run/media/tcrider/UUID/",
            "/run/media/tcrider/UUID/sub",
            "/run/media/tcrider/..",
            "/run/media/tcrider/.",
            "/run/media/../UUID",
            "/run/media/tcrider/../../etc",
            "/run/media/tcrider/UU ID",
            "/run/media/tcrider/UUID\0",
            "/run/media/tc\0rider/UUID",
            "run/media/tcrider/UUID",
            "/run/mediaX/tcrider/UUID",
            "/run/media2/tcrider/UUID",
            "//run/media/tcrider/UUID",
            "/home/tcrider/UUID",
            "/etc/fstab",
        ] {
            assert!(!is_removable_mount_dir(bad), "{bad:?}");
        }
    }

    #[test]
    fn path_escaping_matches_systemd_escape() {
        // Expected values from `systemd-escape --path`.
        assert_eq!(escape_path("/"), "-");
        assert_eq!(escape_path("/run/media/me/0486c248-5bcb"), "run-media-me-0486c248\\x2d5bcb");
        assert_eq!(escape_path("/run/media/a.b/2D21-7906"), "run-media-a.b-2D21\\x2d7906");
        assert_eq!(escape_path("/run/media/u/x:y_z"), "run-media-u-x:y_z");
        assert_eq!(escape_path("/.hidden/a b"), "\\x2ehidden-a\\x20b");
    }

    #[test]
    fn rmdir_unit_is_the_packaged_template_for_managed_dirs_only() {
        assert_eq!(
            rmdir_unit_for("/run/media/me/0486c248-5bcb").as_deref(),
            Some("nobara-automount-rmdir@run-media-me-0486c248\\x2d5bcb.service")
        );
        assert_eq!(
            rmdir_unit_for("/run/media/tcrider/73DECD07391B8C1A").as_deref(),
            Some("nobara-automount-rmdir@run-media-tcrider-73DECD07391B8C1A.service")
        );
        for bad in ["/", "/run/media/me", "/run/media/me/../x", "/etc/x/y", "/run/media/me/a/b"] {
            assert_eq!(rmdir_unit_for(bad), None, "{bad:?}");
        }
    }

    /// Runs the packaged root helper (as whoever runs the tests) on paths
    /// it must refuse before it touches anything: wrong form (exit 2) or, for
    /// a well-formed path, a folder that does not exist (exit 3).
    #[test]
    fn rmdir_helper_refuses_bad_paths() {
        let helper = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../data/nobara-automount/usr/libexec/nobara-automount-rmdir"
        );
        let run = |args: &[&str]| {
            std::process::Command::new("/bin/sh")
                .arg(helper)
                .args(args)
                .env_clear()
                .env("PATH", "/usr/bin:/bin")
                .status()
                .expect("run helper")
                .code()
        };
        for bad in [
            "",
            "/",
            "/run/media",
            "/run/media/",
            "/run/media/me",
            "/run/media/me/",
            "/run/media//UUID",
            "/run/media/me/UUID/sub",
            "/run/media/me/..",
            "/run/media/me/.",
            "/run/media/../UUID",
            "/run/media/me/../../etc",
            "/run/media/me/UU ID",
            "/run/media/me/-rf",
            "/run/media/-me/UUID",
            "/run/media/me/UU*ID",
            "run/media/me/UUID",
            "/run/mediaX/me/UUID",
            "//run/media/me/UUID",
            "/etc/fstab",
            "/home/me/x",
        ] {
            assert_eq!(run(&[bad]), Some(2), "{bad:?}");
        }
        assert_eq!(run(&[]), Some(2));
        assert_eq!(run(&["/run/media/me/a", "/run/media/me/b"]), Some(2));
        assert_eq!(
            run(&["/run/media/nobara-automount-test-nobody/0000-0000-not-here"]),
            Some(3)
        );
    }

    #[test]
    fn mountinfo_mount_point_lookup() {
        let mi = "\
22 1 0:21 / / rw,relatime shared:1 - btrfs /dev/nvme0n1p2 rw\n\
97 30 0:52 / /run/media/tcrider/ABCD-1234 rw,relatime shared:50 - autofs systemd-1 rw,fd=60\n\
98 30 8:17 / /run/media/tcrider/My\\040Drive rw,nosuid shared:51 - ext4 /dev/sdb1 rw\n";
        assert!(mountinfo_has_mount_point(mi, "/"));
        assert!(mountinfo_has_mount_point(mi, "/run/media/tcrider/ABCD-1234"));
        assert!(mountinfo_has_mount_point(mi, "/run/media/tcrider/My Drive"));
        assert!(!mountinfo_has_mount_point(mi, "/run/media/tcrider/My\\040Drive"));
        assert!(!mountinfo_has_mount_point(mi, "/run/media/tcrider/ABCD"));
        assert!(!mountinfo_has_mount_point(mi, "/run/media/tcrider"));
        assert!(!mountinfo_has_mount_point("", "/"));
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
