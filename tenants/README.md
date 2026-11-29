# tenants/

One directory per tenant: its settings (`tenant.json`) and its secrets (`secrets.env`). The contract —
id rules, every setting's meaning, where each lives at run time, naming and ports — is `docs/tenancy.md`.
`schema.json` is the shape; `tenant.py` loads and validates (stdlib only); `python tenants/test_tenant.py` tests it.

**This repository is public.** Only `_template/` and `amitrix/` are committed. Every other tenant directory is
ignored by git, and so is every `secrets.env`. Never commit a client's name, mailbox, ICP, claims, leads or
generated workflows.

## Add a tenant (by hand; `deploy/new_tenant.sh <id>` automates this)

1. Pick an id: `^[a-z][a-z0-9]{2,19}$`, not reserved. A test or demo tenant starts with `dry`
   (it always sends into the SMTP sink).
2. `cp -r tenants/_template tenants/<id>`, rename `secrets.env.example` to `secrets.env`.
3. Edit `tenant.json`: `id`, `display_name`, a free `slot`, sender, mailbox (Zoho region), ICP, lead sources,
   the claims file. A client tenant keeps `opt_out.enabled: true` (the schema refuses `false`) and runs only in
   the cloud.
4. Fill `secrets.env` (`TENANT_<ID>_...`): the Zoho app password, the operator address, and generated
   passwords — `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
5. Check it: `python -c "from tenants import tenant; tenant.load('<id>', site='cloud')"` from the repo root.

## Tenant `amitrix`

Client zero (D4). Until `tenants/amitrix/secrets.env` exists, its secrets come from the root `.env` under their
pre-tenancy names (`docs/tenancy.md` section 4). Its `tenant.json` holds only what is already public in
`NovaScout_MasterRef.md` section 5.

## Build, migrate, sync, provision (W2)

All from the repo root; `<site>` is `pc`, `cloud` or `sim`.

```
python postgres/migrate.py --tenant <id> --site <site> --create --set-passwords   # roles, db_<id>, 001..N
python n8n/sendtrack/sync_settings.py --tenant <id> --site <site>                 # tenant.json -> settings
python n8n/build_tenant.py --tenant <id> --site <site>                            # build/<site>/<id>/workflows/
python n8n/sendtrack/provision_credentials.py --tenant <id> --site <site>         # Postgres, SMTP, IMAP in its n8n
python n8n/drafting/provision_anthropic_credential.py --tenant <id> --site <site> # optional
```

- `migrate.py` keeps a `schema_migrations` table; `--baseline` marks 001–033 applied on an existing database
  (amitrix's restored dump; add `--adopt` to hand its objects to `t_amitrix_owner`); `--dry-run` shows the plan.
  The container is `SCOUT_PG_CONTAINER` or the site's `<prefix>-base-postgres-1`; the live `nova-scout-*` stack
  is refused.
- A stage build reads the tenant from `SCOUT_TENANT` / `SCOUT_SITE` and writes to `SCOUT_BUILD_OUT`. With neither
  set it is amitrix on pc and rewrites the committed `n8n/workflows/` exactly as before. For any other tenant no
  `NOVASCOUT_*` variable and no root `.env` is read (rule T7), and amitrix's identity in the shared templates and
  the Master Ref is replaced by the tenant's (`tenant.personalise`); `build_tenant.py` refuses a set that still
  carries it.
- The sync never writes `settings.site_state` (deploy/ does). For a clinical tenant other than amitrix it also
  re-signs the `niches` rows. Without `--tenant` every script behaves as before tenancy (amitrix's current stack).
- Tests: `python run_tests.py -k tenancy`.
