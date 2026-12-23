"""One-owner, staged main-Flash programming using a documented target RAM loader.

Shared-package complete erase-sector images. No option-byte writes or uncertain replay.
Independently built MIT algorithms are pinned in host/algorithms.
"""
import asyncio
import hashlib
import secrets
import struct
import time
import zlib
from .target_pack import PACK,PACK_TAG,resolve_target,flash_sectors,algorithm_bytes

BASE=0x20000000
BUFFER=0x20003c00
STACK=0x20005000
PAGE=1024


class FlashJobError(RuntimeError):
    """Transport-independent API error retaining the final Flash evidence."""
    def __init__(self,error,progress):
        super().__init__(str(error));self.progress=dict(progress)
        self.status=409 if progress['phase']=='cancelled' else 400 if isinstance(error,ValueError) else 503 if isinstance(error,(OSError,ConnectionError,TimeoutError)) else 500


class ProbeImageMemoryUnavailable(RuntimeError):
    """An explicit BEGIN rejection before upload or any target writes."""


class FlashProgrammer:
    def __init__(self,target,algorithm=None):
        self.target=target;self.algorithm=algorithm
        self.image=None;self.received=None;self.address=0;self.digest=None
        self.busy=False;self.cancelled=False;self.backend='auto';self.verify_on_host=False
        self.progress={'phase':'idle','programmed_bytes':0,'erased_pages':0,'verified':False}

    @property
    def profile(self):return getattr(self.target,'profile',None) or resolve_target()
    @property
    def metadata(self):return PACK['algorithms'][self.profile['algorithm']]
    def option_registers(self):return self.profile['optionRegisters']

    def stage(self,body):
        if self.busy:raise ValueError('Flash operation already running')
        action=body.get('action')
        if action=='begin':
            backend=body.get('backend','auto')
            if backend not in ('auto','host','probe'):raise ValueError('Flash backend must be auto, host or probe')
            verify_on_host=body.get('verify_on_host',False)
            if type(verify_on_host) is not bool:raise ValueError('verify_on_host must be boolean')
            reset_after=body.get('reset_after',True)
            if type(reset_after) is not bool:raise ValueError('reset_after must be boolean')
            pipeline=body.get('sector_pipeline',False)
            if type(pipeline) is not bool:raise ValueError('sector_pipeline must be boolean')
            incremental=body.get('skip_unchanged',False)
            if type(incremental) is not bool:raise ValueError('skip_unchanged must be boolean')
            address=body.get('address',0x08000000);length=body.get('byte_length');digest=body.get('sha256')
            flash_sectors(self.profile,address,length)
            if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):raise ValueError('sha256 required')
            self.image=bytearray(length);self.received=bytearray(length);self.address=address;self.digest=digest;self.cancelled=False;self.backend=backend;self.verify_on_host=verify_on_host
            self.staged_profile=self.profile['name']
            self.received_count=0
            self.reset_after=reset_after
            self.pipeline=pipeline or incremental
            self.incremental=incremental
            self.progress={'phase':'staging','programmed_bytes':0,'erased_pages':0,'verified':False,
                           'address':address,'byte_length':length,'image_sha256':digest,'target':self.staged_profile,'pack_tag':PACK_TAG,
                           'host_verified':False,'probe_verified':False,'verification':'pending'}
            return {'staged_bytes':length,'address':address,'page_bytes':self.metadata['pageSize'],'target':self.staged_profile}
        if action=='chunk':
            if self.progress['phase']!='staging':raise ValueError('Begin a new upload before staging data')
            offset=body.get('offset');data=bytes.fromhex(body.get('data',''))
            if self.image is None or type(offset) is not int or offset<0 or not 1<=len(data)<=4096 or offset+len(data)>len(self.image):raise ValueError('Upload chunk range')
            end=offset+len(data)
            new_bytes=self.received.count(0,offset,end)
            if new_bytes!=len(data):
                for i,b in enumerate(data,offset):
                    if self.received[i] and self.image[i]!=b:raise ValueError('Conflicting upload overlap')
            self.image[offset:end]=data;self.received[offset:end]=b'\x01'*len(data)
            self.received_count+=new_bytes
            return {'received_bytes':self.received_count}
        raise ValueError('Unsupported Flash staging action')

    def check_cancel(self):
        if self.cancelled:raise RuntimeError('Flash cancelled; the current target write may have completed')

    def cancel(self):
        phase=self.progress['phase']
        if phase in ('complete','failed','cancelled') or self.image is None and not self.busy:
            return {'cancel_requested':False,'already_terminal':True,'phase':phase}
        self.cancelled=True
        if not self.busy:self.progress['phase']='cancelled'
        return {'cancel_requested':True,'phase':self.progress['phase']}

    async def invoke(self,entry,args,timeout=None):
        self.check_cancel();target=self.target
        loader=self.profile['loader'];base=loader['address'];bkpt=base+self.metadata['entries']['bkpt']
        timeout=timeout or max(self.profile['eraseTimeoutMs'],self.profile['programTimeoutMs'])/1000
        await target.write_word(0xe000edf0,0xa05f0003)
        await target.poll_word(0xe000edf0,0x20000,0x20000)
        await target.write_registers(list(enumerate(args))+[(9,self.metadata['staticBase'] or base),(13,loader['stack']),(14,bkpt+1),(15,base+entry+1),(16,0x01000000)])
        await target.write_word(0xe000ed30,0x1f) # Clear old stop reasons, not target Flash.
        await target.write_word(0xe000edf0,0xa05f0001)
        deadline=asyncio.get_running_loop().time()+timeout
        while True:
            self.check_cancel()
            state=await target.read_word(0xe000edf0)
            if state&0x20000:break
            if asyncio.get_running_loop().time()>deadline:raise TimeoutError('RAM Flash algorithm deadline')
            await asyncio.sleep(.001)
        pc,result=await target.read_registers([15,0])
        if pc&~1 not in (bkpt,bkpt+2):raise RuntimeError(f'Unexpected algorithm stop PC {pc:#x}')
        if result:raise RuntimeError(f'Flash algorithm returned {result} at entry {entry:#x}')

    def code(self):
        if self.algorithm is not None:return self.algorithm
        return algorithm_bytes(self.profile)

    async def probe_command(self,sub,payload=b''):
        reply=await self.target.packet(bytes([0x82,sub])+payload)
        if len(reply)<3 or reply[:3]!=bytes([0x82,sub,0]):
            raise ConnectionError(f'Probe Flash command {sub} failed: {reply.hex()}')
        return reply[3:]

    async def probe_status(self,operation):
        data=await self.probe_command(5,struct.pack('<I',operation))
        if len(data)!=43:raise ValueError('Probe Flash status length')
        state,error,flags,op,address,size,received,erased,programmed,verified,us,fault=struct.unpack('<BBBIIIIIIIQI',data)
        if op!=operation or address!=self.address or size!=len(self.image):raise ValueError('Probe Flash operation identity changed')
        names={1:'upload_probe',2:'probe_ready',3:'preflight',4:'load_algorithm',5:'erase',6:'program',
               7:'verify_page',8:'verify_probe',9:'reset',10:'probe_complete',11:'failed',12:'cancelled',13:'wait_sector',
               14:'compare_sectors',15:'plan_ready'}
        result=dict(phase=names.get(state,'unknown'),probe_state=state,probe_error=error,
                    probe_received_bytes=received,erased_pages=erased,programmed_bytes=programmed,
                    probe_verified_bytes=verified,probe_elapsed_us=us,probe_error_address=fault,
                    probe_verified=bool(flags&2),halt_confirmed=bool(flags&4),
                    write_completion_may_be_unknown=bool(flags&1) and state!=10)
        self.progress.update(result);return result

    async def probe_recovery(self,operation):
        data=await self.probe_command(10,struct.pack('<I',operation))
        if len(data)!=40:raise ValueError('Probe Flash recovery status length')
        version,state,attempt,downgraded,requested,active,retries,address,sector,size,erases,us=struct.unpack('<BBBB7IQ',data)
        if version!=1 or state>2 or attempt>2 or downgraded>1:
            raise ValueError('Probe Flash recovery status fields')
        if size and (sector<self.address or sector+size>self.address+len(self.image)):
            raise ValueError('Probe Flash recovery sector outside image')
        self.progress['probe_recovery']=dict(state=state,retry_attempt=attempt,ram_retries=retries,
            retry_address=address,downgraded=bool(downgraded),requested_clock_hz=requested,
            active_clock_hz=active,fallback_clock_hz=4000000 if downgraded else 0,
            sector_address=sector,sector_size=size,erase_operations=erases,elapsed_us=us)

    async def send_manifest(self,operation,sectors):
        self.progress['phase']='compare_sectors'
        for sector in sectors:
            self.check_cancel()
            offset=sector['address']-self.address
            digest=hashlib.sha256(memoryview(self.image)[offset:offset+sector['size']]).digest()
            await self.probe_command(13,struct.pack('<II',operation,offset)+digest)

    async def read_plan(self,operation,sectors,deadline):
        while True:
            self.check_cancel()
            status=await self.probe_status(operation)
            if status['probe_state']==15:break
            if status['probe_state'] not in (3,14):
                raise RuntimeError(f'Probe compare failed, error={status["probe_error"]}')
            if time.perf_counter()>=deadline:raise TimeoutError('Sector comparison deadline')
            await asyncio.sleep(.01)
        data=await self.probe_command(15,struct.pack('<I',operation))
        op,count,bits,elapsed=struct.unpack('<IB32sQ',data)
        mask=int.from_bytes(bits,'little')
        if op!=operation or count!=len(sectors) or mask>>count:
            raise ValueError('Invalid probe sector plan')
        changed=[s for i,s in enumerate(sectors) if mask&(1<<i)]
        self.progress.update(changed_sectors=[s['address'] for s in changed],skipped_sectors=count-len(changed),
                             upload_bytes=sum(s['size'] for s in changed),probe_compare_us=elapsed)
        return changed,bits

    def upload_frames(self,operation,chunk,pipeline,changed=None):
        # Keep sector seals in the ordered CHUNK batches, without an extra
        # round trip at each boundary. The last sector uses the image SEAL.
        sectors=changed if changed is not None else (flash_sectors(self.profile,self.address,len(self.image))
                 if pipeline else [dict(address=self.address,size=len(self.image))])
        sent=0
        for index,sector in enumerate(sectors):
            start=sector['address']-self.address
            end=start+sector['size']
            for at in range(start,end,chunk):
                data=bytes(self.image[at:min(at+chunk,end)])
                packet=b'\x82\x02'+struct.pack('<IIHI',operation,at,len(data),zlib.crc32(data))+data
                sent+=len(data)
                yield packet,b'\x82\x02\0'+struct.pack('<I',at+len(data)),sent
            if index+1<len(sectors):
                digest=hashlib.sha256(memoryview(self.image)[start:end]).digest()
                yield b'\x82\x0c'+struct.pack('<II',operation,start)+digest,b'\x82\x0c\0',sent

    async def upload_probe(self,operation,chunk,pipeline,changed=None):
        target=self.target
        packets=[];expected=[];upload_packets=upload_batches=0
        next_status=time.perf_counter()+.1
        for packet,ack,end in self.upload_frames(operation,chunk,pipeline,changed):
            self.check_cancel()
            packets.append(packet);expected.append(ack)
            if len(packets)<8 and end<self.progress['upload_bytes']:continue
            replies=await target.broker.submit(target.source,packets,'control')
            target.packet_count+=len(packets);upload_packets+=len(packets);upload_batches+=1
            if list(replies)!=expected:
                raise ConnectionError('Probe Flash upload incomplete; no implicit replay')
            self.progress['probe_received_bytes']=end
            packets=[];expected=[]
            if pipeline and time.perf_counter()>=next_status:
                status=await self.probe_status(operation)
                if status['probe_state'] in (10,11,12):
                    raise RuntimeError(f'Probe stopped during upload, error={status["probe_error"]}')
                next_status=time.perf_counter()+.1
        self.check_cancel()
        await self.probe_command(3,struct.pack('<I',operation))
        self.progress.update(upload_packets=upload_packets,upload_batches=upload_batches)

    async def commit_probe(self):
        target=self.target;operation=secrets.randbelow(0xffffffff)+1
        self.progress.update(backend='probe',operation_id=operation,verified=False)
        created=commit_sent=False;terminal=False;clock=time.perf_counter();timings={}
        try:
            caps=await self.probe_command(0)
            if len(caps)!=11 or caps[0] not in (1,2) or caps[1]!=self.profile['profileId'] or int.from_bytes(caps[2:6],'little')!=self.profile['flashSize'] or (int.from_bytes(caps[6:8],'little') or 65536)!=self.metadata['pageSize']:
                raise ValueError('Unsupported buffered Flash capabilities')
            chunk=int.from_bytes(caps[8:10],'little')
            if not 1<=chunk<=target.broker.packet_size-16:raise ValueError('Probe upload chunk capacity')
            if not self.reset_after and not caps[10]&16:raise ValueError('Probe firmware upgrade required for sparse Flash jobs')
            recovery_supported=bool(caps[10]&32)
            pipeline=self.pipeline and bool(caps[10]&64)
            incremental=self.incremental and pipeline and bool(caps[10]&128)
            self.progress.update(sector_pipeline=pipeline,skip_unchanged=incremental,upload_bytes=len(self.image))
            self.progress['erase_strategy']='mass' if not pipeline and caps[10]&8 and self.address==self.profile['flashBase'] and len(self.image)==self.profile['flashSize'] else 'page' if self.profile['profileId']==1 else 'sector'
            options=[await target.read_word(a) for a in self.option_registers()]
            begin=await target.packet(b'\x82\x01'+struct.pack('<III',operation,self.address,len(self.image))+bytes.fromhex(self.digest)+(bytes([0xa5,int(self.reset_after)]) if caps[10]&16 else b''))
            if begin==b'\x82\x01\x04':raise ProbeImageMemoryUnavailable('Probe image cache memory unavailable')
            if begin!=b'\x82\x01\0':raise ConnectionError('Probe Flash BEGIN failed: '+begin.hex())
            created=True
            self.progress['phase']='upload_probe'
            async def start_probe(sub):
                nonlocal commit_sent
                self.check_cancel()
                # A lost acknowledgement cannot exclude target writes.
                commit_sent=True
                self.progress['write_completion_may_be_unknown']=True
                started=time.perf_counter()
                await self.probe_command(sub,struct.pack('<I',operation))
                target.breakpoints.clear()
                return started

            changed=None
            timeout=150 if self.profile['profileId']==1 else 630
            if incremental:
                sectors=flash_sectors(self.profile,self.address,len(self.image))
                compare_start=time.perf_counter()
                await self.send_manifest(operation,sectors)
                start=await start_probe(14)
                changed,bits=await self.read_plan(operation,sectors,start+timeout)
                timings['probe_compare_ms']=(time.perf_counter()-compare_start)*1000
                self.check_cancel()
                self.progress['write_completion_may_be_unknown']=bool(changed)
                await self.probe_command(11,struct.pack('<I',operation)+bits)
            elif pipeline:start=await start_probe(11)
            upload_start=time.perf_counter()
            if self.progress['upload_bytes']:
                self.progress['phase']='upload_probe'
                await self.upload_probe(operation,chunk,pipeline,changed)
                timings['probe_upload_ms']=(time.perf_counter()-upload_start)*1000
            else:
                self.progress.update(upload_packets=0,upload_batches=0)
                timings['probe_upload_ms']=0
            if not pipeline:
                self.progress['phase']='probe_ready'
                start=await start_probe(4)
            deadline=start+timeout
            cancel_sent=False
            while True:
                status=await self.probe_status(operation)
                if recovery_supported:
                    try:await self.probe_recovery(operation)
                    except (ValueError,ConnectionError) as error:
                        self.progress['probe_recovery_error']=str(error);recovery_supported=False
                if status['probe_state'] in (10,11,12):terminal=True;break
                if self.cancelled and not cancel_sent:
                    reply=await target.packet(b'\x82\x06'+struct.pack('<I',operation))
                    if reply==b'\x82\x06\x03':
                        # Completion can win between STATUS and CANCEL. Read
                        # its terminal truth; never restart or replay COMMIT.
                        status=await self.probe_status(operation)
                        if status['probe_state'] in (10,11,12):terminal=True;break
                        raise ConnectionError('Probe rejected cancellation in a nonterminal state')
                    if reply!=b'\x82\x06\0':raise ConnectionError('Probe Flash cancellation failed: '+reply.hex())
                    cancel_sent=True
                if time.perf_counter()>=deadline:raise TimeoutError('Buffered Flash operation deadline')
                await asyncio.sleep(.02)
            timings['probe_commit_ms']=(time.perf_counter()-start)*1000
            self.progress['probe_stage_us']=dict(zip(('upload','preflight','loader','erase','program','page_verify','full_verify'),
                struct.unpack('<QQQQQQQ',await self.probe_command(9,struct.pack('<I',operation)))))
            if status['probe_state']!=10:raise RuntimeError(f'Probe Flash ended in {status["phase"]}, error={status["probe_error"]}')
            if not status['probe_verified'] or status['programmed_bytes']!=self.progress['upload_bytes'] or status['probe_verified_bytes']!=len(self.image):
                raise RuntimeError('Incomplete probe verification')
            if incremental and (status['erased_pages']!=len(changed) or status['probe_received_bytes']!=self.progress['upload_bytes']):
                raise RuntimeError('Probe counters do not match sector plan')
            timings['host_verify_ms']=0
            self.progress['verification']='probe_full_compare' if self.progress['upload_bytes'] else 'probe_sha256'
            if self.verify_on_host:
                self.progress['phase']='verify_host';start=time.perf_counter();digest=hashlib.sha256()
                for at in range(0,len(self.image),4096):
                    self.check_cancel();part=await target.read_range(self.address+at,min(4096,len(self.image)-at));digest.update(bytes.fromhex(part['data']))
                if digest.hexdigest()!=self.digest:raise RuntimeError('Independent Flash verification failed')
                timings['host_verify_ms']=(time.perf_counter()-start)*1000
                self.progress.update(host_verified=True,verification='probe_and_host')
            start=time.perf_counter()
            if [await target.read_word(a) for a in self.option_registers()]!=options:raise RuntimeError('Option bytes changed unexpectedly')
            timings['host_finalize_ms']=(time.perf_counter()-start)*1000;timings['enhanced_total_ms']=(time.perf_counter()-clock)*1000
            self.progress.update(phase='complete',verified=True,sha256=self.digest,option_bytes_unchanged=True,
                                 write_completion_may_be_unknown=False,timings=timings)
            return dict(self.progress,address=self.address,byte_length=len(self.image),original_restored=False)
        except BaseException:
            self.progress['write_completion_may_be_unknown']=commit_sent and not terminal or self.progress.get('write_completion_may_be_unknown',False)
            if created and not terminal:
                try:
                    # A probe-side hash or SWD failure may already be terminal.
                    # CANCEL then returns STATE. Still collect the actual fault.
                    reply=await target.packet(b'\x82\x06'+struct.pack('<I',operation))
                    if reply not in (b'\x82\x06\0',b'\x82\x06\x03'):
                        raise ConnectionError('Probe Flash cancellation failed: '+reply.hex())
                    deadline=asyncio.get_running_loop().time()+2
                    while asyncio.get_running_loop().time()<deadline:
                        status=await self.probe_status(operation)
                        if status['probe_state'] in (10,11,12):terminal=True;break
                        await asyncio.sleep(.02)
                except Exception as error:self.progress['probe_cleanup_error']=str(error)
                if commit_sent and not terminal:self.progress['write_completion_may_be_unknown']=True
            raise

    async def commit(self,before_commit=None):
        if self.busy or self.image is None or not all(self.received):raise ValueError('Complete staged image required')
        if self.progress['phase'] in ('complete','failed','cancelled'):raise ValueError('Begin a new upload; Flash commit is never replayed')
        if hashlib.sha256(self.image).hexdigest()!=self.digest:raise ValueError('Staged image hash mismatch')
        if self.profile['name']!=self.staged_profile:raise ValueError('Target changed after image staging')
        target=self.target
        self.busy=True;self.cancelled=False;self.progress['phase']='preflight'
        modified=False
        try:
            if before_commit is not None:await before_commit()
            self.check_cancel()
            if not target.connected:await target.connect()
            async with target.control():
                supported=bool(getattr(target,'capture_features',0)&32)
                if self.backend=='probe' and not supported:raise ValueError('Probe firmware does not support buffered Flash')
                if supported and self.backend!='host':
                    try:return await self.commit_probe()
                    except ProbeImageMemoryUnavailable:
                        if self.backend!='auto':raise
                        self.progress.update(sector_pipeline=False,skip_unchanged=False)
                        self.progress.pop('operation_id',None)
                        self.progress['probe_fallback']='image_cache_memory_unavailable'
                code=self.code()
                self.progress['backend']='host'
                self.progress['erase_strategy']='sector'
                p=self.profile['preflight'];loader=self.profile['loader'];entries=self.metadata['entries'];page=self.metadata['pageSize']
                capacity=await target.read_word(p['flashSizeRegisterAddress']&~3)
                capacity=(capacity>>((p['flashSizeRegisterAddress']&3)*8))&0xffff
                if await target.read_word(p['idcodeAddress'])&0xfff!=p['deviceId'] or capacity!=p['expectedFlashSizeKiB']:
                    raise ValueError('Flash identity/capacity mismatch for '+self.profile['name'])
                options=[await target.read_word(a) for a in self.option_registers()]
                await target.write_word(0xe000edf0,0xa05f0003);await target.poll_word(0xe000edf0,0x20000,0x20000)
                for slot in list(target.breakpoints):await target.write_word(0xe0002008+4*slot,0)
                target.breakpoints.clear()
                # TargetEngine writes are word aligned and bounded; split the
                # loader/buffer transfers without creating another SWD owner.
                for at in range(0,len(code),4096):await target.write_range(loader['address']+at,code[at:at+4096])
                await self.invoke(entries['init'],[self.address,8000000,2])
                for sector in flash_sectors(self.profile,self.address,len(self.image)):
                    self.check_cancel();self.progress['phase']='erase';modified=True
                    await self.invoke(entries['eraseSector'],[sector['address']]);self.progress['erased_pages']+=1
                    offset=sector['address']-self.address
                    for at in range(offset,offset+sector['size'],page):
                        self.check_cancel();self.progress['phase']='program'
                        data=bytes(self.image[at:at+page]);buffer=loader['buffer']
                        for part in range(0,len(data),4096):await target.write_range(buffer+part,data[part:part+4096])
                        await self.invoke(entries['programPage'],[self.address+at,len(data),buffer])
                        self.progress['programmed_bytes']+=len(data)
                        if 'verify' in entries:
                            self.progress['phase']='verify';await self.invoke(entries['verify'],[self.address+at,len(data),buffer])
                await self.invoke(entries['uninit'],[2])
                # Independent host-side byte verification as well as the RAM algorithm.
                digest=hashlib.sha256()
                for offset in range(0,len(self.image),4096):
                    self.check_cancel();n=min(4096,len(self.image)-offset)
                    result=await target.read_range(self.address+offset,n);digest.update(bytes.fromhex(result['data']))
                if digest.hexdigest()!=self.digest:raise RuntimeError('Independent Flash verification failed')
                if [await target.read_word(a) for a in self.option_registers()]!=options:raise RuntimeError('Option bytes changed unexpectedly')
                self.progress.update(verified=True,sha256=self.digest,option_bytes_unchanged=True,phase='reset',
                                     host_verified=True,verification='host_sha256')
                if self.reset_after:
                    await target.write_word(0xe000ed0c,0x05fa0004)
                    await asyncio.sleep(.02)
                    await target.write_word(0xe000edf0,0xa05f0001)
                self.progress['phase']='complete'
                return dict(self.progress,address=self.address,byte_length=len(self.image),original_restored=False)
        except BaseException as error:
            self.progress.update(phase='cancelled' if self.cancelled else 'failed',error=str(error),
                                 write_completion_may_be_unknown=modified or self.progress.get('write_completion_may_be_unknown',False))
            # End in a stopped state rather than resume a partial program. No replay.
            try:await target.write_word(0xe000edf0,0xa05f0003)
            except Exception:pass
            raise
        finally:self.busy=False
