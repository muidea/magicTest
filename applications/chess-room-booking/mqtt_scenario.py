#!/usr/bin/env python3
"""MQTT business simulation scenario for chess-room-booking."""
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


def run_mqtt_scenario(
    *,
    mode: str,
    cycles: int,
    interval_seconds: float,
    spike_every: int = 2,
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
    del spike_every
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
    protocol_311_verified = False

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

        safe_run = (re.sub(r"[^A-Za-z0-9_-]", "", run_id) or "SIM").upper()
        stream_start = time.monotonic()
        stream_deadline = (stream_start + duration_seconds) if (mode == "live-stream" and duration_seconds is not None and duration_seconds > 0) else None
        prev_dt: datetime | None = None
        last_intake_key = ""
        last_order_id = 0
        created_order_ids: set[int] = set()
        created_intake_keys: set[str] = set()
        expected_by_order: dict[int, dict[str, str]] = {}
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
            require_cond(
                re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{3,127}", intake_key) is not None,
                f"invalid uppercase intakeKey format: {intake_key}",
            )
            last_intake_key = intake_key
            created_intake_keys.add(intake_key)
            expected_by_order[created_order_id] = {
                "intake_key": intake_key,
                "occ_state": "active",
                "status": "pending_confirmation",
                "event_type": "channel_sync",
            }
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
                payload={"intakeKey": f"OCC-FORGE-{safe_run}"},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1
            _call_and_record(
                kiosk, ledger, app="chess-room-booking", role="neg-closed-event-create",
                topic=f"{base}/orderEvent/create",
                payload={"intakeKey": f"EVT-FORGE-{safe_run}"},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1

            cid_311 = f"crb-kiosk311-{run_id}"
            with _open_client(
                mqtt_url=mqtt_url,
                namespace=namespace,
                client_id=cid_311,
                api_key=api_key,
                auth_username=auth_user,
                protocol="3.1.1",
                ca_file=ca_file,
                trust_leaf=trust_leaf,
                target_address=target_address,
                timeout=timeout,
                subscriptions=[f"replies/{cid_311}"],
            ) as client311:
                q311 = _call_and_record(
                    client311, ledger, app="chess-room-booking", role="mqtt311-bookingOrder-query",
                    topic=f"{base}/bookingOrder/query", payload={"pageSize": 1},
                    expected_statuses=("succeeded",), timeout=timeout,
                )
                require_cond(len(q311.get("values") or []) >= 1, "MQTT 3.1.1 bookingOrder/query returned no values")
                _call_and_record(
                    client311, ledger, app="chess-room-booking", role="mqtt311-neg-occupancy-create",
                    topic=f"{base}/roomOccupancy/create",
                    payload={"intakeKey": f"OCC-311-{safe_run}"},
                    expected_statuses=("rejected",), timeout=timeout,
                )
            protocol_311_verified = True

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
                    and (e.get("operationId") in target_intake_keys or str(e.get("intakeKey") or "").startswith("CRB-I-"))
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
                    and str(o.get("intakeKey") or "").startswith("CRB-I-")
                ],
                timeout=timeout,
                resilient=(mode == "live-stream"),
            )
            reconnects += rec1 + rec2
            derived_occupancies = len(occ_matched)
            derived_events = len(evt_matched)
            ready = (
                (derived_occupancies == 1 and derived_events == 1)
                if mode == "replay"
                else (derived_occupancies >= 1 and derived_events >= 1)
            )
            if ready:
                for occ in occ_matched:
                    exp = expected_by_order[extract_id(occ.get("orderId"))]
                    require_cond(occ.get("state") == exp["occ_state"], f"derived roomOccupancy state mismatch: {occ}")
                for evt in evt_matched:
                    exp = expected_by_order[extract_id(evt.get("orderId"))]
                    require_cond(
                        evt.get("toStatus") == exp["status"] and evt.get("eventType") == exp["event_type"],
                        f"derived orderEvent field mismatch: {evt}",
                    )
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
        "protocol311Verified": protocol_311_verified,
        "derivedOccupanciesMatched": derived_occupancies,
        "derivedOrderEventsMatched": derived_events,
        "reconnects": reconnects,
    }
