#!/usr/bin/env python3
"""Provision read-only CRB operator + DM Gateway API key and run smoke checks for perf_suite."""
from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from applications.common.deploy_runtime import (  # noqa: E402
    HttpSession,
    _list_all_pages,
    _resolve_ready_installations,
    acquire_pkce_access_token,
    authenticate_bff_session,
    ensure_app_operator_token,
    ensure_portal_subscriptions_and_keys,
    make_ssl_context,
    read_secret_file,
    write_secret_file,
)
from load.apm_client import _SniHTTPSConnection, build_ssl_context  # noqa: E402

DEFAULT_SCOPES = (
    "openid profile magicrunner.usage.apps.runtime.read magicrunner.usage.apps.data.read"
)


def _http_get(base_url: str, target_address: str, ctx, path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(base_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = _SniHTTPSConnection(
            target_address, parsed.hostname or target_address, port, context=ctx, timeout=20.0
        )
    else:
        conn = http.client.HTTPConnection(target_address, port=port, timeout=20.0)
    try:
        conn.request("GET", path, headers={"Host": parsed.netloc, **headers})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def _resolve_ca(state_dir: Path, ca_file: str | None, trust_leaf: bool) -> tuple[Path, bool]:
    if ca_file:
        return Path(ca_file).expanduser().resolve(), trust_leaf
    secrets_dir = state_dir / "secrets"
    if (secrets_dir / "ca.crt").is_file():
        return secrets_dir / "ca.crt", False
    return secrets_dir / "tls.crt", True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="https://panel.local.vpc")
    parser.add_argument("--apm-url", default="https://apm.local.vpc")
    parser.add_argument("--target-address", required=True)
    parser.add_argument("--namespace", default="panel")
    parser.add_argument("--admin-account", default="platform-admin")
    parser.add_argument("--operator-account", default="crb-perf-reader")
    parser.add_argument("--client-name", default="crb-perf-read-client")
    parser.add_argument("--scopes", default=DEFAULT_SCOPES)
    parser.add_argument("--apps-db", default=None)
    parser.add_argument("--ca-file", default=None)
    parser.add_argument("--trust-leaf", action="store_true")
    parser.add_argument("--skip-smoke", action="store_true")
    args = parser.parse_args(argv)

    os.environ["MAGICTEST_TARGET_ADDRESS"] = args.target_address
    state_dir = args.state_dir.expanduser().resolve()
    secrets_dir = state_dir / "secrets"
    runs_dir = state_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    base_url = args.base_url.rstrip("/")
    ca_path, trust_leaf = _resolve_ca(state_dir, args.ca_file, args.trust_leaf)

    ctx = make_ssl_context(ca_path, trust_leaf=trust_leaf)
    sess = HttpSession(base_url, ctx, use_cookies=True, timeout=25, target_address=args.target_address)
    authenticate_bff_session(
        sess,
        namespace=args.namespace,
        account=args.admin_account,
        password=read_secret_file(secrets_dir / "admin-password"),
    )

    insts = _resolve_ready_installations(sess, ["device-management", "chess-room-booking"], None)
    dm_dep = insts["device-management"]["deploymentId"]
    crb_dep = insts["chess-room-booking"]["deploymentId"]

    portal_res = ensure_portal_subscriptions_and_keys(
        sess, secrets_dir, namespace=args.namespace, apps=["device-management"], installations=insts
    )
    print("PORTAL_DM:", json.dumps(portal_res, ensure_ascii=False))

    pubs_list = _list_all_pages(sess, "/api/v1/web/proxy/panel/hub/publications/")
    pubs: dict[str, dict] = {}
    for p in pubs_list:
        svc = p.get("service") or {}
        key = svc.get("key")
        if key in ("device_management_service", "chess_room_booking_simulation"):
            pubs[key] = {
                "pubId": p["id"],
                "serviceId": svc.get("id"),
                "maxQPS": p.get("maxQPS"),
                "dailyQuota": p.get("dailyQuota"),
                "version": p.get("version"),
                "status": p.get("status"),
            }

    crb_tpl = f"app-{crb_dep}-platform-ops"
    pw_file = secrets_dir / f"{args.operator_account}.password"
    if pw_file.exists():
        pw = read_secret_file(pw_file)
    else:
        pw = secrets.token_urlsafe(18) + "!A9"
        write_secret_file(pw_file, pw)

    ensure_app_operator_token(
        sess,
        secrets_dir,
        app_key="chess-room-booking",
        namespace=args.namespace,
        deployment_id=crb_dep,
        operator_account=args.operator_account,
        operator_password=pw,
        ssl_context=ctx,
        preferred_template_keys=(crb_tpl,),
        required_template_keys=(crb_tpl,),
        pkce_client_name=args.client_name,
        token_filename="crb-perf-read.token",
    )

    clients = _list_all_pages(sess, f"/api/v1/web/proxy/cas/namespaces/{args.namespace}/oauth/clients/")
    cl = next(c for c in clients if c.get("name") == args.client_name and c.get("clientType") == "public")
    cl_id = cl["clientId"]
    if cl.get("allowedScopes") != args.scopes:
        sess.proxy_json(
            "PUT",
            f"/api/v1/web/proxy/cas/namespaces/{args.namespace}/oauth/clients/{cl_id}",
            payload={
                "expectedVersion": int(cl.get("version") or 1),
                "name": cl["name"],
                "developerName": cl.get("developerName") or "magicTest",
                "authenticationNamespaces": cl.get("authenticationNamespaces") or [args.namespace],
                "redirectUris": cl.get("redirectUris") or [f"{base_url}/oauth/callback"],
                "grantTypes": cl.get("grantTypes") or ["authorization_code"],
                "allowedScopes": args.scopes,
                "scopeDescription": "Read scopes for CRB perf testing",
                "audience": "api://magicrunner",
                "requirePKCE": True,
                "status": int(cl.get("status") or 2),
                "description": cl.get("description") or "CRB perf read client",
                "endpointId": int(cl.get("endpointId") or 0),
            },
        )

    tok = acquire_pkce_access_token(
        base_url,
        ctx,
        namespace=args.namespace,
        account=args.operator_account,
        password=pw,
        client_id=cl_id,
        redirect_uri=f"{base_url}/oauth/callback",
        scope=args.scopes,
    )
    write_secret_file(secrets_dir / "crb-perf-read.token", tok)

    meta = {
        "baseUrl": base_url,
        "apmUrl": args.apm_url.rstrip("/"),
        "targetAddress": args.target_address,
        "caFile": str(ca_path),
        "trustLeaf": trust_leaf,
        "namespace": args.namespace,
        "crbDeploymentId": crb_dep,
        "dmDeploymentId": dm_dep,
        "crbClientId": cl_id,
        "operatorAccount": args.operator_account,
        "publications": pubs,
        "crbScopes": args.scopes,
        "appsDb": args.apps_db,
    }
    meta_path = runs_dir / "meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    meta_path.chmod(0o600)
    print("META_SAVED:", str(meta_path))

    if args.skip_smoke:
        return 0

    dm_key = read_secret_file(secrets_dir / "device-management.api-key")
    sctx = build_ssl_context(ca_file=str(ca_path), trust_leaf=trust_leaf)
    for label, path, headers in (
        ("portal", "/portal/", {}),
        ("branding", "/api/v1/web/branding/", {"Accept": "application/json"}),
        (
            "runtime_plain",
            f"/api/v1/apps/application/runtimes/chess-room-booking?deploymentId={crb_dep}",
            {"Accept": "application/json", "Authorization": f"Bearer {tok}"},
        ),
        (
            "runtime_gzip",
            f"/api/v1/apps/application/runtimes/chess-room-booking?deploymentId={crb_dep}",
            {"Accept": "application/json", "Accept-Encoding": "gzip", "Authorization": f"Bearer {tok}"},
        ),
        (
            "entity_room",
            f"/api/v1/apps/entity/values/?application=chess-room-booking&deploymentId={crb_dep}&entity=room&_pageNum=1&_pageSize=20",
            {"Accept": "application/json", "Authorization": f"Bearer {tok}"},
        ),
        (
            "gateway_device",
            "/api/v1/gateway/services/device_management_service/device_query?_pageNum=1&_pageSize=20",
            {"Accept": "application/json", "Authorization": f"ApiKey {dm_key}"},
        ),
    ):
        st, hdr, raw = _http_get(base_url, args.target_address, sctx, path, headers)
        ce = hdr.get("Content-Encoding") or hdr.get("content-encoding")
        if label == "portal":
            print(f"SMOKE {label}: status={st} bytes={len(raw)}")
            if st != 200:
                raise RuntimeError(f"Smoke {label} failed: HTTP {st}")
        else:
            dec = gzip.decompress(raw) if ce == "gzip" else raw
            doc = json.loads(dec)
            print(f"SMOKE {label}: status={st} wireBytes={len(raw)} ce={ce} error={doc.get('error')}")
            if st != 200 or doc.get("error") is not None:
                raise RuntimeError(f"Smoke {label} failed: status={st} err={doc.get('error')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
