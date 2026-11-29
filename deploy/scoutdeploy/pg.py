"""Postgres on a site, through `docker exec` into its postgres container (local socket, as the superuser), so the
same code works on this PC and, with DOCKER_HOST=ssh://..., on the server. SQL always goes in on stdin --
passwords never appear in a command line.
"""
import base64
import hashlib
import hmac
import json
import re

from . import sites
from .common import DeployError, clean_env, log

IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def ident(name):
    if not IDENT.match(name):
        raise DeployError("not a safe identifier: %r" % name)
    return name


def lit(value):
    """A SQL string literal. Our values are generated tokens or ids; quotes are doubled regardless."""
    return "'" + str(value).replace("'", "''") + "'"


class Pg(object):
    def __init__(self, site, cfg=None, superuser=None):
        from .generate import base_secrets
        self.site = site
        self.cfg = cfg or sites.config(site)
        self.container = sites.pg_container(self.cfg)
        self.superuser = superuser or base_secrets(site)["SCOUT_PG_SUPERUSER"]

    def psql(self, sql, db="postgres", check=True, timeout=600, csv=False):
        args = ["exec", "-i", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", self.superuser,
                "-d", db] + (["--csv"] if csv else ["-At", "-F", "\t"])
        p = sites.docker(self.site, args, input=sql, check=False, timeout=timeout)
        if check and p.returncode != 0:
            raise DeployError("psql on %s/%s failed: %s" % (self.site, db, p.stderr.strip()[-1200:]))
        return p

    def rows(self, sql, db="postgres"):
        out = self.psql(sql, db=db).stdout
        return [ln.split("\t") for ln in out.splitlines() if ln != ""]

    def scalar(self, sql, db="postgres"):
        r = self.rows(sql, db=db)
        return r[0][0] if r else None

    def ready(self):
        p = sites.docker(self.site, ["exec", self.container, "pg_isready", "-U", self.superuser, "-d", "postgres"],
                         check=False, timeout=20)
        return p.returncode == 0

    # -------------------------------------------------------------------------------------------------
    def db_exists(self, name):
        return self.scalar("SELECT 1 FROM pg_database WHERE datname = %s;" % lit(name)) == "1"

    def role_password_matches(self, role, password):
        h = self.scalar("SELECT rolpassword FROM pg_authid WHERE rolname = %s;" % lit(role))
        return bool(h) and scram_verify(h, password)

    def ensure_role(self, role, password, attrs="LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                                                "NOBYPASSRLS", settings=None):
        """Create or align a login role. Changes nothing when it already is as asked (password checked against
        its SCRAM verifier, not reset). Returns a list of what it changed."""
        ident(role)
        changed = []
        exists = self.scalar("SELECT 1 FROM pg_roles WHERE rolname = %s;" % lit(role)) == "1"
        if not exists:
            self.psql("CREATE ROLE %s %s PASSWORD %s;" % (role, attrs, lit(password)))
            changed.append("created role " + role)
        else:
            want = {a.upper() for a in attrs.split()}
            have = self.rows("SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
                             "rolbypassrls, rolinherit FROM pg_roles WHERE rolname = %s;" % lit(role))[0]
            flags = dict(zip(("LOGIN", "SUPERUSER", "CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS",
                              "INHERIT"), (x == "t" for x in have)))
            drift = [a for a in want if (a.startswith("NO") and flags.get(a[2:], False)) or
                     (not a.startswith("NO") and a in flags and not flags[a])]
            if drift:
                self.psql("ALTER ROLE %s %s;" % (role, attrs))
                changed.append("aligned attributes of " + role)
            if not self.role_password_matches(role, password):
                self.psql("ALTER ROLE %s PASSWORD %s;" % (role, lit(password)))
                changed.append("set password of " + role)
        have_set = {r[0] for r in self.rows(
            "SELECT unnest(setconfig) FROM pg_db_role_setting WHERE setdatabase = 0 AND setrole = "
            "(SELECT oid FROM pg_roles WHERE rolname = %s);" % lit(role))}
        for k, v in (settings or {}).items():
            if "%s=%s" % (k, v) not in have_set:
                self.psql("ALTER ROLE %s SET %s = %s;" % (role, k, lit(v)))
                changed.append("set %s of %s" % (k, role))
        return changed

    def ensure_db(self, name, owner, connect=()):
        """A database owned by `owner`, CONNECT revoked from PUBLIC and granted only to `connect` roles."""
        ident(name)
        ident(owner)
        changed = []
        if not self.db_exists(name):
            self.psql("CREATE DATABASE %s OWNER %s;" % (name, owner))
            changed.append("created database " + name)
        elif self.scalar("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s;" % lit(name)) != owner:
            self.psql("ALTER DATABASE %s OWNER TO %s;" % (name, owner))
            changed.append("owner of %s -> %s" % (name, owner))
        acl = self.scalar("SELECT coalesce(datacl::text, '') FROM pg_database WHERE datname = %s;" % lit(name)) or ""
        want = set([owner] + list(connect))
        # PUBLIC appears in an ACL as "=Tc/owner" (an empty grantee); anything else we did not grant is extra.
        grantees = set(re.findall(r"[{,]\"?([^=,\"{}]*)=", acl))
        if "" in grantees or not acl or not want <= grantees or grantees - want - {""}:
            stmts = ["REVOKE ALL ON DATABASE %s FROM PUBLIC;" % name]
            for g in sorted(grantees - want - {""}):
                if IDENT.match(g):
                    stmts.append("REVOKE ALL ON DATABASE %s FROM %s;" % (name, g))
            for r in sorted(want):
                stmts.append("GRANT CONNECT, TEMPORARY ON DATABASE %s TO %s;" % (name, ident(r)) if r == owner
                             else "GRANT CONNECT ON DATABASE %s TO %s;" % (name, ident(r)))
            self.psql("\n".join(stmts))
            changed.append("CONNECT on %s limited to %s" % (name, ", ".join(sorted(want))))
        return changed

    def revoke_public_connect(self, name):
        acl = self.scalar("SELECT coalesce(datacl::text, '') FROM pg_database WHERE datname = %s;" % lit(name)) or ""
        # NULL ACL = the default (PUBLIC may connect); "=Tc/owner" = PUBLIC with CONNECT (c).
        if not acl or re.search(r"[{,]=[A-Za-z*]*c[A-Za-z*]*/", acl):
            self.psql("REVOKE CONNECT ON DATABASE %s FROM PUBLIC;" % ident(name))
            return ["CONNECT on %s revoked from PUBLIC" % name]
        return []

    def terminate(self, db):
        self.psql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> "
                  "pg_backend_pid();" % lit(db))

    def drop_db(self, name):
        if self.db_exists(name):
            self.terminate(name)
            self.psql("DROP DATABASE %s;" % ident(name))
            return True
        return False

    def drop_role(self, role):
        if self.scalar("SELECT 1 FROM pg_roles WHERE rolname = %s;" % lit(role)) == "1":
            self.psql("DROP ROLE %s;" % ident(role))
            return True
        return False

    COUNT_SQL = ("SELECT format('SELECT %L, count(*) FROM %I.%I', n.nspname || '.' || c.relname, n.nspname, "
                 "c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN "
                 "('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE "
                 "'pg_toast%' ORDER BY 1;")

    def table_counts(self, db):
        """{schema.table: exact row count} of every ordinary table but the system schemas."""
        stmts = [r[0] for r in self.rows(self.COUNT_SQL, db=db)]
        if not stmts:
            return {}
        out = {}
        for ln in self.rows(" UNION ALL ".join(stmts) + ";", db=db):
            out[ln[0]] = int(ln[1])
        return out

    # -------------------------------------------------------------------------------------------------
    def dump_with_counts(self, db, path):
        """pg_dump -Fc of `db` AND the exact row count of every table, both of ONE snapshot. A live n8n keeps
        writing executions while a dump runs (imaphealth0001 stays published even mid-switch), so counts taken
        before or after the dump need not match it; here one psql session holds a REPEATABLE READ transaction,
        exports its snapshot, counts inside it, and pg_dump --snapshot dumps exactly that snapshot.
        Returns (bytes, {schema.table: count})."""
        import subprocess
        args = ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-At", "-F",
                "\t", "-U", self.superuser, "-d", db]
        p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=clean_env(docker_host=sites.docker_host(self.site)), encoding="utf-8",
                             errors="replace", bufsize=1)
        seq = [0]

        def ask(sql):
            seq[0] += 1
            marker = "__scout_snapshot_end_%d__" % seq[0]
            p.stdin.write("%s\nSELECT '%s';\n" % (sql, marker))
            p.stdin.flush()
            out = []
            while True:
                ln = p.stdout.readline()
                if ln == "":
                    raise DeployError("psql on %s/%s ended: %s" % (self.site, db, p.stderr.read()[-800:]))
                ln = ln.rstrip("\r\n")
                if ln == marker:
                    return out
                out.append(ln)
        try:
            ask("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
            snap = ask("SELECT pg_export_snapshot();")[0]
            stmts = ask(self.COUNT_SQL)
            counts = {}
            if stmts:
                for ln in ask(" UNION ALL ".join(stmts) + ";"):
                    k, v = ln.split("\t")
                    counts[k] = int(v)
            size = self.dump(db, path, snapshot=snap)
            ask("COMMIT;")
        finally:
            try:
                p.stdin.close()
                p.wait(timeout=60)
            except Exception:  # noqa: BLE001
                p.kill()
        return size, counts

    def dump(self, db, path, snapshot=None):
        """pg_dump -Fc of `db` to a local file (streamed out of the container)."""
        snap = ["--snapshot=" + snapshot] if snapshot else []
        p = sites.docker(self.site, ["exec", self.container, "pg_dump", "-U", self.superuser, "-Fc"] + snap +
                         ["-d", db], binary=True, check=False, timeout=3600)
        if p.returncode != 0 or not p.stdout.startswith(b"PGDMP"):
            raise DeployError("pg_dump of %s on %s failed: %s" % (db, self.site, p.stderr.decode("utf-8",
                                                                                                  "replace")[-800:]))
        with open(path, "wb") as fh:
            fh.write(p.stdout)
        return len(p.stdout)

    def restore(self, path, db):
        """pg_restore a -Fc file into the (existing, empty) database `db`, keeping the dump's owners and grants
        (the same tenant roles exist on every site)."""
        with open(path, "rb") as fh:
            data = fh.read()
        p = sites.docker(self.site, ["exec", "-i", self.container, "pg_restore", "-U", self.superuser,
                                     "--exit-on-error", "--no-comments", "-d", db], input=data, binary=True,
                         check=False, timeout=3600)
        if p.returncode != 0:
            raise DeployError("pg_restore into %s on %s failed: %s" % (db, self.site,
                                                                       p.stderr.decode("utf-8", "replace")[-1500:]))


def scram_verify(verifier, password):
    """True when `password` matches a Postgres SCRAM-SHA-256 verifier (RFC 5802/7677): lets ensure_role leave a
    correct password alone, so a second run changes nothing."""
    m = re.match(r"^SCRAM-SHA-256\$(\d+):([^$]+)\$([^:]+):(.+)$", verifier or "")
    if not m:
        return False
    iters, salt, stored = int(m.group(1)), base64.b64decode(m.group(2)), base64.b64decode(m.group(3))
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    return hmac.compare_digest(hashlib.sha256(client_key).digest(), stored)


def to_json(x):
    return json.dumps(x, sort_keys=True)
