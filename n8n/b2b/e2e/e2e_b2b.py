"""W6 end to end in its own sandbox: CSV -> ingested -> enriched -> scored (one fits, one dropped) -> drafted.

    python n8n/b2b/e2e/e2e_b2b.py            # starts the sandbox, runs, tears it down (containers AND volumes)
    python n8n/b2b/e2e/e2e_b2b.py --keep     # leave it up afterwards (tear down: the same command with --down)
    python n8n/b2b/e2e/e2e_b2b.py --down     # only tear it down

Never the live stack. Compose project `w6t` (docker-compose.w6t.yml next to this file): w6t-postgres, w6t-n8n
and w6t-stub, the images docker-compose.yml pins, ports on 127.0.0.1:26432 / 26678 only. The model is
stub_server.py (canned structured JSON; qwen3.5 is never loaded) and so are the two company websites. No
mailbox, no SMTP: nothing here can send an email.

The tenant is the dry fixture `drywsix` (n8n/b2b/fixtures/), copied into a temp SCOUT_TENANTS_DIR, its site
config pointing Ollama at the stub. The build runs with the shell's real NOVASCOUT_* variables exported, and
rule T7 is checked on its output and on every row and draft the run writes.

Steps: build -> sandbox up -> migrations 001..052 on db_drywsix -> seed_tenant.py -> the Postgres credential
-> import the five workflows -> run ingestCsv01, enrichment01, scoring0001, drafting0001 with `n8n execute`
(the CLI runs one execution and exits; nothing is published) -> the Overture ingest on the fixture -> a
second CSV run is a no-op.
"""
import argparse
import csv
import glob
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
B2B = os.path.dirname(HERE)
REPO = os.path.abspath(os.path.join(B2B, "..", ".."))
sys.path.insert(0, B2B)
import b2b_testenv as T  # noqa: E402

PROJECT = "w6t"
COMPOSE = os.path.join(HERE, "docker-compose.w6t.yml")
PG, N8N, STUB = "w6t-postgres", "w6t-n8n", "w6t-stub"
DB, PGUSER, TID = "db_drywsix", "w6t", "drywsix"
FAILS = []


def check(name, got, want):
    ok = got == want
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "\n       got  %r\n       want %r" % (got, want)))
    if not ok:
        FAILS.append(name)
    return ok


def sh(args, stdin=None, check_rc=True, env=None):
    p = subprocess.run(args, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if check_rc and p.returncode:
        raise SystemExit("command failed (%d): %s\n%s" % (p.returncode, " ".join(args[:6]), (p.stdout + p.stderr)[-2500:]))
    return p.stdout + p.stderr


def compose_env(leads_dir="."):
    env = dict(os.environ)
    env.setdefault("W6T_PG_PASSWORD", "unused-for-down")
    env.setdefault("W6T_N8N_KEY", "unused-for-down")
    env["W6T_LEADS_DIR"] = leads_dir
    return env


def compose(args, env):
    return sh(["docker", "compose", "-p", PROJECT, "-f", COMPOSE] + args, env=env)


def down():
    compose(["down", "-v", "--remove-orphans"], compose_env())
    left_c = sh(["docker", "ps", "-a", "--filter", "name=^w6t-", "--format", "{{.Names}}"]).split()
    left_v = [v for v in sh(["docker", "volume", "ls", "--format", "{{.Name}}"]).split() if v.startswith("w6t_")]
    print("teardown: containers left %s, volumes left %s" % (left_c or "none", left_v or "none"))
    return not left_c and not left_v


def psql(sql, db=DB):
    return sh(["docker", "exec", "-i", PG, "psql", "-U", PGUSER, "-d", db, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"],
              stdin=sql)


def rows(sql):
    out = sh(["docker", "exec", "-i", PG, "psql", "-U", PGUSER, "-d", DB, "-X", "-q", "--csv", "-v", "ON_ERROR_STOP=1"],
             stdin=sql)
    return list(csv.DictReader(io.StringIO(out)))


def show(title, rs, cols=None):
    print("  -- %s (%d row%s)" % (title, len(rs), "" if len(rs) == 1 else "s"))
    for r in rs:
        print("     " + " | ".join("%s=%s" % (k, r[k]) for k in (cols or r.keys())))


def execute(wid):
    out = sh(["docker", "exec", "-e", "N8N_RUNNERS_BROKER_PORT=5690", "-e", "N8N_RUNNERS_ENABLED=false", N8N,
              "n8n", "execute", "--id=" + wid, "--rawOutput"], check_rc=False)
    start = out.find("{\n")
    if start == -1:
        raise SystemExit("no execution JSON from n8n execute --id=%s:\n%s" % (wid, out[-2500:]))
    run = json.loads(out[start:])
    err = run.get("data", {}).get("resultData", {}).get("error")
    if err:
        raise SystemExit("execution %s errored: %s" % (wid, json.dumps(err)[:2000]))
    return run


def items(run, node, output=0):
    rd = run["data"]["resultData"]["runData"]
    if node not in rd:
        return None
    main = rd[node][0]["data"]["main"]
    return [i["json"] for i in (main[output] if len(main) > output and main[output] else [])]


def wait_for(what, fn, timeout=180):
    t = time.time()
    while time.time() - t < timeout:
        if fn():
            return
        time.sleep(2)
    raise SystemExit("timed out waiting for " + what)


def secret_values():
    """The real NOVASCOUT_* values this shell exports (rule T7: none may appear in anything the run writes)."""
    return {k: v for k, v in os.environ.items() if k.startswith("NOVASCOUT_") and v and len(v) >= 4}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--down", action="store_true")
    a = ap.parse_args()
    if a.down:
        return 0 if down() else 1

    tmp = tempfile.mkdtemp(prefix="w6t-e2e-")
    try:
        return run_all(tmp, a.keep)
    finally:
        if not a.keep:
            print("\n== teardown")
            down()
        shutil.rmtree(tmp, ignore_errors=True)


def run_all(tmp, keep):
    secrets_env = secret_values()
    print("== build (tenant %s, site sim, %d real NOVASCOUT_* values exported in this shell)" % (TID, len(secrets_env)))
    T.make_tenants(tmp, TID, ollama_base_url="http://ollama-stub:11434")
    rc, log, out_dir = T.run_build(tmp, TID, "sim")
    print("  " + log.strip().replace("\n", "\n  "))
    if rc:
        raise SystemExit("build failed")
    built = sorted(glob.glob(os.path.join(out_dir, "*.json")))
    lead_files = json.load(io.open(os.path.join(os.path.dirname(out_dir), "lead_files.json"), encoding="utf-8"))
    outputs = built + [os.path.join(os.path.dirname(out_dir), f) for f in ("lead_files.json", "code_b2b_template.baked.js")]
    blob = "".join(io.open(p, encoding="utf-8").read() for p in outputs)
    check("T7: the build output carries no NOVASCOUT_* value (%d checked)" % len(secrets_env),
          sorted(k for k, v in secrets_env.items() if v in blob), [])

    leads_dir = os.path.join(tmp, "leads")
    os.makedirs(leads_dir)
    for f in lead_files:
        name = os.path.basename(f["container_path"])
        src = f["host_path"] if os.path.exists(f["host_path"]) else os.path.join(B2B, "fixtures", name)
        # overture_places.json: the harvest's output; here the fixture (the harvest never downloads in a test).
        shutil.copyfile(src, os.path.join(leads_dir, name))
    print("  lead files mounted read-only: %s" % ", ".join(sorted(os.listdir(leads_dir))))

    print("\n== sandbox up (project %s)" % PROJECT)
    down()
    env = compose_env(leads_dir)
    env["W6T_PG_PASSWORD"] = secrets.token_urlsafe(24)
    env["W6T_N8N_KEY"] = secrets.token_urlsafe(32)
    compose(["up", "-d", "--wait"], env)
    print(sh(["docker", "ps", "--filter", "name=^w6t-", "--format", "  {{.Names}}  {{.Image}}  {{.Ports}}"]).rstrip())
    wait_for("n8n", lambda: "ok" in sh(["docker", "exec", N8N, "wget", "-qO-", "http://localhost:5678/healthz"],
                                       check_rc=False))

    print("\n== schema: postgres/migrations/*.sql in order on %s" % DB)
    migs = sorted(glob.glob(os.path.join(REPO, "postgres", "migrations", "*.sql")))
    # W7: the psql variables postgres/migrate.py sets (migration 035 refuses to run without them).
    mvars = ["-v", "tenant_id=" + TID, "-v", "owner_role=t_%s_owner" % TID, "-v", "dash_role=t_%s_dash" % TID]
    for m in migs:
        sh(["docker", "exec", "-i", PG, "psql", "-U", PGUSER, "-d", DB, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
           + mvars, stdin=io.open(m, encoding="utf-8").read())
    print("  applied %d migrations (%s .. %s)" % (len(migs), os.path.basename(migs[0]), os.path.basename(migs[-1])))

    print("\n== seed_tenant.py")
    senv = dict(os.environ, SCOUT_TENANTS_DIR=os.path.join(tmp, "tenants"), SCOUT_SITES_DIR=os.path.join(tmp, "sites"))
    print("  " + sh([sys.executable, os.path.join(B2B, "seed_tenant.py"), "--tenant", TID, "--container", PG,
                     "--db", DB, "--user", PGUSER], env=senv).strip())

    print("\n== n8n: credential + workflows")
    cred = [{"id": "novascoutPg01", "name": "Postgres - novascout", "type": "postgres",
             "data": {"host": "postgres", "port": 5432, "database": DB, "user": PGUSER,
                      "password": env["W6T_PG_PASSWORD"], "ssl": "disable"}}]
    sh(["docker", "exec", "-i", N8N, "sh", "-c", "umask 077 && cat > /tmp/w6t_cred.json"], stdin=json.dumps(cred))
    try:
        sh(["docker", "exec", N8N, "n8n", "import:credentials", "--input=/tmp/w6t_cred.json"])
    finally:
        sh(["docker", "exec", N8N, "rm", "-f", "/tmp/w6t_cred.json"])
    for p in built:
        sh(["docker", "exec", "-i", N8N, "sh", "-c", "cat > /tmp/w6t_wf.json"], stdin=io.open(p, encoding="utf-8").read())
        sh(["docker", "exec", N8N, "n8n", "import:workflow", "--input=/tmp/w6t_wf.json"])
    sh(["docker", "exec", N8N, "rm", "-f", "/tmp/w6t_wf.json"])
    print("  " + psql("SELECT string_agg(id || ' (' || name || ', active=' || active || ')', ', ' ORDER BY id) "
                      "FROM workflow_entity;", db="n8n_drywsix").strip())

    # ---------------------------------------------------------------- CSV ingest
    print("\n== ingestCsv01")
    execute("ingestCsv01")
    show("b2b_staging (every CSV row's verdict)", rows(
        "SELECT row_no, company_name, domain, country, valid, reject_reason, contact_status FROM b2b_staging "
        "WHERE source = 'b2b-csv' ORDER BY row_no;"))
    leads = rows("SELECT id, domain, company_name, country, source, status FROM leads ORDER BY id;")
    show("leads", leads)
    check("two accounts ingested (FitCo, NoFit), the five bad rows refused",
          [(r["domain"], r["status"], r["source"]) for r in leads],
          [("fitco.example", "ingested", "b2b-csv"), ("nofit.example", "ingested", "b2b-csv")])
    con = rows("SELECT l.domain, c.name, c.title, c.email, c.verified FROM contacts c JOIN leads l ON l.id = c.lead_id;")
    show("contacts", con)
    check("the client's contact is written verified, rewritten to .dryrun.invalid (dry tenant)",
          [(r["domain"], r["email"], r["verified"]) for r in con],
          [("fitco.example", "jane.doe@fitco-example.dryrun.invalid", "t")])

    # ---------------------------------------------------------------- enrichment
    print("\n== enrichment01 (the stub answers as the model)")
    execute("enrichment01")
    enr = rows("SELECT l.domain, l.status, e.raw_extraction->'fact' AS fact, e.raw_extraction->>'city_checked' AS "
               "city_checked, e.employee_estimate FROM leads l JOIN enrichments e ON e.lead_id = l.id ORDER BY l.id;")
    show("enrichments", enr)
    check("both leads enriched", [(r["domain"], r["status"]) for r in enr],
          [("fitco.example", "enriched"), ("nofit.example", "enriched")])
    fit_fact = json.loads(enr[0]["fact"] or "null") if enr else None
    check("FitCo's fact is the page's own words, the page its source",
          (fit_fact or {}).get("text") if isinstance(fit_fact, dict) else fit_fact,
          "own 12,000 m2 warehouse in Hamburg-Billbrook")
    check("NoFit's invented fact ('award-winning bakery chain') is not kept",
          enr[1]["fact"] in ("", "null") if len(enr) > 1 else None, True)

    # ---------------------------------------------------------------- scoring
    print("\n== scoring0001 (the ICP decides; the stub answers fits / does_not_fit)")
    execute("scoring0001")
    sc = rows("SELECT l.domain, l.status, s.fit_score, s.disqualified, s.disqualify_reason, s.rationale "
              "FROM leads l JOIN scores s ON s.lead_id = l.id ORDER BY l.id;")
    show("scores", sc)
    check("FitCo fits (75) and, with its verified CSV contact, goes to contact_found; NoFit is dropped",
          [(r["domain"], r["status"], r["fit_score"], r["disqualified"]) for r in sc],
          [("fitco.example", "contact_found", "75", "f"), ("nofit.example", "disqualified", "0", "t")])

    # ---------------------------------------------------------------- drafting
    print("\n== drafting0001 (no model)")
    execute("drafting0001")
    dr = rows("SELECT d.id, l.domain, l.status AS lead_status, d.channel, d.variant, d.status, d.approved_by, "
              "d.hold_reason, d.claim_check, d.subject, d.body FROM drafts d JOIN leads l ON l.id = d.lead_id ORDER BY d.id;")
    show("drafts", dr, ["id", "domain", "lead_status", "channel", "variant", "status", "approved_by", "hold_reason",
                        "claim_check"])
    check("one draft, for FitCo only (NoFit was disqualified)", [r["domain"] for r in dr], ["fitco.example"])
    if dr:
        d = dr[0]
        print("  -- the draft, verbatim\n     SUBJECT: %s\n     %s" % (d["subject"], d["body"].replace("\n", "\n     ")))
        lines = d["body"].split("\n")
        opt = json.load(io.open(os.path.join(tmp, "tenants", TID, "tenant.json"), encoding="utf-8"))["opt_out"]["text"]
        check("the body's last line is the tenant's opt-out line", lines[-1], opt)
        check("after exactly one blank line", (lines[-2], lines[-3] != ""), ("", True))
        check("the opt-out line occurs once", d["body"].count(opt), 1)
        lib = {r["code"]: r for r in rows("SELECT code, slot, body, active, confirmed FROM b2b_claims ORDER BY code;")}
        used = json.loads(d["claim_check"] or "{}").get("b2b_claims", [])
        check("claim_check lists the library claims printed (description, benefit, ask)", sorted(used),
              ["A1", "B1", "D1"])
        check("every claim it lists is printed verbatim", all(lib[c]["body"] in d["body"] for c in used), True)
        check("the unconfirmed proof P9 is never printed", lib["P9"]["body"] in d["body"], False)
        locked = ["Hi Jane,", "I'm Dana Dryrun, Head of Partnerships, Acme Slots.",
                  # FACT_LINE_SITE; the template writes the possessive of a name ending in s as "Logistics'".
                  'I noticed FitCo Logistics\' website mentions "own 12,000 m2 warehouse in Hamburg-Billbrook".',
                  "Best,", "Dana Dryrun", "Head of Partnerships, Acme Slots"]

        def only_claims(ln):
            # A claim line is library bodies and spaces, nothing else (description + benefit share a line).
            for c in used:
                ln = ln.replace(lib[c]["body"], "")
            return ln.strip() == ""
        stray = [ln for ln in lines if ln.strip() and ln != opt and ln not in locked and not only_claims(ln)]
        check("every other line is a locked template line or a library claim (no invented sentence)", stray, [])
        check("lead advanced to drafted", d["lead_status"], "drafted")
        check("the draft approved itself through the niche's rules (or says why not)",
              (d["status"], d["approved_by"]) if not d["hold_reason"] else ("held", d["hold_reason"]),
              ("approved", "auto"))

    # ---------------------------------------------------------------- the model's request shape
    print("\n== what the stub received as the model")
    reqs = [json.loads(ln) for ln in sh(["docker", "exec", STUB, "cat", "/tmp/requests.jsonl"], check_rc=False).splitlines()
            if ln.startswith("{")]
    sys.path.insert(0, B2B)
    import b2b_build as Bb
    o = Bb.ollama_settings()
    shape = sorted({(r["path"], r["body"].get("model"), r["body"].get("keep_alive"), r["body"].get("think"),
                     r["body"]["options"].get("num_ctx"), r["body"]["options"].get("temperature"),
                     r["body"]["options"].get("presence_penalty"), r["body"].get("stream"),
                     isinstance(r["body"].get("format"), dict)) for r in reqs})
    for s in shape:
        print("     path=%s model=%s keep_alive=%s think=%s num_ctx=%s temperature=%s presence_penalty=%s stream=%s "
              "format_schema=%s" % s)
    check("4 model calls (extract x2, fit x2), all exactly the clinical settings", (len(reqs), shape),
          (4, [("/api/generate", o["model"], o["keep_alive"], False, o["num_ctx"], 0.1, 0, False, True)]))
    check("the ICP is in every prompt (system or user)",
          all("run their own warehouse" in (r["body"].get("system") or "") + (r["body"].get("prompt") or "")
              for r in reqs), True)

    # ---------------------------------------------------------------- Overture
    print("\n== ingestOverture01 (the fixture as the harvest's output)")
    execute("ingestOverture01")
    ov = rows("SELECT l.domain, l.company_name, l.country, l.status, s.city, s.category, s.overture_id, "
              "s.overture_licences FROM leads l JOIN b2b_lead_sources s ON s.lead_id = l.id "
              "WHERE l.source = 'b2b-overture' ORDER BY l.domain;")
    show("Overture leads", ov)
    check("only open places in the asked categories and locations, with a company website, one per domain",
          [r["domain"] for r in ov], ["hafen-logistik.example", "maas-cargo.example"])
    check("each keeps its sources' licences", all(r["overture_licences"] not in ("", "{}") for r in ov), True)
    show("Overture refusals (b2b_staging)", rows(
        "SELECT row_no, company_name, domain, reject_reason FROM b2b_staging WHERE source = 'b2b-overture' "
        "AND NOT valid ORDER BY row_no;"))

    print("\n== ingestCsv01 again (unchanged file)")
    before = psql("SELECT count(*) || '/' || (SELECT count(*) FROM b2b_ingest_log) FROM leads;").strip()
    execute("ingestCsv01")
    check("a second run with the same file changes nothing (leads / ingest log rows)",
          psql("SELECT count(*) || '/' || (SELECT count(*) FROM b2b_ingest_log) FROM leads;").strip(), before)

    # ---------------------------------------------------------------- T7 on the data
    # Every row the run wrote, the seed's niche row and the n8n workflows and credential as n8n holds them. Not
    # the clinical niches rows (cro, research_site) migration 025 seeds with the operator's identity: those
    # come from the repo's migrations, not from the env (reported to W2/W7).
    tables = ["leads", "contacts", "enrichments", "scores", "drafts", "b2b_staging", "b2b_lead_sources",
              "b2b_claims", "b2b_ingest_log", "ingest_log"]
    sel = " UNION ALL ".join("SELECT row_to_json(t)::text AS j FROM %s t" % t for t in tables)
    wrote = psql("SELECT coalesce(string_agg(j, ' '), '') FROM (%s UNION ALL SELECT row_to_json(t)::text FROM niches t "
                 "WHERE code = 'accounts') x;" % sel)
    wrote += psql("SELECT string_agg(nodes::text, ' ') FROM workflow_entity;", db="n8n_drywsix")
    check("T7: no NOVASCOUT_* value in any row the run wrote or any workflow n8n holds (%d chars)" % len(wrote),
          sorted(k for k, v in secrets_env.items() if v in wrote), [])
    clinical = psql("SELECT count(*) FROM niches WHERE code <> 'accounts';").strip()
    print("  (note: %s clinical niches rows from migration 025 carry the operator's own sender identity)" % clinical)

    print("\n%d failed" % len(FAILS))
    if keep:
        print("sandbox left up (--keep): n8n http://127.0.0.1:26678, postgres 127.0.0.1:26432; "
              "tear down: python n8n/b2b/e2e/e2e_b2b.py --down")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
