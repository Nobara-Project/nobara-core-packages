# Nobara system updates

User guides: [How updates are handled](UPDATES.md) and
[Recovering from a failed update](RECOVERY.md).

The system updater is now a CLI/backend; its embedded GTK updater window and
launcher have been removed. The update frontend is dnf-app-center, and the
existing `nobara-sync cli [--all]` invocation is preserved. The Codec Wizard
and `nobara-sync install-codecs` have been removed: media codecs are part of
Nobara's default packages (see "Media codecs" in UPDATES.md).

## What happens

Before a fresh preparation, the worker upgrades installed `nobara-updater`,
`drm-awaiter` and `nobara-repos` packages, plus required dependencies, in a
separate live DNF5 upgrade transaction. This ensures the current updater and
initramfs helper are in place before main fixups, kernel cleanup, boot-space
checks, or offline installation. In particular, the fixed `drm-awaiter` avoids
the old helper's incorrect EFI initramfs destination on split-boot
installations. This cannot create free space on a genuinely full filesystem.
`nobara-repos` restores the kernel family and NVIDIA driver branch the user
chose, so the main plan resolves against the right repositories. If the wrong
NVIDIA branch is enabled, the main transaction fails on driver conflicts, so a
repository fix could never arrive with it.

The early transaction uses fresh private metadata, repository priorities and
excludes, signature verification, and native RPM replay
testing. It does not install an absent helper, downgrade packages, perform
release migrations, or erase packages to force dependency resolution. No
rollback snapshot is created for this preliminary live transaction. A partial
failure is reported and requires repair through the normal `retry-update`
workflow; a download/solver failure before RPM changes can be retried normally.
An existing pending update is left intact. After success, the worker starts a
fresh interpreter from the installed updater, then performs the main sequence
below. The same early step applies to Calamares target updates. Read-only update checks and offline replay never run it.

DNF5 can label a same-version architecture replacement as `Reinstall`, although
replay requires that exact architecture to be installed already. When the
solver explicitly replaces another architecture of the same package/version,
the updater records an exact `Install` operation for the selected replacement
RPM, preserving the outgoing replacement and transaction safeguards. This
applies to all packages and repository origins. Ordinary reinstalls keep their
original operation, and final validation still requires each exact inbound
NEVRA, including architecture, to be installed.

1. A systemd service checks the existing RPM database, refreshes the enabled repositories, detects the
   target release, and resolves one distro-sync transaction, including known
   package migrations and updates to installed group/environment members.
   Missing dependencies of unchanged packages are added as native DNF provider
   requests in the same transaction. Such repairs require offline installation.
   Requirements already satisfied by retained or incoming RPMs are not requested
   again, avoiding unnecessary provider switches.
2. It checks the complete proposed RPM set, including unchanged/excluded packages,
   using RPM's dependency checks without installing packages or running scripts.
   It refuses unresolved dependencies, conflicts, duplicate versions, unexpected removals, missing required
   repositories, untrusted packages, or insufficient space. Every RPM is
   downloaded, signature-checked, and RPM-tested before the update is ready.
3. It saves the exact replay transaction, comps definitions, RPMs, checksums,
   RPM database fingerprint, and a copy of the worker under
   `/var/lib/nobara-updater/jobs/<id>`.
4. `cli` installs eligible application-only transactions immediately through a
   system service. Core and major-release transactions are scheduled for the
   next ordinary restart. `--all` additionally updates system Flatpaks and the
   invoking user's Flatpaks while the normal session is running.
5. For offline updates, at reboot the worker rechecks the saved payload and installed-package
   fingerprint, creates recovery data where supported, then invokes native
   DNF5 replay with every remote repository disabled. Installation is never
   retried automatically.
6. A fresh Python interpreter runs the saved post-install worker. It performs
   deferred configuration migrations (including the one-time move of standard
   installs from the BGRT boot splash to the Nobara theme, see
   [UPDATES.md](UPDATES.md); it is skipped, never failed, if the theme is not
   installed), builds/checks kernel modules and boot
   images, checks installed inbound RPMs and dependencies, verifies the release,
   and selects the updated kernel for a trial boot. A startup service checks the
   release, dependencies, running kernel module directory, and exact selected
   kernel version and enabled login-manager service before recording completion.

No repository publication changes or custom upstream metadata are required.
Each preparation attempt uses its own DNF5 metadata cache under the job directory
and expires enabled repositories before loading them. The shared command-line
DNF cache and DNF4's cache are not used to prepare the update.

Repository loading also has bounded recovery for `Failed to download metadata
... for repository "<id>": Usable URL not found`, including the Terra metalink
failure. It uses DNF5's native cache API to remove only that enabled repository's
metadata, cached metalink/mirror list, and solver cache, then loads repositories
through a fresh Base. Downloaded RPMs, other repositories' caches, repository
URLs, priorities, exclusions, and signature requirements are preserved.
Each failing repository gets one such retry per load, with at most three
repository cleanups. A repeated failure propagates normally; repositories are
not disabled to force the update through.

The same loader serves early helper upgrades, main preparation, CLI update and
repository checks, and DNF App Center's queries and privileged package helper.
An unprivileged retry bypasses copying the system cache into the user's cache,
so the failed cache cannot immediately be copied back. No DNF4 command or
unconditional `clean all` is used. This recovers cache-related failures; it
cannot repair an unavailable server or a metalink that still has no usable URL.
App Center uses this shared recovery when the updated Nobara Updater is installed.

The standard release provide is used where present; Nobara's
`nobara-release-common` RPM Version is the fallback because current Nobara
release packages do not advertise `system-release(releasever)`. A different
release causes the complete goal to be rebuilt with that releasever. Release
packages are updated in the same transaction as the rest of the OS.

Repository priorities and package excludes remain in effect. The updater does
not downgrade its own package or `drm-awaiter`, preserving its boot/recovery
protocol and the early helper fixes. Locally installed RPMs, including these
helpers, remain eligible for repository upgrades. The updater does
not automatically upgrade group/environment definitions: Nobara copies Fedora
comps unchanged, and newly added Fedora defaults can conflict with Nobara's
desktop replacements (for example, plasma-setup requiring Fedora's appearance
package). Installed group packages are updated through distro-sync. Required
new Nobara packages are added through explicit migrations, without rewriting
repository metadata or changing installed group membership.

### Obsolete-package cleanup

After the initial dependency solve, the planner computes which installed RPMs
remain and which RPM versions will be installed. It uses libdnf5's native
Obsoletes matching against that final set to find leftovers, regardless of
package name. This also handles replacements already installed before the
update, which distro-sync can otherwise leave uncleaned.

Cleanup requests select exact installed RPMs, preserving architecture and epoch,
and are resolved in the same goal with unused-dependency autoremove disabled.
The planner verifies that a matching replacement survives every subsequent
solve. It never uses obsolete metadata from a replacement that is being removed
or whose new version no longer carries that Obsoletes declaration. Replacement
chains are reevaluated after each solve; ambiguous cycles stop preparation with
package names. Existing essential-package, install-only, exclusion,
and unexpected-removal safeguards remain in effect. Merely disappearing from
the repositories does not make a package a cleanup target.

### Local RPMs and third-party repositories

DNF5's recorded installation repository determines package origin, not whether
the user typed a command or the RPM's installation reason is `User`. A normal
`dnf install package-name` from a configured repository remains eligible for
updates. See [DNF5's package-origin API](https://dnf5.readthedocs.io/en/stable/api/python/libdnf5_rpm.html#libdnf5.rpm.Package.get_from_repo_id).

The updater does not hold packages based on their installation origin.
RPMs recorded as `@commandline`/`commandline`, or with missing, `<unknown>`, or
`@System` origins (including direct `rpm` installs), follow normal repository
selection. Distro-sync may upgrade, downgrade, or replace them through RPM
Obsoletes. Fixups can reinstall them or remove them through the same validated
migration/obsolete-cleanup rules used for repository-installed packages.
The preliminary `nobara-updater`/`drm-awaiter` upgrade also includes locally
installed builds and their dependencies. Its existing upgrade-only policy and
the helpers' anti-downgrade safeguard still apply regardless of package origin.

This removes origin-based solver exclusions and transaction vetoes. Repository
priorities, explicit user exclusions/versionlocks, essential
package checks, and unexpected-removal safeguards still apply. A local-only RPM
is not removed merely because there is no repository counterpart. A custom RPM
with the same EVR as the repository is not automatically reinstalled by
`distro-sync`. Source installations outside the RPM database are not managed or
automatically updated by DNF; unrecorded edits to packaged files are not tracked.

The policy applies to fresh preparations, including selected updates and major
release upgrades. Cancel and prepare an already staged update again to resolve
it under the new policy; saved transactions are not silently rewritten.
RPM Fusion's free/nonfree repository release packages follow these same rules;
Nobara no longer ships them and has no RPM Fusion-specific fixups.

The Nobara repository IDs are `nobara`, `nobara-updates`,
`nobara-kernel-mainline`, `nobara-kernel-lts`, `nobara-pikaos-additional`,
`nobara-nvidia-production`, and `nobara-nvidia-new-feature`. Packages installed
from other repositories are still eligible for distro-sync under normal repo
priorities, including replacement by a Nobara build. When a conflict identifies
such an installed package and an enabled Nobara repository supplies its name
and architecture, diagnostics list the installed NEVRA, third-party repo ID,
and the Nobara counterpart repository IDs. Unknown origin is reported as
unverified, not falsely attributed to a particular third party.

Solver conflicts stop preparation before RPM writes or reboot. They produce
the same user-readable failure report and offline tarball as installation
failures, without claiming rollback occurred. The saved transaction and
separate boot diagnostics retain origin information for errors after reboot.
Reports identify exact packages named by failure evidence; the presence of a
local/third-party package alone is not treated as proof it caused an error.

After a failed installation without a created recovery target, an administrator
can repair the system and run `nobara-sync retry-update`. It holds the updater
lock, requires failed/interrupted state, refuses active transactions and boot
triggers, and checks the RPM database and installed dependencies. It archives
the failed state before allowing a new preparation; it never replays the failed
plan. Reports remain available. See [RECOVERY.md](RECOVERY.md).

Kernel development files are requested through `kernel-devel-uname-r` for each
target kernel, including retained kernels when driver changes require rebuilding
them. This accepts matching LTO/LTS providers without requesting every version of
the generic `kernel-devel` package. Repository priorities and excludes still apply.
Leftover module packages without a kernel image do not trigger requests for old
development packages. If a retained fallback kernel's development package has
disappeared from the repositories, the updater records that in the plan and
leaves its existing modules and boot files unchanged during final validation.
It retains that kernel through installation and startup validation. Incoming
kernels still require matching development files and full boot validation. When
no kernel is being installed, the running kernel remains mandatory and is
explicitly selected for the next boot if legacy kernels were left unchanged.
If the next boot kernel cannot be identified (for example, in an installer chroot), all
remaining targets remain mandatory. Missing development files for those targets
still stop preparation before installation.

DKMS validation checks the reported package state for the target kernel and
architecture. `installed (Original modules exist)` is accepted: DKMS has saved
the original in-tree module for restoration when the replacement is removed.
DKMS handles differing package, built-module and destination-module names.
Missing files, differences between built and installed modules, and other
unrecognized status annotations still stop validation. The exact reported DKMS
status is saved in the update log and included in validation failures.

If a transaction includes comps definitions, its local XML comes from libdnf5's
serializer. A repository cutover which deletes an RPM while downloading fails
preparation; the next attempt uses fresh metadata. Once staging succeeds,
deleted upstream RPMs cannot break replay.

DNF controls RPM dependency ordering within one transaction. The former
core/desktop/kernel groups no longer commit separate partial OS updates.
Package fixups do not execute during an update check. There is no unsigned
bootstrap, erase-and-reinstall gap, or dependency on downloading old RPMs for
DNF history undo.

## Immediate application updates

The default is to install application-only transactions during the current
session. Classification covers the entire solved transaction, including
dependencies and outgoing package files. Incoming file inventories are read
from the signature-checked RPMs, so incomplete repository filelists cannot
hide a shared library or service. Unknown/empty inventories require offline
installation.

Restart explanations in the log are grouped by category and wrapped across
short lines. A package is shown once even if multiple checks identify it;
the saved plan retains all reasons. DNF's metadata-only `Reason Change`
operations do not force an offline update because they replace no files.

Application/session units under `/usr/lib/systemd/user` and `/etc/systemd/user`
do not themselves require offline installation. This does not exempt systemd
manager configuration, generators, system units or core packages shipping
user units. Python runtime names and RPM/DNF bindings remain core; unrelated
Python modules, shell completions and tools such as `rpmlint` do not inherit
core status just from a name prefix.

Auxiliary documentation/development/static/debug/wallpaper packages avoid the
core-name rule only when every inventoried file is a non-runtime asset.
Runtime libraries and service/boot files prevent that exception. Application
removals and downgrades use the same content checks as upgrades; they still
must pass the planner's removal authorization and dependency checks.

Release transitions, core packages (kernel, drivers, system libraries,
package manager, Python runtime, updater, and desktop/session components), shared
libraries, system services/configuration, and deferred
fixups keep the entire transaction offline. A batch containing both ordinary
applications and core changes therefore still requires a restart. The updater
does not split a solved transaction into separately installed subsets.

Live jobs retain download/signature/RPM checks, saved-payload verification,
the installed-package fingerprint check, exact native DNF5 replay with remote
repositories disabled, and post-install package/dependency validation. The
`nobara-updater-live.service` owns installation independently of the client and
holds a sleep/shutdown inhibitor while it runs. Live jobs do not build boot
images or create system recovery snapshots. Users should restart updated
applications to load their new versions. `live-complete` means installation
and validation finished, with no system restart requested.

Classification is a conservative package/file policy, not a sandbox for RPM
scriptlets or a guarantee about every running application. Installation
failures remain recorded and are never replayed automatically. An interrupted
application-only job blocks another update until repaired, but does not
automatically invoke boot recovery or force the desktop into emergency mode.

Already prepared jobs from older updater versions remain offline; already
scheduled jobs keep their restart schedule. To reconsider a job which has not
started installing, cancel it with `nobara-sync cancel-update`, then run
`nobara-sync cli` again. The new preparation uses current repository contents.

## Offline update display

The offline worker switches Plymouth from estimated boot progress to `updates`
mode (or `system-upgrade` for a release transition). BGRT and Spinner provide
their own persistent title and power-off warning in those modes; repeatedly
sending `display-message` alone cannot provide that display because those
themes suppress transient messages in update mode. Other themes control their
own presentation. Plymouth is optional and failures/timeouts never fail RPM
installation; console and journal logging continue.

The displayed percentage represents stages, not elapsed time: recovery
preparation starts at 0%, RPM installation uses 5–85% based on completed DNF5
transaction items, and the fresh finalization interpreter resumes at 90%.
Only successful package, driver, boot-file and boot-selection validation sets
100%, immediately before the automatic restart. Startup confirmation still
runs on the next boot. Unknown DNF output formats cannot report completion;
the display continues to show the current stage. The helper is included in
the frozen job engine and is not started for live or installer transactions.

## Kernel selection after an update

When the transaction installs/upgrades/reinstalls a `kernel` or `kernel-core`
RPM, the updater selects the newest kernel supplied by that transaction using
RPM epoch/version/release ordering. It does not select a rescue image, recovery
snapshot entry, or an older retained kernel based on menu position. An LTS
update stays on the updated LTS kernel even if a newer mainline kernel remains
installed from an earlier switch.

After package, driver-module, initramfs, and dependency checks pass, a protected
update selects the kernel's normal GRUB/BLS entry for one trial boot. The
previous-system entry remains the persistent fallback until startup validation
succeeds. Private GRUB environment variables keep this fallback effective even
when package scriptlets change `saved_entry`. Startup confirmation saves the
validated kernel as the normal default and clears the fallback. Installer
updates and updates without recovery select the normal default directly.
Pending overrides are cleared and GRUB environment changes are read back.
When necessary, GRUB configuration is regenerated, syntax-checked, and replaced
atomically, preserving other settings. That rewrite is `/boot/grub2/grub.cfg`
only. A full `grub.cfg` on the EFI system partition is not a second copy of
the menu: firmware would load it instead of the trial. The updater replaces
that file with Fedora's chainload stub and saves the previous text as
`grub.cfg.nobara-updater.bak`. Do not pass the EFI path to `grub2-mkconfig`.
A failed selection prevents completion.

The exact selected kernel is recorded in the update state. The automatic
post-update reboot must start that kernel before startup confirmation can mark
the update complete. Booting an older kernel, including a manual selection,
fails this confirmation and invokes the existing recovery policy. Previous
kernels remain available. If the trial kernel cannot reach startup validation,
the next reset boots recovery automatically. A hard hang can still require a
physical reset; this implementation does not provide a hardware watchdog.

When rollback restores an older root, `/boot` can still contain kernels from
the failed installation. Before confirming recovery, the updater restores the
trusted recovery BLS entry, verifies the running recovered kernel's module tree,
and archives this installation's normal entries for kernels missing from that
root. The known-good recovered kernel becomes the normal saved default. This
reconciliation covers Btrfs and LVM recovery and leaves kernel payloads, rescue
entries, explicit entries for other snapshots, and other installations intact.
Archived disabled entries are included in the failure report before recovery
storage is retired.

This selection backend supports Nobara's GRUB with split kernel/initramfs BLS
entries. Kernel updates on other loaders or UKI-only layouts are rejected
during preparation, before RPM installation. Ordinary non-kernel updates do
retain the existing kernel while using the same recovery trial. Installer updates select the kernel inside the
Calamares target and retain that expectation across later installer jobs.
Previously prepared jobs retain their frozen engine; cancel and reprepare an
unstarted job to use this behavior.

Boot validation repairs missing kernel images and normal BLS entries using
`kernel-install`, then rechecks the result. A missing `/boot/vmlinuz-<version>`
does not imply a UKI installation. If kernel-install selects its generic BLS
layout (for example because a stale entry-token directory exists), the updater
uses the distribution's GRUB install hook to restore the split-image layout
already used by Nobara. It retains existing kernel-install settings and other
boot trees, respects disabled or overridden GRUB hooks, and logs the detected
layout and plugin paths for troubleshooting. Completion still requires the
correct kernel entry, a freshly built non-UKI initramfs, and valid referenced
initramfs files. A failed repair keeps the update in the failure/recovery flow.

## Commands and frontend contract

| Command | Effect |
| --- | --- |
| `nobara-sync cli` | Install eligible application updates now; schedule core/release updates for restart |
| `nobara-sync cli --all` | Same, plus live system/user Flatpak updates |
| `nobara-sync prepare-update` | Prepare without installing or scheduling |
| `nobara-sync repair` | Stage distro-sync and known package migrations |
| `nobara-sync update-status --json` | Read persistent state as JSON |
| `nobara-sync schedule-update` | Schedule an already prepared job |
| `nobara-sync reboot` | Schedule and restart immediately |
| `nobara-sync after-update shutdown` | Shut down instead of restarting when the prepared update has finished or failed (`restart` undoes it) |
| `nobara-sync cancel-update` | Cancel a job before installation begins |

`install-updates` is the legacy alias including Flatpaks.
`install-fixups` includes migrations in the complete staged transaction.
Explicit `sudo` works; a terminal invocation without root elevates with sudo.
The app center's existing privileged helper can invoke the CLI directly.
The CLI has no GTK import, display-server access, or interactive prompt.
Media codecs need no separate request: the default packages include them, and
preparation enables a disabled Nobara media repository, saving that setting
after installation.

Exit 0 means the requested CLI operation succeeded, not necessarily that the
OS update has been installed. A successful CLI operation ends with a result
marker; for an offline transaction:

```text
NOBARA_UPDATE_RESULT {"status": "scheduled", "message": "System update will install on the next restart.", "reboot_required": true, "automatic_recovery": false}
```

Frontends must use the status/message instead of unconditionally saying
"System update completed." The companion change is in
`integrations/dnf-app-center-offline.patch`. It handles both the privileged
helper and direct-root execution, and avoids changing displayed installed
package versions after staging. App Center consumes the marker without logging
the raw JSON, shows a restart notice when `reboot_required` is true, and avoids
repeating identical completion messages. An immediate installation instead
reports `status: "live-complete"` and `reboot_required: false`; installed
versions are refreshed from the package database when the queue finishes.

Closing the CLI or app center does not kill the preparation or live installation
service. If the client disconnects after preparation but before installation or
scheduling, the job remains ready; invoking `cli` again resumes that next step.
If another package manager changes installed packages after
staging, the next update invocation invalidates the unstarted plan, removes
only its own boot trigger, and prepares a fresh transaction. Repeated CLI calls
revalidate scheduling even when saved state already says `scheduled`. A missing
trigger is restored only after validating the payload and package fingerprint;
masked/missing offline services or missing target dependencies block scheduling.
Read-only status never calls a missing trigger scheduled, and startup detects
missed scheduled updates. A job whose RPM installation started is never retried
by this mechanism. A failed Flatpak update returns failure but does not discard an
already scheduled system update; status identifies that situation.

## Proxies and download progress

The CLI preserves valid `http_proxy`, `https_proxy`, `HTTPS_PROXY`, `all_proxy`,
`ALL_PROXY`, `no_proxy` and `NO_PROXY` settings when it elevates itself. Start
`nobara-sync cli` from the configured shell, or preserve those variables yourself
when invoking sudo explicitly. Uppercase `HTTP_PROXY` is intentionally ignored,
matching curl. An explicit DNF repository proxy configuration takes precedence.

App Center passes the same validated variables from its environment through the
privileged helper's stdin connection. It receives authorization before loading
metadata, and restores the helper's environment after every operation, including
failures. Proxy passwords are not included in command arguments or progress
messages. This supports environment proxy settings; it does not import desktop
proxy settings or PAC files.

Preparation uses an opaque request ID for full and selected-package
updates. Its credentials are stored separately from durable update state in
`/run/nobara-updater/proxies/<request-id>.json`, with mode 0600 in a mode 0700
directory. The worker consumes that file before the early updater upgrade and
inherits the environment across its interpreter restart. A disconnected client
does not delete pending worker input, and a concurrent request cannot replace
another request's proxy. An abandoned handover for a service that never starts
is private and disappears on reboot; it is never reused by another request.

During RPM downloads, a human-readable aggregate reports downloaded MiB,
percentage and completed package count at most every five seconds, plus a final
completion message. The existing structured per-package events remain available
with `--progress` for App Center's single overall progress bar. Cached RPMs count
as complete; failed transfers do not.

## Calamares and other installer chroots

Calamares calls `nobara-sync cli` and uses `dontChroot: false`.
The CLI detects an actual chroot using `systemd-detect-virt --chroot` and runs
the worker synchronously inside that target. A missing system bus or the
`/etc/nobara/newinstall` marker alone never enables this mode.

The target path still resolves, downloads, signature-checks, RPM-tests, and
replays the complete transaction. It then starts the saved validation worker
under the target's new Python interpreter and returns its exit status to
Calamares. It does not start the live ISO's preparation service, create an
offline reboot trigger, snapshot the live system, or request a reboot.
`SYSTEMD_OFFLINE=1` is inherited by RPM scriptlets, and service-enable hooks
explicitly operate on `--root=/` inside the chroot.

A successful target transaction records `installer-complete`. The installer
can then run its remaining configuration/package steps.
The normal startup service can confirm the resulting installation on first
boot. A transaction or validation failure returns nonzero immediately; it does
not reboot or automatically retry a partly installed target. Recovery in this
mode belongs to the installer. `--all` user Flatpak updates and explicit reboot
or scheduling commands are rejected in the target root.

## Guided installation, SSDs and recovery storage

The erase-disk choices are **ext4 with LVM** (default), **xfs with LVM**, and
**btrfs**. Existing separate `/boot` and UEFI `/boot/efi` partitions are preserved
in the layout. Selecting encryption puts the complete LVM PV, including home,
swap and recovery reserve, inside LUKS2. Btrfs keeps its existing subvolume
layout and optional encrypted container. Manual/replacement partitioning does
not silently convert existing filesystems to LVM.

The LVM plan provides separate root and home LVs, optional swap, and an
unformatted read-only reserve LV tagged as updater-owned. Root gets 45% of
capacity remaining after swap and overhead, capped at 96 GiB; it must be at
least 16 GiB and 1.5 times Calamares's required installation storage. Home gets
the remainder and must have at least 4 GiB. The rollback reserve covers a full
root volume plus metadata, so it cannot run out merely because every root
block changes. The installer previews these sizes and rejects disks too small
for the complete plan. A 40 GiB disk with hibernation swap may be too small.
User files under `/home` are outside OS rollback; files elsewhere in root are
subject to rollback. Ext4 root and home are formatted with `metadata_csum`
explicitly enabled and verified before installation continues.

| Filesystem | Mount defaults relevant to SSDs | TRIM strategy |
| --- | --- | --- |
| Btrfs | `relatime,discard=async,X-fstrim.notrim` | Asynchronous continuous discard; excluded from periodic fstrim |
| Ext4 on LVM | `relatime,nodiscard` | Weekly `fstrim.timer` |
| XFS on LVM | `relatime,nodiscard` | Weekly `fstrim.timer` |

Btrfs retains zstd compression. Its swap subvolume also uses `relatime`, async
discard and the periodic-TRIM exclusion. The timer remains enabled for other
filesystems, including `/boot` and the ESP; these do not duplicate Btrfs TRIM.
Fresh encrypted containers allow discards through dm-crypt using crypttab and
initramfs settings. Discards expose allocation patterns, not plaintext.

Classic LVM snapshots temporarily suppress TRIM on their origin. The updater
therefore retains the snapshot through installation and boot validation, then
removes it and recreates the reserved storage. This restores root TRIM and
avoids ongoing snapshot write overhead. Btrfs also retires rollback snapshots
after confirmation. Neither backend retains an updater rollback snapshot for
reverting a problem discovered later; a future update creates a new one.

## Recovery policy and limits

Automatic recovery supports a Btrfs root subvolume or a linear, fully
provisioned ext4/XFS root LV with independent persistent `/home` and sufficient
updater-owned reserve/free VG space. Thin and RAID LVs are currently excluded.
The root must contain system state and the RPM database. Both backends need
a separate /boot filesystem and GRUB with BLS split kernel/initramfs entries
and GRUB_DEFAULT=saved. External system-state mounts,
unsupported nested subvolumes, ambiguous boot entries, and UKI-only recovery
layouts are rejected by the recovery probe.

Btrfs recovery also checks active swapfiles and existing swapfiles configured in
`/etc/fstab`, including inactive entries. Files belonging to the root subvolume
block preparation and scheduling with their paths and relocation guidance;
this does not silently downgrade an otherwise supported update to run without
rollback. The check runs again before snapshot creation, including after boot
archives are saved. Filesystem UUIDs and subvolume IDs distinguish swap in a
separate subvolume from root files reached through a bind mount or symlink.
The updater never disables swap or edits its configuration. Swap partitions,
zram, separate-subvolume swapfiles, live application updates, and the LVM
snapshot backend are unaffected. See [RECOVERY.md](RECOVERY.md#if-a-swapfile-blocks-a-btrfs-recovery-snapshot)
for relocation and retry instructions.

Nested `/var/lib/machines` and `/var/lib/portables` subvolumes are supported as
shared container data. Btrfs root snapshots omit nested subvolume contents, so
the updater records their filesystem UUID and stable subvolume ID and adds
explicit mounts to the recovery clone's `/etc/fstab`. Container contents and
guest subvolumes remain accessible and retain their current data across OS
rollback. This does not roll back guest/container data. The running system's
fstab and subvolume layout are unchanged; empty directories need not be
deleted or converted. Existing persistent mounts are preserved, while
uncovered host OS state (for example a separate RPM database) still blocks
automatic recovery. See the [Btrfs nested-subvolume documentation](https://btrfs.readthedocs.io/en/latest/btrfs-subvolume.html#nested-subvolumes).

For Btrfs the worker creates a read-only root snapshot and a writable recovery
clone outside the active root subvolume. For LVM it creates a classic root
snapshot and builds a recovery initramfs before changing packages. This image
validates LV identities and ownership, merges the snapshot before mounting
root, and marks the restored system. Persistent merge intent permits retry
after power loss during/after merging. Recovery does not depend on the updated
system's Python or libraries. LUKS volumes are unlocked before merging.

Separate BLS entries use copied pre-update kernel/initramfs files. The updater
arms the recovery default before RPM writes and allows only one trial of the
updated system. Detected installation or startup validation failures select
recovery and reboot. A separate systemd failure action handles failures that
prevent the Python recovery worker from starting. Failure to confirm a trial
leaves recovery selected for the next reset.
The old boot and EFI files are also archived in the job directory for manual
recovery. The archives are not automatically written over a working bootloader.

A completed startup removes all unused updater-owned Btrfs rollback snapshots
and their recovery menu entries, including the latest rollback set. After recovery
is confirmed, the active recovered subvolume resumes the original root path
(usually `@`). Its identity and contents, including repairs made in recovery,
are preserved. Its redundant saved snapshot and recovery-labelled entry are removed.
Mounted subvolumes and subvolumes referenced by remaining boot entries are
protected. Cleanup refuses to run while a fallback/trial boot is armed.
On LVM, completed startup or recovery retires the snapshot and restores the
reserve. Copied boot files still referenced by normal entries are retained.
Cleanup failures do not invalidate a confirmed boot and are retried at the next
startup. Failure reports are copied to the restored system before cleanup.
Obsolete staged payloads/caches are removed. Kernels are retained during the
upgrade rather than removed before the replacement has booted. After successful
startup and recovery cleanup, a separate installed-only DNF transaction applies
the configured `installonly_limit` (normally 3; 0 disables count-based pruning). It removes
excess installonly packages, including the matching kernel/core/modules/devel
packages. The running kernel and its matching package versions are retained even
if this temporarily exceeds the limit. No repository metadata is downloaded.
The same cleanup also retires obsolete fallback versions recorded in the update
plan because their development packages were unavailable. This happens only
after the replacement system has booted successfully. Old module remnants with
neither an installed core RPM nor a kernel image are removed too, including
generated `kmod-<driver>-<kernel-version>` RPMs. These version-specific kernel
and kmod packages can be removed even if their origin is unknown or
`@commandline`. An orphan version
must be older than the running kernel, and standalone development packages are
not classified as orphans. These targeted repairs apply even below the retention
limit or with unlimited retention. Kernel headers, generic kmod tools and driver
source packages are not part of this targeted cleanup.
Cleanup is deferred if the running kernel's RPM cannot be identified, recovery
or another boot selection is armed, a package manager holds the lock, or removing
an old kernel would also change packages outside the selected kernel/kmod set.
Failures are logged and retried on a later normal boot or updater invocation;
they do not invalidate successful update confirmation. Existing excess kernels
are also cleaned when an updater invocation otherwise has nothing to install.
Installation, unconfirmed startup, recovery boots and installer chroots do not
perform this cleanup.

Preparation also repairs a narrower case: generated `kmod-<driver>-<kernel-version>`
RPMs left behind after another tool removed their kernel. Before requesting
missing dependencies, the updater schedules these RPMs for removal in the same
saved transaction. Both the package name and its exact `kernel-uname-r`
requirement must identify the absent kernel. Modules are kept if that kernel is
running, installed, present as a boot image, or included in the proposed update.
Repository availability or a `@commandline` origin alone never authorizes removal.
This repair works in either kernel-family switch direction, independently of
version ordering and the previous update's completion status. It keeps driver
source packages and generic module packages, and refuses unrelated removals.
Preparation itself does not change installed packages. If later dependency
resolution introduces a kernel whose modules were selected for cleanup,
preparation stops before downloading or installing anything.

On unsupported layouts the default permits offline updates and explicitly
reports that automatic rollback is unavailable. New guided installations set
`require_offline_recovery: true`, refusing an offline update before RPM writes
if recovery becomes unavailable while still permitting eligible live app
updates. Administrators can use `/etc/nobara-updater/offline.json`:

```json
{"require_offline_recovery": true, "prepare_attempts": 3}
```

`require_recovery: true` requires recovery and also forces offline installation. To require offline
installation without requiring automatic recovery, set `live_updates: false`.
Without installer/administrator settings, the defaults are `live_updates: true`,
`require_recovery: false`, `require_offline_recovery: false`,
`soft_reboot: true`, and `min_battery_percent: 20`.

`min_battery_percent` (0–100, 0 disables) protects laptops, especially
layouts without automatic rollback. Offline mode checks
`/sys/class/power_supply` before changing anything: when the system battery
is discharging below the minimum and no charger is connected (charging, full
or "not charging" counts as connected; peripheral batteries are ignored), it
keeps the prepared update but removes the `/system-update` trigger, so a
restart on battery cannot loop back into offline mode, saves `postponed` in
the state, and soft-reboots back to the desktop, which shows a notification.
Schedule the update again once charging. `nobara-sync reboot` schedules the
update but refuses to restart while the battery is low.

`soft_reboot: true` lets the updater enter and leave offline mode with
`systemctl soft-reboot`, which restarts userspace on the running kernel. Entry
is always soft: nothing has changed yet. The return is soft only when the
recorded running kernel and a digest of its module tree are unchanged and the
transaction has no kernel driver, NVIDIA, microcode, release-upgrade or fixup
changes; `finalize` saves the decision and its reasons as `restart` and
`restart_reasons`. Before a soft return, the worker clears the offline-only
runtime masks and `/run/nobara-updater-offline` (`/run` survives a soft
reboot) and uses up the trial boot itself, as GRUB would: if the updated
desktop fails before confirmation, a real restart boots the saved system. If
a soft reboot is unavailable or refused, the updater restarts normally.
Rollback and recovery restarts are always real restarts. `soft_reboot: false`
always restarts normally.

A soft reboot does not stop units without default dependencies, and
`plymouth-start.service` and `plymouth-read-write.service` would stay active
after plymouthd quit at the desktop, so the next boot transaction would not
start the splash. The updater's drop-ins (`nobara-updater-soft-reboot.conf`)
make both conflict with `systemd-soft-reboot.service`, so offline mode shows
its progress screen and the return to the desktop shows the boot splash.

Login managers log in automatically only once per boot, and a soft reboot
keeps the boot. Before a soft return, the worker removes greetd's runfiles in
`/run` (tessel-login runs greetd), so its `initial_session` runs again.
plasma-login-manager logs in automatically only while systemd's
`SoftRebootsCount` is 0, unless `Relogin` is set. When it is configured to log
in automatically and `Relogin` is off, the worker writes
`/etc/plasmalogin.conf.d/zz-nobara-updater-autologin.conf` with
`Relogin=true`. `nobara-updater-autologin.service` removes the file once a
user session has started on a seat, or after two minutes. If
`/etc/plasmalogin.conf` sets `Relogin=false` itself, a drop-in cannot override
it, so the update restarts normally instead. GDM logs in automatically after a
soft reboot without help.

`nobara-sync after-update shutdown`, or the switch next to **Reboot** in DNF
App Center, saves `power_off` with the prepared update; it is off for every
new update. `execute` then creates `/run/nobara-updater-poweroff`, and every
way out of offline mode powers off instead of restarting:

- after a successful installation the trial boot stays armed, so GRUB starts
  the updated system at the next power-on and startup is confirmed as usual;
- after a failed installation recovery is selected first, so the next power-on
  starts the saved system;
- without a recovery snapshot, or when nothing was installed, the next
  power-on starts the system normally and the desktop reports the failure.

Because the marker is in `/run`, a startup failure at that next power-on still
restarts into recovery by itself. If neither recovery selection nor its saved
fallback works, the computer stays at the emergency shell.

Attempts must be 1–5. Deterministic policy/validation failures are not retried.
Only preparation can retry. An interrupted or failed installation blocks a new
update until recovery; it is never silently rerun. Without a supported recovery
snapshot, an offline installation failure stops at the emergency shell with
restart instructions; the next boot starts normally and reports the failure at
the desktop. `prepare-update`, scheduling and the App Center state when a
prepared update has no automatic rollback.

This is not an atomic filesystem deployment. RPM transactions can partially
apply, and a power failure, full Btrfs metadata allocation, or bootloader/disk
failure can still require manual recovery. Automatic fallback needs a working
GRUB, boot partition, storage stack and retained recovery images. Hard hangs
need a reset. Startup checks verify the configured login-manager service is
active but cannot certify every graphical session, GPU workload or application.
Snapshots are not external backups, and this cannot guarantee recovery from
every possible failure.

## Packaging and rollout

Release `2.0.1-53` bundles `UPDATES.md`, explaining immediate versus offline
updates, reboot sequencing, automatic recovery triggers, and snapshot cleanup.
It links to the companion recovery guide; update behavior is unchanged.

Release `2.0.1-52` bundles [user recovery instructions](RECOVERY.md). Failure
reports and their offline tarballs explain the repair/retry/boot sequence,
package-origin reporting, and third-party repository handling. Instructions
distinguish a restored system, a preparation failure before RPM writes, and
a partial installation without rollback; the latter never suggests blindly
rerunning the updater.

Release `2.0.1-51` introduced local-RPM preservation and reports identifying
implicated local/third-party packages. The origin-based preservation is now
removed; the diagnostics remain. Rebuild/install `nobara-updater`; DNF App Center
and the codec/installer callers use the existing CLI/report interfaces. Already prepared transactions
must be cancelled and prepared again to use the new policy.

Release `2.0.1-50` retires Btrfs rollback snapshots and their GRUB entries after
successful confirmation, with the same retention period as LVM. Existing
completed/recovered jobs also receive this cleanup at startup. Active recovered
roots, referenced boot images, and snapshots owned by other tools are preserved.

Boot backup tarballs under `/var/lib/nobara-updater/jobs/<id>/` have a separate
cleanup pass. Older Btrfs cleanup removed snapshots and the `/boot` job archive
but omitted `boot.tar` and `efi.tar`. After confirmation, and before a later
preparation, obsolete tarballs are now removed, including leftovers from jobs
whose `recovery_cleanup_complete` flag was already set. Later confirmed boots
and live/no-change states also retry this pass. The pass requires terminal job
state, no update/recovery trigger or root-layout journal, a mounted separate
`/boot`, and a normal GRUB selection without an armed trial. It preserves any
job whose boot archive directory, recovery/restored entry, or unfinished current
recovery cleanup still references it. Unknown names, symlinks and mountpoints
are not followed. Job metadata and diagnostics are retained.

`sudo nobara-sync clean-update-cache` runs the same checks under the updater
lock, removes eligible boot tarballs and obsolete download directories, and
reports retained archives. It never starts an update, confirms startup, changes
GRUB selection, or removes snapshots. A refused explicit cleanup returns failure
without changing the update state; automatic cleanup errors only log a warning.

Release `2.0.1-49` runs native DNF with umask `022` while retaining `077` for
private updater state. This keeps DNF's system-state TOMLs readable by ordinary
users. The RPM post-transaction script repairs the six known TOMLs written with
root-only permissions by earlier workers.

After a Btrfs rollback, the recovered subvolume becomes the active system.
Confirmation first restores the booted recovery kernel/initramfs to normal paths,
makes the normal entry boot that recovered root, and disarms the trial. Root-layout
maintenance then follows recorded recovery ancestry back to the original
subvolume path. New snapshots record their filesystem UUID and original root in
`.nobara-updater/<job>/origin.json`, outside both snapshots, before snapshot
creation. Legacy recovery chains can also use retained plans, markers, and state
inside the matching owned snapshots when the live system's records are missing.
It does not assume the name `@` or depend on Timeshift being installed.

Before moving either subvolume, it journals the operation in
`/var/lib/nobara-updater/btrfs-root-layout.json` and durably pins affected fstab,
BLS, GRUB kernel options and kernel-install references to stable subvolume IDs.
It moves the abandoned original root to owned `displaced` storage, then renames
the mounted recovered root to its original path without copying or reverting
its contents. Normal root references then use that path again. A power loss at
either rename boundary leaves the recovered system bootable by ID; the operation
resumes by checking actual subvolume IDs. Changed configuration or ambiguous
ownership stops maintenance instead of guessing or overwriting administrator edits.

This restores compatibility with Timeshift's `@` root requirement on installations
which had that layout before recovery. Other original root names are preserved.
Shared nested data mounts are pinned by ID before their parent moves. Displaced
roots are retired only when unmounted, unreferenced by other boot entries or
preserved mount configuration, and
free of nested subvolumes; a displaced root containing shared data remains as
storage. The updater does not delete Timeshift snapshots.

Existing installations still using `.nobara-updater/<job>/root` are repaired on
a confirmed boot or before a fresh update, provided no update is armed or staged.
Any layout repair failure blocks preparation of another full system update,
including missing ancestry discovered before a repair journal could be created.
Snapshot creation also rejects an unresolved updater recovery root. The narrow
early updater/helper upgrade remains available to deliver repairs unless a
journaled root move is in progress. Missing or conflicting evidence leaves the
current root and its backups intact for support; see [RECOVERY.md](RECOVERY.md).
Maintenance failures do not invalidate an already confirmed boot. Before later
updates rebuild boot files, the updater still synchronizes normal entry root
arguments and future kernel-install options. Even a transaction without a new
kernel selects the normal entry for its trial boot.

Release `2.0.1-48` isolates native replay from repository definitions and plugins.
DNF5 5.4.3 otherwise reuses disabled remote repo objects for saved repo IDs and
can reject local RPMs in cache-only mode. Preparation now tests the serialized
transaction with native `dnf5 replay` and `tsflags=test`, after clearing metadata
cache and releasing the libdnf lock. No RPMs or scriptlets are installed by this
test. Recovery finishes before the fallback reboot service can run.

Recovery BLS entries have a validated private copy at
`/boot/nobara-updater/<job>/recovery-entry.conf`. LVM also saves its post-merge
entry as `restored-entry.conf`. Package scripts that run `grub2-mkconfig` can
replace options in every entry under `/boot/loader/entries`; the updater
rechecks GRUB integration and restores these copies before selecting recovery
or arming the updated boot. Legacy entries without copies are repaired only
from that job's recorded root identity and archived images. The standard GRUB
`next_entry` and Nobara's `nobara_trial` both select the validated updated entry;
the permanent fallback remains armed until confirmation.

Recovery requests a restart only when needed. Both ordinary recovery and the
failure handler use `nobara-update-reboot`, a shell helper that restores the
private entry, clears trial selections, and durably creates the job's
`reboot-attempted` directory on `/boot` before requesting a restart. A second
request for the same job cannot restart again, even if Python cannot run. A
subsequent boot into an unconfirmed failed system retains failed installation
state and publishes a report with recovery-specific repair guidance. Valid
recovery markers are handled first, so a successful recovery still confirms
and cleans up normally. The ticket is retired with the job's boot archive;
each new job has its own restart budget. See [RECOVERY.md](RECOVERY.md).

Failed updates preserve a bounded log and failure record under
`/boot/nobara-updater/<job>/`, outside root snapshot rollback. After recovery,
confirmation publishes a user-readable report under
`/var/lib/nobara-updater-reports/<job>/`, including an offline `.tar.gz` bundle.
Only updater logs and selected updater service journal entries are included;
common URL credentials are redacted. Users should still review before sharing.
The prearmed generic report also covers an interrupted update when Python
cannot record a specific exception. It cannot reconstruct logs never written.

The offline and confirmation services also collect systemd's exit result and
selected service journal entries through `ExecStopPost`. This preserves timeout,
signal and OOM-kill information even when the main worker cannot handle an
exception, provided Python and report storage are still usable. An existing
package or boot-file error remains the primary error. These diagnostics are
saved before the recovery service restarts the system. Root snapshot rollback
also rolls back journals stored in that root: `journalctl -b -1` from recovery
may show the snapshot's older boot history rather than the failed trial boot.
The separately saved report is the first place to look in that case.

Startup confirmation compares the installed RPM inventory with the inventory
saved after successful installation validation. An unchanged inventory reuses
the dependency/duplicate check already completed before reboot; a changed or
missing inventory record requires a fresh check. Release, selected kernel,
running-kernel modules and display-manager checks still apply. The
display-manager check applies only when the boot is starting graphical.target
(the target is active or has a queued start job; during boot it is still
inactive, because it waits for multi-user.target and so for confirmation):
a headless install that boots multi-user.target (as its default or from the
kernel command line) with a login manager still enabled is not failed, and
rolled back, for a login manager systemd never starts. The confirmation
service allows up to 15 minutes for slow disks, checks and cleanup, instead of
the former three-minute deadline. This is a limit, not a mandatory boot delay.

Reports also include bounded system boot journal excerpts: kernel and system
manager messages, updater services, initramfs services, and login managers.
The offline boot is captured after installation validation, before restarting;
the updated boot is captured when startup confirmation begins. These excerpts
are saved beside the rollback diagnostics on separate `/boot` when recovery is
available. Report publication adds the current boot and up to two previous
boots still present in the system journal, identified by boot ID and timestamps.
Each excerpt file is limited to 1 MiB and collection has short timeouts; missing
journals never prevent an update or recovery. User-session journals are excluded.
The excerpts are included in both the text upload and offline report bundle.

Available journal history is not necessarily the actual sequence of boots.
Restoring a root snapshot can hide the failed system's `/var/log/journal`, and
volatile logging or a hard reset can leave no journal for the failed startup.
The report labels this limitation rather than treating `journalctl -b -1` as
proof of the failed boot. The saved excerpts do not guarantee evidence of a
failure that occurs before the confirmation worker starts.

Desktop login shows a notice once per recovered job per user. **System Update
Recovery** in the application menu reopens its error, log viewer, offline Save
logs action and explicit Upload logs action. Upload uses `pbcli` and returns a
Nobara paste link; nothing is uploaded automatically. Saving/viewing needs no
network or administrator authentication. CLI equivalents are:

```sh
nobara-sync recovery-report
nobara-sync recovery-report --save ~/nobara-update-report.tar.gz
nobara-sync recovery-report --upload
```

When no snapshot is available, diagnostics stay in the running root instead.
An otherwise bootable system also publishes a report and desktop notice after
a failed or interrupted update, explicitly saying that no rollback occurred.
Failed startup validation without a recovery target preserves FAILED status
but does not divert normal boot to an unavailable recovery system. A partial
installation stays blocked from automatic retry; the report suggests
`sudo dnf5 check --dependencies --duplicates` and error-specific repair or support. Merely reaching the
desktop never marks the update successful. No notification can be shown if
the machine cannot reach a working desktop session.

Package `nobara-update-notice`, both recovery desktop files, and `update_report.py`
with the worker. The notification/report UI uses GTK4, libnotify and pbcli; it
does not restore the retired updater GUI. Retained reports remain available
after a successful later update, which retires the login notification.

The implementation targets DNF5/libdnf5 5.4.3 or newer. Ship and test this backend
on the source release before relying on it to perform a major transition.
DNF's replay serialization API is marked experimental upstream; rerun the
integration suite when changing DNF versions.

`make DESTDIR=<staging-root>` installs the CLI, worker, units, and documentation.
Rebuild both nobara-updater and dnf-app-center for the live/result-UI changes.
The guided LVM installer/recovery changes additionally require
`nobara-updater-2.0.1-46` and `calamares-3.3.14-136` (or newer builds), and an ISO
containing both. The Calamares source patch and build notes are under
`integrations/calamares-lvm/`. Existing plain ext4/XFS systems are not converted.
Package `/etc/grub.d/42_nobara_update`, the `91nobara-rollback` dracut module and
all updater service units together with `update_lvm.py`.
Include `update_policy.py`, `update_boot.py`, and `nobara-updater-live.service` in the updater RPM
(the Makefile and wildcard file lists include them). Package upgrades must
reload systemd units. The offline unit is pulled in by
system-update.target; the confirmation unit is pulled in by multi-user.target.
While it runs, the offline unit masks `ctrl-alt-del.target` for the rest of that
boot, so a Ctrl+Alt+Del press cannot reboot in the middle of installation or
boot-file validation. A burst of presses still forces a reboot. It also masks
and stops `packagekit.service` for that boot: PackageKit is another package
manager on the same RPM database, and when package scriptlets or D-Bus
activation started it during the offline update, the final dependency check
crashed inside librpm's SQLite access.
Drop-ins prevent native DNF4/DNF5/PackageKit offline services and DNF cleanup
services from competing for
Nobara's trigger while allowing their own offline jobs to continue working.
Another updater's /system-update symlink is never replaced.
An existing `/etc/system-update` trigger also blocks Nobara scheduling.
Release `2.0.1-47` adds stale-plan reconciliation, trigger revalidation, service
readiness checks and updater downgrade protection.

Remove only obsolete updater-window files from the external RPM file list;
retain the codec-wizard files and their GTK/VTE dependencies. The legacy group-runner source is retained for compatibility
tests but is no longer installed or called by the CLI.

Logs and state are root-owned:

- `/var/lib/nobara-updater/state.json`
- `/var/lib/nobara-updater/client.log`
- `/var/lib/nobara-updater/update.log`
- `journalctl -u nobara-updater-live -u nobara-updater-offline -u nobara-updater-confirm -u nobara-updater-recovery`

## Validation

Run the unit/CLI suite with:

```sh
/usr/bin/python3 -B -m unittest discover -s tests -v
```

Real libdnf5 tests use disposable local repositories and an installation root.
They require rpmbuild and createrepo_c and use an unprivileged user namespace
for RPM's test chroot, without adding host privileges:

```sh
unshare --user --map-root-user /usr/bin/python3 -B -m unittest discover -s tests -p test_offline_integration.py -v
```

The real systemd boot generator can be exercised in a disposable chroot inside
the same user namespace; this never creates a host update trigger:

```sh
unshare --user --map-root-user python3 -B -m unittest discover -s tests -p test_offline_boot.py -v
```

The opt-in Btrfs integration test uses a disposable 256 MiB sparse loopback
image in `/tmp`, real nested subvolumes and snapshots, and a private mount
namespace. It verifies shared container data and retirement of actual read-only
snapshots and writable clones while preserving a mounted recovered root:

```sh
sudo unshare --mount --propagation private env NOBARA_BTRFS_INTEGRATION=1 /usr/bin/python3 -B -m unittest discover -s tests -p test_btrfs_recovery.py -v
```

It also tests restoration of the original root name, interrupted renames,
mounting the recovered system using persisted IDs, and shared nested data.
Add `NOBARA_BTRFS_VM=1` to boot a disposable image in QEMU with both ID and path
selectors, using dracut with a deliberately stale embedded root path. This uses
direct kernel boot and a minimal test root, not a full desktop or GRUB boot.

The opt-in LVM suite uses disposable 44 GiB sparse loop images and a restricted
LVM inventory. It exercises installer provisioning, ext4 metadata checksums,
plain/LUKS2 ext4/XFS snapshot creation, merge retry, home preservation,
reserve restoration, successful-update snapshot retirement and real TRIM:

```sh
sudo unshare --mount --propagation private env PYTHONDONTWRITEBYTECODE=1 NOBARA_LVM_INTEGRATION=1 python3 -B -m unittest discover -s tests -p test_lvm_integration.py -v
```

Adding `NOBARA_LVM_VM=1` boots those images with QEMU and the actual pre-update
dracut recovery module, validating restore before root mount and switch-root.
These tests use a minimal test root and direct kernel boot, not GRUB or the
complete installer. An encrypted test-only keyfile is supplied for unattended
VM execution; production images use password unlocking. Generated mount/fstab
tests use `CALAMARES_SOURCE=/path/to/patched/source` with `test_calam_lvm.py`.

Before distribution rollout, boot-test representative Nobara VMs and hardware:
43→44 and same-release synchronization; Btrfs, guided LVM and unsupported layouts;
encrypted root; NVIDIA/DKMS and akmods; split images and UKIs; interrupted
downloads; repository cutover during staging; tampering and changed RPM database;
low /boot and root space; scriptlet/module-build failure; power loss during
installation; manual and automatic recovery; repeated updates from a recovered
root; and updater/Python self-upgrades. Local transaction tests do not replace
these reboot and hardware tests.
Also test a full Calamares installation with and without updates selected,
and failed target updates.
Test application-only updates with applications open, a mixed core/application
batch, App Center closure during live installation, shutdown inhibition, and
the restart notice after offline staging.
For kernel updates, also test a previously pinned older kernel, a pending
one-time GRUB entry, LTS updates with retained mainline kernels, kernel build
failure, and intentionally booting the wrong kernel after installation.
