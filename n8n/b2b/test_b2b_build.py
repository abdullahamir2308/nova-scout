"""Build tests for the b2b builder: python n8n/b2b/test_b2b_build.py

Every tenant here is a `dry...` tenant in a temp SCOUT_TENANTS_DIR (docs/tenancy.md section 2); nothing is
written into the repo. Proven:
  * with no SCOUT_TENANT the builder builds nothing, and n8n/workflows/*.json are byte-identical before and
    after every build in this file (and to git HEAD);
  * a dry b2b tenant builds exactly its workflows, with the ids docs/tenancy.md section 8b fixes;
  * rule T7: with the real NOVASCOUT_* variables exported (every shell here has them) and the root .env
    present, no NOVASCOUT_* value -- and no value of the root .env -- appears in anything the build writes;
  * every Ollama call asks exactly as the clinical ones do (model, num_ctx, keep_alive, /api/generate,
    think:false, a format schema, presence_penalty 0) at the site config's ollama_base_url;
  * the tenant's ICP is in both prompts; the tenant's sender and opt-out line are in the baked template;
  * the refusals: writing into n8n/workflows, a clinical lead source, a CSV path outside the tenant dir, an
    ICP country Send has no clock for.
"""
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import b2b_testenv as T  # noqa: E402

REPO = T.REPO
FAILS = []
PASSES = [0]


def check(name, ok, detail=""):
    if ok:
        PASSES[0] += 1
        print("  ok   " + name)
    else:
        FAILS.append(name)
        print("  FAIL " + name + (("\n       " + str(detail)[:1500]) if detail else ""))


def shipped_hashes():
    return {os.path.basename(p): hashlib.sha256(open(p, "rb").read()).hexdigest()
            for p in sorted(glob.glob(os.path.join(REPO, "n8n", "workflows", "*.json")))}


def outputs(out_dir):
    base = os.path.dirname(out_dir)
    files = sorted(glob.glob(os.path.join(out_dir, "*.json"))) + [os.path.join(base, "code_b2b_template.baked.js"),
                                                                   os.path.join(base, "lead_files.json")]
    return {os.path.basename(p): io.open(p, encoding="utf-8").read() for p in files if os.path.isfile(p)}


def ollama_calls(wf):
    for n in wf["nodes"]:
        if n["type"] == "n8n-nodes-base.httpRequest" and "/api/generate" in n["parameters"].get("url", ""):
            yield n


def call_settings(node):
    body = node["parameters"]["jsonBody"]
    pick = lambda pat: (re.findall(pat, body) or [None])[0]
    return {"url_tail": node["parameters"]["url"].rsplit("/", 2)[-2:], "model": pick(r"\bmodel: '([^']*)'"),
            "keep_alive": pick(r"\bkeep_alive: '([^']*)'"), "num_ctx": pick(r"\bnum_ctx: (\d+)"),
            "think": pick(r"\bthink: (\w+)"), "presence_penalty": pick(r"presence_penalty: ([\d.]+)"),
            "stream": pick(r"\bstream: (\w+)"), "format": "format: {" in body,
            "batch": node["parameters"]["options"]["batching"]["batch"]["batchSize"]}


def main():
    before = shipped_hashes()
    tmp = T.tmpdir("b2b-build-test-")
    try:
        # --- no tenant: nothing --------------------------------------------------------------------------
        print("no SCOUT_TENANT (run_tests.py's way)")
        env = {k: v for k, v in os.environ.items() if k not in ("SCOUT_TENANT", "SCOUT_SITE", "SCOUT_BUILD_OUT",
                                                                "SCOUT_TENANTS_DIR", "SCOUT_SITES_DIR")}
        p = subprocess.run([sys.executable, os.path.join(HERE, "build_workflow.py")], env=env, capture_output=True,
                           text=True, encoding="utf-8")
        check("tenant amitrix (clinical): exit 0, nothing built", p.returncode == 0 and "nothing to build" in p.stdout,
              p.stdout + p.stderr)
        check("n8n/workflows unchanged by it", shipped_hashes() == before)

        # --- a dry b2b tenant ----------------------------------------------------------------------------
        print("\na dry b2b tenant (drywsix, site sim)")
        T.make_tenants(tmp, ollama_base_url=None)
        rc, out, out_dir = T.run_build(tmp)
        check("builds", rc == 0, out)
        files = outputs(out_dir)
        wfs = {n: json.loads(t) for n, t in files.items() if n.endswith(".json") and n != "lead_files.json"}
        check("exactly the five b2b workflows, named as docs/tenancy.md 8b says",
              {n: w["id"] for n, w in wfs.items()} == {"ingestion-csv.json": "ingestCsv01",
                                                       "ingestion-overture.json": "ingestOverture01",
                                                       "enrichment.json": "enrichment01", "scoring.json": "scoring0001",
                                                       "drafting.json": "drafting0001"}, sorted(wfs))
        check("every workflow is imported inactive", all(w["active"] is False for w in wfs.values()))
        creds = {json.dumps(n.get("credentials")) for w in wfs.values() for n in w["nodes"] if n.get("credentials")}
        check("the only credential is the tenant's Postgres (novascoutPg01)",
              creds == {json.dumps({"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}})}, creds)
        sched = [iv for w in wfs.values() for n in w["nodes"] if n["type"].endswith("scheduleTrigger")
                 for iv in n["parameters"]["rule"]["interval"]]
        check("every schedule is a 30-minute interval", sched and all(iv == {"field": "minutes", "minutesInterval": 30}
                                                                    for iv in sched), sched)
        # W7: W4's GPU gate, first after the trigger, as in the clinical stages (CLOUD_PLAN section 5)
        for f in ("enrichment.json", "scoring.json"):
            w = wfs[f]
            trig = [n["name"] for n in w["nodes"] if n["type"].endswith("scheduleTrigger")]
            nxt = [e["node"] for b in w["connections"][trig[0]]["main"] for e in b] if len(trig) == 1 else []
            check("%s: the GPU gate runs first after the trigger" % f,
                  nxt == ["GPU Gate Settings"] and "GPU Offline: Batch Skipped" in {n["name"] for n in w["nodes"]}, nxt)
        alltext = "\n".join(files.values())
        check("no model API, no Anthropic credential", "api.anthropic.com" not in alltext and "anthropicApi" not in alltext)

        # Ollama, exactly as the clinical calls
        clin = {}
        for wf_name, node_name in (("enrichment.json", "Ollama Extract"), ("scoring.json", "Ollama Rationale")):
            wf = json.load(io.open(os.path.join(REPO, "n8n", "workflows", wf_name), encoding="utf-8"))
            clin[wf_name] = call_settings([n for n in wf["nodes"] if n["name"] == node_name][0])
        calls = {(n_, c["name"]): call_settings(c) for n_, w in wfs.items() for c in ollama_calls(w)}
        check("two Ollama calls: Enrichment's extract and Scoring's fit",
              sorted(calls) == [("enrichment.json", "Ollama Extract"), ("scoring.json", "Ollama Fit")], sorted(calls))
        want = {k: v for k, v in clin["enrichment.json"].items()}
        for key, c in calls.items():
            same = {k: c[k] for k in ("url_tail", "model", "keep_alive", "num_ctx", "think", "presence_penalty",
                                      "stream", "format", "batch")}
            check("%s: model %s, num_ctx %s, keep_alive %s, think false, format, /api/generate, serial -- as clinical"
                  % (key[1], c["model"], c["num_ctx"], c["keep_alive"]),
                  same == {k: want[k] for k in same} and c["think"] == "false" and c["format"], (same, want))
        sim = json.load(io.open(os.path.join(tmp, "sites", "sim.json"), encoding="utf-8"))
        urls = {c["parameters"]["url"] for w in wfs.values() for c in ollama_calls(w)}
        check("the Ollama URL is the site config's", urls == {sim["ollama_base_url"].rstrip("/") + "/api/generate"}, urls)
        tdoc = json.load(io.open(os.path.join(tmp, "tenants", "drywsix", "tenant.json"), encoding="utf-8"))
        icp = tdoc["icp"]["description"]
        check("the ICP is in the enrichment prompt", json.dumps(icp)[1:-1] in files["enrichment.json"])
        check("the ICP is in the scoring prompt", json.dumps(icp)[1:-1] in files["scoring.json"])
        baked = files["code_b2b_template.baked.js"]
        check("the baked template signs as the tenant's sender",
              'const SENDER_NAME = "Dana Dryrun";' in baked and 'const SENDER_TITLE = "Head of Partnerships, Acme Slots";' in baked)
        check("the baked template carries the tenant's opt-out line",
              'const OPT_OUT_TEXT = %s;' % json.dumps(tdoc["opt_out"]["text"]) in baked)
        check("the baked template has no placeholder left (the sendtrack loader's own test)",
              "__" not in re.sub(r"//.*", "", baked[:baked.find("// Node body")]))
        lf = json.loads(files["lead_files.json"])
        check("lead files to mount: the CSV and the Overture JSON, read from the scout-leads dir",
              [(f["type"], f["container_path"]) for f in lf] == [
                  ("csv", "/home/node/.n8n-files/scout-leads/accounts.csv"),
                  ("overture", "/home/node/.n8n-files/scout-leads/overture_places.json")], lf)

        # --- T7 --------------------------------------------------------------------------------------
        print("\nrule T7: no ambient identity")
        values = {}
        for k, v in os.environ.items():
            if k.startswith("NOVASCOUT_") and v:
                values["env " + k] = v
        root_env = os.path.join(REPO, ".env")
        if os.path.isfile(root_env):
            for ln in io.open(root_env, encoding="utf-8-sig"):
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    k, v = ln.split("=", 1)
                    v = v.strip().strip("'\"")
                    if v:
                        values[".env " + k.strip()] = v
        # Short or generic values (a port, "true", a host name every tenant shares) cannot identify anyone;
        # everything else must be absent.
        generic = {"true", "false", "novascout", "postgres", "localhost", "imappro.zoho.com", "smtppro.zoho.com",
                   "smtp.zoho.com", "imap.zoho.com", "smtp.zoho.eu", "imap.zoho.eu"}
        strict = {k: v for k, v in values.items() if len(v) >= 6 and not v.isdigit() and v.lower() not in generic}
        # The proof only means something with real values present; and with sentinels, which cannot be
        # anywhere unless read from the environment.
        env2 = {"NOVASCOUT_SENDER_NAME": "W6-T7-SENTINEL-NAME", "NOVASCOUT_SENDER_TITLE": "W6-T7-SENTINEL-TITLE",
                "NOVASCOUT_MAILBOX_ADDRESS": "w6-t7-sentinel@sentinel.example",
                "NOVASCOUT_OPERATOR_EMAIL": "w6-t7-operator@sentinel.example"}
        rc2, out2, out_dir2 = T.run_build(tmp, extra_env=env2, out=os.path.join(tmp, "build2", "sim", "drywsix", "workflows"))
        files2 = outputs(out_dir2)
        text2 = "\n".join(files2.values()) + out2
        check("checked %d real NOVASCOUT_*/.env values (%d distinctive); real ones present in this shell: %s"
              % (len(values), len(strict), "yes" if any(k.startswith("env ") for k in values) else "NO"),
              len(strict) > 0 or not values, "no distinctive value to check")
        leaked = sorted(k for k, v in strict.items() if v in alltext or v in "\n".join(files2.values()))
        check("no NOVASCOUT_* or root .env value in anything the build wrote", not leaked, leaked)
        check("no sentinel NOVASCOUT_* value either (the build never reads the environment for identity)",
              rc2 == 0 and not [v for v in env2.values() if v in text2], out2[-500:])
        check("the build output is the same with or without those variables", files == files2,
              [n for n in files if files.get(n) != files2.get(n)])

        # --- variants and refusals -----------------------------------------------------------------------
        print("\nvariants and refusals")
        T.make_tenants(tmp, tid="drycsvonly", edit=lambda d: d.update(lead_sources=[{"type": "csv", "path": "accounts.csv"}]))
        rc, out, od = T.run_build(tmp, tid="drycsvonly")
        check("a CSV-only tenant gets no Overture workflow", rc == 0 and not os.path.exists(
            os.path.join(od, "ingestion-overture.json")) and os.path.exists(os.path.join(od, "ingestion-csv.json")), out)
        T.make_tenants(tmp, tid="drytwocsv", edit=lambda d: d.update(lead_sources=[
            {"type": "csv", "path": "accounts.csv"}, {"type": "csv", "path": "more.csv"}]))
        shutil.copy(os.path.join(tmp, "tenants", "drytwocsv", "accounts.csv"), os.path.join(tmp, "tenants", "drytwocsv", "more.csv"))
        rc, out, od = T.run_build(tmp, tid="drytwocsv")
        names = [n["name"] for n in json.load(io.open(os.path.join(od, "ingestion-csv.json"), encoding="utf-8"))["nodes"]]
        check("two CSV sources get two lanes", rc == 0 and "Ingest File 1" in names and "Ingest File 2" in names, names)
        T.make_tenants(tmp, tid="dryotherollama", ollama_base_url=None)
        tmp2 = T.tmpdir("b2b-build-test2-")
        T.make_tenants(tmp2, ollama_base_url="http://ollama-elsewhere.example:11434")
        rc, out, od = T.run_build(tmp2)
        enr = io.open(os.path.join(od, "enrichment.json"), encoding="utf-8").read()
        check("another site config, another Ollama URL", rc == 0 and "http://ollama-elsewhere.example:11434/api/generate" in enr)
        shutil.rmtree(tmp2, ignore_errors=True)

        rc, out, _ = T.run_build(tmp, out=os.path.join(REPO, "n8n", "workflows"))
        check("refuses to write into n8n/workflows", rc != 0 and "refusing" in out, out[-300:])
        for tid, edit, why in (
                ("dryichgcp", lambda d: d.update(lead_sources=[{"type": "ichgcp"}]), "clinical"),
                ("dryescape", lambda d: d.update(lead_sources=[{"type": "csv", "path": "../drywsix/accounts.csv"}]), "leaves"),
                ("drysecret", lambda d: d.update(lead_sources=[{"type": "csv", "path": "secrets.env"}]), "not a .csv"),
                ("drynoclock", lambda d: d["icp"].update(countries=["Atlantis"]), "no business-hours clock")):
            T.make_tenants(tmp, tid=tid, edit=edit)
            rc, out, _ = T.run_build(tmp, tid=tid)
            check("refuses: %s" % why, rc != 0 and why in out, out[-400:])
        T.make_tenants(tmp, tid="drynooptout", edit=lambda d: d["opt_out"].update(enabled=False))
        rc, out, _ = T.run_build(tmp, tid="drynooptout")
        check("refuses: a client tenant without the opt-out line", rc != 0, out[-300:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\nthe template's exports (docs/tenancy.md 8b: the same functions with the same signatures)")
    import b2b_build as Bb
    clin = io.open(os.path.join(REPO, "n8n", "drafting", "code_template.js"), encoding="utf-8").read()
    clin_rules = clin[:clin.index("// Node body")]
    b2b = Bb.template_src()
    b2b_rules = b2b[:b2b.index("// Node body")]
    sig = lambda src, fn: (re.search(r"^function %s\(([^)]*)\) \{$" % re.escape(fn), src, re.M) or [None, None])[1]
    st = io.open(os.path.join(REPO, "n8n", "sendtrack", "build_workflow.py"), encoding="utf-8").read()
    used = json.loads(re.search(r"^TEMPLATE_USED = (\[.*?\])$", st, re.M).group(1).replace("'", '"'))
    check("every function the sendtrack build calls on code_template.js (%s) is in SIGNATURES" % ", ".join(used),
          set(used) <= set(Bb.SIGNATURES), sorted(set(used) - set(Bb.SIGNATURES)))
    diff = {fn: (sig(clin_rules, fn), sig(b2b_rules, fn)) for fn in Bb.SIGNATURES
            if not (sig(clin_rules, fn) == sig(b2b_rules, fn) == Bb.SIGNATURES[fn])}
    check("each of the %d SIGNATURES is defined identically in drafting's code_template.js and code_b2b_template.js"
          % len(Bb.SIGNATURES), not diff, diff)

    print("\nclinical output")
    check("n8n/workflows/*.json byte-identical before and after every build here", shipped_hashes() == before)
    # Content, not line endings: core.autocrlf=true checks the files out CRLF and the stage builders (which
    # run_tests.py runs first) write LF, so `git status` lists them although not a byte of content changed.
    g = subprocess.run(["git", "-C", REPO, "diff", "--ignore-cr-at-eol", "--stat", "HEAD", "--", "n8n/workflows"],
                       capture_output=True, text=True)
    u = subprocess.run(["git", "-C", REPO, "ls-files", "--others", "--exclude-standard", "--", "n8n/workflows"],
                       capture_output=True, text=True)
    check("n8n/workflows/*.json match git HEAD (content; no new file)",
          g.returncode == 0 and not g.stdout.strip() and not u.stdout.strip(), g.stdout + u.stdout)

    print("\n%d passed, %d failed" % (PASSES[0], len(FAILS)))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
