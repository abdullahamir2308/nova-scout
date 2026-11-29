# General B2B sourcing and templates (W6 of `docs/CLOUD_PLAN.md`)

For a tenant with `market: b2b` (`docs/tenancy.md` section 5) this directory builds the workflows that are
not clinical, and seeds what they read. Tenant `amitrix` (market clinical) is untouched: run with no
`SCOUT_TENANT`, `build_workflow.py` prints that it has nothing to build and writes nothing.

| Workflow | id | What |
|---|---|---|
| Ingestion - Client CSV | `ingestCsv01` | the client's target-account CSV(s) -> `leads` (`source = b2b-csv`) |
| Ingestion - Overture Places | `ingestOverture01` | Overture Maps places by category + location -> `leads` (`source = b2b-overture`) |
| Enrichment | `enrichment01` | generic facts from the website, the tenant's ICP in the prompt |
| Scoring | `scoring0001` | the model decides fit against `icp.description`; a lead that does not fit is disqualified |
| Drafting | `drafting0001` | the b2b first touch below; no model |

Same ids as the clinical ones, so Contact Lookup, Send and the rest are shared (`docs/tenancy.md` 8b).
Follow-ups come from the sendtrack build with the baked `code_b2b_template.js` (see "For W7").

```powershell
$env:SCOUT_TENANT = "dryacme"; $env:SCOUT_SITE = "sim"            # any b2b tenant + a site it may run on
python n8n/b2b/build_workflow.py        # -> build/<site>/<id>/workflows/*.json (or $env:SCOUT_BUILD_OUT)
python n8n/b2b/seed_tenant.py --tenant dryacme --sql               # the SQL that configures its database
```

The build also writes, next to the workflows directory, `code_b2b_template.baked.js` (the template with
this tenant's sender and opt-out line) and `lead_files.json` (the files W1 mounts).

## Rules that hold everywhere

- **T7.** Nothing here reads a `NOVASCOUT_*` variable or the root `.env`: the tenant's `tenant.json` only.
  `test_b2b_build.py` builds a `dry` tenant with the real `NOVASCOUT_*` exported and proves none leaks.
- **Ollama exactly as the clinical calls** (Master Ref Section 3): the model, `num_ctx` and `keep_alive` are
  read from `n8n/enrichment` and `n8n/scoring`'s builders (which must agree); `/api/generate`, `think: false`,
  `format` = an explicit schema, `presence_penalty: 0`, `temperature: 0.1`, batchSize 1. The URL is the site
  config's `ollama_base_url` + `/api/generate`.
- **Never ask the model to copy an identifier.** The model quotes a fact; code finds it on a fetched page and
  records that page as the source URL. The model never names a page, a URL or an id.
- **The GPU gate** (W4): every b2b Ollama call is routed through `gpu_gate_hook()` in `build_workflow.py`
  (marked `W4 GPU GATE HOOK`), which today changes nothing. W7 splices `n8n/gpu_gate/gate.py` in there.

## 1. Lead sources

### CSV (`lead_sources: [{type: "csv", path: "accounts.csv"}]`)

The path is relative to the tenant directory, must stay inside it and end in `.csv`. Columns (header names
are matched loosely, case and punctuation ignored): **company** (`company`, `company_name`, `account`, ...),
**domain** (`domain`, `website`, `url`, ...), and optional `contact_name`, `contact_email`, `contact_title`,
`country`, `city`, `category`. Every row is judged and the verdict kept in `b2b_staging` (migration 050):

| Refused as | When |
|---|---|
| `no-domain` / `bad-domain` / `ip-address` / `reserved-domain` | the website does not normalise to a public host (`https://WWW.Acme.de/x?y` -> `acme.de`) |
| `webmail-domain` / `shared-or-social-domain` | gmail.com, outlook.com, ...; linkedin.com, wixsite.com, ... (never a company's own domain) |
| `excluded-jurisdiction-domain` | an excluded country's ccTLD (Master Ref Section 12; `scraper/geography.py`) |
| `no-company-name` | |
| `unknown-country` / `no-country` / `country-not-in-icp` | a country must have a Send clock (Section 12 or `extra_clocks`) and be in `icp.countries`; an empty country takes the ICP's only country when it has one |
| `duplicate-domain (row N)` | the first row for a domain wins |
| `blocklisted`, `domain is already a lead from another source` | decided in the ingest statement |

A contact is written (`contacts`, `verified = true`: the client vouches for its own list) only when its
address is on the account's own domain and is not a no-reply / careers / billing-type mailbox; otherwise
the account is still ingested and Contact Lookup looks for one. A dry tenant's addresses become
`<local>@<domain-with-dashes>.dryrun.invalid` before anything is written. **A file with no valid row is
refused**: the execution stops with the reasons (`Refuse File`) and nothing is written or recorded.

Like Workflow 1, the file's fingerprint (FNV-1a/64 of exactly the columns the ingest writes, sorted, plus
the row count) is the queue: a tick works only when the file changed. One statement writes the leads (never
`status` on an existing one; never a lead from another source), `b2b_lead_sources`, the contacts, every row's
verdict and the `b2b_ingest_log` row. Delete that row to force a re-ingest.

### Overture (`lead_sources: [{type: "overture", categories: [...], locations: [...]}]`)

The sites harvest's shape (`n8n/sites/open_sources`): a host-side script reads Overture's places theme with
DuckDB and writes JSON; the workflow ingests that JSON.

```powershell
pip install duckdb
python n8n/b2b/overture_harvest.py --tenant dryacme --release 2026-11-19.0     # -> tenants/dryacme/overture_places.json
python n8n/b2b/overture_harvest.py --tenant dryacme --print-sql                # the query, nothing downloaded
```

`categories` are Overture `taxonomy.primary` values (e.g. `logistics_service`); `locations` are
`"Country"` or `"City, Country"` in Section 12's spelling. Only places with a website, operating status
`open`, the asked category and location are kept; e-mails and phones are never carried (no contact ever
comes from a directory). Each row keeps its sources' licences (`b2b_lead_sources.overture_licences`;
attribution: Overture Maps Foundation, CDLA Permissive 2.0 / Apache 2.0 / CC0 per provider). The ingest
workflow re-applies the same filters, so a stale or hand-edited file cannot bring in what was not asked for.

## 2. Enrichment and scoring

Enrichment fetches the homepage and up to four about / services / contact pages and asks for `company_name`,
`city`, `category`, `summary`, `fact_quote`, `employee_estimate`, `founder_name`, `founder_title`, with the
ICP in the system prompt. Normalise keeps `fact_quote` only when it occurs on a fetched page word for word
(case, whitespace, quotes and dashes folded), 3-15 words, no quote mark, URL or address -- and then prints the
**page's own words**, with that page as `fact.source_url`. The city is kept as `city_checked` only when it
appears on a page. Nothing else the model said is ever printed in an email.

Scoring: blocklisted, unreachable or outside `icp.countries` -> disqualified, no model. No readable text ->
`unclear` (45), no model. Otherwise the model answers `fit` (`fits` | `does_not_fit` | `unclear`, a closed
enum) and a reason: `fits` = 75, `unclear` = 45 (below the contact gate of 50, so never contacted),
`does_not_fit` = **disqualified**. No answer -> the lead stays `enriched`. A fitting lead that already has a
verified contact (from the client's CSV) goes straight to `contact_found`.

## 3. The template

Facts: the company (cleaned of legal forms, ALL-CAPS fixed -- the clinical cleaner), the city and category
the **source** states (`b2b_lead_sources`) or a city checked on the site, and the one checked website fact.
The offer: **only claims from the tenant's library** (`b2b_claims`, migration 051; seeded from the tenant's
`claims.json`), printed verbatim -- one `description` and one `ask` required, a `benefit`, `proof` and `link`
optional, at most one of each. Without a confirmed description and ask no draft is written.

**b2b template wording -- LOCKED (proposed by W6 2026-11-28; the operator approves wording before a client goes live)**

```text
SUBJECT: A question for {company}
GREETING_NAMED: Hi {first_name},
GREETING_UNNAMED: Hi there,
INTRO_LINE: I'm {sender_name}, {sender_title}.
FACT_LINE_SITE: I noticed {company}'s website mentions "{fact}".
FACT_LINE_CATEGORY_CITY: I came across {company} while looking at {category} businesses in {city}.
FACT_LINE_CITY: I came across {company} while looking at businesses in {city}.
FACT_LINE_CATEGORY: I came across {company} while looking at {category} businesses.
FACT_LINE_COMPANY: I came across {company} while looking at businesses like yours.
SIGN_OFF_LINE: Best,
FOLLOW_UP_1_LINE: Just bringing this back to the top of your inbox in case it got buried. If it would be useful for {company}, I'm happy to share more details or answer any questions.
FOLLOW_UP_2_LINE: I'll keep this short and won't follow up again after this. If it's ever relevant for {company}, just reply to this email and I'll send over the details.
QUOTE_HEADER: On {date}, {sender_name} wrote:
```

A first touch, in order: greeting; intro; the fact line (the first fact the lead has: `site`, then
`category_city`, `city`, `category`, `company`); description [+ benefit]; [proof]; [link]; ask; `Best,`, the
sender's name and title; a blank line; the opt-out line. A follow-up: greeting; its line; the sign-off; the
first email quoted (without its own opt-out line); the opt-out line. Variants `template/b2b/<fact>/<addressing>`
and `follow-up-<n>/template/b2b`; the gate and its holds are the clinical ones (Section 9, Workflow 5).

**The build refuses** (`b2b_build.check_template`, run by every build and proven by
`test_b2b_template_mutations.py`): wording that differs from the block above; a template line saying
"we" / "our" / "us" or carrying a URL; any rendered sentence that is neither a locked line nor a library claim
(an invented claim); a second URL; HTML or a tracking parameter; a placeholder left; the sign-off missing or
not the tenant's; the opt-out line missing, not last, not after one blank line, or twice; a model or network
call; a changed function signature. The same checks run in the node before anything is written.

**On the table** (migration 052): the niche row `accounts` (a niche code allows no digit) is switched on per
tenant by `b2b_configure()` with the tenant's sender and opt-out line; until then no b2b draft approves
itself. Its trigger `drafts_b2b_rules_trg` runs after `drafts_approval_rules_trg` and can only turn an
automatic approval into a hold (`db-guard: b2b: ...`): the opt-out line last and once, at most one URL, and
every claim code in `drafts.claim_check` an active, confirmed library line found verbatim in the text (a first
touch needs a description and an ask).

## 4. Seeding a tenant's database

```powershell
python n8n/b2b/seed_tenant.py --tenant dryacme --sql                         # print it
python n8n/b2b/seed_tenant.py --tenant dryacme --container w6t-postgres --db db_dryacme --user w6t   # apply
```

It calls `b2b_configure()` (sender, title, opt-out text, the template wording, `approval.auto_approve_email`)
and upserts the claims from the tenant's `claims` file:

```json
{"claims": [
  {"code": "D1", "slot": "description", "body": "Acme builds booking software for independent warehouses.", "confirmed": true},
  {"code": "A1", "slot": "ask", "body": "Would a short call next week be useful?", "confirmed": true}
]}
```

A claim missing from the file is set `active = false` (never deleted). It refuses the live containers.

## Tests

```powershell
python run_tests.py -k b2b
```

| Suite | What |
|---|---|
| `test_b2b_units.js` | ingest validation (domains, countries, contacts, dedup, refusal, fingerprint), the fact check, scoring, the template; the copied helpers still match the clinical files byte for byte |
| `test_b2b_build.py` | builds `dry` tenants from a temp `SCOUT_TENANTS_DIR`; T7 (no `NOVASCOUT_*` value in the output); clinical output unchanged; Ollama settings equal the clinical ones; refusals |
| `test_b2b_template_mutations.py` | breaks the template (an invented claim, a second URL, the opt-out line dropped or moved, the wording, the sign-off, ...) and the build must fail every time |
| `test_overture_harvest.py` | the harvest's query and flattening on a fixture (no Overture download) |
| `test_b2b_sql.py` | migrations 050-052 on a scratch copy of the schema: claim CHECKs, the b2b approval rule, `lead_company_type()`, re-runnability |

End to end (not part of `run_tests.py`; starts and removes its own containers, prefix `w6t`, ports
127.0.0.1:26432 / 26678, pinned images, a stub instead of the model and the websites):

```powershell
python n8n/b2b/e2e/e2e_b2b.py            # CSV -> ingested -> enriched -> scored (one fits, one dropped) -> drafted
python n8n/b2b/e2e/e2e_b2b.py --keep     # leave the sandbox up afterwards
python n8n/b2b/e2e/e2e_b2b.py --down     # remove it (containers and volumes of project w6t only)
```

It builds `drywsix` with the shell's real `NOVASCOUT_*` exported, applies `postgres/migrations/*.sql` in
order to `db_drywsix`, seeds it, imports the credential and the five workflows, and runs each with
`n8n execute` (nothing is published): the CSV's seven rows give two leads and five refusals; FitCo's quoted
fact survives the check and NoFit's invented one does not; the model (the stub) says FitCo fits (75 ->
`contact_found`, its CSV contact is verified) and NoFit does not (`disqualified`); one draft is written and
approves itself, the opt-out line its last line, its claims D1/B1/A1 from the library and P9 (unconfirmed)
nowhere. Then the Overture fixture is ingested (2 of 8 places kept) and a second CSV run is a no-op. T7 is
checked on the build output, every row the run wrote and the workflows n8n holds.

## For W7 (integration)

- **Mount the lead files** read-only into the tenant's n8n at `/home/node/.n8n-files/scout-leads/<file>`
  (inside n8n 2.x's default `N8N_RESTRICT_FILE_ACCESS_TO`); the list is `build/<site>/<id>/lead_files.json`.
  Mount files one by one, never the tenant directory (it holds `secrets.env`).
- **Follow-ups**: for a b2b tenant the sendtrack build must embed `build/<site>/<id>/code_b2b_template.baked.js`
  (or `b2b_build.baked_template(ctx)`) in place of drafting's `code_template.js`; the raw file has build
  placeholders and the sendtrack loader rightly refuses it. Its Find Due Follow-Ups query and
  `code_followup.js` only follow up CROs today (`company_type = 'CRO'`); for b2b the test is
  `lead_niche(...) = 'accounts'`. The clinical `template_spec` checks against Master Ref Section 9 do not
  apply to the b2b wording (it is locked in this README).
- **Seed** with `seed_tenant.py` after migrations (W2's `postgres/migrate.py`), and on every tenant.json /
  claims.json change.
- **GPU gate**: `gpu_gate_hook()` in `build_workflow.py`.
