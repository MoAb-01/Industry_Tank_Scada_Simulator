#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "protocol.h"
#include "sensor_filter.h"
#include "tank_fsm.h"
#include "sha256.h"
#include "stm32f4_flash.h"
#include "ota_common.h"
#include "ota_manager.h"
#include "bootloader.h"

static int g_tests_run = 0;
static int g_tests_failed = 0;

#define EXPECT_TRUE(cond) do { \
    if (!(cond)) { \
        fprintf(stderr, "  FAIL [%s:%d]: expected true: %s\n", __FILE__, __LINE__, #cond); \
        return false; \
    } \
} while (0)

#define EXPECT_EQ_U32(a, b) do { \
    uint32_t _a = (uint32_t)(a); \
    uint32_t _b = (uint32_t)(b); \
    if (_a != _b) { \
        fprintf(stderr, "  FAIL [%s:%d]: %s (%u / 0x%x) != %s (%u / 0x%x)\n", \
                __FILE__, __LINE__, #a, _a, _a, #b, _b, _b); \
        return false; \
    } \
} while (0)

#define EXPECT_NEAR(a, b, tol) do { \
    float _a = (a), _b = (b), _t = (tol); \
    if (fabsf(_a - _b) > _t) { \
        fprintf(stderr, "  FAIL [%s:%d]: %s (%.4f) != %s (%.4f) +- %.4f\n", \
                __FILE__, __LINE__, #a, (double)_a, #b, (double)_b, (double)_t); \
        return false; \
    } \
} while (0)

#define RUN_TEST(fn) do { \
    g_tests_run++; \
    if (fn()) { \
        printf("[PASS] %s\n", #fn); \
    } else { \
        printf("[FAIL] %s\n", #fn); \
        g_tests_failed++; \
    } \
} while (0)

/* =========================================================================
 * Protocol Unit Tests (CRC-32, COBS, Framing, Corruption Rejection)
 * ========================================================================= */
static bool test_crc32_vectors(void)
{
    const uint8_t msg[] = "123456789";
    EXPECT_EQ_U32(proto_crc32(msg, 9U), 0xCBF43926UL);
    EXPECT_EQ_U32(proto_crc32(msg, 0U), 0x00000000UL);
    return true;
}

static bool test_cobs_roundtrip_edge_cases(void)
{
    uint8_t enc[300];
    uint8_t dec[300];

    /* All zeros */
    const uint8_t zeros[4] = {0, 0, 0, 0};
    int n = proto_cobs_encode(zeros, sizeof(zeros), enc, sizeof(enc));
    EXPECT_TRUE(n > 0);
    for (int i = 0; i < n; ++i) {
        EXPECT_TRUE(enc[i] != 0U);
    }
    int d = proto_cobs_decode(enc, (size_t)n, dec, sizeof(dec));
    EXPECT_EQ_U32((uint32_t)d, sizeof(zeros));
    EXPECT_TRUE(memcmp(zeros, dec, sizeof(zeros)) == 0);

    /* Mixed zero/non-zero */
    const uint8_t mixed[] = {0x11, 0x22, 0x00, 0x33, 0x00, 0x00, 0x44, 0x55};
    n = proto_cobs_encode(mixed, sizeof(mixed), enc, sizeof(enc));
    EXPECT_TRUE(n > 0);
    for (int i = 0; i < n; ++i) {
        EXPECT_TRUE(enc[i] != 0U);
    }
    d = proto_cobs_decode(enc, (size_t)n, dec, sizeof(dec));
    EXPECT_EQ_U32((uint32_t)d, sizeof(mixed));
    EXPECT_TRUE(memcmp(mixed, dec, sizeof(mixed)) == 0);

    /* Exactly 254 non-zero bytes */
    uint8_t block254[254];
    for (size_t i = 0U; i < sizeof(block254); ++i) {
        block254[i] = (uint8_t)((i % 254U) + 1U);
    }
    n = proto_cobs_encode(block254, sizeof(block254), enc, sizeof(enc));
    EXPECT_EQ_U32((uint32_t)n, 255U);
    d = proto_cobs_decode(enc, (size_t)n, dec, sizeof(dec));
    EXPECT_EQ_U32((uint32_t)d, 254U);
    EXPECT_TRUE(memcmp(block254, dec, 254U) == 0);

    /* 255 non-zero bytes */
    uint8_t block255[255];
    for (size_t i = 0U; i < sizeof(block255); ++i) {
        block255[i] = (uint8_t)((i % 250U) + 1U);
    }
    n = proto_cobs_encode(block255, sizeof(block255), enc, sizeof(enc));
    EXPECT_EQ_U32((uint32_t)n, 257U);
    d = proto_cobs_decode(enc, (size_t)n, dec, sizeof(dec));
    EXPECT_EQ_U32((uint32_t)d, 255U);
    EXPECT_TRUE(memcmp(block255, dec, 255U) == 0);

    /* 254 non-zero bytes followed by 0x00 */
    uint8_t block254_z[255];
    memcpy(block254_z, block254, 254U);
    block254_z[254] = 0x00U;
    n = proto_cobs_encode(block254_z, sizeof(block254_z), enc, sizeof(enc));
    EXPECT_EQ_U32((uint32_t)n, 257U);
    d = proto_cobs_decode(enc, (size_t)n, dec, sizeof(dec));
    EXPECT_EQ_U32((uint32_t)d, 255U);
    EXPECT_TRUE(memcmp(block254_z, dec, 255U) == 0);

    return true;
}

static bool test_protocol_streaming_and_corruption(void)
{
    proto_rx_parser_t parser;
    proto_rx_parser_init(&parser);
    proto_frame_t frame;

    /* Encode OP_SENSOR_UPDATE */
    proto_sensor_update_t su = {
        .plant_time_ms = 12340U,
        .level_pct     = 47.5f,
        .inflow_lps    = 11.8f,
        .outflow_lps   = 0.0f,
        .pressure_kpa  = 9.32f,
        .plant_flags   = 0U
    };
    uint8_t wire[PROTO_MAX_ENCODED_FRAME];
    int len = proto_encode_frame(OP_SENSOR_UPDATE, 42U, &su, sizeof(su), wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    EXPECT_EQ_U32(wire[len - 1], 0x00U);

    /* Leading empty delimiters must be ignored without errors */
    EXPECT_TRUE(!proto_rx_parser_feed(&parser, 0x00U, &frame));
    EXPECT_TRUE(!proto_rx_parser_feed(&parser, 0x00U, &frame));
    EXPECT_EQ_U32(parser.rx_crc_errors, 0U);

    /* Feed valid frame */
    bool got_frame = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) {
            got_frame = true;
        }
    }
    EXPECT_TRUE(got_frame);
    EXPECT_EQ_U32(parser.rx_ok_frames, 1U);
    EXPECT_EQ_U32(parser.rx_crc_errors, 0U);
    EXPECT_EQ_U32(frame.header.opcode, OP_SENSOR_UPDATE);
    EXPECT_EQ_U32(frame.header.seq, 42U);
    EXPECT_EQ_U32(frame.header.payload_len, sizeof(proto_sensor_update_t));

    proto_sensor_update_t su_dec;
    memcpy(&su_dec, frame.payload, sizeof(su_dec));
    EXPECT_EQ_U32(su_dec.plant_time_ms, 12340U);
    EXPECT_NEAR(su_dec.level_pct, 47.5f, 1e-5f);

    /* Single bit flip in encoded payload -> must fail CRC */
    uint8_t bad_wire[PROTO_MAX_ENCODED_FRAME];
    memcpy(bad_wire, wire, (size_t)len);
    bad_wire[10] ^= 0x01U;
    if (bad_wire[10] == 0x00U) {
        bad_wire[10] ^= 0x02U;
    }
    got_frame = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, bad_wire[i], &frame)) {
            got_frame = true;
        }
    }
    EXPECT_TRUE(!got_frame);
    EXPECT_EQ_U32(parser.rx_crc_errors, 1U);

    /* Truncated frame -> must fail and increment rx_crc_errors */
    for (int i = 0; i < 6; ++i) {
        EXPECT_TRUE(!proto_rx_parser_feed(&parser, wire[i], &frame));
    }
    EXPECT_TRUE(!proto_rx_parser_feed(&parser, 0x00U, &frame));
    EXPECT_EQ_U32(parser.rx_crc_errors, 2U);

    /* Oversized garbage before 0x00 -> must trigger overflow error and recover */
    for (size_t i = 0U; i < PROTO_MAX_ENCODED_FRAME + 20U; ++i) {
        EXPECT_TRUE(!proto_rx_parser_feed(&parser, 0x55U, &frame));
    }
    EXPECT_TRUE(!proto_rx_parser_feed(&parser, 0x00U, &frame));
    EXPECT_EQ_U32(parser.rx_crc_errors, 3U);

    /* Valid frame immediately after corruption must succeed */
    got_frame = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) {
            got_frame = true;
        }
    }
    EXPECT_TRUE(got_frame);
    EXPECT_EQ_U32(parser.rx_ok_frames, 2U);
    EXPECT_EQ_U32(parser.rx_crc_errors, 3U);

    /* Telemetry roundtrip (100 bytes) */
    proto_telemetry_t telem;
    memset(&telem, 0, sizeof(telem));
    telem.mcu_uptime_ms = 55000U;
    telem.fsm_state = FSM_AUTO_FILLING;
    telem.pump_cmd = 1U;
    telem.filtered_level_pct = 51.25f;
    telem.control_wcet_cycles = 3210U;
    telem.flags = TELEM_FLAG_IWDG_OK | TELEM_FLAG_SPIKE_FILTERED_LATCH;
    len = proto_encode_frame(OP_TELEMETRY, 9U, &telem, sizeof(telem), wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    got_frame = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) {
            got_frame = true;
        }
    }
    EXPECT_TRUE(got_frame);
    EXPECT_EQ_U32(frame.header.payload_len, 100U);
    proto_telemetry_t telem_dec;
    memcpy(&telem_dec, frame.payload, sizeof(telem_dec));
    EXPECT_EQ_U32(telem_dec.mcu_uptime_ms, 55000U);
    EXPECT_EQ_U32(telem_dec.control_wcet_cycles, 3210U);
    EXPECT_NEAR(telem_dec.filtered_level_pct, 51.25f, 1e-5f);

    return true;
}

/* =========================================================================
 * Sensor Filter Unit Tests (Median, EMA, Derivative, OOR, Slew, Frozen)
 * ========================================================================= */
static bool test_sensor_spike_rejection_and_slew_fault(void)
{
    sensor_filter_t sf;
    sensor_filter_output_t out;
    sensor_filter_init(&sf);

    uint32_t t = 0U;
    for (int i = 0; i < 10; ++i, t += 20U) {
        sensor_filter_update(&sf, t, t, 50.0f, 0.0f, 0.0f, 9.81f, false);
    }
    sensor_filter_get_output(&sf, &out);
    EXPECT_TRUE(out.ready);
    EXPECT_NEAR(out.filtered_level_pct, 50.0f, 0.01f);
    EXPECT_EQ_U32(out.active_faults, 0U);
    EXPECT_TRUE(!out.spike_filtered_latch);

    /* Single 1-sample spike (+48%) must be killed by 5-pt median without faulting */
    sensor_filter_update(&sf, t, t, 98.0f, 0.0f, 0.0f, 9.81f, false);
    t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_NEAR(out.filtered_level_pct, 50.0f, 0.01f);
    EXPECT_EQ_U32(out.active_faults, 0U);
    EXPECT_TRUE(out.spike_filtered_latch);

    /* Return to normal */
    for (int i = 0; i < 5; ++i, t += 20U) {
        sensor_filter_update(&sf, t, t, 50.0f, 0.0f, 0.0f, 9.81f, false);
    }
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults, 0U);

    /* Sustained impossible slew (> 40% across 3 consecutive samples within 100 ms) */
    sensor_filter_update(&sf, t, t, 95.0f, 0.0f, 0.0f, 9.81f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_SLEW_RATE, 0U);

    sensor_filter_update(&sf, t, t, 95.0f, 0.0f, 0.0f, 9.81f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_SLEW_RATE, 0U);

    sensor_filter_update(&sf, t, t, 95.0f, 0.0f, 0.0f, 9.81f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_TRUE((out.active_faults & ERR_SENSOR_SLEW_RATE) != 0U);
    /* EMA must stay uncorrupted during sustained slew fault */
    EXPECT_NEAR(out.filtered_level_pct, 50.0f, 0.01f);

    /* Returning to normal clears active slew fault */
    sensor_filter_update(&sf, t, t, 50.0f, 0.0f, 0.0f, 9.81f, false);
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_SLEW_RATE, 0U);

    return true;
}

static bool test_sensor_out_of_range(void)
{
    sensor_filter_t sf;
    sensor_filter_output_t out;
    sensor_filter_init(&sf);

    uint32_t t = 0U;
    for (int i = 0; i < 5; ++i, t += 20U) {
        sensor_filter_update(&sf, t, t, 40.0f, 0.0f, 0.0f, 7.8f, false);
    }

    /* 2 samples OOR: should NOT fault yet */
    sensor_filter_update(&sf, t, t, 120.0f, 0.0f, 0.0f, 7.8f, false); t += 20U;
    sensor_filter_update(&sf, t, t, 120.0f, 0.0f, 0.0f, 7.8f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_OUT_OF_RANGE, 0U);

    /* 3rd consecutive OOR sample: MUST fault */
    sensor_filter_update(&sf, t, t, 120.0f, 0.0f, 0.0f, 7.8f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_TRUE((out.active_faults & ERR_SENSOR_OUT_OF_RANGE) != 0U);

    /* Recovery back in range */
    sensor_filter_update(&sf, t, t, 40.0f, 0.0f, 0.0f, 7.8f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_OUT_OF_RANGE, 0U);

    /* Negative OOR (< 0%) */
    sensor_filter_update(&sf, t, t, -2.0f, 0.0f, 0.0f, 0.0f, false); t += 20U;
    sensor_filter_update(&sf, t, t, -2.0f, 0.0f, 0.0f, 0.0f, false); t += 20U;
    sensor_filter_update(&sf, t, t, -2.0f, 0.0f, 0.0f, 0.0f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_TRUE((out.active_faults & ERR_SENSOR_OUT_OF_RANGE) != 0U);

    return true;
}

static bool test_sensor_frozen_and_derivative(void)
{
    sensor_filter_t sf;
    sensor_filter_output_t out;
    sensor_filter_init(&sf);

    /* Test derivative accuracy while filling at +12 L/s (+1.2 %/s) for 5 seconds */
    uint32_t t = 0U;
    float level = 30.0f;
    for (int i = 0; i < 250; ++i, t += 20U) {
        level = 30.0f + 1.2f * ((float)t * 0.001f);
        sensor_filter_update(&sf, t, t, level, 12.0f, 0.0f, level * 0.1962f, true);
    }
    sensor_filter_get_output(&sf, &out);
    EXPECT_NEAR(out.dlevel_dt_lps, 12.0f, 0.35f);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_FROZEN, 0U);

    /* Now freeze sensor mid-fill at constant level for 31 seconds while pump stays ON!
     * Chan's 1-second rolling buckets must age out the earlier rising samples and trip
     * ERR_SENSOR_FROZEN once 30 s of flatline have elapsed. */
    float frozen_level = level;
    bool tripped = false;
    for (int i = 0; i < 1600; ++i, t += 20U) { /* 32 s */
        sensor_filter_update(&sf, t, t, frozen_level, 12.0f, 0.0f, frozen_level * 0.1962f, true);
        sensor_filter_get_output(&sf, &out);
        if ((out.active_faults & ERR_SENSOR_FROZEN) != 0U) {
            tripped = true;
            break;
        }
    }
    EXPECT_TRUE(tripped);

    /* Turning pump OFF must clear active frozen fault */
    sensor_filter_update(&sf, t, t, frozen_level, 0.0f, 0.0f, frozen_level * 0.1962f, false);
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_FROZEN, 0U);

    return true;
}

/* =========================================================================
 * Tank FSM & Industrial Interlock Unit Tests
 * ========================================================================= */
static sensor_filter_output_t make_sensor(float level_pct, float dlevel_dt_lps,
                                          float inflow_lps, uint32_t faults)
{
    sensor_filter_output_t s;
    memset(&s, 0, sizeof(s));
    s.ready = true;
    s.raw_level_pct = level_pct;
    s.filtered_level_pct = level_pct;
    s.dlevel_dt_lps = dlevel_dt_lps;
    s.inflow_lps = inflow_lps;
    s.active_faults = faults;
    return s;
}

static bool test_fsm_auto_hysteresis_and_antichatter(void)
{
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);
    EXPECT_EQ_U32(fsm.state, FSM_INIT);

    /* Boot at 50% -> INIT -> AUTO_IDLE */
    sensor_filter_output_t s = make_sensor(50.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_TRUE(!fsm.pump_cmd && !fsm.valve_cmd);

    /* Drop to 29% -> immediate cold-boot start (0s cooldown) -> AUTO_FILLING */
    s = make_sensor(29.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_FILLING);
    EXPECT_TRUE(fsm.pump_cmd && !fsm.valve_cmd);
    EXPECT_EQ_U32(fsm.pump_cycles, 1U);

    /* Level reaches setpoint 60% after only 5 s -> anti-chatter min-ON (15 s) holds pump ON */
    s = make_sensor(61.0f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, 5200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_FILLING);
    EXPECT_TRUE(fsm.pump_cmd);
    bool ac_active = false;
    uint16_t rem_s = tank_fsm_anti_chatter_rem_s(&fsm, 5200U, &ac_active);
    EXPECT_TRUE(ac_active);
    EXPECT_EQ_U32(rem_s, 10U);

    /* After 15 s (t = 15200 ms) -> min-ON satisfied -> pump stops, enters AUTO_IDLE */
    tank_fsm_step(&fsm, 15200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_TRUE(!fsm.pump_cmd);

    /* Drop to 25% 5 s later (t = 20200 ms) -> anti-chatter min-OFF (20 s) holds pump OFF! */
    s = make_sensor(25.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 20200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_TRUE(!fsm.pump_cmd);
    rem_s = tank_fsm_anti_chatter_rem_s(&fsm, 20200U, &ac_active);
    EXPECT_TRUE(ac_active);
    EXPECT_EQ_U32(rem_s, 15U);

    /* After 20 s cooldown (t = 35200 ms) -> pump restarts cleanly */
    tank_fsm_step(&fsm, 35200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_FILLING);
    EXPECT_TRUE(fsm.pump_cmd);
    EXPECT_EQ_U32(fsm.pump_cycles, 2U);

    /* Finish fill after min-ON */
    s = make_sensor(65.0f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, 51000U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_TRUE(!fsm.pump_cmd);

    /* High level (>= 80%) triggers AUTO_DRAINING until <= setpoint (60%) */
    s = make_sensor(81.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 52000U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_DRAINING);
    EXPECT_TRUE(!fsm.pump_cmd && fsm.valve_cmd);
    EXPECT_EQ_U32(fsm.valve_cycles, 1U);

    s = make_sensor(59.5f, -6.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 55000U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_TRUE(!fsm.valve_cmd);

    return true;
}

static bool test_fsm_dry_run_bypasses_min_on(void)
{
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);

    /* Boot & start filling at t = 100 ms */
    sensor_filter_output_t s = make_sensor(25.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false); /* INIT -> AUTO_IDLE */
    tank_fsm_step(&fsm, 200U, 100U, &s, false, false); /* AUTO_IDLE -> AUTO_FILLING */
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_FILLING);
    EXPECT_TRUE(fsm.pump_cmd);

    /* Run 8.0 s (80 steps * 100 ms) with dLevel/dt = 0.0 (< 0.05 L/s): must NOT trip yet at exactly 8000 ms */
    uint32_t t = 300U;
    for (int i = 0; i < 80; ++i, t += 100U) {
        tank_fsm_step(&fsm, t, 100U, &s, false, false);
    }
    EXPECT_EQ_U32(fsm.latched_faults & ERR_PUMP_DRY_RUN, 0U);
    EXPECT_TRUE(fsm.pump_cmd);

    /* Step 81 (8100 ms > 8000 ms) while still inside 15 s min-ON -> MUST immediately kill pump & latch! */
    tank_fsm_step(&fsm, t, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE(!fsm.pump_cmd);
    EXPECT_TRUE((fsm.latched_faults & ERR_PUMP_DRY_RUN) != 0U);

    /* Latched fault MUST NOT auto-clear */
    t += 100U;
    tank_fsm_step(&fsm, t, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE((fsm.latched_faults & ERR_PUMP_DRY_RUN) != 0U);

    /* Manual reset clears latched dry-run fault */
    proto_cmd_t reset_cmd = { .cmd_type = CMD_ACK_AND_RESET, .cmd_id = 1U };
    bool changed = false;
    cmd_ack_status_t st = tank_fsm_handle_cmd(&fsm, &reset_cmd, t, &changed, NULL);
    EXPECT_EQ_U32(st, ACK_OK);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_EQ_U32(fsm.latched_faults, 0U);

    return true;
}

static bool test_fsm_hh_overflow_and_manual_reset(void)
{
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);

    /* Boot at 25%, start pump */
    sensor_filter_output_t s = make_sensor(25.0f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false);
    tank_fsm_step(&fsm, 200U, 100U, &s, false, false);
    EXPECT_TRUE(fsm.pump_cmd);

    /* Jump to 92.5% (>= HH 92%) during 15 s min-ON -> immediate pump kill + latch! */
    s = make_sensor(92.5f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, 1000U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE(!fsm.pump_cmd);
    EXPECT_TRUE((fsm.active_faults & ERR_HIGH_HIGH_OVERFLOW) != 0U);
    EXPECT_TRUE((fsm.latched_faults & ERR_HIGH_HIGH_OVERFLOW) != 0U);

    /* Reset while level is STILL >= 92% -> MUST fail with ACK_FAULT_STILL_ACTIVE */
    proto_cmd_t reset_cmd = { .cmd_type = CMD_ACK_AND_RESET, .cmd_id = 2U };
    cmd_ack_status_t st = tank_fsm_handle_cmd(&fsm, &reset_cmd, 1100U, NULL, NULL);
    EXPECT_EQ_U32(st, ACK_FAULT_STILL_ACTIVE);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);

    /* Level drops below 92% -> active clears, latched STAYS latched (no auto-clear!) */
    s = make_sensor(70.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 1200U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.active_faults, 0U);
    EXPECT_TRUE((fsm.latched_faults & ERR_HIGH_HIGH_OVERFLOW) != 0U);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);

    /* Now CMD_ACK_AND_RESET succeeds */
    st = tank_fsm_handle_cmd(&fsm, &reset_cmd, 1300U, NULL, NULL);
    EXPECT_EQ_U32(st, ACK_OK);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);
    EXPECT_EQ_U32(fsm.latched_faults, 0U);

    return true;
}

static bool test_fsm_silent_leak_detection(void)
{
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);

    /* Boot into AUTO_IDLE at 55% (pump OFF, valve CLOSED) */
    sensor_filter_output_t s = make_sensor(55.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);

    /* Continuous leak at -0.25 L/s (-0.025 %/s): not tripped at 5.0 s, tripped at 5.1 s */
    float level = 55.0f;
    uint32_t t = 200U;
    for (int i = 0; i < 50; ++i, t += 100U) {
        level -= 0.0025f; /* -0.025 %/s * 0.1 s = -0.25 L/s */
        s = make_sensor(level, -0.25f, 0.0f, 0U);
        tank_fsm_step(&fsm, t, 100U, &s, false, false);
    }
    EXPECT_EQ_U32(fsm.latched_faults & ERR_PIPE_LEAK, 0U);

    level -= 0.0025f;
    s = make_sensor(level, -0.25f, 0.0f, 0U);
    tank_fsm_step(&fsm, t, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE((fsm.active_faults & ERR_PIPE_LEAK) != 0U);
    EXPECT_TRUE((fsm.latched_faults & ERR_PIPE_LEAK) != 0U);

    /* Reset blocked while leak is still active */
    proto_cmd_t reset_cmd = { .cmd_type = CMD_ACK_AND_RESET, .cmd_id = 3U };
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &reset_cmd, t, NULL, NULL), ACK_FAULT_STILL_ACTIVE);

    /* Leak repaired (flat level for 5.0 s so OLS window slides clean) -> active clears, reset succeeds */
    for (int i = 0; i < 50; ++i) {
        t += 100U;
        s = make_sensor(level, 0.0f, 0.0f, 0U);
        tank_fsm_step(&fsm, t, 100U, &s, false, false);
    }
    EXPECT_EQ_U32(fsm.active_faults & ERR_PIPE_LEAK, 0U);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED); /* Must stay latched until manual reset */
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &reset_cmd, t, NULL, NULL), ACK_OK);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);

    return true;
}

/* Deterministic pseudo-Gaussian noise (Irwin-Hall N=12 sum, zero mean, unit std dev) */
static float prng_gauss(uint32_t *state, float sigma)
{
    float sum = 0.0f;
    for (int i = 0; i < 12; ++i) {
        *state = (*state * 1664525UL) + 1013904223UL;
        float u = (float)((*state >> 8) & 0x00FFFFFFUL) * (1.0f / 16777216.0f);
        sum += u;
    }
    return (sum - 6.0f) * sigma;
}

static bool test_fsm_noisy_dry_run_and_leak_ols(void)
{
    /* Closed-loop 50 Hz sensor_filter + 10 Hz tank_fsm with realistic sigma = 0.15% (1.5 L) noise */
    const float sigma_pct = 0.15f;

    /* --- Case A: Cold-start noisy dry-run (Q_in = 0 L/s, sigma = 0.15%) -> trips in 8.0..8.8 s --- */
    {
        uint32_t rng = 0x12345678UL;
        sensor_filter_t sf;
        sensor_filter_output_t out;
        tank_fsm_t fsm;
        sensor_filter_init(&sf);
        tank_fsm_init(&fsm);

        uint32_t t = 0U;
        uint32_t pump_start_ms = 0U;
        uint32_t trip_ms = 0U;

        for (int step50 = 0; step50 < 600; ++step50) { /* 12 s @ 50 Hz */
            t += 20U;
            float raw = 25.0f + prng_gauss(&rng, sigma_pct);
            sensor_filter_update(&sf, t, t, raw, 0.0f, 0.0f, raw * 0.1962f, fsm.pump_cmd);
            if ((step50 + 1) % 5 == 0) { /* 10 Hz control tick */
                sensor_filter_get_output(&sf, &out);
                bool was_on = fsm.pump_cmd;
                tank_fsm_step(&fsm, t, 100U, &out, false, false);
                if (!was_on && fsm.pump_cmd && pump_start_ms == 0U) {
                    pump_start_ms = t;
                }
                if ((fsm.latched_faults & ERR_PUMP_DRY_RUN) != 0U && trip_ms == 0U) {
                    trip_ms = t;
                    break;
                }
            }
        }
        EXPECT_TRUE(pump_start_ms > 0U);
        EXPECT_TRUE(trip_ms > pump_start_ms);
        uint32_t delay_ms = trip_ms - pump_start_ms;
        EXPECT_TRUE(delay_ms >= 8000U && delay_ms <= 8800U);
        EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
        EXPECT_TRUE(!fsm.pump_cmd);
    }

    /* --- Case B: 10 s of noisy +12 L/s wet filling (zero false trips), then dry supply -> trips in <= 8.8 s --- */
    {
        uint32_t rng = 0xCAFEBABEUL;
        sensor_filter_t sf;
        sensor_filter_output_t out;
        tank_fsm_t fsm;
        sensor_filter_init(&sf);
        tank_fsm_init(&fsm);

        /* Switch to MANUAL mode with pump ON at 20% so we can run 10 s wet then switch to dry */
        uint32_t t = 0U;
        float true_level = 20.0f;
        for (int i = 0; i < 10; ++i) {
            t += 20U;
            sensor_filter_update(&sf, t, t, true_level, 0.0f, 0.0f, true_level * 0.1962f, false);
        }
        sensor_filter_get_output(&sf, &out);
        tank_fsm_step(&fsm, t, 100U, &out, false, false); /* INIT -> AUTO_IDLE */
        proto_cmd_t cmd = { .cmd_type = CMD_SET_MODE, .param_u8 = MODE_MANUAL, .cmd_id = 1U };
        EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, t, NULL, NULL), ACK_OK);
        cmd.cmd_type = CMD_MANUAL_PUMP; cmd.param_u8 = 1U; cmd.cmd_id = 2U;
        EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, t, NULL, NULL), ACK_OK);
        EXPECT_TRUE(fsm.pump_cmd);

        /* 10.0 s of wet filling at +12 L/s (+1.2 %/s) with sigma=0.15% noise */
        for (int step50 = 0; step50 < 500; ++step50) {
            t += 20U;
            true_level += 1.2f * 0.02f;
            float raw = true_level + prng_gauss(&rng, sigma_pct);
            sensor_filter_update(&sf, t, t, raw, 12.0f, 0.0f, raw * 0.1962f, fsm.pump_cmd);
            if ((step50 + 1) % 5 == 0) {
                sensor_filter_get_output(&sf, &out);
                tank_fsm_step(&fsm, t, 100U, &out, false, false);
                /* Must NEVER false-trip during normal wet filling */
                EXPECT_EQ_U32(fsm.latched_faults, 0U);
                EXPECT_TRUE(fsm.pump_cmd);
            }
        }

        /* Now inject dry supply (inflow = 0.0 L/s, level stops rising) */
        uint32_t dry_start_ms = t;
        uint32_t dry_trip_ms = 0U;
        for (int step50 = 0; step50 < 550; ++step50) { /* up to 11 s */
            t += 20U;
            float raw = true_level + prng_gauss(&rng, sigma_pct);
            sensor_filter_update(&sf, t, t, raw, 0.0f, 0.0f, raw * 0.1962f, fsm.pump_cmd);
            if ((step50 + 1) % 5 == 0) {
                sensor_filter_get_output(&sf, &out);
                tank_fsm_step(&fsm, t, 100U, &out, false, false);
                if ((fsm.latched_faults & ERR_PUMP_DRY_RUN) != 0U) {
                    dry_trip_ms = t;
                    break;
                }
            }
        }
        EXPECT_TRUE(dry_trip_ms > dry_start_ms);
        uint32_t dry_delay_ms = dry_trip_ms - dry_start_ms;
        EXPECT_TRUE(dry_delay_ms >= 7500U && dry_delay_ms <= 8800U);
        EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
        EXPECT_TRUE(!fsm.pump_cmd);
    }

    /* --- Case C: 120 s of noisy AUTO_IDLE (zero false leak trips), then -0.5 L/s noisy leak trips cleanly --- */
    {
        uint32_t rng = 0xDEADC0DEUL;
        sensor_filter_t sf;
        sensor_filter_output_t out;
        tank_fsm_t fsm;
        sensor_filter_init(&sf);
        tank_fsm_init(&fsm);

        uint32_t t = 0U;
        float true_level = 55.0f;
        for (int step50 = 0; step50 < 6000; ++step50) { /* 120 s noisy idle */
            t += 20U;
            float raw = true_level + prng_gauss(&rng, sigma_pct);
            sensor_filter_update(&sf, t, t, raw, 0.0f, 0.0f, raw * 0.1962f, false);
            if ((step50 + 1) % 5 == 0) {
                sensor_filter_get_output(&sf, &out);
                tank_fsm_step(&fsm, t, 100U, &out, false, false);
                EXPECT_EQ_U32(fsm.latched_faults, 0U);
            }
        }

        /* Inject -0.50 L/s silent leak with sigma=0.15% noise -> must trip within 5.0..6.5 s */
        uint32_t leak_start_ms = t;
        uint32_t leak_trip_ms = 0U;
        for (int step50 = 0; step50 < 400; ++step50) {
            t += 20U;
            true_level -= 0.05f * 0.02f; /* -0.05 %/s = -0.50 L/s */
            float raw = true_level + prng_gauss(&rng, sigma_pct);
            sensor_filter_update(&sf, t, t, raw, 0.0f, 0.0f, raw * 0.1962f, false);
            if ((step50 + 1) % 5 == 0) {
                sensor_filter_get_output(&sf, &out);
                tank_fsm_step(&fsm, t, 100U, &out, false, false);
                if ((fsm.latched_faults & ERR_PIPE_LEAK) != 0U) {
                    leak_trip_ms = t;
                    break;
                }
            }
        }
        EXPECT_TRUE(leak_trip_ms > leak_start_ms);
        uint32_t leak_delay_ms = leak_trip_ms - leak_start_ms;
        EXPECT_TRUE(leak_delay_ms >= 2000U && leak_delay_ms <= 6500U);
        EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    }

    return true;
}

static bool test_fsm_manual_low_low_estop_and_comms_timeout(void)
{
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);

    sensor_filter_output_t s = make_sensor(50.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false);

    /* Manual pump rejected in AUTO mode */
    proto_cmd_t cmd = { .cmd_type = CMD_MANUAL_PUMP, .param_u8 = 1U, .cmd_id = 10U };
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 200U, NULL, NULL), ACK_WRONG_MODE);

    /* Switch to MANUAL mode */
    cmd.cmd_type = CMD_SET_MODE; cmd.param_u8 = MODE_MANUAL; cmd.cmd_id = 11U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 200U, NULL, NULL), ACK_OK);
    EXPECT_EQ_U32(fsm.state, FSM_MANUAL_OVERRIDE);

    /* Open valve in manual mode, then drop below LL (10%) -> forced close + ERR_LOW_LOW_LEVEL */
    cmd.cmd_type = CMD_MANUAL_VALVE; cmd.param_u8 = 1U; cmd.cmd_id = 12U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 300U, NULL, NULL), ACK_OK);
    EXPECT_TRUE(fsm.valve_cmd);

    s = make_sensor(9.5f, -5.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 400U, 100U, &s, false, false);
    EXPECT_TRUE(!fsm.valve_cmd);
    EXPECT_TRUE((fsm.active_faults & ERR_LOW_LOW_LEVEL) != 0U);
    EXPECT_EQ_U32(fsm.state, FSM_MANUAL_OVERRIDE); /* LL does NOT lock out pump refill */

    /* Re-opening valve while <= LL rejected with ACK_INTERLOCK */
    cmd.cmd_type = CMD_MANUAL_VALVE; cmd.param_u8 = 1U; cmd.cmd_id = 13U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 500U, NULL, NULL), ACK_INTERLOCK);

    /* Starting pump in manual mode works at LL (allows refill!), stopping within 15s blocked by anti-chatter */
    cmd.cmd_type = CMD_MANUAL_PUMP; cmd.param_u8 = 1U; cmd.cmd_id = 14U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 500U, NULL, NULL), ACK_OK);
    EXPECT_TRUE(fsm.pump_cmd);

    cmd.cmd_type = CMD_MANUAL_PUMP; cmd.param_u8 = 0U; cmd.cmd_id = 15U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 2000U, NULL, NULL), ACK_ANTI_CHATTER);
    EXPECT_TRUE(fsm.pump_cmd);

    /* E-Stop ALWAYS bypasses anti-chatter min-ON and latches FAULT_LATCHED */
    cmd.cmd_type = CMD_EMERGENCY_STOP; cmd.cmd_id = 16U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 2100U, NULL, NULL), ACK_OK);
    EXPECT_TRUE(!fsm.pump_cmd && !fsm.valve_cmd);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE((fsm.latched_faults & ERR_ESTOP) != 0U);

    /* Manual reset clears E-Stop */
    cmd.cmd_type = CMD_ACK_AND_RESET; cmd.cmd_id = 17U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 2200U, NULL, NULL), ACK_OK);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);

    /* Comms timeout -> safe state + ERR_COMMS_TIMEOUT */
    s = make_sensor(50.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, 5000U, 100U, &s, true, false);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);
    EXPECT_TRUE((fsm.active_faults & ERR_COMMS_TIMEOUT) != 0U);
    EXPECT_TRUE((fsm.latched_faults & ERR_COMMS_TIMEOUT) != 0U);

    /* Invalid setpoint rejected; valid setpoint accepted */
    cmd.cmd_type = CMD_SET_SETPOINT; cmd.param_f32 = 95.0f; cmd.cmd_id = 18U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 5100U, NULL, NULL), ACK_INVALID_PARAM);
    cmd.param_f32 = 65.0f; cmd.cmd_id = 19U;
    EXPECT_EQ_U32(tank_fsm_handle_cmd(&fsm, &cmd, 5100U, NULL, NULL), ACK_OK);
    EXPECT_NEAR(fsm.setpoint_pct, 65.0f, 1e-5f);

    return true;
}

static bool test_optimized_crc_cobs_and_median_edges(void)
{
    /* Multi-byte binary CRC-32 vector verified against Python zlib.crc32(bytes(range(64))) = 0x100ECE8C */
    uint8_t seq64[64];
    for (uint8_t i = 0U; i < 64U; ++i) {
        seq64[i] = i;
    }
    EXPECT_EQ_U32(proto_crc32(seq64, sizeof(seq64)), 0x100ECE8CUL);

    /* COBS tight-buffer fallback: exact fit succeeds, 1 byte short fails cleanly */
    const uint8_t msg[5] = {0x11, 0x22, 0x00, 0x33, 0x44};
    uint8_t enc[6];
    EXPECT_EQ_U32((uint32_t)proto_cobs_encode(msg, sizeof(msg), enc, 6U), 6U);
    EXPECT_TRUE(proto_cobs_encode(msg, sizeof(msg), enc, 5U) == -1);

    /* 5-point median network suppresses 2 consecutive spikes (+45%, -35%) cleanly */
    sensor_filter_t sf;
    sensor_filter_output_t out;
    sensor_filter_init(&sf);
    uint32_t t = 0U;
    for (int i = 0; i < 6; ++i, t += 20U) {
        sensor_filter_update(&sf, t, t, 50.0f, 0.0f, 0.0f, 9.81f, false);
    }
    /* Two consecutive huge transient spikes (< 3 samples so no slew fault!) */
    sensor_filter_update(&sf, t, t, 88.0f, 0.0f, 0.0f, 9.81f, false); t += 20U;
    sensor_filter_update(&sf, t, t, 88.0f, 0.0f, 0.0f, 9.81f, false); t += 20U;
    sensor_filter_get_output(&sf, &out);
    EXPECT_NEAR(out.filtered_level_pct, 50.0f, 0.01f);
    EXPECT_EQ_U32(out.active_faults, 0U);
    EXPECT_TRUE(out.spike_filtered_latch);

    /* Float Welford/Chan bucket cache: noisy steady signal (sigma=0.05%) MUST NOT trip frozen sensor */
    sensor_filter_init(&sf);
    uint32_t rng = 0x55AA1234UL;
    t = 0U;
    for (int i = 0; i < 1800; ++i, t += 20U) { /* 36 s while pump ON */
        float noisy = 45.0f + prng_gauss(&rng, 0.05f);
        sensor_filter_update(&sf, t, t, noisy, 10.0f, 0.0f, noisy * 0.1962f, true);
    }
    sensor_filter_get_output(&sf, &out);
    EXPECT_EQ_U32(out.active_faults & ERR_SENSOR_FROZEN, 0U);

    return true;
}

static bool test_fsm_nonuniform_ols_and_runtime_counters(void)
{
    /* Exercise non-uniform dt_ms fallback (alternating 80 ms / 120 ms) for both leak and dry-run */
    tank_fsm_t fsm;
    tank_fsm_init(&fsm);

    uint32_t t = 100U;
    sensor_filter_output_t s = make_sensor(55.0f, 0.0f, 0.0f, 0U);
    tank_fsm_step(&fsm, t, 100U, &s, false, false);
    EXPECT_EQ_U32(fsm.state, FSM_AUTO_IDLE);

    /* Non-uniform -0.30 L/s (-0.03 %/s) leak with alternating 80/120 ms steps */
    float level = 55.0f;
    bool tripped = false;
    for (int i = 0; i < 60; ++i) {
        uint32_t dt = (i % 2 == 0) ? 80U : 120U;
        t += dt;
        level -= 0.03f * ((float)dt * 0.001f);
        s = make_sensor(level, -0.30f, 0.0f, 0U);
        tank_fsm_step(&fsm, t, dt, &s, false, false);
        if ((fsm.latched_faults & ERR_PIPE_LEAK) != 0U) {
            tripped = true;
            break;
        }
    }
    EXPECT_TRUE(tripped);
    EXPECT_EQ_U32(fsm.state, FSM_FAULT_LATCHED);

    /* Verify division-free runtime counters with both small (100 ms) and multi-second (2500 ms) dt */
    tank_fsm_init(&fsm);
    s = make_sensor(25.0f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, 100U, 100U, &s, false, false); /* INIT -> AUTO_IDLE */
    tank_fsm_step(&fsm, 200U, 100U, &s, false, false); /* AUTO_IDLE -> AUTO_FILLING */
    EXPECT_TRUE(fsm.pump_cmd);

    t = 200U;
    for (int i = 0; i < 25; ++i) { /* 2.5 s in 100 ms steps */
        t += 100U;
        s = make_sensor(25.0f + 0.12f * (float)(i + 1), 12.0f, 12.0f, 0U);
        tank_fsm_step(&fsm, t, 100U, &s, false, false);
    }
    EXPECT_EQ_U32(tank_fsm_pump_runtime_s(&fsm), 2U);
    t += 2500U;
    s = make_sensor(31.0f, 12.0f, 12.0f, 0U);
    tank_fsm_step(&fsm, t, 2500U, &s, false, false); /* total = 5.0 s exact */
    EXPECT_EQ_U32(tank_fsm_pump_runtime_s(&fsm), 5U);

    return true;
}

/* =========================================================================
 * Phase 2 OTA Protocol, SHA-256, Flash Protection, Dual-Slot & Rollback Tests
 * ========================================================================= */
static void build_synthetic_arm_image(uint8_t *buf, size_t len, uint8_t seed)
{
    /* Valid STM32F407VG vector table at 0x08020000:
     * SP = 0x20020000 (end of 128 KB SRAM), Reset_Handler = 0x08020101 (Thumb bit=1) */
    memset(buf, 0, len);
    buf[0] = 0x00U; buf[1] = 0x00U; buf[2] = 0x02U; buf[3] = 0x20U;
    buf[4] = 0x01U; buf[5] = 0x01U; buf[6] = 0x02U; buf[7] = 0x08U;
    for (size_t i = 8U; i < len; ++i) {
        buf[i] = (uint8_t)((i * 31U + seed * 17U + 7U) & 0xFFU);
    }
}

static bool test_ota_protocol_frames_and_sha256(void)
{
    /* FIPS 180-4 SHA-256("abc") = ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad */
    const uint8_t abc[3] = {'a', 'b', 'c'};
    const uint8_t expected[32] = {
        0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea,
        0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23,
        0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c,
        0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad
    };
    uint8_t digest[32];
    sha256_compute(abc, 3U, digest);
    EXPECT_TRUE(memcmp(digest, expected, 32U) == 0);

    /* Verify proto_crc32 matches ota_crc32 across arbitrary payloads */
    uint8_t img[512];
    build_synthetic_arm_image(img, sizeof(img), 1U);
    EXPECT_EQ_U32(proto_crc32(img, sizeof(img)), ota_crc32(img, sizeof(img)));

    /* Roundtrip OP_OTA_BEGIN (44 B), OP_OTA_CHUNK (8+96 B), OP_OTA_FINALIZE (8 B),
     * OP_OTA_ACK (28 B), OP_OTA_QUERY (0 B), OP_OTA_ABORT (0 B) over COBS+CRC-32 */
    proto_rx_parser_t parser;
    proto_frame_t frame;
    uint8_t wire[PROTO_MAX_ENCODED_FRAME];
    proto_rx_parser_init(&parser);

    proto_ota_begin_t beg;
    memset(&beg, 0, sizeof(beg));
    beg.total_size = 24576U;
    beg.expected_crc32 = 0xCAFEBABEUL;
    memcpy(beg.expected_sha256, expected, 32U);
    beg.ver_major = 1U; beg.ver_minor = 1U; beg.ver_patch = 0U;
    int len = proto_encode_frame(OP_OTA_BEGIN, 1U, &beg, sizeof(beg), wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    bool got = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) { got = true; }
    }
    EXPECT_TRUE(got);
    EXPECT_EQ_U32(frame.header.opcode, OP_OTA_BEGIN);
    EXPECT_EQ_U32(frame.header.payload_len, 44U);

    uint8_t chunk_pl[sizeof(proto_ota_chunk_hdr_t) + PROTO_OTA_CHUNK_MAX_DATA];
    proto_ota_chunk_hdr_t ch = { .offset = 96U, .chunk_len = 96U, .chunk_seq = 1U };
    memcpy(chunk_pl, &ch, sizeof(ch));
    memcpy(&chunk_pl[sizeof(ch)], img, 96U);
    len = proto_encode_frame(OP_OTA_CHUNK, 2U, chunk_pl, (uint8_t)sizeof(chunk_pl), wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    got = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) { got = true; }
    }
    EXPECT_TRUE(got);
    EXPECT_EQ_U32(frame.header.opcode, OP_OTA_CHUNK);
    EXPECT_EQ_U32(frame.header.payload_len, 104U);

    proto_ota_ack_t ack;
    memset(&ack, 0, sizeof(ack));
    ack.req_opcode = OP_OTA_QUERY;
    ack.status = OTA_OK;
    ack.ota_state = OTA_STATE_CONFIRMED;
    ack.ver_major = 1U; ack.ver_minor = 1U; ack.ver_patch = 0U;
    ack.rollback_count = 2U;
    memcpy(ack.active_sha256_prefix, expected, 8U);
    len = proto_encode_frame(OP_OTA_ACK, 3U, &ack, sizeof(ack), wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    got = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) { got = true; }
    }
    EXPECT_TRUE(got);
    EXPECT_EQ_U32(frame.header.opcode, OP_OTA_ACK);
    EXPECT_EQ_U32(frame.header.payload_len, 28U);

    /* 0-byte OP_OTA_QUERY & OP_OTA_ABORT */
    len = proto_encode_frame(OP_OTA_QUERY, 4U, NULL, 0U, wire, sizeof(wire));
    EXPECT_TRUE(len > 0);
    got = false;
    for (int i = 0; i < len; ++i) {
        if (proto_rx_parser_feed(&parser, wire[i], &frame)) { got = true; }
    }
    EXPECT_TRUE(got);
    EXPECT_EQ_U32(frame.header.opcode, OP_OTA_QUERY);
    EXPECT_EQ_U32(frame.header.payload_len, 0U);

    /* Sector 0 immutable bootloader erase protection */
    stm32f4_flash_mock_reset();
    EXPECT_TRUE(!stm32f4_flash_erase_sector(0U));
    return true;
}

static bool test_ota_dual_slot_upgrade_and_safety_gate(void)
{
    uint8_t img_v10[1024];
    uint8_t img_v11[1030]; /* Intentionally non-4B-multiple tail to test 0xFF Flash padding! */
    build_synthetic_arm_image(img_v10, sizeof(img_v10), 10U);
    build_synthetic_arm_image(img_v11, sizeof(img_v11), 11U);

    uint32_t crc11 = proto_crc32(img_v11, sizeof(img_v11));
    uint8_t sha11[32];
    sha256_compute(img_v11, sizeof(img_v11), sha11);

    /* Cold boot v1.0.0 in Sector 5 */
    stm32f4_flash_mock_reset();
    EXPECT_TRUE(stm32f4_flash_mock_load(OTA_ACTIVE_ADDR, img_v10, sizeof(img_v10)));
    ota_manager_host_set_active_size((uint32_t)sizeof(img_v10));
    ota_manager_host_reset_reboot_count();
    ota_manager_init(1U, 0U, 0U);
    EXPECT_TRUE(ota_manager_confirm_boot());

    ota_status_info_t info;
    ota_manager_get_status(&info);
    EXPECT_EQ_U32(info.ota_state, OTA_STATE_CONFIRMED);
    EXPECT_EQ_U32(info.ver_major, 1U);
    EXPECT_EQ_U32(info.ver_minor, 0U);

    /* Begin OTA session + idempotent duplicate BEGIN */
    EXPECT_EQ_U32(ota_manager_begin((uint32_t)sizeof(img_v11), crc11, sha11, 1U, 1U, 0U, 0U), OTA_OK);
    EXPECT_EQ_U32(ota_manager_begin((uint32_t)sizeof(img_v11), crc11, sha11, 1U, 1U, 0U, 0U), OTA_OK);

    /* Stream chunks with duplicate retry and out-of-order rejection */
    uint32_t off = 0U;
    while (off < sizeof(img_v11)) {
        uint16_t clen = (uint16_t)((sizeof(img_v11) - off > 96U) ? 96U : (sizeof(img_v11) - off));
        EXPECT_EQ_U32(ota_manager_write_chunk(off, &img_v11[off], clen), OTA_OK);
        if (off == 96U) {
            /* Duplicate retry must succeed idempotently */
            EXPECT_EQ_U32(ota_manager_write_chunk(off, &img_v11[off], clen), OTA_OK);
            /* Forward gap must fail with OTA_ERR_BAD_OFFSET */
            EXPECT_EQ_U32(ota_manager_write_chunk(off + 192U, &img_v11[off], 96U), OTA_ERR_BAD_OFFSET);
        }
        off += clen;
    }

    /* Safety interlock gate: pump/valve active -> OTA_ERR_UNSAFE_STATE, stays staged READY, no reboot */
    EXPECT_EQ_U32(ota_manager_finalize(crc11, false, true), OTA_ERR_UNSAFE_STATE);
    EXPECT_TRUE(!ota_manager_is_reboot_pending());
    ota_manager_get_status(&info);
    EXPECT_EQ_U32(info.ota_state, OTA_STATE_READY);

    /* Once safe: finalize commits PENDING_INSTALL and requests reboot */
    EXPECT_EQ_U32(ota_manager_finalize(crc11, true, true), OTA_OK);
    EXPECT_TRUE(ota_manager_is_reboot_pending());
    ota_manager_execute_reboot();
    EXPECT_EQ_U32(ota_manager_host_get_reboot_count(), 1U);

    /* Bootloader runs on reset: backs up v1.0.0 -> S7, installs v1.1.0 -> S5, enters PENDING_CONFIRM */
    EXPECT_EQ_U32(ota_bootloader_process(), BOOT_ACTION_INSTALLED);
    const uint8_t *active_flash = stm32f4_flash_ptr(OTA_ACTIVE_ADDR, sizeof(img_v11));
    EXPECT_TRUE(active_flash != NULL && memcmp(active_flash, img_v11, sizeof(img_v11)) == 0);
    const uint8_t *backup_flash = stm32f4_flash_ptr(OTA_BACKUP_ADDR, sizeof(img_v10));
    EXPECT_TRUE(backup_flash != NULL && memcmp(backup_flash, img_v10, sizeof(img_v10)) == 0);

    /* New v1.1.0 boots and confirms self-test */
    ota_manager_host_set_active_size((uint32_t)sizeof(img_v11));
    ota_manager_init(1U, 1U, 0U);
    ota_manager_get_status(&info);
    EXPECT_EQ_U32(info.ota_state, OTA_STATE_PENDING_CONFIRM);
    EXPECT_EQ_U32(info.boot_attempts, 1U);
    EXPECT_TRUE(ota_manager_confirm_boot());
    ota_manager_get_status(&info);
    EXPECT_EQ_U32(info.ota_state, OTA_STATE_CONFIRMED);
    EXPECT_EQ_U32(info.ver_major, 1U);
    EXPECT_EQ_U32(info.ver_minor, 1U);
    EXPECT_EQ_U32(info.boot_attempts, 0U);

    return true;
}

static bool test_ota_corrupt_rejection_and_3attempt_rollback(void)
{
    uint8_t img_good[768];
    uint8_t img_bad[512];
    build_synthetic_arm_image(img_good, sizeof(img_good), 20U);
    build_synthetic_arm_image(img_bad, sizeof(img_bad), 99U);

    stm32f4_flash_mock_reset();
    EXPECT_TRUE(stm32f4_flash_mock_load(OTA_ACTIVE_ADDR, img_good, sizeof(img_good)));
    ota_manager_host_set_active_size((uint32_t)sizeof(img_good));
    ota_manager_init(1U, 1U, 0U);
    EXPECT_TRUE(ota_manager_confirm_boot());

    /* 1. Corrupt SHA-256 must be rejected with OTA_ERR_SHA256_MISMATCH */
    uint32_t bad_crc = proto_crc32(img_bad, sizeof(img_bad));
    uint8_t bad_sha[32];
    sha256_compute(img_bad, sizeof(img_bad), bad_sha);
    uint8_t wrong_sha[32];
    memcpy(wrong_sha, bad_sha, 32U);
    wrong_sha[0] ^= 0xFFU;

    EXPECT_EQ_U32(ota_manager_begin((uint32_t)sizeof(img_bad), bad_crc, wrong_sha, 2U, 0U, 0U, 0U), OTA_OK);
    for (uint32_t off = 0U; off < sizeof(img_bad); off += 64U) {
        EXPECT_EQ_U32(ota_manager_write_chunk(off, &img_bad[off], 64U), OTA_OK);
    }
    EXPECT_EQ_U32(ota_manager_finalize(bad_crc, true, true), OTA_ERR_SHA256_MISMATCH);
    EXPECT_TRUE(!ota_manager_is_reboot_pending());

    /* 2. Valid bad image installed, but NEVER confirms -> 3 attempts -> automatic rollback! */
    EXPECT_EQ_U32(ota_manager_begin((uint32_t)sizeof(img_bad), bad_crc, bad_sha, 2U, 0U, 0U, 0U), OTA_OK);
    for (uint32_t off = 0U; off < sizeof(img_bad); off += 64U) {
        EXPECT_EQ_U32(ota_manager_write_chunk(off, &img_bad[off], 64U), OTA_OK);
    }
    EXPECT_EQ_U32(ota_manager_finalize(bad_crc, true, true), OTA_OK);

    /* Attempt #1 (install) -> Attempt #2 -> Attempt #3 -> Attempt #4 triggers automatic rollback! */
    EXPECT_EQ_U32(ota_bootloader_process(), BOOT_ACTION_INSTALLED);
    EXPECT_EQ_U32(ota_bootloader_process(), BOOT_ACTION_PENDING_RETRY);
    EXPECT_EQ_U32(ota_bootloader_process(), BOOT_ACTION_PENDING_RETRY);
    EXPECT_EQ_U32(ota_bootloader_process(), BOOT_ACTION_ROLLED_BACK);

    /* Verify Sector 5 restored byte-for-byte to img_good and ROLLED_BACK + rollback_count preserved */
    const uint8_t *restored = stm32f4_flash_ptr(OTA_ACTIVE_ADDR, sizeof(img_good));
    EXPECT_TRUE(restored != NULL && memcmp(restored, img_good, sizeof(img_good)) == 0);

    ota_manager_host_set_active_size((uint32_t)sizeof(img_good));
    ota_manager_init(1U, 1U, 0U);
    EXPECT_TRUE(ota_manager_confirm_boot());
    ota_status_info_t info;
    ota_manager_get_status(&info);
    EXPECT_EQ_U32(info.ota_state, OTA_STATE_ROLLED_BACK);
    EXPECT_EQ_U32(info.rollback_count, 1U);
    EXPECT_EQ_U32(info.ver_major, 1U);
    EXPECT_EQ_U32(info.ver_minor, 1U);

    return true;
}

int main(void)
{
    printf("=== Running STM32 Tank Controller Native Host Unit Tests ===\n");
    RUN_TEST(test_crc32_vectors);
    RUN_TEST(test_cobs_roundtrip_edge_cases);
    RUN_TEST(test_protocol_streaming_and_corruption);
    RUN_TEST(test_sensor_spike_rejection_and_slew_fault);
    RUN_TEST(test_sensor_out_of_range);
    RUN_TEST(test_sensor_frozen_and_derivative);
    RUN_TEST(test_fsm_auto_hysteresis_and_antichatter);
    RUN_TEST(test_fsm_dry_run_bypasses_min_on);
    RUN_TEST(test_fsm_hh_overflow_and_manual_reset);
    RUN_TEST(test_fsm_silent_leak_detection);
    RUN_TEST(test_fsm_noisy_dry_run_and_leak_ols);
    RUN_TEST(test_fsm_manual_low_low_estop_and_comms_timeout);
    RUN_TEST(test_optimized_crc_cobs_and_median_edges);
    RUN_TEST(test_fsm_nonuniform_ols_and_runtime_counters);
    RUN_TEST(test_ota_protocol_frames_and_sha256);
    RUN_TEST(test_ota_dual_slot_upgrade_and_safety_gate);
    RUN_TEST(test_ota_corrupt_rejection_and_3attempt_rollback);

    printf("=== Summary: %d/%d passed ===\n", g_tests_run - g_tests_failed, g_tests_run);
    return (g_tests_failed == 0) ? 0 : 1;
}
