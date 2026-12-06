#!/usr/bin/env python3
"""Unified application specification and lifecycle adapters for member-loyalty."""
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

APP_KEY = "member-loyalty"

APP_SPEC: dict[str, Any] = {
    "key": APP_KEY,
    "uuid": "b411754ba4b45c26bf09d85f4351e43f",
    "showName": "渠道会员积分中心",
    "pkgPrefix": "memberLoyalty",
    "instanceKey": "member-loyalty",
    "instanceName": "渠道会员积分中心模拟实例",
    "serviceKeys": ("member_loyalty_service",),
    "serviceDescription": "渠道分销树、会员自动编号脱敏、消费回传奖励派生与月度积分结算服务",
    "storageRequired": True,
    "preferredEndpointTemplate": "loyalty-ingestor",
    "operatorTokenConfig": {
        "summaryKey": "mlOperator",
        "account": "ml-sim-operator",
        "preferredTemplates": ("loyalty-manager", "loyalty-clerk"),
        "pkceClientName": "ml-sim-pkce-client",
        "tokenFilename": "ml-operator.token",
    },
    "actionVerifySpec": {
        "directScript": {
            "entity": "/memberLoyalty/member",
            "action": "recalc-tier-preview",
            "parameters": {"bonusPoints": 200},
        },
        "applicationAction": {
            "action": "summarize-pending-rewards",
            "parameters": {},
        },
    },
    "packageTool": "applications/member-loyalty/tooling/package_tool.py",
    "simulatorEntrypoint": "applications/member-loyalty/tooling/simulation_tool.py",
}

MQTT_SPEC: dict[str, Any] = {
    "showName": "渠道会员积分中心",
    "instanceKey": "member-loyalty",
    "pkgPath": "memberLoyalty",
    "serviceKeys": ("member_loyalty_service",),
    "defaultKeyFiles": {"primary": "member-loyalty.api-key"},
    "suitableData": {
        "loyaltyOrderSync": "POS / omni-channel order sync + loyalty.calculateReward CreateEffect (creditReward)",
    },
    "inboundTopics": (
        "member/query",
        "rewardPolicy/query",
        "loyaltyOrderSync/create",
        "creditReward/query",
    ),
    "outboundEvents": ("loyaltyOrderSync/created",),
    "negativeProbes": ("creditReward/create",),
    "protocols": ["5.0", "3.1.1"],
}


def e2e_preflight(model_root: Path) -> dict[str, Any]:
    from common.e2e_runtime import load_module, verify_package_bundle

    ml_pkg = load_module("ml_package_tool", APP_DIR / "tooling/package_tool.py")
    ml_sim = load_module("ml_simulation_tool", APP_DIR / "tooling/simulation_tool.py")
    bundle = verify_package_bundle(model_root)
    profile = ml_pkg.validate_source(model_root)
    ml_sim.validate_service_entities(model_root)
    replay_plan = ml_sim.simulation_plan("2026-11-01T00:00:00Z", "dryrun-replay", mode="replay", vmi_store_codes="VMI-ST-01")
    return {
        "app": APP_KEY,
        "bundle": bundle,
        "profileRevision": profile["modelRevision"],
        "creates": len(replay_plan["creates"]),
        "actions": len(replay_plan["actions"]),
        "updates": len(replay_plan.get("updateSteps", [])),
        "rewardTriage": len(replay_plan.get("rewardTriageSteps", [])),
        "status": "offline-preflight-passed",
    }


def _parse_json_stdout(res: dict[str, Any] | None) -> Any:
    if not res or not res.get("stdout"):
        return None
    try:
        return json.loads(str(res["stdout"]))
    except json.JSONDecodeError:
        return None


def e2e_live(args: argparse.Namespace, run_subprocess) -> dict[str, Any]:
    if not (args.ml_state_dir and args.ml_api_key_file and args.ml_action_token_file):
        raise ValueError(
            "--ml-state-dir, --ml-api-key-file, and --ml-action-token-file are required "
            "for live member-loyalty verification"
        )
    ml_sim = APP_DIR / "tooling/simulation_tool.py"
    common_flags = [
        "--mode", args.ml_mode,
        "--service-url", args.ml_gateway_url,
        "--action-url", args.ml_action_url,
        "--state-dir", str(args.ml_state_dir),
        "--api-key-file", str(args.ml_api_key_file),
        "--action-token-file", str(args.ml_action_token_file),
    ]
    if args.ca_file:
        common_flags.extend(["--ca-file", str(args.ca_file)])
    if args.trust_leaf:
        common_flags.append("--trust-leaf")
    state_dir = Path(args.ml_state_dir)
    plan_file = state_dir / "plan.json"
    journal_file = state_dir / "journal.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    if plan_file.is_file() and journal_file.is_file():
        plan_res = {"returncode": 0, "stdout": "", "stderr": "", "reusedPlan": str(plan_file)}
    else:
        plan_cmd = [sys.executable, "-I", str(ml_sim), "--mode", args.ml_mode, "--output", str(plan_file)]
        vmi_codes = str(getattr(args, "ml_vmi_store_codes", "") or "").strip()
        if vmi_codes:
            plan_cmd.extend(["--vmi-store-codes", vmi_codes])
        plan_cmd.append("plan")
        plan_res = run_subprocess(plan_cmd, MAGIC_TEST_ROOT)
    run_res = run_subprocess([sys.executable, "-I", str(ml_sim), "--plan", str(plan_file), *common_flags, "run"], MAGIC_TEST_ROOT) if plan_res["returncode"] == 0 else plan_res
    verify_res = run_subprocess([sys.executable, "-I", str(ml_sim), "--plan", str(plan_file), "--wait-seconds", "60", *common_flags, "verify"], MAGIC_TEST_ROOT) if run_res["returncode"] == 0 else None
    passed = plan_res["returncode"] == 0 and run_res["returncode"] == 0 and (verify_res is None or verify_res["returncode"] == 0)
    return {
        "run": run_res,
        "verify": verify_res,
        "runSummary": _parse_json_stdout(run_res),
        "verifySummary": _parse_json_stdout(verify_res),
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
    app_state_dir = ensure_private_dir(state_dir / "runs/member-loyalty")
    plan_path = state_dir / "runs/ml-plan.json"
    key_file = (
        Path(services_info["member-loyalty"]["apiKeyFile"])
        if "member-loyalty" in services_info
        else (secrets_dir / "member-loyalty.api-key")
    )
    tok_file = secrets_dir / "ml-operator.token"
    svc_key = services_info.get("member-loyalty", {}).get("serviceKey", "member_loyalty_service")
    svc_url = f"{base_url}/api/v1/gateway/services/{svc_key}"
    act_url = f"{base_url}/api/v1/apps/entity/action/execute/"
    tls_args = sim_tls_args_default(ca_file, trust_leaf)

    vmi_store_codes: list[str] = []
    vmi_plan_file = state_dir / "runs/vendor-managed-inventory-plan.json"
    if vmi_plan_file.is_file():
        try:
            vmi_plan = json.loads(vmi_plan_file.read_text(encoding="utf-8"))
            vmi_store_codes = [
                str(step["values"]["code"])
                for step in (vmi_plan.get("creates") or [])
                if step.get("entity") == "store" and step.get("values", {}).get("code")
            ]
        except (OSError, json.JSONDecodeError, KeyError):
            vmi_store_codes = []

    journal_path = app_state_dir / "journal.json"
    preflighted = False
    if journal_path.is_file():
        try:
            journal_doc = json.loads(journal_path.read_text(encoding="utf-8"))
            preflighted = bool(journal_doc.get("preflight") or journal_doc.get("ids") or journal_doc.get("actions"))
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
                "seedSkippedReason": "remote member-loyalty instance already contains business records; preserved without writes",
                "inspect": inspect_doc,
                "stateDir": str(app_state_dir),
                "serviceUrl": svc_url,
            }

    if action in ("seed-data", "all"):
        if not plan_path.exists():
            plan_cmd = [
                sys.executable, "-B", str(sim_tool),
                "--mode", "seed",
                "--output", str(plan_path),
                "plan",
            ]
            if anchor_utc:
                plan_cmd[3:3] = ["--anchor-utc", anchor_utc]
            if vmi_store_codes:
                plan_cmd[3:3] = ["--vmi-store-codes", ",".join(vmi_store_codes)]
            run_subprocess(plan_cmd, env)
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "seed",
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
            raise bootstrap_error_cls(f"missing member-loyalty plan for verify: {plan_path}")
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "seed",
            "--plan", str(plan_path),
            "--service-url", svc_url,
            "--state-dir", str(app_state_dir),
            "--api-key-file", str(key_file),
            "--wait-seconds", "60",
            *tls_args,
            "verify",
        ], env)
    return {
        "stateDir": str(app_state_dir),
        "planFile": str(plan_path),
        "serviceUrl": svc_url,
        "vmiStoreCodes": vmi_store_codes,
    }
