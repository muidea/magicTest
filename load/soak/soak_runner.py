#!/usr/bin/env python3
"""Multi-process long-term stability (soak) load runner with pulses, token hot-refresh, APM observation, and circuit breakers."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import multiprocessing as mp
import os
from pathlib import Path
import random
import signal
import subprocess
import sys
import threading
import time
from typing import Any

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parent
MAGICTEST_DIR = SCRIPTS_DIR.parents[1]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.soak import soak_common as sc, soak_observer, soak_reconciler  # noqa: E402

GW_SERVICES_ORDER = (
    "device_management_service",
    "chess_room_booking_simulation",
    "inventory_catalog_service",
    "inventory_warehouse_service",
    "store_inventory_service",
    "replenishment_order_service",
    "member_loyalty_service",
)


def _merge_abort_reason(existing: str | None, addition: str) -> str:
    parts: list[str] = []
    for raw in (existing, addition):
        if not raw:
            continue
        for item in str(raw).split(","):
            s = item.strip()
            if s and s not in parts:
                parts.append(s)
    return ",".join(parts)


def new_event_agg(*, include_latencies: bool = True) -> dict[str, Any]:
    agg: dict[str, Any] = {
        "total": 0,
        "ok": 0,
        "s429Expected": 0,
        "s4xxUnexpected": 0,
        "s5xxUnexpected": 0,
        "s5xxSsiCascade": 0,
        "transportErr": 0,
        "appErrors": 0,
        "ssiConflicts": 0,
        "nonSsiAppErrors": 0,
        "readCount": 0,
        "writeCount": 0,
        "byGroup": {},
        "byStatus": Counter(),
    }
    if include_latencies:
        agg["pulseCount"] = 0
        agg["latencies"] = []
    return agg


def classify_and_record_event(agg: dict[str, Any], ev: tuple, *, keep_lat: bool = True) -> None:
    grp, is_pulse, status, exp_429, lat_ms, is_err = ev[:6]
    err_txt = ev[6] if len(ev) > 6 else None
    agg["total"] += 1
    agg["byStatus"][str(status)] += 1
    g = agg["byGroup"].setdefault(
        grp,
        {"total": 0, "ok": 0, "s429Exp": 0, "s4xxUnexp": 0, "s5xxUnexp": 0, "err": 0, "ssi": 0},
    )
    g["total"] += 1
    if grp in ("A", "B", "D_READ", "D_BURST"):
        agg["readCount"] += 1
    else:
        agg["writeCount"] += 1
    if is_pulse and "pulseCount" in agg:
        agg["pulseCount"] += 1
    is_ssi = sc.is_ssi_error_text(err_txt)
    if 200 <= status < 300 and not is_err:
        agg["ok"] += 1
        g["ok"] += 1
    elif status == 429 and exp_429:
        agg["s429Expected"] += 1
        g["s429Exp"] += 1
    elif 500 <= status < 600:
        agg["s5xxUnexpected"] += 1
        if is_ssi:
            agg["s5xxSsiCascade"] += 1
        g["s5xxUnexp"] += 1
    elif status == 0:
        agg["transportErr"] += 1
        g["err"] += 1
    elif is_ssi:
        agg["ssiConflicts"] += 1
        agg["appErrors"] += 1
        g["ssi"] += 1
        g["err"] += 1
    elif 400 <= status < 500:
        agg["s4xxUnexpected"] += 1
        g["s4xxUnexp"] += 1
    elif is_err:
        agg["nonSsiAppErrors"] += 1
        agg["appErrors"] += 1
        g["err"] += 1
    else:
        # Unexpected 1xx / 3xx / >=600: NOT 4xx; count as non-SSI error so gates catch it.
        agg["nonSsiAppErrors"] += 1
        agg["appErrors"] += 1
        g["err"] += 1
    if keep_lat:
        agg["latencies"].append(lat_ms)


def _append_reconcile_failure(state_dir: Path, reason: str) -> dict[str, Any]:
    rec = {
        "ts": round(time.time(), 3),
        "utc": sc.utc_iso(),
        "matureItemsCount": 0,
        "checks": {},
        "allPassed": False,
        "failures": [reason],
        "error": reason,
    }
    rec_file = state_dir / "telemetry/reconcile.jsonl"
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    with rec_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def _run_interruptible_refresh(
    cmd: list[str],
    stop_evt,
    *,
    attempts: int = 3,
    per_attempt_timeout_s: float = 90.0,
    backoff_s: float = 5.0,
    poll_interval_s: float = 0.2,
) -> tuple[bool, bool, str]:
    """Run token refresh subprocess with stop_evt cancellation between and during attempts."""
    last_err = ""
    for attempt in range(attempts):
        if stop_evt.is_set():
            return False, True, "stopped"
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + per_attempt_timeout_s
            while True:
                if stop_evt.is_set():
                    proc.terminate()
                    try:
                        proc.communicate(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                    return False, True, "stopped"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.terminate()
                    try:
                        proc.communicate(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                    last_err = f"timeout after {per_attempt_timeout_s}s"
                    break
                try:
                    stdout, stderr = proc.communicate(timeout=min(poll_interval_s, remaining))
                    if proc.returncode == 0:
                        return True, False, ""
                    last_err = (stderr or stdout or f"rc={proc.returncode}").strip()[:300]
                    break
                except subprocess.TimeoutExpired:
                    continue
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()
            last_err = str(exc)[:300]
        if attempt < attempts - 1:
            if stop_evt.is_set():
                return False, True, "stopped"
            stop_evt.wait(backoff_s)
            if stop_evt.is_set():
                return False, True, "stopped"
    return False, False, last_err


def _run_final_shutdown_checks(
    state_dir: Path,
    *,
    rec_lock: threading.Lock,
    obs_lock: threading.Lock,
    abort_reason: str | None,
    reconcile_fn,
    observe_fn,
    rec_lock_timeout_s: float = 30.0,
    obs_lock_timeout_s: float = 45.0,
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Run final reconcile/observe under non-reentrant locks and propagate errors/aborts into abort_reason."""
    if rec_lock.acquire(timeout=rec_lock_timeout_s):
        try:
            final_rec = reconcile_fn()
        except Exception as exc:
            err_txt = f"final_reconcile_error:{exc}"
            print(f"[final reconciler error] {err_txt}", file=sys.stderr)
            _append_reconcile_failure(state_dir, err_txt)
            final_rec = {"allPassed": False, "error": err_txt}
            abort_reason = _merge_abort_reason(abort_reason, err_txt)
        finally:
            rec_lock.release()
    else:
        err_txt = f"final_reconcile_lock_timeout:{rec_lock_timeout_s}s"
        print(f"[final reconciler error] {err_txt}", file=sys.stderr)
        final_rec = {"allPassed": False, "error": err_txt}
        abort_reason = _merge_abort_reason(abort_reason, err_txt)

    if obs_lock.acquire(timeout=obs_lock_timeout_s):
        try:
            final_obs = observe_fn()
        except Exception as exc:
            err_txt = f"final_observer_error:{exc}"
            print(f"[final observer error] {err_txt}", file=sys.stderr)
            final_obs = {"circuitBreaker": {"abort": True, "reasons": [err_txt], "error": str(exc)}}
            abort_reason = _merge_abort_reason(abort_reason, err_txt)
        finally:
            obs_lock.release()
    else:
        err_txt = f"final_observer_lock_timeout:{obs_lock_timeout_s}s"
        print(f"[final observer error] {err_txt}", file=sys.stderr)
        final_obs = {"circuitBreaker": {"abort": True, "reasons": [err_txt], "error": err_txt}}
        abort_reason = _merge_abort_reason(abort_reason, err_txt)

    cb = final_obs.get("circuitBreaker") or {}
    if cb.get("abort"):
        cb_reasons = ",".join(str(r) for r in (cb.get("reasons") or [])) or "final_circuit_breaker_abort"
        abort_reason = _merge_abort_reason(abort_reason, cb_reasons)

    return final_rec, final_obs, abort_reason


def _panel_worker_proc(
    proc_idx: int,
    threads_per_proc: int,
    steady_rps_per_thread: float,
    pulse_mult: float,
    manifest: dict[str, Any],
    ca_file: str,
    stop_evt,
    pulse_flag,
    out_queue,
    trust_leaf: bool = True,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    secrets_cache = sc.SecretCache(check_interval_s=2.0)
    apps = list(manifest["runtimes"].keys())

    # Prebuild static targets for A, B (fast standard reads), C1
    group_b_items: list[tuple[str, str]] = []
    for app_key, entities in sc.APP_ENTITIES.items():
        dep_id = manifest["runtimes"][app_key]["deploymentId"]
        for ent in entities:
            group_b_items.append((app_key, sc.entity_values_path(app_key, dep_id, ent, 20, fenced=False)))

    c1_items: list[tuple[str, str, bytes]] = []
    for app_key, spec in manifest["c1Targets"].items():
        rt = manifest["runtimes"][app_key]
        body = sc.build_entity_action_body(
            identity=rt["readIdentity"],
            full_entity=spec["fullEntity"],
            action=spec["action"],
            row_id=spec["id"],
            expected_version=spec["version"],
            direct_script=True,
            parameters=spec["parameters"],
        )
        item = (app_key, sc.entity_action_path(app_key, rt["deploymentId"]), body)
        c1_items.extend([item, item, item, item])
    for app_key, spec in sc.APPLICATION_ACTION_SPECS.items():
        rt = manifest["runtimes"][app_key]
        body = sc.build_app_action_body(
            identity=rt["readIdentity"],
            action=spec["action"],
            parameters=spec["parameters"],
        )
        c1_items.append((app_key, sc.app_action_path(app_key, rt["deploymentId"]), body))

    # Weights: A=125, B=75, C1=6 (total 206)
    def run_thread(tid: int) -> None:
        rng = random.Random(proc_idx * 100 + tid + int(time.time()))
        client = sc.KeepAliveClient(
            base_url=manifest["baseUrl"],
            target_address=manifest["targetAddress"],
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            timeout=15.0,
        )
        pacer = sc.RatePacer(steady_rps_per_thread)
        last_pulse = 0
        local_events: list[tuple[str, int, int, int, float, int, str | None]] = []
        last_flush = time.monotonic()
        seq = tid
        try:
            while not stop_evt.is_set():
                cur_pulse = int(pulse_flag.value)
                if cur_pulse != last_pulse:
                    pacer.set_rate(steady_rps_per_thread * (pulse_mult if cur_pulse else 1.0))
                    last_pulse = cur_pulse
                pacer.wait_next()
                if stop_evt.is_set():
                    break

                roll = rng.random() * 206.0
                seq += 1
                if roll < 125.0:
                    grp = "A"
                    sub = seq % 3
                    if sub == 0:
                        res = client.request("GET", "/portal/")
                    elif sub == 1:
                        res = client.request("GET", "/api/v1/web/branding/")
                    else:
                        app_k = apps[seq % len(apps)]
                        tok = secrets_cache.get(manifest["operators"][app_k]["actionTokenFile"])
                        dep_id = manifest["runtimes"][app_k]["deploymentId"]
                        res = client.request(
                            "GET",
                            f"/api/v1/apps/application/runtimes/{app_k}?deploymentId={dep_id}",
                            headers=sc.bearer_headers(tok, gzip_ok=True),
                        )
                elif roll < 200.0:
                    grp = "B"
                    app_k, path = group_b_items[seq % len(group_b_items)]
                    tok = secrets_cache.get(manifest["operators"][app_k]["actionTokenFile"])
                    res = client.request(
                        "GET",
                        path,
                        headers=sc.bearer_headers(tok),
                        parse_json=True,
                    )
                else:
                    grp = "C1"
                    app_k, path, body = c1_items[seq % len(c1_items)]
                    tok = secrets_cache.get(manifest["operators"][app_k]["actionTokenFile"])
                    res = client.request(
                        "POST",
                        path,
                        headers=sc.bearer_headers(tok, with_body=True),
                        body=body,
                        parse_json=True,
                    )

                is_err = 1 if (res["appError"] or res["exc"]) else 0
                err_txt = f"{res['appError'] or res['exc']}"[:180] if (is_err or int(res["status"]) >= 400) else None
                local_events.append((grp, cur_pulse, int(res["status"]), 0, float(res["latencyMs"]), is_err, err_txt))
                now = time.monotonic()
                if (now - last_flush) >= 1.0 or len(local_events) >= 128:
                    out_queue.put(local_events)
                    local_events = []
                    last_flush = now
        finally:
            if local_events:
                out_queue.put(local_events)
            client.close()

    threads = [threading.Thread(target=run_thread, args=(t,), daemon=True) for t in range(threads_per_proc)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _c2_worker_proc(
    target_total_rps: float,
    manifest: dict[str, Any],
    ca_file: str,
    stop_evt,
    pulse_flag,
    out_queue,
    trust_leaf: bool = True,
) -> None:
    """Strictly 1 serialized thread per appKey (eliminates intra-schema SERIALIZABLE SSI conflicts)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    secrets_cache = sc.SecretCache(check_interval_s=2.0)
    by_app: dict[str, list[dict[str, Any]]] = {}
    for a in manifest["c2Actors"]:
        by_app.setdefault(a["appKey"], []).append(dict(a))
    per_app_rps = target_total_rps / max(1, len(by_app))

    def run_app_actor(app_k: str, actors_list: list[dict[str, Any]]) -> None:
        rt = manifest["runtimes"][app_k]
        client = sc.KeepAliveClient(
            base_url=manifest["baseUrl"],
            target_address=manifest["targetAddress"],
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            timeout=15.0,
        )
        pacer = sc.RatePacer(per_app_rps)
        local_events: list[tuple[str, int, int, int, float, int, str | None]] = []
        last_flush = time.monotonic()
        idx = 0
        try:
            # Startup self-sync so back-to-back runs never hit stale manifest versions/states
            sync_tok = secrets_cache.get(manifest["operators"][app_k]["actionTokenFile"])
            for actor in actors_list:
                sync_r = client.request(
                    "GET",
                    f"/api/v1/apps/entity/values/{actor['id']}?application={app_k}&deploymentId={rt['deploymentId']}&entity={sc.quote(actor['fullEntity'], safe='')}",
                    headers=sc.bearer_headers(sync_tok, inst_header=rt["instHeader"]),
                    parse_json=True,
                )
                val = (sync_r["json"] or {}).get("value") if isinstance(sync_r["json"], dict) else None
                if isinstance(val, dict) and "version" in val:
                    actor["version"] = int(val["version"])
                    if actor["stateField"] in val:
                        actor["state"] = val[actor["stateField"]]

            while not stop_evt.is_set():
                pacer.wait_next()
                if stop_evt.is_set():
                    break
                cur_pulse = int(pulse_flag.value)
                actor = actors_list[idx % len(actors_list)]
                idx += 1
                step = next((s for s in actor["steps"] if s["fromState"] == actor["state"]), actor["steps"][0])
                tok = secrets_cache.get(manifest["operators"][app_k]["actionTokenFile"])
                body = sc.build_entity_action_body(
                    identity=rt["readIdentity"],
                    full_entity=actor["fullEntity"],
                    action=step["action"],
                    row_id=actor["id"],
                    expected_version=actor["version"],
                    fields=step["fields"],
                )
                res = client.request(
                    "POST",
                    sc.entity_action_path(app_k, rt["deploymentId"]),
                    headers=sc.bearer_headers(tok, with_body=True),
                    body=body,
                    parse_json=True,
                )
                is_err = 1 if (res["appError"] or res["exc"]) else 0
                err_txt = f"{actor['actorId']}.{step['action']}: {res['appError'] or res['exc']}"[:180] if (is_err or int(res["status"]) >= 400) else None
                if res["status"] == 200 and not res["appError"]:
                    val = (res["json"] or {}).get("value") or {}
                    actor["version"] = int(val.get("version") or (actor["version"] + 1))
                    actor["state"] = step["toState"]
                else:
                    # Resync live version/state from fenced entity values if out-of-sync
                    sync_r = client.request(
                        "GET",
                        f"/api/v1/apps/entity/values/{actor['id']}?application={app_k}&deploymentId={rt['deploymentId']}&entity={sc.quote(actor['fullEntity'], safe='')}",
                        headers=sc.bearer_headers(tok, inst_header=rt["instHeader"]),
                        parse_json=True,
                    )
                    val = (sync_r["json"] or {}).get("value") if isinstance(sync_r["json"], dict) else None
                    if isinstance(val, dict) and "version" in val:
                        actor["version"] = int(val["version"])
                        if actor["stateField"] in val:
                            actor["state"] = val[actor["stateField"]]

                local_events.append(("C2", cur_pulse, int(res["status"]), 0, float(res["latencyMs"]), is_err, err_txt))
                now = time.monotonic()
                if (now - last_flush) >= 1.0 or len(local_events) >= 32:
                    out_queue.put(local_events)
                    local_events = []
                    last_flush = now
        finally:
            if local_events:
                out_queue.put(local_events)
            client.close()

    threads = [threading.Thread(target=run_app_actor, args=(app_k, lst), daemon=True) for app_k, lst in by_app.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _gateway_worker_proc(
    per_svc_rps: float,
    pulse_gw_qps: float,
    manifest: dict[str, Any],
    ca_file: str,
    pending_reconcile_path: Path,
    stop_evt,
    pulse_flag,
    pulse_svc_idx,
    out_queue,
    trust_leaf: bool = True,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    secrets_cache = sc.SecretCache(check_interval_s=2.0)
    reconcile_lock = threading.Lock()
    vmi_write_lock = threading.Lock()
    refs = manifest["gatewayRefs"]
    updatables = {k: dict(v) for k, v in manifest["dUpdatables"].items()}
    upd_locks = {k: threading.Lock() for k in updatables}
    run_tag = time.strftime("%Y%m%d%H%M%S", time.gmtime())

    crb_order_state = {
        "orderId": refs["crbOrderId"],
        "startAt": refs["crbOrderStartAt"],
        "endAt": refs["crbOrderEndAt"],
        "status": refs["crbOrderStatus"],
        "nextSeq": int(refs.get("crbNextSeq") or 2),
    }

    def resync_updatable(client: sc.KeepAliveClient, svc_prefix: str, api_key: str, u: dict[str, Any]) -> None:
        gr = client.request("GET", f"{svc_prefix}/{u['entity']}_get/{u['id']}", headers=sc.gateway_headers(api_key), parse_json=True)
        val = (gr.get("json") or {}).get("value") if isinstance(gr.get("json"), dict) else None
        if isinstance(val, dict) and val.get("version") is not None:
            u["version"] = int(val["version"])

    # Startup self-sync: fresh CRB bookingOrder (nextSeq=1) + live updatables versions
    init_client = sc.KeepAliveClient(
        base_url=manifest["baseUrl"],
        target_address=manifest["targetAddress"],
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        timeout=15.0,
    )
    try:
        crb_cfg = manifest["gatewayServices"]["chess_room_booking_simulation"]
        crb_key = secrets_cache.get(crb_cfg["apiKeyFile"])
        ov = sc.create_non_overlapping_crb_order(
            init_client,
            crb_key,
            merchant_id=refs["crbMerchantId"],
            store_id=refs["crbStoreId"],
            room_id=refs["crbRoomId"],
            customer_id=refs["crbCustomerId"],
            hourly_rate=refs.get("crbRoomRate", 6800),
        )
        crb_order_state.update({
            "orderId": int(ov["id"]),
            "startAt": str(ov["startAt"]),
            "endAt": str(ov["endAt"]),
            "status": str(ov["status"]),
            "nextSeq": 1,
        })
        for u in updatables.values():
            skey = u["serviceKey"]
            resync_updatable(init_client, f"/api/v1/gateway/services/{skey}", secrets_cache.get(manifest["gatewayServices"][skey]["apiKeyFile"]), u)
    finally:
        init_client.close()

    def append_reconcile(item: dict[str, Any]) -> None:
        line = json.dumps(item, ensure_ascii=False) + "\n"
        with reconcile_lock:
            with pending_reconcile_path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def run_service(svc_idx: int, svc_key: str) -> None:
        cfg = manifest["gatewayServices"][svc_key]
        client = sc.KeepAliveClient(
            base_url=manifest["baseUrl"],
            target_address=manifest["targetAddress"],
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            timeout=15.0,
        )
        pacer = sc.RatePacer(per_svc_rps)
        local_events: list[tuple[str, int, int, int, float, int]] = []
        last_flush = time.monotonic()
        seq = 0
        try:
            while not stop_evt.is_set():
                pacer.wait_next()
                if stop_evt.is_set():
                    break
                cur_pulse = int(pulse_flag.value)
                seq += 1
                api_key = secrets_cache.get(cfg["apiKeyFile"])
                svc_prefix = f"/api/v1/gateway/services/{svc_key}"
                grp = "D_READ"
                reconcile_rec: dict[str, Any] | None = None

                if svc_key == "device_management_service":
                    m = seq % 20
                    if m < 13:
                        ent = ("device", "alarm", "telemetry")[seq % 3]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    elif m == 19:
                        grp = "D_WRITE"
                        payload = sc.build_dm_maintenance_payload(refs["dmDeviceId"], f"{run_tag}-{seq}")
                        res = client.request("POST", f"{svc_prefix}/maintenance_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                    else:
                        grp = "D_WRITE"
                        breach = (seq % 4 == 0)
                        payload = sc.build_dm_telemetry_payload(refs["dmDeviceId"], breach=breach, offset_ms=seq % 900)
                        res = client.request("POST", f"{svc_prefix}/telemetry_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                        if breach and res["status"] in (200, 201) and not res["appError"]:
                            reconcile_rec = {"type": "dm_telemetry_breach", "ts": time.time(), "deviceId": refs["dmDeviceId"]}

                elif svc_key == "chess_room_booking_simulation":
                    m = seq % 20
                    if m < 14:
                        ent = ("room", "bookingOrder", "roomOccupancy", "orderEvent")[seq % 4]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    else:
                        grp = "D_WRITE"
                        if crb_order_state["nextSeq"] > 850:
                            try:
                                ov = sc.create_non_overlapping_crb_order(
                                    client,
                                    api_key,
                                    merchant_id=refs["crbMerchantId"],
                                    store_id=refs["crbStoreId"],
                                    room_id=refs["crbRoomId"],
                                    customer_id=refs["crbCustomerId"],
                                    hourly_rate=refs.get("crbRoomRate", 6800),
                                )
                                crb_order_state.update({
                                    "orderId": int(ov["id"]),
                                    "startAt": str(ov["startAt"]),
                                    "endAt": str(ov["endAt"]),
                                    "status": str(ov["status"]),
                                    "nextSeq": 1,
                                })
                            except Exception as exc:
                                print(f"[crb rollover error] {exc}", file=sys.stderr)
                        seq_num = crb_order_state["nextSeq"]
                        crb_order_state["nextSeq"] += 1
                        ikey = f"CRB-SOAK-{run_tag}-{svc_idx}-{seq}"
                        payload = sc.build_crb_intake_payload(
                            merchant_id=refs["crbMerchantId"],
                            store_id=refs["crbStoreId"],
                            room_id=refs["crbRoomId"],
                            order_id=crb_order_state["orderId"],
                            intake_key=ikey,
                            start_at=crb_order_state["startAt"],
                            end_at=crb_order_state["endAt"],
                            order_status=crb_order_state["status"],
                            seq_num=seq_num,
                        )
                        res = client.request("POST", f"{svc_prefix}/bookingIntake_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                        if res["status"] in (200, 201) and not res["appError"]:
                            reconcile_rec = {"type": "crb_booking_intake", "ts": time.time(), "intakeKey": ikey}

                elif svc_key == "inventory_catalog_service":
                    m = seq % 10
                    if m < 7:
                        ent = ("supplier", "product", "productSpec")[seq % 3]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    else:
                        grp = "D_WRITE"
                        with vmi_write_lock, upd_locks["productSpec"]:
                            u = updatables["productSpec"]
                            new_price = round(50.0 + (seq % 15) * 0.5, 2)
                            payload = {"version": int(u["version"]), "unitPrice": new_price}
                            res = client.request("PUT", f"{svc_prefix}/productSpec_update/{u['id']}", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                            if res["status"] == 200 and not res["appError"]:
                                val = (res["json"] or {}).get("value") or {}
                                u["version"] = int(val.get("version") or (u["version"] + 1))
                            else:
                                resync_updatable(client, svc_prefix, api_key, u)

                elif svc_key == "inventory_warehouse_service":
                    m = seq % 10
                    if m < 7:
                        ent = ("warehouse", "shelf")[seq % 2]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    else:
                        grp = "D_WRITE"
                        with vmi_write_lock, upd_locks["shelf"]:
                            u = updatables["shelf"]
                            payload = {"version": int(u["version"]), "usedCapacity": 100 + (seq % 80)}
                            res = client.request("PUT", f"{svc_prefix}/shelf_update/{u['id']}", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                            if res["status"] == 200 and not res["appError"]:
                                val = (res["json"] or {}).get("value") or {}
                                u["version"] = int(val.get("version") or (u["version"] + 1))
                            else:
                                resync_updatable(client, svc_prefix, api_key, u)

                elif svc_key == "store_inventory_service":
                    m = seq % 20
                    if m < 11:
                        ent = ("store", "storeInventory", "inventoryAlert")[seq % 3]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    elif m < 15:
                        grp = "D_WRITE"
                        with vmi_write_lock, upd_locks["storeInventory"]:
                            u = updatables["storeInventory"]
                            payload = {"version": int(u["version"]), "stockCount": 80 + (seq % 40)}
                            res = client.request("PUT", f"{svc_prefix}/storeInventory_update/{u['id']}", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                            if res["status"] == 200 and not res["appError"]:
                                val = (res["json"] or {}).get("value") or {}
                                u["version"] = int(val.get("version") or (u["version"] + 1))
                            else:
                                resync_updatable(client, svc_prefix, api_key, u)
                    else:
                        grp = "D_WRITE"
                        breach = (seq % 2 == 0)
                        lno = f"VMI-MV-SOAK-{run_tag}-{seq}"
                        payload = sc.build_vmi_movement_payload(
                            line_no=lno,
                            cn_id=refs["vmiConsignmentNoteId"],
                            store_id=refs["vmiStoreId"],
                            inv_id=refs["vmiInventoryId"],
                            spec_id=refs["vmiSpecId"],
                            breach=breach,
                        )
                        with vmi_write_lock:
                            res = client.request("POST", f"{svc_prefix}/stockMovement_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                        if breach and res["status"] in (200, 201) and not res["appError"]:
                            reconcile_rec = {"type": "vmi_stock_movement", "ts": time.time(), "lineNo": lno}

                elif svc_key == "replenishment_order_service":
                    m = seq % 10
                    if m < 6:
                        ent = ("consignmentNote", "replenishmentOrder", "replenishmentLine")[seq % 3]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    else:
                        grp = "D_WRITE"
                        breach = (seq % 2 == 0)
                        icode = f"VMI-RL-SOAK-{run_tag}-{seq}"
                        payload = sc.build_vmi_repl_line_payload(
                            item_code=icode,
                            order_id=refs["vmiOrderId"],
                            store_id=refs["vmiStoreId"],
                            inv_id=refs["vmiInventoryId"],
                            breach=breach,
                        )
                        with vmi_write_lock:
                            res = client.request("POST", f"{svc_prefix}/replenishmentLine_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                        if breach and res["status"] in (200, 201) and not res["appError"]:
                            reconcile_rec = {"type": "vmi_repl_line", "ts": time.time(), "itemCode": icode}

                else:  # member_loyalty_service
                    m = seq % 20
                    if m < 9:
                        ent = ("member", "partner", "rewardPolicy", "creditReward")[seq % 4]
                        res = client.request("GET", f"{svc_prefix}/{ent}_query?_pageNum=1&_pageSize=20", headers=sc.gateway_headers(api_key), parse_json=True)
                    elif m < 14:
                        grp = "D_WRITE"
                        with upd_locks["member"]:
                            u = updatables["member"]
                            payload = {"version": int(u["version"]), "pointsBalance": round(100.0 + (seq % 50), 1)}
                            res = client.request("PUT", f"{svc_prefix}/member_update/{u['id']}", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                            if res["status"] == 200 and not res["appError"]:
                                val = (res["json"] or {}).get("value") or {}
                                u["version"] = int(val.get("version") or (u["version"] + 1))
                            else:
                                resync_updatable(client, svc_prefix, api_key, u)
                    else:
                        grp = "D_WRITE"
                        tier_mode = seq % 3
                        sno = f"ML-SY-SOAK-{run_tag}-{seq}"
                        ext_no = f"VMI-RO-SOAK-{run_tag}-{seq}"
                        payload = sc.build_ml_order_sync_payload(
                            sync_no=sno,
                            ext_order_no=ext_no,
                            ext_store_code=refs["vmiStoreCode"],
                            member_id=refs["mlMemberId"],
                            policy_id=refs["mlPolicyId"],
                            tier_mode=tier_mode,
                        )
                        res = client.request("POST", f"{svc_prefix}/loyaltyOrderSync_create", headers=sc.gateway_headers(api_key, with_body=True), body=json.dumps(payload).encode("utf-8"), parse_json=True)
                        if res["status"] in (200, 201) and not res["appError"]:
                            reconcile_rec = {"type": "ml_order_sync", "ts": time.time(), "externalOrderNo": ext_no, "expectedReward": tier_mode != 0}

                if reconcile_rec is not None:
                    append_reconcile(reconcile_rec)
                exp_429 = 1 if (res["status"] == 429 and cur_pulse and int(pulse_svc_idx.value) == svc_idx) else 0
                is_err = 1 if (not exp_429 and (res["appError"] or res["exc"])) else 0
                err_txt = f"gw:{svc_key}:{res['appError'] or res['exc']}"[:180] if (not exp_429 and (is_err or int(res["status"]) >= 400)) else None
                local_events.append((grp, cur_pulse, int(res["status"]), exp_429, float(res["latencyMs"]), is_err, err_txt))
                now = time.monotonic()
                if (now - last_flush) >= 1.0 or len(local_events) >= 32:
                    out_queue.put(local_events)
                    local_events = []
                    last_flush = now
        finally:
            if local_events:
                out_queue.put(local_events)
            client.close()

    def run_gw_burst(b_idx: int) -> None:
        client = sc.KeepAliveClient(
            base_url=manifest["baseUrl"],
            target_address=manifest["targetAddress"],
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            timeout=15.0,
        )
        per_burst_rps = pulse_gw_qps / 4.0
        pacer = sc.RatePacer(per_burst_rps)
        local_events: list[tuple[str, int, int, int, float, int]] = []
        last_flush = time.monotonic()
        probe_entity = {
            "device_management_service": "device",
            "chess_room_booking_simulation": "room",
            "inventory_catalog_service": "product",
            "inventory_warehouse_service": "warehouse",
            "store_inventory_service": "storeInventory",
            "replenishment_order_service": "replenishmentOrder",
            "member_loyalty_service": "member",
        }
        try:
            while not stop_evt.is_set():
                if not int(pulse_flag.value):
                    time.sleep(0.2)
                    pacer.next_ts = time.monotonic()
                    if local_events:
                        out_queue.put(local_events)
                        local_events = []
                    continue
                pacer.wait_next()
                if stop_evt.is_set() or not int(pulse_flag.value):
                    continue
                svc_key = GW_SERVICES_ORDER[int(pulse_svc_idx.value) % len(GW_SERVICES_ORDER)]
                cfg = manifest["gatewayServices"][svc_key]
                api_key = secrets_cache.get(cfg["apiKeyFile"])
                ent = probe_entity[svc_key]
                res = client.request(
                    "GET",
                    f"/api/v1/gateway/services/{svc_key}/{ent}_query?_pageNum=1&_pageSize=20",
                    headers=sc.gateway_headers(api_key),
                    parse_json=False,
                )
                exp_429 = 1 if res["status"] == 429 else 0
                is_err = 1 if (not exp_429 and res["exc"]) else 0
                err_txt = f"gw_burst:{svc_key}:{res['exc']}"[:180] if (not exp_429 and (is_err or int(res["status"]) >= 400)) else None
                local_events.append(("D_BURST", 1, int(res["status"]), exp_429, float(res["latencyMs"]), is_err, err_txt))
                now = time.monotonic()
                if (now - last_flush) >= 0.5 or len(local_events) >= 32:
                    out_queue.put(local_events)
                    local_events = []
                    last_flush = now
        finally:
            if local_events:
                out_queue.put(local_events)
            client.close()

    threads = [threading.Thread(target=run_service, args=(idx, skey), daemon=True) for idx, skey in enumerate(GW_SERVICES_ORDER)]
    for b in range(4):
        threads.append(threading.Thread(target=run_gw_burst, args=(b,), daemon=True))
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--apm-url", default=None)
    parser.add_argument("--target-address", default=None)
    parser.add_argument("--apps-db", default=None)
    parser.add_argument("--ssh-user", default="root")
    parser.add_argument("--duration-seconds", type=int, default=7200)
    parser.add_argument("--scale", type=float, default=1.0, help="Steady RPS multiplier (1.0 => ~215 RPS)")
    parser.add_argument("--gw-per-svc-rps", type=float, default=0.80, help="Steady Gateway RPS per service (default: 0.80; tune <=0.70 for 7d dailyQuota headroom)")
    parser.add_argument("--panel-procs", type=int, default=6)
    parser.add_argument("--panel-threads-per-proc", type=int, default=6)
    parser.add_argument("--pulse-interval-seconds", type=int, default=1800)
    parser.add_argument("--pulse-first-offset-seconds", type=int, default=-1, help="First pulse offset (default: min(1500, pulse_interval))")
    parser.add_argument("--pulse-duration-seconds", type=int, default=30)
    parser.add_argument("--pulse-panel-mult", type=float, default=2.0)
    parser.add_argument("--pulse-gw-qps", type=float, default=68.0)
    parser.add_argument("--observe-interval-seconds", type=int, default=300)
    parser.add_argument("--reconcile-interval-seconds", type=int, default=900)
    parser.add_argument("--token-refresh-interval-seconds", type=int, default=300)
    parser.add_argument("--max-5xx-per-bucket", type=int, default=15)
    args = parser.parse_args(argv)
    if args.gw_per_svc_rps <= 0:
        raise ValueError(f"--gw-per-svc-rps must be > 0, got {args.gw_per_svc_rps}")

    state_dir = args.state_dir.expanduser().resolve()
    tel_dir = state_dir / "telemetry"
    tel_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((state_dir / "bootstrap/preflight_manifest.json").read_text(encoding="utf-8"))
    ca_path, trust_leaf = sc.resolve_tls_ca(state_dir)
    ca_file = str(ca_path)
    pending_reconcile_path = tel_dir / "pending_reconcile.jsonl"
    subwin_path = tel_dir / "subwindows_10s.jsonl"
    buckets_path = tel_dir / "buckets.jsonl"

    # Refresh tokens once cleanly right before starting
    subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "soak_provision.py"), "--state-dir", str(state_dir), "--target-address", str(args.target_address or manifest.get("targetAddress") or json.loads((state_dir / "bootstrap/soak-provision-summary.json").read_text(encoding="utf-8"))["targetAddress"]), "--refresh-only"],
        check=True,
        capture_output=True,
        text=True,
    )

    # Initial t=0 baseline observer sample
    t0_sample = soak_observer.collect_sample(state_dir, apm_url=args.apm_url, target_address=args.target_address, apps_db=args.apps_db, ssh_user=args.ssh_user, label="baseline_t0")
    if t0_sample["circuitBreaker"]["abort"]:
        raise RuntimeError(f"Baseline circuit breaker tripped before start: {t0_sample['circuitBreaker']}")

    stop_evt = mp.Event()
    pulse_flag = mp.Value("i", 0)
    pulse_svc_idx = mp.Value("i", 0)
    out_queue: mp.Queue = mp.Queue(maxsize=4096)

    def _handle_sig(_signum, _frame):
        stop_evt.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    total_panel_threads = max(1, args.panel_procs * args.panel_threads_per_proc)
    steady_panel_per_thread = (206.0 * args.scale) / total_panel_threads
    c2_rps = 3.0 * args.scale
    gw_per_svc_rps = float(args.gw_per_svc_rps)  # Strictly bounded under dailyQuota=100,000

    procs: list[mp.Process] = []
    for p_idx in range(args.panel_procs):
        p = mp.Process(
            target=_panel_worker_proc,
            args=(p_idx, args.panel_threads_per_proc, steady_panel_per_thread, args.pulse_panel_mult, manifest, ca_file, stop_evt, pulse_flag, out_queue, trust_leaf),
            daemon=True,
        )
        p.start()
        procs.append(p)

    c2_proc = mp.Process(
        target=_c2_worker_proc,
        args=(c2_rps, manifest, ca_file, stop_evt, pulse_flag, out_queue, trust_leaf),
        daemon=True,
    )
    c2_proc.start()
    procs.append(c2_proc)

    gw_proc = mp.Process(
        target=_gateway_worker_proc,
        args=(gw_per_svc_rps, args.pulse_gw_qps, manifest, ca_file, pending_reconcile_path, stop_evt, pulse_flag, pulse_svc_idx, out_queue, trust_leaf),
        daemon=True,
    )
    gw_proc.start()
    procs.append(gw_proc)

    start_mono = time.monotonic()
    start_wall = time.time()
    end_mono = start_mono + args.duration_seconds
    first_pulse = args.pulse_first_offset_seconds if args.pulse_first_offset_seconds >= 0 else args.pulse_interval_seconds
    next_pulse_at = start_mono + first_pulse
    pulse_end_at = 0.0
    pulse_count = 0
    next_obs_at = start_mono + args.observe_interval_seconds
    next_rec_at = start_mono + args.reconcile_interval_seconds
    next_tok_at = start_mono + args.token_refresh_interval_seconds

    sub_start = start_mono
    bkt_start = start_mono

    def new_agg() -> dict[str, Any]:
        return new_event_agg(include_latencies=True)

    sub_agg = new_agg()
    bkt_agg = new_agg()
    total_agg = new_event_agg(include_latencies=False)
    abort_reason: str | None = None
    token_refreshes = 0
    token_refresh_failures = 0
    pulses_log: list[dict[str, Any]] = []

    error_samples_count = 0
    error_samples_path = tel_dir / "error_samples.jsonl"
    live_status_path = tel_dir / "live_status.json"
    tok_lock = threading.Lock()
    obs_lock = threading.Lock()
    rec_lock = threading.Lock()

    def write_live_status(state: str = "running") -> None:
        elapsed = round(max(0.0, time.monotonic() - start_mono), 2)
        target_d = max(1, int(args.duration_seconds))
        doc = {
            "pid": os.getpid(),
            "state": state,
            "startedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start_wall)),
            "updatedAtUtc": sc.utc_iso(),
            "elapsedSeconds": elapsed,
            "targetDurationSeconds": int(args.duration_seconds),
            "progressPct": round(min(100.0, (elapsed / target_d) * 100.0), 2),
            "scale": args.scale,
            "gwPerSvcRps": gw_per_svc_rps,
            "totalRequests": total_agg["total"],
            "avgRps": round(total_agg["total"] / max(0.1, elapsed), 2),
            "s4xxUnexpected": total_agg["s4xxUnexpected"],
            "s5xxUnexpected": total_agg["s5xxUnexpected"],
            "transportErrors": total_agg["transportErr"],
            "ssiConflicts": total_agg["ssiConflicts"],
            "nonSsiAppErrors": total_agg["nonSsiAppErrors"],
            "tokenRefreshes": token_refreshes,
            "tokenRefreshFailures": token_refresh_failures,
            "pulsesCompleted": len([p for p in pulses_log if "endRelS" in p]),
            "abortReason": abort_reason,
        }
        tmp_path = tel_dir / f".live_status.{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, live_status_path)

    def record_event(agg: dict[str, Any], ev: tuple, keep_lat: bool = True) -> None:
        nonlocal error_samples_count
        grp, _, status = ev[:3]
        err_txt = ev[6] if len(ev) > 6 else None
        if not keep_lat and err_txt and error_samples_count < 1000:
            error_samples_count += 1
            with error_samples_path.open("a", encoding="utf-8") as efh:
                efh.write(json.dumps({"utc": sc.utc_iso(), "grp": grp, "status": status, "err": err_txt}, ensure_ascii=False) + "\n")
        classify_and_record_event(agg, ev, keep_lat=keep_lat)

    def flush_subwindow(now_m: float) -> None:
        nonlocal sub_agg, sub_start
        dur = max(0.1, now_m - sub_start)
        rec = {
            "tRelS": round(now_m - start_mono, 1),
            "utc": sc.utc_iso(),
            "durationS": round(dur, 2),
            "isPulse": sub_agg["pulseCount"] > 0,
            "total": sub_agg["total"],
            "rps": round(sub_agg["total"] / dur, 2),
            "readRps": round(sub_agg["readCount"] / dur, 2),
            "writeRps": round(sub_agg["writeCount"] / dur, 2),
            "ok": sub_agg["ok"],
            "s429Expected": sub_agg["s429Expected"],
            "s4xxUnexpected": sub_agg["s4xxUnexpected"],
            "s5xxUnexpected": sub_agg["s5xxUnexpected"],
            "s5xxSsiCascade": sub_agg["s5xxSsiCascade"],
            "transportErr": sub_agg["transportErr"],
            "appErrors": sub_agg["appErrors"],
            "ssiConflicts": sub_agg["ssiConflicts"],
            "nonSsiAppErrors": sub_agg["nonSsiAppErrors"],
            "latencyMs": sc.summarize_latencies(sub_agg["latencies"]),
            "byGroup": sub_agg["byGroup"],
        }
        with subwin_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        sub_agg = new_agg()
        sub_start = now_m

    def flush_bucket(now_m: float) -> dict[str, Any]:
        nonlocal bkt_agg, bkt_start
        dur = max(0.1, now_m - bkt_start)
        rec = {
            "tRelS": round(now_m - start_mono, 1),
            "utc": sc.utc_iso(),
            "durationS": round(dur, 2),
            "total": bkt_agg["total"],
            "rps": round(bkt_agg["total"] / dur, 2),
            "readRps": round(bkt_agg["readCount"] / dur, 2),
            "writeRps": round(bkt_agg["writeCount"] / dur, 2),
            "ok": bkt_agg["ok"],
            "s429Expected": bkt_agg["s429Expected"],
            "s4xxUnexpected": bkt_agg["s4xxUnexpected"],
            "s5xxUnexpected": bkt_agg["s5xxUnexpected"],
            "s5xxSsiCascade": bkt_agg["s5xxSsiCascade"],
            "transportErr": bkt_agg["transportErr"],
            "appErrors": bkt_agg["appErrors"],
            "ssiConflicts": bkt_agg["ssiConflicts"],
            "nonSsiAppErrors": bkt_agg["nonSsiAppErrors"],
            "latencyMs": sc.summarize_latencies(bkt_agg["latencies"]),
            "byGroup": bkt_agg["byGroup"],
            "byStatus": dict(bkt_agg["byStatus"]),
        }
        with buckets_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        bkt_agg = new_agg()
        bkt_start = now_m
        return rec

    bg_tasks: list[threading.Thread] = []

    def run_async_bg(fn) -> None:
        bg_tasks[:] = [t for t in bg_tasks if t.is_alive()]
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        bg_tasks.append(t)

    def refresh_tokens_job() -> None:
        nonlocal token_refreshes, token_refresh_failures
        if not tok_lock.acquire(blocking=False):
            return
        try:
            target_addr = str(
                args.target_address
                or manifest.get("targetAddress")
                or json.loads((state_dir / "bootstrap/soak-provision-summary.json").read_text(encoding="utf-8"))["targetAddress"]
            )
            cmd = [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "soak_provision.py"),
                "--state-dir",
                str(state_dir),
                "--target-address",
                target_addr,
                "--refresh-only",
            ]
            ok, cancelled, last_err = _run_interruptible_refresh(cmd, stop_evt)
            if ok:
                token_refreshes += 1
                return
            if not cancelled:
                token_refresh_failures += 1
                print(f"[token refresh error] {last_err}", file=sys.stderr)
        finally:
            tok_lock.release()

    def observe_job(label: str) -> None:
        nonlocal abort_reason
        if not obs_lock.acquire(blocking=False):
            return
        try:
            if stop_evt.is_set():
                return
            smp = soak_observer.collect_sample(state_dir, apm_url=args.apm_url, target_address=args.target_address, apps_db=args.apps_db, ssh_user=args.ssh_user, label=label)
            if smp["circuitBreaker"]["abort"]:
                abort_reason = _merge_abort_reason(abort_reason, ",".join(smp["circuitBreaker"]["reasons"]))
                stop_evt.set()
        except Exception as exc:
            print(f"[observer error] {exc}", file=sys.stderr)
        finally:
            obs_lock.release()

    def reconcile_job() -> None:
        if not rec_lock.acquire(blocking=False):
            return
        try:
            if stop_evt.is_set():
                return
            soak_reconciler.reconcile_once(state_dir, min_age_seconds=15.0)
        except Exception as exc:
            print(f"[reconciler error] {exc}", file=sys.stderr)
        finally:
            rec_lock.release()

    write_live_status("running")

    try:
        while not stop_evt.is_set():
            now_m = time.monotonic()
            if now_m >= end_mono:
                break

            # Pulse state machine
            if pulse_flag.value == 0 and now_m >= next_pulse_at and (end_mono - now_m) > (args.pulse_duration_seconds + 5):
                svc_i = pulse_count % len(GW_SERVICES_ORDER)
                pulse_svc_idx.value = svc_i
                pulse_flag.value = 1
                pulse_end_at = now_m + args.pulse_duration_seconds
                pulses_log.append({
                    "pulseIndex": pulse_count + 1,
                    "startRelS": round(now_m - start_mono, 1),
                    "targetGwService": GW_SERVICES_ORDER[svc_i],
                })
                pulse_count += 1
                next_pulse_at += args.pulse_interval_seconds
            elif pulse_flag.value == 1 and now_m >= pulse_end_at:
                pulse_flag.value = 0
                if pulses_log:
                    pulses_log[-1]["endRelS"] = round(now_m - start_mono, 1)

            if now_m >= next_tok_at:
                next_tok_at += args.token_refresh_interval_seconds
                run_async_bg(refresh_tokens_job)

            if now_m >= next_obs_at:
                next_obs_at += args.observe_interval_seconds
                run_async_bg(lambda lbl=f"t+{int(now_m - start_mono)}s": observe_job(lbl))

            if now_m >= next_rec_at:
                next_rec_at += args.reconcile_interval_seconds
                run_async_bg(reconcile_job)

            # Drain queue up to 0.25s
            deadline = min(now_m + 0.25, end_mono)
            while time.monotonic() < deadline:
                try:
                    batch = out_queue.get(timeout=0.1)
                except Exception:
                    break
                for ev in batch:
                    record_event(sub_agg, ev, keep_lat=True)
                    record_event(bkt_agg, ev, keep_lat=True)
                    record_event(total_agg, ev, keep_lat=False)

            now_m = time.monotonic()
            if (now_m - sub_start) >= 10.0:
                flush_subwindow(now_m)
            if (now_m - bkt_start) >= min(300.0, float(args.observe_interval_seconds)):
                b_rec = flush_bucket(now_m)
                write_live_status("running")
                if b_rec["s5xxUnexpected"] > args.max_5xx_per_bucket:
                    abort_reason = f"bucket_5xx_exceeded:{b_rec['s5xxUnexpected']}"
                    stop_evt.set()
                    break

    finally:
        pulse_flag.value = 0
        stop_evt.set()
        drain_end = time.monotonic() + 3.0
        while time.monotonic() < drain_end:
            try:
                batch = out_queue.get(timeout=0.1)
            except Exception:
                break
            for ev in batch:
                record_event(sub_agg, ev, keep_lat=True)
                record_event(bkt_agg, ev, keep_lat=True)
                record_event(total_agg, ev, keep_lat=False)

        now_m = time.monotonic()
        if sub_agg["total"] > 0:
            flush_subwindow(now_m)
        if bkt_agg["total"] > 0:
            flush_bucket(now_m)

        for p in procs:
            p.join(timeout=8.0)
            if p.is_alive():
                p.terminate()
                p.join(timeout=2.0)

        for t in bg_tasks:
            t.join(timeout=15.0)

        # Wait >=16s after final write so reconciler picks up final CreateEffect writes
        time.sleep(16.0)
        final_rec, final_obs, abort_reason = _run_final_shutdown_checks(
            state_dir,
            rec_lock=rec_lock,
            obs_lock=obs_lock,
            abort_reason=abort_reason,
            reconcile_fn=lambda: soak_reconciler.reconcile_once(state_dir, min_age_seconds=5.0),
            observe_fn=lambda: soak_observer.collect_sample(
                state_dir,
                apm_url=args.apm_url,
                target_address=args.target_address,
                apps_db=args.apps_db,
                ssh_user=args.ssh_user,
                label="final",
            ),
        )

        elapsed_s = round(time.monotonic() - start_mono, 2)
        summary = {
            "schemaVersion": "magic-soak.run-summary/v1",
            "startedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start_wall)),
            "finishedAtUtc": sc.utc_iso(),
            "elapsedSeconds": elapsed_s,
            "scale": args.scale,
            "gwPerSvcRps": gw_per_svc_rps,
            "aborted": abort_reason is not None,
            "abortReason": abort_reason,
            "totalRequests": total_agg["total"],
            "avgRps": round(total_agg["total"] / max(0.1, elapsed_s), 2),
            "readRequests": total_agg["readCount"],
            "writeRequests": total_agg["writeCount"],
            "okRequests": total_agg["ok"],
            "s429Expected": total_agg["s429Expected"],
            "s4xxUnexpected": total_agg["s4xxUnexpected"],
            "s5xxUnexpected": total_agg["s5xxUnexpected"],
            "s5xxSsiCascade": total_agg["s5xxSsiCascade"],
            "transportErrors": total_agg["transportErr"],
            "appErrors": total_agg["appErrors"],
            "ssiConflicts": total_agg["ssiConflicts"],
            "nonSsiAppErrors": total_agg["nonSsiAppErrors"],
            "byGroup": total_agg["byGroup"],
            "byStatus": dict(total_agg["byStatus"]),
            "pulses": pulses_log,
            "tokenRefreshes": token_refreshes,
            "tokenRefreshFailures": token_refresh_failures,
            "finalReconcilePassed": final_rec["allPassed"],
            "finalReconcileError": final_rec.get("error"),
            "finalCircuitBreaker": final_obs["circuitBreaker"],
        }
        (tel_dir / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        write_live_status("aborted" if abort_reason else "completed")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    return 2 if abort_reason is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
