#!/usr/bin/env python3
"""Offline tests for the shared application E2E runtime."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = TESTS_DIR.parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_registry import load_app_spec_module
from common.platform_paths import resolve_platform_root
import common.e2e_runtime as e2e


class AppsE2ERuntimeTests(unittest.TestCase):
    def test_dry_run_preflight_writes_summary_without_overwriting(self):
        with tempfile.TemporaryDirectory(prefix="apps-e2e-test-") as temp:
            out_dir = Path(temp) / "report"
            rc = e2e.main(["--dry-run", "--output-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            summary_path = out_dir / "e2e-summary.json"
            self.assertTrue(summary_path.is_file())
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["schemaVersion"], "magic.apps-e2e/v1")
            self.assertEqual(summary["mode"], "dry-run")
            self.assertFalse(summary["liveExecuted"])
            self.assertTrue(summary["passed"])
            self.assertEqual(
                set(summary["apps"]),
                {"device-management", "chess-room-booking", "vendor-managed-inventory", "member-loyalty"},
            )
            with self.assertRaises(FileExistsError):
                e2e.main(["--dry-run", "--output-dir", str(out_dir)])

    def test_tampered_package_checksum_is_rejected(self):
        real_platform = resolve_platform_root()
        with tempfile.TemporaryDirectory(prefix="apps-e2e-badpkg-") as temp:
            fake_platform = Path(temp) / "magicPlatform"
            shutil.copytree(
                real_platform / "apps/model-apps/device-management/definition",
                fake_platform / "apps/model-apps/device-management/definition",
            )
            pkg_dir = fake_platform / "apps/model-apps/device-management/package"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "package.zip").write_bytes(b"not-a-valid-bundle")
            (pkg_dir / "SHA256SUMS").write_text("0" * 64 + "  package.zip\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                e2e.run_dry_run(fake_platform, ["device-management"])

    def test_run_subprocess_returns_full_stdout_and_run_live_strips_raw_stdout(self):
        res = e2e._run_subprocess(
            [sys.executable, "-c", "for i in range(25): print(f'line-{i}')"],
            TESTS_DIR,
        )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(len(res["stdout"].splitlines()), 25)
        self.assertEqual(len(res["stdoutTail"]), 20)
        self.assertEqual(res["stdoutTail"][0], "line-5")

        fake_mod = mock.MagicMock()
        def _fake_e2e_live(args, runner):
            sub = runner([sys.executable, "-c", "import json; print(json.dumps({'status': 'pass', 'ok': True}))"], TESTS_DIR)
            parsed = json.loads(sub["stdout"])
            return {"primary": sub, "summary": parsed, "passed": parsed["status"] == "pass"}
        fake_mod.e2e_live.side_effect = _fake_e2e_live
        fake_mod.e2e_preflight.return_value = {"status": "offline-preflight-passed"}

        with mock.patch.object(e2e, "load_app_spec_module", return_value=fake_mod):
            report = e2e.run_live(argparse.Namespace(), resolve_platform_root(), ["device-management"])
        self.assertTrue(report["passed"])
        dm_live = report["live"]["device-management"]
        self.assertEqual(dm_live["summary"], {"status": "pass", "ok": True})
        self.assertNotIn("stdout", dm_live["primary"])
        self.assertIn("stdoutTail", dm_live["primary"])

    def test_chess_room_booking_e2e_live_places_options_before_subcommand(self):
        crb_mod = load_app_spec_module("chess-room-booking")
        recorded_cmds = []

        def _fake_runner(cmd, cwd):
            recorded_cmds.append(cmd)
            return {
                "command": cmd,
                "returncode": 0,
                "stdout": '{"status": "pass"}\n',
                "stdoutTail": ['{"status": "pass"}'],
                "stderrTail": [],
            }

        args = argparse.Namespace(
            crb_state_dir="/tmp/crb-state",
            crb_api_key_file="/tmp/crb.key",
            crb_action_token_file="/tmp/crb.tok",
            crb_mode="live-stream",
            cycles=2,
            crb_gateway_url="https://panel.local.vpc/api/v1/gateway/services/chess_room_booking_simulation",
            crb_action_url="https://panel.local.vpc/api/v1/apps/entity/action/execute/",
            crb_anchor_utc=None,
            crb_run_id=None,
            crb_wait_seconds=45,
            ca_file=None,
            trust_leaf=False,
        )
        res = crb_mod.e2e_live(args, _fake_runner)
        self.assertTrue(res["passed"])
        self.assertEqual(len(recorded_cmds), 2)
        self.assertEqual(recorded_cmds[0][-1], "run")
        self.assertEqual(recorded_cmds[1][-1], "verify")
        self.assertIn("--allow-existing", recorded_cmds[0])
        self.assertIn("--wait-seconds", recorded_cmds[1])


if __name__ == "__main__":
    unittest.main()
