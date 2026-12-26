#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "stm32f4_regs.h"

#ifndef FW_VERSION_MAJOR
#define FW_VERSION_MAJOR 1U
#endif
#ifndef FW_VERSION_MINOR
#define FW_VERSION_MINOR 0U
#endif
#ifndef FW_VERSION_PATCH
#define FW_VERSION_PATCH 0U
#endif

#ifdef FW_BAD_ROLLBACK_TEST
/* =========================================================================
 * Intentional Unconfirmed Bad-Image Test Binary (linked @ 0x08020000)
 * Passes Cortex-M4 vector table, CRC-32, and SHA-256 checks, but NEVER
 * calls ota_manager_confirm_boot() and lets hardware IWDG (~50 ms) reset
 * the MCU so the Sector 0 bootloader proves automatic 3-attempt rollback.
 * ========================================================================= */
static void bad_halt_for_iwdg(void)
{
    __asm volatile ("cpsid i");
    for (;;) {
        __asm volatile ("wfi");
    }
}

__attribute__((used)) void HardFault_Handler(void)    { bad_halt_for_iwdg(); }
__attribute__((used)) void MemManage_Handler(void)    { bad_halt_for_iwdg(); }
__attribute__((used)) void BusFault_Handler(void)     { bad_halt_for_iwdg(); }
__attribute__((used)) void UsageFault_Handler(void)   { bad_halt_for_iwdg(); }
__attribute__((used)) void vPortSVCHandler(void)      { bad_halt_for_iwdg(); }
__attribute__((used)) void xPortPendSVHandler(void)   { bad_halt_for_iwdg(); }
__attribute__((used)) void xPortSysTickHandler(void)  { bad_halt_for_iwdg(); }

int main(void)
{
    /* Force safe actuator outputs (PD12=Pump LOW, PD13=Valve LOW, PD14=Fault LED HIGH) */
    RCC->AHB1ENR |= RCC_AHB1ENR_GPIODEN;
    GPIOD->MODER = (GPIOD->MODER & ~0xFF000000UL) | 0x55000000UL;
    GPIOD->BSRR = (1UL << (12U + 16U)) | (1UL << (13U + 16U)) |
                  (1UL << 14U) | (1UL << (15U + 16U));

    /* Arm hardware IWDG with ~50 ms timeout (32 kHz / 32 = 1 kHz, RLR = 50) and refuse kick */
    IWDG->KR  = IWDG_KEY_WRITE_ACCESS;
    IWDG->PR  = IWDG_PR_DIV32;
    IWDG->RLR = 50UL;
    IWDG->KR  = IWDG_KEY_RELOAD;
    IWDG->KR  = IWDG_KEY_ENABLE;

    for (;;) {
        __asm volatile ("nop");
    }
    return 0;
}

#else /* Normal STM32F407VG FreeRTOS Industrial Tank Controller Application */

#include "FreeRTOS.h"
#include "queue.h"
#include "semphr.h"
#include "task.h"

#include "hal_board.h"
#include "ota_manager.h"
#include "protocol.h"
#include "sensor_filter.h"
#include "tank_fsm.h"

/* =========================================================================
 * Task Priorities, Periods, and Stack Sizes (words)
 * ========================================================================= */
#define PRIO_SAFETY_WATCHDOG    4U
#define PRIO_CONTROL_LOOP       3U
#define PRIO_SENSOR_FILTER      2U
#define PRIO_COMMS              1U

#define STACK_SAFETY_WORDS      256U
#define STACK_CONTROL_WORDS     256U
#define STACK_FILTER_WORDS      256U
#define STACK_COMMS_WORDS       576U

#define PERIOD_SAFETY_MS        50U    /* 20 Hz */
#define PERIOD_CONTROL_MS       100U   /* 10 Hz */
#define PERIOD_FILTER_MS        20U    /* 50 Hz */
#define PERIOD_TELEMETRY_MS     100U   /* 10 Hz */

#define WATCHDOG_SUPERVISION_MS 500U   /* Task heartbeat supervision window */
#define CONTROL_NOMINAL_CYCLES  (configCPU_CLOCK_HZ / 10UL) /* 7,200,000 cycles @ 72 MHz */
#define CYCLES_PER_US           (configCPU_CLOCK_HZ / 1000000UL) /* 72 cycles/us */

/* =========================================================================
 * Inter-Task Shared State
 * ========================================================================= */
typedef struct {
    proto_sensor_update_t sample;
    uint32_t              rx_uptime_ms;
} sensor_queue_msg_t;

typedef struct {
    uint32_t wcet_cycles;
    uint32_t last_cycles;
    uint32_t max_jitter_us;
    uint32_t loop_count;
} control_bench_t;

static TaskHandle_t g_safety_task_handle  = NULL;
static TaskHandle_t g_control_task_handle = NULL;
static TaskHandle_t g_filter_task_handle  = NULL;
static TaskHandle_t g_comms_task_handle   = NULL;

static QueueHandle_t     g_sensor_queue = NULL;
static SemaphoreHandle_t g_fsm_mutex    = NULL;

static sensor_filter_t        g_sensor_filter;
static sensor_filter_output_t g_sensor_out;
static tank_fsm_t             g_fsm;
static control_bench_t        g_bench;
static proto_rx_parser_t      g_rx_parser;
static proto_frame_t          g_rx_frame;

/* Volatile atomic flags / heartbeats */
static volatile uint32_t g_hb_control          = 0U;
static volatile uint32_t g_hb_filter           = 0U;
static volatile uint32_t g_hb_comms            = 0U;
static volatile uint32_t g_last_sensor_rx_ms   = 0U;
static volatile bool     g_first_sensor_rx     = false;
static volatile bool     g_pump_cmd_shadow     = false;
static volatile bool     g_iwdg_ok             = true;
static volatile bool     g_watchdog_fault      = false;
static volatile bool     g_telem_immediate_req = false;
static volatile bool     g_clear_spike_req     = false;
static volatile bool     g_self_test_passed    = false;

/* =========================================================================
 * Safety Hooks & Fault Handlers
 * ========================================================================= */
__attribute__((used))
void firmware_assert_failed(void)
{
    __asm volatile ("cpsid i");
    hal_gpio_force_safe_state(true);
    for (;;) {
        /* Wait for hardware IWDG reset */
    }
}

__attribute__((used))
void vApplicationIdleHook(void)
{
    /* Enter Cortex-M4 sleep mode until next SysTick or USART2 interrupt */
    hal_cpu_sleep_wfi();
}

__attribute__((used))
void vApplicationStackOverflowHook(TaskHandle_t xTask, char *pcTaskName)
{
    (void)xTask;
    (void)pcTaskName;
    firmware_assert_failed();
}

__attribute__((used))
void vApplicationMallocFailedHook(void)
{
    firmware_assert_failed();
}

__attribute__((used)) void HardFault_Handler(void)  { firmware_assert_failed(); }
__attribute__((used)) void MemManage_Handler(void)  { firmware_assert_failed(); }
__attribute__((used)) void BusFault_Handler(void)   { firmware_assert_failed(); }
__attribute__((used)) void UsageFault_Handler(void) { firmware_assert_failed(); }

/* =========================================================================
 * Helper Utilities
 * ========================================================================= */
static void uart_rx_isr_notify(void)
{
    if (g_comms_task_handle != NULL) {
        BaseType_t xHigherPriorityTaskWoken = pdFALSE;
        vTaskNotifyGiveFromISR(g_comms_task_handle, &xHigherPriorityTaskWoken);
        portYIELD_FROM_ISR(xHigherPriorityTaskWoken);
    }
}

static void request_immediate_telemetry(void)
{
    g_telem_immediate_req = true;
    if (g_comms_task_handle != NULL) {
        xTaskNotifyGive(g_comms_task_handle);
    }
}

static bool is_comms_timed_out(uint32_t now_ms)
{
    bool first_rx;
    uint32_t last_rx;

    taskENTER_CRITICAL();
    first_rx = g_first_sensor_rx;
    last_rx = g_last_sensor_rx_ms;
    taskEXIT_CRITICAL();

    if (!first_rx) {
        return false;
    }
    return ((now_ms - last_rx) > TANK_COMMS_TIMEOUT_MS);
}

static void drive_actuators_from_fsm(const tank_fsm_t *fsm)
{
    bool pump = fsm->pump_cmd;
    bool valve = fsm->valve_cmd;
    bool fault = ((fsm->latched_faults & ERR_LATCHING_MASK) != 0U) ||
                 (fsm->state == FSM_FAULT_LATCHED);

    g_pump_cmd_shadow = pump;
    hal_gpio_set_pump(pump);
    hal_gpio_set_valve(valve);
    hal_gpio_set_fault_led(fault);
}

static void snapshot_sensor_output(sensor_filter_output_t *dst)
{
    taskENTER_CRITICAL();
    *dst = g_sensor_out;
    taskEXIT_CRITICAL();
}

/* =========================================================================
 * Task 1: vSafetyWatchdogTask (Priority 4, 20 Hz / 50 ms)
 * ========================================================================= */
static void vSafetyWatchdogTask(void *pvParameters)
{
    (void)pvParameters;

    /* Enable hardware IWDG once scheduler is active */
    hal_iwdg_init();

    TickType_t last_wake = xTaskGetTickCount();
    uint32_t last_hb_check_ms = (uint32_t)last_wake;
    uint32_t prev_hb_control = g_hb_control;
    uint32_t prev_hb_filter  = g_hb_filter;
    uint32_t prev_hb_comms   = g_hb_comms;
    bool hb_led_state = false;

    for (;;) {
        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(PERIOD_SAFETY_MS));
        uint32_t now_ms = (uint32_t)xTaskGetTickCount();

        /* Toggle PD15 Heartbeat LED */
        hb_led_state = !hb_led_state;
        hal_gpio_set_heartbeat_led(hb_led_state);

        /* 1. Supervise all lower-priority task heartbeats every 500 ms */
        if ((now_ms - last_hb_check_ms) >= WATCHDOG_SUPERVISION_MS) {
            uint32_t cur_control = g_hb_control;
            uint32_t cur_filter  = g_hb_filter;
            uint32_t cur_comms   = g_hb_comms;

            bool all_alive = (cur_control != prev_hb_control) &&
                             (cur_filter  != prev_hb_filter)  &&
                             (cur_comms   != prev_hb_comms);

            prev_hb_control = cur_control;
            prev_hb_filter  = cur_filter;
            prev_hb_comms   = cur_comms;
            last_hb_check_ms = now_ms;

            if (!all_alive) {
                g_watchdog_fault = true;
                g_iwdg_ok = false;
            }
        }

        /* 1b. Self-test gate for OTA boot confirmation: all 4 tasks alive & healthy */
        if (!g_self_test_passed && !g_watchdog_fault &&
            g_hb_control > 0U && g_hb_filter > 0U && g_hb_comms > 0U) {
            g_self_test_passed = true;
        }

        /* 2. Fast 20 Hz hard-limit & comms timeout supervision */
        bool comms_to = is_comms_timed_out(now_ms);
        bool wdg_fault = g_watchdog_fault;

        sensor_filter_output_t sensor_snap;
        snapshot_sensor_output(&sensor_snap);

        bool mutex_ok = (xSemaphoreTake(g_fsm_mutex, pdMS_TO_TICKS(10)) == pdTRUE);
        if (mutex_ok) {
            bool hh_tripped = sensor_snap.ready &&
                              (sensor_snap.filtered_level_pct >= g_fsm.level_hh_pct);
            bool hard_sensor = ((sensor_snap.active_faults &
                                 (ERR_SENSOR_OUT_OF_RANGE | ERR_SENSOR_SLEW_RATE | ERR_SENSOR_FROZEN)) != 0U);

            if (comms_to || wdg_fault || hh_tripped || hard_sensor) {
                bool changed = tank_fsm_step(&g_fsm, now_ms, 0U, &sensor_snap, comms_to, wdg_fault);
                drive_actuators_from_fsm(&g_fsm);
                if (changed) {
                    request_immediate_telemetry();
                }
            } else {
                drive_actuators_from_fsm(&g_fsm);
            }
            xSemaphoreGive(g_fsm_mutex);
        } else {
            /* Mutex deadlock: force hardware safe state immediately & refuse IWDG kick */
            hal_gpio_force_safe_state(true);
            g_pump_cmd_shadow = false;
            g_watchdog_fault = true;
            g_iwdg_ok = false;
        }

        /* 3. Kick hardware IWDG ONLY when all tasks are healthy */
        if (g_iwdg_ok && !g_watchdog_fault) {
            hal_iwdg_kick();
        }
    }
}

/* =========================================================================
 * Task 2: vControlLoopTask (Priority 3, 10 Hz / 100 ms)
 * ========================================================================= */
static void vControlLoopTask(void *pvParameters)
{
    (void)pvParameters;

    TickType_t last_wake = xTaskGetTickCount();
    uint32_t prev_step_ms = (uint32_t)last_wake;
    uint32_t prev_start_cyc = 0U;
    bool has_prev_cyc = false;

    for (;;) {
        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(PERIOD_CONTROL_MS));

        uint32_t cyc_start = hal_dwt_get_cycles();
        uint32_t now_ms = (uint32_t)xTaskGetTickCount();
        uint32_t dt_ms = now_ms - prev_step_ms;
        prev_step_ms = now_ms;

        /* Measure exact period jitter via Cortex-M4 DWT->CYCCNT */
        if (has_prev_cyc) {
            uint32_t dt_cyc = cyc_start - prev_start_cyc;
            int32_t err_cyc = (int32_t)(dt_cyc - CONTROL_NOMINAL_CYCLES);
            uint32_t abs_err = (err_cyc < 0) ? (uint32_t)(-err_cyc) : (uint32_t)err_cyc;
            uint32_t jitter_us = abs_err / CYCLES_PER_US;
            taskENTER_CRITICAL();
            if (jitter_us > g_bench.max_jitter_us) {
                g_bench.max_jitter_us = jitter_us;
            }
            taskEXIT_CRITICAL();
        }
        prev_start_cyc = cyc_start;
        has_prev_cyc = true;

        sensor_filter_output_t sensor_snap;
        snapshot_sensor_output(&sensor_snap);

        bool comms_to = is_comms_timed_out(now_ms);
        bool wdg_fault = g_watchdog_fault;
        bool state_changed = false;

        if (xSemaphoreTake(g_fsm_mutex, portMAX_DELAY) == pdTRUE) {
            state_changed = tank_fsm_step(&g_fsm, now_ms, dt_ms, &sensor_snap, comms_to, wdg_fault);
            drive_actuators_from_fsm(&g_fsm);
            xSemaphoreGive(g_fsm_mutex);
        }

        uint32_t cyc_end = hal_dwt_get_cycles();
        uint32_t exec_cycles = cyc_end - cyc_start;

        taskENTER_CRITICAL();
        g_bench.last_cycles = exec_cycles;
        if (exec_cycles > g_bench.wcet_cycles) {
            g_bench.wcet_cycles = exec_cycles;
        }
        g_bench.loop_count++;
        taskEXIT_CRITICAL();

        g_hb_control++;

        if (state_changed) {
            request_immediate_telemetry();
        }
    }
}

/* =========================================================================
 * Task 3: vSensorFilterTask (Priority 2, 50 Hz / 20 ms)
 * ========================================================================= */
static void vSensorFilterTask(void *pvParameters)
{
    (void)pvParameters;

    sensor_filter_init(&g_sensor_filter);
    sensor_queue_msg_t msg;

    for (;;) {
        if (g_clear_spike_req) {
            g_clear_spike_req = false;
            sensor_filter_clear_spike_latch(&g_sensor_filter);
        }

        if (xQueueReceive(g_sensor_queue, &msg, pdMS_TO_TICKS(PERIOD_FILTER_MS)) == pdTRUE) {
            /* Drain queue so we stay synchronized with freshest plant sample */
            do {
                if (g_clear_spike_req) {
                    g_clear_spike_req = false;
                    sensor_filter_clear_spike_latch(&g_sensor_filter);
                }
                bool pump_on = g_pump_cmd_shadow;
                sensor_filter_update(&g_sensor_filter,
                                     msg.rx_uptime_ms,
                                     msg.sample.plant_time_ms,
                                     msg.sample.level_pct,
                                     msg.sample.inflow_lps,
                                     msg.sample.outflow_lps,
                                     msg.sample.pressure_kpa,
                                     pump_on);
            } while (xQueueReceive(g_sensor_queue, &msg, 0) == pdTRUE);

            sensor_filter_output_t out;
            sensor_filter_get_output(&g_sensor_filter, &out);
            taskENTER_CRITICAL();
            g_sensor_out = out;
            taskEXIT_CRITICAL();
        } else {
            /* Ensure frozen-sensor state resets promptly if pump turned OFF while idle */
            if (!g_pump_cmd_shadow && g_sensor_filter.pump_on_tracking) {
                sensor_filter_update(&g_sensor_filter,
                                     (uint32_t)xTaskGetTickCount(),
                                     g_sensor_filter.last_plant_time_ms,
                                     g_sensor_filter.raw_level_pct,
                                     g_sensor_filter.filtered_inflow_lps,
                                     g_sensor_filter.filtered_outflow_lps,
                                     g_sensor_filter.filtered_pressure_kpa,
                                     false);
                sensor_filter_output_t out;
                sensor_filter_get_output(&g_sensor_filter, &out);
                taskENTER_CRITICAL();
                g_sensor_out = out;
                taskEXIT_CRITICAL();
            }
        }

        g_hb_filter++;
    }
}

/* =========================================================================
 * Task 4: vCommsTask (Priority 1, Event-Driven UART RX + 10 Hz / On-Change TX)
 * ========================================================================= */
static void send_frame(uint8_t opcode, uint8_t *tx_seq, const void *payload, uint8_t payload_len)
{
    static uint8_t s_tx_buf[PROTO_MAX_ENCODED_FRAME];
    int n = proto_encode_frame(opcode, (*tx_seq)++, payload, payload_len, s_tx_buf, sizeof(s_tx_buf));
    if (n > 0) {
        hal_uart2_write(s_tx_buf, (size_t)n);
    }
}

static void send_telemetry_frame(const proto_rx_parser_t *parser, uint8_t *tx_seq)
{
    proto_telemetry_t telem;
    memset(&telem, 0, sizeof(telem));

    uint32_t now_ms = (uint32_t)xTaskGetTickCount();
    telem.mcu_uptime_ms = now_ms;

    sensor_filter_output_t sensor_snap;
    snapshot_sensor_output(&sensor_snap);

    telem.last_plant_time_ms = sensor_snap.last_plant_time_ms;
    telem.filtered_level_pct = sensor_snap.filtered_level_pct;
    telem.raw_level_pct      = sensor_snap.raw_level_pct;
    telem.dlevel_dt_lps      = sensor_snap.dlevel_dt_lps;
    telem.inflow_lps         = sensor_snap.inflow_lps;
    telem.outflow_lps        = sensor_snap.outflow_lps;
    telem.pressure_kpa       = sensor_snap.pressure_kpa;

    bool anti_chatter_active = false;
    if (xSemaphoreTake(g_fsm_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        telem.fsm_state          = (uint8_t)g_fsm.state;
        telem.pump_cmd           = g_fsm.pump_cmd ? 1U : 0U;
        telem.valve_cmd          = g_fsm.valve_cmd ? 1U : 0U;
        telem.control_mode       = (uint8_t)g_fsm.mode;
        telem.active_faults      = g_fsm.active_faults;
        telem.latched_faults     = g_fsm.latched_faults;
        telem.setpoint_pct       = g_fsm.setpoint_pct;
        telem.pump_cycles        = g_fsm.pump_cycles;
        telem.pump_runtime_s     = tank_fsm_pump_runtime_s(&g_fsm);
        telem.valve_cycles       = g_fsm.valve_cycles;
        telem.valve_runtime_s    = tank_fsm_valve_runtime_s(&g_fsm);
        telem.anti_chatter_rem_s = tank_fsm_anti_chatter_rem_s(&g_fsm, now_ms, &anti_chatter_active);
        xSemaphoreGive(g_fsm_mutex);
    }

    taskENTER_CRITICAL();
    telem.control_wcet_cycles   = g_bench.wcet_cycles;
    telem.control_last_cycles   = g_bench.last_cycles;
    telem.control_max_jitter_us = g_bench.max_jitter_us;
    telem.control_loop_count    = g_bench.loop_count;
    taskEXIT_CRITICAL();

    telem.rx_ok_frames  = parser->rx_ok_frames;
    telem.rx_crc_errors = parser->rx_crc_errors;

    telem.stack_hwm_safety  = (uint16_t)uxTaskGetStackHighWaterMark(g_safety_task_handle);
    telem.stack_hwm_control = (uint16_t)uxTaskGetStackHighWaterMark(g_control_task_handle);
    telem.stack_hwm_filter  = (uint16_t)uxTaskGetStackHighWaterMark(g_filter_task_handle);
    telem.stack_hwm_comms   = (uint16_t)uxTaskGetStackHighWaterMark(NULL);

    uint16_t flags = 0U;
    if (g_iwdg_ok) {
        flags |= TELEM_FLAG_IWDG_OK;
    }
    if (sensor_snap.spike_filtered_latch) {
        flags |= TELEM_FLAG_SPIKE_FILTERED_LATCH;
    }
    if (anti_chatter_active) {
        flags |= TELEM_FLAG_ANTI_CHATTER_ACTIVE;
    }
    telem.flags = flags;

    send_frame(OP_TELEMETRY, tx_seq, &telem, (uint8_t)sizeof(telem));
}

static void send_ota_ack(uint8_t req_opcode, ota_status_t status, uint8_t *tx_seq)
{
    ota_status_info_t info;
    ota_manager_get_status(&info);

    proto_ota_ack_t ack;
    ack.req_opcode     = req_opcode;
    ack.status         = (uint8_t)status;
    ack.ota_state      = info.ota_state;
    ack.reserved       = 0U;
    ack.next_offset    = info.next_offset;
    ack.active_crc32   = info.active_crc32;
    ack.ver_major      = info.ver_major;
    ack.ver_minor      = info.ver_minor;
    ack.ver_patch      = info.ver_patch;
    ack.boot_attempts  = info.boot_attempts;
    ack.rollback_count = info.rollback_count;
    ack.reserved2      = 0U;
    memcpy(ack.active_sha256_prefix, info.active_sha256_prefix, sizeof(ack.active_sha256_prefix));

    send_frame(OP_OTA_ACK, tx_seq, &ack, (uint8_t)sizeof(ack));
}

static void vCommsTask(void *pvParameters)
{
    (void)pvParameters;

    proto_rx_parser_init(&g_rx_parser);

    uint8_t tx_seq = 0U;
    uint32_t last_telem_ms = (uint32_t)xTaskGetTickCount();
    bool boot_confirmed = false;

    /* Arm USART2 RX -> Task Notification wakeups */
    hal_uart2_set_rx_notify(uart_rx_isr_notify);

    for (;;) {
        (void)ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(20));

        /* Confirm boot in Sector 1 metadata once all FreeRTOS tasks pass self-test */
        if (g_self_test_passed && !boot_confirmed) {
            if (ota_manager_confirm_boot()) {
                boot_confirmed = true;
            }
        }

        uint8_t rx_byte;
        while (hal_uart2_read_byte(&rx_byte)) {
            if (!proto_rx_parser_feed(&g_rx_parser, rx_byte, &g_rx_frame)) {
                continue;
            }

            uint32_t now_ms = (uint32_t)xTaskGetTickCount();

            switch ((proto_opcode_t)g_rx_frame.header.opcode) {
                case OP_SENSOR_UPDATE:
                    if (g_rx_frame.header.payload_len == sizeof(proto_sensor_update_t)) {
                        sensor_queue_msg_t msg;
                        memcpy(&msg.sample, g_rx_frame.payload, sizeof(proto_sensor_update_t));
                        msg.rx_uptime_ms = now_ms;

                        taskENTER_CRITICAL();
                        g_last_sensor_rx_ms = now_ms;
                        g_first_sensor_rx = true;
                        taskEXIT_CRITICAL();

                        if (xQueueSend(g_sensor_queue, &msg, 0) != pdTRUE) {
                            /* Drop oldest sample so sensor filter never lags behind plant */
                            sensor_queue_msg_t dropped;
                            (void)xQueueReceive(g_sensor_queue, &dropped, 0);
                            (void)xQueueSend(g_sensor_queue, &msg, 0);
                        }
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    break;

                case OP_CMD:
                    if (g_rx_frame.header.payload_len == sizeof(proto_cmd_t)) {
                        proto_cmd_t cmd;
                        memcpy(&cmd, g_rx_frame.payload, sizeof(proto_cmd_t));

                        bool state_changed = false;
                        bool reset_bench = false;
                        cmd_ack_status_t ack_status = ACK_INVALID_PARAM;
                        uint8_t cur_state = (uint8_t)FSM_INIT;

                        if (xSemaphoreTake(g_fsm_mutex, portMAX_DELAY) == pdTRUE) {
                            ack_status = tank_fsm_handle_cmd(&g_fsm, &cmd, now_ms,
                                                             &state_changed, &reset_bench);
                            cur_state = (uint8_t)g_fsm.state;
                            drive_actuators_from_fsm(&g_fsm);
                            xSemaphoreGive(g_fsm_mutex);
                        }

                        if (cmd.cmd_type == CMD_ACK_AND_RESET && ack_status == ACK_OK) {
                            g_clear_spike_req = true;
                        }
                        if (reset_bench) {
                            taskENTER_CRITICAL();
                            g_bench.wcet_cycles = 0U;
                            g_bench.max_jitter_us = 0U;
                            taskEXIT_CRITICAL();
                            g_clear_spike_req = true;
                        }

                        proto_cmd_ack_t ack;
                        ack.cmd_id    = cmd.cmd_id;
                        ack.cmd_type  = cmd.cmd_type;
                        ack.status    = (uint8_t)ack_status;
                        ack.fsm_state = cur_state;
                        ack.reserved  = 0U;
                        send_frame(OP_CMD_ACK, &tx_seq, &ack, (uint8_t)sizeof(ack));

                        if (state_changed) {
                            g_telem_immediate_req = true;
                        }
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    break;

                case OP_PING:
                    if (g_rx_frame.header.payload_len == sizeof(proto_ping_t)) {
                        proto_ping_t pong;
                        memcpy(&pong, g_rx_frame.payload, sizeof(proto_ping_t));
                        send_frame(OP_PONG, &tx_seq, &pong, (uint8_t)sizeof(pong));
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    break;

                case OP_OTA_BEGIN:
                    if (g_rx_frame.header.payload_len == sizeof(proto_ota_begin_t)) {
                        proto_ota_begin_t req;
                        memcpy(&req, g_rx_frame.payload, sizeof(req));
                        ota_status_t st = ota_manager_begin(req.total_size,
                                                            req.expected_crc32,
                                                            req.expected_sha256,
                                                            req.ver_major,
                                                            req.ver_minor,
                                                            req.ver_patch,
                                                            req.flags);
                        send_ota_ack(OP_OTA_BEGIN, st, &tx_seq);
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    g_hb_comms++;
                    break;

                case OP_OTA_CHUNK:
                    if (g_rx_frame.header.payload_len > sizeof(proto_ota_chunk_hdr_t)) {
                        proto_ota_chunk_hdr_t hdr;
                        memcpy(&hdr, g_rx_frame.payload, sizeof(hdr));
                        size_t expected_len = sizeof(proto_ota_chunk_hdr_t) + (size_t)hdr.chunk_len;
                        if (hdr.chunk_len >= 1U &&
                            hdr.chunk_len <= PROTO_OTA_CHUNK_MAX_DATA &&
                            (size_t)g_rx_frame.header.payload_len == expected_len) {
                            const uint8_t *chunk_data =
                                &g_rx_frame.payload[sizeof(proto_ota_chunk_hdr_t)];
                            ota_status_t st = ota_manager_write_chunk(hdr.offset,
                                                                      chunk_data,
                                                                      hdr.chunk_len);
                            send_ota_ack(OP_OTA_CHUNK, st, &tx_seq);
                        } else {
                            send_ota_ack(OP_OTA_CHUNK, OTA_ERR_BAD_OFFSET, &tx_seq);
                        }
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    g_hb_comms++;
                    break;

                case OP_OTA_FINALIZE:
                    if (g_rx_frame.header.payload_len == sizeof(proto_ota_finalize_t)) {
                        proto_ota_finalize_t req;
                        memcpy(&req, g_rx_frame.payload, sizeof(req));

                        /* Industrial safety gate: refuse reboot while pump or valve is active */
                        bool safe_to_reboot = false;
                        if (xSemaphoreTake(g_fsm_mutex, portMAX_DELAY) == pdTRUE) {
                            safe_to_reboot = (!g_fsm.pump_cmd && !g_fsm.valve_cmd);
                            xSemaphoreGive(g_fsm_mutex);
                        }

                        ota_status_t st = ota_manager_finalize(req.expected_crc32,
                                                               safe_to_reboot,
                                                               req.apply_now != 0U);
                        send_ota_ack(OP_OTA_FINALIZE, st, &tx_seq);

                        if (st == OTA_OK && ota_manager_is_reboot_pending()) {
                            /* Hold FSM mutex across TX flush so no actuator energizes pre-reset */
                            (void)xSemaphoreTake(g_fsm_mutex, pdMS_TO_TICKS(50));
                            hal_gpio_force_safe_state(false);
                            hal_uart2_flush();
                            vTaskDelay(pdMS_TO_TICKS(10));
                            ota_manager_execute_reboot();
                        }
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    g_hb_comms++;
                    break;

                case OP_OTA_QUERY:
                    if (g_rx_frame.header.payload_len == 0U) {
                        if (g_self_test_passed && !boot_confirmed) {
                            if (ota_manager_confirm_boot()) {
                                boot_confirmed = true;
                            }
                        }
                        send_ota_ack(OP_OTA_QUERY, OTA_OK, &tx_seq);
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    g_hb_comms++;
                    break;

                case OP_OTA_ABORT:
                    if (g_rx_frame.header.payload_len == 0U) {
                        ota_status_t st = ota_manager_abort();
                        send_ota_ack(OP_OTA_ABORT, st, &tx_seq);
                    } else {
                        g_rx_parser.rx_crc_errors++;
                    }
                    g_hb_comms++;
                    break;

                default:
                    /* Unknown opcode ignored cleanly */
                    break;
            }
        }

        uint32_t now_ms = (uint32_t)xTaskGetTickCount();
        if (g_telem_immediate_req || (now_ms - last_telem_ms) >= PERIOD_TELEMETRY_MS) {
            g_telem_immediate_req = false;
            last_telem_ms = now_ms;
            send_telemetry_frame(&g_rx_parser, &tx_seq);
        }

        g_hb_comms++;
    }
}

/* =========================================================================
 * Entry Point
 * ========================================================================= */
int main(void)
{
    hal_board_init();
    ota_manager_init((uint8_t)FW_VERSION_MAJOR,
                     (uint8_t)FW_VERSION_MINOR,
                     (uint8_t)FW_VERSION_PATCH);
    tank_fsm_init(&g_fsm);
    memset(&g_sensor_out, 0, sizeof(g_sensor_out));
    memset(&g_bench, 0, sizeof(g_bench));

    g_sensor_queue = xQueueCreate(8U, sizeof(sensor_queue_msg_t));
    g_fsm_mutex    = xSemaphoreCreateMutex();
    configASSERT(g_sensor_queue != NULL);
    configASSERT(g_fsm_mutex != NULL);

    BaseType_t ok = pdPASS;
    ok &= xTaskCreate(vSafetyWatchdogTask, "SafetyWDG", STACK_SAFETY_WORDS,
                      NULL, PRIO_SAFETY_WATCHDOG, &g_safety_task_handle);
    ok &= xTaskCreate(vControlLoopTask,    "Control",   STACK_CONTROL_WORDS,
                      NULL, PRIO_CONTROL_LOOP, &g_control_task_handle);
    ok &= xTaskCreate(vSensorFilterTask,   "Filter",    STACK_FILTER_WORDS,
                      NULL, PRIO_SENSOR_FILTER, &g_filter_task_handle);
    ok &= xTaskCreate(vCommsTask,          "Comms",     STACK_COMMS_WORDS,
                      NULL, PRIO_COMMS, &g_comms_task_handle);
    configASSERT(ok == pdPASS);

    vTaskStartScheduler();

    /* Should never return */
    firmware_assert_failed();
    return 0;
}

#endif /* FW_BAD_ROLLBACK_TEST */
