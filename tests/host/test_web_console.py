"""Web Console HTTP security, session lifecycle, hotspot handoff, and CLI tests."""
import asyncio
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import console_entry
import rmlink_connector
from rmlink_connector.broker import Broker
from rmlink_connector.cli import main
from rmlink_connector.client import RMLinkError
from rmlink_connector.discovery import Device
from rmlink_connector.hotspot import read_hotspot_credentials
from rmlink_connector.local_service import ClientError
from rmlink_connector.management import ManagementError
from rmlink_connector.service import Connector
from rmlink_connector.state import State
from rmlink_connector.telemetry import Traffic
from rmlink_connector.web import disconnect_reason_text
from test_connector import FakeTransport, ID


async def raw_http(port, method, path, headers=None, body=b''):
    headers = dict(headers or {})
    headers.setdefault('Host', f'127.0.0.1:{port}')
    headers.setdefault('Connection', 'close')
    if body:
        headers.setdefault('Content-Length', str(len(body)))
    lines = [f'{method} {path} HTTP/1.1'] + [f'{k}: {v}' for k, v in headers.items()]
    payload = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii') + body
    reader, writer = await asyncio.open_connection('127.0.0.1', port)
    writer.write(payload)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()
    head_bytes, _, resp_body = raw.partition(b'\r\n\r\n')
    head_lines = head_bytes.decode('latin-1').split('\r\n')
    status = int(head_lines[0].split(' ')[1])
    resp_headers = {}
    cookies = []
    for line in head_lines[1:]:
        if ':' not in line:
            continue
        k, v = line.split(':', 1)
        kl = k.strip().lower()
        vv = v.strip()
        if kl == 'set-cookie':
            cookies.append(vv)
        resp_headers[kl] = vv
    return status, resp_headers, cookies, resp_body


class WebConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.connector = Connector(State(self.temp.name))
        self.port = await self.connector.start(0)
        self.connector.background.cancel()
        await asyncio.gather(self.connector.background, return_exceptions=True)

    async def asyncTearDown(self):
        await self.connector.close()
        self.temp.cleanup()

    async def _login(self):
        status, _, _, body = await raw_http(
            self.port,
            'POST',
            '/v1/web/ticket',
            headers={'Authorization': 'Bearer ' + self.connector.state.data['token']},
        )
        self.assertEqual(status, 200)
        ticket_data = json.loads(body)
        status, headers, cookies, _ = await raw_http(
            self.port,
            'GET',
            '/web/login?ticket=' + ticket_data['ticket'],
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get('location'), '/')
        self.assertTrue(cookies)
        cookie_header = cookies[0].split(';', 1)[0]
        self.assertIn('HttpOnly', cookies[0])
        self.assertIn('SameSite=Strict', cookies[0])

        status, _, _, html = await raw_http(self.port, 'GET', '/', headers={'Cookie': cookie_header})
        self.assertEqual(status, 200)
        match = re.search(rb'<meta name="rmlink-csrf" content="([0-9a-f]+)"', html)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode('ascii')
        return ticket_data['ticket'], cookie_header, csrf

    async def test_ticket_is_single_use_and_auth_boundaries_enforced(self):
        # Unauthenticated root must return 401 without leaking state
        status, _, _, body = await raw_http(self.port, 'GET', '/')
        self.assertEqual(status, 401)
        self.assertNotIn(self.connector.state.data['token'].encode(), body)

        ticket, cookie, csrf = await self._login()

        # Replaying consumed one-time ticket fails
        status, _, _, _ = await raw_http(self.port, 'GET', '/web/login?ticket=' + ticket)
        self.assertEqual(status, 401)

        # DNS rebinding Host rejected
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={'Host': f'evil.example:{self.port}', 'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 403)

        # Cross-origin rejected even with valid cookie + CSRF
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={'Origin': 'https://evil.example', 'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 403)

        # Cross-site Sec-Fetch-Site rejected
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={'Sec-Fetch-Site': 'cross-site', 'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 403)

        # Missing or wrong CSRF rejected
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={'Cookie': cookie},
        )
        self.assertEqual(status, 403)

        # Valid same-origin request succeeds and never leaks bearer token
        status, _, _, body = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={
                'Origin': f'http://127.0.0.1:{self.port}',
                'Sec-Fetch-Site': 'same-origin',
                'Cookie': cookie,
                'X-RMLink-CSRF': csrf,
            },
        )
        self.assertEqual(status, 200)
        self.assertNotIn(self.connector.state.data['token'].encode(), body)
        payload = json.loads(body)
        self.assertEqual(payload['api_port'], self.port)
        self.assertIn('openocd', payload)

        # Legacy /v1/* still rejects Origin even with Bearer token
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/v1/status',
            headers={
                'Origin': f'http://127.0.0.1:{self.port}',
                'Authorization': 'Bearer ' + self.connector.state.data['token'],
            },
        )
        self.assertEqual(status, 403)

        # Raw target sessions & shutdown are NOT exposed via /web/api/*
        for forbidden in ('/web/api/sessions', '/web/api/shutdown'):
            status, _, _, _ = await raw_http(
                self.port,
                'POST',
                forbidden,
                headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
                body=b'{}',
            )
            self.assertEqual(status, 400)

        # Static allowlist works and path traversal is denied
        for asset in ('styles.css', 'motion.js', 'app.js'):
            status, _, _, data = await raw_http(self.port, 'GET', f'/web/assets/{asset}')
            self.assertEqual(status, 200)
            self.assertGreater(len(data), 100)
        status, _, _, _ = await raw_http(self.port, 'GET', '/web/assets/../state.py')
        self.assertEqual(status, 404)

        # Logout invalidates session immediately
        status, _, _, _ = await raw_http(
            self.port,
            'POST',
            '/web/logout',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
            body=b'{}',
        )
        self.assertEqual(status, 200)
        status, _, _, _ = await raw_http(
            self.port,
            'GET',
            '/web/api/status',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 401)

    async def test_one_click_hotspot_handoff_never_leaks_passphrase(self):
        _, cookie, csrf = await self._login()
        device = Device(ID, 'rmlink-test.local', '192.168.137.10', 3241, '0.4.0')
        self.connector.devices[ID] = device
        self.connector.state.data['paired'][ID] = dict(device.as_dict())
        self.connector.board_links[ID] = {'profiles_supported': True, 'authentication': True}

        captured = {}

        async def fake_profiles(method, key, body):
            captured.update(method=method, key=key, body=dict(body))
            return {'saved': True, 'trial': False, 'message': '网络配置已保存'}

        secret_pw = 'MyTopSecretHotspotPass99!'
        with patch('rmlink_connector.web.read_hotspot_credentials', return_value=('DESKTOP-24G', secret_pw, '2.4 GHz')), patch.object(
            self.connector.lan, 'profiles', side_effect=fake_profiles
        ):
            status, _, _, body = await raw_http(
                self.port,
                'POST',
                f'/web/api/devices/{ID}/wifi/hotspot',
                headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
                body=b'{}',
            )
        self.assertEqual(status, 200)
        self.assertEqual(captured['body']['ssid'], 'DESKTOP-24G')
        self.assertEqual(captured['body']['password'], secret_pw)
        self.assertEqual(captured['body']['action'], 'configure')
        self.assertNotIn(secret_pw.encode(), body)
        resp = json.loads(body)
        self.assertEqual(resp['ssid'], 'DESKTOP-24G')
        self.assertEqual(resp['band'], '2.4 GHz')

    async def test_hotspot_5ghz_rejected_clearly(self):
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({'connected': True, 'band': 'FiveGigahertz', 'ssid': 'My5G', 'passphrase': 'password123'}),
        )
        with patch('rmlink_connector.hotspot.os.name', 'nt'), patch(
            'rmlink_connector.hotspot._run_encoded_powershell', return_value=fake_proc
        ):
            with self.assertRaisesRegex(ManagementError, '5 GHz'):
                read_hotspot_credentials()

    async def test_diagnostics_logs_metrics_and_restart_guard(self):
        _, cookie, csrf = await self._login()
        device = Device(ID, 'rmlink-test.local', '127.0.0.1', 3241, '0.4.0')
        self.connector.devices[ID] = device
        self.connector.state.data['paired'][ID] = dict(device.as_dict(), alias='测试板')
        transport = FakeTransport()
        transport.traffic = Traffic()
        broker = Broker(transport, ID)
        await broker.start()
        self.connector.brokers[ID] = broker

        # Metrics computes rates cleanly
        status, _, _, body = await raw_http(
            self.port, 'GET', f'/web/api/devices/{ID}/metrics',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 200)
        self.assertIn('rates', json.loads(body))

        # Diagnostics & logs work without exposing token
        status, _, _, body = await raw_http(
            self.port, 'GET', '/web/api/diagnostics',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 200)
        self.assertNotIn(self.connector.state.data['token'].encode(), body)

        status, _, _, body = await raw_http(
            self.port, 'GET', '/web/api/logs?lines=50',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
        )
        self.assertEqual(status, 200)
        self.assertIn('files', json.loads(body))

        # Restart refused while debug session is active
        lease = await self.connector.route('POST', '/v1/sessions', {'device_id': ID})
        status, _, _, _ = await raw_http(
            self.port, 'POST', '/web/api/service/restart',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
            body=b'{}',
        )
        self.assertEqual(status, 409)
        await self.connector.close_session(lease['session_id'])

        # Restart succeeds when idle
        spawned = MagicMock()
        self.connector.web._restart_spawner = spawned
        status, _, _, body = await raw_http(
            self.port, 'POST', '/web/api/service/restart',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
            body=b'{}',
        )
        self.assertEqual(status, 200)
        spawned.assert_called_once()
        self.assertTrue(json.loads(body)['restarting'])

    def test_disconnect_reason_text(self):
        self.assertIn('2.4 GHz', disconnect_reason_text(201))
        self.assertIn('密码', disconnect_reason_text(15))
        self.assertIn('999', disconnect_reason_text(999))

    def test_cli_web_command_no_open_and_stale_restart(self):
        ticket = {
            'ticket': 'aa' * 32,
            'expires_in': 60,
            'api_port': 3243,
            'base_url': 'http://127.0.0.1:3243/',
            'url': 'http://127.0.0.1:3243/web/login?ticket=' + 'aa' * 32,
        }
        out = io.StringIO()
        with patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ), patch(
            'rmlink_connector.controller.Controller.call', return_value=ticket
        ), patch('rmlink_connector.cli.webbrowser.open') as opener, contextlib.redirect_stdout(out):
            code = main(['web', '--no-open', '--json'])
        self.assertEqual(code, 0)
        opener.assert_not_called()
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed['url'], ticket['url'])
        self.assertFalse(parsed['opened'])

        # Stale service triggers automatic restart when idle
        out2 = io.StringIO()
        calls = [RMLinkError(400, {'error': 'Unsupported local API route'}), ticket]
        with patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ) as start_fn, patch(
            'rmlink_connector.local_service.LocalService.stop'
        ) as stop_fn, patch('rmlink_connector.controller.Controller.call', side_effect=calls), patch(
            'rmlink_connector.cli.webbrowser.open', return_value=True
        ) as opener, contextlib.redirect_stdout(out2):
            code = main(['web'])
        self.assertEqual(code, 0)
        stop_fn.assert_called_once()
        self.assertEqual(start_fn.call_count, 2)
        opener.assert_called_once_with(ticket['url'])
        # Human output when browser opened must not print the secret one-time ticket
        self.assertNotIn(ticket['ticket'], out2.getvalue())

    def test_version_is_0_5_0(self):
        self.assertEqual(rmlink_connector.__version__, '0.5.0')

    def test_console_entry_windowless_success_and_argv_passthrough(self):
        ticket = {
            'ticket': 'bb' * 32,
            'expires_in': 60,
            'api_port': 13243,
            'base_url': 'http://127.0.0.1:13243/',
            'url': 'http://127.0.0.1:13243/web/login?ticket=' + 'bb' * 32,
        }
        seen_init = {}
        orig_init = rmlink_connector.local_service.LocalService.__init__

        def spy_init(inst, directory=None, api_port=None):
            seen_init['directory'] = directory
            seen_init['api_port'] = api_port
            orig_init(inst, directory, api_port)

        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch.object(sys, 'stdin', None), patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ), patch('rmlink_connector.controller.Controller.call', return_value=ticket), patch(
            'rmlink_connector.cli.webbrowser.open', return_value=True
        ) as opener, patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console([])
            self.assertIsNone(sys.stdout)
            self.assertIsNone(sys.stderr)
            self.assertIsNone(sys.stdin)
        self.assertEqual(code, 0)
        opener.assert_called_once_with(ticket['url'])
        show_err.assert_not_called()

        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch.object(
            rmlink_connector.local_service.LocalService, '__init__', spy_init
        ), patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ), patch('rmlink_connector.controller.Controller.call', return_value=ticket), patch(
            'rmlink_connector.cli.webbrowser.open', return_value=True
        ) as opener, patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console(['--state-dir', self.temp.name, '--api-port', '13243'])
        self.assertEqual(code, 0)
        self.assertEqual(seen_init['directory'], self.temp.name)
        self.assertEqual(seen_init['api_port'], 13243)
        opener.assert_called_once_with(ticket['url'])
        show_err.assert_not_called()

    def test_console_entry_shows_chinese_error_dialog_on_failure(self):
        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch(
            'rmlink_connector.local_service.LocalService.start',
            side_effect=ClientError('服务启动失败，请运行 rmlink logs 查看原因'),
        ), patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console([])
        self.assertEqual(code, 1)
        show_err.assert_called_once()
        msg = show_err.call_args.args[0]
        self.assertIn('无法打开 RMLink Web 控制台', msg)
        self.assertIn('服务启动失败', msg)

        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ), patch(
            'rmlink_connector.controller.Controller.call',
            side_effect=RMLinkError(503, {'error': '后台服务暂不可用'}),
        ), patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console([])
        self.assertEqual(code, 1)
        show_err.assert_called_once()
        self.assertIn('后台服务暂不可用', show_err.call_args.args[0])

        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch(
            'rmlink_connector.local_service.LocalService.start',
            side_effect=RuntimeError('unexpected boom'),
        ), patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console([])
        self.assertEqual(code, 1)
        show_err.assert_called_once()
        self.assertIn('未预期错误', show_err.call_args.args[0])
        self.assertIn('unexpected boom', show_err.call_args.args[0])

        ticket = {
            'ticket': 'cc' * 32,
            'expires_in': 60,
            'api_port': 3243,
            'base_url': 'http://127.0.0.1:3243/',
            'url': 'http://127.0.0.1:3243/web/login?ticket=' + 'cc' * 32,
        }
        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None), patch(
            'rmlink_connector.local_service.LocalService.start',
            return_value={'version': rmlink_connector.__version__, 'devices': []},
        ), patch('rmlink_connector.controller.Controller.call', return_value=ticket), patch(
            'rmlink_connector.cli.webbrowser.open', return_value=False
        ), patch('console_entry.show_error') as show_err:
            code = console_entry.launch_console([])
        self.assertEqual(code, 1)
        show_err.assert_called_once()
        self.assertIn('默认浏览器', show_err.call_args.args[0])

    def test_spawn_restart_helper_resets_and_restores_dll_dir_when_frozen(self):
        fake_kernel = MagicMock()
        events = []
        fake_kernel.SetDllDirectoryW.side_effect = lambda value: events.append(('dll', value))

        def fake_popen(*args, **kwargs):
            events.append(('popen', args[0][0]))
            return MagicMock()

        with patch('rmlink_connector.web.os.name', 'nt'), patch.object(
            sys, 'frozen', True, create=True
        ), patch.object(
            sys, '_MEIPASS', r'C:\fake\rmlink\_internal', create=True
        ), patch('ctypes.WinDLL', return_value=fake_kernel) as windll, patch(
            'rmlink_connector.web.subprocess.Popen', side_effect=fake_popen
        ):
            self.connector.web._spawn_restart_helper()

        windll.assert_called_once_with('kernel32', use_last_error=True)
        self.assertEqual(
            events,
            [
                ('dll', None),
                ('popen', rmlink_connector.local_service.windows_powershell()),
                ('dll', r'C:\fake\rmlink\_internal'),
            ],
        )

    async def test_batch_unpair_removes_offline_skips_busy_and_returns_fresh_status(self):
        _, cookie, csrf = await self._login()
        off1 = '10bda30ec8e4'
        off2 = '10bda30ecf84'
        busy_id = 'b81f3fc30470'
        seen_id = 'cc68c7a5995c'
        unpaired_id = '84c7bb788408'

        for key, alias, ip in (
            (off1, '旧机1', '192.168.137.150'),
            (off2, '旧机2', '192.168.137.214'),
            (busy_id, '调试机', '192.168.137.103'),
            (seen_id, '局域网在线', '192.168.137.165'),
        ):
            dev = Device(key, f'rmlink-{key[-6:]}.local', ip, 3241, '0.4.0')
            self.connector.devices[key] = dev
            self.connector.state.data['paired'][key] = dict(dev.as_dict(), alias=alias)

        self.connector.connection_errors[off1] = 'wifi: TimeoutError'
        self.connector.state.data.setdefault('preferences', {})['default_device'] = off1
        self.connector.state.save()

        self.connector.lan.note(seen_id, 'mdns')
        unpaired_dev = Device(unpaired_id, 'rmlink-788408.local', '192.168.137.199', 3241, '0.4.0')
        self.connector.devices[unpaired_id] = unpaired_dev
        self.connector.lan.note(unpaired_id, 'mdns')

        transport = FakeTransport()
        transport.traffic = Traffic()
        broker = Broker(transport, busy_id)
        await broker.start()
        self.connector.brokers[busy_id] = broker
        lease = await self.connector.route('POST', '/v1/sessions', {'device_id': busy_id})

        # Empty list rejected
        status, _, _, _ = await raw_http(
            self.port, 'POST', '/web/api/devices/batch-unpair',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
            body=json.dumps({'device_ids': []}).encode('utf-8'),
        )
        self.assertEqual(status, 400)

        # Batch remove handles duplicates, offline ghost cleanup, active mdns, busy lock, and unpaired skip
        status, _, _, body = await raw_http(
            self.port, 'POST', '/web/api/devices/batch-unpair',
            headers={'Cookie': cookie, 'X-RMLink-CSRF': csrf},
            body=json.dumps({'device_ids': [off1, off2, off2, busy_id, seen_id, unpaired_id]}).encode('utf-8'),
        )
        self.assertEqual(status, 200)
        res = json.loads(body)
        self.assertEqual(res['removed'], [off1, off2, seen_id])
        failed_map = {item['device_id']: item['error'] for item in res['failed']}
        self.assertIn(busy_id, failed_map)
        self.assertIn(unpaired_id, failed_map)

        by_id = {d['device_id']: d for d in res['status']['devices']}
        self.assertNotIn(off1, by_id)
        self.assertNotIn(off2, by_id)
        self.assertIn(busy_id, by_id)
        self.assertTrue(by_id[busy_id]['paired'])
        self.assertIn(seen_id, by_id)
        self.assertFalse(by_id[seen_id]['paired'])
        self.assertIn(unpaired_id, by_id)
        self.assertNotIn('default_device', res['status']['preferences'])
        self.assertNotIn(off1, self.connector.connection_errors)

        await self.connector.close_session(lease['session_id'])


if __name__ == '__main__':
    unittest.main()
