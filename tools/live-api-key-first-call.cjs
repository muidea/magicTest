// Attach to an explicitly selected, already authenticated browser tab.
// Keys exist only in browser memory; this script saves bounded diagnostics.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

function loadWebSocket() {
  const candidates = [
    path.resolve(__dirname, '../../magicWebPortal/node_modules/ws'),
    path.resolve(__dirname, '../../magicwebportal/node_modules/ws'),
    'ws',
  ];
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (err) {
      if (err?.code !== 'MODULE_NOT_FOUND') throw err;
    }
  }
  throw new Error('WebSocketModuleNotFound');
}

function safeError(e) {
  if (!e) return null;
  return {
    code: e.code,
    message: String(e.message || '')
      .replace(/sk_[A-Za-z0-9_-]+/g, '[redacted]')
      .replace(/[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g, '[redacted]')
      .slice(0, 300),
  };
}

async function readJsonBody(r) {
  try {
    return { json: await r.json() };
  } catch (_) {
    return { invalidJSON: true };
  }
}

function extractSessionNamespace(sessionPayload) {
  const value = sessionPayload?.value;
  if (!value || typeof value !== 'object') return '';
  const active = typeof value.activeNamespace === 'string' ? value.activeNamespace.trim() : '';
  if (active) return active;
  const home = typeof value.homeNamespace === 'string' ? value.homeNamespace.trim() : '';
  return home;
}

async function checkSubscriptionAPIKeyPolicy(fetchImpl, serviceId) {
  const sr = await fetchImpl('/api/v1/web/session/', { signal: AbortSignal.timeout(10000) });
  const sj = await readJsonBody(sr);
  if (!sr.ok || !sj.json || sj.json.error) {
    return {
      ok: false,
      reason: 'session-query-failed',
      status: sr.status,
      invalidJSON: sj.invalidJSON || false,
      error: safeError(sj.json?.error),
    };
  }
  const ns = extractSessionNamespace(sj.json);
  if (!ns) {
    return { ok: false, reason: 'missing-namespace', status: sr.status };
  }
  const pr = await fetchImpl('/api/v1/web/proxy/cas/namespaces/' + encodeURIComponent(ns) + '/oauth/server', {
    signal: AbortSignal.timeout(10000),
  });
  const pj = await readJsonBody(pr);
  if (pr.ok && pj.json && !pj.json.error) {
    const enabled = pj.json?.value?.subscriptionAPIKeyEnabled;
    if (enabled === true) {
      return { ok: true, namespace: ns, subscriptionAPIKeyEnabled: true, source: 'cas-oauth-server' };
    }
    if (enabled === false) {
      return {
        ok: false,
        namespace: ns,
        subscriptionAPIKeyEnabled: false,
        reason: 'subscription-api-key-disabled',
        source: 'cas-oauth-server',
      };
    }
    return {
      ok: false,
      namespace: ns,
      status: pr.status,
      reason: 'invalid-policy-response',
      source: 'cas-oauth-server',
    };
  }
  const permissionDenied = pr.status === 403 || pj.json?.error?.code === 12 || pj.json?.error?.code === 22;
  if (permissionDenied && serviceId) {
    const cr = await fetchImpl(
      '/api/v1/web/proxy/portal/service/credentials/?service=' + encodeURIComponent(String(serviceId)) + '&_pageNum=1&_pageSize=1',
      { signal: AbortSignal.timeout(10000) }
    );
    const cj = await readJsonBody(cr);
    if (cr.ok && cj.json && !cj.json.error && typeof cj.json.subscriptionAPIKeyEnabled === 'boolean') {
      if (cj.json.subscriptionAPIKeyEnabled === true) {
        return {
          ok: true,
          namespace: ns,
          subscriptionAPIKeyEnabled: true,
          source: 'portal-service-credentials',
        };
      }
      return {
        ok: false,
        namespace: ns,
        subscriptionAPIKeyEnabled: false,
        reason: 'subscription-api-key-disabled',
        source: 'portal-service-credentials',
      };
    }
    return {
      ok: false,
      namespace: ns,
      reason: 'policy-query-failed',
      status: pr.status,
      error: safeError(pj.json?.error),
      invalidJSON: pj.invalidJSON || false,
      fallbackStatus: cr.status,
      fallbackError: safeError(cj.json?.error),
      fallbackInvalidJSON: cj.invalidJSON || false,
    };
  }
  return {
    ok: false,
    namespace: ns,
    reason: 'policy-query-failed',
    status: pr.status,
    error: safeError(pj.json?.error),
    invalidJSON: pj.invalidJSON || false,
  };
}

function buildPolicyCheckExpression(serviceId) {
  return `(async()=>{
    ${safeError.toString()}
    ${readJsonBody.toString()}
    ${extractSessionNamespace.toString()}
    ${checkSubscriptionAPIKeyPolicy.toString()}
    return await checkSubscriptionAPIKeyPolicy(fetch, ${JSON.stringify(String(serviceId))});
  })()`;
}

function buildPolicyCheckError(stage, policyCheck) {
  if (policyCheck?.subscriptionAPIKeyEnabled === false) {
    return {
      stage,
      errorType: 'SubscriptionAPIKeyDisabled',
      reason: policyCheck.reason || 'subscription-api-key-disabled',
      namespace: policyCheck.namespace || '',
      subscriptionAPIKeyEnabled: false,
      ...(policyCheck.source ? { source: policyCheck.source } : {}),
      remediation: policyCheck.namespace
        ? `Enable subscriptionAPIKeyEnabled via PUT /api/v1/web/proxy/cas/namespaces/${policyCheck.namespace}/oauth/server with {"accessKind":"subscription-api-key","enabled":true,"expectedVersion":<version>}`
        : 'Enable subscriptionAPIKeyEnabled for the active namespace before issuing subscription API keys',
    };
  }
  const reason = policyCheck?.reason || 'policy-query-failed';
  const entry = {
    stage,
    errorType: 'SubscriptionAPIKeyPolicyCheckFailed',
    reason,
    namespace: policyCheck?.namespace || '',
    subscriptionAPIKeyEnabled: null,
    remediation: reason === 'missing-namespace'
      ? 'Ensure /api/v1/web/session/ returns value.activeNamespace or value.homeNamespace before verifying subscriptionAPIKeyEnabled'
      : 'Verify /api/v1/web/session/ and GET /api/v1/web/proxy/cas/namespaces/<namespace>/oauth/server reachability and authorization before issuing subscription API keys',
  };
  if (policyCheck?.status !== undefined) entry.status = policyCheck.status;
  if (policyCheck?.error != null) entry.error = policyCheck.error;
  if (policyCheck?.invalidJSON) entry.invalidJSON = true;
  if (policyCheck?.source) entry.source = policyCheck.source;
  if (policyCheck?.fallbackStatus !== undefined) entry.fallbackStatus = policyCheck.fallbackStatus;
  if (policyCheck?.fallbackError != null) entry.fallbackError = policyCheck.fallbackError;
  if (policyCheck?.fallbackInvalidJSON) entry.fallbackInvalidJSON = true;
  return entry;
}

const pageHelpers = `
  ${safeError.toString()}
  ${readJsonBody.toString()}
  const read = readJsonBody;
`;

async function main(argv = process.argv.slice(2)) {
  const [debugURL, targetId, service, queryPath, outputFile, countArg = '5'] = argv;
  const count = Number(countArg);
  if (!debugURL || !targetId || !/^\d+$/.test(service || '') ||
      !/^\/api\/v1\/gateway\/services\/[\w-]+\/[\w-]+(?:\?[^#]*)?$/.test(queryPath || '') ||
      !outputFile || !Number.isInteger(count) || count < 1 || count > 100) {
    console.error('Usage: node live-api-key-first-call.cjs DEBUG_URL TARGET_ID SERVICE_ID GET_PATH OUTPUT_JSON [COUNT=5]');
    process.exit(1);
  }
  const WebSocket = loadWebSocket();
  const result = { startedAt: new Date().toISOString(), samples: [], cleanup: [], errors: [] };
  const names = [];
  let ws, session, seq = 0, stage = 'connect';
  const pending = new Map();
  function save() { fs.writeFileSync(outputFile, JSON.stringify(result, null, 2) + '\n', { mode: 0o600 }); }
  function send(method, params = {}, sessionId) {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDPTimeout')); }, 30000);
      pending.set(id, { resolve, reject, timer });
      ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    });
  }
  async function evaluate(expression) {
    const reply = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, session);
    if (reply.exceptionDetails) {
      // Exception descriptions can contain credentials or payloads. Keep only a
      // recognized class; HTTP business errors are separately bounded below.
      const description = reply.exceptionDetails.exception?.description || '';
      const type = description.match(/^(TypeError|SyntaxError|ReferenceError|AbortError|Error)\b/)?.[1] || 'PageException';
      throw new Error(type);
    }
    return reply.result.value;
  }
  try {
    const version = await (await fetch(debugURL + '/json/version', { signal: AbortSignal.timeout(5000) })).json();
    ws = new WebSocket(version.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', () => reject(new Error('CDPConnectError'))); });
    const disconnect = () => {
      for (const p of pending.values()) { clearTimeout(p.timer); p.reject(new Error('CDPDisconnected')); }
      pending.clear();
    };
    ws.on('close', disconnect);
    ws.on('error', disconnect);
    ws.on('message', raw => {
      const m = JSON.parse(raw), p = pending.get(m.id);
      if (!p) return;
      pending.delete(m.id); clearTimeout(p.timer);
      m.error ? p.reject(new Error('CDPProtocolError')) : p.resolve(m.result);
    });
    const targets = await send('Target.getTargets');
    const target = targets.targetInfos.find(t => t.targetId === targetId && t.type === 'page');
    if (!target || !/^https:\/\/[\w-]+\.local\.vpc\//.test(target.url)) throw new Error('InvalidTarget');
    result.origin = new URL(target.url).origin;
    ({ sessionId: session } = await send('Target.attachToTarget', { targetId, flatten: true }));
    stage = 'verify session';
    const valid = await evaluate(`(async()=>{const r=await fetch('/api/v1/web/session/',{signal:AbortSignal.timeout(10000)});const j=await r.json();return r.ok&&!j.error&&!!j.value})()`);
    if (!valid) throw new Error('UnauthenticatedTarget');
    stage = 'check subscription API key policy';
    const policyCheck = await evaluate(buildPolicyCheckExpression(service));
    if (!policyCheck.ok) {
      result.errors.push(buildPolicyCheckError(stage, policyCheck));
      save();
      return;
    }
    for (let i = 0; i < count; i++) {
      const name = 'accept-first-' + crypto.randomBytes(8).toString('hex');
      names.push(name); // Track before issuance: a lost response may still commit.
      stage = 'issue and first call';
      const sample = await evaluate(`(async()=>{${pageHelpers}
        let secret;
        const startedAt=new Date().toISOString();
        try {
          const issued=await fetch('/api/v1/web/proxy/portal/service/credentials/',{method:'POST',headers:{'Content-Type':'application/json'},signal:AbortSignal.timeout(15000),body:JSON.stringify({service:${service},name:${JSON.stringify(name)}})});
          const b=await read(issued),j=b.json;
          if(!issued.ok||!j||j.error||!j.apiKey)return {startedAt,issueStatus:issued.status,issueError:safeError(j?.error),invalidJSON:b.invalidJSON||false,missingKey:!j?.apiKey};
          secret=j.apiKey;
          const start=performance.now();
          try {
            const r=await fetch(${JSON.stringify(queryPath)},{credentials:'omit',headers:{Authorization:'ApiKey '+secret},signal:AbortSignal.timeout(15000)});
            const b=await read(r);
            return {startedAt,issueStatus:issued.status,status:r.status,error:safeError(b.json?.error),invalidJSON:b.invalidJSON||false,requestMilliseconds:Math.round(performance.now()-start)};
          }catch(e){return {startedAt,issueStatus:issued.status,stage:'first call',errorType:e.name}}
        }catch(e){return {startedAt,stage:'issue',errorType:e.name}}
        finally{secret=undefined}
      })()`);
      result.samples.push({ index: i, ...sample }); save();
      if (sample.issueError || sample.missingKey || sample.errorType) break;
    }
  } catch (e) {
    result.errors.push({ stage, errorType: /^[A-Za-z]+$/.test(e.message) ? e.message : e.name });
  } finally {
    // One failed cleanup must not prevent all subsequent cleanup attempts.
    for (const name of names) {
      stage = 'revoke';
      try {
        const cleanup = await evaluate(`(async()=>{${pageHelpers}
          const r=await fetch('/api/v1/web/proxy/portal/service/credentials/${service}?name='+encodeURIComponent(${JSON.stringify(name)}),{method:'DELETE',signal:AbortSignal.timeout(15000)});
          const b=await read(r);
          const list=await fetch('/api/v1/web/proxy/portal/service/credentials/?service=${service}&_pageNum=1&_pageSize=10000',{signal:AbortSignal.timeout(15000)});
          const v=await read(list),rows=v.json?.values;
          return {status:r.status,error:safeError(b.json?.error),confirmed:r.ok&&!!b.json&&!b.json.error&&list.ok&&!v.json?.error&&Array.isArray(rows)&&rows.filter(x=>x.name===${JSON.stringify(name)}).every(x=>x.status===1)};
        })()`);
        result.cleanup.push({ name, ...cleanup });
      } catch (e) { result.cleanup.push({ name, confirmed: false, errorType: e.message }); }
      save();
    }
    result.finishedAt = new Date().toISOString();
    result.complete = result.samples.length === count && result.samples.every(s => s.status === 200 && !s.error && !s.invalidJSON) && !result.errors.length && result.cleanup.length === names.length && result.cleanup.every(c => c.confirmed);
    save();
    if (ws) ws.close();
    console.log(JSON.stringify({ samples: result.samples.length, complete: result.complete, cleanupConfirmed: result.cleanup.filter(c => c.confirmed).length, report: outputFile }));
    if (!result.complete) process.exitCode = 1;
  }
}

if (require.main === module) {
  main().catch(() => { console.error('Diagnostic runner failed'); process.exitCode = 1; });
}

module.exports = {
  safeError,
  readJsonBody,
  extractSessionNamespace,
  checkSubscriptionAPIKeyPolicy,
  buildPolicyCheckExpression,
  buildPolicyCheckError,
};
