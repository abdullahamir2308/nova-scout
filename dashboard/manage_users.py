"""Dashboard logins, for the operator only (there is no self-service sign-up or reset; CLOUD_PLAN W5).

    python dashboard/manage_users.py add EMAIL --tenant ID       a client login that reads tenant ID only
    python dashboard/manage_users.py add EMAIL --operator        an operator login (tenant_id NULL: may switch)
    python dashboard/manage_users.py reset EMAIL                 a new password; every session of EMAIL ends
    python dashboard/manage_users.py disable EMAIL               cannot sign in; every session ends
    python dashboard/manage_users.py enable EMAIL
    python dashboard/manage_users.py list

`add` and `reset` print a one-time password: generated here (24 random characters), shown once, stored only as
its scrypt hash (dashboard/web/auth.py). Hand it to the person over a private channel; nobody can show it again
-- a forgotten password is another `reset`.

Connects to the control database `scout_control` as its owner role `scout_control` (writing dashboard_users
needs it; the dashboard's own role can only read them):
    --host 127.0.0.1 --port 5432 (or SCOUT_PG_HOST / SCOUT_PG_PORT; on the sim site the port is 15432)
    password: SCOUT_CONTROL_DB_PASSWORD from the environment, else from deploy/secrets/base.env.
Run it on the site whose dashboard the person uses (the PC, or the cloud server over SSH). The switch scripts
copy scout_control with the rest, so a login made on the active site follows it.
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "web"))
import auth  # noqa: E402
import pgmini  # noqa: E402

BASE_ENV = os.path.join(ROOT, "deploy", "secrets", "base.env")


class UsageError(Exception):
    pass


def connect(host, port, user="scout_control", database="scout_control", password=None):
    if password is None:
        password = os.environ.get("SCOUT_CONTROL_DB_PASSWORD") or auth.read_env_file(BASE_ENV).get(
            "SCOUT_CONTROL_DB_PASSWORD", "")
    if not password:
        raise UsageError("SCOUT_CONTROL_DB_PASSWORD is not set (environment or deploy/secrets/base.env)")
    return pgmini.Connection(host, port, user, password, database, application="nova-dashboard-users")


def _email(email):
    e = auth.normalize_email(email)
    if not e:
        raise UsageError("not an e-mail address: %r" % email)
    return e


def add(conn, email, tenant_id=None):
    """-> the one-time password. tenant_id None = an operator login."""
    e = _email(email)
    if tenant_id is not None:
        auth.validate_id(tenant_id)
    if conn.query("SELECT 1 AS x FROM dashboard_users WHERE email = $1", [e]):
        raise UsageError("%s already has a login (use reset)" % e)
    password = auth.generate_password()
    conn.query("INSERT INTO dashboard_users (email, password_hash, tenant_id) VALUES ($1, $2, $3)",
               [e, auth.hash_password(password), tenant_id])
    return password


def reset(conn, email):
    e = _email(email)
    password = auth.generate_password()
    rows = conn.query("UPDATE dashboard_users SET password_hash = $2, password_set_at = now() WHERE email = $1 "
                      "RETURNING id", [e, auth.hash_password(password)])
    if not rows:
        raise UsageError("no login %s" % e)
    conn.query("DELETE FROM dashboard_sessions WHERE user_id = $1::bigint", [rows[0]["id"]])
    return password


def set_disabled(conn, email, disabled):
    e = _email(email)
    rows = conn.query("UPDATE dashboard_users SET disabled = $2::boolean WHERE email = $1 RETURNING id",
                      [e, "true" if disabled else "false"])
    if not rows:
        raise UsageError("no login %s" % e)
    if disabled:
        conn.query("DELETE FROM dashboard_sessions WHERE user_id = $1::bigint", [rows[0]["id"]])


def list_users(conn):
    return conn.query("SELECT u.email, coalesce(u.tenant_id, '(operator)') AS tenant, u.disabled,\n"
                      "       to_char(u.password_set_at, 'YYYY-MM-DD HH24:MI') AS password_set,\n"
                      "       (SELECT count(*) FROM dashboard_sessions s WHERE s.user_id = u.id\n"
                      "           AND s.expires_at > now())::int AS sessions\n"
                      "  FROM dashboard_users u ORDER BY u.tenant_id NULLS FIRST, u.email", [])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", default=os.environ.get("SCOUT_PG_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("SCOUT_PG_PORT", "5432")))
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("email")
    who = a.add_mutually_exclusive_group(required=True)
    who.add_argument("--tenant")
    who.add_argument("--operator", action="store_true")
    for name in ("reset", "disable", "enable"):
        sub.add_parser(name).add_argument("email")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    try:
        conn = connect(args.host, args.port)
        try:
            if args.cmd == "add":
                pw = add(conn, args.email, None if args.operator else args.tenant)
                print("added %s (%s)" % (auth.normalize_email(args.email),
                                         "operator" if args.operator else "tenant " + args.tenant))
                print("one-time password (shown once; hand it over privately): %s" % pw)
            elif args.cmd == "reset":
                pw = reset(conn, args.email)
                print("reset %s; its sessions ended" % auth.normalize_email(args.email))
                print("one-time password (shown once; hand it over privately): %s" % pw)
            elif args.cmd in ("disable", "enable"):
                set_disabled(conn, args.email, args.cmd == "disable")
                print("%sd %s%s" % (args.cmd, auth.normalize_email(args.email),
                                    "; its sessions ended" if args.cmd == "disable" else ""))
            else:
                rows = list_users(conn)
                for r in rows:
                    print("%-40s %-12s %-9s set %s  %d session(s)" % (r["email"], r["tenant"],
                          "DISABLED" if r["disabled"] else "active", r["password_set"], r["sessions"]))
                print("%d login(s)" % len(rows))
        finally:
            conn.close()
    except (UsageError, ValueError, pgmini.PGError, OSError) as e:
        sys.stderr.write("manage_users: %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
