"""Offline unit tests for member-loyalty definition package validation."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_tool


class MemberLoyaltyPackageToolTests(unittest.TestCase):
    def test_validate_source_passes(self):
        profile = package_tool.validate_source()
        self.assertEqual(profile["key"], "member-loyalty")
        self.assertEqual(profile["version"], "0.1.0-dev.1")

        readiness = package_tool.read_json(package_tool.MODEL_ROOT / "definition/readiness.json")
        self.assertEqual(readiness["pageCount"], 15)
        self.assertEqual(readiness["entityCount"], 7)
        self.assertEqual(readiness["fieldCount"], 107)
        self.assertEqual(readiness["entityActionCount"], 10)

    def test_validate_source_rejects_page_count_or_entity_view_regression(self):
        with tempfile.TemporaryDirectory(prefix="ml-pkg-neg-") as tmp:
            copied = Path(tmp) / "ml"
            shutil.copytree(package_tool.MODEL_ROOT, copied)
            readiness_path = copied / "definition/readiness.json"
            doc = json.loads(readiness_path.read_text(encoding="utf-8"))
            doc["pageCount"] = 16
            readiness_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "capability readiness mismatch"):
                package_tool.validate_source(copied)

            doc["pageCount"] = 15
            readiness_path.write_text(json.dumps(doc), encoding="utf-8")
            pages_path = copied / "definition/application/pages/definition.json"
            pages = json.loads(pages_path.read_text(encoding="utf-8"))
            for pg in pages["pages"]:
                if pg["key"] == "report-form":
                    pg["components"][0]["properties"]["readonlyFields"] = ["version"]
            pages_path.write_text(json.dumps(pages), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "report-form missing readonlyFields"):
                package_tool.validate_source(copied)

    def test_check_runs_official_codec(self):
        report, files = package_tool.run("check")
        self.assertTrue(report["officialBuild"])
        self.assertTrue(report["officialParse"])
        self.assertTrue(report["officialParseUnpacked"])
        self.assertTrue(report["deterministicBuild"])
        self.assertTrue(report["schemaCreatePreflight"])
        self.assertTrue(report["runtimeEffectValidation"])
        self.assertEqual(report["entityCount"], 7)
        self.assertEqual(report["functionBlockCount"], 4)
        self.assertEqual(report["entityActionCount"], 10)
        self.assertEqual(report["templateCount"], 5)
        self.assertEqual(report["pageCount"], 15)
        self.assertEqual(report["dataSourceCount"], 20)
        self.assertTrue(report["pageRuntimeInspection"]["ready"])
        self.assertIn("package.zip", files)


if __name__ == "__main__":
    unittest.main()
