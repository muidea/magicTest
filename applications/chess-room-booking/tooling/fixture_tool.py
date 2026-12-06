#!/usr/bin/env python3
"""Create and validate synthetic fixtures and multi-stage simulation plans; never writes a service."""
import argparse
import copy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import resolve_app_model_root

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root('chess-room-booking')
ORDER_STATES = [
    'pending_confirmation',
    'confirmed',
    'merchant_rejected',
    'customer_canceled',
    'merchant_canceled',
    'pending_expired',
    'in_use',
    'completed',
    'no_show',
]
DEPENDENCY_ORDER = [
    'merchant',
    'store',
    'room',
    'bookingRule',
    'openingException',
    'customerProfile',
    'staffAssignment',
    'bookingOrder',
    'roomOccupancy',
    'orderEvent',
    'complaint',
    'complaintEntry',
]
MODES = ('seed', 'replay', 'live-stream')
STATUS_TO_EVENT_TYPE = {
    'pending_confirmation': 'order_created',
    'confirmed': 'order_confirmed',
    'merchant_rejected': 'order_rejected',
    'pending_expired': 'order_expired',
    'in_use': 'checked_in',
    'completed': 'order_completed',
    'no_show': 'marked_no_show',
    'customer_canceled': 'canceled_by_customer',
    'merchant_canceled': 'canceled_by_merchant',
}


def instant(text):
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('timestamp must include an explicit UTC offset')
    return value.astimezone(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _is_peak_utc(start_iso):
    hour = instant(start_iso).hour
    return 12 <= hour < 22


def _duration_minutes(start_iso, end_iso):
    return int((instant(end_iso) - instant(start_iso)).total_seconds() // 60)


def create(anchor):
    base = instant(anchor)
    records = {name: [] for name in DEPENDENCY_ORDER}

    def add(entity, key, **values):
        records[entity].append({'key': entity + ':' + key, 'values': {'version': 1} | values})

    def ref(entity, key):
        return {'$ref': entity + ':' + key}

    def scope(store, room=None):
        merchant = 'B' if store.startswith('B') else 'A'
        result = {'merchantId': ref('merchant', merchant), 'storeId': ref('store', store)}
        if room:
            result['roomId'] = ref('room', room)
        return result

    for key, code, name, contact in [
        ('A', 'MCH-SH-01', '云弈茶社连锁', 'ops@yunyi-chess.example'),
        ('B', 'MCH-TY-01', '雅居棋牌东京馆', 'support@yaju-chess.example'),
    ]:
        add('merchant', key, code=code, name=name, contactRef=contact, availability='active')

    for key, code, name, city, address, location, tz in [
        ('A1', 'SH-JA-01', '云弈静安旗舰店', '上海市', '上海市静安区南京西路 1601 号 3 层', '31.2244,121.4452', 'Asia/Shanghai'),
        ('A2', 'HZ-XH-01', '云弈西湖灵隐店', '杭州市', '杭州市西湖区曙光路 88 号 2 层', '30.2615,120.1322', 'Asia/Shanghai'),
        ('B1', 'TY-SJ-01', '雅居新宿东口店', '东京都', '东京都新宿区新宿三丁目 15-8 5F', '35.6915,139.7042', 'Asia/Tokyo'),
    ]:
        add(
            'store', key, merchantId=ref('merchant', key[0]), code=code, name=name,
            city=city, address=address, location=location, timeZone=tz,
            availability='active', published=True,
        )

    room_rates = {}
    room_specs = [
        ('A1-R1', 'A1', '清风麻将房', 'mahjong', 4, 6800, 60, '全自动四口机、独立新风、功夫茶台', 'active', '68 元/小时（到店结算）'),
        ('A1-R2', 'A1', '松韵德扑VIP厅', 'poker', 8, 12800, 120, '实木德扑桌、专属吧台、静音空调', 'active', '128 元/小时（到店结算）'),
        ('A2-R1', 'A2', '竹影茶棋包间', 'tea_chess', 4, 8800, 60, '落地窗茶席、多用棋牌桌', 'active', '88 元/小时（到店结算）'),
        ('B1-R1', 'B1', '富士雅间', 'vip_suite', 6, 15800, 60, '日式榻榻米、静音麻将机、独立卫浴', 'active', '158 元/小时（到店结算）'),
        ('B1-R2', 'B1', '樱花麻将房', 'mahjong', 4, 7800, 60, '日系自动麻将机、空气净化器', 'maintenance', '78 元/小时（维护中）'),
        ('B1-R3', 'B1', '银座VIP包房', 'vip_suite', 6, 19800, 120, '影音投影、茶艺席、独立休息区', 'suspended', '198 元/小时（暂停预约）'),
    ]
    for key, store, name, rtype, cap, rate, mindur, features, state, price_desc in room_specs:
        room_rates[key] = rate
        add(
            'room', key, **scope(store), code=key, name=name, roomType=rtype,
            capacity=cap, hourlyRate=rate, minDurationMinutes=mindur, features=features,
            availability=state, referencePriceDescription=price_desc,
        )

    for idx, (room, store) in enumerate([('A1-R1', 'A1'), ('A1-R2', 'A1'), ('A2-R1', 'A2'), ('B1-R1', 'B1')], 1):
        add(
            'bookingRule', room, **scope(store, room),
            ruleCode=f'BRL-20261101000000-{1000 + idx}',
            scopeKey='fixture:room:' + room, ruleVersion=1,
            effectiveFrom=stamp(base - timedelta(days=7)),
            weeklyWindows=json.dumps({'windows': [{'weekdays': list(range(1, 8)), 'startLocal': '09:00', 'endLocal': '23:30', 'endDayOffset': 0}]}),
            confirmationMode='manual' if room == 'A2-R1' else 'automatic',
            pendingPolicy=json.dumps({'reserveWhilePending': True, 'holdSeconds': 900}),
            timePolicy=json.dumps({'mode': 'interval', 'granularityMinutes': 30, 'allowCrossDay': False,
                                   'minDurationMinutes': 60, 'maxDurationMinutes': 240, 'dstAmbiguity': 'reject'}),
            cancelPolicy=json.dumps({'customerBeforeStartMinutes': 30, 'merchantReasonRequired': True}),
            reschedulePolicy=json.dumps({'maxTimes': 1, 'allowRoomChange': True, 'allowStoreChange': False, 'reconfirmationRequired': True}),
            arrivalPolicy=json.dumps({'checkInBeforeMinutes': 15, 'noShowAfterMinutes': 30,
                                      'allowEarlyCompletion': True, 'overrunPolicy': 'manual-no-automatic-extension'}),
            priceDescription='按小时计费，到店核销支付',
        )

    add(
        'openingException', 'maintenance', **scope('B1', 'B1-R2'),
        scopeKey='fixture:room:B1-R2', localDate=base.date().isoformat(),
        effect='close', reason='季度麻将机桌面校准维护',
    )

    customers = [
        ('U1', 'fixture:customer:U1', '林致远', '13800138001', 'privacy-v1'),
        ('U2', 'fixture:customer:U2', '苏婉晴', '13900139002', 'privacy-v1'),
    ]
    for key, subj, dname, contact, consent in customers:
        add('customerProfile', key, subject=subj, displayName=dname, contactRef=contact, consentVersion=consent, availability='active')

    for key, merchant, stores in [('EA1', 'A', ['A1']), ('MB', 'B', ['B1'])]:
        add(
            'staffAssignment', key, merchantId=ref('merchant', merchant),
            subject='fixture:staff:' + key, storeIds=[ref('store', s) for s in stores],
            availability='active', effectiveFrom=stamp(base - timedelta(days=7)),
        )

    for index, status in enumerate(ORDER_STATES):
        key = f'O{index + 1:02}'
        store, room = ('A2', 'A2-R1') if status in ['pending_confirmation', 'pending_expired'] else ('A1', 'A1-R1')
        if status == 'no_show':
            store, room = 'B1', 'B1-R1'
        cust_key = 'U1' if index % 2 == 0 else 'U2'
        start = base + timedelta(hours=index + 8)
        end = start + timedelta(minutes=60)
        start_s, end_s = stamp(start), stamp(end)
        rate = room_rates[room]
        values = dict(
            orderNo='ORD-20261101-' + key,
            **scope(store, room),
            customerId=ref('customerProfile', cust_key),
            customerSubject='fixture:customer:' + cust_key,
            startAt=start_s,
            endAt=end_s,
            guestCount=4,
            durationMinutes=60,
            estimatedAmount=rate,
            status=status,
            resourceSnapshot=json.dumps({'storeCode': store, 'roomCode': room, 'hourlyRate': rate}, ensure_ascii=False),
            ruleSnapshot=json.dumps({'scopeKey': 'fixture:room:' + room, 'ruleVersion': 1, 'fixtureOnly': True}),
            referencePriceSnapshot=json.dumps({'description': '按小时展示预估，到店结算', 'estimatedAmount': rate}, ensure_ascii=False),
        )
        if status in ['confirmed', 'in_use', 'completed', 'no_show']:
            values['confirmedAt'] = stamp(start - timedelta(hours=1))
        if status in ['in_use', 'completed']:
            values['checkInAt'] = start_s
        if status == 'completed':
            values['completedAt'] = end_s
        add('bookingOrder', key, **values)

        active = status in ['pending_confirmation', 'confirmed', 'in_use']
        intake_key = 'CRB-BASELINE-' + key
        occupancy = dict(
            **scope(store, room), orderId=ref('bookingOrder', key),
            intakeKey=intake_key, allocationRevision=1,
            startAt=start_s, endAt=end_s, durationMinutes=60,
            isPeakWindow=_is_peak_utc(start_s),
            state='active' if active else 'released',
        )
        if status in ['pending_confirmation', 'pending_expired']:
            occupancy['holdUntil'] = stamp(start - timedelta(minutes=15))
        if not active:
            occupancy.update(releasedAt=end_s, releaseReason='status:' + status)
        add('roomOccupancy', key, **occupancy)

        add(
            'orderEvent', key, orderId=ref('bookingOrder', key), intakeKey=intake_key,
            eventSequence=1, eventType=STATUS_TO_EVENT_TYPE[status], toStatus=status,
            actorSubject='fixture:operator', occurredAt=start_s,
            operationId=intake_key, reason='基准基线订单事实快照',
        )

    for key, order, status, store, cat, summary in [
        ('C01', 'O08', 'open', 'A1', 'facility', '包间茶台水温调节响应偏慢'),
        ('C02', 'O09', 'resolved', 'B1', 'service', '未到店提醒短信发送延迟核对'),
    ]:
        customer = 'U2' if order == 'O08' else 'U1'
        add(
            'complaint', key, caseNo='CASE-20261101-' + key, **scope(store),
            orderId=ref('bookingOrder', order),
            complainantId=ref('customerProfile', customer),
            complainantSubject='fixture:customer:' + customer,
            category=cat, summary=summary, status=status,
        )
        add(
            'complaintEntry', key + '-1', complaintId=ref('complaint', key), entrySequence=1, kind='message',
            authorSubject='fixture:customer:' + customer, content='顾客反馈已登记，等待门店核查。',
            visibility='customer', occurredAt=stamp(base + timedelta(hours=20)),
        )
    add(
        'complaintEntry', 'C02-2', complaintId=ref('complaint', 'C02'), entrySequence=2, kind='note',
        authorSubject='fixture:operator', content='内部工单核对备注：仅运营可见，严禁向顾客侧暴露。',
        visibility='internal', occurredAt=stamp(base + timedelta(hours=21)),
    )
    return {
        'schemaVersion': 'chess-room-booking.synthetic-fixture/v1',
        'anchorUtc': stamp(base),
        'purpose': 'offline-and-isolated-display-planning-only',
        'runtimeIdentity': None,
        'scenarioAssumptions': {
            'approvedBusinessDefaults': False,
            'confirmation': 'mixed-automatic-and-manual',
            'reserveWhilePending': True,
            'holdSeconds': 900,
            'timeZones': ['Asia/Shanghai', 'Asia/Tokyo'],
            'crossDay': False,
        },
        'records': records,
    }


def validate(fixture, root=MODEL_ROOT):
    if fixture.get('schemaVersion') != 'chess-room-booking.synthetic-fixture/v1' or fixture.get('runtimeIdentity') is not None:
        raise ValueError('synthetic fixture schema/identity mismatch')
    if fixture['scenarioAssumptions']['approvedBusinessDefaults']:
        raise ValueError('fixture policies must not claim business approval')
    instant(fixture['anchorUtc'])
    all_models = {p.stem: json.loads(p.read_text()) for p in (Path(root) / 'definition/application/entities').glob('*.json')}
    if 'bookingIntake' not in all_models or 'bookingSample' in all_models:
        raise ValueError('authoritative model definition must define bookingIntake')
    models = {name: doc for name, doc in all_models.items() if name != 'bookingIntake'}
    if set(fixture['records']) != set(models):
        raise ValueError('fixture entity closure mismatch')
    lookup = {}
    for entity, rows in fixture['records'].items():
        fields = {f['name']: f for f in models[entity]['fields']}
        for row in rows:
            key = row['key']
            values = row['values']
            if not key.startswith(entity + ':') or key in lookup:
                raise ValueError('invalid/duplicate fixture key')
            if 'id' in values or set(values) - set(fields):
                raise ValueError('runtime primary identity or unknown field')
            lookup[key] = (entity, values)
            for name, field in fields.items():
                if name == 'id':
                    continue
                constraints = field['spec']['constraint'].split(',')
                if 'req' in constraints and (name not in values or values[name] is None or values[name] == ''):
                    raise ValueError(f'missing required {key}.{name}')
                if name not in values:
                    continue
                value = values[name]
                typ = field['type']
                if value is None:
                    if not typ['isPtr']:
                        raise ValueError('null nonoptional field')
                    continue
                if typ['pkgPath']:
                    continue
                if typ['name'] == 'int64' and (type(value) is not int or not -(2**63) <= value < 2**63):
                    raise ValueError('invalid int64')
                if typ['name'] == 'boolean' and type(value) is not bool:
                    raise ValueError('invalid boolean')
                if typ['name'] in ['string', 'datetime'] and not isinstance(value, str):
                    raise ValueError('invalid string/time')
                if typ['name'] == 'datetime':
                    instant(value)
                for c in constraints:
                    if c.startswith('in=') and value not in c[3:].split(':'):
                        raise ValueError('invalid enumeration')
                    if c.startswith('max=') and len(value) > int(c[4:]):
                        raise ValueError('string too long')
                    if c.startswith('range='):
                        low, high = map(int, c[6:].split(':'))
                        if not low <= value <= high:
                            raise ValueError('out of range')
        seen = set()
        for row in rows:
            for constraint in models[entity]['uniqueConstraints']:
                marker = constraint['name'] + json.dumps([row['values'].get(n) for n in constraint['fields']], sort_keys=True)
                if marker in seen:
                    raise ValueError('duplicate natural identity')
                seen.add(marker)

    def target(value, entity=None):
        if not isinstance(value, dict) or set(value) != {'$ref'} or value['$ref'] not in lookup:
            raise ValueError('unresolved fixture reference')
        actual, values = lookup[value['$ref']]
        if entity and actual != entity:
            raise ValueError('wrong reference target')
        return values

    for entity, rows in fixture['records'].items():
        fields = {f['name']: f for f in models[entity]['fields']}
        for row in rows:
            v = row['values']
            for name, value in v.items():
                typ = fields[name]['type']
                if typ['pkgPath'] and value is not None:
                    items = value if typ['elemType'] else [value]
                    if not isinstance(items, list):
                        raise ValueError('reference slice must be list')
                    for item in items:
                        target(item, (typ['elemType'] or typ)['name'])
            if 'storeId' in v and 'merchantId' in v and target(v['storeId'])['merchantId'] != v['merchantId']:
                raise ValueError('cross-merchant store')
            if 'roomId' in v and v['roomId'] is not None:
                room = target(v['roomId'])
                if room['storeId'] != v.get('storeId') or room['merchantId'] != v.get('merchantId'):
                    raise ValueError('cross-scope room')
            if entity == 'staffAssignment' and any(target(s)['merchantId'] != v['merchantId'] for s in v['storeIds']):
                raise ValueError('cross-merchant staff')
            if entity == 'bookingOrder':
                cust = target(v['customerId'], 'customerProfile')
                if cust['subject'] != v['customerSubject']:
                    raise ValueError('customer subject mismatch')
            if entity == 'complaint':
                order = target(v['orderId'])
                if any(order[n] != v[n] for n in ['merchantId', 'storeId']) or order['customerSubject'] != v['complainantSubject'] or order['customerId'] != v['complainantId']:
                    raise ValueError('cross-scope complaint')
            if entity in ['bookingRule', 'openingException']:
                scope_ref = v.get('roomId') or v['storeId']
                if v['scopeKey'] != 'fixture:' + scope_ref['$ref']:
                    raise ValueError('scopeKey differs from resource')
            if entity == 'store':
                ZoneInfo(v['timeZone'])
            if entity == 'openingException':
                if date.fromisoformat(v['localDate']).isoformat() != v['localDate']:
                    raise ValueError('invalid local date')
            if 'startAt' in v and instant(v['startAt']) >= instant(v['endAt']):
                raise ValueError('invalid interval')
            for name in ['weeklyWindows', 'localWindows', 'pendingPolicy', 'timePolicy', 'cancelPolicy', 'reschedulePolicy', 'arrivalPolicy', 'resourceSnapshot', 'ruleSnapshot', 'contactSnapshot', 'referencePriceSnapshot']:
                if v.get(name) is not None:
                    if not isinstance(json.loads(v[name]), dict):
                        raise ValueError('structured text must encode an object')
    active = []
    allocations = {}
    for row in fixture['records']['roomOccupancy']:
        v = row['values']
        order = target(v['orderId'])
        oid = v['orderId']['$ref']
        if any(v[n] != order[n] for n in ['merchantId', 'storeId', 'roomId', 'startAt', 'endAt']):
            raise ValueError('allocation differs from order')
        if v['state'] == 'active':
            if order['status'] not in ['pending_confirmation', 'confirmed', 'in_use']:
                raise ValueError('terminal order holds resource')
            if oid in allocations:
                raise ValueError('multiple active allocations')
            for other in active:
                if v['roomId'] == other['roomId'] and instant(v['startAt']) < instant(other['endAt']) and instant(v['endAt']) > instant(other['startAt']):
                    raise ValueError('overlapping active allocations')
            active.append(v)
            allocations[oid] = v
    for row in fixture['records']['bookingOrder']:
        if row['values']['status'] in ['confirmed', 'in_use'] and row['key'] not in allocations:
            raise ValueError('confirmed order missing allocation')
    counts = {e: len(rows) for e, rows in fixture['records'].items()}
    return {
        'status': 'synthetic-fixture-validated',
        'counts': counts,
        'totalRecords': sum(counts.values()),
        'activeOccupancyCount': len(active),
        'businessCommandsExecuted': False,
        'liveValidation': 'not-run',
    }


def plan(fixture):
    validate(fixture)
    return {
        'schemaVersion': 'chess-room-booking.fixture-plan/v1',
        'status': 'planning-only-no-writes',
        'targetInstance': None,
        'executable': False,
        'steps': [{'entity': e, 'count': len(fixture['records'][e]), 'keys': [r['key'] for r in fixture['records'][e]]} for e in DEPENDENCY_ORDER],
    }


def _transition_actions_for_order(target_key, target_status, next_version):
    paths = {
        'pending_confirmation': [],
        'confirmed': [('confirm', {'actionReason': '门店人工核对房态后接单'})],
        'merchant_rejected': [('reject', {'actionReason': '该时段包间已安排线下包场'})],
        'customer_canceled': [('cancel-by-customer', {'cancelReason': '顾客行程变更申请取消'})],
        'merchant_canceled': [('cancel-by-merchant', {'cancelReason': '临时电路检修取消预约'})],
        'pending_expired': [('expire', {'actionReason': '超过 15 分钟未确认自动释放'})],
        'in_use': [('confirm', {'actionReason': '自动接单确认'}), ('check-in', {})],
        'completed': [('confirm', {'actionReason': '自动接单确认'}), ('check-in', {}), ('complete', {})],
        'no_show': [('confirm', {'actionReason': '自动接单确认'}), ('mark-no-show', {'actionReason': '过时未到店核销'})],
    }
    steps = []
    ver = next_version
    for idx, (action, fields) in enumerate(paths[target_status], 1):
        steps.append({
            'key': f'act:{target_key}:{idx}:{action}',
            'entity': 'bookingOrder',
            'targetKey': target_key,
            'action': action,
            'expectedVersion': ver,
            'fields': fields,
        })
        ver += 1
    return steps


def simulation_plan(anchor, run_id, mode='replay', cycles=4):
    """Build deterministic ingestion & action-transition plan for seed/replay/live-stream modes."""
    if not run_id or len(run_id) > 64 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in run_id):
        raise ValueError('run-id requires 1..64 ASCII letters, digits, hyphen or underscore')
    if mode not in MODES:
        raise ValueError(f'unsupported mode {mode}; expected one of {MODES}')
    if not (isinstance(cycles, int) and 1 <= cycles <= 12):
        raise ValueError('cycles must be an integer in 1..12')

    baseline = create(anchor)
    validate(baseline)
    records = copy.deepcopy(baseline['records'])
    records['staffAssignment'][0]['values']['storeIds'].append({'$ref': 'store:A2'})

    base_dt = instant(anchor)
    run_upper = run_id.upper()
    if mode == 'replay':
        records['merchant'].extend([
            {
                'key': 'merchant:C',
                'values': {
                    'code': 'MCH-SH-02',
                    'name': '云弈浦东体验店',
                    'contactRef': 'pudong@yunyi-chess.example',
                    'availability': 'rejected',
                    'version': 1,
                },
            },
            {
                'key': 'merchant:D',
                'values': {
                    'code': 'MCH-HZ-02',
                    'name': '西湖清雅棋牌馆',
                    'contactRef': 'xihu2@yunyi-chess.example',
                    'availability': 'closed',
                    'version': 1,
                },
            },
        ])
        records['store'].append({
            'key': 'store:B2',
            'values': {
                'merchantId': {'$ref': 'merchant:B'},
                'code': 'TY-SB-01',
                'name': '雅居涩谷分店',
                'city': '东京都',
                'address': '东京都涩谷区道玄坂 2-10-12 3F',
                'location': '35.6595,139.6987',
                'timeZone': 'Asia/Tokyo',
                'availability': 'closed',
                'published': False,
                'version': 1,
            },
        })
        records['room'].append({
            'key': 'room:B2-R1',
            'values': {
                'merchantId': {'$ref': 'merchant:B'},
                'storeId': {'$ref': 'store:B2'},
                'code': 'B2-R1',
                'name': '涉谷雅室',
                'roomType': 'mahjong',
                'capacity': 4,
                'hourlyRate': 8200,
                'minDurationMinutes': 60,
                'features': '闭店测试对照包间',
                'availability': 'closed',
                'referencePriceDescription': '82 元/小时（已关停）',
                'version': 1,
            },
        })
        records['openingException'].append({
            'key': 'openingException:EX2',
            'values': {
                'merchantId': {'$ref': 'merchant:A'},
                'storeId': {'$ref': 'store:A2'},
                'roomId': None,
                'scopeKey': 'fixture:store:A2',
                'localDate': (base_dt + timedelta(days=1)).date().isoformat(),
                'localWindows': json.dumps({'windows': [{'start': '10:00', 'end': '22:00'}]}),
                'effect': 'replace',
                'reason': '节假日延长营业时段',
                'version': 1,
            },
        })

    master_entities = ('merchant', 'store', 'room', 'bookingRule', 'openingException', 'customerProfile', 'staffAssignment')
    direct = []
    action_steps = []
    update_steps = []
    delete_steps = []
    intake_creates = []
    derived = []
    final_states = {}
    final_versions = {}

    for entity in master_entities:
        for row in records[entity]:
            values = dict(row['values'])
            values.pop('version')
            if entity == 'store':
                values.pop('code', None)  # Auto-generated on server insert via codeGenerator block.
            if entity == 'bookingRule':
                values.pop('ruleCode', None)  # Auto-generated on server insert via codeGenerator block.
            if entity == 'merchant':
                target_state = values['availability']
                values['availability'] = 'pending_review'
                if mode == 'replay' and row['key'] == 'merchant:B':
                    action_steps.extend([
                        {
                            'key': 'act:merchant:B:1:approve',
                            'entity': 'merchant',
                            'targetKey': 'merchant:B',
                            'action': 'approve',
                            'expectedVersion': 1,
                            'fields': {'actionReason': '营业资质审核通过'},
                        },
                        {
                            'key': 'act:merchant:B:2:suspend',
                            'entity': 'merchant',
                            'targetKey': 'merchant:B',
                            'action': 'suspend',
                            'expectedVersion': 2,
                            'fields': {'actionReason': '例行合规抽检暂停接单'},
                        },
                        {
                            'key': 'act:merchant:B:3:resume',
                            'entity': 'merchant',
                            'targetKey': 'merchant:B',
                            'action': 'resume',
                            'expectedVersion': 3,
                            'fields': {'actionReason': '合规抽检通过恢复运营'},
                        },
                    ])
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 4
                elif mode == 'replay' and target_state == 'rejected':
                    action_steps.append({
                        'key': f"act:{row['key']}:1:reject",
                        'entity': 'merchant',
                        'targetKey': row['key'],
                        'action': 'reject',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '门店产权证明待补充驳回'},
                    })
                    final_states[row['key']] = 'rejected'
                    final_versions[row['key']] = 2
                elif mode == 'replay' and target_state == 'closed':
                    action_steps.extend([
                        {
                            'key': f"act:{row['key']}:1:approve",
                            'entity': 'merchant',
                            'targetKey': row['key'],
                            'action': 'approve',
                            'expectedVersion': 1,
                            'fields': {'actionReason': '入驻审核通过'},
                        },
                        {
                            'key': f"act:{row['key']}:2:close",
                            'entity': 'merchant',
                            'targetKey': row['key'],
                            'action': 'close',
                            'expectedVersion': 2,
                            'fields': {'actionReason': '商户合同到期主动闭店'},
                        },
                    ])
                    final_states[row['key']] = 'closed'
                    final_versions[row['key']] = 3
                else:
                    final_states[row['key']] = 'active'
                    action_steps.append({
                        'key': f"act:{row['key']}:1:approve",
                        'entity': 'merchant',
                        'targetKey': row['key'],
                        'action': 'approve',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '营业资质审核通过'},
                    })
                    final_versions[row['key']] = 2
            elif entity == 'store':
                target_state = values['availability']
                values['availability'] = 'active'
                if mode == 'replay' and row['key'] == 'store:A2':
                    action_steps.extend([
                        {
                            'key': 'act:store:A2:1:suspend',
                            'entity': 'store',
                            'targetKey': 'store:A2',
                            'action': 'suspend',
                            'expectedVersion': 1,
                            'fields': {'actionReason': '西湖店电路年度检修暂停营业'},
                        },
                        {
                            'key': 'act:store:A2:2:resume',
                            'entity': 'store',
                            'targetKey': 'store:A2',
                            'action': 'resume',
                            'expectedVersion': 2,
                            'fields': {'actionReason': '检修验收合格恢复营业'},
                        },
                    ])
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 3
                elif mode == 'replay' and target_state == 'closed':
                    action_steps.append({
                        'key': f"act:{row['key']}:1:close",
                        'entity': 'store',
                        'targetKey': row['key'],
                        'action': 'close',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '租约期满停止门店营业'},
                    })
                    final_states[row['key']] = 'closed'
                    final_versions[row['key']] = 2
                else:
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 1
            elif entity == 'room':
                target_state = values['availability']
                values['availability'] = 'active'
                if mode == 'replay' and row['key'] == 'room:A1-R2':
                    action_steps.extend([
                        {
                            'key': 'act:room:A1-R2:1:enter-maintenance',
                            'entity': 'room',
                            'targetKey': 'room:A1-R2',
                            'action': 'enter-maintenance',
                            'expectedVersion': 1,
                            'fields': {'actionReason': '德扑VIP厅桌布更换维护'},
                        },
                        {
                            'key': 'act:room:A1-R2:2:finish-maintenance',
                            'entity': 'room',
                            'targetKey': 'room:A1-R2',
                            'action': 'finish-maintenance',
                            'expectedVersion': 2,
                            'fields': {'actionReason': '桌布更换完成恢复可订'},
                        },
                    ])
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 3
                elif mode == 'replay' and row['key'] == 'room:B1-R1':
                    action_steps.extend([
                        {
                            'key': 'act:room:B1-R1:1:suspend',
                            'entity': 'room',
                            'targetKey': 'room:B1-R1',
                            'action': 'suspend',
                            'expectedVersion': 1,
                            'fields': {'actionReason': '新风设备清洁临时停用'},
                        },
                        {
                            'key': 'act:room:B1-R1:2:resume',
                            'entity': 'room',
                            'targetKey': 'room:B1-R1',
                            'action': 'resume',
                            'expectedVersion': 2,
                            'fields': {'actionReason': '清洁完成恢复开放'},
                        },
                    ])
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 3
                elif target_state == 'maintenance':
                    final_states[row['key']] = target_state
                    action_steps.append({
                        'key': f"act:{row['key']}:1:enter-maintenance",
                        'entity': 'room',
                        'targetKey': row['key'],
                        'action': 'enter-maintenance',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '季度机器保养维护'},
                    })
                    final_versions[row['key']] = 2
                elif target_state == 'suspended':
                    final_states[row['key']] = target_state
                    action_steps.append({
                        'key': f"act:{row['key']}:1:suspend",
                        'entity': 'room',
                        'targetKey': row['key'],
                        'action': 'suspend',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '包间装修调整暂停预约'},
                    })
                    final_versions[row['key']] = 2
                elif mode == 'replay' and target_state == 'closed':
                    final_states[row['key']] = 'closed'
                    action_steps.append({
                        'key': f"act:{row['key']}:1:close",
                        'entity': 'room',
                        'targetKey': row['key'],
                        'action': 'close',
                        'expectedVersion': 1,
                        'fields': {'actionReason': '所属分店闭店同步关停包间'},
                    })
                    final_versions[row['key']] = 2
                else:
                    final_states[row['key']] = 'active'
                    final_versions[row['key']] = 1
            else:
                final_versions[row['key']] = 1
            direct.append({'entity': entity, 'key': row['key'], 'values': values, 'createEnabled': True, 'blockedBy': []})
    if mode == 'replay':
        orders = {r['key']: r['values'] for r in records['bookingOrder']}
        events = {r['values']['orderId']['$ref']: r for r in records['orderEvent']}
        for row in records['bookingOrder']:
            values = dict(row['values'])
            values.pop('version')
            values.pop('orderNo', None)  # Auto-generated on server insert via codeGenerator block.
            values.pop('durationMinutes', None)  # Server-computed from startAt/endAt via writeRules.computed.
            values.pop('customerSubject', None)  # Server-derived from customerId.subject via writeRules.computed refCopy.
            target_status = values['status']
            values['status'] = 'pending_confirmation'
            for ts_field in ('confirmedAt', 'checkInAt', 'completedAt'):
                values.pop(ts_field, None)
            direct.append({'entity': 'bookingOrder', 'key': row['key'], 'values': values, 'createEnabled': True, 'blockedBy': []})
            steps = _transition_actions_for_order(row['key'], target_status, 1)
            action_steps.extend(steps)
            final_states[row['key']] = target_status
            final_versions[row['key']] = 1 + len(steps)

        records['complaint'].extend([
            {
                'key': 'complaint:C03',
                'values': {
                    'caseNo': 'CASE-20261101-C03',
                    'merchantId': {'$ref': 'merchant:A'},
                    'storeId': {'$ref': 'store:A1'},
                    'orderId': {'$ref': 'bookingOrder:O08'},
                    'complainantId': {'$ref': 'customerProfile:U2'},
                    'complainantSubject': 'fixture:customer:U2',
                    'category': 'billing',
                    'summary': '离店结算参考价说明核对完毕',
                    'status': 'closed',
                    'version': 1,
                },
            },
            {
                'key': 'complaint:C04',
                'values': {
                    'caseNo': 'CASE-20261101-C04',
                    'merchantId': {'$ref': 'merchant:A'},
                    'storeId': {'$ref': 'store:A1'},
                    'orderId': {'$ref': 'bookingOrder:O03'},
                    'complainantId': {'$ref': 'customerProfile:U1'},
                    'complainantSubject': 'fixture:customer:U1',
                    'category': 'environment',
                    'summary': '包间空调出风口静音调整跟进',
                    'status': 'processing',
                    'version': 1,
                },
            },
        ])
        records['complaintEntry'].extend([
            {
                'key': 'complaintEntry:C03-1',
                'values': {
                    'complaintId': {'$ref': 'complaint:C03'},
                    'entrySequence': 1,
                    'kind': 'message',
                    'authorSubject': 'fixture:customer:U2',
                    'content': '已收到参考价核对说明，确认无误并同意关单。',
                    'visibility': 'customer',
                    'occurredAt': stamp(base_dt + timedelta(hours=22)),
                    'version': 1,
                },
            },
            {
                'key': 'complaintEntry:C04-1',
                'values': {
                    'complaintId': {'$ref': 'complaint:C04'},
                    'entrySequence': 1,
                    'kind': 'note',
                    'authorSubject': 'fixture:operator',
                    'content': '工程维保人员已现场排查空调风速。',
                    'visibility': 'merchant',
                    'occurredAt': stamp(base_dt + timedelta(hours=23)),
                    'version': 1,
                },
            },
        ])

        for row in records['complaint']:
            values = dict(row['values'])
            values.pop('version')
            values.pop('caseNo', None)  # Auto-generated on server insert via codeGenerator block.
            values.pop('complainantId', None)  # Server-derived from orderId.customerId via writeRules.computed refCopy.
            values.pop('complainantSubject', None)  # Server-derived from orderId.customerId.subject via writeRules.computed refCopy.
            target_status = values['status']
            values['status'] = 'open'
            values.pop('assignedSubject', None)
            values.pop('resolution', None)
            direct.append({'entity': 'complaint', 'key': row['key'], 'values': values, 'createEnabled': True, 'blockedBy': []})
            if target_status == 'processing':
                action_steps.append({
                    'key': f"act:{row['key']}:1:start-processing",
                    'entity': 'complaint',
                    'targetKey': row['key'],
                    'action': 'start-processing',
                    'expectedVersion': 1,
                    'fields': {},
                })
                final_states[row['key']] = 'processing'
                final_versions[row['key']] = 2
            elif target_status == 'resolved':
                action_steps.append({
                    'key': f"act:{row['key']}:1:start-processing",
                    'entity': 'complaint',
                    'targetKey': row['key'],
                    'action': 'start-processing',
                    'expectedVersion': 1,
                    'fields': {},
                })
                action_steps.append({
                    'key': f"act:{row['key']}:2:resolve",
                    'entity': 'complaint',
                    'targetKey': row['key'],
                    'action': 'resolve',
                    'expectedVersion': 2,
                    'fields': {'resolution': '已完成客户回访并妥善处理'},
                })
                final_states[row['key']] = 'resolved'
                final_versions[row['key']] = 3
            elif target_status == 'closed':
                action_steps.extend([
                    {
                        'key': f"act:{row['key']}:1:start-processing",
                        'entity': 'complaint',
                        'targetKey': row['key'],
                        'action': 'start-processing',
                        'expectedVersion': 1,
                        'fields': {},
                    },
                    {
                        'key': f"act:{row['key']}:2:resolve",
                        'entity': 'complaint',
                        'targetKey': row['key'],
                        'action': 'resolve',
                        'expectedVersion': 2,
                        'fields': {'resolution': '已完成结算口径核对与回访'},
                    },
                    {
                        'key': f"act:{row['key']}:3:close",
                        'entity': 'complaint',
                        'targetKey': row['key'],
                        'action': 'close',
                        'expectedVersion': 3,
                        'fields': {'actionReason': '客户确认满意归档关单'},
                    },
                ])
                final_states[row['key']] = 'closed'
                final_versions[row['key']] = 4
            else:
                final_states[row['key']] = 'open'
                final_versions[row['key']] = 1

        for row in records['complaintEntry']:
            values = dict(row['values'])
            values.pop('version')
            values.pop('authorSubject', None)  # Server-populated via writeRules.audit.createdByField.
            values.pop('occurredAt', None)  # Server-populated via writeRules.audit.createdAtField.
            direct.append({'entity': 'complaintEntry', 'key': row['key'], 'values': values, 'createEnabled': True, 'blockedBy': []})
            final_versions[row['key']] = 1

        update_steps.extend([
            {
                'key': 'upd:customerProfile:U1:1',
                'entity': 'customerProfile',
                'targetKey': 'customerProfile:U1',
                'expectedVersion': 1,
                'fields': {'consentVersion': '2026-11'},
            },
            {
                'key': 'upd:store:A1:1',
                'entity': 'store',
                'targetKey': 'store:A1',
                'expectedVersion': 1,
                'fields': {'address': '上海市静安区南京西路 1601 号 3 层 102 室'},
            },
            {
                'key': 'upd:openingException:EX2:1',
                'entity': 'openingException',
                'targetKey': 'openingException:EX2',
                'expectedVersion': 1,
                'fields': {'reason': '节假日延长营业时段（已复核）'},
            },
        ])
        for ustep in update_steps:
            final_versions[ustep['targetKey']] += 1

        for row in records['roomOccupancy']:
            occupancy = row['values']
            order_key = occupancy['orderId']['$ref']
            order = orders[order_key]
            alias = order_key.split(':')[1]
            intake_key = f'CRB-{run_upper}-{alias}'
            evt_type = STATUS_TO_EVENT_TYPE[order['status']]
            intake_values = {name: copy.deepcopy(occupancy.get(name)) for name in (
                'merchantId', 'storeId', 'roomId', 'orderId', 'startAt', 'endAt',
                'holdUntil', 'releasedAt', 'releaseReason',
            )}
            intake_values.update(
                intakeKey=intake_key,
                allocationRevision=1,
                eventSequence=1,
                eventType=evt_type,
                actorSubject='simulator:replay',
                reason='渠道预订事实采集同步',
                status=order['status'],
            )
            intake_creates.append({'entity': 'bookingIntake', 'key': 'bookingIntake:' + alias, 'values': intake_values, 'createEnabled': True, 'blockedBy': []})
            identity = {
                'field': 'intakeKey',
                'prefix': 'CRB-I-',
                'parts': [{'from': 'deployment', 'field': 'deploymentId'}, {'from': 'source', 'field': 'intakeKey', 'expected': intake_key}],
                'allocatedBy': 'script-effect-host',
            }
            occ_expected = copy.deepcopy(occupancy)
            occ_expected.pop('intakeKey', None)
            occ_expected.pop('version', None)
            event = copy.deepcopy(events[order_key]['values'])
            event.pop('intakeKey', None)
            event.pop('version', None)
            event['operationId'] = intake_key
            event['eventSequence'] = 1
            event['eventType'] = evt_type
            event['actorSubject'] = 'simulator:replay'
            event['reason'] = '渠道预订事实采集同步'
            for target, expected in [('roomOccupancy', occ_expected), ('orderEvent', event)]:
                derived.append({
                    'entity': target,
                    'sourceKey': 'bookingIntake:' + alias,
                    'identityRecipe': copy.deepcopy(identity),
                    'expectedValues': expected,
                    'externalCreateEnabled': False,
                    'requires': 'owner-completed effect receipt and independent readback',
                })
    elif mode == 'live-stream':
        live_cycle_states = ['pending_confirmation', 'confirmed', 'in_use', 'completed']
        last_order = None
        for idx in range(cycles):
            alias = f'L{idx + 1:02}'
            order_key = 'bookingOrder:' + alias
            target_status = live_cycle_states[idx % len(live_cycle_states)]
            store_key = 'A2' if target_status == 'pending_confirmation' else 'A1'
            room_key = 'A2-R1' if store_key == 'A2' else ('A1-R1' if idx % 2 == 0 else 'A1-R2')
            merchant_key = 'A'
            cust_key = 'U1' if idx % 2 == 0 else 'U2'
            rate = 8800 if room_key == 'A2-R1' else (6800 if room_key == 'A1-R1' else 12800)
            start = base_dt - timedelta(hours=cycles - idx)
            end = start + timedelta(minutes=60)
            start_s, end_s = stamp(start), stamp(end)
            values = {
                'merchantId': {'$ref': 'merchant:' + merchant_key},
                'storeId': {'$ref': 'store:' + store_key},
                'roomId': {'$ref': 'room:' + room_key},
                'customerId': {'$ref': 'customerProfile:' + cust_key},
                'startAt': start_s,
                'endAt': end_s,
                'guestCount': 4,
                'estimatedAmount': rate,
                'status': 'pending_confirmation',
                'resourceSnapshot': json.dumps({'storeCode': store_key, 'roomCode': room_key, 'hourlyRate': rate}, ensure_ascii=False),
                'ruleSnapshot': json.dumps({'scopeKey': 'fixture:room:' + room_key, 'ruleVersion': 1, 'liveStream': True}),
                'referencePriceSnapshot': json.dumps({'description': '到店结算参考展示', 'estimatedAmount': rate}, ensure_ascii=False),
            }
            direct.append({'entity': 'bookingOrder', 'key': order_key, 'values': values, 'createEnabled': True, 'blockedBy': []})
            last_order = {
                'key': order_key,
                'store_key': store_key,
                'cust_key': cust_key,
                'cust_subject': 'fixture:customer:' + cust_key,
            }
            steps = _transition_actions_for_order(order_key, target_status, 1)
            action_steps.extend(steps)
            final_states[order_key] = target_status
            final_versions[order_key] = 1 + len(steps)

            intake_key = f'CRB-{run_upper}-{alias}'
            evt_type = STATUS_TO_EVENT_TYPE[target_status]
            active = target_status in ('pending_confirmation', 'confirmed', 'in_use')
            hold_until = stamp(start - timedelta(minutes=15)) if target_status == 'pending_confirmation' else None
            released_at = end_s if not active else None
            release_reason = 'live:' + target_status if not active else None
            intake_values = {
                'intakeKey': intake_key,
                'merchantId': {'$ref': 'merchant:' + merchant_key},
                'storeId': {'$ref': 'store:' + store_key},
                'roomId': {'$ref': 'room:' + room_key},
                'orderId': {'$ref': order_key},
                'allocationRevision': 1,
                'eventSequence': 1,
                'eventType': evt_type,
                'actorSubject': 'simulator:live-stream',
                'reason': '实时流渠道状态同步',
                'startAt': start_s,
                'endAt': end_s,
                'status': target_status,
                'holdUntil': hold_until,
                'releasedAt': released_at,
                'releaseReason': release_reason,
            }
            intake_creates.append({'entity': 'bookingIntake', 'key': 'bookingIntake:' + alias, 'values': intake_values, 'createEnabled': True, 'blockedBy': []})
            identity = {
                'field': 'intakeKey',
                'prefix': 'CRB-I-',
                'parts': [{'from': 'deployment', 'field': 'deploymentId'}, {'from': 'source', 'field': 'intakeKey', 'expected': intake_key}],
                'allocatedBy': 'script-effect-host',
            }
            occ_expected = {
                'merchantId': {'$ref': 'merchant:' + merchant_key},
                'storeId': {'$ref': 'store:' + store_key},
                'roomId': {'$ref': 'room:' + room_key},
                'orderId': {'$ref': order_key},
                'allocationRevision': 1,
                'startAt': start_s,
                'endAt': end_s,
                'durationMinutes': 60,
                'isPeakWindow': _is_peak_utc(start_s),
                'state': 'active' if active else 'released',
                'holdUntil': hold_until,
                'releasedAt': released_at,
                'releaseReason': release_reason,
            }
            evt_expected = {
                'orderId': {'$ref': order_key},
                'eventSequence': 1,
                'eventType': evt_type,
                'toStatus': target_status,
                'actorSubject': 'simulator:live-stream',
                'occurredAt': start_s,
                'operationId': intake_key,
                'reason': '实时流渠道状态同步',
            }
            for target, expected in [('roomOccupancy', occ_expected), ('orderEvent', evt_expected)]:
                derived.append({
                    'entity': target,
                    'sourceKey': 'bookingIntake:' + alias,
                    'identityRecipe': copy.deepcopy(identity),
                    'expectedValues': expected,
                    'externalCreateEnabled': False,
                    'requires': 'owner-completed effect receipt and independent readback',
                })

        # Add one live complaint + entry tied cleanly to the actual last_order store & customer!
        ckey = 'complaint:LC01'
        direct.append({
            'entity': 'complaint',
            'key': ckey,
            'values': {
                'merchantId': {'$ref': 'merchant:A'},
                'storeId': {'$ref': 'store:' + last_order['store_key']},
                'orderId': {'$ref': last_order['key']},
                'category': 'service',
                'summary': '动态流实时服务工单跟踪',
                'status': 'open',
            },
            'createEnabled': True,
            'blockedBy': [],
        })
        action_steps.append({
            'key': f'act:{ckey}:1:start-processing',
            'entity': 'complaint',
            'targetKey': ckey,
            'action': 'start-processing',
            'expectedVersion': 1,
            'fields': {},
        })
        final_states[ckey] = 'processing'
        final_versions[ckey] = 2
        direct.append({
            'entity': 'complaintEntry',
            'key': 'complaintEntry:LC01-1',
            'values': {
                'complaintId': {'$ref': ckey},
                'entrySequence': 1,
                'kind': 'message',
                'content': '动态流工单受理说明',
                'visibility': 'customer',
            },
            'createEnabled': True,
            'blockedBy': [],
        })
        final_versions['complaintEntry:LC01-1'] = 1

    visible_business = len(direct)
    source_records = len(intake_creates)
    derived_count = len(derived)
    covered_actions = sorted({f"{step['entity']}.{step['action']}" for step in action_steps})
    return {
        'schemaVersion': 'chess-room-booking.simulation-fixture-plan/v1',
        'version': '0.1.0-dev.5',
        'mode': mode,
        'cycles': cycles,
        'anchorUtc': baseline['anchorUtc'],
        'runId': run_id,
        'targetInstance': None,
        'executable': True,
        'plannedCapabilities': 46,
        'enabledCapabilities': 46,
        'blockedBy': [],
        'scenarioAssumptions': baseline['scenarioAssumptions'],
        'timeMode': 'live-window-stream' if mode == 'live-stream' else 'fixed-replay-not-current-business-state',
        'directCreates': direct,
        'actionSteps': action_steps,
        'updateSteps': update_steps,
        'deleteSteps': delete_steps,
        'intakeCreates': intake_creates,
        'derivedExpectations': derived,
        'finalStates': final_states,
        'finalVersions': final_versions,
        'coveredActions': covered_actions,
        'counts': {
            'visibleBusinessRecords': visible_business,
            'actionSteps': len(action_steps),
            'updateSteps': len(update_steps),
            'deleteSteps': len(delete_steps),
            'coveredActions': len(covered_actions),
            'sourceRecords': source_records,
            'derivedRecords': derived_count,
            'totalPersistedRecords': visible_business + source_records + derived_count,
            'directCreates': visible_business,
            'intakeCreates': source_records,
            'derivedCreates': derived_count,
        },
        'rules': [
            'resolve aliases to owner allocated exact IDs before writes',
            'create records in initial state without action-owned timestamps or subjects',
            'execute business state transitions strictly through Apps EntityAction with expectedVersion',
            'execute scalar mutable updates with explicit expected version',
            'ingest bookingIntake via Gateway reliable source after target order reaches post-action status',
            'both independent effects and readback required; never bypass state machines',
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['generate', 'check', 'plan', 'simulation-plan'])
    parser.add_argument('--fixture', type=Path, default=ROOT / 'fixtures/baseline.json')
    parser.add_argument('--anchor-utc', default='2026-11-01T00:00:00Z', help='explicit offset required')
    parser.add_argument('--run-id', default='replay-20261101', help='synthetic batch identity for simulation-plan')
    parser.add_argument('--mode', choices=MODES, default='replay', help='simulation plan mode')
    parser.add_argument('--cycles', type=int, default=4, help='order/intake cycles for live-stream mode')
    parser.add_argument('--output', type=Path, help='new JSON output; existing files are preserved')
    args = parser.parse_args()
    if args.command == 'simulation-plan':
        result = simulation_plan(args.anchor_utc, args.run_id, mode=args.mode, cycles=args.cycles)
    elif args.command == 'generate':
        result = create(args.anchor_utc)
        validate(result)
    else:
        fixture = json.loads(args.fixture.expanduser().read_text())
        result = validate(fixture) if args.command == 'check' else plan(fixture)
    encoded = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        target = args.output.expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x') as stream:
            stream.write(encoded)
    else:
        print(encoded, end='')


if __name__ == '__main__':
    main()
