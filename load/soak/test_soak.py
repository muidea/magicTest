#!/usr/bin/env python3
"""Offline unit tests for load/soak parameterized suite."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load import pg_apm_common  # noqa: E402
from load.soak import check_telemetry, soak_common, soak_observer, soak_provision, soak_reconciler, soak_report, soak_runner  # noqa: E402


class SoakSuiteTests(unittest.TestCase):
    def test_soak_common_helpers(self) -> None:
        self.assertEqual(soak_common.percentile([10.0, 20.0, 30.0, 40.0], 50), 25.0)
        stats = soak_common.summarize_latencies([1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(stats["min"], 1.0)
        self.assertEqual(stats["max"], 5.0)
        self.assertEqual(stats["p50"], 3.0)
        hdr = soak_common.b64_inst_header({"application": "demo"})
        self.assertTrue(hdr and "=" not in hdr)
        iso = soak_common.utc_iso()
        self.assertTrue(iso.endswith("Z"))

    def test_soak_report_dynamic_apps_db_and_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "telemetry").mkdir()
            (state / "bootstrap").mkdir()
            (state / "bootstrap/soak-provision-summary.json").write_text(
                json.dumps({
                    "baseUrl": "https://panel.example.test",
                    "apmUrl": "https://apm.example.test",
                    "targetAddress": "10.0.0.10",
                }),
                encoding="utf-8",
            )
            (state / "telemetry/run_summary.json").write_text(
                json.dumps({
                    "startedAtUtc": "2026-01-01T00:00:00Z",
                    "finishedAtUtc": "2026-01-01T02:00:00Z",
                    "elapsedSeconds": 7200.0,
                    "scale": 1.0,
                    "totalRequests": 10000,
                    "avgRps": 1.39,
                    "readRequests": 9500,
                    "writeRequests": 500,
                    "okRequests": 9999,
                    "s429Expected": 0,
                    "s4xxUnexpected": 0,
                    "s5xxUnexpected": 0,
                    "s5xxSsiCascade": 0,
                    "transportErrors": 0,
                    "appErrors": 1,
                    "ssiConflicts": 1,
                    "nonSsiAppErrors": 0,
                    "tokenRefreshes": 10,
                    "tokenRefreshFailures": 0,
                    "byGroup": {"A": {"total": 10000, "ok": 9999, "s429Exp": 0, "s4xxUnexp": 0, "s5xxUnexp": 0, "err": 1, "ssi": 1}},
                    "pulses": [],
                }),
                encoding="utf-8",
            )
            samples = []
            for idx in range(3):
                ts = 1700000000.0 + idx * 3600.0
                samples.append({
                    "ts": ts,
                    "utc": f"2026-01-01T0{idx}:00:00Z",
                    "label": f"t+{idx}h",
                    "prometheus": {
                        "hostCpuPct": 35.0,
                        "containerMemMiB": {"magicbase": 250.0 + idx * 1.0},
                        "pgDeadlocksTotal": 0,
                    },
                    "host": {
                        "rootTotalBytes": 50 * 1024**3,
                        "rootUsedBytes": 20 * 1024**3 + idx * 10 * 1024**2,
                        "rootFreeBytes": 30 * 1024**3 - idx * 10 * 1024**2,
                        "pgDataMount": "/pgdata",
                        "pgDataTotalBytes": 500 * 1024**3,
                        "pgDataUsedBytes": 20 * 1024**3 + idx * 25 * 1024**2,
                        "pgDataFreeBytes": 480 * 1024**3 - idx * 25 * 1024**2,
                        "dockerContainerLogsBytes": 1024**2 * (idx + 1),
                        "pgDbSizesBytes": {
                            "magicplatform_db": (30 + idx * 5) * 1024**2,
                            "ns_customhash1234_apps": (50 + idx * 20) * 1024**2,
                        },
                        "pgActivityStates": {"active": 1, "idle": 10},
                        "pgLongIdleInTxCount": 0,
                        "pgAppsTuples": {"live": 100, "dead": 5, "autovacuumCount": 2},
                        "pgTopTables": [],
                        "containers": {
                            "magicbase": {"running": True, "restartCount": 0, "oomKilled": False},
                        },
                    },
                    "circuitBreaker": {"abort": False, "reasons": []},
                })
            (state / "telemetry/samples.jsonl").write_text(
                "\n".join(json.dumps(s) for s in samples) + "\n", encoding="utf-8"
            )
            (state / "telemetry/buckets.jsonl").write_text(
                "\n".join(json.dumps({"tRelS": i * 300, "durationS": 300, "total": 5000, "ok": 5000, "latencyMs": {"p95": 40.0, "p99": 90.0}}) for i in range(2)) + "\n",
                encoding="utf-8",
            )
            (state / "telemetry/reconcile.jsonl").write_text(
                json.dumps({"allPassed": True, "failures": []}) + "\n", encoding="utf-8"
            )
            (state / "telemetry/live_status.json").write_text(
                json.dumps({
                    "pid": 12345,
                    "state": "running",
                    "elapsedSeconds": 60.0,
                    "targetDurationSeconds": 604800,
                    "progressPct": 0.01,
                    "totalRequests": 10000,
                    "avgRps": 166.7,
                    "s4xxUnexpected": 0,
                    "s5xxUnexpected": 0,
                    "transportErrors": 0,
                    "ssiConflicts": 1,
                    "nonSsiAppErrors": 0,
                    "tokenRefreshes": 1,
                    "tokenRefreshFailures": 0,
                    "pulsesCompleted": 0,
                    "abortReason": None,
                }),
                encoding="utf-8",
            )

            rep = soak_report.analyze(state)
            self.assertTrue(rep["gates"]["overallGo"])
            self.assertAlmostEqual(rep["resources"]["pgDbSlopeMiBPerHour"], 25.0, places=1)
            self.assertAlmostEqual(rep["resources"]["pgDataSlopeMiBPerHour"], 25.0, places=1)
            self.assertIsNotNone(rep["resources"]["projected7dUsedPct"])
            self.assertIsNotNone(rep["resources"]["projected7dPgDataUsedPct"])
            rep["targetLabel"] = "https://panel.example.test/portal/ (10.0.0.10)"
            md = soak_report.render_markdown(rep, "unit-test")
            self.assertIn("10.0.0.10", md)
            self.assertIn("PASS", md)
            self.assertIn("/pgdata", md)
            self.assertIn("7 天后", md)
            self.assertNotIn("192.168.13.47", md)

            # 7-day verdict wording
            rep["summary"]["elapsedSeconds"] = 604800.0
            md_7d = soak_report.render_markdown(rep, "7d-soak")
            self.assertIn("通过全部长期稳定性验收门禁", md_7d)
            self.assertNotIn("Phase 2", md_7d)

            # check_telemetry smoke
            summary = check_telemetry.summarize_telemetry(state)
            self.assertIn("SAMPLES_COUNT=3", summary)
            self.assertIn("RECONCILE_COUNT=1 passed=1/1", summary)
            self.assertIn("LIVE_STATUS:", summary)
            self.assertIn("pgDataGB=", summary)

    def test_soak_7d_hardening_helpers(self) -> None:
        self.assertEqual(soak_provision.DEFAULT_LEASE_TERM_DAYS, 30)
        sh = soak_observer._build_remote_inspect_sh()
        self.assertIn("pgDataFreeBytes", sh)
        self.assertIn("pgDataMount", sh)

        ok_data = {
            "rootFreeBytes": 10 * 1024**3,
            "pgDataFreeBytes": 100 * 1024**3,
            "containers": {"magicbase": {"running": True, "restartCount": 0, "oomKilled": False}},
        }
        self.assertEqual(soak_observer.evaluate_circuit_breaker(ok_data), [])

        low_pg = dict(ok_data, pgDataFreeBytes=2 * 1024**3)
        reasons = soak_observer.evaluate_circuit_breaker(low_pg)
        self.assertEqual(len(reasons), 1)
        self.assertTrue(reasons[0].startswith("pg_data_disk_free_below_5GiB:"))

    def test_f01_f03_runner_shutdown_and_refresh_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "telemetry").mkdir()

            # 1) final_rec exception appends reconcile.jsonl failure and sets abort_reason
            rec_lock = threading.Lock()
            obs_lock = threading.Lock()
            final_rec, final_obs, abort_r = soak_runner._run_final_shutdown_checks(
                state,
                rec_lock=rec_lock,
                obs_lock=obs_lock,
                abort_reason=None,
                reconcile_fn=lambda: (_ for _ in ()).throw(RuntimeError("rec boom")),
                observe_fn=lambda: {"circuitBreaker": {"abort": False, "reasons": []}},
            )
            self.assertFalse(final_rec["allPassed"])
            self.assertIn("rec boom", final_rec["error"])
            self.assertIsNotNone(abort_r)
            self.assertIn("final_reconcile_error:rec boom", abort_r)
            self.assertFalse(final_obs["circuitBreaker"]["abort"])
            rec_lines = [json.loads(l) for l in (state / "telemetry/reconcile.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(rec_lines), 1)
            self.assertFalse(rec_lines[0]["allPassed"])

            # 2) final_obs abort & exception both propagate abort_reason
            _, obs_aborted, abort_r2 = soak_runner._run_final_shutdown_checks(
                state,
                rec_lock=rec_lock,
                obs_lock=obs_lock,
                abort_reason=None,
                reconcile_fn=lambda: {"allPassed": True},
                observe_fn=lambda: {"circuitBreaker": {"abort": True, "reasons": ["disk_free_below_5GiB:10"]}},
            )
            self.assertTrue(obs_aborted["circuitBreaker"]["abort"])
            self.assertEqual(abort_r2, "disk_free_below_5GiB:10")

            _, obs_err, abort_r3 = soak_runner._run_final_shutdown_checks(
                state,
                rec_lock=rec_lock,
                obs_lock=obs_lock,
                abort_reason=None,
                reconcile_fn=lambda: {"allPassed": True},
                observe_fn=lambda: (_ for _ in ()).throw(RuntimeError("ssh down")),
            )
            self.assertTrue(obs_err["circuitBreaker"]["abort"])
            self.assertIn("final_observer_error:ssh down", abort_r3)

            # 3) Held locks prevent concurrent final reconcile/observe calls and mark abort
            rec_lock.acquire()
            obs_lock.acquire()
            called = {"rec": 0, "obs": 0}
            try:
                f_rec, f_obs, abort_r4 = soak_runner._run_final_shutdown_checks(
                    state,
                    rec_lock=rec_lock,
                    obs_lock=obs_lock,
                    abort_reason=None,
                    reconcile_fn=lambda: called.__setitem__("rec", called["rec"] + 1) or {"allPassed": True},
                    observe_fn=lambda: called.__setitem__("obs", called["obs"] + 1) or {"circuitBreaker": {"abort": False, "reasons": []}},
                    rec_lock_timeout_s=0.05,
                    obs_lock_timeout_s=0.05,
                )
            finally:
                rec_lock.release()
                obs_lock.release()
            self.assertEqual(called, {"rec": 0, "obs": 0})
            self.assertFalse(f_rec["allPassed"])
            self.assertTrue(f_obs["circuitBreaker"]["abort"])
            self.assertIn("final_reconcile_lock_timeout", abort_r4)
            self.assertIn("final_observer_lock_timeout", abort_r4)

            # 4) _run_interruptible_refresh skips immediately when stop_evt is pre-set
            stop_now = threading.Event()
            stop_now.set()
            ok, cancelled, err = soak_runner._run_interruptible_refresh([sys.executable, "-c", "raise SystemExit(1)"], stop_now)
            self.assertFalse(ok)
            self.assertTrue(cancelled)
            self.assertEqual(err, "stopped")

            # 5) _run_interruptible_refresh terminates slow subprocess promptly on stop_evt
            stop_later = threading.Event()
            timer = threading.Timer(0.3, stop_later.set)
            t0 = time.monotonic()
            timer.start()
            try:
                ok2, cancelled2, _ = soak_runner._run_interruptible_refresh(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    stop_later,
                    attempts=3,
                    per_attempt_timeout_s=10.0,
                    backoff_s=5.0,
                    poll_interval_s=0.1,
                )
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            self.assertFalse(ok2)
            self.assertTrue(cancelled2)
            self.assertLess(elapsed, 3.0)

    def test_f01_soak_report_blocks_false_green_final_states(self) -> None:
        base_summary = {
            "startedAtUtc": "2026-01-01T00:00:00Z",
            "finishedAtUtc": "2026-01-01T02:00:00Z",
            "elapsedSeconds": 7200.0,
            "scale": 1.0,
            "aborted": False,
            "totalRequests": 10000,
            "avgRps": 1.39,
            "readRequests": 9500,
            "writeRequests": 500,
            "okRequests": 10000,
            "s429Expected": 0,
            "s4xxUnexpected": 0,
            "s5xxUnexpected": 0,
            "s5xxSsiCascade": 0,
            "transportErrors": 0,
            "appErrors": 0,
            "ssiConflicts": 0,
            "nonSsiAppErrors": 0,
            "tokenRefreshes": 10,
            "tokenRefreshFailures": 0,
            "byGroup": {"A": {"total": 10000, "ok": 10000, "s429Exp": 0, "s4xxUnexp": 0, "s5xxUnexp": 0, "err": 0, "ssi": 0}},
            "pulses": [],
        }

        def build_state(summary_patch: dict) -> Path:
            td = tempfile.TemporaryDirectory()
            self.addCleanup(td.cleanup)
            state = Path(td.name)
            (state / "telemetry").mkdir()
            (state / "telemetry/run_summary.json").write_text(json.dumps({**base_summary, **summary_patch}), encoding="utf-8")
            (state / "telemetry/reconcile.jsonl").write_text(json.dumps({"allPassed": True, "failures": []}) + "\n", encoding="utf-8")
            samples = [
                {
                    "ts": 1700000000.0 + idx * 3600.0,
                    "utc": f"2026-01-01T0{idx}:00:00Z",
                    "label": f"t+{idx}h",
                    "prometheus": {"hostCpuPct": 30.0, "containerMemMiB": {"magicbase": 200.0}, "pgDeadlocksTotal": 0},
                    "host": {
                        "rootTotalBytes": 50 * 1024**3,
                        "rootUsedBytes": 20 * 1024**3,
                        "rootFreeBytes": 30 * 1024**3,
                        "dockerContainerLogsBytes": 1024**2,
                        "pgDbSizesBytes": {"magicplatform_db": 30 * 1024**2},
                        "pgActivityStates": {"active": 1},
                        "pgLongIdleInTxCount": 0,
                        "containers": {"magicbase": {"running": True, "restartCount": 0, "oomKilled": False}},
                    },
                    "circuitBreaker": {"abort": False, "reasons": []},
                }
                for idx in range(2)
            ]
            (state / "telemetry/samples.jsonl").write_text("\n".join(json.dumps(s) for s in samples) + "\n", encoding="utf-8")
            return state

        rep_rec = soak_report.analyze(build_state({"finalReconcilePassed": False, "finalReconcileError": "final_reconcile_error:boom"}))
        self.assertFalse(rep_rec["gates"]["dataConsistency"])
        self.assertFalse(rep_rec["gates"]["overallGo"])
        self.assertIn("final_reconcile_error:boom", rep_rec["reconcile"]["failures"])

        rep_cb_abort = soak_report.analyze(build_state({"finalCircuitBreaker": {"abort": True, "reasons": ["disk_free_below_5GiB:1"]}}))
        self.assertFalse(rep_cb_abort["gates"]["noResourceLeak"])
        self.assertFalse(rep_cb_abort["gates"]["overallGo"])

        rep_cb_err = soak_report.analyze(build_state({"finalCircuitBreaker": {"abort": False, "reasons": [], "error": "ssh failed"}}))
        self.assertFalse(rep_cb_err["gates"]["noResourceLeak"])
        self.assertFalse(rep_cb_err["gates"]["overallGo"])

    def test_f02_existing_lease_validation_and_fail_closed(self) -> None:
        now = 1798704000.0

        # Short lease (6.5 days, ms and s timestamps) rejected when 30 days requested
        with self.assertRaises(RuntimeError) as ctx_ms:
            soak_provision.validate_existing_lease(
                {"status": 2, "expireTime": int((now + 6.5 * 86400) * 1000)},
                required_days=30,
                service_key="device_management_service",
                subscriber_account="soak-gw-subscriber",
                now_ts=now,
            )
        self.assertIn("6.5", str(ctx_ms.exception))
        self.assertIn("--subscriber-account", str(ctx_ms.exception))

        with self.assertRaises(RuntimeError):
            soak_provision.validate_existing_lease(
                {"status": 2, "expireTime": int(now + 6.5 * 86400)},
                required_days=30,
                service_key="device_management_service",
                subscriber_account="soak-gw-subscriber",
                now_ts=now,
            )

        # Missing expireTime rejected
        with self.assertRaises(RuntimeError):
            soak_provision.validate_existing_lease(
                {"status": 2},
                required_days=30,
                service_key="device_management_service",
                subscriber_account="soak-gw-subscriber",
                now_ts=now,
            )

        # Valid 30-day lease (minus 1s platform rounding) passes
        meta = soak_provision.validate_existing_lease(
            {"status": 2, "expireTime": int((now + 30 * 86400 - 1) * 1000)},
            required_days=30,
            service_key="device_management_service",
            subscriber_account="soak-gw-subscriber",
            now_ts=now,
        )
        self.assertAlmostEqual(meta["leaseRemainingDays"], 30.0, places=2)
        self.assertTrue(meta["leaseExpireUtc"].endswith("Z"))

        # _ensure_subscriber_gateway_keys fails closed on existing short lease
        with tempfile.TemporaryDirectory() as tmp:
            secrets_dir = Path(tmp)
            (secrets_dir / "soak-gw-subscriber.password").write_text("dummy-pw", encoding="utf-8")
            short_exp_ms = int((time.time() + 2 * 86400) * 1000)
            panel_svcs = [{"id": idx + 1, "key": k} for idx, k in enumerate(soak_provision.GATEWAY_SERVICE_TO_APP)]
            portal_svcs = [{"id": idx + 1, "leaseTerm": {"status": 2, "expireTime": short_exp_ms}} for idx in range(len(panel_svcs))]

            class FakeDr:
                @staticmethod
                def read_secret_file(path, label=""):
                    return "dummy-pw"

                @staticmethod
                def HttpSession(*args, **kwargs):
                    return object()

                @staticmethod
                def authenticate_bff_session(*args, **kwargs):
                    return None

                @staticmethod
                def _list_all_pages(_session, path):
                    if "accounts/" in path:
                        return [{"id": 1, "account": "soak-gw-subscriber"}]
                    if "panel/hub/services/" in path:
                        return panel_svcs
                    if "role-templates/" in path:
                        return []
                    if "portal/services/" in path:
                        return portal_svcs
                    return []

            resolved = {
                app_k: {"deploymentId": f"dep-{app_k}"}
                for app_k in soak_provision.SOAK_OPERATORS
            }
            with mock.patch.object(soak_provision.time, "time", return_value=time.time()):
                with self.assertRaises(RuntimeError) as ctx:
                    soak_provision._ensure_subscriber_gateway_keys(
                        FakeDr,
                        object(),
                        base_url="https://panel.example.test",
                        ssl_ctx=None,
                        namespace="panel",
                        secrets_dir=secrets_dir,
                        resolved_installations=resolved,
                        timeout=10,
                        lease_term_days=30,
                    )
            self.assertIn("--subscriber-account", str(ctx.exception))

    def test_soak_cli_help_flags(self) -> None:
        soak_dir = MAGICTEST_DIR / "load/soak"
        expected_flags = {
            "soak_provision.py": "--lease-term-days",
            "soak_runner.py": "--gw-per-svc-rps",
        }
        for name in (
            "soak_provision.py",
            "soak_preflight.py",
            "soak_observer.py",
            "soak_reconciler.py",
            "soak_runner.py",
            "soak_report.py",
            "check_telemetry.py",
        ):
            res = subprocess.run(
                [sys.executable, "-B", str(soak_dir / name), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=f"{name} --help failed: {res.stderr}")
            self.assertIn("--state-dir", res.stdout, msg=f"{name} missing --state-dir")
            if name in expected_flags:
                self.assertIn(expected_flags[name], res.stdout, msg=f"{name} missing {expected_flags[name]}")

    def test_soak_no_hardcoded_host_or_secrets(self) -> None:
        soak_dir = MAGICTEST_DIR / "load/soak"
        banned = re.compile(r"192\.168\.13\.47|yuxiang@123|Supos1304|sk_[A-Za-z0-9]{8,}|/home/fedquery|20261230|ns_320e00e73a7d24a9")
        for py in sorted(soak_dir.glob("*.py")):
            if py.name == "test_soak.py":
                continue
            text = py.read_text(encoding="utf-8")
            m = banned.search(text)
            if m is not None:
                self.fail(f"Hardcoded value {m.group(0)!r} found in {py.name}")

    def _write_private_file(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _build_reconcile_state(self, state: Path, pending_items: list[dict]) -> None:
        secrets_dir = state / "secrets"
        self._write_private_file(secrets_dir / "ca.crt", "dummy-ca")
        gw_svcs = {}
        for svc_key in soak_provision.GATEWAY_SERVICE_TO_APP:
            f = self._write_private_file(secrets_dir / f"{svc_key}.key", "dummy-key")
            gw_svcs[svc_key] = {"apiKeyFile": str(f)}
        ops = {}
        for app_key in soak_provision.SOAK_OPERATORS:
            f = self._write_private_file(secrets_dir / f"{app_key}.tok", "dummy-tok")
            ops[app_key] = {"actionTokenFile": str(f)}
        manifest = {
            "baseUrl": "https://panel.example.test",
            "targetAddress": "10.0.0.10",
            "gatewayServices": gw_svcs,
            "operators": ops,
            "runtimes": {
                "device-management": {"deploymentId": "dep-dm", "readIdentity": {"app": "dm"}},
                "chess-room-booking": {"deploymentId": "dep-crb", "readIdentity": {"app": "crb"}},
                "vendor-managed-inventory": {"deploymentId": "dep-vmi", "readIdentity": {"app": "vmi"}},
                "member-loyalty": {"deploymentId": "dep-ml", "readIdentity": {"app": "ml"}},
            },
        }
        (state / "bootstrap").mkdir(parents=True, exist_ok=True)
        (state / "bootstrap/preflight_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (state / "telemetry").mkdir(parents=True, exist_ok=True)
        (state / "telemetry/pending_reconcile.jsonl").write_text(
            "\n".join(json.dumps(it, ensure_ascii=False) for it in pending_items) + "\n",
            encoding="utf-8",
        )

    def test_f01_error_serialization_and_conflict_detection(self) -> None:
        # 1) KeepAliveClient.request serializes dict error as JSON and returns structured appErrorObj
        err_payload = {"code": 19, "message": "动作资源并发版本冲突"}
        raw_body = json.dumps({"error": err_payload}, ensure_ascii=False).encode("utf-8")

        class FakeResp:
            status = 200

            def read(self):
                return raw_body

            def getheader(self, name, default=""):
                return default

        class FakeConn:
            def request(self, *args, **kwargs):
                return None

            def getresponse(self):
                return FakeResp()

            def close(self):
                return None

        with mock.patch.object(soak_common, "build_ssl_context", return_value=None):
            cli = soak_common.KeepAliveClient(
                base_url="https://panel.example.test",
                target_address="10.0.0.10",
                ca_file="/tmp/nonexistent-ca.crt",
                trust_leaf=False,
            )
        with mock.patch.object(cli, "_ensure_conn", return_value=FakeConn()):
            res = cli.request("POST", "/test", parse_json=True)
        self.assertEqual(res["appErrorObj"], err_payload)
        self.assertEqual(json.loads(res["appError"]), err_payload)
        self.assertNotIn("'", res["appError"])

        # 2) is_ssi_error_text matches dict, double-quoted, single-quoted, code:19, and avoids code:190
        for truthy in (
            {"code": 19, "message": "conflict"},
            '{"code":19,"message":"动作资源并发版本冲突"}',
            '{"code": 19, "message": "conflict"}',
            "{'code': 19, 'message': '动作资源并发版本冲突'}",
            "{'code':19}",
            "rpc error code:19",
            "could not serialize access due to concurrent update",
        ):
            self.assertTrue(soak_common.is_ssi_error_text(truthy), msg=f"expected True for {truthy!r}")
        for falsy in (None, "", '{"code":190}', '{"code":20}', {"code": 20, "message": "other"}):
            self.assertFalse(soak_common.is_ssi_error_text(falsy), msg=f"expected False for {falsy!r}")

        # 3) _is_concurrent_version_conflict supports dict, JSON string, and legacy single-quoted string
        for truthy in (
            err_payload,
            json.dumps(err_payload, ensure_ascii=False),
            str(err_payload),
        ):
            self.assertTrue(soak_reconciler._is_concurrent_version_conflict(truthy), msg=f"expected conflict for {truthy!r}")
        for falsy in (
            None,
            "",
            {"code": 20, "message": "动作资源并发版本冲突"},
            '{"code":19,"message":"other error"}',
            "{'code': 190, 'message': '动作资源并发版本冲突'}",
        ):
            self.assertFalse(soak_reconciler._is_concurrent_version_conflict(falsy), msg=f"expected non-conflict for {falsy!r}")

        # 4) End-to-end reconcile_once skips concurrent DM/ML conflicts when appError is stringified JSON
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._build_reconcile_state(state, [
                {"type": "dm_telemetry_breach", "ts": now - 30.0, "deviceId": 7},
                {"type": "ml_order_sync", "ts": now - 30.0, "externalOrderNo": "EXT-1", "expectedReward": True},
            ])
            dm_reads = {"n": 0}
            ml_reads = {"n": 0}
            seen_trust_leaf: list[bool] = []

            class FakeClient:
                def __init__(self, *, trust_leaf=True, **kwargs):
                    seen_trust_leaf.append(trust_leaf)

                def close(self):
                    return None

                def request(self, method, path, **kwargs):
                    if method == "GET" and "device_management_service/alarm_query" in path:
                        dm_reads["n"] += 1
                        status = "open" if dm_reads["n"] == 1 else "acknowledged"
                        return {
                            "status": 200,
                            "appError": None,
                            "appErrorObj": None,
                            "exc": None,
                            "json": {"values": [{"id": 101, "code": "DTA-1", "device": {"id": 7}, "status": status, "version": 1, "lastSampledAt": now - 25.0}]},
                        }
                    if method == "POST" and "device-management" in path:
                        return {
                            "status": 200,
                            "appError": json.dumps(err_payload, ensure_ascii=False, separators=(",", ":")),
                            "appErrorObj": None,
                            "exc": None,
                            "json": {"error": err_payload},
                        }
                    if method == "GET" and "member_loyalty_service/creditReward_query" in path:
                        ml_reads["n"] += 1
                        status = "pending" if ml_reads["n"] == 1 else "issued"
                        return {
                            "status": 200,
                            "appError": None,
                            "appErrorObj": None,
                            "exc": None,
                            "json": {"values": [{"id": 201, "externalOrderNo": "EXT-1", "status": status, "version": 1}]},
                        }
                    if method == "POST" and "member-loyalty" in path:
                        return {
                            "status": 200,
                            "appError": json.dumps(err_payload, ensure_ascii=False, separators=(",", ":")),
                            "appErrorObj": None,
                            "exc": None,
                            "json": {"error": err_payload},
                        }
                    if method == "GET" and "inventory_catalog_service/storeInventory_query" in path:
                        return {"status": 403, "appError": None, "appErrorObj": None, "exc": None, "json": {}}
                    return {"status": 200, "appError": None, "appErrorObj": None, "exc": None, "json": {"values": []}}

            with mock.patch.object(soak_reconciler.sc, "KeepAliveClient", FakeClient):
                rep = soak_reconciler.reconcile_once(state, min_age_seconds=5.0)
            self.assertEqual(seen_trust_leaf, [False])
            self.assertTrue(rep["allPassed"], msg=rep["failures"])
            self.assertEqual(rep["checks"]["dm"]["concurrentSkips"], 1)
            self.assertEqual(rep["checks"]["ml"]["concurrentSkips"], 1)

    def test_f02_record_event_status_classification_matrix(self) -> None:
        agg = soak_runner.new_event_agg(include_latencies=True)
        events = [
            ("A", 0, 200, 0, 5.0, 0, None),
            ("B", 0, 200, 0, 6.0, 1, "biz error"),
            ("C2", 0, 200, 0, 7.0, 1, '{"code":19,"message":"ssi"}'),
            ("C2", 0, 409, 0, 8.0, 1, "{'code': 19, 'message': 'conflict'}"),
            ("D_BURST", 1, 429, 1, 9.0, 0, None),
            ("A", 0, 400, 0, 10.0, 0, "bad req"),
            ("A", 0, 401, 0, 10.0, 1, "unauth"),
            ("A", 0, 403, 0, 10.0, 0, "forbidden"),
            ("A", 0, 404, 0, 10.0, 1, "not found"),
            ("C2", 0, 409, 0, 10.0, 1, "non-ssi conflict"),
            ("D_READ", 0, 429, 0, 10.0, 0, "unexp 429"),
            ("A", 0, 500, 0, 11.0, 1, "server err"),
            ("C2", 0, 503, 0, 12.0, 1, "could not serialize access"),
            ("A", 0, 0, 0, 13.0, 1, "timeout"),
            ("A", 0, 100, 0, 14.0, 0, None),
            ("A", 0, 302, 0, 15.0, 0, None),
        ]
        for ev in events:
            soak_runner.classify_and_record_event(agg, ev, keep_lat=True)

        self.assertEqual(agg["total"], len(events))
        self.assertEqual(agg["ok"], 1)
        self.assertEqual(agg["s429Expected"], 1)
        self.assertEqual(agg["s4xxUnexpected"], 6)
        self.assertEqual(agg["s5xxUnexpected"], 2)
        self.assertEqual(agg["s5xxSsiCascade"], 1)
        self.assertEqual(agg["transportErr"], 1)
        self.assertEqual(agg["ssiConflicts"], 2)
        self.assertEqual(agg["nonSsiAppErrors"], 3)
        self.assertEqual(agg["appErrors"], 5)
        self.assertEqual(len(agg["latencies"]), len(events))
        for grp, g in agg["byGroup"].items():
            self.assertEqual(
                g["total"],
                g["ok"] + g["s429Exp"] + g["s4xxUnexp"] + g["s5xxUnexp"] + g["err"],
                msg=f"group invariant broken for {grp}: {g}",
            )

    def test_f03_provision_refresh_only_uses_cached_env_and_ca_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            secrets_dir = state / "secrets"
            self._write_private_file(secrets_dir / "ca.crt", "dummy-ca")
            ops_cache = {}
            for app_key, op_cfg in soak_provision.SOAK_OPERATORS.items():
                self._write_private_file(secrets_dir / op_cfg["passwordFile"], "dummy-pw")
                ops_cache[app_key] = {"clientId": f"cid-{app_key}"}
            (state / "bootstrap").mkdir(parents=True, exist_ok=True)
            (state / "bootstrap/soak-provision-summary.json").write_text(
                json.dumps({
                    "baseUrl": "https://custom.tenant.test",
                    "apmUrl": "https://apm.tenant.test",
                    "namespace": "tenant-a",
                    "operators": ops_cache,
                }),
                encoding="utf-8",
            )

            import common.deploy_runtime as dr

            seen_ssl: list[tuple[Path, bool]] = []
            seen_pkce: list[tuple[str, str, str]] = []

            def fake_ssl(ca_file, trust_leaf=False):
                seen_ssl.append((Path(ca_file), trust_leaf))
                return object()

            def fake_pkce(base_url, ssl_ctx, *, namespace, redirect_uri, **kwargs):
                seen_pkce.append((base_url, namespace, redirect_uri))
                return "hdr.eyJpYXQiOjEwMCwiZXhwIjozNzAwfQ.sig"

            with mock.patch.object(dr, "make_ssl_context", side_effect=fake_ssl), \
                 mock.patch.object(dr, "acquire_pkce_access_token", side_effect=fake_pkce):
                rc = soak_provision.main(["--state-dir", str(state), "--target-address", "10.0.0.10", "--refresh-only"])
            self.assertEqual(rc, 0)
            self.assertEqual(seen_ssl, [(secrets_dir / "ca.crt", False)])
            self.assertEqual(len(seen_pkce), len(soak_provision.SOAK_OPERATORS))
            self.assertEqual(
                set(seen_pkce),
                {("https://custom.tenant.test", "tenant-a", "https://custom.tenant.test/oauth/callback")},
            )

            # Explicit CLI flags override cached values
            seen_pkce.clear()
            with mock.patch.object(dr, "make_ssl_context", side_effect=fake_ssl), \
                 mock.patch.object(dr, "acquire_pkce_access_token", side_effect=fake_pkce):
                rc2 = soak_provision.main([
                    "--state-dir", str(state),
                    "--target-address", "10.0.0.10",
                    "--base-url", "https://override.tenant.test",
                    "--namespace", "tenant-b",
                    "--refresh-only",
                ])
            self.assertEqual(rc2, 0)
            self.assertEqual(
                set(seen_pkce),
                {("https://override.tenant.test", "tenant-b", "https://override.tenant.test/oauth/callback")},
            )

    def test_f04_reconciler_blocks_stale_dm_and_vmi_short_circuit(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._build_reconcile_state(state, [
                {"type": "dm_telemetry_breach", "ts": now - 30.0, "deviceId": 7},
                {"type": "vmi_stock_movement", "ts": now - 30.0, "lineNo": "VMI-MV-NEW-1"},
                {"type": "vmi_repl_line", "ts": now - 30.0, "itemCode": "VMI-RL-NEW-1"},
            ])
            derived_rl = soak_common.derived_effect_identity("VMI-RL-", ["dep-vmi", "VMI-RL-NEW-1"])

            dm_payload = {"values": [{
                "id": 10,
                "code": "DTA-OLD",
                "device": {"id": 7},
                "status": "resolved",
                "lastSampledAt": now - 3600.0,
                "occurredAt": now - 3600.0,
                "createdAt": now - 3600.0,
                "updatedAt": now - 5.0,  # bumped by reconciler, MUST NOT fake CreateEffect freshness
            }]}
            vmi_payload = {"values": [
                {"id": 20, "alertCode": "VMI-MV-OLD-1", "message": "old movement 1", "lastOccurredAt": now - 3600.0, "createdAt": now - 3600.0},
                {"id": 21, "alertCode": "VMI-RL-OLD-1", "message": "old repl 1", "lastOccurredAt": now - 3600.0, "createdAt": now - 3600.0},
            ]}

            class FakeClient:
                def __init__(self, **kwargs):
                    return None

                def close(self):
                    return None

                def request(self, method, path, **kwargs):
                    if "device_management_service/alarm_query" in path:
                        return {"status": 200, "appError": None, "appErrorObj": None, "exc": None, "json": dm_payload}
                    if "store_inventory_service/inventoryAlert_query" in path:
                        return {"status": 200, "appError": None, "appErrorObj": None, "exc": None, "json": vmi_payload}
                    if "inventory_catalog_service/storeInventory_query" in path:
                        return {"status": 403, "appError": None, "appErrorObj": None, "exc": None, "json": {}}
                    return {"status": 200, "appError": None, "appErrorObj": None, "exc": None, "json": {"values": []}}

            # Round 1: stale DM alarm (even with fresh updatedAt) + 2 historical VMI alerts MUST FAIL
            with mock.patch.object(soak_reconciler.sc, "KeepAliveClient", FakeClient):
                rep1 = soak_reconciler.reconcile_once(state, min_age_seconds=5.0)
            self.assertFalse(rep1["allPassed"])
            joined = " | ".join(rep1["failures"])
            self.assertIn("dm_alarm_stale_or_missing", joined)
            self.assertIn("vmi_movement_alert_missing:VMI-MV-NEW-1", joined)
            self.assertIn("vmi_repl_alert_missing:VMI-RL-NEW-1", joined)

            # Round 2: fresh converged DM alarm + fresh converged VMI-MV (message overwritten by resolve) + derived VMI-RL MUST PASS
            (state / "telemetry/pending_reconcile.jsonl").write_text(
                "\n".join(json.dumps(it) for it in [
                    {"type": "dm_telemetry_breach", "ts": now - 25.0, "deviceId": 7},
                    {"type": "vmi_stock_movement", "ts": now - 25.0, "lineNo": "VMI-MV-NEW-2"},
                    {"type": "vmi_repl_line", "ts": now - 25.0, "itemCode": "VMI-RL-NEW-1"},
                ]) + "\n",
                encoding="utf-8",
            )
            (state / "telemetry/reconcile_cursor.json").unlink(missing_ok=True)
            dm_payload["values"] = [{
                "id": 12,
                "code": "DTA-FRESH",
                "device": {"id": 7},
                "status": "resolved",
                "lastSampledAt": now - 20.0,
            }]
            vmi_payload["values"] = [
                {"id": 25, "alertCode": "VMI-MV-CONVERGED", "createdBy": "scripteffect:stockMovement.alert", "message": "恢复平稳", "lastOccurredAt": now - 20.0},
                {"id": 26, "alertCode": derived_rl, "message": "repl alert"},
            ]
            with mock.patch.object(soak_reconciler.sc, "KeepAliveClient", FakeClient):
                rep2 = soak_reconciler.reconcile_once(state, min_age_seconds=5.0)
            self.assertTrue(rep2["allPassed"], msg=rep2["failures"])
            cursor = json.loads((state / "telemetry/reconcile_cursor.json").read_text(encoding="utf-8"))
            self.assertEqual(cursor["dmMaxAlarmId"], 12)
            self.assertEqual(cursor["vmiMvMaxAlertId"], 25)

            # Round 3: CreateEffect stalls (no new IDs, timestamps older than new breaches) MUST FAIL
            with (state / "telemetry/pending_reconcile.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "dm_telemetry_breach", "ts": now + 60.0, "deviceId": 7}) + "\n")
                fh.write(json.dumps({"type": "vmi_stock_movement", "ts": now + 60.0, "lineNo": "VMI-MV-NEW-3"}) + "\n")
                fh.write(json.dumps({"type": "vmi_repl_line", "ts": now + 60.0, "itemCode": "VMI-RL-NEW-3"}) + "\n")
            with mock.patch.object(soak_reconciler.sc, "KeepAliveClient", FakeClient), \
                 mock.patch.object(soak_reconciler.time, "time", return_value=now + 120.0):
                rep3 = soak_reconciler.reconcile_once(state, min_age_seconds=5.0)
            self.assertFalse(rep3["allPassed"])
            joined3 = " | ".join(rep3["failures"])
            self.assertIn("dm_alarm_stale_or_missing", joined3)
            self.assertIn("vmi_movement_alert_missing:VMI-MV-NEW-3", joined3)
            self.assertIn("vmi_repl_alert_missing:VMI-RL-NEW-3", joined3)

    def test_f05_ssh_telemetry_uses_run_remote_bash_and_disables_pubkey(self) -> None:
        calls = {"n": 0}

        def fake_run(host, pw, script, *, user="root", timeout=60):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient ssh error")
            return 'noise\n{"rootFreeBytes": 123456}\n'

        with mock.patch.object(soak_observer, "run_remote_bash", side_effect=fake_run), \
             mock.patch.object(soak_observer.time, "sleep", return_value=None):
            data = soak_observer._collect_ssh_telemetry("10.0.0.10", "dummy-pw", ssh_user="ops")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(data["rootFreeBytes"], 123456)

        spawned: dict[str, object] = {}

        class FakeChild:
            def __init__(self, program, args, **kwargs):
                spawned["program"] = program
                spawned["args"] = args
                spawned["force_closed"] = False
                self.before = ""
                self.exitstatus = 0

            def expect(self, patterns):
                return 2  # TIMEOUT

            def close(self, force=False):
                if force:
                    spawned["force_closed"] = True

        fake_pexpect = types.SimpleNamespace(spawn=FakeChild, EOF=object(), TIMEOUT=object())
        with mock.patch.dict(sys.modules, {"pexpect": fake_pexpect}):
            with self.assertRaises(RuntimeError):
                pg_apm_common.run_remote_bash("10.0.0.10", "dummy-pw", "echo ok", user="ops", timeout=15)
        self.assertEqual(spawned["program"], "ssh")
        args = list(spawned["args"])  # type: ignore[arg-type]
        self.assertIn("PubkeyAuthentication=no", args)
        self.assertIn("base64 -d | bash", args[-1])
        self.assertTrue(spawned["force_closed"])

    def test_f06_resolve_tls_ca_and_trust_leaf_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                soak_common.resolve_tls_ca(state)

            tls_path = self._write_private_file(state / "secrets/tls.crt", "leaf")
            self.assertEqual(soak_common.resolve_tls_ca(state), (tls_path, True))

            ca_path = self._write_private_file(state / "secrets/ca.crt", "ca")
            self.assertEqual(soak_common.resolve_tls_ca(state), (ca_path, False))

            tls_path.unlink()
            self.assertEqual(soak_common.resolve_tls_ca(state), (ca_path, False))

            with mock.patch.object(soak_common, "build_ssl_context", return_value=None) as mock_ctx:
                soak_common.KeepAliveClient(
                    base_url="https://panel.example.test",
                    target_address="10.0.0.10",
                    ca_file=ca_path,
                    trust_leaf=False,
                )
            mock_ctx.assert_called_once_with(ca_file=str(ca_path), trust_leaf=False)

            # soak_observer.collect_sample accepts ca.crt only (no tls.crt) and sets trust_leaf=False
            self._write_private_file(state / "secrets/ssh-password", "dummy-ssh")
            (state / "bootstrap").mkdir(parents=True, exist_ok=True)
            (state / "bootstrap/soak-provision-summary.json").write_text(
                json.dumps({"targetAddress": "10.0.0.10", "apmUrl": "https://apm.example.test"}),
                encoding="utf-8",
            )
            prom_kwargs: dict[str, object] = {}

            class FakeProm:
                def __init__(self, url, **kwargs):
                    prom_kwargs.update(kwargs)

                def query(self, expr, at_ts=None):
                    return {"result": []}

            with mock.patch.object(soak_observer, "PrometheusClient", FakeProm), \
                 mock.patch.object(soak_observer, "_collect_ssh_telemetry", return_value={
                     "rootFreeBytes": 20 * 1024**3,
                     "pgDataFreeBytes": 20 * 1024**3,
                     "containers": {"magicbase": {"running": True, "restartCount": 0, "oomKilled": False}},
                 }):
                sample = soak_observer.collect_sample(state)
            self.assertFalse(sample["circuitBreaker"]["abort"])
            self.assertEqual(prom_kwargs["ca_file"], str(ca_path))
            self.assertFalse(prom_kwargs["trust_leaf"])


if __name__ == "__main__":
    unittest.main()
