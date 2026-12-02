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

    def do_GET(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_query"):
            svc_key, entity = parts[4], parts[5][: -len("_query")]
            state = self.__class__.state
            if svc_key != "member_loyalty_service" or self.headers.get("Authorization") != f"ApiKey {state['api_key']}":
                self._send_json(401, {"error": {"message": "invalid api key"}})
                return
            state["calls"].append(("GET", entity))
            rows = state["records"].get(entity, [])
            if entity == "member":
                rows = [{**r, "phone": "***已脱敏***"} for r in rows]
            self._send_json(200, {"values": rows, "pagination": {"total": len(rows)}})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        state = self.__class__.state
        body = self._read_json()

        if len(parts) == 6 and parts[:4] == ["api", "v1", "gateway", "services"] and parts[5].endswith("_create"):
            svc_key, entity = parts[4], parts[5][: -len("_create")]
            if svc_key != "member_loyalty_service" or self.headers.get("Authorization") != f"ApiKey {state['api_key']}":
                self._send_json(401, {"error": {"message": "invalid api key"}})
                return
            for forbidden in ("createdAt", "updatedAt", "updatedBy"):
                assert forbidden not in body, f"{entity}_create must not carry manual audit field {forbidden}"
            if entity == "member":
                assert not body.get("memberNo"), "member create must omit codeGenerator memberNo"
            state["calls"].append(("POST", entity))
            new_id = state["next_id"]
            state["next_id"] += 1
            record = {"id": new_id, "version": 1, **body}
            if entity == "member":
                record["memberNo"] = f"ML-20261202-{new_id:04d}"
                record["status"] = "active"
            elif entity == "partner":
                record["status"] = "active"
            elif entity == "rewardPolicy":
                record["status"] = "active"
            elif entity == "creditReport":
                record["status"] = "open"
            state["records"].setdefault(entity, []).append(record)
            if entity == "loyaltyOrderSync" and float(body.get("orderAmount") or 0) >= 100.0:
                state["records"].setdefault("creditReward", []).append({"id": 900 + new_id, "version": 1, "status": "pending"})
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
            new_status = {"suspend": "suspended", "resume": "active", "deactivate": "inactive", "activate": "active", "settle": "settled"}[act_name]
            for rec in state["records"].get(ent_name, []):
                if rec["id"] == rec_id:
                    rec["version"] += 1
                    rec["status"] = new_status
            state["action_calls"].append((ent_name, act_name, rec_id))
            expected = int(body.get("expectedVersion") or 1)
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


class MemberLoyaltySimulationToolTests(unittest.TestCase):
    def test_service_entities_match_model(self):
        simulation_tool.validate_service_entities()
        self.assertEqual(len(simulation_tool.LOYALTY_SERVICE_DEF["entities"]), 7)

    def test_plan_determinism_and_vmi_store_codes(self):
        first = simulation_tool.simulation_plan("2026-11-01T00:00:00Z", "MLFIXED", vmi_store_codes="ST-A,ST-B")
        second = simulation_tool.simulation_plan("2026-11-01T08:00:00+08:00", "MLFIXED", vmi_store_codes="ST-A,ST-B")
        self.assertEqual(first, second)
        self.assertEqual(first["externalStoreCodes"], ["ST-A", "ST-B"])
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
        _MockLoyaltyGatewayHandler.state = state
        server = HTTPServer(("127.0.0.1", 0), _MockLoyaltyGatewayHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory(prefix="ml-sim-test-") as tmp:
                tmp_path = Path(tmp)
                sec_dir = tmp_path / "secrets"
                sec_dir.mkdir(mode=0o700)
                kpath = sec_dir / "ml.key"
                kpath.write_text(state["api_key"] + "\n", encoding="utf-8")
                os.chmod(kpath, 0o600)
                tpath = sec_dir / "operator.token"
                tpath.write_text(state["action_token"] + "\n", encoding="utf-8")
                os.chmod(tpath, 0o600)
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
                self.assertEqual(
                    simulation_tool.main([
                        "--plan", str(plan_path),
                        "--service-url", svc_url,
                        "--api-key-file", str(kpath),
                        "--wait-seconds", "5",
                        "verify",
                    ]),
                    0,
                )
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
        _MockLoyaltyGatewayHandler.state = state
        server = HTTPServer(("127.0.0.1", 0), _MockLoyaltyGatewayHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        try:
            with tempfile.TemporaryDirectory(prefix="ml-sim-err-") as tmp:
                tmp_path = Path(tmp)
                sec_dir = tmp_path / "secrets"
                sec_dir.mkdir(mode=0o700)
                kpath = sec_dir / "ml.key"
                kpath.write_text(state["api_key"] + "\n", encoding="utf-8")
                os.chmod(kpath, 0o600)
                tpath = sec_dir / "operator.token"
                tpath.write_text(state["action_token"] + "\n", encoding="utf-8")
                os.chmod(tpath, 0o600)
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
