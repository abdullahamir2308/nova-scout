-- 010 (control DB `scout_control`, W5): the dashboard's users, sessions and login attempts.
-- docs/tenancy.md sections 7 and 8d; dashboard/README.md; dashboard/web/server.py (tenants mode).
--
-- Apply AFTER W1's 001-009 (which create site_lock), in database scout_control, as the superuser:
--     psql -v ON_ERROR_STOP=1 -d scout_control -f postgres/control/010_dashboard_auth.sql
-- Re-runnable. No password here: deploy/ sets scout_dash_auth's from SCOUT_DASH_AUTH_PASSWORD (a NULL
-- password never authenticates, so until then the dashboard simply cannot sign anyone in).
--
-- THE ROLE scout_dash_auth (the dashboard's only control-DB login):
--   dashboard_users     SELECT only           (users are written by dashboard/manage_users.py as scout_control)
--   dashboard_sessions  SELECT/INSERT/UPDATE/DELETE
--   login_attempts      SELECT/INSERT/DELETE
--   site_lock           SELECT only           (the standby banner)
--   nothing else; CONNECT on scout_control only.
--
-- A client's session can only ever name the client's own tenant: the trigger below refuses an insert or
-- update of a session whose tenant is not its user's (the server never tries; this is the second lock).

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'scout_dash_auth') THEN
    CREATE ROLE scout_dash_auth LOGIN;
  END IF;
END $$;
ALTER ROLE scout_dash_auth LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS
  CONNECTION LIMIT 5;
ALTER ROLE scout_dash_auth SET statement_timeout = '5s';
ALTER ROLE scout_dash_auth SET search_path = public;

REVOKE CONNECT, TEMPORARY ON DATABASE scout_control FROM PUBLIC;
GRANT CONNECT ON DATABASE scout_control TO scout_dash_auth;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO scout_dash_auth;

CREATE TABLE IF NOT EXISTS dashboard_users (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  email           text NOT NULL UNIQUE CHECK (email = lower(btrim(email)) AND email LIKE '%_@_%' AND length(email) <= 254),
  password_hash   text NOT NULL CHECK (password_hash ~ '^scrypt\$[0-9]+\$[0-9]+\$[0-9]+\$[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+$'),
  -- NULL = the operator (may switch tenants); otherwise the one tenant this login reads (docs/tenancy.md s2)
  tenant_id       text CHECK (tenant_id IS NULL OR tenant_id ~ '^[a-z][a-z0-9]{2,19}$'),
  disabled        boolean NOT NULL DEFAULT false,
  created_at      timestamptz NOT NULL DEFAULT now(),
  password_set_at timestamptz NOT NULL DEFAULT now(),
  note            text
);

CREATE TABLE IF NOT EXISTS dashboard_sessions (
  token_hash   text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),   -- HMAC of the cookie, never the cookie
  user_id      bigint NOT NULL REFERENCES dashboard_users (id) ON DELETE CASCADE,
  tenant_id    text CHECK (tenant_id IS NULL OR tenant_id ~ '^[a-z][a-z0-9]{2,19}$'),
  ip           text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS dashboard_sessions_user ON dashboard_sessions (user_id);
CREATE INDEX IF NOT EXISTS dashboard_sessions_expires ON dashboard_sessions (expires_at);

CREATE TABLE IF NOT EXISTS login_attempts (
  id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at    timestamptz NOT NULL DEFAULT now(),
  ip    text NOT NULL,
  email text NOT NULL,
  ok    boolean NOT NULL
);
CREATE INDEX IF NOT EXISTS login_attempts_ip ON login_attempts (ip, at);
CREATE INDEX IF NOT EXISTS login_attempts_email ON login_attempts (email, at);

CREATE OR REPLACE FUNCTION dashboard_session_tenant_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  owner_tenant text;
BEGIN
  SELECT u.tenant_id INTO owner_tenant FROM dashboard_users u WHERE u.id = NEW.user_id;
  IF owner_tenant IS NOT NULL AND NEW.tenant_id IS DISTINCT FROM owner_tenant THEN
    RAISE EXCEPTION 'a client session reads its own tenant only (user %, tenant %)', NEW.user_id, NEW.tenant_id
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS dashboard_session_tenant_guard ON dashboard_sessions;
CREATE TRIGGER dashboard_session_tenant_guard BEFORE INSERT OR UPDATE ON dashboard_sessions
  FOR EACH ROW EXECUTE FUNCTION dashboard_session_tenant_guard();

-- Owner: scout_control (W1's control role), when it exists; manage_users.py writes users as that role.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'scout_control') THEN
    ALTER TABLE dashboard_users OWNER TO scout_control;
    ALTER TABLE dashboard_sessions OWNER TO scout_control;
    ALTER TABLE login_attempts OWNER TO scout_control;
    ALTER FUNCTION dashboard_session_tenant_guard() OWNER TO scout_control;
  END IF;
END $$;

REVOKE ALL ON dashboard_users, dashboard_sessions, login_attempts FROM PUBLIC;
REVOKE ALL ON dashboard_users, dashboard_sessions, login_attempts FROM scout_dash_auth;
GRANT SELECT ON dashboard_users TO scout_dash_auth;
GRANT SELECT, INSERT, UPDATE, DELETE ON dashboard_sessions TO scout_dash_auth;
GRANT SELECT, INSERT, DELETE ON login_attempts TO scout_dash_auth;
REVOKE EXECUTE ON FUNCTION dashboard_session_tenant_guard() FROM PUBLIC;

DO $$
BEGIN
  IF to_regclass('public.site_lock') IS NULL THEN
    RAISE EXCEPTION 'site_lock is missing: apply W1''s control migrations 001-009 first';
  END IF;
END $$;
REVOKE ALL ON site_lock FROM scout_dash_auth;
GRANT SELECT ON site_lock TO scout_dash_auth;
