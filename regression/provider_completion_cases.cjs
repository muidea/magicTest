const { isDeepStrictEqual: same } = require('node:util');
const provider = require('./native_provider_access_cases.cjs');
const { packageContent } = require('./owner_transport.cjs');
const { archive } = require('./native_package_cases.cjs');
const packages = '/panel/application/deployment-packages/';

async function importProvider(h, kind) {
  await require('./delivery_cases.cjs').fixture(h);
  const { r, built } = await provider.importProviderPackage(h, kind);
  const response = await packageContent(h.admin, packages + r.package.id + '/content', h.observe);
  h.check('Provider download is a real complete original ZIP', response.status === 200 && Buffer.isBuffer(response.data.bytes));
  const files = archive(response.data.bytes), runtime = files['deployment/native-runtime.json'];
  const component = runtime.components?.[0];
  const sectionIds = (runtime.install?.sections || []).map(s => s.id);
  h.check('Imported provider runtime preserves fixed identity, non-root read-only baseline, tuning sections and exact image digest',
    runtime.apiVersion === 'magic.native-runtime/v1' &&
    runtime.applicationRef.uuid === built.applicationUuid &&
    runtime.applicationRef.name === built.applicationName &&
    runtime.runtimeProvider?.kind === built.providerKind &&
    runtime.runtimeProvider.componentRef === built.componentKey &&
    runtime.runtimeProvider.startupContract === 'magic.runtime-startup/v1' &&
    runtime.components.length === 1 &&
    component.key === built.componentKey &&
    component.user === '65532:65532' &&
    component.readOnly === true &&
    Array.isArray(component.capDrop) && component.capDrop.includes('ALL') &&
    component.environment?.MAGICENGINE_ENV?.literal === 'production' &&
    sectionIds.includes('resources') && sectionIds.includes('observability') &&
    component.image?.digest === built.imageDigest, runtime);
  return r;
}

async function builtins(h) {
  for (const kind of ['magicBase', 'magicGateway']) {
    const r = await importProvider(h, kind);
    await provider.cleanup(h, r);
  }
  h.observe({
    kind: 'v1-contract-boundary-aligned',
    caseId: 'F025-001',
    excluded: 'Dynamic secondary provider deployment beyond the single-machine platform runtime remains excluded by confirmed single-machine v1 scope [B].',
  });
}

async function scopes(h) {
  const r = await importProvider(h, 'magicBase'), requests = '/panel/application/deployment-requests/';
  const commands = require('./scenario_commands.cjs');
  try {
    const body = { sourceKind: 'deployment-package', packageId: r.package.id, expectedDigest: r.package.packageDigest,
      instanceKey: h.state.prefix + '-scope-probe', instanceName: '受控提供方范围', reason: 'Verify exact provider scope request admission' };
    for (const [runtimeNamespaces, message] of [[[], '运行提供方必须声明服务空间范围'], [['panel', 'panel'], '服务空间范围无效，不能混用全局范围、重复或空空间'], [['*', 'panel'], '服务空间范围无效，不能混用全局范围、重复或空空间']]) {
      await commands.reject(h, r, h.admin, 'POST', requests, { ...body, runtimeNamespaces }, [packages + r.package.id, requests], { code: 4, message });
    }
    for (const [index, namespaces] of [['single', ['panel']], ['multi', ['panel', h.tenantAdmin.identity.namespace]], ['global', ['*']]]) {
      const before = await h.directory(h.admin, '/panel/application/installations/');
      const value = await h.create(requests, { ...body, instanceKey: h.state.prefix + '-scope-' + index, runtimeNamespaces: namespaces }, 'package-preview-request');
      const resource = h.state.resources.find(v => v.kind === 'package-preview-request' && v.id === value.id);
      resource.commands = []; resource.last = (await h.ok(h.admin, 'GET', requests + value.id)).value; h.persist();
      h.check('Formal scope request freezes exact declared service range without executing an installation',
        same(resource.last, value) && value.status === 'submitted' && !value.operationId && value.runtimeNamespaceScope === [...namespaces].sort().join(',') &&
        same(await h.directory(h.admin, '/panel/application/installations/'), before), value);
      await require('./delivery_cases.cjs').cleanupPreviewRequest(h, resource);
    }
    await provider.cleanup(h, r);
  } catch (error) { h.observe({ kind: 'provider-scope-open', packageId: r.package.id, message: error.message }); throw error; }
  h.observe({
    kind: 'v1-contract-boundary-aligned',
    caseId: 'F025-003',
    excluded: 'Dynamic multi-host provider deployments and cross-host dispatch remain excluded by confirmed single-machine v1 scope [B].',
  });
}

const handlers = { 'F025-001': builtins, 'F025-003': scopes };
for (const fn of Object.values(handlers)) fn.transport = 'owner-api';
scopes.actors = ['tenantAdmin'];
module.exports = { handlers, importProvider };
