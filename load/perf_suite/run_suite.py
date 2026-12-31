#!/usr/bin/env python3
"""Unified short-burst multi-scenario performance suite orchestrator."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
RUN_LOAD = MAGICTEST_DIR / "load/run_load.py"
REFRESH_TOKEN = Path(__file__).resolve().parent / "refresh_token.py"
GZIP_PROBE = Path(__file__).resolve().parent / "run_gzip_probe.py"


def build_suite_plan(
    state_dir: Path,
    meta: dict[str, Any],
    *,
    batch: str = "all",
    skip_gzip: bool = False,
    include_unthrottled_gateway: bool = False,
    cold_tls_target: str = "branding",
) -> list[dict[str, Any]]:
    """Build ordered scenario commands without executing network/SSH calls."""
    if cold_tls_target not in ("branding", "apps-entity"):
        raise ValueError(f"Unsupported cold_tls_target: {cold_tls_target!r}")
    base_url = str(meta["baseUrl"]).rstrip("/")
    apm_url = str(meta.get("apmUrl") or "").rstrip("/")
    target = str(meta["targetAddress"])
    ca_file = str(meta.get("caFile") or (state_dir / "secrets/tls.crt"))
    trust_leaf = bool(meta.get("trustLeaf", Path(ca_file).name == "tls.crt"))
    dep_id = str(meta["crbDeploymentId"])
    entity_url = (
        f"{base_url}/api/v1/apps/entity/values/"
        f"?application=chess-room-booking&deploymentId={dep_id}&entity=room&_pageNum=1&_pageSize=20"
    )
    reports = state_dir / "reports"
    secrets = state_dir / "secrets"

    def _tls_args() -> list[str]:
        out = ["--target-address", target, "--ca-file", ca_file]
        if trust_leaf:
            out.append("--trust-leaf")
        return out

    def _apm_args(idle_s: int = 0, settle_s: int = 15) -> list[str]:
        if not apm_url:
            return []
        return [
            "--apm-url", f"{apm_url}/prometheus/",
            "--require-apm",
            "--apm-idle-seconds", str(idle_s),
            "--apm-settle-seconds", str(settle_s),
        ]

    steps: list[dict[str, Any]] = []
    if batch in ("a", "all"):
        steps.append({
            "id": "01-portal-static",
            "batch": "a",
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", f"{base_url}/portal/",
                "--auth-mode", "public",
                *_tls_args(),
                "--mode", "step", "--concurrency", "4,16,32,64", "--duration", "20",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=30, settle_s=15),
                "--output", str(reports / "01-portal-static"),
            ],
        })
        steps.append({
            "id": "02-public-branding",
            "batch": "a",
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", f"{base_url}/api/v1/web/branding/",
                "--auth-mode", "public",
                *_tls_args(),
                "--mode", "step", "--concurrency", "4,16,32,64", "--duration", "25",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=0, settle_s=15),
                "--output", str(reports / "02-public-branding"),
            ],
        })
        steps.append({
            "id": "03-apps-runtime-read",
            "batch": "a",
            "preRefresh": [sys.executable, "-B", str(REFRESH_TOKEN), "--state-dir", str(state_dir)],
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", f"{base_url}/api/v1/apps/application/runtimes/chess-room-booking?deploymentId={dep_id}",
                "--auth-mode", "bearer", "--secret-file", str(secrets / "crb-perf-read.token"),
                *_tls_args(),
                "--mode", "step", "--concurrency", "2,4,8,16,32", "--duration", "30",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=0, settle_s=15),
                "--output", str(reports / "03-apps-runtime-read"),
            ],
        })
        if not skip_gzip:
            steps.append({
                "id": "03b-apps-runtime-read-gzip",
                "batch": "a",
                "cmd": [
                    sys.executable, "-B", str(GZIP_PROBE),
                    "--state-dir", str(state_dir),
                    "--concurrency", "8,16,32",
                    "--duration", "20",
                    "--output", str(reports / "03b-apps-runtime-read-gzip"),
                ],
            })

    if batch in ("b", "all"):
        gw_url = f"{base_url}/api/v1/gateway/services/device_management_service/device_query?_pageNum=1&_pageSize=20"
        steps.append({
            "id": "04-apps-entity-read",
            "batch": "b",
            "preRefresh": [sys.executable, "-B", str(REFRESH_TOKEN), "--state-dir", str(state_dir)],
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", entity_url,
                "--auth-mode", "bearer", "--secret-file", str(secrets / "crb-perf-read.token"),
                *_tls_args(),
                "--mode", "step", "--concurrency", "4,8,16,32", "--duration", "25",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=0, settle_s=15),
                "--output", str(reports / "04-apps-entity-read"),
            ],
        })
        steps.append({
            "id": "04b-apps-entity-read-c64",
            "batch": "b",
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", entity_url,
                "--auth-mode", "bearer", "--secret-file", str(secrets / "crb-perf-read.token"),
                *_tls_args(),
                "--mode", "step", "--concurrency", "64", "--duration", "25",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=0, settle_s=15),
                "--output", str(reports / "04b-apps-entity-read-c64"),
            ],
        })
        steps.append({
            "id": "05-gateway-device-read",
            "batch": "b",
            "cmd": [
                sys.executable, "-B", str(RUN_LOAD),
                "--url", gw_url,
                "--auth-mode", "apikey", "--secret-file", str(secrets / "device-management.api-key"),
                *_tls_args(),
                "--mode", "step", "--concurrency", "4,8,16,32", "--duration", "25",
                "--connection-mode", "keep-alive", "--worker-mode", "process",
                *_apm_args(idle_s=0, settle_s=15),
                "--output", str(reports / "05-gateway-device-read"),
            ],
        })
        if include_unthrottled_gateway:
            # Explicit opt-in only: caller must adjust Gateway publication quota via public API first.
            steps.append({
                "id": "05b-gateway-device-read-unthrottled",
                "batch": "b",
                "requiresManualQuotaChange": True,
                "cmd": [
                    sys.executable, "-B", str(RUN_LOAD),
                    "--url", gw_url,
                    "--auth-mode", "apikey", "--secret-file", str(secrets / "device-management.api-key"),
                    *_tls_args(),
                    "--mode", "step", "--concurrency", "4,8,16,32,64", "--duration", "25",
                    "--connection-mode", "keep-alive", "--worker-mode", "process",
                    *_apm_args(idle_s=0, settle_s=15),
                    "--output", str(reports / "05b-gateway-device-read-unthrottled"),
                ],
            })
        if cold_tls_target == "apps-entity":
            steps.append({
                "id": "06-cold-tls-compare",
                "batch": "b",
                "preRefresh": [sys.executable, "-B", str(REFRESH_TOKEN), "--state-dir", str(state_dir)],
                "cmd": [
                    sys.executable, "-B", str(RUN_LOAD),
                    "--url", entity_url,
                    "--auth-mode", "bearer", "--secret-file", str(secrets / "crb-perf-read.token"),
                    *_tls_args(),
                    "--mode", "steady", "--concurrency", "8", "--duration", "30",
                    "--connection-mode", "cold-tls", "--worker-mode", "process",
                    *_apm_args(idle_s=0, settle_s=15),
                    "--output", str(reports / "06-cold-tls-compare"),
                ],
            })
        else:
            steps.append({
                "id": "06-cold-tls-compare",
                "batch": "b",
                "cmd": [
                    sys.executable, "-B", str(RUN_LOAD),
                    "--url", f"{base_url}/api/v1/web/branding/",
                    "--auth-mode", "public",
                    *_tls_args(),
                    "--mode", "step", "--concurrency", "8,16", "--duration", "20",
                    "--connection-mode", "cold-tls", "--worker-mode", "process",
                    *_apm_args(idle_s=0, settle_s=10),
                    "--output", str(reports / "06-cold-tls-compare"),
                ],
            })
    return steps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--meta", type=Path, default=None)
    parser.add_argument("--batch", choices=("a", "b", "all"), default="all")
    parser.add_argument("--skip-gzip", action="store_true")
    parser.add_argument(
        "--include-unthrottled-gateway",
        action="store_true",
        help="Include 05b unthrottled gateway step (off by default to keep default quotas untouched)",
    )
    parser.add_argument(
        "--cold-tls-target",
        choices=("branding", "apps-entity"),
        default="branding",
        help="Target for 06-cold-tls-compare: branding (default public step c=8,16) or apps-entity (historical R18-R21 steady c=8 bearer comparison)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    meta_path = args.meta or (state_dir / "runs/meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    plan = build_suite_plan(
        state_dir,
        meta,
        batch=args.batch,
        skip_gzip=args.skip_gzip,
        include_unthrottled_gateway=args.include_unthrottled_gateway,
        cold_tls_target=args.cold_tls_target,
    )

    if args.dry_run:
        print(json.dumps({"dryRun": True, "batch": args.batch, "steps": plan}, ensure_ascii=False, indent=2))
        return 0

    for idx, step in enumerate(plan, 1):
        print(f"=== [{idx}/{len(plan)}] {step['id']} ===", flush=True)
        if step.get("preRefresh"):
            subprocess.run(step["preRefresh"], check=True)
        out_dir = state_dir / "reports" / step["id"]
        out_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(step["cmd"], check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
