const { test } = require('node:test');
const assert = require('node:assert/strict');
const profiles = require('./platform_profiles.cjs');

function buildTemplates(specs) {
  return specs.map(spec => ({
    key: spec.key,
    kind: 'system-profile',
    systemManaged: true,
    status: 2,
    scene: spec.scene,
    subjectType: spec.subjectType,
    roleRefs: [{ module: '/modules/kernel/runner', key: 'probe-' + spec.key }],
    applicationAccess: spec.applicationAccess,
  }));
}

test('exported v2.0 converged profile keys exclude legacy keys and cover all 20 specs', () => {
  const values = [
    profiles.PLATFORM_OPS_NAMESPACE_KEY,
    profiles.PLATFORM_OPS_RUNTIME_KEY,
    profiles.PLATFORM_OPS_DEPLOYMENT_KEY,
    profiles.PLATFORM_OPS_LOGGING_KEY,
    profiles.BUILTIN_OPS_IDENTITY_KEY,
    profiles.BUILTIN_OPS_AUTHORIZATION_KEY,
    profiles.BUILTIN_OPS_ACCESS_CHANNELS_KEY,
    profiles.BUILTIN_OPS_SETTINGS_KEY,
    profiles.BUILTIN_OPS_AUDIT_KEY,
    profiles.BUILTIN_MGMT_APP_AUTHORING_KEY,
    profiles.BUILTIN_MGMT_APP_DELIVERY_KEY,
    profiles.BUILTIN_MGMT_CATALOG_KEY,
    profiles.BUILTIN_MGMT_SERVICES_KEY,
    profiles.BUILTIN_MGMT_SUPPORT_KEY,
    profiles.BUILTIN_MGMT_FILES_VIEWER_KEY,
    profiles.BUILTIN_MGMT_FILES_MANAGER_KEY,
    profiles.BUILTIN_PORTAL_BASE_KEY,
    profiles.BUILTIN_PORTAL_SERVICES_KEY,
    profiles.BUILTIN_PORTAL_SELF_FILES_KEY,
    profiles.BUILTIN_SERVICE_ENDPOINT_KEY,
    ...profiles.PORTAL_BASIC_KEYS,
    ...profiles.PORTAL_TENANT_BASE_KEYS,
  ];
  for (const key of values) {
    assert.equal(profiles.REMOVED_LEGACY_PROFILE_KEYS.includes(key), false, 'unexpected legacy key: ' + key);
  }
  assert.equal(profiles.CORE_PLATFORM_PROFILE_SPECS.length, 17);
  assert.equal(profiles.MAGICFILE_PROFILE_SPECS.length, 3);
  assert.equal(profiles.PLATFORM_PROFILE_SPECS.length, 20);
  assert.deepEqual(profiles.PORTAL_BASIC_KEYS, [
    'builtin-portal-base',
    'builtin-portal-services',
  ]);
  assert.deepEqual(profiles.PORTAL_TENANT_BASE_KEYS, [
    'builtin-portal-base',
    'builtin-portal-services',
  ]);
});

test('validatePlatformSystemProfiles verifies default vs tenant catalogs, 3 conditional magicFile profiles, and fails closed on drift', () => {
  const defaultWithFiles = buildTemplates(profiles.expectedPlatformProfiles([], { namespaceClass: 'default', requireMagicFile: true }));
  assert.equal(defaultWithFiles.length, 20);
  assert.equal(profiles.validatePlatformSystemProfiles(defaultWithFiles, { namespaceClass: 'default', requireMagicFile: true }).ok, true);

  const defaultWithoutFiles = buildTemplates(profiles.expectedPlatformProfiles([], { namespaceClass: 'default', requireMagicFile: false }));
  assert.equal(defaultWithoutFiles.length, 17);
  assert.equal(profiles.validatePlatformSystemProfiles(defaultWithoutFiles, { namespaceClass: 'default', requireMagicFile: false }).ok, true);

  const tenantWithoutFiles = buildTemplates(profiles.expectedPlatformProfiles([], { namespaceClass: 'tenant', requireMagicFile: false }));
  assert.equal(tenantWithoutFiles.length, 13);
  assert.equal(profiles.validatePlatformSystemProfiles(tenantWithoutFiles, { namespaceClass: 'tenant' }).ok, true);

  const tenantWithFiles = buildTemplates(profiles.expectedPlatformProfiles([], { namespaceClass: 'tenant', requireMagicFile: true }));
  assert.equal(tenantWithFiles.length, 16);
  assert.equal(profiles.validatePlatformSystemProfiles(tenantWithFiles, { namespaceClass: 'tenant', requireMagicFile: true }).ok, true);

  // Partial magicFile projection (only 1 of 3) fails closed in auto-detect mode.
  const partial = [...tenantWithoutFiles, ...buildTemplates([profiles.MAGICFILE_PROFILE_SPECS[0]])];
  const partialResult = profiles.validatePlatformSystemProfiles(partial, { namespaceClass: 'tenant' });
  assert.equal(partialResult.ok, false);
  assert.equal(partialResult.partialMagicFile, true);
  assert.equal(partialResult.missing.length, 2);

  // Legacy key fails validation.
  const withLegacy = [...tenantWithFiles, ...buildTemplates([{ key: 'portal-usage-core', scene: 'usage', subjectType: 'account', applicationAccess: [] }])];
  const legacyResult = profiles.validatePlatformSystemProfiles(withLegacy, { namespaceClass: 'tenant' });
  assert.equal(legacyResult.ok, false);
  assert.deepEqual(legacyResult.presentLegacy, ['portal-usage-core']);

  // Default-only profile leaked into tenant fails validation.
  const leakedDefault = [...tenantWithoutFiles, ...buildTemplates([profiles.CORE_PLATFORM_PROFILE_SPECS[0]])];
  const leakResult = profiles.validatePlatformSystemProfiles(leakedDefault, { namespaceClass: 'tenant' });
  assert.equal(leakResult.ok, false);
  assert.deepEqual(leakResult.excludedDefaultOnly, ['platform-ops-namespace']);

  // Non-empty applicationAccess on any system profile fails validation.
  const mutated = structuredClone(tenantWithoutFiles);
  const portalSpec = mutated.find(t => t.key === 'builtin-portal-base');
  portalSpec.applicationAccess = [{ targetType: 'all', accessLevel: 'editor' }];
  const mismatchResult = profiles.validatePlatformSystemProfiles(mutated, { namespaceClass: 'tenant' });
  assert.equal(mismatchResult.ok, false);
  assert.equal(mismatchResult.mismatched[0].key, 'builtin-portal-base');
});

test('dedupRoleRefs preserves first-seen order and strips duplicates/extra fields', () => {
  const result = profiles.dedupRoleRefs([
    { module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer', extra: 1 },
    { module: '/modules/kernel/runner', key: 'portal-service-invoker' },
    { module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer' },
    null,
    { module: '', key: 'missing' },
  ]);
  assert.deepEqual(result, [
    { module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer' },
    { module: '/modules/kernel/runner', key: 'portal-service-invoker' },
  ]);
});

test('portalBasicProfileSet requires complete enabled account usage profiles and filters invalid ones', () => {
  const base = [
    {
      key: 'builtin-portal-services',
      systemManaged: true,
      subjectType: 'account',
      scene: 'usage',
      status: 2,
      roleRefs: [
        { module: '/modules/kernel/runner', key: 'portal-service-catalog-viewer' },
        { module: '/modules/kernel/runner', key: 'portal-service-invoker' },
      ],
    },
    {
      key: 'builtin-portal-base',
      systemManaged: true,
      subjectType: 'account',
      scene: 'usage',
      status: 2,
      roleRefs: [
        { module: '/modules/kernel/runner', key: 'usage-panel-profile-viewer' },
        { module: '/modules/kernel/runner', key: 'portal-app-catalog-viewer' },
      ],
    },
  ];
  const full = profiles.portalBasicProfileSet(base);
  assert.equal(full.complete, true);
  assert.equal(full.templates.map(t => t.key).join(','), 'builtin-portal-base,builtin-portal-services');
  assert.equal(full.roleRefs.length, 4);

  const missingOne = profiles.portalBasicProfileSet(base.slice(0, 1));
  assert.equal(missingOne.complete, false);

  for (const patch of [{ scene: 'management' }, { status: 1 }, { subjectType: 'endpoint' }, { systemManaged: false }, { roleRefs: [] }]) {
    const mutated = structuredClone(base);
    Object.assign(mutated[1], patch);
    assert.equal(profiles.portalBasicProfileSet(mutated).complete, false);
  }
});

test('tenantPortalKeys conditionally includes builtin-portal-self-files when enabled system profile exists', async () => {
  const withFiles = await profiles.tenantPortalKeys({}, 'tenantA', {}, async () => [
    { key: 'builtin-portal-self-files', systemManaged: true, subjectType: 'account', scene: 'usage', status: 2 },
  ]);
  assert.deepEqual(withFiles, [...profiles.PORTAL_TENANT_BASE_KEYS, 'builtin-portal-self-files']);

  const withoutFiles = await profiles.tenantPortalKeys({}, 'tenantA', {}, async () => []);
  assert.deepEqual(withoutFiles, profiles.PORTAL_TENANT_BASE_KEYS);
});
