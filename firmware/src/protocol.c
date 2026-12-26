#include "protocol.h"

#include <string.h>

/* Compact 16-entry IEEE 802.3 CRC-32 nibble LUT (64 B in .rodata, saves 960 B Flash vs 256-entry
 * while staying ~4x faster than bit-by-bit, reflected poly 0xEDB88320). */
static const uint32_t s_crc32_nibble_lut[16] = {
    0x00000000UL, 0x1DB71064UL, 0x3B6E20C8UL, 0x26D930ACUL,
    0x76DC4190UL, 0x6B6B51F4UL, 0x4DB26158UL, 0x5005713CUL,
    0xEDB88320UL, 0xF00F9344UL, 0xD6D6A3E8UL, 0xCB61B38CUL,
    0x9B64C2B0UL, 0x86D3D2D4UL, 0xA00AE278UL, 0xBDBDF21CUL
};

uint32_t proto_crc32(const uint8_t *data, size_t len)
{
    uint32_t crc = 0xFFFFFFFFUL;
    const uint8_t *end = data + len;
    while (data < end) {
        crc ^= (uint32_t)(*data++);
        crc = (crc >> 4U) ^ s_crc32_nibble_lut[crc & 0x0FU];
        crc = (crc >> 4U) ^ s_crc32_nibble_lut[crc & 0x0FU];
    }
    return crc ^ 0xFFFFFFFFUL;
}

int proto_cobs_encode(const uint8_t *in, size_t in_len, uint8_t *out, size_t out_cap)
{
    if (out == NULL || out_cap == 0U || (in == NULL && in_len > 0U)) {
        return -1;
    }
    if (in_len == 0U) {
        out[0] = 0x01U;
        return 1;
    }

    const uint8_t *src = in;
    const uint8_t *src_end = in + in_len;
    uint8_t *code_ptr = out;
    uint8_t *dst = out + 1U;
    uint8_t code = 1U;

    /* Fast pointer loop with zero inner bounds checks when worst-case output fits */
    size_t max_out = in_len + (in_len / 254U) + 1U;
    if (out_cap >= max_out) {
        while (src < src_end) {
            uint8_t b = *src++;
            if (b == 0U) {
                *code_ptr = code;
                code = 1U;
                code_ptr = dst++;
            } else {
                *dst++ = b;
                if (++code == 0xFFU && src < src_end) {
                    *code_ptr = code;
                    code = 1U;
                    code_ptr = dst++;
                }
            }
        }
        *code_ptr = code;
        return (int)(dst - out);
    }

    /* Bounds-checked fallback for tight caller buffers */
    uint8_t *out_end = out + out_cap;
    while (src < src_end) {
        uint8_t b = *src++;
        if (b == 0U) {
            if (code_ptr >= out_end) {
                return -1;
            }
            *code_ptr = code;
            code = 1U;
            code_ptr = dst++;
        } else {
            if (dst >= out_end) {
                return -1;
            }
            *dst++ = b;
            if (++code == 0xFFU && src < src_end) {
                if (code_ptr >= out_end) {
                    return -1;
                }
                *code_ptr = code;
                code = 1U;
                code_ptr = dst++;
            }
        }
    }

    if (code_ptr >= out_end) {
        return -1;
    }
    *code_ptr = code;
    return (int)(dst - out);
}

int proto_cobs_decode(const uint8_t *in, size_t in_len, uint8_t *out, size_t out_cap)
{
    if (in == NULL || out == NULL || in_len == 0U) {
        return -1;
    }

    const uint8_t *src = in;
    const uint8_t *src_end = in + in_len;
    uint8_t *dst = out;
    uint8_t *dst_end = out + out_cap;

    while (src < src_end) {
        uint8_t code = *src++;
        if (code == 0U) {
            return -1;
        }
        size_t copy_len = (size_t)(code - 1U);
        if (copy_len > (size_t)(src_end - src) || copy_len > (size_t)(dst_end - dst)) {
            return -1;
        }
        const uint8_t *block_end = src + copy_len;
        while (src < block_end) {
            uint8_t b = *src++;
            if (b == 0U) {
                return -1;
            }
            *dst++ = b;
        }
        if (code < 0xFFU && src < src_end) {
            if (dst >= dst_end) {
                return -1;
            }
            *dst++ = 0x00U;
        }
    }

    return (int)(dst - out);
}

static inline void write_le32(uint8_t *dst, uint32_t val)
{
    dst[0] = (uint8_t)(val & 0xFFU);
    dst[1] = (uint8_t)((val >> 8U) & 0xFFU);
    dst[2] = (uint8_t)((val >> 16U) & 0xFFU);
    dst[3] = (uint8_t)((val >> 24U) & 0xFFU);
}

static inline uint32_t read_le32(const uint8_t *src)
{
    return ((uint32_t)src[0]) |
           ((uint32_t)src[1] << 8U) |
           ((uint32_t)src[2] << 16U) |
           ((uint32_t)src[3] << 24U);
}

int proto_encode_frame(uint8_t opcode, uint8_t seq, const void *payload,
                       uint8_t payload_len, uint8_t *out_buf, size_t out_cap)
{
    if (out_buf == NULL || payload_len > PROTO_MAX_PAYLOAD ||
        (payload == NULL && payload_len > 0U)) {
        return -1;
    }

    uint8_t raw[PROTO_MAX_RAW_FRAME];
    raw[0] = PROTO_VERSION;
    raw[1] = opcode;
    raw[2] = payload_len;
    raw[3] = seq;

    if (payload_len > 0U) {
        memcpy(&raw[PROTO_HEADER_SIZE], payload, payload_len);
    }

    size_t body_len = PROTO_HEADER_SIZE + (size_t)payload_len;
    uint32_t crc = proto_crc32(raw, body_len);
    write_le32(&raw[body_len], crc);

    size_t raw_len = body_len + PROTO_CRC_SIZE;
    if (out_cap < 2U) {
        return -1;
    }
    int enc_len = proto_cobs_encode(raw, raw_len, out_buf, out_cap - 1U);
    if (enc_len < 0) {
        return -1;
    }

    out_buf[enc_len] = 0x00U;
    return enc_len + 1;
}

void proto_rx_parser_init(proto_rx_parser_t *parser)
{
    if (parser == NULL) {
        return;
    }
    memset(parser, 0, sizeof(*parser));
}

bool proto_rx_parser_feed(proto_rx_parser_t *parser, uint8_t byte, proto_frame_t *out_frame)
{
    if (parser == NULL || out_frame == NULL) {
        return false;
    }

    if (byte == 0x00U) {
        if (parser->overflow) {
            parser->overflow = false;
            parser->enc_len = 0U;
            parser->rx_crc_errors++;
            return false;
        }
        if (parser->enc_len == 0U) {
            /* Discard empty chunks between delimiters */
            return false;
        }

        uint8_t raw[PROTO_MAX_RAW_FRAME];
        int dec_len = proto_cobs_decode(parser->enc_buf, parser->enc_len, raw, sizeof(raw));
        parser->enc_len = 0U;

        if (dec_len < (int)(PROTO_HEADER_SIZE + PROTO_CRC_SIZE)) {
            parser->rx_crc_errors++;
            return false;
        }

        uint8_t version = raw[0];
        uint8_t opcode = raw[1];
        uint8_t payload_len = raw[2];
        uint8_t seq = raw[3];

        if (version != PROTO_VERSION ||
            payload_len > PROTO_MAX_PAYLOAD ||
            (size_t)payload_len != ((size_t)dec_len - PROTO_HEADER_SIZE - PROTO_CRC_SIZE)) {
            parser->rx_crc_errors++;
            return false;
        }

        size_t body_len = PROTO_HEADER_SIZE + (size_t)payload_len;
        uint32_t expected_crc = read_le32(&raw[body_len]);
        uint32_t computed_crc = proto_crc32(raw, body_len);
        if (computed_crc != expected_crc) {
            parser->rx_crc_errors++;
            return false;
        }

        out_frame->header.version = version;
        out_frame->header.opcode = opcode;
        out_frame->header.payload_len = payload_len;
        out_frame->header.seq = seq;
        if (payload_len > 0U) {
            memcpy(out_frame->payload, &raw[PROTO_HEADER_SIZE], payload_len);
        }

        parser->rx_ok_frames++;
        return true;
    }

    if (parser->overflow) {
        return false;
    }

    if (parser->enc_len < sizeof(parser->enc_buf)) {
        parser->enc_buf[parser->enc_len++] = byte;
    } else {
        parser->overflow = true;
    }
    return false;
}
