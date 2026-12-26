#ifndef STM32F4_REGS_H
#define STM32F4_REGS_H

#include <stdint.h>

#define __IO volatile

/* =========================================================================
 * Cortex-M4 Core Peripherals (SCB, NVIC, CoreDebug, DWT)
 * ========================================================================= */

typedef struct {
    __IO uint32_t CPUID;    /* 0x00 */
    __IO uint32_t ICSR;     /* 0x04 */
    __IO uint32_t VTOR;     /* 0x08 */
    __IO uint32_t AIRCR;    /* 0x0C */
    __IO uint32_t SCR;      /* 0x10 */
    __IO uint32_t CCR;      /* 0x14 */
    __IO uint8_t  SHP[12];  /* 0x18 */
    __IO uint32_t SHCSR;    /* 0x24 */
    __IO uint32_t CFSR;     /* 0x28 */
    __IO uint32_t HFSR;     /* 0x2C */
    __IO uint32_t DFSR;     /* 0x30 */
    __IO uint32_t MMFAR;    /* 0x34 */
    __IO uint32_t BFAR;     /* 0x38 */
    __IO uint32_t AFSR;     /* 0x3C */
    uint32_t      RESERVED0[18];
    __IO uint32_t CPACR;    /* 0x88 */
} SCB_Type;

typedef struct {
    __IO uint32_t ISER[8];  /* 0x000 */
    uint32_t      RESERVED0[24];
    __IO uint32_t ICER[8];  /* 0x080 */
    uint32_t      RESERVED1[24];
    __IO uint32_t ISPR[8];  /* 0x100 */
    uint32_t      RESERVED2[24];
    __IO uint32_t ICPR[8];  /* 0x180 */
    uint32_t      RESERVED3[24];
    __IO uint32_t IABR[8];  /* 0x200 */
    uint32_t      RESERVED4[56];
    __IO uint8_t  IP[240];  /* 0x300 */
} NVIC_Type;

typedef struct {
    __IO uint32_t DHCSR;    /* 0x00 */
    __IO uint32_t DCRSR;    /* 0x04 */
    __IO uint32_t DCRDR;    /* 0x08 */
    __IO uint32_t DEMCR;    /* 0x0C */
} CoreDebug_Type;

typedef struct {
    __IO uint32_t CTRL;     /* 0x00 */
    __IO uint32_t CYCCNT;   /* 0x04 */
    __IO uint32_t CPICNT;   /* 0x08 */
    __IO uint32_t EXCCNT;   /* 0x0C */
    __IO uint32_t SLEEPCNT; /* 0x10 */
    __IO uint32_t LSUCNT;   /* 0x14 */
    __IO uint32_t FOLDCNT;  /* 0x18 */
    __IO uint32_t PCSR;     /* 0x1C */
} DWT_Type;

#define SCB_BASE        (0xE000ED00UL)
#define NVIC_BASE       (0xE000E100UL)
#define COREDEBUG_BASE  (0xE000EDF0UL)
#define DWT_BASE        (0xE0001000UL)

#define SCB             ((SCB_Type *)SCB_BASE)
#define NVIC            ((NVIC_Type *)NVIC_BASE)
#define CoreDebug       ((CoreDebug_Type *)COREDEBUG_BASE)
#define DWT             ((DWT_Type *)DWT_BASE)

#define SCB_AIRCR_VECTKEY_POS     16U
#define SCB_AIRCR_VECTKEY_MASK    (0x05FAUL << SCB_AIRCR_VECTKEY_POS)
#define SCB_AIRCR_PRIGROUP_POS    8U
#define SCB_AIRCR_PRIGROUP_4_0    (3UL << SCB_AIRCR_PRIGROUP_POS)
#define SCB_AIRCR_SYSRESETREQ     (1UL << 2)

#define COREDEBUG_DEMCR_TRCENA    (1UL << 24)
#define DWT_CTRL_CYCCNTENA        (1UL << 0)

/* =========================================================================
 * STM32F407VG Peripherals (RCC, GPIOA, GPIOD, USART2, IWDG)
 * ========================================================================= */

typedef struct {
    __IO uint32_t CR;         /* 0x00 */
    __IO uint32_t PLLCFGR;    /* 0x04 */
    __IO uint32_t CFGR;       /* 0x08 */
    __IO uint32_t CIR;        /* 0x0C */
    __IO uint32_t AHB1RSTR;   /* 0x10 */
    __IO uint32_t AHB2RSTR;   /* 0x14 */
    __IO uint32_t AHB3RSTR;   /* 0x18 */
    uint32_t      RESERVED0;  /* 0x1C */
    __IO uint32_t APB1RSTR;   /* 0x20 */
    __IO uint32_t APB2RSTR;   /* 0x24 */
    uint32_t      RESERVED1[2];
    __IO uint32_t AHB1ENR;    /* 0x30 */
    __IO uint32_t AHB2ENR;    /* 0x34 */
    __IO uint32_t AHB3ENR;    /* 0x38 */
    uint32_t      RESERVED2;  /* 0x3C */
    __IO uint32_t APB1ENR;    /* 0x40 */
    __IO uint32_t APB2ENR;    /* 0x44 */
} RCC_TypeDef;

typedef struct {
    __IO uint32_t MODER;      /* 0x00 */
    __IO uint32_t OTYPER;     /* 0x04 */
    __IO uint32_t OSPEEDR;    /* 0x08 */
    __IO uint32_t PUPDR;      /* 0x0C */
    __IO uint32_t IDR;        /* 0x10 */
    __IO uint32_t ODR;        /* 0x14 */
    __IO uint32_t BSRR;       /* 0x18 */
    __IO uint32_t LCKR;       /* 0x1C */
    __IO uint32_t AFR[2];     /* 0x20, 0x24 */
} GPIO_TypeDef;

typedef struct {
    __IO uint32_t SR;         /* 0x00 */
    __IO uint32_t DR;         /* 0x04 */
    __IO uint32_t BRR;        /* 0x08 */
    __IO uint32_t CR1;        /* 0x0C */
    __IO uint32_t CR2;        /* 0x10 */
    __IO uint32_t CR3;        /* 0x14 */
    __IO uint32_t GTPR;       /* 0x18 */
} USART_TypeDef;

typedef struct {
    __IO uint32_t KR;         /* 0x00 */
    __IO uint32_t PR;         /* 0x04 */
    __IO uint32_t RLR;        /* 0x08 */
    __IO uint32_t SR;         /* 0x0C */
} IWDG_TypeDef;

#define RCC_BASE        (0x40023800UL)
#define GPIOA_BASE      (0x40020000UL)
#define GPIOD_BASE      (0x40020C00UL)
#define USART2_BASE     (0x40004400UL)
#define IWDG_BASE       (0x40003000UL)

#define RCC             ((RCC_TypeDef *)RCC_BASE)
#define GPIOA           ((GPIO_TypeDef *)GPIOA_BASE)
#define GPIOD           ((GPIO_TypeDef *)GPIOD_BASE)
#define USART2          ((USART_TypeDef *)USART2_BASE)
#define IWDG            ((IWDG_TypeDef *)IWDG_BASE)

/* RCC enable bits */
#define RCC_AHB1ENR_GPIOAEN     (1UL << 0)
#define RCC_AHB1ENR_GPIODEN     (1UL << 3)
#define RCC_APB1ENR_USART2EN    (1UL << 17)

/* USART bits */
#define USART_SR_ORE            (1UL << 3)
#define USART_SR_RXNE           (1UL << 5)
#define USART_SR_TC             (1UL << 6)
#define USART_SR_TXE            (1UL << 7)

#define USART_CR1_RE            (1UL << 2)
#define USART_CR1_TE            (1UL << 3)
#define USART_CR1_RXNEIE        (1UL << 5)
#define USART_CR1_UE            (1UL << 13)

/* IWDG keys & prescalers */
#define IWDG_KEY_RELOAD         (0x0000AAAAUL)
#define IWDG_KEY_ENABLE         (0x0000CCCCUL)
#define IWDG_KEY_WRITE_ACCESS   (0x00005555UL)
#define IWDG_PR_DIV32           (0x00000003UL) /* 32 kHz / 32 = 1 kHz (1 ms/tick) */

/* IRQ Numbers */
#define USART2_IRQn             38U

/* Inline NVIC helpers */
static inline void nvic_set_priority(uint32_t irqn, uint8_t priority_4bit)
{
    NVIC->IP[irqn] = (uint8_t)((priority_4bit & 0x0FU) << 4U);
}

static inline void nvic_enable_irq(uint32_t irqn)
{
    NVIC->ISER[irqn >> 5U] = (1UL << (irqn & 0x1FU));
}

static inline void nvic_disable_irq(uint32_t irqn)
{
    NVIC->ICER[irqn >> 5U] = (1UL << (irqn & 0x1FU));
}

#endif /* STM32F4_REGS_H */
