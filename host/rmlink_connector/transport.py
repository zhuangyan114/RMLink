"""Bounded CMSIS-DAP TCP transport. No write replay after uncertain failures."""
import asyncio
import struct
import time
from . import secure
from rmlink_protocol import packet_size_from_info
from .tcp_options import configure_probe_tcp
from .telemetry import Traffic

TCP_IO_TIMEOUT = 6


class TcpTransport:
    def __init__(self, host, port=3241):
        self.host, self.port = host, port
        self.reader = self.writer = None
        self.write_lock = asyncio.Lock()
        self.packet_size = 64
        self.traffic = Traffic()
        self.auth = None
        self.displaced = False
        self.ended = None
        self.pending_header = None

    async def connect(self):
        if self.auth:
            self.reader, self.writer = await secure.connect(self.host, self.port, *self.auth)
        else:
            self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 3)
        configure_probe_tcp(self.writer.get_extra_info('socket'))
        self.packet_size = packet_size_from_info((await self.exchange_many([b'\x00\xff']))[0])

    async def send(self, packets):
        if not 1 <= len(packets) <= 8 or any(not 1 <= len(p) <= self.packet_size for p in packets):
            raise ValueError('TCP DAP batch exceeds negotiated capacity')
        frames = b''.join(struct.pack('<4sHBB', b'DAP\0', len(p), 1, 0) + p for p in packets)
        async with self.write_lock:
            self.writer.write(frames)
            self.traffic.tx_bytes += len(frames)
            # Allow brief STA reassociation plus TCP retransmission on the same socket.
            await asyncio.wait_for(self.writer.drain(), TCP_IO_TIMEOUT)

    async def _next_header(self):
        try:
            header = await self.reader.readexactly(8)
        except (OSError, asyncio.IncompleteReadError):
            self.ended = '无线连接已断开'
            return b''
        if header[:4] in (b'TAKE', b'LOST'):
            self.displaced = True
            self.ended = '已由其他电脑接管' if header[:4]==b'TAKE' else '已撤销电脑授权'
        return header

    async def receive(self):
        task, self.pending_header = self.pending_header, None
        header = await asyncio.wait_for(task or self.reader.readexactly(8), TCP_IO_TIMEOUT)
        if not header: raise ConnectionError(self.ended or '设备断开')
        self.traffic.rx_bytes += len(header)
        magic, size, kind, reserved = struct.unpack('<4sHBB', header)
        if self.auth and magic in (b'TAKE', b'LOST'):
            self.displaced = True
            raise ConnectionError('已由其他电脑接管' if magic == b'TAKE' else '已撤销电脑授权')
        if magic != b'DAP\0' or kind != 2 or reserved or not 1 <= size <= self.packet_size:
            raise ConnectionError('Invalid TCP DAP response; transport completion is unknown')
        data = await asyncio.wait_for(self.reader.readexactly(size), TCP_IO_TIMEOUT)
        self.traffic.rx_bytes += len(data)
        return data

    async def exchange_many(self, packets):
        started = time.monotonic()
        await self.send(packets)
        replies = [await self.receive() for _ in packets]
        if self.auth:
            # Read idle notifications before the next health write encounters EOF.
            self.pending_header = asyncio.create_task(self._next_header())
        self.traffic.last_batch_ms = (time.monotonic() - started) * 1000
        return replies

    async def abort(self): await self.send([b'\x07'])

    async def close(self):
        if self.pending_header:
            self.pending_header.cancel()
            await asyncio.gather(self.pending_header, return_exceptions=True)
            self.pending_header = None
        if self.writer:
            await secure.close(self.writer)
        self.reader = self.writer = None
