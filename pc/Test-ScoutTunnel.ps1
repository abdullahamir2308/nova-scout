<#
.SYNOPSIS
  Read-only check of the PC side of the Scout GPU tunnel (W4). NO ADMIN; changes nothing.

.DESCRIPTION
  Prints: the Ollama user variables against what Scout needs, Ollama's /api/version on loopback (the path Docker
  Desktop uses in PC mode), the WireGuard tunnel service and adapter, the two Scout firewall rules, and whether
  Ollama is also listening on the tunnel address. Exit code 0 when everything Scout needs is in place for the
  requested -Mode (pc: Ollama up on loopback with the right variables; cloud: also the tunnel and firewall rules).
#>
[CmdletBinding()]
param(
    [ValidateSet('pc', 'cloud')][string]$Mode = 'cloud',
    [string]$TunnelName = 'scout',
    [string]$TunnelIp = '10.77.0.2',
    [int]$Port = 11434
)
Set-StrictMode -Version 2.0
$bad = 0
function Report([bool]$ok, [string]$what, [bool]$required = $true) {
    if ($ok) { Write-Output "  ok    $what" }
    elseif ($required) { Write-Output "  FAIL  $what"; $script:bad++ }
    else { Write-Output "  --    $what" }
}

$want = @{ 'OLLAMA_KEEP_ALIVE' = '5m'; 'OLLAMA_MAX_LOADED_MODELS' = '1'; 'OLLAMA_NUM_PARALLEL' = '1' }
foreach ($k in @($want.Keys | Sort-Object)) {
    $v = [Environment]::GetEnvironmentVariable($k, 'User')
    Report ($v -eq $want[$k]) ("{0} = {1} (want {2})" -f $k, $v, $want[$k])
}
$h = [Environment]::GetEnvironmentVariable('OLLAMA_HOST', 'User')
Report ($h -eq ('0.0.0.0:' + $Port) -or $h -eq ($TunnelIp + ':' + $Port)) ("OLLAMA_HOST = $h (want 0.0.0.0:$Port)")

function Get-Version([string]$url) {
    try { return (Invoke-RestMethod -Uri $url -TimeoutSec 3 -UseBasicParsing).version } catch { return $null }
}
$v = Get-Version ("http://127.0.0.1:{0}/api/version" -f $Port)
Report ($null -ne $v) ("Ollama answers on loopback (Docker's host.docker.internal path): version $v")

$cloudNeeded = ($Mode -eq 'cloud')
$svc = Get-Service -Name ('WireGuardTunnel$' + $TunnelName) -ErrorAction SilentlyContinue
$svcState = 'absent'
if ($svc) { $svcState = [string]$svc.Status }
Report ($null -ne $svc -and $svc.Status -eq 'Running') ("WireGuard tunnel '$TunnelName': $svcState") $cloudNeeded
$adapter = Get-NetIPAddress -IPAddress $TunnelIp -ErrorAction SilentlyContinue
Report ($null -ne $adapter) ("tunnel address $TunnelIp is on this PC") $cloudNeeded
if ($adapter) {
    $tv = Get-Version ("http://{0}:{1}/api/version" -f $TunnelIp, $Port)
    Report ($null -ne $tv) ("Ollama answers on $TunnelIp (what the server calls)") $cloudNeeded
}
foreach ($n in @('Scout-Ollama-WireGuard', 'Scout-Ollama-BlockOthers')) {
    $r = Get-NetFirewallRule -Name $n -ErrorAction SilentlyContinue
    $state = 'absent'
    if ($r) { $state = ('{0}, {1}' -f $r.Action, $r.Enabled) }
    Report ($null -ne $r -and [string]$r.Enabled -eq 'True') ("firewall rule ${n}: $state") $cloudNeeded
}
Write-Output ''
Write-Output 'From the server: sh deploy/wireguard/check_tunnel.sh   (handshake, Ollama over the tunnel, from n8n too)'
if ($bad -gt 0) { Write-Output "$bad check(s) failed for mode $Mode"; exit 1 }
Write-Output "all checks passed for mode $Mode"
exit 0
