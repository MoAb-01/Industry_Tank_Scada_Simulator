#include <errno.h>
#include <stdint.h>
#include <sys/stat.h>

#include "stm32f4_regs.h"

extern const uint32_t g_pfnVectors[];

/* Minimal SystemInit called from Reset_Handler before main() */
__attribute__((used))
void SystemInit(void)
{
    /* Point VTOR to this image's linked vector table (0x08000000 standalone or 0x08020000 app slot) */
    SCB->VTOR = (uint32_t)(uintptr_t)g_pfnVectors;

    /* Set NVIC priority grouping to 4 preemption bits, 0 subpriority bits (FreeRTOS requirement) */
    SCB->AIRCR = SCB_AIRCR_VECTKEY_MASK | SCB_AIRCR_PRIGROUP_4_0;

    /* Ensure FPU CP10/CP11 full access */
    SCB->CPACR |= (0xFUL << 20);
    __asm volatile ("dsb");
    __asm volatile ("isb");
}

/* Minimal newlib syscall stubs for warning-free bare-metal linking */
extern uint8_t _end;

void *_sbrk(int incr)
{
    static uint8_t *heap_end = &_end;
    uint8_t *prev = heap_end;
    heap_end += incr;
    return (void *)prev;
}

int _close(int file)
{
    (void)file;
    return -1;
}

int _fstat(int file, struct stat *st)
{
    (void)file;
    st->st_mode = S_IFCHR;
    return 0;
}

int _isatty(int file)
{
    (void)file;
    return 1;
}

int _lseek(int file, int ptr, int dir)
{
    (void)file;
    (void)ptr;
    (void)dir;
    return 0;
}

int _read(int file, char *ptr, int len)
{
    (void)file;
    (void)ptr;
    (void)len;
    return 0;
}

int _write(int file, char *ptr, int len)
{
    (void)file;
    (void)ptr;
    return len;
}
