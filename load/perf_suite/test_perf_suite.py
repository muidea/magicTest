#!/usr/bin/env python3
"""Offline unit tests for load.pg_apm_common and load.perf_suite."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load import pg_apm_common  # noqa: E402
from load.perf_suite import refresh_token, run_suite, summarize_suite  # noqa: E402


class PerfSuiteAndPgApmTests(unittest.TestCase):
    def test_redact_secrets(self) -> None:
        raw = (
            "SELECT * FROM t WHERE k='sk_AbCdEf1234567890' "
            "AND auth='Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig' "
            "AND b='Basic dXNlcjpwYXNzMTIz' "
            "AND other='task_runner'"
        )
        redacted = pg_apm_common.redact_secrets(raw)
        self.assertEqual(
            redacted,
            "SELECT * FROM t WHERE k='sk_<REDACTED>' "
            "AND auth='Bearer <REDACTED>' "
            "AND b='Basic <REDACTED>' "
            "AND other='task_runner'",
        )
        payload = json.dumps({"node_disk_read_mb_s": 1.2, "node_disk_write_mb_s": 3.4, "job": "task_runner"})
        parsed = json.loads(pg_apm_common.redact_secrets(payload))
        self.assertEqual(parsed, {"node_disk_read_mb_s": 1.2, "node_disk_write_mb_s": 3.4, "job": "task_runner"})

    def test_diff_pg_snapshots_and_grafana_links(self) -> None:
        before = {
            "dbOidMap": {"200": "magicplatform_db", "300": "ns_demo_apps"},
            "pg_stat_statements": [
                {
                    "queryid": "1", "dbid": 200, "userid": 10, "calls": 100,
                    "total_exec_time": 100.0, "mean_exec_time": 1.0, "max_exec_time": 5.0,
                    "rows": 100, "shared_blks_hit": 1000, "shared_blks_read": 0,
                    "shared_blks_dirtied": 0, "temp_blks_read": 0, "temp_blks_written": 0,
                    "query": "SELECT 1",
                },
            ],
            "pg_stat_database": [
                {"datname": "magicplatform_db", "size_bytes": 10 * 1048576, "xact_commit": 50, "xact_rollback": 0, "blks_hit": 900, "blks_read": 100, "deadlocks": 0, "temp_files": 0, "temp_bytes": 0, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0},
            ],
            "pg_stat_user_tables_platform": [
                {"schemaname": "core", "relname": "panel_Installation", "seq_scan": 10, "idx_scan": 2, "n_tup_ins": 0, "n_tup_upd": 0, "n_tup_del": 0, "n_dead_tup": 0, "n_live_tup": 5, "autovacuum_count": 0, "total_bytes": 1048576},
            ],
            "pg_stat_user_tables_apps": [],
            "counts": [{"operation_log": 10}],
        }
        after = {
            "dbOidMap": {"200": "magicplatform_db", "300": "ns_demo_apps"},
            "pg_stat_statements": [
                {
                    "queryid": "1", "dbid": 200, "userid": 10, "calls": 150,
                    "total_exec_time": 250.0, "mean_exec_time": 1.667, "max_exec_time": 10.0,
                    "rows": 150, "shared_blks_hit": 1500, "shared_blks_read": 0,
                    "shared_blks_dirtied": 0, "temp_blks_read": 0, "temp_blks_written": 0,
                    "query": "SELECT 1",
                },
                {
                    "queryid": "2", "dbid": 300, "userid": 10, "calls": 20,
                    "total_exec_time": 500.0, "mean_exec_time": 25.0, "max_exec_time": 40.0,
                    "rows": 20, "shared_blks_hit": 2000, "shared_blks_read": 10,
                    "shared_blks_dirtied": 0, "temp_blks_read": 0, "temp_blks_written": 0,
                    "query": "SELECT * FROM apps WHERE key = 'sk_SecretToken123456'",
                },
            ],
            "pg_stat_database": [
                {"datname": "magicplatform_db", "size_bytes": 15 * 1048576, "xact_commit": 200, "xact_rollback": 2, "blks_hit": 1890, "blks_read": 110, "deadlocks": 0, "temp_files": 0, "temp_bytes": 0, "tup_inserted": 10, "tup_updated": 5, "tup_deleted": 0},
            ],
            "pg_stat_user_tables_platform": [
                {"schemaname": "core", "relname": "panel_Installation", "seq_scan": 110, "idx_scan": 2, "n_tup_ins": 0, "n_tup_upd": 0, "n_tup_del": 0, "n_dead_tup": 0, "n_live_tup": 5, "autovacuum_count": 0, "total_bytes": 2 * 1048576},
            ],
            "pg_stat_user_tables_apps": [],
            "counts": [{"operation_log": 20}],
        }
        diff = pg_apm_common.diff_pg_snapshots(before, after, top_n=5)
        self.assertEqual(diff["topSqlDelta"][0]["db"], "ns_demo_apps")
        self.assertEqual(diff["topSqlDelta"][0]["d_total_ms"], 500.0)
        self.assertIn("sk_<REDACTED>", diff["topSqlDelta"][0]["query"])
        self.assertEqual(diff["topSqlDelta"][1]["db"], "magicplatform_db")
        self.assertEqual(diff["dbDiffs"][0]["d_mb"], 5.0)
        self.assertEqual(diff["dbDiffs"][0]["cache_hit_pct"], 99.0)
        self.assertEqual(diff["tableDeltasPlatform"][0]["d_seq_scan"], 100)

        links = pg_apm_common.build_grafana_links(
            [{"uid": "u1", "title": "Dash", "url": "/grafana/d/u1/dash"}],
            "https://apm.example.test/",
            1000,
            2000,
        )
        self.assertEqual(links[0]["url"], "https://apm.example.test/grafana/d/u1/dash?from=1000&to=2000")

    def test_run_suite_dry_run_default_excludes_unthrottled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "runs").mkdir()
            meta = {
                "baseUrl": "https://panel.example.test",
                "apmUrl": "https://apm.example.test",
                "targetAddress": "10.0.0.10",
                "caFile": str(state / "secrets/ca.crt"),
                "trustLeaf": False,
                "crbDeploymentId": "dep-123",
            }
            meta_path = state / "runs/meta.json"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            res = subprocess.run(
                [sys.executable, "-B", str(MAGICTEST_DIR / "load/perf_suite/run_suite.py"), "--state-dir", str(state), "--dry-run"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            doc = json.loads(res.stdout)
            ids = [s["id"] for s in doc["steps"]]
            self.assertIn("01-portal-static", ids)
            self.assertIn("05-gateway-device-read", ids)
            self.assertNotIn("05b-gateway-device-read-unthrottled", ids)

            plan_opt = run_suite.build_suite_plan(state, meta, include_unthrottled_gateway=True)
            self.assertIn("05b-gateway-device-read-unthrottled", [s["id"] for s in plan_opt])

            for step in plan_opt:
                cmd = step["cmd"]
                if "--connection-mode" in cmd:
                    mode = cmd[cmd.index("--connection-mode") + 1]
                    self.assertIn(mode, {"keep-alive", "cold-tls"}, msg=f"Invalid mode in {step['id']}: {mode}")

            cold_step = next(s for s in plan_opt if s["id"] == "06-cold-tls-compare")
            self.assertEqual(cold_step["cmd"][cold_step["cmd"].index("--connection-mode") + 1], "cold-tls")
            dry = subprocess.run(
                [*cold_step["cmd"], "--dry-run"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(dry.returncode, 0, msg=dry.stderr)
            self.assertEqual(json.loads(dry.stdout)["spec"]["connectionMode"], "cold-tls")

            plan_entity = run_suite.build_suite_plan(state, meta, cold_tls_target="apps-entity")
            cold_entity = next(s for s in plan_entity if s["id"] == "06-cold-tls-compare")
            self.assertIn("preRefresh", cold_entity)
            ce_cmd = cold_entity["cmd"]
            self.assertIn("/api/v1/apps/entity/values/", ce_cmd[ce_cmd.index("--url") + 1])
            self.assertEqual(ce_cmd[ce_cmd.index("--auth-mode") + 1], "bearer")
            self.assertEqual(ce_cmd[ce_cmd.index("--mode") + 1], "steady")
            self.assertEqual(ce_cmd[ce_cmd.index("--concurrency") + 1], "8")
            self.assertEqual(ce_cmd[ce_cmd.index("--connection-mode") + 1], "cold-tls")
            dry_entity = subprocess.run(
                [*ce_cmd, "--dry-run"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(dry_entity.returncode, 0, msg=dry_entity.stderr)
            self.assertEqual(json.loads(dry_entity.stdout)["spec"]["connectionMode"], "cold-tls")

    def test_refresh_token_forwards_target_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "runs").mkdir()
            secrets = state / "secrets"
            secrets.mkdir(mode=0o700)
            pw_file = secrets / "perf-reader.password"
            pw_file.write_text("dummy-pass\n", encoding="utf-8")
            pw_file.chmod(0o600)
            meta = {
                "baseUrl": "https://panel.example.test",
                "targetAddress": "10.0.0.25",
                "namespace": "panel",
                "operatorAccount": "perf-reader",
                "crbClientId": "client-1",
                "crbScopes": "openid profile",
                "trustLeaf": False,
            }
            (state / "runs/meta.json").write_text(json.dumps(meta), encoding="utf-8")

            seen_env: dict[str, str | None] = {}

            def fake_acquire(*_args, **_kwargs) -> str:
                seen_env["target"] = os.environ.get("MAGICTEST_TARGET_ADDRESS")
                return "tok-value"

            prev = os.environ.pop("MAGICTEST_TARGET_ADDRESS", None)
            try:
                with (
                    patch.object(refresh_token, "make_ssl_context", return_value=object()),
                    patch.object(refresh_token, "acquire_pkce_access_token", side_effect=fake_acquire),
                ):
                    rc = refresh_token.main(["--state-dir", str(state)])
                self.assertEqual(rc, 0)
                self.assertEqual(seen_env["target"], "10.0.0.25")
                self.assertTrue((secrets / "crb-perf-read.token").is_file())
            finally:
                if prev is None:
                    os.environ.pop("MAGICTEST_TARGET_ADDRESS", None)
                else:
                    os.environ["MAGICTEST_TARGET_ADDRESS"] = prev

    def test_summarize_suite_and_comparison(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cur = root / "cur" / "01-portal-static"
            prev = root / "prev" / "01-portal-static"
            cur.mkdir(parents=True)
            prev.mkdir(parents=True)
            (cur / "report.json").write_text(
                json.dumps({"stages": [{"concurrency": 32, "qps": 1200.5, "totalRequests": 24000, "failedRequests": 0, "latencyMs": {"p50": 10.0, "p95": 25.0, "p99": 40.0}}]}),
                encoding="utf-8",
            )
            (prev / "report.json").write_text(
                json.dumps({"stages": [{"concurrency": 32, "qps": 1000.0, "totalRequests": 20000, "failedRequests": 0, "latencyMs": {"p50": 12.0, "p95": 30.0, "p99": 50.0}}]}),
                encoding="utf-8",
            )
            summary = summarize_suite.summarize_reports(root / "cur", compare_dirs=[("prev", root / "prev")])
            md = summarize_suite.render_markdown(summary)
            self.assertIn("1200.50", md)
            self.assertIn("1000.00", md)

            gw_dir = root / "cur" / "05-gateway-device-read"
            gw_dir.mkdir(parents=True)
            (gw_dir / "report.json").write_text(
                json.dumps({
                    "stages": [{
                        "concurrency": 4, "qps": 50.0, "totalRequests": 1000, "failedRequests": 900,
                        "httpStatusCounts": {"200": 100, "429": 900},
                        "businessErrorCodes": {},
                        "transportErrors": {}, "latencyMs": {"p50": 1.2, "p95": 1.5, "p99": 2.9},
                    }]
                }),
                encoding="utf-8",
            )
            err_dir = root / "cur" / "02-public-branding"
            err_dir.mkdir(parents=True)
            (err_dir / "report.json").write_text(
                json.dumps({
                    "stages": [{
                        "concurrency": 4, "qps": 100.0, "totalRequests": 100, "failedRequests": 22,
                        "httpStatusCounts": {"200": 93, "500": 5},
                        "businessErrorCodes": {"5": 12, "6": 3},
                        "transportErrors": {"TimeoutError": 2},
                        "latencyMs": {"p50": 2.0, "p95": 4.0, "p99": 8.0},
                    }]
                }),
                encoding="utf-8",
            )
            gzip_dir = root / "cur" / "03b-apps-runtime-read-gzip"
            gzip_dir.mkdir(parents=True)
            (gzip_dir / "report.json").write_text(
                json.dumps({
                    "stages": [{
                        "concurrency": 8, "qps": 390.0, "totalRequests": 100, "failedRequests": 4,
                        "bizErrorCount": 4, "httpStatusCounts": {"200": 100},
                        "latencyMs": {"p50": 9.0, "p95": 16.0, "p99": 19.0},
                    }]
                }),
                encoding="utf-8",
            )
            summary2 = summarize_suite.summarize_reports(root / "cur", compare_dirs=[("prev", root / "prev")])
            by_name = {r["scenario"]: r for r in summary2["scenarios"]}
            self.assertEqual(by_name["05-gateway-device-read"]["http429Requests"], 900)
            self.assertEqual(by_name["05-gateway-device-read"]["unexpectedFailures"], 0)
            self.assertEqual(by_name["05-gateway-device-read"]["bizErrors"], 0)
            self.assertEqual(by_name["05-gateway-device-read"]["transportErrors"], 0)
            self.assertEqual(by_name["02-public-branding"]["bizErrors"], 15)
            self.assertEqual(by_name["02-public-branding"]["transportErrors"], 2)
            self.assertEqual(by_name["02-public-branding"]["unexpectedFailures"], 22)
            self.assertEqual(by_name["03b-apps-runtime-read-gzip"]["bizErrors"], 4)
            self.assertEqual(by_name["03b-apps-runtime-read-gzip"]["transportErrors"], 0)
            self.assertEqual(by_name["03b-apps-runtime-read-gzip"]["unexpectedFailures"], 4)
            md2 = summarize_suite.render_markdown(summary2)
            self.assertIn("非预期失败/总请求", md2)
            self.assertIn("0/1000 (429: 900)", md2)
            self.assertIn("22/100", md2)
            self.assertIn("4/100", md2)

    def test_perf_suite_and_pg_apm_no_hardcoded_host_or_secrets(self) -> None:
        banned = re.compile(r"192\.168\.13\.47|yuxiang@123|Supos1304|sk_[A-Za-z0-9]{8,}|/home/fedquery|20261229|20261230|ns_320e00e73a7d24a9")
        files = [MAGICTEST_DIR / "load/pg_apm_common.py", *sorted((MAGICTEST_DIR / "load/perf_suite").glob("*.py"))]
        for py in files:
            if py.name == "test_perf_suite.py":
                continue
            m = banned.search(py.read_text(encoding="utf-8"))
            if m is not None:
                self.fail(f"Hardcoded value {m.group(0)!r} found in {py}")


if __name__ == "__main__":
    unittest.main()
