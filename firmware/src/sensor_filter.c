#include "sensor_filter.h"
#include "protocol.h"

#include <math.h>
#include <string.h>

static inline bool is_finite_f32(float x)
{
    uint32_t bits;
    memcpy(&bits, &x, sizeof(bits));
    return (bits & 0x7F800000UL) != 0x7F800000UL;
}

/* Precomputed reciprocals 1.0f / n (n = 0..64) for division-free 50 Hz Welford updates */
static const float s_inv_u32_lut[65] = {
    0.0f,
    1.0f /  1.0f, 1.0f /  2.0f, 1.0f /  3.0f, 1.0f /  4.0f,
    1.0f /  5.0f, 1.0f /  6.0f, 1.0f /  7.0f, 1.0f /  8.0f,
    1.0f /  9.0f, 1.0f / 10.0f, 1.0f / 11.0f, 1.0f / 12.0f,
    1.0f / 13.0f, 1.0f / 14.0f, 1.0f / 15.0f, 1.0f / 16.0f,
    1.0f / 17.0f, 1.0f / 18.0f, 1.0f / 19.0f, 1.0f / 20.0f,
    1.0f / 21.0f, 1.0f / 22.0f, 1.0f / 23.0f, 1.0f / 24.0f,
    1.0f / 25.0f, 1.0f / 26.0f, 1.0f / 27.0f, 1.0f / 28.0f,
    1.0f / 29.0f, 1.0f / 30.0f, 1.0f / 31.0f, 1.0f / 32.0f,
    1.0f / 33.0f, 1.0f / 34.0f, 1.0f / 35.0f, 1.0f / 36.0f,
    1.0f / 37.0f, 1.0f / 38.0f, 1.0f / 39.0f, 1.0f / 40.0f,
    1.0f / 41.0f, 1.0f / 42.0f, 1.0f / 43.0f, 1.0f / 44.0f,
    1.0f / 45.0f, 1.0f / 46.0f, 1.0f / 47.0f, 1.0f / 48.0f,
    1.0f / 49.0f, 1.0f / 50.0f, 1.0f / 51.0f, 1.0f / 52.0f,
    1.0f / 53.0f, 1.0f / 54.0f, 1.0f / 55.0f, 1.0f / 56.0f,
    1.0f / 57.0f, 1.0f / 58.0f, 1.0f / 59.0f, 1.0f / 60.0f,
    1.0f / 61.0f, 1.0f / 62.0f, 1.0f / 63.0f, 1.0f / 64.0f
};

/* Optimal 6-comparison median-of-5 network in pure single-precision float.
 * Proven lower bound for exact median of 5 elements (zero stack array, zero loops). */
static inline float compute_median5(const float buf[SENSOR_MEDIAN_WINDOW])
{
    float a = buf[0];
    float b = buf[1];
    float c = buf[2];
    float d = buf[3];
    float e = buf[4];
    float t;

    /* 1-2: Sort disjoint pairs (a <= b) and (c <= d) */
    if (a > b) { t = a; a = b; b = t; }
    if (c > d) { t = c; c = d; d = t; }

    /* 3: Eliminate min(a, c) — guaranteed <= 3 elements so it cannot be median.
     *    Rearrange remaining 4 into sorted pair (c <= d) and unsorted pair (b, e). */
    if (a > c) {
        c = a;
        t = d;
        d = b;
        b = t;
    }

    /* 4: Sort remaining pair (e <= b) */
    if (e > b) { t = e; e = b; b = t; }

    /* 5-6: Median of 5 is now the 2nd smallest of {e <= b, c <= d} */
    if (e < c) {
        return (b < c) ? b : c;
    }
    return (e < d) ? e : d;
}

static void reset_variance_tracker(sensor_filter_t *sf)
{
    sf->pump_on_tracking = false;
    sf->pump_on_start_ms = 0U;
    sf->var_bucket_head = 0U;
    sf->var_bucket_count = 0U;
    memset(&sf->cur_bucket, 0, sizeof(sf->cur_bucket));
    sf->var_cache_valid = false;
    sf->var_cache_built_ms = 0U;
    sf->var_cache_ttl_ms = 0U;
    sf->hist30_n = 0U;
    sf->hist30_mean = 0.0f;
    sf->hist30_m2 = 0.0f;
    sf->hist5_n = 0U;
    sf->hist5_mean = 0.0f;
    sf->hist5_m2 = 0.0f;
    sf->last_variance = 0.0f;
    sf->low_variance_recent = false;
    sf->active_faults &= ~ERR_SENSOR_FROZEN;
}

static inline void chan_combine_f32(uint32_t *n_a, float *mean_a, float *m2_a,
                                    uint32_t n_b, float mean_b, float m2_b)
{
    if (n_b == 0U) {
        return;
    }
    if (*n_a == 0U) {
        *n_a = n_b;
        *mean_a = mean_b;
        *m2_a = m2_b;
        return;
    }
    uint32_t n_total = *n_a + n_b;
    float delta = mean_b - *mean_a;
    float inv_nt = (n_total <= 64U) ? s_inv_u32_lut[n_total] : (1.0f / (float)n_total);
    float w_b = (float)n_b * inv_nt;

    *mean_a += delta * w_b;
    *m2_a += m2_b + (delta * delta) * ((float)(*n_a) * w_b);
    *n_a = n_total;
}

static void rebuild_var_bucket_cache(sensor_filter_t *sf, uint32_t now_ms)
{
    uint32_t n5 = 0U;
    float mean5 = 0.0f;
    float m2_5 = 0.0f;

    uint32_t n30 = 0U;
    float mean30 = 0.0f;
    float m2_30 = 0.0f;
    bool copied_5_to_30 = false;

    uint32_t min_ttl = 0x40000000UL;

    for (uint8_t i = 0U; i < sf->var_bucket_count; ++i) {
        uint8_t idx = (uint8_t)((sf->var_bucket_head + SENSOR_VAR_BUCKET_COUNT - 1U - i) &
                                (SENSOR_VAR_BUCKET_COUNT - 1U));
        const sensor_var_bucket_t *b = &sf->var_buckets[idx];
        uint32_t age_ms = now_ms - b->start_ms;

        if (age_ms > (SENSOR_FROZEN_DURATION_MS + 500U)) {
            break;
        }

        if (age_ms <= 5000U) {
            chan_combine_f32(&n5, &mean5, &m2_5, b->n, b->mean, b->m2);
            uint32_t ttl5 = 5001U - age_ms;
            if (ttl5 < min_ttl) {
                min_ttl = ttl5;
            }
        } else {
            if (!copied_5_to_30) {
                n30 = n5;
                mean30 = mean5;
                m2_30 = m2_5;
                copied_5_to_30 = true;
            }
            chan_combine_f32(&n30, &mean30, &m2_30, b->n, b->mean, b->m2);
            uint32_t ttl30 = (SENSOR_FROZEN_DURATION_MS + 501U) - age_ms;
            if (ttl30 < min_ttl) {
                min_ttl = ttl30;
            }
        }
    }

    if (!copied_5_to_30) {
        n30 = n5;
        mean30 = mean5;
        m2_30 = m2_5;
    }

    sf->hist5_n = n5;
    sf->hist5_mean = mean5;
    sf->hist5_m2 = m2_5;
    sf->hist30_n = n30;
    sf->hist30_mean = mean30;
    sf->hist30_m2 = m2_30;
    sf->var_cache_built_ms = now_ms;
    sf->var_cache_ttl_ms = min_ttl;
    sf->var_cache_valid = true;
}

static void update_frozen_detector(sensor_filter_t *sf, uint32_t now_ms,
                                   float raw_level_pct, bool pump_on)
{
    if (!pump_on) {
        reset_variance_tracker(sf);
        return;
    }

    if (!sf->pump_on_tracking) {
        sf->pump_on_tracking = true;
        sf->pump_on_start_ms = now_ms;
        sf->var_bucket_head = 0U;
        sf->var_bucket_count = 0U;
        sf->cur_bucket.start_ms = now_ms;
        sf->cur_bucket.n = 0U;
        sf->cur_bucket.mean = 0.0f;
        sf->cur_bucket.m2 = 0.0f;
        sf->var_cache_valid = false;
    }

    if (!is_finite_f32(raw_level_pct)) {
        return;
    }

    /* Roll current 1-second bucket into ring buffer */
    if ((now_ms - sf->cur_bucket.start_ms) >= SENSOR_VAR_BUCKET_MS && sf->cur_bucket.n > 0U) {
        sf->var_buckets[sf->var_bucket_head] = sf->cur_bucket;
        sf->var_bucket_head = (uint8_t)((sf->var_bucket_head + 1U) & (SENSOR_VAR_BUCKET_COUNT - 1U));
        if (sf->var_bucket_count < SENSOR_VAR_BUCKET_COUNT) {
            sf->var_bucket_count++;
        }
        sf->cur_bucket.start_ms = now_ms;
        sf->cur_bucket.n = 0U;
        sf->cur_bucket.mean = 0.0f;
        sf->cur_bucket.m2 = 0.0f;
        sf->var_cache_valid = false;
    }

    /* Online single-precision Welford update in current bucket (division-free via LUT) */
    uint32_t n_cur = ++sf->cur_bucket.n;
    float inv_n = (n_cur <= 64U) ? s_inv_u32_lut[n_cur] : (1.0f / (float)n_cur);
    float delta = raw_level_pct - sf->cur_bucket.mean;
    sf->cur_bucket.mean += delta * inv_n;
    float delta2 = raw_level_pct - sf->cur_bucket.mean;
    sf->cur_bucket.m2 += delta * delta2;

    /* Refresh cached historical bucket sums only on bucket roll or window expiry */
    if (!sf->var_cache_valid || (now_ms - sf->var_cache_built_ms) >= sf->var_cache_ttl_ms) {
        rebuild_var_bucket_cache(sf, now_ms);
    }

    /* O(1) merge of active 1 s bucket with cached 30 s and 5 s historical summaries */
    uint32_t n30 = sf->hist30_n;
    float mean30 = sf->hist30_mean;
    float m2_30  = sf->hist30_m2;
    chan_combine_f32(&n30, &mean30, &m2_30,
                     sf->cur_bucket.n, sf->cur_bucket.mean, sf->cur_bucket.m2);

    uint32_t n5 = sf->hist5_n;
    float mean5 = sf->hist5_mean;
    float m2_5  = sf->hist5_m2;
    chan_combine_f32(&n5, &mean5, &m2_5,
                     sf->cur_bucket.n, sf->cur_bucket.mean, sf->cur_bucket.m2);

    float var30 = (n30 > 1U) ? (m2_30 / (float)n30) : 0.0f;
    float var5  = (n5 > 1U)  ? (m2_5  / (float)n5)  : 0.0f;
    sf->last_variance = var30;

    uint32_t pump_elapsed_ms = now_ms - sf->pump_on_start_ms;
    sf->low_variance_recent = (pump_elapsed_ms >= 3000U && n5 >= 10U &&
                               var5 < SENSOR_FROZEN_VAR_THRESH);

    if (pump_elapsed_ms > SENSOR_FROZEN_DURATION_MS && n30 >= 30U &&
        var30 < SENSOR_FROZEN_VAR_THRESH) {
        sf->active_faults |= ERR_SENSOR_FROZEN;
    } else {
        sf->active_faults &= ~ERR_SENSOR_FROZEN;
    }
}

static void update_derivative(sensor_filter_t *sf, uint32_t now_ms, float filtered_level)
{
    uint8_t newest_idx = sf->deriv_head;
    sf->deriv_buf[newest_idx].ts_ms = now_ms;
    sf->deriv_buf[newest_idx].level_pct = filtered_level;
    sf->deriv_head = (uint8_t)((newest_idx + 1U) & (SENSOR_DERIV_BUF_LEN - 1U));
    if (sf->deriv_count < SENSOR_DERIV_BUF_LEN) {
        sf->deriv_count++;
    }

    if (sf->deriv_count < 2U) {
        sf->dlevel_dt_lps = 0.0f;
        return;
    }

    /* Walk backwards to find the sample closest to 1000 ms ago */
    uint8_t best_idx = newest_idx;
    uint32_t best_age = 0U;

    for (uint8_t step = 1U; step < sf->deriv_count; ++step) {
        uint8_t idx = (uint8_t)((newest_idx + SENSOR_DERIV_BUF_LEN - step) &
                                (SENSOR_DERIV_BUF_LEN - 1U));
        uint32_t age_ms = now_ms - sf->deriv_buf[idx].ts_ms;
        best_idx = idx;
        best_age = age_ms;
        if (age_ms >= SENSOR_DERIV_WINDOW_MS) {
            break;
        }
    }

    if (best_age >= SENSOR_DERIV_MIN_DT_MS) {
        float dlevel_pct = filtered_level - sf->deriv_buf[best_idx].level_pct;
        sf->dlevel_dt_lps = (dlevel_pct * (SENSOR_TANK_LITERS_PER_PCT * 1000.0f)) / (float)best_age;
    } else {
        sf->dlevel_dt_lps = 0.0f;
    }
}

void sensor_filter_init(sensor_filter_t *sf)
{
    if (sf == NULL) {
        return;
    }
    memset(sf, 0, sizeof(*sf));
}

void sensor_filter_clear_spike_latch(sensor_filter_t *sf)
{
    if (sf == NULL) {
        return;
    }
    sf->spike_filtered_latch = false;
}

void sensor_filter_reanchor(sensor_filter_t *sf)
{
    if (sf == NULL) {
        return;
    }
    sf->initialized = false;
    sf->deriv_head = 0U;
    sf->deriv_count = 0U;
    sf->dlevel_dt_lps = 0.0f;
    sf->oor_consec_count = 0U;
    sf->slew_consec_count = 0U;
    sf->slew_fault_active = false;
    sf->active_faults &= ~(ERR_SENSOR_OUT_OF_RANGE | ERR_SENSOR_SLEW_RATE);
    reset_variance_tracker(sf);
}

void sensor_filter_update(sensor_filter_t *sf,
                          uint32_t now_ms,
                          uint32_t plant_time_ms,
                          float raw_level_pct,
                          float raw_inflow_lps,
                          float raw_outflow_lps,
                          float raw_pressure_kpa,
                          bool pump_on)
{
    if (sf == NULL) {
        return;
    }

    /* Detect plant reset / timestamp rollback */
    if (sf->initialized && plant_time_ms < sf->last_plant_time_ms) {
        sensor_filter_reanchor(sf);
    }

    sf->last_plant_time_ms = plant_time_ms;
    sf->last_update_ms = now_ms;
    sf->raw_level_pct = raw_level_pct;

    /* 1. Out-of-range check (< 0% or > 105% or NaN/Inf for >= 3 consecutive samples) */
    bool finite_level = is_finite_f32(raw_level_pct);
    bool is_oor = (!finite_level ||
                   raw_level_pct < SENSOR_OOR_MIN_PCT ||
                   raw_level_pct > SENSOR_OOR_MAX_PCT);
    if (is_oor) {
        if (sf->oor_consec_count < 255U) {
            sf->oor_consec_count++;
        }
        if (sf->oor_consec_count >= SENSOR_OOR_CONSEC_LIMIT) {
            sf->active_faults |= ERR_SENSOR_OUT_OF_RANGE;
        }
    } else {
        sf->oor_consec_count = 0U;
        sf->active_faults &= ~ERR_SENSOR_OUT_OF_RANGE;
    }

    /* 2. Frozen sensor check (30 s rolling variance while pump ON) */
    update_frozen_detector(sf, now_ms, raw_level_pct, pump_on);

    /* 3. First valid sample initializes median window, EMA, and slew baseline */
    if (!sf->initialized) {
        if (is_oor) {
            return;
        }
        for (uint8_t i = 0U; i < SENSOR_MEDIAN_WINDOW; ++i) {
            sf->median_buf[i] = raw_level_pct;
        }
        sf->median_idx = 0U;
        sf->filtered_level_pct = raw_level_pct;
        sf->last_valid_level_pct = raw_level_pct;
        sf->filtered_inflow_lps = is_finite_f32(raw_inflow_lps) ? raw_inflow_lps : 0.0f;
        sf->filtered_outflow_lps = is_finite_f32(raw_outflow_lps) ? raw_outflow_lps : 0.0f;
        sf->filtered_pressure_kpa = is_finite_f32(raw_pressure_kpa) ? raw_pressure_kpa : 0.0f;
        sf->dlevel_dt_lps = 0.0f;
        sf->initialized = true;
        update_derivative(sf, now_ms, sf->filtered_level_pct);
        return;
    }

    /* 4. Slew-rate check (|raw - prev_valid| > 40% across >= 3 consecutive samples within 100 ms) */
    bool slew_exceeded = (!finite_level) ||
                         (fabsf(raw_level_pct - sf->last_valid_level_pct) > SENSOR_SLEW_MAX_DELTA_PCT);
    if (slew_exceeded) {
        if (sf->slew_consec_count == 0U) {
            sf->slew_first_ms = now_ms;
        }
        if (sf->slew_consec_count < 255U) {
            sf->slew_consec_count++;
        }
        if (sf->slew_consec_count >= SENSOR_SLEW_CONSEC_LIMIT &&
            ((now_ms - sf->slew_first_ms) <= SENSOR_SLEW_WINDOW_MS || sf->slew_fault_active)) {
            sf->slew_fault_active = true;
            sf->active_faults |= ERR_SENSOR_SLEW_RATE;
        }
    } else {
        sf->slew_consec_count = 0U;
        sf->slew_fault_active = false;
        sf->active_faults &= ~ERR_SENSOR_SLEW_RATE;
    }

    /* 5. Update flow & pressure EMA when finite (FMA-friendly form: y += alpha * (x - y)) */
    if (is_finite_f32(raw_inflow_lps)) {
        sf->filtered_inflow_lps += SENSOR_EMA_ALPHA * (raw_inflow_lps - sf->filtered_inflow_lps);
    }
    if (is_finite_f32(raw_outflow_lps)) {
        sf->filtered_outflow_lps += SENSOR_EMA_ALPHA * (raw_outflow_lps - sf->filtered_outflow_lps);
    }
    if (is_finite_f32(raw_pressure_kpa)) {
        sf->filtered_pressure_kpa += SENSOR_EMA_ALPHA * (raw_pressure_kpa - sf->filtered_pressure_kpa);
    }

    /* 6. Guard median/EMA against active OOR or sustained slew faults */
    bool hard_sensor_fault = ((sf->active_faults & (ERR_SENSOR_OUT_OF_RANGE | ERR_SENSOR_SLEW_RATE)) != 0U);
    if (!finite_level || hard_sensor_fault) {
        /* Hold last clean filtered value during sustained sensor fault */
        update_derivative(sf, now_ms, sf->filtered_level_pct);
        return;
    }

    /* 7. 5-point median filter suppresses 1-2 sample transient spikes cleanly */
    sf->median_buf[sf->median_idx] = raw_level_pct;
    sf->median_idx = (uint8_t)((sf->median_idx + 1U) == SENSOR_MEDIAN_WINDOW ? 0U : (sf->median_idx + 1U));
    float median_level = compute_median5(sf->median_buf);

    /* Latch diagnostic spike flag when raw deviates sharply from median */
    if (fabsf(raw_level_pct - median_level) > SENSOR_SPIKE_DETECT_PCT) {
        sf->spike_filtered_latch = true;
    }

    /* 8. EMA smoothing on median output */
    sf->filtered_level_pct += SENSOR_EMA_ALPHA * (median_level - sf->filtered_level_pct);

    /* Update slew reference baseline only when current raw reading is healthy */
    if (!slew_exceeded && !is_oor) {
        sf->last_valid_level_pct = median_level;
    }

    /* 9. Compute smoothed 1.0 s sliding-window derivative in L/s */
    update_derivative(sf, now_ms, sf->filtered_level_pct);
}

void sensor_filter_get_output(const sensor_filter_t *sf, sensor_filter_output_t *out)
{
    if (sf == NULL || out == NULL) {
        return;
    }
    out->ready = sf->initialized;
    out->last_plant_time_ms = sf->last_plant_time_ms;
    out->raw_level_pct = sf->raw_level_pct;
    out->filtered_level_pct = sf->filtered_level_pct;
    out->dlevel_dt_lps = sf->dlevel_dt_lps;
    out->inflow_lps = sf->filtered_inflow_lps;
    out->outflow_lps = sf->filtered_outflow_lps;
    out->pressure_kpa = sf->filtered_pressure_kpa;
    out->active_faults = sf->active_faults;
    out->spike_filtered_latch = sf->spike_filtered_latch;
    out->low_variance_recent = sf->low_variance_recent;
}
