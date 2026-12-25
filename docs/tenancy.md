# Tenancy contract (W0)

Status: **frozen 2026-11-28** for workstreams W1–W6 of `docs/CLOUD_PLAN.md`. A workstream that needs to change
anything in this file stops and reports the change instead of making it. W7 (integration) may amend it, with a
dated note at the bottom.

Read `docs/CLOUD_PLAN.md` first. This file does not repeat its decisions (D1–D9); it fixes the names, files and
interfaces the workstreams build against so their work fits together at merge.

---

## 1. Survey: what assumes one sender, one mailbox, one market, one database

Read from the repo at `43e1682` (2026-11-28). Every item here is an input to W2–W6.

### 1a. One sender (identity baked at build time)

| Where | What | Today |
|---|---|---|
| `n8n/drafting/build_workflow.py` `_BUILD_SETTINGS` | `NOVASCOUT_SENDER_NAME`, `_TITLE` baked into the templates' sign-off; build refuses a template signed by anyone else | environment first, then `.env` |
| `n8n/sendtrack/build_workflow.py` `_BUILD_SETTINGS` | `NOVASCOUT_SENDER_NAME`, `_TITLE`, `_PHONE`, `NOVASCOUT_MAILBOX_ADDRESS` → `SIGNATURE`, `SENDER_IDENTITY`, `FROM_HEADER`, `OWN_DOMAIN` (warm-up "external" test) | environment first, then `.env` |
| `n8n/drafting/template_spec.py`, `code_template.js`, `niche_templates.js`, `code_site_template.js` | sign-off "Cheers!" / name / title checked against the sender | from the build |
| `n8n/sendtrack/code_decide.js` | Send refuses a body without `SENDER_IDENTITY` (substituted at build) | build |
| `n8n/sendtrack/smtp_send_server.py` | refuses any From but `NOVASCOUT_MAILBOX_ADDRESS`; From name `NOVASCOUT_SENDER_NAME` | container env |
| `niches` table (migration 025) | "the identity its emails sign with", per niche | DB |
| MasterRef §5 | names the one mailbox `abdullah@amitrixlabs.com` and the identity | doc |

**The ambient-environment trap.** Every shell on the operator's PC already exports the root `.env`
(`NOVASCOUT_SENDER_NAME`, `NOVASCOUT_MAILBOX_PASSWORD`, …). The builds read the environment *before* the file, so a
build for any tenant other than `amitrix` that still consults `NOVASCOUT_*` would silently sign as Abdullah Amir
from his mailbox. Rule T7 below forbids that.

### 1b. One mailbox

| Where | What |
|---|---|
| `docker-compose.yml` `imap-health`, `smtp-send` | one sidecar each, env `NOVASCOUT_MAILBOX_*`, `NOVASCOUT_IMAP_HOST`, `NOVASCOUT_SMTP_HOST/PORT` |
| `n8n/sendtrack/provision_credentials.py` | writes n8n credentials `novascoutSmtp01`, `novascoutImap01`, `novascoutPg01` from `.env` |
| `n8n/sendtrack/imap_preflight.py`, `imap_health_server.py`, `check_mail_dns.py`, `status_now.py`, `reconcile_sent_mirror.py` | one mailbox from env |
| Warm-up (MasterRef §5, `code_decide.js`) | warm-up week counted from the mailbox's first external send in the real Sent folder (sender-day 2026-09-15) |
| Workflows calling `http://imap-health:8765/check`, `http://smtp-send:8766/send` | one sidecar host name each |

### 1c. One market (clinical research)

| Where | What |
|---|---|
| MasterRef §9/§12, parsed by every `build_workflow.py` | therapeutic-area taxonomy, ICH GCP geographies + excluded jurisdictions, fit-score weights, disqualifiers ("not a CRO, site or SMO"), contact gate ≥ 40/50, company types `CRO/site/SMO/other/unclear` |
| `n8n/enrichment/build_workflow.py` | extraction schema and prompt are clinical (therapeutic areas, phases, company_type enum) |
| `n8n/scoring/*` | clinicaltrials.gov lookups, CRO weight table |
| `n8n/ingestion/`, `scraper/`, `.github/workflows/scrape-ichgcp.yml`, `n8n/sites/` (Overture + ctgov) | clinical lead sources |
| `n8n/drafting/code_template.js`, `code_site_template.js`, `niche_templates.js`, migration 025 `niches` (`cro`, `research_site`) | clinical wording |
| `claims_library` (migrations 010–013) | Nova Agent Kit claims for CROs |
| MasterRef §12 clock table | business-hours clocks only for countries in the ICH GCP list |

**General rules that are not clinical** and apply to every tenant unchanged: warm-up table (§5), message rules
(plain text, ≤ 1 URL, no tracking), opt-out keywords ("no", "unsubscribe", "remove", "stop"), follow-up delay and
maximum, business-hours window and weekend rule, Send brake, held sources, at-most-once claim, Sent-mirror guard.

### 1d. One database, one n8n, one host

| Where | What |
|---|---|
| `postgres/init/01-init-databases.sql` | creates `n8n` and `novascout` |
| 37 scripts | hard-code container names `nova-scout-postgres-1` / `nova-scout-n8n-1` and database `novascout`, user `novascout` |
| migration 033 | cluster-wide login role `nova_dashboard`, `GRANT CONNECT ON DATABASE <current>` — replaying it in a second database would give the same role access to both (cross-tenant leak) |
| migrations 008/014/019 | `settings.key` CHECK lists the allowed keys |
| `dashboard/web/server.py` | `DB_NAME = "novascout"`, `DB_USER = "nova_dashboard"`, one tenant |
| `n8n/enrichment`, `n8n/scoring` | Ollama at `http://host.docker.internal:11434` baked into the HTTP nodes |
| Workflow + credential ids (`send0001`, `novascoutPg01`, …) | fixed strings — **these stay**: each tenant has its own n8n instance (D3), so ids never collide |
| migrations are applied by hand; there is no `schema_migrations` table | |

---

## 2. Tenant ids

- `^[a-z][a-z0-9]{2,19}$`: lower-case ASCII letters and digits, 3–20 characters, starts with a letter.
  No `_` or `-`, so an id is safe unquoted in a Postgres identifier, a compose project name, a Docker network
  name, and upper-cased in an env var name.
- Reserved, never a tenant: `base`, `control`, `postgres`, `n8n`, `nocodb`, `caddy`, `dashboard`, `grafana`,
  `admin`, `operator`, `all`, `template`, `public`, `scout`, `site`.
- **`dry…` ids are dry-run tenants** (e.g. `drytest`, `dryacme`). For a `dry` tenant every tool must force the
  SMTP sink, rewrite contacts to `@dryrun.invalid`, and refuse a real mailbox password. A non-`dry` id must
  never be created by a test.
- `amitrix` is client zero: `kind: "operator"`. Every other real tenant is `kind: "client"`.

## 3. Files and directories

```
tenants/
  README.md                 how to add a tenant (W0; W2 extends)
  schema.json               JSON Schema for tenant.json (W0; frozen keys, see §5)
  tenant.py                 loader, the frozen Python API (§8)
  test_tenant.py            the loader's tests
  _template/
    tenant.json             a complete example, kind client, market b2b (committed)
    secrets.env.example     every secret key, no values (committed)
  amitrix/
    tenant.json             client zero (committed: everything in it is already public in MasterRef §5
                            and in the committed workflow JSON)
  <client>/                 NOT committed (public repository): .gitignore ignores tenants/* except
    tenant.json             _template and amitrix. The site holds them; switch scripts copy them.
    secrets.env
deploy/
  sites/pc.json, cloud.json, sim.json    site configs (§7)
  secrets/                  NOT committed: base.env (superuser, control DB, dashboard session key)
build/                      NOT committed: build/<site>/<tenant>/workflows/*.json
```

**The repository is public** (`abdullahamir2308/nova-scout`). Nothing about a client — name, mailbox, ICP,
claims, contacts, generated workflows — is ever committed. Tests use `dry…` tenants created in a temp dir or
under `tenants/dry…/` (ignored).

## 4. Secrets and env var naming

- One file per tenant: `tenants/<id>/secrets.env`, mode 600 on Linux, ignored by git. Keys are
  `TENANT_<ID>_<NAME>` with `<ID>` the upper-cased tenant id:

| Key | Use |
|---|---|
| `TENANT_<ID>_MAILBOX_PASSWORD` | Zoho app password (IMAP + SMTP) |
| `TENANT_<ID>_N8N_ENCRYPTION_KEY` | that tenant's n8n credential encryption key; set once, never regenerated |
| `TENANT_<ID>_N8N_OWNER_PASSWORD` | the n8n owner login (operator only) |
| `TENANT_<ID>_DB_OWNER_PASSWORD` | role `t_<id>_owner` |
| `TENANT_<ID>_DB_DASH_PASSWORD` | role `t_<id>_dash` (read-only, dashboard) |
| `TENANT_<ID>_OPERATOR_EMAIL` | notification / command address (§5) |
| `TENANT_<ID>_APOLLO_KEY` | optional |
| `TENANT_<ID>_ANTHROPIC_API_KEY` | optional: the Reply Assistant, and the model fallback (D8) when `model.source = api` |

- **Legacy mapping, tenant `amitrix` only.** While `tenants/amitrix/secrets.env` lacks a key, the loader reads
  the root `.env` names: `NOVASCOUT_MAILBOX_PASSWORD`, `N8N_ENCRYPTION_KEY` (must stay the same value: the
  existing n8n credentials are encrypted with it), `N8N_PASSWORD`, `N8N_EMAIL` (as `N8N_OWNER_EMAIL`, added at the W7 cutover: the restored n8n keeps the operator's own owner login), `NOVASCOUT_DASHBOARD_DB_PASSWORD`, `NOVASCOUT_OPERATOR_EMAIL`,
  `APOLLO_KEY`, `ANTHROPIC_API_KEY`. `DB_OWNER_PASSWORD` has no legacy value; it is generated at cutover.
- Base secrets: `deploy/secrets/base.env` — `SCOUT_PG_SUPERUSER` (default the legacy `POSTGRES_USER`,
  `novascout`), `SCOUT_PG_SUPERUSER_PASSWORD`, `SCOUT_CONTROL_DB_PASSWORD`, `SCOUT_DASHBOARD_SESSION_KEY`,
  `SCOUT_NOCODB_*`. On the PC, unset values fall back to the root `.env` (`POSTGRES_USER`, `POSTGRES_PASSWORD`).
- Secrets are read only by the loader's `secrets()` and by deploy scripts. A build never reads a secret
  (today's rule: the workflow JSON never holds a password).
- Generate secrets with Python `secrets.token_urlsafe(32)` (or the 5.1-safe RNG, see the PowerShell memory);
  no `$`, quotes, backslashes or spaces; at least 24 characters. Print a length, never a value.

## 5. Per-tenant settings (tenant.json)

`tenants/schema.json` is the authority for shape and defaults; this table is what each key means and where it
lives at run time. **Build** = baked into the tenant's workflow JSON (rebuild + re-import + publish to change).
**DB** = written into that tenant's database `settings` table by the sync script (W2 generalises
`n8n/sendtrack/sync_settings.py`), read by workflows at run time (no rebuild). **Deploy** = used by `deploy/`.

| Key | Meaning | Lives |
|---|---|---|
| `id`, `kind` (`operator`\|`client`), `display_name` | identity of the tenant | build, deploy |
| `slot` | integer ≥ 0, unique per site; picks ports (§7). `amitrix` = 0 | deploy |
| `sites` | where it may run: `["pc","cloud"]` for `amitrix`; `["cloud"]` for a client (clients never run on the PC, §4a); a `dry` tenant may list `"sim"`/`"pc"` | deploy |
| `market` | `clinical` (amitrix's CRO + research-site templates and sources) or `b2b` (W6's generic set) | build |
| `sender.name`, `sender.title`, `sender.phone` | the From name and sign-off; phone only in replies (MasterRef §5) | build |
| `mailbox.address` | the outreach mailbox (From; its domain decides "external" for the warm-up) | build + DB |
| `mailbox.zoho_region` + `imap_host`, `imap_port`, `smtp_host`, `smtp_port` | Zoho region `com`\|`eu`\|`in`\|`com.au`\|`jp`\|`ca`\|`sa`; explicit hosts override the region default | deploy (sidecars, n8n credentials) |
| `operator_email` | where notifications, the digest and alerts go; the only accepted sender of operator commands. **Not in tenant.json** (a private address in a public repo): read from secrets `TENANT_<ID>_OPERATOR_EMAIL` (`amitrix`: legacy `NOVASCOUT_OPERATOR_EMAIL`); `load()` exposes it as `operator_email` | DB (`settings.operator_email`, as today) |
| `opt_out.enabled`, `opt_out.text` | the opt-out line. Default text: `If this isn't relevant, reply 'no' and I won't email again.` `amitrix`: `enabled: false` (D9). **A `client` tenant must have `enabled: true`** — the schema refuses `false` for `kind: client` (outcome 5: every client email carries it) | build (templates) + DB (Send's guard reads it) |
| `icp.description` | plain-language ICP; enrichment and scoring prompts read it (W6) | build |
| `icp.countries` | country names as the MasterRef §12 clock table spells them; each must have a clock there or in `business_hours.extra_clocks`. `["*"]` = every country in the clock table (`amitrix`, as today) | build |
| `claims` | path (relative to the tenant dir) of the claims library seed; claims are loaded into that tenant's `claims_library`. Only claims from it may appear in an email | DB |
| `lead_sources` | list of `{type: "csv", path}` \| `{type: "overture", categories[], locations[]}` \| `{type: "ichgcp"}` \| `{type: "sites"}`; `amitrix`: `ichgcp`, `sites` | build |
| `sending.daily_cap` | hard ceiling after warm-up (today 50) — never above MasterRef §5's week-5 ceiling | DB |
| `sending.warmup_start` | `null` = starts at the mailbox's first external send (a new client mailbox starts at week 1); a date pins it (`amitrix`: `2026-09-15`) | DB |
| `business_hours` | `{start: "09:00", end: "17:00", weekend_sending: bool, extra_clocks: [{country, utc_offset, weekend}]}`; `amitrix` = today's (MasterRef §12, weekend sending on) | build |
| `approval` | `{auto_approve_email: bool, require_human_for: [...]}`; `amitrix`: `auto_approve_email: true` | DB (`settings.auto_approve_email`, as today) |
| `model` | `{source: "local"\|"api", api_model: "<id>"}`; default `local` (D8); `api` needs `TENANT_<ID>_ANTHROPIC_API_KEY` | DB |
| `gpu_gate` | `{backlog_threshold: 200, backlog_max_age_days: 3, probe_timeout_s: 3}` (§5 of the plan) | DB |
| `workflows.published` | the workflow ids published when this tenant's site is **active**. `amitrix`: the 14 live on 2026-11-28 (all but `trialsites0001`, which the operator paused) | deploy |
| `dashboard.niches` | optional niche filter labels on the dashboard | build |

**DB-side naming.** The sync writes these keys into `settings` (W2 widens the key CHECK):
`operator_email`, `auto_approve_email`, `site_lookup_monthly_cap_usd` (existing), and new
`tenant_id`, `tenant_kind`, `mailbox_address`, `opt_out_enabled`, `opt_out_text`, `daily_cap`, `warmup_start`,
`model_source`, `gpu_backlog_threshold`, `gpu_backlog_max_age_days`, `gpu_probe_timeout_s`, `site_state`.
`site_state` is written by `deploy/` only (§6).

## 6. Sites and the active-site lock

- Sites: `pc` (operator's Windows PC, Docker Desktop), `cloud` (the VPS), `sim` (a second stack on the PC that
  stands in for `cloud` in W7's switching test; separate compose projects, ports, volumes, dry-run data, SMTP sink).
- Exactly one site is `active`, the others `standby`. The lock lives in the **control database**
  `scout_control` of each site, table `site_lock` (one row):
  `site text PRIMARY KEY, state text CHECK (state IN ('active','standby','paused')), epoch bigint, peer text,
  changed_at timestamptz, changed_by text, note text`. `paused` = mid-switch: neither site sends.
- A switch increments `epoch` on both sites; a site whose epoch is behind its peer's is standby by definition.
- Belt and braces: `deploy/` also writes `settings.site_state` (`active`\|`standby`) into every tenant DB on the
  site. **Send, Follow-Ups (both), Send Reply, the Reply Assistant and the Daily Digest refuse to send unless
  `site_state = 'active'`; a missing row refuses** (fail closed). W3 adds the guard; W1 writes the value;
  W2's sync never writes it.
- **SENDING_SET** — unpublished on a standby site, always (hard rule, tested):
  `send0001`, `followup0001`, `followupSites01`, `mailwatch0001`, `reply0001`, `sendreply0001`, `digest0001`,
  `gpunudge01` (W4's "turn the PC on" nudge).
- **PIPELINE_SET** — also unpublished on a standby site, because a standby database is overwritten by the next
  switch (work done there is lost, and Contact Lookup spends Apollo credit):
  `ingestionIchgcp01`, `enrichment01`, `scoring0001`, `contacts0001`, `drafting0001`, `draftingSites01`,
  `trialsites0001`, and W6's `ingestCsv01`, `ingestOverture01`. `imaphealth0001` stays published on both (read-only check;
  its alerts go to the operator).
- On an active site exactly `tenant.workflows.published` is published.
- The PC on start: if `deploy/sites/cloud.json` says no cloud exists (`"exists": false`), the PC is active.
  Otherwise it asks the cloud's control DB over WireGuard; if the cloud is active **or unreachable**, the PC
  comes up standby and its dashboard says so.

## 7. Naming and ports

| Thing | Name |
|---|---|
| Compose project, shared services | `<prefix>-base` (`prefix` from the site config: `scout` on pc/cloud, `scoutsim` on sim) |
| Compose project, one tenant | `<prefix>-t-<id>` |
| Tenant data database | `db_<id>` |
| Tenant n8n database | `n8n_<id>` |
| Tenant owner role (n8n's Postgres credential, migrations) | `t_<id>_owner` — LOGIN, not superuser, owns `db_<id>` and `n8n_<id>` |
| Tenant dashboard role | `t_<id>_dash` — LOGIN, read-only, `metrics` views of `db_<id>` only, CONNECT on `db_<id>` only |
| Control database / its role | `scout_control` / `scout_control` (owner), `scout_dash_auth` (dashboard: read/write users + sessions only) |
| Docker network, shared | `<prefix>_base` (postgres, dashboard, nocodb, caddy) |
| Docker network, per tenant | `<prefix>_t_<id>` (that tenant's n8n, imap-health, smtp-send, and postgres attached) — a tenant's containers reach postgres and their own sidecars, never another tenant's |
| Sidecar hostnames inside a tenant network | `imap-health`, `smtp-send` (unchanged, so workflows keep `http://imap-health:8765`) |

Ports, all bound to `127.0.0.1` (the existing guard stays; only Caddy's 80/443 and WireGuard's UDP port are public,
cloud only):

| Service | pc | sim (= pc + 10000) | cloud |
|---|---|---|---|
| postgres | 5432 | 15432 | 127.0.0.1:5432 |
| dashboard | 3001 | 13001 | 127.0.0.1:3001 behind Caddy |
| nocodb | 8080 | 18080 | 127.0.0.1:8080 (WireGuard/SSH only) |
| grafana (operator-only, amitrix, optional) | 3000 | 13000 | not deployed |
| n8n of tenant with `slot` s | 5678 + s | 15678 + s | 127.0.0.1:5678 + s |
| SMTP sink (dry tenants) | 2525 | 12525 | — |

`amitrix` is slot 0, so its n8n stays on `127.0.0.1:5678` and the n8n MCP connection keeps working.

**Site config file** `deploy/sites/<site>.json` (W1 owns after W0; keys below are frozen):
`site`, `prefix`, `port_offset`, `public` (bool: Caddy + TLS), `domain` (`app.amitrixlabs.com` on cloud),
`ollama_base_url` (pc/sim: `http://host.docker.internal:11434`; cloud: `http://10.77.0.2:11434`),
`wireguard` (`{server_ip: "10.77.0.1", pc_ip: "10.77.0.2", port: 51820}`), `peer_site`, `exists` (cloud: false
until `cloud_up` runs), `smtp_sink` (sim: true).

## 8. Interfaces

### 8a. Python loader — `tenants/tenant.py` (stdlib only)

```python
load(tenant_id, site=None) -> dict      # validated tenant.json with schema defaults filled in;
                                        # adds "_dir"; site given -> also "_site" (the site config)
secrets(tenant_id) -> dict              # {"MAILBOX_PASSWORD": ..., ...} without the TENANT_<ID>_ prefix;
                                        # amitrix falls back to legacy root .env names (§4)
site_config(site) -> dict               # deploy/sites/<site>.json
list_tenants(site=None) -> [ids]        # every tenant dir with a tenant.json (optionally only those allowed on site)
validate_id(tenant_id) -> None          # raises ValueError
current() -> (tenant_id, site)          # from env SCOUT_TENANT (default "amitrix"), SCOUT_SITE (default "pc")
db_names(tenant_id) -> {"data": "db_<id>", "n8n": "n8n_<id>", "owner": "t_<id>_owner", "dash": "t_<id>_dash"}
ports(tenant, site_cfg) -> {"n8n": int}
SENDING_SET, PIPELINE_SET               # tuples of workflow ids (§6)
```

Tenant roots: `SCOUT_TENANTS_DIR` (default `<repo>/tenants`), site configs `SCOUT_SITES_DIR` (default
`<repo>/deploy/sites`). Tests point both at temp dirs.

### 8b. Builds

- Every `n8n/<stage>/build_workflow.py` keeps working with no arguments and, with no `SCOUT_TENANT`/`SCOUT_SITE`,
  produces **byte-identical** `n8n/workflows/*.json` to today's, except where the plan changes them (W4's gate,
  W3's site_state guard). That is the regression test.
- `python n8n/build_tenant.py --tenant <id> --site <site> [--out DIR]` (W2) builds one tenant's whole set into
  `build/<site>/<id>/workflows/` (default). Each stage build reads the tenant via `tenants.tenant.current()`
  and writes to `SCOUT_BUILD_OUT` when set (default: `n8n/workflows/`, as today). A build never writes
  `n8n/workflows/` for any tenant but `amitrix` on `pc`.
- **Which builder builds what.** `market: clinical` → today's stage builders. `market: b2b` → W6's
  `n8n/b2b/build_workflow.py` builds `ingestCsv01`, `ingestOverture01` and the b2b versions of `enrichment01`,
  `scoring0001`, `drafting0001` (same ids, so Send and the rest are shared); `contacts0001` and every
  `n8n/sendtrack` workflow come from their usual builders for both markets. `draftingSites01`,
  `followupSites01`, `ingestionIchgcp01`, `trialsites0001` are clinical only.
- **Follow-up wording by market.** The sendtrack build embeds drafting's `code_template.js` for follow-ups; for
  `b2b` it embeds `n8n/b2b/code_b2b_template.js`, which exports the same functions with the same signatures.
- **The GPU gate** (W4) is reusable: `n8n/gpu_gate/gate.py` returns the nodes and connections to put in front of
  an Ollama call; clinical enrichment and scoring use it (W4), b2b ones too (W6 leaves the hook, W7 wires it).
- **T7 — no ambient identity.** For a tenant other than `amitrix`, a build or script must not read any
  `NOVASCOUT_*` variable or the root `.env`. Only `amitrix` may fall back to them. A test proves it by building a
  `dry` tenant with the real `NOVASCOUT_*` exported and asserting none of their values appear in the output.
- Ollama URL comes from `site_config(site)["ollama_base_url"]`; for pc it is today's value.
- MasterRef stays the source for the general rules (§1c "general rules"); clinical constants are used only when
  `market == "clinical"`.

### 8c. Migrations

- Tenant DB migrations stay in `postgres/migrations/NNN_*.sql`, applied in order to each `db_<id>`.
  W2 adds a runner `postgres/migrate.py --tenant <id> [--site <site>]` with a `schema_migrations` table, psql
  variables `tenant_id`, `owner_role`, `dash_role`, and a fix for migration 033's cluster-wide `nova_dashboard`
  (no role may have CONNECT on two tenant DBs).
- Number ranges, reserved so parallel workstreams never collide:
  W2 `034–039`, W3 `040–044`, W4 `045–049`, W6 `050–054`. Unused numbers stay unused.
- Control DB migrations: `postgres/control/NNN_*.sql` — W1 `001–009` (`site_lock`, `tenants` registry),
  W5 `010–019` (`dashboard_users`, `dashboard_sessions`, `login_attempts`).

### 8d. Dashboard

- Each tenant DB exposes the same `metrics` views (migration 033). The dashboard connects to `db_<id>` as
  `t_<id>_dash` for a client session, never as a role that can read two tenants.
- Users live in `scout_control.dashboard_users`: `email`, `password_hash`, `tenant_id` (NULL = operator, may
  switch tenants), `disabled`. The tenant id used for a query comes from the server-side session, never from the
  request.

### 8e. The opt-out line

- When `opt_out.enabled`, the line `opt_out.text` is the **last line of the body**, after the signature, separated
  from it by one blank line: `body.rstrip() + "

" + text`. Exactly once. Nothing after it.
- Send's guard (W3): for a `client` tenant, or any tenant with `opt_out_enabled = 'true'` in `settings`, Send
  refuses a body whose last line is not exactly `settings.opt_out_text`. Templates add it (drafting: W3;
  b2b: W6, same rule); Send never adds it.
- Mailbox Watch strips the line from quoted text before looking for opt-out words, as it already does for the
  retired 2026-10-19 sentence — otherwise a quoted "reply 'no'" would blocklist every replier.

### 8f. Dry runs

- `dry…` tenants only. Contacts are rewritten to `@dryrun.invalid`; SMTP goes to the sink (`n8n/sendtrack/dryrun/
  smtp_sink.js` or the sim site's sink container); a real mailbox password is refused. Never `setdefault` a
  credential env var in a test: assign `""` before import and assert the module came up unreachable.

## 9. Rules for every workstream

1. Touch only your own paths. A change you need elsewhere goes in your report.
2. Never touch the live stack: compose project `nova-scout`, containers `nova-scout-*-1`, its volumes, the live
   n8n (no import, publish, update or execute against it), the live `novascout`/`n8n` databases (read-only
   queries only if you must). Never run `docker compose` in the repo root without `-p <your project>`.
3. Never send email to anyone. Never use the real mailbox password in a test.
4. Keep every existing test passing; add your own. Images pinned to exact version + digest. No port off
   `127.0.0.1` except Caddy 80/443 and WireGuard (cloud only).
5. No secret, client data or generated client workflow ever committed.

---

### Amendments

- **2026-11-30 (W7).** §4 base secrets also hold `SCOUT_DASH_AUTH_PASSWORD` (role `scout_dash_auth`, W5's control
  migration 010); the dashboard container gets it, `SCOUT_DASHBOARD_SESSION_KEY` and the tenants'
  `TENANT_<ID>_DB_DASH_PASSWORD` lines in one mounted file (`SCOUT_DASH_SECRETS_FILE`) and nothing else.
- **2026-11-30 (W7).** §8b: `build_tenant.py` also builds `gpu-nudge.json` (`gpunudge01`) for every tenant; every
  template lane (first touch and follow-up, CRO and research sites) bakes the tenant's opt-out line.
- **2026-11-30 (W7).** Migration numbers used: W2 034–035, W3 040, W4 045, W6 050–052; control 001–002 (W1),
  010 (W5). The rest of each range stays reserved.
