const assert = require('node:assert/strict');
const vm = require('node:vm');
const {
  safeError,
  readJsonBody,
  extractSessionNamespace,
  checkSubscriptionAPIKeyPolicy,
  buildPolicyCheckExpression,
  buildPolicyCheckError,
} = require('./live-api-key-first-call.cjs');

const STAGE = 'check subscription API key policy';

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body;
    },
  };
}

function invalidJsonResponse(status) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      throw new SyntaxError('Unexpected token');
    },
  };
}

function makeFetch(routes) {
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    const handler = routes[url];
    if (!handler) {
      throw new Error(`Unexpected fetch URL: ${url}`);
    }
    return typeof handler === 'function' ? handler() : handler;
  };
  return { fetchImpl, calls };
}

async function runBoth(routes, serviceId = '42') {
  const direct = makeFetch(routes);
  const directResult = await checkSubscriptionAPIKeyPolicy(direct.fetchImpl, serviceId);

  const viaVm = makeFetch(routes);
  const expr = buildPolicyCheckExpression(serviceId);
  const vmResult = await vm.runInNewContext(expr, {
    fetch: viaVm.fetchImpl,
    AbortSignal,
  });

  // CDP returnByValue serializes values across realms before returning to Node.
  assert.deepEqual(JSON.parse(JSON.stringify(vmResult)), directResult);
  assert.deepEqual(viaVm.calls, direct.calls);
  return { result: directResult, calls: direct.calls };
}

async function main() {
  // 1. Requiring the module must not exit or eagerly load ws (validated by reaching here).
  assert.equal(typeof safeError, 'function');
  assert.equal(typeof readJsonBody, 'function');

  // 2. extractSessionNamespace against real appSessionContext payloads.
  const fullSession = {
    value: {
      account: {
        id: 101,
        account: 't001-admin',
        displayName: 'T001 Admin',
        email: 'admin@t001.local.vpc',
        subject: 'account:101',
      },
      homeNamespace: 'panel',
      activeNamespace: 't001',
      availableNamespaces: ['panel', 't001'],
      canSwitchNamespace: true,
      contextVersion: 2,
    },
  };
  assert.equal(extractSessionNamespace(fullSession), 't001');
  assert.equal(extractSessionNamespace({ value: { activeNamespace: '   ', homeNamespace: 't001' } }), 't001');
  assert.equal(extractSessionNamespace({ value: { namespace: 't001' } }), '');
  assert.equal(extractSessionNamespace({ value: null }), '');
  assert.equal(extractSessionNamespace(null), '');

  // 3. Enabled policy via real appSessionContext + CAS oauth/server.
  {
    const { result, calls } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(200, {
        value: { namespace: 't001', enabled: false, subscriptionAPIKeyEnabled: true, version: 3 },
      }),
    });
    assert.deepEqual(calls, [
      '/api/v1/web/session/',
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server',
    ]);
    assert.deepEqual(result, {
      ok: true,
      namespace: 't001',
      subscriptionAPIKeyEnabled: true,
      source: 'cas-oauth-server',
    });
  }

  // 4. Disabled policy via CAS oauth/server maps to SubscriptionAPIKeyDisabled.
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(200, {
        value: { namespace: 't001', enabled: false, subscriptionAPIKeyEnabled: false, version: 2 },
      }),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      subscriptionAPIKeyEnabled: false,
      reason: 'subscription-api-key-disabled',
      source: 'cas-oauth-server',
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyDisabled');
    assert.equal(err.reason, 'subscription-api-key-disabled');
    assert.equal(err.namespace, 't001');
    assert.equal(err.subscriptionAPIKeyEnabled, false);
    assert.equal(err.source, 'cas-oauth-server');
    assert.match(err.remediation, /PUT \/api\/v1\/web\/proxy\/cas\/namespaces\/t001\/oauth\/server/);
  }

  // 5. Missing namespace (including legacy-only value.namespace) maps to PolicyCheckFailed, not Disabled.
  {
    const { result, calls } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, {
        value: { activeNamespace: '', homeNamespace: '', namespace: 't001' },
      }),
    });
    assert.deepEqual(calls, ['/api/v1/web/session/']);
    assert.deepEqual(result, { ok: false, reason: 'missing-namespace', status: 200 });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.reason, 'missing-namespace');
    assert.equal(err.status, 200);
    assert.equal(err.subscriptionAPIKeyEnabled, null);
    assert.match(err.remediation, /activeNamespace/);
  }

  // 6. CAS HTTP 500 with business error preserves status/reason and redacts secrets.
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(500, {
        error: { code: 6, message: 'internal failure sk_secret123456' },
      }),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      reason: 'policy-query-failed',
      status: 500,
      error: { code: 6, message: 'internal failure [redacted]' },
      invalidJSON: false,
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.reason, 'policy-query-failed');
    assert.equal(err.status, 500);
    assert.deepEqual(err.error, { code: 6, message: 'internal failure [redacted]' });
    assert.equal(err.subscriptionAPIKeyEnabled, null);
  }

  // 7. CAS HTTP 200 invalid JSON preserves invalidJSON and status.
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': invalidJsonResponse(200),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      reason: 'policy-query-failed',
      status: 200,
      error: null,
      invalidJSON: true,
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.reason, 'policy-query-failed');
    assert.equal(err.status, 200);
    assert.equal(err.invalidJSON, true);
    assert.equal(Object.hasOwn(err, 'error'), false);
  }

  // 8. CAS HTTP 200 missing subscriptionAPIKeyEnabled field maps to invalid-policy-response.
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(200, {
        value: { namespace: 't001', enabled: true, version: 1 },
      }),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      status: 200,
      reason: 'invalid-policy-response',
      source: 'cas-oauth-server',
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.reason, 'invalid-policy-response');
    assert.equal(err.status, 200);
    assert.equal(err.source, 'cas-oauth-server');
  }

  // 9. Session query HTTP 401/error maps to session-query-failed preserving status and error.
  {
    const { result, calls } = await runBoth({
      '/api/v1/web/session/': jsonResponse(401, {
        error: { code: 11, message: 'session expired' },
      }),
    });
    assert.deepEqual(calls, ['/api/v1/web/session/']);
    assert.deepEqual(result, {
      ok: false,
      reason: 'session-query-failed',
      status: 401,
      invalidJSON: false,
      error: { code: 11, message: 'session expired' },
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.reason, 'session-query-failed');
    assert.equal(err.status, 401);
    assert.deepEqual(err.error, { code: 11, message: 'session expired' });
  }

  // 10. Ordinary portal user: CAS 403/PermissionDenied falls back to portal service credentials.
  const fallbackUrl = '/api/v1/web/proxy/portal/service/credentials/?service=42&_pageNum=1&_pageSize=1';
  {
    const { result, calls } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(403, {
        error: { code: 22, message: 'permission denied' },
      }),
      [fallbackUrl]: jsonResponse(200, { values: [], subscriptionAPIKeyEnabled: true }),
    });
    assert.deepEqual(calls, [
      '/api/v1/web/session/',
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server',
      fallbackUrl,
    ]);
    assert.deepEqual(result, {
      ok: true,
      namespace: 't001',
      subscriptionAPIKeyEnabled: true,
      source: 'portal-service-credentials',
    });
  }
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(200, {
        error: { code: 22, message: 'permission denied' },
      }),
      [fallbackUrl]: jsonResponse(200, { values: [], subscriptionAPIKeyEnabled: false }),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      subscriptionAPIKeyEnabled: false,
      reason: 'subscription-api-key-disabled',
      source: 'portal-service-credentials',
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyDisabled');
    assert.equal(err.source, 'portal-service-credentials');
    assert.equal(err.subscriptionAPIKeyEnabled, false);
  }
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(403, {
        error: { code: 12, message: 'forbidden' },
      }),
      [fallbackUrl]: jsonResponse(500, { error: { code: 6, message: 'portal down' } }),
    });
    assert.deepEqual(result, {
      ok: false,
      namespace: 't001',
      reason: 'policy-query-failed',
      status: 403,
      error: { code: 12, message: 'forbidden' },
      invalidJSON: false,
      fallbackStatus: 500,
      fallbackError: { code: 6, message: 'portal down' },
      fallbackInvalidJSON: false,
    });
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.status, 403);
    assert.deepEqual(err.error, { code: 12, message: 'forbidden' });
    assert.equal(err.fallbackStatus, 500);
    assert.deepEqual(err.fallbackError, { code: 6, message: 'portal down' });
  }
  {
    const { result } = await runBoth({
      '/api/v1/web/session/': jsonResponse(200, fullSession),
      '/api/v1/web/proxy/cas/namespaces/t001/oauth/server': jsonResponse(403, {
        error: { code: 22, message: 'permission denied' },
      }),
      [fallbackUrl]: jsonResponse(200, { values: [] }),
    });
    assert.equal(result.ok, false);
    assert.equal(result.reason, 'policy-query-failed');
    assert.equal(result.status, 403);
    assert.equal(result.fallbackStatus, 200);
    const err = buildPolicyCheckError(STAGE, result);
    assert.equal(err.errorType, 'SubscriptionAPIKeyPolicyCheckFailed');
    assert.equal(err.status, 403);
    assert.equal(err.fallbackStatus, 200);
  }

  console.log('live-api-key-first-call policy check tests passed.');
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
