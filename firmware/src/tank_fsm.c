#include "tank_fsm.h"

#include <math.h>
#include <string.h>

static inline bool is_finite_f32(float x)
{
    uint32_t bits;
    memcpy(&bits, &x, sizeof(bits));
    return (bits & 0x7F800000UL) != 0x7F800000UL;
}

static inline void reset_dry_run_window(tank_fsm_t *fsm)
{
    fsm->dry_run_elapsed_ms = 0U;
    fsm->dry_run_head = 0U;
    fsm->dry_run_count = 0U;
    fsm->dry_run_uniform_run = 0U;
}

static inline void reset_leak_window(tank_fsm_t *fsm)
{
    fsm->leak_elapsed_ms = 0U;
    fsm->leak_head = 0U;
    fsm->leak_count = 0U;
    fsm->leak_uniform_run = 0U;
}

static inline void push_level_sample(float *levels, uint32_t *ts_buf, uint8_t cap,
                                     uint8_t *head, uint8_t *count,
                                     uint8_t *uniform_run, uint32_t *last_ts_ms,
                                     uint32_t ts_ms, float level_pct)
{
    uint8_t h = *head;
    levels[h] = level_pct;
    ts_buf[h] = ts_ms;

    if (*count == 0U) {
        *uniform_run = 1U;
    } else if ((ts_ms - *last_ts_ms) == TANK_CONTROL_NOMINAL_DT_MS) {
        if (*uniform_run < cap) {
            (*uniform_run)++;
        }
    } else {
        *uniform_run = 1U;
    }
    *last_ts_ms = ts_ms;

    h++;
    if (h == cap) {
        h = 0U;
    }
    *head = h;
    if (*count < cap) {
        (*count)++;
    }
}

/* Precomputed exact uniform-grid (dt = 0.1 s) OLS constants:
 *   S_uu = N * (N^2 - 1) / 12
 *   S_xx = dt^2 * S_uu = 0.01 * S_uu
 *   slope_lps = (10 L/%) * (sum_uz / (dt * S_uu)) = sum_uz * (100 / S_uu)
 *   se_lps^2  = (100 * SSE / (N - 2)) / S_xx      = SSE * (10000 / ((N - 2) * S_uu)) */
#define OLS_SUU_80          42660.0f
#define OLS_K_SLOPE_80      (100.0f / OLS_SUU_80)

#define OLS_SUU_50          10412.5f
#define OLS_INV_N_50        (1.0f / 50.0f)
#define OLS_INV_SUU_50      (1.0f / OLS_SUU_50)
#define OLS_K_SLOPE_50      (100.0f / OLS_SUU_50)
#define OLS_K_SE_SQ_50      (10000.0f / (48.0f * OLS_SUU_50))

/* Fast uniform-grid (dt = 100 ms) single-pass OLS over two contiguous linear slices
 * (zero modulo, zero wrap branches in inner loops -> pure post-increment VLDR + VFMA.F32). */
static bool compute_ols_uniform_100ms(const float *levels, uint8_t cap,
                                      uint8_t head, uint8_t count,
                                      float *slope_lps_out, float *t_stat_out)
{
    uint8_t oldest_idx = (head >= count) ? (uint8_t)(head - count) : (uint8_t)(head + cap - count);
    uint8_t tail_space = (uint8_t)(cap - oldest_idx);
    uint8_t len1 = (count <= tail_space) ? count : tail_space;
    uint8_t len2 = (uint8_t)(count - len1);
    const float *p1 = &levels[oldest_idx];
    const float *e1 = p1 + len1;
    const float *p2 = &levels[0];
    const float *e2 = p2 + len2;

    float y_ref = *p1;
    float u = -0.5f * (float)(count - 1U);

    if (t_stat_out == NULL) {
        /* Dry-run fast path: branch-free single pass, zero division */
        float sum_uz = 0.0f;
        while (p1 < e1) {
            sum_uz += u * (*p1++ - y_ref);
            u += 1.0f;
        }
        while (p2 < e2) {
            sum_uz += u * (*p2++ - y_ref);
            u += 1.0f;
        }

        float k_slope;
        if (count == TANK_DRY_RUN_WINDOW_SAMPLES) {
            k_slope = OLS_K_SLOPE_80;
        } else if (count == TANK_LEAK_WINDOW_SAMPLES) {
            k_slope = OLS_K_SLOPE_50;
        } else {
            float nf = (float)count;
            float s_uu = nf * (nf * nf - 1.0f) * (1.0f / 12.0f);
            k_slope = 100.0f / s_uu;
        }
        *slope_lps_out = sum_uz * k_slope;
        return true;
    }

    /* Leak detection path: branch-free single-pass slope + Student-t */
    float sum_z = 0.0f;
    float sum_z2 = 0.0f;
    float sum_uz = 0.0f;
    while (p1 < e1) {
        float z = *p1++ - y_ref;
        sum_z  += z;
        sum_z2 += z * z;
        sum_uz += u * z;
        u += 1.0f;
    }
    while (p2 < e2) {
        float z = *p2++ - y_ref;
        sum_z  += z;
        sum_z2 += z * z;
        sum_uz += u * z;
        u += 1.0f;
    }

    float inv_n;
    float inv_s_uu;
    float k_slope;
    float k_se_sq;
    if (count == TANK_LEAK_WINDOW_SAMPLES) {
        inv_n    = OLS_INV_N_50;
        inv_s_uu = OLS_INV_SUU_50;
        k_slope  = OLS_K_SLOPE_50;
        k_se_sq  = OLS_K_SE_SQ_50;
    } else {
        float nf = (float)count;
        float s_uu = nf * (nf * nf - 1.0f) * (1.0f / 12.0f);
        inv_n    = 1.0f / nf;
        inv_s_uu = 1.0f / s_uu;
        k_slope  = 100.0f * inv_s_uu;
        k_se_sq  = (count > 2U) ? (10000.0f / ((float)(count - 2U) * s_uu)) : 0.0f;
    }

    float slope_lps = sum_uz * k_slope;
    *slope_lps_out = slope_lps;

    if (count <= 2U) {
        *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
    } else {
        float sse = sum_z2 - (sum_z * sum_z) * inv_n - (sum_uz * sum_uz) * inv_s_uu;
        if (sse <= 0.0f) {
            *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
        } else {
            float se_lps = sqrtf(sse * k_se_sq);
            if (se_lps <= 1e-6f) {
                *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
            } else {
                *t_stat_out = slope_lps / se_lps;
            }
        }
    }
    return true;
}

/* General non-uniform timestamp OLS fallback (preserves exact behavior for variable dt_ms). */
static bool compute_ols_nonuniform(const float *levels, const uint32_t *ts_buf, uint8_t cap,
                                   uint8_t head, uint8_t count,
                                   float *slope_lps_out, float *t_stat_out)
{
    uint8_t oldest_idx = (head >= count) ? (uint8_t)(head - count) : (uint8_t)(head + cap - count);
    uint8_t tail_space = (uint8_t)(cap - oldest_idx);
    uint8_t len1 = (count <= tail_space) ? count : tail_space;
    uint8_t len2 = (uint8_t)(count - len1);
    const float *y1 = &levels[oldest_idx];
    const float *y2 = &levels[0];
    const uint32_t *t1 = &ts_buf[oldest_idx];
    const uint32_t *t2 = &ts_buf[0];

    uint32_t t0 = t1[0];
    float y_ref = y1[0];
    float sum_x = 0.0f;
    float sum_z = 0.0f;

    for (uint8_t i = 0U; i < len1; ++i) {
        sum_x += (float)(t1[i] - t0) * 0.001f;
        sum_z += y1[i] - y_ref;
    }
    for (uint8_t i = 0U; i < len2; ++i) {
        sum_x += (float)(t2[i] - t0) * 0.001f;
        sum_z += y2[i] - y_ref;
    }

    float inv_n = 1.0f / (float)count;
    float mean_x = sum_x * inv_n;
    float mean_z = sum_z * inv_n;

    float sxx = 0.0f;
    float sxy = 0.0f;
    float syy = 0.0f;
    for (uint8_t i = 0U; i < len1; ++i) {
        float dx = (float)(t1[i] - t0) * 0.001f - mean_x;
        float dy = (y1[i] - y_ref) - mean_z;
        sxx += dx * dx;
        sxy += dx * dy;
        syy += dy * dy;
    }
    for (uint8_t i = 0U; i < len2; ++i) {
        float dx = (float)(t2[i] - t0) * 0.001f - mean_x;
        float dy = (y2[i] - y_ref) - mean_z;
        sxx += dx * dx;
        sxy += dx * dy;
        syy += dy * dy;
    }

    if (sxx <= 1e-6f) {
        return false;
    }

    float slope_pct_per_s = sxy / sxx;
    float slope_lps = slope_pct_per_s * SENSOR_TANK_LITERS_PER_PCT;
    *slope_lps_out = slope_lps;

    if (t_stat_out != NULL) {
        if (count <= 2U) {
            *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
        } else {
            float sse = syy - slope_pct_per_s * sxy;
            if (sse <= 0.0f) {
                *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
            } else {
                float se_lps = sqrtf((100.0f * sse) / ((float)(count - 2U) * sxx));
                if (se_lps <= 1e-6f) {
                    *t_stat_out = (slope_lps < 0.0f) ? -1e9f : 1e9f;
                } else {
                    *t_stat_out = slope_lps / se_lps;
                }
            }
        }
    }

    return true;
}

static inline bool compute_ols_slope_lps(const float *levels, const uint32_t *ts_buf, uint8_t cap,
                                         uint8_t head, uint8_t count, uint8_t uniform_run,
                                         float *slope_lps_out, float *t_stat_out)
{
    if (count < 2U || slope_lps_out == NULL) {
        return false;
    }
    if (uniform_run >= count) {
        return compute_ols_uniform_100ms(levels, cap, head, count, slope_lps_out, t_stat_out);
    }
    return compute_ols_nonuniform(levels, ts_buf, cap, head, count, slope_lps_out, t_stat_out);
}

static void set_pump(tank_fsm_t *fsm, bool on, uint32_t now_ms)
{
    if (on && !fsm->pump_cmd) {
        fsm->pump_cmd = true;
        fsm->pump_last_on_ms = now_ms;
        fsm->pump_cycles++;
        reset_dry_run_window(fsm);
    } else if (!on && fsm->pump_cmd) {
        fsm->pump_cmd = false;
        fsm->pump_last_off_ms = now_ms;
        fsm->pump_has_stopped_once = true;
        reset_dry_run_window(fsm);
    }
}

static void set_valve(tank_fsm_t *fsm, bool open)
{
    if (open && !fsm->valve_cmd) {
        fsm->valve_cmd = true;
        fsm->valve_cycles++;
    } else if (!open && fsm->valve_cmd) {
        fsm->valve_cmd = false;
    }
}

static inline void accumulate_runtime_ms(uint32_t *runtime_s, uint16_t *rem_ms, uint32_t dt_ms)
{
    uint32_t total = (uint32_t)(*rem_ms) + dt_ms;
    if (total >= 1000U) {
        if (total < 2000U) {
            (*runtime_s)++;
            total -= 1000U;
        } else {
            uint32_t secs = total / 1000U;
            *runtime_s += secs;
            total -= secs * 1000U;
        }
    }
    *rem_ms = (uint16_t)total;
}

void tank_fsm_init(tank_fsm_t *fsm)
{
    if (fsm == NULL) {
        return;
    }
    memset(fsm, 0, sizeof(*fsm));
    fsm->state = FSM_INIT;
    fsm->mode = MODE_AUTO;
    fsm->setpoint_pct = TANK_DEFAULT_SETPOINT_PCT;
    fsm->level_ll_pct = TANK_DEFAULT_LL_PCT;
    fsm->level_l_pct = TANK_DEFAULT_L_PCT;
    fsm->level_h_pct = TANK_DEFAULT_H_PCT;
    fsm->level_hh_pct = TANK_DEFAULT_HH_PCT;
}

uint32_t tank_fsm_pump_min_on_rem_ms(const tank_fsm_t *fsm, uint32_t now_ms)
{
    if (fsm == NULL || !fsm->pump_cmd) {
        return 0U;
    }
    uint32_t elapsed = now_ms - fsm->pump_last_on_ms;
    return (elapsed < TANK_ANTI_CHATTER_MIN_ON_MS) ? (TANK_ANTI_CHATTER_MIN_ON_MS - elapsed) : 0U;
}

uint32_t tank_fsm_pump_min_off_rem_ms(const tank_fsm_t *fsm, uint32_t now_ms)
{
    if (fsm == NULL || fsm->pump_cmd || !fsm->pump_has_stopped_once) {
        return 0U;
    }
    uint32_t elapsed = now_ms - fsm->pump_last_off_ms;
    return (elapsed < TANK_ANTI_CHATTER_MIN_OFF_MS) ? (TANK_ANTI_CHATTER_MIN_OFF_MS - elapsed) : 0U;
}

uint16_t tank_fsm_anti_chatter_rem_s(const tank_fsm_t *fsm, uint32_t now_ms, bool *active_out)
{
    uint32_t rem_ms = 0U;
    if (fsm != NULL) {
        rem_ms = fsm->pump_cmd ? tank_fsm_pump_min_on_rem_ms(fsm, now_ms)
                               : tank_fsm_pump_min_off_rem_ms(fsm, now_ms);
    }
    if (active_out != NULL) {
        *active_out = (rem_ms > 0U);
    }
    return (uint16_t)((rem_ms + 999U) / 1000U);
}

uint32_t tank_fsm_pump_runtime_s(const tank_fsm_t *fsm)
{
    return (fsm != NULL) ? fsm->pump_runtime_s : 0U;
}

uint32_t tank_fsm_valve_runtime_s(const tank_fsm_t *fsm)
{
    return (fsm != NULL) ? fsm->valve_runtime_s : 0U;
}

bool tank_fsm_step(tank_fsm_t *fsm,
                   uint32_t now_ms,
                   uint32_t dt_ms,
                   const sensor_filter_output_t *sensor,
                   bool comms_timeout,
                   bool watchdog_timeout)
{
    if (fsm == NULL || sensor == NULL) {
        return false;
    }

    fsm_state_t prev_state = fsm->state;
    bool prev_pump = fsm->pump_cmd;
    bool prev_valve = fsm->valve_cmd;
    uint32_t prev_active = fsm->active_faults;
    uint32_t prev_latched = fsm->latched_faults;

    /* 1. Accumulate actuator runtime for elapsed dt_ms (zero 64-bit division) */
    if (fsm->pump_cmd && dt_ms > 0U) {
        accumulate_runtime_ms(&fsm->pump_runtime_s, &fsm->pump_runtime_ms_rem, dt_ms);
    }
    if (fsm->valve_cmd && dt_ms > 0U) {
        accumulate_runtime_ms(&fsm->valve_runtime_s, &fsm->valve_runtime_ms_rem, dt_ms);
    }

    fsm->sensor_ready = sensor->ready;
    if (sensor->ready) {
        fsm->last_filtered_level_pct = sensor->filtered_level_pct;
    }

    /* 2. Evaluate all active fault conditions */
    uint32_t active = 0U;

    if (fsm->estop_asserted) {
        active |= ERR_ESTOP;
    }
    if (comms_timeout) {
        active |= ERR_COMMS_TIMEOUT;
    }
    if (watchdog_timeout) {
        active |= ERR_WATCHDOG_TIMEOUT;
    }

    active |= (sensor->active_faults & (ERR_SENSOR_OUT_OF_RANGE |
                                        ERR_SENSOR_SLEW_RATE |
                                        ERR_SENSOR_FROZEN));

    if (sensor->ready) {
        /* High-High Overflow Interlock */
        if (sensor->filtered_level_pct >= fsm->level_hh_pct) {
            active |= ERR_HIGH_HIGH_OVERFLOW;
        }

        /* Low-Low Level Protection */
        if (sensor->filtered_level_pct <= fsm->level_ll_pct) {
            active |= ERR_LOW_LOW_LEVEL;
        }

        /* Dry-Run Protection: 8.0 s sliding OLS linear regression while Pump ON.
         * Immune to +/-0.15% Gaussian sensor noise because the buffer slides continuously
         * instead of hard-resetting on single noisy 1 s derivative ticks.
         * Defer only when level sensor is flatlined while flowmeter shows active wet inflow. */
        bool defer_to_frozen = (sensor->low_variance_recent && sensor->inflow_lps > 1.0f);
        if (fsm->pump_cmd && !defer_to_frozen) {
            if (dt_ms > 0U) {
                fsm->dry_run_elapsed_ms += dt_ms;
                push_level_sample(fsm->dry_run_levels, fsm->dry_run_ts,
                                  TANK_DRY_RUN_WINDOW_SAMPLES,
                                  &fsm->dry_run_head, &fsm->dry_run_count,
                                  &fsm->dry_run_uniform_run, &fsm->dry_run_last_ts_ms,
                                  now_ms, sensor->filtered_level_pct);
            }
            if (fsm->dry_run_elapsed_ms > TANK_DRY_RUN_TIMEOUT_MS && fsm->dry_run_count >= 2U) {
                float ols_rate_lps = 0.0f;
                if (compute_ols_slope_lps(fsm->dry_run_levels, fsm->dry_run_ts,
                                          TANK_DRY_RUN_WINDOW_SAMPLES,
                                          fsm->dry_run_head, fsm->dry_run_count,
                                          fsm->dry_run_uniform_run,
                                          &ols_rate_lps, NULL) &&
                    ols_rate_lps < TANK_DRY_RUN_MIN_RATE_LPS) {
                    active |= ERR_PUMP_DRY_RUN;
                }
            }
        } else {
            reset_dry_run_window(fsm);
        }

        /* Silent Leak Detection: 5.0 s sliding OLS linear regression + Student-t significance
         * while Pump OFF & Valve CLOSED and sensor is healthy (after leaving INIT). */
        bool sensor_healthy = ((sensor->active_faults & (ERR_SENSOR_OUT_OF_RANGE | ERR_SENSOR_SLEW_RATE)) == 0U);
        if (fsm->state != FSM_INIT && !fsm->pump_cmd && !fsm->valve_cmd && sensor_healthy) {
            if (dt_ms > 0U) {
                fsm->leak_elapsed_ms += dt_ms;
                push_level_sample(fsm->leak_levels, fsm->leak_ts,
                                  TANK_LEAK_WINDOW_SAMPLES,
                                  &fsm->leak_head, &fsm->leak_count,
                                  &fsm->leak_uniform_run, &fsm->leak_last_ts_ms,
                                  now_ms, sensor->filtered_level_pct);
            }
            if (fsm->leak_elapsed_ms > TANK_LEAK_TIMEOUT_MS && fsm->leak_count >= 2U) {
                float ols_leak_lps = 0.0f;
                float t_stat = 0.0f;
                if (compute_ols_slope_lps(fsm->leak_levels, fsm->leak_ts,
                                          TANK_LEAK_WINDOW_SAMPLES,
                                          fsm->leak_head, fsm->leak_count,
                                          fsm->leak_uniform_run,
                                          &ols_leak_lps, &t_stat) &&
                    ols_leak_lps < TANK_LEAK_MAX_RATE_LPS &&
                    t_stat < -TANK_LEAK_MIN_T_STAT) {
                    active |= ERR_PIPE_LEAK;
                }
            }
        } else {
            reset_leak_window(fsm);
        }
    }

    fsm->active_faults = active;
    fsm->latched_faults |= (active & ERR_LATCHING_MASK);

    /* 3. Hard latching safety override — ALWAYS bypasses anti-chatter min-ON! */
    if ((fsm->latched_faults & ERR_LATCHING_MASK) != 0U) {
        set_pump(fsm, false, now_ms);
        set_valve(fsm, false);
        fsm->state = FSM_FAULT_LATCHED;
    } else {
        /* 4. Non-latching Low-Low protective interlock: close drain valve immediately */
        if ((active & ERR_LOW_LOW_LEVEL) != 0U) {
            set_valve(fsm, false);
        }

        /* 5. Normal FSM execution */
        switch (fsm->state) {
            case FSM_INIT:
                set_pump(fsm, false, now_ms);
                set_valve(fsm, false);
                if (sensor->ready) {
                    fsm->mode = MODE_AUTO;
                    fsm->state = FSM_AUTO_IDLE;
                }
                break;

            case FSM_AUTO_IDLE:
                set_pump(fsm, false, now_ms);
                set_valve(fsm, false);
                if (sensor->ready) {
                    if (sensor->filtered_level_pct <= fsm->level_l_pct) {
                        if (tank_fsm_pump_min_off_rem_ms(fsm, now_ms) == 0U &&
                            sensor->filtered_level_pct < fsm->level_hh_pct) {
                            set_pump(fsm, true, now_ms);
                            set_valve(fsm, false);
                            fsm->state = FSM_AUTO_FILLING;
                        }
                    } else if (sensor->filtered_level_pct >= fsm->level_h_pct) {
                        if (sensor->filtered_level_pct > fsm->level_ll_pct) {
                            set_pump(fsm, false, now_ms);
                            set_valve(fsm, true);
                            fsm->state = FSM_AUTO_DRAINING;
                        }
                    }
                }
                break;

            case FSM_AUTO_FILLING:
                set_valve(fsm, false);
                if (!fsm->pump_cmd) {
                    fsm->state = FSM_AUTO_IDLE;
                } else if (sensor->ready && sensor->filtered_level_pct >= fsm->setpoint_pct) {
                    if (tank_fsm_pump_min_on_rem_ms(fsm, now_ms) == 0U) {
                        set_pump(fsm, false, now_ms);
                        fsm->state = FSM_AUTO_IDLE;
                    }
                }
                break;

            case FSM_AUTO_DRAINING:
                set_pump(fsm, false, now_ms);
                if (!fsm->valve_cmd) {
                    fsm->state = FSM_AUTO_IDLE;
                } else if (sensor->ready &&
                           (sensor->filtered_level_pct <= fsm->setpoint_pct ||
                            sensor->filtered_level_pct <= fsm->level_ll_pct)) {
                    set_valve(fsm, false);
                    fsm->state = FSM_AUTO_IDLE;
                }
                break;

            case FSM_MANUAL_OVERRIDE:
                /* Actuators held as commanded; all safety interlocks enforced above */
                break;

            case FSM_FAULT_LATCHED:
            default:
                set_pump(fsm, false, now_ms);
                set_valve(fsm, false);
                fsm->state = FSM_AUTO_IDLE;
                break;
        }
    }

    return (fsm->state != prev_state) ||
           (fsm->pump_cmd != prev_pump) ||
           (fsm->valve_cmd != prev_valve) ||
           (fsm->active_faults != prev_active) ||
           (fsm->latched_faults != prev_latched);
}

cmd_ack_status_t tank_fsm_handle_cmd(tank_fsm_t *fsm,
                                     const proto_cmd_t *cmd,
                                     uint32_t now_ms,
                                     bool *state_changed,
                                     bool *reset_bench_stats)
{
    if (state_changed != NULL) {
        *state_changed = false;
    }
    if (reset_bench_stats != NULL) {
        *reset_bench_stats = false;
    }
    if (fsm == NULL || cmd == NULL) {
        return ACK_INVALID_PARAM;
    }

    fsm_state_t prev_state = fsm->state;
    control_mode_t prev_mode = fsm->mode;
    bool prev_pump = fsm->pump_cmd;
    bool prev_valve = fsm->valve_cmd;
    uint32_t prev_latched = fsm->latched_faults;

    cmd_ack_status_t status = ACK_OK;

    switch ((cmd_type_t)cmd->cmd_type) {
        case CMD_EMERGENCY_STOP:
            fsm->estop_asserted = true;
            fsm->active_faults |= ERR_ESTOP;
            fsm->latched_faults |= ERR_ESTOP;
            set_pump(fsm, false, now_ms); /* Bypasses anti-chatter min-ON */
            set_valve(fsm, false);
            fsm->state = FSM_FAULT_LATCHED;
            status = ACK_OK;
            break;

        case CMD_ACK_AND_RESET: {
            /* Clear software E-Stop assertion and pump-dependent active faults when pump is OFF */
            fsm->estop_asserted = false;
            fsm->active_faults &= ~ERR_ESTOP;
            if (!fsm->pump_cmd) {
                fsm->active_faults &= ~(ERR_PUMP_DRY_RUN | ERR_SENSOR_FROZEN);
            }

            if ((fsm->active_faults & ERR_LATCHING_MASK) != 0U) {
                status = ACK_FAULT_STILL_ACTIVE;
            } else {
                fsm->latched_faults = 0U;
                reset_dry_run_window(fsm);
                reset_leak_window(fsm);
                fsm->mode = MODE_AUTO;
                set_pump(fsm, false, now_ms);
                set_valve(fsm, false);
                fsm->state = fsm->sensor_ready ? FSM_AUTO_IDLE : FSM_INIT;
                status = ACK_OK;
            }
            break;
        }

        case CMD_SET_MODE:
            if (cmd->param_u8 > (uint8_t)MODE_MANUAL) {
                status = ACK_INVALID_PARAM;
                break;
            }
            if (fsm->state == FSM_FAULT_LATCHED) {
                status = ACK_FAULT_LATCHED;
                break;
            }
            if (fsm->state == FSM_INIT) {
                status = ACK_WRONG_MODE;
                break;
            }
            if (cmd->param_u8 == (uint8_t)MODE_MANUAL) {
                fsm->mode = MODE_MANUAL;
                fsm->state = FSM_MANUAL_OVERRIDE;
            } else {
                fsm->mode = MODE_AUTO;
                if (fsm->pump_cmd) {
                    set_valve(fsm, false);
                    if (fsm->sensor_ready &&
                        fsm->last_filtered_level_pct >= fsm->setpoint_pct &&
                        tank_fsm_pump_min_on_rem_ms(fsm, now_ms) == 0U) {
                        set_pump(fsm, false, now_ms);
                        fsm->state = FSM_AUTO_IDLE;
                    } else {
                        fsm->state = FSM_AUTO_FILLING;
                    }
                } else if (fsm->valve_cmd) {
                    if (fsm->sensor_ready &&
                        fsm->last_filtered_level_pct > fsm->setpoint_pct &&
                        fsm->last_filtered_level_pct > fsm->level_ll_pct) {
                        fsm->state = FSM_AUTO_DRAINING;
                    } else {
                        set_valve(fsm, false);
                        fsm->state = FSM_AUTO_IDLE;
                    }
                } else {
                    fsm->state = FSM_AUTO_IDLE;
                }
            }
            status = ACK_OK;
            break;

        case CMD_MANUAL_PUMP:
            if (cmd->param_u8 > 1U) {
                status = ACK_INVALID_PARAM;
                break;
            }
            if (fsm->state == FSM_FAULT_LATCHED) {
                status = ACK_FAULT_LATCHED;
                break;
            }
            if (fsm->mode != MODE_MANUAL || fsm->state != FSM_MANUAL_OVERRIDE) {
                status = ACK_WRONG_MODE;
                break;
            }
            if (cmd->param_u8 == 1U) {
                if (fsm->pump_cmd) {
                    status = ACK_OK;
                } else if (fsm->sensor_ready && fsm->last_filtered_level_pct >= fsm->level_hh_pct) {
                    status = ACK_INTERLOCK;
                } else if (tank_fsm_pump_min_off_rem_ms(fsm, now_ms) > 0U) {
                    status = ACK_ANTI_CHATTER;
                } else {
                    set_pump(fsm, true, now_ms);
                    status = ACK_OK;
                }
            } else {
                if (!fsm->pump_cmd) {
                    status = ACK_OK;
                } else if (tank_fsm_pump_min_on_rem_ms(fsm, now_ms) > 0U) {
                    status = ACK_ANTI_CHATTER;
                } else {
                    set_pump(fsm, false, now_ms);
                    status = ACK_OK;
                }
            }
            break;

        case CMD_MANUAL_VALVE:
            if (cmd->param_u8 > 1U) {
                status = ACK_INVALID_PARAM;
                break;
            }
            if (fsm->state == FSM_FAULT_LATCHED) {
                status = ACK_FAULT_LATCHED;
                break;
            }
            if (fsm->mode != MODE_MANUAL || fsm->state != FSM_MANUAL_OVERRIDE) {
                status = ACK_WRONG_MODE;
                break;
            }
            if (cmd->param_u8 == 1U) {
                if (fsm->sensor_ready && fsm->last_filtered_level_pct <= fsm->level_ll_pct) {
                    status = ACK_INTERLOCK;
                } else {
                    set_valve(fsm, true);
                    status = ACK_OK;
                }
            } else {
                set_valve(fsm, false);
                status = ACK_OK;
            }
            break;

        case CMD_SET_SETPOINT: {
            float sp = cmd->param_f32;
            if (!is_finite_f32(sp) || sp <= fsm->level_l_pct || sp >= fsm->level_h_pct) {
                status = ACK_INVALID_PARAM;
            } else {
                fsm->setpoint_pct = sp;
                status = ACK_OK;
            }
            break;
        }

        case CMD_SET_THRESHOLDS: {
            float ll = fsm->level_ll_pct;
            float l  = fsm->level_l_pct;
            float h  = fsm->level_h_pct;
            float hh = fsm->level_hh_pct;
            float v  = cmd->param_f32;

            if (!is_finite_f32(v)) {
                status = ACK_INVALID_PARAM;
                break;
            }

            switch ((threshold_id_t)cmd->param_u8) {
                case THRESH_LL: ll = v; break;
                case THRESH_L:  l  = v; break;
                case THRESH_H:  h  = v; break;
                case THRESH_HH: hh = v; break;
                default:
                    status = ACK_INVALID_PARAM;
                    break;
            }

            if (status == ACK_OK) {
                if (ll < 0.0f || !(ll < l && l < h && h < hh) || hh > 100.0f) {
                    status = ACK_INVALID_PARAM;
                } else {
                    fsm->level_ll_pct = ll;
                    fsm->level_l_pct  = l;
                    fsm->level_h_pct  = h;
                    fsm->level_hh_pct = hh;
                    /* Maintain strict invariant: L < setpoint < H */
                    if (fsm->setpoint_pct <= l || fsm->setpoint_pct >= h) {
                        fsm->setpoint_pct = 0.5f * (l + h);
                    }
                }
            }
            break;
        }

        case CMD_RESET_BENCHMARK_STATS:
            if (reset_bench_stats != NULL) {
                *reset_bench_stats = true;
            }
            status = ACK_OK;
            break;

        default:
            status = ACK_INVALID_PARAM;
            break;
    }

    if (state_changed != NULL) {
        *state_changed = (fsm->state != prev_state) ||
                         (fsm->mode != prev_mode) ||
                         (fsm->pump_cmd != prev_pump) ||
                         (fsm->valve_cmd != prev_valve) ||
                         (fsm->latched_faults != prev_latched);
    }

    return status;
}
