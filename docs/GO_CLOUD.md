# Go cloud: what remains when you buy the VPS

Written 2026-12-25 (CLOUD_PLAN W7). Plan: `docs/CLOUD_PLAN.md` sections 2, 4a, 5, 8. Script details: `deploy/README.md`, `pc/README.md`.

**NOTHING IN THIS LIST HAS BEEN RUN AGAINST A REAL SERVER.** `cloud-up` was only dry-run against the simulated site (`cloud-up --site sim --dry-run`). The switches were only run between the PC and that simulated site, with dry-run data (`deploy/tests/test_sandbox_e2e.py`). Expect surprises. Steps marked [untested] have never run anywhere.

Until step 12 the PC stays the active site and Scout keeps sending from it. You can stop after any earlier step and nothing breaks.

Conventions: PowerShell 5.1 from `D:\projects\nova-scout`, unless marked **[Git Bash]**. Python commands use forward slashes, so they run in either shell. **[ADMIN]** means an elevated PowerShell (Run as administrator). `<VPS-IP>` is the server's public IPv4 address. Never paste a key, password or `.conf` file into chat, a ticket or git.

## The list

| # | Step | Who | Time (my estimate) |
|---|---|---|---|
| 0 | Before you start: checks | you | 15 min |
| 1 | Buy Hostinger KVM 2, EU location | you | 15 min |
| 2 | Add the PC's SSH public key in Hostinger | you | 10 min |
| 3 | DNS: `app.amitrixlabs.com` to the VPS IP | you | 5 min, then 5 min to hours of waiting |
| 4 | Generate the WireGuard configs | script | 1 min |
| 5 | WireGuard app and the PC tunnel **[ADMIN]** | you | 10 min |
| 6 | Ollama settings and firewall (**[ADMIN]** for the firewall) | you | 10 min |
| 7 | WireGuard on the server | `cloud-up` does it (step 9) | 0 min |
| 8 | Alert mail for the monitor (optional, recommended) | you | 10 min |
| 9 | `cloud-up` **[Git Bash]** | script | 20 to 40 min |
| 10 | Lock SSH to the tunnel; schedule the PC's backup tasks | you | 10 min |
| 11 | Check the operator dashboard login exists | you | 2 min |
| 12 | `switch-to-cloud` | script | 10 to 20 min |
| 13 | Checks after | you | 20 min |

## 0. Before you start

1. The PC cutover is done: Scout runs on the new stack as tenant `amitrix`. Check:
   ```
   python deploy/scout.py status --site pc
   ```
   You want `"state": "active"` in `lock`. (On 2026-12-25 the live pipeline was still on the old `nova-scout` stack and `deploy/state/` did not exist yet. Do not buy the server before the cutover.)
2. Everything is committed. `cloud-up` ships `git archive HEAD`, not your folder. Run `git status`.
3. `tenants/amitrix/secrets.env` is complete. The server has no root `.env`, so tenant `amitrix` cannot fall back to it there. This adds only the keys the file lacks, from `.env`, and prints key names only:
   ```
   python -c "from tenants import tenant as t; import os; p=os.path.join(t.tenant_dir('amitrix'),'secrets.env'); have=t.read_env_file(p); new=[('TENANT_AMITRIX_%s=%s\n'%(k,v)) for k,v in sorted(t.secrets('amitrix').items()) if 'TENANT_AMITRIX_'+k not in have]; open(p,'a',newline='\n').write(('\n' if os.path.isfile(p) and not open(p).read().endswith('\n') else '')+''.join(new)); print('appended keys:',[l.split('=')[0] for l in new])"
   ```
   Run it twice: the second run must print `appended keys: []`. Afterwards the file holds `TENANT_AMITRIX_` plus `MAILBOX_PASSWORD`, `N8N_ENCRYPTION_KEY` (the same value as today, or n8n cannot read its saved credentials), `N8N_OWNER_PASSWORD`, `DB_OWNER_PASSWORD`, `DB_DASH_PASSWORD` and `OPERATOR_EMAIL`. The file is git-ignored.
4. Docker Desktop is running on the PC (the switch needs it), and so is Ollama.
5. A PC backup exists (step 9 copies the newest one to the server):
   ```
   python deploy/scout.py backup --site pc
   ```
   It prints the folder under `%USERPROFILE%\scout-backups\pc\`.

## 1. Buy the server (you, 15 min)

- Hostinger **KVM 2**: 2 vCPU, 8 GB RAM, 100 GB NVMe. Plan section 2, checked 2026-11-28: Rs 2,699/mo promo on a 24-month prepay (Rs 64,776 upfront), renews at Rs 4,099/mo, excl. VAT. The monthly-term price was not shown. Prices may have moved: read the checkout page.
- Pick an **EU** data centre.
- Operating system: plain **Ubuntu LTS** (24.04 or 22.04). `harden.sh` refuses anything but Ubuntu. No control-panel template.
- Write down the server's public IPv4 address. That is `<VPS-IP>`.

## 2. Add the PC's SSH key (you, 10 min)

`cloud-up` logs in as `root` with your key, then `harden.sh` makes a `deploy` user and turns passwords off. So the key must be on the server first.

1. Look for an existing key: `Get-ChildItem $env:USERPROFILE\.ssh`. When this was written there was no `.ssh` folder, so you probably need a new one.
2. Make a key. Press Enter for the file name. Press Enter twice for no passphrase (the scheduled `pull-backups` task cannot type one):
   ```
   ssh-keygen -t ed25519 -C "scout-pc"
   ```
3. Show the PUBLIC half (the file ending in `.pub`). This is safe to paste. Never paste the file without `.pub`:
   ```
   Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub
   ```
4. In Hostinger's panel (hPanel) open the VPS and find the SSH keys section. Add the key. Do it before the first boot if the setup wizard offers it. [Hostinger's menu names were not checked; look for "SSH keys".]
5. Test (accept the host fingerprint when asked):
   ```
   ssh -o StrictHostKeyChecking=accept-new root@<VPS-IP> true
   ```
   No password prompt and no output means it works.

## 3. DNS (you, 5 min plus waiting)

DNS for `amitrixlabs.com` is at Hostinger. Caddy gets the TLS certificate from Let's Encrypt on port 80, so the name must point at the server **before** `cloud-up` starts Caddy.

1. hPanel > Domains > `amitrixlabs.com` > DNS records. Add: type `A`, name `app`, points to `<VPS-IP>`, lowest TTL offered. Remove any old `app` record (CNAME or AAAA). [Menu names not checked.]
2. Check from the PC. Wait until both lines answer `<VPS-IP>`:
   ```
   nslookup app.amitrixlabs.com
   nslookup app.amitrixlabs.com 1.1.1.1
   ```

## 4. Generate the WireGuard configs (script, 1 min)

Use the IP, not the name (a proxy would not carry UDP):
```
python deploy/wireguard/generate.py --endpoint <VPS-IP>
```
It writes `deploy\wireguard\generated\scout.conf` (this PC) and `wg0.conf` (the server), and keys under `deploy\wireguard\keys\`. All are git-ignored. It prints public keys only. Run again later and you get the same files; `--rotate` makes new keys.

## 5. WireGuard on the PC (you, 10 min) [ADMIN]

1. Install **WireGuard for Windows** from https://www.wireguard.com/install/ . Check the installer is signed by WireGuard LLC.
2. Install the tunnel as a service (starts at boot) and add the two firewall rules. Look first, then do it. In an elevated PowerShell opened in `D:\projects\nova-scout`:
   ```
   powershell -ExecutionPolicy Bypass -File pc\Install-ScoutTunnel.ps1 -ConfigPath deploy\wireguard\generated\scout.conf -WhatIf
   powershell -ExecutionPolicy Bypass -File pc\Install-ScoutTunnel.ps1 -ConfigPath deploy\wireguard\generated\scout.conf
   ```
   Or import `scout.conf` in the WireGuard app (*Import tunnel(s) from file*, keep the name `scout`, *Activate*) and run the script without `-ConfigPath` for the firewall.
3. There is no handshake until step 7. That is normal.

## 6. Ollama for the tunnel (you, 10 min)

1. Not admin. A normal PowerShell. Look first, then do it:
   ```
   powershell -ExecutionPolicy Bypass -File pc\Set-OllamaEnv.ps1 -WhatIf
   powershell -ExecutionPolicy Bypass -File pc\Set-OllamaEnv.ps1
   ```
   It should change nothing: on 2026-11-28 the variables were already right (`OLLAMA_HOST=0.0.0.0:11434`, keep-alive 5m, one model, one request). If it did change one, quit Ollama from the tray and start it again from the Start menu. **Never** "Run as administrator".
2. The firewall rules (allow 11434 from `10.77.0.1`, block it from everyone else) came with step 5. If you imported in the app instead, run `pc\Install-ScoutTunnel.ps1` once without `-ConfigPath` **[ADMIN]**.
3. Check (no admin). The handshake line can still FAIL until step 7:
   ```
   powershell -ExecutionPolicy Bypass -File pc\Test-ScoutTunnel.ps1 -Mode cloud
   ```

## 7. WireGuard on the server (no action)

`cloud-up` (step 9) installs it, as root and before hardening turns root login off: it copies `deploy/wireguard/generated/wg0.conf` and `install_server.sh`, runs the installer, and shreds the loose copy of the config (the server's private key; the live one is `/etc/wireguard/wg0.conf`, mode 600). It refuses to start if step 4 has not made `wg0.conf`. Within about 30 seconds of that step the WireGuard app on the PC should show a **latest handshake**. (Fixed 2026-12-25; before that `cloud-up` had no such step.)

## 8. Alert mail for the monitor (you, 10 min, optional)

The monitor emails you when a container is down. It reads its mail settings only from the cloud's base secrets file. Create the file, then add lines (values are yours; never commit them):
```
python deploy/scout.py generate --site cloud
```
Open `deploy\secrets\base.cloud.env` and add: `SCOUT_ALERT_TO`, `SCOUT_ALERT_FROM`, `SCOUT_ALERT_SMTP_HOST`, `SCOUT_ALERT_SMTP_PORT`, `SCOUT_ALERT_SMTP_USER`, `SCOUT_ALERT_SMTP_PASSWORD`, `SCOUT_ALERT_TLS` (`starttls`, `ssl` or `none`). Without them the monitor only prints problems. `cloud-up` copies this file to the server.

## 9. `cloud-up` (script, 20 to 40 min) **[Git Bash]**

It runs `sh`, `git`, `ssh`, `scp` and `tar`, so use Git Bash. From the repo root:
```
python deploy/scout.py cloud-up --host <VPS-IP>
```
(`sh deploy/cloud_up.sh --host <VPS-IP>` is the same.) It asks nothing. Before the first remote command it checks that a PC backup exists and that step 4 made `wg0.conf`, and stops if not. In order: (1) SSH as root, install WireGuard; (2) harden: updates, `deploy` user, key-only SSH, firewall 80/443/51820 plus SSH from the tunnel, fail2ban, Docker; (3) copy the repo, `tenants/amitrix`, the cloud's base secrets; (4) bring the site up with every tenant on **standby**; (5) copy the PC's newest backup; (6) restore it; (7) cron jobs (backup 03:15 UTC, monitor every 5 minutes); (8) set `exists: true` in `deploy/sites/cloud.json` and write `deploy/secrets/sites.json`.

It restores the newest PC backup it found (it prints its name first). Commit the changed `deploy/sites/cloud.json` afterwards. The n8n MCP repoint hint it prints is also in section 13, item 5. [untested against a real server: the steps were checked with `sh -n` and the plan is unit-tested in `deploy/tests/test_w7_fixes.py`; the 2026-12-25 fix removed a literal `pc/<newest>` that would have stopped it at step 5.] If `cloud-up` stops, read its error before anything else: once hardening has run, root login is off and the steps before the failure are not safe to repeat blindly.

## 10. After `cloud-up`

1. Prove SSH works over the tunnel (first time asks to accept the fingerprint):
   ```
   ssh -o StrictHostKeyChecking=accept-new deploy@10.77.0.1 true
   ```
2. Only then close SSH on the public IP:
   ```
   ssh deploy@10.77.0.1 "sudo bash /root/scout-harden.sh --lock-ssh-to-wg --wg-subnet 10.77.0.0/24"
   ```
   Do not do this before step 1 works, or you lock yourself out.
3. The PC's backup tasks (no admin; they run while you are logged on). These are the three commands from `deploy/README.md`. The pull task is what `take-over-pc` lives on:
   ```
   schtasks /Create /TN "Scout backup pc" /SC DAILY /ST 03:30 /TR "python D:\projects\nova-scout\deploy\scout.py backup --site pc"
   schtasks /Create /TN "Scout pull backups" /SC HOURLY /TR "python D:\projects\nova-scout\deploy\scout.py pull-backups"
   schtasks /Create /TN "Scout monitor pc" /SC MINUTE /MO 5 /TR "python D:\projects\nova-scout\deploy\scout.py monitor --site pc"
   ```

## 11. The operator dashboard login (you, 2 min)

The switch copies the PC's dashboard logins to the cloud and deletes any login made on the cloud first. So make yours on the PC now:
```
python dashboard/manage_users.py list
python dashboard/manage_users.py add you@example.com --operator
```
`add` prints a one-time password once. Keep it private.

## 12. `switch-to-cloud` (script, 10 to 20 min)

The tunnel must be up (the WireGuard app shows a recent handshake) and Docker Desktop must be running. Sending pauses on both sites during the switch. It waits up to 3 minutes for running sends to finish.
```
python deploy/scout.py switch-to-cloud
```
It ends with `switched pc -> cloud (epoch N) in ...s`. If anything fails, **both sites stay paused** and it says so. Then read `docs/RUNBOOK.md`, "Lift a pause".

## 13. What to check after

1. **Site lock.** Cloud active, PC standby:
   ```
   python deploy/scout.py status --site cloud
   python deploy/scout.py status --site pc
   ```
   Look at `lock.state` (`active` on the cloud, `standby` on the PC) and each tenant's `site_state`.
2. **Dashboard.** Open https://app.amitrixlabs.com and sign in with your operator login. You want a valid certificate and no standby banner. Open http://127.0.0.1:3001 on the PC: it must say "This site is on standby - sending is paused here". If the certificate fails: `ssh deploy@10.77.0.1 "docker logs scout-base-caddy-1 --tail 30"`.
3. **IMAP Health and Send ticks.** Send runs every 10 minutes, IMAP Health every 20. You want recent rows with `success` and `trigger`. From the PC, against the server's Postgres. PowerShell:
   ```
   $env:DOCKER_HOST = "ssh://deploy@10.77.0.1"
   'SELECT "workflowId", status, mode, "startedAt" FROM execution_entity WHERE "workflowId" IN ($$send0001$$, $$imaphealth0001$$) ORDER BY "startedAt" DESC LIMIT 6;' | docker exec -i scout-base-postgres-1 psql -U novascout -d n8n_amitrix
   Remove-Item Env:DOCKER_HOST
   ```
   **[Git Bash]** same query: `echo '...' | DOCKER_HOST=ssh://deploy@10.77.0.1 docker exec -i scout-base-postgres-1 psql -U novascout -d n8n_amitrix`. A Send tick that decides not to send (hours, coin flip) still ends `success`.
4. **The GPU gate reaches the PC.** With the PC on and Ollama running:
   ```
   ssh deploy@10.77.0.1 "cd /opt/scout && sh deploy/wireguard/check_tunnel.sh 10.77.0.2 scout-t-amitrix-n8n-1"
   powershell -ExecutionPolicy Bypass -File pc\Test-ScoutTunnel.ps1 -Mode cloud
   ```
   You want a recent handshake, then an Ollama `version` answer from the host and again from the n8n container (that second one is the path the gate uses). Then an Enrichment tick (every 30 minutes) must not end at "GPU Offline: Batch Skipped" while leads wait.
5. **n8n UI** (never public). Tunnel it, then open http://127.0.0.1:5688 :
   ```
   ssh -N -L 127.0.0.1:5688:127.0.0.1:5678 deploy@10.77.0.1
   ```
   The n8n login password is in `tenants\amitrix\secrets.env` (`TENANT_AMITRIX_N8N_OWNER_PASSWORD`); open the file, do not print it. Point the n8n MCP connection at this URL (the MCP repoint `cloud-up` printed).

## Going back

- **The server is fine:** `python deploy/scout.py switch-to-pc`. It needs the tunnel and Docker Desktop. It **refuses** while a client tenant runs on the cloud (clients are cloud-only and would stop sending); `--allow-stranded` accepts that.
- **The server is gone** (plan lapsed, machine lost): `python deploy/scout.py take-over-pc --force`.
  **Data-loss warning.** It restores the newest backup this PC holds (`%USERPROFILE%\scout-backups\cloud\daily-<stamp>`, pulled hourly while the PC is on). **Everything the cloud did after that backup is lost**: new leads, replies, status changes. The cloud backs up once a day, so that can be up to a day. It runs the Sent-mirror reconcile against the real Sent folder, so mail already sent is marked sent and not mailed twice. It pauses the cloud first if it still answers. Tenants that may not run on the PC (clients) stay stopped. `--from <dir>` picks another backup.

## Known gaps (found by reading the code on 2026-12-25)

1. (Fixed 2026-12-25) `cloud-up` now installs the server's WireGuard half and resolves the newest PC backup before it starts.
2. `cloud-up` copies `tenants/amitrix/secrets.env` and then `chmod`s it. If the file is missing it fails (step 0.3).
3. (Fixed 2026-12-25) `up --site cloud` on the server no longer reads the cloud's own lock as the PC's; a cloud that cannot reach the PC keeps its own lock, so a reboot does not stop sending (`deploy/tests/test_w7_fixes.py`).
4. No script updates the server's copy of the code after `cloud-up`.
5. Client-tenant folders (`tenants/<id>/`) reach the server only by hand (see RUNBOOK, "Add a tenant").
