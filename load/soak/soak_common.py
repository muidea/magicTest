#!/usr/bin/env python3
"""Shared HTTP/TLS client, secret cache, endpoint builders, and latency helpers for magicPlatform soak tests."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import time
from typing import Any
from urllib.parse import quote, urlsplit

sys.dont_write_bytecode = True

MAGICTEST_LOAD_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_LOAD_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_LOAD_DIR))

from load.apm_client import _SniHTTPSConnection, build_ssl_context, read_private_secret  # noqa: E402

_CODE_19_RE = re.compile(r"""(?:code:|["']code["']\s*:\s*)19\b""")

APP_PKG_PREFIX: dict[str, str] = {
    "device-management": "deviceManagement",
    "chess-room-booking": "chessRoomBooking",
    "vendor-managed-inventory": "inventory",
    "member-loyalty": "memberLoyalty",
}

APP_ENTITIES: dict[str, tuple[str, ...]] = {
    "device-management": ("device", "telemetry", "alarm", "maintenance", "location", "category"),
    "chess-room-booking": (
        "room", "store", "merchant", "bookingOrder", "bookingIntake",
        "roomOccupancy", "orderEvent", "complaint", "complaintEntry",
        "bookingRule", "customerProfile", "openingException", "staffAssignment",
    ),
    "vendor-managed-inventory": (
        "supplier", "product", "productSpec", "warehouse", "shelf", "store",
        "storeInventory", "stockMovement", "inventoryAlert",
        "consignmentNote", "replenishmentOrder", "replenishmentLine",
    ),
    "member-loyalty": (
        "partner", "member", "rewardPolicy", "loyaltyOrderSync",
        "creditLedger", "creditReward", "creditReport",
    ),
}

DIRECT_SCRIPT_SPECS: dict[str, dict[str, Any]] = {
    "device-management": {
        "entity": "device",
        "fullEntity": "/deviceManagement/device",
        "action": "run-diagnostic",
        "parameters": {"mode": "quick", "note": "soak"},
    },
    "chess-room-booking": {
        "entity": "room",
        "fullEntity": "/chessRoomBooking/room",
        "action": "check-availability",
        "parameters": {"note": "soak"},
    },
    "vendor-managed-inventory": {
        "entity": "storeInventory",
        "fullEntity": "/inventory/storeInventory",
        "action": "check-replenishment-need",
        "parameters": {"safetyDays": 7},
    },
    "member-loyalty": {
        "entity": "member",
        "fullEntity": "/memberLoyalty/member",
        "action": "recalc-tier-preview",
        "parameters": {"bonusPoints": 200},
    },
}

APPLICATION_ACTION_SPECS: dict[str, dict[str, Any]] = {
    "device-management": {"action": "sweep-open-alarms", "parameters": {"severity": "major"}},
    "chess-room-booking": {"action": "audit-pending-orders", "parameters": {}},
    "vendor-managed-inventory": {"action": "scan-low-stock", "parameters": {}},
    "member-loyalty": {"action": "summarize-pending-rewards", "parameters": {}},
}


def utc_iso(dt: datetime | None = None) -> str:
    val = dt if dt is not None else datetime.now(timezone.utc)
    return val.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def b64_inst_header(identity: dict[str, Any]) -> str:
    raw = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 3)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 3)


def summarize_latencies(latencies_ms: list[float]) -> dict[str, float | None]:
    if not latencies_ms:
        return {"min": None, "avg": None, "p50": None, "p90": None, "p95": None, "p99": None, "max": None}
    s = sorted(latencies_ms)
    return {
        "min": round(s[0], 3),
        "avg": round(sum(s) / len(s), 3),
        "p50": percentile(s, 50),
        "p90": percentile(s, 90),
        "p95": percentile(s, 95),
        "p99": percentile(s, 99),
        "max": round(s[-1], 3),
    }


class SecretCache:
    """Thread/process-local cache of 0600 secret files, hot-reloaded on mtime changes."""

    def __init__(self, check_interval_s: float = 2.0) -> None:
        self._check_interval = check_interval_s
        self._entries: dict[str, tuple[float, int, str]] = {}

    def get(self, path: str | Path) -> str:
        key = str(path)
        now = time.monotonic()
        cached = self._entries.get(key)
        if cached is not None and (now - cached[0]) < self._check_interval:
            return cached[2]
        p = Path(key)
        mtime_ns = p.stat().st_mtime_ns
        if cached is not None and cached[1] == mtime_ns:
            self._entries[key] = (now, mtime_ns, cached[2])
            return cached[2]
        val = read_private_secret(p, label="soak secret")
        self._entries[key] = (now, mtime_ns, val)
        return val


def resolve_tls_ca(state_dir: Path) -> tuple[Path, bool]:
    """Resolve TLS CA certificate preferring ca.crt (trust_leaf=False) over tls.crt (trust_leaf=True)."""
    secrets_dir = state_dir / "secrets"
    ca_crt = secrets_dir / "ca.crt"
    if ca_crt.is_file():
        return ca_crt, False
    tls_crt = secrets_dir / "tls.crt"
    if tls_crt.is_file():
        return tls_crt, True
    raise FileNotFoundError(f"Missing TLS certificate: expected {ca_crt} or {tls_crt}")


class KeepAliveClient:
    """Reusable HTTPS keep-alive connection bound to target IP with SNI."""

    def __init__(
        self,
        *,
        base_url: str,
        target_address: str,
        ca_file: str | Path,
        trust_leaf: bool = True,
        timeout: float = 15.0,
        max_idle_refresh_s: float = 45.0,
    ) -> None:
        parsed = urlsplit(base_url.strip())
        self.scheme = parsed.scheme
        self.sni_host = str(parsed.hostname)
        self.host_header = parsed.netloc
        self.port = parsed.port or 443
        self.target_address = target_address
        self.timeout = timeout
        self.max_idle_refresh_s = max_idle_refresh_s
        self._ssl_ctx = build_ssl_context(ca_file=str(ca_file), trust_leaf=trust_leaf)
        self._conn: http.client.HTTPSConnection | None = None
        self._last_used = 0.0
        self.reconnects = 0

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _ensure_conn(self) -> http.client.HTTPSConnection:
        now = time.monotonic()
        if self._conn is not None and (now - self._last_used) > self.max_idle_refresh_s:
            self.close()
        if self._conn is None:
            self._conn = _SniHTTPSConnection(
                self.target_address,
                self.sni_host,
                self.port,
                context=self._ssl_ctx,
                timeout=self.timeout,
            )
            self._conn.connect()
        return self._conn

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        parse_json: bool = False,
        retry_on_idle_reset: bool = True,
    ) -> dict[str, Any]:
        hdrs = {"Host": self.host_header, "Connection": "keep-alive"}
        if headers:
            hdrs.update(headers)
        t0 = time.perf_counter()
        attempts = 2 if (retry_on_idle_reset and method == "GET") else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                conn = self._ensure_conn()
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                self._last_used = time.monotonic()
                lat_ms = (self._last_used - t0) * 1000.0
                if resp.getheader("Connection", "").lower() == "close":
                    self.close()
                if (resp.getheader("Content-Encoding") or "").lower() == "gzip" and raw:
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass
                doc = None
                err_msg = None
                err_obj: Any = None
                if parse_json and raw:
                    try:
                        doc = json.loads(raw.decode("utf-8"))
                        if isinstance(doc, dict) and doc.get("error"):
                            err_obj = doc.get("error")
                            if isinstance(err_obj, (dict, list)):
                                err_msg = json.dumps(err_obj, ensure_ascii=False, separators=(",", ":"))
                            else:
                                err_msg = str(err_obj)
                    except (UnicodeError, json.JSONDecodeError) as exc:
                        err_msg = f"json:{exc}"
                return {
                    "status": resp.status,
                    "latencyMs": round(lat_ms, 3),
                    "bytes": len(raw),
                    "json": doc,
                    "appError": err_msg,
                    "appErrorObj": err_obj,
                    "exc": None,
                }
            except (http.client.HTTPException, OSError, ssl.SSLError, TimeoutError) as exc:
                self.close()
                self.reconnects += 1
                last_exc = exc
                if attempt + 1 < attempts:
                    continue
        lat_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "status": 0,
            "latencyMs": round(lat_ms, 3),
            "bytes": 0,
            "json": None,
            "appError": None,
            "appErrorObj": None,
            "exc": f"{type(last_exc).__name__}: {last_exc}" if last_exc else "transport_error",
        }


class RatePacer:
    """Simple smoothed token-bucket pacer for deterministic RPS."""

    def __init__(self, rps: float) -> None:
        self.set_rate(rps)

    def set_rate(self, rps: float) -> None:
        self.rps = max(0.0, float(rps))
        self.interval = (1.0 / self.rps) if self.rps > 0 else 1.0
        self.next_ts = time.monotonic()

    def wait_next(self) -> float:
        if self.rps <= 0:
            time.sleep(0.25)
            return 0.25
        now = time.monotonic()
        if self.next_ts < now - 1.0:
            self.next_ts = now
        delay = self.next_ts - now
        self.next_ts += self.interval
        if delay > 0:
            time.sleep(delay)
        return delay


def gateway_headers(api_key: str, *, with_body: bool = False) -> dict[str, str]:
    h = {"Authorization": f"ApiKey {api_key}", "Accept": "application/json"}
    if with_body:
        h["Content-Type"] = "application/json"
    return h


def bearer_headers(token: str, *, inst_header: str | None = None, with_body: bool = False, gzip_ok: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if inst_header:
        h["X-Magic-Expected-Installation"] = inst_header
    if with_body:
        h["Content-Type"] = "application/json"
    if gzip_ok:
        h["Accept-Encoding"] = "gzip"
    return h


def build_dm_telemetry_payload(device_id: int, *, breach: bool = False, offset_ms: int = 0) -> dict[str, Any]:
    ts = utc_iso(datetime.now(timezone.utc) - timedelta(milliseconds=5000 + abs(offset_ms)))
    if breach:
        return {"device": {"id": int(device_id)}, "sampledAt": ts, "temperature": 91.5, "vibration": 7.4, "loadPercent": 94.0}
    return {"device": {"id": int(device_id)}, "sampledAt": ts, "temperature": 33.2, "vibration": 1.35, "loadPercent": 48.5}


def build_dm_maintenance_payload(device_id: int, tag: str) -> dict[str, Any]:
    return {
        "device": {"id": int(device_id)},
        "kind": "inspection",
        "performedAt": utc_iso(datetime.now(timezone.utc) - timedelta(seconds=5)),
        "technician": "张明远",
        "summary": f"SOAK 例行巡检 {tag}",
        "notes": "长期稳定性自动化压测巡检",
    }


CRB_STATUS_TO_EVENT = {
    "pending_confirmation": "order_created",
    "confirmed": "order_confirmed",
    "merchant_rejected": "order_rejected",
    "pending_expired": "order_expired",
    "in_use": "checked_in",
    "completed": "order_completed",
    "no_show": "marked_no_show",
    "customer_canceled": "canceled_by_customer",
    "merchant_canceled": "canceled_by_merchant",
}


def normalize_api_ts(ts_val: str) -> str:
    s = str(ts_val).strip()
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1) + "Z"
    return s


def derived_effect_identity(prefix: str, parts: list[str]) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return prefix + base64.b32encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")


def crb_derived_intake_key(deployment_id: str, intake_key: str) -> str:
    return derived_effect_identity("CRB-I-", [deployment_id, intake_key])


def is_ssi_error_text(text: Any) -> bool:
    if not text:
        return False
    if isinstance(text, dict):
        try:
            if int(text.get("code") or 0) == 19:
                return True
        except (TypeError, ValueError):
            pass
        s = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    else:
        s = str(text)
    return (
        "could not serialize access" in s
        or "current transaction is aborted" in s
        or "并发来源结果尚未确认" in s
        or bool(_CODE_19_RE.search(s))
    )


def build_crb_order_payload(
    *,
    merchant_id: int,
    store_id: int,
    room_id: int,
    customer_id: int,
    hourly_rate: int = 6800,
    start_dt: datetime | None = None,
) -> dict[str, Any]:
    s_dt = start_dt if start_dt is not None else (datetime.now(timezone.utc) + timedelta(hours=2))
    s_dt = s_dt.astimezone(timezone.utc).replace(microsecond=0)
    end_dt = s_dt + timedelta(minutes=60)
    s_iso = utc_iso(s_dt)
    e_iso = utc_iso(end_dt)
    return {
        "merchantId": {"id": int(merchant_id)},
        "storeId": {"id": int(store_id)},
        "roomId": {"id": int(room_id)},
        "customerId": {"id": int(customer_id)},
        "startAt": s_iso,
        "endAt": e_iso,
        "guestCount": 4,
        "estimatedAmount": int(hourly_rate),
        "status": "pending_confirmation",
        "resourceSnapshot": json.dumps({"storeId": int(store_id), "roomId": int(room_id), "hourlyRate": int(hourly_rate)}, separators=(",", ":")),
        "ruleSnapshot": json.dumps({"scopeKey": f"soak:room:{room_id}", "ruleVersion": 1, "soak": True}, separators=(",", ":")),
        "referencePriceSnapshot": json.dumps({"description": "SOAK 到店结算", "estimatedAmount": int(hourly_rate)}, ensure_ascii=False, separators=(",", ":")),
    }


def create_non_overlapping_crb_order(
    client: KeepAliveClient,
    api_key: str,
    *,
    merchant_id: int,
    store_id: int,
    room_id: int,
    customer_id: int,
    hourly_rate: int = 6800,
) -> dict[str, Any]:
    desc_sort = quote(json.dumps({"fieldName": "id", "ascFlag": False}, separators=(",", ":")), safe="")
    q_path = f"/api/v1/gateway/services/chess_room_booking_simulation/bookingOrder_query?_pageNum=1&_pageSize=20&_sortFilter={desc_sort}"
    qr = None
    for q_attempt in range(6):
        qr = client.request("GET", q_path, headers=gateway_headers(api_key), parse_json=True)
        if qr["status"] == 200 and not qr["appError"]:
            break
        if (qr["status"] == 429 or is_ssi_error_text(qr.get("appError"))) and q_attempt < 5:
            time.sleep(1.5)
            continue
        break
    assert qr is not None
    if qr["status"] != 200 or qr["appError"]:
        raise RuntimeError(f"CRB bookingOrder_query failed: status={qr['status']} err={qr['appError']} exc={qr['exc']}")

    max_end_dt: datetime | None = None
    values = (qr.get("json") or {}).get("values") or []
    for row in values:
        end_raw = row.get("endAt")
        if not end_raw:
            continue
        try:
            dt = datetime.fromisoformat(normalize_api_ts(str(end_raw)).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
            if max_end_dt is None or dt > max_end_dt:
                max_end_dt = dt
        except ValueError:
            continue

    now_plus_2h = datetime.now(timezone.utc) + timedelta(hours=2)
    base_dt = max(now_plus_2h, (max_end_dt + timedelta(hours=1)) if max_end_dt is not None else now_plus_2h)
    base_dt = base_dt.replace(microsecond=0)

    last_err = ""
    for attempt in range(10):
        cand_start = base_dt + timedelta(hours=2 * attempt)
        payload = build_crb_order_payload(
            merchant_id=merchant_id,
            store_id=store_id,
            room_id=room_id,
            customer_id=customer_id,
            hourly_rate=hourly_rate,
            start_dt=cand_start,
        )
        cr = client.request(
            "POST",
            "/api/v1/gateway/services/chess_room_booking_simulation/bookingOrder_create",
            headers=gateway_headers(api_key, with_body=True),
            body=json.dumps(payload).encode("utf-8"),
            parse_json=True,
        )
        if cr["status"] in (200, 201) and not cr["appError"]:
            ov = (cr.get("json") or {}).get("value") if isinstance(cr.get("json"), dict) else None
            if isinstance(ov, dict) and "id" in ov:
                return ov
        err_blob = f"{cr.get('appError') or ''} {json.dumps(cr.get('json') or {}, ensure_ascii=False)}"
        last_err = f"status={cr['status']} exc={cr['exc']} detail={err_blob}"
        if cr["status"] == 409 or "room-time-slot" in err_blob:
            continue
        if cr["status"] == 429 or is_ssi_error_text(err_blob):
            time.sleep(1.5)
            continue
        raise RuntimeError(f"CRB bookingOrder_create failed on attempt {attempt + 1}: {last_err}")

    raise RuntimeError(f"CRB bookingOrder_create exhausted 10 non-overlapping slot attempts: {last_err}")


def build_crb_intake_payload(
    *,
    merchant_id: int,
    store_id: int,
    room_id: int,
    order_id: int,
    intake_key: str,
    start_at: str,
    end_at: str,
    order_status: str = "pending_confirmation",
    seq_num: int = 100,
) -> dict[str, Any]:
    s_iso = normalize_api_ts(start_at)
    e_iso = normalize_api_ts(end_at)
    body: dict[str, Any] = {
        "merchantId": {"id": int(merchant_id)},
        "storeId": {"id": int(store_id)},
        "roomId": {"id": int(room_id)},
        "orderId": {"id": int(order_id)},
        "startAt": s_iso,
        "endAt": e_iso,
        "intakeKey": intake_key,
        "allocationRevision": int(seq_num),
        "eventSequence": int(seq_num),
        "eventType": CRB_STATUS_TO_EVENT.get(order_status, "order_created"),
        "actorSubject": "soak-runner",
        "reason": "长期稳定性预订事实同步",
        "status": order_status,
    }
    if order_status in ("pending_confirmation", "pending_expired"):
        start_dt = datetime.fromisoformat(s_iso.replace("Z", "+00:00"))
        body["holdUntil"] = utc_iso(start_dt - timedelta(minutes=15))
    if order_status not in ("pending_confirmation", "confirmed", "in_use"):
        body["releasedAt"] = e_iso
        body["releaseReason"] = f"status:{order_status}"
    return body


def build_vmi_movement_payload(
    *,
    line_no: str,
    cn_id: int,
    store_id: int,
    inv_id: int,
    spec_id: int,
    breach: bool,
) -> dict[str, Any]:
    return {
        "lineNo": line_no,
        "direction": "in" if breach else "out",
        "consignmentNoteId": {"id": int(cn_id)},
        "storeId": {"id": int(store_id)},
        "inventoryId": {"id": int(inv_id)},
        "productSpecId": {"id": int(spec_id)},
        "quantity": 160 if breach else 18,
        "unitPrice": 68.5,
        "occurredAt": utc_iso(datetime.now(timezone.utc) - timedelta(seconds=5)),
    }


def build_vmi_repl_line_payload(
    *,
    item_code: str,
    order_id: int,
    store_id: int,
    inv_id: int,
    breach: bool,
) -> dict[str, Any]:
    return {
        "itemCode": item_code,
        "orderId": {"id": int(order_id)},
        "storeId": {"id": int(store_id)},
        "inventoryId": {"id": int(inv_id)},
        "quantity": 25 if breach else 4,
        "unitPrice": 79.0,
        "occurredAt": utc_iso(datetime.now(timezone.utc) - timedelta(seconds=5)),
    }


def build_ml_order_sync_payload(
    *,
    sync_no: str,
    ext_order_no: str,
    ext_store_code: str,
    member_id: int,
    policy_id: int,
    tier_mode: int,
) -> dict[str, Any]:
    # 0 -> <100 (no reward), 1 -> 420 (5% standard), 2 -> 1250 (10% bonus)
    amount = (85.0, 420.0, 1250.0)[tier_mode % 3]
    return {
        "syncNo": sync_no,
        "externalStoreCode": ext_store_code,
        "externalOrderNo": ext_order_no,
        "memberId": {"id": int(member_id)},
        "policyId": {"id": int(policy_id)},
        "orderAmount": amount,
        "occurredAt": utc_iso(datetime.now(timezone.utc) - timedelta(seconds=5)),
    }


def entity_values_path(app_key: str, dep_id: str, entity: str, page_size: int = 20, *, fenced: bool = False) -> str:
    if fenced:
        ent_param = entity if entity.startswith("/") else f"/{APP_PKG_PREFIX[app_key]}/{entity}"
    else:
        ent_param = entity.rsplit("/", 1)[-1]
    return f"/api/v1/apps/entity/values/?application={app_key}&deploymentId={dep_id}&entity={quote(ent_param, safe='')}&_pageNum=1&_pageSize={page_size}"


def entity_action_path(app_key: str, dep_id: str) -> str:
    return f"/api/v1/apps/entity/action/execute/?application={app_key}&deploymentId={dep_id}"


def app_action_path(app_key: str, dep_id: str) -> str:
    return f"/api/v1/apps/application/action/execute/?application={app_key}&deploymentId={dep_id}"


def build_entity_action_body(
    *,
    identity: dict[str, Any],
    full_entity: str,
    action: str,
    row_id: int | str,
    expected_version: int | str,
    direct_script: bool = False,
    fields: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "apiVersion": "magic.entity-action/v1",
        "operationId": secrets.token_hex(16),
        "identity": identity,
        "entity": full_entity,
        "action": action,
        "id": str(row_id),
        "expectedVersion": str(expected_version),
        "fields": [{"name": k, "value": v} for k, v in sorted((fields or {}).items())],
    }
    if direct_script:
        payload["directScript"] = True
        payload["parameters"] = dict(parameters or {})
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_app_action_body(*, identity: dict[str, Any], action: str, parameters: dict[str, Any] | None = None) -> bytes:
    payload = {
        "apiVersion": "magic.application-action/v1",
        "operationId": secrets.token_hex(16),
        "identity": identity,
        "action": action,
        "parameters": dict(parameters or {}),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def default_state_dir() -> Path | None:
    """Resolve optional default state dir from MAGIC_SOAK_STATE_DIR."""
    raw = os.environ.get("MAGIC_SOAK_STATE_DIR", "").strip()
    return Path(raw).expanduser() if raw else None


def resolve_state_dir(arg_value: Path | None) -> Path:
    """Require an explicit --state-dir or MAGIC_SOAK_STATE_DIR."""
    val = arg_value if arg_value is not None else default_state_dir()
    if val is None:
        raise ValueError("--state-dir is required (or set MAGIC_SOAK_STATE_DIR)")
    return val.expanduser().resolve()


def load_provision_meta(state_dir: Path) -> dict[str, Any]:
    """Load bootstrap/soak-provision-summary.json if present."""
    path = state_dir / "bootstrap/soak-provision-summary.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))
