// Apply ICP Fit (b2b) -- n8n Code node (Run Once for Each Item), after Ollama Fit.
//
// The model's answer is a closed enum (fits | does_not_fit | unclear, grammar-enforced); code turns it into
// the score row. does_not_fit is disqualified: the lead is dropped, as today. No answer at all (Ollama down)
// -> write:false, so the next node drops it and it stays 'enriched' for the next run: unlike the clinical
// rationale, here the model's answer IS the decision, so there is nothing to fall back to.

const FIT_SCORES = { fits: 75, unclear: 45 };
const FITS = ['fits', 'does_not_fit', 'unclear'];

function str(v) {
  return v === null || v === undefined ? '' : String(v).replace(/\s+/g, ' ').trim();
}

function applyFit(ev, resp) {
  const rawText = resp && typeof resp.response === 'string' ? resp.response : null;
  if (rawText === null) {
    return { write: false, lead_id: ev.lead_id, drop_reason: 'ollama did not answer: ' + JSON.stringify(resp && resp.error ? resp.error : resp).slice(0, 200) };
  }
  let x = null;
  try { x = JSON.parse(rawText); } catch (e) { x = null; }
  const fit = x && FITS.indexOf(x.fit) !== -1 ? x.fit : 'unclear';
  const reason = str(x && x.reason).slice(0, 400) || (x ? '(no reason given)' : 'the answer did not parse');
  if (fit === 'does_not_fit') {
    return {
      write: true, lead_id: ev.lead_id, fit: fit,
      payload: { lead_id: ev.lead_id, fit_score: 0, disqualified: true,
        disqualify_reason: 'does not fit the ICP: ' + reason, rationale: 'does_not_fit: ' + reason },
    };
  }
  return {
    write: true, lead_id: ev.lead_id, fit: fit,
    payload: { lead_id: ev.lead_id, fit_score: FIT_SCORES[fit], disqualified: false, disqualify_reason: null,
      rationale: fit + ': ' + reason },
  };
}

// ---------------------------------------------------------------------------
// Node body
// ---------------------------------------------------------------------------

return { json: applyFit($('Evaluate Lead').item.json, $input.item.json) };
