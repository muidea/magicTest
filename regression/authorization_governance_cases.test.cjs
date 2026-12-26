const { test } = require('node:test');
const assert = require('node:assert/strict');
const { handlers: standardHandlers } = require('./standard_cases.cjs');
const gov = require('./authorization_governance_cases.cjs');
const delivery = require('./delivery_cases.cjs');
const authority = require('./application_authority_cases.cjs');
const profiles = require('./platform_profiles.cjs');

const STRICT_ROLE_TEMPLATE_FIELDS = new Set(gov.ROLE_TEMPLATE_PARAM_KEYS);

function makeSampleTemplates(namespace = 'panel') {
  const usageRef = [{ module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer' }];
  const mgmtRef = [{ module: '/modules/kernel/runner', key: 'management-catalog-admin' }];
  const defaults = gov.DEFAULT_APP_TEMPLATE_KEYS.map((key, idx) => ({
    id: idx + 1,
    key,
    name: key,
    description: 'default editable template',
    namespace,
    kind: 'delegation-template',
    systemManaged: false,
    subjectType: 'account',
    scene: gov.DEFAULT_APP_TEMPLATE_SCENES[key],
    status: 2,
    roleRefs: gov.DEFAULT_APP_TEMPLATE_SCENES[key] === 'management' ? mgmtRef : usageRef,
    applicationAccess: [],
    version: 1,
  }));
  const systemTemplates = profiles.PLATFORM_PROFILE_SPECS.map((spec, idx) => ({
    id: 100 + idx,
    key: spec.key,
    name: spec.key,
    description: 'system profile',
    namespace: '*',
    kind: 'system-profile',
    systemManaged: true,
    subjectType: spec.subjectType,
    scene: spec.scene,
    status: 2,
    roleRefs: spec.scene === 'management' ? mgmtRef : usageRef,
    applicationAccess: spec.applicationAccess || [],
    version: 1,
  }));
  return [...defaults, ...systemTemplates];
}

function validateStrictRoleTemplateBody(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    return { status: 400, data: { error: { code: 3, message: 'role template request must be a JSON object' } } };
  }
  for (const key of Object.keys(body)) {
    if (!STRICT_ROLE_TEMPLATE_FIELDS.has(key)) {
      return { status: 400, data: { error: { code: 3, message: `unsupported role template parameter: ${key}` } } };
    }
    if (body[key] === null) {
      return { status: 400, data: { error: { code: 3, message: `role template parameter cannot be null: ${key}` } } };
    }
  }
  if (!Array.isArray(body.roleRefs) || body.roleRefs.length === 0) {
    return { status: 400, data: { error: { code: 3, message: 'roleRefs is required' } } };
  }
  return null;
}

function makeHarness(apiHandler, opts = {}) {
  const checks = [];
  const state = { prefix: 'regtest', password: 'TestPassword!1', resources: [], fixtures: {} };
  const admin = opts.admin || { identity: { namespace: 'panel', account: 'admin' }, origin: 'https://panel.test' };
  const dirFn = opts.directory || (async () => []);
  const h = {
    state,
    admin,
    Blocked: Error,
    checks,
    persist() {},
    good: r => Boolean(r && r.status >= 200 && r.status < 300 && !r.data?.error),
    check(label, cond, detail) {
      checks.push({ label, cond: Boolean(cond) });
      assert.ok(cond, `${label}: ${JSON.stringify(detail)}`);
    },
    api: apiHandler,
    directory: dirFn,
    async ok(actor, method, route, body) {
      const r = await apiHandler(actor, method, route, body);
      assert.ok(r && r.status >= 200 && r.status < 300 && !r.data?.error, `${method} ${route} failed: ${JSON.stringify(r)}`);
      return r.data;
    },
    async create(collection, body, kind) {
      const r = await apiHandler(admin, 'POST', collection, body);
      assert.ok(r && r.status >= 200 && r.status < 300 && !r.data?.error, `CREATE ${collection} failed: ${JSON.stringify(r)}`);
      const value = r.data.value;
      state.resources.push({ kind, id: value.id, collection, phase: 'created' });
      return value;
    },
    async login(account, password, namespace) {
      return { identity: { account, namespace }, password, origin: admin.origin };
    },
  };
  return h;
}

test('standard_cases exports F005-005, F002-005, F006-005, and F006-006 handlers', () => {
  for (const id of ['F005-005', 'F002-005', 'F006-005', 'F006-006']) {
    assert.equal(typeof standardHandlers[id], 'function', `Missing handler for ${id}`);
  }
});

test('strict refusal helpers reject 404 and invalid account group id false positives (F-03/F-06)', () => {
  const notFound = { status: 404, data: { error: { code: 2, message: 'route not found' } } };
  const badGroupId = { status: 400, data: { error: { code: 3, message: 'invalid account group id' } } };
  const badRoute = { status: 400, data: { error: { code: 3, message: 'invalid account group route' } } };
  const validParamErr = { status: 400, data: { error: { code: 3, message: 'operator regex is forbidden' } } };
  const refConflict = { status: 200, data: { error: { code: 3, message: 'account group g1 is referenced by a registration profile' } } };
  const tplBound = { status: 409, data: { error: { code: 4, message: 'role template t1 is bound by subjects; unbind it before deletion' } } };

  assert.equal(gov.isValidationRefusal(notFound), false);
  assert.equal(gov.isValidationRefusal(badGroupId), false);
  assert.equal(gov.isValidationRefusal(badRoute), false);
  assert.equal(gov.isValidationRefusal(validParamErr), true);

  assert.equal(gov.isReferenceConflictRefusal(notFound), false);
  assert.equal(gov.isReferenceConflictRefusal(badGroupId), false);
  assert.equal(gov.isReferenceConflictRefusal(validParamErr), false);
  assert.equal(gov.isReferenceConflictRefusal(refConflict), true);
  assert.equal(gov.isReferenceConflictRefusal(tplBound), true);
});

test('buildRoleTemplateParam strips RoleTemplateView-only fields strictly to CAS allowlist (F-04)', () => {
  const view = {
    id: 42,
    key: 'tpl-s2',
    name: 'S2',
    description: 'desc',
    subjectType: 'account',
    scene: 'usage',
    roleRefs: [{ module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer' }],
    applicationAccess: [],
    status: 2,
    kind: 'delegation-template',
    systemManaged: false,
    version: 3,
    subjectCount: 7,
    pendingSyncCount: 1,
    effectiveRoleCount: 2,
    effectivePrivilegeCount: 5,
    createTime: 1000,
    updateTime: 2000,
    namespace: 'panel',
  };
  const param = gov.buildRoleTemplateParam(view, {
    applicationAccess: [{ targetType: 'tag', tag: 'finance', accessLevel: 'editor' }],
    autoSync: true,
  });
  assert.deepEqual(Object.keys(param).sort(), [...STRICT_ROLE_TEMPLATE_FIELDS].sort());
  assert.equal(validateStrictRoleTemplateBody(param), null);
  assert.equal(Object.hasOwn(param, 'id'), false);
  assert.equal(Object.hasOwn(param, 'version'), false);
  assert.equal(Object.hasOwn(param, 'kind'), false);
  assert.equal(Object.hasOwn(param, 'systemManaged'), false);
  assert.equal(Object.hasOwn(param, 'subjectCount'), false);
  assert.equal(Object.hasOwn(param, 'namespace'), false);
});

test('verifyDefaultAppTemplates accepts concrete-namespace editable templates and rejects global/systemManaged rows', () => {
  const valid = gov.DEFAULT_APP_TEMPLATE_KEYS.map((key, idx) => ({
    id: idx + 1,
    key,
    namespace: 't001',
    kind: 'delegation-template',
    systemManaged: false,
    subjectType: 'account',
    scene: gov.DEFAULT_APP_TEMPLATE_SCENES[key],
  }));
  const h = makeHarness(async () => ({ status: 200, data: {} }));
  const checked = gov.verifyDefaultAppTemplates(h, valid, 't001');
  assert.equal(checked.length, 4);

  const pollutedGlobal = valid.map((t, i) => (i === 0 ? { ...t, namespace: '*', systemManaged: true } : t));
  assert.throws(() => gov.verifyDefaultAppTemplates(makeHarness(async () => ({})), pollutedGlobal, 't001'), /delegation-template/);
});

test('handleF005005 passes strict CAS contract without deliveryFixtureConfig, with non-empty roleRefs, integer protectedGroupId, authorityRevision advance, and forceClearMembers cleanup', async () => {
  const templates = makeSampleTemplates('panel');
  const calls = [];
  let rev = 1;
  let nextId = 200;
  let members = [];
  let regProfilePinned = false;
  const groups = new Map();

  const h = makeHarness(async (_actor, method, route, body) => {
    calls.push({ method, route, body });
    if (method === 'POST' && route.endsWith('/accounts/')) {
      assert.equal(body.account, 'regtest-grp-user');
      assert.ok(body.displayName);
      assert.ok(body.password);
      assert.equal(body.status, 2);
      assert.ok(Array.isArray(body.roleTemplateKeys) && body.roleTemplateKeys.length > 0);
      return { status: 200, data: { value: { id: 701, ...body } } };
    }
    if (method === 'POST' && route.endsWith('/role-templates/')) {
      const err = validateStrictRoleTemplateBody(body);
      if (err) return err;
      return { status: 200, data: { value: { id: nextId++, ...body, namespace: 'panel', kind: 'delegation-template', systemManaged: false, version: 1 } } };
    }
    if (method === 'POST' && route.endsWith('/account-groups/preview')) {
      return { status: 200, data: { value: { effectiveRoles: [], effectiveApplicationAccess: [] } } };
    }
    if (method === 'POST' && route.endsWith('/account-groups/')) {
      const g = { id: nextId++, ...body, version: 1 };
      groups.set(g.id, g);
      return { status: 200, data: { value: g } };
    }
    if (method === 'GET' && /\/account-groups\/\d+$/.test(route)) {
      const id = Number(route.split('/').pop());
      return { status: 200, data: { value: groups.get(id) } };
    }
    if (method === 'POST' && route.endsWith('/registration/profiles/')) {
      regProfilePinned = true;
      return { status: 200, data: { value: { id: 88, ...body } } };
    }
    if (method === 'DELETE' && route.endsWith('/registration/profiles/88')) {
      regProfilePinned = false;
      return { status: 200, data: { value: { id: 88 } } };
    }
    if (method === 'GET' && /\/accounts\/\d+$/.test(route)) {
      return { status: 200, data: { value: { id: Number(route.split('/').pop()), authorityRevision: rev } } };
    }
    if (method === 'POST' && route.endsWith('/members/batch-add')) {
      members = body.accountIds.map(id => ({
        accountId: id,
        sources: [
          { sourceType: 'manual', sourceKey: 'manual' },
          { sourceType: 'registration', sourceKey: 'reg-profile' },
        ],
      }));
      return { status: 200, data: { value: { succeeded: body.accountIds } } };
    }
    if (method === 'GET' && route.endsWith('/members')) {
      return { status: 200, data: { values: members } };
    }
    if (method === 'DELETE' && /\/role-templates\/\d+$/.test(route)) {
      return { status: 409, data: { error: { code: 3, message: 'role template regtest-grp-usage-tpl is referenced by account groups: g' } } };
    }
    if (method === 'POST' && route.endsWith('/members/batch-remove')) {
      members = members.map(m => ({ ...m, sources: m.sources.filter(s => s.sourceType !== 'manual') }));
      rev += 1;
      return { status: 200, data: { value: { succeeded: body.accountIds } } };
    }
    if (method === 'POST' && route.endsWith('/accounts/groups/batch')) {
      return { status: 200, data: { value: { succeeded: body.accountIds } } };
    }
    if (method === 'DELETE' && /\/account-groups\/[^/?]+(\?.*)?$/.test(route)) {
      const [pathPart, qs = ''] = route.split('?');
      const rawId = pathPart.split('/').pop();
      if (!/^\d+$/.test(rawId)) {
        return { status: 400, data: { error: { code: 3, message: 'invalid account group id' } } };
      }
      if (qs.includes('forceClearMembers=true')) {
        return { status: 200, data: { value: { id: Number(rawId) } } };
      }
      if (regProfilePinned) {
        return { status: 200, data: { error: { code: 3, message: `account group ${rawId} is referenced by a registration profile` } } };
      }
      return { status: 200, data: { value: { id: Number(rawId) } } };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  }, {
    directory: async (_actor, route) => route.endsWith('/role-templates/') ? templates : [],
  });

  assert.equal(h.deliveryFixtureConfig, undefined);
  await standardHandlers['F005-005'](h);
  assert.ok(calls.some(c => c.method === 'POST' && c.route === '/cas/namespaces/panel/accounts/'));
  assert.ok(calls.some(c => c.method === 'POST' && c.route.endsWith('/members/batch-add') && Array.isArray(c.body?.accountIds) && c.body.accountIds.length === 1 && c.body.accountIds[0] === 701));
  assert.ok(calls.some(c => c.method === 'DELETE' && c.route.includes('forceClearMembers=true')));
  assert.ok(calls.some(c => c.method === 'DELETE' && /\/account-groups\/\d+$/.test(c.route)));
  assert.equal(members[0].sources[0].sourceType, 'registration');
  assert.equal(rev, 2);
});

test('handleF002005 uses normalized federation REST paths, non-empty usage/management roleRefs, and rejects legacy/regex inputs', async () => {
  const templates = makeSampleTemplates('panel');
  const calls = [];
  let nextId = 300;
  const h = makeHarness(async (_actor, method, route, body) => {
    calls.push({ method, route, body });
    if (route.includes('/federation/provider/')) {
      return { status: 404, data: { error: { code: 2, message: 'legacy unnormalized route not found' } } };
    }
    if (method === 'POST' && route.endsWith('/role-templates/')) {
      const err = validateStrictRoleTemplateBody(body);
      if (err) return err;
      return { status: 200, data: { value: { id: nextId++, ...body, namespace: 'panel', kind: 'delegation-template', systemManaged: false, version: 1 } } };
    }
    if (method === 'POST' && route.endsWith('/account-groups/')) {
      return { status: 200, data: { value: { id: nextId++, ...body, version: 1 } } };
    }
    if (method === 'POST' && route.endsWith('/registration/profiles/')) {
      if ((body.groupKeys || []).includes('regtest-s1-priv-grp')) {
        return { status: 400, data: { error: { code: 3, message: 'registration profile allows usage templates/groups only' } } };
      }
      return { status: 200, data: { value: { id: 701, ...body } } };
    }
    if (method === 'DELETE' && route.endsWith('/registration/profiles/701')) {
      return { status: 200, data: { value: { id: 701 } } };
    }
    if (method === 'POST' && route.endsWith('/federation/providers/')) {
      if (Object.hasOwn(body, 'defaultProfileKey')) {
        return { status: 400, data: { error: { code: 3, message: 'unknown field defaultProfileKey' } } };
      }
      if ((body.claimMappingRules || []).some(r => r.operator === 'regex')) {
        return { status: 400, data: { error: { code: 3, message: 'operator regex is forbidden' } } };
      }
      if ((body.claimMappingRules || []).some(r => !gov.isValidClaimPath(r.claimField))) {
        return { status: 400, data: { error: { code: 3, message: 'claimField exceeds max depth 4' } } };
      }
      const { initialSecret: _drop, ...safe } = body;
      return { status: 200, data: { value: { name: 'fed-oidc-1', secretConfigured: true, ...safe } } };
    }
    if (method === 'DELETE' && route.endsWith('/federation/providers/fed-oidc-1')) {
      return { status: 200, data: { value: null } };
    }
    if (method === 'DELETE' && /\/role-templates\/\d+$/.test(route)) {
      return { status: 409, data: { error: { code: 3, message: 'role template is referenced by a federation provider' } } };
    }
    if (method === 'DELETE' && /\/account-groups\/\d+$/.test(route)) {
      return { status: 409, data: { error: { code: 3, message: 'account group is referenced by a federation provider' } } };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  }, {
    directory: async (_actor, route) => route.endsWith('/role-templates/') ? templates : [],
  });

  await standardHandlers['F002-005'](h);
  assert.ok(!calls.some(c => c.route.includes('/federation/provider/')));
  assert.ok(calls.some(c => c.method === 'DELETE' && c.route.endsWith('/federation/providers/fed-oidc-1')));
});

test('handleF006005 enforces strict RoleTemplateParam, T04 refusal, real batch accountId, peer isolation, and retireAccess cleanup', async t => {
  const templates = makeSampleTemplates('panel');
  const instA = { id: 77, deploymentId: 'dep-a', applicationUuid: 'app-a', catalog: '', tags: [] };
  const instB = { id: 78, deploymentId: 'dep-b', applicationUuid: 'app-b', catalog: '', tags: [] };
  let meta = { catalog: '', tags: [] };
  let retired = false;
  let nextAcctId = 901;
  const templateAssociationCalls = [];

  t.mock.method(delivery, 'fixture', async () => ({ installations: [instA, instB] }));
  t.mock.method(authority, 'account', async (h, role) => {
    const id = nextAcctId++;
    const value = { id, account: `${h.state.prefix}-${role}` };
    const resource = { kind: 'account', id, phase: 'created', authorityCommands: [] };
    h.state.resources.push(resource);
    return { value, role, resource, actor: { role, identity: { namespace: 'panel', account: value.account }, origin: h.admin.origin } };
  });
  t.mock.method(authority, 'retireAccess', async (_h, record) => {
    assert.equal(record.accountId, 902);
    assert.equal(record.assignmentId, 444);
    retired = true;
    record.phase = 'deleted';
  });

  const h = makeHarness(async (actor, method, route, body) => {
    if (method === 'POST' && route.endsWith('/role-templates/')) {
      const err = validateStrictRoleTemplateBody(body);
      if (err) return err;
      return {
        status: 200,
        data: {
          value: {
            id: 41, ...body, namespace: 'panel', kind: 'delegation-template', systemManaged: false,
            version: 1, subjectCount: 0, pendingSyncCount: 0, effectiveRoleCount: 1, effectivePrivilegeCount: 1,
            createTime: 1, updateTime: 1,
          },
        },
      };
    }
    if (method === 'PUT' && route.endsWith('/role-templates/41')) {
      const err = validateStrictRoleTemplateBody(body);
      if (err) return err;
      return { status: 200, data: { value: { id: 41, ...body } } };
    }
    if (method === 'PUT' && route.endsWith('/installations/77/access-metadata')) {
      if (actor.role === 's2-unpriv') {
        return { status: 403, data: { error: { code: 5, message: 'application-assignments.write required' } } };
      }
      meta = { catalog: body.catalog, tags: [...body.tags] };
      return { status: 200, data: { value: { id: 77, ...meta } } };
    }
    if (method === 'GET' && route.endsWith('/installations/77/template-associations')) {
      const matchSources = [];
      if (meta.catalog === 'regression-catalog') matchSources.push('catalog');
      if (meta.tags.includes('regression-tag')) matchSources.push('tag');
      return { status: 200, data: { values: [{ templateKey: 'regtest-s2-tpl', matchSources }] } };
    }
    if (method === 'GET' && route.endsWith('/installations/78/template-associations')) {
      return { status: 200, data: { values: [{ templateKey: 'regtest-s2-tpl', matchSources: [] }] } };
    }
    if (method === 'POST' && route.endsWith('/installations/77/template-associations')) {
      if (
        !Array.isArray(body?.items) ||
        body.items.length === 0 ||
        body.items.some(i => !i?.accessLevel && !(Array.isArray(i?.roleKeys) && i.roleKeys.length > 0))
      ) {
        return { status: 400, data: { error: { code: 3, message: 'template association requires accessLevel or roleKeys' } } };
      }
      templateAssociationCalls.push(body);
      return { status: 200, data: { value: { succeeded: body.items.map(i => i.templateKey), failed: [] } } };
    }
    if (method === 'GET' && route.includes('/access-subject-candidates')) {
      return { status: 200, data: { values: [{ id: 902, account: 'regtest-s2-batch-target', displayName: 'Target' }] } };
    }
    if (method === 'POST' && route.endsWith('/installations/77/access-operations/batch')) {
      assert.deepEqual(body.accountIds, [902]);
      return {
        status: 200,
        data: {
          value: {
            succeeded: [902],
            pending: [],
            failed: [],
            results: [{
              accountId: 902,
              submissionId: 'sub-902',
              status: 'completed',
              operation: { id: 555, assignmentId: 444, status: 'completed', accessLevel: 'viewer', accountId: 902 },
            }],
          },
        },
      };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  }, {
    directory: async (_actor, route) => route.endsWith('/role-templates/') ? templates : [],
  });

  try {
    await standardHandlers['F006-005'](h);
    assert.equal(retired, true);
    assert.deepEqual(meta, { catalog: '', tags: [] });
    assert.ok(templateAssociationCalls.some(call =>
      call.items.some(i => i.templateKey === 'regtest-s2-tpl' && i.mode === 'add' && i.accessLevel === 'viewer')));
    assert.ok(templateAssociationCalls.some(call =>
      call.items.some(i => i.templateKey === 'regtest-s2-tpl' && i.mode === 'remove' && i.accessLevel === 'viewer')));
  } finally {
    t.mock.restoreAll();
  }
});

test('handleF006006 uses non-empty roleRefs and independently reads back applied CAS template scopes (T11)', async t => {
  const templates = makeSampleTemplates('panel');
  const inst = { id: 77, deploymentId: 'dep-77', applicationUuid: 'app-a', catalog: 'analytics', tags: ['finance'] };
  let tplScopes = [];
  let rule = null;
  let readBackAfterApply = false;

  t.mock.method(delivery, 'fixture', async () => ({ installations: [inst] }));

  const h = makeHarness(async (_actor, method, route, body) => {
    if (method === 'POST' && route.endsWith('/role-templates/')) {
      const err = validateStrictRoleTemplateBody(body);
      if (err) return err;
      tplScopes = body.applicationAccess || [];
      return { status: 200, data: { value: { id: 51, ...body, namespace: 'panel', kind: 'delegation-template', systemManaged: false, version: 1 } } };
    }
    if (method === 'GET' && route.endsWith('/role-templates/51')) {
      if (rule && tplScopes.length > 0) readBackAfterApply = true;
      return { status: 200, data: { value: { id: 51, key: 'regtest-s3-tpl', applicationAccess: tplScopes } } };
    }
    if (method === 'POST' && route.endsWith('/auto-grant-rules/')) {
      if (!gov.hasAnyAutoGrantMatchDimension(body)) {
        return { status: 400, data: { error: { code: 3, message: 'at least one match dimension is required' } } };
      }
      rule = { id: 61, ...body, version: 1 };
      return { status: 200, data: { value: rule } };
    }
    if (method === 'POST' && route.endsWith('/auto-grant-rules/dry-run')) {
      return {
        status: 200,
        data: {
          value: {
            matchedInstallations: [{ installationId: 77, deploymentId: 'dep-77' }],
            affectedTemplates: [{ templateKey: 'regtest-s3-tpl', name: 'S3', scene: 'usage', subjectCount: 1 }],
          },
        },
      };
    }
    if (method === 'PUT' && route.endsWith('/auto-grant-rules/61')) {
      if (body.expectedVersion !== rule.version) {
        return { status: 409, data: { error: { code: 19, message: 'version conflict' } } };
      }
      return { status: 200, data: { value: rule } };
    }
    if (method === 'POST' && route.endsWith('/auto-grant-rules/61/apply-existing')) {
      tplScopes = [{ targetType: 'application', applicationUuid: 'dep-77', accessLevel: 'editor' }];
      return {
        status: 200,
        data: {
          value: {
            ruleId: 61,
            ruleKey: rule.key,
            results: [{ installationId: 77, deploymentId: 'dep-77', succeeded: ['regtest-s3-tpl'], failed: [] }],
          },
        },
      };
    }
    if (method === 'DELETE' && route.endsWith('/auto-grant-rules/61')) {
      return { status: 200, data: { value: rule } };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  }, {
    directory: async (_actor, route) => route.endsWith('/role-templates/') ? templates : [],
  });

  try {
    await standardHandlers['F006-006'](h);
    assert.equal(readBackAfterApply, true);
    assert.deepEqual(tplScopes, [{ targetType: 'application', applicationUuid: 'dep-77', accessLevel: 'editor' }]);
  } finally {
    t.mock.restoreAll();
  }
});

test('endpoint contraction hook observes disabled Endpoint and incremented AuthorityRevision after group removal (T12)', async () => {
  let revision = 3;
  let endpointStatus = 2;
  let members = [];
  const h = makeHarness(async (_actor, method, route) => {
    if (method === 'POST' && route.endsWith('/account-groups/preview')) return { status: 200, data: { value: {} } };
    if (method === 'POST' && route.endsWith('/account-groups/')) return { status: 200, data: { value: { id: 5, key: 'regtest-grp-flat', templateKeys: ['t1'], version: 1 } } };
    if (method === 'GET' && route.endsWith('/account-groups/5')) return { status: 200, data: { value: { id: 5, key: 'regtest-grp-flat', templateKeys: ['t1'], version: 1 } } };
    if (method === 'POST' && route.endsWith('/members/batch-add')) {
      members = [{ accountId: 7, sources: [{ sourceType: 'manual' }] }];
      return { status: 200, data: { value: { succeeded: [7] } } };
    }
    if (method === 'GET' && route.endsWith('/members')) return { status: 200, data: { values: members } };
    if (method === 'DELETE' && route.endsWith('/role-templates/1')) return { status: 409, data: { error: { code: 4, message: 'role template t1 is referenced by account groups: regtest-grp-flat' } } };
    if (method === 'POST' && route.endsWith('/members/batch-remove')) {
      members = [];
      revision = 4;
      endpointStatus = 1;
      return { status: 200, data: { value: { succeeded: [7] } } };
    }
    if (method === 'POST' && route.endsWith('/accounts/groups/batch')) return { status: 200, data: { value: { succeeded: [7] } } };
    throw new Error(`Unexpected call: ${method} ${route}`);
  });
  await gov.verifyAccountGroupLifecycle(h, {
    namespace: 't001',
    admin: h.admin,
    usageTemplate: { id: 1, key: 't1' },
    accountIds: [7],
    async verifyEndpointContraction() {
      assert.equal(revision, 4);
      assert.equal(endpointStatus, 1);
    },
  });
});

test('assertPostInstallReceiptContract accepts succeeded and partial_failed receipts and rejects inconsistent or tampered payloads (T10)', () => {
  const frozen = [{ templateKey: 'app-usage-viewer', accessLevel: 'viewer', autoSync: true }];
  const h = makeHarness(async () => ({ status: 200, data: {} }));
  gov.assertPostInstallReceiptContract(h, {
    status: 'ready',
    postInstallAuthorizationStatus: 'succeeded',
    postInstallAuthorizationErrors: [],
    postInstallAuthorizations: frozen,
  }, frozen);

  gov.assertPostInstallReceiptContract(h, {
    status: 'ready',
    postInstallAuthorizationStatus: 'partial_failed',
    postInstallAuthorizationErrors: [{
      templateKey: 'app-usage-viewer',
      source: 'post-install',
      code: '4',
      message: 'template disabled before apply',
    }],
    postInstallAuthorizations: frozen,
  }, frozen);

  assert.throws(() => gov.assertPostInstallReceiptContract(makeHarness(async () => ({})), {
    status: 'ready',
    postInstallAuthorizationStatus: 'partial_failed',
    postInstallAuthorizationErrors: [],
  }));

  assert.throws(() => gov.assertPostInstallReceiptContract(makeHarness(async () => ({})), {
    status: 'ready',
    postInstallAuthorizationStatus: 'succeeded',
    postInstallAuthorizationErrors: [],
    postInstallAuthorizations: [{ templateKey: 'tampered', accessLevel: 'manager', autoSync: true }],
  }, frozen));
});

test('isValidClaimPath validates bounded 4-segment paths and rejects wildcards/regex/empty segments', () => {
  assert.equal(gov.isValidClaimPath('groups'), true);
  assert.equal(gov.isValidClaimPath('realm_access.roles'), true);
  assert.equal(gov.isValidClaimPath('a.b.c.d'), true);
  assert.equal(gov.isValidClaimPath('a.b.c.d.e'), false);
  assert.equal(gov.isValidClaimPath('groups.*'), false);
  assert.equal(gov.isValidClaimPath(''), false);
  assert.equal(gov.isValidClaimPath('a..b'), false);
});

test('hasAnyAutoGrantMatchDimension requires at least one non-empty match selector', () => {
  assert.equal(gov.hasAnyAutoGrantMatchDimension({}), false);
  assert.equal(gov.hasAnyAutoGrantMatchDimension({ matchRuntimeType: '   ', matchCatalogs: [], matchTags: [], matchApplicationUuids: [] }), false);
  assert.equal(gov.hasAnyAutoGrantMatchDimension({ matchRuntimeType: 'model-driven' }), true);
  assert.equal(gov.hasAnyAutoGrantMatchDimension({ matchTags: ['finance'] }), true);
  assert.equal(gov.hasAnyAutoGrantMatchDimension({ matchCatalogs: ['bi'] }), true);
  assert.equal(gov.hasAnyAutoGrantMatchDimension({ matchApplicationUuids: ['u1'] }), true);
});

test('validateDeclaredTiersAutoGrantRule validates valid and rejects invalid combinations', () => {
  const valid = {
    key: 'native-declared-tiers-usage',
    name: '原生应用按声明档位自动授权（普通使用档）',
    enabled: true,
    matchRuntimeType: 'packaged-runtime',
    matchCatalogs: [],
    matchTags: [],
    matchApplicationUuids: [],
    targetTemplateKeys: ['app-usage-viewer', 'app-usage-operator', 'app-usage-manager'],
    grantMode: 'declared-tiers',
    grantAccessLevel: '',
    grantRoleKeys: [],
    autoSync: true,
  };
  assert.equal(gov.validateDeclaredTiersAutoGrantRule(valid).ok, true);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, grantMode: 'explicit' }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, matchRuntimeType: 'model-driven' }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, matchRuntimeType: '' }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, grantAccessLevel: 'viewer' }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, grantRoleKeys: ['license-customer'] }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, targetTemplateKeys: ['custom-usage'] }).ok, false);
  assert.equal(gov.validateDeclaredTiersAutoGrantRule({ ...valid, targetTemplateKeys: [] }).ok, false);
});

test('verifyDeclaredTiersAutoGrantS3 drives negative refusals, plannedBindings checks, and apply-existing via harness', async () => {
  const makeDeclaredTiersHarness = ({ plannedBindings, rejectInvalid = true }) => {
    let createdRule = null;
    return makeHarness(async (_actor, method, route, body) => {
      if (method === 'POST' && route.endsWith('/auto-grant-rules/')) {
        const verdict = gov.validateDeclaredTiersAutoGrantRule(body);
        if (rejectInvalid && !verdict.ok) {
          return { status: 400, data: { error: { code: 3, message: verdict.reason } } };
        }
        createdRule = { id: 81, ...body, version: 1 };
        return { status: 200, data: { value: createdRule } };
      }
      if (method === 'POST' && route.endsWith('/auto-grant-rules/dry-run')) {
        return {
          status: 200,
          data: {
            value: {
              matchedInstallations: [{ installationId: 501, deploymentId: 'dep-501', plannedBindings }],
              affectedTemplates: [
                { templateKey: 'app-usage-viewer', name: '应用只读用户', scene: 'usage', subjectCount: 2 },
                { templateKey: 'app-usage-operator', name: '应用业务操作员', scene: 'usage', subjectCount: 2 },
                { templateKey: 'app-usage-manager', name: '应用业务负责人', scene: 'usage', subjectCount: 1 },
              ],
            },
          },
        };
      }
      if (method === 'POST' && route.endsWith('/auto-grant-rules/81/apply-existing')) {
        return {
          status: 200,
          data: {
            value: {
              ruleId: 81,
              ruleKey: createdRule.key,
              results: [{
                installationId: 501,
                deploymentId: 'dep-501',
                succeeded: ['app-usage-viewer', 'app-usage-operator', 'app-usage-manager'],
                failed: [],
              }],
            },
          },
        };
      }
      throw new Error(`Unexpected call: ${method} ${route}`);
    });
  };

  const expectedBindings = {
    'app-usage-viewer': ['license-viewer'],
    'app-usage-operator': ['license-customer'],
    'app-usage-manager': ['license-customer'],
  };
  const validPlanned = [
    { templateKey: 'app-usage-viewer', roleKeys: ['license-viewer'] },
    { templateKey: 'app-usage-operator', roleKeys: ['license-customer'] },
    { templateKey: 'app-usage-manager', roleKeys: ['license-customer'] },
  ];
  let recordedRule = null;
  const okRes = await gov.verifyDeclaredTiersAutoGrantS3(makeDeclaredTiersHarness({ plannedBindings: validPlanned }), {
    admin: { identity: { namespace: 'panel' } },
    installation: { id: 501, deploymentId: 'dep-501' },
    expectedBindings,
    onRuleCreated: r => { recordedRule = r; },
  });
  assert.equal(recordedRule?.id, 81);
  assert.equal(okRes.rule.grantMode, 'declared-tiers');

  // Must fail when server leaks a forbidden platform role into plannedBindings.
  await assert.rejects(() =>
    gov.verifyDeclaredTiersAutoGrantS3(makeDeclaredTiersHarness({
      plannedBindings: [
        ...validPlanned.slice(0, 2),
        { templateKey: 'app-usage-manager', roleKeys: ['license-customer', 'license-admin'] },
      ],
    }), {
      admin: { identity: { namespace: 'panel' } },
      installation: { id: 501, deploymentId: 'dep-501' },
      expectedBindings,
    })
  );

  // Must fail when server fails to reject invalid declared-tiers payloads.
  await assert.rejects(() =>
    gov.verifyDeclaredTiersAutoGrantS3(makeDeclaredTiersHarness({ plannedBindings: validPlanned, rejectInvalid: false }), {
      admin: { identity: { namespace: 'panel' } },
      installation: { id: 501, deploymentId: 'dep-501' },
      expectedBindings,
    })
  );
});
