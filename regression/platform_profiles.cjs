// Shared converged v2.0 platform profile keys and catalog validators aligned with
// Runner's PlatformSystemAccessProfiles (Policy v5.0.0: 17 core + 3 conditional magicFile = 20).
// Zero applicationAccess defaults live on system profiles. No legacy aliases.
const PLATFORM_OPS_NAMESPACE_KEY = 'platform-ops-namespace';
const PLATFORM_OPS_RUNTIME_KEY = 'platform-ops-runtime';
const PLATFORM_OPS_DEPLOYMENT_KEY = 'platform-ops-deployment';
const PLATFORM_OPS_LOGGING_KEY = 'platform-ops-logging';
const BUILTIN_OPS_IDENTITY_KEY = 'builtin-ops-identity';
const BUILTIN_OPS_AUTHORIZATION_KEY = 'builtin-ops-authorization';
const BUILTIN_OPS_ACCESS_CHANNELS_KEY = 'builtin-ops-access-channels';
const BUILTIN_OPS_SETTINGS_KEY = 'builtin-ops-settings';
const BUILTIN_OPS_AUDIT_KEY = 'builtin-ops-audit';
const BUILTIN_MGMT_APP_AUTHORING_KEY = 'builtin-mgmt-app-authoring';
const BUILTIN_MGMT_APP_DELIVERY_KEY = 'builtin-mgmt-app-delivery';
const BUILTIN_MGMT_CATALOG_KEY = 'builtin-mgmt-catalog';
const BUILTIN_MGMT_SERVICES_KEY = 'builtin-mgmt-services';
const BUILTIN_MGMT_SUPPORT_KEY = 'builtin-mgmt-support';
const BUILTIN_MGMT_FILES_VIEWER_KEY = 'builtin-mgmt-files-viewer';
const BUILTIN_MGMT_FILES_MANAGER_KEY = 'builtin-mgmt-files-manager';
const BUILTIN_PORTAL_BASE_KEY = 'builtin-portal-base';
const BUILTIN_PORTAL_SERVICES_KEY = 'builtin-portal-services';
const BUILTIN_PORTAL_SELF_FILES_KEY = 'builtin-portal-self-files';
const BUILTIN_SERVICE_ENDPOINT_KEY = 'builtin-service-endpoint';

const REMOVED_LEGACY_PROFILE_KEYS = [
  'platform-operations-owner',
  'tenant-security-admin',
  'builtin-management-owner',
  'portal-basic-user',
  'portal-user',
  'tenant-ops-accounts',
  'tenant-ops-roles-templates',
  'tenant-ops-credentials',
  'tenant-ops-registration-federation',
  'tenant-ops-audit-metrics',
  'tenant-ops-settings',
  'platform-mgmt-catalog',
  'platform-mgmt-app-authoring',
  'platform-mgmt-app-operations',
  'platform-mgmt-app-access',
  'platform-mgmt-all-apps-manager',
  'platform-mgmt-services',
  'platform-mgmt-support',
  'platform-mgmt-files-viewer',
  'platform-mgmt-files-editor',
  'platform-mgmt-files-manager',
  'portal-usage-core',
  'portal-usage-apps',
  'portal-usage-tenant-apps-editor',
  'portal-usage-services',
  'portal-usage-self-files',
  'portal-usage-service-endpoint',
];

const MAGICFILE_PROFILE_SPECS = [
  { key: BUILTIN_MGMT_FILES_VIEWER_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_FILES_MANAGER_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_PORTAL_SELF_FILES_KEY, scene: 'usage', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
];
const MAGICFILE_PROFILE_KEYS = MAGICFILE_PROFILE_SPECS.map(spec => spec.key);

const CORE_PLATFORM_PROFILE_SPECS = [
  { key: PLATFORM_OPS_NAMESPACE_KEY, scene: 'operations', namespaceClass: 'default', subjectType: 'account', applicationAccess: [] },
  { key: PLATFORM_OPS_RUNTIME_KEY, scene: 'operations', namespaceClass: 'default', subjectType: 'account', applicationAccess: [] },
  { key: PLATFORM_OPS_DEPLOYMENT_KEY, scene: 'operations', namespaceClass: 'default', subjectType: 'account', applicationAccess: [] },
  { key: PLATFORM_OPS_LOGGING_KEY, scene: 'operations', namespaceClass: 'default', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_OPS_IDENTITY_KEY, scene: 'operations', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_OPS_AUTHORIZATION_KEY, scene: 'operations', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_OPS_ACCESS_CHANNELS_KEY, scene: 'operations', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_OPS_SETTINGS_KEY, scene: 'operations', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_OPS_AUDIT_KEY, scene: 'operations', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_APP_AUTHORING_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_APP_DELIVERY_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_CATALOG_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_SERVICES_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_MGMT_SUPPORT_KEY, scene: 'management', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_PORTAL_BASE_KEY, scene: 'usage', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_PORTAL_SERVICES_KEY, scene: 'usage', namespaceClass: 'all', subjectType: 'account', applicationAccess: [] },
  { key: BUILTIN_SERVICE_ENDPOINT_KEY, scene: 'usage', namespaceClass: 'all', subjectType: 'endpoint', applicationAccess: [] },
];

const PLATFORM_PROFILE_SPECS = [...CORE_PLATFORM_PROFILE_SPECS, ...MAGICFILE_PROFILE_SPECS];

const PORTAL_BASIC_KEYS = [BUILTIN_PORTAL_BASE_KEY, BUILTIN_PORTAL_SERVICES_KEY];
const PORTAL_TENANT_BASE_KEYS = [BUILTIN_PORTAL_BASE_KEY, BUILTIN_PORTAL_SERVICES_KEY];

function dedupRoleRefs(refs = []) {
  const seen = new Map();
  for (const ref of refs) {
    if (!ref || !ref.module || !ref.key) continue;
    const identity = `${ref.module}\0${ref.key}`;
    if (!seen.has(identity)) {
      seen.set(identity, { module: ref.module, key: ref.key });
    }
  }
  return [...seen.values()];
}

function normalizeApplicationAccess(items = []) {
  return [...(items || [])]
    .filter(x => x && x.targetType)
    .map(x => {
      const item = { targetType: x.targetType, accessLevel: x.accessLevel };
      if (x.runtimeType) item.runtimeType = x.runtimeType;
      if (x.applicationUuid) item.applicationUuid = x.applicationUuid;
      if (x.catalogKey) item.catalogKey = x.catalogKey;
      if (x.tag) item.tag = x.tag;
      return item;
    })
    .sort((a, b) => {
      const keyA = `${a.targetType}\0${a.runtimeType || ''}\0${a.applicationUuid || a.catalogKey || a.tag || ''}`;
      const keyB = `${b.targetType}\0${b.runtimeType || ''}\0${b.applicationUuid || b.catalogKey || b.tag || ''}`;
      return keyA.localeCompare(keyB);
    });
}

function expectedPlatformProfiles(templates = [], { namespaceClass = 'tenant', requireMagicFile } = {}) {
  const presentKeys = new Set((templates || []).filter(Boolean).map(t => t.key));
  const presentMagicFile = MAGICFILE_PROFILE_KEYS.filter(key => presentKeys.has(key));
  const includeMagicFile =
    requireMagicFile === true
      ? true
      : requireMagicFile === false
        ? false
        : presentMagicFile.length > 0;
  const source = includeMagicFile ? PLATFORM_PROFILE_SPECS : CORE_PLATFORM_PROFILE_SPECS;
  if (namespaceClass === 'all') return [...source];
  return source.filter(spec => spec.namespaceClass === 'all' || spec.namespaceClass === namespaceClass);
}

function validatePlatformSystemProfiles(templates = [], options = {}) {
  const { namespaceClass = 'tenant', requireMagicFile } = options;
  const rows = Array.isArray(templates) ? templates : [];
  const byKey = new Map();
  for (const row of rows) {
    if (row && row.key) byKey.set(row.key, row);
  }
  const presentLegacy = REMOVED_LEGACY_PROFILE_KEYS.filter(key => byKey.has(key));
  const expected = expectedPlatformProfiles(rows, { namespaceClass, requireMagicFile });
  const excludedDefaultOnly =
    namespaceClass === 'tenant'
      ? CORE_PLATFORM_PROFILE_SPECS.filter(spec => spec.namespaceClass === 'default' && byKey.has(spec.key)).map(spec => spec.key)
      : [];
  const missing = [];
  const mismatched = [];
  for (const spec of expected) {
    const actual = byKey.get(spec.key);
    if (!actual) {
      missing.push(spec.key);
      continue;
    }
    const problems = [];
    if (actual.kind !== 'system-profile') problems.push('kind=' + actual.kind);
    if (actual.systemManaged !== true) problems.push('systemManaged=' + actual.systemManaged);
    if (actual.status !== 2) problems.push('status=' + actual.status);
    if (actual.scene !== spec.scene) problems.push('scene=' + actual.scene + '!=' + spec.scene);
    if (actual.subjectType !== spec.subjectType) problems.push('subjectType=' + actual.subjectType + '!=' + spec.subjectType);
    if (!Array.isArray(actual.roleRefs) || actual.roleRefs.length === 0) problems.push('empty roleRefs');
    const actualAccess = JSON.stringify(normalizeApplicationAccess(actual.applicationAccess));
    const expectedAccess = JSON.stringify(normalizeApplicationAccess(spec.applicationAccess));
    if (actualAccess !== expectedAccess) problems.push('applicationAccess=' + actualAccess + '!=' + expectedAccess);
    if (problems.length > 0) mismatched.push({ key: spec.key, problems });
  }
  const presentMagicFile = MAGICFILE_PROFILE_KEYS.filter(key => byKey.has(key));
  const partialMagicFile =
    requireMagicFile === undefined &&
    presentMagicFile.length > 0 &&
    presentMagicFile.length < MAGICFILE_PROFILE_KEYS.length;
  return {
    ok:
      presentLegacy.length === 0 &&
      excludedDefaultOnly.length === 0 &&
      missing.length === 0 &&
      mismatched.length === 0 &&
      !partialMagicFile,
    expectedKeys: expected.map(spec => spec.key),
    presentLegacy,
    excludedDefaultOnly,
    missing,
    mismatched,
    partialMagicFile,
  };
}

function portalBasicProfileSet(templates = []) {
  const byKey = new Map();
  for (const t of templates) {
    if (
      t &&
      PORTAL_BASIC_KEYS.includes(t.key) &&
      t.systemManaged &&
      t.subjectType === 'account' &&
      t.status === 2 &&
      (!t.scene || t.scene === 'usage')
    ) {
      byKey.set(t.key, t);
    }
  }
  const matched = PORTAL_BASIC_KEYS.map(key => byKey.get(key)).filter(Boolean);
  const complete =
    matched.length === PORTAL_BASIC_KEYS.length &&
    matched.every(t => Array.isArray(t.roleRefs) && t.roleRefs.length > 0);
  return {
    keys: [...PORTAL_BASIC_KEYS],
    templates: matched,
    complete,
    roleRefs: dedupRoleRefs(matched.flatMap(t => t.roleRefs || [])),
  };
}

async function tenantPortalKeys(h, namespace, actor = h.admin, listTemplates) {
  const route = '/cas/namespaces/' + namespace + '/role-templates/';
  const rows = listTemplates
    ? await listTemplates(route)
    : h.directory
      ? await h.directory(actor, route)
      : [];
  const hasSelfFiles = rows.some(
    t =>
      t &&
      t.key === BUILTIN_PORTAL_SELF_FILES_KEY &&
      t.systemManaged &&
      t.subjectType === 'account' &&
      t.status === 2 &&
      (!t.scene || t.scene === 'usage'),
  );
  return [...PORTAL_TENANT_BASE_KEYS, ...(hasSelfFiles ? [BUILTIN_PORTAL_SELF_FILES_KEY] : [])];
}

module.exports = {
  PLATFORM_OPS_NAMESPACE_KEY,
  PLATFORM_OPS_RUNTIME_KEY,
  PLATFORM_OPS_DEPLOYMENT_KEY,
  PLATFORM_OPS_LOGGING_KEY,
  BUILTIN_OPS_IDENTITY_KEY,
  BUILTIN_OPS_AUTHORIZATION_KEY,
  BUILTIN_OPS_ACCESS_CHANNELS_KEY,
  BUILTIN_OPS_SETTINGS_KEY,
  BUILTIN_OPS_AUDIT_KEY,
  BUILTIN_MGMT_APP_AUTHORING_KEY,
  BUILTIN_MGMT_APP_DELIVERY_KEY,
  BUILTIN_MGMT_CATALOG_KEY,
  BUILTIN_MGMT_SERVICES_KEY,
  BUILTIN_MGMT_SUPPORT_KEY,
  BUILTIN_MGMT_FILES_VIEWER_KEY,
  BUILTIN_MGMT_FILES_MANAGER_KEY,
  BUILTIN_PORTAL_BASE_KEY,
  BUILTIN_PORTAL_SERVICES_KEY,
  BUILTIN_PORTAL_SELF_FILES_KEY,
  BUILTIN_SERVICE_ENDPOINT_KEY,
  REMOVED_LEGACY_PROFILE_KEYS,
  MAGICFILE_PROFILE_SPECS,
  MAGICFILE_PROFILE_KEYS,
  CORE_PLATFORM_PROFILE_SPECS,
  PLATFORM_PROFILE_SPECS,
  PORTAL_BASIC_KEYS,
  PORTAL_TENANT_BASE_KEYS,
  dedupRoleRefs,
  expectedPlatformProfiles,
  validatePlatformSystemProfiles,
  portalBasicProfileSet,
  tenantPortalKeys,
};
