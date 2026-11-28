# Scout Plan: PC now, cloud-ready, managed service (beta)

Owner: Abdullah Amir (Amitrix Labs). Written 2026-11-28, revised 2026-11-28 (PC mode + switching). Put this file in the repo at `docs/CLOUD_PLAN.md`.
Read it fully before doing anything. Everything here was decided with the operator; do not re-decide it.
If something in the repo contradicts this plan, stop that workstream and report the conflict instead of guessing.

---

## 0. What we are doing, why, and the outcome

**What.** Rebuild Scout so the same code runs in two places, the operator's Windows PC and one cloud server,
and so it can run outreach for paying clients as a **managed service** (clients never touch n8n; we run everything; they see a dashboard).
**For now Scout keeps running on the PC.** The cloud setup is built and tested but not deployed until the operator buys a server.

**Why.** Today Scout stops whenever the PC is off, runs one mailbox, and is built for one sender (Amitrix) in one
market (clinical research). Clients need it always on, isolated per client, sending from their own domain, and a
dashboard they can log into.

**Outcome.**
1. Today: Scout runs on the PC exactly as now (only while Docker Desktop is running), on the new multi-tenant code.
   Later: buying a server and running one script puts it in the cloud, 24/7. The operator's own pipeline is tenant `amitrix` (client zero).
2. A new client can be added with one script: their own database, workflows, Zoho mailbox, settings and dashboard login.
3. The AI-heavy steps (enrichment, scoring) use the operator's own GPU at home through a private tunnel when the PC
   is on, and simply wait when it is off. No paid model API by default.
4. Clients log into `https://app.amitrixlabs.com` and see only their own numbers.
5. Every client email carries an opt-out line; every existing safety guard still works.

---

## 1. Decisions already made (do not change)

| # | Decision |
|---|---|
| D1 | **Managed service, general B2B**, labelled beta. Clients never get n8n or NocoDB access. |
| D2 | **Hosting, later:** one VPS. Recommended: **Hostinger KVM 2** (2 vCPU, 8 GB RAM, 100 GB NVMe). See §2. Not bought yet. |
| D2a | **PC mode is the default now.** Same compose files, same commands. The operator starts Docker Desktop by hand when he wants Scout running (Docker is removed from Windows startup). |
| D2b | **One active site at a time** (PC or cloud). Only the active site sends, follows up and watches the mailbox. See §4a. |
| D3 | **Isolation per client:** separate database + separate n8n instance + separate mail sidecars per tenant, on the same server. |
| D4 | **Operator's own pipeline becomes tenant `amitrix`**, with its current data, on the PC now; it can move to the cloud later and back again with the switch scripts. |
| D5 | **Mail provider: Zoho only** (client brings a Zoho mailbox on their own domain). No Google Workspace / Microsoft 365. |
| D6 | **Dashboard:** `app.amitrixlabs.com`, email + password login per client; operator login sees all tenants. |
| D7 | **n8n licence:** allowed as designed (see §3). Clients must never be able to create or edit workflows. |
| D8 | **AI model:** PC mode calls Ollama on the PC directly. Cloud mode calls the same Ollama over a private tunnel; if unreachable, leads wait. A hosted model API exists only as an off-by-default switch. |
| D9 | **Opt-out line** in every email for client tenants (on by default, per-tenant setting). Tenant `amitrix` keeps its current no-opt-out-line setting unless the operator changes it. |

---

## 2. Hosting research (checked 2026-11-28)

| Option | Fit for Scout | Price (checked) |
|---|---|---|
| **Hostinger KVM 2** (recommended) | Full VPS, Docker works, enough RAM for operator + ~3–5 beta clients. Billing in PKR. | Rs 2,699/mo promo on a **24-month prepay** (Rs 64,776 upfront), renews at Rs 4,099/mo, excl. VAT. Monthly-term price not shown; check at checkout. |
| Hostinger KVM 1 | 4 GB RAM: too tight for several tenants. | Rs 2,099/mo promo (24-mo), renews Rs 3,399. |
| Hetzner CX33 | Good and cheap, but CX/CAX plans have shown "currently unavailable" repeatedly since June 2026. | €8.49/mo (+IPv4 €0.50). CPX32 (orderable): €35.49/mo. |
| **Vercel** | **Not suitable.** It runs HTTP-serving containers that scale to zero after 5 idle minutes; n8n's schedules, IMAP listeners and Postgres need always-on processes and durable storage. Could host only the dashboard front-end, which adds a second platform for no gain. | n/a |

Server region: pick an EU data centre offered at checkout (GDPR-friendly for B2B clients). Sending goes through
each tenant's Zoho SMTP, so the server's IP does not affect deliverability.

---

## 3. n8n licence (checked 2026-11-28, n8n Sustainable Use License FAQ)

- Allowed: "Build automations for your clients on your instance, as long as your clients do not have the possibility to create or edit them."
- Allowed: "Charge your customers for workflow creation, setup, and maintenance services."
- Allowed: a backend that triggers workflows "as long as only your backend communicates with n8n, and end users do not access n8n UI or configure n8n workflows."
- Not allowed without a commercial licence: hosting n8n so clients can build or configure workflows, including through a custom UI.

**Design rule that follows:** n8n and NocoDB are never reachable from the internet; the client dashboard is read-only
and has no control over workflow logic. Per-tenant settings (ICP, claims, signature) are entered by the operator.
This is a reading of the FAQ, not legal advice.

---

## 4. Target architecture

```
Internet ──443──> Caddy (TLS) ──> dashboard (multi-tenant, read-only views, login)
                                         │  (one read-only DB role per tenant)
VPS ─────────────────────────────────────┼──────────────────────────────────────────
  postgres (one server)   db_amitrix   db_clientA   db_clientB ...
  per tenant:             n8n_<t>      imap-health_<t>   smtp-send_<t>
  operator-only (never public): NocoDB, n8n UIs  → reached over the WireGuard tunnel or SSH port-forward
  wg0 (WireGuard) <────────── private tunnel ──────────> Operator PC: Ollama (GPU)
```

- Public ports: 80/443 (Caddy) and the WireGuard UDP port. SSH: key-only, ideally only over WireGuard.
- Every other port binds to 127.0.0.1 or the Docker network, as today (the build guard that refuses non-localhost ports stays).
- One compose project per tenant, generated from a template; shared services (postgres, caddy, dashboard, nocodb) in a base compose.

---

## 4a. Two sites, one active (PC mode and cloud mode)

- **Same code, two targets.** `deploy/` builds the same stack for `site=pc` (Docker Desktop on Windows, everything on localhost,
  Ollama direct) or `site=cloud` (VPS, Caddy + TLS, Ollama over WireGuard). Differences live in one site config file, not in code.
- **Clients run only in cloud mode.** A client can't depend on the operator's PC being on. PC mode runs tenant `amitrix`
  (and dry-run test tenants).
- **Active-site lock.** Exactly one site is `active`; the other is `standby`. A standby site starts with Send, Follow-Ups,
  Mailbox Watch, the Reply Assistant and the Daily Digest **unpublished**; the dashboard, NocoDB and n8n UI work so the operator can look.
  Two active sites would double-send from one mailbox and break at-most-once, so this is a hard rule.
- **Before any cloud exists:** the PC is active, as today.
- **After the cloud exists:** on start, the PC asks the cloud (over the tunnel) which site is active. If the cloud is active,
  or the cloud can't be reached, the PC comes up in standby and says so on its dashboard. It never assumes it may send.
- **Switch scripts** (run from the PC): `switch_to_pc` and `switch_to_cloud`. Each one pauses sending on the active site,
  dumps its databases, restores them on the other site, runs the Sent-mirror reconcile, publishes the sending workflows
  there, unpublishes them on the old site, and flips the lock. If anything fails mid-way, both sites stay paused and it reports.
- **`take_over_pc --force`:** for when the cloud plan has lapsed or the server is gone. Takes the last backup the PC holds,
  restores it, and activates the PC. It warns that anything newer than that backup is lost.
- Docker not starting with Windows is fine in either mode: in PC mode nothing runs until Docker is started; in cloud mode the
  PC only matters for the GPU (Ollama + WireGuard, which don't need Docker).

## 5. Hybrid Ollama in cloud mode (operator's idea, assessed: reasonable)

In PC mode nothing changes: n8n calls Ollama on the PC directly. In cloud mode:
Enrichment and scoring are batch jobs that don't need to run at a fixed time, so they can wait for the PC.

- **Tunnel:** WireGuard between VPS and PC (free, no third party). The PC dials out, so home NAT is fine.
  Tailscale's free plan is for non-commercial use only, so don't use it for this.
- **Ollama on the PC** listens only on the WireGuard address (not 0.0.0.0); Windows Firewall allows port 11434 only from the tunnel.
  Keep the current settings: `OLLAMA_KEEP_ALIVE=5m`, `MAX_LOADED_MODELS=1`, `NUM_PARALLEL=1`, model `qwen3.5:9b`, `num_ctx` 16384.
- **Gate:** before an enrichment or scoring batch, n8n checks that Ollama answers within a few seconds; if not, the batch is skipped
  (leads stay queued, nothing fails or is retried in a loop).
- **Nudge, not a schedule:** the daily digest shows "N leads waiting for the GPU". If the backlog passes a threshold
  (setting, default 200) or is older than 3 days, send one email: "Turn the PC on for a while". At most one per day.
- **Fallback switch:** a per-tenant setting to use a hosted model API instead; off by default; needs the operator's API key.

---

## 6. Workstreams

Run W0 first (alone). Then W1–W6 in parallel, each in its own git worktree, each touching only the paths it owns.
Then W7 (integration, switching test, PC go-live) alone. Every workstream must keep all existing tests passing and add its own.

### W0. Contracts (sequential, first)
Owns: `docs/tenancy.md`, `tenants/README.md`, `tenants/_template/` skeleton, a `tenants/schema.json`.
- Survey the repo and list every place that assumes one sender, one mailbox, one market or one database
  (persona, signature, operator email, mailbox env vars, niches, clinical templates, MasterRef-parsed constants).
- Write the **tenant contract**: tenant id rules, directory layout, env var naming (`TENANT_<ID>_...`), the per-tenant
  settings (sender name, signature, opt-out on/off, ICP description, claims library, lead sources, send cap and warm-up
  start, business-hours rules, approval rules, model source local|api), and which settings live in the DB vs files.
- Freeze the interfaces the other workstreams code against. Commit before W1–W6 start.

### W1. Infrastructure (parallel)
Owns: `deploy/` (compose base + tenant template, site configs, Caddy, scripts), `deploy/README.md`.
- Two site configs, `pc` and `cloud` (§4a). On the PC: localhost-only ports, no Caddy, Ollama direct. Same compose files for both.
- The active-site lock and the scripts `switch_to_pc`, `switch_to_cloud`, `take_over_pc --force`, `cloud_up` (first deploy to a new server).
- Base compose (postgres, caddy, dashboard, nocodb) + per-tenant compose template (n8n, imap-health, smtp-send), images pinned as today.
- Server hardening script: updates, non-root deploy user, SSH key-only, firewall (80, 443, WireGuard only), fail2ban or equivalent, automatic security updates.
- Backups: daily `pg_dump` per tenant database on whichever site is active, 14 days kept. In cloud mode a copy is pulled to the PC over the tunnel whenever the PC is on (this is what `take_over_pc --force` uses). Restore script, tested.
- Monitoring: container health check that emails the operator if any tenant's n8n, Postgres or sidecar is down (reuse the alert style of IMAP Health); disk and memory warnings.
- `deploy/new_tenant.sh <id>`: creates database, roles (owner + read-only dashboard role), compose project, secrets, and imports the workflows, all published. Idempotent.

### W2. Tenancy in the data and workflows (parallel)
Owns: new migrations (next numbers), `n8n/` workflow builders' tenant parameterisation, `tenants/`.
- Per-tenant settings table and the code paths that read it instead of hard-coded constants (persona, signature, operator email, niches, caps).
- Workflow builds take a tenant id and produce that tenant's workflow set; the `amitrix` tenant's output must be byte-identical in behaviour to today's.
- Keep every guard: at-most-once claim, sent-mirror guard, brake, held sources, approval rules, blocklist, business hours.

### W3. Mail per tenant + opt-out (parallel)
Owns: `n8n/sendtrack/` changes, smtp-send/imap-health config, templates' opt-out line.
- Each tenant has its own Zoho mailbox (IMAP/SMTP host may differ by Zoho region: .com/.eu/.in), app password in that tenant's secrets.
- Warm-up ceiling is per mailbox and starts at the tenant's first external send (a new client mailbox starts at week 1, as Scout did).
- Opt-out line on by default for client tenants: e.g. "If this isn't relevant, reply 'no' and I won't email again." Reply detection already blocklists "no"/"unsubscribe"; extend tests to the new line.
- The Send guard refuses a client-tenant email without the opt-out line.

### W4. Hybrid Ollama tunnel (parallel)
Owns: `deploy/wireguard/`, `pc/` (Windows-side scripts and README), the Ollama gate in enrichment/scoring.
- WireGuard configs (server + Windows peer), generated keys never committed.
- PC setup steps as a short checklist the operator runs (WireGuard app install, import config, `OLLAMA_HOST` on the tunnel address, firewall rule). Mark clearly which steps need admin.
- The gate, the backlog digest line and the nudge email as in §5. Fallback switch wired but off.

### W5. Client dashboard (parallel)
Owns: `dashboard/` (extend v1.1), Caddy site block for `app.amitrixlabs.com`.
- Login: email + password (strong hashing), sessions with secure cookies, rate-limited login, password reset by the operator (no self-service email flow in beta).
- Each client session reads only its tenant's views through that tenant's read-only role. Operator account can switch tenants.
- Same design as dashboard v1.1. Read-only: no buttons that change data or workflows.
- Security checks in tests: a client cannot read another tenant's data by changing an id; the page makes no external requests.

### W6. General B2B sourcing and templates (parallel)
Owns: new ingestion workflow(s), generic template set, enrichment prompt generalisation.
- Lead sources for general B2B: (a) CSV import of target accounts the client provides (company, domain, optional contact); (b) Overture places by category + location, generalised from the existing sites harvest.
- Enrichment and scoring read the tenant's ICP description; drop leads that don't fit, as today.
- A generic first-touch and follow-up template set whose fact slots are only things Scout verified (company, city, category, one checked fact from the website). Same rules: no invented claims, claims only from the tenant's claims library.
- The clinical templates stay for tenant `amitrix`.

### W7. Integration and PC go-live (sequential, last)
- Merge W1–W6, resolve conflicts, run every test suite, rebuild every workflow, and dry-run a fake tenant end to end
  (contacts rewritten to `@dryrun.invalid`, SMTP into a sink, as the existing dry run does).
- **Test the switching without a server:** bring up a second, simulated "cloud" site on the PC (separate compose project,
  separate ports, dry-run data, SMTP into a sink) and run `switch_to_cloud`, `switch_to_pc` and `take_over_pc --force` between them.
  Prove that at no moment are both sites active.
- **Pause and ask the operator before moving the live pipeline** onto the new code on the PC. Then: pause Send; dump the
  current database; restore it as tenant `amitrix` on the new PC stack; publish; verify the Sent mirror, IMAP Health,
  Send's guards and the dashboard. Keep the old stack's data untouched for 14 days for rollback.
- The n8n MCP connection keeps pointing at the PC n8n. Cloud repointing is part of `cloud_up`.
- **Do not buy or touch any server.** Write `docs/GO_CLOUD.md`: the short list of what remains when the operator buys the VPS
  (buy, SSH key, DNS, WireGuard app on the PC, run `cloud_up`, run `switch_to_cloud`), with expected time for each.
- Update the MasterRef (sections the build scripts parse stay in sync) and write `docs/RUNBOOK.md`: start and stop on the PC, add a tenant, rotate a mailbox password, restore a backup, lift a pause, switch sites, what to do if the PC GPU is off for a week (cloud mode).

---

## 7. Must not break

- Fail-closed sending, at-most-once claims, the sent-mirror guard, the bounce/spam brake, held sources, approval rules,
  the operator-command authentication (SPF, DKIM, sender), the reply assistant's one-time codes.
- Images pinned to exact versions. No secret ever committed. No port public except 80, 443 and WireGuard.
- No change to what tenant `amitrix` sends, except where this plan says so.

---

## 8. What needs the operator (human-only steps)

Now (PC mode):
1. Confirm the Zoho IMAP/SMTP host and app password are in `.env` (they become tenant `amitrix`'s).
2. Remove Docker Desktop from Windows startup apps (your choice; Scout then runs only while you start Docker).
3. Confirm the moment to move the live pipeline onto the new code (Claude Code will stop and ask; sending pauses briefly).

Later, when you buy the cloud (all listed in `docs/GO_CLOUD.md`):
4. Buy the VPS (Hostinger KVM 2 recommended, EU location); add your PC's SSH key in Hostinger's panel.
5. DNS: an A record `app.amitrixlabs.com` → the VPS IP.
6. Install the WireGuard app on the PC and import the generated config (needs admin).
7. Run `cloud_up`, then `switch_to_cloud`.

Not code, but needed before the first paying client: client terms and a data-processing agreement; Anthropic API credit for the Reply Assistant.

---

## 9. Acceptance checklist (Claude Code fills this in at the end, each line [V] verified or [A] assumed)

- [ ] Tenant `amitrix` runs on the PC on the new code with all its data; dashboard numbers match the old stack's last numbers.
- [ ] Starting Docker Desktop by hand brings Scout up working; stopping it stops everything cleanly.
- [ ] A test tenant created with `new_tenant.sh`, dry-run end to end, then removed.
- [ ] Simulated two-site test: `switch_to_cloud`, `switch_to_pc` and `take_over_pc --force` all work, and both sites were never active at once.
- [ ] A standby site comes up with all sending workflows unpublished, and says so on its dashboard.
- [ ] Cloud-mode files are complete: server hardening, Caddy/TLS, WireGuard configs, `cloud_up`; only 80/443/WireGuard would be public.
- [ ] A client login sees only its tenant; cross-tenant access attempts fail (tested).
- [ ] Client-tenant emails carry the opt-out line; Send refuses one without it.
- [ ] Ollama gate: enrichment skips cleanly when Ollama is unreachable and resumes when it's back; nudge email fires once at the threshold.
- [ ] Daily backup ran and a restore was tested.
- [ ] Monitoring email fires when a tenant container is stopped.
- [ ] All test suites pass; workflows rebuilt and published; pushed.
- [ ] `docs/GO_CLOUD.md` and `docs/RUNBOOK.md` written; MasterRef updated.

---

## 10. Orchestrator instructions for Claude Code

You are the orchestrator. Do W0 yourself. Then launch one sub-agent per workstream W1–W6 **in parallel**, each in its
own git worktree, each given: this file, the W0 contract, its "Owns" paths, and the rule "touch nothing outside your
paths; if you need a change elsewhere, write it in your report instead". Each agent finishes with its tests passing and a
short report ([V]/[A] tags). Then you do W7: merge, run everything, test switching on a simulated second site, and **stop to ask the operator before moving the live pipeline onto the new code**. Never buy, create or touch a cloud server.
Ask the operator early only for the human-only steps in §8; otherwise don't stop between workstreams.
Commit after each merged workstream; push at the end. Final message: the §9 checklist, filled in.
