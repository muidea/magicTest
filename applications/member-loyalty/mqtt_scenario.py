#!/usr/bin/env python3
"""MQTT business simulation scenario for member-loyalty."""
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
    base = "member-loyalty/memberLoyalty"
    pos_id = f"ml-pos-{run_id}"
    obs_id = f"ml-board-{run_id}"

    syncs_created = 0
    events_observed = 0
    negative_probes_passed = 0
    rewards_observed = 0
    matched_source_rewards = 0
    protocol_311_parity = False
    reconnects = 0
    std_sync_no = ""
    bonus_sync_no = ""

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
                if mode == "replay":
                    std_sync_no = f"ML-MQTT-SY-{run_id.upper()}-{idx:04d}S"
                    std_payload = {
                        "syncNo": std_sync_no,
                        "externalStoreCode": "VMI-ST-MQTT-01",
                        "externalOrderNo": f"VMI-MQTT-RO-{run_id.upper()}-{idx:04d}S",
                        "memberId": {"id": member_id},
                        "policyId": {"id": policy_id},
                        "orderAmount": 400.0,
                        "occurredAt": stamp,
                    }
                    r_std = _call_and_record(
                        pos_cli, ledger, app="member-loyalty", role="sync-standard-trigger",
                        topic=f"{base}/loyaltyOrderSync/create", payload=std_payload,
                        expected_statuses=("accepted",), timeout=timeout,
                    )
                    require_cond(int(r_std.get("effectCount") or 0) >= 1, f"expected standard loyaltyOrderSync effectCount >= 1, got {r_std}")
                    syncs_created += 1
                    ev_std = observer.wait_event(
                        lambda m, rid=str(r_std.get("id")): m.topic == f"{base}/loyaltyOrderSync/created" and str(m.json().get("id")) == rid,
                        timeout=min(timeout, 8.0),
                    )
                    require_cond(ev_std is not None, "did not observe outbound standard loyaltyOrderSync/created event")
                    events_observed += 1

                bonus_sync_no = f"ML-MQTT-SY-{run_id.upper()}-{idx:04d}H"
                high_payload = {
                    "syncNo": bonus_sync_no,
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

        deadline = time.monotonic() + min(timeout, 12.0)
        while True:
            rewards_res = _call_and_record(
                pos_cli, ledger, app="member-loyalty", role="readback-creditReward",
                topic=f"{base}/creditReward/query", payload={"pageSize": 100},
                expected_statuses=("succeeded",), timeout=timeout,
            )
            rewards = rewards_res.get("values") or []
            if mode != "replay":
                rewards_observed = len(rewards)
                break
            std_matches = [r for r in rewards if std_sync_no and std_sync_no in str(r.get("rewardCode") or "")]
            bonus_matches = [r for r in rewards if bonus_sync_no and bonus_sync_no in str(r.get("rewardCode") or "")]
            if std_matches and bonus_matches:
                for row, expected_tier in ((std_matches[0], "standard"), (bonus_matches[0], "bonus")):
                    require_cond(str(row.get("rewardTier") or "") == expected_tier, f"unexpected rewardTier {row}")
                    require_cond(float(row.get("rewardPoints") or 0) >= 1.0, f"invalid rewardPoints {row}")
                    require_cond(str(row.get("status") or "") == "pending", f"expected newly derived reward status=pending: {row}")
                    if row.get("memberId") is not None:
                        require_cond(extract_id(row.get("memberId")) == member_id, f"mismatched memberId on reward: {row}")
                rewards_observed = len(rewards)
                matched_source_rewards = len(std_matches) + len(bonus_matches)
                break
            if time.monotonic() >= deadline:
                raise ScenarioAssertionError("expected derived standard+bonus creditReward rows after loyaltyOrderSync")
            time.sleep(0.5)

        p311_id = f"ml-p311-{run_id}"
        with _open_client(
            mqtt_url=mqtt_url,
            namespace=namespace,
            client_id=p311_id,
            api_key=api_key,
            auth_username=auth_user,
            protocol="3.1.1",
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            target_address=target_address,
            timeout=timeout,
            subscriptions=[f"replies/{p311_id}"],
        ) as cli_311:
            _call_and_record(
                cli_311, ledger, app="member-loyalty", role="parity-311-member-query",
                topic=f"{base}/member/query", payload={"pageSize": 10},
                expected_statuses=("succeeded",), timeout=timeout,
            )
            _call_and_record(
                cli_311, ledger, app="member-loyalty", role="parity-311-neg-reward-create",
                topic=f"{base}/creditReward/create",
                payload={"rewardCode": f"RW-311-{run_id}", "memberId": {"id": member_id}, "policyId": {"id": policy_id}, "rewardPoints": 100.0},
                expected_statuses=("rejected",), timeout=timeout,
            )
            negative_probes_passed += 1
            protocol_311_parity = True

    return {
        "status": "passed",
        "memberId": member_id,
        "policyId": policy_id,
        "orderSyncsCreated": syncs_created,
        "outboundEventsObserved": events_observed,
        "negativeProbesPassed": negative_probes_passed,
        "derivedRewardsObserved": rewards_observed,
        "matchedSourceRewards": matched_source_rewards,
        "protocol311Parity": protocol_311_parity,
        "reconnects": reconnects,
    }
