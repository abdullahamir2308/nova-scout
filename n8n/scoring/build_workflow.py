"""Assemble n8n/workflows/scoring.json from the tested Code-node sources.

Same contract as the enrichment generator: the .js files are read verbatim and
embedded, so the JS that was tested standalone is byte-identical to the JS that
ships inside the workflow.

This generator additionally holds the spec-drift guards for Workflow 3. Three
locked lists live in NovaScout_MasterRef.md and are needed inside an n8n Code
node, which cannot import a shared module:

    Section 12  target geographies      -> 25 points, the largest single weight
    Section  9  fit-score weights       -> the formula itself
    Section  9  therapeutic-area enum   -> how 'Oncology' is recognised

Each is parsed out of the doc here and asserted against code_evaluate.js. A
divergence fails the build loudly instead of silently shipping a formula that
no longer matches the spec. When one fires, the fix is to update the JS to match
the doc -- never the other way round.
"""
import io
import json
import os
import re

# ClinicalTrials.gov (operator brief 2026-10-30): one request dispatched every 6 s -- n8n's HTTP batching
# dispatches on the interval without waiting for the answer (HttpRequestV3), so this is the ceiling:
# 10 a minute per workflow, 30 if Scoring, Drafting and Drafting - Research Sites all ran at once.
# Measured before (2026-10-28/29, 250 ms): a 25-request burst in 6 s, 58 requests in the busiest minute.
CTGOV_INTERVAL_MS = 6000
CTGOV_USER_AGENT = "NovaScoutBot/1.0 (+https://github.com/abdullahamir2308/nova-scout)"
assert CTGOV_INTERVAL_MS >= 6000, "ClinicalTrials.gov: keep requests well under 50 a minute"

HERE = os.path.dirname(os.path.abspath(__file__))
# --- W4 GPU gate (n8n/gpu_gate/gate.py; docs/CLOUD_PLAN.md section 5) -------------------------------------
import sys  # noqa: E402
# Next to this stage, or -- for test_drift_guards.py, which builds a copy of this directory in a temp dir --
# under the directory the build was started from.
sys.path.insert(0, next(d for d in (os.path.join(HERE, "..", "gpu_gate"), os.path.join(os.getcwd(), "..", "gpu_gate"),
                                    os.path.join(os.getcwd(), "n8n", "gpu_gate"))
                        if os.path.isfile(os.path.join(d, "gate.py"))))
import gate as gpu_gate  # noqa: E402
# --- end W4 -------------------------------------------------------------------------------------------------

# --- tenancy (W2, docs/tenancy.md section 8b) ---------------------------------------------------------------
# The tenant and site this build is for: SCOUT_TENANT / SCOUT_SITE, default amitrix on pc (n8n/workflows/,
# byte-identical to before tenancy). For any other tenant nothing NOVASCOUT_* is read (rule T7) and the output
# goes to SCOUT_BUILD_OUT.
import sys  # noqa: E402
_root = next((d for d in [os.path.join(HERE, "..", ".."), os.environ.get("SCOUT_REPO", "")]
              + [os.path.join(os.getcwd(), *[".."] * _i) for _i in range(6)]
              if d and os.path.isfile(os.path.join(d, "tenants", "tenant.py"))), None)
if _root is None:  # a drift test may run a copy of this stage outside the repo; its cwd is inside it
    raise SystemExit("tenants/tenant.py not found next to this stage or above the working directory "
                     "(set SCOUT_REPO to the repo root)")
sys.path.append(os.path.abspath(_root))
from tenants import tenant as _tenant  # noqa: E402
TENANT_ID, SITE, TENANT = _tenant.build_target()
OUT = _tenant.build_out_file(TENANT_ID, SITE, "scoring.json", os.environ.get("SCORING_OUT"), os.path.join(HERE, "..", "workflows"))
# The site's Ollama (docs/tenancy.md section 7): pc/sim http://host.docker.internal:11434, cloud the PC over
# WireGuard.
OLLAMA_URL = _tenant.ollama_base_url(SITE) + "/api/generate"
# --- end tenancy ------------------------------------------------------------------------------------------

MASTER_REF = _tenant.legacy_env(
    "NOVASCOUT_MASTER_REF", os.path.join(HERE, "..", "..", "NovaScout_MasterRef.md"), TENANT_ID
)


def js(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


def _doc():
    with io.open(MASTER_REF, encoding="utf-8") as fh:
        return fh.read()


PG_CRED = {"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}}


# ---------------------------------------------------------------------------
# Spec parsers
# ---------------------------------------------------------------------------

def load_target_geographies(doc=None):
    """Parse the ICP geography list out of Section 12.

    Anchored on the '**Geographies:**' label rather than on a line number, so
    the section can move. A formatting change that breaks this parse fails the
    build, which beats silently scoring 25 points against a stale list.
    """
    doc = doc if doc is not None else _doc()
    m = re.search(r"\*\*Geographies:\*\*\s*([^\n]+)", doc)
    if not m:
        raise AssertionError(
            "geography list not found in %s -- expected a line containing "
            "'**Geographies:** ...'" % MASTER_REF
        )
    raw = m.group(1).strip().rstrip(".")
    geos = [g.strip() for g in raw.split(",") if g.strip()]
    if len(geos) < 2:
        raise AssertionError("geography list in %s looks empty: %r" % (MASTER_REF, geos))
    if len(set(geos)) != len(geos):
        raise AssertionError("geography list in %s contains duplicates: %r" % (MASTER_REF, geos))
    return geos


def load_extended_geography_points(doc=None):
    """Section 12, '**Extended geographies (N points):**' -- what every
    non-core, non-excluded country earns of the geography weight."""
    doc = doc if doc is not None else _doc()
    m = re.search(r"\*\*Extended geographies \((\d+) points\):\*\*", doc)
    if not m:
        raise AssertionError(
            "extended-geography points not found in %s -- expected "
            "'**Extended geographies (N points):** ...' in Section 12" % MASTER_REF
        )
    return int(m.group(1))


def load_excluded_jurisdictions(doc=None):
    """Section 12, '**Excluded jurisdictions (checked <date>):** A, B, C.'"""
    doc = doc if doc is not None else _doc()
    m = re.search(r"\*\*Excluded jurisdictions[^*\n]*\*\*\s*([^\n]+)", doc)
    if not m:
        raise AssertionError(
            "excluded jurisdictions not found in %s -- expected a line "
            "'**Excluded jurisdictions (checked ...):** ...' in Section 12" % MASTER_REF
        )
    raw = m.group(1).strip().rstrip(".")
    names = [n.strip() for n in raw.split(",") if n.strip()]
    if len(names) < 2:
        raise AssertionError("excluded-jurisdictions list in %s looks empty: %r" % (MASTER_REF, names))
    if len(set(names)) != len(names):
        raise AssertionError("excluded-jurisdictions list in %s contains duplicates: %r" % (MASTER_REF, names))
    return names


# Maps a weights-table row label to the factor key used in the JS. Matching on a
# distinctive substring rather than the full label so a wording tweak in the doc
# does not fail the build, while a row that disappears entirely still does.
WEIGHT_ROW_KEYS = [
    ("geography", r"geograph"),
    ("trials", r"clinicaltrials\.gov"),
    ("founder", r"founder"),
    ("oncology", r"oncology"),
    ("employees", r"employee count"),
    ("site", r"site quality"),
]


def load_weights(doc=None):
    """Parse the weighted fit-score table out of Section 9, Workflow 3."""
    doc = doc if doc is not None else _doc()
    anchor = re.search(r"\*\*Weighted fit score[^\n]*\*\*", doc)
    if not anchor:
        raise AssertionError(
            "fit-score table not found in %s -- expected a line containing "
            "'**Weighted fit score ...**'" % MASTER_REF
        )
    tail = doc[anchor.end():]

    # Bound the parse to the ONE contiguous table immediately after the heading.
    # Scanning the whole remainder of the doc would pull in unrelated tables
    # (Section 13's open-items table, for one), and stopping at the first N
    # matched rows would let a factor appended to the end of this table slip
    # through unread -- which is exactly the drift this guard exists to catch.
    block = re.search(r"\n((?:\|[^\n]*\n)+)", tail)
    if not block:
        raise AssertionError("no weight table follows the heading in %s" % MASTER_REF)
    rows = re.findall(r"^\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*$", block.group(1), re.M)
    if not rows:
        raise AssertionError("no weight table rows follow the heading in %s" % MASTER_REF)

    weights = {}
    for label, value in rows:
        low = label.lower()
        if low in ("factor", "---"):
            continue
        for key, pattern in WEIGHT_ROW_KEYS:
            if re.search(pattern, low):
                if key in weights:
                    raise AssertionError(
                        "weight table in %s matched %r twice (row %r)" % (MASTER_REF, key, label)
                    )
                weights[key] = int(value)
                break
        else:
            # An unrecognised row means the spec grew a factor the code does not
            # implement. That must fail, not be skipped.
            raise AssertionError(
                "weight table row %r in %s matches no known factor -- the spec has a "
                "factor code_evaluate.js does not implement" % (label, MASTER_REF)
            )

    missing = [k for k, _ in WEIGHT_ROW_KEYS if k not in weights]
    if missing:
        raise AssertionError("weight table in %s is missing rows for %r" % (MASTER_REF, missing))
    total = sum(weights.values())
    if total != 100:
        raise AssertionError(
            "fit-score weights in %s sum to %d, not 100: %r" % (MASTER_REF, total, weights)
        )
    return weights


def load_therapeutic_areas(doc=None):
    """Parse the locked taxonomy enum out of Section 9's taxonomy section."""
    doc = doc if doc is not None else _doc()
    anchor = re.search(r"\*\*Therapeutic area taxonomy[^\n]*\*\*", doc)
    if not anchor:
        raise AssertionError(
            "taxonomy section not found in %s -- expected a line containing "
            "'**Therapeutic area taxonomy ...**'" % MASTER_REF
        )
    block = re.search(r"\n```\n(.*?)\n```", doc[anchor.end():], re.S)
    if not block:
        raise AssertionError("no fenced list follows the taxonomy heading in %s" % MASTER_REF)
    areas = [ln.strip() for ln in block.group(1).splitlines() if ln.strip()]
    if len(areas) < 2:
        raise AssertionError("taxonomy in %s looks empty: %r" % (MASTER_REF, areas))
    return areas


TARGET_GEOGRAPHIES = load_target_geographies()
EXTENDED_GEOGRAPHY_POINTS = load_extended_geography_points()
EXCLUDED_JURISDICTIONS = load_excluded_jurisdictions()
WEIGHTS = load_weights()
THERAPEUTIC_AREAS = load_therapeutic_areas()

# An extended country is worth less than a core one and more than nothing -- an
# award at or above the full weight would make the core/extended split void.
assert 0 < EXTENDED_GEOGRAPHY_POINTS < WEIGHTS["geography"], (
    "extended-geography points (%d) must be between 0 and the geography weight (%d) in %s"
    % (EXTENDED_GEOGRAPHY_POINTS, WEIGHTS["geography"], MASTER_REF)
)
_overlap = sorted(set(TARGET_GEOGRAPHIES) & set(EXCLUDED_JURISDICTIONS))
assert not _overlap, (
    "a country is both a core geography and an excluded jurisdiction in %s: %r" % (MASTER_REF, _overlap)
)


def load_trialsites_bands(doc=None):
    """Section 9, Workflow 3, 'Active trials for a Trialsites lead' -- the bands
    table, highest band first per component."""
    doc = doc or _doc()
    t = re.search(r"\n\| Trialsites component \| At least \| Points \|\r?\n\|[-|:]+\|\r?\n(.*?)(?:\r?\n\r?\n|\Z)",
                  doc, re.S)
    assert t, "the 'Trialsites component | At least | Points' table is missing from %s" % MASTER_REF
    out = {"recent_trials_3yr": [], "trial_count": [], "site_tier": {}}
    for line in t.group(1).splitlines():
        comp, least, pts = [c.strip() for c in line.strip().strip("|").split("|")]
        if comp == "site_tier":
            out["site_tier"][least] = int(pts)
        elif comp in out:
            out[comp].append([int(least), int(pts)])
        else:
            raise AssertionError("unknown Trialsites component %r in %s" % (comp, MASTER_REF))
    for comp in ("recent_trials_3yr", "trial_count"):
        assert out[comp] == sorted(out[comp], reverse=True), "%s bands must be listed highest first" % comp
    return out


# ---------------------------------------------------------------------------
# Drift guards against code_evaluate.js
# ---------------------------------------------------------------------------

def _js_string_array(src, name):
    m = re.search(r"const %s = \[(.*?)\];" % re.escape(name), src, re.S)
    assert m, "%s array not found in code_evaluate.js" % name
    return re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(1))


def _assert_evaluate_matches_spec():
    src = js("code_evaluate.js")

    found_geo = _js_string_array(src, "TARGET_GEOGRAPHIES")
    assert found_geo == TARGET_GEOGRAPHIES, (
        "target geographies drifted between the Master Ref and code_evaluate.js:\n"
        "  doc (%s): %r\n  js:  %r"
        % (os.path.basename(MASTER_REF), TARGET_GEOGRAPHIES, found_geo)
    )

    found_excluded = _js_string_array(src, "EXCLUDED_JURISDICTIONS")
    assert found_excluded == EXCLUDED_JURISDICTIONS, (
        "excluded jurisdictions drifted between the Master Ref and code_evaluate.js:\n"
        "  doc (%s): %r\n  js:  %r"
        % (os.path.basename(MASTER_REF), EXCLUDED_JURISDICTIONS, found_excluded)
    )

    m = re.search(r"const EXTENDED_GEOGRAPHY_POINTS = (\d+);", src)
    assert m, "EXTENDED_GEOGRAPHY_POINTS not found in code_evaluate.js"
    assert int(m.group(1)) == EXTENDED_GEOGRAPHY_POINTS, (
        "extended-geography points drifted between the Master Ref and code_evaluate.js:\n"
        "  doc (%s): %d\n  js:  %s"
        % (os.path.basename(MASTER_REF), EXTENDED_GEOGRAPHY_POINTS, m.group(1))
    )

    # Every alias must resolve to a locked name, or an alias could quietly
    # introduce a jurisdiction the doc never excluded.
    am = re.search(r"const EXCLUDED_ALIASES = \{(.*?)\n\};", src, re.S)
    assert am, "EXCLUDED_ALIASES object not found in code_evaluate.js"
    alias_targets = set(re.findall(r":\s*'((?:[^'\\]|\\.)*)'\s*,", am.group(1)))
    stray = sorted(alias_targets - set(EXCLUDED_JURISDICTIONS))
    assert not stray, (
        "EXCLUDED_ALIASES in code_evaluate.js points at jurisdictions the Master Ref does not "
        "exclude: %r" % (stray,)
    )

    found_areas = _js_string_array(src, "THERAPEUTIC_AREAS")
    assert found_areas == THERAPEUTIC_AREAS, (
        "therapeutic-area taxonomy drifted between the Master Ref and code_evaluate.js:\n"
        "  doc (%s): %r\n  js:  %r"
        % (os.path.basename(MASTER_REF), THERAPEUTIC_AREAS, found_areas)
    )

    m = re.search(r"const WEIGHTS = \{(.*?)\};", src, re.S)
    assert m, "WEIGHTS object not found in code_evaluate.js"
    found_weights = {k: int(v) for k, v in re.findall(r"(\w+)\s*:\s*(\d+)", m.group(1))}
    assert found_weights == WEIGHTS, (
        "fit-score weights drifted between the Master Ref and code_evaluate.js:\n"
        "  doc (%s): %r\n  js:  %r" % (os.path.basename(MASTER_REF), WEIGHTS, found_weights)
    )

    # The trials weight lives in code_score.js, because that is the node the
    # ClinicalTrials.gov result arrives at. Guard it there too, or the one
    # factor the model never sees could drift unnoticed.
    m = re.search(r"const WEIGHT_TRIALS = (\d+);", js("code_score.js"))
    assert m, "WEIGHT_TRIALS not found in code_score.js"
    assert int(m.group(1)) == WEIGHTS["trials"], (
        "trials weight drifted: doc says %d, code_score.js says %s"
        % (WEIGHTS["trials"], m.group(1))
    )

    # Section 9, "Active trials for a Trialsites lead": the bands in the doc and
    # in code_evaluate.js must be the same, and the top bands must add up to the
    # trials weight -- a site lead can never be worth more than 20 here.
    ts_doc = load_trialsites_bands(doc=_doc())
    tm = re.search(r"const TRIALSITES_TRIALS = \{(.*?)\n\};", src, re.S)
    assert tm, "TRIALSITES_TRIALS not found in code_evaluate.js"
    ts_js = {
        "recent_trials_3yr": [[int(a), int(b)] for a, b in re.findall(
            r"\[(\d+), (\d+)\]", re.search(r"recent_trials_3yr: \[(.*?)\],\n", tm.group(1)).group(1))],
        "trial_count": [[int(a), int(b)] for a, b in re.findall(
            r"\[(\d+), (\d+)\]", re.search(r"trial_count: \[(.*?)\],\n", tm.group(1)).group(1))],
        "site_tier": {k: int(v) for k, v in re.findall(r"([AB]): (\d+)", re.search(r"site_tier: \{(.*?)\}", tm.group(1)).group(1))},
    }
    assert ts_js == ts_doc, (
        "Trialsites trial bands drifted between the Master Ref and code_evaluate.js:\n  doc: %r\n  js:  %r"
        % (ts_doc, ts_js))
    top = ts_doc["recent_trials_3yr"][0][1] + ts_doc["trial_count"][0][1] + max(ts_doc["site_tier"].values())
    assert top == WEIGHTS["trials"], (
        "the Trialsites bands' maximum is %d, but the trials weight is %d" % (top, WEIGHTS["trials"]))

    # Section 12 locks the employee band and Section 9 the enterprise cutoff.
    m = re.search(r"const EMPLOYEE_BAND = \{ min: (\d+), max: (\d+) \};", src)
    assert m, "EMPLOYEE_BAND not found in code_evaluate.js"
    band = (int(m.group(1)), int(m.group(2)))
    doc = _doc()
    assert re.search(r"\*\*Company:\*\*\s*%d[-–]%d employees" % band, doc), (
        "employee band %r in code_evaluate.js does not match Section 12's "
        "'**Company:** N-M employees'" % (band,)
    )
    m = re.search(r"const ENTERPRISE_OVER = (\d+);", src)
    assert m, "ENTERPRISE_OVER not found in code_evaluate.js"
    assert re.search(r"Employee estimate > %s \(enterprise CRO\)" % m.group(1), doc), (
        "enterprise cutoff %s in code_evaluate.js does not match Section 9's "
        "'Employee estimate > N (enterprise CRO)'" % m.group(1)
    )


_assert_evaluate_matches_spec()


# ---------------------------------------------------------------------------
# Ollama rationale call
# ---------------------------------------------------------------------------

RATIONALE_SCHEMA = {
    "type": "object",
    "properties": {"rationale": {"type": "string"}},
    "required": ["rationale"],
}

# Pretty-printed on purpose: a compact json.dumps emits runs like `"string"}}`,
# and that `}}` closes the surrounding n8n {{ }} expression early -- the node
# then fails with a bare "invalid syntax". Indenting puts every closing brace on
# its own line so `}}` never occurs.
_schema_js = json.dumps(RATIONALE_SCHEMA, indent=2).replace("\n", "\n  ")

# One model, one context size and one keep-alive for every Ollama call in the
# pipeline (Enrichment and Scoring): a call that differs in model tag or num_ctx
# makes Ollama load a second copy or reload the runner. keep_alive 5m (operator
# decision 2026-10-30): the model unloads after 5 idle minutes instead of holding
# its VRAM and host commit forever. A request's keep_alive overrides the server's
# OLLAMA_KEEP_ALIVE. n8n/scoring/test_ollama_calls.py checks both shipped
# workflows agree.
OLLAMA_MODEL = "qwen3.5:9b"
OLLAMA_NUM_CTX = 16384
OLLAMA_KEEP_ALIVE = "5m"

OLLAMA_BODY = (
    "={{ JSON.stringify({\n"
    "  model: '" + OLLAMA_MODEL + "',\n"
    "  keep_alive: '" + OLLAMA_KEEP_ALIVE + "',\n"
    "  system: $json.system_prompt,\n"
    "  prompt: $json.prompt,\n"
    "  stream: false,\n"
    "  think: false,\n"
    "  format: " + _schema_js + ",\n"
    "  options: { temperature: 0.2, presence_penalty: 0, num_ctx: " + str(OLLAMA_NUM_CTX) + ", num_predict: 400 }\n"
    "}) }}"
)

assert OLLAMA_BODY.count("}}") == 1 and OLLAMA_BODY.endswith("}}"), \
    "schema JSON reintroduced a `}}` that would truncate the n8n expression"
assert "{{" not in OLLAMA_BODY[2:], "unexpected `{{` inside the expression body"


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

BATCH_SQL = """-- One query, one row per lead. enrichments.lead_id is UNIQUE (migration 002),
-- so this join cannot fan out; blocklist membership is resolved here rather
-- than by a second node, because Postgres already has the index for it.
SELECT l.id AS lead_id,
       l.domain,
       l.company_name,
       l.country,
       e.therapeutic_areas,
       e.phases,
       e.founder_name,
       e.founder_linkedin,
       e.employee_estimate,
       e.has_chatbot,
       e.chatbot_vendor,
       e.site_quality_notes,
       e.raw_extraction,
       l.source,
       (b.domain IS NOT NULL) AS blocklisted,
       b.reason              AS blocklist_reason,
       ts.location_id        AS ts_location_id,
       ts.site_tier          AS ts_site_tier,
       ts.trial_count        AS ts_trial_count,
       ts.recent_trials_3yr  AS ts_recent_trials_3yr,
       ts.active_recruiting  AS ts_active_recruiting,
       sls.facility_name     AS sls_facility_name,
       sls.ctgov_recruiting  AS sls_ctgov_recruiting,
       sls.has_contact_form  AS sls_has_contact_form,
       sls.has_mailto        AS sls_has_mailto,
       sls.name_kind         AS sls_name_kind
  FROM leads l
  JOIN enrichments e ON e.lead_id = l.id
  LEFT JOIN blocklist b ON b.domain = l.domain
  -- A Trialsites lead's strongest location (migration 019; Section 9, Workflow 3,
  -- "Active trials for a Trialsites lead"). One row at most, so the join cannot
  -- fan out; a network's locations are never summed.
  LEFT JOIN LATERAL (
    SELECT c.location_id, c.site_tier, c.trial_count, c.recent_trials_3yr, c.active_recruiting
      FROM site_candidates c
     WHERE c.lead_id = l.id
     ORDER BY c.recent_trials_3yr DESC, c.site_tier, c.trial_count DESC, c.location_id
     LIMIT 1
  ) ts ON true
  -- A research-site lead's source facts (migration 025): the strict
  -- facility-level recruiting count and what the verification fetch saw. One
  -- row per lead at most (primary key), so this cannot fan out either.
  LEFT JOIN site_lead_sources sls ON sls.lead_id = l.id
 WHERE l.status = 'enriched'
 ORDER BY l.id
 LIMIT $1;"""

WRITE_SQL = """-- Write the score and advance the lead in ONE statement, so a crash between
-- the two cannot leave a lead scored-but-still-queued (or advanced with no
-- score row). Re-running the batch is then safe.
--
-- The write is an UPSERT keyed on scores_lead_id_key (migration 003). Re-scoring
-- a lead -- after a reweighted formula, a re-queue, or a ClinicalTrials.gov
-- outage -- updates its row in place instead of adding a second one. That is the
-- lesson migration 002 learned on enrichments, applied here before it could bite.
WITH payload AS (
  SELECT $1::jsonb AS p
), ins AS (
  INSERT INTO scores (lead_id, fit_score, disqualified, disqualify_reason, rationale)
  SELECT
    (p->>'lead_id')::bigint,
    (p->>'fit_score')::int,
    COALESCE((p->>'disqualified')::boolean, false),
    p->>'disqualify_reason',
    p->>'rationale'
  FROM payload
  ON CONFLICT (lead_id) DO UPDATE SET
    fit_score         = EXCLUDED.fit_score,
    disqualified      = EXCLUDED.disqualified,
    disqualify_reason = EXCLUDED.disqualify_reason,
    rationale         = EXCLUDED.rationale,
    -- Refreshed so scored_at always dates the score actually stored.
    scored_at         = now()
  RETURNING lead_id, disqualified
)
-- Section 8's status flow: enriched -> scored | disqualified.
UPDATE leads
   SET status = CASE WHEN (SELECT disqualified FROM ins) THEN 'disqualified' ELSE 'scored' END,
       updated_at = now()
 WHERE id = (SELECT lead_id FROM ins)
   AND status = 'enriched'
RETURNING id AS lead_id, domain, status;"""


# ---------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------

def boolean_condition(cid, expr, expect_true):
    return {
        "options": {
            "caseSensitive": True,
            "leftValue": "",
            "typeValidation": "strict",
            "version": 2,
        },
        "conditions": [
            {
                "id": cid,
                "leftValue": expr,
                "rightValue": expect_true,
                "operator": {
                    "type": "boolean",
                    "operation": "true" if expect_true else "false",
                    "singleValue": True,
                },
            }
        ],
        "combinator": "and",
    }


nodes = [
    {
        "parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
        "name": "Every 30 Minutes",
        "type": "n8n-nodes-base.scheduleTrigger",
        "typeVersion": 1.2,
        "position": [-760, 40],
        "notes": "Section 9 Workflow 3: cron, batch where status='enriched'. Queue-driven, so a missed run just means the next one catches up (build rule 4).",
    },
    {
        "parameters": {},
        "name": "Manual Trigger",
        "type": "n8n-nodes-base.manualTrigger",
        "typeVersion": 1,
        "position": [-760, 220],
    },
    {
        "parameters": {
            "assignments": {
                "assignments": [
                    {"id": "batchsize", "name": "batch_size", "value": 25, "type": "number"}
                ]
            },
            "options": {},
        },
        "name": "Config",
        "type": "n8n-nodes-base.set",
        "typeVersion": 3.4,
        "position": [-540, 130],
        "notes": "Bounded batch (build rule 5). Larger than Workflow 2's 10 because the expensive call here is a fast ClinicalTrials.gov lookup, and only leads that survive the disqualifiers reach the GPU at all.",
    },
    {
        "parameters": {
            "operation": "executeQuery",
            "query": BATCH_SQL,
            "options": {"queryReplacement": "={{ [$json.batch_size] }}"},
        },
        "name": "Get Enriched Batch",
        "type": "n8n-nodes-base.postgres",
        "typeVersion": 2.7,
        "position": [-320, 130],
        "credentials": PG_CRED,
        "notes": "Oldest-first queue read (Section 7 idempotency rule). Query parameters are passed as an array so a value containing a comma is never split.",
        "alwaysOutputData": False,
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_evaluate.js")},
        "name": "Evaluate Lead",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [-100, 130],
        "notes": (
            "Hard disqualifiers and every weighted factor except the trials lookup, all "
            "deterministic (build rule 3). Null is never treated as evidence: the >500-employee "
            "and not-a-CRO rules fire only on a confirmed value, and null employee_estimate / "
            "founder fields take a half-weight neutral rather than a zero.\n\n"
            "The 'no functioning website' disqualifier fires only when NO rung got an HTTP "
            "response. A 403 proves the site exists, so a WAF-blocked lead is scored low and "
            "flagged needs_recheck instead of being killed permanently (Section 9)."
        ),
    },
    {
        "parameters": {
            "conditions": boolean_condition("dq", "={{ $json.disqualified }}", True),
            "options": {},
        },
        "name": "Disqualified?",
        "type": "n8n-nodes-base.if",
        "typeVersion": 2.2,
        "position": [120, 130],
        "notes": "Section 9: hard disqualifiers run FIRST. A disqualified lead never reaches the ClinicalTrials.gov API or the GPU.",
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_disqualified.js")},
        "name": "Build Disqualified Payload",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [340, 20],
        "notes": "Writes the disqualify reason as human-readable prose for the review queue (Section 9's 'visibility over spot-checking'), deterministically -- the reason a rule fired is a fact, not something worth a token.",
    },
    {
        "parameters": {
            "method": "GET",
            "url": "https://clinicaltrials.gov/api/v2/studies",
            "sendQuery": True,
            "queryParameters": {
                "parameters": [
                    {"name": "query.spons", "value": "={{ $json.ctgov_sponsor }}"},
                    {"name": "filter.overallStatus", "value": "RECRUITING"},
                    {"name": "countTotal", "value": "true"},
                    {"name": "pageSize", "value": "1"},
                    {"name": "fields", "value": "NCTId"},
                ]
            },
            "sendHeaders": True,
            "headerParameters": {"parameters": [{"name": "User-Agent", "value": CTGOV_USER_AGENT}]},
            "options": {
                "timeout": 30000,
                "batching": {"batch": {"batchSize": 1, "batchInterval": CTGOV_INTERVAL_MS}},
            },
        },
        "name": "ClinicalTrials.gov Lookup",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [340, 240],
        "onError": "continueRegularOutput",
        "retryOnFail": True,
        "maxTries": 2,
        "waitBetweenTries": 2000,
        "notes": (
            "Section 9: per-candidate lookup on a company name we already have, NOT a bulk "
            "discovery source. No API key. countTotal=true is what makes totalCount appear at "
            "all; pageSize=1 keeps the response small because only the count is scored.\n\n"
            "company_name is sent verbatim. Stripping legal suffixes was tried and measured "
            "against 30 real leads: it changed one result, and that one was a false positive "
            "('A-Pharma s.r.o.' -> 'A-Pharma' matched 20 unrelated trials). See README.\n\n"
            "The query.locn fallback the spec mentions is NOT implemented -- measured, it "
            "returns 254-2470 recruiting trials for every target country, which would award "
            "the full 20 points to every lead. See README."
        ),
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_score.js")},
        "name": "Compute Fit Score",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [560, 240],
        "notes": "Sums the weighted factors and builds the rationale prompt. The score is final before the model is called, so a bad rationale can never move a lead in the ranking.",
    },
    {
        "parameters": {
            "conditions": boolean_condition("writable", "={{ $json.write }}", True),
            "options": {},
        },
        "name": "Drop Failed Lookups",
        "type": "n8n-nodes-base.filter",
        "typeVersion": 2.2,
        "position": [780, 240],
        "notes": (
            "If ClinicalTrials.gov did not answer, the lead is dropped and stays 'enriched' so "
            "the next run retries it. Without this, an API outage would write a whole batch of "
            "scores that are silently 20 points low and look perfectly valid afterwards. Same "
            "self-healing shape as Workflow 2's 'Drop Failed Calls'."
        ),
    },
    {
        "parameters": {
            "conditions": boolean_condition("groundable", "={{ $json.groundable }}", True),
            "options": {},
        },
        "name": "Groundable?",
        "type": "n8n-nodes-base.if",
        "typeVersion": 2.2,
        "position": [1000, 240],
        "notes": (
            "Section 9 Workflow 4's grounding guard, applied here: a small model fabricates when "
            "under-informed. A lead whose site never yielded readable text has no facts to write "
            "a rationale from, so it keeps the deterministic one rather than being handed to the "
            "model to invent something plausible."
        ),
    },
    {
        "parameters": {
            "method": "POST",
            "url": OLLAMA_URL,
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": OLLAMA_BODY,
            "options": {
                "timeout": 300000,
                "batching": {"batch": {"batchSize": 1, "batchInterval": 0}},
            },
        },
        "name": "Ollama Rationale",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [1220, 160],
        "onError": "continueRegularOutput",
        "retryOnFail": True,
        "maxTries": 2,
        "waitBetweenTries": 2000,
        "notes": (
            "/api/generate, NOT /api/chat -- on /api/chat, think:false silently disables `format` "
            "grammar enforcement and the model answers in prose (measured on Ollama 0.30.10 + "
            "qwen3.5:9b during Workflow 2).\n\n"
            "presence_penalty 0 (the model ships with 1.5, which drops copied values), num_ctx "
            "16384, think:false. temperature 0.2 rather than Workflow 2's 0.1: this is the one "
            "node writing prose for a human, and 0.1 made every paragraph open the same way.\n\n"
            "batchSize 1 keeps calls serial to match OLLAMA_NUM_PARALLEL=1."
        ),
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_rationale.js")},
        "name": "Attach Rationale",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [1440, 160],
        "notes": "Swaps the model's paragraph in and keeps the score breakdown. A failed or too-short generation falls back to the deterministic rationale -- an Ollama outage costs prose quality here, not a scoring run.",
    },
    {
        "parameters": {
            "operation": "executeQuery",
            "query": WRITE_SQL,
            "options": {"queryReplacement": "={{ [JSON.stringify($json.payload)] }}"},
        },
        "name": "Write Score & Advance",
        "type": "n8n-nodes-base.postgres",
        "typeVersion": 2.7,
        "position": [1660, 130],
        "credentials": PG_CRED,
        "notes": "The whole payload goes in as one jsonb parameter, so unicode and embedded commas are handled by Postgres rather than by string splicing. The AND status='enriched' guard makes a concurrent or repeated run a no-op instead of a double write.",
    },
]

# --- Guard: the schedule cannot depend on the host being up at one moment ----
#
# Section 7's idempotency rule: "the host machine will be off some of the time.
# No workflow may assume its schedule fired." Two ways to break it, both of
# which this stage is one edit away from:
#
#   a fixed slot        `days`/1 + triggerAtHour compiles to one cron a day at
#                       that hour and nothing else. Ingestion was set that way
#                       (23:00 Asia/Karachi) and on a laptop that is off at
#                       night it mostly never fired at all.
#   a clock-value gate  n8n 2.35.7's recurrenceCheck gates an hours, days or
#                       weeks interval above 1 on the CLOCK VALUE of the last
#                       run -- (hour - lastHour + 24) % 24 >= N -- kept across
#                       restarts in staticData. Follow-Ups' "Every 6 Hours"
#                       stored hour 0 and skipped its only tick in nine days,
#                       at 00:00 PKT on 2026-10-02, with leads due.
#
# Minutes are counted on absolute elapsed minutes in that function, so a
# minutes interval is safe.
for _n in nodes:
    if _n["type"] != "n8n-nodes-base.scheduleTrigger":
        continue
    for _iv in _n["parameters"]["rule"]["interval"]:
        for _pin in ("triggerAtHour", "triggerAtDay", "triggerAtDayOfMonth", "triggerAtMinute"):
            assert _pin not in _iv, (
                "%s: schedule %r pins %s, so it has one moment to fire in. Section 7: 'No "
                "workflow may assume its schedule fired.'" % (_n["name"], _iv, _pin))
        _field = _iv.get("field")
        assert not (_field in ("hours", "days", "weeks") and int(_iv.get(_field + "Interval", 1)) > 1), (
            "%s: schedule %r enters n8n's recurrenceCheck on a clock value (hour of day, day of "
            "year), not elapsed time -- on a host that sleeps, a due tick is silently skipped "
            "(Follow-Ups, 2026-10-02). Use a minutes interval, or an interval of 1."
            % (_n["name"], _iv))


connections = {
    "Every 30 Minutes": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Manual Trigger": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Config": {"main": [[{"node": "Get Enriched Batch", "type": "main", "index": 0}]]},
    "Get Enriched Batch": {"main": [[{"node": "Evaluate Lead", "type": "main", "index": 0}]]},
    "Evaluate Lead": {"main": [[{"node": "Disqualified?", "type": "main", "index": 0}]]},
    "Disqualified?": {
        "main": [
            [{"node": "Build Disqualified Payload", "type": "main", "index": 0}],
            [{"node": "ClinicalTrials.gov Lookup", "type": "main", "index": 0}],
        ]
    },
    "Build Disqualified Payload": {
        "main": [[{"node": "Write Score & Advance", "type": "main", "index": 0}]]
    },
    "ClinicalTrials.gov Lookup": {
        "main": [[{"node": "Compute Fit Score", "type": "main", "index": 0}]]
    },
    "Compute Fit Score": {"main": [[{"node": "Drop Failed Lookups", "type": "main", "index": 0}]]},
    "Drop Failed Lookups": {"main": [[{"node": "Groundable?", "type": "main", "index": 0}]]},
    "Groundable?": {
        "main": [
            [{"node": "Ollama Rationale", "type": "main", "index": 0}],
            [{"node": "Write Score & Advance", "type": "main", "index": 0}],
        ]
    },
    "Ollama Rationale": {"main": [[{"node": "Attach Rationale", "type": "main", "index": 0}]]},
    "Attach Rationale": {"main": [[{"node": "Write Score & Advance", "type": "main", "index": 0}]]},
}

# --- W4 GPU gate: before the batch is read, Ollama must answer GET /api/version within
# settings.gpu_probe_timeout_s (default 3 s). If it does not, the batch is skipped: no lead leaves 'enriched',
# the execution ends successfully, nothing retries (docs/CLOUD_PLAN.md section 5). Note the change for Scoring:
# until now an Ollama outage only cost the rationale's prose (Attach Rationale's fallback); now the batch waits.
gpu_gate.splice(nodes, connections, before="Config", stage="scoring", pg_cred=PG_CRED, site=SITE)
# --- end W4 -------------------------------------------------------------------------------------------------

workflow = {
    "id": "scoring0001",
    "name": "Scoring",
    "nodes": nodes,
    "connections": connections,
    "active": False,
    "settings": {"executionOrder": "v1"},
    "pinData": {},
}

os.makedirs(os.path.dirname(OUT), exist_ok=True)
with io.open(OUT, "w", encoding="utf-8", newline="\n") as fh:
    json.dump(workflow, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
print("wrote", os.path.abspath(OUT))
print("  geographies: %d, weights: %r (sum %d)" % (
    len(TARGET_GEOGRAPHIES), WEIGHTS, sum(WEIGHTS.values())))
