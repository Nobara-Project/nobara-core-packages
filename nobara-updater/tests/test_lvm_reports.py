"""LVM reports must give one row per LV in any locale (#169, #170)."""
import json
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src"
if "nobara_updater" not in sys.modules:
    package = types.ModuleType("nobara_updater")
    package.__path__ = [str(SOURCE)]
    sys.modules["nobara_updater"] = package
from nobara_updater import update_lvm as lvm
from nobara_updater.update_state import UpdateError


def lv(name, uuid, **fields):
    return dict(dict(vg_name="nobara_test", vg_uuid="group-uuid", lv_name=name, lv_uuid=uuid,
                     lv_path="/dev/nobara_test/" + name, lv_size="1073741824", lv_attr="-wi-ao----",
                     origin="", origin_uuid="", lv_tags="", data_percent=""), **fields)


class LvmReportTests(unittest.TestCase):
    def setUp(self):
        self.lvs = [lv("root", "root-uuid"), lv("home", "home-uuid"), lv("swap", "swap-uuid")]
        # root and home were extended after installation: two segments each
        self.segments = [("home-uuid", "linear"), ("home-uuid", "linear"), ("root-uuid", "linear"),
                         ("root-uuid", "linear"), ("swap-uuid", "linear")]
        self.environments = []
        patcher = patch.object(lvm.subprocess, "run", side_effect=self.run_lvm)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_lvm(self, command, **options):
        self.environments.append(options.get("env", {}).get("LC_ALL"))
        self.assertEqual(command[:2], ["lvm", "lvs"])
        fields = command[command.index("-o") + 1].split(",")
        if "--segments" in command:
            report = dict(seg=[dict(lv_uuid=uuid, segtype=kind) for uuid, kind in self.segments])
        else:
            # Asking for a segment field would make LVM switch report types
            self.assertNotIn("segtype", fields)
            report = dict(lv=[{field: row[field] for field in fields} for row in self.lvs])
        return subprocess.CompletedProcess(command, 0, json.dumps(dict(report=[report])), "")

    def test_extended_volumes_are_reported_once_with_their_segment_type(self):
        rows = lvm.inventory()
        self.assertEqual([row["lv_name"] for row in rows], ["root", "home", "swap"])
        self.assertEqual({row["segtype"] for row in rows}, {"linear"})

    def test_volume_with_different_segment_types_is_not_linear(self):
        self.segments.append(("root-uuid", "striped"))
        root = next(row for row in lvm.inventory() if row["lv_name"] == "root")
        self.assertEqual(root["segtype"], "mixed")

    def test_lvm_runs_in_the_c_locale(self):
        lvm.inventory()
        self.assertEqual(self.environments, ["C", "C"])

    def test_duplicate_volume_rows_are_refused(self):
        self.lvs.append(self.lvs[0])
        with self.assertRaises(UpdateError):
            lvm.inventory()


if __name__ == "__main__":
    unittest.main()
