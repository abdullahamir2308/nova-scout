"""The site lock in every sending statement, and migration 040 -- run for real on a scratch copy of the schema.

    python n8n/sendtrack/test_tenant_guards_sql.py

docs/tenancy.md section 6: "Send, Follow-Ups (both), Send Reply, the Reply Assistant and the Daily Digest refuse
to send unless settings.site_state = 'active'; a missing row refuses (fail closed)." test_tenant_guards.js proves
the Decide nodes; this proves the SQL that claims, writes and queues, which is where a mid-tick switch would
matter. The statements are the SHIPPED ones, read out of ../workflows/*.json (Follow-Ups - Research Sites shares
Write Follow-Up byte for byte; the build asserts it). For each of site_state 'active', 'standby' and no row:

    Claim Send                     claims only when active
    Load Send State                hands Decide the six settings it reads (site_state, tenant_kind, opt-out, cap, start)
    Find Due Follow-Ups            finds the due lead only when active
    Write Follow-Up                writes the follow-up, or marks lost, only when active
    Find Replies To Answer         queues the prospect's reply only when active (no model call otherwise)
    Write Reply Draft & Issue Code writes and mints only when active
    Find Due Reminders             reminds only when active
    Load Reply Send State / Claim  Send Reply claims only when active
    Load Digest                    has a row (and issues codes) only when active

And Load Send State's real row, fed to the SHIPPED Decide Send (send.json's jsCode, run in node with the n8n
sandbox's missing globals shadowed), per tenant setting (docs/tenancy.md 5, 8e):

    site_state standby / no row    Decide stops: site-not-active
    the opt-out shapes             a client tenant (settings.tenant_kind) sends a body ending with the line, and
                                   refuses one without it, one with it glued on, and everything when
                                   settings.opt_out_text is unset; opt_out_enabled 'true' requires it of amitrix
                                   too; amitrix as shipped (off, operator) sends a body without it
    warm-up start per mailbox      no warmup_start and no external send in THIS database's mailbox_sent -> week 1
                                   (ceiling 5): a new client mailbox; no pin -> counts from this mailbox's first
                                   external send; amitrix pinned 2026-09-15 = its first external send that day ->
                                   the same day index, week and ceiling as unpinned (identical to today)
    daily_cap                      lowers the ceiling (3), Claim Send recounts against Decide's lowered ceiling
                                   and refuses the 4th; never above MasterRef Section 5's last row (read from the
                                   doc: 50), whatever the setting says; '0' / a bad date -> bad-setting

Then each statement's guard is cut out of a copy (the mutation half) and some check must fail. And migration 040:
it adds the six keys to whatever settings_key_check allowed, keeps the old ones, refuses an unknown key, re-runs.

Scratch database `novascout_w3sql_test_<pid>` in the Postgres container, created from pg_dump --schema-only of
novascout (the live database is only read) and dropped afterwards. Fixtures are inserted with
session_replication_role = replica (no triggers, CHECKs still apply); the statements under test run normally.
"""
import csv
import io
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
WF = os.path.join(HERE, "..", "workflows")
MIG040 = os.path.join(REPO, "postgres", "migrations", "040_tenant_send_settings.sql")
PG = os.environ.get("NOVASCOUT_PG_CONTAINER", "nova-scout-postgres-1")
PGUSER = "novascout"
SCRATCH = "novascout_w3sql_test_%d" % os.getpid()
GUARD = "EXISTS (SELECT 1 FROM settings WHERE key = 'site_state' AND value = 'active')"
BODY = ("Hi there,\n\nWe have yet to be properly introduced, but I'm Abdullah Amir and I'm the Founder of Amitrix "
        "Labs. Sponsors evaluating Klixar will usually start on your website.\n\nCheers!\nAbdullah Amir\n"
        "Founder, Amitrix Labs")
REPLY_BODY = "Hello,\n\nThank you for writing back.\n\nAbdullah Amir\nFounder, Amitrix Labs\n+10000000000"
CODE_R = "NS-23456789AB"
MASTER_REF = os.path.join(REPO, "NovaScout_MasterRef.md")
LINE = "If this isn't relevant, reply 'no' and I won't email again."   # docs/tenancy.md 8e's default text
DECIDE_CLOCK = "2026-11-30T15:00:00Z"   # Monday: 20:00 PKT, sender day 2026-11-30; Argentina 12:00, at work
# Decide Send exactly as send.json ships it, run "once for all items" on Load Send State's row (stdin).
DECIDE_DRIVER = r"""
const fs = require('fs');
const wf = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
const node = wf.nodes.filter((n) => n.name === 'Decide Send')[0];
const MISSING = ['URL', 'URLSearchParams', 'fetch', 'AbortController'];   // harness.js SANDBOX_MISSING
const fn = new Function('$input', '$', ...MISSING, '"use strict"; return (() => {' + node.parameters.jsCode + '})()');
const items = [{ json: JSON.parse(fs.readFileSync(0, 'utf8')) }];
const out = fn({ item: items[0], first: () => items[0], all: () => items }, null, ...MISSING.map(() => undefined));
process.stdout.write(JSON.stringify(out[0].json));
"""


def section5_top():
    """MasterRef Section 5's warm-up ceiling: the last, open-ended row of its table (build_workflow.load_warmup)."""
    rows = re.findall(r"^\| Week (\d+)(\+?) \| (\d+)", open(MASTER_REF, encoding="utf-8").read(), re.M)
    assert rows and rows[-1][1] == "+", "Section 5's warm-up table not found in %s" % MASTER_REF
    return int(rows[-1][2]), int(rows[0][2])
CODE_U = "NS-3456789ABC"


def run(db, sql, csv_out=False):
    args = ["docker", "exec", "-i", PG, "psql", "-U", PGUSER, "-d", db, "-X", "-q", "-v", "ON_ERROR_STOP=1"]
    args += ["--csv"] if csv_out else ["-At"]
    return subprocess.run(args, input=sql, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                          errors="replace")


def psql(db, sql, csv_out=False):
    p = run(db, sql, csv_out)
    if p.returncode:
        raise SystemExit("psql failed on %s (%d):\n%s\n--- sql ---\n%s" % (db, p.returncode, p.stderr[-1500:], sql[:800]))
    return p.stdout


def lit(s):
    return "E'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


def bind(sql, params):
    """$1..$n -> literals (dollar-quoted), comments removed first so a `$1` in a comment is not bound."""
    sql = re.sub(r"--[^\n]*", "", sql)

    def one_param(m):
        v = params[int(m.group(1)) - 1]
        s = v if isinstance(v, str) else json.dumps(v)
        assert "$q$" not in s
        return "$q$" + s + "$q$"
    # One pass, so a bound value is never scanned for a placeholder again; `$$` (the advisory-lock DO block) and
    # `$q$` are not placeholders.
    return re.sub(r"\$(\d+)(?!\d)", one_param, sql).strip().rstrip(";") + ";"


def result(sql, params):
    """All rows of the statement's last result set, as dicts (psql --csv prints only result sets)."""
    out = psql(SCRATCH, bind(sql, params), csv_out=True).strip()
    return list(csv.DictReader(io.StringIO(out))) if out else []


def nodes(workflow):
    with open(os.path.join(WF, workflow), encoding="utf-8") as fh:
        return {n["name"]: n["parameters"].get("query") for n in json.load(fh)["nodes"]}


def statements():
    send, fu, fus = nodes("send.json"), nodes("follow-ups.json"), nodes("follow-ups-sites.json")
    ra, sr, dg = nodes("reply-assistant.json"), nodes("send-reply.json"), nodes("daily-digest.json")
    assert fu["Write Follow-Up"] == fus["Write Follow-Up"], "the research-site lane no longer shares Write Follow-Up"
    return {"load": send["Load Send State"], "claim": send["Claim Send"], "due": fu["Find Due Follow-Ups"],
            "write_fu": fu["Write Follow-Up"], "replies": ra["Find Replies To Answer"],
            "write_reply": ra["Write Reply Draft & Issue Code"], "reminders": ra["Find Due Reminders"],
            "reply_state": sr["Load Reply Send State"], "reply_claim": sr["Claim Send"], "digest": dg["Load Digest"]}


FIXTURES = """
SET session_replication_role = replica;
TRUNCATE leads, drafts, contacts, enrichments, outreach_log, inbound_messages, reply_approvals, mailbox_sent,
         send_pauses, digest_log, mailbox_sync RESTART IDENTITY CASCADE;
DELETE FROM settings;
INSERT INTO settings (key, value) VALUES ('operator_email', 'operator@ops.example'), ('auto_approve_email', 'true');
INSERT INTO leads (id, domain, company_name, country, source, status) OVERRIDING SYSTEM VALUE VALUES
  (1, 'klixar.example', 'Klixar', 'Argentina', 'ichgcp', 'approved'),   -- a first touch to claim
  (2, 'due.example',    'Due CRO', 'Turkey',   'ichgcp', 'sent'),       -- a follow-up due
  (3, 'reply.example',  'Reply CRO', 'Hungary', 'ichgcp', 'replied'),   -- a prospect who wrote back
  (4, 'lost.example',   'Lost CRO', 'Turkey',  'ichgcp', 'sent'),       -- two follow-ups used: mark lost
  (5, 'held.example',   'Held CRO', 'India',   'ichgcp', 'drafted');    -- a held email for the digest
INSERT INTO enrichments (lead_id, raw_extraction) SELECT g, '{"company_type": "CRO"}' FROM generate_series(1, 5) g;
INSERT INTO contacts (lead_id, email, name, verified) VALUES
  (1, 'hello@klixar.example', '', true), (2, 'info@due.example', '', true), (3, 'ana@reply.example', 'Ana', true),
  (4, 'info@lost.example', '', true), (5, 'info@held.example', '', true);
INSERT INTO drafts (id, lead_id, channel, variant, subject, body, status, approved_by, hold_reason, created_at)
  OVERRIDING SYSTEM VALUE VALUES
  (1, 1, 'email', 'template/A/company/role-inbox', 'Klixar + sponsor inquiries', %(body)s, 'approved', 'human', NULL, now()),
  (2, 2, 'email', 'template/A/company/role-inbox', 'Due CRO + sponsor inquiries', %(body)s, 'sent', 'auto', NULL,
   now() - interval '9 days'),
  (3, 3, 'email', 'template/B/company/role-inbox', 'Reply CRO + sponsor inquiries', %(body)s, 'sent', 'auto', NULL,
   now() - interval '9 days'),
  (4, 3, 'email', 'reply/BEN-BRIEF.A1', 'Re: Reply CRO', %(reply)s, 'approved', 'human', NULL, now() - interval '1 hour'),
  (5, 3, 'email', 'reply/BEN-BRIEF.A1', 'Re: Reply CRO again', %(reply)s, 'pending', NULL,
   'reply: waiting for your APPROVE / REJECT / EDIT ' || '%(code_u)s', now() - interval '6 hours'),
  (6, 5, 'email', 'template/A/company/role-inbox', 'Held CRO + sponsor inquiries', %(body)s, 'pending', NULL,
   'auto-approve-off: settings.auto_approve_email is off, so every email waits for a person', now() - interval '2 hours');
INSERT INTO outreach_log (lead_id, draft_id, channel, sent_at, message_id, message_body) VALUES
  (2, 2, 'email', now() - interval '9 days', '<ft2@amitrixlabs.com>', %(body)s),
  (3, 3, 'email', now() - interval '9 days', '<ft3@amitrixlabs.com>', %(body)s);
INSERT INTO inbound_messages (message_id, received_at, from_addr, subject, classification, processed_at, lead_id,
                              in_reply_to, thread_ids, body_excerpt) VALUES
  ('<in1@reply.example>', now() - interval '2 hours', 'ana@reply.example', 'Re: Reply CRO', 'reply', now(), 3,
   '<ft3@amitrixlabs.com>', ARRAY['<ft3@amitrixlabs.com>'], 'Tell me more.'),
  ('<in2@reply.example>', now() - interval '1 hour', 'ana@reply.example', 'Re: Reply CRO', 'reply', now(), 3,
   '<ft3@amitrixlabs.com>', ARRAY['<ft3@amitrixlabs.com>'], 'And the price?'),
  ('<in3@reply.example>', now() - interval '7 hours', 'ana@reply.example', 'Re: Reply CRO', 'reply', now(), 3,
   '<ft3@amitrixlabs.com>', ARRAY['<ft3@amitrixlabs.com>'], 'Earlier.');
-- draft 4: approved with a used code (Send Reply's); draft 5: an open code nobody was told about (a reminder).
INSERT INTO reply_approvals (code, kind, draft_id, lead_id, inbound_message_id, issued_at, expires_at, used_at,
                             outcome, used_by_message_id) VALUES
  ('%(code_r)s', 'reply', 4, 3, '<in1@reply.example>', now() - interval '90 minutes', now() + interval '40 hours',
   now() - interval '80 minutes', 'approved', '<op1@ops.example>'),
  ('%(code_u)s', 'reply', 5, 3, '<in3@reply.example>', now() - interval '6 hours', now() + interval '40 hours',
   NULL, NULL, NULL);
-- two follow-ups already used for lead 4
INSERT INTO drafts (id, lead_id, channel, variant, subject, body, status, created_at) OVERRIDING SYSTEM VALUE VALUES
  (7, 4, 'email', 'follow-up-1/template/A', 'Re: x', %(body)s, 'rejected', now() - interval '20 days'),
  (8, 4, 'email', 'follow-up-2/template/A', 'Re: x', %(body)s, 'rejected', now() - interval '10 days'),
  (9, 4, 'email', 'template/A/company/role-inbox', 'Lost CRO + sponsor inquiries', %(body)s, 'sent', now() - interval '31 days');
SELECT setval(pg_get_serial_sequence('drafts', 'id'), 100);
INSERT INTO outreach_log (lead_id, draft_id, channel, sent_at, message_id, message_body)
  VALUES (4, 9, 'email', now() - interval '30 days', '<ft4@amitrixlabs.com>', %(body)s);
-- migration 028's allowlist is data, not schema: the dump has the table empty. The one class the digest codes here.
TRUNCATE hold_reason_classes;
INSERT INTO hold_reason_classes (class, needs_person) VALUES ('auto-approve-off', true);
SET session_replication_role = origin;
""" % {"body": lit(BODY), "reply": lit(REPLY_BODY), "code_r": CODE_R, "code_u": CODE_U}


def set_site(state):
    psql(SCRATCH, "DELETE FROM settings WHERE key = 'site_state';" +
         ("INSERT INTO settings (key, value) VALUES ('site_state', '%s');" % state if state else ""))


def checks(S, with_decide=True):
    """(label, ok, got) for every expectation, against the statements in S."""
    out = []

    def expect(label, got, want):
        out.append((label, got == want, got))

    for site in ("active", "standby", None):
        name = site or "no row"
        on = site == "active"
        psql(SCRATCH, FIXTURES)
        set_site(site)
        psql(SCRATCH, "INSERT INTO settings (key, value) VALUES ('tenant_kind', 'client'), ('opt_out_enabled', 'true'),"
                      " ('opt_out_text', 'If this isn''t relevant, reply ''no'' and I won''t email again.'),"
                      " ('daily_cap', '20'), ('warmup_start', '2026-09-15');")
        load = result(S["load"], ["", 20, 0.4, 3])[0]
        expect("[%s] Load Send State hands Decide site_state and the five tenant settings" % name,
               [load.get(k) for k in ("site_state", "tenant_kind", "opt_out_enabled", "daily_cap", "warmup_start")],
               [site or "", "client", "true", "20", "2026-09-15"])
        p = {"draft_id": 1, "lead_id": 1, "raw_body": BODY, "body": BODY, "to_addr": "hello@klixar.example",
             "subject": "s", "clock": "2026-11-30T15:00:00Z", "day_start": "2026-11-29T19:00:00Z",
             "day_end": "2026-11-30T19:00:00Z", "ceiling": 50}
        c = result(S["claim"], [json.dumps(p)])[0]
        expect("[%s] Claim Send claims: %s" % (name, on), [c["claimed"], c["site_active"]], ["t" if on else "f"] * 2)
        due = result(S["due"], ["", 6, 2, 10])
        expect("[%s] Find Due Follow-Ups finds the due lead and the lost one: %s" % (name, on),
               sorted(r["lead_id"] + ":" + r["action"] for r in due), ["2:draft-follow-up", "4:mark-lost"] if on else [])
        fu = {"lead_id": 2, "action": "draft-follow-up", "draft": {"channel": "email", "variant": "follow-up-1/template/A",
                                                                   "subject": "Re: x", "body": BODY, "status": "pending",
                                                                   "approved_by": None, "hold_reason": "test"}}
        w = result(S["write_fu"], [json.dumps(fu)])[0]
        expect("[%s] Write Follow-Up writes the follow-up: %s" % (name, on), bool(w["draft_id"]), on)
        w = result(S["write_fu"], [json.dumps({"lead_id": 4, "action": "mark-lost", "draft": None})])[0]
        expect("[%s] Write Follow-Up marks lost: %s" % (name, on), w["marked_lost"], "1" if on else "0")
        q = result(S["replies"], ["", 5])
        expect("[%s] Find Replies To Answer queues the prospect's message: %s" % (name, on),
               [r["inbound_message_id"] for r in q], ["<in2@reply.example>"] if on else [])
        # Before the reply write below: the code it mints is an open, un-notified code as well.
        rem = result(S["reminders"], ["", 4])
        expect("[%s] Find Due Reminders reminds about the open code: %s" % (name, on), [x["code"] for x in rem],
               [CODE_U] if on else [])
        wr = {"lead_id": 3, "inbound_message_id": "<in2@reply.example>", "review": {},
              "draft": {"channel": "email", "variant": "reply/BEN-BRIEF.A1", "subject": "Re: Reply CRO", "body": REPLY_BODY}}
        r = result(S["write_reply"], [json.dumps(wr)])[0]
        expect("[%s] Write Reply Draft writes and mints a code: %s" % (name, on), [r["written"], bool(r["code"])],
               ["t" if on else "f", on])
        st = result(S["reply_state"], [""])[0]
        expect("[%s] Load Reply Send State hands Decide Reply Send the site_state" % name, st["site_state"], site or "")
        rc = {"draft_id": 4, "lead_id": 3, "raw_body": REPLY_BODY, "body": REPLY_BODY, "to_addr": "ana@reply.example",
              "subject": "Re: Reply CRO", "code": CODE_R, "clock": "2026-11-30T15:00:00Z", "in_reply_to": "<in1@reply.example>",
              "references": ["<ft3@amitrixlabs.com>", "<in1@reply.example>"]}
        expect("[%s] Send Reply's Claim Send claims: %s" % (name, on), result(S["reply_claim"], [json.dumps(rc)])[0]["claimed"],
               "t" if on else "f")
        before = psql(SCRATCH, "SELECT count(*) FROM reply_approvals WHERE kind = 'email-hold';").strip()
        dg = result(S["digest"], ["2026-11-30T05:00:00Z", 8, 15])     # 10:00 PKT: due
        after = psql(SCRATCH, "SELECT count(*) FROM reply_approvals WHERE kind = 'email-hold';").strip()
        expect("[%s] Load Digest returns its row: %s" % (name, on), len(dg), 1 if on else 0)
        expect("[%s] ... and mints the held email's code only then" % name, [before, after], ["0", "1" if on else "0"])
    if with_decide:   # decide_checks reads only Load Send State and Claim Send
        out += decide_checks(S)
    return out


def load_row(S):
    """Load Send State's one row as n8n's Postgres node hands it on: JSON types, not text."""
    stmt = bind(S["load"], [DECIDE_CLOCK, 0, 1.0, 3]).rstrip(";")
    return json.loads(psql(SCRATCH, "SELECT row_to_json(x)::text FROM (%s) x;" % stmt).strip())


def decide(S, settings, body=BODY, sends=()):
    """Fresh fixtures, these settings and this mailbox's external sends; Load Send State -> Decide Send."""
    psql(SCRATCH, FIXTURES)
    sql = ["UPDATE drafts SET body = %s WHERE id = 1;" % lit(body),
           "INSERT INTO mailbox_sync (folder, last_synced_at, messages_seen) VALUES ('Sent', '%s'::timestamptz"
           " - interval '5 minutes', %d);" % (DECIDE_CLOCK, len(sends))]
    for i, at in enumerate(sends):
        sql.append("INSERT INTO mailbox_sent (message_id, sent_at, external, source, seen_in_sent_folder) VALUES"
                   " ('<m%d@amitrixlabs.com>', '%s', true, 'sent-folder', true);" % (i, at))
    for k, v in settings.items():
        sql.append("INSERT INTO settings (key, value) VALUES ('%s', %s);" % (k, lit(v)))
    psql(SCRATCH, "\n".join(sql))
    row = load_row(S)
    p = subprocess.run(["node", "-e", DECIDE_DRIVER, os.path.join(WF, "send.json")], input=json.dumps(row),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    if p.returncode:
        raise SystemExit("Decide Send failed (%d):\n%s" % (p.returncode, p.stderr[-1500:]))
    return json.loads(p.stdout)


def claim(S, d):
    """Claim Send on Decide's payload: [claimed, sent_today_before], or None when Decide sent nothing."""
    if not d.get("payload"):
        return None
    c = result(S["claim"], [json.dumps(d["payload"])])[0]
    return [c["claimed"], c["sent_today_before"]]


def decide_checks(S):
    out = []
    top, week1 = section5_top()
    active = {"site_state": "active"}
    client = dict(active, tenant_kind="client", opt_out_text=LINE)
    with_line = BODY + "\n\n" + LINE
    september = ["2026-09-15T05:00:00Z"]                 # 10:00 PKT on 2026-09-15: amitrix's first external send

    def expect(label, got, want):
        out.append((label, got == want, got))

    def why(d):
        return [d["send"], d["reason"], [x["reason"] for x in d["excluded"]]]

    # the site lock, from the real row
    for label, st in (("standby", {"site_state": "standby"}), ("no row", {})):
        d = decide(S, st)
        expect("Decide Send on Load Send State's row, site_state %s -> site-not-active, no payload" % label,
               [d["send"], d["reason"], d["payload"]], [False, "site-not-active", None])
    # the opt-out shapes
    d = decide(S, client, with_line)
    expect("client tenant, body ends with a blank line and the line -> sent", [d["send"], d["reason"]], [True, "send"])
    expect("... the payload Claim Send gets ends with the line", (d["payload"] or {}).get("body", "").endswith(
        "\n\n" + LINE), True)
    expect("... and Claim Send claims it", claim(S, d), ["t", "0"])
    expect("client tenant, body without the line -> refused (opt-out-line-not-last)", why(decide(S, client)),
           [False, "no-eligible-draft", ["opt-out-line-not-last"]])
    expect("client tenant, the line glued to the signature -> refused (opt-out-line-not-separated)",
           why(decide(S, client, BODY + "\n" + LINE)), [False, "no-eligible-draft", ["opt-out-line-not-separated"]])
    expect("client tenant, the line then a P.S. -> refused (opt-out-line-not-last)",
           why(decide(S, client, with_line + "\n\nP.S. x")), [False, "no-eligible-draft", ["opt-out-line-not-last"]])
    expect("client tenant, settings.opt_out_text unset -> nothing sent (opt-out-text-unset)",
           why(decide(S, dict(active, tenant_kind="client"), with_line)), [False, "opt-out-text-unset", ["opt-out-text-unset"]])
    expect("client tenant, opt_out_text is a different line -> refused",
           why(decide(S, dict(client, opt_out_text="Reply STOP to stop."), with_line)),
           [False, "no-eligible-draft", ["opt-out-line-not-last"]])
    expect("amitrix with opt_out_enabled 'true' -> the line is required of it too",
           why(decide(S, dict(active, tenant_kind="operator", opt_out_enabled="true", opt_out_text=LINE))),
           [False, "no-eligible-draft", ["opt-out-line-not-last"]])
    expect("amitrix as shipped (operator, opt_out_enabled 'false', no text) -> its body without the line is sent",
           [decide(S, dict(active, tenant_kind="operator", opt_out_enabled="false"))[k] for k in ("send", "reason")],
           [True, "send"])
    # the warm-up start, per mailbox
    w = decide(S, active)["warmup"]
    expect("no warmup_start, nothing in THIS mailbox's Sent mirror -> a new mailbox: week 1, ceiling %d" % week1,
           [w["start"], w["week"], w["day_index"], w["ceiling"]], ["not-started", 1, 0, week1])
    w = decide(S, active, sends=["2026-11-19T06:00:00Z"])["warmup"]
    expect("no warmup_start -> counts from this mailbox's first external send (2026-11-19: day 11, week 2)",
           [w["start"], w["first_send_day"], w["day_index"], w["week"]], ["first-external-send", "2026-11-19", 11, 2])
    unpinned = decide(S, active, sends=september)["warmup"]
    pinned = decide(S, dict(active, warmup_start="2026-09-15"), sends=september)["warmup"]
    keys = ("first_send_day", "sender_day", "day_index", "week", "week_ceiling", "ceiling", "day_start", "day_end")
    expect("amitrix pinned 2026-09-15 = unpinned with its first external send that day (%s)" %
           ", ".join("%s %s" % (k, unpinned[k]) for k in ("first_send_day", "day_index", "week", "ceiling")),
           [pinned[k] for k in keys], [unpinned[k] for k in keys])
    expect("... the pinned one says so", [unpinned["start"], pinned["start"]], ["first-external-send", "pinned"])
    w = decide(S, dict(active, warmup_start="2026-11-26"), sends=september)["warmup"]
    expect("a pin wins over the mirror (pinned 2026-11-26 -> week 1)", [w["week"], w["ceiling"]], [1, week1])
    # daily_cap
    w = decide(S, dict(active, daily_cap="80"), sends=september)["warmup"]
    expect("daily_cap 80 in week %d -> ceiling %d, never above Section 5's %d" % (unpinned["week"], top, top),
           [w["daily_cap"], w["ceiling"]], [top, top])
    w = decide(S, dict(active, daily_cap="1000000"))["warmup"]
    expect("daily_cap 1000000 on a new mailbox -> week 1's %d (the cap only lowers)" % week1,
           [w["daily_cap"], w["ceiling"]], [top, week1])
    today = ["2026-11-30T05:00:00Z", "2026-11-30T07:00:00Z"]
    d = decide(S, dict(active, daily_cap="3"), sends=september + today)
    expect("daily_cap 3, 2 sent today -> the 3rd goes, under ceiling 3", [d["send"], d["warmup"]["ceiling"],
                                                                       (d["payload"] or {}).get("ceiling")], [True, 3, 3])
    expect("... Claim Send claims it (recount 2 < 3)", claim(S, d), ["t", "2"])
    psql(SCRATCH, "INSERT INTO mailbox_sent (message_id, sent_at, external, source, seen_in_sent_folder) VALUES"
                  " ('<late@amitrixlabs.com>', '2026-11-30T08:00:00Z', true, 'sent-folder', true);"
                  " UPDATE drafts SET status = 'approved' WHERE id = 1;"
                  " UPDATE leads SET status = 'approved' WHERE id = 1; DELETE FROM outreach_log WHERE draft_id = 1;")
    expect("... a manual send lands first: Claim Send recounts 3 against Decide's ceiling 3 and refuses",
           claim(S, d), ["f", "3"])
    d = decide(S, dict(active, daily_cap="3"), sends=september + today + ["2026-11-30T08:00:00Z"])
    expect("daily_cap 3, 3 sent today -> ceiling-reached", [d["send"], d["reason"]], [False, "ceiling-reached"])
    for k, v in (("daily_cap", "0"), ("daily_cap", "fifty"), ("warmup_start", "15-09-2026")):
        d = decide(S, dict(active, **{k: v}))
        expect("settings.%s %r -> nothing sent (bad-setting)" % (k, v), [d["send"], d["reason"]], [False, "bad-setting"])
    return out


def migration_checks():
    out = []
    mig = open(MIG040, encoding="utf-8").read()
    before = psql(SCRATCH, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'settings_key_check';")
    old = sorted(set(re.findall(r"'([a-z_]+)'", before)))
    psql(SCRATCH, mig)
    psql(SCRATCH, mig)
    after = psql(SCRATCH, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'settings_key_check';")
    keys = sorted(set(re.findall(r"'([a-z_]+)'", after)))
    six = ["daily_cap", "opt_out_enabled", "opt_out_text", "site_state", "tenant_kind", "warmup_start"]
    out.append(("migration 040 keeps every key the constraint allowed before (%s)" % ", ".join(old),
                set(old) <= set(keys), keys))
    out.append(("... adds the six send settings, and re-runs without error", set(six) <= set(keys), keys))
    bad = run(SCRATCH, "INSERT INTO settings (key, value) VALUES ('no_such_key', 'x');")
    out.append(("... an unknown key is still refused", bad.returncode != 0 and "settings_key_check" in bad.stderr,
                bad.stderr.strip()[-120:]))
    return out


def mutations(S):
    """Each statement's site guard cut out in turn; some check must fail."""
    out = []
    for key in ("claim", "due", "write_fu", "replies", "write_reply", "reminders", "reply_claim", "digest"):
        assert GUARD in S[key], "%s carries no site guard" % key
        m = dict(S)
        m[key] = S[key].replace(GUARD, "true")
        out.append(("the site guard cut out of " + key, m))
    m = dict(S)
    m["load"] = S["load"].replace("WHERE key = 'site_state') AS site_state", "WHERE key = 'x_site') AS site_state")
    out.append(("Load Send State stops reading site_state", m))
    m = dict(S)
    m["reply_state"] = S["reply_state"].replace("WHERE key = 'site_state') AS site_state", "WHERE key = 'x') AS site_state")
    out.append(("Load Reply Send State stops reading site_state", m))
    for k in ("tenant_kind", "opt_out_enabled", "opt_out_text", "daily_cap", "warmup_start"):
        frag = "WHERE key = '%s') AS %s" % (k, k)
        assert frag in S["load"], "Load Send State does not read settings.%s" % k
        m = dict(S)
        m["load"] = S["load"].replace(frag, "WHERE key = 'x_%s') AS %s" % (k, k))
        out.append(("Load Send State stops reading " + k, m))
    m = dict(S)
    m["claim"] = S["claim"].replace("(SELECT count(*) FROM counted) < (p.p->>'ceiling')::int", "true")
    out.append(("Claim Send stops recounting against Decide's ceiling", m))
    return out


def main():
    S = statements()
    psql("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);\nCREATE DATABASE %s;" % (SCRATCH, SCRATCH))
    failed = []
    try:
        schema = subprocess.run(["docker", "exec", PG, "pg_dump", "-U", PGUSER, "--schema-only", "--no-owner",
                                 os.environ.get("NOVASCOUT_PG_DB", "novascout")],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        if schema.returncode:
            raise SystemExit("pg_dump --schema-only failed:\n" + schema.stderr[-1500:])
        psql(SCRATCH, schema.stdout)
        # Defence in depth: Decide must clamp daily_cap to Section 5's ceiling by itself. Since the cutover the
        # live schema carries migration 034's settings_*_shape constraints, which would refuse the out-of-range
        # and malformed values (80, 1000000, '15-09-2026') these checks store on purpose, so the scratch copy (only)
        # drops every settings_*_shape constraint (settings_key_check stays: migration 040's checks use it).
        psql(SCRATCH, "DO $$ DECLARE c text; BEGIN FOR c IN SELECT conname FROM pg_constraint WHERE conrelid = "
                      "'settings'::regclass AND conname LIKE 'settings\\_%\\_shape' LOOP EXECUTE format("
                      "'ALTER TABLE settings DROP CONSTRAINT %I', c); END LOOP; END $$;")
        print("migration 040")
        for label, ok, got in migration_checks():
            print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else "\n       got %r" % (got,)))
            if not ok:
                failed.append(label)
        print("\nthe shipped statements, per site_state")
        for label, ok, got in checks(S):
            print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else "\n       got %r" % (got,)))
            if not ok:
                failed.append(label)
        if failed:
            raise SystemExit("\n%d failed: the baseline must pass before the mutations mean anything" % len(failed))
        print("\nmutations (each must make a check above fail)")
        survived = []
        for label, m in mutations(S):
            touched = m["load"] != S["load"] or m["claim"] != S["claim"]
            bad = [lbl for lbl, ok, _ in checks(m, with_decide=touched) if not ok]
            print("  %s  %s%s" % ("killed  " if bad else "SURVIVED", label, "  (%s)" % bad[0] if bad else ""))
            if not bad:
                survived.append(label)
        n = len(mutations(S))
        print("\n%d mutations, %d killed, %d survived" % (n, n - len(survived), len(survived)))
        if survived:
            failed += survived
    finally:
        psql("postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);" % SCRATCH)
    print("\n%s" % ("all passed, 0 failed" if not failed else "%d failed" % len(failed)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
