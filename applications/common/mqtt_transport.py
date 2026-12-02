"""Zero-dependency pure-stdlib MQTT 3.1.1 / 5.0 client over TCP/TLS or RFC 6455 WebSocket (ws/wss)."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import ssl
import stat
import struct
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit


WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# MQTT 5.0 property value kinds for safe forward-compatible decoding.
_PROP_BYTE = frozenset({0x01, 0x17, 0x19, 0x24, 0x25, 0x28, 0x29, 0x2A})
_PROP_U16 = frozenset({0x13, 0x21, 0x22, 0x23})
_PROP_U32 = frozenset({0x02, 0x11, 0x18, 0x27})
_PROP_VARINT = frozenset({0x0B})
_PROP_BINARY = frozenset({0x09, 0x16})
_PROP_UTF8 = frozenset({0x03, 0x08, 0x12, 0x15, 0x1A, 0x1C, 0x1F})
_PROP_PAIR = frozenset({0x26})


class MQTTError(RuntimeError):
    """Raised when an MQTT or WebSocket protocol or connection failure occurs."""


def read_secret_0600(path: Path | str, env_name: str | None = None, label: str = "secret") -> str:
    """Read a trimmed secret from a regular file strictly owned by uid with mode 0600."""
    if path is not None and str(path).strip():
        target = Path(path).expanduser()
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise MQTTError(f"{label} file requires owned regular file with mode 0600: {target}")
            raw = os.read(fd, 16385)
            if len(raw) > 16384:
                raise MQTTError(f"{label} file too large: {target}")
            value = raw.decode("utf-8").strip()
        finally:
            os.close(fd)
    elif env_name:
        value = os.environ.get(env_name, "").strip()
    else:
        value = ""
    if not value:
        raise MQTTError(f"{label} is empty")
    return value


def build_ssl_context(ca_file: Path | str | None = None, trust_leaf: bool = False) -> ssl.SSLContext:
    """Create a TLS context validating against CA cert (or optional self-signed leaf)."""
    if ca_file is None:
        return ssl.create_default_context()
    ca_path = Path(ca_file).expanduser()
    if not ca_path.is_file():
        raise MQTTError(f"CA certificate file does not exist: {ca_path}")
    ctx = ssl.create_default_context(cafile=str(ca_path))
    if trust_leaf and hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


@dataclass
class MQTTMessage:
    """Decoded inbound MQTT PUBLISH message."""

    topic: str
    payload: bytes
    qos: int = 0
    response_topic: str | None = None
    correlation_data: bytes | None = None
    content_type: str | None = None
    user_properties: list[tuple[str, str]] = field(default_factory=list)

    def json(self) -> Any:
        return json.loads(self.payload.decode("utf-8"))


def encode_varint(value: int) -> bytes:
    if value < 0 or value > 268_435_455:
        raise MQTTError(f"MQTT varint out of range: {value}")
    out = bytearray()
    while True:
        encoded = value % 128
        value //= 128
        if value > 0:
            encoded |= 0x80
        out.append(encoded)
        if value == 0:
            return bytes(out)


def decode_varint_from_buffer(buf: bytes, offset: int) -> tuple[int, int]:
    multiplier = 1
    value = 0
    pos = offset
    while True:
        if pos >= len(buf):
            raise MQTTError("truncated MQTT varint")
        byte = buf[pos]
        pos += 1
        value += (byte & 0x7F) * multiplier
        if multiplier > 128 * 128 * 128:
            raise MQTTError("malformed MQTT varint")
        if (byte & 0x80) == 0:
            return value, pos
        multiplier *= 128


def encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > 65535:
        raise MQTTError("UTF-8 string exceeds MQTT 64KB limit")
    return struct.pack("!H", len(raw)) + raw


def encode_binary(data: bytes) -> bytes:
    if len(data) > 65535:
        raise MQTTError("binary field exceeds MQTT 64KB limit")
    return struct.pack("!H", len(data)) + data


def decode_utf8(buf: bytes, offset: int) -> tuple[str, int]:
    if offset + 2 > len(buf):
        raise MQTTError("truncated MQTT UTF-8 length")
    length = struct.unpack_from("!H", buf, offset)[0]
    end = offset + 2 + length
    if end > len(buf):
        raise MQTTError("truncated MQTT UTF-8 payload")
    return buf[offset + 2 : end].decode("utf-8"), end


def decode_binary(buf: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 2 > len(buf):
        raise MQTTError("truncated MQTT binary length")
    length = struct.unpack_from("!H", buf, offset)[0]
    end = offset + 2 + length
    if end > len(buf):
        raise MQTTError("truncated MQTT binary payload")
    return buf[offset + 2 : end], end


def decode_properties(buf: bytes, offset: int) -> tuple[dict[str, Any], int]:
    prop_len, pos = decode_varint_from_buffer(buf, offset)
    end = pos + prop_len
    if end > len(buf):
        raise MQTTError("truncated MQTT 5.0 properties")
    props: dict[str, Any] = {"user_properties": []}
    while pos < end:
        pid, pos = decode_varint_from_buffer(buf, pos)
        if pid in _PROP_BYTE:
            if pos + 1 > end:
                raise MQTTError("truncated MQTT 5.0 byte property")
            pos += 1
        elif pid in _PROP_U16:
            if pos + 2 > end:
                raise MQTTError("truncated MQTT 5.0 u16 property")
            pos += 2
        elif pid in _PROP_U32:
            if pos + 4 > end:
                raise MQTTError("truncated MQTT 5.0 u32 property")
            pos += 4
        elif pid in _PROP_VARINT:
            _, pos = decode_varint_from_buffer(buf, pos)
        elif pid in _PROP_BINARY:
            val, pos = decode_binary(buf, pos)
            if pid == 0x09:
                props["correlation_data"] = val
        elif pid in _PROP_UTF8:
            val, pos = decode_utf8(buf, pos)
            if pid == 0x03:
                props["content_type"] = val
            elif pid == 0x08:
                props["response_topic"] = val
        elif pid in _PROP_PAIR:
            k, pos = decode_utf8(buf, pos)
            v, pos = decode_utf8(buf, pos)
            props["user_properties"].append((k, v))
        else:
            raise MQTTError(f"unsupported MQTT 5.0 property id: 0x{pid:02x}")
    return props, end


def _open_tcp_socket(
    connect_host: str,
    port: int,
    *,
    tls: bool,
    ssl_context: ssl.SSLContext | None,
    server_hostname: str,
    timeout: float,
) -> socket.socket:
    sock = socket.create_connection((connect_host, port), timeout=timeout)
    if tls:
        ctx = ssl_context or build_ssl_context()
        try:
            sock = ctx.wrap_socket(sock, server_hostname=server_hostname)
        except Exception:
            sock.close()
            raise
    sock.settimeout(timeout)
    return sock


class _TCPByteTransport:
    """Raw TCP or TLS byte stream for mqtt:// and mqtts://."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._write_lock = threading.Lock()
        self._buf = bytearray()

    def settimeout(self, timeout: float | None) -> None:
        self._sock.settimeout(timeout)

    def send_bytes(self, data: bytes) -> None:
        with self._write_lock:
            self._sock.sendall(data)

    def recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("MQTT TCP connection closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class _WebSocketByteTransport:
    """Minimal RFC 6455 WebSocket binary stream carrying MQTT frames (subprotocol='mqtt')."""

    def __init__(self, sock: socket.socket, path: str, host_header: str) -> None:
        self._sock = sock
        self._write_lock = threading.Lock()
        self._payload_buf = bytearray()
        self._raw_buf = bytearray()
        self._handshake(path=path, host_header=host_header)

    def _handshake(self, *, path: str, host_header: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1(key.encode("ascii") + WS_GUID).digest()).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Protocol: mqtt\r\n"
            f"\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise MQTTError("WebSocket upgrade failed: connection closed before headers")
            raw.extend(chunk)
            if len(raw) > 32768:
                raise MQTTError("WebSocket upgrade response headers too large")
        sep = raw.index(b"\r\n\r\n")
        head = raw[:sep].decode("latin-1")
        remainder = raw[sep + 4 :]
        if remainder:
            self._raw_buf.extend(remainder)

        lines = head.split("\r\n")
        status_line = lines[0] if lines else ""
        if " 101 " not in status_line:
            raise MQTTError(f"WebSocket upgrade rejected: {status_line}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raise MQTTError("WebSocket upgrade Sec-WebSocket-Accept mismatch")

    def settimeout(self, timeout: float | None) -> None:
        self._sock.settimeout(timeout)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 65535:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._write_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_bytes(self, data: bytes) -> None:
        self._send_frame(0x02, data)

    def _recv_raw_exact(self, n: int) -> bytes:
        while len(self._raw_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._raw_buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed by peer")
            self._raw_buf.extend(chunk)
        out = bytes(self._raw_buf[:n])
        del self._raw_buf[:n]
        return out

    def _read_next_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._recv_raw_exact(2)
        opcode = b1 & 0x0F
        masked = (b2 & 0x80) != 0
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_raw_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_raw_exact(8))[0]
        mask_key = self._recv_raw_exact(4) if masked else b""
        payload = self._recv_raw_exact(length) if length > 0 else b""
        if masked and length > 0:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    def recv_exact(self, n: int) -> bytes:
        while len(self._payload_buf) < n:
            opcode, payload = self._read_next_frame()
            if opcode in (0x00, 0x01, 0x02):
                self._payload_buf.extend(payload)
            elif opcode == 0x09:  # Ping -> masked Pong
                self._send_frame(0x0A, payload)
            elif opcode == 0x0A:  # Pong
                continue
            elif opcode == 0x08:  # Close
                raise EOFError("WebSocket closed by broker")
            else:
                raise MQTTError(f"unexpected WebSocket opcode: 0x{opcode:02x}")
        out = bytes(self._payload_buf[:n])
        del self._payload_buf[:n]
        return out

    def close(self) -> None:
        try:
            self._send_frame(0x08, b"")
        except Exception:
            pass
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


def encode_connect_packet(
    *,
    client_id: str,
    username: str,
    password: str,
    protocol: str = "5.0",
    keepalive: int = 30,
) -> bytes:
    if protocol not in ("3.1.1", "5.0"):
        raise MQTTError(f"unsupported MQTT protocol version: {protocol}")
    level = 5 if protocol == "5.0" else 4
    flags = 0x02 | 0x80 | 0x40  # Clean Start + Username + Password
    var = bytearray()
    var.extend(encode_utf8("MQTT"))
    var.append(level)
    var.append(flags)
    var.extend(struct.pack("!H", keepalive))
    if level == 5:
        var.extend(b"\x00")  # empty properties
    payload = bytearray()
    payload.extend(encode_utf8(client_id))
    payload.extend(encode_utf8(username))
    payload.extend(encode_utf8(password))
    body = bytes(var) + bytes(payload)
    return bytes([0x10]) + encode_varint(len(body)) + body


def encode_subscribe_packet(packet_id: int, topics: list[str], *, qos: int = 1, protocol: str = "5.0") -> bytes:
    var = bytearray(struct.pack("!H", packet_id))
    if protocol == "5.0":
        var.extend(b"\x00")
    payload = bytearray()
    for topic in topics:
        payload.extend(encode_utf8(topic))
        payload.append(qos & 0x03)
    body = bytes(var) + bytes(payload)
    return bytes([0x82]) + encode_varint(len(body)) + body


def encode_publish_packet(
    *,
    topic: str,
    payload: bytes,
    qos: int = 1,
    packet_id: int = 0,
    protocol: str = "5.0",
    response_topic: str | None = None,
    correlation_data: bytes | None = None,
    content_type: str | None = "application/json",
) -> bytes:
    if qos not in (0, 1):
        raise MQTTError(f"unsupported QoS level: {qos}")
    var = bytearray()
    var.extend(encode_utf8(topic))
    if qos > 0:
        var.extend(struct.pack("!H", packet_id))
    if protocol == "5.0":
        props = bytearray()
        if content_type:
            props.append(0x03)
            props.extend(encode_utf8(content_type))
        if response_topic:
            props.append(0x08)
            props.extend(encode_utf8(response_topic))
        if correlation_data:
            props.append(0x09)
            props.extend(encode_binary(correlation_data))
        var.extend(encode_varint(len(props)))
        var.extend(props)
    body = bytes(var) + payload
    header_byte = 0x30 | ((qos & 0x03) << 1)
    return bytes([header_byte]) + encode_varint(len(body)) + body


def encode_puback_packet(packet_id: int) -> bytes:
    return bytes([0x40, 0x02]) + struct.pack("!H", packet_id)


def encode_disconnect_packet(protocol: str = "5.0") -> bytes:
    if protocol == "5.0":
        return b"\xE0\x00"
    return b"\xE0\x00"


class MQTTClient:
    """Thread-safe MQTT 3.1.1 / 5.0 client with reply correlation and outbound event queues."""

    def __init__(
        self,
        *,
        url: str,
        username: str,
        password: str,
        client_id: str,
        protocol: str = "5.0",
        ca_file: Path | str | None = None,
        trust_leaf: bool = False,
        target_address: str | None = None,
        timeout: float = 15.0,
        keepalive: int = 30,
    ) -> None:
        if protocol not in ("3.1.1", "5.0"):
            raise MQTTError(f"unsupported protocol: {protocol}")
        self.url = url
        self.username = username
        self.password = password
        self.client_id = client_id
        self.protocol = protocol
        self.ca_file = ca_file
        self.trust_leaf = trust_leaf
        self.target_address = target_address
        self.timeout = timeout
        self.keepalive = keepalive

        self._transport: _TCPByteTransport | _WebSocketByteTransport | None = None
        self._reader: threading.Thread | None = None
        self._pinger: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False
        self._id_lock = threading.Lock()
        self._next_pid = 1
        self._pending_lock = threading.Lock()
        self._pending_puback: dict[int, tuple[threading.Event, list[int | None]]] = {}
        self._pending_suback: dict[int, tuple[threading.Event, list[list[int] | None]]] = {}
        self._reply_lock = threading.Lock()
        self._replies: deque[MQTTMessage] = deque()
        self._reply_cv = threading.Condition(self._reply_lock)
        self._event_lock = threading.Lock()
        self._events: deque[MQTTMessage] = deque()
        self._event_cv = threading.Condition(self._event_lock)
        self._fatal_error: Exception | None = None
        self._subscriptions: list[tuple[list[str], int]] = []

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and not self._closed and self._fatal_error is None

    def _alloc_pid(self) -> int:
        with self._id_lock:
            pid = self._next_pid
            self._next_pid = 1 if self._next_pid >= 65535 else self._next_pid + 1
            return pid

    def _open_transport(self) -> _TCPByteTransport | _WebSocketByteTransport:
        parts = urlsplit(self.url)
        scheme = (parts.scheme or "").lower()
        hostname = parts.hostname
        if not hostname:
            raise MQTTError(f"invalid MQTT URL host: {self.url}")
        if scheme == "wss":
            port = parts.port or 443
            path = parts.path or "/mqtt"
            if parts.query:
                path = f"{path}?{parts.query}"
            host_header = hostname if port == 443 else f"{hostname}:{port}"
            sock = _open_tcp_socket(
                self.target_address or hostname,
                port,
                tls=True,
                ssl_context=build_ssl_context(self.ca_file, self.trust_leaf),
                server_hostname=hostname,
                timeout=self.timeout,
            )
            return _WebSocketByteTransport(sock, path=path, host_header=host_header)
        if scheme == "ws":
            port = parts.port or 80
            path = parts.path or "/mqtt"
            if parts.query:
                path = f"{path}?{parts.query}"
            host_header = hostname if port == 80 else f"{hostname}:{port}"
            sock = _open_tcp_socket(
                self.target_address or hostname,
                port,
                tls=False,
                ssl_context=None,
                server_hostname=hostname,
                timeout=self.timeout,
            )
            return _WebSocketByteTransport(sock, path=path, host_header=host_header)
        if scheme == "mqtts":
            port = parts.port or 8883
            sock = _open_tcp_socket(
                self.target_address or hostname,
                port,
                tls=True,
                ssl_context=build_ssl_context(self.ca_file, self.trust_leaf),
                server_hostname=hostname,
                timeout=self.timeout,
            )
            return _TCPByteTransport(sock)
        if scheme == "mqtt":
            port = parts.port or 1883
            sock = _open_tcp_socket(
                self.target_address or hostname,
                port,
                tls=False,
                ssl_context=None,
                server_hostname=hostname,
                timeout=self.timeout,
            )
            return _TCPByteTransport(sock)
        raise MQTTError(f"unsupported MQTT URL scheme: {scheme}")

    def _read_packet(self, transport: _TCPByteTransport | _WebSocketByteTransport) -> tuple[int, int, bytes]:
        first = transport.recv_exact(1)[0]
        ptype = (first >> 4) & 0x0F
        flags = first & 0x0F
        multiplier = 1
        rem_len = 0
        while True:
            b = transport.recv_exact(1)[0]
            rem_len += (b & 0x7F) * multiplier
            if multiplier > 128 * 128 * 128:
                raise MQTTError("malformed MQTT remaining length")
            if (b & 0x80) == 0:
                break
            multiplier *= 128
        body = transport.recv_exact(rem_len) if rem_len > 0 else b""
        return ptype, flags, body

    def connect(self) -> None:
        if self._transport is not None:
            return
        transport = self._open_transport()
        self._transport = transport
        try:
            transport.send_bytes(
                encode_connect_packet(
                    client_id=self.client_id,
                    username=self.username,
                    password=self.password,
                    protocol=self.protocol,
                    keepalive=self.keepalive,
                )
            )
            ptype, _, body = self._read_packet(transport)
            if ptype != 2 or len(body) < 2:
                raise MQTTError(f"expected CONNACK, got packet type {ptype}")
            reason = body[1]
            if reason != 0:
                raise MQTTError(f"MQTT CONNACK rejected connection (protocol={self.protocol}, code=0x{reason:02x})")
            transport.settimeout(None)
        except Exception:
            transport.close()
            self._transport = None
            raise

        self._stop.clear()
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, name=f"mqtt-reader-{self.client_id}", daemon=True)
        self._reader.start()
        if self.keepalive > 0:
            self._pinger = threading.Thread(target=self._ping_loop, name=f"mqtt-pinger-{self.client_id}", daemon=True)
            self._pinger.start()

    def _ping_loop(self) -> None:
        interval = max(0.2, self.keepalive / 2.0)
        while not self._stop.wait(timeout=interval):
            transport = self._transport
            if transport is None or self._closed:
                break
            try:
                transport.send_bytes(b"\xC0\x00")
            except Exception:
                break

    def _read_loop(self) -> None:
        assert self._transport is not None
        transport = self._transport
        try:
            while not self._stop.is_set():
                ptype, flags, body = self._read_packet(transport)
                if ptype == 3:  # PUBLISH
                    self._handle_publish(flags, body, transport)
                elif ptype == 4:  # PUBACK
                    if len(body) >= 2:
                        pid = struct.unpack_from("!H", body, 0)[0]
                        reason = body[2] if (self.protocol == "5.0" and len(body) >= 3) else 0
                        with self._pending_lock:
                            entry = self._pending_puback.pop(pid, None)
                        if entry is not None:
                            entry[1][0] = reason
                            entry[0].set()
                elif ptype == 9:  # SUBACK
                    if len(body) >= 2:
                        pid = struct.unpack_from("!H", body, 0)[0]
                        pos = 2
                        if self.protocol == "5.0":
                            _, pos = decode_properties(body, pos)
                        codes = list(body[pos:])
                        with self._pending_lock:
                            entry = self._pending_suback.pop(pid, None)
                        if entry is not None:
                            entry[1][0] = codes
                            entry[0].set()
                elif ptype == 13:  # PINGRESP
                    continue
                elif ptype == 14:  # DISCONNECT
                    raise EOFError("broker sent DISCONNECT")
        except Exception as exc:
            if not self._stop.is_set():
                self._fatal_error = exc
                with self._reply_cv:
                    self._reply_cv.notify_all()
                with self._event_cv:
                    self._event_cv.notify_all()
                with self._pending_lock:
                    for ev, _ in self._pending_puback.values():
                        ev.set()
                    for ev, _ in self._pending_suback.values():
                        ev.set()

    def _handle_publish(self, flags: int, body: bytes, transport: Any) -> None:
        qos = (flags >> 1) & 0x03
        topic, pos = decode_utf8(body, 0)
        pid = 0
        if qos > 0:
            if pos + 2 > len(body):
                raise MQTTError("truncated PUBLISH packet id")
            pid = struct.unpack_from("!H", body, pos)[0]
            pos += 2
        props: dict[str, Any] = {}
        if self.protocol == "5.0":
            props, pos = decode_properties(body, pos)
        payload = body[pos:]
        if qos == 1:
            transport.send_bytes(encode_puback_packet(pid))
        msg = MQTTMessage(
            topic=topic,
            payload=payload,
            qos=qos,
            response_topic=props.get("response_topic"),
            correlation_data=props.get("correlation_data"),
            content_type=props.get("content_type"),
            user_properties=list(props.get("user_properties") or []),
        )
        if topic.startswith("replies/") or topic.startswith(f"{self.username.split(':', 1)[0]}/replies/"):
            with self._reply_cv:
                self._replies.append(msg)
                self._reply_cv.notify_all()
        else:
            with self._event_cv:
                self._events.append(msg)
                self._event_cv.notify_all()

    def subscribe(self, topics: list[str], *, qos: int = 1, _record: bool = True) -> list[int]:
        if self._transport is None or self._closed:
            raise MQTTError("MQTT client is not connected")
        if self._fatal_error is not None:
            raise MQTTError(f"MQTT connection lost before subscribe: {self._fatal_error}")
        pid = self._alloc_pid()
        ev = threading.Event()
        slot: list[list[int] | None] = [None]
        with self._pending_lock:
            self._pending_suback[pid] = (ev, slot)
        self._transport.send_bytes(encode_subscribe_packet(pid, topics, qos=qos, protocol=self.protocol))
        if not ev.wait(self.timeout):
            with self._pending_lock:
                self._pending_suback.pop(pid, None)
            raise MQTTError(f"SUBACK timed out for {topics}")
        if self._fatal_error is not None and slot[0] is None:
            raise MQTTError(f"MQTT reader failed while waiting for SUBACK: {self._fatal_error}")
        codes = slot[0] or []
        if len(codes) != len(topics) or any(code >= 0x80 for code in codes):
            raise MQTTError(f"SUBSCRIBE rejected for {topics}: reason_codes={codes}")
        if _record:
            entry = (list(topics), qos)
            if entry not in self._subscriptions:
                self._subscriptions.append(entry)
        return codes

    def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: int = 1,
        response_topic: str | None = None,
        correlation_data: bytes | None = None,
        content_type: str | None = "application/json",
    ) -> None:
        if self._transport is None or self._closed:
            raise MQTTError("MQTT client is not connected")
        if self._fatal_error is not None:
            raise MQTTError(f"MQTT connection lost before publish to {topic}: {self._fatal_error}")
        pid = self._alloc_pid() if qos > 0 else 0
        ev: threading.Event | None = None
        slot: list[int | None] | None = None
        if qos == 1:
            ev = threading.Event()
            slot = [None]
            with self._pending_lock:
                self._pending_puback[pid] = (ev, slot)
        pkt = encode_publish_packet(
            topic=topic,
            payload=payload,
            qos=qos,
            packet_id=pid,
            protocol=self.protocol,
            response_topic=response_topic,
            correlation_data=correlation_data,
            content_type=content_type,
        )
        try:
            self._transport.send_bytes(pkt)
        except OSError as exc:
            if ev is not None:
                with self._pending_lock:
                    self._pending_puback.pop(pid, None)
            raise MQTTError(f"MQTT publish failed for topic={topic}: {exc}") from exc
        if ev is not None and slot is not None:
            if not ev.wait(self.timeout):
                with self._pending_lock:
                    self._pending_puback.pop(pid, None)
                raise MQTTError(f"PUBACK timed out for topic={topic}")
            if self._fatal_error is not None and slot[0] is None:
                raise MQTTError(f"MQTT reader failed waiting for PUBACK: {self._fatal_error}")
            if slot[0] is not None and slot[0] >= 0x80:
                raise MQTTError(f"PUBACK rejected publish to {topic}: code=0x{slot[0]:02x}")

    def request_model(
        self,
        topic: str,
        payload_obj: dict[str, Any],
        *,
        correlation_data: bytes | None = None,
        response_topic: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Publish JSON model command (QoS 1) and wait for Gateway's ReplyReceipt on replies/<clientId>."""
        if self._fatal_error is not None:
            raise MQTTError(f"MQTT connection lost before request to {topic}: {self._fatal_error}")
        wait_s = self.timeout if timeout is None else timeout
        corr = correlation_data
        if self.protocol == "5.0" and corr is None:
            corr = secrets.token_hex(8).encode("ascii")

        expected_entity = self._expected_entity_from_topic(topic)
        expected_op = self._expected_op_from_topic(topic)

        raw_payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        self.publish(
            topic,
            raw_payload,
            qos=1,
            response_topic=response_topic if self.protocol == "5.0" else None,
            correlation_data=corr if self.protocol == "5.0" else None,
        )

        deadline = time.monotonic() + wait_s
        with self._reply_cv:
            while True:
                for idx, msg in enumerate(self._replies):
                    if self.protocol == "5.0" and corr is not None:
                        if msg.correlation_data != corr:
                            continue
                        if response_topic and msg.topic != response_topic:
                            continue
                    receipt = msg.json()
                    if self.protocol == "3.1.1":
                        if receipt.get("entity") and receipt.get("entity") != expected_entity:
                            continue
                        if receipt.get("operation") and receipt.get("operation") != expected_op:
                            continue
                    del self._replies[idx]
                    return receipt
                if self._fatal_error is not None:
                    raise MQTTError(f"MQTT connection closed waiting for reply to {topic}: {self._fatal_error}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MQTTError(f"timed out after {wait_s:.1f}s waiting for MQTT reply receipt for {topic}")
                self._reply_cv.wait(timeout=remaining)

    def wait_event(
        self,
        predicate: Callable[[MQTTMessage], bool],
        *,
        timeout: float = 8.0,
    ) -> MQTTMessage | None:
        deadline = time.monotonic() + timeout
        with self._event_cv:
            while True:
                for idx, msg in enumerate(self._events):
                    if predicate(msg):
                        del self._events[idx]
                        return msg
                if self._fatal_error is not None:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._event_cv.wait(timeout=remaining)

    @staticmethod
    def _expected_op_from_topic(topic: str) -> str:
        segs = topic.split("/")
        if len(segs) >= 2 and segs[-2] == "action":
            return "action"
        return segs[-1]

    @staticmethod
    def _expected_entity_from_topic(topic: str) -> str:
        segs = topic.split("/")
        if len(segs) >= 2 and segs[-2] == "action":
            model_segs = segs[1:-2]
        else:
            model_segs = segs[1:-1]
        return "/" + "/".join(model_segs)

    def reconnect(self) -> None:
        """Close the current connection and re-establish session + saved subscriptions."""
        saved_subs = list(self._subscriptions)
        self.close()
        self._fatal_error = None
        self._closed = False
        self._reader = None
        self._pinger = None
        with self._pending_lock:
            self._pending_puback.clear()
            self._pending_suback.clear()
        with self._reply_lock:
            self._replies.clear()
        with self._event_lock:
            self._events.clear()
        self.connect()
        for topics, qos in saved_subs:
            self.subscribe(topics, qos=qos, _record=False)

    def close(self) -> None:
        self._closed = True
        self._stop.set()
        if self._transport is not None:
            try:
                self._transport.send_bytes(encode_disconnect_packet(self.protocol))
            except Exception:
                pass
            self._transport.close()
            self._transport = None
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=2.0)
        if self._pinger is not None and self._pinger.is_alive():
            self._pinger.join(timeout=2.0)

    def __enter__(self) -> "MQTTClient":
        if self._transport is None:
            self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
