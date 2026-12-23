"""Windows Mobile Hotspot inspection and in-memory credential handoff for 2.4 GHz provisioning."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys

from .local_service import (
    ClientError,
    hidden_process_options,
    powershell_environment,
    run_powershell_script,
    windows_powershell,
)
from .management import ManagementError

BAND_LABELS = {
    'TwoPointFourGigahertz': '2.4 GHz',
    'FiveGigahertz': '5 GHz',
    'SixGigahertz': '6 GHz',
    'Auto': '自动',
}

_WINRT_CREDENTIAL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] | Out-Null
[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime] | Out-Null
$profiles = @([Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()) + @([Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles())
$selected = $null
foreach ($profile in $profiles) {
    if ($null -eq $profile) { continue }
    try {
        $candidate = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
        if ($candidate.TetheringOperationalState.ToString() -eq 'On') { $selected = $candidate; break }
    } catch { }
}
if ($null -eq $selected) {
    @{connected=$false} | ConvertTo-Json -Compress
    exit 0
}
$cfg = $selected.GetCurrentAccessPointConfiguration()
@{
    connected = $true
    band = $cfg.Band.ToString()
    ssid = [string]$cfg.Ssid
    passphrase = [string]$cfg.Passphrase
} | ConvertTo-Json -Compress
"""


def _hotspot_script_path():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent / 'Hotspot.ps1'
    return Path(__file__).resolve().parents[1] / 'distribution' / 'Hotspot.ps1'


def _run_encoded_powershell(script, timeout=15):
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    kernel = None
    if os.name == 'nt' and getattr(sys, 'frozen', False):
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
        kernel.SetDllDirectoryW(None)
    try:
        return subprocess.run(
            [windows_powershell(), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            env=powershell_environment(),
            capture_output=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            **hidden_process_options(),
        )
    finally:
        if kernel:
            kernel.SetDllDirectoryW(sys._MEIPASS)


def inspect_hotspot():
    """Return non-secret Windows Mobile Hotspot state (never reads or outputs passphrase)."""
    if os.name != 'nt':
        return dict(
            supported=False,
            connected=False,
            band=None,
            band_raw=None,
            is_24g=False,
            ssid=None,
            message='请在电脑网络设置中开启 2.4 GHz 热点',
        )
    script = _hotspot_script_path()
    result = run_powershell_script(script)
    if result.returncode:
        raise ClientError('无法读取电脑热点状态，请在 Windows 网络设置中检查')
    try:
        data = json.loads(result.stdout.lstrip('\ufeff'))
    except ValueError as exc:
        raise ClientError('无法解析电脑热点状态，请在 Windows 网络设置中检查') from exc
    band_raw = data.get('band')
    band_label = BAND_LABELS.get(band_raw, band_raw)
    connected = bool(data.get('connected'))
    is_24g = connected and band_raw in ('TwoPointFourGigahertz', 'Auto')
    if connected:
        if band_raw == 'FiveGigahertz':
            message = '本机热点已开启但当前为 5 GHz；ESP32-S3 仅支持 2.4 GHz，请在 Windows 热点设置中切换频段'
        elif band_raw == 'SixGigahertz':
            message = '本机热点已开启但当前为 6 GHz；ESP32-S3 仅支持 2.4 GHz，请在 Windows 热点设置中切换频段'
        else:
            message = '电脑热点已开启，请确认使用 2.4 GHz 频段'
    else:
        message = '请在 Windows 设置 → 网络和 Internet → 移动热点中开启 2.4 GHz 热点'
    return dict(
        supported=bool(data.get('supported', False)),
        connected=connected,
        band=band_label,
        band_raw=band_raw,
        is_24g=is_24g,
        ssid=data.get('ssid') if connected else None,
        message=message,
    )


def read_hotspot_credentials():
    """Read running Windows hotspot SSID and passphrase strictly in memory.

    Never persist, log, or return the passphrase to untrusted callers or browsers.
    """
    if os.name != 'nt':
        raise ManagementError('一键读取本机移动热点仅支持 Windows 系统')
    result = _run_encoded_powershell(_WINRT_CREDENTIAL_SCRIPT, timeout=15)
    if result.returncode:
        raise ManagementError('无法读取 Windows 移动热点配置，请手动输入 SSID 与密码')
    try:
        data = json.loads(result.stdout.lstrip('\ufeff'))
    except ValueError as exc:
        raise ManagementError('Windows 移动热点返回格式无效，请手动输入 SSID 与密码') from exc
    if not data.get('connected'):
        raise ManagementError('本机 Windows 移动热点尚未开启，请先在系统设置中开启 2.4 GHz 移动热点')
    band_raw = data.get('band')
    if band_raw in ('FiveGigahertz', 'SixGigahertz'):
        label = BAND_LABELS.get(band_raw, band_raw)
        raise ManagementError(f'本机移动热点当前为 {label}，RMLink 仅支持 2.4 GHz；请先在 Windows 移动热点中切换为 2.4 GHz')
    ssid = data.get('ssid')
    passphrase = data.get('passphrase')
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode('utf-8')) <= 32 or '\0' in ssid:
        raise ManagementError('本机移动热点名称无效或超过 32 字节，请手动配置')
    if not isinstance(passphrase, str) or '\0' in passphrase or (passphrase and not 8 <= len(passphrase.encode('utf-8')) <= 63):
        raise ManagementError('本机移动热点密码长度不符合 WPA2 要求（8–63 字节），请手动配置')
    return ssid, passphrase, BAND_LABELS.get(band_raw, band_raw or '2.4 GHz')
