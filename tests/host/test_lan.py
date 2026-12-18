"""Local protocol integration. Never touch real connector state or a physical target."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from rmlink_connector import secure, discovery, lan
from rmlink_connector.service import Connector
from rmlink_connector.state import State
from rmlink_connector.transport import TcpTransport
from rmlink_connector.cli import parser
from rmlink_connector.management import ManagementError

ID='b81f3fc30470'


def probe(port=3241):
    return discovery.Device(ID,'rmlink-c30470.local','127.0.0.1',port,'0.4.0','实验室','idle')


class Management(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.c=Connector(State(self.tmp.name))
        self.c.devices[ID]=probe()

    async def asyncTearDown(self):
        await self.c.close()
        self.tmp.cleanup()

    async def test_bounded_lan_ip_and_txt(self):
        for address in ('::1','127.0.0.1','0.0.0.0','224.0.0.251','8.8.8.8','localhost','255.255.255.255'):
            with self.assertRaises(ValueError): discovery.local_address(address)
        name=b'\x03abc\x05local\0'
        entries=[b'id='+ID.encode(), b'alias='+('实验室').encode(),b'fw=0.4.0',b'proto=2',b'auth=1',b'state=busy']
        payload=b''.join(bytes([len(v)])+v for v in entries)
        packet=struct.pack('>6H',0,0x8400,0,1,0,0)+name+struct.pack('>HHIH',16,1,60,len(payload))+payload
        txt=discovery.parse_dns(packet)[0][2]
        found=discovery.txt_device(txt,probe().hostname,'192.168.50.2',3241)
        self.assertEqual(found.advertised_alias,'实验室')
        self.assertEqual(found.availability,'busy')
        self.assertIsNone(discovery.txt_device(txt,'rmlink-abcdef.local','192.168.50.2',3241))
        with self.assertRaises(ValueError): discovery.parse_dns(packet[:-1])

    async def test_mdns_cannot_write_trusted_cache(self):
        saved=self.c.state.data['paired'][ID]=dict(probe().identity(),alias='本机')
        other=probe()
        other.address='192.168.88.1'
        self.c.lan.credentials[ID]={'pin':'ab'*32}
        with patch('rmlink_connector.service.discover',AsyncMock(return_value={ID:other})):
            await self.c._discover_only()
        self.assertEqual(saved['address'],'127.0.0.1')
        self.assertEqual(self.c.snapshot()['devices'][0]['alias'],'本机')
        self.c.lan.seen[ID]['mdns']-=16
        self.c.lan.expire()
        self.assertIn(ID,self.c.devices)
        del self.c.state.data['paired'][ID]
        self.c.lan.expire()
        self.assertNotIn(ID,self.c.devices)

    async def test_no_legacy_fallback(self):
        saved=probe().identity()
        with patch('rmlink_connector.transport.asyncio.open_connection') as connect:
            with self.assertRaises(ConnectionError): await self.c._open_broker(ID,saved,'wifi')
            connect.assert_not_called()

    async def test_pair_request_can_be_cancelled_immediately(self):
        from unittest.mock import Mock
        reader = asyncio.StreamReader()
        writer = Mock(wait_closed=AsyncMock())
        pairing = AsyncMock(return_value=(reader, writer, ['蓝'] * 10, {'protected': 'private'}))
        with patch.object(secure, 'start_pair', pairing):
            initial = await self.c.lan.pair(ID)
            duplicate = await self.c.lan.pair(ID)
            self.assertEqual(initial, duplicate)
            pairing.assert_awaited_once()
            self.assertNotIn('private', json.dumps(initial))
            path = '/v1/pair/' + initial['request_id']
            cancelled = await self.c.lan.route('DELETE', path, {})
            self.assertEqual(cancelled['state'], 'cancelled')
            self.assertEqual(await self.c.lan.route('GET', path, {}), cancelled)
            writer.close.assert_called_once()
        self.assertNotIn(ID, self.c.lan.pending)
        self.assertNotIn(ID, self.c.lan.credentials)
        self.assertNotIn(ID, self.c.state.data['paired'])

    async def test_trial_confirmation_requires_new_authenticated_broker(self):
        from types import SimpleNamespace
        previous = SimpleNamespace(transport=SimpleNamespace(auth=True))
        new = SimpleNamespace(transport=SimpleNamespace(auth=True))
        usb = SimpleNamespace(transport=SimpleNamespace(native_usb=True))
        trial = b'12345678'
        self.c.lan.trials[ID] = (trial, float('inf'), previous)
        with patch.object(lan, 'write', AsyncMock()) as write:
            await self.c.lan.confirm(ID, previous)
            await self.c.lan.confirm(ID, usb)
            write.assert_not_awaited()
            await self.c.lan.confirm(ID, new)
            await self.c.lan.confirm(ID, new)
            write.assert_awaited_once_with(new, 0x17, b'\x06' + trial, (6,))
            self.c.lan.trials[ID] = (trial, -1, previous)
            await self.c.lan.confirm(ID, new)
            self.assertEqual(write.await_count, 1)
            self.assertNotIn(ID, self.c.lan.trials)

    async def test_usb_refresh_replaces_stale_hotspot_ip(self):
        from types import SimpleNamespace
        saved = self.c.state.data['paired'][ID] = dict(probe().identity(), transport='auto')
        submit = AsyncMock(return_value=[b'\x80\x09\0'+bytes.fromhex(ID), b'\xff',
                                         b'\x80\x04\0\1\1\0\xc0\xa8\1\x66'])
        self.c.brokers[ID] = SimpleNamespace(transport=SimpleNamespace(native_usb=True),
            failed=False, owner=None, maintenance=None, submit=submit, close=AsyncMock())
        await self.c._refresh_device(ID)
        self.assertEqual(saved['address'], '192.168.1.102')
        self.assertEqual(self.c.devices[ID].address, saved['address'])
        self.assertEqual(submit.await_args.args[1][-1], b'\x80\x04')

    async def test_alias_fragments_migrate_clear_and_cache(self):
        class Fake:
            name=None
            writes=0
            async def submit(self,source,packets,priority):
                self_source=source
                assert self_source=='lan-management'
                p=packets[0]
                assert len(p)<=64
                if p[1]==20:
                    value=self.name or b''
                    return [p[:2]+bytes([0,int(self.name is not None),len(value)])+value[p[2]:p[2]+56]]
                if not p[4]: self.data=b''
                assert len(self.data)==p[4]
                self.data+=p[7:]
                if not p[6]:
                    self.writes+=1
                    self.name=self.data[1:]
                return [p[:2]+b'\0']
        b=Fake()
        saved={'alias':'🌳'*32}
        await self.c.lan.sync_alias(ID,saved,b)
        self.assertEqual(b.name,saved['alias'].encode())
        await self.c.lan.sync_alias(ID,saved,b,'')
        saved['alias']='old'
        await self.c.lan.sync_alias(ID,saved,b)
        self.assertEqual(saved['alias'],'')
        self.assertEqual(b.writes,2)
        for name in ['a'*33,'\x1b[2J','\u0085']:
            with self.assertRaises(ManagementError): lan.checked_alias(name)

    def test_cli_and_password_bounds(self):
        for args in ('devices --ip 192.168.1.20','connect --takeover','wifi list',
                     'wifi add --ssid lab --password-stdin','wifi priority --ssid lab --position 2',
                     'wifi edit --ssid lab --open-network','wifi switch --ssid lab','wifi remove --ssid lab',
                     'config alias --clear','peers list','peers revoke 1122334455667788','openocd'):
            self.assertTrue(parser().parse_args(args.split()+['--json']).json)
        for args in (dict(action='edit',password='1234567'),dict(action='add',password='x'*64),
                     dict(action='priority',position=9),dict(action='switch',password='password')):
            with self.assertRaises(ManagementError): lan.profile_request(dict(ssid='实验室',**args))

    async def test_proxy_rejects_vendor_and_forwards_dap(self):
        class Fake:
            packet_size=64
            transport=None
            async def release(self,sid): pass
            async def submit(self,sid,packets):
                assert packets==[b'\x00\xff']
                return [b'\0\2\x40\0']
        proxy=lan.Proxy(self.c.lan,ID,Fake())
        self.c.lan.proxy=proxy
        real=asyncio.start_server
        with patch('asyncio.start_server',lambda fn,host,port,**kw: real(fn,host,0,**kw)):
            await proxy.start()
        port=proxy.server.sockets[0].getsockname()[1]
        self.assertIn(ID,self.c.switching)
        reader,writer=await asyncio.open_connection('127.0.0.1',port)
        for p,answer in [(b'\x80\x19',b'\xff'),(b'\0\xff',b'\0\2\x40\0')]:
            writer.write(struct.pack('<4sHBB',b'DAP\0',len(p),1,0)+p)
            await writer.drain()
            self.assertEqual((await reader.readexactly(8))[:4],b'DAP\0')
            self.assertEqual(await reader.readexactly(len(answer)),answer)
        await secure.close(writer)
        for _ in range(50):
            if ID not in self.c.switching: break
            await asyncio.sleep(.01)
        self.assertNotIn(ID,self.c.switching)


@unittest.skipUnless(shutil.which('openssl') and os.name=='nt','Windows DPAPI and OpenSSL required')
class RealTLS(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        path=Path(self.tmp.name)
        key,cert=path/'key.pem',path/'cert.pem'
        subprocess.run(['openssl','req','-config',os.devnull,'-new','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256',
                        '-x509','-nodes','-subj','/CN=RMLink','-days','1','-keyout',str(key),'-out',str(cert)],
                       check=True,stdout=subprocess.DEVNULL)
        self.pin=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert,key)
        self.server=await asyncio.start_server(self.handle,'127.0.0.1',0,ssl=ctx)
        self.device=probe(self.server.sockets[0].getsockname()[1])
        self.errors=[]
        self.received=[]
        self.accept=asyncio.Event()

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        self.tmp.cleanup()
        self.assertFalse(self.errors,self.errors)

    async def handle(self,r,w):
        try:
            hello=b'RML2'+bytes.fromhex(ID)+bytes([0,4,0,0,0])
            w.write(hello)
            op=await r.read(1)
            if not op: return
            self.received.append(op)
            if op==b'P':
                binding=w.get_extra_info('ssl_object').get_channel_binding('tls-unique')
                self.verifier=await r.readexactly(32)
                commit=await r.readexactly(32)
                salt=os.urandom(32)
                w.write(b'N'+salt)
                reveal=await r.readexactly(32)
                self.assertEqual(commit,hashlib.sha256(binding+bytes.fromhex(self.pin+ID)+self.verifier+reveal).digest())
                d=hashlib.sha256(commit+salt+reveal).digest()
                self.colors=['红绿蓝黄'[(d[i//4]>>(2*(i%4)))&3] for i in range(10)]
                w.write(b'W')
                await self.accept.wait()
                w.write(b'K')
            elif op in (b'A',b'T'):
                if hashlib.sha256(await r.readexactly(32)).digest()!=self.verifier:
                    w.write(b'D')
                    return
                w.write(b'K')
                await r.readexactly(10)
                w.write(b'DAP\0\x04\0\x02\0\0\x02\0\x02')
                if op==b'T': w.write(b'TAKE\0\0\0\0')
                await r.read()
        except (ConnectionError,asyncio.IncompleteReadError): pass
        except Exception as exc: self.errors.append(exc)
        finally: await secure.close(w)

    async def test_pair_then_pin_and_takeover(self):
        r,w,colors,cred=await secure.start_pair(self.device)
        self.assertEqual(colors,self.colors)
        self.assertEqual(cred['pin'],self.pin)
        self.accept.set()
        await secure.reply(r)
        await secure.close(w)
        self.assertNotIn(secure.secret(ID,cred).hex(),json.dumps(cred))
        t=TcpTransport('127.0.0.1',self.device.port)
        t.auth=(ID,cred,True)
        await t.connect()
        self.assertEqual(t.packet_size,512)
        with self.assertRaises(ConnectionError): await t.receive()
        self.assertTrue(t.displaced)
        await t.close()
        with self.assertRaises(ConnectionError):
            await secure.connect('127.0.0.1',self.device.port,ID,dict(cred,pin='00'*32))
        self.assertEqual(self.received,[b'P',b'T'])
        bad=secure.new_credential(ID,bytes.fromhex(self.pin),os.urandom(32))
        with self.assertRaises(ConnectionError): await secure.connect('127.0.0.1',self.device.port,ID,bad)
