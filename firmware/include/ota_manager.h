#ifndef OTA_MANAGER_H
#define OTA_MANAGER_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "ota_common.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Live OTA status snapshot mapped directly onto OP_OTA_ACK (28 bytes) */
typedef struct {
    uint8_t  ota_state;                       /* ota_state_t */
    uint32_t next_offset;                     /* Next expected staging byte offset */
    uint32_t active_crc32;                    /* CRC-32 of currently running Active Slot */
    uint8_t  ver_major;                       /* Running firmware major version */
    uint8_t  ver_minor;                       /* Running firmware minor version */
    uint8_t  ver_patch;                       /* Running firmware patch version */
    uint8_t  boot_attempts;                   /* Current bootloader boot attempt counter */
    uint16_t rollback_count;                  /* Cumulative automatic bootloader rollbacks */
    uint8_t  active_sha256_prefix[8];         /* First 8 bytes of active image SHA-256 */
} ota_status_info_t;

/** Initialize application OTA manager with compile-time semantic version.
 *  Loads Sector 1 metadata or computes active Slot 5 CRC-32/SHA-256 on cold boot. */
void ota_manager_init(uint8_t ver_major, uint8_t ver_minor, uint8_t ver_patch);

/** Confirm current firmware boot is healthy (call once FreeRTOS tasks pass self-test).
 *  Transitions PENDING_CONFIRM / IDLE -> CONFIRMED in Sector 1 metadata.
 *  Preserves ROLLED_BACK state and rollback_count if booted after automatic rollback. */
bool ota_manager_confirm_boot(void);

/** Begin an OTA staging session (OP_OTA_BEGIN).
 *  Validates total_size <= 128 KB, erases Sector 6 Staging Slot, enters RECEIVING.
 *  Idempotent on duplicate OP_OTA_BEGIN with identical metadata while next_offset == 0. */
ota_status_t ota_manager_begin(uint32_t total_size,
                               uint32_t expected_crc32,
                               const uint8_t expected_sha256[SHA256_DIGEST_SIZE],
                               uint8_t target_major,
                               uint8_t target_minor,
                               uint8_t target_patch,
                               uint8_t flags);

/** Program a chunk into Sector 6 Staging Slot (OP_OTA_CHUNK).
 *  Supports idempotent duplicate-offset retries if an ACK was lost over noisy UART. */
ota_status_t ota_manager_write_chunk(uint32_t offset,
                                     const uint8_t *data,
                                     uint16_t len);

/** Finalize & verify staged image in Sector 6 (OP_OTA_FINALIZE).
 *  Verifies exact length, full Sector 6 CRC-32, full SHA-256, and ARM vector table.
 *  If apply_now && !safe_to_reboot: keeps image staged (OTA_STATE_READY) and returns
 *  OTA_ERR_UNSAFE_STATE without rebooting.
 *  If apply_now && safe_to_reboot: commits OTA_STATE_PENDING_INSTALL to Sector 1 and
 *  marks reboot pending (caller flushes OP_OTA_ACK then calls ota_manager_execute_reboot). */
ota_status_t ota_manager_finalize(uint32_t expected_crc32,
                                  bool safe_to_reboot,
                                  bool apply_now);

/** Abort any active or staged OTA session without touching Sector 5 or Sector 1. */
ota_status_t ota_manager_abort(void);

/** Populate live OTA status for OP_OTA_ACK / OP_OTA_QUERY responses. */
void ota_manager_get_status(ota_status_info_t *out_info);

/** Returns true once ota_manager_finalize() has committed PENDING_INSTALL for reboot. */
bool ota_manager_is_reboot_pending(void);

/** Execute Cortex-M4 NVIC_SystemReset() (SCB->AIRCR = 0x05FA0004).
 *  Under HOST_TEST, increments a test-observable counter instead of resetting host. */
void ota_manager_execute_reboot(void);

#ifdef HOST_TEST
/* Host unit-test helpers */
void     ota_manager_host_set_active_size(uint32_t size);
uint32_t ota_manager_host_get_reboot_count(void);
void     ota_manager_host_reset_reboot_count(void);
#endif

#ifdef __cplusplus
}
#endif

#endif /* OTA_MANAGER_H */
