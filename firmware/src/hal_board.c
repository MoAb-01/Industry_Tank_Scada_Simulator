#include "hal_board.h"
#include "stm32f4_regs.h"

#define UART_RX_RING_SIZE  1024U
#define UART_RX_RING_MASK  (UART_RX_RING_SIZE - 1U)

static volatile uint8_t  s_rx_ring[UART_RX_RING_SIZE];
static volatile uint16_t s_rx_head = 0U;
static volatile uint16_t s_rx_tail = 0U;
static volatile uint32_t s_rx_overflows = 0U;
static volatile hal_uart_rx_notify_fn s_rx_notify_fn = (hal_uart_rx_notify_fn)0;

static inline void gpio_write_pin(uint32_t pin, bool high)
{
    if (high) {
        GPIOD->BSRR = (1UL << pin);
    } else {
        GPIOD->BSRR = (1UL << (pin + 16U));
    }
}

void hal_gpio_set_pump(bool on)
{
    gpio_write_pin(HAL_PIN_PUMP_RELAY, on);
}

void hal_gpio_set_valve(bool open)
{
    gpio_write_pin(HAL_PIN_VALVE_SOLENOID, open);
}

void hal_gpio_set_fault_led(bool on)
{
    gpio_write_pin(HAL_PIN_FAULT_LED, on);
}

void hal_gpio_set_heartbeat_led(bool on)
{
    gpio_write_pin(HAL_PIN_HEARTBEAT_LED, on);
}

void hal_gpio_force_safe_state(bool fault_led_on)
{
    /* Atomically clear PD12 (Pump) & PD13 (Valve), and set/clear PD14 (Fault LED) */
    uint32_t bsrr = (1UL << (HAL_PIN_PUMP_RELAY + 16U)) |
                    (1UL << (HAL_PIN_VALVE_SOLENOID + 16U));
    if (fault_led_on) {
        bsrr |= (1UL << HAL_PIN_FAULT_LED);
    } else {
        bsrr |= (1UL << (HAL_PIN_FAULT_LED + 16U));
    }
    GPIOD->BSRR = bsrr;
}

void hal_dwt_init(void)
{
    CoreDebug->DEMCR |= COREDEBUG_DEMCR_TRCENA;
    DWT->CYCCNT = 0UL;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA;
}

uint32_t hal_dwt_get_cycles(void)
{
    return DWT->CYCCNT;
}

void hal_iwdg_init(void)
{
    /* 32 kHz LSI / 32 = 1 kHz (1 ms/tick); reload = 1000 => 1.0 s timeout */
    IWDG->KR = IWDG_KEY_WRITE_ACCESS;
    IWDG->PR = IWDG_PR_DIV32;
    IWDG->RLR = 1000UL;
    IWDG->KR = IWDG_KEY_RELOAD;
    IWDG->KR = IWDG_KEY_ENABLE;
}

void hal_iwdg_kick(void)
{
    IWDG->KR = IWDG_KEY_RELOAD;
}

void hal_board_init(void)
{
    /* 1. Enable peripheral clocks: GPIOA, GPIOD, USART2 */
    RCC->AHB1ENR |= RCC_AHB1ENR_GPIOAEN | RCC_AHB1ENR_GPIODEN;
    RCC->APB1ENR |= RCC_APB1ENR_USART2EN;

    /* 2. Configure PD12..PD15 as push-pull outputs, initially safe (LOW) */
    GPIOD->MODER = (GPIOD->MODER & ~0xFF000000UL) | 0x55000000UL;
    GPIOD->OTYPER &= ~(0xFUL << 12U);
    GPIOD->OSPEEDR |= 0xAA000000UL;
    hal_gpio_force_safe_state(false);
    hal_gpio_set_heartbeat_led(false);

    /* 3. Configure PA2 (USART2_TX) and PA3 (USART2_RX) as AF7 */
    GPIOA->MODER = (GPIOA->MODER & ~(0xFUL << 4U)) | (0xAUL << 4U);
    GPIOA->AFR[0] = (GPIOA->AFR[0] & ~(0xFFUL << 8U)) | (0x77UL << 8U);

    /* 4. Configure USART2: 115200 8N1 (assuming 36 MHz APB1), RXNE interrupt enabled */
    USART2->CR1 = 0UL;
    USART2->CR2 = 0UL;
    USART2->CR3 = 0UL;
    USART2->BRR = 0x0138UL; /* 36,000,000 / 115,200 = 312.5 */
    USART2->CR1 = USART_CR1_UE | USART_CR1_TE | USART_CR1_RE | USART_CR1_RXNEIE;

    /* 5. Configure USART2 NVIC IRQ 38 at priority 6 (>= FreeRTOS MAX_SYSCALL = 5) */
    nvic_set_priority(USART2_IRQn, 6U);
    nvic_enable_irq(USART2_IRQn);

    /* 6. Enable Cortex-M4 DWT Cycle Counter */
    hal_dwt_init();
}

void hal_uart2_set_rx_notify(hal_uart_rx_notify_fn fn)
{
    s_rx_notify_fn = fn;
}

bool hal_uart2_read_byte(uint8_t *out_byte)
{
    uint16_t tail = s_rx_tail;
    if (tail == s_rx_head) {
        return false;
    }
    *out_byte = s_rx_ring[tail];
    s_rx_tail = (uint16_t)((tail + 1U) & UART_RX_RING_MASK);
    return true;
}

void hal_uart2_write(const uint8_t *data, size_t len)
{
    for (size_t i = 0U; i < len; ++i) {
        while ((USART2->SR & USART_SR_TXE) == 0UL) {
            /* Wait for TX data register empty */
        }
        USART2->DR = (uint32_t)data[i];
    }
}

void hal_uart2_flush(void)
{
    while ((USART2->SR & USART_SR_TC) == 0UL) {
        /* Wait for final stop bit to shift out */
    }
}

uint32_t hal_uart2_rx_overflow_count(void)
{
    return s_rx_overflows;
}

void hal_cpu_sleep_wfi(void)
{
    __asm volatile ("dsb" ::: "memory");
    __asm volatile ("wfi");
}

void hal_system_reset(void)
{
    __asm volatile ("dsb" ::: "memory");
    SCB->AIRCR = SCB_AIRCR_VECTKEY_MASK | SCB_AIRCR_PRIGROUP_4_0 | SCB_AIRCR_SYSRESETREQ;
    __asm volatile ("dsb" ::: "memory");
    for (;;) {
        __asm volatile ("nop");
    }
}

__attribute__((used))
void USART2_IRQHandler(void)
{
    bool received_any = false;
    uint32_t sr = USART2->SR;

    while ((sr & (USART_SR_RXNE | USART_SR_ORE)) != 0UL) {
        uint8_t ch = (uint8_t)(USART2->DR & 0xFFUL);
        uint16_t next_head = (uint16_t)((s_rx_head + 1U) & UART_RX_RING_MASK);
        if (next_head != s_rx_tail) {
            s_rx_ring[s_rx_head] = ch;
            s_rx_head = next_head;
        } else {
            s_rx_overflows++;
        }
        received_any = true;
        sr = USART2->SR;
    }

    if (received_any && s_rx_notify_fn != (hal_uart_rx_notify_fn)0) {
        s_rx_notify_fn();
    }
}
