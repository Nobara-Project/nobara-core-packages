"""Nobara keeps two standard kernels and the EAC build of the booted kernel."""
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_backend as backend, update_state as state
from nobara_updater.update_retention import (InboundKernel, boot_room_candidates, excess_kernels,
                                             inbound_kernels, kernels_to_retire, standard_kernel_limit)
import libdnf5.conf as conf_api
from unittest.mock import Mock
from nobara_updater.update_state import BootSpaceError


class Core:
    def __init__(self, uname):
        version, rest = uname.split("-", 1)
        release, self.arch = rest.rsplit(".", 1)
        self.name = "kernel-eac-core" if ".eac." in uname else "kernel-core"
        self.version, self.release = version, release

    def get_name(self): return self.name
    def get_arch(self): return self.arch
    def get_epoch(self): return "0"
    def get_version(self): return self.version
    def get_release(self): return self.release


def kernel(build, eac=False):
    return f"7.3.1-{build}.{'eac.' if eac else ''}nobara.fc44.x86_64"


def excess(builds, running):
    cores = {kernel(b, e): Core(kernel(b, e)) for b, e in builds}
    return excess_kernels(cores, running=running)


class RetentionPolicyTests(unittest.TestCase):
    def test_before_an_update_the_booted_and_previous_kernels_are_kept(self):
        builds = [(201, False), (202, False), (201, True), (202, True)]
        self.assertEqual(excess(builds, kernel(202)), {kernel(201, True)})

    def test_after_booting_the_new_kernel_it_replaces_the_oldest(self):
        builds = [(201, False), (202, False), (203, False), (202, True), (203, True)]
        self.assertEqual(excess(builds, kernel(203)), {kernel(201), kernel(202, True)})

    def test_eac_follows_the_booted_kernel_until_the_new_kernel_boots(self):
        # A newer EAC kernel waiting for its first boot is not yet the one kept.
        builds = [(201, False), (202, False), (203, False), (202, True), (203, True)]
        self.assertEqual(excess(builds, kernel(202)), {kernel(201), kernel(203, True)})

    def test_booted_eac_kernel_is_kept_and_counts_as_the_eac_kernel(self):
        builds = [(201, False), (202, False), (201, True), (202, True)]
        self.assertEqual(excess(builds, kernel(202, True)), {kernel(201, True)})

    def test_without_a_matching_eac_build_the_newest_eac_kernel_is_kept(self):
        builds = [(202, False), (203, False), (200, True), (201, True)]
        self.assertEqual(excess(builds, kernel(203)), {kernel(200, True)})

    def test_an_older_booted_kernel_is_kept_beside_the_two_newest(self):
        builds = [(200, False), (201, False), (202, False), (203, False)]
        self.assertEqual(excess(builds, kernel(200)), {kernel(201)})


def inbound(*builds):
    return inbound_kernels([("kernel-eac-core" if eac else "kernel-core",
                             ("kernel-eac-core-0:" if eac else "kernel-core-0:") + kernel(b, eac))
                            for b, eac in builds])


class ConfiguredLimitTests(unittest.TestCase):
    """nobara-core-packages#166: an installonly_limit the administrator set is honored."""

    @staticmethod
    def config(value, priority):
        option = Mock(get_value=Mock(return_value=value), get_priority=Mock(return_value=priority))
        return Mock(get_installonly_limit_option=Mock(return_value=option))

    def test_dnf_builtin_default_keeps_nobaras_two_standard_kernels(self):
        self.assertEqual(standard_kernel_limit(self.config(3, conf_api.Option.Priority_DEFAULT)), 2)

    def test_configured_limit_replaces_the_standard_kernel_count(self):
        for priority in (conf_api.Option.Priority_MAINCONFIG, conf_api.Option.Priority_AUTOMATICCONFIG):
            self.assertEqual(standard_kernel_limit(self.config(5, priority)), 5)

    def test_configured_limit_keeps_that_many_standard_kernels_and_one_eac(self):
        builds = [(b, False) for b in range(201, 207)] + [(205, True), (206, True)]
        cores = {kernel(b, e): Core(kernel(b, e)) for b, e in builds}
        self.assertEqual(excess_kernels(cores, running=kernel(206), limit=5), {kernel(201), kernel(205, True)})

    def test_boot_room_candidates_respect_the_configured_limit(self):
        cores = {kernel(b): Core(kernel(b)) for b in (201, 202, 203)}
        incoming = {kernel(204): Core(kernel(204))}
        self.assertEqual(boot_room_candidates(cores, incoming, running=kernel(203), limit=5), [])
        self.assertEqual(boot_room_candidates(cores, incoming, running=kernel(203), limit=2), [kernel(201), kernel(202)])


class ConfirmedBootRetentionTests(unittest.TestCase):
    """nobara-core-packages#166: a kernel installed after the update survives reboots."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        for name in ("maintain_btrfs_root", "cleanup_boot_archives", "refresh_rescue"):
            patch.object(backend, name, return_value=True).start()
        self.allowed = patch.object(backend, "kernel_cleanup_allowed", return_value=True).start()
        self.prune = patch.object(backend, "prune_kernel_packages").start()
        self.state = dict(job="a" * 32, started=True, recovery_cleanup_complete=True)
        state.write_state(self.root, self.state, "complete")

    def boot(self):
        backend.cleanup_confirmed_update(self.root, state.read_state(self.root))

    def test_retention_runs_on_the_first_confirmed_boot_only(self):
        for _ in range(3):
            self.boot()
        self.prune.assert_called_once()
        self.assertTrue(state.read_state(self.root)["kernel_retention_done"])

    def test_deferred_or_failed_retention_is_retried_on_a_later_boot(self):
        self.allowed.return_value = False
        self.boot()
        self.allowed.return_value = True
        self.prune.side_effect = backend.UpdateError("Another package manager is running")
        self.boot()
        self.assertNotIn("kernel_retention_done", state.read_state(self.root))
        self.prune.side_effect = None
        self.boot()
        self.assertEqual(self.prune.call_count, 2)
        self.assertTrue(state.read_state(self.root)["kernel_retention_done"])


class BootRoomTests(unittest.TestCase):
    def candidates(self, builds, incoming, running):
        cores = {kernel(b, e): Core(kernel(b, e)) for b, e in builds}
        return boot_room_candidates(cores, inbound(*incoming), running=running)

    def test_inbound_nevras_name_their_kernel_versions(self):
        self.assertEqual(set(inbound((204, False), (204, True))), {kernel(204), kernel(204, True)})
        self.assertEqual(inbound_kernels([("kernel-modules", "kernel-modules-0:" + kernel(204))]), {})

    def test_replaced_standard_kernel_goes_before_the_eac_kernel(self):
        builds = [(200, False), (203, False), (203, True)]
        self.assertEqual(self.candidates(builds, [(204, False), (204, True)], kernel(203)),
                         [kernel(200), kernel(203, True)])

    def test_booted_eac_kernel_is_never_retired(self):
        builds = [(201, False), (202, False), (202, True)]
        self.assertEqual(self.candidates(builds, [(203, False), (203, True)], kernel(202, True)), [kernel(201)])

    def test_without_inbound_kernels_nothing_is_replaced(self):
        builds = [(202, False), (203, False), (203, True)]
        self.assertEqual(self.candidates(builds, [], kernel(203)), [])

    def test_only_as_many_kernels_as_the_shortfall_needs_are_retired(self):
        with tempfile.TemporaryDirectory() as directory:
            boot = Path(directory)
            for build in (200, 201):
                (boot / f"vmlinuz-{kernel(build)}").write_bytes(b"x" * 4096)
                (boot / f"initramfs-{kernel(build)}.img").write_bytes(b"x" * 8192)
            names = [kernel(200), kernel(201)]
            self.assertEqual(kernels_to_retire(names, 10000, boot), [kernel(200)])
            self.assertEqual(kernels_to_retire(names, 20000, boot), names)
            self.assertEqual(kernels_to_retire(names, 10 ** 9, boot), [])


class PreparationCleanupTests(unittest.TestCase):
    def setUp(self):
        self.prune = patch.object(backend, "prune_kernel_packages").start()
        patch.object(backend, "grub_environment", return_value={}).start()
        patch.object(Path, "exists", return_value=False).start()
        patch.object(Path, "is_symlink", return_value=False).start()
        self.addCleanup(patch.stopall)

    def test_idle_and_unstarted_failed_preparations_are_cleaned_up_first(self):
        backend.cleanup_kernel_retention({"status": "idle"})
        backend.cleanup_kernel_retention({"status": "failed", "started": False, "job": "a" * 32})
        self.assertEqual(self.prune.call_count, 2)

    def test_failed_installations_are_left_for_repair(self):
        backend.cleanup_kernel_retention({"status": "failed", "started": True, "job": "a" * 32})
        self.prune.assert_not_called()

    def test_prepare_runs_cleanup_before_planning(self):
        events = []
        self.prune.side_effect = lambda **kw: events.append("cleanup")
        with tempfile.TemporaryDirectory() as root, \
             patch.object(backend, "maintain_btrfs_root", return_value=True), \
             patch.object(backend, "check_installed_system"), \
             patch.object(backend, "policy", return_value={"prepare_attempts": 1, "live_updates": True,
                                                           "require_recovery": False,
                                                           "require_offline_recovery": False}), \
             patch("nobara_updater.update_plan.prepare_transaction",
                   side_effect=lambda *a, **kw: events.append("plan") or {"empty": True}):
            backend.prepare(Path(root))
            self.assertEqual(state.read_state(Path(root))["status"], "unchanged")
        self.assertEqual(events, ["cleanup", "plan"])

    def prepare_with_shortfall(self, freed):
        events = []
        error = BootSpaceError("Not enough space on /boot", shortfall=1, incoming=[("kernel-core", "k")])

        def plan(*args, **kwargs):
            events.append("plan")
            if events.count("plan") == 1:
                raise error
            return {"empty": True}

        with tempfile.TemporaryDirectory() as root, \
             patch.object(backend, "maintain_btrfs_root", return_value=True), \
             patch.object(backend, "check_installed_system"), \
             patch.object(backend, "free_boot_space", side_effect=lambda *a: events.append("room") or freed), \
             patch.object(backend, "retire_unreachable_kernels", return_value=[]), \
             patch.object(backend, "policy", return_value={"prepare_attempts": 1, "live_updates": True,
                                                           "require_recovery": False,
                                                           "require_offline_recovery": False}), \
             patch("nobara_updater.update_plan.prepare_transaction", side_effect=plan):
            try:
                backend.prepare(Path(root))
            except BootSpaceError:
                events.append("failed")
            return events, state.read_state(Path(root))

    def test_a_boot_shortfall_retires_replaced_kernels_and_plans_again(self):
        events, result = self.prepare_with_shortfall(["7.3.1-201.nobara.fc44.x86_64"])
        self.assertEqual(events, ["plan", "room", "plan"])
        self.assertEqual(result["status"], "unchanged")

    def test_without_room_to_gain_the_shortfall_is_reported(self):
        events, result = self.prepare_with_shortfall([])
        self.assertEqual(events, ["plan", "room", "failed"])
        self.assertEqual(result["status"], "failed")


class MakeBootRoomTests(unittest.TestCase):
    """Kernels nothing can boot go before any kernel this update replaces."""
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.free = [100 * 1024**2]
        patch.object(backend.shutil, "disk_usage", side_effect=lambda path: Mock(free=self.free[0])).start()
        self.replaced = patch.object(backend, "free_boot_space", return_value=["7.3.1-201.nobara.fc44.x86_64"]).start()
        patch.object(backend, "grub_environment", return_value={}).start()
        patch.object(Path, "exists", return_value=False).start()
        patch.object(Path, "is_symlink", return_value=False).start()
        self.error = BootSpaceError("short", shortfall=200 * 1024**2, incoming=[("kernel-core", "k")])

    def unreachable(self, freed):
        def retire():
            self.free[0] += freed
            return ["7.3.10-200.nobara.fc44.x86_64"] if freed else []
        return patch.object(backend, "retire_unreachable_kernels", side_effect=retire)

    def test_unreachable_kernels_that_free_enough_spare_the_replaced_ones(self):
        with self.unreachable(240 * 1024**2):
            self.assertTrue(backend.make_boot_room({"status": "idle"}, self.error))
        self.replaced.assert_not_called()

    def test_replaced_kernels_cover_only_what_is_still_missing(self):
        with self.unreachable(120 * 1024**2):
            self.assertTrue(backend.make_boot_room({"status": "idle"}, self.error))
        self.replaced.assert_called_once_with(self.error.incoming, 80 * 1024**2)

    def test_a_recovered_system_frees_room_once_its_cleanup_is_complete(self):
        recovered = {"status": "recovered", "recovery": {"created": True}}
        with self.unreachable(240 * 1024**2) as retire:
            self.assertFalse(backend.make_boot_room(recovered, self.error))
            retire.assert_not_called()
            self.assertTrue(backend.make_boot_room(dict(recovered, recovery_cleanup_complete=True), self.error))


if __name__ == "__main__":
    unittest.main()
