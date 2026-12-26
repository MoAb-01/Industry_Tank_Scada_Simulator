#ifndef OTA_COMMON_H
#define OTA_COMMON_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "sha256.h"
#include "stm32f4_flash.h"

#ifdef __cplusplus
extern "C" {
#endif

/* =========================================================================
 * STM32F407VG Dual-Slot OTA Partition Constants (INTERFACE_CONTRACT.md §5.1)
 * ========================================================================= */
#define OTA_BOOT_ADDR         STM32F4_SECTOR0_ADDR   /* 0x08000000 (16 KB) */
#define OTA_META_ADDR         STM32F4_SECTOR1_ADDR   /* 0x08004000 (16 KB) */
#define OTA_ACTIVE_ADDR       STM32F4_SECTOR5_ADDR   /* 0x08020000 (128 KB) */
#define OTA_STAGING_ADDR      STM32F4_SECTOR6_ADDR   /* 0x08040000 (128 KB) */
#define OTA_BACKUP_ADDR       STM32F4_SECTOR7_ADDR   /* 0x08060000 (128 KB) */

#define OTA_SLOT_MAX_SIZE     (131072UL)             /* 128 KB max application image */
#define OTA_MIN_IMAGE_SIZE    (256UL)                /* Minimum valid Cortex-M4 image */
#define OTA_CHUNK_MAX_DATA    (96U)                  /* Max raw data bytes per OP_OTA_CHUNK */
#define OTA_MAX_BOOT_ATTEMPTS (3U)                   /* Rollback after >3 failed attempts */

#define OTA_SRAM_START        (0x20000000UL)
#define OTA_SRAM_END          (0x20020000UL)         /* 128 KB STM32F407VG main SRAM */

#define OTA_META_MAGIC        (0x4F544131UL)         /* "OTA1" */
#define OTA_META_VERSION      (1U)

/* =========================================================================
 * OTA Status & State Enums (INTERFACE_CONTRACT.md §5.2)
 * ========================================================================= */
typedef enum {
    OTA_OK                  = 0U,
    OTA_ERR_BUSY            = 1U,
    OTA_ERR_TOO_LARGE       = 2U,
    OTA_ERR_BAD_OFFSET      = 3U,
    OTA_ERR_FLASH_ERASE     = 4U,
    OTA_ERR_FLASH_WRITE     = 5U,
    OTA_ERR_CRC_MISMATCH    = 6U,
    OTA_ERR_SHA256_MISMATCH = 7U,
    OTA_ERR_INVALID_IMAGE   = 8U,
    OTA_ERR_UNSAFE_STATE    = 9U,
    OTA_ERR_NO_SESSION      = 10U
} ota_status_t;

typedef enum {
    OTA_STATE_IDLE            = 0U,
    OTA_STATE_RECEIVING       = 1U,
    OTA_STATE_READY           = 2U,
    OTA_STATE_PENDING_INSTALL = 3U,
    OTA_STATE_PENDING_CONFIRM = 4U,
    OTA_STATE_CONFIRMED       = 5U,
    OTA_STATE_ROLLED_BACK     = 6U
} ota_state_t;

/* =========================================================================
 * Persistent Boot Control Metadata stored in Sector 1 @ 0x08004000
 * Naturally 4-byte aligned, protected by IEEE 802.3 CRC-32.
 * ========================================================================= */
typedef struct {
    uint32_t magic;                      /* OTA_META_MAGIC (0x4F544131) */
    uint16_t struct_version;             /* OTA_META_VERSION (1) */
    uint8_t  state;                      /* ota_state_t */
    uint8_t  boot_attempts;              /* Incremented by bootloader while PENDING_CONFIRM */
    uint16_t rollback_count;             /* Cumulative automatic bootloader rollbacks */
    uint16_t reserved0;

    /* Currently Active Slot (Sector 5 @ 0x08020000) */
    uint32_t active_size;
    uint32_t active_crc32;
    uint8_t  active_sha256[SHA256_DIGEST_SIZE];
    uint8_t  active_ver_major;
    uint8_t  active_ver_minor;
    uint8_t  active_ver_patch;
    uint8_t  reserved1;

    /* Staged Slot (Sector 6 @ 0x08040000) */
    uint32_t staging_size;
    uint32_t staging_crc32;
    uint8_t  staging_sha256[SHA256_DIGEST_SIZE];
    uint8_t  staging_ver_major;
    uint8_t  staging_ver_minor;
    uint8_t  staging_ver_patch;
    uint8_t  reserved2;

    /* Rollback Backup Slot (Sector 7 @ 0x08060000) */
    uint32_t backup_size;
    uint32_t backup_crc32;
    uint8_t  backup_sha256[SHA256_DIGEST_SIZE];
    uint8_t  backup_ver_major;
    uint8_t  backup_ver_minor;
    uint8_t  backup_ver_patch;
    uint8_t  reserved3;

    /* IEEE 802.3 CRC-32 over offset 0 .. offsetof(ota_meta_t, meta_crc32) */
    uint32_t meta_crc32;
} ota_meta_t;

_Static_assert(sizeof(ota_meta_t) == 148U, "ota_meta_t must be 148 bytes (4-byte aligned)");
_Static_assert((sizeof(ota_meta_t) % 4U) == 0U, "ota_meta_t must be 32-bit word aligned");

/* =========================================================================
 * Self-Contained IEEE 802.3 CRC-32 (16-entry nibble LUT, 64 B .rodata)
 * Matches Python zlib.crc32 and firmware/src/protocol.c proto_crc32().
 * ========================================================================= */
static inline uint32_t ota_crc32_init(void)
{
    return 0xFFFFFFFFUL;
}

static inline uint32_t ota_crc32_update(uint32_t crc, const uint8_t *data, size_t len)
{
    static const uint32_t k_nibble_lut[16] = {
        0x00000000UL, 0x1DB71064UL, 0x3B6E20C8UL, 0x26D930ACUL,
        0x76DC4190UL, 0x6B6B51F4UL, 0x4DB26158UL, 0x5005713CUL,
        0xEDB88320UL, 0xF00F9344UL, 0xD6D6A3E8UL, 0xCB61B38CUL,
        0x9B64C2B0UL, 0x86D3D2D4UL, 0xA00AE278UL, 0xBDBDF21CUL
    };

    for (size_t i = 0U; i < len; ++i) {
        crc ^= (uint32_t)data[i];
        crc = (crc >> 4U) ^ k_nibble_lut[crc & 0x0FUL];
        crc = (crc >> 4U) ^ k_nibble_lut[crc & 0x0FUL];
    }
    return crc;
}

static inline uint32_t ota_crc32_final(uint32_t crc)
{
    return crc ^ 0xFFFFFFFFUL;
}

static inline uint32_t ota_crc32(const uint8_t *data, size_t len)
{
    if (data == NULL && len > 0U) {
        return 0UL;
    }
    return ota_crc32_final(ota_crc32_update(ota_crc32_init(), data, len));
}

/* =========================================================================
 * ARM Cortex-M4 Vector Table Validation Helper (INTERFACE_CONTRACT.md §5.1)
 * ========================================================================= */
static inline uint32_t ota_read_le32(const uint8_t *p)
{
    return (uint32_t)p[0] |
           ((uint32_t)p[1] << 8U) |
           ((uint32_t)p[2] << 16U) |
           ((uint32_t)p[3] << 24U);
}

static inline bool ota_validate_vector_table(const uint8_t *image, uint32_t size)
{
    if (image == NULL || size < OTA_MIN_IMAGE_SIZE || size > OTA_SLOT_MAX_SIZE) {
        return false;
    }

    uint32_t initial_sp = ota_read_le32(&image[0]);
    uint32_t reset_vec  = ota_read_le32(&image[4]);

    /* Initial MSP must lie within STM32F407VG 128 KB SRAM and be 4-byte aligned */
    if (initial_sp < OTA_SRAM_START || initial_sp > OTA_SRAM_END || ((initial_sp & 3UL) != 0UL)) {
        return false;
    }

    /* Reset_Handler must have Thumb bit set and point inside Active App Slot (Sector 5) */
    if ((reset_vec & 1UL) == 0UL) {
        return false;
    }
    uint32_t reset_addr = reset_vec & ~1UL;
    if (reset_addr < OTA_ACTIVE_ADDR || reset_addr >= (OTA_ACTIVE_ADDR + OTA_SLOT_MAX_SIZE)) {
        return false;
    }

    return true;
}

/* =========================================================================
 * Metadata Integrity & Flash Persistence Helpers (Sector 1 @ 0x08004000)
 * ========================================================================= */
static inline uint32_t ota_meta_compute_crc(const ota_meta_t *meta)
{
    return ota_crc32((const uint8_t *)meta, offsetof(ota_meta_t, meta_crc32));
}

static inline bool ota_meta_is_valid(const ota_meta_t *meta)
{
    if (meta == NULL) {
        return false;
    }
    if (meta->magic != OTA_META_MAGIC || meta->struct_version != OTA_META_VERSION) {
        return false;
    }
    if (meta->state > (uint8_t)OTA_STATE_ROLLED_BACK) {
        return false;
    }
    return (meta->meta_crc32 == ota_meta_compute_crc(meta));
}

static inline bool ota_meta_load(ota_meta_t *out_meta)
{
    if (out_meta == NULL) {
        return false;
    }
    if (!stm32f4_flash_read(OTA_META_ADDR, (uint8_t *)out_meta, sizeof(ota_meta_t))) {
        return false;
    }
    return ota_meta_is_valid(out_meta);
}

static inline bool ota_meta_save(const ota_meta_t *meta)
{
    if (meta == NULL) {
        return false;
    }
    ota_meta_t copy = *meta;
    copy.magic = OTA_META_MAGIC;
    copy.struct_version = OTA_META_VERSION;
    copy.meta_crc32 = ota_meta_compute_crc(&copy);

    if (!stm32f4_flash_erase_sector(STM32F4_SECTOR_META)) {
        return false;
    }
    if (!stm32f4_flash_write(OTA_META_ADDR, (const uint8_t *)&copy, sizeof(ota_meta_t))) {
        return false;
    }

    const uint8_t *rb = stm32f4_flash_ptr(OTA_META_ADDR, sizeof(ota_meta_t));
    if (rb == NULL) {
        return false;
    }
    return (memcmp(&copy, rb, sizeof(ota_meta_t)) == 0);
}

#ifdef __cplusplus
}
#endif

#endif /* OTA_COMMON_H */
