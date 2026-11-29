-- Migration 034 -- per-tenant runtime settings (W2, docs/tenancy.md section 5 "DB-side naming", 2026-11-28).
--
-- Each tenant has its own database (db_<id>), so "per tenant" is simply more keys in that database's
-- `settings` table (migration 008). This widens the key CHECK (008/014/019 listed the keys) to the frozen list
-- and gives every new key a shape CHECK, so a bad value is refused by the table, not discovered by a workflow.
--
-- Written by n8n/sendtrack/sync_settings.py --tenant <id> from tenants/<id>/tenant.json and the tenant's
-- secrets -- EXCEPT site_state, which only deploy/ writes (section 6: Send, Follow-Ups, Send Reply, the Reply
-- Assistant and the Daily Digest refuse to send unless it is 'active'; a missing row refuses). Nothing is
-- seeded here: a missing row means what each reader says it means (W3: site_state missing = not active).
--
-- A CHECK's OR/AND is not evaluated left to right in Postgres, so a cast sits behind a CASE.
--
-- Existing keys and their rows are untouched: operator_email (008), auto_approve_email (014, seeded 'true'),
-- site_lookup_monthly_cap_usd (019, seeded '20'). No psql variables: safe to apply to the pre-tenancy
-- `novascout` database as well as to a db_<id>. Re-runnable.
BEGIN;

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_key_check;
ALTER TABLE settings ADD CONSTRAINT settings_key_check
  CHECK (key IN ('operator_email', 'auto_approve_email', 'site_lookup_monthly_cap_usd',
                 'tenant_id', 'tenant_kind', 'mailbox_address', 'opt_out_enabled', 'opt_out_text',
                 'daily_cap', 'warmup_start', 'model_source',
                 'gpu_backlog_threshold', 'gpu_backlog_max_age_days', 'gpu_probe_timeout_s',
                 'site_state'));

-- The tenant id rule of section 2 (also the db_<id> suffix).
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_tenant_id_shape;
ALTER TABLE settings ADD CONSTRAINT settings_tenant_id_shape
  CHECK (key <> 'tenant_id' OR value ~ '^[a-z][a-z0-9]{2,19}$');

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_tenant_kind_shape;
ALTER TABLE settings ADD CONSTRAINT settings_tenant_kind_shape
  CHECK (key <> 'tenant_kind' OR value IN ('operator', 'client'));

-- The outreach mailbox, in the shape operator_email has (008): one bare, lower-cased address.
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_mailbox_address_shape;
ALTER TABLE settings ADD CONSTRAINT settings_mailbox_address_shape
  CHECK (key <> 'mailbox_address'
         OR (value = lower(value) AND value ~ '^[^[:space:]@<>(),;:"'']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'));

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_opt_out_enabled_shape;
ALTER TABLE settings ADD CONSTRAINT settings_opt_out_enabled_shape
  CHECK (key <> 'opt_out_enabled' OR value IN ('true', 'false'));

-- Section 8e: the line is the body's last line, compared exactly -- so one line, no surrounding space.
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_opt_out_text_shape;
ALTER TABLE settings ADD CONSTRAINT settings_opt_out_text_shape
  CHECK (key <> 'opt_out_text'
         OR (length(value) BETWEEN 10 AND 300 AND value !~ '[\r\n]' AND value = btrim(value)));

-- The hard ceiling after warm-up; never above Section 5's week-5 ceiling (50).
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_daily_cap_shape;
ALTER TABLE settings ADD CONSTRAINT settings_daily_cap_shape
  CHECK (CASE WHEN key <> 'daily_cap' THEN true
              WHEN value ~ '^[0-9]{1,2}$' THEN value::int BETWEEN 1 AND 50 ELSE false END);

-- A pinned warm-up start date; no row = the warm-up starts at the mailbox's first external send.
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_warmup_start_shape;
ALTER TABLE settings ADD CONSTRAINT settings_warmup_start_shape
  CHECK (key <> 'warmup_start' OR value ~ '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$');

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_model_source_shape;
ALTER TABLE settings ADD CONSTRAINT settings_model_source_shape
  CHECK (key <> 'model_source' OR value IN ('local', 'api'));

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_gpu_backlog_threshold_shape;
ALTER TABLE settings ADD CONSTRAINT settings_gpu_backlog_threshold_shape
  CHECK (key <> 'gpu_backlog_threshold' OR value ~ '^[1-9][0-9]{0,5}$');

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_gpu_backlog_max_age_days_shape;
ALTER TABLE settings ADD CONSTRAINT settings_gpu_backlog_max_age_days_shape
  CHECK (key <> 'gpu_backlog_max_age_days' OR value ~ '^[1-9][0-9]{0,2}$');

ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_gpu_probe_timeout_s_shape;
ALTER TABLE settings ADD CONSTRAINT settings_gpu_probe_timeout_s_shape
  CHECK (CASE WHEN key <> 'gpu_probe_timeout_s' THEN true
              WHEN value ~ '^[0-9]{1,2}$' THEN value::int BETWEEN 1 AND 30 ELSE false END);

-- Section 6: active | standby (and paused, mid-switch: neither site sends). Senders treat anything but
-- 'active', and a missing row, as "do not send".
ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_site_state_shape;
ALTER TABLE settings ADD CONSTRAINT settings_site_state_shape
  CHECK (key <> 'site_state' OR value IN ('active', 'standby', 'paused'));

COMMENT ON TABLE settings IS
  'Runtime settings of this tenant''s workflows (migrations 008, 014, 019, 034). Written by '
  'n8n/sendtrack/sync_settings.py --tenant <id> from tenants/<id>/tenant.json and its secrets, except site_state '
  '(deploy/ only). operator_email: where notifications go and the only accepted sender of operator commands; '
  'a message sent only to it does not count toward the warm-up ceiling. Never baked into workflow JSON.';

COMMIT;
