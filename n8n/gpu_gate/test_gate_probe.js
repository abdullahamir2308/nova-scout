// Unit tests for the GPU gate's probe (code_probe.js) and the GPU nudge's decision (code_nudge.js), and the
// Daily Digest's "waiting for the GPU" line (n8n/sendtrack/code_digest.js).
//
//   node n8n/gpu_gate/test_gate_probe.js
//
// The probe runs the real node body with a mocked this.helpers.httpRequest and the n8n sandbox's missing globals
// shadowed (URL, fetch, ... -- n8n/sendtrack/harness.js).
const fs = require('fs');
const path = require('path');
const { extractFunctions, runner, SANDBOX_MISSING } = require('../sendtrack/harness');

const GATE = { stage: 'enrichment', ollama: { scheme: 'http', host: 'host.docker.internal', port: 11434 },
  default_timeout_s: 3, max_timeout_s: 30, api_branch: false };
const bakeGate = (g) => (s) => s.replace('__GATE__', JSON.stringify(g));

function compileProbe(g) {
  const src = bakeGate(g)(fs.readFileSync(path.join(__dirname, 'code_probe.js'), 'utf8'));
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  return new AsyncFunction('$input', ...SANDBOX_MISSING, '"use strict";\n' + src);
}

async function runProbe(settings, httpRequest, g) {
  const calls = [];
  const helpers = { httpRequest: (o) => { calls.push(o); return httpRequest(o); } };
  const $input = { first: () => ({ json: settings }), all: () => [{ json: settings }] };
  const t0 = Date.now();
  const out = await compileProbe(g || GATE).call({ helpers }, $input, ...SANDBOX_MISSING.map(() => undefined));
  return { out: out[0].json, calls, ms: Date.now() - t0 };
}

const up = () => Promise.resolve({ version: '0.40.10' });
const refused = () => Promise.reject(Object.assign(new Error('connect ECONNREFUSED 10.77.0.2:11434'), { code: 'ECONNREFUSED' }));
const hang = () => new Promise(() => {});
const notOllama = () => Promise.resolve('<html>router login</html>');

(async () => {
  const t = runner('GPU gate probe (n8n/gpu_gate/code_probe.js)');

  let r = await runProbe({ probe_timeout_s: '', model_source: '' }, up);
  t.check('Ollama answers -> route ollama', [r.out.gpu_route, r.out.gpu_ok, r.out.ollama_version], ['ollama', true, '0.40.10']);
  t.check('one GET to <ollama_base_url>/api/version, no retry', r.calls.map((c) => [c.method, c.url]),
    [['GET', 'http://host.docker.internal:11434/api/version']]);
  t.check('missing settings -> the default 3 s timeout', [r.calls[0].timeout, r.out.timeout_s], [3000, 3]);

  r = await runProbe({ probe_timeout_s: '', model_source: '' }, refused);
  t.check('unreachable -> route skip, gpu_ok false', [r.out.gpu_route, r.out.gpu_ok], ['skip', false]);
  t.check('the reason names the URL, the timeout and the error, and that leads stay queued',
    /http:\/\/host\.docker\.internal:11434\/api\/version within 3 s \(ECONNREFUSED\) -- batch skipped, leads stay queued/.test(r.out.reason), true);
  t.check('still exactly one attempt', r.calls.length, 1);

  r = await runProbe({ probe_timeout_s: '1', model_source: 'local' }, hang);
  t.check('a silent tunnel (no answer at all) -> skip, bounded by the timeout + 0.5 s', [r.out.gpu_route, r.ms < 2500, r.ms >= 1000],
    ['skip', true, true]);

  r = await runProbe({ probe_timeout_s: '5', model_source: '' }, notOllama);
  t.check('an answer that is not Ollama\'s -> skip', [r.out.gpu_route, /not with an Ollama version/.test(r.out.reason)], ['skip', true]);
  t.check('settings.gpu_probe_timeout_s is honoured', r.calls[0].timeout, 5000);

  for (const bad of ['0', '31', '2.5', 'abc', '-1']) {
    r = await runProbe({ probe_timeout_s: bad, model_source: '' }, up);
    t.check('a bad timeout ' + JSON.stringify(bad) + ' falls back to 3 s', r.calls[0].timeout, 3000);
  }

  r = await runProbe({ probe_timeout_s: '', model_source: 'api' }, up);
  t.check('model_source=api in a build without the API branch -> skip, no probe, no call of any kind',
    [r.out.gpu_route, r.calls.length, /built without the model-API branch/.test(r.out.reason)], ['skip', 0, true]);
  r = await runProbe({ probe_timeout_s: '', model_source: 'api' }, up, Object.assign({}, GATE, { api_branch: true }));
  t.check('model_source=api with the branch built -> route api (no GPU probe)', [r.out.gpu_route, r.calls.length], ['api', 0]);
  r = await runProbe({ probe_timeout_s: '', model_source: 'something' }, up);
  t.check('an unknown model_source is local', [r.out.model_source, r.out.gpu_route], ['local', 'ollama']);

  // ---- Decide Nudge --------------------------------------------------------------------------------------
  const { decideNudge } = extractFunctions(path.join(__dirname, 'code_nudge.js'), '// Node body', ['decideNudge'],
    (s) => s.replace('__SENDER_ZONE__', '"Asia/Karachi"').replace('__SENDER_OFFSET__', '300'));
  const ROW = { nudge_day: '2026-11-28', waiting: 201, to_enrich: 150, to_score: 51, oldest_since: '2026-11-27T03:00:00Z',
    oldest_age_days: 1.2, threshold: 200, max_age_days: 3, operator_email: 'op@ops.example', site_state: 'active',
    already_nudged: false };
  const OFF = { gpu_route: 'skip', model_source: 'local', reason: 'Ollama did not answer ... within 3 s (ENOTFOUND)' };
  const ON = { gpu_route: 'ollama', model_source: 'local', reason: 'Ollama 0.40 answered in 4 ms' };
  const w = (o) => Object.assign({}, ROW, o);
  let d = decideNudge(ROW, OFF);
  t.check('nudge: 201 > 200 with the GPU off -> due', [d.send, d.reason, d.notify_to], [true, 'due', 'op@ops.example']);
  t.check('nudge: the subject asks for the PC and counts the leads', d.subject,
    '[Nova Scout] Turn the PC on for a while: 201 leads waiting for the GPU');
  t.check('nudge: the body says why', /201 waiting is more than the threshold of 200/.test(d.text), true);
  t.check('nudge: exactly at the threshold (200) -> not yet', [decideNudge(w({ waiting: 200 }), OFF).send,
    decideNudge(w({ waiting: 200 }), OFF).reason], [false, 'backlog-within-limits']);
  t.check('nudge: few leads but the oldest waited > 3 days -> due', decideNudge(w({ waiting: 5, oldest_age_days: 3.5 }), OFF).send, true);
  t.check('nudge: exactly 3 days -> not yet', decideNudge(w({ waiting: 5, oldest_age_days: 3 }), OFF).send, false);
  t.check('nudge: GPU answering -> none (the PC is on)', decideNudge(ROW, ON).reason, 'gpu-answering');
  t.check('nudge: model_source=api -> none', decideNudge(ROW, { gpu_route: 'skip', model_source: 'api' }).reason, 'model-source-api');
  t.check('nudge: already nudged today -> none', decideNudge(w({ already_nudged: true }), OFF).reason, 'already-nudged-today');
  t.check('nudge: standby site / no site_state row -> none (fail closed)',
    [decideNudge(w({ site_state: 'standby' }), OFF).reason, decideNudge(w({ site_state: null }), OFF).reason],
    ['site-not-active', 'site-not-active']);
  t.check('nudge: no operator address -> none', decideNudge(w({ operator_email: '' }), OFF).reason, 'no-operator-address');
  t.check('nudge: nothing waiting, nothing old', decideNudge(w({ waiting: 0, oldest_since: null, oldest_age_days: null }), OFF).send, false);

  // ---- the digest line ----------------------------------------------------------------------------------
  const digestSrc = path.join(__dirname, '..', 'sendtrack', 'code_digest.js');
  const bakeD = (s) => s.replace('__SENDER_ZONE__', JSON.stringify('Asia/Karachi')).replace('__SENDER_OFFSET__', '300');
  const { buildDigest, gpuLine } = extractFunctions(digestSrc, '// Node body', ['buildDigest', 'gpuLine'], bakeD);
  t.check('digest line: N leads waiting for the GPU, split by stage, oldest on the operator\'s clock',
    gpuLine({ waiting: 212, to_enrich: 200, to_score: 12, oldest_since: '2026-11-25T03:00:00+00:00' }, 'PKT'),
    'GPU: 212 leads waiting for the GPU (200 to enrich, 12 to score; oldest waiting since 2026-11-25 08:00 PKT).');
  t.check('digest line: none waiting', gpuLine({ waiting: 0, to_enrich: 0, to_score: 0, oldest_since: null }, 'PKT'),
    'GPU: 0 leads waiting for the GPU.');
  t.check('digest line: one', gpuLine({ waiting: 1, to_enrich: 1, to_score: 0 }, 'PKT'),
    'GPU: 1 lead waiting for the GPU (1 to enrich, 0 to score).');
  t.check('digest line: a database without the column says 0, never throws', gpuLine(undefined, 'PKT'),
    'GPU: 0 leads waiting for the GPU.');
  const dg = buildDigest({ digest_day: '2026-11-28', local_hour: 8, covers_from: '2026-11-27T03:00:00Z',
    covers_to: '2026-11-28T03:00:00Z', already_sent: false, operator_email: 'op@ops.example', auto_approve_email: true,
    auto_approved: [], sent: [], held: [], gpu_backlog: { waiting: 7, to_enrich: 7, to_score: 0, oldest_since: null } },
  { digest_hour: 8 });
  t.check('digest: the line is the fourth line, right after the auto-approval setting', dg.text.split('\n')[3],
    'GPU: 7 leads waiting for the GPU (7 to enrich, 0 to score).');
  t.done();
})();
