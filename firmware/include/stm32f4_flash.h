#ifndef STM32F4_FLASH_H
#define STM32F4_FLASH_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* =========================================================================
 * STM32F407VG Internal Flash Geometry & OTA Partition Map (1024 KB Flash)
 * ========================================================================= */
#define STM32F4_FLASH_BASE          (0x08000000UL)
#define STM32F4_FLASH_TOTAL_SIZE    (0x00100000UL) /* 1024 KB */

/* Sector Base Addresses & Sizes */
#define STM32F4_SECTOR0_ADDR        (0x08000000UL) /*  16 KB: Immutable Bootloader */
#define STM32F4_SECTOR0_SIZE        (0x00004000UL)

#define STM32F4_SECTOR1_ADDR        (0x08004000UL) /*  16 KB: OTA Boot Metadata */
#define STM32F4_SECTOR1_SIZE        (0x00004000UL)

#define STM32F4_SECTOR5_ADDR        (0x08020000UL) /* 128 KB: Active App Slot */
#define STM32F4_SECTOR5_SIZE        (0x00020000UL)

#define STM32F4_SECTOR6_ADDR        (0x08040000UL) /* 128 KB: OTA Staging Slot */
#define STM32F4_SECTOR6_SIZE        (0x00020000UL)

#define STM32F4_SECTOR7_ADDR        (0x08060000UL) /* 128 KB: Rollback Backup Slot */
#define STM32F4_SECTOR7_SIZE        (0x00020000UL)

/* Logical Sector Numbers (RM0090 FLASH_CR.SNB) */
#define STM32F4_SECTOR_BOOT         0U  /* PROTECTED — NEVER ERASED OR WRITTEN */
#define STM32F4_SECTOR_META         1U
#define STM32F4_SECTOR_ACTIVE       5U
#define STM32F4_SECTOR_STAGING      6U
#define STM32F4_SECTOR_BACKUP       7U

/* =========================================================================
 * STM32F407VG Flash Controller Registers (0x40023C00, RM0090 Section 3.9)
 * ========================================================================= */
typedef struct {
    volatile uint32_t ACR;      /* 0x00: Access control register */
    volatile uint32_t KEYR;     /* 0x04: Key register */
    volatile uint32_t OPTKEYR;  /* 0x08: Option key register */
    volatile uint32_t SR;       /* 0x0C: Status register */
    volatile uint32_t CR;       /* 0x10: Control register */
    volatile uint32_t OPTCR;    /* 0x14: Option control register */
} STM32F4_FLASH_TypeDef;

#define STM32F4_FLASH_REG_BASE      (0x40023C00UL)
#define STM32F4_FLASH               ((STM32F4_FLASH_TypeDef *)STM32F4_FLASH_REG_BASE)

#define STM32F4_FLASH_KEY1          (0x45670123UL)
#define STM32F4_FLASH_KEY2          (0xCDEF89ABUL)

#define STM32F4_FLASH_SR_EOP        (1UL << 0)
#define STM32F4_FLASH_SR_OPERR      (1UL << 1)
#define STM32F4_FLASH_SR_WRPERR     (1UL << 4)
#define STM32F4_FLASH_SR_PGAERR     (1UL << 5)
#define STM32F4_FLASH_SR_PGPERR     (1UL << 6)
#define STM32F4_FLASH_SR_PGSERR     (1UL << 7)
#define STM32F4_FLASH_SR_BSY        (1UL << 16)
#define STM32F4_FLASH_SR_ERR_MASK   (STM32F4_FLASH_SR_OPERR | STM32F4_FLASH_SR_WRPERR | \
                                     STM32F4_FLASH_SR_PGAERR | STM32F4_FLASH_SR_PGPERR | \
                                     STM32F4_FLASH_SR_PGSERR)

#define STM32F4_FLASH_CR_PG         (1UL << 0)
#define STM32F4_FLASH_CR_SER        (1UL << 1)
#define STM32F4_FLASH_CR_MER        (1UL << 2)
#define STM32F4_FLASH_CR_SNB_POS    3U
#define STM32F4_FLASH_CR_SNB_MASK   (0xFUL << STM32F4_FLASH_CR_SNB_POS)
#define STM32F4_FLASH_CR_PSIZE_POS  8U
#define STM32F4_FLASH_CR_PSIZE_X32  (2UL << STM32F4_FLASH_CR_PSIZE_POS)
#define STM32F4_FLASH_CR_STRT       (1UL << 16)
#define STM32F4_FLASH_CR_LOCK       (1UL << 31)

/* =========================================================================
 * Driver API
 * ========================================================================= */

/** Unlock FLASH_CR via KEY1/KEY2 sequence. Returns true if unlocked. */
bool stm32f4_flash_unlock(void);

/** Lock FLASH_CR (sets LOCK bit). */
void stm32f4_flash_lock(void);

/** Return base address & size for allowed OTA sectors (1, 5, 6, 7).
 *  Returns false for Sector 0 (protected bootloader) or any other sector. */
bool stm32f4_flash_sector_info(uint8_t sector, uint32_t *out_addr, uint32_t *out_size);

/** Erase a single allowed sector (ONLY 1, 5, 6, or 7; NEVER Sector 0!).
 *  Handles unlock/lock and verifies erased flash reads 0xFFFFFFFF. */
bool stm32f4_flash_erase_sector(uint8_t sector);

/** Program arbitrary-length byte buffer into an allowed writable sector
 *  starting at a 4-byte aligned address. Trailing partial words (< 4 bytes)
 *  are padded with 0xFF. Every 32-bit word is verified by readback. */
bool stm32f4_flash_write(uint32_t dst_addr, const uint8_t *data, size_t len);

/** Read bytes from Flash (works on both real STM32F4 memory-mapped Flash and HOST_TEST). */
bool stm32f4_flash_read(uint32_t src_addr, uint8_t *out_buf, size_t len);

/** Obtain direct read-only pointer into Flash range [addr, addr + len).
 *  Returns NULL if out of bounds. Zero-copy on STM32F4 and HOST_TEST. */
const uint8_t *stm32f4_flash_ptr(uint32_t addr, size_t len);

#ifdef HOST_TEST
/* Host unit-test RAM Flash mock helpers (512 KB NOR Flash simulation:
 * 0x08000000..0x0807FFFF, enforces erase-before-write 1->0 semantics). */
void stm32f4_flash_mock_reset(void);
bool stm32f4_flash_mock_load(uint32_t addr, const uint8_t *data, size_t len);
void stm32f4_flash_mock_corrupt_byte(uint32_t addr, uint8_t new_val);
void stm32f4_flash_mock_set_fail_erase(bool fail);
void stm32f4_flash_mock_set_fail_write(bool fail);
#endif

#ifdef __cplusplus
}
#endif

#endif /* STM32F4_FLASH_H */
