"""Offline unit tests for VMI 4-domain 12-entity simulation plan, routing, isolation & verification."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import simulation_tool


MOCK_GATEWAY_IDENTITY = {
    "namespace": "panel",
    "deploymentId": "00c3bc804c879d1bc74601703f001cd2",
    "installationId": 1042779181799680,
    "runtimeApplicationUuid": "ebd1c00f04e76565e68815d35cd78e2a",
    "generation": 1,
    "executionEpoch": 1,
    "artifactDigest": "sha256:" + "a" * 64,
}
MOCK_ACTION_IDENTITY = {
    **MOCK_GATEWAY_IDENTITY,
    "installationId": "1042779181799680",
}


def _load_entity_rules() -> dict[str, dict]:
    entities_dir = simulation_tool.MODEL_ROOT / "definition/application/entities"
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in entities_dir.glob("*.json")}


ENTITY_RULES = _load_entity_rules()


class _MockDomainGatewayHandler(BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, format, *args):  # noqa: A002
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, code: int, doc: dict) -> None:
        raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth_gateway(self, svc_key: str) -> bool:
        state = self.__class__.state
        if self.headers.get("Authorization") != f"ApiKey {state['keys'].get(svc_key)}":
            self._send_json(401, {"error": {"message": "API key is inactive or invalid"}})
            return False
        return True

    def do_GET(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        # /api/v1/gateway/services/<svc_key>/<entity>_query
        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_query"):
            svc_key, entity = parts[4], parts[5][: -len("_query")]
            if not self._auth_gateway(svc_key):
                return
            state["calls"].append(("GET", svc_key, entity))
            allowed = state["allowed_entities"].get(svc_key, set())
            if entity not in allowed:
                self._send_json(400, {"error": {"code": 4, "message": "request method or path is not declared in published service contract"}})
                return
            rows = state["records"].get(entity, [])
            self._send_json(200, {"values": rows, "pagination": {"total": len(rows)}})
            return

        # /api/v1/gateway/services/<svc_key>/<entity>_get/<id>
        if len(parts) == 7 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_get"):
            svc_key, entity, raw_id = parts[4], parts[5][: -len("_get")], parts[6]
            if not self._auth_gateway(svc_key):
                return
            if entity not in state["allowed_entities"].get(svc_key, set()):
                self._send_json(404, {"error": {"message": f"entity {entity} not bound to {svc_key}"}})
                return
            rec = next((r for r in state["records"].get(entity, []) if str(r["id"]) == str(raw_id)), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{entity}:{raw_id} not found"}})
                return
            state["calls"].append(("GET_ONE", svc_key, entity, int(rec["id"])))
            self._send_json(200, {"value": rec})
            return

        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        body = self._read_json()

        # /api/v1/gateway/services/<svc_key>/<entity>_create
        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_create"):
            svc_key, entity = parts[4], parts[5][: -len("_create")]
            if not self._auth_gateway(svc_key):
                return
            if entity not in state["allowed_entities"].get(svc_key, set()):
                self._send_json(404, {"error": {"message": f"entity {entity} not bound to {svc_key}"}})
                return
            model = ENTITY_RULES.get(entity, {})
            caps = {c["key"]: c["enabled"] for c in model.get("serviceExpose", {}).get("capabilities", [])}
            if not caps.get("create", False):
                self._send_json(403, {"error": {"message": f"{entity}_create disabled"}})
                return
            for forbidden_audit in ("createdAt", "createdBy", "updatedAt", "updatedBy"):
                if forbidden_audit in body:
                    self._send_json(400, {"error": {"message": f"manual audit field {forbidden_audit} rejected on {entity}_create"}})
                    return
            for comp in (model.get("writeRules", {}).get("computed") or []):
                if comp.get("targetField") in body:
                    self._send_json(400, {"error": {"message": f"computed field {comp['targetField']} rejected on create"}})
                    return
            if entity == "consignmentNote" and body.get("noteNo"):
                self._send_json(400, {"error": {"message": "codeGenerator noteNo rejected on create"}})
                return
            if entity == "replenishmentOrder" and body.get("orderNo"):
                self._send_json(400, {"error": {"message": "codeGenerator orderNo rejected on create"}})
                return
            if entity == "shelf" and int(body.get("usedCapacity", 0)) > int(body.get("capacity", 0)):
                self._send_json(400, {"error": {"message": "usedCapacity must be <= capacity"}})
                return
            if entity in ("store", "storeInventory") and body.get("shelfIds"):
                wh_id = int(body["warehouseId"]["id"])
                shelves = {r["id"]: r for r in state["records"].get("shelf", [])}
                for sref in body["shelfIds"]:
                    sh = shelves.get(int(sref["id"]))
                    if not sh or int(sh["warehouseId"]["id"]) != wh_id:
                        self._send_json(409, {"error": {"message": "shelfIds must belong to the same warehouseId"}})
                        return
            for fname, fval in body.items():
                if fname.endswith("Id"):
                    assert isinstance(fval, dict) and isinstance(fval.get("id"), int), f"{fname} must be {{id: int}}: {fval}"
                elif fname.endswith("Ids"):
                    assert isinstance(fval, list) and all(isinstance(x, dict) and isinstance(x.get("id"), int) for x in fval)

            state["calls"].append(("POST", svc_key, entity))
            new_id = state["next_id"]
            state["next_id"] += 1
            record = {
                "id": new_id,
                "version": 1,
                **body,
                "createdAt": "2026-11-01T00:00:00Z",
                "createdBy": f"apikey:{svc_key}",
            }
            if not model.get("writeRules", {}).get("appendOnly"):
                record["updatedAt"] = "2026-11-01T00:00:00Z"
                record["updatedBy"] = f"apikey:{svc_key}"
            if entity == "replenishmentLine":
                record["subtotal"] = round(int(record.get("quantity") or 0) * float(record.get("unitPrice") or 0.0), 2)
            wr_state = model.get("writeRules", {}).get("state")
            if wr_state and not record.get(wr_state["field"]):
                record[wr_state["field"]] = wr_state["initial"]
            if entity == "consignmentNote":
                record["noteNo"] = f"CN-20261202-{new_id:04d}"
            if entity == "replenishmentOrder":
                record["orderNo"] = f"RO-20261202-{new_id:04d}"
            state["records"].setdefault(entity, []).append(record)
            if entity == "stockMovement" and (
                (body.get("direction") == "in" and int(body.get("quantity") or 0) >= 100)
                or (body.get("direction") == "out" and int(body.get("quantity") or 0) >= 50)
                or float(body.get("quantity") or 0) * float(body.get("unitPrice") or 0) >= 5000
            ):
                qty = int(body.get("quantity") or 0)
                price = float(body.get("unitPrice") or 0)
                sev = "critical" if qty >= 500 or qty * price >= 20000 else "warning"
                aid = 9000 + new_id
                state["records"].setdefault("inventoryAlert", []).append({
                    "id": aid,
                    "version": 1,
                    "alertCode": f"VMI-MV-mockdep-{body['lineNo']}",
                    "storeId": body["storeId"],
                    "inventoryId": body["inventoryId"],
                    "severity": sev,
                    "status": "open",
                    "hitCount": 1,
                    "message": f"流水 {body['lineNo']} 触发告警",
                    "source": "stockMovement",
                    "createdAt": "2026-11-01T00:01:00Z",
                    "createdBy": "scripteffect:stockMovement.alert",
                    "updatedAt": "2026-11-01T00:01:00Z",
                    "updatedBy": "scripteffect:stockMovement.alert",
                })
            if entity == "replenishmentLine" and float(record.get("subtotal") or 0) >= 1000:
                sub = float(record.get("subtotal") or 0)
                sev = "critical" if sub >= 5000 else "warning"
                aid = 9000 + new_id
                state["records"].setdefault("inventoryAlert", []).append({
                    "id": aid,
                    "version": 1,
                    "alertCode": f"VMI-RL-mockdep-{body['itemCode']}",
                    "storeId": body["storeId"],
                    "inventoryId": body["inventoryId"],
                    "severity": sev,
                    "status": "open",
                    "message": f"补货明细 {body['itemCode']} 触发预警",
                    "source": "replenishmentLine",
                    "createdAt": "2026-11-01T00:01:00Z",
                    "createdBy": "scripteffect:replenishmentLine.alert",
                    "updatedAt": "2026-11-01T00:01:00Z",
                    "updatedBy": "scripteffect:replenishmentLine.alert",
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
            if qs.get("application") != ["vendor-managed-inventory"] or qs.get("deploymentId") != [MOCK_ACTION_IDENTITY["deploymentId"]]:
                self._send_json(400, {"error": {"message": f"missing/invalid scope query: {qs}"}})
                return
            if body.get("identity") != MOCK_ACTION_IDENTITY:
                self._send_json(200, {"error": {"code": 4, "message": "业务动作请求或精确身份无效"}})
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

            req_fields = body.get("fields") or []
            req_field_map = {f["name"]: f["value"] for f in req_fields}
            declared_inputs = list(act_rule.get("inputFields") or [])
            if set(req_field_map) != set(declared_inputs):
                self._send_json(400, {"error": {"message": f"inputFields mismatch on {ent_name}.{act_name}: expected {declared_inputs}, got {list(req_field_map)}"}})
                return
            for req_nonblank in (act_rule.get("nonBlankInputs") or []):
                if not str(req_field_map.get(req_nonblank) or "").strip():
                    self._send_json(400, {"error": {"message": f"nonBlankInput {req_nonblank} missing"}})
                    return

            rec = next((r for r in state["records"].get(ent_name, []) if r["id"] == rec_id), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{ent_name}:{rec_id} not found"}})
                return
            if int(rec["version"]) != expected:
                self._send_json(409, {"error": {"message": f"version conflict on {ent_name}:{rec_id}: expected {expected}, actual {rec['version']}"}})
                return
            allowed_from = act_rule.get("fromStates") or ([act_rule["from"]] if act_rule.get("from") else [])
            if str(rec.get("status") or "") not in allowed_from:
                self._send_json(400, {"error": {"message": f"illegal state {rec.get('status')} for {ent_name}.{act_name}"}})
                return

            new_status = act_rule["to"]
            rec["version"] += 1
            rec["status"] = new_status
            rec[act_rule["timeField"]] = "2026-11-01T00:05:00Z"
            rec[act_rule["subjectField"]] = "account:vendor-managed-inventory-sim-operator"
            rec["updatedAt"] = "2026-11-01T00:05:00Z"
            rec["updatedBy"] = "account:vendor-managed-inventory-sim-operator"
            for in_name, in_val in req_field_map.items():
                rec[in_name] = in_val
            if ent_name == "replenishmentOrder" and act_name == "complete":
                for line in state["records"].get("replenishmentLine", []):
                    oid = (line.get("orderId") or {}).get("id") if isinstance(line.get("orderId"), dict) else line.get("orderId")
                    if int(oid or 0) == rec_id:
                        iid = (line.get("inventoryId") or {}).get("id") if isinstance(line.get("inventoryId"), dict) else line.get("inventoryId")
                        inv_rec = next((r for r in state["records"].get("storeInventory", []) if int(r["id"]) == int(iid or 0)), None)
                        if inv_rec is not None:
                            qty = int(line.get("quantity") or 0)
                            inv_rec["stockCount"] = int(inv_rec.get("stockCount") or 0) + qty
                            inv_rec["version"] = int(inv_rec.get("version") or 1) + 1
                            inv_rec["updatedAt"] = "2026-11-01T00:05:00Z"
                            inv_rec["updatedBy"] = "scriptaction:replenishmentOrder.complete"
                            if inv_rec.get("status") in ("low_stock", "out_of_stock") and int(inv_rec["stockCount"]) > int(inv_rec.get("safetyStock") or 0):
                                inv_rec["status"] = "on_shelf"
                                inv_rec["restockedAt"] = "2026-11-01T00:05:00Z"
                                inv_rec["restockedBy"] = "scriptaction:replenishmentOrder.complete"
                                inv_rec["version"] = int(inv_rec.get("version") or 1) + 1
                            shelf_ids = inv_rec.get("shelfIds") or []
                            if shelf_ids:
                                first_sid = (shelf_ids[0].get("id") if isinstance(shelf_ids[0], dict) else shelf_ids[0])
                                shelf_rec = next((s for s in state["records"].get("shelf", []) if int(s["id"]) == int(first_sid or 0)), None)
                                if shelf_rec is not None and shelf_rec.get("status") == "active":
                                    remain = int(shelf_rec.get("capacity") or 0) - int(shelf_rec.get("usedCapacity") or 0)
                                    inc = min(qty, max(0, remain))
                                    if inc > 0:
                                        shelf_rec["usedCapacity"] = int(shelf_rec.get("usedCapacity") or 0) + inc
                                        shelf_rec["version"] = int(shelf_rec.get("version") or 1) + 1
                                        shelf_rec["updatedAt"] = "2026-11-01T00:05:00Z"
                                        shelf_rec["updatedBy"] = "scriptaction:replenishmentOrder.complete"

            state["action_calls"].append((body.get("entity"), act_name, body.get("id")))
            self._send_json(
                200,
                {
                    "value": {
                        "apiVersion": "magic.entity-action/v1",
                        "operationId": body.get("operationId"),
                        "identity": MOCK_ACTION_IDENTITY,
                        "entity": body.get("entity"),
                        "action": act_name,
                        "id": str(body.get("id")),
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
        # /api/v1/gateway/services/<svc_key>/<entity>_update/<id>
        if len(parts) == 7 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_update"):
            svc_key, entity, raw_id = parts[4], parts[5][: -len("_update")], parts[6]
            if not self._auth_gateway(svc_key):
                return
            if entity not in state["allowed_entities"].get(svc_key, set()):
                self._send_json(404, {"error": {"message": f"entity {entity} not bound to {svc_key}"}})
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
            expected_ver = int(body.get("version") or 0)
            if expected_ver != int(rec["version"]):
                self._send_json(409, {"error": {"message": "version mismatch on update"}})
                return
            if "status" in body:
                ed_trans = (wr.get("state") or {}).get("editableTransitions") or []
                cur_status = rec.get("status")
                if not any(t["from"] == cur_status and t["to"] == body["status"] for t in ed_trans):
                    self._send_json(400, {"error": {"message": f"illegal editable transition {cur_status} -> {body['status']}"}})
                    return
            for k, v in body.items():
                if k != "version":
                    rec[k] = v
            rec["updatedAt"] = "2026-11-01T00:03:00Z"
            rec["updatedBy"] = f"apikey:{svc_key}"
            rec["version"] += 1
            state["calls"].append(("PUT", svc_key, entity, int(rec["id"])))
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

    def do_DELETE(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        # /api/v1/gateway/services/<svc_key>/<entity>_delete/<id>?expectedVersion=N
        if len(parts) == 7 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_delete"):
            svc_key, entity, raw_id = parts[4], parts[5][: -len("_delete")], parts[6]
            if not self._auth_gateway(svc_key):
                return
            if entity not in state["allowed_entities"].get(svc_key, set()):
                self._send_json(404, {"error": {"message": f"entity {entity} not bound to {svc_key}"}})
                return
            qs = parse_qs(parsed.query)
            expected_ver = int((qs.get("expectedVersion") or ["0"])[0])
            rows = state["records"].get(entity, [])
            rec = next((r for r in rows if str(r["id"]) == str(raw_id)), None)
            if rec is None:
                self._send_json(404, {"error": {"message": f"{entity}:{raw_id} not found"}})
                return
            if expected_ver != int(rec["version"]):
                self._send_json(409, {"error": {"message": "version mismatch on delete"}})
                return
            rows.remove(rec)
            state["calls"].append(("DELETE", svc_key, entity, int(rec["id"])))
            self._send_json(
                200,
                {
                    "receipt": {
                        "apiVersion": "magic.entity-value-write/v1",
                        "identity": MOCK_GATEWAY_IDENTITY,
                        "id": int(rec["id"]),
                        "version": expected_ver,
                    }
                },
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})


def _start_mock_server(state: dict) -> tuple[HTTPServer, str]:
    _MockDomainGatewayHandler.state = state
    server = HTTPServer(("127.0.0.1", 0), _MockDomainGatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _write_service_config(tmp_path: Path, base: str, state: dict) -> tuple[Path, Path]:
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700, exist_ok=True)
    services_cfg = {}
    for svc in simulation_tool.DOMAIN_SERVICES:
        svc_key = svc["key"]
        kpath = sec_dir / f"{svc_key}.key"
        kpath.write_text(state["keys"][svc_key] + "\n", encoding="utf-8")
        os.chmod(kpath, 0o600)
        services_cfg[svc_key] = {
            "serviceUrl": f"{base}/api/v1/gateway/services/{svc_key}",
            "apiKeyFile": str(kpath),
        }
    tok_path = sec_dir / "operator.token"
    tok_path.write_text(state["action_token"] + "\n", encoding="utf-8")
    os.chmod(tok_path, 0o600)
    smap_path = tmp_path / "service-map.json"
    smap_path.write_text(json.dumps({"services": services_cfg}), encoding="utf-8")
    return smap_path, tok_path


class VendorManagedInventorySimulationToolTests(unittest.TestCase):
    def test_domain_service_partition_matches_model_entities(self):
        simulation_tool.validate_domain_services()
        self.assertEqual(len(simulation_tool.DOMAIN_SERVICES), 4)
        self.assertEqual(len(simulation_tool.ENTITY_TO_SERVICE_KEY), 12)

    def test_plan_determinism_and_reference_order(self):
        first = simulation_tool.simulation_plan("2026-11-01T00:00:00Z", "FIXED1")
        second = simulation_tool.simulation_plan("2026-11-01T08:00:00+08:00", "FIXED1")
        self.assertEqual(first, second)
        self.assertEqual(len(first["domainServices"]), 4)
        self.assertEqual(len(first["creates"]), 20)
        self.assertEqual(len(first["actions"]), 6)

        replay = simulation_tool.simulation_plan("2026-11-01T00:00:00Z", "RPL1", mode="replay")
        self.assertEqual(replay["expectedAlertCount"], 4)
        covered_pairs = {(a["entity"], a["action"]) for a in replay["actions"]} | {
            (a["entity"], a["action"]) for a in replay["alertTriageSteps"]
        }
        self.assertEqual(len(covered_pairs), 28)
        self.assertGreaterEqual(len(replay["updateSteps"]), 8)

        live_a = simulation_tool.simulation_plan(mode="live-stream")
        live_b = simulation_tool.simulation_plan(mode="live-stream")
        self.assertNotEqual(live_a["runId"], live_b["runId"])
        now_utc = simulation_tool.datetime.now(simulation_tool.timezone.utc)
        for step in (*live_a["creates"], *live_a["postActionCreates"]):
            occ = step["values"].get("occurredAt")
            if occ is not None:
                self.assertLessEqual(simulation_tool.parse_utc(occ), now_utc)

        seen_keys: set[str] = set()
        for step in (*replay["creates"], *replay["postActionCreates"]):
            self.assertEqual(step["serviceKey"], simulation_tool.service_key_for_entity(step["entity"]))

            def check_refs(val):
                if isinstance(val, dict) and "$ref" in val:
                    self.assertIn(val["$ref"], seen_keys, f"reference {val['$ref']} used before creation in {step['key']}")
                elif isinstance(val, list):
                    for item in val:
                        check_refs(item)

            for field_val in step["values"].values():
                check_refs(field_val)
            seen_keys.add(step["key"])

        store_step = next(s for s in first["creates"] if s["key"] == "store:s1")
        self.assertEqual(len(store_step["values"]["shelfIds"]), 2)
        self.assertEqual(first["expectedAlertCount"], 2)

    def test_multi_service_inspect_run_verify_and_isolation_with_mock_gateway(self):
        state = {
            "keys": {svc["key"]: f"secret-{svc['domain']}" for svc in simulation_tool.DOMAIN_SERVICES},
            "allowed_entities": {svc["key"]: set(svc["entities"]) for svc in simulation_tool.DOMAIN_SERVICES},
            "action_token": "tok-inventory-operator",
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 100,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="inventory-sim-test-") as tmp:
                tmp_path = Path(tmp)
                smap_path, tok_path = _write_service_config(tmp_path, base, state)
                plan_path = tmp_path / "plan.json"
                state_dir = tmp_path / "state"

                self.assertEqual(
                    simulation_tool.main(["--anchor-utc", "2026-11-01T00:00:00Z", "--run-id", "TEST6DOM", "--output", str(plan_path), "plan"]),
                    0,
                )

                # On-demand inspect restricted to warehouse domain only.
                self.assertEqual(
                    simulation_tool.main(["--service-map", str(smap_path), "--domains", "warehouse", "inspect"]),
                    0,
                )
                self.assertEqual(state["calls"], [("GET", "inventory_warehouse_service", "warehouse"), ("GET", "inventory_warehouse_service", "shelf")])

                state["calls"].clear()
                self.assertEqual(
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-map", str(smap_path),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tok_path),
                        "--state-dir", str(state_dir),
                        "run",
                    ]),
                    0,
                )
                post_calls = [c for c in state["calls"] if c[0] == "POST"]
                self.assertEqual(len(post_calls), 20)
                self.assertEqual({c[1] for c in post_calls}, {s["key"] for s in simulation_tool.DOMAIN_SERVICES})
                self.assertEqual(len(state["action_calls"]), 6)
                cn_row = state["records"]["consignmentNote"][0]
                self.assertTrue(cn_row["noteNo"].startswith("CN-"))
                self.assertTrue(all(r["orderNo"].startswith("RO-") for r in state["records"]["replenishmentOrder"]))

                # Full verify passes all 4 domain services + readback + negative probes + isolation check.
                self.assertEqual(
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-map", str(smap_path),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tok_path),
                        "--state-dir", str(state_dir),
                        "--wait-seconds", "5",
                        "verify",
                    ]),
                    0,
                )
                self.assertIn(("GET", "inventory_warehouse_service", "consignmentNote"), state["calls"])

                # If warehouse accidentally leaks consignmentNote (returns 200), verify must fail isolation check.
                state["allowed_entities"]["inventory_warehouse_service"].add("consignmentNote")
                with self.assertRaisesRegex(simulation_tool.Failure, "domain isolation failed"):
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-map", str(smap_path),
                        "--state-dir", str(state_dir),
                        "--domains", "warehouse",
                        "verify",
                    ])
        finally:
            server.shutdown()
            server.server_close()

    def test_replay_full_28_actions_updates_alert_triage_and_delete(self):
        state = {
            "keys": {svc["key"]: f"secret-{svc['domain']}" for svc in simulation_tool.DOMAIN_SERVICES},
            "allowed_entities": {svc["key"]: set(svc["entities"]) for svc in simulation_tool.DOMAIN_SERVICES},
            "action_token": "tok-inventory-operator",
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 200,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="inventory-replay-test-") as tmp:
                tmp_path = Path(tmp)
                smap_path, tok_path = _write_service_config(tmp_path, base, state)
                plan_path = tmp_path / "replay-plan.json"
                state_dir = tmp_path / "state"

                self.assertEqual(
                    simulation_tool.main([
                        "--mode", "replay",
                        "--anchor-utc", "2026-11-01T00:00:00Z",
                        "--run-id", "VMI25ACT",
                        "--output", str(plan_path),
                        "plan",
                    ]),
                    0,
                )
                run_args = [
                    "--mode", "replay",
                    "--plan", str(plan_path),
                    "--service-map", str(smap_path),
                    "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                    "--action-token-file", str(tok_path),
                    "--state-dir", str(state_dir),
                    "--alert-wait-seconds", "5",
                    "run",
                ]
                self.assertEqual(simulation_tool.main(run_args), 0)

                executed_pairs = {(ent.rsplit("/", 1)[-1], act) for ent, act, _ in state["action_calls"]}
                expected_all_28 = {
                    (ent, act["key"])
                    for ent, doc in ENTITY_RULES.items()
                    for act in doc.get("writeRules", {}).get("actions", [])
                    if str(act.get("to") or "").strip()
                }
                self.assertEqual(executed_pairs, expected_all_28)
                self.assertEqual(len(executed_pairs), 28)

                # Verify all 5 replenishmentOrder statuses and all 4 storeInventory statuses exist
                order_statuses = {r["status"] for r in state["records"]["replenishmentOrder"]}
                self.assertEqual(order_statuses, {"pending_approval", "approved", "fulfilling", "completed", "canceled"})
                # inv1 transitions low_stock -> on_shelf when replenishmentOrder:o1.complete cascades restock (8+20 > safetyStock 15).
                inv_statuses = {r["status"] for r in state["records"]["storeInventory"]}
                self.assertEqual(inv_statuses, {"on_shelf", "out_of_stock", "off_shelf"})
                # Verify alert triage leaves open, acknowledged, and resolved alerts
                alert_statuses = {r["status"] for r in state["records"]["inventoryAlert"]}
                self.assertEqual(alert_statuses, {"open", "acknowledged", "resolved"})

                # Verify PUT updateSteps applied (consignmentNote completed/submitted/canceled + supplier archived + shelf/stockCount)
                put_calls = [c for c in state["calls"] if c[0] == "PUT"]
                self.assertEqual(len(put_calls), 8)
                cn_statuses = sorted(r["status"] for r in state["records"]["consignmentNote"])
                self.assertEqual(cn_statuses, ["canceled", "completed", "submitted"])
                self.assertTrue(all(r["noteNo"].startswith("CN-") for r in state["records"]["consignmentNote"]))
                self.assertTrue(all(r["orderNo"].startswith("RO-") for r in state["records"]["replenishmentOrder"]))

                # Run verify (deep readback + all 6 negative probes)
                verify_res = simulation_tool.verify_plan(
                    type("Args", (), {
                        "service_map": str(smap_path),
                        "service_url": "",
                        "api_key_file": None,
                        "domains": None,
                        "plan": str(plan_path),
                        "state_dir": str(state_dir),
                        "action_url": f"{base}/api/v1/apps/entity/action/execute/",
                        "action_token_file": str(tok_path),
                        "ca_file": None,
                        "trust_leaf": False,
                        "wait_seconds": 5,
                        "skip_isolation_check": False,
                    })()
                )
                self.assertEqual(verify_res["readback"]["updatesVerified"], 8)
                self.assertGreaterEqual(verify_res["readback"]["actionsVerified"], 35)
                self.assertEqual(
                    set(verify_res["negativeProbes"].keys()),
                    {
                        "crossDomainIsolation",
                        "derivedReadonlyAlertCreate",
                        "crossWarehouseShelfAssertion",
                        "shelfCapacityCheck",
                        "forgedAuditCreatedAt",
                        "forgedComputedSubtotal",
                        "forgedCodeGeneratorNoteNo",
                        "staleVersionAction",
                        "terminalStateAction",
                    },
                )

                # Idempotent resume does not issue duplicate writes or actions
                before_calls = len(state["calls"])
                before_actions = len(state["action_calls"])
                self.assertEqual(simulation_tool.main(run_args), 0)
                self.assertEqual(len(state["calls"]), before_calls)
                self.assertEqual(len(state["action_calls"]), before_actions)

                # Exercise DELETE protocol support on consignmentNote:cn2
                plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
                plan_doc["deleteSteps"] = [{"key": "del:cn2", "targetKey": "consignmentNote:cn2", "entity": "consignmentNote"}]
                del_plan_path = tmp_path / "delete-plan.json"
                del_plan_path.write_text(json.dumps(plan_doc), encoding="utf-8")
                self.assertEqual(
                    simulation_tool.main([
                        "--mode", "replay",
                        "--plan", str(del_plan_path),
                        "--service-map", str(smap_path),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tok_path),
                        "--state-dir", str(state_dir),
                        "run",
                    ]),
                    0,
                )
                delete_calls = [c for c in state["calls"] if c[0] == "DELETE"]
                self.assertEqual(len(delete_calls), 1)
                self.assertEqual(len(state["records"]["consignmentNote"]), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_action_http_200_error_envelope_fails_without_recording_journal(self):
        state = {
            "keys": {svc["key"]: f"secret-{svc['domain']}" for svc in simulation_tool.DOMAIN_SERVICES},
            "allowed_entities": {svc["key"]: set(svc["entities"]) for svc in simulation_tool.DOMAIN_SERVICES},
            "action_token": "tok-inventory-operator",
            "force_action_error": True,
            "records": {},
            "calls": [],
            "action_calls": [],
            "next_id": 100,
        }
        server, base = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="inventory-sim-err-") as tmp:
                tmp_path = Path(tmp)
                smap_path, tok_path = _write_service_config(tmp_path, base, state)
                plan_path = tmp_path / "plan.json"
                state_dir = tmp_path / "state"

                simulation_tool.main(["--anchor-utc", "2026-11-01T00:00:00Z", "--run-id", "ERR200", "--output", str(plan_path), "plan"])
                with self.assertRaisesRegex(simulation_tool.Failure, "API error POST .*simulated HTTP 200 action failure"):
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-map", str(smap_path),
                        "--action-url", f"{base}/api/v1/apps/entity/action/execute/",
                        "--action-token-file", str(tok_path),
                        "--state-dir", str(state_dir),
                        "run",
                    ])
                journal = json.loads((state_dir / "journal.json").read_text(encoding="utf-8"))
                self.assertEqual(journal["actions"], [])
                self.assertEqual(journal["versions"]["storeInventory:inv1"], 1)
                self.assertEqual(journal["versions"]["replenishmentOrder:o1"], 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
