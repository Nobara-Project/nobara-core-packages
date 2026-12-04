//! Nobara Drive Mount Manager — GTK4 / libadwaita front-end.
//!
//! This is a thin UI over `nobara-mount-core`. It runs **unprivileged**: every
//! privileged operation goes through udisks2, whose polkit rules decide what
//! needs authentication. On a stock install, mounting/unlocking an *internal*
//! drive and writing `/etc/fstab` prompt for admin; Nobara may ship a scoped
//! polkit rule to make the active local session passwordless. There is no
//! pkexec self-elevation, no root GTK process, and no bespoke mount helper.
//!
//! All udisks calls are blocking, so they run on a worker thread and hand their
//! typed result back to the GTK main loop over an async-channel; the UI thread
//! never blocks on D-Bus.
//!
//! NOTE: this crate links GTK4 + libadwaita and must be built on a host with
//! `gtk4-devel`, `libadwaita-devel` and `glib2-devel`. The UI-free logic it
//! relies on lives in `nobara-mount-core`, which is unit tested independently.

use std::collections::HashSet;
use std::path::PathBuf;
use std::rc::Rc;

use adw::prelude::*;
use gtk::glib;

use nobara_mount_core::systemd::{self, Systemd};
use nobara_mount_core::udisks::{ConfigState, DeviceInfo, Udisks};
use nobara_mount_core::{config, desktop, Error};

/// What a passphrase prompt is collecting a passphrase *for*.
#[derive(Clone, Copy)]
enum PassAction {
    /// Unlock the container now, this session.
    UnlockNow,
    /// Store the passphrase so the container unlocks automatically at boot.
    EnableAutoUnlock,
}

const APP_ID: &str = "org.nobaraproject.DriveMountManager";

fn main() -> glib::ExitCode {
    let app = adw::Application::builder().application_id(APP_ID).build();
    app.connect_activate(build_ui);
    app.run()
}

/// Shared UI handles, refreshable in place.
struct Ui {
    window: adw::ApplicationWindow,
    toasts: adw::ToastOverlay,
    page: adw::PreferencesPage,
    refresh_btn: gtk::Button,
    groups: std::cell::RefCell<Vec<adw::PreferencesGroup>>,
    user: String,
    uid: u32,
    gid: u32,
    /// The user's Desktop directory, for drive shortcuts.
    desktop_dir: PathBuf,
    /// UUIDs whose top folder this run already tried to take ownership of, so
    /// a dismissed or failed polkit prompt is not repeated on every refresh.
    ownership_tried: std::cell::RefCell<HashSet<String>>,
}

fn current_user() -> (String, u32, u32) {
    // SAFETY: getuid/getgid are always-successful, thread-safe syscalls.
    let uid = unsafe { libc::getuid() };
    let gid = unsafe { libc::getgid() };
    // Resolve the real uid's name (correct even under su, unlike $USER).
    let user = glib::user_name().to_string_lossy().into_owned();
    let user = if user.is_empty() { uid.to_string() } else { user };
    (user, uid, gid)
}

fn build_ui(app: &adw::Application) {
    // A single-instance application can be activated again; reuse the window.
    if let Some(win) = app.active_window() {
        win.present();
        return;
    }

    let (user, uid, gid) = current_user();
    let desktop_dir = desktop::desktop_dir(&glib::home_dir());

    let page = adw::PreferencesPage::new();
    let toasts = adw::ToastOverlay::new();
    toasts.set_child(Some(&page));

    let header = adw::HeaderBar::new();
    let refresh_btn = gtk::Button::from_icon_name("view-refresh-symbolic");
    refresh_btn.set_tooltip_text(Some("Refresh"));
    header.pack_end(&refresh_btn);

    let toolbar = adw::ToolbarView::new();
    toolbar.add_top_bar(&header);
    toolbar.set_content(Some(&toasts));

    let window = adw::ApplicationWindow::builder()
        .application(app)
        .title("Nobara Drive Mount Manager")
        .default_width(760)
        .default_height(620)
        .content(&toolbar)
        .build();

    let ui = Rc::new(Ui {
        window: window.clone(),
        toasts,
        page,
        refresh_btn: refresh_btn.clone(),
        groups: std::cell::RefCell::new(Vec::new()),
        user,
        uid,
        gid,
        desktop_dir,
        ownership_tried: std::cell::RefCell::new(HashSet::new()),
    });

    {
        let ui = ui.clone();
        refresh_btn.connect_clicked(move |_| refresh(ui.clone()));
    }

    window.present();
    refresh(ui);
}

impl Ui {
    fn toast(&self, text: &str) {
        let t = adw::Toast::new(text);
        t.set_use_markup(false); // text may contain '&', '<' from device labels
        self.toasts.add_toast(t);
    }

    fn clear_groups(&self) {
        for g in self.groups.borrow_mut().drain(..) {
            self.page.remove(&g);
        }
    }

    fn add_group(&self, g: &adw::PreferencesGroup) {
        self.page.add(g);
        self.groups.borrow_mut().push(g.clone());
    }

    /// Lock the UI while a privileged operation is in flight; the follow-up
    /// refresh re-enables it. Also disables the (header-bar) Refresh button,
    /// which is outside the page and would otherwise bypass the lock.
    fn set_busy(&self, busy: bool) {
        self.page.set_sensitive(!busy);
        self.refresh_btn.set_sensitive(!busy);
    }
}

/// A drive the manager should let the user auto-mount: a real, supported,
/// non-system, non-ignored mountable filesystem with a stable UUID.
fn is_candidate(d: &DeviceInfo) -> bool {
    if !d.has_filesystem || d.usage != "filesystem" || d.hint_ignore {
        return false;
    }
    if d.device.starts_with("/dev/loop") {
        return false;
    }
    if !config::valid_uuid(&d.uuid) || !config::is_supported_fstype(&d.fstype) {
        return false;
    }
    match d.fstab_state {
        // A user-written entry already exists — don't offer to add a second.
        ConfigState::Foreign => false,
        // Keep a drive we manage in the list even while it is mounted.
        ConfigState::Managed => true,
        ConfigState::None => !d.mount_points.iter().any(|m| is_system_mount(m)),
    }
}

/// Whether a mount point belongs to the running system (compared by path
/// component, so `/bootleg` is not treated as under `/boot`).
fn is_system_mount(mp: &str) -> bool {
    if mp == "/" {
        return true;
    }
    let p = std::path::Path::new(mp);
    const ROOTS: &[&str] = &[
        "/boot", "/home", "/var", "/usr", "/efi", "/sysroot", "/nix", "/etc", "/opt",
        "/srv", "/root",
    ];
    ROOTS.iter().any(|r| p.starts_with(r))
}

/// The mount point of a mounted drive whose top folder should be handed to
/// the user automatically: a non-system mount whose top folder belongs to root
/// and is not writable by the user, on a read-write filesystem that keeps Unix
/// owners (ext4, btrfs, xfs, f2fs: created by root, so owned by root), and
/// that does not look like an operating-system root (`etc` + `usr`). `None`
/// when there is nothing to do.
fn auto_ownership_target(d: &DeviceInfo) -> Option<String> {
    use std::os::unix::fs::MetadataExt;
    d.mount_points.iter().find(|m| !is_system_mount(m)).filter(|mp| {
        let Ok(path) = std::ffi::CString::new(mp.as_bytes()) else { return false };
        let Ok(meta) = std::fs::metadata(mp.as_str()) else { return false };
        // SAFETY: `path` is a valid C string and `stat` is a plain out-buffer.
        let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
        let read_only = unsafe { libc::statvfs(path.as_ptr(), &mut stat) } == 0
            && stat.f_flag & libc::ST_RDONLY != 0;
        // SAFETY: `path` is a valid C string.
        let writable = unsafe { libc::access(path.as_ptr(), libc::W_OK) } == 0;
        let root = std::path::Path::new(mp.as_str());
        let os_root = root.join("etc").is_dir() && root.join("usr").is_dir();
        config::should_auto_own(&d.fstype, read_only, writable, meta.uid(), os_root)
    }).cloned()
}

/// On a worker thread: take ownership of `dev`'s top folder (top folder only)
/// if [`auto_ownership_target`] says so. `None` when nothing was attempted.
fn auto_take_ownership(u: &Udisks, dev: &DeviceInfo) -> Option<Result<(), Error>> {
    auto_ownership_target(dev)?;
    Some(u.take_ownership(dev, false))
}

/// Toast an automatic ownership failure (a dismissed prompt stays quiet).
fn report_ownership(ui: &Ui, res: Option<Result<(), Error>>) {
    match res {
        Some(Err(Error::AuthDismissed)) | Some(Ok(())) | None => {}
        Some(Err(e)) => ui.toast(&format!("Failed: {e}")),
    }
}

fn pretty_title(d: &DeviceInfo) -> String {
    if !d.label.is_empty() {
        d.label.clone()
    } else if !d.device.is_empty() {
        d.device.clone()
    } else {
        format!("UUID {}", d.uuid)
    }
}

fn subtitle(d: &DeviceInfo) -> String {
    let fs = if d.fstype.is_empty() { "unknown" } else { &d.fstype };
    if d.mount_points.is_empty() {
        format!("{} • {}", fs, d.device)
    } else {
        format!("{} • mounted at {}", fs, d.mount_points.join(", "))
    }
}

/// Enumerate devices on a worker thread and rebuild the UI on the main loop.
fn refresh(ui: Rc<Ui>) {
    let tried = ui.ownership_tried.borrow().clone();
    let (tx, rx) = async_channel::bounded(1);
    std::thread::spawn(move || {
        let res = Udisks::system().and_then(|u| {
            let devices = u.list_devices()?;
            // Drives we manage that are mounted with a root-owned top folder:
            // hand it to the user (once per drive per run).
            let mut owned = Vec::new();
            for d in devices.iter().filter(|d| d.managed() && d.is_mounted()) {
                if tried.contains(&d.uuid) || owned.iter().any(|(id, _)| id == &d.uuid) {
                    continue;
                }
                if let Some(r) = auto_take_ownership(&u, d) {
                    owned.push((d.uuid.clone(), r));
                }
            }
            Ok((devices, owned))
        });
        let _ = tx.send_blocking(res);
    });

    glib::spawn_future_local(async move {
        match rx.recv().await {
            Ok(Ok((devices, owned))) => {
                for (uuid, r) in owned {
                    ui.ownership_tried.borrow_mut().insert(uuid);
                    report_ownership(&ui, Some(r));
                }
                populate(&ui, devices)
            }
            Ok(Err(e)) => ui.toast(&format!("Could not read drives: {e}")),
            Err(_) => {}
        }
        // Always clear the busy lock, even if the refresh itself failed.
        ui.set_busy(false);
    });
}

fn populate(ui: &Rc<Ui>, devices: Vec<DeviceInfo>) {
    ui.clear_groups();

    // ---- Auto-mount drives ----
    let mount_group = adw::PreferencesGroup::new();
    mount_group.set_title("Auto-mount drives");
    mount_group.set_description(Some(
        "Enabled drives are added to /etc/fstab and mounted automatically. They \
         stay fully managed by your file manager and Disks app.",
    ));

    let mut seen = HashSet::new();
    let mut any_candidate = false;
    for d in devices.iter().filter(|d| is_candidate(d)) {
        // Dedupe multi-device btrfs members that share a UUID.
        if !seen.insert(d.uuid.clone()) {
            continue;
        }
        any_candidate = true;
        let row = adw::ActionRow::new();
        row.set_use_markup(false);
        row.set_title(&pretty_title(d));
        row.set_subtitle(&subtitle(d));

        // Auto-mount switch.
        let sw_auto = gtk::Switch::new();
        sw_auto.set_valign(gtk::Align::Center);
        sw_auto.set_tooltip_text(Some("Mount automatically at boot"));
        sw_auto.set_active(d.managed());
        let auto_lbl = gtk::Label::new(Some("Auto-mount"));
        auto_lbl.add_css_class("dim-label");
        {
            let ui2 = ui.clone();
            let dev = d.clone();
            sw_auto.connect_active_notify(move |s| {
                toggle_mount(ui2.clone(), dev.clone(), s.is_active());
            });
        }

        // Desktop-shortcut switch — only usable while the drive is auto-mounted
        // (the shortcut points at its mount point). Writing into the user's own
        // ~/Desktop needs no privilege.
        let mountpoint = config::mountpoint_for(&ui.user, &d.uuid);
        let sw_short = gtk::Switch::new();
        sw_short.set_valign(gtk::Align::Center);
        sw_short.set_tooltip_text(Some("Put a shortcut to this drive on the desktop"));
        sw_short.set_active(desktop::shortcut_exists(&ui.desktop_dir, &mountpoint));
        sw_short.set_sensitive(d.managed());
        let short_lbl = gtk::Label::new(Some("Shortcut"));
        short_lbl.add_css_class("dim-label");
        {
            let ui2 = ui.clone();
            let name = pretty_title(d);
            let mp = mountpoint.clone();
            sw_short.connect_active_notify(move |s| {
                toggle_shortcut(ui2.clone(), name.clone(), mp.clone(), s.is_active());
            });
        }

        row.add_suffix(&auto_lbl);
        row.add_suffix(&sw_auto);
        let gap = gtk::Separator::new(gtk::Orientation::Vertical);
        gap.set_margin_start(6);
        gap.set_margin_end(6);
        row.add_suffix(&gap);
        row.add_suffix(&short_lbl);
        row.add_suffix(&sw_short);
        mount_group.add(&row);
    }
    if !any_candidate {
        let row = adw::ActionRow::new();
        row.set_use_markup(false);
        row.set_title("No eligible drives found");
        row.set_subtitle("Internal and removable data drives appear here.");
        mount_group.add(&row);
    }
    ui.add_group(&mount_group);

    // ---- Encrypted containers ----
    // Object paths currently backing a system mount (e.g. root), so we can hide
    // the container that unlocks them — managing their boot unlock here is
    // pointless and a footgun (it would store the root passphrase to a keyfile).
    let system_paths: HashSet<&str> = devices
        .iter()
        .filter(|d| d.mount_points.iter().any(|m| is_system_mount(m)))
        .map(|d| d.object_path.as_str())
        .collect();
    let containers: Vec<&DeviceInfo> = devices
        .iter()
        .filter(|d| {
            d.is_encrypted
                && !d.device.starts_with("/dev/loop")
                && !(!d.cleartext_path.is_empty()
                    && system_paths.contains(d.cleartext_path.as_str()))
        })
        .collect();
    if !containers.is_empty() {
        let enc_group = adw::PreferencesGroup::new();
        enc_group.set_title("Encrypted drives");
        enc_group.set_description(Some(
            "Unlock a drive to use it now, and/or turn on auto-unlock so it opens \
             at boot (the passphrase is stored in a root-only key file).",
        ));
        for d in containers {
            let is_luks = d.fstype == "crypto_LUKS";
            let foreign_crypttab = d.crypttab_state == ConfigState::Foreign;
            let row = adw::ActionRow::new();
            row.set_use_markup(false);
            row.set_title(&pretty_title(d));
            let kind = if is_luks { "LUKS" } else { "Encrypted" };
            let state = if d.is_locked { "Locked" } else { "Unlocked" };
            row.set_subtitle(&format!("{} • {} • {}", kind, d.device, state));

            // Unlock now (only when locked). Works for any udisks-recognised
            // container.
            if d.is_locked {
                let btn = gtk::Button::with_label("Unlock");
                btn.set_valign(gtk::Align::Center);
                btn.add_css_class("suggested-action");
                let ui2 = ui.clone();
                let dev = (*d).clone();
                btn.connect_clicked(move |_| {
                    prompt_passphrase(ui2.clone(), dev.clone(), PassAction::UnlockNow)
                });
                row.add_suffix(&btn);
            }

            // Auto-unlock-at-boot is LUKS-only (crypttab forces `luks`). A
            // user-written crypttab entry is left alone: show it on but
            // non-interactive.
            if is_luks {
                let sw = gtk::Switch::new();
                sw.set_valign(gtk::Align::Center);
                sw.set_tooltip_text(Some("Unlock automatically at boot"));
                sw.set_active(d.auto_unlock() || foreign_crypttab);
                sw.set_sensitive(!foreign_crypttab);
                let label = gtk::Label::new(Some("Auto-unlock"));
                label.add_css_class("dim-label");
                row.add_suffix(&label);
                row.add_suffix(&sw);

                if !foreign_crypttab {
                    let ui2 = ui.clone();
                    let dev = (*d).clone();
                    sw.connect_active_notify(move |s| {
                        if s.is_active() {
                            prompt_passphrase(
                                ui2.clone(),
                                dev.clone(),
                                PassAction::EnableAutoUnlock,
                            );
                        } else {
                            set_auto_unlock_off(ui2.clone(), dev.clone());
                        }
                    });
                }
            }
            enc_group.add(&row);
        }
        ui.add_group(&enc_group);
    }

    // ---- Mounted by other tools (informational) ----
    let external: Vec<&DeviceInfo> = devices
        .iter()
        .filter(|d| {
            d.has_filesystem
                && !d.managed()
                && !d.mount_points.is_empty()
                && !d.device.starts_with("/dev/loop")
                && d.mount_points.iter().all(|m| !is_system_mount(m))
        })
        .collect();
    if !external.is_empty() {
        let ext_group = adw::PreferencesGroup::new();
        ext_group.set_title("Mounted by other tools");
        ext_group.set_description(Some(
            "These are mounted outside nobara-automount (for example by your file \
             manager). Nothing to do — shown for reference.",
        ));
        for d in external {
            let row = adw::ActionRow::new();
            row.set_use_markup(false);
            row.set_title(&pretty_title(d));
            row.set_subtitle(&subtitle(d));
            ext_group.add(&row);
        }
        ui.add_group(&ext_group);
    }
}

/// Enable (persist to fstab via udisks + mount at the managed path) or disable
/// (remove our fstab entry, then best-effort unmount) a drive, then refresh.
fn toggle_mount(ui: Rc<Ui>, dev: DeviceInfo, enable: bool) {
    ui.set_busy(true);
    let user = ui.user.clone();
    let (uid, gid) = (ui.uid, ui.gid);
    let uuid = dev.uuid.clone();
    let fstype = dev.fstype.clone();
    let desktop_dir = ui.desktop_dir.clone();
    let may_own = enable && !ui.ownership_tried.borrow().contains(&uuid);

    let (tx, rx) = async_channel::bounded(1);
    std::thread::spawn(move || {
        // The result of an automatic take-ownership attempt, if one was made.
        type Owned = Option<Result<(), Error>>;
        let res = (|| -> Result<(&'static str, Owned), Error> {
            let u = Udisks::system()?;
            if enable {
                if !config::valid_uuid(&uuid) || !config::valid_user(&user) {
                    return Err(Error::InvalidInput("drive identity failed validation".into()));
                }
                let profile =
                    config::build_profile(&fstype, uid, gid, None).map_err(Error::InvalidInput)?;
                let item = config::fstab_item(&uuid, &user, &profile);
                let dev = u.find_by_uuid(&uuid)?;
                u.add_fstab(&dev, &item)?;

                // Mount at the managed path. If the drive is already mounted
                // elsewhere (e.g. the file manager mounted it at its label path),
                // move it so it matches fstab — best effort: if it's busy, the
                // entry is already in fstab and it moves at the next boot.
                let dev = u.find_by_uuid(&uuid)?;
                let at_target = dev.mount_points.iter().any(|m| m == &item.dir);
                if dev.is_mounted() && !at_target {
                    if u.unmount(&dev).is_ok() {
                        let dev = u.find_by_uuid(&uuid)?;
                        let _ = u.mount(&dev);
                    } else {
                        return Ok((
                            "Auto-mount enabled; drive moves to the managed path after reboot",
                            None,
                        ));
                    }
                } else if !dev.is_mounted() {
                    u.mount(&dev)?;
                }
                // A new ext4/btrfs/xfs/f2fs drive's top folder belongs to root:
                // hand it to the user right away so they can write to it.
                let owned = if may_own {
                    u.find_by_uuid(&uuid).ok().and_then(|d| auto_take_ownership(&u, &d))
                } else {
                    None
                };
                Ok(("Auto-mount enabled", owned))
            } else {
                let dev = u.find_by_uuid(&uuid)?;
                // Remove the entry first so a busy drive can still be disabled.
                let removed_dirs = u.remove_managed_fstab(&dev)?;
                // The desktop shortcut points at the mount point, which is going
                // away — drop it too (best-effort; it's just a file in ~/Desktop).
                let _ = desktop::remove_shortcut(
                    &desktop_dir,
                    &config::mountpoint_for(&user, &uuid),
                );
                let sd = Systemd::system().ok();
                if let Some(sd) = &sd {
                    let _ = sd.reload();
                }
                // Try a clean unmount first. Forcibly stopping an active
                // automount lazily (MNT_DETACH) would yank a drive that's in use
                // (e.g. an open Steam library), so on a busy drive we leave the
                // units alone — the stale trap clears at reboot (the entry is
                // already gone from fstab).
                if dev.is_mounted() {
                    match u.unmount(&dev) {
                        Ok(()) => {}
                        Err(Error::DeviceBusy) => {
                            return Ok((
                                "Auto-mount disabled; drive stays mounted until reboot (in use)",
                                None,
                            ));
                        }
                        Err(_) => {}
                    }
                }
                // Now idle: clear the generated units for exactly the removed
                // paths (which may belong to a different user than the caller).
                if let Some(sd) = &sd {
                    for dir in &removed_dirs {
                        if let Some(a) = systemd::escape_path_unit(dir, "automount") {
                            let _ = sd.stop_unit(&a, "replace");
                        }
                        if let Some(m) = systemd::escape_path_unit(dir, "mount") {
                            let _ = sd.stop_unit(&m, "replace");
                        }
                    }
                    // Like mounting creates the folder, unmounting removes it: a
                    // leftover root-owned, empty mount point would make udisks
                    // mount the drive at "<uuid>1" next time. Only once the drive
                    // is really off it (stopping units only queues jobs, so give
                    // them a moment); remove_mount_dir re-validates the path and
                    // rmdir refuses anything non-empty.
                    let still_mounted = u
                        .find_by_uuid(&uuid)
                        .map(|d| d.is_mounted())
                        .unwrap_or(false);
                    if !still_mounted {
                        for dir in &removed_dirs {
                            if config::is_removable_mount_dir(dir)
                                && systemd::wait_not_mount_point(
                                    dir,
                                    std::time::Duration::from_secs(3),
                                )
                            {
                                let _ = sd.remove_mount_dir(dir);
                            }
                        }
                    }
                }
                Ok(("Auto-mount disabled", None))
            }
        })();
        let _ = tx.send_blocking(res);
    });

    glib::spawn_future_local(async move {
        match rx.recv().await {
            Ok(Ok((msg, owned))) => {
                ui.toast(msg);
                if owned.is_some() {
                    ui.ownership_tried.borrow_mut().insert(dev.uuid.clone());
                }
                report_ownership(&ui, owned);
            }
            // A cancelled auth prompt is not an error worth a toast.
            Ok(Err(Error::AuthDismissed)) => {}
            Ok(Err(e)) => ui.toast(&format!("Failed: {e}")),
            Err(_) => {}
        }
        // Rebuild from authoritative udisks state (also reverts the switch on
        // failure, since `managed` reflects what actually happened).
        refresh(ui);
    });
}

/// Prompt for a LUKS passphrase, then either unlock the container now or store
/// it for auto-unlock at boot.
fn prompt_passphrase(ui: Rc<Ui>, dev: DeviceInfo, action: PassAction) {
    let (heading, body, submit) = match action {
        PassAction::UnlockNow => (
            "Unlock encrypted drive",
            format!("Enter the passphrase for {}.", pretty_title(&dev)),
            "Unlock",
        ),
        PassAction::EnableAutoUnlock => (
            "Unlock automatically at boot",
            format!(
                "Enter the passphrase for {}. It will be stored in a root-only key \
                 file so the drive unlocks at boot. If this computer's own system \
                 disk is not encrypted, storing it here removes this drive's \
                 at-rest protection.",
                pretty_title(&dev)
            ),
            "Save",
        ),
    };

    let dialog = adw::MessageDialog::new(Some(&ui.window), Some(heading), Some(&body));
    dialog.add_responses(&[("cancel", "Cancel"), ("ok", submit)]);
    dialog.set_response_appearance("ok", adw::ResponseAppearance::Suggested);
    dialog.set_default_response(Some("ok"));
    dialog.set_close_response("cancel");

    let entry = gtk::PasswordEntry::new();
    entry.set_show_peek_icon(true);
    entry.set_hexpand(true);
    entry.set_activates_default(true); // Enter submits
    dialog.set_extra_child(Some(&entry));

    let ui2 = ui.clone();
    dialog.connect_response(None, move |_dlg, resp| {
        if resp != "ok" {
            // Cancelled: for the auto-unlock switch, re-sync so it flips back.
            if matches!(action, PassAction::EnableAutoUnlock) {
                refresh(ui2.clone());
            }
            return;
        }
        let passphrase = entry.text().to_string();
        if passphrase.is_empty() {
            ui2.toast("No passphrase entered");
            if matches!(action, PassAction::EnableAutoUnlock) {
                refresh(ui2.clone());
            }
            return;
        }
        ui2.set_busy(true);
        let uuid = dev.uuid.clone();
        let ui3 = ui2.clone();
        let (tx, rx) = async_channel::bounded(1);
        std::thread::spawn(move || {
            let res = (|| -> Result<&'static str, Error> {
                let u = Udisks::system()?;
                let dev = u.find_by_uuid(&uuid)?;
                match action {
                    PassAction::UnlockNow => {
                        u.unlock(&dev, &passphrase)?;
                        Ok("Unlocked")
                    }
                    PassAction::EnableAutoUnlock => {
                        // Verify the passphrase before storing it: for a locked
                        // container, unlock with it (which also validates it);
                        // a wrong one errors here instead of silently causing a
                        // boot prompt forever.
                        if dev.is_locked {
                            u.unlock(&dev, &passphrase)?;
                        }
                        u.add_crypttab(&dev, &passphrase)?;
                        Ok("Auto-unlock enabled")
                    }
                }
            })();
            let _ = tx.send_blocking(res);
        });
        glib::spawn_future_local(async move {
            match rx.recv().await {
                Ok(Ok(msg)) => ui3.toast(msg),
                Ok(Err(Error::AuthDismissed)) => {}
                Ok(Err(e)) => ui3.toast(&format!("Failed: {e}")),
                Err(_) => {}
            }
            refresh(ui3);
        });
    });

    dialog.present();
}

/// Add or remove the drive's desktop shortcut. This only writes into the user's
/// own ~/Desktop, so it needs no privilege and runs inline.
fn toggle_shortcut(ui: Rc<Ui>, name: String, mountpoint: String, want: bool) {
    let res = if want {
        desktop::create_shortcut(&ui.desktop_dir, &name, &mountpoint).map(|_| ())
    } else {
        desktop::remove_shortcut(&ui.desktop_dir, &mountpoint).map(|_| ())
    };
    match res {
        Ok(()) => ui.toast(if want {
            "Desktop shortcut added"
        } else {
            "Desktop shortcut removed"
        }),
        Err(e) => {
            ui.toast(&format!("Shortcut failed: {e}"));
            // Resync the switch from disk (reverts it if the write failed).
            refresh(ui);
        }
    }
}

/// Turn off auto-unlock: remove the managed crypttab entry (prompts for admin).
fn set_auto_unlock_off(ui: Rc<Ui>, dev: DeviceInfo) {
    ui.set_busy(true);
    let uuid = dev.uuid.clone();
    let (tx, rx) = async_channel::bounded(1);
    std::thread::spawn(move || {
        let res = (|| -> Result<(), Error> {
            let u = Udisks::system()?;
            let dev = u.find_by_uuid(&uuid)?;
            u.remove_managed_crypttab(&dev)?;
            Ok(())
        })();
        let _ = tx.send_blocking(res);
    });
    glib::spawn_future_local(async move {
        match rx.recv().await {
            Ok(Ok(())) => ui.toast("Auto-unlock disabled"),
            Ok(Err(Error::AuthDismissed)) => {}
            Ok(Err(e)) => ui.toast(&format!("Failed: {e}")),
            Err(_) => {}
        }
        refresh(ui);
    });
}
