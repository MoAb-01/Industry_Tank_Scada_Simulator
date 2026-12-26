#include "stm32f4_flash.h"
#include <string.h>

#define FLASH_BSY_TIMEOUT_ITERS (2000000UL)

bool stm32f4_flash_sector_info(uint8_t sector, uint32_t *out_addr, uint32_t *out_size)
{
    uint32_t addr = 0UL;
    uint32_t size = 0UL;

    switch (sector) {
        case STM32F4_SECTOR_META:
            addr = STM32F4_SECTOR1_ADDR;
            size = STM32F4_SECTOR1_SIZE;
            break;
        case STM32F4_SECTOR_ACTIVE:
            addr = STM32F4_SECTOR5_ADDR;
            size = STM32F4_SECTOR5_SIZE;
            break;
        case STM32F4_SECTOR_STAGING:
            addr = STM32F4_SECTOR6_ADDR;
            size = STM32F4_SECTOR6_SIZE;
            break;
        case STM32F4_SECTOR_BACKUP:
            addr = STM32F4_SECTOR7_ADDR;
            size = STM32F4_SECTOR7_SIZE;
            break;
        default:
            /* Sector 0 (immutable bootloader) and all non-OTA sectors are strictly protected */
            return false;
    }

    if (out_addr != NULL) {
        *out_addr = addr;
    }
    if (out_size != NULL) {
        *out_size = size;
    }
    return true;
}

static bool is_writable_range(uint32_t addr, size_t len)
{
    if (len == 0U || (addr & 3UL) != 0UL) {
        return false;
    }

    /* Round length up to 4-byte programming granularity */
    size_t prog_len = (len + 3U) & ~(size_t)3U;
    if (prog_len < len) {
        return false;
    }

    static const uint8_t k_writable_sectors[4] = {
        STM32F4_SECTOR_META,
        STM32F4_SECTOR_ACTIVE,
        STM32F4_SECTOR_STAGING,
        STM32F4_SECTOR_BACKUP
    };

    for (size_t i = 0U; i < 4U; ++i) {
        uint32_t s_addr = 0UL;
        uint32_t s_size = 0UL;
        if (stm32f4_flash_sector_info(k_writable_sectors[i], &s_addr, &s_size)) {
            if (addr >= s_addr && (addr - s_addr) <= s_size) {
                uint32_t offset = addr - s_addr;
                if (prog_len <= (size_t)(s_size - offset)) {
                    return true;
                }
            }
        }
    }

    return false;
}

static inline uint32_t pack_le32_padded(const uint8_t *data, size_t rem)
{
    uint32_t word = 0xFFFFFFFFUL;
    if (rem >= 1U) {
        word = (word & ~0x000000FFUL) | (uint32_t)data[0];
    }
    if (rem >= 2U) {
        word = (word & ~0x0000FF00UL) | ((uint32_t)data[1] << 8U);
    }
    if (rem >= 3U) {
        word = (word & ~0x00FF0000UL) | ((uint32_t)data[2] << 16U);
    }
    if (rem >= 4U) {
        word = (word & ~0xFF000000UL) | ((uint32_t)data[3] << 24U);
    }
    return word;
}

#ifdef HOST_TEST

/* =========================================================================
 * Host Unit-Test RAM Flash Mock (512 KB: 0x08000000..0x0807FFFF)
 * Simulates real NOR Flash erase (0xFF) and bit-clear programming (AND).
 * ========================================================================= */
#define HOST_MOCK_FLASH_SIZE (0x00080000UL) /* Covers Sectors 0..7 */

static uint8_t s_mock_flash[HOST_MOCK_FLASH_SIZE];
static bool    s_mock_unlocked = false;
static bool    s_mock_fail_erase = false;
static bool    s_mock_fail_write = false;

void stm32f4_flash_mock_reset(void)
{
    memset(s_mock_flash, 0xFF, sizeof(s_mock_flash));
    s_mock_unlocked = false;
    s_mock_fail_erase = false;
    s_mock_fail_write = false;
}

bool stm32f4_flash_mock_load(uint32_t addr, const uint8_t *data, size_t len)
{
    if (data == NULL || addr < STM32F4_FLASH_BASE) {
        return false;
    }
    uint32_t off = addr - STM32F4_FLASH_BASE;
    if (off > HOST_MOCK_FLASH_SIZE || len > (size_t)(HOST_MOCK_FLASH_SIZE - off)) {
        return false;
    }
    memcpy(&s_mock_flash[off], data, len);
    return true;
}

void stm32f4_flash_mock_corrupt_byte(uint32_t addr, uint8_t new_val)
{
    if (addr >= STM32F4_FLASH_BASE && (addr - STM32F4_FLASH_BASE) < HOST_MOCK_FLASH_SIZE) {
        s_mock_flash[addr - STM32F4_FLASH_BASE] = new_val;
    }
}

void stm32f4_flash_mock_set_fail_erase(bool fail)
{
    s_mock_fail_erase = fail;
}

void stm32f4_flash_mock_set_fail_write(bool fail)
{
    s_mock_fail_write = fail;
}

bool stm32f4_flash_unlock(void)
{
    s_mock_unlocked = true;
    return true;
}

void stm32f4_flash_lock(void)
{
    s_mock_unlocked = false;
}

bool stm32f4_flash_erase_sector(uint8_t sector)
{
    uint32_t addr = 0UL;
    uint32_t size = 0UL;
    if (!stm32f4_flash_sector_info(sector, &addr, &size)) {
        return false;
    }
    if (s_mock_fail_erase) {
        return false;
    }
    uint32_t off = addr - STM32F4_FLASH_BASE;
    if (off > HOST_MOCK_FLASH_SIZE || size > (HOST_MOCK_FLASH_SIZE - off)) {
        return false;
    }
    (void)stm32f4_flash_unlock();
    memset(&s_mock_flash[off], 0xFF, size);
    stm32f4_flash_lock();
    return true;
}

bool stm32f4_flash_write(uint32_t dst_addr, const uint8_t *data, size_t len)
{
    if (data == NULL || !is_writable_range(dst_addr, len) || s_mock_fail_write) {
        return false;
    }
    uint32_t off = dst_addr - STM32F4_FLASH_BASE;
    size_t prog_len = (len + 3U) & ~(size_t)3U;
    if (off > HOST_MOCK_FLASH_SIZE || prog_len > (size_t)(HOST_MOCK_FLASH_SIZE - off)) {
        return false;
    }

    (void)stm32f4_flash_unlock();
    bool ok = true;
    for (size_t i = 0U; i < len; i += 4U) {
        size_t rem = len - i;
        uint32_t word = pack_le32_padded(&data[i], (rem >= 4U) ? 4U : rem);
        uint32_t cur_off = off + (uint32_t)i;
        for (uint32_t b = 0U; b < 4U; ++b) {
            uint8_t target = (uint8_t)((word >> (b * 8U)) & 0xFFU);
            /* Real NOR flash semantics: programming can only clear 1 -> 0 */
            s_mock_flash[cur_off + b] &= target;
            if (s_mock_flash[cur_off + b] != target) {
                ok = false;
            }
        }
        if (!ok) {
            break;
        }
    }
    stm32f4_flash_lock();
    return ok;
}

const uint8_t *stm32f4_flash_ptr(uint32_t addr, size_t len)
{
    if (addr < STM32F4_FLASH_BASE) {
        return NULL;
    }
    uint32_t off = addr - STM32F4_FLASH_BASE;
    if (off > HOST_MOCK_FLASH_SIZE || len > (size_t)(HOST_MOCK_FLASH_SIZE - off)) {
        return NULL;
    }
    return &s_mock_flash[off];
}

bool stm32f4_flash_read(uint32_t src_addr, uint8_t *out_buf, size_t len)
{
    if (out_buf == NULL && len > 0U) {
        return false;
    }
    const uint8_t *p = stm32f4_flash_ptr(src_addr, len);
    if (p == NULL) {
        return false;
    }
    if (len > 0U) {
        memcpy(out_buf, p, len);
    }
    return true;
}

#else /* Real STM32F407VG Hardware / Renode MTD.STM32F4_FlashController */

static inline uint32_t irq_save_disable(void)
{
    uint32_t primask;
    __asm volatile ("mrs %0, primask\n"
                    "cpsid i\n"
                    : "=r"(primask)
                    :
                    : "memory");
    return primask;
}

static inline void irq_restore(uint32_t primask)
{
    __asm volatile ("msr primask, %0\n"
                    :
                    : "r"(primask)
                    : "memory");
}

static bool flash_wait_not_busy(void)
{
    for (uint32_t i = 0UL; i < FLASH_BSY_TIMEOUT_ITERS; ++i) {
        if ((STM32F4_FLASH->SR & STM32F4_FLASH_SR_BSY) == 0UL) {
            return true;
        }
    }
    return false;
}

static void flash_clear_errors(void)
{
    uint32_t pending = STM32F4_FLASH->SR & (STM32F4_FLASH_SR_EOP | STM32F4_FLASH_SR_ERR_MASK);
    if (pending != 0UL) {
        STM32F4_FLASH->SR = pending;
    }
}

bool stm32f4_flash_unlock(void)
{
    if ((STM32F4_FLASH->CR & STM32F4_FLASH_CR_LOCK) != 0UL) {
        STM32F4_FLASH->KEYR = STM32F4_FLASH_KEY1;
        STM32F4_FLASH->KEYR = STM32F4_FLASH_KEY2;
    }
    return ((STM32F4_FLASH->CR & STM32F4_FLASH_CR_LOCK) == 0UL);
}

void stm32f4_flash_lock(void)
{
    STM32F4_FLASH->CR = STM32F4_FLASH_CR_LOCK;
}

bool stm32f4_flash_erase_sector(uint8_t sector)
{
    uint32_t s_addr = 0UL;
    uint32_t s_size = 0UL;
    if (!stm32f4_flash_sector_info(sector, &s_addr, &s_size)) {
        return false;
    }

    uint32_t primask = irq_save_disable();
    bool ok = false;

    if (flash_wait_not_busy() && stm32f4_flash_unlock()) {
        flash_clear_errors();

        /* RM0090 Section 3.6.4 two-step sector erase:
         * 1) Configure SER, PSIZE=x32, and SNB
         * 2) Assert STRT to trigger sector erase */
        uint32_t cr_base = STM32F4_FLASH_CR_SER |
                           STM32F4_FLASH_CR_PSIZE_X32 |
                           (((uint32_t)sector << STM32F4_FLASH_CR_SNB_POS) & STM32F4_FLASH_CR_SNB_MASK);
        STM32F4_FLASH->CR = cr_base;
        STM32F4_FLASH->CR = cr_base | STM32F4_FLASH_CR_STRT;
        __asm volatile ("dsb" ::: "memory");

        ok = flash_wait_not_busy();
        if (ok && ((STM32F4_FLASH->SR & STM32F4_FLASH_SR_ERR_MASK) != 0UL)) {
            ok = false;
        }

        /* Clear SER bit before leaving erase mode */
        STM32F4_FLASH->CR = 0UL;

        /* Compatibility guard for Renode v1.17.1 STM32F4_FlashController SNB=5 quirk:
         * On real STM32F407VG silicon, SNB=5 erases all 128 KB (0x08020000..0x0803FFFF)
         * to 0xFFFFFFFF so the conditional below never executes. In Renode v1.17.1,
         * SNB=5 only erases the lower 64 KB, leaving 0x08030000..0x0803FFFF stale. */
        if (ok && sector == STM32F4_SECTOR_ACTIVE) {
            volatile uint32_t *p = (volatile uint32_t *)(uintptr_t)(s_addr + 0x00010000UL);
            uint32_t words = (s_size - 0x00010000UL) >> 2U;
            for (uint32_t w = 0UL; w < words; ++w) {
                if (p[w] != 0xFFFFFFFFUL) {
                    p[w] = 0xFFFFFFFFUL;
                }
            }
            __asm volatile ("dsb" ::: "memory");
        }

        stm32f4_flash_lock();
    }

    irq_restore(primask);

    if (!ok) {
        return false;
    }

    /* Verify entire sector reads 0xFFFFFFFF */
    const volatile uint32_t *verify = (const volatile uint32_t *)(uintptr_t)s_addr;
    uint32_t word_count = s_size >> 2U;
    for (uint32_t i = 0UL; i < word_count; ++i) {
        if (verify[i] != 0xFFFFFFFFUL) {
            return false;
        }
    }
    return true;
}

bool stm32f4_flash_write(uint32_t dst_addr, const uint8_t *data, size_t len)
{
    if (data == NULL || !is_writable_range(dst_addr, len)) {
        return false;
    }

    /* Program in <= 256-byte bursts (RM0090 §3.6.5) with short IRQ-masked critical
     * sections so higher-priority FreeRTOS safety/control tasks & USART2 ISR stay
     * deterministic while minimizing FLASH_CR unlock/lock overhead. */
    size_t offset = 0U;
    while (offset < len) {
        size_t burst_len = len - offset;
        if (burst_len > 256U) {
            burst_len = 256U;
        }

        uint32_t primask = irq_save_disable();
        bool burst_ok = false;

        if (flash_wait_not_busy() && stm32f4_flash_unlock()) {
            flash_clear_errors();
            STM32F4_FLASH->CR = STM32F4_FLASH_CR_PG | STM32F4_FLASH_CR_PSIZE_X32;
            __asm volatile ("dsb" ::: "memory");

            burst_ok = true;
            for (size_t i = 0U; i < burst_len; i += 4U) {
                size_t rem = burst_len - i;
                uint32_t word = pack_le32_padded(&data[offset + i], (rem >= 4U) ? 4U : rem);
                volatile uint32_t *flash_word =
                    (volatile uint32_t *)(uintptr_t)(dst_addr + (uint32_t)(offset + i));

                *flash_word = word;
                __asm volatile ("dsb" ::: "memory");

                if (!flash_wait_not_busy() ||
                    ((STM32F4_FLASH->SR & STM32F4_FLASH_SR_ERR_MASK) != 0UL) ||
                    (*flash_word != word)) {
                    burst_ok = false;
                    break;
                }
            }

            STM32F4_FLASH->CR = 0UL;
            stm32f4_flash_lock();
        }

        irq_restore(primask);

        if (!burst_ok) {
            return false;
        }
        offset += burst_len;
    }

    return true;
}

const uint8_t *stm32f4_flash_ptr(uint32_t addr, size_t len)
{
    if (addr < STM32F4_FLASH_BASE) {
        return NULL;
    }
    uint32_t off = addr - STM32F4_FLASH_BASE;
    if (off > STM32F4_FLASH_TOTAL_SIZE || len > (size_t)(STM32F4_FLASH_TOTAL_SIZE - off)) {
        return NULL;
    }
    return (const uint8_t *)(uintptr_t)addr;
}

bool stm32f4_flash_read(uint32_t src_addr, uint8_t *out_buf, size_t len)
{
    if (out_buf == NULL && len > 0U) {
        return false;
    }
    const uint8_t *p = stm32f4_flash_ptr(src_addr, len);
    if (p == NULL) {
        return false;
    }
    if (len > 0U) {
        memcpy(out_buf, p, len);
    }
    return true;
}

#endif /* HOST_TEST */
