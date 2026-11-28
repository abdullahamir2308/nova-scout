"""Run every unit/drift test suite in the repo and print one line per suite.   python run_tests.py [-k SUBSTR]

Builds first (every n8n/<stage>/build_workflow.py and dashboard/build_dashboard.py), because several suites read
the shipped workflow JSON. Never runs the dry runs (n8n/sendtrack/dryrun/*, n8n/sites/dryrun_sites.py): those
import workflows into an n8n instance and are run on purpose, not as part of a suite.

The *_sql.py suites create PID-named scratch databases in the Postgres container named by NOVASCOUT_PG_CONTAINER
(default the live `nova-scout-postgres-1`) and drop them afterwards; they only read the live schema.
"""
import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
SKIP_DIRS = {"node_modules", ".git", "logs", "build", "data", "__pycache__", "dryrun", "fixtures", "progress",
             "prompts"}
SKIP_FILES = {"dryrun_sites.py"}


def builds():
    out = []
    for stage in sorted(os.listdir(os.path.join(ROOT, "n8n"))):
        p = os.path.join("n8n", stage, "build_workflow.py")
        if os.path.isfile(os.path.join(ROOT, p)):
            out.append(p)
    for extra in ("n8n/drafting/build_sites_workflows.py", "dashboard/build_dashboard.py", "dashboard/web/build_page.py"):
        if os.path.isfile(os.path.join(ROOT, extra)):
            out.append(extra)
    return out


def suites():
    found = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(filenames):
            if f.startswith("test_") and f.endswith((".py", ".js")) and f not in SKIP_FILES:
                found.append(os.path.relpath(os.path.join(dirpath, f), ROOT).replace(os.sep, "/"))
    return found


def run(path, timeout):
    cmd = [sys.executable if path.endswith(".py") else "node", os.path.basename(path)]
    t = time.time()
    try:
        p = subprocess.run(cmd, cwd=os.path.join(ROOT, os.path.dirname(path)), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        ok, tail = p.returncode == 0, (p.stdout + p.stderr).strip().splitlines()[-3:]
    except subprocess.TimeoutExpired:
        ok, tail = False, ["timeout after %ds" % timeout]
    return ok, time.time() - t, tail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-k", default="", help="only paths containing this substring")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--timeout", type=int, default=900)
    a = ap.parse_args()
    failed = []
    steps = ([] if a.no_build else [("build", b) for b in builds()]) + [("test", s) for s in suites()]
    for kind, path in steps:
        if a.k and a.k not in path:
            continue
        ok, secs, tail = run(path, a.timeout)
        print("%-4s %-5s %6.1fs  %s" % ("ok" if ok else "FAIL", kind, secs, path), flush=True)
        if not ok:
            failed.append(path)
            for ln in tail:
                print("            | " + ln[:300], flush=True)
    print("\n%d failed: %s" % (len(failed), ", ".join(failed) if failed else "none"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
