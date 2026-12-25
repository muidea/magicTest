const { test } = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');
const {
  policyDenied,
  schemaRejected,
  buildProviderArchive,
  cleanup,
  reconcileBuild,
  reconcileImport,
} = require('./native_provider_access_cases.cjs');

function inspectZip(bytes) {
  return JSON.parse(execFileSync('python3', ['-B', '-c', `
import base64, hashlib, io, json, sys, zipfile
z = zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read()))
assert z.testzip() is None
names = sorted(z.namelist())
out = {"names": names, "files": {}, "iconHex": ""}
for n in names:
    raw = z.read(n)
    if n.endswith(".json"):
        out["files"][n] = json.loads(raw)
    elif n == "assets/icon.png":
        out["iconHex"] = raw[:8].hex()
        out["iconDigest"] = "sha256:" + hashlib.sha256(raw).hexdigest()
        out["catalogRawHex"] = hashlib.sha256(z.read("release/authorization-catalog.json")).hexdigest()
checksums = out["files"]["checksums.json"]["files"]
for item in checksums:
    raw = z.read(item["path"])
    assert item["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest(), item["path"]
    assert item["size"] == len(raw), item["path"]
assert len(checksums) == len(names) - 1
print(json.dumps(out))
`], { input: bytes, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 }));
}

function fixture() {
  let reads = 0, writes = 0;
  const h = {
    admin: { identity: { account: 'original', namespace: 'panel' }, origin: 'https://panel.test' },
    Blocked: Error,
    persist() {},
    good: r => r.status === 200 && !r.data.error,
    check(label, condition) { assert.ok(condition, label); },
    async ok() { reads++; return { value: {} }; },
    async api() { writes++; return {}; },
  };
  const r = { phase: 'created', commands: [], actorIdentity: structuredClone(h.admin.identity), origin: h.admin.origin };
  return { h, r, reads: () => reads, writes: () => writes };
}

test('acknowledged ordinary build recovery confirms original receipt and provenance without replay; ambiguous identities stay open', async () => {
  const f = fixture(), digest = 'sha256:' + 'a'.repeat(64);
  const p = {
    id: 7, applicationUuid: 'original-app', applicationName: 'ordinary-app', releaseVersion: '1.0.0', packageDigest: digest,
    uploadedBy: { namespace: 'panel', accountId: 9 },
  };
  Object.assign(f.r, {
    applicationUuid: 'original-app',
    package: p,
    preexistingIds: [],
    commands: [{
      method: 'POST',
      route: '/panel/application/deployment-packages/builds/',
      body: { applicationName: 'ordinary-app', applicationUuid: 'original-app', releaseVersion: '1.0.0', expectedBuildDigest: digest },
      actorIdentity: structuredClone(f.r.actorIdentity),
      origin: f.r.origin,
      outcome: 'unknown',
      response: { status: 200, data: { error: null, value: structuredClone(p) } },
    }],
  });
  f.h.ok = async (_actor, _method, route) => ({
    value: route === '/api/v1/web/session/' ? { account: { id: 9, account: 'original' }, homeNamespace: 'panel' } : p,
  });
  for (const mutate of [
    x => x.preexistingIds.push(7),
    x => x.commands[0].body.expectedBuildDigest = 'other',
    x => x.commands[0].body.applicationName = 'other-app',
    x => x.commands[0].response.data.value.id = 8,
    x => x.commands[0].actorIdentity.account = 'other',
  ]) {
    const r = structuredClone(f.r);
    mutate(r);
    await assert.rejects(reconcileBuild(f.h, r));
    assert.equal(r.commands[0].outcome, 'unknown');
  }
  await reconcileBuild(f.h, f.r);
  assert.equal(f.r.commands[0].outcome, 'confirmed');
  assert.equal(f.r.packageAcknowledged, true);
  assert.equal(f.writes(), 0);
});

test('acknowledged portable import recovery confirms exact package identity and provenance without replay', async () => {
  const f = fixture(), digest = 'sha256:' + 'b'.repeat(64);
  const p = {
    id: 11, applicationUuid: 'a4f1c8e2d7b349068e5a2c1d9f0b7314', applicationName: 'magicBase', releaseVersion: '1.0.0',
    packageDigest: digest, uploadedBy: { namespace: 'panel', accountId: 9 },
  };
  Object.assign(f.r, {
    applicationUuid: p.applicationUuid,
    applicationName: p.applicationName,
    releaseVersion: p.releaseVersion,
    package: p,
    preexistingIds: [],
    imports: [{
      outcome: 'unknown',
      digest,
      actorIdentity: structuredClone(f.r.actorIdentity),
      origin: f.r.origin,
      command: {
        method: 'POST',
        route: '/panel/application/deployment-packages/imports/',
        body: { uploadRef: 'ref' },
        outcome: 'unknown',
        response: { status: 200, data: { error: null, value: structuredClone(p) } },
      },
    }],
  });
  f.h.ok = async (_actor, _method, route) => ({
    value: route === '/api/v1/web/session/' ? { account: { id: 9, account: 'original' }, homeNamespace: 'panel' } : p,
  });
  for (const mutate of [
    x => x.preexistingIds.push(11),
    x => x.imports[0].digest = 'other',
    x => x.imports[0].command.response.data.value.id = 12,
    x => x.imports[0].actorIdentity.account = 'other',
  ]) {
    const r = structuredClone(f.r);
    mutate(r);
    await assert.rejects(reconcileImport(f.h, r));
    assert.equal(r.imports[0].outcome, 'unknown');
  }
  await reconcileImport(f.h, f.r);
  assert.equal(f.r.imports[0].outcome, 'confirmed');
  assert.equal(f.r.imports[0].command.outcome, 'confirmed');
  assert.equal(f.r.packageAcknowledged, true);
  assert.equal(f.writes(), 0);
});

test('buildProviderArchive generates deterministic valid magicBase and magicGateway portable zips', () => {
  const fixedDigest = 'sha256:' + 'c'.repeat(64);
  for (const [kind, uuid, providerKind, componentKey, expectTraceSql, expectAuth] of [
    ['magicBase', 'a4f1c8e2d7b349068e5a2c1d9f0b7314', 'modelExecution', 'base', true, false],
    ['magicGateway', 'c9e3b7a1f4d248659a0e6c3b8d1f5207', 'modelGateway', 'gateway', false, true],
  ]) {
    const first = buildProviderArchive(kind, { releaseVersion: '1.2.3', imageDigest: fixedDigest });
    const second = buildProviderArchive(kind, { releaseVersion: '1.2.3', imageDigest: fixedDigest });
    assert.equal(first.digest, 'sha256:' + crypto.createHash('sha256').update(first.bytes).digest('hex'));
    assert.equal(first.bytes.equals(second.bytes), true);
    assert.equal(first.applicationUuid, uuid);
    assert.equal(first.providerKind, providerKind);
    assert.equal(first.componentKey, componentKey);

    const parsed = inspectZip(first.bytes);
    assert.equal(parsed.iconHex, '89504e470d0a1a0a');
    assert.equal(parsed.files['package.json'].apiVersion, 'magic.deployment-package/v1');
    assert.equal(parsed.files['package.json'].icon.digest, parsed.iconDigest);
    assert.equal(parsed.files['release/release.json'].authorizationCatalogDigest, parsed.catalogRawHex);
    assert.equal(/^[0-9a-f]{64}$/.test(parsed.catalogRawHex), true);

    const runtime = parsed.files['deployment/native-runtime.json'];
    assert.equal(runtime.apiVersion, 'magic.native-runtime/v1');
    assert.equal(runtime.applicationRef.uuid, uuid);
    assert.equal(runtime.runtimeProvider.kind, providerKind);
    assert.equal(runtime.runtimeProvider.componentRef, componentKey);
    assert.equal(runtime.runtimeProvider.startupContract, 'magic.runtime-startup/v1');
    assert.deepEqual(runtime.install.sections.map(s => s.id), ['resources', 'observability']);
    assert.equal(Object.hasOwn(runtime.parameters, 'trace-sql'), expectTraceSql);

    const comp = runtime.components[0];
    assert.equal(comp.user, '65532:65532');
    assert.equal(comp.readOnly, true);
    assert.deepEqual(comp.capDrop, ['ALL']);
    assert.deepEqual(comp.environment.MAGICENGINE_ENV, { literal: 'production' });
    assert.equal(comp.image.digest, fixedDigest);

    const orch = parsed.files['orchestration.json'];
    assert.equal(orch.apiVersion, 'magic.deployment-orchestration/v1');
    assert.deepEqual(orch.ingresses, []);
    assert.deepEqual(orch.services, []);
    if (expectAuth) {
      assert.equal(orch.authorization.namespaceKey, 'target');
      assert.deepEqual(orch.authorization.roles[0].privilegeSource.refs, [
        'cas.accounts.read',
        'cas.endpoints.read',
        'cas.resource-tokens.check',
        'cas.roles.read',
        'cas.subject-authorizations.check',
      ]);
      assert.equal(runtime.identityBindings[0].runtimeBinding, 'controlClient');
    } else {
      assert.equal(Object.hasOwn(orch, 'authorization'), false);
    }
  }
});

test('schemaRejected matches exact strict-decoding unknown field errors only', () => {
  assert.ok(schemaRejected({ status: 400, data: { error: { code: 4, message: 'decode application lifecycle body: json: unknown field "builtinKind"' }, value: null } }, 'builtinKind'));
  assert.ok(schemaRejected({ status: 200, data: { error: { code: 4, message: 'decode application lifecycle body: json: unknown field "runtimeProvider"' }, value: null } }, 'runtimeProvider'));
  for (const response of [
    { status: 400, data: { error: { code: 4, message: 'json: unknown field "other"' }, value: null } },
    { status: 400, data: { error: { code: 5, message: 'json: unknown field "builtinKind"' }, value: null } },
    { status: 400, data: { error: { code: 4, message: 'json: unknown field "builtinKind"' }, value: {} } },
  ]) assert.equal(schemaRejected(response, 'builtinKind'), false);
});

test('provider authorization proof requires the exact owner policy, never a login failure or arbitrary forbidden response', () => {
  const message = '运行提供方包要求系统运维或部署治理权限';
  assert.ok(policyDenied({ status: 403, data: { error: { code: 5, message }, value: null } }, message));
  assert.ok(policyDenied({ status: 401, data: { error: { code: 5, message }, value: null } }, message));
  for (const response of [
    { status: 401, data: { error: { code: 11, message: 'login required' }, value: null } },
    { status: 403, data: { error: { code: 5, message: 'not authorized' }, value: null } },
    { status: 403, data: { error: { code: 11, message }, value: null } },
    { status: 403, data: { error: { code: 5, message }, value: { id: 1 } } },
  ]) assert.equal(policyDenied(response, message), false);
});

test('native provider cleanup never guesses a package or repeats unresolved original commands or imports', async () => {
  for (const mutate of [
    f => f.r.commands.push({ outcome: 'unknown' }),
    f => f.r.imports = [{ outcome: 'unknown' }],
    f => f.r.scenarioCommands = [{ outcome: 'unknown' }],
    f => f.h.admin.identity.account = 'other',
    f => f.r.package = { id: 7 },
    f => { f.r.package = { id: 7, applicationUuid: 'shared' }; f.r.packageAcknowledged = true; f.r.preexistingIds = [7]; },
  ]) {
    const f = fixture();
    mutate(f);
    await assert.rejects(cleanup(f.h, f.r));
    assert.equal(f.writes(), 0);
    assert.equal(f.reads(), 0);
    assert.equal(f.r.phase, 'created');
  }
});

test('completed policy-only probes have no invented package deletion', async () => {
  const f = fixture();
  f.r.commands = [{ outcome: 'rejected-and-unchanged' }];
  f.r.imports = [{ outcome: 'confirmed' }];
  await cleanup(f.h, f.r);
  assert.equal(f.r.phase, 'deleted');
  assert.equal(f.reads(), 0);
  assert.equal(f.writes(), 0);
});
