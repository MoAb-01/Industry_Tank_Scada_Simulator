#ifndef TANK_FSM_H
#define TANK_FSM_H

#include <stdbool.h>
#include <stdint.h>

#include "protocol.h"
#include "sensor_filter.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Default Process Thresholds (docs/INTERFACE_CONTRACT.md Section 1) */
#define TANK_DEFAULT_SETPOINT_PCT    60.0f
#define TANK_DEFAULT_LL_PCT          10.0f
#define TANK_DEFAULT_L_PCT           30.0f
#define TANK_DEFAULT_H_PCT           80.0f
#define TANK_DEFAULT_HH_PCT          92.0f

/* Industrial Interlock Constants (docs/INTERFACE_CONTRACT.md Section 3) */
#define TANK_DRY_RUN_TIMEOUT_MS      8000U
#define TANK_DRY_RUN_MIN_RATE_LPS    0.05f
#define TANK_DRY_RUN_WINDOW_SAMPLES  80U    /* 8.0 s sliding OLS window @ 10 Hz */
#define TANK_ANTI_CHATTER_MIN_ON_MS  15000U
#define TANK_ANTI_CHATTER_MIN_OFF_MS 20000U
#define TANK_LEAK_TIMEOUT_MS         5000U
#define TANK_LEAK_MAX_RATE_LPS       (-0.10f)
#define TANK_LEAK_WINDOW_SAMPLES     50U    /* 5.0 s sliding OLS window @ 10 Hz */
#define TANK_LEAK_MIN_T_STAT         7.0f   /* Student-t significance rejecting 0.15% noise */
#define TANK_COMMS_TIMEOUT_MS        2000U

#define TANK_CONTROL_NOMINAL_DT_MS   100U   /* Nominal 10 Hz uniform OLS grid step */

typedef struct {
    fsm_state_t    state;
    control_mode_t mode;

    /* Actuator outputs */
    bool           pump_cmd;
    bool           valve_cmd;

    /* Configurable thresholds & setpoint */
    float          setpoint_pct;
    float          level_ll_pct;
    float          level_l_pct;
    float          level_h_pct;
    float          level_hh_pct;

    /* Fault tracking */
    uint32_t       active_faults;
    uint32_t       latched_faults;
    bool           estop_asserted;

    /* Sliding OLS linear regression window for Dry-Run protection (8.0 s, SoA layout) */
    uint32_t       dry_run_elapsed_ms;
    uint32_t       dry_run_last_ts_ms;
    float          dry_run_levels[TANK_DRY_RUN_WINDOW_SAMPLES];
    uint32_t       dry_run_ts[TANK_DRY_RUN_WINDOW_SAMPLES];
    uint8_t        dry_run_head;
    uint8_t        dry_run_count;
    uint8_t        dry_run_uniform_run;

    /* Sliding OLS linear regression window for Silent Leak detection (5.0 s, SoA layout) */
    uint32_t       leak_elapsed_ms;
    uint32_t       leak_last_ts_ms;
    float          leak_levels[TANK_LEAK_WINDOW_SAMPLES];
    uint32_t       leak_ts[TANK_LEAK_WINDOW_SAMPLES];
    uint8_t        leak_head;
    uint8_t        leak_count;
    uint8_t        leak_uniform_run;

    /* Anti-chatter tracking */
    uint32_t       pump_last_on_ms;
    uint32_t       pump_last_off_ms;
    bool           pump_has_stopped_once;

    /* Actuator lifetime statistics (zero 64-bit division: sec + ms remainder) */
    uint32_t       pump_cycles;
    uint32_t       pump_runtime_s;
    uint16_t       pump_runtime_ms_rem;
    uint32_t       valve_cycles;
    uint32_t       valve_runtime_s;
    uint16_t       valve_runtime_ms_rem;

    /* Cached latest sensor ready & level for immediate command interlock checks */
    bool           sensor_ready;
    float          last_filtered_level_pct;
} tank_fsm_t;

void tank_fsm_init(tank_fsm_t *fsm);

/* Advance FSM by one control step. Returns true if state, faults, or actuators changed. */
bool tank_fsm_step(tank_fsm_t *fsm,
                   uint32_t now_ms,
                   uint32_t dt_ms,
                   const sensor_filter_output_t *sensor,
                   bool comms_timeout,
                   bool watchdog_timeout);

/* Process an operator/SCADA command. Sets *state_changed if actuators/state/faults changed. */
cmd_ack_status_t tank_fsm_handle_cmd(tank_fsm_t *fsm,
                                     const proto_cmd_t *cmd,
                                     uint32_t now_ms,
                                     bool *state_changed,
                                     bool *reset_bench_stats);

/* Anti-chatter helpers */
uint32_t tank_fsm_pump_min_on_rem_ms(const tank_fsm_t *fsm, uint32_t now_ms);
uint32_t tank_fsm_pump_min_off_rem_ms(const tank_fsm_t *fsm, uint32_t now_ms);
uint16_t tank_fsm_anti_chatter_rem_s(const tank_fsm_t *fsm, uint32_t now_ms, bool *active_out);

/* Lifetime stats helpers */
uint32_t tank_fsm_pump_runtime_s(const tank_fsm_t *fsm);
uint32_t tank_fsm_valve_runtime_s(const tank_fsm_t *fsm);

#ifdef __cplusplus
}
#endif

#endif /* TANK_FSM_H */
