#!/usr/bin/env python3
"""Offline unit tests for common/deploy_runtime.py (local mock HTTPS/HTTP test server + unit checks)."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import ssl
import stat
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

TESTS_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = TESTS_DIR.parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

import common.deploy_runtime as bsa


class _MockHttpHandler(BaseHTTPRequestHandler):
    server_state: dict = {}

    def log_message(self, format, *args):  # noqa: A002
        return

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):  # noqa: N802
        parsed = urlsplit(self.path)
        state = self.__class__.server_state
        state["requests"].append(("GET", parsed.path, dict(self.headers)))

        if parsed.path == "/api/v1/web/auth/login":
            self.send_response(302)
            self.send_header("Location", "/oauth/login?transaction=tx-1")
            self.end_headers()
            return
        if parsed.path == "/oauth/login":
            qs = parse_qs(parsed.query)
            tx = qs.get("transaction", ["tx-1"])[0]
            if tx == "tx-pw":
                payload = {
                    "interaction": "password_change",
                    "transaction": tx,
                    "namespace": "panel",
                    "csrfToken": "csrf-pw-1",
                }
            else:
                payload = {
                    "interaction": "login",
                    "transaction": tx,
                    "namespace": "panel",
                    "csrfToken": "csrf-123",
                }
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "cas_csrf=csrf-123; Path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))
            return
        if parsed.path == "/oauth/consent":
            tx = parse_qs(parsed.query).get("transaction", ["tx-consent"])[0]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "interaction": "consent",
                "transaction": tx,
                "namespace": "panel",
                "csrfToken": "csrf-consent-1",
            }).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/auth/callback":
            self.send_response(200)
            self.send_header("Set-Cookie", "bff_sid=sess-ok; Path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if parsed.path == "/api/v1/web/proxy/panel/profile":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"account": "platform-admin"}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/panel/application/definitions/":
            defs = state.get("definitions", [])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"values": defs, "pagination": {"total": len(defs), "hasMore": False}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/panel/application/installations/":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"values": state["installations"]}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/panel/application/installations/storage-options/":
            state["storage_options_qs"] = parse_qs(parsed.query)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"allocation": {"available": True}}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/panel/operations/namespaces/panel/application-deployment-requests/77/runtime-options":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"values": [{"kind": "base", "id": "b1"}, {"kind": "gateway", "id": "g1"}]}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/panel/operations/namespaces/panel/application-deployment-operations/op-1":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"status": "succeeded"}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/cas/oauth/authorize":
            qs = parse_qs(parsed.query)
            state["authorize_qs"] = qs
            tx = "tx-pkce-pw" if state.get("pkce_force_pw_change") else "tx-pkce"
            self.send_response(302)
            self.send_header("Location", f"/oauth/login?transaction={tx}")
            self.end_headers()
            return
        if parsed.path == "/api/v1/web/proxy/panel/application/definitions/91/actions":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"actions": [{"key": "sweep-open-alarms"}]}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/apps/application/runtimes/device-management":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"readIdentity": state["read_identity"]}}).encode("utf-8"))
            return
        if parsed.path == "/api/v1/web/proxy/apps/entity/values/":
            state["entity_values_hdrs"] = dict(self.headers)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"values": [{"id": 501, "version": 2}]}).encode("utf-8"))
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):  # noqa: N802
        parsed = urlsplit(self.path)
        body = self._read_body()
        state = self.__class__.server_state
        state["requests"].append(("POST", parsed.path, dict(self.headers)))
        state["bodies"][parsed.path] = body.decode("utf-8", "replace")

        if parsed.path == "/oauth/login":
            form = parse_qs(body.decode("utf-8"))
            state["login_origin"] = self.headers.get("Origin")
            tx = form.get("transaction", [""])[0]
            if tx == "tx-pkce-pw":
                loc = "/login/cas?namespace=panel&transaction=tx-pw"
            elif tx == "tx-pkce":
                st = state["authorize_qs"]["state"][0]
                loc = f"{state['authorize_qs']['redirect_uri'][0]}?code=code-1&state={st}"
            else:
                loc = "/api/v1/web/auth/callback?code=web-1"
            self.send_response(302)
            self.send_header("Set-Cookie", "cas_sso=sso-cookie-1; Path=/; HttpOnly")
            self.send_header("Location", loc)
            self.end_headers()
            return

        if parsed.path == "/oauth/password/change":
            state["pw_change_origin"] = self.headers.get("Origin")
            state["pw_change_form"] = parse_qs(body.decode("utf-8"))
            self.send_response(302)
            self.send_header("Location", "/oauth/consent?transaction=tx-consent&namespace=panel")
            self.end_headers()
            return

        if parsed.path == "/oauth/consent":
            state["consent_origin"] = self.headers.get("Origin")
            st = state["authorize_qs"]["state"][0]
            loc = f"{state['authorize_qs']['redirect_uri'][0]}?code=code-1&state={st}"
            self.send_response(302)
            self.send_header("Location", loc)
            self.end_headers()
            return

        if parsed.path == "/api/v1/web/proxy/files/self/files/upload-references/":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"uploadRef": "ref-1"}}).encode("utf-8"))
            return

        if parsed.path == "/api/v1/web/proxy/panel/application/definitions/imports/":
            imported = state.get("next_imported_definition") or {
                "id": 91,
                "uuid": bsa.APP_SPECS["device-management"]["uuid"],
                "name": "device-management",
                "showName": "设备管理",
                "catalog": "模拟应用",
                "updateTime": 1700000001000,
            }
            state.setdefault("definitions", []).append(imported)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": imported}).encode("utf-8"))
            return

        if parsed.path.startswith("/api/v1/web/proxy/panel/application/definitions/") and parsed.path.endswith("/revisions/preview"):
            state["definition_preview_payload"] = json.loads(body.decode("utf-8"))
            preview = state.get("definition_preview") or {
                "compatible": True,
                "entityCount": 6,
                "digest": "sha256:defprev1",
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": preview}).encode("utf-8"))
            return

        if parsed.path == "/api/v1/web/proxy/panel/application/model-packages/imports/":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "value": {
                    "id": 55,
                    "applicationUuid": bsa.APP_SPECS["device-management"]["uuid"],
                    "artifactDigest": "sha256:abc123",
                }
            }).encode("utf-8"))
            return

        if parsed.path == "/api/v1/web/proxy/panel/application/deployment-requests/":
            state["deployment_req_body"] = json.loads(body.decode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"id": 77, "version": 1, "namespace": "panel"}}).encode("utf-8"))
            return

        if parsed.path == "/api/v1/web/proxy/panel/operations/namespaces/panel/application-deployment-requests/77/approve":
            state["installations"].append({
                "id": 12,
                "deploymentId": "d1",
                "applicationUuid": bsa.APP_SPECS["device-management"]["uuid"],
                "status": "ready",
                "receipt": {"runtimeApplicationUuid": "rt-dm-1"},
            })
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"operationId": "op-1"}}).encode("utf-8"))
            return

        if parsed.path == "/api/v1/cas/oauth/token":
            state["token_cookie_header"] = self.headers.get("Cookie")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"access_token": state["issued_token"]}).encode("utf-8"))
            return

        if parsed.path.endswith("/authority/preview"):
            doc = json.loads(body.decode("utf-8"))
            state["preview_payload"] = doc
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"value": {"effectiveRoles": []}}).encode("utf-8"))
            return

        if parsed.path in ("/api/v1/apps/entity/action/execute/", "/api/v1/apps/application/action/execute/"):
            req_doc = json.loads(body.decode("utf-8"))
            state.setdefault("action_calls", []).append({
                "path": parsed.path,
                "headers": dict(self.headers),
                "body": req_doc,
            })
            resp_doc = state.get("action_override", {}).get(parsed.path) or {
                "error": None,
                "value": {"output": {"status": "ok", "path": parsed.path}},
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp_doc).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


class _PlainHttpSession(bsa.HttpSession):
    def __init__(self, base_http_url: str, *, use_cookies: bool = True):
        # Allow local http://127.0.0.1 for unit test mocks without HTTPS sockets.
        self.base_url = base_http_url.rstrip("/")
        self.timeout = 10
        from http.cookiejar import CookieJar
        from urllib.request import HTTPCookieProcessor, HTTPHandler, build_opener

        self.cookie_jar = CookieJar() if use_cookies else None
        handlers = [bsa._NoRedirectHandler(), HTTPHandler()]
        if self.cookie_jar is not None:
            handlers.append(HTTPCookieProcessor(self.cookie_jar))
        self.opener = build_opener(*handlers)


class BootstrapSimulatedAppsTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "requests": [],
            "bodies": {},
            "installations": [
                {"id": 11, "deploymentId": "d1", "applicationUuid": bsa.APP_SPECS["device-management"]["uuid"], "status": "ready"}
            ],
            "issued_token": "tok." + base64.urlsafe_b64encode(b"payload").decode() + ".sig",
            "token_cookie_header": "UNSET",
        }
        _MockHttpHandler.server_state = self.state
        self.server = HTTPServer(("127.0.0.1", 0), _MockHttpHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.http_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_dry_run_validates_packages_without_network(self):
        rc = bsa.main(["all", "--base-url", "https://panel.example.com", "--dry-run"])
        self.assertEqual(rc, 0)

    def test_rejects_panel_hub_subscription_endpoint(self):
        sess = _PlainHttpSession(self.http_url)
        with self.assertRaises(bsa.SafetyRefusal):
            sess.proxy_json("POST", "/api/v1/web/proxy/panel/hub/subscriptions/", payload={"service": 1})

    def test_handles_401_csrf_login_and_refuses_ready_without_reuse_existing(self):
        sess = _PlainHttpSession(self.http_url)
        profile = bsa.authenticate_bff_session(sess, namespace="panel", account="platform-admin", password="pw")
        self.assertEqual(profile["value"]["account"], "platform-admin")

        # Also cover SPA redirect to /login/cas?transaction=... before GET /oauth/login.
        prompt, eff_ns = bsa._resolve_cas_login_prompt(
            sess,
            f"{self.http_url}/login/cas?namespace=panel&transaction=tx-spa",
            200,
            b"<html>SPA</html>",
            namespace="panel",
        )
        self.assertEqual(prompt["transaction"], "tx-spa")
        self.assertEqual(prompt["csrfToken"], "csrf-123")
        self.assertEqual(eff_ns, "panel")

        with self.assertRaises(bsa.SafetyRefusal):
            bsa.ensure_installations(
                sess,
                bsa.resolve_platform_root(),
                namespace="panel",
                apps=["device-management"],
                reuse_existing=False,
            )

        reused = bsa.ensure_installations(
            sess,
            bsa.resolve_platform_root(),
            namespace="panel",
            apps=["device-management"],
            reuse_existing=True,
        )
        self.assertEqual(reused["device-management"]["action"], "reused")

    def test_preview_endpoint_authority_includes_account_id(self):
        sess = _PlainHttpSession(self.http_url)
        bsa.preview_endpoint_authority(
            sess,
            namespace="panel",
            endpoint_id=5,
            account_id=42,
            role_template_keys=["collector"],
            scope="openid",
            status=2,
            start_time=100,
            expire_time=200,
        )
        self.assertEqual(self.state["preview_payload"]["accountId"], 42)
        with self.assertRaises(ValueError):
            bsa.preview_endpoint_authority(
                sess, namespace="panel", endpoint_id=5, account_id=0,
                role_template_keys=[], scope="", status=2, start_time=0, expire_time=0,
            )

    def test_pkce_token_exchange_sends_no_cookies_and_rejects_oversized_jwt(self):
        orig_cls = bsa.HttpSession
        http_url = self.http_url

        class _NoHttpsPatch:
            def __call__(self, base_url, ssl_context, *, use_cookies=True, timeout=30):
                return _PlainHttpSession(http_url, use_cookies=use_cookies)

        bsa.HttpSession = _NoHttpsPatch()  # type: ignore[assignment]
        try:
            tok = bsa.acquire_pkce_access_token(
                "https://panel.example.com",
                ssl.create_default_context(),
                namespace="panel",
                account="crb-sim-operator",
                password="pw",
                client_id="cid-1",
                redirect_uri="http://127.0.0.1/cb",
            )
            self.assertEqual(tok, self.state["issued_token"])
            self.assertIsNone(self.state["token_cookie_header"])

            self.state["issued_token"] = "A" * (bsa.MAX_ACTION_TOKEN_BYTES + 1)
            with self.assertRaises(bsa.SafetyRefusal):
                bsa.acquire_pkce_access_token(
                    "https://panel.example.com",
                    ssl.create_default_context(),
                    namespace="panel",
                    account="crb-sim-operator",
                    password="pw",
                    client_id="cid-1",
                    redirect_uri="http://127.0.0.1/cb",
                )
        finally:
            bsa.HttpSession = orig_cls  # type: ignore[assignment]

    def test_secret_file_permissions_enforced(self):
        with tempfile.TemporaryDirectory(prefix="bsa-secret-") as tmp:
            sec_path = Path(tmp) / "secrets/api.key"
            bsa.write_secret_file(sec_path, "secret-value")
            self.assertEqual(stat.S_IMODE(sec_path.stat().st_mode), 0o600)
            self.assertEqual(bsa.read_secret_file(sec_path), "secret-value")
            os.chmod(sec_path, 0o644)
            with self.assertRaises(bsa.SafetyRefusal):
                bsa.read_secret_file(sec_path)

    def test_target_address_dry_run_and_custom_https_handler(self):
        import io
        from contextlib import redirect_stdout

        ctx = ssl.create_default_context()
        default_handler = bsa._make_https_handler(ctx, None)
        self.assertIs(type(default_handler), bsa.HTTPSHandler)
        custom_handler = bsa._make_https_handler(ctx, "192.168.13.47")
        self.assertIsNot(type(custom_handler), bsa.HTTPSHandler)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bsa.main([
                "all",
                "--base-url", "https://panel.local.vpc",
                "--target-address", "192.168.13.47",
                "--dry-run",
            ])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(plan["targetAddress"], "192.168.13.47")

    def test_ensure_installations_uses_artifact_digest_and_captures_runtime_uuid(self):
        self.state["installations"] = []
        sess = _PlainHttpSession(self.http_url)
        installed = bsa.ensure_installations(
            sess,
            bsa.resolve_platform_root(),
            namespace="panel",
            apps=["device-management"],
            reuse_existing=False,
        )
        self.assertEqual(self.state["storage_options_qs"]["sourceDigest"], ["sha256:abc123"])
        self.assertEqual(self.state["deployment_req_body"]["expectedDigest"], "sha256:abc123")
        self.assertEqual(installed["device-management"]["runtimeApplicationUuid"], "rt-dm-1")

    def test_pkce_handles_password_change_consent_origin_and_action_scope(self):
        orig_cls = bsa.HttpSession
        http_url = self.http_url
        self.state["pkce_force_pw_change"] = True
        rotated: list[str] = []

        class _NoHttpsPatch:
            def __call__(self, base_url, ssl_context, *, use_cookies=True, timeout=30):
                return _PlainHttpSession(http_url, use_cookies=use_cookies)

        bsa.HttpSession = _NoHttpsPatch()  # type: ignore[assignment]
        try:
            tok = bsa.acquire_pkce_access_token(
                "https://panel.example.com",
                ssl.create_default_context(),
                namespace="panel",
                account="crb-sim-operator",
                password="initial-pw",
                client_id="cid-1",
                redirect_uri="https://panel.example.com/oauth/callback",
                on_password_changed=rotated.append,
            )
            self.assertEqual(tok, self.state["issued_token"])
            self.assertEqual(len(rotated), 1)
            self.assertEqual(self.state["pw_change_form"]["password"], [rotated[0]])
            self.assertEqual(self.state["login_origin"], http_url)
            self.assertEqual(self.state["pw_change_origin"], http_url)
            self.assertEqual(self.state["consent_origin"], http_url)
            self.assertIn("magicrunner.usage.apps.data.execute", self.state["authorize_qs"]["scope"][0])
            self.assertIsNone(self.state["token_cookie_header"])
        finally:
            bsa.HttpSession = orig_cls  # type: ignore[assignment]

    def test_run_seed_and_verify_does_not_precreate_dm_run_dir_before_init(self):
        with tempfile.TemporaryDirectory(prefix="bsa-runs-") as tmp:
            state_dir = bsa.ensure_private_dir(Path(tmp) / "state")
            secrets_dir = bsa.ensure_private_dir(state_dir / "secrets")
            orig_run = bsa._run_subprocess
            seen_cmds: list[list[str]] = []
            dm_existed_at_init: list[bool] = []

            def fake_run(cmd, env):
                seen_cmds.append(cmd)
                if len(cmd) > 3 and cmd[3] == "init":
                    dm_dir = state_dir / "runs/device-management"
                    dm_existed_at_init.append(dm_dir.exists())
                    dm_dir.mkdir(parents=True, exist_ok=True)
                    (dm_dir / "config.json").write_text("{}", encoding="utf-8")
                return "{}"

            bsa._run_subprocess = fake_run  # type: ignore[assignment]
            try:
                res = bsa.run_seed_and_verify(
                    action="all",
                    base_url="https://panel.example.com",
                    state_dir=state_dir,
                    secrets_dir=secrets_dir,
                    platform_root=bsa.resolve_platform_root(),
                    services_info={},
                    apps=["device-management"],
                    ca_file=None,
                    trust_leaf=False,
                    cycles=1,
                    anchor_utc=None,
                )
            finally:
                bsa._run_subprocess = orig_run  # type: ignore[assignment]

            self.assertEqual(dm_existed_at_init, [False])
            self.assertEqual([c[3] for c in seen_cmds], ["init", "seed", "backfill", "live-stream", "verify"])
            self.assertIn("device-management", res)

    def test_ensure_crb_operator_token_refuses_existing_account_when_password_generated(self):
        class FakeSess:
            base_url = "https://panel.example.com"
            timeout = 10

            def proxy_json(self, method, path, payload=None):
                if "/role-templates/" in path:
                    return {"values": [{"key": "store-manager", "subjectType": "account", "status": 2, "applicationAccess": [{"targetType": "application", "applicationUuid": bsa.APP_SPECS["chess-room-booking"]["uuid"], "accessLevel": "manager"}]}], "pagination": {"total": 1}}
                if "/accounts/" in path:
                    return {"values": [{"id": 99, "account": "crb-sim-operator"}], "pagination": {"total": 1}}
                raise AssertionError(f"unexpected call: {method} {path}")

        with tempfile.TemporaryDirectory(prefix="bsa-op-") as tmp:
            secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
            pw_path = secrets_dir / "crb-sim-operator.password"
            created: list[str] = []
            with self.assertRaisesRegex(bsa.SafetyRefusal, "already exists"):
                bsa.ensure_crb_operator_token(
                    FakeSess(),
                    secrets_dir,
                    namespace="panel",
                    deployment_id="dep-crb",
                    operator_account="crb-sim-operator",
                    operator_password="SimOp!generated",
                    ssl_context=ssl.create_default_context(),
                    password_source="generated",
                    on_password_created=lambda pw: created.append(pw),
                )
            self.assertEqual(created, [])
            self.assertFalse(pw_path.exists())

    def test_run_seed_and_verify_crb_reuse_existing_inspects_non_empty_without_writes(self):
        with tempfile.TemporaryDirectory(prefix="bsa-crb-") as tmp:
            state_dir = bsa.ensure_private_dir(Path(tmp) / "state")
            secrets_dir = bsa.ensure_private_dir(state_dir / "secrets")
            orig_run = bsa._run_subprocess
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, env):
                seen_cmds.append(cmd)
                if cmd[-1] == "inspect":
                    return json.dumps({"mode": "inspect", "empty": False, "totalRecords": 9, "counts": {"store": 3, "room": 6}, "readOnly": True, "liveAccepted": False})
                return "{}"

            bsa._run_subprocess = fake_run  # type: ignore[assignment]
            try:
                res = bsa.run_seed_and_verify(
                    action="all",
                    base_url="https://panel.example.com",
                    state_dir=state_dir,
                    secrets_dir=secrets_dir,
                    platform_root=bsa.resolve_platform_root(),
                    services_info={},
                    apps=["chess-room-booking"],
                    ca_file=None,
                    trust_leaf=False,
                    cycles=1,
                    anchor_utc=None,
                    reuse_existing=True,
                )
            finally:
                bsa._run_subprocess = orig_run  # type: ignore[assignment]

            self.assertEqual([c[-1] for c in seen_cmds], ["inspect"])
            crb_res = res["chess-room-booking"]
            self.assertEqual(crb_res["status"], "reused_non_empty_readonly_inspected")
            self.assertEqual(crb_res["inspect"]["totalRecords"], 9)
            self.assertFalse((state_dir / "runs/crb-plan.json").exists())

    def test_run_seed_and_verify_crb_uses_replay_mode_on_fresh_seed(self):
        with tempfile.TemporaryDirectory(prefix="bsa-crb-replay-") as tmp:
            state_dir = bsa.ensure_private_dir(Path(tmp) / "state")
            secrets_dir = bsa.ensure_private_dir(state_dir / "secrets")
            orig_run = bsa._run_subprocess
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, env):
                seen_cmds.append(cmd)
                if cmd[-1] == "plan":
                    plan_out = Path(cmd[cmd.index("--output") + 1])
                    plan_out.parent.mkdir(parents=True, exist_ok=True)
                    plan_out.write_text("{}", encoding="utf-8")
                return "{}"

            bsa._run_subprocess = fake_run  # type: ignore[assignment]
            try:
                bsa.run_seed_and_verify(
                    action="all",
                    base_url="https://panel.example.com",
                    state_dir=state_dir,
                    secrets_dir=secrets_dir,
                    platform_root=bsa.resolve_platform_root(),
                    services_info={},
                    apps=["chess-room-booking"],
                    ca_file=None,
                    trust_leaf=False,
                    cycles=1,
                    anchor_utc=None,
                    reuse_existing=False,
                )
            finally:
                bsa._run_subprocess = orig_run  # type: ignore[assignment]

            self.assertEqual([c[-1] for c in seen_cmds], ["plan", "run", "verify"])
            for cmd in seen_cmds:
                mode_idx = cmd.index("--mode")
                self.assertEqual(cmd[mode_idx + 1], "replay")

    def test_single_service_converge_includes_service_description(self):
        captured: list[dict] = []

        class _FakeSession:
            def proxy_json(self, method, path, payload=None):
                req_path = urlsplit(path).path
                if method == "GET" and req_path.endswith("/application/installations/"):
                    return {
                        "values": [
                            {
                                "id": 11,
                                "deploymentId": "dep-dm-1",
                                "applicationUuid": bsa.APP_SPECS["device-management"]["uuid"],
                                "status": "ready",
                                "receipt": {"runtimeApplicationUuid": "rt-dm-1"},
                            }
                        ]
                    }
                if method == "GET" and req_path.endswith("/hub/services/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "GET" and req_path.endswith("/hub/publications/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "GET" and req_path.endswith("/hub/capabilitys/"):
                    return {
                        "values": [
                            {
                                "id": 101,
                                "providerType": "application",
                                "providerKey": "rt-dm-1",
                                "status": 1,
                            }
                        ],
                        "pagination": {"total": 1},
                    }
                if method == "GET" and req_path == "/api/v1/web/proxy/cas/namespaces/panel/oauth/server":
                    return {"value": {"namespace": "panel", "enabled": False, "subscriptionAPIKeyEnabled": True, "version": 1}}
                if method == "GET" and req_path.endswith("/role-templates/"):
                    return {
                        "values": [
                            {
                                "key": "app-dep-dm-1-collector",
                                "subjectType": "endpoint",
                                "status": 2,
                                "roleRefs": [{"module": "/applications/dep-dm-1", "key": "application-data-write"}],
                            }
                        ],
                        "pagination": {"total": 1},
                    }
                if method == "GET" and req_path.endswith("/portal/services/"):
                    return {"values": [{"id": 201, "leaseTerm": {"status": 0}}]}
                if method == "GET" and req_path.endswith("/endpoints/301"):
                    return {"value": {"id": 301, "account": {"id": 7}}}
                if method == "GET" and req_path.endswith("/accounts/7"):
                    return {"value": {"id": 7, "effectiveRoles": [{"module": "/applications/dep-dm-1", "key": "application-data-write"}], "templateRefs": []}}
                if method == "GET" and "/subject-role-bindings/" in req_path:
                    return {"values": [], "pagination": {"total": 0}}
                if method == "POST" and req_path == "/api/v1/web/proxy/panel/hub/services/generated/converge/":
                    captured.append(payload)
                    return {"values": [{"service": {"id": 201, "key": payload["items"][0]["service"]["key"]}, "publication": {"id": 202, "service": {"id": 201}, "status": 2}}]}
                if method == "POST" and req_path == "/api/v1/web/proxy/portal/service/subscriptions/":
                    return {"value": {"phase": "complete"}}
                if method == "POST" and req_path == "/api/v1/web/proxy/portal/service/credentials/":
                    return {"value": {"endpointId": 301, "clientId": "dm-client-1", "apiKey": "dm-key-1"}}
                if method == "PUT":
                    return {"value": {}}
                raise AssertionError(f"unexpected call {method} {path}")

        with tempfile.TemporaryDirectory(prefix="bsa-dm-svc-") as tmp:
            secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
            bsa.ensure_portal_subscriptions_and_keys(
                _FakeSession(),  # type: ignore[arg-type]
                secrets_dir,
                namespace="panel",
                apps=["device-management"],
                installations={
                    "device-management": {
                        "deploymentId": "dep-dm-1",
                        "runtimeApplicationUuid": "rt-dm-1",
                    }
                },
            )
            self.assertEqual(len(captured), 1)
            svc_payload = captured[0]["items"][0]["service"]
            self.assertEqual(svc_payload["description"], bsa.APP_SPECS["device-management"]["serviceDescription"])
            self.assertTrue(bool(svc_payload["description"].strip()))

    def test_vmi_app_spec_and_reuse_existing_inspect(self):
        self.assertIn("vendor-managed-inventory", bsa.APP_SPECS)
        self.assertIn("member-loyalty", bsa.APP_SPECS)
        self.assertEqual(
            bsa.parse_apps("device-management,chess-room-booking,vendor-managed-inventory,member-loyalty"),
            ["device-management", "chess-room-booking", "vendor-managed-inventory", "member-loyalty"],
        )

        sim_tool_dir = APPLICATIONS_ROOT / "vendor-managed-inventory/tooling"
        if str(sim_tool_dir) not in sys.path:
            sys.path.insert(0, str(sim_tool_dir))
        import simulation_tool as vmi_sim

        self.assertEqual(bsa.APP_SPECS["vendor-managed-inventory"]["serviceProfiles"], vmi_sim.DOMAIN_SERVICES)

        plan = bsa.build_dry_run_plan(
            type("Args", (), {
                "command": "all",
                "base_url": "https://panel.example.com",
                "target_address": None,
                "namespace": "panel",
                "reuse_existing": True,
                "state_dir": Path("/tmp/bsa-dry-run"),
            })(),
            bsa.resolve_platform_root(),
            ["vendor-managed-inventory", "member-loyalty"],
        )
        self.assertEqual(len(plan["apps"]["vendor-managed-inventory"]["serviceProfiles"]), 4)
        self.assertEqual(plan["apps"]["member-loyalty"]["uuid"], "b411754ba4b45c26bf09d85f4351e43f")

        with tempfile.TemporaryDirectory(prefix="bsa-vmi-") as tmp:
            state_dir = bsa.ensure_private_dir(Path(tmp) / "state")
            secrets_dir = bsa.ensure_private_dir(state_dir / "secrets")
            orig_run = bsa._run_subprocess
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, env):
                seen_cmds.append(cmd)
                if cmd[-1] == "inspect":
                    return json.dumps({"empty": False, "totalRecords": 18, "counts": {"warehouse": 1}})
                return "{}"

            bsa._run_subprocess = fake_run  # type: ignore[assignment]
            try:
                res = bsa.run_seed_and_verify(
                    action="all",
                    base_url="https://panel.example.com",
                    state_dir=state_dir,
                    secrets_dir=secrets_dir,
                    platform_root=bsa.resolve_platform_root(),
                    services_info={},
                    apps=["vendor-managed-inventory"],
                    ca_file=None,
                    trust_leaf=False,
                    cycles=1,
                    anchor_utc=None,
                    reuse_existing=True,
                )
            finally:
                bsa._run_subprocess = orig_run  # type: ignore[assignment]

            self.assertEqual([c[-1] for c in seen_cmds], ["inspect"])
            self.assertIn("--service-map", seen_cmds[0])
            self.assertEqual(res["vendor-managed-inventory"]["status"], "reused_non_empty_readonly_inspected")
            self.assertEqual(res["vendor-managed-inventory"]["inspect"]["totalRecords"], 18)
            self.assertEqual(len(res["vendor-managed-inventory"]["serviceUrls"]), 4)

    def test_vmi_provisions_four_disjoint_domain_services_and_portal_subscriptions(self):
        sim_tool_dir = APPLICATIONS_ROOT / "vendor-managed-inventory/tooling"
        if str(sim_tool_dir) not in sys.path:
            sys.path.insert(0, str(sim_tool_dir))
        import simulation_tool as vmi_sim

        entities = sorted(vmi_sim.ENTITY_TO_SERVICE_KEY)
        caps = [
            {
                "id": 1000 + idx,
                "key": f"{ent}_create",
                "kind": "create",
                "providerType": "application",
                "providerKey": "rt-vmi-1",
                "status": 1,
                "options": json.dumps({"runtimeEntityName": ent}),
            }
            for idx, ent in enumerate(entities)
        ]

        mock_state: dict = {
            "converge_bodies": [],
            "published_ids": [],
            "portal_services": [],
            "subscribed_service_ids": [],
            "panel_hub_subscription_calls": 0,
            "endpoint_role_puts": [],
        }

        class _VmiPortalHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def _read_json(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            def _send(self, code, doc):
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                if path in ("/api/v1/web/proxy/panel/hub/services/", "/api/v1/web/proxy/panel/hub/publications/"):
                    self._send(200, {"values": [], "pagination": {"total": 0}})
                    return
                if path == "/api/v1/web/proxy/panel/hub/capabilitys/":
                    self._send(200, {"values": caps, "pagination": {"total": len(caps)}})
                    return
                if path == "/api/v1/web/proxy/cas/namespaces/panel/oauth/server":
                    self._send(200, {"value": {"namespace": "panel", "enabled": False, "subscriptionAPIKeyEnabled": True, "version": 1}})
                    return
                if path == "/api/v1/web/proxy/cas/namespaces/panel/role-templates/":
                    self._send(200, {
                        "values": [
                            {
                                "key": "inventory-ingestor",
                                "subjectType": "endpoint",
                                "status": 2,
                                "roleRefs": [{"module": "/applications/dep-vmi-1", "key": "application-data-write"}],
                            },
                            {
                                "key": "supply-manager",
                                "subjectType": "account",
                                "status": 2,
                                "roleRefs": [{"module": "/applications/dep-vmi-1", "key": "application-data-write"}],
                            },
                        ],
                        "pagination": {"total": 2},
                    })
                    return
                if path == "/api/v1/web/proxy/portal/services/":
                    self._send(200, {"values": mock_state["portal_services"], "pagination": {"total": len(mock_state["portal_services"])}})
                    return
                if path.startswith("/api/v1/web/proxy/cas/namespaces/panel/endpoints/"):
                    ep_id = int(path.rsplit("/", 1)[-1])
                    self._send(200, {"value": {"id": ep_id, "account": {"id": 88}}})
                    return
                if path == "/api/v1/web/proxy/cas/namespaces/panel/accounts/88":
                    self._send(200, {
                        "value": {
                            "id": 88,
                            "effectiveRoles": [{"module": "/applications/dep-vmi-1", "key": "application-data-write"}],
                            "templateRefs": [{"key": "supply-manager"}],
                        }
                    })
                    return
                self._send(404, {"error": {"message": f"unexpected GET {path}"}})

            def do_POST(self):  # noqa: N802
                path = urlsplit(self.path).path
                body = self._read_json()
                if path == "/api/v1/web/proxy/panel/hub/services/generated/converge/":
                    mock_state["converge_bodies"].append(body)
                    values = []
                    for idx, item in enumerate(body["items"], start=1):
                        svc_id = 100 + idx
                        pub_id = 200 + idx
                        svc_obj = {"id": svc_id, "key": item["service"]["key"]}
                        values.append({
                            "service": svc_obj,
                            "publication": {"id": pub_id, "service": {"id": svc_id}, "status": 1},
                        })
                    self._send(200, {"values": values})
                    return
                if path.startswith("/api/v1/web/proxy/panel/hub/subscriptions"):
                    mock_state["panel_hub_subscription_calls"] += 1
                    self._send(500, {"error": {"message": "forbidden"}})
                    return
                if path == "/api/v1/web/proxy/portal/service/subscriptions/":
                    mock_state["subscribed_service_ids"].append(int(body["service"]))
                    self._send(200, {"value": {"phase": "complete"}})
                    return
                if path == "/api/v1/web/proxy/portal/service/credentials/":
                    svc_id = int(body["service"])
                    self._send(200, {"value": {"endpointId": 300 + svc_id, "clientId": f"vmi-client-{svc_id}", "apiKey": f"vmi-secret-{svc_id}"}})
                    return
                self._send(404, {"error": {"message": f"unexpected POST {path}"}})

            def do_PUT(self):  # noqa: N802
                path = urlsplit(self.path).path
                body = self._read_json()
                if path.startswith("/api/v1/web/proxy/panel/hub/publication/publish/"):
                    pub_id = int(path.rsplit("/", 1)[-1])
                    svc_id = pub_id - 100
                    mock_state["published_ids"].append(pub_id)
                    mock_state["portal_services"].append({"id": svc_id, "leaseTerm": {"status": 0}})
                    self._send(200, {"value": {"id": pub_id, "status": 2}})
                    return
                if path.startswith("/api/v1/web/proxy/cas/namespaces/panel/endpoints/") and path.endswith("/role-templates"):
                    ep_id = int(path.split("/")[-2])
                    mock_state["endpoint_role_puts"].append((ep_id, body["roleTemplateKeys"]))
                    self._send(200, {"value": {}})
                    return
                self._send(404, {"error": {"message": f"unexpected PUT {path}"}})

        server = HTTPServer(("127.0.0.1", 0), _VmiPortalHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="bsa-vmi-6svc-") as tmp:
                secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
                sess = _PlainHttpSession(f"http://127.0.0.1:{server.server_port}")
                provisioned = bsa.ensure_portal_subscriptions_and_keys(
                    sess,
                    secrets_dir,
                    namespace="panel",
                    apps=["vendor-managed-inventory"],
                    installations={
                        "vendor-managed-inventory": {
                            "deploymentId": "dep-vmi-1",
                            "runtimeApplicationUuid": "rt-vmi-1",
                        }
                    },
                )
                self.assertEqual(mock_state["panel_hub_subscription_calls"], 0)
                self.assertEqual(len(mock_state["converge_bodies"]), 1)
                items = mock_state["converge_bodies"][0]["items"]
                self.assertEqual(len(items), 4)
                self.assertTrue(all(str(it["service"].get("description") or "").strip() for it in items))
                all_bound_cap_ids = [cid for it in items for cid in it["capabilityIDs"]]
                self.assertEqual(len(all_bound_cap_ids), len(set(all_bound_cap_ids)))
                self.assertEqual(set(all_bound_cap_ids), {c["id"] for c in caps})

                vmi_info = provisioned["vendor-managed-inventory"]
                self.assertEqual(vmi_info["mode"], "domain-services")
                self.assertEqual(len(vmi_info["services"]), 4)
                self.assertEqual(len(mock_state["subscribed_service_ids"]), 4)
                self.assertEqual(len(mock_state["published_ids"]), 4)
                self.assertEqual(len(mock_state["endpoint_role_puts"]), 4)
                for svc_key, info in vmi_info["services"].items():
                    key_path = Path(info["apiKeyFile"])
                    self.assertEqual(key_path.name, f"vendor-managed-inventory.{svc_key}.api-key")
                    self.assertTrue(key_path.is_file())
                    self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
                    self.assertEqual(info["endpointTemplateKey"], "inventory-ingestor")
        finally:
            server.shutdown()
            server.server_close()

    def test_ensure_subscription_api_key_enabled_handles_default_off_idempotent_and_reuse(self):
        class _PolicySession:
            def __init__(self, initial_enabled: bool, oauth_enabled: bool = False):
                self.policy = {
                    "namespace": "panel",
                    "enabled": oauth_enabled,
                    "subscriptionAPIKeyEnabled": initial_enabled,
                    "version": 3,
                }
                self.calls: list[tuple[str, str, dict | None]] = []

            def proxy_json(self, method: str, path: str, payload=None):
                self.calls.append((method, path, payload))
                req_path = urlsplit(path).path
                if req_path == "/api/v1/web/proxy/cas/namespaces/panel/oauth/server":
                    if method == "GET":
                        return {"value": dict(self.policy)}
                    if method == "PUT":
                        assert payload == {
                            "accessKind": "subscription-api-key",
                            "enabled": True,
                            "expectedVersion": self.policy["version"],
                        }
                        self.policy["subscriptionAPIKeyEnabled"] = True
                        self.policy["version"] += 1
                        return {"value": dict(self.policy)}
                if method == "GET" and req_path == "/api/v1/web/proxy/panel/hub/services/":
                    return {"values": [{"id": 201, "key": "dm_svc"}], "pagination": {"total": 1}}
                if method == "GET" and req_path == "/api/v1/web/proxy/panel/hub/publications/":
                    return {"values": [{"id": 202, "service": {"id": 201}, "status": 2}], "pagination": {"total": 1}}
                if method == "GET" and req_path == "/api/v1/web/proxy/portal/services/":
                    return {"values": [{"id": 201, "leaseTerm": {"status": 2}}], "pagination": {"total": 1}}
                if method == "GET" and req_path == "/api/v1/web/proxy/cas/namespaces/panel/role-templates/":
                    return {"values": [{"key": "app-dep-dm-1-collector", "subjectType": "endpoint", "status": 2, "roleRefs": [{"module": "/applications/dep-dm-1", "key": "application-data-write"}]}], "pagination": {"total": 1}}
                if method == "GET" and req_path == "/api/v1/web/proxy/portal/service/credentials/":
                    return {"values": [{"endpointId": 301, "clientId": "dm-client", "clientSecretHint": "reused", "status": 2}], "pagination": {"total": 1}}
                if method == "GET" and req_path == "/api/v1/web/proxy/cas/namespaces/panel/endpoints/301":
                    return {"value": {"id": 301, "account": {"id": 7}}}
                if method == "GET" and req_path == "/api/v1/web/proxy/cas/namespaces/panel/accounts/7":
                    return {"value": {"id": 7, "effectiveRoles": [{"module": "/applications/dep-dm-1", "key": "application-data-write"}], "templateRefs": []}}
                if method == "GET" and "/subject-role-bindings/" in req_path:
                    return {"values": [], "pagination": {"total": 0}}
                if method == "PUT":
                    return {"value": {}}
                raise AssertionError(f"unexpected {method} {path}")

        # 1. Default-off -> enables via PUT, preserves OAuth2 enabled=False, advances version.
        off_sess = _PolicySession(initial_enabled=False, oauth_enabled=False)
        res_off = bsa.ensure_subscription_api_key_enabled(off_sess, "panel")  # type: ignore[arg-type]
        self.assertTrue(res_off["changed"])
        self.assertTrue(res_off["subscriptionAPIKeyEnabled"])
        self.assertFalse(res_off["oauthEnabled"])
        self.assertEqual(res_off["version"], 4)
        self.assertEqual([m for m, _, _ in off_sess.calls], ["GET", "PUT", "GET"])

        # 2. Already-on -> idempotent, zero PUTs.
        on_sess = _PolicySession(initial_enabled=True, oauth_enabled=False)
        res_on = bsa.ensure_subscription_api_key_enabled(on_sess, "panel")  # type: ignore[arg-type]
        self.assertFalse(res_on["changed"])
        self.assertEqual([m for m, _, _ in on_sess.calls], ["GET"])

        # 3. Local .api-key reuse path STILL checks and enables switch when off.
        reuse_sess = _PolicySession(initial_enabled=False, oauth_enabled=False)
        with tempfile.TemporaryDirectory(prefix="bsa-reuse-switch-") as tmp:
            secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
            bsa.write_secret_file(secrets_dir / "device-management.api-key", "sk_existing_reused")
            bsa._provision_single_portal_service(
                reuse_sess,  # type: ignore[arg-type]
                secrets_dir,
                namespace="panel",
                deployment_id="dep-dm-1",
                role_templates=[{"key": "app-dep-dm-1-collector", "subjectType": "endpoint", "status": 2, "roleRefs": [{"module": "/applications/dep-dm-1", "key": "application-data-write"}]}],
                svc={"id": 201, "key": "dm_svc"},
                pub={"id": 202, "service": {"id": 201}, "status": 2},
                panel_pubs=[],
                key_filename="device-management.api-key",
                cred_name_prefix="device-management",
            )
        self.assertTrue(reuse_sess.policy["subscriptionAPIKeyEnabled"])
        self.assertTrue(any(m == "PUT" and urlsplit(p).path == "/api/v1/web/proxy/cas/namespaces/panel/oauth/server" for m, p, _ in reuse_sess.calls))


    def test_ensure_endpoint_role_binding_skips_disabled_account_templates(self):
        dep_id = "72e1936ee13b90f374fbfae5379656a4"
        app_module = f"/applications/{dep_id}"
        enabled_other = "app-other-enabled-operator"
        disabled_stale = "app-00c3bc804c879d1bc74601703f001cd2-warehouse-operator"
        new_acc_tpl = f"app-{dep_id}-warehouse-operator"
        new_ep_tpl = f"app-{dep_id}-inventory-ingestor"
        calls: list[tuple[str, str, dict | None]] = []

        class _FakeSession:
            def proxy_json(self, method: str, path: str, payload=None):
                calls.append((method, path, payload))
                if method == "GET" and path.endswith("/endpoints/42"):
                    return {"value": {"id": 42, "account": {"id": 7}}}
                if method == "GET" and path.endswith("/accounts/7"):
                    return {
                        "value": {
                            "id": 7,
                            "effectiveRoles": [{"module": "/applications/other", "key": "application-data-write"}],
                            "templateRefs": [
                                {"key": enabled_other},
                                {"key": disabled_stale},
                            ],
                        }
                    }
                if method == "GET" and "/subject-role-bindings/" in path:
                    return {
                        "values": [
                            {
                                "sourceType": "template",
                                "sourceKey": enabled_other,
                                "status": 2,
                                "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "manager"}],
                            }
                        ],
                        "pagination": {"total": 1},
                    }
                return {"value": {}}

        templates = [
            {
                "key": enabled_other,
                "status": 2,
                "subjectType": "account",
                "roleRefs": [{"module": "/applications/other", "key": "application-data-write"}],
            },
            {
                "key": disabled_stale,
                "status": 3,
                "subjectType": "account",
                "roleRefs": [{"module": "/applications/stale", "key": "application-data-write"}],
            },
            {
                "key": new_acc_tpl,
                "status": 2,
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_id, "accessLevel": "manager"}],
                "roleRefs": [{"module": app_module, "key": "application-data-write"}],
            },
            {
                "key": new_ep_tpl,
                "status": 2,
                "subjectType": "endpoint",
                "roleRefs": [
                    {"module": app_module, "key": "application-data-read"},
                    {"module": app_module, "key": "application-data-write"},
                ],
            },
        ]

        selected_ep_tpl = bsa._ensure_endpoint_role_binding(
            _FakeSession(),  # type: ignore[arg-type]
            namespace="ns1",
            deployment_id=dep_id,
            endpoint_id=42,
            templates=templates,
        )
        self.assertEqual(selected_ep_tpl, new_ep_tpl)
        acc_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/accounts/7/role-templates")]
        self.assertEqual(len(acc_puts), 1)
        self.assertEqual(acc_puts[0]["roleTemplateKeys"], [enabled_other, new_acc_tpl])
        self.assertNotIn(disabled_stale, acc_puts[0]["roleTemplateKeys"])
        ep_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/endpoints/42/role-templates")]
        self.assertEqual(ep_puts, [{"roleTemplateKeys": [new_ep_tpl]}])

    def test_ensure_endpoint_role_binding_attaches_observation_ops_without_app_scope(self):
        dep_id = "72e1936ee13b90f374fbfae5379656a4"
        app_module = f"/applications/{dep_id}"
        new_acc_tpl = f"app-{dep_id}-operator"
        new_obs_tpl = f"app-{dep_id}-observation-ops"
        new_ep_tpl = f"app-{dep_id}-collector"
        calls: list[tuple[str, str, dict | None]] = []

        class _FakeSession:
            def proxy_json(self, method: str, path: str, payload=None):
                calls.append((method, path, payload))
                if method == "GET" and path.endswith("/endpoints/42"):
                    return {"value": {"id": 42, "account": {"id": 7}}}
                if method == "GET" and path.endswith("/accounts/7"):
                    return {
                        "value": {
                            "id": 7,
                            "effectiveRoles": [],
                            "templateRefs": [],
                        }
                    }
                if method == "GET" and "/subject-role-bindings/" in path:
                    return {"values": [], "pagination": {"total": 0}}
                return {"value": {}}

        templates = [
            {
                "key": new_acc_tpl,
                "status": 2,
                "scene": "usage",
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_id, "accessLevel": "manager"}],
                "roleRefs": [{"module": app_module, "key": "application-data-write"}],
            },
            {
                "key": new_obs_tpl,
                "status": 2,
                "scene": "usage",
                "subjectType": "account",
                "roleRefs": [
                    {"module": app_module, "key": "application-operation-logs-reader"},
                    {"module": app_module, "key": "application-counters-reader"},
                    {"module": app_module, "key": "application-todos-reader"},
                ],
            },
            {
                "key": new_ep_tpl,
                "status": 2,
                "subjectType": "endpoint",
                "roleRefs": [
                    {"module": app_module, "key": "application-data-read"},
                    {"module": app_module, "key": "application-data-write"},
                ],
            },
        ]

        selected_ep_tpl = bsa._ensure_endpoint_role_binding(
            _FakeSession(),  # type: ignore[arg-type]
            namespace="ns1",
            deployment_id=dep_id,
            endpoint_id=42,
            templates=templates,
        )
        self.assertEqual(selected_ep_tpl, new_ep_tpl)
        acc_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/accounts/7/role-templates")]
        self.assertEqual(len(acc_puts), 1)
        self.assertEqual(acc_puts[0]["roleTemplateKeys"], [new_acc_tpl, new_obs_tpl])
        self.assertEqual(
            acc_puts[0]["applicationScopes"],
            [{"templateKey": new_acc_tpl, "mode": "inherit", "applicationAccess": []}],
        )

    def test_ensure_endpoint_role_binding_preserves_system_profile_and_inherit_without_override(self):
        dep_id = "72e1936ee13b90f374fbfae5379656a4"
        app_module = f"/applications/{dep_id}"
        sys_profile = "builtin-portal-base"
        custom_inherit = "team-inherit-usage"
        custom_override = "team-override-usage"
        custom_empty_override = "team-empty-override"
        new_usage = f"app-{dep_id}-operator"
        calls: list[tuple[str, str, dict | None]] = []

        class _FakeSession:
            def proxy_json(self, method: str, path: str, payload=None):
                calls.append((method, path, payload))
                if method == "GET" and path.endswith("/endpoints/42"):
                    return {"value": {"id": 42, "account": {"id": 7}}}
                if method == "GET" and path.endswith("/accounts/7"):
                    return {
                        "value": {
                            "id": 7,
                            "effectiveRoles": [],
                            "templateRefs": [
                                {"key": sys_profile},
                                {"key": custom_inherit},
                                {"key": custom_override},
                                {"key": custom_empty_override},
                            ],
                        }
                    }
                if method == "GET" and "/subject-role-bindings/" in path:
                    return {
                        "values": [
                            {
                                "sourceType": "template",
                                "sourceKey": sys_profile,
                                "status": 2,
                                "applicationAccessMode": "inherit",
                                "applicationAccess": [],
                            },
                            {
                                "sourceType": "template",
                                "sourceKey": custom_inherit,
                                "status": 2,
                                "applicationAccessMode": "inherit",
                                "applicationAccess": [],
                            },
                            {
                                "sourceType": "template",
                                "sourceKey": custom_override,
                                "status": 2,
                                "applicationAccessMode": "override",
                                "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "viewer"}],
                            },
                            {
                                "sourceType": "template",
                                "sourceKey": custom_empty_override,
                                "status": 2,
                                "applicationAccessMode": "override",
                                "applicationAccess": [],
                            },
                        ],
                        "pagination": {"total": 4},
                    }
                return {"value": {}}

        templates = [
            {
                "key": sys_profile,
                "status": 2,
                "subjectType": "account",
                "kind": "system-profile",
                "systemManaged": True,
                "applicationAccess": [{"targetType": "all", "accessLevel": "manager"}],
                "roleRefs": [{"module": "panel", "key": "admin"}],
            },
            {
                "key": custom_inherit,
                "status": 2,
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "editor"}],
                "roleRefs": [{"module": "panel", "key": "portal-user"}],
            },
            {
                "key": custom_override,
                "status": 2,
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "editor"}],
                "roleRefs": [{"module": "panel", "key": "portal-user"}],
            },
            {
                "key": custom_empty_override,
                "status": 2,
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "viewer"}],
                "roleRefs": [{"module": "panel", "key": "portal-user"}],
            },
            {
                "key": new_usage,
                "status": 2,
                "subjectType": "account",
                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_id, "accessLevel": "manager"}],
                "roleRefs": [{"module": app_module, "key": "application-data-write"}],
            },
            {
                "key": f"app-{dep_id}-collector",
                "status": 2,
                "subjectType": "endpoint",
                "roleRefs": [{"module": app_module, "key": "application-data-write"}],
            },
        ]

        bsa._ensure_endpoint_role_binding(
            _FakeSession(),  # type: ignore[arg-type]
            namespace="ns1",
            deployment_id=dep_id,
            endpoint_id=42,
            templates=templates,
        )
        acc_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/accounts/7/role-templates")]
        self.assertEqual(len(acc_puts), 1)
        self.assertEqual(
            acc_puts[0]["applicationScopes"],
            [
                {"templateKey": custom_inherit, "mode": "inherit", "applicationAccess": []},
                {
                    "templateKey": custom_override,
                    "mode": "override",
                    "applicationAccess": [{"targetType": "application", "applicationUuid": "other", "accessLevel": "viewer"}],
                },
                {"templateKey": custom_empty_override, "mode": "override", "applicationAccess": []},
                {"templateKey": new_usage, "mode": "inherit", "applicationAccess": []},
            ],
        )

    def test_ensure_definitions_imports_validates_preview_and_enforces_reuse_guard(self):
        self.state["definitions"] = []
        sess = _PlainHttpSession(self.http_url)
        platform_root = bsa.resolve_platform_root()

        imported = bsa.ensure_definitions(
            sess,
            platform_root,
            apps=["device-management"],
            reuse_existing=False,
        )
        self.assertEqual(imported["device-management"]["action"], "imported")
        self.assertEqual(imported["device-management"]["definitionId"], 91)
        self.assertEqual(imported["device-management"]["entityCount"], 6)
        self.assertEqual(imported["device-management"]["previewDigest"], "sha256:defprev1")
        self.assertEqual(self.state["definition_preview_payload"]["expectedDefinitionVersion"], 1700000001000)

        post_paths = [path for method, path, _ in self.state["requests"] if method == "POST"]
        self.assertEqual(
            post_paths,
            [
                "/api/v1/web/proxy/files/self/files/upload-references/",
                "/api/v1/web/proxy/panel/application/definitions/imports/",
                "/api/v1/web/proxy/panel/application/definitions/91/revisions/preview",
            ],
        )

        with self.assertRaises(bsa.SafetyRefusal):
            bsa.ensure_definitions(
                sess,
                platform_root,
                apps=["device-management"],
                reuse_existing=False,
            )

        reused = bsa.ensure_definitions(
            sess,
            platform_root,
            apps=["device-management"],
            reuse_existing=True,
        )
        self.assertEqual(reused["device-management"]["action"], "reused")
        self.assertEqual(reused["device-management"]["definitionId"], 91)

    def test_ensure_definitions_rejects_name_uuid_conflict_and_incompatible_preview(self):
        sess = _PlainHttpSession(self.http_url)
        platform_root = bsa.resolve_platform_root()

        self.state["definitions"] = [
            {"id": 50, "uuid": "different-uuid", "name": "device-management"}
        ]
        with self.assertRaisesRegex(bsa.BootstrapError, "conflicting application definition"):
            bsa.ensure_definitions(
                sess,
                platform_root,
                apps=["device-management"],
                reuse_existing=True,
            )

        self.state["definitions"] = []
        self.state["definition_preview"] = {
            "compatible": False,
            "entityCount": 6,
            "validationMessages": ["entity schema invalid"],
        }
        with self.assertRaisesRegex(bsa.BootstrapError, "failed revision preview"):
            bsa.ensure_definitions(
                sess,
                platform_root,
                apps=["device-management"],
                reuse_existing=False,
            )

    def test_dry_run_defaults_to_all_three_apps_and_marks_definition_import(self):
        import io
        from contextlib import redirect_stdout

        for cmd, expect_defs in (("all", True), ("import-definitions", True), ("import-install", True), ("verify", False)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bsa.main([cmd, "--base-url", "https://panel.example.com", "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(
                list(plan["apps"].keys()),
                ["device-management", "chess-room-booking", "vendor-managed-inventory", "member-loyalty"],
            )
            self.assertEqual(plan["importsOriginalDefinitions"], expect_defs)

    def test_merge_bootstrap_summary_preserves_matching_sections_and_resets_on_target_change(self):
        with tempfile.TemporaryDirectory(prefix="bsa-summary-") as tmp:
            summary_path = Path(tmp) / "bootstrap-summary.json"
            existing = {
                "command": "all",
                "baseUrl": "https://panel.local.vpc",
                "namespace": "panel",
                "installations": {"device-management": {"id": 1}},
                "portal": {"device-management": {"serviceId": 2}},
                "crbOperator": {"account": "crb-sim-operator"},
                "simulation": {"device-management": {"confirmed": 260}},
            }
            summary_path.write_text(json.dumps(existing), encoding="utf-8")

            partial = {
                "command": "import-definitions",
                "baseUrl": "https://panel.local.vpc",
                "namespace": "panel",
                "apps": ["vendor-managed-inventory"],
                "definitions": {"vendor-managed-inventory": {"definitionId": 99}},
            }
            merged = bsa.merge_bootstrap_summary(summary_path, partial)
            self.assertEqual(merged["command"], "import-definitions")
            self.assertEqual(merged["definitions"], {"vendor-managed-inventory": {"definitionId": 99}})
            self.assertEqual(merged["portal"], {"device-management": {"serviceId": 2}})
            self.assertEqual(merged["crbOperator"], {"account": "crb-sim-operator"})
            self.assertEqual(merged["simulation"], {"device-management": {"confirmed": 260}})

            different_target = {
                "command": "import-definitions",
                "baseUrl": "https://other.example.com",
                "namespace": "panel",
                "apps": ["device-management"],
                "definitions": {"device-management": {"definitionId": 10}},
            }
            replaced = bsa.merge_bootstrap_summary(summary_path, different_target)
            self.assertNotIn("portal", replaced)
            self.assertNotIn("simulation", replaced)
            self.assertEqual(replaced["definitions"], {"device-management": {"definitionId": 10}})

    def test_select_portal_credential_matches_status_and_secret_hint(self):
        rows = [
            {"endpointId": 10, "clientId": "client-disabled", "status": 4, "clientSecretHint": "AAAA"},
            {"endpointId": 11, "clientId": "client-other", "status": 2, "clientSecretHint": "BBBB"},
            {"endpointId": 12, "clientId": "client-match", "status": 2, "clientSecretHint": "AAAA"},
        ]
        selected = bsa._select_portal_credential(rows, "sk_secret_value_AAAA")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["clientId"], "client-match")

        fallback_enabled = bsa._select_portal_credential(rows, "sk_unmatched_key")
        self.assertIsNotNone(fallback_enabled)
        self.assertEqual(fallback_enabled["clientId"], "client-other")

        only_disabled = [{"endpointId": 15, "clientId": "client-dis-only", "status": 4, "clientSecretHint": "ZZZZ"}]
        fallback_any = bsa._select_portal_credential(only_disabled, "")
        self.assertIsNotNone(fallback_any)
        self.assertEqual(fallback_any["clientId"], "client-dis-only")

    def test_ensure_app_operator_token_binds_all_required_templates(self):
        dep_dm = "dep-dm-1"
        calls: list[tuple[str, str, dict | None]] = []

        class FakeSess:
            base_url = "https://panel.example.com"
            timeout = 10

            def proxy_json(self, method, path, payload=None):
                calls.append((method, path, payload))
                if method == "GET" and "/role-templates/" in path:
                    return {
                        "values": [
                            {
                                "key": "app-dm-operator",
                                "subjectType": "account",
                                "status": 2,
                                "roleRefs": [{"module": f"/applications/{dep_dm}", "key": "device.activate"}],
                                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_dm, "accessLevel": "read"}],
                            },
                            {
                                "key": "app-dm-master-data",
                                "subjectType": "account",
                                "status": 2,
                                "roleRefs": [{"module": f"/applications/{dep_dm}", "key": "device.retire"}],
                                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_dm, "accessLevel": "manager"}],
                            },
                        ],
                        "pagination": {"total": 2},
                    }
                if method == "GET" and path.endswith("/accounts/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "POST" and path.endswith("/accounts/"):
                    return {"value": {"id": 321, "account": "dm-sim-operator"}}
                if method == "GET" and path.endswith("/oauth/clients/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "POST" and path.endswith("/oauth/clients/"):
                    return {"value": {"clientId": "pkce-dm-1"}}
                return {"value": {}}

        with tempfile.TemporaryDirectory(prefix="bsa-dm-op-") as tmp:
            secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
            orig_acquire = bsa.acquire_pkce_access_token
            bsa.acquire_pkce_access_token = lambda *args, **kwargs: "tok-dm-1"  # type: ignore[assignment]
            try:
                res = bsa.ensure_app_operator_token(
                    FakeSess(),  # type: ignore[arg-type]
                    secrets_dir,
                    app_key="device-management",
                    namespace="panel",
                    deployment_id=dep_dm,
                    operator_account="dm-sim-operator",
                    operator_password="SimOp!password",
                    ssl_context=ssl.create_default_context(),
                    preferred_template_keys=("operator",),
                    required_template_keys=("operator", "master-data"),
                    pkce_client_name="dm-sim-pkce-client",
                    token_filename="dm-operator.token",
                )
            finally:
                bsa.acquire_pkce_access_token = orig_acquire  # type: ignore[assignment]

            self.assertEqual(res["templateKey"], "app-dm-operator")
            self.assertEqual(res["templateKeys"], ["app-dm-operator", "app-dm-master-data"])
            acc_posts = [p for m, path, p in calls if m == "POST" and path.endswith("/accounts/")]
            self.assertEqual(len(acc_posts), 1)
            self.assertEqual(acc_posts[0]["roleTemplateKeys"], ["app-dm-operator", "app-dm-master-data"])
            acc_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/accounts/321/role-templates")]
            self.assertEqual(len(acc_puts), 1)
            self.assertEqual(acc_puts[0]["roleTemplateKeys"], ["app-dm-operator", "app-dm-master-data"])
            self.assertEqual(
                acc_puts[0]["applicationScopes"],
                [
                    {
                        "templateKey": "app-dm-operator",
                        "mode": "inherit",
                        "applicationAccess": [],
                    },
                    {
                        "templateKey": "app-dm-master-data",
                        "mode": "inherit",
                        "applicationAccess": [],
                    },
                ],
            )

    def test_ensure_app_operator_token_skips_system_profile_and_uses_inherit(self):
        dep_dm = "dep-dm-2"
        calls: list[tuple[str, str, dict | None]] = []

        class FakeSess:
            base_url = "https://panel.example.com"
            timeout = 10

            def proxy_json(self, method, path, payload=None):
                calls.append((method, path, payload))
                if method == "GET" and "/role-templates/" in path:
                    return {
                        "values": [
                            {
                                "key": f"sys-usage-{dep_dm}",
                                "subjectType": "account",
                                "kind": "system-profile",
                                "systemManaged": True,
                                "status": 2,
                                "roleRefs": [{"module": f"/applications/{dep_dm}", "key": "device.read"}],
                                "applicationAccess": [{"targetType": "all", "accessLevel": "editor"}],
                            },
                            {
                                "key": "app-dm-operator",
                                "subjectType": "account",
                                "status": 2,
                                "roleRefs": [{"module": f"/applications/{dep_dm}", "key": "device.activate"}],
                                "applicationAccess": [{"targetType": "application", "applicationUuid": dep_dm, "accessLevel": "manager"}],
                            },
                        ],
                        "pagination": {"total": 2},
                    }
                if method == "GET" and path.endswith("/accounts/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "POST" and path.endswith("/accounts/"):
                    return {"value": {"id": 322, "account": "dm-sim-operator"}}
                if method == "GET" and path.endswith("/oauth/clients/"):
                    return {"values": [], "pagination": {"total": 0}}
                if method == "POST" and path.endswith("/oauth/clients/"):
                    return {"value": {"clientId": "pkce-dm-2"}}
                return {"value": {}}

        with tempfile.TemporaryDirectory(prefix="bsa-dm-sys-") as tmp:
            secrets_dir = bsa.ensure_private_dir(Path(tmp) / "secrets")
            orig_acquire = bsa.acquire_pkce_access_token
            bsa.acquire_pkce_access_token = lambda *args, **kwargs: "tok-dm-2"  # type: ignore[assignment]
            try:
                bsa.ensure_app_operator_token(
                    FakeSess(),  # type: ignore[arg-type]
                    secrets_dir,
                    app_key="device-management",
                    namespace="panel",
                    deployment_id=dep_dm,
                    operator_account="dm-sim-operator",
                    operator_password="SimOp!password",
                    ssl_context=ssl.create_default_context(),
                    preferred_template_keys=("operator",),
                    required_template_keys=(f"sys-usage-{dep_dm}", "app-dm-operator"),
                    pkce_client_name="dm-sim-pkce-client",
                    token_filename="dm-operator.token",
                )
            finally:
                bsa.acquire_pkce_access_token = orig_acquire  # type: ignore[assignment]

            acc_puts = [p for m, path, p in calls if m == "PUT" and path.endswith("/accounts/322/role-templates")]
            self.assertEqual(len(acc_puts), 1)
            self.assertEqual(
                acc_puts[0]["applicationScopes"],
                [
                    {
                        "templateKey": "app-dm-operator",
                        "mode": "inherit",
                        "applicationAccess": [],
                    }
                ],
            )

    def test_ensure_installations_picks_unused_instance_key_after_uninstall(self):
        dm_uuid = bsa.APP_SPECS["device-management"]["uuid"]
        self.state["installations"] = [
            {
                "id": 1001,
                "applicationUuid": dm_uuid,
                "instanceKey": "device-management",
                "status": "uninstalled",
                "deploymentId": "old-dep",
            }
        ]
        sess = _PlainHttpSession(self.http_url)
        platform_root = bsa.resolve_platform_root()
        res = bsa.ensure_installations(
            sess,
            platform_root,
            namespace="panel",
            apps=["device-management"],
            reuse_existing=True,
            wait_seconds=10,
        )
        self.assertEqual(res["device-management"]["action"], "installed")
        self.assertEqual(self.state["deployment_req_body"]["instanceKey"], "device-management-2")

    def test_run_seed_and_verify_invokes_per_app_before_and_after_callbacks_in_order(self):
        events: list[str] = []

        class FakeMod:
            def __init__(self, app_key: str):
                self.app_key = app_key

            def deploy_seed_and_verify(self, **kwargs):  # noqa: ANN003
                events.append(f"seed:{self.app_key}:{kwargs['action']}")
                return {"stateDir": f"/tmp/{self.app_key}"}

        orig_loader = bsa.load_app_spec_module
        bsa.load_app_spec_module = lambda app_key: FakeMod(app_key)  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory(prefix="bsa-callbacks-") as tmp:
                base = Path(tmp)
                res = bsa.run_seed_and_verify(
                    action="all",
                    base_url="https://panel.example.com",
                    state_dir=base,
                    secrets_dir=base / "secrets",
                    platform_root=bsa.resolve_platform_root(),
                    services_info={},
                    apps=["device-management", "chess-room-booking"],
                    ca_file=None,
                    trust_leaf=False,
                    cycles=1,
                    anchor_utc=None,
                    before_app=lambda app: events.append(f"before:{app}"),
                    after_app=lambda app: events.append(f"after:{app}") or {"checked": app},
                )
        finally:
            bsa.load_app_spec_module = orig_loader  # type: ignore[assignment]

        self.assertEqual(
            events,
            [
                "before:device-management",
                "seed:device-management:all",
                "after:device-management",
                "before:chess-room-booking",
                "seed:chess-room-booking:all",
                "after:chess-room-booking",
            ],
        )
        self.assertEqual(res["device-management"]["extendedActions"], {"checked": "device-management"})
        self.assertEqual(res["chess-room-booking"]["extendedActions"], {"checked": "chess-room-booking"})

    def test_verify_app_extended_actions_checks_panel_direct_script_and_app_action(self):
        self.state["read_identity"] = {
            "namespace": "panel",
            "deploymentId": "d1",
            "installationId": "11",
            "runtimeApplicationUuid": "rt-dm-1",
            "generation": 1,
            "executionEpoch": 1,
            "artifactDigest": "sha256:abc",
        }
        sess = _PlainHttpSession(self.http_url, use_cookies=True)
        sess.cookie_jar.set_cookie(  # type: ignore[union-attr]
            __import__("http.cookiejar").cookiejar.Cookie(
                version=0, name="bff_sid", value="admin-cookie", port=None, port_specified=False,
                domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
                path="/", path_specified=True, secure=False, expires=None, discard=True,
                comment=None, comment_url=None, rest={},
            )
        )

        orig_http_cls = bsa.HttpSession
        use_cookie_flags: list[bool] = []

        def fake_http_session(base_url: str, ssl_ctx: ssl.SSLContext, *, use_cookies: bool = True, timeout: int = 30, target_address: str | None = None):
            del ssl_ctx, timeout, target_address
            use_cookie_flags.append(use_cookies)
            return _PlainHttpSession(base_url, use_cookies=use_cookies)

        bsa.HttpSession = fake_http_session  # type: ignore[assignment,misc]
        try:
            with tempfile.TemporaryDirectory(prefix="bsa-ext-act-") as tmp:
                tok_path = Path(tmp) / "dm.token"
                tok_path.write_text("bearer-tok-xyz\n", encoding="utf-8")
                res = bsa.verify_app_extended_actions(
                    sess,
                    app_key="device-management",
                    deployment_id="d1",
                    token_file=tok_path,
                    ssl_context=ssl.create_default_context(),
                    action_spec=bsa.APP_SPECS["device-management"]["actionVerifySpec"],
                    definition_id=91,
                )
                self.assertEqual(use_cookie_flags, [False, False])
                self.assertEqual(res["panelActions"], ["sweep-open-alarms"])
                self.assertEqual(res["directScript"]["rowId"], "501")
                self.assertEqual(res["applicationAction"]["action"], "sweep-open-alarms")

                # Validate exact headers & payloads sent on Bearer endpoints.
                hdrs_ev = {k.lower(): v for k, v in self.state["entity_values_hdrs"].items()}
                self.assertIn("x-magic-expected-installation", hdrs_ev)

                calls = self.state["action_calls"]
                self.assertEqual(len(calls), 2)
                for call in calls:
                    ch = {k.lower(): v for k, v in call["headers"].items()}
                    self.assertEqual(ch.get("authorization"), "Bearer bearer-tok-xyz")
                    self.assertNotIn("cookie", ch)
                self.assertEqual(calls[0]["body"]["apiVersion"], "magic.entity-action/v1")
                self.assertTrue(calls[0]["body"]["directScript"])
                self.assertEqual(calls[0]["body"]["expectedVersion"], "2")
                self.assertEqual(calls[1]["body"]["apiVersion"], "magic.application-action/v1")

                # Fail closed when action output is missing.
                self.state["action_override"] = {
                    "/api/v1/apps/application/action/execute/": {"error": None, "value": {"output": {}}},
                }
                with self.assertRaises(bsa.BootstrapError):
                    bsa.verify_app_extended_actions(
                        sess,
                        app_key="device-management",
                        deployment_id="d1",
                        token_file=tok_path,
                        ssl_context=ssl.create_default_context(),
                        action_spec=bsa.APP_SPECS["device-management"]["actionVerifySpec"],
                        definition_id=91,
                    )
        finally:
            bsa.HttpSession = orig_http_cls  # type: ignore[assignment,misc]

    def test_http_session_bypasses_proxy_when_target_address_set(self):
        from urllib.request import ProxyHandler

        ssl_ctx = ssl.create_default_context()
        prev_target = os.environ.pop("MAGICTEST_TARGET_ADDRESS", None)
        prev_https_proxy = os.environ.get("https_proxy")
        try:
            os.environ["https_proxy"] = "http://127.0.0.1:1"
            sess_default = bsa.HttpSession("https://panel.example.test", ssl_ctx)
            default_proxies = [h.proxies for h in sess_default.opener.handlers if isinstance(h, ProxyHandler)]
            self.assertTrue(any(p.get("https") == "http://127.0.0.1:1" for p in default_proxies))

            sess_explicit = bsa.HttpSession("https://panel.example.test", ssl_ctx, target_address="10.0.0.10")
            explicit_proxies = [h.proxies for h in sess_explicit.opener.handlers if isinstance(h, ProxyHandler)]
            self.assertEqual(explicit_proxies, [])

            os.environ["MAGICTEST_TARGET_ADDRESS"] = "10.0.0.10"
            sess_env = bsa.HttpSession("https://panel.example.test", ssl_ctx)
            env_proxies = [h.proxies for h in sess_env.opener.handlers if isinstance(h, ProxyHandler)]
            self.assertEqual(env_proxies, [])
        finally:
            if prev_target is None:
                os.environ.pop("MAGICTEST_TARGET_ADDRESS", None)
            else:
                os.environ["MAGICTEST_TARGET_ADDRESS"] = prev_target
            if prev_https_proxy is None:
                os.environ.pop("https_proxy", None)
            else:
                os.environ["https_proxy"] = prev_https_proxy


if __name__ == "__main__":
    unittest.main()
