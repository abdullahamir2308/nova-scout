-- Control migration 002 -- the tenants registry: which tenants this site runs (docs/tenancy.md sections 5 and
-- 7). Written by deploy/scout.py new-tenant / remove-tenant from tenants/<id>/tenant.json; tenant.json stays
-- the authority, this is the site's record of what it provisioned (and where its n8n listens).

BEGIN;

CREATE TABLE IF NOT EXISTS tenants (
  tenant_id    text PRIMARY KEY CHECK (tenant_id ~ '^[a-z][a-z0-9]{2,19}$'),
  kind         text NOT NULL CHECK (kind IN ('operator', 'client')),
  display_name text NOT NULL,
  slot         integer NOT NULL UNIQUE CHECK (slot >= 0),
  dry          boolean NOT NULL,
  n8n_port     integer NOT NULL CHECK (n8n_port BETWEEN 1024 AND 65535),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT tenants_dry_id CHECK (dry = (tenant_id LIKE 'dry%'))
);

COMMENT ON TABLE tenants IS
  'Tenants provisioned on this site (deploy/scout.py). tenants/<id>/tenant.json is the authority.';

-- No grant to the dashboard's role scout_dash_auth: W5's 010 gives it site_lock and its own tables only (the
-- operator's tenant selector lists the tenants the dashboard's secrets file has a dash password for).
REVOKE ALL ON tenants FROM PUBLIC;

COMMIT;
