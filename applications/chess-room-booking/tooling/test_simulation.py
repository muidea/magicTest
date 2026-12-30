"""Fault-oriented offline three-stage ingestion & action tests. No sockets or real credentials."""
import copy
import os
from pathlib import Path
import re
import ssl
import tempfile
import unittest
from urllib.request import HTTPSHandler

import simulation_tool as sim


CONTRACT = sim.load(Path(__file__).parent / 'testdata/write-identity.json')
SCOPE = CONTRACT['identity']


class FakeGateway:
    def __init__(self, models):
        self.models = models
        self.records = {name: [] for name in models}
        self.writes = 0
        self.failure = None
        self.last_fields = None
        self.mask_customer_scan = True
        self.mask_customer_get = True

    def scan(self, entity):
        rows = copy.deepcopy(self.records[entity])
        if entity == 'customerProfile' and self.mask_customer_scan:
            for row in rows:
                if row.get('contactRef'):
                    row['contactRef'] = '***已脱敏***'
        return rows

    def get(self, entity, value_id):
        row = copy.deepcopy(next(r for r in self.records[entity] if str(r['id']) == str(value_id)))
        if entity == 'customerProfile' and self.mask_customer_get and row.get('contactRef'):
            row['contactRef'] = '***已脱敏***'
        return row

    def call(self, entity, operation, fields=None, value_id=None, expected_version=None, **_kwargs):
        assert operation in ('create', 'update', 'delete')
        if self.failure == 'transport':
            raise sim.Failure('transport')
        if operation == 'create':
            if entity in ('roomOccupancy', 'orderEvent'):
                raise sim.Failure('Gateway HTTP 403; body withheld')
            if entity == 'room':
                store = self.get('store', fields['storeId']['id'])
                if str(store['merchantId']['id']) != str(fields['merchantId']['id']):
                    raise sim.Failure('Gateway HTTP 400; body withheld')
            if entity == 'bookingIntake':
                ik = str(fields.get('intakeKey') or '')
                if not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{3,127}', ik):
                    raise sim.Failure('Gateway HTTP 400; body withheld')
            if entity == 'openingException':
                if fields.get('effect') == 'replace' and not str(fields.get('localWindows') or '').strip():
                    raise sim.Failure('Gateway HTTP 400; body withheld')
            if entity == 'bookingOrder':
                if 'durationMinutes' in fields or 'customerSubject' in fields:
                    raise sim.Failure('Gateway HTTP 400; body withheld')
                start_dt = sim.instant(fields['startAt'])
                end_dt = sim.instant(fields['endAt'])
                if end_dt <= start_dt:
                    raise sim.Failure('Gateway HTTP 400; body withheld')
                for existing in self.records['bookingOrder']:
                    if (
                        existing.get('status') in ('pending_confirmation', 'confirmed', 'in_use')
                        and str(existing['roomId']['id']) == str(fields['roomId']['id'])
                        and start_dt < sim.instant(existing['endAt'])
                        and end_dt > sim.instant(existing['startAt'])
                    ):
                        raise sim.Failure('Gateway HTTP 409; body withheld')
            if entity == 'complaint' and ('complainantSubject' in fields or 'complainantId' in fields):
                raise sim.Failure('Gateway HTTP 400; body withheld')
            rules = self.models[entity].get('writeRules', {})
            state_rule = rules.get('state')
            if state_rule:
                sf = state_rule['field']
                if sf in fields and fields[sf] != state_rule['initial']:
                    raise sim.Failure('Gateway HTTP 400; body withheld')
            self.writes += 1
            self.last_fields = fields
            vid = 9007199254740993 + self.writes
            stored = {'id': vid, 'version': 1, **copy.deepcopy(fields)}
            if entity == 'bookingOrder':
                if not stored.get('orderNo'):
                    stored['orderNo'] = f'ORD-20261101000000-{1000 + self.writes}'
                stored['durationMinutes'] = int((sim.instant(stored['endAt']) - sim.instant(stored['startAt'])).total_seconds() // 60)
                stored['customerSubject'] = self.get('customerProfile', fields['customerId']['id'])['subject']
            if entity == 'complaint':
                if not stored.get('caseNo'):
                    stored['caseNo'] = f'CMP-20261101000000-{1000 + self.writes}'
                order = self.get('bookingOrder', fields['orderId']['id'])
                stored['complainantId'] = {'id': order['customerId']['id']}
                stored['complainantSubject'] = self.get('customerProfile', order['customerId']['id'])['subject']
            if entity == 'store' and not stored.get('code'):
                stored['code'] = f'STR-20261101000000-{1000 + self.writes}'
            if entity == 'bookingRule' and not stored.get('ruleCode'):
                stored['ruleCode'] = f'BRL-20261101000000-{1000 + self.writes}'
            if state_rule and state_rule['field'] not in stored:
                stored[state_rule['field']] = state_rule['initial']
            audit_cfg = rules.get('audit') or {}
            if audit_cfg:
                if audit_cfg.get('createdAtField'):
                    stored.setdefault(audit_cfg['createdAtField'], '2026-11-01T00:00:00Z')
                if audit_cfg.get('createdByField'):
                    stored.setdefault(audit_cfg['createdByField'], 'gateway:test')
                if audit_cfg.get('updatedAtField'):
                    stored.setdefault(audit_cfg['updatedAtField'], '2026-11-01T00:00:00Z')
                if audit_cfg.get('updatedByField'):
                    stored.setdefault(audit_cfg['updatedByField'], 'gateway:test')
            self.records[entity].append(stored)
            receipt = {
                'apiVersion': 'magic.entity-source-write/v1' if entity == 'bookingIntake' else 'magic.entity-value-write/v1',
                'operationId': CONTRACT['operationId'],
                'operation': 'create',
                'entity': '/chessRoomBooking/' + entity,
                'id': str(vid),
                'version': '1',
                'identity': copy.deepcopy(SCOPE),
                'effectCount': 2 if entity == 'bookingIntake' else 0,
            }
            if self.failure == 'identity':
                receipt['identity']['generation'] = 2
            if self.failure == 'receipt':
                receipt['id'] = str(vid + 1)
            return {'receipt': receipt, 'value': {'id': vid}}, CONTRACT['operationId']

        if operation == 'update':
            target_id = value_id if value_id is not None else fields['id']
            record = next(r for r in self.records[entity] if str(r['id']) == str(target_id))
            if int(record['version']) != int(fields['version']):
                raise sim.Failure('Gateway HTTP 409; body withheld')
            self.writes += 1
            self.last_fields = fields
            for k, v in fields.items():
                if k != 'version':
                    record[k] = copy.deepcopy(v)
            record['version'] += 1
            receipt = {
                'apiVersion': 'magic.entity-value-write/v1',
                'operationId': CONTRACT['operationId'],
                'operation': 'update',
                'entity': '/chessRoomBooking/' + entity,
                'id': str(target_id),
                'version': str(record['version']),
                'identity': copy.deepcopy(SCOPE),
                'effectCount': 0,
            }
            return {'receipt': receipt, 'value': {'id': record['id'], 'version': record['version']}}, CONTRACT['operationId']

        # delete
        record = next(r for r in self.records[entity] if str(r['id']) == str(value_id))
        if int(record['version']) != int(expected_version):
            raise sim.Failure('Gateway HTTP 409; body withheld')
        self.writes += 1
        self.records[entity] = [r for r in self.records[entity] if str(r['id']) != str(value_id)]
        receipt = {
            'apiVersion': 'magic.entity-value-write/v1',
            'operationId': CONTRACT['operationId'],
            'operation': 'delete',
            'entity': '/chessRoomBooking/' + entity,
            'id': str(value_id),
            'version': str(expected_version),
            'identity': copy.deepcopy(SCOPE),
            'effectCount': 0,
        }
        return {'receipt': receipt, 'value': {'id': record['id']}}, CONTRACT['operationId']


class FakeActionClient:
    def __init__(self, gateway):
        self.gateway = gateway
        self.calls = 0
        self.failure = None

    def execute(self, scope, entity, action, record_id, expected_version, operation_id, fields=None):
        assert type(scope['generation']) is int and scope['generation'] > 0
        assert type(scope['executionEpoch']) is int and scope['executionEpoch'] > 0
        self.calls += 1
        if self.failure == 'transport':
            raise sim.Failure('Apps action transport failure; action outcome may be unknown')
        record = next(r for r in self.gateway.records[entity] if str(r['id']) == str(record_id))
        if int(record['version']) != int(expected_version):
            raise sim.Failure('Apps action HTTP 409; body withheld')
        rules = self.gateway.models[entity]['writeRules']
        state_field = rules['state']['field']
        rule = next(a for a in rules['actions'] if a['key'] == action)
        allowed_from = rule.get('fromStates') or [rule['from']]
        if record[state_field] not in allowed_from:
            raise sim.Failure('Apps action HTTP 400; body withheld')
        prev_state = record[state_field]
        prev_ver = int(record['version'])
        record[state_field] = rule['to']
        if fields:
            record.update(copy.deepcopy(fields))
        if rule.get('timeField'):
            record[rule['timeField']] = '2026-11-01T00:00:00Z'
        if rule.get('subjectField'):
            record[rule['subjectField']] = 'apps:operator'
        record['version'] += 1
        if entity == 'bookingOrder':
            evt_specs = {
                'confirm': ('order_confirmed', 'active'),
                'reject': ('order_rejected', 'released'),
                'expire': ('order_expired', 'released'),
                'check-in': ('checked_in', 'active'),
                'complete': ('order_completed', 'released'),
                'mark-no-show': ('marked_no_show', 'released'),
                'cancel-by-customer': ('canceled_by_customer', 'released'),
                'cancel-by-merchant': ('canceled_by_merchant', 'released'),
            }
            exp_evt_type, exp_occ_state = evt_specs[action]
            self.gateway.records['orderEvent'].append({
                'id': 9007199254800000 + self.calls,
                'orderId': {'id': record['id']},
                'eventSequence': 100 + prev_ver,
                'eventType': exp_evt_type,
                'fromStatus': prev_state,
                'toStatus': rule['to'],
                'actorSubject': 'apps:operator',
                'occurredAt': record['startAt'],
                'operationId': f"ACT-{record['orderNo']}-{action}-{prev_ver}",
                'intakeKey': f"ACT-{record['orderNo']}-{prev_ver}",
                'version': 1,
                'createdAt': '2026-11-01T00:00:00Z',
                'createdBy': 'apps:operator',
            })
            occ_row = {
                'id': 9007199254900000 + self.calls,
                'merchantId': copy.deepcopy(record['merchantId']),
                'storeId': copy.deepcopy(record['storeId']),
                'roomId': copy.deepcopy(record['roomId']),
                'orderId': {'id': record['id']},
                'allocationRevision': 100 + prev_ver,
                'startAt': record['startAt'],
                'endAt': record['endAt'],
                'durationMinutes': record.get('durationMinutes', 60),
                'isPeakWindow': False,
                'state': exp_occ_state,
                'intakeKey': f"ACT-{record['orderNo']}-{prev_ver}",
                'version': 1,
                'createdAt': '2026-11-01T00:00:00Z',
                'createdBy': 'apps:operator',
            }
            if exp_occ_state == 'released':
                occ_row['releasedAt'] = record['startAt']
                occ_row['releaseReason'] = 'released by test action'
            self.gateway.records['roomOccupancy'].append(occ_row)
        return {
            'value': {
                'apiVersion': 'magic.entity-action/v1',
                'operationId': operation_id,
                'identity': copy.deepcopy(scope),
                'inputDigest': 'sha256:' + '0' * 64,
                'entity': '/chessRoomBooking/' + entity,
                'action': action,
                'id': str(record_id),
                'version': str(record['version']),
                'state': record[state_field],
                'subject': 'apps:operator',
                'executedAt': '2026-11-01T00:00:00Z',
            }
        }


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.models = sim.definitions()
        self.plan = sim.checked_plan(sim.simulation_plan('2026-11-01T00:00:00Z', 'unit-replay', mode='replay'), self.models)
        self.journal = sim.Journal(Path(self.temp.name) / 'private', {'test': 'binding'})
        self.gateway = FakeGateway(self.models)
        self.actions = FakeActionClient(self.gateway)

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def add_effects(self, plan=None, gateway=None, journal=None, base_id=9007199254741993):
        plan = plan or self.plan
        gateway = gateway or self.gateway
        journal = journal or self.journal
        sources = {r['key']: r for r in plan['intakeCreates']}
        for index, item in enumerate(plan['derivedExpectations']):
            expected = sim.resolve(item['expectedValues'], journal.data['records'])
            expected['intakeKey'] = sim.derived_identity(SCOPE['deploymentId'], sources[item['sourceKey']]['values']['intakeKey'])
            expected['id'] = base_id + index
            gateway.records[item['entity']].append(expected)

    def test_full_three_stage_replay_and_no_rewrites(self):
        res = sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(res['directConfirmed'], 43)
        self.assertEqual(res['actionsConfirmed'], 35)
        self.assertEqual(res['updatesConfirmed'], 3)
        self.assertEqual(res['deletesConfirmed'], 0)
        self.assertEqual(res['intakesConfirmed'], 9)
        self.assertEqual(len(res['coveredActions']), 24)
        self.assertEqual(res['negativeProbesPassed'], 10)
        self.assertEqual(self.gateway.writes, 55)
        self.assertEqual(self.actions.calls, 37)

        self.add_effects()
        verified = sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.assertEqual(verified['totalRecords'], 94)
        self.assertEqual(verified['actionsConfirmed'], 35)
        self.assertEqual(verified['updatesConfirmed'], 3)
        self.assertEqual(verified['derivedReadbackConfirmed'], 18)
        self.assertEqual(verified['actionDerivedEventsConfirmed'], 12)
        self.assertEqual(verified['negativeProbesPassed'], 10)
        self.assertFalse(verified['taskReceiptsVerified'])
        self.assertFalse(verified['liveAccepted'])

        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.gateway.writes, 55)
        self.assertEqual(self.actions.calls, 37)
        self.assertEqual(self.gateway.records['customerProfile'][0]['consentVersion'], '2026-11')
        self.assertEqual(self.gateway.records['customerProfile'][0]['version'], 2)
        self.assertEqual(self.gateway.records['store'][0]['address'], '上海市静安区南京西路 1601 号 3 层 102 室')
        self.assertEqual(len(self.gateway.records['staffAssignment'][0]['storeIds']), 2)
        self.assertEqual(self.gateway.records['bookingOrder'][7]['status'], 'completed')
        self.assertEqual(self.gateway.records['bookingOrder'][7]['version'], 4)
        self.assertTrue(all(e['id'].isdigit() for e in self.journal.data['records'].values()))
        self.assertEqual(self.journal.path.stat().st_mode & 0o777, 0o600)

    def test_seed_and_live_stream_and_incremental_modes_execute_cleanly(self):
        for mode, cycles in (('seed', 4), ('live-stream', 3)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                gw = FakeGateway(self.models)
                ac = FakeActionClient(gw)
                jn = sim.Journal(Path(tmp) / 'state', {'mode': mode})
                try:
                    p = sim.checked_plan(sim.simulation_plan('2026-11-22T06:00:00Z', f'run-{mode}', mode=mode, cycles=cycles), self.models)
                    res = sim.run(p, self.models, gw, jn, action_client=ac)
                    if mode == 'seed':
                        self.assertEqual(res['directConfirmed'], 20)
                        self.assertEqual(res['actionsConfirmed'], 4)
                        self.assertEqual(res['intakesConfirmed'], 0)
                        v = sim.verify(p, self.models, gw, jn)
                        self.assertEqual(v['totalRecords'], 20)

                        # Now run an incremental live-stream batch on the same populated instance!
                        with tempfile.TemporaryDirectory() as tmp2:
                            jn2 = sim.Journal(Path(tmp2) / 'live-inc', {'mode': 'live-stream'})
                            try:
                                p2 = sim.checked_plan(sim.simulation_plan('2026-11-22T10:00:00Z', 'run-inc-01', mode='live-stream', cycles=2), self.models)
                                res2 = sim.run(p2, self.models, gw, jn2, action_client=ac, allow_existing=True)
                                self.assertEqual(res2['directConfirmed'], 24)
                                self.assertEqual(res2['intakesConfirmed'], 2)
                                self.add_effects(p2, gw, jn2, base_id=9007199254748000)
                                v2 = sim.verify(p2, self.models, gw, jn2, allow_existing=True)
                                self.assertEqual(v2['derivedReadbackConfirmed'], 4)
                            finally:
                                jn2.close()
                    else:
                        self.assertEqual(res['directConfirmed'], 25)
                        self.assertEqual(res['intakesConfirmed'], 3)
                        self.add_effects(p, gw, jn, base_id=9007199254745000)
                        v = sim.verify(p, self.models, gw, jn)
                        self.assertEqual(v['derivedReadbackConfirmed'], 6)
                        self.assertEqual(v['totalRecords'], 40)
                finally:
                    jn.close()

    def test_stale_expected_version_raises_409_without_retry(self):
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        merchant_id = self.gateway.records['merchant'][0]['id']
        calls_before = self.actions.calls
        with self.assertRaisesRegex(sim.Failure, 'HTTP 409'):
            self.actions.execute(SCOPE, 'merchant', 'suspend', merchant_id, expected_version=1, operation_id='d' * 32)
        self.assertEqual(self.actions.calls, calls_before + 1)

    def test_unknown_write_or_action_is_never_resent_even_after_restart(self):
        for fault in ('transport', 'receipt'):
            with self.subTest(fault=fault):
                self.gateway.failure = fault
                with self.assertRaises(sim.Failure):
                    sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
                self.gateway.failure = None
                writes = self.gateway.writes
                with self.assertRaisesRegex(sim.Failure, 'unknown'):
                    sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
                self.assertEqual(self.gateway.writes, writes)

        with tempfile.TemporaryDirectory() as tmp:
            gw = FakeGateway(self.models)
            ac = FakeActionClient(gw)
            jn = sim.Journal(Path(tmp) / 'act-unknown', {'test': 'action'})
            try:
                ac.failure = 'transport'
                with self.assertRaisesRegex(sim.Failure, 'action outcome may be unknown'):
                    sim.run(self.plan, self.models, gw, jn, action_client=ac)
                calls = ac.calls
                ac.failure = None
                with self.assertRaisesRegex(sim.Failure, 'action outcome unknown'):
                    sim.run(self.plan, self.models, gw, jn, action_client=ac)
                self.assertEqual(ac.calls, calls)
            finally:
                jn.close()

    def test_received_identity_survives_failed_read_and_is_only_read_back(self):
        original = self.gateway.get

        def fail(*_):
            raise sim.Failure('read failed')

        self.gateway.get = fail
        with self.assertRaisesRegex(sim.Failure, 'read failed'):
            sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.journal.data['records']['merchant:A']['status'], 'received')
        self.gateway.get = original
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.gateway.writes, 55)
        self.assertEqual(self.actions.calls, 37)

    def test_protocol_identity_width_rejects_old_fixture(self):
        scope = copy.deepcopy(SCOPE)
        scope['deploymentId'] = 'a' * 64
        with self.assertRaisesRegex(sim.Failure, 'execution identity'):
            sim.receipt_identity({'identity': scope})
        result, operation = self.gateway.call('merchant', 'create', fields={'code': 'fixture'})
        with self.assertRaisesRegex(sim.Failure, 'operation mismatch'):
            sim.accept_create(result, 'c' * 64, {'entity': 'merchant'}, self.journal)
        self.assertEqual(sim.receipt_identity(result['receipt']), sim.normalize_execution_identity(SCOPE))

    def test_mixed_int_and_string_execution_identity_between_gateway_and_apps(self):
        original_execute = self.actions.execute

        def string_identity_execute(*args, **kwargs):
            result = original_execute(*args, **kwargs)
            scope = result['value']['identity']
            for key in ('installationId', 'generation', 'executionEpoch'):
                scope[key] = str(scope[key])
            return result

        self.actions.execute = string_identity_execute
        summary = sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertGreater(summary['actionsConfirmed'], 0)
        self.assertIs(type(self.journal.data['identity']['installationId']), str)
        self.assertIs(type(self.journal.data['identity']['generation']), int)
        self.assertIs(type(self.journal.data['identity']['executionEpoch']), int)
        self.add_effects()
        verified = sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.assertEqual(verified['derivedReadbackConfirmed'], 18)

    def test_action_client_serializes_int_generation_epoch_and_str_installation_id(self):
        captured = {}

        class OkResponse:
            status = 200

            class Headers:
                @staticmethod
                def get_content_type():
                    return 'application/json'

            headers = Headers()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b'{"value":{"id":"1"}}'

        class WireOpener:
            def open(self, req, timeout=30):
                captured['url'] = req.full_url
                captured['body'] = sim.strict_json(req.data.decode('utf-8'))
                return OkResponse()

        client = object.__new__(sim.ActionClient)
        client.url = 'https://example.test/api/v1/apps/entity/action/execute/'
        client.token = 'tok'
        client.application_key = 'chess-room-booking'
        client.opener = WireOpener()
        client.requests, client.last = 0, 0
        mixed_scope = dict(SCOPE, installationId=9007199254740993, generation='2', executionEpoch='3')
        client.execute(mixed_scope, 'merchant', 'approve', 100, 1, 'e' * 32, fields={'reason': '审核通过'})
        self.assertTrue(
            captured['url'].endswith(f'?application=chess-room-booking&deploymentId={SCOPE["deploymentId"]}'),
            captured['url'],
        )
        self.assertNotIn('application', captured['body'])
        self.assertIs(type(captured['body']['expectedVersion']), str)
        self.assertEqual(captured['body']['expectedVersion'], '1')
        self.assertEqual(captured['body']['fields'], [{'name': 'reason', 'value': '审核通过'}])
        sent_id = captured['body']['identity']
        self.assertIs(type(sent_id['installationId']), str)
        self.assertEqual(sent_id['installationId'], '9007199254740993')
        self.assertIs(type(sent_id['generation']), int)
        self.assertEqual(sent_id['generation'], 2)
        self.assertIs(type(sent_id['executionEpoch']), int)
        self.assertEqual(sent_id['executionEpoch'], 3)

    def test_nonempty_preflight_never_writes(self):
        self.gateway.records['room'].append({'id': 1})
        with self.assertRaisesRegex(sim.Failure, 'empty'):
            sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.gateway.writes, 0)

    def test_scope_change_blocks_dependents_and_following_runs(self):
        original = self.gateway.get

        def switch(*args):
            result = original(*args)
            self.gateway.failure = 'identity'
            return result

        self.gateway.get = switch
        with self.assertRaisesRegex(sim.Failure, 'identity changed'):
            sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.gateway.writes, 2)
        with self.assertRaisesRegex(sim.Failure, 'unknown'):
            sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.assertEqual(self.gateway.writes, 2)

    def test_partial_and_wrong_effects_never_claim_completion(self):
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        with self.assertRaisesRegex(sim.Failure, 'incomplete'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.add_effects()
        self.gateway.records['roomOccupancy'][0]['orderId'] = {'id': 42}
        with self.assertRaisesRegex(sim.Failure, 'reference mismatch'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.assertNotIn('readbackVerified', self.journal.data)

    def test_state_binding_lock_and_invalid_plan(self):
        with self.assertRaises(OSError):
            sim.Journal(self.journal.directory, {'test': 'binding'})
        self.plan['directCreates'][0]['values']['name'] = 'changed'
        with self.assertRaisesRegex(sim.Failure, 'frozen'):
            sim.checked_plan(self.plan, self.models)
        with self.assertRaises(sim.Failure):
            sim.strict_json('{"a":1,"a":2}')
        for url in ('http://host/api/v1/gateway/services/key', 'https://user:pass@host/api/v1/gateway/services/key',
                    'https://host/api/v1/gateway/services/key?apiKey=value'):
            with self.assertRaises(sim.Failure):
                sim.endpoint(url)

    def test_utc_null_collection_and_scalar_comparison(self):
        model = self.models['staffAssignment']
        expected = {'effectiveFrom': '2026-11-01T00:00:00Z', 'storeIds': [{'id': 9007199254740993}, {'id': 42}]}
        actual = {'effectiveFrom': '2026-11-01 00:00:00.000', 'storeIds': [{'id': 42}, {'id': '9007199254740993'}]}
        sim.compare(actual, expected, model)
        actual['storeIds'][1]['id'] = 9007199254740992.0
        with self.assertRaises(sim.Failure):
            sim.compare(actual, expected, model)

    def test_transport_writes_once_and_unexpected_identity_precision_is_rejected(self):
        from urllib.error import URLError

        class BrokenOpener:
            calls = 0

            def open(self, *_a, **_kw):
                self.calls += 1
                raise URLError('private transport diagnostic')

        gateway = object.__new__(sim.Gateway)
        gateway.requests, gateway.last = 0, 0
        gateway.url, gateway.key, gateway.opener = 'https://example.test/service', 'test-only', BrokenOpener()
        with self.assertRaisesRegex(sim.Failure, 'transport'):
            gateway.call('merchant', 'create', fields={'code': 'fixture'})
        self.assertEqual(gateway.opener.calls, 1)
        for value in (True, 1.0, '01', '-1', '9223372036854775808'):
            with self.subTest(value=value), self.assertRaises(sim.Failure):
                sim.identity(value)

    def test_request_and_pagination_budget(self):
        gateway = object.__new__(sim.Gateway)
        gateway.requests = 500
        with self.assertRaisesRegex(sim.Failure, 'budget'):
            gateway.call('merchant', 'query')
        pages = iter([
            ({'pagination': {'total': 2, 'pageNum': 1, 'pageSize': 100}, 'values': [{'id': 1}]}, ''),
        ])
        gateway.call = lambda *_a, **_kw: next(pages)
        with self.assertRaisesRegex(sim.Failure, 'incomplete'):
            gateway.scan('merchant')

    def test_secret_file_modes_and_no_symlink(self):
        path = Path(self.temp.name) / 'key'
        path.write_text('fake-test-key')
        os.chmod(path, 0o600)
        self.assertEqual(sim.secret(path), 'fake-test-key')
        os.chmod(path, 0o644)
        with self.assertRaises(sim.Failure):
            sim.secret(path)
        alias = Path(self.temp.name) / 'link'
        alias.symlink_to(path)
        with self.assertRaises(OSError):
            sim.secret(alias)

    def test_inspect_instance_readonly_on_empty_and_populated_gateway(self):
        empty_res = sim.inspect_instance(self.models, self.gateway)
        self.assertTrue(empty_res['empty'])
        self.assertEqual(empty_res['totalRecords'], 0)
        self.assertTrue(empty_res['readOnly'])
        self.assertFalse(empty_res['liveAccepted'])
        self.assertEqual(set(empty_res['counts']), set(self.models))
        self.assertEqual(self.gateway.writes, 0)

        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.add_effects()
        writes_before = self.gateway.writes
        pop_res = sim.inspect_instance(self.models, self.gateway)
        self.assertFalse(pop_res['empty'])
        self.assertEqual(pop_res['totalRecords'], 94)
        self.assertTrue(pop_res['readOnly'])
        self.assertFalse(pop_res['liveAccepted'])
        self.assertEqual(pop_res['counts']['bookingOrder'], 9)
        self.assertEqual(self.gateway.writes, writes_before)

    def test_gateway_client_uses_capability_subpaths_and_reads_server_operation_id(self):
        seen = []

        class MockHeaders:
            def __init__(self, op_id=None):
                self._op_id = op_id

            def get_content_type(self):
                return 'application/json'

            def get(self, key, default=None):
                if key == 'X-Magic-Operation-ID':
                    return self._op_id
                return default

        class MockResponse:
            status = 200

            def __init__(self, payload, op_id=None):
                self._payload = payload
                self.headers = MockHeaders(op_id=op_id)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self._payload

        responses = iter([
            MockResponse(b'{"values":[],"pagination":{"total":0,"pageNum":1,"pageSize":100}}'),
            MockResponse(b'{"value":{"id":100,"code":"M01"}}'),
            MockResponse(b'{"value":{"id":100},"receipt":{"operationId":"a1b2"}}', op_id='deadbeef' * 4),
        ])

        class WireOpener:
            def open(self, req, timeout=30):
                seen.append((req.get_method(), req.full_url, req.data))
                return next(responses)

        gw = object.__new__(sim.Gateway)
        gw.url = 'https://example.test/api/v1/gateway/services/chess_room_booking_simulation'
        gw.key = 'test-only'
        gw.opener = WireOpener()
        gw.requests, gw.last = 0, 0

        res_query, _ = gw.call('merchant', 'query', pagination={'pageNum': 1, 'pageSize': 100})
        self.assertEqual(res_query['values'], [])
        val_get = gw.get('merchant', 100)
        self.assertEqual(val_get['id'], 100)
        res_create, op_id = gw.call('merchant', 'create', fields={'code': 'M01'})
        self.assertEqual(res_create['value']['id'], 100)
        self.assertEqual(op_id, 'deadbeef' * 4)

        self.assertEqual(
            seen,
            [
                (
                    'GET',
                    'https://example.test/api/v1/gateway/services/chess_room_booking_simulation/merchant_query?_pageNum=1&_pageSize=100&_needTotal=true&_viewType=detail',
                    None,
                ),
                (
                    'GET',
                    'https://example.test/api/v1/gateway/services/chess_room_booking_simulation/merchant_get/100',
                    None,
                ),
                (
                    'POST',
                    'https://example.test/api/v1/gateway/services/chess_room_booking_simulation/merchant_create',
                    b'{"code":"M01"}',
                ),
            ],
        )

    def test_accept_create_distinguishes_block_pipeline_and_source_receipt_entities(self):
        plain_model = {'name': 'plain', 'writeRules': None, 'blockInfo': []}
        accepted = sim.accept_create(
            {'value': {'id': 1001, 'version': 1}},
            '',
            {'entity': 'plain'},
            self.journal,
            model=plain_model,
        )
        self.assertEqual(accepted, {'id': '1001', 'operationId': '', 'status': 'received'})
        for strict_entity in ('merchant', 'bookingRule', 'bookingIntake'):
            with self.subTest(entity=strict_entity), self.assertRaisesRegex(sim.Failure, 'missing reliable receipt'):
                sim.accept_create(
                    {'value': {'id': 1002, 'version': 1}},
                    '',
                    {'entity': strict_entity},
                    self.journal,
                    model=self.models[strict_entity],
                )

    def test_verify_catches_tampered_action_input_missing_audit_and_plaintext_masking(self):
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)
        self.add_effects()

        # 1. Plaintext leakage in customerProfile get/query readback must fail masking assertion
        self.gateway.mask_customer_get = False
        with self.assertRaisesRegex(sim.Failure, 'masking'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.gateway.mask_customer_get = True

        self.gateway.mask_customer_scan = False
        with self.assertRaisesRegex(sim.Failure, 'masking'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.gateway.mask_customer_scan = True

        # 2. Missing action inputFields or audit time/subject must fail verify
        orig_reason = self.gateway.records['merchant'][0]['actionReason']
        self.gateway.records['merchant'][0]['actionReason'] = 'tampered'
        with self.assertRaisesRegex(sim.Failure, 'actionReason'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.gateway.records['merchant'][0]['actionReason'] = orig_reason

        orig_time = self.gateway.records['merchant'][0]['approvedAt']
        self.gateway.records['merchant'][0]['approvedAt'] = None
        with self.assertRaisesRegex(sim.Failure, 'timeField'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.gateway.records['merchant'][0]['approvedAt'] = orig_time

        orig_subj = self.gateway.records['merchant'][0]['approvedBy']
        self.gateway.records['merchant'][0]['approvedBy'] = '  '
        with self.assertRaisesRegex(sim.Failure, 'subjectField'):
            sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.gateway.records['merchant'][0]['approvedBy'] = orig_subj

        verified = sim.verify(self.plan, self.models, self.gateway, self.journal)
        self.assertEqual(verified['totalRecords'], 94)

    def test_gateway_put_update_and_delete_protocol_and_negative_probe_guard(self):
        seen = []

        class MockHeaders:
            @staticmethod
            def get_content_type():
                return 'application/json'

            @staticmethod
            def get(key, default=None):
                return 'deadbeef' * 4 if key == 'X-Magic-Operation-ID' else default

        class MockResponse:
            status = 200
            headers = MockHeaders()

            def __init__(self, payload):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self._payload

        responses = iter([
            MockResponse(b'{"value":{"id":100,"version":2},"receipt":{"apiVersion":"magic.entity-value-write/v1","operationId":"' + b'deadbeef' * 4 + b'","operation":"update","entity":"/chessRoomBooking/store","id":"100","version":"2","identity":' + sim.dumps(SCOPE).encode() + b'}}'),
            MockResponse(b'{"value":{"id":200},"receipt":{"apiVersion":"magic.entity-value-write/v1","operationId":"' + b'deadbeef' * 4 + b'","operation":"delete","entity":"/chessRoomBooking/openingException","id":"200","version":"1","identity":' + sim.dumps(SCOPE).encode() + b'}}'),
        ])

        class WireOpener:
            def open(self, req, timeout=30):
                seen.append((req.get_method(), req.full_url, req.data))
                return next(responses)

        gw = object.__new__(sim.Gateway)
        gw.url = 'https://example.test/api/v1/gateway/services/chess_room_booking_simulation'
        gw.key = 'test-only'
        gw.opener = WireOpener()
        gw.requests, gw.last = 0, 0

        res_u, op_u = gw.call('store', 'update', fields={'address': '新地址', 'version': 1}, value_id=100)
        sim.accept_update(res_u, op_u, {'entity': 'store', 'expectedVersion': 1}, 100, self.journal, model=self.models['store'])
        res_d, op_d = gw.call('openingException', 'delete', value_id=200, expected_version=1)
        sim.accept_delete(res_d, op_d, {'entity': 'openingException', 'expectedVersion': 1}, 200, self.journal, model=self.models['openingException'])

        self.assertEqual(seen, [
            ('PUT', 'https://example.test/api/v1/gateway/services/chess_room_booking_simulation/store_update/100', '{"address":"新地址","version":1}'.encode('utf-8')),
            ('DELETE', 'https://example.test/api/v1/gateway/services/chess_room_booking_simulation/openingException_delete/200?expectedVersion=1', None),
        ])

        # Verify deleteSteps execution removes record and verify() confirms absence
        with tempfile.TemporaryDirectory() as tmp:
            del_gw = FakeGateway(self.models)
            del_ac = FakeActionClient(del_gw)
            del_plan = copy.deepcopy(sim.simulation_plan('2026-11-01T00:00:00Z', 'unit-seed', mode='seed'))
            del_plan['deleteSteps'] = [{
                'key': 'del:openingException:maintenance:1',
                'entity': 'openingException',
                'targetKey': 'openingException:maintenance',
                'expectedVersion': 1,
            }]
            jn = sim.Journal(Path(tmp) / 'del', {'mode': 'delete-unit'})
            try:
                res_del = sim.run(del_plan, self.models, del_gw, jn, action_client=del_ac, skip_negative_probes=True)
                self.assertEqual(res_del['deletesConfirmed'], 1)
                self.assertEqual(del_gw.records['openingException'], [])
                ver_del = sim.verify(del_plan, self.models, del_gw, jn)
                self.assertEqual(ver_del['deletesConfirmed'], 1)
            finally:
                jn.close()

        # Negative probe failure guard
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions)

        class PermissiveGateway(FakeGateway):
            def call(self, entity, operation, fields=None, **kwargs):
                return {'value': {'id': 1, 'version': 1}}, CONTRACT['operationId']

        with self.assertRaisesRegex(sim.Failure, 'unexpectedly succeeded'):
            sim._run_negative_probes(self.plan, PermissiveGateway(self.models), self.journal)

    def test_action_client_rejects_http_200_error_envelope(self):
        class MockHeaders:
            @staticmethod
            def get_content_type():
                return 'application/json'

        class MockResponse:
            status = 200
            headers = MockHeaders()

            def __init__(self, payload):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self._payload

        responses = iter([
            MockResponse(b'{"error":{"code":409,"message":"stale expectedVersion"}}'),
            MockResponse(b'{"error":{"code":0},"value":{"version":"2"}}'),
        ])

        class WireOpener:
            def open(self, _req, timeout=30):
                return next(responses)

        client = object.__new__(sim.ActionClient)
        client.url = 'https://example.test/api/v1/apps/entity/action/execute/'
        client.token = 'test-only'
        client.application_key = 'chess-room-booking'
        client.opener = WireOpener()
        client.requests, client.last = 0, 0

        with self.assertRaisesRegex(sim.Failure, 'Apps action error'):
            client.execute(SCOPE, 'bookingOrder', 'check-in', '100', 1, 'deadbeef' * 4, {})

        ok_res = client.execute(SCOPE, 'bookingOrder', 'check-in', '100', 1, 'deadbeef' * 4, {})
        self.assertEqual(ok_res['value']['version'], '2')

    def test_validate_plan_rejects_client_audit_and_code_generator_fields(self):
        with_audit = copy.deepcopy(self.plan)
        entry_row = next(r for r in with_audit['directCreates'] if r['entity'] == 'complaintEntry')
        entry_row['values']['occurredAt'] = '2026-11-01T00:00:00Z'
        with self.assertRaisesRegex(ValueError, 'audit field forbidden on create'):
            sim.validate_plan(with_audit, list(self.models.values()))

        with_code = copy.deepcopy(self.plan)
        order_row = next(r for r in with_code['directCreates'] if r['entity'] == 'bookingOrder')
        order_row['values']['orderNo'] = 'CRB-MANUAL-001'
        with self.assertRaisesRegex(ValueError, 'codeGenerator field forbidden on create'):
            sim.validate_plan(with_code, list(self.models.values()))

        with_store_code = copy.deepcopy(self.plan)
        store_row = next(r for r in with_store_code['directCreates'] if r['entity'] == 'store')
        store_row['values']['code'] = 'STR-MANUAL-001'
        with self.assertRaisesRegex(ValueError, 'codeGenerator field forbidden on create'):
            sim.validate_plan(with_store_code, list(self.models.values()))

        store_model = self.models['store']
        tz_field = next(f for f in store_model['fields'] if f['name'] == 'timeZone')
        self.assertEqual(tz_field['spec']['defaultValue'], 'Asia/Shanghai')
        self.assertIn('in=Asia/Shanghai:', tz_field['spec']['constraint'])

        matched = sim._find_existing_master(
            [{'merchantId': {'id': 1}, 'name': '云弈静安旗舰店', 'code': 'STR-20261101000000-1001'}],
            'store',
            {'merchantId': {'id': 1}, 'name': '云弈静安旗舰店'},
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched['code'], 'STR-20261101000000-1001')

    def test_overlapping_booking_order_probe_uses_distinct_overlapping_payload(self):
        sim.run(self.plan, self.models, self.gateway, self.journal, action_client=self.actions, skip_negative_probes=True)
        captured_orders = []
        o02_row = next(r for r in self.plan['directCreates'] if r['key'] == 'bookingOrder:O02')
        o02_vals = sim.resolve(o02_row['values'], self.journal.data['records'])
        orig_call = self.gateway.call

        def intercept_call(entity, operation, fields=None, **kwargs):
            if entity == 'bookingOrder' and operation == 'create':
                captured_orders.append(copy.deepcopy(fields))
                raise sim.Failure('HTTP 409: time window overlap')
            return orig_call(entity, operation, fields=fields, **kwargs)

        self.gateway.call = intercept_call
        try:
            sim._run_negative_probes(self.plan, self.gateway, self.journal, action_client=self.actions)
        finally:
            self.gateway.call = orig_call
        self.assertEqual(len(captured_orders), 3)
        overlap_payload = captured_orders[0]
        self.assertNotEqual(overlap_payload, o02_vals)
        self.assertLess(sim.instant(overlap_payload['startAt']), sim.instant(o02_vals['endAt']))
        self.assertGreater(sim.instant(overlap_payload['endAt']), sim.instant(o02_vals['startAt']))

    def test_ssl_context_and_target_address_sni_handler(self):
        ca_path = '/etc/ssl/certs/ca-certificates.crt'
        if not Path(ca_path).is_file():
            self.skipTest('system CA bundle unavailable')
        ctx = sim._ssl_context(ca_file=ca_path, trust_leaf=True)
        if hasattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN'):
            self.assertTrue(ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN)

        default_handler = sim._make_https_handler(ctx, target_address='')
        self.assertIs(type(default_handler), HTTPSHandler)

        target_handler = sim._make_https_handler(ctx, target_address='192.168.13.47')
        self.assertIsNot(type(target_handler), HTTPSHandler)

        old_env = os.environ.get('MAGICTEST_TARGET_ADDRESS')
        try:
            os.environ['MAGICTEST_TARGET_ADDRESS'] = '192.168.13.47'
            env_handler = sim._make_https_handler(ctx)
            self.assertIsNot(type(env_handler), HTTPSHandler)
            gw = sim.Gateway('https://panel.local.vpc/api/v1/gateway/services/crb', 'k', ca_file=ca_path, trust_leaf=True)
            act = sim.ActionClient('https://panel.local.vpc/api/v1/apps/entity/action/execute/', 'tok', ca_file=ca_path, trust_leaf=True)
            self.assertIsNotNone(gw.opener)
            self.assertIsNotNone(act.opener)
        finally:
            if old_env is None:
                os.environ.pop('MAGICTEST_TARGET_ADDRESS', None)
            else:
                os.environ['MAGICTEST_TARGET_ADDRESS'] = old_env


if __name__ == '__main__':
    unittest.main()
