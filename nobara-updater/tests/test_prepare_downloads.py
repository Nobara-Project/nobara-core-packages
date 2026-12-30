"""Fail before downloading where possible, and keep downloads across attempts (#168)."""
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_plan as plan
from nobara_updater.update_state import UpdateError, read_state, write_state

JOB = "a" * 32
NEXT = "b" * 32


def rpm(name, size):
    return Mock(get_location=Mock(return_value="Packages/" + name), get_download_size=Mock(return_value=size))


class KeptDownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.job = self.root / "jobs" / JOB
        (self.job / "packages").mkdir(parents=True)
        self.next = self.root / "jobs" / NEXT
        self.next.mkdir()

    def download(self, name, data=b"rpm"):
        (self.job / "packages").mkdir(exist_ok=True)
        (self.job / "packages" / name).write_bytes(data)

    def test_failed_attempts_rpms_seed_the_next_attempt(self):
        self.download("kernel-core.rpm", b"12345")
        self.download("mesa.rpm", b"123")
        plan.keep_downloads(self.job)
        self.assertFalse(any((self.job / "packages").iterdir()))
        saved = plan.reuse_downloads(self.next, [rpm("kernel-core.rpm", 5), rpm("mesa.rpm", 99), rpm("new.rpm", 7)])
        # Only a file of the expected size counts as saved space; libdnf still verifies each one
        self.assertEqual(saved, 5)
        self.assertEqual(sorted(p.name for p in (self.next / "packages").iterdir()), ["kernel-core.rpm", "mesa.rpm"])
        self.assertFalse(plan.reusable_packages(self.next).exists())

    def test_rpms_the_new_transaction_does_not_need_are_dropped(self):
        self.download("old-driver.rpm")
        plan.keep_downloads(self.job)
        self.assertEqual(plan.reuse_downloads(self.next, [rpm("mesa.rpm", 3)]), 0)
        self.assertFalse(any((self.next / "packages").iterdir()))
        self.assertFalse(plan.reusable_packages(self.next).exists())

    def test_symlinks_are_not_kept(self):
        (self.job / "packages" / "link.rpm").symlink_to("/etc/passwd")
        plan.keep_downloads(self.job)
        self.assertEqual(list(plan.reusable_packages(self.job).iterdir()), [])

    def test_kept_downloads_survive_preparation_but_not_other_cleanup_or_age(self):
        self.download("mesa.rpm")
        plan.keep_downloads(self.job)
        kept = plan.reusable_packages(self.job)
        backend.prune_payloads(self.root, keep_downloads=True)
        self.assertTrue((kept / "mesa.rpm").is_file())
        old = time.time() - (backend.KEPT_DOWNLOAD_DAYS + 1) * 86400
        os.utime(kept, (old, old))
        backend.prune_payloads(self.root, keep_downloads=True)
        self.assertFalse(kept.exists())
        self.download("mesa.rpm")
        plan.keep_downloads(self.job)
        backend.prune_payloads(self.root)
        self.assertFalse(kept.exists())

    def test_offline_is_certain_only_from_facts_known_before_download(self):
        kernel = [dict(name="kernel-core", action="Upgrade")]
        app = [dict(name="firefox", action="Upgrade")]
        certain = lambda records, **options: plan.offline_certain(
            records, **dict(dict(allow_live=True, current="44", release="44", hooks=[]), **options))
        self.assertTrue(certain(kernel))
        self.assertTrue(certain(app, allow_live=False))
        self.assertTrue(certain(app, release="45"))
        self.assertTrue(certain(app, hooks=["plymouth-bgrt"]))
        self.assertFalse(certain(app))


class PreparationOrderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        write_state(self.root, dict(job=JOB, started=False), "unchanged")
        self.addCleanup(patch.stopall)
        for name in ("maintain_btrfs_root", "cleanup_kernel_retention", "cleanup_boot_archives", "check_installed_system"):
            patch.object(backend, name, return_value=True).start()
        patch.object(backend, "policy", return_value=dict(require_recovery=False, require_offline_recovery=False,
                                                          prepare_attempts=1, live_updates=True)).start()
        self.replay = patch.object(backend, "replay").start()
        patch.object(backend, "probe_recovery", return_value=dict(available=True)).start()
        patch.object(backend, "ensure_recovery_bootloader").start()

    def test_swapfile_blocks_before_anything_is_downloaded(self):
        downloaded = []

        def prepare_transaction(job, *, precheck, **_options):
            precheck({"/boot": 1}, [("kernel-core", "kernel-core-7.3.4")])
            downloaded.append(job)
        with patch("nobara_updater.update_plan.prepare_transaction", side_effect=prepare_transaction), \
             patch.object(backend, "check_snapshot_swapfiles", side_effect=UpdateError("Blocked swapfile /swapfile")):
            with self.assertRaisesRegex(UpdateError, "/swapfile"):
                backend.prepare(self.root)
        self.assertEqual(downloaded, [])
        self.replay.assert_not_called()

    def test_failure_after_download_keeps_the_rpms(self):
        def prepare_transaction(job, **_options):
            (job / "packages").mkdir()
            (job / "packages" / "kernel-core.rpm").write_bytes(b"rpm")
            raise UpdateError("Not enough space on /var")
        with patch("nobara_updater.update_plan.prepare_transaction", side_effect=prepare_transaction), \
             self.assertRaises(UpdateError):
            backend.prepare(self.root)
        self.assertEqual(read_state(self.root)["status"], "failed")
        self.assertTrue((self.root / plan.REUSABLE_PACKAGES / "kernel-core.rpm").is_file())


if __name__ == "__main__":
    unittest.main()
