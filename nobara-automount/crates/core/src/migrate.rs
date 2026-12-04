//! Parsing of the *legacy* nobara-automount state so a one-time migration can
//! convert it to udisks fstab configuration.
//!
//! The old design recorded enabled drives in `/etc/nobara/automount/enabled.conf`
//! (and desktop-shortcut choices in `desktop_shortcuts.conf`) as one
//! `/dev/disk/by-uuid/<uuid>` path per line, and kept the real mount details —
//! the target user, filesystem type, and the full option string including any
//! probed `subvol=@` — in a per-instance env file under
//! `/etc/nobara/automount/.../*.env`. Migration must read those env files, not
//! just the UUID list: re-deriving the user or re-probing btrfs could move a
//! drive's mount path or its subvolume (e.g. relocating a Steam library).
//!
//! Only the *parsing* lives here (pure, testable). The orchestration that calls
//! udisks and tears down the old units is elsewhere.

use crate::config::{valid_user, valid_uuid};

/// Default path of the legacy enabled-drives config.
pub const LEGACY_ENABLED_CONF: &str = "/etc/nobara/automount/enabled.conf";
/// Default path of the legacy desktop-shortcut config.
pub const LEGACY_SHORTCUTS_CONF: &str = "/etc/nobara/automount/desktop_shortcuts.conf";
/// Root of the legacy per-instance env files.
pub const LEGACY_ENV_DIR: &str = "/etc/nobara/automount";

/// The mount details the old tool stored per drive in its `.env` file.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LegacyEnv {
    pub rwuser: Option<String>,
    pub uuid: Option<String>,
    pub fstype: Option<String>,
    pub opts: Option<String>,
}

impl LegacyEnv {
    /// The btrfs subvolume the old tool probed, if its option string recorded
    /// one — so migration can preserve it exactly.
    pub fn subvol(&self) -> Option<String> {
        self.opts.as_deref().and_then(subvol_from_opts)
    }
}

/// Extract the `subvol=` value from an option string, if present.
pub fn subvol_from_opts(opts: &str) -> Option<String> {
    opts.split(',').find_map(|o| {
        o.strip_prefix("subvol=").map(|v| v.to_string())
    })
}

/// Parse a legacy `KEY=VALUE` env file body into its mount details. Unknown
/// keys are ignored; a `UUID` that fails validation is dropped.
pub fn parse_env(text: &str) -> LegacyEnv {
    let mut env = LegacyEnv::default();
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let (key, val) = match line.split_once('=') {
            Some((k, v)) => (k.trim(), v.trim().trim_matches('"')),
            None => continue,
        };
        match key {
            "RWUSER" if valid_user(val) => env.rwuser = Some(val.to_string()),
            "UUID" if valid_uuid(val) => env.uuid = Some(val.to_string()),
            "FSTYPE" if !val.is_empty() => env.fstype = Some(val.to_string()),
            "OPTS" if !val.is_empty() => env.opts = Some(val.to_string()),
            _ => {}
        }
    }
    env
}

/// Extract the device UUIDs from a legacy `enabled.conf`/`desktop_shortcuts.conf`
/// body (lines of the form `/dev/disk/by-uuid/<uuid>`), keeping order and
/// dropping duplicates. UUIDs that fail validation are rejected.
pub fn parse_enabled_uuids(text: &str) -> Vec<String> {
    parse_enabled_report(text).0
}

/// Like [`parse_enabled_uuids`], but also returns the non-blank, non-comment
/// lines that were *not* accepted, so a migration can log what it skipped
/// instead of silently dropping it.
pub fn parse_enabled_report(text: &str) -> (Vec<String>, Vec<String>) {
    let mut accepted: Vec<String> = Vec::new();
    let mut rejected: Vec<String> = Vec::new();
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let uuid = line.strip_prefix("/dev/disk/by-uuid/").map(str::trim);
        match uuid {
            Some(u) if valid_uuid(u) => {
                let u = u.to_string();
                if !accepted.contains(&u) {
                    accepted.push(u);
                }
            }
            _ => rejected.push(line.to_string()),
        }
    }
    (accepted, rejected)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_by_uuid_lines() {
        let text = "\
/dev/disk/by-uuid/1111-2222
# a comment
/dev/disk/by-uuid/abcd-ef01

/dev/disk/by-uuid/1111-2222
";
        assert_eq!(parse_enabled_uuids(text), vec!["1111-2222", "abcd-ef01"]);
    }

    #[test]
    fn rejects_foreign_and_malformed_lines() {
        let text = "\
UUID=deadbeef
/dev/sda2
/dev/disk/by-uuid/
/dev/disk/by-uuid/good-uuid
/dev/disk/by-uuid/has/slash
/dev/disk/by-uuid/..
";
        let (accepted, rejected) = parse_enabled_report(text);
        assert_eq!(accepted, vec!["good-uuid"]);
        assert_eq!(rejected.len(), 5);
    }

    #[test]
    fn empty_input_is_empty() {
        assert!(parse_enabled_uuids("").is_empty());
        assert!(parse_enabled_uuids("\n\n   \n# only comments\n").is_empty());
    }

    #[test]
    fn parses_env_file() {
        let text = "\
RWUSER=tcrider
RW_UID=1000
RW_GID=1000
UUID=f0ae54a5-5a47-466b-9a84-00a7a3e4c5de
FSTYPE=btrfs
OPTS=rw,noatime,compress-force=zstd,subvol=@games
";
        let env = parse_env(text);
        assert_eq!(env.rwuser.as_deref(), Some("tcrider"));
        assert_eq!(env.uuid.as_deref(), Some("f0ae54a5-5a47-466b-9a84-00a7a3e4c5de"));
        assert_eq!(env.fstype.as_deref(), Some("btrfs"));
        assert_eq!(env.subvol().as_deref(), Some("@games"));
    }

    #[test]
    fn env_drops_invalid_uuid_and_quotes() {
        let env = parse_env("UUID=\"../etc\"\nFSTYPE=\"ext4\"\n");
        assert_eq!(env.uuid, None);
        assert_eq!(env.fstype.as_deref(), Some("ext4"));
    }

    #[test]
    fn subvol_extraction() {
        assert_eq!(subvol_from_opts("rw,subvol=@,noatime").as_deref(), Some("@"));
        assert_eq!(subvol_from_opts("rw,noatime"), None);
    }
}
