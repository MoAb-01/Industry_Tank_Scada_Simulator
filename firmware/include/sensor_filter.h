#ifndef SENSOR_FILTER_H
#define SENSOR_FILTER_H

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Filter & Health Constants (docs/INTERFACE_CONTRACT.md) */
#define SENSOR_MEDIAN_WINDOW        5U
#define SENSOR_EMA_ALPHA            0.25f
#define SENSOR_OOR_MIN_PCT          0.0f
#define SENSOR_OOR_MAX_PCT          105.0f
#define SENSOR_OOR_CONSEC_LIMIT     3U
#define SENSOR_SLEW_MAX_DELTA_PCT   40.0f
#define SENSOR_SLEW_CONSEC_LIMIT    3U
#define SENSOR_SLEW_WINDOW_MS       100U
#define SENSOR_SPIKE_DETECT_PCT     10.0f
#define SENSOR_FROZEN_VAR_THRESH    1e-4f
#define SENSOR_FROZEN_DURATION_MS   30000U
#define SENSOR_DERIV_WINDOW_MS      1000U
#define SENSOR_DERIV_MIN_DT_MS      200U
#define SENSOR_DERIV_BUF_LEN        64U
#define SENSOR_VAR_BUCKET_COUNT     32U
#define SENSOR_VAR_BUCKET_MS        1000U
#define SENSOR_TANK_LITERS_PER_PCT  10.0f  /* 1000 L tank => 1% = 10 L */

typedef struct {
    uint32_t ts_ms;
    float    level_pct;
} sensor_deriv_sample_t;

typedef struct {
    uint32_t start_ms;
    uint32_t n;
    float    mean;
    float    m2;
} sensor_var_bucket_t;

typedef struct {
    bool     initialized;
    uint32_t last_plant_time_ms;
    uint32_t last_update_ms;

    /* 5-point median ring buffer */
    float    median_buf[SENSOR_MEDIAN_WINDOW];
    uint8_t  median_idx;

    /* EMA filtered outputs */
    float    raw_level_pct;
    float    filtered_level_pct;
    float    filtered_inflow_lps;
    float    filtered_outflow_lps;
    float    filtered_pressure_kpa;
    float    dlevel_dt_lps;

    /* Derivative 1.0 s sliding window */
    sensor_deriv_sample_t deriv_buf[SENSOR_DERIV_BUF_LEN];
    uint8_t  deriv_head;
    uint8_t  deriv_count;

    /* Out-of-range detection */
    uint8_t  oor_consec_count;

    /* Slew-rate & spike detection */
    float    last_valid_level_pct;
    uint8_t  slew_consec_count;
    uint32_t slew_first_ms;
    bool     slew_fault_active;
    bool     spike_filtered_latch;

    /* Rolling 30 s variance buckets (pure float Chan's parallel Welford + expiry cache) */
    bool     pump_on_tracking;
    uint32_t pump_on_start_ms;
    sensor_var_bucket_t var_buckets[SENSOR_VAR_BUCKET_COUNT];
    uint8_t  var_bucket_head;
    uint8_t  var_bucket_count;
    sensor_var_bucket_t cur_bucket;
    bool     var_cache_valid;
    uint32_t var_cache_built_ms;
    uint32_t var_cache_ttl_ms;
    uint32_t hist30_n;
    float    hist30_mean;
    float    hist30_m2;
    uint32_t hist5_n;
    float    hist5_mean;
    float    hist5_m2;
    float    last_variance;
    bool     low_variance_recent;

    /* Active sensor health fault bitmask */
    uint32_t active_faults;
} sensor_filter_t;

typedef struct {
    bool     ready;
    uint32_t last_plant_time_ms;
    float    raw_level_pct;
    float    filtered_level_pct;
    float    dlevel_dt_lps;
    float    inflow_lps;
    float    outflow_lps;
    float    pressure_kpa;
    uint32_t active_faults;
    bool     spike_filtered_latch;
    bool     low_variance_recent;
} sensor_filter_output_t;

void sensor_filter_init(sensor_filter_t *sf);
void sensor_filter_clear_spike_latch(sensor_filter_t *sf);
void sensor_filter_reanchor(sensor_filter_t *sf);

void sensor_filter_update(sensor_filter_t *sf,
                          uint32_t now_ms,
                          uint32_t plant_time_ms,
                          float raw_level_pct,
                          float raw_inflow_lps,
                          float raw_outflow_lps,
                          float raw_pressure_kpa,
                          bool pump_on);

void sensor_filter_get_output(const sensor_filter_t *sf, sensor_filter_output_t *out);

#ifdef __cplusplus
}
#endif

#endif /* SENSOR_FILTER_H */
