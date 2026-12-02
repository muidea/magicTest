#!/usr/bin/env python3
"""Standard MQTT 3.1.1 / 5.0 business data simulator CLI for simulated apps."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sys
from typing import Any

MQTT_SIM_DIR = Path(__file__).resolve().parent
APPLICATIONS_DIR = MQTT_SIM_DIR.parent
LIVE_E2E_DIR = APPLICATIONS_DIR / "live_e2e"
MAGICTEST_ROOT = APPLICATIONS_DIR.parent
for entry in (MQTT_SIM_DIR, APPLICATIONS_DIR, LIVE_E2E_DIR):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from scenarios import (
    APP_ORDER,
    MQTT_APP_SPECS,
    build_offline_plan,
    resolve_app_api_keys,
    resolve_app_client_ids,
    run_scenarios,
)
from transport import MQTTError, read_secret_0600


def parse_apps(raw: str) -> list[str]:
    selected = [item.strip() for item in raw.split(",") if item.strip()]
    if not selected:
        raise SystemExit("--apps must select at least one simulated application")
    unknown = [item for item in selected if item not in MQTT_APP_SPECS]
    if unknown:
        raise SystemExit(f"unknown simulated application(s): {', '.join(unknown)}; valid: {', '.join(APP_ORDER)}")
    return selected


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
    import bootstrap_simulated_apps as bsa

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
    run_id = args.run_id or (datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3))
    output_dir = args.output_dir
    if output_dir is None:
        output_dir = MAGICTEST_ROOT / "reports" / "applications" / f"mqtt-sim-{args.command}-{run_id}"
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
