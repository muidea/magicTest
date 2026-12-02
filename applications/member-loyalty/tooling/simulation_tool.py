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
        {"key": "rewardPolicy:rp1", "entity": "rewardPolicy", "values": {"policyCode": f"ML-RP-{rid}-01", "name": "大额消费阶梯积分奖励", "rate": 10.0, "minOrderAmount": 100.0}},
        # Below-threshold (<100) orderSync -> 0 rewards; high-value (>=100) orderSync -> 1 bonus creditReward
        {"key": "loyaltyOrderSync:low", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-01", "externalStoreCode": store_code_2, "externalOrderNo": f"VMI-RO-{rid}-02", "memberId": {"$ref": "member:m2"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 85.0, "occurredAt": t0}},
        {"key": "loyaltyOrderSync:high", "entity": "loyaltyOrderSync", "values": {"syncNo": f"ML-SY-{rid}-02", "externalStoreCode": store_code_1, "externalOrderNo": f"VMI-RO-{rid}-01", "memberId": {"$ref": "member:m1"}, "policyId": {"$ref": "rewardPolicy:rp1"}, "orderAmount": 1580.0, "occurredAt": t1}},
        {"key": "creditLedger:cr1", "entity": "creditLedger", "values": {"entryNo": f"ML-CL-{rid}-01", "memberId": {"$ref": "member:m1"}, "externalOrderNo": f"VMI-RO-{rid}-01", "deltaPoints": 158.0, "balanceAfter": 278.0, "reason": "VMI 门店消费回传积分入账", "occurredAt": t1}},
        {"key": "creditReport:rep1", "entity": "creditReport", "values": {"reportCode": f"ML-REP-{rid}-01", "memberId": {"$ref": "member:m1"}, "periodKey": anchor.strftime("%Y-%m"), "totalEarned": 298.0, "totalSpent": 20.0, "currentBalance": 278.0}},
    ]
    for step in creates:
        step["serviceKey"] = LOYALTY_SERVICE_DEF["key"]

    actions = [
        {"targetKey": "partner:sub", "entity": "partner", "action": "suspend", "payload": {"actionReason": "季度渠道资质例行复核"}},
        {"targetKey": "partner:sub", "entity": "partner", "action": "resume", "payload": {"actionReason": "复核通过恢复渠道授权"}},
        {"targetKey": "rewardPolicy:rp1", "entity": "rewardPolicy", "action": "deactivate", "payload": {"actionReason": "切换月度新档期"}},
        {"targetKey": "rewardPolicy:rp1", "entity": "rewardPolicy", "action": "activate", "payload": {"actionReason": "重新启用核心渠道策略"}},
        {"targetKey": "creditReport:rep1", "entity": "creditReport", "action": "settle", "payload": {}},
    ]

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
        "expectedRewardCount": 1,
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
            if isinstance(parsed, dict) and parsed.get("error") is not None:
                raise Failure(f"API error {method} {url}: {parsed['error']}")
            return resp.status, parsed
    except HTTPError as exc:
        err_raw = exc.read(1 << 20)
        raise Failure(f"HTTP {exc.code} {url}: {err_raw.decode('utf-8', 'replace')}") from exc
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


def _save_journal(journal_path: Path, run_id: str, identity: dict[str, Any] | None, id_map: dict[str, Any], version_map: dict[str, int], completed_actions: list[str]) -> None:
    journal_path.write_text(
        dumps({"planRunId": run_id, "identity": identity, "ids": id_map, "versions": version_map, "actions": completed_actions}) + "\n",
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
    identity: dict[str, Any] | None = None
    if journal_path.is_file():
        journal = strict_json(journal_path.read_text(encoding="utf-8"))
        id_map = dict(journal.get("ids") or {})
        version_map = dict(journal.get("versions") or {})
        completed_actions = list(journal.get("actions") or [])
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
        if step["entity"] == "member" and val.get("memberNo"):
            require(str(val["memberNo"]).startswith("ML-"), f"unexpected memberNo prefix: {val['memberNo']!r}")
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
        _save_journal(journal_path, plan["runId"], identity, id_map, version_map, completed_actions)

    act_headers = {"Authorization": f"Bearer {action_token}", "Content-Type": "application/json", "Accept": "application/json"}
    actions = list(plan.get("actions") or [])
    if actions:
        require(isinstance(identity, dict) and bool(identity.get("deploymentId")), "missing execution identity from Gateway create receipt")
        sep = "&" if "?" in args.action_url else "?"
        action_url = f"{args.action_url}{sep}{urlencode({'application': 'member-loyalty', 'deploymentId': identity['deploymentId']})}"
        for idx, act in enumerate(actions):
            sig = f"{idx}:{act['targetKey']}:{act['action']}"
            if sig in completed_actions:
                continue
            target_id = id_map[act["targetKey"]]
            expected_version = version_map[act["targetKey"]]
            op_id = secrets.token_hex(16)
            body = {
                "apiVersion": "magic.entity-action/v1",
                "operationId": op_id,
                "identity": identity,
                "entity": f"/{PKG_PREFIX}/{act['entity']}",
                "action": act["action"],
                "id": str(target_id),
                "expectedVersion": str(expected_version),
                "fields": [{"name": k, "value": v} for k, v in sorted((act.get("payload") or {}).items())],
            }
            _, resp = _http_json(opener, "POST", action_url, act_headers, body)
            receipt = resp.get("value") if isinstance(resp, dict) else None
            require(
                isinstance(receipt, dict)
                and receipt.get("apiVersion") == "magic.entity-action/v1"
                and receipt.get("operationId") == op_id
                and receipt.get("action") == act["action"]
                and str(receipt.get("id") or "") == str(target_id),
                f"invalid action receipt on {sig}: {resp}",
            )
            next_ver = int(receipt["version"])
            require(next_ver == expected_version + 1, f"unexpected version on {sig}: {receipt}")
            version_map[act["targetKey"]] = next_ver
            completed_actions.append(sig)
            _save_journal(journal_path, plan["runId"], identity, id_map, version_map, completed_actions)

    return {"created": len(id_map), "actions": len(completed_actions), "runId": plan["runId"]}


def verify_plan(args: argparse.Namespace) -> dict[str, Any]:
    require(args.plan is not None, "--plan is required for verify")
    plan = strict_json(Path(args.plan).read_text(encoding="utf-8"))
    route = load_service_route(args)
    opener = _build_opener(args.ca_file, args.trust_leaf)
    expected_rewards = int(plan["expectedRewardCount"])
    deadline = time.monotonic() + max(1, int(args.wait_seconds))
    while True:
        inspected = inspect_remote(route, opener)
        rewards = inspected["counts"].get("creditReward", 0)
        if rewards >= expected_rewards or time.monotonic() >= deadline:
            require(rewards >= expected_rewards, f"expected at least {expected_rewards} derived creditReward records, got {inspected}")
            break
        time.sleep(2)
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
