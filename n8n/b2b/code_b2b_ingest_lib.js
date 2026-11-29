// b2b ingest library -- the pure half of the two b2b ingest Code nodes (Prepare CSV, Prepare Places).
//
// build_workflow.py ships each of those nodes as THIS file followed by its own node body
// (code_b2b_csv.js / code_b2b_overture.js), with the tenant's settings substituted there. Everything here is
// pure: no n8n data reads (the dollar-sign accessors), no build placeholders -- the build refuses either.
//
// The shape is Workflow 1's (n8n/ingestion): the file is collapsed into ONE item carrying a fingerprint of
// exactly the columns the ingest writes (FNV-1a/64 in BigInt -- the Code sandbox refuses require('crypto')),
// so the workflow works only when the file changed. What is new is the validation: a client file is not a
// file we wrote, so every row is checked and every refusal recorded with its reason (b2b_staging, migration
// 050), and a file with no valid row is refused outright.

const FNV_OFFSET = 14695981039346656037n;
const FNV_PRIME = 1099511628211n;
const FNV_MASK = (1n << 64n) - 1n;

// The columns each ingest writes -- and therefore hashes. build_workflow.py checks these against the upsert
// statement: a column hashed but not written makes pointless re-ingests, a column written but not hashed
// means a change to it is never ingested (Workflow 1's two silent failures).
const CSV_FINGERPRINT_FIELDS = ['domain', 'company_name', 'country', 'city', 'category', 'contact_name',
  'contact_email', 'contact_title'];
const PLACE_FINGERPRINT_FIELDS = ['domain', 'company_name', 'country', 'city', 'category', 'overture_id',
  'licences'];

// The header names a client's CSV may use for each column (case, spaces and punctuation ignored). Only
// company and domain are required; a contact is optional (docs/CLOUD_PLAN.md W6).
const CSV_HEADERS = {
  company_name: ['company', 'companyname', 'company_name', 'account', 'accountname', 'organisation',
    'organization', 'name'],
  domain: ['domain', 'website', 'web', 'url', 'site', 'homepage', 'companydomain', 'companywebsite'],
  contact_name: ['contactname', 'contact', 'fullname', 'person', 'firstnamelastname'],
  contact_email: ['contactemail', 'email', 'emailaddress', 'mail'],
  contact_title: ['contacttitle', 'title', 'jobtitle', 'role', 'position'],
  country: ['country', 'countryname', 'countrycode'],
  city: ['city', 'town', 'locality'],
  category: ['category', 'industry', 'sector', 'type'],
};

// Webmail and shared-host domains are never a company's own domain: a lead keyed on gmail.com would be
// every prospect at once, and a blocklist entry for it would block them all.
const WEBMAIL_RE = /^(gmail|googlemail|yahoo|ymail|rocketmail|hotmail|outlook|live|msn|aol|icloud|me|mac|proton|protonmail|pm|gmx|web|mail|email|yandex|zoho|zohomail|t-online|freenet|orange|wanadoo|free|laposte|sfr|libero|virgilio|tiscali|qq|163|126|seznam|wp|o2|onet|interia|rediffmail|naver|daum)\.([a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})$/;
const SHARED_HOST_RE = /(^|\.)(linkedin\.com|facebook\.com|fb\.com|instagram\.com|twitter\.com|x\.com|youtube\.com|tiktok\.com|google\.com|goo\.gl|bit\.ly|wikipedia\.org|yelp\.[a-z.]+|yellowpages\.[a-z.]+|wixsite\.com|wordpress\.com|blogspot\.com|business\.site|squarespace\.com|weebly\.com|jimdo\.com|jimdosite\.com|webnode\.[a-z.]+|github\.io|carrd\.co|linktr\.ee)$/;
const RESERVED_TLD_RE = /\.(localhost|local|invalid|internal|arpa|lan|home|corp)$/;
const HOST_RE = /^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$/;

// Never a person, never a business inbox worth writing to (the same idea as Contact Lookup's list).
const NOT_A_PERSON_LOCALPARTS = ['noreply', 'no-reply', 'donotreply', 'do-not-reply', 'mailer-daemon',
  'postmaster', 'abuse', 'careers', 'jobs', 'recruiting', 'hr', 'privacy', 'gdpr', 'dpo', 'legal', 'billing',
  'invoices', 'invoice', 'accounts', 'accounting', 'press', 'media', 'ir', 'investors', 'webmaster',
  'unsubscribe'];
const EMAIL_RE = /^[^\s@<>(),;:"']+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$/;

// Country spellings a client may write that are not Section 12's own.
const COUNTRY_ALIASES = {
  'united states': 'USA', 'united states of america': 'USA', 'us': 'USA', 'u.s.': 'USA', 'u.s.a.': 'USA',
  'america': 'USA', 'uk': 'United Kingdom', 'u.k.': 'United Kingdom', 'great britain': 'United Kingdom',
  'england': 'United Kingdom', 'scotland': 'United Kingdom', 'wales': 'United Kingdom',
  'northern ireland': 'United Kingdom', 'czechia': 'Czech Republic', 'turkiye': 'Turkey', 'türkiye': 'Turkey',
  'united arab emirates': 'UAE', 'korea': 'South Korea', 'republic of korea': 'South Korea',
  'the netherlands': 'Netherlands', 'holland': 'Netherlands', 'north macedonia': 'Macedonia',
  'ivory coast': "Cote d'Ivoire", "côte d'ivoire": "Cote d'Ivoire",
};

function str(v) {
  return v === null || v === undefined ? '' : String(v).replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim();
}

function fold(v) {
  return str(v).normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
}

function headerKey(h) {
  return fold(h).replace(/[^a-z0-9]+/g, '');
}

// A website, a URL or a bare domain -> the host the leads table is keyed on: lower case, no scheme, no
// credentials, no www., no path/query/fragment, no port, no trailing dot. '' when nothing host-like is left.
function normDomain(v) {
  let s = str(v).toLowerCase();
  s = s.replace(/^[a-z][a-z0-9+.-]*:\/\//, '').replace(/^\/\//, '');
  s = s.replace(/^[^/@]*@/, '');
  s = s.split(/[/?#\s]/)[0];
  s = s.replace(/\.+$/, '').replace(/:\d*$/, '').replace(/\.+$/, '').replace(/^www\d?\./, '');
  return s;
}

function domainProblem(d, cfg) {
  if (!d) return 'no-domain';
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(d) || d.indexOf(':') !== -1) return 'ip-address';
  if (RESERVED_TLD_RE.test(d)) return 'reserved-domain';
  if (!HOST_RE.test(d)) return 'bad-domain';
  if (WEBMAIL_RE.test(d)) return 'webmail-domain';
  if (SHARED_HOST_RE.test(d)) return 'shared-or-social-domain';
  const tld = d.split('.').pop();
  if (((cfg && cfg.excludedTlds) || []).indexOf(tld) !== -1) return 'excluded-jurisdiction-domain';
  return null;
}

// A country as Section 12's clock table spells it, or '' -- by name (any case, accents ignored), ISO 3166
// alpha-2 code, or one of the aliases above.
function normCountry(v, cfg) {
  const raw = str(v);
  if (!raw) return '';
  const clocks = (cfg && cfg.clockCountries) || [];
  const key = fold(raw);
  for (const c of clocks) if (fold(c) === key) return c;
  if (/^[a-z]{2}$/.test(key) && cfg && cfg.iso2 && cfg.iso2[key.toUpperCase()]) {
    const byCode = cfg.iso2[key.toUpperCase()];
    for (const c of clocks) if (c === byCode) return c;
  }
  const alias = COUNTRY_ALIASES[key] || COUNTRY_ALIASES[raw.toLowerCase()];
  if (alias) for (const c of clocks) if (c === alias) return c;
  return '';
}

// '' -> the row may take the tenant's one ICP country; a country outside the ICP is refused.
function countryProblem(country, cfg) {
  if (!country) return 'no-country';
  const icp = (cfg && cfg.icpCountries) || ['*'];
  if (icp.indexOf('*') === -1 && icp.indexOf(country) === -1) return 'country-not-in-icp';
  return null;
}

function emailProblem(email, domain) {
  const e = str(email).toLowerCase();
  if (!e) return 'none';
  if (!EMAIL_RE.test(e)) return 'bad-address';
  const at = e.lastIndexOf('@');
  const local = e.slice(0, at);
  const host = e.slice(at + 1);
  if (NOT_A_PERSON_LOCALPARTS.indexOf(local) !== -1 || NOT_A_PERSON_LOCALPARTS.indexOf(local.replace(/[^a-z]/g, '')) !== -1) {
    return 'not-a-person-mailbox';
  }
  // The client vouches for its list, but only for an address on the account's own domain: anything else is
  // somebody else's mailbox (an agency, a webmail account) and is never written as this lead's contact.
  if (host !== domain && host.slice(-(domain.length + 1)) !== '.' + domain) return 'off-domain';
  return null;
}

// A dry tenant (docs/tenancy.md section 2) never holds a real address: the local part is kept (so the
// greeting rules still see it) and the domain becomes <domain-with-dashes>.dryrun.invalid.
function dryAddress(email) {
  const e = str(email).toLowerCase();
  const at = e.lastIndexOf('@');
  return e.slice(0, at) + '@' + e.slice(at + 1).replace(/\./g, '-') + '.dryrun.invalid';
}

function cleanName(v, max) {
  const s = str(v).replace(/[<>{}"]/g, '');
  return s.length > max ? '' : s;
}

// A category as a phrase a sentence can carry: 'logistics_service' -> 'logistics service'. At most four
// words of letters (a client's 'B2B SaaS' stays), else nothing.
function cleanCategory(v) {
  const s = str(v).replace(/[_/]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
  if (!s || !/^[a-z0-9&' -]+$/.test(s) || s.split(' ').length > 4 || s.length > 40) return '';
  return s;
}

function fnv1a64(text) {
  const bytes = new TextEncoder().encode(text);
  let h = FNV_OFFSET;
  for (let i = 0; i < bytes.length; i++) {
    h ^= BigInt(bytes[i]);
    h = (h * FNV_PRIME) & FNV_MASK;
  }
  let hex = h.toString(16);
  while (hex.length < 16) hex = '0' + hex;
  return hex;
}

// Tab-separated, sorted by domain: a value cannot hold a tab or a newline (str() turns them into spaces), so
// no two different row sets serialise to the same text.
function fingerprint(rows, fields) {
  const lines = rows.map(function (r) {
    return fields.map(function (f) { return Array.isArray(r[f]) ? r[f].join(',') : str(r[f]); }).join('\t');
  }).sort();
  return 'fnv1a64:' + fnv1a64(lines.join('\n')) + ':' + rows.length;
}

function finish(staged, fields, cfg) {
  const valid = staged.filter(function (s) { return s.valid; });
  return {
    source: cfg.source,
    file_name: cfg.fileName,
    fingerprint: fingerprint(valid, fields),
    rows_in_file: staged.length,
    rows_valid: valid.length,
    rows_rejected: staged.length - valid.length,
    // A file with no valid row is not a version of anything: refused, never recorded (b2b_ingest_log
    // requires rows_valid >= 1), and the workflow stops with the reasons.
    usable: valid.length > 0,
    refusal: valid.length > 0 ? null : refusalText(staged, cfg),
    rows: valid,
    staged: staged,
  };
}

function refusalText(staged, cfg) {
  const counts = {};
  staged.forEach(function (s) { counts[s.reject_reason] = (counts[s.reject_reason] || 0) + 1; });
  const parts = Object.keys(counts).sort().map(function (k) { return k + ' x' + counts[k]; });
  return cfg.fileName + ': no valid row' + (staged.length ? ' (' + parts.join(', ') + ')' : ' (the file has no data rows)');
}

// --- the client's CSV --------------------------------------------------------------------------------------

function csvColumns(headers) {
  const out = {};
  const keys = headers.map(headerKey);
  Object.keys(CSV_HEADERS).forEach(function (field) {
    for (const want of CSV_HEADERS[field]) {
      const i = keys.indexOf(want);
      if (i !== -1) { out[field] = headers[i]; return; }
    }
  });
  // 'name' is the company only when no contact-name column claimed it.
  return out;
}

// A dry tenant's staged copy of the row keeps no real address either.
function scrubRaw(rec) {
  const out = {};
  Object.keys(rec).forEach(function (k) {
    const v = str(rec[k]);
    out[k] = /@/.test(v) && EMAIL_RE.test(v.toLowerCase()) ? dryAddress(v) : (/@/.test(v) ? '(address removed: dry tenant)' : rec[k]);
  });
  return out;
}

// `records` are the parsed CSV rows (objects keyed by the file's own headers), in file order.
function prepareCsv(records, cfg) {
  const headers = [];
  records.forEach(function (r) { Object.keys(r).forEach(function (k) { if (headers.indexOf(k) === -1) headers.push(k); }); });
  const col = csvColumns(headers);
  const seen = {};
  const staged = records.map(function (rec, i) {
    const get = function (f) { return col[f] ? rec[col[f]] : ''; };
    const domain = normDomain(get('domain'));
    const company = cleanName(get('company_name'), 120);
    let country = normCountry(get('country'), cfg);
    if (!str(get('country')) && cfg.defaultCountry) country = cfg.defaultCountry;
    const row = {
      row_no: i + 1,
      raw: cfg.dry ? scrubRaw(rec) : rec,
      domain: domain || null,
      company_name: company || null,
      country: country || null,
      city: cleanName(get('city'), 80) || null,
      category: cleanCategory(get('category')) || null,
      contact_name: null,
      contact_email: null,
      contact_title: null,
      contact_status: 'none',
      valid: false,
      reject_reason: null,
    };
    let reason = null;
    if (!col.domain) reason = 'no-domain-column';
    else if (!col.company_name) reason = 'no-company-column';
    else reason = domainProblem(domain, cfg);
    if (!reason && !company) reason = 'no-company-name';
    if (!reason && str(get('country')) && !country) reason = 'unknown-country';
    if (!reason) reason = countryProblem(country, cfg);
    if (!reason && seen[domain]) reason = 'duplicate-domain (row ' + seen[domain] + ')';
    if (!reason) {
      seen[domain] = row.row_no;
      const email = str(get('contact_email')).toLowerCase();
      const why = emailProblem(email, domain);
      if (why === null) {
        row.contact_email = cfg.dry ? dryAddress(email) : email;
        row.contact_name = cleanName(get('contact_name'), 80) || null;
        row.contact_title = cleanName(get('contact_title'), 120) || null;
        row.contact_status = 'written';
      } else {
        row.contact_status = why;
      }
    }
    row.valid = !reason;
    row.reject_reason = reason;
    return row;
  });
  return finish(staged, CSV_FINGERPRINT_FIELDS, cfg);
}

// --- Overture places ---------------------------------------------------------------------------------------

// "Germany" or "Hamburg, Germany" -> {country, city}.
function parseLocation(loc, cfg) {
  const parts = str(loc).split(',').map(str).filter(Boolean);
  if (!parts.length) return null;
  const country = normCountry(parts[parts.length - 1], cfg);
  if (!country) return null;
  return { country: country, city: parts.length > 1 ? fold(parts.slice(0, -1).join(', ')) : null };
}

// `places` are overture_harvest.py's records: {id, name, cat, website, locality, region, country (ISO2),
// operating_status, src}. The harvest already filtered by category and country; this filters again, so a
// stale or hand-edited file cannot bring in what the tenant did not ask for.
function preparePlaces(places, cfg) {
  const cats = (cfg.categories || []).map(function (c) { return str(c).toLowerCase(); });
  const locs = (cfg.locations || []).map(function (l) { return parseLocation(l, cfg); }).filter(Boolean);
  const seen = {};
  const list = Array.isArray(places) ? places : [];
  const staged = list.map(function (p, i) {
    const domain = normDomain(p && p.website);
    const country = normCountry(p && p.country, cfg);
    const city = cleanName(p && p.locality, 80);
    const row = {
      row_no: i + 1,
      raw: p,
      domain: domain || null,
      company_name: cleanName(p && p.name, 120) || null,
      country: country || null,
      city: city || null,
      category: cleanCategory(p && p.cat) || null,
      overture_id: str(p && p.id) || null,
      licences: (Array.isArray(p && p.src) ? p.src : []).map(str).filter(Boolean).sort(),
      contact_status: 'none',
      valid: false,
      reject_reason: null,
    };
    let reason = null;
    if (!p || typeof p !== 'object') reason = 'not-a-place';
    else if (!row.overture_id) reason = 'no-overture-id';
    else if (p.operating_status && str(p.operating_status).toLowerCase() !== 'open') reason = 'not-open';
    else if (cats.indexOf(str(p.cat).toLowerCase()) === -1) reason = 'category-not-asked';
    if (!reason) reason = domainProblem(domain, cfg);
    if (!reason && !row.company_name) reason = 'no-company-name';
    if (!reason && !country) reason = 'unknown-country';
    if (!reason && !locs.some(function (l) { return l.country === country && (!l.city || l.city === fold(city)); })) {
      reason = 'location-not-asked';
    }
    if (!reason) reason = countryProblem(country, cfg);
    if (!reason && seen[domain]) reason = 'duplicate-domain (row ' + seen[domain] + ')';
    if (!reason) seen[domain] = row.row_no;
    row.valid = !reason;
    row.reject_reason = reason;
    return row;
  });
  return finish(staged, PLACE_FINGERPRINT_FIELDS, cfg);
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------
