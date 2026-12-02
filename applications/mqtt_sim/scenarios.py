"""Business-aligned MQTT simulation scenarios and assertions for all 4 standard simulated apps."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
import re
import secrets
import threading
import time
from typing import Any, Callable

from transport import MQTTClient, MQTTError, read_secret_0600


APP_ORDER = ("device-management", "vendor-managed-inventory", "chess-room-booking", "member-loyalty")

# Authoritative MQTT business-data mapping for the 4 platform simulated apps.
MQTT_APP_SPECS: dict[str, dict[str, Any]] = {
    "device-management": {
        "showName": "设备管理",
        "instanceKey": "device-management",
        "pkgPath": "deviceManagement",
        "serviceKeys": ("device_management_simulation", "device_management_service"),
        "defaultKeyFiles": {"primary": "device-management.api-key"},
        "suitableData": {
            "telemetry": "appendOnly IoT sensor stream + threshold-alarms CreateEffect",
            "maintenance": "appendOnly mobile/edge inspection & repair reports",
        },
        "protocols": ["5.0", "3.1.1"],
    },
    "vendor-managed-inventory": {
        "showName": "供应商库存与补货管理",
        "instanceKey": "vendor-managed-inventory",
        "pkgPath": "vendorManagedInventory",
        "serviceKeys": ("store_inventory_service", "replenishment_order_service"),
        "defaultKeyFiles": {
            "inventory": "vendor-managed-inventory.store_inventory_service.api-key",
            "replenishment": "vendor-managed-inventory.replenishment_order_service.api-key",
        },
        "suitableData": {
            "stockMovement": "warehouse PDA / RFID scan movement lines + movement-alert CreateEffect",
            "replenishmentLine": "store replenishment line stream + line-alert CreateEffect",
        },
        "protocols": ["5.0", "3.1.1"],
    },
    "chess-room-booking": {
        "showName": "棋牌室多商户预订",
        "instanceKey": "chess-room-booking",
        "pkgPath": "chessRoomBooking",
        "serviceKeys": ("chess_room_booking_simulation", "chess_room_booking_service"),
        "defaultKeyFiles": {"primary": "chess-room-booking.api-key"},
        "suitableData": {
            "bookingIntake": "kiosk / multi-channel booking intake + dual CreateEffect (roomOccupancy + orderEvent)",
        },
        "protocols": ["5.0", "3.1.1"],
    },
    "member-loyalty": {
        "showName": "渠道会员积分中心",
        "instanceKey": "member-loyalty",
        "pkgPath": "memberLoyalty",
        "serviceKeys": ("member_loyalty_service",),
        "defaultKeyFiles": {"primary": "member-loyalty.api-key"},
        "suitableData": {
            "loyaltyOrderSync": "POS / omni-channel order sync + loyalty.calculateReward CreateEffect (creditReward)",
        },
        "protocols": ["5.0", "3.1.1"],
    },
}


class ScenarioAssertionError(RuntimeError):
    """Raised when an MQTT business simulation assertion fails."""


def require_cond(cond: bool, message: str) -> None:
    if not cond:
        raise ScenarioAssertionError(message)


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_utc_datetime(raw: Any) -> datetime:
    text = str(raw or "").strip()
    require_cond(bool(text), f"missing datetime value: {raw!r}")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_utc_iso(raw: Any) -> str:
    return utc_iso(_parse_utc_datetime(raw))


def extract_id(value: Any) -> int:
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, bool) or value is None:
        raise ScenarioAssertionError(f"missing integer entity id: {value!r}")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", s):
        raise ScenarioAssertionError(f"invalid int64 identity: {value!r}")
    return int(s)


def build_offline_plan(
    *,
    apps: list[str],
    mode: str,
    cycles: int,
    namespace: str,
    mqtt_url: str,
) -> dict[str, Any]:
    """Build deterministic offline execution plan without opening network connections."""
    plan_apps: dict[str, Any] = {}
    for app in apps:
        spec = MQTT_APP_SPECS[app]
        base = f"{spec['instanceKey']}/{spec['pkgPath']}"
        if app == "device-management":
            plan_apps[app] = {
                "serviceKeys": list(spec["serviceKeys"]),
                "suitableEntities": dict(spec["suitableData"]),
                "inboundTopics": [
                    f"{base}/device/query",
                    f"{base}/telemetry/create",
                    f"{base}/maintenance/create",
                    f"{base}/alarm/query",
                ],
                "outboundEvents": [f"{base}/telemetry/created", f"{base}/maintenance/created"],
                "negativeProbes": [f"{base}/alarm/create", f"{base}/device/action/retire"],
                "protocols": list(spec["protocols"]),
                "mode": mode,
                "cycles": cycles,
            }
        elif app == "vendor-managed-inventory":
            plan_apps[app] = {
                "serviceKeys": list(spec["serviceKeys"]),
                "suitableEntities": dict(spec["suitableData"]),
                "inboundTopics": [
                    f"{base}/storeInventory/query",
                    f"{base}/consignmentNote/query",
                    f"{base}/replenishmentOrder/query",
                    f"{base}/stockMovement/create",
                    f"{base}/replenishmentLine/create",
                    f"{base}/inventoryAlert/query",
                ],
                "outboundEvents": [f"{base}/stockMovement/created", f"{base}/replenishmentLine/created"],
                "negativeProbes": [f"{base}/inventoryAlert/create"],
                "protocols": list(spec["protocols"]),
                "mode": mode,
                "cycles": cycles,
            }
        elif app == "chess-room-booking":
            plan_apps[app] = {
                "serviceKeys": list(spec["serviceKeys"]),
                "suitableEntities": dict(spec["suitableData"]),
                "inboundTopics": [
                    f"{base}/bookingOrder/query",
                    f"{base}/bookingOrder/create",
                    f"{base}/bookingIntake/create",
                    f"{base}/roomOccupancy/query",
                    f"{base}/orderEvent/query",
                ],
                "outboundEvents": [f"{base}/bookingIntake/created"],
                "negativeProbes": [f"{base}/roomOccupancy/create"],
                "protocols": list(spec["protocols"]),
                "mode": mode,
                "cycles": cycles,
            }
        elif app == "member-loyalty":
            plan_apps[app] = {
                "serviceKeys": list(spec["serviceKeys"]),
                "suitableEntities": dict(spec["suitableData"]),
                "inboundTopics": [
                    f"{base}/member/query",
                    f"{base}/rewardPolicy/query",
                    f"{base}/loyaltyOrderSync/create",
                    f"{base}/creditReward/query",
                ],
                "outboundEvents": [f"{base}/loyaltyOrderSync/created"],
                "negativeProbes": [f"{base}/creditReward/create"],
                "protocols": list(spec["protocols"]),
                "mode": mode,
                "cycles": cycles,
            }
    return {
        "schemaVersion": "magic.mqtt-business-simulator-plan/v1",
        "mode": mode,
        "namespace": namespace,
        "mqttUrl": mqtt_url,
        "cycles": cycles,
        "apps": plan_apps,
    }


def resolve_app_api_keys(
    *,
    apps: list[str],
    state_dir: Path,
    api_key_overrides: dict[str, Path] | None = None,
) -> dict[str, dict[str, str]]:
    """Load required 0600 ApiKey secrets from state_dir/secrets or explicit overrides."""
    overrides = api_key_overrides or {}
    secrets_dir = state_dir / "secrets"
    resolved: dict[str, dict[str, str]] = {}
    for app in apps:
        spec = MQTT_APP_SPECS[app]
        app_keys: dict[str, str] = {}
        for role, filename in spec["defaultKeyFiles"].items():
            override_key = f"{app}.{role}"
            path = overrides.get(override_key) or overrides.get(app)
            if path is None:
                path = secrets_dir / filename
            if not Path(path).expanduser().exists():
                raise MQTTError(
                    f"missing ApiKey secret file for {app} ({role}): {path}; run bootstrap_simulated_apps.py first"
                )
            app_keys[role] = read_secret_0600(path, label=f"{app} {role} ApiKey")
        resolved[app] = app_keys
    return resolved


def resolve_app_client_ids(
    *,
    apps: list[str],
    state_dir: Path,
    client_id_overrides: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Load optional subscription clientId bindings from bootstrap-summary.json or overrides."""
    overrides = client_id_overrides or {}
    summary: dict[str, Any] = {}
    summary_path = state_dir / "bootstrap-summary.json"
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary = loaded
        except (OSError, json.JSONDecodeError):
            summary = {}
    portal_info = summary.get("portal") if isinstance(summary.get("portal"), dict) else {}
    resolved: dict[str, dict[str, str]] = {}
    for app in apps:
        spec = MQTT_APP_SPECS[app]
        app_cids: dict[str, str] = {}
        app_portal = portal_info.get(app) if isinstance(portal_info.get(app), dict) else {}
        vmi_services = app_portal.get("services") if isinstance(app_portal.get("services"), dict) else {}
        for role in spec["defaultKeyFiles"]:
            override_key = f"{app}.{role}"
            cid = str(overrides.get(override_key) or overrides.get(app) or "").strip()
            if not cid:
                if app == "vendor-managed-inventory":
                    svc_key = {"inventory": "store_inventory_service", "replenishment": "replenishment_order_service"}.get(role, role)
                    svc_meta = vmi_services.get(svc_key) if isinstance(vmi_services.get(svc_key), dict) else {}
                    cid = str(svc_meta.get("clientId") or "").strip()
                else:
                    cid = str(app_portal.get("clientId") or "").strip()
            if cid:
                app_cids[role] = cid
        if app_cids:
            resolved[app] = app_cids
    return resolved


class LedgerWriter:
    """Thread-safe JSONL execution ledger recording sanitized request/receipt metadata."""

    def __init__(self, jsonl_path: Path | None) -> None:
        self.jsonl_path = jsonl_path
        self._lock = threading.Lock()
        self.entries: list[dict[str, Any]] = []
        if self.jsonl_path is not None:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.entries.append(entry)
            if self.jsonl_path is None:
                return
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _monotonic_utc_now(prev_dt: datetime | None) -> datetime:
    now = datetime.now(timezone.utc) - timedelta(seconds=1)
    if prev_dt is not None and now <= prev_dt:
        return prev_dt + timedelta(seconds=1)
    return now


def _sleep_until_next_cycle(
    *,
    stream_start: float,
    idx: int,
    interval_seconds: float,
    cycles: int,
    stream_deadline: float | None,
) -> bool:
    """Sleep aligned to wall-clock cadence; return True if another cycle should run."""
    if stream_deadline is not None:
        if interval_seconds <= 0:
            return time.monotonic() < stream_deadline
        next_tick = stream_start + (idx + 1) * interval_seconds
        if next_tick >= stream_deadline:
            return False
        delay = next_tick - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        return time.monotonic() < stream_deadline
    if idx + 1 >= cycles:
        return False
    if interval_seconds > 0:
        next_tick = stream_start + (idx + 1) * interval_seconds
        delay = next_tick - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    return True


def _query_last_page_or_find(
    client: MQTTClient,
    ledger: LedgerWriter,
    *,
    app: str,
    role: str,
    topic: str,
    match_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    timeout: float,
    page_size: int = 100,
    resilient: bool = False,
    query_filters: dict[str, Any] | None = None,
    max_pages: int = 50,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Query pages (using total when present or advancing while full) until match_fn hits."""
    reconnects = 0

    def _query_page(page_num: int) -> dict[str, Any]:
        nonlocal reconnects
        payload: dict[str, Any] = {"pageNum": page_num, "pageSize": page_size}
        if query_filters:
            payload.update(query_filters)
        if resilient:
            resp_i, rec = _call_and_record_resilient(
                client, ledger, app=app, role=role,
                topic=topic, payload=payload,
                expected_statuses=("succeeded",), timeout=timeout,
            )
            reconnects += rec
            return resp_i
        return _call_and_record(
            client, ledger, app=app, role=role,
            topic=topic, payload=payload,
            expected_statuses=("succeeded",), timeout=timeout,
        )

    resp = _query_page(1)
    vals = resp.get("values") or []
    matched = match_fn(vals)
    if matched:
        return vals, matched, reconnects
    total_raw = (resp.get("pagination") or {}).get("total")
    if total_raw is not None:
        total = int(total_raw)
        total_pages = max(1, math.ceil(total / page_size))
        seen_pages = {1}
        for page in (total_pages, total_pages - 1):
            if page < 2 or page in seen_pages:
                continue
            seen_pages.add(page)
            resp_p = _query_page(page)
            p_vals = resp_p.get("values") or []
            matched = match_fn(p_vals)
            if matched:
                return p_vals, matched, reconnects
        return vals, [], reconnects

    last_vals = vals
    page = 2
    while len(last_vals) >= page_size and page <= max_pages:
        resp_p = _query_page(page)
        p_vals = resp_p.get("values") or []
        if not p_vals:
            break
        last_vals = p_vals
        matched = match_fn(p_vals)
        if matched:
            return p_vals, matched, reconnects
        page += 1
    return last_vals, [], reconnects


def _open_client(
    *,
    mqtt_url: str,
    namespace: str,
    client_id: str,
    api_key: str,
    protocol: str,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    subscriptions: list[str],
    auth_username: str | None = None,
) -> MQTTClient:
    clnt = MQTTClient(
        url=mqtt_url,
        username=f"{namespace}:{auth_username or client_id}",
        password=api_key,
        client_id=client_id,
        protocol=protocol,
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
    )
    clnt.connect()
    try:
        clnt.subscribe(subscriptions, qos=1)
    except Exception:
        clnt.close()
        raise
    return clnt


def _call_and_record(
    client: MQTTClient,
    ledger: LedgerWriter,
    *,
    app: str,
    role: str,
    topic: str,
    payload: dict[str, Any],
    expected_statuses: tuple[str, ...],
    correlation_data: bytes | None = None,
    response_topic: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    receipt = client.request_model(
        topic,
        payload,
        correlation_data=correlation_data,
        response_topic=response_topic,
        timeout=timeout,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = receipt.get("status")
    ledger.record({
        "ts": utc_iso(datetime.now(timezone.utc)),
        "app": app,
        "clientId": client.client_id,
        "protocol": client.protocol,
        "role": role,
        "topic": topic,
        "status": status,
        "id": receipt.get("id"),
        "effectCount": receipt.get("effectCount"),
        "errorCode": receipt.get("errorCode"),
        "elapsedMs": elapsed_ms,
    })
    require_cond(
        status in expected_statuses,
        f"{app} topic={topic} protocol={client.protocol} returned status={status!r} "
        f"(errorCode={receipt.get('errorCode')}, error={receipt.get('error')}), expected {expected_statuses}",
    )
    return receipt


def _ensure_connected(client: MQTTClient) -> bool:
    """Reconnect if the broker closed an expired or dropped session."""
    if not client.is_connected:
        client.reconnect()
        return True
    return False


def _call_and_record_resilient(
    client: MQTTClient,
    ledger: LedgerWriter,
    *,
    app: str,
    role: str,
    topic: str,
    payload: dict[str, Any],
    expected_statuses: tuple[str, ...],
    correlation_data: bytes | None = None,
    response_topic: str | None = None,
    timeout: float | None = None,
) -> tuple[dict[str, Any], int]:
    """Execute request_model in live-stream mode, auto-reconnecting on expired MQTT sessions."""
    reconnects = 1 if _ensure_connected(client) else 0
    corr = correlation_data
    if client.protocol == "5.0" and corr is None:
        corr = secrets.token_hex(8).encode("ascii")
    try:
        receipt = _call_and_record(
            client, ledger, app=app, role=role, topic=topic, payload=payload,
            expected_statuses=expected_statuses, correlation_data=corr,
            response_topic=response_topic, timeout=timeout,
        )
        return receipt, reconnects
    except MQTTError:
        client.reconnect()
        reconnects += 1
        receipt = _call_and_record(
            client, ledger, app=app, role=role, topic=topic, payload=payload,
            expected_statuses=expected_statuses, correlation_data=corr,
            response_topic=response_topic, timeout=timeout,
        )
        return receipt, reconnects


def _run_device_management(
    *,
    mode: str,
    cycles: int,
    interval_seconds: float,
    spike_every: int,
    duration_seconds: float | None = None,
    run_id: str,
    namespace: str,
    mqtt_url: str,
    api_keys: dict[str, str],
    client_ids: dict[str, str] | None = None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    ledger: LedgerWriter,
) -> dict[str, Any]:
    api_key = api_keys["primary"]
    auth_user = (client_ids or {}).get("primary")
    base = "device-management/deviceManagement"
    gw_id = f"dm-mqtt-gw-{run_id}"
    obs_id = f"dm-mqtt-obs-{run_id}"
    v311_id = f"dm-mqtt-v311-{run_id}"

    created_telemetry = 0
    created_maintenance = 0
    events_observed = 0
    idempotent_replays = 0
    negative_probes_passed = 0
    derived_alarms_observed = 0
    reconnects = 0

    with _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=obs_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"{base}/telemetry/created", f"{base}/maintenance/created"],
    ) as observer, _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=gw_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"replies/{gw_id}", f"replies/{gw_id}/custom"],
    ) as gw:
        dev_res = _call_and_record(
            gw, ledger, app="device-management", role="lookup",
            topic=f"{base}/device/query", payload={"pageSize": 20},
            expected_statuses=("succeeded",), timeout=timeout,
        )
        devices = [
            d for d in (dev_res.get("values") or [])
            if str(d.get("lifecycleStatus") or "") in ("standby", "running", "maintenance")
        ]
        require_cond(len(devices) > 0, "device-management has no standby/running/maintenance device; seed master data first")
        device_id = extract_id(devices[0]["id"])

        now = datetime.now(timezone.utc) - timedelta(seconds=max(2, cycles) * 2 + 5)

        if mode == "replay":
            # 1. Normal telemetry (MQTT 5.0 custom Response Topic + Correlation Data)
            normal_ts = utc_iso(now)
            normal_corr = f"dm-norm-{run_id}".encode("ascii")
            normal_payload = {
                "device": {"id": device_id},
                "sampledAt": normal_ts,
                "temperature": 42.5,
                "vibration": 1.8,
                "loadPercent": 46.0,
            }
            norm_r = _call_and_record(
                gw, ledger, app="device-management", role="telemetry-normal",
                topic=f"{base}/telemetry/create", payload=normal_payload,
                expected_statuses=("succeeded", "accepted"),
                correlation_data=normal_corr, response_topic=f"replies/{gw_id}/custom",
                timeout=timeout,
            )
            created_telemetry += 1
            ev1 = observer.wait_event(
                lambda m: m.topic == f"{base}/telemetry/created" and str(m.json().get("id")) == str(norm_r.get("id")),
                timeout=min(timeout, 8.0),
            )
            require_cond(ev1 is not None, "did not observe outbound telemetry/created event for normal sample")
            events_observed += 1

            # 2. Threshold spike telemetry -> must return accepted with effectCount >= 1
            spike_ts = utc_iso(now + timedelta(seconds=1))
            spike_corr = f"dm-spike-{run_id}".encode("ascii")
            spike_payload = {
                "device": {"id": device_id},
                "sampledAt": spike_ts,
                "temperature": 96.5,
                "vibration": 9.2,
                "loadPercent": 94.0,
            }
            spike_r = _call_and_record(
                gw, ledger, app="device-management", role="telemetry-spike",
                topic=f"{base}/telemetry/create", payload=spike_payload,
                expected_statuses=("accepted",),
                correlation_data=spike_corr,
                timeout=timeout,
            )
            require_cond(int(spike_r.get("effectCount") or 0) >= 1, f"expected threshold spike effectCount >= 1, got {spike_r}")
            created_telemetry += 1
            ev2 = observer.wait_event(
                lambda m: m.topic == f"{base}/telemetry/created" and str(m.json().get("id")) == str(spike_r.get("id")),
                timeout=min(timeout, 8.0),
            )
            require_cond(ev2 is not None, "did not observe outbound telemetry/created event for spike sample")
            events_observed += 1

            # 3. Idempotent replay (same natural key + same Correlation Data) -> identical id, no duplicate write
            replay_r = _call_and_record(
                gw, ledger, app="device-management", role="telemetry-idempotent-replay",
                topic=f"{base}/telemetry/create", payload=spike_payload,
                expected_statuses=("accepted", "succeeded"),
                correlation_data=spike_corr,
                timeout=timeout,
            )
            require_cond(str(replay_r.get("id")) == str(spike_r.get("id")), f"idempotent replay minted new id: {replay_r} vs {spike_r}")
            idempotent_replays += 1

            # 4. Append-only field maintenance report
            maint_code = f"MT-MQTT-{run_id.upper()}-01"
            maint_payload = {
                "code": maint_code,
                "device": {"id": device_id},
                "kind": "inspection",
                "performedAt": utc_iso(now + timedelta(seconds=2)),
                "technician": "mqtt-field-inspector",
                "summary": "Edge sensor calibration and threshold check",
                "cost": 120.0,
                "notes": "MQTT replay inspection",
            }
            maint_r = _call_and_record(
                gw, ledger, app="device-management", role="maintenance",
                topic=f"{base}/maintenance/create", payload=maint_payload,
                expected_statuses=("succeeded",),
                timeout=timeout,
            )
            created_maintenance += 1
            ev3 = observer.wait_event(
                lambda m: m.topic == f"{base}/maintenance/created" and str(m.json().get("id")) == str(maint_r.get("id")),
                timeout=min(timeout, 8.0),
            )
            require_cond(ev3 is not None, "did not observe outbound maintenance/created event")
            events_observed += 1

            # 5. MQTT 3.1.1 protocol parity check on fixed replies/<clientId>
            with _open_client(
                mqtt_url=mqtt_url,
                namespace=namespace,
                client_id=v311_id,
                api_key=api_key,
                auth_username=auth_user,
                protocol="3.1.1",
                ca_file=ca_file,
                trust_leaf=trust_leaf,
                target_address=target_address,
                timeout=timeout,
                subscriptions=[f"replies/{v311_id}"],
            ) as cli311:
                v311_payload = {
                    "device": {"id": device_id},
                    "sampledAt": utc_iso(now + timedelta(seconds=3)),
                    "temperature": 44.1,
                    "vibration": 2.1,
                    "loadPercent": 51.0,
                }
                v311_r = _call_and_record(
                    cli311, ledger, app="device-management", role="telemetry-v311",
                    topic=f"{base}/telemetry/create", payload=v311_payload,
                    expected_statuses=("succeeded", "accepted"),
                    timeout=timeout,
                )
                created_telemetry += 1
                ev4 = observer.wait_event(
                    lambda m: m.topic == f"{base}/telemetry/created" and str(m.json().get("id")) == str(v311_r.get("id")),
                    timeout=min(timeout, 8.0),
                )
                require_cond(ev4 is not None, "did not observe outbound telemetry/created event for MQTT 3.1.1 sample")
                events_observed += 1

            # 6. Security negative probes (closed capability & ungranted action)
            _call_and_record(
                gw, ledger, app="device-management", role="neg-closed-alarm-create",
                topic=f"{base}/alarm/create",
                payload={"code": f"ALM-FORGE-{run_id}", "device": {"id": device_id}, "severity": "critical", "status": "open", "title": "forged"},
                expected_statuses=("rejected",),
                timeout=timeout,
            )
            negative_probes_passed += 1

            _call_and_record(
                gw, ledger, app="device-management", role="neg-ungranted-device-action",
                topic=f"{base}/device/action/retire",
                payload={"id": device_id, "version": 1},
                expected_statuses=("rejected",),
                timeout=timeout,
            )
            negative_probes_passed += 1

            # 7. Independent derived-alarm readback via MQTT query (poll briefly for async CreateEffect)
            deadline = time.monotonic() + min(timeout, 12.0)
            while True:
                alarms = _call_and_record(
                    gw, ledger, app="device-management", role="readback-alarm",
                    topic=f"{base}/alarm/query", payload={"pageSize": 50},
                    expected_statuses=("succeeded",), timeout=timeout,
                )
                matching = [a for a in (alarms.get("values") or []) if extract_id(a.get("device")) == device_id]
                if matching:
                    derived_alarms_observed = len(matching)
                    break
                if time.monotonic() >= deadline:
                    raise ScenarioAssertionError("expected derived alarms in magicBase after threshold telemetry spike")
                time.sleep(0.5)
        else:
            # live-stream mode: realistic bounded sine wave + periodic threshold spikes
            rng = random.Random(run_id)
            stream_start = time.monotonic()
            stream_deadline = (stream_start + duration_seconds) if (duration_seconds is not None and duration_seconds > 0) else None
            prev_dt: datetime | None = None
            idx = 0
            while True:
                if _ensure_connected(observer):
                    reconnects += 1
                sample_dt = _monotonic_utc_now(prev_dt)
                prev_dt = sample_dt
                is_spike = spike_every > 0 and ((idx + 1) % spike_every == 0)
                temp = round(95.0 + rng.uniform(0.0, 4.0), 2) if is_spike else round(48.0 + 10.0 * math.sin(idx * 0.25) + rng.uniform(-1.5, 1.5), 2)
                vib = round(8.5 + rng.uniform(0.0, 1.5), 2) if is_spike else round(1.5 + rng.uniform(0.0, 1.0), 2)
                load = round(92.0 + rng.uniform(0.0, 5.0), 2) if is_spike else round(45.0 + rng.uniform(-5.0, 10.0), 2)
                res, rec = _call_and_record_resilient(
                    gw, ledger, app="device-management", role=f"stream-cycle-{idx+1}",
                    topic=f"{base}/telemetry/create",
                    payload={"device": {"id": device_id}, "sampledAt": utc_iso(sample_dt), "temperature": temp, "vibration": vib, "loadPercent": load},
                    expected_statuses=("accepted",) if is_spike else ("succeeded", "accepted"),
                    timeout=timeout,
                )
                reconnects += rec
                created_telemetry += 1
                if observer.wait_event(
                    lambda m, rid=str(res.get("id")): m.topic == f"{base}/telemetry/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 6.0),
                ) is not None:
                    events_observed += 1
                if not _sleep_until_next_cycle(
                    stream_start=stream_start,
                    idx=idx,
                    interval_seconds=interval_seconds,
                    cycles=cycles,
                    stream_deadline=stream_deadline,
                ):
                    break
                idx += 1

            _, matching, rec = _query_last_page_or_find(
                gw, ledger, app="device-management", role="readback-alarm",
                topic=f"{base}/alarm/query",
                match_fn=lambda rows: [a for a in rows if extract_id(a.get("device")) == device_id],
                timeout=timeout,
                resilient=True,
            )
            reconnects += rec
            derived_alarms_observed = len(matching)

    return {
        "status": "passed",
        "deviceId": device_id,
        "telemetryCreated": created_telemetry,
        "maintenanceCreated": created_maintenance,
        "outboundEventsObserved": events_observed,
        "idempotentReplaysVerified": idempotent_replays,
        "negativeProbesPassed": negative_probes_passed,
        "derivedAlarmsObserved": derived_alarms_observed,
        "reconnects": reconnects,
    }


def _find_or_open_vmi_order(
    *,
    run_id: str,
    store_id: int,
    warehouse_id: int,
    timeout: float,
    replenishment_client: MQTTClient,
    ledger: LedgerWriter,
) -> int:
    base = "vendor-managed-inventory/vendorManagedInventory"
    orders_res = _call_and_record(
        replenishment_client, ledger, app="vendor-managed-inventory", role="lookup-replenishmentOrder",
        topic=f"{base}/replenishmentOrder/query", payload={"pageSize": 50},
        expected_statuses=("succeeded",), timeout=timeout,
    )
    open_order = next(
        (
            o for o in (orders_res.get("values") or [])
            if extract_id(o.get("storeId")) == store_id
            and str(o.get("status") or "") in ("pending_approval", "approved", "fulfilling")
        ),
        None,
    )
    if open_order is not None:
        return extract_id(open_order["id"])

    created = _call_and_record(
        replenishment_client, ledger, app="vendor-managed-inventory", role="open-replenishmentOrder",
        topic=f"{base}/replenishmentOrder/create",
        payload={
            "orderNo": f"VMI-MQTT-RO-{run_id.upper()}",
            "storeId": {"id": store_id},
            "warehouseId": {"id": warehouse_id},
            "totalCost": 1580.0,
            "totalItems": 20,
            "status": "pending_approval",
        },
        expected_statuses=("succeeded",), timeout=timeout,
    )
    return extract_id(created["id"])


def _run_vmi(
    *,
    mode: str,
    cycles: int,
    interval_seconds: float,
    spike_every: int,
    duration_seconds: float | None = None,
    run_id: str,
    namespace: str,
    mqtt_url: str,
    api_keys: dict[str, str],
    client_ids: dict[str, str] | None = None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    ledger: LedgerWriter,
) -> dict[str, Any]:
    base = "vendor-managed-inventory/vendorManagedInventory"
    inv_key = api_keys["inventory"]
    rep_key = api_keys["replenishment"]
    inv_user = (client_ids or {}).get("inventory")
    rep_user = (client_ids or {}).get("replenishment")

    inv_id = f"vmi-pda-{run_id}"
    rep_id = f"vmi-pos-{run_id}"
    obs_id = f"vmi-board-{run_id}"

    movements_created = 0
    lines_created = 0
    events_observed = 0
    negative_probes_passed = 0
    alerts_observed = 0
    reconnects = 0

    with _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=obs_id,
        api_key=inv_key,
        auth_username=inv_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"{base}/stockMovement/created"],
    ) as inv_observer, _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=inv_id,
        api_key=inv_key,
        auth_username=inv_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"replies/{inv_id}"],
    ) as inv_cli, _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=rep_id,
        api_key=rep_key,
        auth_username=rep_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"replies/{rep_id}", f"{base}/replenishmentLine/created"],
    ) as rep_cli:
        inv_res = _call_and_record(
            inv_cli, ledger, app="vendor-managed-inventory", role="lookup-storeInventory",
            topic=f"{base}/storeInventory/query", payload={"pageSize": 50},
            expected_statuses=("succeeded",), timeout=timeout,
        )
        inv_row = next(
            (g for g in (inv_res.get("values") or []) if str(g.get("status") or "") in ("on_shelf", "low_stock")),
            None,
        )
        require_cond(inv_row is not None, "no active on_shelf/low_stock storeInventory in vendor-managed-inventory; seed master data first")
        inventory_id = extract_id(inv_row["id"])
        store_id = extract_id(inv_row["storeId"])
        warehouse_id = extract_id(inv_row["warehouseId"])
        product_spec_id = extract_id(inv_row["productSpecId"])

        note_res = _call_and_record(
            rep_cli, ledger, app="vendor-managed-inventory", role="lookup-consignmentNote",
            topic=f"{base}/consignmentNote/query", payload={"pageSize": 20},
            expected_statuses=("succeeded",), timeout=timeout,
        )
        note_rows = note_res.get("values") or []
        note_id = extract_id(note_rows[0]["id"]) if note_rows else None

        now = datetime.now(timezone.utc) - timedelta(seconds=max(2, cycles) * 2 + 5)
        open_order_id = _find_or_open_vmi_order(
            run_id=run_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            timeout=timeout,
            replenishment_client=rep_cli,
            ledger=ledger,
        )

        # Replay & live-stream both emit stockMovement + replenishmentLine streams
        stream_start = time.monotonic()
        stream_deadline = (stream_start + duration_seconds) if (mode == "live-stream" and duration_seconds is not None and duration_seconds > 0) else None
        prev_dt: datetime | None = None
        idx = 0
        while True:
            if mode == "live-stream" and _ensure_connected(inv_observer):
                reconnects += 1
            cycle_dt = _monotonic_utc_now(prev_dt) if mode == "live-stream" else (now + timedelta(seconds=idx * 2 + 1))
            prev_dt = cycle_dt
            stamp = utc_iso(cycle_dt)
            # Normal scan line (< 100)
            if mode == "replay" or (spike_every == 0 or (idx + 1) % spike_every != 0):
                mv_norm: dict[str, Any] = {
                    "lineNo": f"VMI-MQTT-MV-{run_id.upper()}-{idx:04d}N",
                    "direction": "in",
                    "storeId": {"id": store_id},
                    "inventoryId": {"id": inventory_id},
                    "productSpecId": {"id": product_spec_id},
                    "quantity": 18,
                    "unitPrice": 68.5,
                    "occurredAt": stamp,
                }
                if note_id is not None:
                    mv_norm["consignmentNoteId"] = {"id": note_id}
                if mode == "live-stream":
                    r_norm, rec = _call_and_record_resilient(
                        inv_cli, ledger, app="vendor-managed-inventory", role="pda-normal-scan",
                        topic=f"{base}/stockMovement/create", payload=mv_norm,
                        expected_statuses=("succeeded", "accepted"), timeout=timeout,
                    )
                    reconnects += rec
                else:
                    r_norm = _call_and_record(
                        inv_cli, ledger, app="vendor-managed-inventory", role="pda-normal-scan",
                        topic=f"{base}/stockMovement/create", payload=mv_norm,
                        expected_statuses=("succeeded", "accepted"), timeout=timeout,
                    )
                movements_created += 1
                if inv_observer.wait_event(
                    lambda m, rid=str(r_norm.get("id")): m.topic == f"{base}/stockMovement/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 8.0),
                ) is not None:
                    events_observed += 1

            # High-quantity movement scan (>= 100 triggers movement-alert CreateEffect)
            if mode == "replay" or (spike_every > 0 and (idx + 1) % spike_every == 0):
                mv_spike: dict[str, Any] = {
                    "lineNo": f"VMI-MQTT-MV-{run_id.upper()}-{idx:04d}H",
                    "direction": "in",
                    "storeId": {"id": store_id},
                    "inventoryId": {"id": inventory_id},
                    "productSpecId": {"id": product_spec_id},
                    "quantity": 160,
                    "unitPrice": 68.5,
                    "occurredAt": stamp,
                }
                if note_id is not None:
                    mv_spike["consignmentNoteId"] = {"id": note_id}
                if mode == "live-stream":
                    r_spike, rec = _call_and_record_resilient(
                        inv_cli, ledger, app="vendor-managed-inventory", role="pda-spike-scan",
                        topic=f"{base}/stockMovement/create", payload=mv_spike,
                        expected_statuses=("accepted",), timeout=timeout,
                    )
                    reconnects += rec
                else:
                    r_spike = _call_and_record(
                        inv_cli, ledger, app="vendor-managed-inventory", role="pda-spike-scan",
                        topic=f"{base}/stockMovement/create", payload=mv_spike,
                        expected_statuses=("accepted",), timeout=timeout,
                    )
                require_cond(int(r_spike.get("effectCount") or 0) >= 1, f"expected vendor-managed-inventory stockMovement alert effectCount >= 1, got {r_spike}")
                movements_created += 1
                ev_spike = inv_observer.wait_event(
                    lambda m, rid=str(r_spike.get("id")): m.topic == f"{base}/stockMovement/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 8.0),
                )
                if mode == "replay":
                    require_cond(ev_spike is not None, "did not observe outbound stockMovement/created event")
                if ev_spike is not None:
                    events_observed += 1

                # High-subtotal replenishmentLine (>= 1000 triggers line-alert CreateEffect)
                line_payload = {
                    "itemCode": f"VMI-MQTT-RL-{run_id.upper()}-{idx:04d}",
                    "orderId": {"id": open_order_id},
                    "storeId": {"id": store_id},
                    "inventoryId": {"id": inventory_id},
                    "quantity": 20,
                    "unitPrice": 79.0,
                    "subtotal": 1580.0,
                    "occurredAt": stamp,
                }
                if mode == "live-stream":
                    r_line, rec = _call_and_record_resilient(
                        rep_cli, ledger, app="vendor-managed-inventory", role="pos-line-create",
                        topic=f"{base}/replenishmentLine/create", payload=line_payload,
                        expected_statuses=("accepted",), timeout=timeout,
                    )
                    reconnects += rec
                else:
                    r_line = _call_and_record(
                        rep_cli, ledger, app="vendor-managed-inventory", role="pos-line-create",
                        topic=f"{base}/replenishmentLine/create", payload=line_payload,
                        expected_statuses=("accepted",), timeout=timeout,
                    )
                require_cond(int(r_line.get("effectCount") or 0) >= 1, f"expected vendor-managed-inventory replenishmentLine alert effectCount >= 1, got {r_line}")
                lines_created += 1
                ev_line = rep_cli.wait_event(
                    lambda m, rid=str(r_line.get("id")): m.topic == f"{base}/replenishmentLine/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 8.0),
                )
                if mode == "replay":
                    require_cond(ev_line is not None, "did not observe outbound replenishmentLine/created event")
                if ev_line is not None:
                    events_observed += 1

            if mode == "replay":
                break
            if not _sleep_until_next_cycle(
                stream_start=stream_start,
                idx=idx,
                interval_seconds=interval_seconds,
                cycles=cycles,
                stream_deadline=stream_deadline,
            ):
                break
            idx += 1

        if mode == "replay":
            _call_and_record(
                inv_cli, ledger, app="vendor-managed-inventory", role="neg-closed-alert-create",
                topic=f"{base}/inventoryAlert/create",
                payload={"alertCode": f"ALT-FORGE-{run_id}", "storeId": {"id": store_id}, "severity": "warning", "status": "open"},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1

        deadline = time.monotonic() + min(timeout, 12.0)
        while True:
            if mode == "live-stream":
                alert_resp, rec = _call_and_record_resilient(
                    inv_cli, ledger, app="vendor-managed-inventory", role="readback-inventoryAlert",
                    topic=f"{base}/inventoryAlert/query", payload={"pageSize": 100},
                    expected_statuses=("succeeded",), timeout=timeout,
                )
                reconnects += rec
            else:
                alert_resp = _call_and_record(
                    inv_cli, ledger, app="vendor-managed-inventory", role="readback-inventoryAlert",
                    topic=f"{base}/inventoryAlert/query", payload={"pageSize": 100},
                    expected_statuses=("succeeded",), timeout=timeout,
                )
            alerts = alert_resp.get("values") or []
            if alerts or mode != "replay":
                alerts_observed = len(alerts)
                break
            if time.monotonic() >= deadline:
                raise ScenarioAssertionError("expected derived inventoryAlert rows in vendor-managed-inventory after MQTT spikes")
            time.sleep(0.5)

    return {
        "status": "passed",
        "storeId": store_id,
        "inventoryId": inventory_id,
        "orderId": open_order_id,
        "stockMovementsCreated": movements_created,
        "replenishmentLinesCreated": lines_created,
        "outboundEventsObserved": events_observed,
        "negativeProbesPassed": negative_probes_passed,
        "derivedAlertsObserved": alerts_observed,
        "reconnects": reconnects,
    }


def _build_booking_intake_from_order(order_row: dict[str, Any], intake_key: str, *, sequence: int = 1) -> dict[str, Any]:
    """Mirror bookingOrder state into a bookingIntake passing CRB writeRules & CreateEffect contracts."""
    status = str(order_row["status"])
    start_dt = _parse_utc_datetime(order_row["startAt"])
    end_dt = _parse_utc_datetime(order_row["endAt"])
    payload: dict[str, Any] = {
        "intakeKey": intake_key,
        "merchantId": {"id": extract_id(order_row["merchantId"])},
        "storeId": {"id": extract_id(order_row["storeId"])},
        "roomId": {"id": extract_id(order_row["roomId"])},
        "orderId": {"id": extract_id(order_row["id"])},
        "allocationRevision": 1,
        "eventSequence": sequence,
        "eventType": "channel_sync",
        "actorSubject": "crb:mqtt-kiosk",
        "reason": "MQTT channel booking intake sync",
        "startAt": utc_iso(start_dt),
        "endAt": utc_iso(end_dt),
        "status": status,
    }
    if status == "pending_confirmation":
        payload["holdUntil"] = (
            _normalize_utc_iso(order_row["holdUntil"])
            if order_row.get("holdUntil") is not None
            else utc_iso(start_dt - timedelta(minutes=15))
        )
    elif status == "pending_expired":
        payload["holdUntil"] = (
            _normalize_utc_iso(order_row["holdUntil"])
            if order_row.get("holdUntil") is not None
            else utc_iso(start_dt - timedelta(minutes=15))
        )
        payload["releasedAt"] = (
            _normalize_utc_iso(order_row["releasedAt"])
            if order_row.get("releasedAt") is not None
            else utc_iso(start_dt - timedelta(minutes=10))
        )
        payload["releaseReason"] = str(order_row.get("releaseReason") or "mqtt-sim-pending-expired")
    elif status in ("completed", "no_show"):
        payload["releasedAt"] = (
            _normalize_utc_iso(order_row["releasedAt"])
            if order_row.get("releasedAt") is not None
            else utc_iso(end_dt)
        )
        payload["releaseReason"] = str(order_row.get("releaseReason") or f"mqtt-sim-{status}")
    elif status in ("merchant_rejected", "customer_canceled", "merchant_canceled"):
        payload["releasedAt"] = (
            _normalize_utc_iso(order_row["releasedAt"])
            if order_row.get("releasedAt") is not None
            else utc_iso(start_dt - timedelta(minutes=5))
        )
        payload["releaseReason"] = str(order_row.get("releaseReason") or f"mqtt-sim-{status}")
    return payload


def _run_chess_room_booking(
    *,
    mode: str,
    cycles: int,
    interval_seconds: float,
    duration_seconds: float | None = None,
    run_id: str,
    namespace: str,
    mqtt_url: str,
    api_keys: dict[str, str],
    client_ids: dict[str, str] | None = None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    ledger: LedgerWriter,
) -> dict[str, Any]:
    api_key = api_keys["primary"]
    auth_user = (client_ids or {}).get("primary")
    base = "chess-room-booking/chessRoomBooking"
    kiosk_id = f"crb-kiosk-{run_id}"
    obs_id = f"crb-board-{run_id}"

    orders_created = 0
    intakes_created = 0
    events_observed = 0
    negative_probes_passed = 0
    derived_occupancies = 0
    derived_events = 0
    reconnects = 0

    with _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=obs_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"{base}/bookingIntake/created"],
    ) as observer, _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=kiosk_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"replies/{kiosk_id}"],
    ) as kiosk:
        orders = _call_and_record(
            kiosk, ledger, app="chess-room-booking", role="lookup-bookingOrder",
            topic=f"{base}/bookingOrder/query", payload={"pageSize": 20},
            expected_statuses=("succeeded",), timeout=timeout,
        ).get("values") or []
        require_cond(len(orders) > 0, "no bookingOrder rows found in chess-room-booking; seed master data first")

        safe_run = re.sub(r"[^A-Za-z0-9_-]", "", run_id) or "SIM"
        stream_start = time.monotonic()
        stream_deadline = (stream_start + duration_seconds) if (mode == "live-stream" and duration_seconds is not None and duration_seconds > 0) else None
        prev_dt: datetime | None = None
        last_intake_key = ""
        last_order_id = 0
        created_order_ids: set[int] = set()
        created_intake_keys: set[str] = set()
        base_start = datetime.now(timezone.utc) + timedelta(hours=24)
        idx = 0
        while True:
            if mode == "live-stream" and _ensure_connected(observer):
                reconnects += 1
            tpl = orders[idx % len(orders)]
            merchant_id = extract_id(tpl["merchantId"])
            store_id = extract_id(tpl["storeId"])
            room_id = extract_id(tpl["roomId"])
            customer_id = extract_id(tpl["customerId"])
            stamp_dt = _monotonic_utc_now(prev_dt)
            prev_dt = stamp_dt
            slot_start = utc_iso(base_start + timedelta(hours=idx * 2))
            slot_end = utc_iso(base_start + timedelta(hours=idx * 2, minutes=45))
            order_payload = {
                "orderNo": f"MQTT-{safe_run}-O{idx+1}",
                "merchantId": {"id": merchant_id},
                "storeId": {"id": store_id},
                "roomId": {"id": room_id},
                "customerId": {"id": customer_id},
                "customerSubject": str(tpl.get("customerSubject") or "fixture:customer:U1"),
                "startAt": slot_start,
                "endAt": slot_end,
                "guestCount": int(tpl.get("guestCount") or 4),
                "durationMinutes": 45,
                "estimatedAmount": int(tpl.get("estimatedAmount") or 180),
                "status": "pending_confirmation",
                "resourceSnapshot": tpl.get("resourceSnapshot") or json.dumps({"fixture": True}),
                "ruleSnapshot": tpl.get("ruleSnapshot") or json.dumps({"ruleVersion": 1, "fixtureOnly": True}),
                "referencePriceSnapshot": tpl.get("referencePriceSnapshot") or json.dumps({"description": "仅展示", "notPaymentEvidence": True}, ensure_ascii=False),
            }
            if mode == "live-stream":
                order_res, rec = _call_and_record_resilient(
                    kiosk, ledger, app="chess-room-booking", role=f"bookingOrder-create-{idx+1}",
                    topic=f"{base}/bookingOrder/create", payload=order_payload,
                    expected_statuses=("succeeded", "accepted"), timeout=timeout,
                )
                reconnects += rec
            else:
                order_res = _call_and_record(
                    kiosk, ledger, app="chess-room-booking", role=f"bookingOrder-create-{idx+1}",
                    topic=f"{base}/bookingOrder/create", payload=order_payload,
                    expected_statuses=("succeeded", "accepted"), timeout=timeout,
                )
            created_order_id = extract_id(order_res.get("id"))
            orders_created += 1
            last_order_id = created_order_id
            created_order_ids.add(created_order_id)

            order_row = {
                "id": created_order_id,
                "merchantId": {"id": merchant_id},
                "storeId": {"id": store_id},
                "roomId": {"id": room_id},
                "startAt": slot_start,
                "endAt": slot_end,
                "status": "pending_confirmation",
            }
            intake_key = f"FIXTURE-INTAKE-MQTT{safe_run}-C{idx+1}"
            last_intake_key = intake_key
            created_intake_keys.add(intake_key)
            payload = _build_booking_intake_from_order(order_row, intake_key, sequence=idx + 1)
            if mode == "live-stream":
                res, rec = _call_and_record_resilient(
                    kiosk, ledger, app="chess-room-booking", role=f"bookingIntake-create-{idx+1}",
                    topic=f"{base}/bookingIntake/create", payload=payload,
                    expected_statuses=("accepted",), timeout=timeout,
                )
                reconnects += rec
            else:
                res = _call_and_record(
                    kiosk, ledger, app="chess-room-booking", role=f"bookingIntake-create-{idx+1}",
                    topic=f"{base}/bookingIntake/create", payload=payload,
                    expected_statuses=("accepted",), timeout=timeout,
                )
            require_cond(int(res.get("effectCount") or 0) == 2, f"expected bookingIntake dual CreateEffect count=2, got {res}")
            intakes_created += 1
            ev = observer.wait_event(
                lambda m, rid=str(res.get("id")): m.topic == f"{base}/bookingIntake/created" and str(m.json().get("id")) == rid,
                timeout=min(timeout, 8.0),
            )
            if mode == "replay":
                require_cond(ev is not None, "did not observe outbound bookingIntake/created event")
            if ev is not None:
                events_observed += 1
            if mode == "replay":
                break
            if not _sleep_until_next_cycle(
                stream_start=stream_start,
                idx=idx,
                interval_seconds=interval_seconds,
                cycles=cycles,
                stream_deadline=stream_deadline,
            ):
                break
            idx += 1

        if mode == "replay":
            _call_and_record(
                kiosk, ledger, app="chess-room-booking", role="neg-closed-occupancy-create",
                topic=f"{base}/roomOccupancy/create",
                payload={"occupancyKey": f"OCC-FORGE-{run_id}"},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1

        # Independent readback of dual derived targets via MQTT query
        target_order_ids = created_order_ids if mode == "live-stream" else {last_order_id}
        target_intake_keys = created_intake_keys if mode == "live-stream" else {last_intake_key}
        evt_filters = {"operationId": last_intake_key} if mode == "replay" else None
        deadline = time.monotonic() + max(timeout, 25.0)
        while True:
            evts, evt_matched, rec2 = _query_last_page_or_find(
                kiosk, ledger, app="chess-room-booking", role="readback-orderEvent",
                topic=f"{base}/orderEvent/query",
                match_fn=lambda rows: [
                    e for e in rows
                    if e.get("orderId") is not None
                    and extract_id(e.get("orderId")) in target_order_ids
                    and (e.get("operationId") in target_intake_keys or e.get("intakeKey") in target_intake_keys)
                ],
                timeout=timeout,
                resilient=(mode == "live-stream"),
                query_filters=evt_filters,
            )
            occs, occ_matched, rec1 = _query_last_page_or_find(
                kiosk, ledger, app="chess-room-booking", role="readback-roomOccupancy",
                topic=f"{base}/roomOccupancy/query",
                match_fn=lambda rows: [
                    o for o in rows
                    if o.get("orderId") is not None
                    and extract_id(o.get("orderId")) in target_order_ids
                    and str(o.get("intakeKey") or "").startswith(("CRB-I-", "OCC-", "FIXTURE-INTAKE-"))
                ],
                timeout=timeout,
                resilient=(mode == "live-stream"),
            )
            reconnects += rec1 + rec2
            derived_occupancies = len(occ_matched)
            derived_events = len(evt_matched)
            if derived_occupancies >= 1 and derived_events >= 1:
                break
            if time.monotonic() >= deadline:
                raise ScenarioAssertionError(
                    f"expected derived roomOccupancy & orderEvent for orderId={last_order_id} intakeKey={last_intake_key}, "
                    f"got occs={len(occs)} evts={len(evts)}"
                )
            time.sleep(0.5)

    return {
        "status": "passed",
        "bookingOrdersCreated": orders_created,
        "bookingIntakesCreated": intakes_created,
        "outboundEventsObserved": events_observed,
        "negativeProbesPassed": negative_probes_passed,
        "derivedOccupanciesMatched": derived_occupancies,
        "derivedOrderEventsMatched": derived_events,
        "reconnects": reconnects,
    }


def _run_member_loyalty(
    *,
    mode: str,
    cycles: int,
    interval_seconds: float,
    spike_every: int,
    duration_seconds: float | None = None,
    run_id: str,
    namespace: str,
    mqtt_url: str,
    api_keys: dict[str, str],
    client_ids: dict[str, str] | None = None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    ledger: LedgerWriter,
) -> dict[str, Any]:
    api_key = api_keys["primary"]
    auth_user = (client_ids or {}).get("primary")
    base = "member-loyalty/memberLoyalty"
    pos_id = f"ml-pos-{run_id}"
    obs_id = f"ml-board-{run_id}"

    syncs_created = 0
    events_observed = 0
    negative_probes_passed = 0
    rewards_observed = 0
    reconnects = 0

    with _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=obs_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"{base}/loyaltyOrderSync/created"],
    ) as observer, _open_client(
        mqtt_url=mqtt_url,
        namespace=namespace,
        client_id=pos_id,
        api_key=api_key,
        auth_username=auth_user,
        protocol="5.0",
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        target_address=target_address,
        timeout=timeout,
        subscriptions=[f"replies/{pos_id}"],
    ) as pos_cli:
        members = _call_and_record(
            pos_cli, ledger, app="member-loyalty", role="lookup-member",
            topic=f"{base}/member/query", payload={"pageSize": 20},
            expected_statuses=("succeeded",), timeout=timeout,
        ).get("values") or []
        member_row = next((m for m in members if str(m.get("status") or "active") == "active"), None)
        require_cond(member_row is not None, "no active member in member-loyalty; seed master data first")
        member_id = extract_id(member_row["id"])

        policies = _call_and_record(
            pos_cli, ledger, app="member-loyalty", role="lookup-rewardPolicy",
            topic=f"{base}/rewardPolicy/query", payload={"pageSize": 20},
            expected_statuses=("succeeded",), timeout=timeout,
        ).get("values") or []
        policy_row = next((p for p in policies if str(p.get("status") or "active") == "active"), None)
        require_cond(policy_row is not None, "no active rewardPolicy in member-loyalty; seed master data first")
        policy_id = extract_id(policy_row["id"])

        now = datetime.now(timezone.utc) - timedelta(seconds=max(2, cycles) * 2 + 5)
        stream_start = time.monotonic()
        stream_deadline = (stream_start + duration_seconds) if (mode == "live-stream" and duration_seconds is not None and duration_seconds > 0) else None
        prev_dt: datetime | None = None
        idx = 0
        while True:
            if mode == "live-stream" and _ensure_connected(observer):
                reconnects += 1
            cycle_dt = _monotonic_utc_now(prev_dt) if mode == "live-stream" else (now + timedelta(seconds=idx * 2 + 1))
            prev_dt = cycle_dt
            stamp = utc_iso(cycle_dt)

            if mode == "replay" or (spike_every == 0 or (idx + 1) % spike_every != 0):
                norm_payload = {
                    "syncNo": f"ML-MQTT-SY-{run_id.upper()}-{idx:04d}N",
                    "externalStoreCode": "VMI-ST-MQTT-01",
                    "externalOrderNo": f"VMI-MQTT-RO-{run_id.upper()}-{idx:04d}N",
                    "memberId": {"id": member_id},
                    "policyId": {"id": policy_id},
                    "orderAmount": 80.0,
                    "occurredAt": stamp,
                }
                r_norm = _call_and_record(
                    pos_cli, ledger, app="member-loyalty", role="sync-below-threshold",
                    topic=f"{base}/loyaltyOrderSync/create", payload=norm_payload,
                    expected_statuses=("succeeded", "accepted"), timeout=timeout,
                )
                syncs_created += 1
                if observer.wait_event(
                    lambda m, rid=str(r_norm.get("id")): m.topic == f"{base}/loyaltyOrderSync/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 8.0),
                ) is not None:
                    events_observed += 1

            if mode == "replay" or (spike_every > 0 and (idx + 1) % spike_every == 0):
                high_payload = {
                    "syncNo": f"ML-MQTT-SY-{run_id.upper()}-{idx:04d}H",
                    "externalStoreCode": "VMI-ST-MQTT-01",
                    "externalOrderNo": f"VMI-MQTT-RO-{run_id.upper()}-{idx:04d}H",
                    "memberId": {"id": member_id},
                    "policyId": {"id": policy_id},
                    "orderAmount": 1280.0,
                    "occurredAt": stamp,
                }
                r_high = _call_and_record(
                    pos_cli, ledger, app="member-loyalty", role="sync-reward-trigger",
                    topic=f"{base}/loyaltyOrderSync/create", payload=high_payload,
                    expected_statuses=("accepted",), timeout=timeout,
                )
                require_cond(int(r_high.get("effectCount") or 0) >= 1, f"expected loyaltyOrderSync effectCount >= 1, got {r_high}")
                syncs_created += 1
                ev_high = observer.wait_event(
                    lambda m, rid=str(r_high.get("id")): m.topic == f"{base}/loyaltyOrderSync/created" and str(m.json().get("id")) == rid,
                    timeout=min(timeout, 8.0),
                )
                if mode == "replay":
                    require_cond(ev_high is not None, "did not observe outbound loyaltyOrderSync/created event")
                if ev_high is not None:
                    events_observed += 1

            if mode == "replay":
                break
            if not _sleep_until_next_cycle(
                stream_start=stream_start,
                idx=idx,
                interval_seconds=interval_seconds,
                cycles=cycles,
                stream_deadline=stream_deadline,
            ):
                break
            idx += 1

        if mode == "replay":
            _call_and_record(
                pos_cli, ledger, app="member-loyalty", role="neg-closed-reward-create",
                topic=f"{base}/creditReward/create",
                payload={"rewardCode": f"RW-FORGE-{run_id}", "memberId": {"id": member_id}, "policyId": {"id": policy_id}, "rewardPoints": 100.0},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1

        rewards_res = _call_and_record(
            pos_cli, ledger, app="member-loyalty", role="readback-creditReward",
            topic=f"{base}/creditReward/query", payload={"pageSize": 100},
            expected_statuses=("succeeded",), timeout=timeout,
        )
        rewards = rewards_res.get("values") or []
        if mode == "replay":
            require_cond(len(rewards) >= 1, "expected derived creditReward rows after loyaltyOrderSync")
        rewards_observed = len(rewards)

    return {
        "status": "passed",
        "memberId": member_id,
        "policyId": policy_id,
        "orderSyncsCreated": syncs_created,
        "outboundEventsObserved": events_observed,
        "negativeProbesPassed": negative_probes_passed,
        "derivedRewardsObserved": rewards_observed,
        "reconnects": reconnects,
    }


def run_scenarios(
    *,
    apps: list[str],
    mode: str,
    cycles: int,
    interval_seconds: float,
    spike_every: int,
    namespace: str,
    mqtt_url: str,
    api_keys_by_app: dict[str, dict[str, str]],
    client_ids_by_app: dict[str, dict[str, str]] | None = None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    timeout: float,
    output_dir: Path | None,
    run_id: str | None = None,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Execute replay or live-stream MQTT scenarios across selected apps and write report artifacts."""
    rid = run_id or (datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3))
    ledger_path = (output_dir / "ledger.jsonl") if output_dir is not None else None
    ledger = LedgerWriter(ledger_path)

    def _run_one(app: str) -> dict[str, Any]:
        keys = api_keys_by_app[app]
        cids = (client_ids_by_app or {}).get(app)
        if app == "device-management":
            return _run_device_management(
                mode=mode, cycles=cycles, interval_seconds=interval_seconds, spike_every=spike_every,
                duration_seconds=duration_seconds, run_id=rid, namespace=namespace, mqtt_url=mqtt_url,
                api_keys=keys, client_ids=cids, ca_file=ca_file, trust_leaf=trust_leaf, target_address=target_address,
                timeout=timeout, ledger=ledger,
            )
        if app == "vendor-managed-inventory":
            return _run_vmi(
                mode=mode, cycles=cycles, interval_seconds=interval_seconds, spike_every=spike_every,
                duration_seconds=duration_seconds, run_id=rid, namespace=namespace, mqtt_url=mqtt_url,
                api_keys=keys, client_ids=cids, ca_file=ca_file, trust_leaf=trust_leaf, target_address=target_address,
                timeout=timeout, ledger=ledger,
            )
        if app == "chess-room-booking":
            return _run_chess_room_booking(
                mode=mode, cycles=cycles, interval_seconds=interval_seconds,
                duration_seconds=duration_seconds, run_id=rid, namespace=namespace, mqtt_url=mqtt_url,
                api_keys=keys, client_ids=cids, ca_file=ca_file, trust_leaf=trust_leaf, target_address=target_address,
                timeout=timeout, ledger=ledger,
            )
        if app == "member-loyalty":
            return _run_member_loyalty(
                mode=mode, cycles=cycles, interval_seconds=interval_seconds, spike_every=spike_every,
                duration_seconds=duration_seconds, run_id=rid, namespace=namespace, mqtt_url=mqtt_url,
                api_keys=keys, client_ids=cids, ca_file=ca_file, trust_leaf=trust_leaf, target_address=target_address,
                timeout=timeout, ledger=ledger,
            )
        raise ScenarioAssertionError(f"unsupported app: {app}")

    results: dict[str, Any] = {}
    if mode == "live-stream" and len(apps) > 1:
        with ThreadPoolExecutor(max_workers=len(apps)) as pool:
            futs = {app: pool.submit(_run_one, app) for app in apps}
            for app in apps:
                results[app] = futs[app].result()
    else:
        for app in apps:
            results[app] = _run_one(app)

    summary = {
        "schemaVersion": "magic.mqtt-business-simulator-report/v1",
        "runId": rid,
        "mode": mode,
        "namespace": namespace,
        "mqttUrl": mqtt_url,
        "apps": results,
        "passed": all(v.get("status") == "passed" for v in results.values()),
    }
    if duration_seconds is not None and duration_seconds > 0:
        summary["durationSeconds"] = duration_seconds
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary
