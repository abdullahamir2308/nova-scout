// Decide Send -- n8n Code node (Run Once for All Items).
//
// Section 9, Workflow 6: "Send trigger: Cron, business hours only, randomised
// intervals. Guard: query today's send count; abort if at the warm-up ceiling.
// Ceiling is enforced in the workflow, not by discipline."
//
// Every decision the send path takes is made here, from the one row "Load Send
// State" returns and ONE clock value -- so a tick cannot straddle midnight and
// count "today" against two different days. At most one message per tick:
// Section 5 wants "irregular send intervals ... never a synchronised burst".
//
// This node is not the last line of defence. "Claim Send" re-checks the
// channel, the approval, the blocklist, the unchanged body and the ceiling in
// one SQL statement under an advisory lock. A bug here can make the workflow
// send LESS, never more.

// ---------------------------------------------------------------------------
// Locked constants. build_workflow.py parses each out of NovaScout_MasterRef.md
// and refuses to build on drift.
// ---------------------------------------------------------------------------

// Section 5, warm-up schedule: [week, max sends/day]. The last row is
// open-ended -- "Week 5+ | 50 (hard ceiling)" since 2026-10-19 (operator
// decision; it was "Week 4+ | 20").
const WARMUP = [
  [1, 5],
  [2, 10],
  [3, 15],
  [4, 20],
  [5, 50],
];

// Section 5, message rules. Since 2026-10-19 no opt-out sentence and no phone
// are required in a body (operator decision); the URL cap stands.
const MAX_URLS = 1;

// Section 9: "Maximum two follow-ups, then mark lost."
const MAX_FOLLOW_UPS = 2;

// The day the ceiling counts is the SENDER's day. The ceiling is a property of
// one mailbox, so it needs one clock: Asia/Karachi, docker-compose's
// GENERIC_TIMEZONE and the IMAP pre-flight's clock. No DST there, so +05:00 is
// exact.
const SENDER_UTC_OFFSET_MIN = 300;

// Section 5: "within the recipient's business hours". The recipient's, not the
// sender's -- leads span every country ichgcp.net lists, UTC-6 to UTC+12.
//
// Approximate on purpose: fixed standard-time offsets, no DST (the operator's
// call, 2026-09-14 -- at 5-50 sends/day an hour of drift is not worth a tz
// database, and n8n's Code sandbox has no module that would give us one). A
// country that observes summer time runs one hour LATER than this table for
// part of the year, so a send the table places at 16:30 lands at 17:30 local:
// Europe, North America, the southern-hemisphere countries in their own summer
// (Chile, New Zealand, south-east Australia), and Israel, Lebanon and
// Morocco. Paraguay and Jordan are NOT on that list: both abolished summer
// time and sit permanently on one offset (Paraguay UTC-3 since October 2024,
// Jordan UTC+3 since 2022, Mexico 2022, Brazil 2019, Turkey 2016), which is
// what this table carries. Egypt IS on the list -- it brought summer time back
// in 2023. Morocco drifts the other way: permanently UTC+1, stepping back to
// UTC+0 for Ramadan, so the window lands an hour EARLY that month. It never sends before 09:00 local, and never on a
// statutory weekend day other than Saturday or Sunday (WEEKEND_SEND_DAYS below).
//
// `weekend` is each country's statutory weekend, 0=Sunday .. 6=Saturday:
// Friday-Saturday across the Gulf and most of the Arab world plus Israel,
// Bangladesh, Algeria, Djibouti and Mauritania; Saturday alone in Nepal;
// Saturday-Sunday everywhere else -- the UAE included, since 2022.
//
// Keys are the 133 countries of Section 12's "Business-hours clocks" table,
// which is every country the scraper includes: the core 13 at their locked
// spelling plus canonical_name(slug) for the rest, so the clock is found by the
// same string leads.country carries. The build refuses to generate if this
// table and the doc's disagree, so a country cannot ship without a clock -- and
// a lead whose country has none is stopped at Assess Grounding and the Approval
// Gate before any model call, not only here (Section 12).
const COUNTRY_CLOCKS = {
  // --- the core 13 (Section 12 "Geographies"); values unchanged since 2026-09-14
  'Turkey':                  { utc_offset_min: 180,  weekend: [6, 0] },
  'Mexico':                  { utc_offset_min: -360, weekend: [6, 0] },
  'India':                   { utc_offset_min: 330,  weekend: [6, 0] },
  'Pakistan':                { utc_offset_min: 300,  weekend: [6, 0] },
  'Egypt':                   { utc_offset_min: 120,  weekend: [5, 6] },
  'Poland':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Romania':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'Hungary':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Czech Republic':          { utc_offset_min: 60,   weekend: [6, 0] },
  'UAE':                     { utc_offset_min: 240,  weekend: [6, 0] },
  'South Africa':            { utc_offset_min: 120,  weekend: [6, 0] },
  'Brazil':                  { utc_offset_min: -180, weekend: [6, 0] },
  'Argentina':               { utc_offset_min: -180, weekend: [6, 0] },

  // --- Europe
  'Albania':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Armenia':                 { utc_offset_min: 240,  weekend: [6, 0] },
  'Austria':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Azerbaijan':              { utc_offset_min: 240,  weekend: [6, 0] },
  'Belgium':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Bosnia and Herzegovina':  { utc_offset_min: 60,   weekend: [6, 0] },
  'Bulgaria':                { utc_offset_min: 120,  weekend: [6, 0] },
  'Croatia':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Cyprus':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Denmark':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Estonia':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'Finland':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'France':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Georgia':                 { utc_offset_min: 240,  weekend: [6, 0] },
  'Germany':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Greece':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Ireland':                 { utc_offset_min: 0,    weekend: [6, 0] },
  'Italy':                   { utc_offset_min: 60,   weekend: [6, 0] },
  'Kosovo':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Latvia':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Lithuania':               { utc_offset_min: 120,  weekend: [6, 0] },
  'Luxembourg':              { utc_offset_min: 60,   weekend: [6, 0] },
  'Macedonia':               { utc_offset_min: 60,   weekend: [6, 0] },
  'Malta':                   { utc_offset_min: 60,   weekend: [6, 0] },
  'Moldova':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'Montenegro':              { utc_offset_min: 60,   weekend: [6, 0] },
  'Netherlands':             { utc_offset_min: 60,   weekend: [6, 0] },
  'Norway':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Portugal':                { utc_offset_min: 0,    weekend: [6, 0] },
  'Serbia':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Slovakia':                { utc_offset_min: 60,   weekend: [6, 0] },
  'Slovenia':                { utc_offset_min: 60,   weekend: [6, 0] },
  'Spain':                   { utc_offset_min: 60,   weekend: [6, 0] },
  'Sweden':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Switzerland':             { utc_offset_min: 60,   weekend: [6, 0] },
  'Ukraine':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'United Kingdom':          { utc_offset_min: 0,    weekend: [6, 0] },

  // --- the Americas
  'Bahamas':                 { utc_offset_min: -300, weekend: [6, 0] },
  'Canada':                  { utc_offset_min: -300, weekend: [6, 0] },
  'Chile':                   { utc_offset_min: -240, weekend: [6, 0] },
  'Colombia':                { utc_offset_min: -300, weekend: [6, 0] },
  'Costa Rica':              { utc_offset_min: -360, weekend: [6, 0] },
  'Dominican Republic':      { utc_offset_min: -240, weekend: [6, 0] },
  'Ecuador':                 { utc_offset_min: -300, weekend: [6, 0] },
  'El Salvador':             { utc_offset_min: -360, weekend: [6, 0] },
  'Guatemala':               { utc_offset_min: -360, weekend: [6, 0] },
  'Jamaica':                 { utc_offset_min: -300, weekend: [6, 0] },
  'Panama':                  { utc_offset_min: -300, weekend: [6, 0] },
  'Paraguay':                { utc_offset_min: -180, weekend: [6, 0] },
  'Peru':                    { utc_offset_min: -300, weekend: [6, 0] },
  'Saint Lucia':             { utc_offset_min: -240, weekend: [6, 0] },
  'Suriname':                { utc_offset_min: -180, weekend: [6, 0] },
  'Trinidad and Tobago':     { utc_offset_min: -240, weekend: [6, 0] },
  'USA':                     { utc_offset_min: -300, weekend: [6, 0] },
  'Uruguay':                 { utc_offset_min: -180, weekend: [6, 0] },

  // --- Asia-Pacific
  'Australia':               { utc_offset_min: 600,  weekend: [6, 0] },
  'Bangladesh':              { utc_offset_min: 360,  weekend: [5, 6] },
  'Cambodia':                { utc_offset_min: 420,  weekend: [6, 0] },
  'China':                   { utc_offset_min: 480,  weekend: [6, 0] },
  'Hong Kong':               { utc_offset_min: 480,  weekend: [6, 0] },
  'Indonesia':               { utc_offset_min: 420,  weekend: [6, 0] },
  'Japan':                   { utc_offset_min: 540,  weekend: [6, 0] },
  'Kazakhstan':              { utc_offset_min: 300,  weekend: [6, 0] },
  'Kyrgyzstan':              { utc_offset_min: 360,  weekend: [6, 0] },
  'Malaysia':                { utc_offset_min: 480,  weekend: [6, 0] },
  'Mongolia':                { utc_offset_min: 480,  weekend: [6, 0] },
  'Nepal':                   { utc_offset_min: 345,  weekend: [6] },
  'New Zealand':             { utc_offset_min: 720,  weekend: [6, 0] },
  'Papua New Guinea':        { utc_offset_min: 600,  weekend: [6, 0] },
  'Philippines':             { utc_offset_min: 480,  weekend: [6, 0] },
  'Singapore':               { utc_offset_min: 480,  weekend: [6, 0] },
  'South Korea':             { utc_offset_min: 540,  weekend: [6, 0] },
  'Sri Lanka':               { utc_offset_min: 330,  weekend: [6, 0] },
  'Taiwan':                  { utc_offset_min: 480,  weekend: [6, 0] },
  'Thailand':                { utc_offset_min: 420,  weekend: [6, 0] },
  'Turkmenistan':            { utc_offset_min: 300,  weekend: [6, 0] },
  'Uzbekistan':              { utc_offset_min: 300,  weekend: [6, 0] },
  'Vietnam':                 { utc_offset_min: 420,  weekend: [6, 0] },

  // --- the Middle East and North Africa
  'Algeria':                 { utc_offset_min: 60,   weekend: [5, 6] },
  'Bahrain':                 { utc_offset_min: 180,  weekend: [5, 6] },
  'Israel':                  { utc_offset_min: 120,  weekend: [5, 6] },
  'Jordan':                  { utc_offset_min: 180,  weekend: [5, 6] },
  'Kuwait':                  { utc_offset_min: 180,  weekend: [5, 6] },
  'Lebanon':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'Morocco':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Oman':                    { utc_offset_min: 240,  weekend: [5, 6] },
  'Qatar':                   { utc_offset_min: 180,  weekend: [5, 6] },
  'Saudi Arabia':            { utc_offset_min: 180,  weekend: [5, 6] },
  'Tunisia':                 { utc_offset_min: 60,   weekend: [6, 0] },

  // --- sub-Saharan Africa
  'Angola':                  { utc_offset_min: 60,   weekend: [6, 0] },
  'Benin':                   { utc_offset_min: 60,   weekend: [6, 0] },
  'Burkina Faso':            { utc_offset_min: 0,    weekend: [6, 0] },
  'Burundi':                 { utc_offset_min: 120,  weekend: [6, 0] },
  'Cameroon':                { utc_offset_min: 60,   weekend: [6, 0] },
  'Congo':                   { utc_offset_min: 60,   weekend: [6, 0] },
  "Cote d'Ivoire":           { utc_offset_min: 0,    weekend: [6, 0] },
  'DR Congo':                { utc_offset_min: 60,   weekend: [6, 0] },
  'Djibouti':                { utc_offset_min: 180,  weekend: [5, 6] },
  'Equatorial Guinea':       { utc_offset_min: 60,   weekend: [6, 0] },
  'Ethiopia':                { utc_offset_min: 180,  weekend: [6, 0] },
  'Gabon':                   { utc_offset_min: 60,   weekend: [6, 0] },
  'Gambia':                  { utc_offset_min: 0,    weekend: [6, 0] },
  'Ghana':                   { utc_offset_min: 0,    weekend: [6, 0] },
  'Guinea':                  { utc_offset_min: 0,    weekend: [6, 0] },
  'Kenya':                   { utc_offset_min: 180,  weekend: [6, 0] },
  'Liberia':                 { utc_offset_min: 0,    weekend: [6, 0] },
  'Madagascar':              { utc_offset_min: 180,  weekend: [6, 0] },
  'Malawi':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Mali':                    { utc_offset_min: 0,    weekend: [6, 0] },
  'Mauritania':              { utc_offset_min: 0,    weekend: [5, 6] },
  'Mauritius':               { utc_offset_min: 240,  weekend: [6, 0] },
  'Mozambique':              { utc_offset_min: 120,  weekend: [6, 0] },
  'Nigeria':                 { utc_offset_min: 60,   weekend: [6, 0] },
  'Rwanda':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Senegal':                 { utc_offset_min: 0,    weekend: [6, 0] },
  'Tanzania':                { utc_offset_min: 180,  weekend: [6, 0] },
  'Togo':                    { utc_offset_min: 0,    weekend: [6, 0] },
  'Uganda':                  { utc_offset_min: 180,  weekend: [6, 0] },
  'Zambia':                  { utc_offset_min: 120,  weekend: [6, 0] },
  'Zimbabwe':                { utc_offset_min: 120,  weekend: [6, 0] },
};

// Looked up case-insensitively. leads.country is written canonically by the
// scraper, so case never varies in practice -- but a lead imported by hand and
// typed "poland" would otherwise be refused as unknown-country with a clock
// sitting right there, and the drafting guard (code_assess.js, code_approval.js)
// and the claims library's proof matching both already ignore case. All three
// agreeing matters more than strictness here.
const CLOCK_BY_KEY = {};
Object.keys(COUNTRY_CLOCKS).forEach(function (name) {
  CLOCK_BY_KEY[name.toLowerCase()] = COUNTRY_CLOCKS[name];
});

function clockFor(country) {
  return CLOCK_BY_KEY[str(country).toLowerCase()] || null;
}

// Local business hours, minutes after local midnight, half-open [start, end).
const BUSINESS_START_MIN = 9 * 60;
const BUSINESS_END_MIN = 17 * 60;

// Section 9, Workflow 6, "Weekend sending" (operator decision 2026-10-24):
// Saturday and Sunday are sending days everywhere, in the same 09:00-17:00
// local window. A statutory weekend day that is neither (Friday in the
// Friday-Saturday countries) still sends nothing. 0=Sunday .. 6=Saturday.
const WEEKEND_SEND_DAYS = [6, 0];

// A workflow send the Sent-folder mirror has not seen after this long means the
// mirror is not reading the folder. Zoho files a submitted message into Sent
// within seconds; fifteen minutes is generous.
const MIRROR_GRACE_MIN = 15;

// Who this build signs as: the sender's name line followed by the title line
// (NOVASCOUT_SENDER_NAME / _TITLE), substituted at build time. A body that does
// not carry both, as whole lines, was drafted under a different identity. Both
// signatures in the queue carry them -- the template's "Cheers!" / name / title
// (Section 5, since 2026-10-19) and the name / title / phone of everything
// written before -- so this is the one check both pass.
const SENDER_IDENTITY = __SENDER_IDENTITY__;

// A niche that signs with another title (migration 025): the research-site
// niche's emails end "Abdullah Amir" / "Software Engineer, Amitrix Labs" -- its
// template's sign-off, substituted at build time. A body is checked for the
// identity of ITS lead's niche (Load Send State's `niche`); every other lead,
// every CRO among them, is checked for SENDER_IDENTITY exactly as before.
const NICHE_IDENTITIES = __NICHE_IDENTITIES__;

function identityFor(c) {
  const n = str(c && c.niche);
  return Object.prototype.hasOwnProperty.call(NICHE_IDENTITIES, n) ? NICHE_IDENTITIES[n] : SENDER_IDENTITY;
}

// ---------------------------------------------------------------------------
// Tenancy (docs/tenancy.md sections 5, 6 and 8e; W3, 2026-11-28)
// ---------------------------------------------------------------------------

// The tenant this build is for: 'operator' (amitrix) or 'client', substituted
// at build time from tenants/<id>/tenant.json. A client's every body must end
// with the opt-out line, whatever the settings table says.
const TENANT_KIND = __TENANT_KIND__;

// The site lock, belt and braces (section 6): deploy/ writes settings.site_state
// into every tenant database. Only 'active' sends; a missing row is not active.
const SITE_STATE_ACTIVE = 'active';

// The opt-out rule for this tick, from Load Send State's settings: required for
// a client tenant (baked or in settings.tenant_kind) or whenever
// settings.opt_out_enabled is 'true'; the line is settings.opt_out_text.
function optOutRule(state) {
  const required = TENANT_KIND === 'client' || str(state.tenant_kind) === 'client' ||
    str(state.opt_out_enabled) === 'true';
  return { required: required, text: required ? str(state.opt_out_text) : '' };
}

// Why a body breaks the opt-out rule, or null. The line is the LAST line,
// exactly settings.opt_out_text, and appears once as a whole line (section 8e:
// body.rstrip() + blank line + text). Templates add it; Send never does.
function optOutProblem(body, rule) {
  if (!rule || !rule.required) return null;
  if (!rule.text) return 'opt-out-text-unset';
  const lines = normaliseBody(body).split('\n');
  if (lines[lines.length - 1] !== rule.text) return 'opt-out-line-not-last';
  if (lines.filter(function (ln) { return ln === rule.text; }).length !== 1) return 'opt-out-line-repeated';
  if (lines.length < 3 || lines[lines.length - 2] !== '') return 'opt-out-line-not-separated';
  return null;
}

// settings.warmup_start (section 5): NULL/absent = the warm-up counts from this
// mailbox's first external send, as it always has; a 'YYYY-MM-DD' sender-day
// pins it (amitrix: 2026-09-15, the day its first external send went). Anything
// else stops the tick -- a ceiling computed from a misread date is no ceiling.
function warmupStartSetting(state) {
  const v = str(state.warmup_start);
  if (!v) return { day: null, problem: null };
  const t = Date.parse(v + 'T00:00:00Z');
  if (!/^\d{4}-\d{2}-\d{2}$/.test(v) || isNaN(t) || new Date(t).toISOString().slice(0, 10) !== v) {
    return { day: null, problem: 'settings.warmup_start ' + JSON.stringify(v) + ' is not a YYYY-MM-DD date' };
  }
  return { day: v, problem: null };
}

// settings.daily_cap (section 5): a whole number >= 1 that can lower the
// ceiling, never raise it above Section 5's last row (50). Absent = no extra cap.
function dailyCapSetting(state) {
  const v = str(state.daily_cap);
  const top = WARMUP[WARMUP.length - 1][1];
  if (!v) return { cap: top, problem: null };
  if (!/^\d+$/.test(v) || Number(v) < 1) {
    return { cap: null, problem: 'settings.daily_cap ' + JSON.stringify(v) + ' is not a whole number of at least 1' };
  }
  return { cap: Math.min(Number(v), top), problem: null };
}

// The send queue's lanes (operator decision 2026-10-30): a niche's drafts are
// one lane, and a lead in no niche (a Trialsites lead) is on the CRO path, so it
// is in the CRO lane. Load Send State names the last cold send's lane the same
// way (coalesce(niche, 'cro')).
function laneOf(niche) {
  return str(niche) || 'cro';
}

// coldEmailProblem() (code_cold_email.js, shared with Decide Command) finds the
// message by the sender's identity lines. A niche body is judged on the same
// text with its own identity lines in that place -- the shape rule is the one
// rule, wherever the email signs.
function asSenderIdentity(body, identity) {
  if (identity === SENDER_IDENTITY) return body;
  return ('\n' + body + '\n').replace('\n' + identity + '\n', '\n' + SENDER_IDENTITY + '\n').slice(1, -1);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const MS_MIN = 60 * 1000;
const MS_DAY = 24 * 60 * MS_MIN;

const URL_RE = /\b(?:https?:\/\/|www\.)[^\s<>()]+/gi;
const EMAIL_RE = /^[^\s@<>(),;:"']+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$/;

function str(v) {
  return v === null || v === undefined ? '' : String(v).trim();
}

function ms(v) {
  if (v === null || v === undefined || v === '') return null;
  const t = new Date(v).getTime();
  return isNaN(t) ? null : t;
}

function iso(t) {
  return new Date(t).toISOString();
}

// What gets checked is what gets sent: line endings normalised, trailing
// whitespace off each line (a grid editor adds both), nothing else touched.
function normaliseBody(v) {
  return String(v === null || v === undefined ? '' : v)
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]+\n/g, '\n')
    .trim();
}

function countUrls(v) {
  const m = String(v).match(URL_RE);
  return m ? m.length : 0;
}

function ceilingForWeek(week) {
  let cap = null;
  for (let i = 0; i < WARMUP.length; i++) {
    if (week >= WARMUP[i][0]) cap = WARMUP[i][1];
  }
  if (cap === null) throw new Error('no warm-up row covers week ' + week);
  return cap;
}

// 'YYYY-MM-DD' of the sender's calendar day containing instant t.
function senderDay(t) {
  return new Date(t + SENDER_UTC_OFFSET_MIN * MS_MIN).toISOString().slice(0, 10);
}

// The UTC instant at which sender-day `day` begins.
function senderDayStart(day) {
  return Date.parse(day + 'T00:00:00Z') - SENDER_UTC_OFFSET_MIN * MS_MIN;
}

// The same derivation the IMAP pre-flight printed: warm-up starts on the day
// of the first external send; week = floor(days since then / 7) + 1. An empty
// history is "not started" and the first send is day 1 of week 1 -- derived
// from the mailbox, not assumed.
function warmupState(state, clock) {
  const today = senderDay(clock);
  const dayStart = senderDayStart(today);
  const dayEnd = dayStart + MS_DAY;
  const first = ms(state.first_external_send_at);
  // A pinned settings.warmup_start wins over the mirror's first send (section 5).
  const pin = warmupStartSetting(state);
  const cap = dailyCapSetting(state);
  let dayIndex = 0;
  let firstDay = null;
  if (pin.day !== null) firstDay = pin.day;
  else if (first !== null) firstDay = senderDay(first);
  if (firstDay !== null) {
    dayIndex = Math.max(0, Math.round((senderDayStart(today) - senderDayStart(firstDay)) / MS_DAY));
  }
  const week = Math.floor(dayIndex / 7) + 1;
  const weekCeiling = ceilingForWeek(week);
  const ceiling = cap.cap === null ? 0 : Math.min(weekCeiling, cap.cap);
  const sends = (state.recent_sends || []).map(function (s) { return ms(s.at); }).filter(function (t) {
    return t !== null;
  });
  const sentToday = sends.filter(function (t) { return t >= dayStart && t < dayEnd; }).length;
  return {
    history: first === null ? 'empty' : 'mirrored',
    first_send_day: firstDay,
    start: pin.day !== null ? 'pinned' : (first === null ? 'not-started' : 'first-external-send'),
    sender_day: today,
    day_index: dayIndex,
    week: week,
    week_ceiling: weekCeiling,
    daily_cap: cap.cap,
    setting_problems: [pin.problem, cap.problem].filter(Boolean),
    ceiling: ceiling,
    sent_today: sentToday,
    remaining: Math.max(0, ceiling - sentToday),
    day_start: iso(dayStart),
    day_end: iso(dayEnd),
  };
}

// Local wall-clock for a country at instant t, and whether it is business time.
function localClock(country, t) {
  const zone = clockFor(country);
  if (!zone) return null;
  const local = new Date(t + zone.utc_offset_min * MS_MIN);
  const minutes = local.getUTCHours() * 60 + local.getUTCMinutes();
  const dow = local.getUTCDay();
  const weekend = zone.weekend.indexOf(dow) !== -1 && WEEKEND_SEND_DAYS.indexOf(dow) === -1;
  const hh = String(local.getUTCHours()).padStart(2, '0');
  const mm = String(local.getUTCMinutes()).padStart(2, '0');
  const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  return {
    local: days[dow] + ' ' + hh + ':' + mm,
    in_window: !weekend && minutes >= BUSINESS_START_MIN && minutes < BUSINESS_END_MIN,
  };
}

// Why this approved email draft may not be sent at all, or null if it may.
// Business hours are NOT checked here -- an out-of-hours draft is eligible,
// just not yet.
// `rule` is optOutRule(state); without one (an older caller) nothing is required.
function ineligibility(c, rule) {
  if (str(c.channel) !== 'email') {
    // Section 6: "LinkedIn sending is manual. Always. No exceptions." The query
    // already filters on channel, so reaching this line means the SQL changed.
    // Throwing stops the whole tick rather than quietly skipping.
    throw new Error('Section 6 violation: a ' + JSON.stringify(c.channel) +
      ' draft reached the send path (draft ' + c.draft_id + ')');
  }
  if (str(c.status) !== 'approved') return 'not-approved';
  // A reply to a prospect who wrote to us is the reply lane's (Workflow 7): it
  // skips the warm-up ceiling and the recipient's business hours, and it answers
  // the address that wrote rather than contacts.email. The query does not
  // select one, so reaching this line means the SQL changed -- and two of the
  // checks below (a replied lead's status, and lead-replied) would stop it
  // anyway. Named explicitly so the reason in the execution is the true one.
  if (/^reply\//.test(str(c.variant))) return 'reply-lane';
  const followUp = /^follow-up-/.test(str(c.variant));
  const body = normaliseBody(c.body);

  if (followUp) {
    if (str(c.lead_status) !== 'sent') return 'lead-status:' + str(c.lead_status);
    if (!(Number(c.prior_sends) > 0)) return 'follow-up-without-first-touch';
    if (Number(c.follow_ups_sent) >= MAX_FOLLOW_UPS) return 'follow-ups-exhausted';
  } else {
    if (['drafted', 'approved'].indexOf(str(c.lead_status)) === -1) return 'lead-status:' + str(c.lead_status);
    if (Number(c.prior_sends) > 0 || Number(c.prior_manual_sends) > 0) return 'already-contacted';
  }
  if (c.replied) return 'lead-replied';
  if (c.bounced) return 'lead-bounced';
  if (c.lead_domain_blocked) return 'blocklisted-domain';
  if (c.recipient_domain_blocked) return 'blocklisted-recipient-domain';

  // Section 9 Workflow 3b: "contacts.verified ... Workflow 6 is the consumer;
  // this is the flag a send gates on."
  if (!c.verified) return 'contact-unverified';
  if (!EMAIL_RE.test(str(c.to_addr))) return 'no-valid-address';

  if (/^low-context/.test(str(c.variant)) || /^NOT DRAFTED/.test(body)) return 'low-context';
  if (!str(c.subject)) return 'no-subject';
  if (('\n' + body + '\n').indexOf('\n' + identityFor(c) + '\n') === -1) return 'stale-signature';
  // A greeting, at least COLD_MIN_WORDS words of message and no address in it
  // (code_cold_email.js, placed above this file by the build). Draft 350,
  // 2026-10-24: an EDIT that was really an instruction passed every other check.
  const shape = coldEmailProblem(asSenderIdentity(body, identityFor(c)));
  if (shape) return 'not-an-email:' + shape;
  // docs/tenancy.md 8e: a client tenant's email ends with its opt-out line.
  const optOut = optOutProblem(body, rule);
  if (optOut) return optOut;
  if (countUrls(body) > MAX_URLS) return 'too-many-urls';
  if (!clockFor(c.country)) return 'unknown-country:' + str(c.country);
  return null;
}

// The safety brake's email (Section 9, Workflow 6; migration 021). Check Brake
// latched the pauses in `send_pauses`; this tells the operator about every open
// one not yet alerted, once -- Record Brake Alert stamps alerted_at when SMTP
// accepts it. Without an operator address there is no one to tell: Send stays
// paused all the same.
const BRAKE_LABEL = { 'bounce-rate': 'bounce rate over the brake', 'spam-complaint': 'spam complaint' };

function brakeAlert(pauses, operatorEmail, clock) {
  const fresh = pauses.filter(function (p) { return !str(p.alerted_at); });
  const to = str(operatorEmail);
  const alert = { notify: false, to: to, subject: '', text: '', pause_ids: [] };
  if (!fresh.length || !EMAIL_RE.test(to)) return alert;
  const lines = ['Send is paused by the safety brake. Nothing cold goes out -- no first touch, no follow-up -- ' +
    'until you clear it.', ''];
  pauses.forEach(function (p) {
    lines.push('- ' + (BRAKE_LABEL[p.reason] || p.reason) + ' (tripped ' + str(p.tripped_at) + '): ' + str(p.detail));
  });
  lines.push('');
  lines.push('It does not lift on its own. When you have looked, resume with:');
  lines.push("  UPDATE send_pauses SET cleared_at = now(), cleared_note = 'why' WHERE cleared_at IS NULL;");
  lines.push('Clearing restarts that count from the moment you clear, so what you just reviewed does not ' +
    'trip it again. Replies you approve (Send Reply) are not paused.');
  lines.push('');
  lines.push('Checked ' + iso(clock) + '.');
  alert.notify = true;
  alert.subject = '[Nova Scout] Send paused: ' + pauses.map(function (p) {
    return BRAKE_LABEL[p.reason] || p.reason;
  }).join('; ');
  alert.text = lines.join('\n');
  alert.pause_ids = fresh.map(function (p) { return Number(p.id); });
  return alert;
}

function decide(state, rng) {
  const clock = ms(state.clock);
  if (clock === null) throw new Error('Load Send State returned no clock');
  const minGap = Number(state.min_gap_min);
  const probability = Number(state.send_probability);

  const w = warmupState(state, clock);
  const rule = optOutRule(state);
  const eligible = [];
  const excluded = [];
  const candidates = (state.candidates || []).slice().sort(function (a, b) {
    return Number(a.draft_id) - Number(b.draft_id);
  });
  for (let i = 0; i < candidates.length; i++) {
    const c = candidates[i];
    const why = ineligibility(c, rule);
    if (why) {
      excluded.push({ draft_id: c.draft_id, lead_id: c.lead_id, domain: c.domain, reason: why });
      continue;
    }
    const lc = localClock(c.country, clock);
    eligible.push({
      draft_id: c.draft_id,
      lead_id: c.lead_id,
      domain: c.domain,
      country: c.country,
      lane: laneOf(c.niche),
      local_time: lc.local,
      in_window: lc.in_window,
    });
  }

  const out = {
    send: false,
    reason: null,
    detail: null,
    clock: iso(clock),
    warmup: w,
    eligible: eligible,
    excluded: excluded,
    payload: null,
    alert: null,
  };
  function stop(reason, detail) {
    out.reason = reason;
    out.detail = detail;
    return out;
  }

  // 0. The site lock (docs/tenancy.md section 6). A standby site, or a database
  //    with no settings.site_state row, sends nothing -- not even the brake
  //    alert: the active site sends that.
  const pauses = Array.isArray(state.pauses) ? state.pauses : [];
  const siteActive = str(state.site_state) === SITE_STATE_ACTIVE;
  out.alert = brakeAlert(siteActive ? pauses : [], state.operator_email, clock);
  if (!siteActive) {
    return stop('site-not-active',
      'settings.site_state is ' + (str(state.site_state) ? JSON.stringify(str(state.site_state)) : 'missing') +
      ', not "active": this site is not the one that sends (docs/tenancy.md section 6).');
  }

  // 0b. The safety brake (Section 9, Workflow 6). An open pause stops the tick
  //    before anything else is weighed; the alert goes out whatever the reason.
  if (pauses.length) {
    return stop('send-paused',
      'The safety brake is on: ' + pauses.map(function (p) {
        return (BRAKE_LABEL[p.reason] || p.reason) + ' -- ' + str(p.detail);
      }).join(' | ') + ' Clear send_pauses to resume.');
  }

  // 0c. The tenant's settings (docs/tenancy.md section 5) must be readable, and
  //     a tenant whose emails need the opt-out line must have one to check.
  if (w.setting_problems.length) return stop('bad-setting', w.setting_problems.join('; '));
  if (rule.required && !rule.text) {
    return stop('opt-out-text-unset',
      'This tenant\'s emails must end with the opt-out line, but settings.opt_out_text is missing, so no body ' +
      'can be checked (docs/tenancy.md 8e). Run the settings sync.');
  }

  // 1. Can the count be trusted at all? The ceiling is only as good as the Sent
  //    history behind it, and a mirror that never ran or has stopped reading
  //    the folder undercounts the operator's manual sends without any error.
  if (!state.sent_mirror_synced_at) {
    return stop('sent-mirror-never-ran',
      'The Sent-folder mirror has never read the mailbox, so the manual warm-up sends are ' +
      'invisible to the ceiling. Publish the Mailbox Watch workflow; it syncs on activation ' +
      'once the Sent folder holds a message.');
  }
  const behind = (state.unconfirmed_workflow_sends || []).filter(function (s) {
    const t = ms(s.sent_at);
    return t !== null && clock - t > MIRROR_GRACE_MIN * MS_MIN;
  });
  if (behind.length) {
    return stop('sent-mirror-behind',
      behind.length + ' workflow send(s) older than ' + MIRROR_GRACE_MIN + ' min have not appeared ' +
      'in the Sent folder mirror (first: ' + behind[0].message_id + '). The mirror is not reading ' +
      'the folder, so today\'s count cannot be trusted.');
  }

  // 2. The warm-up ceiling (Section 5). A mailbox-level abort: nothing below
  //    this line can override it.
  if (w.sent_today >= w.ceiling) {
    return stop('ceiling-reached',
      'Week ' + w.week + ' ceiling is ' + w.ceiling + '/day; ' + w.sent_today +
      ' external send(s) already on sender-day ' + w.sender_day + '.');
  }

  // 3. Is there anything to send, and is its recipient at work?
  if (!eligible.length) {
    return stop('no-eligible-draft', 'No approved email draft passes the send checks.');
  }
  const now = eligible.filter(function (e) { return e.in_window; });
  if (!now.length) {
    return stop('no-recipient-in-business-hours',
      eligible.length + ' eligible draft(s), none inside the recipient\'s business hours right now.');
  }

  // 4. Pacing. Irregular intervals, never a burst: a floor on the gap since the
  //    mailbox's last external send (manual or not), then a coin flip per tick.
  const last = ms(state.last_external_send_at);
  if (last !== null && minGap > 0 && clock - last < minGap * MS_MIN) {
    return stop('min-gap',
      'Last external send was ' + Math.round((clock - last) / MS_MIN) + ' min ago; minimum gap is ' +
      minGap + ' min.');
  }
  if (!(rng() < probability)) {
    return stop('random-gate', 'Skipped this tick at random (p=' + probability + ') to keep intervals irregular.');
  }

  // 5. Oldest approved draft first -- Section 7's queue rule -- with the lanes
  //    taking turns, 1:1 (operator decision 2026-10-30): the oldest draft at
  //    work in a lane other than the last cold send's; when no other lane has
  //    one, the oldest at work, so a lane out of hours never holds up the other.
  const lastLane = str(state.last_cold_send_niche);
  const turn = lastLane ? now.filter(function (e) { return e.lane !== lastLane; }) : [];
  const pick = turn.length ? turn[0] : now[0];
  const c = candidates.filter(function (x) { return x.draft_id === pick.draft_id; })[0];
  out.send = true;
  out.reason = 'send';
  out.detail = 'Sending draft ' + c.draft_id + ' to ' + c.domain + ' (' + c.country + ', ' +
    pick.local_time + ' local). Send ' + (w.sent_today + 1) + ' of ' + w.ceiling + ' today.';
  out.payload = {
    draft_id: c.draft_id,
    lead_id: c.lead_id,
    to_addr: str(c.to_addr),
    subject: str(c.subject),
    body: normaliseBody(c.body),
    raw_body: c.body,
    clock: iso(clock),
    day_start: w.day_start,
    day_end: w.day_end,
    ceiling: w.ceiling,
  };
  return out;
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------

const state = $input.first().json;
return [{ json: decide(state, Math.random) }];
