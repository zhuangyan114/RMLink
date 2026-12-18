/* SPDX-License-Identifier: Apache-2.0 */
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"

typedef struct rm_tls rm_tls_t;
esp_err_t rm_tls_init(void);
const uint8_t *rm_tls_fingerprint(void);
rm_tls_t *rm_tls_accept(int fd);
void rm_tls_free(rm_tls_t *t);
bool rm_tls_pending(rm_tls_t *t);
int rm_tls_io(rm_tls_t *t, void *data, size_t n, bool send, bool nonblocking);
bool rm_tls_exact(rm_tls_t *t, void *data, size_t n, bool send);
bool rm_tls_binding(rm_tls_t *t, uint8_t out[12]);
bool rm_pair_begin(uint32_t sequence);
int rm_pair_status(void);
void rm_pair_end(bool ok);
