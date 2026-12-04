//! Minimal blocking systemd (`org.freedesktop.systemd1`) client.
//!
//! Writing an fstab entry via udisks does not itself tell systemd about it, and
//! removing one leaves any `.automount` the fstab generator already created for
//! this boot armed — so a disabled drive would remount on next access until
//! reboot. The manager therefore reloads the manager and stops the generated
//! units itself.
//!
//! These calls use the `reload-daemon` and `manage-units` polkit actions. The
//! shipped polkit rule makes them passwordless for an active local wheel
//! session (and scopes `manage-units` to stopping `run-media-*` units and to
//! starting the packaged `nobara-automount-rmdir@.service`, whose command is
//! fixed; see [`Systemd::remove_mount_dir`]); without that rule they fall back
//! to the stock prompt. Callers treat failures here as
//! best-effort, so neither a prompt-less denial nor a missing rule blocks the
//! user-visible operation.

use zbus::blocking::Connection;
use zbus::zvariant::OwnedObjectPath;

use crate::config;
use crate::error::{Error, Result};

const SERVICE: &str = "org.freedesktop.systemd1";
const PATH: &str = "/org/freedesktop/systemd1";

#[zbus::proxy(
    interface = "org.freedesktop.systemd1.Manager",
    default_service = "org.freedesktop.systemd1",
    default_path = "/org/freedesktop/systemd1"
)]
trait Manager {
    // allow_interactive_auth: set the D-Bus ALLOW_INTERACTIVE_AUTHORIZATION flag
    // so that, when the shipped polkit rule is NOT in effect (no rule, or a
    // non-wheel user), systemd asks polkit to prompt instead of returning
    // InteractiveAuthorizationRequired — which the caller would otherwise
    // swallow as a silent failure, leaving a stale automount armed.
    #[zbus(allow_interactive_auth)]
    fn reload(&self) -> zbus::Result<()>;
    #[zbus(allow_interactive_auth)]
    fn stop_unit(&self, name: &str, mode: &str) -> zbus::Result<OwnedObjectPath>;
    #[zbus(allow_interactive_auth)]
    fn reset_failed_unit(&self, name: &str) -> zbus::Result<()>;
    #[zbus(allow_interactive_auth)]
    fn start_unit(&self, name: &str, mode: &str) -> zbus::Result<OwnedObjectPath>;
}

/// Handle onto the system systemd manager.
pub struct Systemd {
    proxy: ManagerProxyBlocking<'static>,
}

impl Systemd {
    pub fn system() -> Result<Self> {
        let conn = Connection::system()?;
        let proxy = ManagerProxyBlocking::builder(&conn)
            .destination(SERVICE)?
            .path(PATH)?
            .build()?;
        Ok(Self { proxy })
    }

    /// `systemctl daemon-reload`: re-run generators so fstab changes are seen.
    pub fn reload(&self) -> Result<()> {
        self.proxy.reload()?;
        Ok(())
    }

    /// Stop a unit (`mode` is usually `"replace"`).
    pub fn stop_unit(&self, name: &str, mode: &str) -> Result<()> {
        self.proxy.stop_unit(name, mode)?;
        Ok(())
    }

    /// Clear a unit's failed state (best-effort housekeeping).
    pub fn reset_failed_unit(&self, name: &str) -> Result<()> {
        self.proxy.reset_failed_unit(name)?;
        Ok(())
    }

    /// Remove a managed mount point directory left behind once its drive is
    /// off it. Enabling makes systemd create `/run/media/<user>/<uuid>` as
    /// root (inside root-owned `/run/media/<user>`), so the user cannot remove
    /// it; a stale one makes udisks mount the drive at `<uuid>1` instead.
    ///
    /// Starts the packaged `nobara-automount-rmdir@<escaped dir>.service`,
    /// whose fixed helper `/usr/libexec/nobara-automount-rmdir` re-checks the
    /// path and runs `rmdir` (polkit action
    /// `org.freedesktop.systemd1.manage-units`, verb `start`, passwordless for
    /// an active local wheel session through the shipped rule). `dir` must
    /// pass [`config::is_removable_mount_dir`]; if it is already gone, not a
    /// real directory, a mount point or not empty, nothing is started and
    /// `Ok(false)` is returned. `rmdir` itself refuses a non-empty directory or
    /// a mount point, so this can never delete data. Returns `Ok(true)` when
    /// the unit was started (it runs on its own; nothing waits for it).
    pub fn remove_mount_dir(&self, dir: &str) -> Result<bool> {
        let Some(name) = config::rmdir_unit_for(dir) else {
            return Err(Error::InvalidInput(format!("not a managed mount point: {dir:?}")));
        };
        // Gone already, a symlink, or not a directory: nothing to do.
        match std::fs::symlink_metadata(dir) {
            Ok(m) if m.file_type().is_dir() => {}
            _ => return Ok(false),
        }
        if is_mount_point(dir) {
            return Ok(false);
        }
        match std::fs::read_dir(dir) {
            Ok(mut it) => {
                if it.next().is_some() {
                    return Ok(false);
                }
            }
            Err(_) => return Ok(false),
        }
        self.proxy
            .start_unit(&name, "replace")
            .map_err(Error::from_method)?;
        Ok(true)
    }
}

/// Whether `dir` is currently a mount point (autofs included), per
/// `/proc/self/mountinfo`. If that cannot be read, assume it is, so nothing
/// is removed.
pub fn is_mount_point(dir: &str) -> bool {
    match std::fs::read_to_string("/proc/self/mountinfo") {
        Ok(mi) => config::mountinfo_has_mount_point(&mi, dir),
        Err(_) => true,
    }
}

/// Wait up to `timeout` for `dir` to stop being a mount point (stopping an
/// `.automount`/`.mount` unit only queues a job). Returns whether it is free.
pub fn wait_not_mount_point(dir: &str, timeout: std::time::Duration) -> bool {
    let end = std::time::Instant::now() + timeout;
    loop {
        if !is_mount_point(dir) {
            return true;
        }
        if std::time::Instant::now() >= end {
            return false;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
}

/// Escape a filesystem path into a systemd unit name with the given suffix
/// (`"mount"` or `"automount"`), e.g.
/// `/run/media/alice/UUID` → `run-media-alice-UUID.mount`. Uses the system
/// `systemd-escape` tool so the escaping (notably `-` → `\x2d`) matches the
/// fstab generator exactly. Returns `None` if the tool is unavailable or fails.
pub fn escape_path_unit(path: &str, suffix: &str) -> Option<String> {
    // Only escape genuine absolute paths; a relative/empty string would yield a
    // bogus unit name (e.g. "" -> "-.mount").
    if !path.starts_with('/') {
        return None;
    }
    let out = std::process::Command::new("/usr/bin/systemd-escape")
        .arg("-p")
        .arg(format!("--suffix={suffix}"))
        .arg("--")
        .arg(path)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let name = String::from_utf8(out.stdout).ok()?.trim().to_string();
    if name.is_empty() {
        None
    } else {
        Some(name)
    }
}
