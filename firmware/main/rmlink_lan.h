/* SPDX-License-Identifier: Apache-2.0 */
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define LAN_LIMIT 8
#define LAN_ALIAS_MAX 128
typedef struct { uint8_t version; char ssid[33]; char password[64]; } credentials_t;
typedef struct { uint8_t version, count; credentials_t items[LAN_LIMIT]; } wifi_list_t;
typedef struct { uint8_t version, length; char text[LAN_ALIAS_MAX+1]; } lan_alias_t;
typedef struct { uint8_t version, count, hashes[LAN_LIMIT][32]; } lan_peers_t;
typedef struct {
    uint8_t op, total, used;
    uint16_t tx;
    int64_t expires;
    uint8_t data[1 + LAN_ALIAS_MAX];
} lan_staging_t;

typedef bool (*lan_save_t)(const char *, const void *, size_t);
typedef struct {
    lan_save_t save;
    lan_alias_t alias;
    lan_peers_t peers;
    wifi_list_t saved, trial;
    credentials_t current, previous;
    uint8_t trial_key[8];
    int64_t trial_deadline, switch_at, connect_deadline, retry_at;
    unsigned revision, index, failures;
    bool online, trying, dirty;
    uint8_t reason;
    lan_staging_t stage[2];
} lan_t;

/* Caller serializes access. now is monotonic milliseconds. */
bool lan_valid(const lan_t *s);
int lan_peer(const lan_t *s, const uint8_t hash[32]);
uint8_t lan_register(lan_t *s, const uint8_t hash[32]);
size_t lan_command(lan_t *s, bool usb, bool busy, bool up, int64_t now,
                   const uint8_t *r, size_t n, uint8_t *out);
void lan_reset(lan_t *s);
bool lan_tick(lan_t *s, int64_t now, bool up, bool auth_failed);
uint8_t lan_configure(lan_t *s, const credentials_t *entry);
