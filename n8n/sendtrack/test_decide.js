// Unit tests for code_decide.js -- the send decision.
//
//   node test_decide.js
//
// Every guard is exercised against the real function sliced out of the shipped
// node, with the build-time sender identity substituted exactly as
// build_workflow.py substitutes it. dryrun.py and template_dryrun.py then prove
// the same guards end-to-end through n8n, Postgres and an SMTP sink.
const path = require('path');
const { extractFunctions, runOnceForAll, runner, withColdEmail } = require('./harness');

const FILE = path.join(__dirname, 'code_decide.js');
// What Send checks for since 2026-10-19: the name line, then the title line.
const IDENTITY = 'Test Sender\nFounder, Test Labs';
// A niche that signs with its own title (migration 025), the shape the build bakes.
const SITE_IDENTITY = 'Test Sender\nSoftware Engineer, Test Labs';
const transform = withColdEmail(IDENTITY, { research_site: SITE_IDENTITY });
// The two signatures in the queue: the template's (Section 5, since
// 2026-10-19) and the name / title / phone of everything written before.
const SIG = 'Cheers!\n' + IDENTITY;
const OLD_SIG = IDENTITY + '\n+10000000000';
const { decide, warmupState, ceilingForWeek, localClock, normaliseBody } = extractFunctions(
  FILE, '// Node body',
  ['decide', 'warmupState', 'ceilingForWeek', 'localClock', 'normaliseBody'],
  transform
);

const t = runner('Workflow 6 -- Decide Send');

const OPT = "If this isn't relevant, reply 'no' and I won't follow up.";
const BODY = 'Hi there,\n\nWe have yet to be properly introduced. Klixar has 2 trials recruiting right now. ' +
  'Would you like to learn more?\n\n' + SIG;
const OLD_BODY = 'Hello,\n\nYour site lists oncology work. Would you like the recording?\n\n' + OPT + '\n\n' + OLD_SIG;

// Monday 2026-09-14 15:00 UTC = 20:00 PKT, sender-day 2026-09-14.
// Argentina 12:00, Mexico 09:00, Poland 16:00 -- at work.
// Egypt 17:00, Turkey 18:00, India 20:30 -- not.
const CLOCK = '2026-09-14T15:00:00.000Z';
const ALWAYS = () => 0;

function cand(over) {
  return Object.assign({
    draft_id: 31, lead_id: 7, channel: 'email', status: 'approved', variant: 'role-inbox',
    subject: 'question about your protocol docs', body: BODY, domain: 'klixar.com',
    country: 'Argentina', lead_status: 'drafted', to_addr: 'hello@klixar.com', verified: true,
    lead_domain_blocked: false, recipient_domain_blocked: false, prior_sends: 0,
    prior_manual_sends: 0, follow_ups_sent: 0, replied: false, bounced: false,
  }, over);
}

function st(over) {
  return Object.assign({
    clock: CLOCK, min_gap_min: 0, send_probability: 1,
    // docs/tenancy.md 6: the active site (test_tenant_guards.js covers standby and a missing row).
    site_state: 'active',
    sent_mirror_synced_at: '2026-09-14T14:55:00.000Z',
    first_external_send_at: null, recent_sends: [], last_external_send_at: null,
    unconfirmed_workflow_sends: [], candidates: [cand()],
  }, over);
}

const at = (iso, kind) => ({ at: iso, kind: kind || 'sent-folder' });
const FOUR_TODAY = ['04', '05', '06', '07'].map((h) => at('2026-09-14T' + h + ':00:00Z'));

// --- the warm-up ceiling -----------------------------------------------------
let d = decide(st(), ALWAYS);
t.check('empty Sent history -> warm-up not started: day 1 of week 1, ceiling 5',
  [d.warmup.history, d.warmup.day_index, d.warmup.week, d.warmup.ceiling, d.warmup.sent_today],
  ['empty', 0, 1, 5, 0]);
t.check('... and the first send goes out', [d.send, d.reason], [true, 'send']);

d = decide(st({ first_external_send_at: '2026-09-14T04:00:00Z', recent_sends: FOUR_TODAY }), ALWAYS);
t.check('week-1 day, 4 already sent -> the 5th send is ALLOWED (the ceiling is 5)',
  [d.warmup.week, d.warmup.sent_today, d.warmup.remaining, d.send], [1, 4, 1, true]);

const FIVE_TODAY = FOUR_TODAY.concat([at('2026-09-14T08:00:00Z')]);
d = decide(st({ first_external_send_at: '2026-09-14T04:00:00Z', recent_sends: FIVE_TODAY }), ALWAYS);
t.check('week-1 day, 5 already sent -> the 6th send is REFUSED',
  [d.send, d.reason, d.warmup.remaining, d.payload], [false, 'ceiling-reached', 0, null]);
t.check('... the refusal names the ceiling', d.detail,
  'Week 1 ceiling is 5/day; 5 external send(s) already on sender-day 2026-09-14.');
t.check('... while a recipient was eligible and at work -- nothing else stopped it',
  d.eligible.filter((e) => e.in_window).map((e) => e.draft_id), [31]);

d = decide(st({
  first_external_send_at: '2026-09-14T04:00:00Z',
  recent_sends: FOUR_TODAY.concat([at('2026-09-14T08:00:00Z', 'claim')]),
}), ALWAYS);
t.check('an in-flight claim (SMTP outcome unknown) counts toward the ceiling', d.reason, 'ceiling-reached');

let w = warmupState(st({
  first_external_send_at: '2026-09-13T10:00:00Z',
  recent_sends: [at('2026-09-13T18:59:59Z'), at('2026-09-13T19:00:00Z')],
}), Date.parse(CLOCK));
t.check("the day is the SENDER's: 23:59:59 PKT is yesterday, 00:00:00 PKT is today",
  [w.sender_day, w.day_start, w.day_end, w.sent_today],
  ['2026-09-14', '2026-09-13T19:00:00.000Z', '2026-09-14T19:00:00.000Z', 1]);

const week = (first) => {
  const s = warmupState(st({ first_external_send_at: first }), Date.parse(CLOCK));
  return [s.day_index, s.week, s.ceiling];
};
t.check('first external send 6 sender-days ago -> still week 1', week('2026-09-08T10:00:00Z'), [6, 1, 5]);
t.check('7 sender-days ago -> week 2, 10/day', week('2026-09-07T10:00:00Z'), [7, 2, 10]);
t.check('a send at 20:00 UTC on the 7th is 01:00 PKT on the 8th -> 6 days, week 1',
  week('2026-09-07T20:00:00Z'), [6, 1, 5]);
t.check('14 days -> week 3, 15/day', week('2026-08-31T10:00:00Z'), [14, 3, 15]);
t.check('21 days -> week 4, 20/day', week('2026-08-24T10:00:00Z'), [21, 4, 20]);
t.check('28 days -> week 5, 50/day (raised 2026-10-19, operator decision)', week('2026-08-17T10:00:00Z'), [28, 5, 50]);
t.check('months in -> still 50, the hard ceiling', week('2026-01-05T10:00:00Z')[2], 50);
t.check('ceiling by week 1..6 and 52', [1, 2, 3, 4, 5, 6, 52].map(ceilingForWeek), [5, 10, 15, 20, 50, 50, 50]);
{
  // The live mailbox on 2026-10-19: first external send 2026-09-15 -> day 34, week 5.
  const s = warmupState(st({ first_external_send_at: '2026-09-15T10:09:51.000Z' }), Date.parse('2026-10-19T09:00:00Z'));
  t.check('the live mailbox on 2026-10-19 is in week 5 -> 50/day', [s.day_index, s.week, s.ceiling], [34, 5, 50]);
  const full = Array.from({ length: 50 }, (_, i) => at(new Date(Date.parse('2026-09-13T19:05:00Z') + i * 60000).toISOString()));
  const d50 = decide(st({ first_external_send_at: '2026-08-01T10:00:00Z', recent_sends: full }), ALWAYS);
  t.check('50 external sends on the sender-day -> ceiling-reached', [d50.send, d50.reason], [false, 'ceiling-reached']);
  const d49 = decide(st({ first_external_send_at: '2026-08-01T10:00:00Z', recent_sends: full.slice(1) }), ALWAYS);
  t.check('49 -> the 50th still goes, and the payload carries ceiling 50 for the claim',
    [d49.send, d49.payload && d49.payload.ceiling], [true, 50]);
}

// --- the safety brake (Section 9, operator decision 2026-10-19; migration 021) --
const PAUSE = { id: 7, reason: 'bounce-rate', detail: '5 of the 40 emails sent since 2026-10-16 09:00 UTC bounced (12.5%), over the 10% brake. Bounced: a.com, b.com.',
  tripped_at: '2026-09-14T14:50:00.000Z', alerted_at: null };
const COMPLAINT = { id: 8, reason: 'spam-complaint', detail: '1 spam complaint(s): 2026-09-14 from x@y.com "Re: hi".',
  tripped_at: '2026-09-14T14:55:00.000Z', alerted_at: null };
d = decide(st({ pauses: [PAUSE], operator_email: 'Operator@Example.com' }), ALWAYS);
t.check('an open pause stops the tick, though a draft is eligible and in hours', [d.send, d.reason, d.payload], [false, 'send-paused', null]);
t.check('... the reason names what tripped and how to resume',
  d.detail.includes('bounce rate over the brake') && d.detail.includes('12.5%') && d.detail.includes('Clear send_pauses'), true);
t.check('... and the operator is alerted: to, subject, the pause ids',
  [d.alert.notify, d.alert.to, d.alert.subject, d.alert.pause_ids],
  [true, 'Operator@Example.com', '[Nova Scout] Send paused: bounce rate over the brake', [7]]);
t.check('... the alert says what tripped, that it does not lift on its own, and the SQL that resumes it',
  [d.alert.text.includes(PAUSE.detail), d.alert.text.includes('does not lift on its own'),
    d.alert.text.includes("UPDATE send_pauses SET cleared_at = now()"), d.alert.text.includes('Send Reply) are not paused')],
  [true, true, true, true]);
d = decide(st({ pauses: [Object.assign({}, PAUSE, { alerted_at: '2026-09-14T14:51:00.000Z' })], operator_email: 'op@example.com' }), ALWAYS);
t.check('an alerted pause still stops the tick -- but no second alert', [d.reason, d.alert.notify, d.alert.pause_ids], ['send-paused', false, []]);
d = decide(st({ pauses: [Object.assign({}, PAUSE, { alerted_at: '2026-09-14T14:51:00.000Z' }), COMPLAINT],
  operator_email: 'op@example.com' }), ALWAYS);
t.check('a new complaint on top of an alerted bounce pause -> one alert for the new one, naming both',
  [d.reason, d.alert.notify, d.alert.pause_ids, d.alert.subject],
  ['send-paused', true, [8], '[Nova Scout] Send paused: bounce rate over the brake; spam complaint']);
d = decide(st({ pauses: [COMPLAINT], operator_email: '' }), ALWAYS);
t.check('no operator address -> nobody to alert, but Send stays paused', [d.send, d.reason, d.alert.notify], [false, 'send-paused', false]);
d = decide(st({ pauses: [PAUSE], operator_email: 'op@example.com', sent_mirror_synced_at: null }), ALWAYS);
t.check('the brake is checked before the Sent mirror: paused wins, and the alert still goes', [d.reason, d.alert.notify], ['send-paused', true]);
d = decide(st({ pauses: [], operator_email: 'op@example.com' }), ALWAYS);
t.check('no pause -> sends as before, and no alert', [d.send, d.reason, d.alert.notify], [true, 'send', false]);
d = decide(st({ operator_email: 'op@example.com' }), ALWAYS);
t.check('pauses missing from the row (old Load Send State) -> treated as none', [d.send, d.alert.notify], [true, false]);

// --- can the count be trusted? -----------------------------------------------
d = decide(st({ sent_mirror_synced_at: null }), ALWAYS);
t.check('the Sent mirror has never read the folder -> refuse, whatever else is true',
  [d.send, d.reason], [false, 'sent-mirror-never-ran']);
d = decide(st({ unconfirmed_workflow_sends: [{ message_id: '<a@x>', sent_at: '2026-09-14T14:40:00Z' }] }), ALWAYS);
t.check('a workflow send 20 min old that the mirror has not seen -> refuse', d.reason, 'sent-mirror-behind');
d = decide(st({ unconfirmed_workflow_sends: [{ message_id: '<a@x>', sent_at: '2026-09-14T14:50:00Z' }] }), ALWAYS);
t.check('... 10 min old is inside the grace period', d.reason, 'send');

// --- Section 6: LinkedIn is sent by a human ----------------------------------
let threw = '';
try { decide(st({ candidates: [cand({ draft_id: 32, channel: 'linkedin' })] }), ALWAYS); } catch (e) { threw = e.message; }
t.check('a LinkedIn draft reaching the node stops the whole tick', /^Section 6 violation/.test(threw), true);
threw = '';
try { decide(st({ candidates: [cand(), cand({ draft_id: 32, channel: 'linkedin' })] }), ALWAYS); } catch (e) { threw = e.message; }
t.check('... even when a sendable email draft is also present', /^Section 6 violation/.test(threw), true);

// --- per-draft eligibility ---------------------------------------------------
const reasonFor = (over) => {
  const out = decide(st({ candidates: [cand(over)] }), ALWAYS);
  return out.excluded.length ? out.excluded[0].reason : (out.send ? 'eligible' : out.reason);
};
[
  ['pending draft', { status: 'pending' }, 'not-approved'],
  ['rejected draft', { status: 'rejected' }, 'not-approved'],
  ['draft already sent', { status: 'sent' }, 'not-approved'],
  ['lead domain on the blocklist', { lead_domain_blocked: true }, 'blocklisted-domain'],
  ['recipient domain on the blocklist', { recipient_domain_blocked: true }, 'blocklisted-recipient-domain'],
  ['contact not verified (Section 9, Workflow 3b)', { verified: false }, 'contact-unverified'],
  ['no address', { to_addr: null }, 'no-valid-address'],
  ['malformed address', { to_addr: 'hello at klixar.com' }, 'no-valid-address'],
  ['low-context variant, even though a human approved it', { variant: 'low-context/role-inbox' }, 'low-context'],
  ['low-context note as the body', { variant: 'role-inbox', body: 'NOT DRAFTED -- low context.\n\nFound: a city' }, 'low-context'],
  ['empty subject', { subject: '  ' }, 'no-subject'],
  ['a template body: no opt-out sentence, no phone (Section 5, 2026-10-19)', { body: BODY }, 'eligible'],
  ['a body written before 2026-10-19: opt-out line, name / title / phone', { body: OLD_BODY }, 'eligible'],
  ['signed as a previous sender identity', { body: BODY.replace(IDENTITY, 'Fatima\nFounder, Test Labs') }, 'stale-signature'],
  ['the title line missing', { body: BODY.replace('\nFounder, Test Labs', '') }, 'stale-signature'],
  ['name and title run together on one line', { body: BODY.replace(IDENTITY, 'Test Sender, Founder, Test Labs') }, 'stale-signature'],
  // Migration 025: a body is checked for ITS lead's niche's identity.
  ['research-site niche, signed with the niche\'s own title', { niche: 'research_site', body: BODY.replace(IDENTITY, SITE_IDENTITY) }, 'eligible'],
  ['research-site niche, signed with the CRO title', { niche: 'research_site', body: BODY }, 'stale-signature'],
  ['CRO niche, signed with the research-site title', { niche: 'cro', body: BODY.replace(IDENTITY, SITE_IDENTITY) }, 'stale-signature'],
  ['no niche at all (a Trialsites lead): the sender identity, as before', { niche: null, body: BODY }, 'eligible'],
  ['research-site niche: the whole-email rule still applies to its text',
    { niche: 'research_site', body: 'Hi there,\n\nSend to this email mailto:x@y.com\n\nCheers!\n' + SITE_IDENTITY },
    'not-an-email:too-short:6-words'],
  ['the identity only inside a quoted earlier email, not signed by this one',
    { variant: 'follow-up-1', lead_status: 'sent', prior_sends: 1,
      body: 'Hi there,\n\nJust bringing this back.\n\nCheers!\n\nOn Mon, 05 Oct 2026, Test Sender wrote:\n> Hi there,\n>\n> ' +
        IDENTITY.split('\n').join('\n> ') }, 'stale-signature'],
  ['two URLs (Section 5 allows one)', { body: BODY.replace('Would you', 'See https://a.example and www.b.example. Would you') }, 'too-many-urls'],
  // Draft 350, 2026-10-24: an operator EDIT that was an instruction. It kept the
  // greeting and carried the signature (with phone), so every other check passed.
  ['draft 350: an EDIT that was an instruction -- greeting, signature, five words of message',
    { body: 'Hi there,\n\nSend to this email mailto:bdteam@jss.example\n\n' + IDENTITY + '\n+923178485713' },
    'not-an-email:too-short:5-words'],
  ['an address written into the message', { body: BODY.replace('Would you', 'Or write to bd@klixar.example. Would you') },
    'not-an-email:address-in-text'],
  ['... a bare mailto: too', { body: BODY.replace('Would you', 'Or use mailto: the team. Would you') },
    'not-an-email:address-in-text'],
  ['no greeting line', { body: BODY.replace('Hi there,\n\n', '') }, 'not-an-email:no-greeting'],
  ['"Hello Dr. Novak," is a greeting', { body: BODY.replace('Hi there,', 'Hello Dr. Novak,') }, 'eligible'],
  ['nineteen words of message are too few', { body: 'Hi there,\n\n' + Array(19).fill('word').join(' ') + '\n\n' + IDENTITY },
    'not-an-email:too-short:19-words'],
  ['twenty are enough', { body: 'Hi there,\n\n' + Array(20).fill('word').join(' ') + '\n\n' + IDENTITY }, 'eligible'],
  ['country outside Section 12', { country: 'Narnia' }, 'unknown-country:Narnia'],
  ['first touch to a lead the workflow already emailed', { prior_sends: 1 }, 'already-contacted'],
  ['first touch to a lead the operator emailed by hand', { prior_manual_sends: 1 }, 'already-contacted'],
  ['first touch to a lead already at sent', { lead_status: 'sent' }, 'lead-status:sent'],
  ['lead that replied', { replied: true }, 'lead-replied'],
  ['lead whose address bounced', { bounced: true }, 'lead-bounced'],
  ['follow-up with no first touch', { variant: 'follow-up-1', lead_status: 'sent' }, 'follow-up-without-first-touch'],
  ['a third follow-up', { variant: 'follow-up-3', lead_status: 'sent', prior_sends: 3, follow_ups_sent: 2 }, 'follow-ups-exhausted'],
  ['one URL is fine', { body: BODY.replace('Would you', 'See https://a.example. Would you') }, 'eligible'],
  ['follow-up 1 after a first touch', { variant: 'follow-up-1', lead_status: 'sent', prior_sends: 1 }, 'eligible'],
  ['CRLF and trailing spaces from a grid edit', { body: BODY.replace(/\n/g, '  \r\n') }, 'eligible'],
].forEach(([label, over, want]) => t.check(label + ' -> ' + want, reasonFor(over), want));

d = decide(st({ candidates: [cand({ status: 'pending' }), cand({ draft_id: 39, variant: 'low-context/role-inbox' })] }), ALWAYS);
t.check('nothing eligible -> no send, and every draft says why',
  [d.send, d.reason, d.excluded.map((x) => x.draft_id + ':' + x.reason)],
  [false, 'no-eligible-draft', ['31:not-approved', '39:low-context']]);

// --- the recipient's business hours ------------------------------------------
const lc = (country, iso) => {
  const r = localClock(country, Date.parse(iso));
  return r && [r.local, r.in_window];
};
t.check('Mon 15:00Z: Argentina 12:00 -> at work', lc('Argentina', CLOCK), ['Mon 12:00', true]);
t.check('Mon 15:00Z: Mexico 09:00 -> at work (opening minute)', lc('Mexico', CLOCK), ['Mon 09:00', true]);
t.check('Mon 15:00Z: Poland 16:00 -> at work', lc('Poland', CLOCK), ['Mon 16:00', true]);
t.check('Mon 15:00Z: Egypt 17:00 -> not (closing minute is outside)', lc('Egypt', CLOCK), ['Mon 17:00', false]);
t.check('Mon 15:00Z: Turkey 18:00 -> not', lc('Turkey', CLOCK), ['Mon 18:00', false]);
t.check('Mon 15:00Z: India 20:30 -> not (half-hour offset)', lc('India', CLOCK), ['Mon 20:30', false]);
t.check('India opens at 03:30Z', lc('India', '2026-09-14T03:30:00Z'), ['Mon 09:00', true]);
t.check('... and is shut at 03:29Z', lc('India', '2026-09-14T03:29:00Z'), ['Mon 08:59', false]);
t.check('Egypt works Sunday', lc('Egypt', '2026-09-13T08:00:00Z'), ['Sun 10:00', true]);
t.check('Egypt does not work Friday', lc('Egypt', '2026-09-18T08:00:00Z'), ['Fri 10:00', false]);
// Weekend sending (Section 9, operator decision 2026-10-24): Saturday and
// Sunday send everywhere, in the same local window; Friday stays shut where
// the statutory weekend is Friday-Saturday.
t.check('Argentina sends on Saturday', lc('Argentina', '2026-09-19T15:00:00Z'), ['Sat 12:00', true]);
t.check('Argentina sends on Sunday', lc('Argentina', '2026-09-20T15:00:00Z'), ['Sun 12:00', true]);
t.check('... but not before 09:00 on a Saturday', lc('Argentina', '2026-09-19T11:59:00Z'), ['Sat 08:59', false]);
t.check('... nor from 17:00 on a Sunday', lc('Argentina', '2026-09-20T20:00:00Z'), ['Sun 17:00', false]);
t.check('Egypt sends on Saturday, the second day of its weekend', lc('Egypt', '2026-09-19T08:00:00Z'), ['Sat 10:00', true]);
t.check('Saudi Arabia still does not send on Friday', lc('Saudi Arabia', '2026-09-18T08:00:00Z'), ['Fri 11:00', false]);
t.check('Nepal sends on Saturday, its whole weekend', lc('Nepal', '2026-09-19T05:00:00Z'), ['Sat 10:45', true]);
d = decide(st({ clock: '2026-09-19T15:00:00.000Z', sent_mirror_synced_at: '2026-09-19T14:55:00.000Z' }), ALWAYS);
t.check('a Saturday tick with an Argentine recipient at work -> sends', [d.send, d.reason], [true, 'send']);
t.check('a country outside Section 12 has no clock', localClock('Narnia', Date.parse(CLOCK)), null);

d = decide(st({ candidates: [cand({ country: 'India' })] }), ALWAYS);
t.check("eligible but outside the recipient's hours -> wait, don't send",
  [d.send, d.reason, d.eligible.length], [false, 'no-recipient-in-business-hours', 1]);
d = decide(st({ candidates: [cand({ draft_id: 33, country: 'India' }), cand({ draft_id: 35, country: 'Poland' }), cand({ draft_id: 31, country: 'Turkey' })] }), ALWAYS);
t.check('the oldest draft whose recipient is at work, skipping older ones who are not', d.payload.draft_id, 35);

// --- the lanes take turns, 1:1 (operator decision 2026-10-30) -----------------
const SITE_BODY = BODY.replace(IDENTITY, SITE_IDENTITY);
const cro = (id, over) => cand(Object.assign({ draft_id: id, niche: 'cro' }, over));
const site = (id, over) => cand(Object.assign({ draft_id: id, niche: 'research_site', body: SITE_BODY }, over));
const pick = (last, cands) => decide(st({ last_cold_send_niche: last, candidates: cands }), ALWAYS).payload.draft_id;
t.check('last cold send was a CRO -> the oldest site draft at work goes, not the older CRO one',
  pick('cro', [cro(31), cro(33), site(35), site(37)]), 35);
t.check('last cold send was a site -> the oldest CRO draft at work goes',
  pick('research_site', [cro(31), cro(33), site(35), site(37)]), 31);
t.check("... the other lane's oldest, even when it is newer than this lane's",
  pick('research_site', [site(31), site(33), cro(40)]), 40);
t.check('no cold send yet -> the oldest draft at work, as before', pick(null, [site(35), cro(31)]), 31);
t.check("the other lane has no recipient at work -> this lane's oldest goes (no lane holds up the other)",
  pick('cro', [cro(31), site(35, { country: 'India' })]), 31);
t.check('the other lane has nothing eligible -> this lane\'s oldest goes',
  pick('cro', [cro(31), site(35, { verified: false })]), 31);
t.check('a lead in no niche (a Trialsites lead) is in the CRO lane',
  [pick('cro', [cand({ draft_id: 31, niche: null }), site(35)]), pick('research_site', [cand({ draft_id: 31, niche: null }), site(35)])],
  [35, 31]);
d = decide(st({ last_cold_send_niche: 'cro', candidates: [cro(31), site(35)] }), ALWAYS);
t.check('each eligible draft names its lane in the execution', d.eligible.map((e) => e.lane), ['cro', 'research_site']);
// Ten sends in a row from a full queue, each tick handed the lane it just sent.
const queue = [cro(31), cro(32), cro(33), cro(34), cro(35), site(41), site(42), site(43), site(44), site(45)];
let last = null; const order = [];
for (let i = 0; i < 10; i++) {
  const sent = decide(st({ last_cold_send_niche: last, candidates: queue.filter((c) => order.indexOf(c.draft_id) === -1) }), ALWAYS).payload.draft_id;
  order.push(sent);
  last = queue.filter((c) => c.draft_id === sent)[0].niche;
}
t.check('ten sends from a full queue alternate CRO, site, CRO, site ... each lane oldest first',
  order, [31, 41, 32, 42, 33, 43, 34, 44, 35, 45]);
d = decide(st({ last_cold_send_niche: 'cro', candidates: [cro(31), site(35)], pauses: [{ id: 1, reason: 'bounce-rate', detail: 'x', tripped_at: CLOCK }] }), ALWAYS);
t.check('the brake still stops the tick before any turn is taken', [d.send, d.reason], [false, 'send-paused']);

// --- one message per tick ----------------------------------------------------
d = decide(st({ candidates: [cand({ draft_id: 37 }), cand({ draft_id: 31 }), cand({ draft_id: 35 })] }), ALWAYS);
t.check('three sendable drafts -> exactly one payload, the oldest',
  [d.send, d.payload.draft_id, Array.isArray(d.payload)], [true, 31, false]);
const items = runOnceForAll(FILE, [{ json: st({ candidates: [cand({ draft_id: 37 }), cand({ draft_id: 31 })] }) }], {}, transform);
t.check('the shipped node body returns ONE item per tick, never a batch', [items.length, items[0].json.payload.draft_id], [1, 31]);

// --- pacing: irregular intervals ---------------------------------------------
d = decide(st({ min_gap_min: 20, last_external_send_at: '2026-09-14T14:50:00Z' }), ALWAYS);
t.check('10 min since the last external send, 20 min floor -> wait', d.reason, 'min-gap');
d = decide(st({ min_gap_min: 20, last_external_send_at: '2026-09-14T14:35:00Z' }), ALWAYS);
t.check('25 min since -> go', d.reason, 'send');
let calls = 0;
d = decide(st({ send_probability: 0.4 }), () => { calls++; return 0.5; });
t.check('the per-tick coin flip can skip a tick', [d.reason, calls], ['random-gate', 1]);
d = decide(st({ send_probability: 0.4 }), () => 0.1);
t.check('... and can pass it', d.reason, 'send');
calls = 0;
decide(st({ sent_mirror_synced_at: null }), () => { calls++; return 0; });
t.check('the coin is never flipped once a hard guard has refused', calls, 0);

// --- the payload handed to Claim Send ----------------------------------------
d = decide(st({ candidates: [cand({ body: BODY.replace(/\n/g, '\r\n') })] }), ALWAYS);
t.check('the body sent is the normalised text that was checked', d.payload.body, BODY);
t.check('the raw body travels too, so Claim can prove nobody edited it since', d.payload.raw_body, BODY.replace(/\n/g, '\r\n'));
t.check("Claim gets the sender-day window, the ceiling and the tick's one clock",
  [d.payload.day_start, d.payload.day_end, d.payload.ceiling, d.payload.clock],
  ['2026-09-13T19:00:00.000Z', '2026-09-14T19:00:00.000Z', 5, CLOCK]);
t.check('normaliseBody leaves interior text alone', normaliseBody('a  b\r\n\r\nc  '), 'a  b\n\nc');

t.done();
