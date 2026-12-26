// Phase 2-4 application authorization governance regression cases (T04-T12).
// Covers flat account groups, 4 editable namespace default templates,
// S1 registration & federation claim mapping, S2 catalog/tag dynamic scopes
// and bidirectional batch assignment, and S3 auto-grant rules & post-install
// authorization receipt contracts.
const { isDeepStrictEqual: same } = require('node:util');
const { fixture: deliveryFixture } = require('./delivery_cases.cjs');
const business = require('./business_cases.cjs');
const { PORTAL_BASIC_KEYS } = require('./platform_profiles.cjs');

const DEFAULT_APP_TEMPLATE_KEYS = Object.freeze([
  'app-usage-viewer',
  'app-usage-operator',
  'app-usage-manager',
  'app-management-admin',
]);

const DEFAULT_APP_TEMPLATE_SCENES = Object.freeze({
  'app-usage-viewer': 'usage',
  'app-usage-operator': 'usage',
  'app-usage-manager': 'usage',
  'app-management-admin': 'management',
});

const casBase = ns => `/cas/namespaces/${encodeURIComponent(ns)}/`;
const panelBase = '/panel/application/';

function isRefused(response) {
  if (!response) return false;
  if ([400, 401, 403, 404, 409, 422].includes(response.status)) return true;
  const code = response.data?.error?.code;
  return typeof code === 'number' && code !== 0;
}

function isForbiddenOrUnauthorized(response) {
  if (!response) return false;
  if ([401, 403].includes(response.status)) return true;
  const code = response.data?.error?.code;
  return code === 5 || code === 12 || code === 11;
}

function isValidClaimPath(claimField) {
  if (typeof claimField !== 'string') return false;
  const trimmed = claimField.trim();
  if (!trimmed || trimmed !== claimField) return false;
  const segments = trimmed.split('.');
  return segments.length >= 1 && segments.length <= 4 && segments.every(s => /^[A-Za-z0-9_-]+$/.test(s));
}

function hasAnyAutoGrantMatchDimension(rule) {
  if (!rule || typeof rule !== 'object') return false;
  return Boolean(
    (typeof rule.matchRuntimeType === 'string' && rule.matchRuntimeType.trim()) ||
    (Array.isArray(rule.matchCatalogs) && rule.matchCatalogs.length > 0) ||
    (Array.isArray(rule.matchTags) && rule.matchTags.length > 0) ||
    (Array.isArray(rule.matchApplicationUuids) && rule.matchApplicationUuids.length > 0)
  );
}

function verifyDefaultAppTemplates(h, templates, namespace) {
  h.check('Default application templates target a concrete namespace',
    typeof namespace === 'string' && namespace.length > 0 && namespace !== '*');
  const byKey = new Map((templates || []).map(tpl => [tpl.key, tpl]));
  for (const key of DEFAULT_APP_TEMPLATE_KEYS) {
    const tpl = byKey.get(key);
    h.check(`Default namespace template ${key} exists`, Boolean(tpl), { key, namespace });
    h.check(`Default template ${key} is concrete-namespace editable delegation-template`,
      tpl.namespace === namespace &&
      tpl.namespace !== '*' &&
      tpl.systemManaged === false &&
      tpl.kind === 'delegation-template' &&
      tpl.subjectType === 'account' &&
      tpl.scene === DEFAULT_APP_TEMPLATE_SCENES[key],
      tpl);
  }
  return DEFAULT_APP_TEMPLATE_KEYS.map(key => byKey.get(key));
}

function assertPostInstallReceiptContract(h, receipt, expectedFrozenBindings) {
  h.check('Post-install receipt object is present', Boolean(receipt && typeof receipt === 'object'), receipt);
  const status = receipt.postInstallAuthorizationStatus;
  h.check('Post-install authorization status is succeeded or partial_failed',
    status === 'succeeded' || status === 'partial_failed', receipt);
  const errors = receipt.postInstallAuthorizationErrors ?? [];
  h.check('Post-install errors is an array', Array.isArray(errors), errors);
  if (status === 'succeeded') {
    h.check('Succeeded post-install status has zero error entries', errors.length === 0, errors);
  } else {
    h.check('partial_failed status records actionable failure items without failing ready instance',
      receipt.status === 'ready' &&
      errors.length > 0 &&
      errors.every(e =>
        typeof e.templateKey === 'string' && e.templateKey.length > 0 &&
        typeof e.source === 'string' && e.source.length > 0 &&
        typeof e.code === 'string' && e.code.length > 0 &&
        typeof e.message === 'string' && e.message.length > 0
      ),
      receipt);
  }
  if (expectedFrozenBindings !== undefined) {
    h.check('Post-install frozen bindings match approved request snapshot',
      same(receipt.postInstallAuthorizations, expectedFrozenBindings),
      { actual: receipt.postInstallAuthorizations, expected: expectedFrozenBindings });
  }
}

async function verifyAccountGroupLifecycle(h, ctx) {
  const { namespace, admin, usageTemplate, accountIds, protectedGroupKey, onGroupCreated, onMembershipMutated } = ctx;
  const base = casBase(namespace);
  const groupsRoute = base + 'account-groups/';

  // Preview flat union before creation.
  const previewRes = await h.api(admin, 'POST', groupsRoute + 'preview', {
    templateKeys: [usageTemplate.key],
  });
  h.check('Account group draft preview succeeds', h.good(previewRes), previewRes);

  const groupKey = `${h.state.prefix}-grp-flat`;
  const createPayload = {
    key: groupKey,
    name: '回归扁平用户组',
    description: 'Phase 2 flat account group regression',
    templateKeys: [usageTemplate.key],
    status: 2,
    autoSync: true,
  };
  const createdRes = await h.api(admin, 'POST', groupsRoute, createPayload);
  h.check('Account group creation succeeds', h.good(createdRes) && createdRes.data?.value?.id > 0, createdRes);
  const group = createdRes.data.value;
  if (onGroupCreated) onGroupCreated(group);

  // Independent read confirms exact key, templateKeys, and version.
  const readRes = await h.ok(admin, 'GET', groupsRoute + group.id);
  h.check('Independent account group read matches created payload',
    readRes.value.key === groupKey && same(readRes.value.templateKeys, [usageTemplate.key]) && readRes.value.version > 0,
    readRes.value);

  // Batch-add members via group endpoint.
  const addRes = await h.api(admin, 'POST', `${groupsRoute}${group.id}/members/batch-add`, {
    accountIds,
  });
  h.check('Account group batch-add succeeds', h.good(addRes), addRes);
  if (onMembershipMutated) onMembershipMutated(group, accountIds);

  // Verify members directory returns manual source attribution.
  const membersRes = await h.ok(admin, 'GET', `${groupsRoute}${group.id}/members`);
  const members = membersRes.values || [];
  h.check('Account group members include all batch-added accounts with manual source',
    accountIds.every(id => members.some(m => m.accountId === id && (m.sources || []).some(s => s.sourceType === 'manual'))),
    members);

  // Reference protection: deleting a template still referenced by this group must fail.
  const deleteTplWhileBound = await h.api(admin, 'DELETE', `${base}role-templates/${usageTemplate.id}`);
  h.check('Deleting role template referenced by account group is refused (T07)',
    isRefused(deleteTplWhileBound), deleteTplWhileBound);

  // Batch-remove manual membership must NOT drop registration/federation sources (T06).
  const removeRes = await h.api(admin, 'POST', `${groupsRoute}${group.id}/members/batch-remove`, {
    accountIds,
  });
  h.check('Account group batch-remove succeeds', h.good(removeRes), removeRes);

  const afterRemoveMembers = (await h.ok(admin, 'GET', `${groupsRoute}${group.id}/members`)).values || [];
  for (const m of afterRemoveMembers) {
    h.check('Manual removal never drops non-manual membership sources (T06)',
      !(m.sources || []).some(s => s.sourceType === 'manual') &&
      (m.sources || []).every(s => s.sourceType === 'registration' || s.sourceType === 'federation'),
      m);
  }

  // Batch group apply from account perspective.
  const batchAddAcct = await h.api(admin, 'POST', `${base}accounts/groups/batch`, {
    accountIds,
    action: 'add',
    groupKeys: [groupKey],
  });
  h.check('Account batch group add succeeds', h.good(batchAddAcct), batchAddAcct);

  const batchRemoveAcct = await h.api(admin, 'POST', `${base}accounts/groups/batch`, {
    accountIds,
    action: 'remove',
    groupKeys: [groupKey],
  });
  h.check('Account batch group remove succeeds', h.good(batchRemoveAcct), batchRemoveAcct);

  if (protectedGroupKey) {
    const deleteProtected = await h.api(admin, 'DELETE', `${groupsRoute}${protectedGroupKey}`);
    h.check('Deleting referenced account group is refused (T07)', isRefused(deleteProtected), deleteProtected);
  }

  // Authority revision / endpoint contraction verification hook (T12).
  if (ctx.verifyEndpointContraction) {
    await ctx.verifyEndpointContraction(group);
  }

  return group;
}

async function verifyRegistrationAndFederationS1(h, ctx) {
  const { namespace, admin, usageTemplate, safeUsageGroup, privilegedGroup, issuer, clientId, initialSecret, onCreated } = ctx;
  const base = casBase(namespace);
  const regProfilesRoute = base + 'registration/profiles/';
  const fedInsertRoute = base + 'federation/provider/insert/';
  const fedUpdateRoute = id => `${base}federation/provider/update/${id}`;
  const fedDeleteRoute = id => `${base}federation/provider/delete/${id}`;

  // T08 negative: registration profile must reject group containing operations/management templates.
  if (privilegedGroup) {
    const badReg = await h.api(admin, 'POST', regProfilesRoute, {
      key: `${h.state.prefix}-reg-bad-priv`,
      name: '高危组拒绝测试',
      description: 'must be refused',
      accessProfileKeys: [usageTemplate.key],
      groupKeys: [privilegedGroup.key],
      status: 2,
    });
    h.check('Registration profile rejects account group with operations/management templates (T08)',
      isRefused(badReg), badReg);
  }

  // T08 positive: registration profile accepts custom usage template + pure-usage group.
  const goodRegPayload = {
    key: `${h.state.prefix}-reg-custom-usage`,
    name: '自定义应用注册档案',
    description: 'custom usage template + pure usage group',
    accessProfileKeys: [usageTemplate.key],
    groupKeys: [safeUsageGroup.key],
    status: 2,
  };
  const goodRegRes = await h.api(admin, 'POST', regProfilesRoute, goodRegPayload);
  h.check('Registration profile accepts custom usage template and pure-usage group (T08)',
    h.good(goodRegRes) && goodRegRes.data?.value?.id > 0, goodRegRes);
  const regProfile = goodRegRes.data.value;
  if (onCreated) onCreated('registration-profile', regProfile);

  // T09 negative 1: deprecated single field defaultProfileKey must be rejected.
  const legacyFed = await h.api(admin, 'POST', fedInsertRoute, {
    initialSecret,
    protocol: 'oidc',
    displayName: 'Legacy Field Test',
    issuer,
    discoveryURL: `${issuer}/.well-known/openid-configuration`,
    clientId,
    defaultProfileKey: usageTemplate.key,
    defaultProfileKeys: [usageTemplate.key],
  });
  h.check('Federation provider rejects retired defaultProfileKey field (T09)',
    isRefused(legacyFed), legacyFed);

  // T09 negative 2: regex operator in claimMappingRules must be rejected.
  const regexFed = await h.api(admin, 'POST', fedInsertRoute, {
    initialSecret,
    protocol: 'oidc',
    displayName: 'Regex Rule Test',
    issuer,
    discoveryURL: `${issuer}/.well-known/openid-configuration`,
    clientId,
    defaultProfileKeys: [usageTemplate.key],
    groupsClaimField: 'groups',
    claimMappingRules: [{
      key: 'bad-regex',
      claimField: 'groups',
      operator: 'regex',
      matchValue: '^admin.*',
      templateKeys: [usageTemplate.key],
      enabled: true,
    }],
    syncClaimsOnLogin: true,
  });
  h.check('Federation provider rejects regex claim mapping operator (T09)',
    isRefused(regexFed), regexFed);

  // T09 negative 3: nested claim path depth > 4 must be rejected client-side and server-side.
  h.check('Nested claim path helper rejects depth > 4', !isValidClaimPath('a.b.c.d.e'));
  const deepPathFed = await h.api(admin, 'POST', fedInsertRoute, {
    initialSecret,
    protocol: 'oidc',
    displayName: 'Deep Claim Path Test',
    issuer,
    discoveryURL: `${issuer}/.well-known/openid-configuration`,
    clientId,
    defaultProfileKeys: [usageTemplate.key],
    groupsClaimField: 'groups',
    claimMappingRules: [{
      key: 'too-deep',
      claimField: 'a.b.c.d.e',
      operator: 'contains_element',
      matchValue: 'eng',
      groupKeys: [safeUsageGroup.key],
      enabled: true,
    }],
    syncClaimsOnLogin: true,
  });
  h.check('Federation provider rejects claim path deeper than 4 segments (T09)',
    isRefused(deepPathFed), deepPathFed);

  // T09 positive: multi defaultProfileKeys + defaultGroupKeys + non-regex claimMappingRules + syncClaimsOnLogin.
  const fedPayload = {
    initialSecret,
    protocol: 'oidc',
    displayName: `回归联邦源-${h.state.prefix}`,
    issuer,
    discoveryURL: `${issuer}/.well-known/openid-configuration`,
    clientId,
    defaultProfileKeys: [usageTemplate.key],
    defaultGroupKeys: [safeUsageGroup.key],
    groupsClaimField: 'groups',
    claimMappingRules: [{
      key: 'eng-group-exact',
      claimField: 'groups',
      operator: 'contains_element',
      matchValue: 'engineering',
      templateKeys: [usageTemplate.key],
      groupKeys: [safeUsageGroup.key],
      enabled: true,
    }],
    syncClaimsOnLogin: true,
  };
  const fedRes = await h.api(admin, 'POST', fedInsertRoute, fedPayload);
  h.check('Federation provider accepts multi-default keys and non-regex claim rules (T09)',
    h.good(fedRes) && fedRes.data?.value?.name, fedRes);
  const provider = fedRes.data.value;
  if (onCreated) onCreated('federation-provider', provider);

  // Confirm view exposes new fields and never leaks secret or legacy defaultProfileKey.
  h.check('Federation provider view omits clientSecret and deprecated defaultProfileKey',
    !Object.hasOwn(provider, 'defaultProfileKey') &&
    !Object.hasOwn(provider, 'clientSecret') &&
    !Object.hasOwn(provider, 'initialSecret') &&
    same(provider.defaultProfileKeys, [usageTemplate.key]) &&
    same(provider.defaultGroupKeys, [safeUsageGroup.key]) &&
    provider.syncClaimsOnLogin === true,
    provider);

  // T07: referenced template & group cannot be deleted while federation provider references them.
  const delTpl = await h.api(admin, 'DELETE', `${base}role-templates/${usageTemplate.id}`);
  h.check('Deleting role template referenced by federation provider is refused (T07)', isRefused(delTpl), delTpl);
  const delGrp = await h.api(admin, 'DELETE', `${base}account-groups/${safeUsageGroup.id}`);
  h.check('Deleting account group referenced by federation provider is refused (T07)', isRefused(delGrp), delGrp);

  return { regProfile, provider, fedUpdateRoute, fedDeleteRoute };
}

async function verifyCatalogTagS2AndBatch(h, ctx) {
  const {
    namespace,
    admin,
    unprivilegedActor,
    installation,
    foreignTenantInstallation,
    member,
    usageTemplate,
    catalogKey,
    tagKey,
    originalMeta,
    onMetadataChanged,
  } = ctx;
  const base = casBase(namespace);
  const metaRoute = `${panelBase}installations/${installation.id}/access-metadata`;
  const assocRoute = `${panelBase}installations/${installation.id}/template-associations`;
  const batchDirectRoute = `${panelBase}installations/${installation.id}/access-operations/batch`;
  const candidatesRoute = `${panelBase}access-subject-candidates?keyword=${encodeURIComponent(member.account || '')}&pageSize=20`;

  // T04: caller lacking application-assignments.write must be rejected without mutating metadata.
  if (unprivilegedActor) {
    const deniedMeta = await h.api(unprivilegedActor, 'PUT', metaRoute, {
      catalog: catalogKey,
      tags: [tagKey],
    });
    h.check('Updating installation catalog/tags without assignments.write is forbidden (T04)',
      isForbiddenOrUnauthorized(deniedMeta), deniedMeta);
  }

  // Authorized metadata update.
  const metaRes = await h.api(admin, 'PUT', metaRoute, {
    catalog: catalogKey,
    tags: [tagKey],
  });
  h.check('Authorized installation access-metadata update succeeds',
    h.good(metaRes) && metaRes.data?.value?.catalog === catalogKey && same(metaRes.data?.value?.tags, [tagKey]),
    metaRes);
  if (onMetadataChanged) onMetadataChanged(originalMeta);

  // Configure catalog/tag dynamic scopes on template (inherit mode).
  const tplUpdateRes = await h.api(admin, 'PUT', `${base}role-templates/${usageTemplate.id}`, {
    ...usageTemplate,
    applicationAccess: [
      { targetType: 'catalog', catalogKey, accessLevel: 'viewer' },
      { targetType: 'tag', tag: tagKey, accessLevel: 'editor' },
    ],
    autoSync: true,
  });
  h.check('Template accepts catalog and tag dynamic selectors', h.good(tplUpdateRes), tplUpdateRes);

  // Query template-associations matrix and confirm catalog/tag matchSources.
  const assocListRes = await h.ok(admin, 'GET', assocRoute);
  const entry = (assocListRes.values || []).find(v => v.templateKey === usageTemplate.key);
  h.check('Template association matrix reports catalog and tag match sources',
    Boolean(entry && entry.matchSources?.includes('catalog') && entry.matchSources?.includes('tag')),
    entry);

  // Cross-tenant isolation check (T05): foreign tenant installation must not match tenant A template.
  if (foreignTenantInstallation && ctx.assertForeignDenied) {
    await ctx.assertForeignDenied(member, foreignTenantInstallation);
  }

  // Apply template association via delegated Bearer主路径.
  const applyAssocRes = await h.api(admin, 'POST', assocRoute, {
    items: [{
      templateKey: usageTemplate.key,
      mode: 'add',
      accessLevel: 'viewer',
    }],
    autoSync: true,
  });
  h.check('Applying template association through delegated Bearer succeeds',
    h.good(applyAssocRes) && (applyAssocRes.data?.value?.succeeded || []).includes(usageTemplate.key),
    applyAssocRes);

  // Subject candidates search proxy (eliminates raw numeric IDs).
  const candidatesRes = await h.ok(admin, 'GET', candidatesRoute);
  const candidates = candidatesRes.values || [];
  h.check('Access subject candidates proxy returns minimal safe projection',
    candidates.every(c => c.id > 0 && typeof c.account === 'string' && !Object.hasOwn(c, 'password') && !Object.hasOwn(c, 'passwordHash')),
    candidates);

  // Batch direct access operations (fallback path, up to 50 accounts).
  const batchRes = await h.api(admin, 'POST', batchDirectRoute, {
    accountIds: [member.id],
    accessLevel: 'viewer',
    reason: 'Phase 2-4 regression batch direct grant',
  });
  h.check('Batch direct access operations return per-account status and submissionId',
    h.good(batchRes) &&
    Array.isArray(batchRes.data?.value?.results) &&
    batchRes.data.value.results.length === 1 &&
    batchRes.data.value.results[0].accountId === member.id &&
    typeof batchRes.data.value.results[0].submissionId === 'string' &&
    batchRes.data.value.results[0].submissionId.length > 0,
    batchRes);

  // Remove tag and confirm association matrix converges (drops tag matchSource).
  const clearTagRes = await h.api(admin, 'PUT', metaRoute, {
    catalog: originalMeta.catalog || '',
    tags: originalMeta.tags || [],
  });
  h.check('Restoring installation metadata removes tag selector match', h.good(clearTagRes), clearTagRes);

  const afterAssocRes = await h.ok(admin, 'GET', assocRoute);
  const afterEntry = (afterAssocRes.values || []).find(v => v.templateKey === usageTemplate.key);
  h.check('Removing tag drops dynamic tag match source on installation (T05)',
    Boolean(!afterEntry || !(afterEntry.matchSources || []).includes('tag')),
    afterEntry);

  return { entry, batchResult: batchRes.data.value, candidates };
}

async function verifyAutoGrantAndPostInstallS3(h, ctx) {
  const { admin, installation, usageTemplate, catalogKey, tagKey, onRuleCreated, readTemplateSnapshot } = ctx;
  const rulesRoute = panelBase + 'auto-grant-rules/';

  // Negative: empty match dimensions must be rejected.
  const emptyRule = {
    key: `${h.state.prefix}-empty-rule`,
    name: '空匹配规则',
    description: 'must be refused',
    enabled: true,
    matchRuntimeType: '',
    matchCatalogs: [],
    matchTags: [],
    matchApplicationUuids: [],
    targetTemplateKeys: [usageTemplate.key],
    grantAccessLevel: 'viewer',
    grantRoleKeys: [],
    autoSync: true,
  };
  h.check('Helper detects empty match dimensions', !hasAnyAutoGrantMatchDimension(emptyRule));
  const emptyRes = await h.api(admin, 'POST', rulesRoute, emptyRule);
  h.check('Creating auto-grant rule with all-empty match dimensions is refused (T11)',
    isRefused(emptyRes), emptyRes);

  const beforeTpl = readTemplateSnapshot ? await readTemplateSnapshot(usageTemplate) : null;

  // Create valid rule (default must NOT retroactively mutate existing templates).
  const ruleKey = `${h.state.prefix}-auto-rule`;
  const rulePayload = {
    key: ruleKey,
    name: '回归自动分派规则',
    description: 'S3 auto-grant rule regression',
    enabled: true,
    matchRuntimeType: 'model-driven',
    matchCatalogs: catalogKey ? [catalogKey] : [],
    matchTags: tagKey ? [tagKey] : [],
    matchApplicationUuids: installation?.applicationUuid ? [installation.applicationUuid] : [],
    targetTemplateKeys: [usageTemplate.key],
    grantAccessLevel: 'editor',
    grantRoleKeys: [],
    autoSync: true,
  };
  const createdRes = await h.api(admin, 'POST', rulesRoute, rulePayload);
  h.check('Valid auto-grant rule creation succeeds',
    h.good(createdRes) && createdRes.data?.value?.id > 0 && createdRes.data?.value?.version > 0,
    createdRes);
  const rule = createdRes.data.value;
  if (onRuleCreated) onRuleCreated(rule);

  if (readTemplateSnapshot && beforeTpl) {
    const afterCreateTpl = await readTemplateSnapshot(usageTemplate);
    h.check('Creating auto-grant rule does NOT retroactively mutate existing templates (T11)',
      same(afterCreateTpl.applicationAccess, beforeTpl.applicationAccess),
      { before: beforeTpl.applicationAccess, after: afterCreateTpl.applicationAccess });
  }

  // Dry-run preview must list matched installation and affected template.
  const dryRunRes = await h.ok(admin, 'POST', `${rulesRoute}dry-run`, rulePayload);
  h.check('Auto-grant dry-run returns matchedInstallations and affectedTemplates (T11)',
    Array.isArray(dryRunRes.value?.matchedInstallations) &&
    dryRunRes.value.matchedInstallations.some(i => i.installationId === installation.id) &&
    Array.isArray(dryRunRes.value?.affectedTemplates) &&
    dryRunRes.value.affectedTemplates.some(t => t.templateKey === usageTemplate.key),
    dryRunRes.value);

  // Optimistic lock mismatch must be rejected on PUT.
  const staleUpdateRes = await h.api(admin, 'PUT', `${rulesRoute}${rule.id}`, {
    ...rulePayload,
    description: 'stale update must fail',
    expectedVersion: rule.version + 99,
  });
  h.check('Auto-grant update rejects stale expectedVersion conflict',
    isRefused(staleUpdateRes), staleUpdateRes);

  // Explicit apply-existing performs controlled delegated backfill.
  const applyRes = await h.ok(admin, 'POST', `${rulesRoute}${rule.id}/apply-existing`, {});
  h.check('Auto-grant apply-existing succeeds for matched installation (T11)',
    applyRes.value?.ruleId === rule.id &&
    applyRes.value?.ruleKey === ruleKey &&
    Array.isArray(applyRes.value?.results) &&
    applyRes.value.results.some(item => item.installationId === installation.id && (item.succeeded || []).includes(usageTemplate.key)),
    applyRes.value);

  if (ctx.postInstallReceipt) {
    assertPostInstallReceiptContract(h, ctx.postInstallReceipt, ctx.expectedFrozenBindings);
  }

  return { rule, dryRun: dryRunRes.value, applyResult: applyRes.value };
}

async function handleF005005(h) {
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const templates = await h.directory(h.admin, base + 'role-templates/');
  verifyDefaultAppTemplates(h, templates, ns);

  const member = await h.create(base + 'accounts/', {
    account: `${h.state.prefix}-grp-user`,
    displayName: '用户组回归成员',
    password: h.state.password,
    status: 2,
    roleTemplateKeys: PORTAL_BASIC_KEYS,
  }, 'account');
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-grp-usage-tpl`,
    name: '用户组回归模板',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: [],
    applicationAccess: [],
  }, 'role-template');
  let createdGroup = null;
  try {
    createdGroup = await verifyAccountGroupLifecycle(h, {
      namespace: ns,
      admin: h.admin,
      usageTemplate,
      accountIds: [member.id],
    });
  } finally {
    if (createdGroup?.id) {
      await h.api(h.admin, 'DELETE', `${base}account-groups/${createdGroup.id}`);
    }
  }
}
handleF005005.transport = 'owner-api';

async function handleF002005(h) {
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s1-usage-tpl`,
    name: 'S1回归自定义模板',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: [],
    applicationAccess: [],
  }, 'role-template');
  const safeUsageGroup = await h.create(base + 'account-groups/', {
    key: `${h.state.prefix}-s1-safe-grp`,
    name: 'S1纯usage用户组',
    description: 'safe usage only group',
    templateKeys: [usageTemplate.key],
    status: 2,
  }, 'account-group');
  const mgmtTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s1-mgmt-tpl`,
    name: 'S1管理场景模板',
    scene: 'management',
    subjectType: 'account',
    status: 2,
    roleRefs: [],
    applicationAccess: [],
  }, 'role-template');
  const privilegedGroup = await h.create(base + 'account-groups/', {
    key: `${h.state.prefix}-s1-priv-grp`,
    name: 'S1管理场景用户组',
    description: 'must be refused by registration',
    templateKeys: [mgmtTemplate.key],
    status: 2,
  }, 'account-group');
  const created = [];
  try {
    await verifyRegistrationAndFederationS1(h, {
      namespace: ns,
      admin: h.admin,
      usageTemplate,
      safeUsageGroup,
      privilegedGroup,
      issuer: 'https://idp.example.invalid',
      clientId: `${h.state.prefix}-oidc-client`,
      initialSecret: `s1-${h.state.prefix}-secret-placeholder`,
      onCreated: (kind, item) => created.push({ kind, item }),
    });
  } finally {
    for (const entry of created.reverse()) {
      if (entry.kind === 'federation-provider') {
        await h.api(h.admin, 'DELETE', `${base}federation/provider/delete/${encodeURIComponent(entry.item.name)}`);
      } else if (entry.kind === 'registration-profile') {
        await h.api(h.admin, 'DELETE', `${base}registration/profiles/${entry.item.id}`);
      }
    }
  }
}
handleF002005.transport = 'owner-api';

async function handleF006005(h) {
  const f = await deliveryFixture(h);
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const installation = f.installations[0];
  const member = await business.member(h, 'viewer');
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s2-tpl`,
    name: 'S2目录标签回归模板',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: [],
    applicationAccess: [],
  }, 'role-template');
  const originalMeta = { catalog: installation.catalog || '', tags: [...(installation.tags || [])] };
  try {
    await verifyCatalogTagS2AndBatch(h, {
      namespace: ns,
      admin: h.admin,
      installation,
      member: member.identity ? { id: member.identity.accountId, account: member.identity.account } : member,
      usageTemplate,
      catalogKey: 'regression-catalog',
      tagKey: 'regression-tag',
      originalMeta,
    });
  } finally {
    await h.api(h.admin, 'PUT', `${panelBase}installations/${installation.id}/access-metadata`, originalMeta);
  }
}
handleF006005.transport = 'owner-api';

async function handleF006006(h) {
  const f = await deliveryFixture(h);
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const installation = f.installations[0];
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s3-tpl`,
    name: 'S3自动分派回归模板',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: [],
    applicationAccess: [],
  }, 'role-template');
  let createdRule = null;
  try {
    await verifyAutoGrantAndPostInstallS3(h, {
      admin: h.admin,
      installation,
      usageTemplate,
      catalogKey: installation.catalog || '',
      tagKey: (installation.tags || [])[0] || '',
      readTemplateSnapshot: async tpl => (await h.ok(h.admin, 'GET', `${base}role-templates/${tpl.id}`)).value,
      onRuleCreated: rule => { createdRule = rule; },
    });
  } finally {
    if (createdRule?.id) {
      await h.api(h.admin, 'DELETE', `${panelBase}auto-grant-rules/${createdRule.id}`);
    }
  }
}
handleF006006.transport = 'owner-api';

module.exports = {
  DEFAULT_APP_TEMPLATE_KEYS,
  DEFAULT_APP_TEMPLATE_SCENES,
  isValidClaimPath,
  hasAnyAutoGrantMatchDimension,
  verifyDefaultAppTemplates,
  assertPostInstallReceiptContract,
  verifyAccountGroupLifecycle,
  verifyRegistrationAndFederationS1,
  verifyCatalogTagS2AndBatch,
  verifyAutoGrantAndPostInstallS3,
  handlers: {
    'F005-005': handleF005005,
    'F002-005': handleF002005,
    'F006-005': handleF006005,
    'F006-006': handleF006006,
  },
};
