// Talks to one tenant's n8n over its own REST API, from INSIDE that n8n's container (http://127.0.0.1:5678), so
// the same call works on this PC and on the server (docker exec over DOCKER_HOST=ssh://...) and never needs a
// published port. deploy/scoutdeploy/n8n.py streams this file into `node -` on stdin with INPUT prepended, so
// the owner password travels on stdin, never on a command line.
//
// Why REST and not the CLI or the MCP (measured on n8n 2.44.6, 2026-11-28, deploy/README.md "Publishing"):
//   POST /rest/workflows/:id/activate {versionId} registers the triggers in the running process -- a
//   Schedule Trigger workflow ran with mode=trigger 55 s later -- with no restart, like a UI publish.
//   POST /rest/workflows/:id/deactivate takes them off. `n8n publish:workflow` (CLI) leaves the half-state of
//   MasterRef section 3; the MCP needs availableInMCP, which import drops.
// The auth cookie n8n sets is `Secure`, so it is carried by hand over this plain-http loopback connection.
'use strict';
/* global INPUT */
const BASE = 'http://127.0.0.1:5678';
let cookie = '';

async function call(method, path, body) {
  const headers = { 'content-type': 'application/json', 'browser-id': 'scout-deploy' };
  if (cookie) headers.cookie = cookie;
  const r = await fetch(BASE + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const set = r.headers.getSetCookie ? r.headers.getSetCookie() : [];
  for (const c of set) if (c.startsWith('n8n-auth=')) cookie = c.split(';')[0];
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) { json = null; }
  return { status: r.status, json, text: text.slice(0, 400) };
}

async function main() {
  const out = { ok: true, results: [] };
  for (const op of INPUT.ops) {
    let res;
    if (op.op === 'status') {
      const s = await call('GET', '/rest/settings');
      res = { setup_needed: !!(s.json && s.json.data && s.json.data.userManagement.showSetupOnFirstLoad) };
    } else if (op.op === 'setup') {
      const s = await call('GET', '/rest/settings');
      if (s.json && s.json.data && s.json.data.userManagement.showSetupOnFirstLoad) {
        const r = await call('POST', '/rest/owner/setup', { email: INPUT.email, firstName: 'Scout',
          lastName: 'Operator', password: INPUT.password });
        res = { setup: r.status === 200 ? 'done' : 'failed', status: r.status, text: r.status === 200 ? '' : r.text };
      } else {
        res = { setup: 'already' };
      }
    } else if (op.op === 'login') {
      const r = await call('POST', '/rest/login', { emailOrLdapLoginId: INPUT.email, password: INPUT.password });
      res = { login: r.status === 200, status: r.status, text: r.status === 200 ? '' : r.text };
    } else if (op.op === 'get') {
      const r = await call('GET', '/rest/workflows/' + encodeURIComponent(op.id));
      const d = r.json && r.json.data;
      res = d ? { id: d.id, active: d.active, versionId: d.versionId, activeVersionId: d.activeVersionId || null }
        : { id: op.id, missing: true, status: r.status };
    } else if (op.op === 'activate') {
      const g = await call('GET', '/rest/workflows/' + encodeURIComponent(op.id));
      const d = g.json && g.json.data;
      if (!d) { res = { id: op.id, error: 'not found (' + g.status + ')' }; } else {
        const r = await call('POST', '/rest/workflows/' + encodeURIComponent(op.id) + '/activate',
          { versionId: d.versionId });
        const a = r.json && r.json.data;
        res = { id: op.id, status: r.status, active: !!(a && a.active),
          activeVersionId: a ? a.activeVersionId || null : null, error: r.status === 200 ? null : r.text };
      }
    } else if (op.op === 'deactivate') {
      const r = await call('POST', '/rest/workflows/' + encodeURIComponent(op.id) + '/deactivate', {});
      const a = r.json && r.json.data;
      res = { id: op.id, status: r.status, active: !!(a && a.active), error: r.status === 200 ? null : r.text };
    } else {
      res = { error: 'unknown op ' + op.op };
    }
    res.op = op.op;
    out.results.push(res);
    if (res.error || res.setup === 'failed' || res.login === false) { out.ok = false; break; }
  }
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stdout.write(JSON.stringify({ ok: false, error: String(e && e.stack || e) })); });
