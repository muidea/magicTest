#!/usr/bin/env python3
"""Deterministic tests for platform root resolution and multi-file page loading."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = TESTS_DIR.parents[1]
MAGICTEST_ROOT = APPLICATIONS_ROOT.parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

import common.platform_paths as pp


def _make_platform(root: Path) -> Path:
    (root / "apps/model-apps").mkdir(parents=True, exist_ok=True)
    return root.resolve()


class PlatformPathsTests(unittest.TestCase):
    def test_resolve_platform_root_priority(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pp-test-") as tmp:
            base = Path(tmp)
            home = base / "home"
            workspace = base / "workspace"
            mt_root = workspace / "magictest"
            mt_root.mkdir(parents=True)

            legacy_home = _make_platform(home / "dataspace/magicPlatform")
            sibling_lower = _make_platform(workspace / "magicplatform")
            sibling_camel = _make_platform(workspace / "magicPlatform")
            explicit_env = _make_platform(base / "env-platform")

            with (
                mock.patch.object(pp, "MAGIC_TEST_ROOT", mt_root),
                mock.patch.object(Path, "home", return_value=home),
            ):
                # 1. MAGICPLATFORM_ROOT beats everything.
                with mock.patch.dict(os.environ, {"MAGICPLATFORM_ROOT": str(explicit_env)}, clear=False):
                    self.assertEqual(pp.resolve_platform_root(), explicit_env)

                # 2. Sibling magicPlatform beats sibling magicplatform and ~/dataspace/magicPlatform.
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("MAGICPLATFORM_ROOT", None)
                    self.assertEqual(pp.resolve_platform_root(), sibling_camel)

                # 3. Sibling lowercase magicplatform beats ~/dataspace/magicPlatform.
                (sibling_camel / "apps/model-apps").rmdir()
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("MAGICPLATFORM_ROOT", None)
                    self.assertEqual(pp.resolve_platform_root(), sibling_lower)

                # 4. Fallback to ~/dataspace/magicPlatform when no sibling exists.
                (sibling_lower / "apps/model-apps").rmdir()
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("MAGICPLATFORM_ROOT", None)
                    self.assertEqual(pp.resolve_platform_root(), legacy_home)

    def test_refresh_demo_authorization_prefers_sibling_lowercase_over_home(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "refresh_demo_authorization",
            MAGICTEST_ROOT / "tools/refresh_demo_authorization.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory(prefix="rda-test-") as tmp:
            base = Path(tmp)
            home = base / "home"
            workspace = base / "workspace"
            fake_tool = workspace / "magictest/tools/refresh_demo_authorization.py"
            fake_tool.parent.mkdir(parents=True)
            fake_tool.write_text("", encoding="utf-8")

            _make_platform(home / "dataspace/magicPlatform")
            sibling_lower = _make_platform(workspace / "magicplatform")

            with (
                mock.patch.object(mod, "__file__", str(fake_tool)),
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("MAGICPLATFORM_ROOT", None)
                self.assertEqual(mod.resolve_platform_root(), sibling_lower)

    def test_load_application_pages_multi_file_and_rejects_legacy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pages-test-") as tmp:
            pages_dir = Path(tmp) / "pages"
            (pages_dir / "pages").mkdir(parents=True)
            (pages_dir / "data-sources").mkdir(parents=True)
            (pages_dir / "entity-views").mkdir(parents=True)
            (pages_dir / "index.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": "magic.application-ui/v1",
                        "pages": [{"key": "home", "path": "pages/home.json"}],
                        "dataSources": [{"key": "ds1", "path": "data-sources/ds1.json"}],
                        "entityViews": [{"entity": "/demo/item", "path": "entity-views/item.json"}],
                    }
                ),
                encoding="utf-8",
            )
            (pages_dir / "pages/home.json").write_text('{"key":"home"}', encoding="utf-8")
            (pages_dir / "data-sources/ds1.json").write_text('{"key":"ds1"}', encoding="utf-8")
            (pages_dir / "entity-views/item.json").write_text('{"fields":[]}', encoding="utf-8")

            assembled, members = pp.load_application_pages(
                pages_dir, lambda p: json.loads(p.read_text(encoding="utf-8"))
            )
            self.assertEqual(assembled["pages"], [{"key": "home"}])
            self.assertEqual(assembled["dataSources"], [{"key": "ds1"}])
            self.assertEqual(assembled["entityViews"], {"/demo/item": {"fields": []}})
            self.assertEqual(
                members,
                {
                    "pages/index.json",
                    "pages/pages/home.json",
                    "pages/data-sources/ds1.json",
                    "pages/entity-views/item.json",
                },
            )

            (pages_dir / "definition.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "legacy single-file"):
                pp.load_application_pages(pages_dir, lambda p: json.loads(p.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
