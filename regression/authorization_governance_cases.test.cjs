const { test } = require('node:test');
const assert = require('node:assert/strict');
const { handlers: standardHandlers } = require('./standard_cases.cjs');
const gov = require('./authorization_governance_cases.cjs');

function makeHarness(apiHandler) {
  const checks = [];
  return {
    state: { prefix: 'regtest', resources: [] },
    admin: { identity: { namespace: 't001', account: 'admin' }, origin: 'https://panel.test' },
    Blocked: Error,
    checks,
    persist() {},
    good: r => Boolean(r && r.status >= 200 && r.status < 300 && !r.data?.error),
    check(label, cond, detail) {
      checks.push({ label, cond: Boolean(cond) });
      assert.ok(cond, `${label}: ${JSON.stringify(detail)}`);
    },
    api: apiHandler,
    async ok(actor, method, route, body) {
      const r = await apiHandler(actor, method, route, body);
      assert.ok(r && r.status >= 200 && r.status < 300 && !r.data?.error, `${method} ${route} failed: ${JSON.stringify(r)}`);
      return r.data;
    },
  };
}

test('standard_cases exports F005-005, F002-005, F006-005, and F006-006 handlers', () => {
  for (const id of ['F005-005', 'F002-005', 'F006-005', 'F006-006']) {
    assert.equal(typeof standardHandlers[id], 'function', `Missing handler for ${id}`);
  }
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

test('verifyAccountGroupLifecycle preserves non-manual membership sources and enforces reference protection (T06/T07)', async () => {
  const calls = [];
  let group = null;
  let members = [];
  const h = makeHarness(async (_actor, method, route, body) => {
    calls.push({ method, route, body });
    if (method === 'POST' && route.endsWith('/account-groups/preview')) {
      return { status: 200, data: { value: { effectiveRoles: [], effectiveApplicationAccess: [] } } };
    }
    if (method === 'POST' && route.endsWith('/account-groups/')) {
      group = { id: 91, ...body, version: 1 };
      return { status: 200, data: { value: group } };
    }
    if (method === 'GET' && route.endsWith('/account-groups/91')) {
      return { status: 200, data: { value: group } };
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
    if (method === 'DELETE' && route.endsWith('/role-templates/10')) {
      return { status: 409, data: { error: { code: 4, message: 'template is referenced by account group' } } };
    }
    if (method === 'POST' && route.endsWith('/members/batch-remove')) {
      members = members.map(m => ({
        ...m,
        sources: m.sources.filter(s => s.sourceType !== 'manual'),
      }));
      return { status: 200, data: { value: { succeeded: body.accountIds } } };
    }
    if (method === 'POST' && route.endsWith('/accounts/groups/batch')) {
      return { status: 200, data: { value: { succeeded: body.accountIds } } };
    }
    if (method === 'DELETE' && route.endsWith('/account-groups/fed-grp')) {
      return { status: 409, data: { error: { code: 4, message: 'group is referenced by federation provider' } } };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  });

  const result = await gov.verifyAccountGroupLifecycle(h, {
    namespace: 't001',
    admin: h.admin,
    usageTemplate: { id: 10, key: 'tpl-usage' },
    accountIds: [101, 102],
    protectedGroupKey: 'fed-grp',
  });
  assert.equal(result.id, 91);
  assert.equal(members.length, 2);
  assert.deepEqual(members[0].sources.map(s => s.sourceType), ['registration']);
  assert.ok(calls.some(c => c.route.endsWith('/accounts/groups/batch') && c.body.action === 'add'));
  assert.ok(calls.some(c => c.route.endsWith('/accounts/groups/batch') && c.body.action === 'remove'));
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
    if (method === 'DELETE' && route.endsWith('/role-templates/1')) return { status: 409, data: { error: { code: 4, message: 'referenced' } } };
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

test('verifyRegistrationAndFederationS1 enforces pure-usage registration gate (T08) and rejects legacy/regex federation inputs (T09/T07)', async () => {
  const h = makeHarness(async (_actor, method, route, body) => {
    if (method === 'POST' && route.endsWith('/registration/profiles/')) {
      if ((body.groupKeys || []).includes('grp-mgmt')) {
        return { status: 400, data: { error: { code: 3, message: 'registration profile allows usage templates/groups only' } } };
      }
      return { status: 200, data: { value: { id: 21, ...body } } };
    }
    if (method === 'POST' && route.endsWith('/federation/provider/insert/')) {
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
    if (method === 'DELETE' && route.endsWith('/role-templates/11')) {
      return { status: 409, data: { error: { code: 4, message: 'referenced by federation' } } };
    }
    if (method === 'DELETE' && route.endsWith('/account-groups/31')) {
      return { status: 409, data: { error: { code: 4, message: 'referenced by federation' } } };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  });

  const out = await gov.verifyRegistrationAndFederationS1(h, {
    namespace: 't001',
    admin: h.admin,
    usageTemplate: { id: 11, key: 'tpl-custom-usage' },
    safeUsageGroup: { id: 31, key: 'grp-usage' },
    privilegedGroup: { id: 32, key: 'grp-mgmt' },
    issuer: 'https://idp.example.invalid',
    clientId: 'client-1',
    initialSecret: 'secret-value',
  });
  assert.equal(out.regProfile.id, 21);
  assert.equal(out.provider.syncClaimsOnLogin, true);
});

test('verifyCatalogTagS2AndBatch blocks untrusted tag tampering (T04), isolates dynamic selectors (T05), and validates batch APIs', async () => {
  let meta = { catalog: '', tags: [] };
  let foreignChecked = false;
  const h = makeHarness(async (actor, method, route, body) => {
    if (method === 'PUT' && route.endsWith('/access-metadata')) {
      if (actor.role === 'author-no-assign') {
        return { status: 403, data: { error: { code: 5, message: 'application-assignments.write required' } } };
      }
      meta = { catalog: body.catalog, tags: [...body.tags] };
      return { status: 200, data: { value: { id: 77, ...meta } } };
    }
    if (method === 'PUT' && route.endsWith('/role-templates/41')) {
      return { status: 200, data: { value: { id: 41, ...body } } };
    }
    if (method === 'GET' && route.endsWith('/template-associations')) {
      const matchSources = [];
      if (meta.catalog === 'analytics') matchSources.push('catalog');
      if (meta.tags.includes('finance')) matchSources.push('tag');
      return { status: 200, data: { values: [{ templateKey: 'tpl-s2', matchSources }] } };
    }
    if (method === 'POST' && route.endsWith('/template-associations')) {
      return { status: 200, data: { value: { succeeded: body.items.map(i => i.templateKey), failed: [] } } };
    }
    if (method === 'GET' && route.includes('/access-subject-candidates')) {
      return { status: 200, data: { values: [{ id: 501, account: 'alice', displayName: 'Alice' }] } };
    }
    if (method === 'POST' && route.endsWith('/access-operations/batch')) {
      return {
        status: 200,
        data: {
          value: {
            succeeded: body.accountIds,
            pending: [],
            failed: [],
            results: body.accountIds.map(id => ({ accountId: id, submissionId: 'sub-' + id, status: 'completed' })),
          },
        },
      };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  });

  await gov.verifyCatalogTagS2AndBatch(h, {
    namespace: 't001',
    admin: h.admin,
    unprivilegedActor: { role: 'author-no-assign', identity: { namespace: 't001', account: 'author' }, origin: 'https://panel.test' },
    installation: { id: 77, applicationUuid: 'app-a' },
    foreignTenantInstallation: { id: 88, applicationUuid: 'app-foreign', namespace: 't002' },
    member: { id: 501, account: 'alice' },
    usageTemplate: { id: 41, key: 'tpl-s2', scene: 'usage', subjectType: 'account', roleRefs: [] },
    catalogKey: 'analytics',
    tagKey: 'finance',
    originalMeta: { catalog: '', tags: [] },
    async assertForeignDenied(_member, foreign) {
      foreignChecked = foreign.namespace === 't002';
    },
  });
  assert.equal(foreignChecked, true);
  assert.deepEqual(meta, { catalog: '', tags: [] });
});

test('verifyAutoGrantAndPostInstallS3 blocks empty match rule, enforces non-retroactivity, dry-run, optimistic lock, and apply-existing (T11)', async () => {
  let tplScopes = [{ targetType: 'application', applicationUuid: 'existing', accessLevel: 'viewer' }];
  let rule = null;
  const h = makeHarness(async (_actor, method, route, body) => {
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
            affectedTemplates: [{ templateKey: 'tpl-s3', name: 'S3', scene: 'usage', subjectCount: 2 }],
          },
        },
      };
    }
    if (method === 'PUT' && route.endsWith('/auto-grant-rules/61')) {
      if (body.expectedVersion !== rule.version) {
        return { status: 409, data: { error: { code: 19, message: 'version conflict' } } };
      }
      rule = { ...rule, ...body, version: rule.version + 1 };
      return { status: 200, data: { value: rule } };
    }
    if (method === 'POST' && route.endsWith('/auto-grant-rules/61/apply-existing')) {
      tplScopes = [...tplScopes, { targetType: 'application', applicationUuid: 'dep-77', accessLevel: 'editor' }];
      return {
        status: 200,
        data: {
          value: {
            ruleId: 61,
            ruleKey: rule.key,
            results: [{ installationId: 77, deploymentId: 'dep-77', succeeded: ['tpl-s3'], failed: [] }],
          },
        },
      };
    }
    throw new Error(`Unexpected call: ${method} ${route}`);
  });

  const out = await gov.verifyAutoGrantAndPostInstallS3(h, {
    admin: h.admin,
    installation: { id: 77, applicationUuid: 'app-a' },
    usageTemplate: { id: 51, key: 'tpl-s3' },
    catalogKey: 'analytics',
    tagKey: 'finance',
    readTemplateSnapshot: async () => ({ applicationAccess: tplScopes }),
  });
  assert.equal(out.rule.id, 61);
  assert.equal(tplScopes.length, 2);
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
