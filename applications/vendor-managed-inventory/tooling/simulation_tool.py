#!/usr/bin/env python3
"""Deterministic VMI 12-entity 4-domain Gateway + Bearer Apps-Action simulator: inspect/plan/run/verify."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import sys
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import resolve_app_model_root

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root("vendor-managed-inventory")
PKG_PREFIX = "inventory"
SERVICE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")

DOMAIN_SERVICES: tuple[dict[str, Any], ...] = (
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
)

SERVICE_BY_KEY: dict[str, dict[str, Any]] = {svc["key"]: svc for svc in DOMAIN_SERVICES}
SERVICE_KEY_BY_DOMAIN: dict[str, str] = {svc["domain"]: svc["key"] for svc in DOMAIN_SERVICES}
ENTITY_TO_SERVICE_KEY: dict[str, str] = {
    entity: svc["key"]
    for svc in DOMAIN_SERVICES
    for entity in svc["entities"]
}


class Failure(ValueError):
    pass


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Failure(message)


def service_key_for_entity(entity_name: str) -> str:
    svc_key = ENTITY_TO_SERVICE_KEY.get(entity_name)
    require(svc_key is not None, f"unknown VMI entity for domain routing: {entity_name!r}")
    return str(svc_key)


def resolve_domain_filter(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return tuple(svc["key"] for svc in DOMAIN_SERVICES)
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    require(bool(tokens), "empty --domains filter")
    selected_set: set[str] = set()
    for tok in tokens:
        if tok in SERVICE_BY_KEY:
            selected_set.add(tok)
        elif tok in SERVICE_KEY_BY_DOMAIN:
            selected_set.add(SERVICE_KEY_BY_DOMAIN[tok])
        else:
            raise Failure(f"unknown VMI domain or service key: {tok!r}")
    return tuple(svc["key"] for svc in DOMAIN_SERVICES if svc["key"] in selected_set)


def validate_domain_services(model_root: Path = MODEL_ROOT) -> None:
    entities_dir = model_root / "definition/application/entities"
    model_entities = {p.stem for p in entities_dir.glob("*.json")}
    require(bool(model_entities), f"no entity definitions found under {entities_dir}")

    seen: dict[str, str] = {}
    for svc in DOMAIN_SERVICES:
        svc_key = str(svc["key"])
        require(bool(SERVICE_KEY_RE.fullmatch(svc_key)), f"invalid service key format: {svc_key!r}")
        for ent in svc["entities"]:
            require(ent not in seen, f"entity {ent!r} duplicated across {seen.get(ent)!r} and {svc_key!r}")
            seen[ent] = svc_key
    missing = sorted(model_entities - set(seen))
    extra = sorted(set(seen) - model_entities)
    require(not missing and not extra, f"domain service entity mismatch: missing={missing}, extra={extra}")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def strict_json(raw: bytes | str) -> Any:
    def unique(items):
        result = {}
        for k, v in items:
            require(k not in result, f"duplicate JSON key: {k}")
            result[k] = v
        return result

    try:
        return json.loads(
            raw,
            object_pairs_hook=unique,
            parse_constant=lambda _: (_ for _ in ()).throw(Failure("nonfinite JSON")),
        )
    except (UnicodeError, json.JSONDecodeError):
        raise Failure("invalid JSON") from None


def parse_utc(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=20)
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "explicit timezone required")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_id(value: Any) -> int | None:
    if isinstance(value, dict) and value.get("id") is not None:
        return int(value["id"])
    if isinstance(value, (int, str)) and str(value).strip():
        return int(value)
    return None


def _action_step(
    target_key: str,
    entity: str,
    action: str,
    payload: dict[str, Any],
    *,
    expected_status: str,
    time_field: str,
    subject_field: str,
) -> dict[str, Any]:
    return {
        "targetKey": target_key,
        "entity": entity,
        "action": action,
        "payload": payload,
        "expectedStatus": expected_status,
        "timeField": time_field,
        "subjectField": subject_field,
    }


def _update_step(
    key: str,
    target_key: str,
    entity: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    return {
        "key": key,
        "targetKey": target_key,
        "entity": entity,
        "fields": fields,
    }


def simulation_plan(anchor_utc: str | None = None, run_id: str | None = None, mode: str = "seed") -> dict[str, Any]:
    require(mode in ("seed", "replay", "live-stream"), f"unsupported mode: {mode}")
    anchor = parse_utc(anchor_utc)
    if mode == "live-stream":
        rid = (run_id or secrets.token_hex(4)).upper()
    else:
        rid = (run_id or hashlib.sha256(f"{mode}:{iso_utc(anchor)}".encode()).hexdigest()[:12]).upper()
    t0 = iso_utc(anchor)
    t1 = iso_utc(anchor + timedelta(minutes=15))

    creates = [
        {"key": "supplier:root", "entity": "supplier", "values": {"code": f"VMI-SUP-{rid}-HQ", "name": "华东总仓供应链总部", "level": "headquarters", "contactName": "陈志远", "contactPhone": "021-50001001", "status": "active"}},
        {"key": "supplier:branch", "entity": "supplier", "values": {"code": f"VMI-SUP-{rid}-REG", "name": "华东冷链区域供货商", "level": "regional", "parentId": {"$ref": "supplier:root"}, "contactName": "周敏", "contactPhone": "021-50002002", "status": "active"}},
        {"key": "warehouse:main", "entity": "warehouse", "values": {"code": f"VMI-WH-{rid}", "name": "华东中心仓", "region": "华东", "address": "上海市浦东新区临港园区1号", "managerName": "王磊"}},
        {"key": "shelf:a1", "entity": "shelf", "values": {"code": f"VMI-SH-{rid}-A1", "name": "冷链主货架A1", "warehouseId": {"$ref": "warehouse:main"}, "zoneType": "cold_chain", "capacity": 500, "usedCapacity": 320}},
        {"key": "shelf:a2", "entity": "shelf", "values": {"code": f"VMI-SH-{rid}-A2", "name": "常温主货架A2", "warehouseId": {"$ref": "warehouse:main"}, "zoneType": "ambient", "capacity": 300, "usedCapacity": 120}},
        {"key": "product:drink", "entity": "product", "values": {"code": f"VMI-PR-{rid}-01", "name": "精品冷萃乌龙茶", "supplierId": {"$ref": "supplier:branch"}, "category": "即饮茶饮", "shelfLifeHours": 4320}},
        {"key": "product:tea", "entity": "product", "values": {"code": f"VMI-PR-{rid}-02", "name": "清香茉莉花茶礼盒", "supplierId": {"$ref": "supplier:branch"}, "category": "礼盒茶饮", "shelfLifeHours": 4320}},
        {"key": "productSpec:sku1", "entity": "productSpec", "values": {"sku": f"VMI-SKU-{rid}-500ML", "productId": {"$ref": "product:drink"}, "specName": "500ml*15整箱", "unitPrice": 68.5, "unitWeightKg": 7.5, "minOrderQty": 5}},
        {"key": "productSpec:sku2", "entity": "productSpec", "values": {"sku": f"VMI-SKU-{rid}-GIFT", "productId": {"$ref": "product:tea"}, "specName": "500ml*12礼盒装", "unitPrice": 54.0, "unitWeightKg": 6.0, "minOrderQty": 5}},
        {"key": "store:s1", "entity": "store", "values": {"code": f"VMI-ST-{rid}-01", "name": "陆家嘴旗舰店", "city": "上海", "warehouseId": {"$ref": "warehouse:main"}, "shelfIds": [{"$ref": "shelf:a1"}, {"$ref": "shelf:a2"}]}},
        {"key": "store:s2", "entity": "store", "values": {"code": f"VMI-ST-{rid}-02", "name": "西湖体验店", "city": "杭州", "warehouseId": {"$ref": "warehouse:main"}, "shelfIds": [{"$ref": "shelf:a2"}]}},
        {"key": "storeInventory:inv1", "entity": "storeInventory", "values": {"skuCode": f"VMI-INV-{rid}-01", "name": "旗舰店冷萃乌龙茶库存", "storeId": {"$ref": "store:s1"}, "warehouseId": {"$ref": "warehouse:main"}, "productSpecId": {"$ref": "productSpec:sku1"}, "shelfIds": [{"$ref": "shelf:a1"}], "unitPrice": 79.0, "stockCount": 8, "safetyStock": 15}},
        {"key": "storeInventory:inv2", "entity": "storeInventory", "values": {"skuCode": f"VMI-INV-{rid}-02", "name": "体验店茉莉花茶库存", "storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "productSpecId": {"$ref": "productSpec:sku2"}, "shelfIds": [{"$ref": "shelf:a2"}], "unitPrice": 66.0, "stockCount": 85, "safetyStock": 20}},
        # noteNo omitted on create so builtin codeGenerator issues CN-...
        {"key": "consignmentNote:cn1", "entity": "consignmentNote", "values": {"direction": "in", "supplierId": {"$ref": "supplier:branch"}, "warehouseId": {"$ref": "warehouse:main"}, "storeId": {"$ref": "store:s1"}, "plannedQuantity": 150, "status": "draft", "remarks": "首轮常规调拨补货"}},
        # orderNo omitted on create so builtin codeGenerator issues RO-...
        {"key": "replenishmentOrder:o1", "entity": "replenishmentOrder", "values": {"storeId": {"$ref": "store:s1"}, "warehouseId": {"$ref": "warehouse:main"}, "totalCost": 1580.0, "totalItems": 20}},
        {"key": "replenishmentOrder:o2", "entity": "replenishmentOrder", "values": {"storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "totalCost": 396.0, "totalItems": 6}},
        {"key": "replenishmentOrder:o3", "entity": "replenishmentOrder", "values": {"storeId": {"$ref": "store:s1"}, "warehouseId": {"$ref": "warehouse:main"}, "totalCost": 237.0, "totalItems": 3}},
        # Below-threshold stockMovement -> 0 alerts; above-threshold stockMovement -> 1 warning alert
        {"key": "stockMovement:low", "entity": "stockMovement", "values": {"lineNo": f"VMI-MV-{rid}-01", "direction": "out", "consignmentNoteId": {"$ref": "consignmentNote:cn1"}, "storeId": {"$ref": "store:s1"}, "inventoryId": {"$ref": "storeInventory:inv1"}, "productSpecId": {"$ref": "productSpec:sku1"}, "quantity": 20, "unitPrice": 68.5, "occurredAt": t0}},
        {"key": "stockMovement:high", "entity": "stockMovement", "values": {"lineNo": f"VMI-MV-{rid}-02", "direction": "in", "consignmentNoteId": {"$ref": "consignmentNote:cn1"}, "storeId": {"$ref": "store:s1"}, "inventoryId": {"$ref": "storeInventory:inv1"}, "productSpecId": {"$ref": "productSpec:sku1"}, "quantity": 150, "unitPrice": 68.5, "occurredAt": t1}},
        # High-value replenishmentLine -> 1 warning alert; subtotal computed server-side
        {"key": "replenishmentLine:high", "entity": "replenishmentLine", "values": {"itemCode": f"VMI-RL-{rid}-01", "orderId": {"$ref": "replenishmentOrder:o1"}, "storeId": {"$ref": "store:s1"}, "inventoryId": {"$ref": "storeInventory:inv1"}, "quantity": 20, "unitPrice": 79.0, "occurredAt": t1}},
    ]
    post_action_creates: list[dict[str, Any]] = []
    update_steps: list[dict[str, Any]] = []
    delete_steps: list[dict[str, Any]] = []
    alert_triage_steps: list[dict[str, Any]] = []

    actions = [
        _action_step("storeInventory:inv1", "storeInventory", "mark-low-stock", {}, expected_status="low_stock", time_field="lowStockAt", subject_field="lowStockBy"),
        _action_step("replenishmentOrder:o1", "replenishmentOrder", "approve", {}, expected_status="approved", time_field="approvedAt", subject_field="approvedBy"),
        _action_step("replenishmentOrder:o1", "replenishmentOrder", "start-fulfill", {}, expected_status="fulfilling", time_field="fulfilledAt", subject_field="fulfilledBy"),
        _action_step("replenishmentOrder:o1", "replenishmentOrder", "complete", {}, expected_status="completed", time_field="completedAt", subject_field="completedBy"),
        _action_step("replenishmentOrder:o2", "replenishmentOrder", "approve", {}, expected_status="approved", time_field="approvedAt", subject_field="approvedBy"),
        _action_step("replenishmentOrder:o3", "replenishmentOrder", "cancel", {"cancelReason": "门店临时调整档期并取消补货"}, expected_status="canceled", time_field="canceledAt", subject_field="canceledBy"),
    ]
    expected_alerts = 2

    if mode in ("replay", "live-stream"):
        creates.extend([
            {"key": "supplier:branch2", "entity": "supplier", "values": {"code": f"VMI-SUP-{rid}-BR", "name": "华南区域末端网点", "level": "branch", "parentId": {"$ref": "supplier:branch"}, "contactName": "林晓", "contactPhone": "0755-80003003", "status": "active"}},
            {"key": "warehouse:wh2", "entity": "warehouse", "values": {"code": f"VMI-WH-{rid}-B", "name": "华南分拨中心仓", "region": "华南", "address": "深圳市前海保税港区8号", "managerName": "赵刚"}},
            {"key": "warehouse:lifecycle", "entity": "warehouse", "values": {"code": f"VMI-WH-{rid}-LC", "name": "临时中转备仓", "region": "华东", "address": "苏州市工业园区物流港9号", "managerName": "孙强"}},
            {"key": "shelf:b1", "entity": "shelf", "values": {"code": f"VMI-SH-{rid}-B1", "name": "华南常温主货架B1", "warehouseId": {"$ref": "warehouse:wh2"}, "zoneType": "ambient", "capacity": 400, "usedCapacity": 180}},
            {"key": "shelf:lifecycle", "entity": "shelf", "values": {"code": f"VMI-SH-{rid}-LC", "name": "保税备品货架LC", "warehouseId": {"$ref": "warehouse:wh2"}, "zoneType": "bonded", "capacity": 200, "usedCapacity": 50}},
            {"key": "product:lifecycle", "entity": "product", "values": {"code": f"VMI-PR-{rid}-LC", "name": "季节限定桂花乌龙", "supplierId": {"$ref": "supplier:branch"}, "category": "限定茶饮", "shelfLifeHours": 720}},
            {"key": "productSpec:sku3", "entity": "productSpec", "values": {"sku": f"VMI-SKU-{rid}-LC", "productId": {"$ref": "product:tea"}, "specName": "试饮小包装", "unitPrice": 48.0, "unitWeightKg": 5.0, "minOrderQty": 2}},
            {"key": "store:s3", "entity": "store", "values": {"code": f"VMI-ST-{rid}-03", "name": "南山试点门店", "city": "深圳", "warehouseId": {"$ref": "warehouse:wh2"}, "shelfIds": [{"$ref": "shelf:b1"}]}},
            {"key": "storeInventory:inv3", "entity": "storeInventory", "values": {"skuCode": f"VMI-INV-{rid}-03", "name": "体验店断货补采商品", "storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "productSpecId": {"$ref": "productSpec:sku2"}, "shelfIds": [{"$ref": "shelf:a2"}], "unitPrice": 66.0, "stockCount": 0, "safetyStock": 20}},
            {"key": "storeInventory:inv4", "entity": "storeInventory", "values": {"skuCode": f"VMI-INV-{rid}-04", "name": "体验店下架调整商品", "storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "productSpecId": {"$ref": "productSpec:sku1"}, "shelfIds": [{"$ref": "shelf:a2"}], "unitPrice": 79.0, "stockCount": 30, "safetyStock": 10}},
            {"key": "consignmentNote:cn2", "entity": "consignmentNote", "values": {"direction": "out", "supplierId": {"$ref": "supplier:branch"}, "warehouseId": {"$ref": "warehouse:main"}, "storeId": {"$ref": "store:s2"}, "plannedQuantity": 60, "status": "draft", "remarks": "西湖体验店协同退调"}},
            {"key": "consignmentNote:cn3", "entity": "consignmentNote", "values": {"direction": "in", "supplierId": {"$ref": "supplier:branch"}, "warehouseId": {"$ref": "warehouse:main"}, "storeId": {"$ref": "store:s1"}, "plannedQuantity": 40, "status": "draft", "remarks": "临时计划取消演练调拨单"}},
            {"key": "replenishmentOrder:o4", "entity": "replenishmentOrder", "values": {"storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "totalCost": 660.0, "totalItems": 10}},
            {"key": "replenishmentOrder:o5", "entity": "replenishmentOrder", "values": {"storeId": {"$ref": "store:s2"}, "warehouseId": {"$ref": "warehouse:main"}, "totalCost": 6600.0, "totalItems": 100}},
            {"key": "stockMovement:critical", "entity": "stockMovement", "values": {"lineNo": f"VMI-MV-{rid}-03", "direction": "in", "consignmentNoteId": {"$ref": "consignmentNote:cn2"}, "storeId": {"$ref": "store:s2"}, "inventoryId": {"$ref": "storeInventory:inv2"}, "productSpecId": {"$ref": "productSpec:sku2"}, "quantity": 520, "unitPrice": 66.0, "occurredAt": t1}},
            {"key": "replenishmentLine:low", "entity": "replenishmentLine", "values": {"itemCode": f"VMI-RL-{rid}-02", "orderId": {"$ref": "replenishmentOrder:o4"}, "storeId": {"$ref": "store:s2"}, "inventoryId": {"$ref": "storeInventory:inv2"}, "quantity": 5, "unitPrice": 66.0, "occurredAt": t0}},
            {"key": "replenishmentLine:critical", "entity": "replenishmentLine", "values": {"itemCode": f"VMI-RL-{rid}-03", "orderId": {"$ref": "replenishmentOrder:o5"}, "storeId": {"$ref": "store:s2"}, "inventoryId": {"$ref": "storeInventory:inv2"}, "quantity": 100, "unitPrice": 66.0, "occurredAt": t1}},
        ])
        actions.extend([
            _action_step("warehouse:lifecycle", "warehouse", "suspend", {"actionReason": "中转仓年度消防例行检修"}, expected_status="suspended", time_field="suspendedAt", subject_field="suspendedBy"),
            _action_step("warehouse:lifecycle", "warehouse", "resume", {"actionReason": "消防复检合格恢复收发货"}, expected_status="active", time_field="resumedAt", subject_field="resumedBy"),
            _action_step("warehouse:lifecycle", "warehouse", "close", {"actionReason": "临时租约到期正式关仓"}, expected_status="closed", time_field="closedAt", subject_field="closedBy"),
            _action_step("shelf:lifecycle", "shelf", "enter-maintenance", {"actionReason": "货架承重梁激光校准"}, expected_status="maintenance", time_field="maintenanceEnteredAt", subject_field="maintenanceEnteredBy"),
            _action_step("shelf:lifecycle", "shelf", "finish-maintenance", {"actionReason": "激光校准完成恢复可用"}, expected_status="active", time_field="maintenanceFinishedAt", subject_field="maintenanceFinishedBy"),
            _action_step("shelf:lifecycle", "shelf", "close", {"actionReason": "试运行货架停用拆除"}, expected_status="closed", time_field="closedAt", subject_field="closedBy"),
            _action_step("product:lifecycle", "product", "deactivate", {"actionReason": "季度盘点暂停供应"}, expected_status="inactive", time_field="deactivatedAt", subject_field="deactivatedBy"),
            _action_step("product:lifecycle", "product", "activate", {"actionReason": "盘点无误恢复目录供应"}, expected_status="active", time_field="activatedAt", subject_field="activatedBy"),
            _action_step("product:lifecycle", "product", "discontinue", {"actionReason": "季节限定款清仓停产"}, expected_status="discontinued", time_field="discontinuedAt", subject_field="discontinuedBy"),
            _action_step("productSpec:sku3", "productSpec", "deactivate", {"actionReason": "小包装规格换版暂停订购"}, expected_status="inactive", time_field="deactivatedAt", subject_field="deactivatedBy"),
            _action_step("productSpec:sku3", "productSpec", "activate", {}, expected_status="active", time_field="activatedAt", subject_field="activatedBy"),
            _action_step("store:s3", "store", "suspend", {"actionReason": "试点门店装修升级"}, expected_status="suspended", time_field="suspendedAt", subject_field="suspendedBy"),
            _action_step("store:s3", "store", "resume", {}, expected_status="active", time_field="resumedAt", subject_field="resumedBy"),
            _action_step("store:s3", "store", "close", {"actionReason": "试点期结束门店迁址"}, expected_status="closed", time_field="closedAt", subject_field="closedBy"),
            _action_step("storeInventory:inv3", "storeInventory", "mark-out-of-stock", {}, expected_status="out_of_stock", time_field="outOfStockAt", subject_field="outOfStockBy"),
            _action_step("storeInventory:inv3", "storeInventory", "restock", {}, expected_status="on_shelf", time_field="restockedAt", subject_field="restockedBy"),
            _action_step("storeInventory:inv3", "storeInventory", "mark-out-of-stock", {}, expected_status="out_of_stock", time_field="outOfStockAt", subject_field="outOfStockBy"),
            _action_step("storeInventory:inv4", "storeInventory", "take-off-shelf", {}, expected_status="off_shelf", time_field="offShelfAt", subject_field="offShelfBy"),
            _action_step("storeInventory:inv4", "storeInventory", "put-on-shelf", {}, expected_status="on_shelf", time_field="onShelfAt", subject_field="onShelfBy"),
            _action_step("storeInventory:inv4", "storeInventory", "take-off-shelf", {}, expected_status="off_shelf", time_field="offShelfAt", subject_field="offShelfBy"),
            _action_step("replenishmentOrder:o5", "replenishmentOrder", "approve", {}, expected_status="approved", time_field="approvedAt", subject_field="approvedBy"),
            _action_step("replenishmentOrder:o5", "replenishmentOrder", "start-fulfill", {}, expected_status="fulfilling", time_field="fulfilledAt", subject_field="fulfilledBy"),
            _action_step("consignmentNote:cn1", "consignmentNote", "submit", {}, expected_status="submitted", time_field="submittedAt", subject_field="submittedBy"),
            _action_step("consignmentNote:cn1", "consignmentNote", "complete", {}, expected_status="completed", time_field="completedAt", subject_field="completedBy"),
            _action_step("consignmentNote:cn2", "consignmentNote", "submit", {}, expected_status="submitted", time_field="submittedAt", subject_field="submittedBy"),
            _action_step("consignmentNote:cn3", "consignmentNote", "cancel", {"actionReason": "门店临时调整档期取消调拨"}, expected_status="canceled", time_field="canceledAt", subject_field="canceledBy"),
        ])
        update_steps.extend([
            _update_step("upd:supplier:branch2:1", "supplier:branch2", "supplier", {"status": "suspended", "contactPhone": "0755-80003999"}),
            _update_step("upd:supplier:branch2:2", "supplier:branch2", "supplier", {"status": "active", "contactPhone": "0755-80003888"}),
            _update_step("upd:supplier:branch2:3", "supplier:branch2", "supplier", {"status": "archived"}),
            _update_step("upd:consignmentNote:cn1:1", "consignmentNote:cn1", "consignmentNote", {"remarks": "已提交仓库复核备货"}),
            _update_step("upd:consignmentNote:cn1:2", "consignmentNote:cn1", "consignmentNote", {"plannedQuantity": 160, "remarks": "调拨完成并自动销项待办"}),
            _update_step("upd:consignmentNote:cn2:1", "consignmentNote:cn2", "consignmentNote", {"remarks": "退调通知已发出等待仓店协同"}),
            _update_step("upd:shelf:b1:1", "shelf:b1", "shelf", {"usedCapacity": 210}),
            _update_step("upd:storeInventory:inv2:1", "storeInventory:inv2", "storeInventory", {"stockCount": 135}),
        ])
        alert_triage_steps.extend([
            {
                "key": "triage:alert1:ack",
                "slot": 0,
                "entity": "inventoryAlert",
                "action": "acknowledge",
                "payload": {"ackNote": "值班仓管已确认异动数量并核对调拨单"},
                "expectedStatus": "acknowledged",
                "timeField": "acknowledgedAt",
                "subjectField": "acknowledgedBy",
            },
            {
                "key": "triage:alert2:ack",
                "slot": 1,
                "entity": "inventoryAlert",
                "action": "acknowledge",
                "payload": {"ackNote": "已签收复盘大额补货异常明细"},
                "expectedStatus": "acknowledged",
                "timeField": "acknowledgedAt",
                "subjectField": "acknowledgedBy",
            },
            {
                "key": "triage:alert2:resolve",
                "slot": 1,
                "entity": "inventoryAlert",
                "action": "resolve",
                "payload": {"resolution": "已完成实物盘点与台账核销，闭环解除告警"},
                "expectedStatus": "resolved",
                "timeField": "resolvedAt",
                "subjectField": "resolvedBy",
            },
        ])
        expected_alerts = 4

    for step in creates:
        step["serviceKey"] = service_key_for_entity(step["entity"])

    return {
        "schemaVersion": "vendor-managed-inventory.simulation-plan/v1",
        "mode": mode,
        "runId": rid,
        "anchorUtc": iso_utc(anchor),
        "domainServices": [
            {
                "key": svc["key"],
                "domain": svc["domain"],
                "showName": svc["showName"],
                "description": svc["description"],
                "entities": list(svc["entities"]),
            }
            for svc in DOMAIN_SERVICES
        ],
        "creates": creates,
        "actions": actions,
        "updateSteps": update_steps,
        "deleteSteps": delete_steps,
        "alertTriageSteps": alert_triage_steps,
        "postActionCreates": post_action_creates,
        "expectedAlertCount": expected_alerts,
    }


def _read_secret(path: str | None, env_name: str, label: str) -> str:
    if path:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600,
                f"{label} file requires owned regular mode 0600",
            )
            raw = os.read(fd, 16385)
            require(len(raw) <= 16384, f"{label} file too large")
            value = raw.decode().strip()
        finally:
            os.close(fd)
    else:
        value = os.environ.get(env_name, "").strip()
    require(bool(value) and len(value) <= 16384, f"missing {label}")
    return value


def _tls_context(ca_file: str | None = None, trust_leaf: bool = False) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(Path(ca_file).expanduser()) if ca_file else None)
    if trust_leaf:
        require(bool(ca_file) and hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"), "explicit leaf trust unsupported")
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_json(
    opener,
    method: str,
    url: str,
    headers: dict[str, str],
    body: Any = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    raw_body = dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=raw_body, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload = resp.read((8 << 20) + 1)
            require(len(payload) <= (8 << 20), "response exceeded 8MiB")
            parsed = strict_json(payload)
            if isinstance(parsed, dict) and (parsed.get("error") is not None or parsed.get("errorCode")):
                raise Failure(f"API error {method} {url}: {parsed.get('error') or parsed.get('errorReason') or parsed.get('errorCode')}")
            return resp.status, parsed
    except HTTPError as exc:
        err_raw = exc.read(1 << 20)
        raise Failure(f"HTTP {exc.code} {url}: {err_raw.decode('utf-8', 'replace')}") from exc
    except URLError as exc:
        raise Failure(f"request error {url}: {exc.reason}") from exc


def _http_status(
    opener,
    method: str,
    url: str,
    headers: dict[str, str],
    body: Any = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    raw_body = dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=raw_body, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(256 << 10)
            parsed = None
            if raw:
                try:
                    parsed = strict_json(raw)
                except Failure:
                    parsed = None
            return int(resp.status), parsed
    except HTTPError as exc:
        try:
            err_raw = exc.read(256 << 10)
            parsed = None
            if err_raw:
                try:
                    parsed = strict_json(err_raw)
                except Failure:
                    parsed = None
            return int(exc.code), parsed
        finally:
            exc.close()
    except URLError as exc:
        raise Failure(f"request error {url}: {exc.reason}") from exc


def _build_opener(ca_file: str | None, trust_leaf: bool):
    ctx = _tls_context(ca_file, trust_leaf)
    target = (os.environ.get("MAGICTEST_TARGET_ADDRESS") or "").strip()
    if not target:
        return build_opener(_NoRedirect(), HTTPSHandler(context=ctx))

    class _TargetHTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            class _SniConn(http.client.HTTPSConnection):
                def __init__(self, host, port=None, **kwargs):
                    parsed = urlsplit(f"https://{host}")
                    self._sni_host = parsed.hostname or host
                    super().__init__(target, port=parsed.port or port or 443, **kwargs)

                def connect(self):
                    sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
                    self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_host)

            return self.do_open(_SniConn, req, context=ctx)

    return build_opener(_NoRedirect(), _TargetHTTPSHandler())


def load_service_routes(args: argparse.Namespace) -> dict[str, dict[str, str]]:
    if args.service_map:
        raw_doc = strict_json(Path(args.service_map).expanduser().read_text(encoding="utf-8"))
        require(isinstance(raw_doc, dict) and isinstance(raw_doc.get("services"), dict), "service-map requires object field 'services'")
        routes: dict[str, dict[str, str]] = {}
        for svc_key, cfg in raw_doc["services"].items():
            require(svc_key in SERVICE_BY_KEY, f"unknown serviceKey in service-map: {svc_key!r}")
            require(isinstance(cfg, dict), f"service-map entry {svc_key!r} must be an object")
            svc_url = str(cfg.get("serviceUrl") or "").strip().rstrip("/")
            require(bool(svc_url), f"service-map entry {svc_key!r} missing serviceUrl")
            key_file = cfg.get("apiKeyFile")
            require(bool(key_file), f"service-map entry {svc_key!r} missing apiKeyFile")
            api_key = _read_secret(str(key_file), f"INVENTORY_SIM_API_KEY_{svc_key.upper()}", f"ApiKey ({svc_key})")
            routes[svc_key] = {"serviceUrl": svc_url, "apiKey": api_key}
        require(bool(routes), "service-map services object is empty")
        return routes

    base_svc_url = str(args.service_url or "").strip().rstrip("/")
    require(bool(base_svc_url), "missing --service-url or --service-map")
    api_key = _read_secret(args.api_key_file, "INVENTORY_SIM_API_KEY", "ApiKey")
    return {
        svc["key"]: {"serviceUrl": base_svc_url, "apiKey": api_key}
        for svc in DOMAIN_SERVICES
    }


def _resolve_value(val: Any, id_map: dict[str, int | str]) -> Any:
    if isinstance(val, dict) and set(val) == {"$ref"}:
        ref = val["$ref"]
        require(ref in id_map, f"unresolved reference {ref}")
        return {"id": int(id_map[ref])}
    if isinstance(val, list):
        return [_resolve_value(item, id_map) for item in val]
    return val


def _gateway_headers(api_key: str, *, with_body: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"ApiKey {api_key}", "Accept": "application/json"}
    if with_body:
        headers["Content-Type"] = "application/json"
    return headers


def _save_journal(
    journal_path: Path,
    run_id: str,
    identity: dict[str, Any] | None,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    *,
    completed_updates: list[str] | None = None,
    completed_deletes: list[str] | None = None,
    alert_targets: dict[str, Any] | None = None,
) -> None:
    journal_path.write_text(
        dumps({
            "planRunId": run_id,
            "identity": identity,
            "ids": id_map,
            "versions": version_map,
            "actions": completed_actions,
            "updates": list(completed_updates or []),
            "deletes": list(completed_deletes or []),
            "alertTargets": dict(alert_targets or {}),
        }) + "\n",
        encoding="utf-8",
    )


def inspect_remote(
    routes: dict[str, dict[str, str]],
    opener,
    selected_services: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    selected = selected_services or tuple(
        svc["key"] for svc in DOMAIN_SERVICES if svc["key"] in routes
    )
    require(bool(selected), "no services selected for inspection")
    counts: dict[str, int] = {}
    service_counts: dict[str, int] = {}
    query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_needTotal": "true", "_viewType": "detail"})
    for svc_key in selected:
        require(svc_key in routes, f"missing service route for {svc_key!r}")
        route = routes[svc_key]
        headers = _gateway_headers(route["apiKey"])
        svc_total = 0
        for name in SERVICE_BY_KEY[svc_key]["entities"]:
            _, doc = _http_json(opener, "GET", f"{route['serviceUrl']}/{name}_query?{query_qs}", headers)
            pagination = doc.get("pagination") or {}
            cnt = int(pagination.get("total") if pagination.get("total") is not None else len(doc.get("values") or []))
            counts[name] = cnt
            svc_total += cnt
        service_counts[svc_key] = svc_total
    total = sum(counts.values())
    return {
        "empty": total == 0,
        "totalRecords": total,
        "selectedServices": list(selected),
        "counts": counts,
        "serviceCounts": service_counts,
    }


def _normalize_action_identity(scope: dict[str, Any]) -> dict[str, Any]:
    return {
        "namespace": str(scope["namespace"]),
        "deploymentId": str(scope["deploymentId"]),
        "installationId": str(int(scope["installationId"])),
        "runtimeApplicationUuid": str(scope["runtimeApplicationUuid"]),
        "generation": int(scope["generation"]),
        "executionEpoch": int(scope["executionEpoch"]),
        "artifactDigest": str(scope["artifactDigest"]),
    }


def _save_state_snapshot(
    journal_path: Path,
    plan_run_id: str,
    identity_holder: dict[str, Any],
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    completed_updates: list[str],
    completed_deletes: list[str],
    alert_targets: dict[str, Any],
) -> None:
    _save_journal(
        journal_path,
        plan_run_id,
        identity_holder["identity"],
        id_map,
        version_map,
        completed_actions,
        completed_updates=completed_updates,
        completed_deletes=completed_deletes,
        alert_targets=alert_targets,
    )


def _execute_create_batch(
    steps: list[dict[str, Any]],
    routes: dict[str, dict[str, str]],
    opener,
    plan_run_id: str,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    identity_holder: dict[str, Any],
    journal_path: Path,
    used_services: set[str],
    completed_updates: list[str] | None = None,
    completed_deletes: list[str] | None = None,
    alert_targets: dict[str, Any] | None = None,
) -> None:
    upd_list = completed_updates if completed_updates is not None else []
    del_list = completed_deletes if completed_deletes is not None else []
    alerts_dict = alert_targets if alert_targets is not None else {}
    for step in steps:
        k = step["key"]
        svc_key = step.get("serviceKey") or service_key_for_entity(step["entity"])
        used_services.add(svc_key)
        if k in id_map:
            continue
        route = routes[svc_key]
        gw_headers = _gateway_headers(route["apiKey"], with_body=True)
        payload = {fname: _resolve_value(fval, id_map) for fname, fval in step["values"].items()}
        _, resp = _http_json(opener, "POST", f"{route['serviceUrl']}/{step['entity']}_create", gw_headers, payload)
        val = resp.get("value") or {}
        require("id" in val, f"create {k} missing id: {resp}")
        receipt = resp.get("receipt") or {}
        scope = receipt.get("identity") if isinstance(receipt, dict) else None
        if isinstance(scope, dict) and scope.get("deploymentId"):
            norm_scope = _normalize_action_identity(scope)
            if identity_holder["identity"] is None:
                identity_holder["identity"] = norm_scope
            else:
                require(identity_holder["identity"] == norm_scope, f"execution identity changed on {k}")
        id_map[k] = val["id"]
        version_map[k] = int(val.get("version") or (receipt.get("version") if isinstance(receipt, dict) else None) or 1)
        _save_state_snapshot(
            journal_path, plan_run_id, identity_holder, id_map, version_map,
            completed_actions, upd_list, del_list, alerts_dict,
        )


def _execute_action_step(
    *,
    sig: str,
    entity: str,
    action: str,
    target_key: str,
    payload: dict[str, Any],
    opener,
    action_url: str,
    act_headers: dict[str, str],
    norm_scope: dict[str, Any],
    plan_run_id: str,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    identity_holder: dict[str, Any],
    journal_path: Path,
    completed_updates: list[str],
    completed_deletes: list[str],
    alert_targets: dict[str, Any],
) -> None:
    if sig in completed_actions:
        return
    target_id = id_map[target_key]
    expected_version = int(version_map[target_key])
    op_id = secrets.token_hex(16)
    body = {
        "apiVersion": "magic.entity-action/v1",
        "operationId": op_id,
        "identity": norm_scope,
        "entity": f"/{PKG_PREFIX}/{entity}",
        "action": action,
        "id": str(target_id),
        "expectedVersion": str(expected_version),
        "fields": [{"name": k, "value": v} for k, v in sorted(payload.items())],
    }
    _, resp = _http_json(opener, "POST", action_url, act_headers, body)
    receipt = resp.get("value") if isinstance(resp, dict) else None
    require(
        isinstance(receipt, dict)
        and receipt.get("apiVersion") == "magic.entity-action/v1"
        and receipt.get("operationId") == op_id
        and receipt.get("action") == action
        and str(receipt.get("id") or "") == str(target_id),
        f"invalid action receipt on {sig}: {resp}",
    )
    next_ver = int(receipt["version"])
    require(next_ver == expected_version + 1, f"unexpected version on {sig}: {receipt}")
    version_map[target_key] = next_ver
    completed_actions.append(sig)
    _save_state_snapshot(
        journal_path, plan_run_id, identity_holder, id_map, version_map,
        completed_actions, completed_updates, completed_deletes, alert_targets,
    )


def _execute_update_batch(
    steps: list[dict[str, Any]],
    routes: dict[str, dict[str, str]],
    opener,
    plan_run_id: str,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    completed_updates: list[str],
    completed_deletes: list[str],
    alert_targets: dict[str, Any],
    identity_holder: dict[str, Any],
    journal_path: Path,
    used_services: set[str],
) -> None:
    for step in steps:
        ukey = step["key"]
        svc_key = step.get("serviceKey") or service_key_for_entity(step["entity"])
        used_services.add(svc_key)
        if ukey in completed_updates:
            continue
        target_key = step["targetKey"]
        require(target_key in id_map, f"update {ukey} references missing record {target_key}")
        target_id = id_map[target_key]
        expected_version = int(version_map[target_key])
        route = routes[svc_key]
        gw_headers = _gateway_headers(route["apiKey"], with_body=True)
        resolved_fields = {fname: _resolve_value(fval, id_map) for fname, fval in step["fields"].items()}
        payload = {"version": expected_version, **resolved_fields}
        _, resp = _http_json(opener, "PUT", f"{route['serviceUrl']}/{step['entity']}_update/{int(target_id)}", gw_headers, payload)
        val = resp.get("value") if isinstance(resp, dict) else None
        receipt = resp.get("receipt") if isinstance(resp, dict) else None
        if isinstance(receipt, dict) and receipt.get("identity"):
            norm_scope = _normalize_action_identity(receipt["identity"])
            if identity_holder["identity"] is None:
                identity_holder["identity"] = norm_scope
            else:
                require(identity_holder["identity"] == norm_scope, f"execution identity changed on {ukey}")
        require(isinstance(val, dict) and str(val.get("id") or "") == str(target_id), f"invalid update response on {ukey}: {resp}")
        next_ver = int(val.get("version") or (receipt.get("version") if isinstance(receipt, dict) else None) or (expected_version + 1))
        require(next_ver >= expected_version + 1, f"update version did not advance on {ukey}: {resp}")
        version_map[target_key] = next_ver
        completed_updates.append(ukey)
        _save_state_snapshot(
            journal_path, plan_run_id, identity_holder, id_map, version_map,
            completed_actions, completed_updates, completed_deletes, alert_targets,
        )


def _execute_delete_batch(
    steps: list[dict[str, Any]],
    routes: dict[str, dict[str, str]],
    opener,
    plan_run_id: str,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    completed_updates: list[str],
    completed_deletes: list[str],
    alert_targets: dict[str, Any],
    identity_holder: dict[str, Any],
    journal_path: Path,
    used_services: set[str],
) -> None:
    for step in steps:
        dkey = step["key"]
        svc_key = step.get("serviceKey") or service_key_for_entity(step["entity"])
        used_services.add(svc_key)
        if dkey in completed_deletes:
            continue
        target_key = step["targetKey"]
        require(target_key in id_map, f"delete {dkey} references missing record {target_key}")
        target_id = int(id_map[target_key])
        expected_version = int(version_map[target_key])
        route = routes[svc_key]
        gw_headers = _gateway_headers(route["apiKey"])
        qs = urlencode({"expectedVersion": expected_version})
        _, resp = _http_json(opener, "DELETE", f"{route['serviceUrl']}/{step['entity']}_delete/{target_id}?{qs}", gw_headers)
        receipt = resp.get("receipt") if isinstance(resp, dict) else None
        if isinstance(receipt, dict) and receipt.get("identity"):
            norm_scope = _normalize_action_identity(receipt["identity"])
            if identity_holder["identity"] is None:
                identity_holder["identity"] = norm_scope
            else:
                require(identity_holder["identity"] == norm_scope, f"execution identity changed on {dkey}")
        completed_deletes.append(dkey)
        _save_state_snapshot(
            journal_path, plan_run_id, identity_holder, id_map, version_map,
            completed_actions, completed_updates, completed_deletes, alert_targets,
        )


def _poll_open_derived_alerts(
    routes: dict[str, dict[str, str]],
    opener,
    id_map: dict[str, Any],
    min_count: int,
    wait_seconds: int,
) -> list[dict[str, Any]]:
    svc_key = "store_inventory_service"
    require(svc_key in routes, f"missing service route for {svc_key!r}")
    route = routes[svc_key]
    headers = _gateway_headers(route["apiKey"])
    query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_viewType": "detail"})
    tracked_store_ids = {int(v) for k, v in id_map.items() if k.startswith("store:")}
    tracked_inv_ids = {int(v) for k, v in id_map.items() if k.startswith("storeInventory:")}

    deadline = time.monotonic() + max(1, int(wait_seconds))
    matched: list[dict[str, Any]] = []
    while True:
        _, doc = _http_json(opener, "GET", f"{route['serviceUrl']}/inventoryAlert_query?{query_qs}", headers)
        rows = doc.get("values") or []
        candidate_open: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("status") or "open") != "open":
                continue
            sid = _extract_id(row.get("storeId"))
            iid = _extract_id(row.get("inventoryId"))
            if sid is not None and iid is not None and (sid not in tracked_store_ids or iid not in tracked_inv_ids):
                continue
            candidate_open.append(row)
        candidate_open.sort(key=lambda r: (str(r.get("alertCode") or ""), int(r["id"])))
        matched = candidate_open
        if len(matched) >= min_count or time.monotonic() >= deadline:
            break
        time.sleep(1.5)
    require(len(matched) >= min_count, f"expected at least {min_count} open derived inventoryAlert rows for triage, got {len(matched)}")
    return matched


def run_plan(args: argparse.Namespace) -> dict[str, Any]:
    require(args.plan is not None, "--plan is required for run")
    require(bool(str(args.action_url or "").strip()), "--action-url is required for run")
    plan = strict_json(Path(args.plan).read_text(encoding="utf-8"))
    routes = load_service_routes(args)
    pre_creates = list(plan.get("creates") or [])
    update_steps = list(plan.get("updateSteps") or [])
    delete_steps = list(plan.get("deleteSteps") or [])
    post_creates = list(plan.get("postActionCreates") or [])
    alert_triage_steps = list(plan.get("alertTriageSteps") or [])
    for step in (*pre_creates, *update_steps, *delete_steps, *post_creates):
        svc_key = step.get("serviceKey") or service_key_for_entity(step["entity"])
        require(svc_key in routes, f"missing service route for {svc_key!r}")

    action_token = _read_secret(args.action_token_file, "INVENTORY_SIM_ACTION_TOKEN", "ActionToken")
    state_dir = Path(args.state_dir).expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    journal_path = state_dir / "journal.json"
    opener = _build_opener(args.ca_file, args.trust_leaf)

    id_map: dict[str, Any] = {}
    version_map: dict[str, int] = {}
    completed_actions: list[str] = []
    completed_updates: list[str] = []
    completed_deletes: list[str] = []
    alert_targets: dict[str, Any] = {}
    identity_holder: dict[str, Any] = {"identity": None}
    if journal_path.is_file():
        journal = strict_json(journal_path.read_text(encoding="utf-8"))
        id_map = dict(journal.get("ids") or {})
        version_map = dict(journal.get("versions") or {})
        completed_actions = list(journal.get("actions") or [])
        completed_updates = list(journal.get("updates") or [])
        completed_deletes = list(journal.get("deletes") or [])
        alert_targets = dict(journal.get("alertTargets") or {})
        raw_identity = journal.get("identity")
        if isinstance(raw_identity, dict) and raw_identity.get("deploymentId"):
            identity_holder["identity"] = _normalize_action_identity(raw_identity)
        else:
            identity_holder["identity"] = raw_identity

    used_services: set[str] = set()
    _execute_create_batch(
        pre_creates, routes, opener, plan["runId"], id_map, version_map, completed_actions,
        identity_holder, journal_path, used_services, completed_updates, completed_deletes, alert_targets,
    )

    act_headers = {"Authorization": f"Bearer {action_token}", "Content-Type": "application/json", "Accept": "application/json"}
    actions = list(plan.get("actions") or [])
    norm_scope: dict[str, Any] | None = None
    action_url = ""
    if actions or alert_triage_steps:
        scope = identity_holder["identity"]
        require(isinstance(scope, dict) and bool(scope.get("deploymentId")), "missing execution identity from Gateway create receipt")
        norm_scope = _normalize_action_identity(scope)
        sep = "&" if "?" in args.action_url else "?"
        action_url = f"{args.action_url}{sep}{urlencode({'application': 'vendor-managed-inventory', 'deploymentId': norm_scope['deploymentId']})}"

    for idx, act in enumerate(actions):
        assert norm_scope is not None
        sig = f"{idx}:{act['targetKey']}:{act['action']}"
        _execute_action_step(
            sig=sig,
            entity=act["entity"],
            action=act["action"],
            target_key=act["targetKey"],
            payload=dict(act.get("payload") or {}),
            opener=opener,
            action_url=action_url,
            act_headers=act_headers,
            norm_scope=norm_scope,
            plan_run_id=plan["runId"],
            id_map=id_map,
            version_map=version_map,
            completed_actions=completed_actions,
            identity_holder=identity_holder,
            journal_path=journal_path,
            completed_updates=completed_updates,
            completed_deletes=completed_deletes,
            alert_targets=alert_targets,
        )

    _execute_update_batch(
        update_steps, routes, opener, plan["runId"], id_map, version_map, completed_actions,
        completed_updates, completed_deletes, alert_targets, identity_holder, journal_path, used_services,
    )

    _execute_create_batch(
        post_creates, routes, opener, plan["runId"], id_map, version_map, completed_actions,
        identity_holder, journal_path, used_services, completed_updates, completed_deletes, alert_targets,
    )

    if alert_triage_steps:
        assert norm_scope is not None
        slots_needed = sorted({int(step["slot"]) for step in alert_triage_steps})
        missing_slots = [s for s in slots_needed if f"inventoryAlert:slot{s}" not in id_map]
        if missing_slots:
            open_alerts = _poll_open_derived_alerts(
                routes, opener, id_map, min_count=max(slots_needed) + 1, wait_seconds=getattr(args, "alert_wait_seconds", 15),
            )
            for slot_idx in slots_needed:
                akey = f"inventoryAlert:slot{slot_idx}"
                if akey not in id_map:
                    row = open_alerts[slot_idx]
                    id_map[akey] = row["id"]
                    version_map[akey] = int(row.get("version") or 1)
                    alert_targets[akey] = {"id": row["id"], "alertCode": row.get("alertCode", ""), "severity": row.get("severity", "")}
            _save_state_snapshot(
                journal_path, plan["runId"], identity_holder, id_map, version_map,
                completed_actions, completed_updates, completed_deletes, alert_targets,
            )

        for idx, tstep in enumerate(alert_triage_steps):
            akey = f"inventoryAlert:slot{int(tstep['slot'])}"
            sig = f"triage:{idx}:{akey}:{tstep['action']}"
            _execute_action_step(
                sig=sig,
                entity="inventoryAlert",
                action=tstep["action"],
                target_key=akey,
                payload=dict(tstep.get("payload") or {}),
                opener=opener,
                action_url=action_url,
                act_headers=act_headers,
                norm_scope=norm_scope,
                plan_run_id=plan["runId"],
                id_map=id_map,
                version_map=version_map,
                completed_actions=completed_actions,
                identity_holder=identity_holder,
                journal_path=journal_path,
                completed_updates=completed_updates,
                completed_deletes=completed_deletes,
                alert_targets=alert_targets,
            )

    _execute_delete_batch(
        delete_steps, routes, opener, plan["runId"], id_map, version_map, completed_actions,
        completed_updates, completed_deletes, alert_targets, identity_holder, journal_path, used_services,
    )

    return {
        "created": len([k for k in id_map if not k.startswith("inventoryAlert:slot")]),
        "actions": len(completed_actions),
        "updates": len(completed_updates),
        "deletes": len(completed_deletes),
        "alertTriaged": len(alert_targets),
        "runId": plan["runId"],
        "servicesUsed": sorted(used_services),
    }


def _check_domain_isolation(routes: dict[str, dict[str, str]], opener) -> dict[str, Any]:
    if "inventory_warehouse_service" in routes and "replenishment_order_service" in routes:
        probe_svc, foreign_svc = "inventory_warehouse_service", "replenishment_order_service"
    else:
        ordered = [svc["key"] for svc in DOMAIN_SERVICES if svc["key"] in routes]
        probe_svc, foreign_svc = ordered[0], ordered[1]
    foreign_entity = SERVICE_BY_KEY[foreign_svc]["entities"][0]
    probe_route = routes[probe_svc]
    probe_url = f"{probe_route['serviceUrl']}/{foreign_entity}_query?_pageNum=1&_pageSize=1"
    status_code, _ = _http_status(
        opener,
        "GET",
        probe_url,
        _gateway_headers(probe_route["apiKey"]),
    )
    require(
        status_code in (400, 403, 404),
        f"domain isolation failed: service {probe_svc!r} returned HTTP {status_code} for foreign entity {foreign_entity!r}",
    )
    return {
        "probedService": probe_svc,
        "foreignEntity": foreign_entity,
        "status": status_code,
        "blocked": True,
    }


def _gateway_get_record(route: dict[str, str], opener, entity: str, record_id: Any) -> dict[str, Any]:
    headers = _gateway_headers(route["apiKey"])
    _, doc = _http_json(opener, "GET", f"{route['serviceUrl']}/{entity}_get/{int(record_id)}", headers)
    val = doc.get("value") if isinstance(doc, dict) else None
    require(isinstance(val, dict) and str(val.get("id") or "") == str(record_id), f"invalid {entity}_get/{record_id} response: {doc}")
    return val


def _verify_journal_readback(
    *,
    plan: dict[str, Any],
    journal: dict[str, Any],
    routes: dict[str, dict[str, str]],
    selected: tuple[str, ...],
    opener,
) -> dict[str, Any]:
    id_map: dict[str, Any] = dict(journal.get("ids") or {})
    version_map: dict[str, int] = dict(journal.get("versions") or {})
    deleted_targets = {
        step["targetKey"]
        for step in (plan.get("deleteSteps") or [])
        if step["key"] in set(journal.get("deletes") or [])
    }

    entity_by_key: dict[str, str] = {step["key"]: step["entity"] for step in (plan.get("creates") or [])}
    for step in (plan.get("postActionCreates") or []):
        entity_by_key[step["key"]] = step["entity"]
    for akey in (journal.get("alertTargets") or {}):
        entity_by_key[akey] = "inventoryAlert"

    records_by_key: dict[str, dict[str, Any]] = {}
    consignment_codes: dict[str, str] = {}
    for key, rec_id in id_map.items():
        if key in deleted_targets:
            continue
        ent = entity_by_key.get(key)
        if not ent:
            continue
        svc_key = service_key_for_entity(ent)
        if svc_key not in selected:
            continue
        rec = _gateway_get_record(routes[svc_key], opener, ent, rec_id)
        records_by_key[key] = rec
        expected_min_ver = int(version_map.get(key) or 1)
        require(int(rec.get("version") or 0) >= expected_min_ver, f"version mismatch on {key}: expected>={expected_min_ver}, got {rec}")
        require(bool(str(rec.get("createdAt") or "").strip()), f"missing P-03 audit createdAt on {key}: {rec}")
        require(bool(str(rec.get("createdBy") or "").strip()), f"missing P-03 audit createdBy on {key}: {rec}")
        if ent not in ("stockMovement", "replenishmentLine"):
            require(bool(str(rec.get("updatedAt") or "").strip()), f"missing P-03 audit updatedAt on {key}: {rec}")
            require(bool(str(rec.get("updatedBy") or "").strip()), f"missing P-03 audit updatedBy on {key}: {rec}")
        if ent == "consignmentNote":
            note_no = str(rec.get("noteNo") or "")
            require(note_no.startswith("CN-"), f"consignmentNote {key} missing codeGenerator CN- noteNo: {rec}")
            consignment_codes[key] = note_no
        if ent == "replenishmentOrder":
            order_no = str(rec.get("orderNo") or "")
            require(order_no.startswith("RO-"), f"replenishmentOrder {key} missing codeGenerator RO- orderNo: {rec}")
        if ent == "replenishmentLine":
            exp_sub = round(float(rec.get("quantity") or 0) * float(rec.get("unitPrice") or 0.0), 2)
            got_sub = float(rec.get("subtotal") or 0.0)
            require(abs(got_sub - exp_sub) < 1e-6, f"P-13 computed subtotal mismatch on {key}: got {got_sub}, expected {exp_sub}")

    has_o1_complete = any(a["targetKey"] == "replenishmentOrder:o1" and a["action"] == "complete" for a in (plan.get("actions") or []))
    if "storeInventory:inv1" in records_by_key and has_o1_complete:
        inv1_stock = int(records_by_key["storeInventory:inv1"].get("stockCount") or 0)
        require(inv1_stock == 28, f"P-01 replenishmentOrder.complete failed to adjust storeInventory:inv1.stockCount to 28, got {inv1_stock}")
    if "shelf:a1" in records_by_key and has_o1_complete:
        a1_used = int(records_by_key["shelf:a1"].get("usedCapacity") or 0)
        require(a1_used == 340, f"replenishmentOrder.complete failed to adjust shelf:a1.usedCapacity to 340, got {a1_used}")

    # Verify multi-reference shelfIds integrity on created stores/inventories when present
    if "store:s1" in records_by_key and "shelf:a1" in id_map and "shelf:a2" in id_map:
        s1_shelves = {_extract_id(item) for item in (records_by_key["store:s1"].get("shelfIds") or [])}
        require({int(id_map["shelf:a1"]), int(id_map["shelf:a2"])}.issubset(s1_shelves), f"store:s1 shelfIds mismatch: {records_by_key['store:s1']}")
    if "storeInventory:inv1" in records_by_key and "shelf:a1" in id_map:
        inv1_shelves = {_extract_id(item) for item in (records_by_key["storeInventory:inv1"].get("shelfIds") or [])}
        require(int(id_map["shelf:a1"]) in inv1_shelves, f"storeInventory:inv1 shelfIds mismatch: {records_by_key['storeInventory:inv1']}")

    # Aggregate final expected state/field after ordered updates & actions
    expected_final_fields: dict[str, dict[str, Any]] = {}
    expected_audit: dict[str, list[tuple[str, str]]] = {}
    for act in (plan.get("actions") or []):
        tkey = act["targetKey"]
        expected_final_fields.setdefault(tkey, {})["status"] = act["expectedStatus"]
        for in_name, in_val in (act.get("payload") or {}).items():
            if isinstance(in_val, str) and in_val.strip():
                expected_final_fields[tkey][in_name] = in_val
        expected_audit.setdefault(tkey, []).append((act["timeField"], act["subjectField"]))
    for ustep in (plan.get("updateSteps") or []):
        if ustep["key"] in set(journal.get("updates") or []):
            tkey = ustep["targetKey"]
            for fname, fval in ustep["fields"].items():
                expected_final_fields.setdefault(tkey, {})[fname] = fval
    for tstep in (plan.get("alertTriageSteps") or []):
        akey = f"inventoryAlert:slot{int(tstep['slot'])}"
        if akey in id_map:
            expected_final_fields.setdefault(akey, {})["status"] = tstep["expectedStatus"]
            for in_name, in_val in (tstep.get("payload") or {}).items():
                if isinstance(in_val, str) and in_val.strip():
                    expected_final_fields[akey][in_name] = in_val
            expected_audit.setdefault(akey, []).append((tstep["timeField"], tstep["subjectField"]))

    if has_o1_complete and "storeInventory:inv1" in records_by_key:
        expected_final_fields.setdefault("storeInventory:inv1", {})["status"] = "on_shelf"
        expected_audit.setdefault("storeInventory:inv1", []).append(("restockedAt", "restockedBy"))

    for tkey, expected_map in expected_final_fields.items():
        if tkey not in records_by_key:
            continue
        rec = records_by_key[tkey]
        for fname, fval in expected_map.items():
            require(rec.get(fname) == fval, f"readback {tkey}.{fname} expected {fval!r}, got {rec.get(fname)!r}")

    for tkey, audit_items in expected_audit.items():
        if tkey not in records_by_key:
            continue
        rec = records_by_key[tkey]
        for time_field, subject_field in audit_items:
            require(bool(str(rec.get(time_field) or "").strip()), f"missing action timeField {tkey}.{time_field}: {rec}")
            require(bool(str(rec.get(subject_field) or "").strip()), f"missing action subjectField {tkey}.{subject_field}: {rec}")

    return {
        "recordsChecked": len(records_by_key),
        "consignmentNoteNos": consignment_codes,
        "updatesVerified": len(journal.get("updates") or []),
        "actionsVerified": len(journal.get("actions") or []),
    }


def _run_negative_probes(
    *,
    routes: dict[str, dict[str, str]],
    selected: tuple[str, ...],
    opener,
    journal: dict[str, Any] | None,
    action_url: str = "",
    action_token: str | None = None,
) -> dict[str, Any]:
    probes: dict[str, Any] = {}
    id_map = dict((journal or {}).get("ids") or {})

    if "store_inventory_service" in selected:
        inv_route = routes["store_inventory_service"]
        sc_alert, _ = _http_status(
            opener,
            "POST",
            f"{inv_route['serviceUrl']}/inventoryAlert_create",
            _gateway_headers(inv_route["apiKey"], with_body=True),
            {"alertCode": f"VMI-NEG-{secrets.token_hex(4)}", "severity": "warning", "status": "open", "message": "should fail"},
        )
        require(sc_alert in (400, 403, 404), f"derived readonly inventoryAlert_create was not rejected: HTTP {sc_alert}")
        probes["derivedReadonlyAlertCreate"] = {"status": sc_alert, "blocked": True}

        if "warehouse:main" in id_map and "shelf:b1" in id_map:
            sc_xshelf, _ = _http_status(
                opener,
                "POST",
                f"{inv_route['serviceUrl']}/store_create",
                _gateway_headers(inv_route["apiKey"], with_body=True),
                {
                    "code": f"VMI-NEG-ST-{secrets.token_hex(4)}",
                    "name": "跨仓货架非法门店",
                    "city": "上海",
                    "warehouseId": {"id": int(id_map["warehouse:main"])},
                    "shelfIds": [{"id": int(id_map["shelf:b1"])}],
                },
            )
            require(sc_xshelf in (400, 409, 422), f"cross-warehouse store.shelfIds assertion did not reject: HTTP {sc_xshelf}")
            probes["crossWarehouseShelfAssertion"] = {"status": sc_xshelf, "blocked": True}

    if "inventory_warehouse_service" in selected and "warehouse:main" in id_map:
        wh_route = routes["inventory_warehouse_service"]
        sc_cap, _ = _http_status(
            opener,
            "POST",
            f"{wh_route['serviceUrl']}/shelf_create",
            _gateway_headers(wh_route["apiKey"], with_body=True),
            {
                "code": f"VMI-NEG-SH-{secrets.token_hex(4)}",
                "name": "超库容非法货架",
                "warehouseId": {"id": int(id_map["warehouse:main"])},
                "zoneType": "ambient",
                "capacity": 100,
                "usedCapacity": 200,
            },
        )
        require(sc_cap in (400, 422), f"shelf usedCapacity > capacity check did not reject: HTTP {sc_cap}")
        probes["shelfCapacityCheck"] = {"status": sc_cap, "blocked": True}

        sc_aud, _ = _http_status(
            opener,
            "POST",
            f"{wh_route['serviceUrl']}/warehouse_create",
            _gateway_headers(wh_route["apiKey"], with_body=True),
            {
                "code": f"VMI-NEG-AUD-{secrets.token_hex(4)}",
                "name": "Audit Forgery Probe",
                "region": "华东",
                "address": "上海市浦东新区探针路1号",
                "createdAt": "2020-01-01T00:00:00Z",
            },
        )
        require(sc_aud in (400, 422), f"forged audit warehouse.createdAt was not rejected: HTTP {sc_aud}")
        probes["forgedAuditCreatedAt"] = {"status": sc_aud, "blocked": True}

    if "replenishment_order_service" in selected:
        rep_route = routes["replenishment_order_service"]
        if "replenishmentOrder:o1" in id_map and "store:s1" in id_map and "storeInventory:inv1" in id_map:
            sc_sub, _ = _http_status(
                opener,
                "POST",
                f"{rep_route['serviceUrl']}/replenishmentLine_create",
                _gateway_headers(rep_route["apiKey"], with_body=True),
                {
                    "itemCode": f"VMI-NEG-SUB-{secrets.token_hex(4)}",
                    "orderId": {"id": int(id_map["replenishmentOrder:o1"])},
                    "storeId": {"id": int(id_map["store:s1"])},
                    "inventoryId": {"id": int(id_map["storeInventory:inv1"])},
                    "quantity": 10,
                    "unitPrice": 50.0,
                    "subtotal": 999.0,
                    "occurredAt": "2026-11-01T00:15:00Z",
                },
            )
            require(sc_sub in (400, 422), f"forged computed replenishmentLine.subtotal was not rejected: HTTP {sc_sub}")
            probes["forgedComputedSubtotal"] = {"status": sc_sub, "blocked": True}

        if "supplier:branch" in id_map and "warehouse:main" in id_map and "store:s1" in id_map:
            sc_cn, _ = _http_status(
                opener,
                "POST",
                f"{rep_route['serviceUrl']}/consignmentNote_create",
                _gateway_headers(rep_route["apiKey"], with_body=True),
                {
                    "noteNo": "CN-FORGED-9999",
                    "direction": "in",
                    "supplierId": {"id": int(id_map["supplier:branch"])},
                    "warehouseId": {"id": int(id_map["warehouse:main"])},
                    "storeId": {"id": int(id_map["store:s1"])},
                    "plannedQuantity": 10,
                    "status": "draft",
                },
            )
            require(sc_cn in (400, 422), f"forged codeGenerator noteNo create was not rejected: HTTP {sc_cn}")
            probes["forgedCodeGeneratorNoteNo"] = {"status": sc_cn, "blocked": True}

    if action_token and action_url and journal and isinstance(journal.get("identity"), dict) and journal["identity"].get("deploymentId"):
        norm_scope = _normalize_action_identity(journal["identity"])
        sep = "&" if "?" in action_url else "?"
        full_act_url = f"{action_url}{sep}{urlencode({'application': 'vendor-managed-inventory', 'deploymentId': norm_scope['deploymentId']})}"
        act_headers = {"Authorization": f"Bearer {action_token}", "Content-Type": "application/json", "Accept": "application/json"}

        if "storeInventory:inv2" in id_map:
            stale_status, stale_body = _http_status(
                opener,
                "POST",
                full_act_url,
                act_headers,
                {
                    "apiVersion": "magic.entity-action/v1",
                    "operationId": secrets.token_hex(16),
                    "identity": norm_scope,
                    "entity": f"/{PKG_PREFIX}/storeInventory",
                    "action": "mark-low-stock",
                    "id": str(id_map["storeInventory:inv2"]),
                    "expectedVersion": "0",
                    "fields": [],
                },
            )
            stale_blocked = stale_status in (400, 409) or (stale_status == 200 and isinstance(stale_body, dict) and stale_body.get("error") is not None)
            require(stale_blocked, f"stale version action was not rejected: status={stale_status}, body={stale_body}")
            probes["staleVersionAction"] = {"status": stale_status, "blocked": True}

        if "replenishment_order_service" in selected and "replenishmentOrder:o3" in id_map:
            term_status, term_body = _http_status(
                opener,
                "POST",
                full_act_url,
                act_headers,
                {
                    "apiVersion": "magic.entity-action/v1",
                    "operationId": secrets.token_hex(16),
                    "identity": norm_scope,
                    "entity": f"/{PKG_PREFIX}/replenishmentOrder",
                    "action": "approve",
                    "id": str(id_map["replenishmentOrder:o3"]),
                    "expectedVersion": str((journal.get("versions") or {}).get("replenishmentOrder:o3", 2)),
                    "fields": [],
                },
            )
            term_blocked = term_status in (400, 409) or (term_status == 200 and isinstance(term_body, dict) and term_body.get("error") is not None)
            require(term_blocked, f"terminal state replenishmentOrder.approve was not rejected: status={term_status}, body={term_body}")
            probes["terminalStateAction"] = {"status": term_status, "blocked": True}

    return probes


def verify_plan(args: argparse.Namespace) -> dict[str, Any]:
    routes = load_service_routes(args)
    selected = resolve_domain_filter(args.domains)
    for svc_key in selected:
        require(svc_key in routes, f"missing service route for selected domain service {svc_key!r}")

    opener = _build_opener(args.ca_file, args.trust_leaf)
    check_alerts = "store_inventory_service" in selected
    expected_alerts = 0
    plan: dict[str, Any] | None = None
    if args.plan is not None:
        plan = strict_json(Path(args.plan).read_text(encoding="utf-8"))
        expected_alerts = int(plan["expectedAlertCount"])
    elif check_alerts:
        raise Failure("--plan is required when verifying store_inventory_service")

    deadline = time.monotonic() + max(1, int(args.wait_seconds))
    inspected: dict[str, Any] = {}
    while True:
        inspected = inspect_remote(routes, opener, selected_services=selected)
        if not check_alerts:
            break
        alerts = inspected["counts"].get("inventoryAlert", 0)
        if alerts >= expected_alerts or time.monotonic() >= deadline:
            require(
                alerts >= expected_alerts,
                f"expected at least {expected_alerts} derived inventoryAlert records, got {inspected}",
            )
            break
        time.sleep(2)

    if check_alerts and expected_alerts >= 2:
        inv_route = routes["store_inventory_service"]
        query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_viewType": "detail"})
        _, alert_doc = _http_json(opener, "GET", f"{inv_route['serviceUrl']}/inventoryAlert_query?{query_qs}", _gateway_headers(inv_route["apiKey"]))
        alert_rows = alert_doc.get("values") or []
        codes = [str(row.get("alertCode") or "") for row in alert_rows if row.get("alertCode")]
        if codes:
            require(any(c.startswith("VMI-MV-") for c in codes), f"missing movement VMI-MV- derived alert in {codes}")
            require(any(c.startswith("VMI-RL-") for c in codes), f"missing replenishmentLine VMI-RL- derived alert in {codes}")

    state_dir = Path(args.state_dir).expanduser().resolve()
    journal_path = state_dir / "journal.json"
    journal: dict[str, Any] | None = None
    if journal_path.is_file():
        loaded_journal = strict_json(journal_path.read_text(encoding="utf-8"))
        if plan is None or loaded_journal.get("planRunId") == plan.get("runId"):
            journal = loaded_journal

    if plan is not None and journal is not None:
        inspected["readback"] = _verify_journal_readback(
            plan=plan,
            journal=journal,
            routes=routes,
            selected=selected,
            opener=opener,
        )

    action_token: str | None = None
    if getattr(args, "action_token_file", None):
        action_token = _read_secret(args.action_token_file, "INVENTORY_SIM_ACTION_TOKEN", "ActionToken")

    negative_probes = _run_negative_probes(
        routes=routes,
        selected=selected,
        opener=opener,
        journal=journal,
        action_url=str(getattr(args, "action_url", "") or "").strip(),
        action_token=action_token,
    )
    if args.service_map and not args.skip_isolation_check and len(routes) >= 2:
        iso = _check_domain_isolation(routes, opener)
        inspected["isolationCheck"] = iso
        negative_probes["crossDomainIsolation"] = iso
    inspected["negativeProbes"] = negative_probes
    return inspected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", default="seed", choices=["seed", "replay", "live-stream"])
    parser.add_argument("--anchor-utc", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--plan", type=Path, default=None)
    parser.add_argument("--service-url", default="")
    parser.add_argument("--service-map", type=Path, default=None, help="JSON mapping domain service keys to serviceUrl and apiKeyFile")
    parser.add_argument("--domains", default=None, help="Optional comma-separated domain names or service keys for on-demand inspect/verify")
    parser.add_argument("--skip-isolation-check", action="store_true", help="Skip cross-domain Gateway isolation negative check during verify")
    parser.add_argument("--action-url", default="")
    parser.add_argument("--state-dir", type=Path, default=Path("."))
    parser.add_argument("--api-key-file", default=None)
    parser.add_argument("--action-token-file", default=None)
    parser.add_argument("--ca-file", default=None)
    parser.add_argument("--trust-leaf", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=60)
    parser.add_argument("--alert-wait-seconds", type=int, default=15)
    parser.add_argument("command", choices=["plan", "inspect", "run", "verify"])
    args = parser.parse_args(argv)

    if args.command == "plan":
        doc = simulation_plan(args.anchor_utc, args.run_id, mode=args.mode)
        out = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(out, encoding="utf-8")
        print(out)
        return 0
    if args.command == "inspect":
        routes = load_service_routes(args)
        selected = resolve_domain_filter(args.domains)
        doc = inspect_remote(routes, _build_opener(args.ca_file, args.trust_leaf), selected_services=selected)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0
    if args.command == "run":
        doc = run_plan(args)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0
    doc = verify_plan(args)
    print(json.dumps(doc, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
