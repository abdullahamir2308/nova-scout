"""The b2b builder's library: everything build_workflow.py, seed_tenant.py and the tests share.

docs/tenancy.md section 8b: for a `market: b2b` tenant this builds `ingestCsv01`, `ingestOverture01` and the
b2b versions of `enrichment01`, `scoring0001`, `drafting0001` (same ids, so Send and the rest are shared), and
the baked `code_b2b_template.js` the sendtrack build embeds for b2b follow-ups.

Rule T7: nothing here reads a NOVASCOUT_* variable or the root .env. Tenant values come from
tenants/<id>/tenant.json (via tenants.tenant), general rules from NovaScout_MasterRef.md and the shipped
clinical sources (read-only: the Ollama settings, the country tables).
"""
import io
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
from tenants import tenant as tenantlib  # noqa: E402

MASTER_REF = os.path.join(REPO, "NovaScout_MasterRef.md")
README = os.path.join(HERE, "README.md")
CLINICAL_WORKFLOWS = os.path.join(REPO, "n8n", "workflows")

PG_CRED = {"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}}
B2B_SOURCES = ("b2b-csv", "b2b-overture")
NICHE = "accounts"
# Where a tenant's lead files are mounted, read-only, in its n8n container: inside n8n 2.x's default
# N8N_RESTRICT_FILE_ACCESS_TO (~/.n8n-files), so the Read/Write Files node may read them and nothing else.
LEAD_FILES_DIR = "/home/node/.n8n-files/scout-leads"
OVERTURE_FILE = "overture_places.json"
CONTACT_GATE = 50          # Section 9 Workflow 3 / 3b: fit_score >= 50 is looked up and drafted
FIT_SCORES = {"fits": 75, "unclear": 45}
FIT_ENUM = ["fits", "does_not_fit", "unclear"]

WORKFLOW_FILES = {
    "ingestCsv01": "ingestion-csv.json",
    "ingestOverture01": "ingestion-overture.json",
    "enrichment01": "enrichment.json",
    "scoring0001": "scoring.json",
    "drafting0001": "drafting.json",
}


def _read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def js(name):
    return _read(os.path.join(HERE, name))


# ---------------------------------------------------------------------------------------------------------
# General rules, parsed from where they already live (never retyped)
# ---------------------------------------------------------------------------------------------------------

def clock_countries(doc=None):
    """Section 12's business-hours clock table, country names (the drafting builder's parse)."""
    doc = doc if doc is not None else _read(MASTER_REF)
    anchor = re.search(r"\*\*Business-hours clocks[^\n]*\*\*", doc)
    assert anchor, "Section 12 'Business-hours clocks' heading not found in %s" % MASTER_REF
    table = re.search(r"\n\| Country \| Standard offset \| Weekend \| Tier \|\r?\n\|[-|]+\|\r?\n(.*?)(?:\r?\n\r?\n|\Z)",
                      doc[anchor.end():], re.S)
    assert table, "no clock table follows the 'Business-hours clocks' heading"
    names = [ln.strip().strip("|").split("|")[0].strip() for ln in table.group(1).splitlines()]
    assert len(names) > 100 and len(set(names)) == len(names), "Section 12 clock table looks wrong: %d" % len(names)
    return names


def iso2_map():
    """ISO 3166 alpha-2 -> Section 12 spelling, from the shipped Overture screen (n8n/sites/open_sources)."""
    src = _read(os.path.join(REPO, "n8n", "sites", "open_sources", "candidates.js"))
    m = re.search(r"const ISO2 = \{(.*?)\n\};", src, re.S)
    assert m, "ISO2 table not found in n8n/sites/open_sources/candidates.js"
    pairs = re.findall(r"([A-Z]{2}): (?:'([^']*)'|\"([^\"]*)\")", m.group(1))
    out = {k: a or b for k, a, b in pairs}
    assert len(out) > 100, out
    return out


def excluded_tlds():
    """Section 12's row-level screen: country-code domains of excluded jurisdictions (scraper/geography.py)."""
    src = _read(os.path.join(REPO, "scraper", "geography.py"))
    m = re.search(r"EXCLUDED_TLDS = \{(.*?)\}", src, re.S)
    assert m, "EXCLUDED_TLDS not found in scraper/geography.py"
    return sorted(re.findall(r'"([a-z0-9-]+)"', m.group(1)))


def ollama_settings():
    """The one model / num_ctx / keep_alive of the pipeline, read from both clinical builders, which must
    agree (Master Ref Section 3; n8n/scoring/test_ollama_calls.py checks the shipped JSON the same way)."""
    found = []
    for stage in ("enrichment", "scoring"):
        src = _read(os.path.join(REPO, "n8n", stage, "build_workflow.py"))
        m = re.search(r'^OLLAMA_MODEL = "([^"]+)"\nOLLAMA_NUM_CTX = (\d+)\nOLLAMA_KEEP_ALIVE = "([^"]+)"', src, re.M)
        assert m, "Ollama settings not found in n8n/%s/build_workflow.py" % stage
        found.append((m.group(1), int(m.group(2)), m.group(3)))
    assert found[0] == found[1], "the clinical builders disagree on the Ollama call: %r" % found
    return {"model": found[0][0], "num_ctx": found[0][1], "keep_alive": found[0][2]}


# ---------------------------------------------------------------------------------------------------------
# The tenant
# ---------------------------------------------------------------------------------------------------------

def tenant_context(t):
    """What the b2b workflows need from a loaded tenant (tenants.tenant.load), checked."""
    if t.get("market") != "b2b":
        raise ValueError("tenant %r is market %r; the b2b builder builds market b2b only" % (t["id"], t.get("market")))
    clocks = clock_countries()
    extra = [c["country"] for c in t["business_hours"].get("extra_clocks", [])]
    all_clocks = sorted(set(clocks) | set(extra))
    icp = t["icp"]["countries"]
    if "*" in icp:
        icp_countries = ["*"]
    else:
        unknown = [c for c in icp if c not in all_clocks]
        if unknown:
            raise ValueError("icp.countries %r have no business-hours clock (Master Ref Section 12 or "
                             "business_hours.extra_clocks); Send could never send to them" % unknown)
        icp_countries = list(icp)
    opt = t.get("opt_out", {})
    if t["kind"] == "client" and not opt.get("enabled", True):
        raise ValueError("a client tenant always carries the opt-out line (docs/tenancy.md section 5)")
    opt_text = opt.get("text") if opt.get("enabled", True) else None
    if opt_text is not None:
        assert "\n" not in opt_text and opt_text == opt_text.strip(), "opt_out.text must be one line"
    sender = t["sender"]
    for k in ("name", "title"):
        if "\n" in sender[k] or sender[k] != sender[k].strip():
            raise ValueError("sender.%s must be one line" % k)
    site = t.get("_site") or {}
    base = site.get("ollama_base_url")
    if not base:
        raise ValueError("no ollama_base_url: load the tenant with a site (docs/tenancy.md section 8b)")
    return {
        "id": t["id"],
        "kind": t["kind"],
        "dry": tenantlib.is_dry(t["id"]),
        "sender_name": sender["name"],
        "sender_title": sender["title"],
        "opt_out_text": opt_text,
        "icp_description": t["icp"]["description"],
        "icp_countries": icp_countries,
        "clock_countries": all_clocks,
        "default_country": icp_countries[0] if len(icp_countries) == 1 and icp_countries[0] != "*" else None,
        "ollama_url": base.rstrip("/") + "/api/generate",
        "lead_files": lead_files(t),
    }


def lead_files(t):
    """The lead files the ingest workflows read: [{type, host_path, container_path, file_name, ...}].

    W1 mounts exactly these, read-only, into the tenant's n8n container (n8n/b2b/README.md). A CSV path is
    relative to the tenant dir, must stay inside it, end in .csv and never be secrets.env; the Overture file
    is <tenant dir>/overture_places.json, written by overture_harvest.py."""
    d = os.path.abspath(t["_dir"])
    out = []
    names = set()
    for i, src in enumerate(t["lead_sources"]):
        if src["type"] == "csv":
            rel = src["path"]
            host = os.path.abspath(os.path.join(d, rel))
            if os.path.isabs(rel) or os.path.commonpath([d, host]) != d:
                raise ValueError("lead_sources[%d].path %r leaves the tenant directory" % (i, rel))
            base = os.path.basename(host)
            if not base.lower().endswith(".csv") or base.lower() == "secrets.env":
                raise ValueError("lead_sources[%d].path %r is not a .csv file" % (i, rel))
            if not re.match(r"^[A-Za-z0-9._-]+$", base) or base in names:
                raise ValueError("lead_sources[%d].path %r: the file name must be unique and plain" % (i, rel))
            names.add(base)
            out.append({"type": "csv", "host_path": host, "file_name": base,
                        "container_path": LEAD_FILES_DIR + "/" + base})
        elif src["type"] == "overture":
            if any(f["type"] == "overture" for f in out):
                raise ValueError("one overture lead source per tenant (put every category and location in it)")
            out.append({"type": "overture", "host_path": os.path.join(d, OVERTURE_FILE), "file_name": OVERTURE_FILE,
                        "container_path": LEAD_FILES_DIR + "/" + OVERTURE_FILE,
                        "categories": list(src["categories"]), "locations": list(src["locations"])})
        else:
            raise ValueError("lead source %r is clinical; a b2b tenant uses csv and overture" % src["type"])
    return out


def bake(src, values, where):
    """Substitute __KEY__ build placeholders with JSON literals; refuse a missing or a leftover one."""
    for k, v in values.items():
        token = "__%s__" % k
        if token not in src:
            raise AssertionError("%s has no %s -- a substituted constant that is not there is never substituted"
                                 % (where, token))
        src = src.replace(token, json.dumps(v, ensure_ascii=False))
    left = sorted(set(re.findall(r"__[A-Z0-9_]+__", src)))
    if left:
        raise AssertionError("%s still has unsubstituted placeholders %r" % (where, left))
    return src


# ---------------------------------------------------------------------------------------------------------
# The template
# ---------------------------------------------------------------------------------------------------------

# B2B_TEMPLATE_FILE: test_b2b_template_mutations.py points the build at a mutated copy (never a tenant value).
TEMPLATE_FILE = os.environ.get("B2B_TEMPLATE_FILE") or os.path.join(HERE, "code_b2b_template.js")
WORDING_CONSTANTS = ["SUBJECT", "GREETING_NAMED", "GREETING_UNNAMED", "INTRO_LINE", "FACT_LINE_SITE",
                     "FACT_LINE_CATEGORY_CITY", "FACT_LINE_CITY", "FACT_LINE_CATEGORY", "FACT_LINE_COMPANY",
                     "SIGN_OFF_LINE", "FOLLOW_UP_1_LINE", "FOLLOW_UP_2_LINE", "QUOTE_HEADER"]
# The functions the sendtrack build calls on the clinical template (TEMPLATE_USED), and the rest of the
# clinical file's public shape, each with its argument list.
SIGNATURES = {"str": "v", "renderFirstTouch": "t", "renderFollowUp": "f", "gate": "ctx, clockKeys",
              "holdTags": "ctx, clockKeys", "withTags": "variant, tags", "fill": "template, v",
              "greeting": "email, contactName", "addressing": "email, contactName",
              "cleanCompany": "raw, fallback", "pickSmykm": "facts", "firstName": "name"}


def template_src(path=None):
    return _read(path or TEMPLATE_FILE)


def template_constants(src):
    """The wording constants as Python strings (JS double-quoted literals; \\" is the only escape used)."""
    out = {}
    for name in WORDING_CONSTANTS:
        m = re.search(r'^const %s = "((?:[^"\\]|\\.)*)";$' % name, src, re.M)
        if not m:
            raise AssertionError("code_b2b_template.js: const %s not found as one double-quoted line" % name)
        out[name] = json.loads('"' + m.group(1) + '"')
    return out


def wording_block(consts):
    return "\n".join("%s: %s" % (k, consts[k]) for k in WORDING_CONSTANTS)


def readme_wording(readme=None):
    doc = _read(readme or README)
    m = re.search(r"\*\*b2b template wording -- LOCKED[^\n]*\*\*\s*\n+```text\n(.*?)\n```", doc, re.S)
    if not m:
        raise AssertionError("n8n/b2b/README.md has no '**b2b template wording -- LOCKED ...**' fenced block")
    return m.group(1)


def baked_template(ctx, src=None):
    """code_b2b_template.js with the tenant's sender and opt-out line substituted -- the file the sendtrack
    build embeds (above its 'Node body' marker) for a b2b tenant's follow-ups. The clock list in the node
    body is substituted too (the sendtrack build uses its own)."""
    return bake(src if src is not None else template_src(), {
        "SENDER_NAME": ctx["sender_name"],
        "SENDER_TITLE": ctx["sender_title"],
        "OPT_OUT_TEXT": ctx["opt_out_text"],
        "SEND_CLOCK_COUNTRIES": ctx["clock_countries"],
    }, "code_b2b_template.js")


# Claims used only to exercise the template at build time (never sent; the real ones are the tenant's).
FIXTURE_CLAIMS = [
    {"code": "D1", "slot": "description", "body": "Acme builds booking software for independent warehouses."},
    {"code": "B1", "slot": "benefit", "body": "Carriers book their own delivery slots online instead of calling."},
    {"code": "P1", "slot": "proof", "body": "Twelve warehouses in Hamburg already run on it."},
    {"code": "L1", "slot": "link", "body": "A two-minute overview: https://acme.example/overview"},
    {"code": "A1", "slot": "ask", "body": "Would a short call next week be useful?"},
]

_CHECK_JS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const lib = src.slice(0, src.indexOf('// Node body'));
const api = new Function(lib + '\nreturn { renderFirstTouch, renderFollowUp, messageProblems, SIGN_OFF, OPT_OUT_TEXT };')();
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = cases.map(function (c) {
  try {
    return c.followUp ? { ok: true, r: api.renderFollowUp(c.followUp) } : { ok: true, r: api.renderFirstTouch(c.firstTouch) };
  } catch (e) { return { ok: false, error: String(e && e.message || e) }; }
});
process.stdout.write(JSON.stringify({ out: out, sign_off: api.SIGN_OFF, opt_out: api.OPT_OUT_TEXT }));
"""


def _sample_cases():
    facts = {
        "site": {"fact": "own 12,000 m2 warehouse in Hamburg-Billbrook", "fact_source_url": "https://fitco.example/",
                 "city": "Hamburg", "category": "logistics service"},
        "category_city": {"fact": "", "fact_source_url": "", "city": "Hamburg", "category": "logistics service"},
        "city": {"fact": "", "fact_source_url": "", "city": "Hamburg", "category": ""},
        "category": {"fact": "", "fact_source_url": "", "city": "", "category": "logistics service"},
        "company": {"fact": "", "fact_source_url": "", "city": "", "category": ""},
    }
    people = [("jane.doe@fitco.example", "Jane Doe"), ("info@fitco.example", "Jane Doe"), ("", "")]
    cases = []
    for kind, f in facts.items():
        for email, name in people:
            for claims in (FIXTURE_CLAIMS, [c for c in FIXTURE_CLAIMS if c["slot"] in ("description", "ask")]):
                cases.append({"kind": kind, "firstTouch": {"lead_id": 7, "company_name": "FitCo Logistics GmbH",
                              "domain": "fitco.example", "email": email, "contact_name": name, "facts": f,
                              "claims": claims}})
    # Without a description or an ask there is no first touch at all.
    for missing in ("description", "ask"):
        cases.append({"kind": "no-" + missing, "expect_skip": True, "firstTouch": {
            "lead_id": 9, "company_name": "FitCo", "domain": "fitco.example", "email": "jane.doe@fitco.example",
            "contact_name": "Jane Doe", "facts": facts["company"],
            "claims": [c for c in FIXTURE_CLAIMS if c["slot"] != missing]}})
    first = None
    for n in (1, 2):
        cases.append({"kind": "follow-up-%d" % n, "followUp": {
            "lead_id": 8, "n": n, "company_name": "Moss Freight Ltd", "domain": "moss.example",
            "email": "sam@moss.example", "contact_name": "Sam Moss", "first_subject": "A question for Moss Freight",
            "first_body": first, "first_sent_at": "2026-11-20T10:00:00Z"}})
    return cases


def _fill_like_js(template, v):
    s = template
    if "company" in v:
        name = v["company"]
        s = s.replace("{company}'s", name + ("'" if name.lower().endswith("s") else "'s"))
    for k, val in v.items():
        s = s.replace("{" + k + "}", str(val))
    return s


def check_template(ctx, src=None):
    """Render every kind of b2b email with the baked template and refuse the build when one breaks a rule:
    an invented claim (a sentence that is neither a locked line nor a library claim), a second URL, the
    opt-out line missing or not last, the sign-off missing, a placeholder left, a model call, a line about
    the offer in the template's own words ("we" / "our" / "us"). Returns the rendered samples."""
    raw = src if src is not None else template_src()
    consts = template_constants(raw)
    block = wording_block(consts)
    if block != readme_wording():
        raise AssertionError("code_b2b_template.js's wording differs from n8n/b2b/README.md's LOCKED block. "
                             "Change the README first (the operator approves wording), then the code.\n"
                             "code renders:\n%s" % block)
    for name, text in consts.items():
        if re.search(r"\b(we|our|us|ours)\b", text, re.I):
            raise AssertionError("the template line %s speaks for the sender's company (%r): only claims from the "
                                 "tenant's library may say what the sender offers" % (name, text))
        if re.search(r"(https?://|www\.)", text, re.I):
            raise AssertionError("the template line %s carries a URL: only a library link line may" % name)
    at = raw.find("// Node body")
    if at == -1:
        raise AssertionError("code_b2b_template.js has no '// Node body' marker -- the sendtrack build embeds above it")
    rules = raw[:at]
    if "$(" in rules or "$input" in rules:
        raise AssertionError("the rules section of code_b2b_template.js reads n8n data")
    code = re.sub(r"(^|[^:])//.*", r"\1", raw, flags=re.M)
    if re.search(r"api\.anthropic\.com|claude-|httpRequest|:11434|/api/generate", code):
        raise AssertionError("code_b2b_template.js calls a model or the network; a template draft calls nothing")
    for fn, args in SIGNATURES.items():
        if not re.search(r"^function %s\(%s\) \{$" % (re.escape(fn), re.escape(args)), rules, re.M):
            raise AssertionError("code_b2b_template.js no longer defines %s(%s) above 'Node body' (the clinical "
                                 "template's signature, docs/tenancy.md section 8b)" % (fn, args))

    baked = baked_template(ctx, raw)
    import tempfile
    tmpd = tempfile.mkdtemp(prefix="b2bcheck-")
    try:
        tpl_path = os.path.join(tmpd, "tpl.js")
        chk_path = os.path.join(tmpd, "check.js")
        with io.open(tpl_path, "w", encoding="utf-8") as fh:
            fh.write(baked)
        with io.open(chk_path, "w", encoding="utf-8") as fh:
            fh.write(_CHECK_JS)
        cases = _sample_cases()
        # The follow-ups quote a real first touch.
        first = _run_node(chk_path, tpl_path, cases[:1])["out"][0]
        if not first.get("ok") or not first["r"].get("ok"):
            raise AssertionError("the template could not render a first touch: %r" % first)
        for c in cases:
            if "followUp" in c:
                c["followUp"]["first_body"] = first["r"]["body"]
        res = _run_node(chk_path, tpl_path, cases)
    finally:
        import shutil
        shutil.rmtree(tmpd, ignore_errors=True)

    sign_off = res["sign_off"]
    opt = res["opt_out"]
    if sign_off[1:] != [ctx["sender_name"], ctx["sender_title"]]:
        raise AssertionError("the template signs %r, not the tenant's sender" % (sign_off,))
    if opt != ctx["opt_out_text"]:
        raise AssertionError("the template's opt-out line %r is not the tenant's %r" % (opt, ctx["opt_out_text"]))
    claim_bodies = {c["code"]: c["body"] for c in FIXTURE_CLAIMS}
    for c, r in zip(cases, res["out"]):
        if not r.get("ok"):
            raise AssertionError("rendering %s threw: %s" % (c["kind"], r.get("error")))
        d = r["r"]
        if c.get("expect_skip"):
            if d.get("ok"):
                raise AssertionError("%s: a first touch was written without a library %s claim" % (c["kind"], c["kind"][3:]))
            continue
        if "firstTouch" in c and not d.get("ok"):
            raise AssertionError("a first touch with a description and an ask was not written: %r" % d)
        body = d["body"]
        _assert_message(body, ctx, sign_off, c["kind"])
        if d.get("problems"):
            raise AssertionError("%s: the template's own check finds %r" % (c["kind"], d["problems"]))
        # Every sentence accounted for.
        used = d.get("claims") or []
        if "firstTouch" in c:
            offered = [x["code"] for x in c["firstTouch"]["claims"]]
            if not set(used) <= set(offered) or not {"D1", "A1"} <= set(used):
                raise AssertionError("%s: the draft reports claims %r, offered %r" % (c["kind"], used, offered))
        rest = body
        for code in used:
            if claim_bodies[code] not in rest:
                raise AssertionError("%s: claim %s is not in the text verbatim" % (c["kind"], code))
            rest = rest.replace(claim_bodies[code], "")
        for line in body.split("\n"):
            if line.startswith(">"):
                rest = rest.replace(line, "", 1)
        values = {"company": d["company"], "sender_name": ctx["sender_name"], "sender_title": ctx["sender_title"]}
        if "firstTouch" in c:
            f = c["firstTouch"]["facts"]
            values.update({"fact": f["fact"], "city": f["city"], "category": f["category"]})
            first_name = "Jane" if c["firstTouch"]["email"].startswith("jane") else None
        else:
            first_name = "Sam"
        if first_name:
            values["first_name"] = first_name
        fixed = sorted((_fill_like_js(consts[k], values) for k in WORDING_CONSTANTS if k != "SUBJECT"
                        and k != "QUOTE_HEADER"), key=len, reverse=True)
        for text in fixed:
            if "{" not in text:
                rest = rest.replace(text, "")
        rest = re.sub(r"On [^\n]* wrote:", "", rest)
        for line in sign_off + ([opt] if opt else []):
            rest = rest.replace(line, "")
        if rest.strip():
            raise AssertionError("%s: the email says something that is neither a locked template line nor a claim "
                                 "from the library (an invented claim?): %r" % (c["kind"], rest.strip()[:300]))
    return list(zip(cases, res["out"]))


def _run_node(chk, tpl, cases):
    p = subprocess.run(["node", chk, tpl], input=json.dumps(cases), capture_output=True, text=True, encoding="utf-8")
    if p.returncode:
        raise AssertionError("the template failed to load or run in node: %s" % p.stderr[-1500:])
    return json.loads(p.stdout)


URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()]+", re.I)


def _assert_message(body, ctx, sign_off, kind):
    if len(URL_RE.findall(body)) > 1:
        raise AssertionError("%s: more than one URL in the email (Send allows one)" % kind)
    if re.search(r"<[a-z!/]|utm_|\?[a-z_]+=", body, re.I):
        raise AssertionError("%s: HTML or a tracking parameter in the email" % kind)
    if re.search(r"\{[a-z0-9_]+\}", body, re.I):
        raise AssertionError("%s: a placeholder reached the email" % kind)
    lines = body.split("\n")
    if "\n" + "\n".join(sign_off[1:]) + "\n" not in "\n" + body + "\n":
        raise AssertionError("%s: the sender's name and title lines are missing" % kind)
    opt = ctx["opt_out_text"]
    if opt:
        if not (lines[-1] == opt and lines[-2] == "" and lines[-3] != "" and lines.count(opt) == 1):
            raise AssertionError("%s: the opt-out line is not the last line after one blank line, exactly once "
                                 "(docs/tenancy.md section 8e)" % kind)
    elif ctx["kind"] == "client":
        raise AssertionError("a client tenant's email must carry the opt-out line")
