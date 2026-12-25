"""Migrations 050-052 on a scratch copy of the schema: python n8n/b2b/test_b2b_sql.py

The scratch database is the live schema (pg_dump --schema-only of novascout, plus its niches rows) with 050,
051 and 052 applied on top TWICE (re-runnable), in the Postgres container named by NOVASCOUT_PG_CONTAINER
(default the live nova-scout-postgres-1, as every *_sql.py suite). The real database is only read; the scratch
one is PID-named and dropped afterwards. Fixtures only, every address on .example.

  1. lead_company_type() / lead_niche(): a b2b source is an `account` in niche `accounts`; the clinical
     answers are unchanged; the niches CHECK takes `account` and nothing new.
  2. the `accounts` row is seeded inactive and unconfigured; b2b_configure() refuses a bad identity.
  3. b2b_claims CHECKs: every rule of migration 051 refuses its counter-example; editing a confirmed line
     un-confirms it.
  4. seed_tenant.py's SQL for the dry fixture tenant: the niche on with its sender and opt-out line, the
     claims in; a claim dropped from claims.json is set inactive, never deleted.
  5. drafts_b2b_rules_trg: a correct b2b first touch approves itself; every broken one is held with
     'db-guard: b2b: <why>'; a follow-up needs no claim; a human approval and a clinical draft are untouched.
"""
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
import b2b_testenv as T  # noqa: E402

PG = os.environ.get("NOVASCOUT_PG_CONTAINER") or "nova-scout-postgres-1"
PGUSER = "novascout"
SCRATCH = "novascout_b2b_test_%d" % os.getpid()
MIGS = [os.path.join(REPO, "postgres", "migrations", m)
        for m in ("050_b2b_lead_sources.sql", "051_b2b_claims.sql", "052_b2b_niche.sql")]
FAILS = []


def check(name, got, want):
    ok = got == want
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "\n       got  %r\n       want %r" % (got, want)))
    if not ok:
        FAILS.append(name)


def run(db, sql):
    return subprocess.run(["docker", "exec", "-i", PG, "psql", "-U", PGUSER, "-d", db, "-X", "-q", "-At",
                           "-v", "ON_ERROR_STOP=1"], input=sql.encode("utf-8"), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)


def psql(db, sql):
    p = run(db, sql)
    if p.returncode:
        raise SystemExit("psql failed on %s:\n%s" % (db, p.stderr.decode("utf-8", "replace")[-1500:]))
    return p.stdout.decode("utf-8", "replace")


def val(sql):
    return psql(SCRATCH, sql).strip()


def rows(sql):
    return json.loads(val("SELECT coalesce(json_agg(row_to_json(t)), '[]') FROM (%s) t;" % sql.strip().rstrip(";")))


def refused(sql):
    p = run(SCRATCH, sql)
    if p.returncode == 0:
        return None
    return " ".join(l.strip() for l in p.stderr.decode("utf-8", "replace").splitlines() if l.startswith("ERROR"))


def lit(s):
    if s is None:
        return "NULL"
    return "E'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


OPT = "If this isn't relevant, reply 'no' and I won't email again."
D1 = "Acme Slots lets carriers book delivery slots at independent warehouses online."
B1 = "Warehouse teams stop taking booking calls and see every slot in one calendar."
A1 = "Would a short call next week be useful?"
SIGN = "Best,\nDana Dryrun\nHead of Partnerships, Acme Slots"
GOOD = ("Hi Jane,\n\nI'm Dana Dryrun, Head of Partnerships, Acme Slots.\n\n"
        "I noticed FitCo Logistics' website mentions \"own 12,000 m2 warehouse in Hamburg-Billbrook\".\n\n"
        + D1 + " " + B1 + "\n\n" + A1 + "\n\n" + SIGN + "\n\n" + OPT)
CC = {"b2b_claims": ["D1", "B1", "A1"], "fact_kind": "site"}


def draft(body, claim_check=CC, variant="template/b2b/site/named", approved_by="auto", lead=1):
    return json.loads(val(
        "WITH t AS (INSERT INTO drafts (lead_id, channel, variant, subject, body, status, approved_by, claim_check) "
        "VALUES (%d, 'email', %s, 'A question for FitCo Logistics', %s, 'approved', %s, %s::jsonb) "
        "RETURNING status, approved_by, hold_reason) SELECT row_to_json(t) FROM t;" % (
            lead, lit(variant), lit(body), lit(approved_by), lit(json.dumps(claim_check)))))


def held(why):
    return {"status": "pending", "approved_by": None, "hold_reason": "db-guard: b2b: " + why}


APPROVED = {"status": "approved", "approved_by": "auto", "hold_reason": None}


def main():
    psql("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);\nCREATE DATABASE %s;" % (SCRATCH, SCRATCH))
    tmp = T.tmpdir("w6-sql-")
    try:
        dump = lambda *a: subprocess.run(["docker", "exec", PG, "pg_dump", "-U", PGUSER, "--no-owner"] + list(a) +
                                         [os.environ.get("NOVASCOUT_PG_DB", "novascout")], stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode(
            "utf-8", "replace")
        psql(SCRATCH, dump("--schema-only"))
        psql(SCRATCH, dump("--data-only", "-t", "niches", "-t", "hold_reason_classes"))
        errs = []
        for rnd in (1, 2):
            for m in MIGS:
                p = run(SCRATCH, io.open(m, encoding="utf-8").read())
                if p.returncode:
                    errs.append("%s round %d: %s" % (os.path.basename(m), rnd, p.stderr.decode()[-300:]))
        check("050, 051, 052 apply on the live schema, and again (re-runnable)", errs, [])

        print("\n1. company type and niche")
        check("lead_company_type: b2b-csv / b2b-overture -> account",
              val("SELECT lead_company_type(NULL, 'b2b-csv') || ',' || lead_company_type('{\"company_type\": \"CRO\"}', 'b2b-overture');"),
              "account,account")
        check("lead_company_type: the clinical answers unchanged (CRO; ctgov CRO -> site; trialsites -> site)",
              val("SELECT lead_company_type('{\"company_type\": \"CRO\"}', 'directory') || ',' || "
                  "lead_company_type('{\"company_type\": \"CRO\"}', 'sites-ctgov') || ',' || lead_company_type(NULL, 'trialsites');"),
              "CRO,site,site")
        check("lead_niche: a b2b lead is in niche accounts", val("SELECT lead_niche(NULL, 'b2b-csv');"), "accounts")
        check("lead_niche: a CRO lead is not", val("SELECT lead_niche('{\"company_type\": \"CRO\"}', 'directory') <> 'accounts';"), "t")
        check("niches CHECK refuses an unknown entity type",
              bool(refused("UPDATE niches SET entity_types = ARRAY['bogus'] WHERE code = 'accounts';")), True)

        print("\n2. the accounts niche before seeding; b2b_configure refusals")
        check("seeded inactive, not auto-approving, unconfigured, no opt-out line",
              rows("SELECT active, auto_approve, sender_name, approval->>'opt_out_text' AS opt FROM niches WHERE code = 'accounts'"),
              [{"active": False, "auto_approve": False, "sender_name": "(not configured)", "opt": None}])
        for name, args in (("an empty sender name", "'', 't', %s, NULL, true" % lit(OPT)),
                           ("a two-line title", "'Dana', E'a\\nb', %s, NULL, true" % lit(OPT)),
                           ("a too-short opt-out line", "'Dana', 'T', 'no', NULL, true"),
                           ("a two-line opt-out line", "'Dana', 'T', E'reply no to stop\\nthanks', NULL, true")):
            e = refused("SELECT b2b_configure(%s);" % args)
            check("b2b_configure refuses %s" % name, bool(e) and "b2b_configure:" in e, True)

        print("\n3. b2b_claims CHECKs")
        good = [("D1", "description", D1), ("B1", "benefit", B1), ("A1", "ask", A1),
                ("PR1", "proof", "Forty warehouses in Germany book their deliveries this way."),
                ("L1", "link", "There is a two-minute overview at https://acme-slots.example/overview")]
        for code, slot, body in good:
            e = refused("INSERT INTO b2b_claims (code, slot, body, confirmed) VALUES (%s, %s, %s, true);" % (
                lit(code), lit(slot), lit(body)))
            check("accepted: %s %s" % (slot, code), e, None)
        bad = [
            ("a lowercase code", "d9", "description", "Acme Slots books delivery slots online for you."),
            ("an unknown slot", "X1", "intro", "Acme Slots books delivery slots online for you."),
            ("a body under 10 characters", "X2", "description", "Too short"),
            ("an ask with no question mark", "X3", "ask", "Let me know if a call next week works."),
            ("an ask with two questions", "X4", "ask", "Is this useful? Would a call next week work?"),
            ("a question outside the ask", "X5", "benefit", "Why take booking calls at all?"),
            ("a URL on a description", "X6", "description", "Acme Slots, see https://acme-slots.example today."),
            ("a bare www. on a benefit", "X7", "benefit", "Every slot is on www.acme-slots.example for carriers."),
            ("a link that is not https", "X8", "link", "Overview at http://acme-slots.example/overview"),
            ("a tracking query on a link", "X9", "link", "Overview at https://acme-slots.example/o?utm_source=mail"),
            ("a social-network link", "X10", "link", "Follow us at https://linkedin.com/company/acme-slots"),
            ("a PDF link", "X11", "link", "Our brochure is at https://acme-slots.example/brochure.pdf"),
            ("two URLs on a link", "X12", "link", "See https://acme-slots.example/a and https://acme-slots.example/b"),
            ("an e-mail address", "X13", "description", "Write to sales@acme-slots.example for a demo of the tool."),
            ("a guarantee", "X14", "benefit", "We guarantee fewer booking calls within a month."),
            ("100%", "X15", "proof", "100% of our warehouses kept using the tool."),
            ("risk-free", "X16", "benefit", "Trying it is completely risk-free for your team."),
            ("a newline", "X17", "description", "Acme Slots books slots.\nCarriers love it."),
            ("a placeholder", "X18", "description", "Acme Slots helps {company} book delivery slots."),
            ("HTML", "X19", "description", "Acme Slots <b>books</b> delivery slots online."),
            ("leading whitespace", "X20", "description", " Acme Slots books delivery slots online."),
        ]
        for name, code, slot, body in bad:
            check("refused: %s" % name, bool(refused(
                "INSERT INTO b2b_claims (code, slot, body, confirmed) VALUES (%s, %s, %s, true);" % (
                    lit(code), lit(slot), lit(body)))), True)
        psql(SCRATCH, "UPDATE b2b_claims SET body = 'Forty-two warehouses in Germany book their deliveries this way.' "
                      "WHERE code = 'PR1'; UPDATE b2b_claims SET active = false WHERE code = 'L1';")
        check("editing a confirmed line un-confirms it; switching it off does not",
              rows("SELECT code, active, confirmed FROM b2b_claims WHERE code IN ('PR1', 'L1') ORDER BY code"),
              [{"code": "L1", "active": False, "confirmed": True}, {"code": "PR1", "active": True, "confirmed": False}])
        psql(SCRATCH, "DELETE FROM b2b_claims;")

        print("\n4. seed_tenant.py on the dry fixture tenant")
        T.make_tenants(tmp, "drywsix")
        os.environ["SCOUT_TENANTS_DIR"] = os.path.join(tmp, "tenants")
        os.environ["SCOUT_SITES_DIR"] = os.path.join(tmp, "sites")
        import seed_tenant as S
        t = S.B.tenantlib.load("drywsix")
        t.setdefault("_site", {"ollama_base_url": "http://unused"})
        out = psql(SCRATCH, S.seed_sql(t))
        check("seed: the niche on with the tenant's sender and opt-out line, 3 usable claims",
              json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1]),
              {"niche": {"code": "accounts", "active": True, "auto_approve": True, "sender_name": "Dana Dryrun",
                         "sender_title": "Head of Partnerships, Acme Slots", "opt_out_text": OPT}, "claims_usable": 3})
        cpath = os.path.join(tmp, "tenants", "drywsix", "claims.json")
        doc = json.load(io.open(cpath, encoding="utf-8"))
        full = json.dumps(doc)
        doc["claims"] = [c for c in doc["claims"] if c["code"] != "B1"]
        io.open(cpath, "w", encoding="utf-8").write(json.dumps(doc))
        psql(SCRATCH, S.seed_sql(t))
        check("a claim dropped from claims.json is set inactive, never deleted",
              rows("SELECT code, active, confirmed FROM b2b_claims ORDER BY code"),
              [{"code": "A1", "active": True, "confirmed": True}, {"code": "B1", "active": False, "confirmed": True},
               {"code": "D1", "active": True, "confirmed": True}, {"code": "P9", "active": True, "confirmed": False}])
        io.open(cpath, "w", encoding="utf-8").write(full)
        psql(SCRATCH, S.seed_sql(t))
        check("re-seeded: B1 back", val("SELECT active FROM b2b_claims WHERE code = 'B1';"), "t")

        print("\n5. drafts_b2b_rules_trg")
        psql(SCRATCH, """
INSERT INTO settings (key, value) VALUES ('auto_approve_email', 'true') ON CONFLICT (key) DO UPDATE SET value = 'true';
INSERT INTO leads (id, domain, company_name, country, source, status) OVERRIDING SYSTEM VALUE VALUES
  (1, 'fitco.example', 'FitCo Logistics GmbH', 'Germany', 'b2b-csv', 'drafted'),
  (2, 'cro.example', 'Example CRO', 'USA', 'directory', 'drafted');
INSERT INTO enrichments (lead_id, raw_extraction) VALUES (1, '{"market": "b2b"}'), (2, '{"company_type": "CRO"}');
INSERT INTO contacts (lead_id, name, email, verified) VALUES
  (1, 'Jane Doe', 'jane.doe@fitco-example.dryrun.invalid', true), (2, 'Sam Roe', 'sam@cro.example', true);
""")
        check("a correct first touch approves itself", draft(GOOD), APPROVED)
        check("no opt-out line -> held", draft(GOOD.replace("\n\n" + OPT, "")),
              held("the opt-out line is not the last line after one blank line, the opt-out line is not there exactly once"))
        check("opt-out line not last -> held", draft(GOOD.replace(SIGN + "\n\n" + OPT, OPT + "\n\n" + SIGN)),
              held("the opt-out line is not the last line after one blank line"))
        check("opt-out line with no blank line before it -> held", draft(GOOD.replace("\n\n" + OPT, "\n" + OPT)),
              held("the opt-out line is not the last line after one blank line"))
        check("opt-out line after two blank lines -> held", draft(GOOD.replace("\n\n" + OPT, "\n\n\n" + OPT)),
              held("the opt-out line is not the last line after one blank line"))
        check("opt-out line twice -> held", draft(GOOD.replace(A1, A1 + "\n\n" + OPT)),
              held("the opt-out line is not there exactly once"))
        check("two URLs -> held", draft(GOOD.replace(A1, "https://a.example https://b.example\n\n" + A1)),
              held("more than one URL"))
        check("a claim code not in the library -> held", draft(GOOD, {"b2b_claims": ["D1", "B1", "A1", "Z9"]}),
              held("claim Z9 is not in the library"))
        check("an unconfirmed claim (P9) -> held", draft(
            GOOD.replace(A1, "This proof line is not confirmed and must never be printed.\n\n" + A1),
            {"b2b_claims": ["D1", "B1", "P9", "A1"]}), held("claim P9 is not active and confirmed"))
        check("a claim reworded in the text -> held", draft(GOOD.replace(D1, D1.replace("online", "on the web"))),
              held("claim D1 is not in the text as written, "
                   "a first touch needs a confirmed description and ask from the library"))
        check("a first touch without an ask -> held", draft(GOOD.replace(A1 + "\n\n", ""), {"b2b_claims": ["D1", "B1"]}),
              held("a first touch needs a confirmed description and ask from the library"))
        check("no claim_check at all -> held", draft(GOOD, {}),
              held("a first touch needs a confirmed description and ask from the library"))
        check("not signed as the tenant's sender -> held by 014's rule", draft(GOOD.replace("Dana Dryrun\n", "Someone Else\n")),
              {"status": "pending", "approved_by": None, "hold_reason": "db-guard: not signed as niche accounts signs"})
        fu = ("Hi Jane,\n\nJust bringing this back to the top of your inbox in case it got buried.\n\n" + SIGN
              + "\n\n" + OPT)
        check("a follow-up needs no claim", draft(fu, {}, "follow-up-1/template/b2b"), APPROVED)
        check("a follow-up without the opt-out line -> held", draft(fu.replace("\n\n" + OPT, ""), {}, "follow-up-1/template/b2b"),
              held("the opt-out line is not the last line after one blank line, the opt-out line is not there exactly once"))
        h = draft(GOOD.replace("\n\n" + OPT, ""), approved_by="human")
        check("a human approval is not this trigger's (Send's opt-out guard refuses it)",
              (h["status"], h["approved_by"], (h["hold_reason"] or "").startswith("db-guard: b2b")), ("approved", "human", False))
        c = draft("Hi Sam,\n\nA clinical draft with no opt-out line.\n\nCheers!", {}, "template/A/areas/named", lead=2)
        check("a clinical lead's draft never gets a b2b hold", (c["hold_reason"] or "").startswith("db-guard: b2b"), False)
        psql(SCRATCH, "UPDATE niches SET active = false WHERE code = 'accounts';")
        check("niche switched off -> no b2b draft approves itself", draft(GOOD),
              {"status": "pending", "approved_by": None, "hold_reason": "db-guard: niche accounts is not active"})
    finally:
        psql("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);" % SCRATCH)
        __import__("shutil").rmtree(tmp, ignore_errors=True)
    left = psql("postgres", "SELECT count(*) FROM pg_database WHERE datname = '%s';" % SCRATCH).strip()
    check("scratch database dropped", left, "0")
    print("\n%d failed" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
