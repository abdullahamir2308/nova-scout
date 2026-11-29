# Dashboard — is Nova Scout working?

Two read-only views on this PC, both from the same `metrics` views through the same role:

- **The page: http://127.0.0.1:3001** (v1.1) — the design in `design/reference.html` with live numbers,
  refreshing itself every minute. Niche selector: All niches, CRO, Research sites. No login.
- **Grafana: http://127.0.0.1:3000** (v1) — the detailed view, unchanged. Login: user `admin`, password
  `NOVASCOUT_GRAFANA_ADMIN_PASSWORD` in `.env`.

Decisions and definitions: Master Ref §9 "Dashboard"; the schema: §8, migrations `032` and `033`.

## Two modes: the PC page today, the multi-tenant dashboard (CLOUD_PLAN W5)

`web/server.py` runs in one of two modes, chosen by `SCOUT_DASHBOARD_MODE`:

| | legacy (unset) | `tenants` |
|---|---|---|
| Who runs it | the root `docker-compose.yml` `dashboard` service, as today, until the live pipeline moves onto the tenant stack (W7) | the base compose's `dashboard` service (W1), on the PC and on the cloud |
| Login | none (127.0.0.1 only; it refuses to start behind TLS or on a public name) | e-mail + password; sessions; the operator can switch tenants |
| Reads | `novascout` as `nova_dashboard` | `db_<id>` as `t_<id>_dash`, the tenant taken from the server-side session only |
| Users, sessions | — | `scout_control` (`dashboard_users`, `dashboard_sessions`, `login_attempts`; `postgres/control/010_dashboard_auth.sql`) as `scout_dash_auth` |

Everything below "Starting and stopping the page" describes legacy mode, unchanged. Tenants mode:

### Signing in

- `GET /login` is the sign-in page (`web/login.html`, built with the page from the same reference CSS). The
  page has three forms and no others: **sign in**, **sign out**, and for the operator the **tenant selector**.
  Nothing on it changes data or workflows.
- A client login (`dashboard_users.tenant_id = <id>`) sees only that tenant. The operator (`tenant_id NULL`)
  starts on the first tenant (alphabetical) and switches with the selector; each switch makes the next request
  connect as that tenant's own dash role.
- No parameter, path, header or cookie of a request names a tenant: `/api/data` takes `niche` and nothing else
  (any other parameter is a 400), the niche must be one the tenant's own `metrics.niche_list` lists, and the
  tenant comes from the session row (for a client: from its user row, whatever the session row says; a trigger
  in `010` also refuses a client session on another tenant).
- Passwords: scrypt (N=2^14, r=8, p=5, 16-byte salt per user), constant-time compare (`web/auth.py`). An unknown
  address costs the same hash as a wrong password, and every failure gets the same answer.
- Sessions: 32 random bytes in the cookie; the database stores only `HMAC-SHA256(SCOUT_DASHBOARD_SESSION_KEY,
  token)`. 12 hours at most, 2 hours idle. A new token on every sign-in; a cookie the browser already carried
  is ended first (no fixation). Changing `SCOUT_DASHBOARD_SESSION_KEY` signs everybody out.
- Rate limit, counted in `scout_control.login_attempts` (so it survives a restart): 5 failures for one address
  since its last success, or 20 from one client address, within 15 minutes → "wait", without checking the
  password at all. Rows older than 2 days are deleted.
- CSRF: the cookie is `SameSite=Strict`, and every POST must carry this page's own `Origin`
  (`Sec-Fetch-Site`, when sent, must be `same-origin`). Forms are small `application/x-www-form-urlencoded`.
- Standby: every answer carries this site's `scout_control.site_lock.state` (`SCOUT_SITE`); whenever it is not
  `active` (or cannot be read) the page shows **"This site is on standby — sending is paused here"**.

### PC and cloud

| | PC (`site=pc`, also `sim`) | cloud (`site=cloud`) |
|---|---|---|
| Reached as | `http://127.0.0.1:3001` (sim: add `127.0.0.1:13001` to `SCOUT_DASHBOARD_ALLOWED_HOSTS`) | `https://app.amitrixlabs.com` through Caddy (`deploy/caddy/sites/app.caddy`) |
| Cookie | `scout_session; Path=/; HttpOnly; SameSite=Strict` — **no `Secure`, no `__Host-` prefix**: a browser does not keep a Secure cookie set over plain http, and `__Host-` requires Secure. Acceptable because the page is only on 127.0.0.1 | `__Host-scout_session; Path=/; HttpOnly; SameSite=Strict; Secure` (`SCOUT_DASHBOARD_TLS=1`), plus HSTS |
| Origin a POST must carry | `http://127.0.0.1:3001` (or `localhost`) | `https://app.amitrixlabs.com` |
| Client address for the rate limit | the TCP peer | the last `X-Forwarded-For` entry (`SCOUT_DASHBOARD_TRUST_PROXY=1`), which Caddy sets itself |

The server refuses to start in tenants mode with a public host name and without `SCOUT_DASHBOARD_TLS=1`.

### The secret interface (for W1's base compose and deploy scripts)

Environment of the tenants-mode `dashboard` service (`build_dashboard.py` refuses anything else on a
`dashboard` service under `deploy/`):

| Variable | Meaning |
|---|---|
| `SCOUT_DASHBOARD_MODE` | `tenants` |
| `SCOUT_SITE` | `pc` \| `cloud` \| `sim` — the `site_lock` row read for the standby banner |
| `SCOUT_DASHBOARD_DB_HOST`, `SCOUT_DASHBOARD_DB_PORT` | the shared Postgres (default `postgres:5432`) |
| `SCOUT_DASHBOARD_ALLOWED_HOSTS` | extra `host[:port]` names, comma-separated (cloud: `app.amitrixlabs.com`) |
| `SCOUT_DASHBOARD_TLS` | `1` on the cloud (behind Caddy) |
| `SCOUT_DASHBOARD_TRUST_PROXY` | `1` on the cloud (trust Caddy's `X-Forwarded-For`) |
| `SCOUT_DASH_SECRETS_FILE` | path of a mounted env file holding the three kinds of secret below (preferred) |

The secrets, in that file (re-read on every request, so a new tenant needs no restart) or as variables:

| Key | Meaning |
|---|---|
| `SCOUT_DASH_AUTH_PASSWORD` | password of role `scout_dash_auth` on `scout_control` (**not yet in docs/tenancy.md §4's base.env list**) |
| `SCOUT_DASHBOARD_SESSION_KEY` | ≥ 24 characters (base.env) |
| `TENANT_<ID>_DB_DASH_PASSWORD` | one per tenant: role `t_<id>_dash` (the tenant's `secrets.env` value). The dashboard reads exactly the tenants that have one |

The file may hold only those keys: one carrying any other (a mailbox password, the superuser's, the control
owner's) is refused whole, so a tenant's whole `secrets.env` can never be mounted by mistake. Generate the file
from `base.env` and each tenant's `secrets.env`, mode 600, outside the repo.

### Users (the operator only; there is no self-service sign-up or reset)

```text
python dashboard/manage_users.py add client@example.com --tenant acmeco     a client login, tenant acmeco only
python dashboard/manage_users.py add me@amitrixlabs.com --operator          the operator (may switch tenants)
python dashboard/manage_users.py reset client@example.com                   new password; its sessions end
python dashboard/manage_users.py disable client@example.com                 cannot sign in; its sessions end
python dashboard/manage_users.py enable client@example.com
python dashboard/manage_users.py list
```

`add` and `reset` print a **one-time password** (24 random characters): shown once, stored only as its hash —
hand it over privately; a forgotten one is another `reset`. The CLI connects to `scout_control` as its owner
`scout_control` (`--host`/`--port`, default 127.0.0.1:5432; sim 15432), password `SCOUT_CONTROL_DB_PASSWORD`
from the environment or `deploy/secrets/base.env`.

### Setting it up on a site

1. W1's control migrations `001–009`, then `psql -d scout_control -f postgres/control/010_dashboard_auth.sql`
   as the superuser; set `scout_dash_auth`'s password from `SCOUT_DASH_AUTH_PASSWORD`.
2. Per tenant: `t_<id>_dash` with CONNECT on `db_<id>` only and 033's grants on `metrics` (W2's migrate.py).
3. The dashboard service with the environment above; on the cloud, Caddy imports `deploy/caddy/sites/app.caddy`.
4. `manage_users.py add …`.

### Checking it

```text
python dashboard/web/test_tenants.py     # no database: isolation vectors, rate limit, hashing, CSRF, CSP, assets (~1 min)
python dashboard/test_tenants_e2e.py     # Docker: own Postgres w5t-pg-e2e on 127.0.0.1:25432 (tmpfs, removed after),
                                         #   two dry tenants from migrations 001-033 + seed rows, the real server (~1 min)
python run_tests.py -k dashboard         # builds + every dashboard suite, including both above
```

## Starting and stopping the page

```text
docker compose up -d dashboard         start (it also starts whenever Docker does: `restart: unless-stopped`)
docker compose stop dashboard          stop (Grafana and everything else keep running)
docker compose restart dashboard       after editing server.py or pgmini.py (the code is mounted read-only; no build)
docker logs nova-scout-dashboard-1     one line per request
```

The page shows "Offline" in its corner (and keeps the last numbers) if the service cannot reach the database.

## What is where

| Path | What |
|---|---|
| `../postgres/migrations/032_reply_outcome.sql` | `inbound_messages.reply_outcome` — the operator's tag on a reply |
| `../postgres/migrations/033_dashboard_metrics.sql` | schema `metrics` (the views), `metrics_private` (constants, wrappers), role `nova_dashboard` |
| `design/reference.html` | the design: the source of truth for how the page looks and moves |
| `web/server.py`, `web/pgmini.py` | the `dashboard` service: serves the page and `/api/data?niche=…`, reading the views as `nova_dashboard` (standard library only; `pgmini.py` is a minimal SCRAM-SHA-256 Postgres client) |
| `web/app.js`, `web/build_page.py` | the page's script, and the build that makes `web/index.html` from it and from the reference (CSS, fonts, `ringSVG`, `gaugeSVG` copied verbatim) |
| `web/test_server.py` | the server and the Postgres client, no database needed (includes the RFC 7677 SCRAM vector) |
| `web/auth.py` | passwords (scrypt), session tokens, the tenant-id rule (tenants mode) |
| `web/login.html` | the sign-in page, generated by `web/build_page.py` |
| `web/test_tenants.py`, `test_tenants_e2e.py` | tenants mode: without a database, and against a sandbox Postgres |
| `manage_users.py` | the operator's CLI for dashboard logins |
| `../postgres/control/010_dashboard_auth.sql` | `dashboard_users`, `dashboard_sessions`, `login_attempts`, role `scout_dash_auth` |
| `../deploy/caddy/sites/app.caddy` | the `app.amitrixlabs.com` site block (cloud) |
| `build_dashboard.py` | generates `grafana/dashboards/nova-scout.json`; refuses on drift (below) |
| `grafana/provisioning/` | the data source (as `nova_dashboard`) and the dashboard provider, both read-only |
| `provision_reader.py` | sets `nova_dashboard`'s password from `NOVASCOUT_DASHBOARD_DB_PASSWORD` (SCRAM, computed locally) |
| `test_drift_guards.py` | the build's guards, each broken once; the committed JSON and page equal their builds |
| `crosscheck.py` | every number, through Grafana *and* through the page's `/api/data`, against a direct SQL query as the superuser |
| `check_reader_role.py` | logs in as `nova_dashboard` the way Grafana does and tries every way out of the views |

## Setting it up (already done on 2026-11-01)

```text
psql < postgres/migrations/032_reply_outcome.sql        (docker exec -i nova-scout-postgres-1 psql -U novascout -d novascout)
psql < postgres/migrations/033_dashboard_metrics.sql
python dashboard/provision_reader.py                      (needs NOVASCOUT_DASHBOARD_DB_PASSWORD in .env)
docker compose up -d grafana                              (needs NOVASCOUT_GRAFANA_ADMIN_PASSWORD in .env)
```

Then a NocoDB metadata sync on the `novascout` source shows `reply_outcome` (a dropdown: positive, neutral,
negative, meeting booked). Tag replies in the `inbound_messages` grid view **Replies — set outcome**.

## Changing it

- **A panel:** edit `build_dashboard.py`, run it, commit both files. Grafana re-reads the JSON within a minute;
  the UI cannot save over it.
- **The page:** edit `web/app.js` (or `web/build_page.py`), run `python dashboard/web/build_page.py`, commit both,
  then `docker compose restart dashboard` (the service reads `index.html` on each request, so a browser reload is
  enough for the page alone). If `design/reference.html` changes, the build refuses where it can no longer find
  what it copies; the CSS in `index.html` is held equal to the reference's by `test_drift_guards.py`.
- **A number on the page:** it is a statement in `web/server.py`. It may only `SELECT` from a `metrics` view
  (`build_dashboard.py` refuses anything else), and `crosscheck.py` needs a matching direct query.
- **A view:** edit `033` and re-apply it (it rebuilds both schemas and re-grants), then run `crosscheck.py`.
- **A new niche:** nothing in Grafana. It is a row in `niches`; it appears in the Niche filter and in every panel.
  The page also shows it (a button, a series, a table column), in a neutral colour until the design gives it one
  (`COLOR` in `app.js`).
- **The Grafana password:** `GF_SECURITY_ADMIN_PASSWORD` is read only when Grafana's own database is created.
  To change it later: `docker exec nova-scout-grafana-1 grafana cli admin reset-admin-password <new>`, then
  update `.env`.
- **The database password:** change `NOVASCOUT_DASHBOARD_DB_PASSWORD`, run `provision_reader.py`, then
  `docker compose restart grafana`.

## Checking it

```text
python dashboard/test_drift_guards.py     # no database needed (one test reads the live schema if up)
python dashboard/web/test_server.py       # no database needed
python dashboard/crosscheck.py            # needs the stack, Grafana and the page up; read-only
python dashboard/crosscheck.py page       # only the page's numbers (or: grafana)
python dashboard/check_reader_role.py     # needs the stack; every probe fails or reads
```

## What the role can still do

Postgres lets every login role read the system catalogs (names and definitions of tables, views and
functions, never their rows), change its own session settings — including turning its read-only default off,
which is why every write probe is repeated in a read-write transaction and must still be refused by
privileges — and change its own password. `033` revokes the one write every role is granted by default
(creating large objects).
