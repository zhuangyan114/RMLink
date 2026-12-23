"""Host integration against an independent probe upload/job oracle."""
import asyncio
import hashlib
import math
import struct
import unittest
import zlib
from test_flash_service import AlgorithmTarget,upload
from rmlink_connector.flash import FlashProgrammer,FlashJobError
from rmlink_connector.target_pack import resolve_target


class ProbeTarget(AlgorithmTarget):
    capture_features=32;source='test-owner'
    def __init__(self,capacity=512):
        super().__init__();self.packet_size=capacity;self.broker=self;self.packet_count=0
        self.commits=0;self.cancel_calls=0;self.chunk_groups=[];self.steps=[];self.operation=0
        self.upload_bad_ack=False;self.lost_commit_response=False;self.swd_failure=False
        self.commit_received=asyncio.Event()
        self.finish_before_cancel=False
        self.out_of_memory=False;self.mass_feature=False
        self.recovery_feature=False;self.recovery_queries=0;self.bad_recovery=False
    async def submit(self,source,packets,priority):
        assert source==self.source and priority=='control' and 1<=len(packets)<=8
        self.chunk_groups.append(len(packets));return [await self.packet(p) for p in packets]
    async def packet(self,p,priority='control'):
        assert p[0]==0x82;sub=p[1];reply=bytes([0x82,sub,0])
        if sub==0:return reply+struct.pack('<BBIHHB',1,1,65536,1024,self.packet_size-16,
            (15 if self.mass_feature else 7)|(32 if self.recovery_feature else 0))
        operation=int.from_bytes(p[2:6],'little')
        if sub==1:
            if self.out_of_memory:return b'\x82\x01\x04'
            self.operation=operation;self.address,self.length=struct.unpack_from('<II',p,6)
            self.expected=p[14:46];self.staged=bytearray();self.steps=[1]
        else:assert operation==self.operation
        if sub==2:
            op,offset,n,crc=struct.unpack_from('<IIHI',p,2);data=p[16:]
            assert len(data)==n and n<=self.packet_size-16 and len(self.staged)==offset and zlib.crc32(data)==crc
            self.staged.extend(data)
            return b'\x82\x02\x05' if self.upload_bad_ack else reply+struct.pack('<I',len(self.staged))
        if sub==3:
            assert len(self.staged)==self.length and hashlib.sha256(self.staged).digest()==self.expected
            self.steps=[2]
        if sub==4:
            assert self.steps==[2];self.commits+=1;self.commit_received.set()
            self.steps=[3,4,5,6,7,8,9,10] if not self.swd_failure else [5,11]
            if self.lost_commit_response:raise ConnectionError('Lost commit acknowledgement')
        if sub==6:
            self.cancel_calls+=1
            if self.finish_before_cancel:self.steps=[10];return b'\x82\x06\x03'
            self.steps=[12]
        if sub==5:
            state=self.steps.pop(0) if len(self.steps)>1 else self.steps[0]
            if state==10:self.flash[self.address-0x08000000:self.address-0x08000000+self.length]=self.staged
            error=8 if state==11 else 11 if state==12 else 0
            flags=3 if state==10 else int(self.commits>0)
            return reply+struct.pack('<BBBIIIIIIIQI',state,error,flags,self.operation,self.address,self.length,
                len(self.staged),self.length//1024 if state>=6 else 0,
                self.length if state>=7 and state not in (11,12) else 0,self.length if state==10 else 0,100000,0)
        if sub==9:return reply+struct.pack('<QQQQQQQ',1000,1000,1000,20000,10000,500,30000)
        if sub==10:
            self.recovery_queries+=1
            return reply+struct.pack('<BBBB7IQ',1,2,2,1,8000000,4000000,2,0x20003c00,
                self.address+self.length if self.bad_recovery else self.address,self.length,3,1234)
        return reply


class PipelineProbe(ProbeTarget):
    def __init__(self,capacity=512):
        super().__init__(capacity)
        self.starts=0;self.seals=[];self.finished_upload=False;self.cancel_on_batch=None

    async def packet(self,p,priority='control'):
        sub=p[1]
        if sub==0:
            return b'\x82\x00\x00'+struct.pack('<BBIHHB',1,1,65536,1024,self.packet_size-16,7|64)
        if sub in (11,12):
            assert int.from_bytes(p[2:6],'little')==self.operation
            if sub==11:
                assert not self.staged and not self.starts and len(p)==6
                self.starts+=1;self.commits+=1;self.steps=[5]
                if self.lost_commit_response:raise ConnectionError('Lost pipeline acknowledgement')
            else:
                offset=len(self.seals)*1024
                assert self.starts and len(self.staged)==offset+1024<self.length
                assert struct.unpack_from('<I',p,6)[0]==offset
                assert p[10:]==hashlib.sha256(self.staged[offset:]).digest()
                self.seals.append(len(self.staged))
            return bytes([0x82,sub,0])
        assert sub!=4
        if sub==2:
            assert self.starts and not self.finished_upload
            if self.cancel_on_batch:self.cancel_on_batch()
        reply=await super().packet(p,priority)
        if sub==3:
            self.finished_upload=True;self.steps=[8,10]
        return reply


def stage_pipeline(f,data):
    f.stage(dict(action='begin',byte_length=len(data),sha256=hashlib.sha256(data).hexdigest(),sector_pipeline=True))
    for at in range(0,len(data),4096):
        f.stage(dict(action='chunk',offset=at,data=data[at:at+4096].hex()))


class BufferedFlashTests(unittest.IsolatedAsyncioTestCase):
    async def test_incremental_offsets_and_wire_counts_across_skipped_sectors(self):
        target=PipelineProbe(64);target.profile=resolve_target('STM32F407IG')
        f=FlashProgrammer(target)
        stage_pipeline(f,b'a'*262144)
        sectors=target.profile['sectors'][:6]
        changed=[sectors[1],sectors[4]]
        frames=list(f.upload_frames(123,48,True,changed))
        self.assertEqual(frames[-1][2],81920)
        self.assertEqual([struct.unpack_from('<I',p,6)[0] for p,ack,n in frames if p[1]==12],[16384])
        for p,ack,n in frames:
            if p[1]!=2:continue
            offset=struct.unpack_from('<I',p,6)[0]
            self.assertTrue(16384<=offset<32768 or 65536<=offset<131072)
            self.assertEqual(struct.unpack_from('<I',ack,3)[0],offset+len(p)-16)
        self.assertEqual(list(f.upload_frames(123,48,True,[])),[])

    async def test_incremental_identical_and_invalid_plan_never_send_image(self):
        class CompareProbe(ProbeTarget):
            async def packet(self,p,priority='control'):
                sub=p[1]
                if sub==0:return (await super().packet(p))[:-1]+bytes([7|64|128])
                if sub==13:
                    assert p[10:]==hashlib.sha256(b'a'*1024).digest()
                    self.offsets.append(struct.unpack_from('<I',p,6)[0])
                if sub==14:self.steps=[14,15]
                if sub==15:return b'\x82\x0f\0'+struct.pack('<IB32sQ',self.operation,3,self.mask,123)
                if sub==11:
                    assert p[6:]==bytes(32)
                    self.starts+=1;self.steps=[10]
                assert sub not in (2,3,4,12)
                if sub==5:
                    state=self.steps.pop(0) if len(self.steps)>1 else self.steps[0]
                    done=state==10
                    return b'\x82\x05\0'+struct.pack('<BBBIIIIIIIQI',state,0,2 if done else 0,self.operation,
                        self.address,self.length,0,0,0,self.length if done else 0,1000,0)
                return await super().packet(p,priority)
        for invalid in (False,True):
            target=CompareProbe();target.offsets=[];target.starts=0;target.mask=bytes([8 if invalid else 0])
            f=FlashProgrammer(target)
            data=b'a'*3072
            f.stage(dict(action='begin',byte_length=len(data),sha256=hashlib.sha256(data).hexdigest(),skip_unchanged=True))
            f.stage(dict(action='chunk',offset=0,data=data.hex()))
            if invalid:
                with self.assertRaisesRegex(ValueError,'sector plan'):await f.commit()
                self.assertEqual(target.starts,0);self.assertEqual(target.cancel_calls,1)
            else:
                r=await f.commit()
                self.assertEqual(r['verification'],'probe_sha256')
                self.assertEqual(r['upload_packets'],0);self.assertEqual(r['skipped_sectors'],3)
                self.assertEqual(target.starts,1)
            self.assertEqual(target.offsets,[0,1024,2048])

    async def test_incremental_falls_back_to_supported_pipeline_before_start(self):
        target=PipelineProbe();f=FlashProgrammer(target)
        data=b'a'*2048
        f.stage(dict(action='begin',byte_length=len(data),sha256=hashlib.sha256(data).hexdigest(),skip_unchanged=True))
        f.stage(dict(action='chunk',offset=0,data=data.hex()))
        result=await f.commit()
        self.assertFalse(result['skip_unchanged'])
        self.assertEqual(result['programmed_bytes'],len(data))
        self.assertEqual(target.starts,1)

    async def test_pipeline_starts_before_data_and_seals_each_sector_in_order(self):
        for capacity in (64,512):
            target=PipelineProbe(capacity);f=FlashProgrammer(target)
            data=b'a'*1024+b'b'*1024+b'c'*1024
            stage_pipeline(f,data)
            result=await f.commit()
            self.assertTrue(result['sector_pipeline'] and result['verified'])
            self.assertEqual(target.starts,1);self.assertEqual(target.seals,[1024,2048])
            self.assertEqual(target.flash[:3072],data)
            self.assertLessEqual(max(target.chunk_groups),8)

    async def test_pipeline_uses_real_f407_and_h723_sector_boundaries(self):
        for device,sizes in [('STM32F407IG',[16384]*4+[65536,131072]),('STM32H723VG',[131072]*2)]:
            target=PipelineProbe();target.profile=resolve_target(device)
            f=FlashProgrammer(target)
            data=b''.join(bytes([i])*n for i,n in enumerate(sizes))
            stage_pipeline(f,data)
            frames=list(f.upload_frames(123,496,True))
            self.assertEqual([p for p,_,_ in frames if p[1]==12],
                [struct.pack('<BBII',0x82,12,123,sum(sizes[:i]))+hashlib.sha256(bytes([i])*n).digest()
                 for i,n in enumerate(sizes[:-1])])
            self.assertEqual(b''.join(p[16:] for p,_,_ in frames if p[1]==2),data)

    async def test_requested_pipeline_on_old_firmware_uses_legacy_commit(self):
        target=ProbeTarget();f=FlashProgrammer(target);stage_pipeline(f,b'a'*2048)
        result=await f.commit()
        self.assertFalse(result['sector_pipeline']);self.assertTrue(result['verified'])
        self.assertEqual(target.commits,1)

    async def test_pipeline_faults_cancel_without_replay_or_host_fallback(self):
        for scenario in ('lost','bad_ack','cancel'):
            target=PipelineProbe(64);f=FlashProgrammer(target);stage_pipeline(f,b'a'*2048)
            target.lost_commit_response=scenario=='lost'
            target.upload_bad_ack=scenario=='bad_ack'
            if scenario=='cancel':target.cancel_on_batch=f.cancel
            with self.assertRaises((RuntimeError,ConnectionError)):await f.commit()
            self.assertEqual(target.starts,1);self.assertEqual(target.cancel_calls,1)
            self.assertFalse(target.finished_upload);self.assertFalse(target.entries)
            self.assertTrue(f.progress['write_completion_may_be_unknown'])
            self.assertFalse(f.progress['verified'])
            with self.assertRaises(ValueError):await f.commit()

    async def test_staging_counts_only_new_bytes_and_checks_hash_before_start(self):
        target=PipelineProbe();f=FlashProgrammer(target)
        f.stage(dict(action='begin',byte_length=1024,sha256='0'*64,sector_pipeline=True))
        def chunk(at,n):return f.stage(dict(action='chunk',offset=at,data='11'*n))['received_bytes']
        self.assertEqual(chunk(100,924),924)
        self.assertEqual(chunk(100,100),924)
        with self.assertRaisesRegex(ValueError,'Conflicting'):f.stage(dict(action='chunk',offset=99,data='1122'))
        self.assertEqual(chunk(0,101),1024)
        with self.assertRaisesRegex(ValueError,'hash mismatch'):await f.commit()
        self.assertEqual(target.starts,0)

    async def test_optional_recovery_snapshot_retains_one_commit_and_terminal_failure(self):
        for failed in (False,True):
            target=ProbeTarget();target.recovery_feature=True;target.swd_failure=failed
            f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
            if failed:
                with self.assertRaisesRegex(RuntimeError,'error=8'):await f.commit()
            else:
                self.assertTrue((await f.commit())['verified'])
            recovery=f.progress['probe_recovery']
            self.assertEqual(recovery['ram_retries'],2)
            self.assertEqual(recovery['erase_operations'],3)
            self.assertEqual(recovery['fallback_clock_hz'],4000000)
            self.assertEqual(target.commits,1)
            self.assertGreater(target.recovery_queries,0)

    async def test_bad_optional_recovery_snapshot_preserves_authoritative_commit(self):
        target=ProbeTarget();target.recovery_feature=target.bad_recovery=True
        f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        self.assertTrue((await f.commit())['verified'])
        self.assertIn('sector outside image',f.progress['probe_recovery_error'])
        self.assertEqual(target.commits,1)

    async def test_native_and_tcp_capacity_upload_batches_and_independent_verify(self):
        for capacity in (64,512):
            with self.subTest(capacity=capacity):
                target=ProbeTarget(capacity);f=FlashProgrammer(target,b'\0'*0x600);data=bytes(range(256))*8
                upload(f,data,verify_on_host=True);result=await f.commit()
                self.assertTrue(result['verified']);self.assertTrue(result['probe_verified'])
                self.assertTrue(result['host_verified']);self.assertEqual(result['verification'],'probe_and_host')
                self.assertEqual(result['backend'],'probe');self.assertEqual(target.flash[:len(data)],data)
                self.assertEqual(result['upload_packets'],math.ceil(len(data)/(capacity-16)))
                self.assertEqual(target.entries,[]);self.assertEqual(target.commits,1)
                self.assertEqual(max(target.chunk_groups),8 if capacity==64 else 5)
                with self.assertRaises(ValueError):await f.commit()
                self.assertEqual(target.commits,1)
    async def test_old_firmware_falls_back_and_explicit_probe_is_rejected(self):
        target=AlgorithmTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        self.assertEqual((await f.commit())['backend'],'host')
        target=AlgorithmTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024);f.backend='probe'
        with self.assertRaisesRegex(ValueError,'does not support'):await f.commit()
        self.assertEqual(target.entries,[])
    async def test_force_host_on_new_probe_keeps_legacy_path(self):
        target=ProbeTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024);f.backend='host'
        self.assertEqual((await f.commit())['backend'],'host');self.assertEqual(target.commits,0)
        self.assertGreater(len(target.entries),0)
    async def test_bad_upload_ack_never_commits_and_is_not_replayed(self):
        target=ProbeTarget();target.upload_bad_ack=True;f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        with self.assertRaisesRegex(ConnectionError,'upload incomplete'):await f.commit()
        self.assertEqual(target.commits,0);self.assertEqual(target.cancel_calls,1)
        self.assertEqual(target.chunk_groups,[3]);self.assertFalse(f.progress['write_completion_may_be_unknown'])
    async def test_lost_commit_response_is_never_retried(self):
        target=ProbeTarget();target.lost_commit_response=True;f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        with self.assertRaisesRegex(ConnectionError,'Lost commit'):await f.commit()
        self.assertEqual(target.commits,1);self.assertEqual(target.cancel_calls,1)
        self.assertTrue(f.progress['write_completion_may_be_unknown'])
        with self.assertRaises(ValueError):await f.commit()
    async def test_board_failure_and_user_cancellation(self):
        target=ProbeTarget();target.swd_failure=True;f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        with self.assertRaisesRegex(RuntimeError,'error=8'):await f.commit()
        self.assertEqual(target.commits,1);self.assertTrue(f.progress['write_completion_may_be_unknown'])
        target=ProbeTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'y'*1024)
        task=asyncio.create_task(f.commit());await target.commit_received.wait();f.cancelled=True
        with self.assertRaisesRegex(RuntimeError,'cancelled'):await task
        self.assertEqual(target.commits,1);self.assertEqual(target.cancel_calls,1)
        self.assertEqual(f.progress['phase'],'cancelled')

    async def test_terminal_cancel_is_idempotent_and_preserves_success(self):
        target=ProbeTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        await f.commit();before=dict(f.progress)
        for _ in range(2):self.assertFalse(f.cancel()['cancel_requested'])
        self.assertEqual(f.progress,before);self.assertFalse(f.cancelled)
        error=FlashJobError(RuntimeError('cancelled'),{'phase':'cancelled','programmed_bytes':1024})
        self.assertEqual(error.status,409);self.assertEqual(error.progress['programmed_bytes'],1024)

    async def test_board_completion_race_is_not_reported_as_protocol_failure(self):
        target=ProbeTarget();target.finish_before_cancel=True;f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        task=asyncio.create_task(f.commit());await target.commit_received.wait();f.cancel()
        result=await task;self.assertTrue(result['verified']);self.assertFalse(result['host_verified'])
        self.assertEqual(f.progress['probe_state'],10);self.assertTrue(f.progress['probe_verified'])
        self.assertFalse(f.progress['write_completion_may_be_unknown']);self.assertEqual(target.commits,1)

    async def test_default_verifies_whole_image_on_probe_and_reports_no_host_read(self):
        target=ProbeTarget();f=FlashProgrammer(target,b'\0'*0x600);upload(f,b'x'*1024)
        async def unexpected_host_read(*args):raise AssertionError('Unexpected duplicate host read')
        target.read_range=unexpected_host_read
        result=await f.commit();self.assertTrue(result['verified']);self.assertTrue(result['probe_verified'])
        self.assertFalse(result['host_verified']);self.assertEqual(result['verification'],'probe_full_compare')
        self.assertEqual(result['timings']['host_verify_ms'],0)
        self.assertEqual(f.progress['byte_length'],1024);self.assertEqual(f.progress['address'],0x08000000)
        with self.assertRaisesRegex(ValueError,'boolean'):
            f.stage(dict(action='begin',address=0x08000000,byte_length=1024,sha256='0'*64,verify_on_host='no'))

    async def test_only_explicit_begin_oom_allows_auto_host_fallback(self):
        for backend in ('auto','probe'):
            target=ProbeTarget();target.out_of_memory=True;f=FlashProgrammer(target,b'\0'*0x600)
            upload(f,b'x'*1024);f.backend=backend
            if backend=='auto':
                result=await f.commit();self.assertEqual(result['backend'],'host')
                self.assertEqual(result['probe_fallback'],'image_cache_memory_unavailable')
                self.assertGreater(len(target.entries),0)
            else:
                with self.assertRaisesRegex(RuntimeError,'cache memory'):await f.commit()
                self.assertEqual(target.entries,[])
            self.assertEqual(target.commits,0);self.assertEqual(target.cancel_calls,0)

    async def test_invalid_staging_keeps_captures_and_prepare_is_exclusive(self):
        target=ProbeTarget();f=FlashProgrammer(target,b'\0'*0x600);called=[]
        async def prepare():
            called.append(True);self.assertTrue(f.busy)
            with self.assertRaises(ValueError):upload(f,b'y'*1024)
            f.cancel()
        with self.assertRaises(ValueError):await f.commit(before_commit=prepare)
        self.assertEqual(called,[])
        upload(f,b'x'*1024)
        with self.assertRaisesRegex(RuntimeError,'Flash cancelled'):await f.commit(before_commit=prepare)
        self.assertEqual(called,[True]);self.assertEqual(target.commits,0);self.assertFalse(f.busy)

    async def test_erase_strategy_follows_capability_and_complete_range(self):
        for length,supported in ((2048,True),(65536,False),(65536,True)):
            target=ProbeTarget();target.mass_feature=supported;f=FlashProgrammer(target,b'\0'*0x600)
            data=b'x'*length;f.stage(dict(action='begin',address=0x08000000,byte_length=length,sha256=hashlib.sha256(data).hexdigest()))
            for at in range(0,length,4096):f.stage(dict(action='chunk',offset=at,data=data[at:at+4096].hex()))
            result=await f.commit()
            self.assertEqual(result['erase_strategy'],'mass' if supported and length==65536 else 'page')


if __name__=='__main__':unittest.main()
