"""Prepare one libdnf5 transaction without changing installed packages."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import libdnf5.base as base_api
import libdnf5.common as common
import libdnf5.conf as conf
import libdnf5.repo as repo_api
import libdnf5.rpm as rpm_api
import libdnf5.transaction as trans

from .update_migrations import (BGRT_FILES, native_arch, add_plymouth_migration, is_htpc, machine_product,
                                plan_migrations, plasma_login_migrated, settle_nobara_theme,
                                keep_rsyslog, rsyslog_removed)
from .update_boot import INBOUND, changes_kernel, check_selection_support, boot_space_requirements, eac_kernel, installed_boot_kernels
from .update_policy import execution_policy, format_restart_reasons
from .update_origins import PackageOriginError, collect_package_origins, annotate_failure
from .update_state import BootSpaceError, UpdateError, atomic_json, file_digest, os_release, rpm_fingerprint
from .update_health import PackageHealth
from .update_progress import PackageProgress
from .update_repositories import MEDIA_REPO, migrated_media_urls, load_repositories
from .update_retention import core_kernel, core_uname, versioned_kmod_kernel, package_kernel

LOG = logging.getLogger(__name__)
ESSENTIAL = {"glibc", "rpm", "dnf5", "libdnf5", "systemd", "bash", "coreutils", "python3", "nobara-updater"}
# Nobara Kernel Manager records the selected family here; nobara-repos keeps it.
KERNEL_FAMILY_STATE = Path("/etc/nobara/kernel-family")
KERNEL_REPOS = {"mainline": "nobara-kernel-mainline", "lts": "nobara-kernel-lts"}


def selected_kernel_family(kernel_releases: list[str]) -> str | None:
    """Return the user's kernel family, or None when it cannot be known.

    A repository-file reset must not switch families during an update. Without
    a recorded choice, a system whose Nobara kernels are all one family stays
    on that family. Mixed or third-party-only systems are left unchanged.
    """
    try:
        recorded = KERNEL_FAMILY_STATE.read_text().strip()
    except OSError:
        recorded = ""
    if recorded in KERNEL_REPOS:
        return recorded
    families = {"lts" if ".lts." in release else "mainline"
                for release in kernel_releases if ".nobara." in release}
    return families.pop() if len(families) == 1 else None


class DownloadProgress(repo_api.DownloadCallbacks):
    # libdnf5 announces every package before librepo starts. Report the
    # running total at this interval (seconds) and once all are complete.
    INTERVAL = 5

    def __init__(self, progress):
        super().__init__()
        self.reporter = progress
        self.records, self.percentages, self.completed = [], {}, set()
        self.sizes, self.received = [], []
        self.total = self.downloaded = self.finished = 0
        self.reported = time.monotonic()

    def add_new_download(self, user_data, description, total_to_download):
        LOG.info("Downloading %s (%s bytes)", description, int(total_to_download))
        record = self.reporter.match(description)
        self.records.append(record)
        self.reporter.package(record, "downloading")
        self.sizes.append(max(0, int(total_to_download)))
        self.received.append(0)
        self.total += self.sizes[-1]
        # Package downloads all carry the same (null) user_data. Return our
        # own 1-based index; libdnf5 passes it back to the other callbacks.
        return len(self.sizes)

    def _index(self, user_cb_data):
        return user_cb_data - 1 if isinstance(user_cb_data, int) and 0 < user_cb_data <= len(self.sizes) else None

    def _update(self, index, received):
        # A retry on another mirror restarts the count; never exceed the size.
        received = min(max(0, int(received)), self.sizes[index])
        self.downloaded += received - self.received[index]
        self.received[index] = received

    def report(self):
        self.reported = time.monotonic()
        percent = 100 * self.downloaded // self.total if self.total else 100
        LOG.info("Downloaded %.1f of %.1f MiB (%d%%), %d of %d packages", self.downloaded / 1024**2,
                 self.total / 1024**2, percent, self.finished, len(self.sizes))

    def progress(self, user_cb_data, total_to_download, downloaded):
        index = self._index(user_cb_data)
        if index is not None:
            self._update(index, downloaded)
            if total_to_download > 0:
                percent = max(0, min(100, int(100 * downloaded / total_to_download)))
                if self.percentages.get(index) != percent:
                    self.percentages[index] = percent
                    self.reporter.package(self.records[index], "downloading", percent / 100)
            if time.monotonic() - self.reported >= self.INTERVAL:
                self.report()
        return self.OK

    def mirror_failure(self, user_cb_data, msg, url, metadata):
        LOG.warning("Download mirror failed: %s: %s", url, msg)
        return self.OK

    def end(self, user_cb_data, status, msg):
        index = self._index(user_cb_data)
        if status == self.TransferStatus_ERROR:
            LOG.error("Download failed: %s", msg)
        if index is None or index in self.completed:
            return self.OK
        self.reporter.package(self.records[index],
                              "download-failed" if status == self.TransferStatus_ERROR else "downloaded", 1)
        if status != self.TransferStatus_ERROR:
            self.completed.add(index)
            # A package that is already present reports no progress.
            self._update(index, self.sizes[index])
            self.finished += 1
            if self.finished == len(self.sizes):
                self.report()
        return self.OK

    def fastest_mirror(self, user_cb_data, stage, ptr):
        return self.OK


def _configure_base(job: Path, release: str | None = None):
    base = base_api.Base()
    base.load_config()
    config = base.get_config()
    for name, value in {
        "cachedir": str(job / "cache"), "system_cachedir": str(job / "cache"),
        "logdir": str(job), "destdir": str(job / "packages"),
        "metadata_expire": 0, "obsoletes": True, "best": True,
        "skip_broken": False, "skip_unavailable": False, "keepcache": True,
        "pkg_gpgcheck": True, "localpkg_gpgcheck": True,
        # Keep fallback kernels until boot confirmation. update_retention
        # applies the configured limit afterwards, outside this transaction.
        "installonly_limit": 0, "clean_requirements_on_remove": False,
        "tsflags": [],
    }.items():
        getattr(config, f"get_{name}_option")().set(value)
    config.get_optional_metadata_types_option().set(["comps", "filelists"])
    if release is not None:
        base.get_vars().set("releasever", release, conf.Vars.Priority_COMMANDLINE)
    base.setup()
    # C++ defaults are WRITE and NON_BLOCKING. The 5.4.3 Python bindings
    # reject the explicit utils enum constants in this overloaded method.
    if not base.lock_system_repo():
        raise UpdateError("Another package manager is running. Try again after it finishes.")
    sack = base.get_repo_sack()
    sack.create_repos_from_system_configuration()
    installed = [line.split("\t") for line in subprocess.run(
        ["rpm", "-qa", "--qf", "%{NAME}\t%{RELEASE}\n"],
        check=True, capture_output=True, text=True).stdout.splitlines()]
    family = selected_kernel_family([fields[1] for fields in installed
                                     if fields[0] == "kernel-core" and len(fields) == 2])
    other_kernel_repo = {"mainline": KERNEL_REPOS["lts"], "lts": KERNEL_REPOS["mainline"]}.get(family)
    base.nobara_enable_media = False
    base.nobara_migrate_media = False
    for repo in repo_api.RepoQuery(base):
        # Nobara's FFmpeg, Mesa, GStreamer, libheif and VLC builds with all
        # codecs come from the media repository. Systems that declined the
        # removed codec opt-in may have it disabled.
        if repo.get_id() == MEDIA_REPO and not repo.get_config().get_enabled_option().get_value():
            repo.get_config().get_enabled_option().set(True)
            base.nobara_enable_media = True
            LOG.info("Enabling the Nobara media repository; it provides the default media codec packages. Configuration will be saved after installation.")
        if repo.get_id() == other_kernel_repo and repo.get_config().get_enabled_option().get_value():
            # Both families use the same package names, so an enabled
            # other-family repo looks like an ordinary kernel upgrade.
            repo.get_config().get_enabled_option().set(False)
            LOG.warning("Ignoring %s for this update: this system uses the %s kernel family. "
                        "Use Nobara Kernel Manager to change kernel families.",
                        other_kernel_repo, "LTS" if family == "lts" else "Mainline")
        if repo.get_config().get_enabled_option().get_value():
            urls = migrated_media_urls(repo, base.get_vars().get_value("basearch"))
            if urls is not None:
                repo.get_config().get_baseurl_option().set(list(urls))
                base.nobara_migrate_media = True
                LOG.info("Using the current Nobara media repository endpoint; the legacy endpoint contains old release packages. Configuration will be saved after installation.")
            repo.get_config().get_skip_if_unavailable_option().set(False)
            repo.get_config().get_pkg_gpgcheck_option().set(True)
            repo.expire()
    return base


def configure_base(job: Path, release: str | None = None):
    base = load_repositories(lambda: _configure_base(job, release))
    # Do not undo the early updater/initramfs-helper upgrade during distro-sync.
    # A newer local build must also survive older repository metadata.
    installed = rpm_api.PackageQuery(base)
    installed.filter_installed()
    installed.filter_name(["nobara-updater", "drm-awaiter"])
    for package in installed:
        older = rpm_api.PackageQuery(base)
        older.filter_available()
        older.filter_name([package.get_name()])
        older.filter_evr([package.get_evr()], common.QueryCmp_LT)
        if not older.empty():
            base.get_rpm_package_sack().add_user_excludes(older)
            LOG.info("Keeping %s %s or newer; older repository builds are excluded from this transaction.", package.get_name(), package.get_evr())
    return base


def target_release(base, current: str) -> str:
    query = rpm_api.PackageQuery(base)
    query.filter_available()
    query.filter_provides(["system-release(releasever)"])
    query.filter_latest_evr()
    releases = set()
    for pkg in query:
        # Fedora's release package must not replace the Nobara identity.
        if not pkg.get_name().startswith("nobara-release"):
            continue
        for provide in pkg.get_provides():
            match = re.fullmatch(r"system-release\(releasever\) = ([0-9]+(?:\.[0-9]+)*)", str(provide))
            if match:
                releases.add(match[1])
    if len(releases) > 1:
        raise UpdateError("Repositories disagree about the target Nobara release. Try again later.")
    if not releases:
        # Nobara's release-common owns /etc/os-release but does not currently
        # provide system-release(releasever). Its RPM Version is the distro
        # release. Identity subpackages must agree when they are present.
        query = rpm_api.PackageQuery(base)
        query.filter_available()
        query.filter_name(["nobara-release-common"])
        query.filter_latest_evr()
        releases = {p.get_version() for p in query}
        if not releases:
            raise UpdateError("The repositories do not contain nobara-release-common; cannot verify the target release.")
        if len(releases) != 1 or not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", v) for v in releases):
            raise UpdateError("Cannot determine one target release from nobara-release-common.")
    release = releases.pop()
    if tuple(map(int, release.split("."))) < tuple(map(int, current.split("."))):
        raise UpdateError("Repositories advertise an older Nobara release; refusing a system downgrade.")
    return release


def installed_inventory(base) -> list[dict]:
    query = rpm_api.PackageQuery(base)
    query.filter_installed()
    return [dict(name=p.get_name(), arch=p.get_arch(), epoch=p.get_epoch(), version=p.get_version(),
                 release=p.get_release(), repo=p.get_from_repo_id()) for p in query]


def check_resolution(transaction, origins=()) -> None:
    if transaction.get_problems() != base_api.GoalProblem_NO_PROBLEM:
        # Explicit fixups can name packages already installed. Their notices
        # are useful internally, but must not bury the actual solver failure.
        details = [event.to_string() for event in transaction.get_resolve_logs()
                   if event.get_problem() != base_api.GoalProblem_ALREADY_INSTALLED]
        error = UpdateError("Package conflicts prevent this update:\n" + "\n".join(details))
        raise annotate_failure(error, origins)
    if transaction.get_conflicting_packages() or transaction.get_broken_dependency_packages():
        packages = list(transaction.get_conflicting_packages()) + list(transaction.get_broken_dependency_packages())
        error = UpdateError("DNF skipped conflicting or broken packages. The system update was not prepared.\n" +
                            "\n".join(p.get_full_nevra() for p in packages))
        raise annotate_failure(error, origins)


def validate_removals(records: list[dict], allowed: set[str]) -> None:
    inbound = {(item["name"], item["arch"]) for item in records if item["action"] in {"Install", "Upgrade", "Downgrade", "Reinstall"}}
    for item in records:
        if item["name"] == "nobara-updater" and item["action"] == "Downgrade":
            raise UpdateError("The update would downgrade nobara-updater and remove recovery support. A matching or newer updater must be available.")
        if item["action"] == "Replaced" and item["name"] in ESSENTIAL and (item["name"], item["arch"]) not in inbound:
            raise UpdateError(f"The update would replace essential package {item['name']}.{item['arch']} without a matching replacement.")
        if item["action"] != "Remove":
            continue
        name, arch = item["name"], item["arch"]
        if name in ESSENTIAL or name == "kernel" or name.startswith("kernel-"):
            raise UpdateError(f"The update would remove essential package {name}.{arch}.")
        if name not in allowed and f"{name}.{arch}" not in allowed and item.get("nevra") not in allowed:
            raise UpdateError(f"The update would also remove {name}.{arch}. Resolve this package conflict before updating.")


def projected_packages(base, transaction):
    """Return retained installed RPMs and the complete proposed final set."""
    retained = rpm_api.PackageQuery(base)
    retained.filter_installed()
    inbound, outbound = rpm_api.PackageSet(base), rpm_api.PackageSet(base)
    for item in transaction.get_transaction_packages():
        action = item.get_action()
        if action in {trans.TransactionItemAction_INSTALL, trans.TransactionItemAction_UPGRADE,
                      trans.TransactionItemAction_DOWNGRADE, trans.TransactionItemAction_REINSTALL}:
            inbound.add(item.get_package())
        elif action in {trans.TransactionItemAction_REMOVE, trans.TransactionItemAction_REPLACED}:
            outbound.add(item.get_package())
    retained.difference(outbound)
    final = rpm_api.PackageQuery(retained)
    final.update(inbound)
    return retained, final


def kernel_present(packages, kernel):
    providers = rpm_api.PackageQuery(packages)
    providers.filter_provides(["kernel-uname-r = " + kernel])
    if not providers.empty():
        return True
    # Also preserve a core RPM with incomplete Provides metadata.
    return any((p.get_name() == "kernel" or
                (p.get_name().startswith("kernel-") and p.get_name().endswith("-core")))
               and package_kernel(p) == kernel for p in packages)


def orphaned_kmods(base, transaction):
    """Identify broken per-kernel modules left after their kernel was erased.

    Repository availability and RPM origin are deliberately irrelevant. A
    family switch can disable the old repository, and akmods records locally
    generated RPMs as @commandline. Keep running, installed, incoming, and
    manually managed boot kernels even when their repository is disabled.
    """
    installed = rpm_api.PackageQuery(base)
    installed.filter_installed()
    retained, final = projected_packages(base, transaction)
    root = Path(base.get_config().get_installroot_option().get_value())
    running = os.uname().release
    candidates = []
    for package in retained:
        kernel = versioned_kmod_kernel(package)
        if not kernel or kernel == running:
            continue
        requirement = "kernel-uname-r = " + kernel
        if requirement not in {str(dep) for dep in package.get_requires()}:
            continue
        if kernel_present(installed, kernel) or kernel_present(final, kernel):
            continue
        images = (root / "boot" / ("vmlinuz-" + kernel), root / "usr/lib/modules" / kernel / "vmlinuz")
        if any(path.exists() or path.is_symlink() for path in images):
            continue
        candidates.append((package, kernel))
    return candidates


def repair_orphaned_kmods(base, goal, transaction, settings, origins, migrations):
    candidates = orphaned_kmods(base, transaction)
    for package, kernel in candidates:
        LOG.info("Will remove orphaned module %s: kernel %s is not installed, bootable, running, "
                 "or included in this update. Driver source packages are kept.", package.get_full_nevra(), kernel)
        goal.add_rpm_remove(package, settings)
        migrations.remove.add(package.get_full_nevra())
    if candidates:
        transaction = goal.resolve()
        check_resolution(transaction, origins)
    return transaction, candidates


def retire_stale_eac_kmods(base, goal, transaction, settings, origins, migrations):
    """Let a driver update drop signed modules of older Easy Anti-Cheat kernels.

    EAC kernels load only Nobara-signed modules (kmod-*-signed-<kernel>),
    each built for one exact driver version. When the driver moves on (for
    example NVIDIA 595 to 620), older EAC kernels usually get no new build,
    and their installed modules then pin the old driver. Retry once without
    the modules the solver names, and keep the result only if it resolves
    and installs a newer EAC kernel, whose module matches the new driver.

    The kernels themselves stay installed until the confirmed boot's kernel
    retention (update_retention). The removed modules could not have loaded
    with the new driver anyway, and recovery keeps the complete old system.
    """
    if transaction.get_problems() == base_api.GoalProblem_NO_PROBLEM:
        return transaction
    logs = "\n".join(transaction.get_resolve_logs_as_strings())
    installed = rpm_api.PackageQuery(base)
    installed.filter_installed()
    stale = [(package, kernel) for package in installed
             for kernel in [versioned_kmod_kernel(package)]
             if kernel and eac_kernel(kernel) and re.search(r"(?<![\w.+-])" + re.escape(package.get_name()) + r"-\d", logs)]
    if not stale:
        return transaction
    for package, _ in stale:
        goal.add_rpm_remove(package, settings)
    retried = goal.resolve()
    if retried.get_problems() != base_api.GoalProblem_NO_PROBLEM:
        return transaction
    inbound = {trans.TransactionItemAction_INSTALL, trans.TransactionItemAction_UPGRADE}
    incoming = [kernel for item in retried.get_transaction_packages()
                if item.get_action() in inbound and core_kernel(item.get_package())
                for kernel in [core_uname(item.get_package())] if eac_kernel(kernel)]
    if not all(any(rpm_api.rpmvercmp(new, kernel) > 0 for new in incoming) for _, kernel in stale):
        return transaction  # Without a newer EAC kernel, keep reporting the conflict.
    running = os.uname().release
    for package, kernel in stale:
        migrations.remove.add(package.get_full_nevra())
        LOG.info("Will remove %s: the updated driver has no build for the older Easy Anti-Cheat kernel %s. "
                 "The new Easy Anti-Cheat kernel brings a matching module; the older kernel is removed "
                 "after the new one has booted.", package.get_full_nevra(), kernel)
        if kernel == running:
            LOG.warning("The running Easy Anti-Cheat kernel %s loses its %s module with this update. "
                        "Its loaded driver keeps working until the restart; after the update, start the new kernel.",
                        kernel, package.get_name())
    return retried


def validate_kmod_cleanup(base, transaction, candidates):
    # Later dependency repairs must not introduce a kernel whose modules we
    # already scheduled for removal. Stop before downloads or any RPM writes.
    if not candidates:
        return
    retained, final = projected_packages(base, transaction)
    for package, kernel in candidates:
        if retained.contains(package) or kernel_present(final, kernel):
            raise UpdateError(f"Cannot safely remove {package.get_full_nevra()}: kernel {kernel} "
                              "or its module package is required by the final update. Repair that kernel's "
                              "packages before retrying.")


def rsyslog_dependents(base) -> set[str]:
    """Installed packages, other than rsyslog's own, that require rsyslog."""
    own = rpm_api.PackageQuery(base)
    own.filter_installed()
    own.filter_name(["rsyslog", "rsyslog-*"], common.QueryCmp_GLOB)
    if own.empty():
        return set()
    dependents = rpm_api.PackageQuery(base)
    dependents.filter_installed()
    dependents.filter_requires(own)
    dependents.difference(own)
    return {package.get_name() for package in dependents}


def add_dnf_inhibitor_migration(base, migrations):
    """Handle the optional plugin split missing from older mirrored DNF builds.

    This is a packaging transition, not a license to erase orphan packages.
    The updater's systemd services provide their own inhibition. All other
    DNF plugins remain subject to the normal solver and removal checks.
    """
    name = "libdnf5-plugin-systemd-inhibit"
    installed = rpm_api.PackageQuery(base)
    installed.filter_installed()
    installed.filter_name([name])
    for plugin in installed:
        available = rpm_api.PackageQuery(base)
        available.filter_available()
        available.filter_name([name])
        available.filter_arch([plugin.get_arch()])
        if not available.empty():
            continue  # Let DNF select a matching build, or report a repo conflict.
        for dependency in plugin.get_requires():
            if dependency.get_name().split("(", 1)[0] != "libdnf5" or dependency.get_relation().strip() != "=":
                continue
            libraries = rpm_api.PackageQuery(base)
            libraries.filter_name(["libdnf5"])
            libraries.filter_arch([plugin.get_arch()])
            current = rpm_api.PackageQuery(libraries)
            current.filter_installed()
            current.filter_provides([str(dependency)])
            libraries.filter_available()
            matching = rpm_api.PackageQuery(libraries)
            matching.filter_provides([str(dependency)])
            if current.empty() or libraries.empty() or not matching.empty():
                continue
            migrations.remove.add(plugin.get_full_nevra())
            LOG.info("Will retire optional %s: it requires %s, but the repositories offer neither that library "
                     "version nor a replacement plugin. The DNF packages will synchronize together; "
                     "Nobara Updater provides its own shutdown inhibition.", plugin.get_full_nevra(), dependency)
            break


def obsolete_replacements(base, package, final):
    target = rpm_api.PackageSet(base)
    target.add(package)
    replacements = rpm_api.PackageQuery(final)
    replacements.filter_obsoletes(target)
    replacements.difference(target)  # Never treat a self-Obsoletes as a replacement.
    return replacements


def allow_architecture_cleanup(base, transaction, migrations):
    """DNF can remove a stale noarch/native copy when the other is installed."""
    _, final = projected_packages(base, transaction)
    native = base.get_vars().get_value("basearch")
    installonly = rpm_api.PackageQuery(base)
    installonly.filter_installed()
    installonly.filter_installonly()
    for item in transaction.get_transaction_packages():
        if item.get_action() != trans.TransactionItemAction_REMOVE:
            continue
        package = item.get_package()
        arch = package.get_arch()
        if arch not in {"noarch", native} or installonly.contains(package):
            continue
        replacements = rpm_api.PackageQuery(final)
        replacements.filter_name([package.get_name()])
        replacements.filter_arch([native if arch == "noarch" else "noarch"])
        if replacements.empty():
            continue
        LOG.info("Will retire redundant architecture copy %s; replacement: %s.", package.get_full_nevra(),
                 ", ".join(sorted(p.get_full_nevra() for p in replacements)))
        migrations.remove.add(package.get_full_nevra())


def resolve_obsolete_cleanup(base, goal, transaction, settings, origins, migrations):
    """Retire leftover RPMs using native Obsoletes matching and one saved goal.

    DNF already handles incoming replacements. Fill the gap where a replacing
    package is installed already, using its final version's metadata. Do not
    remove a replacement along with the package whose cleanup it authorizes.
    """
    installonly = rpm_api.PackageQuery(base)
    installonly.filter_installed()
    installonly.filter_installonly()
    cleaned = {}
    reported = set()
    while True:
        retained, final = projected_packages(base, transaction)
        # A later solve must not invalidate an earlier cleanup decision.
        for nevra, package in cleaned.items():
            if retained.contains(package) or obsolete_replacements(base, package, final).empty():
                raise UpdateError(f"Cannot safely retire obsolete package {nevra}: its replacement would not remain installed.")

        obsoleters = rpm_api.PackageQuery(final)
        obsoleters.filter_obsoletes(retained)
        # Narrow candidates using provides, then let native RPM Obsoletes
        # matching decide exact names, epochs, versions, and architectures.
        candidates = rpm_api.PackageQuery(retained)
        candidates.clear()
        for replacement in obsoleters:
            matches = rpm_api.PackageQuery(retained)
            matches.filter_provides(replacement.get_obsoletes())
            candidates.update(matches)
        eligible = {}
        for package in candidates:
            nevra, name = package.get_full_nevra(), package.get_name()
            replacements = obsolete_replacements(base, package, final)
            if replacements.empty():
                continue
            protected = (name in ESSENTIAL or name == "kernel"
                         or name.startswith("kernel-") or installonly.contains(package))
            if protected:
                if nevra not in reported:
                    LOG.warning("Keeping protected obsolete package %s; automatic cleanup cannot remove it.", nevra)
                    reported.add(nevra)
                continue
            eligible[package.get_id().id] = (package, replacements)
        if not eligible:
            return transaction

        # If C obsoletes B and B obsoletes A, first retire B, then re-evaluate
        # A against packages that really remain. Never remove an entire chain
        # solely on the strength of metadata from packages being removed.
        selected = []
        for package, replacements in eligible.values():
            survivors = [p for p in replacements if p.get_id().id not in eligible]
            if survivors:
                selected.append((package, survivors))
        if not selected:
            names = ", ".join(sorted(p.get_full_nevra() for p, _ in eligible.values()))
            raise UpdateError("Ambiguous or cyclic Obsoletes relationships prevent safe cleanup: " + names
                              + ". Resolve which replacement to keep before updating.")
        for package, replacements in sorted(selected, key=lambda entry: entry[0].get_full_nevra()):
            nevra = package.get_full_nevra()
            LOG.info("Will retire obsolete package %s; replacement: %s.", nevra,
                     ", ".join(sorted(p.get_full_nevra() for p in replacements)))
            # Select this exact RPM, not every architecture/version with its name.
            goal.add_rpm_remove(package, settings)
            migrations.remove.add(nevra)
            cleaned[nevra] = package
        transaction = goal.resolve()
        check_resolution(transaction, origins)


def require_space(path: Path, required: int, *, incoming=None) -> None:
    free = shutil.disk_usage(path).free
    if free < required:
        message = f"Not enough space on {path}: at least {required // (1024 * 1024)} MiB free is required."
        if incoming is not None:
            raise BootSpaceError(message, shortfall=required - free, incoming=incoming)
        raise UpdateError(message)


def kernel_unames(package) -> set[str]:
    return {str(p).split(" = ", 1)[1] for p in package.get_provides()
            if str(p).startswith("kernel-uname-r = ")}


def inbound_packages(transaction) -> list[dict]:
    return [dict(name=package.get_name(), epoch=package.get_epoch(), version=package.get_version(),
                 release=package.get_release())
            for item in transaction.get_transaction_packages()
            if item.get_action() in {trans.TransactionItemAction_INSTALL, trans.TransactionItemAction_UPGRADE,
                                     trans.TransactionItemAction_DOWNGRADE, trans.TransactionItemAction_REINSTALL}
            for package in (item.get_package(),)]


def repair_plymouth_packages(goal, transaction, settings, repairs, origins):
    inbound = {item.get_package().get_name() for item in transaction.get_transaction_packages()
               if item.get_action() in {trans.TransactionItemAction_INSTALL, trans.TransactionItemAction_UPGRADE,
                                        trans.TransactionItemAction_DOWNGRADE, trans.TransactionItemAction_REINSTALL}}
    # A newer repo version already restores the files; do not also ask DNF to
    # reinstall an old version that may no longer exist in rolling repositories.
    reinstalls = repairs - inbound
    for package in sorted(reinstalls):
        LOG.info("Reinstalling %s to restore missing Plymouth files.", package)
        goal.add_reinstall(package, settings)
    if reinstalls:
        transaction = goal.resolve()
        check_resolution(transaction, origins)
    return transaction


def add_kernel_development(base, goal, transaction, settings, hooks, origins):
    """Request development providers and record legacy kernels left unchanged.

    LTO/LTS variants may use different package names. Installing an unqualified
    kernel-devel can select every retained version or the wrong kernel family.
    """
    inbound = {trans.TransactionItemAction_INSTALL, trans.TransactionItemAction_UPGRADE,
               trans.TransactionItemAction_DOWNGRADE, trans.TransactionItemAction_REINSTALL}
    items = list(transaction.get_transaction_packages())
    targets = set()
    incoming_boot_kernels = set()
    rebuild = any(h.startswith("plymouth-") for h in hooks)
    for item in items:
        if item.get_action() not in inbound:
            continue
        package = item.get_package()
        rebuild |= any(part in package.get_name() for part in ("dkms", "akmod", "kmod", "dracut"))
        targets.update(kernel_unames(package))
        if package.get_name() in {"kernel", "kernel-core"}:
            incoming_boot_kernels.update(kernel_unames(package))
    # These must build successfully, including a reinstalled/updated module
    # package for an existing kernel. Never excuse a missing new dependency.
    required = set(targets)
    preserved = []
    if rebuild:
        root = Path(base.get_config().get_installroot_option().get_value())
        retained = installed_boot_kernels(root)
        installed = rpm_api.PackageQuery(base)
        installed.filter_installed()
        installed_versions = set()
        for package in installed:
            installed_versions.update(kernel_unames(package))
        for kernel in sorted(installed_versions - retained - targets):
            LOG.info("Skipping development files for leftover kernel %s: no installed boot image.", kernel)
        targets.update(retained)
        running = os.uname().release
        if not incoming_boot_kernels:
            # finalize() selects the running kernel when no new kernel is
            # installed. In a chroot it may not be one of the target's kernels;
            # keep all targets mandatory when we cannot identify the next boot.
            required.update({running} if running in retained else retained)
    # DKMS and akmods don't build for EAC kernels (see eac_kernel()), so they
    # need no development files, and lacking them never marks them preserved.
    for kernel in sorted(k for k in targets if eac_kernel(k)):
        LOG.info("Not requesting development files for Easy Anti-Cheat kernel %s: it only loads Nobara-signed modules.", kernel)
    targets = {k for k in targets if not eac_kernel(k)}
    required = {k for k in required if not eac_kernel(k)}
    for kernel in sorted(targets):
        spec = "kernel-devel-uname-r = " + kernel
        providers = rpm_api.PackageQuery(base)
        providers.filter_provides([spec])
        if providers.empty():
            if kernel not in required:
                LOG.warning("Preserving existing modules and boot files for retained kernel %s: matching development files are unavailable. This kernel will not be selected for the updated system.", kernel)
                preserved.append(kernel)
                continue
            message = f"Matching kernel development files are unavailable: {spec}. Check the enabled kernel repository and its excludes."
            raise UpdateError(message)
        goal.add_install(spec, settings)
    if targets:
        transaction = goal.resolve()
        check_resolution(transaction, origins)
    return transaction, preserved


def replay_action(item) -> str:
    """DNF's same-EVR architecture replacement is not a replayable reinstall.

    The solver/RPM transaction accepts it, but replay's reinstall job requires
    the destination architecture to be installed already. Use an explicit
    install of the exact selected RPM and keep the solver's replaced packages.
    """
    action = trans.transaction_item_action_to_string(item.get_action())
    if action != "Reinstall":
        return action
    package = item.get_package()
    replaced = item.get_replaces()
    if (not any(old.get_nevra() == package.get_nevra() for old in replaced)
            and any(old.get_name() == package.get_name() and old.get_evr() == package.get_evr()
                    and old.get_arch() != package.get_arch() for old in replaced)):
        return "Install"
    return action


def store_transaction(transaction, incoming: list, job: Path) -> None:
    # The 5.4 Python bindings do not wrap std::filesystem::path. Use the
    # native serializer's defaults and attach local paths in its replay
    # format; Group/Environment.serialize accept ordinary strings.
    serialized = json.loads(transaction.serialize())
    actions = {item.get_package().get_nevra(): replay_action(item)
               for item in transaction.get_transaction_packages()
               if item.get_action() == trans.TransactionItemAction_REINSTALL}
    payloads = {p.get_nevra(): Path(p.get_location()).name for p in incoming}
    for item in serialized.get("rpms", []):
        if item["action"] == "Reinstall":
            item["action"] = actions[item["nevra"]]
        if item["action"] in {"Install", "Upgrade", "Downgrade", "Reinstall"}:
            filename = payloads[item["nevra"]]
            relative = "packages/" + filename
            if not (job / relative).is_file():
                raise UpdateError(f"A prepared package is missing: {relative}")
            item["package_path"] = relative
    for kind, items, getter, id_getter in (
        ("groups", transaction.get_transaction_groups(), "get_group", "get_groupid"),
        ("environments", transaction.get_transaction_environments(), "get_environment", "get_environmentid"),
    ):
        definitions = {getattr(getattr(item, getter)(), id_getter)(): getattr(item, getter)() for item in items}
        for item in serialized.get(kind, []):
            identifier = item["id"]
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+", identifier):
                raise UpdateError(f"Unsupported comps identifier: {identifier}")
            relative = f"comps/{kind}/{identifier}.xml"
            path = job / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            definitions[identifier].serialize(str(path))
            item["group_path" if kind == "groups" else "environment_path"] = relative
    (job / "transaction.json").write_text(json.dumps(serialized, indent=2) + "\n")


def prepare_early_transaction(job: Path, names: tuple[str, ...]) -> dict:
    """Resolve only the installed updater/helpers, preserving normal safeguards.

    Do not run migrations, kernel retention, release synchronization, or boot
    space estimates here: the updated helper must be present before those.
    """
    base = configure_base(job, os_release())
    origins = []
    try:
        origins = collect_package_origins(base)
        installed = {p["name"] for p in installed_inventory(base)}
        targets = [name for name in names if name in installed]
        if not targets:
            return dict(empty=True, package_origins=origins)
        settings = base_api.GoalJobSettings()
        settings.set_best(True)
        settings.set_skip_broken(False)
        settings.set_skip_unavailable(False)
        base.get_config().get_install_weak_deps_option().set(False)
        goal = base_api.Goal(base)
        for name in targets:
            goal.add_upgrade(name, settings)
        transaction = goal.resolve()
        check_resolution(transaction, origins)
        if transaction.empty():
            return dict(empty=True, package_origins=origins)
        records, incoming = [], []
        for item in transaction.get_transaction_packages():
            package = item.get_package()
            action = replay_action(item)
            records.append(dict(name=package.get_name(), arch=package.get_arch(),
                                nevra=package.get_full_nevra(), action=action))
            if action in {"Install", "Upgrade", "Reinstall"}:
                incoming.append(package)
            elif action not in {"Replaced", "Reason Change"}:
                raise UpdateError("The early updater/helper upgrade would remove or downgrade "
                                  + package.get_full_nevra() + ". Repair this dependency conflict before updating.")
        validate_removals(records, set())
        for record in records:
            LOG.info("Early upgrade: %s %s", record["action"], record["nevra"])
        (job / "packages").mkdir(exist_ok=True)
        progress = PackageProgress(job.name, records, stage="early")
        progress.plan()
        callback = DownloadProgress(progress)
        base.set_download_callbacks(repo_api.DownloadCallbacksUniquePtr(callback))
        transaction.download()
        if not transaction.check_gpg_signatures():
            raise UpdateError("Early upgrade package signature verification failed:\n"
                              + "\n".join(transaction.get_gpg_signature_problems()))
        store_transaction(transaction, incoming, job)
        atomic_json(job / "progress.json", dict(packages=records, stage="early"))
        return dict(empty=False, package_origins=origins)
    except UpdateError as error:
        raise annotate_failure(error, origins) from error
    finally:
        base.unlock_system_repo()


REUSABLE_PACKAGES = "reusable-packages"


def reusable_packages(job: Path) -> Path:
    """Downloads kept from failed preparations, beside the jobs directory."""
    return job.parent.parent / REUSABLE_PACKAGES


def keep_downloads(job: Path) -> None:
    """Keep a failed preparation's RPMs for the next one (nobara-core-packages#168).

    They are not trusted: libdnf verifies every file in the download
    directory against repository checksums and fetches it again if it does
    not match, and signatures are checked after the download as usual.
    """
    source = job / "packages"
    if not source.is_dir() or source.is_symlink():
        return
    destination = reusable_packages(job)
    if destination.is_symlink():
        raise UpdateError("Refusing to keep downloads in a symlinked directory.")
    destination.mkdir(mode=0o700, exist_ok=True)
    for path in source.glob("*.rpm"):
        if path.is_file() and not path.is_symlink():
            os.replace(path, destination / path.name)
    os.utime(destination)


def reuse_downloads(job: Path, incoming) -> int:
    """Move kept RPMs into this job; return the bytes they likely save."""
    source = reusable_packages(job)
    destination = job / "packages"
    destination.mkdir(exist_ok=True)
    if not source.is_dir() or source.is_symlink():
        return 0
    sizes = {Path(p.get_location()).name: p.get_download_size() for p in incoming}
    present = 0
    for path in source.glob("*.rpm"):
        if path.name in sizes and path.is_file() and not path.is_symlink():
            os.replace(path, destination / path.name)
            present += sizes[path.name] if (destination / path.name).stat().st_size == sizes[path.name] else 0
    shutil.rmtree(source)
    if present:
        LOG.info("Reusing %.1f MiB downloaded by an earlier attempt; libdnf verifies them before use.", present / 1024**2)
    return present


def offline_certain(records, *, allow_live: bool, current: str, release: str, hooks) -> bool:
    """Whether the transaction needs a restart, judged before its payload exists."""
    return not allow_live or release != current or bool(hooks) or changes_kernel(records)


def prepare_transaction(job: Path, *, allow_live: bool = True, packages: list[str] | None = None,
                        precheck=None) -> dict:
    """precheck(boot_space, inbound) runs before downloading when the update is certainly offline."""
    current = os_release()
    base = configure_base(job, current)
    release = target_release(base, current)
    if release != current:
        base.unlock_system_repo()
        del base
        base = configure_base(job, release)
        if target_release(base, current) != release:
            raise UpdateError("The repository release changed during preparation. Try again.")
    origins = []
    try:
        origins = collect_package_origins(base)
        health = PackageHealth(base)
        inventory = installed_inventory(base)
        try:
            nvidia_closed = "MODULE_VARIANT=kernel\n" in Path("/etc/nvidia/kernel.conf").read_text()
        except OSError:
            nvidia_closed = False
        installroot = Path(base.get_config().get_installroot_option().get_value())
        migrations = plan_migrations(inventory, product=machine_product(), nvidia_closed=nvidia_closed,
                                     login_migrated=plasma_login_migrated(installroot),
                                     rsyslog_removed=rsyslog_removed(installroot))
        keep_rsyslog(migrations, rsyslog_dependents(base))
        add_dnf_inhibitor_migration(base, migrations)
        if getattr(base, "nobara_enable_media", False):
            migrations.hooks.append("enable-media-repository")
        if getattr(base, "nobara_migrate_media", False):
            migrations.hooks.append("migrate-media-repository")
        # Retire only known old ROCm packages whose exact names disappeared.
        # Surviving names are distro-synced instead of removed/reinstalled.
        from .update_migrations import OLD_ROCM
        for installed in inventory:
            if installed.get("repo") != "nobara-rocm-official" or installed["name"] not in OLD_ROCM:
                continue
            available = rpm_api.PackageQuery(base)
            available.filter_available()
            available.filter_name([installed["name"]])
            available.filter_arch([installed["arch"]])
            if available.empty():
                migrations.remove.add(f'{installed["name"]}.{installed["arch"]}')
        # A rename whose replacement no repository offers stays as it is.
        from .update_migrations import RENAMED
        for old_name, new_name in RENAMED.items():
            if new_name not in migrations.install:
                continue
            available = rpm_api.PackageQuery(base)
            available.filter_available()
            available.filter_name([new_name])
            if available.empty():
                LOG.info("Keeping %s: its replacement %s is not available.", old_name, new_name)
                migrations.install.discard(new_name)
                migrations.remove.discard(old_name)
        module_builders = any(p["name"] in {"dkms", "akmods"} or p["name"].startswith(("dkms-", "akmod-")) for p in inventory)
        # Standard installs read the Plymouth configuration themselves.
        theme = None
        if is_htpc({p["name"] for p in inventory}):
            theme = subprocess.run(["plymouth-set-default-theme"], capture_output=True, text=True, check=True).stdout.strip()
        plymouth_repairs = add_plymouth_migration(
            migrations, inventory, current_theme=theme, root=Path(base.get_config().get_installroot_option().get_value()))
        settings = base_api.GoalJobSettings()
        settings.set_best(True)
        settings.set_skip_broken(False)
        settings.set_skip_unavailable(False)
        settings.set_clean_requirements_on_remove(False)
        goal = base_api.Goal(base)
        if packages and release == current:
            for name in packages:
                goal.add_rpm_distro_sync(name, settings)
        else:
            if packages:
                LOG.info("Upgrading Nobara %s to %s requires a complete system update; including all required release packages.", current, release)
            goal.add_rpm_distro_sync(settings)
        native_arch(migrations)
        for spec in sorted(migrations.remove):
            goal.add_remove(spec, settings)
        for spec in sorted(migrations.install):
            goal.add_install(spec, settings)
        # Installed group members are already covered by distro-sync. Nobara
        # mirrors Fedora comps unchanged; upgrading those definitions would
        # add Fedora defaults (e.g. plasma-setup) that conflict with Nobara's
        # desktop. New required Nobara packages belong in explicit migrations.
        transaction = goal.resolve()
        transaction = retire_stale_eac_kmods(base, goal, transaction, settings, origins, migrations)
        check_resolution(transaction, origins)
        # Before anything else reads the hooks (kernel development packages,
        # boot space, execution mode): the new theme must actually arrive.
        settle_nobara_theme(migrations, inbound_packages(transaction),
                            root=Path(base.get_config().get_installroot_option().get_value()))
        transaction = repair_plymouth_packages(goal, transaction, settings, plymouth_repairs, origins)
        transaction = resolve_obsolete_cleanup(base, goal, transaction, settings, origins, migrations)
        transaction, retired_kmods = repair_orphaned_kmods(base, goal, transaction, settings, origins, migrations)
        _, projected = projected_packages(base, transaction)
        requirements = health.repair_requirements(transaction, projected)
        if requirements:
            for requirement in sorted(requirements):
                goal.add_provide_install(requirement, settings)
            transaction = goal.resolve()
            try:
                check_resolution(transaction, origins)
            except UpdateError as error:
                raise annotate_failure(UpdateError("Cannot repair missing dependencies of these installed packages:\n- "
                    + "\n- ".join(health.repair_packages) + "\n\n" + str(error)), origins) from error
            transaction = resolve_obsolete_cleanup(base, goal, transaction, settings, origins, migrations)
        # Inspect the resolved dependency repairs too: they can introduce a
        # kernel or module builder which was not in the initial transaction.
        module_builders |= any(item.get_package().get_name() in {"dkms", "akmods"}
                               or item.get_package().get_name().startswith(("dkms-", "akmod-"))
                               for item in transaction.get_transaction_packages())
        preserved_kernels = []
        if module_builders:
            transaction, preserved_kernels = add_kernel_development(
                base, goal, transaction, settings, migrations.hooks, origins)
            transaction = resolve_obsolete_cleanup(base, goal, transaction, settings, origins, migrations)
        validate_kmod_cleanup(base, transaction, retired_kmods)
        allow_architecture_cleanup(base, transaction, migrations)
        records = []
        footprints = []
        incoming = []
        incoming_footprints = []
        # Installed names that an incoming package replaces under another name
        # through Obsoletes, e.g. identity-kde by identity-basic.
        replaced_by = {}
        for item in transaction.get_transaction_packages():
            package = item.get_package()
            action = replay_action(item)
            records.append(dict(name=package.get_name(), arch=package.get_arch(), nevra=package.get_full_nevra(), action=action))
            footprints.append(dict(name=package.get_name(), action=action, files=list(package.get_files())))
            if action in {"Install", "Upgrade", "Downgrade", "Reinstall"}:
                incoming.append(package)
                incoming_footprints.append(footprints[-1])
                for old in item.get_replaces():
                    if old.get_name() != package.get_name():
                        replaced_by[old.get_name()] = package.get_version()
        validate_removals(records, migrations.remove)
        if changes_kernel(records) or preserved_kernels:
            check_selection_support()
        if release != current:
            replacement_versions = replaced_by | {p.get_name(): p.get_version() for p in incoming}
            for installed in inventory:
                name = installed["name"]
                if name == "nobara-release-common" or name.startswith("nobara-release-identity-"):
                    if replacement_versions.get(name, installed["version"]) != release:
                        message = f"The release identity package {name} is not ready for Nobara {release}."
                        implicated = [p for p in origins if p["name"] == name]
                        raise PackageOriginError(message, implicated) if implicated else UpdateError(message)
        for record in records:
            LOG.info("%s %s", record["action"], record["nevra"])
        if transaction.empty() and not migrations.hooks:
            PackageProgress(job.name, []).plan()
            health.validate(transaction, [])
            return {"empty": True, "source_release": current, "target_release": release,
                    "package_origins": origins}
        if offline_certain(records, allow_live=allow_live, current=current, release=release, hooks=migrations.hooks):
            # Fail on what does not depend on the payload before downloading
            # it: /boot space, swapfiles, rollback policy (#168). The exact
            # checks still run after the download.
            early_boot_space = boot_space_requirements(records, migrations.hooks)
            inbound = [(p["name"], p["nevra"]) for p in records if p["action"] in INBOUND]
            for path, required in early_boot_space.items():
                require_space(Path(path), required, incoming=inbound if path == "/boot" else None)
            if precheck:
                precheck(early_boot_space, inbound)
        download_size = sum(p.get_download_size() for p in incoming)
        download_size -= reuse_downloads(job, incoming)
        install_size = sum(p.get_install_size() for p in incoming)
        # Reserve enough for unpacking and retained boot images; do not rely
        # solely on the final net size reported by the solver.
        require_space(job, download_size + 512 * 1024**2)
        require_space(Path("/"), install_size + 512 * 1024**2 + (download_size if job.stat().st_dev == Path("/").stat().st_dev else 0))
        progress = PackageProgress(job.name, records)
        progress.plan()
        callback = DownloadProgress(progress)
        callback_ptr = repo_api.DownloadCallbacksUniquePtr(callback)
        base.set_download_callbacks(callback_ptr)
        LOG.info("Downloading the complete transaction before changing installed packages…")
        transaction.download()
        # Kept RPMs this transaction no longer needs are not part of the payload
        wanted = {Path(p.get_location()).name for p in incoming}
        for path in (job / "packages").iterdir():
            if path.name not in wanted and path.is_file() and not path.is_symlink():
                path.unlink()
        if not transaction.check_gpg_signatures():
            raise UpdateError("Package signature verification failed:\n" + "\n".join(transaction.get_gpg_signature_problems()))
        health.validate(transaction, [job / "packages" / Path(p.get_location()).name for p in incoming])
        # Classify signed payload contents, even if a repository supplies
        # incomplete filelists. Outgoing inventories come from the RPM DB.
        for package, footprint in zip(incoming, incoming_footprints):
            payload = job / "packages" / Path(package.get_location()).name
            footprint["files"] = subprocess.run(
                ["rpm", "-qp", "--qf", "[%{FILENAMES}\\n]", str(payload)],
                check=True, capture_output=True, text=True).stdout.splitlines()
            required = BGRT_FILES.get(package.get_name())
            if required and required not in footprint["files"] and any(h.startswith("plymouth-") for h in migrations.hooks):
                raise UpdateError(f"The prepared {package.get_name()} package is missing required Plymouth file {required}.")
        execution = execution_policy(footprints, current, release, migrations.hooks)
        if health.repair_packages:
            execution = {"mode": "offline", "reasons": [*execution["reasons"], "Repairing installed package dependencies"]}
        if not allow_live:
            execution = {"mode": "offline", "reasons": ["Administrator requires offline installation"]}
        boot_space = {}
        if execution["mode"] == "offline":
            boot_space = boot_space_requirements(records, migrations.hooks)
            inbound = [(p["name"], p["nevra"]) for p in records if p["action"] in INBOUND]
            for path, required in boot_space.items():
                # Only /boot itself can be freed by retiring kernels early.
                require_space(Path(path), required, incoming=inbound if path == "/boot" else None)
            LOG.info("%s", format_restart_reasons(execution["reasons"]))
        else:
            LOG.info("This transaction contains application updates eligible for installation now.")
        result = transaction.test()
        if result != base_api.Transaction.TransactionRunResult_SUCCESS:
            details = [base_api.Transaction.transaction_result_to_string(result)]
            details.extend(transaction.get_transaction_problems())
            details.extend(str(message) for message in transaction.get_rpm_messages())
            raise UpdateError("Transaction validation failed:\n" + "\n".join(details))
        (job / "comps").mkdir(exist_ok=True)
        store_transaction(transaction, incoming, job)
        atomic_json(job / "progress.json", dict(packages=records, stage="main"))
        # Serialize only after testing; every inbound package must actually
        # exist in the durable destination, outside the evictable DNF cache.
        serialized = json.loads((job / "transaction.json").read_text())
        for item in serialized.get("rpms", []):
            if "package_path" in item and not (job / item["package_path"]).is_file():
                raise UpdateError(f"A prepared package is missing: {item['package_path']}")
        manifest = {str(p.relative_to(job)): file_digest(p) for directory in (job / "packages", job / "comps") for p in directory.rglob("*") if p.is_file()}
        manifest["transaction.json"] = file_digest(job / "transaction.json")
        return dict(empty=False, source_release=current, target_release=release, fingerprint=rpm_fingerprint(),
                    execution=execution, boot_space=boot_space, package_origins=origins, preserved_kernels=preserved_kernels,
                    files=manifest, packages=records, migrations=migrations.as_dict())
    except UpdateError as error:
        raise annotate_failure(error, origins)
    finally:
        base.unlock_system_repo()
