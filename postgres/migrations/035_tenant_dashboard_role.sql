-- Migration 035 -- one dashboard role per tenant database (W2, docs/tenancy.md sections 7, 8c, 8d; 2026-11-28).
--
-- THE PROBLEM. Migration 033 creates the CLUSTER-wide login role `nova_dashboard` and grants it CONNECT on
-- whatever database it runs in. Replayed in db_a and db_b on one server, that one role could read both tenants.
--
-- THE FIX. This tenant's own reader, :dash_role (t_<id>_dash), gets exactly what 033 gave nova_dashboard --
-- the same role attributes, CONNECT on this database, USAGE on `metrics`, SELECT on its views, EXECUTE on the
-- `metrics_private` wrappers -- and CONNECT on no other database (revoked here if it ever had one). In a tenant
-- database (db_<id>) nova_dashboard loses every grant 033 gave it, so no role can CONNECT to two tenant
-- databases. The role nova_dashboard itself is not dropped: it is cluster-wide, and the pre-tenancy `novascout`
-- database still uses it.
--
-- amitrix BEFORE CUTOVER. Applied to the pre-tenancy `novascout` database (tenant amitrix only),
-- nova_dashboard keeps its grants -- today's dashboard/web/server.py and Grafana keep working -- and
-- t_amitrix_dash is added beside it. At cutover that database is restored as db_amitrix, where this migration
-- revokes nova_dashboard; the dashboard (W5) then connects as t_amitrix_dash.
--
-- OWNERSHIP. 033 must run as a superuser (CREATE ROLE), so its schemas, views and SECURITY DEFINER wrappers
-- belong to the superuser. When the tenant's tables belong to :owner_role (a database built by
-- postgres/migrate.py), they are handed to :owner_role: the views then read the tables as their owner, the
-- wrappers run as the tenant owner rather than as a superuser, and a later migration of `metrics` can run as
-- the owner. A restored legacy database whose tables still belong to someone else is left as it is.
--
-- Needs psql variables tenant_id, owner_role, dash_role (postgres/migrate.py sets them) and a superuser
-- (CREATE ROLE, GRANT on the database). No password here: migrate.py / deploy set it from
-- TENANT_<ID>_DB_DASH_PASSWORD; a NULL password never authenticates. Re-runnable.

\if :{?dash_role}
\else
  \echo 'migration 035 needs psql variables tenant_id, owner_role and dash_role: run it with postgres/migrate.py'
  DO $$ BEGIN RAISE EXCEPTION 'migration 035: psql variables tenant_id, owner_role, dash_role are not set'; END $$;
\endif

BEGIN;

SELECT set_config('scout.tenant_id', :'tenant_id', false),
       set_config('scout.owner_role', :'owner_role', false),
       set_config('scout.dash_role', :'dash_role', false);

DO $do$
DECLARE
  tid   text := current_setting('scout.tenant_id');
  owner text := current_setting('scout.owner_role');
  dash  text := current_setting('scout.dash_role');
  db    text := current_database();
  other text;
  obj   record;
BEGIN
  IF tid !~ '^[a-z][a-z0-9]{2,19}$' THEN
    RAISE EXCEPTION 'tenant_id %: not a tenant id (docs/tenancy.md section 2)', tid;
  END IF;
  IF owner <> 't_' || tid || '_owner' OR dash <> 't_' || tid || '_dash' THEN
    RAISE EXCEPTION 'owner_role % / dash_role %: must be t_%_owner / t_%_dash', owner, dash, tid, tid;
  END IF;
  IF NOT (db = 'db_' || tid OR (tid = 'amitrix' AND db = 'novascout')) THEN
    RAISE EXCEPTION 'database % is not tenant %''s (db_%, or novascout for amitrix before cutover)', db, tid, tid;
  END IF;
  IF to_regnamespace('metrics') IS NULL OR to_regnamespace('metrics_private') IS NULL THEN
    RAISE EXCEPTION 'schemas metrics / metrics_private are missing: migration 033 first';
  END IF;

  -- The role: what 033 gives nova_dashboard, under this tenant's name.
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = dash) THEN
    EXECUTE format('CREATE ROLE %I LOGIN', dash);
  END IF;
  EXECUTE format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS '
                 'CONNECTION LIMIT 5', dash);
  EXECUTE format('ALTER ROLE %I SET default_transaction_read_only = on', dash);
  EXECUTE format('ALTER ROLE %I SET statement_timeout = %L', dash, '15s');
  EXECUTE format('ALTER ROLE %I SET search_path = metrics', dash);

  -- CONNECT on this database only. PUBLIC has none here (033 revoked it; a database created later gets it
  -- back by default, so it is revoked again).
  EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', db);
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', db, dash);
  -- (amitrix's two names for its one database, novascout before cutover and db_amitrix after, never live
  -- in one cluster outside a test; neither takes the other's grant away.)
  FOR other IN SELECT datname FROM pg_database
                WHERE datname <> db
                  AND NOT (tid = 'amitrix' AND datname IN ('novascout', 'db_amitrix')) LOOP
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM %I', other, dash);
  END LOOP;

  -- Ownership of the metric layer (see OWNERSHIP above).
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = owner)
     AND (SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'public.leads'::regclass) = owner THEN
    EXECUTE format('ALTER SCHEMA metrics OWNER TO %I', owner);
    EXECUTE format('ALTER SCHEMA metrics_private OWNER TO %I', owner);
    FOR obj IN SELECT c.oid::regclass AS name, c.relkind FROM pg_class c
                WHERE c.relnamespace IN ('metrics'::regnamespace, 'metrics_private'::regnamespace)
                  AND c.relkind IN ('v', 'm', 'r') LOOP
      EXECUTE format('ALTER %s %s OWNER TO %I',
                     CASE obj.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END,
                     obj.name, owner);
    END LOOP;
    FOR obj IN SELECT p.oid::regprocedure AS name FROM pg_proc p
                WHERE p.pronamespace IN ('metrics'::regnamespace, 'metrics_private'::regnamespace) LOOP
      EXECUTE format('ALTER FUNCTION %s OWNER TO %I', obj.name, owner);
    END LOOP;
  END IF;

  -- nova_dashboard in a tenant database: nothing left.
  IF db <> 'novascout' AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nova_dashboard') THEN
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM nova_dashboard', db);
    REVOKE ALL ON ALL TABLES IN SCHEMA metrics FROM nova_dashboard;
    REVOKE ALL ON ALL FUNCTIONS IN SCHEMA metrics_private FROM nova_dashboard;
    REVOKE ALL ON SCHEMA metrics, metrics_private FROM nova_dashboard;
  END IF;
END
$do$;

-- The reader's grants (033's, under the tenant's own role).
SELECT format('GRANT USAGE ON SCHEMA metrics TO %I', current_setting('scout.dash_role')) \gexec
SELECT format('GRANT SELECT ON ALL TABLES IN SCHEMA metrics TO %I', current_setting('scout.dash_role')) \gexec
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA metrics_private FROM PUBLIC;
SELECT format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA metrics_private TO %I',
              current_setting('scout.dash_role')) \gexec

COMMIT;
