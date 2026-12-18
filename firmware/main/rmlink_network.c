/* SPDX-License-Identifier: Apache-2.0
 * Network lifecycle and CMSIS-DAP TCP framing reference bkuschak/cmsis_dap_tcp_esp32.
 * See docs/source-audit.md for pinned references. SWD requests use the upstream executor.
 */
#include "sdkconfig.h"
#if CONFIG_RMLINK_WIFI_ENABLED
#ifdef RMLINK_NETWORK_HOST_TEST
#include "network_platform.h"
#else
#include <errno.h>
#include <stdio.h>
#include <unistd.h>
#include <string.h>
#include <stdatomic.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_log.h"
#include "esp_check.h"
#include "esp_timer.h"
#include "esp_system.h"
#include "esp_heap_caps.h"
#include "esp_mac.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "mdns.h"
#include "lwip/sockets.h"
#include "rmlink_executor.h"
#include "rmlink_capture.h"
#include "rmlink_network.h"
#include "rmlink_transport_bench.h"
#include "rmlink_stream.h"
#include "rmlink_swd_timing.h"
#include "rmlink_ui.h"
#include "rmlink_tls.h"
#include "mbedtls/sha256.h"
#include "mbedtls/platform_util.h"
#include "esp_random.h"
#if defined(CONFIG_MDNS_ACTION_QUEUE_LEN) && defined(CONFIG_ESP_WIFI_DYNAMIC_RX_BUFFER_NUM) && CONFIG_ESP_WIFI_DYNAMIC_RX_BUFFER_NUM > 0
_Static_assert(CONFIG_MDNS_ACTION_QUEUE_LEN < CONFIG_ESP_WIFI_DYNAMIC_RX_BUFFER_NUM,
               "mDNS raw LwIP queue must stay smaller than the Wi-Fi dynamic RX buffer pool");
#endif
#if !CONFIG_FREERTOS_UNICORE && CONFIG_DEBUG_PROBE_IFACE_SWD && defined(CONFIG_MDNS_TASK_AFFINITY)
_Static_assert(CONFIG_MDNS_TASK_AFFINITY != CONFIG_RMLINK_EXECUTOR_CORE,
               "mDNS task must not be pinned exclusively to the SWD executor core");
#endif
#endif

#define WIFI_RECONNECT_GRACE_US 1000000LL
ESP_EVENT_DEFINE_BASE(RMLINK_WIFI_RECOVERY_EVENT);

#include "rmlink_lan.h"
static atomic_bool configured;
static credentials_t s_staged = { .version = 1 };
static uint8_t s_total[2];
static uint64_t s_received[2];
static bool s_field_set[2];

static atomic_uint s_revision;
static atomic_bool s_up;
static atomic_bool s_enabled = true;
static atomic_bool s_tcp_network_live;
static atomic_bool s_tcp_client_connected;
/* Only an expired grace period or changed IP invalidates existing sockets. */
static atomic_uint s_network_generation;
static atomic_bool s_connecting;
static TaskHandle_t s_manager;
static esp_netif_t *s_sta;
static esp_timer_handle_t s_reconnect_timer;
/* Lifecycle writes belong to the default event loop. TCP workers read the deadline. */
static atomic_llong s_reconnect_deadline;
static uint32_t s_ip_address;
static uint8_t s_bssid[6];
static bool s_associated;
#ifndef RMLINK_NETWORK_HOST_TEST
static esp_timer_handle_t s_wifi_disable_timer;
static atomic_uint s_wifi_disable_seq;
static atomic_uint s_wifi_disable_armed_seq;

static void wifi_disable_cancel(void)
{
    atomic_fetch_add(&s_wifi_disable_seq, 1);
    if (s_wifi_disable_timer) esp_timer_stop(s_wifi_disable_timer);
}

static void wifi_disable_expired(void *unused)
{
    (void)unused;
    if (atomic_load(&s_wifi_disable_seq) == atomic_load(&s_wifi_disable_armed_seq)) {
        rmlink_network_set_enabled(false);
    }
}
#endif

void __real_esp_netif_action_disconnected(void *netif, esp_event_base_t base,
                                        int32_t id, void *data);

static void network_disconnected(void)
{
    esp_timer_stop(s_reconnect_timer);
    s_reconnect_deadline = 0;
    s_ip_address = 0;
    atomic_store(&s_up, false);
    atomic_store(&s_tcp_network_live, false);
    atomic_fetch_add(&s_network_generation, 1);
    __real_esp_netif_action_disconnected(s_sta, WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, NULL);
}

/* The IDF default handler clears the IP and aborts TCP before our Wi-Fi handler
 * runs. Wrap that one action so the original sockets can survive reassociation.
 * Actions for other interfaces are forwarded to the IDF handler. */
void __wrap_esp_netif_action_disconnected(void *netif, esp_event_base_t base,
                                        int32_t id, void *data)
{
    if (netif != s_sta) {
        __real_esp_netif_action_disconnected(netif, base, id, data);
        return;
    }
    if (atomic_load(&s_enabled) && atomic_load(&s_tcp_network_live)) {
        if (!s_reconnect_deadline) {
            s_reconnect_deadline = esp_timer_get_time() + WIFI_RECONNECT_GRACE_US;
            if (esp_timer_start_once(s_reconnect_timer, WIFI_RECONNECT_GRACE_US) != ESP_OK) {
                network_disconnected();
                return;
            }
        }
        atomic_store(&s_up, false);
        return;
    }
    network_disconnected();
}

static void reconnect_expired(void *unused)
{
    (void)unused;
    /* Serialize expiry with STA_CONNECTED/GOT_IP, including a queued stale timer. */
    if (esp_event_post(RMLINK_WIFI_RECOVERY_EVENT, 0, NULL, 0, 0) != ESP_OK)
        esp_timer_start_once(s_reconnect_timer, 10000);
}

static bool network_current(unsigned generation)
{
    int64_t deadline = atomic_load(&s_reconnect_deadline);
    return atomic_load(&s_enabled) && atomic_load(&s_tcp_network_live) && generation == atomic_load(&s_network_generation) &&
           (!deadline || esp_timer_get_time() <= deadline);
}

bool rmlink_network_is_connected(void)
{
    return atomic_load(&s_enabled) && atomic_load(&s_up);
}

bool rmlink_network_is_enabled(void)
{
    return atomic_load(&s_enabled);
}

bool rmlink_network_has_client(void)
{
    return atomic_load(&s_enabled) && atomic_load(&s_tcp_client_connected);
}

void rmlink_network_set_enabled(bool enabled)
{
#ifndef RMLINK_NETWORK_HOST_TEST
    wifi_disable_cancel();
#endif
    if (atomic_exchange(&s_enabled, enabled) == enabled) return;
    /* Invalidate the previous connection before the manager handles its wakeup. */
    if (s_reconnect_timer) esp_timer_stop(s_reconnect_timer);
    atomic_store(&s_reconnect_deadline, 0);
    atomic_store(&s_up, false);
    atomic_store(&s_tcp_network_live, false);
    atomic_fetch_add(&s_network_generation, 1);
    atomic_fetch_add(&s_revision, 1);
    if (s_manager) xTaskNotifyGive(s_manager);
}

bool rmlink_network_wait_for_link(void)
{
    unsigned generation = atomic_load(&s_network_generation);
    while (network_current(generation) && !atomic_load(&s_up))
        vTaskDelay(pdMS_TO_TICKS(10));
    return network_current(generation);
}

#ifndef RMLINK_NETWORK_HOST_TEST
static lan_t lan;
static SemaphoreHandle_t settings;
static atomic_bool auth_failed, lease, pairing;
static atomic_uint last_reason, inflight;
static bool mdns_started;
static uint8_t device_mac[6], active_hash[32];
static int active_fd=-1;
static bool retiring;

static void lock_settings(void) { xSemaphoreTake(settings,portMAX_DELAY); }
static void unlock_settings(void) { xSemaphoreGive(settings); }
static int64_t now_ms(void) { return esp_timer_get_time()/1000; }

static bool store_setting(const char *name,const void *data,size_t size)
{
    nvs_handle_t h;
    if (nvs_open("rmlink",NVS_READWRITE,&h)!=ESP_OK) return false;
    esp_err_t err=nvs_set_blob(h,name,data,size);
    if (!err) err=nvs_commit(h);
    nvs_close(h);
    return err==ESP_OK;
}

static bool load_setting(nvs_handle_t h,const char *key,void *dst,size_t expected)
{
    size_t size=expected;
    esp_err_t rc=nvs_get_blob(h,key,dst,&size);
    return rc==ESP_ERR_NVS_NOT_FOUND || (rc==ESP_OK && size==expected);
}

static esp_err_t load_settings(void)
{
    settings=xSemaphoreCreateMutex();
    if (!settings) return ESP_ERR_NO_MEM;
    nvs_handle_t h;
    esp_err_t rc=nvs_open("rmlink",NVS_READWRITE,&h);
    if (rc) return rc;
    lan.save=store_setting;
    lan.peers.version=1;
    size_t size=sizeof(lan.saved);
    rc=nvs_get_blob(h,"wifi_v2",&lan.saved,&size);
    bool migrate=rc==ESP_ERR_NVS_NOT_FOUND;
    if (migrate) {
        lan.saved.version=2;
        size=sizeof(credentials_t);
        rc=nvs_get_blob(h,"wifi",&lan.saved.items[0],&size);
        if (!rc && size==sizeof(credentials_t)) lan.saved.count=1;
        else if (rc!=ESP_ERR_NVS_NOT_FOUND) rc=ESP_FAIL;
        else rc=ESP_OK;
    } else if (size!=sizeof(lan.saved)) rc=ESP_FAIL;
    bool valid=!rc && load_setting(h,"alias",&lan.alias,sizeof(lan.alias)) &&
        load_setting(h,"peers",&lan.peers,sizeof(lan.peers)) && lan_valid(&lan);
    nvs_close(h);
    if (!valid || (migrate && lan.saved.count && !store_setting("wifi_v2",&lan.saved,sizeof(lan.saved))))
        return ESP_FAIL;
    lan_reset(&lan);
    configured=lan.saved.count!=0;
    esp_efuse_mac_get_default(device_mac);
    return ESP_OK;
}

static bool target_busy(void)
{
#if CONFIG_DEBUG_PROBE_IFACE_SWD
    return rmlink_busy_flags()!=0;
#else
    return false;
#endif
}

static void publish(void)
{
    static char id[13];
    static const char *last;
    static int64_t next;
    static unsigned generation;
    if (!mdns_started || now_ms()<next) return;
    next=now_ms()+1000;
    const char *state=target_busy() || lease ? "busy" : pairing ? "pairing" :
        s_tcp_client_connected ? "connected" : "idle";
    lock_settings();
    if (!lan.dirty && last==state && generation==s_network_generation) {
        unlock_settings();
        return;
    }
    lan_alias_t alias=lan.alias;
    lan.dirty=false;
    unlock_settings();
    for (int i=0;i<6;++i) snprintf(id+i*2,3,"%02x",device_mac[i]);
    char version[20];
    snprintf(version,sizeof(version),"%d.%d.%d",RMLINK_VERSION_MAJOR,RMLINK_VERSION_MINOR,RMLINK_VERSION_PATCH);
    mdns_txt_item_t txt[]={{"id",id},{"alias",alias.text},{"fw",version},{"proto","2"},{"auth","1"},{"state",state}};
    if (mdns_service_txt_set("_rmlink","_tcp",txt,6)==ESP_OK) {
        last=state;
        generation=s_network_generation;
    } else last=NULL;
}

static size_t settings_command(uint8_t transport,const uint8_t *r,size_t len,uint8_t *out,bool busy)
{
    if (!settings || !s_manager) {out[2]=2;return 3;}
    bool usb=transport==RMLINK_USB;
    lock_settings();
    busy=busy || pairing || lease;
    size_t size=3;
    if (r[1]==0x19) {
        if (!usb) out[2]=2;
        else if (len==2 || len==34) {
            out[2]=len==2 ? 0 : busy ? 3 : lan_register(&lan,r+2);
            if (!out[2]) { memcpy(out+3,rm_tls_fingerprint(),32); size=35; }
        }
    } else if (r[1]==0x1b) {
        if (!usb && len==3 && r[2]<=1 && !retiring && !pairing && !lan.trial_deadline) {
            lease=r[2];
            out[2]=0;
        } else out[2]=3;
    } else {
        lan.reason=last_reason;
        unsigned rev=lan.revision;
        size=lan_command(&lan,usb,busy,rmlink_network_is_connected(),now_ms(),r,len,out);
        if (rev!=lan.revision) {
            wifi_disable_cancel();
            s_enabled=true;
            xTaskNotifyGive(s_manager);
        }
    }
    unlock_settings();
    return size;
}

void rmlink_vendor_transport_closed(uint8_t transport)
{
    if (settings) {
        lock_settings();
        memset(&lan.stage[transport==RMLINK_USB],0,sizeof(lan_staging_t));
        unlock_settings();
    }
    if (transport != RMLINK_USB) return;
    memset(&s_staged, 0, sizeof(s_staged)); s_staged.version = 1;
    memset(s_total, 0, sizeof(s_total)); memset(s_received, 0, sizeof(s_received));
    memset(s_field_set, 0, sizeof(s_field_set));
}
#endif

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == RMLINK_WIFI_RECOVERY_EVENT) {
        if (s_reconnect_deadline && esp_timer_get_time() >= s_reconnect_deadline) {
            network_disconnected();
            /* A late association needs DHCP again after the retained IP is cleared. */
            if (s_associated) esp_netif_action_connected(s_sta, WIFI_EVENT, WIFI_EVENT_STA_CONNECTED, NULL);
            ESP_LOGI("rmlink_wifi", "STA recovery grace expired; TCP sessions invalidated");
        }
        return;
    }
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_associated = false;
        atomic_store(&s_up, false);
        atomic_store(&s_connecting, false);
#ifndef RMLINK_NETWORK_HOST_TEST
        if (data) {
            uint8_t reason=((wifi_event_sta_disconnected_t *)data)->reason;
            last_reason=reason;
            auth_failed=reason==WIFI_REASON_AUTH_FAIL || reason==WIFI_REASON_HANDSHAKE_TIMEOUT ||
                reason==WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT;
        }
#endif
        if (s_reconnect_deadline && s_manager) xTaskNotifyGive(s_manager);
        ESP_LOGI("rmlink_wifi", "Disconnected; USB and target executor remain active");
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) {
        wifi_event_sta_connected_t *connected = data;
        s_associated = true;
        if (s_reconnect_deadline) {
            esp_netif_ip_info_t ip;
            if (esp_timer_get_time() <= s_reconnect_deadline &&
                memcmp(s_bssid, connected->bssid, sizeof(s_bssid)) == 0 &&
                esp_netif_get_ip_info(s_sta, &ip) == ESP_OK && ip.ip.addr == s_ip_address) {
                esp_timer_stop(s_reconnect_timer);
                s_reconnect_deadline = 0;
                /* DHCP and its lease stayed active. Re-publish the retained IP so
                 * IDF's default GOT_IP handler also restores the Wi-Fi driver. */
                ip_event_got_ip_t restored = { .esp_netif = s_sta, .ip_info = ip, .ip_changed = false };
                if (esp_event_post(IP_EVENT, IP_EVENT_STA_GOT_IP, &restored, sizeof(restored), 0) == ESP_OK) {
                    ESP_LOGI("rmlink_wifi", "STA recovered within grace; TCP sessions preserved");
                } else {
                    network_disconnected();
                    esp_netif_action_connected(s_sta, base, id, data);
                }
            } else {
                network_disconnected();
                esp_netif_action_connected(s_sta, base, id, data);
            }
        }
        memcpy(s_bssid, connected->bssid, sizeof(s_bssid));
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        if (!s_associated || !atomic_load(&s_enabled)) return;
        ip_event_got_ip_t *ip = data;
        if (s_ip_address != ip->ip_info.ip.addr) atomic_fetch_add(&s_network_generation, 1);
        s_ip_address = ip->ip_info.ip.addr;
        atomic_store(&s_tcp_network_live, true);
        atomic_store(&s_up, true);
        atomic_store(&s_connecting, false);
        ESP_LOGI("rmlink_wifi", "STA address " IPSTR, IP2STR(&ip->ip_info.ip));
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_STOP) {
        s_associated = false;
        network_disconnected();
    }
}
#ifndef RMLINK_NETWORK_HOST_TEST
static void connection_task(void *arg)
{
    unsigned enabled_rev=s_revision, applied=0;
    for (;;) {
        publish();
        bool enabled=s_enabled;
        lock_settings();
        if (enabled_rev!=s_revision) {
            enabled_rev=s_revision;
            lan_reset(&lan);
        }
        bool grace=s_reconnect_deadline && now_ms()*1000<s_reconnect_deadline;
        bool changed=applied!=lan.revision;
        bool attempt=false;
        if (enabled && !grace) {
            bool fail=atomic_exchange(&auth_failed,false);
            attempt=lan_tick(&lan,now_ms(),!changed && s_up,fail && !changed);
        }
        credentials_t config=lan.current;
        changed=applied!=lan.revision;
        if (changed) {
            applied=lan.revision;
            configured=lan.saved.count!=0;
        }
        bool pause=lan.retry_at>now_ms();
        unlock_settings();
        if (changed || !enabled) {
            if (changed || s_up || s_connecting) {
                s_tcp_network_live=false;
                ++s_network_generation;
                s_up=false;
                s_connecting=false;
                esp_wifi_disconnect();
                if (enabled && config.ssid[0]) {
                    wifi_config_t wifi={0};
                    memcpy(wifi.sta.ssid,config.ssid,sizeof(wifi.sta.ssid));
                    memcpy(wifi.sta.password,config.password,sizeof(wifi.sta.password));
                    wifi.sta.threshold.authmode=config.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
                    if (esp_wifi_set_config(WIFI_IF_STA,&wifi)!=ESP_OK) {
                        auth_failed=true;
                        config.ssid[0]=0;
                    }
                }
            }
        }
        if (enabled && !pause && config.ssid[0] && !s_up && !s_connecting && (attempt || changed || grace)) {
            s_connecting=true;
            if (esp_wifi_connect()!=ESP_OK) s_connecting=false;
        }
        ulTaskNotifyTake(pdTRUE,pdMS_TO_TICKS(200));
    }
}
typedef struct { size_t len; uint8_t data[RMLINK_PACKET_SIZE]; } tcp_reply_t;
typedef struct {
    int fd;
    rm_tls_t *tls;
    uint32_t session;
    unsigned network_generation;
    QueueHandle_t replies;
    SemaphoreHandle_t stopped;
    atomic_bool closing;
} tcp_connection_t;

static bool tcp_configure_keepalive(int client)
{
    /* Probe the TCP peer, without expiring healthy idle CMSIS-DAP sessions or
     * adding target commands. ESP-IDF 5.1 lwIP supports these seconds options. */
    int enabled = 1, idle = 5, interval = 2, count = 3;
    if (setsockopt(client, SOL_SOCKET, SO_KEEPALIVE, &enabled, sizeof(enabled)) ||
        setsockopt(client, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle)) ||
        setsockopt(client, IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval)) ||
        setsockopt(client, IPPROTO_TCP, TCP_KEEPCNT, &count, sizeof(count))) {
        ESP_LOGW("rmlink_wifi", "TCP keepalive configuration failed: %d", errno);
        return false;
    }
    return true;
}

static void tcp_reply(void *arg, const uint8_t *data, size_t len)
{
    tcp_connection_t *c = arg;
    if (atomic_load(&c->closing) || !network_current(c->network_generation)) return;
    tcp_reply_t reply = { .len = len };
    memcpy(reply.data, data, len);
    if (xQueueSend(c->replies, &reply, pdMS_TO_TICKS(1000)) != pdTRUE) {
        ESP_LOGW("rmlink_wifi", "TCP reply queue timeout, response=%u", (unsigned)len);
        atomic_store(&c->closing, true);
        shutdown(c->fd, SHUT_RDWR); /* Never silently lose a reply and keep the stream alive. */
    }
}
static void tcp_send_task(void *arg)
{
    tcp_connection_t *c = arg;
    tcp_reply_t reply;
    while (!atomic_load(&c->closing) && network_current(c->network_generation)) {
        if (xQueueReceive(c->replies, &reply, pdMS_TO_TICKS(100)) != pdTRUE) continue;
        if (!network_current(c->network_generation)) break;
        uint8_t frame[RMLINK_TCP_HEADER_SIZE + RMLINK_PACKET_SIZE];
        rmlink_tcp_header_encode(frame, reply.len);
        memcpy(frame + RMLINK_TCP_HEADER_SIZE, reply.data, reply.len);
        if (!rm_tls_exact(c->tls, frame, RMLINK_TCP_HEADER_SIZE + reply.len,true)) {
            ESP_LOGW("rmlink_wifi", "TCP response send failed: errno=%d", errno);
            atomic_store(&c->closing, true); shutdown(c->fd, SHUT_RDWR);
        } else --inflight;
    }
    atomic_store(&c->closing, true);
    shutdown(c->fd, SHUT_RDWR); /* Wake RX even after a short STA down/up. */
    xSemaphoreGive(c->stopped);
    vTaskDelete(NULL);
}
static bool send_byte(rm_tls_t *t,uint8_t c) { return rm_tls_exact(t,&c,1,true); }

/* Commit to credential, device identity, channel binding and fresh client
 * nonce before receiving the board nonce. Neither side chooses the SAS. */
static void pair_candidate(int fd,rm_tls_t *t,unsigned generation)
{
    uint8_t hello[64], nonce[32], salt[32], input[114], digest[32];
    if (!rm_tls_exact(t,hello,sizeof(hello),false)) return;
    lock_settings();
    bool full=lan.peers.count>=LAN_LIMIT;
    bool busy=lease || target_busy() || inflight || lan.trial_deadline || pairing ||
        (lan.stage[0].used && now_ms()<lan.stage[0].expires);
    if (!busy && !full) pairing=true;
    unlock_settings();
    if (busy || full) {send_byte(t,full?'F':'B');return;}
    bool started=false, ok=false;
    esp_fill_random(salt,32);
    if (!send_byte(t,'N') || !rm_tls_exact(t,salt,32,true) ||
        !rm_tls_exact(t,nonce,32,false) || !rm_tls_binding(t,input)) goto done;
    memcpy(input+12,rm_tls_fingerprint(),32);
    memcpy(input+44,device_mac,6);
    memcpy(input+50,hello,32);
    memcpy(input+82,nonce,32);
    if (mbedtls_sha256(input,sizeof(input),digest,0) || memcmp(digest,hello+32,32)) goto done;
    uint8_t comparison[96];
    memcpy(comparison,digest,32);
    memcpy(comparison+32,salt,32);
    memcpy(comparison+64,nonce,32);
    if (mbedtls_sha256(comparison,sizeof(comparison),digest,0)) goto done;
    uint32_t value=digest[0]|(digest[1]<<8)|(digest[2]<<16);
    started=rm_pair_begin(value);
    if (!started || !send_byte(t,'W')) goto done;
    int64_t end=now_ms()+60000;
    while (now_ms()<end && network_current(generation) && !target_busy()) {
        fd_set fds; FD_ZERO(&fds); FD_SET(fd,&fds);
        struct timeval tv={.tv_usec=50000};
        if (rm_tls_pending(t) || select(fd+1,&fds,NULL,NULL,&tv)!=0) break;
        if (rm_pair_status()<0) break;
        if (rm_pair_status()==2) {
            lock_settings();
            ok=!lease && !target_busy() && network_current(generation) && !lan_register(&lan,hello);
            unlock_settings();
            break;
        }
    }
done:
    if (started) rm_pair_end(ok);
    pairing=false;
    send_byte(t,ok?'K':'D');
}

static void control_task(void *arg)
{
    tcp_connection_t *c=arg;
    uint32_t session=c->session;
    int client=c->fd;
    rmlink_tcp_session_open(session);
    if (xTaskCreate(tcp_send_task,"rmlink_tcp_tx",6144,c,4,NULL)==pdPASS) {
        s_tcp_client_connected=true;
        while (network_current(c->network_generation) && !c->closing) {
            lock_settings();
            bool revoked=lan_peer(&lan,active_hash)<0;
            bool taken=retiring;
            unlock_settings();
            if (taken || (revoked && !inflight)) {
                char reason[8]="TAKE";
                if (revoked) memcpy(reason,"LOST",4);
                rm_tls_exact(c->tls,reason,8,true);
                break;
            }
            fd_set fds; FD_ZERO(&fds); FD_SET(client,&fds);
            struct timeval poll={.tv_usec=100000};
            int ready=rm_tls_pending(c->tls)?1:select(client+1,&fds,NULL,NULL,&poll);
            if (ready<0) break;
            if (!ready) continue;
            uint8_t header[RMLINK_TCP_HEADER_SIZE],request[RMLINK_PACKET_SIZE];
            size_t len=0;
            if (!rm_tls_exact(c->tls,header,sizeof(header),false) ||
                !rmlink_tcp_header_decode(header,&len) || !rm_tls_exact(c->tls,request,len,false)) break;
            lock_settings();
            bool allowed=!retiring && lan_peer(&lan,active_hash)>=0 && network_current(c->network_generation);
            if (allowed && request[0]!=7) ++inflight;
            unlock_settings();
            if (!allowed) continue;
            if (rmlink_submit_tcp(session,request,len,tcp_reply,c)!=ESP_OK) break;
        }
        c->closing=true;
        shutdown(client,SHUT_RDWR);
        rmlink_transport_closed(RMLINK_TCP,session);
        xSemaphoreTake(c->stopped,portMAX_DELAY);
    } else rmlink_transport_closed(RMLINK_TCP,session);
    s_tcp_client_connected=false;
    rm_tls_free(c->tls);
    close(client);
    vQueueDelete(c->replies);
    vSemaphoreDelete(c->stopped);
    free(c);
    lock_settings();
    active_fd=-1;
    retiring=false;
    lease=false;
    inflight=0;
    memset(active_hash,0,sizeof(active_hash));
    unlock_settings();
    vTaskDelete(NULL);
}

/* The listener owns at most one candidate. Control RX/TX stay live while
 * another PC is authenticating. Never preempt a lease or outstanding reply. */
static bool candidate(int fd,rm_tls_t *t,unsigned generation,uint32_t session)
{
    uint8_t info[15+LAN_ALIAS_MAX]={'R','M','L','2'};
    memcpy(info+4,device_mac,6);
    info[10]=RMLINK_VERSION_MAJOR;
    info[11]=RMLINK_VERSION_MINOR;
    info[12]=RMLINK_VERSION_PATCH;
    lock_settings();
    info[13]=target_busy() || lease ? 2 : active_fd>=0;
    info[14]=lan.alias.length;
    memcpy(info+15,lan.alias.text,info[14]);
    unlock_settings();
    uint8_t op, token[32], hash[32];
    if (!rm_tls_exact(t,info,15+info[14],true) || !rm_tls_exact(t,&op,1,false)) return false;
    if (op=='P') {pair_candidate(fd,t,generation);return false;}
    if ((op!='A' && op!='T') || !rm_tls_exact(t,token,32,false) ||
        mbedtls_sha256(token,32,hash,0)) return false;
    mbedtls_platform_zeroize(token,32);
    lock_settings();
    bool valid=lan_peer(&lan,hash)>=0;
    int64_t now=now_ms();
    bool staging=lan.stage[0].used && now<lan.stage[0].expires;
    bool takeover=valid && !staging && op=='T' && active_fd>=0 && !lease && !inflight &&
        !target_busy() && !lan.trial_deadline && !retiring;
    if (takeover) retiring=true;
    unlock_settings();
    if (!valid) {send_byte(t,'D');return false;}
    if (takeover) {
        for (int i=0;i<150;++i) {
            lock_settings();
            bool released=active_fd<0;
            unlock_settings();
            if (released) break;
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
    lock_settings();
    bool free_slot=active_fd<0 && network_current(generation) && lan_peer(&lan,hash)>=0;
    if (free_slot) {
        active_fd=fd;
        memcpy(active_hash,hash,32);
    }
    unlock_settings();
    if (!free_slot) {send_byte(t,'B');return false;}
    tcp_connection_t *c=calloc(1,sizeof(*c));
    if (c) {
        c->fd=fd;
        c->tls=t;
        c->session=session;
        c->network_generation=generation;
        c->replies=xQueueCreate(8,sizeof(tcp_reply_t));
        c->stopped=xSemaphoreCreateBinary();
        if (c->replies && c->stopped && send_byte(t,'K') &&
            xTaskCreate(control_task,"rmlink_control",7168,c,4,NULL)==pdPASS) return true;
        if (c->replies) vQueueDelete(c->replies);
        if (c->stopped) vSemaphoreDelete(c->stopped);
        free(c);
    }
    lock_settings();
    active_fd=-1;
    unlock_settings();
    return false;
}

static void tcp_task(void *arg)
{
    uint32_t session = 1;
    for (;;) {
        while (!rmlink_network_is_connected()) vTaskDelay(pdMS_TO_TICKS(250));
        unsigned network_generation = atomic_load(&s_network_generation);
        int listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (listener < 0) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
        int reuse = 1;
        setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
        struct sockaddr_in addr = { .sin_family = AF_INET, .sin_addr.s_addr = INADDR_ANY,
            .sin_port = htons(CONFIG_RMLINK_TCP_PORT) };
        if (bind(listener, (struct sockaddr *)&addr, sizeof(addr)) || listen(listener, 1)) {
            close(listener); vTaskDelay(pdMS_TO_TICKS(1000)); continue;
        }
        while (network_current(network_generation)) {
            fd_set fds; FD_ZERO(&fds); FD_SET(listener, &fds);
            struct timeval poll = { .tv_usec = 250000 };
            if (select(listener + 1, &fds, NULL, NULL, &poll) <= 0) continue;
            int client = accept(listener, NULL, NULL);
            if (client < 0) continue;
            if (!network_current(network_generation)) { close(client); break; }
            if (!tcp_configure_keepalive(client)) { close(client); continue; }
            if (++session == 0) ++session;
            struct timeval timeout = { .tv_sec = 5 };
            setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
            setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
            int no_delay = 1;
            setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &no_delay, sizeof(no_delay));
            rm_tls_t *tls=rm_tls_accept(client);
            if (!tls || !candidate(client,tls,network_generation,session)) {
                rm_tls_free(tls);
                close(client);
            }
        }
        close(listener); /* Network-only recovery; USB state is untouched. */
    }
}
size_t rmlink_vendor_command(uint8_t transport, const uint8_t *r, size_t len,
        uint8_t *out, const rmlink_owner_t *owner)
{
    out[0] = 0x80; out[1] = len > 1 ? r[1] : 0xff; out[2] = 1;
    if (len < 2) return 3;
#ifndef RMLINK_NETWORK_HOST_TEST
    if (r[1]>=0x14 && r[1]<=0x1b)
        return settings_command(transport,r,len,out,owner->session || target_busy());
#endif
    if (r[1] == 9) { /* Stable probe identity, no target access or credentials. */
        out[2] = 0;
        esp_efuse_mac_get_default(out + 3);
        return 9;
    }
    if (r[1] == 7) { /* Transport-capacity deterministic reply; no target access. */
        if (len < 6) return 3;
        out[2] = 0; memcpy(out + 3, r + 2, 4);
        size_t capacity = transport == RMLINK_USB ? RMLINK_USB_PACKET_SIZE : RMLINK_PACKET_SIZE;
        for (unsigned i = 7; i < capacity; ++i)
            out[i] = (uint8_t)(r[2] + (i - 7) * 31u);
        return capacity;
    }
    if (r[1] == 6) {
        out[2] = 0;
        uint64_t uptime = (uint64_t)esp_timer_get_time();
        uint32_t reason = (uint32_t)esp_reset_reason();
        for (unsigned i = 0; i < 8; ++i) out[3 + i] = (uint8_t)(uptime >> (8 * i));
        for (unsigned i = 0; i < 4; ++i) out[11 + i] = (uint8_t)(reason >> (8 * i));
        return 15;
    }
    if (r[1] == 10) { /* Fixed USB64 snapshot; no target GPIO or owner claim. */
        out[2]=0;out[3]=1;
        const uint32_t caps[]={MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT};
        for(unsigned j=0;j<2;j++) {
            uint32_t stats[]={heap_caps_get_free_size(caps[j]),heap_caps_get_largest_free_block(caps[j]),heap_caps_get_minimum_free_size(caps[j])};
            for(unsigned k=0;k<3;k++)for(unsigned i=0;i<4;i++)out[4+j*12+k*4+i]=stats[k]>>(i*8);
        }
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        uint32_t requested=rmlink_requested_swj_clock();
        rmlink_capture_failure_stats(out+40);
#else
        uint32_t requested=0;memset(out+40,0,24);
#endif
        for(unsigned i=0;i<4;i++)out[28+i]=requested>>(i*8);
        uint64_t now=esp_timer_get_time();for(unsigned i=0;i<8;i++)out[32+i]=now>>(i*8);
        return 64;
    }
    if (r[1] == 11) {
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        out[2]=0;rmlink_capture_performance_stats(out+3);return 63;
#else
        out[2]=2;return 3;
#endif
    }
    if (r[1] == 12) {
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        out[2]=0;rmlink_capture_read_recovery_stats(out+3);return 24;
#else
        out[2]=2;return 3;
#endif
    }
    if (r[1] == 13) {
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        out[2]=0;rmlink_capture_fault_recovery_stats(out+3);return 32;
#else
        out[2]=2;return 3;
#endif
    }
    if (r[1] == 15) { /* Probe-only stream snapshots, including during a blocked send. */
        if(len<3 || !rmlink_stream_diagnostics(r[2],out+3)) {out[2]=2;return 3;}
        out[2]=0;return 63;
    }
    if (r[1] == 16) { /* SWD backend calibration snapshot; no target operation. */
#if CONFIG_DEBUG_PROBE_IFACE_SWD && !defined(RMLINK_NETWORK_HOST_TEST)
        uint32_t values[7];SWD_OptimizedGetTiming(values);
        out[2]=0;out[3]=1;
        for(unsigned j=0;j<7;j++)for(unsigned i=0;i<4;i++)out[4+j*4+i]=values[j]>>(8*i);
        return 32;
#else
        out[2]=2;return 3;
#endif
    }
    if (r[1] == 17) { /* RGB initialization and completed LED transfers; read-only. */
#ifndef RMLINK_NETWORK_HOST_TEST
        out[2]=0;rmlink_ui_diagnostics(out+3);return 23;
#else
        out[2]=2;return 3;
#endif
    }
    if (r[1] == 14) { /* Probe-only diagnostic switch; default off. */
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        if(len==3 && r[2]<=1) {rmlink_capture_profile_enable(r[2]);out[2]=0;}
#else
        out[2]=2;
#endif
        return 3;
    }
    if (r[1] == 4) {
        out[2] = 0; out[3] = atomic_load(&configured); out[4] = atomic_load(&s_up);
        int8_t rssi = 0; esp_netif_ip_info_t ip = {0};
        if (out[4]) {
            wifi_ap_record_t ap;
            if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) rssi = ap.rssi;
            esp_netif_get_ip_info(s_sta, &ip);
        }
        out[5] = (uint8_t)rssi; memcpy(out + 6, &ip.ip.addr, 4); return 10;
    }
    if (r[1] == 18) { /* Read-only link & mode status snapshot; no target access. */
        bool usb_mounted = rmlink_ui_usb_is_connected();
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        uint8_t owner_transport = rmlink_active_owner_transport();
        uint8_t busy_flags = rmlink_busy_flags();
        bool usb_active = usb_mounted && rmlink_usb_client_active();
#else
        uint8_t owner_transport = 0;
        uint8_t busy_flags = 0;
        bool usb_active = false;
#endif
        uint8_t active_transport = owner_transport ? owner_transport
            : (usb_active ? RMLINK_USB : (rmlink_network_has_client() ? RMLINK_TCP : 0));
        out[2] = 0;
        out[3] = 1; /* schema 1 */
        out[4] = atomic_load(&s_enabled) ? 1 : 0;
        out[5] = atomic_load(&configured) ? 1 : 0;
        out[6] = rmlink_network_is_connected() ? 1 : 0;
        out[7] = usb_mounted ? 1 : 0;
        out[8] = active_transport;
        out[9] = owner_transport;
        out[10] = busy_flags;
        out[11] = 0x3f; /* dual, toggle, alias, profiles, authentication, takeover */
        return 12;
    }
    if (r[1] == 19) { /* Set Wi-Fi enable state; allowed over USB or TCP when idle. */
        if (!s_manager) { out[2] = 2; return 3; }
        if (lease || pairing) { out[2]=3; return 3; }
        if (len != 3 || r[2] > 1) { out[2] = 1; return 3; }
#if CONFIG_DEBUG_PROBE_IFACE_SWD
        if (owner->session || rmlink_busy_flags()) { out[2] = 3; return 3; }
#else
        if (owner->session) { out[2] = 3; return 3; }
#endif
        bool enable = r[2] != 0;
        wifi_disable_cancel();
        if (!enable && transport == RMLINK_TCP) {
            unsigned seq = atomic_fetch_add(&s_wifi_disable_seq, 1) + 1;
            atomic_store(&s_wifi_disable_armed_seq, seq);
            if (!s_wifi_disable_timer || esp_timer_start_once(s_wifi_disable_timer, 150000) != ESP_OK) {
                rmlink_network_set_enabled(false);
            }
        } else {
            rmlink_network_set_enabled(enable);
        }
        out[2] = 0;
        return 3;
    }
    if (transport != RMLINK_USB || !s_manager) { out[2] = 2; return 3; }
    if (r[1] == 8) { /* Explicit USB arming; expires automatically, never claims SWD. */
        if (len < 4 || owner->session) return 3;
        unsigned seconds = (unsigned)r[2] | ((unsigned)r[3] << 8);
        out[2] = rmlink_transport_bench_arm(seconds) == ESP_OK ? 0 : 1;
        return 3;
    }
    if (r[1] == 5) { /* Network-only reconnect, useful for recovery acceptance. */
        if (!atomic_load(&s_enabled)) { out[2] = 1; return 3; }
        out[2] = esp_wifi_disconnect() == ESP_OK ? 0 : 1;
        return 3;
    }
    if (r[1] == 2 && len >= 6) {
        unsigned field = r[2], offset = r[3], total = r[4], chunk = r[5];
        if (field > 1 || total > (field ? 63u : 32u) || offset > total || chunk > total - offset
            || chunk > len - 6 || (!field && !total)) return 3;
        char *dest = field ? s_staged.password : s_staged.ssid;
        for (unsigned i = 0; i < chunk; ++i) if (!r[6 + i]) return 3;
        if (!offset || total != s_total[field]) {
            memset(dest, 0, field ? sizeof(s_staged.password) : sizeof(s_staged.ssid));
            s_received[field] = 0;
        }
        s_total[field] = total; s_field_set[field] = true;
        memcpy(dest + offset, r + 6, chunk);
        for (unsigned i = 0; i < chunk; ++i) s_received[field] |= UINT64_C(1) << (offset + i);
        out[2] = 0; return 3;
    }
    if (r[1] == 3) {
        if (!s_field_set[0] || !s_field_set[1] || !s_total[0] || (s_total[1] && s_total[1] < 8)) return 3;
        for (unsigned field = 0; field < 2; ++field)
            if (s_received[field] != ((UINT64_C(1) << s_total[field]) - 1)) return 3;
        if (owner->session || target_busy() || lease || pairing) {out[2]=3;return 3;}
        lock_settings();
        uint8_t rc=lan_configure(&lan,&s_staged);
        unlock_settings();
        if (rc) {out[2]=rc;return 3;}
        wifi_disable_cancel();
        s_enabled=true;
        xTaskNotifyGive(s_manager);
        memset(&s_staged, 0, sizeof(s_staged)); s_staged.version = 1;
        memset(s_field_set, 0, sizeof(s_field_set)); memset(s_received, 0, sizeof(s_received));
        out[2] = 0; return 3;
    }
    return 3;
}
esp_err_t rmlink_network_init(void)
{
    esp_err_t err = nvs_flash_init();
    if (err != ESP_OK) return err; /* Don't erase an existing board's entire NVS. */
    ESP_RETURN_ON_ERROR(load_settings(),"rmlink_wifi","settings");
    ESP_RETURN_ON_ERROR(esp_netif_init(), "rmlink_wifi", "netif init");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), "rmlink_wifi", "event init");
    s_sta = esp_netif_create_default_wifi_sta();
    if (!s_sta) return ESP_ERR_NO_MEM;
    esp_timer_create_args_t recovery = { .callback = reconnect_expired, .name = "wifi_recover" };
    ESP_RETURN_ON_ERROR(esp_timer_create(&recovery, &s_reconnect_timer), "rmlink_wifi", "recovery timer");
    esp_timer_create_args_t wifi_disable = { .callback = wifi_disable_expired, .name = "wifi_disable" };
    ESP_RETURN_ON_ERROR(esp_timer_create(&wifi_disable, &s_wifi_disable_timer), "rmlink_wifi", "disable timer");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(RMLINK_WIFI_RECOVERY_EVENT, 0, wifi_event, NULL), "rmlink_wifi", "recovery events");
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&cfg), "rmlink_wifi", "wifi init");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL), "rmlink_wifi", "Wi-Fi events");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL), "rmlink_wifi", "IP events");
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), "rmlink_wifi", "Wi-Fi storage");
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), "rmlink_wifi", "Wi-Fi mode");
    ESP_RETURN_ON_ERROR(esp_wifi_start(), "rmlink_wifi", "Wi-Fi start");
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_RETURN_ON_ERROR(rm_tls_init(),"rmlink_wifi","TLS identity");
    uint8_t mac[6]; esp_efuse_mac_get_default(mac);
    char hostname[32]; snprintf(hostname, sizeof(hostname), "rmlink-%02x%02x%02x", mac[3], mac[4], mac[5]);
    if (mdns_init() == ESP_OK) {
        mdns_hostname_set(hostname); mdns_instance_name_set(hostname);
        mdns_started=mdns_service_add(NULL, "_rmlink", "_tcp", CONFIG_RMLINK_TCP_PORT, NULL, 0)==ESP_OK;
        publish();
    }
    if (xTaskCreate(connection_task, "rmlink_wifi", 6144, NULL, 4, &s_manager) != pdPASS) return ESP_ERR_NO_MEM;
    /* RX must run during a busy SWD loop on the other CPU, without touching GPIO. */
    int network_core=0;
#if !CONFIG_FREERTOS_UNICORE
    network_core=1-esp_cpu_get_core_id();
#if CONFIG_DEBUG_PROBE_IFACE_SWD
    network_core=1-CONFIG_RMLINK_EXECUTOR_CORE;
#endif
#endif
    if (xTaskCreatePinnedToCore(tcp_task, "rmlink_tcp", 12288, NULL, 4, NULL,
                              network_core) != pdPASS) return ESP_ERR_NO_MEM;
    esp_err_t bench_result = rmlink_transport_bench_init();
    if (bench_result != ESP_OK) ESP_LOGW("rmlink_wifi", "Transport benchmark unavailable: %s", esp_err_to_name(bench_result));
    ESP_LOGI("rmlink_wifi", "STA + TCP ready; configure credentials using USB vendor commands");
    return ESP_OK;
}
#endif /* RMLINK_NETWORK_HOST_TEST */
#else
#include "rmlink_network.h"
esp_err_t rmlink_network_init(void) { return ESP_OK; }
bool rmlink_network_is_connected(void) { return false; }
bool rmlink_network_is_enabled(void) { return false; }
bool rmlink_network_has_client(void) { return false; }
void rmlink_network_set_enabled(bool enabled) { (void)enabled; }
bool rmlink_network_wait_for_link(void) { return false; }
#endif
