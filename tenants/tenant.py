"""Tenant loader -- the frozen Python API of docs/tenancy.md section 8a (W0, 2026-11-28).

Standard library only, so it runs in the pinned python:alpine sidecar image and in every build script.

    from tenants import tenant            # repo root on sys.path
    t = tenant.load("amitrix", site="pc")  # validated tenant.json, schema defaults filled in
    s = tenant.secrets("amitrix")          # {"MAILBOX_PASSWORD": ..., ...}

Signatures below are frozen; W2 may add functions, never change these.
"""
import io
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

ID_RE = re.compile(r"^[a-z][a-z0-9]{2,19}$")
RESERVED = frozenset([
    "base", "control", "postgres", "n8n", "nocodb", "caddy", "dashboard", "grafana", "admin", "operator",
    "all", "template", "public", "scout", "site",
])
SITES = ("pc", "cloud", "sim")

# docs/tenancy.md section 6. A standby site has every one of these unpublished.
SENDING_SET = ("send0001", "followup0001", "followupSites01", "mailwatch0001", "reply0001", "sendreply0001",
               "digest0001", "gpunudge01")
PIPELINE_SET = ("ingestionIchgcp01", "enrichment01", "scoring0001", "contacts0001", "drafting0001",
                "draftingSites01", "trialsites0001", "ingestCsv01", "ingestOverture01")

SECRET_KEYS = ("MAILBOX_PASSWORD", "OPERATOR_EMAIL", "N8N_ENCRYPTION_KEY", "N8N_OWNER_PASSWORD",
               "DB_OWNER_PASSWORD", "DB_DASH_PASSWORD", "APOLLO_KEY", "ANTHROPIC_API_KEY")
# Tenant amitrix only (section 4): the root .env names its values had before tenancy.
LEGACY_SECRETS = {
    "MAILBOX_PASSWORD": "NOVASCOUT_MAILBOX_PASSWORD",
    "OPERATOR_EMAIL": "NOVASCOUT_OPERATOR_EMAIL",
    "N8N_ENCRYPTION_KEY": "N8N_ENCRYPTION_KEY",
    "N8N_OWNER_PASSWORD": "N8N_PASSWORD",
    "N8N_OWNER_EMAIL": "N8N_EMAIL",   # W7 cutover: the restored n8n keeps the operator's own owner login
    "DB_DASH_PASSWORD": "NOVASCOUT_DASHBOARD_DB_PASSWORD",
    "APOLLO_KEY": "APOLLO_KEY",
    "ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY",
}
LEGACY_TENANT = "amitrix"


def tenants_dir():
    return os.environ.get("SCOUT_TENANTS_DIR") or HERE


def sites_dir():
    return os.environ.get("SCOUT_SITES_DIR") or os.path.join(REPO, "deploy", "sites")


def root_env_file():
    return os.environ.get("NOVASCOUT_ENV_FILE") or os.path.join(REPO, ".env")


# ---------------------------------------------------------------------------------------------------------
# ids
# ---------------------------------------------------------------------------------------------------------
def validate_id(tenant_id):
    if not isinstance(tenant_id, str) or not ID_RE.match(tenant_id):
        raise ValueError("tenant id %r: must match %s (docs/tenancy.md section 2)" % (tenant_id, ID_RE.pattern))
    if tenant_id in RESERVED:
        raise ValueError("tenant id %r is reserved (docs/tenancy.md section 2)" % tenant_id)


def is_dry(tenant_id):
    return tenant_id.startswith("dry")


def current():
    """(tenant_id, site) from SCOUT_TENANT / SCOUT_SITE; defaults keep today's behaviour: amitrix on pc."""
    tid = os.environ.get("SCOUT_TENANT", "").strip() or LEGACY_TENANT
    site = os.environ.get("SCOUT_SITE", "").strip() or "pc"
    validate_id(tid)
    if site not in SITES:
        raise ValueError("SCOUT_SITE %r: must be one of %s" % (site, ", ".join(SITES)))
    return tid, site


def db_names(tenant_id):
    validate_id(tenant_id)
    return {"data": "db_" + tenant_id, "n8n": "n8n_" + tenant_id,
            "owner": "t_%s_owner" % tenant_id, "dash": "t_%s_dash" % tenant_id}


# ---------------------------------------------------------------------------------------------------------
# a small JSON Schema subset validator (the keywords tenants/schema.json uses), with defaults
# ---------------------------------------------------------------------------------------------------------
_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(value, t):
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[t])


def _errors(value, schema, path):
    errs = []
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, t) for t in types):
            return ["%s: expected %s, got %r" % (path, "/".join(types), value)]
    if "const" in schema and value != schema["const"]:
        errs.append("%s: must be %r" % (path, schema["const"]))
    if "enum" in schema and value not in schema["enum"]:
        errs.append("%s: %r not one of %r" % (path, value, schema["enum"]))
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append("%s: %r does not match %s" % (path, value, schema["pattern"]))
        if len(value) < schema.get("minLength", 0):
            errs.append("%s: shorter than %d" % (path, schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append("%s: longer than %d" % (path, schema["maxLength"]))
    if _type_ok(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append("%s: below %s" % (path, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            errs.append("%s: above %s" % (path, schema["maximum"]))
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errs.append("%s: needs at least %d items" % (path, schema["minItems"]))
        if schema.get("uniqueItems") and len(set(json.dumps(v, sort_keys=True) for v in value)) != len(value):
            errs.append("%s: items must be unique" % path)
        if "items" in schema:
            for i, v in enumerate(value):
                errs += _errors(v, schema["items"], "%s[%d]" % (path, i))
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                errs.append("%s: missing %r" % (path, k))
        if schema.get("additionalProperties") is False:
            for k in value:
                if k not in props:
                    errs.append("%s: unknown key %r" % (path, k))
        for k, sub in props.items():
            if k in value:
                errs += _errors(value[k], sub, "%s.%s" % (path, k))
    if "not" in schema and not _errors(value, schema["not"], path):
        errs.append("%s: must not match %r" % (path, schema["not"]))
    if "oneOf" in schema:
        n = sum(1 for sub in schema["oneOf"] if not _errors(value, sub, path))
        if n != 1:
            errs.append("%s: must match exactly one of %d alternatives (matched %d)" % (path, len(schema["oneOf"]), n))
    for sub in schema.get("allOf", []):
        if "if" in sub:
            if not _errors(value, sub["if"], path) and "then" in sub:
                errs += ["%s (%s)" % (e, sub.get("$comment", "rule")) for e in _errors(value, sub["then"], path)]
        else:
            errs += _errors(value, sub, path)
    return errs


def _fill_defaults(value, schema):
    if isinstance(value, dict):
        for k, sub in schema.get("properties", {}).items():
            if k not in value and "default" in sub:
                value[k] = json.loads(json.dumps(sub["default"]))
            if k in value:
                _fill_defaults(value[k], sub)
    return value


def schema():
    with io.open(os.path.join(HERE, "schema.json"), encoding="utf-8") as fh:
        return json.load(fh)


def validate(doc):
    """Raise ValueError listing every problem in a tenant document (before defaults are filled)."""
    errs = _errors(doc, schema(), "tenant")
    if not errs and doc.get("id") in RESERVED:
        errs.append("tenant.id: %r is reserved" % doc["id"])
    if errs:
        raise ValueError("invalid tenant.json:\n  " + "\n  ".join(errs))


# ---------------------------------------------------------------------------------------------------------
# env files
# ---------------------------------------------------------------------------------------------------------
def read_env_file(path):
    vals = {}
    if not os.path.isfile(path):
        return vals
    with io.open(path, encoding="utf-8-sig") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            vals[k.strip()] = v
    return vals


# ---------------------------------------------------------------------------------------------------------
# the API
# ---------------------------------------------------------------------------------------------------------
def tenant_dir(tenant_id):
    validate_id(tenant_id)
    return os.path.join(tenants_dir(), tenant_id)


def site_config(site):
    if site not in SITES:
        raise ValueError("site %r: must be one of %s" % (site, ", ".join(SITES)))
    path = os.path.join(sites_dir(), site + ".json")
    with io.open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.pop("$comment", None)
    if cfg.get("site") != site:
        raise ValueError("%s says site %r" % (path, cfg.get("site")))
    return cfg


def secrets(tenant_id):
    """This tenant's secrets without the TENANT_<ID>_ prefix. Only `amitrix` falls back to the root .env, and only
    for the keys it had before tenancy; the process environment is never consulted (rule T7)."""
    validate_id(tenant_id)
    prefix = "TENANT_%s_" % tenant_id.upper()
    raw = read_env_file(os.path.join(tenant_dir(tenant_id), "secrets.env"))
    out = {}
    for k, v in raw.items():
        if k.startswith(prefix) and v:
            out[k[len(prefix):]] = v
    if tenant_id == LEGACY_TENANT:
        legacy = read_env_file(root_env_file())
        for key, old in LEGACY_SECRETS.items():
            if key not in out and legacy.get(old):
                out[key] = legacy[old]
    return out


def load(tenant_id, site=None):
    validate_id(tenant_id)
    d = tenant_dir(tenant_id)
    path = os.path.join(d, "tenant.json")
    with io.open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("id") != tenant_id:
        raise ValueError("%s has id %r, not %r" % (path, doc.get("id"), tenant_id))
    validate(doc)
    doc.pop("$comment", None)
    doc = _fill_defaults(doc, schema())
    doc["_dir"] = d
    doc["operator_email"] = secrets(tenant_id).get("OPERATOR_EMAIL", "")
    if site is not None:
        if site not in doc["sites"]:
            raise ValueError("tenant %r may not run on site %r (sites: %s)" % (tenant_id, site, doc["sites"]))
        doc["_site"] = site_config(site)
    return doc


def list_tenants(site=None):
    root = tenants_dir()
    out = []
    for name in sorted(os.listdir(root)):
        if name.startswith("_") or not os.path.isfile(os.path.join(root, name, "tenant.json")):
            continue
        try:
            validate_id(name)
        except ValueError:
            continue
        if site is not None:
            with io.open(os.path.join(root, name, "tenant.json"), encoding="utf-8") as fh:
                if site not in json.load(fh).get("sites", []):
                    continue
        out.append(name)
    return out


def ports(tenant, site_cfg):
    return {"n8n": 5678 + int(site_cfg.get("port_offset", 0)) + int(tenant["slot"])}


# =========================================================================================================
# W2 additions (2026-11-28): what the stage builds, the settings sync, the migration runner and the credential
# provisioners share. Everything above is the frozen section 8a API and is unchanged.
# =========================================================================================================
def is_legacy(tenant_id):
    """True only for client zero, the one tenant that may read NOVASCOUT_* and the root .env (rule T7)."""
    return tenant_id == LEGACY_TENANT


def legacy_env(name, default, tenant_id):
    """os.environ[name] (an empty value counts as unset) for tenant `amitrix` only; `default` for every other
    tenant, whatever the environment holds. Rule T7, docs/tenancy.md section 8b: every shell on the operator's
    PC exports the root .env, so a NOVASCOUT_* read for another tenant would silently leak Amitrix's values."""
    if not is_legacy(tenant_id):
        return default
    v = os.environ.get(name, "")
    return v if v.strip() else default


def load_for_build(tenant_id, site=None):
    """load() without the secrets: a build never reads a secret (section 4), and the operator address is a
    runtime setting, never baked. Same validation, defaults, `_dir` and `_site`."""
    validate_id(tenant_id)
    d = tenant_dir(tenant_id)
    path = os.path.join(d, "tenant.json")
    with io.open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("id") != tenant_id:
        raise ValueError("%s has id %r, not %r" % (path, doc.get("id"), tenant_id))
    validate(doc)
    doc.pop("$comment", None)
    doc = _fill_defaults(doc, schema())
    doc["_dir"] = d
    if site is not None:
        if site not in doc["sites"]:
            raise ValueError("tenant %r may not run on site %r (sites: %s)" % (tenant_id, site, doc["sites"]))
        doc["_site"] = site_config(site)
    return doc


def build_target():
    """(tenant_id, site, tenant doc) for a stage build: SCOUT_TENANT / SCOUT_SITE via current(), defaults
    amitrix on pc. The doc carries `_site` (the site config)."""
    tid, site = current()
    return tid, site, load_for_build(tid, site=site)


def is_default_target(tenant_id, site):
    """amitrix on pc: the only build allowed to write the committed n8n/workflows/ (section 8b)."""
    return is_legacy(tenant_id) and site == "pc"


def repo_workflows_dir():
    return os.path.join(REPO, "n8n", "workflows")


def _inside(path, folder):
    p, f = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(folder))
    return p == f or p.startswith(f.rstrip("\\/") + os.sep)


def build_out_dir(tenant_id, site, override=None, default=None):
    """The directory a stage build writes into. `override` (a stage's own *_OUT variable, already read by the
    caller) wins, then SCOUT_BUILD_OUT, then `default` -- the stage's own `<stage>/../workflows`, i.e.
    n8n/workflows/ (a drift test running a copy of the stage elsewhere keeps writing next to its copy, as before)
    -- which only amitrix on pc may use: any other tenant or site without SCOUT_BUILD_OUT is refused, and so is
    pointing one at n8n/workflows/."""
    default = default or repo_workflows_dir()
    out = (override or "").strip() or os.environ.get("SCOUT_BUILD_OUT", "").strip()
    if not out:
        if not is_default_target(tenant_id, site):
            raise SystemExit("building tenant %r for site %r: set SCOUT_BUILD_OUT (python n8n/build_tenant.py "
                             "does) -- a build never writes n8n/workflows/ for anyone but amitrix on pc "
                             "(docs/tenancy.md section 8b)" % (tenant_id, site))
        out = default
    check_out_path(tenant_id, site, out, default)
    return out


def build_out_file(tenant_id, site, filename, override=None, default_dir=None):
    """The file a stage build writes: `override` (a stage's own *_OUT, a full path) wins, else
    build_out_dir()/filename. Same refusal as build_out_dir()."""
    if (override or "").strip():
        check_out_path(tenant_id, site, override, default_dir)
        return override
    return os.path.join(build_out_dir(tenant_id, site, None, default_dir), filename)


def check_out_path(tenant_id, site, path, default_dir=None):
    if is_default_target(tenant_id, site):
        return
    for folder in filter(None, (repo_workflows_dir(), default_dir)):
        if _inside(path, folder):
            raise SystemExit("refusing to write %s for tenant %r on site %r: n8n/workflows/ holds amitrix's pc "
                             "workflows only (docs/tenancy.md section 8b)" % (path, tenant_id, site))


def build_input(tenant_id, site, filename, default_dir=None):
    """A workflow a later build derives from (drafting.json for the research-site lane, ingestion-ichgcp.json
    for Contacts' CSV check): this target's build output when it is there, else the committed one (`default_dir`,
    the stage's own `<stage>/../workflows`)."""
    out = os.environ.get("SCOUT_BUILD_OUT", "").strip()
    if out and os.path.isfile(os.path.join(out, filename)):
        return os.path.join(out, filename)
    if not out and not is_default_target(tenant_id, site):
        raise SystemExit("building tenant %r for site %r: set SCOUT_BUILD_OUT" % (tenant_id, site))
    return os.path.join(default_dir or repo_workflows_dir(), filename)


def ollama_base_url(site):
    """section 8b: the Ollama base URL comes from the site config (pc: today's host.docker.internal:11434)."""
    url = site_config(site).get("ollama_base_url") or ""
    if not re.match(r"^http://[A-Za-z0-9.-]+:\d+$", url):
        raise ValueError("site %r: ollama_base_url %r must be http://host:port" % (site, url))
    return url


# ---------------------------------------------------------------------------------------------------------
# The sender identity a build bakes in
# ---------------------------------------------------------------------------------------------------------
# The legacy names the builds read for amitrix (environment first, then the root .env), and where each lives in
# tenant.json for everyone else.
BUILD_IDENTITY_KEYS = {
    "NOVASCOUT_SENDER_NAME": ("sender", "name"),
    "NOVASCOUT_SENDER_TITLE": ("sender", "title"),
    "NOVASCOUT_SENDER_PHONE": ("sender", "phone"),
    "NOVASCOUT_MAILBOX_ADDRESS": ("mailbox", "address"),
}
# Characters an identity value may not hold: it is spliced into JS string literals, SQL and n8n expressions.
_UNSAFE_IDENTITY = re.compile(r"[\"'`\\$<>{}\r\n]")


def build_setting(doc, legacy_key):
    """The tenant.json value behind one of BUILD_IDENTITY_KEYS -- never the environment."""
    a, b = BUILD_IDENTITY_KEYS[legacy_key]
    v = str((doc.get(a) or {}).get(b) or "").strip()
    if _UNSAFE_IDENTITY.search(v):
        raise ValueError("tenant %r: %s.%s %r holds a character a build cannot embed safely (%s)"
                         % (doc.get("id"), a, b, v, _UNSAFE_IDENTITY.pattern))
    return v


def _committed_amitrix():
    """Client zero's committed tenant.json -- the identity the clinical templates, NovaScout_MasterRef.md and
    the committed workflows are written in. Always the repo's own file (not SCOUT_TENANTS_DIR): it is a fact
    about the source text, not a setting."""
    with io.open(os.path.join(HERE, LEGACY_TENANT, "tenant.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _role_org(title, display_name):
    """'Founder, Amitrix Labs' -> ('Founder', 'Amitrix Labs'). A title without ', ' is all role; the org is
    then the tenant's display name."""
    if ", " in title:
        role, org = title.split(", ", 1)
        return role.strip(), org.strip()
    return title.strip(), display_name.strip()


def identity_pairs(doc):
    """[(old, new)] that turn amitrix's identity -- as the shared source text spells it -- into this tenant's.
    Empty for amitrix (its builds are byte-identical). Applied in this order (longest first)."""
    if is_legacy(doc["id"]):
        return []
    a = _committed_amitrix()
    a_name, a_title, a_phone = a["sender"]["name"], a["sender"]["title"], a["sender"].get("phone", "")
    a_mail = a["mailbox"]["address"]
    t_name, t_title = build_setting(doc, "NOVASCOUT_SENDER_NAME"), build_setting(doc, "NOVASCOUT_SENDER_TITLE")
    t_phone, t_mail = build_setting(doc, "NOVASCOUT_SENDER_PHONE"), build_setting(doc, "NOVASCOUT_MAILBOX_ADDRESS")
    a_role, a_org = _role_org(a_title, a["display_name"])
    t_role, t_org = _role_org(t_title, doc["display_name"])
    if _UNSAFE_IDENTITY.search(t_org):
        raise ValueError("tenant %r: organisation %r holds a character a build cannot embed safely"
                         % (doc["id"], t_org))
    pairs = [
        (a_mail, t_mail.lower()),
        ("the %s of %s" % (a_role, a_org), "the %s of %s" % (t_role, t_org)),
        (a_title, t_title),
        (a_name, t_name),
        (a_org, t_org),
        (a_mail.rsplit("@", 1)[1], t_mail.rsplit("@", 1)[1].lower()),
    ]
    if a_phone:
        pairs.insert(1, (a_phone, t_phone))
    return pairs


def personalise(text, doc):
    """`text` with amitrix's identity replaced by this tenant's (identity_pairs, then amitrix's first name on its
    own, as a whole word). The identity for amitrix: returns `text` unchanged."""
    pairs = identity_pairs(doc)
    if not pairs:
        return text
    for old, new in pairs:
        text = text.replace(old, new)
    a_first = _committed_amitrix()["sender"]["name"].split()[0]
    t_first = build_setting(doc, "NOVASCOUT_SENDER_NAME").split()[0]
    return re.sub(r"\b%s\b" % re.escape(a_first), lambda _m: t_first, text)


def foreign_identity(text, doc):
    """Which of amitrix's identity strings `text` still carries (case-insensitive), for any tenant but amitrix.
    A non-empty answer means a build for this tenant would sign, send or notify as Amitrix."""
    if is_legacy(doc["id"]):
        return []
    a = _committed_amitrix()
    probes = [a["sender"]["name"], a["mailbox"]["address"], a["mailbox"]["address"].rsplit("@", 1)[1],
              _role_org(a["sender"]["title"], a["display_name"])[1]]
    if a["sender"].get("phone"):
        probes.append(a["sender"]["phone"])
    low = text.lower()
    found = [p for p in probes if p.lower() in low]
    if re.search(r"\b%s\b" % re.escape(a["sender"]["name"].split()[0]), text):
        found.append(a["sender"]["name"].split()[0])
    return found


# ---------------------------------------------------------------------------------------------------------
# The tenant's runtime settings (docs/tenancy.md section 5, "DB-side naming")
# ---------------------------------------------------------------------------------------------------------
# Every key the sync may write, in the order it writes them. site_state is in the table's CHECK (migration 034)
# but is written by deploy/ only -- never by the sync.
SYNC_SETTING_KEYS = ("tenant_id", "tenant_kind", "mailbox_address", "operator_email", "auto_approve_email",
                     "opt_out_enabled", "opt_out_text", "daily_cap", "warmup_start", "model_source",
                     "gpu_backlog_threshold", "gpu_backlog_max_age_days", "gpu_probe_timeout_s")
DEPLOY_ONLY_SETTING_KEYS = ("site_state",)
# Existing keys the sync never touches (019's cap is an operator decision made in SQL).
UNTOUCHED_SETTING_KEYS = ("site_lookup_monthly_cap_usd",)
EMAIL_RE = re.compile(r"^[^\s@<>(),;:\"']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


def db_settings(doc, secret_values, legacy_overrides=None):
    """{key: value or None} for the tenant's `settings` table. None = delete the row (operator_email empty:
    notifications off, as today; warmup_start null: the warm-up starts at the first external send).
    `legacy_overrides` (amitrix only): values from the root .env that win, e.g. NOVASCOUT_AUTO_APPROVE_EMAIL."""
    legacy_overrides = legacy_overrides or {}
    op = (secret_values.get("OPERATOR_EMAIL") or "").strip().lower()
    mailbox = doc["mailbox"]["address"].strip().lower()
    if op and not EMAIL_RE.match(op):
        raise ValueError("tenant %r: the operator email is not one address" % doc["id"])
    if op and op == mailbox:
        raise ValueError("tenant %r: the operator email is the outreach mailbox itself. Section 9: the reply "
                         "notification goes to the operator's own inbox (not the outreach mailbox)" % doc["id"])
    auto = legacy_overrides.get("auto_approve_email")
    if auto is None:
        auto = "true" if doc["approval"]["auto_approve_email"] else "false"
    if auto not in ("true", "false"):
        raise ValueError("auto_approve_email must be true or false, not %r" % auto)
    opt = doc["opt_out"]
    text = opt["text"]
    if "\n" in text or "\r" in text or text != text.strip():
        raise ValueError("tenant %r: opt_out.text must be one line without surrounding spaces" % doc["id"])
    out = {
        "tenant_id": doc["id"],
        "tenant_kind": doc["kind"],
        "mailbox_address": mailbox,
        "operator_email": op or None,
        "auto_approve_email": auto,
        "opt_out_enabled": "true" if opt["enabled"] else "false",
        "opt_out_text": text,
        "daily_cap": str(int(doc["sending"]["daily_cap"])),
        "warmup_start": doc["sending"]["warmup_start"],
        "model_source": doc["model"]["source"],
        "gpu_backlog_threshold": str(int(doc["gpu_gate"]["backlog_threshold"])),
        "gpu_backlog_max_age_days": str(int(doc["gpu_gate"]["backlog_max_age_days"])),
        "gpu_probe_timeout_s": str(int(doc["gpu_gate"]["probe_timeout_s"])),
    }
    assert tuple(out) == SYNC_SETTING_KEYS
    return out
