#!/usr/bin/env python3
"""Offline structural and CLI wiring tests for per-application organization and manage_apps.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = TESTS_DIR.parents[1]
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_registry import APP_ORDER, load_app_spec_module, load_mqtt_scenario_module, parse_apps


class AppRegistryAndCLITests(unittest.TestCase):
    def test_each_application_has_complete_self_contained_layout(self):
        self.assertEqual(
            APP_ORDER,
            ("device-management", "chess-room-booking", "vendor-managed-inventory", "member-loyalty"),
        )
        self.assertEqual(parse_apps("all"), list(APP_ORDER))
        for app_key in APP_ORDER:
            app_dir = APPLICATIONS_ROOT / app_key
            for rel in ("README.md", "app_cli.py", "app_spec.py", "mqtt_scenario.py", "tooling/package_tool.py"):
                self.assertTrue((app_dir / rel).is_file(), f"missing {app_key}/{rel}")
            spec_mod = load_app_spec_module(app_key)
            self.assertEqual(spec_mod.APP_KEY, app_key)
            self.assertEqual(spec_mod.APP_SPEC["key"], app_key)
            action_spec = spec_mod.APP_SPEC.get("actionVerifySpec") or {}
            self.assertIn("entity", action_spec.get("directScript") or {})
            self.assertIn("action", action_spec.get("directScript") or {})
            self.assertIn("action", action_spec.get("applicationAction") or {})
            mqtt_mod = load_mqtt_scenario_module(app_key)
            self.assertTrue(callable(mqtt_mod.run_mqtt_scenario))

    def test_single_app_cli_info_and_dry_run_modes(self):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        for app_key in APP_ORDER:
            cli_path = APPLICATIONS_ROOT / app_key / "app_cli.py"
            info_proc = subprocess.run(
                [sys.executable, "-B", str(cli_path), "info"],
                cwd=MAGIC_TEST_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            info = json.loads(info_proc.stdout)
            self.assertEqual(info["app"], app_key)
            self.assertTrue(info["packageExists"], f"{app_key} package.zip missing")

            mqtt_proc = subprocess.run(
                [sys.executable, "-B", str(cli_path), "mqtt", "plan"],
                cwd=MAGIC_TEST_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            mqtt_plan = json.loads(mqtt_proc.stdout)
            self.assertEqual(list(mqtt_plan["apps"].keys()), [app_key])

            with tempfile.TemporaryDirectory(prefix=f"app-cli-e2e-{app_key}-") as tmp:
                e2e_proc = subprocess.run(
                    [sys.executable, "-B", str(cli_path), "e2e", "dry-run", "--output-dir", tmp],
                    cwd=MAGIC_TEST_ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                e2e_report = json.loads(e2e_proc.stdout)
                self.assertTrue(e2e_report["passed"])
                self.assertEqual(list(e2e_report["apps"].keys()), [app_key])

    def test_manage_apps_cli_covers_all_apps(self):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        manage_cli = APPLICATIONS_ROOT / "manage_apps.py"
        info_proc = subprocess.run(
            [sys.executable, "-B", str(manage_cli), "--apps", "all", "info"],
            cwd=MAGIC_TEST_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(info_proc.stdout)
        self.assertEqual(set(info["apps"].keys()), set(APP_ORDER))

        with tempfile.TemporaryDirectory(prefix="manage-apps-e2e-") as tmp:
            e2e_proc = subprocess.run(
                [sys.executable, "-B", str(manage_cli), "e2e", "dry-run", "--output-dir", tmp],
                cwd=MAGIC_TEST_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            report = json.loads(e2e_proc.stdout)
            self.assertTrue(report["passed"])
            self.assertEqual(set(report["apps"].keys()), set(APP_ORDER))


if __name__ == "__main__":
    unittest.main()
