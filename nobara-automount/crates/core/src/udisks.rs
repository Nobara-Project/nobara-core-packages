//! Blocking udisks2 D-Bus client.
//!
//! All privileged work the manager does goes through udisks2, whose own polkit
//! rules decide what needs authentication. Note that for an *internal* (non-USB,
//! `HintSystem`) drive, udisks uses the `*-system` polkit actions for
//! mount/unlock and `filesystem-unmount-others` for unmounting a filesystem it
//! did not itself mount (e.g. one mounted by systemd's automount); on a stock
//! install these are `auth_admin_keep`, so the user is prompted for admin once
//! per session. Writing `/etc/fstab` (`modify-system-configuration`) prompts
//! too. Whether Nobara ships a polkit rule to make those passwordless for
//! active local sessions is a packaging decision, not something this code
//! assumes.
//!
//! Using udisks (rather than mounting ourselves) is what lets the manager
//! coexist with GNOME Disks / KDE / the file managers: there is a single
//! authority for the device's mount state and its persistent configuration.
//!
//! Writing an fstab entry does not itself reload systemd; the orchestrator is
//! responsible for `daemon-reload` and starting/stopping the generated
//! `.automount` unit if it wants the change to take effect before the next boot.
//!
//! `zbus`'s blocking API is used so the (GTK) caller can run these on a worker
//! thread without pulling in an async runtime.

use std::collections::HashMap;

use zbus::blocking::{fdo::ObjectManagerProxy, Connection};
use zbus::zvariant::{OwnedObjectPath, OwnedValue, Value};

use crate::config::{self, FstabItem};
use crate::error::{Error, Result};

const SERVICE: &str = "org.freedesktop.UDisks2";
const MANAGER_PATH: &str = "/org/freedesktop/UDisks2";
const IFACE_BLOCK: &str = "org.freedesktop.UDisks2.Block";
const IFACE_FILESYSTEM: &str = "org.freedesktop.UDisks2.Filesystem";
const IFACE_ENCRYPTED: &str = "org.freedesktop.UDisks2.Encrypted";

#[zbus::proxy(
    interface = "org.freedesktop.UDisks2.Block",
    default_service = "org.freedesktop.UDisks2"
)]
trait Block {
    fn add_configuration_item(
        &self,
        item: &(String, HashMap<String, Value<'_>>),
        options: HashMap<String, Value<'_>>,
    ) -> zbus::Result<()>;

    fn remove_configuration_item(
        &self,
        item: &(String, HashMap<String, Value<'_>>),
        options: HashMap<String, Value<'_>>,
    ) -> zbus::Result<()>;

    fn update_configuration_item(
        &self,
        old_item: &(String, HashMap<String, Value<'_>>),
        new_item: &(String, HashMap<String, Value<'_>>),
        options: HashMap<String, Value<'_>>,
    ) -> zbus::Result<()>;

    #[zbus(property, name = "IdUUID")]
    fn id_uuid(&self) -> zbus::Result<String>;
    #[zbus(property)]
    fn configuration(&self) -> zbus::Result<Vec<(String, HashMap<String, OwnedValue>)>>;
}

#[zbus::proxy(
    interface = "org.freedesktop.UDisks2.Filesystem",
    default_service = "org.freedesktop.UDisks2"
)]
trait Filesystem {
    fn mount(&self, options: HashMap<String, Value<'_>>) -> zbus::Result<String>;
    fn unmount(&self, options: HashMap<String, Value<'_>>) -> zbus::Result<()>;
    fn take_ownership(&self, options: HashMap<String, Value<'_>>) -> zbus::Result<()>;

    #[zbus(property)]
    fn mount_points(&self) -> zbus::Result<Vec<Vec<u8>>>;
}

#[zbus::proxy(
    interface = "org.freedesktop.UDisks2.Encrypted",
    default_service = "org.freedesktop.UDisks2"
)]
trait Encrypted {
    fn unlock(
        &self,
        passphrase: &str,
        options: HashMap<String, Value<'_>>,
    ) -> zbus::Result<OwnedObjectPath>;
    fn lock(&self, options: HashMap<String, Value<'_>>) -> zbus::Result<()>;

    #[zbus(property)]
    fn cleartext_device(&self) -> zbus::Result<OwnedObjectPath>;
}

/// Whether a device has an fstab/crypttab entry, and whose.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConfigState {
    /// No entry for this device.
    None,
    /// An entry carrying nobara's marker.
    Managed,
    /// An entry *without* our marker — written by the user or another tool. We
    /// must not add a competing one.
    Foreign,
}

/// A block device as the manager cares about it.
#[derive(Debug, Clone)]
pub struct DeviceInfo {
    pub object_path: String,
    pub uuid: String,
    pub fstype: String,
    pub usage: String,
    pub label: String,
    /// Kernel device node, e.g. `/dev/sda2`.
    pub device: String,
    /// Has a mountable `Filesystem` interface.
    pub has_filesystem: bool,
    /// Is a LUKS container (`Encrypted` interface present) — locked or not.
    pub is_encrypted: bool,
    /// A LUKS container that is currently *locked* (no cleartext device).
    pub is_locked: bool,
    /// Object path of the unlocked cleartext device, or "" when locked / not a
    /// container. Lets the UI tell whether a container backs a system mount.
    pub cleartext_path: String,
    /// udisks's `HintIgnore` — set for devices that should not be presented to
    /// the user (ESP, recovery partitions, etc.). The UI must not offer these.
    pub hint_ignore: bool,
    /// Current mount points (decoded from udisks bytestrings). Note: for an
    /// `x-systemd.automount` entry this stays empty until something traverses
    /// the mount point, so an empty list does not prove the drive is unusable.
    pub mount_points: Vec<String>,
    /// Whether/how this device appears in `/etc/fstab`.
    pub fstab_state: ConfigState,
    /// Whether/how this device (a LUKS container) appears in `/etc/crypttab`.
    pub crypttab_state: ConfigState,
}

impl DeviceInfo {
    pub fn is_mounted(&self) -> bool {
        !self.mount_points.is_empty()
    }
    /// True if this device has an fstab entry nobara manages.
    pub fn managed(&self) -> bool {
        self.fstab_state == ConfigState::Managed
    }
    /// True if nobara manages a crypttab (auto-unlock) entry for this container.
    pub fn auto_unlock(&self) -> bool {
        self.crypttab_state == ConfigState::Managed
    }
}

/// Thin handle onto the udisks2 system-bus service.
pub struct Udisks {
    conn: Connection,
}

impl Udisks {
    /// Connect to the system bus.
    pub fn system() -> Result<Self> {
        Ok(Self {
            conn: Connection::system()?,
        })
    }

    fn block_proxy(&self, path: &str) -> Result<BlockProxyBlocking<'_>> {
        Ok(BlockProxyBlocking::builder(&self.conn)
            .destination(SERVICE)?
            .path(path.to_string())?
            .build()?)
    }

    fn fs_proxy(&self, path: &str) -> Result<FilesystemProxyBlocking<'_>> {
        Ok(FilesystemProxyBlocking::builder(&self.conn)
            .destination(SERVICE)?
            .path(path.to_string())?
            .build()?)
    }

    fn enc_proxy(&self, path: &str) -> Result<EncryptedProxyBlocking<'_>> {
        Ok(EncryptedProxyBlocking::builder(&self.conn)
            .destination(SERVICE)?
            .path(path.to_string())?
            .build()?)
    }

    /// Enumerate every block device udisks knows about.
    pub fn list_devices(&self) -> Result<Vec<DeviceInfo>> {
        let om = ObjectManagerProxy::new(&self.conn, SERVICE, MANAGER_PATH)?;
        let objects = om.get_managed_objects()?;

        let mut out = Vec::new();
        for (path, ifaces) in objects {
            let block = match ifaces.get(IFACE_BLOCK) {
                Some(b) => b,
                None => continue,
            };
            let usage = get_str(block, "IdUsage").unwrap_or_default();
            let fstype = get_str(block, "IdType").unwrap_or_default();
            let uuid = get_str(block, "IdUUID").unwrap_or_default();
            let label = get_str(block, "IdLabel").unwrap_or_default();
            let device = get_bytestring(block, "Device").unwrap_or_default();

            let has_filesystem = ifaces.contains_key(IFACE_FILESYSTEM);
            let is_encrypted = ifaces.contains_key(IFACE_ENCRYPTED);
            // Object path of the unlocked (cleartext) device, or "" when locked
            // or not a container. "/" is udisks's sentinel for "no cleartext".
            let cleartext_path = ifaces
                .get(IFACE_ENCRYPTED)
                .and_then(|e| e.get("CleartextDevice"))
                .and_then(|v| OwnedObjectPath::try_from(v.clone()).ok())
                .map(|p| p.as_str().to_string())
                .filter(|p| p != "/")
                .unwrap_or_default();
            let is_locked = is_encrypted && cleartext_path.is_empty();

            let mount_points = ifaces
                .get(IFACE_FILESYSTEM)
                .and_then(|fs| fs.get("MountPoints"))
                .map(decode_mount_points)
                .unwrap_or_default();

            let hint_ignore = get_bool(block, "HintIgnore").unwrap_or(false);
            let config = get_configuration(block);
            let fstab_state = config_state_of(&config, "fstab", "opts");
            let crypttab_state = config_state_of(&config, "crypttab", "options");

            out.push(DeviceInfo {
                object_path: path.to_string(),
                uuid,
                fstype,
                usage,
                label,
                device,
                has_filesystem,
                is_encrypted,
                is_locked,
                cleartext_path,
                hint_ignore,
                mount_points,
                fstab_state,
                crypttab_state,
            });
        }
        Ok(out)
    }

    /// Find the block object for a filesystem UUID. Prefers a Filesystem-bearing
    /// object and, among duplicates (e.g. multi-device btrfs), a mounted one,
    /// with a stable tiebreak so the result is deterministic.
    pub fn find_by_uuid(&self, uuid: &str) -> Result<DeviceInfo> {
        // An empty/invalid uuid must not match an arbitrary device (an empty
        // string would otherwise match the first mounted filesystem, e.g. a
        // snap loop).
        if !config::valid_uuid(uuid) {
            return Err(Error::InvalidInput(format!("invalid uuid {uuid:?}")));
        }
        let mut matches: Vec<DeviceInfo> = self
            .list_devices()?
            .into_iter()
            .filter(|d| d.uuid == uuid)
            .collect();
        matches.sort_by(|a, b| {
            (!a.has_filesystem, !a.is_mounted(), &a.object_path).cmp(&(
                !b.has_filesystem,
                !b.is_mounted(),
                &b.object_path,
            ))
        });
        matches
            .into_iter()
            .next()
            .ok_or_else(|| Error::DeviceNotFound(uuid.to_string()))
    }

    /// Mount a filesystem now (udisks picks the mount point, unless an fstab
    /// entry exists — then it honours that). Returns the mount point. An
    /// already-mounted filesystem is treated as success.
    pub fn mount(&self, dev: &DeviceInfo) -> Result<String> {
        if !dev.has_filesystem {
            return Err(Error::MissingInterface(dev.device.clone(), "Filesystem"));
        }
        let fs = self.fs_proxy(&dev.object_path)?;
        match fs.mount(HashMap::new()) {
            Ok(mp) => Ok(mp),
            Err(e) => match Error::from_method(e) {
                Error::AlreadyMounted => {
                    // Read the live mount point; `dev` is a snapshot and is
                    // typically empty in exactly this automount race.
                    let live = fs.mount_points().unwrap_or_default();
                    Ok(live.first().map(|b| decode_cstr(b)).unwrap_or_default())
                }
                other => Err(other),
            },
        }
    }

    /// Unmount a filesystem now. An already-unmounted filesystem is success.
    pub fn unmount(&self, dev: &DeviceInfo) -> Result<()> {
        if !dev.has_filesystem {
            return Err(Error::MissingInterface(dev.device.clone(), "Filesystem"));
        }
        let fs = self.fs_proxy(&dev.object_path)?;
        match fs.unmount(HashMap::new()) {
            Ok(()) => Ok(()),
            Err(e) => match Error::from_method(e) {
                Error::NotMounted => Ok(()),
                other => Err(other),
            },
        }
    }

    /// Give the calling user ownership of a mounted filesystem's top folder
    /// (`recursive`: and of everything inside it), through udisks's
    /// `Filesystem.TakeOwnership` (polkit action
    /// `org.freedesktop.udisks2.filesystem-take-ownership`, which prompts for
    /// admin). Only for filesystems that store Unix owners (see
    /// [`config::stores_owners`]); udisks itself refuses the others.
    pub fn take_ownership(&self, dev: &DeviceInfo, recursive: bool) -> Result<()> {
        if !dev.has_filesystem {
            return Err(Error::MissingInterface(dev.device.clone(), "Filesystem"));
        }
        if !config::stores_owners(&dev.fstype) {
            return Err(Error::InvalidInput(format!(
                "{} ({}) has no Unix file owners to change",
                dev.device, dev.fstype
            )));
        }
        let fs = self.fs_proxy(&dev.object_path)?;
        let mut options: HashMap<String, Value<'_>> = HashMap::new();
        options.insert("recursive".to_string(), Value::from(recursive));
        fs.take_ownership(options).map_err(Error::from_method)
    }

    /// Unlock a LUKS container, returning the cleartext device's object path.
    pub fn unlock(&self, dev: &DeviceInfo, passphrase: &str) -> Result<String> {
        if !dev.is_encrypted {
            return Err(Error::MissingInterface(dev.device.clone(), "Encrypted"));
        }
        let enc = self.enc_proxy(&dev.object_path)?;
        enc.unlock(passphrase, HashMap::new())
            .map(|p| p.to_string())
            .map_err(Error::from_method)
    }

    /// Persist a drive to `/etc/fstab` via udisks (prompts for admin auth).
    /// Idempotent: if we already manage an entry for this device it is updated
    /// in place; if the device already has a *foreign* fstab entry we refuse,
    /// rather than add a second line that would double-mount it.
    pub fn add_fstab(&self, dev: &DeviceInfo, item: &FstabItem) -> Result<()> {
        // Validate before anything reaches fstab.
        if dev.usage != "filesystem" {
            return Err(Error::InvalidInput(format!(
                "{} has no mountable filesystem (usage={:?})",
                dev.device, dev.usage
            )));
        }
        if !config::valid_uuid(&dev.uuid) {
            return Err(Error::InvalidInput(format!("invalid uuid {:?}", dev.uuid)));
        }
        if item.fstype.trim().is_empty() || item.fstype.chars().any(|c| c.is_whitespace()) {
            return Err(Error::InvalidInput(format!(
                "invalid filesystem type {:?}",
                item.fstype
            )));
        }
        if !config::is_managed(&item.opts) {
            return Err(Error::InvalidInput(
                "fstab options are missing the nobara marker".into(),
            ));
        }
        // The item must actually describe this device, and stay inside our
        // mount root (a release build no longer relies on fstab_item's
        // debug_assert).
        if item.fsname != format!("UUID={}", dev.uuid) {
            return Err(Error::InvalidInput(format!(
                "fstab source {:?} does not match device UUID {}",
                item.fsname, dev.uuid
            )));
        }
        let root_prefix = format!("{}/", config::MOUNT_ROOT);
        if !item.dir.starts_with(&root_prefix)
            || item.dir.split('/').any(|c| c == "..")
        {
            return Err(Error::InvalidInput(format!(
                "mount point {:?} is outside {}",
                item.dir, config::MOUNT_ROOT
            )));
        }

        let block = self.block_proxy(&dev.object_path)?;
        // Guard against the object path having been reused for a different
        // device since `dev` was enumerated (hot-swap).
        if block.id_uuid()? != dev.uuid {
            return Err(Error::InvalidInput(
                "device at this path changed since it was listed".into(),
            ));
        }
        let config = block.configuration().map_err(Error::from_method)?;
        let new = ("fstab".to_string(), fstab_details(item));

        // If an existing nobara-managed entry is present, update it in place —
        // unless it is already exactly what we want (avoid a needless
        // modify-system-configuration prompt and fstab reordering).
        if let Some(old_details) = config.iter().find_map(|(kind, details)| {
            (kind == "fstab" && fstab_is_managed(details)).then(|| details.clone())
        }) {
            if details_match(&old_details, item) {
                return Ok(());
            }
            let old = ("fstab".to_string(), owned_to_value_map(old_details));
            return block
                .update_configuration_item(&old, &new, HashMap::new())
                .map_err(Error::from_method);
        }

        // A foreign fstab entry means the user already configured this device;
        // don't add a competing line.
        if config
            .iter()
            .any(|(kind, details)| kind == "fstab" && !fstab_is_managed(details))
        {
            return Err(Error::ForeignFstabEntry);
        }

        block
            .add_configuration_item(&new, HashMap::new())
            .map_err(Error::from_method)
    }

    /// Set up LUKS auto-unlock at boot for a locked/unlocked container by adding
    /// a `/etc/crypttab` entry via udisks (prompts for admin auth). udisks stores
    /// the passphrase in a root-only keyfile under `/etc/luks-keys/` and unlocks
    /// the container at boot; the inner filesystem's fstab entry then mounts it.
    ///
    /// Idempotent: if we already manage a crypttab entry for this container it is
    /// left as is; if the container has a *foreign* crypttab entry we refuse.
    pub fn add_crypttab(&self, dev: &DeviceInfo, passphrase: &str) -> Result<()> {
        if !dev.is_encrypted {
            return Err(Error::MissingInterface(dev.device.clone(), "Encrypted"));
        }
        // The Encrypted interface also covers BitLocker etc.; our entry forces
        // `luks`, which would never unlock a non-LUKS container.
        if dev.fstype != "crypto_LUKS" {
            return Err(Error::InvalidInput(format!(
                "{} is not a LUKS container (type {:?})",
                dev.device, dev.fstype
            )));
        }
        if passphrase.is_empty() {
            return Err(Error::InvalidInput("empty passphrase".into()));
        }
        if !config::valid_uuid(&dev.uuid) {
            return Err(Error::InvalidInput(format!("invalid uuid {:?}", dev.uuid)));
        }
        let block = self.block_proxy(&dev.object_path)?;
        if block.id_uuid()? != dev.uuid {
            return Err(Error::InvalidInput(
                "device at this path changed since it was listed".into(),
            ));
        }
        let config = block.configuration().map_err(Error::from_method)?;
        match config_state_of(&config, "crypttab", "options") {
            ConfigState::Managed => return Ok(()),
            ConfigState::Foreign => return Err(Error::ForeignCrypttabEntry),
            ConfigState::None => {}
        }

        let mut details: HashMap<String, Value<'static>> = HashMap::new();
        details.insert("name".to_string(), bytestring(&format!("luks-{}", dev.uuid)));
        details.insert("device".to_string(), bytestring(&format!("UUID={}", dev.uuid)));
        details.insert("options".to_string(), bytestring(&config::crypttab_opts()));
        details.insert("passphrase-contents".to_string(), bytestring(passphrase));
        // passphrase-path omitted → udisks writes /etc/luks-keys/luks-<uuid> (0600).
        block
            .add_configuration_item(&("crypttab".to_string(), details), HashMap::new())
            .map_err(Error::from_method)
    }

    /// Remove the nobara-managed crypttab (auto-unlock) entry for a container.
    /// Only entries carrying our marker are removed. Returns the number removed.
    pub fn remove_managed_crypttab(&self, dev: &DeviceInfo) -> Result<usize> {
        let block = self.block_proxy(&dev.object_path)?;
        let config = block.configuration().map_err(Error::from_method)?;
        let mut removed = 0;
        for (kind, details) in config {
            if kind != "crypttab" || !item_is_managed(&details, "options") {
                continue;
            }
            // Remove requires name/device/passphrase-path/options, all present in
            // the non-secret Configuration — echo them back verbatim.
            let item = ("crypttab".to_string(), owned_to_value_map(details));
            block
                .remove_configuration_item(&item, HashMap::new())
                .map_err(Error::from_method)?;
            removed += 1;
        }
        Ok(removed)
    }

    /// Remove the nobara-managed fstab entry for a drive (prompts for admin
    /// auth). Only entries carrying our marker are removed; anything the user
    /// configured by hand is left untouched. Returns the mount-point dirs that
    /// were removed, so the caller can stop exactly the generated units for
    /// those paths (which may belong to a different user than the caller).
    pub fn remove_managed_fstab(&self, dev: &DeviceInfo) -> Result<Vec<String>> {
        let block = self.block_proxy(&dev.object_path)?;
        let config = block.configuration().map_err(Error::from_method)?;
        let mut removed_dirs = Vec::new();
        for (kind, details) in config {
            if kind != "fstab" || !fstab_is_managed(&details) {
                continue;
            }
            let dir = details
                .get("dir")
                .and_then(|v| Vec::<u8>::try_from(v.clone()).ok())
                .map(|b| decode_cstr(&b));
            let item = ("fstab".to_string(), owned_to_value_map(details));
            block
                .remove_configuration_item(&item, HashMap::new())
                .map_err(Error::from_method)?;
            if let Some(d) = dir {
                removed_dirs.push(d);
            }
        }
        Ok(removed_dirs)
    }
}

/// Build the udisks `a{sv}` detail map for an fstab item. `fsname`/`dir`/`type`/
/// `opts` are NUL-terminated bytestrings (udisks reads them as C strings);
/// `freq`/`passno` are int32.
fn fstab_details(item: &FstabItem) -> HashMap<String, Value<'static>> {
    let mut m: HashMap<String, Value<'static>> = HashMap::new();
    m.insert("fsname".to_string(), bytestring(&item.fsname));
    m.insert("dir".to_string(), bytestring(&item.dir));
    m.insert("type".to_string(), bytestring(&item.fstype));
    m.insert("opts".to_string(), bytestring(&item.opts));
    m.insert("freq".to_string(), Value::from(item.freq));
    m.insert("passno".to_string(), Value::from(item.passno));
    m
}

/// A NUL-terminated `ay` bytestring value, as udisks expects.
fn bytestring(s: &str) -> Value<'static> {
    let mut bytes = s.as_bytes().to_vec();
    bytes.push(0);
    Value::from(bytes)
}

/// Echo a config item's values back as borrowable `Value`s for Remove/Update,
/// exactly as udisks handed them to us (so the match is byte-for-byte).
fn owned_to_value_map(details: HashMap<String, OwnedValue>) -> HashMap<String, Value<'static>> {
    details.into_iter().map(|(k, v)| (k, Value::from(v))).collect()
}

/// Classify a device's entries of a given config `kind` ("fstab" or
/// "crypttab"), reading the marker from `opts_key` ("opts" for fstab,
/// "options" for crypttab).
fn config_state_of(
    config: &[(String, HashMap<String, OwnedValue>)],
    kind: &str,
    opts_key: &str,
) -> ConfigState {
    let mut foreign = false;
    for (k, details) in config {
        if k != kind {
            continue;
        }
        if item_is_managed(details, opts_key) {
            return ConfigState::Managed;
        }
        foreign = true;
    }
    if foreign {
        ConfigState::Foreign
    } else {
        ConfigState::None
    }
}

fn get_str(map: &HashMap<String, OwnedValue>, key: &str) -> Option<String> {
    map.get(key)
        .and_then(|v| String::try_from(v.clone()).ok())
        .map(|s| s.trim_end_matches('\0').to_string())
}

fn get_bool(map: &HashMap<String, OwnedValue>, key: &str) -> Option<bool> {
    map.get(key).and_then(|v| bool::try_from(v.clone()).ok())
}

fn get_bytestring(map: &HashMap<String, OwnedValue>, key: &str) -> Option<String> {
    map.get(key)
        .and_then(|v| Vec::<u8>::try_from(v.clone()).ok())
        .map(|b| decode_cstr(&b))
}

fn get_configuration(
    map: &HashMap<String, OwnedValue>,
) -> Vec<(String, HashMap<String, OwnedValue>)> {
    map.get("Configuration")
        .and_then(|v| Vec::<(String, HashMap<String, OwnedValue>)>::try_from(v.clone()).ok())
        .unwrap_or_default()
}

/// True if an existing fstab config item decodes to exactly `item` (so there is
/// nothing to update).
fn details_match(details: &HashMap<String, OwnedValue>, item: &FstabItem) -> bool {
    let s = |k: &str| {
        details
            .get(k)
            .and_then(|v| Vec::<u8>::try_from(v.clone()).ok())
            .map(|b| decode_cstr(&b))
    };
    let i = |k: &str| details.get(k).and_then(|v| i32::try_from(v.clone()).ok());
    s("fsname").as_deref() == Some(&item.fsname)
        && s("dir").as_deref() == Some(&item.dir)
        && s("type").as_deref() == Some(&item.fstype)
        && s("opts").as_deref() == Some(&item.opts)
        && i("freq") == Some(item.freq)
        && i("passno") == Some(item.passno)
}

/// True if a config item's option string (`opts_key`) carries nobara's marker.
fn item_is_managed(details: &HashMap<String, OwnedValue>, opts_key: &str) -> bool {
    details
        .get(opts_key)
        .and_then(|v| Vec::<u8>::try_from(v.clone()).ok())
        .map(|b| config::is_managed(&decode_cstr(&b)))
        .unwrap_or(false)
}

fn fstab_is_managed(details: &HashMap<String, OwnedValue>) -> bool {
    item_is_managed(details, "opts")
}

fn decode_mount_points(v: &OwnedValue) -> Vec<String> {
    Vec::<Vec<u8>>::try_from(v.clone())
        .map(|list| list.iter().map(|b| decode_cstr(b)).collect())
        .unwrap_or_default()
}

/// Decode a udisks bytestring (`ay`, often NUL-terminated) to a String.
fn decode_cstr(bytes: &[u8]) -> String {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    String::from_utf8_lossy(&bytes[..end]).into_owned()
}
