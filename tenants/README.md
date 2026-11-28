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
