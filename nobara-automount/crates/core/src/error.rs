//! Error type shared across the core.

/// Errors surfaced by the udisks client and migration logic.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("D-Bus error: {0}")]
    DBus(#[from] zbus::Error),

    #[error("D-Bus error: {0}")]
    Fdo(#[from] zbus::fdo::Error),

    /// A value failed validation before it would have been written to fstab.
    #[error("invalid input: {0}")]
    InvalidInput(String),

    /// The polkit authentication dialog was dismissed/cancelled by the user.
    #[error("authentication was cancelled")]
    AuthDismissed,

    /// Permission denied by polkit (not merely dismissed).
    #[error("not authorized")]
    NotAuthorized,

    /// The filesystem is already mounted (udisks `AlreadyMounted`).
    #[error("already mounted")]
    AlreadyMounted,

    /// The filesystem is not mounted (udisks `NotMounted`).
    #[error("not mounted")]
    NotMounted,

    /// The device is busy (udisks `DeviceBusy`) — e.g. a file is open on it.
    #[error("device is busy")]
    DeviceBusy,

    /// This device already has an unmanaged (user-written) fstab entry; adding
    /// another would risk double-mounting it.
    #[error("device already has an fstab entry not managed by nobara")]
    ForeignFstabEntry,

    /// This LUKS container already has an unmanaged (user-written) crypttab
    /// entry; we must not add a competing one.
    #[error("device already has a crypttab entry not managed by nobara")]
    ForeignCrypttabEntry,

    #[error("no udisks object found for UUID {0}")]
    DeviceNotFound(String),

    #[error("device {0} has no {1} interface")]
    MissingInterface(String, &'static str),

    #[error("{0}")]
    Other(String),
}

impl Error {
    /// Map a `zbus::Error` from a udisks *method* call into a specific variant
    /// where the D-Bus error name lets us, so callers can react (e.g. treat a
    /// dismissed auth prompt differently from a hard failure) without string
    /// matching. Non-method errors pass through as [`Error::DBus`].
    pub fn from_method(e: zbus::Error) -> Self {
        if let zbus::Error::MethodError(ref name, _, _) = e {
            // Error names look like org.freedesktop.UDisks2.Error.AlreadyMounted
            // or org.freedesktop.UDisks2.Error.NotAuthorizedDismissed.
            match name.as_str().rsplit('.').next().unwrap_or("") {
                "AlreadyMounted" => return Error::AlreadyMounted,
                "NotMounted" => return Error::NotMounted,
                "DeviceBusy" => return Error::DeviceBusy,
                "NotAuthorizedDismissed" => return Error::AuthDismissed,
                "NotAuthorized" | "NotAuthorizedCanObtain" | "NotAuthorizedCannotObtain" => {
                    return Error::NotAuthorized
                }
                _ => {}
            }
        }
        Error::DBus(e)
    }
}

/// Convenience alias.
pub type Result<T> = std::result::Result<T, Error>;
