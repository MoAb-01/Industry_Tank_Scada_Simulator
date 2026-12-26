#ifndef BOOTLOADER_H
#define BOOTLOADER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    BOOT_ACTION_NORMAL          = 0U, /* No OTA action needed; boot Active Slot */
    BOOT_ACTION_INSTALLED       = 1U, /* Backed up Active->S7, installed S6->Active, attempt #1 */
    BOOT_ACTION_PENDING_RETRY   = 2U, /* Unconfirmed image retry (boot_attempts <= 3) */
    BOOT_ACTION_ROLLED_BACK     = 3U, /* Exceeded 3 attempts or install fail; restored S7->Active */
    BOOT_ACTION_INSTALL_ABORTED = 4U, /* Staging image invalid or backup failed; kept Active */
    BOOT_ACTION_NO_VALID_IMAGE  = 5U  /* Neither Active nor Backup has valid vector table */
} boot_action_t;

/** Execute bootloader OTA state machine (install / attempt count / rollback).
 *  Compiled for both ARM Sector 0 bootloader and HOST_TEST unit tests. */
boot_action_t ota_bootloader_process(void);

#ifdef __cplusplus
}
#endif

#endif /* BOOTLOADER_H */
