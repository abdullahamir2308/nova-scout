"""Stand-in for n8n/sendtrack/reconcile_sent_mirror.py in the sandbox switch test (SCOUT_RECONCILE_CMD): a dry
tenant has no mailbox to list. Records how the switch called it (argv and the parameter env) and exits with
W1T_RECONCILE_EXIT, so the test can prove the call and prove that a failing reconcile leaves both sites paused."""
import json
import os
import sys

rec = {"argv": sys.argv[1:], "env": {k: os.environ.get(k) for k in (
    "NOVASCOUT_PG_CONTAINER", "NOVASCOUT_RECONCILE_DB", "SCOUT_TENANT", "SCOUT_SITE")},
    "env_file_keys": []}
p = os.environ.get("NOVASCOUT_ENV_FILE")
if p and os.path.isfile(p):
    with open(p, encoding="utf-8") as fh:
        rec["env_file_keys"] = [ln.split("=", 1)[0] for ln in fh if "=" in ln]
        fh.seek(0)
        rec["env_file_password_empty"] = all(ln.strip() == "NOVASCOUT_MAILBOX_PASSWORD=" for ln in fh
                                             if ln.startswith("NOVASCOUT_MAILBOX_PASSWORD="))
with open(os.environ["W1T_RECONCILE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\n")
code = int(os.environ.get("W1T_RECONCILE_EXIT", "0"))
print("stub reconcile: exit %d" % code)
sys.exit(code)
