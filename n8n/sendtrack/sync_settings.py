"""Write a tenant's runtime settings into its database's `settings` table.

    python n8n/sendtrack/sync_settings.py                       # tenant amitrix, as before tenancy
    python n8n/sendtrack/sync_settings.py --tenant <id> [--site pc|cloud|sim] [--container C] [--db DB] [--dry-run]

The workflows read these at RUNTIME (no rebuild, re-import or re-publish): Mailbox Watch reads operator_email
for the reply notification's To and to keep those notifications out of the Section 5 warm-up count (migration
008); Drafting and Follow-Ups read auto_approve_email (014). They are not build constants, so they never appear
in workflow JSON, and not n8n environment variables, which n8n 2.x only allows by exposing the whole container
environment to every Code node (Section 9).

Since tenancy (W2, docs/tenancy.md section 5 "DB-side naming", migration 034) the sync also writes tenant_id,
tenant_kind, mailbox_address, opt_out_enabled, opt_out_text, daily_cap, warmup_start, model_source and the three
gpu_* keys, from tenants/<id>/tenant.json; operator_email from the tenant's secrets (TENANT_<ID>_OPERATOR_EMAIL).
It NEVER writes site_state (deploy/ only, section 6) and never touches site_lookup_monthly_cap_usd (019). An
empty operator address or a null warmup_start removes the row. For a clinical tenant other than amitrix it also
re-signs the `niches` rows (migration 025's identity, which the drafts table's auto-approval checks every body
against) with the tenant's identity.

Tenant amitrix keeps today's behaviour exactly: container nova-scout-postgres-1 (NOVASCOUT_PG_CONTAINER),
database novascout (NOVASCOUT_DB), operator_email from the root .env's NOVASCOUT_OPERATOR_EMAIL (until
tenants/amitrix/secrets.env has TENANT_AMITRIX_OPERATOR_EMAIL), and auto_approve_email written only when
NOVASCOUT_AUTO_APPROVE_EMAIL is set in .env (unset leaves the row as it is -- the migration seeds it `true`).
The new keys are written only once migration 034 is in that database; before, only the two existing ones are.
Any other tenant: SCOUT_PG_CONTAINER or the site's <prefix>-base-postgres-1, database db_<id>, superuser
SCOUT_PG_SUPERUSER (default novascout), and nothing NOVASCOUT_* or from the root .env (rule T7).
"""
import argparse
import io
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, REPO)
from tenants import tenant as T  # noqa: E402

LEGACY_PG = "nova-scout-postgres-1"
LEGACY_DB = "novascout"
LEGACY_ONLY_KEYS = ("operator_email", "auto_approve_email")   # what exists before migration 034
LEAVE = object()


def target(tid, site, container, db):
    """(container, database, superuser) for this tenant."""
    if T.is_legacy(tid):
        c = container or T.legacy_env("NOVASCOUT_PG_CONTAINER", LEGACY_PG, tid)
        d = db or T.legacy_env("NOVASCOUT_DB", LEGACY_DB, tid)
        u = T.legacy_env("NOVASCOUT_PG_USER", "novascout", tid)
        return c, d, u
    c = container or os.environ.get("SCOUT_PG_CONTAINER", "").strip() or (
        "%s-base-postgres-1" % T.site_config(site)["prefix"])
    u = os.environ.get("SCOUT_PG_SUPERUSER", "").strip() or T.read_env_file(
        os.path.join(REPO, "deploy", "secrets", "base.env")).get("SCOUT_PG_SUPERUSER", "") or "novascout"
    return c, db or T.db_names(tid)["data"], u


def legacy_overrides(tid):
    """amitrix only: NOVASCOUT_AUTO_APPROVE_EMAIL from the root .env FILE (never the environment, as before);
    unset = leave the row as it is."""
    if not T.is_legacy(tid):
        return {}
    v = T.read_env_file(T.root_env_file()).get("NOVASCOUT_AUTO_APPROVE_EMAIL", "").strip().lower()
    if v not in ("", "true", "false"):
        raise SystemExit("not syncing -- NOVASCOUT_AUTO_APPROVE_EMAIL in %s must be true or false, not %r"
                         % (T.root_env_file(), v))
    return {"auto_approve_email": v or LEAVE}


def desired(tid):
    """{key: value | None (delete) | LEAVE}, and the tenant doc."""
    doc = T.load(tid)
    over = legacy_overrides(tid)
    vals = T.db_settings(doc, T.secrets(tid), {k: v for k, v in over.items() if v is not LEAVE})
    for k, v in over.items():
        if v is LEAVE:
            vals[k] = LEAVE
    assert not set(vals) & set(T.DEPLOY_ONLY_SETTING_KEYS + T.UNTOUCHED_SETTING_KEYS), "the sync never writes those"
    return vals, doc


def niche_identities(doc):
    """[(niche code, sender_name, sender_title)] for a clinical tenant other than amitrix: migration 025's rows,
    re-signed as the tenant (the same personalisation the build applies to the templates)."""
    if T.is_legacy(doc["id"]) or doc["market"] != "clinical":
        return []
    a = T._committed_amitrix()
    site_title = "Software Engineer, " + T._role_org(a["sender"]["title"], a["display_name"])[1]
    return [("cro", T.personalise(a["sender"]["name"], doc), T.personalise(a["sender"]["title"], doc)),
            ("research_site", T.personalise(a["sender"]["name"], doc), T.personalise(site_title, doc))]


def sql_for(vals, keys, niches, pairs, retire_clinical=False):
    sql = ""
    variables = {}
    for i, k in enumerate(keys):
        v = vals[k]
        if v is LEAVE:
            continue
        if v is None:
            sql += "DELETE FROM settings WHERE key = '%s';\n" % k
            continue
        variables["v%d" % i] = v
        sql += ("INSERT INTO settings (key, value) VALUES ('%s', :'v%d')\n"
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()\n"
                " WHERE settings.value IS DISTINCT FROM EXCLUDED.value;\n" % (k, i))
    for j, (code, name, title) in enumerate(niches):
        variables.update({"nn%d" % j: name, "nt%d" % j: title})
        tmpl = "templates::text"
        for old, new in pairs:
            tmpl = "replace(%s, %s, %s)" % (tmpl, _lit(old), _lit(new))
        sql += ("UPDATE niches SET sender_name = :'nn%d', sender_title = :'nt%d', templates = (%s)::jsonb\n"
                " WHERE code = '%s';\n" % (j, j, tmpl, code))
    if retire_clinical:
        # W7: a b2b tenant drafts only its 'accounts' niche (migration 052). Migration 025's clinical rows still
        # carry amitrix's identity, so they are switched off here rather than left active and unsigned.
        sql += "UPDATE niches SET active = false WHERE code IN ('cro', 'research_site') AND active;\n"
    sql += ("SELECT key || ' = ' || CASE WHEN key = 'operator_email' THEN '(set)' ELSE value END || '   (updated ' || "
            "to_char(updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') || ' UTC)' FROM settings ORDER BY key;\n")
    return sql, variables


def _lit(s):
    return "'" + s.replace("'", "''") + "'"


def psql(container, user, db, sql, variables=None):
    cmd = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", db, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    for k, v in (variables or {}).items():
        cmd += ["-v", "%s=%s" % (k, v)]
    # psql's :'v' quotes each value as a literal; values are arguments, never spliced into the SQL text.
    return subprocess.run(cmd, input=sql, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenant", default=None, help="default: SCOUT_TENANT, else amitrix")
    ap.add_argument("--site", choices=T.SITES)
    ap.add_argument("--container")
    ap.add_argument("--db")
    ap.add_argument("--dry-run", action="store_true", help="print what would be written; touch nothing")
    a = ap.parse_args(argv)
    tid = a.tenant or T.current()[0]
    T.validate_id(tid)
    site = a.site or T.current()[1]
    container, db, user = target(tid, site, a.container, a.db)
    if not T.is_legacy(tid) and container.startswith("nova-scout-"):
        sys.exit("not syncing -- %s is the pre-tenancy live stack; tenant %s does not live there" % (container, tid))
    if db.startswith("db_") and db != T.db_names(tid)["data"]:
        sys.exit("not syncing -- database %s is not tenant %s's (%s)" % (db, tid, T.db_names(tid)["data"]))
    try:
        vals, doc = desired(tid)
    except ValueError as e:
        sys.exit("not syncing -- %s" % e)
    niches = niche_identities(doc)
    pairs = T.identity_pairs(doc)

    def show(k):
        v = vals[k]
        if v is LEAVE:
            return "(left as it is)"
        if v is None:
            return "(row removed)"
        return "(set)" if k == "operator_email" else v

    print("tenant %s -> %s/%s" % (tid, container, db))
    if a.dry_run:
        for k in T.SYNC_SETTING_KEYS:
            print("  %-26s %s" % (k, show(k)))
        for code, name, title in niches:
            print("  niches.%-19s signs %r / %r" % (code, name, title))
        print("  site_state                 never written here (deploy/ only)")
        return 0

    p = psql(container, user, db, "SELECT coalesce((SELECT pg_get_constraintdef(oid) FROM pg_constraint "
             "WHERE conname = 'settings_key_check'), '') || '|' || "
             "coalesce((SELECT value FROM settings WHERE key = 'tenant_id'), '');\n")
    if p.returncode != 0:
        sys.exit("psql failed:\n" + p.stderr)
    check, have_tid = p.stdout.strip().rsplit("|", 1)
    has_034 = "tenant_id" in check
    if have_tid and have_tid != tid:
        sys.exit("not syncing -- %s/%s holds tenant %r, not %r" % (container, db, have_tid, tid))
    if has_034:
        keys = T.SYNC_SETTING_KEYS
    elif T.is_legacy(tid):
        keys = LEGACY_ONLY_KEYS
        print("  migration 034 is not in %s: writing only %s (as before tenancy)" % (db, ", ".join(keys)))
    else:
        sys.exit("not syncing -- %s has no migration 034; run python postgres/migrate.py --tenant %s" % (db, tid))
    sql, variables = sql_for(vals, keys, niches, pairs,
                             retire_clinical=not T.is_legacy(doc["id"]) and doc["market"] == "b2b")
    p = psql(container, user, db, "BEGIN;\n" + sql.replace("SELECT key ||", "COMMIT;\nSELECT key ||", 1), variables)
    if p.returncode != 0:
        sys.exit("psql failed:\n" + p.stderr)
    rows = [ln for ln in p.stdout.splitlines() if ln.strip()]
    print("operator email: %s" % ("set" if vals["operator_email"] else "empty -- notifications off"))
    if T.is_legacy(tid):
        print("NOVASCOUT_AUTO_APPROVE_EMAIL in .env: %s" % (
            "unset -- settings.auto_approve_email left as it is" if vals["auto_approve_email"] is LEAVE
            else vals["auto_approve_email"]))
    for code, name, title in niches:
        print("niches.%s now signs %s / %s" % (code, name, title))
    print("settings in %s:" % db)
    for r in rows:
        print("  " + r)
    if not rows:
        print("  (none -- Mailbox Watch still records replies, but notifies nobody)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
