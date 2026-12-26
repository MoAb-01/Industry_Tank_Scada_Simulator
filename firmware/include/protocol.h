#ifndef PROTOCOL_H
#define PROTOCOL_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Protocol Framing Constants (docs/INTERFACE_CONTRACT.md Section 3) */
#define PROTO_VERSION             0x01U
#define PROTO_HEADER_SIZE         4U
#define PROTO_CRC_SIZE            4U
#define PROTO_MAX_PAYLOAD         120U
#define PROTO_MAX_RAW_FRAME       (PROTO_HEADER_SIZE + PROTO_MAX_PAYLOAD + PROTO_CRC_SIZE) /* 128 B */
#define PROTO_MAX_ENCODED_FRAME   (PROTO_MAX_RAW_FRAME + 2U + 1U) /* COBS overhead + 0x00 delimiter */

/* Message Opcodes */
typedef enum {
    OP_SENSOR_UPDATE = 0x01U,
    OP_TELEMETRY     = 0x02U,
    OP_CMD           = 0x03U,
    OP_CMD_ACK       = 0x04U,
    OP_PING          = 0x05U,
    OP_PONG          = 0x06U,
    /* Section 5: Wireless/Remote OTA Opcodes */
    OP_OTA_BEGIN     = 0x10U,
    OP_OTA_CHUNK     = 0x11U,
    OP_OTA_FINALIZE  = 0x12U,
    OP_OTA_ACK       = 0x13U,
    OP_OTA_QUERY     = 0x14U,
    OP_OTA_ABORT     = 0x15U
} proto_opcode_t;

/* FSM States */
typedef enum {
    FSM_INIT            = 0U,
    FSM_AUTO_IDLE       = 1U,
    FSM_AUTO_FILLING    = 2U,
    FSM_AUTO_DRAINING   = 3U,
    FSM_MANUAL_OVERRIDE = 4U,
    FSM_FAULT_LATCHED   = 5U
} fsm_state_t;

/* Control Modes */
typedef enum {
    MODE_AUTO   = 0U,
    MODE_MANUAL = 1U
} control_mode_t;

/* FaultFlags Bitmask (uint32) */
#define ERR_PUMP_DRY_RUN          (1UL << 0)  /* 0x0001 */
#define ERR_HIGH_HIGH_OVERFLOW    (1UL << 1)  /* 0x0002 */
#define ERR_PIPE_LEAK             (1UL << 2)  /* 0x0004 */
#define ERR_SENSOR_OUT_OF_RANGE   (1UL << 3)  /* 0x0008 */
#define ERR_SENSOR_SLEW_RATE      (1UL << 4)  /* 0x0010 */
#define ERR_SENSOR_FROZEN         (1UL << 5)  /* 0x0020 */
#define ERR_WATCHDOG_TIMEOUT      (1UL << 6)  /* 0x0040 */
#define ERR_COMMS_TIMEOUT         (1UL << 7)  /* 0x0080 */
#define ERR_LOW_LOW_LEVEL         (1UL << 8)  /* 0x0100 */
#define ERR_ESTOP                 (1UL << 9)  /* 0x0200 */

/* Hard faults that latch FAULT_LATCHED (all faults except protective LL alarm) */
#define ERR_LATCHING_MASK \
    (ERR_PUMP_DRY_RUN | ERR_HIGH_HIGH_OVERFLOW | ERR_PIPE_LEAK | \
     ERR_SENSOR_OUT_OF_RANGE | ERR_SENSOR_SLEW_RATE | ERR_SENSOR_FROZEN | \
     ERR_WATCHDOG_TIMEOUT | ERR_COMMS_TIMEOUT | ERR_ESTOP)

/* Telemetry diagnostic flags (proto_telemetry_t.flags) */
#define TELEM_FLAG_IWDG_OK              (1U << 0)
#define TELEM_FLAG_SPIKE_FILTERED_LATCH (1U << 1)
#define TELEM_FLAG_ANTI_CHATTER_ACTIVE  (1U << 2)

/* Command Types (OP_CMD.cmd_type) */
typedef enum {
    CMD_SET_MODE              = 1U,
    CMD_MANUAL_PUMP           = 2U,
    CMD_MANUAL_VALVE          = 3U,
    CMD_SET_SETPOINT          = 4U,
    CMD_SET_THRESHOLDS        = 5U,
    CMD_ACK_AND_RESET         = 6U,
    CMD_EMERGENCY_STOP        = 7U,
    CMD_RESET_BENCHMARK_STATS = 8U
} cmd_type_t;

/* Threshold selector for CMD_SET_THRESHOLDS (OP_CMD.param_u8) */
typedef enum {
    THRESH_LL = 0U,
    THRESH_L  = 1U,
    THRESH_H  = 2U,
    THRESH_HH = 3U
} threshold_id_t;

/* Command ACK Status (OP_CMD_ACK.status) */
typedef enum {
    ACK_OK                 = 0U,
    ACK_WRONG_MODE         = 1U,
    ACK_FAULT_LATCHED      = 2U,
    ACK_ANTI_CHATTER       = 3U,
    ACK_INTERLOCK          = 4U,
    ACK_INVALID_PARAM      = 5U,
    ACK_FAULT_STILL_ACTIVE = 6U
} cmd_ack_status_t;

/* =========================================================================
 * Packed Little-Endian Wire Structs (verified with _Static_assert)
 * ========================================================================= */

typedef struct __attribute__((packed)) {
    uint8_t version;
    uint8_t opcode;
    uint8_t payload_len;
    uint8_t seq;
} proto_header_t;

/* 0x01 — OP_SENSOR_UPDATE (24 bytes, <IffffI) */
typedef struct __attribute__((packed)) {
    uint32_t plant_time_ms;
    float    level_pct;
    float    inflow_lps;
    float    outflow_lps;
    float    pressure_kpa;
    uint32_t plant_flags;
} proto_sensor_update_t;

/* 0x02 — OP_TELEMETRY (100 bytes, <IIBBBBIIfffffffIIIIIHHHHIIIIHHI) */
typedef struct __attribute__((packed)) {
    uint32_t mcu_uptime_ms;         /*   0 */
    uint32_t last_plant_time_ms;    /*   4 */
    uint8_t  fsm_state;             /*   8 */
    uint8_t  pump_cmd;              /*   9 */
    uint8_t  valve_cmd;             /*  10 */
    uint8_t  control_mode;          /*  11 */
    uint32_t active_faults;         /*  12 */
    uint32_t latched_faults;        /*  16 */
    float    filtered_level_pct;    /*  20 */
    float    raw_level_pct;         /*  24 */
    float    dlevel_dt_lps;         /*  28 */
    float    inflow_lps;            /*  32 */
    float    outflow_lps;           /*  36 */
    float    pressure_kpa;          /*  40 */
    float    setpoint_pct;          /*  44 */
    uint32_t control_wcet_cycles;   /*  48 */
    uint32_t control_last_cycles;   /*  52 */
    uint32_t control_max_jitter_us; /*  56 */
    uint32_t rx_ok_frames;          /*  60 */
    uint32_t rx_crc_errors;         /*  64 */
    uint16_t stack_hwm_safety;      /*  68 */
    uint16_t stack_hwm_control;     /*  70 */
    uint16_t stack_hwm_filter;      /*  72 */
    uint16_t stack_hwm_comms;       /*  74 */
    uint32_t pump_cycles;           /*  76 */
    uint32_t pump_runtime_s;        /*  80 */
    uint32_t valve_cycles;          /*  84 */
    uint32_t valve_runtime_s;       /*  88 */
    uint16_t anti_chatter_rem_s;    /*  92 */
    uint16_t flags;                 /*  94 */
    uint32_t control_loop_count;    /*  96 */
} proto_telemetry_t;

/* 0x03 — OP_CMD (12 bytes, <BBHfI) */
typedef struct __attribute__((packed)) {
    uint8_t  cmd_type;
    uint8_t  param_u8;
    uint16_t reserved;
    float    param_f32;
    uint32_t cmd_id;
} proto_cmd_t;

/* 0x04 — OP_CMD_ACK (8 bytes, <IBBBB) */
typedef struct __attribute__((packed)) {
    uint32_t cmd_id;
    uint8_t  cmd_type;
    uint8_t  status;
    uint8_t  fsm_state;
    uint8_t  reserved;
} proto_cmd_ack_t;

/* 0x05 / 0x06 — OP_PING / OP_PONG (4 bytes, <I) */
typedef struct __attribute__((packed)) {
    uint32_t token;
} proto_ping_t;

/* 0x10 — OP_OTA_BEGIN (44 bytes, <II32sBBBB) */
typedef struct __attribute__((packed)) {
    uint32_t total_size;
    uint32_t expected_crc32;
    uint8_t  expected_sha256[32];
    uint8_t  ver_major;
    uint8_t  ver_minor;
    uint8_t  ver_patch;
    uint8_t  flags;
} proto_ota_begin_t;

/* 0x11 — OP_OTA_CHUNK header (8 bytes, <IHH) followed by 1..96 data bytes */
#define PROTO_OTA_CHUNK_MAX_DATA  96U
typedef struct __attribute__((packed)) {
    uint32_t offset;
    uint16_t chunk_len;
    uint16_t chunk_seq;
} proto_ota_chunk_hdr_t;

/* 0x12 — OP_OTA_FINALIZE (8 bytes, <IBBBB) */
typedef struct __attribute__((packed)) {
    uint32_t expected_crc32;
    uint8_t  apply_now;
    uint8_t  reserved[3];
} proto_ota_finalize_t;

/* 0x13 — OP_OTA_ACK (28 bytes, <BBBBIIBBBBHH8s) */
typedef struct __attribute__((packed)) {
    uint8_t  req_opcode;
    uint8_t  status;
    uint8_t  ota_state;
    uint8_t  reserved;
    uint32_t next_offset;
    uint32_t active_crc32;
    uint8_t  ver_major;
    uint8_t  ver_minor;
    uint8_t  ver_patch;
    uint8_t  boot_attempts;
    uint16_t rollback_count;
    uint16_t reserved2;
    uint8_t  active_sha256_prefix[8];
} proto_ota_ack_t;

/* Compile-time layout assertions matching docs/INTERFACE_CONTRACT.md */
_Static_assert(sizeof(proto_header_t) == 4U,        "proto_header_t must be 4 bytes");
_Static_assert(sizeof(proto_sensor_update_t) == 24U,"OP_SENSOR_UPDATE must be 24 bytes");
_Static_assert(sizeof(proto_telemetry_t) == 100U,   "OP_TELEMETRY must be 100 bytes");
_Static_assert(sizeof(proto_cmd_t) == 12U,          "OP_CMD must be 12 bytes");
_Static_assert(sizeof(proto_cmd_ack_t) == 8U,       "OP_CMD_ACK must be 8 bytes");
_Static_assert(sizeof(proto_ping_t) == 4U,          "OP_PING/PONG must be 4 bytes");
_Static_assert(sizeof(proto_ota_begin_t) == 44U,    "OP_OTA_BEGIN must be 44 bytes");
_Static_assert(sizeof(proto_ota_chunk_hdr_t) == 8U, "OP_OTA_CHUNK header must be 8 bytes");
_Static_assert(sizeof(proto_ota_finalize_t) == 8U,  "OP_OTA_FINALIZE must be 8 bytes");
_Static_assert(sizeof(proto_ota_ack_t) == 28U,      "OP_OTA_ACK must be 28 bytes");

_Static_assert(offsetof(proto_telemetry_t, fsm_state) == 8U,            "fsm_state offset");
_Static_assert(offsetof(proto_telemetry_t, active_faults) == 12U,       "active_faults offset");
_Static_assert(offsetof(proto_telemetry_t, filtered_level_pct) == 20U,  "filtered_level_pct offset");
_Static_assert(offsetof(proto_telemetry_t, control_wcet_cycles) == 48U, "control_wcet_cycles offset");
_Static_assert(offsetof(proto_telemetry_t, stack_hwm_safety) == 68U,    "stack_hwm_safety offset");
_Static_assert(offsetof(proto_telemetry_t, pump_cycles) == 76U,         "pump_cycles offset");
_Static_assert(offsetof(proto_telemetry_t, anti_chatter_rem_s) == 92U,  "anti_chatter_rem_s offset");
_Static_assert(offsetof(proto_telemetry_t, flags) == 94U,               "flags offset");
_Static_assert(offsetof(proto_telemetry_t, control_loop_count) == 96U,  "control_loop_count offset");

_Static_assert(offsetof(proto_ota_begin_t, expected_sha256) == 8U,      "ota_begin sha256 offset");
_Static_assert(offsetof(proto_ota_begin_t, ver_major) == 40U,           "ota_begin ver_major offset");
_Static_assert(offsetof(proto_ota_ack_t, next_offset) == 4U,            "ota_ack next_offset offset");
_Static_assert(offsetof(proto_ota_ack_t, active_crc32) == 8U,           "ota_ack active_crc32 offset");
_Static_assert(offsetof(proto_ota_ack_t, ver_major) == 12U,             "ota_ack ver_major offset");
_Static_assert(offsetof(proto_ota_ack_t, rollback_count) == 16U,        "ota_ack rollback_count offset");
_Static_assert(offsetof(proto_ota_ack_t, active_sha256_prefix) == 20U,  "ota_ack sha256_prefix offset");

/* Decoded Frame Container */
typedef struct {
    proto_header_t header;
    uint8_t        payload[PROTO_MAX_PAYLOAD];
} proto_frame_t;

/* Streaming RX Parser State */
typedef struct {
    uint8_t  enc_buf[PROTO_MAX_ENCODED_FRAME];
    size_t   enc_len;
    bool     overflow;
    uint32_t rx_ok_frames;
    uint32_t rx_crc_errors;
} proto_rx_parser_t;

/* IEEE 802.3 CRC-32 (poly 0xEDB88320, matching Python zlib.crc32) */
uint32_t proto_crc32(const uint8_t *data, size_t len);

/* Standard COBS encode/decode (without trailing 0x00 delimiter) */
int proto_cobs_encode(const uint8_t *in, size_t in_len, uint8_t *out, size_t out_cap);
int proto_cobs_decode(const uint8_t *in, size_t in_len, uint8_t *out, size_t out_cap);

/* Build complete wire frame: [COBS(header + payload + crc32_le)][0x00] */
int proto_encode_frame(uint8_t opcode, uint8_t seq, const void *payload,
                       uint8_t payload_len, uint8_t *out_buf, size_t out_cap);

/* Streaming byte-by-byte RX parser */
void proto_rx_parser_init(proto_rx_parser_t *parser);
bool proto_rx_parser_feed(proto_rx_parser_t *parser, uint8_t byte, proto_frame_t *out_frame);

#ifdef __cplusplus
}
#endif

#endif /* PROTOCOL_H */
