#ifndef SHA256_H
#define SHA256_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define SHA256_DIGEST_SIZE 32U
#define SHA256_BLOCK_SIZE  64U

typedef struct {
    uint32_t digest[8];
    uint64_t total_bytes;
    uint8_t  block[SHA256_BLOCK_SIZE];
    size_t   block_used;
} sha256_ctx_t;

void sha256_init(sha256_ctx_t *ctx);
void sha256_update(sha256_ctx_t *ctx, const uint8_t *input, size_t length);
void sha256_final(sha256_ctx_t *ctx, uint8_t output[SHA256_DIGEST_SIZE]);
void sha256_compute(const uint8_t *input, size_t length, uint8_t output[SHA256_DIGEST_SIZE]);

#ifdef __cplusplus
}
#endif

#endif /* SHA256_H */
