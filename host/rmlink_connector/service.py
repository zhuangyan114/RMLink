"""Discovery, paired-device connection and local enhanced debugging API."""
import asyncio
import contextlib
import errno
import hmac
import json
import logging
import os
import socket
import time
import uuid
import struct
from urllib.parse import parse_qs

from . import __version__
from .broker import Broker, PRIORITIES
from .discovery import Device, discover
from .state import State
from . import secure
from .lan import Lan, lease
from .endpoint import API_PORT_CANDIDATES
from .transport import TcpTransport
from .usb_transport import UsbTransport
from .target import TargetEngine, TargetAccessError
from .subscriptions import Subscriptions
from .flash import FlashProgrammer, FlashJobError
from .target_pack import PACK, PACK_TAG
from .clock_sync import ClockSync
from .diagnostics import decode_health,decode_performance,decode_read_recovery,decode_fault_recovery,decode_stream_diagnostics,decode_link_status
from .runtime_diagnostics import monitor_event_loop
from .management import Management, ManagementError
from .firmware import FirmwareError
from .web import WebConsole
from rmlink_native_usb import UsbClient
from rmlink_protocol import MAX_PACKET_SIZE, PACKET_COUNT


class Connector:
    def __init__(self, state=None):
        self.state = state or State()
        self.devices, self.brokers, self.sessions = {}, {}, {}
        self.api = None
        self.api_port = None
        self.stopping = asyncio.Event()
        self.background = None
        self.loop_monitor = None
        self.scan_error = None
        self.connection_errors = {}
        self.refresh_lock = asyncio.Lock()
        self._discover_lock = asyncio.Lock()
        self._device_locks = {}
        self._reconnect_backoff = {}
        self._last_usb_paths = None
        self._usb_upgrade_failed_paths = {}
        self.clock_sync=ClockSync()
        self.switching=set()
        self.usb_serials={}
        self.board_links={}
        self.management=Management(self)
        self.link_losses={}
        self.lan=Lan(self)
        self.web=WebConsole(self)

    def device_lock(self, key):
        lock = self._device_locks.get(key)
        if lock is None:
            lock = self._device_locks[key] = asyncio.Lock()
        return lock

    def reset_backoff(self, key=None):
        if key is None:
            self._reconnect_backoff.clear()
            self._usb_upgrade_failed_paths.clear()
        else:
            self._reconnect_backoff.pop(key, None)
            self._usb_upgrade_failed_paths.pop(key, None)

    def _usb_interfaces_present(self):
        return UsbClient.has_interfaces()

    def _usb_interface_paths(self):
        finder = getattr(UsbClient, 'interface_paths', None)
        if finder is not None:
            return tuple(finder())
        return ('present',) if self._usb_interfaces_present() else ()

    async def _open_broker(self, key, saved, kind):
        device = self.devices[key]
        if kind == 'wifi' and device.address in ('', '0.0.0.0'):
            raise ConnectionError('设备尚未获取到有效 Wi-Fi IP 地址')
        serial = saved.get('usb_serial') or self.usb_serials.get(key) or key.upper()
        transport = UsbTransport(serial) if kind == 'usb' else TcpTransport(device.address, device.port)
        if kind == 'wifi':
            credential = self.lan.credentials.get(key)
            if credential:
                transport.auth = (key, credential, key in self.lan.taking)
            elif secure.modern(saved.get('firmware')) or secure.modern(device.firmware):
                raise ConnectionError('设备需要安全配对，请核对灯光并按键，或插入 USB 配对')
        fresh = Broker(transport, key)
        try:
            await fresh.start()
            replies = await fresh.submit('identity', [b'\x80\x09', b'\x80\x00', b'\x80\x12'], 'background')
            if replies[0] != b'\x80\x09\x00' + bytes.fromhex(key):
                raise ConnectionError('Pinned device identity mismatch')
            info = replies[1]
            if len(info) != 17 or info[:4] != b'\x80\x00\x00\x01' or int.from_bytes(info[15:17], 'little') != fresh.packet_size:
                raise ConnectionError('Device metadata does not match negotiated transport')
            # A paired record can predate a firmware update. Refresh it
            # on this connection, without opening another TCP session.
            device.firmware = '.'.join(str(n) for n in info[4:7])
            if saved.get('firmware') != device.firmware:
                saved['firmware'] = device.firmware
                self.state.save()
            link = decode_link_status(replies[2])
            if link and link.get('authentication'):
                if kind=='wifi' and not getattr(transport, 'auth', None):
                    raise ConnectionError('设备要求安全配对')
                if kind=='wifi' and saved.get('address') != device.address:
                    saved.update(address=device.address, port=device.port)
                    self.state.save()
                await self.lan.confirm(key, fresh)
                if key in self.lan.credentials and not link['busy_flags']:
                    with contextlib.suppress(ManagementError, TargetAccessError):
                        await self.lan.sync_alias(key, saved, fresh)
            return fresh, link
        except BaseException:
            await fresh.close()
            raise

    async def _ensure_board_wifi_enabled(self, key, saved, broker):
        if not broker or broker.failed or not getattr(broker.transport, 'native_usb', False):
            return
        link = self.board_links.get(key)
        if link is None:
            try:
                link = decode_link_status((await broker.submit('link-status', [b'\x80\x12'], 'background'))[0])
                if link is not None:
                    self.board_links[key] = link
            except (OSError, TimeoutError, ConnectionError, RuntimeError):
                link = None
        if link is not None and not link['wifi_enabled']:
            if not link.get('wifi_configured'):
                return
            reply = (await broker.submit('link-mode', [b'\x80\x13\x01'], 'background'))[0]
            if reply != b'\x80\x13\x00':
                raise ConnectionError('设备拒绝开启 Wi-Fi，请检查是否有活动会话')
            link['wifi_enabled'] = True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                net = (await broker.submit('network-status', [b'\x80\x04'], 'background'))[0]
            except (OSError, TimeoutError, ConnectionError, RuntimeError):
                break
            if len(net) != 10 or net[:3] != b'\x80\x04\x00' or not net[3]:
                break
            if net[4]:
                ip = '.'.join(str(b) for b in net[6:10])
                if ip != '0.0.0.0':
                    if key in self.devices:
                        self.devices[key].address = ip
                    if saved.get('address') != ip:
                        saved['address'] = ip
                        self.state.save()
                    return
            await asyncio.sleep(0.25)

    async def _discover_only(self):
        async with self._discover_lock:
            # Do not open a second physical TCP session for a connected probe.
            existing = {(d.address, d.port): d for key, d in self.devices.items()
                        if key in self.brokers and not self.brokers[key].failed
                        and not getattr(self.brokers[key].transport, 'native_usb', False)
                        and d.address not in ('', '0.0.0.0')}
            try:
                found = await discover(existing=existing)
                self.scan_error = None
            except Exception as exc:
                self.scan_error = f'{type(exc).__name__}: {exc}'
                return {}
            self.lan.expire()
            state_dirty = False
            for key, device in found.items():
                self.lan.note(key, 'mdns')
                old = self.devices.get(key)
                if key not in self.brokers or self.brokers[key].failed:
                    self.devices[key] = device
                    if not old or old.address != device.address:
                        self.reset_backoff(key)
                saved = self.state.data['paired'].get(key)
                if key in self.lan.credentials or secure.modern(device.firmware) or secure.modern((saved or {}).get('firmware')):
                    continue
                if saved and device.address and device.address != '0.0.0.0' and saved.get('address') != device.address:
                    saved['address'] = device.address
                    state_dirty = True
            if state_dirty:
                self.state.save()
            return found

    async def _refresh_device(self, key, respect_backoff=False):
        async with self.device_lock(key):
            await self._refresh_device_locked(key, respect_backoff=respect_backoff)

    async def _refresh_device_locked(self, key, respect_backoff=False):
        if key in self.management.firmware.uploads:
            return
        saved = self.state.data['paired'].get(key)
        if saved is None:
            return
        if key not in self.devices:
            self.devices[key] = Device(**{k: saved[k] for k in Device.__dataclass_fields__ if k in saved})
        if not saved.get('auto_connect', True):
            return
        preferred = saved.get('transport', 'wifi')
        if preferred not in ('auto', 'usb', 'wifi'):
            preferred = 'auto'
        broker = self.brokers.get(key)
        if broker and getattr(broker.transport,'ended',None):
            broker.failed=broker.transport.ended
        if broker and not broker.failed:
            if self.lan.proxy and self.lan.proxy.key == key: return
            idle = (not broker.owner and not broker.maintenance
                    and key not in self.switching
                    and not any(s['device_id'] == key for s in self.sessions.values()))
            if idle or key not in self.board_links:
                is_usb = getattr(broker.transport, 'native_usb', False)
                # DHCP may have replaced a previously valid hotspot address.
                need_ip = is_usb and (idle or self.devices[key].address in ('', '0.0.0.0'))
                cmds = [b'\x80\x09', b'\x80\x12'] + ([b'\x80\x04'] if need_ip else [])
                try:
                    replies = await broker.submit('connection-health', cmds, 'background')
                    link = decode_link_status(replies[1])
                    if link is not None:
                        self.board_links[key] = link
                    if (idle and link and link.get('alias_supported') and not link['busy_flags']
                            and key in self.lan.credentials and time.monotonic()-self.lan.alias_checked.get(key,-60)>15):
                        with contextlib.suppress(ManagementError,TargetAccessError):
                            await self.lan.sync_alias(key,saved,broker)
                    if (need_ip and len(replies) >= 3
                            and replies[0] == b'\x80\x09\x00' + bytes.fromhex(key)):
                        net = replies[2]
                        if len(net) == 10 and net[:3] == b'\x80\x04\x00' and net[4]:
                            ip = '.'.join(str(b) for b in net[6:10])
                            if ip != '0.0.0.0':
                                self.devices[key].address = ip
                                if saved.get('address') != ip:
                                    saved['address'] = ip
                                    self.state.save()
                except (OSError, TimeoutError, ConnectionError, RuntimeError):
                    pass
            if (preferred == 'auto' and not broker.failed
                    and not getattr(broker.transport, 'native_usb', False)
                    and not broker.owner and not broker.maintenance
                    and key not in self.switching
                    and not any(s['device_id'] == key for s in self.sessions.values())):
                link = self.board_links.get(key)
                usb_paths = None
                if link is not None:
                    usb_maybe_present = link['usb_mounted']
                else:
                    usb_maybe_present = self._usb_interfaces_present()
                    if usb_maybe_present:
                        usb_paths = self._usb_interface_paths()
                        if self._usb_upgrade_failed_paths.get(key) == usb_paths:
                            usb_maybe_present = False
                if usb_maybe_present:
                    try:
                        usb_broker, usb_link = await self._open_broker(key, saved, 'usb')
                        self.brokers[key] = usb_broker
                        if usb_link is not None:
                            self.board_links[key] = usb_link
                        self.connection_errors.pop(key, None)
                        self._usb_upgrade_failed_paths.pop(key, None)
                        await broker.close()
                        broker = usb_broker
                    except (OSError, TimeoutError, ValueError, ConnectionError, RuntimeError):
                        if usb_paths is not None:
                            self._usb_upgrade_failed_paths[key] = usb_paths
        if broker and broker.failed:
            self.link_losses[key] = self.link_losses.get(key, 0) + 1
            for sid, session in list(self.sessions.items()):
                if session['device_id'] == key:
                    await self.close_session(sid)
            await broker.close()
            self.brokers.pop(key, None)
            self.board_links.pop(key, None)
            # A lost active session is terminal. Reconnection never replays writes.
            if getattr(broker.transport,'displaced',False) and key not in self.lan.taking:
                saved['auto_connect']=False
                self.connection_errors[key]=broker.failed
                self.state.save()
                return
            broker = None
        if broker is None:
            if respect_backoff:
                state = self._reconnect_backoff.get(key)
                if state is not None and time.monotonic() < state[1]:
                    return
            candidates = ['usb', 'wifi'] if preferred == 'auto' else [preferred]
            if key in self.lan.taking or key in self.lan.trials: candidates=['wifi']
            errors = []
            for kind in candidates:
                try:
                    fresh, link = await self._open_broker(key, saved, kind)
                    self.brokers[key] = fresh
                    if link is not None:
                        self.board_links[key] = link
                    self.connection_errors.pop(key, None)
                    self.reset_backoff(key)
                    break
                except (OSError, TimeoutError, ValueError, ConnectionError, RuntimeError) as exc:
                    # A missing/busy WinUSB interface must not stop later paired probes.
                    errors.append(f'{kind}: {type(exc).__name__}: {exc}')
            else:
                self.connection_errors[key] = '; '.join(errors)
                failures = (self._reconnect_backoff.get(key, (0, 0.0))[0]) + 1
                delay = min(30.0, 5.0 * (2 ** min(failures - 1, 3)))
                self._reconnect_backoff[key] = (failures, time.monotonic() + delay)

    async def refresh(self, device_id=None, run_discover=True, respect_backoff=False):
        await self._refresh(device_id=device_id, run_discover=run_discover, respect_backoff=respect_backoff)

    async def _refresh(self, device_id=None, run_discover=True, respect_backoff=False):
        await self.management.firmware.expire()
        if run_discover:
            await self._discover_only()
        if device_id is not None:
            keys = [device_id] if device_id in self.state.data['paired'] else []
        else:
            keys = list(self.state.data['paired'].keys())
        if keys:
            await asyncio.gather(*(self._refresh_device(key, respect_backoff=respect_backoff) for key in keys))

    async def _check_usb_hotplug(self):
        if os.name != 'nt' or self.sessions or self.switching:
            return
        try:
            paths = await asyncio.to_thread(self._usb_interface_paths)
        except OSError:
            return
        if paths == self._last_usb_paths:
            return
        self._last_usb_paths = paths
        self.reset_backoff()
        if not paths:
            return
        active_usb = sum(1 for b in self.brokers.values() if not b.failed and getattr(b.transport, 'native_usb', False))
        if len(paths) > active_usb:
            with contextlib.suppress(Exception):
                await self.management.scan_usb()

    async def upkeep(self):
        while not self.stopping.is_set():
            await self._check_usb_hotplug()
            try:
                await self.refresh(respect_backoff=True)
            except Exception as exc:
                self.scan_error = f'{type(exc).__name__}: {exc}'
            for sid, session in list(self.sessions.items()):
                if time.monotonic() - session['seen'] > 30:
                    await self.close_session(sid)
            delay=1 if self.lan.trials or any(
                d.get('auto_connect',True) and k not in self.brokers
                for k,d in self.state.data['paired'].items()) else 3
            try: await asyncio.wait_for(self.stopping.wait(), delay)
            except TimeoutError: pass

    async def close_session(self, sid):
        # Reject new requests before awaiting an in-flight operation's cleanup.
        session=self.sessions.pop(sid,None)
        if not session:return
        session['lost']=True
        if session.get('flash'):session['flash'].cancelled=True
        if session.get('captures'):
            with contextlib.suppress(Exception):await session['captures'].close()
        if session.get('target'):
            with contextlib.suppress(Exception):await session['target'].cleanup()
        broker=self.brokers.get(session['device_id'])
        if broker:
            await broker.release(sid)
            async with self.lan.lease_lock:
                if not any(item['device_id']==session['device_id'] for item in self.sessions.values()):
                    with contextlib.suppress(OSError,ValueError,TargetAccessError):
                        await lease(broker,False)

    async def start(self, api_port=None):
        ports = API_PORT_CANDIDATES if api_port is None else (api_port,)
        for port in ports:
            try:
                self.api = await asyncio.start_server(self.handle_http, '127.0.0.1', port, limit=16384)
                break
            except OSError as error:
                # asyncio may wrap Winsock errors in a new OSError without winerror.
                if (api_port is not None or port == 0 or
                        error.errno not in (errno.EACCES, errno.EADDRINUSE, 10013, 10048)):
                    raise
                logging.warning('Local API port %d unavailable: %s', port, error)
        self.background = asyncio.create_task(self.upkeep())
        self.loop_monitor = asyncio.create_task(monitor_event_loop())
        self.api_port = self.api.sockets[0].getsockname()[1]
        return self.api_port

    def snapshot(self):
        devices = []
        for key, d in self.devices.items():
            paired = key in self.state.data['paired']
            saved = self.state.data['paired'].get(key, {})
            broker = self.brokers.get(key)
            connected = bool(broker and not broker.failed)
            preferred = saved.get('transport', 'wifi') if paired else 'auto'
            if preferred not in ('auto', 'usb', 'wifi'):
                preferred = 'auto'
            active = ('usb' if getattr(broker.transport, 'native_usb', False) else 'wifi') if connected else None
            devices.append(dict(
                d.as_dict(),
                paired=paired,
                alias=saved.get('alias', '') if paired else d.advertised_alias,
                alias_source=('flash' if connected and key in self.lan.alias_checked else 'cache') if paired else 'advertisement',
                discovery_sources=self.lan.sources(key),
                security=('authorized' if key in self.lan.credentials else
                          'pair_required' if secure.modern(d.firmware) else 'legacy'),
                network_trial=key in self.lan.trials,
                connection_error=self.connection_errors.get(key),
                auto_connect=saved.get('auto_connect', True),
                connected=connected,
                packet_size=broker.packet_size if key in self.brokers else None,
                preferred_transport=preferred,
                active_transport=active,
                transport=active or preferred,
                board_link=self.board_links.get(key),
                owner=broker.owner if broker else None,
            ))
        return {'version': __version__, 'api_port': self.api_port,
                'discovery_error': self.scan_error,
                'connection_errors': self.connection_errors, 'devices': devices}

    async def route(self, method, path, body):
        lan_result=await self.lan.route(method,path,body)
        if lan_result is not None: return lan_result
        if self.management.handles(path):return await self.management.route(method,path,body)
        if method=='GET' and path=='/v1/capabilities':
            return {'api_version':{'major':1,'minor':4},'default_clock_hz':4000000,
                'device_management':True,'passive_metrics':True,'probe_firmware_update':True,
                'enhanced_profile':'shared-target-package','target_package':{'version':PACK['packVersion'],'tag':PACK_TAG,'targets':[{'name':t['name'],'aliases':t['aliases'],'profile_id':t['profileId']} for t in PACK['targets']]},'subscription_kinds':['memory_series','memory_snapshot','rtt_stream'],
                'target_commands':['connect','state','read_memory','read_batch','write_memory','halt','run','step','reset','run_to_address','read_register','write_register','set_breakpoint','clear_breakpoint','benchmark_local','measure_swd_clock'],
                'limits':{'fields':32,'pointer_depth':4,'rtt_up_channels':2,'period_min_us':200,'local_frame_max_bytes':384},
                'capture_wire_version':1,'flash_api':True,'flash_profile':'shared-target-sector-images','source_stepping':False,
                'flash_backends':['auto','host','probe'],'flash_verification':{'full_image_required':True,'optional_host_readback':True},
                'time_sync':True,'device_health':True,'memory_overflow_policy':'drop_old_bounded',
                'recording':{'format':'rmlrec','version':1,'strict_gap_detection':True,
                    'scope':'existing subscriptions in one owner session','acknowledged_retransmission':False},
                'validation':'development; native USB and enhanced API have historical F103C8 evidence; OpenOCD TCP, physical NRST and other target families require separate acceptance'}
        if method == 'GET' and path == '/v1/status': return self.snapshot()
        if method == 'GET' and path == '/v1/devices': return self.snapshot()['devices']
        if method=='GET' and path.startswith('/v1/devices/') and path.endswith('/health'):
            parts=path.split('/')
            if len(parts)!=5:raise ValueError('Health route invalid')
            key=parts[3]
            if key not in self.devices and key not in self.state.data['paired']:raise ValueError('Unknown device')
            broker=self.brokers.get(key)
            if not broker or broker.failed:return {'device_id':key,'connected':False,'supported':None,'error':self.connection_errors.get(key)}
            replies=await broker.submit('device-health',
                [b'\x80\x0a',b'\x80\x0b',b'\x80\x0c',b'\x80\x0d']+
                [b'\x80\x0f'+bytes([page]) for page in range(4)],'background')
            return dict(decode_health(replies[0]),performance=decode_performance(replies[1]),
                read_deadline_recovery=decode_read_recovery(replies[2]),
                read_fault_recovery=decode_fault_recovery(replies[3]),
                capture_stream=decode_stream_diagnostics(replies[4:]),device_id=key,connected=True)
        if method=='POST' and path=='/v1/transport':
            key,mode=body.get('device_id'),body.get('transport')
            connect=body.get('connect',True)
            if type(connect) is not bool:
                raise ManagementError('connect 参数必须为布尔值')
            if mode not in ('auto','usb','wifi') or key not in self.state.data['paired']:
                raise ManagementError('请选择已配对设备，且传输模式需为 auto、usb 或 wifi')
            need_discover = False
            async with self.device_lock(key):
                if key in self.management.firmware.uploads: raise FirmwareError('设备正在升级固件，请先完成或取消升级')
                self.management.idle(key)
                self.switching.add(key)
                try:
                    broker=self.brokers.get(key)
                    saved=self.state.data['paired'][key]
                    if mode=='wifi' and broker and not broker.failed and getattr(broker.transport,'native_usb',False):
                        await self._ensure_board_wifi_enabled(key,saved,broker)
                    conflict=(broker is not None) and (
                        not connect or broker.failed or
                        (mode=='wifi' and getattr(broker.transport,'native_usb',False)) or
                        (mode=='usb' and not getattr(broker.transport,'native_usb',False))
                    )
                    if conflict:
                        self.brokers.pop(key,None);self.board_links.pop(key,None)
                        await broker.close()
                    saved['transport']=mode
                    saved['auto_connect']=connect
                    self.state.save()
                    self.reset_backoff(key)
                    if connect:
                        await self._refresh_device_locked(key, respect_backoff=False)
                        current_after = self.brokers.get(key)
                        if not (current_after and not current_after.failed) and mode in ('auto', 'wifi'):
                            need_discover = True
                    else:
                        self.connection_errors.pop(key,None)
                finally:self.switching.discard(key)
            if need_discover:
                await self._discover_only()
                async with self.device_lock(key):
                    if key in self.state.data['paired'] and self.state.data['paired'][key].get('auto_connect', True):
                        self.switching.add(key)
                        try:
                            self.reset_backoff(key)
                            await self._refresh_device_locked(key, respect_backoff=False)
                        finally:
                            self.switching.discard(key)
            current=self.brokers.get(key)
            connected=bool(current and not current.failed)
            active=('usb' if getattr(current.transport,'native_usb',False) else 'wifi') if connected else None
            return {'device_id':key,'transport':active or mode,'preferred_transport':mode,
                    'active_transport':active,'connected':connected,
                    'connection_error':self.connection_errors.get(key),
                    'board_link':self.board_links.get(key)}
        if method=='POST' and path.startswith('/v1/devices/') and path.endswith('/time-sync'):
            parts=path.split('/')
            if len(parts)!=5:raise ValueError('Clock sync route invalid')
            broker=self.brokers.get(parts[3])
            if not broker or broker.failed:raise ConnectionError('Device offline')
            return await self.clock_sync.measure(broker,body.get('samples',8))
        if method == 'POST' and path == '/v1/pair':
            key = body.get('device_id')
            if key not in self.devices: raise ValueError('Choose a discovered device_id')
            return await self.lan.pair(key)
        if method == 'POST' and path == '/v1/sessions':
            if len(self.sessions)>=64:raise asyncio.QueueFull()
            key = body.get('device_id')
            async with self.lan.lease_lock:
                if key in self.switching or key in self.lan.trials or key in self.lan.pending: raise ConnectionError('Device transport is changing')
                if key not in self.brokers or self.brokers[key].failed: raise ConnectionError('Device offline')
                if self.device_lock(key).locked() and getattr(self.brokers[key].transport, 'auth', None):
                    raise TargetAccessError('设备管理操作正在进行','TargetBusy')
                sid = 'api-' + uuid.uuid4().hex
                first=not any(item['device_id']==key for item in self.sessions.values())
                self.sessions[sid] = {'device_id': key, 'seen': time.monotonic(), 'lost': False}
                try:
                    if first: await lease(self.brokers[key], True)
                except BaseException:
                    self.sessions.pop(sid,None)
                    raise
            return {'session_id': sid, 'heartbeat_seconds': 5, 'expiry_seconds': 30,
                    'packet_size': self.brokers[key].packet_size}
        parts = path.split('/')
        if len(parts) in (4, 5, 6) and parts[1:3] == ['v1', 'sessions']:
            sid = parts[3]
            session = self.sessions.get(sid)
            if not session or session['lost']: raise ConnectionError('Session closed/lost; acquire a new session')
            broker = self.brokers[session['device_id']]
            session['seen'] = time.monotonic()
            if method == 'DELETE' and len(parts) == 4:
                await self.close_session(sid); return {'closed': True}
            if method == 'POST' and len(parts) == 5 and parts[4] == 'heartbeat':
                if session.get('captures'): await session['captures'].heartbeat()
                return {'alive': True}
            if method == 'POST' and len(parts) == 5 and parts[4] == 'abort': return {'accepted': await broker.abort(sid)}
            if len(parts)>=5 and parts[4] in ('target','subscriptions','events','flash','recordings'):
                if session.get('flash') and session['flash'].busy and parts[4]!='flash':
                    raise ValueError('Flash operation owns the target; query Flash status or cancel')
                if 'target' not in session:
                    session['target']=TargetEngine(broker,sid)
                    session['captures']=Subscriptions(session['target'])
                target,captures=session['target'],session['captures']
                if parts[4]=='recordings':
                    if len(parts)==5 and method=='POST':return await captures.start_recording(self.state.directory/'recordings',body)
                    if len(parts)==5 and method=='GET':return [captures.recording.status()] if captures.recording else []
                    if len(parts)==6:
                        recording=captures.recording
                        if not recording or recording.id!=parts[5]:raise ValueError('Unknown recording')
                        if method=='GET':return recording.status()
                        if method=='POST' and body.get('action')=='stop':return await recording.stop()
                if parts[4]=='flash' and len(parts)==5:
                    flash=session.setdefault('flash',FlashProgrammer(target))
                    if method=='GET':return dict(flash.progress,busy=flash.busy)
                    if method=='POST':
                        if body.get('action')=='cancel':
                            return flash.cancel()
                        if body.get('action')=='commit':
                            async def stop_captures():
                                await captures.close()
                                replacement=Subscriptions(target)
                                # Local stream cursors belong to the owner
                                # session, not a single board capture generation.
                                replacement.next_sequence=captures.next_sequence
                                replacement.host_dropped=captures.host_dropped+len(captures.records)
                                session['captures']=replacement
                            try:return await flash.commit(before_commit=stop_captures)
                            except Exception as error:
                                if flash.progress['phase'] in ('failed','cancelled'):
                                    raise FlashJobError(error,flash.progress) from error
                                raise
                        return flash.stage(body)
                if method=='POST' and len(parts)==5 and parts[4]=='target':
                    if body.get('command') in ('halt','step','reset','run_to_address'):await captures.target_halted()
                    result=await target.execute(body.get('command'),body)
                    if body.get('command')=='run':await captures.target_running()
                    return result
                if method=='POST' and len(parts)==5 and parts[4]=='subscriptions': return await captures.create(body)
                if method=='POST' and len(parts)==5 and parts[4]=='events':
                    return await captures.poll(body.get('after',-1),body.get('limit',128),body.get('wait_ms',1000))
                if len(parts)==6 and parts[4]=='subscriptions':
                    sub=int(parts[5])
                    if method=='DELETE': return await captures.delete(sub)
                    if method=='GET': return await captures.action(sub,'status')
                    if method=='POST': return await captures.action(sub,body.get('action'))
            if method == 'POST' and len(parts) == 5 and parts[4] == 'dap':
                if session.get('target') and session['target'].connected:
                    raise ValueError('Enhanced session uses high-level target API and control barriers')
                values = body.get('packets')
                if not isinstance(values, list) or not 1 <= len(values) <= 8 or any(not isinstance(v, str) or len(v) > broker.packet_size*2 for v in values):
                    raise ValueError('packets must be 1..8 hex strings within negotiated capacity')
                packets = [bytes.fromhex(v) for v in values]
                if any(len(p)>1 and p[0]==0x80 and p[1] in (2,3,5,8,*range(0x13,0x1c)) for p in packets):
                    raise ValueError('Use the dedicated device management API')
                responses = await broker.submit(sid, packets, body.get('priority','control'))
                return {'responses': [r.hex() for r in responses]}
        if method == 'POST' and path == '/v1/web/ticket':
            return self.web.mint_ticket()
        if method == 'POST' and path == '/v1/shutdown':
            if self.management.firmware.uploads: raise FirmwareError('固件升级尚未完成，请先完成或取消升级')
            self.stopping.set(); return {'stopping': True}
        raise ValueError('Unsupported local API route')

    async def handle_http(self, reader, writer):
        sock = writer.get_extra_info('socket')
        if sock is not None:
            with contextlib.suppress(OSError, AttributeError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        requests_served = 0
        try:
            while not writer.is_closing() and not self.stopping.is_set() and requests_served < 500:
                code, response = 500, {'error': 'request_failed'}
                streaming = False
                keep_alive = False
                idle_timeout = 3 if requests_served == 0 else 15
                try:
                    if requests_served == 0:
                        header = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), idle_timeout)
                    else:
                        read_task = asyncio.create_task(reader.readuntil(b'\r\n\r\n'))
                        stop_task = asyncio.create_task(self.stopping.wait())
                        try:
                            done, pending = await asyncio.wait(
                                (read_task, stop_task),
                                timeout=idle_timeout,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            for task in pending:
                                task.cancel()
                            if pending:
                                await asyncio.gather(*pending, return_exceptions=True)
                            if read_task not in done:
                                return
                            header = read_task.result()
                        except BaseException:
                            for task in (read_task, stop_task):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(read_task, stop_task, return_exceptions=True)
                            raise
                except (asyncio.IncompleteReadError, TimeoutError, ConnectionError, OSError):
                    return
                requests_served += 1
                try:
                    if len(header) > 16384: raise ValueError('HTTP header limit')
                    lines = header.decode('ascii').split('\r\n')
                    method, path, version = lines[0].split(' ')
                    headers = {}
                    for line in lines[1:]:
                        if not line: continue
                        name, value = line.split(':', 1)
                        name = name.strip().lower()
                        if name in headers: raise ValueError('Duplicate HTTP header')
                        headers[name] = value.strip()
                    keep_alive = headers.get('connection', '').lower() == 'keep-alive'
                    route_path, _, query = path.partition('?')
                    if not route_path.startswith('/v1/'):
                        if 'transfer-encoding' in headers:
                            code, response, keep_alive = 403, {'error': 'browser_or_chunked_request_denied'}, False
                        else:
                            length = int(headers.get('content-length', 0))
                            if not 0 <= length <= MAX_PACKET_SIZE * PACKET_COUNT * 2 + 1024:
                                raise ValueError('HTTP body limit')
                            data = await asyncio.wait_for(reader.readexactly(length), 3) if length else b''
                            w_code, w_ctype, w_body, w_headers = await self.web.handle_http(method, path, headers, data)
                            if w_code >= 400 or self.stopping.is_set() or requests_served >= 500:
                                keep_alive = False
                            conn_header = 'Connection: keep-alive\r\nKeep-Alive: timeout=15, max=500' if keep_alive else 'Connection: close'
                            extra = ''.join(f'{k}: {v}\r\n' for k, v in w_headers)
                            head = (
                                f'HTTP/1.1 {w_code} Result\r\n'
                                f'Content-Type: {w_ctype}\r\n'
                                f'Content-Length: {len(w_body)}\r\n'
                                f'{extra}'
                                f'{conn_header}\r\n\r\n'
                            ).encode('ascii')
                            writer.write(head + w_body)
                            try:
                                await asyncio.wait_for(writer.drain(), 3)
                            except (OSError, TimeoutError):
                                return
                            if not keep_alive:
                                return
                            continue
                    elif 'origin' in headers or 'transfer-encoding' in headers:
                        code, response, keep_alive = 403, {'error': 'browser_or_chunked_request_denied'}, False
                    elif not hmac.compare_digest(headers.get('authorization', ''), 'Bearer ' + self.state.data['token']):
                        code, response, keep_alive = 401, {'error': 'authentication_required'}, False
                    else:
                        length = int(headers.get('content-length', 0))
                        if not 0 <= length <= MAX_PACKET_SIZE * PACKET_COUNT * 2 + 1024: raise ValueError('HTTP body limit')
                        data = await asyncio.wait_for(reader.readexactly(length), 3)
                        body = json.loads(data) if data else {}
                        if not isinstance(body, dict): raise ValueError('Expected JSON object')
                        if method=='GET' and route_path.startswith('/v1/sessions/') and route_path.endswith('/stream'):
                            parts=route_path.split('/')
                            if len(parts)!=5: raise ValueError('Stream path invalid')
                            session=self.sessions.get(parts[3])
                            if not session or session['lost'] or not session.get('captures'): raise ConnectionError('Capture session unavailable')
                            values=parse_qs(query,strict_parsing=True)
                            if set(values)-{'after'} or len(values.get('after',[]))>1:raise ValueError('Invalid stream cursor')
                            cursor=int(values.get('after',['-1'])[0])
                            if not -1<=cursor<2**63:raise ValueError('Stream cursor range')
                            streaming=True
                            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/vnd.rmlink.stream\r\nTransfer-Encoding: chunked\r\nCache-Control: no-store\r\n\r\n')
                            while not writer.is_closing() and not self.stopping.is_set() and self.sessions.get(parts[3]) is session and not session['lost']:
                                rows=await session['captures'].read(cursor,128,1000)
                                if rows['error']: break
                                payload=b''.join(struct.pack('<QI',seq,len(frame))+frame for seq,frame in rows['records'])
                                if not payload:
                                    payload=struct.pack('<QI',max(0,cursor),0) # transport keepalive, no synthetic sample
                                if payload:
                                    writer.write(f'{len(payload):x}\r\n'.encode()+payload+b'\r\n')
                                    await asyncio.wait_for(writer.drain(),3)
                                    cursor=rows['cursor']
                            writer.write(b'0\r\n\r\n')
                            await writer.drain()
                            return
                        response = await self.route(method, path, body); code = 200
                        if method == 'POST' and route_path == '/v1/shutdown':
                            keep_alive = False
                except FlashJobError as exc:
                    code,response=exc.status,{'error':str(exc)[:400],
                        'code':'FlashCancelled' if exc.progress['phase']=='cancelled' else 'FlashFailed',
                        'progress':exc.progress,'write_completion_may_be_unknown':exc.progress.get('write_completion_may_be_unknown',False)}
                except (ManagementError, FirmwareError) as exc:
                    code,response=400,{'error':str(exc),'code':'InvalidManagementRequest'}
                except (ValueError, UnicodeError, json.JSONDecodeError, asyncio.LimitOverrunError):
                    code, response, keep_alive = 400, {'error': 'invalid_request'}, False
                except asyncio.QueueFull: code, response = 429, {'error': 'request_queue_full'}
                except TargetAccessError as exc:
                    busy=exc.code=='TargetBusy'
                    controlled=busy or exc.code in ('NoFreeBreakpoint','StartupEntryNotReached','StartupTimeout')
                    code,response=409 if controlled else 503,{'error':str(exc)[:400],'code':exc.code,'completed_operations':exc.completed,
                        'completed_bytes':getattr(exc,'completed_bytes',None),
                        'write_completion_may_be_unknown':not controlled}
                except (OSError, ConnectionError, TimeoutError) as exc:
                    code, response = 503, {'error': str(exc)[:400], 'write_completion_may_be_unknown': True}
                except asyncio.IncompleteReadError:
                    return
                except Exception as exc: code, response, keep_alive = 500, {'error': type(exc).__name__}, False
                if streaming or writer.is_closing():
                    return
                if self.stopping.is_set() or requests_served >= 500:
                    keep_alive = False
                body_bytes = json.dumps(response, ensure_ascii=True).encode()
                conn_header = 'Connection: keep-alive\r\nKeep-Alive: timeout=15, max=500' if keep_alive else 'Connection: close'
                writer.write(f'HTTP/1.1 {code} Result\r\nContent-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n{conn_header}\r\nCache-Control: no-store\r\n\r\n'.encode() + body_bytes)
                try:
                    await asyncio.wait_for(writer.drain(), 3)
                except (OSError, TimeoutError):
                    return
                if not keep_alive:
                    return
        finally:
            if not writer.is_closing():
                writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def close(self):
        self.stopping.set()
        await self.web.close()
        await self.lan.close()
        if self.loop_monitor:self.loop_monitor.cancel();await asyncio.gather(self.loop_monitor,return_exceptions=True)
        if self.background: self.background.cancel(); await asyncio.gather(self.background, return_exceptions=True)
        for sid in list(self.sessions):await self.close_session(sid)
        for broker in self.brokers.values(): await broker.close()
        if self.api: self.api.close(); await self.api.wait_closed()
