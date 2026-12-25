#!/usr/bin/env python3
"""Validate the decomposed device-management model & threshold fixtures offline."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import package_tool
from common.platform_paths import load_application_pages, resolve_app_model_root


def validate(definition_root, fixture_root=None):
    definition_root = Path(definition_root)
    fixture_root = Path(fixture_root or (Path(__file__).resolve().parents[1]))
    package_tool.validate_source(definition_root)
    read = lambda name: json.loads((definition_root / name).read_text(encoding='utf-8'))
    read_fixture = lambda name: json.loads((fixture_root / name).read_text(encoding='utf-8'))

    app = read('definition/application/metadata.json')
    catalog = str(app.get('catalog', '')).strip()
    if not catalog or catalog.lower() == 'inner':
        raise ValueError('application catalog must be non-empty and not inner')

    fixture = read_fixture('fixtures/threshold-v3/cases.json')
    bootstrap = read_fixture('fixtures/threshold-v3/bootstrap.json')
    entities = {
        p.stem: read(f'definition/application/entities/{p.name}')
        for p in sorted((definition_root / 'definition/application/entities').glob('*.json'))
    }
    telemetry = entities['telemetry']
    telemetry_blocks = telemetry.get('blockInfo') or []
    if len(telemetry_blocks) != 2 or telemetry_blocks[0].get('scriptKey') != 'telemetry.evaluateThresholds' or telemetry_blocks[1].get('scriptKey') != 'telemetry.heartbeat':
        raise ValueError('telemetry must contain telemetry.evaluateThresholds and telemetry.heartbeat bindings')
    insert_fn = telemetry_blocks[0]['stageInfo']['functions']['insert']
    if insert_fn['input'].get('rules') != fixture['rules']:
        raise ValueError('telemetry binding rules and threshold fixture rules disagree')

    block = read('definition/application/blocks/telemetry-threshold/definition.json')
    inputs = {parameter['name']: parameter for parameter in block['inputs']}
    sample = next(case for case in fixture['liveSequence'] if case['key'] == 'multi-high')
    if inputs['record'].get('example') != sample['record'] or inputs['rules'].get('example') != fixture['rules']:
        raise ValueError('debug examples must match the frozen multi-high fixture and rules')
    if any('default' in parameter for parameter in block['inputs'] + block['outputs']):
        raise ValueError('debug examples must not become execution defaults')
    if telemetry.get('uniqueConstraints') != [
        {'name': 'uq_dm_telemetry_device_sampled', 'fields': ['device', 'sampledAt']}
    ]:
        raise ValueError('sample identity must have a declared unique constraint')

    if any(c['key'] == 'create' and c['enabled'] for c in entities['alarm']['serviceExpose']['capabilities']):
        raise ValueError('new scenario must not expose alarm creation')
    expected_matrix = {
        'location': dict(query=True, get=True, create=True, update=True, delete=True),
        'category': dict(query=True, get=True, create=True, update=True, delete=True),
        'device': dict(query=True, get=True, create=True, update=True, delete=True),
        'telemetry': dict(query=True, get=True, create=True, update=False, delete=False),
        'alarm': dict(query=True, get=True, create=False, update=False, delete=False),
        'maintenance': dict(query=True, get=True, create=True, update=True, delete=False),
    }
    capabilities = 0
    for name, entity in entities.items():
        caps = {c['key']: bool(c.get('enabled')) for c in entity['serviceExpose']['capabilities']}
        if not entity['serviceExpose']['enabled'] or caps != expected_matrix[name]:
            raise ValueError(f'unexpected serviceExpose matrix for {name}: {caps}')
        capabilities += sum(caps.values())
    if capabilities != 24:
        raise ValueError(f'expected 24 standard exposed operations, got {capabilities}')
    if len(fixture['liveSequence']) != 10 or sum(len(c['expected']) for c in fixture['liveSequence']) != 9:
        raise ValueError('fixture must retain 10 samples and 9 derived alarms')
    if any(len(bootstrap[key]) != fixture['expectedLive'][key] for key in ('location', 'category', 'device', 'maintenance')) or bootstrap['alarm']:
        raise ValueError('bootstrap must have 3/1/1/0 records and no injected alarms')
    maint_rules = entities['maintenance'].get('writeRules') or {}
    if {a.get('key') for a in maint_rules.get('assertions') or []} != {'alarm-matches-device'}:
        raise ValueError('maintenance must enforce alarm-matches-device assertion')
    if not {'completed-after-performed', 'completed-required-on-finish', 'completed-absent-when-open'} <= {c.get('key') for c in maint_rules.get('checks') or []}:
        raise ValueError('maintenance must enforce completedAt checks')
    pages, _ = load_application_pages(
        definition_root / 'definition/application/pages',
        lambda path: json.loads(path.read_text(encoding='utf-8')),
    )
    if len(pages.get('pages') or []) != 12 or len(pages.get('dataSources') or []) != 15:
        raise ValueError('expected 12 pages and 15 dataSources')
    return {
        'entities': len(entities),
        'fields': sum(len(e['fields']) for e in entities.values()),
        'pages': len(pages['pages']),
        'dataSources': len(pages['dataSources']),
        'standardExposedOperations': capabilities,
        'activeBlocks': sum(len(e.get('blockInfo') or []) for e in entities.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-root', type=Path, help='authoritative device-management model root')
    args = parser.parse_args()
    app_root = Path(__file__).resolve().parents[1]
    model_root = args.model_root.expanduser().resolve() if args.model_root else resolve_app_model_root('device-management')
    print(json.dumps(validate(model_root, app_root), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
