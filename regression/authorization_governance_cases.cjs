// Phase 2-4 + v2.0 converged application authorization governance regression cases.
// Covers flat account groups, 4 editable namespace default templates,
// S1 registration & federation claim mapping, S2 catalog/tag dynamic scopes
// (incl. runtimeType) and bidirectional batch assignment, removal of legacy
// auto-grant rules, tierRoleBindings validation, and post-install receipt contracts.
const { isDeepStrictEqual: same } = require('node:util');
const delivery = require('./delivery_cases.cjs');
const authority = require('./application_authority_cases.cjs');
const {
  PORTAL_BASIC_KEYS,
  portalBasicProfileSet,
  BUILTIN_MGMT_CATALOG_KEY,
  BUILTIN_MGMT_SUPPORT_KEY,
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
  const preferred = [BUILTIN_MGMT_CATALOG_KEY, BUILTIN_MGMT_SUPPORT_KEY]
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

const VALID_TIER_KEYS = Object.freeze(['viewer', 'editor', 'manager']);

function validateTierRoleBindings(tierRoleBindings, roles = [], options = {}) {
  const { hasPortalEntry = true } = options;
  if (!tierRoleBindings || typeof tierRoleBindings !== 'object' || Array.isArray(tierRoleBindings)) {
    return { ok: false, reason: 'tierRoleBindings must be an object' };
  }
  const entries = Object.entries(tierRoleBindings);
  if (!hasPortalEntry && entries.length > 0) {
    return { ok: false, reason: 'non-portal package must not declare tierRoleBindings' };
  }
  const roleByKey = new Map((roles || []).filter(Boolean).map(r => [r.key, r]));
  for (const [tier, roleKey] of entries) {
    if (!VALID_TIER_KEYS.includes(tier)) {
      return { ok: false, reason: `unsupported tier key: ${tier}` };
    }
    if (typeof roleKey !== 'string' || !roleKey.trim()) {
      return { ok: false, reason: `tier ${tier} requires non-empty roleKey` };
    }
    if (roleByKey.size > 0) {
      const role = roleByKey.get(roleKey);
      if (!role) return { ok: false, reason: `unknown roleKey: ${roleKey}` };
      if (role.scene !== 'usage') return { ok: false, reason: `role ${roleKey} must have scene=usage` };
      if (role.humanAssignable !== true) return { ok: false, reason: `role ${roleKey} must be humanAssignable` };
      if (role.namespaceMode !== 'namespace') return { ok: false, reason: `role ${roleKey} must have namespaceMode=namespace` };
      if (Array.isArray(role.subjectKinds) && !role.subjectKinds.includes('human')) {
        return { ok: false, reason: `role ${roleKey} must support human subjectKind` };
      }
    }
  }
  return { ok: true, reason: '' };
}

function isRouteRemovedResponse(response) {
  if (!response) return false;
  if ([404, 405, 410].includes(response.status)) return true;
  if (response.status === 200 && response.data?.error?.code === 2) return true;
  return false;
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

  // T08 negative: registration profile must reject retired accessProfileKeys field.
  const retiredFieldReg = await h.api(admin, 'POST', regProfilesRoute, {
    key: `${h.state.prefix}-reg-bad-retired`,
    name: '已退役字段拒绝测试',
    description: 'must be refused',
    accessProfileKeys: [usageTemplate.key],
    groupKeys: [safeUsageGroup.key],
    status: 2,
  });
  h.check('Registration profile rejects retired accessProfileKeys field (T08)',
    isValidationRefusal(retiredFieldReg), retiredFieldReg);

  // T08 negative: registration profile must reject group containing operations/management templates.
  if (privilegedGroup) {
    const badReg = await h.api(admin, 'POST', regProfilesRoute, {
      key: `${h.state.prefix}-reg-bad-priv`,
      name: '高危组拒绝测试',
      description: 'must be refused',
      groupKeys: [privilegedGroup.key],
      status: 2,
    });
    h.check('Registration profile rejects account group with operations/management templates (T08)',
      isValidationRefusal(badReg), badReg);
  }

  // T08 positive: registration profile accepts pure-usage group only.
  const goodRegPayload = {
    key: `${h.state.prefix}-reg-custom-usage`,
    name: '自定义应用注册档案',
    description: 'pure usage group only',
    groupKeys: [safeUsageGroup.key],
    status: 2,
  };
  const goodRegRes = await h.api(admin, 'POST', regProfilesRoute, goodRegPayload);
  h.check('Registration profile accepts pure-usage group (T08)',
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

async function verifyAutoGrantRemovedAndTierBindings(h, ctx = {}) {
  const { admin = h.admin } = ctx;
  const legacyRoute = panelBase + 'auto-grant-rules/';
  const getRes = await h.api(admin, 'GET', legacyRoute);
  h.check('Legacy auto-grant-rules GET route is removed in v2.0',
    isRouteRemovedResponse(getRes), getRes);
  const postRes = await h.api(admin, 'POST', legacyRoute, {
    key: `${h.state.prefix}-legacy-auto-grant`,
    name: 'legacy probe',
    enabled: true,
    matchRuntimeType: 'packaged-runtime',
    targetTemplateKeys: ['app-usage-viewer'],
  });
  h.check('Legacy auto-grant-rules POST route is removed in v2.0',
    isRouteRemovedResponse(postRes), postRes);

  const sampleRoles = [
    { key: 'license-viewer', scene: 'usage', humanAssignable: true, namespaceMode: 'namespace', subjectKinds: ['human'] },
    { key: 'license-customer', scene: 'usage', humanAssignable: true, namespaceMode: 'namespace', subjectKinds: ['human'] },
    { key: 'license-admin', scene: 'operations', humanAssignable: true, namespaceMode: 'platform', subjectKinds: ['human'] },
  ];
  h.check('tierRoleBindings accepts valid usage+human+namespace bindings',
    validateTierRoleBindings({ viewer: 'license-viewer', editor: 'license-customer', manager: 'license-customer' }, sampleRoles).ok);
  h.check('tierRoleBindings rejects platform/operations roles',
    !validateTierRoleBindings({ manager: 'license-admin' }, sampleRoles).ok);
  h.check('tierRoleBindings rejects non-portal packages',
    !validateTierRoleBindings({ viewer: 'license-viewer' }, sampleRoles, { hasPortalEntry: false }).ok);

  if (ctx.postInstallReceipt) {
    assertPostInstallReceiptContract(h, ctx.postInstallReceipt, ctx.expectedFrozenBindings);
  }
  return { removed: true };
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
  await verifyAutoGrantRemovedAndTierBindings(h, { admin: h.admin });
}
handleF006006.transport = 'owner-api';

module.exports = {
  DEFAULT_APP_TEMPLATE_KEYS,
  DEFAULT_APP_TEMPLATE_SCENES,
  ROLE_TEMPLATE_PARAM_KEYS,
  VALID_TIER_KEYS,
  isValidationRefusal,
  isReferenceConflictRefusal,
  isForbiddenOrUnauthorized,
  isRouteRemovedResponse,
  buildRoleTemplateParam,
  resolveUsageRoleRefs,
  resolveManagementRoleRefs,
  isValidClaimPath,
  validateTierRoleBindings,
  verifyDefaultAppTemplates,
  assertPostInstallReceiptContract,
  verifyAccountGroupLifecycle,
  verifyRegistrationAndFederationS1,
  verifyCatalogTagS2AndBatch,
  verifyAutoGrantRemovedAndTierBindings,
  handlers: {
    'F005-005': handleF005005,
    'F002-005': handleF002005,
    'F006-005': handleF006005,
    'F006-006': handleF006006,
  },
};
