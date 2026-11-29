// Normalise Extraction (b2b) -- n8n Code node (Run Once for Each Item), after Ollama Extract.
//
// The model proposes, code decides. Ollama's grammar makes the answer valid JSON; it does not make it TRUE,
// so the two things a b2b email may print from the website are checked here against the fetched pages:
//   * fact_quote -- kept only when it occurs in a page's text word for word (case, whitespace, quote marks
//     and dashes folded), 3 to 15 words, with no URL, address or quotation mark in it. The page it was found
//     on is recorded as its source URL: the model never names the page (Master Ref Section 3 practice --
//     never ask the model to copy an identifier; match it in code).
//   * city -- kept as city_checked only when it occurs on a page as a whole word.
// Anything else the model said (category, summary, founder) is stored for Scoring and the operator, and is
// never printed in an email (n8n/b2b/code_b2b_template.js reads only `fact` and `city_checked`).
//
// No answer at all (Ollama down, timeout) -> write:false: the lead is dropped by the next node and stays
// 'ingested' for the next run. An answer that does not parse -> advances with a marker, so one bad lead
// cannot block the queue (the clinical Normalise's rule).

const MODEL = __OLLAMA_MODEL__;
const FACT_MIN_WORDS = 3;
const FACT_MAX_WORDS = 15;

function str(v) {
  return v === null || v === undefined ? '' : String(v).replace(/\s+/g, ' ').trim();
}

// Folded for matching only: lower case, accents off, quotes and dashes unified, whitespace collapsed --
// with, for every folded character, the index of the original character it came from.
function foldWithMap(v) {
  const src = String(v === null || v === undefined ? '' : v);
  let s = '';
  const map = [];
  let lastSpace = true;
  for (let i = 0; i < src.length; i++) {
    let c = src[i];
    if (/\s/.test(c)) {
      if (!lastSpace) { s += ' '; map.push(i); }
      lastSpace = true;
      continue;
    }
    lastSpace = false;
    c = c.normalize('NFD').replace(/[̀-ͯ]/g, '')
      .replace(/[‘’‚‛′]/g, "'").replace(/[“”„″]/g, '"')
      .replace(/[‐-―−]/g, '-').toLowerCase();
    for (let k = 0; k < c.length; k++) { s += c[k]; map.push(i); }
  }
  if (s.endsWith(' ')) { s = s.slice(0, -1); map.pop(); }
  return { s: s, map: map };
}

function foldText(v) {
  return foldWithMap(v).s;
}

// { text, source_url } or { rejected: why }. The text is the PAGE's own words (its casing, its
// punctuation), cut out of the page where the model's quote was found -- not the model's copy of them.
function checkFact(quote, pages) {
  const q = str(quote).replace(/^["'\s]+|["'\s.,;:]+$/g, '');
  if (!q) return { rejected: 'none' };
  const words = q.split(' ').filter(Boolean).length;
  if (words < FACT_MIN_WORDS || words > FACT_MAX_WORDS) return { rejected: 'length:' + words + '-words' };
  if (/["{}<>]|https?:\/\/|www\.|@/i.test(q)) return { rejected: 'carries a quote mark, URL or address' };
  const fq = foldText(q);
  for (const p of pages || []) {
    const f = foldWithMap(p.text);
    const at = f.s.indexOf(fq);
    if (at === -1) continue;
    const text = str(String(p.text).slice(f.map[at], f.map[at + fq.length - 1] + 1));
    if (/["{}<>]/.test(text)) return { rejected: 'carries a quote mark' };
    return { text: text, source_url: p.url };
  }
  return { rejected: 'not on any fetched page' };
}

function checkCity(city, pages) {
  const c = str(city);
  if (!c || c.length > 60 || /[0-9@<>{}]/.test(c)) return null;
  const re = new RegExp('(^|[^a-z0-9])' + foldText(c).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '($|[^a-z0-9])');
  return (pages || []).some(function (p) { return re.test(foldText(p.text)); }) ? c : null;
}

function nullable(v, max) {
  const s = str(v);
  return s && s.length <= max ? s : null;
}

function normalise(src, resp) {
  const rawText = resp && typeof resp.response === 'string' ? resp.response : null;
  if (rawText === null) {
    return { write: false, lead_id: src.lead_id, drop_reason: 'ollama did not answer: ' + JSON.stringify(resp && resp.error ? resp.error : resp).slice(0, 200) };
  }
  let parsed = null;
  let parseError = null;
  try {
    parsed = JSON.parse(rawText);
  } catch (e) {
    const m = rawText.match(/\{[\s\S]*\}/);
    try { parsed = m ? JSON.parse(m[0]) : null; } catch (e2) { parsed = null; }
    if (!parsed) parseError = 'unparseable extraction: ' + rawText.slice(0, 200);
  }
  const x = parsed && typeof parsed === 'object' ? parsed : {};
  const fact = parseError ? { rejected: 'no extraction' } : checkFact(x.fact_quote, src.pages);
  const emp = Number.isInteger(x.employee_estimate) && x.employee_estimate > 0 ? x.employee_estimate : null;
  const summary = nullable(x.summary, 400) || (parseError ? 'EXTRACTION FAILED: ' + parseError : '');
  return {
    write: true,
    lead_id: src.lead_id,
    payload: {
      lead_id: src.lead_id,
      therapeutic_areas: [],
      phases: [],
      founder_name: nullable(x.founder_name, 120),
      founder_linkedin: null,
      employee_estimate: emp,
      has_chatbot: false,
      chatbot_vendor: null,
      site_quality_notes: summary,
      raw_extraction: {
        market: 'b2b',
        enrichment_status: parseError ? 'parse_failed' : 'ok',
        domain: src.domain,
        company_name: nullable(x.company_name, 120),
        city: nullable(x.city, 80),
        city_checked: parseError ? null : checkCity(x.city, src.pages),
        category_model: nullable(x.category, 60),
        summary: summary,
        founder_title: nullable(x.founder_title, 120),
        fact: fact.text ? { text: fact.text, source_url: fact.source_url, checked: true } : null,
        fact_proposed: nullable(x.fact_quote, 300),
        fact_rejected: fact.text ? null : fact.rejected,
        // What Scoring judges the ICP fit from: the start of what the model read.
        excerpt: (src.pages || []).map(function (p) { return p.text; }).join('\n').slice(0, 2000),
        site_functional: true,
        fetch: {
          ok: src.fetch_ok,
          reached_via: src.reached_via,
          pages_fetched: src.pages_fetched,
          pages: (src.pages || []).map(function (p) { return p.url; }),
          discovered: src.discovered,
          errors: src.fetch_errors,
          prompt_chars: src.prompt_chars,
        },
        model: MODEL,
        parse_error: parseError,
        extracted_at: new Date().toISOString(),
      },
    },
  };
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------

return { json: normalise($('Fetch Site Pages').item.json, $input.item.json) };
