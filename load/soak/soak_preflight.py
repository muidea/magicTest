#!/usr/bin/env python3
"""Preflight setup & smoke verification for all 4 apps, 7 Gateway services, Group A-D contracts, and VMI 4-domain isolation."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import sys
import time
from typing import Any

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.soak import soak_common as sc  # noqa: E402


def _req(ok: bool, msg: str) -> None:
    if not ok:
        raise RuntimeError(f"PREFLIGHT_FAIL: {msg}")


def _gw_get(client: sc.KeepAliveClient, svc_url_path: str, api_key: str) -> dict[str, Any]:
    res = client.request("GET", svc_url_path, headers=sc.gateway_headers(api_key), parse_json=True)
    _req(res["status"] == 200 and not res["appError"], f"GET {svc_url_path} -> status={res['status']} err={res['appError']} exc={res['exc']}")
    return res["json"]


def _gw_post(client: sc.KeepAliveClient, svc_url_path: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    res = client.request("POST", svc_url_path, headers=sc.gateway_headers(api_key, with_body=True), body=raw, parse_json=True)
    _req(res["status"] in (200, 201) and not res["appError"], f"POST {svc_url_path} -> status={res['status']} err={res['appError']} exc={res['exc']}")
    return res["json"]


def _gw_find_or_create(
    client: sc.KeepAliveClient,
    svc_prefix: str,
    api_key: str,
    entity: str,
    code_field: str,
    code_value: str,
    create_payload: dict[str, Any],
) -> dict[str, Any]:
    doc = _gw_get(client, f"{svc_prefix}/{entity}_query?_pageNum=1&_pageSize=100", api_key)
    for row in doc.get("values") or []:
        if row.get(code_field) == code_value:
            return row
    created = _gw_post(client, f"{svc_prefix}/{entity}_create", api_key, create_payload)
    val = created.get("value") or {}
    _req("id" in val, f"created {entity} missing id: {created}")
    return val


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--seed-prefix", default="SOAK-", help="Prefix for soak seed records (e.g. SOAK-)")
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    seed_prefix = args.seed_prefix
    prov_path = state_dir / "bootstrap/soak-provision-summary.json"
    _req(prov_path.is_file(), f"Missing {prov_path}; run soak_provision.py first")
    prov = json.loads(prov_path.read_text(encoding="utf-8"))

    base_url = prov["baseUrl"]
    target_ip = prov["targetAddress"]
    ca_file, trust_leaf = sc.resolve_tls_ca(state_dir)

    secrets_cache = sc.SecretCache()
    client = sc.KeepAliveClient(base_url=base_url, target_address=target_ip, ca_file=ca_file, trust_leaf=trust_leaf, timeout=20.0)
    try:
        tokens = {app: secrets_cache.get(cfg["actionTokenFile"]) for app, cfg in prov["operators"].items()}
        api_keys = {svc: secrets_cache.get(cfg["apiKeyFile"]) for svc, cfg in prov["gatewayServices"].items()}

        # 1. Fetch runtime readIdentity & verify Group A
        runtimes: dict[str, dict[str, Any]] = {}
        for app_key, dep in prov["deployments"].items():
            dep_id = dep["deploymentId"]
            rt_res = client.request(
                "GET",
                f"/api/v1/apps/application/runtimes/{app_key}?deploymentId={dep_id}",
                headers=sc.bearer_headers(tokens[app_key], gzip_ok=True),
                parse_json=True,
            )
            _req(rt_res["status"] == 200 and not rt_res["appError"], f"runtime {app_key} failed: {rt_res}")
            rt_val = (rt_res["json"] or {}).get("value") or {}
            identity = rt_val.get("readIdentity") or {}
            _req(identity.get("deploymentId") == dep_id, f"readIdentity mismatch for {app_key}")
            runtimes[app_key] = {
                "deploymentId": dep_id,
                "pkgPrefix": sc.APP_PKG_PREFIX[app_key],
                "readIdentity": identity,
                "instHeader": sc.b64_inst_header(identity),
            }

        for pub_path in ("/portal/", "/api/v1/web/branding/"):
            res = client.request("GET", pub_path)
            _req(res["status"] == 200, f"GET {pub_path} -> status={res['status']} exc={res['exc']}")

        # 2. Smoke-check EVERY Group B entity values query (38 fast standard reads + 4 fenced reads)
        b_checked = 0
        for app_key, entities in sc.APP_ENTITIES.items():
            rt = runtimes[app_key]
            for idx, ent in enumerate(entities):
                p_std = sc.entity_values_path(app_key, rt["deploymentId"], ent, page_size=20, fenced=False)
                r = client.request(
                    "GET",
                    p_std,
                    headers=sc.bearer_headers(tokens[app_key]),
                    parse_json=True,
                )
                _req(r["status"] == 200 and not r["appError"], f"Group B std {app_key}.{ent} -> status={r['status']} err={r['appError']}")
                if idx == 0:
                    p_fenced = sc.entity_values_path(app_key, rt["deploymentId"], ent, page_size=20, fenced=True)
                    rf = client.request(
                        "GET",
                        p_fenced,
                        headers=sc.bearer_headers(tokens[app_key], inst_header=rt["instHeader"]),
                        parse_json=True,
                    )
                    _req(rf["status"] == 200 and not rf["appError"], f"Group B fenced {app_key}.{ent} -> status={rf['status']} err={rf['appError']}")
                b_checked += 1

        # 3. Ensure SOAK-20261215 anchor & Group C2 reversible actors + dUpdatable anchors
        dm_svc = "/api/v1/gateway/services/device_management_service"
        dm_key = api_keys["device_management_service"]
        crb_svc = "/api/v1/gateway/services/chess_room_booking_simulation"
        crb_key = api_keys["chess_room_booking_simulation"]
        vmi_cat_svc = "/api/v1/gateway/services/inventory_catalog_service"
        vmi_cat_key = api_keys["inventory_catalog_service"]
        vmi_wh_svc = "/api/v1/gateway/services/inventory_warehouse_service"
        vmi_wh_key = api_keys["inventory_warehouse_service"]
        vmi_inv_svc = "/api/v1/gateway/services/store_inventory_service"
        vmi_inv_key = api_keys["store_inventory_service"]
        vmi_rep_svc = "/api/v1/gateway/services/replenishment_order_service"
        vmi_rep_key = api_keys["replenishment_order_service"]
        ml_svc = "/api/v1/gateway/services/member_loyalty_service"
        ml_key = api_keys["member_loyalty_service"]

        # Read existing active base rows (separate non-mutated C1 targets from Group D targets)
        dm_locs = _gw_get(client, f"{dm_svc}/location_query?_pageNum=1&_pageSize=20", dm_key)["values"] or []
        dm_loc = next((r for r in dm_locs if r.get("kind") == "line"), dm_locs[0] if dm_locs else None)
        dm_cat = (_gw_get(client, f"{dm_svc}/category_query?_pageNum=1&_pageSize=10", dm_key)["values"] or [None])[0]
        dm_devs = _gw_get(client, f"{dm_svc}/device_query?_pageNum=1&_pageSize=30", dm_key)["values"] or []
        dm_running_devs = [r for r in dm_devs if r.get("lifecycleStatus") == "running" and not str(r.get("code") or "").startswith("SOAK-")]
        _req(len(dm_running_devs) >= 2 and dm_loc and dm_cat, "Need >=2 DM running seed devices, active line location & category")
        dm_c1_dev = dm_running_devs[0]
        dm_gw_dev = dm_running_devs[1]

        dm_c2_devs = []
        for idx in (1, 2):
            code = f"{seed_prefix}DEV-{idx:02d}"
            row = _gw_find_or_create(
                client, dm_svc, dm_key, "device", "code", code,
                {
                    "code": code,
                    "name": f"SOAK 长跑压测设备 #{idx:02d}",
                    "category": {"id": int(dm_cat["id"])},
                    "location": {"id": int(dm_loc["id"])},
                    "manufacturer": "SoakBench",
                    "model": "SB-2026",
                    "lifecycleStatus": "standby",
                    "connectionStatus": "online",
                    "lastSeenAt": sc.utc_iso(),
                },
            )
            dm_c2_devs.append(row)

        crb_merchants = _gw_get(client, f"{crb_svc}/merchant_query?_pageNum=1&_pageSize=20", crb_key)["values"] or []
        crb_stores = _gw_get(client, f"{crb_svc}/store_query?_pageNum=1&_pageSize=30", crb_key)["values"] or []
        crb_rooms = _gw_get(client, f"{crb_svc}/room_query?_pageNum=1&_pageSize=30", crb_key)["values"] or []
        crb_cust = (_gw_get(client, f"{crb_svc}/customerProfile_query?_pageNum=1&_pageSize=10", crb_key)["values"] or [None])[0]
        crb_orders = _gw_get(client, f"{crb_svc}/bookingOrder_query?_pageNum=1&_pageSize=30", crb_key)["values"] or []

        def _rel_id(obj, field):
            v = obj.get(field)
            return int(v["id"]) if isinstance(v, dict) and v.get("id") is not None else None

        crb_merchant = None
        crb_active_store = None
        crb_active_room = None
        crb_order = None
        # Prefer completed orders on active rooms so releasedAt/releaseReason works without pending holdUntil
        for desired_statuses in (("completed",), ("confirmed",), ("pending_confirmation",)):
            for o in crb_orders:
                if o.get("status") not in desired_statuses:
                    continue
                rm = next((r for r in crb_rooms if int(r["id"]) == (_rel_id(o, "roomId") or 0) and r.get("availability") == "active" and not str(r.get("code") or "").startswith("SOAK-")), None)
                if not rm:
                    continue
                st = next((s for s in crb_stores if int(s["id"]) == (_rel_id(rm, "storeId") or 0) and s.get("availability") == "active" and not str(s.get("name") or "").startswith("SOAK-")), None)
                if not st:
                    continue
                mc = next((m for m in crb_merchants if int(m["id"]) == (_rel_id(st, "merchantId") or 0) and m.get("availability") == "active"), None)
                if not mc:
                    continue
                crb_merchant, crb_active_store, crb_active_room, crb_order = mc, st, rm, o
                break
            if crb_order is not None:
                break
        _req(crb_merchant and crb_active_store and crb_active_room and crb_cust and crb_order, "Missing coherent active CRB merchant->store->room->order")

        crb_c2_store = next((s for s in crb_stores if str(s.get("name") or "").startswith(seed_prefix)), None)
        if crb_c2_store is None:
            crb_c2_store = _gw_post(client, f"{crb_svc}/store_create", crb_key, {
                "merchantId": {"id": int(crb_merchant["id"])},
                "name": f"{seed_prefix}压测专用门店",
                "city": "上海市",
                "address": "SOAK 测试路 1 号",
                "location": "31.22,121.44",
                "timeZone": "Asia/Shanghai",
                "availability": "active",
                "published": True,
            })["value"]

        crb_c2_room = _gw_find_or_create(
            client, crb_svc, crb_key, "room", "code", f"{seed_prefix}RM-01",
            {
                "merchantId": {"id": int(crb_merchant["id"])},
                "storeId": {"id": int(crb_c2_store["id"])},
                "code": f"{seed_prefix}RM-01",
                "name": "SOAK 压测专用包间",
                "roomType": "mahjong",
                "capacity": 4,
                "hourlyRate": 6800,
                "minDurationMinutes": 60,
                "features": "Soak state-machine toggle room",
                "availability": "active",
                "referencePriceDescription": "68 元/小时",
            },
        )

        # VMI domain rows (filter strictly for active/approved rows)
        vmi_sups = _gw_get(client, f"{vmi_cat_svc}/supplier_query?_pageNum=1&_pageSize=20", vmi_cat_key)["values"] or []
        vmi_sup = next((r for r in vmi_sups if r.get("status") == "active"), None)
        vmi_prods = _gw_get(client, f"{vmi_cat_svc}/product_query?_pageNum=1&_pageSize=20", vmi_cat_key)["values"] or []
        vmi_prod = next((r for r in vmi_prods if r.get("status") == "active"), None)
        vmi_specs = _gw_get(client, f"{vmi_cat_svc}/productSpec_query?_pageNum=1&_pageSize=20", vmi_cat_key)["values"] or []
        vmi_whs = _gw_get(client, f"{vmi_wh_svc}/warehouse_query?_pageNum=1&_pageSize=20", vmi_wh_key)["values"] or []
        vmi_wh = next((r for r in vmi_whs if r.get("status") == "active"), None)
        vmi_shelves = _gw_get(client, f"{vmi_wh_svc}/shelf_query?_pageNum=1&_pageSize=20", vmi_wh_key)["values"] or []
        vmi_stores = _gw_get(client, f"{vmi_inv_svc}/store_query?_pageNum=1&_pageSize=20", vmi_inv_key)["values"] or []
        vmi_active_store = next((r for r in vmi_stores if r.get("status") == "active"), None)
        vmi_invs = _gw_get(client, f"{vmi_inv_svc}/storeInventory_query?_pageNum=1&_pageSize=20", vmi_inv_key)["values"] or []
        vmi_active_inv = next((r for r in vmi_invs if r.get("status") == "on_shelf" and not str(r.get("skuCode") or "").startswith("SOAK-")), vmi_invs[0] if vmi_invs else None)
        vmi_cns = _gw_get(client, f"{vmi_rep_svc}/consignmentNote_query?_pageNum=1&_pageSize=20", vmi_rep_key)["values"] or []
        vmi_orders = _gw_get(client, f"{vmi_rep_svc}/replenishmentOrder_query?_pageNum=1&_pageSize=20", vmi_rep_key)["values"] or []
        vmi_cn = next(
            (r for r in vmi_cns if _rel_id(r, "storeId") == int(vmi_active_store["id"])),
            vmi_cns[0] if vmi_cns else None,
        )
        vmi_active_order = next(
            (r for r in vmi_orders if _rel_id(r, "storeId") == int(vmi_active_store["id"]) and r.get("status") in ("pending", "approved", "fulfilling")),
            None,
        )
        if vmi_active_order is None:
            vmi_active_order = _gw_post(client, f"{vmi_rep_svc}/replenishmentOrder_create", vmi_rep_key, {
                "storeId": {"id": int(vmi_active_store["id"])},
                "warehouseId": {"id": int(vmi_wh["id"])},
                "totalCost": 1580.0,
                "totalItems": 20,
            })["value"]
        _req(vmi_sup and vmi_prod and vmi_specs and vmi_wh and vmi_shelves and vmi_active_store and vmi_active_inv and vmi_cn and vmi_active_order, "Missing VMI active seed rows")

        vmi_c2_shelf = _gw_find_or_create(
            client, vmi_wh_svc, vmi_wh_key, "shelf", "code", f"{seed_prefix}SH-C2",
            {
                "code": f"{seed_prefix}SH-C2",
                "name": "SOAK 状态机专用货架",
                "warehouseId": {"id": int(vmi_wh["id"])},
                "zoneType": "ambient",
                "capacity": 300,
                "usedCapacity": 100,
            },
        )
        vmi_d_shelf = _gw_find_or_create(
            client, vmi_wh_svc, vmi_wh_key, "shelf", "code", f"{seed_prefix}SH-GW",
            {
                "code": f"{seed_prefix}SH-GW",
                "name": "SOAK Gateway 更新货架",
                "warehouseId": {"id": int(vmi_wh["id"])},
                "zoneType": "ambient",
                "capacity": 500,
                "usedCapacity": 120,
            },
        )
        vmi_d_spec = _gw_find_or_create(
            client, vmi_cat_svc, vmi_cat_key, "productSpec", "sku", f"{seed_prefix}SKU-GW",
            {
                "sku": f"{seed_prefix}SKU-GW",
                "productId": {"id": int(vmi_prod["id"])},
                "specName": "SOAK 规格更新测试",
                "unitPrice": 50.0,
                "unitWeightKg": 5.0,
                "minOrderQty": 2,
            },
        )
        vmi_c2_inv = _gw_find_or_create(
            client, vmi_inv_svc, vmi_inv_key, "storeInventory", "skuCode", f"{seed_prefix}INV-C2",
            {
                "skuCode": f"{seed_prefix}INV-C2",
                "name": "SOAK 状态机专用门店库存",
                "storeId": {"id": int(vmi_active_store["id"])},
                "warehouseId": {"id": int(vmi_wh["id"])},
                "productSpecId": {"id": int(vmi_d_spec["id"])},
                "shelfIds": [{"id": int(vmi_d_shelf["id"])}],
                "unitPrice": 79.0,
                "stockCount": 50,
                "safetyStock": 10,
            },
        )
        vmi_d_inv = _gw_find_or_create(
            client, vmi_inv_svc, vmi_inv_key, "storeInventory", "skuCode", f"{seed_prefix}INV-GW",
            {
                "skuCode": f"{seed_prefix}INV-GW",
                "name": "SOAK Gateway 更新门店库存",
                "storeId": {"id": int(vmi_active_store["id"])},
                "warehouseId": {"id": int(vmi_wh["id"])},
                "productSpecId": {"id": int(vmi_d_spec["id"])},
                "shelfIds": [{"id": int(vmi_d_shelf["id"])}],
                "unitPrice": 68.5,
                "stockCount": 90,
                "safetyStock": 15,
            },
        )

        # Loyalty rows
        ml_partners = _gw_get(client, f"{ml_svc}/partner_query?_pageNum=1&_pageSize=20", ml_key)["values"] or []
        ml_members = _gw_get(client, f"{ml_svc}/member_query?_pageNum=1&_pageSize=20", ml_key)["values"] or []
        ml_policies = _gw_get(client, f"{ml_svc}/rewardPolicy_query?_pageNum=1&_pageSize=20", ml_key)["values"] or []
        ml_reports = _gw_get(client, f"{ml_svc}/creditReport_query?_pageNum=1&_pageSize=20", ml_key)["values"] or []
        _req(ml_partners and ml_members and ml_policies, "Missing ML seed rows")

        ml_c2_partner = _gw_find_or_create(
            client, ml_svc, ml_key, "partner", "code", f"{seed_prefix}ML-PT",
            {
                "code": f"{seed_prefix}ML-PT",
                "name": "SOAK 压测专用渠道商",
                "level": "branch",
                "refererId": {"id": int(ml_partners[0]["id"])},
                "contact": "021-80009999",
            },
        )
        ml_c2_policy = _gw_find_or_create(
            client, ml_svc, ml_key, "rewardPolicy", "policyCode", f"{seed_prefix}ML-RP",
            {
                "policyCode": f"{seed_prefix}ML-RP",
                "name": "SOAK 压测专用积分策略",
                "rate": 10.0,
                "minOrderAmount": 100.0,
            },
        )
        ml_d_member = next((m for m in ml_members if m.get("name") == "SOAK 压测专用会员"), None)
        if ml_d_member is None:
            ml_d_member = _gw_post(client, f"{ml_svc}/member_create", ml_key, {
                "name": "SOAK 压测专用会员",
                "partnerId": {"id": int(ml_partners[0]["id"])},
                "phone": "13800990001",
                "tier": "gold",
                "pointsBalance": 100.0,
            })["value"]
        ml_upd_member = next((m for m in ml_members if m.get("name") == "SOAK 压测更新专用会员"), None)
        if ml_upd_member is None:
            ml_upd_member = _gw_post(client, f"{ml_svc}/member_create", ml_key, {
                "name": "SOAK 压测更新专用会员",
                "partnerId": {"id": int(ml_partners[0]["id"])},
                "phone": "13800990002",
                "tier": "silver",
                "pointsBalance": 120.0,
            })["value"]
        ml_c2_report = next((r for r in ml_reports if r.get("periodKey") == "2099-12"), None)
        if ml_c2_report is None:
            ml_c2_report = _gw_post(client, f"{ml_svc}/creditReport_create", ml_key, {
                "memberId": {"id": int(ml_d_member["id"])},
                "periodKey": "2099-12",
                "totalEarned": 500.0,
                "totalSpent": 10.0,
            })["value"]

        # 4. Verify Group C1 directScript (call TWICE to check whether expectedVersion stays unchanged) + applicationAction
        c1_targets: dict[str, dict[str, Any]] = {}
        c1_source_rows = {
            "device-management": dm_c1_dev,
            "chess-room-booking": crb_active_room,
            "vendor-managed-inventory": vmi_active_inv,
            "member-loyalty": next((m for m in ml_members if m.get("name") != "SOAK 压测专用会员"), ml_members[0]),
        }
        for app_key, spec in sc.DIRECT_SCRIPT_SPECS.items():
            rt = runtimes[app_key]
            row = c1_source_rows[app_key]
            row_id = row["id"]
            row_ver = int(row.get("version") or 1)
            for trial in (1, 2):
                body = sc.build_entity_action_body(
                    identity=rt["readIdentity"],
                    full_entity=spec["fullEntity"],
                    action=spec["action"],
                    row_id=row_id,
                    expected_version=row_ver,
                    direct_script=True,
                    parameters=spec["parameters"],
                )
                r = client.request(
                    "POST",
                    sc.entity_action_path(app_key, rt["deploymentId"]),
                    headers=sc.bearer_headers(tokens[app_key], with_body=True),
                    body=body,
                    parse_json=True,
                )
                _req(r["status"] == 200 and not r["appError"], f"directScript {app_key}.{spec['action']} trial {trial} failed: {r}")
            c1_targets[app_key] = {
                "id": int(row_id),
                "version": row_ver,
                "fullEntity": spec["fullEntity"],
                "action": spec["action"],
                "parameters": spec["parameters"],
            }

        for app_key, spec in sc.APPLICATION_ACTION_SPECS.items():
            rt = runtimes[app_key]
            body = sc.build_app_action_body(identity=rt["readIdentity"], action=spec["action"], parameters=spec["parameters"])
            r = client.request(
                "POST",
                sc.app_action_path(app_key, rt["deploymentId"]),
                headers=sc.bearer_headers(tokens[app_key], with_body=True),
                body=body,
                parse_json=True,
            )
            _req(r["status"] == 200 and not r["appError"], f"appAction {app_key}.{spec['action']} failed: {r}")

        # 5. Build & smoke-test Group C2 reversible actors (1 round trip each)
        c2_actors: list[dict[str, Any]] = [
            {
                "actorId": "dm-dev-01",
                "appKey": "device-management",
                "fullEntity": "/deviceManagement/device",
                "id": int(dm_c2_devs[0]["id"]),
                "version": int(dm_c2_devs[0]["version"]),
                "state": dm_c2_devs[0].get("lifecycleStatus") or "standby",
                "stateField": "lifecycleStatus",
                "steps": [
                    {"fromState": "standby", "toState": "running", "action": "activate", "fields": {}},
                    {"fromState": "running", "toState": "standby", "action": "standby", "fields": {}},
                ],
            },
            {
                "actorId": "dm-dev-02",
                "appKey": "device-management",
                "fullEntity": "/deviceManagement/device",
                "id": int(dm_c2_devs[1]["id"]),
                "version": int(dm_c2_devs[1]["version"]),
                "state": dm_c2_devs[1].get("lifecycleStatus") or "standby",
                "stateField": "lifecycleStatus",
                "steps": [
                    {"fromState": "standby", "toState": "running", "action": "activate", "fields": {}},
                    {"fromState": "running", "toState": "standby", "action": "standby", "fields": {}},
                ],
            },
            {
                "actorId": "crb-room-01",
                "appKey": "chess-room-booking",
                "fullEntity": "/chessRoomBooking/room",
                "id": int(crb_c2_room["id"]),
                "version": int(crb_c2_room["version"]),
                "state": crb_c2_room.get("availability") or "active",
                "stateField": "availability",
                "steps": [
                    {"fromState": "active", "toState": "maintenance", "action": "enter-maintenance", "fields": {"actionReason": "SOAK 维护切换"}},
                    {"fromState": "maintenance", "toState": "active", "action": "finish-maintenance", "fields": {"actionReason": "SOAK 维护恢复"}},
                ],
            },
            {
                "actorId": "crb-store-01",
                "appKey": "chess-room-booking",
                "fullEntity": "/chessRoomBooking/store",
                "id": int(crb_c2_store["id"]),
                "version": int(crb_c2_store["version"]),
                "state": crb_c2_store.get("availability") or "active",
                "stateField": "availability",
                "steps": [
                    {"fromState": "active", "toState": "suspended", "action": "suspend", "fields": {"actionReason": "SOAK 暂停切换"}},
                    {"fromState": "suspended", "toState": "active", "action": "resume", "fields": {"actionReason": "SOAK 恢复营业"}},
                ],
            },
            {
                "actorId": "vmi-shelf-01",
                "appKey": "vendor-managed-inventory",
                "fullEntity": "/inventory/shelf",
                "id": int(vmi_c2_shelf["id"]),
                "version": int(vmi_c2_shelf["version"]),
                "state": vmi_c2_shelf.get("status") or "active",
                "stateField": "status",
                "steps": [
                    {"fromState": "active", "toState": "maintenance", "action": "enter-maintenance", "fields": {"actionReason": "SOAK 货架校准"}},
                    {"fromState": "maintenance", "toState": "active", "action": "finish-maintenance", "fields": {"actionReason": "SOAK 校准完成"}},
                ],
            },
            {
                "actorId": "vmi-inv-01",
                "appKey": "vendor-managed-inventory",
                "fullEntity": "/inventory/storeInventory",
                "id": int(vmi_c2_inv["id"]),
                "version": int(vmi_c2_inv["version"]),
                "state": vmi_c2_inv.get("status") or "on_shelf",
                "stateField": "status",
                "steps": [
                    {"fromState": "on_shelf", "toState": "off_shelf", "action": "take-off-shelf", "fields": {}},
                    {"fromState": "off_shelf", "toState": "on_shelf", "action": "put-on-shelf", "fields": {}},
                ],
            },
            {
                "actorId": "ml-partner-01",
                "appKey": "member-loyalty",
                "fullEntity": "/memberLoyalty/partner",
                "id": int(ml_c2_partner["id"]),
                "version": int(ml_c2_partner["version"]),
                "state": ml_c2_partner.get("status") or "active",
                "stateField": "status",
                "steps": [
                    {"fromState": "active", "toState": "suspended", "action": "suspend", "fields": {"actionReason": "SOAK 渠道复核"}},
                    {"fromState": "suspended", "toState": "active", "action": "resume", "fields": {"actionReason": "SOAK 复核恢复"}},
                ],
            },
            {
                "actorId": "ml-policy-01",
                "appKey": "member-loyalty",
                "fullEntity": "/memberLoyalty/rewardPolicy",
                "id": int(ml_c2_policy["id"]),
                "version": int(ml_c2_policy["version"]),
                "state": ml_c2_policy.get("status") or "active",
                "stateField": "status",
                "steps": [
                    {"fromState": "active", "toState": "inactive", "action": "deactivate", "fields": {"actionReason": "SOAK 档期切换"}},
                    {"fromState": "inactive", "toState": "active", "action": "activate", "fields": {"actionReason": "SOAK 重新启用"}},
                ],
            },
            {
                "actorId": "ml-report-01",
                "appKey": "member-loyalty",
                "fullEntity": "/memberLoyalty/creditReport",
                "id": int(ml_c2_report["id"]),
                "version": int(ml_c2_report["version"]),
                "state": ml_c2_report.get("status") or "open",
                "stateField": "status",
                "steps": [
                    {"fromState": "open", "toState": "settled", "action": "settle", "fields": {}},
                    {"fromState": "settled", "toState": "open", "action": "reopen", "fields": {}},
                ],
            },
        ]

        # Smoke test 1 round-trip (2 transitions) per C2 actor to confirm live expectedVersion alignment & transitions
        for actor in c2_actors:
            app_key = actor["appKey"]
            rt = runtimes[app_key]
            for _ in range(2):
                step = next((s for s in actor["steps"] if s["fromState"] == actor["state"]), None)
                _req(step is not None, f"Actor {actor['actorId']} in unexpected state {actor['state']!r}")
                body = sc.build_entity_action_body(
                    identity=rt["readIdentity"],
                    full_entity=actor["fullEntity"],
                    action=step["action"],
                    row_id=actor["id"],
                    expected_version=actor["version"],
                    fields=step["fields"],
                )
                r = client.request(
                    "POST",
                    sc.entity_action_path(app_key, rt["deploymentId"]),
                    headers=sc.bearer_headers(tokens[app_key], with_body=True),
                    body=body,
                    parse_json=True,
                )
                _req(r["status"] == 200 and not r["appError"], f"C2 smoke {actor['actorId']}.{step['action']} failed: {r}")
                val = (r["json"] or {}).get("value") or {}
                actor["version"] = int(val.get("version") or (actor["version"] + 1))
                actor["state"] = step["toState"]

        # 6. Smoke-check all 7 Gateway services (reads + all 5 Group D create payloads) + VMI isolation probe
        for svc_key, cfg in prov["gatewayServices"].items():
            probe_entity = {
                "device_management_service": "device",
                "chess_room_booking_simulation": "room",
                "inventory_catalog_service": "product",
                "inventory_warehouse_service": "warehouse",
                "store_inventory_service": "storeInventory",
                "replenishment_order_service": "replenishmentOrder",
                "member_loyalty_service": "member",
            }[svc_key]
            _gw_get(client, f"/api/v1/gateway/services/{svc_key}/{probe_entity}_query?_pageNum=1&_pageSize=5", api_keys[svc_key])

        smoke_tag = time.strftime("%H%M%S", time.gmtime())
        soak_crb_order = sc.create_non_overlapping_crb_order(
            client,
            crb_key,
            merchant_id=int(crb_merchant["id"]),
            store_id=int(crb_active_store["id"]),
            room_id=int(crb_active_room["id"]),
            customer_id=int(crb_cust["id"]),
            hourly_rate=int(crb_active_room.get("hourlyRate") or 6800),
        )
        _gw_post(client, f"{dm_svc}/telemetry_create", dm_key, sc.build_dm_telemetry_payload(int(dm_gw_dev["id"]), breach=False))
        _gw_post(client, f"{crb_svc}/bookingIntake_create", crb_key, sc.build_crb_intake_payload(
            merchant_id=int(crb_merchant["id"]),
            store_id=int(crb_active_store["id"]),
            room_id=int(crb_active_room["id"]),
            order_id=int(soak_crb_order["id"]),
            intake_key=f"CRB-PF-{smoke_tag}",
            start_at=str(soak_crb_order["startAt"]),
            end_at=str(soak_crb_order["endAt"]),
            order_status=str(soak_crb_order["status"]),
            seq_num=1,
        ))
        _gw_post(client, f"{vmi_inv_svc}/stockMovement_create", vmi_inv_key, sc.build_vmi_movement_payload(
            line_no=f"VMI-PF-MV-{smoke_tag}",
            cn_id=int(vmi_cn["id"]),
            store_id=int(vmi_active_store["id"]),
            inv_id=int(vmi_d_inv["id"]),
            spec_id=int(vmi_d_spec["id"]),
            breach=False,
        ))
        _gw_post(client, f"{vmi_rep_svc}/replenishmentLine_create", vmi_rep_key, sc.build_vmi_repl_line_payload(
            item_code=f"VMI-PF-RL-{smoke_tag}",
            order_id=int(vmi_active_order["id"]),
            store_id=int(vmi_active_store["id"]),
            inv_id=int(vmi_d_inv["id"]),
            breach=False,
        ))
        _gw_post(client, f"{ml_svc}/loyaltyOrderSync_create", ml_key, sc.build_ml_order_sync_payload(
            sync_no=f"ML-PF-SY-{smoke_tag}",
            ext_order_no=f"VMI-PF-RO-{smoke_tag}",
            ext_store_code=str(vmi_active_store["code"]),
            member_id=int(ml_d_member["id"]),
            policy_id=int(ml_policies[0]["id"]),
            tier_mode=0,
        ))

        neg = client.request(
            "GET",
            f"{vmi_cat_svc}/storeInventory_query?_pageNum=1&_pageSize=5",
            headers=sc.gateway_headers(vmi_cat_key),
            parse_json=True,
        )
        _req(neg["status"] in (400, 403, 404), f"Expected 400/403/404 for VMI cross-domain probe, got {neg['status']}")

        manifest = {
            "schemaVersion": "magic-soak.preflight-manifest/v1",
            "generatedAtUtc": sc.utc_iso(),
            "baseUrl": base_url,
            "targetAddress": target_ip,
            "runtimes": runtimes,
            "gatewayServices": prov["gatewayServices"],
            "operators": {
                app_key: {
                    "operatorAccount": info["operatorAccount"],
                    "actionTokenFile": info["actionTokenFile"],
                }
                for app_key, info in prov["operators"].items()
            },
            "c1Targets": c1_targets,
            "c2Actors": c2_actors,
            "gatewayRefs": {
                "dmDeviceId": int(dm_gw_dev["id"]),
                "crbMerchantId": int(crb_merchant["id"]),
                "crbStoreId": int(crb_active_store["id"]),
                "crbRoomId": int(crb_active_room["id"]),
                "crbCustomerId": int(crb_cust["id"]),
                "crbRoomRate": int(crb_active_room.get("hourlyRate") or 6800),
                "crbOrderId": int(soak_crb_order["id"]),
                "crbOrderStartAt": str(soak_crb_order["startAt"]),
                "crbOrderEndAt": str(soak_crb_order["endAt"]),
                "crbOrderStatus": str(soak_crb_order["status"]),
                "crbNextSeq": 2,
                "vmiConsignmentNoteId": int(vmi_cn["id"]),
                "vmiStoreId": int(vmi_active_store["id"]),
                "vmiStoreCode": str(vmi_active_store["code"]),
                "vmiInventoryId": int(vmi_d_inv["id"]),
                "vmiSpecId": int(vmi_d_spec["id"]),
                "vmiOrderId": int(vmi_active_order["id"]),
                "mlMemberId": int(ml_d_member["id"]),
                "mlPolicyId": int(ml_policies[0]["id"]),
            },
            "dUpdatables": {
                "productSpec": {
                    "serviceKey": "inventory_catalog_service",
                    "entity": "productSpec",
                    "id": int(vmi_d_spec["id"]),
                    "version": int(vmi_d_spec["version"]),
                },
                "shelf": {
                    "serviceKey": "inventory_warehouse_service",
                    "entity": "shelf",
                    "id": int(vmi_d_shelf["id"]),
                    "version": int(vmi_d_shelf["version"]),
                },
                "storeInventory": {
                    "serviceKey": "store_inventory_service",
                    "entity": "storeInventory",
                    "id": int(vmi_d_inv["id"]),
                    "version": int(vmi_d_inv["version"]),
                },
                "member": {
                    "serviceKey": "member_loyalty_service",
                    "entity": "member",
                    "id": int(ml_upd_member["id"]),
                    "version": int(ml_upd_member["version"]),
                },
            },
        }
        out_path = state_dir / "bootstrap/preflight_manifest.json"
        out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({
            "status": "preflight-passed",
            "groupBEntitiesChecked": b_checked,
            "c1AppsChecked": len(c1_targets),
            "c2ActorsChecked": len(c2_actors),
            "gatewayServicesChecked": len(prov["gatewayServices"]),
            "vmiIsolationProbeStatus": neg["status"],
            "manifestPath": str(out_path),
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
