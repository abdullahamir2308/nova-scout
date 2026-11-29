// Offline unit tests for the b2b Code nodes: node n8n/b2b/test_b2b_units.js
//
// Each test slices the REAL functions out of the shipped source (everything above its "Node body" marker,
// with the build placeholders filled the way build_workflow.py fills them), so the code tested is the code
// shipped. The n8n sandbox's missing globals (URL, fetch, ...) are shadowed as undefined.
const fs = require('fs');
const path = require('path');

const HERE = __dirname;
const SANDBOX_MISSING = ['URL', 'URLSearchParams', 'fetch', 'AbortController'];
let passed = 0;
let failed = 0;

function check(label, actual, expected) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a === e) { passed++; console.log('  ok   ' + label); }
  else { failed++; console.log('  FAIL ' + label + '\n         expected ' + e + '\n         actual   ' + a); }
}

// test_b2b_template_mutations.py runs this suite against a mutated template copy.
function srcPath(file) {
  if (file === 'code_b2b_template.js' && process.env.B2B_TEMPLATE_FILE) return process.env.B2B_TEMPLATE_FILE;
  return path.join(HERE, file);
}

function lib(file, names, values) {
  let src = fs.readFileSync(srcPath(file), 'utf8');
  const at = src.indexOf('// Node body');
  if (at === -1) throw new Error(file + ' has no Node body marker');
  src = src.slice(0, at);
  for (const [k, v] of Object.entries(values || {})) src = src.split('__' + k + '__').join(JSON.stringify(v));
  const left = src.replace(/\/\/.*$/gm, '').match(/__[A-Z_]+__/);
  if (left) throw new Error(file + ': unfilled ' + left[0]);
  return new Function(...SANDBOX_MISSING, src + '\nreturn {' + names.join(',') + '};')(...SANDBOX_MISSING.map(() => undefined));
}

const CLOCKS = ['Germany', 'Netherlands', 'Poland', 'Brazil', 'USA', 'United Kingdom', 'Czech Republic', 'Turkey'];
const CFG = {
  source: 'b2b-csv', fileName: 'accounts.csv', dry: false, clockCountries: CLOCKS,
  icpCountries: ['Germany', 'Netherlands', 'Poland'], defaultCountry: null,
  iso2: { DE: 'Germany', NL: 'Netherlands', PL: 'Poland', BR: 'Brazil', US: 'USA' },
  excludedTlds: ['ru', 'ir', 'by'],
};

// ---------------------------------------------------------------------------------------------------------
console.log('ingest: domains, countries, contacts');
const I = lib('code_b2b_ingest_lib.js', ['normDomain', 'domainProblem', 'normCountry', 'emailProblem', 'dryAddress',
  'cleanCategory', 'prepareCsv', 'preparePlaces', 'fingerprint', 'CSV_FINGERPRINT_FIELDS']);
check('a URL becomes its host', I.normDomain('https://WWW.Acme.de/about?x=1#y'), 'acme.de');
check('a port, credentials and a trailing dot go', I.normDomain('http://u:p@shop.acme.de:8080.'), 'shop.acme.de');
check('a bare domain stays', I.normDomain('  acme.co.uk/ '), 'acme.co.uk');
check('www2. is www.', I.normDomain('www2.acme.de'), 'acme.de');
check('gmail is webmail', I.domainProblem('gmail.com', CFG), 'webmail-domain');
check('web.de is webmail', I.domainProblem('web.de', CFG), 'webmail-domain');
check('a company called mail-tech is not webmail', I.domainProblem('mailtech.de', CFG), null);
check('linkedin is a social domain', I.domainProblem('linkedin.com', CFG), 'shared-or-social-domain');
check('a wixsite subdomain is shared', I.domainProblem('acme.wixsite.com', CFG), 'shared-or-social-domain');
check('an excluded jurisdiction ccTLD', I.domainProblem('desk.ru', CFG), 'excluded-jurisdiction-domain');
check('an IP address', I.domainProblem('10.0.0.1', CFG), 'ip-address');
check('.invalid is reserved', I.domainProblem('x.invalid', CFG), 'reserved-domain');
check('no dot is no domain', I.domainProblem('localhost', CFG), 'bad-domain');
check('a good domain', I.domainProblem('acme.de', CFG), null);
check('country by ISO code', I.normCountry('de', CFG), 'Germany');
check('country by name, any case', I.normCountry('  NETHERLANDS ', CFG), 'Netherlands');
check('country alias', I.normCountry('United States', CFG), 'USA');
check('unknown country', I.normCountry('Atlantis', CFG), '');
check('an own-domain address', I.emailProblem('Jane.Doe@acme.de', 'acme.de'), null);
check('a subdomain address is own-domain', I.emailProblem('jane@eu.acme.de', 'acme.de'), null);
check('an off-domain address', I.emailProblem('jane@gmail.com', 'acme.de'), 'off-domain');
check('a lookalike domain is off-domain', I.emailProblem('jane@notacme.de', 'acme.de'), 'off-domain');
check('noreply is not a person', I.emailProblem('noreply@acme.de', 'acme.de'), 'not-a-person-mailbox');
check('a bad address', I.emailProblem('jane@@acme', 'acme.de'), 'bad-address');
check('dry rewrite keeps the local part', I.dryAddress('Jane.Doe@acme.de'), 'jane.doe@acme-de.dryrun.invalid');
check('an Overture category reads as words', I.cleanCategory('logistics_service'), 'logistics service');
check('a long category is dropped', I.cleanCategory('a b c d e'), '');

const rows = [
  { Company: 'FitCo Logistics GmbH', Website: 'https://www.fitco.example/', 'Contact Email': 'jane@fitco.example', 'Contact Name': 'Jane Doe', Country: 'DE' },
  { Company: 'Dup', Website: 'fitco.example', Country: 'Germany' },
  { Company: 'Webmail', Website: 'gmail.com', Country: 'Germany' },
  { Company: 'Far', Website: 'far.example', Country: 'Brazil' },
  { Company: '', Website: 'noname.example', Country: 'Germany' },
  { Company: 'Nowhere', Website: 'nowhere.example', Country: 'Atlantis' },
  { Company: 'Agency Contact', Website: 'acme.example', 'Contact Email': 'bob@agency.example', Country: 'Poland' },
];
const out = I.prepareCsv(rows, CFG);
check('valid rows', out.rows.map((r) => r.domain), ['fitco.example', 'acme.example']);
check('every row staged with its reason', out.staged.map((s) => s.reject_reason),
  [null, 'duplicate-domain (row 1)', 'webmail-domain', 'country-not-in-icp', 'no-company-name', 'unknown-country', null]);
check('an own-domain contact is written', [out.rows[0].contact_email, out.rows[0].contact_status], ['jane@fitco.example', 'written']);
check('an off-domain contact is not', [out.rows[1].contact_email, out.rows[1].contact_status], [null, 'off-domain']);
check('counts', [out.rows_in_file, out.rows_valid, out.rows_rejected, out.usable], [7, 2, 5, true]);
check('fingerprint shape', /^fnv1a64:[0-9a-f]{16}:2$/.test(out.fingerprint), true);
const reordered = I.prepareCsv([rows[6], rows[0]], CFG);
check('row order does not change the fingerprint', reordered.fingerprint, out.fingerprint);
const extraCol = I.prepareCsv(rows.map((r) => Object.assign({ Notes: 'x' + Math.random() }, r)), CFG);
check('a column the ingest does not write does not change it', extraCol.fingerprint, out.fingerprint);
const renamed = I.prepareCsv([Object.assign({}, rows[0], { Company: 'FitCo Renamed' }), rows[6]], CFG);
check('a renamed company changes it', renamed.fingerprint !== out.fingerprint, true);
const newContact = I.prepareCsv([Object.assign({}, rows[0], { 'Contact Email': 'max@fitco.example' }), rows[6]], CFG);
check('a changed contact changes it (the ingest writes contacts)', newContact.fingerprint !== out.fingerprint, true);
const none = I.prepareCsv([rows[2], rows[4]], CFG);
check('a file with no valid row is refused, with the reasons', [none.usable, none.refusal],
  [false, 'accounts.csv: no valid row (no-company-name x1, webmail-domain x1)']);
check('an empty file is refused', I.prepareCsv([], CFG).refusal, 'accounts.csv: no valid row (the file has no data rows)');
check('a file without a domain column is refused', I.prepareCsv([{ Company: 'A' }], CFG).staged[0].reject_reason, 'no-domain-column');
const single = I.prepareCsv([{ Company: 'A', Website: 'a.example' }], Object.assign({}, CFG, { defaultCountry: 'Germany' }));
check('no country column takes the ICP\'s only country', single.rows[0].country, 'Germany');
const dry = I.prepareCsv([rows[0]], Object.assign({}, CFG, { dry: true }));
check('a dry tenant never holds the real address', [dry.rows[0].contact_email, JSON.stringify(dry.staged[0].raw).indexOf('jane@fitco.example')],
  ['jane@fitco-example.dryrun.invalid', -1]);

console.log('\ningest: Overture places');
const PCFG = Object.assign({}, CFG, { source: 'b2b-overture', fileName: 'overture_places.json',
  categories: ['logistics_service'], locations: ['Germany', 'Rotterdam, Netherlands'] });
const places = JSON.parse(fs.readFileSync(path.join(HERE, 'fixtures', 'overture_places.json'), 'utf8'));
const po = I.preparePlaces(places, PCFG);
check('places kept', po.rows.map((r) => r.domain), ['hafen-logistik.example', 'maas-cargo.example']);
check('places refused, with why', po.staged.filter((s) => !s.valid).map((s) => s.reject_reason),
  ['category-not-asked', 'not-open', 'location-not-asked', 'shared-or-social-domain', 'duplicate-domain (row 1)', 'webmail-domain']);
check('a place keeps its city, category and licences', [po.rows[0].city, po.rows[0].category, po.rows[0].licences],
  ['Hamburg', 'logistics service', ['meta:CDLA-Permissive-2.0']]);
check('no contact comes from a directory', po.rows.every((r) => !('contact_email' in r) || r.contact_email == null), true);
check('not an array is no place', I.preparePlaces({}, PCFG).usable, false);

// ---------------------------------------------------------------------------------------------------------
console.log('\nenrichment: the fact is checked against the page');
const N = lib('code_b2b_normalise.js', ['checkFact', 'checkCity', 'normalise'], { OLLAMA_MODEL: 'qwen3.5:9b' });
const pages = [{ url: 'https://fitco.example/', text: 'FitCo Logistics\nWe run our own 12,000 m2 warehouse in\nHamburg-Billbrook and book by phone.' },
  { url: 'https://fitco.example/about', text: 'Family-owned since 1987 – 85 people.' }];
check('a quote on the page is kept with the page as source', N.checkFact('own 12,000 m2 warehouse in Hamburg-Billbrook', pages),
  { text: 'own 12,000 m2 warehouse in Hamburg-Billbrook', source_url: 'https://fitco.example/' });
check('case and whitespace differences still match, and the PAGE words are printed', N.checkFact('OWN 12,000 M2  warehouse', pages),
  { text: 'own 12,000 m2 warehouse', source_url: 'https://fitco.example/' });
check('a dash variant matches on the second page', N.checkFact('Family-owned since 1987 - 85 people', pages),
  { text: 'Family-owned since 1987 – 85 people', source_url: 'https://fitco.example/about' });
check('an invented fact is rejected', N.checkFact('award-winning logistics chain', pages), { rejected: 'not on any fetched page' });
check('too short', N.checkFact('warehouse', pages).rejected, 'length:1-words');
check('too long', /^length:/.test(N.checkFact('a b c d e f g h i j k l m n o p', pages).rejected), true);
check('a URL is never a fact', N.checkFact('see https://fitco.example now', pages).rejected, 'carries a quote mark, URL or address');
check('a city on the page is checked', N.checkCity('Hamburg', pages), 'Hamburg');
check('a city not on the page is not', N.checkCity('Berlin', pages), null);
check('no answer is dropped, not written', N.normalise({ lead_id: 1, pages: pages }, { error: 'ECONNREFUSED' }).write, false);
const good = N.normalise({ lead_id: 1, domain: 'fitco.example', pages: pages, fetch_ok: true },
  { response: JSON.stringify({ company_name: 'FitCo', city: 'Hamburg', category: 'logistics company', summary: 'A logistics firm.',
    fact_quote: 'own 12,000 m2 warehouse', employee_estimate: 85, founder_name: null, founder_title: null }) });
check('a good extraction', [good.write, good.payload.raw_extraction.fact, good.payload.raw_extraction.city_checked, good.payload.employee_estimate],
  [true, { text: 'own 12,000 m2 warehouse', source_url: 'https://fitco.example/', checked: true }, 'Hamburg', 85]);
const bad = N.normalise({ lead_id: 1, pages: pages }, { response: 'not json' });
check('an unparseable answer advances with a marker, no fact', [bad.write, bad.payload.raw_extraction.enrichment_status, bad.payload.raw_extraction.fact],
  [true, 'parse_failed', null]);

// ---------------------------------------------------------------------------------------------------------
console.log('\nscoring: the ICP decides, a lead that does not fit is dropped');
const E = lib('code_b2b_evaluate.js', ['evaluate'], { ICP_DESCRIPTION: 'Independent logistics companies.', ICP_COUNTRIES: ['Germany'] });
const S = lib('code_b2b_score.js', ['applyFit']);
const okLead = { lead_id: 3, company_name: 'FitCo', country: 'Germany', raw_extraction: { enrichment_status: 'ok', summary: 'Logistics.', excerpt: 'text' } };
check('blocklisted is disqualified, no model', [E.evaluate(Object.assign({}, okLead, { blocklisted: true })).needs_model,
  E.evaluate(Object.assign({}, okLead, { blocklisted: true })).payload.disqualified], [false, true]);
check('unreachable is disqualified', E.evaluate(Object.assign({}, okLead, { raw_extraction: { enrichment_status: 'unreachable' } })).payload.disqualify_reason,
  'no functioning website');
check('outside the ICP countries is disqualified', E.evaluate(Object.assign({}, okLead, { country: 'Poland' })).payload.disqualified, true);
check('no readable text is unclear (45), no model', [E.evaluate(Object.assign({}, okLead, { raw_extraction: { enrichment_status: 'no_readable_text' } })).payload.fit_score,
  E.evaluate(Object.assign({}, okLead, { raw_extraction: { enrichment_status: 'no_readable_text' } })).needs_model], [45, false]);
const ev = E.evaluate(okLead);
check('a readable lead goes to the model with the ICP', [ev.needs_model, ev.system_prompt.indexOf('Independent logistics companies.') !== -1], [true, true]);
check('fits -> 75', S.applyFit(ev, { response: '{"fit":"fits","reason":"r"}' }).payload, { lead_id: 3, fit_score: 75, disqualified: false, disqualify_reason: null, rationale: 'fits: r' });
check('does_not_fit -> disqualified', S.applyFit(ev, { response: '{"fit":"does_not_fit","reason":"a bakery"}' }).payload,
  { lead_id: 3, fit_score: 0, disqualified: true, disqualify_reason: 'does not fit the ICP: a bakery', rationale: 'does_not_fit: a bakery' });
check('unclear -> 45', S.applyFit(ev, { response: '{"fit":"unclear","reason":"r"}' }).payload.fit_score, 45);
check('an answer off the enum is unclear', S.applyFit(ev, { response: '{"fit":"maybe","reason":"r"}' }).payload.fit_score, 45);
check('no answer is dropped (stays enriched)', S.applyFit(ev, {}).write, false);

// ---------------------------------------------------------------------------------------------------------
console.log('\ntemplate');
const OPT = "If this isn't relevant, reply 'no' and I won't email again.";
const T = lib('code_b2b_template.js', ['renderFirstTouch', 'renderFollowUp', 'gate', 'leadFacts', 'pickSmykm', 'pickClaims',
  'messageProblems', 'cleanCompany', 'greeting', 'countUrls'], { SENDER_NAME: 'Dana Dryrun', SENDER_TITLE: 'Head of Partnerships, Acme Slots', OPT_OUT_TEXT: OPT });
const CLAIMS = [{ code: 'A1', slot: 'ask', body: 'Would a short call next week be useful?' },
  { code: 'D1', slot: 'description', body: 'Acme Slots lets carriers book delivery slots online.' },
  { code: 'D2', slot: 'description', body: 'A second description is never used.' },
  { code: 'L1', slot: 'link', body: 'Overview: https://acme.example/o' }];
const facts = T.leadFacts({ fact: { text: 'own 12,000 m2 warehouse', source_url: 'https://fitco.example/', checked: true }, source_city: 'HAMBURG', source_category: 'logistics_service' });
check('facts: the checked fact, the source city (caps fixed), the category', facts,
  { fact: 'own 12,000 m2 warehouse', fact_source_url: 'https://fitco.example/', city: 'Hamburg', category: 'logistics service' });
check('an unchecked fact is not a fact', T.leadFacts({ fact: { text: 'invented thing here', checked: false } }).fact, '');
check('a fact with no source URL is not a fact', T.leadFacts({ fact: { text: 'some real words here', checked: true } }).fact, '');
check('the site fact comes first', T.pickSmykm(facts), 'site');
check('then category + city', T.pickSmykm({ fact: '', city: 'Hamburg', category: 'logistics service' }), 'category_city');
check('then the company', T.pickSmykm({ fact: '', city: '', category: '' }), 'company');
check('one claim per slot, first by code', Object.keys(T.pickClaims(CLAIMS)).sort(), ['ask', 'description', 'link']);
check('no ask, no draft', T.pickClaims(CLAIMS.filter((c) => c.slot !== 'ask')), null);
const ft = T.renderFirstTouch({ lead_id: 3, company_name: 'FITCO LOGISTICS GMBH', domain: 'fitco.example', email: 'jane@fitco.example',
  contact_name: 'Jane Doe', facts: facts, claims: CLAIMS });
check('the first touch, line by line', ft.body.split('\n'), ['Hi Jane,', '', "I'm Dana Dryrun, Head of Partnerships, Acme Slots.", '',
  'I noticed Fitco Logistics\' website mentions "own 12,000 m2 warehouse".', '', 'Acme Slots lets carriers book delivery slots online.', '',
  'Overview: https://acme.example/o', '', 'Would a short call next week be useful?', '', 'Best,', 'Dana Dryrun', 'Head of Partnerships, Acme Slots', '', OPT]);
check('subject, variant, claims, source URL', [ft.subject, ft.variant, ft.claims, ft.fact_source_url],
  ['A question for Fitco Logistics', 'template/b2b/site/named', ['D1', 'L1', 'A1'], 'https://fitco.example/']);
check('no problems', ft.problems, []);
check('a role inbox is "Hi there,"', T.greeting('info@fitco.example', 'Jane Doe'), 'Hi there,');
check('missing claims write nothing', T.renderFirstTouch({ lead_id: 3, company_name: 'X', domain: 'x.example', facts: facts, claims: [] }).ok, false);
const two = CLAIMS.concat([{ code: 'P1', slot: 'proof', body: 'See www.acme.example/case for the case.' }]);
check('a second URL is a problem', T.renderFirstTouch({ lead_id: 3, company_name: 'X', domain: 'x.example', email: '', facts: facts, claims: two }).problems, ['too-many-urls']);
check('messageProblems: opt-out missing', T.messageProblems(ft.body.replace('\n\n' + OPT, '')), ['opt-out-line']);
check('messageProblems: opt-out twice', T.messageProblems(ft.body.replace('Hi Jane,', 'Hi Jane,\n' + OPT)).indexOf('opt-out-line') !== -1, true);
check('messageProblems: opt-out not last', T.messageProblems(ft.body + '\nP.S.'), ['opt-out-line']);
check('messageProblems: no signature', T.messageProblems(ft.body.replace('Dana Dryrun\nHead', 'Dana\nHead')), ['no-signature']);
const fu = T.renderFollowUp({ lead_id: 3, n: 1, company_name: 'FitCo GmbH', domain: 'fitco.example', email: 'jane@fitco.example',
  contact_name: 'Jane Doe', first_subject: ft.subject, first_body: ft.body, first_sent_at: '2026-11-20T10:00:00Z' });
check('follow-up #1: subject and variant', [fu.subject, fu.variant], ['Re: A question for Fitco Logistics', 'follow-up-1/template/b2b']);
const fuLines = fu.body.split('\n');
check('follow-up: the opt-out line once, last', [fuLines[fuLines.length - 1], fuLines.filter((l) => l === OPT).length, fuLines[fuLines.length - 2]], [OPT, 1, '']);
check('follow-up quotes the first email without its opt-out line', fu.body.indexOf('> ' + OPT), -1);
check('follow-up #3 does not exist', (() => { try { T.renderFollowUp({ n: 3 }); return 'no throw'; } catch (e) { return 'threw'; } })(), 'threw');
check('gate: a verified address in a clocked country approves', T.gate({ auto_approve: true, email: 'jane@fitco.example', verified: true, country: 'Germany', domain: 'fitco.example' }, ['germany']).status, 'approved');
check('gate: no clock holds', T.gate({ auto_approve: true, email: 'jane@fitco.example', verified: true, country: 'Mars', domain: 'fitco.example' }, ['germany']).tags, ['no-send-clock']);

// ---------------------------------------------------------------------------------------------------------
console.log('\nthe copies match the clinical sources byte for byte');
function fnSource(src, name) {
  src = src.replace(/\r\n/g, '\n');
  const m = new RegExp('^(?:async )?function ' + name + '\\([^)]*\\) \\{\\n[\\s\\S]*?^\\}', 'm').exec(src);
  return m ? m[0] : null;
}
const clinFetch = fs.readFileSync(path.join(HERE, '..', 'enrichment', 'code_fetch.js'), 'utf8');
const b2bFetch = fs.readFileSync(path.join(HERE, 'code_b2b_fetch.js'), 'utf8');
for (const f of ['htmlToText', 'get', 'homepageLadder', 'parseAbsolute', 'resolveUrl', 'discoverLinks', 'mapLimit']) {
  check('code_b2b_fetch.js ' + f + '() is enrichment\'s', fnSource(b2bFetch, f) !== null && fnSource(b2bFetch, f) === fnSource(clinFetch, f), true);
}
const clinTpl = fs.readFileSync(path.join(HERE, '..', 'drafting', 'code_template.js'), 'utf8');
const b2bTpl = fs.readFileSync(srcPath('code_b2b_template.js'), 'utf8');
for (const f of ['isAcronym', 'titleWord', 'fixCaps', 'fixCapsPlain', 'cleanCompany', 'possessive', 'localPart', 'isRoleInbox',
  'addressIsPersons', 'firstName', 'addressing', 'greeting', 'holdTags', 'gate', 'withTags']) {
  check('code_b2b_template.js ' + f + '() is drafting\'s', fnSource(b2bTpl, f) !== null && fnSource(b2bTpl, f) === fnSource(clinTpl, f), true);
}

console.log('\n' + passed + ' passed, ' + failed + ' failed');
if (failed) process.exit(1);
