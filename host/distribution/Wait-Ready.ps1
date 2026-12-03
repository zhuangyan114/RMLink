param([Parameter(Mandatory=$true)][int]$ServiceProcessId, [int]$TimeoutSeconds=30)
$ErrorActionPreference='Stop'
$timer=[Diagnostics.Stopwatch]::StartNew()
$state=Join-Path $env:USERPROFILE '.rmlink'
$statePath=Join-Path $state 'connector.json'
$endpointPath=Join-Path $state 'service-endpoint.json'
while ($timer.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
    if (-not (Get-Process -Id $ServiceProcessId -ErrorAction SilentlyContinue)) { throw 'Connector exited during startup; inspect the service logs.' }
    $response=$null
    try {
        $token=(Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json).token
        $port=3243
        if (Test-Path -LiteralPath $endpointPath) {
            $endpoint=Get-Content -LiteralPath $endpointPath -Raw | ConvertFrom-Json
            if ($endpoint.version -eq 1 -and ($endpoint.port -is [long] -or $endpoint.port -is [int]) -and
                $endpoint.port -ge 1 -and $endpoint.port -le 65535) { $port=$endpoint.port }
        }
        $request=[Net.HttpWebRequest]::Create("http://127.0.0.1:${port}/v1/status")
        $request.Proxy=$null; $request.Timeout=1000; $request.ReadWriteTimeout=1000
        $request.Headers['Authorization']='Bearer '+$token
        $response=$request.GetResponse()
        if ([int]$response.StatusCode -eq 200) { return }
    } catch { } finally { if ($response) { $response.Close() } }
    Start-Sleep -Milliseconds 200
}
throw 'Connector API did not become ready within the startup deadline; inspect the service logs.'
