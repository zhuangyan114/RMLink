param(
    [string]$Python = 'D:\ESP32\ESP32idf\Espressif\python_env\idf5.1_py3.11_env\Scripts\python.exe',
    [ValidatePattern('^[A-Za-z0-9-]{1,40}$')][string]$BuildTag
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Python)) {
    $foundPython = Get-Command 'python' -ErrorAction SilentlyContinue
    if (-not $foundPython) { throw "Python executable not found at '$Python' or on PATH" }
    $Python = $foundPython.Source
}
$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $root 'artifacts\tools\connector-build-venv'
$build = Join-Path $root 'artifacts\build\connector'
if ($BuildTag) { $build += '-' + $BuildTag }
$pythonExe = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    & $Python -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Connector build environment failed' }
}
& $pythonExe -m pip install --disable-pip-version-check pyinstaller==6.16.0
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller install failed' }
New-Item -ItemType Directory -Force $build | Out-Null
# Remove obsolete attachments from an earlier build in the same output directory.
foreach ($retiredName in @('Driver.ps1','usbip-win2-LICENSE.txt')) {
    $retiredFile = Join-Path $build "dist\$retiredName"
    if (Test-Path -LiteralPath $retiredFile -PathType Leaf) {
        Remove-Item -LiteralPath $retiredFile
    }
}
& (Join-Path $PSScriptRoot 'Build-FlashAlgorithm.ps1') -Python $pythonExe
if ($LASTEXITCODE -ne 0) { throw 'Flash algorithm build failed' }
& $pythonExe -m pip freeze | Set-Content -Encoding utf8 (Join-Path $build 'build-requirements.txt')
$specDir = Join-Path $build 'spec'
$distDir = Join-Path $build 'dist'
$workDir = Join-Path $build 'work'
New-Item -ItemType Directory -Force $specDir | Out-Null
$specPath = Join-Path $specDir 'rmlink-suite.spec'
$hostDir = (Join-Path $root 'host').Replace('\', '\\')
$packDir = (Join-Path $root 'artifacts\build\target-pack').Replace('\', '\\')
$webAssetsDir = (Join-Path $root 'host\rmlink_connector\web_assets').Replace('\', '\\')
$connectorEntry = (Join-Path $root 'host\connector_entry.py').Replace('\', '\\')
$clientEntry = (Join-Path $root 'host\client_entry.py').Replace('\', '\\')
$consoleEntry = (Join-Path $root 'host\console_entry.py').Replace('\', '\\')
$iconPath = (Join-Path $root 'host\distribution\rmlink.ico').Replace('\', '\\')
@"
# -*- mode: python ; coding: utf-8 -*-
a_connector = Analysis(
    ['$connectorEntry'],
    pathex=['$hostDir'],
    binaries=[],
    datas=[('$packDir', 'rmlink_algorithms'), ('$webAssetsDir', 'rmlink_web_assets')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz_connector = PYZ(a_connector.pure)
exe_connector = EXE(
    pyz_connector,
    a_connector.scripts,
    [],
    exclude_binaries=True,
    name='RMLinkConnector',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon='$iconPath',
    contents_directory='_internal',
)

a_client = Analysis(
    ['$clientEntry'],
    pathex=['$hostDir'],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz_client = PYZ(a_client.pure)
exe_client = EXE(
    pyz_client,
    a_client.scripts,
    [],
    exclude_binaries=True,
    name='rmlink',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon='$iconPath',
    contents_directory='_internal',
)

a_console = Analysis(
    ['$consoleEntry'],
    pathex=['$hostDir'],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz_console = PYZ(a_console.pure)
exe_console = EXE(
    pyz_console,
    a_console.scripts,
    [],
    exclude_binaries=True,
    name='RMLinkConsole',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon='$iconPath',
    contents_directory='_internal',
)

coll = COLLECT(
    exe_connector,
    a_connector.binaries,
    a_connector.datas,
    exe_client,
    a_client.binaries,
    a_client.datas,
    exe_console,
    a_console.binaries,
    a_console.datas,
    strip=False,
    upx=False,
    name='bundle',
)
"@ | Set-Content -Encoding utf8 $specPath
if (Test-Path -LiteralPath (Join-Path $distDir '_internal')) {
    Remove-Item -LiteralPath (Join-Path $distDir '_internal') -Recurse -Force
}
if (Test-Path -LiteralPath (Join-Path $distDir 'bundle')) {
    Remove-Item -LiteralPath (Join-Path $distDir 'bundle') -Recurse -Force
}
& $pythonExe -m PyInstaller --noconfirm --clean --distpath $distDir --workpath $workDir $specPath
if ($LASTEXITCODE -ne 0) { throw 'Connector/client bundle build failed' }
$bundleDir = Join-Path $distDir 'bundle'
foreach ($item in Get-ChildItem -LiteralPath $bundleDir) {
    $dest = Join-Path $distDir $item.Name
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
    Move-Item -LiteralPath $item.FullName -Destination $dest
}
Remove-Item -LiteralPath $bundleDir -Recurse -Force
Copy-Item -LiteralPath (Join-Path $root 'host\distribution\Hotspot.ps1') -Destination (Join-Path $build 'dist\Hotspot.ps1')
Copy-Item -LiteralPath (Join-Path $root 'LICENSE') -Destination (Join-Path $build 'dist\RMLink-LICENSE.txt')
Copy-Item -LiteralPath (Join-Path $root 'host\algorithms\stm32f103c8\LICENSE') -Destination (Join-Path $build 'dist\Orbit-FlashAlgorithm-LICENSE.txt')
Copy-Item -LiteralPath (Join-Path $venv 'Lib\site-packages\pyinstaller-6.16.0.dist-info\licenses\COPYING.txt') -Destination (Join-Path $build 'dist\PyInstaller-COPYING.txt')
$basePython = & $pythonExe -c 'import sys; print(sys.base_prefix)'
$pythonLicense = Join-Path $basePython 'LICENSE.txt'
if (Test-Path -LiteralPath $pythonLicense) {
    Copy-Item -LiteralPath $pythonLicense -Destination (Join-Path $build 'dist\Python-LICENSE.txt')
}
Get-FileHash (Join-Path $build 'dist\RMLinkConnector.exe')
Get-FileHash (Join-Path $build 'dist\rmlink.exe')
Get-FileHash (Join-Path $build 'dist\RMLinkConsole.exe')
