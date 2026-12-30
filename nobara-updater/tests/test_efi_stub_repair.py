"""A stale full EFI grub.cfg is put back to Fedora's chainload stub."""
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_boot as boot
from nobara_updater.update_state import UpdateError

UUID = "11111111-2222-3333-4444-555555555555"
STUB = (
    f"search --no-floppy --root-dev-only --fs-uuid --set=dev {UUID}\n"
    "set prefix=($dev)/grub2\n"
    "export $prefix\n"
    "configfile $prefix/grub.cfg\n"
)
MENU = (
    "### BEGIN /etc/grub.d/00_header ###\n"
    "set default=\"${saved_entry}\"\n"
    "### END /etc/grub.d/00_header ###\n"
    "### BEGIN /etc/grub.d/10_linux ###\n"
    "insmod blscfg\n"
    "blscfg\n"
    "### END /etc/grub.d/10_linux ###\n"
)
REAL = "# Nobara update fallback v1\nblscfg\n"


class EfiStubRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.boot = self.root / "boot"
        self.efi = self.boot / "efi"
        (self.boot / "grub2").mkdir(parents=True)
        (self.boot / "grub2" / "grub.cfg").write_text(REAL)
        self.commands = []
        real_run = subprocess.run

        def run(args, **kwargs):
            self.commands.append(list(args))
            if args[0] == "grub2-probe":
                return subprocess.CompletedProcess(args, 0, stdout=UUID + "\n", stderr="")
            if args[0] == "grub2-mkrelpath":
                return subprocess.CompletedProcess(args, 0, stdout="/grub2\n", stderr="")
            if args[0] == "grub2-script-check":
                return real_run(args, check=False, capture_output=True, text=True)
            self.fail("Unexpected command: " + " ".join(args))

        patcher = patch.object(boot.subprocess, "run", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def vendor(self, name, text):
        path = self.efi / "EFI" / name / "grub.cfg"
        path.parent.mkdir(parents=True)
        path.write_text(text)
        return path

    def test_correct_stub_is_left_byte_for_byte(self):
        fedora = self.vendor("fedora", STUB)
        nobara = self.vendor("nobara", STUB)
        before = {fedora: fedora.read_bytes(), nobara: nobara.read_bytes()}
        boot.ensure_efi_grub_stub(self.boot, self.efi)
        self.assertEqual(fedora.read_bytes(), before[fedora])
        self.assertEqual(nobara.read_bytes(), before[nobara])
        self.assertEqual(self.commands, [])
        self.assertFalse(list(self.efi.rglob("*.nobara-updater.bak")))

    def test_full_esp_config_is_replaced_and_backed_up(self):
        fedora = self.vendor("fedora", MENU)
        original = fedora.read_bytes()
        boot.ensure_efi_grub_stub(self.boot, self.efi)
        self.assertEqual(fedora.read_text(), STUB)
        backup = fedora.with_name("grub.cfg.nobara-updater.bak")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual((self.boot / "grub2" / "grub.cfg").read_text(), REAL)
        self.assertNotIn("blscfg", fedora.read_text())
        self.assertTrue(any(command[0] == "grub2-script-check" for command in self.commands))

    def test_missing_blscfg_raises_and_does_not_write(self):
        (self.boot / "grub2" / "grub.cfg").write_text("# Nobara update fallback v1\n")
        fedora = self.vendor("fedora", MENU)
        before = fedora.read_bytes()
        with self.assertRaisesRegex(UpdateError, "not ready to chainload"):
            boot.ensure_efi_grub_stub(self.boot, self.efi)
        self.assertEqual(fedora.read_bytes(), before)
        self.assertFalse(fedora.with_name("grub.cfg.nobara-updater.bak").exists())
        self.assertEqual(self.commands, [])

    def test_bios_without_efi_dir_is_a_noop(self):
        boot.ensure_efi_grub_stub(self.boot, self.root / "no-efi")
        self.assertFalse((self.root / "no-efi").exists())
        self.assertEqual(self.commands, [])

    def test_password_menu_is_refused(self):
        fedora = self.vendor("fedora", MENU + "password_pbkdf2 root HASH\n")
        before = fedora.read_bytes()
        with self.assertRaisesRegex(UpdateError, "GRUB password"):
            boot.ensure_efi_grub_stub(self.boot, self.efi)
        self.assertEqual(fedora.read_bytes(), before)
        self.assertFalse(fedora.with_name("grub.cfg.nobara-updater.bak").exists())

    def test_same_inode_is_refused(self):
        menu = self.boot / "grub2" / "grub.cfg"
        menu.write_text(MENU)
        path = self.efi / "EFI" / "fedora" / "grub.cfg"
        path.parent.mkdir(parents=True)
        os.link(menu, path)
        with self.assertRaisesRegex(UpdateError, "boot menu itself"):
            boot.ensure_efi_grub_stub(self.boot, self.efi)
        self.assertEqual(path.read_text(), MENU)
        self.assertFalse(path.with_name("grub.cfg.nobara-updater.bak").exists())


if __name__ == "__main__":
    unittest.main()
