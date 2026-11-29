"""Structure tests for the GPU gate as shipped (W4): where it sits, what it probes, what it never does.

    python n8n/gpu_gate/test_gate.py

Reads the shipped n8n/workflows/{enrichment,scoring,gpu-nudge,daily-digest}.json, and builds into temp dirs for
the site-config, model-API and T7 cases (never into n8n/workflows/).
"""
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
WF = os.path.join(REPO, "n8n", "workflows")
sys.path.insert(0, HERE)
import gate  # noqa: E402

FAILS = []


def check(name, ok, got=None):
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or got is None else "  -- got %r" % (got,)))
    if not ok:
        FAILS.append(name)


def load(name, d=WF):
    with io.open(os.path.join(d, name), encoding="utf-8") as fh:
        return json.load(fh)


def node(wf, name):
    return next(n for n in wf["nodes"] if n["name"] == name)


def targets(wf, src, branch=0):
    outs = wf["connections"].get(src, {}).get("main", [])
    return [e["node"] for e in (outs[branch] if branch < len(outs) else [])]


def sources(wf, dst):
    return sorted(s for s, o in wf["connections"].items() for br in o.get("main", []) for e in br if e["node"] == dst)


def probe_base(wf):
    m = re.search(r"const GATE = (\{.*?\});\n", node(wf, gate.PROBE)["parameters"]["jsCode"])
    o = json.loads(m.group(1))["ollama"]
    return "%s://%s:%d" % (o["scheme"], o["host"], o["port"]), json.loads(m.group(1))


def build(stage, env_extra, out_env, out_file):
    tmp = tempfile.mkdtemp(prefix="w4t-build-")
    env = dict(os.environ, **env_extra)
    env[out_env] = os.path.join(tmp, out_file) if out_env != "SCOUT_BUILD_OUT" else tmp
    p = subprocess.run([sys.executable, os.path.join(REPO, "n8n", stage, "build_workflow.py")], env=env,
                       capture_output=True, text=True, cwd=REPO)
    return p, tmp


print("GPU gate (n8n/gpu_gate)\n")

for fname, stage, queue in (("enrichment.json", "enrichment", "Get Ingested Batch"),
                            ("scoring.json", "scoring", "Get Enriched Batch")):
    wf = load(fname)
    names = [n["name"] for n in wf["nodes"]]
    check("%s: the gate's four nodes are there, once" % stage, all(names.count(n) == 1 for n in gate.NODE_NAMES))
    check("%s: both triggers run the gate first" % stage,
          targets(wf, "Every 30 Minutes") == [gate.ENTRY] and targets(wf, "Manual Trigger") == [gate.ENTRY])
    check("%s: Settings -> Probe -> GPU Available?" % stage,
          targets(wf, gate.ENTRY) == [gate.PROBE] and targets(wf, gate.PROBE) == [gate.CHECK])
    check("%s: GPU up -> Config -> %s (the batch as before)" % (stage, queue),
          targets(wf, gate.CHECK, 0) == ["Config"] and targets(wf, "Config") == [queue])
    check("%s: GPU down -> the skip node, which leads nowhere" % stage,
          targets(wf, gate.CHECK, 1) == [gate.SKIP] and gate.SKIP not in wf["connections"])
    check("%s: nothing but the gate reaches the queue read (Config's only input is GPU Available?)" % stage,
          sources(wf, "Config") == [gate.CHECK])
    pn = node(wf, gate.PROBE)
    check("%s: the probe never retries and never errors the run" % stage,
          not pn.get("retryOnFail") and node(wf, gate.ENTRY).get("retryOnFail") is None)
    base, cfg = probe_base(wf)
    calls = [n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.httpRequest" and "/api/generate" in
             n["parameters"].get("url", "")]
    check("%s: the probe asks the same server the Ollama call calls" % stage,
          len(calls) == 1 and calls[0]["parameters"]["url"] == base + "/api/generate", (base, [c["parameters"]["url"]
                                                                                          for c in calls]))
    check("%s: on site pc that is today's host.docker.internal:11434" % stage, base == "http://host.docker.internal:11434")
    check("%s: model-API branch not built (D8: off by default)" % stage,
          cfg["api_branch"] is False and gate.USE_API not in names and "api.anthropic.com" not in json.dumps(wf))
    check("%s: the default timeout is the schema's 3 s" % stage, cfg["default_timeout_s"] == 3)
    check("%s: gate settings read only the settings table, one row always" % stage,
          node(wf, gate.ENTRY)["parameters"]["query"] == gate.SETTINGS_SQL)

# The probe is not an Ollama "caller" for n8n/scoring/test_ollama_calls.py (it never calls /api/generate and loads
# no model); this is the invariant that matters instead: one base URL for probe and call, per workflow (above).

# Site config: cloud -> the PC's WireGuard address, in the probe and in the call.
sites = tempfile.mkdtemp(prefix="w4t-sites-")
for s in ("pc", "cloud", "sim"):
    shutil.copy(os.path.join(REPO, "deploy", "sites", s + ".json"), sites)
check("gate.ollama_base_url('cloud') is the PC over WireGuard", gate.ollama_base_url("cloud") == "http://10.77.0.2:11434")
p, out = build("enrichment", {"SCOUT_SITE": "cloud", "SCOUT_SITES_DIR": sites}, "ENRICHMENT_OUT", "e.json")
wfc = load("e.json", out)
check("enrichment built for cloud probes and calls 10.77.0.2:11434", p.returncode == 0 and
      probe_base(wfc)[0] == "http://10.77.0.2:11434" and
      node(wfc, "Ollama Extract")["parameters"]["url"] == "http://10.77.0.2:11434/api/generate", p.stderr[-300:])
shutil.rmtree(out, ignore_errors=True)
for bad in ("https://x:11434", "http://x:11434/", "http://x", "http://x:11434/api"):
    try:
        gate.parse_base_url(bad)
        check("refuses ollama_base_url %r" % bad, False)
    except ValueError:
        check("refuses ollama_base_url %r" % bad, True)

# The model-API switch: a stage cannot wire the branch while MODEL_API_BUILT is False; with it, the IF exists.
wf = load("enrichment.json")
base_nodes = [n for n in wf["nodes"] if n["name"] not in gate.NODE_NAMES]
base_conn = copy.deepcopy(wf["connections"])
for n in gate.NODE_NAMES:
    base_conn.pop(n, None)
for o in base_conn.values():
    for br in o["main"]:
        for e in br:
            if e["node"] == gate.ENTRY:
                e["node"] = "Config"
try:
    gate.splice(copy.deepcopy(base_nodes), copy.deepcopy(base_conn), "Config", "enrichment", {}, api_entry="Config")
    check("api_entry is refused while the model API is off", False)
except AssertionError:
    check("api_entry is refused while the model API is off", True)
gate.MODEL_API_BUILT = True
nn, cc = copy.deepcopy(base_nodes), copy.deepcopy(base_conn)
gate.splice(nn, cc, "Config", "enrichment", {}, api_entry="Get Ingested Batch")
gate.MODEL_API_BUILT = False
check("with the branch built: GPU down -> Use Model API? -> api entry / skip",
      cc[gate.CHECK]["main"][1][0]["node"] == gate.USE_API and cc[gate.USE_API]["main"][0][0]["node"] == "Get Ingested Batch"
      and cc[gate.USE_API]["main"][1][0]["node"] == gate.SKIP)
check("API_FALLBACK documents the call and the key it needs", gate.API_FALLBACK["url"] == "https://api.anthropic.com/v1/messages"
      and "TENANT_<ID>_ANTHROPIC_API_KEY" in gate.API_FALLBACK["key"] and gate.API_FALLBACK["enabled_in_builds"] is False)

# The digest line and the nudge count the same leads.
dg = load("daily-digest.json")
q = node(dg, "Load Digest")["parameters"]["query"]
indented = "\n".join("          " + ln for ln in gate.BACKLOG_SQL.splitlines())
check("Load Digest selects gpu_backlog from gate.BACKLOG_SQL", indented in q and "AS gpu_backlog," in q)
check("Build Digest prints the line", "gpuLine(row.gpu_backlog, z)" in node(dg, "Build Digest")["parameters"]["jsCode"])
nw = load("gpu-nudge.json")
check("gpu-nudge.json is workflow gpunudge01, in SENDING_SET", nw["id"] == "gpunudge01" and nw["active"] is False)
ind2 = "\n".join("  " + ln for ln in gate.BACKLOG_SQL.splitlines())
check("Load Backlog and Claim Nudge use the same backlog query", ind2 in node(nw, "Load Backlog")["parameters"]["query"]
      and ind2 in node(nw, "Claim Nudge")["parameters"]["query"])
claim = node(nw, "Claim Nudge")["parameters"]["query"]
check("Claim Nudge: ON CONFLICT on the day, active site only, re-derived limits",
      "ON CONFLICT (nudge_day) DO NOTHING" in claim and "w.site_state = 'active'" in claim and
      gate.THRESHOLD_SQL in claim and gate.MAX_AGE_SQL in claim)
check("Send Nudge is reached only from Claimed? (true)", sources(nw, "Send Nudge") == ["Claimed?"] and
      targets(nw, "Claimed?", 0) == ["Send Nudge"] and targets(nw, "Claimed?", 1) == [])
sn = node(nw, "Send Nudge")
check("Send Nudge: plain text, no n8n footer, the outreach SMTP credential, From = tenant.json",
      sn["parameters"]["emailFormat"] == "text" and sn["parameters"]["options"]["appendAttribution"] is False
      and sn["credentials"]["smtp"]["id"] == "novascoutSmtp01"
      and sn["parameters"]["fromEmail"] == '"Abdullah Amir" <abdullah@amitrixlabs.com>')
check("the nudge's day is the digest's (same zone)", "AT TIME ZONE 'Asia/Karachi'" in claim and
      "AT TIME ZONE 'Asia/Karachi'" in q)
check("the nudge probes the same Ollama as enrichment", probe_base(nw)[0] == probe_base(load("enrichment.json"))[0])

# T7: a dry tenant's nudge signs as that tenant even with the operator's NOVASCOUT_* exported.
tdir = tempfile.mkdtemp(prefix="w4t-tenants-")
with io.open(os.path.join(REPO, "tenants", "_template", "tenant.json"), encoding="utf-8") as fh:
    tpl = json.load(fh)
tpl.update({"id": "drytest", "sites": ["sim"], "slot": 5})
tpl["sender"]["name"], tpl["mailbox"]["address"] = "Dry Tester", "dry@dryrun.invalid"
os.makedirs(os.path.join(tdir, "drytest"))
with io.open(os.path.join(tdir, "drytest", "tenant.json"), "w", encoding="utf-8") as fh:
    json.dump(tpl, fh)
ambient = {"NOVASCOUT_SENDER_NAME": "Ambient Person", "NOVASCOUT_MAILBOX_ADDRESS": "ambient@ambient.example",
           "SCOUT_TENANT": "drytest", "SCOUT_SITE": "sim", "SCOUT_TENANTS_DIR": tdir}
p, out = build("gpu_gate", ambient, "SCOUT_BUILD_OUT", "")
body = io.open(os.path.join(out, "gpu-nudge.json"), encoding="utf-8").read() if p.returncode == 0 else ""
check("T7: dry tenant build signs from its tenant.json, no NOVASCOUT_* value in the output",
      p.returncode == 0 and '\\"Dry Tester\\" <dry@dryrun.invalid>' in body and "Ambient" not in body
      and "ambient.example" not in body, p.stderr[-300:])
p2 = subprocess.run([sys.executable, os.path.join(HERE, "build_workflow.py")], capture_output=True, text=True,
                    env=dict(os.environ, SCOUT_TENANT="drytest", SCOUT_SITE="sim", SCOUT_TENANTS_DIR=tdir,
                             SCOUT_BUILD_OUT="", GPUNUDGE_OUT=""))
check("a non-amitrix build refuses to write n8n/workflows/", p2.returncode != 0 and "SCOUT_BUILD_OUT" in p2.stderr)
shutil.rmtree(out, ignore_errors=True)
shutil.rmtree(tdir, ignore_errors=True)
shutil.rmtree(sites, ignore_errors=True)

print("\n%d failed" % len(FAILS))
sys.exit(1 if FAILS else 0)
