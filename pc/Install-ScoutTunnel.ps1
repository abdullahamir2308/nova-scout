<#
.SYNOPSIS
  NEEDS ADMIN. Bring up the Scout WireGuard tunnel as a Windows service and let Ollama's port in from the tunnel
  only (W4, docs/CLOUD_PLAN.md section 5). -WhatIf runs without admin and changes nothing.

.DESCRIPTION
  1. Checks the WireGuard app is installed (https://www.wireguard.com/install/ -- installing it needs admin).
  2. -ConfigPath <scout.conf>: installs the tunnel as a service (wireguard.exe /installtunnelservice), so it starts
     at boot, before anyone logs in, and keeps dialling out to the server (PersistentKeepalive). Without
     -ConfigPath this step is skipped -- import the file in the WireGuard app instead (pc/README.md).
  3. Windows Firewall, two rules of Scout's own (Ollama's own rules are left as they are):
       "Scout: Ollama from WireGuard"     ALLOW inbound TCP 11434 from 10.77.0.1 (the server's tunnel address)
       "Scout: Ollama from anywhere else" BLOCK inbound TCP 11434 from every other address
     A block rule wins over any allow rule in Windows Firewall, so this holds even though Ollama's installer
     allowed ollama.exe on Private and Public networks (measured on this PC 2026-11-28: two such allow rules,
     i.e. Ollama is reachable from any network the PC joins today). Loopback is never filtered, so Docker
     Desktop's host.docker.internal path (it arrives from 127.0.0.1) keeps working in PC mode.
  -Undo removes the two rules and the tunnel service. Nothing else on the system is touched.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File pc\Install-ScoutTunnel.ps1 -ConfigPath C:\scout\scout.conf -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ConfigPath = '',
    [string]$TunnelName = 'scout',
    [string]$ServerIp = '',
    [int]$Port = 11434,
    [switch]$Undo
)
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $ServerIp) {
    $site = Join-Path $here '..\deploy\sites\cloud.json'
    $ServerIp = '10.77.0.1'
    if (Test-Path $site) { $ServerIp = (Get-Content -Raw -Path $site | ConvertFrom-Json).wireguard.server_ip }
}
if ($ServerIp -notmatch '^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$') { throw "ServerIp '$ServerIp' is not a 10.x tunnel address" }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $WhatIfPreference) {
    throw 'Run this from an elevated PowerShell (Run as administrator), or add -WhatIf to see the plan.'
}

$allowName = 'Scout-Ollama-WireGuard'
$blockName = 'Scout-Ollama-BlockOthers'
$wgExe = Join-Path $env:ProgramFiles 'WireGuard\wireguard.exe'
$svcName = 'WireGuardTunnel$' + $TunnelName

# Every address except the server's tunnel address, IPv4 and IPv6.
$octets = $ServerIp.Split('.')
$last = [int]$octets[3]
$prefix = ($octets[0..2] -join '.')
$others = @()
if ($last -gt 0) { $others += ('0.0.0.0-' + $prefix + '.' + ($last - 1)) }
if ($last -lt 255) { $others += ($prefix + '.' + ($last + 1) + '-255.255.255.255') }
$others += '::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'

function Get-ScoutRule([string]$name) {
    Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue
}

if ($Undo) {
    foreach ($n in @($allowName, $blockName)) {
        if (Get-ScoutRule $n) {
            if ($PSCmdlet.ShouldProcess("firewall rule $n", 'remove')) { Remove-NetFirewallRule -Name $n }
        } else { Write-Output "  absent   firewall rule $n" }
    }
    if (Get-Service -Name $svcName -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess("WireGuard tunnel service $TunnelName", 'uninstall')) {
            & $wgExe /uninstalltunnelservice $TunnelName
        }
    } else { Write-Output "  absent   tunnel service $svcName" }
    return
}

# 1. WireGuard installed?
if (Test-Path $wgExe) { Write-Output "  ok       WireGuard: $wgExe" }
else { Write-Warning "WireGuard is not installed ($wgExe). Install it first: https://www.wireguard.com/install/ (admin)." }

# 2. The tunnel service.
$svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
if ($svc) {
    Write-Output ("  ok       tunnel service {0}: {1}" -f $svcName, $svc.Status)
} elseif ($ConfigPath) {
    if (-not (Test-Path $ConfigPath)) { throw "no such config: $ConfigPath" }
    $text = Get-Content -Raw -Path $ConfigPath
    if ($text -notmatch 'PersistentKeepalive' -or $text -notmatch 'Endpoint') {
        throw "$ConfigPath is not the PC's config (no Endpoint/PersistentKeepalive): use generated\scout.conf"
    }
    if ([IO.Path]::GetFileNameWithoutExtension($ConfigPath) -ne $TunnelName) {
        throw "the file must be named $TunnelName.conf (WireGuard names the tunnel after the file)"
    }
    if ($PSCmdlet.ShouldProcess("WireGuard tunnel service from $ConfigPath", 'install (starts now and at boot)')) {
        & $wgExe /installtunnelservice (Resolve-Path $ConfigPath).Path
    }
} else {
    Write-Output '  skip     tunnel service: no -ConfigPath (import scout.conf in the WireGuard app instead)'
}

# 3. Firewall.
$adapter = Get-NetAdapter -Name $TunnelName -ErrorAction SilentlyContinue
if (Get-ScoutRule $allowName) { Write-Output "  ok       firewall rule $allowName exists" }
elseif ($PSCmdlet.ShouldProcess("firewall rule $allowName",
        "ALLOW inbound TCP $Port from $ServerIp only")) {
    $p = @{ Name = $allowName; DisplayName = 'Scout: Ollama from WireGuard'; Direction = 'Inbound'; Action = 'Allow'
            Protocol = 'TCP'; LocalPort = $Port; RemoteAddress = $ServerIp; Profile = 'Any'
            Description = 'Scout (pc/Install-ScoutTunnel.ps1): the cloud server reaches Ollama over WireGuard.' }
    if ($adapter) { $p['InterfaceAlias'] = $TunnelName }
    New-NetFirewallRule @p | Out-Null
}
if (Get-ScoutRule $blockName) { Write-Output "  ok       firewall rule $blockName exists" }
elseif ($PSCmdlet.ShouldProcess("firewall rule $blockName",
        "BLOCK inbound TCP $Port from every address but $ServerIp ($($others -join ', '))")) {
    New-NetFirewallRule -Name $blockName -DisplayName 'Scout: Ollama from anywhere else' -Direction Inbound `
        -Action Block -Protocol TCP -LocalPort $Port -RemoteAddress $others -Profile Any `
        -Description 'Scout (pc/Install-ScoutTunnel.ps1): Ollama is for this PC (loopback) and the tunnel only.' |
        Out-Null
}
if (-not $adapter) {
    Write-Output "  note     no '$TunnelName' adapter yet (tunnel not active); the allow rule is address-only"
}

# Ollama's own rules, for the record (left in place; the block rule overrides them for port $Port).
Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue | Where-Object { $_.Program -match 'ollama' } |
    ForEach-Object {
        $r = $_ | Get-NetFirewallRule
        Write-Output ('  info     existing rule "{0}": {1} {2}, profiles {3}' -f $r.DisplayName, $r.Direction, $r.Action, $r.Profile)
    }
Write-Output 'Then run pc\Test-ScoutTunnel.ps1 (no admin) to check.'
