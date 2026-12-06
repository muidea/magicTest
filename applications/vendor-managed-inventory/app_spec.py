#!/usr/bin/env python3
"""Unified application specification and lifecycle adapters for vendor-managed-inventory."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
APP_DIR = Path(__file__).resolve().parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

APP_KEY = "vendor-managed-inventory"

APP_SPEC: dict[str, Any] = {
    "key": APP_KEY,
    "uuid": "7c4a91e6b2d84f039a5e1d8c6f3b2041",
    "showName": "供应商库存与补货管理",
    "pkgPrefix": "inventory",
    "instanceKey": "vendor-managed-inventory",
    "instanceName": "供应商库存与补货管理模拟实例",
    "serviceKeys": (
        "inventory_catalog_service",
        "inventory_warehouse_service",
        "store_inventory_service",
        "replenishment_order_service",
    ),
    "serviceProfiles": (
        {
            "key": "inventory_catalog_service",
            "domain": "catalog",
            "showName": "供应商与商品目录服务",
            "description": "维护多级供应商体系、标准商品目录、保质效期及 SKU 规格价格",
            "entities": ("supplier", "product", "productSpec"),
        },
        {
            "key": "inventory_warehouse_service",
            "domain": "warehouse",
            "showName": "仓储与货架库位服务",
            "description": "维护区域中心仓库及温区货架库位容量配置",
            "entities": ("warehouse", "shelf"),
        },
        {
            "key": "store_inventory_service",
            "domain": "inventory",
            "showName": "门店库存与出入库告警服务",
            "description": "管理补货门店、在库 SKU 水位、出入库流水及自动派生库存告警",
            "entities": ("store", "storeInventory", "stockMovement", "inventoryAlert"),
        },
        {
            "key": "replenishment_order_service",
            "domain": "replenishment",
            "showName": "调拨通知与补货订单服务",
            "description": "处理调拨通知单（自动编号/累计器/待办）、补货订单审批履约及订单明细",
            "entities": ("consignmentNote", "replenishmentOrder", "replenishmentLine"),
        },
    ),
    "storageRequired": True,
    "preferredEndpointTemplate": "inventory-ingestor",
    "operatorTokenConfig": {
        "summaryKey": "vmiOperator",
        "account": "vendor-managed-inventory-sim-operator",
        "preferredTemplates": ("supply-manager", "warehouse-operator", "store-clerk"),
        "pkceClientName": "vendor-managed-inventory-sim-pkce-client",
        "tokenFilename": "vendor-managed-inventory-operator.token",
    },
    "actionVerifySpec": {
        "directScript": {
            "entity": "/inventory/storeInventory",
            "action": "check-replenishment-need",
            "parameters": {"safetyDays": 7},
        },
        "applicationAction": {
            "action": "scan-low-stock",
            "parameters": {},
        },
    },
    "packageTool": "applications/vendor-managed-inventory/tooling/package_tool.py",
    "simulatorEntrypoint": "applications/vendor-managed-inventory/tooling/simulation_tool.py",
}

MQTT_SPEC: dict[str, Any] = {
    "showName": "供应商库存与补货管理",
    "instanceKey": "vendor-managed-inventory",
    "pkgPath": "inventory",
    "serviceKeys": ("store_inventory_service", "replenishment_order_service"),
    "defaultKeyFiles": {
        "inventory": "vendor-managed-inventory.store_inventory_service.api-key",
        "replenishment": "vendor-managed-inventory.replenishment_order_service.api-key",
    },
    "roleToServiceKey": {
        "inventory": "store_inventory_service",
        "replenishment": "replenishment_order_service",
    },
    "suitableData": {
        "stockMovement": "warehouse PDA / RFID scan movement lines + movement-alert CreateEffect",
        "replenishmentLine": "store replenishment line stream + line-alert CreateEffect",
    },
    "inboundTopics": (
        "storeInventory/query",
        "consignmentNote/query",
        "replenishmentOrder/query",
        "stockMovement/create",
        "replenishmentLine/create",
        "inventoryAlert/query",
    ),
    "outboundEvents": ("stockMovement/created", "replenishmentLine/created"),
    "negativeProbes": ("inventoryAlert/create",),
    "protocols": ["5.0", "3.1.1"],
}


def e2e_preflight(model_root: Path) -> dict[str, Any]:
    from common.e2e_runtime import load_module, verify_package_bundle

    vmi_pkg = load_module("vmi_package_tool", APP_DIR / "tooling/package_tool.py")
    vmi_sim = load_module("vmi_simulation_tool", APP_DIR / "tooling/simulation_tool.py")
    bundle = verify_package_bundle(model_root)
    profile = vmi_pkg.validate_source(model_root)
    vmi_sim.validate_domain_services(model_root)
    replay_plan = vmi_sim.simulation_plan("2026-11-01T00:00:00Z", "dryrun-replay", mode="replay")
    return {
        "app": APP_KEY,
        "bundle": bundle,
        "profileRevision": profile["modelRevision"],
        "domainServices": len(replay_plan["domainServices"]),
        "creates": len(replay_plan["creates"]),
        "actions": len(replay_plan["actions"]),
        "updates": len(replay_plan.get("updateSteps", [])),
        "alertTriage": len(replay_plan.get("alertTriageSteps", [])),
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
    if not (args.vendor_managed_inventory_state_dir and args.vendor_managed_inventory_service_map and args.vendor_managed_inventory_action_token_file):
        raise ValueError(
            "--vendor-managed-inventory-state-dir, --vendor-managed-inventory-service-map, and "
            "--vendor-managed-inventory-action-token-file are required for live vendor-managed-inventory verification"
        )
    vmi_sim = APP_DIR / "tooling/simulation_tool.py"
    common_flags = [
        "--mode", args.vendor_managed_inventory_mode,
        "--service-map", str(args.vendor_managed_inventory_service_map),
        "--action-url", args.vendor_managed_inventory_action_url,
        "--state-dir", str(args.vendor_managed_inventory_state_dir),
        "--action-token-file", str(args.vendor_managed_inventory_action_token_file),
    ]
    if args.ca_file:
        common_flags.extend(["--ca-file", str(args.ca_file)])
    if args.trust_leaf:
        common_flags.append("--trust-leaf")
    state_dir = Path(args.vendor_managed_inventory_state_dir)
    plan_file = state_dir / "plan.json"
    journal_file = state_dir / "journal.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    if plan_file.is_file() and journal_file.is_file():
        plan_res = {"returncode": 0, "stdout": "", "stderr": "", "reusedPlan": str(plan_file)}
    else:
        plan_res = run_subprocess(
            [sys.executable, "-I", str(vmi_sim), "--mode", args.vendor_managed_inventory_mode, "--output", str(plan_file), "plan"],
            MAGIC_TEST_ROOT,
        )
    run_res = run_subprocess([sys.executable, "-I", str(vmi_sim), "--plan", str(plan_file), *common_flags, "run"], MAGIC_TEST_ROOT) if plan_res["returncode"] == 0 else plan_res
    verify_res = run_subprocess([sys.executable, "-I", str(vmi_sim), "--plan", str(plan_file), "--wait-seconds", "60", *common_flags, "verify"], MAGIC_TEST_ROOT) if run_res["returncode"] == 0 else None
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
    app_state_dir = ensure_private_dir(state_dir / "runs/vendor-managed-inventory")
    plan_path = state_dir / "runs/vendor-managed-inventory-plan.json"
    tok_file = secrets_dir / "vendor-managed-inventory-operator.token"
    act_url = f"{base_url}/api/v1/apps/entity/action/execute/"
    tls_args = sim_tls_args_default(ca_file, trust_leaf)

    vmi_services_info = (services_info.get("vendor-managed-inventory") or {}).get("services") or {}
    service_map_entries: dict[str, dict[str, str]] = {}
    for profile in APP_SPEC["serviceProfiles"]:
        svc_key = str(profile["key"])
        svc_meta = vmi_services_info.get(svc_key) or {}
        key_file = str(svc_meta.get("apiKeyFile") or (secrets_dir / f"vendor-managed-inventory.{svc_key}.api-key"))
        service_map_entries[svc_key] = {
            "serviceUrl": f"{base_url}/api/v1/gateway/services/{svc_key}",
            "apiKeyFile": key_file,
        }
    service_map_path = app_state_dir / "service-map.json"
    service_map_path.write_text(
        json.dumps({"services": service_map_entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(service_map_path, 0o600)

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
            "--service-map", str(service_map_path),
            *tls_args,
            "inspect",
        ], env)
        inspect_doc = json.loads(inspect_raw)
        if inspect_doc.get("empty") is False:
            return {
                "status": "reused_non_empty_readonly_inspected",
                "seedSkippedReason": "remote vendor-managed-inventory instance already contains business records; preserved without writes",
                "inspect": inspect_doc,
                "stateDir": str(app_state_dir),
                "serviceMapFile": str(service_map_path),
                "serviceUrls": {k: v["serviceUrl"] for k, v in service_map_entries.items()},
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
            run_subprocess(plan_cmd, env)
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "seed",
            "--plan", str(plan_path),
            "--service-map", str(service_map_path),
            "--action-url", act_url,
            "--state-dir", str(app_state_dir),
            "--action-token-file", str(tok_file),
            *tls_args,
            "run",
        ], env)

    if action in ("verify", "all"):
        if not plan_path.exists():
            raise bootstrap_error_cls(f"missing vendor-managed-inventory plan for verify: {plan_path}")
        run_subprocess([
            sys.executable, "-B", str(sim_tool),
            "--mode", "seed",
            "--plan", str(plan_path),
            "--service-map", str(service_map_path),
            "--state-dir", str(app_state_dir),
            "--wait-seconds", "60",
            *tls_args,
            "verify",
        ], env)
    return {
        "stateDir": str(app_state_dir),
        "planFile": str(plan_path),
        "serviceMapFile": str(service_map_path),
        "serviceUrls": {k: v["serviceUrl"] for k, v in service_map_entries.items()},
    }
