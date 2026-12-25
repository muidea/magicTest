// Provider policy is owned by Panel; CAS owns the original author's roles.
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');
const { isDeepStrictEqual: same } = require('node:util');
const { fixture } = require('./delivery_cases.cjs');
const { packageContent, deploymentPackageUpload } = require('./owner_transport.cjs');
const { PORTAL_BASIC_KEYS } = require('./platform_profiles.cjs');
const packages = '/panel/application/deployment-packages/';
const requests = '/panel/application/deployment-requests/';
const operations = '/panel/operations/namespaces/panel/application-deployment-operations/';
const installations = '/panel/application/installations/';
const PROVIDER_SPECS = {
  magicBase: {
    applicationUuid: 'a4f1c8e2d7b349068e5a2c1d9f0b7314',
    applicationName: 'magicBase',
    description: 'magicBase 按需模型执行节点（modelExecution 运行提供方）',
    providerKind: 'modelExecution',
    componentKey: 'base',
    imageReference: 'docker.io/muidea/magicbase',
    gomemlimitDefault: '384MiB',
    includeTraceSQL: true,
    gatewayIdentity: false,
  },
  magicGateway: {
    applicationUuid: 'c9e3b7a1f4d248659a0e6c3b8d1f5207',
    applicationName: 'magicGateway',
    description: 'magicGateway 按需模型网关节点（modelGateway 运行提供方）',
    providerKind: 'modelGateway',
    componentKey: 'gateway',
    imageReference: 'docker.io/muidea/magicgateway',
    gomemlimitDefault: '256MiB',
    includeTraceSQL: false,
    gatewayIdentity: true,
  },
};
const GATEWAY_CONTROL_SCOPES = [
  'cas.accounts.read',
  'cas.endpoints.read',
  'cas.resource-tokens.check',
  'cas.roles.read',
  'cas.subject-authorizations.check',
];
// Engine currently maps this exact InvalidAuthority owner result to HTTP401.
// Code/message and a separate live session check distinguish it from login.
const policyDenied = (r, message) => [200, 400, 401, 403].includes(r?.status) && r.data?.error?.code === 5 && r.data.error.message === message && r.data.value == null;
const schemaRejected = (r, fieldName) => [200, 400].includes(r?.status) && r.data?.error?.code === 4 &&
  typeof r.data.error.message === 'string' && r.data.error.message.includes(`unknown field "${fieldName}"`) && r.data.value == null;
const sha256 = bytes => 'sha256:' + crypto.createHash('sha256').update(bytes).digest('hex');

function buildProviderArchive(kind, options = {}) {
  const spec = PROVIDER_SPECS[kind];
  if (!spec) throw new Error(`Unsupported runtime provider kind: ${kind}`);
  const releaseVersion = options.releaseVersion || '1.0.0';
  const imageTag = options.imageTag || `v${releaseVersion}`;
  const imageDigest = options.imageDigest || ('sha256:' + crypto.randomBytes(32).toString('hex'));
  const parameters = {
    gomemlimit: {
      type: 'string',
      label: 'Go 内存软上限 (GOMEMLIMIT)',
      required: false,
      default: spec.gomemlimitDefault,
      pattern: '^[1-9][0-9]{0,4}(MiB|GiB)$',
    },
    gomaxprocs: {
      type: 'string',
      label: 'Go 并发线程数 (GOMAXPROCS)',
      required: false,
      default: '',
      pattern: '^(|[1-9]|[1-5][0-9]|6[0-4])$',
    },
    gogc: {
      type: 'integer',
      label: 'GC 触发阈值 (GOGC)',
      required: false,
      default: '100',
      min: 50,
      max: 400,
    },
    'bg-task-queue-size': {
      type: 'integer',
      label: '后台任务队列容量',
      required: false,
      default: '10000',
      min: 1000,
      max: 200000,
    },
    'hub-event-queue-size': {
      type: 'integer',
      label: 'EventHub 事件队列容量',
      required: false,
      default: '500000',
      min: 10000,
      max: 2000000,
    },
    tz: {
      type: 'string',
      label: '运行与配额统计时区',
      required: false,
      default: 'Asia/Shanghai',
      pattern: '^(UTC|[A-Za-z_]+/[A-Za-z0-9_+\\-]+(/[A-Za-z0-9_+\\-]+)?)$',
    },
    'magicengine-elapse': {
      type: 'integer',
      label: '慢请求告警阈值（秒）',
      required: false,
      default: '1',
      min: 1,
      max: 60,
    },
  };
  const observabilityFields = ['tz', 'magicengine-elapse'];
  const environment = {
    MAGICENGINE_ENV: { literal: 'production' },
    MAGICENGINE_ELAPSE: { parameterRef: 'magicengine-elapse' },
    GOMEMLIMIT: { parameterRef: 'gomemlimit' },
    GOMAXPROCS: { parameterRef: 'gomaxprocs' },
    GOGC: { parameterRef: 'gogc' },
    BG_TASK_QUEUE_SIZE: { parameterRef: 'bg-task-queue-size' },
    HUB_EVENT_QUEUE_SIZE: { parameterRef: 'hub-event-queue-size' },
    TZ: { parameterRef: 'tz' },
  };
  if (spec.includeTraceSQL) {
    parameters['trace-sql'] = {
      type: 'boolean',
      label: '启用 SQL 调试日志',
      required: false,
      default: 'false',
    };
    observabilityFields.push('trace-sql');
    environment.TRACE_SQL = { parameterRef: 'trace-sql' };
  }
  const nativeRuntime = {
    apiVersion: 'magic.native-runtime/v1',
    applicationRef: { uuid: spec.applicationUuid, name: spec.applicationName },
    parameters,
    install: {
      sections: [
        {
          id: 'resources',
          title: '运行资源与 GC 调优',
          fields: ['gomemlimit', 'gomaxprocs', 'gogc', 'bg-task-queue-size', 'hub-event-queue-size'],
        },
        {
          id: 'observability',
          title: '运行诊断与时区',
          fields: observabilityFields,
        },
      ],
    },
    components: [
      {
        key: spec.componentKey,
        image: {
          apiVersion: 'magic.image/v1',
          reference: spec.imageReference,
          tag: imageTag,
          digest: imageDigest,
        },
        user: '65532:65532',
        restart: 'unless-stopped',
        stopGracePeriodSeconds: 60,
        readOnly: true,
        tmpfs: ['/tmp:rw,noexec,nosuid,size=64m'],
        capDrop: ['ALL'],
        ports: [{ key: 'http', port: 8080, protocol: 'http' }],
        readiness: {
          type: 'http',
          portRef: 'http',
          path: '/health/ready',
          timeoutSeconds: 3,
          retries: 20,
        },
        environment,
        mounts: [{ volumeRef: 'data', target: '/var/app/data' }],
      },
    ],
    volumes: [
      {
        key: 'data',
        backend: 'localDirectory',
        scope: 'component',
        consumers: [spec.componentKey],
        accessMode: 'singleWriter',
        retainOnUninstall: true,
      },
    ],
    runtimeProvider: {
      kind: spec.providerKind,
      componentRef: spec.componentKey,
      portRef: 'http',
      startupContract: 'magic.runtime-startup/v1',
    },
  };
  const orchestration = {
    apiVersion: 'magic.deployment-orchestration/v1',
    applicationRef: { uuid: spec.applicationUuid, name: spec.applicationName },
    ingresses: [],
    services: [],
  };
  if (spec.gatewayIdentity) {
    nativeRuntime.identityBindings = [
      {
        key: 'gateway-control',
        runtimeBinding: 'controlClient',
        credentialRef: 'gateway-control',
        consumers: [spec.componentKey],
      },
    ];
    orchestration.authorization = {
      namespaceKey: 'target',
      namespaceDescription: 'Native application workload identities',
      namespaceStatus: 'enabled',
      accounts: [],
      roles: [
        {
          key: 'gateway-control',
          name: 'Gateway service governance',
          group: 'runtime',
          description: 'Service subscription lookup and resource token status checks',
          privilegeSource: { kind: 'scopeRefs', refs: [...GATEWAY_CONTROL_SCOPES] },
          scene: 'operations',
          namespaceMode: 'namespace',
          subjectKinds: ['service'],
          humanAssignable: false,
        },
      ],
      profiles: [],
      identities: [
        {
          key: 'gateway-control',
          kind: 'service',
          namespaceRef: 'target',
          runtimeBinding: 'controlClient',
          credentialRef: 'gateway-control',
          audiences: ['api://management'],
          scopeRefs: [...GATEWAY_CONTROL_SCOPES],
          roleRefs: ['gateway-control'],
          endpointRoleRefs: ['gateway-control'],
        },
      ],
      runtimeSecurityBindings: [],
    };
  }
  const appManifest = {
    apiVersion: 'magic.application/v1',
    applicationRef: { uuid: spec.applicationUuid, name: spec.applicationName },
    releaseRef: { application: spec.applicationName, version: releaseVersion },
    runtime: {
      application: {
        pkgPrefix: spec.applicationName,
        icon: 'assets/icon.png',
        catalog: 'business',
        description: spec.description,
        storageRequired: false,
      },
      listeners: [],
      directories: {
        config: '/var/app/config',
        data: '/var/app/data',
        log: '/var/app/log',
        temp: '/var/app/temp',
      },
    },
  };
  const payload = JSON.stringify({
    applicationRef: { uuid: spec.applicationUuid, name: spec.applicationName },
    releaseVersion,
    imageReference: spec.imageReference,
    imageTag,
    imageDigest,
    appManifest,
    nativeRuntime,
    orchestration,
  });
  const py = `
import base64, hashlib, io, json, struct, sys, zipfile, zlib

spec = json.loads(sys.stdin.read())
def dump(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\\n").encode("utf-8")
def png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
def make_png():
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    raw = b"\\x00\\x20\\x80\\xff\\xff"
    return b"\\x89PNG\\r\\n\\x1a\\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IDAT", zlib.compress(raw)) + png_chunk(b"IEND", b"")

icon_bytes = make_png()
catalog_bytes = dump({"apiVersion": "magic.authorization-catalog/v1", "entries": []})
# magicRunner checks authorizationCatalogDigest as raw 64-hex (no "sha256:" prefix).
catalog_hex = hashlib.sha256(catalog_bytes).hexdigest()
files = {
    "assets/icon.png": icon_bytes,
    "deployment/app.json": dump(spec["appManifest"]),
    "deployment/native-runtime.json": dump(spec["nativeRuntime"]),
    "orchestration.json": dump(spec["orchestration"]),
    "package.json": dump({
        "icon": {
            "path": "assets/icon.png",
            "mediaType": "image/png",
            "digest": "sha256:" + hashlib.sha256(icon_bytes).hexdigest(),
        },
        "apiVersion": "magic.deployment-package/v1",
        "applicationRef": spec["applicationRef"],
        "releaseVersion": spec["releaseVersion"],
    }),
    "release/authorization-catalog.json": catalog_bytes,
    "release/image.json": dump({
        "apiVersion": "magic.image/v1",
        "reference": spec["imageReference"],
        "tag": spec["imageTag"],
        "digest": spec["imageDigest"],
    }),
    "release/release.json": dump({
        "apiVersion": "magic.release/v1",
        "applicationRef": spec["applicationRef"],
        "version": spec["releaseVersion"],
        "imageDigest": spec["imageDigest"],
        "authorizationCatalogDigest": catalog_hex,
    }),
}
checksum_files = [
    {"path": p, "digest": "sha256:" + hashlib.sha256(files[p]).hexdigest(), "size": len(files[p])}
    for p in sorted(files)
]
files["checksums.json"] = dump({"apiVersion": "magic.checksums/v1", "files": checksum_files})
buf = io.BytesIO()
with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(files):
        zi = zipfile.ZipInfo(filename=p, date_time=(1980, 1, 1, 0, 0, 0))
        zi.create_system = 3
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = 0o100600 << 16
        zf.writestr(zi, files[p])
sys.stdout.write(base64.b64encode(buf.getvalue()).decode("ascii"))
`;
  const encoded = execFileSync('python3', ['-B', '-c', py], {
    input: payload,
    encoding: 'utf8',
    maxBuffer: 4 * 1024 * 1024,
  });
  const bytes = Buffer.from(encoded, 'base64');
  return {
    kind,
    applicationUuid: spec.applicationUuid,
    applicationName: spec.applicationName,
    releaseVersion,
    imageTag,
    imageDigest,
    providerKind: spec.providerKind,
    componentKey: spec.componentKey,
    bytes,
    digest: sha256(bytes),
    fileName: `${spec.applicationName}-${releaseVersion.replace(/[^0-9A-Za-z_-]/g, '_')}-bundle.zip`,
  };
}

const read = (h, route) => h.ok(h.admin, 'GET', route).then(x => x.value);
async function snapshot(h) {
  const result = {};
  for (const route of [packages, requests, operations, installations]) result[route] = [...await h.directory(h.admin, route)].sort((a, b) => a.id - b.id);
  result.foreignPackages = [...await h.directory(h.tenantAdmin, packages)].sort((a, b) => a.id - b.id);
  result.foreignRequests = [...await h.directory(h.tenantAdmin, requests)].sort((a, b) => a.id - b.id);
  return result;
}
function original(h, r) {
  if (r.origin !== h.admin.origin || !same(r.actorIdentity, h.admin.identity) || r.commands.some(c => c.outcome === 'unknown')) throw new h.Blocked('Original native provider command unresolved or actor changed; no replay or guessed cleanup');
}
async function command(h, r, actor, method, route, body) {
  original(h, r);
  const c = { method, route, body, actorIdentity: structuredClone(actor.identity), origin: actor.origin, outcome: 'unknown' };
  r.commands.push(c); h.persist();
  c.response = await h.api(actor, method, route, body); h.persist(); return c;
}
async function reject(h, r, actor, method, route, body, message) {
  const before = await snapshot(h), c = await command(h, r, actor, method, route, body), after = await snapshot(h);
  const session = (await h.ok(actor, 'GET', '/api/v1/web/session/')).value;
  const authenticated = session.account?.account === actor.identity.account && session.homeNamespace === actor.identity.namespace && session.activeNamespace === actor.identity.namespace;
  if (policyDenied(c.response, message) && same(before, after) && authenticated) { c.outcome = 'rejected-and-unchanged'; h.persist(); }
  h.check('Native provider command reaches exact namespace/governance owner fence with all package and delivery directories unchanged', c.outcome === 'rejected-and-unchanged', c.response);
}
async function rejectSchema(h, r, actor, method, route, body, fieldName) {
  const before = await snapshot(h), c = await command(h, r, actor, method, route, body), after = await snapshot(h);
  const session = (await h.ok(actor, 'GET', '/api/v1/web/session/')).value;
  const authenticated = session.account?.account === actor.identity.account && session.homeNamespace === actor.identity.namespace && session.activeNamespace === actor.identity.namespace;
  if (schemaRejected(c.response, fieldName) && same(before, after) && authenticated) { c.outcome = 'rejected-and-unchanged'; h.persist(); }
  h.check(`Online authoring rejects forbidden field "${fieldName}" via strict schema decoding with all directories unchanged`, c.outcome === 'rejected-and-unchanged', c.response);
}
async function rejectImport(h, r, actor, built, message) {
  original(h, r);
  const entry = {
    outcome: 'unknown',
    name: built.fileName,
    digest: built.digest,
    size: built.bytes.length,
    actorIdentity: structuredClone(actor.identity),
    origin: actor.origin,
    upload: { outcome: 'unknown' },
  };
  (r.imports ||= []).push(entry); h.persist();
  entry.upload.response = await deploymentPackageUpload(actor, { name: built.fileName, bytes: built.bytes }, h.observe); h.persist();
  const ack = entry.upload.response, value = ack.data?.value;
  h.check('File acknowledges portable provider ZIP upload reference before importer policy check', h.good(ack) &&
    /^[A-Za-z0-9_-]{43}$/.test(value?.uploadRef || '') && value.digest === built.digest && value.purpose === 'application-deployment-package', ack);
  entry.upload.outcome = 'confirmed';
  entry.command = { method: 'POST', route: packages + 'imports/', body: { uploadRef: value.uploadRef }, outcome: 'unknown' }; h.persist();
  const before = await snapshot(h);
  entry.command.response = await h.api(actor, 'POST', entry.command.route, entry.command.body); h.persist();
  const after = await snapshot(h);
  const session = (await h.ok(actor, 'GET', '/api/v1/web/session/')).value;
  const authenticated = session.account?.account === actor.identity.account && session.homeNamespace === actor.identity.namespace && session.activeNamespace === actor.identity.namespace;
  if (policyDenied(entry.command.response, message) && same(before, after) && authenticated) {
    entry.command.outcome = 'rejected-and-unchanged';
    entry.outcome = 'confirmed';
    h.persist();
  }
  h.check('Portable provider import reaches exact namespace/governance owner fence with all package and delivery directories unchanged',
    entry.command.outcome === 'rejected-and-unchanged', entry.command.response);
}
async function cleanup(h, r) {
  if (r.scenarioCommands?.some(c => c.outcome === 'unknown')) throw new h.Blocked('Original provider scenario command unresolved; retain its original journal');
  if (r.imports?.some(c => c.outcome !== 'confirmed')) throw new h.Blocked('Original native upload/import unresolved; retain exact package and File intent without replay');
  await reconcileBuild(h, r);
  original(h, r);
  if (!r.package) {
    if (r.commands.some(c => c.outcome !== 'rejected-and-unchanged')) throw new h.Blocked('Provider probe without a package lacks complete policy-only disposition');
    r.phase = 'deleted'; h.persist(); return { proof: 'All actual provider mutations have exact owner policy or schema refusals and independently unchanged directories; no package registered.' };
  }
  require('./scenario_commands.cjs').guard(h, r);
  if (!r.packageAcknowledged || r.preexistingIds.includes(r.package.id) || r.package.applicationUuid !== r.applicationUuid) throw new h.Blocked('Native package ownership not independently established');
  const route = packages + r.package.id, current = await read(h, route);
  if (!same(current, r.package)) throw new h.Blocked('Original provider package changed; no guessed deletion');
  const preview = (await h.ok(h.admin, 'GET', route + '/cleanup-preview')).value;
  h.check('Original imported provider package has independently allowed reference cleanup', preview.allowed === true && preview.packageId === r.package.id && preview.sourceDigest === r.package.packageDigest, preview);
  const c = await command(h, r, h.admin, 'DELETE', route);
  h.check('Original imported package deletion acknowledged', h.good(c.response), c.response);
  const absent = await h.api(h.admin, 'GET', route);
  h.check('Independent exact owner and complete directory confirm imported provider package absence', [200, 404].includes(absent.status) && absent.data?.error?.code === 2 && absent.data.value == null && !(await h.directory(h.admin, packages)).some(v => v.id === r.package.id), absent);
  c.outcome = 'confirmed'; r.phase = 'deleted'; h.persist();
  return { proof: 'Original imported provider package formally removed after allowed cleanup; exact owner absence and complete directory. File release is acknowledged by Panel, no independent physical-byte absence claim.' };
}
// A successful build response is an original command receipt, even if a later
// tool assertion failed. Confirm that exact receipt; never rebuild as recovery.
async function reconcileBuild(h, r) {
  const pending = r.commands.filter(c => c.outcome === 'unknown');
  if (!pending.length || !r.package) return;
  if (pending.length !== 1 || r.origin !== h.admin.origin || !same(r.actorIdentity, h.admin.identity)) throw new h.Blocked('Original package build actor or pending command ambiguous');
  const c = pending[0], p = r.package;
  if (c.method !== 'POST' || c.route !== packages + 'builds/' || !h.good(c.response) || !same(c.response.data?.value, p) ||
      !same(c.actorIdentity, r.actorIdentity) || c.origin !== r.origin || !Number.isSafeInteger(p.id) || p.id <= 0 ||
      !Array.isArray(r.preexistingIds) || r.preexistingIds.includes(p.id) || p.applicationUuid !== r.applicationUuid ||
      c.body?.applicationUuid !== r.applicationUuid || p.packageDigest !== c.body.expectedBuildDigest ||
      p.releaseVersion !== c.body.releaseVersion || p.applicationName !== c.body.applicationName) throw new h.Blocked('Original build lacks exact acknowledged new-package binding; no replay');
  const session = (await h.ok(h.admin, 'GET', '/api/v1/web/session/')).value;
  h.check('Original build receipt has exact current original actor provenance and independently identical package',
    session.account.account === r.actorIdentity.account && session.homeNamespace === r.actorIdentity.namespace &&
    p.uploadedBy?.namespace === session.homeNamespace && p.uploadedBy.accountId === session.account.id &&
    same(await read(h, packages + p.id), p));
  c.outcome = 'confirmed'; r.packageAcknowledged = true;
  c.disposition = { proof: 'Exact original successful build receipt, original pre-command directory and actor provenance independently confirmed. No build replay.' }; h.persist();
}
// A successful import response is an original command receipt. Confirm exact
// package ownership and provenance without replaying upload or import.
async function reconcileImport(h, r) {
  const pending = (r.imports || []).filter(c => c.outcome === 'unknown');
  if (!pending.length || !r.package) return;
  if (pending.length !== 1 || r.origin !== h.admin.origin || !same(r.actorIdentity, h.admin.identity)) throw new h.Blocked('Original package import actor or pending command ambiguous');
  const c = pending[0], p = r.package;
  if (!c.command || c.command.method !== 'POST' || c.command.route !== packages + 'imports/' || !h.good(c.command.response) ||
      !same(c.command.response.data?.value, p) || !same(c.actorIdentity, r.actorIdentity) || c.origin !== r.origin ||
      !Number.isSafeInteger(p.id) || p.id <= 0 || !Array.isArray(r.preexistingIds) || r.preexistingIds.includes(p.id) ||
      p.applicationUuid !== r.applicationUuid || p.applicationName !== r.applicationName ||
      p.releaseVersion !== r.releaseVersion || p.packageDigest !== c.digest) throw new h.Blocked('Original import lacks exact acknowledged new-package binding; no replay');
  const session = (await h.ok(h.admin, 'GET', '/api/v1/web/session/')).value;
  h.check('Original import receipt has exact current original actor provenance and independently identical package',
    session.account.account === r.actorIdentity.account && session.homeNamespace === r.actorIdentity.namespace &&
    p.uploadedBy?.namespace === session.homeNamespace && p.uploadedBy.accountId === session.account.id &&
    same(await read(h, packages + p.id), p));
  c.command.outcome = 'confirmed';
  c.outcome = 'confirmed';
  r.packageAcknowledged = true;
  c.disposition = { proof: 'Exact original successful import receipt, original pre-command directory and actor provenance independently confirmed. No import replay.' };
  h.persist();
}
async function importProviderPackage(h, kind, options = {}) {
  const built = buildProviderArchive(kind, options);
  const before = await h.directory(h.admin, packages);
  const r = {
    kind: 'native-provider-probe',
    phase: 'intent',
    origin: h.admin.origin,
    actorIdentity: structuredClone(h.admin.identity),
    applicationUuid: built.applicationUuid,
    applicationName: built.applicationName,
    releaseVersion: built.releaseVersion,
    commands: [],
    imports: [],
    preexistingIds: before.map(v => v.id),
  };
  h.state.resources.push(r); h.persist();
  const entry = {
    outcome: 'unknown',
    name: built.fileName,
    digest: built.digest,
    size: built.bytes.length,
    actorIdentity: structuredClone(h.admin.identity),
    origin: h.admin.origin,
    upload: { outcome: 'unknown' },
  };
  r.imports.push(entry); h.persist();
  entry.upload.response = await deploymentPackageUpload(h.admin, { name: built.fileName, bytes: built.bytes }, h.observe); h.persist();
  const ack = entry.upload.response, value = ack.data?.value;
  h.check('File acknowledges exact portable provider ZIP upload reference before importer dispatch', h.good(ack) &&
    /^[A-Za-z0-9_-]{43}$/.test(value?.uploadRef || '') && value.name === built.fileName && value.digest === built.digest &&
    value.size === built.bytes.length && value.purpose === 'application-deployment-package' && value.expiresAt > Date.now(), ack);
  entry.upload.outcome = 'confirmed';
  entry.command = { method: 'POST', route: packages + 'imports/', body: { uploadRef: value.uploadRef }, outcome: 'unknown' }; h.persist();
  entry.command.response = await h.api(h.admin, 'POST', entry.command.route, entry.command.body);
  r.package = entry.command.response.data?.value; h.persist();
  await reconcileImport(h, r);
  h.check('Imported provider package is the exact new independently confirmed immutable owner resource',
    r.packageAcknowledged === true && entry.outcome === 'confirmed' && r.package?.packageDigest === built.digest);
  r.phase = 'created'; h.persist();
  const downloaded = await packageContent(h.admin, packages + r.package.id + '/content', h.observe);
  h.check('Imported provider package download preserves exact portable ZIP bytes',
    downloaded.status === 200 && Buffer.isBuffer(downloaded.data.bytes) && downloaded.data.bytes.equals(built.bytes));
  return { r, built };
}
async function publisher(h) {
  const base = '/cas/namespaces/panel/', keys = ['management-application-publisher', 'management-namespace-application-operator'], keyPrefix = h.state.prefix + '-native-' + crypto.randomBytes(3).toString('hex');
  const roles = await h.directory(h.admin, base + 'roles/');
  h.check('Current owner catalog contains both human author/requester roles', keys.every(key => roles.some(v => v.key === key && v.module === '/modules/kernel/runner' && v.humanAssignable && v.status === 2)));
  const template = await h.create(base + 'role-templates/', { key: keyPrefix, name: '仅应用发布及申请', scene: 'management', subjectType: 'account',
    roleRefs: keys.map(key => ({ module: '/modules/kernel/runner', key })), applicationAccess: [], status: 2 }, 'role-template');
  const account = await h.create(base + 'accounts/', { account: keyPrefix, displayName: '普通原生作者', password: h.state.password,
    status: 2, roleTemplateKeys: [...PORTAL_BASIC_KEYS, template.key] }, 'account');
  const actor = await h.login(account.account, h.state.password, 'panel', h.state.password + 'N');
  const current = await read(h, base + 'accounts/' + account.id);
  h.check('Independent CAS confirms original default-space author has publisher/requester roles and no operations role', actor.identity.namespace === 'panel' && actor.identity.account === account.account &&
    keys.every(key => current.effectiveRoles?.some(v => v.module === '/modules/kernel/runner' && v.key === key)) && current.effectiveRoles.every(v => !v.key.startsWith('operations-')));
  return actor;
}
async function restricted(h) {
  const f = await fixture(h), actor = await publisher(h), beforePeers = [];
  for (const v of f.installations) beforePeers.push(await read(h, installations + v.id));
  let r = { kind: 'native-provider-probe', phase: 'created', origin: h.admin.origin, actorIdentity: structuredClone(h.admin.identity), commands: [], imports: [], applicationUuid: crypto.randomBytes(16).toString('hex') };
  h.state.resources.push(r); h.persist();
  try {
    const ordinary = { applicationUuid: crypto.randomBytes(16).toString('hex'), applicationName: h.state.prefix + '-ordinary-native', releaseVersion: '1.0.0',
      contract: { apiVersion: 'magic.native-orchestration/v1', components: { api: { image: 'postgres:17.7-alpine3.22' } } } };
    for (const principal of [actor, h.tenantAdmin]) {
      const value = (await h.ok(principal, 'POST', packages + 'builds/preview', ordinary)).value;
      h.check('Ordinary native author reaches positive real component preflight without operations privilege', value.applicationUuid === ordinary.applicationUuid && value.components?.length === 1 && /^sha256:[a-f0-9]{64}$/.test(value.buildDigest));
    }
    for (const kind of ['magicBase', 'magicGateway']) {
      const spec = PROVIDER_SPECS[kind];
      const builtinBody = { builtinKind: kind, applicationUuid: spec.applicationUuid, releaseVersion: '1.0.0' };
      const providerBody = {
        applicationUuid: crypto.randomBytes(16).toString('hex'),
        applicationName: h.state.prefix + '-forbidden-provider',
        releaseVersion: '1.0.0',
        contract: {
          apiVersion: 'magic.native-orchestration/v1',
          runtimeProvider: {
            kind: spec.providerKind,
            componentRef: spec.componentKey,
            portRef: 'http',
            startupContract: 'magic.runtime-startup/v1',
          },
          components: { [spec.componentKey]: { image: 'postgres:17.7-alpine3.22' } },
        },
      };
      for (const principal of [h.admin, actor, h.tenantAdmin]) {
        await rejectSchema(h, r, principal, 'POST', packages + 'builds/preview', builtinBody, 'builtinKind');
        await rejectSchema(h, r, principal, 'POST', packages + 'builds/', { ...builtinBody, expectedBuildDigest: 'sha256:' + '0'.repeat(64) }, 'builtinKind');
        await rejectSchema(h, r, principal, 'POST', packages + 'builds/preview', providerBody, 'runtimeProvider');
        await rejectSchema(h, r, principal, 'POST', packages + 'builds/', { ...providerBody, expectedBuildDigest: 'sha256:' + '0'.repeat(64) }, 'runtimeProvider');
      }
    }
    await cleanup(h, r);
    for (const kind of ['magicBase', 'magicGateway']) {
      const built = buildProviderArchive(kind);
      r = { kind: 'native-provider-probe', phase: 'created', origin: h.admin.origin, actorIdentity: structuredClone(h.admin.identity), commands: [], imports: [], applicationUuid: built.applicationUuid };
      h.state.resources.push(r); h.persist();
      await rejectImport(h, r, actor, built, '运行提供方包要求系统运维或部署治理权限');
      await rejectImport(h, r, h.tenantAdmin, built, '运行提供方包仅允许在 default namespace 管理');
      await cleanup(h, r);

      const imported = await importProviderPackage(h, kind);
      r = imported.r;
      const route = packages + r.package.id, message = '运行提供方包要求系统运维或部署治理权限';
      for (const suffix of ['', '/content', '/cleanup-preview']) await reject(h, r, actor, 'GET', route + suffix, undefined, message);
      await reject(h, r, actor, 'DELETE', route, undefined, message);
      await reject(h, r, actor, 'POST', requests, { sourceKind: 'deployment-package', packageId: r.package.id, expectedDigest: r.package.packageDigest,
        instanceKey: h.state.prefix + '-forbidden-provider', instanceName: '不得安装按需提供方', runtimeNamespaces: ['panel'], reason: 'Verify native provider request governance fence' }, message);
      const after = await packageContent(h.admin, route + '/content', h.observe);
      h.check('Every forbidden provider operation preserves exact original ZIP bytes and package', after.status === 200 && Buffer.isBuffer(after.data.bytes) && after.data.bytes.equals(imported.built.bytes) && same(await read(h, route), r.package));
      await cleanup(h, r);
    }
    for (const [i, v] of f.installations.entries()) h.check('Provider negative probes preserve unrelated original installed instance', same(await read(h, installations + v.id), beforePeers[i]));
  } finally { if (r.phase !== 'deleted') await cleanup(h, r); }
}
async function admission(h) {
  const f = await fixture(h), r = { kind: 'native-provider-probe', phase: 'created', origin: h.admin.origin, actorIdentity: structuredClone(h.admin.identity), commands: [] };
  h.state.resources.push(r); h.persist();
  try {
    const session = (await h.ok(h.tenantAdmin, 'GET', '/api/v1/web/session/')).value;
    h.check('Original tenant requester starts inside its exact own tenant, outside the requested platform target', session.homeNamespace === h.tenantAdmin.identity.namespace && session.activeNamespace === session.homeNamespace && session.homeNamespace !== 'panel');
    await reject(h, r, h.tenantAdmin, 'PUT', '/api/v1/web/session/namespace', { namespace: 'panel' }, 'target namespace is outside the session management scope');
    const afterSession = (await h.ok(h.tenantAdmin, 'GET', '/api/v1/web/session/')).value;
    h.check('Unauthorized target selection preserves original account, home/active namespace and context version', afterSession.account.id === session.account.id && afterSession.homeNamespace === session.homeNamespace && afterSession.activeNamespace === session.activeNamespace && afterSession.contextVersion === session.contextVersion);
    const before = await snapshot(h), wrongDigest = 'sha256:' + (f.package.artifactDigest === 'sha256:' + '0'.repeat(64) ? '1' : '0').repeat(64);
    const c = await command(h, r, h.admin, 'POST', requests, { sourceKind: 'model-package', packageId: f.package.id, expectedDigest: wrongDigest,
      instanceKey: h.state.prefix + '-invalid-binding', instanceName: '不可替换原制品摘要', storageProvisioning: { mode: 'allocate' }, reason: 'Verify exact immutable installation package binding' });
    if ([200, 400, 409].includes(c.response.status) && c.response.data?.error?.code === 19 && c.response.data.error.message === 'model installation package binding is invalid' && c.response.data.value == null && same(await snapshot(h), before)) { c.outcome = 'rejected-and-unchanged'; h.persist(); }
    h.check('Altered installation digest reaches exact owner binding fence without any request, operation or installation', c.outcome === 'rejected-and-unchanged', c.response);
    h.check('Wrong digest preserves immutable original model package', same(await read(h, '/panel/application/model-packages/' + f.package.id), f.package));
  } finally { await cleanup(h, r); }
  await restricted(h);
}
restricted.transport = 'owner-api'; restricted.actors = ['tenantAdmin'];
admission.transport = 'owner-api'; admission.actors = ['tenantAdmin'];
module.exports = {
  handlers: { 'F025-002': restricted, 'F027-002': admission },
  policyDenied,
  schemaRejected,
  buildProviderArchive,
  importProviderPackage,
  original,
  cleanup,
  reconcileBuild,
  reconcileImport,
  publisher,
};
