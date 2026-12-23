/* SPDX-License-Identifier: Apache-2.0
 * Shared-package buffered programming. No socket, GPIO or second owner.
 */
#include <string.h>
#include "rmlink_flash.h"
#include "rmlink_target.h"

#define P (rmlink_target_current())
#define BASE (P->base)
#define BUFFER (P->buffer)
#define STACK (P->stack)
#define PAGE (P->page)
#define DHCSR 0xe000edf0u
#define DCRSR 0xe000edf4u
#define DCRDR 0xe000edf8u
#define DEMCR 0xe000edfcu
#define AIRCR 0xe000ed0cu
#define RAM_WRITE_RETRIES 2u
#define RECOVERY_CLOCK_HZ 4000000u

static rmlink_flash_io_t io;
static struct {
    uint8_t state,error,flags,transport,step,call_step,reg_index,reg_count;
    uint32_t session,id,address,length,received,erased,programmed,verified,error_address;
    uint32_t offset,code_offset,buffer_offset,options[4],fp_count,call_entry,call_args[3];
    uint32_t sector_start,sector_end,saved_clock_hz,requested_clock_hz;
    uint32_t ram_retries,retry_address,erase_operations,recovery_address,recovery_size;
    uint64_t recovery_us,sector_recovery_start;
    uint8_t recovery_state,retry_attempt;
    uint32_t reg_ids[9],reg_values[9],call_pc,demcr;
    uint8_t digest[32],*image;
    /* Only this immutable, SHA-checked prefix may feed ProgramPage. */
    uint32_t sealed,uploaded,manifest,scan,scan_end;
    uint8_t changed[32],expected[32],sector_count;
    uint64_t compare_us,upload_start;
    bool pipeline;
    bool cancel,call_done,touched,reset_after,restore_demcr;
    bool downgraded,recovery_erase,mass_erased,erasing_mass;
    uint64_t phase_start,start,end,call_deadline,reset_at,timings[7];
} s;
static uint32_t u32(const uint8_t *p) {return p[0]|(uint32_t)p[1]<<8|(uint32_t)p[2]<<16|(uint32_t)p[3]<<24;}
static void w32(uint8_t *p,uint32_t v) {for(unsigned i=0;i<4;i++)p[i]=v>>(i*8);}
static void w64(uint8_t *p,uint64_t v) {for(unsigned i=0;i<8;i++)p[i]=v>>(i*8);}
static uint32_t crc32(const uint8_t *p,size_t n) {
    uint32_t v=~0u;while(n--) {v^=*p++;for(unsigned j=0;j<8;j++)v=(v>>1)^(0xedb88320u&(0u-(v&1)));}return ~v;
}
static bool whole_image(void) {return P->erase_chip!=UINT32_MAX && s.address==P->flash_base && s.length==P->flash_size;}
static int timing_index(unsigned state) {
    if(state==RM_FLASH_UPLOAD)return 0;
    return state>=RM_FLASH_PREFLIGHT && state<=RM_FLASH_VERIFY?(int)state-2:-1;
}
static void phase(uint8_t state) {
    uint64_t now=io.now();int index=timing_index(s.state);
    if(index>=0)s.timings[index]+=now-s.phase_start;
    s.state=state;s.phase_start=now;s.step=0;
}
bool rmlink_flash_busy(void) {
    return (s.state>=RM_FLASH_PREFLIGHT && s.state<=RM_FLASH_RESET) ||
           (s.state>=RM_FLASH_WAIT_SECTOR && s.state<=RM_FLASH_WAIT_PLAN);
}
bool rmlink_flash_pipeline_active(void) {
    return s.pipeline && rmlink_flash_busy();
}
static bool uploading(void) {
    return rmlink_flash_pipeline_active() && s.upload_start && !s.cancel && s.sealed<s.length;
}
/* Map bits follow the physical sectors in this job, including a partial
 * device range. Matched sectors already contain the halted target's bytes. */
static uint32_t next_changed(uint32_t offset) {
    if(!s.manifest)return offset;
    unsigned bit=0;
    for(unsigned i=0;i<P->sector_count;i++) {
        uint32_t address=P->sectors[i].address;
        if(address<s.address)continue;
        if(address-s.address>=s.length)break;
        if(address-s.address>=offset && (s.changed[bit/8]&(1u<<(bit%8))))return address-s.address;
        bit++;
    }
    return s.length;
}
static bool rd(uint32_t a,uint32_t *v) {
    uint8_t b[4];s.error_address=a;if(!io.read(a,b,4))return false;*v=u32(b);return true;
}
static bool wr(uint32_t a,uint32_t v) {uint8_t b[4];w32(b,v);s.error_address=a;return io.write(a,b,4);}
static bool select_sector(void) {
    uint32_t address=s.address+s.offset;
    for(unsigned i=0;i<P->sector_count;i++) {
        const rmlink_memory_region_t *sector=&P->sectors[i];
        if(address>=sector->address && address-sector->address<sector->size) {
            if(sector->address<s.address || sector->size>s.length-(sector->address-s.address))return false;
            s.sector_start=sector->address-s.address;
            s.sector_end=s.sector_start+sector->size;
            return true;
        }
    }
    return false;
}
enum ram_write_result { RAM_WRITE_FAILED,RAM_WRITE_DONE,RAM_WRITE_RESTART };
static enum ram_write_result write_ram(uint32_t address,const uint8_t *data,size_t length) {
    s.error_address=address;
    if(io.write(address,data,length))return RAM_WRITE_DONE;
    if(s.downgraded || !io.recover_swd || !io.recover_swd(false))return RAM_WRITE_FAILED;
    uint64_t started=io.now();
    uint8_t actual[32];
    enum ram_write_result result=RAM_WRITE_FAILED;
    s.retry_address=address;s.recovery_state=1;
    for(unsigned attempt=1;attempt<=RAM_WRITE_RETRIES;attempt++) {
        if(s.cancel)goto done;
        s.retry_attempt=attempt;s.ram_retries++;
        if(!io.recover_swd(true))continue;
        if(!io.write(address,data,length)) {
            if(!io.recover_swd(false))goto done;
            continue;
        }
        if(!io.read(address,actual,length)) {
            if(!io.recover_swd(false))goto done;
            continue;
        }
        if(!memcmp(actual,data,length)) {result=RAM_WRITE_DONE;goto done;}
    }
    if(s.cancel || !io.swj_clock)goto done;
    uint32_t clock=io.swj_clock(0);
    if(clock<=RECOVERY_CLOCK_HZ)goto done;
    s.saved_clock_hz=clock;
    if(io.swj_clock(RECOVERY_CLOCK_HZ)!=RECOVERY_CLOCK_HZ)goto done;
    s.downgraded=true;s.recovery_state=2;
    if(!io.recover_swd(true))goto done;
    /* A buffer upload follows a confirmed algorithm return-to-BKPT. Recheck
     * halt before recovery. No algorithm/control-register write is replayed. */
    uint32_t dhcsr;
    if(!rd(DHCSR,&dhcsr) || !(dhcsr&0x20000))goto done;
    if(s.state==RM_FLASH_PROGRAM) {
        if(!select_sector())goto done;
        s.recovery_address=s.address+s.sector_start;
        s.recovery_size=s.sector_end-s.sector_start;
        s.programmed-=s.offset-s.sector_start;
        s.offset=s.sector_start;
        s.buffer_offset=0;s.recovery_erase=true;
        s.sector_recovery_start=io.now();
        phase(RM_FLASH_ERASE);
    }else {
        /* Loader staging precedes Init and all target Flash modifications. */
        s.code_offset=0;
    }
    result=RAM_WRITE_RESTART;
done:
    s.error_address=address;
    s.recovery_us+=(s.sector_recovery_start?s.sector_recovery_start:io.now())-started;
    return result;
}
static void finish(uint8_t state,uint8_t error) {
    uint32_t fault_address=s.error_address;
    if(s.sector_recovery_start) {
        s.recovery_us+=io.now()-s.sector_recovery_start;s.sector_recovery_start=0;
    }
    if(state!=RM_FLASH_COMPLETE && s.touched) {
        uint32_t dhcsr;
        if(wr(DHCSR,0xa05f0003) && rd(DHCSR,&dhcsr) && (dhcsr&0x20000))s.flags|=4;
    }
    if(s.restore_demcr) {
        (void)wr(DEMCR,s.demcr);
        s.restore_demcr=false;
    }
    if(s.saved_clock_hz) {
        io.swj_clock(s.saved_clock_hz);
        s.saved_clock_hz=0;
    }
    phase(state);s.error=error;s.error_address=error?fault_address:0;s.end=io.now();
    if(s.image) {io.release(s.image);s.image=NULL;}
    rmlink_target_lock(false);
}
void rmlink_flash_init(const rmlink_flash_io_t *port) {
    if(s.saved_clock_hz && io.swj_clock)io.swj_clock(s.saved_clock_hz);
    if(s.image && io.release)io.release(s.image);
    memset(&s,0,sizeof(s));io=*port;
    rmlink_target_lock(false);
}
void rmlink_flash_closed(uint8_t transport,uint32_t session) {
    if(s.transport!=transport || s.session!=session)return;
    if(rmlink_flash_busy())finish(RM_FLASH_CANCELLED,RM_FLASH_CANCEL);
    if(s.image)io.release(s.image);
    memset(&s,0,sizeof(s));
    rmlink_target_lock(false);
}
static void call_begin(uint32_t entry,uint32_t a,uint32_t b,uint32_t c,unsigned argc) {
    s.call_entry=entry;s.call_done=false;s.call_step=1;s.reg_index=0;s.reg_count=argc;
    s.call_args[0]=a;s.call_args[1]=b;s.call_args[2]=c;
    for(unsigned i=0;i<argc;i++) {s.reg_ids[i]=i;s.reg_values[i]=s.call_args[i];}
    /* DCRSR 20 writes CONTROL/FAULTMASK/BASEPRI/PRIMASK. Select privileged
     * MSP and mask IRQs before replacing SP/PC, including the first Init. */
    const uint32_t ids[]={20,9,13,14,15,16};
    const uint32_t values[]={1,P->static_base?P->static_base:BASE,STACK,BASE+P->bkpt+1,BASE+entry+1,0x01000000};
    for(unsigned i=0;i<6;i++) {s.reg_ids[s.reg_count]=ids[i];s.reg_values[s.reg_count++]=values[i];}
    uint32_t timeout=entry==P->erase || entry==P->erase_chip?P->erase_timeout_ms:P->program_timeout_ms;
    s.call_deadline=io.now()+(uint64_t)timeout*1000;
}
static void call_run(void) {
    uint32_t v;
    if(io.now()>=s.call_deadline) {finish(RM_FLASH_FAILED,RM_FLASH_TIMEOUT);return;}
    switch(s.call_step) {
    case 1:if(!wr(DHCSR,0xa05f0003))goto swd;s.call_step=2;break;
    case 2:if(!rd(DHCSR,&v))goto swd;if(v&0x20000)s.call_step=3;break;
    case 3:if(!wr(DCRDR,s.reg_values[s.reg_index]))goto swd;s.call_step=4;break;
    case 4:if(!wr(DCRSR,s.reg_ids[s.reg_index]|0x10000))goto swd;s.call_step=5;break;
    case 5:
        if(!rd(DHCSR,&v))goto swd;
        if(v&0x10000) {s.reg_index++;s.call_step=s.reg_index<s.reg_count?3:6;}break;
    case 6:if(!wr(0xe000ed30,0x1f))goto swd;s.call_step=7;break;
    case 7:if(!wr(DHCSR,0xa05f0001))goto swd;s.call_step=8;break;
    case 8:if(!rd(DHCSR,&v))goto swd;if(v&0x20000)s.call_step=9;break;
    case 9:if(!wr(DCRSR,15))goto swd;s.call_step=10;break;
    case 10:if(!rd(DHCSR,&v))goto swd;if(v&0x10000)s.call_step=11;break;
    case 11:
        if(!rd(DCRDR,&v))goto swd;
        s.call_pc=v;
        if((v&~1u)!=BASE+P->bkpt && (v&~1u)!=BASE+P->bkpt+2) {finish(RM_FLASH_FAILED,RM_FLASH_ALGORITHM);return;}
        s.call_step=12;break;
    case 12:if(!wr(DCRSR,0))goto swd;s.call_step=13;break;
    case 13:if(!rd(DHCSR,&v))goto swd;if(v&0x10000)s.call_step=14;break;
    case 14:
        if(!rd(DCRDR,&v))goto swd;
        if(v) {finish(RM_FLASH_FAILED,RM_FLASH_ALGORITHM);return;}
        s.call_step=0;s.call_done=true;break;
    default:finish(RM_FLASH_FAILED,RM_FLASH_STATE);break;
    }
    return;
swd:finish(RM_FLASH_FAILED,RM_FLASH_SWD);
}
bool rmlink_flash_run(void) {
    if(!rmlink_flash_busy())return false;
    if(s.cancel) {finish(RM_FLASH_CANCELLED,RM_FLASH_CANCEL);return true;}
    if(io.now()-s.start>=(P->id==1?120000000u:600000000u)) {finish(RM_FLASH_FAILED,RM_FLASH_TIMEOUT);return true;}
    if(s.call_step) {call_run();return true;}
    uint32_t v;uint8_t data[32];size_t n;
    switch(s.state) {
    case RM_FLASH_PREFLIGHT:
        if(s.step==0) {if(!rd(0xe000ed00,&v))goto swd;if(((v>>4)&0xfff)!=P->core_part)goto target;s.step++;}
        else if(s.step==1) {if(!rd(P->id_address,&v))goto swd;if((v&0xfff)!=P->device_id)goto target;s.step++;}
        else if(s.step==2) {if(!rd(P->size_address&~3u,&v))goto swd;if(((v>>((P->size_address&3)*8))&0xffff)!=P->flash_size/1024)goto target;s.step++;}
        else if(s.step<7) {
            if(s.step-3<P->option_count && !rd(P->options[s.step-3],&s.options[s.step-3]))goto swd;
            s.step++;
        }
        else if(s.step==7) {
            if(whole_image()) {if(!rd(0x40022020,&v))goto swd;if((v&0xffff)!=0xffff)goto target;}
            s.touched=true;if(!wr(DHCSR,0xa05f0003))goto swd;s.call_deadline=io.now()+1000000;s.step++;
        }
        else if(s.step==8) {if(!rd(DHCSR,&v))goto swd;if(v&0x20000)s.step++;else if(io.now()>=s.call_deadline)goto timeout;}
        /* Clear the application's active exceptions and PSP/FPU context
         * before loading the RAM algorithm. Vector catch prevents its IRQs
         * from running between SYSRESETREQ and the halted reset state. */
        else if(s.step==9) {if(!rd(DEMCR,&s.demcr))goto swd;s.step++;}
        else if(s.step==10) {
            s.restore_demcr=true;
            if(!wr(DEMCR,s.demcr|1))goto swd;
            s.step++;
        }
        else if(s.step==11) {
            if(!wr(AIRCR,0x05fa0004))goto swd;
            s.call_deadline=io.now()+1000000;s.step++;
        }
        else if(s.step==12) {
            if(!rd(DHCSR,&v))goto swd;
            if((v&0x02020000)==0x20000)s.step++;
            else if(io.now()>=s.call_deadline)goto timeout;
        }
        else if(s.step==13) {
            if(!wr(DEMCR,s.demcr))goto swd;
            s.restore_demcr=false;s.step++;
        }
        else if(s.step==14) {
            if(!rd(0xe0002000,&v))goto swd;
            if((v>>28)>1)goto target;
            s.fp_count=((v>>4)&15)|((v>>8)&0x70);if(s.fp_count>32)goto target;s.step++;
        }else if(s.step<15+s.fp_count) {if(!wr(0xe0002008+4*(s.step-15),0))goto swd;s.step++;}
        else phase(s.manifest?RM_FLASH_COMPARE:RM_FLASH_LOAD);
        break;
    case RM_FLASH_COMPARE:
        if(s.scan==s.scan_end) {
            uint32_t size=rmlink_target_sector_size(s.address+s.scan);
            if(!size || size>s.length-s.scan)goto target;
            /* EXPECT_SECTOR temporarily stores each digest in its own cache
             * slot. Save it before replacing the slot with target bytes. */
            memcpy(s.expected,s.image+s.scan,32);
            s.scan_end+=size;
        }
        n=s.scan_end-s.scan;if(n>sizeof(data))n=sizeof(data);
        s.error_address=s.address+s.scan;
        if(!io.read(s.error_address,s.image+s.scan,n))goto swd;
        s.scan+=n;
        if(s.scan==s.scan_end) {
            uint8_t digest[32];
            if(!io.sha256(s.image+s.offset,s.scan-s.offset,digest)) {
                finish(RM_FLASH_FAILED,RM_FLASH_HASH);return true;
            }
            if(memcmp(s.expected,digest,32))s.changed[s.sector_count/8]|=1u<<(s.sector_count%8);
            s.sector_count++;s.offset=s.scan;
            if(s.scan==s.length) {
                s.compare_us=io.now()-s.phase_start;
                phase(RM_FLASH_WAIT_PLAN);
            }
        }
        break;
    case RM_FLASH_WAIT_PLAN:return false;
    case RM_FLASH_LOAD:
        if(s.code_offset<P->code_size) {
            n=P->code_size-s.code_offset;if(n>32)n=32;
            s.error_address=BASE+s.code_offset;
            enum ram_write_result result=write_ram(s.error_address,P->code+s.code_offset,n);
            if(result==RAM_WRITE_FAILED)goto swd;
            if(result==RAM_WRITE_RESTART)break;
            s.code_offset+=n;
        }else if(!s.step) {call_begin(P->init,s.address,8000000,2,3);s.step=1;}
        else if(s.call_done)phase(RM_FLASH_ERASE);
        break;
    case RM_FLASH_ERASE:
        if(!s.step) {
            if(!select_sector())goto target;
            s.flags|=1;
            s.erasing_mass=!s.pipeline && whole_image() && !s.mass_erased && !s.recovery_erase;
            if(s.erasing_mass) {call_begin(P->erase_chip,s.address,s.length,0x524d4c4b,3);}
            else {
                call_begin(P->erase,s.address+s.offset,0,0,1);
            }
            s.step=1;
        }
        else if(s.call_done) {
            s.erase_operations++;
            if(s.erasing_mass) {s.erased=P->sector_count;s.mass_erased=true;}
            else if(!s.recovery_erase)s.erased++;
            s.recovery_erase=false;s.buffer_offset=0;
            phase(s.pipeline && s.sealed<s.sector_end?RM_FLASH_WAIT_SECTOR:RM_FLASH_PROGRAM);
        }
        break;
    case RM_FLASH_WAIT_SECTOR:
        if(s.sealed<s.sector_end)return false; /* Sleep until packet or deadline. */
        phase(RM_FLASH_PROGRAM);
        break;
    case RM_FLASH_PROGRAM:
        if(s.buffer_offset<PAGE) {
            n=PAGE-s.buffer_offset;if(n>32)n=32;
            s.error_address=BUFFER+s.buffer_offset;
            enum ram_write_result result=write_ram(s.error_address,s.image+s.offset+s.buffer_offset,n);
            if(result==RAM_WRITE_FAILED)goto swd;
            if(result==RAM_WRITE_RESTART)break;
            s.buffer_offset+=n;
        }else if(!s.step) {call_begin(P->program,s.address+s.offset,PAGE,BUFFER,3);s.step=1;}
        else if(s.call_done) {s.programmed+=PAGE;phase(RM_FLASH_PAGE_VERIFY);}
        break;
    case RM_FLASH_PAGE_VERIFY:
        /* ProgramPage status is checked above. Full-image probe readback
         * remains mandatory for every target, independent of page size. */
        s.offset+=PAGE;s.buffer_offset=0;
        if(s.sector_recovery_start && s.offset>=s.sector_end) {
            s.recovery_us+=io.now()-s.sector_recovery_start;s.sector_recovery_start=0;
        }
        if(s.offset==s.sector_end)s.offset=next_changed(s.offset);
        phase(s.offset<s.length?((s.mass_erased || s.offset<s.sector_end)?RM_FLASH_PROGRAM:RM_FLASH_ERASE):RM_FLASH_VERIFY);
        break;
    case RM_FLASH_VERIFY:
        if(!s.step) {call_begin(P->uninit,2,0,0,1);s.step=1;}
        else if(s.step==1) {if(s.call_done)s.step=2;}
        else if(s.verified<s.length) {
            n=s.length-s.verified;if(n>32)n=32;
            s.error_address=s.address+s.verified;
            if(!io.read(s.error_address,data,n))goto swd;
            if(memcmp(data,s.image+s.verified,n)) {finish(RM_FLASH_FAILED,RM_FLASH_MISMATCH);return true;}
            s.verified+=n;
        }else {s.flags|=2;phase(RM_FLASH_RESET);}
        break;
    case RM_FLASH_RESET:
        if(s.step<4) {
            if(s.step<P->option_count) {
                if(!rd(P->options[s.step],&v))goto swd;
                if(v!=s.options[s.step]) {finish(RM_FLASH_FAILED,RM_FLASH_OPTIONS);return true;}
            }s.step++;
        }else if(s.step==4 && !s.reset_after) {s.flags|=4;finish(RM_FLASH_COMPLETE,0);}
        else if(s.step==4) {if(!wr(0xe000ed0c,0x05fa0004))goto swd;s.reset_at=io.now()+20000;s.step++;}
        else if(s.step==5 && io.now()>=s.reset_at) {if(!wr(DHCSR,0xa05f0001))goto swd;s.call_deadline=io.now()+1000000;s.step++;}
        else if(s.step==6) {if(!rd(DHCSR,&v))goto swd;if(!(v&0x20000))finish(RM_FLASH_COMPLETE,0);else if(io.now()>=s.call_deadline)goto timeout;}
        break;
    default:finish(RM_FLASH_FAILED,RM_FLASH_STATE);break;
    }
    return true;
swd:finish(s.cancel?RM_FLASH_CANCELLED:RM_FLASH_FAILED,s.cancel?RM_FLASH_CANCEL:RM_FLASH_SWD);return true;
target:finish(RM_FLASH_FAILED,RM_FLASH_TARGET);return true;
timeout:finish(RM_FLASH_FAILED,RM_FLASH_TIMEOUT);return true;
}
size_t rmlink_flash_command(uint8_t transport,uint32_t session,const uint8_t *r,size_t len,
    uint8_t *out,size_t capacity,const rmlink_owner_t *owner,bool may_start) {
    out[0]=0x82;out[1]=len>1?r[1]:255;out[2]=RM_FLASH_ARGUMENT;
    if(len<2 || capacity<64 || capacity>RMLINK_PACKET_SIZE || len>capacity)return 3;
    if(!r[1]) {
        out[2]=0;out[3]=P->id==1?1:2;out[4]=P->id;w32(out+5,P->flash_size);out[9]=(uint8_t)PAGE;out[10]=(uint8_t)(PAGE>>8);
        out[11]=(uint8_t)(capacity-16);out[12]=(capacity-16)>>8;out[13]=(P->erase_chip!=UINT32_MAX?15:7)|16|32|64|128;return 14;
    }
    if(!rmlink_owner_matches(owner,transport,session) ||
       (s.session && (s.session!=session || s.transport!=transport))) {out[2]=RM_FLASH_OWNER;return 3;}
    if(len<6 || !u32(r+2))return 3;
    uint32_t id=u32(r+2);
    if(r[1]==1) {
        if(rmlink_flash_busy()) {out[2]=RM_FLASH_BUSY;return 3;}
        if(len<46)return 3;
        uint32_t address=u32(r+6),size=u32(r+10);
        if(!rmlink_target_flash_range(address,size))return 3;
        if(!PAGE || (PAGE&3) || (address-P->flash_base)%PAGE || size%PAGE)return 3;
        for(unsigned i=0;i<P->sector_count;i++) {
            if(P->sectors[i].address>=address && P->sectors[i].address-address<size && P->sectors[i].size%PAGE)return 3;
        }
        if(s.id==id && s.state) {out[2]=RM_FLASH_STATE;return 3;}
        if(s.image)io.release(s.image);
        memset(&s,0,sizeof(s));rmlink_target_lock(false);s.image=io.allocate(size);
        if(!s.image) {out[2]=RM_FLASH_MEMORY;return 3;}
        s.transport=transport;s.session=session;s.id=id;s.address=address;s.length=size;
        /* Old native-USB requests are zero padded: an explicit marker keeps
         * their historical reset/run behaviour intact. */
        s.reset_after=!(len>=48 && r[46]==0xa5) || r[47]!=0;
        rmlink_target_lock(true);
        memcpy(s.digest,r+14,32);phase(RM_FLASH_UPLOAD);out[2]=0;return 3;
    }
    if(id!=s.id || !s.state) {out[2]=RM_FLASH_STATE;return 3;}
    if(r[1]==5) { /* STATUS: fixed 46 bytes fits native USB64. */
        out[2]=0;out[3]=s.state;out[4]=s.error;out[5]=s.flags;w32(out+6,s.id);
        w32(out+10,s.address);w32(out+14,s.length);w32(out+18,s.uploaded);w32(out+22,s.erased);
        w32(out+26,s.programmed);w32(out+30,s.verified);
        w64(out+34,s.start?(rmlink_flash_busy()?io.now():s.end)-s.start:0);w32(out+42,s.error_address);return 46;
    }
    if(r[1]==9) {
        out[2]=0;int index=timing_index(s.state);
        for(unsigned i=0;i<7;i++)w64(out+3+i*8,s.timings[i]+((int)i==index?io.now()-s.phase_start:0));
        if(uploading())w64(out+3,io.now()-s.upload_start);
        return 59;
    }
    if(r[1]==10) {
        out[2]=0;out[3]=1;out[4]=s.recovery_state;out[5]=s.retry_attempt;out[6]=s.downgraded;
        w32(out+7,s.requested_clock_hz);w32(out+11,io.swj_clock?io.swj_clock(0):0);
        w32(out+15,s.ram_retries);w32(out+19,s.retry_address);
        w32(out+23,s.recovery_address);w32(out+27,s.recovery_size);
        w32(out+31,s.erase_operations);
        w64(out+35,s.recovery_us+(s.sector_recovery_start?io.now()-s.sector_recovery_start:0));
        return 43;
    }
    if(r[1]==6) {
        if(rmlink_flash_busy())s.cancel=true;
        else if(s.state==RM_FLASH_UPLOAD || s.state==RM_FLASH_READY)finish(RM_FLASH_CANCELLED,RM_FLASH_CANCEL);
        else {out[2]=RM_FLASH_STATE;return 3;}out[2]=0;return 3;
    }
    if(r[1]==RM_FLASH_EXPECT_SECTOR) {
        if(s.state!=RM_FLASH_UPLOAD || s.received || s.manifest==s.length) {out[2]=RM_FLASH_STATE;return 3;}
        uint32_t size=rmlink_target_sector_size(s.address+s.manifest);
        if(len<42 || u32(r+6)!=s.manifest || size<32 || size>s.length-s.manifest)return 3;
        memcpy(s.image+s.manifest,r+10,32);
        s.manifest+=size;out[2]=0;return 3;
    }
    if(r[1]==RM_FLASH_PLAN) {
        if(s.state!=RM_FLASH_WAIT_PLAN || s.cancel) {out[2]=RM_FLASH_STATE;return 3;}
        out[2]=0;w32(out+3,s.id);out[7]=s.sector_count;
        memcpy(out+8,s.changed,32);w64(out+40,s.compare_us);return 48;
    }
    if(r[1]==RM_FLASH_START_PIPELINE && s.state==RM_FLASH_WAIT_PLAN) {
        /* Do not erase until the host has accepted the exact change map. */
        if(s.cancel || len<38 || memcmp(r+6,s.changed,32))return 3;
        s.offset=s.sealed=s.received=next_changed(0);
        if(s.offset==s.length) {
            uint8_t digest[32];
            if(!io.sha256(s.image,s.length,digest) || memcmp(digest,s.digest,32)) {
                finish(RM_FLASH_FAILED,RM_FLASH_HASH);out[2]=RM_FLASH_HASH;return 3;
            }
            s.verified=s.length;s.flags|=2;phase(RM_FLASH_RESET);
        }else {
            s.upload_start=io.now();phase(RM_FLASH_LOAD);
        }
        out[2]=0;return 3;
    }
    if(r[1]==2) {
        if(s.manifest && !uploading()) {out[2]=RM_FLASH_STATE;return 3;}
        if(s.state!=RM_FLASH_UPLOAD && !uploading()) {out[2]=RM_FLASH_STATE;return 3;}
        if(len<16)return 3;
        uint32_t offset=u32(r+6);size_t n=r[10]|(size_t)r[11]<<8;
        if(!n || n>capacity-16 || len<16+n || offset>s.length || n>s.length-offset || offset>s.received)return 3;
        if(crc32(r+16,n)!=u32(r+12)) {out[2]=RM_FLASH_CRC;return 3;}
        if(offset<s.received) {if(n>s.received-offset || memcmp(s.image+offset,r+16,n))return 3;}
        else {
            if(s.manifest && offset+n>s.sealed+rmlink_target_sector_size(s.address+s.sealed))return 3;
            memcpy(s.image+offset,r+16,n);s.received+=n;s.uploaded+=n;
        }
        out[2]=0;w32(out+3,s.received);return 7;
    }
    if(r[1]==RM_FLASH_SEAL_SECTOR) {
        if(!uploading()) {out[2]=RM_FLASH_STATE;return 3;}
        uint32_t n=rmlink_target_sector_size(s.address+s.sealed);
        /* The last sector is released only by the full-image SEAL. */
        if(len<42 || u32(r+6)!=s.sealed || !n || n>=s.length-s.sealed || n>s.received-s.sealed)return 3;
        uint32_t next=next_changed(s.sealed+n);
        if(s.manifest && (next==s.length || s.received!=s.sealed+n))return 3;
        uint8_t digest[32];
        if(!io.sha256(s.image+s.sealed,n,digest) || memcmp(digest,r+10,32)) {
            finish(RM_FLASH_FAILED,RM_FLASH_HASH);out[2]=RM_FLASH_HASH;return 3;
        }
        s.sealed=next;if(s.manifest)s.received=next;
        out[2]=0;return 3;
    }
    if(r[1]==3) {
        if(s.manifest && (!uploading() || s.received!=s.sealed+rmlink_target_sector_size(s.address+s.sealed)
            || next_changed(s.received)!=s.length)) {out[2]=RM_FLASH_STATE;return 3;}
        if((s.state!=RM_FLASH_UPLOAD && !uploading()) || (!s.manifest && s.received!=s.length)) {out[2]=RM_FLASH_STATE;return 3;}
        uint8_t digest[32];if(!io.sha256(s.image,s.length,digest) || memcmp(digest,s.digest,32)) {
            finish(RM_FLASH_FAILED,RM_FLASH_HASH);out[2]=RM_FLASH_HASH;return 3;
        }
        if(s.pipeline) {s.sealed=s.length;s.timings[0]=io.now()-s.upload_start;}
        else phase(RM_FLASH_READY);
        out[2]=0;return 3;
    }
    if(r[1]==4 || r[1]==RM_FLASH_START_PIPELINE || r[1]==RM_FLASH_START_COMPARE) {
        bool pipeline=r[1]!=4;
        if(r[1]==RM_FLASH_START_COMPARE?s.manifest!=s.length:s.manifest!=0) {out[2]=RM_FLASH_STATE;return 3;}
        if(pipeline?(s.state!=RM_FLASH_UPLOAD || s.received):s.state!=RM_FLASH_READY) {out[2]=RM_FLASH_STATE;return 3;}
        if(!may_start) {out[2]=RM_FLASH_BUSY;return 3;}
        s.pipeline=pipeline;
        s.requested_clock_hz=io.swj_clock?io.swj_clock(0):0;
        s.start=io.now();if(!s.manifest)s.upload_start=s.start;
        phase(RM_FLASH_PREFLIGHT);out[2]=0;return 3;
    }
    return 3;
}
