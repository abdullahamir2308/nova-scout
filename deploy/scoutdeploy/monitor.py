"""Site health: every tenant's n8n, Postgres, the sidecars and the base services, plus disk and memory -- and
an email to the operator when something is down, in IMAP Health's style (n8n/sendtrack/code_health.js):
nothing on one bad check (confirm_after consecutive failing checks first), then ONE email per episode, a new
one only if a new problem joins it, and one email when everything is OK again.

    python deploy/scout.py monitor --site cloud        # every 5 minutes: cron on the server, Task Scheduler on the PC

Mail settings come only from deploy/secrets/<base env of the site> (SCOUT_ALERT_TO, SCOUT_ALERT_FROM,
SCOUT_ALERT_SMTP_HOST, _PORT, _USER, _PASSWORD, _TLS = starttls|ssl|none) -- never from the process environment,
which on this PC holds the live mailbox's credentials. Without SCOUT_ALERT_TO no email is sent; the problems are
printed and the exit code is 1.

On the PC, Docker Desktop not running is not a failure (PC mode runs only while the operator starts Docker,
plan D2a): the check exits quietly. On the cloud, an unreachable Docker daemon is itself the alert.
State (the current episode) lives in deploy/state/<site>/monitor.json.
"""
import ctypes
import io
import json
import os
import shutil
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import sites
from .common import DeployError, REPO, log, now_utc, state_dir, tenant
from .generate import base_secrets, manifest

DEFAULTS = {"confirm_after": 2, "disk_pct": 85, "mem_avail_pct": 10}
TENANT_SERVICES = ("n8n", "imap-health", "smtp-send")


def _state_path(site):
    return os.path.join(state_dir(site), "monitor.json")


def load_state(site):
    try:
        with io.open(_state_path(site), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"problems": {}, "consecutive": 0, "failing_since": None, "alerted": [], "alerted_at": None}


def save_state(site, st):
    os.makedirs(state_dir(site), exist_ok=True)
    with io.open(_state_path(site), "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=2, sort_keys=True)


def container_problem(site, name):
    p = sites.docker(site, ["inspect", "-f", "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}"
                                            "{{end}}|{{.RestartCount}}", name], check=False, timeout=30)
    if p.returncode != 0:
        return "missing"
    status, health, _ = (p.stdout.strip().split("|") + ["", ""])[:3]
    if status != "running":
        return status or "not running"
    if health and health not in ("healthy", "starting"):
        return "health " + health
    return None


def mem_avail_pct():
    try:
        if sys.platform.startswith("linux"):
            vals = {}
            with io.open("/proc/meminfo") as fh:
                for ln in fh:
                    k, v = ln.split(":", 1)
                    vals[k] = int(v.split()[0])
            return 100.0 * vals["MemAvailable"] / vals["MemTotal"]
        if sys.platform == "win32":
            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return 100.0 * m.ullAvailPhys / m.ullTotalPhys
    except Exception:  # noqa: BLE001 -- no reading is not a problem report
        return None
    return None


def check(site, cfg_over=None, ignore=()):
    """{problem key: description} -- empty when healthy. None when there is nothing to check (PC, Docker off)."""
    c = dict(DEFAULTS, **(cfg_over or {}))
    cfg = sites.config(site)
    problems = {}
    if not sites.reachable(site):
        if site == "pc" or not cfg.get("public"):
            return None
        return {"docker": "the Docker daemon on %s is not answering" % site}
    m = manifest(site)
    base = sites.base_project(cfg)
    svcs = ["postgres", "dashboard", "nocodb"] + (["caddy"] if cfg.get("public") else []) + \
        (["smtp-sink"] if "sink" in m["profiles"] else []) + (["grafana"] if "grafana" in m["profiles"] else [])
    for svc in svcs:
        name = sites.container(base, svc)
        if name in ignore or svc in ignore:
            continue
        why = container_problem(site, name)
        if why:
            problems["base/" + svc] = "%s is %s" % (svc, why)
    if "base/postgres" not in problems:
        p = sites.docker(site, ["exec", sites.pg_container(cfg), "pg_isready", "-U",
                                base_secrets(site)["SCOUT_PG_SUPERUSER"], "-d", "postgres"], check=False, timeout=30)
        if p.returncode != 0:
            problems["base/postgres"] = "Postgres does not accept connections (pg_isready: %s)" % p.stdout.strip()
    for tid in sorted(m["tenants"]):
        proj = sites.tenant_project(cfg, tid)
        for svc in TENANT_SERVICES:
            name = sites.container(proj, svc)
            if name in ignore:
                continue
            why = container_problem(site, name)
            if why:
                problems["%s/%s" % (tid, svc)] = "%s of tenant %s is %s" % (svc, tid, why)
        if "%s/n8n" % tid not in problems:
            p = sites.docker(site, ["exec", sites.container(proj, "n8n"), "node", "-e",
                                    "fetch('http://127.0.0.1:5678/healthz').then(r=>process.exit(r.ok?0:1))"
                                    ".catch(()=>process.exit(1))"], check=False, timeout=30)
            if p.returncode != 0:
                problems["%s/n8n" % tid] = "n8n of tenant %s is running but /healthz does not answer" % tid
    root = os.environ.get("SCOUT_MONITOR_DISK_PATH") or ("/" if os.name != "nt" else os.path.splitdrive(REPO)[0] + "\\")
    du = shutil.disk_usage(root)
    pct = 100.0 * du.used / du.total
    if pct >= c["disk_pct"]:
        problems["disk"] = "disk %s is %.0f%% full (threshold %d%%)" % (root, pct, c["disk_pct"])
    ma = mem_avail_pct()
    if ma is not None and ma < c["mem_avail_pct"]:
        problems["memory"] = "only %.0f%% of memory is available (threshold %d%%)" % (ma, c["mem_avail_pct"])
    return problems


def decide(st, problems, confirm_after, now):
    """IMAP Health's rules. Returns (alert_kind|None, new_state)."""
    healthy = not problems
    st = dict(st)
    if healthy:
        kind = "recovered" if st.get("alerted") else None
        prev = dict(st.get("problems") or {})
        new = {"problems": {}, "consecutive": 0, "failing_since": None, "alerted": [], "alerted_at": None,
               "last_episode": {"problems": prev, "from": st.get("failing_since"), "until": now,
                                "alerted": st.get("alerted")} if kind else st.get("last_episode")}
        return kind, new
    st["consecutive"] = int(st.get("consecutive") or 0) + 1
    st["failing_since"] = st.get("failing_since") or now
    st["problems"] = problems
    kind = None
    if st["consecutive"] >= confirm_after:
        alerted = set(st.get("alerted") or [])
        if not alerted or set(problems) - alerted:
            kind = "problem"
    return kind, st


def compose_mail(site, kind, st, problems, now):
    lines = []
    if kind == "problem":
        subject = "[Nova Scout] Site health (%s): %s" % (site, "; ".join(problems[k] for k in sorted(problems)))
        for k in sorted(problems):
            lines.append("- " + problems[k])
        lines.append("")
        lines.append("Failing since %s (%d consecutive checks); checked %s." % (st["failing_since"], st["consecutive"],
                                                                              now))
        lines.append("Look with: docker ps -a --filter name=%s   (then docker logs <container>)."
                     % sites.config(site)["prefix"])
        lines.append("No more email while this lasts unless a new problem joins it, and one email when it clears.")
    else:
        ep = st["last_episode"]
        subject = "[Nova Scout] Site health (%s): OK again" % site
        lines.append("Site %s is OK again: every container is running and answering." % site)
        lines.append("It was: %s -- from %s until %s." % ("; ".join(ep["problems"][k] for k in sorted(ep["problems"]))
                                                          or "?", ep["from"], ep["until"]))
    return subject[:200], "\n".join(lines)


def send_mail(site, subject, text):
    sec = base_secrets(site)
    to = sec.get("SCOUT_ALERT_TO", "")
    host = sec.get("SCOUT_ALERT_SMTP_HOST", "")
    if not (to and host):
        log("monitor: no SCOUT_ALERT_TO / SCOUT_ALERT_SMTP_HOST for %s -- not emailed: %s" % (site, subject))
        return False
    port = int(sec.get("SCOUT_ALERT_SMTP_PORT") or 587)
    mode = sec.get("SCOUT_ALERT_TLS", "starttls")
    msg = EmailMessage()
    msg["From"] = sec.get("SCOUT_ALERT_FROM") or sec.get("SCOUT_ALERT_SMTP_USER") or to
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain="scout.invalid")
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    ctx = ssl.create_default_context()
    server = smtplib.SMTP_SSL(host, port, timeout=30, context=ctx) if mode == "ssl" else \
        smtplib.SMTP(host, port, timeout=30)
    with server:
        if mode == "starttls":
            server.starttls(context=ctx)
        if sec.get("SCOUT_ALERT_SMTP_USER"):
            server.login(sec["SCOUT_ALERT_SMTP_USER"], sec.get("SCOUT_ALERT_SMTP_PASSWORD", ""))
        server.send_message(msg)
    return True


def run_once(site, confirm_after=None, ignore=(), cfg_over=None):
    now = now_utc()
    problems = check(site, cfg_over, ignore)
    if problems is None:
        log("monitor %s: Docker is not running -- PC mode, nothing to check" % site)
        return {"checked": False}
    st = load_state(site)
    kind, new = decide(st, problems, confirm_after or DEFAULTS["confirm_after"], now)
    sent = False
    if kind:
        subject, text = compose_mail(site, kind, new, problems, now)
        try:
            sent = send_mail(site, subject, text)
        except Exception as e:  # noqa: BLE001 -- an alert SMTP did not take is retried on the next check
            log("monitor %s: email not accepted (%s); retried next check" % (site, e))
            sent = False
        if kind == "problem" and sent:
            new["alerted"] = sorted(set(new.get("alerted") or []) | set(problems))
            new["alerted_at"] = now
        if kind == "recovered" and not sent:
            new = dict(st)   # keep the episode and its alert stamp: the all-clear is sent on the next check
    save_state(site, new)
    log("monitor %s: %s%s" % (site, "healthy" if not problems else "; ".join(sorted(problems)),
                              (" -> %s email %s" % (kind, "sent" if sent else "NOT sent")) if kind else ""))
    return {"checked": True, "problems": problems, "alert": kind, "sent": sent}
