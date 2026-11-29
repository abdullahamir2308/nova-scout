// Evaluate Lead (b2b) -- n8n Code node (Run Once for Each Item), after Get Enriched Batch.
//
// Section 9 Workflow 3's order, kept: deterministic disqualifiers first (no tokens on what code answers --
// build rule 3), and only a lead that survives them reaches the GPU. What is b2b: the fit itself is decided
// against the TENANT's ICP (icp.description, substituted at build from tenant.json) by the model, and a lead
// that does not fit is disqualified -- dropped, as the clinical pipeline drops a lead that is not a CRO.
//
//   blocklisted                 -> disqualified
//   site unreachable            -> disqualified ("no functioning website")
//   country not in icp.countries-> disqualified (the ingest already refuses such rows; this is the second line)
//   no readable text            -> 'unclear', no model call: nothing to judge, so it is never contacted
//   otherwise                   -> the model decides: fits | does_not_fit | unclear  (code_b2b_score.js)

const ICP_DESCRIPTION = __ICP_DESCRIPTION__;
const ICP_COUNTRIES = __ICP_COUNTRIES__;
// Section 9 Workflow 3's contact gate (Workflow 3b: fit_score >= 50) decides who is contacted; these put a
// fitting lead above it and an unclear one below it (build_workflow.py asserts both).
const FIT_SCORES = { fits: 75, unclear: 45 };

const SYSTEM_PROMPT = [
  'You decide whether one company fits a salesperson\'s ideal customer profile, from facts taken from the company\'s own website.',
  'IDEAL CUSTOMER: ' + ICP_DESCRIPTION,
  '',
  'Rules:',
  '- fit: "fits" only when the facts show the company matches the ideal customer; "does_not_fit" when they show it does not (a different kind of business, the wrong size, the wrong market); "unclear" when the facts do not say enough either way.',
  '- Use only the facts given. Never use outside knowledge about the company.',
  '- reason: one short factual sentence saying why, naming the facts it rests on.',
].join('\n');

function str(v) {
  return v === null || v === undefined ? '' : String(v).replace(/\s+/g, ' ').trim();
}

function evaluate(lead) {
  const x = lead.raw_extraction || {};
  const base = { lead_id: lead.lead_id, has_verified_contact: lead.has_verified_contact === true };
  const dq = function (reason) {
    return Object.assign(base, {
      needs_model: false,
      payload: { lead_id: lead.lead_id, fit_score: 0, disqualified: true, disqualify_reason: reason,
        rationale: 'Disqualified before the ICP check: ' + reason },
    });
  };
  if (lead.blocklisted === true) return dq('blocklisted' + (lead.blocklist_reason ? ': ' + lead.blocklist_reason : ''));
  if (x.enrichment_status === 'unreachable') return dq('no functioning website');
  if (ICP_COUNTRIES.indexOf('*') === -1 && ICP_COUNTRIES.indexOf(str(lead.country)) === -1) {
    return dq('country ' + (str(lead.country) || '(none)') + ' is not in the ICP');
  }
  if (x.enrichment_status !== 'ok') {
    return Object.assign(base, {
      needs_model: false,
      payload: { lead_id: lead.lead_id, fit_score: FIT_SCORES.unclear, disqualified: false, disqualify_reason: null,
        rationale: 'unclear: the website gave no readable text to judge the ICP from (' + (x.enrichment_status || 'no record') + ').' },
    });
  }
  const facts = [
    'COMPANY: ' + (str(lead.company_name) || '(unknown)'),
    'COUNTRY: ' + (str(lead.country) || '(unknown)'),
    'CITY: ' + (str(lead.source_city) || str(x.city_checked) || '(unknown)'),
    'CATEGORY (source): ' + (str(lead.source_category) || '(none)'),
    'CATEGORY (website): ' + (str(x.category_model) || '(none)'),
    'WHAT IT DOES: ' + (str(x.summary) || '(unknown)'),
    'EMPLOYEES (stated): ' + (Number.isInteger(lead.employee_estimate) ? lead.employee_estimate : '(not stated)'),
    'FACT FROM ITS WEBSITE: ' + (x.fact && x.fact.text ? x.fact.text : '(none)'),
    '',
    '--- START OF ITS WEBSITE TEXT ---',
    str(x.excerpt).slice(0, 2000),
  ];
  return Object.assign(base, { needs_model: true, system_prompt: SYSTEM_PROMPT, prompt: facts.join('\n') });
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------

return { json: evaluate($input.item.json) };
