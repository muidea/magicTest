#!/usr/bin/env python3
"""Validate chess-room-booking sources via magicRunner official modelpackage codec and build packages."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import load_application_pages, resolve_app_model_root, resolve_workspace_root

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root('chess-room-booking')
WORKSPACE = resolve_workspace_root()


def _workspace_repo(name: str) -> Path:
    direct = WORKSPACE / name
    if direct.is_dir():
        return direct
    lower = WORKSPACE / name.lower()
    if lower.is_dir():
        return lower
    return direct
REQUIRED_BLOCKS = {
    'bookingIntake.occupancy',
    'bookingIntake.event',
    'bookingOrder.recordEvent',
    'room.checkAvailability',
    'bookingOrder.auditPending',
}
REQUIRED_ASSETS = {
    'appearance-canvas': 'assets/appearance-canvas.png',
    'appearance-component': 'assets/appearance-component.jpg',
    'appearance-screen': 'assets/appearance-screen.png',
    'appearance-screen-component': 'assets/appearance-screen-component.jpg',
}
RESERVED_CATALOGS = {'', 'system', 'builtin', 'internal', 'inner'}
EXPECTED_ACTIONS = {
    ('bookingOrder', 'confirm'),
    ('bookingOrder', 'reject'),
    ('bookingOrder', 'expire'),
    ('bookingOrder', 'check-in'),
    ('bookingOrder', 'complete'),
    ('bookingOrder', 'mark-no-show'),
    ('bookingOrder', 'cancel-by-customer'),
    ('bookingOrder', 'cancel-by-merchant'),
    ('complaint', 'start-processing'),
    ('complaint', 'resolve'),
    ('complaint', 'close'),
    ('merchant', 'approve'),
    ('merchant', 'reject'),
    ('merchant', 'suspend'),
    ('merchant', 'resume'),
    ('merchant', 'close'),
    ('store', 'suspend'),
    ('store', 'resume'),
    ('store', 'close'),
    ('room', 'enter-maintenance'),
    ('room', 'finish-maintenance'),
    ('room', 'suspend'),
    ('room', 'resume'),
    ('room', 'close'),
    ('room', 'check-availability'),
}
EXPECTED_BUILTIN_DIGEST = 'sha256:b53d05b2fb0a50b6199273f81a3e736b74b244ddd670d4d2d26abb39a0060367'


def read_json(path):
    def check_unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate JSON key: ' + key)
            result[key] = value
        return result
    return json.loads(path.read_text(), object_pairs_hook=check_unique)


def action_role_key(entity, action):
    return 'entity-action-' + hashlib.sha256(f'/apps/entity-actions/chessRoomBooking/{entity}/{action}'.encode()).hexdigest()


def validate_source(root=MODEL_ROOT):
    root = Path(root)
    profile = read_json(root / 'definition/profile.json')
    if profile.get('applicationKey') != 'chess-room-booking':
        raise ValueError('unexpected applicationKey in profile.json')
    meta = read_json(root / 'definition/application/metadata.json')
    catalog = meta.get('catalog')
    if not isinstance(catalog, str) or not catalog.strip() or catalog.strip().lower() in RESERVED_CATALOGS:
        raise ValueError('metadata.catalog must be a non-empty non-reserved display catalog')
    pages, _ = load_application_pages(root / 'definition/application/pages', read_json)
    if pages.get('schemaVersion') != 'magic.application-ui/v1' or pages.get('applicationUuid') != meta['uuid']:
        raise ValueError('page definition metadata mismatch')
    if not any(f.get('from') == 'route' for comp in pages.get('pages', []) for f in comp.get('parameters', {}).values()) and not any(
        comp.get('parameters', {}).get('id', {}).get('from') == 'route'
        for p in pages.get('pages', []) for comp in p.get('components', [])
    ):
        raise ValueError('detail/editor route parameter mapping missing')

    entities = [read_json(p) for p in sorted((root / 'definition/application/entities').glob('*.json'))]
    names = {e['name'] for e in entities}
    if len(entities) != 13 or 'bookingSample' in names or 'bookingIntake' not in names:
        raise ValueError('expected 13 entities with bookingIntake (no bookingSample)')

    blocks_index = read_json(root / 'definition/application/blocks/index.json')
    if {b['key'] for b in blocks_index['definitions']} != REQUIRED_BLOCKS:
        raise ValueError('block index mismatch')
    block_files = {p.relative_to(root / 'definition/application/blocks').as_posix()
                   for p in (root / 'definition/application/blocks').rglob('*') if p.is_file()}
    expected_block_files = {'index.json'}
    for item in blocks_index['definitions']:
        defn_rel = item['definition']
        defn = read_json(root / 'definition/application/blocks' / defn_rel)
        expected_block_files.add(defn_rel)
        expected_block_files.update(defn['sourceFiles'])
        for rel in defn['sourceFiles']:
            if not (root / 'definition/application/blocks' / rel).read_text().strip():
                raise ValueError('empty Go file in block ' + item['key'])
    if block_files != expected_block_files:
        raise ValueError('unexpected extra/missing file in blocks directory')

    assets_index = read_json(root / 'definition/assets/index.json')
    if assets_index.get('schemaVersion') != 'magic.application-assets/v1' or len(assets_index.get('files', [])) != len(REQUIRED_ASSETS):
        raise ValueError('assets manifest mismatch')
    if {item['key']: item['path'] for item in assets_index['files']} != REQUIRED_ASSETS:
        raise ValueError('assets keys or paths mismatch')
    for rel in REQUIRED_ASSETS.values():
        asset_path = root / 'definition' / rel
        if not asset_path.is_file() or asset_path.stat().st_size == 0:
            raise ValueError('missing asset file: ' + rel)

    auth = meta.get('authorization', {})
    if auth.get('apiVersion') != 'magic.application-authorization/v1' or auth.get('builtinContractDigest') != EXPECTED_BUILTIN_DIGEST:
        raise ValueError('authorization builtinContractDigest mismatch')
    expected_obs_perms = {
        ('builtin-operation-logs.read', 4),
        ('builtin-counters.read', 4),
        ('builtin-todos.read', 4),
    }
    declared_perms = {(item.get('key'), item.get('permission')) for item in auth.get('permissions', [])}
    if declared_perms != expected_obs_perms:
        raise ValueError('authorization permissions must declare canonical observation read permissions')
    declared_actions = {(item['entity'].rsplit('/', 1)[-1], item['action']) for item in auth.get('entityActions', [])}
    if declared_actions != EXPECTED_ACTIONS or len(auth.get('entityActions', [])) != 25:
        raise ValueError('authorization entityActions must declare all 25 entity actions')
    expected_app_actions = sorted(
        [{'action': a['key']} for a in (meta.get('actions') or [])],
        key=lambda item: f"/apps/app-actions/{item['action']}",
    )
    for app_act in meta.get('actions') or []:
        if not app_act.get('key') or not str(app_act.get('showName', '')).strip():
            raise ValueError(f"invalid application action or missing showName: {app_act!r}")
    if (auth.get('appActions') or []) != expected_app_actions:
        raise ValueError('authorization appActions does not match metadata actions')
    templates = {item['key']: item for item in auth.get('templates', [])}
    if set(templates) != {'analyst', 'frontdesk', 'store-manager', 'platform-ops', 'observation-ops', 'channel-ingestor'}:
        raise ValueError('authorization template keys mismatch')
    for acct_key in ('analyst', 'frontdesk', 'store-manager', 'platform-ops'):
        tpl = templates[acct_key]
        if tpl.get('subjectType') != 'account' or 'application-viewer' not in tpl.get('roleKeys', []):
            raise ValueError('human account template requires application-viewer: ' + acct_key)
        if 'application-data-read' in tpl.get('roleKeys', []):
            raise ValueError('human account template must not use raw application-data-read: ' + acct_key)
    all_action_roles = {action_role_key(e, a) for e, a in EXPECTED_ACTIONS}
    if not all_action_roles <= set(templates['platform-ops']['roleKeys']):
        raise ValueError('platform-ops template must include all 25 entity action roles')
    obs_tpl = templates['observation-ops']
    expected_obs_roles = {
        'application-operation-logs-reader',
        'application-counters-reader',
        'application-todos-reader',
    }
    if (
        obs_tpl.get('scene') != 'usage'
        or obs_tpl.get('subjectType') != 'account'
        or set(obs_tpl.get('roleKeys', [])) != (expected_obs_roles | {'application-viewer'})
    ):
        raise ValueError('observation-ops usage account template mismatch')
    if 'application-data-write' not in templates['frontdesk'].get('roleKeys', []):
        raise ValueError('frontdesk template must include application-data-write')
    for mgr_key in ('store-manager', 'platform-ops'):
        if not expected_obs_roles <= set(templates[mgr_key].get('roleKeys', [])):
            raise ValueError(f'{mgr_key} template must include observation reader roles')
    ingestor = templates['channel-ingestor']
    if ingestor.get('subjectType') != 'endpoint' or set(ingestor.get('roleKeys', [])) != {'application-data-read', 'application-data-write'}:
        raise ValueError('channel-ingestor endpoint template mismatch')
    bad_ep_roles = sorted(r for r in ingestor.get('roleKeys', []) if r.startswith('entity-action-') or r.startswith('app-action-'))
    if bad_ep_roles:
        raise ValueError('endpoint template cannot include human action roles')

    mutable_update = {'merchant', 'store', 'room', 'openingException', 'customerProfile', 'staffAssignment', 'complaint'}
    mutable_delete = {'openingException', 'staffAssignment'}
    enabled = 0
    action_pattern = re.compile(r'^[a-z][a-z0-9-]*$')
    for e in entities:
        name = e['name']
        caps = {c['key']: c['enabled'] for c in e['serviceExpose']['capabilities']}
        expected_caps = {
            'query': True,
            'get': True,
            'create': name not in {'roomOccupancy', 'orderEvent'},
            'update': name in mutable_update,
            'delete': name in mutable_delete,
        }
        if caps != expected_caps:
            raise ValueError('serviceExpose gate mismatch on ' + name)
        enabled += sum(1 for v in caps.values() if v)
        wr = e.get('writeRules', {})
        if not wr.get('appendOnly') and name in {'bookingRule', 'bookingIntake', 'roomOccupancy', 'orderEvent', 'complaintEntry'}:
            raise ValueError('appendOnly must remain true on ' + name)
        if name in {'roomOccupancy', 'orderEvent'} and e.get('blockInfo'):
            raise ValueError('CreateEffect target entity cannot declare blockInfo: ' + name)
        for act in wr.get('actions', []):
            if not action_pattern.fullmatch(act.get('key', '')):
                raise ValueError('invalid action key on ' + name)
            if not str(act.get('showName', '')).strip():
                raise ValueError(f'entity action {name}.{act.get("key")} missing showName')
        if name == 'customerProfile':
            masks = [b for b in e.get('blockInfo', []) if b.get('key') == 'masking']
            if not masks:
                raise ValueError('customerProfile requires masking block')
            for ds in pages.get('dataSources', []):
                if ds['entity'] == '/chessRoomBooking/customerProfile' and ds['mode'] in ('aggregate', 'group', 'time-bucket'):
                    raise ValueError('masked entity cannot use aggregate/group dataSource')

    from admission_contract import validate_contract
    validate_contract(entities)
    staff = next(e for e in entities if e['name'] == 'staffAssignment')
    stores = next(f for f in staff['fields'] if f['name'] == 'storeIds')
    if not stores['type']['elemType'] or 'req' not in stores['spec']['constraint'].split(','):
        raise ValueError('staff required multi-reference contract must be preserved')
    store_entity = next(e for e in entities if e['name'] == 'store')
    store_codegen = next((b for b in store_entity.get('blockInfo', []) if b.get('key') == 'codeGenerator'), None)
    if not store_codegen or ((store_codegen.get('stageInfo') or {}).get('functions') or {}).get('insert', {}).get('bindField') != 'code':
        raise ValueError('store.code requires codeGenerator insert block binding')
    store_tz = next((f for f in store_entity.get('fields', []) if f.get('name') == 'timeZone'), None)
    tz_in = next((d for d in (store_tz or {}).get('spec', {}).get('constraint', '').split(',') if d.startswith('in=')), '')
    tz_choices = set(tz_in[3:].split(':')) if tz_in else set()
    if not store_tz or store_tz.get('spec', {}).get('defaultValue') != 'Asia/Shanghai' or not {'Asia/Shanghai', 'Asia/Tokyo'} <= tz_choices:
        raise ValueError('store.timeZone must default to Asia/Shanghai with IANA enum choices')
    store_view_fields = {f['name']: f for f in pages['entityViews'].get('/chessRoomBooking/store', {}).get('fields', [])}
    store_code_view = store_view_fields.get('code') or {}
    if not (store_code_view.get('readonly') and store_code_view.get('hiddenInCreate') and store_code_view.get('hiddenInUpdate')):
        raise ValueError('store.code entityView must remain readonly and hidden in forms')
    store_tz_view = store_view_fields.get('timeZone') or {}
    tz_opt_values = {opt.get('value') for opt in store_tz_view.get('options') or [] if isinstance(opt, dict)}
    if store_tz_view.get('widget') != 'select' or not {'Asia/Shanghai', 'Asia/Tokyo'} <= tz_opt_values:
        raise ValueError('store.timeZone entityView must configure select options')
    readiness = read_json(root / 'definition/readiness.json')
    if enabled != 46 or readiness['enabledCapabilities'] != enabled or readiness['plannedCapabilities'] != 46 or readiness['liveReady'] or readiness['businessReady'] or readiness['gatedCreates'] != {}:
        raise ValueError('capability readiness mismatch')

    if pages.get('navigationMode') != 'tree' or len(pages.get('navigation', [])) != 5:
        raise ValueError('pages must declare navigationMode=tree with 5 groups')
    if len(pages.get('pages', [])) != 26 or len(pages.get('dataSources', [])) != 57:
        raise ValueError('pages must declare 26 pages and 57 dataSources')
    if '/chessRoomBooking/bookingIntake' not in pages.get('entityViews', {}):
        raise ValueError('entityViews must include bookingIntake')
    if sum(len(e.get('fields', [])) for e in entities) != 254:
        raise ValueError('entities must preserve 254 fields total')
    booking_order = next(e for e in entities if e['name'] == 'bookingOrder')
    bo_wr = booking_order.get('writeRules', {})
    if not bo_wr.get('computed') or not bo_wr.get('nonOverlapping'):
        raise ValueError('bookingOrder must declare computed and nonOverlapping writeRules')
    if not all(a.get('scriptEffect') for a in bo_wr.get('actions', [])):
        raise ValueError('bookingOrder actions must bind scriptEffect')
    if not pages.get('actions'):
        raise ValueError('interactive workbench must declare page actions')
    pages_by_key = {pg['key']: pg for pg in pages['pages']}
    expected_detail_actions = {
        ('order-detail', 'summary-bookingOrder'): {f'bookingOrder.{a}' for _, a in {x for x in EXPECTED_ACTIONS if x[0] == 'bookingOrder'}},
        ('complaint-detail', 'summary-complaint'): {'complaint.start-processing', 'complaint.resolve', 'complaint.close'},
        ('store-detail', 'summary-store'): {'store.suspend', 'store.resume', 'store.close'},
        ('room-detail', 'summary-room'): {'room.enter-maintenance', 'room.finish-maintenance', 'room.check-availability', 'room.suspend', 'room.resume', 'room.close'},
        ('merchant-detail', 'summary-merchant'): {'merchant.approve', 'merchant.reject', 'merchant.suspend', 'merchant.resume', 'merchant.close'},
        ('booking-rules', 'exception-detail'): {'openingException.create', 'openingException.update', 'openingException.delete'},
        ('staff', 'staff-detail'): {'staffAssignment.create', 'staffAssignment.update', 'staffAssignment.delete'},
    }
    if not any(c.get('type') == 'schedule-board' for c in (pages_by_key.get('schedule') or {}).get('components', [])):
        raise ValueError('schedule page missing schedule-board component')
    if not any(c.get('type') == 'time-series-chart' for c in (pages_by_key.get('overview') or {}).get('components', [])):
        raise ValueError('overview page missing time-series-chart component')
    for (page_key, comp_key), req_actions in expected_detail_actions.items():
        pg = pages_by_key.get(page_key)
        comp = next((c for c in (pg or {}).get('components', []) if c.get('key') == comp_key), None)
        if not comp or set(comp.get('properties', {}).get('actions', [])) != req_actions:
            raise ValueError(f'page detail/selected action closure mismatch on {page_key}.{comp_key}')
    for pg in pages['pages']:
        if any(marker in pg.get('title', '') for marker in ('（验证）', '布局核对', '边界')):
            raise ValueError('internal verification wording remains in page title: ' + pg['key'])
    required_writable_view_fields = {
        '/chessRoomBooking/merchant': ('code', 'name', 'contactRef'),
        '/chessRoomBooking/complaint': ('category', 'summary'),
        '/chessRoomBooking/openingException': ('localDate', 'effect', 'reason'),
    }
    for ek, fnames in required_writable_view_fields.items():
        ev_fields = {f['name']: f for f in pages['entityViews'].get(ek, {}).get('fields', [])}
        for fname in fnames:
            meta = ev_fields.get(fname)
            if not meta or meta.get('readonly') or meta.get('hiddenInCreate'):
                raise ValueError(f'entityView writable form field cannot be readonly/hiddenInCreate: {ek}.{fname}')
    for ek, view in pages['entityViews'].items():
        name = ek.rsplit('/', 1)[-1]
        expected_caps = {
            'query': True,
            'get': True,
            'create': name not in {'roomOccupancy', 'orderEvent'},
            'update': name in mutable_update,
            'delete': name in mutable_delete,
        }
        if view.get('capabilities') != expected_caps:
            raise ValueError('page entityView capabilities mismatch: ' + ek)
    for detail_key in ('merchant-detail', 'store-detail', 'room-detail', 'order-detail', 'complaint-detail'):
        if not any(c.get('type') == 'record-audit-log' for c in pages_by_key[detail_key].get('components', [])):
            raise ValueError(f'{detail_key} must embed record-audit-log')
    complaint_entries = next((c for c in pages_by_key['complaint-detail'].get('components', []) if c.get('key') == 'related-complaint-entries'), None)
    if (
        not complaint_entries
        or complaint_entries.get('properties', {}).get('createPage') != 'complaint-entry-create'
        or complaint_entries.get('properties', {}).get('createPrefill') != [{'field': 'complaintId', 'from': 'routeRecord', 'path': 'id'}]
    ):
        raise ValueError('complaint-detail related-complaint-entries must wire createPage=complaint-entry-create with routeRecord createPrefill')
    return profile


def source_fingerprints():
    result = {}
    for p in sorted((MODEL_ROOT / 'definition').rglob('*')):
        if p.is_file():
            result[p.relative_to(MODEL_ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    local_files = sorted((ROOT / 'tooling').glob('*.py')) + sorted((ROOT / 'fixtures').glob('*.json'))
    local_files += [ROOT / 'tooling/package_codec_test.go.txt'] + sorted((ROOT / 'tooling/testdata').glob('*.json'))
    for p in local_files:
        if p.is_file():
            result[p.relative_to(ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def run(mode, package=None, runner=None):
    validate_source()
    runner = (runner or _workspace_repo('magicRunner')).expanduser().resolve()
    before = source_fingerprints()
    template = ROOT / 'tooling/package_codec_test.go.txt'
    with tempfile.TemporaryDirectory(prefix='chess-definition-') as temp:
        temp = Path(temp)
        output = temp / 'result'
        actual = temp / 'definition_test.go'
        actual.write_bytes(template.read_bytes())
        virtual = runner / 'internal/modules/kernel/panel/pkg/modelpackage' / f'zz_{temp.name.replace("-", "_")}_test.go'
        if virtual.exists():
            raise ValueError('overlay target already exists')
        overlay = temp / 'overlay.json'
        overlay.write_text(json.dumps({'Replace': {str(virtual): str(actual)}}))
        assembled_pages, _ = load_application_pages(MODEL_ROOT / 'definition/application/pages', read_json)
        pages_file = temp / 'assembled-pages.json'
        pages_file.write_text(json.dumps(assembled_pages, ensure_ascii=False), encoding='utf-8')
        env = dict(os.environ, GOWORK='off', CHESS_DEFINITION_ROOT=str(MODEL_ROOT),
                   CHESS_TOOLING_ROOT=str(ROOT), CHESS_TOOL_OUTPUT=str(output), CHESS_TOOL_MODE=mode,
                   MODEL_ASSEMBLED_PAGES=str(pages_file))
        if package:
            env['CHESS_INSPECT_PACKAGE'] = str(package.expanduser().resolve())
        subprocess.run(['go', 'test', '-overlay', str(overlay),
                        './internal/modules/kernel/panel/pkg/modelpackage',
                        '-run', '^TestChessRoomDefinitionTool$', '-count=1', '-v'],
                       cwd=runner, env=env, check=True, timeout=240)
        if before != source_fingerprints():
            raise ValueError('definition/tool source changed during validation')
        report = read_json(output / 'source-checks.json')
        report['sourceSHA256'] = before
        report['sourceCommits'] = {name: subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=runner if name == 'magicRunner' else _workspace_repo(name), text=True).strip()
                                   for name in ('magicRunner', 'magicBase', 'magicOrm')}
        report['publishPreflight'] = 'not-run'
        (output / 'source-checks.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        files = {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob('*') if p.is_file()}
    return report, files


def write_bundle(destination, files):
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError('output already exists; preserve it and choose a new --output-dir')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir()
    for name, raw in files.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(raw)
    zip_path = destination / 'package.zip'
    checksum = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (destination / 'SHA256SUMS').write_text(f'{checksum}  package.zip\n')
    (destination / 'README.md').write_text(
        '# 棋牌室多商户预订候选模型包\n\n'
        '- [package.zip](~/dataspace/magicPlatform/apps/models/chess-room-booking/package/package.zip)\n'
        '- [source-checks.json](~/dataspace/magicPlatform/apps/models/chess-room-booking/package/source-checks.json)\n'
        '- [schema-preflight.json](~/dataspace/magicPlatform/apps/models/chess-room-booking/package/schema-preflight.json)\n',
        encoding='utf-8',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['check', 'build', 'inspect'])
    parser.add_argument('--package', type=Path, help='downloaded standard ZIP for inspect')
    parser.add_argument('--output-dir', type=Path, help='new output directory; never overwrites')
    parser.add_argument('--runner-root', type=Path, help='Runner checkout; defaults to workspace sibling')
    parser.add_argument('--report', type=Path, help='save JSON evidence to a new file without retaining another bundle')
    args = parser.parse_args()
    if (args.command == 'inspect') != bool(args.package):
        parser.error('--package is required only for inspect')
    if args.command == 'check' and args.output_dir:
        parser.error('check prints evidence only; use build to retain a bundle')
    destination = args.output_dir or MODEL_ROOT / 'package'
    if (args.command == 'build' or args.output_dir) and (destination.expanduser().exists() or destination.expanduser().is_symlink()):
        parser.error('output already exists; choose a new --output-dir')
    if args.report and (args.report.expanduser().exists() or args.report.expanduser().is_symlink()):
        parser.error('report already exists; choose a new --report')
    report, files = run(args.command, args.package, args.runner_root)
    if args.command == 'build':
        write_bundle(destination, files)
    elif args.command == 'inspect' and args.output_dir:
        write_bundle(args.output_dir, files)
    if args.report:
        target = args.report.expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x') as stream:
            stream.write(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
