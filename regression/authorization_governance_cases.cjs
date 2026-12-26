// Phase 2-4 application authorization governance regression cases (T04-T12).
// Covers flat account groups, 4 editable namespace default templates,
// S1 registration & federation claim mapping, S2 catalog/tag dynamic scopes
// and bidirectional batch assignment, and S3 auto-grant rules & post-install
// authorization receipt contracts.
const { isDeepStrictEqual: same } = require('node:util');
const delivery = require('./delivery_cases.cjs');
const authority = require('./application_authority_cases.cjs');
const {
  PORTAL_BASIC_KEYS,
  portalBasicProfileSet,
  PLATFORM_MGMT_CATALOG_KEY,
  PLATFORM_MGMT_SUPPORT_KEY,
} = require('./platform_profiles.cjs');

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

const ROLE_TEMPLATE_PARAM_KEYS = Object.freeze([
  'key',
  'name',
  'description',
  'subjectType',
  'scene',
  'roleRefs',
  'applicationAccess',
  'status',
  'autoSync',
]);

const casBase = ns => `/cas/namespaces/${encodeURIComponent(ns)}/`;
const panelBase = '/panel/application/';

function isValidationRefusal(response) {
  if (!response || ![200, 400, 409, 422].includes(response.status)) return false;
  const code = response.data?.error?.code;
  const message = response.data?.error?.message;
  if (typeof code !== 'number' || ![3, 4, 19, 21].includes(code)) return false;
  if (typeof message !== 'string' || !message.trim()) return false;
  if (/invalid account group (id|route)/i.test(message)) return false;
  return true;
}

function isReferenceConflictRefusal(response) {
  if (!response || ![200, 400, 409].includes(response.status)) return false;
  const code = response.data?.error?.code;
  const message = response.data?.error?.message;
  if (typeof code !== 'number' || ![3, 4, 19].includes(code)) return false;
  if (typeof message !== 'string' || !message.trim()) return false;
  return /referenced by|is bound by/i.test(message);
}

function isForbiddenOrUnauthorized(response) {
  if (!response) return false;
  if ([401, 403].includes(response.status)) return true;
  if (response.status !== 200) return false;
  const code = response.data?.error?.code;
  return code === 5 || code === 11 || code === 12;
}

function buildRoleTemplateParam(template, overrides = {}) {
  const merged = { ...(template || {}), ...(overrides || {}) };
  const out = {};
  for (const field of ROLE_TEMPLATE_PARAM_KEYS) {
    if (merged[field] !== undefined && merged[field] !== null) {
      out[field] = structuredClone(merged[field]);
    }
  }
  return out;
}

function resolveUsageRoleRefs(h, templates) {
  const ordinary = portalBasicProfileSet(templates || []);
  h.check('Protected ordinary profiles supply non-empty usage roleRefs',
    ordinary.complete && Array.isArray(ordinary.roleRefs) && ordinary.roleRefs.length > 0,
    ordinary);
  return structuredClone(ordinary.roleRefs);
}

function resolveManagementRoleRefs(h, templates) {
  const list = templates || [];
  const preferred = [PLATFORM_MGMT_CATALOG_KEY, PLATFORM_MGMT_SUPPORT_KEY]
    .map(key => list.find(t => t && t.key === key && t.scene === 'management' && t.subjectType === 'account' && Array.isArray(t.roleRefs) && t.roleRefs.length > 0))
    .find(Boolean);
  const chosen = preferred || list.find(t => t && t.scene === 'management' && t.subjectType === 'account' && t.status === 2 && Array.isArray(t.roleRefs) && t.roleRefs.length > 0);
  h.check('Namespace templates supply non-empty management roleRefs',
    Boolean(chosen && Array.isArray(chosen.roleRefs) && chosen.roleRefs.length > 0),
    chosen);
  return structuredClone(chosen.roleRefs);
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
  const {
    namespace,
    admin,
    usageTemplate,
    accountIds,
    protectedGroupId,
    onGroupCreated,
    onMembershipMutated,
    verifyAuthorityRevision,
    expectAuthorityRevisionAdvance,
  } = ctx;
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

  let beforeRevision;
  if (verifyAuthorityRevision || expectAuthorityRevisionAdvance) {
    const beforeAcct = await h.ok(admin, 'GET', `${base}accounts/${accountIds[0]}`);
    beforeRevision = beforeAcct.value?.authorityRevision;
  }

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

  // Reference protection: deleting a template still referenced by this group must return reference conflict.
  const deleteTplWhileBound = await h.api(admin, 'DELETE', `${base}role-templates/${usageTemplate.id}`);
  h.check('Deleting role template referenced by account group returns reference conflict (T07)',
    isReferenceConflictRefusal(deleteTplWhileBound), deleteTplWhileBound);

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

  if (verifyAuthorityRevision || expectAuthorityRevisionAdvance) {
    const afterAcct = await h.ok(admin, 'GET', `${base}accounts/${accountIds[0]}`);
    const afterRevision = afterAcct.value?.authorityRevision;
    if (expectAuthorityRevisionAdvance) {
      h.check('Removing account group membership advances account authorityRevision (T12)',
        Number.isSafeInteger(beforeRevision) && Number.isSafeInteger(afterRevision) && afterRevision > beforeRevision,
        { beforeRevision, afterRevision });
    }
    if (verifyAuthorityRevision) {
      await verifyAuthorityRevision(beforeRevision, afterRevision);
    }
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

  if (protectedGroupId !== undefined) {
    h.check('protectedGroupId must be a positive safe integer',
      Number.isSafeInteger(protectedGroupId) && protectedGroupId > 0,
      protectedGroupId);
    const deleteProtected = await h.api(admin, 'DELETE', `${groupsRoute}${protectedGroupId}`);
    h.check('Deleting referenced account group returns reference conflict (T07)',
      isReferenceConflictRefusal(deleteProtected), deleteProtected);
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
  const fedCollectionRoute = base + 'federation/providers/';
  const fedUpdateRoute = name => `${base}federation/providers/${encodeURIComponent(name)}`;
  const fedDeleteRoute = name => `${base}federation/providers/${encodeURIComponent(name)}`;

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
      isValidationRefusal(badReg), badReg);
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
  const legacyFed = await h.api(admin, 'POST', fedCollectionRoute, {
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
    isValidationRefusal(legacyFed), legacyFed);

  // T09 negative 2: regex operator in claimMappingRules must be rejected.
  const regexFed = await h.api(admin, 'POST', fedCollectionRoute, {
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
    isValidationRefusal(regexFed), regexFed);

  // T09 negative 3: nested claim path depth > 4 must be rejected client-side and server-side.
  h.check('Nested claim path helper rejects depth > 4', !isValidClaimPath('a.b.c.d.e'));
  const deepPathFed = await h.api(admin, 'POST', fedCollectionRoute, {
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
    isValidationRefusal(deepPathFed), deepPathFed);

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
  const fedRes = await h.api(admin, 'POST', fedCollectionRoute, fedPayload);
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
  h.check('Deleting role template referenced by federation provider returns reference conflict (T07)',
    isReferenceConflictRefusal(delTpl), delTpl);
  const delGrp = await h.api(admin, 'DELETE', `${base}account-groups/${safeUsageGroup.id}`);
  h.check('Deleting account group referenced by federation provider returns reference conflict (T07)',
    isReferenceConflictRefusal(delGrp), delGrp);

  return { regProfile, provider, fedUpdateRoute, fedDeleteRoute };
}

async function verifyCatalogTagS2AndBatch(h, ctx) {
  const {
    namespace,
    admin,
    unprivilegedActor,
    installation,
    peerUntaggedInstallation,
    foreignTenantInstallation,
    member,
    usageTemplate,
    catalogKey,
    tagKey,
    originalMeta,
    onMetadataChanged,
    onDirectGrantCreated,
  } = ctx;
  const base = casBase(namespace);
  const metaRoute = `${panelBase}installations/${installation.id}/access-metadata`;
  const assocRoute = `${panelBase}installations/${installation.id}/template-associations`;
  const batchDirectRoute = `${panelBase}installations/${installation.id}/access-operations/batch`;
  const candidatesRoute = `${panelBase}access-subject-candidates?keyword=${encodeURIComponent(member.account || '')}&pageSize=20`;

  h.check('Batch direct grant target must carry positive safe integer id',
    Boolean(member && Number.isSafeInteger(member.id) && member.id > 0 && typeof member.account === 'string' && member.account.length > 0),
    member);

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

  // Configure catalog/tag dynamic scopes on template using strict RoleTemplateParam allowlist.
  const putBody = buildRoleTemplateParam(usageTemplate, {
    applicationAccess: [
      { targetType: 'catalog', catalogKey, accessLevel: 'viewer' },
      { targetType: 'tag', tag: tagKey, accessLevel: 'editor' },
    ],
    autoSync: true,
  });
  const tplUpdateRes = await h.api(admin, 'PUT', `${base}role-templates/${usageTemplate.id}`, putBody);
  h.check('Template accepts catalog and tag dynamic selectors via strict RoleTemplateParam',
    h.good(tplUpdateRes), tplUpdateRes);

  // Query template-associations matrix and confirm catalog/tag matchSources.
  const assocListRes = await h.ok(admin, 'GET', assocRoute);
  const entry = (assocListRes.values || []).find(v => v.templateKey === usageTemplate.key);
  h.check('Template association matrix reports catalog and tag match sources',
    Boolean(entry && entry.matchSources?.includes('catalog') && entry.matchSources?.includes('tag')),
    entry);

  // Same-namespace untagged peer installation must not pick up the tag selector.
  if (peerUntaggedInstallation) {
    const peerAssocRes = await h.ok(admin, 'GET', `${panelBase}installations/${peerUntaggedInstallation.id}/template-associations`);
    const peerEntry = (peerAssocRes.values || []).find(v => v.templateKey === usageTemplate.key);
    h.check('Untagged peer installation does not receive tag match source (T05)',
      Boolean(!peerEntry || !(peerEntry.matchSources || []).includes('tag')),
      peerEntry);
  }

  // Cross-tenant isolation check (T05): foreign tenant installation must not match tenant A template.
  if (foreignTenantInstallation && ctx.assertForeignDenied) {
    await ctx.assertForeignDenied(member, foreignTenantInstallation);
  }

  // Apply template association via delegated Bearer main path.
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
  const firstResult = batchRes.data?.value?.results?.[0];
  h.check('Batch direct access operations return per-account completed operation and submissionId',
    h.good(batchRes) &&
    Array.isArray(batchRes.data?.value?.results) &&
    batchRes.data.value.results.length === 1 &&
    firstResult?.accountId === member.id &&
    firstResult?.status === 'completed' &&
    typeof firstResult?.submissionId === 'string' &&
    firstResult.submissionId.length > 0 &&
    firstResult?.operation?.assignmentId > 0,
    batchRes);
  if (onDirectGrantCreated && firstResult?.operation) {
    onDirectGrantCreated(firstResult.operation);
  }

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
    isValidationRefusal(emptyRes), emptyRes);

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
    isValidationRefusal(staleUpdateRes), staleUpdateRes);

  // Explicit apply-existing performs controlled delegated backfill.
  const applyRes = await h.ok(admin, 'POST', `${rulesRoute}${rule.id}/apply-existing`, {});
  h.check('Auto-grant apply-existing succeeds for matched installation (T11)',
    applyRes.value?.ruleId === rule.id &&
    applyRes.value?.ruleKey === ruleKey &&
    Array.isArray(applyRes.value?.results) &&
    applyRes.value.results.some(item => item.installationId === installation.id && (item.succeeded || []).includes(usageTemplate.key)),
    applyRes.value);

  // Independent CAS readback confirms the applied deployment access landed on the template.
  let appliedTemplate = null;
  if (readTemplateSnapshot) {
    appliedTemplate = await readTemplateSnapshot(usageTemplate);
    const scopes = appliedTemplate?.applicationAccess || [];
    h.check('Independent CAS template readback confirms applied editor access for deploymentId (T11)',
      scopes.some(s =>
        s.targetType === 'application' &&
        s.applicationUuid === installation.deploymentId &&
        s.accessLevel === 'editor'
      ),
      { deploymentId: installation.deploymentId, scopes });
  }

  if (ctx.postInstallReceipt) {
    assertPostInstallReceiptContract(h, ctx.postInstallReceipt, ctx.expectedFrozenBindings);
  }

  return { rule, dryRun: dryRunRes.value, applyResult: applyRes.value, appliedTemplate };
}

async function handleF005005(h) {
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const templates = await h.directory(h.admin, base + 'role-templates/');
  verifyDefaultAppTemplates(h, templates, ns);
  const usageRoleRefs = resolveUsageRoleRefs(h, templates);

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
    description: 'Phase 2 flat account group regression usage template',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: usageRoleRefs,
    applicationAccess: [],
  }, 'role-template');
  const protectedGroup = await h.create(base + 'account-groups/', {
    key: `${h.state.prefix}-grp-protected`,
    name: '受引用保护用户组',
    description: 'Referenced by temporary registration profile for T07',
    templateKeys: [usageTemplate.key],
    status: 2,
  }, 'account-group');

  let regProfile = null;
  let createdGroup = null;
  try {
    const regRes = await h.ok(h.admin, 'POST', `${base}registration/profiles/`, {
      key: `${h.state.prefix}-grp-ref-reg`,
      name: '用户组引用保护注册档案',
      description: 'Temporary registration profile pinning protectedGroup',
      accessProfileKeys: [usageTemplate.key],
      groupKeys: [protectedGroup.key],
      status: 2,
    });
    regProfile = regRes.value;
    h.check('Temporary registration profile pins protectedGroup for T07',
      Boolean(regProfile && regProfile.id > 0), regRes);

    createdGroup = await verifyAccountGroupLifecycle(h, {
      namespace: ns,
      admin: h.admin,
      usageTemplate,
      accountIds: [member.id],
      protectedGroupId: protectedGroup.id,
      expectAuthorityRevisionAdvance: true,
    });
  } finally {
    if (regProfile?.id) {
      await h.api(h.admin, 'DELETE', `${base}registration/profiles/${regProfile.id}`);
    }
    if (createdGroup?.id) {
      await h.api(h.admin, 'DELETE', `${base}account-groups/${createdGroup.id}?forceClearMembers=true`);
    }
  }
}
handleF005005.transport = 'owner-api';

async function handleF002005(h) {
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const templates = await h.directory(h.admin, base + 'role-templates/');
  const usageRoleRefs = resolveUsageRoleRefs(h, templates);
  const managementRoleRefs = resolveManagementRoleRefs(h, templates);

  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s1-usage-tpl`,
    name: 'S1回归自定义模板',
    description: 'S1 registration and federation custom usage template',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: usageRoleRefs,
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
    description: 'S1 management template rejected by self-registration',
    scene: 'management',
    subjectType: 'account',
    status: 2,
    roleRefs: managementRoleRefs,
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
        await h.api(h.admin, 'DELETE', `${base}federation/providers/${encodeURIComponent(entry.item.name)}`);
      } else if (entry.kind === 'registration-profile') {
        await h.api(h.admin, 'DELETE', `${base}registration/profiles/${entry.item.id}`);
      }
    }
  }
}
handleF002005.transport = 'owner-api';

async function handleF006005(h) {
  const f = await delivery.fixture(h);
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const installation = f.installations[0];
  const peerUntaggedInstallation = f.installations.length > 1 ? f.installations[1] : null;
  const templates = await h.directory(h.admin, base + 'role-templates/');
  const usageRoleRefs = resolveUsageRoleRefs(h, templates);

  const unpriv = await authority.account(h, 's2-unpriv');
  const batchTarget = await authority.account(h, 's2-batch-target');
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s2-tpl`,
    name: 'S2目录标签回归模板',
    description: 'S2 catalog and tag selector regression template',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: usageRoleRefs,
    applicationAccess: [],
  }, 'role-template');
  const originalMeta = { catalog: installation.catalog || '', tags: [...(installation.tags || [])] };
  let directRecord = null;
  try {
    await verifyCatalogTagS2AndBatch(h, {
      namespace: ns,
      admin: h.admin,
      unprivilegedActor: unpriv.actor,
      installation,
      peerUntaggedInstallation,
      member: { id: batchTarget.value.id, account: batchTarget.value.account },
      usageTemplate,
      catalogKey: 'regression-catalog',
      tagKey: 'regression-tag',
      originalMeta,
      onDirectGrantCreated(op) {
        directRecord = {
          kind: 'member-access-retirement',
          phase: 'created',
          accountId: batchTarget.value.id,
          installation,
          assignmentId: op.assignmentId,
          active: true,
          origin: h.admin.origin,
          actorIdentity: structuredClone(h.admin.identity),
          commands: [{ outcome: 'confirmed', completed: op }],
        };
        h.state.resources.push(directRecord);
        h.persist();
      },
    });
  } finally {
    if (directRecord && directRecord.phase !== 'deleted') {
      await authority.retireAccess(h, directRecord);
    }
    await h.api(h.admin, 'POST', `${panelBase}installations/${installation.id}/template-associations`, {
      items: [{ templateKey: usageTemplate.key, mode: 'remove', accessLevel: 'viewer' }],
      autoSync: true,
    });
    await h.api(h.admin, 'PUT', `${panelBase}installations/${installation.id}/access-metadata`, originalMeta);
  }
}
handleF006005.transport = 'owner-api';

async function handleF006006(h) {
  const f = await delivery.fixture(h);
  const ns = h.admin.identity.namespace || 'panel';
  const base = casBase(ns);
  const installation = f.installations[0];
  const templates = await h.directory(h.admin, base + 'role-templates/');
  const usageRoleRefs = resolveUsageRoleRefs(h, templates);
  const usageTemplate = await h.create(base + 'role-templates/', {
    key: `${h.state.prefix}-s3-tpl`,
    name: 'S3自动分派回归模板',
    description: 'S3 auto-grant rule regression usage template',
    scene: 'usage',
    subjectType: 'account',
    status: 2,
    roleRefs: usageRoleRefs,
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

function validateDeclaredTiersAutoGrantRule(rule) {
  if (!rule || rule.grantMode !== 'declared-tiers') {
    return { ok: false, reason: 'grantMode must be declared-tiers' };
  }
  if (rule.matchRuntimeType !== 'packaged-runtime') {
    return { ok: false, reason: 'declared-tiers requires matchRuntimeType=packaged-runtime' };
  }
  if (String(rule.grantAccessLevel || '').trim() !== '') {
    return { ok: false, reason: 'declared-tiers must not set grantAccessLevel' };
  }
  if (Array.isArray(rule.grantRoleKeys) && rule.grantRoleKeys.length > 0) {
    return { ok: false, reason: 'declared-tiers must not set grantRoleKeys' };
  }
  if (
    !Array.isArray(rule.targetTemplateKeys) ||
    rule.targetTemplateKeys.length === 0 ||
    rule.targetTemplateKeys.some(k => !DEFAULT_APP_TEMPLATE_KEYS.includes(k))
  ) {
    return { ok: false, reason: 'declared-tiers targetTemplateKeys must be built-in default template tiers' };
  }
  if (!hasAnyAutoGrantMatchDimension(rule)) {
    return { ok: false, reason: 'at least one match dimension is required' };
  }
  return { ok: true, reason: '' };
}

async function verifyDeclaredTiersAutoGrantS3(h, ctx) {
  const {
    admin,
    installation,
    targetTemplateKeys = ['app-usage-viewer', 'app-usage-operator', 'app-usage-manager'],
    expectedBindings = null,
    forbiddenRoleKeys = ['license-admin', 'license-auditor'],
    applyExisting = true,
    onRuleCreated,
  } = ctx;
  const rulesRoute = panelBase + 'auto-grant-rules/';
  const baseValid = {
    key: `${h.state.prefix}-declared-tiers`,
    name: '原生应用按声明档位自动授权回归规则',
    description: 'declared-tiers S3 regression',
    enabled: true,
    matchRuntimeType: 'packaged-runtime',
    matchCatalogs: [],
    matchTags: [],
    matchApplicationUuids: [],
    targetTemplateKeys,
    grantMode: 'declared-tiers',
    grantAccessLevel: '',
    grantRoleKeys: [],
    autoSync: true,
  };
  const validCheck = validateDeclaredTiersAutoGrantRule(baseValid);
  h.check('Helper accepts valid declared-tiers rule payload', validCheck.ok, validCheck);

  const negativeCases = [
    ['non-packaged runtime', { ...baseValid, key: `${h.state.prefix}-dt-model`, matchRuntimeType: 'model-driven' }],
    ['non-empty grantRoleKeys', { ...baseValid, key: `${h.state.prefix}-dt-roles`, grantRoleKeys: ['license-customer'] }],
    ['non-empty grantAccessLevel', { ...baseValid, key: `${h.state.prefix}-dt-level`, grantAccessLevel: 'viewer' }],
    ['non-tier targetTemplateKey', { ...baseValid, key: `${h.state.prefix}-dt-custom`, targetTemplateKeys: ['custom-usage'] }],
  ];
  for (const [label, invalidPayload] of negativeCases) {
    h.check(`Helper rejects declared-tiers ${label}`, !validateDeclaredTiersAutoGrantRule(invalidPayload).ok, invalidPayload);
    const res = await h.api(admin, 'POST', rulesRoute, invalidPayload);
    h.check(`Server rejects declared-tiers ${label}`, isValidationRefusal(res), res);
  }

  const createdRes = await h.api(admin, 'POST', rulesRoute, baseValid);
  h.check('Valid declared-tiers rule creation succeeds',
    h.good(createdRes) && createdRes.data?.value?.id > 0 && createdRes.data?.value?.grantMode === 'declared-tiers',
    createdRes);
  const rule = createdRes.data.value;
  if (onRuleCreated) onRuleCreated(rule);

  const dryRunRes = await h.ok(admin, 'POST', `${rulesRoute}dry-run`, baseValid);
  h.check('declared-tiers dry-run returns matchedInstallations and affectedTemplates',
    Array.isArray(dryRunRes.value?.matchedInstallations) &&
    Array.isArray(dryRunRes.value?.affectedTemplates) &&
    targetTemplateKeys.every(tk => dryRunRes.value.affectedTemplates.some(t => t.templateKey === tk)),
    dryRunRes.value);

  if (installation) {
    const matched = (dryRunRes.value?.matchedInstallations || []).find(i => i.installationId === installation.id);
    h.check('declared-tiers dry-run matches target packaged installation', Boolean(matched), dryRunRes.value);
    const planned = Array.isArray(matched?.plannedBindings) ? matched.plannedBindings : [];
    const leaked = [];
    for (const pb of planned) {
      for (const rk of pb.roleKeys || []) {
        if (forbiddenRoleKeys.includes(rk)) leaked.push(`${pb.templateKey}:${rk}`);
      }
    }
    h.check('declared-tiers dry-run excludes forbidden platform roles', leaked.length === 0, { leaked, planned });
    if (expectedBindings) {
      const actualMap = {};
      for (const pb of planned) {
        actualMap[pb.templateKey] = [...(pb.roleKeys || [])].sort();
      }
      const expectedMap = {};
      for (const [tk, rks] of Object.entries(expectedBindings)) {
        expectedMap[tk] = [...rks].sort();
      }
      h.check('declared-tiers dry-run plannedBindings match expected role tiers',
        same(actualMap, expectedMap), { actualMap, expectedMap });
    }

    if (applyExisting) {
      const applyRes = await h.ok(admin, 'POST', `${rulesRoute}${rule.id}/apply-existing`, {});
      const item = (applyRes.value?.results || []).find(r => r.installationId === installation.id);
      const expectedSucceeded = expectedBindings ? Object.keys(expectedBindings) : targetTemplateKeys;
      h.check('declared-tiers apply-existing succeeds for matched installation tiers',
        Boolean(item) &&
        (!Array.isArray(item.failed) || item.failed.length === 0) &&
        expectedSucceeded.every(tk => (item.succeeded || []).includes(tk)),
        applyRes.value);
    }
  }
  return { rule, dryRun: dryRunRes.value };
}

module.exports = {
  DEFAULT_APP_TEMPLATE_KEYS,
  DEFAULT_APP_TEMPLATE_SCENES,
  ROLE_TEMPLATE_PARAM_KEYS,
  isValidationRefusal,
  isReferenceConflictRefusal,
  isForbiddenOrUnauthorized,
  buildRoleTemplateParam,
  resolveUsageRoleRefs,
  resolveManagementRoleRefs,
  isValidClaimPath,
  hasAnyAutoGrantMatchDimension,
  validateDeclaredTiersAutoGrantRule,
  verifyDefaultAppTemplates,
  assertPostInstallReceiptContract,
  verifyAccountGroupLifecycle,
  verifyRegistrationAndFederationS1,
  verifyCatalogTagS2AndBatch,
  verifyAutoGrantAndPostInstallS3,
  verifyDeclaredTiersAutoGrantS3,
  handlers: {
    'F005-005': handleF005005,
    'F002-005': handleF002005,
    'F006-005': handleF006005,
    'F006-006': handleF006006,
  },
};
