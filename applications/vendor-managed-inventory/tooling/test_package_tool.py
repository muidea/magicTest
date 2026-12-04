"""Offline unit tests for VMI definition package validation."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_tool


class VendorManagedInventoryPackageToolTests(unittest.TestCase):
    def test_validate_source_passes(self):
        profile = package_tool.validate_source()
        self.assertEqual(profile["key"], "vendor-managed-inventory")
        self.assertEqual(profile["version"], "0.1.0-dev.1")

        readiness = package_tool.read_json(package_tool.MODEL_ROOT / "definition/readiness.json")
        self.assertEqual(readiness["pageCount"], 24)
        self.assertEqual(readiness["entityCount"], 12)
        self.assertEqual(readiness["fieldCount"], 215)
        self.assertEqual(readiness["entityActionCount"], 25)

    def test_validate_source_rejects_page_count_or_consignment_regression(self):
        with tempfile.TemporaryDirectory(prefix="vmi-pkg-neg-") as tmp:
            copied = Path(tmp) / "vmi"
            shutil.copytree(package_tool.MODEL_ROOT, copied)
            readiness_path = copied / "definition/readiness.json"
            doc = json.loads(readiness_path.read_text(encoding="utf-8"))
            doc["pageCount"] = 26
            readiness_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "capability readiness mismatch"):
                package_tool.validate_source(copied)

            doc["pageCount"] = 24
            readiness_path.write_text(json.dumps(doc), encoding="utf-8")
            pages_path = copied / "definition/application/pages/definition.json"
            pages = json.loads(pages_path.read_text(encoding="utf-8"))
            for pg in pages["pages"]:
                if pg["key"] == "consignments":
                    pg["components"][1]["properties"]["actions"] = ["consignmentNote.delete"]
            pages_path.write_text(json.dumps(pages), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "consignment-detail"):
                package_tool.validate_source(copied)

    def test_check_runs_official_codec(self):
        report, files = package_tool.run("check")
        self.assertTrue(report["officialBuild"])
        self.assertTrue(report["officialParse"])
        self.assertTrue(report["officialParseUnpacked"])
        self.assertTrue(report["deterministicBuild"])
        self.assertTrue(report["schemaCreatePreflight"])
        self.assertTrue(report["runtimeEffectValidation"])
        self.assertEqual(report["entityCount"], 12)
        self.assertEqual(report["functionBlockCount"], 3)
        self.assertEqual(report["entityActionCount"], 25)
        self.assertEqual(report["templateCount"], 6)
        self.assertEqual(report["pageCount"], 24)
        self.assertEqual(report["dataSourceCount"], 38)
        self.assertTrue(report["pageRuntimeInspection"]["ready"])
        self.assertIn("package.zip", files)


if __name__ == "__main__":
    unittest.main()
