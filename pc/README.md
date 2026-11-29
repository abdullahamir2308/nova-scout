# The PC side of the GPU tunnel (W4)

In **PC mode** (today) nothing here is needed: n8n runs in Docker Desktop on this PC and calls Ollama at
`http://host.docker.internal:11434`. In **cloud mode** the server's n8n calls Ollama on this PC over a WireGuard
tunnel at `http://10.77.0.2:11434`; enrichment and scoring run while the PC is on and simply wait while it is off
(`docs/CLOUD_PLAN.md` section 5). This folder is the PC's checklist for that.

**[ADMIN]** marks a step that needs an elevated PowerShell (Run as administrator). Everything else runs as you.
Every script takes `-WhatIf`: it prints each change and makes none. Run that first, every time.
The scripts are Windows PowerShell 5.1 (`powershell.exe`), not pwsh.

## Checklist (when the cloud server exists)

| # | Step | Admin |
|---|---|---|
| 1 | Install **WireGuard for Windows** from https://www.wireguard.com/install/ (check the installer is signed by WireGuard LLC). | **[ADMIN]** |
| 2 | Generate the tunnel: `python deploy\wireguard\generate.py --endpoint <the VPS's IP>`. Writes `deploy\wireguard\generated\scout.conf` (this PC) and `wg0.conf` (the server; `cloud_up` installs it with `deploy/wireguard/install_server.sh`). Keys go to `deploy\wireguard\keys\` -- git-ignored, never committed. | no |
| 3 | Import the tunnel. Either the WireGuard app: *Import tunnel(s) from file* -> `scout.conf` -> *Activate* (keep the name `scout`); or the script, which installs it as a service that starts at boot: `pc\Install-ScoutTunnel.ps1 -ConfigPath <path>\scout.conf -WhatIf`, then without `-WhatIf`. | **[ADMIN]** |
| 4 | Ollama's variables: `pc\Set-OllamaEnv.ps1 -WhatIf`, then without. On this PC they are already right (2026-11-28: `OLLAMA_HOST=0.0.0.0:11434`, `OLLAMA_KEEP_ALIVE=5m`, `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`), so it changes nothing. If it does change one: quit Ollama from the tray and start it again from the Start menu -- **never** "Run as administrator" (MasterRef section 3). | no (do **not** elevate: user variables) |
| 5 | Firewall: `pc\Install-ScoutTunnel.ps1 -WhatIf`, then without. Adds two rules: allow TCP 11434 from `10.77.0.1` (the server's tunnel address), block TCP 11434 from every other address. | **[ADMIN]** |
| 6 | Check: `pc\Test-ScoutTunnel.ps1 -Mode cloud` here, and `sh deploy/wireguard/check_tunnel.sh 10.77.0.2 <tenant n8n container>` on the server. | no |
| 7 | Live with it: switch the PC on now and then. The Daily Digest says "N leads waiting for the GPU"; past 200 leads or 3 days, one email a day says "Turn the PC on for a while" (workflow `gpunudge01`). | -- |

Undo: `pc\Install-ScoutTunnel.ps1 -Undo` **[ADMIN]** removes the two rules and the tunnel service.

Unchanged by all of this, and still required: model `qwen3.5:9b`, `num_ctx` 16384, `keep_alive` 5m on every request
(the workflows send them), one model loaded, one request at a time.

## Why Ollama listens on 0.0.0.0, not "only on the WireGuard address"

The plan says Ollama should listen only on the tunnel address. It can't do that and still serve PC mode, and it
would not start reliably:

- **Docker Desktop reaches Ollama over loopback.** Measured 2026-11-28: a test listener bound to `127.0.0.1` on this
  PC received a container's `host.docker.internal` request, from `127.0.0.1`. So PC mode needs `127.0.0.1`, cloud
  mode needs `10.77.0.2`, and `OLLAMA_HOST` takes one address.
- **`10.77.0.2` exists only while the tunnel is up.** Ollama starts at login from the Startup folder; if the tunnel
  is not up yet, binding `10.77.0.2` fails and Ollama does not run at all.

So Ollama keeps `0.0.0.0:11434` and Windows Firewall does the restricting, which gives the effect the plan wants
(nothing but the tunnel reaches Ollama from off this PC):

| Path | Reaches Ollama? |
|---|---|
| Docker Desktop containers (`host.docker.internal`, arrives on loopback) | yes -- loopback is never filtered |
| The cloud server over WireGuard (source `10.77.0.1`; containers there are masqueraded to it) | yes -- the allow rule |
| Anything on the LAN, public Wi-Fi, another tunnel peer | no -- the block rule, which beats every allow rule |

**Today, before any of this**, Ollama is reachable from any network the PC joins: its installer created two inbound
*allow* rules for `ollama.exe` on Private **and Public** profiles (read on this PC 2026-11-28). Step 5 closes that
even in PC mode; it does not need the tunnel to exist. The scripts leave Ollama's own rules in place.

`Set-OllamaEnv.ps1 -TunnelOnly` sets the plan's literal `OLLAMA_HOST=10.77.0.2:11434`, for a PC that never runs
Scout itself and accepts that Ollama won't start while the tunnel is down.

## Files

| File | What | Admin |
|---|---|---|
| `Set-OllamaEnv.ps1` | Ollama's four user variables, only where they differ | no |
| `Install-ScoutTunnel.ps1` | WireGuard tunnel service (optional) + the two firewall rules; `-Undo` | yes (`-WhatIf` no) |
| `Test-ScoutTunnel.ps1` | read-only check, exit 0 when the mode's needs are met | no |
| `test_pc_scripts.py` | parses every script with PowerShell 5.1, runs them with `-WhatIf`, proves nothing changed | no |
