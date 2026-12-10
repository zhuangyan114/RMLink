"""Regression tests for client responsiveness, concurrency isolation, keep-alive and discovery resilience."""
import asyncio
from collections import deque
import contextlib
import io
import os
from pathlib import Path
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from rmlink_connector.broker import Broker
from rmlink_connector.client import ApiClient
from rmlink_connector.console import Terminal
from rmlink_connector.controller import SignalReader
from rmlink_connector.discovery import Device, discover
from rmlink_connector.local_service import LocalService, _rotate_log
from rmlink_connector.service import Connector
from rmlink_connector.state import State
from rmlink_connector.subscriptions import Subscriptions
from rmlink_connector.tui import shell, view

ID_A = '50787d15a924'
ID_B = 'b81f3fc30470'


class FastProbe:
    packet_size = 64
    native_usb = True

    def __init__(self, device_id, *args):
        self.device_id = device_id
        self.closed = False
        self.requests = []

    async def connect(self):
        pass

    async def close(self):
        self.closed = True

    async def exchange_many(self, packets):
        self.requests.extend(packets)
        info = b'\x80\x00\x00\x01\x00\x03\x07' + bytes(8) + b'\x40\x00'
        link = b'\x80\x12\x00\x01\x01\x01\x01\x01\x01\x00\x00\x03'
        out = []
        for p in packets:
            if p[:2] == b'\x80\x09':
                out.append(b'\x80\x09\x00' + bytes.fromhex(self.device_id))
            elif p == b'\x80\x00':
                out.append(info)
            elif p == b'\x80\x12':
                out.append(link)
            else:
                out.append(b'\x03\x00')
        return out


class ConcurrencyAndResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_failure_does_not_block_paired_usb_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            device = Device(ID_A, 'rmlink-a.local', '0.0.0.0', 3241, '0.3.7')
            connector.state.data['paired'][ID_A] = dict(device.as_dict(), transport='usb', auto_connect=True)
            try:
                async def failing_discover(**kwargs):
                    raise socket.gaierror('DNS unavailable')

                with patch('rmlink_connector.service.discover', failing_discover), patch(
                        'rmlink_connector.service.UsbTransport', lambda serial: FastProbe(ID_A, serial)):
                    await connector.refresh()
                self.assertIn('gaierror', connector.scan_error)
                self.assertIn(ID_A, connector.brokers)
                self.assertFalse(connector.brokers[ID_A].failed)
            finally:
                await connector.close()

    async def test_slow_device_does_not_block_other_device_management_or_parallel_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            dev_a = Device(ID_A, 'rmlink-a.local', '192.168.137.10', 3241, '0.3.7')
            dev_b = Device(ID_B, 'rmlink-b.local', '192.168.137.20', 3241, '0.3.7')
            connector.devices[ID_A] = dev_a
            connector.devices[ID_B] = dev_b
            connector.state.data['paired'][ID_A] = dict(dev_a.as_dict(), transport='wifi', auto_connect=True)
            connector.state.data['paired'][ID_B] = dict(dev_b.as_dict(), transport='usb', auto_connect=True)

            entered_a = asyncio.Event()
            release_a = asyncio.Event()

            class StalledTcp(FastProbe):
                native_usb = False

                async def connect(self):
                    entered_a.set()
                    await release_a.wait()
                    raise TimeoutError('offline probe')

            async def empty_discover(**kwargs):
                return {}

            try:
                with patch('rmlink_connector.service.discover', empty_discover), patch(
                        'rmlink_connector.service.TcpTransport', lambda host, port: StalledTcp(ID_A)), patch(
                        'rmlink_connector.service.UsbTransport', lambda serial: FastProbe(ID_B, serial)):
                    refresh_task = asyncio.create_task(connector.refresh())
                    await asyncio.wait_for(entered_a.wait(), 1.0)
                    # Device B must connect and respond to disconnect even while device A is hung in TCP connect.
                    deadline = time.monotonic() + 1.0
                    while ID_B not in connector.brokers and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    self.assertIn(ID_B, connector.brokers)
                    result = await asyncio.wait_for(
                        connector.route('POST', '/v1/disconnect', {'device_id': ID_B}), 1.0
                    )
                    self.assertFalse(result['connected'])
                    release_a.set()
                    await asyncio.wait_for(refresh_task, 1.0)
            finally:
                release_a.set()
                await connector.close()

    async def test_offline_device_uses_exponential_backoff_until_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            dev_a = Device(ID_A, 'rmlink-a.local', '192.168.137.99', 3241, '0.3.7')
            connector.state.data['paired'][ID_A] = dict(dev_a.as_dict(), transport='wifi', auto_connect=True)
            attempts = 0

            class FailingTcp(FastProbe):
                native_usb = False

                async def connect(self):
                    nonlocal attempts
                    attempts += 1
                    raise TimeoutError('unreachable')

            async def empty_discover(**kwargs):
                return {}

            try:
                with patch('rmlink_connector.service.discover', empty_discover), patch(
                        'rmlink_connector.service.TcpTransport', lambda host, port: FailingTcp(ID_A)):
                    await connector.refresh(respect_backoff=True)
                    self.assertEqual(attempts, 1)
                    # Immediate second upkeep refresh is skipped by backoff.
                    await connector.refresh(respect_backoff=True)
                    self.assertEqual(attempts, 1)
                    # Explicit reset (e.g. connect or discovery) retries immediately.
                    connector.reset_backoff(ID_A)
                    await connector.refresh(respect_backoff=True)
                    self.assertEqual(attempts, 2)
            finally:
                await connector.close()

    async def test_local_http_reuses_keep_alive_socket_and_shuts_down_promptly(self):
        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            port = await connector.start(0)
            connector.background.cancel()
            await asyncio.gather(connector.background, return_exceptions=True)
            try:
                runtime = LocalService(directory, port)
                first = await asyncio.to_thread(runtime.status)
                self.assertEqual(first['api_port'], port)
                sock_fd = runtime.client()._conn.sock.fileno()
                second = await asyncio.to_thread(runtime.status)
                self.assertEqual(second['api_port'], port)
                self.assertEqual(runtime.client()._conn.sock.fileno(), sock_fd)
                # Shutdown must not hang waiting for the idle keep-alive socket.
                await asyncio.to_thread(runtime.request, 'POST', '/v1/shutdown')
                await asyncio.wait_for(connector.close(), 1.5)
                runtime.close()
            finally:
                if not connector.stopping.is_set():
                    await connector.close()

    async def test_subscriptions_indexed_read_matches_eviction_and_limits(self):
        subs = Subscriptions(SimpleNamespace())
        subs.records = deque([(seq, f'frame-{seq}'.encode()) for seq in range(100, 120)], maxlen=20)
        subs.next_sequence = 120
        subs.host_dropped = 100

        full = await subs.read(after=-1, limit=5, wait_ms=0)
        self.assertEqual([seq for seq, _ in full['records']], [100, 101, 102, 103, 104])
        self.assertEqual(full['cursor'], 104)
        self.assertEqual(full['consumer_gap'], 0)

        mid = await subs.read(after=115, limit=10, wait_ms=0)
        self.assertEqual([seq for seq, _ in mid['records']], [116, 117, 118, 119])
        self.assertEqual(mid['cursor'], 119)
        self.assertEqual(mid['consumer_gap'], 0)

        evicted = await subs.read(after=50, limit=3, wait_ms=0)
        self.assertEqual([seq for seq, _ in evicted['records']], [100, 101, 102])
        self.assertEqual(evicted['consumer_gap'], 49)

        caught_up = await subs.read(after=119, limit=10, wait_ms=0)
        self.assertEqual(caught_up['records'], [])
        self.assertEqual(caught_up['cursor'], 119)

    async def test_discover_tolerates_hostname_resolution_error(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, 'getaddrinfo', side_effect=socket.gaierror('no host')):
            self.assertEqual(await discover(seconds=0), {})


class ClientResponsivenessTests(unittest.TestCase):
    def test_state_save_retries_windows_permission_error_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            real_replace = os.replace
            calls = {'count': 0}

            def flaky_replace(src, dst):
                calls['count'] += 1
                if calls['count'] < 3:
                    raise PermissionError(13, 'in use')
                return real_replace(src, dst)

            with patch('rmlink_connector.state.os.name', 'nt'), patch(
                    'rmlink_connector.state.os.replace', side_effect=flaky_replace), patch(
                    'rmlink_connector.state.time.sleep'):
                state.data['preferences'] = {'default_device': ID_A}
                state.save()
            self.assertEqual(calls['count'], 3)
            self.assertEqual(State(directory, create=False).data['preferences']['default_device'], ID_A)
            self.assertEqual(list(Path(directory).glob('*.tmp')), [])

    def test_signal_reader_skips_polling_while_debug_session_owns_device(self):
        controller = MagicMock()
        signal = SignalReader(controller)
        busy_wifi = dict(device_id=ID_A, connected=True, transport='wifi', owner='api-session-1')
        with patch('rmlink_connector.controller.threading.Thread') as thread_cls:
            self.assertIsNone(signal.sample(busy_wifi))
        thread_cls.assert_not_called()

    def test_shell_navigation_does_not_refetch_status_or_metrics_per_keypress(self):
        device = dict(device_id=ID_A, connected=True, transport='usb')
        controller = MagicMock()
        controller.runtime.status.return_value = dict(version='0.3.7', devices=[device])
        controller.default_device.return_value = ID_A
        controller.try_select.return_value = (device, [device], 'ok')
        controller.metrics.return_value = dict(rates=dict(rx_bps=0, tx_bps=0))

        terminal = MagicMock()
        terminal.vt = True
        terminal.size.return_value = os.terminal_size((88, 28))
        terminal.screen.return_value = contextlib.nullcontext()
        # Move cursor 4 times without any idle tick -> must only fetch once on startup!
        terminal.key.side_effect = ['down', 'down', 'right', 'left', 'q']
        with patch('rmlink_connector.tui.dashboard', return_value=[]):
            self.assertEqual(shell(controller, terminal), 0)
        self.assertEqual(controller.runtime.status.call_count, 1)
        self.assertEqual(controller.metrics.call_count, 1)

    def test_static_menu_and_view_do_not_redraw_on_idle_timeout(self):
        terminal = Terminal(no_color=True, stream=io.StringIO())
        terminal.size = lambda: os.terminal_size((80, 24))
        with patch.object(terminal, 'draw', wraps=terminal.draw) as draw, patch.object(
                terminal, 'key', side_effect=['', '', '', 'q']):
            self.assertIsNone(terminal.menu('测试菜单', [('1', '项一')]))
        self.assertEqual(draw.call_count, 1)

        with patch.object(terminal, 'draw', wraps=terminal.draw) as draw, patch.object(
                terminal, 'key', side_effect=['', '', '', 'q']):
            self.assertIsNone(view(terminal, '测试详情', {'状态': '正常'}))
        self.assertEqual(draw.call_count, 1)

    def test_log_rotation_moves_oversized_log_to_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'service.log'
            log.write_bytes(b'x' * 2048)
            _rotate_log(log, max_bytes=1024)
            self.assertFalse(log.exists())
            self.assertTrue((Path(directory) / 'service.log.1').is_file())


if __name__ == '__main__':
    unittest.main()
