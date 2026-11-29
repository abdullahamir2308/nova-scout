// GPU Gate Probe -- n8n Code node (Run Once for All Items).
//
// n8n/gpu_gate/gate.py splices this in front of every batch that needs the GPU
// (Enrichment, Scoring) and into the GPU nudge (docs/CLOUD_PLAN.md section 5).
// Before a batch is read it asks Ollama GET /api/version -- the cheapest call
// Ollama has, which loads no model -- and gives it settings.gpu_probe_timeout_s
// (default 3) to answer. If it does not, the batch is skipped: the leads stay
// queued, the execution ends successfully, and nothing retries in a loop. The
// next scheduled run simply asks again.
//
// Input: one item from "GPU Gate Settings" (or the nudge's Load Backlog) with
// `probe_timeout_s` and `model_source` as the settings table holds them ('' when
// the row is missing). Output: one item, `gpu_route` = 'ollama' | 'api' | 'skip'.
//
// The model-API fallback (settings.model_source = 'api', docs/tenancy.md
// section 5) is wired but OFF: no workflow is built with the API branch
// (GATE.api_branch false), so 'api' skips the batch and says why -- it never
// makes a paid call and never silently falls back to the GPU either.
// n8n/gpu_gate/README.md says exactly what the branch would call.

// Baked by gate.py: { stage, ollama: { scheme, host, port }, default_timeout_s, max_timeout_s, api_branch }.
// The Ollama address is the site config's ollama_base_url (deploy/sites/<site>.json).
const GATE = __GATE__;

function dStr(v) {
  return v === null || v === undefined ? '' : String(v).trim();
}

// A settings value as a whole number in [lo, hi], else the default. A typo in
// the settings table must not turn the gate into a 0-second (always closed) or
// a 10-minute (batch-stalling) probe.
function settingInt(v, dflt, lo, hi) {
  const s = dStr(v);
  if (!/^\d+$/.test(s)) return dflt;
  const n = Number(s);
  return n >= lo && n <= hi ? n : dflt;
}

function probeUrl(g) {
  const o = (g || GATE).ollama;
  return o.scheme + '://' + o.host + ':' + o.port + '/api/version';
}

// Pure: what the gate decides from the settings row and the probe's result
// (null when no probe ran).
function decide(settings, probe, g) {
  const gate = g || GATE;
  const timeoutS = settingInt(settings && settings.probe_timeout_s, gate.default_timeout_s, 1, gate.max_timeout_s);
  const source = dStr(settings && settings.model_source) === 'api' ? 'api' : 'local';
  const out = {
    stage: gate.stage,
    model_source: source,
    probe_url: probeUrl(gate),
    timeout_s: timeoutS,
    gpu_ok: !!(probe && probe.ok),
    ollama_version: probe && probe.ok ? probe.version : null,
    probe_ms: probe ? probe.ms : null,
  };
  if (source === 'api') {
    if (gate.api_branch) {
      out.gpu_route = 'api';
      out.reason = 'settings.model_source = api: this batch uses the hosted model API';
    } else {
      out.gpu_route = 'skip';
      out.reason = 'settings.model_source = api, but this workflow was built without the model-API branch '
        + '(off by default; n8n/gpu_gate/README.md) -- batch skipped, leads stay queued';
    }
    return out;
  }
  if (probe && probe.ok) {
    out.gpu_route = 'ollama';
    out.reason = 'Ollama ' + probe.version + ' answered in ' + probe.ms + ' ms';
  } else {
    out.gpu_route = 'skip';
    out.reason = 'Ollama did not answer ' + out.probe_url + ' within ' + timeoutS + ' s ('
      + dStr(probe && probe.error).slice(0, 160) + ') -- batch skipped, leads stay queued';
  }
  return out;
}

// One GET, no retry. A thrown error, a non-2xx answer, or an answer that is not
// Ollama's ({version: "..."}) all count as "not there".
async function probeOllama(helpers, url, timeoutMs) {
  const t0 = Date.now();
  const call = helpers.httpRequest({ method: 'GET', url: url, timeout: timeoutMs, json: true });
  // Belt and braces: the request's own timeout covers connect and read, but a
  // tunnel that silently drops packets must never hold a batch longer than this.
  const guard = typeof setTimeout === 'function'
    ? new Promise(function (_, reject) { setTimeout(function () { reject(new Error('probe timeout')); }, timeoutMs + 500); })
    : null;
  try {
    const r = await (guard ? Promise.race([call, guard]) : call);
    let body = r;
    if (typeof r === 'string') {
      try { body = JSON.parse(r); } catch (e) { body = null; }
    }
    const v = body && typeof body.version === 'string' ? body.version : null;
    if (!v) return { ok: false, ms: Date.now() - t0, error: 'answered, but not with an Ollama version' };
    return { ok: true, ms: Date.now() - t0, version: v };
  } catch (e) {
    return { ok: false, ms: Date.now() - t0, error: (e && (e.code || e.message)) || String(e) };
  } finally {
    if (call && typeof call.catch === 'function') call.catch(function () {});
  }
}

// ---------------------------------------------------------------------------
// Node body (Run Once for All Items)
// ---------------------------------------------------------------------------

const settings = $input.first().json;
const pre = decide(settings, null);
let probe = null;
if (pre.model_source === 'local') {
  probe = await probeOllama(this.helpers, pre.probe_url, pre.timeout_s * 1000);
}
const result = decide(settings, probe);
result.checked_at = new Date().toISOString();
return [{ json: result }];
