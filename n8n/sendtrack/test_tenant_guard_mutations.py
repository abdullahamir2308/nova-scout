"""Proves every W3 guard fails a test when it is broken: test_tenant_guards.js must FAIL on each mutation.

    python n8n/sendtrack/test_tenant_guard_mutations.py

Same method as test_followup_mutations.py: each mutation is made in a temp copy of n8n/sendtrack and
n8n/drafting, and the suite run there. The SQL half of the site lock (Claim Send, Write Follow-Up, the Reply
Assistant's queues, Load Digest, ...) is mutated by test_tenant_guards_sql.py itself.

Exits non-zero if any mutation survives.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DRAFTING = os.path.join(HERE, "..", "drafting")
DECIDE = os.path.join("sendtrack", "code_decide.js")
REPLY = os.path.join("sendtrack", "code_reply_decide.js")
CLASSIFY = os.path.join("sendtrack", "code_classify_reply.js")
TEMPLATE = os.path.join("drafting", "code_template.js")
SITE = os.path.join("drafting", "code_site_template.js")

# (label, file, old, new) -- each `old` must occur exactly once.
MUTATIONS = [
    # the site lock
    ("Decide Send ignores site_state", DECIDE,
     "const siteActive = str(state.site_state) === SITE_STATE_ACTIVE;", "const siteActive = true;"),
    ("Decide Send treats a missing row as active", DECIDE,
     "const siteActive = str(state.site_state) === SITE_STATE_ACTIVE;",
     "const siteActive = !str(state.site_state) || str(state.site_state) === SITE_STATE_ACTIVE;"),
    ("Decide Send accepts 'ACTIVE'", DECIDE,
     "const siteActive = str(state.site_state) === SITE_STATE_ACTIVE;",
     "const siteActive = str(state.site_state).toLowerCase() === SITE_STATE_ACTIVE;"),
    ("a standby site still sends the brake alert", DECIDE,
     "brakeAlert(siteActive ? pauses : [], ", "brakeAlert(pauses, "),
    ("Decide Reply Send ignores site_state", REPLY,
     "  if (dStr(state.site_state) !== 'active') {", "  if (false) {"),
    # the opt-out line
    ("the baked client kind is ignored", DECIDE, "TENANT_KIND === 'client' || ", ""),
    ("settings.tenant_kind is ignored", DECIDE, "str(state.tenant_kind) === 'client' ||", "false ||"),
    ("settings.opt_out_enabled is ignored", DECIDE, "str(state.opt_out_enabled) === 'true'", "false"),
    ("the last line is not checked", DECIDE,
     "  if (lines[lines.length - 1] !== rule.text) return 'opt-out-line-not-last';\n", ""),
    ("a repeated line passes", DECIDE,
     "  if (lines.filter(function (ln) { return ln === rule.text; }).length !== 1) return 'opt-out-line-repeated';\n",
     ""),
    ("a line glued to the signature passes", DECIDE,
     "  if (lines.length < 3 || lines[lines.length - 2] !== '') return 'opt-out-line-not-separated';\n", ""),
    ("no text to check against -> sends anyway (per draft)", DECIDE,
     "  if (!rule.text) return 'opt-out-text-unset';", "  if (!rule.text) return null;"),
    ("no text to check against -> sends anyway (the tick)", DECIDE,
     "  if (rule.required && !rule.text) {", "  if (false) {"),
    ("ineligibility() skips the opt-out check", DECIDE,
     "  const optOut = optOutProblem(body, rule);", "  const optOut = null;"),
    ("decide() does not pass the rule", DECIDE, "const why = ineligibility(c, rule);", "const why = ineligibility(c);"),
    # the warm-up per mailbox
    ("settings.warmup_start is ignored", DECIDE,
     "  if (pin.day !== null) firstDay = pin.day;\n  else if (first !== null)", "  if (first !== null)"),
    ("settings.daily_cap is ignored", DECIDE, "Math.min(weekCeiling, cap.cap)", "weekCeiling"),
    ("settings.daily_cap can raise the ceiling above 50", DECIDE, "Math.min(Number(v), top)", "Number(v)"),
    ("an unreadable setting does not stop the tick", DECIDE,
     "  if (w.setting_problems.length) return stop(", "  if (false) return stop("),
    ("an impossible date is accepted", DECIDE,
     " || new Date(t).toISOString().slice(0, 10) !== v", ""),
    ("a future pin gives week 0", DECIDE,
     "dayIndex = Math.max(0, Math.round((senderDayStart(today) - senderDayStart(firstDay)) / MS_DAY));",
     "dayIndex = Math.round((senderDayStart(today) - senderDayStart(firstDay)) / MS_DAY);"),
    # Mailbox Watch
    ("the tenant's line is not stripped from a reply", CLASSIFY,
     "  if (TENANT_OPT_OUT_RE) t = t.replace(TENANT_OPT_OUT_RE, ' ');\n", ""),
    ("a re-wrapped line is not recognised", CLASSIFY, "}).join('\\\\s+'), 'gi')", "}).join(' '), 'gi')"),
    ("the retired sentence is no longer stripped", CLASSIFY,
     "  let t = String(text).split(OPT_OUT).join(' ');", "  let t = String(text);"),
    # the templates
    ("withOptOut() never appends", TEMPLATE, "  if (!OPT_OUT_LINE) return body;", "  return body;"),
    ("withOptOut() glues the line to the signature", TEMPLATE,
     "  return String(body).replace(/\\s+$/, '') + '\\n\\n' + OPT_OUT_LINE;",
     "  return String(body).replace(/\\s+$/, '') + '\\n' + OPT_OUT_LINE;"),
    ("the CRO first touch has no line", TEMPLATE,
     "    body: withOptOut(lines.concat(SIGN_OFF).join('\\n')),", "    body: lines.concat(SIGN_OFF).join('\\n'),"),
    ("a CRO follow-up has no line", TEMPLATE,
     "    body: withOptOut(lines.concat(SIGN_OFF, ['',", "    body: (lines.concat(SIGN_OFF, ['',"),
    ("the line before the quoted first email, not last", TEMPLATE,
     "    body: withOptOut(lines.concat(SIGN_OFF, ['', 'On ' + when + ', ' + SIGN_OFF[1] + ' wrote:', quoted]).join('\\n')),",
     "    body: withOptOut(lines.concat(SIGN_OFF).join('\\n')) + '\\n\\nOn ' + when + ', ' + SIGN_OFF[1] + ' wrote:\\n' + quoted,"),
    ("amitrix ships with the line on", TEMPLATE, 'const OPT_OUT_LINE = "";', 'const OPT_OUT_LINE = "Reply no.";'),
    ("the site first touch has no line", SITE,
     "    body: withOptOut(lines.concat(SITE_SIGN_OFF).join('\\n')),", "    body: lines.concat(SITE_SIGN_OFF).join('\\n'),"),
    ("a site follow-up has no line", SITE,
     "    body: withOptOut(lines.concat(SITE_SIGN_OFF, ['',", "    body: (lines.concat(SITE_SIGN_OFF, ['',"),
]


def run_suite(workdir):
    p = subprocess.run(["node", os.path.join(workdir, "sendtrack", "test_tenant_guards.js")], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    fails = [ln.strip()[5:] for ln in p.stdout.splitlines() if ln.strip().startswith("FAIL ")]
    if p.returncode != 0 and not fails:
        err = [ln for ln in p.stdout.splitlines() if re.match(r"\w*Error:", ln.strip())]
        fails = ["suite crashed: " + (err[0].strip() if err else "non-zero exit")]
    return p.returncode, fails, p.stdout


def workdir():
    tmp = tempfile.mkdtemp(prefix="novascout-w3mut-")
    shutil.copytree(HERE, os.path.join(tmp, "sendtrack"), ignore=shutil.ignore_patterns("__pycache__", "dryrun"))
    shutil.copytree(DRAFTING, os.path.join(tmp, "drafting"), ignore=shutil.ignore_patterns("__pycache__"))
    return tmp


def main():
    base = workdir()
    rc, fails, out = run_suite(base)
    shutil.rmtree(base, ignore_errors=True)
    if rc != 0:
        print(out)
        raise SystemExit("baseline: test_tenant_guards.js does not pass unmutated -- fix that first")
    print("baseline: test_tenant_guards.js passes unmutated\n")
    survived = []
    for label, rel, old, new in MUTATIONS:
        work = workdir()
        p = os.path.join(work, rel)
        with open(p, encoding="utf-8") as fh:
            src = fh.read().replace("\r\n", "\n")
        n = src.count(old)
        if n != 1:
            shutil.rmtree(work, ignore_errors=True)
            raise SystemExit("mutation %r: its anchor occurs %d times in %s (want exactly 1)" % (label, n, rel))
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(src.replace(old, new))
        rc, fails, _ = run_suite(work)
        shutil.rmtree(work, ignore_errors=True)
        if rc == 0:
            survived.append(label)
            print("  SURVIVED  %s" % label)
        else:
            print("  killed    %s  (%d failing: %s)" % (label, len(fails), fails[0] if fails else "?"))
    print("\n%d mutations, %d killed, %d survived" % (len(MUTATIONS), len(MUTATIONS) - len(survived), len(survived)))
    if survived:
        sys.exit(1)


if __name__ == "__main__":
    main()
