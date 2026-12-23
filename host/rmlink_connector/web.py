"""Local Web Console HTTP server, same-origin session security, and management helpers."""
import asyncio
import base64
from collections import deque
import contextlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import parse_qs

from . import __version__
from .firmware import (
    DEFAULT_REPOSITORY,
    FirmwareError,
    download_release,
    image_info,
    latest_release,
)
from .hotspot import inspect_hotspot, read_hotspot_credentials
from .installer import (
    InstallerError,
    download_installer,
    latest_installer_release,
    launch_installer,
    version_tuple,
)
from .local_service import (
    ClientError,
    LocalService,
    hidden_process_options,
    powershell_environment,
    windows_powershell,
)
from .management import ManagementError
from .target import TargetAccessError
from .telemetry import Rates

SESSION_COOKIE = 'rmlink_web'
TICKET_TTL_SECONDS = 60.0
SESSION_TTL_SECONDS = 24 * 3600.0
MAX_TICKETS = 32
MAX_SESSIONS = 16

STATIC_ASSETS = {
    'styles.css': 'text/css; charset=utf-8',
    'motion.js': 'text/javascript; charset=utf-8',
    'app.js': 'text/javascript; charset=utf-8',
}

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="8" fill="#111114"/>'
    '<path d="M8 22V10h6.4c2.8 0 4.6 1.5 4.6 3.9 0 1.8-1 3.1-2.6 3.6L19.6 22h-3.3l-2.8-4.1H11V22H8zm3-6.6h3c1.2 0 2-.6 2-1.6s-.8-1.5-2-1.5h-3v3.1z" fill="#f4f4f6"/>'
    '<circle cx="23.5" cy="20.5" r="2.8" fill="#22c55e"/>'
    '</svg>'
).encode('utf-8')

WIFI_DISCONNECT_REASONS = {
    0: '无异常记录',
    1: '未指定断开原因',
    2: '认证已过期',
    3: '设备主动离开网络',
    4: '长时间无响应被断开',
    8: '客户端已断开关联',
    15: '四次握手超时（通常为 Wi-Fi 密码错误）',
    16: '组密钥握手超时',
    23: 'IEEE 802.1X 认证失败',
    200: '信标丢失（信号过弱或热点已关闭）',
    201: '未扫描到该 2.4 GHz 网络（请确认热点已开启且为 2.4 GHz 频段）',
    202: '认证失败（请核对 Wi-Fi 密码）',
    203: '关联失败（路由器或热点拒绝连接）',
    204: '握手超时（通常为密码错误或无线干扰）',
    205: '连接失败',
    210: '未匹配到兼容的安全认证方式（请确认 WPA2/WPA3 设置）',
}

AUTH_REQUIRED_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RMLink 控制台 · 需要本地会话授权</title>
<style>
  :root { color-scheme: dark light; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #09090b; color: #f4f4f6;
    font-family: "Inter", "PingFang SC", "Microsoft YaHei UI", "Segoe UI", system-ui, sans-serif;
    padding: 24px;
  }
  .card {
    max-width: 440px; width: 100%; background: #111114;
    border: 1px solid rgba(255,255,255,0.1); border-radius: 14px; padding: 24px;
  }
  h1 { margin: 0 0 8px; font-size: 18px; letter-spacing: -0.02em; }
  p { margin: 0 0 14px; font-size: 13px; color: #b4b4be; line-height: 1.6; }
  code {
    display: block; padding: 10px 12px; border-radius: 8px;
    background: #0c0c0f; border: 1px solid rgba(255,255,255,0.08);
    font-family: "JetBrains Mono", Consolas, monospace; font-size: 12.5px; color: #f4f4f6;
  }
</style>
</head>
<body>
  <div class="card">
    <h1>RMLink 控制台会话已失效</h1>
    <p>为防止其他网页访问本地调试服务，RMLink 控制台仅通过本地一次性授权链接打开。后台服务重启后也需要重新授权。</p>
    <p>请双击桌面 / 开始菜单的 RMLink 图标，或在终端执行以下命令重新打开：</p>
    <code>rmlink web</code>
  </div>
</body>
</html>
"""


def disconnect_reason_text(code):
    if not isinstance(code, int):
        return ''
    if code in WIFI_DISCONNECT_REASONS:
        return WIFI_DISCONNECT_REASONS[code]
    return f'Wi-Fi 断开码 {code}'


def web_assets_dir():
    local = Path(__file__).resolve().parent / 'web_assets'
    if local.is_dir():
        return local
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        bundled = Path(meipass) / 'rmlink_web_assets'
        if bundled.is_dir():
            return bundled
    return local


def parse_cookies(raw):
    cookies = {}
    if not raw:
        return cookies
    for item in raw.split(';'):
        if '=' not in item:
            continue
        key, value = item.split('=', 1)
        cookies[key.strip()] = value.strip()
    return cookies


class WebConsole:
    """Same-origin authenticated local web UI attached to Connector."""

    def __init__(self, connector):
        self.c = connector
        self.tickets = {}
        self.sessions = {}
        self.rates = Rates()
        self.ota_jobs = {}
        self._ota_tasks = {}
        self._restart_spawner = None

    def _prune(self):
        now = time.monotonic()
        for code, expires in list(self.tickets.items()):
            if expires <= now:
                self.tickets.pop(code, None)
        for sid, session in list(self.sessions.items()):
            if session['expires'] <= now:
                self.sessions.pop(sid, None)

    def mint_ticket(self):
        self._prune()
        while len(self.tickets) >= MAX_TICKETS:
            oldest = next(iter(self.tickets))
            self.tickets.pop(oldest, None)
        ticket = secrets.token_hex(32)
        self.tickets[ticket] = time.monotonic() + TICKET_TTL_SECONDS
        port = self.c.api_port
        base_url = f'http://127.0.0.1:{port}/'
        return {
            'ticket': ticket,
            'expires_in': int(TICKET_TTL_SECONDS),
            'api_port': port,
            'base_url': base_url,
            'url': f'http://127.0.0.1:{port}/web/login?ticket={ticket}',
        }

    def _create_session(self):
        self._prune()
        while len(self.sessions) >= MAX_SESSIONS:
            oldest = next(iter(self.sessions))
            self.sessions.pop(oldest, None)
        sid = secrets.token_hex(32)
        csrf = secrets.token_hex(32)
        self.sessions[sid] = {
            'sid': sid,
            'csrf': csrf,
            'created': time.monotonic(),
            'expires': time.monotonic() + SESSION_TTL_SECONDS,
        }
        return self.sessions[sid]

    def _session_from_headers(self, headers):
        self._prune()
        sid = parse_cookies(headers.get('cookie', '')).get(SESSION_COOKIE)
        if not sid:
            return None
        for known_sid, session in self.sessions.items():
            if hmac.compare_digest(known_sid, sid):
                return session
        return None

    def _allowed_hosts(self):
        port = self.c.api_port
        return {f'127.0.0.1:{port}', f'localhost:{port}'}

    def _valid_host(self, headers):
        host = headers.get('host', '').strip().lower()
        return host in self._allowed_hosts(), host

    @staticmethod
    def _security_headers(extra=None):
        items = [
            ('X-Content-Type-Options', 'nosniff'),
            ('X-Frame-Options', 'DENY'),
            ('Referrer-Policy', 'no-referrer'),
            ('Cache-Control', 'no-store'),
            (
                'Content-Security-Policy',
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            ),
        ]
        if extra:
            items.extend(extra)
        return items

    @staticmethod
    def _json_reply(code, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=True).encode('utf-8')
        return code, 'application/json; charset=utf-8', body, WebConsole._security_headers(extra_headers)

    @staticmethod
    def _html_reply(code, html_text, extra_headers=None):
        body = html_text.encode('utf-8')
        return code, 'text/html; charset=utf-8', body, WebConsole._security_headers(extra_headers)

    def _consume_ticket(self, ticket):
        self._prune()
        if not ticket:
            return False
        matched = None
        for known in list(self.tickets):
            if hmac.compare_digest(known, ticket):
                matched = known
                break
        if matched is None:
            return False
        self.tickets.pop(matched, None)
        return True

    def _validate_api_request(self, headers):
        if 'transfer-encoding' in headers:
            return None, self._json_reply(403, {'error': 'chunked_request_denied'})
        host_ok, host = self._valid_host(headers)
        if not host_ok:
            return None, self._json_reply(403, {'error': 'invalid_host'})
        sec_fetch_site = headers.get('sec-fetch-site', '').strip().lower()
        if sec_fetch_site and sec_fetch_site != 'same-origin':
            return None, self._json_reply(403, {'error': 'cross_site_request_denied'})
        origin = headers.get('origin', '').strip().lower()
        if origin and origin != f'http://{host}':
            return None, self._json_reply(403, {'error': 'cross_origin_request_denied'})
        session = self._session_from_headers(headers)
        if session is None:
            return None, self._json_reply(401, {'error': 'web_session_required'})
        csrf = headers.get('x-rmlink-csrf', '')
        if not csrf or not hmac.compare_digest(csrf, session['csrf']):
            return None, self._json_reply(403, {'error': 'csrf_token_invalid'})
        return session, None

    async def handle_http(self, method, raw_path, headers, body_bytes):
        route_path, _, query = raw_path.partition('?')
        host_ok, _ = self._valid_host(headers)
        if not host_ok:
            return self._json_reply(403, {'error': 'invalid_host'})

        if route_path == '/favicon.ico' and method == 'GET':
            return 200, 'image/svg+xml', FAVICON_SVG, self._security_headers()

        if route_path == '/web/login' and method == 'GET':
            sec_site = headers.get('sec-fetch-site', '').strip().lower()
            if sec_site == 'cross-site':
                return self._html_reply(403, AUTH_REQUIRED_HTML)
            params = parse_qs(query, keep_blank_values=False)
            ticket = params.get('ticket', [''])[0]
            if not self._consume_ticket(ticket):
                return self._html_reply(401, AUTH_REQUIRED_HTML)
            session = self._create_session()
            cookie = f'{SESSION_COOKIE}={session["sid"]}; HttpOnly; SameSite=Strict; Path=/'
            return 302, 'text/plain; charset=utf-8', b'', self._security_headers([
                ('Location', '/'),
                ('Set-Cookie', cookie),
            ])

        if route_path == '/web/logout' and method == 'POST':
            session, err = self._validate_api_request(headers)
            if err:
                return err
            self.sessions.pop(session['sid'], None)
            cookie = f'{SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'
            return self._json_reply(200, {'logged_out': True}, [('Set-Cookie', cookie)])

        if route_path in ('/', '/index.html') and method == 'GET':
            sec_site = headers.get('sec-fetch-site', '').strip().lower()
            if sec_site == 'cross-site':
                return self._html_reply(403, AUTH_REQUIRED_HTML)
            session = self._session_from_headers(headers)
            if session is None:
                return self._html_reply(401, AUTH_REQUIRED_HTML)
            index_path = web_assets_dir() / 'index.html'
            if not index_path.is_file():
                return self._json_reply(500, {'error': 'web_assets_missing'})
            html = index_path.read_text(encoding='utf-8').replace('__RMLINK_CSRF__', session['csrf'])
            return self._html_reply(200, html)

        if route_path.startswith('/web/assets/') and method == 'GET':
            name = route_path[len('/web/assets/'):]
            content_type = STATIC_ASSETS.get(name)
            if not content_type:
                return self._json_reply(404, {'error': 'asset_not_found'})
            asset_path = web_assets_dir() / name
            if not asset_path.is_file():
                return self._json_reply(404, {'error': 'asset_not_found'})
            return 200, content_type, asset_path.read_bytes(), self._security_headers()

        if route_path.startswith('/web/api/'):
            _, err = self._validate_api_request(headers)
            if err:
                return err
            try:
                body = json.loads(body_bytes) if body_bytes else {}
                if not isinstance(body, dict):
                    raise ValueError('Expected JSON object')
                result = await self.route_api(method, route_path[len('/web/api'):], query, body)
                return self._json_reply(200, result)
            except (ManagementError, FirmwareError, InstallerError, ClientError) as exc:
                return self._json_reply(400, {'error': str(exc), 'code': type(exc).__name__})
            except TargetAccessError as exc:
                busy = exc.code == 'TargetBusy'
                return self._json_reply(409 if busy else 503, {'error': str(exc)[:400], 'code': exc.code})
            except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                return self._json_reply(400, {'error': str(exc) or 'invalid_request'})
            except (OSError, ConnectionError, TimeoutError) as exc:
                return self._json_reply(503, {'error': str(exc)[:400]})

        return self._json_reply(404, {'error': 'not_found'})

    def _status_payload(self):
        snap = self.c.snapshot()
        now = time.monotonic()
        trials = {}
        for key, (_, deadline, _) in list(self.c.lan.trials.items()):
            remaining = max(0.0, deadline - now)
            if remaining > 0:
                trials[key] = {'remaining_seconds': round(remaining, 1)}
        pairs = {}
        for key, rid in list(self.c.lan.pending.items()):
            req = self.c.lan.requests.get(rid)
            if req and req.get('state') == 'waiting':
                remaining = max(0.0, req['timeout'] - (now - req['started']))
                pairs[key] = {
                    'request_id': rid,
                    'colors': list(req.get('colors', [])),
                    'state': req.get('state'),
                    'remaining_seconds': round(remaining, 1),
                }
        proxy = self.c.lan.proxy
        openocd = {
            'active': bool(proxy),
            'device_id': proxy.key if proxy else None,
            'host': '127.0.0.1',
            'port': 3241,
        }
        snap['openocd'] = openocd
        snap['active_trials'] = trials
        snap['pending_pairs'] = pairs
        snap['ota_jobs'] = {k: dict(v) for k, v in self.ota_jobs.items()}
        snap['preferences'] = dict(self.c.state.data.get('preferences', {}))
        snap['default_repository'] = DEFAULT_REPOSITORY
        snap['platform'] = os.name
        return snap

    async def _provision_hotspot(self, key):
        c = self.c
        if key not in c.devices and key not in c.state.data['paired']:
            raise ManagementError('未找到该设备，请先刷新设备列表或连接 USB')
        ssid, passphrase, band_label = await asyncio.to_thread(read_hotspot_credentials)
        try:
            result = await c.route(
                'POST',
                f'/v1/devices/{key}/wifi',
                {'ssid': ssid, 'password': passphrase},
            )
        finally:
            passphrase = None
        return dict(result, ssid=ssid, band=band_label)

    def _start_github_ota(self, key, body):
        c = self.c
        if key not in c.devices and key not in c.state.data['paired']:
            raise ManagementError('未找到该设备')
        c.management.idle(key)
        existing_task = self._ota_tasks.get(key)
        if existing_task and not existing_task.done():
            raise FirmwareError('该设备已有正在进行的固件升级任务')
        repo = body.get('repository') or c.state.data.get('preferences', {}).get('firmware_repository') or DEFAULT_REPOSITORY
        prerelease = bool(body.get('prerelease', False))
        job = {
            'device_id': key,
            'phase': 'checking',
            'message': '正在查询设备硬件配置与 GitHub 最新固件...',
            'received': 0,
            'bytes': 0,
            'version': None,
            'current_version': c.devices[key].firmware if key in c.devices else None,
            'error': None,
            'done': False,
            'upload_id': None,
            'started_at': time.time(),
        }
        self.ota_jobs[key] = job
        task = asyncio.create_task(self._run_github_ota(key, repo, prerelease, job))
        self._ota_tasks[key] = task
        return dict(job)

    async def _run_github_ota(self, key, repo, prerelease, job):
        c = self.c
        upload_id = None
        try:
            info = await c.management.firmware.info(key)
            if not info.get('supported'):
                raise FirmwareError(info.get('message') or '当前设备离线或不支持 OTA 升级')
            job['current_version'] = info.get('version')
            release = await asyncio.to_thread(latest_release, repo, prerelease)
            job['version'] = release['version']
            job['phase'] = 'downloading'
            job['message'] = f'正在从 GitHub 下载并校验 v{release["version"]} 固件...'
            target_profile = info.get('migration_profile') or info['profile']
            cache_dir = c.state.directory / 'firmware-cache'
            try:
                downloaded = await asyncio.to_thread(download_release, release, info['profile'], cache_dir)
            except FirmwareError:
                if target_profile != info['profile']:
                    downloaded = await asyncio.to_thread(download_release, release, target_profile, cache_dir)
                else:
                    raise
            raw = await asyncio.to_thread(Path(downloaded['path']).read_bytes)
            job['bytes'] = len(raw)
            job['phase'] = 'uploading'
            job['message'] = f'正在写入备用分区 v{downloaded["version"]}...'
            begun = await c.management.firmware.route(key, {
                'action': 'begin',
                'size': downloaded['bytes'],
                'sha256': downloaded['sha256'],
                'profile': downloaded['profile'],
                'elf_sha256': downloaded['elf_sha256'],
            })
            upload_id = begun['upload_id']
            job['upload_id'] = upload_id
            for offset in range(0, len(raw), 4096):
                chunk = raw[offset:offset + 4096]
                res = await c.management.firmware.route(key, {
                    'action': 'write',
                    'upload_id': upload_id,
                    'offset': offset,
                    'data': base64.b64encode(chunk).decode('ascii'),
                })
                job['received'] = res['received']
            job['phase'] = 'committing'
            job['message'] = '镜像写入完成，正在校验完整性并重启设备...'
            await c.management.firmware.route(key, {'action': 'finish', 'upload_id': upload_id})
            upload_id = None
            job['upload_id'] = None
            job['phase'] = 'rebooting'
            job['message'] = '设备正在重启并确认新固件启动...'
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                await asyncio.sleep(1.5)
                try:
                    status = await c.management.firmware.info(key)
                    last = status.get('last_update') or {}
                    if status.get('connected') and (
                        last.get('state') == 'boot_confirmed'
                        or (status.get('elf_sha256') == downloaded['elf_sha256'] and status.get('boot_state') == 2)
                    ):
                        job['phase'] = 'boot_confirmed'
                        job['message'] = f'固件 v{downloaded["version"]} 已启动并确认成功'
                        job['done'] = True
                        return
                except Exception:
                    pass
            job['phase'] = 'rebooting_timeout'
            job['message'] = '固件已写入并重启设备；若设备重新上线请刷新确认版本（若启动异常会自动回滚）'
            job['done'] = True
        except asyncio.CancelledError:
            if upload_id:
                with contextlib.suppress(Exception):
                    await c.management.firmware.route(key, {'action': 'abort', 'upload_id': upload_id})
            job['phase'] = 'cancelled'
            job['message'] = '已取消固件升级，原系统分区未受影响'
            job['done'] = True
        except Exception as exc:
            if upload_id:
                with contextlib.suppress(Exception):
                    await c.management.firmware.route(key, {'action': 'abort', 'upload_id': upload_id})
            job['phase'] = 'failed'
            job['error'] = str(exc)
            job['message'] = str(exc)
            job['done'] = True

    async def _cancel_ota_job(self, key):
        task = self._ota_tasks.get(key)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif key in self.c.management.firmware.uploads:
            await self.c.management.firmware.release(key, abort=True)
        return dict(self.ota_jobs.get(key, {'device_id': key, 'phase': 'cancelled', 'done': True}))

    def _diagnostics(self):
        snap = self.c.snapshot()
        checks = [
            {'name': '后台服务', 'ok': True, 'detail': f'运行中（v{__version__} · 127.0.0.1:{self.c.api_port}）'},
            {'name': '设备发现', 'ok': not snap.get('discovery_error'), 'detail': snap.get('discovery_error') or '正常'},
        ]
        for device in snap['devices']:
            key = device['device_id']
            label = device.get('alias') or key
            err = snap.get('connection_errors', {}).get(key)
            detail = err or (f'已连接（{(device.get("active_transport") or device.get("transport") or "").upper()}）' if device['connected'] else '未连接')
            checks.append({'name': label, 'ok': device['connected'], 'detail': detail})
        return {
            'client_version': __version__,
            'checks': checks,
            'status': snap,
            'note': '未读取凭据文件内容，未获取目标控制权，未执行主动测速',
        }

    def _read_logs(self, lines):
        if not 1 <= lines <= 500:
            raise ClientError('日志行数需为 1–500')
        logs_dir = self.c.state.directory / 'logs'
        result = {}
        for name in ('service.log', 'service-error.log'):
            path = logs_dir / name
            if path.is_file():
                with path.open(encoding='utf-8', errors='replace') as stream:
                    result[name] = ''.join(deque(stream, maxlen=lines)).strip() or '暂无日志'
        return {'files': result, 'logs_dir': str(logs_dir)}

    def _autostart(self, enabled=None):
        runtime = LocalService(self.c.state.directory, self.c.api_port)
        return runtime.autostart(enabled)

    def _spawn_restart_helper(self):
        if self._restart_spawner is not None:
            return self._restart_spawner()
        if os.name != 'nt':
            raise ClientError('网页内自动重启目前仅支持 Windows，请运行 rmlink service restart')
        pid = os.getpid()
        state_dir = str(self.c.state.directory)
        port_arg = f", '--api-port', '{self.c.api_port}'" if self.c.api_port else ''
        if getattr(sys, 'frozen', False):
            exe = str(Path(sys.executable).with_name('RMLinkConnector.exe'))
            start_cmd = f"Start-Process -FilePath $env:RMLINK_RESTART_EXE -ArgumentList @('--state-dir', $env:RMLINK_RESTART_DIR{port_arg}, 'serve') -WindowStyle Hidden"
            extra_env = {'RMLINK_RESTART_EXE': exe, 'RMLINK_RESTART_DIR': state_dir}
        else:
            py_exe = sys.executable
            host_root = str(Path(__file__).resolve().parents[1])
            start_cmd = f"$env:PYTHONPATH = $env:RMLINK_RESTART_PYTHONPATH; Start-Process -FilePath $env:RMLINK_RESTART_EXE -ArgumentList @('-m', 'rmlink_connector', '--state-dir', $env:RMLINK_RESTART_DIR{port_arg}, 'serve') -WindowStyle Hidden"
            extra_env = {'RMLINK_RESTART_EXE': py_exe, 'RMLINK_RESTART_DIR': state_dir, 'RMLINK_RESTART_PYTHONPATH': host_root}
        script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$proc = Get-Process -Id {pid} -ErrorAction SilentlyContinue
if ($proc) {{ Wait-Process -InputObject $proc -Timeout 12 }}
Start-Sleep -Milliseconds 200
{start_cmd}
"""
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        env = powershell_environment()
        env.update(extra_env)
        kernel = None
        if os.name == 'nt' and getattr(sys, 'frozen', False):
            import ctypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
            kernel.SetDllDirectoryW(None)
        try:
            subprocess.Popen(
                [windows_powershell(), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **hidden_process_options(),
            )
        finally:
            if kernel:
                kernel.SetDllDirectoryW(sys._MEIPASS)

    async def _restart_service(self):
        c = self.c
        if c.management.firmware.uploads or any(not t.done() for t in self._ota_tasks.values()):
            raise FirmwareError('固件升级正在进行，无法重启后台服务')
        if c.sessions or c.lan.proxy or any(b.owner for b in c.brokers.values()):
            raise TargetAccessError('当前存在活动调试会话或 OpenOCD 代理，请先结束后再重启服务', 'TargetBusy')
        self._spawn_restart_helper()
        loop = asyncio.get_running_loop()
        loop.call_later(0.15, c.stopping.set)
        return {'restarting': True, 'message': '后台服务正在安全重启，请数秒后重新通过 rmlink web 打开控制台'}

    async def _batch_unpair(self, body):
        raw_ids = body.get('device_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ManagementError('请至少选择一台要移除的设备')
        if len(raw_ids) > 64:
            raise ManagementError('单次最多移除 64 台设备')
        ordered_ids = []
        seen = set()
        for item in raw_ids:
            if not isinstance(item, str):
                raise ManagementError('设备编号列表格式无效')
            key = item.strip().lower()
            if key not in seen:
                seen.add(key)
                ordered_ids.append(key)
        removed = []
        failed = []
        for key in ordered_ids:
            if not re.fullmatch(r'[0-9a-f]{12}', key):
                failed.append({'device_id': key, 'error': '无效设备编号'})
                continue
            ota_task = self._ota_tasks.get(key)
            if (ota_task and not ota_task.done()) or key in self.c.management.firmware.uploads:
                failed.append({'device_id': key, 'error': '设备正在升级固件，请先完成或取消升级'})
                continue
            try:
                await self.c.route('POST', '/v1/unpair', {'device_id': key})
                self.ota_jobs.pop(key, None)
                removed.append(key)
            except (ManagementError, FirmwareError, TargetAccessError, ValueError, OSError, ConnectionError, TimeoutError) as exc:
                failed.append({'device_id': key, 'error': str(exc)})
        return {'removed': removed, 'failed': failed, 'status': self._status_payload()}

    async def route_api(self, method, path, query, body):
        c = self.c
        if method == 'GET' and path == '/status':
            return self._status_payload()
        if method == 'GET' and path == '/devices':
            return await c.route('GET', '/v1/devices', {})
        if method == 'POST' and path == '/devices/batch-unpair':
            return await self._batch_unpair(body)
        if method == 'POST' and path == '/unpair':
            key = body.get('device_id')
            ota_task = self._ota_tasks.get(key) if isinstance(key, str) else None
            if (ota_task and not ota_task.done()) or (isinstance(key, str) and key in c.management.firmware.uploads):
                raise FirmwareError('设备正在升级固件，请先完成或取消升级')
            result = await c.route('POST', '/v1/unpair', body)
            if isinstance(key, str):
                self.ota_jobs.pop(key, None)
            return result
        if method == 'POST' and path in ('/discover', '/pair', '/connect', '/disconnect', '/transport', '/alias'):
            return await c.route('POST', '/v1' + path, body)
        if path == '/preferences' and method in ('GET', 'POST'):
            return await c.route(method, '/v1/preferences', body)
        if path == '/openocd' and method in ('GET', 'POST', 'DELETE'):
            return await c.route(method, '/v1/openocd', body)
        if path.startswith('/pair/') and method in ('GET', 'DELETE'):
            rid = path[len('/pair/'):]
            if not re.fullmatch(r'[0-9a-f]{16,64}', rid):
                raise ManagementError('无效配对请求编号')
            return await c.route(method, '/v1/pair/' + rid, {})
        if method == 'GET' and path == '/hotspot':
            return await asyncio.to_thread(inspect_hotspot)
        if method == 'GET' and path == '/diagnostics':
            return self._diagnostics()
        if method == 'GET' and path == '/logs':
            params = parse_qs(query)
            raw_lines = params.get('lines', ['120'])[0]
            try:
                lines = int(raw_lines)
            except ValueError as exc:
                raise ClientError('日志行数必须为整数') from exc
            return self._read_logs(lines)
        if path == '/autostart' and method in ('GET', 'POST'):
            if method == 'GET':
                try:
                    return dict(supported=os.name == 'nt', **self._autostart(None))
                except ClientError as exc:
                    return dict(supported=False, start_at_logon=False, message=str(exc))
            enabled = body.get('enabled')
            if type(enabled) is not bool:
                raise ManagementError('enabled 参数必须为布尔值')
            return dict(supported=True, **self._autostart(enabled))
        if method == 'POST' and path == '/service/restart':
            return await self._restart_service()
        if method == 'GET' and path == '/firmware/latest':
            params = parse_qs(query)
            repo = params.get('repo', [''])[0] or c.state.data.get('preferences', {}).get('firmware_repository') or DEFAULT_REPOSITORY
            prerelease = params.get('prerelease', ['0'])[0] in ('1', 'true', 'True')
            return await asyncio.to_thread(latest_release, repo, prerelease)
        if method == 'GET' and path == '/client/update':
            params = parse_qs(query)
            repo = params.get('repo', [''])[0] or c.state.data.get('preferences', {}).get('firmware_repository') or DEFAULT_REPOSITORY
            prerelease = params.get('prerelease', ['0'])[0] in ('1', 'true', 'True')
            return await asyncio.to_thread(latest_installer_release, repo, prerelease)
        if method == 'POST' and path == '/client/update/install':
            if c.sessions or c.lan.proxy or any(b.owner for b in c.brokers.values()):
                raise TargetAccessError('当前存在活动调试会话，请先结束调试再安装客户端更新', 'TargetBusy')
            repo = body.get('repository') or c.state.data.get('preferences', {}).get('firmware_repository') or DEFAULT_REPOSITORY
            prerelease = bool(body.get('prerelease', False))
            silent = bool(body.get('silent', False))
            release = await asyncio.to_thread(latest_installer_release, repo, prerelease)
            updates_dir = c.state.directory / 'updates'
            downloaded = await asyncio.to_thread(download_installer, release, updates_dir)
            launched = await asyncio.to_thread(
                launch_installer,
                downloaded['path'],
                expected_sha256=downloaded['sha256'],
                silent=silent,
                wait_pid=-1,
            )
            return dict(downloaded, **launched)

        parts = path.split('/')
        if len(parts) >= 4 and parts[1] == 'devices':
            key = parts[2]
            if not re.fullmatch(r'[0-9a-f]{12}', key):
                raise ManagementError('无效设备编号')
            tail = parts[3:]
            if tail == ['health'] and method == 'GET':
                return await c.route('GET', f'/v1/devices/{key}/health', {})
            if tail == ['metrics'] and method == 'GET':
                result = await c.route('GET', f'/v1/devices/{key}/metrics', {})
                result['rates'] = (
                    self.rates.update(key, result['traffic'])
                    if result.get('traffic')
                    else {'rx_bps': None, 'tx_bps': None}
                )
                return result
            if tail == ['wifi'] and method in ('GET', 'POST'):
                return await c.route(method, f'/v1/devices/{key}/wifi', body)
            if tail == ['wifi', 'profiles'] and method in ('GET', 'POST'):
                result = await c.route(method, f'/v1/devices/{key}/wifi/profiles', body)
                if method == 'GET' and isinstance(result, dict):
                    code = result.get('last_disconnect_reason')
                    result['last_disconnect_text'] = disconnect_reason_text(code) if code else ''
                return result
            if tail == ['wifi', 'hotspot'] and method == 'POST':
                return await self._provision_hotspot(key)
            if tail == ['peers'] and method in ('GET', 'POST'):
                return await c.route(method, f'/v1/devices/{key}/peers', body)
            if tail == ['firmware'] and method in ('GET', 'POST'):
                return await c.route(method, f'/v1/devices/{key}/firmware', body)
            if tail == ['firmware', 'update-latest'] and method == 'POST':
                return self._start_github_ota(key, body)
            if tail == ['firmware', 'job']:
                if method == 'GET':
                    job = self.ota_jobs.get(key)
                    return dict(job) if job else {'device_id': key, 'phase': 'idle', 'done': True}
                if method == 'DELETE':
                    return await self._cancel_ota_job(key)

        raise ValueError('Unsupported web API route')

    async def close(self):
        tasks = [task for task in self._ota_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._ota_tasks.clear()
