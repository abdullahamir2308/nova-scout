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
