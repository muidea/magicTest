#!/usr/bin/env python3
"""ApiKey Gateway + Bearer Apps-Action synthetic orchestrator: plan/run/verify. Never retries an unknown write."""
import argparse
import base64
import copy
from datetime import timedelta
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
from admission_contract import instant, validate_plan
from fixture_tool import MODEL_ROOT, ROOT, simulation_plan


class Failure(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Failure(message)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def strict_json(raw):
    def unique(items):
        result = {}
        for key, value in items:
            require(key not in result, 'duplicate JSON key')
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(Failure('nonfinite JSON')))
    except (UnicodeError, json.JSONDecodeError):
        raise Failure('invalid JSON') from None


def digest(value):
    return 'sha256:' + hashlib.sha256(dumps(value).encode()).hexdigest()


def load(path):
    with Path(path).expanduser().open('rb') as stream:
        raw = stream.read((8 << 20) + 1)
    require(len(raw) <= 8 << 20, 'input size exceeded')
    return strict_json(raw)


def identity(value):
    require(type(value) in (int, str) and re.fullmatch(r'[1-9][0-9]{0,18}', str(value))
            and int(value) <= 9223372036854775807, 'invalid exact int64 identity')
    return str(value)


def definitions():
    return {p.stem: load(p) for p in sorted((MODEL_ROOT / 'definition/application/entities').glob('*.json'))}


def definition_digest():
    return digest({p.relative_to(MODEL_ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in sorted((MODEL_ROOT / 'definition/application').rglob('*')) if p.is_file()})


def checked_plan(value, models):
    mode = value.get('mode', 'replay')
    cycles = value.get('cycles', 4)
    require(value == simulation_plan(value['anchorUtc'], value['runId'], mode=mode, cycles=cycles),
            'plan differs from frozen generator')
    validate_plan(value, list(models.values()))
    return value


def endpoint(url):
    part = urlsplit(url)
    require(part.scheme == 'https' and part.hostname and not part.username and not part.password
            and not part.query and not part.fragment and re.fullmatch(
                r'/api/v1/gateway/services/[A-Za-z0-9_-]+', part.path), 'invalid HTTPS service URL')
    return url


def action_endpoint(url):
    part = urlsplit(url)
    require(part.scheme == 'https' and part.hostname and not part.username and not part.password
            and not part.query and not part.fragment and part.path in (
                '/api/v1/apps/entity/action/execute/',
                '/api/v1/web/proxy/apps/entity/action/execute/',
            ), 'invalid HTTPS Apps action URL')
    return url


def _read_secret(path, env_name, label):
    if path:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600, f'{label} file requires owned regular mode 0600')
            raw = os.read(fd, 16385)
            require(len(raw) <= 16384, f'{label} file too large')
            value = raw.decode().strip()
        finally:
            os.close(fd)
    else:
        value = os.environ.get(env_name, '').strip()
    require(value and len(value) <= 16384 and all(32 < ord(c) < 127 for c in value), f'missing or invalid {label}')
    return value


def secret(path=None):
    return _read_secret(path, 'CHESS_SIM_API_KEY', 'ApiKey')


def action_secret(path=None):
    return _read_secret(path, 'CHESS_SIM_ACTION_TOKEN', 'Apps Action Bearer token')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Failure(f'unexpected HTTP redirect {code}')


def _ssl_context(ca_file=None, trust_leaf=False):
    if ca_file:
        ctx = ssl.create_default_context(cafile=str(Path(ca_file).expanduser()))
        if trust_leaf:
            require(hasattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN'), 'TLS leaf-anchor verification unsupported by this Python/OpenSSL')
            ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return ctx
    return ssl.create_default_context()


def _make_https_handler(context, target_address=None):
    target = (target_address if target_address is not None else os.environ.get('MAGICTEST_TARGET_ADDRESS') or '').strip()
    if not target:
        return HTTPSHandler(context=context)

    class _TargetHTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            class _SniConn(http.client.HTTPSConnection):
                def __init__(self, host, port=None, **kwargs):
                    parsed = urlsplit(f'https://{host}')
                    self._sni_host = parsed.hostname or host
                    super().__init__(target, port=parsed.port or port or 443, **kwargs)

                def connect(self):
                    sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
                    if self._tunnel_host:
                        self.sock = sock
                        self._tunnel()
                    self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_host)

            return self.do_open(_SniConn, req, context=self._context)

    return _TargetHTTPSHandler(context=context)


class Gateway:
    def __init__(self, url, key, ca_file=None, trust_leaf=False, target_address=None):
        self.url = endpoint(url)
        self.key = key
        self.opener = build_opener(_NoRedirect(), _make_https_handler(_ssl_context(ca_file, trust_leaf), target_address=target_address))
        self.requests = 0
        self.last = 0.0

    def _throttle(self):
        require(self.requests < 500, 'request budget exceeded')
        now = time.monotonic()
        if self.last and now - self.last < 0.5:
            time.sleep(0.5 - (now - self.last))
        self.last = time.monotonic()
        self.requests += 1

    def call(self, entity, operation, fields=None, pagination=None, filter_obj=None, value_id=None, expected_version=None):
        self._throttle()
        require(operation in ('query', 'get', 'create', 'update', 'delete'), f'unsupported Gateway operation: {operation}')
        method = {'query': 'GET', 'get': 'GET', 'create': 'POST', 'update': 'PUT', 'delete': 'DELETE'}[operation]
        url = f'{self.url}/{entity}_{operation}'
        if operation in ('get', 'update', 'delete'):
            vid = value_id if value_id is not None else (fields.get('id') if isinstance(fields, dict) else None)
            url = f'{url}/{identity(vid)}'
            if operation == 'delete':
                require(expected_version is not None, 'delete requires expectedVersion')
                url = f"{url}?{urlencode({'expectedVersion': int(identity(expected_version))})}"
        elif operation == 'query':
            pg = pagination or {}
            query_params = {
                '_pageNum': int(pg.get('pageNum', 1)),
                '_pageSize': int(pg.get('pageSize', 100)),
                '_needTotal': 'true',
                '_viewType': 'detail',
            }
            url = f'{url}?{urlencode(query_params)}'
        data = dumps(fields).encode('utf-8') if operation in ('create', 'update') else None
        headers = {
            'Accept': 'application/json',
            'Authorization': f'ApiKey {self.key}',
        }
        if data is not None:
            headers['Content-Type'] = 'application/json'
        req = Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as resp:
                require(200 <= resp.status < 300, f'Gateway HTTP {resp.status}')
                ctype = (resp.headers.get_content_type() or '').lower()
                require(ctype == 'application/json', 'unexpected response Content-Type')
                raw = resp.read((4 << 20) + 1)
                require(len(raw) <= 4 << 20, 'response size exceeded')
                body = strict_json(raw)
                if isinstance(body, dict) and (body.get('error') or body.get('errorCode')):
                    raise Failure(f"Gateway business error: {body.get('error') or body.get('errorReason') or body.get('errorCode')}")
                op_id = resp.headers.get('X-Magic-Operation-ID') or (
                    (body.get('receipt') or {}).get('operationId') if isinstance(body, dict) else None
                ) or ''
                return body, op_id
        except HTTPError as err:
            raise Failure(f'Gateway HTTP {err.code}; body withheld') from None
        except (URLError, ssl.SSLError, http.client.HTTPException, OSError):
            raise Failure('Gateway transport failure; operation outcome unknown') from None

    def get(self, entity, value_id):
        res, _ = self.call(entity, 'get', value_id=value_id)
        val = res.get('value')
        require(isinstance(val, dict), f'missing get value for {entity}:{value_id}')
        return val

    def scan(self, entity):
        collected = []
        page_num = 1
        while True:
            res, _ = self.call(entity, 'query', pagination={'pageNum': page_num, 'pageSize': 100})
            vals = res.get('values') or []
            collected.extend(vals)
            pg = res.get('pagination') or {}
            total = int(pg.get('total', len(collected)))
            require(total <= 1000, 'entity read budget exceeded')
            if len(collected) >= total:
                require(len(collected) == total, 'incomplete pagination count')
                return collected
            if not vals or len(vals) < 100:
                raise Failure('incomplete pagination response')
            page_num += 1


class ActionClient:
    def __init__(self, url, token, application_key='chess-room-booking', ca_file=None, trust_leaf=False, target_address=None):
        self.url = action_endpoint(url)
        self.token = token
        self.application_key = application_key
        self.opener = build_opener(_NoRedirect(), _make_https_handler(_ssl_context(ca_file, trust_leaf), target_address=target_address))
        self.requests = 0
        self.last = 0.0

    def execute(self, scope, entity, action, record_id, expected_version, operation_id, fields=None):
        require(self.requests < 500, 'request budget exceeded')
        now = time.monotonic()
        if self.last and now - self.last < 0.5:
            time.sleep(0.5 - (now - self.last))
        self.last = time.monotonic()
        self.requests += 1
        payload = {
            'apiVersion': 'magic.entity-action/v1',
            'operationId': operation_id,
            'identity': {
                'deploymentId': scope['deploymentId'],
                'artifactDigest': scope['artifactDigest'],
                'namespace': scope['namespace'],
                'runtimeApplicationUuid': scope['runtimeApplicationUuid'],
                'installationId': identity(scope['installationId']),
                'generation': int(identity(scope['generation'])),
                'executionEpoch': int(identity(scope['executionEpoch'])),
            },
            'entity': '/chessRoomBooking/' + entity,
            'action': action,
            'id': identity(record_id),
            'expectedVersion': str(int(expected_version)),
            'fields': [{'name': k, 'value': v} for k, v in sorted((fields or {}).items())],
        }
        sep = '&' if '?' in self.url else '?'
        url = f"{self.url}{sep}{urlencode({'application': self.application_key, 'deploymentId': scope['deploymentId']})}"
        req = Request(
            url,
            data=dumps(payload).encode('utf-8'),
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': f'Bearer {self.token}',
            },
        )
        try:
            with self.opener.open(req, timeout=30) as resp:
                require(200 <= resp.status < 300, f'Apps action HTTP {resp.status}')
                ctype = (resp.headers.get_content_type() or '').lower()
                require(ctype == 'application/json', 'unexpected action Content-Type')
                raw = resp.read((1 << 20) + 1)
                require(len(raw) <= 1 << 20, 'action response exceeded')
                body = strict_json(raw)
                if isinstance(body, dict) and (body.get('error') or body.get('errorCode')):
                    err = body.get('error')
                    if not (isinstance(err, dict) and err.get('code') == 0 and not body.get('errorCode')):
                        raise Failure(f"Apps action error: {err or body.get('errorReason') or body.get('errorCode')}")
                return body
        except HTTPError as err:
            raise Failure(f'Apps action HTTP {err.code}; body withheld') from None
        except (URLError, ssl.SSLError, http.client.HTTPException, OSError):
            raise Failure('Apps action transport failure; action outcome may be unknown') from None


class Journal:
    def __init__(self, directory, binding):
        self.directory = Path(directory).expanduser()
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self._lock_path = self.directory / '.lock'
        self._lock_fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            raise
        self.path = self.directory / 'journal.json'
        if self.path.exists():
            os.chmod(self.path, 0o600)
            self.data = load(self.path)
            require(self.data.get('binding') == binding, 'journal binding mismatch')
            self.data.setdefault('updates', {})
            self.data.setdefault('deletes', {})
        else:
            self.data = {'binding': binding, 'identity': None, 'records': {}, 'actions': {}, 'updates': {}, 'deletes': {}, 'intakes': {}}
            self.save()

    def save(self):
        fd, tmp = tempfile.mkstemp(prefix='.journal-', dir=self.directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(json.dumps(self.data, ensure_ascii=False, indent=2) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def close(self):
        if getattr(self, '_lock_fd', None) is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None


def resolve(values, rows):
    def conv(val):
        if isinstance(val, dict) and set(val) == {'$ref'}:
            target_key = val['$ref']
            require(target_key in rows and rows[target_key].get('id'), f'unresolved alias {target_key}')
            return {'id': int(identity(rows[target_key]['id']))}
        if isinstance(val, list):
            return [conv(item) for item in val]
        return copy.deepcopy(val)
    return {k: conv(v) for k, v in values.items()}


def compare(actual, expected, model, ignored_fields=()):
    fields = {f['name']: f for f in model['fields']}
    for name, value in expected.items():
        if name in ignored_fields:
            continue
        item = actual.get(name)
        typ = fields[name]['type']
        if typ.get('pkgPath') and value is not None:
            if isinstance(value, list):
                require(isinstance(item, list) and sorted(identity(v.get('id')) for v in item) ==
                        sorted(identity(v['id']) for v in value), 'reference collection mismatch')
            else:
                require(isinstance(item, dict) and identity(item.get('id')) == identity(value['id']), 'reference mismatch')
        elif typ['name'] == 'datetime' and value is not None:
            if isinstance(item, str) and re.fullmatch(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}', item):
                item = item.replace(' ', 'T') + 'Z'
            require(instant(item) == instant(value), 'UTC datetime mismatch')
        else:
            require(type(item) is type(value) and item == value, f'scalar/null mismatch on {name}')


def _compare_readback(entity, actual, expected, model):
    ignored = ()
    if entity == 'customerProfile' and expected.get('contactRef'):
        ignored = ('contactRef',)
        require(actual.get('contactRef') == '***已脱敏***',
                'customerProfile.contactRef masking not applied on get readback')
    compare(actual, expected, model, ignored_fields=ignored)


def normalize_execution_identity(value):
    require(isinstance(value, dict), 'missing execution identity')
    deployment_id = value.get('deploymentId', '')
    artifact_digest = value.get('artifactDigest', '')
    namespace = value.get('namespace')
    runtime_uuid = value.get('runtimeApplicationUuid')
    require(re.fullmatch(r'[a-f0-9]{32}', deployment_id) and
            re.fullmatch(r'sha256:[a-f0-9]{64}', artifact_digest) and
            isinstance(namespace, str) and namespace and
            isinstance(runtime_uuid, str) and runtime_uuid, 'invalid execution identity')
    return {
        'deploymentId': deployment_id,
        'artifactDigest': artifact_digest,
        'namespace': namespace,
        'runtimeApplicationUuid': runtime_uuid,
        'installationId': identity(value.get('installationId')),
        'generation': int(identity(value.get('generation'))),
        'executionEpoch': int(identity(value.get('executionEpoch'))),
    }


def receipt_identity(receipt):
    return normalize_execution_identity(receipt.get('identity'))


def _entity_requires_source_receipt(model):
    if not isinstance(model, dict):
        return True
    blocks = model.get('blockInfo') or []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        funcs = (block.get('stageInfo') or {}).get('functions') or {}
        func_values = funcs.values() if isinstance(funcs, dict) else (funcs if isinstance(funcs, list) else ())
        for fn in func_values:
            if isinstance(fn, dict) and fn.get('createEffect') is not None:
                return True
    return bool(model.get('writeRules'))


def accept_create(result, operation, row, journal, model=None):
    receipt = result.get('receipt')
    if receipt is None and not _entity_requires_source_receipt(model):
        value = result.get('value')
        require(isinstance(value, dict), 'missing create value')
        value_id = identity(value.get('id'))
        require(identity(value.get('version', 1)) == '1', 'create version mismatch')
        return {'id': value_id, 'operationId': operation or '', 'status': 'received'}
    require(isinstance(receipt, dict) and receipt.get('apiVersion') in (
        'magic.entity-value-write/v1', 'magic.entity-source-write/v1'), 'missing reliable receipt')
    require(re.fullmatch(r'[a-f0-9]{32}', operation or '') and receipt.get('operationId') == operation
            and receipt.get('operation') == 'create' and not receipt.get('canceled')
            and receipt.get('entity') == '/chessRoomBooking/' + row['entity'], 'receipt operation mismatch')
    scope = receipt_identity(receipt)
    require(journal.data['identity'] is None or normalize_execution_identity(journal.data['identity']) == scope, 'execution identity changed')
    value_id = identity(receipt.get('id'))
    value = result.get('value')
    require(isinstance(value, dict) and identity(value.get('id')) == value_id, 'create identity mismatch')
    require(identity(receipt.get('version')) == '1', 'create version mismatch')
    require(row['entity'] != 'bookingIntake' or receipt.get('effectCount') == 2, 'source effect intentions missing')
    journal.data['identity'] = scope
    return {'id': value_id, 'operationId': operation, 'status': 'received'}


def accept_action(result, operation_id, step, target_id, journal):
    val = result.get('value')
    require(isinstance(val, dict) and val.get('apiVersion') == 'magic.entity-action/v1', 'missing action receipt')
    require(val.get('operationId') == operation_id and val.get('action') == step['action']
            and val.get('entity') == '/chessRoomBooking/' + step['entity']
            and identity(val.get('id')) == identity(target_id), 'action receipt mismatch')
    scope = normalize_execution_identity(val.get('identity'))
    require(journal.data['identity'] is None or normalize_execution_identity(journal.data['identity']) == scope, 'execution identity changed on action')
    require(int(identity(val.get('version'))) >= step['expectedVersion'] + 1, 'action version did not advance')
    return {'status': 'received', 'operationId': operation_id, 'version': int(val['version'])}


def accept_update(result, operation, step, target_id, journal, model=None):
    expected_ver = int(step['expectedVersion']) + 1
    receipt = result.get('receipt')
    if receipt is None and not _entity_requires_source_receipt(model):
        value = result.get('value')
        require(isinstance(value, dict) and identity(value.get('id')) == identity(target_id), 'update identity mismatch')
        require(int(identity(value.get('version', expected_ver))) >= expected_ver, 'update version mismatch')
        return {'status': 'received', 'operationId': operation or '', 'version': int(value.get('version', expected_ver))}
    require(isinstance(receipt, dict) and receipt.get('apiVersion') in (
        'magic.entity-value-write/v1', 'magic.entity-source-write/v1'), 'missing reliable update receipt')
    require(re.fullmatch(r'[a-f0-9]{32}', operation or '') and receipt.get('operationId') == operation
            and receipt.get('operation') == 'update' and not receipt.get('canceled')
            and receipt.get('entity') == '/chessRoomBooking/' + step['entity']
            and identity(receipt.get('id')) == identity(target_id), 'update receipt mismatch')
    scope = receipt_identity(receipt)
    require(journal.data['identity'] is None or normalize_execution_identity(journal.data['identity']) == scope, 'execution identity changed on update')
    require(int(identity(receipt.get('version'))) >= expected_ver, 'update version did not advance')
    value = result.get('value')
    require(isinstance(value, dict) and identity(value.get('id')) == identity(target_id), 'update value identity mismatch')
    return {'status': 'received', 'operationId': operation, 'version': int(receipt.get('version'))}


def accept_delete(result, operation, step, target_id, journal, model=None):
    receipt = result.get('receipt')
    if receipt is None and not _entity_requires_source_receipt(model):
        return {'status': 'received', 'operationId': operation or ''}
    require(isinstance(receipt, dict) and receipt.get('apiVersion') == 'magic.entity-value-write/v1', 'missing reliable delete receipt')
    require(re.fullmatch(r'[a-f0-9]{32}', operation or '') and receipt.get('operationId') == operation
            and receipt.get('operation') == 'delete' and not receipt.get('canceled')
            and receipt.get('entity') == '/chessRoomBooking/' + step['entity']
            and identity(receipt.get('id')) == identity(target_id), 'delete receipt mismatch')
    scope = receipt_identity(receipt)
    require(journal.data['identity'] is None or normalize_execution_identity(journal.data['identity']) == scope, 'execution identity changed on delete')
    return {'status': 'received', 'operationId': operation}


def _find_existing_master(existing_rows, entity, fields):
    def ref_id(val):
        if isinstance(val, dict):
            return str(val.get('id'))
        return str(val)

    for item in existing_rows:
        if entity == 'merchant' and item.get('code') == fields.get('code'):
            return item
        if entity == 'store' and ref_id(item.get('merchantId')) == ref_id(fields.get('merchantId')) and item.get('name') == fields.get('name'):
            return item
        if entity == 'room' and ref_id(item.get('storeId')) == ref_id(fields.get('storeId')) and item.get('code') == fields.get('code'):
            return item
        if entity == 'bookingRule' and item.get('scopeKey') == fields.get('scopeKey') and item.get('ruleVersion') == fields.get('ruleVersion'):
            return item
        if entity == 'openingException' and item.get('scopeKey') == fields.get('scopeKey') and item.get('localDate') == fields.get('localDate'):
            return item
        if entity == 'customerProfile' and item.get('subject') == fields.get('subject'):
            return item
        if entity == 'staffAssignment' and ref_id(item.get('merchantId')) == ref_id(fields.get('merchantId')) and item.get('subject') == fields.get('subject'):
            return item
    return None


def _run_negative_probes(plan, gateway, journal, action_client=None):
    rows = journal.data['records']
    o02_row = next(r for r in plan.get('directCreates', []) if r['key'] == 'bookingOrder:O02')
    o02_vals = resolve(o02_row['values'], rows)
    intake_o02 = next((r for r in plan.get('intakeCreates', []) if r['key'] == 'bookingIntake:O02'), None)
    probes = [
        (
            'direct_roomOccupancy_create_rejected',
            lambda: gateway.call('roomOccupancy', 'create', fields={
                'merchantId': o02_vals['merchantId'],
                'storeId': o02_vals['storeId'],
                'roomId': o02_vals['roomId'],
                'orderId': {'id': int(identity(rows['bookingOrder:O02']['id']))},
                'intakeKey': f"NEG-OCC-{plan['runId'].upper()}",
                'allocationRevision': 1,
                'startAt': o02_vals['startAt'],
                'endAt': o02_vals['endAt'],
                'durationMinutes': 60,
                'isPeakWindow': False,
                'state': 'active',
            }),
        ),
        (
            'direct_orderEvent_create_rejected',
            lambda: gateway.call('orderEvent', 'create', fields={
                'orderId': {'id': int(identity(rows['bookingOrder:O02']['id']))},
                'intakeKey': f"NEG-EVT-{plan['runId'].upper()}",
                'eventSequence': 9,
                'eventType': 'channel_sync',
                'toStatus': 'confirmed',
                'actorSubject': 'neg:probe',
                'occurredAt': o02_vals['startAt'],
                'operationId': 'NEG-OP-1',
            }),
        ),
        (
            'cross_merchant_room_rejected',
            lambda: gateway.call('room', 'create', fields={
                'merchantId': {'id': int(identity(rows['merchant:A']['id']))},
                'storeId': {'id': int(identity(rows['store:B1']['id']))},
                'code': f"NEG-XM-{plan['runId'][:16]}",
                'name': '跨商户越界测试房',
                'roomType': 'mahjong',
                'capacity': 4,
                'hourlyRate': 5000,
                'minDurationMinutes': 60,
                'availability': 'active',
            }),
        ),
        (
            'openingException_replace_missing_windows_rejected',
            lambda: gateway.call('openingException', 'create', fields={
                'merchantId': {'id': int(identity(rows['merchant:A']['id']))},
                'storeId': {'id': int(identity(rows['store:A2']['id']))},
                'roomId': None,
                'scopeKey': 'fixture:store:A2',
                'localDate': '2026-11-10',
                'localWindows': None,
                'effect': 'replace',
                'reason': 'negative-probe-missing-windows',
            }),
        ),
    ]
    if intake_o02 is not None:
        bad_intake = resolve(intake_o02['values'], rows)
        bad_intake['intakeKey'] = 'neg-bad-lowercase-key'
        probes.append((
            'bookingIntake_lowercase_key_rejected',
            lambda payload=bad_intake: gateway.call('bookingIntake', 'create', fields=payload),
        ))
    overlap_order = copy.deepcopy(o02_vals)
    overlap_order['startAt'] = (instant(o02_vals['startAt']) + timedelta(minutes=30)).isoformat().replace('+00:00', 'Z')
    overlap_order['endAt'] = (instant(o02_vals['endAt']) + timedelta(minutes=30)).isoformat().replace('+00:00', 'Z')
    probes.append((
        'bookingOrder_overlapping_slot_rejected',
        lambda payload=overlap_order: gateway.call('bookingOrder', 'create', fields=payload),
    ))
    computed_order = copy.deepcopy(o02_vals)
    computed_order['startAt'] = (instant(o02_vals['startAt']) + timedelta(days=10)).isoformat().replace('+00:00', 'Z')
    computed_order['endAt'] = (instant(o02_vals['endAt']) + timedelta(days=10)).isoformat().replace('+00:00', 'Z')
    computed_order['durationMinutes'] = 60
    probes.append((
        'bookingOrder_computed_durationMinutes_rejected',
        lambda payload=computed_order: gateway.call('bookingOrder', 'create', fields=payload),
    ))
    refcopy_order = copy.deepcopy(o02_vals)
    refcopy_order['startAt'] = (instant(o02_vals['startAt']) + timedelta(days=11)).isoformat().replace('+00:00', 'Z')
    refcopy_order['endAt'] = (instant(o02_vals['endAt']) + timedelta(days=11)).isoformat().replace('+00:00', 'Z')
    refcopy_order['customerSubject'] = 'fixture:customer:U1'
    probes.append((
        'bookingOrder_computed_customerSubject_rejected',
        lambda payload=refcopy_order: gateway.call('bookingOrder', 'create', fields=payload),
    ))
    if action_client is not None:
        probes.append((
            'bookingOrder_stale_version_action_rejected',
            lambda: action_client.execute(
                journal.data['identity'],
                'bookingOrder',
                'check-in',
                rows['bookingOrder:O02']['id'],
                1,
                secrets.token_hex(16),
                {},
            ),
        ))
        if 'merchant:C' in rows:
            probes.append((
                'merchant_terminal_rejected_action_rejected',
                lambda: action_client.execute(
                    journal.data['identity'],
                    'merchant',
                    'approve',
                    rows['merchant:C']['id'],
                    2,
                    secrets.token_hex(16),
                    {'actionReason': '非法复用终态驳回商户'},
                ),
            ))

    passed = []
    for name, fn in probes:
        rejected = False
        try:
            fn()
        except Failure:
            rejected = True
        require(rejected, f'negative probe unexpectedly succeeded: {name}')
        passed.append(name)
    return passed


def run(plan, models, gateway, journal, action_client=None, allow_existing=False, skip_negative_probes=False):
    rows = journal.data['records']
    actions = journal.data['actions']
    updates = journal.data.setdefault('updates', {})
    deletes = journal.data.setdefault('deletes', {})
    intakes = journal.data['intakes']
    mode = plan.get('mode', 'replay')

    existing_scans = {}
    if not rows:
        for name in models:
            scanned = gateway.scan(name)
            existing_scans[name] = scanned
            if not allow_existing:
                require(len(scanned) == 0, f'instance not empty before initial run: {name}')

    planned_customer_subjects = {
        r['key']: r['values']['subject']
        for r in plan.get('directCreates', [])
        if r.get('entity') == 'customerProfile' and 'subject' in (r.get('values') or {})
    }

    # Stage 1: Direct creates
    master_entities = {'merchant', 'store', 'room', 'bookingRule', 'openingException', 'customerProfile', 'staffAssignment'}
    reused_keys = set()
    for row in plan.get('directCreates', []):
        key, entity = row['key'], row['entity']
        fields = resolve(row['values'], rows)
        entry = rows.get(key)
        if entry is None and allow_existing and entity in master_entities:
            found = _find_existing_master(existing_scans.get(entity, []), entity, fields)
            if found is not None:
                rows[key] = {'id': identity(found['id']), 'operationId': 'existing', 'status': 'confirmed', 'reused': True}
                reused_keys.add(key)
                journal.save()
                continue
        if entry is None:
            rows[key] = {'status': 'sending', 'payloadDigest': digest(fields)}
            journal.save()
            result, operation = gateway.call(entity, 'create', fields=fields)
            accepted = accept_create(result, operation, row, journal, model=models[entity])
            rows[key].update(accepted)
            journal.save()
        else:
            require(entry.get('payloadDigest') == digest(fields), f'direct payload changed on {key}')
            require(entry.get('status') in ('received', 'confirmed') and entry.get('id'),
                    f'unknown write outcome on {key}: inspect original operation; never retry')
        if rows[key]['status'] != 'confirmed':
            actual = gateway.get(entity, rows[key]['id'])
            _compare_readback(entity, actual, fields, models[entity])
            if entity == 'store':
                require(str(actual.get('code', '')).startswith('STR-'), 'codeGenerator did not populate store.code')
            if entity == 'bookingRule':
                require(str(actual.get('ruleCode', '')).startswith('BRL-'), 'codeGenerator did not populate bookingRule.ruleCode')
            if entity == 'bookingOrder':
                require(str(actual.get('orderNo', '')).startswith('ORD-'), 'codeGenerator did not populate bookingOrder.orderNo')
                require(actual.get('durationMinutes') == 60, 'computed bookingOrder.durationMinutes mismatch')
                cust_ref = (row['values'].get('customerId') or {}).get('$ref') if isinstance(row['values'].get('customerId'), dict) else None
                expected_subj = planned_customer_subjects.get(cust_ref) or gateway.get('customerProfile', fields['customerId']['id']).get('subject')
                require(bool(str(expected_subj or '').strip()) and actual.get('customerSubject') == expected_subj, 'refCopy bookingOrder.customerSubject mismatch')
            if entity == 'complaint':
                require(str(actual.get('caseNo', '')).startswith('CMP-'), 'codeGenerator did not populate complaint.caseNo')
                order_rec = gateway.get('bookingOrder', fields['orderId']['id'])
                order_cust_id = (order_rec.get('customerId') or {}).get('id')
                require(identity((actual.get('complainantId') or {}).get('id')) == identity(order_cust_id), 'refCopy complaint.complainantId mismatch')
                expected_subj = order_rec.get('customerSubject') or gateway.get('customerProfile', order_cust_id).get('subject')
                require(bool(str(expected_subj or '').strip()) and actual.get('complainantSubject') == expected_subj, 'refCopy complaint.complainantSubject mismatch')
            audit_cfg = models[entity].get('writeRules', {}).get('audit') or {}
            created_at_field = audit_cfg.get('createdAtField')
            if created_at_field:
                require(isinstance(actual.get(created_at_field), str) and bool(str(actual.get(created_at_field)).strip()),
                        f'missing audit {created_at_field} on {key}')
            require(identity(actual.get('version')) == '1', 'initial create version mismatch')
            rows[key]['status'] = 'confirmed'
            journal.save()

    # Stage 2: Apps EntityAction transitions
    for step in plan.get('actionSteps', []):
        skey = step['key']
        target_key = step['targetKey']
        if rows[target_key].get('reused'):
            actions[skey] = {'status': 'confirmed', 'reused': True}
            journal.save()
            continue
        target_id = rows[target_key]['id']
        aentry = actions.get(skey)
        step_digest = digest(step)
        if aentry is None:
            require(action_client is not None, 'action client required for business state actions')
            op_id = secrets.token_hex(16)
            actions[skey] = {'status': 'sending', 'operationId': op_id, 'payloadDigest': step_digest}
            journal.save()
            res = action_client.execute(journal.data['identity'], step['entity'], step['action'],
                                        target_id, step['expectedVersion'], op_id, step.get('fields'))
            accepted = accept_action(res, op_id, step, target_id, journal)
            actions[skey].update(accepted)
            journal.save()
        else:
            require(aentry.get('payloadDigest') == step_digest, 'action payload changed')
            require(aentry.get('status') in ('received', 'confirmed'),
                    'action outcome unknown: stop and inspect original Apps operation; do not retry')
        if actions[skey]['status'] != 'confirmed':
            actual = gateway.get(step['entity'], target_id)
            require(int(identity(actual.get('version'))) >= step['expectedVersion'] + 1,
                    'post-action record version did not advance')
            actions[skey]['status'] = 'confirmed'
            journal.save()

    # Stage 2b: Controlled scalar updates & deletes
    for step in plan.get('updateSteps', []):
        ukey = step['key']
        target_key = step['targetKey']
        if rows[target_key].get('reused'):
            updates[ukey] = {'status': 'confirmed', 'reused': True}
            journal.save()
            continue
        target_id = rows[target_key]['id']
        fields = resolve(step['fields'], rows)
        uentry = updates.get(ukey)
        step_digest = digest({'step': step, 'fields': fields})
        if uentry is None:
            updates[ukey] = {'status': 'sending', 'payloadDigest': step_digest}
            journal.save()
            payload = {'version': int(step['expectedVersion']), **fields}
            result, operation = gateway.call(step['entity'], 'update', fields=payload, value_id=target_id)
            accepted = accept_update(result, operation, step, target_id, journal, model=models[step['entity']])
            updates[ukey].update(accepted)
            journal.save()
        else:
            require(uentry.get('payloadDigest') == step_digest, 'update payload changed on ' + ukey)
            require(uentry.get('status') in ('received', 'confirmed'),
                    'update outcome unknown: stop and inspect original operation; do not retry')
        if updates[ukey]['status'] != 'confirmed':
            actual = gateway.get(step['entity'], target_id)
            _compare_readback(step['entity'], actual, fields, models[step['entity']])
            require(int(identity(actual.get('version'))) >= step['expectedVersion'] + 1,
                    'post-update record version did not advance')
            updates[ukey]['status'] = 'confirmed'
            journal.save()

    for step in plan.get('deleteSteps', []):
        dkey = step['key']
        target_key = step['targetKey']
        target_id = rows[target_key]['id']
        dentry = deletes.get(dkey)
        step_digest = digest(step)
        if dentry is None:
            deletes[dkey] = {'status': 'sending', 'payloadDigest': step_digest}
            journal.save()
            result, operation = gateway.call(step['entity'], 'delete', value_id=target_id, expected_version=step['expectedVersion'])
            accepted = accept_delete(result, operation, step, target_id, journal, model=models[step['entity']])
            deletes[dkey].update(accepted)
            journal.save()
        else:
            require(dentry.get('payloadDigest') == step_digest, 'delete payload changed on ' + dkey)
            require(dentry.get('status') in ('received', 'confirmed'),
                    'delete outcome unknown: stop and inspect original operation; do not retry')
        if deletes[dkey]['status'] != 'confirmed':
            deletes[dkey]['status'] = 'confirmed'
            journal.save()

    # Stage 3: Reliable source ingestion (bookingIntake -> CreateEffect)
    for row in plan.get('intakeCreates', []):
        key, entity = row['key'], row['entity']
        require(entity == 'bookingIntake', 'only bookingIntake allowed in intakeCreates')
        fields = resolve(row['values'], rows)
        ientry = intakes.get(key)
        if ientry is None:
            intakes[key] = {'status': 'sending', 'payloadDigest': digest(fields)}
            journal.save()
            result, operation = gateway.call(entity, 'create', fields=fields)
            accepted = accept_create(result, operation, row, journal, model=models[entity])
            intakes[key].update(accepted)
            journal.save()
        else:
            require(ientry.get('payloadDigest') == digest(fields), 'submitted intake payload changed')
            require(ientry.get('status') in ('received', 'confirmed') and ientry.get('id'),
                    'intake write outcome unknown: stop and inspect original operation; do not resend')
        if intakes[key]['status'] != 'confirmed':
            actual = gateway.get(entity, intakes[key]['id'])
            compare(actual, fields, models[entity])
            require(identity(actual.get('version')) == '1', 'independent intake create version mismatch')
            intakes[key]['status'] = 'confirmed'
            journal.save()

    # Stage 4: Non-destructive negative boundary probes (replay default)
    neg_passed = journal.data.get('negativeProbes') or []
    if mode == 'replay' and not skip_negative_probes and not neg_passed:
        neg_passed = _run_negative_probes(plan, gateway, journal, action_client=action_client)
        journal.data['negativeProbes'] = neg_passed
        journal.save()

    return {
        'mode': mode,
        'directConfirmed': len(rows),
        'actionsConfirmed': len(actions),
        'updatesConfirmed': len(updates),
        'deletesConfirmed': len(deletes),
        'intakesConfirmed': len(intakes),
        'coveredActions': plan.get('coveredActions', []),
        'negativeProbesPassed': len(neg_passed),
        'negativeProbeDetails': neg_passed,
        'derivedVerified': False,
        'taskReceiptsVerified': False,
    }


def derived_identity(deployment, intake_key):
    raw = json.dumps([deployment, intake_key], ensure_ascii=False, separators=(',', ':')).encode()
    return 'CRB-I-' + base32_b32(raw)


def base32_b32(raw):
    return base64.b32encode(hashlib.sha256(raw).digest()).decode().rstrip('=')


def verify(plan, models, gateway, journal, wait_seconds=0, allow_existing=False):
    rows = journal.data['records']
    actions = journal.data['actions']
    updates = journal.data.get('updates', {})
    deletes = journal.data.get('deletes', {})
    intakes_journal = journal.data['intakes']
    journal.data.pop('readbackVerified', None)
    journal.save()

    require(set(rows) == {r['key'] for r in plan.get('directCreates', [])} and journal.data['identity'],
            'direct phase incomplete')
    require(set(actions) == {s['key'] for s in plan.get('actionSteps', [])}, 'action phase incomplete')
    require(set(updates) == {s['key'] for s in plan.get('updateSteps', [])}, 'update phase incomplete')
    require(set(deletes) == {s['key'] for s in plan.get('deleteSteps', [])}, 'delete phase incomplete')
    require(set(intakes_journal) == {r['key'] for r in plan.get('intakeCreates', [])}, 'intake phase incomplete')

    final_states = plan.get('finalStates', {})
    final_versions = plan.get('finalVersions', {})
    deleted_keys = {s['targetKey'] for s in plan.get('deleteSteps', [])}
    planned_customer_subjects = {
        r['key']: r['values']['subject']
        for r in plan.get('directCreates', [])
        if r.get('entity') == 'customerProfile' and 'subject' in (r.get('values') or {})
    }

    for row in plan.get('directCreates', []):
        entry = rows[row['key']]
        require(entry.get('status') == 'confirmed', 'direct write not confirmed')
        if row['key'] in deleted_keys:
            continue
        actual = gateway.get(row['entity'], entry['id'])
        if entry.get('reused'):
            continue
        entity = row['entity']
        expected_values = resolve(row['values'], rows)
        rules = models[entity].get('writeRules', {})
        state_rule = rules.get('state')
        triggered_time_fields = set()
        triggered_subject_fields = set()
        if state_rule and row['key'] in final_states:
            expected_values[state_rule['field']] = final_states[row['key']]
            actions_meta = {a['key']: a for a in rules.get('actions', [])}
            for step in plan.get('actionSteps', []):
                if step['targetKey'] != row['key']:
                    continue
                act_rule = actions_meta[step['action']]
                expected_values[state_rule['field']] = act_rule['to']
                for fname, fval in (step.get('fields') or {}).items():
                    expected_values[fname] = fval
                if act_rule.get('timeField'):
                    triggered_time_fields.add(act_rule['timeField'])
                if act_rule.get('subjectField'):
                    triggered_subject_fields.add(act_rule['subjectField'])
        for ustep in plan.get('updateSteps', []):
            if ustep['targetKey'] == row['key']:
                expected_values.update(resolve(ustep.get('fields', {}), rows))
        if entity == 'bookingOrder':
            expected_values['durationMinutes'] = 60
            cust_ref = (row['values'].get('customerId') or {}).get('$ref') if isinstance(row['values'].get('customerId'), dict) else None
            expected_values['customerSubject'] = planned_customer_subjects.get(cust_ref) or gateway.get('customerProfile', expected_values['customerId']['id']).get('subject')
        if entity == 'complaint':
            order_rec = gateway.get('bookingOrder', expected_values['orderId']['id'])
            order_cust = order_rec.get('customerId') or {}
            expected_values['complainantId'] = {'id': order_cust['id']}
            expected_values['complainantSubject'] = order_rec.get('customerSubject') or gateway.get('customerProfile', order_cust['id']).get('subject')
        _compare_readback(entity, actual, expected_values, models[entity])
        audit_cfg = rules.get('audit') or {}
        created_at_field = audit_cfg.get('createdAtField')
        if created_at_field:
            require(isinstance(actual.get(created_at_field), str) and bool(str(actual.get(created_at_field)).strip()),
                    f'missing audit {created_at_field} on {row["key"]}')
        for tf in sorted(triggered_time_fields):
            tval = actual.get(tf)
            require(isinstance(tval, str) and bool(tval.strip()), f'missing action timeField {row["key"]}.{tf}')
            if re.fullmatch(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}', tval):
                tval = tval.replace(' ', 'T') + 'Z'
            instant(tval)
        for subf in sorted(triggered_subject_fields):
            sval = actual.get(subf)
            require(isinstance(sval, str) and bool(sval.strip()), f'missing action subjectField {row["key"]}.{subf}')
        if entity == 'store':
            require(str(actual.get('code', '')).startswith('STR-'), 'missing store code from codeGenerator')
        if entity == 'bookingRule':
            require(str(actual.get('ruleCode', '')).startswith('BRL-'), 'missing ruleCode from codeGenerator')
        if entity == 'bookingOrder':
            require(str(actual.get('orderNo', '')).startswith('ORD-'), 'missing orderNo from codeGenerator')
        if entity == 'complaint':
            require(str(actual.get('caseNo', '')).startswith('CMP-'), 'missing caseNo from codeGenerator')
        expected_ver = str(final_versions.get(row['key'], 1))
        require(identity(actual.get('version')) == expected_ver, f'post-action version mismatch on {row["key"]}')

    for step in plan.get('actionSteps', []):
        require(actions[step['key']].get('status') == 'confirmed', 'action step not confirmed')
    for step in plan.get('updateSteps', []):
        require(updates[step['key']].get('status') == 'confirmed', 'update step not confirmed')
    for step in plan.get('deleteSteps', []):
        require(deletes[step['key']].get('status') == 'confirmed', 'delete step not confirmed')

    for row in plan.get('intakeCreates', []):
        ientry = intakes_journal[row['key']]
        require(ientry.get('status') == 'confirmed', 'intake create not confirmed')
        actual = gateway.get(row['entity'], ientry['id'])
        compare(actual, resolve(row['values'], rows), models[row['entity']])
        require(identity(actual.get('version')) == '1', 'independent intake version mismatch')

    customer_masked_ids = {
        identity(rows[r['key']]['id'])
        for r in plan.get('directCreates', [])
        if r['entity'] == 'customerProfile' and r['key'] in rows and not rows[r['key']].get('reused') and r['values'].get('contactRef')
    }

    order_action_specs = {
        'confirm': ('order_confirmed', 'confirmed', 'active'),
        'reject': ('order_rejected', 'merchant_rejected', 'released'),
        'expire': ('order_expired', 'pending_expired', 'released'),
        'check-in': ('checked_in', 'in_use', 'active'),
        'complete': ('order_completed', 'completed', 'released'),
        'mark-no-show': ('marked_no_show', 'no_show', 'released'),
        'cancel-by-customer': ('canceled_by_customer', 'customer_canceled', 'released'),
        'cancel-by-merchant': ('canceled_by_merchant', 'merchant_canceled', 'released'),
    }
    direct_by_key = {r['key']: r for r in plan.get('directCreates', [])}
    order_action_steps = [s for s in plan.get('actionSteps', []) if s['entity'] == 'bookingOrder']

    deadline = time.monotonic() + wait_seconds
    intakes = {r['key']: r for r in plan.get('intakeCreates', [])}
    derived_plan = plan.get('derivedExpectations', [])
    while True:
        inventories, total = {}, 0
        for name in models:
            inventories[name] = gateway.scan(name)
            total += len(inventories[name])
            require(total <= 1000, 'total read row budget exceeded')
        for cp in inventories.get('customerProfile', []):
            cp_id = identity(cp.get('id'))
            if cp_id in customer_masked_ids:
                require(cp.get('contactRef') == '***已脱敏***',
                        f'customerProfile.contactRef masking not applied on query readback for {cp_id}')
        missing = False
        target_ids = {name: set() for name in ('roomOccupancy', 'orderEvent')}
        for expected in derived_plan:
            entity = expected['entity']
            intake_key = intakes[expected['sourceKey']]['values']['intakeKey']
            key = derived_identity(journal.data['identity']['deploymentId'], intake_key)
            candidates = [r for r in inventories[entity] if r.get('intakeKey') == key]
            require(len(candidates) <= 1, 'duplicate derived identity')
            if not candidates:
                missing = True
                continue
            row_id = identity(candidates[0].get('id'))
            target_ids[entity].add(row_id)
            actual = gateway.get(entity, row_id)
            compare(actual, resolve(expected['expectedValues'], rows) | {'intakeKey': key}, models[entity])
        action_derived_confirmed = 0
        order_no_cache = {}
        for step in order_action_steps:
            tkey = step['targetKey']
            if tkey not in order_no_cache:
                order_no_cache[tkey] = gateway.get('bookingOrder', rows[tkey]['id']).get('orderNo', '')
            order_no = order_no_cache[tkey]
            act_intake_key = f"ACT-{order_no}-{step['expectedVersion']}"
            candidates = [r for r in inventories['orderEvent'] if r.get('intakeKey') == act_intake_key]
            require(len(candidates) <= 1, 'duplicate action-derived orderEvent intakeKey')
            if not candidates:
                missing = True
                continue
            evt = gateway.get('orderEvent', candidates[0].get('id'))
            exp_evt_type, exp_to_status, exp_occ_state = order_action_specs[step['action']]
            compare(
                evt,
                {
                    'orderId': {'id': int(identity(rows[step['targetKey']]['id']))},
                    'eventSequence': 100 + step['expectedVersion'],
                    'eventType': exp_evt_type,
                    'toStatus': exp_to_status,
                },
                models['orderEvent'],
            )
            target_ids['orderEvent'].add(identity(evt.get('id')))
            occ_candidates = [r for r in inventories['roomOccupancy'] if r.get('intakeKey') == act_intake_key]
            require(len(occ_candidates) <= 1, 'duplicate action-derived roomOccupancy intakeKey')
            if not occ_candidates:
                missing = True
                continue
            occ = gateway.get('roomOccupancy', occ_candidates[0].get('id'))
            compare(
                occ,
                {
                    'orderId': {'id': int(identity(rows[step['targetKey']]['id']))},
                    'allocationRevision': 100 + step['expectedVersion'],
                    'state': exp_occ_state,
                },
                models['roomOccupancy'],
            )
            target_ids['roomOccupancy'].add(identity(occ.get('id')))
            action_derived_confirmed += 1
        for name in models:
            actual_ids = {identity(r.get('id')) for r in inventories[name]}
            if name in target_ids:
                expected_ids = target_ids[name]
            elif name == 'bookingIntake':
                expected_ids = {identity(intakes_journal[r['key']]['id']) for r in plan.get('intakeCreates', [])}
            else:
                expected_ids = {identity(rows[r['key']]['id']) for r in plan.get('directCreates', []) if r['entity'] == name and r['key'] not in deleted_keys}
            if allow_existing:
                require(expected_ids <= actual_ids, f'missing expected records in {name}')
            else:
                require(actual_ids == expected_ids, f'unexpected or missing instance records in {name}')
        if not missing:
            journal.data['readbackVerified'] = True
            journal.save()
            return {
                'directConfirmed': len(rows),
                'actionsConfirmed': len(actions),
                'updatesConfirmed': len(updates),
                'deletesConfirmed': len(deletes),
                'intakesConfirmed': len(intakes_journal),
                'derivedReadbackConfirmed': len(derived_plan),
                'actionDerivedEventsConfirmed': action_derived_confirmed,
                'coveredActions': plan.get('coveredActions', []),
                'negativeProbesPassed': len(journal.data.get('negativeProbes') or []),
                'totalRecords': total,
                'taskReceiptsVerified': False,
                'liveAccepted': False,
                'next': 'platform owner verifies task receipts and 26 workbench pages',
            }
        require(time.monotonic() < deadline, 'derived readback incomplete; inspect platform tasks, never create targets directly')
        time.sleep(min(2, max(0, deadline - time.monotonic())))


def inspect_instance(models, gateway):
    """Read-only Gateway scan across all simulation entity models."""
    counts, total = {}, 0
    for name in sorted(models):
        rows = gateway.scan(name)
        counts[name] = len(rows)
        total += len(rows)
        require(total <= 1000, 'total read row budget exceeded')
    return {
        'mode': 'inspect',
        'empty': total == 0,
        'totalRecords': total,
        'counts': counts,
        'readOnly': True,
        'liveAccepted': False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'run', 'verify', 'inspect'))
    parser.add_argument('--mode', choices=('seed', 'replay', 'live-stream'), default='replay')
    parser.add_argument('--cycles', type=int, default=4)
    parser.add_argument('--allow-existing', action='store_true', help='allow incremental live-stream run on populated instance')
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--anchor-utc', default='2026-11-01T00:00:00Z')
    parser.add_argument('--run-id', default='replay-closeout-20261122')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--service-url', default='https://panel.local.vpc/api/v1/gateway/services/chess_room_booking_simulation')
    parser.add_argument('--action-url', default='https://panel.local.vpc/api/v1/apps/entity/action/execute/')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--api-key-file', type=Path)
    parser.add_argument('--action-token-file', type=Path)
    parser.add_argument('--ca-file', type=Path)
    parser.add_argument('--trust-leaf', action='store_true')
    parser.add_argument('--target-address')
    parser.add_argument('--skip-negative-probes', action='store_true')
    parser.add_argument('--wait-seconds', type=int, default=0)
    args = parser.parse_args()
    journal = None
    try:
        if args.command == 'plan':
            value = simulation_plan(args.anchor_utc, args.run_id, mode=args.mode, cycles=args.cycles)
            checked_plan(value, definitions())
            if args.output:
                with args.output.expanduser().open('x') as stream:
                    stream.write(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
            else:
                print(dumps(value))
            return
        if args.command == 'inspect':
            models = definitions()
            url = endpoint(args.service_url)
            gateway = Gateway(url, secret(args.api_key_file), args.ca_file, args.trust_leaf, target_address=args.target_address)
            print(dumps(inspect_instance(models, gateway)))
            return
        require(args.state_dir is not None and 0 <= args.wait_seconds <= 60, 'state-dir and wait budget 0..60 required')
        models = definitions()
        if args.plan:
            plan = checked_plan(load(args.plan), models)
        else:
            plan = checked_plan(simulation_plan(args.anchor_utc, args.run_id, mode=args.mode, cycles=args.cycles), models)
        url = endpoint(args.service_url)
        journal = Journal(args.state_dir, {'serviceUrl': url, 'planDigest': digest(plan), 'definitionDigest': definition_digest()})
        gateway = Gateway(url, secret(args.api_key_file), args.ca_file, args.trust_leaf, target_address=args.target_address)
        allow_existing = args.allow_existing or (plan.get('mode') == 'live-stream' and os.environ.get('CHESS_ALLOW_EXISTING') == '1')
        if args.command == 'run' and plan.get('actionSteps'):
            token = action_secret(args.action_token_file) if (args.action_token_file or os.environ.get('CHESS_SIM_ACTION_TOKEN')) else None
            action_client = ActionClient(args.action_url, token, ca_file=args.ca_file, trust_leaf=args.trust_leaf, target_address=args.target_address) if token else None
            result = run(plan, models, gateway, journal, action_client=action_client, allow_existing=allow_existing, skip_negative_probes=args.skip_negative_probes)
        elif args.command == 'run':
            result = run(plan, models, gateway, journal, allow_existing=allow_existing, skip_negative_probes=args.skip_negative_probes)
        else:
            result = verify(plan, models, gateway, journal, args.wait_seconds, allow_existing=allow_existing)
        print(dumps(result))
    except Failure as error:
        print(str(error) + '; no write was retried.')
        raise SystemExit(1) from None
    except (ValueError, KeyError, TypeError, OSError):
        print('Simulation stopped; review local journal and platform original operation. No write was retried.')
        raise SystemExit(1) from None
    finally:
        if journal:
            journal.close()


if __name__ == '__main__':
    main()
