#!/usr/bin/env python3
"""Build/check local VMI definitions using the official Runner codec; no HTTP or Live writes."""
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
MODEL_ROOT = resolve_app_model_root("vendor-managed-inventory")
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
BLOCK_KEY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9.-]{0,63}$")
EXPECTED_TEMPLATES = {"inventory-viewer", "warehouse-operator", "store-clerk", "supply-manager", "observation-ops", "inventory-ingestor"}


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
    expected = {
        "supplier", "warehouse", "shelf", "product", "productSpec", "store",
        "storeInventory", "consignmentNote", "stockMovement",
        "replenishmentOrder", "replenishmentLine", "inventoryAlert",
    }
    if {e["name"] for e in entities} != expected or len(entities) != len(expected):
        raise ValueError("expected 12 core VMI business entities")

    expected_members = {"metadata.json", "blocks/index.json"} | page_members
    expected_members.update(f"entities/{name}.json" for name in expected)
    refs = {item["key"]: item["definition"] for item in blocks["definitions"]}
    if refs != {
        "stockMovement.alert": "movement-alert/definition.json",
        "replenishmentLine.alert": "line-alert/definition.json",
        "replenishmentOrder.complete": "order-complete/definition.json",
        "storeInventory.checkReplenishmentNeed": "inventory-replenish-check/definition.json",
        "inventory.scanLowStock": "inventory-low-stock-scan/definition.json",
    }:
        raise ValueError("expected three VMI function blocks (movement-alert, line-alert, order-complete)")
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
    for e in entities:
        if e["version"] != app["version"] or e["pkgPath"] != "/" + app["pkgPrefix"]:
            raise ValueError("entity namespace/version mismatch: " + e["name"])
        caps = {c["key"]: c["enabled"] for c in e["serviceExpose"]["capabilities"]}
        enabled += sum(caps.values())
        blk_keys = {str(blk.get("key") or "") for blk in (e.get("blockInfo") or [])}
        for bk in blk_keys:
            if not BLOCK_KEY_RE.fullmatch(bk):
                raise ValueError(f"invalid block binding key on {e['name']}: {bk!r}")
        if e["name"] == "consignmentNote" and blk_keys != {"codeGenerator", "totalizator", "todo", "operationlog"}:
            raise ValueError(f"consignmentNote missing expected builtin blocks: {sorted(blk_keys)}")
        if e["name"] == "replenishmentOrder" and blk_keys != {"codeGenerator", "operationlog", "todo"}:
            raise ValueError(f"replenishmentOrder missing expected builtin blocks: {sorted(blk_keys)}")
        if e["name"] in ("supplier", "warehouse", "shelf", "product", "productSpec", "store", "storeInventory") and blk_keys != {"operationlog"}:
            raise ValueError(f"{e['name']} missing operationlog block: {sorted(blk_keys)}")
        if e["name"] == "inventoryAlert" and blk_keys:
            raise ValueError(f"inventoryAlert CreateEffect target must have 0 blocks: {sorted(blk_keys)}")
        for act in e.get("writeRules", {}).get("actions", []):
            k = act["key"]
            if not ACTION_KEY_RE.fullmatch(k):
                raise ValueError("invalid action key: " + k)
            if not str(act.get("showName", "")).strip():
                raise ValueError(f"entity action {e['name']}.{k} missing showName")
            declared_action_pairs.append((f"/{app['pkgPrefix']}/{e['name']}", k))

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
        raise ValueError("metadata authorization.templates must match 6 inventory templates")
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
            if template.get("key") in ("warehouse-operator", "supply-manager") and not expected_obs_roles <= roles:
                raise ValueError(f"{template.get('key')} template must include observation reader roles")
        elif template.get("subjectType") == "endpoint":
            bad_roles = sorted(r for r in roles if r.startswith("entity-action-") or r.startswith("app-action-") or r == "application-viewer")
            if bad_roles:
                raise ValueError(f"endpoint template {template.get('key')} cannot include human-only roles: {bad_roles}")

    readiness = read_json(root / "definition/readiness.json")
    total_fields = sum(len(e.get("fields", [])) for e in entities)
    if (
        enabled != readiness["enabledCapabilities"]
        or readiness.get("entityCount") != 12
        or readiness.get("fieldCount") != total_fields
        or total_fields != 222
        or readiness.get("pageCount") != len(pages.get("pages", []))
        or readiness.get("entityActionCount") != len(declared_action_pairs)
        or len(declared_action_pairs) != 29
        or len(templates) != 6
        or readiness["liveReady"]
        or readiness["businessReady"]
    ):
        raise ValueError("capability readiness mismatch")
    if (
        pages.get("navigationMode") != "tree"
        or len(pages.get("navigation", [])) != 5
        or len(pages.get("pages", [])) != 28
        or len(pages.get("dataSources", [])) != 44
    ):
        raise ValueError("pages must declare navigationMode=tree with 5 groups, 28 pages, and 44 dataSources")

    entities_by_name = {e["name"]: e for e in entities}
    ack_action = next(
        (act for act in entities_by_name["inventoryAlert"].get("writeRules", {}).get("actions", []) if act.get("key") == "acknowledge"),
        None,
    )
    if not ack_action or ack_action.get("nonBlankInputs") != ["ackNote"]:
        raise ValueError("inventoryAlert.acknowledge must declare nonBlankInputs=['ackNote']")

    pages_by_key = {pg["key"]: pg for pg in pages.get("pages", [])}
    screen_comps = {c["key"]: c for c in pages_by_key["screen"].get("components", [])}
    screen_shelves = screen_comps.get("screen-shelves", {})
    if "shelfUtilization" not in screen_shelves.get("properties", {}).get("metrics", []):
        raise ValueError("screen-shelves must expose shelfUtilization metric")

    consignment_comps = {c["key"]: c for c in pages_by_key["consignments"].get("components", [])}
    if consignment_comps.get("consignment-detail", {}).get("properties", {}).get("actions") != [
        "consignmentNote.create",
        "consignmentNote.update",
        "consignmentNote.delete",
        "consignmentNote.submit",
        "consignmentNote.complete",
        "consignmentNote.cancel",
    ]:
        raise ValueError("consignment-detail must declare create/update/delete/submit/complete/cancel actions")

    entity_views = pages.get("entityViews", {})
    if "form" in entity_views.get("/inventory/consignmentNote", {}):
        raise ValueError("entityViews[/inventory/consignmentNote] must not define inline form when routing to external pages")

    store_edit_ro = pages_by_key["store-edit"]["components"][0]["properties"].get("readonlyFields", [])
    inventory_edit_ro = pages_by_key["inventory-edit"]["components"][0]["properties"].get("readonlyFields", [])
    if "code" not in store_edit_ro or "skuCode" not in inventory_edit_ro:
        raise ValueError("store-edit and inventory-edit must keep immutable codes in readonlyFields")
    order_lines = next((c for c in pages_by_key["order-detail"].get("components", []) if c.get("key") == "related-order-lines"), None)
    if (
        not order_lines
        or order_lines.get("properties", {}).get("createPage") != "order-line-create"
        or order_lines.get("properties", {}).get("createPrefill") != [{"field": "orderId", "from": "routeRecord", "path": "id"}]
    ):
        raise ValueError("order-detail related-order-lines must wire createPage=order-line-create with routeRecord createPrefill")

    action_managed = {
        "warehouse",
        "shelf",
        "product",
        "productSpec",
        "store",
        "storeInventory",
        "consignmentNote",
        "replenishmentOrder",
        "inventoryAlert",
    }
    for ename, entity_doc in entities_by_name.items():
        ep = f"/{app['pkgPrefix']}/{ename}"
        view_fields = {f["name"]: f for f in entity_views.get(ep, {}).get("fields", [])}
        wr = entity_doc.get("writeRules", {})
        if ename == "inventoryAlert":
            for fname, vf in view_fields.items():
                if not (vf.get("readonly") and vf.get("hiddenInCreate") and vf.get("hiddenInUpdate")):
                    raise ValueError(f"inventoryAlert entityView field {fname} must be readonly and hidden in forms")
        elif ename in action_managed:
            reserved = {"status"}
            for act in wr.get("actions", []):
                if act.get("timeField"):
                    reserved.add(act["timeField"])
                if act.get("subjectField"):
                    reserved.add(act["subjectField"])
                reserved.update(act.get("inputFields") or [])
            for fname in sorted(reserved):
                vf = view_fields.get(fname, {})
                if not (vf.get("readonly") and vf.get("hiddenInCreate") and vf.get("hiddenInUpdate")):
                    raise ValueError(f"{ename}.{fname} must be readonly and hidden in create/update entityViews")
        elif wr.get("appendOnly"):
            for fname, vf in view_fields.items():
                if fname not in ("id", "version") and not vf.get("hiddenInUpdate"):
                    raise ValueError(f"appendOnly {ename}.{fname} must have hiddenInUpdate=true")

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
    with tempfile.TemporaryDirectory(prefix="vendor-managed-inventory-definition-") as temp:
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
            INVENTORY_DEFINITION_ROOT=str(MODEL_ROOT),
            INVENTORY_TOOLING_ROOT=str(ROOT),
            INVENTORY_TOOL_OUTPUT=str(output),
            INVENTORY_TOOL_MODE=mode,
            MODEL_ASSEMBLED_PAGES=str(pages_file),
        )
        if package:
            env["INVENTORY_INSPECT_PACKAGE"] = str(package.expanduser().resolve())
        subprocess.run(
            ["go", "test", "-overlay", str(overlay), "./internal/modules/kernel/panel/pkg/modelpackage", "-run", "^TestVendorManagedInventoryDefinitionTool$", "-count=1", "-v"],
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
        "# 供应商库存与补货管理候选模型包\n\n"
        "- [package.zip](~/dataspace/magicPlatform/apps/models/vendor-managed-inventory/package/package.zip)\n"
        "- [source-checks.json](~/dataspace/magicPlatform/apps/models/vendor-managed-inventory/package/source-checks.json)\n"
        "- [schema-preflight.json](~/dataspace/magicPlatform/apps/models/vendor-managed-inventory/package/schema-preflight.json)\n",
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
