/* SPDX-License-Identifier: Apache-2.0 */
#include "rmlink_lan.h"
#include <string.h>

static bool valid_alias(const uint8_t *p, size_t n)
{
    unsigned chars = 0;
    while (n) {
        uint32_t cp = *p++;
        --n;
        if (++chars > 32 || cp < 32 || cp == 127) return false;
        if (cp < 128) continue;
        if (cp < 0xc2 || cp > 0xf4) return false;
        unsigned extra = cp < 0xe0 ? 1 : cp < 0xf0 ? 2 : 3;
        if (n < extra) return false;
        cp &= 0x7f >> (extra + 1);
        n -= extra;
        for (unsigned i=0; i<extra; ++i) {
            if ((*p & 0xc0) != 0x80) return false;
            cp = (cp << 6) | (*p++ & 63);
        }
        if ((extra == 2 && cp < 0x800) || (extra == 3 && cp < 0x10000) ||
            (cp >= 0xd800 && cp <= 0xdfff) || cp > 0x10ffff ||
            (cp >= 128 && cp <= 159)) return false;
    }
    return true;
}

static int find(const wifi_list_t *list, const char *ssid)
{
    for (unsigned i=0; i<list->count; ++i)
        if (!strcmp(ssid, list->items[i].ssid)) return (int)i;
    return -1;
}

bool lan_valid(const lan_t *s)
{
    if (s->saved.version != 2 || s->saved.count > LAN_LIMIT ||
        s->peers.version != 1 || s->peers.count > LAN_LIMIT ||
        s->alias.version > 1 || s->alias.length > LAN_ALIAS_MAX ||
        s->alias.text[s->alias.length] ||
        !valid_alias((const uint8_t *)s->alias.text, s->alias.length)) return false;
    for (unsigned i=0; i<s->saved.count; ++i) {
        const credentials_t *e = &s->saved.items[i];
        if (e->version != 1 || !e->ssid[0] || !memchr(e->ssid,0,sizeof(e->ssid)) ||
            !memchr(e->password,0,sizeof(e->password)) ||
            (e->password[0] && strlen(e->password)<8) || find(&s->saved,e->ssid)!=(int)i)
            return false;
    }
    return true;
}

int lan_peer(const lan_t *s, const uint8_t hash[32])
{
    for (int i=0; i<s->peers.count; ++i) {
        uint8_t diff=0;
        for (int j=0; j<32; ++j) diff |= hash[j]^s->peers.hashes[i][j];
        if (!diff) return i;
    }
    return -1;
}

uint8_t lan_register(lan_t *s, const uint8_t hash[32])
{
    if (lan_peer(s,hash)>=0) return 0;
    lan_peers_t next=s->peers;
    if (next.count>=LAN_LIMIT) return 4;
    memcpy(next.hashes[next.count++],hash,32);
    if (!s->save("peers",&next,sizeof(next))) return 5;
    s->peers=next;
    return 0;
}

static uint8_t set_alias(lan_t *s,const uint8_t *data,unsigned n)
{
    if (!n || data[0]>1 || n-1>LAN_ALIAS_MAX || !valid_alias(data+1,n-1)) return 1;
    if (data[0] && s->alias.version) return 6; /* Conditional migration. */
    lan_alias_t a={.version=1,.length=n-1};
    memcpy(a.text,data+1,n-1);
    if (!memcmp(&s->alias,&a,sizeof(a))) return 0;
    if (!s->save("alias",&a,sizeof(a))) return 5;
    s->alias=a;
    s->dirty=true;
    return 0;
}

static void select_entry(lan_t *s, const credentials_t *e)
{
    s->current=*e;
    s->online=false;
    s->trying=false;
    s->retry_at=0;
    ++s->revision;
}

void lan_reset(lan_t *s)
{
    s->trial_deadline=s->switch_at=0;
    memset(&s->trial,0,sizeof(s->trial));
    s->index=s->failures=0;
    select_entry(s,&s->saved.items[0]);
}

static void rollback(lan_t *s)
{
    s->trial_deadline=s->switch_at=0;
    s->index=s->failures=0;
    select_entry(s,&s->previous);
    memset(&s->trial,0,sizeof(s->trial));
}

bool lan_tick(lan_t *s, int64_t now, bool up, bool auth_failed)
{
    if (s->trial_deadline && now>=s->trial_deadline) {
        rollback(s);
        return true;
    }
    if (s->switch_at) {
        if (now<s->switch_at) return false;
        s->switch_at=0;
        select_entry(s,&s->trial.items[s->index]);
        return true;
    }
    if (!s->current.ssid[0]) return false;
    if (up) {
        s->online=true;
        s->failures=0;
        return false;
    }
    if (s->online) {
        if (s->trial_deadline) rollback(s);
        else lan_reset(s);
        return true;
    }
    if (s->retry_at && now<s->retry_at) return false;
    if (!s->trying) {
        s->trying=true;
        s->connect_deadline=now+12000;
        return true;
    }
    if (!auth_failed && now<s->connect_deadline) return false;
    if (s->trial_deadline) {
        rollback(s);
        return true;
    }
    if (++s->index>=s->saved.count) {
        static const unsigned delay[]={5000,10000,20000,30000};
        s->index=0;
        select_entry(s,&s->saved.items[0]);
        s->retry_at=now+delay[s->failures];
        if (s->failures<3) ++s->failures;
        return false;
    }
    select_entry(s,&s->saved.items[s->index]);
    return true;
}

static uint8_t commit(lan_t *s, const wifi_list_t *next)
{
    if (!memcmp(next,&s->saved,sizeof(*next))) return 0;
    if (!s->save("wifi_v2",next,sizeof(*next))) return 5;
    s->saved=*next;
    return 0;
}

static void move(wifi_list_t *l,int from,int to)
{
    credentials_t e=l->items[from];
    if (from<to) memmove(l->items+from,l->items+from+1,(to-from)*sizeof(e));
    if (from>to) memmove(l->items+to+1,l->items+to,(from-to)*sizeof(e));
    l->items[to]=e;
}

uint8_t lan_configure(lan_t *s, const credentials_t *entry)
{
    if (s->trial_deadline) return 3;
    wifi_list_t next=s->saved;
    int i=find(&next,entry->ssid);
    if (i<0) {
        if (next.count==LAN_LIMIT) return 4;
        i=next.count++;
    }
    next.items[i]=*entry;
    move(&next,i,0);
    uint8_t rc=commit(s,&next);
    if (!rc) lan_reset(s);
    return rc;
}

/* [action, position, ssid_len, <8 byte trial id>, ssid, password] */
static uint8_t profile(lan_t *s,bool usb,bool up,int64_t now,const uint8_t *p,unsigned n)
{
    if (n==9 && p[0]==6) {
        if (!s->trial_deadline || s->switch_at || !up || now>=s->trial_deadline ||
            memcmp(p+1,s->trial_key,8)) return 6;
        uint8_t rc=commit(s,&s->trial);
        if (rc) rollback(s);
        else { s->trial_deadline=0; memset(&s->trial,0,sizeof(s->trial)); }
        return rc;
    }
    if (s->trial_deadline) return 3;
    if (n<11 || p[0]>5 || !p[2] || p[2]>32 || n<11u+p[2] || memchr(p+11,0,n-11)) return 1;
    const unsigned op=p[0], len=n-11-p[2];
    if (len>63 || (len && (len<8 || op>2))) return 1;
    credentials_t e={.version=1};
    memcpy(e.ssid,p+11,p[2]);
    memcpy(e.password,p+11+p[2],len);
    wifi_list_t next=s->saved;
    int i=find(&next,e.ssid);
    if (i<0) {
        if (op>=2) return 6;
        if (next.count==LAN_LIMIT) return 4;
        i=next.count++;
    }
    bool active=!strcmp(e.ssid,s->current.ssid);
    bool change=op==0 || op==4;
    if (op<=2) {
        if (active && memcmp(&next.items[i],&e,sizeof(e))) change=true;
        next.items[i]=e;
        if (!op) { move(&next,i,0); i=0; }
    } else if (op==3) {
        if (!p[1] || p[1]>next.count) return 1;
        move(&next,i,p[1]-1);
    } else if (op==5) {
        if (active && !usb) return 2;
        move(&next,i,next.count-1);
        memset(&next.items[--next.count],0,sizeof(e));
    }
    if (change && !usb) {
        if (!up) return 3;
        s->trial=next;
        s->previous=s->current;
        s->index=i;
        memcpy(s->trial_key,p+3,8);
        s->trial_deadline=now+60000;
        s->switch_at=now+350;
        return 7;
    }
    uint8_t rc=commit(s,&next);
    if (!rc && (change || (active && op==5) || !up)) {
        lan_reset(s);
        if (change && i) {
            s->index=i;
            select_entry(s,&next.items[i]);
        }
    }
    return rc;
}

static uint8_t stage(lan_t *s,bool usb,bool up,int64_t now,const uint8_t *r,size_t n)
{
    lan_staging_t *a=&s->stage[usb];
    if (n<7 || n!=7u+r[6] || !r[5] || r[5]>sizeof(a->data)) return 1;
    uint16_t tx=r[2]|((uint16_t)r[3]<<8);
    if (!r[4] && r[6]) {
        *a=(lan_staging_t){.op=r[1],.tx=tx,.total=r[5],.expires=now+5000};
    }
    if (now>=a->expires || a->op!=r[1] || tx!=a->tx || r[4]!=a->used ||
        r[5]!=a->total || a->used+r[6]>a->total) return 1;
    if (r[6]) {
        memcpy(a->data+a->used,r+7,r[6]);
        a->used+=r[6];
        return 0;
    }
    if (a->used!=a->total) return 1;
    uint8_t rc=r[1]==0x15 ? set_alias(s,a->data,a->used) :
        profile(s,usb,up,now,a->data,a->used);
    memset(a,0,sizeof(*a));
    return rc;
}

size_t lan_command(lan_t *s,bool usb,bool busy,bool up,int64_t now,
                   const uint8_t *r,size_t n,uint8_t *out)
{
    out[0]=0x80; out[1]=r[1]; out[2]=1;
    if (r[1]==0x14 && n==3 && r[2]<=s->alias.length) {
        unsigned size=s->alias.length-r[2];
        if (size>56) size=56;
        out[2]=0; out[3]=s->alias.version; out[4]=s->alias.length;
        memcpy(out+5,s->alias.text+r[2],size);
        return 5+size;
    }
    if (r[1]==0x16 && n==3) {
        const wifi_list_t *list = s->trial_deadline ? &s->trial : &s->saved;
        if (r[2]>=list->count && r[2]) return 3;
        out[2]=0; out[3]=list->count;
        out[4]=up && !s->switch_at ? find(list,s->current.ssid)+1 : 0;
        out[5]=!!s->trial_deadline;
        size_t size=list->count ? strlen(list->items[r[2]].ssid) : 0;
        memcpy(out+6,list->items[r[2]].ssid,size);
        return 6+size;
    }
    if (r[1]==0x1a && n==2) {
        out[2]=0; out[3]=s->reason; out[4]=s->failures; out[5]=!!s->trial_deadline;
        return 6;
    }
    if (r[1]==0x18 && n==4 && r[2]==0) {
        if (r[3]>=s->peers.count && r[3]) return 3;
        out[2]=0; out[3]=s->peers.count;
        if (!s->peers.count) return 4;
        memcpy(out+4,s->peers.hashes[r[3]],8);
        return 12;
    }
    if (busy) { out[2]=3; return 3; }
    if (r[1]==0x15 || r[1]==0x17) out[2]=stage(s,usb,up,now,r,n);
    if (r[1]==0x18 && n>=3) {
        lan_peers_t next=s->peers;
        if (r[2]==2 && n==3 && usb) memset(&next,0,sizeof(next));
        else if (r[2]==1 && n==11) {
            int i=0;
            while (i<next.count && memcmp(next.hashes[i],r+3,8)) ++i;
            if (i==next.count) { out[2]=6; return 3; }
            --next.count;
            if (i!=next.count) memcpy(next.hashes[i],next.hashes[next.count],32);
            memset(next.hashes[next.count],0,32);
        } else { out[2]=2; return 3; }
        next.version=1;
        if (s->save("peers",&next,sizeof(next))) { s->peers=next; out[2]=0; }
        else out[2]=5;
    }
    return 3;
}
