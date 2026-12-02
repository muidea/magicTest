#!/usr/bin/env python3
"""Unified 5-stage lifecycle CLI for single and multi simulated applications."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

COMMON_DIR = Path(__file__).resolve().parent
APPLICATIONS_ROOT = COMMON_DIR.parent
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_registry import APP_ORDER, load_app_spec_module, parse_apps
from common.platform_paths import resolve_app_model_root, resolve_platform_root

DEPLOY_ACTION_MAP = {
    "dry-run": ("all", ["--dry-run"]),
    "definitions": ("import-definitions", []),
    "install": ("import-install", []),
    "portal": ("provision-access", []),
    "seed": ("seed-data", []),
    "verify": ("verify", []),
    "all": ("all", []),
}


def _strip_apps_flag(tokens: list[str]) -> list[str]:
    out: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok == "--apps":
            skip_next = True
            continue
        if tok.startswith("--apps="):
            continue
        out.append(tok)
    return out


def _app_info_dict(app_key: str) -> dict[str, Any]:
    mod = load_app_spec_module(app_key)
    spec = mod.APP_SPEC
    mqtt = mod.MQTT_SPEC
    try:
        model_root = str(resolve_app_model_root(app_key))
        pkg_zip = Path(model_root) / "package/package.zip"
        pkg_exists = pkg_zip.is_file()
    except FileNotFoundError:
        model_root = ""
        pkg_zip = Path()
        pkg_exists = False
    info: dict[str, Any] = {
        "app": app_key,
        "uuid": spec["uuid"],
        "showName": spec["showName"],
        "pkgPrefix": spec["pkgPrefix"],
        "modelRoot": model_root,
        "packageZip": str(pkg_zip) if model_root else "",
        "packageExists": pkg_exists,
        "serviceKeys": list(spec["serviceKeys"]),
        "packageTool": spec["packageTool"],
        "simulatorEntrypoint": spec["simulatorEntrypoint"],
        "mqttSpec": {
            "serviceKeys": list(mqtt["serviceKeys"]),
            "suitableEntities": list(mqtt["suitableData"].keys()),
            "protocols": list(mqtt["protocols"]),
        },
    }
    if "serviceProfiles" in spec:
        info["serviceProfiles"] = [
            {"key": p["key"], "domain": p["domain"], "showName": p["showName"], "entities": list(p["entities"])}
            for p in spec["serviceProfiles"]
        ]
    return info


def _cmd_info(apps: list[str], *, single_app: bool) -> int:
    if single_app:
        payload: dict[str, Any] = _app_info_dict(apps[0])
    else:
        payload = {"apps": {app: _app_info_dict(app) for app in apps}}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _run_py(script_rel: str, args: list[str], *, cwd: Path = MAGIC_TEST_ROOT) -> int:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-B", str(MAGIC_TEST_ROOT / script_rel), *args], cwd=cwd, env=env)
    return int(proc.returncode)


def _cmd_define(apps: list[str], rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="define", description="Manage authoritative model definitions and packages")
    parser.add_argument("action", choices=("check", "build", "inspect", "auth-check"))
    parsed, extra = parser.parse_known_args(rest)

    if parsed.action == "auth-check":
        return _run_py("tools/refresh_demo_authorization.py", ["--apps", ",".join(apps), *extra])

    for app in apps:
        spec = load_app_spec_module(app).APP_SPEC
        rc = _run_py(str(spec["packageTool"]), [parsed.action, *extra])
        if rc != 0:
            return rc
    return 0


def _cmd_deploy(apps: list[str], rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deploy", description="Import, install, provision, seed, and verify live deployments")
    parser.add_argument("action", choices=tuple(DEPLOY_ACTION_MAP.keys()))
    parsed, extra = parser.parse_known_args(rest)
    target_cmd, default_flags = DEPLOY_ACTION_MAP[parsed.action]
    clean_extra = _strip_apps_flag(extra)

    from common import deploy_runtime

    return int(deploy_runtime.main([target_cmd, "--apps", ",".join(apps), *default_flags, *clean_extra]))


def _cmd_verify(apps: list[str], rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="verify", description="Run unit tests, offline package preflight, and authorization checks")
    parser.add_argument("action", choices=("unit", "preflight", "auth", "all"), nargs="?", default="all")
    parser.add_argument("--include-common", action="store_true", help="Also run applications/common/tests unit suite")
    parser.add_argument("--platform-root", type=Path, default=None)
    parsed = parser.parse_args(rest)

    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if parsed.action in ("unit", "all"):
        for app in apps:
            rc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", f"applications/{app}/tooling", "-p", "test_*.py", "-v"],
                cwd=MAGIC_TEST_ROOT,
                env=env,
            ).returncode
            if rc != 0:
                return int(rc)
        if parsed.include_common:
            rc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "applications/common/tests", "-p", "test_*.py", "-v"],
                cwd=MAGIC_TEST_ROOT,
                env=env,
            ).returncode
            if rc != 0:
                return int(rc)

    if parsed.action in ("preflight", "all"):
        from common import e2e_runtime

        report = e2e_runtime.run_dry_run(resolve_platform_root(parsed.platform_root), apps)
        print(json.dumps(report, ensure_ascii=False, indent=2))

    if parsed.action in ("auth", "all"):
        rc = _run_py("tools/refresh_demo_authorization.py", ["--apps", ",".join(apps)])
        if rc != 0:
            return rc

    return 0


def _cmd_simulate(apps: list[str], rest: list[str]) -> int:
    if len(apps) != 1:
        raise SystemExit("simulate targets a single application; select one with --apps <app>")
    spec = load_app_spec_module(apps[0]).APP_SPEC
    return _run_py(str(spec["simulatorEntrypoint"]), rest)


def _cmd_mqtt(apps: list[str], rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mqtt", description="Plan, bootstrap, and run standard MQTT 3.1.1/5.0 scenarios")
    parser.add_argument("action", choices=("plan", "bootstrap-mqtt", "replay", "live-stream"))
    parsed, extra = parser.parse_known_args(rest)
    clean_extra = _strip_apps_flag(extra)

    from common import mqtt_runtime

    return int(mqtt_runtime.main([parsed.action, "--apps", ",".join(apps), *clean_extra]))


def _cmd_e2e(apps: list[str], rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="e2e", description="Run offline preflight or live E2E orchestration")
    parser.add_argument("action", choices=("dry-run", "live"))
    parsed, extra = parser.parse_known_args(rest)
    clean_extra = _strip_apps_flag(extra)

    from common import e2e_runtime

    flags = ["--apps", ",".join(apps)]
    if parsed.action == "dry-run":
        flags.append("--dry-run")
    return int(e2e_runtime.main([*flags, *clean_extra]))


def _dispatch(apps: list[str], stage: str, rest: list[str], *, single_app: bool) -> int:
    if stage == "info":
        return _cmd_info(apps, single_app=single_app)
    if stage == "define":
        return _cmd_define(apps, rest)
    if stage == "deploy":
        return _cmd_deploy(apps, rest)
    if stage == "verify":
        return _cmd_verify(apps, rest)
    if stage == "simulate":
        return _cmd_simulate(apps, rest)
    if stage == "mqtt":
        return _cmd_mqtt(apps, rest)
    if stage == "e2e":
        return _cmd_e2e(apps, rest)
    raise SystemExit(f"unknown stage: {stage}")


def run_single_app_cli(app_key: str, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=f"applications/{app_key}/app_cli.py",
        description=f"Unified 5-stage lifecycle CLI for {app_key}.",
    )
    parser.add_argument(
        "stage",
        choices=("info", "define", "deploy", "verify", "simulate", "mqtt", "e2e"),
        help="Lifecycle stage to execute",
    )
    ns, rest = parser.parse_known_args(argv)
    return _dispatch([app_key], ns.stage, rest, single_app=True)


def run_multi_app_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="applications/manage_apps.py",
        description="Unified multi-application lifecycle orchestrator for all 4 simulated apps.",
    )
    parser.add_argument(
        "--apps",
        default="all",
        help=f"'all' or comma-separated keys from {','.join(APP_ORDER)}",
    )
    parser.add_argument(
        "stage",
        choices=("info", "define", "deploy", "verify", "simulate", "mqtt", "e2e"),
        help="Lifecycle stage to execute",
    )
    ns, rest = parser.parse_known_args(argv)
    # Also accept `--apps` after stage (e.g. `manage_apps.py e2e dry-run --apps device-management`)
    raw_apps = ns.apps
    filtered_rest: list[str] = []
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok == "--apps" and idx + 1 < len(rest):
            raw_apps = rest[idx + 1]
            idx += 2
            continue
        if tok.startswith("--apps="):
            raw_apps = tok.split("=", 1)[1]
            idx += 1
            continue
        filtered_rest.append(tok)
        idx += 1

    apps = parse_apps(raw_apps)
    return _dispatch(apps, ns.stage, filtered_rest, single_app=False)
