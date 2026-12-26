#include "ota_manager.h"
#include <string.h>

#ifndef HOST_TEST
#include "stm32f4_regs.h"
/* Linker symbols defining exact Active Slot image bounds (stm32f407vg_app.ld) */
extern const uint8_t _app_flash_start[] __attribute__((weak));
extern const uint8_t _app_flash_end[]   __attribute__((weak));
#endif

/* =========================================================================
 * Module State (zero heap, single active OTA staging session)
 * ========================================================================= */
static ota_meta_t   s_meta;
static bool         s_meta_valid      = false;
static ota_state_t  s_persisted_state = OTA_STATE_IDLE;
static ota_state_t  s_current_state   = OTA_STATE_IDLE;
static bool         s_boot_confirmed  = false;

static uint8_t      s_ver_major       = 1U;
static uint8_t      s_ver_minor       = 0U;
static uint8_t      s_ver_patch       = 0U;

static bool         s_session_active  = false;
static uint32_t     s_total_size      = 0UL;
static uint32_t     s_expected_crc32  = 0UL;
static uint8_t      s_expected_sha256[SHA256_DIGEST_SIZE];
static uint8_t      s_target_major    = 0U;
static uint8_t      s_target_minor    = 0U;
static uint8_t      s_target_patch    = 0U;
static uint32_t     s_next_offset     = 0UL;
static uint32_t     s_stream_crc      = 0UL;
static sha256_ctx_t s_stream_sha;
static bool         s_reboot_pending  = false;

#ifdef HOST_TEST
static uint32_t     s_host_active_size  = 0UL;
static uint32_t     s_host_reboot_count = 0UL;

void ota_manager_host_set_active_size(uint32_t size)
{
    s_host_active_size = size;
}

uint32_t ota_manager_host_get_reboot_count(void)
{
    return s_host_reboot_count;
}

void ota_manager_host_reset_reboot_count(void)
{
    s_host_reboot_count = 0UL;
}
#endif

static uint32_t detect_running_image_size(void)
{
#ifdef HOST_TEST
    if (s_host_active_size >= OTA_MIN_IMAGE_SIZE && s_host_active_size <= OTA_SLOT_MAX_SIZE) {
        return s_host_active_size;
    }
    return 0UL;
#else
    if (_app_flash_start != NULL && _app_flash_end != NULL) {
        uintptr_t start_addr = (uintptr_t)_app_flash_start;
        uintptr_t end_addr   = (uintptr_t)_app_flash_end;
        if (end_addr > start_addr) {
            uintptr_t diff = end_addr - start_addr;
            if (diff >= OTA_MIN_IMAGE_SIZE && diff <= OTA_SLOT_MAX_SIZE) {
                return (uint32_t)diff;
            }
        }
    }
    return 0UL;
#endif
}

static void populate_active_image_digest(ota_meta_t *meta)
{
    uint32_t img_size = detect_running_image_size();
    uint32_t base_addr = OTA_ACTIVE_ADDR;
#ifndef HOST_TEST
    if (_app_flash_start != NULL) {
        base_addr = (uint32_t)(uintptr_t)_app_flash_start;
    }
#endif

    if (img_size >= OTA_MIN_IMAGE_SIZE && img_size <= OTA_SLOT_MAX_SIZE) {
        const uint8_t *img_ptr = stm32f4_flash_ptr(base_addr, img_size);
        if (img_ptr != NULL) {
            meta->active_size  = img_size;
            meta->active_crc32 = ota_crc32(img_ptr, img_size);
            sha256_compute(img_ptr, img_size, meta->active_sha256);
            return;
        }
    }

    meta->active_size  = 0UL;
    meta->active_crc32 = 0UL;
    memset(meta->active_sha256, 0, sizeof(meta->active_sha256));
}

static void clear_staging_session(void)
{
    s_session_active = false;
    s_total_size     = 0UL;
    s_expected_crc32 = 0UL;
    memset(s_expected_sha256, 0, sizeof(s_expected_sha256));
    s_target_major   = 0U;
    s_target_minor   = 0U;
    s_target_patch   = 0U;
    s_next_offset    = 0UL;
    s_stream_crc     = ota_crc32_init();
    sha256_init(&s_stream_sha);
    s_reboot_pending = false;
    s_current_state  = s_persisted_state;
}

void ota_manager_init(uint8_t ver_major, uint8_t ver_minor, uint8_t ver_patch)
{
    s_ver_major      = ver_major;
    s_ver_minor      = ver_minor;
    s_ver_patch      = ver_patch;
    s_boot_confirmed = false;
    s_reboot_pending = false;

    memset(&s_meta, 0, sizeof(s_meta));
    s_meta_valid = ota_meta_load(&s_meta);

    if (s_meta_valid) {
        s_persisted_state = (ota_state_t)s_meta.state;
        if (s_meta.active_size < OTA_MIN_IMAGE_SIZE || s_meta.active_size > OTA_SLOT_MAX_SIZE) {
            populate_active_image_digest(&s_meta);
        }
    } else {
        memset(&s_meta, 0, sizeof(s_meta));
        s_meta.magic            = OTA_META_MAGIC;
        s_meta.struct_version   = OTA_META_VERSION;
        s_meta.state            = (uint8_t)OTA_STATE_IDLE;
        s_meta.active_ver_major = ver_major;
        s_meta.active_ver_minor = ver_minor;
        s_meta.active_ver_patch = ver_patch;
        populate_active_image_digest(&s_meta);
        s_persisted_state       = OTA_STATE_IDLE;
    }

    clear_staging_session();
}

bool ota_manager_confirm_boot(void)
{
    if (s_boot_confirmed) {
        return true;
    }

    /* Preserve ROLLED_BACK status & rollback_count so SCADA observes the recovery */
    if (s_meta_valid && s_persisted_state == OTA_STATE_ROLLED_BACK) {
        s_boot_confirmed = true;
        return true;
    }

    /* Already confirmed in Sector 1 with valid active digest: avoid redundant erase */
    if (s_meta_valid &&
        s_persisted_state == OTA_STATE_CONFIRMED &&
        s_meta.active_size >= OTA_MIN_IMAGE_SIZE &&
        s_meta.active_ver_major == s_ver_major &&
        s_meta.active_ver_minor == s_ver_minor &&
        s_meta.active_ver_patch == s_ver_patch) {
        s_boot_confirmed = true;
        return true;
    }

    ota_meta_t updated = s_meta;
    updated.state            = (uint8_t)OTA_STATE_CONFIRMED;
    updated.boot_attempts    = 0U;
    updated.active_ver_major = s_ver_major;
    updated.active_ver_minor = s_ver_minor;
    updated.active_ver_patch = s_ver_patch;

    if (updated.active_size < OTA_MIN_IMAGE_SIZE || updated.active_size > OTA_SLOT_MAX_SIZE) {
        populate_active_image_digest(&updated);
    }

    if (!ota_meta_save(&updated)) {
        return false;
    }

    s_meta            = updated;
    s_meta_valid      = true;
    s_persisted_state = OTA_STATE_CONFIRMED;
    if (!s_session_active) {
        s_current_state = OTA_STATE_CONFIRMED;
    }
    s_boot_confirmed = true;
    return true;
}

ota_status_t ota_manager_begin(uint32_t total_size,
                               uint32_t expected_crc32,
                               const uint8_t expected_sha256[SHA256_DIGEST_SIZE],
                               uint8_t target_major,
                               uint8_t target_minor,
                               uint8_t target_patch,
                               uint8_t flags)
{
    (void)flags;

    if (expected_sha256 == NULL) {
        return OTA_ERR_INVALID_IMAGE;
    }
    if (total_size == 0UL || total_size > OTA_SLOT_MAX_SIZE) {
        return OTA_ERR_TOO_LARGE;
    }
    if (s_reboot_pending) {
        return OTA_ERR_BUSY;
    }

    /* Idempotency on duplicate OP_OTA_BEGIN after dropped ACK (INTERFACE_CONTRACT.md §5.3) */
    if (s_session_active && s_current_state == OTA_STATE_RECEIVING) {
        if (s_next_offset == 0UL &&
            s_total_size == total_size &&
            s_expected_crc32 == expected_crc32 &&
            memcmp(s_expected_sha256, expected_sha256, SHA256_DIGEST_SIZE) == 0 &&
            s_target_major == target_major &&
            s_target_minor == target_minor &&
            s_target_patch == target_patch) {
            return OTA_OK;
        }
        return OTA_ERR_BUSY;
    }

    /* Erase Sector 6 Staging Slot while live app continues executing from Sector 5 */
    if (!stm32f4_flash_erase_sector(STM32F4_SECTOR_STAGING)) {
        return OTA_ERR_FLASH_ERASE;
    }

    s_session_active = true;
    s_total_size     = total_size;
    s_expected_crc32 = expected_crc32;
    memcpy(s_expected_sha256, expected_sha256, SHA256_DIGEST_SIZE);
    s_target_major   = target_major;
    s_target_minor   = target_minor;
    s_target_patch   = target_patch;
    s_next_offset    = 0UL;
    s_stream_crc     = ota_crc32_init();
    sha256_init(&s_stream_sha);
    s_current_state  = OTA_STATE_RECEIVING;

    return OTA_OK;
}

ota_status_t ota_manager_write_chunk(uint32_t offset,
                                     const uint8_t *data,
                                     uint16_t len)
{
    if (!s_session_active || s_current_state != OTA_STATE_RECEIVING) {
        return OTA_ERR_NO_SESSION;
    }
    if (data == NULL || len == 0U || len > OTA_CHUNK_MAX_DATA) {
        return OTA_ERR_BAD_OFFSET;
    }
    if ((offset & 3UL) != 0UL) {
        return OTA_ERR_BAD_OFFSET;
    }
    if (offset > s_total_size || (uint32_t)len > (s_total_size - offset)) {
        return OTA_ERR_BAD_OFFSET;
    }

    /* Idempotent duplicate retry: already programmed into Sector 6, do NOT rewrite Flash */
    if (offset < s_next_offset) {
        if ((offset + (uint32_t)len) <= s_next_offset) {
            return OTA_OK;
        }
        return OTA_ERR_BAD_OFFSET;
    }

    /* Reject out-of-order gaps */
    if (offset != s_next_offset) {
        return OTA_ERR_BAD_OFFSET;
    }

    /* All non-final chunks must be 4-byte aligned so subsequent offsets stay aligned */
    bool is_final_chunk = ((offset + (uint32_t)len) == s_total_size);
    if (!is_final_chunk && ((len & 3U) != 0U)) {
        return OTA_ERR_BAD_OFFSET;
    }

    if (!stm32f4_flash_write(OTA_STAGING_ADDR + offset, data, (size_t)len)) {
        return OTA_ERR_FLASH_WRITE;
    }

    s_stream_crc = ota_crc32_update(s_stream_crc, data, (size_t)len);
    sha256_update(&s_stream_sha, data, (size_t)len);
    s_next_offset += (uint32_t)len;

    return OTA_OK;
}

ota_status_t ota_manager_finalize(uint32_t expected_crc32,
                                  bool safe_to_reboot,
                                  bool apply_now)
{
    if (!s_session_active ||
        (s_current_state != OTA_STATE_RECEIVING && s_current_state != OTA_STATE_READY)) {
        return OTA_ERR_NO_SESSION;
    }
    if (s_next_offset != s_total_size) {
        return OTA_ERR_BAD_OFFSET;
    }
    if (expected_crc32 != s_expected_crc32) {
        clear_staging_session();
        return OTA_ERR_CRC_MISMATCH;
    }

    /* Full readback verification directly from Sector 6 Staging Flash */
    const uint8_t *staged_ptr = stm32f4_flash_ptr(OTA_STAGING_ADDR, s_total_size);
    if (staged_ptr == NULL) {
        clear_staging_session();
        return OTA_ERR_FLASH_WRITE;
    }

    uint32_t flash_crc = ota_crc32(staged_ptr, s_total_size);
    if (flash_crc != expected_crc32 || ota_crc32_final(s_stream_crc) != expected_crc32) {
        clear_staging_session();
        return OTA_ERR_CRC_MISMATCH;
    }

    uint8_t flash_sha[SHA256_DIGEST_SIZE];
    sha256_compute(staged_ptr, s_total_size, flash_sha);
    if (memcmp(flash_sha, s_expected_sha256, SHA256_DIGEST_SIZE) != 0) {
        clear_staging_session();
        return OTA_ERR_SHA256_MISMATCH;
    }

    if (!ota_validate_vector_table(staged_ptr, s_total_size)) {
        clear_staging_session();
        return OTA_ERR_INVALID_IMAGE;
    }

    /* Verified staged image is ready in Sector 6 */
    s_current_state = OTA_STATE_READY;

    if (!apply_now) {
        return OTA_OK;
    }

    /* Industrial Safety Interlock Gate: refuse reboot if pump or valve is active,
     * but keep verified image staged in Sector 6 (OTA_STATE_READY) for later apply. */
    if (!safe_to_reboot) {
        return OTA_ERR_UNSAFE_STATE;
    }

    /* Commit PENDING_INSTALL metadata to Sector 1 so bootloader installs on reboot */
    ota_meta_t next_meta = s_meta;
    next_meta.active_ver_major  = s_ver_major;
    next_meta.active_ver_minor  = s_ver_minor;
    next_meta.active_ver_patch  = s_ver_patch;
    if (next_meta.active_size < OTA_MIN_IMAGE_SIZE || next_meta.active_size > OTA_SLOT_MAX_SIZE) {
        populate_active_image_digest(&next_meta);
    }

    next_meta.staging_size      = s_total_size;
    next_meta.staging_crc32     = s_expected_crc32;
    memcpy(next_meta.staging_sha256, s_expected_sha256, SHA256_DIGEST_SIZE);
    next_meta.staging_ver_major = s_target_major;
    next_meta.staging_ver_minor = s_target_minor;
    next_meta.staging_ver_patch = s_target_patch;
    next_meta.state             = (uint8_t)OTA_STATE_PENDING_INSTALL;
    next_meta.boot_attempts     = 0U;

    if (!ota_meta_save(&next_meta)) {
        return OTA_ERR_FLASH_WRITE;
    }

    s_meta            = next_meta;
    s_meta_valid      = true;
    s_persisted_state = OTA_STATE_PENDING_INSTALL;
    s_current_state   = OTA_STATE_PENDING_INSTALL;
    s_reboot_pending  = true;

    return OTA_OK;
}

ota_status_t ota_manager_abort(void)
{
    clear_staging_session();
    return OTA_OK;
}

void ota_manager_get_status(ota_status_info_t *out_info)
{
    if (out_info == NULL) {
        return;
    }

    out_info->ota_state      = (uint8_t)s_current_state;
    out_info->next_offset    = s_session_active ? s_next_offset : 0UL;
    out_info->active_crc32   = s_meta.active_crc32;
    out_info->ver_major      = s_ver_major;
    out_info->ver_minor      = s_ver_minor;
    out_info->ver_patch      = s_ver_patch;
    out_info->boot_attempts  = s_meta.boot_attempts;
    out_info->rollback_count = s_meta.rollback_count;
    memcpy(out_info->active_sha256_prefix, s_meta.active_sha256, sizeof(out_info->active_sha256_prefix));
}

bool ota_manager_is_reboot_pending(void)
{
    return s_reboot_pending;
}

void ota_manager_execute_reboot(void)
{
#ifdef HOST_TEST
    s_host_reboot_count++;
    s_reboot_pending = false;
#else
    __asm volatile ("dsb" ::: "memory");
    SCB->AIRCR = SCB_AIRCR_VECTKEY_MASK | (1UL << 2U); /* SYSRESETREQ */
    __asm volatile ("dsb" ::: "memory");
    for (;;) {
        __asm volatile ("nop");
    }
#endif
}
