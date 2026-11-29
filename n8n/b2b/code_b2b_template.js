// Build First Touch (b2b) -- n8n Code node (Run Once for Each Item), after Get Draft Batch.
//
// The b2b counterpart of n8n/drafting/code_template.js (docs/tenancy.md section 8b): the same functions with
// the same signatures -- renderFirstTouch(t), renderFollowUp(f), gate(ctx, clockKeys), holdTags(ctx,
// clockKeys), withTags(variant, tags), str(v), fill(template, v), greeting(email, contactName),
// addressing(email, contactName), cleanCompany(raw, fallback), leadFacts(lead), pickSmykm(facts) -- so the
// sendtrack build can embed everything above "Node body" for a b2b tenant's follow-ups, as it embeds the
// clinical file for amitrix.
//
// THE RULES (the clinical template's, for any client):
//   * plain text, at most one URL, no tracking, no HTML;
//   * facts are only what Scout verified: the company (cleaned), the city and category its SOURCE states
//     (client CSV / Overture, b2b_lead_sources) or a city checked on its website, and ONE fact the model
//     quoted from the website that Normalise found there word for word (with its source URL);
//   * nothing about what the sender offers except claims from the tenant's claims library (b2b_claims,
//     migration 051), printed verbatim: one description and one ask are required, a benefit, a proof and a
//     link line are optional. The template's own lines speak only about the prospect and the sender's
//     identity -- n8n/b2b/build_workflow.py refuses one that says "we", "our" or "us", or prints any
//     sentence that is neither a line below nor a claim;
//   * the sign-off is the tenant's sender (tenant.json sender.name / sender.title);
//   * the opt-out line (tenant.json opt_out.text) is the last line, after one blank line, exactly once
//     (docs/tenancy.md section 8e) -- on for every client tenant.
// The three tenant values below are build placeholders substituted by build_workflow.py (bakeTemplate) --
// so the sendtrack build must embed the BAKED copy (n8n/b2b/README.md, "For W7"), and refuses the raw file.
//
// Master Ref build rule 3: deterministic work costs no tokens. No model is called here.

// ---------------------------------------------------------------------------
// The wording -- LOCKED in n8n/b2b/README.md ("b2b template wording"). build_workflow.py renders these
// constants and refuses to build unless the README carries them byte for byte.
// ---------------------------------------------------------------------------

const SUBJECT = "A question for {company}";

const GREETING_NAMED = "Hi {first_name},";
const GREETING_UNNAMED = "Hi there,";

const INTRO_LINE = "I'm {sender_name}, {sender_title}.";

// The fact line: the first fact the lead has, in FACT_ORDER. 'site' is the checked website quote.
const FACT_LINE_SITE = "I noticed {company}'s website mentions \"{fact}\".";
const FACT_LINE_CATEGORY_CITY = "I came across {company} while looking at {category} businesses in {city}.";
const FACT_LINE_CITY = "I came across {company} while looking at businesses in {city}.";
const FACT_LINE_CATEGORY = "I came across {company} while looking at {category} businesses.";
const FACT_LINE_COMPANY = "I came across {company} while looking at businesses like yours.";

const SIGN_OFF_LINE = "Best,";

const FOLLOW_UP_1_LINE = "Just bringing this back to the top of your inbox in case it got buried. If it would be useful for {company}, I'm happy to share more details or answer any questions.";
const FOLLOW_UP_2_LINE = "I'll keep this short and won't follow up again after this. If it's ever relevant for {company}, just reply to this email and I'll send over the details.";

const QUOTE_HEADER = "On {date}, {sender_name} wrote:";

// ---------------------------------------------------------------------------
// The rules that pick and format.
// ---------------------------------------------------------------------------

const FACT_ORDER = ['site', 'category_city', 'city', 'category', 'company'];

// The claims a first touch prints, in this order; the first two marked required.
const CLAIM_ORDER = ['description', 'benefit', 'proof', 'link', 'ask'];
const CLAIMS_REQUIRED = ['description', 'ask'];

// Send's own limits (n8n/sendtrack/code_decide.js MAX_URLS, URL_RE; code_cold_email.js COLD_MIN_WORDS).
const MAX_URLS = 1;
const URL_RE = /\b(?:https?:\/\/|www\.)[^\s<>()]+/gi;
const MIN_MESSAGE_WORDS = 20;

// The tenant (tenant.json), substituted at build -- never read from the environment (rule T7).
const SENDER_NAME = __SENDER_NAME__;
const SENDER_TITLE = __SENDER_TITLE__;
const OPT_OUT_TEXT = __OPT_OUT_TEXT__;

const SIGN_OFF = [SIGN_OFF_LINE, SENDER_NAME, SENDER_TITLE];

// ---------------------------------------------------------------------------
// Copied byte for byte from n8n/drafting/code_template.js (test_b2b_units.js fails if they drift): the
// addressing rules, the company-name cleaner and the gate of Section 9, Workflow 5.
// ---------------------------------------------------------------------------

const ROLE_LOCALPARTS = [
  'info', 'contact', 'contacts', 'hello', 'hi', 'connect', 'sales', 'admin',
  'office', 'enquiry', 'enquiries', 'inquiry', 'inquiries', 'mail', 'email',
  'support', 'help', 'team', 'general', 'reception', 'secretariat', 'marketing',
  'bd', 'business', 'businessdevelopment', 'careers', 'jobs', 'hr', 'press',
  'media', 'noreply', 'no-reply', 'donotreply', 'welcome', 'clinical',
  'research', 'cro', 'operations', 'ops', 'quality', 'regulatory',
];

const HONORIFICS = ['dr', 'prof', 'professor', 'mr', 'mrs', 'ms', 'miss', 'mx', 'sir', 'madam', 'eng', 'ing'];

const LEGAL_FORMS = [
  's\\.?\\s?a\\.?\\s+de\\s+c\\.?\\s?v\\.?',
  's\\.?\\s?de\\s+r\\.?\\s?l\\.?(?:\\s+de\\s+c\\.?\\s?v\\.?)?',
  'sp\\.?\\s?z\\s?o\\.?\\s?o\\.?',
  'spol\\.?\\s+s\\s+r\\.?\\s?o\\.?',
  'gmbh\\s*&\\s*co\\.?\\s*kg',
  'pvt\\.?\\s*ltd\\.?',
  'private\\s+limited',
  '\\(?pty\\)?\\.?\\s+ltd\\.?',
  'pte\\.?\\s+ltd\\.?',
  'sdn\\.?\\s+bhd\\.?',
  'ltd\\.?\\s+şti\\.?',
  'co\\.?,?\\s+ltd\\.?',
  'ltd\\.?\\s+co\\.?',
  's\\.?\\s?r\\.?\\s?l\\.?',
  's\\.?\\s?r\\.?\\s?o\\.?',
  's\\.?\\s?p\\.?\\s?a\\.?',
  's\\.?\\s?a\\.?\\s?s\\.?',
  's\\.?\\s?l\\.?\\s?u\\.?',
  's\\.?\\s?l\\.?',
  's\\.?\\s?a\\.?',
  's\\.?\\s?c\\.?',
  'a\\.?\\s?ş\\.?',
  'a\\.?\\s?s\\.?',
  'a/s', 'aps', 'sarl', 'gmbh', 'mbh', 'ag', 'kg', 'e\\.\\s?v\\.',
  'ltd\\.?', 'limited', 'l\\.?l\\.?c\\.?', 'llp', 'inc\\.?', 'incorporated', 'corp\\.?', 'corporation',
  'co\\.?', 'plc', 'b\\.?\\s?v\\.?', 'n\\.?\\s?v\\.?', 'kft\\.?', 'zrt\\.?', 'nyrt\\.?', 'bt\\.?',
  'd\\.?\\s?o\\.?\\s?o\\.?', 'ooo', 'oyj?', 'ab', 'ltda\\.?', 'eireli', 'k\\.?\\s?k\\.?', 'jsc', 'tic\\.?',
];

const LEGAL_FORM_RE = new RegExp('[\\s,]+(?:' + LEGAL_FORMS.join('|') + ')\\s*$', 'i');

const LEGAL_PREFIX_RE = /^s\.?\s?c\.?\s+(?=\S)/i;

const EMAIL_RE = /^[^\s@<>(),;:"']+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$/;

const HOLD_REASONS = {
  'no-address': 'no-address: no deliverable email address on file, so Send could never deliver it',
  'unverified-address': 'unverified-address: the address on file is not verified (contacts.verified), so Send would refuse it',
  'no-send-clock': 'no-send-clock: {country} has no business-hours clock, so this email can never be sent (Section 12)',
  'blocklisted': 'blocklisted: {domain} is on the blocklist',
};

const AUTO_APPROVE_OFF = 'auto-approve-off: settings.auto_approve_email is off, so every email waits for a person';

function isAcronym(word) {
  const letters = word.replace(/[^A-Za-zÀ-ÖØ-öø-ÿ]/g, '');
  if (letters.length <= 3) return true;
  return (letters.match(/[AEIOUaeiouÀ-ÆÈ-ÏÒ-ÖØ-Ýà-æè-ïò-öø-ý]/g) || []).length <= 1;
}

function titleWord(word) {
  return word.split(/([-&'/.])/).map(function (part) {
    if (!/[A-Za-zÀ-ÖØ-öø-ÿ]/.test(part) || isAcronym(part)) return part;
    return part.charAt(0) + part.slice(1).toLowerCase();
  }).join('');
}

function fixCaps(text) {
  const s = str(text);
  if (!/[A-ZÀ-ÖØ-Þ]/.test(s) || /[a-zß-öø-ÿ]/.test(s)) return s;
  return s.split(/(\s+)/).map(function (w) { return /\s/.test(w) ? w : titleWord(w); }).join('');
}

function fixCapsPlain(text) {
  const s = str(text);
  if (!/[A-ZÀ-ÖØ-Þ]/.test(s) || /[a-zß-öø-ÿ]/.test(s)) return s;
  return s.split(/([\s\-'])/).map(function (w) {
    return /^[\s\-']$/.test(w) || !w ? w : w.charAt(0) + w.slice(1).toLowerCase();
  }).join('');
}

function cleanCompany(raw, fallback) {
  const original = str(raw).replace(/\s+/g, ' ');
  let s = original;
  for (let guard = 0; guard < 8; guard++) {
    const before = s;
    s = s.replace(/\s*\([^()]*\)\s*$/, '');          // "(AGI)", "(CRO Ltd.)", "(Pty)"
    s = s.replace(LEGAL_FORM_RE, '');
    s = s.replace(/[\s,\-–]+$/, '');
    if (s === before) break;
  }
  s = s.replace(LEGAL_PREFIX_RE, '');
  // Never strip a name down to nothing: a company called "Holding AG" keeps it.
  if (!/[A-Za-zÀ-ÖØ-öø-ÿ0-9]/.test(s)) s = original;
  s = fixCaps(s);
  return s || str(fallback);
}

function possessive(name) {
  return /s$/i.test(name) ? name + "'" : name + "'s";
}

function localPart(email) {
  const e = str(email).toLowerCase();
  const at = e.indexOf('@');
  return at > 0 ? e.slice(0, at) : '';
}

function isRoleInbox(email) {
  const lp = localPart(email);
  if (!lp) return false;
  const bare = lp.replace(/[^a-z0-9]+/g, '');
  return ROLE_LOCALPARTS.indexOf(lp) !== -1 || ROLE_LOCALPARTS.indexOf(bare) !== -1;
}

function addressIsPersons(email, name) {
  const lp = fold(localPart(email)).replace(/[^a-z]+/g, ' ').trim();
  if (!lp) return false;
  const nameTokens = fold(name).split(/[^a-z]+/).filter(function (t) { return t.length >= 3; });
  if (!nameTokens.length) return false;
  const lpTokens = lp.split(/\s+/).filter(Boolean);
  return nameTokens.some(function (t) { return lpTokens.indexOf(t) !== -1; });
}

function firstName(name) {
  const parts = str(name).replace(/,.*$/, '').split(/\s+/).filter(Boolean);
  while (parts.length > 1 && HONORIFICS.indexOf(parts[0].toLowerCase().replace(/\.+$/, '')) !== -1) parts.shift();
  const first = (parts[0] || '').replace(/[.,;:]+$/, '');
  if (HONORIFICS.indexOf(first.toLowerCase()) !== -1) return '';
  if (first.replace(/[^A-Za-zÀ-ÖØ-öø-ÿ]/g, '').length < 2) return '';
  return fixCapsPlain(first);
}

function addressing(email, contactName) {
  const e = str(email);
  if (!e) return 'unaddressed';
  if (isRoleInbox(e)) return 'role-inbox';
  if (str(contactName) && addressIsPersons(e, contactName) && firstName(contactName)) return 'named';
  return 'unnamed';
}

function greeting(email, contactName) {
  return addressing(email, contactName) === 'named'
    ? GREETING_NAMED.replace('{first_name}', firstName(contactName))
    : GREETING_UNNAMED;
}

function holdTags(ctx, clockKeys) {
  const tags = [];
  if (!EMAIL_RE.test(str(ctx.email))) tags.push('no-address');
  else if (ctx.verified !== true) tags.push('unverified-address');
  if ((clockKeys || []).indexOf(str(ctx.country).toLowerCase()) === -1) tags.push('no-send-clock');
  if (ctx.lead_domain_blocked === true || ctx.recipient_domain_blocked === true) tags.push('blocklisted');
  return tags;
}

function gate(ctx, clockKeys) {
  const tags = holdTags(ctx, clockKeys);
  const blocked = ctx.lead_domain_blocked === true ? str(ctx.domain) : str(ctx.email).split('@')[1];
  const reasons = tags.map(function (t) {
    return HOLD_REASONS[t].replace('{country}', str(ctx.country) || '(no country)')
      .replace('{domain}', str(blocked) || 'the domain');
  });
  if (!tags.length && ctx.auto_approve !== true) reasons.push(AUTO_APPROVE_OFF);
  const approved = !reasons.length;
  return {
    tags: tags,
    status: approved ? 'approved' : 'pending',
    approved_by: approved ? 'auto' : null,
    hold_reason: approved ? null : reasons.join('; '),
  };
}

function withTags(variant, tags) {
  return tags.length ? variant + '+' + tags.join(',') : variant;
}

// ---------------------------------------------------------------------------
// b2b helpers
// ---------------------------------------------------------------------------

function str(v) {
  return v === null || v === undefined ? '' : String(v).trim();
}

// Diacritic-insensitive lowercase ('Janos Biro' matches janos.biro@).
function fold(v) {
  return str(v).normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
}

function cleanCity(raw) {
  const s = str(raw).replace(/\s+/g, ' ');
  return s && s.length <= 60 && !/[0-9@<>{}"]/.test(s) ? fixCapsPlain(s) : '';
}

// The same shape the ingest writes (code_b2b_ingest_lib.js cleanCategory): at most four plain words.
function cleanCategory(v) {
  const s = str(v).replace(/[_/]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
  if (!s || !/^[a-z0-9&' -]+$/.test(s) || s.split(' ').length > 4 || s.length > 40) return '';
  return s;
}

// The fact the model quoted, only when Normalise checked it against the page (checked: true, a source URL).
function cleanFact(f) {
  if (!f || typeof f !== 'object' || f.checked !== true || !str(f.source_url)) return '';
  const t = str(f.text).replace(/\s+/g, ' ');
  if (!t || /["{}<>]|https?:\/\/|www\.|@/i.test(t)) return '';
  const n = t.split(' ').length;
  return n >= 3 && n <= 15 ? t : '';
}

// The facts a first touch may use, from the batch row: `lead.fact` (enrichment's checked quote),
// `lead.source_city` / `lead.source_category` (b2b_lead_sources) and `lead.site_city` (a city checked on the
// website). The second argument of the clinical signature (the trial count) has no b2b meaning.
function leadFacts(lead, _unused) {
  const fact = cleanFact(lead.fact);
  return {
    fact: fact,
    fact_source_url: fact ? str(lead.fact.source_url) : '',
    city: cleanCity(lead.source_city) || cleanCity(lead.site_city),
    category: cleanCategory(lead.source_category),
  };
}

function pickSmykm(facts) {
  for (const kind of FACT_ORDER) {
    if (kind === 'site' && facts.fact) return 'site';
    if (kind === 'category_city' && facts.category && facts.city) return 'category_city';
    if (kind === 'city' && facts.city) return 'city';
    if (kind === 'category' && facts.category) return 'category';
    if (kind === 'company') return 'company';
  }
  return 'company';
}

// Placeholders the template may carry; anything left over throws (a "{company}" reaching a prospect is the
// merge-tag tell the template exists to avoid).
function fill(template, v) {
  let s = template;
  s = s.split("{company}'s").join(v.company !== undefined ? possessive(v.company) : "{company}'s");
  ['company', 'fact', 'category', 'city', 'first_name', 'sender_name', 'sender_title', 'date'].forEach(function (k) {
    if (v[k] !== undefined && v[k] !== null) s = s.split('{' + k + '}').join(String(v[k]));
  });
  const left = s.match(/\{[a-z0-9_]+\}/i);
  if (left) throw new Error('template placeholder ' + left[0] + ' was not filled: ' + JSON.stringify(template));
  return s;
}

function factLine(kind, company, facts) {
  if (kind === 'site') return fill(FACT_LINE_SITE, { company: company, fact: facts.fact });
  if (kind === 'category_city') return fill(FACT_LINE_CATEGORY_CITY, { company: company, category: facts.category, city: facts.city });
  if (kind === 'city') return fill(FACT_LINE_CITY, { company: company, city: facts.city });
  if (kind === 'category') return fill(FACT_LINE_CATEGORY, { company: company, category: facts.category });
  return fill(FACT_LINE_COMPANY, { company: company });
}

// The first active, confirmed claim of each slot, by code (the batch query passes only active AND confirmed
// rows of b2b_claims, ordered by code). null when a required slot is missing: no draft is written.
function pickClaims(claims) {
  const by = {};
  (Array.isArray(claims) ? claims : []).forEach(function (c) {
    if (!c || CLAIM_ORDER.indexOf(c.slot) === -1 || by[c.slot] || !str(c.body) || !str(c.code)) return;
    by[c.slot] = { code: str(c.code), slot: c.slot, body: str(c.body) };
  });
  for (const s of CLAIMS_REQUIRED) if (!by[s]) return null;
  return by;
}

function countUrls(text) {
  return (String(text || '').match(URL_RE) || []).length;
}

// Appends the opt-out line exactly as docs/tenancy.md section 8e fixes it: body.rstrip() + "\n\n" + text.
function withOptOut(body) {
  const b = String(body).replace(/\s+$/, '');
  return OPT_OUT_TEXT ? b + '\n\n' + OPT_OUT_TEXT : b;
}

// What Send would refuse, checked before anything is written. [] = fine.
function messageProblems(body) {
  const b = String(body || '');
  const out = [];
  if (countUrls(b) > MAX_URLS) out.push('too-many-urls');
  if (/<[a-z!/]/i.test(b)) out.push('html');
  if (/\{[a-z0-9_]+\}/i.test(b)) out.push('placeholder-left');
  if (OPT_OUT_TEXT) {
    const lines = b.split('\n');
    const n = lines.length;
    const count = lines.filter(function (l) { return l === OPT_OUT_TEXT; }).length;
    if (!(n >= 3 && lines[n - 1] === OPT_OUT_TEXT && lines[n - 2] === '' && lines[n - 3] !== '' && count === 1)) {
      out.push('opt-out-line');
    }
  }
  const at = ('\n' + b + '\n').indexOf('\n' + SENDER_NAME + '\n' + SENDER_TITLE + '\n');
  if (at === -1) {
    out.push('no-signature');
  } else {
    const msg = b.slice(0, at).split('\n').slice(1).join(' ');
    const words = msg.split(/\s+/).filter(Boolean).length;
    if (words < MIN_MESSAGE_WORDS) out.push('too-short:' + words + '-words');
    if (/mailto:|[^\s@<>()]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/i.test(msg)) out.push('address-in-text');
  }
  return out;
}

// One first touch. `t` is { lead_id, company_name, domain, email, contact_name, facts, claims }.
function renderFirstTouch(t) {
  const company = cleanCompany(t.company_name, t.domain);
  const kind = pickSmykm(t.facts);
  const picked = pickClaims(t.claims);
  if (!picked) return { ok: false, reason: 'no confirmed ' + CLAIMS_REQUIRED.join(' and ') + ' claim in b2b_claims' };
  const offer = [picked.description.body].concat(picked.benefit ? [picked.benefit.body] : []).join(' ');
  const lines = [greeting(t.email, t.contact_name), '', fill(INTRO_LINE, { sender_name: SENDER_NAME, sender_title: SENDER_TITLE }), '',
    factLine(kind, company, t.facts), '', offer, ''];
  if (picked.proof) lines.push(picked.proof.body, '');
  if (picked.link) lines.push(picked.link.body, '');
  lines.push(picked.ask.body, '');
  const body = withOptOut(lines.concat(SIGN_OFF).join('\n'));
  const used = CLAIM_ORDER.filter(function (s) { return picked[s]; }).map(function (s) { return picked[s].code; });
  return {
    ok: true,
    arm: 'b2b',
    smykm: kind,
    addressing: addressing(t.email, t.contact_name),
    company: company,
    subject: fill(SUBJECT, { company: company }),
    body: body,
    variant: 'template/b2b/' + kind + '/' + addressing(t.email, t.contact_name),
    claims: used,
    fact_source_url: kind === 'site' ? t.facts.fact_source_url : null,
    problems: messageProblems(body),
  };
}

// A follow-up: the note, the sign-off, the first email quoted (without its own opt-out line, so the line
// is in the message once), then the opt-out line. `f` is { lead_id, n, company_name, domain, email,
// contact_name, first_subject, first_body, first_sent_at } -- what Build Follow-Up passes the clinical one.
function renderFollowUp(f) {
  const n = Number(f.n);
  if (n !== 1 && n !== 2) throw new Error('no follow-up template #' + JSON.stringify(f.n));
  const company = cleanCompany(f.company_name, f.domain);
  const lines = [greeting(f.email, f.contact_name), '', fill(n === 1 ? FOLLOW_UP_1_LINE : FOLLOW_UP_2_LINE, { company: company }), ''];
  let firstBody = String(f.first_body || '').replace(/\r\n?/g, '\n').trim();
  if (OPT_OUT_TEXT && firstBody.slice(-OPT_OUT_TEXT.length) === OPT_OUT_TEXT) {
    firstBody = firstBody.slice(0, -OPT_OUT_TEXT.length).replace(/\s+$/, '');
  }
  const sent = new Date(f.first_sent_at);
  const when = isNaN(sent.getTime()) ? 'earlier' : sent.toUTCString().slice(0, 16);
  const quoted = firstBody.split('\n').map(function (ln) { return ln ? '> ' + ln : '>'; }).join('\n');
  const body = withOptOut(lines.concat(SIGN_OFF, ['', fill(QUOTE_HEADER, { date: when, sender_name: SENDER_NAME }), quoted]).join('\n'));
  const problems = messageProblems(body);
  // Fixed wording cannot fail these; if it ever does, nothing is written rather than a bad follow-up.
  if (problems.length) throw new Error('b2b follow-up #' + n + ' for lead ' + f.lead_id + ' breaks the rules: ' + problems.join(', '));
  return {
    arm: 'b2b',
    company: company,
    subject: 'Re: ' + str(f.first_subject).replace(/^(?:re:\s*)+/i, ''),
    body: body,
    variant: 'follow-up-' + n + '/template/b2b',
  };
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------

// Section 12's business-hours clocks (plus the tenant's extra_clocks) as country names, substituted at
// build time -- the gate holds an email Send could never send.
const SEND_CLOCK_COUNTRIES = __SEND_CLOCK_COUNTRIES__;
const CLOCK_KEYS = SEND_CLOCK_COUNTRIES.map(function (c) { return String(c).toLowerCase(); });

const lead = $input.item.json;

// Get Draft Batch selects only niche 'accounts' (migration 052); anything else means the query changed.
if (str(lead.niche) !== 'accounts') {
  return { json: { lead_id: lead.lead_id, ok: false, skip_reason: 'not in niche accounts (' + str(lead.niche) + ')' } };
}

const facts = leadFacts(lead);
const draft = renderFirstTouch({
  lead_id: lead.lead_id,
  company_name: lead.company_name,
  domain: lead.domain,
  email: lead.email,
  contact_name: lead.contact_name,
  facts: facts,
  claims: lead.claims,
});
if (!draft.ok) {
  return { json: { lead_id: lead.lead_id, ok: false, skip_reason: draft.reason } };
}
if (draft.problems.length) {
  return { json: { lead_id: lead.lead_id, ok: false, skip_reason: 'the draft breaks the rules: ' + draft.problems.join(', ') } };
}
const decision = gate({
  auto_approve: lead.auto_approve_email === true,
  email: lead.email,
  verified: lead.verified === true,
  country: lead.country,
  domain: lead.domain,
  lead_domain_blocked: lead.lead_domain_blocked === true,
  recipient_domain_blocked: lead.recipient_domain_blocked === true,
}, CLOCK_KEYS);

return {
  json: {
    lead_id: lead.lead_id,
    ok: true,
    company: draft.company,
    smykm: draft.smykm,
    addressing: draft.addressing,
    facts: facts,
    decision: decision,
    payload: {
      lead_id: lead.lead_id,
      drafts: [{
        channel: 'email',
        variant: withTags(draft.variant, decision.tags),
        subject: draft.subject,
        body: draft.body,
        status: decision.status,
        approved_by: decision.approved_by,
        hold_reason: decision.hold_reason,
        claim_check: { b2b_claims: draft.claims, fact_kind: draft.smykm, fact_source_url: draft.fact_source_url },
      }],
    },
  },
};
