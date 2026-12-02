#!/usr/bin/env python3
"""MQTT business simulation scenario for device-management."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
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

            # 4. Field maintenance work-order (auto-generated MNT-* code & status=open)
            maint_payload = {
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
            ev3_data = ev3.json()
            maint_code = str(maint_r.get("code") or ev3_data.get("code") or "")
            require_cond(
                re.fullmatch(r"MNT-\d{14}-\d{4,}", maint_code) is not None,
                f"expected auto-generated MNT-* code on maintenance create, got {maint_code!r}",
            )
            if ev3_data.get("status") is not None:
                require_cond(ev3_data.get("status") == "open", f"expected initial status open, got {ev3_data.get('status')!r}")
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

            # 7. Independent derived-alarm readback via MQTT query (match exact spike_ts & structured oracle)
            target_spike_iso = _normalize_utc_iso(spike_ts)
            expected_spike_oracle = {
                ("temperature-range", "temperature", "major", 96.5),
                ("vibration-upper", "vibration", "critical", 9.2),
                ("load-range", "loadPercent", "minor", 94.0),
            }
            deadline = time.monotonic() + min(timeout, 12.0)
            while True:
                alarms = _call_and_record(
                    gw, ledger, app="device-management", role="readback-alarm",
                    topic=f"{base}/alarm/query", payload={"pageSize": 100},
                    expected_statuses=("succeeded",), timeout=timeout,
                )
                matching = [
                    a for a in (alarms.get("values") or [])
                    if extract_id(a.get("device")) == device_id
                    and a.get("occurredAt") is not None
                    and _normalize_utc_iso(a.get("occurredAt")) == target_spike_iso
                ]
                if len(matching) >= 3:
                    require_cond(len(matching) == 3, f"expected exactly 3 alarms for spike_ts, got {len(matching)}")
                    actual_oracle = set()
                    for alarm_row in matching:
                        acode = str(alarm_row.get("code") or "")
                        require_cond(acode.startswith("DTA-"), f"derived alarm missing DTA- code: {acode!r}")
                        obs = alarm_row.get("observedValue")
                        require_cond(obs is not None, f"derived alarm missing observedValue: {alarm_row}")
                        actual_oracle.add((
                            str(alarm_row.get("ruleKey") or ""),
                            str(alarm_row.get("metric") or ""),
                            str(alarm_row.get("severity") or ""),
                            float(obs),
                        ))
                    require_cond(
                        actual_oracle == expected_spike_oracle,
                        f"derived alarm oracle mismatch: {actual_oracle!r} vs {expected_spike_oracle!r}",
                    )
                    derived_alarms_observed = len(matching)
                    break
                if time.monotonic() >= deadline:
                    raise ScenarioAssertionError(f"expected 3 derived alarms for {target_spike_iso} in magicBase, got {len(matching)}")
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
