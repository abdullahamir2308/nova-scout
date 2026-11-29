"""The GPU gate (W4, docs/CLOUD_PLAN.md section 5; docs/tenancy.md section 8b) -- reusable by every stage build.

    import gate
    gate.splice(nodes, connections, before="Config", stage="enrichment", pg_cred=PG_CRED)

`splice` puts four nodes in front of `before` (every edge that went into `before` now goes into the gate):

    GPU Gate Settings  (Postgres)  settings.gpu_probe_timeout_s and settings.model_source, one row always
    GPU Gate Probe     (Code)      GET <ollama_base_url>/api/version within that timeout (code_probe.js)
    GPU Available?     (IF)        gpu_route == 'ollama'  -> `before` (the batch runs as it always did)
    GPU Offline: Batch Skipped (NoOp)  everything else    -> the execution ends here, successfully

Skipped means skipped: nothing is read from the queue, so every lead keeps its status; the execution's status is
`success`; there is no retry and no wait. The next scheduled run asks again.

The Ollama address is the site config's `ollama_base_url` (deploy/sites/<site>.json via tenants.tenant): on `pc`
it is today's `http://host.docker.internal:11434`, on `cloud` the PC's WireGuard address `http://10.77.0.2:11434`.
`ollama_endpoint("/api/generate")` gives the stage builds the same base for their Ollama call, so the gate always
probes the server the batch is about to call.

The model-API fallback (`settings.model_source = 'api'`) is wired but off: MODEL_API_BUILT is False, no stage
passes `api_entry`, so the gate routes 'api' to the skip node with a reason. API_FALLBACK documents exactly the
call the branch would make; nothing here or in any built workflow calls it.

Standard library only.
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
from tenants import tenant as _tenant  # noqa: E402

# ---------------------------------------------------------------------------------------------------------
# Defaults: tenants/schema.json is the authority (docs/tenancy.md section 5, `gpu_gate`)
# ---------------------------------------------------------------------------------------------------------
_GG = _tenant.schema()["properties"]["gpu_gate"]["properties"]
DEFAULT_PROBE_TIMEOUT_S = _GG["probe_timeout_s"]["default"]
MAX_PROBE_TIMEOUT_S = _GG["probe_timeout_s"]["maximum"]
DEFAULT_BACKLOG_THRESHOLD = _GG["backlog_threshold"]["default"]
DEFAULT_BACKLOG_MAX_AGE_DAYS = _GG["backlog_max_age_days"]["default"]
DEFAULT_API_MODEL = _tenant.schema()["properties"]["model"]["properties"]["api_model"]["default"]
assert (DEFAULT_PROBE_TIMEOUT_S, DEFAULT_BACKLOG_THRESHOLD, DEFAULT_BACKLOG_MAX_AGE_DAYS) == (3, 200, 3), (
    "tenants/schema.json gpu_gate defaults changed; docs/CLOUD_PLAN.md section 5 says 3 s / 200 / 3 days")

# D8: a hosted model API exists only as an off-by-default switch. No build includes the branch.
MODEL_API_BUILT = False

ENTRY = "GPU Gate Settings"
PROBE = "GPU Gate Probe"
CHECK = "GPU Available?"
USE_API = "Use Model API?"
SKIP = "GPU Offline: Batch Skipped"
NODE_NAMES = (ENTRY, PROBE, CHECK, SKIP)

# ---------------------------------------------------------------------------------------------------------
# The Ollama address
# ---------------------------------------------------------------------------------------------------------
_BASE_RE = re.compile(r"^(http)://([A-Za-z0-9.\-]+):(\d{1,5})$")


def parse_base_url(url):
    """'http://host:port' -> ('http', host, port). Anything else (https, a path, no port) is refused: the probe and
    the call are built from these three parts, and a base with a path would probe the wrong URL."""
    m = _BASE_RE.match(url or "")
    if not m:
        raise ValueError("ollama_base_url %r: expected http://<host>:<port> with no path" % (url,))
    port = int(m.group(3))
    if not 0 < port < 65536:
        raise ValueError("ollama_base_url %r: bad port" % (url,))
    return m.group(1), m.group(2), port


def ollama_base_url(site=None):
    """The site's Ollama base URL (docs/tenancy.md section 8b). site=None -> tenants.tenant.current()'s site."""
    if site is None:
        site = _tenant.current()[1]
    url = _tenant.site_config(site)["ollama_base_url"]
    parse_base_url(url)
    return url


def ollama_endpoint(path, site=None):
    assert path.startswith("/api/"), path
    return ollama_base_url(site) + path


# ---------------------------------------------------------------------------------------------------------
# SQL (base tables only -- leads, enrichments, settings -- so a statement that embeds it also runs on a database
# that has not had W4's migration, e.g. the live-schema copies the *_sql.py suites build)
# ---------------------------------------------------------------------------------------------------------
SETTINGS_SQL = """-- GPU Gate Settings (n8n/gpu_gate/gate.py): the tenant's gate settings (docs/tenancy.md section 5),
-- written by the settings sync. One row ALWAYS -- a Postgres node with no rows would end the
-- execution silently -- with '' for a missing key; GPU Gate Probe applies the defaults.
SELECT coalesce((SELECT value FROM settings WHERE key = 'gpu_probe_timeout_s'), '') AS probe_timeout_s,
       coalesce((SELECT value FROM settings WHERE key = 'model_source'), '')        AS model_source;"""

# Leads the GPU-gated stages would process: what Enrichment's queue read takes (status 'ingested') and what
# Scoring's takes (status 'enriched' with its enrichment row -- Scoring's batch is an inner join). Waiting since:
# an ingested lead since it was created (ingestion's upsert bumps updated_at on every new CSV, so updated_at would
# reset the clock on leads that never moved), an enriched one since its enrichment was written. One row always.
BACKLOG_SQL = """SELECT count(*) FILTER (WHERE l.status = 'ingested')::int                    AS to_enrich,
       count(*) FILTER (WHERE l.status = 'enriched' AND e.lead_id IS NOT NULL)::int AS to_score,
       count(*) FILTER (WHERE l.status = 'ingested'
                           OR (l.status = 'enriched' AND e.lead_id IS NOT NULL))::int AS waiting,
       min(CASE WHEN l.status = 'ingested' THEN l.created_at
                WHEN e.lead_id IS NOT NULL THEN e.enriched_at END)              AS oldest_since
  FROM leads l
  LEFT JOIN enrichments e ON e.lead_id = l.id
 WHERE l.status IN ('ingested', 'enriched')"""


def setting_int_sql(key, default, lo=1, hi=1000000):
    """A settings value as an int in SQL, the default when missing or malformed (never a cast error)."""
    v = "(SELECT value FROM settings WHERE key = '%s')" % key
    return ("(CASE WHEN %s ~ '^[0-9]{1,7}$' AND %s::int BETWEEN %d AND %d THEN %s::int ELSE %d END)"
            % (v, v, lo, hi, v, default))


THRESHOLD_SQL = setting_int_sql("gpu_backlog_threshold", DEFAULT_BACKLOG_THRESHOLD)
MAX_AGE_SQL = setting_int_sql("gpu_backlog_max_age_days", DEFAULT_BACKLOG_MAX_AGE_DAYS)

# ---------------------------------------------------------------------------------------------------------
# The model-API fallback -- documented, never called (docs/tenancy.md section 5, `model`)
# ---------------------------------------------------------------------------------------------------------
API_FALLBACK = {
    "enabled_in_builds": MODEL_API_BUILT,
    "switch": "settings.model_source = 'api' (from tenant.json model.source; default 'local')",
    "method": "POST",
    "url": "https://api.anthropic.com/v1/messages",
    "headers": {"x-api-key": "<the tenant's n8n credential of type anthropicApi>", "anthropic-version": "2023-06-01",
                "content-type": "application/json"},
    "key": "TENANT_<ID>_ANTHROPIC_API_KEY in tenants/<id>/secrets.env (amitrix: legacy ANTHROPIC_API_KEY), "
           "provisioned into that tenant's n8n as an anthropicApi credential -- never in workflow JSON",
    "body": {"model": "tenant.json model.api_model (default %s)" % DEFAULT_API_MODEL,
             "max_tokens": "the stage's num_predict (enrichment 1024, scoring 400)",
             "system": "the same system prompt the Ollama call sends",
             "messages": [{"role": "user", "content": "the same prompt the Ollama call sends"}],
             "output_config": {"format": {"type": "json_schema",
                                          "schema": "the same schema the Ollama call sends as `format`"}}},
    "response": "content[0].text is the JSON the Ollama call returns in `response`; an adapter node would hand it "
                "on as {response: <text>} so Normalise Extraction / Attach Rationale stay unchanged",
}


# ---------------------------------------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------------------------------------
def _js(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def probe_js(stage, base_url, api_branch=False):
    scheme, host, port = parse_base_url(base_url)
    cfg = {"stage": stage, "ollama": {"scheme": scheme, "host": host, "port": port},
           "default_timeout_s": DEFAULT_PROBE_TIMEOUT_S, "max_timeout_s": MAX_PROBE_TIMEOUT_S,
           "api_branch": bool(api_branch)}
    src = _js("code_probe.js")
    assert src.count("__GATE__") == 1
    return src.replace("__GATE__", json.dumps(cfg, sort_keys=True))


def _route_condition(cid, route):
    return {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
        "conditions": [{"id": cid, "leftValue": "={{ $json.gpu_route === '%s' }}" % route, "rightValue": True,
                        "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
        "combinator": "and",
    }


def gate_nodes(stage, pg_cred, base_url, origin=(0, 0), api_entry=None):
    x, y = origin
    nodes = [
        {"parameters": {"operation": "executeQuery", "query": SETTINGS_SQL, "options": {}},
         "name": ENTRY, "type": "n8n-nodes-base.postgres", "typeVersion": 2.7, "position": [x, y],
         "credentials": pg_cred,
         "notes": ("W4 GPU gate (n8n/gpu_gate). The gate's settings, one row always; missing keys fall back to "
                   "tenants/schema.json's defaults in the probe (timeout %d s, model_source local)."
                   % DEFAULT_PROBE_TIMEOUT_S)},
        {"parameters": {"jsCode": probe_js(stage, base_url, api_entry is not None)},
         "name": PROBE, "type": "n8n-nodes-base.code", "typeVersion": 2, "position": [x + 220, y],
         "notes": ("GET %s/api/version (loads no model) within settings.gpu_probe_timeout_s. One try, no retry: a "
                   "PC that is off is not an error, it is the normal state in cloud mode." % base_url)},
        {"parameters": {"conditions": _route_condition("gpuok", "ollama"), "options": {}},
         "name": CHECK, "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": [x + 440, y],
         "notes": "True: the batch runs exactly as before. False: the batch is skipped; the leads stay queued."},
        {"parameters": {}, "name": SKIP, "type": "n8n-nodes-base.noOp", "typeVersion": 1,
         "position": [x + 660, y + 160],
         "notes": ("The execution ends here, successfully, having read nothing from the queue. The probe's "
                   "`reason` says why (Ollama unreachable / timed out, or model_source=api in a build without the "
                   "API branch). The Daily Digest counts what is waiting; the GPU nudge asks for the PC.")},
    ]
    if api_entry is not None:
        nodes.append({"parameters": {"conditions": _route_condition("useapi", "api"), "options": {}},
                      "name": USE_API, "type": "n8n-nodes-base.if", "typeVersion": 2.2,
                      "position": [x + 660, y - 160],
                      "notes": "settings.model_source = 'api': the hosted-model branch (API_FALLBACK in gate.py)."})
    return nodes


def splice(nodes, connections, before, stage, pg_cred, api_entry=None, site=None, origin=None):
    """Put the gate in front of node `before`, in place. Returns the gate's node names."""
    names = {n["name"] for n in nodes}
    assert before in names, "no node %r to gate" % before
    assert not names & set(NODE_NAMES + (USE_API,)), "the gate is already spliced in"
    assert api_entry is None or api_entry in names, "no node %r for the API branch" % api_entry
    if api_entry is not None and not MODEL_API_BUILT:
        raise AssertionError("the model-API branch is off in this repo (gate.MODEL_API_BUILT, D8)")
    incoming = 0
    for src, outs in connections.items():
        for branch in outs.get("main", []):
            for e in branch:
                if e["node"] == before:
                    e["node"] = ENTRY
                    incoming += 1
    assert incoming, "nothing connects into %r -- the gate would never run" % before
    if origin is None:
        bx, by = next(n["position"] for n in nodes if n["name"] == before)
        origin = (bx - 220, by - 420)
    new = gate_nodes(stage, pg_cred, ollama_base_url(site), origin, api_entry)
    at = next(i for i, n in enumerate(nodes) if n["name"] == before)
    nodes[at:at] = new

    def edge(t):
        return [{"node": t, "type": "main", "index": 0}]
    connections[ENTRY] = {"main": [edge(PROBE)]}
    connections[PROBE] = {"main": [edge(CHECK)]}
    if api_entry is None:
        connections[CHECK] = {"main": [edge(before), edge(SKIP)]}
    else:
        connections[CHECK] = {"main": [edge(before), edge(USE_API)]}
        connections[USE_API] = {"main": [edge(api_entry), edge(SKIP)]}
    return [n["name"] for n in new]
