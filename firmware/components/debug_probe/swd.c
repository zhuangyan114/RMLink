/*
 * SPDX-FileCopyrightText: 2020-2025 Espressif Systems (Shanghai) CO LTD
 * SPDX-FileCopyrightText: 2026 RMLink contributors
 * SPDX-License-Identifier: Apache-2.0
 * RMLink extends the upstream task and preserves the shared ARM SWD implementation.
 */
#include "sdkconfig.h"
#if CONFIG_DEBUG_PROBE_IFACE_SWD
#include <string.h>
#include <stdatomic.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/ringbuf.h"
#include "esp_log.h"
#include "esp_check.h"
#include "esp_timer.h"
#include "debug_probe.h"
#include "rmlink_executor.h"
#include "DAP_config.h"
#include "DAP.h"
#include "rmlink_capture.h"
#include "rmlink_flash.h"
#include "rmlink_target.h"
#include "rmlink_ota.h"

typedef struct {
    uint32_t session;
    uint8_t transport;
    bool close;
    size_t len;
    uint8_t request[RMLINK_PACKET_SIZE];
    uint8_t *response;
    size_t *response_len;
    SemaphoreHandle_t done;
    rmlink_reply_fn reply;
    void *context;
} request_t;
/* DWC2 DMA requires a word-aligned payload, not just an aligned allocation. */
typedef struct { uint32_t session; uint32_t len; uint8_t data[RMLINK_USB_PACKET_SIZE]; } usb_reply_t;
_Static_assert(offsetof(usb_reply_t, data) % 4 == 0, "USB DMA payload must be word aligned");
static QueueHandle_t s_requests;
static RingbufHandle_t s_usb_replies;
static atomic_uint s_usb_session = 1;
static TaskHandle_t s_executor;
static rmlink_owner_t s_owner;
static atomic_uint s_tcp_session;
static portMUX_TYPE s_active_mux = portMUX_INITIALIZER_UNLOCKED;
static rmlink_owner_t s_active;
static atomic_uchar s_owner_transport;
static atomic_uchar s_busy_flags;
static atomic_llong s_usb_last_activity_us;
static void capture_wake(void) { if (s_executor) xTaskNotifyGive(s_executor); }

static void update_runtime_state(void)
{
    atomic_store(&s_owner_transport, s_owner.transport);
    uint8_t busy = (s_owner.session ? 1u : 0u) |
                   (rmlink_flash_busy() ? 2u : 0u) |
                   (rmlink_ota_busy() ? 4u : 0u);
    atomic_store(&s_busy_flags, busy);
}

uint8_t rmlink_active_owner_transport(void) { return atomic_load(&s_owner_transport); }
uint8_t rmlink_busy_flags(void) { return atomic_load(&s_busy_flags); }
bool rmlink_usb_client_active(void)
{
    if (atomic_load(&s_owner_transport) == RMLINK_USB) return true;
    int64_t last = atomic_load(&s_usb_last_activity_us);
    return last > 0 && esp_timer_get_time() - last <= 12000000LL;
}

void rmlink_abort(uint8_t transport, uint32_t session)
{
    portENTER_CRITICAL(&s_active_mux);
    if (rmlink_owner_matches(&s_active, transport, session))
        __atomic_store_n(&DAP_TransferAbort, 1, __ATOMIC_RELAXED);
    portEXIT_CRITICAL(&s_active_mux);
}

static bool session_live(const request_t *job)
{
    return job->session == atomic_load(job->transport == RMLINK_USB ? &s_usb_session : &s_tcp_session);
}

__attribute__((weak)) void rmlink_vendor_transport_closed(uint8_t transport) {}

__attribute__((weak)) size_t rmlink_vendor_command(uint8_t transport, const uint8_t *request,
        size_t len, uint8_t *response, const rmlink_owner_t *owner)
{ response[0] = 0x80; response[1] = len > 1 ? request[1] : 0xff; response[2] = 0xff; return 3; }

static size_t process(const request_t *job, uint8_t *out)
{
    const uint8_t *r = job->request;
    size_t capacity = job->transport == RMLINK_USB ? RMLINK_USB_PACKET_SIZE : RMLINK_PACKET_SIZE;
    if (r[0] == 0x83)
        return rmlink_ota_command(job->transport,job->session,r,job->len,out,&s_owner,
            !rmlink_flash_busy() && rmlink_capture_raw_allowed());
    if (rmlink_ota_busy() && r[0] != 0 && r[0] != 1 &&
        !(r[0] == 0x80 && job->len >= 2 && (r[1] == 0 || r[1] == 4 || r[1] == 6 || r[1] == 9 || r[1] == 18)))
        return rmlink_dap_error(r[0],out);
    if (r[0] == 0x82) {
        size_t n = rmlink_flash_command(job->transport, job->session, r, job->len, out,
            capacity, &s_owner, rmlink_capture_raw_allowed());
        if (job->len >= 2 && (r[1] == 4 || r[1] == RM_FLASH_START_PIPELINE ||
            r[1] == RM_FLASH_START_COMPARE) && n >= 3 && !out[2])
            rmlink_capture_closed(job->transport, job->session);
        return n;
    }
    /* A buffered operation owns the whole target transaction. Information and
     * explicit disconnect remain available; raw IO/capture cannot interleave. */
    if (rmlink_flash_busy() && r[0] != 0 && r[0] != 1 && r[0] != 3 && r[0] != 0x80)
        return rmlink_dap_error(r[0], out);
    if (r[0] == 0x81)
        return rmlink_capture_command(job->transport, job->session, r, job->len, out, &s_owner);
    if (r[0] == 0x80) {
        if (job->len >= 2 && r[1] == 0) {
            memset(out, 0, RMLINK_PACKET_SIZE);
            out[0] = 0x80; out[2] = 0; out[3] = 1;
            out[4] = RMLINK_VERSION_MAJOR; out[5] = RMLINK_VERSION_MINOR;
            out[6] = RMLINK_VERSION_PATCH;
            out[7] = 1; /* USB */
#if CONFIG_RMLINK_WIFI_ENABLED
            out[7] |= 14; /* TCP + USB provisioning + runtime health */
#endif
#if CONFIG_RMLINK_TARGET_PINS_CONFIRMED
            out[9] = 1;
#endif
            out[10] = s_owner.transport;
            for (unsigned i = 0; i < 4; ++i) out[11 + i] = (uint8_t)(s_owner.session >> (i * 8));
            out[15] = (uint8_t)capacity; out[16] = (uint8_t)(capacity >> 8);
            return 17;
        }
        return rmlink_vendor_command(job->transport, r, job->len, out, &s_owner);
    }
    /* Unsupported commands must return DAP_Invalid, including disabled modes. */
    if (!rmlink_dap_supported(r[0])) { out[0] = 0xff; return 1; }
    if (!rmlink_dap_validate_for_size(r, job->len, capacity)) return rmlink_dap_error(r[0], out);
    if (r[0] == 0 && r[1] == 0xff) {
        out[0] = 0; out[1] = 2; out[2] = (uint8_t)capacity; out[3] = (uint8_t)(capacity >> 8);
        return 4;
    }
    if (r[0] == 0x00 || r[0] == 0x01) return DAP_ProcessCommand(r, out) & 0xffff;
    if (r[0] == 0x03) {
        if (!s_owner.session) { out[0] = 3; out[1] = 0; return 2; }
        if (!rmlink_owner_release(&s_owner, job->transport, job->session)) return rmlink_dap_error(3, out);
        DAP_TransferBeginBounded(2000); /* permit bounded cleanup after an RX Abort */
        rmlink_flash_closed(job->transport, job->session);
        rmlink_capture_closed(job->transport, job->session);
        rmlink_target_reset();
        return DAP_ProcessCommand(r, out) & 0xffff;
    }
#if !CONFIG_RMLINK_TARGET_PINS_CONFIRMED
    return rmlink_dap_error(r[0], out);
#else
    if (!rmlink_capture_raw_allowed()) return rmlink_dap_error(r[0], out);
    if (r[0] == 2) {
        if (r[1] > 1 || !rmlink_owner_claim(&s_owner, job->transport, job->session)) return rmlink_dap_error(2, out);
        size_t n = DAP_ProcessCommand(r, out) & 0xffff;
        if (!out[1]) rmlink_owner_release(&s_owner, job->transport, job->session);
        return n;
    }
    /* pyOCD sets SWJ clock before Connect. Reserve the same whole session. */
    if (r[0] == 0x11) {
        bool newly_claimed = !s_owner.session;
        if (!rmlink_owner_claim(&s_owner, job->transport, job->session)) return rmlink_dap_error(r[0], out);
        size_t n = DAP_ProcessCommand(r, out) & 0xffff;
        if (out[1] && newly_claimed) rmlink_owner_release(&s_owner, job->transport, job->session);
        return n;
    }
    if (!rmlink_owner_matches(&s_owner, job->transport, job->session)) return rmlink_dap_error(r[0], out);
    return DAP_ProcessCommand(r, out) & 0xffff;
#endif
}
static void swd_task(void *arg)
{
    ESP_LOGI("rmlink", "SWD executor CPU %d", esp_cpu_get_core_id());
    DAP_Setup();
    request_t job;
    uint8_t out[RMLINK_PACKET_SIZE];
    bool usb_pipeline = false;
    for (;;) {
        /* TinyUSB shares CPU0 with the busy SWD loop. Let both USB RX (5)
         * and TX (4) preempt it instead of waiting a tick per packet.
         * Keep this through the final SEAL reply, including error/close. */
        bool streaming = s_owner.transport == RMLINK_USB && rmlink_flash_pipeline_active();
        if (streaming != usb_pipeline) {
            usb_pipeline = streaming;
            vTaskPrioritySet(NULL, streaming ? DEBUG_PROBE_TASK_PRI - 2 : DEBUG_PROBE_TASK_PRI);
        }
        if (xQueueReceive(s_requests, &job, 0) != pdTRUE) {
            portENTER_CRITICAL(&s_active_mux);
            DAP_TransferBegin();
            s_active = s_owner;
            portEXIT_CRITICAL(&s_active_mux);
            bool sampled = rmlink_flash_run();
            if (!sampled && !rmlink_flash_busy()) sampled = rmlink_capture_run();
            portENTER_CRITICAL(&s_active_mux);
            memset(&s_active, 0, sizeof(s_active));
            portEXIT_CRITICAL(&s_active_mux);
            update_runtime_state();
            /* Upload packets wake us immediately. Also enforce the Flash
             * deadline if the sender stalls after erasing a sector. */
            if (!sampled) ulTaskNotifyTake(pdTRUE, rmlink_flash_busy() ? pdMS_TO_TICKS(100) : portMAX_DELAY);
            continue;
        }
        /* Only consecutive capture work may reuse AP setup. Even an info or
         * rejected/stale request conservatively breaks that interval. Raw
         * commands, reset, barriers and owner changes cannot inherit it. */
        rmlink_capture_invalidate_ap();
        if (job.close) {
            rmlink_ota_closed(job.transport,job.session);
            rmlink_vendor_transport_closed(job.transport);
            if (job.transport == RMLINK_USB) atomic_store(&s_usb_last_activity_us, 0);
            DAP_TransferBeginBounded(2000);
            rmlink_flash_closed(job.transport, job.session);
            rmlink_capture_closed(job.transport, job.session);
            if (rmlink_owner_release(&s_owner, job.transport, job.session)) {
                rmlink_target_reset();
                const uint8_t disconnect[] = {3};
                DAP_ProcessCommand(disconnect, out);
            }
            update_runtime_state();
            if (job.done) xSemaphoreGive(job.done);
            continue;
        }
        memset(out, 0, sizeof(out));
        bool stale = !session_live(&job);
        if (stale && !job.done) continue;
        if (!stale && job.transport == RMLINK_USB)
            atomic_store(&s_usb_last_activity_us, esp_timer_get_time());
        /* A synchronous caller must always be released, including after USB reset. */
        bool transfer = !stale && (job.request[0] == 5 || job.request[0] == 6 || job.request[0] == 0x81 || job.request[0] == 0x82);
        if (transfer) {
            portENTER_CRITICAL(&s_active_mux);
            DAP_TransferBegin();
            s_active = (rmlink_owner_t){ .transport = job.transport, .session = job.session };
            /* Close may have arrived just before publishing the active request. */
            if (!session_live(&job)) __atomic_store_n(&DAP_TransferAbort, 1, __ATOMIC_RELAXED);
            portEXIT_CRITICAL(&s_active_mux);
        }
        size_t n = stale ? rmlink_dap_error(job.request[0], out) : process(&job, out);
        if (transfer) {
            portENTER_CRITICAL(&s_active_mux);
            memset(&s_active, 0, sizeof(s_active));
            portEXIT_CRITICAL(&s_active_mux);
        }
        update_runtime_state();
        size_t capacity = job.transport == RMLINK_USB ? RMLINK_USB_PACKET_SIZE : RMLINK_PACKET_SIZE;
        if (!n || n > capacity) n = rmlink_dap_error(job.request[0], out);
        if (job.done) {
            memcpy(job.response, out, n); *job.response_len = n;
            xSemaphoreGive(job.done);
        } else if (job.reply && session_live(&job)) {
            job.reply(job.context, out, n);
        } else if (job.transport == RMLINK_USB && session_live(&job)) {
            usb_reply_t reply = { .session = job.session, .len = n };
            memcpy(reply.data, out, n);
            if (xRingbufferSend(s_usb_replies, &reply, sizeof(reply), pdMS_TO_TICKS(100)) != pdTRUE)
                ESP_LOGW("rmlink", "USB response buffer full; host must reconnect");
        }
    }
}
esp_err_t debug_probe_init(void)
{
    if (s_executor) return ESP_OK;
    _Static_assert(DEBUG_PROBE_PACKET_SIZE == RMLINK_USB_PACKET_SIZE && DAP_PACKET_SIZE == RMLINK_PACKET_SIZE,
                   "Native USB and shared core capacities must match their declarations");
    s_requests = xQueueCreate(DAP_PACKET_COUNT, sizeof(request_t));
    s_usb_replies = xRingbufferCreate(1024, RINGBUF_TYPE_NOSPLIT);
    if (!s_requests || !s_usb_replies) return ESP_ERR_NO_MEM;
    rmlink_flash_init_port();
    esp_err_t capture_result = rmlink_capture_init(capture_wake);
    if (capture_result != ESP_OK)
        ESP_LOGW("rmlink", "Capture unavailable: %s; standard DAP remains enabled", esp_err_to_name(capture_result));
    int executor_core=0;
#if !CONFIG_FREERTOS_UNICORE
    executor_core=CONFIG_RMLINK_EXECUTOR_CORE;
#endif
    if (xTaskCreatePinnedToCore(swd_task, "rmlink_executor", 6144, NULL,
        DEBUG_PROBE_TASK_PRI, &s_executor, executor_core) != pdPASS) return ESP_ERR_NO_MEM;
    return ESP_OK;
}
esp_err_t debug_probe_process_data(const uint8_t *data, size_t len)
{
    if (!s_requests || !data || !len || len > RMLINK_USB_PACKET_SIZE) return ESP_ERR_INVALID_ARG;
    request_t job = { .transport = RMLINK_USB, .session = atomic_load(&s_usb_session), .len = len };
    if (data[0] == 7) { rmlink_abort(RMLINK_USB, job.session); return ESP_OK; }
    memcpy(job.request, data, len);
    bool queued = xQueueSend(s_requests, &job, pdMS_TO_TICKS(100)) == pdTRUE;
    if (queued) capture_wake();
    return queued ? ESP_OK : ESP_ERR_TIMEOUT;
}
esp_err_t rmlink_execute(uint8_t transport, uint32_t session, const uint8_t *data,
        size_t len, uint8_t *response, size_t *response_len)
{
    if (!s_requests || (transport != RMLINK_USB && transport != RMLINK_TCP) || !session
        || !data || !len || len > (transport == RMLINK_USB ? RMLINK_USB_PACKET_SIZE : RMLINK_PACKET_SIZE)
        || !response || !response_len)
        return ESP_ERR_INVALID_ARG;
    if (data[0] == 7) { rmlink_abort(transport, session); *response_len = 0; return ESP_OK; }
    SemaphoreHandle_t done = xSemaphoreCreateBinary();
    if (!done) return ESP_ERR_NO_MEM;
    request_t job = { .transport = transport, .session = session, .len = len,
        .response = response, .response_len = response_len, .done = done };
    memcpy(job.request, data, len);
    if (xQueueSend(s_requests, &job, pdMS_TO_TICKS(100)) != pdTRUE) {
        vSemaphoreDelete(done); return ESP_ERR_TIMEOUT;
    }
    capture_wake();
    /* Don't abandon a queued job: it references the caller's response and semaphore. */
    xSemaphoreTake(done, portMAX_DELAY);
    vSemaphoreDelete(done); return ESP_OK;
}
void rmlink_transport_closed(uint8_t transport, uint32_t session)
{
    if (!s_requests) return;
    if (transport == RMLINK_USB) session = atomic_fetch_add(&s_usb_session, 1);
    else { unsigned expected = session; atomic_compare_exchange_strong(&s_tcp_session, &expected, 0); }
    rmlink_abort(transport, session);
    request_t job = { .transport = transport, .session = session, .close = true };
    /* TCP owns callback context until this FIFO barrier completes. */
    StaticSemaphore_t storage;
    if (transport == RMLINK_TCP) job.done = xSemaphoreCreateBinaryStatic(&storage);
    xQueueSend(s_requests, &job, portMAX_DELAY);
    capture_wake();
    if (job.done) { xSemaphoreTake(job.done, portMAX_DELAY); vSemaphoreDelete(job.done); }
}
void rmlink_tcp_session_open(uint32_t session) { atomic_store(&s_tcp_session, session); }
unsigned rmlink_requested_swj_clock(void) { return DAP_GetSWJClock(); }
esp_err_t rmlink_submit_tcp(uint32_t session, const uint8_t *data, size_t len,
        rmlink_reply_fn reply, void *context)
{
    if (!s_requests || !data || !len || len > RMLINK_PACKET_SIZE || !reply || !session)
        return ESP_ERR_INVALID_ARG;
    if (data[0] == 7) { rmlink_abort(RMLINK_TCP, session); return ESP_OK; }
    request_t job = { .transport = RMLINK_TCP, .session = session, .len = len,
                     .reply = reply, .context = context };
    memcpy(job.request, data, len);
    bool queued = xQueueSend(s_requests, &job, pdMS_TO_TICKS(100)) == pdTRUE;
    if (queued) capture_wake();
    return queued ? ESP_OK : ESP_ERR_TIMEOUT;
}
uint8_t *debug_probe_get_data_to_send(size_t *len, TickType_t timeout)
{
    for (;;) {
        size_t total = 0;
        usb_reply_t *reply = xRingbufferReceive(s_usb_replies, &total, timeout);
        if (!reply) return NULL;
        if (total == sizeof(*reply) && reply->session == atomic_load(&s_usb_session)) {
            *len = reply->len; return reply->data;
        }
        vRingbufferReturnItem(s_usb_replies, reply);
    }
}
void debug_probe_free_sent_data(uint8_t *data)
{ if (data) vRingbufferReturnItem(s_usb_replies, data - offsetof(usb_reply_t, data)); }
int debug_probe_get_proto_caps(void *dest) { return 0; }
void debug_probe_handle_esp32_tdi_bootstrapping(bool rebooting) {}
debug_probe_cmd_response_t debug_probe_handle_command(uint8_t cmd, uint16_t value)
{ return (debug_probe_cmd_response_t){0}; }
#endif
