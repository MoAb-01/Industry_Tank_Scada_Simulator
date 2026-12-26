#include "bootloader.h"
#include "ota_common.h"
#include "sha256.h"
#include "stm32f4_flash.h"

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifndef HOST_TEST
#include "stm32f4_regs.h"

#define SYSTICK_BASE    (0xE000E010UL)
typedef struct {
    volatile uint32_t CTRL;
    volatile uint32_t LOAD;
    volatile uint32_t VAL;
    volatile uint32_t CALIB;
} Boot_SysTick_Type;
#define BOOT_SYSTICK    ((Boot_SysTick_Type *)SYSTICK_BASE)
#endif

#define COPY_CHUNK_SIZE (256U)

static bool verify_slot_image(uint32_t slot_addr,
                              uint32_t size,
                              uint32_t expected_crc32,
                              const uint8_t expected_sha256[SHA256_DIGEST_SIZE])
{
    if (size < OTA_MIN_IMAGE_SIZE || size > OTA_SLOT_MAX_SIZE) {
        return false;
    }

    const uint8_t *img = stm32f4_flash_ptr(slot_addr, size);
    if (img == NULL) {
        return false;
    }

    if (!ota_validate_vector_table(img, size)) {
        return false;
    }

    if (ota_crc32(img, size) != expected_crc32) {
        return false;
    }

    uint8_t digest[SHA256_DIGEST_SIZE];
    sha256_compute(img, size, digest);
    return (memcmp(digest, expected_sha256, SHA256_DIGEST_SIZE) == 0);
}

static bool copy_flash_slot(uint8_t dst_sector,
                            uint32_t dst_addr,
                            uint32_t src_addr,
                            uint32_t size)
{
    if (size == 0UL || size > OTA_SLOT_MAX_SIZE) {
        return false;
    }

    const uint8_t *src = stm32f4_flash_ptr(src_addr, size);
    if (src == NULL) {
        return false;
    }

    if (!stm32f4_flash_erase_sector(dst_sector)) {
        return false;
    }

    uint8_t buf[COPY_CHUNK_SIZE];
    uint32_t offset = 0UL;
    while (offset < size) {
        uint32_t rem = size - offset;
        uint32_t chunk = (rem > COPY_CHUNK_SIZE) ? COPY_CHUNK_SIZE : rem;
        memcpy(buf, &src[offset], chunk);
        if (!stm32f4_flash_write(dst_addr + offset, buf, chunk)) {
            return false;
        }
        offset += chunk;
    }

    const uint8_t *dst = stm32f4_flash_ptr(dst_addr, size);
    if (dst == NULL) {
        return false;
    }
    return (memcmp(dst, src, size) == 0);
}

static bool perform_rollback_from_backup(ota_meta_t *meta)
{
    if (!verify_slot_image(OTA_BACKUP_ADDR,
                           meta->backup_size,
                           meta->backup_crc32,
                           meta->backup_sha256)) {
        return false;
    }

    if (!copy_flash_slot(STM32F4_SECTOR_ACTIVE,
                         OTA_ACTIVE_ADDR,
                         OTA_BACKUP_ADDR,
                         meta->backup_size)) {
        return false;
    }

    if (!verify_slot_image(OTA_ACTIVE_ADDR,
                           meta->backup_size,
                           meta->backup_crc32,
                           meta->backup_sha256)) {
        return false;
    }

    meta->active_size      = meta->backup_size;
    meta->active_crc32     = meta->backup_crc32;
    memcpy(meta->active_sha256, meta->backup_sha256, SHA256_DIGEST_SIZE);
    meta->active_ver_major = meta->backup_ver_major;
    meta->active_ver_minor = meta->backup_ver_minor;
    meta->active_ver_patch = meta->backup_ver_patch;
    meta->state            = (uint8_t)OTA_STATE_ROLLED_BACK;
    meta->boot_attempts    = 0U;
    meta->rollback_count++;

    (void)ota_meta_save(meta);
    return true;
}

static bool active_slot_has_valid_vectors(void)
{
    const uint8_t *active = stm32f4_flash_ptr(OTA_ACTIVE_ADDR, OTA_MIN_IMAGE_SIZE);
    if (active == NULL) {
        return false;
    }
    return ota_validate_vector_table(active, OTA_MIN_IMAGE_SIZE);
}

boot_action_t ota_bootloader_process(void)
{
    ota_meta_t meta;
    bool meta_valid = ota_meta_load(&meta);

    if (!meta_valid) {
        return active_slot_has_valid_vectors() ? BOOT_ACTION_NORMAL : BOOT_ACTION_NO_VALID_IMAGE;
    }

    /* ---------------------------------------------------------------------
     * 1. PENDING_INSTALL: verify Staging -> backup Active -> install Staging
     * --------------------------------------------------------------------- */
    if (meta.state == (uint8_t)OTA_STATE_PENDING_INSTALL) {
        /* 1a. Validate Staging Sector 6 before touching Active or Backup */
        if (!verify_slot_image(OTA_STAGING_ADDR,
                               meta.staging_size,
                               meta.staging_crc32,
                               meta.staging_sha256)) {
            meta.state = (meta.active_size >= OTA_MIN_IMAGE_SIZE)
                         ? (uint8_t)OTA_STATE_CONFIRMED
                         : (uint8_t)OTA_STATE_IDLE;
            meta.boot_attempts = 0U;
            (void)ota_meta_save(&meta);
            return active_slot_has_valid_vectors()
                   ? BOOT_ACTION_INSTALL_ABORTED
                   : BOOT_ACTION_NO_VALID_IMAGE;
        }

        /* 1b. Copy known-good Active Sector 5 -> Rollback Backup Sector 7 */
        uint32_t backup_len = (meta.active_size >= OTA_MIN_IMAGE_SIZE &&
                               meta.active_size <= OTA_SLOT_MAX_SIZE)
                              ? meta.active_size
                              : OTA_SLOT_MAX_SIZE;

        if (!copy_flash_slot(STM32F4_SECTOR_BACKUP,
                             OTA_BACKUP_ADDR,
                             OTA_ACTIVE_ADDR,
                             backup_len)) {
            /* Active Slot is still intact — abort install safely */
            meta.state = (uint8_t)OTA_STATE_CONFIRMED;
            meta.boot_attempts = 0U;
            (void)ota_meta_save(&meta);
            return active_slot_has_valid_vectors()
                   ? BOOT_ACTION_INSTALL_ABORTED
                   : BOOT_ACTION_NO_VALID_IMAGE;
        }

        /* Record verified Backup metadata */
        const uint8_t *backup_ptr = stm32f4_flash_ptr(OTA_BACKUP_ADDR, backup_len);
        if (backup_ptr == NULL) {
            return BOOT_ACTION_INSTALL_ABORTED;
        }
        meta.backup_size      = backup_len;
        meta.backup_crc32     = ota_crc32(backup_ptr, backup_len);
        sha256_compute(backup_ptr, backup_len, meta.backup_sha256);
        meta.backup_ver_major = meta.active_ver_major;
        meta.backup_ver_minor = meta.active_ver_minor;
        meta.backup_ver_patch = meta.active_ver_patch;

        /* 1c. Copy verified Staging Sector 6 -> Active Sector 5 */
        bool installed = copy_flash_slot(STM32F4_SECTOR_ACTIVE,
                                         OTA_ACTIVE_ADDR,
                                         OTA_STAGING_ADDR,
                                         meta.staging_size) &&
                         verify_slot_image(OTA_ACTIVE_ADDR,
                                           meta.staging_size,
                                           meta.staging_crc32,
                                           meta.staging_sha256);

        if (!installed) {
            /* Install failed: immediately restore Backup Sector 7 -> Active Sector 5 */
            if (perform_rollback_from_backup(&meta)) {
                return BOOT_ACTION_ROLLED_BACK;
            }
            return BOOT_ACTION_NO_VALID_IMAGE;
        }

        /* 1d. Promote Active metadata & enter PENDING_CONFIRM (attempt #1) */
        meta.active_size      = meta.staging_size;
        meta.active_crc32     = meta.staging_crc32;
        memcpy(meta.active_sha256, meta.staging_sha256, SHA256_DIGEST_SIZE);
        meta.active_ver_major = meta.staging_ver_major;
        meta.active_ver_minor = meta.staging_ver_minor;
        meta.active_ver_patch = meta.staging_ver_patch;
        meta.state            = (uint8_t)OTA_STATE_PENDING_CONFIRM;
        meta.boot_attempts    = 1U;
        (void)ota_meta_save(&meta);

        return BOOT_ACTION_INSTALLED;
    }

    /* ---------------------------------------------------------------------
     * 2. PENDING_CONFIRM: track boot attempts; auto-rollback if > 3 attempts
     * --------------------------------------------------------------------- */
    if (meta.state == (uint8_t)OTA_STATE_PENDING_CONFIRM) {
        if (meta.boot_attempts < 255U) {
            meta.boot_attempts++;
        }

        if (meta.boot_attempts > OTA_MAX_BOOT_ATTEMPTS) {
            /* Exceeded 3 boot attempts without confirmation -> AUTOMATIC ROLLBACK */
            if (perform_rollback_from_backup(&meta)) {
                return BOOT_ACTION_ROLLED_BACK;
            }
            return active_slot_has_valid_vectors()
                   ? BOOT_ACTION_NORMAL
                   : BOOT_ACTION_NO_VALID_IMAGE;
        }

        (void)ota_meta_save(&meta);
        if (active_slot_has_valid_vectors()) {
            return BOOT_ACTION_PENDING_RETRY;
        }
        /* Active slot corrupted during PENDING_CONFIRM -> emergency rollback */
        if (perform_rollback_from_backup(&meta)) {
            return BOOT_ACTION_ROLLED_BACK;
        }
        return BOOT_ACTION_NO_VALID_IMAGE;
    }

    /* ---------------------------------------------------------------------
     * 3. Normal boot (IDLE / CONFIRMED / ROLLED_BACK): defense-in-depth check
     * --------------------------------------------------------------------- */
    if (active_slot_has_valid_vectors()) {
        return BOOT_ACTION_NORMAL;
    }

    /* Power-loss recovery: Active Slot unreadable/corrupt, try Backup Sector 7 */
    if (perform_rollback_from_backup(&meta)) {
        return BOOT_ACTION_ROLLED_BACK;
    }

    return BOOT_ACTION_NO_VALID_IMAGE;
}

#ifndef HOST_TEST

static void bootloader_force_safe_halt(void)
{
    /* Enable GPIOD clock, force PD12 (Pump)=LOW, PD13 (Valve)=LOW, PD14 (Fault)=HIGH */
    RCC->AHB1ENR |= RCC_AHB1ENR_GPIODEN;
    GPIOD->MODER = (GPIOD->MODER & ~0xFF000000UL) | 0x55000000UL;
    GPIOD->BSRR = (1UL << (12U + 16U)) | (1UL << (13U + 16U)) | (1UL << 14U);

    for (;;) {
        __asm volatile ("wfi");
    }
}

static void bootloader_jump_to_app(uint32_t app_base)
{
    const volatile uint32_t *vec = (const volatile uint32_t *)(uintptr_t)app_base;
    uint32_t app_sp    = vec[0];
    uint32_t app_reset = vec[1];

    /* Final sanity check on MSP and Reset_Handler */
    if (!active_slot_has_valid_vectors()) {
        bootloader_force_safe_halt();
    }

    /* 1. Mask all interrupts & disable SysTick */
    __asm volatile ("cpsid i" ::: "memory");
    BOOT_SYSTICK->CTRL = 0UL;
    BOOT_SYSTICK->LOAD = 0UL;
    BOOT_SYSTICK->VAL  = 0UL;

    /* 2. Disable & clear all NVIC external interrupts */
    for (uint32_t i = 0U; i < 8U; ++i) {
        NVIC->ICER[i] = 0xFFFFFFFFUL;
        NVIC->ICPR[i] = 0xFFFFFFFFUL;
    }

    /* 3. Relocate Cortex-M4 Vector Table to Active Application Slot (0x08020000) */
    SCB->VTOR = app_base;
    __asm volatile ("dsb\n"
                    "isb\n"
                    ::: "memory");

    /* 4. Reset CONTROL to 0 (privileged Thread mode, MSP) and load app MSP */
    __asm volatile ("msr control, %0\n"
                    "isb\n"
                    "msr msp, %1\n"
                    "cpsie i\n"
                    "bx %2\n"
                    :
                    : "r"(0UL), "r"(app_sp), "r"(app_reset)
                    : "memory");

    /* Unreachable */
    for (;;) {
    }
}

void bootloader_main(void)
{
    boot_action_t action = ota_bootloader_process();
    if (action == BOOT_ACTION_NO_VALID_IMAGE) {
        bootloader_force_safe_halt();
    }
    bootloader_jump_to_app(OTA_ACTIVE_ADDR);
}

#endif /* HOST_TEST */
