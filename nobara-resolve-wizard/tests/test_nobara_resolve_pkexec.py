import errno
import os
import runpy
import stat
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from unittest import mock


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "usr/libexec/nobara-resolve-pkexec"
)
SCRIPT = runpy.run_path(str(SCRIPT_PATH))
has_amd_gpu = SCRIPT["has_amd_gpu"]
required_packages = SCRIPT["required_packages"]
stage_installer = SCRIPT["stage_installer"]
calling_uid = SCRIPT["calling_uid"]
main = SCRIPT["main"]
InstallerRejected = SCRIPT["InstallerRejected"]
POLICY_PATH = (
    Path(__file__).resolve().parents[1]
    / "usr/share/polkit-1/actions/org.nobaraproject.resolvewizard.policy"
)


def add_pci_device(root: Path, name: str, vendor: str, device_class: str) -> None:
    device = root / name
    device.mkdir()
    (device / "vendor").write_text(vendor, encoding="ascii")
    (device / "class").write_text(device_class, encoding="ascii")


class AmdGpuDetectionTests(unittest.TestCase):
    def test_detects_only_amd_display_controllers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            pci_devices = Path(temporary_directory)
            add_pci_device(pci_devices, "amd-audio", "0x1002", "0x040300")
            add_pci_device(pci_devices, "nvidia-gpu", "0x10de", "0x030000")

            self.assertFalse(has_amd_gpu(pci_devices))

            add_pci_device(pci_devices, "amd-gpu", "0x1002", "0x038000")
            self.assertTrue(has_amd_gpu(pci_devices))

    def test_unavailable_or_malformed_sysfs_is_not_a_match(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            pci_devices = Path(temporary_directory)
            add_pci_device(pci_devices, "malformed", "AMD", "display")
            self.assertFalse(has_amd_gpu(pci_devices))
            self.assertFalse(has_amd_gpu(pci_devices / "missing"))


class RequiredPackageTests(unittest.TestCase):
    def test_installs_the_zlib_compatible_runtime_by_its_real_name(self) -> None:
        for amd_gpu_present in (False, True):
            packages = required_packages(amd_gpu_present)
            self.assertIn("zlib-ng-compat", packages)
            self.assertNotIn("zlib", packages)

    def test_rocm_is_installed_only_for_amd_gpus(self) -> None:
        self.assertNotIn("rocm-meta", required_packages(False))
        self.assertIn("rocm-meta", required_packages(True))

    def test_deprecated_runtime_and_wrapper_dependency_are_removed(self) -> None:
        for amd_gpu_present in (False, True):
            packages = required_packages(amd_gpu_present)
            self.assertNotIn("nobara-resolve-runtime", packages)
            self.assertNotIn("python3.11", packages)
            self.assertNotIn("python3.11-libs", packages)

    def test_installer_package_check_is_not_bypassed(self) -> None:
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertNotIn("SKIP_PACKAGE_CHECK", source)


class PolicyTests(unittest.TestCase):
    def test_every_caller_must_authenticate_as_an_administrator(self) -> None:
        defaults = ElementTree.parse(POLICY_PATH).getroot().find("action/defaults")
        self.assertEqual(
            {child.tag: child.text for child in defaults},
            {
                "allow_any": "auth_admin",
                "allow_inactive": "auth_admin",
                "allow_active": "auth_admin",
            },
        )


class InstallerFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        root = Path(temporary_directory.name)
        self.downloads = root / "downloads"
        self.staging = root / "staging"
        self.downloads.mkdir()
        self.staging.mkdir()
        self.installer = self.downloads / "DaVinci_Resolve_Linux.run"
        self.installer.write_bytes(b"original")
        self.installer.chmod(0o644)


class StageInstallerTests(InstallerFixture):
    def stage(self, source: Path, caller_uid: int | None = None) -> Path:
        uid = os.getuid() if caller_uid is None else caller_uid
        return stage_installer(str(source), uid, str(self.staging))

    def assert_rejected(self, source: Path, caller_uid: int | None = None) -> None:
        with self.assertRaises(InstallerRejected):
            self.stage(source, caller_uid)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_makes_a_private_copy_and_leaves_the_original_alone(self) -> None:
        staged = self.stage(self.installer)

        self.assertEqual(staged.name, self.installer.name)
        self.assertEqual(staged.read_bytes(), b"original")
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(staged.parent.stat().st_mode), 0o700)
        self.assertEqual(staged.parent.parent, self.staging)
        self.assertEqual(stat.S_IMODE(self.installer.stat().st_mode), 0o644)

        # Swapping the download afterwards must not change what gets run.
        self.installer.write_bytes(b"swapped")
        self.assertEqual(staged.read_bytes(), b"original")

    def test_copies_without_copy_file_range(self) -> None:
        self.installer.write_bytes(b"0123456789" * 1000)
        real_copy_file_range = os.copy_file_range

        def unsupported(*args):
            raise OSError(errno.EXDEV, "cross-device")

        def fails_part_way(source_fd, target_fd, count):
            real_copy_file_range(source_fd, target_fd, 123)
            raise OSError(errno.EINVAL, "invalid")

        def stops_short(source_fd, target_fd, count):
            return 0

        for broken in (unsupported, fails_part_way, stops_short):
            with self.subTest(broken.__name__):
                with mock.patch.object(os, "copy_file_range", broken):
                    staged = self.stage(self.installer)
                self.assertEqual(staged.read_bytes(), self.installer.read_bytes())

    def test_a_full_disk_is_an_error_and_leaves_nothing_behind(self) -> None:
        def no_space(*args):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(os, "copy_file_range", no_space):
            with self.assertRaises(OSError):
                self.stage(self.installer)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_rejects_symlinks(self) -> None:
        link = self.downloads / "link.run"
        link.symlink_to(self.installer)
        self.assert_rejected(link)

    def test_rejects_non_regular_and_missing_files(self) -> None:
        directory = self.downloads / "directory.run"
        directory.mkdir()
        fifo = self.downloads / "fifo.run"
        os.mkfifo(fifo)
        self.assert_rejected(directory)
        self.assert_rejected(fifo)
        self.assert_rejected(self.downloads / "missing.run")

    def test_rejects_files_that_are_not_run_installers(self) -> None:
        script = self.downloads / "script.sh"
        script.write_bytes(b"#!/bin/sh")
        self.assert_rejected(script)

    @unittest.skipIf(os.getuid() == 0, "root-owned files are always accepted")
    def test_rejects_files_owned_by_another_user(self) -> None:
        self.assert_rejected(self.installer, caller_uid=os.getuid() + 1)

    def test_caller_is_taken_from_pkexec(self) -> None:
        with mock.patch.dict(os.environ, {"PKEXEC_UID": "1234"}):
            self.assertEqual(calling_uid(), 1234)
        with mock.patch.dict(os.environ):
            os.environ.pop("PKEXEC_UID", None)
            self.assertEqual(calling_uid(), os.getuid())


class MainTests(InstallerFixture):
    def run_main(self, source: Path, caller_uid: int | None = None):
        commands = []

        def fake_run(command, check=False, **kwargs):
            entry = {"command": command}
            if command[0] != "dnf":
                staged = Path(command[0])
                entry["content"] = staged.read_bytes()
                entry["mode"] = stat.S_IMODE(staged.stat().st_mode)
            commands.append(entry)
            return subprocess.CompletedProcess(command, 0)

        uid = os.getuid() if caller_uid is None else caller_uid
        with (
            mock.patch.object(subprocess, "run", fake_run),
            mock.patch.dict(main.__globals__, {"STAGING_PARENT": str(self.staging)}),
            mock.patch.dict(os.environ, {"PKEXEC_UID": str(uid)}),
            mock.patch("sys.stdout"),
            mock.patch("sys.stderr"),
        ):
            return main(["nobara-resolve-pkexec", str(source)]), commands

    def test_runs_only_the_private_copy_and_removes_it_afterwards(self) -> None:
        status, commands = self.run_main(self.installer)

        self.assertEqual(status, 0)
        dnf, uninstall, install = commands
        self.assertEqual(dnf["command"][:3], ["dnf", "install", "-y"])
        self.assertEqual(uninstall["command"][1:], ["-u", "-y", "-a"])
        self.assertEqual(install["command"][1:], ["-i", "-r", "-y", "-a"])
        for step in (uninstall, install):
            staged = Path(step["command"][0])
            self.assertEqual(staged.parent.parent, self.staging)
            self.assertEqual(step["content"], b"original")
            self.assertEqual(step["mode"], 0o700)

        self.assertEqual(list(self.staging.iterdir()), [])
        # The user's own file is neither executed nor chmod'ed.
        self.assertEqual(stat.S_IMODE(self.installer.stat().st_mode), 0o644)

    def test_the_private_copy_is_removed_when_the_installer_fails(self) -> None:
        def failing_run(command, check=False, **kwargs):
            raise subprocess.CalledProcessError(1, command)

        with (
            mock.patch.object(subprocess, "run", failing_run),
            mock.patch.dict(main.__globals__, {"STAGING_PARENT": str(self.staging)}),
            mock.patch.dict(os.environ, {"PKEXEC_UID": str(os.getuid())}),
            mock.patch("sys.stdout"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                main(["nobara-resolve-pkexec", str(self.installer)])
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_nothing_runs_for_a_rejected_installer(self) -> None:
        link = self.downloads / "link.run"
        link.symlink_to("/bin/sh")
        script = self.downloads / "x.sh"
        script.write_bytes(b"#!/bin/sh")
        rejected = [(link, None), (script, None)]
        if os.getuid() != 0:
            rejected.append((self.installer, os.getuid() + 1))

        for source, caller_uid in rejected:
            with self.subTest(source=source.name, caller_uid=caller_uid):
                status, commands = self.run_main(source, caller_uid)
                self.assertEqual(status, 1)
                self.assertEqual(commands, [])
                self.assertEqual(list(self.staging.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
