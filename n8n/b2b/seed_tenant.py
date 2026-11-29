"""Configure a b2b tenant's database from its tenant.json and claims file (migrations 051, 052).

    python n8n/b2b/seed_tenant.py --tenant <id> --sql                                  # print the SQL
    python n8n/b2b/seed_tenant.py --tenant <id> --container <pg> --db db_<id> --user <role>   # apply it

One transaction:
  * b2b_configure(sender name, sender title, opt-out text, the template wording, auto-approve) -- the niche
    `accounts` signs with this tenant's sender and holds an automatic approval without its opt-out line;
  * every claim of tenants/<id>/<claims> upserted into b2b_claims (body, slot, confirmed, source_note); a code
    no longer in the file is set active = false, never deleted (a sent draft may name it).
The database's CHECKs (migration 051) judge every claim; a bad one fails the whole seed.

Rule T7: reads only the tenant's own files. Never the live stack: it refuses the nova-scout-* containers and
the novascout / n8n databases.
"""
import argparse
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import b2b_build as B  # noqa: E402

TAG = "$w6seed$"
SLOTS = ("description", "benefit", "proof", "link", "ask")


def lit(v):
    if v is None:
        return "NULL"
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    if TAG in s:
        raise SystemExit("a value contains the quoting tag %s" % TAG)
    return TAG + s + TAG


def load_claims(t):
    if not t.get("claims"):
        return []
    path = os.path.abspath(os.path.join(t["_dir"], t["claims"]))
    if os.path.commonpath([os.path.abspath(t["_dir"]), path]) != os.path.abspath(t["_dir"]):
        raise SystemExit("claims path %r leaves the tenant directory" % t["claims"])
    with io.open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    claims = doc.get("claims") if isinstance(doc, dict) else doc
    out, seen = [], set()
    for i, c in enumerate(claims or []):
        if not isinstance(c, dict) or c.get("slot") not in SLOTS or not isinstance(c.get("body"), str) \
                or not isinstance(c.get("code"), str):
            raise SystemExit("claims[%d]: needs code, slot (%s) and body" % (i, "|".join(SLOTS)))
        if c["code"] in seen:
            raise SystemExit("claims[%d]: code %s twice" % (i, c["code"]))
        seen.add(c["code"])
        out.append({"code": c["code"], "slot": c["slot"], "body": c["body"], "confirmed": c.get("confirmed") is True,
                    "active": c.get("active", True) is not False, "source_note": c.get("source_note")})
    return out


def seed_sql(t):
    ctx = B.tenant_context(t)
    consts = B.template_constants(B.template_src())
    templates = {"source": "n8n/b2b/code_b2b_template.js", "wording": consts}
    lines = ["BEGIN;",
             "SELECT b2b_configure(%s, %s, %s, %s::jsonb, %s);" % (
                 lit(ctx["sender_name"]), lit(ctx["sender_title"]), lit(ctx["opt_out_text"]), lit(templates),
                 "true" if t["approval"].get("auto_approve_email", True) else "false")]
    claims = load_claims(t)
    for c in claims:
        lines.append(
            "INSERT INTO b2b_claims (code, slot, body, active, confirmed, source_note) VALUES (%s, %s, %s, %s, %s, %s)\n"
            "  ON CONFLICT (code) DO UPDATE SET slot = EXCLUDED.slot, body = EXCLUDED.body, active = EXCLUDED.active,\n"
            "    confirmed = EXCLUDED.confirmed, source_note = EXCLUDED.source_note;" % (
                lit(c["code"]), lit(c["slot"]), lit(c["body"]), "true" if c["active"] else "false",
                "true" if c["confirmed"] else "false", lit(c["source_note"])))
    keep = ", ".join(lit(c["code"]) for c in claims) or "NULL"
    lines.append("UPDATE b2b_claims SET active = false WHERE code NOT IN (%s) AND active;" % keep)
    lines.append("SELECT json_build_object('niche', (SELECT row_to_json(n) FROM (SELECT code, active, auto_approve, "
                 "sender_name, sender_title, approval->>'opt_out_text' AS opt_out_text FROM niches WHERE code = 'accounts') n), "
                 "'claims_usable', (SELECT count(*) FROM b2b_claims WHERE active AND confirmed));")
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--sql", action="store_true", help="print the SQL, apply nothing")
    ap.add_argument("--container")
    ap.add_argument("--db")
    ap.add_argument("--user")
    a = ap.parse_args()
    t = B.tenantlib.load(a.tenant)
    if t.get("market") != "b2b":
        raise SystemExit("tenant %s is market %s, not b2b" % (a.tenant, t.get("market")))
    # tenant_context wants a site only for the Ollama URL; seeding needs none.
    t.setdefault("_site", {"ollama_base_url": "http://unused"})
    sql = seed_sql(t)
    if a.sql or not a.container:
        sys.stdout.write(sql)
        return 0
    if a.container.startswith("nova-scout") or a.db in ("novascout", "n8n"):
        raise SystemExit("refusing the live stack (%s / %s)" % (a.container, a.db))
    if not (a.db and a.user):
        raise SystemExit("--container needs --db and --user")
    p = subprocess.run(["docker", "exec", "-i", a.container, "psql", "-U", a.user, "-d", a.db, "-X", "-q", "-At",
                        "-v", "ON_ERROR_STOP=1"], input=sql, capture_output=True, text=True, encoding="utf-8")
    if p.returncode:
        raise SystemExit("seed failed (nothing applied):\n" + p.stderr[-1500:])
    print([ln for ln in p.stdout.splitlines() if ln.startswith("{")][-1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
