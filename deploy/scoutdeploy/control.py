"""The control database scout_control of a site: its roles, its migrations (postgres/control/NNN_*.sql), the
active-site lock and the tenants registry (docs/tenancy.md sections 6, 7, 8c)."""
import hashlib
import io
import os

from .common import REPO, DeployError, log
from .pg import Pg, ident, lit

CONTROL_DB = "scout_control"
OWNER = "scout_control"
DASH = "scout_dash_auth"
MIGRATIONS = os.path.join(REPO, "postgres", "control")
STATES = ("active", "standby", "paused")


def ensure(pg, base_secrets):
    """Roles, database and every control migration. Idempotent; returns what it changed."""
    changed = []
    changed += pg.ensure_role(OWNER, base_secrets["SCOUT_CONTROL_DB_PASSWORD"])
    # The dashboard's control role: created here with its password (SCOUT_DASH_AUTH_PASSWORD) so 001/002 can
    # grant to it; W5's 010 then sets its attributes (NOINHERIT, CONNECTION LIMIT, statement_timeout).
    changed += pg.ensure_role(DASH, base_secrets["SCOUT_DASH_AUTH_PASSWORD"])
    changed += pg.ensure_db(CONTROL_DB, OWNER, connect=(DASH,))
    # The maintenance database: no tenant or dashboard role has any business in it.
    changed += pg.revoke_public_connect("postgres")
    changed += migrate(pg)
    return changed


def migrate(pg):
    pg.psql("SET ROLE %s;\nCREATE TABLE IF NOT EXISTS control_migrations (name text PRIMARY KEY, sha256 text NOT "
            "NULL, applied_at timestamptz NOT NULL DEFAULT now());" % OWNER, db=CONTROL_DB)
    done = dict(pg.rows("SELECT name, sha256 FROM control_migrations;", db=CONTROL_DB))
    changed = []
    for name in sorted(os.listdir(MIGRATIONS)):
        if not name.endswith(".sql") or not name[:3].isdigit():
            continue
        with io.open(os.path.join(MIGRATIONS, name), encoding="utf-8") as fh:
            sql = fh.read()          # universal newlines: CRLF (a Windows checkout) reads as LF, same sha256
        sha = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        if name in done:
            if done[name] != sha:
                log("WARN control migration %s changed since it was applied (not re-applied)" % name)
            continue
        # W1's 001-009 run as the owner (they create its tables); W5's 010-019 are applied "as the superuser"
        # (010 alters role scout_dash_auth and the database's grants, then hands its tables to scout_control).
        as_role = "SET ROLE %s;" % OWNER if int(name[:3]) <= 9 else "RESET ROLE;"
        pg.psql("%s\n%s\nRESET ROLE;\nINSERT INTO control_migrations (name, sha256) VALUES (%s, %s);"
                % (as_role, sql, lit(name), lit(sha)), db=CONTROL_DB)
        changed.append("control migration " + name)
    return changed


# ---------------------------------------------------------------------------------------------------------
# the lock
# ---------------------------------------------------------------------------------------------------------
def get_lock(pg):
    r = pg.rows("SELECT site, state, epoch, coalesce(peer,''), changed_at, coalesce(changed_by,''), "
                "coalesce(note,'') FROM site_lock;", db=CONTROL_DB)
    if not r:
        return None
    s = r[0]
    return {"site": s[0], "state": s[1], "epoch": int(s[2]), "peer": s[3], "changed_at": s[4],
            "changed_by": s[5], "note": s[6]}


def init_lock(pg, state, peer, note):
    """Create this site's row if missing (never overwrites one)."""
    if state not in STATES:
        raise DeployError("bad state %r" % state)
    if get_lock(pg) is None:
        pg.psql("INSERT INTO site_lock (site, state, epoch, peer, changed_by, note) VALUES (%s, %s, 0, %s, %s, %s) "
                "ON CONFLICT DO NOTHING;" % (lit(pg.site), lit(state), lit(peer), lit("deploy/init"), lit(note)),
                db=CONTROL_DB)
        return ["site_lock %s initialised %s" % (pg.site, state)]
    return []


def set_lock(pg, state, epoch=None, peer=None, by="deploy", note=""):
    if state not in STATES:
        raise DeployError("bad state %r" % state)
    cur = get_lock(pg)
    if cur is None:
        raise DeployError("site %s has no site_lock row" % pg.site)
    epoch = cur["epoch"] if epoch is None else int(epoch)
    pg.psql("UPDATE site_lock SET state = %s, epoch = %d, peer = %s, changed_at = clock_timestamp(), changed_by = %s, "
            "note = %s;" % (lit(state), epoch, lit(peer if peer is not None else cur["peer"]), lit(by), lit(note)),
            db=CONTROL_DB)
    return get_lock(pg)


def history(pg):
    return pg.rows("SELECT site, state, epoch, logged_at FROM site_lock_history ORDER BY id;", db=CONTROL_DB)


# ---------------------------------------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------------------------------------
def register(pg, t, n8n_port, dry):
    sql = ("INSERT INTO tenants (tenant_id, kind, display_name, slot, dry, n8n_port) VALUES (%s, %s, %s, %d, %s, %d) "
           "ON CONFLICT (tenant_id) DO UPDATE SET kind = EXCLUDED.kind, display_name = EXCLUDED.display_name, "
           "slot = EXCLUDED.slot, dry = EXCLUDED.dry, n8n_port = EXCLUDED.n8n_port, updated_at = now() "
           "WHERE (tenants.kind, tenants.display_name, tenants.slot, tenants.dry, tenants.n8n_port) IS DISTINCT FROM "
           "(EXCLUDED.kind, EXCLUDED.display_name, EXCLUDED.slot, EXCLUDED.dry, EXCLUDED.n8n_port) RETURNING 1;"
           % (lit(ident(t["id"])), lit(t["kind"]), lit(t["display_name"]), int(t["slot"]),
              "true" if dry else "false", int(n8n_port)))
    return ["registry row for " + t["id"]] if pg.psql(sql, db=CONTROL_DB).stdout.strip() else []


def unregister(pg, tid):
    pg.psql("DELETE FROM tenants WHERE tenant_id = %s;" % lit(ident(tid)), db=CONTROL_DB)


def registered(pg):
    return [r[0] for r in pg.rows("SELECT tenant_id FROM tenants ORDER BY tenant_id;", db=CONTROL_DB)]
