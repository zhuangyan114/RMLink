import asyncio
import contextlib
import errno
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rmlink_connector.__main__ import serve
from rmlink_connector.client import ApiClient
from rmlink_connector.endpoint import DEFAULT_API_PORT, ENDPOINT_FILE, LockUnavailable, read_api_port
from rmlink_connector.local_service import LocalService
from rmlink_connector.service import Connector
from rmlink_connector.state import State


async def skip_probe_discovery(self):
    await asyncio.Future()


class ApiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_skips_excluded_and_occupied_ports_then_binds_an_ephemeral_port(self):
        ports = []
        start_server = asyncio.start_server

        async def bind(callback, host, port, **options):
            self.assertEqual(host, '127.0.0.1')
            ports.append(port)
            if port == 3243:
                raise PermissionError(10013, 'Windows excluded port')
            if port:
                raise OSError(errno.EADDRINUSE, 'Port occupied')
            return await start_server(callback, host, port, **options)

        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            try:
                with patch.object(asyncio, 'start_server', side_effect=bind), \
                        patch.object(Connector, 'upkeep', skip_probe_discovery), self.assertLogs(level='WARNING'):
                    port = await connector.start()
                self.assertGreater(port, 0)
                self.assertEqual(connector.snapshot()['api_port'], port)
                self.assertEqual(ports, [3243, 13243, 23243, 33243, 43243, 0])
            finally:
                await connector.close()

    async def test_explicit_port_and_unexpected_bind_errors_do_not_fall_back(self):
        with tempfile.TemporaryDirectory() as directory:
            connector = Connector(State(directory))
            for port, error in ((13243, errno.EADDRINUSE), (None, errno.EINVAL)):
                with self.subTest(port=port), patch.object(asyncio, 'start_server', side_effect=OSError(error, 'bind')) as bind:
                    with self.assertRaises(OSError) as caught:
                        await connector.start(port)
                    self.assertEqual(caught.exception.errno, error)
                    bind.assert_awaited_once()

    async def test_cli_and_sdk_follow_published_port_and_a_duplicate_service_cannot_replace_it(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Connector, 'upkeep', skip_probe_discovery), \
                contextlib.redirect_stdout(io.StringIO()):
            endpoint = Path(directory) / ENDPOINT_FILE
            args = SimpleNamespace(state_dir=directory, api_port=0)
            service = asyncio.create_task(serve(args))
            try:
                async with asyncio.timeout(3):
                    while not endpoint.exists():
                        await asyncio.sleep(.01)
                port = read_api_port(directory)
                runtime = LocalService(directory)
                status = await asyncio.to_thread(runtime.status)
                self.assertEqual(status['api_port'], port)
                with self.assertRaises(LockUnavailable):
                    await serve(args)
                client = ApiClient(directory)
                self.assertEqual(client.port, port)
                self.assertEqual(ApiClient(directory, 13374).port, 13374)
                await asyncio.to_thread(client.request, 'POST', '/v1/shutdown')
                await asyncio.wait_for(service, 3)
                self.assertFalse(endpoint.exists())
                self.assertEqual(read_api_port(directory), DEFAULT_API_PORT)
            finally:
                if not service.done():
                    service.cancel()
                    await asyncio.gather(service, return_exceptions=True)
