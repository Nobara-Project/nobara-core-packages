//! nobara-mount-core — the UI-free core of nobara's drive mount manager.
//!
//! The manager used to mount drives out-of-band (a transient `systemd-mount`
//! unit at `/run/media/<user>/<uuid>`) independently of udisks2, the backend
//! KDE and GNOME both use. That raced with udisks: a drive could be mounted
//! twice at two paths, a file-manager eject left the manager's view stale, and
//! the LUKS code clobbered unrelated `/etc/crypttab` lines.
//!
//! This core instead makes udisks2 the single authority. Persistent mounts are
//! `/etc/fstab` entries created through udisks's configuration API (so GNOME
//! Disks / KDE see them immediately); the mount/unmount/unlock actions go
//! through udisks's D-Bus methods, governed by its own polkit rules. The result
//! coexists with the desktops instead of fighting them.
//!
//! - [`config`]  builds the fstab entries + options (pure).
//! - [`migrate`] parses legacy state for one-time migration (pure).
//! - [`udisks`]  the blocking udisks2 D-Bus client.

pub mod config;
pub mod desktop;
pub mod error;
pub mod migrate;
pub mod systemd;
pub mod udisks;

pub use error::{Error, Result};
