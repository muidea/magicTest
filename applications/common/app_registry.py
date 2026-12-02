#!/usr/bin/env python3
"""Dynamic registry for per-application specs, MQTT scenarios, and CLI discovery."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

APP_ORDER: tuple[str, ...] = (
    "device-management",
    "chess-room-booking",
    "vendor-managed-inventory",
    "member-loyalty",
)

MQTT_APP_ORDER: tuple[str, ...] = (
    "device-management",
    "vendor-managed-inventory",
    "chess-room-booking",
    "member-loyalty",
)

_MODULE_CACHE: dict[tuple[str, str], Any] = {}


def load_app_module(app_key: str, filename: str) -> Any:
    """Load `applications/<app_key>/<filename>` cleanly with caching."""
    if app_key not in APP_ORDER:
        raise ValueError(f"unsupported simulated application: {app_key!r}")
    cache_key = (app_key, filename)
    if cache_key in _MODULE_CACHE:
        return _MODULE_CACHE[cache_key]
    target = APPLICATIONS_ROOT / app_key / filename
    if not target.is_file():
        raise FileNotFoundError(f"application module not found: {target}")
    mod_name = f"magic_app_{app_key.replace('-', '_')}_{Path(filename).stem}"
    spec = importlib.util.spec_from_file_location(mod_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"failed to load module spec from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    _MODULE_CACHE[cache_key] = module
    return module


def load_app_spec_module(app_key: str) -> Any:
    return load_app_module(app_key, "app_spec.py")


def load_mqtt_scenario_module(app_key: str) -> Any:
    return load_app_module(app_key, "mqtt_scenario.py")


def all_app_specs() -> dict[str, dict[str, Any]]:
    return {app: load_app_spec_module(app).APP_SPEC for app in APP_ORDER}


def all_mqtt_specs() -> dict[str, dict[str, Any]]:
    return {app: load_app_spec_module(app).MQTT_SPEC for app in MQTT_APP_ORDER}


def parse_apps(raw: str, *, order: tuple[str, ...] = APP_ORDER) -> list[str]:
    text = (raw or "").strip()
    if text.lower() == "all":
        return list(order)
    selected = [item.strip() for item in text.split(",") if item.strip()]
    invalid = [item for item in selected if item not in APP_ORDER]
    if not selected or invalid:
        raise ValueError(f"unsupported app selector {raw!r}; expected 'all' or subset of {APP_ORDER}")
    deduped: list[str] = []
    for item in selected:
        if item not in deduped:
            deduped.append(item)
    return deduped
