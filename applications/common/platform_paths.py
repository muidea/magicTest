#!/usr/bin/env python3
"""Resolve sibling magicPlatform model assets and workspace checkouts."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any, Callable

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
MAGIC_TEST_ROOT = APPLICATIONS_ROOT.parent


def _resolve_platform_candidate(path: Path | str | None) -> Path | None:
    if not path:
        return None
    candidate = Path(path).expanduser().resolve()
    if (candidate / "apps/model-apps").is_dir():
        return candidate
    return None


def resolve_platform_root(explicit: Path | str | None = None) -> Path:
    """Locate magicPlatform checkout holding authoritative apps/model-apps assets."""
    if explicit:
        found = _resolve_platform_candidate(explicit)
        if found is not None:
            return found
        raise FileNotFoundError(f"magicPlatform apps/model-apps not found under {explicit}")

    for candidate in (
        os.environ.get("MAGICPLATFORM_ROOT"),
        MAGIC_TEST_ROOT.parent / "magicPlatform",
        MAGIC_TEST_ROOT.parent / "magicplatform",
        Path.home() / "dataspace/magicPlatform",
    ):
        found = _resolve_platform_candidate(candidate)
        if found is not None:
            return found
    raise FileNotFoundError(
        "magicPlatform apps/model-apps not found; set MAGICPLATFORM_ROOT or checkout sibling magicPlatform/magicplatform"
    )


def resolve_app_model_root(app_name: str, explicit: Path | str | None = None) -> Path:
    """Locate apps/model-apps/<app_name> inside magicPlatform."""
    model_root = resolve_platform_root(explicit) / "apps/model-apps" / app_name
    if not (model_root / "definition").is_dir():
        raise FileNotFoundError(f'authoritative model definition missing: {model_root / "definition"}')
    return model_root


def resolve_workspace_root(explicit: Path | str | None = None) -> Path:
    """Locate codespace root containing sibling service checkouts."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_root = os.environ.get("MAGIC_WORKSPACE_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return MAGIC_TEST_ROOT.parent


def _resolve_page_member(pages_dir: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or ".." in PurePosixPath(rel_path).parts:
        raise ValueError(f"invalid page member path: {rel_path!r}")
    candidate = pages_dir / rel_path
    if candidate.is_symlink():
        raise ValueError(f"symlinks are not allowed in page definitions: {candidate}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(pages_dir.resolve()) or not resolved.is_file():
        raise ValueError(f"page member missing or escapes pages directory: {rel_path}")
    return resolved


def load_application_pages(
    pages_dir: Path,
    read_json_fn: Callable[[Path], Any],
) -> tuple[dict[str, Any], set[str]]:
    """Load multi-file application page definitions via pages/index.json."""
    pages_dir = Path(pages_dir)
    if (pages_dir / "definition.json").exists() or (pages_dir / "definition.json").is_symlink():
        raise ValueError("legacy single-file pages/definition.json is not allowed; use pages/index.json")
    index_path = pages_dir / "index.json"
    if index_path.is_symlink():
        raise ValueError(f"symlinks are not allowed in page definitions: {index_path}")
    index = read_json_fn(index_path)
    members: set[str] = {"pages/index.json"}

    pages_list = []
    for ref in index.get("pages") or []:
        rel = ref["path"]
        pages_list.append(read_json_fn(_resolve_page_member(pages_dir, rel)))
        members.add(f"pages/{rel}")

    data_sources = []
    for ref in index.get("dataSources") or []:
        rel = ref["path"]
        data_sources.append(read_json_fn(_resolve_page_member(pages_dir, rel)))
        members.add(f"pages/{rel}")

    entity_views: dict[str, Any] = {}
    for ref in index.get("entityViews") or []:
        rel = ref["path"]
        entity_views[ref["entity"]] = read_json_fn(_resolve_page_member(pages_dir, rel))
        members.add(f"pages/{rel}")

    assembled = {
        **index,
        "pages": pages_list,
        "dataSources": data_sources,
        "entityViews": entity_views,
    }
    return assembled, members
