#!/usr/bin/env python3
"""Shared MQTT 3.1.1 / 5.0 business simulation runtime, planner, control-plane bootstrap, and CLI."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_registry import (
    MQTT_APP_ORDER as APP_ORDER,
    all_mqtt_specs,
    load_mqtt_scenario_module,
    parse_apps as _registry_parse_apps,
)
from common.mqtt_transport import MQTTClient, MQTTError, read_secret_0600

MQTT_APP_SPECS: dict[str, dict[str, Any]] = all_mqtt_specs()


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
        plan_apps[app] = {
            "serviceKeys": list(spec["serviceKeys"]),
            "suitableEntities": dict(spec["suitableData"]),
            "inboundTopics": [f"{base}/{t}" for t in spec["inboundTopics"]],
            "outboundEvents": [f"{base}/{t}" for t in spec["outboundEvents"]],
            "negativeProbes": [f"{base}/{t}" for t in spec["negativeProbes"]],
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
                    f"missing ApiKey secret file for {app} ({role}): {path}; run manage_apps.py deploy first"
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
        services_map = app_portal.get("services") if isinstance(app_portal.get("services"), dict) else {}
        role_to_svc = spec.get("roleToServiceKey") or {}
        for role in spec["defaultKeyFiles"]:
            override_key = f"{app}.{role}"
            cid = str(overrides.get(override_key) or overrides.get(app) or "").strip()
            if not cid:
                if role_to_svc and services_map:
                    svc_key = role_to_svc.get(role, role)
                    svc_meta = services_map.get(svc_key) if isinstance(services_map.get(svc_key), dict) else {}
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
        mod = load_mqtt_scenario_module(app)
        kwargs: dict[str, Any] = dict(
            mode=mode,
            cycles=cycles,
            interval_seconds=interval_seconds,
            spike_every=spike_every,
            duration_seconds=duration_seconds,
            run_id=rid,
            namespace=namespace,
            mqtt_url=mqtt_url,
            api_keys=keys,
            client_ids=cids,
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            target_address=target_address,
            timeout=timeout,
            ledger=ledger,
        )
        return mod.run_mqtt_scenario(**kwargs)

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


def parse_apps(raw: str) -> list[str]:
    try:
        return _registry_parse_apps(raw, order=APP_ORDER)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def parse_api_key_overrides(items: list[str]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit(f"invalid --api-key-map entry {item!r}; expected <app>[.<role>]=<path>")
        key, val = item.split("=", 1)
        out[key.strip()] = Path(val.strip()).expanduser()
    return out


def parse_client_id_overrides(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit(f"invalid --client-id-map entry {item!r}; expected <app>[.<role>]=<clientId>")
        key, val = item.split("=", 1)
        out[key.strip()] = val.strip()
    return out


def bootstrap_mqtt_control_plane(
    *,
    base_url: str,
    namespace: str,
    mqtt_host: str,
    admin_account: str,
    admin_password_file: Path | None,
    ca_file: Path | None,
    trust_leaf: bool,
    target_address: str | None,
    apps: list[str],
    timeout: float,
) -> dict[str, Any]:
    """Configure tenant DataHub mqttHost and enable/publish MQTT channels on target app services."""
    import common.deploy_runtime as bsa

    if not mqtt_host.startswith(f"{namespace}."):
        raise MQTTError(f"--mqtt-host {mqtt_host!r} must begin with '{namespace}.'")

    admin_pw = read_secret_0600(admin_password_file, env_name="MAGIC_ADMIN_PASSWORD", label="admin password")
    ssl_ctx = bsa.make_ssl_context(ca_file, trust_leaf=trust_leaf)
    session = bsa.HttpSession(base_url, ssl_ctx, target_address=target_address, use_cookies=True, timeout=int(timeout))
    bsa.authenticate_bff_session(session, namespace=namespace, account=admin_account, password=admin_pw)

    # 1. Configure tenant DataHub binding mqttHost + protocols ["3.1.1", "5.0"]
    instances = session.proxy_json("GET", "/api/v1/web/proxy/panel/operations/runtime-placements/instances/").get("values") or []
    dh_inst = next((r for r in instances if r.get("kind") == "datahub" and r.get("status") == "registered"), None)
    if dh_inst is None:
        raise MQTTError("no registered DataHub runtime instance found in Panel")

    bindings = session.proxy_json("GET", "/api/v1/web/proxy/panel/operations/runtime-placements/datahub-bindings/").get("values") or []
    existing_binding = next((b for b in bindings if b.get("namespace") == namespace), None)
    bind_payload: dict[str, Any] = {
        "namespace": namespace,
        "datahubInstanceId": dh_inst["id"],
        "mqttHost": mqtt_host,
        "mqttProtocols": ["3.1.1", "5.0"],
    }
    if existing_binding is not None:
        bind_payload["expectedVersion"] = int(existing_binding["version"])

    needs_bind_update = (
        existing_binding is None
        or existing_binding.get("status") != "active"
        or existing_binding.get("mqttHost") != mqtt_host
        or set(existing_binding.get("mqttProtocols") or []) != {"3.1.1", "5.0"}
    )
    if needs_bind_update:
        binding_res = session.proxy_json(
            "POST",
            "/api/v1/web/proxy/panel/operations/runtime-placements/datahub-bindings/",
            payload=bind_payload,
        ).get("value") or {}
        binding_action = "updated"
    else:
        binding_res = existing_binding
        binding_action = "unchanged"

    # 2. Enable options.mqtt = {enabled: true, eventsEnabled: true} on target services & republish
    desired_service_keys: set[str] = set()
    for app in apps:
        desired_service_keys.update(MQTT_APP_SPECS[app]["serviceKeys"])

    services = bsa._list_all_pages(session, "/api/v1/web/proxy/panel/hub/services/")
    pubs = bsa._list_all_pages(session, "/api/v1/web/proxy/panel/hub/publications/")
    pub_by_service_id = {int((p.get("service") or {}).get("id") or 0): p for p in pubs}

    updated_services: list[dict[str, Any]] = []
    for svc in services:
        s_key = str(svc.get("key") or "")
        if s_key not in desired_service_keys:
            continue
        svc_id = int(svc["id"])
        raw_opts = str(svc.get("options") or "{}")
        opts = json.loads(raw_opts) if raw_opts.strip() else {}
        cur_mqtt = opts.get("mqtt") if isinstance(opts.get("mqtt"), dict) else {}
        pub_mqtt = opts.get("publishedMqtt") if isinstance(opts.get("publishedMqtt"), dict) else {}
        service_updated = False
        if not (cur_mqtt.get("enabled") is True and cur_mqtt.get("eventsEnabled") is True):
            opts["mqtt"] = {"enabled": True, "eventsEnabled": True}
            updated_doc = session.proxy_json(
                "PUT",
                f"/api/v1/web/proxy/panel/hub/services/{svc_id}",
                payload={
                    "expectedServiceVersion": int(svc["updateTime"]),
                    "options": json.dumps(opts, ensure_ascii=False, indent=2),
                },
            )
            svc = updated_doc.get("value") or svc
            raw_opts = str(svc.get("options") or "{}")
            opts = json.loads(raw_opts) if raw_opts.strip() else {}
            pub_mqtt = opts.get("publishedMqtt") if isinstance(opts.get("publishedMqtt"), dict) else {}
            service_updated = True

        pub = pub_by_service_id.get(svc_id)
        republished = False
        if pub is not None and not (pub_mqtt.get("enabled") is True and pub_mqtt.get("eventsEnabled") is True):
            session.proxy_json(
                "PUT",
                f"/api/v1/web/proxy/panel/hub/publication/publish/{int(pub['id'])}",
                payload={},
            )
            republished = True
        updated_services.append({
            "serviceId": svc_id,
            "serviceKey": s_key,
            "serviceUpdated": service_updated,
            "republished": republished,
        })

    return {
        "command": "bootstrap-mqtt",
        "namespace": namespace,
        "mqttHost": mqtt_host,
        "bindingAction": binding_action,
        "bindingStatus": binding_res.get("status"),
        "services": updated_services,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standard MQTT 3.1.1 / 5.0 business data simulator for device-management, vendor-managed-inventory, chess-room-booking, and member-loyalty.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("plan", "bootstrap-mqtt", "replay", "live-stream"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--apps", default=",".join(APP_ORDER), help="Comma-separated simulated app keys")
        p.add_argument("--namespace", default="panel", help="Target platform namespace (default: panel)")
        p.add_argument("--mqtt-url", default=None, help="MQTT URL (default: wss://<namespace>.local.vpc/mqtt)")
        p.add_argument("--ca-file", type=Path, default=None, help="TLS CA certificate file")
        p.add_argument("--trust-leaf", action="store_true", help="Allow partial chain leaf trust when using --ca-file")
        p.add_argument("--target-address", default=None, help="Optional IP/host override preserving Host & TLS SNI")
        p.add_argument("--state-dir", type=Path, default=Path.home() / ".local/state/magic-sim", help="bootstrap_simulated_apps state dir (default: ~/.local/state/magic-sim)")
        p.add_argument("--api-key-map", action="append", default=[], help="Override ApiKey path: <app>[.<role>]=<path>")
        p.add_argument("--client-id-map", action="append", default=[], help="Override subscription clientId: <app>[.<role>]=<clientId>")
        p.add_argument("--timeout", type=float, default=15.0, help="Per-operation timeout in seconds")
        p.add_argument("--dry-run", action="store_true", help="Print planned workflow without network connections")
        if cmd_name in ("plan", "live-stream"):
            p.add_argument("--cycles", type=int, default=3, help="Number of cycles in live-stream mode (default: 3)")
            p.add_argument("--duration-seconds", type=float, default=None, help="Wall-clock duration in seconds for live-stream mode (overrides --cycles when > 0)")
            p.add_argument("--interval-seconds", type=float, default=1.0, help="Delay between live-stream cycles")
            p.add_argument("--spike-every", type=int, default=2, help="Emit threshold-breach spike every K cycles")
        if cmd_name == "bootstrap-mqtt":
            p.add_argument("--base-url", required=True, help="Panel https://panel.<domain> base URL")
            p.add_argument("--mqtt-host", default=None, help="Tenant MQTT WSS host (default: <namespace>.local.vpc)")
            p.add_argument("--admin-account", default="platform-admin", help="Panel admin username")
            p.add_argument("--admin-password-file", type=Path, required=True, help="0600 file containing admin password")
        if cmd_name in ("replay", "live-stream"):
            p.add_argument("--output-dir", type=Path, default=None, help="Directory for summary.json and ledger.jsonl reports")
            p.add_argument("--run-id", default=None, help="Optional explicit run identifier")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apps = parse_apps(args.apps)
    mqtt_url = args.mqtt_url or f"wss://{args.namespace}.local.vpc/mqtt"

    if args.command == "plan" or args.dry_run:
        mode = "live-stream" if args.command == "live-stream" else "replay"
        cycles = getattr(args, "cycles", 1)
        plan = build_offline_plan(
            apps=apps,
            mode=mode,
            cycles=cycles,
            namespace=args.namespace,
            mqtt_url=mqtt_url,
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bootstrap-mqtt":
        mqtt_host = args.mqtt_host or f"{args.namespace}.local.vpc"
        out = bootstrap_mqtt_control_plane(
            base_url=args.base_url,
            namespace=args.namespace,
            mqtt_host=mqtt_host,
            admin_account=args.admin_account,
            admin_password_file=args.admin_password_file,
            ca_file=args.ca_file,
            trust_leaf=args.trust_leaf,
            target_address=args.target_address,
            apps=apps,
            timeout=args.timeout,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    state_dir = args.state_dir.expanduser()
    api_key_overrides = parse_api_key_overrides(args.api_key_map)
    api_keys_by_app = resolve_app_api_keys(
        apps=apps,
        state_dir=state_dir,
        api_key_overrides=api_key_overrides,
    )
    client_id_overrides = parse_client_id_overrides(args.client_id_map)
    client_ids_by_app = resolve_app_client_ids(
        apps=apps,
        state_dir=state_dir,
        client_id_overrides=client_id_overrides,
    )
    for app in apps:
        app_cids = client_ids_by_app.get(app) or {}
        missing_roles = [role for role in MQTT_APP_SPECS[app]["defaultKeyFiles"] if not app_cids.get(role)]
        if missing_roles:
            raise SystemExit(
                f"missing subscription clientId for {', '.join(f'{app}.{r}' for r in missing_roles)}; "
                "ensure bootstrap-summary.json exists or pass --client-id-map <app>[.<role>]=<clientId>"
            )
    run_id = args.run_id or (datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3))
    output_dir = args.output_dir
    if output_dir is None:
        output_dir = APPLICATIONS_ROOT.parent / "reports" / "applications" / f"mqtt-sim-{args.command}-{run_id}"
    cycles = getattr(args, "cycles", 1)
    duration_seconds = getattr(args, "duration_seconds", None)
    interval_seconds = getattr(args, "interval_seconds", 1.0)
    spike_every = getattr(args, "spike_every", 2)

    summary = run_scenarios(
        apps=apps,
        mode=args.command,
        cycles=cycles,
        duration_seconds=duration_seconds,
        interval_seconds=interval_seconds,
        spike_every=spike_every,
        namespace=args.namespace,
        mqtt_url=mqtt_url,
        api_keys_by_app=api_keys_by_app,
        client_ids_by_app=client_ids_by_app,
        ca_file=args.ca_file,
        trust_leaf=args.trust_leaf,
        target_address=args.target_address,
        timeout=args.timeout,
        output_dir=output_dir,
        run_id=run_id,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())

