"""Build the Nova Scout dashboard (Grafana) from the metric views of migration 033.

    python dashboard/build_dashboard.py

Writes dashboard/grafana/dashboards/nova-scout.json, which the grafana service loads read-only
(dashboard/grafana/provisioning/dashboards/novascout.yaml). Generated, not hand-edited: change a panel here,
rebuild, commit both. Grafana re-reads the file within a minute; nothing to import.

Refuses to build when:
  * a panel's SQL reads anything but a `metrics.` view that migration 033 creates (the dashboard's role can
    read nothing else, so such a panel would only ever show an error) -- and the same for every statement of
    the custom page's server (web/server.py), which must also be a plain SELECT and log in as nova_dashboard;
  * the `dashboard` service (the custom page, dashboard/web/) in docker-compose.yml is not published on
    127.0.0.1 at the server's own port, not the sidecars' pinned image, not read-only, or is given any
    credential but the reader's password; or the Master Ref's "Published ports" sentence omits a published port;
  * the migration's constants disagree with the Master Ref: the safety brake's window and share (Section 9,
    Workflow 6's brake sentence -- the same parse as n8n/sendtrack/build_workflow.py's load_brake), the A/B
    sample per arm (Section 9, "Dashboard"), the warm-up table (Section 5), the sender's zone
    (docker-compose's GENERIC_TIMEZONE);
  * the migration's arm expression is not the Daily Digest's;
  * (the multi-tenant dashboard, docs/tenancy.md section 8d) a control-database statement of web/server.py
    touches anything but dashboard_users / site_lock (read) and dashboard_sessions / login_attempts (read,
    write), carries a string literal or formatting hole instead of $n parameters, or is sent without them;
    the server reads tenant data other than through auth.dash_names() (db_<id> as t_<id>_dash); web/auth.py's
    tenant-id rule or names differ from tenants/tenant.py's; control migration 010 grants scout_dash_auth more
    than that; deploy/caddy/sites/app.caddy serves another name than deploy/sites/cloud.json's domain or
    proxies anything but the dashboard; a `dashboard` service under deploy/ is not contained like the root one.
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
MASTER_REF = os.path.join(ROOT, "NovaScout_MasterRef.md")
MIGRATION = os.path.join(ROOT, "postgres", "migrations", "033_dashboard_metrics.sql")
COMPOSE = os.path.join(ROOT, "docker-compose.yml")
SENDTRACK_BUILD = os.path.join(ROOT, "n8n", "sendtrack", "build_workflow.py")
PAGE_SERVER = os.path.join(HERE, "web", "server.py")
OUT = os.path.join(HERE, "grafana", "dashboards", "nova-scout.json")

DS = {"type": "grafana-postgresql-datasource", "uid": "novascout-metrics"}
NICHE = "niche IN (${niche:sqlstring})"
# The arm as the Daily Digest reads it (Load Digest's niche_totals), byte for byte.
ARM_EXPR = "substring(d.variant from '(?:^|/)template/([AB])')"


def read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------------------------------------
# What the doc and the migration say
# ---------------------------------------------------------------------------------------------------------
def load_brake(doc):
    m = re.search(r"if bounces over the last (\w+) days exceed (\d+(?:\.\d+)?)% of sends, or any spam complaint "
                  r"arrives, Send pauses and the operator is alerted", doc)
    if not m:
        raise AssertionError("the Send safety brake sentence not found in Section 9 of the Master Ref")
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
    days = int(m.group(1)) if m.group(1).isdigit() else words[m.group(1)]
    pct = float(m.group(2))
    return days, (int(pct) if pct == int(pct) else pct)


def load_ab_sample(doc):
    m = re.search(r"an arm is compared only once it has (\d+) first touches", doc)
    if not m:
        raise AssertionError("the A/B sample sentence not found in Section 9 ('Dashboard') of the Master Ref -- "
                             "expected 'an arm is compared only once it has N first touches'")
    return int(m.group(1))


def load_warmup(doc):
    rows = re.findall(r"^\| Week (\d+)(\+?) \| (\d+)", doc, re.M)
    if not rows:
        raise AssertionError("the warm-up table not found in Section 5 of the Master Ref")
    return [(int(w), int(n)) for w, _, n in rows]


def load_zone(compose):
    m = re.search(r"GENERIC_TIMEZONE:\s*(\S+)", compose)
    if not m:
        raise AssertionError("GENERIC_TIMEZONE not found in docker-compose.yml")
    return m.group(1)


def migration_constants(sql):
    m = re.search(r"CREATE VIEW metrics_private\.constants AS\s*SELECT(.+?);", sql, re.S)
    if not m:
        raise AssertionError("metrics_private.constants not found in %s" % MIGRATION)
    out = {}
    for value, name in re.findall(r"('[^']*'(?:::text)?|\d+)\s+AS\s+(\w+)", m.group(1)):
        out[name] = value.split("::")[0].strip("'") if value.startswith("'") else int(value)
    return out


def migration_warmup(sql):
    m = re.search(r"CREATE VIEW metrics_private\.warmup \(week_from, per_day\) AS\s*VALUES ([^;]+);", sql)
    if not m:
        raise AssertionError("metrics_private.warmup not found in %s" % MIGRATION)
    return [(int(a), int(b)) for a, b in re.findall(r"\((\d+),\s*(\d+)\)", m.group(1))]


def migration_views(sql):
    return set(re.findall(r"CREATE VIEW metrics\.(\w+)", sql))


def grafana_service(compose):
    m = re.search(r"^  grafana:\n(.*?)(?=^  \S|^\S)", compose, re.S | re.M)
    if not m:
        raise AssertionError("no grafana service in docker-compose.yml")
    return m.group(1)


def check_compose(compose):
    """Localhost only, pinned like every other image (Master Ref Section 3), read-only provisioning."""
    svc = grafana_service(compose)
    if not re.search(r"^\s+image: grafana/grafana:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}\s*$", svc, re.M):
        raise AssertionError("the grafana image is not pinned to version@sha256:<digest> (Master Ref Section 3)")
    ports = re.findall(r"^\s+- \"([^\"]+)\"\s*$", svc.split("ports:", 1)[1], re.M) if "ports:" in svc else []
    if ports != ["127.0.0.1:3000:3000"]:
        raise AssertionError("grafana must publish exactly 127.0.0.1:3000:3000 (this PC only), not %r" % ports)
    for mount in ("./dashboard/grafana/provisioning:/etc/grafana/provisioning:ro",
                  "./dashboard/grafana/dashboards:/etc/grafana/dashboards:ro"):
        if mount not in svc:
            raise AssertionError("grafana must mount %s" % mount)
    for env in ('GF_AUTH_ANONYMOUS_ENABLED: "false"', 'GF_USERS_ALLOW_SIGN_UP: "false"',
                'GF_UNIFIED_ALERTING_ENABLED: "false"'):
        if env not in svc:
            raise AssertionError("grafana must set %s" % env)
    if "POSTGRES_PASSWORD" in svc or "POSTGRES_USER" in svc:
        raise AssertionError("grafana must not be given the superuser's credentials")
    # Every service, not only this one (Master Ref Section 3, "Published ports"): nothing on the LAN.
    for block in re.findall(r"^    ports:\n((?:      - .*\n?)+)", compose, re.M):
        for port in re.findall(r"^      - \"?([^\"\n]+?)\"?\s*$", block, re.M):
            if not port.startswith("127.0.0.1:"):
                raise AssertionError("docker-compose.yml publishes %s beyond this PC; bind it as 127.0.0.1:<host>:<container>"
                                     % port)
    check_page_service(compose)


def page_service(compose):
    m = re.search(r"^  dashboard:\n(.*?)(?=^  \S|^\S)", compose, re.S | re.M)
    if not m:
        raise AssertionError("no dashboard service in docker-compose.yml")
    return m.group(1)


PAGE_ENV = {"NOVASCOUT_DASHBOARD_DB_PASSWORD", "PYTHONDONTWRITEBYTECODE"}


def check_page_service(compose):
    """The custom page's service: this PC only, the sidecars' pinned image, read-only, and only the reader's password."""
    svc = page_service(compose)
    server = read(PAGE_SERVER)
    port = re.search(r"^PORT = (\d+)$", server, re.M)
    if not port:
        raise AssertionError("PORT not found in %s" % PAGE_SERVER)
    port = port.group(1)
    if not re.search(r'^DB_USER = "nova_dashboard"$', server, re.M):
        raise AssertionError("web/server.py must log in as the read-only role nova_dashboard")
    image = re.search(r"^    image: (\S+)\s*$", svc, re.M)
    if not image or not re.fullmatch(r"python:\d+\.\d+\.\d+-alpine[\d.]+@sha256:[0-9a-f]{64}", image.group(1)):
        raise AssertionError("the dashboard service's image is not pinned to version@sha256:<digest> (Master Ref Section 3)")
    sidecars = set(re.findall(r"^    image: (python:\S+)\s*$", compose, re.M))
    if sidecars != {image.group(1)}:
        raise AssertionError("the dashboard service must use the same pinned python image as the sidecars, not %r"
                             % sorted(sidecars))
    ports = re.findall(r"^\s+- \"([^\"]+)\"\s*$", svc.split("ports:", 1)[1], re.M) if "ports:" in svc else []
    if ports != ["127.0.0.1:%s:%s" % (port, port)]:
        raise AssertionError("the dashboard service must publish exactly 127.0.0.1:%s:%s (this PC only, and the "
                             "server's own port, which its Host check is built on), not %r" % (port, port, ports))
    for needed in ("read_only: true", 'user: "65534:65534"', "mem_limit:",
                   "./dashboard/web:/opt/novascout/dashboard:ro",
                   "NOVASCOUT_DASHBOARD_DB_PASSWORD: ${NOVASCOUT_DASHBOARD_DB_PASSWORD}"):
        if needed not in svc:
            raise AssertionError("the dashboard service must carry %s" % needed)
    env = re.search(r"^    environment:\n((?:      \S.*\n)+)", svc, re.M)
    names = set(re.findall(r"^      (\w+):", env.group(1), re.M)) if env else set()
    if names != PAGE_ENV:
        raise AssertionError("the dashboard service may be given %s and nothing else, not %s (it holds the reader's "
                             "password only: no superuser, mailbox or n8n credential)"
                             % (sorted(PAGE_ENV), sorted(names)))


def check_doc_ports(doc, compose):
    """Every port the compose file publishes is named in the Master Ref's "Published ports" sentence."""
    m = re.search(r"\*\*Published ports \([\d-]+\)\.\*\*[^\n]*", doc)
    if not m:
        raise AssertionError("the 'Published ports' sentence not found in Section 3 of the Master Ref")
    for p in sorted(set(re.findall(r"^\s+- \"127\.0\.0\.1:(\d+):\d+\"\s*$", compose, re.M))):
        if "127.0.0.1:%s" % p not in m.group(0):
            raise AssertionError("docker-compose.yml publishes 127.0.0.1:%s but the Master Ref's 'Published ports' "
                                 "sentence (Section 3) does not name it" % p)


def check_sources(doc, sql, compose, sendtrack):
    """Every number the views judge by is the system's own. Raises on the first disagreement."""
    consts = migration_constants(sql)
    days, pct = load_brake(doc)
    if (consts.get("brake_days"), consts.get("brake_pct")) != (days, pct):
        raise AssertionError("033's brake is %s days / %s%%, the Master Ref's is %s days / %s%%"
                             % (consts.get("brake_days"), consts.get("brake_pct"), days, pct))
    sample = load_ab_sample(doc)
    if consts.get("ab_sample_per_arm") != sample:
        raise AssertionError("033's A/B sample is %s per arm, the Master Ref's is %s"
                             % (consts.get("ab_sample_per_arm"), sample))
    warm = load_warmup(doc)
    if migration_warmup(sql) != warm:
        raise AssertionError("033's warm-up table %r is not Section 5's %r" % (migration_warmup(sql), warm))
    zone = load_zone(compose)
    if consts.get("sender_zone") != zone:
        raise AssertionError("033 counts days in %r, docker-compose's GENERIC_TIMEZONE is %r"
                             % (consts.get("sender_zone"), zone))
    if ARM_EXPR not in sendtrack:
        raise AssertionError("the Daily Digest no longer reads the arm as %s -- update ARM_EXPR and 033 together"
                             % ARM_EXPR)
    for found in re.findall(r"substring\(d\.variant from '[^']*'\)", sql):
        if found != ARM_EXPR:
            raise AssertionError("033 reads the arm as %s, the Daily Digest as %s" % (found, ARM_EXPR))
    check_compose(compose)
    check_doc_ports(doc, compose)
    # The brake's numbers come from send_brake_stats() itself, not a copy of it.
    if "send_brake_stats(now(), c.brake_days)" not in sql:
        raise AssertionError("033's brake_now() no longer calls send_brake_stats() -- the dashboard's bounce rate "
                             "must be the brake's own number")
    return consts


# ---------------------------------------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------------------------------------
_ids = [0]


def _id():
    _ids[0] += 1
    return _ids[0]


def target(sql, fmt="table", ref="A"):
    return {"refId": ref, "datasource": DS, "editorMode": "code", "format": fmt, "rawQuery": True, "rawSql": sql}


def row(title, y):
    return {"type": "row", "id": _id(), "title": title, "collapsed": False, "panels": [],
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}}


def stat(title, desc, sql, x, y, w, h=6, thresholds=None, mappings=None, unit=None, color_mode="value",
         fields="", text_mode="value_and_name", threshold_field=None):
    """thresholds colour every value, or only threshold_field's when one is named."""
    steps = thresholds or [{"color": "text", "value": None}]
    overrides = []
    if threshold_field:
        overrides = [{"matcher": {"id": "byName", "options": threshold_field},
                      "properties": [{"id": "thresholds", "value": {"mode": "absolute", "steps": steps}}]}]
        steps = [{"color": "text", "value": None}]
    return {
        "type": "stat", "id": _id(), "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": [target(sql)],
        "fieldConfig": {"defaults": {
            "unit": unit or "none", "decimals": None,
            "color": {"mode": "thresholds"},
            "mappings": mappings or [],
            "thresholds": {"mode": "absolute", "steps": steps},
        }, "overrides": overrides},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": fields, "values": False},
                    "orientation": "horizontal", "textMode": text_mode, "colorMode": color_mode,
                    "graphMode": "none", "justifyMode": "auto", "wideLayout": True,
                    "showPercentChange": False},
    }


def table(title, desc, sql, x, y, w, h, footer_sum=False, overrides=None):
    opts = {"showHeader": True, "cellHeight": "sm"}
    opts["footer"] = {"show": bool(footer_sum), "reducer": ["sum"], "fields": "", "countRows": False}
    return {
        "type": "table", "id": _id(), "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": [target(sql)],
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": True},
                                     "thresholds": {"mode": "absolute", "steps": [{"color": "text", "value": None}]}},
                        "overrides": overrides or []},
        "options": opts,
    }


def bars(title, desc, sqls, x, y, w, h, cap_series):
    return {
        "type": "timeseries", "id": _id(), "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "timeFrom": "14d",
        "targets": [target(s, fmt="time_series", ref=chr(65 + i)) for i, s in enumerate(sqls)],
        "fieldConfig": {
            "defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 80, "lineWidth": 1, "barAlignment": 0,
                                    "stacking": {"mode": "normal", "group": "A"}, "showPoints": "never",
                                    "axisSoftMin": 0},
                         "unit": "none", "decimals": 0, "color": {"mode": "palette-classic"}},
            "overrides": [{"matcher": {"id": "byName", "options": cap_series},
                           "properties": [{"id": "custom.drawStyle", "value": "line"},
                                          {"id": "custom.stacking", "value": {"mode": "none", "group": "A"}},
                                          {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                                          {"id": "custom.fillOpacity", "value": 0},
                                          {"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]}],
        },
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "none"}},
    }


def panels(consts):
    brake_pct, brake_days, sample = consts["brake_pct"], consts["brake_days"], consts["ab_sample_per_arm"]
    zone = consts["sender_zone"]
    p = []
    y = 0

    # 1. Today ------------------------------------------------------------------------------------------
    p.append(row("Today", y)); y += 1
    p.append(stat(
        "Sent today / daily cap",
        "Everything that counts toward the warm-up ceiling today, in the sender's day (%s): every external "
        "message the Sent mirror holds (the workflow's, replies, manual sends) plus open claims -- Load Send "
        "State's own count. The cap is the Section 5 warm-up ceiling for today. The cap is the mailbox's; "
        "with a niche filter, 'sent today' is that niche's share." % zone,
        "SELECT sum(counted_toward_cap) AS \"sent today\", max(daily_cap) AS \"daily cap\",\n"
        "       max(daily_cap) - sum(counted_toward_cap) AS \"left today\"\n"
        "  FROM metrics.sends_daily\n WHERE is_today AND " + NICHE,
        0, y, 6))
    p.append(bars(
        "Sends per day, last 14 days",
        "Per sender-day (%s) and niche: what counted toward the warm-up ceiling. Dashed: the daily cap." % zone,
        ["SELECT (sender_day::timestamp AT TIME ZONE '%s') AS time, niche AS metric, counted_toward_cap AS value\n"
         "  FROM metrics.sends_daily\n WHERE %s\n ORDER BY 1, 2" % (zone, NICHE),
         "SELECT (sender_day::timestamp AT TIME ZONE '%s') AS time, max(daily_cap) AS \"daily cap\"\n"
         "  FROM metrics.sends_daily\n GROUP BY 1\n ORDER BY 1" % zone],
        6, y, 12, 6, "daily cap"))
    p.append(stat(
        "Approved queue left",
        "Approved email drafts Send can still take (Load Send State's filter: approved, email, not a reply, "
        "source not held), divided by the cold sends of the last %d days per day. Blank when nothing was sent "
        "in that window." % consts["runway_days"],
        "SELECT sum(approved_queue) AS \"approved emails\",\n"
        "       round(sum(cold_sends_in_window)::numeric / max(rate_window_days), 1) AS \"sends / day (last 7 days)\",\n"
        "       round(sum(approved_queue) / nullif(sum(cold_sends_in_window)::numeric / max(rate_window_days), 0), 1)"
        " AS \"days left\"\n  FROM metrics.queue_runway\n WHERE " + NICHE,
        18, y, 6))
    y += 6

    # 2. Deliverability ---------------------------------------------------------------------------------
    p.append(row("Deliverability", y)); y += 1
    p.append(stat(
        "Permanent-bounce rate, last %d days" % brake_days,
        "The safety brake's own number, for the whole mailbox (send_brake_stats(), which Check Brake trips on): "
        "permanent bounces among confirmed sends since the later of %d days ago and the last cleared "
        "bounce-rate pause. The brake trips strictly over %s%%. Not filtered by niche."
        % (brake_days, brake_pct),
        "SELECT max(brake_rate_pct) AS \"bounce rate %\", max(brake_bounced) AS \"permanent bounces\",\n"
        "       max(brake_sends) AS \"sends\", max(brake_limit_pct) AS \"brake at %\"\n"
        "  FROM metrics.deliverability",
        0, y, 8, h=6,
        thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": brake_pct * 0.7},
                    {"color": "red", "value": brake_pct}], threshold_field="bounce rate %"))
    p.append(stat(
        "Send brake",
        "An open send_pauses row stops Send until the operator clears it (Master Ref Section 9, Workflow 6). "
        "Mailbox-wide.",
        "SELECT CASE WHEN max(open_pauses) = 0 THEN 'Sending: no pause'\n"
        "            ELSE 'PAUSED: ' || max(open_pause_reasons) END AS \"send brake\"\n"
        "  FROM metrics.deliverability",
        8, y, 8, h=6, color_mode="background", fields="/^send brake$/", text_mode="value",
        mappings=[{"type": "regex", "options": {"pattern": "^PAUSED.*", "result": {"color": "red", "index": 0}}},
                  {"type": "regex", "options": {"pattern": "^Sending.*", "result": {"color": "green", "index": 1}}}]))
    p.append(stat(
        "Spam complaints",
        "Counted by the brake: complaints since the last cleared spam-complaint pause, mailbox-wide (any one "
        "pauses Send). Ever: every inbound message flagged spam_complaint, in the selected niches.",
        "SELECT max(brake_complaints) AS \"counted by the brake\", sum(spam_complaints_ever) AS \"ever\"\n"
        "  FROM metrics.deliverability\n WHERE " + NICHE,
        16, y, 8, h=6,
        thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
        threshold_field="counted by the brake"))
    y += 6

    # 3. Replies ----------------------------------------------------------------------------------------
    p.append(row("Replies", y)); y += 1
    p.append(stat(
        "Replies and positive replies",
        "Replies: inbound messages Mailbox Watch classified `reply`. Positive: replies the operator tagged "
        "positive or meeting booked in NocoDB (inbound_messages.reply_outcome, migration 032). Not tagged: "
        "replies with no tag yet.",
        "SELECT sum(total) AS \"replies\", sum(tagged_positive + tagged_meeting_booked) AS \"positive\",\n"
        "       sum(tagged_meeting_booked) AS \"meetings booked\", sum(untagged) AS \"not tagged yet\"\n"
        "  FROM metrics.replies_by_type\n WHERE type = 'reply' AND " + NICHE,
        0, y, 8, h=8))
    p.append(table(
        "What came back, by type",
        "inbound_messages by Mailbox Watch's classification. out-of-office = the auto-reply class (it also "
        "holds DMARC reports and other machine mail). unmatched = mail tied to no lead (always niche none).",
        "SELECT type, sum(last_7_days) AS \"last 7 days\", sum(total) AS \"all time\",\n"
        "       sum(bounce_permanent) AS \"permanent\", sum(bounce_transient) AS \"delay\"\n"
        "  FROM metrics.replies_by_type\n WHERE " + NICHE + "\n GROUP BY type, type_order\n ORDER BY type_order",
        8, y, 16, 8))
    y += 8
    p.append(table(
        "Latest replies",
        "The 20 newest replies and opt-outs matched to a lead. Outcome is the operator's tag in NocoDB "
        "(inbound_messages.reply_outcome, grid 'Replies — set outcome'); set it there. Arm pre-A/B: the lead's "
        "first email predates the template arms (2026-10-19).",
        "SELECT received_at AS \"received\", company_name AS \"company\", country, niche,\n"
        "       coalesce(arm, 'pre-A/B') AS arm, type,\n"
        "       coalesce(outcome, 'not tagged') AS \"outcome\", subject, excerpt\n"
        "  FROM metrics.latest_replies\n WHERE " + NICHE + "\n ORDER BY received_at DESC\n LIMIT 20",
        0, y, 24, 7))
    y += 7

    # 4. A/B per niche ----------------------------------------------------------------------------------
    p.append(row("A/B per niche", y)); y += 1
    p.append(table(
        "Arm A against arm B",
        "Template emails sent, by niche and arm (the arm read from drafts.variant exactly as the Daily Digest "
        "reads it). Replies and positive are leads. No winner is named: an arm is compared only once it has "
        "%d first touches (Master Ref Section 9, Dashboard)." % sample,
        "SELECT niche, arm, sample_progress AS \"first touches\", follow_ups AS \"follow-ups\",\n"
        "       replied_leads AS \"replies\", positive_leads AS \"positive\", reply_rate_pct AS \"reply rate %\",\n"
        "       status\n  FROM metrics.ab_arms\n WHERE " + NICHE + " AND (niche <> 'none' OR first_touches > 0)\n"
        " ORDER BY niche, arm",
        0, y, 24, 6))
    y += 6

    # 5. Funnel and queue -------------------------------------------------------------------------------
    p.append(row("Funnel and queue", y)); y += 1
    p.append(table(
        "Funnel by niche and source",
        "A lead counts at a stage when that stage's record exists: enriched = an enrichments row; scored = a "
        "scores row (disqualified among them); contact found = a contact with an email address; drafted = an "
        "email first touch or follow-up; approved = one of them approved (or sent); sent = a confirmed email; "
        "replied = a send marked replied.",
        "SELECT niche, source, leads, enriched, scored, disqualified, contact_found AS \"contact found\",\n"
        "       drafted, approved, sent, replied\n  FROM metrics.funnel\n WHERE " + NICHE + "\n ORDER BY niche, source",
        0, y, 24, 9, footer_sum=True))
    y += 9
    p.append(table(
        "Held drafts by reason",
        "Every pending draft, counted by hold_reason_class() exactly as the Daily Digest's HELD block counts "
        "them; 'needs a person' is the digest's NEEDS YOU rule.",
        "SELECT hold_class AS \"hold reason\", sum(held) AS \"held\", sum(needs_person) AS \"needs a person\"\n"
        "  FROM metrics.held_by_reason\n WHERE " + NICHE + "\n GROUP BY hold_class\n ORDER BY 2 DESC, 1",
        0, y, 12, 8, footer_sum=True))
    y += 8
    return p


def dashboard(consts):
    _ids[0] = 0
    return {
        "uid": "nova-scout-v1",
        "title": "Nova Scout",
        "description": "Is Nova Scout working? Read-only, from the metrics views (migration 033). Generated by "
                       "dashboard/build_dashboard.py -- edit there, not here.",
        "tags": ["nova-scout"],
        "editable": False,
        "graphTooltip": 0,
        "timezone": "browser",
        "refresh": "1m",
        "time": {"from": "now-14d", "to": "now"},
        "timepicker": {"refresh_intervals": ["1m", "5m", "15m"]},
        "schemaVersion": 41,
        "version": 1,
        "links": [],
        "annotations": {"list": []},
        "templating": {"list": [{
            "name": "niche", "label": "Niche", "type": "query", "datasource": DS,
            "query": "SELECT niche FROM metrics.niche_list ORDER BY niche",
            "definition": "SELECT niche FROM metrics.niche_list ORDER BY niche",
            "multi": True, "includeAll": True, "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
            "refresh": 1, "sort": 1, "hide": 0, "options": [],
        }]},
        "panels": panels(consts),
    }


def all_sql(dash):
    out = [dash["templating"]["list"][0]["query"]]
    for p in dash["panels"]:
        for t in p.get("targets", []):
            out.append(t["rawSql"])
    return out


def check_sql_reads(sqls, views):
    """Every statement is a SELECT, and every relation it reads is a metrics view the migration creates."""
    for sql in sqls:
        if not re.match(r"\s*SELECT\b", sql):
            raise AssertionError("a dashboard query is not a plain SELECT: %r" % sql[:80])
        rels = re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", sql)
        if not rels:
            raise AssertionError("a panel query reads no relation: %r" % sql)
        for rel in rels:
            schema, _, name = rel.partition(".")
            if schema != "metrics" or name not in views:
                raise AssertionError("a panel reads %r -- only migration 033's metrics views are readable "
                                     "(%s)" % (rel, ", ".join(sorted(views))))


def check_reads(dash, views):
    """Every relation a Grafana panel reads is a metrics view the migration creates."""
    check_sql_reads(all_sql(dash), views)


def page_sql():
    """Every statement the custom page's server (web/server.py) can send."""
    web = os.path.dirname(PAGE_SERVER)
    if web not in sys.path:
        sys.path.insert(0, web)
    import importlib.util
    spec = importlib.util.spec_from_file_location("nova_dashboard_server", PAGE_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.all_sql()


# ---------------------------------------------------------------------------------------------------------
# The multi-tenant dashboard (tenants mode of web/server.py; docs/tenancy.md section 8d)
# ---------------------------------------------------------------------------------------------------------
CONTROL_MIGRATION = os.path.join(ROOT, "postgres", "control", "010_dashboard_auth.sql")
CADDY_SITE = os.path.join(ROOT, "deploy", "caddy", "sites", "app.caddy")
CLOUD_SITE = os.path.join(ROOT, "deploy", "sites", "cloud.json")
TENANT_LOADER = os.path.join(ROOT, "tenants", "tenant.py")
AUTH = os.path.join(HERE, "web", "auth.py")

# What the dashboard's control role may do, table by table (migration 010's grants say the same).
CONTROL_READ = {"dashboard_users", "site_lock"}
CONTROL_WRITE = {"dashboard_sessions": {"INSERT", "UPDATE", "DELETE"}, "login_attempts": {"INSERT", "DELETE"}}
CONTROL_GRANTS = {"dashboard_users": {"SELECT"}, "site_lock": {"SELECT"},
                  "dashboard_sessions": {"SELECT", "INSERT", "UPDATE", "DELETE"},
                  "login_attempts": {"SELECT", "INSERT", "DELETE"}}


def _load_web(name, path):
    web = os.path.dirname(PAGE_SERVER)
    if web not in sys.path:
        sys.path.insert(0, web)
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def control_sql():
    """Every statement the server can send to the control database."""
    return _load_web("nova_dashboard_server_c", PAGE_SERVER).control_sql()


def check_control_sql(sqls):
    """One plain statement each; it touches only the four control tables; it writes only sessions and login
    attempts; a request's values can only be $n parameters (no quoting, no formatting holes)."""
    allowed = CONTROL_READ | set(CONTROL_WRITE)
    for sql in sqls:
        verb = re.match(r"\s*(SELECT|INSERT|UPDATE|DELETE)\b", sql)
        if not verb:
            raise AssertionError("a control statement is not SELECT/INSERT/UPDATE/DELETE: %r" % sql[:80])
        if ";" in sql or re.search(r"%[sdr(]|\{\w*\}|\$NICHES|--|/\*", sql):
            raise AssertionError("a control statement carries a formatting hole, a comment or a second statement: %r"
                                 % sql[:80])
        literals = re.findall(r"'([^']*)'", sql)
        if [x for x in literals if x not in ("-infinity", "2 days")]:
            raise AssertionError("a control statement carries a string literal (values go as $n): %r" % sql[:80])
        rels = re.findall(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+([A-Za-z_][\w.]*)", sql)
        if not rels:
            raise AssertionError("a control statement reads no table: %r" % sql[:80])
        for rel in rels:
            if rel not in allowed:
                raise AssertionError("a control statement touches %r -- only %s" % (rel, ", ".join(sorted(allowed))))
        if verb.group(1) != "SELECT":
            target = re.match(r"\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", sql).group(1)
            if verb.group(1) not in CONTROL_WRITE.get(target, set()):
                raise AssertionError("the dashboard may not %s %s" % (verb.group(1), target))


def check_server_source(server):
    """Every control statement is sent with bound parameters; tenant data is read only through
    auth.dash_names(); the server never names a tenant from the request."""
    runs = re.findall(r"self\._run\(([^,]+),", server)
    if not runs or any(not re.fullmatch(r"C_[A-Z_]+", r.strip()) for r in runs):
        raise AssertionError("PgControl._run must be given only the C_* statements: %r" % runs)
    if "database, role = auth.dash_names(tenant_id)" not in server:
        raise AssertionError("fetch_tenant() must take the database and role from auth.dash_names()")
    if len(re.findall(r"self\.connect\(", server)) != 2:
        raise AssertionError("web/server.py opens a tenant connection somewhere other than fetch_tenant/fetch_legacy")
    reads = re.findall(r"""(?:query|headers|form|url|path)(?:\.get(?:_all)?\(|\[)["'][^"']*tenant""", server, re.I)
    if reads != ['form["tenant'] or 'self.app.switch(sess, form["tenant"])' not in server:
        raise AssertionError("web/server.py reads a tenant from the request other than the operator's selector "
                             "form (%r)" % reads)
    if "self.tenant = session_tenant if self.operator else user_tenant" not in server:
        raise AssertionError("a client session's tenant must be its user row's")


def check_names(auth_src, loader_src):
    """The dashboard's copy of the tenant-id rule and of the database/role names is tenants/tenant.py's."""
    def grab(src, what, pattern):
        m = re.search(pattern, src, re.S)
        if not m:
            raise AssertionError("%s not found" % what)
        return m.group(1)
    for what, pattern in (("ID_RE", r'ID_RE = re\.compile\((r"[^"]+")\)'),
                          ("RESERVED", r"RESERVED = frozenset\(\[(.*?)\]\)")):
        a, b = grab(auth_src, "web/auth.py " + what, pattern), grab(loader_src, "tenants/tenant.py " + what, pattern)
        if sorted(re.findall(r'"([^"]+)"', a)) != sorted(re.findall(r'"([^"]+)"', b)) or (what == "ID_RE" and a != b):
            raise AssertionError("web/auth.py's %s is not tenants/tenant.py's" % what)
    if '"data": "db_" + tenant_id' not in loader_src or '"dash": "t_%s_dash" % tenant_id' not in loader_src:
        raise AssertionError("tenants/tenant.py db_names() changed: update web/auth.py dash_names() with it")
    if 'return "db_" + tenant_id, "t_%s_dash" % tenant_id' not in auth_src:
        raise AssertionError("web/auth.py dash_names() is not db_<id> / t_<id>_dash (docs/tenancy.md section 7)")


def check_control_migration(sql):
    """Migration 010 grants scout_dash_auth exactly CONTROL_GRANTS and nothing else; no password in it."""
    if re.search(r"(?i)\bPASSWORD\s+'", sql):
        raise AssertionError("010 holds a password")
    granted = {}
    for privs, tables in re.findall(r"^GRANT ([A-Z, ]+) ON (?!DATABASE|SCHEMA|FUNCTION)([\w, ]+) TO scout_dash_auth;",
                                    sql, re.M):
        for t in tables.split(","):
            granted.setdefault(t.strip(), set()).update(p.strip() for p in privs.split(","))
    if granted != CONTROL_GRANTS:
        raise AssertionError("010 grants scout_dash_auth %r, expected %r" % (granted, CONTROL_GRANTS))
    for line in re.findall(r"^GRANT .* TO scout_dash_auth;", sql, re.M):
        if re.search(r"\bALL\b|SUPERUSER|CREATE|TRUNCATE|REFERENCES|TRIGGER", line):
            raise AssertionError("010 grants too much: %s" % line)
    if "dashboard_session_tenant_guard" not in sql or "owner_tenant IS NOT NULL AND NEW.tenant_id IS DISTINCT FROM" not in sql:
        raise AssertionError("010 no longer refuses a client session on another tenant")


def check_caddy(caddy, cloud):
    """The app site block: the cloud site's domain, proxied to the dashboard service on its own port, the
    client's address set by Caddy (not passed through from the request)."""
    domain = cloud.get("domain")
    if not re.search(r"^%s \{$" % re.escape(domain or "<none>"), caddy, re.M):
        raise AssertionError("deploy/caddy/sites/app.caddy must serve exactly %s (deploy/sites/cloud.json)" % domain)
    port = re.search(r"^PORT = (\d+)$", read(PAGE_SERVER), re.M).group(1)
    if not re.search(r"^\s+reverse_proxy dashboard:%s \{$" % port, caddy, re.M):
        raise AssertionError("app.caddy must reverse_proxy to dashboard:%s" % port)
    if not re.search(r"^\s+header_up X-Forwarded-For \{remote_host\}$", caddy, re.M):
        raise AssertionError("app.caddy must set X-Forwarded-For to the client's address itself")
    if re.search(r"(?m)^\s*(?:file_server|php_fastcgi|basicauth|basic_auth)\b", caddy):
        raise AssertionError("app.caddy serves only the dashboard")
    if re.search(r"(?m)^\s+reverse_proxy (?!dashboard:)", caddy):
        raise AssertionError("app.caddy proxies to something other than the dashboard (n8n and NocoDB are never public)")


TENANT_SERVICE_ENV = {"SCOUT_DASHBOARD_MODE", "SCOUT_SITE", "SCOUT_DASHBOARD_TLS", "SCOUT_DASHBOARD_TRUST_PROXY",
                      "SCOUT_DASHBOARD_ALLOWED_HOSTS", "SCOUT_DASH_SECRETS_FILE", "SCOUT_DASH_AUTH_PASSWORD",
                      "SCOUT_DASHBOARD_SESSION_KEY", "SCOUT_DASHBOARD_DB_HOST", "SCOUT_DASHBOARD_DB_PORT",
                      "PYTHONDONTWRITEBYTECODE"}


def check_tenant_service(svc, python_image):
    """A tenants-mode `dashboard` service (W1's base compose): the sidecars' pinned image, read-only, nobody,
    127.0.0.1 only, and no environment beyond the dashboard's own (dash passwords: TENANT_<ID>_DB_DASH_PASSWORD)."""
    image = re.search(r"^    image: (\S+)\s*$", svc, re.M)
    if not image or image.group(1) != python_image:
        raise AssertionError("the tenants dashboard service must use the pinned python image %s" % python_image)
    for needed in ("read_only: true", 'user: "65534:65534"', "mem_limit:", "SCOUT_DASHBOARD_MODE: tenants"):
        if needed not in svc:
            raise AssertionError("the tenants dashboard service must carry %s" % needed)
    if not re.search(r"/opt/novascout/dashboard:ro\b", svc):
        raise AssertionError("the tenants dashboard service must mount dashboard/web read-only")
    for port in re.findall(r"^\s+- \"?([^\"\n]+?)\"?\s*$", svc.split("ports:", 1)[1], re.M) if "ports:" in svc else []:
        if not port.startswith("127.0.0.1:"):
            raise AssertionError("the tenants dashboard service publishes %s beyond 127.0.0.1" % port)
    env = re.search(r"^    environment:\n((?:      \S.*\n)+)", svc, re.M)
    for name in set(re.findall(r"^      (\w+):", env.group(1), re.M)) if env else set():
        if name not in TENANT_SERVICE_ENV and not re.fullmatch(r"TENANT_[A-Z][A-Z0-9]{2,19}_DB_DASH_PASSWORD", name):
            raise AssertionError("the tenants dashboard service may not be given %s" % name)


def check_deploy_services(compose_root=ROOT):
    """Every compose file under deploy/ that defines a `dashboard` service passes check_tenant_service()."""
    python_image = re.search(r"^    image: (python:\S+)\s*$", read(COMPOSE), re.M).group(1)
    found = 0
    for dirpath, _, files in os.walk(os.path.join(compose_root, "deploy")):
        for f in files:
            if f.endswith((".yml", ".yaml")):
                text = read(os.path.join(dirpath, f))
                m = re.search(r"^  dashboard:\n(.*?)(?=^  \S|^\S|\Z)", text, re.S | re.M)
                if m:
                    check_tenant_service(m.group(1), python_image)
                    found += 1
    return found


def check_tenancy():
    server = read(PAGE_SERVER)
    check_control_sql(control_sql())
    check_server_source(server)
    check_names(read(AUTH), read(TENANT_LOADER))
    check_control_migration(read(CONTROL_MIGRATION))
    check_caddy(read(CADDY_SITE), json.loads(read(CLOUD_SITE)))
    check_deploy_services()


def build():
    doc, sql = read(MASTER_REF), read(MIGRATION)
    consts = check_sources(doc, sql, read(COMPOSE), read(SENDTRACK_BUILD))
    dash = dashboard(consts)
    check_reads(dash, migration_views(sql))
    check_sql_reads(page_sql(), migration_views(sql))
    check_tenancy()
    return dash, consts


def render(dash):
    return json.dumps(dash, indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    dash, consts = build()
    text = render(dash)
    with io.open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print("wrote %s: %d panels, %d queries, all on metrics views" %
          (os.path.relpath(OUT, ROOT), sum(1 for p in dash["panels"] if p["type"] != "row"), len(all_sql(dash))))
    print("  brake %d days / %s%%, A/B sample %d per arm, sender day %s" %
          (consts["brake_days"], consts["brake_pct"], consts["ab_sample_per_arm"], consts["sender_zone"]))
    sys.exit(0)
