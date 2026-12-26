# Industrial Tank Control & SIL SCADA — Interface Contract

This document is the single source of truth shared across all four tiers of the Software-in-the-Loop (SIL) SCADA system:
1. **Tier 1 — STM32F4 FreeRTOS Firmware (`firmware/`, `renode/`)**
2. **Tier 2 — 50 Hz Physics Plant & SIL Bridge (`plant/`)**
3. **Tier 3 — FastAPI SCADA Backend & PostgreSQL Historian (`backend/`)**
4. **Tier 4 — ISA-101 High-Performance HMI (`hmi/`)**

---

## 1. Process Parameters (`TK-101`)

| Parameter | Symbol / Tag | Value | Units |
|---|---|---|---|
| Tank Tag | `TK-101` | Cylindrical Vertical Vessel | — |
| Tank Max Volume | `V_max` | `1000.0` | L |
| Cross-Sectional Area | `A_tank` | `0.50` | m² |
| Tank Max Height | `H_max` | `2.00` | m |
| Fluid Density | `rho` | `1000.0` | kg/m³ |
| Gravity | `g` | `9.81` | m/s² |
| Max Hydrostatic Pressure | `PT-101` max | `19.62` | kPa |
| Inlet Pump Rated Flow | `P-101` (`Q_pump_max`) | `12.0` | L/s |
| Pump Inertia Constant | `tau_pump` | `1.2` | s |
| Drain Valve Discharge Coeff | `XV-101` (`C_d`) | `0.62` | — |
| Drain Valve Orifice Area | `A_valve` | `0.00206` | m² (`~8.0 L/s` at full head) |
| Default Level Setpoint | `SP` | `60.0` | % (`600 L`) |
| Default Low-Low Alarm | `LL` | `10.0` | % (`100 L`) |
| Default Low (Auto-Fill Start) | `L` | `30.0` | % (`300 L`) |
| Default High (Auto-Fill Stop / Drain) | `H` | `80.0` | % (`800 L`) |
| Default High-High Interlock | `HH` | `92.0` | % (`920 L`) |

---

## 2. STM32F407VG Hardware & Renode Mapping

- **MCU**: STM32F407VG (ARM Cortex-M4F, `-mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard`)
- **Clock**: `72,000,000 Hz` (`nvic.systickFrequency: 72000000`, `dwt.frequency: 72000000`)
- **Memory**: Flash `0x08000000` (1024 KB), SRAM `0x20000000` (128 KB)
- **USART2 (`0x40004400`, IRQ 38)**: Exposed by Renode on TCP `127.0.0.1:3456` via `emulation CreateServerSocketTerminal 3456 "uart2"`.
- **Renode Monitor**: TCP telnet/socket port `127.0.0.1:1234` (configurable via env/args).
- **GPIO Port D (`0x40020C00`)**:
  - `PD12`: `PUMP_RELAY` (1 = Pump ON, 0 = Pump OFF)
  - `PD13`: `VALVE_SOLENOID` (1 = Drain Valve OPEN, 0 = CLOSED)
  - `PD14`: `FAULT_LED` (1 = Fault Latched, 0 = Clear)
  - `PD15`: `HEARTBEAT_LED` (toggled by `vSafetyWatchdogTask`)
- **Hardware IWDG (`0x40003000`)**: Enabled and kicked (`0xAAAA`) by `vSafetyWatchdogTask` at 20 Hz only if all supervised tasks updated their heartbeat counters.
- **Cortex-M DWT (`0xE0001000`)**: `DWT->CYCCNT` enabled via `CoreDebug->DEMCR |= (1<<24)` and `DWT->CTRL |= 1`. Measures exact execution cycles and period jitter of `vControlLoopTask`.

---

## 3. Binary Wire Protocol (COBS + CRC-32 over USART2)

### Framing
1. Build raw packet: `[Header: 4 bytes][Payload: payload_len bytes][CRC32: 4 bytes LE]`.
2. `CRC32` is IEEE 802.3 CRC-32 (`0xEDB88320`, matching Python `zlib.crc32(header + payload) & 0xFFFFFFFF`).
3. Apply standard **COBS** (Consistent Overhead Byte Stuffing) to the entire raw packet (removing all `0x00` bytes).
4. Terminate every frame on the wire with a single `0x00` delimiter byte.
5. Receivers split stream on `0x00`, discard empty chunks, COBS-decode, verify `decoded_len >= 8`, verify `decoded[0] == 0x01` (protocol version), verify `decoded[2] == decoded_len - 8`, and verify `CRC32`. Any failure increments `rx_crc_errors` and drops the frame.

### Header (4 bytes, packed little-endian `<BBBB`)
| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `uint8` | `version` | Always `0x01` |
| 1 | `uint8` | `opcode` | Message opcode |
| 2 | `uint8` | `payload_len` | Payload length in bytes (`0..120`) |
| 3 | `uint8` | `seq` | Rolling sequence number (`0..255`) |

### Enums & Bitmasks

#### `FsmState` (`uint8`)
| Value | Name | Meaning |
|---|---|---|
| `0` | `INIT` | Booting, initializing filters and peripherals |
| `1` | `AUTO_IDLE` | Automatic mode, level within deadband, actuators idle |
| `2` | `AUTO_FILLING` | Automatic mode, filling tank (`P-101` ON, `XV-101` CLOSED) |
| `3` | `AUTO_DRAINING` | Automatic mode, draining tank (`P-101` OFF, `XV-101` OPEN) |
| `4` | `MANUAL_OVERRIDE` | Operator manual control of `P-101` and `XV-101` (safety interlocks still active!) |
| `5` | `FAULT_LATCHED` | Hard fault latched; Pump OFF, Valve CLOSED; requires explicit `CMD_ACK_AND_RESET` |

#### `FaultFlags` (`uint32` bitmask)
| Bit | Hex | Name | Trigger Condition |
|---|---|---|---|
| 0 | `0x0001` | `ERR_PUMP_DRY_RUN` | Pump ON > 8.0 s while `dLevel/dt < 0.05 L/s` |
| 1 | `0x0002` | `ERR_HIGH_HIGH_OVERFLOW` | `filtered_level_pct >= level_hh_pct` (default `92.0%`) |
| 2 | `0x0004` | `ERR_PIPE_LEAK` | Pump OFF & Valve CLOSED, `dLevel/dt < -0.10 L/s` for > 5.0 s |
| 3 | `0x0008` | `ERR_SENSOR_OUT_OF_RANGE` | `raw_level_pct < 0.0%` or `> 105.0%` for >= 3 consecutive samples (60 ms) |
| 4 | `0x0010` | `ERR_SENSOR_SLEW_RATE` | Sustained impossible slew (`|raw_level - prev_valid| > 40.0%` across >= 3 consecutive samples within 100 ms; 1-sample glitches are suppressed by median filter) |
| 5 | `0x0020` | `ERR_SENSOR_FROZEN` | Raw level variance `< 1e-4` over > 30.0 s while Pump ON |
| 6 | `0x0040` | `ERR_WATCHDOG_TIMEOUT` | Supervised task missed heartbeat deadline |
| 7 | `0x0080` | `ERR_COMMS_TIMEOUT` | No valid `OP_SENSOR_UPDATE` received for > 2.0 s |
| 8 | `0x0100` | `ERR_LOW_LOW_LEVEL` | `filtered_level_pct <= level_ll_pct` (default `10.0%`) |
| 9 | `0x0200` | `ERR_ESTOP` | Operator Emergency Stop asserted |

#### Interlock Constants (Firmware)
- **Dry-Run**: Pump ON > `8000 ms` with `dLevel/dt < 0.05 L/s` -> immediate pump OFF + latch `ERR_PUMP_DRY_RUN`.
- **Anti-Chatter Guard**: Minimum pump ON time = `15000 ms` (15 s) for normal operational stop, minimum pump OFF cooldown = `20000 ms` (20 s) before re-start. **Safety interlocks and E-Stop ALWAYS bypass min-ON time to stop the pump immediately!**
- **Silent Leak**: Pump OFF and Valve CLOSED, `dLevel/dt < -0.10 L/s` continuously for `> 5000 ms` -> latch `ERR_PIPE_LEAK`.
- **Sensor Frozen**: Variance `< 0.0001` for `> 30000 ms` while pump is ON -> immediate pump OFF + latch `ERR_SENSOR_FROZEN`.
- **Manual Reset**: Latched faults NEVER auto-clear. `CMD_ACK_AND_RESET` clears `latched_faults` and transitions to `AUTO_IDLE` ONLY if `active_faults == 0` (except `ERR_ESTOP` / `ERR_PUMP_DRY_RUN` / `ERR_PIPE_LEAK` / `ERR_SENSOR_FROZEN` which clear active state once condition ceases or upon reset check).

---

### Message Payloads (Little-Endian Packed)

#### `0x01` — `OP_SENSOR_UPDATE` (Plant -> STM32, 50 Hz, 24 bytes, `<IffffI`)
| Offset | Type | Field |
|---|---|---|
| 0 | `uint32` | `plant_time_ms` |
| 4 | `float` | `level_pct` |
| 8 | `float` | `inflow_lps` |
| 12 | `float` | `outflow_lps` |
| 16 | `float` | `pressure_kpa` |
| 20 | `uint32` | `plant_flags` (diagnostic only, `0`) |

#### `0x02` — `OP_TELEMETRY` (STM32 -> Plant/SCADA, 10 Hz + on-change, 100 bytes, `<IIBBBBIIfffffffIIIIIHHHHIIIIHHI`)
| Offset | Type | Field |
|---|---|---|
| 0 | `uint32` | `mcu_uptime_ms` |
| 4 | `uint32` | `last_plant_time_ms` |
| 8 | `uint8` | `fsm_state` |
| 9 | `uint8` | `pump_cmd` (0/1, mirrors PD12) |
| 10 | `uint8` | `valve_cmd` (0/1, mirrors PD13) |
| 11 | `uint8` | `control_mode` (0=AUTO, 1=MANUAL) |
| 12 | `uint32` | `active_faults` |
| 16 | `uint32` | `latched_faults` |
| 20 | `float` | `filtered_level_pct` |
| 24 | `float` | `raw_level_pct` |
| 28 | `float` | `dlevel_dt_lps` |
| 32 | `float` | `inflow_lps` |
| 36 | `float` | `outflow_lps` |
| 40 | `float` | `pressure_kpa` |
| 44 | `float` | `setpoint_pct` |
| 48 | `uint32` | `control_wcet_cycles` |
| 52 | `uint32` | `control_last_cycles` |
| 56 | `uint32` | `control_max_jitter_us` |
| 60 | `uint32` | `rx_ok_frames` |
| 64 | `uint32` | `rx_crc_errors` |
| 68 | `uint16` | `stack_hwm_safety` (words) |
| 70 | `uint16` | `stack_hwm_control` (words) |
| 72 | `uint16` | `stack_hwm_filter` (words) |
| 74 | `uint16` | `stack_hwm_comms` (words) |
| 76 | `uint32` | `pump_cycles` |
| 80 | `uint32` | `pump_runtime_s` |
| 84 | `uint32` | `valve_cycles` |
| 88 | `uint32` | `valve_runtime_s` |
| 92 | `uint16` | `anti_chatter_rem_s` |
| 94 | `uint16` | `flags` (bit 0: `iwdg_ok`, bit 1: `spike_filtered_latch`, bit 2: `anti_chatter_active`) |
| 96 | `uint32` | `control_loop_count` |

#### `0x03` — `OP_CMD` (SCADA/Plant -> STM32, 12 bytes, `<BBHfI`)
| Offset | Type | Field |
|---|---|---|
| 0 | `uint8` | `cmd_type` (1=SET_MODE, 2=MANUAL_PUMP, 3=MANUAL_VALVE, 4=SET_SETPOINT, 5=SET_THRESHOLDS, 6=ACK_AND_RESET, 7=EMERGENCY_STOP, 8=RESET_BENCHMARK_STATS) |
| 1 | `uint8` | `param_u8` |
| 2 | `uint16` | `reserved` |
| 4 | `float` | `param_f32` |
| 8 | `uint32` | `cmd_id` |

#### `0x04` — `OP_CMD_ACK` (STM32 -> Plant/SCADA, 8 bytes, `<IBBBB`)
| Offset | Type | Field |
|---|---|---|
| 0 | `uint32` | `cmd_id` |
| 4 | `uint8` | `cmd_type` |
| 5 | `uint8` | `status` (0=OK, 1=WRONG_MODE, 2=FAULT_LATCHED, 3=ANTI_CHATTER, 4=INTERLOCK, 5=INVALID_PARAM, 6=FAULT_STILL_ACTIVE) |
| 6 | `uint8` | `fsm_state` |
| 7 | `uint8` | `reserved` |

#### `0x05` — `OP_PING` / `0x06` — `OP_PONG` (4 bytes, `<I`)
- Echoes `uint32_t token` immediately from `vCommsTask`.

---

## 4. Service Endpoints & JSON Payloads

### Tier 2: Plant & SIL Bridge (`http://127.0.0.1:8001`)
- `GET /health`: `{status, renode_connected, sim_time_s, tick_hz, active_faults, protocol_stats}`
- `GET /state`: `{plant: {...}, telemetry: {...}, active_faults: {...}, protocol_stats: {...}}`
- `POST /command`: `{cmd_type: int, param_u8: int, param_f32: float}` -> `{ok: bool, ack_status: int, ack_status_name: str, fsm_state: str, cmd_id: int}`
- `POST /faults/dry-supply`: `{enabled: bool}`
- `POST /faults/pipe-burst`: `{rate_lps: float}`
- `POST /faults/sensor-freeze`: `{enabled: bool}`
- `POST /faults/sensor-spike`: `{enabled: bool, magnitude_pct?: float, duration_ms?: int, persistent?: bool}`
- `POST /faults/uart-corruption`: `{drop_rate: float, bit_flip_rate: float}`
- `POST /faults/clear`: `{}`
- `POST /reset-plant`: `{initial_level_pct?: float}`

### Tier 2 -> Tier 3 Ingestion (`POST http://127.0.0.1:8000/api/internal/ingest` & `WS ws://127.0.0.1:8000/ws/ingest`)
```json
{
  "timestamp_utc": "2026-12-24T23:55:00.123456Z",
  "plant_ingest_monotonic_ms": 123456.78,
  "plant_time_ms": 50200,
  "mcu_uptime_ms": 50180,
  "fsm_state": "AUTO_FILLING",
  "control_mode": "AUTO",
  "pump_cmd": true,
  "valve_cmd": false,
  "pump_actual_flow_lps": 11.4,
  "level_pct": 48.2,
  "raw_level_pct": 48.35,
  "volume_l": 482.0,
  "dlevel_dt_lps": 11.35,
  "inflow_lps": 11.4,
  "outflow_lps": 0.0,
  "pressure_kpa": 9.45,
  "setpoint_pct": 60.0,
  "thresholds": {"ll": 10.0, "l": 30.0, "h": 80.0, "hh": 92.0},
  "active_faults": [],
  "latched_faults": [],
  "active_fault_mask": 0,
  "latched_fault_mask": 0,
  "pump_cycles": 3,
  "pump_runtime_s": 142,
  "valve_cycles": 1,
  "valve_runtime_s": 40,
  "anti_chatter_rem_s": 0,
  "diagnostics": {
    "control_wcet_cycles": 3420,
    "control_last_cycles": 2890,
    "control_wcet_us": 47.5,
    "control_max_jitter_us": 12,
    "control_loop_count": 501,
    "rx_ok_frames": 2505,
    "rx_crc_errors": 0,
    "host_rx_ok_frames": 501,
    "host_rx_crc_errors": 0,
    "stack_hwm_safety": 312,
    "stack_hwm_control": 298,
    "stack_hwm_filter": 340,
    "stack_hwm_comms": 276,
    "iwdg_ok": true,
    "renode_connected": true
  },
  "injected_faults": {
    "dry_supply": false,
    "pipe_burst_lps": 0.0,
    "sensor_freeze": false,
    "sensor_spike": false,
    "uart_drop_rate": 0.0,
    "uart_bit_flip_rate": 0.0
  }
}
```

### Tier 3: SCADA Backend (`http://127.0.0.1:8000`)
- **Database**: `postgresql+asyncpg://scada@127.0.0.1:5432/tank_scada`
- **Auth**:
  - `POST /api/auth/login` -> `{access_token, token_type, username, role}`
  - Seeded accounts: `operator` / `scada123` (`OPERATOR`), `engineer` / `eng123` (`ENGINEER`), `viewer` / `view123` (`VIEWER`).
- **Realtime Stream**: `ws://127.0.0.1:8000/ws/telemetry` emits at 10 Hz:
  ```json
  {
    "type": "telemetry",
    "server_ts_ms": 1735084500123.4,
    "telemetry": { "...same schema as ingest..." },
    "alarms": [ { "id": 1, "code": "ERR_PUMP_DRY_RUN", "priority": "CRITICAL", "state": "UNACK_ACTIVE", "message": "...", "raised_at": "...", "acked_at": null, "acked_by": null, "cleared_at": null, "shelved_until": null } ],
    "historian": { "db_connected": true, "buffered_rows": 0, "total_ingested": 1200, "total_flushed": 1200, "dropped_rows": 0 }
  }
  ```
- **Commands**:
  - `POST /api/commands/mode` `{mode: "AUTO"|"MANUAL"}`
  - `POST /api/commands/pump` `{action: "START"|"STOP", confirmed: true}`
  - `POST /api/commands/valve` `{action: "OPEN"|"CLOSE", confirmed: true}`
  - `POST /api/commands/setpoint` `{setpoint_pct: float}`
  - `POST /api/commands/thresholds` `{ll?: float, l?: float, h?: float, hh?: float}`
  - `POST /api/commands/reset-fault` `{reason?: string}`
  - `POST /api/commands/estop` `{reason?: string}`
- **Alarms (ISA-18.2)**:
  - `GET /api/alarms`
  - `POST /api/alarms/{id}/ack` `{note?: string}`
  - `POST /api/alarms/{id}/shelve` `{duration_minutes: int, reason: string}`
  - `POST /api/alarms/{id}/unshelve`
- **Historian & Audit**:
  - `GET /api/historian/trends?window_s=300&max_points=600`
  - `GET /api/historian/export.csv?window_s=3600`
  - `GET /api/historian/status`
  - `GET /api/audit?limit=100`
- **Diagnostics & SIL Fault Proxy**:
  - `GET /api/diagnostics`
  - `GET /api/sil/faults`
  - `POST /api/sil/faults/dry-supply` `{enabled: bool}`
  - `POST /api/sil/faults/pipe-burst` `{rate_lps: float}`
  - `POST /api/sil/faults/sensor-freeze` `{enabled: bool}`
  - `POST /api/sil/faults/sensor-spike` `{enabled: bool, magnitude_pct?: float, duration_ms?: int, persistent?: bool}`
  - `POST /api/sil/faults/uart-corruption` `{drop_rate: float, bit_flip_rate: float}`
  - `POST /api/sil/faults/clear` `{}`
  - `POST /api/sil/reset-plant` `{initial_level_pct?: float}`

---

## 5. Over-The-Air (OTA) Firmware Update Contract

All existing binary wire opcodes (`0x01`–`0x06`, including 100-byte `OP_TELEMETRY`) remain **100% unchanged**. OTA uses the exact same COBS + IEEE 802.3 CRC-32 framing over USART2 (`version = 0x01`, `MAX_PAYLOAD_LEN = 120`).

### 5.1 STM32F407VG Dual-Slot Flash Partition Map (1024 KB Flash)

| Sector | Base Address | Size | Role |
|---|---|---|---|
| Sector 0 | `0x08000000` | `16 KB` | Immutable Bootloader (`stm32f407vg_boot.ld` — NEVER erased by OTA) |
| Sector 1 | `0x08004000` | `16 KB` | OTA Boot Control Metadata (`ota_meta_t`, magic `0x4F544131`, CRC-32 protected) |
| Sector 5 | `0x08020000` | `128 KB` | Active Application Slot (`stm32f407vg_app.ld`, `SCB->VTOR = 0x08020000`) |
| Sector 6 | `0x08040000` | `128 KB` | OTA Staging Slot (written incrementally while live app executes from Sector 5) |
| Sector 7 | `0x08060000` | `128 KB` | Rollback Backup Slot (bootloader copies Sector 5 -> Sector 7 before install) |

- **Max Application Image Size**: `OTA_SLOT_MAX_SIZE = 131072` bytes (`128 KB`).
- **ARM Cortex-M4 Vector Table Sanity Rules** (checked by both SCADA Backend and STM32F4 Bootloader/OTA Manager):
  - `256 <= image_size <= 131072` bytes
  - Word 0 (`initial_sp`): `0x20000000 <= initial_sp <= 0x20020000` and `(initial_sp & 0x3) == 0`
  - Word 1 (`reset_handler`): `(reset_handler & 1) == 1` (Thumb bit set) and `0x08020000 <= (reset_handler & ~1) < 0x08040000`

### 5.2 OTA Enums

#### `OtaStatus` (`uint8`)
| Value | Name | Meaning |
|---|---|---|
| `0` | `OTA_OK` | Command accepted / verified |
| `1` | `OTA_ERR_BUSY` | OTA session already in progress |
| `2` | `OTA_ERR_TOO_LARGE` | `total_size == 0` or `> 131072` bytes (128 KB slot limit) |
| `3` | `OTA_ERR_BAD_OFFSET` | Chunk offset out of sequence, unaligned, or exceeds `total_size` |
| `4` | `OTA_ERR_FLASH_ERASE` | STM32F4 Flash sector erase failed |
| `5` | `OTA_ERR_FLASH_WRITE` | STM32F4 Flash program or readback verification failed |
| `6` | `OTA_ERR_CRC_MISMATCH` | Computed CRC-32 does not match `expected_crc32` |
| `7` | `OTA_ERR_SHA256_MISMATCH` | Computed SHA-256 does not match `expected_sha256` |
| `8` | `OTA_ERR_INVALID_IMAGE` | Invalid ARM Cortex-M4 vector table (`SP` or `Reset_Handler`) |
| `9` | `OTA_ERR_UNSAFE_STATE` | Industrial safety gate blocked reboot (`pump_cmd` or `valve_cmd` active) |
| `10` | `OTA_ERR_NO_SESSION` | `OP_OTA_CHUNK` or `OP_OTA_FINALIZE` received with no active session |

#### `OtaState` (`uint8`)
| Value | C Name | JSON Name | Meaning |
|---|---|---|---|
| `0` | `OTA_STATE_IDLE` | `"IDLE"` | Fresh boot / no OTA session active |
| `1` | `OTA_STATE_RECEIVING` | `"RECEIVING"` | Sector 6 erased; receiving chunks into Staging Slot |
| `2` | `OTA_STATE_READY` | `"READY"` | Staging Slot verified (CRC-32 + SHA-256 + vector table), staged only |
| `3` | `OTA_STATE_PENDING_INSTALL` | `"PENDING_INSTALL"` | Metadata committed; bootloader will install Sector 6 -> Sector 5 on reset |
| `4` | `OTA_STATE_PENDING_CONFIRM` | `"PENDING_CONFIRM"` | New firmware booted in Sector 5; awaiting `ota_manager_confirm_boot()` |
| `5` | `OTA_STATE_CONFIRMED` | `"CONFIRMED"` | Running firmware passed self-test and is confirmed healthy |
| `6` | `OTA_STATE_ROLLED_BACK` | `"ROLLED_BACK"` | Failed >3 boot attempts; bootloader restored previous firmware from Sector 7 |

### 5.3 Binary Wire Payloads (Little-Endian Packed, Fits Inside 120-Byte Max Payload)

#### `0x10` — `OP_OTA_BEGIN` (Host -> STM32, 44 bytes, Python `<II32sBBBB`)
`_Static_assert(sizeof(proto_ota_begin_t) == 44U)`
| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `uint32` | `total_size` | Total firmware `.bin` length (`1..131072` bytes) |
| 4 | `uint32` | `expected_crc32` | IEEE 802.3 CRC-32 of entire `.bin` |
| 8 | `uint8[32]` | `expected_sha256` | FIPS 180-4 SHA-256 digest of entire `.bin` |
| 40 | `uint8` | `ver_major` | Target semantic version major (`0..255`) |
| 41 | `uint8` | `ver_minor` | Target semantic version minor (`0..255`) |
| 42 | `uint8` | `ver_patch` | Target semantic version patch (`0..255`) |
| 43 | `uint8` | `flags` | Reserved (`0`) |

- STM32 validates `total_size <= 131072`, erases Sector 6 (`0x08040000`), initializes staging session (`next_offset = 0`, `ota_state = OTA_STATE_RECEIVING`), and replies with `OP_OTA_ACK(req_opcode=0x10)`.
- **Idempotency**: If `OP_OTA_BEGIN` arrives again with identical `(total_size, expected_crc32, expected_sha256)` while `ota_state == OTA_STATE_RECEIVING` and `next_offset == 0` (lost BEGIN ACK), STM32 replies `OTA_OK` without failing `OTA_ERR_BUSY`.

#### `0x11` — `OP_OTA_CHUNK` (Host -> STM32, `8 + chunk_len` bytes, max 104 bytes, Header `<IHH` + `data`)
`_Static_assert(sizeof(proto_ota_chunk_hdr_t) == 8U)` (`OTA_CHUNK_MAX_DATA = 96U`, max wire payload = `104U <= 120U`)
| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `uint32` | `offset` | Byte offset into Sector 6 Staging Slot (4-byte aligned) |
| 4 | `uint16` | `chunk_len` | Number of data bytes (`1..96`; must equal `payload_len - 8`; 4-byte aligned except final chunk) |
| 6 | `uint16` | `chunk_seq` | 0-based chunk sequence counter |
| 8 | `uint8[chunk_len]` | `data` | Raw firmware bytes (if final chunk is not 4-byte aligned, MCU pads trailing bytes with `0xFF` when programming 32-bit Flash words) |

- **Idempotency & Retransmission**:
  - If `offset == expected_next_offset`: program Sector 6 at `offset`, advance `expected_next_offset += chunk_len`, reply `OP_OTA_ACK(req_opcode=0x11, status=OTA_OK, next_offset=expected_next_offset)`.
  - If `offset < expected_next_offset` and `offset + chunk_len <= expected_next_offset` (retransmitted chunk after lost `OP_OTA_ACK`): do NOT rewrite Flash; reply `OP_OTA_ACK(req_opcode=0x11, status=OTA_OK, next_offset=expected_next_offset)`.
  - Otherwise: reply `OP_OTA_ACK(req_opcode=0x11, status=OTA_ERR_BAD_OFFSET, next_offset=expected_next_offset)` so host resynchronizes.

#### `0x12` — `OP_OTA_FINALIZE` (Host -> STM32, 8 bytes, Python `<IBBBB`)
`_Static_assert(sizeof(proto_ota_finalize_t) == 8U)`
| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `uint32` | `expected_crc32` | Must match `OP_OTA_BEGIN.expected_crc32` and Sector 6 CRC-32 |
| 4 | `uint8` | `apply_now` | `0` = verify & keep staged (`OTA_STATE_READY`); `1` = verify, mark `OTA_STATE_PENDING_INSTALL`, flush `OP_OTA_ACK(OK)`, and execute `NVIC_SystemReset()` if safe |
| 5 | `uint8[3]` | `reserved` | Reserved (`0, 0, 0`) |

- STM32 verifies full staged length (`bytes_received == total_size`), full Sector 6 CRC-32, full Sector 6 SHA-256, and ARM Cortex-M4 vector table (`SP` & `Reset_Handler`).
- **Industrial Safety Interlock Gate**: When `apply_now == 1`, STM32 verifies actuators are stopped (`!pump_cmd && !valve_cmd`). If unsafe, it keeps the verified image staged (`OTA_STATE_READY`) and replies `OP_OTA_ACK(req_opcode=0x12, status=OTA_ERR_UNSAFE_STATE)` **without rebooting**. Subsequent `OP_OTA_FINALIZE(apply_now=1)` is accepted once actuators are safe!
- When `apply_now == 1` and safe, STM32 writes `OTA_STATE_PENDING_INSTALL` into Sector 1 metadata, transmits `OP_OTA_ACK(req_opcode=0x12, status=OTA_OK, ota_state=OTA_STATE_PENDING_INSTALL)`, waits for USART2 TX flush (`TC` flag), and executes `NVIC_SystemReset()`.

#### `0x13` — `OP_OTA_ACK` (STM32 -> Host, 28 bytes, Python `<BBBBIIBBBBHH8s`)
`_Static_assert(sizeof(proto_ota_ack_t) == 28U)` (all 32-bit and 16-bit fields naturally aligned)
| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `uint8` | `req_opcode` | Request opcode being acknowledged (`0x10`, `0x11`, `0x12`, `0x14`, or `0x15`) |
| 1 | `uint8` | `status` | `OtaStatus` (`0..10`) |
| 2 | `uint8` | `ota_state` | Current `OtaState` (`0..6`) |
| 3 | `uint8` | `reserved` | Reserved (`0`) |
| 4 | `uint32` | `next_offset` | Next expected staging byte offset (or staged bytes count) |
| 8 | `uint32` | `active_crc32` | CRC-32 of currently running Active Slot image |
| 12 | `uint8` | `ver_major` | Running firmware major version |
| 13 | `uint8` | `ver_minor` | Running firmware minor version |
| 14 | `uint8` | `ver_patch` | Running firmware patch version |
| 15 | `uint8` | `boot_attempts` | Current bootloader boot attempts counter (`0..3+`) |
| 16 | `uint16` | `rollback_count` | Cumulative bootloader automatic rollback counter |
| 18 | `uint16` | `reserved2` | Reserved (`0`) |
| 20 | `uint8[8]` | `active_sha256_prefix` | First 8 bytes of running Active Slot SHA-256 digest |

#### `0x14` — `OP_OTA_QUERY` (Host -> STM32, 0 bytes payload)
- `payload_len = 0`. STM32 replies immediately with `OP_OTA_ACK(req_opcode=0x14, status=OTA_OK)` reporting running version, `ota_state`, `active_crc32`, `active_sha256_prefix`, `boot_attempts`, and `rollback_count`.

#### `0x15` — `OP_OTA_ABORT` (Host -> STM32, 0 bytes payload)
- `payload_len = 0`. Cancels any in-progress OTA staging session without modifying Sector 5 Active Slot, restores prior non-staging state, and replies with `OP_OTA_ACK(req_opcode=0x15, status=OTA_OK)`.

### 5.4 Tier 2 Plant & SIL Bridge OTA Endpoints (`http://127.0.0.1:8001`)

- `GET /ota/status?query_mcu=true`: Queries STM32F4 via `OP_OTA_QUERY` when idle (default `query_mcu=true`) and returns `OtaProgress`:
  ```json
  {
    "in_progress": false,
    "phase": "IDLE",
    "bytes_sent": 0,
    "total_bytes": 0,
    "percent": 0.0,
    "chunks_sent": 0,
    "total_chunks": 0,
    "retries": 0,
    "target_version": null,
    "active_version": "1.0.0",
    "active_crc32": 305419896,
    "active_crc32_hex": "0x12345678",
    "active_sha256_prefix": "a1b2c3d4e5f60708",
    "ota_state": "CONFIRMED",
    "ota_state_code": 5,
    "boot_attempts": 0,
    "rollback_count": 0,
    "error": null,
    "elapsed_s": 0.0,
    "reboot_transition_s": null,
    "mcu_online": true
  }
  ```
  - `phase` values: `"IDLE" | "ERASING" | "TRANSFERRING" | "VERIFYING" | "REBOOTING" | "COMPLETE" | "FAILED" | "ABORTED"`.
- `POST /ota/flash`:
  - Accepts `application/json`: `{"firmware_b64": "<base64>", "version": "1.1.0", "apply_now": true, "wait": false}`
  - Or `application/octet-stream` raw binary body with query params `?version=1.1.0&apply_now=true&wait=false`
  - Returns `{"ok": true, "started": true, "status": { ...OtaProgress... }}` (HTTP `409` if already in progress, `400` on invalid binary/version, `503` if Renode UART disconnected).
- `POST /ota/abort`: Aborts active OTA transfer, sends `OP_OTA_ABORT`, returns `{"ok": true, "status": { ...OtaProgress... }}`.

### 5.5 Tier 3 SCADA Backend OTA Endpoints (`http://127.0.0.1:8000`) & WebSocket Extension

- `GET /api/ota/status`: Returns live MCU firmware/bootloader status, active transfer progress, safety gate, flash partition map, and discovered pre-built `.bin` releases in `firmware/build/releases/`:
  ```json
  {
    "in_progress": false,
    "phase": "IDLE",
    "bytes_sent": 0,
    "total_bytes": 0,
    "percent": 0.0,
    "chunks_sent": 0,
    "total_chunks": 0,
    "retries": 0,
    "target_version": null,
    "active_version": "1.0.0",
    "active_crc32": 305419896,
    "active_crc32_hex": "0x12345678",
    "active_sha256_prefix": "a1b2c3d4e5f60708",
    "ota_state": "CONFIRMED",
    "ota_state_code": 5,
    "boot_attempts": 0,
    "rollback_count": 0,
    "error": null,
    "elapsed_s": 0.0,
    "reboot_transition_s": null,
    "mcu_online": true,
    "plant_reachable": true,
    "safe_to_apply": true,
    "safety_reason": "SAFE TO APPLY (P-101 OFF, XV-101 CLOSED, FSM=AUTO_IDLE)",
    "flash_layout": {
      "bootloader": "Sector 0 @ 0x08000000 (16 KB)",
      "metadata": "Sector 1 @ 0x08004000 (16 KB)",
      "active_slot": "Sector 5 @ 0x08020000 (128 KB)",
      "staging_slot": "Sector 6 @ 0x08040000 (128 KB)",
      "backup_slot": "Sector 7 @ 0x08060000 (128 KB)"
    },
    "releases": [
      {
        "name": "tank_controller_v1.0.0.bin",
        "filename": "tank_controller_v1.0.0.bin",
        "version": "1.0.0",
        "size_bytes": 28416,
        "size_kb": 27.75,
        "crc32": 305419896,
        "crc32_hex": "0x12345678",
        "sha256": "a1b2c3d4e5f60708...",
        "sha256_prefix": "a1b2c3d4e5f60708",
        "valid_vector_table": true,
        "is_test_rollback": false
      }
    ]
  }
  ```
  - `safe_to_apply` is `true` iff `!pump_cmd && !valve_cmd && fsm_state in ("AUTO_IDLE", "FAULT_LATCHED")`.
- `POST /api/ota/upload` (RBAC: `OPERATOR` or `ENGINEER`, `multipart/form-data`):
  - Fields: `file` (`.bin`), `version` (string, e.g. `"1.2.0"`), `apply_now` (bool, default `true`), `confirmed` (bool, required `true` else HTTP `400`).
  - Validates `256 <= size <= 131072` bytes and ARM Cortex-M4 vector table sanity, forwards to `POST {PLANT_URL}/ota/flash`, records `OTA_UPLOAD_START` in `audit_logs`.
  - Response: `{"ok": true, "filename": str, "version": str, "size_bytes": int, "crc32_hex": str, "sha256_prefix": str, "apply_now": bool, "status": {...OtaProgress...}, "audit_id": int}`.
- `POST /api/ota/flash-release` (RBAC: `OPERATOR` or `ENGINEER`, `application/json`):
  - Request: `{"release_name": "tank_controller_v1.1.0.bin", "confirmed": true, "apply_now": true}`.
  - Requires `confirmed: true` (else HTTP `400`). Validates release binary (`<= 128 KB` + ARM vector table sanity), forwards to `POST {PLANT_URL}/ota/flash`, records `OTA_FLASH_RELEASE` in `audit_logs`.
  - Response: `{"ok": true, "release_name": str, "version": str, "size_bytes": int, "crc32_hex": str, "sha256_prefix": str, "apply_now": bool, "status": {...OtaProgress...}, "audit_id": int}`.
- `POST /api/ota/abort` (RBAC: `OPERATOR` or `ENGINEER`):
  - Forwards to `POST {PLANT_URL}/ota/abort`, records `OTA_ABORT` in `audit_logs`.
  - Response: `{"ok": true, "status": {...OtaProgress...}, "audit_id": int}`.
- **WebSocket `/ws/telemetry` Non-Breaking Extension**:
  - Top-level optional `"ota"` object emitted alongside `"telemetry"`, `"alarms"`, and `"historian"`:
    ```json
    "ota": {
      "in_progress": false,
      "phase": "IDLE",
      "percent": 0.0,
      "bytes_sent": 0,
      "total_bytes": 0,
      "chunks_sent": 0,
      "total_chunks": 0,
      "retries": 0,
      "active_version": "1.0.0",
      "target_version": null,
      "ota_state": "CONFIRMED",
      "boot_attempts": 0,
      "rollback_count": 0,
      "safe_to_apply": true,
      "error": null
    }
    ```

