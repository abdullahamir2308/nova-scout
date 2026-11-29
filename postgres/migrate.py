"""Apply postgres/migrations/NNN_*.sql, in order, to one tenant's database (docs/tenancy.md section 8c).

    python postgres/migrate.py --tenant <id> [--site pc|cloud|sim] [--container C] [--db DB]
                               [--create] [--adopt] [--baseline [NNN]] [--set-passwords] [--dry-run]

  --create         create (if missing) the roles t_<id>_owner and t_<id>_dash and the database db_<id> owned by
                   t_<id>_owner; PUBLIC gets no CONNECT on it. Idempotent. --create-only: that, and stop.
  --adopt          an EXISTING database whose objects belong to someone else (amitrix's restored `novascout`
                   dump): hand every table, view, sequence, function and type in schemas public, metrics and
                   metrics_private to t_<id>_owner, and the database too. Needed once, before migrations run as
                   the owner.
  --baseline [NNN] mark 001..NNN (default 033, the last migration before tenancy) applied WITHOUT running them --
                   for a database that already has that schema. Refused on an empty database or one that already
                   has a migration history.
  --set-passwords  set the two roles' passwords from the tenant's secrets (TENANT_<ID>_DB_OWNER_PASSWORD,
                   _DB_DASH_PASSWORD; amitrix: the legacy dashboard password). Printed as lengths, never values.
  --legacy-superuser  run every migration as the superuser (amitrix's pre-tenancy `novascout`, before cutover:
                   everything there belongs to the superuser and is not to be re-owned yet).
  --dry-run        say what would run; change nothing (one read-only query for the history).

Every pending migration runs in ONE transaction together with its schema_migrations row (its own BEGIN;/COMMIT;
lines are dropped -- the runner owns the transaction), with psql variables tenant_id, owner_role and dash_role,
and ON_ERROR_STOP. It runs as the tenant owner (`SET ROLE t_<id>_owner`, so what it creates belongs to the
tenant) unless it needs a superuser: CREATE/ALTER ROLE, a grant ON DATABASE, pg_catalog's large-object
functions, CREATE EXTENSION (033 and 035 today). A file whose checksum differs from the one recorded when it was
applied is reported, never re-run.

The Postgres container: --container, else SCOUT_PG_CONTAINER, else the site's `<prefix>-base-postgres-1`. A
container of the pre-tenancy live stack (nova-scout-*) is refused unless --allow-legacy-container. The superuser:
SCOUT_PG_SUPERUSER (environment, then deploy/secrets/base.env), default `novascout`. For a tenant other than
amitrix nothing NOVASCOUT_* and no root .env value is read (rule T7).
"""
import argparse
import hashlib
import io
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
MIGRATIONS = os.path.join(HERE, "migrations")
sys.path.insert(0, REPO)
from tenants import tenant as T  # noqa: E402

BASELINE_DEFAULT = "033"
FILE_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
SUPERUSER_RE = re.compile(r"(?i)\b(CREATE|ALTER|DROP)\s+ROLE\b|\bON\s+DATABASE\b|\bpg_catalog\.lo_|"
                          r"\bCREATE\s+EXTENSION\b")
TXN_LINE = re.compile(r"(?im)^\s*(BEGIN|COMMIT)\s*;\s*$")
PASSWORD_RE = re.compile(r"^[A-Za-z0-9_-]{24,}$")


def migrations():
    out = []
    for f in sorted(os.listdir(MIGRATIONS)):
        m = FILE_RE.match(f)
        if m:
            out.append((m.group(1), f))
    versions = [v for v, _ in out]
    if len(set(versions)) != len(versions):
        raise SystemExit("two migrations share a number: %r" % versions)
    return out


def body_of(fname):
    with io.open(os.path.join(MIGRATIONS, fname), encoding="utf-8") as fh:
        src = fh.read().replace("\r\n", "\n")
    checksum = hashlib.sha256(src.encode("utf-8")).hexdigest()
    stripped = TXN_LINE.sub("", src)
    if re.search(r"(?im)^\s*(ROLLBACK|BEGIN|COMMIT)\b\s*;", stripped):
        raise SystemExit("%s holds transaction control the runner cannot strip safely" % fname)
    return stripped, checksum


def needs_superuser(sql):
    code = re.sub(r"--[^\n]*", "", sql)
    return bool(SUPERUSER_RE.search(code))


def superuser():
    v = os.environ.get("SCOUT_PG_SUPERUSER", "").strip()
    if not v:
        v = T.read_env_file(os.path.join(REPO, "deploy", "secrets", "base.env")).get("SCOUT_PG_SUPERUSER", "")
    return v.strip() or "novascout"


def default_container(site):
    v = os.environ.get("SCOUT_PG_CONTAINER", "").strip()
    if v:
        return v
    return "%s-base-postgres-1" % T.site_config(site)["prefix"]


class PG:
    def __init__(self, container, user):
        self.container, self.user = container, user

    def run(self, db, sql, variables=None, single=True, check=True):
        cmd = ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1",
               "-U", self.user, "-d", db]
        if single:
            cmd.append("-1")
        for k, v in (variables or {}).items():
            cmd += ["-v", "%s=%s" % (k, v)]
        p = subprocess.run(cmd, input=sql, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and p.returncode != 0:
            raise SystemExit("psql on %s/%s failed:\n%s" % (self.container, db, p.stderr.strip()))
        return p

    def value(self, db, sql):
        return self.run(db, sql, single=False).stdout.strip()


def q_ident(name):
    if not re.match(r"^[a-z_][a-z0-9_]*$", name):
        raise SystemExit("unsafe identifier %r" % name)
    return '"%s"' % name


def create(pg, names):
    owner, dash, db = names["owner"], names["dash"], names["data"]
    pg.run("postgres", """
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(o)s) THEN CREATE ROLE %(O)s LOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(d)s) THEN CREATE ROLE %(D)s LOGIN; END IF;
END $$;
ALTER ROLE %(O)s LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE %(D)s LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 5;
""" % {"o": "'%s'" % owner, "d": "'%s'" % dash, "O": q_ident(owner), "D": q_ident(dash)})
    if pg.value("postgres", "SELECT 1 FROM pg_database WHERE datname = '%s'" % db) != "1":
        pg.run("postgres", "CREATE DATABASE %s OWNER %s;" % (q_ident(db), q_ident(owner)), single=False)
        print("created database %s owned by %s" % (db, owner))
    pg.run("postgres", "ALTER DATABASE %s OWNER TO %s;\nREVOKE CONNECT, TEMPORARY ON DATABASE %s FROM PUBLIC;\n"
                       "GRANT CONNECT, TEMPORARY ON DATABASE %s TO %s;"
           % (q_ident(db), q_ident(owner), q_ident(db), q_ident(db), q_ident(owner)))
    print("roles %s, %s and database %s present; PUBLIC has no CONNECT on it" % (owner, dash, db))


ADOPT_SQL = r"""
DO $do$
DECLARE
  owner text := current_setting('scout.owner_role');
  r record;
  n int := 0;
BEGIN
  FOR r IN SELECT c.oid::regclass AS name, c.relkind FROM pg_class c
            WHERE c.relnamespace::regnamespace::text IN ('public', 'metrics', 'metrics_private')
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND pg_get_userbyid(c.relowner) <> owner LOOP
    EXECUTE format('ALTER %s %s OWNER TO %I',
                   CASE r.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                                  WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END, r.name, owner);
    n := n + 1;
  END LOOP;
  -- Sequences a column owns follow their table; only free-standing ones are changed here.
  FOR r IN SELECT c.oid::regclass AS name FROM pg_class c
            WHERE c.relnamespace::regnamespace::text IN ('public', 'metrics', 'metrics_private')
              AND c.relkind = 'S' AND pg_get_userbyid(c.relowner) <> owner
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('a', 'i')) LOOP
    EXECUTE format('ALTER SEQUENCE %s OWNER TO %I', r.name, owner);
    n := n + 1;
  END LOOP;
  FOR r IN SELECT p.oid::regprocedure AS name, p.prokind FROM pg_proc p
            WHERE p.pronamespace::regnamespace::text IN ('public', 'metrics', 'metrics_private')
              AND pg_get_userbyid(p.proowner) <> owner LOOP
    EXECUTE format('ALTER %s %s OWNER TO %I', CASE r.prokind WHEN 'p' THEN 'PROCEDURE' WHEN 'a' THEN 'AGGREGATE'
                                                              ELSE 'FUNCTION' END, r.name, owner);
    n := n + 1;
  END LOOP;
  FOR r IN SELECT t.oid::regtype AS name FROM pg_type t
            WHERE t.typnamespace::regnamespace::text IN ('public', 'metrics', 'metrics_private')
              AND t.typtype IN ('e', 'd', 'c', 'r')
              AND (t.typrelid = 0 OR (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c')
              AND pg_get_userbyid(t.typowner) <> owner LOOP
    EXECUTE format('ALTER TYPE %s OWNER TO %I', r.name, owner);
    n := n + 1;
  END LOOP;
  FOR r IN SELECT nspname FROM pg_namespace WHERE nspname IN ('metrics', 'metrics_private')
              AND pg_get_userbyid(nspowner) <> owner LOOP
    EXECUTE format('ALTER SCHEMA %I OWNER TO %I', r.nspname, owner);
    n := n + 1;
  END LOOP;
  EXECUTE format('ALTER DATABASE %I OWNER TO %I', current_database(), owner);
  RAISE NOTICE 'adopted % objects', n;
END
$do$;
"""

HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS public.schema_migrations (
  version    text PRIMARY KEY CHECK (version ~ '^[0-9]{3}$'),
  name       text NOT NULL,
  checksum   text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now(),
  applied_by text NOT NULL DEFAULT current_user,
  baseline   boolean NOT NULL DEFAULT false
);
COMMENT ON TABLE public.schema_migrations IS
  'Which postgres/migrations/NNN_*.sql this database has (postgres/migrate.py). checksum: sha256 of the file as '
  'applied, LF line endings. baseline = recorded by --baseline, not run (the schema was already there).';
"""


def history(pg, db):
    if pg.value(db, "SELECT to_regclass('public.schema_migrations') IS NOT NULL") != "t":
        return None
    rows = pg.value(db, "SELECT version || '|' || name || '|' || checksum || '|' || baseline "
                        "FROM schema_migrations ORDER BY version")
    out = {}
    for ln in rows.splitlines():
        v, name, cs, base = ln.split("|")
        out[v] = {"name": name, "checksum": cs, "baseline": base == "t"}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--site", choices=T.SITES)
    ap.add_argument("--container")
    ap.add_argument("--db", help="default db_<id>")
    ap.add_argument("--create", action="store_true")
    ap.add_argument("--create-only", action="store_true", help="--create, then stop (no migration runs)")
    ap.add_argument("--adopt", action="store_true")
    ap.add_argument("--baseline", nargs="?", const=BASELINE_DEFAULT)
    ap.add_argument("--set-passwords", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-legacy-container", action="store_true")
    ap.add_argument("--legacy-superuser", action="store_true",
                    help="run every migration as the superuser: the pre-tenancy novascout database, where the "
                         "superuser owns everything (amitrix before cutover)")
    a = ap.parse_args(argv)

    T.validate_id(a.tenant)
    site = a.site or T.current()[1]
    names = T.db_names(a.tenant)
    db = a.db or names["data"]
    container = a.container or default_container(site)
    if container.startswith("nova-scout-") and not a.allow_legacy_container:
        raise SystemExit("refusing container %s: that is the pre-tenancy live stack. Pass --allow-legacy-container "
                         "only if you mean it." % container)
    pg = PG(container, superuser())
    variables = {"tenant_id": a.tenant, "owner_role": names["owner"], "dash_role": names["dash"]}
    files = migrations()
    print("tenant %s: database %s in %s (superuser %s); owner %s, dashboard %s"
          % (a.tenant, db, container, pg.user, names["owner"], names["dash"]))

    if a.dry_run:
        exists = pg.run("postgres", "SELECT 1 FROM pg_database WHERE datname = '%s'" % db, single=False,
                        check=False)
        hist = history(pg, db) if exists.returncode == 0 and exists.stdout.strip() == "1" else None
        hist = hist or {}
        for v, f in files:
            body, cs = body_of(f)
            if v in hist:
                state = "applied" + (" (baseline)" if hist[v]["baseline"] else "")
                if hist[v]["checksum"] != cs and not hist[v]["baseline"]:
                    state += " -- CHECKSUM DIFFERS"
            elif a.baseline and v <= a.baseline:
                state = "would baseline"
            else:
                state = "would run as " + ("superuser" if needs_superuser(body) else names["owner"])
            print("  %s  %s" % (f, state))
        return 0

    if a.create or a.create_only:
        create(pg, names)
    if a.set_passwords:
        sec = T.secrets(a.tenant)
        for key, role in (("DB_OWNER_PASSWORD", names["owner"]), ("DB_DASH_PASSWORD", names["dash"])):
            pw = sec.get(key, "")
            if not pw:
                print("  %s: no TENANT_%s_%s -- password left as it is" % (role, a.tenant.upper(), key))
                continue
            if not PASSWORD_RE.match(pw):
                raise SystemExit("TENANT_%s_%s: at least 24 of [A-Za-z0-9_-] (docs/tenancy.md section 4)"
                                 % (a.tenant.upper(), key))
            # Through stdin, never argv (docker exec's arguments are visible in the container's process list).
            pg.run("postgres", "\\set pw '%s'\nALTER ROLE %s PASSWORD :'pw';\n" % (pw, q_ident(role)))
            print("  %s: password set (%d characters)" % (role, len(pw)))

    if a.create_only:
        return 0

    hist = history(pg, db)
    if a.baseline:  # every refusal before anything in the database changes
        if not FILE_RE.match(a.baseline + "_x.sql"):
            raise SystemExit("--baseline takes a migration number like 033")
        if hist:
            raise SystemExit("refusing --baseline: %s already has a migration history (%d rows)" % (db, len(hist)))
        if pg.value(db, "SELECT to_regclass('public.leads') IS NOT NULL AND to_regclass('public.settings') "
                        "IS NOT NULL") != "t":
            raise SystemExit("refusing --baseline: %s has no leads/settings tables -- it is not an existing Scout "
                             "database (run the migrations instead)" % db)
        if a.baseline >= "033" and pg.value(db, "SELECT to_regnamespace('metrics') IS NOT NULL") != "t":
            raise SystemExit("refusing --baseline %s: schema metrics (migration 033) is missing" % a.baseline)

    pg.run(db, HISTORY_SQL)
    pg.run(db, "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '%s') THEN "
               "EXECUTE 'ALTER TABLE public.schema_migrations OWNER TO %s'; END IF; END $$;"
           % (names["owner"], q_ident(names["owner"])))
    if a.adopt:
        pg.run(db, "SELECT set_config('scout.owner_role', :'owner_role', false);\n" + ADOPT_SQL, variables)
        print("adopted: every object in public, metrics, metrics_private now belongs to %s" % names["owner"])
    if a.baseline:
        rows = []
        for v, f in files:
            if v <= a.baseline:
                rows.append("('%s', '%s', '%s', true)" % (v, f, body_of(f)[1]))
        pg.run(db, "INSERT INTO schema_migrations (version, name, checksum, baseline) VALUES\n  "
                   + ",\n  ".join(rows) + ";")
        print("baselined %d migrations (001..%s) without running them" % (len(rows), a.baseline))
    hist = history(pg, db) or {}

    owner_exists = pg.value("postgres", "SELECT 1 FROM pg_roles WHERE rolname = '%s'" % names["owner"]) == "1"
    ran = 0
    for v, f in files:
        body, cs = body_of(f)
        if v in hist:
            if hist[v]["checksum"] != cs and not hist[v]["baseline"]:
                print("  WARNING %s changed since it was applied (recorded %s..., now %s...) -- not re-run"
                      % (f, hist[v]["checksum"][:12], cs[:12]))
            continue
        su = needs_superuser(body) or a.legacy_superuser
        if not su and not owner_exists:
            raise SystemExit("role %s does not exist: run with --create" % names["owner"])
        prefix = "" if su else "SET ROLE %s;\n" % q_ident(names["owner"])
        record = ("\nRESET ROLE;\nINSERT INTO public.schema_migrations (version, name, checksum) "
                  "VALUES ('%s', '%s', '%s');\n" % (v, f, cs))
        p = pg.run(db, prefix + body + record, variables, check=False)
        if p.returncode != 0:
            raise SystemExit("%s FAILED (rolled back, nothing recorded):\n%s" % (f, p.stderr.strip()[-4000:]))
        print("  applied %s as %s" % (f, "superuser" if su else names["owner"]))
        ran += 1
    print("%s: %d applied now, %d in history, latest %s" % (db, ran, len(history(pg, db)), files[-1][0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
