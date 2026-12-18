"""Authenticated device management. Only persistent public metadata enters snapshots."""
import asyncio
import contextlib
import hashlib
import re
import secrets
import struct
import time

from rmlink_native_usb import UsbClient
from . import secure
from .discovery import by_address
from .management import ManagementError
from .target import TargetAccessError

ERRORS = {1:'参数无效或分片不完整', 2:'此操作需要 USB，或请先切换到其他网络',
          3:'设备忙，请稍后重试', 4:'设备存储列表已满', 5:'设备 Flash 保存失败',
          6:'设备记录已变化，请刷新后重试'}


async def command(broker, sub, payload=b'', allowed=()):
    packet = bytes([0x80, sub]) + payload
    result, = await broker.submit('lan-management', [packet], 'background')
    if len(result) < 3 or result[:2] != packet[:2]:
        raise ConnectionError('设备管理响应不匹配，未重发')
    rc = result[2]
    if rc and rc not in allowed:
        if rc == 3:
            raise TargetAccessError(ERRORS[3], 'TargetBusy')
        raise ManagementError(ERRORS.get(rc, '设备拒绝管理操作'))
    return result[2:]


async def write(broker, sub, data, allowed=()):
    tx = secrets.token_bytes(2)
    for offset in range(0, len(data), 48):
        part = data[offset:offset+48]
        await command(broker, sub, tx + bytes([offset, len(data), len(part)]) + part)
    return (await command(broker, sub, tx + bytes([len(data), len(data), 0]), allowed))[0]


async def read_alias(broker):
    name = bytearray()
    while True:
        response = await command(broker, 0x14, bytes([len(name)]))
        if len(response) < 3 or response[1] not in (0, 1) or response[2] > 128:
            raise ConnectionError('设备别名响应无效')
        name.extend(response[3:])
        if len(name) == response[2]:
            return bool(response[1]), secure.public_alias(bytes(name))
        if len(name) > response[2] or len(response) == 3:
            raise ConnectionError('设备别名分片不完整')


def checked_alias(value):
    if not isinstance(value, str):
        raise ManagementError('别名必须为字符串')
    try:
        return secure.public_alias(value.encode()).strip()
    except ValueError as exc:
        raise ManagementError('别名最多 32 个字符，不能包含控制字符') from exc


async def lease(broker, active):
    if getattr(broker.transport, 'auth', None) and not broker.failed:
        await command(broker, 0x1b, bytes([active]))


async def list_profiles(broker):
    profiles = []
    for i in range(8):
        row = await command(broker, 0x16, bytes([i]))
        if len(row) < 4 or row[1] > 8 or len(row) > 36:
            raise ConnectionError('网络列表响应错误')
        if row[1]:
            profiles.append(dict(position=i+1, ssid=row[4:].decode(), active=row[2] == i+1))
        if i+1 >= row[1]:
            break
    diag = await command(broker, 0x1a)
    if len(diag) != 4:
        raise ConnectionError('网络诊断响应错误')
    return dict(profiles=profiles, last_disconnect_reason=diag[1], retry_level=diag[2],
                trial=bool(diag[3]))


def profile_request(body):
    actions = ('configure','add','edit','priority','switch','remove')
    action, ssid = body.get('action'), body.get('ssid')
    if action not in actions or not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or '\0' in ssid:
        raise ManagementError('请提供操作和 1–32 字节的有效 SSID')
    op = actions.index(action)
    password = body.get('password')
    if op <= 2:
        if not isinstance(password, str) or '\0' in password or (password and not 8 <= len(password.encode()) <= 63):
            raise ManagementError('密码需为 8–63 字节，开放网络可留空')
    elif password is not None:
        raise ManagementError('该操作不接受密码')
    position = body.get('position') if op == 3 else 0
    if op == 3 and (type(position) is not int or not 1 <= position <= 8):
        raise ManagementError('优先级范围为 1–8')
    trial = secrets.token_bytes(8)
    data = bytes([op, position, len(ssid.encode())]) + trial + ssid.encode() + (password or '').encode()
    return trial, data


class Lan:
    def __init__(self, connector):
        self.c = connector
        self.requests = {}
        self.pending = {}
        self.trials = {}
        self.seen = {}
        self.taking = set()
        self.alias_checked = {}
        self.proxy = None
        self.lease_lock = asyncio.Lock()

    @property
    def credentials(self):
        return self.c.state.data.setdefault('credentials', {})

    def note(self, key, source):
        self.seen.setdefault(key, {})[source] = time.monotonic()

    def sources(self, key):
        return [k for k,v in self.seen.get(key, {}).items() if time.monotonic()-v < 15]

    def expire(self):
        c = self.c
        for key, (_, deadline, _) in list(self.trials.items()):
            if time.monotonic() >= deadline:
                self.trials.pop(key,None)
                c.reset_backoff(key)
        for key in list(self.seen):
            if not self.sources(key) and key not in c.state.data['paired'] and key not in self.pending:
                c.devices.pop(key, None)
                c.usb_serials.pop(key, None)
                self.seen.pop(key)
        for rid, req in list(self.requests.items()):
            if time.monotonic()-req['started'] > 120:
                self.requests.pop(rid, None)

    async def scan(self, body):
        c = self.c
        if 'ip' in body:
            from .discovery import local_address
            ip=local_address(body['ip'])
            for key, broker in list(c.brokers.items()):
                if (not broker.failed and not getattr(broker.transport, 'native_usb', False)
                        and c.devices[key].address == ip):
                    self.note(key,'ip')
                    return dict(devices=c.snapshot()['devices'],device_id=key)
            device = await by_address(ip, self.credentials)
            key = device.device_id
            if key not in c.brokers or c.brokers[key].failed:
                c.devices[key] = device
                c.reset_backoff(key)
            self.note(key, 'ip')
            return dict(devices=c.snapshot()['devices'], device_id=key)
        usb, _ = await asyncio.gather(c.management.scan_usb(), c._discover_only(), return_exceptions=True)
        self.expire()
        return dict(devices=c.snapshot()['devices'], usb_scan_supported=isinstance(usb, dict) and usb['supported'],
                    discovery_error=c.scan_error, usb_error=str(usb) if isinstance(usb, Exception) else None)

    async def sync_alias(self, key, saved, broker, explicit=None):
        if explicit is None:
            initialized, value = await read_alias(broker)
            if not initialized and saved.get('alias'):
                await write(broker, 0x15, b'\1'+checked_alias(saved['alias']).encode(), (6,))
                initialized, value = await read_alias(broker)
        else:
            await write(broker, 0x15, b'\0'+explicit.encode())
            initialized, value = await read_alias(broker)
            if not initialized or value != explicit:
                raise ConnectionError('设备别名读回不一致，请刷新')
        if saved.get('alias') != value:
            saved['alias'] = value
            self.c.state.save()
        self.alias_checked[key] = time.monotonic()
        return dict(device_id=key, alias=value, alias_source='flash')

    async def register_usb(self, key, device):
        c = self.c
        token = secrets.token_bytes(32)
        current = self.credentials.get(key)
        if current:
            with contextlib.suppress(OSError, ValueError, KeyError):
                token = secure.secret(key, current)
        verifier = hashlib.sha256(token).digest()
        broker = c.brokers.get(key)
        if broker and not broker.failed and getattr(broker.transport, 'native_usb', False):
            response = await command(broker, 0x19, verifier)
        else:
            def enroll():
                with UsbClient(bcd_device=2, serial=c.usb_serials.get(key, key.upper())) as usb:
                    if usb.exchange(b'\x80\x09') != b'\x80\x09\0'+bytes.fromhex(key):
                        raise ConnectionError('USB 设备身份不匹配')
                    reply = usb.exchange(b'\x80\x19'+verifier)
                    if reply[:2] != b'\x80\x19':
                        raise ConnectionError('设备不支持 USB 授权')
                    return reply[2:]
            response = await asyncio.to_thread(enroll)
        if len(response) != 33 or response[0]:
            raise ManagementError(ERRORS.get(response[0] if response else 0,'USB 授权失败'))
        return secure.new_credential(key, response[1:], token)

    async def pair(self, key):
        c = self.c
        async with c.device_lock(key):
            if key in self.pending:
                return self.public_request(self.requests[self.pending[key]])
            c.management.idle(key)
            device = c.devices[key]
            if not secure.modern(device.firmware) and key not in self.credentials:
                return await self.finish(key, device, None)
            if key in c.usb_serials or getattr(getattr(c.brokers.get(key),'transport',None),'native_usb',False):
                try:
                    cred = await self.register_usb(key, device)
                except (RuntimeError, OSError):
                    if 'usb' in self.sources(key) or not device.address or device.address=='0.0.0.0':
                        raise
                else:
                    return await self.finish(key, device, cred)
            pin = self.credentials.get(key, {}).get('pin')
            reader, writer, colors, credential = await secure.start_pair(device, pin, self.credentials.get(key))
            rid = secrets.token_hex(16)
            req = self.requests[rid] = dict(request_id=rid, device_id=key, colors=colors, state='waiting',
                                            started=time.monotonic(), timeout=60)
            self.pending[key] = rid
            req['task'] = asyncio.create_task(self.wait_pair(req, reader, writer, device, credential))
            # Let wait_pair install its cleanup before exposing a cancellable id.
            await asyncio.sleep(0)
            return self.public_request(req)

    @staticmethod
    def public_request(req):
        return {k:v for k,v in req.items() if k not in ('task','started')}

    async def wait_pair(self, req, reader, writer, device, credential):
        key = device.device_id
        try:
            await secure.reply(reader, timeout=62)
            async with self.c.device_lock(key):
                result = await self.finish(key, device, credential)
            req.update(result, state='paired')
        except asyncio.CancelledError:
            req.update(state='cancelled')
        except (OSError, ValueError, RuntimeError, asyncio.IncompleteReadError) as exc:
            req.update(state='failed', error=str(exc) or '配对超时或连接已断开')
        finally:
            self.pending.pop(key, None)
            await secure.close(writer)

    async def finish(self, key, device, credential):
        c = self.c
        saved = c.state.data['paired'].setdefault(key,{})
        if credential:
            self.credentials[key] = credential
            saved['auto_connect'] = True
        saved.update(device.identity())
        if key in c.usb_serials:
            saved['usb_serial'] = c.usb_serials[key]
        saved.setdefault('transport','auto')
        c.state.save()
        c.reset_backoff(key)
        await c._refresh_device_locked(key)
        broker=c.brokers.get(key)
        if credential and broker and not broker.failed and getattr(broker.transport,'native_usb',False):
            with contextlib.suppress(ManagementError, TargetAccessError):
                await self.sync_alias(key, saved, broker)
        return dict(paired=key)

    def broker(self, key):
        self.c.management.saved(key)
        self.c.management.idle(key)
        broker = self.c.brokers.get(key)
        if not broker or broker.failed:
            raise ConnectionError('设备离线，请连接后再操作')
        if not self.c.board_links.get(key, {}).get('authentication'):
            raise ManagementError('请先升级到 0.4.0 固件')
        return broker

    async def profiles(self, method, key, body):
        async with self.c.device_lock(key):
            broker = self.broker(key)
            if method == 'GET':
                return await list_profiles(broker)
            trial, data = profile_request(body)
            if key in self.trials:
                raise ManagementError('仍有网络切换等待确认')
            rc = await write(broker, 0x17, data, (7,))
            if rc == 7:
                self.trials[key] = (trial, time.monotonic() + 60, broker)
                return dict(saved=False, trial=True, message='正在试连，请在 60 秒内让本机接入新网络，失败将恢复原网络')
            return dict(saved=True, trial=False, message='网络配置已保存')

    async def confirm(self, key, broker):
        trial = self.trials.get(key)
        if not trial:
            return
        if time.monotonic() > trial[1]:
            self.trials.pop(key, None)
        elif broker is not trial[2] and getattr(broker.transport, 'auth', None):
            self.trials.pop(key, None)
            await write(broker, 0x17, b'\x06'+trial[0], (6,))

    async def peers(self, method, key, body):
        async with self.c.device_lock(key):
            broker = self.broker(key)
            if method == 'POST':
                if body.get('action') == 'clear':
                    await command(broker, 0x18, b'\x02')
                    return dict(cleared=True)
                peer = body.get('peer')
                if not isinstance(peer, str) or not re.fullmatch('[0-9a-fA-F]{16}', peer):
                    raise ManagementError('无效电脑编号')
                await command(broker, 0x18, b'\x01'+bytes.fromhex(peer))
                return dict(revoked=peer)
            ids = []
            for i in range(8):
                row = await command(broker, 0x18, bytes([0,i]))
                if len(row)<2 or row[1]>8 or (row[1] and len(row)!=10):
                    raise ConnectionError('电脑授权记录无效')
                if row[1]: ids.append(row[2:].hex())
                if i+1>=row[1]: break
            return dict(peers=ids, current=self.credentials.get(key,{}).get('peer'))

    async def close(self):
        tasks = [r['task'] for r in self.requests.values() if not r['task'].done()]
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.proxy:
            await self.proxy.close()

    async def route(self, method, path, body):
        parts = path.split('/')
        if path == '/v1/discover' and method == 'POST':
            return await self.scan(body)
        if path.startswith('/v1/pair/') and method in ('GET','DELETE'):
            req = self.requests.get(parts[-1])
            if not req: raise ManagementError('此配对请求已过期')
            if method == 'DELETE' and req['state']=='waiting':
                req['task'].cancel()
                await asyncio.gather(req['task'], return_exceptions=True)
            return self.public_request(req)
        if method in ('GET','POST') and path.startswith('/v1/devices/'):
            if len(parts)==6 and parts[4:]==['wifi','profiles']:
                return await self.profiles(method, parts[3], body)
            if len(parts)==5 and parts[4]=='peers':
                return await self.peers(method, parts[3], body)
        if path=='/v1/openocd':
            if method=='POST':
                key=body.get('device_id')
                async with self.c.device_lock(key):
                    broker=self.broker(key)
                    if self.proxy: raise ManagementError('已有 OpenOCD 代理正在运行')
                    self.proxy=Proxy(self,key,broker)
                    try:
                        await self.proxy.start()
                    except BaseException:
                        await self.proxy.close()
                        raise
            elif method=='DELETE' and self.proxy:
                await self.proxy.close()
            return dict(active=bool(self.proxy), device_id=self.proxy.key if self.proxy else None,
                        host='127.0.0.1', port=3241)
        return None


class Proxy:
    """One explicit local standard CMSIS-DAP owner. No vendor management via OpenOCD."""
    def __init__(self, lan, key, broker):
        self.lan, self.key, self.broker = lan, key, broker
        self.sid='openocd-'+secrets.token_hex(12)
        self.server=self.writer=self.timeout=None
        self.closed=False

    async def start(self):
        self.lan.c.switching.add(self.key)
        await lease(self.broker, True)
        self.server=await asyncio.start_server(self.client,'127.0.0.1',3241,limit=8192)
        self.timeout=asyncio.get_running_loop().call_later(120, lambda: asyncio.create_task(self.close()))

    async def client(self, reader, writer):
        if self.writer or self.closed:
            writer.close()
            return
        self.writer=writer
        self.timeout.cancel()
        queue=asyncio.Queue(maxsize=8)

        async def receive():
            while True:
                magic,size,kind,flags=struct.unpack('<4sHBB',await reader.readexactly(8))
                if magic!=b'DAP\0' or kind!=1 or flags or not 1<=size<=self.broker.packet_size:
                    raise ValueError('DAP 帧无效')
                packet=await reader.readexactly(size)
                if packet[0]==7:
                    await self.broker.abort(self.sid)
                else:
                    await queue.put(packet)

        async def send():
            while True:
                packet=await queue.get()
                if packet[0]>=0x80:
                    data=b'\xff'
                else:
                    data,=await self.broker.submit(self.sid,[packet])
                writer.write(struct.pack('<4sHBB',b'DAP\0',len(data),2,0)+data)
                await writer.drain()

        tasks=[asyncio.create_task(receive()),asyncio.create_task(send())]
        try:
            await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            await self.close()

    async def close(self):
        if self.closed: return
        self.closed=True
        if self.timeout: self.timeout.cancel()
        if self.server: self.server.close()
        # Python 3.13 waits for all accepted clients inside wait_closed().
        if self.writer: self.writer.close()
        if self.server: await self.server.wait_closed()
        try:
            with contextlib.suppress(OSError, RuntimeError):
                await self.broker.release(self.sid)
                await lease(self.broker,False)
        finally:
            self.lan.c.switching.discard(self.key)
            self.lan.proxy=None
