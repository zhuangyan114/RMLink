/* Native tests for production commands with a failure-injecting NVS adapter. */
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../../firmware/main/rmlink_lan.h"

static bool fail;
static unsigned writes;
static lan_t s;
static wifi_list_t saved;
static lan_alias_t alias;
static uint8_t out[64];
static bool store(const char *name,const void *p,size_t n)
{
    if (fail) return false;
    ++writes;
    if (!strcmp(name,"wifi_v2")) {assert(n==sizeof(saved)); memcpy(&saved,p,n);}
    if (!strcmp(name,"alias")) {assert(n==sizeof(alias)); memcpy(&alias,p,n);}
    return true;
}
static void boot(void)
{
    s=(lan_t){.save=store,.saved=saved,.alias=alias,.peers.version=1};
    if (!s.saved.version) s.saved.version=2;
    assert(lan_valid(&s));
    lan_reset(&s);
}
static int send(bool usb,unsigned op,const uint8_t *data,unsigned n)
{
    uint8_t cmd[64]={0x80,op,3,7,0,n};
    for (;;) {
        unsigned size=n-cmd[4];
        if (size>48) size=48;
        cmd[6]=size;
        if (size) memcpy(cmd+7,data+cmd[4],size);
        assert(lan_command(&s,usb,false,true,1000,cmd,7+size,out)==3);
        if (!size || out[2]) return out[2];
        cmd[4]+=size;
    }
}
static int network(bool usb,int action,const char *name,int pos)
{
    unsigned len=strlen(name);
    uint8_t data[108]={action,pos,len,1,2,3,4,5,6,7,8};
    memcpy(data+11,name,len);
    if (action<=2) {memcpy(data+11+len,"abcdefgh",8);len+=8;}
    return send(usb,0x17,data,len+11);
}
int main(void)
{
    boot();
    uint8_t utf8[129]={1};
    for (unsigned i=1;i<sizeof(utf8);i+=4) memcpy(utf8+i,"\xf0\x9f\x8d\x81",4);
    assert(send(true,0x15,utf8,sizeof(utf8))==0);
    assert(s.alias.length==128 && writes==1);
    boot();
    assert(send(false,0x15,utf8,sizeof(utf8))==6);
    utf8[0]=0;
    assert(!send(false,0x15,utf8,sizeof(utf8)) && writes==1);
    uint8_t control[]={0,'X',27};
    assert(send(false,0x15,control,sizeof(control))==1);
    assert(send(false,0x15,utf8,128)==1);
    assert(!send(true,0x15,utf8,1));
    boot();
    assert(!s.alias.length && s.alias.version);
    utf8[0]=1;
    assert(send(true,0x15,utf8,5)==6);
    uint8_t part[]={0x80,0x15,2,3,0,2,1,0};
    lan_command(&s,true,false,true,0,part,sizeof(part),out);
    assert(!out[2]);
    part[4]=1;part[7]='a';
    lan_command(&s,false,false,true,10,part,sizeof(part),out);
    assert(out[2]==1);
    lan_command(&s,true,false,true,5001,part,sizeof(part),out);
    assert(out[2]==1);
    assert(!network(true,0,"lab",0));
    assert(!network(true,1,"mobile",0));
    assert(!network(true,1,"mobile",0) && s.saved.count==2);
    boot();
    assert(lan_tick(&s,0,false,false));
    assert(!lan_tick(&s,11999,false,false));
    assert(lan_tick(&s,12000,false,false) && !strcmp(s.current.ssid,"mobile"));
    assert(lan_tick(&s,12001,false,false));
    assert(!lan_tick(&s,12002,false,true) && s.retry_at==17002);
    assert(!lan_tick(&s,17001,false,false));
    assert(lan_tick(&s,17002,false,false));
    assert(!lan_tick(&s,17003,true,false));
    assert(!network(false,3,"mobile",1) && !strcmp(s.current.ssid,"lab"));
    assert(network(false,5,"lab",0)==2);
    assert(network(false,4,"mobile",0)==7);
    assert(!lan_tick(&s,1349,true,false));
    assert(lan_tick(&s,1350,true,false) && !strcmp(s.current.ssid,"mobile"));
    assert(lan_tick(&s,61000,true,false) && !strcmp(s.current.ssid,"lab"));
    assert(network(false,0,"new",0)==7 && s.saved.count==2);
    boot(); /* power cut during trial */
    assert(s.saved.count==2 && !strcmp(s.current.ssid,"mobile"));
    assert(network(false,0,"new",0)==7);
    assert(lan_tick(&s,1500,false,false));
    uint8_t confirm[]={6,1,2,3,4,5,6,7,8};
    confirm[1]++;
    assert(send(false,0x17,confirm,sizeof(confirm))==6);
    confirm[1]--;
    assert(!send(false,0x17,confirm,sizeof(confirm)));
    boot();
    assert(s.saved.count==3 && !strcmp(s.current.ssid,"new"));
    fail=true;
    assert(network(true,5,"new",0)==5 && s.saved.count==3);
    fail=false;
    assert(!network(true,5,"new",0) && s.saved.count==2);
    uint8_t read[]={0x80,0x16,0};
    assert(lan_command(&s,false,false,true,0,read,3,out)==12);
    assert(!memcmp(out+6,"mobile",6));
    for (int i=0;i<8;i++) {
        char name[2]={'a'+i,0};
        assert(network(true,1,name,0)==(i<6?0:4));
        uint8_t peer[32]={i};
        assert(!lan_register(&s,peer) && !lan_register(&s,peer));
    }
    uint8_t ninth[32]={9};
    assert(lan_register(&s,ninth)==4);
    uint8_t clear[]={0x80,0x18,2};
    lan_command(&s,false,false,true,0,clear,3,out); assert(out[2]==2);
    lan_command(&s,true,true,true,0,clear,3,out); assert(out[2]==3);
    lan_command(&s,true,false,true,0,clear,3,out); assert(!out[2] && !s.peers.count);
    puts("LAN settings passed: alias, staging, power loss, selection, rollback, peers");
    return 0;
}
