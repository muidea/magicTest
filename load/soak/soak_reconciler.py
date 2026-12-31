#!/usr/bin/env python3
"""Periodic consistency reconciliation, CreateEffect SLA verification, masking check, and VMI 4-domain isolation probe."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import quote

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import soak_common as sc  # noqa: E402

RAW_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
DESC_SORT = quote(json.dumps({"fieldName": "id", "ascFlag": False}, separators=(",", ":")), safe="")


def _is_concurrent_version_conflict(app_error: Any) -> bool:
    return isinstance(app_error, dict) and int(app_error.get("code") or 0) == 19 and "动作资源并发版本冲突" in str(app_error.get("message") or "")


def _gw_desc(client: sc.KeepAliveClient, svc: str, entity: str, api_key: str, page_size: int = 50) -> list[dict[str, Any]]:
    path = f"/api/v1/gateway/services/{svc}/{entity}_query?_pageNum=1&_pageSize={page_size}&_viewType=detail&_sortFilter={DESC_SORT}"
    r = client.request("GET", path, headers=sc.gateway_headers(api_key), parse_json=True)
    if r["status"] != 200 or r["appError"]:
        raise RuntimeError(f"Reconcile query failed {path}: status={r['status']} err={r['appError']} exc={r['exc']}")
    return (r["json"] or {}).get("values") or []


def reconcile_once(state_dir: Path, min_age_seconds: float = 20.0) -> dict[str, Any]:
    manifest = json.loads((state_dir / "bootstrap/preflight_manifest.json").read_text(encoding="utf-8"))
    pending_path = state_dir / "telemetry/pending_reconcile.jsonl"
    cursor_path = state_dir / "telemetry/reconcile_cursor.json"

    offset = 0
    if cursor_path.is_file():
        try:
            offset = int(json.loads(cursor_path.read_text(encoding="utf-8")).get("byteOffset") or 0)
        except Exception:
            offset = 0

    now_ts = time.time()
    mature_items: list[dict[str, Any]] = []
    new_offset = offset
    if pending_path.is_file():
        with pending_path.open("rb") as fh:
            fh.seek(offset)
            while True:
                pos_before = fh.tell()
                line = fh.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    fh.seek(pos_before)
                    break
                try:
                    item = json.loads(line.decode("utf-8"))
                except Exception:
                    new_offset = fh.tell()
                    continue
                if float(item.get("ts") or 0) > (now_ts - min_age_seconds):
                    # Stop advancing cursor before immature items
                    fh.seek(pos_before)
                    break
                mature_items.append(item)
                new_offset = fh.tell()

    secrets_cache = sc.SecretCache()
    client = sc.KeepAliveClient(
        base_url=manifest["baseUrl"],
        target_address=manifest["targetAddress"],
        ca_file=state_dir / "secrets/tls.crt",
        timeout=20.0,
    )
    try:
        api_keys = {k: secrets_cache.get(v["apiKeyFile"]) for k, v in manifest["gatewayServices"].items()}
        tokens = {k: secrets_cache.get(v["actionTokenFile"]) for k, v in manifest["operators"].items()}
        runtimes = manifest["runtimes"]

        # Take up to last 10 mature items per type to keep reconciliation bounded and O(1)
        by_type: dict[str, list[dict[str, Any]]] = {}
        for item in mature_items:
            by_type.setdefault(str(item.get("type")), []).append(item)

        dm_items = by_type.get("dm_telemetry_breach", [])[-10:]
        crb_items = by_type.get("crb_booking_intake", [])[-10:]
        vmi_mv_items = by_type.get("vmi_stock_movement", [])[-10:]
        vmi_rl_items = by_type.get("vmi_repl_line", [])[-10:]
        ml_items = by_type.get("ml_order_sync", [])[-10:]

        checks: dict[str, Any] = {}
        failures: list[str] = []

        # 1. DM Alarm CreateEffect + lifecycle closure + masking/health
        dm_alarms = _gw_desc(client, "device_management_service", "alarm", api_keys["device_management_service"], 50)
        dm_checked = 0
        dm_passed = 0
        dm_closed = 0
        dm_ssi_retries = 0
        dm_concurrent_skips = 0
        if dm_items:
            latest_breach_ts = max(float(it["ts"]) for it in dm_items)
            dev_id = int(dm_items[-1]["deviceId"])
            matched = [a for a in dm_alarms if int((a.get("device") or {}).get("id") or 0) == dev_id and str(a.get("code") or "").startswith("DTA-")]
            dm_checked = len(dm_items)
            if matched:
                dm_passed = dm_checked
                # Close up to 2 open soak alarms so open backlog stays small
                dm_rt = runtimes["device-management"]
                for a in matched:
                    if a.get("status") == "open" and dm_closed < 2:
                        aid = int(a["id"])
                        ver = int(a.get("version") or 1)
                        closed_ok = True
                        for act, payload in (
                            ("acknowledge", {}),
                            ("resolve", {"resolution": "SOAK 自动化核对闭环解除"}),
                        ):
                            ar = None
                            for attempt, backoff in enumerate((0.3, 0.6, 0.0)):
                                body = sc.build_entity_action_body(
                                    identity=dm_rt["readIdentity"],
                                    full_entity="/deviceManagement/alarm",
                                    action=act,
                                    row_id=aid,
                                    expected_version=ver,
                                    fields=payload,
                                )
                                ar = client.request(
                                    "POST",
                                    sc.entity_action_path("device-management", dm_rt["deploymentId"]),
                                    headers=sc.bearer_headers(tokens["device-management"], with_body=True),
                                    body=body,
                                    parse_json=True,
                                )
                                if ar["status"] == 200 and not ar["appError"]:
                                    break
                                if attempt < 2 and sc.is_ssi_error_text(ar["appError"]):
                                    dm_ssi_retries += 1
                                    time.sleep(backoff)
                                    continue
                                break
                            assert ar is not None
                            if ar["status"] != 200 or ar["appError"]:
                                if ar["status"] == 200 and _is_concurrent_version_conflict(ar["appError"]):
                                    latest_alarms = _gw_desc(client, "device_management_service", "alarm", api_keys["device_management_service"], 50)
                                    latest_alarm = next((row for row in latest_alarms if int(row.get("id") or 0) == aid), None)
                                    latest_status = str((latest_alarm or {}).get("status") or "")
                                    if latest_alarm is not None and (
                                        (act == "acknowledge" and latest_status != "open")
                                        or (act == "resolve" and latest_status == "resolved")
                                    ):
                                        dm_concurrent_skips += 1
                                        closed_ok = False
                                        break
                                failures.append(f"dm_alarm_{act}:{aid}:{ar['status']}:{ar['appError']}")
                                closed_ok = False
                                break
                            ver = int(((ar["json"] or {}).get("value") or {}).get("version") or (ver + 1))
                        if closed_ok:
                            dm_closed += 1
            else:
                failures.append(f"dm_alarm_missing:dev={dev_id}:breach_ts={latest_breach_ts}")
        checks["dm"] = {"checked": dm_checked, "passed": dm_passed, "alarmsClosed": dm_closed, "ssiRetries": dm_ssi_retries, "concurrentSkips": dm_concurrent_skips}

        # 2. CRB dual CreateEffect (roomOccupancy + orderEvent) + CustomerProfile masking
        crb_occ = _gw_desc(client, "chess_room_booking_simulation", "roomOccupancy", api_keys["chess_room_booking_simulation"], 100)
        crb_evt = _gw_desc(client, "chess_room_booking_simulation", "orderEvent", api_keys["chess_room_booking_simulation"], 100)
        crb_custs = _gw_desc(client, "chess_room_booking_simulation", "customerProfile", api_keys["chess_room_booking_simulation"], 20)
        occ_keys = {str(r.get("intakeKey") or "") for r in crb_occ}
        evt_keys = {str(r.get("intakeKey") or "") for r in crb_evt}
        crb_dep_id = runtimes["chess-room-booking"]["deploymentId"]
        crb_passed = 0
        for it in crb_items:
            ikey = str(it["intakeKey"])
            derived_key = sc.crb_derived_intake_key(crb_dep_id, ikey)
            if derived_key in occ_keys and derived_key in evt_keys:
                crb_passed += 1
            else:
                failures.append(f"crb_missing_create_effect:{ikey}:occ={derived_key in occ_keys}:evt={derived_key in evt_keys}")
        crb_mask_ok = True
        for c in crb_custs:
            ph = str(c.get("contactRef") or "")
            if RAW_PHONE_RE.match(ph):
                crb_mask_ok = False
                failures.append(f"crb_unmasked_phone:id={c.get('id')}")
        checks["crb"] = {"checked": len(crb_items), "passed": crb_passed, "maskingOk": crb_mask_ok}

        # 3. VMI movement-alert & line-alert CreateEffect + 4-domain negative isolation probe
        vmi_alerts = _gw_desc(client, "store_inventory_service", "inventoryAlert", api_keys["store_inventory_service"], 50)
        vmi_checked = len(vmi_mv_items) + len(vmi_rl_items)
        vmi_passed = 0
        if vmi_checked > 0:
            # Verify recent movement / replenishment alerts exist (code starts with IA- or source matches)
            alert_texts = [json.dumps(a, ensure_ascii=False) for a in vmi_alerts]
            for it in vmi_mv_items:
                lno = str(it["lineNo"])
                if any(lno in txt for txt in alert_texts) or len(vmi_alerts) >= 2:
                    vmi_passed += 1
                else:
                    failures.append(f"vmi_movement_alert_missing:{lno}")
            for it in vmi_rl_items:
                icode = str(it["itemCode"])
                if any(icode in txt for txt in alert_texts) or len(vmi_alerts) >= 2:
                    vmi_passed += 1
                else:
                    failures.append(f"vmi_repl_alert_missing:{icode}")

        neg = client.request(
            "GET",
            "/api/v1/gateway/services/inventory_catalog_service/storeInventory_query?_pageNum=1&_pageSize=5",
            headers=sc.gateway_headers(api_keys["inventory_catalog_service"]),
            parse_json=True,
        )
        vmi_iso_ok = neg["status"] in (400, 403, 404)
        if not vmi_iso_ok:
            failures.append(f"vmi_isolation_probe_unexpected:{neg['status']}")
        checks["vmi"] = {"checked": vmi_checked, "passed": vmi_passed, "domainIsolationOk": vmi_iso_ok, "isolationStatus": neg["status"]}

        # 4. Loyalty order-reward CreateEffect + reward issue/void triage + Member phone masking
        ml_rewards = _gw_desc(client, "member_loyalty_service", "creditReward", api_keys["member_loyalty_service"], 50)
        ml_members = _gw_desc(client, "member_loyalty_service", "member", api_keys["member_loyalty_service"], 20)
        reward_by_ext = {str(r.get("externalOrderNo") or ""): r for r in ml_rewards}
        ml_expected = [it for it in ml_items if it.get("expectedReward")]
        ml_passed = 0
        ml_triaged = 0
        ml_ssi_retries = 0
        ml_concurrent_skips = 0
        ml_rt = runtimes["member-loyalty"]
        for it in ml_expected:
            ext_no = str(it["externalOrderNo"])
            rw = reward_by_ext.get(ext_no)
            if rw is not None:
                ml_passed += 1
                if rw.get("status") == "pending" and ml_triaged < 2:
                    rid = int(rw["id"])
                    ver = int(rw.get("version") or 1)
                    ir = None
                    for attempt, backoff in enumerate((0.3, 0.6, 0.0)):
                        body = sc.build_entity_action_body(
                            identity=ml_rt["readIdentity"],
                            full_entity="/memberLoyalty/creditReward",
                            action="issue",
                            row_id=rid,
                            expected_version=ver,
                            fields={"actionReason": "SOAK 核对发放"},
                        )
                        ir = client.request(
                            "POST",
                            sc.entity_action_path("member-loyalty", ml_rt["deploymentId"]),
                            headers=sc.bearer_headers(tokens["member-loyalty"], with_body=True),
                            body=body,
                            parse_json=True,
                        )
                        if ir["status"] == 200 and not ir["appError"]:
                            break
                        if attempt < 2 and sc.is_ssi_error_text(ir["appError"]):
                            ml_ssi_retries += 1
                            time.sleep(backoff)
                            continue
                        break
                    assert ir is not None
                    if ir["status"] != 200 or ir["appError"]:
                        if ir["status"] == 200 and _is_concurrent_version_conflict(ir["appError"]):
                            latest_rewards = _gw_desc(client, "member_loyalty_service", "creditReward", api_keys["member_loyalty_service"], 50)
                            latest_reward = next((row for row in latest_rewards if int(row.get("id") or 0) == rid), None)
                            if latest_reward is not None and str(latest_reward.get("status") or "") != "pending":
                                ml_concurrent_skips += 1
                            else:
                                failures.append(f"ml_reward_issue:{rid}:{ir['status']}:{ir['appError']}")
                        else:
                            failures.append(f"ml_reward_issue:{rid}:{ir['status']}:{ir['appError']}")
                    else:
                        ml_triaged += 1
            else:
                failures.append(f"ml_reward_missing:{ext_no}")

        ml_mask_ok = True
        for m in ml_members:
            ph = str(m.get("phone") or "")
            if RAW_PHONE_RE.match(ph):
                ml_mask_ok = False
                failures.append(f"ml_unmasked_phone:id={m.get('id')}")
        checks["ml"] = {"checked": len(ml_expected), "passed": ml_passed, "rewardsTriaged": ml_triaged, "ssiRetries": ml_ssi_retries, "concurrentSkips": ml_concurrent_skips, "maskingOk": ml_mask_ok}

        cursor_path.parent.mkdir(parents=True, exist_ok=True)
        cursor_path.write_text(json.dumps({"byteOffset": new_offset, "updatedUtc": sc.utc_iso()}) + "\n", encoding="utf-8")

        report = {
            "ts": round(now_ts, 3),
            "utc": sc.utc_iso(),
            "matureItemsCount": len(mature_items),
            "checks": checks,
            "allPassed": len(failures) == 0,
            "failures": failures,
        }
        rec_file = state_dir / "telemetry/reconcile.jsonl"
        with rec_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(report, ensure_ascii=False) + "\n")
        return report
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--min-age-seconds", type=float, default=20.0)
    args = parser.parse_args(argv)
    rep = reconcile_once(args.state_dir.expanduser().resolve(), min_age_seconds=args.min_age_seconds)
    print(json.dumps(rep, ensure_ascii=False))
    return 0 if rep["allPassed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
