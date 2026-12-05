"""Offline unit tests for member-loyalty 7-entity simulation plan, builtin blocks & derivation."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import simulation_tool


MOCK_GATEWAY_IDENTITY = {
    "namespace": "panel",
    "deploymentId": "11c3bc804c879d1bc74601703f001cd2",
    "installationId": 1042779181799681,
    "runtimeApplicationUuid": "b411754ba4b45c26bf09d85f4351e43f",
    "generation": 1,
    "executionEpoch": 1,
    "artifactDigest": "sha256:" + "b" * 64,
}
MOCK_ACTION_IDENTITY = {**MOCK_GATEWAY_IDENTITY, "installationId": "1042779181799681"}


def _load_entity_rules() -> dict[str, dict]:
    entities_dir = simulation_tool.MODEL_ROOT / "definition/application/entities"
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in entities_dir.glob("*.json")}


ENTITY_RULES = _load_entity_rules()


class _MockLoyaltyGatewayHandler(BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, format, *args):  # noqa: A002
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8"))

    def _send_json(self, code: int, doc: dict) -> None:
        raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth_gateway(self, svc_key: str) -> bool:
        state = self.__class__.state
        if svc_key != "member_loyalty_service" or self.headers.get("Authorization") != f"ApiKey {state['api_key']}":
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return False
        return True

    def do_GET(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_query"):
            svc_key, entity = parts[4], parts[5][: -len("_query")]
            if not self._auth_gateway(svc_key):
                return
            state["calls"].append(("GET", entity))
            rows = state["records"].get(entity, [])
            if entity == "member":
                rows = [{**r, "phone": "***已脱敏***"} for r in rows]
            self._send_json(200, {"values": rows, "pagination": {"total": len(rows)}})
            return

        if len(parts) == 7 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_get"):
            svc_key, entity, raw_id = parts[4], parts[5][: -len("_get")], parts[6]
            if not self._auth_gateway(svc_key):
                return
            rec = next((r for r in state["records"].get(entity, []) if str(r["id"]) == str(raw_id)), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{entity}:{raw_id} not found"}})
                return
            state["calls"].append(("GET_ONE", entity, int(rec["id"])))
            self._send_json(200, {"value": rec})
            return

        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        body = self._read_json()

        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_create"):
            svc_key, entity = parts[4], parts[5][: -len("_create")]
            if not self._auth_gateway(svc_key):
                return
            model = ENTITY_RULES.get(entity, {})
            caps = {c["key"]: c["enabled"] for c in model.get("serviceExpose", {}).get("capabilities", [])}
            if not caps.get("create", False):
                self._send_json(403, {"error": {"message": f"{entity}_create disabled"}})
                return
            for forbidden in ("createdAt", "createdBy", "updatedAt", "updatedBy"):
                if forbidden in body:
                    self._send_json(400, {"error": {"message": f"audit field {forbidden} rejected on create"}})
                    return
            for comp in (model.get("writeRules", {}).get("computed") or []):
                if comp.get("targetField") in body:
                    self._send_json(400, {"error": {"message": f"computed field {comp['targetField']} rejected on create"}})
                    return
            if entity == "member" and body.get("memberNo"):
                self._send_json(400, {"error": {"message": "codeGenerator memberNo rejected on create"}})
                return
            if entity == "creditLedger" and body.get("entryNo"):
                self._send_json(400, {"error": {"message": "codeGenerator entryNo rejected on create"}})
                return
            if entity == "creditReport" and body.get("reportCode"):
                self._send_json(400, {"error": {"message": "codeGenerator reportCode rejected on create"}})
                return
            if entity == "creditReport":
                earned = float(body.get("totalEarned") or 0.0)
                spent = float(body.get("totalSpent") or 0.0)
                if spent > earned:
                    self._send_json(400, {"error": {"message": "totalSpent must not exceed totalEarned"}})
                    return
                mid = int((body.get("memberId") or {}).get("id") or 0)
                pkey = str(body.get("periodKey") or "")
                for existing in state["records"].get("creditReport", []):
                    ex_mid = int((existing.get("memberId") or {}).get("id") or 0)
                    if ex_mid == mid and str(existing.get("periodKey") or "") == pkey:
                        self._send_json(409, {"error": {"message": "uq_ml_report_member_period violated"}})
                        return

            state["calls"].append(("POST", entity))
            new_id = state["next_id"]
            state["next_id"] += 1
            record = {
                "id": new_id,
                "version": 1,
                **body,
                "createdAt": "2026-11-01T00:00:00Z",
                "createdBy": "apikey:ml-sim",
            }
            if not model.get("writeRules", {}).get("appendOnly"):
                record["updatedAt"] = "2026-11-01T00:00:00Z"
                record["updatedBy"] = "apikey:ml-sim"
            if entity == "creditReport":
                record["currentBalance"] = round(float(record.get("totalEarned") or 0.0) - float(record.get("totalSpent") or 0.0), 2)
            wr_state = model.get("writeRules", {}).get("state")
            if wr_state and not record.get(wr_state["field"]):
                record[wr_state["field"]] = wr_state["initial"]
            if entity == "member":
                if state.get("omit_member_no"):
                    record["memberNo"] = ""
                else:
                    record["memberNo"] = f"ML-20261202-{new_id:04d}"
            if entity == "creditLedger":
                record["entryNo"] = f"CL-20261202-{new_id:04d}"
            if entity == "creditReport":
                record["reportCode"] = f"CR-20261202-{new_id:04d}"
            state["records"].setdefault(entity, []).append(record)
            if entity == "loyaltyOrderSync" and float(body.get("orderAmount") or 0) >= 100.0:
                amt = float(body.get("orderAmount") or 0)
                tier = "bonus" if amt >= 1000.0 else "standard"
                mult = 0.10 if amt >= 1000.0 else 0.05
                pts = max(1.0, round(amt * mult, 2))
                state["records"].setdefault("creditReward", []).append({
                    "id": 9000 + new_id,
                    "version": 1,
                    "rewardCode": f"ML-RW-mockdep-{body['syncNo']}",
                    "memberId": body["memberId"],
                    "policyId": body["policyId"],
                    "externalStoreCode": body["externalStoreCode"],
                    "externalOrderNo": body["externalOrderNo"],
                    "rewardTier": tier,
                    "rewardPoints": pts,
                    "status": "pending",
                    "message": f"门店 {body['externalStoreCode']} 订单 {body['externalOrderNo']} 消费 {amt:.2f} 达成 {tier} 奖励 {pts:.2f} 积分",
                    "createdAt": "2026-11-01T00:01:00Z",
                    "createdBy": "scripteffect:loyalty.calculateReward",
                    "updatedAt": "2026-11-01T00:01:00Z",
                    "updatedBy": "scripteffect:loyalty.calculateReward",
                })
            self._send_json(
                200,
                {
                    "value": record,
                    "receipt": {
                        "apiVersion": "magic.entity-value-write/v1",
                        "identity": MOCK_GATEWAY_IDENTITY,
                        "id": new_id,
                        "version": 1,
                    },
                },
            )
            return

        if parsed.path == "/api/v1/apps/entity/action/execute/":
            if self.headers.get("Authorization") != f"Bearer {state['action_token']}":
                self._send_json(401, {"error": {"message": "invalid bearer token"}})
                return
            qs = parse_qs(parsed.query)
            if qs.get("application") != ["member-loyalty"] or qs.get("deploymentId") != [MOCK_ACTION_IDENTITY["deploymentId"]]:
                self._send_json(400, {"error": {"message": f"invalid scope query: {qs}"}})
                return
            if body.get("identity") != MOCK_ACTION_IDENTITY:
                self._send_json(200, {"error": {"code": 4, "message": "invalid identity"}})
                return
            if state.get("force_action_error"):
                self._send_json(200, {"error": {"code": 4, "message": "simulated HTTP 200 action failure"}})
                return

            ent_name = str(body.get("entity") or "").rsplit("/", 1)[-1]
            act_name = body.get("action")
            rec_id = int(body.get("id") or 0)
            expected = int(body.get("expectedVersion") or 0)

            model = ENTITY_RULES.get(ent_name, {})
            act_rule = next((a for a in model.get("writeRules", {}).get("actions", []) if a["key"] == act_name), None)
            if act_rule is None:
                self._send_json(400, {"error": {"message": f"unknown action {ent_name}.{act_name}"}})
                return
            req_field_map = {f["name"]: f["value"] for f in (body.get("fields") or [])}
            declared_inputs = list(act_rule.get("inputFields") or [])
            if set(req_field_map) != set(declared_inputs):
                self._send_json(400, {"error": {"message": f"inputFields mismatch on {ent_name}.{act_name}"}})
                return
            for req_nb in (act_rule.get("nonBlankInputs") or []):
                if not str(req_nb and req_field_map.get(req_nb) or "").strip():
                    self._send_json(400, {"error": {"message": f"nonBlankInput {req_nb} missing"}})
                    return

            rec = next((r for r in state["records"].get(ent_name, []) if r["id"] == rec_id), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{ent_name}:{rec_id} not found"}})
                return
            if int(rec["version"]) != expected:
                self._send_json(409, {"error": {"message": f"version conflict on {ent_name}:{rec_id}"}})
                return
            allowed_from = act_rule.get("fromStates") or ([act_rule["from"]] if act_rule.get("from") else [])
            if str(rec.get("status") or "") not in allowed_from:
                self._send_json(400, {"error": {"message": f"illegal state {rec.get('status')} for {ent_name}.{act_name}"}})
                return

            new_status = act_rule["to"]
            rec["version"] += 1
            rec["status"] = new_status
            rec[act_rule["timeField"]] = "2026-11-01T00:05:00Z"
            rec[act_rule["subjectField"]] = "account:ml-sim-operator"
            rec["updatedAt"] = "2026-11-01T00:05:00Z"
            rec["updatedBy"] = "account:ml-sim-operator"
            for k, v in req_field_map.items():
                rec[k] = v
            if ent_name == "creditReward" and act_name in ("issue", "void"):
                mid_val = rec.get("memberId")
                mid = int(mid_val.get("id") if isinstance(mid_val, dict) else (mid_val or 0))
                mrec = next((r for r in state["records"].get("member", []) if int(r["id"]) == mid), None)
                if mrec is not None:
                    delta = float(rec.get("rewardPoints") or 0.0)
                    if act_name == "void":
                        delta = -delta
                    mrec["pointsBalance"] = max(0.0, round(float(mrec.get("pointsBalance") or 0.0) + delta, 2))
                    mrec["version"] = int(mrec.get("version") or 1) + 1
                    mrec["updatedAt"] = "2026-11-01T00:05:00Z"
                    mrec["updatedBy"] = "scriptaction:loyalty.applyRewardAction"

            state["action_calls"].append((ent_name, act_name, rec_id))
            self._send_json(
                200,
                {
                    "value": {
                        "apiVersion": "magic.entity-action/v1",
                        "operationId": body.get("operationId"),
                        "identity": MOCK_ACTION_IDENTITY,
                        "entity": body.get("entity"),
                        "action": act_name,
                        "id": str(rec_id),
                        "version": str(expected + 1),
                        "state": new_status,
                    }
                },
            )
            return

        self._send_json(404, {"error": {"message": "not found"}})

    def do_PUT(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        body = self._read_json()
        if len(parts) == 7 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_update"):
            svc_key, entity, raw_id = parts[4], parts[5][: -len("_update")], parts[6]
            if not self._auth_gateway(svc_key):
                return
            model = ENTITY_RULES.get(entity, {})
            wr = model.get("writeRules", {})
            if wr.get("appendOnly"):
                self._send_json(403, {"error": {"message": f"appendOnly entity {entity} cannot be updated"}})
                return
            for imm in (wr.get("immutable") or []):
                if imm in body:
                    self._send_json(400, {"error": {"message": f"immutable field {imm} passed on update"}})
                    return
            rec = next((r for r in state["records"].get(entity, []) if str(r["id"]) == str(raw_id)), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{entity}:{raw_id} not found"}})
                return
            if int(body.get("version") or 0) != int(rec["version"]):
                self._send_json(409, {"error": {"message": "version mismatch on update"}})
                return
            if "status" in body:
                ed_trans = (wr.get("state") or {}).get("editableTransitions") or []
                cur = rec.get("status")
                if not any(t["from"] == cur and t["to"] == body["status"] for t in ed_trans):
                    self._send_json(400, {"error": {"message": f"illegal editable transition {cur} -> {body['status']}"}})
                    return
            for k, v in body.items():
                if k != "version":
                    rec[k] = v
            if entity == "creditReport":
                rec["currentBalance"] = round(float(rec.get("totalEarned") or 0.0) - float(rec.get("totalSpent") or 0.0), 2)
            rec["updatedAt"] = "2026-11-01T00:03:00Z"
            rec["updatedBy"] = "apikey:ml-sim"
            rec["version"] += 1
            state["calls"].append(("PUT", entity, int(rec["id"])))
            self._send_json(
                200,
                {
                    "value": rec,
                    "receipt": {
                        "apiVersion": "magic.entity-value-write/v1",
                        "identity": MOCK_GATEWAY_IDENTITY,
                        "id": rec["id"],
                        "version": rec["version"],
                    },
                },
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})


def _start_mock_server(state: dict) -> tuple[HTTPServer, str]:
    _MockLoyaltyGatewayHandler.state = state
    server = HTTPServer(("127.0.0.1", 0), _MockLoyaltyGatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _write_secrets(tmp_path: Path, state: dict) -> tuple[Path, Path]:
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700, exist_ok=True)
    kpath = sec_dir / "ml.key"
    kpath.write_text(state["api_key"] + "\n", encoding="utf-8")
    os.chmod(kpath, 0o600)
    tpath = sec_dir / "operator.token"
    tpath.write_text(state["action_token"] + "\n", encoding="utf-8")
    os.chmod(tpath, 0o600)
    return kpath, tpath


class MemberLoyaltySimulationToolTests(unittest.TestCase):
    def test_service_entities_match_model(self):
        simulation_tool.validate_service_entities()
        self.assertEqual(len(simulation_tool.LOYALTY_SERVICE_DEF["entities"]), 7)

    def test_plan_determinism_and_vmi_store_codes(self):
        first = simulation_tool.simulation_plan("2026-11-01T00:00:00Z", "MLFIXED", vmi_store_codes="ST-A,ST-B")
        second = simulation_tool.simulation_plan("2026-11-01T08:00:00+08:00", "MLFIXED", vmi_store_codes="ST-A,ST-B")
        self.assertEqual(first, second)
        self.assertEqual(first["externalStoreCodes"], ["ST-A", "ST-B"])
        self.assertEqual(len(first["creates"]), 9)
        self.assertEqual(len(first["actions"]), 5)

        replay = simulation_tool.simulation_plan("2026-11-01T00:00:00Z", "MLRPL1", mode="replay", vmi_store_codes="ST-A,ST-B")
        covered = {(a["entity"], a["action"]) for a in replay["actions"]} | {
            (a["entity"], a["action"]) for a in replay["rewardTriageSteps"]
        }
        self.assertEqual(len(covered), 9)
        self.assertEqual(replay["expectedRewardCount"], 3)
        self.assertGreaterEqual(len(replay["updateSteps"]), 6)

        live_a = simulation_tool.simulation_plan(mode="live-stream")
        live_b = simulation_tool.simulation_plan(mode="live-stream")
        self.assertNotEqual(live_a["runId"], live_b["runId"])
        now_utc = simulation_tool.datetime.now(simulation_tool.timezone.utc)
        for step in live_a["creates"]:
            occ = step["values"].get("occurredAt")
            if occ is not None:
                self.assertLessEqual(simulation_tool.parse_utc(occ), now_utc)

    def test_inspect_run_verify_with_mock_gateway(self):
        state = {
            "api_key": "secret-loyalty-key",
            "action_token": "tok-loyalty-operator",
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 200,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="ml-sim-test-") as tmp:
                tmp_path = Path(tmp)
                kpath, tpath = _write_secrets(tmp_path, state)
                plan_path = tmp_path / "plan.json"
                state_dir = tmp_path / "state"
                svc_url = f"{base}/api/v1/gateway/services/member_loyalty_service"

                self.assertEqual(
                    simulation_tool.main(["--anchor-utc", "2026-11-01T00:00:00Z", "--run-id", "TESTML", "--vmi-store-codes", "VMI-S1,VMI-S2", "--output", str(plan_path), "plan"]),
                    0,
                )
                self.assertEqual(
                    simulation_tool.main(["--service-url", svc_url, "--api-key-file", str(kpath), "inspect"]),
                    0,
                )
                self.assertEqual(
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-url", svc_url,
                        "--api-key-file", str(kpath),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tpath),
                        "--state-dir", str(state_dir),
                        "run",
                    ]),
                    0,
                )
                self.assertEqual(len([c for c in state["calls"] if c[0] == "POST"]), 9)
                self.assertEqual(len(state["action_calls"]), 5)
                self.assertTrue(state["records"]["member"][0]["memberNo"].startswith("ML-"))
                self.assertTrue(all(r["entryNo"].startswith("CL-") for r in state["records"]["creditLedger"]))
                self.assertTrue(all(r["reportCode"].startswith("CR-") for r in state["records"]["creditReport"]))
                self.assertEqual(
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-url", svc_url,
                        "--api-key-file", str(kpath),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tpath),
                        "--state-dir", str(state_dir),
                        "--wait-seconds", "5",
                        "verify",
                    ]),
                    0,
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_replay_full_9_actions_updates_masking_reward_triage_and_probes(self):
        state = {
            "api_key": "secret-loyalty-key",
            "action_token": "tok-loyalty-operator",
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 300,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="ml-replay-test-") as tmp:
                tmp_path = Path(tmp)
                kpath, tpath = _write_secrets(tmp_path, state)
                plan_path = tmp_path / "replay-plan.json"
                state_dir = tmp_path / "state"
                svc_url = f"{base}/api/v1/gateway/services/member_loyalty_service"

                self.assertEqual(
                    simulation_tool.main([
                        "--mode", "replay",
                        "--anchor-utc", "2026-11-01T00:00:00Z",
                        "--run-id", "ML9ACT",
                        "--vmi-store-codes", "VMI-S1,VMI-S2",
                        "--output", str(plan_path),
                        "plan",
                    ]),
                    0,
                )
                run_args = [
                    "--mode", "replay",
                    "--plan", str(plan_path),
                    "--service-url", svc_url,
                    "--api-key-file", str(kpath),
                    "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                    "--action-token-file", str(tpath),
                    "--state-dir", str(state_dir),
                    "--reward-wait-seconds", "5",
                    "run",
                ]
                self.assertEqual(simulation_tool.main(run_args), 0)

                executed_pairs = {(ent, act) for ent, act, _ in state["action_calls"]}
                expected_9 = {
                    (ent, act["key"])
                    for ent, doc in ENTITY_RULES.items()
                    for act in doc.get("writeRules", {}).get("actions", [])
                    if str(act.get("to") or "").strip()
                }
                self.assertEqual(executed_pairs, expected_9)
                self.assertEqual(len(executed_pairs), 9)

                # All 3 reward statuses (pending/issued/voided) and both tiers (standard/bonus)
                reward_statuses = {r["status"] for r in state["records"]["creditReward"]}
                self.assertEqual(reward_statuses, {"pending", "issued", "voided"})
                reward_tiers = {r["rewardTier"] for r in state["records"]["creditReward"]}
                self.assertEqual(reward_tiers, {"standard", "bonus"})
                # PUT updates exercised
                self.assertEqual(len([c for c in state["calls"] if c[0] == "PUT"]), 6)

                verify_res = simulation_tool.verify_plan(
                    type("Args", (), {
                        "plan": str(plan_path),
                        "service_map": None,
                        "service_url": svc_url,
                        "api_key_file": str(kpath),
                        "state_dir": str(state_dir),
                        "action_url": f"{base}/api/v1/apps/entity/action/execute/",
                        "action_token_file": str(tpath),
                        "ca_file": None,
                        "trust_leaf": False,
                        "wait_seconds": 5,
                    })()
                )
                self.assertTrue(all(p == "***已脱敏***" for p in verify_res["maskedPhones"]))
                self.assertEqual(verify_res["readback"]["updatesVerified"], 6)
                self.assertEqual(verify_res["readback"]["actionsVerified"], 13)
                self.assertEqual(
                    set(verify_res["negativeProbes"].keys()),
                    {
                        "derivedReadonlyRewardCreate",
                        "duplicateReportMemberPeriod",
                        "forgedComputedCurrentBalance",
                        "creditReportNegativeBalance",
                        "forgedAuditCreatedAt",
                        "forgedCodeGeneratorMemberNo",
                        "appendOnlyOrderSyncUpdate",
                        "immutableMemberNoUpdate",
                        "staleVersionAction",
                        "terminalStateAction",
                    },
                )

                # Idempotent resume issues zero extra writes
                before_calls = len(state["calls"])
                before_actions = len(state["action_calls"])
                self.assertEqual(simulation_tool.main(run_args), 0)
                self.assertEqual(len(state["calls"]), before_calls)
                self.assertEqual(len(state["action_calls"]), before_actions)
        finally:
            server.shutdown()
            server.server_close()

    def test_missing_code_generator_member_no_fails(self):
        state = {
            "api_key": "secret-loyalty-key",
            "action_token": "tok-loyalty-operator",
            "omit_member_no": True,
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 200,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="ml-nomno-") as tmp:
                tmp_path = Path(tmp)
                kpath, tpath = _write_secrets(tmp_path, state)
                plan_path = tmp_path / "plan.json"
                state_dir = tmp_path / "state"
                simulation_tool.main(["--anchor-utc", "2026-11-01T00:00:00Z", "--run-id", "NOMNO", "--output", str(plan_path), "plan"])
                with self.assertRaisesRegex(simulation_tool.Failure, "missing codeGenerator ML- memberNo"):
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-url", f"{base}/api/v1/gateway/services/member_loyalty_service",
                        "--api-key-file", str(kpath),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tpath),
                        "--state-dir", str(state_dir),
                        "run",
                    ])
        finally:
            server.shutdown()
            server.server_close()

    def test_action_http_200_error_envelope_leaves_journal_clean(self):
        state = {
            "api_key": "secret-loyalty-key",
            "action_token": "tok-loyalty-operator",
            "force_action_error": True,
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 200,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="ml-sim-err-") as tmp:
                tmp_path = Path(tmp)
                kpath, tpath = _write_secrets(tmp_path, state)
                plan_path = tmp_path / "plan.json"
                state_dir = tmp_path / "state"
                simulation_tool.main(["--anchor-utc", "2026-11-01T00:00:00Z", "--run-id", "MLERR", "--output", str(plan_path), "plan"])
                with self.assertRaisesRegex(simulation_tool.Failure, "simulated HTTP 200 action failure"):
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-url", f"{base}/api/v1/gateway/services/member_loyalty_service",
                        "--api-key-file", str(kpath),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tpath),
                        "--state-dir", str(state_dir),
                        "run",
                    ])
                journal = json.loads((state_dir / "journal.json").read_text(encoding="utf-8"))
                self.assertEqual(journal["actions"], [])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
