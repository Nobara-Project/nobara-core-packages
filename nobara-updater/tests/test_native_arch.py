"""Migrations written for x86_64 resolve on other architectures (aarch64)."""
from pathlib import Path
import sys
import types
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_migrations as migrations


class NativeArchTests(unittest.TestCase):
    def plan(self):
        return migrations.MigrationPlan(install={"ffmpeg-free.x86_64", "openh264.i686", "pipewire-codec-aptx"},
                                        remove={"libpostproc-free.x86_64", "libpostproc-free.i686", "sddm"})

    def test_aarch64_gets_native_specs_without_multilib(self):
        plan = self.plan()
        migrations.native_arch(plan, "aarch64")
        self.assertEqual(plan.install, {"ffmpeg-free.aarch64", "pipewire-codec-aptx"})
        self.assertEqual(plan.remove, {"libpostproc-free.aarch64", "sddm"})

    def test_x86_64_is_unchanged(self):
        plan = self.plan()
        migrations.native_arch(plan, "x86_64")
        self.assertEqual(plan, self.plan())

if __name__ == "__main__":
    unittest.main()
