// Fetch Site Pages (b2b) -- n8n Code node (Run Once for All Items).
//
// The b2b version of n8n/enrichment/code_fetch.js: the homepage, then up to MAX_SUBPAGES about / services /
// contact pages found in its links (falling back to the literal paths), five leads at a time. The fetch
// helpers below (htmlToText, get, homepageLadder, parseAbsolute, resolveUrl, discoverLinks, mapLimit) are
// copied from the clinical file BYTE FOR BYTE -- test_b2b_units.js fails if the two drift -- because the
// clinical builder's output must not change (W6 owns no clinical code) and a Code node cannot import.
//
// What is b2b: no chatbot detection (that is the clinical product's disqualifier), and the extraction prompt
// carries the tenant's ICP (icp.description, substituted at build from tenant.json) so the model picks the
// fact that matters to THIS client. Every page's text travels on to Normalise, which checks the model's fact
// against it word for word.

const MAX_PAGE_CHARS = 6000;
const MAX_TOTAL_CHARS = 24000;
const MAX_SUBPAGES = 4;
const TIMEOUT_MS = 12000;
const RETRY_TIMEOUT_MS = 20000;
const UA = 'NovaScoutBot/1.0 (+https://github.com/abdullahamir2308/nova-scout)';
const FALLBACK_PATHS = ['/about', '/services', '/contact'];

const LINK_KEYWORDS = [
  'about', 'about-us', 'aboutus', 'company', 'who-we-are', 'our-story', 'ueber-uns', 'uber-uns', 'unternehmen',
  'over-ons', 'a-propos', 'qui-sommes-nous', 'chi-siamo', 'sobre', 'quienes-somos', 'nosotros', 'empresa',
  'o-nas', 'onas', 'o-firmie', 'hakkimizda', 'despre',
  'service', 'services', 'leistungen', 'diensten', 'servicios', 'servizi', 'uslugi', 'oferta', 'solutions',
  'what-we-do', 'products', 'produkte',
  'contact', 'kontakt', 'contacto', 'contatti', 'impressum',
  'team', 'leadership', 'management', 'our-team', 'people',
];

// The tenant's ideal customer, from tenant.json icp.description (docs/tenancy.md section 5).
const ICP_DESCRIPTION = __ICP_DESCRIPTION__;

const SYSTEM_PROMPT = [
  'You extract facts about one company from the text of its own website.',
  'The facts are for a salesperson whose ideal customer is described below. Do not judge whether the company fits; only report what the website says.',
  'IDEAL CUSTOMER: ' + ICP_DESCRIPTION,
  '',
  'Rules:',
  '- Use ONLY facts stated in the supplied website text. Never infer, guess, or use outside knowledge.',
  '- If a fact is not stated, return null. A null is correct; an invention is a bug.',
  '- company_name: the company\'s name as the website writes it. Otherwise null.',
  '- city: the city of the company\'s main office if the website states it, as a plain city name. Otherwise null.',
  '- category: what kind of business this is, in two to five plain words (for example "logistics company" or "dental clinic"). Otherwise null.',
  '- summary: one factual sentence on what the company does, taken from the text. No marketing adjectives.',
  '- fact_quote: one short, specific, concrete fact about the company that matters to the ideal customer above, copied WORD FOR WORD from the website text: 3 to 15 consecutive words exactly as they appear, without quotation marks. It is checked against the page and thrown away if it is not there. null if there is no such fact.',
  '- employee_estimate: only if the website states a headcount or team size. Never estimate. Otherwise null.',
  '- founder_name: the founder, owner, CEO or managing director if the website names one. Otherwise null.',
  '- founder_title: that person\'s title as written on the website. Otherwise null.',
].join('\n');

const helpers = this.helpers;

// ---- copied verbatim from n8n/enrichment/code_fetch.js (test_b2b_units.js keeps them identical) ----------

function htmlToText(html) {
  return html
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<noscript[\s\S]*?<\/noscript>/gi, ' ')
    .replace(/<svg[\s\S]*?<\/svg>/gi, ' ')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(p|div|li|h[1-6]|tr|section|article|td)>/gi, '\n')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"')
    .replace(/&#0?39;|&apos;/gi, "'")
    .replace(/&#(\d+);/g, (_, n) => String.fromCharCode(Number(n)))
    .split('\n')
    .map((l) => l.replace(/[ \t\u00a0]+/g, ' ').trim())
    .filter(Boolean)
    .join('\n');
}

async function get(url, opts) {
  const o = opts || {};
  return await helpers.httpRequest({
    method: 'GET',
    url,
    timeout: o.timeout || TIMEOUT_MS,
    headers: { 'User-Agent': UA, Accept: o.accept || 'text/html,application/xhtml+xml', 'Accept-Language': 'en,*;q=0.5' },
    json: false,
    returnFullResponse: true,
    ignoreHttpStatusErrors: true,
    skipSslCertificateValidation: o.insecure === true,
  });
}

function homepageLadder(domain) {
  const bare = domain.replace(/^www\./, '');
  const rungs = [
    { label: 'https', url: 'https://' + domain + '/', timeout: TIMEOUT_MS, insecure: false },
  ];
  if (domain === bare) {
    rungs.push({ label: 'https+www', url: 'https://www.' + bare + '/', timeout: RETRY_TIMEOUT_MS, insecure: false });
  }
  rungs.push({ label: 'https+insecure', url: 'https://' + domain + '/', timeout: RETRY_TIMEOUT_MS, insecure: true });
  rungs.push({ label: 'http', url: 'http://' + domain + '/', timeout: RETRY_TIMEOUT_MS, insecure: false });
  return rungs;
}

function parseAbsolute(u) {
  const m = String(u).match(/^(https?):\/\/([^/?#]+)([^?#]*)/i);
  if (!m) return null;
  const proto = m[1].toLowerCase();
  const hostPort = m[2].toLowerCase();
  return {
    protocol: proto,
    hostname: hostPort.replace(/:\d+$/, ''),
    origin: proto + '://' + hostPort,
    pathname: m[3] || '/',
  };
}

function resolveUrl(href, baseUrl) {
  let h = String(href).trim();
  if (!h || h.charAt(0) === '#') return null;
  if (/^(mailto:|tel:|javascript:|data:|sms:|whatsapp:)/i.test(h)) return null;
  h = h.split('#')[0].split('?')[0];
  if (!h) return null;
  if (/^https?:\/\//i.test(h)) return parseAbsolute(h);
  const b = parseAbsolute(baseUrl);
  if (!b) return null;
  if (h.slice(0, 2) === '//') return parseAbsolute(b.protocol + ':' + h);
  let path;
  if (h.charAt(0) === '/') {
    path = h;
  } else {
    path = b.pathname.replace(/[^/]*$/, '') + h;
  }
  const segs = [];
  for (const s of path.split('/')) {
    if (s === '' || s === '.') continue;
    if (s === '..') {
      segs.pop();
      continue;
    }
    segs.push(s);
  }
  return parseAbsolute(b.origin + '/' + segs.join('/'));
}

function discoverLinks(html, baseUrl, host) {
  const out = [];
  const seen = new Set();
  const re = /<a\b[^>]*?href\s*=\s*["']([^"']+)["']/gi;
  let m;
  let anchors = 0;
  while ((m = re.exec(html)) !== null) {
    anchors++;
    const abs = resolveUrl(m[1], baseUrl);
    if (!abs) continue;
    if (abs.hostname.replace(/^www\./, '') !== host) continue;
    const path = abs.pathname.replace(/\/+$/, '');
    if (!path) continue;
    const clean = abs.origin + path;
    if (seen.has(clean)) continue;
    const slug = path.toLowerCase();
    if (LINK_KEYWORDS.some((k) => slug.includes(k))) {
      seen.add(clean);
      out.push(clean);
    }
  }
  return { links: out, anchors };
}

const CONCURRENCY = 5;

async function mapLimit(items, limit, fn) {
  const results = new Array(items.length);
  let next = 0;
  const workers = [];
  for (let w = 0; w < Math.min(limit, items.length); w++) {
    workers.push(
      (async () => {
        for (;;) {
          const i = next++;
          if (i >= items.length) return;
          results[i] = await fn(items[i]);
        }
      })()
    );
  }
  await Promise.all(workers);
  return results;
}

// ---- end of the verbatim copy ----------------------------------------------------------------------------

async function processLead(item) {
  const lead = item.json;
  const domain = String(lead.domain).trim().replace(/^https?:\/\//, '').replace(/\/.*$/, '');
  const host = domain.replace(/^www\./, '');
  let base = 'https://' + domain;

  const rec = {
    lead_id: lead.id,
    domain,
    company_name: lead.company_name,
    country: lead.country,
    fetch_ok: false,
    fetch_errors: [],
    pages_fetched: 0,
    discovered: [],
    anchors_seen: 0,
    reached_via: null,
    pages: [],
  };

  const pages = [];
  let home = null;
  let insecureBase = false;
  for (const rung of homepageLadder(domain)) {
    try {
      const r = await get(rung.url, { timeout: rung.timeout, insecure: rung.insecure });
      if (r.statusCode >= 400) {
        rec.fetch_errors.push(rung.label + ' / -> HTTP ' + r.statusCode);
        continue;
      }
      home = r;
      rec.reached_via = rung.label;
      insecureBase = rung.insecure;
      base = rung.url.replace(/\/$/, '');
      break;
    } catch (e) {
      rec.fetch_errors.push(rung.label + ' / -> ' + (e.message || String(e)).slice(0, 120));
    }
  }

  if (home) {
    rec.fetch_ok = true;
    const homeHtml = String(home.body || '');
    const finalUrl = (home.request && home.request.uri && home.request.uri.href) || base + '/';
    pages.push({ url: finalUrl, text: htmlToText(homeHtml) });
    const disc = discoverLinks(homeHtml, finalUrl, host);
    rec.anchors_seen = disc.anchors;
    const targets = disc.links.slice(0, MAX_SUBPAGES);
    rec.discovered = targets.slice();
    for (const p of FALLBACK_PATHS) {
      if (targets.length >= MAX_SUBPAGES) break;
      const u = base + p;
      if (!targets.includes(u)) targets.push(u);
    }
    for (const url of targets) {
      try {
        const rr = await get(url, { insecure: insecureBase });
        if (rr.statusCode >= 400) {
          rec.fetch_errors.push(url.replace(base, '') + ' -> HTTP ' + rr.statusCode);
          continue;
        }
        pages.push({ url, text: htmlToText(String(rr.body || '')) });
      } catch (e) {
        rec.fetch_errors.push(url.replace(base, '') + ' -> ' + (e.message || String(e)).slice(0, 120));
      }
    }
  }

  // The prompt, inside a hard character budget (Master Ref Section 3: num_ctx 16384, never the native window).
  const parts = [
    'COMPANY: ' + (rec.company_name || '(unknown)'),
    'DOMAIN: ' + rec.domain,
    'COUNTRY: ' + (rec.country || '(unknown)'),
    '',
    '--- WEBSITE TEXT ---',
  ];
  let total = 0;
  for (const p of pages) {
    let chunk = p.text.slice(0, MAX_PAGE_CHARS);
    if (total + chunk.length > MAX_TOTAL_CHARS) chunk = chunk.slice(0, MAX_TOTAL_CHARS - total);
    if (!chunk) break;
    total += chunk.length;
    rec.pages.push({ url: p.url, text: chunk });
    parts.push('\n[' + p.url + ']\n' + chunk);
  }
  rec.pages_fetched = pages.length;
  rec.prompt_chars = total;
  rec.prompt = parts.join('\n');
  rec.system_prompt = SYSTEM_PROMPT;
  rec.text_too_thin = rec.fetch_ok && total < 200;
  return rec;
}

return (await mapLimit($input.all(), CONCURRENCY, processLead)).map((rec) => ({ json: rec }));
