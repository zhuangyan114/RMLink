"""Bounded mDNS/DNS-SD discovery, then verify the probe's full hardware MAC.

Discovery is not device authentication. This prototype pairs probes explicitly
on the user's trusted hotspot and pins their identity. It sends no Wi-Fi secrets.
"""
import asyncio
import ctypes
from dataclasses import dataclass, asdict
import os
import socket
import struct

from .transport import TcpTransport

SERVICE = '_rmlink._tcp.local'


def dns_name(packet, offset):
    labels, visited = [], set()
    end = None
    for _ in range(64):
        if offset >= len(packet) or offset in visited: raise ValueError('Invalid DNS name')
        visited.add(offset)
        size = packet[offset]; offset += 1
        if size & 0xc0 == 0xc0:
            if offset >= len(packet): raise ValueError('Truncated DNS pointer')
            if end is None: end = offset + 1
            offset = ((size & 0x3f) << 8) | packet[offset]
            continue
        if size & 0xc0 or size > 63: raise ValueError('Invalid DNS label')
        if size == 0: return '.'.join(labels).lower(), end or offset
        if offset + size > len(packet): raise ValueError('Truncated DNS label')
        labels.append(packet[offset:offset + size].decode('utf-8'))
        offset += size
    raise ValueError('Too many DNS labels/pointers')


def parse_dns(packet):
    if not 12 <= len(packet) <= 9000: raise ValueError('DNS packet bounds')
    _, flags, qd, an, ns, ar = struct.unpack_from('>6H', packet)
    if not flags & 0x8000 or qd + an + ns + ar > 128: raise ValueError('DNS response/count')
    offset, records = 12, []
    for _ in range(qd):
        _, offset = dns_name(packet, offset); offset += 4
        if offset > len(packet): raise ValueError('DNS question bounds')
    for _ in range(an + ns + ar):
        name, offset = dns_name(packet, offset)
        if offset + 10 > len(packet): raise ValueError('DNS record header')
        kind, cls, ttl, size = struct.unpack_from('>HHIH', packet, offset); offset += 10
        end = offset + size
        if end > len(packet): raise ValueError('DNS record payload')
        if cls & 0x7fff == 1 and ttl:
            value = None
            if kind == 12: value, name_end = dns_name(packet, offset)
            elif kind == 33:
                if size < 7: raise ValueError('DNS SRV bounds')
                _, _, port = struct.unpack_from('>HHH', packet, offset)
                host, name_end = dns_name(packet, offset + 6); value = (host, port)
            elif kind == 1 and size == 4: value = socket.inet_ntoa(packet[offset:end])
            if kind in (12, 33) and name_end > end: raise ValueError('DNS record name bounds')
            if value is not None: records.append((name, kind, value))
        offset = end
    return records


class MdnsProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue): self.queue = queue
    def datagram_received(self, data, address):
        try:
            records = parse_dns(data)
            self.queue.put_nowait((records, address[0]))
        except (ValueError, UnicodeError, asyncio.QueueFull): pass


@dataclass
class Device:
    device_id: str
    hostname: str
    address: str
    port: int
    firmware: str
    def as_dict(self): return asdict(self)


async def verify_probe(hostname, address, port):
    transport = TcpTransport(address, port)
    try:
        await transport.connect()
        info, identity = await transport.exchange_many([b'\x80\x00', b'\x80\x09'])
        if len(info) != 17 or info[:4] != b'\x80\x00\x00\x01' or int.from_bytes(info[15:17], 'little') != transport.packet_size:
            raise ValueError('Not a compatible RMLink probe')
        if len(identity) != 9 or identity[:3] != b'\x80\x09\x00':
            raise ValueError('Upgrade RMLink firmware to 0.1.4 for stable device identity')
        return Device(identity[3:].hex(), hostname, address, port, '.'.join(str(n) for n in info[4:7]))
    finally: await transport.close()


def _windows_ipv4_addresses():
    """Return active non-loopback IPv4 interface addresses via GetIpAddrTable."""
    if os.name != 'nt':
        return set()
    try:
        iphlpapi = ctypes.WinDLL('iphlpapi')
        size = ctypes.c_uint32(0)
        # ERROR_INSUFFICIENT_BUFFER = 122
        if iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False) not in (0, 122) or size.value < 4:
            return set()
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetIpAddrTable(buf, ctypes.byref(size), False) != 0:
            return set()
        count = struct.unpack_from('<I', buf, 0)[0]
        result = set()
        for i in range(count):
            offset = 4 + i * 24
            if offset + 24 > size.value:
                break
            addr_raw, _index, _mask, _bcast, _reasm, _unused, wtype = struct.unpack_from('<4sIIIIHH', buf, offset)
            if wtype & 0x00c0:  # MIB_IPADDR_DELETED (0x40) | MIB_IPADDR_DISCONNECTED (0x80)
                continue
            ip = socket.inet_ntoa(addr_raw)
            if ip != '0.0.0.0' and not ip.startswith('127.'):
                result.add(ip)
        return result
    except OSError:
        return set()


async def discover(seconds=1.5, existing=None):
    queue = asyncio.Queue(maxsize=128)
    query_name = b''.join(bytes([len(label)]) + label.encode() for label in SERVICE.split('.')) + b'\0'
    query_qu = struct.pack('>6H', 0, 0, 1, 0, 0, 0) + query_name + struct.pack('>HH', 12, 0x8001)
    query_qm = struct.pack('>6H', 0, 0, 1, 0, 0, 0) + query_name + struct.pack('>HH', 12, 0x0001)
    # QU requests direct replies to the ephemeral source port; QM + shared 5353
    # listener also receives multicast replies when Windows Firewall drops
    # unicast-to-ephemeral replies on Public/Hotspot profiles.
    # Windows hostname resolution can block for seconds on a hotspot/multi-NIC
    # machine. Never stall capture/control TCP readers on the service loop.
    loop = asyncio.get_running_loop()
    addresses = set()
    try:
        resolved = await loop.getaddrinfo(socket.gethostname(), 0,
            family=socket.AF_INET, type=socket.SOCK_DGRAM)
        addresses.update(item[4][0] for item in resolved)
    except OSError:
        pass
    if seconds > 0 and os.name == 'nt':
        addresses.update(await asyncio.to_thread(_windows_ipv4_addresses))
    addresses = {ip for ip in addresses if ip != '0.0.0.0' and not ip.startswith('127.')}
    transports = []
    send_transports = []
    for address in sorted(addresses):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((address, 0))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setblocking(False)
            transport, _ = await loop.create_datagram_endpoint(lambda: MdnsProtocol(queue), sock=sock)
            transports.append(transport)
            send_transports.append(transport)
        except OSError:
            sock.close()
    multicast_listener = False
    if addresses and seconds > 0:
        msock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            msock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                try:
                    msock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            msock.bind(('', 5353))
            joined = False
            for address in sorted(addresses):
                try:
                    mreq = socket.inet_aton('224.0.0.251') + socket.inet_aton(address)
                    msock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    joined = True
                except OSError:
                    pass
            if joined:
                msock.setblocking(False)
                mtransport, _ = await loop.create_datagram_endpoint(lambda: MdnsProtocol(queue), sock=msock)
                transports.append(mtransport)
                multicast_listener = True
            else:
                msock.close()
        except OSError:
            msock.close()
    records = []
    try:
        start = loop.time()
        deadline = start + max(0.0, seconds)
        bursts = [(0.0, query_qu)]
        if seconds >= 0.6:
            bursts.append((0.35, query_qm if multicast_listener else query_qu))
        if seconds >= 1.1:
            bursts.append((0.8, query_qu))
        burst_idx = 0
        while True:
            now = loop.time()
            while burst_idx < len(bursts) and now - start >= bursts[burst_idx][0]:
                packet = bursts[burst_idx][1]
                for transport in send_transports:
                    try:
                        transport.sendto(packet, ('224.0.0.251', 5353))
                    except OSError:
                        pass
                burst_idx += 1
            remaining = deadline - now
            if remaining <= 0:
                break
            next_wait = remaining
            if burst_idx < len(bursts):
                next_wait = min(next_wait, max(0.01, start + bursts[burst_idx][0] - now))
            try:
                received, sender = await asyncio.wait_for(queue.get(), next_wait)
                records.extend((name, kind, value, sender) for name, kind, value in received)
            except TimeoutError:
                pass
    finally:
        for transport in transports:
            transport.close()
    instances = {value for name, kind, value, _ in records if kind == 12 and name == SERVICE}
    candidates = {}
    for name, kind, value, sender in records:
        if kind != 33 or name not in instances: continue
        hostname, port = value
        if not hostname.startswith('rmlink-') or not hostname.endswith('.local') or not 1024 <= port <= 65535: continue
        address = next((ip for n, k, ip, _ in records if k == 1 and n == hostname), sender)
        candidates[(hostname, address, port)] = None
    # Limit parallel verification and total externally supplied candidates.
    known = existing or {}
    results = [known[(addr, port)] for host, addr, port in candidates if (addr, port) in known]
    results.extend(await asyncio.gather(*(verify_probe(*c) for c in list(candidates)[:16]
                   if (c[1], c[2]) not in known), return_exceptions=True))
    return {device.device_id: device for device in results if isinstance(device, Device)}
