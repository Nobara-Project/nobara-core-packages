"""A rollback's failed root leaves its kernels on the shared /boot (#164)."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_boot as boot
from nobara_updater.update_state import UpdateError, write_state

JOB = "a" * 32
MACHINE = "b" * 32
RUNNING = "7.3.4-200.nobara.fc44.x86_64"


def entry(version):
    return f"title Nobara\nversion {version}\nlinux /vmlinuz-{version}\ninitrd /initramfs-{version}.img\noptions root=UUID=x\n"


class RetireAbandonedKernelsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.boot = self.root / "boot"
        self.modules = self.root / "modules"
        (self.boot / "loader/entries").mkdir(parents=True)
        self.archive = self.boot / "nobara-updater" / JOB / "disabled-entries"
        self.archive.mkdir(parents=True)
        self.modules.mkdir()
        (self.modules / RUNNING / "kernel").mkdir(parents=True)
        (self.boot / "loader/entries" / f"{MACHINE}-{RUNNING}.conf").write_text(entry(RUNNING))
        self.installed = set()
        self.removed = []
        self.addCleanup(patch.stopall)
        patch.object(boot, "BOOT", self.boot).start()
        patch.object(boot, "MODULES", self.modules).start()
        patch.object(boot.os, "uname", return_value=Mock(release=RUNNING)).start()
        patch.object(boot.subprocess, "run", side_effect=self.rpm).start()
        patch.object(boot, "output", side_effect=self.kernel_install).start()

    def rpm(self, command, **_kwargs):
        self.assertEqual(command[:3], ["rpm", "-q", "--whatprovides"])
        version = command[3].removeprefix("kernel-uname-r = ")
        return subprocess.CompletedProcess(command, 0 if version in self.installed else 1)

    def kernel_install(self, command):
        self.assertEqual(command[:2], ["kernel-install", "remove"])
        self.removed.append(command[2])
        return ""

    def disabled(self, version):
        (self.archive / f"{MACHINE}-{version}.conf").write_text(entry(version))

    def test_failed_roots_kernels_are_removed(self):
        # Kernels from three failed attempts, as in the report
        failed = ["7.3.4-201.nobara.fc44.x86_64", "7.3.4-201.eac.nobara.fc44.x86_64", "7.3.4-202.nobara.fc44.x86_64"]
        for version in failed:
            self.disabled(version)
        self.assertEqual(boot.retire_abandoned_kernels(JOB), sorted(failed))
        self.assertEqual(self.removed, sorted(failed))

    def test_versions_read_before_cleanup_still_retire_after_it_removed_the_archive(self):
        failed = ["7.3.10-200.eac.nobara.fc44.x86_64", "7.3.10-200.nobara.fc44.x86_64"]
        for version in failed:
            self.disabled(version)
            (self.boot / f"vmlinuz-{version}").write_text("k")
            (self.boot / f"initramfs-{version}.img").write_text("i")
        versions = boot.abandoned_kernel_versions(JOB)
        self.assertEqual(versions, failed)
        # prune_recovery removes /boot/nobara-updater/<job> with the archive
        shutil.rmtree(self.boot / "nobara-updater" / JOB)
        self.assertEqual(boot.retire_abandoned_kernels(JOB), [])
        self.assertEqual(boot.retire_abandoned_kernels(JOB, versions), failed)
        self.assertEqual(self.removed, failed)
        # Generated images go even if kernel-install leaves them
        self.assertFalse(any(self.boot.glob("initramfs-7.3.10-*")))

    def test_unreachable_kernels_left_by_an_earlier_rollback_are_found(self):
        orphan = "7.3.10-200.nobara.fc44.x86_64"
        kept = {"entry": "7.3.3-200.nobara.fc44.x86_64", "modules": "7.3.2-200.nobara.fc44.x86_64",
                "package": "7.3.1-200.nobara.fc44.x86_64"}
        for version in (orphan, RUNNING, *kept.values(), "0-rescue-" + MACHINE):
            (self.boot / f"vmlinuz-{version}").write_text("k")
        (self.boot / "vmlinuz-link").symlink_to(self.boot / f"vmlinuz-{orphan}")
        (self.boot / "loader/entries" / f"{MACHINE}-{kept['entry']}.conf").write_text(entry(kept["entry"]))
        (self.modules / kept["modules"]).mkdir()
        self.installed.add(kept["package"])
        self.assertEqual(boot.retire_unreachable_kernels(), [orphan])
        self.assertEqual(self.removed, [orphan])

    def test_kernels_this_root_still_uses_are_kept(self):
        kept = {"booted": RUNNING, "entry": "7.3.3-200.nobara.fc44.x86_64",
                "modules": "7.3.2-200.nobara.fc44.x86_64", "package": "7.3.1-200.nobara.fc44.x86_64"}
        for version in kept.values():
            self.disabled(version)
        (self.boot / "loader/entries" / f"{MACHINE}-{kept['entry']}.conf").write_text(entry(kept["entry"]))
        # Even a partial module tree (DKMS leftovers) keeps the kernel
        (self.modules / kept["modules"] / "extra").mkdir(parents=True)
        self.installed.add(kept["package"])
        self.assertEqual(boot.retire_abandoned_kernels(JOB), [])
        self.assertEqual(self.removed, [])

    def test_only_this_jobs_disabled_entries_are_considered(self):
        other = self.boot / "nobara-updater" / ("c" * 32) / "disabled-entries"
        other.mkdir(parents=True)
        (other / f"{MACHINE}-7.3.4-201.nobara.fc44.x86_64.conf").write_text(entry("7.3.4-201.nobara.fc44.x86_64"))
        self.assertEqual(boot.retire_abandoned_kernels(JOB), [])
        self.assertEqual(self.removed, [])

    def test_missing_archive_unsafe_names_and_symlinks_are_ignored(self):
        self.assertEqual(boot.retire_abandoned_kernels("d" * 32), [])
        (self.archive / "bad.conf").write_text(entry("../../etc"))
        (self.archive / "two.conf").write_text(entry("1") + "version 2\n")
        (self.archive / "link.conf").symlink_to(self.boot / "loader/entries" / f"{MACHINE}-{RUNNING}.conf")
        self.assertEqual(boot.retire_abandoned_kernels(JOB), [])
        self.assertEqual(self.removed, [])
        with self.assertRaises(UpdateError):
            boot.retire_abandoned_kernels("../" + JOB)

    def test_symlinked_archive_is_refused(self):
        target = self.root / "elsewhere"
        target.mkdir()
        (target / f"{MACHINE}-7.3.4-201.nobara.fc44.x86_64.conf").write_text(entry("7.3.4-201.nobara.fc44.x86_64"))
        job = "e" * 32
        (self.boot / "nobara-updater" / job).mkdir()
        (self.boot / "nobara-updater" / job / "disabled-entries").symlink_to(target)
        self.assertEqual(boot.retire_abandoned_kernels(job), [])
        self.assertEqual(self.removed, [])


class RecoveredCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        for name in ("maintain_btrfs_root", "publish_recovery", "resolve_notice", "prune_recovery", "prune_payloads",
                     "cleanup_boot_archives", "cleanup_kernel_retention", "refresh_rescue"):
            patch.object(backend, name, return_value=True).start()

    def cleanup(self, status):
        state = dict(job=JOB, started=False, recovery={"created": True}, recovery_report=JOB)
        write_state(self.root, state, status)
        backend.cleanup_confirmed_update(self.root, dict(state, status=status))
        return backend.read_state(self.root)

    def test_rollback_cleanup_retires_the_failed_roots_kernels_after_pruning_it(self):
        # The disabled entries are read and saved before prune_recovery, which
        # removes them with /boot/nobara-updater/<job>.
        calls = []
        failed = ["7.3.10-200.nobara.fc44.x86_64"]
        backend.prune_recovery.side_effect = lambda *args, **kwargs: calls.append("prune")
        with patch.object(backend, "abandoned_kernel_versions", side_effect=lambda job: calls.append("read") or failed), \
             patch.object(backend, "retire_abandoned_kernels",
                          side_effect=lambda job, versions: calls.append((job, versions))):
            result = self.cleanup("recovered")
        self.assertTrue(result["recovery_cleanup_complete"])
        self.assertEqual(result["abandoned_kernels"], failed)
        self.assertEqual(calls, ["read", "prune", (JOB, failed)])

    def test_a_retried_cleanup_uses_the_list_saved_before_pruning(self):
        state = dict(job=JOB, started=False, recovery={"created": True}, recovery_report=JOB,
                     abandoned_kernels=["7.3.10-200.nobara.fc44.x86_64"])
        write_state(self.root, state, "recovered")
        with patch.object(backend, "abandoned_kernel_versions") as read, \
             patch.object(backend, "retire_abandoned_kernels") as retire:
            backend.cleanup_confirmed_update(self.root, dict(state, status="recovered"))
        read.assert_not_called()
        retire.assert_called_once_with(JOB, ["7.3.10-200.nobara.fc44.x86_64"])

    def test_completed_update_cleanup_leaves_kernels_alone(self):
        with patch.object(backend, "retire_abandoned_kernels") as retire:
            self.cleanup("complete")
        retire.assert_not_called()

    def test_kernel_removal_failure_does_not_block_recovery_cleanup(self):
        with patch.object(backend, "retire_abandoned_kernels", side_effect=subprocess.CalledProcessError(1, "kernel-install")):
            self.assertTrue(self.cleanup("recovered")["recovery_cleanup_complete"])


if __name__ == "__main__":
    unittest.main()
