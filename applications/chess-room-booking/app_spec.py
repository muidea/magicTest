#!/usr/bin/env python3
"""Unified application specification and lifecycle adapters for chess-room-booking."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
APP_DIR = Path(__file__).resolve().parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

APP_KEY = "chess-room-booking"

APP_SPEC: dict[str, Any] = {
    "key": APP_KEY,
    "uuid": "8e602de43d0f4a6294b531643b304a89",
    "showName": "棋牌室多商户预订",
    "pkgPrefix": "chessRoomBooking",
    "instanceKey": "chess-room-booking",
    "instanceName": "棋牌室预订模拟实例",
    "serviceKeys": ("chess_room_booking_simulation", "chess_room_booking_service"),
    "serviceDescription": "棋牌室商户门店、包间排程、预订订单与投诉工单统一接入服务",
    "storageRequired": True,
    "preferredEndpointTemplate": "channel-ingestor",
    "operatorTokenConfig": {
        "summaryKey": "crbOperator",
        "account": "crb-sim-operator",
        "allowAccountCliOverride": True,
        "preferredTemplates": ("platform-ops", "store-manager", "frontdesk"),
        "pkceClientName": "crb-sim-pkce-client",
        "tokenFilename": "crb-operator.token",
    },
    "actionVerifySpec": {
        "directScript": {
            "entity": "/chessRoomBooking/room",
            "action": "check-availability",
            "parameters": {"note": "verify-action"},
        },
        "applicationAction": {
            "action": "audit-pending-orders",
            "parameters": {},
        },
    },
    "packageTool": "applications/chess-room-booking/tooling/package_tool.py",
    "simulatorEntrypoint": "applications/chess-room-booking/tooling/simulation_tool.py",
}

MQTT_SPEC: dict[str, Any] = {
    "showName": "棋牌室多商户预订",
    "instanceKey": "chess-room-booking",
    "pkgPath": "chessRoomBooking",
    "serviceKeys": ("chess_room_booking_simulation", "chess_room_booking_service"),
    "defaultKeyFiles": {"primary": "chess-room-booking.api-key"},
    "suitableData": {
        "bookingIntake": "kiosk / multi-channel booking intake + dual CreateEffect (roomOccupancy + orderEvent)",
    },
    "inboundTopics": (
        "bookingOrder/query",
        "bookingOrder/create",
        "bookingIntake/create",
        "roomOccupancy/query",
        "orderEvent/query",
    ),
    "outboundEvents": ("bookingIntake/created",),
    "negativeProbes": ("roomOccupancy/create", "orderEvent/create"),
    "protocols": ["5.0", "3.1.1"],
}


def e2e_preflight(model_root: Path) -> dict[str, Any]:
    from common.e2e_runtime import load_module, verify_package_bundle

    crb_admission = load_module("crb_admission_contract", APP_DIR / "tooling/admission_contract.py")
    crb_fixture = load_module("crb_fixture_tool", APP_DIR / "tooling/fixture_tool.py")
    crb_package = load_module("crb_package_tool", APP_DIR / "tooling/package_tool.py")

    bundle = verify_package_bundle(model_root)
    profile = crb_package.validate_source(model_root)
    baseline = crb_fixture.create("2026-11-01T00:00:00Z")
    baseline_result = crb_fixture.validate(baseline, model_root)
    entities = [
        crb_package.read_json(p)
        for p in sorted((model_root / "definition/application/entities").glob("*.json"))
    ]
    replay_plan = crb_fixture.simulation_plan("2026-11-01T00:00:00Z", "dryrun-replay", mode="replay")
    plan_check = crb_admission.validate_plan(replay_plan, entities)
    return {
        "app": APP_KEY,
        "bundle": bundle,
        "profileRevision": profile.get("modelRevision") or crb_package.read_json(model_root / "definition/application/pages/definition.json")["modelRevision"],
        "baselineRecords": baseline_result["totalRecords"],
        "planCheck": plan_check,
        "status": "offline-preflight-passed",
    }


def e2e_live(args: argparse.Namespace, run_subprocess) -> dict[str, Any]:
    if not (args.crb_state_dir and args.crb_api_key_file and args.crb_action_token_file):
        raise ValueError(
            "--crb-state-dir, --crb-api-key-file, and --crb-action-token-file are required "
            "for live chess-room-booking verification"
        )
    crb_sim = APP_DIR / "tooling/simulation_tool.py"
    common_flags = [
        "--mode", args.crb_mode,
        "--cycles", str(args.cycles),
        "--service-url", args.crb_gateway_url,
        "--action-url", args.crb_action_url,
        "--state-dir", str(args.crb_state_dir),
        "--api-key-file", str(args.crb_api_key_file),
        "--action-token-file", str(args.crb_action_token_file),
    ]
    if args.crb_anchor_utc:
        common_flags.extend(["--anchor-utc", args.crb_anchor_utc])
    if args.crb_run_id:
        common_flags.extend(["--run-id", args.crb_run_id])
    if args.crb_mode == "live-stream":
        common_flags.append("--allow-existing")
    if args.ca_file:
        common_flags.extend(["--ca-file", str(args.ca_file)])
    if args.trust_leaf:
        common_flags.append("--trust-leaf")
    target_address = getattr(args, "target_address", None)
    if target_address:
        common_flags.extend(["--target-address", str(target_address)])
    run_res = run_subprocess([sys.executable, "-I", str(crb_sim), *common_flags, "run"], MAGIC_TEST_ROOT)
    verify_res = None
    if run_res["returncode"] == 0:
        verify_res = run_subprocess(
            [sys.executable, "-I", str(crb_sim), "--wait-seconds", str(args.crb_wait_seconds), *common_flags, "verify"],
            MAGIC_TEST_ROOT,
        )
    run_summary = None
    verify_summary = None
    try:
        if run_res["returncode"] == 0 and run_res.get("stdout", "").strip():
            run_summary = json.loads(run_res["stdout"].strip().splitlines()[-1])
    except json.JSONDecodeError:
        run_summary = None
    try:
        if verify_res and verify_res["returncode"] == 0 and verify_res.get("stdout", "").strip():
            verify_summary = json.loads(verify_res["stdout"].strip().splitlines()[-1])
    except json.JSONDecodeError:
        verify_summary = None
    passed = (
        run_res["returncode"] == 0
        and verify_res is not None
        and verify_res["returncode"] == 0
        and isinstance(verify_summary, dict)
    )
    return {
        "run": run_res,
        "verify": verify_res,
        "runSummary": run_summary,
        "verifySummary": verify_summary,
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
    del cycles, sim_tls_args_for_dm
    sim_tool = APP_DIR / "tooling/simulation_tool.py"
    app_state_dir = ensure_private_dir(state_dir / "runs/chess-room-booking")
    plan_path = state_dir / "runs/crb-plan.json"
    key_file = (
        Path(services_info["chess-room-booking"]["apiKeyFile"])
        if "chess-room-booking" in services_info
        else (secrets_dir / "chess-room-booking.api-key")
    )
    tok_file = secrets_dir / "crb-operator.token"
    svc_key = services_info.get("chess-room-booking", {}).get("serviceKey", "chess_room_booking_simulation")
    svc_url = f"{base_url}/api/v1/gateway/services/{svc_key}"
    act_url = f"{base_url}/api/v1/apps/entity/action/execute/"
    tls_args = sim_tls_args_default(ca_file, trust_leaf)

    journal_path = app_state_dir / "journal.json"
    preflighted = False
    if journal_path.is_file():
        try:
            journal_doc = json.loads(journal_path.read_text(encoding="utf-8"))
            preflighted = bool(journal_doc.get("preflight") or journal_doc.get("records"))
        except (OSError, json.JSONDecodeError):
            preflighted = False

    if reuse_existing and action in ("seed-data", "all") and not preflighted:
        inspect_raw = run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--service-url", svc_url,
            "--api-key-file", str(key_file),
            *tls_args,
            "inspect",
        ], env)
        inspect_doc = json.loads(inspect_raw)
        if inspect_doc.get("empty") is False:
            return {
                "status": "reused_non_empty_readonly_inspected",
                "seedSkippedReason": "remote chess-room-booking instance already contains business records; preserved without writes",
                "inspect": inspect_doc,
                "stateDir": str(app_state_dir),
                "serviceUrl": svc_url,
            }

    if action in ("seed-data", "all"):
        if not plan_path.exists():
            plan_cmd = [
                sys.executable, "-B", str(sim_tool),
                "--mode", "replay",
                "--output", str(plan_path),
                "plan",
            ]
            if anchor_utc:
                plan_cmd[3:3] = ["--anchor-utc", anchor_utc]
            run_subprocess(plan_cmd, env)
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "replay",
            "--plan", str(plan_path),
            "--service-url", svc_url,
            "--action-url", act_url,
            "--state-dir", str(app_state_dir),
            "--api-key-file", str(key_file),
            "--action-token-file", str(tok_file),
            *tls_args,
            "run",
        ], env)

    if action in ("verify", "all"):
        if not plan_path.exists():
            raise bootstrap_error_cls(f"missing chess-room-booking plan for verify: {plan_path}")
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "replay",
            "--plan", str(plan_path),
            "--service-url", svc_url,
            "--state-dir", str(app_state_dir),
            "--api-key-file", str(key_file),
            "--wait-seconds", "60",
            *tls_args,
            "verify",
        ], env)
    return {"stateDir": str(app_state_dir), "planFile": str(plan_path), "serviceUrl": svc_url}
