#include "sha256.h"
#include <string.h>

/* FIPS 180-4 initial hash values (fractional parts of sqrt of first 8 primes) */
static const uint32_t k_sha256_iv[8] = {
    0x6A09E667UL, 0xBB67AE85UL, 0x3C6EF372UL, 0xA54FF53AUL,
    0x510E527FUL, 0x9B05688CUL, 0x1F83D9ABUL, 0x5BE0CD19UL,
};

/* FIPS 180-4 round constants (fractional parts of cbrt of first 64 primes) */
static const uint32_t k_sha256_rc[64] = {
    0x428A2F98UL, 0x71374491UL, 0xB5C0FBCFUL, 0xE9B5DBA5UL,
    0x3956C25BUL, 0x59F111F1UL, 0x923F82A4UL, 0xAB1C5ED5UL,
    0xD807AA98UL, 0x12835B01UL, 0x243185BEUL, 0x550C7DC3UL,
    0x72BE5D74UL, 0x80DEB1FEUL, 0x9BDC06A7UL, 0xC19BF174UL,
    0xE49B69C1UL, 0xEFBE4786UL, 0x0FC19DC6UL, 0x240CA1CCUL,
    0x2DE92C6FUL, 0x4A7484AAUL, 0x5CB0A9DCUL, 0x76F988DAUL,
    0x983E5152UL, 0xA831C66DUL, 0xB00327C8UL, 0xBF597FC7UL,
    0xC6E00BF3UL, 0xD5A79147UL, 0x06CA6351UL, 0x14292967UL,
    0x27B70A85UL, 0x2E1B2138UL, 0x4D2C6DFCUL, 0x53380D13UL,
    0x650A7354UL, 0x766A0ABBUL, 0x81C2C92EUL, 0x92722C85UL,
    0xA2BFE8A1UL, 0xA81A664BUL, 0xC24B8B70UL, 0xC76C51A3UL,
    0xD192E819UL, 0xD6990624UL, 0xF40E3585UL, 0x106AA070UL,
    0x19A4C116UL, 0x1E376C08UL, 0x2748774CUL, 0x34B0BCB5UL,
    0x391C0CB3UL, 0x4ED8AA4AUL, 0x5B9CCA4FUL, 0x682E6FF3UL,
    0x748F82EEUL, 0x78A5636FUL, 0x84C87814UL, 0x8CC70208UL,
    0x90BEFFFAUL, 0xA4506CEBUL, 0xBEF9A3F7UL, 0xC67178F2UL,
};

static inline uint32_t ror32(uint32_t val, uint32_t shift)
{
    return (val >> shift) | (val << (32U - shift));
}

static inline uint32_t load_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24U) |
           ((uint32_t)p[1] << 16U) |
           ((uint32_t)p[2] << 8U)  |
           (uint32_t)p[3];
}

static inline void store_be32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)((v >> 24U) & 0xFFU);
    p[1] = (uint8_t)((v >> 16U) & 0xFFU);
    p[2] = (uint8_t)((v >> 8U) & 0xFFU);
    p[3] = (uint8_t)(v & 0xFFU);
}

static void sha256_compress(uint32_t digest[8], const uint8_t blk[SHA256_BLOCK_SIZE])
{
    uint32_t w[16];
    for (uint32_t i = 0U; i < 16U; ++i) {
        w[i] = load_be32(&blk[i * 4U]);
    }

    uint32_t a = digest[0];
    uint32_t b = digest[1];
    uint32_t c = digest[2];
    uint32_t d = digest[3];
    uint32_t e = digest[4];
    uint32_t f = digest[5];
    uint32_t g = digest[6];
    uint32_t h = digest[7];

    for (uint32_t round = 0U; round < 64U; ++round) {
        uint32_t wi;
        if (round < 16U) {
            wi = w[round];
        } else {
            uint32_t w_m15 = w[(round - 15U) & 15U];
            uint32_t w_m2  = w[(round - 2U) & 15U];
            uint32_t s0 = ror32(w_m15, 7U) ^ ror32(w_m15, 18U) ^ (w_m15 >> 3U);
            uint32_t s1 = ror32(w_m2, 17U) ^ ror32(w_m2, 19U) ^ (w_m2 >> 10U);
            wi = w[round & 15U] + s0 + w[(round - 7U) & 15U] + s1;
            w[round & 15U] = wi;
        }

        uint32_t S1 = ror32(e, 6U) ^ ror32(e, 11U) ^ ror32(e, 25U);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t temp1 = h + S1 + ch + k_sha256_rc[round] + wi;

        uint32_t S0 = ror32(a, 2U) ^ ror32(a, 13U) ^ ror32(a, 22U);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t temp2 = S0 + maj;

        h = g;
        g = f;
        f = e;
        e = d + temp1;
        d = c;
        c = b;
        b = a;
        a = temp1 + temp2;
    }

    digest[0] += a;
    digest[1] += b;
    digest[2] += c;
    digest[3] += d;
    digest[4] += e;
    digest[5] += f;
    digest[6] += g;
    digest[7] += h;
}

void sha256_init(sha256_ctx_t *ctx)
{
    if (ctx == NULL) {
        return;
    }
    memcpy(ctx->digest, k_sha256_iv, sizeof(ctx->digest));
    ctx->total_bytes = 0ULL;
    ctx->block_used = 0U;
}

void sha256_update(sha256_ctx_t *ctx, const uint8_t *input, size_t length)
{
    if (ctx == NULL || (input == NULL && length > 0U)) {
        return;
    }

    ctx->total_bytes += (uint64_t)length;
    size_t pos = 0U;

    if (ctx->block_used > 0U) {
        size_t space = SHA256_BLOCK_SIZE - ctx->block_used;
        size_t take = (length < space) ? length : space;
        memcpy(&ctx->block[ctx->block_used], input, take);
        ctx->block_used += take;
        pos += take;
        if (ctx->block_used == SHA256_BLOCK_SIZE) {
            sha256_compress(ctx->digest, ctx->block);
            ctx->block_used = 0U;
        }
    }

    while ((length - pos) >= SHA256_BLOCK_SIZE) {
        sha256_compress(ctx->digest, &input[pos]);
        pos += SHA256_BLOCK_SIZE;
    }

    if (pos < length) {
        size_t rem = length - pos;
        memcpy(ctx->block, &input[pos], rem);
        ctx->block_used = rem;
    }
}

void sha256_final(sha256_ctx_t *ctx, uint8_t output[SHA256_DIGEST_SIZE])
{
    if (ctx == NULL || output == NULL) {
        return;
    }

    uint64_t bit_count = ctx->total_bytes * 8ULL;

    ctx->block[ctx->block_used++] = 0x80U;
    if (ctx->block_used > 56U) {
        memset(&ctx->block[ctx->block_used], 0, SHA256_BLOCK_SIZE - ctx->block_used);
        sha256_compress(ctx->digest, ctx->block);
        ctx->block_used = 0U;
    }

    memset(&ctx->block[ctx->block_used], 0, 56U - ctx->block_used);
    store_be32(&ctx->block[56], (uint32_t)(bit_count >> 32U));
    store_be32(&ctx->block[60], (uint32_t)(bit_count & 0xFFFFFFFFUL));
    sha256_compress(ctx->digest, ctx->block);

    for (uint32_t i = 0U; i < 8U; ++i) {
        store_be32(&output[i * 4U], ctx->digest[i]);
    }
}

void sha256_compute(const uint8_t *input, size_t length, uint8_t output[SHA256_DIGEST_SIZE])
{
    sha256_ctx_t ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, input, length);
    sha256_final(&ctx, output);
}
