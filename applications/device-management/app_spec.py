#!/usr/bin/env python3
"""Unified application specification and lifecycle adapters for device-management."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
APP_DIR = Path(__file__).resolve().parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

APP_KEY = "device-management"

APP_SPEC: dict[str, Any] = {
    "key": APP_KEY,
    "uuid": "91bc30d3ee955b09b75fdaffc0231e25",
    "showName": "设备管理",
    "pkgPrefix": "deviceManagement",
    "instanceKey": "device-management",
    "instanceName": "设备管理模拟实例",
    "serviceKeys": ("device_management_service",),
    "serviceDescription": "设备台账、遥测采集、阈值告警与维护记录统一接入服务",
    "storageRequired": True,
    "preferredEndpointTemplate": "collector",
    "operatorTokenConfig": {
        "summaryKey": "dmOperator",
        "account": "dm-sim-operator",
        "preferredTemplates": ("operator",),
        "requiredTemplates": ("operator", "master-data"),
        "pkceClientName": "dm-sim-pkce-client",
        "tokenFilename": "dm-operator.token",
    },
    "packageTool": "applications/device-management/tooling/package_tool.py",
    "simulatorEntrypoint": "applications/device-management/tooling/simulator.py",
}

MQTT_SPEC: dict[str, Any] = {
    "showName": "设备管理",
    "instanceKey": "device-management",
    "pkgPath": "deviceManagement",
    "serviceKeys": ("device_management_simulation", "device_management_service"),
    "defaultKeyFiles": {"primary": "device-management.api-key"},
    "suitableData": {
        "telemetry": "appendOnly IoT sensor stream + threshold-alarms CreateEffect",
        "maintenance": "appendOnly mobile/edge inspection & repair reports",
    },
    "inboundTopics": (
        "device/query",
        "telemetry/create",
        "maintenance/create",
        "alarm/query",
    ),
    "outboundEvents": ("telemetry/created", "maintenance/created"),
    "negativeProbes": ("alarm/create", "device/action/retire"),
    "protocols": ["5.0", "3.1.1"],
}


def e2e_preflight(model_root: Path) -> dict[str, Any]:
    from common.e2e_runtime import verify_package_bundle

    tooling_dir = APP_DIR / "tooling"
    if str(tooling_dir) not in sys.path:
        sys.path.insert(0, str(tooling_dir))
    import validate_threshold_candidate as dm_validator
    from simulator.config import configure
    from simulator.plan import build as build_sim_plan

    bundle = verify_package_bundle(model_root)
    facts = dm_validator.validate(model_root, APP_DIR)
    replay_cfg = configure(
        "https://panel.local.vpc/api/v1/gateway/services/device_management_service",
        "~/nonexistent-dry-run-key",
        "~/nonexistent-dry-run-dir",
        "AABBCCDDEEFF",
        scenario="replay-v3",
    )
    replay_plan = build_sim_plan(replay_cfg)
    return {
        "app": APP_KEY,
        "bundle": bundle,
        "definitionChecks": facts,
        "replayPlan": {
            "scenario": replay_plan["scenario"],
            "bootstrapSteps": len(replay_plan["bootstrap"]),
            "backfillSteps": len(replay_plan["backfill"]),
        },
        "status": "offline-preflight-passed",
    }


def e2e_live(args: argparse.Namespace, run_subprocess) -> dict[str, Any]:
    if not args.dm_config:
        raise ValueError("--dm-config is required for live device-management verification")
    dm_sim = APP_DIR / "tooling/simulator.py"
    mode_cmd = [sys.executable, "-I", str(dm_sim), args.dm_command, "--config", str(args.dm_config)]
    if args.dm_command in ("collect", "live-stream", "run"):
        mode_cmd.extend(["--cycles", str(args.cycles)])
    res = run_subprocess(mode_cmd, MAGIC_TEST_ROOT)
    verify_res = None
    if res["returncode"] == 0 and args.dm_command != "verify":
        verify_res = run_subprocess(
            [sys.executable, "-I", str(dm_sim), "verify", "--config", str(args.dm_config)],
            MAGIC_TEST_ROOT,
        )
    passed = res["returncode"] == 0 and (verify_res is None or verify_res["returncode"] == 0)
    return {
        "primary": res,
        "verify": verify_res,
        "passed": passed,
    }


def deploy_seed_and_verify(
    *,
    action: str,
    base_url: str,
    state_dir: Path,
    secrets_dir: Path,
    services_info: dict[str, dict[str, Any]],
    ca_file: Path | None,
    trust_leaf: bool,
    cycles: int,
    anchor_utc: str | None,
    reuse_existing: bool,
    env: dict[str, str],
    run_subprocess,
    ensure_private_dir,
    sim_tls_args_for_dm,
    sim_tls_args_default,
    bootstrap_error_cls,
) -> dict[str, Any]:
    del anchor_utc, reuse_existing, sim_tls_args_default
    dm_tool = APP_DIR / "tooling/simulator.py"
    runs_dir = ensure_private_dir(state_dir / "runs")
    dm_run_dir = runs_dir / "device-management"
    dm_cfg = dm_run_dir / "config.json"
    dm_key_file = (
        Path(services_info["device-management"]["apiKeyFile"])
        if "device-management" in services_info
        else (secrets_dir / "device-management.api-key")
    )
    dm_svc_key = services_info.get("device-management", {}).get("serviceKey", "device_management_service")
    dm_svc_url = f"{base_url}/api/v1/gateway/services/{dm_svc_key}"

    if action in ("seed-data", "all"):
        if not dm_cfg.exists():
            init_cmd = [
                sys.executable, "-B", str(dm_tool), "init",
                "--scenario", "live-stream-v1",
                "--api-key-file", str(dm_key_file),
                "--run-dir", str(dm_run_dir),
                "--service-url", dm_svc_url,
                *sim_tls_args_for_dm(base_url, ca_file, trust_leaf),
            ]
            dm_tok_file = secrets_dir / "dm-operator.token"
            if dm_tok_file.exists():
                init_cmd.extend([
                    "--action-url", f"{base_url}/api/v1/apps/entity/action/execute/",
                    "--action-token-file", str(dm_tok_file),
                ])
            run_subprocess(init_cmd, env)
        run_subprocess([sys.executable, "-B", str(dm_tool), "seed", "--config", str(dm_cfg)], env)
        run_subprocess([sys.executable, "-B", str(dm_tool), "backfill", "--config", str(dm_cfg)], env)
        run_subprocess([sys.executable, "-B", str(dm_tool), "live-stream", "--config", str(dm_cfg), "--cycles", str(cycles)], env)

    if action in ("verify", "all"):
        if not dm_cfg.exists():
            raise bootstrap_error_cls(f"missing device-management config for verify: {dm_cfg}")
        run_subprocess([sys.executable, "-B", str(dm_tool), "verify", "--config", str(dm_cfg)], env)
    return {"runDir": str(dm_run_dir), "serviceUrl": dm_svc_url}
