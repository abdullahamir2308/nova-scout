// Prepare Places -- n8n Code node (Run Once for All Items), after Read Places File.
//
// Shipped as code_b2b_ingest_lib.js followed by this body; the tenant's Overture categories and locations
// (tenant.json lead_sources) and the country tables are substituted by n8n/b2b/build_workflow.py. The file
// is overture_harvest.py's JSON array, read here from the binary the file node produced.

const CFG = {
  source: 'b2b-overture',
  fileName: __FILE_NAME__,
  categories: __CATEGORIES__,
  locations: __LOCATIONS__,
  clockCountries: __CLOCK_COUNTRIES__,
  icpCountries: __ICP_COUNTRIES__,
  iso2: __ISO2__,
  excludedTlds: __EXCLUDED_TLDS__,
};

let places = [];
let parseError = null;
try {
  // getBinaryDataBuffer, not binary.data: with n8n's filesystem binary mode that field is a reference.
  const text = (await this.helpers.getBinaryDataBuffer(0, 'data')).toString('utf8');
  places = JSON.parse(text.replace(/^﻿/, ''));
  if (!Array.isArray(places)) throw new Error('the file is not a JSON array of places');
} catch (e) {
  parseError = String(e && e.message || e).slice(0, 300);
  places = [];
}
const out = preparePlaces(places, CFG);
if (parseError) out.refusal = CFG.fileName + ': not readable as a JSON array (' + parseError + ')';
return [{ json: out }];
