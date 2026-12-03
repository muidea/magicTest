#!/usr/bin/env python3
"""MQTT business simulation scenario for vendor-managed-inventory."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import random
import re
import secrets
import time
from typing import Any
from pathlib import Path

from common.mqtt_runtime import (
    LedgerWriter,
    ScenarioAssertionError,
    _call_and_record,
    _call_and_record_resilient,
    _ensure_connected,
    _monotonic_utc_now,
    _normalize_utc_iso,
    _open_client,
    _parse_utc_datetime,
    _query_last_page_or_find,
    _sleep_until_next_cycle,
    extract_id,
    require_cond,
    utc_iso,
)
from common.mqtt_transport import MQTTClient, MQTTError


def _find_or_open_vmi_order(
    *,
    run_id: str,
    store_id: int,
    warehouse_id: int,
    timeout: float,
    replenishment_client: MQTTClient,
    ledger: LedgerWriter,
) -> int:
    base = "vendor-managed-inventory/inventory"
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


def run_mqtt_scenario(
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
    base = "vendor-managed-inventory/inventory"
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
    matched_source_alerts = 0
    protocol_311_parity = False
    reconnects = 0
    spike_line_no = ""
    spike_item_code = ""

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
                spike_line_no = f"VMI-MQTT-MV-{run_id.upper()}-{idx:04d}H"
                mv_spike: dict[str, Any] = {
                    "lineNo": spike_line_no,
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
                spike_item_code = f"VMI-MQTT-RL-{run_id.upper()}-{idx:04d}"
                line_payload = {
                    "itemCode": spike_item_code,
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
            if mode == "replay":
                mv_matched = [
                    a for a in alerts
                    if spike_line_no and spike_line_no in str(a.get("alertCode") or "")
                ]
                rl_matched = [
                    a for a in alerts
                    if spike_item_code and spike_item_code in str(a.get("alertCode") or "")
                ]
                if mv_matched and rl_matched:
                    for alert_row in (*mv_matched, *rl_matched):
                        require_cond(str(alert_row.get("severity") or "") in ("info", "warning", "critical"), f"invalid VMI alert severity: {alert_row}")
                        require_cond(str(alert_row.get("status") or "") == "open", f"expected newly derived VMI alert status=open: {alert_row}")
                        if alert_row.get("storeId") is not None:
                            require_cond(extract_id(alert_row.get("storeId")) == store_id, f"mismatched storeId on VMI alert: {alert_row}")
                        if alert_row.get("inventoryId") is not None:
                            require_cond(extract_id(alert_row.get("inventoryId")) == inventory_id, f"mismatched inventoryId on VMI alert: {alert_row}")
                    alerts_observed = len(alerts)
                    matched_source_alerts = len(mv_matched) + len(rl_matched)
                    break
            elif alerts:
                alerts_observed = len(alerts)
                break
            elif mode != "replay":
                break
            if time.monotonic() >= deadline:
                raise ScenarioAssertionError("expected dual-source derived inventoryAlert rows (movement + replenishmentLine) in vendor-managed-inventory after MQTT spikes")
            time.sleep(0.5)

        p311_id = f"vmi-p311-{run_id}"
        with _open_client(
            mqtt_url=mqtt_url,
            namespace=namespace,
            client_id=p311_id,
            api_key=inv_key,
            auth_username=inv_user,
            protocol="3.1.1",
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            target_address=target_address,
            timeout=timeout,
            subscriptions=[f"replies/{p311_id}"],
        ) as cli_311:
            _call_and_record(
                cli_311, ledger, app="vendor-managed-inventory", role="parity-311-storeInventory-query",
                topic=f"{base}/storeInventory/query", payload={"pageSize": 10},
                expected_statuses=("succeeded",), timeout=timeout,
            )
            _call_and_record(
                cli_311, ledger, app="vendor-managed-inventory", role="parity-311-neg-alert-create",
                topic=f"{base}/inventoryAlert/create",
                payload={"alertCode": f"ALT-311-{run_id}", "storeId": {"id": store_id}, "severity": "warning", "status": "open"},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1
            protocol_311_parity = True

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
        "matchedSourceAlerts": matched_source_alerts,
        "protocol311Parity": protocol_311_parity,
        "reconnects": reconnects,
    }
