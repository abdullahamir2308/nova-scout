<#
.SYNOPSIS
  Set Ollama's user environment variables for Scout (W4, docs/CLOUD_PLAN.md section 5). NO ADMIN: run it as
  yourself, in a normal (not elevated) PowerShell.

.DESCRIPTION
  Writes the four Ollama variables Scout needs as USER variables (HKCU), only where they differ:

    OLLAMA_HOST               0.0.0.0:11434   (see below; -TunnelOnly gives 10.77.0.2:11434)
    OLLAMA_KEEP_ALIVE         5m
    OLLAMA_MAX_LOADED_MODELS  1
    OLLAMA_NUM_PARALLEL       1

  The model (qwen3.5:9b) and num_ctx (16384) are not environment settings: every Scout request names them.

  Why 0.0.0.0 and not "only the WireGuard address": Docker Desktop delivers a container's
  host.docker.internal:11434 to Windows over loopback (measured 2026-11-28: a listener bound to 127.0.0.1 saw the
  container's request from 127.0.0.1), so PC mode needs 127.0.0.1, and cloud mode needs 10.77.0.2. OLLAMA_HOST takes
  one address, and 10.77.0.2 exists only while the tunnel is up -- Ollama started at login before the tunnel would
  fail to bind and not run at all. So Ollama listens on 0.0.0.0 and Windows Firewall does the restricting:
  Install-ScoutTunnel.ps1 (admin) lets port 11434 in from 10.77.0.1 only. Loopback is never filtered, so Docker
  keeps working. -TunnelOnly is the plan's literal setting, for a PC that never runs Scout itself.

  Run with -WhatIf first: it prints every change and makes none. Ollama reads its environment only at start:
  afterwards quit it from the tray and start it again from the Start menu / Startup shortcut -- never elevated
  (NovaScout_MasterRef.md section 3).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File pc\Set-OllamaEnv.ps1 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$TunnelOnly,
    [string]$TunnelIp = '10.77.0.2',
    [int]$Port = 11434
)
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    Write-Warning ('This shell is elevated. User variables go to the elevated account''s profile, which may not be ' +
        'the one Ollama runs as. Prefer a normal PowerShell for this script.')
}

if ($TunnelOnly) { $hostValue = $TunnelIp + ':' + $Port } else { $hostValue = '0.0.0.0:' + $Port }
$want = [ordered]@{
    'OLLAMA_HOST'              = $hostValue
    'OLLAMA_KEEP_ALIVE'        = '5m'
    'OLLAMA_MAX_LOADED_MODELS' = '1'
    'OLLAMA_NUM_PARALLEL'      = '1'
}

$changed = 0
foreach ($name in $want.Keys) {
    $now = [Environment]::GetEnvironmentVariable($name, 'User')
    $target = $want[$name]
    if ($now -eq $target) {
        Write-Output ('  ok       {0} = {1}' -f $name, $target)
        continue
    }
    $shown = $now
    if ($null -eq $shown) { $shown = '(unset)' }
    Write-Output ('  change   {0}: {1} -> {2}' -f $name, $shown, $target)
    if ($PSCmdlet.ShouldProcess("user environment variable $name", "set to '$target'")) {
        [Environment]::SetEnvironmentVariable($name, $target, 'User')
        $changed++
    }
}
if ($TunnelOnly) {
    Write-Warning ("OLLAMA_HOST=${hostValue}: Ollama will not start while the WireGuard tunnel is down, and Scout " +
        'in PC mode (host.docker.internal) cannot reach it. Use this only on a PC that never runs Scout itself.')
}
if ($changed -gt 0) {
    Write-Output ("$changed variable(s) changed. Restart Ollama to apply: tray icon -> Quit, then start it from the " +
        'Start menu (not as administrator). Check: %LOCALAPPDATA%\Ollama\server.log, the "server config" line.')
} else {
    Write-Output 'No change made.'
}
