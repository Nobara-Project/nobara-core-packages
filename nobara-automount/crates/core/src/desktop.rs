//! Per-user desktop shortcuts for mounted drives.
//!
//! The old manager let the user put a "shortcut" for a drive on their desktop —
//! a `Type=Link` `.desktop` file pointing at the mount point. It did this
//! through the root helper only because the whole app ran as root; here the GUI
//! is unprivileged and simply writes into the user's own `~/Desktop`, so no
//! privilege is involved.
//!
//! Shortcuts are identified by the mount point they link to (their
//! `URL=file://<mountpoint>` line), not by filename, so detection and removal
//! work regardless of how the file was named — including shortcuts the old
//! tool created, which used the same URL form.

use std::io;
use std::path::{Path, PathBuf};

/// Resolve the user's Desktop directory: `XDG_DESKTOP_DIR` from
/// `~/.config/user-dirs.dirs` if set, else `<home>/Desktop`. The config is
/// parsed as text (not sourced).
pub fn desktop_dir(home: &Path) -> PathBuf {
    let conf = home.join(".config/user-dirs.dirs");
    if let Ok(text) = std::fs::read_to_string(&conf) {
        if let Some(dir) = parse_desktop_dir(&text, home) {
            return dir;
        }
    }
    home.join("Desktop")
}

/// Parse an `XDG_DESKTOP_DIR=...` assignment out of a user-dirs.dirs body,
/// expanding a leading `$HOME`.
pub fn parse_desktop_dir(text: &str, home: &Path) -> Option<PathBuf> {
    for line in text.lines() {
        let line = line.trim();
        if line.starts_with('#') {
            continue;
        }
        let rest = match line.strip_prefix("XDG_DESKTOP_DIR=") {
            Some(r) => r.trim().trim_matches('"'),
            None => continue,
        };
        if let Some(sub) = rest.strip_prefix("$HOME/") {
            return Some(home.join(sub));
        } else if rest == "$HOME" {
            return Some(home.to_path_buf());
        } else if rest.starts_with('/') {
            return Some(PathBuf::from(rest));
        }
    }
    None
}

/// The `.desktop` body for a drive shortcut.
pub fn shortcut_contents(name: &str, mountpoint: &str) -> String {
    // Name is a single display line; strip anything that would break the field.
    let name = name.replace(['\n', '\r'], " ");
    format!(
        "[Desktop Entry]\nType=Link\nName={name}\nIcon=drive-removable-media\nURL=file://{mountpoint}\n"
    )
}

fn url_line(mountpoint: &str) -> String {
    format!("URL=file://{mountpoint}")
}

/// Find an existing shortcut on the desktop that links to `mountpoint`.
pub fn find_shortcut(desktop_dir: &Path, mountpoint: &str) -> Option<PathBuf> {
    let needle = url_line(mountpoint);
    for entry in std::fs::read_dir(desktop_dir).ok()?.flatten() {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("desktop") {
            continue;
        }
        if let Ok(contents) = std::fs::read_to_string(&path) {
            if contents.lines().any(|l| l.trim() == needle) {
                return Some(path);
            }
        }
    }
    None
}

/// Whether a shortcut for `mountpoint` already exists.
pub fn shortcut_exists(desktop_dir: &Path, mountpoint: &str) -> bool {
    find_shortcut(desktop_dir, mountpoint).is_some()
}

fn sanitize_filename(name: &str) -> String {
    let s: String = name
        .chars()
        .map(|c| if c == '/' || c.is_control() { '_' } else { c })
        .collect();
    let s = s.trim().trim_matches('.').trim();
    if s.is_empty() {
        "drive".to_string()
    } else {
        s.to_string()
    }
}

/// Create (or refresh) a desktop shortcut for `mountpoint`. Idempotent: if one
/// already links to this mount point it is rewritten in place; otherwise a new
/// file named after `name` is created.
pub fn create_shortcut(
    desktop_dir: &Path,
    name: &str,
    mountpoint: &str,
) -> io::Result<PathBuf> {
    std::fs::create_dir_all(desktop_dir)?;
    let path =
        find_shortcut(desktop_dir, mountpoint).unwrap_or_else(|| {
            desktop_dir.join(format!("{}.desktop", sanitize_filename(name)))
        });
    std::fs::write(&path, shortcut_contents(name, mountpoint))?;
    Ok(path)
}

/// Remove the shortcut linking to `mountpoint`, if any. Returns whether one was
/// removed.
pub fn remove_shortcut(desktop_dir: &Path, mountpoint: &str) -> io::Result<bool> {
    match find_shortcut(desktop_dir, mountpoint) {
        Some(path) => {
            std::fs::remove_file(path)?;
            Ok(true)
        }
        None => Ok(false),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_xdg_desktop_dir() {
        let home = Path::new("/home/alice");
        assert_eq!(
            parse_desktop_dir("XDG_DESKTOP_DIR=\"$HOME/Desktop\"\n", home),
            Some(PathBuf::from("/home/alice/Desktop"))
        );
        assert_eq!(
            parse_desktop_dir("XDG_DESKTOP_DIR=\"$HOME/Skrivebord\"\n", home),
            Some(PathBuf::from("/home/alice/Skrivebord"))
        );
        assert_eq!(
            parse_desktop_dir("XDG_DESKTOP_DIR=\"/data/desk\"\n", home),
            Some(PathBuf::from("/data/desk"))
        );
        assert_eq!(parse_desktop_dir("# just a comment\n", home), None);
    }

    #[test]
    fn falls_back_to_home_desktop() {
        // No user-dirs.dirs under this temp home → <home>/Desktop.
        let home = std::env::temp_dir().join(format!("nobara-dt-{}", std::process::id()));
        assert_eq!(desktop_dir(&home), home.join("Desktop"));
    }

    #[test]
    fn shortcut_body_is_a_link() {
        let body = shortcut_contents("Games", "/run/media/alice/UUID");
        assert!(body.contains("Type=Link"));
        assert!(body.contains("Name=Games"));
        assert!(body.contains("URL=file:///run/media/alice/UUID"));
    }

    #[test]
    fn create_find_remove_roundtrip() {
        let dir = std::env::temp_dir().join(format!("nobara-sc-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let mp = "/run/media/alice/ABCD-1234";
        assert!(!shortcut_exists(&dir, mp));
        let p = create_shortcut(&dir, "My Disk", mp).unwrap();
        assert!(p.exists());
        assert!(shortcut_exists(&dir, mp));
        // Idempotent: a second create reuses the same file.
        let p2 = create_shortcut(&dir, "My Disk", mp).unwrap();
        assert_eq!(p, p2);
        assert!(remove_shortcut(&dir, mp).unwrap());
        assert!(!shortcut_exists(&dir, mp));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn sanitizes_filenames() {
        assert_eq!(sanitize_filename("a/b"), "a_b");
        assert_eq!(sanitize_filename(""), "drive");
        assert_eq!(sanitize_filename("  .. "), "drive");
    }
}
