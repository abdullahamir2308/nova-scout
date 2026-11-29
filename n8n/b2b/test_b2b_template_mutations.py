"""Proves the b2b template's rules fail the BUILD when broken: python n8n/b2b/test_b2b_template_mutations.py

Each mutation breaks one rule in a temp copy of code_b2b_template.js; the real build_workflow.py is then run
for a dry tenant against that copy (B2B_TEMPLATE_FILE) and must exit non-zero. Logic mutations the build
cannot see from the outside are also run against test_b2b_units.js, and must fail one of the two. A rule that
can be broken without anything failing is a rule nobody is checking. Exits non-zero if a mutation survives.
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import b2b_testenv as T  # noqa: E402

TARGET = os.path.join(HERE, "code_b2b_template.js")

# (label, must the BUILD fail?, old, new) -- `old` occurs exactly once.
MUTATIONS = [
    # the three the plan names
    ("an invented claim, pushed by the code", True,
     "  lines.push(picked.ask.body, '');",
     "  lines.push('We guarantee you twice the bookings in a month.', '');\n  lines.push(picked.ask.body, '');"),
    ("an invented claim, in a template line", True,
     'const INTRO_LINE = "I\'m {sender_name}, {sender_title}.";',
     'const INTRO_LINE = "I\'m {sender_name}, {sender_title}. We help warehouses grow.";'),
    ("an invented claim, appended to the offer", True,
     "  const offer = [picked.description.body]",
     "  const offer = ['Trusted by 500 companies.', picked.description.body]"),
    ("a second URL, added by the code", True,
     "  lines.push(picked.ask.body, '');",
     "  lines.push('More: https://acme.example/more', '');\n  lines.push(picked.ask.body, '');"),
    ("a second URL, in a template line", True,
     'const FACT_LINE_COMPANY = "I came across {company} while looking at businesses like yours.";',
     'const FACT_LINE_COMPANY = "I came across {company} while looking at businesses like yours (www.acme.example).";'),
    ("the opt-out line dropped", True,
     "  return OPT_OUT_TEXT ? b + '\\n\\n' + OPT_OUT_TEXT : b;", "  return b;"),
    ("the opt-out line without its blank line", True,
     "  return OPT_OUT_TEXT ? b + '\\n\\n' + OPT_OUT_TEXT : b;", "  return OPT_OUT_TEXT ? b + '\\n' + OPT_OUT_TEXT : b;"),
    ("the opt-out line before the signature", True,
     "  const body = withOptOut(lines.concat(SIGN_OFF).join('\\n'));",
     "  const body = lines.concat([OPT_OUT_TEXT, ''], SIGN_OFF).join('\\n');"),
    ("the opt-out line dropped from follow-ups only", True,
     "  const body = withOptOut(lines.concat(SIGN_OFF, ['', fill(QUOTE_HEADER",
     "  const body = (lines.concat(SIGN_OFF, ['', fill(QUOTE_HEADER"),
    # the rest of the rules
    ("the follow-up wording", True,
     "won't follow up again after this.", "will not write again."),
    ("the subject wording", True,
     'const SUBJECT = "A question for {company}";', 'const SUBJECT = "Quick question for {company}";'),
    ("the sign-off is not the tenant's sender", True,
     "const SIGN_OFF = [SIGN_OFF_LINE, SENDER_NAME, SENDER_TITLE];", "const SIGN_OFF = [SIGN_OFF_LINE, 'Abdullah Amir', SENDER_TITLE];"),
    ("HTML in the email", True,
     "  lines.push(picked.ask.body, '');", "  lines.push('<b>' + picked.ask.body + '</b>', '');"),
    ("a tracking parameter", True,
     "  if (picked.link) lines.push(picked.link.body, '');",
     "  if (picked.link) lines.push(picked.link.body + '?utm_source=scout', '');"),
    ("a model call", True,
     "const MIN_MESSAGE_WORDS = 20;", "const MIN_MESSAGE_WORDS = 20;\nconst MODEL_URL = 'http://host.docker.internal:11434/api/generate';"),
    ("the rules section reads n8n data", True,
     "const MIN_MESSAGE_WORDS = 20;", "const MIN_MESSAGE_WORDS = 20;\nconst EARLY = $input;"),
    ("renderFollowUp's signature changes", True,
     "function renderFollowUp(f) {", "function renderFollowUp(f, extra) {"),
    ("the description is no longer required", True,
     "const CLAIMS_REQUIRED = ['description', 'ask'];", "const CLAIMS_REQUIRED = ['ask'];\nconst _IGNORED = 1;"),
    # caught by the unit suite (the build never sees an unchecked fact: it only renders checked ones)
    ("an unchecked website fact is printed", False,
     "  if (!f || typeof f !== 'object' || f.checked !== true || !str(f.source_url)) return '';",
     "  if (!f || typeof f !== 'object') return '';"),
    ("a role inbox is greeted by name", False,
     "  if (isRoleInbox(e)) return 'role-inbox';\n", ""),
    ("the second description is used", False,
     "    if (!c || CLAIM_ORDER.indexOf(c.slot) === -1 || by[c.slot] || !str(c.body) || !str(c.code)) return;",
     "    if (!c || CLAIM_ORDER.indexOf(c.slot) === -1 || !str(c.body) || !str(c.code)) return;"),
]


def run_units(path):
    env = dict(os.environ, B2B_TEMPLATE_FILE=path)
    p = subprocess.run(["node", os.path.join(HERE, "test_b2b_units.js")], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", cwd=HERE, env=env)
    return p.returncode


def main():
    tmp = T.tmpdir("b2b-mut-")
    try:
        T.make_tenants(tmp)
        rc, out, _ = T.run_build(tmp)
        if rc != 0:
            print(out)
            raise SystemExit("baseline: the build fails unmutated -- fix that first")
        print("baseline: the build passes unmutated\n")
        with open(TARGET, encoding="utf-8", newline="") as fh:
            src = fh.read().replace("\r\n", "\n")
        survived = []
        for label, build_must_fail, old, new in MUTATIONS:
            n = src.count(old)
            if n != 1:
                raise SystemExit("mutation %r: its anchor occurs %d times (want exactly 1)" % (label, n))
            path = os.path.join(tmp, "mutated.js")
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(src.replace(old, new))
            rc, out, _ = T.run_build(tmp, extra_env={"B2B_TEMPLATE_FILE": path},
                                     out=os.path.join(tmp, "mutbuild", "workflows"))
            build_failed = rc != 0
            why = (out.strip().splitlines() or ["?"])[-1][:150]
            if build_must_fail:
                killed = build_failed
            else:
                killed = build_failed or run_units(path) != 0
            if killed:
                print("  killed    %s  (%s)" % (label, "build: " + why if build_failed else "test_b2b_units.js fails"))
            else:
                survived.append(label)
                print("  SURVIVED  %s" % label)
        print("\n%d mutations, %d killed, %d survived" % (len(MUTATIONS), len(MUTATIONS) - len(survived), len(survived)))
        sys.exit(1 if survived else 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
