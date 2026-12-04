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
//! session (and scopes `manage-units` to `run-media-*` units); without that
//! rule they fall back to the stock prompt. Callers treat failures here as
//! best-effort, so neither a prompt-less denial nor a missing rule blocks the
//! user-visible operation.

use zbus::blocking::Connection;
use zbus::zvariant::OwnedObjectPath;

use crate::error::Result;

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
