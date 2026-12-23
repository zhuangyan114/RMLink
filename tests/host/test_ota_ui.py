"""CLI OTA confirmation, cancellation, migration profile, and transfer safety tests."""
import base64
import contextlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ota_fixture import application_image
from rmlink_connector.cli import upgrade_firmware
from rmlink_connector.firmware import inspect_image


class OtaCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'rmlink-0.3.1.bin'
        self.data = application_image(payload=b'experience' * 1000)
        self.path.write_bytes(self.data)
        self.image = inspect_image(self.path)
        self.calls, self.uploaded = [], bytearray()
        self.finished, self.boot_polls, self.fail_write = False, 0, False
        self.controller = SimpleNamespace(args=SimpleNamespace(json=False), call=self.call,
                                          select=lambda: dict(device_id='probe'))

    def call(self, method, path, body=None):
        self.calls.append((method, body))
        if method == 'GET':
            if self.finished:
                self.boot_polls += 1
            return dict(supported=True, version='0.3.0' if not self.finished else '0.3.1',
                        profile=self.image['profile'], max_bytes=3 * 1024 * 1024,
                        elf_sha256=self.image['elf_sha256'] if self.finished else '0' * 64,
                        boot_state=2 if self.boot_polls >= 2 else 1)
        action = body['action']
        if action == 'begin':
            return dict(upload_id='upload')
        if action == 'write':
            if self.fail_write:
                raise ConnectionError('transport lost')
            self.assertEqual(body['offset'], len(self.uploaded))
            self.uploaded.extend(base64.b64decode(body['data']))
            return dict(received=len(self.uploaded))
        if action == 'finish':
            self.finished = True
            return dict(state='rebooting')
        return dict(state='aborted')

    def test_interactive_confirm_installs_and_waits_for_boot_confirmed(self):
        err = io.StringIO()
        with patch('rmlink_connector.cli._is_interactive_cli', return_value=True), patch(
                'builtins.input', return_value='y'), patch('rmlink_connector.cli.time.sleep'), contextlib.redirect_stderr(err):
            result = upgrade_firmware(self.controller, file=self.path)
        text = err.getvalue()
        self.assertIn('0.3.0 → 0.3.1', text)
        self.assertIn('正在上传固件', text)
        self.assertIn('正在校验固件', text)
        self.assertEqual(bytes(self.uploaded), self.data)
        self.assertEqual(result['state'], 'boot_confirmed')
        self.assertEqual(self.boot_polls, 2)  # Matching ELF without VALID must keep waiting.

    def test_decline_or_eof_cancels_without_starting_upload(self):
        for effect in (['n'], [''], [EOFError()]):
            with self.subTest(effect=effect):
                self.calls.clear()
                with patch('rmlink_connector.cli._is_interactive_cli', return_value=True), patch(
                        'builtins.input', side_effect=effect), contextlib.redirect_stderr(io.StringIO()):
                    result = upgrade_firmware(self.controller, file=self.path)
                self.assertEqual(result['state'], 'cancelled')
                self.assertTrue(all(method == 'GET' for method, _ in self.calls))

    def test_local_image_accepts_only_the_announced_migration_profile(self):
        original_call = self.controller.call

        def migrating(method, path, body=None):
            result = original_call(method, path, body)
            if method == 'GET':
                result['profile'] = '0123456789abcdef'
                result['migration_profile'] = self.image['profile']
            return result

        self.controller.call = migrating
        result = upgrade_firmware(self.controller, file=self.path, yes=True, wait=False)
        self.assertEqual(result['state'], 'rebooting')
        self.assertEqual(bytes(self.uploaded), self.data)

    def test_transfer_error_aborts_once_and_never_finishes(self):
        self.fail_write = True
        with patch('rmlink_connector.cli._is_interactive_cli', return_value=True), patch(
                'builtins.input', return_value='y'), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ConnectionError, 'transport lost'):
                upgrade_firmware(self.controller, file=self.path)
        actions = [body['action'] for method, body in self.calls if method == 'POST']
        self.assertEqual(actions, ['begin', 'write', 'abort'])

    def test_json_update_does_not_emit_interactive_progress(self):
        self.controller.args.json = True

        def api(method, path, body=None):
            if method == 'GET':
                return dict(supported=True, version='0.3.0', profile=self.image['profile'],
                            max_bytes=3 * 1024 * 1024, elf_sha256='0' * 64)
            if body['action'] == 'begin':
                return dict(upload_id='upload')
            if body['action'] == 'write':
                return dict(received=body['offset'] + len(base64.b64decode(body['data'])))
            return dict(state='rebooting')

        self.controller.call = api
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = upgrade_firmware(self.controller, file=self.path, yes=True, wait=False)
        self.assertEqual(result['state'], 'rebooting')
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue(), '')
