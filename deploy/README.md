# deploy/

How Scout is built and run on a site: the PC (`pc`), the cloud server (`cloud`) and the simulated cloud on the
PC (`sim`). Plan: `docs/CLOUD_PLAN.md` (W1, sections 4 and 4a). Names, ports and the lock: `docs/tenancy.md`
sections 6-7. Everything is one tool, `python deploy/scout.py <command>` (stdlib only; Windows and Linux); the
`*.sh` files are thin wrappers for Git Bash / the server. From PowerShell call `python deploy\scout.py ...`.

## Start and stop on the PC

Docker Desktop is started by hand (plan D2a). Then:

```
python deploy\scout.py up --site pc        # generate, base services, every tenant, then the lock check
python deploy\scout.py status --site pc    # lock, tenants, published workflows, site_state
python deploy\scout.py down --site pc      # stops every project of the site; volumes (data) are kept
```

Quitting Docker Desktop also stops everything cleanly (Postgres shuts down on SIGTERM); the next start of Docker
brings the containers back by themselves (`restart: unless-stopped`) in the published state they had. `up`
additionally runs the **start-up lock check**: while `deploy/sites/cloud.json` says `"exists": false` the PC is
active; once a cloud exists the PC asks the cloud's control DB (over WireGuard) and comes up **standby** if the
cloud is active or unreachable (it never assumes it may send), unpublishing SENDING_SET + PIPELINE_SET and
writing `settings.site_state = 'standby'`. `resume --site pc --yes` makes it active again once the cloud is
known to be standby.

The root `docker-compose.yml` (project `nova-scout`) is the pre-tenancy live stack; it stays untouched for the
14-day rollback window. deploy/ never runs compose without `-p` and `-f`.

## Layout

| Path | What |
|---|---|
| `scout.py` | the CLI (every command below) |
| `scoutdeploy/` | the library: `generate`, `guard`, `sites`, `pg`, `control`, `n8n` (+ `n8n_rest.js`), `stack`, `tenantops`, `switch`, `backup`, `monitor`, `cloudup` |
| `compose/base.yml`, `compose/tenant.yml` | the compose sources, the same for every site |
| `images.json` | every image pin (version + digest); the root compose's six plus Caddy |
| `sites/<site>.json` | site configs (tenancy.md section 7; optional W1 keys `ports`, `grafana`, `n8n_mem_limit`) |
| `caddy/Caddyfile` | Caddy's global config (h1/h2 only), imports `caddy/sites/*.caddy` (W5) |
| `sink/run_sink.js` | runs `n8n/sendtrack/dryrun/smtp_sink.js` unchanged as the site's SMTP sink container |
| `server/harden.sh` | Ubuntu LTS hardening (cloud only, run by `cloud-up`, never on the PC) |
| `tests/` | `python run_tests.py -k deploy` |
| `secrets/` (ignored) | `base.env` (pc), `base.<site>.env` (others), `sites.json` (how to reach a remote site) |
| `state/<site>/` (ignored) | generated: `base.compose.yml`, `base.env`, `t-<id>.compose.yml`, `t-<id>.env`, `manifest.json`, `monitor.json` |

Backups are **outside the repository**: `SCOUT_BACKUP_DIR`, default `~/scout-backups/<site>/` (the tool refuses
a directory inside the repo).

## What runs where

`generate --site S` renders, for every tenant `tenant.list_tenants(S)` allows on the site:

* **base project** `<prefix>-base` on network `<prefix>_base`: `postgres` (joins every tenant network too),
  `dashboard`, `nocodb`, and by profile `grafana` (pc only, `"grafana": true`), `caddy` (public site only —
  absent from the file elsewhere), `smtp-sink` (a site with dry tenants, or `smtp_sink: true`; joins dry
  tenants' networks only).
* **one project per tenant** `<prefix>-t-<id>` on network `<prefix>_t_<id>` only: `n8n` (database `n8n_<id>`,
  user `t_<id>_owner`, its own `N8N_ENCRYPTION_KEY`, `127.0.0.1:5678+slot(+offset)`), `imap-health`, `smtp-send`
  (unchanged hostnames, so workflows keep `http://imap-health:8765`). A tenant's containers reach postgres and
  their own sidecars and nothing of another tenant's; in Postgres each tenant database has CONNECT revoked from
  PUBLIC and granted only to its own owner (and dashboard) role.

Containment is the root compose's: pinned images, every port `127.0.0.1` (only Caddy's 80/443 on the cloud),
python services read-only / uid 65534 / code mounted read-only / memory-limited, no port on the sidecars.
`scoutdeploy/guard.py` refuses to write a compose file that breaks one of these (`scout.py guard --site S`).

**The dashboard service** is W5's tenants mode (`dashboard/README.md`, "The secret interface";
`dashboard/build_dashboard.py` checks the `dashboard` block of `compose/base.yml` and of every rendered file).
Environment: `SCOUT_DASHBOARD_MODE=tenants`, `SCOUT_SITE`, `SCOUT_DASHBOARD_DB_HOST=postgres`, `_DB_PORT=5432`,
`SCOUT_DASH_SECRETS_FILE=/run/scout-dash/secrets.env`, and per site: cloud `SCOUT_DASHBOARD_TLS=1`,
`SCOUT_DASHBOARD_TRUST_PROXY=1`, `SCOUT_DASHBOARD_ALLOWED_HOSTS=app.amitrixlabs.com` (the site's `domain`);
pc `0`/`0`/none (the server's own `127.0.0.1:3001`); sim `0`/`0`/`127.0.0.1:13001,localhost:13001` (any site
whose dashboard port is not 3001). Its **only** secrets are in one file, `state/<site>/dash/secrets.env`, mounted
read-only (the directory, so a rewrite is seen; re-read per request, so a new tenant needs no restart):
`SCOUT_DASH_AUTH_PASSWORD` (role `scout_dash_auth`), `SCOUT_DASHBOARD_SESSION_KEY` and one
`TENANT_<ID>_DB_DASH_PASSWORD` per tenant on the site (role `t_<id>_dash`) -- nothing else (the server refuses
the file whole otherwise). Those two base keys are not in `base.env` at all. On Linux the file is 644 in a 755
directory inside the 700 `state/<site>/`: the container (uid 65534) sees only the mounted directory, no other
host account can reach it. Logins: `python dashboard/manage_users.py add ... --port <site's postgres port>`.

**The control DB** `scout_control` (owner role `scout_control`): `001`-`009` (W1: `site_lock`, `tenants`) are
applied as the owner, `010`-`019` (W5: `dashboard_users`, `dashboard_sessions`, `login_attempts`, the
attributes of `scout_dash_auth`) as the superuser, each once (`control_migrations`, sha256 over LF-normalised
text). `scout_dash_auth` is created first with its password, then 010 sets the rest; it reads `site_lock` and
its own three tables, nothing else. **A switch copies `dashboard_users`** from the old active site to the new one
(its sessions there end); `take-over-pc` takes them from the backup's `scout_control.dump`. The lock and the
registry are never copied: each site keeps its own.

## Secrets

Generated with `secrets.token_urlsafe(32)` on first need, never regenerated, length printed, never the value:
`tenants/<id>/secrets.env` gets `TENANT_<ID>_N8N_ENCRYPTION_KEY`, `_N8N_OWNER_PASSWORD`, `_DB_OWNER_PASSWORD`,
`_DB_DASH_PASSWORD`; the operator adds `_MAILBOX_PASSWORD`, `_OPERATOR_EMAIL`, optional `_APOLLO_KEY`,
`_ANTHROPIC_API_KEY`, and optionally `_N8N_OWNER_EMAIL` (the n8n login; default `owner@<id>.scout.invalid`).
`deploy/secrets/base*.env` gets `SCOUT_PG_SUPERUSER_PASSWORD`, `SCOUT_CONTROL_DB_PASSWORD`,
`SCOUT_DASH_AUTH_PASSWORD`, `SCOUT_DASHBOARD_SESSION_KEY`, `SCOUT_GRAFANA_ADMIN_PASSWORD` (on the PC an unset
superuser / Grafana value falls back to the root `.env`). Alert mail (optional): `SCOUT_ALERT_TO`,
`SCOUT_ALERT_FROM`, `SCOUT_ALERT_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `SCOUT_ALERT_TLS`
(`starttls`|`ssl`|`none`). A dry tenant is refused a mailbox password; its SMTP is the sink.

## Commands

* `new-tenant <id> [--site S]` (`new_tenant.sh`): secrets; base up; roles `t_<id>_owner` / `t_<id>_dash`
  (read-only, `default_transaction_read_only`), databases `db_<id>` / `n8n_<id>`; registry row; network;
  tenant project; migrations via `python postgres/migrate.py --tenant <id> --site <site>` (W2; skipped with a
  note while it does not exist); `settings.site_state`; n8n owner (headless setup); n8n credentials
  (`novascoutPg01`, `novascoutSmtp01`, `novascoutImap01`, `novascoutAnthropic01`/`novascoutApollo01` when keys
  exist); workflows built by `python n8n/build_tenant.py --tenant <id> --site <site>` (W2; or
  `--workflows-dir D`) and imported; published: on an active site exactly `tenant.workflows.published`, on a
  standby site that minus SENDING_SET and PIPELINE_SET. **Idempotent**: a second run changes nothing
  (proved by `tests/test_sandbox_e2e.py`, step 2).
* `remove-tenant <id>` (`remove_tenant.sh`): dry tenants only (refuses any other id): containers, volumes,
  network, databases, roles, registry row, state files, and `tenants/<id>/` unless `--keep-files`.
* `switch-to-cloud`, `switch-to-pc`, `switch --from A --to B` (`switch_to_cloud.sh`, `switch_to_pc.sh`):
  the sequence of `scoutdeploy/switch.py`'s docstring: pause both, wait for running sends, dump, restore on the
  other site (counts compared table by table), reconcile the Sent mirror there
  (`n8n/sendtrack/reconcile_sent_mirror.py --apply` with `NOVASCOUT_PG_CONTAINER`, `NOVASCOUT_RECONCILE_DB`,
  `NOVASCOUT_ENV_FILE` set per tenant; dry tenants skipped unless `SCOUT_RECONCILE_CMD` names a stand-in),
  publish there, flip the lock (epoch + 1). Any failure leaves **both sites paused** and says so.
  `SCOUT_CLOUD_SITE=sim` makes `sim` play the cloud (W7's test on this PC).
* `take-over-pc --force [--from DIR]` (`take_over_pc.sh`): the cloud is gone; restores the newest backup the
  PC holds (pulled copies), reconciles, makes the PC active; warns that anything newer is lost. Pauses the cloud
  first if it still answers.
* `resume --site S --yes`: make S active after a failed switch or a standby start; refuses while the peer is
  active or unreachable.
* `backup --site S` (`backup.sh`): daily `pg_dump -Fc` of every `db_<id>`, `n8n_<id>` and `scout_control` on
  the **active** site (a standby site skips), 14 days kept. `restore --site S --tenant ID --from DIR [--yes]`
  (`restore.sh`) puts one back (old databases kept as `<db>__prev`); `restore --verify --from DIR` restores
  into scratch databases and compares every table's row count.
* `pull-backups` (`pull_backups.sh`): PC side; copies the cloud's backup directories it does not have over SSH,
  prunes to 14 days. Quietly does nothing when the server is not reachable.
* `monitor --site S` (`monitor.sh`): every tenant's n8n (running + `/healthz`), imap-health, smtp-send, the
  base services, `pg_isready`, disk (85%) and memory (10% available). IMAP Health's alert style: confirmed
  after 2 failing checks, one email per episode (a new one only if a new problem joins), one all-clear. On the
  PC a stopped Docker Desktop is not an alert.
* `cloud-up --host IP` (`cloud_up.sh`): first deploy to a new server — `scoutdeploy/cloudup.py` lists the
  steps (harden with the first-boot SSH exception, copy repo/tenants/secrets, `up --site cloud` all standby,
  restore the PC's newest backup, cron, mark `cloud.json` `exists: true`, write `deploy/secrets/sites.json`,
  print the n8n MCP repoint). `cloud-up --site sim --dry-run` rehearses it: no SSH, local steps against sim.
* `generate`, `guard`, `status`, `up`, `down`: above.

## Publishing headlessly (measured on n8n 2.44.6, 2026-11-28)

On a sandbox n8n (`n8nio/n8n:2.44.6`, the pinned digest): the owner is created with `POST /rest/owner/setup`;
`POST /rest/login` returns an `n8n-auth` cookie flagged `Secure` (so it is carried by hand over the loopback
http connection, with a `browser-id` header); `POST /rest/workflows/<id>/activate {"versionId": ...}` on a
CLI-imported Schedule-Trigger workflow set `active`, `activeVersionId` and **registered the trigger in the
running process** (an execution with `mode=trigger` 55 s later, no restart); `POST .../deactivate` cleared
both. That is what `scoutdeploy/n8n_rest.js` does, from inside the tenant's n8n container (so it works through
`DOCKER_HOST=ssh://` on the server with no published port). Not used: `n8n publish:workflow` (the CLI
half-state of MasterRef section 3) and the MCP (needs `availableInMCP`, which import drops). An import is
skipped when n8n already holds the file (its sha256 is kept in the workflow's `meta.scoutSha`), because on
2.44.6 an import stops the workflow's triggers. The sandbox e2e test proves publish → trigger runs again.

## Schedules

* **Cloud** (installed by `cloud-up`, deploy user's crontab): `15 3 * * *` backup, `*/5 * * * *` monitor.
* **PC**, Windows Task Scheduler (no admin needed; runs only when the user is logged on, which is fine — the PC
  matters only while it is on):

```
schtasks /Create /TN "Scout backup pc" /SC DAILY /ST 03:30 /TR "python D:\projects\nova-scout\deploy\scout.py backup --site pc"
schtasks /Create /TN "Scout pull backups" /SC HOURLY /TR "python D:\projects\nova-scout\deploy\scout.py pull-backups"
schtasks /Create /TN "Scout monitor pc" /SC MINUTE /MO 5 /TR "python D:\projects\nova-scout\deploy\scout.py monitor --site pc"
```

`backup --site pc` does nothing while the PC is standby (the cloud's backup is the one that counts and
`pull-backups` brings it here for `take-over-pc`).

## Tests

`python run_tests.py -k deploy` runs `tests/test_generate.py` (generator + guard, no Docker),
`tests/test_static.py` (LF, `bash -n`/shellcheck, harden.sh's rules, Caddyfile validated by the pinned image)
and `tests/test_sandbox_e2e.py` (the whole flow on a sandbox: prefix `w1t`, ports `127.0.0.1:21000-21999`, a
dry tenant, stub workflows, the SMTP sink; removed afterwards; `SCOUT_DEPLOY_E2E=0` skips it, `KEEP=1` keeps
it up, `VERBOSE_DEPLOY=1` prints every step). The sandbox stands in for W2's `postgres/migrate.py` by applying
migrations 001-033 itself (`tests/sandbox.py settings_table`); once W2 is merged, new-tenant runs the real one.

## The two-site switching test (W7)

On this PC, `sim` plays the cloud: `SCOUT_CLOUD_SITE=sim` makes it the PC's peer everywhere (`sites.role_peer`).
With a `dry...` tenant whose `sites` lists `pc` and `sim` (never the live `amitrix`), and the live root stack
left alone:

```
set SCOUT_CLOUD_SITE=sim
python deploy\scout.py new-tenant drytest --site pc          # pc active (cloud.json exists:false)
python deploy\scout.py cloud-up --site sim --dry-run         # sim up STANDBY, pc's backup restored, no SSH
python deploy\scout.py switch-to-cloud                       # pc -> sim
python deploy\scout.py switch-to-pc                          # sim -> pc
python deploy\scout.py take-over-pc --force                  # sim's newest backup -> pc
python deploy\scout.py status --site pc & python deploy\scout.py status --site sim
```

Proof that the two were never both active: each site's `scout_control.site_lock_history` (a trigger row per
change, `logged_at` = `clock_timestamp()`); merge both by `logged_at` and replay -- `test_sandbox_e2e.py` step 6g
does exactly that and also samples both locks and both n8n's sending workflows every 0.2 s during the switches.
Caution: `pc`/`sim` with the committed site configs use the tenancy.md ports (pc's are the live stack's 5432 /
3001 / 5678 while the live `nova-scout` project still holds them -- `generate` would collide). Until the live
pipeline moves (W7, with the operator), run it as the sandbox does: `python deploy/tests/test_sandbox_e2e.py`
with `KEEP=1`, or copy `tests/sandbox.py setup()`'s site overrides (`prefix`, `ports`) into a temp
`SCOUT_SITES_DIR`.
