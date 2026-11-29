// Decide Nudge -- n8n Code node (Run Once for All Items), workflow gpunudge01.
//
// docs/CLOUD_PLAN.md section 5: "Nudge, not a schedule." When the leads waiting
// for the GPU pass settings.gpu_backlog_threshold (default 200) or the oldest has
// waited more than settings.gpu_backlog_max_age_days (default 3), send the
// operator one email: "Turn the PC on for a while". At most one per day.
//
// This node only PROPOSES. The once-a-day rule is enforced by Claim Nudge, a
// single INSERT ... ON CONFLICT DO NOTHING on gpu_nudge_log's primary key
// (migration 045) that re-derives every condition from the database before the
// email node can run -- two overlapping ticks, or this node being wrong, cannot
// produce a second email the same day.
//
// One more condition than the plan states, because the email would otherwise be
// false: no nudge while the GPU answers the probe (the PC is already on; its
// Enrichment and Scoring runs are draining the queue), and none while
// settings.model_source = 'api' (the PC would not help).

const SENDER_ZONE = __SENDER_ZONE__;
const SENDER_OFFSET_MIN = __SENDER_OFFSET__;

function dStr(v) {
  return v === null || v === undefined ? '' : String(v).trim();
}

function local(iso) {
  const t = new Date(iso);
  if (isNaN(t.getTime())) return '?';
  const s = new Date(t.getTime() + SENDER_OFFSET_MIN * 60000).toISOString();
  return s.slice(0, 10) + ' ' + s.slice(11, 16) + ' ' + (SENDER_ZONE === 'Asia/Karachi' ? 'PKT' : SENDER_ZONE);
}

// row: Load Backlog's one row. probe: GPU Gate Probe's output.
function decideNudge(row, probe) {
  const waiting = Number(row.waiting) || 0;
  const threshold = Number(row.threshold);
  const maxAge = Number(row.max_age_days);
  const age = row.oldest_age_days === null || row.oldest_age_days === undefined ? 0 : Number(row.oldest_age_days);
  const over = waiting > threshold;
  const old = waiting > 0 && age > maxAge;
  const notifyTo = dStr(row.operator_email);

  let reason = null;
  if (!notifyTo) reason = 'no-operator-address';
  else if (dStr(row.site_state) !== 'active') reason = 'site-not-active';
  else if (row.already_nudged === true) reason = 'already-nudged-today';
  else if (!over && !old) reason = 'backlog-within-limits';
  else if (probe && probe.model_source === 'api') reason = 'model-source-api';
  else if (probe && probe.gpu_route === 'ollama') reason = 'gpu-answering';

  const why = [];
  if (over) why.push(waiting + ' waiting is more than the threshold of ' + threshold + ' (settings.gpu_backlog_threshold)');
  if (old) why.push('the oldest has waited ' + age.toFixed(1) + ' days, more than ' + maxAge +
    ' (settings.gpu_backlog_max_age_days)');

  const subject = '[Nova Scout] Turn the PC on for a while: ' + waiting + ' lead' + (waiting === 1 ? '' : 's') +
    ' waiting for the GPU';
  const lines = [
    'Turn the PC on for a while.',
    '',
    waiting + ' lead' + (waiting === 1 ? ' is' : 's are') + ' waiting for the GPU (' + (Number(row.to_enrich) || 0) +
      ' to enrich, ' + (Number(row.to_score) || 0) + ' to score)' +
      (row.oldest_since ? '; the oldest has waited since ' + local(row.oldest_since) + '.' : '.'),
    'Enrichment and Scoring run on the PC\'s Ollama over the WireGuard tunnel, and the last check could not',
    'reach it: ' + dStr(probe && probe.reason) + '.',
    'Nothing is lost -- the leads stay queued, and the first run after the PC is back picks them up.',
    '',
    'Why this email: ' + (why.join('; and ') || '-') + '.',
    '',
    'What to do: switch the PC on, check the WireGuard tunnel is Active and Ollama is running (tray icon),',
    'and leave it on until the digest\'s "waiting for the GPU" line is back near zero (pc/README.md).',
    '',
    '-- Nova Scout (GPU nudge, gpunudge01). At most one of these a day.',
  ];

  return {
    send: reason === null,
    reason: reason || 'due',
    notify_to: notifyTo,
    subject: subject,
    text: lines.join('\n'),
  };
}

// ---------------------------------------------------------------------------
// Node body (Run Once for All Items)
// ---------------------------------------------------------------------------

const row = $('Load Backlog').first().json;
const probe = $input.first().json;
return [{ json: decideNudge(row, probe) }];
