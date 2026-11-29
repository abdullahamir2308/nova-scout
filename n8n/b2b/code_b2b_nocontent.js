// Record No Content (b2b) -- n8n Code node (Run Once for Each Item).
// A lead whose site would not load, or which returned a JS shell with no readable text, still leaves the
// 'ingested' queue (Master Ref build rule 4), carrying an explicit marker Scoring reads: unreachable is
// disqualified ("no functioning website"); no readable text cannot be judged against the ICP, so it is
// scored 'unclear' and never contacted. Same shape as n8n/enrichment/code_nocontent.js.

const src = $input.item.json;
const reason = src.fetch_ok
  ? 'SITE RETURNED NO READABLE TEXT (likely JavaScript-rendered): ' + src.prompt_chars + ' chars extracted'
  : 'SITE UNREACHABLE: ' + (src.fetch_errors || []).join('; ').slice(0, 300);

return {
  json: {
    write: true,
    lead_id: src.lead_id,
    payload: {
      lead_id: src.lead_id,
      therapeutic_areas: [],
      phases: [],
      founder_name: null,
      founder_linkedin: null,
      employee_estimate: null,
      has_chatbot: false,
      chatbot_vendor: null,
      site_quality_notes: reason,
      raw_extraction: {
        market: 'b2b',
        enrichment_status: src.fetch_ok ? 'no_readable_text' : 'unreachable',
        domain: src.domain,
        city_checked: null,
        fact: null,
        site_functional: false,
        fetch: {
          ok: src.fetch_ok,
          reached_via: src.reached_via,
          pages_fetched: src.pages_fetched,
          errors: src.fetch_errors,
          prompt_chars: src.prompt_chars,
        },
        model: null,
        extracted_at: new Date().toISOString(),
      },
    },
  },
};
