#!/usr/bin/env python3
"""Build/check local device-management definitions using the official Runner codec; no HTTP or Live writes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import load_application_pages, resolve_app_model_root, resolve_workspace_root

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root("device-management")
WORKSPACE = resolve_workspace_root()


def _workspace_repo(name: str) -> Path:
    direct = WORKSPACE / name
    if direct.is_dir():
        return direct
    lower = WORKSPACE / name.lower()
    if lower.is_dir():
        return lower
    return direct

ACTION_KEY_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
EXPECTED_TEMPLATES = {"observer", "operator", "master-data", "observation-ops", "collector"}


def read_json(path: Path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key}: {path}")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def validate_source(root: Path = MODEL_ROOT):
    base = root / "definition/application"
    for path in (root / "definition").rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlinks are not definition sources: {path}")
        if path.is_file() and path.suffix == ".json":
            read_json(path)
    profile = read_json(root / "definition/profile.json")
    app = read_json(base / "metadata.json")
    catalog = str(app.get("catalog", "")).strip()
    if not catalog or catalog.lower() == "inner":
        raise ValueError("application catalog must be non-empty and not inner")
    pages, page_members = load_application_pages(base / "pages", read_json)
    blocks = read_json(base / "blocks/index.json")
    identity = (app["name"], app["uuid"], profile["modelRevision"])
    if identity != (profile["key"], profile["uuid"], pages["modelRevision"]):
        raise ValueError("model profile identity mismatch")
    for doc in (pages, blocks):
        if identity != (doc["applicationKey"], doc["applicationUuid"], doc["modelRevision"]):
            raise ValueError("page/block identity mismatch")
    if app["version"] != profile["version"] or profile["businessReady"]:
        raise ValueError("validation profile/version mismatch")

    entities = [read_json(p) for p in sorted((base / "entities").glob("*.json"))]
    expected = {"location", "category", "device", "telemetry", "alarm", "maintenance"}
    if {e["name"] for e in entities} != expected or len(entities) != len(expected):
        raise ValueError("expected 6 device-management business entities")
    if sum(len(e.get("fields", [])) for e in entities) != 113:
        raise ValueError("expected 113 total fields across 6 entities")

    entity_map = {e["name"]: e for e in entities}
    maint_rules = entity_map["maintenance"].get("writeRules") or {}
    if {a.get("key") for a in maint_rules.get("assertions") or []} != {"alarm-matches-device"}:
        raise ValueError("maintenance writeRules must declare alarm-matches-device assertion")
    expected_checks = {"completed-after-performed", "completed-required-on-finish", "completed-absent-when-open"}
    if not expected_checks <= {c.get("key") for c in maint_rules.get("checks") or []}:
        raise ValueError("maintenance writeRules missing required completedAt checks")

    expected_members = {"metadata.json", "blocks/index.json"} | page_members
    expected_members.update(f"entities/{name}.json" for name in expected)
    refs = {item["key"]: item["definition"] for item in blocks["definitions"]}
    expected_refs = {
        "telemetry.evaluateThresholds": "telemetry-threshold/definition.json",
        "telemetry.heartbeat": "telemetry-heartbeat/definition.json",
        "maintenance.onClose": "maintenance-close/definition.json",
        "device.runDiagnostic": "device-diagnostic/definition.json",
        "alarm.sweepOpen": "alarm-sweep/definition.json",
    }
    if refs != expected_refs:
        raise ValueError("expected telemetry.evaluateThresholds, telemetry.heartbeat and maintenance.onClose blocks")
    for key, name in refs.items():
        block = read_json(base / "blocks" / name)
        directory = name.split("/")[0]
        if block["key"] != key or set(block["sourceFiles"]) != {directory + "/main.go", directory + "/validation.go"}:
            raise ValueError("block source closure mismatch: " + key)
        expected_members.add("blocks/" + name)
        expected_members.update("blocks/" + member for member in block["sourceFiles"])
    actual_members = {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}
    if actual_members != expected_members:
        raise ValueError(f"unindexed/missing definition members: diff={actual_members ^ expected_members}")

    assets_dir = root / "definition/assets"
    assets_index = read_json(assets_dir / "index.json")
    if assets_index.get("schemaVersion") != "magic.application-assets/v1" or len(assets_index.get("files", [])) != 4:
        raise ValueError("expected 4 appearance assets in definition/assets/index.json")
    for item in assets_index["files"]:
        asset_file = root / "definition" / item["path"]
        raw_bytes = asset_file.read_bytes()
        if len(raw_bytes) != item["size"] or "sha256:" + hashlib.sha256(raw_bytes).hexdigest() != item["digest"]:
            raise ValueError("asset digest/size mismatch: " + item["path"])

    declared_action_pairs = []
    enabled = 0
    active_blocks = 0
    for e in entities:
        if e["version"] != app["version"] or e["pkgPath"] != "/" + app["pkgPrefix"]:
            raise ValueError("entity namespace/version mismatch: " + e["name"])
        caps = {c["key"]: c["enabled"] for c in e["serviceExpose"]["capabilities"]}
        enabled += sum(caps.values())
        for blk in e.get("blockInfo") or []:
            active_blocks += 1
            bk = str(blk.get("key") or "")
            if not ACTION_KEY_RE.fullmatch(bk):
                raise ValueError(f"invalid block binding key on {e['name']}: {bk!r}")
        for act in e.get("writeRules", {}).get("actions", []):
            k = act["key"]
            if not ACTION_KEY_RE.fullmatch(k):
                raise ValueError("invalid action key: " + k)
            if not str(act.get("showName", "")).strip():
                raise ValueError(f"entity action {e['name']}.{k} missing showName")
            declared_action_pairs.append((f"/{app['pkgPrefix']}/{e['name']}", k))
    if active_blocks != 8:
        raise ValueError(f"expected 8 active entity block bindings, got {active_blocks}")

    auth = app.get("authorization", {})
    expected_obs_perms = {
        ("builtin-operation-logs.read", 4),
        ("builtin-counters.read", 4),
        ("builtin-todos.read", 4),
    }
    declared_perms = {(item.get("key"), item.get("permission")) for item in auth.get("permissions", [])}
    if declared_perms != expected_obs_perms:
        raise ValueError("metadata authorization.permissions must declare canonical observation read permissions")
    expected_sorted_actions = [
        {"entity": ent, "action": act}
        for ent, act in sorted(declared_action_pairs, key=lambda pair: f"/apps/entity-actions{pair[0]}/{pair[1]}")
    ]
    if auth.get("entityActions") != expected_sorted_actions:
        raise ValueError("metadata authorization.entityActions does not match sorted entity actions")
    expected_app_actions = sorted(
        [{"action": a["key"]} for a in (app.get("actions") or [])],
        key=lambda item: f"/apps/app-actions/{item['action']}",
    )
    for app_act in app.get("actions") or []:
        if not ACTION_KEY_RE.fullmatch(app_act.get("key", "")) or not str(app_act.get("showName", "")).strip():
            raise ValueError(f"invalid application action or missing showName: {app_act!r}")
    if (auth.get("appActions") or []) != expected_app_actions:
        raise ValueError("metadata authorization.appActions does not match sorted application actions")
    templates = auth.get("templates", [])
    if {t["key"] for t in templates} != EXPECTED_TEMPLATES:
        raise ValueError("metadata authorization.templates must match 5 device-management templates")
    expected_obs_roles = {
        "application-operation-logs-reader",
        "application-counters-reader",
        "application-todos-reader",
    }
    for template in templates:
        roles = set(template.get("roleKeys", []))
        if template.get("subjectType") == "account":
            if template.get("key") == "observation-ops":
                if template.get("scene") != "usage" or roles != (expected_obs_roles | {"application-viewer"}):
                    raise ValueError(f"usage observation template {template.get('key')} violates observation-ops rule")
            elif "application-viewer" not in roles or "application-data-read" in roles:
                raise ValueError(f"account template {template.get('key')} violates application-viewer rule")
            if template.get("key") == "operator" and not expected_obs_roles <= roles:
                raise ValueError("operator template must include observation reader roles")
        elif template.get("subjectType") == "endpoint":
            bad_roles = sorted(r for r in roles if r.startswith("entity-action-") or r.startswith("app-action-") or r == "application-viewer")
            if bad_roles:
                raise ValueError(f"endpoint template {template.get('key')} cannot include human-only roles: {bad_roles}")

    readiness = read_json(root / "definition/readiness.json")
    if enabled != readiness["enabledCapabilities"] or readiness["liveReady"] or readiness["businessReady"]:
        raise ValueError("capability readiness mismatch")
    if not any("12 workbench pages" in item for item in readiness.get("liveAcceptancePending", [])):
        raise ValueError("readiness liveAcceptancePending must reflect 12 workbench pages")
    if pages.get("navigationMode") != "tree" or len(pages.get("navigation", [])) != 4:
        raise ValueError("pages must declare navigationMode=tree with 4 top-level entries")
    page_list = pages.get("pages") or []
    ds_list = pages.get("dataSources") or []
    if len(page_list) != 12 or len(ds_list) != 15:
        raise ValueError(f"expected 12 pages and 15 dataSources, got {len(page_list)} / {len(ds_list)}")
    page_by_key = {p["key"]: p for p in page_list}
    if "maintenance-detail" not in page_by_key or "maintenance-editor" not in page_by_key:
        raise ValueError("maintenance-detail and maintenance-editor pages must exist")
    maint_dir = next((c for c in page_by_key["maintenance"].get("components", []) if c.get("key") == "maintenance-directory"), None)
    if (
        maint_dir is None
        or maint_dir.get("type") != "entity-directory"
        or maint_dir.get("properties", {}).get("detailPage") != "maintenance-detail"
        or maint_dir.get("properties", {}).get("editorPage") != "maintenance-editor"
    ):
        raise ValueError("maintenance page must wire maintenance-directory -> maintenance-detail/maintenance-editor")
    if any(c.get("key") == "maintenance-form" for c in page_by_key["maintenance"].get("components", [])):
        raise ValueError("maintenance page must not embed duplicate maintenance-form")
    loc_devices = next((c for c in page_by_key["locations"].get("components", []) if c.get("key") == "location-devices"), None)
    if loc_devices is None or loc_devices.get("properties", {}).get("createPrefill") != [
        {"field": "location", "from": "selection", "path": "id"}
    ]:
        raise ValueError("locations location-devices must bind createPrefill location from selection.id")
    device_detail = page_by_key["device-detail"]
    if not any(
        c.get("type") == "record-audit-log"
        and c.get("properties", {}).get("resourceType") == "/deviceManagement/device"
        for c in device_detail.get("components", [])
    ):
        raise ValueError("device-detail must embed record-audit-log for /deviceManagement/device")
    maint_detail = page_by_key["maintenance-detail"]
    if maint_detail.get("layout", {}).get("type") != "summary-and-tabs" or not any(
        c.get("type") == "record-audit-log" for c in maint_detail.get("components", [])
    ):
        raise ValueError("maintenance-detail must use summary-and-tabs and embed record-audit-log")
    return profile


def source_fingerprints():
    result = {}
    for p in sorted((MODEL_ROOT / "definition").rglob("*")):
        if p.is_file():
            result[p.relative_to(MODEL_ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    local_files = sorted((ROOT / "tooling").glob("*.py")) + [ROOT / "tooling/package_codec_test.go.txt"] + sorted((ROOT / "tooling/testdata").glob("*.json"))
    for p in local_files:
        if p.is_file():
            result[p.relative_to(ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def run(mode: str, package: Path | None = None, runner: Path | None = None):
    validate_source()
    runner = (runner or _workspace_repo("magicRunner")).expanduser().resolve()
    before = source_fingerprints()
    template = ROOT / "tooling/package_codec_test.go.txt"
    with tempfile.TemporaryDirectory(prefix="dm-definition-") as temp:
        temp_path = Path(temp)
        output = temp_path / "result"
        actual = temp_path / "definition_test.go"
        actual.write_bytes(template.read_bytes())
        virtual = runner / "internal/modules/kernel/panel/pkg/modelpackage" / f"zz_{temp_path.name.replace('-', '_')}_test.go"
        if virtual.exists():
            raise ValueError("overlay target already exists")
        overlay = temp_path / "overlay.json"
        overlay.write_text(json.dumps({"Replace": {str(virtual): str(actual)}}), encoding="utf-8")
        assembled_pages, _ = load_application_pages(MODEL_ROOT / "definition/application/pages", read_json)
        pages_file = temp_path / "assembled-pages.json"
        pages_file.write_text(json.dumps(assembled_pages, ensure_ascii=False), encoding="utf-8")
        env = dict(
            os.environ,
            GOWORK="off",
            DM_DEFINITION_ROOT=str(MODEL_ROOT),
            DM_TOOLING_ROOT=str(ROOT),
            DM_TOOL_OUTPUT=str(output),
            DM_TOOL_MODE=mode,
            MODEL_ASSEMBLED_PAGES=str(pages_file),
        )
        if package:
            env["DM_INSPECT_PACKAGE"] = str(package.expanduser().resolve())
        subprocess.run(
            ["go", "test", "-overlay", str(overlay), "./internal/modules/kernel/panel/pkg/modelpackage", "-run", "^TestDMDefinitionTool$", "-count=1", "-v"],
            cwd=runner,
            env=env,
            check=True,
            timeout=240,
        )
        if before != source_fingerprints():
            raise ValueError("definition/tool source changed during validation")
        report = read_json(output / "source-checks.json")
        report["sourceSHA256"] = before
        report["sourceCommits"] = {
            name: subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=runner if name == "magicRunner" else _workspace_repo(name), text=True).strip()
            for name in ("magicRunner", "magicBase", "magicOrm")
        }
        (output / "source-checks.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        files = {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    return report, files


def write_bundle(destination: Path, files: dict[str, bytes]):
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("output already exists; preserve it and choose a new --output-dir")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir()
    for name, raw in files.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(raw)
    checksum = hashlib.sha256((destination / "package.zip").read_bytes()).hexdigest()
    (destination / "SHA256SUMS").write_text(f"{checksum}  package.zip\n", encoding="utf-8")
    (destination / "README.md").write_text(
        "# 设备管理候选模型包\n\n"
        "- [package.zip](~/dataspace/magicPlatform/apps/models/device-management/package/package.zip)\n"
        "- [source-checks.json](~/dataspace/magicPlatform/apps/models/device-management/package/source-checks.json)\n"
        "- [schema-preflight.json](~/dataspace/magicPlatform/apps/models/device-management/package/schema-preflight.json)\n",
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "build", "inspect"])
    parser.add_argument("--package", type=Path, help="downloaded standard ZIP for inspect")
    parser.add_argument("--output-dir", type=Path, help="new output directory; never overwrites")
    parser.add_argument("--runner-root", type=Path, help="Runner checkout; defaults to workspace sibling")
    args = parser.parse_args()
    if (args.command == "inspect") != bool(args.package):
        parser.error("--package is required only for inspect")
    destination = args.output_dir or (MODEL_ROOT / "package")
    if (args.command == "build" or args.output_dir) and (destination.exists() or destination.is_symlink()):
        parser.error("output already exists; choose a new --output-dir")
    report, files = run(args.command, args.package, args.runner_root)
    if args.command == "build" or (args.command == "inspect" and args.output_dir):
        write_bundle(destination, files)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
