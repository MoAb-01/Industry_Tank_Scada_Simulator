#ifndef HAL_BOARD_H
#define HAL_BOARD_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* GPIOD pin mapping (docs/INTERFACE_CONTRACT.md Section 2) */
#define HAL_PIN_PUMP_RELAY      12U  /* PD12 */
#define HAL_PIN_VALVE_SOLENOID  13U  /* PD13 */
#define HAL_PIN_FAULT_LED       14U  /* PD14 */
#define HAL_PIN_HEARTBEAT_LED   15U  /* PD15 */

typedef void (*hal_uart_rx_notify_fn)(void);

void     hal_board_init(void);

/* GPIO outputs */
void     hal_gpio_set_pump(bool on);
void     hal_gpio_set_valve(bool open);
void     hal_gpio_set_fault_led(bool on);
void     hal_gpio_set_heartbeat_led(bool on);
void     hal_gpio_force_safe_state(bool fault_led_on);

/* USART2 interrupt-driven RX ring buffer + blocking TX */
void     hal_uart2_set_rx_notify(hal_uart_rx_notify_fn fn);
bool     hal_uart2_read_byte(uint8_t *out_byte);
void     hal_uart2_write(const uint8_t *data, size_t len);
void     hal_uart2_flush(void);
uint32_t hal_uart2_rx_overflow_count(void);

/* Cortex-M4 DWT cycle counter */
void     hal_dwt_init(void);
uint32_t hal_dwt_get_cycles(void);

/* Hardware Independent Watchdog (IWDG) */
void     hal_iwdg_init(void);
void     hal_iwdg_kick(void);

/* Cortex-M4 low-power idle & software reset */
void     hal_cpu_sleep_wfi(void);
void     hal_system_reset(void);

#endif /* HAL_BOARD_H */
