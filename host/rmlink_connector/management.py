"""Device management through the existing connector, without a target lease."""
import asyncio
import os
import re
import socket
import struct
import time

from rmlink_native_usb import UsbClient
from .diagnostics import decode_link_status
from .discovery import Device
from .secure import modern, public_alias
from .target import TargetAccessError
from .ota import FirmwareUpdates
from .firmware import FirmwareError, repository_name


class ManagementError(ValueError):
    pass


def network_status(reply):
    if len(reply) != 10 or reply[:3] != b'\x80\x04\x00':
        raise ConnectionError('设备未返回有效的网络状态')
    return dict(configured=bool(reply[3]), connected=bool(reply[4]),
                rssi_dbm=struct.unpack('b', reply[5:6])[0] if reply[4] else None,
                ip=socket.inet_ntoa(reply[6:10]))


def provision(exchange, ssid, password):
    """Validate both UTF-8 fields before the first write. Never expose secrets."""
    if not isinstance(ssid, str) or not isinstance(password, str):
        raise ManagementError('请提供 SSID 和密码')
    fields = (ssid.encode('utf-8'), password.encode('utf-8'))
    if not 1 <= len(fields[0]) <= 32 or not (len(fields[1]) == 0 or 8 <= len(fields[1]) <= 63):
        raise ManagementError('SSID 需为 1–32 字节；密码需为 8–63 字节，开放网络可留空')
    if any(b'\0' in field for field in fields):
        raise ManagementError('网络名称和密码不能包含 NUL')
    for field, data in enumerate(fields):
        for offset in range(0, max(1, len(data)), 48):
            chunk = data[offset:offset + 48]
            reply = exchange(bytes([0x80, 2, field, offset, len(data), len(chunk)]) + chunk)
            if reply != b'\x80\x02\x00':
                raise ConnectionError('USB 配网片段被拒绝，未确认保存成功')
    if exchange(b'\x80\x03') != b'\x80\x03\x00':
        raise ConnectionError('设备未确认保存 Wi-Fi 配置；请查询网络状态后再操作')
    return dict(saved=True, message='Wi-Fi 参数已保存，设备正在连接；请稍后查看网络状态')


class Management:
    def __init__(self, connector):
        self.connector = connector
        self.firmware = FirmwareUpdates(connector, self.idle)
        self._usb_scan_lock = asyncio.Lock()

    def idle(self, key):
        c = self.connector
        broker = c.brokers.get(key)
        if (c.lan.proxy and c.lan.proxy.key == key) or key in c.lan.trials:
            raise TargetAccessError('设备正在切换网络或由 OpenOCD 使用', 'TargetBusy')
        if (broker and (broker.owner or broker.maintenance)) or any(s['device_id'] == key for s in c.sessions.values()):
            raise TargetAccessError('设备正在被调试会话使用，请先结束该会话', 'TargetBusy')

    def saved(self, key):
        if not isinstance(key, str) or not re.fullmatch('[0-9a-f]{12}', key):
            raise ManagementError('请选择有效的设备编号')
        saved = self.connector.state.data['paired'].get(key)
        if saved is None:
            raise ManagementError('请先配对设备')
        return saved

    async def scan_usb(self):
        def scan(excluded):
            found, seen = [], list(excluded)
            for _ in range(16):
                try:
                    client = UsbClient(bcd_device=0x0002, exclude_serials=seen)
                except RuntimeError:
                    break  # Includes no free physical interface. Never open a second owner.
                with client:
                    seen.append(client.serial)
                    identity, info, network = client.exchange_many([b'\x80\x09', b'\x80\x00', b'\x80\x04'])
                    if len(identity) != 9 or identity[:3] != b'\x80\x09\x00' or len(info) != 17 or info[:4] != b'\x80\x00\x00\x01':
                        continue
                    key = identity[3:].hex()
                    alias = ''
                    if tuple(info[4:7]) >= (0,4,0):
                        data = b''
                        while len(data)<128:
                            block = client.exchange(bytes([0x80,0x14,len(data)]))
                            if len(block)<5 or block[:3]!=b'\x80\x14\0' or block[4]>128: break
                            data += block[5:]
                            if len(data)==block[4]:
                                alias=public_alias(data)
                                break
                            if len(block)==5: break
                    found.append(dict(device_id=key, advertised_alias=alias, hostname='rmlink-' + key[-6:] + '.local',
                                      address=network_status(network)['ip'], port=3241,
                                      firmware='.'.join(map(str, info[4:7])), usb_serial=client.serial))
            return found
        if os.name != 'nt':
            return dict(devices=[], supported=False)
        async with self._usb_scan_lock:
            rows, excluded = [], []
            for key, broker in list(self.connector.brokers.items()):
                if broker.failed or not getattr(broker.transport, 'native_usb', False):
                    continue
                serial = (getattr(broker.transport, 'serial', None)
                          or self.connector.usb_serials.get(key)
                          or self.connector.state.data['paired'].get(key, {}).get('usb_serial', key.upper()))
                try:
                    identity, info, network = await broker.submit('usb-scan', [b'\x80\x09', b'\x80\x00', b'\x80\x04'], 'background')
                    if len(identity) != 9 or identity[:3] != b'\x80\x09\x00' or len(info) != 17 or info[:4] != b'\x80\x00\x00\x01':
                        continue
                    rows.append(dict(device_id=key, hostname='rmlink-' + key[-6:] + '.local',
                                     address=network_status(network)['ip'], port=3241,
                                     firmware='.'.join(map(str, info[4:7])), usb_serial=serial))
                    excluded.append(serial)
                except (OSError, TimeoutError, ConnectionError, RuntimeError):
                    pass
            rows.extend(await asyncio.to_thread(scan, excluded))
            state_dirty = False
            for row in rows:
                key = row['device_id']
                existing = self.connector.devices.get(key)
                saved = self.connector.state.data['paired'].get(key)
                address = row['address']
                if address in ('', '0.0.0.0'):
                    fallback = existing.address if existing else (saved.get('address', '') if saved else '')
                    if fallback and fallback != '0.0.0.0':
                        address = fallback
                elif saved and saved.get('address') != address:
                    saved['address'] = address
                    state_dirty = True
                row['address'] = address
                self.connector.lan.note(key, 'usb')
                self.connector.devices[key] = Device(**{k: row[k] for k in Device.__dataclass_fields__ if k in row})
                self.connector.usb_serials[key] = row['usb_serial']
                self.connector.reset_backoff(key)
            if state_dirty:
                self.connector.state.save()
            return dict(devices=rows, supported=True)

    async def set_wifi_enabled(self, key, enabled):
        c = self.connector
        if type(enabled) is not bool:
            raise ManagementError('Wi-Fi 开关参数必须为布尔值')
        async with c.device_lock(key):
            self.idle(key)
            if key in self.firmware.uploads:
                raise FirmwareError('设备正在升级固件，请先完成或取消升级')
            c.switching.add(key)
            try:
                cmd = bytes([0x80, 19, int(enabled)])
                broker = c.brokers.get(key)
                if broker and not broker.failed:
                    reply = (await broker.submit('link-mode', [cmd], 'background'))[0]
                    if len(reply) >= 3 and reply[:2] == b'\x80\x13':
                        if reply[2] == 0:
                            if key in c.board_links and c.board_links[key] is not None:
                                c.board_links[key]['wifi_enabled'] = enabled
                            if not enabled and not getattr(broker.transport, 'native_usb', False):
                                c.brokers.pop(key, None)
                                c.board_links.pop(key, None)
                                await broker.close()
                                saved = c.state.data['paired'].get(key, {})
                                if saved.get('auto_connect', True):
                                    c.reset_backoff(key)
                                    await c._refresh_device_locked(key, respect_backoff=False)
                            return dict(wifi_enabled=enabled,
                                        message='已开启板端 Wi-Fi' if enabled else '已关闭板端 Wi-Fi')
                        if reply[2] == 3:
                            raise TargetAccessError('设备存在活动目标会话或忙状态，请先结束操作', 'TargetBusy')
                    raise ManagementError('当前固件不支持远程开关 Wi-Fi，请升级固件至 0.3.5 或更高版本')
                serial = c.usb_serials.get(key) or c.state.data['paired'].get(key, {}).get('usb_serial', key.upper())
                def write():
                    with UsbClient(bcd_device=0x0002, serial=serial) as client:
                        if client.exchange(b'\x80\x09') != b'\x80\x09\x00' + bytes.fromhex(key):
                            raise ConnectionError('USB 设备身份不匹配')
                        reply = client.exchange(cmd)
                        if len(reply) >= 3 and reply[:2] == b'\x80\x13':
                            if reply[2] == 0:
                                return dict(wifi_enabled=enabled,
                                            message='已开启板端 Wi-Fi' if enabled else '已关闭板端 Wi-Fi')
                            if reply[2] == 3:
                                raise TargetAccessError('设备存在活动目标会话或忙状态，请先结束操作', 'TargetBusy')
                        raise ManagementError('当前固件不支持远程开关 Wi-Fi，请升级固件至 0.3.5 或更高版本')
                return await asyncio.to_thread(write)
            finally:
                c.switching.discard(key)

    async def configure_wifi(self, key, body):
        c = self.connector
        # Validate before opening USB or scheduling any network change.
        commands = []
        provision(lambda command: commands.append(command) or bytes([0x80, command[1], 0]),
                  body.get('ssid'), body.get('password'))
        async with c.device_lock(key):
            self.idle(key)
            c.switching.add(key)
            try:
                c.reset_backoff(key)
                broker = c.brokers.get(key)
                if broker and getattr(broker.transport, 'native_usb', False):
                    info=(await broker.submit('wifi-status',[b'\x80\x00'],'background'))[0]
                    if len(info)!=17 or info[10]:
                        raise TargetAccessError('设备存在活动目标会话，请先结束调试', 'TargetBusy')
                    replies=await broker.submit('wifi-config',commands[:-1],'background')
                    for command,reply in zip(commands[:-1],replies):
                        if reply != bytes([0x80, command[1], 0]):
                            raise ConnectionError('USB 配网未获确认；请查询设备状态，不自动重放')
                    reply=(await broker.submit('wifi-config',[commands[-1]],'background'))[0]
                    if reply != b'\x80\x03\x00':
                        raise ConnectionError('设备未确认保存 Wi-Fi 配置，请查询状态；不自动重放')
                    return dict(saved=True, message='Wi-Fi 参数已保存，设备正在连接')
                serial = c.usb_serials.get(key) or c.state.data['paired'].get(key, {}).get('usb_serial', key.upper())
                def write():
                    with UsbClient(bcd_device=0x0002, serial=serial) as client:
                        if client.exchange(b'\x80\x09') != b'\x80\x09\x00' + bytes.fromhex(key):
                            raise ConnectionError('USB 设备身份不匹配，未写入网络配置')
                        info=client.exchange(b'\x80\x00')
                        if len(info)!=17 or info[10]:
                            raise TargetAccessError('设备存在活动目标会话，请先结束调试', 'TargetBusy')
                        return provision(client.exchange, body.get('ssid'), body.get('password'))
                return await asyncio.to_thread(write)
            finally:
                c.switching.discard(key)

    def metrics(self, key):
        c = self.connector
        broker = c.brokers.get(key)
        traffic = getattr(broker.transport, 'traffic', None) if broker else None
        subscriptions = []
        rssi = None
        for session_id, session in c.sessions.items():
            capture = session.get('captures') if session['device_id'] == key else None
            if not capture:
                continue
            if (broker and not broker.failed and broker.owner == session_id and not session.get('lost')
                    and not getattr(broker.transport, 'native_usb', False)):
                rssi = capture.stream_rssi()
            for sid, config in capture.configs.items():
                observed = capture.observed.get(sid, {})
                subscriptions.append(dict(subscription_id=sid, kind=config['kind'],
                                          requested_hz=1e6 / config['period_us'],
                                          field_count=len(config['fields']),
                                          board_status=capture.last_status.get(sid), **observed))
        return dict(device_id=key, connected=bool(broker and not broker.failed),
                    rssi_dbm=rssi,
                    traffic=traffic.snapshot() if traffic and not broker.failed else None,
                    subscriptions=subscriptions, link_losses=c.link_losses.get(key,0), observed_at=time.monotonic())

    async def route(self, method, path, body):
        c = self.connector
        if path == '/v1/preferences':
            if method == 'GET':
                return dict(c.state.data.get('preferences', {}))
            if method == 'POST':
                if set(body) - {'default_device', 'firmware_repository'}:
                    raise ManagementError('不支持的客户端设置')
                key = body.get('default_device')
                if key is not None:
                    self.saved(key)
                if 'firmware_repository' in body:
                    repository_name(body['firmware_repository'])
                c.state.data.setdefault('preferences', {}).update(body)
                c.state.save()
                return dict(c.state.data['preferences'])
        if method == 'GET' and path == '/v1/usb-devices':
            return await self.scan_usb()
        if method == 'POST' and path in ('/v1/connect', '/v1/disconnect', '/v1/unpair', '/v1/alias'):
            key = body.get('device_id')
            saved = self.saved(key)
            if path == '/v1/alias':
                from .lan import checked_alias
                alias=checked_alias(body.get('alias'))
                if key in c.lan.credentials or modern(saved.get('firmware')):
                    async with c.device_lock(key):
                        return await c.lan.sync_alias(key, saved, c.lan.broker(key), alias)
                saved['alias'] = alias
                c.state.save()
                return dict(device_id=key, alias=saved['alias'])
            if path == '/v1/connect' and body.get('takeover') is True:
                async with c.device_lock(key):
                    self.idle(key)
                    if key not in c.lan.credentials:
                        raise ManagementError('请先完成安全配对')
                    current = c.brokers.get(key)
                    c.lan.taking.add(key)
                    try:
                        c.reset_backoff(key)
                        if current and not current.failed and getattr(current.transport, 'native_usb', False):
                            # Keep USB usable until the candidate has actually
                            # acquired the WLAN slot and verified the identity.
                            c.switching.add(key)
                            await c._ensure_board_wifi_enabled(key, saved, current)
                            fresh, link = await c._open_broker(key, saved, 'wifi')
                            c.brokers[key] = fresh
                            c.board_links[key] = link
                            c.connection_errors.pop(key, None)
                            saved.update(transport='wifi', auto_connect=True)
                            c.state.save()
                            await current.close()
                        else:
                            saved['auto_connect']=True
                            c.state.save()
                            await c._refresh_device_locked(key)
                    finally:
                        c.switching.discard(key)
                        c.lan.taking.discard(key)
                    if key not in c.brokers or c.brokers[key].failed:
                        raise TargetAccessError(c.connection_errors.get(key,'无法接管设备'), 'TargetBusy')
                    return dict(connected=True,device_id=key)
            async with c.device_lock(key):
                self.idle(key)
                if path in ('/v1/disconnect', '/v1/unpair'):
                    if key in self.firmware.uploads:
                        raise FirmwareError('设备正在升级固件，请先完成或取消升级')
                    if key in c.lan.pending:
                        raise TargetAccessError('设备正在进行安全配对，请先完成或取消配对', 'TargetBusy')
                if path == '/v1/connect':
                    saved['auto_connect'] = True
                    c.state.save()
                    c.reset_backoff(key)
                    await c._refresh_device_locked(key, respect_backoff=False)
                    connected = key in c.brokers and not c.brokers[key].failed
                    if not connected and saved.get('transport', 'auto') in ('auto', 'wifi'):
                        need_discover = True
                    else:
                        need_discover = False
                else:
                    need_discover = False
                    broker = c.brokers.pop(key, None)
                    c.board_links.pop(key, None)
                    c.reset_backoff(key)
                    if broker:
                        await broker.close()
                    if path == '/v1/disconnect':
                        saved['auto_connect'] = False
                    else:
                        del c.state.data['paired'][key]
                        c.lan.credentials.pop(key,None)
                        c.lan.alias_checked.pop(key,None)
                        c.connection_errors.pop(key, None)
                        if not c.lan.sources(key):
                            c.devices.pop(key, None)
                            c.usb_serials.pop(key, None)
                            c.lan.seen.pop(key, None)
                        prefs = c.state.data.get('preferences', {})
                        if prefs.get('default_device') == key:
                            prefs.pop('default_device')
                    c.state.save()
                    return dict(device_id=key, connected=False, paired=path != '/v1/unpair')
            if need_discover:
                await c._discover_only()
                async with c.device_lock(key):
                    if key in c.state.data['paired'] and c.state.data['paired'][key].get('auto_connect', True):
                        c.reset_backoff(key)
                        await c._refresh_device_locked(key, respect_backoff=False)
            return dict(device_id=key, connected=key in c.brokers and not c.brokers[key].failed,
                        error=c.connection_errors.get(key))
        parts = path.split('/')
        if len(parts) == 5 and parts[1:3] == ['v1', 'devices']:
            key, action = parts[3:]
            if key not in c.devices and key not in c.state.data['paired']:
                raise ManagementError('未找到该设备，请刷新设备列表或通过 USB 发现')
            if method == 'GET' and action == 'metrics':
                return self.metrics(key)
            if method == 'GET' and action == 'firmware':
                return await self.firmware.info(key)
            if method == 'POST' and action == 'firmware':
                return await self.firmware.route(key, body)
            if method == 'POST' and action == 'wifi':
                if 'enabled' in body and 'ssid' not in body and 'password' not in body:
                    if set(body) != {'enabled'}:
                        raise ManagementError('不支持的 Wi-Fi 配置参数')
                    return await self.set_wifi_enabled(key, body['enabled'])
                if c.board_links.get(key,{}).get('profiles_supported'):
                    return await c.lan.profiles('POST',key,dict(body,action='configure'))
                return await self.configure_wifi(key, body)
            if method == 'GET' and action == 'wifi':
                broker = c.brokers.get(key)
                if broker and not broker.failed:
                    replies = await broker.submit('network-status', [b'\x80\x04', b'\x80\x12'], 'background')
                    status = network_status(replies[0])
                    link = decode_link_status(replies[1])
                    if link is not None:
                        c.board_links[key] = link
                    status['wifi_enabled'] = link['wifi_enabled'] if link is not None else None
                    return status
                def read():
                    serial = c.usb_serials.get(key) or c.state.data['paired'].get(key, {}).get('usb_serial', key.upper())
                    with UsbClient(bcd_device=0x0002, serial=serial) as client:
                        if client.exchange(b'\x80\x09') != b'\x80\x09\x00' + bytes.fromhex(key):
                            raise ConnectionError('USB 设备身份不匹配')
                        net, link_raw = client.exchange_many([b'\x80\x04', b'\x80\x12'])
                        status = network_status(net)
                        link = decode_link_status(link_raw)
                        status['wifi_enabled'] = link['wifi_enabled'] if link is not None else None
                        return status
                return await asyncio.to_thread(read)
        raise ManagementError('不支持的设备管理操作')

    @staticmethod
    def handles(path):
        return path in ('/v1/preferences', '/v1/usb-devices', '/v1/connect', '/v1/disconnect',
                        '/v1/unpair', '/v1/alias') or (
            path.startswith('/v1/devices/') and path.rsplit('/', 1)[-1] in ('metrics', 'wifi', 'firmware'))
