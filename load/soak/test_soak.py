#!/usr/bin/env python3
"""Offline unit tests for load/soak parameterized suite."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.soak import check_telemetry, soak_common, soak_observer, soak_provision, soak_report, soak_runner  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
