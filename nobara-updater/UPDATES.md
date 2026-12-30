# How Nobara handles system updates

Nobara installs eligible application updates immediately. Updates that affect
core system components are prepared while you use the desktop and installed
when you restart.

In this guide, **critical** means that an update affects components needed by
the running system or requires additional safeguards during installation. It
does not describe the security severity of a fix. A small update can require
a restart, and an important application security fix can be eligible for
immediate installation.

| Update type | When installation happens | What you need to do |
| --- | --- | --- |
| Eligible application-only update | During the current session | Restart the updated application to use its new version |
| Core system update or major Nobara version upgrade | In offline update mode at the next restart | Save your work and restart when ready |
| A batch containing both types | The entire batch installs offline | Save your work and restart when ready |

## Non-critical updates: immediate installation

An update can install immediately when all the changes are suitable for the
current session. This includes ordinary application executables, application
data, and libraries private to an application, provided the complete update
does not change core components or shared system files.

Ordinary Python applications and modules, shell completions, and RPM development
tools are eligible too. Python interpreters, their runtime libraries, and the
RPM/DNF Python bindings remain core components. Package name prefixes alone
do not make tools such as `rpmlint` or `bash-completion` critical.

Documentation, headers, static libraries, debug data, and wallpaper subpackages
can install immediately when their complete file inventory contains only
non-runtime assets. An auxiliary package name does not bypass checks for
shared runtime libraries, system services, or boot files.

Application and session unit files under `/usr/lib/systemd/user` or
`/etc/systemd/user`, including their drop-ins, do not by themselves require
offline installation. For example, an update containing only `labwc` and
`labwc-session` can install immediately; log out and back in to use the new
compositor. System services, systemd manager configuration and generators,
and packages covered by the core-component policy still require offline
installation, even when they also include user units.

The updater still resolves dependencies, downloads and verifies the packages,
and tests the transaction before installation. It checks the installed
packages and dependencies afterward.

An application downgrade or an already-authorized application removal does not
by itself require a restart. The updater checks the contents of both outgoing
and incoming packages. Dependency checks and safeguards against unexpected
removals still apply.

These updates do not schedule an offline installation or require a system
restart through the updater. Close and reopen updated applications to use
their new versions.

The updater does not create a system rollback snapshot for immediate
application updates. If installation fails, it reports the error; it does
not automatically roll back the operating system. Review the failure report
before attempting repairs or another update.

## Critical updates: installation after restarting

The updater requires offline installation when the planned changes include
any of the following:

- A major Nobara version upgrade, such as 43 to 44.
- Kernels, firmware, drivers, bootloader components, or boot images.
- Core system components such as the package manager, updater, Python runtime,
  authentication, storage tools, networking, or system services.
- Graphics, desktop/session, login-manager, or audio components covered by
  the updater's core-component policy.
- Libraries shared across applications, or files used for system services
  and configuration.
- Removals or downgrades affecting critical components, or deferred system
  configuration fixes.
- Packages whose file changes cannot be identified reliably. The updater
  treats those conservatively and requests offline installation.

Administrator settings can also require offline installation.

The decision covers the **whole resolved transaction**, including
dependencies. An application update that brings a shared library update may
therefore require a restart. A batch containing applications and a kernel
update also installs entirely offline. The updater keeps these dependent
changes together rather than installing them in separate groups.

The update log explains why a restart is required, grouping affected
packages under categories such as core components, shared libraries, or
system configuration.

## What happens before you restart

Before preparing a fresh system update, Nobara first upgrades the installed
`nobara-updater` and `drm-awaiter` packages and their required dependencies.
This small preliminary update happens immediately, so preparation and later
boot-image generation use their latest available fixes. Repository priorities,
exclusions, and normal transaction safety checks still apply. Already prepared
updates are left intact. This preliminary step has no rollback snapshot; if it fails,
follow [RECOVERY.md](RECOVERY.md) before retrying.

The updater refreshes repositories and prepares one dependency-resolved
transaction. It uses DNF's `distro-sync` behavior, which can upgrade or
downgrade packages according to repository priorities and available versions.
Locally installed/custom RPMs are eligible for repository replacements too;
see [package handling in the recovery guide](RECOVERY.md#how-packages-are-handled).

If a repository reports **Usable URL not found** while downloading metadata,
the updater clears that repository's cached metadata and mirror information
and retries with a fresh DNF5 instance. DNF App Center uses the same recovery
when checking for updates. Downloaded packages and repository settings are
preserved. If the retry still fails, the error is reported; an unavailable
repository is not silently disabled.

The Plasma Login migration removes SDDM's `kde-settings-sddm` settings package
alongside SDDM, so its dependency cannot block the replacement login manager.

The migration from SDDM to Plasma Login runs once. It is skipped when
`plasma-login-manager` is already installed, and after a successful migration
the updater records it in `/var/lib/nobara-updater/plasma-login-migration.json`.
To keep using SDDM afterwards, install it again and enable it:

```
sudo dnf install sddm kde-settings-sddm
sudo systemctl enable --force sddm.service
```

Later updates leave SDDM, its settings and the enabled display manager alone.
To keep SDDM without migrating at all, create the marker before updating:

```
echo '{}' | sudo tee /var/lib/nobara-updater/plasma-login-migration.json
```

rsyslog is removed once, with its `rsyslog-*` modules. Nobara no longer installs
it: the systemd journal keeps every message (`journalctl`), and rsyslog's
plain-text copies in `/var/log` grew without a size limit. After the update the
updater deletes the logs rsyslog wrote with Fedora's settings (`messages`,
`secure`, `maillog`, `cron` and `spooler` in `/var/log`, and their rotated
copies) and its state in `/var/lib/rsyslog`. Other logs, symbolic links and
`boot.log` are left alone. Changed rsyslog settings are kept by RPM as
`.rpmsave` files. If another installed package requires rsyslog, it stays and
nothing is deleted.

After a successful removal the updater records it in
`/var/lib/nobara-updater/rsyslog-removal.json`, and later updates leave a
reinstalled rsyslog alone:

```
sudo dnf install rsyslog
sudo systemctl enable --now rsyslog
```

To keep rsyslog without removing it at all, create the marker before updating:

```
echo '{}' | sudo tee /var/lib/nobara-updater/rsyslog-removal.json
```

Some installations have a newer `libdnf5-plugin-systemd-inhibit` package than
the DNF build available from the rolling repositories. If that optional plugin
has no available replacement and requires a library version the repositories
no longer offer, the updater can retire it while synchronizing the DNF packages
in the same offline transaction. A matching repository build is used when
available. This also applies to a locally installed plugin. Dependent applications
cannot be removed automatically. Nobara Updater's services provide their own
shutdown inhibition; this compatibility fixup does not remove other DNF
plugins.

For older installations still using the retired PikaOS media URL ending in
`/nobara/media`, preparation uses the current `/nobara/media/$basearch/`
endpoint. The old URL continues to serve an outdated package set. This migration
preserves repository priorities, signature checks, exclusions, and custom
mirrors. Configuration changes are saved after installation, rather than while
checking or downloading updates. A disabled media repository is enabled, because
it provides Nobara's default codec packages (see [Media codecs](#media-codecs)).

Before preparing a transaction, it checks that the current RPM database is
readable and valid. If an installed package has missing dependencies, the updater
tries to restore them within the same offline transaction. DNF selects providers
using the enabled repositories and their priorities, including the correct
32-bit libraries for 32-bit applications. Locally installed packages remain
protected; repairing their dependencies does not authorize replacing them.
Dependencies already satisfied by packages being kept or installed are not
requested again. For example, repairing an application's missing dependency
does not force a switch away from providers already installed. The log identifies requirements still needing repair.

Before staging, it checks the complete proposed package set, including unchanged
and excluded packages, for missing dependencies, conflicts, and duplicate
versions. An unresolved problem stops preparation before installation or reboot.
It does not remove applications to force a repair. An installed package being
marked obsolete by another package does not by itself indicate a broken
dependency or trigger rollback.

DNF can remove a redundant `noarch` copy when the same package will remain
installed for the native architecture, or vice versa. The updater recognizes
that replacement without treating it as an unrelated package deletion. A
64-bit library is never treated as a replacement for its 32-bit counterpart
under this rule.

Obsolete-package cleanup applies to all package names. DNF handles incoming
replacements; the updater also finds obsolete leftovers whose replacement is
already installed. It uses RPM's version and epoch rules and checks the final
planned package set, including replacements that change version or architecture.
Cleanup occurs within the same prepared, tested transaction as the update.

The log names each obsolete package being removed and the replacement that
will remain installed. Essential packages and install-only packages such as
retained kernels remain protected. Being absent from a repository is not enough
to remove a package.

If a replacement is also being removed or no longer declares the old package
obsolete in its new version, that relationship cannot authorize cleanup.
Ambiguous replacement cycles stop preparation with the affected package names.
Unexpected removals of dependent applications also stop preparation. Resolve
those conflicts using [RECOVERY.md](RECOVERY.md); the updater does not erase
applications just to force obsolete-package cleanup through.

Updates never change the kernel family. Mainline and LTS kernels share package
names, so if the other family's repository is enabled, its kernels would look
like ordinary upgrades. The updater ignores that repository for the update and
logs a warning. It uses the family recorded by Nobara Kernel Manager in
`/etc/nobara/kernel-family`, or else the family of the installed Nobara
kernels. If both families are installed and no choice is recorded, it changes
nothing. To change families, or to remove the other family's kernels, use
Nobara Kernel Manager.

On systems using Plymouth, the updater also repairs missing BGRT theme files
and its `two-step` plugin. It installs missing packages or restores deleted
files from installed packages using an upgrade or reinstall. These RPMs are
prepared and verified before theme selection and initramfs rebuilding; a bad
repository payload stops preparation. Restoring the BGRT fallback preserves
the selected theme, whichever it is.

Standard installs that still show Fedora's default boot splash (`bgrt`, chosen
in `/etc/plymouth/plymouthd.conf` or by default from
`/usr/share/plymouth/plymouthd.defaults`) move once to the Nobara splash
(`nobara`, from `nobara-logos` 44.0.0-2 or newer). It is planned when the theme
is installed, or when this update brings that `nobara-logos`; it makes the
update an offline one and shares the single initramfs rebuild with any BGRT
repair. Any other selected theme, including one chosen later, is left alone.
As Plymouth does, the updater ignores a selected theme that is not installed:
a `Theme=steamos` line left in `plymouthd.conf` by a removed
`gamescope-htpc-common` counts as the default.

HTPC and handheld installs are those with both `gamescope-htpc-common` and
`gamescope-session-common`. They are kept on the SteamOS splash and never get
the Nobara one. `gamescope-session-common` alone does not make one: every
standard install has it for the Steam session on the login screen, and is
treated as described above. (Up to 2.0.1-98 such an install was put back on
BGRT at every update, whatever was selected.)

After the installation, the theme is selected only if
`/usr/share/plymouth/themes/nobara/nobara.plymouth` and Plymouth's script
plugin are in place and BGRT is still selected. If they are missing, or
`plymouth-set-default-theme nobara` fails, the previous splash stays and a later
update tries again; this never fails the update. If building the boot images
then fails, the previous theme configuration is restored. Only after every
check passed does the updater record
`/var/lib/nobara-updater/plymouth-nobara-theme.json`: from then on it never
switches that system again, so a return to BGRT on purpose
(`sudo plymouth-set-default-theme -R bgrt`) is kept. Delete that file to let the
next update move it to the Nobara splash once more.

Before declaring an update ready, it downloads the required RPMs, checks
their signatures, tests the planned installation, and checks required space
and other prerequisites. Conflicts or missing packages stop preparation
before installed packages change.

When an update certainly installs on restart (a new kernel, a release
upgrade, system fixups, or `live_updates: false`), the checks that do not need
the packages themselves run before the download: /boot space, swapfiles that
would block the rollback snapshot, and whether a required rollback is
possible. They run again, exactly, after the download. If preparation fails
after downloading, the RPMs are kept for the next attempt, for up to 14 days.
That attempt checks each one against the repository's checksum, downloads
again only what is missing or does not match, and checks signatures as usual.

If the updater says **“System update will install on the next restart,”**
preparation has finished and installation is scheduled. The system packages
have not yet been installed. You can save your work and restart when ready.

If you install or remove RPM packages after preparation, the saved plan may
no longer match your system. The updater refuses to apply an outdated plan;
run it again to prepare a fresh one.

## Storage, logs, and the offline trigger

Downloaded RPMs and the saved transaction live under
`/var/lib/nobara-updater/jobs/<id>`, not on `/boot`. The updater uses systemd's
standard offline-update trigger: `/system-update` is a symlink to
`/var/lib/nobara-updater`. A Nobara service then installs the saved transaction
using DNF5 replay and manages snapshots, validation, and recovery. It does not
use DNF5's own `install --offline` job storage.

`/boot` holds kernel/initramfs images, recovery boot images, and bounded recovery
diagnostics. Boot recovery archives are stored with the job on the root/state
filesystem. Required free space depends on the transaction and recovery layout:
normal boot images determine the estimate, not the often much larger generic
`0-rescue` initramfs. Kernel or driver changes need room for new/temporary images;
a transaction that leaves them unchanged does not reserve space for rebuilding
them. Recovery space is included only when recovery is available. A 1 GiB
`/boot` is not automatically unsupported, but it still needs enough actual free
space. If it is full, review unused kernels with Nobara's kernel management tools;
do not delete the running kernel or updater recovery files by hand.

An installation without a separate `/boot` can still use offline updates unless
its administrator requires automatic recovery. Automatic rollback remains
unavailable for that layout. After a failure and manual repair, follow
[RECOVERY.md](RECOVERY.md) and use `sudo nobara-sync retry-update`.
Do not manually create `/system-update` or delete updater state to force a retry.

Logs are saved automatically in `/var/lib/nobara-updater/client.log` and
`/var/lib/nobara-updater/update.log`; service output is also in the system journal.
Use `nobara-sync recovery-report` for a readable failure report, or
`nobara-sync recovery-report --save update-logs.tar.gz` to export it without
internet access. Downloads, dependency checks, RPM verification, and rebuilding
drivers/initramfs can consume CPU; a busy CPU alone does not establish a stuck
update. Include these logs when reporting a stall or unusually long update.

## What happens during an offline update

**Offline** means installation happens before the normal desktop session
starts. You do not need to disconnect the network. The installation uses
the packages already downloaded and does not need repository access.

The usual sequence is:

**Desktop → restart → offline installation → automatic restart → normal startup**

1. You restart. The system automatically enters offline update mode. With
   **Restart** in DNF App Center or `sudo nobara-sync reboot`, this is a
   soft reboot: only userspace restarts, without firmware, boot loader or
   kernel startup, and an encrypted root stays unlocked.
2. The updater rechecks the saved packages and installed-package state. On
   a supported layout, it prepares rollback data and a recovery boot entry
   before changing system packages.
3. It installs the prepared transaction and performs required system fixes.
4. It builds and checks required kernel modules and boot files, then verifies
   the installed packages, dependencies, and Nobara version.
5. It automatically restarts into the updated system. When the running
   kernel and its modules are unchanged, this is a soft reboot back to the
   desktop. A full restart follows a new kernel, changed kernel modules
   (NVIDIA, kmod, DKMS or akmods drivers), CPU microcode, a release upgrade
   or system fixups. When a kernel was updated, it selects the newly updated
   kernel for this boot and checks that the expected kernel is actually
   running.
6. Startup checks run before the update is marked complete. When a recovery
   target exists, the updated system gets a trial boot with recovery still
   available until confirmation. On UEFI, that trial is read only from
   `/boot/grub2/grub.cfg`. If `\EFI\fedora\grub.cfg` is a full menu left by
   `grub2-mkconfig -o` on that path, the updater puts Fedora's chainload
   stub back while preparing the update and keeps the previous file as
   `grub.cfg.nobara-updater.bak`. See `RECOVERY.md`.

On a laptop, connect the charger first. Offline mode does not start
installing on battery below 20%: it returns to the desktop with the update
still prepared and a notification, and nothing is changed. Update again
once charging.

To leave the computer unattended, turn on **Shut down after updating** next
to **Reboot** in DNF App Center before restarting, or run
`sudo nobara-sync after-update shutdown`. The computer then shuts down instead
of restarting in step 5, whether the update succeeded or failed. The next time
you turn it on, it starts the updated system, or the previous one if the
update failed. The choice applies to this update only; it is off by default.

**The second restart is expected.** It starts the completed installation,
including a new kernel when one was installed. You normally do not need to
choose a boot entry manually. Keep the computer powered on while installation
and boot-file preparation are in progress.

With the BGRT or Spinner Plymouth theme, the offline updater shows a dedicated
update screen with a persistent warning not to turn off the computer. The
progress bar advances as package operations finish and stays below 100% until
the installation and boot-file checks have passed. Progress measures update
stages, not time remaining: driver compilation and initramfs generation can
take several minutes without moving the bar. Keep the computer powered on;
press **Esc** to view the detailed console output if needed. Custom Plymouth
themes determine how they display update mode and messages.

## When the system enters recovery

**The updater's automatic snapshot recovery mode applies only to systems
using Btrfs, ext4 with LVM, or XFS with LVM.** It does not apply to plain
ext4 or XFS partitions without LVM, or to other filesystem layouts.

| Root filesystem layout | Automatic snapshot recovery |
| --- | --- |
| Btrfs | Supported with a suitable root subvolume layout |
| ext4 with LVM | Supported with a suitable root logical volume and recovery storage |
| XFS with LVM | Supported with a suitable root logical volume and recovery storage |
| ext4 or XFS without LVM | Not supported |
| Other filesystem layouts | Not supported |

The filesystem type alone does not guarantee recovery is available. These
layouts must also meet the updater's boot and storage requirements, including
a separate `/boot`, a supported bootloader configuration, and sufficient
recovery space. Automatic rollback requires a recovery target that was
successfully created before installation.

Boot entries may use GRUB's `$kernelopts` and TuneD's `$tuned_params` and
`$tuned_initrd` variables. Recovery entries store their resolved values, and
TuneD's extra initrd is saved with the other boot images. Entries that use
other GRUB variables are reported as unsupported.

When a recovered Btrfs root returns to its original subvolume name, normal
boot entries retain dynamic TuneD parameters. On ext4/XFS with LVM, the first
boot after restoring the snapshot uses the saved parameters. Once that boot
is confirmed, its normal entry follows TuneD profile changes again. The
copied kernel and initrd images remain available while that entry is selected.
Manually edited boot options are preserved; older LVM recovery archives without
saved TuneD options keep their existing parameters.

The updater reports whether automatic recovery is available. Installations
configured to require it stop before installation if it is unavailable.
Other configurations can permit offline updates without automatic rollback.

| Where a failure occurs | What happens |
| --- | --- |
| Download, dependency resolution, signature checks, or preparation tests | Preparation stops before system packages change. No rollback occurs. |
| Rechecking a staged update before installation starts | The updater refuses the stale or invalid plan. Prepare the update again. |
| Offline package installation or post-install validation, with a recovery target | The system selects the previous system and restarts into recovery. |
| Startup validation of the updated system, with a recovery target | The system selects the previous system and restarts into recovery. |
| An updated trial boot never reaches confirmation | Recovery remains selected for the next restart. A frozen machine may need a manual restart. |
| Installation fails without a recovery target | Automatic rollback cannot take place. The system may need manual repair; if it can boot, review its failure report. |

Examples of failures that can trigger recovery include RPM installation or
scriptlet errors, failed driver/module builds, invalid or missing boot files,
broken installed dependencies, an unexpected Nobara release, or booting the
wrong kernel after an update selected a particular one.

Startup confirmation also checks that the running kernel has its module
directory and that the configured login-manager service is active. These
checks do not test every application, game, driver feature, or graphical
session. An application crashing later does not automatically trigger a
system rollback.

After recovery, the restored system becomes your active system. The normal
boot entry uses it, so repairs made there persist across normal restarts.
**If an update fails, follow [RECOVERY.md](RECOVERY.md)** to review logs, resolve the problem,
and prepare a new update. Failed installations are not automatically retried
in a loop.

## When snapshots are created and removed

Checking for updates or downloading an update does not create a rollback
snapshot. Neither does an eligible immediate application update.

For an offline update on a supported layout, recovery data is created
**during the restart into offline update mode, after the saved plan is
rechecked and before system packages are changed**:

- **Btrfs:** The updater creates a read-only snapshot of the current system
  and a writable recovery copy, outside the active root subvolume.
- **ext4 or XFS with LVM:** The updater creates a snapshot of the root
  logical volume using the available recovery storage.

The updater also prepares a temporary **previous system** boot entry with
saved boot files. Recovery data remains available throughout installation,
post-install validation, and the updated system's trial boot.

On LVM it prepares two entries. **Nobara — restore previous system** merges
the snapshot back into the root volume during startup: choose this one if you
ever pick a rollback entry by hand. **Nobara — previous kernel** only starts
the saved kernel on the current root volume; after a rollback it becomes the
restored system's normal entry.

### After a successful updated boot

Once startup checks confirm the updated system, the updater marks the update
complete and retires the temporary rollback data:

- **Btrfs:** It removes the unused snapshot and recovery copy, including the
  newest rollback set and older unused updater-owned sets.
- **ext4 or XFS with LVM:** It removes the rollback snapshot and restores
  the reserved storage for the next update.
- **All supported layouts:** It removes retired snapshot recovery entries
  from the boot menu. Normal boot entries remain selected, and boot files
  still referenced by them are preserved.

### After a successful recovery boot

If the update failed and the previous system was restored, that restored
system becomes the active system:

- **Btrfs:** The writable recovery subvolume becomes your active root. After
  confirmation, the updater restores its original root name (usually `@`) and
  points the normal kernel entry to it. Changes made in recovery are preserved.
  This also restores the root layout expected by Timeshift, where applicable;
  Timeshift does not need to be installed. The updater preserves this active root
  and removes its redundant read-only backup, other unused rollback copies,
  and the temporary recovery menu entries after recovery is confirmed.
- **ext4 or XFS with LVM:** Recovery merges the snapshot back into the root
  logical volume before starting the restored system. After confirmation,
  it retires the snapshot recovery entry and restores the recovery reserve.

Your active system is never deleted merely because it originated as a
recovery copy. Repairs made there remain part of the system used by normal
boot entries. Running the updater again prepares a fresh transaction; its
next offline installation creates new recovery data from that current,
repaired system.

### Cleanup and retention

Downloaded packages and caches are removed after completion or before a later
update. RPMs kept from a failed preparation are removed when the next
preparation uses them, after 14 days, or by `sudo nobara-sync clean-update-cache`.
The `boot.tar` and `efi.tar` files in `/var/lib/nobara-updater/jobs/` are
temporary boot backups; they should not accumulate after their recovery data
has been retired. Older Btrfs cleanup left these files behind. The updater now
also checks for those obsolete archives after confirmation and on later runs.

After installing a version containing this cleanup fix, you can request cleanup
without starting another update:

```bash
sudo nobara-sync clean-update-cache
```

The command takes the updater lock and requires a completed update, confirmed
recovery, or a completed check with no updates. It refuses pending or failed
updates, offline triggers, and unfinished root-layout recovery. Boot archives
are only removed with the separate `/boot` mounted and a normal boot selected;
archives with remaining recovery/boot references are kept. It does not cancel
updates, confirm a failed installation, remove snapshots, or change packages.

Small job directories containing transaction metadata and diagnostics are
retained. Do not recursively delete the jobs directory: it may contain a
prepared update or data still needed for recovery. Failure reports remain
available through `nobara-sync recovery-report`; see [RECOVERY.md](RECOVERY.md)
when an update has failed.

A cleanup problem is logged and retried at a later boot; it does not turn a
successfully confirmed update into a failed update. Mounted subvolumes and
boot files still in use are protected. Cleanup applies only to the updater's
own recovery data, not snapshots created by other tools.

The temporary **previous system** entries are separate from ordinary kernel
entries and the generic rescue-kernel entry. Those entries are not rollback
snapshots and are not removed by snapshot cleanup.

Ordinary kernel packages have a separate cleanup step. Nobara keeps the two
newest standard kernels and one Easy Anti-Cheat (EAC) kernel: the EAC build of
the booted kernel's version, or the newest EAC kernel when there is no matching
build. /boot then holds three kernels plus the rescue image. Removing a kernel
also removes its matching development and module packages, including
generated kmod packages. The running kernel and its matching packages are always
retained, so booting an older kernel can temporarily put the total above this.
Setting DNF's `installonly_limit` in `/etc/dnf/dnf.conf` replaces the two
standard kernels with that number, still with one EAC kernel; `0` keeps every
kernel. Without a setting, DNF's built-in default of 3 is not used.

Cleanup runs before every update is prepared, against the booted kernel, so
systems with more kernels than this are trimmed before anything is planned.
That includes systems where an earlier preparation failed, for example for lack
of /boot space. Kernels are never removed inside an update transaction. After
the update's restart, once the new kernel has booted and the boot is confirmed
(including its DKMS, akmods and kmod modules), cleanup runs again against the
new kernel. The previously booted kernel becomes the second standard kernel, the
oldest standard kernel is removed, and the new EAC kernel replaces the previous
one. Cleanup waits until recovery data has been retired. It runs once per
update, not on every boot: a kernel installed by hand stays until the next
update is prepared.

An update that installs new kernels needs room on /boot for them and for the
recovery copy of the booted kernel, beside every kernel that is kept. A 1 GiB
/boot often cannot hold all of that at once. When the space check fails, the
updater retires the kernels this update replaces early, before the update, and
prepares it again. These are the same kernels the cleanup after the confirmed
boot would remove. Older standard kernels go first, then an EAC kernel whose
newer build is in the update. Only as many are removed as the shortfall needs.
The booted kernel is always kept, and the recovery entry boots it if the
update fails. If removing all of them would still not free enough, nothing is
removed and the space error is reported. With `installonly_limit=0`, no kernel
is removed.

When a failed update is rolled back, the kernels it installed are no longer
installed in the restored system, but their images stay on the shared /boot
for diagnosis. Their boot entries are disabled at once. When recovery cleanup
retires the failed system, it also removes those kernels' boot files with
`kernel-install remove`, unless the restored system still has a boot entry,
module tree or package for that kernel.

The rescue image is generated once, when Nobara is installed, so over time it
boots a kernel whose modules are no longer installed. Once an update's new
kernel has booted and been confirmed, and the old kernels have been cleaned
up, the updater rebuilds the rescue image from the previous standard kernel,
the newest one known to boot. This runs once per update. The new image is
built outside /boot first. If that build fails, or /boot cannot hold the new
image, the current rescue image is kept. A system without a rescue entry is
not given one.

EAC kernels load only Nobara-signed driver modules (`kmod-*-signed-<kernel>`),
each built for one exact driver version. When a driver update (for example
NVIDIA 595 to 620) has no build for an older EAC kernel, that kernel's installed
module would block the update. If the same update installs a newer EAC kernel
with a matching module, the old module is removed in the update transaction;
the old EAC kernel itself is removed later by the cleanup above. Without a newer
EAC kernel, the conflict is reported and nothing is installed. If cleanup is unsafe or
cannot finish, it is logged and retried later without marking the successful
update as failed.

After successful boot confirmation, the updater also removes obsolete fallback
kernels that it could not rebuild because their matching development packages
were unavailable. Old orphaned kernel module packages are cleaned up with their
version-specific generated kmod RPMs, including ones recorded as locally
installed. This targeted cleanup applies even below the retention limit or when
the limit is zero. It always protects the running kernel and waits until updater
recovery protection has been retired. Unrelated local packages and generic
driver packages are preserved. Standalone development packages alone are not
treated as obsolete.

Rollback protection covers installation and initial startup validation.
Once confirmation retires the snapshot, it is no longer available to undo
a problem discovered later. A future offline update creates fresh recovery
data when the system layout supports it.

## Media codecs

Nobara's default packages include full media codec support. FFmpeg, Mesa,
GStreamer's bad plugins, libheif and VLC are built with all codecs, and those
builds replace Fedora's `-free` packages and Nobara's former `-freeworld`
variants through RPM Obsoletes during a normal update. There is no separate
codec installer and no opt-in.

These builds come from the Nobara media repository
(`nobara-pikaos-additional`). If it is disabled, preparation enables it for the
update and saves `enabled=1` after installation, as with the media endpoint
migration above. Mesa Vulkan driver selection remains available through
**Nobara Driver Manager**.

## Scope of this guide

This describes RPM system updates run through DNF App Center's system updater
or `nobara-sync cli`. Flatpak updates use their own update mechanism. Updates
performed inside the installer also use a separate installation workflow.

For failure reports, offline log bundles, and support instructions, see
[Recovering from a failed Nobara update](RECOVERY.md). Technical and
administrator details are in [Nobara system updates](OFFLINE_UPDATES.md).

## Selecting updates in DNF App Center

Use **Select All** to check the available packages, deselect any you want to
leave for later, then choose **Update Selected**. Selecting packages does not
start an update. Updating a single package from the Updates page uses the same
Nobara updater as updating a selection.

On Nobara, App Center sends the selection to `nobara-sync`; it does not install
packages one at a time. Nobara's repository priorities, fixups,
transaction checks, and live/offline decisions still apply to one resolved
transaction. Required dependencies and fixups can add
packages you did not select. Updater and `drm-awaiter` prerequisite upgrades still
run first. A Nobara release upgrade requires a full system synchronization and
includes all required release packages, even with a smaller selection.

One overall progress bar is mirrored at the bottom of the window and on the
Queue page, for example **0/25 processed items**, **12/25 processed items**, then
**25/25 processed items**. Both copies show the same count and progress. The total
includes required dependencies and fixups added to the resolved transaction.
Package details appear in the transaction log.

The status beside the bar identifies the current phase. Download progress comes
from DNF5 download callbacks; live installation progress comes from native DNF5
transaction output. The same bar resets for installation after downloading.
**Validating downloads** means validation is still underway. **Prepared for
restart** means the packages have been staged, not installed. Offline installation
runs after restarting, with progress on the boot splash. **Finished** is shown
after successful completion; if validation fails, the queue shows the failure.
The system update result remains visible until the next system update.

Selecting every available update performs the same full distro-sync as
`nobara-sync cli`. For a selection in a terminal, use, for example:

```sh
sudo nobara-sync cli --package=editor --package=library.i686
```

`--all` still means also update Flatpaks. `--progress` enables the structured
frontend progress stream; it is unnecessary for ordinary terminal use. If a
prepared update has a different selection, finish it or cancel it with
`sudo nobara-sync cancel-update` before preparing a new selection. See
[RECOVERY.md](RECOVERY.md) for failures and repair instructions.
