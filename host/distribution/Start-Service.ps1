$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'bin\rmlink.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw 'RMLink client missing; reinstall the component.' }
$status = & $exe service start --json
if ($LASTEXITCODE -ne 0) { throw "RMLink startup failed: $status" }
