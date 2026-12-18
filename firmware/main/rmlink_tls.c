/* SPDX-License-Identifier: Apache-2.0 */
#include "sdkconfig.h"
#if CONFIG_RMLINK_WIFI_ENABLED
#include "rmlink_tls.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "lwip/sockets.h"
#include "mbedtls/ssl.h"
#include "mbedtls/sha256.h"
#include "mbedtls/x509_crt.h"
#include "mbedtls/platform_util.h"
#include <errno.h>
#include <string.h>
#include <stdlib.h>

struct rm_tls {
    int fd;
    SemaphoreHandle_t guard;
    mbedtls_ssl_context ssl;
};
typedef struct {
    uint16_t version, key_size, cert_size;
    uint8_t key[256], cert[768];
} identity_t;

static uint8_t fingerprint[32];
static mbedtls_pk_context private_key;
static mbedtls_x509_crt cert;
static mbedtls_ssl_config config;
static SemaphoreHandle_t handshake;

static int random_bytes(void *unused,unsigned char *p,size_t n)
{
    (void)unused;
    esp_fill_random(p,n);
    return 0;
}

static bool generate(identity_t *id)
{
    mbedtls_x509write_cert crt;
    mbedtls_x509write_crt_init(&crt);
    mbedtls_x509write_crt_set_version(&crt,MBEDTLS_X509_CRT_VERSION_3);
    mbedtls_x509write_crt_set_md_alg(&crt,MBEDTLS_MD_SHA256);
    uint8_t serial[16];
    esp_fill_random(serial,sizeof(serial));
    serial[0]=(serial[0]&0x7f)|1;
    bool ok=false;
    if (mbedtls_pk_setup(&private_key,mbedtls_pk_info_from_type(MBEDTLS_PK_ECKEY)) ||
        mbedtls_ecp_gen_key(MBEDTLS_ECP_DP_SECP256R1,mbedtls_pk_ec(private_key),random_bytes,NULL) ||
        mbedtls_x509write_crt_set_subject_name(&crt,"CN=RMLink") ||
        mbedtls_x509write_crt_set_issuer_name(&crt,"CN=RMLink") ||
        mbedtls_x509write_crt_set_serial_raw(&crt,serial,sizeof(serial)) ||
        mbedtls_x509write_crt_set_validity(&crt,"20200101000000","20991231235959")) goto done;
    mbedtls_x509write_crt_set_subject_key(&crt,&private_key);
    mbedtls_x509write_crt_set_issuer_key(&crt,&private_key);
    int k=mbedtls_pk_write_key_der(&private_key,id->key,sizeof(id->key));
    int c=mbedtls_x509write_crt_der(&crt,id->cert,sizeof(id->cert),random_bytes,NULL);
    if (k<=0 || c<=0) goto done;
    id->version=1;
    id->key_size=k;
    id->cert_size=c;
    memmove(id->key,id->key+sizeof(id->key)-k,k);
    memmove(id->cert,id->cert+sizeof(id->cert)-c,c);
    ok=true;
done:
    mbedtls_x509write_crt_free(&crt);
    return ok;
}

static esp_err_t identity_init(void)
{
    identity_t *id=calloc(1,sizeof(*id));
    if (!id) return ESP_ERR_NO_MEM;
    nvs_handle_t h;
    esp_err_t err=nvs_open("rmlink",NVS_READWRITE,&h);
    if (err!=ESP_OK) { free(id); return err; }
    size_t len=sizeof(*id);
    err=nvs_get_blob(h,"dev_identity",id,&len);
    if (err==ESP_ERR_NVS_NOT_FOUND) {
        err=generate(id) ? nvs_set_blob(h,"dev_identity",id,sizeof(*id)) : ESP_FAIL;
        if (!err) err=nvs_commit(h);
    } else if (!err) {
        if (len!=sizeof(*id) || id->version!=1 || !id->key_size || id->key_size>sizeof(id->key) ||
            mbedtls_pk_parse_key(&private_key,id->key,id->key_size,NULL,0,random_bytes,NULL)) err=ESP_FAIL;
    }
    nvs_close(h);
    if (!err && (!id->cert_size || id->cert_size>sizeof(id->cert) ||
        mbedtls_x509_crt_parse_der(&cert,id->cert,id->cert_size) ||
        mbedtls_pk_check_pair(&cert.pk,&private_key,random_bytes,NULL) ||
        mbedtls_sha256(id->cert,id->cert_size,fingerprint,0))) err=ESP_FAIL;
    mbedtls_platform_zeroize(id,sizeof(*id));
    free(id);
    return err;
}

esp_err_t rm_tls_init(void)
{
    static const int suites[]={MBEDTLS_TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,0};
    handshake=xSemaphoreCreateMutex();
    if (!handshake) return ESP_ERR_NO_MEM;
    mbedtls_pk_init(&private_key);
    mbedtls_x509_crt_init(&cert);
    mbedtls_ssl_config_init(&config);
    if (identity_init()!=ESP_OK ||
        mbedtls_ssl_config_defaults(&config,MBEDTLS_SSL_IS_SERVER,MBEDTLS_SSL_TRANSPORT_STREAM,
                                    MBEDTLS_SSL_PRESET_DEFAULT) ||
        mbedtls_ssl_conf_own_cert(&config,&cert,&private_key)) return ESP_FAIL;
    mbedtls_ssl_conf_rng(&config,random_bytes,NULL);
    mbedtls_ssl_conf_ciphersuites(&config,suites);
    mbedtls_ssl_conf_min_tls_version(&config,MBEDTLS_SSL_VERSION_TLS1_2);
    mbedtls_ssl_conf_max_tls_version(&config,MBEDTLS_SSL_VERSION_TLS1_2);
    mbedtls_ssl_conf_renegotiation(&config,MBEDTLS_SSL_RENEGOTIATION_DISABLED);
    return ESP_OK;
}

const uint8_t *rm_tls_fingerprint(void) { return fingerprint; }

/* Server, full TLS 1.2 handshake only. ESP-IDF 5.1.2 Mbed TLS keeps the
 * client's Finished for renegotiation even when renegotiation is disabled.
 * Isolate this version-specific access and fail closed if it changes. */
bool rm_tls_binding(rm_tls_t *t,uint8_t out[12])
{
    if (t->ssl.MBEDTLS_PRIVATE(verify_data_len)!=12) return false;
    memcpy(out,t->ssl.MBEDTLS_PRIVATE(peer_verify_data),12);
    return true;
}

static int tx(void *ctx,const unsigned char *p,size_t n)
{
    int rc=send(((rm_tls_t *)ctx)->fd,p,n,MSG_DONTWAIT);
    if (rc>=0) return rc;
    return (errno==EAGAIN || errno==EWOULDBLOCK || errno==EINTR) ?
        MBEDTLS_ERR_SSL_WANT_WRITE : MBEDTLS_ERR_SSL_INTERNAL_ERROR;
}
static int rx(void *ctx,unsigned char *p,size_t n)
{
    int rc=recv(((rm_tls_t *)ctx)->fd,p,n,MSG_DONTWAIT);
    if (rc>=0) return rc;
    return (errno==EAGAIN || errno==EWOULDBLOCK || errno==EINTR) ?
        MBEDTLS_ERR_SSL_WANT_READ : MBEDTLS_ERR_SSL_INTERNAL_ERROR;
}

static bool ready(int fd,int rc,int64_t until)
{
    if (rc!=MBEDTLS_ERR_SSL_WANT_READ && rc!=MBEDTLS_ERR_SSL_WANT_WRITE) return false;
    int64_t left=until-esp_timer_get_time();
    if (left<=0) return false;
    fd_set fds;
    FD_ZERO(&fds);
    FD_SET(fd,&fds);
    struct timeval tv={.tv_sec=left/1000000,.tv_usec=left%1000000};
    return select(fd+1,rc==MBEDTLS_ERR_SSL_WANT_READ?&fds:NULL,
                  rc==MBEDTLS_ERR_SSL_WANT_WRITE?&fds:NULL,NULL,&tv)>0;
}

void rm_tls_free(rm_tls_t *t)
{
    if (!t) return;
    mbedtls_ssl_free(&t->ssl);
    if (t->guard) vSemaphoreDelete(t->guard);
    free(t);
}

rm_tls_t *rm_tls_accept(int fd)
{
    if (xSemaphoreTake(handshake,pdMS_TO_TICKS(2000))!=pdTRUE) return NULL;
    rm_tls_t *t=calloc(1,sizeof(*t));
    if (t) {
        t->fd=fd;
        t->guard=xSemaphoreCreateMutex();
        mbedtls_ssl_init(&t->ssl);
        if (t->guard && !mbedtls_ssl_setup(&t->ssl,&config)) {
            mbedtls_ssl_set_bio(&t->ssl,t,tx,rx,NULL);
            int64_t until=esp_timer_get_time()+3500000;
            int rc;
            while ((rc=mbedtls_ssl_handshake(&t->ssl))!=0 && ready(fd,rc,until)) {}
            if (!rc) { xSemaphoreGive(handshake); return t; }
        }
        rm_tls_free(t);
    }
    xSemaphoreGive(handshake);
    return NULL;
}

bool rm_tls_pending(rm_tls_t *t)
{
    xSemaphoreTake(t->guard,portMAX_DELAY);
    bool pending=mbedtls_ssl_check_pending(&t->ssl);
    xSemaphoreGive(t->guard);
    return pending;
}

int rm_tls_io(rm_tls_t *t,void *data,size_t n,bool sending,bool nonblocking)
{
    int64_t until=esp_timer_get_time()+5000000;
    int rc;
    do {
        xSemaphoreTake(t->guard,portMAX_DELAY);
        rc=sending ? mbedtls_ssl_write(&t->ssl,data,n) : mbedtls_ssl_read(&t->ssl,data,n);
        xSemaphoreGive(t->guard);
        if (rc>=0) return rc;
    } while (!nonblocking && ready(t->fd,rc,until));
    errno=nonblocking && rc==MBEDTLS_ERR_SSL_WANT_WRITE ? EAGAIN : EIO;
    return -1;
}

bool rm_tls_exact(rm_tls_t *t,void *data,size_t n,bool sending)
{
    uint8_t *p=data;
    int64_t until=esp_timer_get_time()+5000000;
    while (n && esp_timer_get_time()<until) {
        int rc=rm_tls_io(t,p,n,sending,false);
        if (rc<=0) return false;
        n-=rc;
        p+=rc;
    }
    return !n;
}
#endif
