// Prepare CSV -- n8n Code node (Run Once for All Items), after Parse CSV.
//
// Shipped as code_b2b_ingest_lib.js followed by this body. The tenant's settings below are substituted by
// n8n/b2b/build_workflow.py from tenants/<id>/tenant.json and Master Ref Section 12 -- never from the
// environment (docs/tenancy.md rule T7).
//
// One item out, whatever the file holds: the fingerprint of the valid rows, every row staged with its
// verdict, and `usable` (at least one valid row). Check Ingest Log and New File? each then run once.

const CFG = {
  source: 'b2b-csv',
  fileName: __FILE_NAME__,
  dry: __DRY__,
  clockCountries: __CLOCK_COUNTRIES__,
  icpCountries: __ICP_COUNTRIES__,
  defaultCountry: __DEFAULT_COUNTRY__,
  iso2: __ISO2__,
  excludedTlds: __EXCLUDED_TLDS__,
};

// Parse CSV has alwaysOutputData on, so a header-only file still reaches this node -- as one empty item,
// which is not a row.
const records = $input.all().map(function (it) { return it.json || {}; })
  .filter(function (r) { return Object.keys(r).length > 0; });
return [{ json: prepareCsv(records, CFG) }];
