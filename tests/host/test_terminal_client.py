import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from ota_fixture import application_image

from rmlink_connector.cli import main, parser, Controller, SignalReader
from rmlink_connector.formatters import safe_text
from rmlink_connector.local_service import ClientError, LocalService, inspect_firmware


class TerminalClientTests(unittest.TestCase):
    def test_busy_wifi_uses_only_the_current_stream_and_invalidates_idle_read(self):
        controller = MagicMock()
        reader = SignalReader(controller)
        wifi = dict(device_id='a', connected=True, transport='wifi', owner='session')
        metrics = dict(device_id='a', connected=True, rssi_dbm=-59)
        reader.device_id = 'a'
        reader.value, reader.observed = -90, time.monotonic()
        with patch('rmlink_connector.controller.threading.Thread') as thread:
            self.assertEqual(reader.sample(wifi, metrics), -59)
            self.assertIsNone(reader.value)
            self.assertEqual(reader.generation, 1)
            self.assertIsNone(reader.sample(wifi, {}))
            for invalid in (True, 0, 1, -128, None, '-40'):
                self.assertIsNone(reader.sample(wifi, dict(metrics, rssi_dbm=invalid)))
            self.assertIsNone(reader.sample(wifi, dict(metrics, device_id='b')))
            self.assertIsNone(reader.sample(wifi, dict(metrics, connected=False)))
            self.assertIsNone(reader.sample(dict(wifi, transport='usb'), metrics))
            self.assertIsNone(reader.sample(dict(wifi, connected=False), metrics))
            thread.assert_not_called()
            controller.call.assert_not_called()
            self.assertIsNone(reader.sample(dict(wifi, owner=None), metrics))
            thread.return_value.start.assert_called_once()

    def test_signal_reader_refreshes_without_blocking_and_clears_old_devices(self):
        started, release = threading.Event(), threading.Event()
        controller = MagicMock()

        def read(*args):
            started.set()
            release.wait(2)
            return dict(connected=True, rssi_dbm=-65)

        controller.call.side_effect = read
        signal = SignalReader(controller)
        wifi = dict(device_id='a', connected=True, transport='wifi')
        self.assertIsNone(signal.sample(wifi))
        self.assertTrue(started.wait(1))
        self.assertIsNone(signal.sample(wifi))  # A slow query does not block rendering.
        signal.sample(dict(device_id='a', connected=False, transport='wifi'))
        release.set()
        deadline = time.monotonic() + 2
        while signal.pending and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIsNone(signal.value)  # The late reply belongs to the old connection.
        self.assertIsNone(signal.sample(dict(device_id='b', connected=True, transport='usb')))
        controller.call.assert_called_once_with('GET', '/v1/devices/a/wifi')

    def test_signal_reader_uses_fresh_valid_readings_only(self):
        controller = MagicMock()
        signal = SignalReader(controller)
        signal.device_id = 'a'
        signal.generation = 1
        wifi = dict(device_id='a', connected=True, transport='wifi')
        for reading, expected in ((-65, -65), (0, None), (None, None)):
            controller.call.return_value = dict(connected=True, rssi_dbm=reading)
            signal._read('a', 1)
            with patch('rmlink_connector.controller.threading.Thread'):
                self.assertEqual(signal.sample(wifi), expected)
            signal.pending = False
        signal.value, signal.observed = -65, time.monotonic() - 4
        with patch('rmlink_connector.controller.threading.Thread'):
            self.assertIsNone(signal.sample(wifi))

    def test_removed_commands_including_tui_are_rejected_before_starting_the_service(self):
        for command in (['mount'], ['unmount'], ['driver', 'status'], ['--usbip-port', '3240', 'status'],
                        ['tui'], ['--preview']):
            with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()), patch(
                    'rmlink_connector.local_service.LocalService.start') as start:
                with self.assertRaises(SystemExit) as error:
                    main(command)
                self.assertEqual(error.exception.code, 2)
                start.assert_not_called()

    def test_nested_commands_require_explicit_subcommand_before_starting_service(self):
        for command in (['wifi'], ['firmware'], ['service'], ['config']):
            with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()), patch(
                    'rmlink_connector.local_service.LocalService.start') as start:
                with self.assertRaises(SystemExit) as error:
                    main(command)
                self.assertEqual(error.exception.code, 2)
                start.assert_not_called()

    def test_conflicting_device_arguments_are_rejected_without_starting_service(self):
        cases = (
            ['--device', 'aaaa', 'connect', 'bbbb', '--json'],
            ['--json'],
            ['config', 'default', '--json'],
            ['firmware', 'update', '--prerelease', '--json'],
        )
        for command in cases:
            with self.subTest(command=command), patch('rmlink_connector.local_service.LocalService.start') as start:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(main(command), 2)
                start.assert_not_called()
                self.assertEqual(json.loads(out.getvalue())['exit_code'], 2)

    def test_config_commands_support_show_default_and_repo(self):
        out = io.StringIO()
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(
                Controller, 'call', return_value=dict(default_device='50787d15a924')) as call, contextlib.redirect_stdout(out):
            self.assertEqual(main(['config', 'show', '--json']), 0)
        call.assert_called_once_with('GET', '/v1/preferences')

        out = io.StringIO()
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(
                Controller, 'call', return_value=dict(default_device='50787d15a924')) as call, contextlib.redirect_stdout(out):
            self.assertEqual(main(['config', 'default', '--device', '50787D15A924', '--json']), 0)
        call.assert_called_once_with('POST', '/v1/preferences', dict(default_device='50787d15a924'))

        out = io.StringIO()
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(
                Controller, 'call', return_value=dict(firmware_repository='owner/repo')) as call, contextlib.redirect_stdout(out):
            self.assertEqual(main(['config', 'repo', 'owner/repo', '--json']), 0)
        call.assert_called_once_with('POST', '/v1/preferences', dict(firmware_repository='owner/repo'))

    def test_log_location_is_shared_when_a_packaged_host_redirects_localappdata(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, USERPROFILE=directory, LOCALAPPDATA=str(Path(directory) / 'package cache')):
                packaged = LocalService()
            with patch.dict(os.environ, USERPROFILE=directory, LOCALAPPDATA=str(Path(directory) / 'ordinary appdata')):
                ordinary = LocalService()
            self.assertEqual(packaged.logs, ordinary.logs)
            self.assertEqual(packaged.logs, Path(directory) / '.rmlink' / 'logs')

    def test_script_options_work_at_each_command_level(self):
        for args in [['--json', '--device', 'abc', 'wifi', 'status'],
                     ['wifi', '--json', '--device', 'abc', 'status'],
                     ['wifi', 'status', '--json', '--device', 'abc']]:
            parsed = parser().parse_args(args)
            self.assertTrue(parsed.json)
            self.assertEqual(parsed.device, 'abc')

    def test_device_option_is_omitted_from_non_device_subcommands(self):
        for args in (['logs', '--device', 'abc'], ['service', 'status', '--device', 'abc'],
                     ['wifi', 'hotspot', '--device', 'abc']):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    parser().parse_args(args)
                self.assertEqual(error.exception.code, 2)

    def test_offline_firmware_check_never_initializes_service_or_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.bin'
            data = bytearray(application_image())
            path.write_bytes(data)
            out = io.StringIO()
            with patch('rmlink_connector.local_service.LocalService.start', side_effect=AssertionError('Started service')), contextlib.redirect_stdout(out):
                code = main(['firmware', 'inspect', str(path), '--json'])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())['bytes'], len(data))
            data[12] = 0
            path.write_bytes(data)
            with self.assertRaises(ClientError):
                inspect_firmware(path)

    def test_firmware_update_requires_an_explicit_source_before_accessing_device(self):
        out = io.StringIO()
        device = dict(device_id='50787d15a924')
        with patch('rmlink_connector.local_service.LocalService.start') as start, patch.object(
                Controller, 'select', return_value=device), patch.object(
                Controller, 'call', return_value=dict(supported=False, message='升级接口已预留')) as call, contextlib.redirect_stdout(out):
            self.assertEqual(main(['firmware', 'update', '--json']), 2)
        start.assert_not_called()
        call.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())['exit_code'], 2)

    def test_safe_text_removes_remote_control_characters(self):
        self.assertEqual(safe_text('工作台\x1b[2J'), '工作台[2J')
        self.assertNotIn('\x1b', safe_text('工作台\x1b[2J'))

    def test_controller_caches_default_device_until_updated(self):
        args = SimpleNamespace(state_dir=None, api_port=3243, device=None)
        controller = Controller(args)
        with patch.object(controller, 'call', return_value=dict(default_device='aaaa')) as call:
            self.assertEqual(controller.default_device(), 'aaaa')
            self.assertEqual(controller.default_device(), 'aaaa')
            call.assert_called_once_with('GET', '/v1/preferences')
            call.return_value = dict(default_device='bbbb')
            controller.set_default('bbbb')
            self.assertEqual(controller.default_device(), 'bbbb')
            self.assertEqual(call.call_count, 2)

    def test_noninteractive_wifi_requires_explicit_password_input(self):
        out = io.StringIO()
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(Controller, 'scan'), patch.object(
                Controller, 'select', return_value=dict(device_id='50787d15a924')), patch('sys.stdin', io.StringIO()), contextlib.redirect_stdout(out):
            self.assertEqual(main(['wifi', 'configure', '--ssid', '网络', '--json']), 2)
        self.assertIn('--password-stdin', json.loads(out.getvalue())['error'])

    def test_diagnostic_export_refuses_to_overwrite_existing_evidence(self):
        from rmlink_connector.cli import export_report
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            path.write_text('keep')
            with self.assertRaises(FileExistsError):
                export_report(dict(client_version='x'), path)
            self.assertEqual(path.read_text(), 'keep')

    def test_password_stdin_is_utf8_even_under_a_legacy_windows_text_codepage(self):
        secret = '测试用密码123'
        stdin = io.TextIOWrapper(io.BytesIO((secret + '\n').encode('utf-8')), encoding='gbk')
        out = io.StringIO()
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(Controller, 'scan'), patch.object(
                Controller, 'select', return_value=dict(device_id='50787d15a924')), patch.object(
                Controller, 'call', return_value=dict(saved=True)) as call, patch('sys.stdin', stdin), contextlib.redirect_stdout(out):
            self.assertEqual(main(['wifi', 'configure', '--ssid', '测试网络', '--password-stdin', '--json']), 0)
        self.assertEqual(call.call_args.args[2]['password'], secret)
        self.assertNotIn(secret, out.getvalue())

    def test_connect_with_transport_calls_transport_route_once(self):
        out = io.StringIO()
        device = dict(device_id='50787d15a924')
        with patch('rmlink_connector.local_service.LocalService.start'), patch.object(
                Controller, 'select', return_value=device), patch.object(
                Controller, 'call', return_value=dict(device_id='50787d15a924', transport='usb', connected=True)) as call, contextlib.redirect_stdout(out):
            self.assertEqual(main(['connect', '--transport', 'auto', '--json']), 0)
        call.assert_called_once_with('POST', '/v1/transport', dict(device_id='50787d15a924', transport='auto', connect=True))

    def test_wifi_on_and_off_commands(self):
        device = dict(device_id='50787d15a924')
        for action, enabled in (('on', True), ('off', False)):
            with self.subTest(action=action):
                out = io.StringIO()
                with patch('rmlink_connector.local_service.LocalService.start'), patch.object(Controller, 'scan'), patch.object(
                        Controller, 'select', return_value=device), patch.object(
                        Controller, 'call', return_value=dict(wifi_enabled=enabled)) as call, contextlib.redirect_stdout(out):
                    self.assertEqual(main(['wifi', action, '--json']), 0)
                call.assert_called_once_with('POST', '/v1/devices/50787d15a924/wifi', dict(enabled=enabled))
