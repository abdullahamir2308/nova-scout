# Scout runbook

Written 2026-12-25 (CLOUD_PLAN W7). Short tasks, exact commands. The cloud steps are in `docs/GO_CLOUD.md`. Tools: `deploy/README.md`.

Conventions: PowerShell 5.1 from `D:\projects\nova-scout`, unless marked **[Git Bash]**. Python commands use forward slashes, so they run in either shell. **[ADMIN]** = elevated PowerShell. **[untested]** = the scripts' own tests or README do not prove it, or I could not run it. Never paste a password, key or one-time password into chat or git.

## Which stack am I on?

| | Old stack | New stack |
|---|---|---|
| What | root `docker-compose.yml`, project `nova-scout` | `python deploy/scout.py ...` |
| Containers | `nova-scout-postgres-1`, `nova-scout-n8n-1`, ... | base: `scout-base-postgres-1` ... ; tenant `amitrix`: `scout-t-amitrix-n8n-1` |
| Database | `novascout` (user `novascout`) | `db_amitrix` (user `novascout`) |

**You are on the new stack.** The cutover was done on 2026-12-25, 15:37-15:53 UTC: the old n8n stopped, `novascout` and `n8n` dumped to `%USERPROFILE%\scout-backups\pc\cutover-legacy-20261225T153723Z\`, the old stack stopped, both restored as `db_amitrix` / `n8n_amitrix` (every table's row count equal), migrations 034-052 applied, the 14 workflows published, and the first send from the new stack at 16:00:44 UTC. The n8n login, its credentials and its execution history came across unchanged. NocoDB and Grafana kept their data (volumes copied); NocoDB's connection and Grafana's data source now point at `db_amitrix`. **Never run both stacks: they use the same ports (5432, 3001, 5678, 8080, 3000).**

The dashboard at http://127.0.0.1:3001 now needs a login. The operator login was created at the cutover; its one-time password is in `%USERPROFILE%\scout-dashboard-login.txt`. Save it somewhere safe, then delete that file. A forgotten password: `python dashboard/manage_users.py reset <email>`.

**Old-stack tools.** Scripts under `n8n/` that predate tenancy default to the old container and database. Point them at the new ones first. PowerShell: `$env:NOVASCOUT_PG_CONTAINER = "scout-base-postgres-1"; $env:NOVASCOUT_PG_DB = "db_amitrix"`, then e.g. `python n8n/sendtrack/status_now.py`. For `reconcile_sent_mirror.py`, also set `$env:NOVASCOUT_RECONCILE_DB = "db_amitrix"`.

**Rollback (until 2027-01-08).** The old stack's containers and volumes are untouched, only stopped. Running it again means losing everything the new stack has done since the cutover (sends, replies, drafts). Order: `python deploy/scout.py down --site pc`, then `docker compose up -d` from the repo root, then publish the old workflows in the old n8n if any came up unpublished. After 2027-01-08, if you do not need it: `docker compose down` (keeps the old volumes); deleting them is `docker volume rm nova-scout_postgres_data nova-scout_n8n_data nova-scout_nocodb_data nova-scout_grafana_data`, which cannot be undone.

## 1. Start and stop Scout on the PC

Docker Desktop is started by hand (it is not in Windows startup). Ollama is separate: start it from the tray or Start menu, never "Run as administrator". If the PC sleeps, nothing runs until it wakes.

**Old stack**
```
docker compose up -d
docker compose ps
python n8n/sendtrack/status_now.py
docker compose stop
```
Quitting Docker Desktop also stops it. On the next Docker start the containers come back by themselves in the published state they had. Healthy: `docker compose ps` lists them running; n8n at http://127.0.0.1:5678; the page at http://127.0.0.1:3001; `status_now.py` (read-only) says what Send would do now.

**New stack**
```
python deploy/scout.py up --site pc
python deploy/scout.py status --site pc
python deploy/scout.py monitor --site pc
python deploy/scout.py down --site pc
```
`up` brings up: base (`postgres`, `dashboard`, `nocodb`, `grafana`) and, per tenant, `n8n`, `imap-health`, `smtp-send`. Then it runs the start-up lock check. `down` stops everything and keeps the data. Quitting Docker Desktop also stops it cleanly. Healthy:
- `status` shows `lock.state` = `active`, and each tenant has a `published` list and `site_state` = `active`.
- `monitor` prints no problem and exits 0 (`echo $LASTEXITCODE` in PowerShell, `echo $?` in Git Bash). It exits 1 and prints the problems otherwise.
- Dashboard: http://127.0.0.1:3001 (sign in; `python dashboard/manage_users.py list` shows the logins).

**Standby.** Once a cloud exists, the PC starts **standby** when the cloud is active or cannot be reached. The dashboard then says "This site is on standby - sending is paused here", and the sending and pipeline workflows are unpublished. That is not a fault. Either switch back (section 7) or, only when you know the cloud is standby or gone: `python deploy/scout.py resume --site pc --yes`. Once a cloud exists, always run `up --site pc` after starting Docker (Docker alone restarts containers without the lock check).

## 2. Add a tenant

Ids: 3 to 20 lower-case letters and digits, starting with a letter (`docs/tenancy.md` section 2). Ids that start with `dry` are test tenants: SMTP goes to a sink, contacts become `@dryrun.invalid`, a real mailbox password is refused. **Real clients are cloud-only.** The tool refuses a client tenant on the PC.

**A test tenant on the PC** (new stack)
1. Copy the template. PowerShell `Copy-Item -Recurse tenants\_template tenants\drytest`. **[Git Bash]** `cp -r tenants/_template tenants/drytest`.
2. Edit `tenants/drytest/tenant.json`: `id` = `drytest`, `display_name`, `slot` = a number no other tenant on the site uses (`amitrix` is 0), `sites` = `["pc"]`, `mailbox.address` = `outreach@dryrun.invalid`. The b2b build also reads `accounts.csv` and `claims.json` from that folder: formats in `n8n/b2b/README.md` sections 1 and 4. [untested here on the live PC stack]
3. Create it (safe to re-run; a second run changes nothing):
   ```
   python deploy/scout.py new-tenant drytest --site pc
   ```
   It generates the tenant's secrets into `tenants/drytest/secrets.env` (prints lengths only), makes the database roles and databases, starts the containers, runs the migrations, builds and imports the workflows, and publishes them.
4. A dashboard login (prints a one-time password once):
   ```
   python dashboard/manage_users.py add test@example.com --tenant drytest
   ```

**A client tenant** (cloud only; after `docs/GO_CLOUD.md` is done)
1. Steps 1 and 2 above, but `kind` `client`, `sites` `["cloud"]`, the real sender, ICP, Zoho region, claims, `accounts.csv`. `opt_out.enabled` must stay `true`.
2. Create `tenants/<id>/secrets.env` with only the lines you own: `TENANT_<ID>_MAILBOX_PASSWORD` (Zoho app password) and `TENANT_<ID>_OPERATOR_EMAIL`. `<ID>` is the upper-cased id. Check it loads: `python -c "from tenants import tenant; tenant.load('<id>', site='cloud')"`.
3. Copy the folder to the server and create the tenant there. `--no-publish` creates it without publishing, so nothing sends until you have looked. **[Git Bash]**
   ```
   tar -C tenants -cf - <id> | ssh deploy@10.77.0.1 "tar -x -C /opt/scout/tenants && chmod 600 /opt/scout/tenants/<id>/secrets.env"
   python deploy/scout.py new-tenant <id> --site cloud --no-publish
   ```
   The second command runs on the server over SSH. The server then adds the generated secrets to its own `secrets.env`. **Never copy the PC's file over it later.** [untested]
4. `new-tenant` also writes the tenant's settings (`n8n/sendtrack/sync_settings.py`) and, for a b2b tenant, seeds its niche and claims library (`n8n/b2b/seed_tenant.py`), right after the migrations (since 2026-12-25). After editing `tenant.json` later, re-run the sync alone: `ssh deploy@10.77.0.1 "cd /opt/scout && python3 n8n/sendtrack/sync_settings.py --tenant <id> --site cloud"`. [untested on a server]
5. Publish: `python deploy/scout.py new-tenant <id> --site cloud --no-workflows --no-migrate`.
6. The client's dashboard login, made on the server (a login made on the active site follows a switch). [untested]
   ```
   ssh deploy@10.77.0.1
   cd /opt/scout
   SCOUT_CONTROL_DB_PASSWORD=$(grep '^SCOUT_CONTROL_DB_PASSWORD=' deploy/secrets/base.cloud.env | cut -d= -f2-) python3 dashboard/manage_users.py add person@client.example --tenant <id>
   exit
   ```
   Lost password: the same command ending `... manage_users.py reset person@client.example`. Stop a login: `... disable person@client.example`.

## 3. Remove a test tenant

Only `dry...` ids. The tool refuses any other id; a real tenant's data is removed by hand, on purpose.
```
python deploy/scout.py remove-tenant drytest --site pc
```
It removes the containers, volumes, network, databases, roles, registry row, state files and `tenants/drytest/`. Add `--keep-files` to keep the folder. It does not remove the tenant's dashboard logins: `python dashboard/manage_users.py disable test@example.com`.

## 4. Rotate a mailbox password

1. Make a new app password in Zoho (the mailbox's security settings). The old one stops working when you revoke it, so do the rest straight away.

**New stack** (tenant `<id>`, site `<site>` = `pc` or `cloud`)

2. Put the new value on the line `TENANT_<ID>_MAILBOX_PASSWORD=` in `tenants/<id>/secrets.env`. For `amitrix` before the file is complete, add the line there: it wins over the old `.env` name. **On the cloud, edit the file on the server** (`ssh deploy@10.77.0.1`, then `nano /opt/scout/tenants/<id>/secrets.env`), not the PC copy.
3. Re-provision. This re-renders `deploy/state/<site>/t-<id>.env`, recreates the `imap-health` and `smtp-send` containers (they read the password from it), and rewrites the n8n credentials `novascoutSmtp01` and `novascoutImap01` where they differ. Workflows are not re-imported:
   ```
   python deploy/scout.py new-tenant <id> --site <site> --no-workflows --no-migrate
   ```
4. Check: `python deploy/scout.py monitor --site <site>` exits 0, and the next IMAP Health run (every 20 minutes) ends `success` with no alert email.

**Old stack** (`amitrix`)

2. Edit `NOVASCOUT_MAILBOX_PASSWORD` in `.env`. **Open a new PowerShell first**: Docker Compose prefers a variable already set in the shell over `.env`, and this PC's shells may already hold the old one.
3. `python n8n/sendtrack/provision_credentials.py` (re-creates the SMTP and IMAP credentials in place), then `docker compose up -d imap-health smtp-send`. [from the scripts' docs; not run]

## 5. Restore a backup

- **Where.** `%USERPROFILE%\scout-backups\<site>\daily-<UTC stamp>\` with `db_<id>.dump`, `n8n_<id>.dump`, `scout_control.dump`, `manifest.json`. Move it with the environment variable `SCOUT_BACKUP_DIR` (never inside the repo). The cloud keeps its own in `/home/deploy/scout-backups/cloud/`; the PC copies those to `%USERPROFILE%\scout-backups\cloud\` every hour while it is on.
- **How long.** 14 days. Every backup run deletes older ones.
- **When it runs.** Daily on the **active** site only (a standby site skips). Cloud: cron 03:15 UTC. PC: the Task Scheduler jobs in `deploy/README.md` "Schedules". They exist only if you created them. By hand: `python deploy/scout.py backup --site pc`.
- **Old stack.** Nothing is scheduled. Dump by hand before risky work (MasterRef section 3, "upgrading on purpose"): `docker exec nova-scout-postgres-1 pg_dumpall -U novascout > <folder outside the repo>\backup-<date>.sql`. The repo has no restore script for it.

In Git Bash write the folder as `~/scout-backups/pc/daily-<stamp>`. **Prove a backup is good** (touches no live database; restores into scratch copies and compares every table's row count):
```
python deploy/scout.py restore --verify --site pc --from $HOME\scout-backups\pc\daily-<stamp>
```
**Restore tenant `<id>`** (replaces newer data on an active site, hence `--yes`):
```
python deploy/scout.py restore --site pc --tenant <id> --from $HOME\scout-backups\pc\daily-<stamp> --yes
```
It stops that tenant's n8n, restores its two databases into fresh ones, compares counts, swaps them in (the old ones stay as `<db>__prev`) and starts n8n. **It leaves the sending and pipeline workflows unpublished.** It does not run the Sent-mirror reconcile. So:
1. For a backup more than 48 hours old, run the reconcile before publishing (Mailbox Watch repairs only the last 48 hours). It reads the mailbox's Sent folder, read-only, and fixes the mirror: [untested on the new stack; the switch makes the same call]
   ```
   $env:NOVASCOUT_PG_CONTAINER = "scout-base-postgres-1"; $env:NOVASCOUT_RECONCILE_DB = "db_amitrix"
   python n8n/sendtrack/reconcile_sent_mirror.py
   python n8n/sendtrack/reconcile_sent_mirror.py --apply
   ```
   (PowerShell; in Git Bash put `NOVASCOUT_PG_CONTAINER=... NOVASCOUT_RECONCILE_DB=...` in front of `python`.) The first run is a dry run. Apply only if it looks right.
2. Publish again: `python deploy/scout.py up --site pc`. Then `status`.

On the cloud, `--site cloud` runs the restore on the server, so `--from` is a server path such as `/home/deploy/scout-backups/cloud/daily-<stamp>`. [untested]

## 6. Lift a pause

### 6a. The Send safety brake (`send_pauses`)

Send pauses by itself when more than 10% of the last 3 days' sends bounced (permanent bounces only), or when any spam complaint arrives. It emails you once. **The pause never lifts on its own.** Clearing restarts that reason's count from now, so it does not re-trip on what you just reviewed (MasterRef section 9, Workflow 6).

Pick the form for the stack you are on. All forms run the same SQL.

**Step 1. Show why it tripped. Do this first.** `detail` names the cause; `reason` is `bounce-rate` or `spam-complaint`.

Old stack:
```
docker exec nova-scout-postgres-1 psql -U novascout -d novascout -c "SELECT id, reason, tripped_at, alerted_at, detail FROM send_pauses WHERE cleared_at IS NULL;"
docker exec nova-scout-postgres-1 psql -U novascout -d novascout -c "SELECT received_at, from_addr, subject, left(body_excerpt, 300) AS excerpt FROM inbound_messages WHERE spam_complaint ORDER BY received_at DESC LIMIT 5;"
docker exec nova-scout-postgres-1 psql -U novascout -d novascout -c "SELECT received_at, from_addr, subject, bounce_kind FROM inbound_messages WHERE classification = 'bounce' ORDER BY received_at DESC LIMIT 20;"
```
New stack, PC active (container `scout-base-postgres-1`, database `db_amitrix`; for another tenant `db_<id>`): the same three commands with `-U novascout -d db_amitrix` and `scout-base-postgres-1` in place of `nova-scout-postgres-1` and `-d novascout`.

New stack, cloud active: run those on the server's Docker. PowerShell: `$env:DOCKER_HOST = "ssh://deploy@10.77.0.1"`, then the commands, then `Remove-Item Env:DOCKER_HOST`. **[Git Bash]** put `DOCKER_HOST=ssh://deploy@10.77.0.1` in front of each `docker`. [untested]

**Never clear a spam-complaint pause without reading the complaint** (the second query). A complaint does not expire. Find out who complained and why, and remove or blocklist the address if it is right to. A bounce-rate pause: read the bounced domains in `detail`; fix the list or the source first.

**Step 2. Clear it.** Replace the note with your own reason. Clear on the **active** site only.

Old stack:
```
docker exec nova-scout-postgres-1 psql -U novascout -d novascout -c "UPDATE send_pauses SET cleared_at = now(), cleared_note = 'reviewed 2026-12-25: bad addresses removed' WHERE cleared_at IS NULL;"
```
New stack (PC; for the cloud use `DOCKER_HOST` as above):
```
docker exec scout-base-postgres-1 psql -U novascout -d db_amitrix -c "UPDATE send_pauses SET cleared_at = now(), cleared_note = 'reviewed 2026-12-25: bad addresses removed' WHERE cleared_at IS NULL;"
```
That clears every open pause. To clear only the bounce one, add `AND reason = 'bounce-rate'` before the closing `;`. Re-run the first query: it must return 0 rows. Send resumes at its next tick (every 10 minutes). Replies you approved were never paused.

### 6b. A paused site (a failed switch)

A failed switch leaves **both** sites paused (nothing sends) and prints the folder with `switch_report.json`: `%USERPROFILE%\scout-backups\<from-site>\switch-<from>-to-<to>-<stamp>\`.
1. See the state: `python deploy/scout.py status --site pc` and `python deploy/scout.py status --site cloud`. `lock.state` is `paused`.
2. Read the printed error and `switch_report.json`. Fix the cause (tunnel down, Docker stopped, disk full).
3. Choose the site that should send. Normally the one you switched **from**: a switch copies the data, it does not move it. If the report's steps reached "publish on <to>", the target may have sent, so look before you choose.
4. Resume it:
   ```
   python deploy/scout.py resume --site pc --yes
   ```
   (or `--site cloud`). It sets the peer standby. It refuses while the peer is active, and while the peer is unreachable (it might be sending). If the peer is gone for good, use `take-over-pc --force` (GO_CLOUD, "Going back").

## 7. Switch sites

Needs: Docker Desktop on, the PC stack up (`up --site pc`), the tunnel up (WireGuard app shows a handshake), the server reachable.
```
python deploy/scout.py switch-to-cloud
python deploy/scout.py switch-to-pc
```
Each pauses both sites, waits up to 3 minutes for running sends, dumps the active site, restores on the other with row counts compared, runs the Sent-mirror reconcile, copies the dashboard logins, publishes there, flips the lock, and sets the old site standby. Expect 10 to 20 minutes with no sending. Afterwards run `status` for both sites. The dump stays in `scout-backups\<from>\switch-...`.
- `switch-to-pc` **refuses** while a client tenant runs on the cloud (clients are cloud-only and would stop sending). `--allow-stranded` accepts that. Do not use it casually.
- On failure see 6b.

## 8. The PC GPU is off for a week (cloud mode)

Enrichment and Scoring call Ollama on the PC over the tunnel. Nothing breaks.
- **The gate skips.** Every 30-minute tick probes the PC (3 seconds, no retry). No answer: the batch is skipped, the execution ends `success`, leads stay queued. Nothing loops or fails. Send keeps sending what is already approved. When that runs out, nothing new appears.
- **The digest line.** The Daily Digest says, for example: `GPU: 212 leads waiting for the GPU (200 to enrich, 12 to score; oldest waiting since 2026-12-18 08:00 PKT).`
- **The nudge email.** Workflow `gpunudge01` sends one email, at most one a day: "[Nova Scout] Turn the PC on for a while: N leads waiting for the GPU". It fires when more than 200 leads wait, or the oldest has waited more than 3 days, and the PC does not answer. Both numbers are per-tenant settings (`gpu_gate` in `tenant.json`, written by `n8n/sendtrack/sync_settings.py`).
- **What to do.** Switch the PC on. Start Ollama (tray, not elevated). The tunnel starts at boot. Check, then leave the PC awake while it drains at the 30-minute ticks:
  ```
  powershell -ExecutionPolicy Bypass -File pc\Test-ScoutTunnel.ps1 -Mode cloud
  ssh deploy@10.77.0.1 "cd /opt/scout && sh deploy/wireguard/check_tunnel.sh 10.77.0.2 scout-t-amitrix-n8n-1"
  ```
  Backlog size (approximate), **[Git Bash]**: `DOCKER_HOST=ssh://deploy@10.77.0.1 docker exec scout-base-postgres-1 psql -U novascout -d db_amitrix -c "SELECT status, count(*) FROM leads WHERE status IN ('ingested','enriched') GROUP BY status;"`
- **The API fallback switch** exists but is **off**, and flipping it does nothing useful today. `model.source` = `api` in `tenant.json` (`settings.model_source`) makes the gate skip with the reason "built without the model-API branch": it makes no paid call. To use it, someone must build the branch (`n8n/gpu_gate/README.md`, "The model-API fallback") and you must put `TENANT_<ID>_ANTHROPIC_API_KEY` in the tenant's `secrets.env`. MasterRef section 3 says the high-volume nodes never go to a paid API, so this is a deliberate per-tenant exception.

## 9. Where monitoring alerts come from

| Source | Tells you | Needs |
|---|---|---|
| `python deploy/scout.py monitor --site S` | a tenant's n8n, `imap-health`, `smtp-send`, Postgres or a base service is down; disk over 85%; memory under 10% free | `SCOUT_ALERT_*` lines in `deploy/secrets/base.env` (PC) or `base.cloud.env` (cloud). Cloud: cron every 5 minutes. PC: the Task Scheduler job in `deploy/README.md`. Without the lines it only prints. |
| IMAP Health (workflow `imaphealth0001`, every 20 min) | mailbox, IMAP or SMTP trouble | the tenant's `OPERATOR_EMAIL` |
| Send (brake alert) | a pause tripped (6a) | the same |
| Daily Digest and the GPU nudge email | the day's numbers, GPU backlog | the same |

The monitor mails after 2 failing checks in a row, once per episode (again only if a new problem joins), and once when all is well. On the PC a stopped Docker Desktop is **not** an alert. On the cloud an unreachable Docker is. **If the whole server dies, nothing on it can email you**: the monitor and n8n run there. A missing Daily Digest is the sign. [from reading the code]

There is no script that updates the server's copy of the code after `cloud-up`.
