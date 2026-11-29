// Unit tests for W3's guards (docs/CLOUD_PLAN.md section 6, W3; docs/tenancy.md sections 5, 6 and 8e).
//
//   node test_tenant_guards.js
//
// The real functions, sliced out of the shipped sources with the build's own substitutions:
//   * the site lock -- Decide Send and Decide Reply Send send nothing unless settings.site_state is 'active';
//     a missing row is not active, and a standby site sends not even the brake alert;
//   * the opt-out line -- a client tenant's body (baked kind, or settings.tenant_kind), or any body when
//     settings.opt_out_enabled is 'true', must END with exactly settings.opt_out_text, once, after a blank line;
//     with no text to check against Send refuses everything; tenant amitrix (operator, off) is unchanged;
//   * the warm-up per mailbox -- settings.warmup_start pins week 1's day, absent it counts from this mailbox's
//     first external send; settings.daily_cap lowers the ceiling and never raises it above Section 5's 50;
//   * Mailbox Watch -- a reply quoting the tenant's line is NOT an opt-out; a bare "no" IS; "unsubscribe",
//     "remove" and "stop" still are;
//   * the templates -- with the line baked (template_spec.bake_opt_out), every first touch and follow-up the
//     CRO and research-site templates write ends with it and passes Send's real ineligibility(); off, nothing.
// test_tenant_guard_mutations.py breaks each rule in turn and requires this file to fail.
const fs = require('fs');
const path = require('path');
const { extractFunctions, runner, withColdEmail } = require('./harness');

const HERE = __dirname;
const DRAFTING = path.join(HERE, '..', 'drafting');
const t = runner('W3 -- site lock, opt-out line, warm-up per mailbox');

const LINE = "If this isn't relevant, reply 'no' and I won't email again.";
const IDENTITY = 'Abdullah Amir\nFounder, Amitrix Labs';
const SITE_IDENTITY = 'Abdullah Amir\nSoftware Engineer, Amitrix Labs';
const DECIDE = path.join(HERE, 'code_decide.js');
const load = (kind) => extractFunctions(DECIDE, '// Node body', ['decide', 'ineligibility', 'optOutRule', 'warmupState'],
  withColdEmail(IDENTITY, { research_site: SITE_IDENTITY }, kind));
const OP = load('operator');
const CL = load('client');

// --- fixtures -------------------------------------------------------------------------------------
const CLOCK = '2026-11-30T12:00:00.000Z';     // Monday; Argentina 09:00, at work
const ALWAYS = () => 0;
const BODY = 'Hi there,\n\nWe have yet to be properly introduced. Klixar has 2 trials recruiting right now, and ' +
  'every sponsor who visits your website is a lead worth capturing. Would you like to learn more?\n\nCheers!\n' +
  IDENTITY;
const WITH_LINE = BODY + '\n\n' + LINE;
function cand(over) {
  return Object.assign({
    draft_id: 31, lead_id: 7, channel: 'email', status: 'approved', variant: 'template/A/trials/role-inbox',
    subject: 'Klixar + 2 recruiting trials + sponsor inquiries', body: BODY, domain: 'klixar.com',
    country: 'Argentina', lead_status: 'drafted', to_addr: 'hello@klixar.com', verified: true,
    lead_domain_blocked: false, recipient_domain_blocked: false, prior_sends: 0, prior_manual_sends: 0,
    follow_ups_sent: 0, replied: false, bounced: false,
  }, over || {});
}
function st(over, c) {
  return Object.assign({
    clock: CLOCK, min_gap_min: 0, send_probability: 1, site_state: 'active',
    sent_mirror_synced_at: '2026-11-30T11:55:00.000Z', first_external_send_at: null, recent_sends: [],
    last_external_send_at: null, unconfirmed_workflow_sends: [], candidates: [c || cand()], pauses: [],
    operator_email: 'operator@example.invalid',
  }, over || {});
}
const PAUSE = { id: 4, reason: 'spam-complaint', detail: 'x', tripped_at: '2026-11-30T11:00:00Z', alerted_at: null };

// --- the site lock: Decide Send -------------------------------------------------------------------
let d = OP.decide(st(), ALWAYS);
t.check('site_state active -> the send goes out (and the guard is what stops the others)', [d.send, d.reason],
  [true, 'send']);
for (const [label, s] of [['missing row', undefined], ['standby', 'standby'], ['paused', 'paused'],
  ['upper case ACTIVE is not active', 'ACTIVE'], ['empty string', '']]) {
  d = OP.decide(st({ site_state: s }), ALWAYS);
  t.check('site_state ' + label + ' -> nothing is sent (site-not-active)', [d.send, d.reason, d.payload],
    [false, 'site-not-active', null]);
}
d = OP.decide(st({ site_state: 'standby', pauses: [PAUSE] }), ALWAYS);
t.check('standby with an un-alerted brake pause -> no alert email either (the active site sends it)',
  [d.reason, d.alert.notify], ['site-not-active', false]);
d = OP.decide(st({ pauses: [PAUSE] }), ALWAYS);
t.check('... while an active site still alerts and stops on the brake', [d.reason, d.alert.notify],
  ['send-paused', true]);
d = CL.decide(st({ site_state: undefined }, cand({ body: WITH_LINE })), ALWAYS);
t.check('a client tenant with no site_state row sends nothing either', [d.send, d.reason], [false, 'site-not-active']);

// --- the site lock: Decide Reply Send -------------------------------------------------------------
const REPLY_SIG = IDENTITY + '\n+10000000000';
const R = extractFunctions(path.join(HERE, 'code_reply_decide.js'), '// Node body', ['decide'],
  (s) => s.split('__SIGNATURE__').join(JSON.stringify(REPLY_SIG)).split('__MAX_URLS__').join('1'));
const OURS = '<a1@amitrixlabs.com>';
const RC = {
  draft_id: 261, lead_id: 26, channel: 'email', status: 'approved', variant: 'reply/BEN-BRIEF.A1',
  subject: 'Re: hello', body: 'Hello,\n\nThank you for writing back. Would a short demo be worth a look?\n\n' + REPLY_SIG,
  domain: 'pharma.example', country: 'Hungary', lead_status: 'replied', code: 'NS-2345678ABC', approval_used: true,
  approval_outcome: 'approved', to_addr: 'a@pharma.example', their_message_id: '<t1@pharma.example>',
  references_raw: OURS, thread_ids: [OURS], inbound_exists: true, our_message_ids: [OURS],
  lead_domain_blocked: false, recipient_domain_blocked: false,
};
const rs = (site) => ({ clock: CLOCK, site_state: site, candidates: [RC], replies_by_status: {} });
t.check('Send Reply, site active -> the approved reply goes out', R.decide(rs('active')).send, true);
t.check('Send Reply, standby -> refused', [R.decide(rs('standby')).send, R.decide(rs('standby')).reason],
  [false, 'site-not-active']);
t.check('Send Reply, no site_state row -> refused', [R.decide(rs(undefined)).send, R.decide(rs(undefined)).reason],
  [false, 'site-not-active']);

// --- the opt-out line ---------------------------------------------------------------------------
const CLIENT = { opt_out_text: LINE };
d = OP.decide(st(), ALWAYS);
t.check('amitrix (operator, opt-out off, no settings rows): a body without the line sends, as today',
  [d.send, OP.optOutRule(st()).required], [true, false]);
d = OP.decide(st({ opt_out_enabled: 'false', opt_out_text: LINE }), ALWAYS);
t.check('... and opt_out_enabled false changes nothing for an operator tenant', d.send, true);
d = CL.decide(st(CLIENT), ALWAYS);
t.check('client tenant, body WITHOUT the line -> refused, nothing else wrong',
  [d.send, d.excluded.map((e) => e.reason)], [false, ['opt-out-line-not-last']]);
d = CL.decide(st(CLIENT, cand({ body: WITH_LINE })), ALWAYS);
t.check('client tenant, body ending with the line -> sent, and the line goes out with it',
  [d.send, d.payload && d.payload.body.split('\n').pop()], [true, LINE]);
d = OP.decide(st({ tenant_kind: 'client', opt_out_text: LINE }), ALWAYS);
t.check('settings.tenant_kind client requires it even in an operator build', d.excluded.map((e) => e.reason),
  ['opt-out-line-not-last']);
d = OP.decide(st({ opt_out_enabled: 'true', opt_out_text: LINE }), ALWAYS);
t.check('opt_out_enabled true requires it of any tenant', d.excluded.map((e) => e.reason), ['opt-out-line-not-last']);
d = OP.decide(st({ opt_out_enabled: 'true', opt_out_text: LINE }, cand({ body: WITH_LINE })), ALWAYS);
t.check('... and passes a body that ends with it', d.send, true);
d = CL.decide(st({}, cand({ body: WITH_LINE })), ALWAYS);
t.check('client tenant with NO settings.opt_out_text -> refuses every body (fail closed)', [d.send, d.reason],
  [false, 'opt-out-text-unset']);
d = OP.decide(st({ opt_out_enabled: 'true', opt_out_text: '  ' }, cand({ body: WITH_LINE })), ALWAYS);
t.check('... and so does a blank one', d.reason, 'opt-out-text-unset');
const reason = (body, rule) => CL.ineligibility(cand({ body: body }), rule || { required: true, text: LINE });
t.check('a line that is the text with one word changed is not the line',
  reason(BODY + '\n\n' + LINE.replace('again', 'ever')), 'opt-out-line-not-last');
t.check('the line, then anything after it -> refused', reason(WITH_LINE + '\n\nSent from my phone'),
  'opt-out-line-not-last');
t.check('required with no text to compare -> refused per draft too', reason(WITH_LINE, { required: true, text: '' }),
  'opt-out-text-unset');
t.check('not required -> a body without the line passes ineligibility()', reason(BODY, { required: false, text: '' }),
  null);
t.check('the line twice -> refused', reason(BODY + '\n\n' + LINE + '\n\n' + LINE), 'opt-out-line-repeated');
t.check('the line glued to the signature (no blank line) -> refused', reason(BODY + '\n' + LINE),
  'opt-out-line-not-separated');
t.check('the line only inside a sentence -> refused', reason(BODY + '\n\nPS: ' + LINE), 'opt-out-line-not-last');
t.check('trailing spaces and CRLF from a grid edit still pass (what is checked is what is sent)',
  reason((WITH_LINE + '  \r\n').replace(/\n/g, '\r\n')), null);
t.check('a follow-up quoting the first email (its quoted "> line" is not the line) passes when it ends with it',
  reason(BODY + '\n\nOn Mon, 05 Oct 2026, Abdullah Amir wrote:\n> Hi there,\n>\n> ' + LINE + '\n\n' + LINE), null);
t.check('the signature check still comes first', reason(WITH_LINE.replace('Founder, Amitrix Labs', 'CEO')),
  'stale-signature');

// --- warm-up per mailbox ------------------------------------------------------------------------
const W = (over) => OP.warmupState(st(over), Date.parse(CLOCK));
t.check('no warmup_start, no Sent history -> not started: week 1, ceiling 5 (a new client mailbox)',
  [W().start, W().week, W().ceiling], ['not-started', 1, 5]);
t.check('no warmup_start -> counts from THIS mailbox\'s first external send (11 days ago: week 2)',
  [W({ first_external_send_at: '2026-11-19T08:00:00Z' }).start, W({ first_external_send_at: '2026-11-19T08:00:00Z' }).week],
  ['first-external-send', 2]);
const mirrored = W({ first_external_send_at: '2026-09-15T04:00:00Z' });
const pinned = W({ first_external_send_at: '2026-09-15T04:00:00Z', warmup_start: '2026-09-15' });
t.check('amitrix: pinned 2026-09-15 = its first external send that day -> the same week, day and ceiling',
  [pinned.start, pinned.week, pinned.day_index, pinned.ceiling],
  ['pinned', mirrored.week, mirrored.day_index, mirrored.ceiling]);
t.check('a pin wins over the mirror (pinned 2026-11-26, mirror says September -> week 1)',
  [W({ first_external_send_at: '2026-09-15T04:00:00Z', warmup_start: '2026-11-26' }).week,
    W({ first_external_send_at: '2026-09-15T04:00:00Z', warmup_start: '2026-11-26' }).ceiling], [1, 5]);
t.check('a pin in the future is week 1, never week 0', W({ warmup_start: '2027-01-10' }).week, 1);
t.check('daily_cap 3 lowers a week-1 ceiling of 5 to 3', W({ daily_cap: '3' }).ceiling, 3);
t.check('daily_cap 80 never raises the week-5 ceiling above 50',
  W({ first_external_send_at: '2026-09-15T04:00:00Z', daily_cap: '80' }).ceiling, 50);
t.check('... the cap itself is clamped to 50 (it can never lift a later, higher row)', W({ daily_cap: '80' }).daily_cap, 50);
t.check('daily_cap 50 in week 2 leaves the week ceiling (10)',
  W({ first_external_send_at: '2026-11-19T08:00:00Z', daily_cap: '50' }).ceiling, 10);
const THREE = ['09', '10', '11'].map((h) => ({ at: '2026-11-30T' + h + ':00:00Z', kind: 'sent-folder' }));
d = OP.decide(st({ first_external_send_at: '2026-09-15T04:00:00Z', daily_cap: '3', recent_sends: THREE }), ALWAYS);
t.check('... and Decide refuses the 4th send under daily_cap 3', [d.send, d.reason, d.warmup.ceiling],
  [false, 'ceiling-reached', 3]);
d = OP.decide(st({ first_external_send_at: '2026-09-15T04:00:00Z', daily_cap: '3' }), ALWAYS);
t.check('... the payload carries the lowered ceiling into Claim Send\'s recount', d.payload.ceiling, 3);
for (const [k, v] of [['warmup_start', '15-09-2026'], ['warmup_start', '2026-02-30'], ['daily_cap', '0'],
  ['daily_cap', 'fifty'], ['daily_cap', '-5']]) {
  d = OP.decide(st({ [k]: v }), ALWAYS);
  t.check('settings.' + k + ' ' + JSON.stringify(v) + ' -> nothing sent (bad-setting)', [d.send, d.reason],
    [false, 'bad-setting']);
}

// --- Mailbox Watch: the line in a quoted reply ------------------------------------------------------
const CLASSIFY = path.join(HERE, 'code_classify_reply.js');
const opLib = fs.readFileSync(path.join(HERE, 'code_operator_command.js'), 'utf8').split('// Node body')[0];
const coldLib = fs.readFileSync(path.join(HERE, 'code_cold_email.js'), 'utf8').split('// Node body')[0];
function classifier(tenantLine) {
  return extractFunctions(CLASSIFY, '// Node body', ['classify'], (s) => (coldLib + '\n' + opLib + '\n' + s)
    .split('__SENDER_IDENTITY__').join(JSON.stringify(IDENTITY))
    .split('__SIGNATURE__').join(JSON.stringify(REPLY_SIG)).split('__MAX_URLS__').join('1')
    .split('__OWN_DOMAIN__').join(JSON.stringify('amitrixlabs.com'))
    // What build_workflow.py's _w3_strip_line() does for a tenant whose text is not the default.
    .replace(/^const TENANT_OPT_OUT = .*;$/m, 'const TENANT_OPT_OUT = ' + JSON.stringify(tenantLine) + ';')).classify;
}
const classify = classifier(LINE);
const msg = (text) => ({ from: 'Ana <ana@klixar.com>', subject: 'Re: Klixar + sponsor inquiries', textPlain: text,
  date: '2026-11-30T12:00:00Z', metadata: { 'message-id': '<r1@klixar.com>' } });
const verdict = (text, c) => { const p = (c || classify)(msg(text)); return [p.classification, p.opt_out_keyword]; };
t.check('a reply that quotes the line WITHOUT quote markers is not an opt-out',
  verdict('Sounds interesting, send me the details.\n\n' + LINE), ['reply', null]);
t.check('... nor one whose client re-wrapped the quoted line',
  verdict('Tell me more please.\n\nIf this isn\'t relevant, reply \'no\'\nand I won\'t email again.'), ['reply', null]);
t.check('... nor a reply that is ONLY the pasted line above their answer',
  verdict(LINE + '\nWe would like a demo next week.'), ['reply', null]);
t.check('a reply under a proper quote header quoting our whole email is not an opt-out',
  verdict('Yes, interested.\n\nOn Mon, 30 Nov 2026, Abdullah Amir <abdullah@amitrixlabs.com> wrote:\n> Hi Ana,\n> ' +
    LINE), ['reply', null]);
t.check('a bare "no" IS an opt-out', verdict('no'), ['opt-out', 'no']);
t.check('"No thanks" above the quoted line IS an opt-out',
  verdict('No thanks.\n\nOn Mon, 30 Nov 2026, Abdullah Amir wrote:\n> ' + LINE), ['opt-out', 'no']);
t.check('"no" typed after the pasted line IS an opt-out (the line is not their answer)',
  verdict(LINE + '\nno'), ['opt-out', 'no']);
t.check('"unsubscribe" still blocklists', verdict('Please unsubscribe me.\n\n' + LINE), ['opt-out', 'unsubscribe']);
t.check('"remove" still blocklists', verdict('Remove us from your list.'), ['opt-out', 'remove']);
t.check('"stop" still blocklists', verdict('Stop emailing me.'), ['opt-out', 'stop']);
const custom = classifier("Not for you? Reply 'stop' to unsubscribe from these emails.");
t.check('a tenant line that itself says "stop"/"unsubscribe" is stripped too: quoting it is not an opt-out',
  verdict("Happy to talk on Tuesday.\n\nNot for you? Reply 'stop' to unsubscribe from these emails.", custom),
  ['reply', null]);
t.check('... while their own "stop" still is', verdict('stop', custom), ['opt-out', 'stop']);
t.check('the retired 2026-10-19 sentence is still stripped as well',
  verdict("Interested.\n\nIf this isn't relevant, reply 'no' and I won't follow up."), ['reply', null]);
t.check('... so a "no" typed under the pasted retired sentence is their answer',
  verdict("If this isn't relevant, reply 'no' and I won't follow up.\nno"), ['opt-out', 'no']);
t.check('a re-wrapped tenant line that says "stop"/"unsubscribe" is stripped too',
  verdict("Call me Tuesday.\n\nNot for you? Reply 'stop' to\nunsubscribe from these emails.", custom), ['reply', null]);

// --- the templates, with the line baked ------------------------------------------------------------
const RAW = fs.readFileSync(path.join(DRAFTING, 'code_template.js'), 'utf8');
const SITE_RAW = fs.readFileSync(path.join(DRAFTING, 'code_site_template.js'), 'utf8');
const rules = (s) => s.slice(0, s.indexOf('// Node body'));
const OFF = 'const OPT_OUT_LINE = "";';
t.check('code_template.js ships the line OFF, exactly once (amitrix, D9)', RAW.split(OFF).length - 1, 1);
const bakedRules = rules(RAW).replace(OFF, 'const OPT_OUT_LINE = ' + JSON.stringify(LINE) + ';');
const tpl = (r) => new Function(r + '\n' + rules(SITE_RAW) +
  '\nreturn { renderFirstTouch, renderFollowUp, renderSiteFirstTouch, renderSiteFollowUp };')();
const ON = tpl(bakedRules);
const NOFF = tpl(rules(RAW));
const facts = { trials: 2, areas: ['oncology'], phases: 'Phase I to III', city: 'Istanbul' };
const T1 = { lead_id: 104, company_name: 'Atlant Clinical Ltd', domain: 'atlantclinical.com',
  email: 'contact@atlantclinical.com', contact_name: '', company_type: 'site', facts: facts };
const fu = (first, n) => ({ lead_id: 104, n: n, company_name: T1.company_name, domain: T1.domain, email: T1.email,
  contact_name: '', first_subject: first.subject, first_body: first.body, first_sent_at: '2026-11-20T10:00:00Z' });
const ft = ON.renderFirstTouch(T1);
const sft = ON.renderSiteFirstTouch(T1);
const emails = [['CRO first touch', ft, IDENTITY], ['CRO follow-up #1', ON.renderFollowUp(fu(ft, 1)), IDENTITY],
  ['CRO follow-up #2', ON.renderFollowUp(fu(ft, 2)), IDENTITY], ['site first touch', sft, SITE_IDENTITY],
  ['site follow-up #1', ON.renderSiteFollowUp(fu(sft, 1)), SITE_IDENTITY],
  ['site follow-up #2', ON.renderSiteFollowUp(fu(sft, 2)), SITE_IDENTITY]];
for (const [label, e] of emails) {
  const lines = e.body.split('\n');
  t.check('on: ' + label + ' ends with a blank line and the line, exactly once as a whole line',
    [lines[lines.length - 2], lines[lines.length - 1], lines.filter((l) => l === LINE).length], ['', LINE, 1]);
}
for (const [label, e, identity] of emails) {
  const c = cand({ body: e.body, subject: e.subject, variant: label.indexOf('follow') !== -1 ? 'follow-up-1/template/A' : 'template/A',
    lead_status: label.indexOf('follow') !== -1 ? 'sent' : 'drafted', prior_sends: label.indexOf('follow') !== -1 ? 1 : 0,
    niche: identity === SITE_IDENTITY ? 'research_site' : null, country: 'Turkey' });
  t.check('on: ' + label + ' passes Send\'s real ineligibility() for a client tenant',
    CL.ineligibility(c, { required: true, text: LINE }), null);
}
t.check('on: a follow-up quotes the first email, line included, and ends with its own line',
  ON.renderFollowUp(fu(ft, 1)).body.indexOf('> ' + LINE) !== -1, true);
t.check('off (amitrix): the first touch ends with the sign-off, no line anywhere',
  [NOFF.renderFirstTouch(T1).body.split('\n').pop(), NOFF.renderFirstTouch(T1).body.indexOf(LINE)],
  ['Founder, Amitrix Labs', -1]);
t.check('off (amitrix): a follow-up ends with the quoted first email, no line',
  NOFF.renderFollowUp(fu(NOFF.renderFirstTouch(T1), 2)).body.split('\n').pop().indexOf('>'), 0);
t.check('off (amitrix): on and off differ ONLY by the appended line',
  ON.renderFirstTouch(T1).body, NOFF.renderFirstTouch(T1).body + '\n\n' + LINE);

t.done();
