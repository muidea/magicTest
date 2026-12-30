#!/usr/bin/env python3
"""Deterministic member-loyalty 7-entity Gateway + Bearer Apps-Action simulator: plan/inspect/run/verify."""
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
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import resolve_app_model_root

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root("member-loyalty")
PKG_PREFIX = "memberLoyalty"
SERVICE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
MASKED_PHONE_LITERAL = "***已脱敏***"

LOYALTY_SERVICE_DEF: dict[str, Any] = {
    "key": "member_loyalty_service",
    "domain": "loyalty",
    "showName": "渠道会员与积分服务",
    "description": "统一暴露渠道合作商、脱敏会员、激励策略、外部消费回传、订单奖励、积分台账及月结单",
    "entities": (
        "partner",
        "member",
        "rewardPolicy",
        "loyaltyOrderSync",
        "creditReward",
        "creditLedger",
        "creditReport",
    ),
}


class Failure(ValueError):
    pass


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Failure(message)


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


def validate_service_entities(model_root: Path = MODEL_ROOT) -> None:
    entities_dir = model_root / "definition/application/entities"
    model_entities = {p.stem for p in entities_dir.glob("*.json")}
    declared = set(LOYALTY_SERVICE_DEF["entities"])
    require(bool(model_entities) and model_entities == declared, f"entity mismatch: {model_entities ^ declared}")
    require(bool(SERVICE_KEY_RE.fullmatch(LOYALTY_SERVICE_DEF["key"])), "invalid service key")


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


def simulation_plan(
    anchor_utc: str | None = None,
    run_id: str | None = None,
    mode: str = "seed",
    vmi_store_codes: str | None = None,
) -> dict[str, Any]:
    require(mode in ("seed", "replay", "live-stream"), f"unsupported mode: {mode}")
    anchor = parse_utc(anchor_utc)
    if mode == "live-stream":
        rid = (run_id or secrets.token_hex(4)).upper()
    else:
        rid = (run_id or hashlib.sha256(f"{mode}:{iso_utc(anchor)}".encode()).hexdigest()[:12]).upper()
    t0 = iso_utc(anchor)
    t1 = iso_utc(anchor + timedelta(minutes=15))

    stores = [s.strip() for s in (vmi_store_codes or "").split(",") if s.strip()]
    store_code_1 = stores[0] if len(stores) >= 1 else f"VMI-ST-{rid}-01"
    store_code_2 = stores[1] if len(stores) >= 2 else store_code_1

    creates = [
        {"key": "partner:root", "entity": "partner", "values": {"code": f"ML-P-{rid}-HQ", "name": "华东区域总代理", "level": "headquarters", "contact": "021-80001001"}},
        {"key": "partner:sub", "entity": "partner", "values": {"code": f"ML-P-{rid}-BR", "name": "浦东核心门店渠道商", "level": "branch", "refererId": {"$ref": "partner:root"}, "contact": "021-80002002"}},
        # memberNo omitted on create so builtin codeGenerator generates ML-...
        {"key": "member:m1", "entity": "member", "values": {"name": "张明", "partnerId": {"$ref": "partner:sub"}, "phone": "13800001001", "tier": "gold", "pointsBalance": 120.0}},
        {"key": "member:m2", "entity": "member", "values": {"name": "李雪", "partnerId": {"$ref": "partner:sub"}, "phone": "13900002002", "tier": "silver", "pointsBalance": 60.0}},
        {"key": "rewardPolicy:rp1", "entity": "rewardPolicy", "values": {"policyCode": f"ML-RP-{rid}-01", "name": "大额消费阶梯积分奖励", "rate": 10.0, "minOrderAmount": 100.0, "bonusThreshold": 1000.0}},
        # Below-threshold (<100) orderSync -> 0 rewards; high-value (>=100) orderSync -> 1 bonus creditReward
        {"key": "loyaltyOrderSync:low", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-01", "externalStoreCode": store_code_2, "externalOrderNo": f"VMI-RO-{rid}-02", "memberId": {"$ref": "member:m2"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 85.0, "occurredAt": t0}},
        {"key": "loyaltyOrderSync:high", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-02", "externalStoreCode": store_code_1, "externalOrderNo": f"VMI-RO-{rid}-01", "memberId": {"$ref": "member:m1"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 1580.0, "occurredAt": t1}},
        # entryNo & reportCode omitted on create so builtin codeGenerator issues CL-... / CR-...
        {"key": "creditLedger:cr1", "entity": "creditLedger", "values": {"memberId": {"$ref": "member:m1"}, "externalOrderNo": f"VMI-RO-{rid}-01", "deltaPoints": 158.0, "balanceAfter": 278.0, "reason": "VMI 门店消费回传积分入账", "occurredAt": t1}},
        {"key": "creditReport:rep1", "entity": "creditReport", "values": {"memberId": {"$ref": "member:m1"}, "periodKey": anchor.strftime("%Y-%m"), "totalEarned": 298.0, "totalSpent": 20.0}},
    ]

    actions = [
        _action_step("partner:sub", "partner", "suspend", {"actionReason": "季度渠道资质例行复核"}, expected_status="suspended", time_field="suspendedAt", subject_field="suspendedBy"),
        _action_step("partner:sub", "partner", "resume", {"actionReason": "复核通过恢复渠道授权"}, expected_status="active", time_field="resumedAt", subject_field="resumedBy"),
        _action_step("rewardPolicy:rp1", "rewardPolicy", "deactivate", {"actionReason": "切换月度新档期"}, expected_status="inactive", time_field="deactivatedAt", subject_field="deactivatedBy"),
        _action_step("rewardPolicy:rp1", "rewardPolicy", "activate", {"actionReason": "重新启用核心渠道策略"}, expected_status="active", time_field="activatedAt", subject_field="activatedBy"),
        _action_step("creditReport:rep1", "creditReport", "settle", {}, expected_status="settled", time_field="settledAt", subject_field="settledBy"),
    ]
    update_steps: list[dict[str, Any]] = []
    reward_triage_steps: list[dict[str, Any]] = []
    expected_rewards = 1

    if mode in ("replay", "live-stream"):
        creates.extend([
            {"key": "partner:lifecycle", "entity": "partner", "values": {"code": f"ML-P-{rid}-LC", "name": "华南区域试用渠道", "level": "regional", "refererId": {"$ref": "partner:root"}, "contact": "0755-81002003"}},
            {"key": "member:m3", "entity": "member", "values": {"name": "王宁", "partnerId": {"$ref": "partner:sub"}, "phone": "13700003003", "tier": "standard", "pointsBalance": 25.0}},
            # Standard tier (100 <= amount < 1000 -> standard 5%) and second bonus (>= 1000 -> bonus 10%)
            {"key": "loyaltyOrderSync:standard", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-03", "externalStoreCode": store_code_2, "externalOrderNo": f"VMI-RO-{rid}-03", "memberId": {"$ref": "member:m2"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 420.0, "occurredAt": t1}},
            {"key": "loyaltyOrderSync:bonus2", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-04", "externalStoreCode": store_code_1, "externalOrderNo": f"VMI-RO-{rid}-04", "memberId": {"$ref": "member:m1"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 1200.0, "occurredAt": t1}},
            {"key": "creditLedger:cr2", "entity": "creditLedger", "values": {"memberId": {"$ref": "member:m2"}, "externalOrderNo": f"VMI-RO-{rid}-03", "deltaPoints": 21.0, "balanceAfter": 81.0, "reason": "标准消费奖励积分记账", "occurredAt": t1}},
            {"key": "creditReport:rep2", "entity": "creditReport", "values": {"memberId": {"$ref": "member:m2"}, "periodKey": anchor.strftime("%Y-%m"), "totalEarned": 81.0, "totalSpent": 0.0}},
        ])
        actions.extend([
            _action_step("partner:lifecycle", "partner", "suspend", {"actionReason": "区域代理年度协议复审暂停"}, expected_status="suspended", time_field="suspendedAt", subject_field="suspendedBy"),
            _action_step("partner:lifecycle", "partner", "resume", {"actionReason": "补交资质恢复试用资格"}, expected_status="active", time_field="resumedAt", subject_field="resumedBy"),
            _action_step("partner:lifecycle", "partner", "archive", {"actionReason": "渠道整合完成正式归档"}, expected_status="archived", time_field="archivedAt", subject_field="archivedBy"),
            _action_step("creditReport:rep1", "creditReport", "reopen", {}, expected_status="open", time_field="reopenedAt", subject_field="reopenedBy"),
            _action_step("creditReport:rep1", "creditReport", "settle", {}, expected_status="settled", time_field="settledAt", subject_field="settledBy"),
            _action_step("member:m3", "member", "freeze", {"actionReason": "异常下单风险核查暂冻"}, expected_status="frozen", time_field="frozenAt", subject_field="frozenBy"),
            _action_step("member:m3", "member", "unfreeze", {"actionReason": "核查无误解除冻结"}, expected_status="active", time_field="unfrozenAt", subject_field="unfrozenBy"),
            _action_step("member:m3", "member", "close", {"actionReason": "会员申请注销账户"}, expected_status="closed", time_field="closedAt", subject_field="closedBy"),
        ])
        update_steps.extend([
            _update_step("upd:member:m2:1", "member:m2", "member", {"tier": "vip", "pointsBalance": 160.0}),
            _update_step("upd:rewardPolicy:rp1:1", "rewardPolicy:rp1", "rewardPolicy", {"name": "大额消费阶梯积分奖励（升级版）"}),
            _update_step("upd:creditReport:rep2:1", "creditReport:rep2", "creditReport", {"totalEarned": 120.0}),
        ])
        reward_triage_steps.extend([
            {
                "key": "triage:reward1:issue",
                "slot": 0,
                "entity": "creditReward",
                "action": "issue",
                "payload": {"actionReason": "核对外部订单签收无误并兑现积分"},
                "expectedStatus": "issued",
                "timeField": "issuedAt",
                "subjectField": "issuedBy",
            },
            {
                "key": "triage:reward2:issue",
                "slot": 1,
                "entity": "creditReward",
                "action": "issue",
                "payload": {"actionReason": "先行入账后等待订单复核"},
                "expectedStatus": "issued",
                "timeField": "issuedAt",
                "subjectField": "issuedBy",
            },
            {
                "key": "triage:reward2:void",
                "slot": 1,
                "entity": "creditReward",
                "action": "void",
                "payload": {"actionReason": "关联外部订单退货冲正作废"},
                "expectedStatus": "voided",
                "timeField": "voidedAt",
                "subjectField": "voidedBy",
            },
        ])
        expected_rewards = 3

    for step in creates:
        step["serviceKey"] = LOYALTY_SERVICE_DEF["key"]

    return {
        "schemaVersion": "member-loyalty.simulation-plan/v1",
        "mode": mode,
        "runId": rid,
        "anchorUtc": iso_utc(anchor),
        "externalStoreCodes": [store_code_1, store_code_2],
        "service": {
            "key": LOYALTY_SERVICE_DEF["key"],
            "domain": LOYALTY_SERVICE_DEF["domain"],
            "showName": LOYALTY_SERVICE_DEF["showName"],
            "description": LOYALTY_SERVICE_DEF["description"],
            "entities": list(LOYALTY_SERVICE_DEF["entities"]),
        },
        "creates": creates,
        "actions": actions,
        "updateSteps": update_steps,
        "rewardTriageSteps": reward_triage_steps,
        "expectedRewardCount": expected_rewards,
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


def load_service_route(args: argparse.Namespace) -> dict[str, str]:
    if args.service_map:
        raw_doc = strict_json(Path(args.service_map).expanduser().read_text(encoding="utf-8"))
        require(isinstance(raw_doc, dict) and isinstance(raw_doc.get("services"), dict), "service-map requires object field 'services'")
        cfg = raw_doc["services"].get(LOYALTY_SERVICE_DEF["key"])
        require(isinstance(cfg, dict), f"service-map missing {LOYALTY_SERVICE_DEF['key']}")
        svc_url = str(cfg.get("serviceUrl") or "").strip().rstrip("/")
        key_file = str(cfg.get("apiKeyFile") or "").strip()
        require(bool(svc_url) and bool(key_file), "invalid service-map entry for member_loyalty_service")
        api_key = _read_secret(key_file, "ML_SIM_API_KEY", "ApiKey (member_loyalty_service)")
        return {"serviceUrl": svc_url, "apiKey": api_key}

    base_svc_url = str(args.service_url or "").strip().rstrip("/")
    require(bool(base_svc_url), "missing --service-url or --service-map")
    api_key = _read_secret(args.api_key_file, "ML_SIM_API_KEY", "ApiKey")
    return {"serviceUrl": base_svc_url, "apiKey": api_key}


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


def _save_journal(
    journal_path: Path,
    run_id: str,
    identity: dict[str, Any] | None,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    *,
    completed_updates: list[str] | None = None,
    reward_targets: dict[str, Any] | None = None,
) -> None:
    journal_path.write_text(
        dumps({
            "planRunId": run_id,
            "identity": identity,
            "ids": id_map,
            "versions": version_map,
            "actions": completed_actions,
            "updates": list(completed_updates or []),
            "rewardTargets": dict(reward_targets or {}),
        }) + "\n",
        encoding="utf-8",
    )


def inspect_remote(route: dict[str, str], opener) -> dict[str, Any]:
    counts: dict[str, int] = {}
    masked_phones: list[str] = []
    query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_needTotal": "true", "_viewType": "detail"})
    headers = _gateway_headers(route["apiKey"])
    for name in LOYALTY_SERVICE_DEF["entities"]:
        _, doc = _http_json(opener, "GET", f"{route['serviceUrl']}/{name}_query?{query_qs}", headers)
        rows = doc.get("values") or []
        pagination = doc.get("pagination") or {}
        counts[name] = int(pagination.get("total") if pagination.get("total") is not None else len(rows))
        if name == "member":
            masked_phones = [str(r.get("phone") or "") for r in rows if r.get("phone")]
    total = sum(counts.values())
    return {"empty": total == 0, "totalRecords": total, "counts": counts, "maskedPhones": masked_phones}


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
    identity: dict[str, Any],
    plan_run_id: str,
    id_map: dict[str, Any],
    version_map: dict[str, int],
    completed_actions: list[str],
    completed_updates: list[str],
    reward_targets: dict[str, Any],
    journal_path: Path,
) -> None:
    if sig in completed_actions:
        return
    target_id = id_map[target_key]
    expected_version = int(version_map[target_key])
    op_id = secrets.token_hex(16)
    body = {
        "apiVersion": "magic.entity-action/v1",
        "operationId": op_id,
        "identity": identity,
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
    _save_journal(
        journal_path, plan_run_id, identity, id_map, version_map, completed_actions,
        completed_updates=completed_updates, reward_targets=reward_targets,
    )


def _poll_pending_derived_rewards(
    route: dict[str, str],
    opener,
    id_map: dict[str, Any],
    min_count: int,
    wait_seconds: int,
) -> list[dict[str, Any]]:
    headers = _gateway_headers(route["apiKey"])
    query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_viewType": "detail"})
    tracked_member_ids = {int(v) for k, v in id_map.items() if k.startswith("member:")}
    deadline = time.monotonic() + max(1, int(wait_seconds))
    matched: list[dict[str, Any]] = []
    while True:
        _, doc = _http_json(opener, "GET", f"{route['serviceUrl']}/creditReward_query?{query_qs}", headers)
        rows = doc.get("values") or []
        candidate_pending: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("status") or "pending") != "pending":
                continue
            mid_val = row.get("memberId")
            mid = int(mid_val["id"]) if isinstance(mid_val, dict) and mid_val.get("id") is not None else None
            if mid is not None and mid not in tracked_member_ids:
                continue
            candidate_pending.append(row)
        candidate_pending.sort(key=lambda r: (str(r.get("rewardCode") or ""), int(r["id"])))
        matched = candidate_pending
        if len(matched) >= min_count or time.monotonic() >= deadline:
            break
        time.sleep(1.5)
    require(len(matched) >= min_count, f"expected at least {min_count} pending derived creditReward rows for triage, got {len(matched)}")
    return matched


def run_plan(args: argparse.Namespace) -> dict[str, Any]:
    require(args.plan is not None, "--plan is required for run")
    require(bool(str(args.action_url or "").strip()), "--action-url is required for run")
    plan = strict_json(Path(args.plan).read_text(encoding="utf-8"))
    route = load_service_route(args)
    action_token = _read_secret(args.action_token_file, "ML_SIM_ACTION_TOKEN", "ActionToken")
    state_dir = Path(args.state_dir).expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    journal_path = state_dir / "journal.json"
    opener = _build_opener(args.ca_file, args.trust_leaf)

    id_map: dict[str, Any] = {}
    version_map: dict[str, int] = {}
    completed_actions: list[str] = []
    completed_updates: list[str] = []
    reward_targets: dict[str, Any] = {}
    identity: dict[str, Any] | None = None
    if journal_path.is_file():
        journal = strict_json(journal_path.read_text(encoding="utf-8"))
        id_map = dict(journal.get("ids") or {})
        version_map = dict(journal.get("versions") or {})
        completed_actions = list(journal.get("actions") or [])
        completed_updates = list(journal.get("updates") or [])
        reward_targets = dict(journal.get("rewardTargets") or {})
        raw_identity = journal.get("identity")
        if isinstance(raw_identity, dict) and raw_identity.get("deploymentId"):
            identity = _normalize_action_identity(raw_identity)

    gw_headers = _gateway_headers(route["apiKey"], with_body=True)
    for step in plan.get("creates") or []:
        k = step["key"]
        if k in id_map:
            continue
        payload = {fname: _resolve_value(fval, id_map) for fname, fval in step["values"].items()}
        _, resp = _http_json(opener, "POST", f"{route['serviceUrl']}/{step['entity']}_create", gw_headers, payload)
        val = resp.get("value") or {}
        require("id" in val, f"create {k} missing id: {resp}")
        if step["entity"] == "member":
            require(str(val.get("memberNo") or "").startswith("ML-"), f"member missing codeGenerator ML- memberNo: {val}")
        receipt = resp.get("receipt") or {}
        scope = receipt.get("identity") if isinstance(receipt, dict) else None
        if isinstance(scope, dict) and scope.get("deploymentId"):
            norm_scope = _normalize_action_identity(scope)
            if identity is None:
                identity = norm_scope
            else:
                require(identity == norm_scope, f"execution identity changed on {k}")
        id_map[k] = val["id"]
        version_map[k] = int(val.get("version") or (receipt.get("version") if isinstance(receipt, dict) else None) or 1)
        _save_journal(
            journal_path, plan["runId"], identity, id_map, version_map, completed_actions,
            completed_updates=completed_updates, reward_targets=reward_targets,
        )

    act_headers = {"Authorization": f"Bearer {action_token}", "Content-Type": "application/json", "Accept": "application/json"}
    actions = list(plan.get("actions") or [])
    update_steps = list(plan.get("updateSteps") or [])
    reward_triage_steps = list(plan.get("rewardTriageSteps") or [])
    action_url = ""
    if actions or reward_triage_steps:
        require(isinstance(identity, dict) and bool(identity.get("deploymentId")), "missing execution identity from Gateway create receipt")
        sep = "&" if "?" in args.action_url else "?"
        action_url = f"{args.action_url}{sep}{urlencode({'application': 'member-loyalty', 'deploymentId': identity['deploymentId']})}"

    for idx, act in enumerate(actions):
        assert identity is not None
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
            identity=identity,
            plan_run_id=plan["runId"],
            id_map=id_map,
            version_map=version_map,
            completed_actions=completed_actions,
            completed_updates=completed_updates,
            reward_targets=reward_targets,
            journal_path=journal_path,
        )

    for ustep in update_steps:
        ukey = ustep["key"]
        if ukey in completed_updates:
            continue
        target_key = ustep["targetKey"]
        require(target_key in id_map, f"update {ukey} references missing record {target_key}")
        target_id = int(id_map[target_key])
        expected_version = int(version_map[target_key])
        resolved_fields = {fname: _resolve_value(fval, id_map) for fname, fval in ustep["fields"].items()}
        payload = {"version": expected_version, **resolved_fields}
        _, resp = _http_json(opener, "PUT", f"{route['serviceUrl']}/{ustep['entity']}_update/{target_id}", gw_headers, payload)
        val = resp.get("value") if isinstance(resp, dict) else None
        receipt = resp.get("receipt") if isinstance(resp, dict) else None
        require(isinstance(val, dict) and str(val.get("id") or "") == str(target_id), f"invalid update response on {ukey}: {resp}")
        next_ver = int(val.get("version") or (receipt.get("version") if isinstance(receipt, dict) else None) or (expected_version + 1))
        require(next_ver >= expected_version + 1, f"update version did not advance on {ukey}: {resp}")
        version_map[target_key] = next_ver
        completed_updates.append(ukey)
        _save_journal(
            journal_path, plan["runId"], identity, id_map, version_map, completed_actions,
            completed_updates=completed_updates, reward_targets=reward_targets,
        )

    if reward_triage_steps:
        assert identity is not None
        slots_needed = sorted({int(step["slot"]) for step in reward_triage_steps})
        missing_slots = [s for s in slots_needed if f"creditReward:slot{s}" not in id_map]
        if missing_slots:
            pending_rewards = _poll_pending_derived_rewards(
                route, opener, id_map, min_count=max(slots_needed) + 1, wait_seconds=getattr(args, "reward_wait_seconds", 15),
            )
            for slot_idx in slots_needed:
                rkey = f"creditReward:slot{slot_idx}"
                if rkey not in id_map:
                    row = pending_rewards[slot_idx]
                    id_map[rkey] = row["id"]
                    version_map[rkey] = int(row.get("version") or 1)
                    reward_targets[rkey] = {
                        "id": row["id"],
                        "rewardCode": row.get("rewardCode", ""),
                        "rewardTier": row.get("rewardTier", ""),
                    }
            _save_journal(
                journal_path, plan["runId"], identity, id_map, version_map, completed_actions,
                completed_updates=completed_updates, reward_targets=reward_targets,
            )

        for idx, tstep in enumerate(reward_triage_steps):
            rkey = f"creditReward:slot{int(tstep['slot'])}"
            sig = f"triage:{idx}:{rkey}:{tstep['action']}"
            _execute_action_step(
                sig=sig,
                entity="creditReward",
                action=tstep["action"],
                target_key=rkey,
                payload=dict(tstep.get("payload") or {}),
                opener=opener,
                action_url=action_url,
                act_headers=act_headers,
                identity=identity,
                plan_run_id=plan["runId"],
                id_map=id_map,
                version_map=version_map,
                completed_actions=completed_actions,
                completed_updates=completed_updates,
                reward_targets=reward_targets,
                journal_path=journal_path,
            )

    return {
        "created": len([k for k in id_map if not k.startswith("creditReward:slot")]),
        "actions": len(completed_actions),
        "updates": len(completed_updates),
        "rewardTriaged": len(reward_targets),
        "runId": plan["runId"],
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
    route: dict[str, str],
    opener,
) -> dict[str, Any]:
    id_map: dict[str, Any] = dict(journal.get("ids") or {})
    version_map: dict[str, int] = dict(journal.get("versions") or {})
    entity_by_key: dict[str, str] = {step["key"]: step["entity"] for step in (plan.get("creates") or [])}
    for rkey in (journal.get("rewardTargets") or {}):
        entity_by_key[rkey] = "creditReward"

    records_by_key: dict[str, dict[str, Any]] = {}
    member_nos: dict[str, str] = {}
    for key, rec_id in id_map.items():
        ent = entity_by_key.get(key)
        if not ent:
            continue
        rec = _gateway_get_record(route, opener, ent, rec_id)
        records_by_key[key] = rec
        expected_min_ver = int(version_map.get(key) or 1)
        require(int(rec.get("version") or 0) >= expected_min_ver, f"version mismatch on {key}: expected>={expected_min_ver}, got {rec}")
        require(bool(str(rec.get("createdAt") or "").strip()), f"missing audit createdAt on {key}: {rec}")
        require(bool(str(rec.get("createdBy") or "").strip()), f"missing audit createdBy on {key}: {rec}")
        if ent not in ("loyaltyOrderSync", "creditLedger"):
            require(bool(str(rec.get("updatedAt") or "").strip()), f"missing audit updatedAt on {key}: {rec}")
            require(bool(str(rec.get("updatedBy") or "").strip()), f"missing audit updatedBy on {key}: {rec}")
        if ent == "member":
            mno = str(rec.get("memberNo") or "")
            require(mno.startswith("ML-"), f"member {key} missing codeGenerator ML- memberNo: {rec}")
            member_nos[key] = mno
        if ent == "creditLedger":
            eno = str(rec.get("entryNo") or "")
            require(eno.startswith("CL-"), f"creditLedger {key} missing codeGenerator CL- entryNo: {rec}")
        if ent == "creditReport":
            rc = str(rec.get("reportCode") or "")
            require(rc.startswith("CR-"), f"creditReport {key} missing codeGenerator CR- reportCode: {rec}")

    if "creditReport:rep1" in records_by_key:
        cb1 = float(records_by_key["creditReport:rep1"].get("currentBalance") or 0.0)
        require(abs(cb1 - 278.0) < 1e-6, f"computed creditReport:rep1.currentBalance expected 278.0, got {cb1!r}")
    if "creditReport:rep2" in records_by_key:
        cb2 = float(records_by_key["creditReport:rep2"].get("currentBalance") or 0.0)
        require(abs(cb2 - 120.0) < 1e-6, f"computed creditReport:rep2.currentBalance expected 120.0, got {cb2!r}")

    if plan.get("rewardTriageSteps") and "member:m1" in records_by_key and "member:m2" in records_by_key:
        expected_bal: dict[int, float] = {
            int(id_map["member:m1"]): 120.0,
            int(id_map["member:m2"]): 160.0,
        }
        for rkey in sorted(id_map):
            if rkey.startswith("creditReward:") and rkey in records_by_key:
                rw = records_by_key[rkey]
                if rw.get("status") == "issued":
                    mid_val = rw.get("memberId")
                    mid = int(mid_val.get("id") if isinstance(mid_val, dict) else (mid_val or 0))
                    if mid in expected_bal:
                        expected_bal[mid] += float(rw.get("rewardPoints") or 0.0)
        for mkey in ("member:m1", "member:m2"):
            got_bal = float(records_by_key[mkey].get("pointsBalance") or 0.0)
            exp_bal = expected_bal[int(id_map[mkey])]
            require(abs(got_bal - exp_bal) < 1e-6, f"ScriptActionEffect {mkey}.pointsBalance expected {exp_bal}, got {got_bal}")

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
    for tstep in (plan.get("rewardTriageSteps") or []):
        rkey = f"creditReward:slot{int(tstep['slot'])}"
        if rkey in id_map:
            expected_final_fields.setdefault(rkey, {})["status"] = tstep["expectedStatus"]
            for in_name, in_val in (tstep.get("payload") or {}).items():
                if isinstance(in_val, str) and in_val.strip():
                    expected_final_fields[rkey][in_name] = in_val
            expected_audit.setdefault(rkey, []).append((tstep["timeField"], tstep["subjectField"]))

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
        "memberNos": member_nos,
        "updatesVerified": len(journal.get("updates") or []),
        "actionsVerified": len(journal.get("actions") or []),
    }


def _run_negative_probes(
    *,
    plan: dict[str, Any],
    route: dict[str, str],
    opener,
    journal: dict[str, Any] | None,
    action_url: str = "",
    action_token: str | None = None,
) -> dict[str, Any]:
    probes: dict[str, Any] = {}
    gw_headers = _gateway_headers(route["apiKey"], with_body=True)
    id_map = dict((journal or {}).get("ids") or {})

    sc_rw, _ = _http_status(
        opener,
        "POST",
        f"{route['serviceUrl']}/creditReward_create",
        gw_headers,
        {
            "rewardCode": f"ML-NEG-{secrets.token_hex(4)}",
            "externalStoreCode": "VMI-ST-NEG",
            "externalOrderNo": "VMI-RO-NEG",
            "rewardTier": "bonus",
            "rewardPoints": 100.0,
            "message": "should fail",
        },
    )
    require(sc_rw in (400, 403, 404), f"derived readonly creditReward_create was not rejected: HTTP {sc_rw}")
    probes["derivedReadonlyRewardCreate"] = {"status": sc_rw, "blocked": True}

    if "member:m1" in id_map:
        period_key = str(next((s["values"]["periodKey"] for s in plan.get("creates", []) if s["key"] == "creditReport:rep1"), "2026-11"))
        sc_dup, _ = _http_status(
            opener,
            "POST",
            f"{route['serviceUrl']}/creditReport_create",
            gw_headers,
            {
                "memberId": {"id": int(id_map["member:m1"])},
                "periodKey": period_key,
                "totalEarned": 10.0,
                "totalSpent": 0.0,
            },
        )
        require(sc_dup in (400, 409, 422), f"duplicate creditReport (memberId, periodKey) was not rejected: HTTP {sc_dup}")
        probes["duplicateReportMemberPeriod"] = {"status": sc_dup, "blocked": True}

        sc_comp, _ = _http_status(
            opener,
            "POST",
            f"{route['serviceUrl']}/creditReport_create",
            gw_headers,
            {
                "memberId": {"id": int(id_map["member:m1"])},
                "periodKey": "2024-11",
                "totalEarned": 100.0,
                "totalSpent": 10.0,
                "currentBalance": 999.0,
            },
        )
        require(sc_comp in (400, 422), f"forged computed creditReport.currentBalance was not rejected: HTTP {sc_comp}")
        probes["forgedComputedCurrentBalance"] = {"status": sc_comp, "blocked": True}

        sc_chk, _ = _http_status(
            opener,
            "POST",
            f"{route['serviceUrl']}/creditReport_create",
            gw_headers,
            {
                "memberId": {"id": int(id_map["member:m1"])},
                "periodKey": "2024-12",
                "totalEarned": 50.0,
                "totalSpent": 100.0,
            },
        )
        require(sc_chk in (400, 422), f"creditReport totalSpent > totalEarned check was not rejected: HTTP {sc_chk}")
        probes["creditReportNegativeBalance"] = {"status": sc_chk, "blocked": True}

    sc_aud, _ = _http_status(
        opener,
        "POST",
        f"{route['serviceUrl']}/partner_create",
        gw_headers,
        {
            "code": f"ML-NEG-AUD-{secrets.token_hex(4)}",
            "name": "Audit Forgery Probe",
            "level": "branch",
            "createdAt": "2020-01-01T00:00:00Z",
        },
    )
    require(sc_aud in (400, 422), f"forged audit partner.createdAt was not rejected: HTTP {sc_aud}")
    probes["forgedAuditCreatedAt"] = {"status": sc_aud, "blocked": True}

    if "partner:sub" in id_map:
        sc_cg, _ = _http_status(
            opener,
            "POST",
            f"{route['serviceUrl']}/member_create",
            gw_headers,
            {
                "memberNo": "ML-FORGED-9999",
                "name": "Forged CodeGen Probe",
                "partnerId": {"id": int(id_map["partner:sub"])},
                "phone": "13800009999",
                "tier": "standard",
                "pointsBalance": 0.0,
            },
        )
        require(sc_cg in (400, 422), f"forged codeGenerator memberNo create was not rejected: HTTP {sc_cg}")
        probes["forgedCodeGeneratorMemberNo"] = {"status": sc_cg, "blocked": True}

    if "loyaltyOrderSync:low" in id_map:
        sc_append, _ = _http_status(
            opener,
            "PUT",
            f"{route['serviceUrl']}/loyaltyOrderSync_update/{int(id_map['loyaltyOrderSync:low'])}",
            gw_headers,
            {"version": 1, "orderAmount": 999.0},
        )
        require(sc_append in (400, 403, 404), f"appendOnly loyaltyOrderSync_update was not rejected: HTTP {sc_append}")
        probes["appendOnlyOrderSyncUpdate"] = {"status": sc_append, "blocked": True}

    if "member:m1" in id_map:
        m1_ver = int((journal or {}).get("versions", {}).get("member:m1", 1))
        sc_imm, _ = _http_status(
            opener,
            "PUT",
            f"{route['serviceUrl']}/member_update/{int(id_map['member:m1'])}",
            gw_headers,
            {"version": m1_ver, "memberNo": "ML-TAMPERED-9999"},
        )
        require(sc_imm in (400, 409, 422), f"immutable member.memberNo update was not rejected: HTTP {sc_imm}")
        probes["immutableMemberNoUpdate"] = {"status": sc_imm, "blocked": True}

    if action_token and action_url and journal and isinstance(journal.get("identity"), dict) and journal["identity"].get("deploymentId"):
        norm_scope = _normalize_action_identity(journal["identity"])
        sep = "&" if "?" in action_url else "?"
        full_act_url = f"{action_url}{sep}{urlencode({'application': 'member-loyalty', 'deploymentId': norm_scope['deploymentId']})}"
        act_headers = {"Authorization": f"Bearer {action_token}", "Content-Type": "application/json", "Accept": "application/json"}

        if "partner:sub" in id_map:
            stale_status, stale_body = _http_status(
                opener,
                "POST",
                full_act_url,
                act_headers,
                {
                    "apiVersion": "magic.entity-action/v1",
                    "operationId": secrets.token_hex(16),
                    "identity": norm_scope,
                    "entity": f"/{PKG_PREFIX}/partner",
                    "action": "suspend",
                    "id": str(id_map["partner:sub"]),
                    "expectedVersion": "0",
                    "fields": [{"name": "actionReason", "value": "stale version probe"}],
                },
            )
            stale_blocked = stale_status in (400, 409) or (stale_status == 200 and isinstance(stale_body, dict) and stale_body.get("error") is not None)
            require(stale_blocked, f"stale version partner.suspend was not rejected: status={stale_status}, body={stale_body}")
            probes["staleVersionAction"] = {"status": stale_status, "blocked": True}

        if "partner:lifecycle" in id_map:
            term_status, term_body = _http_status(
                opener,
                "POST",
                full_act_url,
                act_headers,
                {
                    "apiVersion": "magic.entity-action/v1",
                    "operationId": secrets.token_hex(16),
                    "identity": norm_scope,
                    "entity": f"/{PKG_PREFIX}/partner",
                    "action": "suspend",
                    "id": str(id_map["partner:lifecycle"]),
                    "expectedVersion": str((journal.get("versions") or {}).get("partner:lifecycle", 4)),
                    "fields": [{"name": "actionReason", "value": "terminal archive probe"}],
                },
            )
            term_blocked = term_status in (400, 409) or (term_status == 200 and isinstance(term_body, dict) and term_body.get("error") is not None)
            require(term_blocked, f"terminal archived partner.suspend was not rejected: status={term_status}, body={term_body}")
            probes["terminalStateAction"] = {"status": term_status, "blocked": True}

    return probes


def verify_plan(args: argparse.Namespace) -> dict[str, Any]:
    require(args.plan is not None, "--plan is required for verify")
    plan = strict_json(Path(args.plan).read_text(encoding="utf-8"))
    route = load_service_route(args)
    opener = _build_opener(args.ca_file, args.trust_leaf)
    expected_rewards = int(plan["expectedRewardCount"])
    deadline = time.monotonic() + max(1, int(args.wait_seconds))
    inspected: dict[str, Any] = {}
    while True:
        inspected = inspect_remote(route, opener)
        rewards = inspected["counts"].get("creditReward", 0)
        if rewards >= expected_rewards or time.monotonic() >= deadline:
            require(rewards >= expected_rewards, f"expected at least {expected_rewards} derived creditReward records, got {inspected}")
            break
        time.sleep(2)

    phones = inspected.get("maskedPhones") or []
    require(bool(phones), f"expected member records in inspect output, got {inspected}")
    for phone in phones:
        require(phone == MASKED_PHONE_LITERAL, f"member.phone must be masked as {MASKED_PHONE_LITERAL!r}, got {phone!r}")

    query_qs = urlencode({"_pageNum": 1, "_pageSize": 100, "_viewType": "detail"})
    _, reward_doc = _http_json(opener, "GET", f"{route['serviceUrl']}/creditReward_query?{query_qs}", _gateway_headers(route["apiKey"]))
    reward_rows = reward_doc.get("values") or []
    reward_codes = [str(r.get("rewardCode") or "") for r in reward_rows if r.get("rewardCode")]
    require(reward_codes and all(c.startswith("ML-RW-") for c in reward_codes), f"unexpected rewardCode values: {reward_rows}")
    if plan.get("mode") in ("replay", "live-stream") and expected_rewards >= 2:
        tiers = {str(r.get("rewardTier") or "") for r in reward_rows}
        require({"standard", "bonus"}.issubset(tiers), f"replay expected both standard and bonus rewardTier, got {tiers}")

    state_dir = Path(args.state_dir).expanduser().resolve()
    journal_path = state_dir / "journal.json"
    journal: dict[str, Any] | None = None
    if journal_path.is_file():
        loaded_journal = strict_json(journal_path.read_text(encoding="utf-8"))
        if loaded_journal.get("planRunId") == plan.get("runId"):
            journal = loaded_journal

    if journal is not None:
        inspected["readback"] = _verify_journal_readback(
            plan=plan,
            journal=journal,
            route=route,
            opener=opener,
        )

    action_token: str | None = None
    if getattr(args, "action_token_file", None):
        action_token = _read_secret(args.action_token_file, "ML_SIM_ACTION_TOKEN", "ActionToken")

    inspected["negativeProbes"] = _run_negative_probes(
        plan=plan,
        route=route,
        opener=opener,
        journal=journal,
        action_url=str(getattr(args, "action_url", "") or "").strip(),
        action_token=action_token,
    )
    return inspected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", default="seed", choices=["seed", "replay", "live-stream"])
    parser.add_argument("--anchor-utc", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--vmi-store-codes", default=None, help="Optional comma-separated VMI store codes to inject into loyaltyOrderSync")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--plan", type=Path, default=None)
    parser.add_argument("--service-url", default="")
    parser.add_argument("--service-map", type=Path, default=None)
    parser.add_argument("--action-url", default="")
    parser.add_argument("--state-dir", type=Path, default=Path("."))
    parser.add_argument("--api-key-file", default=None)
    parser.add_argument("--action-token-file", default=None)
    parser.add_argument("--ca-file", default=None)
    parser.add_argument("--trust-leaf", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=60)
    parser.add_argument("--reward-wait-seconds", type=int, default=15)
    parser.add_argument("command", choices=["plan", "inspect", "run", "verify"])
    args = parser.parse_args(argv)

    if args.command == "plan":
        doc = simulation_plan(args.anchor_utc, args.run_id, mode=args.mode, vmi_store_codes=args.vmi_store_codes)
        out = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(out, encoding="utf-8")
        print(out)
        return 0
    if args.command == "inspect":
        doc = inspect_remote(load_service_route(args), _build_opener(args.ca_file, args.trust_leaf))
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
