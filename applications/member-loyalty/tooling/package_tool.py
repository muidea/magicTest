#!/usr/bin/env python3
"""Build/check local member-loyalty definitions using the official Runner codec; no HTTP or Live writes."""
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
MODEL_ROOT = resolve_app_model_root("member-loyalty")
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
EXPECTED_TEMPLATES = {"loyalty-viewer", "loyalty-clerk", "loyalty-manager", "observation-ops", "loyalty-ingestor"}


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
    expected = {"partner", "member", "rewardPolicy", "loyaltyOrderSync", "creditReward", "creditLedger", "creditReport"}
    if {e["name"] for e in entities} != expected or len(entities) != len(expected):
        raise ValueError("expected 7 member-loyalty business entities")

    expected_members = {"metadata.json", "blocks/index.json"} | page_members
    expected_members.update(f"entities/{name}.json" for name in expected)
    refs = {item["key"]: item["definition"] for item in blocks["definitions"]}
    expected_blocks = {
        "loyalty.calculateReward": "order-reward/definition.json",
        "loyalty.applyRewardAction": "reward-action/definition.json",
        "member.recalcTierPreview": "member-tier-preview/definition.json",
        "loyalty.summarizePendingRewards": "reward-summary/definition.json",
        "member.adjustPoints": "member-adjust-points/definition.json",
        "creditReport.recompute": "report-recompute/definition.json",
    }
    if refs != expected_blocks:
        raise ValueError(f"expected member-loyalty blocks {sorted(expected_blocks)}, got {sorted(refs)}")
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
        if e["name"] == "member" and blk_keys != {"codeGenerator", "masking", "operationlog"}:
            raise ValueError(f"member missing expected builtin blocks: {sorted(blk_keys)}")
        if e["name"] == "creditLedger" and blk_keys != {"codeGenerator", "totalizator", "operationlog"}:
            raise ValueError(f"creditLedger missing expected builtin blocks: {sorted(blk_keys)}")
        if e["name"] in ("partner", "rewardPolicy") and "operationlog" not in blk_keys:
            raise ValueError(f"{e['name']} missing expected operationlog block: {sorted(blk_keys)}")
        if e["name"] == "creditReport" and not {"codeGenerator", "operationlog", "todo"}.issubset(blk_keys):
            raise ValueError(f"{e['name']} missing expected codeGenerator/operationlog/todo blocks: {sorted(blk_keys)}")
        for act in e.get("writeRules", {}).get("actions", []):
            k = act["key"]
            if not ACTION_KEY_RE.fullmatch(k):
                raise ValueError("invalid action key: " + k)
            if not str(act.get("showName", "")).strip():
                raise ValueError(f"entity action {e['name']}.{k} missing showName")
            declared_action_pairs.append((f"/{app['pkgPrefix']}/{e['name']}", k))

    for ds in pages.get("dataSources", []):
        if ds.get("entity") == f"/{app['pkgPrefix']}/member" and ds.get("mode") in ("aggregate", "group", "time-bucket"):
            raise ValueError("masked entity member cannot use aggregate/group/time-bucket dataSource: " + ds["key"])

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
        raise ValueError("metadata authorization.templates must match 5 member-loyalty templates")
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
        elif template.get("subjectType") == "endpoint":
            bad_roles = sorted(r for r in roles if r.startswith("entity-action-") or r.startswith("app-action-") or r == "application-viewer")
            if bad_roles:
                raise ValueError(f"endpoint template {template.get('key')} cannot include human-only roles: {bad_roles}")

    readiness = read_json(root / "definition/readiness.json")
    total_fields = sum(len(e.get("fields", [])) for e in entities)
    if (
        enabled != readiness["enabledCapabilities"]
        or readiness.get("entityCount") != 7
        or readiness.get("fieldCount") != total_fields
        or total_fields != 115
        or readiness.get("pageCount") != len(pages.get("pages", []))
        or readiness.get("entityActionCount") != len(declared_action_pairs)
        or len(declared_action_pairs) != 15
        or len(templates) != 5
        or readiness["liveReady"]
        or readiness["businessReady"]
    ):
        raise ValueError("capability readiness mismatch")
    if (
        pages.get("navigationMode") != "tree"
        or len(pages.get("navigation", [])) != 4
        or len(pages.get("pages", [])) != 14
        or len(pages.get("dataSources", [])) != 20
    ):
        raise ValueError("pages must declare navigationMode=tree with 4 groups, 14 pages, and 20 dataSources")

    entities_by_name = {e["name"]: e for e in entities}
    order_sync_wr = entities_by_name["loyaltyOrderSync"].get("writeRules", {})
    if order_sync_wr.get("notFuture") != ["occurredAt"] or set(order_sync_wr.get("nonBlank") or []) != {"syncNo", "externalStoreCode", "externalOrderNo"}:
        raise ValueError("loyaltyOrderSync must enforce notFuture=['occurredAt'] and required nonBlank fields")
    ledger_wr = entities_by_name["creditLedger"].get("writeRules", {})
    if ledger_wr.get("notFuture") != ["occurredAt"] or set(ledger_wr.get("nonBlank") or []) != {"entryNo", "reason"}:
        raise ValueError("creditLedger must enforce notFuture=['occurredAt'] and required nonBlank fields")
    reward_wr = entities_by_name["creditReward"].get("writeRules", {})
    if set(reward_wr.get("nonBlank") or []) != {"rewardCode", "externalStoreCode", "externalOrderNo", "message"}:
        raise ValueError("creditReward must declare nonBlank text fields")
    adjust_pts = next((a for a in entities_by_name["member"].get("writeRules", {}).get("actions", []) if a.get("key") == "adjust-points"), None)
    if not adjust_pts or adjust_pts.get("from") != "active":
        raise ValueError("member.adjust-points must gate from='active'")
    recompute_rep = next((a for a in entities_by_name["creditReport"].get("writeRules", {}).get("actions", []) if a.get("key") == "recompute"), None)
    if not recompute_rep or recompute_rep.get("from") != "open":
        raise ValueError("creditReport.recompute must gate from='open'")
    member_ref = next((r for r in ledger_wr.get("references", []) if r.get("field") == "memberId"), None)
    if not member_ref or set(member_ref.get("allowed") or []) != {"active", "frozen", "closed"}:
        raise ValueError("creditLedger.memberId must allow active/frozen/closed so reward void reversals succeed")

    pages_by_key = {pg["key"]: pg for pg in pages.get("pages", [])}
    if "partner-detail" in pages_by_key:
        raise ValueError("orphan partner-detail page must not remain")
    for form_page, expected_ro in (
        ("member-edit", {"memberNo", "pointsBalance", "status", "version"}),
        ("policy-form", {"status", "version"}),
        ("report-form", {"status", "version"}),
    ):
        ro = set(pages_by_key[form_page]["components"][0]["properties"].get("readonlyFields") or [])
        if not expected_ro.issubset(ro):
            raise ValueError(f"{form_page} missing readonlyFields {sorted(expected_ro)}: got {sorted(ro)}")

    entity_views = pages.get("entityViews", {})
    action_managed = {"member", "partner", "rewardPolicy", "creditReward", "creditReport"}
    for ename, entity_doc in entities_by_name.items():
        ep = f"/{app['pkgPrefix']}/{ename}"
        view_fields = {f["name"]: f for f in entity_views.get(ep, {}).get("fields", [])}
        wr = entity_doc.get("writeRules", {})
        if ename == "creditReward":
            for fname, vf in view_fields.items():
                if not (vf.get("readonly") and vf.get("hiddenInCreate") and vf.get("hiddenInUpdate")):
                    raise ValueError(f"creditReward entityView field {fname} must be readonly and hidden in forms")
        elif ename in action_managed:
            reserved = {"status"}
            for comp_field in (wr.get("computed") or []):
                if comp_field.get("targetField"):
                    reserved.add(comp_field["targetField"])
            audit_cfg = wr.get("audit") or {}
            for ak in ("createdAtField", "createdByField", "updatedAtField", "updatedByField"):
                if audit_cfg.get(ak):
                    reserved.add(audit_cfg[ak])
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
    with tempfile.TemporaryDirectory(prefix="ml-definition-") as temp:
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
            ML_DEFINITION_ROOT=str(MODEL_ROOT),
            ML_TOOLING_ROOT=str(ROOT),
            ML_TOOL_OUTPUT=str(output),
            ML_TOOL_MODE=mode,
            MODEL_ASSEMBLED_PAGES=str(pages_file),
        )
        if package:
            env["ML_INSPECT_PACKAGE"] = str(package.expanduser().resolve())
        subprocess.run(
            ["go", "test", "-overlay", str(overlay), "./internal/modules/kernel/panel/pkg/modelpackage", "-run", "^TestMemberLoyaltyDefinitionTool$", "-count=1", "-v"],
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
        "# 渠道会员积分中心候选模型包\n\n"
        "- [package.zip](~/dataspace/magicPlatform/apps/models/member-loyalty/package/package.zip)\n"
        "- [source-checks.json](~/dataspace/magicPlatform/apps/models/member-loyalty/package/source-checks.json)\n"
        "- [schema-preflight.json](~/dataspace/magicPlatform/apps/models/member-loyalty/package/schema-preflight.json)\n",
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
