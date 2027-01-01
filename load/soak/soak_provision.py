#!/usr/bin/env python3
"""Provision and atomically refresh least-privilege soak operator tokens & dedicated Portal subscriber Gateway keys."""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
MAGICTEST_APPS_ROOT = MAGICTEST_DIR / "applications"
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))
if str(MAGICTEST_APPS_ROOT) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_APPS_ROOT))

from load.soak import soak_common as sc  # noqa: E402

SOAK_OPERATORS: dict[str, dict[str, str]] = {
    "device-management": {
        "account": "soak-dm-operator",
        "pkceClient": "soak-dm-pkce-client",
        "passwordFile": "soak-dm-operator.password",
        "tokenFile": "soak-dm-operator.token",
    },
    "chess-room-booking": {
        "account": "soak-crb-operator",
        "pkceClient": "soak-crb-pkce-client",
        "passwordFile": "soak-crb-operator.password",
        "tokenFile": "soak-crb-operator.token",
    },
    "vendor-managed-inventory": {
        "account": "soak-vmi-operator",
        "pkceClient": "soak-vmi-pkce-client",
        "passwordFile": "soak-vmi-operator.password",
        "tokenFile": "soak-vmi-operator.token",
    },
    "member-loyalty": {
        "account": "soak-ml-operator",
        "pkceClient": "soak-ml-pkce-client",
        "passwordFile": "soak-ml-operator.password",
        "tokenFile": "soak-ml-operator.token",
    },
}

GATEWAY_SERVICE_TO_APP: dict[str, str] = {
    "device_management_service": "device-management",
    "chess_room_booking_simulation": "chess-room-booking",
    "inventory_catalog_service": "vendor-managed-inventory",
    "inventory_warehouse_service": "vendor-managed-inventory",
    "store_inventory_service": "vendor-managed-inventory",
    "replenishment_order_service": "vendor-managed-inventory",
    "member_loyalty_service": "member-loyalty",
}

DEFAULT_SUBSCRIBER_ACCOUNT = "soak-gw-subscriber"
DEFAULT_ROLE_TEMPLATES = ("builtin-portal-base", "builtin-portal-services")
DEFAULT_LEASE_TERM_DAYS = 30
DEFAULT_BASE_URL = "https://panel.local.vpc"
DEFAULT_APM_URL = "https://apm.local.vpc"
DEFAULT_NAMESPACE = "panel"


def resolve_target_context(
    *,
    base_url: str | None,
    apm_url: str | None,
    namespace: str | None,
    cached: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    src = cached if isinstance(cached, dict) else {}
    resolved_base = (base_url or src.get("baseUrl") or DEFAULT_BASE_URL).strip().rstrip("/")
    resolved_apm = (apm_url or src.get("apmUrl") or DEFAULT_APM_URL).strip().rstrip("/")
    resolved_ns = (namespace or src.get("namespace") or DEFAULT_NAMESPACE).strip()
    return resolved_base, resolved_apm, resolved_ns
DESIRED_SCOPES = (
    "openid profile "
    "magicrunner.usage.apps.runtime.read "
    "magicrunner.usage.apps.data.read "
    "magicrunner.usage.apps.data.execute"
)


def atomic_write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def decode_jwt_ttl_seconds(token: str) -> int | None:
    parts = token.strip().split(".")
    if len(parts) < 2:
        return None
    b64 = parts[1] + ("=" * (-len(parts[1]) % 4))
    try:
        claims = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    iat = claims.get("iat")
    exp = claims.get("exp")
    if isinstance(iat, (int, float)) and isinstance(exp, (int, float)) and exp > iat:
        return int(exp - iat)
    return None


def _parse_epoch_seconds(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None
    if val <= 0:
        return None
    return val / 1000.0 if val >= 1e11 else val


def validate_existing_lease(
    lease_term: dict[str, Any] | None,
    *,
    required_days: int,
    service_key: str,
    subscriber_account: str,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Validate an existing active subscription lease covers at least required_days."""
    lt = lease_term or {}
    exp_raw = lt.get("expireTime")
    exp_s = _parse_epoch_seconds(exp_raw)
    if exp_s is None:
        raise RuntimeError(
            f"Existing subscription for {service_key!r} (subscriber={subscriber_account!r}) "
            f"is missing valid leaseTerm.expireTime={exp_raw!r}; switch --subscriber-account or re-subscribe"
        )
    now = time.time() if now_ts is None else float(now_ts)
    remaining_s = exp_s - now
    remaining_days = round(remaining_s / 86400.0, 3)
    exp_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp_s))
    if remaining_s < (float(required_days) * 86400.0 - 60.0):
        raise RuntimeError(
            f"Existing subscription for {service_key!r} (subscriber={subscriber_account!r}) "
            f"has only {remaining_days}d remaining (expireTime={exp_raw}, expireUtc={exp_utc}), "
            f"less than required --lease-term-days={required_days}; switch --subscriber-account or renew subscription"
        )
    return {
        "leaseExpireTime": exp_raw,
        "leaseExpireUtc": exp_utc,
        "leaseRemainingDays": remaining_days,
    }


def _extract_lease_meta(
    lease_term: dict[str, Any] | None,
    *,
    fallback_days: int,
    now_ts: float | None = None,
) -> dict[str, Any]:
    lt = lease_term or {}
    exp_raw = lt.get("expireTime")
    exp_s = _parse_epoch_seconds(exp_raw)
    if exp_s is None:
        return {
            "leaseExpireTime": None,
            "leaseExpireUtc": None,
            "leaseRemainingDays": float(fallback_days),
        }
    now = time.time() if now_ts is None else float(now_ts)
    return {
        "leaseExpireTime": exp_raw,
        "leaseExpireUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp_s)),
        "leaseRemainingDays": round((exp_s - now) / 86400.0, 3),
    }


def _ensure_subscriber_gateway_keys(
    dr,
    admin_session,
    *,
    base_url: str,
    ssl_ctx,
    namespace: str,
    secrets_dir: Path,
    resolved_installations: dict[str, dict[str, Any]],
    timeout: int,
    subscriber_account: str = DEFAULT_SUBSCRIBER_ACCOUNT,
    subscriber_role_templates: tuple[str, ...] = DEFAULT_ROLE_TEMPLATES,
    lease_term_days: int = DEFAULT_LEASE_TERM_DAYS,
) -> dict[str, dict[str, Any]]:
    sub_pw_path = secrets_dir / f"{subscriber_account}.password"
    accounts = dr._list_all_pages(admin_session, f"/api/v1/web/proxy/cas/namespaces/{namespace}/accounts/")
    sub_acc = next((a for a in accounts if a.get("account") == subscriber_account), None)

    if sub_pw_path.is_file():
        sub_pw = dr.read_secret_file(sub_pw_path, label="soak subscriber password")
    else:
        if sub_acc is not None:
            raise RuntimeError(f"Subscriber account {subscriber_account!r} exists without local password file {sub_pw_path}")
        sub_pw = "SoakSub!" + secrets.token_urlsafe(18)
        atomic_write_secret(sub_pw_path, sub_pw)

    sub_roles = list(subscriber_role_templates)
    sub_acc_created = sub_acc is None
    if sub_acc is None:
        sub_acc = admin_session.proxy_json(
            "POST",
            f"/api/v1/web/proxy/cas/namespaces/{namespace}/accounts/",
            payload={
                "account": subscriber_account,
                "displayName": "Soak Test Portal Subscriber",
                "password": sub_pw,
                "email": f"{subscriber_account}@{namespace}.local",
                "description": "Dedicated least-privilege Portal subscriber for clean dailyQuota soak testing",
                "status": 2,
                "roleTemplateKeys": sub_roles,
            },
        ).get("value") or {}
    sub_acc_id = int(sub_acc["id"])
    if sub_acc_created:
        admin_session.proxy_json(
            "PUT",
            f"/api/v1/web/proxy/cas/namespaces/{namespace}/accounts/{sub_acc_id}/role-templates",
            payload={"roleTemplateKeys": sub_roles, "applicationScopes": []},
        )

    sub_session = dr.HttpSession(base_url, ssl_ctx, use_cookies=True, timeout=timeout)
    dr.authenticate_bff_session(sub_session, namespace=namespace, account=subscriber_account, password=sub_pw)

    panel_svcs = dr._list_all_pages(admin_session, "/api/v1/web/proxy/panel/hub/services/")
    svc_by_key = {str(s.get("key") or ""): s for s in panel_svcs if s.get("key")}
    role_templates = dr._list_all_pages(admin_session, f"/api/v1/web/proxy/cas/namespaces/{namespace}/role-templates/")
    portal_svcs = dr._list_all_pages(sub_session, "/api/v1/web/proxy/portal/services/")
    portal_by_id = {int(s["id"]): s for s in portal_svcs if s.get("id") is not None}

    out: dict[str, dict[str, Any]] = {}
    for svc_key, app_key in GATEWAY_SERVICE_TO_APP.items():
        svc_obj = svc_by_key.get(svc_key)
        if not svc_obj:
            raise RuntimeError(f"Service {svc_key!r} not found in panel/hub/services")
        svc_id = int(svc_obj["id"])
        p_svc = portal_by_id.get(svc_id)
        if not p_svc:
            raise RuntimeError(f"Service {svc_key!r} (id={svc_id}) not visible to {subscriber_account} on /portal/services")

        sub_action = "existing"
        if int((p_svc.get("leaseTerm") or {}).get("status") or 0) != 2:
            req_id = uuid.uuid4().hex
            sub_res = sub_session.proxy_json(
                "POST",
                "/api/v1/web/proxy/portal/service/subscriptions/",
                payload={"requestId": req_id, "service": svc_id, "leaseTerm": int(lease_term_days)},
            )
            outcome = sub_res.get("value") or {}
            polled: dict[str, Any] = {}
            if outcome.get("phase") not in (None, "complete"):
                for _ in range(15):
                    polled = sub_session.proxy_json(
                        "GET",
                        f"/api/v1/web/proxy/portal/service/subscription-requests/{req_id}?service={svc_id}",
                    ).get("value") or {}
                    if polled.get("phase") == "complete":
                        break
                    time.sleep(1)
            sub_action = "subscribed"
            new_lt = (
                polled.get("leaseTerm")
                or (polled if polled.get("expireTime") is not None else None)
                or outcome.get("leaseTerm")
                or (outcome if outcome.get("expireTime") is not None else None)
            )
            if not isinstance(new_lt, dict) or _parse_epoch_seconds(new_lt.get("expireTime")) is None:
                refreshed_svcs = dr._list_all_pages(sub_session, "/api/v1/web/proxy/portal/services/")
                refreshed_svc = next((s for s in refreshed_svcs if int(s.get("id") or -1) == svc_id), None)
                if refreshed_svc is not None:
                    new_lt = refreshed_svc.get("leaseTerm")
            lease_meta = _extract_lease_meta(new_lt if isinstance(new_lt, dict) else None, fallback_days=int(lease_term_days))
        else:
            lease_meta = validate_existing_lease(
                p_svc.get("leaseTerm"),
                required_days=int(lease_term_days),
                service_key=svc_key,
                subscriber_account=subscriber_account,
            )

        key_path = secrets_dir / f"soak-gw-{svc_key}.api-key"
        endpoint_id = 0
        key_action = "reused_local"
        if not key_path.is_file() or key_path.stat().st_size == 0:
            cred_doc = sub_session.proxy_json(
                "POST",
                "/api/v1/web/proxy/portal/service/credentials/",
                payload={"service": svc_id, "name": f"soak-{svc_key[:14]}-{secrets.token_hex(3)}"},
            )
            cred_val = cred_doc.get("value") or {}
            endpoint_id = int(cred_val.get("endpointId") or 0)
            api_key = str(cred_doc.get("apiKey") or cred_val.get("apiKey") or "")
            if not api_key:
                raise RuntimeError(f"Credential creation for {svc_key} returned no apiKey")
            atomic_write_secret(key_path, api_key)
            key_action = "created"

        if endpoint_id <= 0:
            local_key = key_path.read_text(encoding="utf-8").strip()
            cred_rows = dr._list_all_pages(
                sub_session,
                f"/api/v1/web/proxy/portal/service/credentials/?service={svc_id}",
            )
            active_cred = dr._select_portal_credential(cred_rows, local_key)
            if active_cred is None:
                raise RuntimeError(f"No Portal credential with endpointId found for {svc_key} (id={svc_id})")
            endpoint_id = int(active_cred["endpointId"])

        ep_tpl_key = dr._ensure_endpoint_role_binding(
            admin_session,
            namespace=namespace,
            deployment_id=resolved_installations[app_key]["deploymentId"],
            endpoint_id=endpoint_id,
            templates=role_templates,
        )
        out[svc_key] = {
            "appKey": app_key,
            "serviceId": svc_id,
            "serviceUrl": f"{base_url}/api/v1/gateway/services/{svc_key}",
            "apiKeyFile": str(key_path),
            "subscription": sub_action,
            "leaseExpireTime": lease_meta["leaseExpireTime"],
            "leaseExpireUtc": lease_meta["leaseExpireUtc"],
            "leaseRemainingDays": lease_meta["leaseRemainingDays"],
            "apiKeyStatus": key_action,
            "endpointId": endpoint_id,
            "endpointTemplateKey": ep_tpl_key,
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ["MAGIC_SOAK_STATE_DIR"]) if os.environ.get("MAGIC_SOAK_STATE_DIR") else None,
        required=not bool(os.environ.get("MAGIC_SOAK_STATE_DIR")),
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Base panel URL (default: https://panel.local.vpc, or cached baseUrl in --refresh-only)",
    )
    parser.add_argument(
        "--apm-url",
        default=None,
        help="Base APM URL (default: https://apm.local.vpc, or cached apmUrl in --refresh-only)",
    )
    parser.add_argument(
        "--namespace",
        default=None,
        help="Target namespace (default: panel, or cached namespace in --refresh-only)",
    )
    parser.add_argument("--admin-account", default="platform-admin")
    parser.add_argument("--target-address", required=True, help="Target platform IP/host for SNI direct connect")
    parser.add_argument("--subscriber-account", default=DEFAULT_SUBSCRIBER_ACCOUNT)
    parser.add_argument(
        "--role-templates",
        default=",".join(DEFAULT_ROLE_TEMPLATES),
        help="Comma-separated CAS builtin role template keys for portal subscriber",
    )
    parser.add_argument(
        "--lease-term-days",
        type=int,
        default=DEFAULT_LEASE_TERM_DAYS,
        help="Portal subscription lease term in days (default: 30; must exceed soak duration)",
    )
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument(
        "--refresh-only",
        action="store_true",
        help="Refresh all 4 operator tokens rapidly via PKCE using cached clientIds & local passwords",
    )
    args = parser.parse_args(argv)
    if args.lease_term_days < 1:
        raise ValueError(f"--lease-term-days must be >= 1, got {args.lease_term_days}")

    os.environ["MAGICTEST_TARGET_ADDRESS"] = args.target_address
    from common import deploy_runtime as dr

    state_dir = args.state_dir.expanduser().resolve()
    secrets_dir = state_dir / "secrets"
    summary_path = state_dir / "bootstrap/soak-provision-summary.json"

    cached: dict[str, Any] | None = None
    if args.refresh_only and summary_path.is_file():
        cached = json.loads(summary_path.read_text(encoding="utf-8"))
    base_url, apm_url, namespace = resolve_target_context(
        base_url=args.base_url,
        apm_url=args.apm_url,
        namespace=args.namespace,
        cached=cached,
    )
    ca_file, trust_leaf = sc.resolve_tls_ca(state_dir)
    admin_pw_file = secrets_dir / "admin-password"
    ssl_ctx = dr.make_ssl_context(ca_file, trust_leaf=trust_leaf)
    redirect_uri = f"{base_url}/oauth/callback"

    if args.refresh_only and cached is not None:
        refreshed: dict[str, Any] = {}
        min_ttl: int | None = None
        for app_key, op_cfg in SOAK_OPERATORS.items():
            app_info = (cached.get("operators") or {}).get(app_key) or {}
            client_id = str(app_info.get("clientId") or "").strip()
            pw_path = secrets_dir / op_cfg["passwordFile"]
            tok_path = secrets_dir / op_cfg["tokenFile"]
            if not client_id or not pw_path.is_file():
                raise RuntimeError(f"Missing cached clientId or password for {app_key}; run without --refresh-only first")
            op_pw = dr.read_secret_file(pw_path, label=f"{app_key} soak operator password")
            token = dr.acquire_pkce_access_token(
                base_url,
                ssl_ctx,
                namespace=namespace,
                account=op_cfg["account"],
                password=op_pw,
                client_id=client_id,
                redirect_uri=redirect_uri,
                scope=DESIRED_SCOPES,
                timeout=args.timeout,
                on_password_changed=lambda new_pw, p=pw_path: atomic_write_secret(p, new_pw),
            )
            if len(token.encode("utf-8")) > 16384:
                raise RuntimeError(f"Token for {app_key} exceeds 16384 bytes")
            atomic_write_secret(tok_path, token)
            ttl = decode_jwt_ttl_seconds(token)
            if ttl is not None:
                min_ttl = ttl if min_ttl is None else min(min_ttl, ttl)
            refreshed[app_key] = {
                "tokenBytes": len(token.encode("utf-8")),
                "tokenTtlSeconds": ttl,
            }
        cached["lastRefreshUtc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if min_ttl is not None:
            cached["minTokenTtlSeconds"] = min_ttl
        summary_path.write_text(json.dumps(cached, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": "refreshed", "apps": refreshed, "minTokenTtlSeconds": min_ttl}, ensure_ascii=False))
        return 0

    admin_pw = dr.read_secret_file(admin_pw_file, label="admin password")
    admin_session = dr.HttpSession(base_url, ssl_ctx, use_cookies=True, timeout=args.timeout)
    dr.authenticate_bff_session(admin_session, namespace=namespace, account=args.admin_account, password=admin_pw)

    apps = list(SOAK_OPERATORS.keys())
    resolved = dr._resolve_ready_installations(admin_session, apps, None)

    gateway_services = _ensure_subscriber_gateway_keys(
        dr,
        admin_session,
        base_url=base_url,
        ssl_ctx=ssl_ctx,
        namespace=namespace,
        secrets_dir=secrets_dir,
        resolved_installations=resolved,
        timeout=args.timeout,
        subscriber_account=args.subscriber_account,
        subscriber_role_templates=tuple(x.strip() for x in args.role_templates.split(",") if x.strip()),
        lease_term_days=args.lease_term_days,
    )

    existing_clients = dr._list_all_pages(admin_session, f"/api/v1/web/proxy/cas/namespaces/{namespace}/oauth/clients/")
    desired_scope_set = set(DESIRED_SCOPES.split())

    operators_summary: dict[str, Any] = {}
    min_ttl: int | None = None
    for app_key, op_cfg in SOAK_OPERATORS.items():
        tok_spec = dr.APP_SPECS[app_key]["operatorTokenConfig"]
        pw_path = secrets_dir / op_cfg["passwordFile"]
        tok_path = secrets_dir / op_cfg["tokenFile"]
        if pw_path.is_file():
            op_pw = dr.read_secret_file(pw_path, label=f"{app_key} soak operator password")
            pw_source = "provided"
            on_pw_created = None
        else:
            op_pw = "SoakOp!" + secrets.token_urlsafe(18)
            pw_source = "generated"
            on_pw_created = lambda new_pw, p=pw_path: atomic_write_secret(p, new_pw)

        client_name = op_cfg["pkceClient"]
        client_obj = next(
            (c for c in existing_clients if c.get("name") == client_name and c.get("clientType") == "public"),
            None,
        )
        if client_obj is None:
            admin_session.proxy_json(
                "POST",
                f"/api/v1/web/proxy/cas/namespaces/{namespace}/oauth/clients/",
                payload={
                    "name": client_name,
                    "developerName": "magicSoak",
                    "clientType": "public",
                    "partyType": "third_party",
                    "authenticationNamespaces": [namespace],
                    "redirectUris": [redirect_uri],
                    "grantTypes": ["authorization_code"],
                    "allowedScopes": DESIRED_SCOPES,
                    "scopeDescription": f"Soak read+execute {app_key} token",
                    "audience": "api://magicrunner",
                    "requirePKCE": True,
                    "status": 2,
                    "description": f"Dedicated PKCE client for {app_key} soak test",
                    "endpointId": 0,
                },
            )
        else:
            cur_scopes = set(str(client_obj.get("allowedScopes") or "").split())
            if not desired_scope_set.issubset(cur_scopes) or client_obj.get("audience") != "api://magicrunner":
                admin_session.proxy_json(
                    "PUT",
                    f"/api/v1/web/proxy/cas/namespaces/{namespace}/oauth/clients/{client_obj['clientId']}",
                    payload={
                        "expectedVersion": int(client_obj.get("version") or 1),
                        "name": client_obj.get("name") or client_name,
                        "developerName": client_obj.get("developerName") or "magicSoak",
                        "authenticationNamespaces": client_obj.get("authenticationNamespaces") or [namespace],
                        "redirectUris": client_obj.get("redirectUris") or [redirect_uri],
                        "grantTypes": client_obj.get("grantTypes") or ["authorization_code"],
                        "allowedScopes": DESIRED_SCOPES,
                        "scopeDescription": client_obj.get("scopeDescription") or f"Soak read+execute {app_key} token",
                        "audience": "api://magicrunner",
                        "requirePKCE": bool(client_obj.get("requirePKCE", True)),
                        "status": int(client_obj.get("status") or 2),
                        "description": client_obj.get("description") or f"Dedicated PKCE client for {app_key} soak test",
                        "endpointId": int(client_obj.get("endpointId") or 0),
                    },
                )

        res = dr.ensure_app_operator_token(
            admin_session,
            secrets_dir,
            app_key=app_key,
            namespace=namespace,
            deployment_id=resolved[app_key]["deploymentId"],
            operator_account=op_cfg["account"],
            operator_password=op_pw,
            ssl_context=ssl_ctx,
            preferred_template_keys=tuple(tok_spec["preferredTemplates"]),
            required_template_keys=tuple(tok_spec.get("requiredTemplates") or ()),
            pkce_client_name=client_name,
            token_filename=f".tmp.{op_cfg['tokenFile']}",
            on_password_changed=lambda new_pw, p=pw_path: atomic_write_secret(p, new_pw),
            password_source=pw_source,
            on_password_created=on_pw_created,
        )
        tmp_tok = Path(res["actionTokenFile"])
        try:
            tmp_tok.unlink()
        except OSError:
            pass

        token_text = dr.acquire_pkce_access_token(
            base_url,
            ssl_ctx,
            namespace=namespace,
            account=op_cfg["account"],
            password=dr.read_secret_file(pw_path, label=f"{app_key} soak operator password"),
            client_id=res["clientId"],
            redirect_uri=redirect_uri,
            scope=DESIRED_SCOPES,
            timeout=args.timeout,
            on_password_changed=lambda new_pw, p=pw_path: atomic_write_secret(p, new_pw),
        )
        atomic_write_secret(tok_path, token_text)
        ttl = decode_jwt_ttl_seconds(token_text)
        if ttl is not None:
            min_ttl = ttl if min_ttl is None else min(min_ttl, ttl)
        operators_summary[app_key] = {
            "operatorAccount": res["operatorAccount"],
            "accountId": res["accountId"],
            "templateKeys": res["templateKeys"],
            "clientId": res["clientId"],
            "tokenBytes": len(token_text.encode("utf-8")),
            "tokenTtlSeconds": ttl,
            "actionTokenFile": str(tok_path),
            "passwordFile": str(pw_path),
        }

    lease_days_vals = [
        float(v["leaseRemainingDays"])
        for v in gateway_services.values()
        if v.get("leaseRemainingDays") is not None
    ]
    min_lease_remaining_days = min(lease_days_vals) if lease_days_vals else None

    summary = {
        "schemaVersion": "magic-soak.provision-summary/v1",
        "baseUrl": base_url,
        "apmUrl": apm_url,
        "targetAddress": args.target_address,
        "namespace": namespace,
        "subscriberAccount": args.subscriber_account,
        "roleTemplates": [x.strip() for x in args.role_templates.split(",") if x.strip()],
        "requestedLeaseTermDays": int(args.lease_term_days),
        "minLeaseRemainingDays": min_lease_remaining_days,
        "provisionedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "lastRefreshUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "minTokenTtlSeconds": min_ttl,
        "deployments": {k: {"deploymentId": v["deploymentId"], "instanceKey": v.get("instanceKey")} for k, v in resolved.items()},
        "gatewayServices": gateway_services,
        "operators": operators_summary,
    }
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "provisioned",
        "subscriberAccount": args.subscriber_account,
        "minLeaseRemainingDays": min_lease_remaining_days,
        "gatewayServices": {k: {"sub": v["subscription"], "key": v["apiKeyStatus"], "leaseRemainingDays": v["leaseRemainingDays"]} for k, v in gateway_services.items()},
        "operators": {k: {"account": v["operatorAccount"], "tokenBytes": v["tokenBytes"], "ttl": v["tokenTtlSeconds"]} for k, v in operators_summary.items()},
        "minTokenTtlSeconds": min_ttl,
        "recommendedRefreshIntervalSeconds": min(1200, int(min_ttl * 0.5)) if min_ttl else 1200,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
