#!/usr/bin/env python3
"""Shared simulated-application offline preflight and live E2E orchestrator."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

COMMON_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = COMMON_DIR.parent
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_registry import APP_ORDER, load_app_spec_module, parse_apps
from common.platform_paths import resolve_app_model_root, resolve_platform_root

ALL_APPS = APP_ORDER


def load_module(alias: str, path: Path):
    parent = str(path.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec = importlib.util.spec_from_file_location(alias, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"failed to load module from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def verify_package_bundle(model_root: Path) -> dict:
    """Verify authoritative package.zip exists and matches its SHA256SUMS."""
    package_dir = model_root / "package"
    zip_path = package_dir / "package.zip"
    sums_path = package_dir / "SHA256SUMS"
    if not zip_path.is_file() or not sums_path.is_file():
        raise FileNotFoundError(f"missing package bundle or SHA256SUMS under {package_dir}")
    lines = [line.strip() for line in sums_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    expected = None
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and Path(parts[-1]).name == "package.zip":
            expected = parts[0].lower()
            break
    if not expected:
        raise ValueError(f"SHA256SUMS missing package.zip entry: {sums_path}")
    actual = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
    if actual != expected:
        raise ValueError(f"package.zip SHA-256 mismatch under {package_dir}: expected {expected}, got {actual}")
    return {
        "packageDir": str(package_dir),
        "packageSha256": actual,
        "sizeBytes": zip_path.stat().st_size,
    }


def run_dry_run(platform_root: Path, apps: list[str]) -> dict:
    results = {}
    for app in apps:
        model_root = resolve_app_model_root(app, platform_root)
        mod = load_app_spec_module(app)
        results[app] = mod.e2e_preflight(model_root)
    return {
        "schemaVersion": "magic.apps-e2e/v1",
        "mode": "dry-run",
        "executedAtUtc": datetime.now(timezone.utc).isoformat(),
        "platformRoot": str(platform_root),
        "apps": results,
        "liveExecuted": False,
        "passed": True,
    }


def _run_subprocess(cmd: list[str], cwd: Path) -> dict:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return {
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stdoutTail": proc.stdout.splitlines()[-20:],
        "stderrTail": proc.stderr.splitlines()[-20:],
    }


def _strip_raw_stdout(value):
    """Strip bulky full stdout after app_spec has parsed structured summaries."""
    if isinstance(value, dict):
        return {k: _strip_raw_stdout(v) for k, v in value.items() if k != "stdout"}
    if isinstance(value, list):
        return [_strip_raw_stdout(v) for v in value]
    return value


def run_live(args: argparse.Namespace, platform_root: Path, apps: list[str]) -> dict:
    preflight = run_dry_run(platform_root, apps)
    live_results = {}
    overall_passed = True

    for app in apps:
        mod = load_app_spec_module(app)
        res = mod.e2e_live(args, _run_subprocess)
        overall_passed = overall_passed and bool(res.get("passed"))
        live_results[app] = _strip_raw_stdout(res)

    return {
        "schemaVersion": "magic.apps-e2e/v1",
        "mode": "live",
        "executedAtUtc": datetime.now(timezone.utc).isoformat(),
        "platformRoot": str(platform_root),
        "preflight": preflight["apps"],
        "live": live_results,
        "liveExecuted": True,
        "passed": overall_passed,
    }


def default_output_dir() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    return MAGIC_TEST_ROOT / "reports/applications" / f"{stamp}-apps-e2e"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform-root", type=Path, help="path to magicPlatform checkout")
    parser.add_argument("--output-dir", type=Path, help="directory for E2E summary report (never overwrites existing summary)")
    parser.add_argument("--apps", default=",".join(ALL_APPS), help="all or comma-separated list from device-management,chess-room-booking,vendor-managed-inventory,member-loyalty")
    parser.add_argument("--dry-run", action="store_true", help="run offline model/package/fixture preflight without live calls")
    parser.add_argument("--cycles", type=int, default=4, help="simulation cycles for live-stream runs")
    parser.add_argument("--dm-config", type=Path, help="device-management simulator config.json for live run")
    parser.add_argument("--dm-command", choices=("replay", "live-stream", "run", "verify"), default="replay")
    parser.add_argument("--crb-mode", choices=("seed", "replay", "live-stream"), default="replay")
    parser.add_argument("--crb-gateway-url", default="https://panel.local.vpc/api/v1/gateway/services/chess_room_booking_simulation")
    parser.add_argument("--crb-action-url", default="https://panel.local.vpc/api/v1/apps/entity/action/execute/")
    parser.add_argument("--crb-state-dir", type=Path, help="chess-room-booking simulator state directory")
    parser.add_argument("--crb-api-key-file", type=Path, help="chess-room-booking Gateway API key file (0600)")
    parser.add_argument("--crb-action-token-file", type=Path, help="chess-room-booking Apps Bearer token file (0600)")
    parser.add_argument("--crb-anchor-utc", default=None)
    parser.add_argument("--crb-run-id", default=None)
    parser.add_argument("--crb-wait-seconds", type=int, default=60)
    parser.add_argument("--vendor-managed-inventory-mode", choices=("seed", "replay", "live-stream"), default="replay")
    parser.add_argument("--vendor-managed-inventory-service-map", type=Path, help="vendor-managed-inventory 4-domain service-map JSON")
    parser.add_argument("--vendor-managed-inventory-action-url", default="https://panel.local.vpc/api/v1/apps/entity/action/execute/")
    parser.add_argument("--vendor-managed-inventory-state-dir", type=Path, help="vendor-managed-inventory simulator state directory")
    parser.add_argument("--vendor-managed-inventory-action-token-file", type=Path, help="vendor-managed-inventory Apps Bearer token file (0600)")
    parser.add_argument("--ml-mode", choices=("seed", "replay", "live-stream"), default="replay")
    parser.add_argument("--ml-gateway-url", default="https://panel.local.vpc/api/v1/gateway/services/member_loyalty_service")
    parser.add_argument("--ml-action-url", default="https://panel.local.vpc/api/v1/apps/entity/action/execute/")
    parser.add_argument("--ml-state-dir", type=Path, help="member-loyalty simulator state directory")
    parser.add_argument("--ml-api-key-file", type=Path, help="member-loyalty Gateway API key file (0600)")
    parser.add_argument("--ml-action-token-file", type=Path, help="member-loyalty Apps Bearer token file (0600)")
    parser.add_argument("--ml-vmi-store-codes", default=None, help="optional comma-separated VMI store codes injected into member-loyalty plan")
    parser.add_argument("--ca-file", type=Path, help="TLS CA / leaf certificate file")
    parser.add_argument("--trust-leaf", action="store_true")
    args = parser.parse_args(argv)

    apps = parse_apps(args.apps)
    platform_root = resolve_platform_root(args.platform_root)
    out_dir = (args.output_dir or default_output_dir()).expanduser().resolve()
    summary_path = out_dir / "e2e-summary.json"
    if summary_path.exists():
        raise FileExistsError(f"refusing to overwrite existing report: {summary_path}")

    if args.dry_run:
        report = run_dry_run(platform_root, apps)
    else:
        report = run_live(args, platform_root, apps)

    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
