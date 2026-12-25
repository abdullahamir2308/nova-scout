"""Assemble the Workflow 6 (Send & Track) workflows from the tested Code-node sources.

    n8n/workflows/send.json           send0001       cron -> guard -> claim -> SMTP -> log
    n8n/workflows/mailbox-watch.json  mailwatch0001  IMAP Sent mirror + IMAP reply/opt-out watch
    n8n/workflows/follow-ups.json     followup0001   cron -> follow-up drafts / mark lost
    n8n/workflows/imap-health.json    imaphealth0001 cron -> IMAP checker -> missed mail? -> alert operator

Same contract as the enrichment, scoring, contacts and drafting generators: the
.js files are read verbatim and embedded, so the JS that was tested standalone
is byte-identical to the JS that ships.

Workflow 6 is the first stage that acts outside this machine -- its failure mode
is an email in a stranger's inbox that cannot be recalled -- so the spec is
parsed out of the Master Ref and asserted here rather than retyped:

    Section 5   warm-up table                 -> WARMUP in code_decide.js
    Section 5   retired opt-out sentence      -> code_classify_reply.js strips it from quoted replies
    Section 5   sender name + title           -> the identity Send checks every body for
    Section 5   URL cap                       -> code_decide.js
    Section 5+9 opt-out keywords              -> code_classify_reply.js (both statements must agree)
    Section 9   follow-up delay and maximum   -> follow-up SQL + code_decide.js + code_followup.js
    Section 9   follow-up templates (LOCKED)  -> Build Follow-Up embeds drafting's code_template.js rules
    Section 3   reply model and effort        -> the Reply Assistant's request
    Section 9   reply banned words            -> the reply prompt + drafting's code_assemble.js rules
    Section 12  business-hours clocks         -> COUNTRY_CLOCKS (a country with no clock cannot ship)
    Section 12  geographies + index snapshot  -> every country the scraper includes has a clock
    Section 6   LinkedIn is manual            -> every send query filters channel='email'
    Section 8   outreach_log / drafts columns -> what the INSERTs may touch
    Section 8   lead status values (LOCKED)   -> every status the SQL writes
    compose     GENERIC_TIMEZONE              -> SENDER_UTC_OFFSET_MIN

Plus wiring guards, for the class of bug Workflow 4 found the hard way: a
Postgres node replaces its input items, and n8n resolves a field nobody emitted
to an empty string without erroring. Every field a node reads from its upstream
is checked, at build time, against what that upstream actually produces.

When a guard fires, fix the code to match the doc -- never the other way round.

Dry-run variants (only when SENDTRACK_VARIANTS_OUT is set) are generated from
the SAME node list with exactly three kinds of change -- credentials pointed at
a scratch database and an SMTP sink, the Config clock/pacing values, and the
schedule trigger removed -- and the build proves that is all that differs.
"""
import copy
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# --- tenancy (W2, docs/tenancy.md section 8b) ---------------------------------------------------------------
# The tenant and site this build is for: SCOUT_TENANT / SCOUT_SITE, default amitrix on pc (n8n/workflows/,
# byte-identical to before tenancy). For any other tenant nothing NOVASCOUT_* or in the root .env is read
# (rule T7), the output goes to SCOUT_BUILD_OUT, and every source text is personalised from amitrix's identity
# (the one the templates and the Master Ref are written in) to this tenant's before any check runs.
_root = next((d for d in [os.path.join(HERE, "..", ".."), os.environ.get("SCOUT_REPO", "")]
              + [os.path.join(os.getcwd(), *[".."] * _i) for _i in range(6)]
              if d and os.path.isfile(os.path.join(d, "tenants", "tenant.py"))), None)
if _root is None:  # a drift test may run a copy of this stage outside the repo; its cwd is inside it
    raise SystemExit("tenants/tenant.py not found next to this stage or above the working directory "
                     "(set SCOUT_REPO to the repo root)")
sys.path.append(os.path.abspath(_root))
from tenants import tenant as _tenant  # noqa: E402
TENANT_ID, SITE, TENANT = _tenant.build_target()
_LEGACY = _tenant.is_legacy(TENANT_ID)
OUT_DIR = _tenant.build_out_dir(TENANT_ID, SITE, os.environ.get("SENDTRACK_OUT"), os.path.join(HERE, "..", "workflows"))
MASTER_REF = _tenant.legacy_env(
    "NOVASCOUT_MASTER_REF", os.path.join(HERE, "..", "..", "NovaScout_MasterRef.md"), TENANT_ID
)
COMPOSE = _tenant.legacy_env("NOVASCOUT_COMPOSE", os.path.join(HERE, "..", "..", "docker-compose.yml"), TENANT_ID)
# --- end tenancy ------------------------------------------------------------------------------------------
# Two of drafting's files are embedded verbatim: code_template.js's rules (the
# follow-up templates and the gate, since 2026-10-19) and code_assemble.js's
# rules (the Reply Assistant's claim checks). template_spec.py checks the
# templates against Section 9.
DRAFTING_DIR = _tenant.legacy_env("NOVASCOUT_DRAFTING_DIR", os.path.join(HERE, "..", "drafting"), TENANT_ID)
ENV_FILE = _tenant.legacy_env("NOVASCOUT_ENV_FILE", os.path.join(HERE, "..", "..", ".env"), TENANT_ID)
VARIANTS_OUT = os.environ.get("SENDTRACK_VARIANTS_OUT", "")
DRYRUN_NOW = os.environ.get("SENDTRACK_DRYRUN_NOW", "")
FIXTURES = os.environ.get("SENDTRACK_FIXTURES", "")
# Send Reply posts to the smtp-send sidecar by hostname in production; a dry
# run cannot reach that container's real mailbox credentials, so its Config's
# send_url is overridden to a loopback sink instead (reply_dryrun.py runs one).
SENDREPLY_SINK_URL = os.environ.get("SENDTRACK_SENDREPLY_SINK_URL", "http://127.0.0.1:18766/send")


def js(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return _tenant.personalise(fh.read(), TENANT)  # tenancy (W2): identity of a non-amitrix tenant


def _read(path):
    with io.open(path, encoding="utf-8") as fh:
        return _tenant.personalise(fh.read(), TENANT)  # tenancy (W2): identity of a non-amitrix tenant


PG_CRED = {"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}}
SMTP_CRED = {"smtp": {"id": "novascoutSmtp01", "name": "SMTP - outreach mailbox"}}
IMAP_CRED = {"imap": {"id": "novascoutImap01", "name": "IMAP - outreach mailbox"}}
PG_DRY = {"postgres": {"id": "novascoutPgDry01", "name": "Postgres - novascout_dryrun (scratch)"}}
SMTP_DRY = {"smtp": {"id": "novascoutSmtpDry01", "name": "SMTP - dry-run sink (never delivers)"}}


# ---------------------------------------------------------------------------
# Settings. Environment first, then the repo's .env -- only these keys are read
# from it; the same file holds the mailbox password, which this build has no
# business touching. The n8n SMTP/IMAP credentials hold that, not the workflow.
# ---------------------------------------------------------------------------

_BUILD_SETTINGS = (
    "NOVASCOUT_SENDER_NAME",
    "NOVASCOUT_SENDER_TITLE",
    "NOVASCOUT_SENDER_PHONE",
    "NOVASCOUT_MAILBOX_ADDRESS",
)
# NOVASCOUT_OPERATOR_EMAIL is deliberately not a build setting. Mailbox Watch
# reads the operator's notification address at runtime from the settings table
# (migration 008, written by sync_settings.py), so it never lands in a committed
# workflow -- and the guard after SHIPPED refuses any literal address other than
# the sender's own From.


def _env_file_values(path, keys):
    vals = {}
    if not os.path.isfile(path):
        return vals
    with io.open(path, encoding="utf-8-sig") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            k = k.strip()
            if k not in keys:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            vals[k] = v
    return vals


_FILE_SETTINGS = _env_file_values(ENV_FILE, _BUILD_SETTINGS) if _LEGACY else {}


def _setting(key):
    if not _LEGACY:  # tenancy (W2): any tenant but amitrix reads its tenant.json only (rule T7)
        return _tenant.build_setting(TENANT, key)
    v = os.environ.get(key, "").strip()
    if v:
        return v
    return _FILE_SETTINGS.get(key, "").strip()


EMAIL_RE = re.compile(r"^[^\s@<>(),;:\"']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")

SENDER_NAME = _setting("NOVASCOUT_SENDER_NAME")
SENDER_TITLE = _setting("NOVASCOUT_SENDER_TITLE")
SENDER_PHONE = _setting("NOVASCOUT_SENDER_PHONE")
MAILBOX = _setting("NOVASCOUT_MAILBOX_ADDRESS")

if not SENDER_NAME:
    raise AssertionError(
        "NOVASCOUT_SENDER_NAME is not set -- not in the environment and not in %s.\n"
        "It is the From name on every send and part of the signature the send path\n"
        "checks each body against. There is deliberately no default." % os.path.abspath(ENV_FILE)
    )
if not EMAIL_RE.match(MAILBOX):
    raise AssertionError(
        "NOVASCOUT_MAILBOX_ADDRESS is %r -- it must be the outreach mailbox address "
        "(Section 5). It is the From address, and its domain decides what counts as an "
        "external send for the warm-up ceiling." % MAILBOX
    )
OWN_DOMAIN = MAILBOX.rsplit("@", 1)[1].lower()

# Section 5: a reply to a prospect (Workflow 7) signs name / one line of title /
# phone. The Reply Assistant, Send Reply and the operator's EDIT command use it.
SIGNATURE = "\n".join([p for p in [SENDER_NAME, SENDER_TITLE, SENDER_PHONE] if p])
# Section 5 since 2026-10-19: cold outreach signs "Cheers!" / name / title, no
# phone. What Send checks every cold body for is what both signatures share --
# the name line followed by the title line -- so the template's sign-off and the
# drafts written before the switch both pass, and a draft signed by anyone else
# does not.
if not SENDER_TITLE:
    raise AssertionError(
        "NOVASCOUT_SENDER_TITLE is not set -- not in the environment and not in %s. Send checks every body "
        "for the sender's name line followed by the title line; without a title it would accept a body "
        "signed with the name alone." % os.path.abspath(ENV_FILE))
SENDER_IDENTITY = SENDER_NAME + "\n" + SENDER_TITLE
FROM_HEADER = '"%s" <%s>' % (SENDER_NAME.replace('"', ""), MAILBOX)


# ---------------------------------------------------------------------------
# Spec parsers
# ---------------------------------------------------------------------------

NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def _number(word, what):
    w = word.lower()
    if w in NUMBER_WORDS:
        return NUMBER_WORDS[w]
    if w.isdigit():
        return int(w)
    raise AssertionError("%s %r in %s is not a number" % (what, word, MASTER_REF))


def load_warmup(doc):
    """Section 5's warm-up table: [(week, max/day)], the last row open-ended."""
    rows = re.findall(r"^\| Week (\d+)(\+?) \| (\d+)", doc, re.M)
    if not rows:
        raise AssertionError("warm-up table not found in %s -- expected '| Week N | M |' rows" % MASTER_REF)
    weeks = [int(w) for w, _, _ in rows]
    if weeks != list(range(1, len(rows) + 1)):
        raise AssertionError("warm-up table weeks are not 1..N in order: %r" % weeks)
    if rows[-1][1] != "+" or any(p for _, p, _ in rows[:-1]):
        raise AssertionError("warm-up table: only the last row may be open-ended ('Week N+'): %r" % rows)
    return [[int(w), int(n)] for w, _, n in rows]


def load_opt_out(doc):
    """Section 5's RETIRED opt-out sentence. No email carries it since
    2026-10-19, but every email sent before did, so every reply to one quotes
    it -- and Mailbox Watch strips it out before reading the reply for an
    opt-out keyword. Parsed, not retyped: a paraphrase here would turn every
    such reply into an opt-out."""
    m = re.search(r"Retired opt-out sentence, still stripped from quoted replies:\s*\*\"(.+?)\"\*", doc)
    if not m:
        raise AssertionError(
            "the retired opt-out sentence not found in %s -- expected 'Retired opt-out sentence, still stripped "
            "from quoted replies: *\"...\"*'" % MASTER_REF)
    return m.group(1)


def load_url_cap(doc):
    m = re.search(r"Maximum (\w+) plain URL", doc)
    if not m:
        raise AssertionError("URL cap not found in Section 5 of %s" % MASTER_REF)
    return _number(m.group(1), "URL cap")


def load_opt_out_keywords(doc):
    """Stated twice -- Section 5's compliance note and Section 9's opt-out line.
    Both must agree, or the spec itself is ambiguous and the build stops."""
    m5 = re.search(r"must detect ((?:\"[a-z]+\",?\s*)+)", doc)
    if not m5:
        raise AssertionError(
            "Section 5 opt-out keywords not found in %s -- expected 'must detect \"no\", ...'" % MASTER_REF)
    m9 = re.search(r"reply matching ([a-z]+(?:/[a-z]+)+)", doc)
    if not m9:
        raise AssertionError(
            "Section 9 opt-out keywords not found in %s -- expected 'reply matching a/b/c'" % MASTER_REF)
    k5 = re.findall(r'"([a-z]+)"', m5.group(1))
    k9 = m9.group(1).split("/")
    if k5 != k9:
        raise AssertionError(
            "the Master Ref states two different opt-out keyword lists -- resolve the doc first:\n"
            "  Section 5: %r\n  Section 9: %r" % (k5, k9))
    return k5


def load_follow_up(doc):
    m = re.search(r"if no reply after (\d+) days", doc)
    if not m:
        raise AssertionError("follow-up delay not found in %s -- expected 'if no reply after N days'" % MASTER_REF)
    n = re.search(r"Maximum (\w+) follow-ups", doc)
    if not n:
        raise AssertionError("follow-up maximum not found in %s -- expected 'Maximum N follow-ups'" % MASTER_REF)
    return int(m.group(1)), _number(n.group(1), "follow-up maximum")


def load_reply_banned_adjectives(doc):
    """Section 9, Workflow 7: the words a drafted reply never uses. The list the
    retired drafting skill banned, moved into the Master Ref on 2026-10-19 when
    the skill was superseded -- the Reply Assistant's prompt names them and the
    embedded code_assemble.js rules must ban each one."""
    m = re.search(r"\*\*Words a reply never uses:\*\* ([^\n]+?)\.\s*$", doc, re.M)
    if not m:
        raise AssertionError("the reply's banned words not found in Section 9 of %s -- expected '**Words a reply "
                             "never uses:** a, b, c.'" % MASTER_REF)
    return [a.strip().lower() for a in m.group(1).split(",") if a.strip()]


def load_drafting_model(doc):
    """Section 3: the reply model and effort -- the one model call left in
    outreach since 2026-10-19 (Workflow 7). Still named DRAFT_MODEL here: the
    Reply Assistant's shipped node notes say "the drafting model", and they are
    not rewritten, so its workflow JSON stays byte-identical."""
    m = re.search(r"\*\*Reply model: `([a-z0-9-]+)`\*\*, effort `(low|medium|high|xhigh|max)`", doc)
    if not m:
        raise AssertionError("reply model not found in Section 3 of %s -- expected '**Reply model: `id`**, "
                             "effort `level`'" % MASTER_REF)
    return m.group(1), m.group(2)


def load_therapeutic_areas(doc):
    """Section 9's locked taxonomy. Duplicated from the drafting and scoring
    generators on purpose: the stages must be able to fail independently."""
    anchor = re.search(r"\*\*Therapeutic area taxonomy[^\n]*\*\*", doc)
    if not anchor:
        raise AssertionError("taxonomy section not found in %s" % MASTER_REF)
    block = re.search(r"\n```\n(.*?)\n```", doc[anchor.end():], re.S)
    if not block:
        raise AssertionError("no fenced list follows the taxonomy heading in %s" % MASTER_REF)
    return [ln.strip() for ln in block.group(1).splitlines() if ln.strip()]


def load_geographies(doc):
    m = re.search(r"\*\*Geographies:\*\*\s*([^\n]+)", doc)
    if not m:
        raise AssertionError("Section 12 geographies not found in %s" % MASTER_REF)
    return [g.strip().rstrip(".") for g in m.group(1).split(",") if g.strip()]


# Section 12, "Business-hours clocks": one row per included country. The row is
# the clock -- offset and weekend both -- so a wrong number in either place is a
# build failure, not a send that quietly lands out of hours.
_DAY_INDEX = {"Sun": 0, "Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6}


def load_country_clocks(doc):
    anchor = re.search(r"\*\*Business-hours clocks[^\n]*\*\*", doc)
    if not anchor:
        raise AssertionError(
            "Section 12 'Business-hours clocks' heading not found in %s" % MASTER_REF)
    table = re.search(
        r"\n\| Country \| Standard offset \| Weekend \| Tier \|\r?\n\|[-|]+\|\r?\n(.*?)(?:\r?\n\r?\n|\Z)",
        doc[anchor.end():], re.S)
    if not table:
        raise AssertionError(
            "no clock table follows the 'Business-hours clocks' heading in %s" % MASTER_REF)
    clocks, core = {}, []
    for line in table.group(1).splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 4:
            raise AssertionError("clock row %r does not have 4 cells in %s" % (line, MASTER_REF))
        name, offset, weekend, tier = cells
        mo = re.match(r"^UTC([+-])(\d{1,2}):(\d{2})$", offset)
        if not mo:
            raise AssertionError("clock row %r has an unreadable offset %r" % (name, offset))
        minutes = int(mo.group(2)) * 60 + int(mo.group(3))
        if mo.group(1) == "-":
            minutes = -minutes
        days = []
        for d in weekend.split("-"):
            if d not in _DAY_INDEX:
                raise AssertionError("clock row %r has an unreadable weekend day %r" % (name, d))
            days.append(_DAY_INDEX[d])
        if not days:
            raise AssertionError("clock row %r has no weekend" % name)
        if name in clocks:
            raise AssertionError("clock row %r is listed twice in %s" % (name, MASTER_REF))
        clocks[name] = {"utc_offset_min": minutes, "weekend": days}
        if tier == "core":
            core.append(name)
    return clocks, core


def load_index_countries():
    """The /cro-list index as the scraper last read it (scraper/index_slugs.json),
    classified by the scraper's own geography module, as the display names that
    land in leads.country. Committed precisely so this question -- does every
    country the pipeline can ingest have a clock? -- is answerable offline:
    ichgcp.net 403s the dev machine, so nothing here may ask it."""
    root = os.path.abspath(_tenant.legacy_env(  # tenancy (W2): rule T7
        "NOVASCOUT_SCRAPER_ROOT", os.path.join(HERE, "..", ".."), TENANT_ID))
    if root not in sys.path:
        sys.path.insert(0, root)
    from scraper import geography as geo

    with io.open(os.path.join(root, "scraper", "index_slugs.json"), encoding="utf-8") as fh:
        snap = json.load(fh)
    included = [s for s in snap["slugs"] if not geo.excluded_as(s)]
    return sorted({geo.canonical_name(s) for s in included}), snap


def load_lead_statuses(doc):
    m = re.search(r"\*\*Lead status values \(LOCKED\):\*\*\s*\n`([^`]+)`", doc)
    if not m:
        raise AssertionError("Section 8 lead status values not found in %s" % MASTER_REF)
    return re.findall(r"[a-z_]+", m.group(1))


def _table_block(doc, table):
    m = re.search(r"\n%s\r?\n(.*?)\r?\n\r?\n" % re.escape(table), doc, re.S)
    if not m:
        raise AssertionError("%s table not found in Section 8 of %s" % (table, MASTER_REF))
    return m.group(1)


def load_columns(doc, table, must="lead_id"):
    cols = []
    for chunk in re.sub(r"\([^)]*\)", "", _table_block(doc, table)).replace("\n", " ").split(","):
        name = chunk.strip().split(" ")[0].strip().replace("[]", "")
        if name:
            cols.append(name)
    if must not in cols:
        raise AssertionError("%s column parse looks wrong in %s: %r" % (table, MASTER_REF, cols))
    return cols


def load_health_problems(doc):
    """Section 8: mailbox_health.problems[] (a|b|c) -- the IMAP health check's problem codes."""
    m = re.search(r"problems\[\] \(([a-z|-]+)\)", _table_block(doc, "mailbox_health"))
    if not m:
        raise AssertionError("mailbox_health problem codes not found in Section 8 of %s -- expected "
                             "'problems[] (a|b|...)'" % MASTER_REF)
    return m.group(1).split("|")


def load_brake(doc):
    """Section 9, Workflow 6's safety brake (operator decision 2026-10-19): the
    bounce window in days and the bounce share, in percent, that trips it."""
    m = re.search(r"if bounces over the last (\w+) days exceed (\d+(?:\.\d+)?)% of sends, or any spam complaint "
                  r"arrives, Send pauses and the operator is alerted", doc)
    if not m:
        raise AssertionError(
            "the Send safety brake not found in Section 9 of %s -- expected 'if bounces over the last N days exceed "
            "P%% of sends, or any spam complaint arrives, Send pauses and the operator is alerted'" % MASTER_REF)
    days = _number(m.group(1), "brake window")
    pct = float(m.group(2))
    if not (1 <= days <= 30 and 0 < pct < 100):
        raise AssertionError("the Send safety brake reads %d days / %s%% -- not a usable brake" % (days, pct))
    return days, (int(pct) if pct == int(pct) else pct)


_DAY_NAMES = {"Sunday": 0, "Monday": 1, "Tuesday": 2, "Wednesday": 3, "Thursday": 4, "Friday": 5, "Saturday": 6}


def load_weekend_send_days(doc):
    """Section 9, Workflow 6's weekend sending (operator decision 2026-10-24): the
    statutory weekend days Send sends on anyway, as 0=Sunday .. 6=Saturday."""
    m = re.search(r"\*\*Weekend sending[^*\n]*\*\*\s*Send sends on ((?:[A-Z][a-z]+day)(?:(?:, | and )[A-Z][a-z]+day)*) too", doc)
    if not m:
        raise AssertionError(
            "weekend sending not found in Section 9 of %s -- expected '**Weekend sending ...** Send sends on "
            "Saturday and Sunday too'" % MASTER_REF)
    days = []
    for name in re.split(r", | and ", m.group(1)):
        if name not in _DAY_NAMES:
            raise AssertionError("weekend sending names an unreadable day %r" % name)
        days.append(_DAY_NAMES[name])
    return days


def load_reconcile_interval(doc):
    """Section 9, Workflow 6 (2026-10-28): how often Mailbox Watch reconciles the Sent folder."""
    m = re.search(r"the Sent reconcile runs every (\d+) minutes", doc)
    if not m:
        raise AssertionError("the Sent reconcile interval not found in Section 9 of %s -- expected "
                             "'the Sent reconcile runs every N minutes'" % MASTER_REF)
    return int(m.group(1))


def load_health_interval(doc):
    m = re.search(r"health check runs every (\d+) minutes", doc)
    if not m:
        raise AssertionError("IMAP health check interval not found in Section 9 of %s -- expected "
                             "'health check runs every N minutes'" % MASTER_REF)
    return int(m.group(1))


# docker-compose's GENERIC_TIMEZONE is the operator's clock -- the IMAP
# pre-flight counted sender-days on it. Only zones with no DST are accepted: a
# fixed offset is exact for those and wrong twice a year for anything else.
_FIXED_ZONES = {"Asia/Karachi": 300, "Asia/Kolkata": 330, "Asia/Dubai": 240, "UTC": 0, "Etc/UTC": 0}


def load_sender_offset(compose_text):
    m = re.search(r"GENERIC_TIMEZONE:\s*([\w/]+)", compose_text)
    if not m:
        raise AssertionError("GENERIC_TIMEZONE not found in %s" % COMPOSE)
    zone = m.group(1)
    if zone not in _FIXED_ZONES:
        raise AssertionError(
            "GENERIC_TIMEZONE is %s, which this build has no fixed offset for. The warm-up "
            "ceiling counts the sender's day on it -- add the zone (only if it has no DST)." % zone)
    return zone, _FIXED_ZONES[zone]


DOC = _read(MASTER_REF)
WARMUP = load_warmup(DOC)
BRAKE_DAYS, BRAKE_BOUNCE_PCT = load_brake(DOC)
WEEKEND_SEND_DAYS = load_weekend_send_days(DOC)
OPT_OUT = load_opt_out(DOC)
MAX_URLS = load_url_cap(DOC)
OPT_OUT_KEYWORDS = load_opt_out_keywords(DOC)
FOLLOW_UP_DAYS, MAX_FOLLOW_UPS = load_follow_up(DOC)
GEOGRAPHIES = load_geographies(DOC)
COUNTRY_CLOCKS, CLOCK_CORE = load_country_clocks(DOC)
INDEX_COUNTRIES, INDEX_SNAPSHOT = load_index_countries()
LEAD_STATUSES = load_lead_statuses(DOC)
OUTREACH_COLUMNS = load_columns(DOC, "outreach_log")
DRAFTS_COLUMNS = load_columns(DOC, "drafts")
HEALTH_COLUMNS = load_columns(DOC, "mailbox_health", must="check_name")
HEALTH_PROBLEMS = load_health_problems(DOC)
HEALTH_INTERVAL_MIN = load_health_interval(DOC)
COMPOSE_TEXT = _read(COMPOSE)
SENDER_ZONE, SENDER_OFFSET = load_sender_offset(COMPOSE_TEXT)
REPLY_BANNED = load_reply_banned_adjectives(DOC)
DRAFT_MODEL, DRAFT_EFFORT = load_drafting_model(DOC)
THERAPEUTIC_AREAS = load_therapeutic_areas(DOC)


# ---------------------------------------------------------------------------
# Drift guards against the Code-node sources
# ---------------------------------------------------------------------------

def _js_string(src, name, where):
    m = re.search(r'const %s = "(.*?)";' % re.escape(name), src)
    assert m, "%s not found in %s" % (name, where)
    return m.group(1)


def _js_int(src, name, where):
    m = re.search(r"const %s = (-?\d+);" % re.escape(name), src)
    assert m, "%s not found in %s" % (name, where)
    return int(m.group(1))


def _js_block(src, name, where):
    m = re.search(r"const %s = [\[{](.*?)\n[\]}];" % re.escape(name), src, re.S)
    assert m, "%s block not found in %s" % (name, where)
    return m.group(1)


def _assert_decide_matches_spec():
    src = js("code_decide.js")

    found = [[int(a), int(b)] for a, b in re.findall(r"\[(\d+),\s*(\d+)\]", _js_block(src, "WARMUP", "code_decide.js"))]
    assert found == WARMUP, (
        "warm-up schedule drifted between Section 5 and code_decide.js:\n"
        "  doc: %r\n  js:  %r" % (WARMUP, found))

    # Section 5 since 2026-10-19: no opt-out sentence is required in a body. A
    # leftover requirement would refuse every template draft as `no-opt-out`.
    assert "OPT_OUT" not in re.sub(r"//.*", "", src), (
        "code_decide.js still checks for an opt-out sentence. Section 5 removed it on 2026-10-19 (operator "
        "decision); every template draft would be refused.")
    assert "__SENDER_IDENTITY__" in src and "'\\n' + identityFor(c) + '\\n'" in src, (
        "code_decide.js no longer checks each body for the sender's name and title lines (Section 5)")
    assert "__NICHE_IDENTITIES__" in src and ": SENDER_IDENTITY;" in src, (
        "code_decide.js no longer falls back to SENDER_IDENTITY for a lead whose niche has no identity of its own")

    found = _js_int(src, "MAX_URLS", "code_decide.js")
    assert found == MAX_URLS, (
        "URL cap drifted between Section 5 and code_decide.js:\n  doc: %d\n  js:  %d" % (MAX_URLS, found))

    found = _js_int(src, "MAX_FOLLOW_UPS", "code_decide.js")
    assert found == MAX_FOLLOW_UPS, (
        "follow-up maximum drifted between Section 9 and code_decide.js:\n  doc: %d\n  js:  %d"
        % (MAX_FOLLOW_UPS, found))

    found = _js_int(src, "SENDER_UTC_OFFSET_MIN", "code_decide.js")
    assert found == SENDER_OFFSET, (
        "the sender clock drifted: docker-compose says %s (%+d min), code_decide.js says %+d min. "
        "The warm-up ceiling counts the sender's day." % (SENDER_ZONE, SENDER_OFFSET, found))

    # --- Section 12's business-hours clocks, row for row ---------------------
    #
    # Not just the keys any more. Since 2026-10-07 the table holds every country
    # the scraper includes, and the doc's table carries each one's offset and
    # weekend, so both numbers are checked here: a country with no clock can
    # never be placed in business hours, and a country with the WRONG clock
    # sends out of hours without anything failing.
    block = _js_block(src, "COUNTRY_CLOCKS", "code_decide.js")
    js_clocks = {}
    for mo in re.finditer(
        r"""^\s*(?:'([^']+)'|"([^"]+)"):\s*\{\s*utc_offset_min:\s*(-?\d+),\s*weekend:\s*\[([0-9,\s]+)\]\s*\},?\s*$""",
        block, re.M,
    ):
        name = mo.group(1) if mo.group(1) is not None else mo.group(2)
        js_clocks[name] = {
            "utc_offset_min": int(mo.group(3)),
            "weekend": [int(d) for d in mo.group(4).replace(" ", "").split(",") if d != ""],
        }
    entries = len([ln for ln in block.splitlines() if "utc_offset_min" in ln])
    assert len(js_clocks) == entries, (
        "code_decide.js has %d COUNTRY_CLOCKS entries but only %d parsed -- a row is not in the "
        "one shape the build reads (\"Name\": { utc_offset_min: N, weekend: [..] },)" % (entries, len(js_clocks)))
    assert js_clocks == COUNTRY_CLOCKS, (
        "COUNTRY_CLOCKS is not Section 12's 'Business-hours clocks' table. A country with no clock "
        "can never be placed in business hours, and a wrong offset sends out of hours silently:\n"
        "  only in the doc: %r\n  only in the js:  %r\n  differing rows:  %r"
        % (sorted(set(COUNTRY_CLOCKS) - set(js_clocks)),
           sorted(set(js_clocks) - set(COUNTRY_CLOCKS)),
           sorted(n for n in set(js_clocks) & set(COUNTRY_CLOCKS) if js_clocks[n] != COUNTRY_CLOCKS[n])))

    # Weekend sending (Section 9, operator decision 2026-10-24): the days Send
    # sends on despite a statutory weekend, and the business-hours test must use them.
    m = re.search(r"const WEEKEND_SEND_DAYS = \[([0-9,\s]*)\];", src)
    assert m, "WEEKEND_SEND_DAYS not found in code_decide.js"
    found = [int(d) for d in m.group(1).replace(" ", "").split(",") if d != ""]
    assert sorted(found) == sorted(WEEKEND_SEND_DAYS), (
        "weekend sending drifted between Section 9 and code_decide.js:\n  doc: %r\n  js:  %r"
        % (WEEKEND_SEND_DAYS, found))
    assert ("zone.weekend.indexOf(dow) !== -1 && WEEKEND_SEND_DAYS.indexOf(dow) === -1"
            in re.sub(r"(^|[^:])//.*", r"\1", src)), (
        "code_decide.js's business-hours test no longer lets WEEKEND_SEND_DAYS through a statutory weekend "
        "(Section 9, weekend sending)")

    # The core 13 are the same list in both of Section 12's places.
    assert sorted(CLOCK_CORE) == sorted(GEOGRAPHIES), (
        "Section 12's clock table marks a different set of countries 'core' than its "
        "\"Geographies:\" line:\n  Geographies: %r\n  tier=core:   %r"
        % (sorted(GEOGRAPHIES), sorted(CLOCK_CORE)))

    # And the whole point: every country this pipeline can ingest has a clock.
    # INDEX_COUNTRIES is scraper/index_slugs.json run through the scraper's own
    # geography module, so it is the same names the CSV and leads.country carry.
    missing = [c for c in INDEX_COUNTRIES if c not in COUNTRY_CLOCKS]
    assert not missing, (
        "%d countries the scraper includes have no business-hours clock, so their leads can be "
        "scored, drafted and approved and then never sent: %r. Add each to Section 12's clock "
        "table and to code_decide.js." % (len(missing), missing))

def _assert_classify_matches_spec():
    src = js("code_classify_reply.js")
    m = re.search(r"const OPT_OUT_KEYWORDS = \[(.*?)\];", src)
    assert m, "OPT_OUT_KEYWORDS not found in code_classify_reply.js"
    found = re.findall(r"'([^']+)'", m.group(1))
    assert found == OPT_OUT_KEYWORDS, (
        "opt-out keywords drifted between the Master Ref and code_classify_reply.js. Section 5 "
        "makes detecting them the GDPR/KVKK opt-out mechanism:\n  doc: %r\n  js:  %r"
        % (OPT_OUT_KEYWORDS, found))
    assert _js_string(src, "OPT_OUT", "code_classify_reply.js") == OPT_OUT, (
        "the opt-out sentence code_classify_reply.js strips out of replies is not Section 5's retired one. "
        "Every reply to an email sent before 2026-10-19 quotes it -- if the strip misses, it reads as an opt-out.")


# The Reply Assistant's claim rules. Assemble Reply is drafting's
# code_assemble.js -- everything above its "Node body" marker, verbatim -- then
# code_reply_topics.js and code_reply_assemble.js. (Until 2026-10-19 Assemble
# Follow-Up embedded it too; the follow-ups are templates now.) The reply body
# calls these; each must be defined there, or the node fails at runtime on the
# first reply.
RULES_FILE = os.path.join(DRAFTING_DIR, "code_assemble.js")
RULES_USED = ["str", "fold", "words", "cleanText", "unique", "jaccard", "bannedAdjectivesIn", "askFlags",
              "productFlags", "aiFlags", "prospectSponsor", "claimFlags", "absentAreasNamed", "proofFlags",
              "linkFlags", "repeatFlags", "siteFlags"]
RULES_CONSTS = ["MERGE_TAG", "LINK_FREE_WEEKS", "SLOT_ORDER", "DEPLOYMENTS", "BANNED_ADJECTIVES"]


def load_rules_js():
    src = _read(RULES_FILE)
    at = src.find("// Node body")
    assert at != -1, "%s has no '// Node body' marker -- the follow-ups embed everything above it" % RULES_FILE
    rules = src[:at]
    missing = [f for f in RULES_USED if not re.search(r"^function %s\(" % f, rules, re.M)]
    missing += [c for c in RULES_CONSTS if not re.search(r"^const %s = " % c, rules, re.M)]
    assert not missing, (
        "Assemble Reply calls %r, which drafting's code_assemble.js no longer defines above its "
        "'Node body' marker. The Reply Assistant runs those claim rules; restore them there." % missing)
    assert "$(" not in rules and "$input" not in rules and "__" not in re.sub(r"//.*", "", rules), (
        "the rules section of %s reads n8n data or holds a build placeholder -- node-body code has moved "
        "above the 'Node body' marker" % RULES_FILE)
    return rules


RULES_JS = load_rules_js()

# The follow-up templates (Section 9, Workflow 6, LOCKED since 2026-10-19).
# Build Follow-Up is drafting's code_template.js -- everything above its "Node
# body" marker, verbatim -- followed by code_followup.js, so a follow-up is
# written and gated by the first touch's own functions. template_spec.py
# (drafting's) renders that file's constants back into Section 9's blocks.
TEMPLATE_FILE = os.path.join(DRAFTING_DIR, "code_template.js")
TEMPLATE_USED = ["str", "renderFollowUp", "gate", "withTags"]
sys.path.insert(0, DRAFTING_DIR)
import template_spec  # noqa: E402  (drafting's; shared with n8n/drafting/build_workflow.py)


def load_template_rules():
    src = _read(TEMPLATE_FILE)
    at = src.find("// Node body")
    assert at != -1, "%s has no '// Node body' marker -- Build Follow-Up embeds everything above it" % TEMPLATE_FILE
    rules = src[:at]
    missing = [f for f in TEMPLATE_USED if not re.search(r"^function %s\(" % f, rules, re.M)]
    assert not missing, (
        "Build Follow-Up calls %r, which drafting's code_template.js no longer defines above its 'Node body' "
        "marker. The follow-ups run the first touch's template functions; restore them there." % missing)
    assert "$(" not in rules and "$input" not in rules and "__" not in re.sub(r"//.*", "", rules), (
        "the rules section of %s reads n8n data or holds a build placeholder -- node-body code has moved "
        "above the 'Node body' marker" % TEMPLATE_FILE)
    return src, rules


TEMPLATE_SRC, TEMPLATE_RULES_JS = load_template_rules()
TEMPLATE_CONSTANTS = template_spec.constants(TEMPLATE_SRC, "drafting's code_template.js")

# W7, docs/tenancy.md 8b "Follow-up wording by market": a b2b tenant's Build Follow-Up embeds
# n8n/b2b/build_workflow.py's baked template (written next to SCOUT_BUILD_OUT; build_tenant.py runs the b2b
# builder before this one). The clinical template above stays what the Section 9 checks below validate.
MARKET = TENANT["market"]
if MARKET == "b2b":
    _out = os.environ.get("SCOUT_BUILD_OUT", "")
    assert _out, "a b2b tenant builds into SCOUT_BUILD_OUT (n8n/build_tenant.py)"
    B2B_TEMPLATE_FILE = os.path.join(os.path.dirname(os.path.abspath(_out)), "code_b2b_template.baked.js")
    assert os.path.isfile(B2B_TEMPLATE_FILE), (
        "%s is missing -- run n8n/b2b/build_workflow.py for this tenant first (n8n/build_tenant.py does)"
        % B2B_TEMPLATE_FILE)
    _b2b_src = _read(B2B_TEMPLATE_FILE)
    _at = _b2b_src.find("// Node body")
    assert _at != -1, "%s has no '// Node body' marker" % B2B_TEMPLATE_FILE
    FOLLOWUP_RULES_JS = _b2b_src[:_at]
    _missing = [f for f in TEMPLATE_USED if not re.search(r"^function %s\(" % f, FOLLOWUP_RULES_JS, re.M)]
    assert not _missing, "the b2b template does not define %r above its Node body marker" % _missing
    assert "$(" not in FOLLOWUP_RULES_JS and "$input" not in FOLLOWUP_RULES_JS, (
        "the b2b template's rules section reads n8n data")
    FOLLOWUP_COMPANY_TYPE = "account"          # lead_company_type() of a b2b lead (migration 050)
    FOLLOWUP_DUE_FILTER = "AND lead_niche(e.raw_extraction, l.source) = 'accounts'"   # migration 052
else:
    FOLLOWUP_RULES_JS = None
    FOLLOWUP_COMPANY_TYPE = "CRO"
    FOLLOWUP_DUE_FILTER = "AND lead_company_type(e.raw_extraction, l.source) = 'CRO'"


def _assert_followup_matches_spec():
    src = js("code_followup.js")
    found = _js_int(src, "MAX_FOLLOW_UPS", "code_followup.js")
    assert found == MAX_FOLLOW_UPS, (
        "follow-up maximum drifted between Section 9 and code_followup.js:\n  doc: %d\n  js:  %d"
        % (MAX_FOLLOW_UPS, found))
    # The approved wording, byte for byte, and the rules that pick the arm.
    template_spec.assert_block(DOC, template_spec.FOLLOW_UP_HEADING, template_spec.follow_up_block(TEMPLATE_CONSTANTS),
                               MASTER_REF, "drafting's code_template.js")
    template_spec.assert_rules(DOC, TEMPLATE_SRC, MASTER_REF, "drafting's code_template.js")
    template_spec.assert_sign_off(TEMPLATE_CONSTANTS, SENDER_NAME, SENDER_TITLE, "drafting's code_template.js")
    # What Send checks every body for must be in the template's sign-off.
    assert "\n".join(TEMPLATE_CONSTANTS["SIGN_OFF"]).endswith(SENDER_IDENTITY), (
        "the template's sign-off does not end with the identity Send checks for (%r)" % SENDER_IDENTITY)
    # No model, anywhere in the follow-up path.
    code = re.sub(r"(^|[^:])//.*", r"\1", src + TEMPLATE_RULES_JS, flags=re.M)
    assert not re.search(r"api\.anthropic\.com|claude-|messages:|SYSTEM_PROMPT|CLAUDE_REQUEST", code), (
        "the follow-up path builds a model request. Since 2026-10-19 a follow-up is a fixed template "
        "(Section 9, Workflow 6).")
    # The reply's banned words (Section 9, Workflow 7) are banned by the rules
    # Assemble Reply embeds.
    banned = [a.lower() for a in re.findall(r"'([^']+)'", _js_block(RULES_JS, "BANNED_ADJECTIVES", RULES_FILE))]
    missing = [a for a in REPLY_BANNED if a not in banned]
    assert not missing, "Section 9 bans %r in a reply, which the embedded rules do not" % missing


_assert_decide_matches_spec()
_assert_classify_matches_spec()
_assert_followup_matches_spec()


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

def iso(expr):
    """A timestamptz as an ISO-8601 UTC string, so every clock value crosses into
    the Code nodes in one unambiguous format."""
    return "to_char((%s) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"')" % expr


def with_iso(sql):
    """ISO(x) in a statement here -> iso(x), so every clock value leaves in one format.

    Fixed 2026-10-09: a stray literal backspace byte had landed inside this
    function's own regex (between `r"` and `ISO`), so it matched nothing at
    all -- every ISO(...) call in every statement below was shipping as
    literal, uppercase, unsubstituted text, and Postgres has no such function.
    The `(?:\\(\\))?` tail is new on top of that: `ISO(now())`, the one call
    site whose argument is a function call rather than a dotted column
    reference, still would not have matched the plain `[\\w.]+` class. Found
    by reply_dryrun.py's first real execution against a real Postgres --
    no earlier guard runs the generated SQL at all, only reads its text."""
    return re.sub(r"ISO\(([\w.]+(?:\(\))?)\)", lambda m: iso(m.group(1)), sql)


BLOCKED_DOMAIN = ("EXISTS (SELECT 1 FROM blocklist b WHERE {d} = b.domain OR {d} LIKE '%.' || b.domain)")

# W3 -- the site lock in every sending statement (docs/tenancy.md section 6): deploy/ writes
# settings.site_state; Send, Follow-Ups (both), Send Reply, the Reply Assistant and the Daily Digest
# act only while it is 'active'. No row is not active (fail closed).
SITE_ACTIVE = "EXISTS (SELECT 1 FROM settings WHERE key = 'site_state' AND value = 'active')"
# W3 -- the tenant settings Decide Send reads (docs/tenancy.md sections 5, 6, 8e).
SEND_SETTING_KEYS = ("site_state", "tenant_kind", "opt_out_enabled", "opt_out_text", "daily_cap", "warmup_start")

# The candidate row Decide Send sees for every approved email draft. Kept as a
# list so the wiring guard knows exactly which fields exist.
CANDIDATE_COLUMNS = [
    ("d.id", "draft_id"),
    ("d.lead_id", "lead_id"),
    ("d.channel", "channel"),
    ("d.status", "status"),
    ("d.variant", "variant"),
    ("d.subject", "subject"),
    ("coalesce(d.edited_body, d.body)", "body"),
    ("l.domain", "domain"),
    ("l.country", "country"),
    ("l.status", "lead_status"),
    ("c.email", "to_addr"),
    ("coalesce(c.verified, false)", "verified"),
    (BLOCKED_DOMAIN.format(d="lower(l.domain)"), "lead_domain_blocked"),
    (BLOCKED_DOMAIN.format(d="lower(split_part(c.email, '@', 2))"), "recipient_domain_blocked"),
    ("(SELECT count(*) FROM outreach_log o WHERE o.lead_id = d.lead_id AND o.channel = 'email')::int", "prior_sends"),
    ("(SELECT count(*) FROM mailbox_sent m WHERE m.lead_id = d.lead_id AND m.source = 'sent-folder')::int",
     "prior_manual_sends"),
    ("(SELECT count(*) FROM drafts f WHERE f.lead_id = d.lead_id AND f.channel = 'email' "
     "AND f.status = 'sent' AND f.variant LIKE 'follow-up-%')::int", "follow_ups_sent"),
    ("EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = d.lead_id AND o.replied)", "replied"),
    ("EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = d.lead_id AND o.outcome = 'bounced')", "bounced"),
    # The lead's niche (migration 025): which identity its body must sign with.
    ("lead_niche((SELECT e.raw_extraction FROM enrichments e WHERE e.lead_id = d.lead_id), l.source)", "niche"),
]

LOAD_STATE_SQL = """-- Load Send State: everything Decide Send needs, in ONE statement so it is one
-- consistent snapshot.
--
-- $1 now_override -- '' in the shipped workflow (checked at build time); set only
--    in the dry-run variant, so a scenario can be replayed at a fixed instant.
-- $2 min_gap_min, $3 send_probability -- echoed back so Decide reads nothing but
--    its own input. A Postgres node replaces the items; whatever Config set is
--    gone by the time Decide runs (Workflow 4's silent-prompt bug).
-- $4 brake_days -- the safety brake's window (Section 9, migration 021). Check
--    Brake latched any pause a moment ago; this reads the open ones, which stop
--    Decide before anything else, and the numbers, for whoever reads the
--    execution.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
-- Every outbound message that counts toward the mailbox's daily ceiling: the
-- Sent-folder mirror (the operator's manual sends and the workflow's own), plus
-- claims whose SMTP outcome is not known yet.
counted AS (
  SELECT m.sent_at AS at, m.source AS kind
    FROM mailbox_sent m
   WHERE m.external
  UNION ALL
  SELECT o.sent_at, 'claim'
    FROM outreach_log o
   WHERE o.channel = 'email' AND o.message_id IS NULL
),
cand AS (
  SELECT __CANDIDATE_COLUMNS__
    FROM drafts d
    JOIN leads l ON l.id = d.lead_id
    LEFT JOIN contacts c ON c.lead_id = d.lead_id
   WHERE d.channel = 'email'     -- Section 6: LinkedIn is sent by a human. Always.
     AND d.status = 'approved'   -- Workflow 5: nothing goes out that a human did not approve.
     -- A reply belongs to the reply lane (Workflow 7), which skips the ceiling
     -- and business hours and answers the address that wrote rather than
     -- contacts.email. Excluded here rather than filtered later, so the cold
     -- path never reads one: two independent guards would already have stopped
     -- it (a replied lead's status, and outreach_log.replied), but "the cold
     -- path cannot see a reply" is the statement worth being able to make.
     AND coalesce(d.variant, '') NOT LIKE 'reply/%'
     -- Migration 031: a draft from a held source (niches.held_sources) is never a candidate -- not even one
     -- approved before its source was held. Left out here rather than refused later, so it can never be the
     -- oldest of its lane and stop that lane; Claim Send refuses one as well.
     AND lead_held_source(d.lead_id) IS NULL
   -- The oldest of EACH lane first (operator decision 2026-10-30: the CRO and
   -- research-site lanes take turns, 1:1), so the limit can never fill with one
   -- lane and leave Decide nothing of the other to alternate with.
   ORDER BY row_number() OVER (PARTITION BY coalesce(__NICHE__, 'cro') ORDER BY d.id), d.id
   LIMIT 200
)
SELECT __ISO_CLOCK__ AS clock,
       $2::int AS min_gap_min,
       $3::float8 AS send_probability,
       (SELECT __ISO_SYNC__ FROM mailbox_sync WHERE folder = 'Sent') AS sent_mirror_synced_at,
       (SELECT __ISO_MIN__ FROM counted) AS first_external_send_at,
       (SELECT __ISO_MAX__ FROM counted, clk WHERE counted.at <= clk.now) AS last_external_send_at,
       (SELECT coalesce(json_agg(json_build_object('at', __ISO_AT__, 'kind', counted.kind) ORDER BY counted.at), '[]'::json)
          FROM counted, clk
         WHERE counted.at >= clk.now - interval '2 days' AND counted.at < clk.now + interval '2 days') AS recent_sends,
       (SELECT coalesce(json_agg(json_build_object('message_id', m.message_id, 'sent_at', __ISO_M__) ORDER BY m.sent_at), '[]'::json)
          FROM mailbox_sent m
         WHERE m.source = 'workflow' AND NOT m.seen_in_sent_folder) AS unconfirmed_workflow_sends,
       (SELECT coalesce(json_agg(row_to_json(cand)), '[]'::json) FROM cand) AS candidates,
       (SELECT coalesce(json_object_agg(k, n), '{}'::json)
          FROM (SELECT coalesce(channel, '?') || ':' || coalesce(status, '?') AS k, count(*) AS n
                  FROM drafts GROUP BY 1) s) AS drafts_by_status,
       (SELECT coalesce(json_agg(json_build_object('id', sp.id, 'reason', sp.reason, 'detail', sp.detail,
                                                   'tripped_at', __ISO_TRIPPED__, 'alerted_at', __ISO_ALERTED__)
                                 ORDER BY sp.id), '[]'::json)
          FROM send_pauses sp WHERE sp.cleared_at IS NULL) AS pauses,
       (SELECT send_brake_stats(clk.now, $4::int) FROM clk) AS brake,
       (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email,
       -- The tenant settings (docs/tenancy.md 5, 6, 8e): the site lock, the
       -- opt-out rule, the daily cap and the warm-up start. NULL when unset.
       __SEND_SETTINGS__
       -- Whose turn it is: the lane of the last cold send (a claim counts -- it
       -- may have gone out), NULL before the first one. Replies are not cold.
       (SELECT coalesce(lead_niche(e.raw_extraction, l.source), 'cro')
          FROM outreach_log o
          JOIN drafts dd ON dd.id = o.draft_id
          JOIN leads l ON l.id = o.lead_id
          LEFT JOIN enrichments e ON e.lead_id = o.lead_id, clk
         WHERE o.channel = 'email' AND coalesce(dd.variant, '') NOT LIKE 'reply/%'
           AND o.sent_at <= clk.now
         ORDER BY o.sent_at DESC, o.id DESC
         LIMIT 1) AS last_cold_send_niche;"""

LOAD_STATE_SQL = (
    LOAD_STATE_SQL
    .replace("__NICHE__", dict((alias, expr) for expr, alias in CANDIDATE_COLUMNS)["niche"])
    .replace("__CANDIDATE_COLUMNS__", ",\n         ".join("%s AS %s" % c for c in CANDIDATE_COLUMNS))
    .replace("__ISO_CLOCK__", iso("SELECT now FROM clk"))
    .replace("__ISO_SYNC__", iso("last_synced_at"))
    .replace("__ISO_MIN__", iso("min(counted.at)"))
    .replace("__ISO_MAX__", iso("max(counted.at)"))
    .replace("__ISO_AT__", iso("counted.at"))
    .replace("__ISO_M__", iso("m.sent_at"))
    .replace("__ISO_TRIPPED__", iso("sp.tripped_at"))
    .replace("__ISO_ALERTED__", iso("sp.alerted_at"))
    .replace("__SEND_SETTINGS__", "\n       ".join(
        "(SELECT value FROM settings WHERE key = '%s') AS %s," % (k, k) for k in SEND_SETTING_KEYS))
)

CLAIM_SQL = """-- Claim Send: the last line of defence, in one statement under one lock.
--
-- Decide Send chose this draft moments ago. Everything that makes a send
-- permissible is re-checked HERE, atomically, because this is where the draft
-- actually flips -- a bug in Decide can make the workflow send less, never more:
--   Section 6   channel = 'email'
--   Workflow 5  status = 'approved', and the body unchanged since Decide read it
--   Section 9   contact verified, domain and recipient domain not blocklisted,
--               no reply or bounce on this lead
--   Section 5   today's external sends, re-counted, below the ceiling
--   Section 9   the safety brake not on: no open send_pauses row (migration 021)
--   Mig. 031    its lead's source not held by its niche (lead_held_source)
--
-- The advisory lock is its own statement on purpose. The Postgres node runs
-- this text as one multi-statement query, i.e. one implicit transaction; under
-- READ COMMITTED each statement takes a fresh snapshot, so the claim below is
-- counted AFTER any concurrent claim that held the lock has committed. (Inside
-- a single statement the snapshot would predate the lock, and two overlapping
-- ticks could both see 4 of 5 and both send.)
--
-- The draft flips to 'sent' and the outreach_log claim row is written BEFORE
-- the SMTP call: a crash between sending and logging then leaves a claim, not
-- an 'approved' draft that goes out again next tick. At-most-once, on purpose.
DO $$ BEGIN PERFORM pg_advisory_xact_lock(hashtext('novascout.workflow6.send')); END $$;
WITH p AS (
  SELECT $1::jsonb AS p
),
counted AS (
  SELECT m.message_id AS k
    FROM mailbox_sent m, p
   WHERE m.external
     AND m.sent_at >= (p.p->>'day_start')::timestamptz
     AND m.sent_at <  (p.p->>'day_end')::timestamptz
  UNION ALL
  SELECT 'claim:' || o.id
    FROM outreach_log o, p
   WHERE o.channel = 'email' AND o.message_id IS NULL
     AND o.sent_at >= (p.p->>'day_start')::timestamptz
     AND o.sent_at <  (p.p->>'day_end')::timestamptz
),
d AS (
  UPDATE drafts d
     SET status = 'sent'
    FROM p, leads l, contacts c
   WHERE d.id = (p.p->>'draft_id')::bigint
     AND d.channel = 'email'
     AND d.status = 'approved'
     AND coalesce(d.variant, '') NOT LIKE 'reply/%'   -- the reply lane's, not this one's (Workflow 7)
     AND coalesce(d.edited_body, d.body) = p.p->>'raw_body'
     AND l.id = d.lead_id
     AND c.lead_id = d.lead_id
     AND c.verified
     AND lower(c.email) = lower(p.p->>'to_addr')
     AND l.status IN ('drafted', 'approved', 'sent')
     AND NOT __LEAD_BLOCKED__
     AND NOT __RCPT_BLOCKED__
     AND NOT EXISTS (SELECT 1 FROM outreach_log o
                      WHERE o.lead_id = d.lead_id AND (o.replied OR o.outcome = 'bounced'))
     AND (d.variant LIKE 'follow-up-%'
          OR NOT EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = d.lead_id AND o.channel = 'email'))
     AND (SELECT count(*) FROM counted) < (p.p->>'ceiling')::int
     AND __SITE_ACTIVE__   -- docs/tenancy.md 6: only the active site claims (a switch may flip it mid-tick)
     AND NOT EXISTS (SELECT 1 FROM send_pauses sp WHERE sp.cleared_at IS NULL)
     AND lead_held_source(d.lead_id) IS NULL
  RETURNING d.id, d.lead_id
),
o AS (
  INSERT INTO outreach_log (lead_id, draft_id, channel, sent_at, message_body)
  SELECT d.lead_id, d.id, 'email', (p.p->>'clock')::timestamptz, p.p->>'body'
    FROM d, p
  RETURNING id
)
SELECT (SELECT count(*) FROM d) = 1       AS claimed,
       (SELECT id FROM o)                  AS outreach_id,
       (p.p->>'draft_id')::bigint          AS draft_id,
       (p.p->>'lead_id')::bigint           AS lead_id,
       p.p->>'to_addr'                     AS to_addr,
       p.p->>'subject'                     AS subject,
       p.p->>'body'                        AS body,
       p.p->>'clock'                       AS clock,
       (SELECT count(*) FROM counted)::int AS sent_today_before,
       (p.p->>'ceiling')::int              AS ceiling,
       -- Why a claim was refused, when it was this (migration 031); NULL otherwise.
       lead_held_source((p.p->>'lead_id')::bigint) AS held_source,
       __SITE_ACTIVE__ AS site_active
  FROM p;""".replace(
    "__LEAD_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(l.domain)")
).replace(
    "__RCPT_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(split_part(c.email, '@', 2))")
).replace("__SITE_ACTIVE__", SITE_ACTIVE)

CHECK_BRAKE_SQL = """-- Check Brake: the Send safety brake's latch (Section 9, Workflow 6; operator
-- decision 2026-10-19; migration 021). "If bounces over the last N days exceed
-- P% of sends, or any spam complaint arrives, Send pauses and the operator is
-- alerted." First thing every tick, before Load Send State reads the pauses.
--
-- $1 now_override ('' in the shipped workflow), $2 brake_days, $3 brake_bounce_pct
--
-- send_brake_stats() is the one definition of the numbers: of the confirmed
-- emails sent since the later of N days ago and the last cleared bounce-rate
-- pause, how many came back bounced; and every spam complaint since the last
-- cleared complaint pause. STRICTLY over P%: at 10%, 10 bounces in 100 sends do
-- not trip, 11 do. A pause is a row with cleared_at NULL, at most one per reason
-- (the partial unique index), so a repeated tick writes nothing new and the
-- detail stays the one the operator was alerted about. Nothing here ever
-- clears one: only the operator does.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
s AS (
  SELECT send_brake_stats(clk.now, $2::int) AS b FROM clk
),
v AS (
  SELECT (s.b->>'sends')::int                  AS sends,
         (s.b->>'bounced')::int                AS bounced,
         s.b->'bounced_domains'                AS domains,
         (s.b->>'bounce_from')::timestamptz    AS bounce_from,
         s.b->'complaints'                     AS complaints
    FROM s
),
bounce AS (
  INSERT INTO send_pauses (reason, detail, evidence)
  SELECT 'bounce-rate',
         format('%s of the %s emails sent since %s bounced (%s%%), over the %s%% brake. Bounced: %s.',
                v.bounced, v.sends, to_char(v.bounce_from AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"'),
                round(100.0 * v.bounced / v.sends, 1), $3::numeric,
                (SELECT string_agg(x, ', ' ORDER BY x) FROM jsonb_array_elements_text(v.domains) x)),
         jsonb_build_object('sends', v.sends, 'bounced', v.bounced, 'bounce_from', v.bounce_from,
                            'domains', v.domains, 'window_days', $2::int, 'max_pct', $3::numeric)
    FROM v
   WHERE v.sends > 0
     AND v.bounced * 100.0 > $3::numeric * v.sends
  ON CONFLICT (reason) WHERE cleared_at IS NULL DO NOTHING
  RETURNING id
),
complaint AS (
  INSERT INTO send_pauses (reason, detail, evidence)
  SELECT 'spam-complaint',
         format('%s spam complaint(s): %s.', jsonb_array_length(v.complaints),
                (SELECT string_agg(format('%s from %s "%s"', c->>'at', c->>'from', c->>'subject'), '; ')
                   FROM jsonb_array_elements(v.complaints) c)),
         jsonb_build_object('complaints', v.complaints)
    FROM v
   WHERE jsonb_array_length(v.complaints) > 0
  ON CONFLICT (reason) WHERE cleared_at IS NULL DO NOTHING
  RETURNING id
)
SELECT (SELECT count(*) FROM bounce)::int    AS tripped_bounce_rate,
       (SELECT count(*) FROM complaint)::int AS tripped_spam_complaint,
       v.sends, v.bounced, jsonb_array_length(v.complaints) AS complaints
  FROM v;"""

RECORD_BRAKE_ALERT_SQL = """-- Record Brake Alert: the pauses this email told the operator about are stamped
-- alerted_at -- only when SMTP accepted it, so an alert that failed is tried
-- again on the next tick (the same contract as IMAP Health's Record Health).
--
-- $1 Decide Send's alert ({notify, to, subject, text, pause_ids})
-- $2 Send Brake Alert's output (`accepted` on success, `error` on failure)
WITH p AS (
  SELECT $1::jsonb AS a, $2::jsonb AS r
)
UPDATE send_pauses sp
   SET alerted_at = now()
  FROM p
 WHERE sp.id IN (SELECT (jsonb_array_elements_text(p.a->'pause_ids'))::bigint)
   AND sp.alerted_at IS NULL
   AND p.r->>'error' IS NULL
   AND jsonb_typeof(p.r->'accepted') = 'array'
   AND jsonb_array_length(p.r->'accepted') > 0
RETURNING sp.id, sp.reason;"""

CONFIRM_SQL = """-- Confirm Send: SMTP accepted the message. Record its Message-ID on the claim
-- (replies thread on it), advance the lead, and put the send in mailbox_sent
-- NOW -- so it counts toward the ceiling before the Sent-folder mirror notices
-- it. When the mirror does, it only sets seen_in_sent_folder on this row.
WITH p AS (
  SELECT $1::jsonb AS p
),
o AS (
  UPDATE outreach_log o
     SET message_id = p.p->>'message_id'
    FROM p
   WHERE o.id = (p.p->>'outreach_id')::bigint
     AND o.message_id IS NULL
  RETURNING o.id, o.lead_id, o.sent_at
),
l AS (
  UPDATE leads l
     SET status = 'sent', updated_at = now()
    FROM o
   WHERE l.id = o.lead_id
     AND l.status IN ('drafted', 'approved')
  RETURNING l.id
),
m AS (
  INSERT INTO mailbox_sent (message_id, sent_at, recipients, external, lead_id, source)
  SELECT p.p->>'message_id', o.sent_at, ARRAY[p.p->>'to_addr'], (p.p->>'external')::boolean, o.lead_id, 'workflow'
    FROM o, p
  ON CONFLICT (message_id) DO UPDATE SET lead_id = EXCLUDED.lead_id, source = 'workflow'
  RETURNING message_id
)
SELECT (SELECT count(*) FROM o)::int AS confirmed,
       (SELECT count(*) FROM l)::int AS lead_advanced,
       (SELECT message_id FROM m)    AS message_id,
       (p.p->>'draft_id')::bigint    AS draft_id
  FROM p;"""

REVERT_SQL = """-- Revert Claim: SMTP did not accept the message, so nothing went out. Remove
-- the claim (it would otherwise count toward the ceiling forever) and hand the
-- draft back:
--   account failure   -> 'approved'; the next tick retries
--   recipient failure -> 'pending' + '+smtp-rejected', back to a human; retrying
--                        a refused address would stall the whole queue behind it
WITH p AS (
  SELECT $1::jsonb AS p
),
o AS (
  DELETE FROM outreach_log o
   USING p
   WHERE o.id = (p.p->>'outreach_id')::bigint
     AND o.message_id IS NULL
  RETURNING o.id
),
d AS (
  UPDATE drafts d
     SET status  = CASE WHEN p.p->>'failure' = 'recipient' THEN 'pending' ELSE 'approved' END,
         variant = CASE WHEN p.p->>'failure' = 'recipient' AND coalesce(d.variant, '') NOT LIKE '%smtp-rejected%'
                        THEN coalesce(d.variant, '') || '+smtp-rejected'
                        ELSE d.variant END
    FROM p
   WHERE d.id = (p.p->>'draft_id')::bigint
     AND d.status = 'sent'
  RETURNING d.status, d.variant
)
SELECT (SELECT count(*) FROM o)::int AS claim_removed,
       (SELECT status FROM d)         AS draft_status,
       (SELECT variant FROM d)        AS draft_variant,
       p.p->>'failure'                AS failure,
       p.p->>'error'                  AS error
  FROM p;"""

MIRROR_SQL = """-- Mirror Sent: one trigger batch of the Sent folder into mailbox_sent, and the
-- time of this read into mailbox_sync. Keyed on Message-ID, so the full re-read
-- on every activation is a no-op for anything already known; a message the
-- workflow sent itself only gets seen_in_sent_folder = true -- the mirror's
-- proof of life the send path checks.
WITH p AS (
  SELECT $1::jsonb AS p
),
r AS (
  SELECT x->>'message_id'                                  AS message_id,
         (x->>'sent_at')::timestamptz                      AS sent_at,
         ARRAY(SELECT jsonb_array_elements_text(x->'recipients')) AS recipients,
         (x->>'external')::boolean                         AS external
    FROM p, jsonb_array_elements(p.p->'rows') AS x
),
up AS (
  INSERT INTO mailbox_sent (message_id, sent_at, recipients, external, lead_id, source, seen_in_sent_folder)
  SELECT r.message_id, r.sent_at, r.recipients, r.external,
         -- A manual send to a prospect links to the lead, so the send path will
         -- not follow it with a duplicate first touch.
         coalesce(
           (SELECT c.lead_id FROM contacts c WHERE lower(c.email) = ANY (r.recipients) ORDER BY c.lead_id LIMIT 1),
           (SELECT l.id FROM leads l
             WHERE lower(l.domain) = ANY (SELECT split_part(x, '@', 2) FROM unnest(r.recipients) AS x)
             ORDER BY l.id LIMIT 1)),
         'sent-folder', true
    FROM r
  ON CONFLICT (message_id) DO UPDATE SET seen_in_sent_folder = true
  RETURNING (xmax = 0) AS inserted
),
s AS (
  INSERT INTO mailbox_sync (folder, last_synced_at, messages_seen, undated)
  SELECT 'Sent', now(), (p.p->>'seen')::int, (p.p->>'undated')::int
    FROM p
  ON CONFLICT (folder) DO UPDATE
     SET last_synced_at = EXCLUDED.last_synced_at,
         messages_seen  = EXCLUDED.messages_seen,
         undated        = EXCLUDED.undated
  RETURNING last_synced_at
)
SELECT (SELECT count(*) FROM up WHERE inserted)::int     AS new_rows,
       (SELECT count(*) FROM up WHERE NOT inserted)::int AS already_known,
       (p.p->>'undated')::int                            AS undated,
       (SELECT __ISO_S__ FROM s)                         AS synced_at
  FROM p;""".replace("__ISO_S__", iso("s.last_synced_at"))

# Reconcile Sent (2026-10-28): the Sent folder read on Mailbox Watch's own clock
# and upserted with Mirror Sent's OWN statement body -- the `r` and `up` CTEs are
# cut out of MIRROR_SQL below, not retyped, so the two paths cannot write a row
# differently. Around them: `listed` gates everything (an incomplete listing
# reconciles nothing), `was` is the mirror before this statement (one snapshot,
# so it sees the rows as they were), and the read is stamped on its own
# mailbox_sync row, 'Sent-reconcile' -- not 'Sent', which stays the trigger's
# proof of life.
_MIRROR_R_UP = MIRROR_SQL[MIRROR_SQL.index("r AS ("):MIRROR_SQL.index("s AS (")]
RECONCILE_SQL = """-- Reconcile Sent: the Sent folder as the imap-health checker listed it, read
-- on Mailbox Watch's own clock (every 10 minutes, and on start or publish) --
-- because the Sent trigger reacts only to new mail, and a send that landed
-- while its connection was down is never delivered to it (Section 9,
-- Workflow 6, 2026-10-28). The `r` and `up` CTEs are Mirror Sent's, verbatim.
--
-- $1 Plan Sent Reconcile's payload: {listed, rows, seen, undated, skipped, hours}
--
--   * nothing at all happens unless `listed` is true -- the checker answered
--     with a complete listing. So a row is only ever marked seen when the
--     folder holds its Message-ID.
--   * keyed on Message-ID (the primary key): a known message only gets
--     seen_in_sent_folder = true, a message the mirror never had is inserted as
--     the trigger would have inserted it, and a repeat changes nothing.
WITH p AS (
  SELECT $1::jsonb AS p
),
listed AS (
  SELECT coalesce((p.p->>'listed')::boolean, false) AS ok FROM p
),
""" + _MIRROR_R_UP.replace("FROM p, jsonb_array_elements(p.p->'rows') AS x",
                           "FROM p, listed, jsonb_array_elements(p.p->'rows') AS x\n   WHERE listed.ok") + """was AS (
  SELECT m.message_id, m.seen_in_sent_folder
    FROM mailbox_sent m
   WHERE m.message_id IN (SELECT r.message_id FROM r)
),
s AS (
  INSERT INTO mailbox_sync (folder, last_synced_at, messages_seen, undated)
  SELECT 'Sent-reconcile', now(), (p.p->>'seen')::int, (p.p->>'undated')::int
    FROM p, listed
   WHERE listed.ok
  ON CONFLICT (folder) DO UPDATE
     SET last_synced_at = EXCLUDED.last_synced_at,
         messages_seen  = EXCLUDED.messages_seen,
         undated        = EXCLUDED.undated
  RETURNING last_synced_at
)
SELECT (SELECT ok FROM listed)                                              AS listed,
       (SELECT count(*) FROM r)::int                                        AS listed_rows,
       (SELECT count(*) FROM up WHERE inserted)::int                        AS new_rows,
       (SELECT count(*) FROM was WHERE NOT was.seen_in_sent_folder)::int    AS healed,
       (SELECT coalesce(jsonb_agg(was.message_id ORDER BY was.message_id), '[]'::jsonb)
          FROM was WHERE NOT was.seen_in_sent_folder)                       AS healed_ids,
       (SELECT count(*) FROM was WHERE was.seen_in_sent_folder)::int        AS already_seen,
       coalesce((p.p->>'skipped')::int, 0)                                  AS skipped,
       (SELECT __ISO_S__ FROM s)                                            AS synced_at
  FROM p;""".replace("__ISO_S__", iso("s.last_synced_at"))
assert "ON CONFLICT (message_id) DO UPDATE SET seen_in_sent_folder = true" in RECONCILE_SQL
assert MIRROR_SQL[MIRROR_SQL.index("up AS ("):MIRROR_SQL.index("s AS (")] in RECONCILE_SQL, (
    "Reconcile Sent's upsert is no longer Mirror Sent's, verbatim")

LOAD_SETTINGS_SQL ="""-- Load Settings: the operator's notification address, read at runtime from the
-- settings table (migration 008; written from .env by sync_settings.py), so it
-- is never baked into this workflow. Normalise Sent treats a message that went
-- only to it like a note to an own-domain colleague: not a warm-up send.
-- Always exactly one row; NULL when no address is configured.
SELECT (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email;"""

RECORD_INBOUND_SQL = """-- Record Inbound: match one INBOX message to a lead, record it once, and act on
-- it in the same statement.
--
-- Matching, strongest first: our Message-ID in its In-Reply-To/References (or,
-- for a bounce, anywhere in the NDR); the contact's own address; the address a
-- bounce names; the lead's domain -- never a freemail or our own domain. Only
-- leads this workflow has actually emailed can match.
--
-- inbound_messages is keyed on Message-ID and every action below hangs off its
-- INSERT ... RETURNING, so a message the IMAP trigger delivers twice changes
-- nothing and notifies nobody the second time.
--
-- The row also carries the operator's notification address, read from the
-- settings table at runtime, so Build Notification has nothing baked in.
--
-- A MESSAGE FROM THE OPERATOR IS NEVER MATCHED TO A LEAD -- added 2026-10-09
-- with the reply assistant (Section 9, Workflow 7), and this is the guard that
-- makes a one-word "no" from the operator harmless. The operator answers the
-- reply-review email from this same mailbox, and that answer is a reply INSIDE
-- the prospect's thread: the review email quotes it, so References carries our
-- own Message-ID and the `thread` matcher below -- the strongest one -- would
-- tie the operator's message to the prospect's lead. "No" is Section 5's
-- opt-out word, so the lead's domain would be blocklisted permanently, with no
-- error anywhere. A command-shaped message never reaches this statement at all
-- (Apply Operator Command handles it first); this catches everything else the
-- operator sends here. Such a message is still RECORDED -- `lead_id` NULL,
-- classification 'unmatched' -- so it is visible and idempotent, but nothing
-- is blocklisted, no lead advances and nobody is notified.
WITH p AS (
  SELECT $1::jsonb AS p
),
op AS (
  SELECT (SELECT value FROM settings WHERE key = 'operator_email') AS addr
),
from_operator AS (
  SELECT op.addr IS NOT NULL AND lower(op.addr) = lower(p.p->>'from_addr') AS yes
    FROM p, op
),
hit AS (
  SELECT h.lead_id, h.how
    FROM (
      SELECT o.lead_id, 'thread' AS how, 1 AS rank
        FROM outreach_log o, p
       WHERE o.message_id IN (SELECT jsonb_array_elements_text(p.p->'thread_ids'))
      UNION ALL
      SELECT c.lead_id, 'contact-email', 2
        FROM contacts c, p
       WHERE lower(c.email) = lower(p.p->>'from_addr')
         AND EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = c.lead_id AND o.channel = 'email')
      UNION ALL
      SELECT c.lead_id, 'bounced-address', 3
        FROM contacts c, p
       WHERE p.p->>'classification' = 'bounce'
         AND lower(c.email) IN (SELECT jsonb_array_elements_text(p.p->'mentioned_addrs'))
         AND EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = c.lead_id AND o.channel = 'email')
      UNION ALL
      SELECT l.id, 'lead-domain', 4
        FROM leads l, p
       WHERE NOT (p.p->>'freemail')::boolean
         AND NOT (p.p->>'own_domain')::boolean
         AND lower(l.domain) = p.p->>'from_domain'
         AND EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = l.id AND o.channel = 'email')
    ) h, from_operator f
   WHERE NOT f.yes
   ORDER BY h.rank, h.lead_id
   LIMIT 1
),
ins AS (
  INSERT INTO inbound_messages (message_id, received_at, from_addr, subject, lead_id, matched_by,
                                classification, opt_out_keyword, body_excerpt,
                                in_reply_to, references_raw, thread_ids, spam_complaint, bounce_kind)
  SELECT p.p->>'message_id', (p.p->>'received_at')::timestamptz, p.p->>'from_addr', p.p->>'subject',
         (SELECT lead_id FROM hit), (SELECT how FROM hit),
         CASE WHEN (SELECT lead_id FROM hit) IS NULL THEN 'unmatched' ELSE p.p->>'classification' END,
         p.p->>'opt_out_keyword', p.p->>'body_excerpt',
         -- Migration 017: stored as received, because a reply draft has to
         -- thread to the conversation it answers and these were parsed and
         -- thrown away until 2026-10-08.
         p.p->>'in_reply_to', p.p->>'references_raw',
         coalesce(ARRAY(SELECT jsonb_array_elements_text(p.p->'thread_ids')), '{}'),
         -- Migration 021: a spam complaint pauses Send (Workflow 6, the brake),
         -- matched to a lead or not -- "any spam complaint".
         coalesce((p.p->>'spam_complaint')::boolean, false),
         -- Migration 022: permanent or transient, on a bounce matched to a lead
         -- (an unmatched one is no send's bounce). A permanent one fires the
         -- table's trigger, which unverifies the contact the bounce names.
         CASE WHEN (SELECT lead_id FROM hit) IS NOT NULL AND p.p->>'classification' = 'bounce'
              THEN p.p->>'bounce_kind' END
    FROM p
  ON CONFLICT (message_id) DO NOTHING
  RETURNING lead_id, classification, received_at, bounce_kind, thread_ids
),
last_send AS (
  SELECT o.id
    FROM outreach_log o
   WHERE o.lead_id = (SELECT lead_id FROM ins)
     AND o.channel = 'email' AND o.message_id IS NOT NULL
   ORDER BY o.sent_at DESC
   LIMIT 1
),
logged AS (
  UPDATE outreach_log o
     SET replied    = CASE WHEN i.classification IN ('reply', 'opt-out') THEN true ELSE o.replied END,
         replied_at = CASE WHEN i.classification IN ('reply', 'opt-out')
                           THEN coalesce(o.replied_at, i.received_at, now()) ELSE o.replied_at END,
         reply_body = CASE WHEN i.classification IN ('reply', 'opt-out')
                           THEN coalesce(o.reply_body, p.p->>'reply_text') ELSE o.reply_body END,
         outcome    = CASE i.classification
                        WHEN 'opt-out' THEN 'opt-out:' || (p.p->>'opt_out_keyword')
                        WHEN 'reply'   THEN coalesce(o.outcome, 'replied')
                        WHEN 'bounce'  THEN 'bounced'
                        ELSE o.outcome END,
         -- Migration 022: the send's bounce kind, which the brake counts by. A
         -- permanent report sticks -- a later delay warning cannot downgrade it.
         bounce_kind = CASE WHEN i.classification <> 'bounce' THEN o.bounce_kind
                            WHEN o.bounce_kind = 'permanent' THEN 'permanent'
                            ELSE i.bounce_kind END
    FROM ins i, p
   WHERE o.id = (SELECT id FROM last_send)
     AND i.classification IN ('reply', 'opt-out', 'bounce')
  RETURNING o.id
),
advanced AS (
  -- Section 9: "Any reply -> kill follow-up sequence, set status='replied'".
  -- A bounce or an out-of-office is not a reply and does not do this.
  UPDATE leads l
     SET status = 'replied', updated_at = now()
    FROM ins i
   WHERE l.id = i.lead_id
     AND i.classification IN ('reply', 'opt-out')
     AND l.status IN ('sent', 'lost')
  RETURNING l.id
),
blocked AS (
  -- Section 5 / Section 9: an opt-out blocklists the domain, immediately and
  -- permanently -- the lead's domain, and the sender's own if it is a company
  -- domain that differs from it.
  INSERT INTO blocklist (domain, reason)
  SELECT DISTINCT v.dom, 'opt-out: replied "' || (p.p->>'opt_out_keyword') || '" -- ' || (p.p->>'message_id')
    FROM ins i
    JOIN leads l ON l.id = i.lead_id
    CROSS JOIN p
    CROSS JOIN LATERAL (VALUES
      (lower(l.domain)),
      (CASE WHEN NOT (p.p->>'freemail')::boolean AND NOT (p.p->>'own_domain')::boolean
            THEN p.p->>'from_domain' END)) AS v(dom)
   WHERE i.classification = 'opt-out'
     AND v.dom IS NOT NULL AND v.dom <> ''
  ON CONFLICT (domain) DO NOTHING
  RETURNING domain
)
SELECT ((SELECT count(*) FROM ins) = 1
        AND (SELECT lead_id FROM ins) IS NOT NULL
        AND (SELECT classification FROM ins) IN ('reply', 'opt-out', 'bounce')) AS notify,
       coalesce((SELECT classification FROM ins), 'already-recorded')           AS classification,
       p.p->>'opt_out_keyword'                                                  AS opt_out_keyword,
       l.company_name                                                           AS company_name,
       l.domain                                                                 AS domain,
       l.country                                                                AS country,
       -- CRO, site or SMO (2026-10-09, lead_company_type(), migration 019):
       -- which one-pager the notification links.
       lead_company_type(e.raw_extraction, l.source)          AS company_type,
       s.fit_score                                                              AS fit_score,
       c.email                                                                  AS contact_email,
       p.p->>'from_addr'                                                        AS from_addr,
       p.p->>'subject'                                                          AS subject,
       p.p->>'received_at'                                                      AS received_at,
       (SELECT how FROM hit)                                                    AS matched_by,
       p.p->>'body_excerpt'                                                     AS body_excerpt,
       coalesce((SELECT array_agg(domain ORDER BY domain) FROM blocked), '{}')  AS blocklisted,
       (SELECT lead_id FROM ins)                                                AS lead_id,
       -- Migration 022: what the bounce is, and whether the trigger on the table
       -- unverifies the contact for it. The same function decides both; the write
       -- of the trigger lands after the snapshot this SELECT reads.
       (SELECT bounce_kind FROM ins)                                            AS bounce_kind,
       coalesce((SELECT i.bounce_kind = 'permanent' AND c.verified
                        AND bounce_names_address(i.thread_ids, p.p->>'body_excerpt', c.email)
                   FROM ins i), false)                                          AS contact_unverified,
       (SELECT count(*) FROM logged)::int                                       AS outreach_updated,
       (SELECT count(*) FROM advanced)::int                                     AS lead_updated,
       (SELECT value FROM settings WHERE key = 'operator_email')                AS operator_email
  FROM p
  LEFT JOIN leads l    ON l.id = (SELECT lead_id FROM hit)
  LEFT JOIN scores s   ON s.lead_id = l.id
  LEFT JOIN contacts c ON c.lead_id = l.id
  LEFT JOIN enrichments e ON e.lead_id = l.id;"""

COMMAND_CONTEXT_SQL = with_iso("""-- Load Command Context: the three things Decide Command cannot read off the
-- message itself (Section 9, Workflow 7). READ-ONLY -- it changes nothing, so a
-- message that turns out not to be an operator command has cost one SELECT.
--
-- $1 { msg: Classify Inbound's payload, cmd: its operator-command parse }
--
--   * the operator's address, from `settings` at runtime (migration 008). It is
--     never baked into workflow JSON, which is exactly why the sender check
--     cannot live in code_operator_command.js.
--   * the one-time code, if the message quoted one: does it exist, has it been
--     used, has it expired, and which draft is it for (migration 017).
--   * that draft's state and its current text, which an EDIT reframes.
--
-- Nothing here decides anything. Decide Command judges, and Apply Operator
-- Command re-derives all three before it writes -- a bug in between can refuse
-- a real approval, never accept a forged one.
WITH p AS (
  SELECT $1::jsonb AS p
)
SELECT p.p->'msg'                                              AS payload,
       p.p->'cmd'                                              AS command,
       (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email,
       ISO(now())                                              AS now,
       a.code IS NOT NULL                                      AS code_found,
       ISO(a.used_at)                                          AS code_used_at,
       ISO(a.expires_at)                                       AS code_expires_at,
       a.kind                                                  AS code_kind,
       a.outcome                                               AS code_outcome,
       a.draft_id                                              AS draft_id,
       a.lead_id                                               AS code_lead_id,
       (SELECT l.domain FROM leads l WHERE l.id = a.lead_id)   AS code_lead_domain,
       d.status                                                AS draft_status,
       d.channel                                               AS draft_channel,
       d.variant                                               AS draft_variant,
       coalesce(d.edited_body, d.body)                         AS draft_body
  FROM p
  LEFT JOIN reply_approvals a ON a.code = upper(p.p->'cmd'->>'code')
  LEFT JOIN drafts d          ON d.id = a.draft_id;""")

COMMAND_APPLY_SQL = """-- Apply Operator Command: record what arrived, and do what it is allowed to do.
--
-- $1 Decide Command's verdict (with the message payload and the parse on it)
--
-- THE RECORD COMES FIRST IN IMPORTANCE, not in the statement: every
-- command-shaped message the mailbox receives gets a row in operator_commands,
-- accepted or refused, keyed on Message-ID so a re-delivery acts once -- the
-- role inbound_messages plays for a prospect message. The refused rows are the
-- point (migration 017): a spoofed sender, a failed SPF or DKIM, an unknown,
-- expired or reused code.
--
-- EVERYTHING THAT GRANTS AUTHORITY IS RE-DERIVED HERE and nothing is taken from
-- the item, exactly as Claim Send re-checks what Decide Send decided:
--   * the operator address comes from `settings`, again;
--   * `sender_ok` is computed, not read;
--   * the code must still be usable, through reply_approval_usable() --
--     migration 017's single definition of "may be acted on now";
--   * the draft must still be the pending draft that code belongs to.
-- Migration 017's CHECK then refuses to store `accepted` at all unless SPF,
-- DKIM and the sender all passed, so a bug in the workflow can refuse a real
-- approval and cannot accept a forged one.
--
-- The code is marked used ONLY when the draft actually moved, so a refusal --
-- including an EDIT that breaks Section 5's one-URL rule -- leaves the code
-- good for another try.
--
-- `payload` is handed back unchanged: a command-shaped message that did NOT
-- come from the operator falls through to Record Inbound, because it may well
-- be a prospect writing (`handled` is false for it).
--
-- CONTACT (2026-10-28, migration 023) carries no code: each line names a lead
-- by domain and gives its address. The same authentication is re-derived here;
-- each line is then judged against the database -- the lead exists, has never
-- been emailed, is at scored / contact_found / drafted, and neither domain is
-- blocklisted -- and every line that passes, in this one statement: upserts the
-- lead's contact (that address, verified = true by the operator's word; a name
-- on the line replaces the stored one, otherwise the stored one stays -- the
-- greeting uses it only when the address carries it), clears its
-- contact_attempts row, and moves the lead to contact_found, so Drafting writes
-- its first touch on its next tick through the normal gate (Workflow 5).
-- Nothing is sent by this command. A re-delivered message changes nothing: the
-- side effects run only while its Message-ID is not yet in operator_commands.
WITH p AS (
  SELECT $1::jsonb AS p
),
j AS (
  SELECT p.p->'payload'                                        AS payload,
         p.p->'payload'->>'message_id'                         AS message_id,
         (p.p->'payload'->>'received_at')::timestamptz          AS received_at,
         lower(p.p->'payload'->>'from_addr')                    AS from_addr,
         left(coalesce(p.p->'payload'->>'subject', ''), 300)    AS subject,
         nullif(p.p->>'command', '')                            AS command,
         nullif(upper(coalesce(p.p->>'code', '')), '')          AS code,
         coalesce((p.p->>'spf_pass')::boolean, false)           AS spf_pass,
         coalesce((p.p->>'dkim_pass')::boolean, false)          AS dkim_pass,
         (p.p->>'refused_reason')                               AS refused_reason,
         (p.p->>'replacement')                                  AS replacement,
         (p.p->>'edited_body')                                  AS edited_body,
         (p.p->>'draft_id')::bigint                             AS draft_id,
         (p.p->>'outcome')                                      AS outcome,
         p.p->>'code_kind'                                      AS code_kind,
         p.p->'contact_lines'                                   AS contact_lines,
         (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email,
         -- Migration 031: nobody approves a draft from a held source.
         (SELECT lead_held_source(d.lead_id) FROM drafts d
           WHERE d.id = (p.p->>'draft_id')::bigint)              AS held_source
    FROM p
),
ok AS (
  SELECT j.*,
         (j.spf_pass AND j.dkim_pass AND j.operator_email IS NOT NULL
          AND lower(j.operator_email) = j.from_addr)            AS sender_ok,
         (j.refused_reason IS NULL AND j.command IS NOT NULL AND j.code IS NOT NULL
          AND j.spf_pass AND j.dkim_pass AND j.operator_email IS NOT NULL
          AND lower(j.operator_email) = j.from_addr
          AND reply_approval_usable(j.code)
          AND (j.held_source IS NULL OR j.outcome = 'rejected'))  AS may_act,
         -- What the operator reads when an APPROVE or EDIT meets a held source (migration 031).
         CASE WHEN j.held_source IS NOT NULL AND j.code IS NOT NULL AND j.outcome IS DISTINCT FROM 'rejected'
              THEN coalesce(j.command, 'the command') || ' refused: draft #' || j.draft_id
                   || ' cannot be approved -- ' || j.held_source || '. Nobody can approve a draft from a held '
                   || 'source; the hold is lifted for the whole source (migration 026''s recipe). The draft '
                   || 'stays pending, and this code still works for REJECT.' END AS held_refusal,
         (j.refused_reason IS NULL AND j.command = 'CONTACT'
          AND j.spf_pass AND j.dkim_pass AND j.operator_email IS NOT NULL
          AND lower(j.operator_email) = j.from_addr
          AND jsonb_typeof(j.contact_lines) = 'array'
          AND NOT EXISTS (SELECT 1 FROM operator_commands oc
                           WHERE oc.message_id = j.message_id))  AS may_contact
    FROM j
),
used AS (
  UPDATE reply_approvals a
     SET used_at            = now(),
         used_by_message_id = ok.message_id,
         outcome            = ok.outcome
    FROM ok
   WHERE a.code = ok.code
     AND ok.may_act
     AND a.used_at IS NULL
     AND a.draft_id = ok.draft_id
  RETURNING a.code, a.draft_id, a.outcome, a.kind
),
act AS (
  UPDATE drafts d
     SET status        = CASE WHEN u.outcome = 'rejected' THEN 'rejected' ELSE 'approved' END,
         reject_reason = CASE WHEN u.outcome = 'rejected' THEN 'bad draft' ELSE d.reject_reason END,
         edited_body   = CASE WHEN u.outcome = 'edited' THEN ok.edited_body ELSE d.edited_body END
    FROM used u, ok
   WHERE d.id = u.draft_id
     AND d.status = 'pending'
  RETURNING d.id, d.status, d.variant
),
-- CONTACT: every line, judged. Empty unless may_contact.
cl AS (
  SELECT x.n::int                                              AS line,
         lower(x.v->>'domain')                                 AS domain,
         lower(x.v->>'email')                                  AS email,
         nullif(x.v->>'name', '')                              AS name,
         x.v->>'problem'                                       AS problem,
         l.id                                                  AS lead_id,
         l.company_name                                        AS company_name,
         l.status                                              AS lead_status,
         lead_company_type(e.raw_extraction, l.source)         AS company_type,
         lead_niche(e.raw_extraction, l.source)                AS niche,
         (EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = l.id)
          OR EXISTS (SELECT 1 FROM mailbox_sent m WHERE m.lead_id = l.id AND m.external)) AS emailed,
         EXISTS (SELECT 1 FROM blocklist b WHERE lower(l.domain) = b.domain
                                              OR lower(l.domain) LIKE '%.' || b.domain) AS lead_blocked,
         EXISTS (SELECT 1 FROM blocklist b WHERE split_part(lower(x.v->>'email'), '@', 2) = b.domain
                                              OR split_part(lower(x.v->>'email'), '@', 2) LIKE '%.' || b.domain)
                                                               AS email_blocked,
         -- Two lines for one lead: the later one is what the operator meant.
         x.n < max(x.n) OVER (PARTITION BY lower(x.v->>'domain')) AS superseded
    FROM ok
   CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN ok.may_contact THEN ok.contact_lines
                                                ELSE '[]'::jsonb END) WITH ORDINALITY AS x(v, n)
    LEFT JOIN leads l       ON lower(l.domain) IN (lower(x.v->>'domain'), 'www.' || lower(x.v->>'domain'))
    LEFT JOIN enrichments e ON e.lead_id = l.id
),
cv AS (
  SELECT cl.*,
         CASE WHEN cl.problem IS NOT NULL THEN cl.problem
              WHEN cl.superseded THEN 'a later line names the same lead'
              WHEN cl.lead_id IS NULL THEN 'no lead has the domain ' || cl.domain
              WHEN cl.emailed THEN 'this lead has already been emailed'
              WHEN cl.lead_status NOT IN ('scored', 'contact_found', 'drafted')
                THEN 'this lead is ' || cl.lead_status
              WHEN cl.lead_blocked THEN 'the lead''s domain is on the blocklist'
              WHEN cl.email_blocked THEN 'that address''s domain is on the blocklist'
              WHEN cl.email !~ '^[^ @<>(),;:"'']+@[a-z0-9-]+([.][a-z0-9-]+)+$' THEN 'not an email address'
         END AS refused
    FROM cl
),
cup AS (
  INSERT INTO contacts (lead_id, name, title, email, linkedin_url, apollo_id, verified)
  SELECT cv.lead_id, cv.name, NULL, cv.email, NULL, NULL, true
    FROM cv
   WHERE cv.refused IS NULL
  ON CONFLICT (lead_id) DO UPDATE SET
    email    = EXCLUDED.email,
    verified = true,
    name     = coalesce(EXCLUDED.name, contacts.name),
    title    = CASE WHEN EXCLUDED.name IS NOT NULL THEN NULL ELSE contacts.title END
  RETURNING lead_id
),
cadv AS (
  UPDATE leads l
     SET status = 'contact_found', updated_at = now()
   WHERE l.id IN (SELECT cv.lead_id FROM cv WHERE cv.refused IS NULL)
     AND l.status IN ('scored', 'contact_found', 'drafted')
  RETURNING l.id
),
catt AS (
  DELETE FROM contact_attempts a
   WHERE a.lead_id IN (SELECT cv.lead_id FROM cv WHERE cv.refused IS NULL)
  RETURNING a.lead_id
),
res AS (
  SELECT CASE WHEN ok.command = 'CONTACT' THEN (SELECT count(*) FROM cup) > 0
              ELSE (SELECT count(*) FROM act) = 1 END          AS accepted,
         (SELECT jsonb_agg(jsonb_build_object(
                   'line', cv.line, 'domain', cv.domain, 'email', cv.email, 'name', cv.name,
                   'lead_id', cv.lead_id, 'company', cv.company_name, 'company_type', cv.company_type,
                   'niche', cv.niche, 'refused', cv.refused) ORDER BY cv.line)
            FROM cv)                                            AS contact_results
    FROM ok
),
rec AS (
  INSERT INTO operator_commands (message_id, received_at, from_addr, subject, command, code,
                                 spf_pass, dkim_pass, sender_ok, accepted, refused_reason,
                                 replacement, draft_id, contact_lines)
  SELECT ok.message_id, coalesce(ok.received_at, now()), ok.from_addr, nullif(ok.subject, ''),
         ok.command, ok.code, ok.spf_pass, ok.dkim_pass, ok.sender_ok,
         res.accepted,
         CASE WHEN res.accepted THEN NULL
              WHEN ok.may_contact THEN 'no CONTACT line could be applied (each line says why)'
              ELSE coalesce(ok.refused_reason, ok.held_refusal,
                            'the code or the draft changed between the read and the write') END,
         CASE WHEN ok.command = 'EDIT' THEN ok.replacement END,
         ok.draft_id,
         CASE WHEN ok.command = 'CONTACT' THEN res.contact_results END
    FROM ok, res
  ON CONFLICT (message_id) DO NOTHING
  RETURNING message_id, accepted, refused_reason
)
SELECT (SELECT count(*) FROM rec) = 1                     AS recorded,
       res.accepted                                       AS accepted,
       -- Re-derived, not carried over from the item: "this is the operator's
       -- own mail" is the decision that stops a prospect's reply being
       -- recorded, so it is made from `settings` here too.
       (ok.sender_ok AND ok.spf_pass AND ok.dkim_pass)     AS handled,
       -- An acknowledgement goes only to an authenticated operator, and only
       -- the first time this Message-ID is seen: a re-delivery records nothing
       -- new and must not answer twice.
       (ok.sender_ok AND ok.spf_pass AND ok.dkim_pass
        AND (SELECT count(*) FROM rec) = 1)               AS notify,
       ok.operator_email                                  AS notify_to,
       ok.message_id                                      AS message_id,
       ok.subject                                         AS subject,
       ok.command                                         AS command,
       ok.code                                            AS code,
       ok.code_kind                                       AS code_kind,
       ok.spf_pass                                        AS spf_pass,
       ok.dkim_pass                                       AS dkim_pass,
       ok.sender_ok                                       AS sender_ok,
       CASE WHEN res.accepted THEN NULL
            WHEN ok.may_contact THEN 'no CONTACT line could be applied (each line says why)'
            ELSE coalesce(ok.refused_reason, ok.held_refusal,
                          'the code or the draft changed between the read and the write') END
                                                          AS refused_reason,
       ok.draft_id                                        AS draft_id,
       (SELECT status FROM act)                           AS draft_status,
       (SELECT variant FROM act)                          AS draft_variant,
       CASE WHEN (SELECT count(*) FROM act) = 1 THEN ok.edited_body END AS edited_body,
       (SELECT outcome FROM used)                         AS outcome,
       res.contact_results                                AS contact_results,
       ok.payload                                         AS payload
  FROM ok, res;"""

REPLY_QUEUE_SQL = with_iso("""-- Find Replies To Answer -- the Reply Assistant's queue (Section 9, Workflow 7).
-- READ-ONLY, one row per prospect message that still needs an answer.
--
-- $1 now_override ('' in the shipped workflow), $2 batch_size
--
-- THE QUEUE IS inbound_messages, NOT leads, and that is the whole of its
-- idempotency: one drafted reply per prospect MESSAGE, for ever, because a
-- reply_approvals row keyed to that Message-ID is proof one was drafted --
-- whatever became of it. So a rejected reply is never redrafted (delete its
-- reply_approvals row to ask for another), an expired code does not cause a
-- second draft, and a prospect who writes again gets a new answer because that
-- is a new Message-ID. Section 7's rule holds too: a missed run just means the
-- next one finds the same message waiting.
--
-- Only `reply` is queued. An auto-reply, a bounce and an opt-out are not a
-- person asking something (Classify Inbound's precedence), and an opt-out most
-- certainly does not get answered.
--
-- The blocklist is checked HERE as well as in the send lane, so a prospect who
-- replied and then opted out costs no model call at all.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
q AS (
  SELECT i.message_id, i.received_at, i.from_addr, i.subject, i.in_reply_to, i.references_raw,
         i.thread_ids, i.body_excerpt, i.lead_id
    FROM inbound_messages i
    JOIN leads l ON l.id = i.lead_id
   WHERE i.classification = 'reply'
     AND i.lead_id IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM reply_approvals a WHERE a.inbound_message_id = i.message_id)
     AND NOT __LEAD_BLOCKED__
     AND NOT __FROM_BLOCKED__
     -- docs/tenancy.md 6: a standby site drafts nothing (no model call, no code, no review email).
     AND __SITE_ACTIVE__
   ORDER BY i.received_at, i.message_id
   LIMIT $2::int
)
SELECT q.message_id                                                     AS inbound_message_id,
       ISO(q.received_at)                                               AS received_at,
       q.from_addr                                                      AS from_addr,
       q.subject                                                        AS subject,
       q.in_reply_to                                                    AS in_reply_to,
       q.references_raw                                                 AS references_raw,
       q.thread_ids                                                     AS thread_ids,
       -- What they wrote, above the quoted thread. outreach_log.reply_body has
       -- it to 4,000 characters but holds the FIRST reply on that lead for
       -- ever (Record Inbound coalesces), so it is used only when its
       -- replied_at is this very message; otherwise the 600-character excerpt
       -- in inbound_messages, which is per message and therefore always about
       -- the right one.
       coalesce((SELECT o.reply_body FROM outreach_log o
                  WHERE o.lead_id = q.lead_id AND o.reply_body IS NOT NULL
                    AND o.replied_at = q.received_at
                  ORDER BY o.sent_at DESC LIMIT 1), q.body_excerpt)      AS reply_text,
       l.id                                                             AS lead_id,
       l.company_name                                                   AS company_name,
       l.domain                                                         AS domain,
       l.country                                                        AS country,
       l.source                                                         AS source,
       -- CRO, site or SMO: lead_company_type(), the one definition (migration 019).
       lead_company_type(e.raw_extraction, l.source)          AS company_type,
       -- A name only when the person who wrote IS the contact on file; the
       -- display name is not stored and a first name guessed out of a local
       -- part would be an invented fact in the greeting.
       (SELECT c.name FROM contacts c
         WHERE c.lead_id = l.id AND lower(c.email) = lower(q.from_addr) AND coalesce(c.name, '') <> ''
         LIMIT 1)                                                       AS their_name,
       -- Our own side of the thread, oldest first, exactly as it was sent.
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                  'subject', d.subject, 'body', o.message_body,
                  'sent_at', ISO2(o.sent_at), 'message_id', o.message_id,
                  'variant', d.variant) ORDER BY o.sent_at), '[]'::jsonb)
          FROM outreach_log o
          LEFT JOIN drafts d ON d.id = o.draft_id
         WHERE o.lead_id = l.id AND o.channel = 'email' AND o.message_id IS NOT NULL)
                                                                        AS thread,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                  'code', k.code, 'slot', k.slot, 'body', btrim(k.body),
                  'countries', to_jsonb(k.countries), 'measured', k.measured,
                  'confirmed', k.confirmed, 'active', k.active,
                  'capabilities', to_jsonb(k.capabilities),
                  'company_types', to_jsonb(k.company_types)) ORDER BY k.code), '[]'::jsonb)
          FROM claims_library k
         WHERE k.active AND k.confirmed)                                AS library,
       e.therapeutic_areas                                              AS therapeutic_areas,
       e.phases                                                         AS phases,
       e.raw_extraction->>'city'                                        AS city,
       e.founder_name                                                   AS founder_name,
       e.employee_estimate                                              AS employee_estimate
  FROM q
  JOIN leads l ON l.id = q.lead_id
  LEFT JOIN enrichments e ON e.lead_id = l.id
 ORDER BY q.received_at, q.message_id;""").replace(
    "__LEAD_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(l.domain)")
).replace(
    "__FROM_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(split_part(i.from_addr, '@', 2))")
).replace("ISO2(o.sent_at)", iso("o.sent_at")).replace("__SITE_ACTIVE__", SITE_ACTIVE)

REPLY_WRITE_SQL = with_iso("""-- Write Reply Draft & Issue Code: the drafted reply into `drafts` as PENDING,
-- and its one-time code into reply_approvals (Section 9, Workflow 7).
--
-- $1 Assemble Reply's payload, with the `review` block the email shows
--
-- A REPLY IS ALWAYS PENDING. Nothing here can approve it: no claim check runs
-- on a reply, the operator reads every one, and migration 018 puts that on the
-- table as well -- a `reply/` draft cannot become `approved` without a
-- one-time code, and `approved_by = 'auto'` on one is refused by name.
--
-- The code comes from reply_approval_issue() (migration 018), which is the only
-- definition of how a code is minted, reused and reaped. Writing one here by
-- hand would have to know that 017's partial unique index allows exactly one
-- unused code per draft, and that an expired unused one blocks its own
-- replacement until it is reaped.
--
-- The NOT EXISTS is the same idempotency the queue uses, re-checked at the
-- write: two runs overlapping on one prospect message write one draft.
--
-- `hold_reason` is set to the waiting command on purpose: the Daily Digest's
-- HELD FOR A PERSON section reads that column, so a drafted reply nobody has
-- answered shows up there with its code, next to everything else waiting.
WITH p AS (
  SELECT $1::jsonb AS p
),
ins AS (
  INSERT INTO drafts (lead_id, channel, variant, subject, body, status)
  SELECT (p.p->>'lead_id')::bigint, p.p->'draft'->>'channel', p.p->'draft'->>'variant',
         p.p->'draft'->>'subject', p.p->'draft'->>'body', 'pending'
    FROM p
   WHERE NOT EXISTS (SELECT 1 FROM reply_approvals a
                      WHERE a.inbound_message_id = p.p->>'inbound_message_id')
     AND __SITE_ACTIVE__   -- docs/tenancy.md 6: re-checked at the write (a switch may flip it mid-run)
  RETURNING id, lead_id, subject, body
),
code AS (
  SELECT ins.id AS draft_id,
         reply_approval_issue('reply', ins.id, ins.lead_id, p.p->>'inbound_message_id') AS code
    FROM ins, p
),
held AS (
  UPDATE drafts d
     SET hold_reason = 'reply: waiting for your APPROVE / REJECT / EDIT ' || code.code
    FROM code
   WHERE d.id = code.draft_id
  RETURNING d.id, d.hold_reason
),
a AS (
  SELECT r.code, r.kind, r.draft_id, r.lead_id, r.issued_at, r.expires_at
    FROM reply_approvals r
   WHERE r.code = (SELECT code FROM code)
)
SELECT (SELECT count(*) FROM ins) = 1        AS written,
       (SELECT id FROM ins)                  AS draft_id,
       (p.p->>'lead_id')::bigint             AS lead_id,
       (SELECT code FROM code)               AS code,
       ISO(a.issued_at)                      AS issued_at,
       ISO(a.expires_at)                     AS expires_at,
       (SELECT subject FROM ins)             AS subject,
       (SELECT body FROM ins)                AS body,
       (SELECT hold_reason FROM held)        AS hold_reason,
       p.p->'review'                         AS review,
       p.p->>'inbound_message_id'            AS inbound_message_id,
       (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email
  FROM p
  LEFT JOIN a ON true;""").replace("__SITE_ACTIVE__", SITE_ACTIVE)

REMINDER_DUE_SQL = with_iso("""-- Find Due Reminders -- Section 9, Workflow 7: "Remind me after 4 hours."
-- READ-ONLY. One row per open code the operator has not answered.
--
-- $1 now_override ('' in the shipped workflow), $2 remind_hours
--
-- `reminded_at` means "when the operator was last TOLD about this code, by any
-- email" -- the reply-review email stamps it through the same statement a
-- reminder does (Record Review Sent / Record Reminder), and so does the digest
-- for the codes it carried. So NULL means nobody has been told at all, which is
-- due at once: that is the self-heal for a review email or a digest SMTP
-- refused, and it is why this is not simply `coalesce(reminded_at, issued_at)`.
-- Otherwise each reminder lands remind_hours after the last -- the shape of the
-- IMAP health check's 6-hourly reminder while a problem lasts.
--
-- Nothing is due once the code has expired: at that point there is nothing the
-- operator could do with it, and the next digest or the next reply mints a
-- fresh one.
--
-- REPLIES ONLY since 2026-10-30 (migration 028). Until then an `email-hold` code
-- -- a held first touch or follow-up the digest listed -- was reminded about
-- too, every 4 hours each: on 2026-10-30 that was 20+ "still waiting" emails in
-- two minutes about Overture source holds and drafts with no address, none of
-- them a decision about the words. A held email is now the Daily Digest's
-- alone: counted by reason, and coded only when its hold needs a person.
--
-- The draft must still be pending: one rejected or approved in the NocoDB grid
-- needs no nudge, even if its code is technically still open.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
)
SELECT a.code                                 AS code,
       a.kind                                 AS kind,
       a.draft_id                             AS draft_id,
       a.lead_id                              AS lead_id,
       ISO(a.issued_at)                       AS issued_at,
       ISO(a.expires_at)                      AS expires_at,
       ISO(a.reminded_at)                     AS reminded_at,
       ISO(clk.now)                           AS now,
       d.channel                              AS channel,
       d.variant                              AS variant,
       d.subject                              AS subject,
       coalesce(d.edited_body, d.body)        AS body,
       d.hold_reason                          AS hold_reason,
       l.company_name                         AS company_name,
       l.domain                               AS domain,
       l.country                              AS country,
       i.body_excerpt                         AS their_text,
       (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email
  FROM reply_approvals a
  JOIN drafts d ON d.id = a.draft_id
  JOIN leads l  ON l.id = a.lead_id
  LEFT JOIN inbound_messages i ON i.message_id = a.inbound_message_id
  CROSS JOIN clk
 WHERE a.kind = 'reply'
   AND a.used_at IS NULL
   AND a.expires_at > clk.now
   AND d.status = 'pending'
   AND (a.reminded_at IS NULL OR a.reminded_at <= clk.now - make_interval(hours => $2::int))
   AND __SITE_ACTIVE__   -- docs/tenancy.md 6: a standby site reminds nobody
 ORDER BY a.issued_at, a.code
 LIMIT 20;""").replace("__SITE_ACTIVE__", SITE_ACTIVE)

REMINDER_STAMP_SQL = """-- Record Review Sent / Record Reminder -- one statement for both, so "the
-- operator has been told about this code" can only mean one thing.
--
-- Stamps reminded_at, and only once SMTP accepted the message, so one that could
-- not go out is sent again on the next tick -- the rule the Daily Digest and the
-- IMAP health alert already follow. An unstamped code reads as "nobody has been
-- told", which Find Due Reminders treats as due at once.
--
-- $1 the sender's `record` ({code}); $2 the email node's output (nodemailer's
--    info, or {error} -- the node continues on error)
WITH p AS (
  SELECT $1::jsonb AS d, $2::jsonb AS r
),
upd AS (
  UPDATE reply_approvals a
     SET reminded_at = now()
    FROM p
   WHERE a.code = p.d->>'code'
     AND a.used_at IS NULL
     AND p.r->>'error' IS NULL
     AND jsonb_typeof(p.r->'accepted') = 'array'
     AND jsonb_array_length(p.r->'accepted') > 0
  RETURNING a.code, a.reminded_at
)
SELECT p.d->>'code'                   AS code,
       (SELECT count(*) FROM upd)::int AS recorded,
       p.r->>'error'                  AS error
  FROM p;"""

# The candidate row Decide Reply Send sees. Kept as a list, like
# CANDIDATE_COLUMNS, so the wiring guard knows exactly which fields exist.
REPLY_CANDIDATE_COLUMNS = [
    ("d.id", "draft_id"),
    ("d.lead_id", "lead_id"),
    ("d.channel", "channel"),
    ("d.status", "status"),
    ("d.variant", "variant"),
    ("d.subject", "subject"),
    ("coalesce(d.edited_body, d.body)", "body"),
    ("l.domain", "domain"),
    ("l.country", "country"),
    ("l.status", "lead_status"),
    ("a.code", "code"),
    ("a.used_at IS NOT NULL", "approval_used"),
    ("a.outcome", "approval_outcome"),
    # The reply goes back to the address that WROTE, not to contacts.email --
    # measured on lead 26, where the person who answered was not the address we
    # wrote to (Section 9, Workflow 6).
    ("i.from_addr", "to_addr"),
    ("i.message_id", "their_message_id"),
    ("i.references_raw", "references_raw"),
    ("i.thread_ids", "thread_ids"),
    ("i.message_id IS NOT NULL", "inbound_exists"),
    ("(SELECT coalesce(array_agg(o.message_id ORDER BY o.sent_at), '{}') FROM outreach_log o "
     "WHERE o.lead_id = d.lead_id AND o.channel = 'email' AND o.message_id IS NOT NULL)", "our_message_ids"),
    (BLOCKED_DOMAIN.format(d="lower(l.domain)"), "lead_domain_blocked"),
    (BLOCKED_DOMAIN.format(d="lower(split_part(i.from_addr, '@', 2))"), "recipient_domain_blocked"),
]

REPLY_SEND_STATE_SQL = """-- Load Reply Send State: every approved REPLY draft, with what each guard needs
-- (Section 9, Workflow 7). One statement, one snapshot, one clock.
--
-- $1 now_override -- '' in the shipped workflow (checked at build time).
--
-- There is no warm-up history here and no business-hours input, because a reply
-- is not cold outreach: it skips the ceiling, the recipient's business hours and
-- the pacing floor (code_reply_decide.js says why for each). What it does not
-- skip is in this query -- the blocklist on both domains, a used approval code
-- with an approve-or-edit outcome, and the thread headers it must carry.
--
-- `d.variant LIKE 'reply/%' ` is the whole boundary between the two lanes: the
-- cold Load Send State excludes exactly that, so no draft can be seen by both
-- and the two lanes can never disagree about which rules apply to one.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
cand AS (
  SELECT __REPLY_CANDIDATE_COLUMNS__
    FROM drafts d
    JOIN leads l ON l.id = d.lead_id
    LEFT JOIN reply_approvals a   ON a.draft_id = d.id
    LEFT JOIN inbound_messages i  ON i.message_id = a.inbound_message_id
   WHERE d.channel = 'email'          -- Section 6: LinkedIn is sent by a human. Always.
     AND d.status = 'approved'
     AND coalesce(d.variant, '') LIKE 'reply/%'
   ORDER BY d.id
   LIMIT 50
)
SELECT __ISO_CLOCK__ AS clock,
       -- docs/tenancy.md 6: only the active site sends a reply. NULL = no row = not active.
       (SELECT value FROM settings WHERE key = 'site_state') AS site_state,
       (SELECT coalesce(json_agg(row_to_json(cand)), '[]'::json) FROM cand) AS candidates,
       (SELECT coalesce(json_object_agg(k, n), '{}'::json)
          FROM (SELECT coalesce(status, '?') AS k, count(*) AS n
                  FROM drafts WHERE coalesce(variant, '') LIKE 'reply/%' GROUP BY 1) s) AS replies_by_status;"""

REPLY_SEND_STATE_SQL = (
    REPLY_SEND_STATE_SQL
    .replace("__REPLY_CANDIDATE_COLUMNS__", ",\n         ".join("%s AS %s" % c for c in REPLY_CANDIDATE_COLUMNS))
    .replace("__ISO_CLOCK__", iso("SELECT now FROM clk"))
)

REPLY_CLAIM_SQL = """-- Claim Reply Send: the reply lane's last line of defence, in one statement.
--
-- Decide Reply Send chose this draft moments ago. Everything that makes the send
-- permissible is re-checked HERE, because this is where the draft actually
-- flips -- a bug in Decide can make the lane send less, never more:
--   Section 6   channel = 'email', and the variant really is a reply
--   Workflow 7  the one-time code was used, with outcome approved or edited,
--               and it belongs to THIS draft (migration 017/018)
--   Workflow 5  status = 'approved', and the body unchanged since Decide read it
--   Section 5   neither the lead's domain nor the address being answered is
--               blocklisted -- the one guard a reply never skips
--               and the lead really did reply
--
-- No advisory lock and no ceiling recount, and that is the difference from Claim
-- Send: the cold path's lock exists so two overlapping ticks cannot both read
-- "4 of 5" and both send. A reply has no quota to race over. What it does share
-- is at-most-once: the draft flips to 'sent' and the outreach_log claim row is
-- written BEFORE the SMTP call, so a crash between sending and logging leaves a
-- claim rather than an approved draft that goes out again next tick.
WITH p AS (
  SELECT $1::jsonb AS p
),
d AS (
  UPDATE drafts d
     SET status = 'sent'
    FROM p, leads l, reply_approvals a, inbound_messages i
   WHERE d.id = (p.p->>'draft_id')::bigint
     AND d.channel = 'email'
     AND coalesce(d.variant, '') LIKE 'reply/%'
     AND d.status = 'approved'
     AND coalesce(d.edited_body, d.body) = p.p->>'raw_body'
     AND l.id = d.lead_id
     AND l.status = 'replied'
     AND a.draft_id = d.id
     AND a.code = p.p->>'code'
     AND a.used_at IS NOT NULL
     AND a.outcome IN ('approved', 'edited')
     AND i.message_id = a.inbound_message_id
     AND lower(i.from_addr) = lower(p.p->>'to_addr')
     AND NOT __LEAD_BLOCKED__
     AND NOT __RCPT_BLOCKED__
     AND __SITE_ACTIVE__   -- docs/tenancy.md 6: only the active site claims
  RETURNING d.id, d.lead_id
),
o AS (
  INSERT INTO outreach_log (lead_id, draft_id, channel, sent_at, message_body)
  SELECT d.lead_id, d.id, 'email', (p.p->>'clock')::timestamptz, p.p->>'body'
    FROM d, p
  RETURNING id
)
SELECT (SELECT count(*) FROM d) = 1       AS claimed,
       (SELECT id FROM o)                  AS outreach_id,
       (p.p->>'draft_id')::bigint          AS draft_id,
       (p.p->>'lead_id')::bigint           AS lead_id,
       p.p->>'to_addr'                     AS to_addr,
       p.p->>'subject'                     AS subject,
       p.p->>'body'                        AS body,
       p.p->>'in_reply_to'                 AS in_reply_to,
       p.p->'references'                   AS references,
       p.p->>'clock'                       AS clock
  FROM p;""".replace(
    "__LEAD_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(l.domain)")
).replace(
    "__RCPT_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(split_part(i.from_addr, '@', 2))")
).replace("__SITE_ACTIVE__", SITE_ACTIVE)

FOLLOWUP_DUE_SQL = """-- Find Due Follow-Ups -- Section 9: "if no reply after N days, generate
-- follow-up draft back into the review queue. Maximum M follow-ups, then mark
-- lost." Queue-driven like every stage (Section 7): whatever is due, whenever
-- this runs.
--
-- $1 now_override ('' in the shipped workflow), $2 days, $3 maximum, $4 batch.
--
-- The clock restarts at the later of the last send and the last follow-up
-- drafted, so a follow-up the reviewer rejected does not spawn the next one the
-- same afternoon. A rejected follow-up still uses its slot: the reviewer
-- decided against it, and writing another would ask again.
--
-- A RETIRED follow-up is not one. Its variant is prefixed 'retired/' (the 41
-- unsent AI-composed follow-ups, 2026-10-19), so it matches neither
-- 'follow-up-%' below nor Write Follow-Up's dedupe: it uses no slot and
-- restarts no clock, and the lead gets the template follow-up of that number.
--
-- Since 2026-10-19 the follow-up is a fixed template (Section 9, Workflow 6),
-- so each due row carries what the template and the gate need and nothing
-- else: the first email as sent and its subject (it is quoted, and "Re:"
-- threads on it), the company name and the contact (the greeting), and the
-- gate's inputs -- the address, whether it is verified, the country (its Send
-- clock), the blocklist flags and settings.auto_approve_email. No claims
-- library: a template follow-up says only the approved wording. CROs only: the
-- template speaks to a CRO, so a site or SMO is never due.
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
sends AS (
  SELECT o.lead_id, o.sent_at, o.message_body, o.draft_id
    FROM outreach_log o
   WHERE o.channel = 'email' AND o.message_id IS NOT NULL
),
first_touch AS (
  SELECT DISTINCT ON (s.lead_id) s.lead_id, s.sent_at, s.message_body, d.subject
    FROM sends s
    JOIN drafts d ON d.id = s.draft_id
   WHERE coalesce(d.variant, '') NOT LIKE 'follow-up-%'
   ORDER BY s.lead_id, s.sent_at
),
last_send AS (
  SELECT lead_id, max(sent_at) AS sent_at FROM sends GROUP BY lead_id
),
-- created counts follow-up NUMBERS, not rows: a #1 the operator rejected and
-- had regenerated (2026-10-03, leads 7, 91, 104) is still one slot, the way
-- Write Follow-Up's dedupe already reads it. Counted as rows, the second #1
-- took #2's slot and the lead was marked lost instead of followed up again.
fu AS (
  SELECT d.lead_id,
         count(DISTINCT regexp_replace(d.variant, '[/+].*$', ''))::int  AS created,
         count(*) FILTER (WHERE d.status IN ('pending', 'approved'))::int AS open,
         max(d.created_at)                                              AS last_created
    FROM drafts d
   WHERE d.channel = 'email' AND d.variant LIKE 'follow-up-%'
   GROUP BY d.lead_id
)
SELECT l.id                                                             AS lead_id,
       CASE WHEN coalesce(fu.created, 0) >= $3::int THEN 'mark-lost' ELSE 'draft-follow-up' END AS action,
       coalesce(fu.created, 0) + 1                                      AS next_follow_up,
       ft.subject                                                       AS first_subject,
       ft.message_body                                                  AS first_body,
       __ISO_FIRST__                                                    AS first_sent_at,
       __ISO_LAST__                                                     AS last_sent_at,
       l.country                                                        AS country,
       l.domain                                                         AS domain,
       -- CRO, site or SMO: lead_company_type(), the one definition (migration 019).
       lead_company_type(e.raw_extraction, l.source)          AS company_type,
       auto_approve_email_enabled()                                     AS auto_approve_email,
       l.company_name                                                   AS company_name,
       c.name                                                           AS contact_name,
       c.email                                                          AS email,
       coalesce(c.verified, false)                                      AS verified,
       __LEAD_BLOCKED__                                                 AS lead_domain_blocked,
       __RCPT_BLOCKED__                                                 AS recipient_domain_blocked
  FROM leads l
  JOIN first_touch ft ON ft.lead_id = l.id
  JOIN last_send ls   ON ls.lead_id = l.id
  LEFT JOIN enrichments e ON e.lead_id = l.id
  LEFT JOIN contacts c ON c.lead_id = l.id
  LEFT JOIN fu        ON fu.lead_id = l.id
  CROSS JOIN clk
 WHERE l.status = 'sent'
   AND lead_company_type(e.raw_extraction, l.source) = 'CRO'
   AND greatest(ls.sent_at, coalesce(fu.last_created, ls.sent_at)) <= clk.now - make_interval(days => $2::int)
   AND coalesce(fu.open, 0) = 0
   AND NOT EXISTS (SELECT 1 FROM outreach_log o WHERE o.lead_id = l.id AND (o.replied OR o.outcome = 'bounced'))
   AND NOT EXISTS (SELECT 1 FROM inbound_messages i
                    WHERE i.lead_id = l.id AND i.classification IN ('reply', 'opt-out', 'bounce'))
   AND NOT __LEAD_BLOCKED__
   AND __SITE_ACTIVE__   -- docs/tenancy.md 6: nothing is due on a standby site
 ORDER BY l.id
 LIMIT $4::int;""".replace("__SITE_ACTIVE__", SITE_ACTIVE).replace(
    "__ISO_FIRST__", iso("ft.sent_at")
).replace(
    "__ISO_LAST__", iso("ls.sent_at")
).replace(
    "__LEAD_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(l.domain)")
).replace(
    "__RCPT_BLOCKED__", BLOCKED_DOMAIN.format(d="lower(split_part(c.email, '@', 2))")
)

FOLLOWUP_WRITE_SQL = """-- Write Follow-Up: insert the follow-up draft, or mark the lead lost. Both
-- guarded so a repeated run is a no-op: a lead gets each follow-up NUMBER at
-- most once, and only a lead still at 'sent' moves. A template follow-up's
-- variant is 'follow-up-1/template/A' (+ hold tags); a composed one from
-- 2026-10-02 to 2026-10-19 carries claim codes ('follow-up-1/BEN-DECK.A1'), and
-- one from before that is the bare 'follow-up-1' -- so the number is compared,
-- not the variant.
--
-- The draft is 'pending' -- the reviewer's queue, with hold_reason -- unless
-- the gate approved it: only a payload marked approved_by 'auto' comes out
-- approved, and the table's trigger (migration 020) re-checks that against the
-- live flag, the template variant, the address and the blocklist.
WITH p AS (
  SELECT $1::jsonb AS p
),
ins AS (
  INSERT INTO drafts (lead_id, channel, variant, subject, body, status, approved_by, hold_reason)
  SELECT (p.p->>'lead_id')::bigint, 'email', p.p->'draft'->>'variant', p.p->'draft'->>'subject',
         p.p->'draft'->>'body',
         CASE WHEN p.p->'draft'->>'status' = 'approved' AND p.p->'draft'->>'approved_by' = 'auto'
              THEN 'approved' ELSE 'pending' END,
         CASE WHEN p.p->'draft'->>'status' = 'approved' AND p.p->'draft'->>'approved_by' = 'auto'
              THEN 'auto' END,
         nullif(p.p->'draft'->>'hold_reason', '')
    FROM p
   WHERE p.p->>'action' = 'draft-follow-up'
     AND p.p->'draft'->>'channel' = 'email'
     AND NOT EXISTS (SELECT 1 FROM drafts d
                      WHERE d.lead_id = (p.p->>'lead_id')::bigint
                        AND regexp_replace(coalesce(d.variant, ''), '[/+].*$', '')
                            = regexp_replace(p.p->'draft'->>'variant', '[/+].*$', ''))
     AND EXISTS (SELECT 1 FROM leads l WHERE l.id = (p.p->>'lead_id')::bigint AND l.status = 'sent')
     AND __SITE_ACTIVE__   -- docs/tenancy.md 6 (shared with Follow-Ups - Research Sites, byte for byte)
  RETURNING id, variant, status, approved_by, hold_reason
),
lost AS (
  UPDATE leads l
     SET status = 'lost', updated_at = now()
    FROM p
   WHERE p.p->>'action' = 'mark-lost'
     AND l.id = (p.p->>'lead_id')::bigint
     AND l.status = 'sent'
     AND __SITE_ACTIVE__
  RETURNING l.id
)
SELECT (p.p->>'lead_id')::bigint   AS lead_id,
       p.p->>'action'              AS action,
       (SELECT id FROM ins)        AS draft_id,
       (SELECT variant FROM ins)   AS variant,
       (SELECT status FROM ins)    AS status,
       (SELECT approved_by FROM ins) AS approved_by,
       (SELECT hold_reason FROM ins) AS hold_reason,
       (SELECT count(*) FROM lost)::int AS marked_lost
  FROM p;""".replace("__SITE_ACTIVE__", SITE_ACTIVE)


HEALTH_LOAD_SQL = with_iso("""-- Load Health State: the IMAP checker's Message-IDs against what Mailbox Watch
-- has recorded, plus this check's previous state -- one statement, one snapshot,
-- one clock.
--
-- $1 {inbox: [{message_id, at, from, subject}], sent: [{message_id, at, to}], grace_min,
--     listed, since, block_min}
--    The lists come from Check IMAP (empty when the checker did not answer);
--    `at` is INTERNALDATE, when the message landed in its folder. `listed` is
--    true only when the checker's IMAP check passed, `since` the start of its
--    window. `block_min` is Send's mirror grace plus block_alert_min.
--
-- Since 2026-10-28 (the Sent-mirror gap): a Sent message counts as mirrored
-- only when mailbox_sent has it with seen_in_sent_folder -- Send writes its own
-- row as SMTP accepts, so the row alone proved nothing. MISMATCHED is the other
-- direction: a row the mirror marks seen whose Message-ID the folder no longer
-- holds (only when `listed`, only inside the window with an hour's margin, never
-- the mirror's own fallback ids). BLOCKED is Send's sent-mirror-behind rule --
-- Load Send State's definition, word for word -- aged by block_min.
--
-- A message is MISSED once it has been in its folder longer than grace_min with
-- no row. INBOX counts only from when Mailbox Watch first ran: its Inbox trigger
-- reads new mail only, so older messages were never its to record. Sent is read
-- whole on every activation, so every Sent message is expected -- except the ones
-- the pre-flight already leaves out (no Message-ID, or no usable Date header,
-- which the mirror skips as undated).
--
-- An INBOX message is RECORDED when either table has it: Mailbox Watch writes
-- mail from anyone else to inbound_messages, and the operator's own command
-- mail (APPROVE / REJECT / EDIT with a code) to operator_commands. Read from
-- inbound_messages alone, every command looked missed for the checker's 48
-- hours -- 2026-10-18 16:13 UTC, "still waiting: JSS Medical Research".
WITH p AS (
  SELECT $1::jsonb AS p
),
clk AS (
  SELECT now() AS now, make_interval(mins => (p.p->>'grace_min')::int) AS grace
    FROM p
),
watch AS (
  SELECT least((SELECT min(recorded_at) FROM mailbox_sent WHERE source = 'sent-folder'),
               (SELECT min(processed_at) FROM inbound_messages)) AS started_at
),
inbox AS (
  SELECT DISTINCT ON (x->>'message_id')
         x->>'message_id' AS message_id, (x->>'at')::timestamptz AS at, x->>'from' AS from_addr, x->>'subject' AS subject
    FROM p, jsonb_array_elements(CASE WHEN jsonb_typeof(p.p->'inbox') = 'array' THEN p.p->'inbox' ELSE '[]'::jsonb END) AS x
   ORDER BY x->>'message_id', (x->>'at')::timestamptz
),
sent AS (
  SELECT DISTINCT ON (x->>'message_id')
         x->>'message_id' AS message_id, (x->>'at')::timestamptz AS at, x->>'to' AS to_addr
    FROM p, jsonb_array_elements(CASE WHEN jsonb_typeof(p.p->'sent') = 'array' THEN p.p->'sent' ELSE '[]'::jsonb END) AS x
   ORDER BY x->>'message_id', (x->>'at')::timestamptz
),
missed_inbox AS (
  SELECT i.* FROM inbox i, clk, watch
   WHERE i.at <= clk.now - clk.grace
     AND i.at >= watch.started_at
     AND NOT EXISTS (SELECT 1 FROM inbound_messages m WHERE m.message_id = i.message_id)
     AND NOT EXISTS (SELECT 1 FROM operator_commands c WHERE c.message_id = i.message_id)
),
missed_sent AS (
  SELECT s.* FROM sent s, clk
   WHERE s.at <= clk.now - clk.grace
     AND NOT EXISTS (SELECT 1 FROM mailbox_sent m WHERE m.message_id = s.message_id AND m.seen_in_sent_folder)
),
mismatched_sent AS (
  SELECT m.message_id, m.sent_at FROM mailbox_sent m, p, clk
   WHERE coalesce((p.p->>'listed')::boolean, false)
     AND m.seen_in_sent_folder
     AND m.sent_at >= (p.p->>'since')::timestamptz + interval '1 hour'
     AND m.sent_at <= clk.now - clk.grace
     AND m.message_id NOT LIKE '<no-message-id.%'
     AND NOT EXISTS (SELECT 1 FROM sent s WHERE s.message_id = m.message_id)
),
blocked_sends AS (
  SELECT m.message_id, m.sent_at FROM mailbox_sent m, p, clk
   WHERE m.source = 'workflow' AND NOT m.seen_in_sent_folder
     AND m.sent_at <= clk.now - make_interval(mins => (p.p->>'block_min')::int)
),
h AS (
  SELECT * FROM mailbox_health WHERE check_name = 'imap'
)
SELECT ISO(clk.now) AS now,
       (SELECT value FROM settings WHERE key = 'operator_email') AS operator_email,
       ISO(watch.started_at) AS watch_started_at,
       (SELECT ISO(last_synced_at) FROM mailbox_sync WHERE folder = 'Sent') AS sent_synced_at,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('message_id', message_id, 'at', ISO(at),
                                                     'from', from_addr, 'subject', subject) ORDER BY at), '[]'::jsonb)
          FROM missed_inbox) AS missing_inbox,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('message_id', message_id, 'at', ISO(at),
                                                     'to', to_addr) ORDER BY at), '[]'::jsonb)
          FROM missed_sent) AS missing_sent,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('message_id', message_id, 'sent_at', ISO(sent_at))
                                  ORDER BY sent_at), '[]'::jsonb)
          FROM mismatched_sent) AS mismatched_sent,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('message_id', message_id, 'sent_at', ISO(sent_at))
                                  ORDER BY sent_at), '[]'::jsonb)
          FROM blocked_sends) AS blocked_sends,
       (SELECT ISO(last_synced_at) FROM mailbox_sync WHERE folder = 'Sent-reconcile') AS reconciled_at,
       (SELECT healthy FROM h) AS prev_healthy,
       (SELECT problems FROM h) AS prev_problems,
       (SELECT consecutive_failures FROM h) AS prev_consecutive_failures,
       (SELECT ISO(failing_since) FROM h) AS prev_failing_since,
       (SELECT ISO(last_alerted_at) FROM h) AS prev_last_alerted_at,
       (SELECT alerted_problems FROM h) AS prev_alerted_problems
  FROM clk, watch;""")

HEALTH_RECORD_SQL = with_iso("""-- Record Health: this check into mailbox_health (migration 009). It runs AFTER
-- the alert, so an alert counts as sent only when SMTP accepted it -- one that
-- failed is tried again on the next check. The all-clear too (2026-11-18): until
-- SMTP accepts it the alert's stamp is kept, so the next healthy check sends it
-- again -- clearing it regardless left the operator with only the outage alert.
--
-- $1 the state Assess Health emitted
-- $2 Send Alert's output when an alert was attempted; otherwise Assess Health's
--    own item, which has no `accepted`
WITH p AS (
  SELECT $1::jsonb AS s, $2::jsonb AS r
),
a AS (
  SELECT coalesce(p.r->>'error' IS NULL
                  AND jsonb_typeof(p.r->'accepted') = 'array'
                  AND jsonb_array_length(p.r->'accepted') > 0, false) AS accepted
    FROM p
),
v AS (
  SELECT (p.s->>'healthy')::boolean AS healthy,
         coalesce(p.s->>'alert_kind' = 'problem' AND a.accepted, false) AS alert_sent,
         coalesce(p.s->>'alert_kind' = 'recovered' AND NOT a.accepted, false) AS clear_unsent,
         ARRAY(SELECT jsonb_array_elements_text(
           CASE WHEN jsonb_typeof(p.s->'problems') = 'array' THEN p.s->'problems' ELSE '[]'::jsonb END)) AS problems,
         ARRAY(SELECT jsonb_array_elements_text(
           CASE WHEN jsonb_typeof(p.s->'prev_alerted_problems') = 'array' THEN p.s->'prev_alerted_problems'
                ELSE '[]'::jsonb END)) AS prev_alerted_problems
    FROM p, a
),
up AS (
  INSERT INTO mailbox_health AS h (check_name, healthy, problems, detail, consecutive_failures, failing_since,
                                   last_checked_at, last_ok_at, last_alerted_at, alerted_problems)
  SELECT 'imap', v.healthy, v.problems, p.s->>'detail', (p.s->>'consecutive_failures')::int,
         (p.s->>'failing_since')::timestamptz, now(),
         CASE WHEN v.healthy THEN now() END,
         -- Cleared when healthy and the all-clear went out (the episode is over);
         -- stamped only on an alert SMTP accepted; otherwise carried forward.
         CASE WHEN v.healthy AND NOT v.clear_unsent THEN NULL WHEN v.alert_sent THEN now()
              ELSE (p.s->>'prev_last_alerted_at')::timestamptz END,
         CASE WHEN v.healthy AND NOT v.clear_unsent THEN NULL WHEN v.alert_sent THEN v.problems
              ELSE v.prev_alerted_problems END
    FROM p, v
  ON CONFLICT (check_name) DO UPDATE
     SET healthy              = EXCLUDED.healthy,
         problems             = EXCLUDED.problems,
         detail               = EXCLUDED.detail,
         consecutive_failures = EXCLUDED.consecutive_failures,
         failing_since        = EXCLUDED.failing_since,
         last_checked_at      = EXCLUDED.last_checked_at,
         last_ok_at           = coalesce(EXCLUDED.last_ok_at, h.last_ok_at),
         last_alerted_at      = EXCLUDED.last_alerted_at,
         alerted_problems     = EXCLUDED.alerted_problems
  RETURNING h.healthy, h.problems, h.consecutive_failures, h.failing_since, h.last_alerted_at
)
SELECT up.healthy                AS healthy,
       up.problems               AS problems,
       up.consecutive_failures   AS consecutive_failures,
       ISO(up.failing_since)     AS failing_since,
       ISO(up.last_alerted_at)   AS last_alerted_at,
       p.s->>'alert_kind'        AS alert_kind,
       v.alert_sent              AS alert_sent,
       v.clear_unsent            AS clear_unsent
  FROM up, p, v;""")


# --- W4: the digest's "N leads waiting for the GPU" line (docs/CLOUD_PLAN.md section 5). The backlog query is
# n8n/gpu_gate/gate.py's, the one the GPU nudge uses, so the line and the nudge count the same leads. ---------
sys.path.insert(0, next(d for d in (os.path.join(HERE, "..", "gpu_gate"), os.path.join(os.getcwd(), "..", "gpu_gate"),
                                    os.path.join(os.getcwd(), "n8n", "gpu_gate"))
                        if os.path.isfile(os.path.join(d, "gate.py"))))
import gate as gpu_gate  # noqa: E402
GPU_BACKLOG_COLUMN = ("       -- W4: leads the GPU-gated stages (Enrichment, Scoring) would process (n8n/gpu_gate/gate.py).\n"
                      # indented: final_select_aliases() finds the statement's last line-initial SELECT
                      "       (SELECT row_to_json(b) FROM (\n"
                      + "\n".join("          " + ln for ln in gpu_gate.BACKLOG_SQL.splitlines()) + "\n       ) b)"
                      "                                                       AS gpu_backlog,\n")
# --- end W4 -------------------------------------------------------------------------------------------------

DIGEST_LOAD_SQL = with_iso("""-- Load Digest: everything the operator's daily digest says, in one snapshot
-- (migration 014). Read-only.
--
-- $1 now_override ('' in the shipped workflow), $2 digest_hour, $3 held_cap
--
-- NOT QUITE READ-ONLY SINCE 2026-10-09, and this is the one thing to know about
-- it: when a digest is actually due, every pending EMAIL draft it is about to
-- list gets a one-time approval code (`reply_approval_issue`, migration 018),
-- so the operator can approve, reject or edit a held email by replying to the
-- digest exactly as they do for a drafted reply (Section 9, Workflow 7). The
-- codes are minted here because the email has to carry them, and $2 is read
-- here so that happens ONLY on the tick that sends -- a code whose 48 hours
-- start on a tick that sent nothing would be half spent before anyone saw it.
-- Build Digest re-derives due-ness from the same two inputs, so the two cannot
-- disagree. reply_approval_issue reuses an open code, so a second digest about
-- the same held draft carries the same one, and a failed send re-issues
-- nothing.
--
-- A low-context note and a no-send-clock note get no code: neither can ever be
-- sent (Workflow 5), so approving one would mean nothing. A LinkedIn DM gets
-- none either -- Section 6, a person sends those by hand.
--
-- ONLY A HOLD A PERSON CAN DECIDE GETS A CODE (migration 028, 2026-10-30): the
-- hold's class (hold_reason_class) must be allowlisted in hold_reason_classes
-- (hold_needs_person). A source hold, a missing address, an operator hold and
-- any class never seen before are counted, not coded -- an APPROVE on a source
-- hold would release what the hold exists to stop. At most $3 (held_cap) codes
-- per digest, oldest first; the rest are "+N more" and wait for the next one.
-- On the tick that sends, every open email-hold code whose draft no longer
-- needs a person is withdrawn (reply_approval_withdraw_holds). Each row says
-- whether its class is known, so the digest can flag a new hold type.
--
-- The window starts where the last digest that went out stopped (digest_log),
-- so a day the host was off is folded into the next digest instead of lost;
-- the first digest ever covers the last 24 hours. The day and hour are the
-- operator's (__ZONE__, docker-compose's GENERIC_TIMEZONE).
--   auto_approved  every draft the workflows approved themselves in the window,
--                  with what became of it since
--   sent           every email SMTP accepted in the window, with who approved it
--   held           EVERY pending draft -- the exceptions queue -- with its
--                  hold_reason; `new` marks the ones drafted in the window
WITH clk AS (
  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now
),
win AS (
  SELECT clk.now AS to_ts,
         coalesce((SELECT max(g.covers_to) FROM digest_log g), clk.now - interval '24 hours') AS from_ts,
         (clk.now AT TIME ZONE '__ZONE__')::date AS day,
         extract(hour FROM clk.now AT TIME ZONE '__ZONE__')::int AS hour
    FROM clk
)
SELECT win.day::text                                                     AS digest_day,
       win.hour                                                          AS local_hour,
       ISO(win.from_ts)                                                  AS covers_from,
       ISO(win.to_ts)                                                    AS covers_to,
       EXISTS (SELECT 1 FROM digest_log g WHERE g.digest_day = win.day)  AS already_sent,
       (SELECT value FROM settings WHERE key = 'operator_email')         AS operator_email,
       auto_approve_email_enabled()                                      AS auto_approve_email,
       (SELECT coalesce(json_agg(x ORDER BY x.approved_at, x.draft_id), '[]'::json) FROM (
          SELECT d.id AS draft_id, d.lead_id, l.company_name, l.domain, l.country, d.channel, d.variant, d.status,
                 ISO(d.approved_at) AS approved_at, lead_niche(e.raw_extraction, l.source) AS niche
            FROM drafts d JOIN leads l ON l.id = d.lead_id
            LEFT JOIN enrichments e ON e.lead_id = l.id
           WHERE d.approved_by = 'auto' AND d.approved_at >= win.from_ts AND d.approved_at < win.to_ts) x)
                                                                         AS auto_approved,
       (SELECT coalesce(json_agg(x ORDER BY x.sent_at, x.draft_id), '[]'::json) FROM (
          SELECT o.draft_id, o.lead_id, l.company_name, l.domain, c.email AS to_addr, d.variant, d.approved_by,
                 ISO(o.sent_at) AS sent_at, lead_niche(e.raw_extraction, l.source) AS niche
            FROM outreach_log o
            JOIN leads l ON l.id = o.lead_id
            LEFT JOIN drafts d ON d.id = o.draft_id
            LEFT JOIN contacts c ON c.lead_id = o.lead_id
            LEFT JOIN enrichments e ON e.lead_id = o.lead_id
           WHERE o.channel = 'email' AND o.message_id IS NOT NULL
             AND o.sent_at >= win.from_ts AND o.sent_at < win.to_ts) x)
                                                                         AS sent,
       (SELECT coalesce(json_agg(x ORDER BY x.created_at, x.draft_id), '[]'::json) FROM (
          SELECT h.draft_id, h.lead_id, l.company_name, l.domain, h.channel, h.variant, h.hold_reason,
                 h.hold_class, h.class_known, h.needs_person,
                 ISO(h.created_at) AS created_at, h.created_at >= win.from_ts AS new,
                 lead_niche((SELECT e.raw_extraction FROM enrichments e WHERE e.lead_id = l.id), l.source) AS niche,
                 CASE WHEN h.needs_person
                       AND h.person_rank <= $3::int
                       AND NOT EXISTS (SELECT 1 FROM digest_log g WHERE g.digest_day = win.day)
                       AND win.hour >= $2::int
                      THEN reply_approval_issue('email-hold', h.draft_id, h.lead_id) END AS code
            FROM (SELECT k.*,
                         row_number() OVER (PARTITION BY k.needs_person ORDER BY k.created_at, k.draft_id) AS person_rank
                    FROM (SELECT d.id AS draft_id, d.lead_id, d.channel, d.variant, d.hold_reason, d.created_at,
                                 hold_reason_class(d.hold_reason) AS hold_class,
                                 EXISTS (SELECT 1 FROM hold_reason_classes c
                                          WHERE c.class = hold_reason_class(d.hold_reason)) AS class_known,
                                 (d.channel = 'email'
                                  AND coalesce(d.variant, '') NOT LIKE 'low-context%'
                                  AND coalesce(d.variant, '') NOT LIKE 'no-send-clock%'
                                  AND hold_needs_person(d.hold_reason)
                                  AND lead_held_source(d.lead_id) IS NULL) AS needs_person
                            FROM drafts d
                           WHERE d.status = 'pending') k) h
            JOIN leads l ON l.id = h.lead_id) x)
                                                                         AS held,
       -- Migration 028: on the tick that sends, the codes nobody should be asked
       -- about go (an Overture source hold, a no-address draft, ...).
       CASE WHEN NOT EXISTS (SELECT 1 FROM digest_log g WHERE g.digest_day = win.day)
             AND win.hour >= $2::int
            THEN reply_approval_withdraw_holds() ELSE 0 END             AS codes_withdrawn,
__GPU_BACKLOG__       $3::int                                                           AS held_cap,
       -- Every template email sent so far, by niche and A/B arm (migration 025;
       -- the arm is in the variant: template/<A|B>/... or follow-up-N/template/<A|B>):
       -- what the operator reads the A/B test off.
       (SELECT coalesce(json_agg(x ORDER BY x.niche, x.arm), '[]'::json) FROM (
          SELECT coalesce(lead_niche(e.raw_extraction, l.source), 'none')            AS niche,
                 substring(d.variant from '(?:^|/)template/([AB])')                AS arm,
                 count(*) FILTER (WHERE d.variant NOT LIKE 'follow-up-%')::int      AS first_touches,
                 count(*) FILTER (WHERE d.variant LIKE 'follow-up-%')::int          AS follow_ups,
                 count(DISTINCT o.lead_id) FILTER (WHERE o.replied)::int            AS replied_leads,
                 count(*) FILTER (WHERE o.outcome = 'bounced')::int                 AS bounced
            FROM outreach_log o
            JOIN drafts d ON d.id = o.draft_id
            JOIN leads l ON l.id = o.lead_id
            LEFT JOIN enrichments e ON e.lead_id = l.id
           WHERE o.channel = 'email' AND o.message_id IS NOT NULL
             AND d.variant ~ '(^|/)template/[AB]'
           GROUP BY 1, 2) x)
                                                                         AS niche_totals
  FROM win
 -- W3, docs/tenancy.md 6: no row at all unless this site is active, so a standby site issues and
 -- withdraws no code and Build Digest has no address to send to (it sends nothing).
 WHERE __SITE_ACTIVE__;""".replace("__ZONE__", SENDER_ZONE).replace("__SITE_ACTIVE__", SITE_ACTIVE).replace("__GPU_BACKLOG__", GPU_BACKLOG_COLUMN))  # W3 site lock + W4 backlog

DIGEST_RECORD_SQL = """-- Record Digest: the digest is recorded only once SMTP accepted it, so one that
-- failed goes out on the next tick. One row per operator day; a repeat is a no-op.
--
-- $1 Build Digest's `record`; $2 Send Digest's output (nodemailer's info, or
--    {error} -- the node continues on error)
WITH p AS (
  SELECT $1::jsonb AS d, $2::jsonb AS r
),
ins AS (
  INSERT INTO digest_log (digest_day, covers_from, covers_to, summary)
  SELECT (p.d->>'digest_day')::date, (p.d->>'covers_from')::timestamptz, (p.d->>'covers_to')::timestamptz,
         p.d->'summary'
    FROM p
   WHERE p.r->>'error' IS NULL
     AND jsonb_typeof(p.r->'accepted') = 'array'
     AND jsonb_array_length(p.r->'accepted') > 0
  ON CONFLICT (digest_day) DO NOTHING
  RETURNING digest_day
),
-- The codes this digest carried: the digest IS how the operator was told about
-- them, so they are stamped exactly as a reply-review email or a reminder
-- stamps its own (Workflow 7). Without this the reminder lane would read them
-- as never mentioned and nudge about every held draft half an hour later.
told AS (
  UPDATE reply_approvals a
     SET reminded_at = now()
    FROM p
   WHERE a.code IN (SELECT jsonb_array_elements_text(p.d->'coded'))
     AND a.used_at IS NULL
     AND p.r->>'error' IS NULL
     AND jsonb_typeof(p.r->'accepted') = 'array'
     AND jsonb_array_length(p.r->'accepted') > 0
  RETURNING a.code
),
-- Migration 028: a hold class this digest flagged as never seen before is seen
-- now -- recorded only once the operator was actually told, and never
-- allowlisted here (the column's default, false: a new hold type is silent
-- until a person allowlists it).
seen AS (
  INSERT INTO hold_reason_classes (class, note)
  SELECT c, 'first flagged by the Daily Digest of ' || (p.d->>'digest_day')
    FROM p, jsonb_array_elements_text(coalesce(p.d->'new_classes', '[]'::jsonb)) AS c
   WHERE p.r->>'error' IS NULL
     AND jsonb_typeof(p.r->'accepted') = 'array'
     AND jsonb_array_length(p.r->'accepted') > 0
  ON CONFLICT (class) DO NOTHING
  RETURNING class
)
SELECT p.d->>'digest_day'             AS digest_day,
       (SELECT count(*) FROM ins)::int AS recorded,
       (SELECT count(*) FROM told)::int AS codes_told,
       (SELECT count(*) FROM seen)::int AS classes_seen,
       p.r->>'error'                  AS error
  FROM p;"""


# ---------------------------------------------------------------------------
# SQL guards
# ---------------------------------------------------------------------------

def final_select_aliases(sql):
    """Output column names of the statement's final SELECT (depth-0 `AS name`)."""
    start = sql.rfind("\nSELECT ")
    assert start != -1, "no final SELECT found"
    body = sql[start:]
    names, depth, i = [], 0, 0
    while i < len(body):
        ch = body[i]
        if ch == "'":
            j = body.index("'", i + 1)
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            m = re.match(r"\bAS\s+(\w+)", body[i:])
            if m and (i == 0 or not (body[i - 1].isalnum() or body[i - 1] == "_")):
                names.append(m.group(1))
                i += m.end()
                continue
        i += 1
    return names


# Section 6, the one rule that does not change regardless of tooling.
for _name, _sql, _needle in [
    ("Load Send State", LOAD_STATE_SQL, "d.channel = 'email'"),
    ("Claim Send", CLAIM_SQL, "d.channel = 'email'"),
]:
    assert _needle in _sql, (
        "%s no longer filters on %s. Section 6: 'LinkedIn sending is manual. Always. No "
        "exceptions.' -- the send path must never be able to see a LinkedIn draft." % (_name, _needle))
assert "d.status = 'approved'" in LOAD_STATE_SQL and "d.status = 'approved'" in CLAIM_SQL, (
    "the send path no longer requires status='approved'. Workflow 5's human gate is the "
    "whole point of the review queue.")
assert "< (p.p->>'ceiling')::int" in CLAIM_SQL, (
    "Claim Send no longer re-counts the Section 5 ceiling under its lock.")
assert CLAIM_SQL.index("pg_advisory_xact_lock") < CLAIM_SQL.index("WITH p AS"), (
    "the advisory lock must be a separate statement BEFORE the claim, or the claim's "
    "snapshot predates the lock and two ticks can both count 4 of 5.")

_insert_cols = [c.strip() for c in re.search(r"INSERT INTO outreach_log \(([^)]+)\)", CLAIM_SQL).group(1).split(",")]
_unknown = [c for c in _insert_cols if c not in OUTREACH_COLUMNS]
assert not _unknown, (
    "the outreach_log INSERT writes %r, which Section 8 of %s does not define. Update the "
    "doc first." % (_unknown, MASTER_REF))
_updated = re.findall(r"UPDATE outreach_log o\s+SET (.*?)\n\s+(?:FROM|WHERE)", CONFIRM_SQL + RECORD_INBOUND_SQL, re.S)
for _block in _updated:
    for _col in re.findall(r"(?:^|,)\s*(\w+)\s*=", _block, re.M):
        assert _col in OUTREACH_COLUMNS, (
            "an UPDATE sets outreach_log.%s, which Section 8 does not define." % _col)
_insert_cols = [c.strip() for c in re.search(r"INSERT INTO drafts \(([^)]+)\)", FOLLOWUP_WRITE_SQL).group(1).split(",")]
_unknown = [c for c in _insert_cols if c not in DRAFTS_COLUMNS]
assert not _unknown, (
    "the follow-up INSERT writes drafts.%r, which Section 8 does not define." % _unknown)
# Section 9, Workflows 4 and 6 since 2026-10-19: the templates speak to a CRO,
# and say only the approved wording.
assert "AND lead_company_type(e.raw_extraction, l.source) = 'CRO'" in FOLLOWUP_DUE_SQL, (
    "Find Due Follow-Ups no longer skips sites and SMOs -- the follow-up template is for CROs (Section 9, "
    "Workflow 6)")
if MARKET == "b2b":
    # W7: a b2b tenant follows up its b2b accounts (niche 'accounts', migration 052), nothing else.
    assert FOLLOWUP_DUE_SQL.count("AND lead_company_type(e.raw_extraction, l.source) = 'CRO'") == 1
    FOLLOWUP_DUE_SQL = FOLLOWUP_DUE_SQL.replace("AND lead_company_type(e.raw_extraction, l.source) = 'CRO'",
                                                FOLLOWUP_DUE_FILTER)
assert FOLLOWUP_DUE_FILTER in FOLLOWUP_DUE_SQL, "Find Due Follow-Ups does not filter to this market's leads"
assert "claims_library" not in FOLLOWUP_DUE_SQL + FOLLOWUP_WRITE_SQL, (
    "Follow-Ups reads the claims library again. Since 2026-10-19 a follow-up says only the approved template.")

_ALL_SQL = [LOAD_STATE_SQL, CLAIM_SQL, CHECK_BRAKE_SQL, RECORD_BRAKE_ALERT_SQL, CONFIRM_SQL, REVERT_SQL,
            MIRROR_SQL, RECORD_INBOUND_SQL,
            FOLLOWUP_DUE_SQL, FOLLOWUP_WRITE_SQL, COMMAND_CONTEXT_SQL, COMMAND_APPLY_SQL, REPLY_QUEUE_SQL,
            REPLY_WRITE_SQL, REMINDER_DUE_SQL, REMINDER_STAMP_SQL, REPLY_SEND_STATE_SQL, REPLY_CLAIM_SQL]
for _sql in _ALL_SQL:
    for _status in re.findall(r"UPDATE leads l\s+SET status = '(\w+)'", _sql):
        assert _status in LEAD_STATUSES, (
            "Workflow 6 writes leads.status = %r, which is not in Section 8's LOCKED status "
            "list %r." % (_status, LEAD_STATUSES))


# ---------------------------------------------------------------------------
# Wiring guards -- every field a node reads must be produced upstream
# ---------------------------------------------------------------------------

def _reads(src, var):
    return set(re.findall(r"\b%s\.(\w+)" % re.escape(var), src))


def _sql_payload_reads(sql, prefix="p.p"):
    fields = set(re.findall(re.escape(prefix) + r"->>?'(\w+)'", sql))
    fields.discard("draft")
    return fields


def _js_emits(src, field):
    return re.search(r"\b%s:" % re.escape(field), src) is not None


def _assert_wired(consumer, fields, produced, producer):
    missing = sorted(f for f in fields if f not in produced)
    assert not missing, (
        "%s reads %r, but %s does not produce %s. n8n resolves a missing field to an empty "
        "value without erroring -- this is Workflow 4's silent-prompt bug again."
        % (consumer, sorted(fields), producer, missing))


def _assert_js_emits(consumer, fields, js_src, producer):
    missing = sorted(f for f in fields if not _js_emits(js_src, f))
    assert not missing, (
        "%s reads %r, but %s never emits %s -- it would arrive empty, silently."
        % (consumer, sorted(fields), producer, missing))


_decide = js("code_decide.js")
_assert_wired("Decide Send (state.*)", _reads(_decide, "state"), final_select_aliases(LOAD_STATE_SQL), "Load Send State")
_assert_wired("Decide Send (candidate c.*)", _reads(_decide, "c"), [a for _, a in CANDIDATE_COLUMNS], "the candidate query")
_assert_js_emits("Claim Send", _sql_payload_reads(CLAIM_SQL), _decide, "code_decide.js's payload")
# The safety brake (Section 9, migration 021): what Decide reads off each pause
# is what Load Send State builds; what the alert nodes read is what brakeAlert
# emits; the brake sits before Load Send State and on the claim itself.
_pauses_obj = re.search(r"json_build_object\(('id', sp\.id.*?)\)\s*ORDER BY sp\.id", LOAD_STATE_SQL, re.S)
assert _pauses_obj, "Load Send State no longer builds the open pauses (send_pauses) for Decide Send"
_assert_wired("Decide Send (pause p.*)", _reads(_decide, "p"), set(re.findall(r"'(\w+)',", _pauses_obj.group(1))),
              "Load Send State's pauses")
_assert_js_emits("Brake Alert? / Send Brake Alert / Record Brake Alert", {"notify", "to", "subject", "text",
                                                                          "pause_ids"}, _decide, "code_decide.js")
assert "AND NOT EXISTS (SELECT 1 FROM send_pauses sp WHERE sp.cleared_at IS NULL)" in CLAIM_SQL, (
    "Claim Send no longer refuses while the safety brake is on (Section 9, Workflow 6) -- the claim is the last "
    "line of defence")
assert "send_brake_stats(clk.now, $2::int)" in CHECK_BRAKE_SQL and "> $3::numeric * v.sends" in CHECK_BRAKE_SQL, (
    "Check Brake no longer trips on the Section 9 window and share (strictly over)")
SEND_EMAIL_READS = {"to_addr", "subject", "body"}
_assert_wired("Send Email", SEND_EMAIL_READS, final_select_aliases(CLAIM_SQL), "Claim Send")
_check = js("code_check_smtp.js")
_assert_wired("Check SMTP Result (claim.*)", _reads(_check, "claim"), final_select_aliases(CLAIM_SQL), "Claim Send")
_assert_js_emits("Confirm Send", _sql_payload_reads(CONFIRM_SQL), _check, "code_check_smtp.js")
_assert_js_emits("Revert Claim", _sql_payload_reads(REVERT_SQL), _check, "code_check_smtp.js")
_mirror = js("code_mirror_sent.js")
_assert_wired("Normalise Sent (settings.*)", _reads(_mirror, "settings"), final_select_aliases(LOAD_SETTINGS_SQL),
              "Load Settings")
_assert_js_emits("Mirror Sent", _sql_payload_reads(MIRROR_SQL) | set(re.findall(r"x->>?'(\w+)'", MIRROR_SQL)),
                 _mirror, "code_mirror_sent.js")
_classify = js("code_classify_reply.js")
_assert_js_emits("Record Inbound", _sql_payload_reads(RECORD_INBOUND_SQL), _classify, "code_classify_reply.js")
# Migration 022 (operator decision 2026-10-24): only a permanent bounce counts
# toward the brake, and a permanent one unverifies the contact. Record Inbound is
# what carries the classifier's kind onto the bounce row (which fires the
# contact trigger) and onto the send (which the brake counts by) -- drop either
# and every bounce silently counts, or no contact is ever unverified.
assert re.search(r"thread_ids, spam_complaint, bounce_kind\)", RECORD_INBOUND_SQL) and \
    "THEN p.p->>'bounce_kind' END" in RECORD_INBOUND_SQL, (
    "Record Inbound no longer stores the bounce kind on inbound_messages (migration 022) -- no permanent bounce would "
    "unverify its contact")
assert re.search(r"bounce_kind = CASE WHEN i\.classification <> 'bounce' THEN o\.bounce_kind\s+"
                 r"WHEN o\.bounce_kind = 'permanent' THEN 'permanent'\s+ELSE i\.bounce_kind END", RECORD_INBOUND_SQL), (
    "Record Inbound no longer writes the bounce kind onto the send, permanent sticking (migration 022) -- the brake "
    "would count delay warnings again, or a delay would downgrade a permanent bounce")
_detect_signal = js("code_detect_signal.js")
_assert_wired("Detect Positive Signal (r.*)", _reads(_detect_signal, "r"), final_select_aliases(RECORD_INBOUND_SQL),
              "Record Inbound")
DETECT_SIGNAL_EMITS = {"signal", "signal_keyword"}
_assert_js_emits("Build Notification", DETECT_SIGNAL_EMITS, _detect_signal, "code_detect_signal.js")
_notify = js("code_notify.js")
_assert_wired("Build Notification (r.*)", _reads(_notify, "r"),
              set(final_select_aliases(RECORD_INBOUND_SQL)) | DETECT_SIGNAL_EMITS,
              "Record Inbound -> Detect Positive Signal")
NOTIFY_EMAIL_READS = {"notify_to", "subject", "text"}
_assert_js_emits("Notify Operator", NOTIFY_EMAIL_READS, _notify, "code_notify.js")
_followup = js("code_followup.js")
_assert_wired("Build Follow-Up (r.*)", _reads(_followup, "r"), final_select_aliases(FOLLOWUP_DUE_SQL), "Find Due Follow-Ups")
# Since 2026-10-19: Find Due Follow-Ups -> Build Follow-Up -> Write Follow-Up,
# nothing in between. Every field Write Follow-Up reads off the payload and its
# draft -- the decision fields included -- is set by Build Follow-Up.
_fu_write_reads = _sql_payload_reads(FOLLOWUP_WRITE_SQL) | set(re.findall(r"p\.p->'draft'->>?'(\w+)'", FOLLOWUP_WRITE_SQL))
_assert_js_emits("Write Follow-Up", _fu_write_reads | {"payload", "draft"}, _followup, "code_followup.js")
# What the shared template functions read off their arguments must be what
# Build Follow-Up passes them.
for _fn, _arg, _called in (("renderFollowUp", "f", "renderFollowUp"), ("gate", "ctx", "gate"),
                           ("holdTags", "ctx", "gate")):
    _body = re.search(r"^function %s\((\w+)[^)]*\) \{\n(.*?)^\}" % _fn, TEMPLATE_RULES_JS, re.M | re.S)
    assert _body and _body.group(1) == _arg, "drafting's code_template.js no longer defines %s(%s, ...)" % (_fn, _arg)
    _call = re.search(r"%s\(\{(.*?)\}" % _called, _followup, re.S)
    assert _call, "code_followup.js no longer calls %s({...})" % _fn
    for _f in sorted(set(re.findall(r"\b%s\.(\w+)" % _arg, _body.group(2)))):
        assert re.search(r"^\s*%s:" % _f, _call.group(1), re.M), (
            "%s reads %s.%s, but Build Follow-Up never passes %s -- it would be undefined at runtime, with no "
            "error" % (_fn, _arg, _f, _f))

# IMAP Health crosses two process boundaries before it reaches n8n -- the
# pre-flight writes a JSON file, the checker serves it -- and both are guarded
# the same way as a node boundary.
_health = js("code_health.js")
_server = js("imap_health_server.py")
_preflight = js("imap_preflight.py")
HEALTH_CONFIG_FIELDS = {"checker_url", "grace_min", "confirm_after", "remind_hours", "block_alert_min", "block_min"}
_assert_wired("Assess Health (db.*)", _reads(_health, "db"), final_select_aliases(HEALTH_LOAD_SQL), "Load Health State")
_assert_wired("Assess Health (cfg.*)", _reads(_health, "cfg"), HEALTH_CONFIG_FIELDS, "Config")
_assert_wired("Assess Health (check.*)", _reads(_health, "check") - {"error"},
              set(re.findall(r'"(\w+)":', _server)), "imap_health_server.py's answer")
_assert_wired("Load Health State (x->>'...')", set(re.findall(r"x->>'(\w+)'", HEALTH_LOAD_SQL)),
              set(re.findall(r'"(\w+)":', _preflight)), "imap_preflight.py --ids-json")
_assert_js_emits("Record Health", _sql_payload_reads(HEALTH_RECORD_SQL, prefix="p.s"), _health, "code_health.js")
# Every table Mailbox Watch records INBOX mail in must count as recorded, or
# IMAP Health alerts on mail that was handled (operator commands, 2026-10-18).
_missed_inbox = re.search(r"missed_inbox AS \((.*?)\n\),", HEALTH_LOAD_SQL, re.S)
for _table in ("inbound_messages", "operator_commands"):
    assert _missed_inbox and re.search(
        r"AND NOT EXISTS \(SELECT 1 FROM %s \w+ WHERE \w+\.message_id = i\.message_id\)" % _table,
        _missed_inbox.group(1)), (
        "Load Health State no longer counts an INBOX message recorded in %s as recorded -- Mailbox Watch writes "
        "INBOX mail to inbound_messages and operator commands to operator_commands, so IMAP Health would alert "
        "on mail that was handled (Section 9, Workflow 6)" % _table)
HEALTH_EMAIL_READS = {"notify", "notify_to", "subject", "text"}
_assert_js_emits("Alert? / Send Alert", HEALTH_EMAIL_READS, _health, "code_health.js")

# Daily Digest: Load Digest -> Build Digest -> [Send Digest?] -> Send Digest ->
# Record Digest.
_digest = js("code_digest.js")
_assert_wired("Build Digest (row.*)", _reads(_digest, "row"), final_select_aliases(DIGEST_LOAD_SQL), "Load Digest")
_assert_wired("Build Digest (cfg.*)", _reads(_digest, "cfg"), {"digest_hour", "now_override"}, "Config")
DIGEST_EMAIL_READS = {"send", "notify_to", "subject", "text", "record"}
_assert_js_emits("Send Digest? / Send Digest / Record Digest", DIGEST_EMAIL_READS, _digest, "code_digest.js")
_assert_js_emits("Record Digest ($1)", set(re.findall(r"p\.d->>?'(\w+)'", DIGEST_RECORD_SQL)), _digest,
                 "code_digest.js's record")
assert "AT TIME ZONE '%s'" % SENDER_ZONE in DIGEST_LOAD_SQL, (
    "the digest's day is not the operator's (%s) -- it would go out at the wrong hour" % SENDER_ZONE)
_insert_cols = [c.strip() for c in re.search(r"INSERT INTO digest_log \(([^)]+)\)", DIGEST_RECORD_SQL).group(1).split(",")]
_unknown = [c for c in _insert_cols if c not in load_columns(DOC, "digest_log", must="digest_day")]
assert not _unknown, "Record Digest writes digest_log.%r, which Section 8 does not define." % _unknown

# Workflow 7, the operator-command fork inside Mailbox Watch: Classify Inbound
# -> Load Command Context -> Decide Command -> [Command Shaped?] -> Apply
# Operator Command -> Build Command Ack -> [Tell Operator?] -> Send Command Ack,
# with the not-the-operator branch falling through to Record Inbound.
_command = js("code_operator_command.js")
_command_ack = js("code_command_ack.js")
_assert_js_emits("Load Command Context ($1.msg / $1.cmd)", {"payload", "command"}, _classify,
                 "code_classify_reply.js's node body")
assert "p.p->'msg'" in COMMAND_CONTEXT_SQL and "p.p->'cmd'" in COMMAND_CONTEXT_SQL, (
    "Load Command Context no longer reads both halves of Classify Inbound's output")
_assert_wired("Decide Command (ctx.*)", _reads(_command, "ctx"), final_select_aliases(COMMAND_CONTEXT_SQL),
              "Load Command Context")
_assert_js_emits("Apply Operator Command ($1)", _sql_payload_reads(COMMAND_APPLY_SQL), _command,
                 "code_operator_command.js's decision")
_assert_js_emits("Command Shaped? ($json.record) / Operator Mail? ($json.handled)", {"record", "handled"},
                 _command, "code_operator_command.js")
_assert_wired("Build Command Ack (r.*)", _reads(_command_ack, "r"), final_select_aliases(COMMAND_APPLY_SQL),
              "Apply Operator Command")
_assert_js_emits("Tell Operator? / Send Command Ack", NOTIFY_EMAIL_READS | {"notify"}, _command_ack,
                 "code_command_ack.js")
# Record Inbound is fed by TWO upstreams -- Decide Command's not-a-command
# branch and Apply Operator Command's not-the-operator branch -- and reads
# $json.payload from both, so both must carry it.
assert "p.p->'payload'" in COMMAND_APPLY_SQL and "AS payload" in COMMAND_APPLY_SQL, (
    "Apply Operator Command no longer hands the message payload back, so a command-shaped message "
    "that did NOT come from the operator could not fall through to Record Inbound -- a prospect's "
    "reply would be silently dropped")
# The whole point of the fork: the operator's own address is runtime data, so
# the sender comparison must happen in SQL and nowhere else.
assert "settings WHERE key = 'operator_email'" in COMMAND_APPLY_SQL, (
    "Apply Operator Command no longer re-derives the operator address from `settings` -- it would be "
    "trusting the item it was handed for the one check that grants authority")
assert "reply_approval_usable" in COMMAND_APPLY_SQL, (
    "Apply Operator Command no longer re-checks the code through migration 017's "
    "reply_approval_usable() -- a reused or expired code could act")
assert "from_operator" in RECORD_INBOUND_SQL, (
    "Record Inbound no longer refuses to match a message from the operator's own address to a lead. "
    "The operator answers the review email inside the prospect's thread, so a one-word 'no' would "
    "blocklist that prospect permanently (Section 9, Workflow 7)")

# Workflow 7, the Reply Assistant: Find Replies To Answer -> Build Reply ->
# Claude Reply -> Assemble Reply -> [Drop Failed Generations] -> Write Reply
# Draft & Issue Code -> Build Review Email -> [Review Email?] -> Send Review
# Email -> Record Review Sent; and the reminder lane beside it.
_reply = js("code_reply.js")
_reply_asm = js("code_reply_assemble.js")
_reply_review = js("code_reply_review.js")
_reply_remind = js("code_reply_remind.js")
_assert_wired("Build Reply (r.*)", _reads(_reply, "r"), final_select_aliases(REPLY_QUEUE_SQL),
              "Find Replies To Answer")
_assert_js_emits("Claude Reply ($json.request)", {"request"}, _reply, "code_reply.js")
_assert_js_emits("Assemble Reply (src.*)", _reads(_reply_asm, "src"), _reply, "code_reply.js")
_assert_js_emits("Drop Failed Generations ($json.write)", {"write"}, _reply_asm, "code_reply_assemble.js")
_reply_write_reads = (_sql_payload_reads(REPLY_WRITE_SQL)
                      | set(re.findall(r"p\.p->'draft'->>?'(\w+)'", REPLY_WRITE_SQL)))
_assert_js_emits("Write Reply Draft & Issue Code ($1)", _reply_write_reads | {"payload", "draft", "review"},
                 _reply_asm, "code_reply_assemble.js")
_assert_wired("Build Review Email (r.*)", _reads(_reply_review, "r"), final_select_aliases(REPLY_WRITE_SQL),
              "Write Reply Draft & Issue Code")
_assert_js_emits("Review Email? / Send Review Email / Record Review Sent",
                 NOTIFY_EMAIL_READS | {"notify", "record"}, _reply_review, "code_reply_review.js")
_assert_wired("Build Reminder (r.*)", _reads(_reply_remind, "r"), final_select_aliases(REMINDER_DUE_SQL),
              "Find Due Reminders")
_assert_js_emits("Remind? / Send Reminder", NOTIFY_EMAIL_READS | {"notify", "record"}, _reply_remind,
                 "code_reply_remind.js")
_assert_js_emits("Record Reminder ($1)", set(re.findall(r"p\.d->>?'(\w+)'", REMINDER_STAMP_SQL)),
                 _reply_remind, "code_reply_remind.js's record")
# A reply is drafted PENDING and gets its code from migration 018's one
# definition; writing either by hand here is how the 48-hour window or the
# one-open-code index would be got wrong.
assert "'pending'" in REPLY_WRITE_SQL and "reply_approval_issue(" in REPLY_WRITE_SQL, (
    "Write Reply Draft must insert the draft as 'pending' and take its code from "
    "reply_approval_issue() (migration 018)")
assert "INSERT INTO reply_approvals" not in REPLY_WRITE_SQL + DIGEST_LOAD_SQL, (
    "a workflow is inserting into reply_approvals directly instead of through reply_approval_issue() "
    "-- that function is the only thing that knows to reuse an open code and reap a dead one "
    "(migration 018)")
assert "reply_approval_issue('email-hold'" in DIGEST_LOAD_SQL, (
    "the Daily Digest no longer issues a code for the email drafts it lists as held (Section 9, "
    "Workflow 7) -- the operator could not approve one by replying to the digest")
# Migration 028 (2026-10-30): a code only for a hold a person can decide, at most
# held_cap of them, and the rest withdrawn -- or the operator is flooded again.
_issue_case = re.search(r"CASE WHEN (.*?)THEN reply_approval_issue\('email-hold'", DIGEST_LOAD_SQL, re.S)
assert _issue_case and "h.needs_person" in _issue_case.group(1) and "$3::int" in _issue_case.group(1), (
    "Load Digest issues an email-hold code without requiring hold_needs_person and the held_cap -- every "
    "held email would get a code again (the 2026-10-30 flood, migration 028)")
assert "hold_needs_person(d.hold_reason)" in DIGEST_LOAD_SQL and "reply_approval_withdraw_holds()" in DIGEST_LOAD_SQL, (
    "Load Digest no longer decides needs_person by migration 028's allowlist, or no longer withdraws the "
    "codes nobody should be asked about")
# Migration 031 (2026-10-30): a held source is approvable by nobody and sent by nothing.
assert "AND lead_held_source(d.lead_id) IS NULL" in LOAD_STATE_SQL, (
    "Load Send State lists drafts from a held source again -- one could stop its lane (migration 031)")
assert re.search(r"AND lead_held_source\(d\.lead_id\) IS NULL\s+RETURNING d\.id, d\.lead_id", CLAIM_SQL), (
    "Claim Send no longer refuses a draft from a held source -- the last check before SMTP (migration 031)")
assert "AND (j.held_source IS NULL OR j.outcome = 'rejected')" in COMMAND_APPLY_SQL and \
    "ok.held_refusal" in COMMAND_APPLY_SQL, (
    "Apply Operator Command lets APPROVE / EDIT act on a draft from a held source, or no longer says why "
    "(migration 031)")
assert "AND lead_held_source(d.lead_id) IS NULL) AS needs_person" in DIGEST_LOAD_SQL, (
    "the Daily Digest lists a held-source draft as needing a person (migration 031)")
assert re.search(r"WHERE a\.kind = 'reply'\s+AND a\.used_at IS NULL", REMINDER_DUE_SQL), (
    "Find Due Reminders reminds about something other than a prospect reply -- a held cold email is the "
    "Daily Digest's alone since 2026-10-30 (migration 028)")
assert "INSERT INTO hold_reason_classes" in DIGEST_RECORD_SQL and "needs_person" not in DIGEST_RECORD_SQL, (
    "Record Digest must record a newly flagged hold class as seen, and must never allowlist it")

# Workflow 7, Send Reply: a separate lane, so the cold path is untouched. The
# two must never be able to see each other's drafts.
_reply_decide = js("code_reply_decide.js")
_assert_wired("Decide Reply Send (state.*)", _reads(_reply_decide, "state"),
              final_select_aliases(REPLY_SEND_STATE_SQL), "Load Reply Send State")
_assert_wired("Decide Reply Send (candidate c.*)", _reads(_reply_decide, "c"),
              [a for _, a in REPLY_CANDIDATE_COLUMNS], "the reply candidate query")
_assert_js_emits("Claim Reply Send", _sql_payload_reads(REPLY_CLAIM_SQL), _reply_decide,
                 "code_reply_decide.js's payload")
REPLY_SEND_READS = {"to_addr", "subject", "body", "in_reply_to", "references"}
_assert_wired("Send Reply", REPLY_SEND_READS, final_select_aliases(REPLY_CLAIM_SQL), "Claim Reply Send")
_assert_wired("Check SMTP Result (claim.*)", _reads(_check, "claim"), final_select_aliases(REPLY_CLAIM_SQL),
              "Claim Reply Send")
assert "NOT LIKE 'reply/%'" in LOAD_STATE_SQL and "NOT LIKE 'reply/%'" in CLAIM_SQL, (
    "the cold send path no longer excludes reply drafts. A reply answers the address that WROTE, not "
    "contacts.email, and it skips the ceiling and business hours -- the two lanes must not be able to "
    "see one draft (Section 9, Workflow 7)")
assert "LIKE 'reply/%'" in REPLY_SEND_STATE_SQL and "LIKE 'reply/%'" in REPLY_CLAIM_SQL, (
    "the reply lane no longer restricts itself to reply drafts")
for _sql in (REPLY_SEND_STATE_SQL, REPLY_CLAIM_SQL):
    assert "blocklist" in _sql, (
        "a reply skips the warm-up ceiling and business hours; it never skips the blocklist "
        "(Section 9, Workflow 7)")
assert "warmup" not in _reply_decide and "WARMUP" not in _reply_decide, (
    "code_reply_decide.js has grown a warm-up ceiling. Section 9, Workflow 7: a reply skips it.")

_found = re.findall(r"^\s*'([a-z-]+)':", _js_block(_health, "PROBLEMS", "code_health.js"), re.M)
assert _found == HEALTH_PROBLEMS, (
    "the IMAP health problem codes drifted between Section 8 (mailbox_health.problems) and code_health.js:\n"
    "  doc: %r\n  js:  %r" % (HEALTH_PROBLEMS, _found))
_insert_cols = [c.strip() for c in re.search(r"INSERT INTO mailbox_health AS h \(([^)]+)\)", HEALTH_RECORD_SQL)
                .group(1).replace("\n", " ").split(",")]
_unknown = [c for c in _insert_cols if c not in HEALTH_COLUMNS]
assert not _unknown, "Record Health writes mailbox_health.%r, which Section 8 does not define." % _unknown


# ---------------------------------------------------------------------------
# Code nodes with their build constants baked in
# ---------------------------------------------------------------------------

def bake(name, **subs):
    return bake_src(js(name), name, **subs)


def bake_src(src, name, **subs):
    for key, val in subs.items():
        token = "__%s__" % key
        assert token in src, "%s has no %s placeholder" % (name, token)
        src = src.replace(token, json.dumps(val, ensure_ascii=False))
    left = re.findall(r"__[A-Z_]+__", src)
    assert not left, "%s still has unsubstituted placeholders %r" % (name, left)
    return src


def above_node_body(name):
    """A Code-node file's library half -- everything above its 'Node body'
    marker -- for embedding in another node, the way the follow-ups embed
    drafting's rules. The marker is what keeps the two halves honest: nothing
    that reads n8n data can sit above it."""
    src = js(name)
    at = src.find("// Node body")
    assert at != -1, "%s has no '// Node body' marker, so its library half cannot be embedded" % name
    lib = src[:at]
    assert "$(" not in lib and "$input" not in lib, (
        "%s reads n8n data above its 'Node body' marker -- node-body code has moved above it" % name)
    return lib


# The Anthropic credential the Reply Assistant uses (Section 3). Since
# 2026-10-19 nothing else in Workflow 6 calls a model: a follow-up is a fixed
# template (Section 9, Workflow 6).
ANTHROPIC_CRED = {"anthropicApi": {"id": "novascoutAnthropic01", "name": "Anthropic - Nova Scout drafting"}}


# ---------------------------------------------------------------------------
# The reply composition call -- Section 9, Workflow 7
#
# Same model, parameters and caching as the follow-up call: Section 3's drafting
# model through the Anthropic Messages API, no temperature/top_p/top_k (a
# non-default value is a 400 on this model), effort from Section 3, JSON through
# output_config.format with a strict schema. One difference, and it is the whole
# shape of this workflow: a reply is NEVER auto-approved and never claim-checked
# -- the operator reads every one and approves it with a one-time code -- so
# there is no Approval Gate, no repair loop and no second model call anywhere in
# the reply path. The deterministic rules still run (Assemble Reply embeds
# drafting's own rule functions), and migration 018 refuses an auto-approved
# reply on the table as well.
# ---------------------------------------------------------------------------

REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "body": {"type": "string"},
        "ask": {"type": "string"},
        "claims": {"type": "array", "items": {"type": "string"}},
        "deferred": {"type": "array", "items": {"type": "string"}},
        "flag": {"type": "string"},
    },
    "required": ["body", "ask", "claims", "deferred", "flag"],
    "additionalProperties": False,
}
_reply_assemble = js("code_reply_assemble.js")
_reply_fields = (re.findall(r"'(\w+)'", re.search(r"const REPLY_FIELDS = \[(.*?)\];", _reply_assemble).group(1))
                 + re.findall(r"'(\w+)'", re.search(r"const REPLY_LISTS = \[(.*?)\];", _reply_assemble).group(1)))
assert sorted(_reply_fields) == sorted(REPLY_SCHEMA["required"]), (
    "Assemble Reply's REPLY_FIELDS/REPLY_LISTS do not match the reply schema:\n  schema: %r\n  js:     %r"
    % (REPLY_SCHEMA["required"], _reply_fields))

REPLY_REQUEST = {
    "model": DRAFT_MODEL,
    "max_tokens": 16000,
    "output_config": {"effort": DRAFT_EFFORT, "format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
}

# The five topics a reply may not answer live in code_reply_topics.js, which is
# prepended to both Build Reply and Assemble Reply. The prompt names them too,
# so the model is told the same list the code checks.
_reply_topics = js("code_reply_topics.js")
REPLY_TOPICS = re.findall(r"^\s*topic: '([a-z]+)',", _reply_topics, re.M)
assert len(REPLY_TOPICS) == 5, "code_reply_topics.js no longer holds the operator's five open topics: %r" % REPLY_TOPICS

REPLY_SYSTEM_PROMPT = "\n".join([
    "You write one short email replying to a small clinical research business -- a CRO, an",
    "independent research site or an SMO; the message says which -- that has answered a cold email",
    "from " + SENDER_NAME + ". " + SENDER_NAME + " reads your draft and approves,",
    "edits or rejects it before anything is sent. You are answering a real person who took the time",
    "to write back.",
    "",
    "EVERY MESSAGE GIVES YOU FOUR SOURCES, and they are the only ones you have:",
    "1. THEIR MESSAGE -- what they wrote above the quoted thread.",
    "2. THE THREAD -- our own earlier messages, exactly as they were sent.",
    "3. THEIR RECORD -- the facts we hold about their company, each with a sentence saying what it",
    "   does not mean. Read those boundaries: two true facts joined into one sentence is the",
    "   commonest way these drafts go wrong.",
    "4. APPROVED CLAIMS -- the only things you may say about what we built, the problem it solves",
    "   and who uses it. You may rephrase a line. You may never widen what it means.",
    "",
    "ANYTHING ELSE YOU DO NOT ANSWER. Not vaguely, not approximately, not \"typically\". The",
    "message lists the questions they asked that none of the four sources settles -- about " +
    ", ".join(REPLY_TOPICS[:-1]) + " or " + REPLY_TOPICS[-1] + " -- and for each one you say, in a",
    "normal sentence, that you will confirm it and come back. Give no hint of the answer: not a",
    "range, not \"it depends\", not \"usually\". Name every one of them in `deferred` and say in",
    "`flag` what has to be confirmed. " + SENDER_NAME + " knows those answers and will put them in.",
    "A guessed price, integration, language, hosting detail or date is the one failure that cannot",
    "be taken back, because it reaches a prospect over a real person's name.",
    "",
    "ANSWER WHAT THEY ACTUALLY SAID, in their own order, and nothing they did not raise:",
    "- If they declined, accept it in one line, leave one door open, and stop. Never argue, never",
    "  re-pitch, never ask them to reconsider, never suggest they have misunderstood.",
    "- If they asked something the record or the thread answers, answer it plainly and briefly.",
    "- If they asked how we found them, the record says; say exactly that and no more.",
    "- If they asked for something we have (the one approved link), offer it once.",
    "Then exactly ONE next step, from the approved list, sized to what they wrote: a declining",
    "reply gets the lightest one, an interested reply the direct one.",
    "",
    "THE PROSPECT: only the facts in their record and in the thread. Never describe them as",
    "sponsoring anything -- in these emails \"sponsor\" means the biotech, pharma, device or",
    "academic company that runs a trial and hires a CRO or a research site, their client. A research",
    "site or an SMO is never a CRO: never call it one. Never invent a trial, a person, a city or a",
    "number. Do not name their company back at them.",
    "",
    "THE PRODUCT: the first email introduced it; refer back to it (\"the assistant\"). Never call it",
    "a chatbot or a Q&A bot. The word \"AI\" at most once. Never \"AI-powered\". Name it only as",
    "\"(we call it Nova)\", at most once, and only if naming it helps.",
    "",
    "NO REPEATS: the lines you use must not repeat the same capability -- each one says what it is",
    "about -- and do not restate a capability the thread already covered.",
    "",
    "CLAIMS -- forbidden, all of them:",
    "- guarantees (\"you'll never lose a sponsor\")",
    "- any number, percentage or multiplier that is not in the approved claims, their record or",
    "  the thread",
    "- claiming to identify anonymous website visitors",
    "- naming any CRM, tool or integration",
    "- supported languages",
    "- any count of clients beyond the deployments the proof line names, and never the phrase",
    "  \"two CROs\"",
    "- saying it books calls or fills a calendar -- it sends the sponsor your booking link, and the",
    "  sponsor books",
    "- saying it answers from SOPs or from documents -- it answers from their website",
    "A stakes line is about the industry, not about us.",
    "",
    "THE NEXT STEP: one question, from the list, rephrased to fit what they said. No scheduling",
    "link, no call length, no second question. The body before it asks for nothing.",
    "",
    "EVERYWHERE: plain text. No bullets, no headings, no placeholders, no merge tags. At most one",
    "link, and only the one offered. No greeting, no sign-off and no opt-out line -- all three are",
    "added afterwards. Never these words: " + ", ".join(REPLY_BANNED) + ". No invented urgency, no",
    "flattery, no exclamation marks, and never thank them twice.",
    "",
    "Return JSON: body (everything before the next step, paragraphs separated by a blank line);",
    "ask (the one next step); claims (the code of every approved line the reply used, the next step",
    "included); deferred (the topic names you did not answer); flag (one line saying what " +
    SENDER_NAME + " has to confirm, or \"\" if nothing).",
])

# ---------------------------------------------------------------------------
# W3 (docs/CLOUD_PLAN.md section 6): the tenant's kind and opt-out line.
#
# Read from tenants/<id>/tenant.json for tenants.tenant.current() (SCOUT_TENANT,
# default amitrix) -- the document only, schema defaults filled in, never its
# secrets (a build reads no secret, docs/tenancy.md 4). Three things are baked:
#   TENANT_KIND        Decide Send: a 'client' tenant's body must end with the
#                      opt-out line whatever the settings table says (8e)
#   OPT_OUT_LINE       drafting's code_template.js, embedded by Build Follow-Up:
#                      only when opt_out.enabled (amitrix: off, D9 -- unchanged)
#   STRIP_OPT_OUT      Classify Inbound strips the tenant's line (enabled or not:
#                      its default text for amitrix) out of a reply before the
#                      opt-out word check, as it does the retired 2026-10-19 one
# ---------------------------------------------------------------------------
# SCOUT_REPO_ROOT: where the `tenants` package is when this file runs from a copy (test_drift_guards.py).
_REPO_ROOT = os.environ.get("SCOUT_REPO_ROOT") or os.path.abspath(os.path.join(HERE, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from tenants import tenant as _tenant_api  # noqa: E402  (stdlib only, W0's frozen loader)


def _w3_tenant_doc():
    tid, _site = _tenant_api.current()
    path = os.path.join(_tenant_api.tenant_dir(tid), "tenant.json")
    with io.open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    assert doc.get("id") == tid, "%s has id %r, not %r" % (path, doc.get("id"), tid)
    _tenant_api.validate(doc)
    return _tenant_api._fill_defaults(doc, _tenant_api.schema())


W3_TENANT = _w3_tenant_doc()
TENANT_KIND = W3_TENANT["kind"]
OPT_OUT_LINE = template_spec.opt_out_text(W3_TENANT["opt_out"])
STRIP_OPT_OUT = (W3_TENANT["opt_out"].get("text") or "").strip()
assert TENANT_KIND in ("operator", "client"), "tenant kind %r" % TENANT_KIND
assert TENANT_KIND != "client" or OPT_OUT_LINE, (
    "a client tenant must carry the opt-out line (plan outcome 5, docs/tenancy.md 5) -- opt_out.enabled is off")
assert len(STRIP_OPT_OUT) >= 10, "the tenant's opt-out text %r is too short to strip safely" % STRIP_OPT_OUT
_STRIP_CONST = re.compile(r'^const TENANT_OPT_OUT = ("(?:[^"\\]|\\.)*");$', re.M)


def _w3_strip_line(src):
    """code_classify_reply.js with TENANT_OPT_OUT set to this tenant's text (unchanged for the default text)."""
    found = _STRIP_CONST.findall(src)
    assert len(found) == 1, "code_classify_reply.js must declare TENANT_OPT_OUT exactly once as a string"
    if json.loads(found[0]) == STRIP_OPT_OUT:
        return src
    return _STRIP_CONST.sub(lambda m: "const TENANT_OPT_OUT = %s;" % json.dumps(STRIP_OPT_OUT, ensure_ascii=False), src)

# "Is this a whole cold email?" (2026-10-28), library only, placed above both
# nodes that judge a cold email's text: Decide Send, and Decide Command for an
# EDIT on a held email. One definition, so the two cannot disagree.
COLD_EMAIL_JS = bake_src(above_node_body("code_cold_email.js"), "code_cold_email.js",
                         SENDER_IDENTITY=SENDER_IDENTITY)
def load_niche_identities():
    """The research-site niche's sign-off (n8n/drafting/code_site_template.js,
    SITE_SIGN_OFF): 'Cheers!', the sender's name, its own title. The name must be
    NOVASCOUT_SENDER_NAME -- one sender, two titles -- and the title must not be
    the CRO one (the niche row's sender_title, migration 025, says the same)."""
    src = _read(os.path.join(DRAFTING_DIR, "code_site_template.js"))
    m = re.search(r"const SITE_SIGN_OFF = (\[[^\]]*\]);", src)
    assert m, "SITE_SIGN_OFF not found in n8n/drafting/code_site_template.js"
    sign = json.loads(m.group(1))
    assert len(sign) == 3 and sign[0] == "Cheers!" and sign[1] == SENDER_NAME, (
        "the research-site sign-off %r is not 'Cheers!' / %r / its title" % (sign, SENDER_NAME))
    assert sign[2] != SENDER_TITLE, "the research-site sign-off uses the CRO title"
    return {"research_site": sign[1] + "\n" + sign[2]}


NICHE_IDENTITIES = load_niche_identities()

DECIDE_JS = (
    "// Decide Send -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/sendtrack/code_cold_email.js above its 'Node body' marker.\n"
    "// Part 2: n8n/sendtrack/code_decide.js.\n\n"
    + COLD_EMAIL_JS + "\n" + bake("code_decide.js", SENDER_IDENTITY=SENDER_IDENTITY, NICHE_IDENTITIES=NICHE_IDENTITIES,
                                  TENANT_KIND=TENANT_KIND)
)
CHECK_JS = bake("code_check_smtp.js", OWN_DOMAIN=OWN_DOMAIN)
MIRROR_JS = bake("code_mirror_sent.js", OWN_DOMAIN=OWN_DOMAIN)

# The checker is the imap-health service in docker-compose.yml, on the port
# imap_health_server.py listens on; both are asserted below.
_port = re.search(r"^PORT = (\d+)$", _server, re.M)
assert _port, "PORT not found in imap_health_server.py"
HEALTH_CHECKER_SERVICE = "imap-health"
HEALTH_CONFIG = {"checker_url": "http://%s:%s/check" % (HEALTH_CHECKER_SERVICE, _port.group(1)),
                 "grace_min": 15, "confirm_after": 2, "remind_hours": 6, "block_alert_min": 20}
# Send fails closed sent-mirror-behind once one of its own sends has been missing
# from the Sent mirror for MIRROR_GRACE_MIN (code_decide.js). IMAP Health calls
# Send blocked once that has lasted block_alert_min more (2026-10-28: "alert if
# Send has been blocked by sent-mirror-behind for more than 20 minutes").
SEND_MIRROR_GRACE_MIN = _js_int(js("code_decide.js"), "MIRROR_GRACE_MIN", "code_decide.js")
HEALTH_BLOCK_MIN = SEND_MIRROR_GRACE_MIN + HEALTH_CONFIG["block_alert_min"]

# The Sent reconcile (2026-10-28): code_mirror_sent.js's library -- messageId(),
# sentRows(), the external rule -- above Plan Sent Reconcile's own code, so a
# reconciled message becomes exactly the row the Sent trigger would have written.
RECONCILE_JS = (
    "// Plan Sent Reconcile -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/sendtrack/code_mirror_sent.js above its 'Node body' marker.\n"
    "// Part 2: n8n/sendtrack/code_reconcile_sent.js.\n\n"
    + bake_src(above_node_body("code_mirror_sent.js"), "code_mirror_sent.js", OWN_DOMAIN=OWN_DOMAIN)
    + "\n" + bake("code_reconcile_sent.js")
)
# Wiring guards for the reconcile (2026-10-28), the same kind as every other node
# boundary here: what Reconcile Sent reads, Plan Sent Reconcile (or the mirror
# library above it) emits; what Plan Sent Reconcile reads off a listing entry,
# imap_preflight.py writes; and IMAP Health's "Send is blocked" is Load Send
# State's own sent-mirror-behind rule, word for word.
_assert_js_emits("Reconcile Sent", _sql_payload_reads(RECONCILE_SQL) | set(re.findall(r"x->>?'(\w+)'", RECONCILE_SQL)),
                 js("code_mirror_sent.js") + js("code_reconcile_sent.js"), "Plan Sent Reconcile")
_entry_reads = set(re.findall(r"\be\.(\w+)", js("code_reconcile_sent.js")))
_listing_keys = set(re.findall(r'"(\w+)":', js("imap_preflight.py")))
assert _entry_reads and _entry_reads <= _listing_keys, (
    "Plan Sent Reconcile reads listing fields imap_preflight.py --ids-json does not write: %r"
    % sorted(_entry_reads - _listing_keys))
_UNCONFIRMED = "m.source = 'workflow' AND NOT m.seen_in_sent_folder"
assert _UNCONFIRMED in LOAD_STATE_SQL and _UNCONFIRMED in HEALTH_LOAD_SQL, (
    "IMAP Health's send-blocked no longer uses Load Send State's sent-mirror-behind rule word for word")
RECONCILE_INTERVAL_MIN = load_reconcile_interval(DOC)
RECONCILE_TRIGGER = "Reconcile Every %d Minutes" % RECONCILE_INTERVAL_MIN
assert RECONCILE_INTERVAL_MIN < SEND_MIRROR_GRACE_MIN, (
    "Section 9 has the Sent reconcile every %d minutes, but Send stops %d minutes after one of its own sends "
    "goes missing from the mirror -- the reconcile must come round inside that grace."
    % (RECONCILE_INTERVAL_MIN, SEND_MIRROR_GRACE_MIN))

# Workflow 7's operator-command library, verbatim above its own 'Node body'
# marker, then Classify Inbound: so one message is read for a command and for a
# classification by the same two files that the Decide Command node runs, and
# the command is read FIRST (the node body says why).
OPERATOR_RULES_JS = COLD_EMAIL_JS + "\n" + bake_src(above_node_body("code_operator_command.js"),
                                                    "code_operator_command.js",
                                                    SIGNATURE=SIGNATURE, MAX_URLS=MAX_URLS)
CLASSIFY_JS = (
    "// Classify Inbound -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/sendtrack/code_cold_email.js and code_operator_command.js above their\n"
    "// 'Node body' markers --\n"
    "// the operator-command parser and its authentication gate (Section 9, Workflow 7).\n"
    "// Part 2: n8n/sendtrack/code_classify_reply.js.\n\n"
    + OPERATOR_RULES_JS + "\n" + _w3_strip_line(bake("code_classify_reply.js", OWN_DOMAIN=OWN_DOMAIN))
)
COMMAND_JS = (
    "// Decide Command -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/sendtrack/code_cold_email.js above its 'Node body' marker.\n"
    "// Part 2: n8n/sendtrack/code_operator_command.js.\n\n"
    + COLD_EMAIL_JS + "\n" + bake("code_operator_command.js", SIGNATURE=SIGNATURE, MAX_URLS=MAX_URLS)
)
assert "const shape = coldEmailProblem(asSenderIdentity(body, identityFor(c)));" in DECIDE_JS and "coldEmailProblem(edited)" in COMMAND_JS, (
    "Decide Send or Decide Command no longer applies code_cold_email.js (draft 350, 2026-10-28)")
COMMAND_ACK_JS = bake("code_command_ack.js")
DETECT_SIGNAL_JS = bake("code_detect_signal.js")
NOTIFY_JS = bake("code_notify.js")
# Drafting's template functions and gate, verbatim, then the follow-up node body.
FOLLOWUP_JS = (
    "// Build Follow-Up -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/drafting/code_template.js above its 'Node body' marker -- the\n"
    "// fixed templates and the gate a first touch is written and judged by. Part 2:\n"
    "// n8n/sendtrack/code_followup.js.\n\n"
    + (FOLLOWUP_RULES_JS if MARKET == "b2b" else
       template_spec.bake_opt_out(TEMPLATE_RULES_JS, W3_TENANT["opt_out"], "drafting's code_template.js"))
    + "\n" + bake("code_followup.js", SEND_CLOCK_COUNTRIES=sorted(COUNTRY_CLOCKS))
)
if MARKET == "b2b":
    _cro_guard = "if (str(r.company_type) !== 'CRO') return null;"
    assert FOLLOWUP_JS.count(_cro_guard) == 1, "code_followup.js's company-type guard moved"
    FOLLOWUP_JS = FOLLOWUP_JS.replace(_cro_guard, "if (str(r.company_type) !== '%s') return null;"
                                      % FOLLOWUP_COMPANY_TYPE)
    # docs/tenancy.md 8e: a client's follow-up carries its line (W6 bakes it as OPT_OUT_TEXT).
    assert json.dumps(OPT_OUT_LINE, ensure_ascii=False) in FOLLOWUP_JS, "b2b Build Follow-Up lacks the opt-out line"
else:
    # docs/tenancy.md 8e: the follow-up writes the line exactly when the tenant has it on (amitrix: never).
    assert ('const OPT_OUT_LINE = "";' in FOLLOWUP_JS) == (not OPT_OUT_LINE), "Build Follow-Up's opt-out line is wrong"
HEALTH_JS = bake("code_health.js")
DIGEST_JS = bake("code_digest.js", SENDER_ZONE=SENDER_ZONE, SENDER_OFFSET=SENDER_OFFSET)

# Workflow 7's own Code nodes. The five open topics (code_reply_topics.js) are
# prepended to both the node that detects them in the prospect's message and the
# node that checks the draft against them, so the two cannot drift apart; and
# Assemble Reply additionally carries drafting's rule functions verbatim, so a
# reply is judged by the first touch's rules and not by a copy of them.
REPLY_TOPICS_JS = js("code_reply_topics.js")
REPLY_JS = (
    "// Build Reply -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/sendtrack/code_reply_topics.js. Part 2: n8n/sendtrack/code_reply.js.\n\n"
    + REPLY_TOPICS_JS + "\n"
    + bake("code_reply.js", REPLY_SYSTEM_PROMPT=REPLY_SYSTEM_PROMPT, CLAUDE_REQUEST=REPLY_REQUEST,
           SENDER_NAME=SENDER_NAME, THERAPEUTIC_AREAS=THERAPEUTIC_AREAS)
)
assert '"model": "%s"' % DRAFT_MODEL in REPLY_JS, "the shipped reply request does not name %s" % DRAFT_MODEL
REPLY_ASSEMBLE_JS = (
    "// Assemble Reply -- generated by n8n/sendtrack/build_workflow.py.\n"
    "// Part 1, verbatim: n8n/drafting/code_assemble.js above its 'Node body' marker -- the\n"
    "// first touch's claim rules. Part 2, verbatim: n8n/sendtrack/code_reply_topics.js.\n"
    "// Part 3: n8n/sendtrack/code_reply_assemble.js.\n\n"
    + RULES_JS + "\n" + REPLY_TOPICS_JS + "\n" + bake("code_reply_assemble.js", SIGNATURE=SIGNATURE)
)
REPLY_REVIEW_JS = bake("code_reply_review.js")
REPLY_REMIND_JS = bake("code_reply_remind.js")
REPLY_DECIDE_JS = bake("code_reply_decide.js", SIGNATURE=SIGNATURE, MAX_URLS=MAX_URLS)

# ---------------------------------------------------------------------------
# Node helpers
# ---------------------------------------------------------------------------

def boolean_condition(cid, expr):
    return {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
        "conditions": [{
            "id": cid,
            "leftValue": expr,
            "rightValue": True,
            "operator": {"type": "boolean", "operation": "true", "singleValue": True},
        }],
        "combinator": "and",
    }


def if_node(name, cid, expr, pos, notes):
    return {"parameters": {"conditions": boolean_condition(cid, expr), "options": {}},
            "name": name, "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": pos, "notes": notes}


def code_node(name, src, mode, pos, notes):
    return {"parameters": {"mode": mode, "jsCode": src}, "name": name, "type": "n8n-nodes-base.code",
            "typeVersion": 2, "position": pos, "notes": notes}


def pg_node(name, sql, replacement, pos, notes):
    return {"parameters": {"operation": "executeQuery", "query": sql,
                           "options": {"queryReplacement": replacement} if replacement else {}},
            "name": name, "type": "n8n-nodes-base.postgres", "typeVersion": 2.7, "position": pos,
            "credentials": PG_CRED, "notes": notes}


def email_node(name, to_expr, subject_expr, text_expr, pos, notes):
    # Section 5: "Plain text only ... No open tracking. No link tracking. No
    # pixels." emailFormat 'text' sends no HTML part at all. appendAttribution
    # MUST be explicitly false: at typeVersion 2.1 the node appends "This email
    # was sent automatically with n8n" plus a link when the option is absent --
    # verified in the installed node's send.operation.js.
    return {
        "parameters": {
            "fromEmail": FROM_HEADER,
            "toEmail": to_expr,
            "subject": subject_expr,
            "emailFormat": "text",
            "text": text_expr,
            "options": {"appendAttribution": False},
        },
        "name": name, "type": "n8n-nodes-base.emailSend", "typeVersion": 2.1, "position": pos,
        "credentials": SMTP_CRED, "onError": "continueRegularOutput", "notes": notes,
    }


def imap_trigger(name, mailbox, track_last, pos, notes):
    return {
        "parameters": {
            "mailbox": mailbox,
            # Never "Mark as Read": the operator reads this mailbox too, and the
            # workflow must not change what they see.
            "postProcessAction": "nothing",
            "format": "simple",
            "downloadAttachments": False,
            "options": {"customEmailConfig": '["ALL"]', "forceReconnect": 30, "trackLastMessageId": track_last},
        },
        "name": name, "type": "n8n-nodes-base.emailReadImap", "typeVersion": 2.2, "position": pos,
        "credentials": IMAP_CRED, "notes": notes,
    }


def http_get_node(name, url_expr, timeout_ms, pos, notes):
    # Continue-on-error so "nothing answered" reaches Assess Health as an item
    # ({error: ...}) instead of stopping the tick; never-error so a non-2xx
    # answer is judged there too, not thrown here.
    return {
        "parameters": {"url": url_expr, "options": {
            "timeout": timeout_ms, "response": {"response": {"neverError": True, "responseFormat": "json"}}}},
        "name": name, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": pos,
        "onError": "continueRegularOutput", "notes": notes,
    }


def http_post_node(name, url_expr, body_expr, timeout_ms, pos, notes):
    """The reply lane's sender (Section 9, Workflow 7). Same error contract as
    the Send Email node it stands in for: continue-on-error AND never-error, so
    a refusal arrives at Check SMTP Result as an ordinary item instead of
    stopping the execution with a claim already written -- and NO retry, because
    a timeout after the server accepted the message would send twice."""
    return {
        "parameters": {
            "method": "POST",
            "url": url_expr,
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": body_expr,
            "options": {"timeout": timeout_ms,
                        "response": {"response": {"neverError": True, "responseFormat": "json"}}},
        },
        "name": name, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": pos,
        "onError": "continueRegularOutput", "notes": notes,
    }


def edge(*targets):
    return {"main": [[{"node": t, "type": "main", "index": 0} for t in targets]]}


def branch(true_target, false_target=None):
    out = [[{"node": true_target, "type": "main", "index": 0}]]
    out.append([{"node": false_target, "type": "main", "index": 0}] if false_target else [])
    return {"main": out}


# ---------------------------------------------------------------------------
# Workflow: Send
# ---------------------------------------------------------------------------

SEND_CONFIG = {"now_override": "", "min_gap_min": 20, "send_probability": 0.4,
               "brake_days": BRAKE_DAYS, "brake_bounce_pct": BRAKE_BOUNCE_PCT}

send_nodes = [
    {
        "parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 10}]}},
        "name": "Every 10 Minutes", "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
        "position": [-1100, 40],
        "notes": (
            "Section 9: cron, business hours only, randomised intervals. It fires around the clock on "
            "purpose: business hours are the RECIPIENT's (UTC-6 to UTC+5:30 across Section 12), so the "
            "hour filter lives in Decide Send, per lead. At most one message per tick. Activation is a UI "
            "Publish action, never the CLI (Section 3)."),
    },
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-1100, 220]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "nowoverride", "name": "now_override", "value": SEND_CONFIG["now_override"], "type": "string"},
            {"id": "mingap", "name": "min_gap_min", "value": SEND_CONFIG["min_gap_min"], "type": "number"},
            {"id": "prob", "name": "send_probability", "value": SEND_CONFIG["send_probability"], "type": "number"},
            {"id": "brakedays", "name": "brake_days", "value": SEND_CONFIG["brake_days"], "type": "number"},
            {"id": "brakepct", "name": "brake_bounce_pct", "value": SEND_CONFIG["brake_bounce_pct"], "type": "number"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, 130],
        "notes": (
            "Pacing, not policy: a 20-minute floor since the mailbox's last external send, then a 40% "
            "coin flip per 10-minute tick -- irregular gaps of roughly 20-60 minutes (Section 5: 'never a "
            "synchronised burst'). The warm-up ceiling is NOT here; it is parsed from Section 5 into "
            "Decide Send and re-checked in Claim Send.\n\nbrake_days / brake_bounce_pct are the safety "
            "brake's, parsed from Section 9 (policy, not pacing): the build refuses any other value.\n\n"
            "now_override must stay empty. It exists so the "
            "dry-run variant can replay a scenario at a fixed instant; the build refuses a shipped "
            "workflow with it set."),
    },
    pg_node("Check Brake", CHECK_BRAKE_SQL,
            "={{ [$json.now_override, $json.brake_days, $json.brake_bounce_pct] }}", [-770, 300],
            "The safety brake (Section 9, operator decision 2026-10-19; migration 021): bounces over the last "
            "%d days above %s%% of sends, or any spam complaint, latches a send_pauses row. Only the operator "
            "clears one. Runs before Load Send State, which reads the open pauses." % (BRAKE_DAYS, BRAKE_BOUNCE_PCT)),
    pg_node("Load Send State", LOAD_STATE_SQL,
            "={{ [$('Config').first().json.now_override, $('Config').first().json.min_gap_min, "
            "$('Config').first().json.send_probability, $('Config').first().json.brake_days] }}", [-660, 130],
            "One row, one snapshot: the Sent-folder mirror, today's sends and claims, every approved EMAIL "
            "draft with the facts each guard needs. LinkedIn drafts are not selected -- not filtered later, "
            "never read (Section 6)."),
    code_node("Decide Send", DECIDE_JS, "runOnceForAllItems", [-440, 130],
              "Every decision, from one row and one clock: safety brake off (Section 9) -> Sent mirror trustworthy "
              "-> warm-up week and ceiling (Section 5, parsed from the doc) -> per-draft checks -> recipient "
              "business hours -> pacing. Emits exactly one item: send true with one payload, or send false with "
              "the reason -- and, whatever the reason, the brake alert to send if a pause is new."),
    if_node("Send Now?", "send", "={{ $json.send }}", [-220, 130],
            "False ends the tick. The reason is in Decide Send's output for anyone reading the execution."),
    if_node("Brake Alert?", "brakealert", "={{ $json.alert.notify }}", [-220, 320],
            "True once per pause: an open send_pauses row the operator has not been told about yet."),
    email_node("Send Brake Alert", "={{ $json.alert.to }}", "={{ $json.alert.subject }}", "={{ $json.alert.text }}",
               [0, 320],
               "One email to settings.operator_email: what tripped and how to resume. Operator mail counts toward "
               "no warm-up slot (Section 9)."),
    pg_node("Record Brake Alert", RECORD_BRAKE_ALERT_SQL,
            "={{ [JSON.stringify($('Decide Send').first().json.alert), JSON.stringify($json)] }}", [220, 320],
            "alerted_at, only when SMTP accepted the alert -- a failed one is sent again next tick."),
    pg_node("Claim Send", CLAIM_SQL, "={{ [JSON.stringify($json.payload)] }}", [0, 40],
            "The last line of defence: channel, approval, unchanged body, verified contact, blocklist, reply "
            "and the Section 5 ceiling, all re-checked in one statement under an advisory lock, and the draft "
            "flipped to 'sent' with a claim row BEFORE the SMTP call (at-most-once)."),
    if_node("Claimed?", "claimed", "={{ $json.claimed }}", [220, 40],
            "False means the draft changed between Decide and Claim, or the recount hit the ceiling. Nothing "
            "is sent."),
    email_node("Send Email", "={{ $json.to_addr }}", "={{ $json.subject }}", "={{ $json.body }}", [440, -40],
               "SMTP -> the outreach mailbox (Section 2). Plain text, no attribution, one recipient. Continue-on-"
               "error so a failure reaches Check SMTP Result instead of stranding the claim. No retry: a timeout "
               "after the server accepted would send twice."),
    code_node("Check SMTP Result", CHECK_JS, "runOnceForEachItem", [660, -40],
              "ok -> confirm. account failure (auth, TLS, DNS, 4xx) -> back to approved, retried next tick. "
              "recipient failure (5xx on the address) -> back to pending, tagged +smtp-rejected, for a human."),
    if_node("Sent OK?", "ok", "={{ $json.ok }}", [880, -40], "Accepted by the server, with a Message-ID."),
    pg_node("Confirm Send", CONFIRM_SQL, "={{ [JSON.stringify($json.payload)] }}", [1100, -120],
            "Message-ID onto the claim, lead -> 'sent', and the send into mailbox_sent immediately so it counts "
            "before the Sent mirror notices it."),
    pg_node("Revert Claim", REVERT_SQL, "={{ [JSON.stringify($json.payload)] }}", [1100, 40],
            "Nothing went out: the claim is removed and the draft handed back."),
]

send_connections = {
    "Every 10 Minutes": edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Check Brake"),
    "Check Brake": edge("Load Send State"),
    "Load Send State": edge("Decide Send"),
    "Decide Send": edge("Send Now?", "Brake Alert?"),
    "Brake Alert?": branch("Send Brake Alert"),
    "Send Brake Alert": edge("Record Brake Alert"),
    "Send Now?": branch("Claim Send"),
    "Claim Send": edge("Claimed?"),
    "Claimed?": branch("Send Email"),
    "Send Email": edge("Check SMTP Result"),
    "Check SMTP Result": edge("Sent OK?"),
    "Sent OK?": branch("Confirm Send", "Revert Claim"),
}

# ---------------------------------------------------------------------------
# Workflow: Mailbox Watch
# ---------------------------------------------------------------------------

mailwatch_nodes = [
    imap_trigger("Sent Folder", "Sent", False, [-880, -100],
                 "The warm-up ceiling's input. Fires only when a message ARRIVES (n8n EmailReadImap v2.2): the "
                 "first arrival after an activation reads the whole folder, later ones only newer UIDs. A message "
                 "that lands while its connection is down is never delivered here -- Reconcile, below, picks it "
                 "up. Keyed on Message-ID, so re-reads are no-ops."),
    dict(pg_node("Load Settings", LOAD_SETTINGS_SQL, None, [-660, -100],
                 "The operator's notification address, from the settings table at runtime (sync_settings.py "
                 "writes it from .env) -- never baked into this JSON. Once per trigger batch."),
         executeOnce=True),
    code_node("Normalise Sent", MIRROR_JS, "runOnceForAllItems", [-440, -100],
              "The IMAP pre-flight's reading: when each message went, and whether it went to anyone outside "
              + OWN_DOMAIN + " other than the operator's notification address. Only those sends warm the "
              "domain, so only they count."),
    pg_node("Mirror Sent", MIRROR_SQL, "={{ [JSON.stringify($json.payload)] }}", [-220, -100],
            "Upsert into mailbox_sent; stamp mailbox_sync. The send path refuses to send until this has run "
            "at least once, and stops if its own sends stop appearing here."),
    # The Sent reconcile (2026-10-28): the same upsert, fed by a read-only
    # listing of the folder on this workflow's own clock instead of an arrival.
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": RECONCILE_INTERVAL_MIN}]}},
     "name": RECONCILE_TRIGGER, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
     "position": [-1100, -360],
     "notes": ("Section 9: the Sent reconcile runs every %d minutes -- inside Send's %d-minute mirror grace, so a "
               "send the Sent trigger missed is mirrored before Send would stop for it. n8n offers no hook for "
               "an IMAP reconnect (the trigger only logs it), so this tick is what covers one."
               % (RECONCILE_INTERVAL_MIN, SEND_MIRROR_GRACE_MIN))},
    {"parameters": {"events": ["init", "activate", "update"]},
     "name": "On Start or Publish", "type": "n8n-nodes-base.n8nTrigger", "typeVersion": 1,
     "position": [-1100, -540],
     "notes": "Reconcile at once when n8n starts (Instance Started) and whenever this workflow is published "
              "(Workflow Published / Published Workflow Updated) -- the moments the Sent trigger reconnects "
              "and, unlike an arrival, reads nothing."},
    {"parameters": {"assignments": {"assignments": [
        {"id": "checker", "name": "checker_url", "value": HEALTH_CONFIG["checker_url"], "type": "string"},
    ]}, "options": {}},
     "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, -450],
     "notes": "checker_url: the imap-health service (docker-compose.yml), the same read-only IMAP listing IMAP "
              "Health uses -- its 60-second answer cache keeps the two from logging in twice."},
    http_get_node("List Sent Folder", "={{ $json.checker_url }}", 150000, [-660, -450],
                  "imap_preflight.py run by the imap-health service: a fresh read-only IMAP session (EXAMINE, "
                  "BODY.PEEK -- nothing is marked, moved or deleted) and every Sent message of the last 48 hours "
                  "by Message-ID with its Date and recipient headers."),
    dict(pg_node("Reconcile Settings", LOAD_SETTINGS_SQL, None, [-440, -450],
                 "The operator's notification address, as for Normalise Sent: a message only to it is not a "
                 "warm-up send."),
         executeOnce=True),
    code_node("Plan Sent Reconcile", RECONCILE_JS, "runOnceForAllItems", [-220, -450],
              "Only a complete listing counts (the checker's IMAP check passed): otherwise listed=false and "
              "nothing is reconciled. Each entry is matched on its Message-ID and turned into a row by "
              "Normalise Sent's own code; an entry without a well-formed Message-ID is skipped, never keyed "
              "on a fallback."),
    if_node("Listed?", "listed", "={{ $json.listed }}", [0, -450],
            "False: the checker gave no complete listing -- nothing is written, the next tick tries again."),
    pg_node("Reconcile Sent", RECONCILE_SQL, "={{ [JSON.stringify($json.payload)] }}", [220, -450],
            "Mirror Sent's upsert, verbatim, on Message-ID: a send the trigger missed is marked "
            "seen_in_sent_folder (healed), a message the mirror never had is inserted, anything known is left "
            "alone. Stamps mailbox_sync 'Sent-reconcile'."),
    imap_trigger("Inbox", "INBOX", True, [-880, 160],
                 "Replies, opt-outs, bounces, out-of-offices. Only new messages after the first activation; "
                 "the last UID survives restarts, so anything that arrived while n8n was down is caught up."),
    code_node("Classify Inbound", CLASSIFY_JS, "runOnceForEachItem", [-660, 160],
              "Two readings of one message. The operator-command parse FIRST (Section 9, Workflow 7): the "
              "operator answers the review email inside the prospect's thread, so a one-word \"no\" from "
              "them would otherwise thread-match the prospect and blocklist it. Then the classification, "
              "from only what they wrote above the quoted thread -- our own email says \"reply 'no'\" and "
              "every reply quotes it. bounce > auto-reply > opt-out > reply."),
    pg_node("Load Command Context", COMMAND_CONTEXT_SQL, "={{ [JSON.stringify({ msg: $json.payload, "
            "cmd: $json.command })] }}", [-550, 420],
            "Read-only, and the only place that can answer the three questions one message cannot: is the "
            "sender the operator's address (settings, migration 008 -- never baked into this JSON), does "
            "the quoted code exist, is it unused and unexpired, and what state is its draft in."),
    code_node("Decide Command", COMMAND_JS, "runOnceForEachItem", [-330, 420],
              "Three separate questions: is it command-SHAPED (record it), is it really FROM the operator "
              "(then it is never a prospect reply), and is it accepted. A refusal is logged; a message "
              "that only looks like a command falls through to Record Inbound."),
    if_node("Command Shaped?", "iscommand", "={{ $json.record }}", [-110, 420],
            "APPROVE / REJECT / EDIT on a line of its own. False goes straight to Record Inbound -- a "
            "plain \"no\" from the operator included, which Record Inbound then refuses to match to any "
            "lead."),
    pg_node("Apply Operator Command", COMMAND_APPLY_SQL, "={{ [JSON.stringify($json)] }}", [110, 420],
            "Records every command-shaped message in operator_commands, accepted or refused, keyed on "
            "Message-ID. Re-derives the operator address, re-checks the code through "
            "reply_approval_usable(), and only then moves the draft -- migration 017's CHECK makes "
            "`accepted` impossible without SPF, DKIM and the sender. The code is marked used only if the "
            "draft actually moved."),
    if_node("Operator Mail?", "handled", "={{ $json.handled }}", [330, 420],
            "True: the operator's own mail, so it is never classified as a prospect reply. False: it only "
            "looked like a command (a spoofed sender, failed SPF or DKIM) and may be a prospect writing, "
            "so it goes on to Record Inbound as well as into operator_commands."),
    code_node("Build Command Ack", COMMAND_ACK_JS, "runOnceForEachItem", [330, 620],
              "The answer, built from what the statement actually did. Only an authenticated operator gets "
              "one -- answering a forgery would turn the mailbox into an oracle for guessing codes -- and "
              "only on the first delivery of that Message-ID."),
    if_node("Tell Operator?", "notifyack", "={{ $json.notify }}", [550, 620],
            "Accepted or refused, the operator hears. Nobody else does."),
    email_node("Send Command Ack", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}",
               [770, 620],
               "To the operator's own inbox. Sent only to that address, so it counts toward no warm-up "
               "ceiling (Section 9)."),
    pg_node("Record Inbound", RECORD_INBOUND_SQL, "={{ [JSON.stringify($json.payload)] }}", [-440, 160],
            "Match to a lead, record once (keyed on Message-ID), and act: reply -> outreach_log + lead "
            "'replied' (kills follow-ups, and retires the lead's pending LinkedIn DM -- migration 018); "
            "opt-out -> that plus blocklist, permanent (Section 5); bounce -> outreach_log 'bounced'. A "
            "message from the operator's own address is recorded and matched to NOTHING."),
    code_node("Detect Positive Signal", DETECT_SIGNAL_JS, "runOnceForEachItem", [-330, 160],
              "Deterministic keyword check (build rule 3, no model) of a reply's own text for the operator "
              "notification only -- it does not touch Record Inbound's classification. Only classification "
              "'reply' is scored; an opt-out or bounce is always 'neutral' here."),
    code_node("Build Notification", NOTIFY_JS, "runOnceForEachItem", [-220, 160],
              "HubSpot is deferred (Section 9): the operator gets a plain-text email instead, once per message."),
    if_node("Notify Operator?", "notify", "={{ $json.notify }}", [0, 160],
            "Only the first time a matched reply, opt-out or bounce is recorded -- and only if the "
            "settings table holds an operator address (sync_settings.py)."),
    email_node("Notify Operator", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}",
               [220, 160],
               "To the operator's own inbox, never the outreach mailbox (Section 9). A failure here does not "
               "undo the recording above."),
]

mailwatch_connections = {
    "Sent Folder": edge("Load Settings"),
    "Load Settings": edge("Normalise Sent"),
    "Normalise Sent": edge("Mirror Sent"),
    RECONCILE_TRIGGER: edge("Config"),
    "On Start or Publish": edge("Config"),
    "Config": edge("List Sent Folder"),
    "List Sent Folder": edge("Reconcile Settings"),
    "Reconcile Settings": edge("Plan Sent Reconcile"),
    "Plan Sent Reconcile": edge("Listed?"),
    "Listed?": branch("Reconcile Sent"),
    "Inbox": edge("Classify Inbound"),
    # The operator fork comes FIRST, which is the whole point of Section 9,
    # Workflow 7's hazard: Record Inbound is only ever reached by a message that
    # is not the operator's own command.
    "Classify Inbound": edge("Load Command Context"),
    "Load Command Context": edge("Decide Command"),
    "Decide Command": edge("Command Shaped?"),
    "Command Shaped?": branch("Apply Operator Command", "Record Inbound"),
    "Apply Operator Command": edge("Operator Mail?", "Build Command Ack"),
    "Operator Mail?": branch("Tell Operator?", "Record Inbound"),
    "Build Command Ack": edge("Tell Operator?"),
    "Tell Operator?": branch("Send Command Ack"),
    "Record Inbound": edge("Detect Positive Signal"),
    "Detect Positive Signal": edge("Build Notification"),
    "Build Notification": edge("Notify Operator?"),
    "Notify Operator?": branch("Notify Operator"),
}

# Record Inbound must be reachable ONLY from the two not-an-operator-command
# branches -- never straight from Classify Inbound, which is the wiring the
# hazard in Section 13 described.
_into_record = sorted(src for src, outs in mailwatch_connections.items()
                      for br in outs["main"] for e in br if e["node"] == "Record Inbound")
assert _into_record == ["Command Shaped?", "Operator Mail?"], (
    "Record Inbound is reached from %r. It must be reached only after the operator-command fork, or the "
    "operator's own \"no\" can blocklist a prospect (Section 9, Workflow 7)." % _into_record)
assert mailwatch_connections["Command Shaped?"]["main"][1] == [{"node": "Record Inbound", "type": "main", "index": 0}]
assert mailwatch_connections["Operator Mail?"]["main"][1] == [{"node": "Record Inbound", "type": "main", "index": 0}]

# ---------------------------------------------------------------------------
# Workflow: Follow-Ups
# ---------------------------------------------------------------------------

# A template follow-up costs nothing; the batch is bounded anyway (build rule 5),
# and Send's warm-up ceiling caps what goes out a day.
FOLLOWUP_CONFIG = {"now_override": "", "follow_up_days": FOLLOW_UP_DAYS, "max_follow_ups": MAX_FOLLOW_UPS,
                   "batch_size": 10}
FOLLOWUP_TRIGGER = "Every 30 Minutes"

followup_nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
     "name": FOLLOWUP_TRIGGER, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": [-880, 40],
     "notes": ("Queue-driven: a missed run just means the next one finds more due (Section 7). Every 30 minutes, "
               "not every 6 hours: the host is often up for only a few hours, and n8n's schedule trigger skips an "
               "N-hour tick whose clock hour is less than N hours after the last run's clock hour -- it compares "
               "hours of the day, not elapsed time. On 2026-10-02 that skipped the only tick in 9 days that found "
               "follow-ups due. A 30-minute interval never enters that check (build guard below).")},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-880, 220]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "nowoverride", "name": "now_override", "value": FOLLOWUP_CONFIG["now_override"], "type": "string"},
            {"id": "days", "name": "follow_up_days", "value": FOLLOW_UP_DAYS, "type": "number"},
            {"id": "max", "name": "max_follow_ups", "value": MAX_FOLLOW_UPS, "type": "number"},
            {"id": "batch", "name": "batch_size", "value": FOLLOWUP_CONFIG["batch_size"], "type": "number"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-660, 130],
        "notes": ("follow_up_days=%d and max_follow_ups=%d are parsed out of Section 9 at build time. "
                  "now_override must stay empty (dry-run only)." % (FOLLOW_UP_DAYS, MAX_FOLLOW_UPS)),
    },
    pg_node("Find Due Follow-Ups", FOLLOWUP_DUE_SQL,
            "={{ [$json.now_override, $json.follow_up_days, $json.max_follow_ups, $json.batch_size] }}",
            [-440, 130],
            "CRO leads at 'sent', no reply, no bounce, not blocklisted, quiet for %d days: the next follow-up, or "
            "'lost' once %d have been used." % (FOLLOW_UP_DAYS, MAX_FOLLOW_UPS)),
    code_node("Build Follow-Up", FOLLOWUP_JS, "runOnceForAllItems", [-220, 130],
              "The fixed follow-up templates (Section 9, Workflow 6, LOCKED wording, approved 2026-10-19), written "
              "by drafting's own template functions (code_template.js above its 'Node body' marker, embedded "
              "verbatim): the greeting rules, the cleaned company name, #1 closing with the lead's arm's close "
              "(lead_id even A, odd B), Re: the first subject and the first email quoted. No model call. Then the "
              "same gate as a first touch: approved unless there is no verified deliverable address, no Send "
              "clock or a blocklisted domain. A mark-lost row carries no draft."),
    pg_node("Write Follow-Up", FOLLOWUP_WRITE_SQL, "={{ [JSON.stringify($json.payload)] }}", [0, 130],
            "Into drafts as 'pending' with hold_reason -- the exceptions queue -- or approved by this workflow "
            "when the gate passed it (the table re-checks, migration 020). Or the lead marked lost."),
]

followup_connections = {
    FOLLOWUP_TRIGGER: edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Find Due Follow-Ups"),
    "Find Due Follow-Ups": edge("Build Follow-Up"),
    "Build Follow-Up": edge("Write Follow-Up"),
}

# A follow-up reaches the write only through Build Follow-Up's gate, and no node
# in this workflow calls a model or carries the credential that could.
_into_write = sorted(src for src, outs in followup_connections.items()
                     for br in outs["main"] for e in br if e["node"] == "Write Follow-Up")
assert _into_write == ["Build Follow-Up"], "something reaches Write Follow-Up without Build Follow-Up: %r" % _into_write
for _n in followup_nodes:
    assert "anthropicApi" not in json.dumps(_n.get("credentials", {})) and "api.anthropic.com" not in json.dumps(
        _n.get("parameters", {})), (
        "%s calls a model. Since 2026-10-19 a follow-up is a fixed template (Section 9, Workflow 6)." % _n["name"])

# ---------------------------------------------------------------------------
# Workflow: IMAP Health
# ---------------------------------------------------------------------------


health_nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": HEALTH_INTERVAL_MIN}]}},
     "name": "Every %d Minutes" % HEALTH_INTERVAL_MIN, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
     "position": [-1100, 40],
     "notes": ("Section 9: the health check runs every %d minutes. Activation is a UI Publish action, never the "
               "CLI (Section 3). While the host sleeps nothing runs -- this included; mail that lands then is "
               "recorded when Mailbox Watch reconnects." % HEALTH_INTERVAL_MIN)},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-1100, 220]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "checker", "name": "checker_url", "value": HEALTH_CONFIG["checker_url"], "type": "string"},
            {"id": "grace", "name": "grace_min", "value": HEALTH_CONFIG["grace_min"], "type": "number"},
            {"id": "confirm", "name": "confirm_after", "value": HEALTH_CONFIG["confirm_after"], "type": "number"},
            {"id": "remind", "name": "remind_hours", "value": HEALTH_CONFIG["remind_hours"], "type": "number"},
            {"id": "blockalert", "name": "block_alert_min", "value": HEALTH_CONFIG["block_alert_min"],
             "type": "number"},
            {"id": "blockmin", "name": "block_min", "value": HEALTH_BLOCK_MIN, "type": "number"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, 130],
        "notes": ("grace_min: how long a message may sit in INBOX or Sent unrecorded before it counts as missed "
                  "(the triggers record within seconds). confirm_after: consecutive failing checks before an "
                  "alert -- a host waking can tick this before Mailbox Watch reconnects. remind_hours: repeat "
                  "while it lasts. checker_url: the imap-health service (docker-compose.yml). block_alert_min: "
                  "how long Send may be blocked by sent-mirror-behind before send-blocked alerts (at once, no "
                  "second check); block_min is that plus Send's own %d-minute mirror grace (code_decide.js)."
                  % SEND_MIRROR_GRACE_MIN),
    },
    http_get_node("Check IMAP", "={{ $json.checker_url }}", 150000, [-660, 130],
                  "imap_preflight.py -- the same connection logic, unchanged -- run by the imap-health service: "
                  "a fresh read-only IMAP session, plus the Message-IDs of everything that landed in INBOX and "
                  "Sent in the last 48 hours. The n8n image has no Python, hence the service."),
    pg_node("Load Health State", HEALTH_LOAD_SQL,
            "={{ [JSON.stringify({ inbox: $json.inbox || [], sent: $json.sent || [], "
            "grace_min: $('Config').first().json.grace_min, block_min: $('Config').first().json.block_min, "
            "listed: $json.ok === true && Array.isArray($json.sent), since: $json.since || null })] }}",
            [-440, 130],
            "Those Message-IDs against inbound_messages and mailbox_sent: anything that landed more than "
            "grace_min ago with no row was MISSED -- the proof a login alone cannot give that Mailbox Watch is "
            "still listening. Plus the previous check's state and the operator's address (settings table)."),
    code_node("Assess Health", HEALTH_JS, "runOnceForAllItems", [-220, 130],
              "Problems: checker-unreachable, imap-failed, inbox-missed, sent-missed, sent-mismatch, "
              "send-blocked. Alert after confirm_after consecutive failing checks (send-blocked: at once), remind "
              "every remind_hours, alert again if the problem changes, one email when it clears."),
    if_node("Alert?", "notify", "={{ $json.notify }}", [0, 130],
            "Only when there is something to say AND the settings table holds an operator address."),
    email_node("Send Alert", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}", [220, 40],
               "To the operator's own inbox, never the outreach mailbox. Sent only to that address, so it counts "
               "toward no warm-up ceiling (Section 9)."),
    pg_node("Record Health", HEALTH_RECORD_SQL,
            "={{ [JSON.stringify($('Assess Health').first().json.state), JSON.stringify($json)] }}", [440, 130],
            "Every check into mailbox_health. After the alert on purpose: an alert counts as sent only when SMTP "
            "accepted it, so a failed one is retried on the next check."),
]

health_connections = {
    "Every %d Minutes" % HEALTH_INTERVAL_MIN: edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Check IMAP"),
    "Check IMAP": edge("Load Health State"),
    "Load Health State": edge("Assess Health"),
    "Assess Health": edge("Alert?"),
    "Alert?": branch("Send Alert", "Record Health"),
    "Send Alert": edge("Record Health"),
}

# ---------------------------------------------------------------------------
# Workflow: Daily Digest (migration 014)
# ---------------------------------------------------------------------------

# The first tick at or after this hour on the operator's clock: before any
# recipient's business hours open (India, the earliest, opens 08:30 PKT), so
# the operator can reject an overnight auto-approval before it goes out.
# held_cap: at most this many held emails listed one by one with a code
# (migration 028); the rest are counted, "+N more".
DIGEST_CONFIG = {"now_override": "", "digest_hour": 8, "held_cap": 15}
DIGEST_TRIGGER = "Every 30 Minutes"

digest_nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
     "name": DIGEST_TRIGGER, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": [-1100, 40],
     "notes": ("Every 30 minutes, sending at most once per operator day, at the first tick at or after digest_hour. "
               "Not one daily tick: the host is often asleep, and n8n's day/hour schedules gate on the clock value of "
               "the last run (Follow-Ups, 2026-10-02). A digest that could not go out today goes at the next tick.")},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-1100, 220]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "nowoverride", "name": "now_override", "value": DIGEST_CONFIG["now_override"], "type": "string"},
            {"id": "hour", "name": "digest_hour", "value": DIGEST_CONFIG["digest_hour"], "type": "number"},
            {"id": "heldcap", "name": "held_cap", "value": DIGEST_CONFIG["held_cap"], "type": "number"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, 130],
        "notes": ("digest_hour: the operator's hour (%s) from which today's digest is due. held_cap: at most this "
                  "many held emails listed with a code. now_override must stay empty (dry-run only)." % SENDER_ZONE),
    },
    pg_node("Load Digest", DIGEST_LOAD_SQL, "={{ [$json.now_override, $json.digest_hour, $json.held_cap] }}",
            [-660, 130],
            "One snapshot: drafts auto-approved and emails sent since the last digest, and every pending draft "
            "with its hold_reason and its class -- the exceptions queue. Plus the operator's address and the flag. "
            "On the tick that actually sends (hence digest_hour here too), a held EMAIL whose hold a person can "
            "decide (hold_needs_person, migration 028) gets a one-time approval code, at most held_cap of them, "
            "and every other open email-hold code is withdrawn (Workflow 7)."),
    code_node("Build Digest", DIGEST_JS, "runOnceForAllItems", [-440, 130],
              "Due once per operator day from digest_hour, if the settings table holds an operator address. The "
              "plain-text digest: AUTO-APPROVED, SENT, HELD (counts per reason; one line and a code only for a "
              "hold a person can decide; a line for any hold reason never seen before)."),
    if_node("Send Digest?", "send", "={{ $json.send }}", [-220, 130],
            "False ends the tick; Build Digest's `reason` says why (already sent today, before the hour, no address)."),
    email_node("Send Digest", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}", [0, 40],
               "To the operator's own inbox, never the outreach mailbox. Sent only to that address, so it counts "
               "toward no warm-up ceiling (Section 9)."),
    pg_node("Record Digest", DIGEST_RECORD_SQL,
            "={{ [JSON.stringify($('Build Digest').first().json.record), JSON.stringify($json)] }}", [220, 40],
            "Recorded only if SMTP accepted the digest; a failed one is sent again on the next tick."),
]

digest_connections = {
    DIGEST_TRIGGER: edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Load Digest"),
    "Load Digest": edge("Build Digest"),
    "Build Digest": edge("Send Digest?"),
    "Send Digest?": branch("Send Digest"),
    "Send Digest": edge("Record Digest"),
}

# ---------------------------------------------------------------------------
# Workflow: Reply Assistant (Section 9, Workflow 7, migrations 017 + 018)
# ---------------------------------------------------------------------------
#
# Two lanes off one trigger. The drafting lane answers prospect messages; the
# reminder lane nudges the operator about any code still open. Both are
# queue-driven, so a missed run only means the next one finds more (Section 7).
#
# Every reply costs a paid Claude call, so the batch is bounded like Workflow
# 4's. batch_size is small on purpose: a reply is rare and the operator reads
# each one, so there is no value in drafting ten at once.
REPLY_CONFIG = {"now_override": "", "batch_size": 5, "remind_hours": 4}
REPLY_TRIGGER = "Every 30 Minutes"

reply_nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
     "name": REPLY_TRIGGER, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": [-1100, 40],
     "notes": ("Every 30 minutes, queue-driven both ways: an unanswered prospect message and an unanswered "
               "code are both still there on the next tick (Section 7). Not an hours interval -- n8n gates "
               "those on the clock value of the last run and skips ticks on a host that sleeps (Follow-Ups, "
               "2026-10-02; the build refuses one).")},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-1100, 320]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "nowoverride", "name": "now_override", "value": REPLY_CONFIG["now_override"], "type": "string"},
            {"id": "batch", "name": "batch_size", "value": REPLY_CONFIG["batch_size"], "type": "number"},
            {"id": "remind", "name": "remind_hours", "value": REPLY_CONFIG["remind_hours"], "type": "number"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, 180],
        "notes": ("batch_size: prospect messages answered per run, each one a paid call. remind_hours: how "
                  "long an unanswered one-time code waits before the operator is nudged, and between "
                  "nudges (Section 9, Workflow 7). now_override must stay empty (dry-run only)."),
    },
    pg_node("Find Replies To Answer", REPLY_QUEUE_SQL, "={{ [$json.now_override, $json.batch_size] }}",
            [-660, 40],
            "Read-only. Every inbound message classified 'reply', matched to a lead, with no reply_approvals "
            "row against its Message-ID -- so one drafted reply per prospect MESSAGE, for ever. A rejected "
            "reply is never redrafted (delete its row to ask for another); a prospect who writes again gets "
            "a new answer. Blocklisted either way is skipped before any model call."),
    code_node("Build Reply", REPLY_JS, "runOnceForAllItems", [-440, 40],
              "The request: their message, the thread as sent, their enrichment record with its boundary "
              "sentences, the confirmed claims and how we found them -- and nothing else. The five topics "
              "nothing we have confirmed can settle (pricing, integrations, languages, security, timelines) "
              "are detected in THEIR text here, so the model is told to defer them rather than tagged "
              "afterwards for having guessed."),
    {
        "parameters": {
            "method": "POST",
            "url": "https://api.anthropic.com/v1/messages",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "anthropicApi",
            "sendHeaders": True,
            "headerParameters": {"parameters": [{"name": "anthropic-version", "value": "2023-06-01"}]},
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": "={{ JSON.stringify($json.request) }}",
            "options": {"timeout": 300000},
        },
        "name": "Claude Reply", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": [-220, 40],
        "credentials": ANTHROPIC_CRED, "onError": "continueRegularOutput", "retryOnFail": True, "maxTries": 2,
        "waitBetweenTries": 5000,
        "notes": ("%s through the Anthropic Messages API, effort %s (Section 3) -- the drafting model, with "
                  "the drafting node's request parameters and its prompt caching. The key is the n8n "
                  "credential %s, never in this JSON. A failed call writes nothing and the message is queued "
                  "again next run: no fallback to the local model (skill section 6). This is the ONLY model "
                  "call in the reply path -- a reply is never claim-checked, because the operator reads every "
                  "one." % (DRAFT_MODEL, DRAFT_EFFORT, ANTHROPIC_CRED["anthropicApi"]["id"])),
    },
    code_node("Assemble Reply", REPLY_ASSEMBLE_JS, "runOnceForEachItem", [0, 40],
              "Drafting's own claim rules (code_assemble.js above its 'Node body' marker, embedded verbatim) "
              "plus the reply's: 40-120 words, one next step, the one-URL cap, no \"two CROs\" line and never "
              "Vertex Clinical Research as a CRO, and a deferral sentence for every topic they raised. "
              "Violations tag the variant; the operator reads the tags in the review email. The greeting, the "
              "signature and their quoted message are appended here, never generated."),
    {
        "parameters": {"conditions": boolean_condition("writable", "={{ $json.write }}"), "options": {}},
        "name": "Drop Failed Generations", "type": "n8n-nodes-base.filter", "typeVersion": 2.2,
        "position": [220, 40],
        "notes": "A failed Claude call writes nothing; the message is queued again on the next run.",
    },
    pg_node("Write Reply Draft & Issue Code", REPLY_WRITE_SQL, "={{ [JSON.stringify($json.payload)] }}",
            [440, 40],
            "The draft into `drafts` as PENDING -- a reply is never auto-approved, and migration 018 refuses "
            "one on the table too -- and its one-time code from reply_approval_issue(), the only thing that "
            "knows to reuse an open code and reap a dead one. hold_reason names the waiting command, so the "
            "daily digest lists it like any other held draft."),
    code_node("Build Review Email", REPLY_REVIEW_JS, "runOnceForEachItem", [660, 40],
              "What they wrote, the exact bytes that would be sent, what the reply does NOT answer and why, "
              "the rule tags, and the three commands with the code. Built from what the database holds, not "
              "from what the drafter proposed."),
    if_node("Review Email?", "review", "={{ $json.notify }}", [880, 40],
            "Only with a draft written, a code issued and an operator address in `settings`. No address, no "
            "review email -- and the draft stays pending, which is the safe end of that."),
    email_node("Send Review Email", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}",
               [1100, -60],
               "To the operator's own inbox, never the outreach mailbox. Sent only to that address, so it "
               "counts toward no warm-up ceiling (Section 9)."),
    pg_node("Record Review Sent", REMINDER_STAMP_SQL,
            "={{ [JSON.stringify($('Build Review Email').item.json.record), JSON.stringify($json)] }}",
            [1320, -60],
            "Stamps reply_approvals.reminded_at -- 'the operator has been told' -- and only once SMTP "
            "accepted it. A review email that could not go out leaves it NULL, which the reminder lane reads "
            "as due at once rather than in four hours."),
    pg_node("Find Due Reminders", REMINDER_DUE_SQL, "={{ [$json.now_override, $json.remind_hours] }}",
            [-660, 420],
            "Read-only. Every unused, unexpired code whose draft is still pending and whose operator has not "
            "been told in remind_hours -- or at all, which is the self-heal for a review email or a digest "
            "SMTP refused. Both kinds: a drafted reply, and an email the claim check held after its repairs."),
    code_node("Build Reminder", REPLY_REMIND_JS, "runOnceForEachItem", [-440, 420],
              "Short: what is waiting, how long the code has left, the draft itself, and the three commands."),
    if_node("Remind?", "remind", "={{ $json.notify }}", [-220, 420],
            "Only with an operator address in `settings`."),
    email_node("Send Reminder", "={{ $json.notify_to }}", "={{ $json.subject }}", "={{ $json.text }}",
               [0, 420],
               "To the operator's own inbox. Sent only to that address, so it uses no warm-up slot."),
    pg_node("Record Reminder", REMINDER_STAMP_SQL,
            "={{ [JSON.stringify($('Build Reminder').item.json.record), JSON.stringify($json)] }}",
            [220, 420],
            "The same statement Record Review Sent runs, so 'the operator has been told about this code' can "
            "only mean one thing. Stamped only once SMTP accepted the reminder."),
]

reply_connections = {
    REPLY_TRIGGER: edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Find Replies To Answer", "Find Due Reminders"),
    "Find Replies To Answer": edge("Build Reply"),
    "Build Reply": edge("Claude Reply"),
    "Claude Reply": edge("Assemble Reply"),
    "Assemble Reply": edge("Drop Failed Generations"),
    "Drop Failed Generations": edge("Write Reply Draft & Issue Code"),
    "Write Reply Draft & Issue Code": edge("Build Review Email"),
    "Build Review Email": edge("Review Email?"),
    "Review Email?": branch("Send Review Email"),
    "Send Review Email": edge("Record Review Sent"),
    "Find Due Reminders": edge("Build Reminder"),
    "Build Reminder": edge("Remind?"),
    "Remind?": branch("Send Reminder"),
    "Send Reminder": edge("Record Reminder"),
}

# Nothing in this workflow may approve a draft: the operator's one-time code is
# the only way a reply becomes sendable (migration 018 enforces it on the table
# as well). A gate or a claim-check node here would be that rule being quietly
# dropped.
for _n in reply_nodes:
    assert _n["name"] not in ("Approval Gate", "Apply Claim Check"), (
        "the Reply Assistant has grown an approval gate. A reply is approved by the operator's code and by "
        "nothing else (Section 9, Workflow 7).")
assert "status = 'approved'" not in REPLY_WRITE_SQL and "'approved'" not in REPLY_WRITE_SQL, (
    "Write Reply Draft can approve a draft. It must write 'pending' only.")

# ---------------------------------------------------------------------------
# Workflow: Send Reply (Section 9, Workflow 7)
# ---------------------------------------------------------------------------
#
# A separate lane from Send, deliberately: the cold path keeps its ceiling, its
# business hours, its pacing and its Send Email node, and nothing here can
# change any of that. What this lane has that the cold one cannot is the two
# threading headers -- the installed Send Email node builds nodemailer's
# mailOptions from a fixed field set with no headers option (read 2026-10-09;
# smtp_send_server.py has the quotation), so a reply submits through the
# smtp-send sidecar instead.
SENDREPLY_CONFIG = {"now_override": "", "send_url": "http://%s:%s/send" % ("smtp-send", 8766)}
SENDREPLY_TRIGGER = "Every 10 Minutes"

_smtp_send_py = js("smtp_send_server.py")
_smtp_port = re.search(r"^PORT = (\d+)$", _smtp_send_py, re.M)
assert _smtp_port, "PORT not found in smtp_send_server.py"
SENDREPLY_CONFIG["send_url"] = "http://smtp-send:%s/send" % _smtp_port.group(1)

sendreply_nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 10}]}},
     "name": SENDREPLY_TRIGGER, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
     "position": [-1100, 40],
     "notes": ("Every 10 minutes, like Send. There is no business-hours filter and no pacing here -- a reply "
               "goes out as soon as the operator has approved it (Section 9, Workflow 7) -- so this interval "
               "is just how long an approved reply may wait.")},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-1100, 220]},
    {
        "parameters": {"assignments": {"assignments": [
            {"id": "nowoverride", "name": "now_override", "value": SENDREPLY_CONFIG["now_override"],
             "type": "string"},
            {"id": "sendurl", "name": "send_url", "value": SENDREPLY_CONFIG["send_url"], "type": "string"},
        ]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-880, 130],
        "notes": ("send_url: the smtp-send service in docker-compose.yml, which is the only sender in this "
                  "project that can set In-Reply-To and References. now_override must stay empty "
                  "(dry-run only)."),
    },
    pg_node("Load Reply Send State", REPLY_SEND_STATE_SQL, "={{ [$json.now_override] }}", [-660, 130],
            "Every approved `reply/` draft with what each guard needs: the used approval code and its "
            "outcome, the address that wrote to us, the thread headers, and both blocklist checks. No "
            "warm-up history and no clock table -- a reply skips the ceiling and business hours."),
    code_node("Decide Reply Send", REPLY_DECIDE_JS, "runOnceForAllItems", [-440, 130],
              "The per-draft checks, and the threading headers built from what the database really holds "
              "(migration 017), falling back to the Message-IDs it does have rather than inventing a chain. "
              "Emits exactly one item: send true with one payload, or send false with the reason."),
    if_node("Send Now?", "send", "={{ $json.send }}", [-220, 130],
            "False ends the tick. The reason is in Decide Reply Send's output for anyone reading the "
            "execution."),
    pg_node("Claim Send", REPLY_CLAIM_SQL, "={{ [JSON.stringify($json.payload)] }}", [0, 40],
            "The last line of defence: the variant, the approval code and its outcome, the unchanged body, "
            "the replied lead, the address that wrote and both blocklists, re-checked in one statement -- and "
            "the draft flipped to 'sent' with a claim row BEFORE the SMTP call (at-most-once). Named as Send "
            "names it, because Check SMTP Result is the same file."),
    if_node("Claimed?", "claimed", "={{ $json.claimed }}", [220, 40],
            "False means the draft, the code or the recipient changed between Decide and Claim. Nothing is "
            "sent."),
    http_post_node("Send Reply", "={{ $('Config').first().json.send_url }}",
                   "={{ JSON.stringify({ to: $json.to_addr, subject: $json.subject, text: $json.body, "
                   "in_reply_to: $json.in_reply_to, references: $json.references }) }}", 120000, [440, -60],
                   "The smtp-send sidecar: one SMTP submission carrying In-Reply-To and References, which "
                   "n8n's Send Email node cannot set. It answers in nodemailer's own shape, so Check SMTP "
                   "Result classifies a failure exactly as it does on the cold path. No retry: a timeout "
                   "after the server accepted would send twice."),
    code_node("Check SMTP Result", CHECK_JS, "runOnceForEachItem", [660, -60],
              "The same file the cold path runs. ok -> confirm. account failure (auth, TLS, DNS, 4xx) -> back "
              "to approved, retried next tick. recipient failure (5xx on the address) -> back to pending, "
              "tagged +smtp-rejected, for a human."),
    if_node("Sent OK?", "ok", "={{ $json.ok }}", [880, -60], "Accepted by the server, with a Message-ID."),
    pg_node("Confirm Send", CONFIRM_SQL, "={{ [JSON.stringify($json.payload)] }}", [1100, -140],
            "The same statement the cold path runs: Message-ID onto the claim and the send into "
            "mailbox_sent. The lead stays 'replied' -- that statement only advances a draft/approved lead -- "
            "and the reply does count in the Sent mirror afterwards, because it is external mail."),
    pg_node("Revert Claim", REVERT_SQL, "={{ [JSON.stringify($json.payload)] }}", [1100, 40],
            "Nothing went out: the claim is removed and the draft handed back. A recipient refusal lands it "
            "pending with +smtp-rejected, where the operator can see it."),
]

sendreply_connections = {
    SENDREPLY_TRIGGER: edge("Config"),
    "Manual Trigger": edge("Config"),
    "Config": edge("Load Reply Send State"),
    "Load Reply Send State": edge("Decide Reply Send"),
    "Decide Reply Send": edge("Send Now?"),
    "Send Now?": branch("Claim Send"),
    "Claim Send": edge("Claimed?"),
    "Claimed?": branch("Send Reply"),
    "Send Reply": edge("Check SMTP Result"),
    "Check SMTP Result": edge("Sent OK?"),
    "Sent OK?": branch("Confirm Send", "Revert Claim"),
}

# The sidecar must be what docker-compose.yml actually runs, reachable only on
# the compose network: it holds the mailbox password and can send mail, with no
# authentication of its own.
_svc = re.search(r"^  smtp-send:\n((?:    .*\n|[ \t]*\n)+)", COMPOSE_TEXT, re.M)
assert _svc, ("Send Reply posts to %s, but docker-compose.yml has no 'smtp-send' service."
              % SENDREPLY_CONFIG["send_url"])
assert "smtp_send_server.py" in _svc.group(1), (
    "the smtp-send service in docker-compose.yml does not run smtp_send_server.py")
assert not re.search(r"^    ports:", _svc.group(1), re.M), (
    "the smtp-send service publishes a port. It can send mail as the outreach mailbox and has no "
    "authentication -- keep it on the compose network only.")
assert "NOVASCOUT_MAILBOX_PASSWORD" in _svc.group(1) and "ANTHROPIC_API_KEY" not in _svc.group(1), (
    "the smtp-send service's environment is not the mailbox's SMTP settings alone")
# It may only ever send as the mailbox itself.
assert "is not this mailbox" in _smtp_send_py, (
    "smtp_send_server.py no longer refuses a From that is not the configured mailbox")

# The Load Health State payload is built in an expression: every field its SQL
# reads must be put there.
for _f in _sql_payload_reads(HEALTH_LOAD_SQL):
    assert re.search(r"\b%s:" % _f, [n for n in health_nodes if n["name"] == "Load Health State"][0]
                     ["parameters"]["options"]["queryReplacement"]), (
        "Load Health State reads $1->'%s', but its payload expression never sets it." % _f)

# The checker must be what docker-compose.yml actually runs, reachable only on
# the compose network: it logs in to the mailbox on every request, unauthenticated.
_svc = re.search(r"^  %s:\n((?:    .*\n|[ \t]*\n)+)" % re.escape(HEALTH_CHECKER_SERVICE), COMPOSE_TEXT, re.M)
assert _svc, (
    "IMAP Health calls %s, but docker-compose.yml has no '%s' service." % (HEALTH_CONFIG["checker_url"],
                                                                          HEALTH_CHECKER_SERVICE))
assert "imap_health_server.py" in _svc.group(1), (
    "the %s service in docker-compose.yml does not run imap_health_server.py" % HEALTH_CHECKER_SERVICE)
assert not re.search(r"^    ports:", _svc.group(1), re.M), (
    "the %s service publishes a port. It logs in to the mailbox on every request, unauthenticated -- keep it "
    "on the compose network only." % HEALTH_CHECKER_SERVICE)
assert 15 <= HEALTH_INTERVAL_MIN <= 30, (
    "Section 9 says the health check runs every %d minutes; it is meant to run every 15-30 minutes -- often "
    "enough to catch a dead Inbox trigger within the hour, rarely enough not to hammer the mailbox with "
    "logins." % HEALTH_INTERVAL_MIN)


# ---------------------------------------------------------------------------
# Structural guards on the shipped workflows
# ---------------------------------------------------------------------------

def _config_values(nodes):
    cfg = [n for n in nodes if n["name"] == "Config"][0]
    return {a["name"]: a["value"] for a in cfg["parameters"]["assignments"]["assignments"]}


for _nodes in (send_nodes, mailwatch_nodes, followup_nodes, health_nodes, digest_nodes, reply_nodes,
               sendreply_nodes):
    for _n in _nodes:
        if _n["type"] == "n8n-nodes-base.emailSend":
            p = _n["parameters"]
            assert p["options"].get("appendAttribution") is False, (
                "%s would append n8n's attribution line and link to every email." % _n["name"])
            assert p["emailFormat"] == "text" and "html" not in p, (
                "%s is not plain text. Section 5: 'Plain text only. No HTML'." % _n["name"])
            assert not _n.get("retryOnFail"), (
                "%s retries on failure. An SMTP timeout after the server accepted would send twice." % _n["name"])
        if _n["type"] == "n8n-nodes-base.emailReadImap":
            assert _n["parameters"]["postProcessAction"] == "nothing", (
                "%s would change the mailbox the operator reads." % _n["name"])
        # n8n 2.35.7's Schedule Trigger (GenericFunctions.js recurrenceCheck) gates
        # an hours, days or weeks interval > 1 on the CLOCK VALUE of the last run
        # -- (hour - lastHour + 24) % 24 >= N -- not on elapsed time, and keeps
        # that value across restarts in staticData. On a host that is up a few
        # hours at a time, a tick that lands on the same clock hour as a run days
        # earlier reads as "0 hours since" and is skipped: Follow-Ups' "Every 6
        # Hours" stored hour 0 on 2026-09-23 and skipped its only tick in 9 days,
        # at 00:00 PKT on 2026-10-02, with leads due. (Minutes and months are
        # counted absolutely in that function, so they are safe.)
        if _n["type"] == "n8n-nodes-base.scheduleTrigger":
            for _iv in _n["parameters"]["rule"]["interval"]:
                _field = _iv.get("field")
                # Added 2026-10-07: a FIXED SLOT is the other half of this. An
                # interval of 1 passes the clock-value test above, but
                # `days`/1 + triggerAtHour compiles to one cron a day at that
                # hour and nothing else -- which is how Ingestion came to fire
                # at 23:00 PKT on a laptop that is off at night, and mostly
                # never fired at all (Section 7's idempotency rule).
                for _pin in ("triggerAtHour", "triggerAtDay", "triggerAtDayOfMonth", "triggerAtMinute"):
                    assert _pin not in _iv, (
                        "%s: schedule %r pins %s, so it has one moment a day (or a week) to fire in. "
                        "The host is off at night; Section 7: 'No workflow may assume its schedule "
                        "fired.'" % (_n["name"], _iv, _pin))
                _ok = not (_field in ("hours", "days", "weeks") and int(_iv.get(_field + "Interval", 1)) > 1)
                assert _ok, (
                    "%s: schedule %r enters n8n's recurrenceCheck on a clock value (hour of day, day of year), "
                    "not elapsed time -- on a host that sleeps, a due tick is silently skipped (Follow-Ups, "
                    "2026-10-02). Use a minutes interval, or an interval of 1." % (_n["name"], _iv))

_cfg = _config_values(send_nodes)
assert _cfg["now_override"] == "", "the shipped Send workflow has a clock override set"
assert _cfg["min_gap_min"] > 0 and 0 < _cfg["send_probability"] < 1, (
    "the shipped Send workflow has pacing switched off -- Section 5 wants irregular intervals")
_cfg = _config_values(followup_nodes)
assert _cfg["now_override"] == "", "the shipped Follow-Ups workflow has a clock override set"
assert (_cfg["follow_up_days"], _cfg["max_follow_ups"]) == (FOLLOW_UP_DAYS, MAX_FOLLOW_UPS)
_cfg = _config_values(digest_nodes)
assert _cfg["now_override"] == "", "the shipped Daily Digest workflow has a clock override set"
assert 0 <= _cfg["digest_hour"] <= 23, "digest_hour is an hour of the operator's day"
_cfg = _config_values(reply_nodes)
assert _cfg["now_override"] == "", "the shipped Reply Assistant workflow has a clock override set"
assert _cfg["batch_size"] >= 1 and _cfg["remind_hours"] >= 1, (
    "the shipped Reply Assistant has its batch or its reminder switched off: %r" % _cfg)
assert _cfg["remind_hours"] == 4, (
    "Section 9, Workflow 7 says the operator is reminded after 4 hours; Config says %r"
    % _cfg["remind_hours"])
_cfg = _config_values(sendreply_nodes)
assert _cfg["now_override"] == "", "the shipped Send Reply workflow has a clock override set"
assert _cfg["send_url"] == SENDREPLY_CONFIG["send_url"] and _cfg["send_url"].startswith("http://smtp-send:"), (
    "the shipped Send Reply workflow does not post to the smtp-send service: %r" % _cfg["send_url"])
_cfg = _config_values(health_nodes)
assert set(_cfg) == HEALTH_CONFIG_FIELDS and _cfg["checker_url"] == HEALTH_CONFIG["checker_url"], (
    "the shipped IMAP Health Config is not what the build asserts against: %r" % _cfg)
assert _cfg["confirm_after"] >= 2, (
    "IMAP Health would alert on a single failing check. A host waking from sleep can tick it before Mailbox "
    "Watch reconnects (Section 9) -- that is a false alarm on every wake.")


def workflow(wid, name, nodes, connections):
    return {"id": wid, "name": name, "nodes": nodes, "connections": connections, "active": False,
            "settings": {"executionOrder": "v1"}, "pinData": {}}


SHIPPED = [
    ("send.json", workflow("send0001", "Send & Track - Send", send_nodes, send_connections)),
    ("mailbox-watch.json", workflow("mailwatch0001", "Send & Track - Mailbox Watch", mailwatch_nodes, mailwatch_connections)),
    ("follow-ups.json", workflow("followup0001", "Send & Track - Follow-Ups", followup_nodes, followup_connections)),
    ("imap-health.json", workflow("imaphealth0001", "Send & Track - IMAP Health", health_nodes, health_connections)),
    ("daily-digest.json", workflow("digest0001", "Send & Track - Daily Digest", digest_nodes, digest_connections)),
    ("reply-assistant.json", workflow("reply0001", "Send & Track - Reply Assistant", reply_nodes,
                                      reply_connections)),
    ("send-reply.json", workflow("sendreply0001", "Send & Track - Send Reply", sendreply_nodes,
                                 sendreply_connections)),
]

# No literal email address in a committed workflow except the sender's own From.
# The operator's notification address -- anyone's -- is runtime data (the
# settings table), and a committed JSON is in git history for good.
ADDRESS_LITERAL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def _strings(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)
    elif isinstance(o, str):
        yield o


LITERAL_ADDRESSES = {}
for _file, _wf in SHIPPED:
    for _n in _wf["nodes"]:
        for _s in _strings(_n):
            for _a in ADDRESS_LITERAL.findall(_s):
                assert _a.lower() == MAILBOX.lower(), (
                    "%s, node %r: literal email address %r. Only the sender's own From address may be baked "
                    "into a committed workflow; the operator's notification address, and anyone else's, is "
                    "read at runtime from the settings table (sync_settings.py)." % (_file, _n["name"], _a))
                LITERAL_ADDRESSES.setdefault(_a, set()).add("%s: %s" % (_file, _n["name"]))

# Every $('Node') a Code node reads must exist in its workflow -- n8n stops the
# execution there, and a renamed trigger is easy to miss.
for _file, _wf in SHIPPED:
    _names = {n["name"] for n in _wf["nodes"]}
    for _n in _wf["nodes"]:
        if _n["type"] == "n8n-nodes-base.code":
            for _ref in re.findall(r"\$\('([^']+)'\)", _n["parameters"]["jsCode"]):
                assert _ref in _names, "%s: %s reads $('%s'), but there is no node named %r" % (
                    _file, _n["name"], _ref, _ref)


def _write(path, wf):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(wf, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


for _file, _wf in SHIPPED:
    _write(os.path.join(OUT_DIR, _file), _wf)


# ---------------------------------------------------------------------------
# Dry-run / test variants
# ---------------------------------------------------------------------------

_DRY_CREDS = {"postgres": PG_DRY, "smtp": SMTP_DRY}
# A Claude call has no side effect outside this machine but its cost: it reaches
# no inbox, so a dry run would keep the real credential. No dry variant carries
# one since 2026-10-19 (the follow-ups stopped calling a model); the Reply
# Assistant, the one workflow that does, has no dry variant (below).
_DRY_KEEPS = {"anthropicApi"}


def dry_variant(wf, wid, name, config_overrides, drop_nodes):
    """The shipped workflow with only: credentials -> scratch DB + SMTP sink,
    Config values, and schedule triggers removed. Proven below."""
    v = copy.deepcopy(wf)
    v["id"], v["name"] = wid, name
    v["nodes"] = [n for n in v["nodes"] if n["name"] not in drop_nodes]
    for n in v["nodes"]:
        for kind in list(n.get("credentials", {})):
            if kind == "imap":
                raise AssertionError("a dry-run variant must never carry the real IMAP credential")
            if kind in _DRY_KEEPS:
                continue
            n["credentials"] = dict(_DRY_CREDS[kind])
        if n["name"] == "Config":
            for a in n["parameters"]["assignments"]["assignments"]:
                if a["name"] in config_overrides:
                    a["value"] = config_overrides[a["name"]]
    v["connections"] = {k: val for k, val in v["connections"].items() if k not in drop_nodes}
    return v


def _node_diff(prod, dry):
    """Every difference between two workflows, as (node, what) pairs."""
    diffs = []
    pn = {n["name"]: n for n in prod["nodes"]}
    dn = {n["name"]: n for n in dry["nodes"]}
    for name in sorted(set(pn) - set(dn)):
        diffs.append((name, "removed"))
    for name in sorted(set(dn) - set(pn)):
        diffs.append((name, "added"))
    for name in sorted(set(pn) & set(dn)):
        a, b = copy.deepcopy(pn[name]), copy.deepcopy(dn[name])
        if a.get("credentials") != b.get("credentials"):
            diffs.append((name, "credentials"))
        a.pop("credentials", None)
        b.pop("credentials", None)
        if name == "Config":
            av = {x["name"]: x["value"] for x in a["parameters"]["assignments"]["assignments"]}
            bv = {x["name"]: x["value"] for x in b["parameters"]["assignments"]["assignments"]}
            for k in sorted(set(av) | set(bv)):
                if av.get(k) != bv.get(k):
                    diffs.append((name, "config:" + k))
            for x in a["parameters"]["assignments"]["assignments"] + b["parameters"]["assignments"]["assignments"]:
                x["value"] = None
        if a != b:
            diffs.append((name, "OTHER"))
    for src in sorted(set(prod["connections"]) | set(dry["connections"])):
        if src in dn and prod["connections"].get(src) != dry["connections"].get(src):
            diffs.append((src, "connections"))
    return diffs


def _fixture_node(name, items, pos):
    src = ("// TEST FIXTURE -- stands in for the IMAP trigger in the test variant only.\n"
           "// Items shaped exactly like the Email Trigger (IMAP) node's 'simple' format.\n"
           "return " + json.dumps([{"json": i} for i in items], ensure_ascii=False, indent=2) + ";\n")
    return code_node(name, src, "runOnceForAllItems", pos, "Test fixture. Never in a shipped workflow.")


VARIANTS = []
if VARIANTS_OUT:
    if not DRYRUN_NOW:
        raise AssertionError("SENDTRACK_VARIANTS_OUT is set but SENDTRACK_DRYRUN_NOW is not -- the dry run "
                             "replays scenarios at a fixed instant.")
    send_wf = SHIPPED[0][1]
    dry_send = dry_variant(send_wf, "send0001dry", "DRY RUN - Send (scratch DB, SMTP sink)",
                           {"now_override": DRYRUN_NOW, "min_gap_min": 0, "send_probability": 1},
                           {"Every 10 Minutes"})
    got = _node_diff(send_wf, dry_send)
    want = sorted([("Every 10 Minutes", "removed"), ("Config", "config:now_override"),
                   ("Config", "config:min_gap_min"), ("Config", "config:send_probability"),
                   ("Check Brake", "credentials"), ("Load Send State", "credentials"),
                   ("Claim Send", "credentials"), ("Send Email", "credentials"), ("Confirm Send", "credentials"),
                   ("Revert Claim", "credentials"), ("Send Brake Alert", "credentials"),
                   ("Record Brake Alert", "credentials")])
    assert sorted(got) == want, (
        "the dry-run Send variant differs from the shipped workflow in more than credentials, Config "
        "and the schedule trigger -- the dry run would not be testing what ships:\n  %r" % sorted(got))
    VARIANTS.append(("send-dryrun.json", dry_send))

    fu_wf = SHIPPED[2][1]
    dry_fu = dry_variant(fu_wf, "followup0001dry", "DRY RUN - Follow-Ups (scratch DB)",
                         {"now_override": DRYRUN_NOW}, {FOLLOWUP_TRIGGER})
    got = _node_diff(fu_wf, dry_fu)
    want = sorted([(FOLLOWUP_TRIGGER, "removed"), ("Config", "config:now_override"),
                   ("Find Due Follow-Ups", "credentials"), ("Write Follow-Up", "credentials")])
    assert sorted(got) == want, "the dry-run Follow-Ups variant drifted: %r" % sorted(got)
    VARIANTS.append(("followups-dryrun.json", dry_fu))

    if FIXTURES:
        fx = json.loads(_read(FIXTURES))
        mw = copy.deepcopy(SHIPPED[1][1])
        imap = {n["name"] for n in mw["nodes"] if n["type"] == "n8n-nodes-base.emailReadImap"}
        assert imap == {"Sent Folder", "Inbox"}, "Mailbox Watch's triggers changed: %r" % sorted(imap)
        # Each fixture takes its trigger's NAME and position, so the shipped
        # connections stand unchanged and Normalise Sent's read of the trigger
        # by name resolves to the fixture's items exactly as it would to the
        # trigger's.
        test_nodes = [n for n in mw["nodes"] if n["name"] not in imap]
        test_nodes += [
            {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger",
             "typeVersion": 1, "position": [-1100, 30]},
            _fixture_node("Sent Folder", fx["sent"], [-880, -100]),
            _fixture_node("Inbox", fx["inbox"], [-880, 160]),
        ]
        conns = dict(mw["connections"])
        conns["Manual Trigger"] = edge("Sent Folder", "Inbox")
        mw_test = dry_variant(dict(mw, nodes=test_nodes, connections=conns), "mailwatch0001t",
                              "TEST - Mailbox Watch (fixtures, scratch DB, SMTP sink)", {}, set())
        shipped_mw = {n["name"]: n for n in SHIPPED[1][1]["nodes"]}
        for n in mw_test["nodes"]:
            if n["name"] in shipped_mw and n["name"] not in imap:
                a, b = copy.deepcopy(shipped_mw[n["name"]]), copy.deepcopy(n)
                a.pop("credentials", None)
                b.pop("credentials", None)
                assert a == b, "the Mailbox Watch test variant changed node %r" % n["name"]
        VARIANTS.append(("mailwatch-test.json", mw_test))

    health_wf = SHIPPED[3][1]
    dry_health = dry_variant(health_wf, "imaphealth0001dry", "DRY RUN - IMAP Health (scratch DB, SMTP sink)", {},
                             {"Every %d Minutes" % HEALTH_INTERVAL_MIN})
    got = _node_diff(health_wf, dry_health)
    want = sorted([("Every %d Minutes" % HEALTH_INTERVAL_MIN, "removed"), ("Load Health State", "credentials"),
                   ("Send Alert", "credentials"), ("Record Health", "credentials")])
    assert sorted(got) == want, "the dry-run IMAP Health variant drifted: %r" % sorted(got)
    VARIANTS.append(("imaphealth-dryrun.json", dry_health))

    # The Sent reconcile alone (2026-10-28): Mailbox Watch's reconcile branch,
    # exactly as shipped, started by hand. Everything else in Mailbox Watch is
    # dropped -- its IMAP triggers carry the real IMAP credential, which no
    # dry-run variant may.
    mw_wf = SHIPPED[1][1]
    _rec = {"Config", "List Sent Folder", "Reconcile Settings", "Plan Sent Reconcile", "Listed?", "Reconcile Sent"}
    _drop = {n["name"] for n in mw_wf["nodes"]} - _rec
    dry_rec = dry_variant(mw_wf, "mailwatch0001rec", "DRY RUN - Mailbox Watch Sent reconcile (scratch DB)", {}, _drop)
    dry_rec["nodes"].append({"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger",
                             "typeVersion": 1, "position": [-1100, -450]})
    dry_rec["connections"]["Manual Trigger"] = edge("Config")
    got = [d for d in _node_diff(mw_wf, dry_rec) if d[1] != "removed"]
    want = sorted([("Manual Trigger", "added"), ("Manual Trigger", "connections"), ("Reconcile Settings", "credentials"),
                   ("Reconcile Sent", "credentials")])
    assert sorted(got) == want, "the dry-run reconcile variant drifted: %r" % sorted(got)
    assert {d[0] for d in _node_diff(mw_wf, dry_rec) if d[1] == "removed"} == _drop
    assert {n["name"] for n in dry_rec["nodes"]} == _rec | {"Manual Trigger"}, (
        "the dry-run reconcile variant drifted: it must hold the reconcile branch and nothing else, has %r"
        % sorted(n["name"] for n in dry_rec["nodes"]))
    VARIANTS.append(("mailwatch-reconcile-dryrun.json", dry_rec))

    digest_wf = SHIPPED[4][1]
    dry_digest = dry_variant(digest_wf, "digest0001dry", "DRY RUN - Daily Digest (scratch DB, SMTP sink)",
                             {"now_override": DRYRUN_NOW}, {DIGEST_TRIGGER})
    got = _node_diff(digest_wf, dry_digest)
    want = sorted([(DIGEST_TRIGGER, "removed"), ("Config", "config:now_override"), ("Load Digest", "credentials"),
                   ("Send Digest", "credentials"), ("Record Digest", "credentials")])
    assert sorted(got) == want, "the dry-run Daily Digest variant drifted: %r" % sorted(got)
    VARIANTS.append(("digest-dryrun.json", dry_digest))

    # Send Reply (Section 9, Workflow 7): the same three kinds of change as
    # every other variant, PLUS the Config send_url -- the "Send Reply" node
    # has no credential of its own to swap (it is an unauthenticated internal
    # HTTP POST), so the only way to keep it off the real smtp-send sidecar
    # is to point Config at a sink instead. Asserted here so that remains the
    # ONLY extra difference: a dry run that silently changed anything else
    # about this lane would not be testing what ships.
    #
    # Deliberately NOT generated: a dry-run variant of the Reply Assistant
    # itself (reply0001). _DRY_KEEPS leaves the Anthropic credential real on
    # every dry variant, so a reply0001 dry run would place a real, billed Claude call --
    # and every scenario this harness proves (operator authentication, the
    # one-time code, the reply send lane's skipped/kept guards) is provable
    # without composing a single reply. Seeding `drafts` and `reply_approvals`
    # directly, as reply_dryrun.py does, is the same principle dryrun.py's own
    # `direct_claim` helper already uses for Claim Send.
    sendreply_wf = SHIPPED[6][1]
    dry_sendreply = dry_variant(sendreply_wf, "sendreply0001dry", "DRY RUN - Send Reply (scratch DB, HTTP sink)",
                                {"now_override": DRYRUN_NOW, "send_url": SENDREPLY_SINK_URL},
                                {SENDREPLY_TRIGGER})
    got = _node_diff(sendreply_wf, dry_sendreply)
    want = sorted([(SENDREPLY_TRIGGER, "removed"), ("Config", "config:now_override"),
                   ("Config", "config:send_url"), ("Load Reply Send State", "credentials"),
                   ("Claim Send", "credentials"), ("Confirm Send", "credentials"),
                   ("Revert Claim", "credentials")])
    assert sorted(got) == want, "the dry-run Send Reply variant drifted: %r" % sorted(got)
    VARIANTS.append(("sendreply-dryrun.json", dry_sendreply))

    for _file, _wf in VARIANTS:
        _write(os.path.join(VARIANTS_OUT, _file), _wf)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

for _file, _wf in SHIPPED:
    print("wrote", os.path.abspath(os.path.join(OUT_DIR, _file)), "(%s)" % _wf["id"])
for _file, _wf in VARIANTS:
    print("wrote", os.path.abspath(os.path.join(VARIANTS_OUT, _file)), "(%s)" % _wf["id"])
print("  warm-up (Section 5): %s" % ", ".join("week %d%s=%d/day" % (w, "+" if i == len(WARMUP) - 1 else "", n)
                                            for i, (w, n) in enumerate(WARMUP)))
print("  sender clock: %s (%+d min) -- the day the ceiling counts" % (SENDER_ZONE, SENDER_OFFSET))
print("  safety brake (Section 9): bounces over %d days > %s%% of sends, or any spam complaint -> send_pauses, "
      "operator alerted, cleared only by the operator" % (BRAKE_DAYS, BRAKE_BOUNCE_PCT))
print("  business-hours clocks (Section 12): %d countries -- %d core, %d extended; every one of the %d the index snapshot includes has one"
      % (len(COUNTRY_CLOCKS), len(CLOCK_CORE), len(COUNTRY_CLOCKS) - len(CLOCK_CORE), len(INDEX_COUNTRIES)))
print("  weekend sending (Section 9): %s are sending days everywhere, 09:00-17:00 local; other statutory "
      "weekend days still send nothing" % ", ".join(["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d]
                                                    for d in WEEKEND_SEND_DAYS))
print("  opt-out keywords (Sections 5+9): %r" % OPT_OUT_KEYWORDS)
print("  follow-ups (Section 9): after %d days, maximum %d; the fixed templates, byte for byte with Section 9, "
      "written and gated by drafting's code_template.js -- no model call" % (FOLLOW_UP_DAYS, MAX_FOLLOW_UPS))
print("  From: %s    own domain: %s" % (FROM_HEADER, OWN_DOMAIN))
print("  identity Send checks on every cold body: %r (no opt-out sentence, no phone)" % SENDER_IDENTITY)
print("  reply signature: %r" % SIGNATURE)
print("  operator notification address: read at runtime from settings.operator_email "
      "(sync_settings.py) -- not baked in")
print("  reply assistant (Section 9, Workflow 7): %d message(s)/run composed by %s (effort %s), %d-%d words, "
      "always PENDING -- approved only by a one-time code from the operator address with SPF+DKIM passing"
      % (REPLY_CONFIG["batch_size"], DRAFT_MODEL, DRAFT_EFFORT,
         _js_int(js("code_reply.js"), "REPLY_MIN_WORDS", "code_reply.js"),
         _js_int(js("code_reply.js"), "REPLY_MAX_WORDS", "code_reply.js")))
print("    codes: NS-XXXXXXXXXX, one use, 48 h (migration 017's CHECK), minted by "
      "reply_approval_issue() (migration 018); operator reminded every %d h while one is open"
      % REPLY_CONFIG["remind_hours"])
print("    never answered, deferred to the operator: %s" % ", ".join(REPLY_TOPICS))
print("    reply send: no warm-up ceiling, no business hours, no pacing; blocklist, approval code, "
      "signature and the one-URL cap all still apply")
print("    threaded through %s -- the installed Send Email node cannot set In-Reply-To/References"
      % SENDREPLY_CONFIG["send_url"])
print("  IMAP health (Section 9): every %d min -> %s; problems %r" % (
    HEALTH_INTERVAL_MIN, HEALTH_CONFIG["checker_url"], HEALTH_PROBLEMS))
print("  literal email addresses in the shipped JSON: %s" % (
    "; ".join("%s (%s)" % (a, ", ".join(sorted(w))) for a, w in sorted(LITERAL_ADDRESSES.items())) or "none"))
