"""Offline unit tests for stdlib MQTT 3.1.1/5.0 WSS/TCP transport and 4-app business simulator."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

TESTS_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = TESTS_DIR.parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

import common.app_registry as app_registry
import common.mqtt_runtime as cli
import common.mqtt_runtime as scenarios
import common.mqtt_transport as tr


class _MockBroker:
    """Minimal dual-protocol (MQTT 3.1.1/5.0) & dual-transport (TCP + WebSocket) mock Gateway+Broker."""

    def __init__(self, *, use_ws: bool = False) -> None:
        self.use_ws = use_ws
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._lock = threading.RLock()
        self._conns: set[socket.socket] = set()
        self._subs: dict[str, list[tuple[Any, str]]] = {}
        self._next_id = 100
        self._seen_corr: dict[bytes, dict[str, Any]] = {}
        self._alarms: list[dict[str, Any]] = []
        self._alerts: list[dict[str, Any]] = []
        self._occupancies: list[dict[str, Any]] = []
        self._order_events: list[dict[str, Any]] = []
        self._rewards: list[dict[str, Any]] = []
        self.ping_count = 0
        self.recorded_publishes: list[tuple[str, str, dict[str, Any]]] = []

    def start(self) -> "_MockBroker":
        self._thread.start()
        return self

    def disconnect_all_clients(self) -> None:
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.disconnect_all_clients()
        self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            with self._lock:
                self._conns.add(conn)
            t = threading.Thread(target=self._serve_client, args=(conn,), daemon=True)
            t.start()

    def _next_entity_id(self) -> int:
        with self._lock:
            val = self._next_id
            self._next_id += 1
            return val

    def _serve_client(self, conn: socket.socket) -> None:
        try:
            stream = _MockWSConn(conn) if self.use_ws else _MockTCPConn(conn)
            if self.use_ws:
                stream.handshake()
            ptype, _, body = self._read_packet(stream)
            if ptype != 1:
                return
            _, pos = tr.decode_utf8(body, 0)  # "MQTT"
            level = body[pos]
            proto = "5.0" if level == 5 else "3.1.1"
            pos += 4  # level + flags + keepalive
            if proto == "5.0":
                _, pos = tr.decode_varint_from_buffer(body, pos)
            client_id, pos = tr.decode_utf8(body, pos)
            username, pos = tr.decode_utf8(body, pos)
            password, _ = tr.decode_utf8(body, pos)
            if ":" not in username or not password:
                connack = bytes([0x20, 0x03, 0x00, 0x86 if proto == "5.0" else 0x04, 0x00]) if proto == "5.0" else bytes([0x20, 0x02, 0x00, 0x04])
                stream.send(connack)
                return
            if proto == "5.0":
                stream.send(bytes([0x20, 0x03, 0x00, 0x00, 0x00]))
            else:
                stream.send(bytes([0x20, 0x02, 0x00, 0x00]))

            while not self._stop.is_set():
                ptype, flags, body = self._read_packet(stream)
                if ptype == 8:  # SUBSCRIBE
                    pid = struct.unpack_from("!H", body, 0)[0]
                    pos = 2
                    if proto == "5.0":
                        _, pos = tr.decode_properties(body, pos)
                    granted: list[int] = []
                    while pos < len(body):
                        topic, pos = tr.decode_utf8(body, pos)
                        qos = body[pos]
                        pos += 1
                        with self._lock:
                            self._subs.setdefault(topic, []).append((stream, proto))
                        granted.append(min(qos, 1))
                    if proto == "5.0":
                        suback = struct.pack("!HB", pid, 0) + bytes(granted)
                    else:
                        suback = struct.pack("!H", pid) + bytes(granted)
                    stream.send(bytes([0x90]) + tr.encode_varint(len(suback)) + suback)
                elif ptype == 3:  # PUBLISH
                    qos = (flags >> 1) & 0x03
                    topic, pos = tr.decode_utf8(body, 0)
                    pid = 0
                    if qos > 0:
                        pid = struct.unpack_from("!H", body, pos)[0]
                        pos += 2
                    props: dict[str, Any] = {}
                    if proto == "5.0":
                        props, pos = tr.decode_properties(body, pos)
                    payload = json.loads(body[pos:].decode("utf-8"))
                    if qos == 1:
                        stream.send(tr.encode_puback_packet(pid))
                    self.recorded_publishes.append((proto, topic, payload))
                    self._dispatch(stream, client_id, proto, topic, payload, props)
                elif ptype == 12:  # PINGREQ
                    with self._lock:
                        self.ping_count += 1
                    stream.send(b"\xD0\x00")
                elif ptype == 14:  # DISCONNECT
                    break
        except (EOFError, OSError):
            pass
        finally:
            with self._lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _read_packet(self, stream: Any) -> tuple[int, int, bytes]:
        first = stream.recv_exact(1)[0]
        ptype = (first >> 4) & 0x0F
        flags = first & 0x0F
        mult = 1
        rem = 0
        while True:
            b = stream.recv_exact(1)[0]
            rem += (b & 0x7F) * mult
            if (b & 0x80) == 0:
                break
            mult *= 128
        body = stream.recv_exact(rem) if rem > 0 else b""
        return ptype, flags, body

    def _publish_to(self, target_stream: Any, target_proto: str, topic: str, obj: dict[str, Any], corr: bytes | None = None) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        pkt = tr.encode_publish_packet(
            topic=topic, payload=raw, qos=0, protocol=target_proto,
            correlation_data=corr if target_proto == "5.0" else None,
        )
        try:
            target_stream.send(pkt)
        except OSError:
            pass

    def _broadcast_event(self, topic: str, obj: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subs.get(topic, []))
        for s, p in targets:
            self._publish_to(s, p, topic, obj)

    def _dispatch(self, stream: Any, client_id: str, proto: str, topic: str, payload: dict[str, Any], props: dict[str, Any]) -> None:
        reply_topic = props.get("response_topic") if (proto == "5.0" and props.get("response_topic")) else f"replies/{client_id}"
        corr = props.get("correlation_data") if proto == "5.0" else None

        if topic.endswith("/device/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/deviceManagement/device",
                       "values": [{"id": 101, "code": "DEV-001", "lifecycleStatus": "running"}]}
        elif topic.endswith("/telemetry/create"):
            if corr and corr in self._seen_corr:
                receipt = self._seen_corr[corr]
            else:
                rid = self._next_entity_id()
                new_alarms = []
                temp = float(payload.get("temperature") or 0) if payload.get("temperature") is not None else None
                vib = float(payload.get("vibration") or 0) if payload.get("vibration") is not None else None
                load = float(payload.get("loadPercent") or 0) if payload.get("loadPercent") is not None else None
                if temp is not None and (temp < 10 or temp > 75):
                    new_alarms.append(("temperature-range", "temperature", "major", temp))
                if vib is not None and vib > 4.5:
                    new_alarms.append(("vibration-upper", "vibration", "critical", vib))
                if load is not None and (load < 20 or load > 90):
                    new_alarms.append(("load-range", "loadPercent", "minor", load))
                effects = len(new_alarms)
                if new_alarms:
                    with self._lock:
                        for rule_key, metric, sev, obs in new_alarms:
                            aid = self._next_entity_id()
                            self._alarms.append({
                                "id": aid,
                                "code": f"DTA-{aid}",
                                "device": {"id": payload["device"]["id"]},
                                "severity": sev,
                                "status": "open",
                                "occurredAt": payload["sampledAt"],
                                "metric": metric,
                                "observedValue": obs,
                                "ruleKey": rule_key,
                            })
                receipt = {"status": "accepted" if effects else "succeeded", "operation": "create", "entity": "/deviceManagement/telemetry", "id": str(rid), "version": "1", "effectCount": effects}
                if corr:
                    self._seen_corr[corr] = receipt
                self._broadcast_event("device-management/deviceManagement/telemetry/created", {"id": rid, **payload})
        elif topic.endswith("/maintenance/create"):
            rid = self._next_entity_id()
            mcode = payload.get("code") or f"MNT-20261202000000-{1000 + (rid % 9000):04d}"
            receipt = {"status": "succeeded", "operation": "create", "entity": "/deviceManagement/maintenance", "id": str(rid), "code": mcode, "version": "1"}
            self._broadcast_event("device-management/deviceManagement/maintenance/created", {"id": rid, "code": mcode, "status": "open", **payload})
        elif topic.endswith("/alarm/query"):
            with self._lock:
                vals = list(self._alarms)
            receipt = {"status": "succeeded", "operation": "query", "entity": "/deviceManagement/alarm", "values": vals}
        elif topic.endswith("/alarm/create"):
            receipt = {"status": "rejected", "operation": "create", "entity": "/deviceManagement/alarm", "errorCode": 403, "error": "capability closed"}
        elif topic.endswith("/device/action/retire"):
            receipt = {"status": "rejected", "operation": "action", "entity": "/deviceManagement/device", "action": "retire", "errorCode": 403, "error": "missing action permission"}
        elif topic.endswith("/storeInventory/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/inventory/storeInventory",
                       "values": [{"id": 201, "storeId": {"id": 211}, "warehouseId": {"id": 213}, "productSpecId": {"id": 212}, "status": "on_shelf"}]}
        elif topic.endswith("/consignmentNote/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/inventory/consignmentNote", "values": [{"id": 221, "status": "draft"}]}
        elif topic.endswith("/replenishmentOrder/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/inventory/replenishmentOrder",
                       "values": [{"id": 231, "storeId": {"id": 211}, "status": "pending_approval"}]}
        elif topic.endswith("/stockMovement/create"):
            rid = self._next_entity_id()
            effects = 1 if int(payload.get("quantity") or 0) >= 100 else 0
            if effects:
                with self._lock:
                    self._alerts.append({
                        "id": self._next_entity_id(),
                        "alertCode": f"VMI-MV-mockdep-{payload['lineNo']}",
                        "storeId": payload["storeId"],
                        "inventoryId": payload["inventoryId"],
                        "severity": "warning",
                        "status": "open",
                        "message": f"流水 {payload['lineNo']} 触发告警",
                    })
            receipt = {"status": "accepted" if effects else "succeeded", "operation": "create", "entity": "/inventory/stockMovement", "id": str(rid), "version": "1", "effectCount": effects}
            self._broadcast_event("vendor-managed-inventory/inventory/stockMovement/created", {"id": rid, **payload})
        elif topic.endswith("/replenishmentLine/create"):
            rid = self._next_entity_id()
            if "subtotal" in payload:
                receipt = {"status": "rejected", "operation": "create", "entity": "/inventory/replenishmentLine", "errorCode": 400, "error": "computed field cannot be supplied"}
            else:
                subtotal = float(payload.get("quantity") or 0) * float(payload.get("unitPrice") or 0)
                effects = 1 if subtotal >= 1000 else 0
                if effects:
                    with self._lock:
                        self._alerts.append({
                            "id": self._next_entity_id(),
                            "alertCode": f"VMI-RL-mockdep-{payload['itemCode']}",
                            "storeId": payload["storeId"],
                            "inventoryId": payload["inventoryId"],
                            "severity": "warning",
                            "status": "open",
                            "message": f"补货明细 {payload['itemCode']} 触发预警",
                        })
                receipt = {"status": "accepted" if effects else "succeeded", "operation": "create", "entity": "/inventory/replenishmentLine", "id": str(rid), "version": "1", "effectCount": effects}
                self._broadcast_event("vendor-managed-inventory/inventory/replenishmentLine/created", {"id": rid, **payload})
        elif topic.endswith("/inventoryAlert/query"):
            with self._lock:
                vals = list(self._alerts)
            receipt = {"status": "succeeded", "operation": "query", "entity": "/inventory/inventoryAlert", "values": vals}
        elif topic.endswith("/inventoryAlert/create"):
            receipt = {"status": "rejected", "operation": "create", "entity": "/inventory/inventoryAlert", "errorCode": 403, "error": "capability closed"}
        elif topic.endswith("/bookingOrder/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/chessRoomBooking/bookingOrder",
                       "values": [{"id": 301, "merchantId": {"id": 311}, "storeId": {"id": 312}, "roomId": {"id": 313}, "customerId": {"id": 314},
                                   "startAt": "2026-12-01 10:00:00.000", "endAt": "2026-12-01 12:00:00.000", "status": "confirmed"}]}
        elif topic.endswith("/bookingOrder/create"):
            rid = self._next_entity_id()
            receipt = {"status": "succeeded", "operation": "create", "entity": "/chessRoomBooking/bookingOrder", "id": str(rid), "version": "1"}
            self._broadcast_event("chess-room-booking/chessRoomBooking/bookingOrder/created", {"id": rid, **payload})
        elif topic.endswith("/bookingIntake/create"):
            rid = self._next_entity_id()
            ik = payload["intakeKey"]
            st = str(payload["status"])
            occ_state = "active" if st in ("pending_confirmation", "confirmed", "in_use") else "released"
            with self._lock:
                self._occupancies.append({"id": self._next_entity_id(), "orderId": payload["orderId"], "intakeKey": f"CRB-I-{ik}", "state": occ_state})
                self._order_events.append({
                    "id": self._next_entity_id(),
                    "orderId": payload["orderId"],
                    "operationId": ik,
                    "intakeKey": f"CRB-I-{ik}",
                    "toStatus": st,
                    "eventType": payload.get("eventType", "channel_sync"),
                })
            receipt = {"status": "accepted", "operation": "create", "entity": "/chessRoomBooking/bookingIntake", "id": str(rid), "version": "1", "effectCount": 2}
            self._broadcast_event("chess-room-booking/chessRoomBooking/bookingIntake/created", {"id": rid, **payload})
        elif topic.endswith("/roomOccupancy/query"):
            with self._lock:
                all_vals = list(self._occupancies)
            pnum = max(1, int(payload.get("pageNum") or 1))
            psize = max(1, int(payload.get("pageSize") or 100))
            start = (pnum - 1) * psize
            receipt = {"status": "succeeded", "operation": "query", "entity": "/chessRoomBooking/roomOccupancy", "values": all_vals[start:start + psize]}
        elif topic.endswith("/orderEvent/query"):
            with self._lock:
                all_vals = list(self._order_events)
            op_id = payload.get("operationId")
            if op_id:
                all_vals = [e for e in all_vals if e.get("operationId") == op_id]
            pnum = max(1, int(payload.get("pageNum") or 1))
            psize = max(1, int(payload.get("pageSize") or 100))
            start = (pnum - 1) * psize
            receipt = {"status": "succeeded", "operation": "query", "entity": "/chessRoomBooking/orderEvent", "values": all_vals[start:start + psize]}
        elif topic.endswith("/roomOccupancy/create"):
            receipt = {"status": "rejected", "operation": "create", "entity": "/chessRoomBooking/roomOccupancy", "errorCode": 403, "error": "capability closed"}
        elif topic.endswith("/orderEvent/create"):
            receipt = {"status": "rejected", "operation": "create", "entity": "/chessRoomBooking/orderEvent", "errorCode": 403, "error": "capability closed"}
        elif topic.endswith("/member/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/memberLoyalty/member", "values": [{"id": 401, "status": "active"}]}
        elif topic.endswith("/rewardPolicy/query"):
            receipt = {"status": "succeeded", "operation": "query", "entity": "/memberLoyalty/rewardPolicy", "values": [{"id": 411, "status": "active"}]}
        elif topic.endswith("/loyaltyOrderSync/create"):
            rid = self._next_entity_id()
            amt = float(payload.get("orderAmount") or 0)
            effects = 1 if amt >= 100.0 else 0
            if effects:
                tier = "bonus" if amt >= 1000.0 else "standard"
                mult = 0.10 if amt >= 1000.0 else 0.05
                pts = max(1.0, round(amt * mult, 2))
                with self._lock:
                    self._rewards.append({
                        "id": self._next_entity_id(),
                        "rewardCode": f"ML-RW-mockdep-{payload['syncNo']}",
                        "memberId": payload["memberId"],
                        "policyId": payload["policyId"],
                        "externalStoreCode": payload["externalStoreCode"],
                        "externalOrderNo": payload["externalOrderNo"],
                        "rewardTier": tier,
                        "rewardPoints": pts,
                        "status": "pending",
                    })
            receipt = {"status": "accepted" if effects else "succeeded", "operation": "create", "entity": "/memberLoyalty/loyaltyOrderSync", "id": str(rid), "version": "1", "effectCount": effects}
            self._broadcast_event("member-loyalty/memberLoyalty/loyaltyOrderSync/created", {"id": rid, **payload})
        elif topic.endswith("/creditReward/query"):
            with self._lock:
                vals = list(self._rewards)
            receipt = {"status": "succeeded", "operation": "query", "entity": "/memberLoyalty/creditReward", "values": vals}
        elif topic.endswith("/creditReward/create"):
            receipt = {"status": "rejected", "operation": "create", "entity": "/memberLoyalty/creditReward", "errorCode": 403, "error": "capability closed"}
        else:
            receipt = {"status": "rejected", "errorCode": 404, "error": f"unhandled topic {topic}"}

        self._publish_to(stream, proto, reply_topic, receipt, corr)


class _MockTCPConn:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._lock = threading.Lock()
        self._buf = bytearray()

    def send(self, data: bytes) -> None:
        with self._lock:
            self.sock.sendall(data)

    def recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


class _MockWSConn(_MockTCPConn):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock)
        self._ws_payload = bytearray()

    def handshake(self) -> None:
        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("ws handshake closed")
            raw.extend(chunk)
        sep = raw.index(b"\r\n\r\n")
        head = raw[:sep].decode("latin-1")
        if raw[sep + 4 :]:
            self._buf.extend(raw[sep + 4 :])
        ws_key = ""
        for line in head.split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-key:"):
                ws_key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1(ws_key.encode("ascii") + tr.WS_GUID).digest()).decode("ascii")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "Sec-WebSocket-Protocol: mqtt\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(resp)

    def send(self, data: bytes) -> None:
        header = bytearray([0x82])
        n = len(data)
        if n <= 125:
            header.append(n)
        elif n <= 65535:
            header.append(126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", n))
        with self._lock:
            self.sock.sendall(bytes(header) + data)

    def recv_exact(self, n: int) -> bytes:
        while len(self._ws_payload) < n:
            b1, b2 = super().recv_exact(2)
            op = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", super().recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", super().recv_exact(8))[0]
            mask = super().recv_exact(4) if masked else b""
            payload = super().recv_exact(length) if length > 0 else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x08:
                raise EOFError("ws close")
            if op in (0x00, 0x01, 0x02):
                self._ws_payload.extend(payload)
        out = bytes(self._ws_payload[:n])
        del self._ws_payload[:n]
        return out


class MQTTSimTests(unittest.TestCase):
    def test_packet_codecs_and_secret_0600_guard(self):
        self.assertEqual(tr.encode_varint(321), bytes([0xC1, 0x02]))
        val, pos = tr.decode_varint_from_buffer(bytes([0xC1, 0x02]), 0)
        self.assertEqual((val, pos), (321, 2))

        pkt = tr.encode_publish_packet(
            topic="device-management/deviceManagement/telemetry/create",
            payload=b'{"temperature":42}',
            qos=1,
            packet_id=7,
            protocol="5.0",
            response_topic="replies/gw/sub",
            correlation_data=b"corr-1",
        )
        # Skip fixed header + varint
        _, ppos = tr.decode_varint_from_buffer(pkt, 1)
        topic, ppos = tr.decode_utf8(pkt, ppos)
        pid = struct.unpack_from("!H", pkt, ppos)[0]
        ppos += 2
        props, ppos = tr.decode_properties(pkt, ppos)
        self.assertEqual(topic, "device-management/deviceManagement/telemetry/create")
        self.assertEqual(pid, 7)
        self.assertEqual(props["response_topic"], "replies/gw/sub")
        self.assertEqual(props["correlation_data"], b"corr-1")
        self.assertEqual(pkt[ppos:], b'{"temperature":42}')

        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "api-key"
            sec.write_text("k_test_secret\n", encoding="utf-8")
            os.chmod(sec, 0o644)
            with self.assertRaisesRegex(tr.MQTTError, "0600"):
                tr.read_secret_0600(sec, label="ApiKey")
            os.chmod(sec, 0o600)
            self.assertEqual(tr.read_secret_0600(sec, label="ApiKey"), "k_test_secret")

    def test_replay_and_live_stream_across_all_four_apps_over_ws_and_tcp(self):
        for use_ws in (True, False):
            broker = _MockBroker(use_ws=use_ws).start()
            try:
                scheme = "ws" if use_ws else "mqtt"
                mqtt_url = f"{scheme}://127.0.0.1:{broker.port}/mqtt" if use_ws else f"{scheme}://127.0.0.1:{broker.port}"
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    sec_dir = tmp_path / "secrets"
                    sec_dir.mkdir()
                    for fname in (
                        "device-management.api-key",
                        "chess-room-booking.api-key",
                        "vendor-managed-inventory.store_inventory_service.api-key",
                        "vendor-managed-inventory.replenishment_order_service.api-key",
                        "member-loyalty.api-key",
                    ):
                        f = sec_dir / fname
                        f.write_text("ak_test_key\n", encoding="utf-8")
                        os.chmod(f, 0o600)

                    api_keys = scenarios.resolve_app_api_keys(apps=list(scenarios.APP_ORDER), state_dir=tmp_path)
                    out_dir = tmp_path / "report"
                    summary = scenarios.run_scenarios(
                        apps=list(scenarios.APP_ORDER),
                        mode="replay",
                        cycles=2,
                        interval_seconds=0.0,
                        spike_every=2,
                        namespace="panel",
                        mqtt_url=mqtt_url,
                        api_keys_by_app=api_keys,
                        ca_file=None,
                        trust_leaf=False,
                        target_address=None,
                        timeout=5.0,
                        output_dir=out_dir,
                        run_id="unit01",
                    )
                    self.assertTrue(summary["passed"])
                    self.assertEqual(summary["apps"]["device-management"]["derivedAlarmsObserved"], 3)
                    self.assertEqual(summary["apps"]["device-management"]["idempotentReplaysVerified"], 1)
                    self.assertEqual(summary["apps"]["device-management"]["negativeProbesPassed"], 2)
                    self.assertEqual(summary["apps"]["vendor-managed-inventory"]["derivedAlertsObserved"], 2)
                    self.assertEqual(summary["apps"]["vendor-managed-inventory"]["matchedSourceAlerts"], 2)
                    self.assertEqual(summary["apps"]["vendor-managed-inventory"]["negativeProbesPassed"], 2)
                    self.assertTrue(summary["apps"]["vendor-managed-inventory"]["protocol311Parity"])
                    self.assertEqual(summary["apps"]["chess-room-booking"]["derivedOccupanciesMatched"], 1)
                    self.assertEqual(summary["apps"]["chess-room-booking"]["derivedOrderEventsMatched"], 1)
                    self.assertEqual(summary["apps"]["chess-room-booking"]["negativeProbesPassed"], 2)
                    self.assertTrue(summary["apps"]["chess-room-booking"]["protocol311Verified"])
                    crb_intakes = [p for _, t, p in broker.recorded_publishes if t.endswith("/bookingIntake/create")]
                    self.assertTrue(crb_intakes and crb_intakes[0]["intakeKey"] == "FIXTURE-INTAKE-MQTTUNIT01-C1")
                    self.assertEqual(summary["apps"]["member-loyalty"]["derivedRewardsObserved"], 2)
                    self.assertEqual(summary["apps"]["member-loyalty"]["matchedSourceRewards"], 2)
                    self.assertEqual(summary["apps"]["member-loyalty"]["negativeProbesPassed"], 2)
                    self.assertTrue(summary["apps"]["member-loyalty"]["protocol311Parity"])
                    self.assertTrue((out_dir / "summary.json").is_file())
                    self.assertTrue((out_dir / "ledger.jsonl").is_file())

                    stream_summary = scenarios.run_scenarios(
                        apps=list(scenarios.APP_ORDER),
                        mode="live-stream",
                        cycles=2,
                        interval_seconds=0.0,
                        spike_every=2,
                        namespace="panel",
                        mqtt_url=mqtt_url,
                        api_keys_by_app=api_keys,
                        ca_file=None,
                        trust_leaf=False,
                        target_address=None,
                        timeout=5.0,
                        output_dir=tmp_path / "stream-report",
                        run_id="unit02",
                    )
                    self.assertTrue(stream_summary["passed"])
                    self.assertEqual(stream_summary["apps"]["device-management"]["telemetryCreated"], 2)
                    self.assertEqual(stream_summary["apps"]["chess-room-booking"]["bookingIntakesCreated"], 2)
            finally:
                broker.stop()

    def test_booking_intake_datetime_normalization_and_status_fields(self):
        crb_mqtt = app_registry.load_mqtt_scenario_module("chess-room-booking")
        base = {
            "id": 901,
            "merchantId": {"id": 1},
            "storeId": {"id": 2},
            "roomId": {"id": 3},
            "startAt": "2026-11-01 08:00:00.000",
            "endAt": "2026-11-01 08:45:00.000",
        }
        pending = crb_mqtt._build_booking_intake_from_order(
            {**base, "status": "pending_confirmation"},
            "FIXTURE-INTAKE-TEST-O1",
        )
        self.assertEqual(pending["startAt"], "2026-11-01T08:00:00.000Z")
        self.assertEqual(pending["endAt"], "2026-11-01T08:45:00.000Z")
        self.assertEqual(pending["holdUntil"], "2026-11-01T07:45:00.000Z")
        self.assertNotIn("releasedAt", pending)

        completed = crb_mqtt._build_booking_intake_from_order(
            {**base, "status": "completed"},
            "FIXTURE-INTAKE-TEST-O2",
        )
        self.assertNotIn("holdUntil", completed)
        self.assertEqual(completed["releasedAt"], "2026-11-01T08:45:00.000Z")
        self.assertEqual(completed["releaseReason"], "mqtt-sim-completed")

    def test_keepalive_ping_and_concurrent_duration_live_stream(self):
        broker = _MockBroker(use_ws=True).start()
        try:
            mqtt_url = f"ws://127.0.0.1:{broker.port}/mqtt"
            with tr.MQTTClient(
                url=mqtt_url,
                username="panel:keepalive-unit",
                password="ak_test_key",
                client_id="keepalive-unit",
                protocol="5.0",
                keepalive=1,
            ):
                deadline = tr.time.monotonic() + 2.0
                while tr.time.monotonic() < deadline and broker.ping_count < 1:
                    tr.time.sleep(0.05)
                self.assertGreaterEqual(broker.ping_count, 1)

            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                sec_dir = tmp_path / "secrets"
                sec_dir.mkdir()
                for fname in (
                    "device-management.api-key",
                    "chess-room-booking.api-key",
                    "vendor-managed-inventory.store_inventory_service.api-key",
                    "vendor-managed-inventory.replenishment_order_service.api-key",
                    "member-loyalty.api-key",
                ):
                    f = sec_dir / fname
                    f.write_text("ak_test_key\n", encoding="utf-8")
                    os.chmod(f, 0o600)
                api_keys = scenarios.resolve_app_api_keys(apps=list(scenarios.APP_ORDER), state_dir=tmp_path)
                out_dir = tmp_path / "dur-report"
                summary = scenarios.run_scenarios(
                    apps=list(scenarios.APP_ORDER),
                    mode="live-stream",
                    cycles=1,
                    duration_seconds=0.8,
                    interval_seconds=0.25,
                    spike_every=2,
                    namespace="panel",
                    mqtt_url=mqtt_url,
                    api_keys_by_app=api_keys,
                    ca_file=None,
                    trust_leaf=False,
                    target_address=None,
                    timeout=5.0,
                    output_dir=out_dir,
                    run_id="dur01",
                )
                self.assertTrue(summary["passed"])
                self.assertEqual(summary["durationSeconds"], 0.8)
                self.assertGreaterEqual(summary["apps"]["device-management"]["telemetryCreated"], 2)
                self.assertGreaterEqual(summary["apps"]["chess-room-booking"]["bookingIntakesCreated"], 2)
        finally:
            broker.stop()

    def test_disconnect_fails_fast_and_reconnect_restores_subscriptions(self):
        broker = _MockBroker(use_ws=True).start()
        try:
            mqtt_url = f"ws://127.0.0.1:{broker.port}/mqtt"
            with tr.MQTTClient(
                url=mqtt_url,
                username="panel:reconn-unit",
                password="ak_test_key",
                client_id="reconn-unit",
                protocol="5.0",
                timeout=5.0,
            ) as client:
                client.subscribe(["replies/reconn-unit"], qos=1)
                res1 = client.request_model("device-management/deviceManagement/device/query", {"pageSize": 1})
                self.assertEqual(res1["status"], "succeeded")

                broker.disconnect_all_clients()
                deadline = tr.time.monotonic() + 2.0
                while tr.time.monotonic() < deadline and client.is_connected:
                    tr.time.sleep(0.02)
                self.assertFalse(client.is_connected)

                t0 = tr.time.monotonic()
                with self.assertRaisesRegex(tr.MQTTError, "connection lost"):
                    client.publish("device-management/deviceManagement/telemetry/create", b"{}", qos=1)
                self.assertLess(tr.time.monotonic() - t0, 1.0)

                client.reconnect()
                self.assertTrue(client.is_connected)
                res2 = client.request_model("device-management/deviceManagement/device/query", {"pageSize": 1})
                self.assertEqual(res2["status"], "succeeded")
        finally:
            broker.stop()

    def test_query_last_page_or_find_walks_pages_without_pagination_total(self):
        broker = _MockBroker(use_ws=True).start()
        try:
            with broker._lock:
                broker._occupancies = [
                    {"id": 1000 + i, "orderId": {"id": 500 + i}, "intakeKey": f"CRB-I-ROW-{i}"}
                    for i in range(5)
                ]
            mqtt_url = f"ws://127.0.0.1:{broker.port}/mqtt"
            with tr.MQTTClient(
                url=mqtt_url,
                username="panel:page-unit",
                password="ak_test_key",
                client_id="page-unit",
                protocol="5.0",
                timeout=5.0,
            ) as client:
                client.subscribe(["replies/page-unit"], qos=1)
                ledger = scenarios.LedgerWriter(None)
                vals, matched, rec = scenarios._query_last_page_or_find(
                    client,
                    ledger,
                    app="chess-room-booking",
                    role="readback-page-test",
                    topic="chess-room-booking/chessRoomBooking/roomOccupancy/query",
                    match_fn=lambda rows: [r for r in rows if r["orderId"]["id"] == 504],
                    timeout=5.0,
                    page_size=2,
                    resilient=True,
                )
                self.assertEqual(rec, 0)
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["intakeKey"], "CRB-I-ROW-4")
                self.assertEqual(len(vals), 1)
        finally:
            broker.stop()

    def test_resolve_app_client_ids_and_cli_requires_client_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sec_dir = tmp_path / "secrets"
            sec_dir.mkdir()
            for fname in (
                "device-management.api-key",
                "vendor-managed-inventory.store_inventory_service.api-key",
                "vendor-managed-inventory.replenishment_order_service.api-key",
            ):
                f = sec_dir / fname
                f.write_text("sk_test_key\n", encoding="utf-8")
                os.chmod(f, 0o600)

            summary_path = tmp_path / "bootstrap-summary.json"
            summary_path.write_text(
                json.dumps(
                    {
                        "portal": {
                            "device-management": {"clientId": "client-dm-01"},
                            "vendor-managed-inventory": {
                                "services": {
                                    "store_inventory_service": {"clientId": "client-vmi-inv"},
                                    "replenishment_order_service": {"clientId": "client-vmi-rep"},
                                }
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            resolved = scenarios.resolve_app_client_ids(
                apps=["device-management", "vendor-managed-inventory"],
                state_dir=tmp_path,
                client_id_overrides={"vendor-managed-inventory.replenishment": "client-vmi-rep-override"},
            )
            self.assertEqual(resolved["device-management"], {"primary": "client-dm-01"})
            self.assertEqual(
                resolved["vendor-managed-inventory"],
                {"inventory": "client-vmi-inv", "replenishment": "client-vmi-rep-override"},
            )

            summary_path.unlink()
            with self.assertRaises(SystemExit) as ctx:
                cli.main([
                    "replay",
                    "--namespace",
                    "t001",
                    "--apps",
                    "device-management",
                    "--mqtt-url",
                    "ws://127.0.0.1:1883/mqtt",
                    "--state-dir",
                    str(tmp_path),
                ])
            self.assertIn("device-management.primary", str(ctx.exception))
            self.assertIn("--client-id-map", str(ctx.exception))

    def test_offline_plan_cli_prints_valid_json(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["plan", "--namespace", "t001", "--cycles", "4"])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(plan["namespace"], "t001")
        self.assertEqual(set(plan["apps"].keys()), {"device-management", "vendor-managed-inventory", "chess-room-booking", "member-loyalty"})


if __name__ == "__main__":
    unittest.main()
