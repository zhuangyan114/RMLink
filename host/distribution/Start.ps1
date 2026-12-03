param([switch]$Foreground)
$ErrorActionPreference = 'Stop'
if (-not $Foreground) {
    $client = Join-Path $PSScriptRoot 'bin\rmlink.exe'
    if (-not (Test-Path -LiteralPath $client)) { throw 'RMLink client missing; reinstall the component.' }
    $status = & $client service start --json
    if ($LASTEXITCODE -ne 0) { throw "RMLink startup failed: $status" }
    $port = ($status | ConvertFrom-Json).api_port
    Write-Output "RMLink component started; API: http://127.0.0.1:${port}/v1"
    exit 0
}
$exe = Join-Path $PSScriptRoot 'bin\RMLinkConnector.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw 'RMLinkConnector.exe missing' }
$state = Join-Path $env:USERPROFILE '.rmlink'
New-Item -ItemType Directory -Force $state | Out-Null
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
& icacls.exe $state /inheritance:r /grant:r ("*$($sid.Value):(OI)(CI)F") '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Cannot protect connector state permissions' }
& $exe serve
exit $LASTEXITCODE
