"""Tests for pc/*.ps1 (W4): Windows PowerShell 5.1 parses them, and -WhatIf changes nothing.

    python pc/test_pc_scripts.py

Runs on Windows only (skips elsewhere). Uses powershell.exe -- 5.1, the operator's shell -- so pwsh-only syntax
(?? ?. ternaries && ||) fails the parse here exactly as it would there. The -WhatIf runs read the real user
environment and firewall; the test snapshots both before and after and fails if anything moved.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRIPTS = ["Set-OllamaEnv.ps1", "Install-ScoutTunnel.ps1", "Test-ScoutTunnel.ps1"]
FAILS = []


def check(name, ok, got=None):
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or got is None else "\n       got %r" % (got,)))
    if not ok:
        FAILS.append(name)


PS = shutil.which("powershell.exe") or shutil.which("powershell")
if os.name != "nt" or not PS:
    print("pc/ scripts: skipped (needs Windows PowerShell 5.1)")
    sys.exit(0)


def ps(command):
    p = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO)
    return p.returncode, p.stdout + p.stderr


def script(name, *args):
    p = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        os.path.join(HERE, name)] + list(args),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO)
    return p.returncode, p.stdout + p.stderr


SNAPSHOT = ("$v = @{}; foreach ($n in 'OLLAMA_HOST','OLLAMA_KEEP_ALIVE','OLLAMA_MAX_LOADED_MODELS',"
            "'OLLAMA_NUM_PARALLEL') { $v[$n] = [Environment]::GetEnvironmentVariable($n,'User') }; "
            "$r = @(Get-NetFirewallRule -Name 'Scout-*' -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }); "
            "$s = @(Get-Service -Name 'WireGuardTunnel*' -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }); "
            "@{ env = $v; rules = $r; services = $s } | ConvertTo-Json -Compress")

print("pc/ scripts\n")
rc, out = ps("$PSVersionTable.PSVersion.Major")
check("powershell.exe is Windows PowerShell 5.x", rc == 0 and out.strip() == "5", out)

for s in SCRIPTS:
    rc, out = ps("$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s', [ref]$null, "
                 "[ref]$e); if ($e) { $e | ForEach-Object { $_.Message + ' @' + $_.Extent.StartLineNumber } ; exit 1 }"
                 % os.path.join(HERE, s).replace("'", "''"))
    check("%s parses under PowerShell 5.1" % s, rc == 0, out)
    with open(os.path.join(HERE, s), encoding="utf-8") as fh:
        src = fh.read()
    if s != "Test-ScoutTunnel.ps1":
        check("%s supports -WhatIf (ShouldProcess)" % s, "SupportsShouldProcess = $true" in src)
    code = src.split("#>", 1)[1] if src.lstrip().startswith("<#") else src  # past the comment-based help
    offset = src.count("\n") - code.count("\n")
    for risky in ("[Environment]::SetEnvironmentVariable", "New-NetFirewallRule", "Remove-NetFirewallRule",
                  "/installtunnelservice", "/uninstalltunnelservice"):
        for i, ln in enumerate(src.splitlines()):
            if i < offset:
                continue
            if risky in ln and not ln.lstrip().startswith("#"):
                ctx = "\n".join(src.splitlines()[max(0, i - 6):i + 1])
                check("%s: %s (line %d) sits under ShouldProcess" % (s, risky, i + 1), "ShouldProcess" in ctx)

rc, before = ps(SNAPSHOT)
check("snapshot of user env, Scout firewall rules and tunnel services", rc == 0, before)

rc, out = script("Set-OllamaEnv.ps1", "-WhatIf", "-TunnelOnly")
check("Set-OllamaEnv -WhatIf -TunnelOnly shows the OLLAMA_HOST change it would make, and makes none",
      rc == 0 and 'What if: Performing the operation "set to \'10.77.0.2:11434\'"' in out and "No change made." in out,
      out)
rc, out = script("Set-OllamaEnv.ps1", "-WhatIf")
check("Set-OllamaEnv -WhatIf lists all four variables", rc == 0 and all(
    v in out for v in ("OLLAMA_HOST", "OLLAMA_KEEP_ALIVE", "OLLAMA_MAX_LOADED_MODELS", "OLLAMA_NUM_PARALLEL")), out)

tmp = tempfile.mkdtemp(prefix="w4t-pc-")
try:
    conf = os.path.join(tmp, "scout.conf")
    with open(conf, "w", newline="\n") as fh:
        fh.write("[Interface]\nPrivateKey = x\nAddress = 10.77.0.2/32\n[Peer]\nPublicKey = y\n"
                 "AllowedIPs = 10.77.0.1/32\nEndpoint = 203.0.113.7:51820\nPersistentKeepalive = 25\n")
    rc, out = script("Install-ScoutTunnel.ps1", "-WhatIf", "-ConfigPath", conf)
    check("Install-ScoutTunnel -WhatIf: allow 10.77.0.1, block every other address, on TCP 11434",
          rc == 0 and 'ALLOW inbound TCP 11434 from 10.77.0.1 only' in out
          and "BLOCK inbound TCP 11434 from every address but 10.77.0.1 (0.0.0.0-10.77.0.0, 10.77.0.2-255.255.255.255"
          in out, out)
    installs = "What if" in out and "install (starts now and at boot)" in out
    absent = "WireGuard is not installed" in out
    check("Install-ScoutTunnel -WhatIf: plans the tunnel service (or says WireGuard is missing)", installs or absent, out)
    bad = os.path.join(tmp, "wg0.conf")
    with open(bad, "w", newline="\n") as fh:
        fh.write("[Interface]\nListenPort = 51820\n")
    rc, out = script("Install-ScoutTunnel.ps1", "-WhatIf", "-ConfigPath", bad)
    check("Install-ScoutTunnel refuses the server's config", rc != 0 and "not the PC's config" in out, out)
    rc, out = script("Install-ScoutTunnel.ps1", "-Undo", "-WhatIf")
    check("Install-ScoutTunnel -Undo -WhatIf runs", rc == 0, out)
    rc, admin = ps("([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent())"
                   ".IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)")
    if admin.strip() == "False":
        rc, out = script("Install-ScoutTunnel.ps1")
        check("Install-ScoutTunnel without admin and without -WhatIf refuses", rc != 0 and "elevated" in out, out)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

rc, after = ps(SNAPSHOT)
check("nothing changed: user env, Scout firewall rules, tunnel services identical after every -WhatIf run",
      rc == 0 and json.loads(before) == json.loads(after), (before, after))

print("\n%d failed" % len(FAILS))
sys.exit(1 if FAILS else 0)
