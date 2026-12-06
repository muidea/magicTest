"""Serial writes, durable recovery and complete readback over the public service."""
import json
from pathlib import Path
import re
import time
from datetime import datetime, timedelta, timezone
from .client import RemoteFailure
from .common import ENTITIES, Failure, RELATIONS, digest, identity, instant, require, same_fields, utc, write_json
from .plan import cycle

ROOT = Path(__file__).resolve().parents[2]
_MNT_CODE_RE = re.compile(r'^MNT-\d{14}-\d{4,}$')


def stored_row(value):
    if isinstance(value, dict):
        return {k: identity(v) if k in ('id', 'version') and v is not None else stored_row(v) for k, v in value.items()}
    if isinstance(value, list):
        return [stored_row(v) for v in value]
    return value


class Runner:
    def __init__(self, config, plan, journal, gateway, progress=None, action_client=None):
        self.config, self.plan, self.journal, self.gateway = config, plan, journal, gateway
        self.progress = progress or (lambda *_: None)
        self.action_client = action_client
        self.inventory = None

    def preflight(self):
        # API-key-only: these are actual service reads, not admin/catalog requests.
        self.inventory = {entity: self.gateway.scan(entity) for entity in ENTITIES}
        self.journal.remember('serviceUrl', self.config['serviceUrl'])
        return {entity: len(rows) for entity, rows in self.inventory.items()}

    def resolve(self, fields):
        mapping = self.journal.mapping()
        result = {}
        for name, value in fields.items():
            if isinstance(value, dict) and set(value) == {'$ref'}:
                require(value['$ref'] in mapping, 'referenced bootstrap record has not been confirmed')
                result[name] = {'id': identity(mapping[value['$ref']])}
            else:
                result[name] = value
        return result

    def recover(self, intent):
        payload = intent['payload']
        entity, value_id = intent['entity'], intent['id']
        if not value_id:
            if intent['operation'] == 'update':
                value_id = payload['id']
            else:
                require(entity != 'telemetry', 'unknown telemetry create without returned ID; stop for owner reconciliation (no uniqueness proof)')
                if 'code' in payload['fields']:
                    matches = [row for row in self.gateway.scan(entity) if row.get('code') == payload['fields']['code']]
                else:
                    matches = [row for row in self.gateway.scan(entity)
                               if identity(row.get('device', {}).get('id')) == payload['fields']['device']['id']
                               and instant(row.get('performedAt')) == instant(payload['fields']['performedAt'])
                               and row.get('summary') == payload['fields'].get('summary')]
                require(len(matches) == 1, 'unknown create is absent/ambiguous; never automatically resend it')
                value_id = identity(matches[0]['id'])
        row = self.gateway.get(entity, value_id)
        expected = dict(payload['fields'])
        if intent['operation'] == 'update':
            expected['version'] = str(int(expected['version']) + 1)
        require(same_fields(stored_row(row), expected), 'unknown result conflicts with current record; manual reconciliation required')
        self.journal.mark(intent['key'], 'satisfied', stored_row(row), 'postcondition satisfied; original commit attribution unproven', identity(value_id))
        return row

    def execute(self, op):
        intent = self.journal.intent(op['key'])
        if intent:
            require(intent['entity'] == op['entity'] and intent['operation'] == op['operation'], 'intent type mismatch')
            if intent['state'] in ('confirmed', 'satisfied'):
                return
            require(intent['state'] in ('prepared', 'unknown'), 'previous intent rejected; do not silently replace it')
            self.recover(intent)
            return
        require(all(i['state'] in ('confirmed', 'satisfied') for i in self.journal.intents()),
                'resolve the original unfinished intent before starting another write')
        fields = self.resolve(op['fields'])
        entity, kind = op['entity'], op['operation']
        payload = {'fields': fields}
        if kind == 'update':
            mapping = self.journal.mapping()
            require(op['target'] in mapping, 'update target not owned by this run')
            value_id = identity(mapping[op['target']])
            before = stored_row(self.gateway.get(entity, value_id))
            # Only a new explicitly planned update may read a fresh owner version.
            fields['version'] = identity(before.get('version'))
            payload['id'] = value_id
            if op.get('expectedFields') is not None:
                require(same_fields(before, self.resolve(op['expectedFields'])), 'explicit update precondition changed')
        else:
            value_id = None
            require(self.inventory is not None, 'service preflight required')
            for row in self.inventory[entity]:
                if 'code' in fields:
                    collision = row.get('code') == fields['code']
                elif entity == 'maintenance':
                    collision = (identity(row.get('device', {}).get('id')) == fields['device']['id']
                                 and instant(row.get('performedAt')) == instant(fields['performedAt'])
                                 and row.get('summary') == fields.get('summary'))
                else:
                    collision = (identity(row.get('device', {}).get('id')) == fields['device']['id']
                                 and instant(row.get('sampledAt')) == instant(fields['sampledAt']))
                require(not collision, 'natural key already exists outside this prepared intent; refusing adoption')
        # Reserve at least the write request before persisting prepared state.
        require(self.journal.meta('requests', 0) < self.config['run']['maxRequests'], 'request budget exhausted before write')
        self.journal.prepare(op, payload)
        try:
            response = self.gateway.call(entity, kind, fields=fields, value_id=value_id)
            receipt = response.get('receipt')
            if isinstance(receipt, dict) and isinstance(receipt.get('identity'), dict) and self.journal.meta('executionIdentity') is None:
                with self.journal.db:
                    self.journal.set_meta('executionIdentity', receipt['identity'])
            row = response.get('value')
            require(isinstance(row, dict), 'write returned no value')
            value_id = identity(row.get('id'))
            if kind == 'update':
                require(value_id == payload['id'], 'write returned the wrong record')
            # Persist returned ID before any follow-up I/O, so missing GET can be recovered without a create replay.
            self.journal.mark(op['key'], 'prepared', note='write response received', value_id=value_id)
            actual = stored_row(self.gateway.get(entity, value_id))
            expected = dict(fields)
            if kind == 'update':
                expected['version'] = str(int(expected['version']) + 1)
            require(same_fields(actual, expected), 'post-write independent GET differs from submitted fields')
            self.journal.mark(op['key'], 'confirmed', actual, 'Gateway response and GET agree', value_id)
            if kind == 'create':
                self.inventory[entity].append(row)
        except BaseException:
            self.journal.mark(op['key'], 'unknown', note='interrupted/error; query original result before further writes')
            raise

    def _bootstrap_done(self):
        return all(
            self.journal.intent(op['key']) and self.journal.intent(op['key'])['state'] in ('confirmed', 'satisfied')
            for op in self.plan['bootstrap']
        )

    def phase(self, name):
        require(name in ('bootstrap', 'backfill'), 'unknown plan phase')
        if name == 'backfill':
            require(self._bootstrap_done(), 'bootstrap must finish before backfill')
        for index, op in enumerate(self.plan[name], 1):
            self.execute(op)
            if index % 20 == 0 or index == len(self.plan[name]):
                self.progress(name, index, len(self.plan[name]))
        self.export()

    def collect(self, count):
        require(self._bootstrap_done(), 'bootstrap must finish before collect')
        completed = self.journal.meta('completedCycles', 0)
        maximum = self.config['run']['maxCycles']
        require(type(count) is int and 1 <= count <= maximum - completed, 'cycles exceed remaining run budget')
        for step in range(count):
            index = self.journal.meta('completedCycles', 0)
            key = f'cycle:{index}'
            ops = self.journal.meta(key)
            if ops is None:
                now = datetime.now(timezone.utc)
                previous = self.journal.meta('lastSampleAt')
                require(previous is None or instant(previous) < now, 'clock did not advance; refusing duplicate/older samples')
                ops = cycle(self.config, index, utc(now))
                self.journal.remember(key, ops)
            for op in ops:
                self.execute(op)
            first_telemetry = next((op for op in ops if op['entity'] == 'telemetry'), ops[0])
            with self.journal.db:
                self.journal.set_meta('lastSampleAt', first_telemetry['fields'].get('sampledAt') or utc(datetime.now(timezone.utc)))
                self.journal.set_meta('completedCycles', index + 1)
            self.progress('collect', index + 1, maximum)
            self.export()
            if step + 1 < count:
                time.sleep(self.config['run']['intervalSeconds'])

    def _wait_for_derived_alarms(self, device_ids, min_count=1, exact_count=None, timeout=15.0, poll_interval=0.5):
        deadline = time.monotonic() + timeout
        while True:
            matching = [
                row for row in self.gateway.scan('alarm')
                if identity(row.get('device', {}).get('id')) in device_ids
            ]
            if exact_count is not None:
                if len(matching) >= exact_count:
                    require(len(matching) == exact_count,
                            f'expected {exact_count} derived alarms, found {len(matching)}')
                    return matching
            elif len(matching) >= min_count:
                return matching
            if time.monotonic() >= deadline:
                target = exact_count if exact_count is not None else min_count
                raise Failure(f'timed out waiting for {target} derived alarms (got {len(matching)})')
            time.sleep(poll_interval)

    def _wait_for_replay_v3_settled(self, device_ids, expected_count, timeout=30.0, poll_interval=0.5):
        """Wait until replay-v3 async heartbeat and alarm convergence effects reach final sample."""
        tel_times = [instant(step['fields']['sampledAt']) for step in self.plan['backfill'] if step['entity'] == 'telemetry']
        max_ts = max(tel_times) if tel_times else None
        deadline = time.monotonic() + timeout
        last_err = None
        last_count = 0
        while True:
            matching = [
                row for row in self.gateway.scan('alarm')
                if identity(row.get('device', {}).get('id')) in device_ids
            ]
            last_count = len(matching)
            if last_count > expected_count:
                require(last_count == expected_count,
                        f'expected {expected_count} derived alarms, found {last_count}')
            if last_count == expected_count:
                try:
                    if max_ts is not None:
                        for did in sorted(device_ids):
                            dev = self.gateway.get('device', did)
                            last_seen = dev.get('lastSeenAt') if isinstance(dev, dict) else None
                            if last_seen is None or instant(last_seen) < max_ts:
                                raise Failure(f'telemetry-heartbeat has not yet reached {max_ts!r} for device {did}')
                    self._verify_replay_v3_alarm_oracle(matching)
                    return matching
                except Failure as exc:
                    last_err = exc
            if time.monotonic() >= deadline:
                if last_err is not None:
                    raise last_err
                raise Failure(f'timed out waiting for {expected_count} converged derived alarms (got {last_count})')
            time.sleep(poll_interval)

    def _verify_replay_v3_alarm_oracle(self, owned_alarms):
        cases = json.loads((ROOT / 'fixtures/threshold-v3/cases.json').read_text(encoding='utf-8'))
        rule_keys = {rule['metric']: rule['key'] for rule in cases['rules']}
        rule_meta = {rule['metric']: rule for rule in cases['rules']}
        # Convergence (P-06/P-09) deduplicates by (device, metric, ruleKey), increments hitCount on repeated breaches,
        # and auto-resolves active alarms when a subsequent non-null sample falls within thresholds.
        converged = {}
        for sample in cases['liveSequence']:
            occ = utc(instant(sample['record']['sampledAt']))
            breached = {item['metric']: item for item in sample['expected']}
            for metric, rule in rule_meta.items():
                val = sample['record'].get(metric)
                if val is None:
                    continue
                if metric in breached:
                    entry = converged.get(metric)
                    if entry is None or entry['status'] == 'resolved':
                        converged[metric] = {
                            'occurredAt': occ,
                            'lastSampledAt': occ,
                            'metric': metric,
                            'severity': breached[metric]['severity'],
                            'ruleKey': rule['key'],
                            'observedValue': float(val),
                            'status': 'open',
                            'hitCount': 1,
                        }
                    else:
                        entry['lastSampledAt'] = occ
                        entry['observedValue'] = float(val)
                        entry['hitCount'] += 1
                else:
                    entry = converged.get(metric)
                    if entry is not None and entry['status'] in ('open', 'acknowledged'):
                        entry['lastSampledAt'] = occ
                        entry['observedValue'] = float(val)
                        entry['status'] = 'resolved'
        expected_tuples = [
            (
                item['occurredAt'],
                item['lastSampledAt'],
                item['metric'],
                item['severity'],
                item['ruleKey'],
                item['observedValue'],
                item['hitCount'],
            )
            for item in converged.values()
        ]
        require(len(owned_alarms) == len(expected_tuples),
                f'replay-v3 converged alarm count {len(owned_alarms)} != {len(expected_tuples)}')
        actual_tuples = []
        for row in owned_alarms:
            code = str(row.get('code') or '')
            require(code.startswith('DTA-'), f'derived alarm missing DTA- code prefix: {code!r}')
            require(isinstance(row.get('title'), str) and bool(row['title'].strip()), 'derived alarm title blank')
            require(row.get('metric') in rule_keys, f'derived alarm metric mismatch: {row.get("metric")!r}')
            require(row.get('observedValue') is not None, 'derived alarm missing observedValue')
            require(bool(str(row.get('convergenceKey') or '').startswith('CONV-')), f'missing CONV- convergenceKey: {row!r}')
            actual_tuples.append((
                utc(instant(row['occurredAt'])),
                utc(instant(row['lastSampledAt'])),
                row['metric'],
                row['severity'],
                row['ruleKey'],
                float(row['observedValue']),
                int(row.get('hitCount') or 0),
            ))
        require(sorted(actual_tuples) == sorted(expected_tuples),
                f'replay-v3 converged alarm fields disagree with oracle: {actual_tuples!r} vs {expected_tuples!r}')

    def replay_checks(self):
        checks = self.plan.get('replayChecks')
        require(isinstance(checks, dict), 'replayChecks require replay-v3 scenario')
        self.phase('bootstrap')
        self.phase('backfill')

        idempotent_fields = self.resolve(checks['idempotentSample'])
        response = self.gateway.call('telemetry', 'create', fields=idempotent_fields)
        row = response.get('value')
        require(isinstance(row, dict), 'idempotent replay returned no value')
        original_id = self.journal.mapping()[checks['idempotentSourceKey']]
        require(identity(row.get('id')) == original_id, 'idempotent telemetry retry created a different record')

        conflict_fields = self.resolve(checks['conflictSample'])
        rejected = False
        try:
            self.gateway.call('telemetry', 'create', fields=conflict_fields)
        except RemoteFailure as error:
            require(error.status == 409 or (error.status == 200 and error.code is not None),
                    'unexpected failure mode for conflicting telemetry retry')
            rejected = True
        require(rejected, 'conflicting telemetry sample was not rejected')

        expected = checks['expectedDerivedAlarms']
        mapping = self.journal.mapping()
        owned_device_ids = {v for k, v in mapping.items() if k.startswith('device:')}
        self._wait_for_replay_v3_settled(owned_device_ids, expected['total'])

        verification = self.verify()
        derived = verification['derivedAlarms']
        require(derived['total'] == expected['total']
                and derived['bySeverity'].get('major', 0) == expected['major']
                and derived['bySeverity'].get('critical', 0) == expected['critical']
                and derived['bySeverity'].get('minor', 0) == expected['minor'],
                'derived alarm counts disagree with replay oracle')
        return {'status': 'pass', 'idempotentRetry': 'passed', 'conflictRejection': 'passed',
                'derivedAlarms': derived, 'verification': verification}

    def execute_actions(self):
        """Exercise full 6/6 actions, linked maintenance closure, and negative probes."""
        if self.action_client is None:
            return {'status': 'skipped', 'reason': 'no actionClient configured'}
        scope = self.journal.meta('executionIdentity')
        require(isinstance(scope, dict) and scope.get('deploymentId'), 'missing executionIdentity from Gateway create receipts')
        executed = self.journal.meta('executedActions', {})
        neg_probes = list(self.journal.meta('negativeProbes', []) or [])
        mapping = self.journal.mapping()

        def _op_id(key):
            return digest({'runId': self.config['run']['runId'], 'actionKey': key}).removeprefix('sha256:')[:32]

        def _record_probe(name):
            if name not in neg_probes:
                neg_probes.append(name)
                with self.journal.db:
                    self.journal.set_meta('negativeProbes', neg_probes)

        def _run_action(step_key, entity, action, record_id, fields=None, audit_non_empty=()):
            if step_key in executed:
                return executed[step_key]
            current = self.gateway.get(entity, record_id)
            ver = int(identity(current['version']))
            res = self.action_client.execute(scope, entity, action, record_id, ver, _op_id(step_key), fields=fields)
            actual = stored_row(self.gateway.get(entity, record_id))
            if fields:
                require(same_fields(actual, fields), f'action {entity}.{action} readback differs from submitted inputs')
            for audit_field in audit_non_empty:
                require(actual.get(audit_field) is not None and bool(str(actual.get(audit_field)).strip()),
                        f'action {entity}.{action} missing audit field {audit_field}')
            executed[step_key] = {
                'entity': entity,
                'action': action,
                'id': identity(record_id),
                'version': ver + 1,
                'expectedFields': dict(fields or {}),
                'auditNonEmpty': list(audit_non_empty),
            }
            with self.journal.db:
                self.journal.set_meta('executedActions', executed)
            return res

        def _expect_rejected(probe_name, fn):
            if probe_name in neg_probes:
                return
            rejected = False
            try:
                fn()
            except RemoteFailure:
                rejected = True
            require(rejected, f'negative probe did not reject: {probe_name}')
            _record_probe(probe_name)

        scenario = self.config['run']['scenario']
        owned_device_ids = {v for k, v in mapping.items() if k.startswith('device:')}
        retired_dev_id = None

        if scenario == 'live-stream-v1':
            for n in range(1, 9):
                dev_id = mapping.get(f'device:DEV-{n:03}')
                if dev_id:
                    row = self.gateway.get('device', dev_id)
                    if row.get('lifecycleStatus') == 'standby':
                        _run_action(f'activate:DEV-{n:03}', 'device', 'activate', dev_id)
            # Exercise device.standby (running -> standby) and reactivate DEV-008
            dev8_id = mapping.get('device:DEV-008')
            if dev8_id:
                d8 = self.gateway.get('device', dev8_id)
                if d8.get('lifecycleStatus') == 'running' and 'standby:DEV-008' not in executed:
                    _run_action('standby:DEV-008', 'device', 'standby', dev8_id)
                d8 = self.gateway.get('device', dev8_id)
                if d8.get('lifecycleStatus') == 'standby':
                    _run_action('reactivate:DEV-008', 'device', 'activate', dev8_id)
            if mapping.get('device:DEV-009'):
                d9 = self.gateway.get('device', mapping['device:DEV-009'])
                if d9.get('lifecycleStatus') == 'standby':
                    _run_action('enter-maintenance:DEV-009', 'device', 'enter-maintenance', mapping['device:DEV-009'],
                                {'actionReason': '定期轴承点检与动平衡校验'},
                                audit_non_empty=('maintainedBy', 'maintainedAt'))
            if mapping.get('device:DEV-012'):
                retired_dev_id = mapping['device:DEV-012']
                d12 = self.gateway.get('device', retired_dev_id)
                if d12.get('lifecycleStatus') != 'retired':
                    _run_action('retire:DEV-012', 'device', 'retire', retired_dev_id,
                                {'actionReason': '设备达到报废年限退出运行'},
                                audit_non_empty=('retiredBy', 'retiredAt'))
                _expect_rejected(
                    'retired-device-telemetry-create',
                    lambda: self.gateway.call('telemetry', 'create', fields={
                        'device': {'id': identity(retired_dev_id)},
                        'sampledAt': utc(datetime.now(timezone.utc) - timedelta(seconds=1)),
                        'temperature': 30.0,
                    }),
                )
                _expect_rejected(
                    'retired-device-maintenance-create',
                    lambda: self.gateway.call('maintenance', 'create', fields={
                        'device': {'id': identity(retired_dev_id)},
                        'kind': 'inspection',
                        'performedAt': utc(datetime.now(timezone.utc) - timedelta(seconds=1)),
                        'technician': '张明远',
                        'summary': '报废设备禁止派单探针',
                    }),
                )
                d12_cur = self.gateway.get('device', retired_dev_id)
                _expect_rejected(
                    'retired-device-activate-action',
                    lambda: self.action_client.execute(
                        scope, 'device', 'activate', retired_dev_id, int(identity(d12_cur['version'])), _op_id('neg-retired-activate')
                    ),
                )
        elif scenario == 'replay-v3' and mapping.get('device:DTA-DEVICE-001'):
            d1_id = mapping['device:DTA-DEVICE-001']
            d1 = self.gateway.get('device', d1_id)
            if d1.get('lifecycleStatus') == 'standby':
                _run_action('activate:DTA-DEVICE-001', 'device', 'activate', d1_id)
            d1 = self.gateway.get('device', d1_id)
            if d1.get('lifecycleStatus') == 'running' and 'standby:DTA-DEVICE-001' not in executed:
                _run_action('standby:DTA-DEVICE-001', 'device', 'standby', d1_id)
            d1 = self.gateway.get('device', d1_id)
            if d1.get('lifecycleStatus') == 'standby':
                _run_action('reactivate:DTA-DEVICE-001', 'device', 'activate', d1_id)

        # Wait deterministically for derived alarms & select target for full closure loop
        alarms = self._wait_for_derived_alarms(
            owned_device_ids,
            exact_count=3 if scenario == 'replay-v3' else None,
            min_count=1,
        )
        closure_alarm_id = self.journal.meta('closureAlarmId')
        if closure_alarm_id is None:
            open_alarms = [r for r in alarms if r.get('status') == 'open']
            require(len(open_alarms) > 0, 'expected at least one open derived alarm for closure loop')
            closure_alarm = open_alarms[0]
            closure_alarm_id = identity(closure_alarm['id'])
            closure_device_id = identity(closure_alarm['device']['id'])
            self.journal.remember('closureAlarmId', closure_alarm_id)
            self.journal.remember('closureDeviceId', closure_device_id)
        else:
            closure_device_id = self.journal.meta('closureDeviceId')

        # 1. Acknowledge alarm
        target_alarm = self.gateway.get('alarm', closure_alarm_id)
        if target_alarm.get('status') == 'open':
            _run_action(f'ack:{closure_alarm_id}', 'alarm', 'acknowledge', closure_alarm_id,
                        audit_non_empty=('acknowledgedBy', 'acknowledgedAt'))

        # 2. Transition alarm device to maintenance, create linked work order & drive to closed
        target_dev = self.gateway.get('device', closure_device_id)
        if target_dev.get('lifecycleStatus') in ('standby', 'running'):
            _run_action(f'enter-maintenance:closure:{closure_device_id}', 'device', 'enter-maintenance',
                        closure_device_id, {'actionReason': '告警联动检修与阈值复核'},
                        audit_non_empty=('maintainedBy', 'maintainedAt'))

        closure_times = self.journal.meta('closureTimes')
        if closure_times is None:
            now = datetime.now(timezone.utc)
            closure_times = {
                'performedAt': utc(now - timedelta(seconds=10)),
                'completedAt': utc(now - timedelta(seconds=5)),
            }
            self.journal.remember('closureTimes', closure_times)

        # Negative probe: cross-device alarm link on maintenance must be rejected
        other_devs = [
            did for did in owned_device_ids
            if did != closure_device_id and did != retired_dev_id
            and self.gateway.get('device', did).get('lifecycleStatus') != 'retired'
        ]
        if other_devs:
            _expect_rejected(
                'cross-device-maintenance-alarm',
                lambda: self.gateway.call('maintenance', 'create', fields={
                    'device': {'id': identity(other_devs[0])},
                    'alarm': {'id': identity(closure_alarm_id)},
                    'kind': 'repair',
                    'performedAt': closure_times['performedAt'],
                    'technician': '陈志强',
                    'summary': '跨设备关联告警负例探针',
                }),
            )

        linked_key = 'maintenance:MNT-LINKED-01'
        self.execute({
            'key': linked_key,
            'entity': 'maintenance',
            'operation': 'create',
            'fields': {
                'device': {'id': identity(closure_device_id)},
                'alarm': {'id': identity(closure_alarm_id)},
                'kind': 'repair',
                'performedAt': closure_times['performedAt'],
                'technician': '陈志强',
                'summary': '告警关联伺服驱动温度与负载联合检修',
                'cost': 350.0,
                'notes': '关联告警闭环派单',
            },
        })
        mapping = self.journal.mapping()
        linked_id = mapping[linked_key]
        linked_row = stored_row(self.gateway.get('maintenance', linked_id))
        maint_code = str(linked_row.get('code') or '')
        require(_MNT_CODE_RE.fullmatch(maint_code) is not None, f'unexpected maintenance code: {maint_code!r}')

        _run_action(f'{linked_key}:start', 'maintenance', 'start', linked_id,
                    audit_non_empty=('startedBy', 'startedAt'))
        # Negative probe: verified action without completedAt must be rejected
        cur_mnt = self.gateway.get('maintenance', linked_id)
        if cur_mnt.get('status') in ('open', 'in_progress'):
            _expect_rejected(
                'maintenance-verified-missing-completed-at',
                lambda: self.action_client.execute(
                    scope, 'maintenance', 'verify', linked_id,
                    int(identity(cur_mnt['version'])), _op_id('neg-mnt-verify-no-completed-at'),
                    fields={},
                ),
            )
        _run_action(f'{linked_key}:verify', 'maintenance', 'verify', linked_id,
                    {'completedAt': closure_times['completedAt']},
                    audit_non_empty=('verifiedBy', 'verifiedAt'))
        _run_action(f'{linked_key}:close', 'maintenance', 'close', linked_id,
                    audit_non_empty=('closedBy', 'closedAt'))

        # Cancel one seeded open maintenance work order when present (live-stream-v1)
        if 'maintenance:MNT-001' in mapping:
            mnt1_id = mapping['maintenance:MNT-001']
            cur_m1 = self.gateway.get('maintenance', mnt1_id)
            if cur_m1.get('status') in ('open', 'in_progress'):
                _run_action('maintenance:MNT-001:cancel', 'maintenance', 'cancel', mnt1_id,
                            audit_non_empty=('canceledBy', 'canceledAt'))

        # 3. Verify maintenance.onClose ScriptActionEffect atomically activated device and resolved linked alarm
        cur_dev = self.gateway.get('device', closure_device_id)
        require(cur_dev.get('lifecycleStatus') == 'running',
                f'maintenance.close onClose failed to activate device {closure_device_id}: {cur_dev}')
        refreshed_alarm = self.gateway.get('alarm', closure_alarm_id)
        require(refreshed_alarm.get('status') == 'resolved',
                f'maintenance.close onClose failed to resolve linked alarm {closure_alarm_id}: {refreshed_alarm}')
        require(bool(str(refreshed_alarm.get('resolution') or '').strip()),
                f'maintenance.close resolved alarm missing resolution: {refreshed_alarm}')

        # Negative probes: P-03 forged audit field & P-10 forged codeGenerator code
        _expect_rejected(
            'forged-audit-location-created-at',
            lambda: self.gateway.call('location', 'create', fields={
                'code': f'DM-NEG-AUD-{self.config["run"]["runId"]}',
                'name': 'Audit Forgery Probe',
                'kind': 'site',
                'createdAt': '2020-01-01T00:00:00Z',
            }),
        )
        _expect_rejected(
            'forged-codegen-maintenance-code',
            lambda: self.gateway.call('maintenance', 'create', fields={
                'code': 'MNT-FORGED-9999',
                'device': {'id': identity(closure_device_id)},
                'kind': 'inspection',
                'performedAt': closure_times['performedAt'],
                'technician': '陈志强',
                'summary': 'CodeGenerator 伪造编号负例探针',
            }),
        )

        # Negative probe: stale version update on owned device must be rejected
        cur_probe_dev = self.gateway.get('device', closure_device_id)
        stale_ver = max(0, int(identity(cur_probe_dev['version'])) - 1)
        _expect_rejected(
            'stale-version-device-update',
            lambda: self.gateway.call('device', 'update',
                                      fields={'name': cur_probe_dev['name'], 'version': stale_ver},
                                      value_id=closure_device_id),
        )
        return {'status': 'passed', 'executedCount': len(executed), 'negativeProbes': list(neg_probes)}

    def update(self, entity, logical, fields, expected):
        allowed = {
            'location': {'name', 'description', 'sortOrder', 'parent'},
            'category': {'name', 'description', 'sortOrder'},
            'device': {'name', 'description', 'category', 'location', 'manufacturer',
                       'model', 'serialNumber', 'commissionedOn', 'connectionStatus', 'lastSeenAt',
                       'assetNo', 'ipAddress', 'firmwareVersion', 'ratedPowerKw', 'warrantyExpiresOn', 'ownerDepartment'},
            'maintenance': {'completedAt', 'technician', 'summary', 'cost', 'notes'},
        }
        require(entity in allowed and isinstance(fields, dict) and fields and set(fields) <= allowed[entity], 'update includes forbidden fields')
        require(isinstance(expected, dict) and set(expected) == set(fields), 'explicit update needs matching expectedFields for every changed field')
        if 'connectionStatus' in fields:
            require(fields['connectionStatus'] in ('online', 'offline', 'unknown'), 'invalid connectionStatus')
        for name in RELATIONS.get(entity, {}):
            if name in fields and fields[name] is not None:
                require(isinstance(fields[name], dict) and set(fields[name]) == {'$ref'}, 'updates use owned logical references')
        op = {'key': 'edit:' + digest({'entity': entity, 'logical': logical, 'fields': fields, 'expected': expected}),
              'entity': entity, 'operation': 'update', 'target': entity + ':' + logical,
              'fields': fields, 'expectedFields': expected}
        self.execute(op)
        self.export()

    def verify(self):
        unresolved = [i for i in self.journal.intents() if i['state'] not in ('confirmed', 'satisfied')]
        require(not unresolved, 'unresolved writes exist; recover their original phase first')
        first = {entity: self.gateway.scan(entity) for entity in ENTITIES}
        second = {entity: self.gateway.scan(entity) for entity in ENTITIES}
        require(first == second, 'two complete readbacks differ; pause collectors and retry verification')
        expected, actual_counts, mapping = {}, {}, self.journal.mapping()
        audit_requirements = {}
        for intent in self.journal.intents():
            fields = dict(intent['payload']['fields'])
            if intent['operation'] == 'update':
                fields['version'] = str(int(fields['version']) + 1)
            expected.setdefault((intent['entity'], intent['id']), {}).update(fields)
        action_states = {
            ('device', 'activate'): ('lifecycleStatus', 'running'),
            ('device', 'standby'): ('lifecycleStatus', 'standby'),
            ('device', 'enter-maintenance'): ('lifecycleStatus', 'maintenance'),
            ('device', 'retire'): ('lifecycleStatus', 'retired'),
            ('alarm', 'acknowledge'): ('status', 'acknowledged'),
            ('alarm', 'resolve'): ('status', 'resolved'),
            ('maintenance', 'start'): ('status', 'in_progress'),
            ('maintenance', 'verify'): ('status', 'verified'),
            ('maintenance', 'close'): ('status', 'closed'),
            ('maintenance', 'cancel'): ('status', 'canceled'),
        }
        executed_actions = self.journal.meta('executedActions', {}) or {}
        closed_linked_device = any(
            act['entity'] == 'maintenance' and act['action'] == 'close'
            for act in executed_actions.values()
        )
        closure_device_id = self.journal.meta('closureDeviceId')
        closure_alarm_id = self.journal.meta('closureAlarmId')
        for act in sorted(executed_actions.values(), key=lambda item: int(identity(item['version']))):
            entity, value_id = act['entity'], identity(act['id'])
            target = expected.setdefault((entity, value_id), {})
            transition = action_states.get((entity, act['action']))
            if transition is not None:
                target[transition[0]] = transition[1]
            if act.get('expectedFields'):
                target.update(act['expectedFields'])
            if act.get('auditNonEmpty'):
                audit_requirements.setdefault((entity, value_id), set()).update(act['auditNonEmpty'])
            act_ver = int(identity(act['version']))
            prev_ver = int(identity(target['version'])) if 'version' in target else 0
            target['version'] = str(max(prev_ver, act_ver))
        if closed_linked_device and closure_device_id and ('device', closure_device_id) in expected:
            expected[('device', closure_device_id)]['lifecycleStatus'] = 'running'
        if closed_linked_device and closure_alarm_id and ('alarm', closure_alarm_id) in expected:
            expected[('alarm', closure_alarm_id)]['status'] = 'resolved'

        max_tel_ts = {}
        for trow in second['telemetry']:
            did = identity(trow.get('device', {}).get('id'))
            ts = instant(trow['sampledAt'])
            if did not in max_tel_ts or ts > max_tel_ts[did]:
                max_tel_ts[did] = ts

        for (entity, value_id), fields in expected.items():
            matches = [row for row in second[entity] if identity(row['id']) == value_id]
            require(len(matches) == 1, 'complete service readback missing or duplicate owned record')
            actual_row = stored_row(matches[0])
            cascade_alarm = entity == 'alarm' and closed_linked_device and value_id == closure_alarm_id
            if (entity == 'device' and (value_id in max_tel_ts or (closed_linked_device and value_id == closure_device_id))) or cascade_alarm:
                if 'version' in fields:
                    require(int(identity(actual_row.get('version'))) >= int(identity(fields['version'])),
                            'complete service readback version regressed below journal expectations')
                compare_fields = {k: v for k, v in fields.items() if k not in ('version', 'lastSeenAt')}
                if entity == 'device' and value_id in max_tel_ts and 'connectionStatus' in compare_fields:
                    compare_fields.pop('connectionStatus', None)
                require(same_fields(actual_row, compare_fields), 'complete service readback differs from journal expectations')
                if entity == 'device':
                    if 'lastSeenAt' in fields and fields['lastSeenAt'] is not None:
                        require(actual_row.get('lastSeenAt') is not None and instant(actual_row['lastSeenAt']) >= instant(fields['lastSeenAt']),
                                'device lastSeenAt regressed behind journal expectation')
                    if value_id in max_tel_ts and actual_row.get('connectionStatus') == 'online':
                        require(actual_row.get('lastSeenAt') is not None and instant(actual_row['lastSeenAt']) >= max_tel_ts[value_id],
                                f'telemetry-heartbeat failed to advance device.lastSeenAt for {value_id}')
            else:
                require(same_fields(actual_row, fields), 'complete service readback differs from journal expectations')
            for audit_field in audit_requirements.get((entity, value_id), ()):
                val = matches[0].get(audit_field)
                require(val is not None and bool(str(val).strip()), f'missing expected action audit field {audit_field} on {entity}:{value_id}')
        for entity in ENTITIES:
            owned = [value for key, value in mapping.items() if self.journal.intent(key)['entity'] == entity]
            actual_counts[entity] = sum(identity(row['id']) in owned for row in second[entity])
            require(actual_counts[entity] == len(owned), 'owned records missing from complete query')
            prefix = 'DM-' + self.config['run']['runId'] + '-'
            require(all(identity(row['id']) in owned for row in second[entity] if str(row.get('code', '')).startswith(prefix)),
                    'untracked records use this run prefix')
            for row in second[entity]:
                if identity(row['id']) in owned or (entity == 'alarm' and identity(row.get('device', {}).get('id')) in {v for k, v in mapping.items() if k.startswith('device:')}):
                    require(bool(str(row.get('createdAt') or '').strip()), f'missing P-03 createdAt on {entity}:{row["id"]}')
                    require(bool(str(row.get('createdBy') or '').strip()), f'missing P-03 createdBy on {entity}:{row["id"]}')
                    if entity != 'telemetry':
                        require(bool(str(row.get('updatedAt') or '').strip()), f'missing P-03 updatedAt on {entity}:{row["id"]}')
                        require(bool(str(row.get('updatedBy') or '').strip()), f'missing P-03 updatedBy on {entity}:{row["id"]}')
        for key, value_id in mapping.items():
            if self.journal.intent(key)['entity'] == 'maintenance':
                mrow = next(row for row in second['maintenance'] if identity(row['id']) == value_id)
                require(_MNT_CODE_RE.fullmatch(str(mrow.get('code') or '')) is not None,
                        f'maintenance work-order code must match MNT-* generator pattern: {mrow.get("code")!r}')
                status = mrow.get('status')
                require(status in ('open', 'in_progress', 'verified', 'closed', 'canceled'), f'invalid maintenance status: {status!r}')
                if status == 'open':
                    require(mrow.get('completedAt') is None, 'open maintenance work-order cannot have completedAt')
                elif status in ('verified', 'closed'):
                    require(mrow.get('completedAt') is not None, 'verified/closed maintenance work-order requires completedAt')
                    require(instant(mrow['completedAt']) >= instant(mrow['performedAt']), 'completedAt earlier than performedAt')
        devices = [row for row in second['device'] if identity(row['id']) in mapping.values()]
        device_ids = {identity(row['id']) for row in devices}
        telemetry = [row for row in second['telemetry'] if identity(row.get('device', {}).get('id')) in device_ids]
        require(len(telemetry) == actual_counts['telemetry'], 'untracked/duplicate telemetry for owned devices')
        seen = set()
        for row in telemetry:
            key = identity(row['device']['id']), instant(row['sampledAt'])
            require(key not in seen, 'duplicate telemetry natural key in readback')
            seen.add(key)
        owned_alarms = [row for row in second['alarm'] if identity(row.get('device', {}).get('id')) in device_ids]
        if self.config['run']['scenario'] == 'replay-v3':
            self._verify_replay_v3_alarm_oracle(owned_alarms)
        by_severity = {}
        for row in owned_alarms:
            sev = row.get('severity') or 'unknown'
            by_severity[sev] = by_severity.get(sev, 0) + 1
        eligible = [row for row in devices if row.get('lifecycleStatus') != 'retired']
        online = sum(row.get('connectionStatus') == 'online' for row in eligible)
        result = {
            'status': 'pass',
            'scope': 'two stable complete Gateway readbacks; no Apps/browser acceptance',
            'counts': actual_counts,
            'serviceTotals': {e: len(second[e]) for e in ENTITIES},
            'derivedAlarms': {'total': len(owned_alarms), 'bySeverity': by_severity},
            'executedActionsCount': len(executed_actions),
            'negativeProbes': list(self.journal.meta('negativeProbes', []) or []),
            'window': self.plan['window'],
            'online': online,
            'onlineDenominator': len(eligible),
            'unknownWrites': 0,
            'exactlyOnce': False,
            'communicationFacts': 'gateway-device-update',
            'observedAt': utc(datetime.now(timezone.utc)),
        }
        write_json(self.journal.directory / 'readback.json', stored_row(second))
        write_json(self.journal.directory / 'verification.json', result)
        self.export()
        return result

    def export(self):
        write_json(self.journal.directory / 'id-mapping.json', self.journal.mapping())
        write_json(self.journal.directory / 'summary.json', self.journal.summary())
