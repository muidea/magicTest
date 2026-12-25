"""Offline checks for fixtures, three-stage admission/actions and package safety; no Live."""
import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import admission_contract as admission
import fixture_tool as fixture
import package_tool as package


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.data = fixture.create('2026-11-01T00:00:00Z')
        self.models = [package.read_json(p) for p in sorted((package.MODEL_ROOT / 'definition/application/entities').glob('*.json'))]

    def test_fixed_replay_and_utc_conversion(self):
        self.assertEqual(self.data, fixture.create('2026-11-01T08:00:00+08:00'))
        result = fixture.validate(self.data)
        self.assertEqual(result['totalRecords'], 52)
        self.assertEqual(result['activeOccupancyCount'], 3)
        self.assertFalse(fixture.plan(self.data)['executable'])

    def test_foreign_reference_and_merchant_escape_are_rejected(self):
        for field, value in [('merchantId', {'$ref': 'merchant:B'}), ('storeId', {'$ref': 'room:A1-R1'}), ('storeId', {'$ref': 'store:missing'})]:
            with self.subTest(field=field, value=value):
                data = copy.deepcopy(self.data)
                data['records']['room'][0]['values'][field] = value
                with self.assertRaises(ValueError):
                    fixture.validate(data)

    def test_overlapping_active_allocations_are_rejected(self):
        data = copy.deepcopy(self.data)
        orders = {r['values']['status']: r for r in data['records']['bookingOrder']}
        confirmed, in_use = orders['confirmed'], orders['in_use']
        for name in ['startAt', 'endAt']:
            in_use['values'][name] = confirmed['values'][name]
        for row in data['records']['roomOccupancy']:
            if row['values']['orderId']['$ref'] == in_use['key']:
                for name in ['startAt', 'endAt']:
                    row['values'][name] = confirmed['values'][name]
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            fixture.validate(data)

    def test_adjacent_active_allocations_are_allowed(self):
        data = copy.deepcopy(self.data)
        orders = {r['values']['status']: r for r in data['records']['bookingOrder']}
        first, second = orders['confirmed'], orders['in_use']
        second['values']['startAt'] = first['values']['endAt']
        second['values']['endAt'] = fixture.stamp(fixture.instant(second['values']['startAt']) + fixture.timedelta(minutes=60))
        for row in data['records']['roomOccupancy']:
            if row['values']['orderId']['$ref'] == second['key']:
                for name in ['startAt', 'endAt']:
                    row['values'][name] = second['values'][name]
        fixture.validate(data)

    def test_terminal_hold_and_missing_allocation_are_rejected(self):
        for which in ['terminal', 'missing']:
            data = copy.deepcopy(self.data)
            if which == 'terminal':
                data['records']['roomOccupancy'][2]['values']['state'] = 'active'
            else:
                data['records']['roomOccupancy'] = []
            with self.subTest(which=which), self.assertRaises(ValueError):
                fixture.validate(data)

    def test_primary_key_invalid_type_and_unapproved_policy_are_rejected(self):
        for change in ['id', 'bool', 'policy', 'naive-time', 'duplicate-key']:
            data = copy.deepcopy(self.data)
            if change == 'id':
                data['records']['merchant'][0]['values']['id'] = 123
            elif change == 'bool':
                data['records']['room'][0]['values']['capacity'] = True
            elif change == 'policy':
                data['scenarioAssumptions']['approvedBusinessDefaults'] = True
            elif change == 'naive-time':
                data['records']['bookingOrder'][0]['values']['startAt'] = '2026-11-01T08:00:00'
            else:
                data['records']['merchant'].append(copy.deepcopy(data['records']['merchant'][0]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture.validate(data)

    def test_complaint_must_belong_to_same_customer(self):
        self.data['records']['complaint'][0]['values']['complainantSubject'] = 'fixture:customer:U1'
        with self.assertRaisesRegex(ValueError, 'complaint'):
            fixture.validate(self.data)

    def test_store_rule_allows_null_room_and_validates_scope_identity(self):
        values = self.data['records']['bookingRule'][0]['values']
        values['roomId'] = None
        values['scopeKey'] = 'fixture:' + values['storeId']['$ref']
        fixture.validate(self.data)
        values['scopeKey'] = 'fixture:store:B1'
        with self.assertRaisesRegex(ValueError, 'scopeKey'):
            fixture.validate(self.data)

    def test_invalid_local_date_is_rejected(self):
        self.data['records']['openingException'][0]['values']['localDate'] = '2026-02-30'
        with self.assertRaises(ValueError):
            fixture.validate(self.data)

    def test_replay_seed_and_live_stream_plans_validate_against_models(self):
        replay = fixture.simulation_plan('2026-11-01T00:00:00Z', 'unit-replay', mode='replay')
        self.assertTrue(replay['executable'])
        self.assertEqual(len(replay['directCreates']), 43)
        self.assertEqual(len(replay['actionSteps']), 35)
        self.assertEqual(len(replay['updateSteps']), 3)
        self.assertEqual(len(replay['deleteSteps']), 0)
        self.assertEqual(len(replay['coveredActions']), 24)
        self.assertEqual(len(replay['intakeCreates']), 9)
        self.assertEqual(len(replay['derivedExpectations']), 18)
        self.assertEqual(admission.validate_plan(replay, self.models), {
            'directCreatesChecked': 43,
            'actionStepsChecked': 35,
            'updateStepsChecked': 3,
            'deleteStepsChecked': 0,
            'intakeCreatesChecked': 9,
            'databaseExecuted': False,
            'liveAccepted': False,
        })

        seed = fixture.simulation_plan('2026-11-01T00:00:00Z', 'unit-seed', mode='seed')
        self.assertEqual(len(seed['directCreates']), 20)
        self.assertEqual(len(seed['actionSteps']), 4)
        self.assertEqual(len(seed['updateSteps']), 0)
        self.assertEqual(len(seed['intakeCreates']), 0)
        self.assertEqual(admission.validate_plan(seed, self.models)['directCreatesChecked'], 20)

        for cycles in (1, 5, 6):
            with self.subTest(cycles=cycles):
                live = fixture.simulation_plan('2026-11-22T08:00:00Z', f'unit-live-{cycles}', mode='live-stream', cycles=cycles)
                self.assertEqual(len(live['directCreates']), 20 + cycles + 2)
                self.assertEqual(len(live['intakeCreates']), cycles)
                self.assertEqual(len(live['derivedExpectations']), cycles * 2)
                self.assertEqual(admission.validate_plan(live, self.models)['intakeCreatesChecked'], cycles)

        for run_id in ('', '../escape', 'a b', '中', 'x' * 65):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                fixture.simulation_plan('2026-11-01T00:00:00Z', run_id)

    def test_admission_rejects_non_initial_states_action_owned_fields_and_bad_transitions(self):
        plan = fixture.simulation_plan('2026-11-01T00:00:00Z', 'unit-neg', mode='replay')

        bad_state = copy.deepcopy(plan)
        next(r for r in bad_state['directCreates'] if r['key'] == 'bookingOrder:O02')['values']['status'] = 'confirmed'
        with self.assertRaisesRegex(ValueError, 'initial'):
            admission.validate_plan(bad_state, self.models)

        bad_owned = copy.deepcopy(plan)
        next(r for r in bad_owned['directCreates'] if r['key'] == 'bookingOrder:O02')['values']['confirmedAt'] = '2026-11-01T00:00:00Z'
        with self.assertRaisesRegex(ValueError, 'action-owned'):
            admission.validate_plan(bad_owned, self.models)

        bad_ver = copy.deepcopy(plan)
        bad_ver['actionSteps'][0]['expectedVersion'] = 9
        with self.assertRaisesRegex(ValueError, 'version'):
            admission.validate_plan(bad_ver, self.models)

        bad_tx = copy.deepcopy(plan)
        bad_tx['actionSteps'].append({'key': 'act:bad', 'entity': 'bookingOrder', 'targetKey': 'bookingOrder:O01', 'action': 'complete', 'expectedVersion': 1, 'fields': {}})
        with self.assertRaisesRegex(ValueError, 'illegal transition'):
            admission.validate_plan(bad_tx, self.models)

        bad_act_input = copy.deepcopy(plan)
        next(s for s in bad_act_input['actionSteps'] if s['action'] == 'resume' and s['entity'] == 'merchant')['fields'] = {}
        with self.assertRaisesRegex(ValueError, 'inputFields'):
            admission.validate_plan(bad_act_input, self.models)

        bad_upd_immut = copy.deepcopy(plan)
        bad_upd_immut['updateSteps'][0]['fields'] = {'subject': 'tampered'}
        with self.assertRaisesRegex(ValueError, 'forbidden update'):
            admission.validate_plan(bad_upd_immut, self.models)

        bad_exc = copy.deepcopy(plan)
        next(r for r in bad_exc['directCreates'] if r['key'] == 'openingException:EX2')['values']['localWindows'] = None
        with self.assertRaisesRegex(ValueError, 'replace-requires-windows'):
            admission.validate_plan(bad_exc, self.models)

        bad_intake = copy.deepcopy(plan)
        intake = bad_intake['intakeCreates'][0]
        intake['values']['holdUntil'] = None
        with self.assertRaises(ValueError):
            admission.validate_plan(bad_intake, self.models)

        for fault in ('missing', 'wrong-path', 'wrong-condition', 'opening-exception-check'):
            changed = copy.deepcopy(self.models)
            model = next(e for e in changed if e['name'] == 'bookingIntake')
            if fault == 'missing':
                model['writeRules']['checks'].pop()
            elif fault == 'wrong-path':
                model['writeRules']['assertions'][0]['right'] = ['orderId']
            elif fault == 'opening-exception-check':
                exc_model = next(e for e in changed if e['name'] == 'openingException')
                exc_model['writeRules']['checks'].pop()
            else:
                model['writeRules']['checks'][1]['when'] = {'field': 'status', 'in': ['completed']}
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                admission.validate_contract(changed)


class PackageSafetyTests(unittest.TestCase):
    def test_current_closeout_source_contract(self):
        self.assertEqual(package.validate_source()['applicationKey'], 'chess-room-booking')

    def test_gates_assets_actions_and_protections_cannot_be_silently_removed(self):
        for mutation in (
            'gate',
            'appendOnlyIntake',
            'bookingOrderUpdateCap',
            'staffRequired',
            'missingStoreCodeGenerator',
            'missingStoreTimeZoneDefault',
            'extraBlockFile',
            'missingAsset',
            'nonTreeNav',
            'badActionKey',
            'maskedAgg',
            'missingStoreDetailAction',
        ):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                shutil.copytree(package.MODEL_ROOT / 'definition', root / 'definition')
                store_path = root / 'definition/application/entities/store.json'
                staff_path = root / 'definition/application/entities/staffAssignment.json'
                intake_path = root / 'definition/application/entities/bookingIntake.json'
                order_path = root / 'definition/application/entities/bookingOrder.json'
                pages_index_path = root / 'definition/application/pages/index.json'
                if mutation == 'gate':
                    value = package.read_json(staff_path)
                    value['serviceExpose']['capabilities'][2]['enabled'] = False
                    staff_path.write_text(json.dumps(value))
                elif mutation == 'appendOnlyIntake':
                    value = package.read_json(intake_path)
                    value['writeRules']['appendOnly'] = False
                    intake_path.write_text(json.dumps(value))
                elif mutation == 'bookingOrderUpdateCap':
                    value = package.read_json(order_path)
                    next(c for c in value['serviceExpose']['capabilities'] if c['key'] == 'update')['enabled'] = True
                    order_path.write_text(json.dumps(value))
                elif mutation == 'staffRequired':
                    value = package.read_json(staff_path)
                    next(f for f in value['fields'] if f['name'] == 'storeIds')['spec']['constraint'] = ''
                    staff_path.write_text(json.dumps(value))
                elif mutation == 'missingStoreCodeGenerator':
                    value = package.read_json(store_path)
                    value['blockInfo'] = [b for b in value.get('blockInfo', []) if b.get('key') != 'codeGenerator']
                    store_path.write_text(json.dumps(value))
                elif mutation == 'missingStoreTimeZoneDefault':
                    value = package.read_json(store_path)
                    next(f for f in value['fields'] if f['name'] == 'timeZone')['spec']['defaultValue'] = None
                    store_path.write_text(json.dumps(value))
                elif mutation == 'extraBlockFile':
                    (root / 'definition/application/blocks/extra.go').write_text('package block')
                elif mutation == 'missingAsset':
                    (root / 'definition/assets/appearance-canvas.png').unlink()
                elif mutation == 'nonTreeNav':
                    pages_idx = package.read_json(pages_index_path)
                    pages_idx['navigationMode'] = 'top'
                    pages_index_path.write_text(json.dumps(pages_idx))
                elif mutation == 'maskedAgg':
                    pages_idx = package.read_json(pages_index_path)
                    bad_ds_path = root / 'definition/application/pages/data-sources/A-bad-cust.json'
                    bad_ds_path.write_text(json.dumps({
                        'key': 'A-bad-cust', 'entity': '/chessRoomBooking/customerProfile',
                        'mode': 'aggregate', 'fields': ['availability'],
                        'metrics': [{'key': 'cnt', 'operation': 'count'}],
                    }))
                    pages_idx['dataSources'].append({'key': 'A-bad-cust', 'path': 'data-sources/A-bad-cust.json'})
                    pages_index_path.write_text(json.dumps(pages_idx))
                elif mutation == 'missingStoreDetailAction':
                    sd_path = root / 'definition/application/pages/pages/store-detail.json'
                    sd = package.read_json(sd_path)
                    sd['components'][0]['properties']['actions'] = ['store.suspend']
                    sd_path.write_text(json.dumps(sd))
                else:
                    value = package.read_json(order_path)
                    value['writeRules']['actions'][0]['key'] = 'badCamelCase'
                    order_path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    package.validate_source(root)

    def test_duplicate_json_keys_are_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'source.json'
            path.write_text('{"key":1,"key":2}')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                package.read_json(path)

    def test_existing_output_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / 'existing'
            destination.mkdir()
            marker = destination / 'keep'
            marker.write_bytes(b'original')
            with self.assertRaisesRegex(ValueError, 'already exists'):
                package.write_bundle(destination, {'package.zip': b'new'})
            self.assertEqual(marker.read_bytes(), b'original')
            self.assertEqual(list(destination.iterdir()), [marker])

    def test_human_account_templates_require_application_viewer_not_raw_data_read(self):
        for bad_role in ('application-data-read', None):
            with self.subTest(bad_role=bad_role), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                shutil.copytree(package.MODEL_ROOT / 'definition', root / 'definition')
                meta_path = root / 'definition/application/metadata.json'
                meta = package.read_json(meta_path)
                frontdesk = next(t for t in meta['authorization']['templates'] if t['key'] == 'frontdesk')
                roles = [r for r in frontdesk['roleKeys'] if r != 'application-viewer']
                if bad_role:
                    roles.insert(0, bad_role)
                frontdesk['roleKeys'] = roles
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
                with self.assertRaisesRegex(ValueError, 'application-viewer'):
                    package.validate_source(root)

    def test_live_stream_order_event_actor_subject_matches_intake(self):
        live_plan = fixture.simulation_plan('2026-11-22T08:00:00Z', 'live-actor', mode='live-stream', cycles=4)
        actor_map = {r['key']: r['values']['actorSubject'] for r in live_plan['intakeCreates']}
        events = [d for d in live_plan['derivedExpectations'] if d['entity'] == 'orderEvent']
        self.assertEqual(len(events), 4)
        for item in events:
            self.assertEqual(item['expectedValues']['actorSubject'], actor_map[item['sourceKey']])
            self.assertEqual(item['expectedValues']['actorSubject'], 'simulator:live-stream')

    def test_empty_or_reserved_catalog_is_rejected(self):
        for bad in ('', '  ', 'inner', 'INNER'):
            with self.subTest(catalog=bad), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                shutil.copytree(package.MODEL_ROOT / 'definition', root / 'definition')
                meta_path = root / 'definition/application/metadata.json'
                meta = package.read_json(meta_path)
                meta['catalog'] = bad
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
                with self.assertRaisesRegex(ValueError, 'catalog'):
                    package.validate_source(root)


if __name__ == '__main__':
    unittest.main()
