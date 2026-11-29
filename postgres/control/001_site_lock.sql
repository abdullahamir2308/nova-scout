-- Control migration 001 -- the active-site lock (docs/tenancy.md section 6; docs/CLOUD_PLAN.md section 4a).
--
-- Database scout_control, one per site. Applied by deploy/scout.py (scoutdeploy/control.py) as the owner role
-- scout_control, in file order, each file once (control_migrations). W1 owns 001-009, W5 010-019.
--
-- ONE ROW, this site's own. state:
--   active   this site sends, follows up, watches the mailbox (tenant.workflows.published is published);
--   standby  SENDING_SET and PIPELINE_SET unpublished on every tenant (deploy/ enforces it, and writes
--            settings.site_state = 'standby' into every tenant database, which W3's guards read);
--   paused   mid-switch or after a failed one: neither site sends.
-- epoch: incremented on both sites by every switch. A site whose epoch is behind its peer's is standby by
-- definition, whatever its state says (a server restored from an old snapshot cannot think itself active).
-- Every change is copied into site_lock_history by a trigger, so "never both active" can be audited.

BEGIN;

CREATE TABLE IF NOT EXISTS site_lock (
  site       text PRIMARY KEY CHECK (site IN ('pc', 'cloud', 'sim')),
  state      text NOT NULL CHECK (state IN ('active', 'standby', 'paused')),
  epoch      bigint NOT NULL DEFAULT 0 CHECK (epoch >= 0),
  peer       text,
  changed_at timestamptz NOT NULL DEFAULT now(),
  changed_by text,
  note       text
);

-- Exactly one row: this site's.
CREATE UNIQUE INDEX IF NOT EXISTS site_lock_one_row ON site_lock ((true));

CREATE TABLE IF NOT EXISTS site_lock_history (
  id         bigserial PRIMARY KEY,
  site       text NOT NULL,
  state      text NOT NULL,
  epoch      bigint NOT NULL,
  peer       text,
  changed_at timestamptz NOT NULL,
  changed_by text,
  note       text,
  logged_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION site_lock_log() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO site_lock_history (site, state, epoch, peer, changed_at, changed_by, note)
  VALUES (NEW.site, NEW.state, NEW.epoch, NEW.peer, NEW.changed_at, NEW.changed_by, NEW.note);
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS site_lock_log ON site_lock;
CREATE TRIGGER site_lock_log AFTER INSERT OR UPDATE ON site_lock FOR EACH ROW EXECUTE FUNCTION site_lock_log();

-- The epoch never goes backwards.
CREATE OR REPLACE FUNCTION site_lock_epoch_forward() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.epoch < OLD.epoch THEN
    RAISE EXCEPTION 'site_lock.epoch may not go backwards (% -> %)', OLD.epoch, NEW.epoch;
  END IF;
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS site_lock_epoch_forward ON site_lock;
CREATE TRIGGER site_lock_epoch_forward BEFORE UPDATE ON site_lock FOR EACH ROW
  EXECUTE FUNCTION site_lock_epoch_forward();

COMMENT ON TABLE site_lock IS
  'The active-site lock (docs/tenancy.md section 6). One row: this site. Written only by deploy/scout.py.';

-- The dashboard shows "this site is standby" from it (W5): read-only.
GRANT SELECT ON site_lock TO scout_dash_auth;

COMMIT;
