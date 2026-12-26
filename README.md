# Industrial Tank SCADA SIL System

This project implements a four-tier software-in-the-loop control and SCADA system for vertical storage tank `TK-101`. Bare-metal C11 firmware runs with FreeRTOS v11.1.0 on an STM32F407VG microcontroller inside Renode v1.17.1 (with prebuilt binaries in `firmware/build/`). A Python physics plant drives the controller over binary UART at 50 Hz. Live telemetry flows to a FastAPI backend, PostgreSQL 16 / SQLite WAL historian, and Classic Bench React HMI. The stack supports real-time SIL fault injection, ISA-18.2 alarm handling, RBAC command auditing, and dual-slot wireless OTA updates with automatic rollback.

![Figure 1: Process dashboard](docs/screenshots/fig01_process_dashboard.png)
*Figure 1: Process dashboard*

See [docs/INTERFACE_CONTRACT.md][contract] for wire and API contracts, and [BENCHMARK_REPORT.md][bench] for full benchmark logs.

## Architecture

```text
+------------------------------------------------------------------------------+
| TIER 4: Classic Bench HMI                                    Port 5173       |
| React 19, TypeScript, Vite 8, hand-coded SVG P&ID, 7-seg meters, STM32 PCB   |
+--------------------------------------+---------------------------------------+
                                       |
                  HTTP /api/* and WS /ws/telemetry
                                       |
                                       v
+------------------------------------------------------------------------------+
| TIER 3: FastAPI SCADA Backend                Port 8010 (Win) / 8000 (Linux)  |
| ISA-18.2 Alarm Engine, JWT/RBAC, Audit Log, OTA Manager                      |
| Local SQLite WAL Spool <---> PostgreSQL 16 tank_scada on Port 5432           |
+----------------------+-------------------------------+-----------------------+
                       |                               |
  WS /ws/ingest or HTTP /api/internal/ingest    REST control and faults
                       ^                               |
                       |                               v
+------------------------------------------------------------------------------+
| TIER 2: Physics Plant, Fault Injector, and OTA Streamer      Port 8001       |
| 50 Hz RK2 Heun TK-101 solver, P-101, XV-101, LT-101, PT-101, ARQ OTA client  |
+--------------------------------------+---------------------------------------+
                                       |
         Raw TCP USART2 127.0.0.1:3456, 115200 8N1, COBS + CRC-32
                                       |
                                       v
+------------------------------------------------------------------------------+
| TIER 1: STM32F407VG Firmware in Renode v1.17.1       Monitor Port 1234       |
| Sector 0 Bootloader -> Sector 5 App, Sector 6 Staging, Sector 7 Rollback     |
| FreeRTOS v11.1.0: SafetyWDG 20 Hz, Control 10 Hz, Filter 50 Hz, Comms IRQ    |
| GPIO: PD12 Pump, PD13 Valve, PD14 Fault LED, PD15 Heartbeat LED              |
+------------------------------------------------------------------------------+
```

## Measured Benchmarks and Optimization Results

All numbers below come from headless runs against Renode v1.17.1 and PostgreSQL 16.16. Full logs live in [BENCHMARK_REPORT.md][bench].

### Firmware Optimization Before vs After

| Metric | Pre-Opt Baseline | Phase 1 Pre-OTA | Phase 2 Opt + OTA | Change vs Baseline |
|---|---:|---:|---:|---:|
| `vControlLoopTask` WCET, 10,000+ cycles | `2,233 cyc`, `31.014 us` | `687 to 768 cyc`, `9.54 to 10.67 us` | `692 cyc`, `9.611 us` | `-69.01%`, `3.23x` faster |
| `vControlLoopTask` steady-state cycles | `2,210 cyc`, `30.694 us` | `645 cyc`, `8.958 us` | `645 cyc`, `8.958 us` | `-70.81%`, `3.43x` faster |
| 100 ms period CPU budget | `0.03101%` | `0.00954%` | `0.00961%` | `-69.0%` |
| Max period jitter via `DWT->CYCCNT` | `1 us` | `1 to 2 us` | `1 us` | No regression with `__WFI` |
| App Flash, `.text` + `.data` | `21,956 B`, `21.44 KB` | `21,076 B` | `26,132 B`, `19.94%` of S5 | `+4,176 B` with SHA-256 + OTA |
| Bootloader Flash, Sector 0 | N/A | N/A | `3,388 B`, `20.68%` of S0 | Immutable dual-slot loader |
| App SRAM, `.data` + `.bss` | `40,256 B`, `30.713%` | `23,656 B` | `23,984 B`, `18.298%` | `-16,272 B`, `-40.42%` |
| FreeRTOS `ucHeap` via `heap_4` | `32,768 B`, `32 KB` | `16,384 B`, `16 KB` | `16,384 B`, `16 KB` | `-16,384 B`, `-50.0%` |
| Task stacks, Safety/Ctrl/Filt/Comms | `512/512/512/768 W` | `256/256/256/576 W` | `256/256/256/576 W` | `>= 65.80%` free headroom |
| Soft-double and slow math symbols | `10` | `0` | `0` | `100%` eliminated |
| CRC-32 LUT in `.rodata` | `1,024 B`, 256 entries | `64 B`, 16 entries | `64 B`, 16 entries | `-960 B` Flash |

Application Flash consists of `26,116 B` `.text` and `16 B` `.data`, equal to `2.492%` of total 1024 KB Flash. The compiled `.bin` image is `26,140 B` with 8 B alignment padding. Application SRAM uses `16 B` `.data` and `23,968 B` `.bss`. Subtracting the `16,384 B` FreeRTOS heap gives `7,600 B` of static non-heap SRAM. The Sector 0 bootloader uses `0 B` `.data` and `4,096 B` `.bss` stack. Disassembly confirms `31` `vfma.f32`, `2` `vsqrt.f32`, and `1` `wfi` instructions with zero soft-double symbols.

### Six Verified Benchmark Categories

| Category | Scope | Status | Measured Results |
|---|---|---|---|
| 1. Footprint and HWM | Flash, SRAM, task stacks | PASS | Bootloader `3,388 B` Flash, App `26,132 B` Flash and `23,984 B` SRAM. Task free HWM: `177/256`, `181/256`, `181/256`, `379/576 W`. |
| 2. Real-Time Determinism | `10,004` post-reset DWT cycles | PASS | `1,000.42 s` sim time across fill, drain, and idle. WCET `692 cyc` / `9.611 us`, steady `645 cyc` / `8.958 us`, max jitter `1 us`, `0` CRC errors, `iwdg_ok` true. |
| 3. Safety Response on GPIO | Renode `PD12`, `PD14`, `GPIOD->ODR` | PASS | HH overflow `279.9 ms` total, `8.0 ms` filtered to `PD12` LOW. Dry-run `7,998.0 ms` total, `0.0 ms` post-guard. Pipe leak `4,937.9 ms` total, `13.7 ms` post-guard. Sustained sensor fault `55.9 ms` total. |
| 4. Comms Integrity | `10%` drop + `5%` bit-flip | PASS | `500` frames at `50 Hz` over `10.0 s`. `52` drops, `19` bit flips, `434` accepted, `21` CRC rejected, `0` corrupted accepted. Recovery `37.18 ms`, median ping RTT `18.68 ms`. |
| 5. SCADA and Historian | Glass latency + `60 s` PG outage | PASS | `200` WS frames at `9.79 Hz`: p50 `2.23 ms`, p95 `3.02 ms`, p99 `15.70 ms`. Ping p50 `18.69 ms`, auth command p50 `25.77 ms`. Real `60.01 s` PG 16 outage: `601` peak spooled rows, `0.433 s` drain, `830/830` rows in `psql`, `0` dropped. |
| 6. Wireless OTA and Rollback | Real-Flash dual-slot E2E | PASS | `6/6` tests in `166.31 s`. Noisy-UART `v1.0.0` to `v1.1.0` in `38.61 s` with `35` ARQ retries and `0.31 s` Flash swap. Unsafe-state gate, CRC/SHA-256 rejection, and 3-attempt Sector 7 rollback in `0.32 s`. |

## Tier 1 Firmware and Safety Controller

The controller targets an STM32F407VG ARM Cortex-M4F with `fpv4-sp-d16` single-precision hardware floating point. Firmware uses C11 with `CMAKE_C_EXTENSIONS OFF` and FreeRTOS-Kernel v11.1.0 with `heap_4.c` and the `ARM_CM4F` port. Prebuilt ELF and BIN images live in `firmware/build/` so Renode can boot immediately without a cross-compiler.

### Hardware, Memory, and Compiler Flags

- System clock runs at `72 MHz` with a `1 ms` SysTick at `1000 Hz` and `DWT->CYCCNT` at `72 cyc/us`.
- Physical memory is `1024 KB` Flash at `0x08000000` and `128 KB` SRAM at `0x20000000`.
- `stm32f407vg_boot.ld` maps Sector 0 at `0x08000000`, `16 KB`, with a `4 KB` stack.
- `stm32f407vg_app.ld` maps Sector 5 at `0x08020000`, `128 KB`, with `1 KB` C-lib heap and `2 KB` main/ISR stack.
- `USART2` runs at `115200 8N1` with `BRR = 0x0138` on `36 MHz` APB1. It uses IRQ 38, NVIC priority 6, and a `1024 B` RX ring buffer.
- Hardware `IWDG` clocks at `1 kHz` from the `32 kHz` LSI prescaled by 32. Setting `RLR = 1000` gives a `1.0 s` timeout.
- Compiler `arm-none-eabi-gcc 13.2.1` builds application targets with `-O2` by default via `FW_OPT_LEVEL`.
- Bootloader and `tank_controller_bad_rollback.elf` compile with `-Os`. The bootloader also adds `-nostartfiles -Wl,-u,bootloader_main`.
- Shared flags set `-mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard -fsingle-precision-constant -fno-math-errno -fno-trapping-math -ffp-contract=fast -flto -ffunction-sections -fdata-sections -fno-common -fstack-usage`.
- Warning flags enforce `-g3 -Wall -Wextra -Werror -Wshadow -Wdouble-promotion -Wno-unused-parameter` with zero warnings.
- Linker flags use `-flto --specs=nano.specs --specs=nosys.specs -Wl,--gc-sections -Wl,--print-memory-usage`, plus `-lm` for the app.

### Algorithmic Optimizations

- Idle sleep enables `configUSE_IDLE_HOOK = 1` so `vApplicationIdleHook` calls `hal_cpu_sleep_wfi` to run `dsb` followed by `wfi`.
- `sensor_filter.c` runs an inline 6-comparison median-of-5 network in `compute_median5` with zero loops or stack arrays. An FMA EMA filter with `alpha = 0.25` follows it.
- `sensor_filter.c` computes rolling variance in `float` across 32 one-second Welford and Chan buckets. It uses `s_inv_u32_lut` and constant-time cached merges for `30 s` and `5 s` windows.
- `tank_fsm.c` runs pure `float` sliding OLS on structure-of-arrays ring buffers with constant-time `100 ms` tracking. Precomputed `OLS_SUU_80 = 42660.0f` and `OLS_SUU_50 = 10412.5f` pair with hardware `vsqrt.f32` for Student-t.
- A general `dt_ms` fallback handles non-uniform intervals, and 32-bit `runtime_s` and `runtime_ms_rem` counters track pump runtime without division.
- `protocol.c` uses pointer-based COBS hot loops and a `64 B`, 16-entry nibble CRC-32 table for polynomial `0xEDB88320`.

### FreeRTOS Tasks

Preemptive scheduling uses `configMAX_PRIORITIES = 6`, stack overflow check level 2, and the malloc-failed hook. The Idle task uses `128 W` / `512 B` and sleeps via `__WFI`. Tasks coordinate through depth-8 drop-oldest `g_sensor_queue`, `g_fsm_mutex`, and direct task notifications from `USART2_IRQHandler` and state changes.

| Task Function | Name | Priority | Rate | Stack | Free HWM Min | Peak Used | Headroom | Responsibilities |
|---|---|---:|---:|---:|---:|---:|---:|---|
| `vSafetyWatchdogTask` | `SafetyWDG` | 4 | `20 Hz`, `50 ms` | `256 W`, `1,024 B` | `177 W`, `708 B` | `79 W`, `316 B` | `69.14%` | Arms and kicks `1.0 s` IWDG if all tasks beat within `500 ms`, toggles `PD15`, sets `g_self_test_passed`, runs `20 Hz` fast cutoff, forces safe GPIO if mutex stalls over `10 ms` |
| `vControlLoopTask` | `Control` | 3 | `10 Hz`, `100 ms` | `256 W`, `1,024 B` | `181 W`, `724 B` | `75 W`, `300 B` | `70.70%` | Runs `tank_fsm_step` via `vTaskDelayUntil`, drives `PD12`, `PD13`, `PD14`, records DWT WCET and jitter, triggers on-change telemetry |
| `vSensorFilterTask` | `Filter` | 2 | `50 Hz`, `20 ms` | `256 W`, `1,024 B` | `181 W`, `724 B` | `75 W`, `300 B` | `70.70%` | Drains `g_sensor_queue`, runs 5-point median, EMA `alpha = 0.25`, and `1.0 s` derivative over 64 samples, checks OOR, slew, spike, and 30 s freeze, re-anchors on plant reset |
| `vCommsTask` | `Comms` | 1 | IRQ + `10 Hz` | `576 W`, `2,304 B` | `379 W`, `1,516 B` | `197 W`, `788 B` | `65.80%` | Drains `1024 B` USART2 RX ring, decodes COBS and CRC-32 frames, handles sensor, command, ping, and OTA opcodes, sends telemetry, confirms OTA boot, runs pre-reset flush and reboot |

### Control FSM, Hysteresis Law, and GPIO Mapping

The controller uses deadband and hysteresis on-off control, not PID. Both actuators are discrete: pump relay `P-101` and drain solenoid `XV-101`. Tank `TK-101` holds `1000 L`, so `1%` equals `10.0 L`. Default thresholds are `LL 10.0%`, `L 30.0%`, `SP 60.0%`, `H 80.0%`, and `HH 92.0%`. Runtime checks enforce `0.0 <= LL < L < H < HH <= 100.0` and `L < SP < H`. If thresholds cross `SP`, firmware recenters `SP` between `L` and `H`.

| Enum Value | State | Actuators and Transitions |
|---:|---|---|
| `0` | `INIT` | Keeps `P-101` OFF and `XV-101` CLOSED. Moves to `AUTO_IDLE` in `MODE_AUTO` on first valid sample. |
| `1` | `AUTO_IDLE` | Both actuators OFF. Enters `AUTO_FILLING` when level `<= L`, min-OFF is `0`, and level `< HH`. Enters `AUTO_DRAINING` when level `>= H` and `> LL`. |
| `2` | `AUTO_FILLING` | `P-101` ON, `XV-101` CLOSED. Returns to `AUTO_IDLE` when level `>= SP` and the `15 s` min-ON timer elapses. |
| `3` | `AUTO_DRAINING` | `P-101` OFF, `XV-101` OPEN. Returns to `AUTO_IDLE` when level `<= SP` or `<= LL`. |
| `4` | `MANUAL_OVERRIDE` | Drives `P-101` and `XV-101` from `CMD_MANUAL_PUMP` and `CMD_MANUAL_VALVE` while keeping safety interlocks and anti-chatter active. |
| `5` | `FAULT_LATCHED` | Triggered by any fault in `ERR_LATCHING_MASK`. Forces both actuators OFF immediately, bypasses min-ON, asserts `PD14`, and requires `CMD_ACK_AND_RESET`. |

![Figure 2: Auto-fill state](docs/screenshots/fig06_auto_filling.png)
*Figure 2: Auto-fill state*

![Figure 3: Auto-drain state](docs/screenshots/fig07_auto_draining.png)
*Figure 3: Auto-drain state*

- Anti-chatter enforces a `15 s` minimum pump ON time and `20 s` minimum pump OFF cooldown.
- Manual pump commands that violate cooldown return `ACK_ANTI_CHATTER`. All hard safety interlocks and E-Stop bypass min-ON unconditionally.
- The 5-point median filter drops 1 to 2 sample spikes and sets `TELEM_FLAG_SPIKE_FILTERED_LATCH` when raw minus median exceeds `10.0%`.
- `CMD_ACK_AND_RESET` clears `ERR_ESTOP`. When the pump is OFF, it also clears `ERR_PUMP_DRY_RUN` and `ERR_SENSOR_FROZEN`.
- Reset returns `ACK_OK` only when no active faults remain in `ERR_LATCHING_MASK`. Otherwise it returns `ACK_FAULT_STILL_ACTIVE`, code `6`.
- A successful reset clears OLS windows and the spike latch, returning to `MODE_AUTO` and `AUTO_IDLE` with both actuators OFF.
- `GPIOD` at `0x40020C00` uses atomic `BSRR` writes and `ODR` at `0x40020C14`. Pin assignments map `PD12` to `PUMP_RELAY`, `PD13` to `VALVE_SOLENOID`, `PD14` to `FAULT_LED`, and `PD15` to `HEARTBEAT_LED`.
- `PA2` and `PA3` on `AF7` carry `USART2_TX` and `USART2_RX`.
- HardFault, assert, stack-overflow, and malloc-fail hooks mask interrupts and force safe outputs. They drive `PD12 = 0`, `PD13 = 0`, and `PD14 = 1`, then halt for IWDG reset.

### Safety Interlocks

| Bitmask | Fault Code | Latching | Trigger Condition | Controller Response |
|---|---|---|---|---|
| `0x0001` | `ERR_PUMP_DRY_RUN` | Yes | Pump ON over `8,000 ms` and 80-sample `8.0 s` OLS slope `< 0.05 L/s`. Deferred only if recent `5 s` variance `< 0.0001` after `>= 3 s` pump ON with `n5 >= 10` and `inflow_lps > 1.0 L/s`. | Forces `P-101` OFF, `XV-101` CLOSED, enters `FAULT_LATCHED`, asserts `PD14`. |
| `0x0002` | `ERR_HIGH_HIGH_OVERFLOW` | Yes | `filtered_level >= HH`, default `92.0%`, checked at `20 Hz` and `10 Hz`. | Bypasses min-ON, stops pump, blocks manual pump ON with `ACK_INTERLOCK`, enters `FAULT_LATCHED`. |
| `0x0004` | `ERR_PIPE_LEAK` | Yes | Past `INIT`, pump OFF, valve CLOSED, sensor healthy over `5,000 ms`, 50-sample `5.0 s` OLS slope `< -0.10 L/s`, and Student-t `< -7.0`. | Enters `FAULT_LATCHED`, keeps actuators OFF, asserts `PD14`. |
| `0x0008` | `ERR_SENSOR_OUT_OF_RANGE` | Yes | Raw level `< 0.0%`, `> 105.0%`, or `NaN`/`Inf` for `>= 3` consecutive samples, about `60 ms` at `50 Hz`. | Holds last clean filtered level and executes `20 Hz` cutoff into `FAULT_LATCHED`. |
| `0x0010` | `ERR_SENSOR_SLEW_RATE` | Yes | Raw step from last valid sample `> 40.0%` or non-finite for `>= 3` consecutive samples within `100 ms`. | Filters 1 to 2 sample spikes without fault, runs `20 Hz` cutoff on 3+ consecutive spikes. |
| `0x0020` | `ERR_SENSOR_FROZEN` | Yes | Pump ON over `30,000 ms` with `n30 >= 30` and rolling `30 s` raw variance `< 0.0001`. | Executes `20 Hz` cutoff into `FAULT_LATCHED`. |
| `0x0040` | `ERR_WATCHDOG_TIMEOUT` | Yes | Supervised task misses `500 ms` heartbeat or FSM mutex stalls over `10 ms`. | Sets `g_iwdg_ok` false, forces safe GPIO, stops kicking IWDG for `1.0 s` reset. |
| `0x0080` | `ERR_COMMS_TIMEOUT` | Yes | No valid `OP_SENSOR_UPDATE` for over `2,000 ms`, armed after first received frame. | Executes `20 Hz` cutoff into `FAULT_LATCHED`. |
| `0x0100` | `ERR_LOW_LOW_LEVEL` | No | `filtered_level <= LL`, default `10.0%`. | Closes `XV-101`, blocks manual valve OPEN with `ACK_INTERLOCK`, allows pump fill recovery. |
| `0x0200` | `ERR_ESTOP` | Yes | Operator issues `CMD_EMERGENCY_STOP`. | Bypasses min-ON, forces both actuators OFF, enters `FAULT_LATCHED`. |

![Figure 4: High-high overflow fault](docs/screenshots/fig08_fault_hh_overflow.png)
*Figure 4: High-high overflow fault*

![Figure 5: Emergency stop state](docs/screenshots/fig14_estop_state.png)
*Figure 5: Emergency stop state*

## Binary UART Protocol

Frames between Tier 2 and Tier 1 use COBS encoding with a single trailing `0x00` delimiter byte. Each unencoded frame packs a 4-byte header, `0 to 120 B` of payload, and a 4-byte little-endian IEEE 802.3 CRC-32. Maximum unencoded size is `128 B`, and maximum wire frame size is `131 B`.

The 4-byte `<BBBB` header packs `version = 0x01`, `opcode`, `payload_len`, and `seq`. Payload length spans `0 to 120`, and `seq` rolls across `0 to 255` per direction. IEEE 802.3 CRC-32 uses polynomial `0xEDB88320`, matching Python `zlib.crc32`, over the header and payload. Bad COBS framing, wrong version, length mismatch, or CRC mismatch increments `rx_crc_errors` and drops the frame.

| Opcode | Name | Direction and Rate | Payload Size | Fields and Notes |
|---|---|---|---|---|
| `0x01` | `OP_SENSOR_UPDATE` | Plant to MCU, `50 Hz` | `24 B`, `<IffffI` | `plant_time_ms`, `level_pct`, `inflow_lps`, `outflow_lps`, `pressure_kpa`, `plant_flags`. |
| `0x02` | `OP_TELEMETRY` | MCU to Host, `10 Hz` + on-change | `100 B` | Uptime, plant time, FSM, pump, valve, mode, active and latched faults, filtered and raw levels, `dlevel_dt`, flows, pressure, setpoint, DWT WCET/last/jitter, RX ok and CRC errors, 4 task stack HWMs, pump cycles and runtime, `anti_chatter_rem_s`, flags bits 0 `iwdg_ok`, 1 `spike_latch`, 2 `anti_chatter`, and `control_loop_count`. |
| `0x03` | `OP_CMD` | Host to MCU | `12 B`, `<BBHfI` | `cmd_type` `1` SET_MODE, `2` MANUAL_PUMP, `3` MANUAL_VALVE, `4` SET_SETPOINT, `5` SET_THRESHOLDS for `0` LL, `1` L, `2` H, `3` HH, `6` ACK_AND_RESET, `7` EMERGENCY_STOP, `8` RESET_BENCHMARK_STATS, plus `param_u8`, `reserved`, `param_f32`, `cmd_id`. |
| `0x04` | `OP_CMD_ACK` | MCU to Host | `8 B`, `<IBBBB` | `cmd_id`, `cmd_type`, `status` `0` OK, `1` WRONG_MODE, `2` FAULT_LATCHED, `3` ANTI_CHATTER, `4` INTERLOCK, `5` INVALID_PARAM, `6` FAULT_STILL_ACTIVE, plus `fsm_state`. |
| `0x05` | `OP_PING` | Bidirectional | `4 B`, `<I` | Carries a `uint32` token. |
| `0x06` | `OP_PONG` | Bidirectional | `4 B`, `<I` | Echoes the `uint32` token immediately. |
| `0x10` | `OP_OTA_BEGIN` | Host to MCU | `44 B`, `<II32sBBBB` | `total_size`, `expected_crc32`, 32-byte `expected_sha256`, `ver_major`, `ver_minor`, `ver_patch`, `flags`. Erases Sector 6 and is idempotent at `next_offset = 0`. |
| `0x11` | `OP_OTA_CHUNK` | Host to MCU | `9 to 104 B`, `<IHH` + data | 4-byte aligned `offset`, `chunk_len` `1 to 96`, `chunk_seq`, data bytes. Final chunk pads with `0xFF` to 4 bytes, and retries are idempotent. |
| `0x12` | `OP_OTA_FINALIZE` | Host to MCU | `8 B`, `<IBBBB` | `expected_crc32`, `apply_now` `0` or `1`, and 3 reserved bytes. |
| `0x13` | `OP_OTA_ACK` | MCU to Host | `28 B`, `<BBBBIIBBBBHH8s` | `req_opcode`, `OtaStatus` `0 to 10`, `OtaState` `0 to 6`, `next_offset`, `active_crc32`, version major/minor/patch, `boot_attempts`, `rollback_count`, and 8-byte `active_sha256_prefix`. |
| `0x14` | `OP_OTA_QUERY` | Host to MCU | `0 B` | Requests an immediate `OP_OTA_ACK`. |
| `0x15` | `OP_OTA_ABORT` | Host to MCU | `0 B` | Cancels the staging session and preserves Sector 5 and Sector 1. |

## Dual-Slot Bootloader and Wireless OTA Updates

Flash programming uses the STM32F4 RM0090 Flash controller at `0x40023C00`, setting 32-bit `PSIZE_X32` writes via `FLASH_CR` at `0x40023C10`. Writes execute in IRQ-masked bursts up to `256 B` with word readback checks. The Flash driver blocks any erase or write targeting Sector 0. It also includes a Renode v1.17.1 `SNB=5` upper-64KB erase guard that acts as a no-op on real silicon.

### STM32F407VG Flash Layout

| Sector | Base Address | Size | Role |
|---|---:|---:|---|
| Sector 0 | `0x08000000` | `16 KB` | Immutable bootloader `bootloader.elf`, `3,388 B` Flash, never erased or written by OTA. |
| Sector 1 | `0x08004000` | `16 KB` | Persistent `148 B` `ota_meta_t` metadata, magic `0x4F544131`, ASCII `OTA1`, `struct_version = 1`, CRC-32 protected. |
| Sector 5 | `0x08020000` | `128 KB` | Active application slot, `SCB->VTOR = 0x08020000`, valid size `256 B to 131,072 B`. |
| Sector 6 | `0x08040000` | `128 KB` | OTA staging slot programmed incrementally while Sector 5 executes live. |
| Sector 7 | `0x08060000` | `128 KB` | Rollback backup slot holding Sector 5 copied in `256 B` chunks before install. |

### Verification, Safety Gate, and 3-Attempt Rollback

- Application finalize and the Sector 0 bootloader both verify staged images. Checks cover size in `256 B to 131,072 B`, CRC-32, full 32-byte FIPS 180-4 SHA-256, and vector tables.
- Vector checks require a 4-byte aligned initial `SP` in `0x20000000 to 0x20020000`. `Reset_Handler` must set Thumb bit 0 inside `0x08020000 to 0x0803FFFF`.
- On `OP_OTA_FINALIZE` with `apply_now = 1`, firmware checks `pump_cmd == 0` and `valve_cmd == 0`.
- If either actuator is running, firmware returns `OTA_ERR_UNSAFE_STATE`, code `9`, keeps `OTA_STATE_READY`, and skips reboot.
- When actuators are off, firmware writes `OTA_STATE_PENDING_INSTALL` and sends `OP_OTA_ACK` with `OTA_OK`.
- Before reboot, firmware locks `g_fsm_mutex`, forces safe GPIO, flushes UART `TC`, and waits `10 ms`. Writing `0x05FA0004` to `SCB->AIRCR` then triggers `NVIC_SystemReset`.
- After reboot, `vSafetyWatchdogTask` sets `g_self_test_passed` once `g_watchdog_fault` is false and `Control`, `Filter`, and `Comms` all report heartbeats.
- `vCommsTask` calls `ota_manager_confirm_boot` to mark `CONFIRMED` and clear `boot_attempts`. Recovery preserves `ROLLED_BACK` and `rollback_count`.
- `OTA_MAX_BOOT_ATTEMPTS` is `3`. The bootloader sets `PENDING_CONFIRM` with `boot_attempts = 1` on install and retries on attempts 2 and 3.
- On attempt 4, the bootloader verifies Sector 7 and restores it into Sector 5. It then re-verifies Sector 5, sets `OTA_STATE_ROLLED_BACK`, code `6`, clears `boot_attempts`, and increments `rollback_count`.
- The bootloader also restores Sector 7 on install failure or corrupt active vectors. If no valid image exists, it forces safe GPIO and halts in `__WFI`.

### Compiled Release Binaries in `firmware/build/releases/`

| File | Size | CRC-32 | SHA-256 Prefix | SP / Reset Vector | Purpose |
|---|---:|---|---|---|---|
| `tank_controller_v1.0.0.bin` | `26,140 B` | `0xF6E39E69` | `5dec0555b4694bda` | `0x20020000` / `0x0802044D` | Baseline application release |
| `tank_controller_v1.1.0.bin` | `26,140 B` | `0x7506D27E` | `b7f153540c78282b` | `0x20020000` / `0x0802044D` | Verified OTA upgrade release |
| `tank_controller_bad_rollback.bin` | `832 B` | `0xA1C2A1B3` | `2710b1f1de523807` | `0x20020000` / `0x08020211` | Rollback test image, `-DFW_BAD_ROLLBACK_TEST=1`, forces safe GPIO, arms `50 ms` IWDG with `RLR = 50`, never confirms or kicks |

## Tier 2 Physics Plant, Fault Injector, and OTA Streamer

The Python plant process runs on port `8001`. It bridges the physical tank model to Renode `USART2` on `127.0.0.1:3456`.

### Tank `TK-101` Physics Model

Mass balance integrates `dV/dt = Q_in - Q_out - Q_leak`. Liquid height `h` equals volume in cubic meters divided by `A_tank`. `plant/sil_bridge.py` runs a drift-compensated `50 Hz` TX loop and reconnects USART2 RX every `0.5 s`. It streams JSON telemetry at `10 Hz` and on change to the backend `/ws/ingest` endpoint (port `8010` on Windows, `8000` on Linux). On WebSocket loss it reconnects every `2.0 s` and falls back to HTTP `POST /api/internal/ingest`.

| Subsystem | Verified Model Parameters and Behavior |
|---|---|
| Vessel `TK-101` | Vertical cylinder: `V_max = 1000.0 L`, `A_tank = 0.50 m^2`, `H_max = 2.00 m`, `rho = 1000.0 kg/m^3`, `g = 9.81 m/s^2`, max pressure `19.62 kPa`. |
| ODE solver | `20 ms` ticks at `50 Hz` using 4 RK2 Heun predictor-corrector substeps of `5 ms`. Clamps volume to `0 to 1000.0 L` and tracks cumulative inflow, outflow, and leak totals. |
| Inlet pump `P-101` | First-order inertia with `Q_pump_max = 12.0 L/s` and `tau_pump = 1.2 s`. Target flow is `12.0 L/s` when ON with wet supply, else `0.0 L/s`, clamping tails `< 1e-6` to `0`. |
| Drain valve `XV-101` | Torricelli orifice with `C_d = 0.62`, `A_valve = 0.00206 m^2`, and `0.25 s` linear stroke. Reaches about `8.0 L/s` at full `2.00 m` head. |
| Hidden pipe burst | Sets `Q_leak = pipe_burst_lps` while volume is positive. Excludes `Q_leak` from `FT-102` so firmware detects silent leaks from level slope. |
| Level sensor `LT-101` | Adds zero-mean Gaussian noise at `0.15%` std dev plus a `0.4 Hz` sine sloshing wave up to `0.25%` scaled by total flow over `12.0 L/s`, clamped to `0 to 100%`. |
| Pressure sensor `PT-101` | Adds zero-mean Gaussian noise at `0.02 kPa` std dev with a `0.0 kPa` floor. Supports an optional deterministic RNG seed. |

### Fault Injector and Plant Routes

| Route | Behavior and Fault Mode |
|---|---|
| `GET /health`, `GET /state` | Returns bridge health, link status, and full plant plus MCU state snapshot. |
| `POST /command` | Forwards `OP_CMD` to STM32F4 and awaits `OP_CMD_ACK`. Returns HTTP `503` if disconnected or `504` on timeout. |
| `POST /faults/dry-supply` | Forces `P-101` target inflow `Q_target = 0` while pump command stays active. |
| `POST /faults/pipe-burst` | Injects hidden tank leak `rate_lps >= 0` excluded from `FT-102`. |
| `POST /faults/sensor-freeze` | Locks `LT-101` at a constant reading with zero variance. |
| `POST /faults/sensor-spike` | Injects configurable `magnitude_pct`, `duration_ms`, and `persistent` spikes for `20 ms` glitches or sustained OOR/slew faults. |
| `POST /faults/uart-corruption` | Applies `drop_rate` `0 to 1` and `bit_flip_rate` `0 to 1`, flipping 1 random bit inside COBS payload excluding `0x00`. |
| `POST /faults/clear` | Clears active fault modes with optional `reset_counters`. |
| `POST /reset-plant` | Resets tank level to `initial_level_pct`, default `50.0%`, while keeping `plant_time_ms` monotonic. Launch scripts start at `45.0%`. |

![Figure 6: SIL fault injector](docs/screenshots/fig05_fault_injector_drawer.png)
*Figure 6: SIL fault injector*

![Figure 7: Pipe burst fault settings](docs/screenshots/fig09_fault_pipe_burst_drawer.png)
*Figure 7: Pipe burst fault settings*

### OTA Stop-and-Wait ARQ Streamer

`plant/ota_client.py` streams firmware concurrently with the `50 Hz` physics loop, yielding between chunks. Each chunk carries up to `96 B` of firmware inside a `104 B` payload, within the `120 B` frame ceiling. Pre-flight checks validate image size in `256 B to 131,072 B` and ARM Cortex-M4 vector table bounds.

- Default `max_retries` is `8`, raised to `12` in the E2E suite.
- Begin timeout is `3.0 s`, finalize is `4.0 s`, and query or abort is `0.80 s`. Chunk timeout is `0.40 s`, dropping to `0.08 s` on simulated frame drops.
- Post-reboot `OP_OTA_QUERY` polls after `0.25 s` every `0.25 s` up to `30.0 s`.
- The streamer handles idempotent duplicate chunks, `OTA_ERR_BAD_OFFSET` resync, lost `FINALIZE` ACK recovery, and automatic rollback detection.
- Transfer phases move through `IDLE`, `ERASING`, `TRANSFERRING`, `VERIFYING`, `REBOOTING`, `COMPLETE`, `FAILED`, and `ABORTED`.
- Tier 2 exposes `GET /ota/status`, `POST /ota/flash`, and `POST /ota/abort`. Flash accepts JSON base64 or raw `application/octet-stream`, returning `409` busy, `400` invalid, or `503` disconnected.

## Tier 3 FastAPI SCADA Backend and PostgreSQL 16 Historian

The backend runs on port `8010` on Windows (or `8000` on Linux, overridable via `BACKEND_PORT`) with FastAPI, async SQLAlchemy 2.0, and `asyncpg`. It connects to PostgreSQL 16 at `postgresql+asyncpg://scada@127.0.0.1:5432/tank_scada`. Async pooling uses `pool_size` 10, `max_overflow` 10, and `pool_pre_ping` enabled. Timeouts are `2.5 s` on connect and `5.0 s` per command. The server starts cleanly offline using its local SQLite WAL spool and initializes schema and seed accounts on reconnect.

### PostgreSQL Schema and Zero-Drop Historian

| Table | Purpose and Key Columns |
|---|---|
| `telemetry_samples` | 19 data columns plus `id`, capturing timestamps, FSM/mode/actuators, levels, flows, pressure, setpoint, fault masks, DWT WCET, and CRC errors, indexed on `recorded_at` and `id`. |
| `alarms` | ISA-18.2 alarm lifecycle rows with code, priority, state, message, raised/acked/cleared/shelved timestamps, actor, reason, and note. |
| `audit_logs` | Security and command trail storing timestamp, username, role, action, target, details JSON, result, and client IP. |
| `users` | Account store with unique `username`, bcrypt `password_hash`, `role`, and `created_at`. |

- `historian_buffer.py` writes to a SQLite WAL spool at `backend/historian_spool.db` using `journal_mode=WAL`, `synchronous=NORMAL`, and `busy_timeout=5000`. It also holds a `3,600`-sample in-memory ring buffer covering `6 min` at `10 Hz`.
- Separate `_spool_lock` and `_flush_lock` prevent `enqueue` from blocking on PostgreSQL timeouts.
- Normal flushes run every `250 ms` or `25` rows. Outage recovery drains `250`-row batches in FIFO `seq_id ASC` order. Retry backoff steps from `0.5 s` to `1.0 s` by `0.25 s`.
- Rows leave SQLite only after PostgreSQL `COMMIT` succeeds, so buffered data survives backend restarts with zero drops.
- Trend queries merge PostgreSQL with unflushed spool rows and fall back to `local_spool_ring_fallback` during outages. Downsampling preserves Min-Max extrema on `level_pct`.
- CSV export streams RFC 4180 CRLF output in `200`-row chunks across 19 columns as `tk101_historian.csv`.

### ISA-18.2 Alarm Engine

Five states track each alarm: `UNACK_ACTIVE`, `ACK_ACTIVE`, `UNACK_CLEARED`, `SHELVED`, and `CLEARED`, with at most one open record per code. Operators can acknowledge alarms, shelve them for `1 to 1440 min` with a mandatory reason, or unshelve them manually. A `1 s` background timer expires elapsed shelves. Alarm state stays live in memory during PostgreSQL outages and reconciles on reconnect.

| Priority | Alarm Codes | Notes |
|---|---|---|
| `CRITICAL` | `ERR_PUMP_DRY_RUN`, `ERR_HIGH_HIGH_OVERFLOW`, `ERR_PIPE_LEAK`, `ERR_WATCHDOG_TIMEOUT`, `ERR_ESTOP` | 5 firmware safety fault bits |
| `HIGH` | `ERR_SENSOR_OUT_OF_RANGE`, `ERR_SENSOR_SLEW_RATE`, `ERR_SENSOR_FROZEN`, `ERR_COMMS_TIMEOUT`, `ERR_LOW_LOW_LEVEL` | 5 firmware sensor, comms, and LL fault bits |
| `MEDIUM` | `ALM_HIGH_LEVEL`, `ALM_LOW_LEVEL` | Process bands at `>= H` and `<= L`, suppressed in MCU `INIT` |

![Figure 8: Active alarms table](docs/screenshots/fig10_alarms_active.png)
*Figure 8: Active alarms table*

### Authentication, RBAC, Audit Log, and OTA Management

Tokens use JWT `HS256` with a `12 h` / `720 min` expiry and `bcrypt` at `10` rounds. An in-memory auth cache keeps login and E-STOP available while PostgreSQL is offline.

| Username | Password | Role | Permissions |
|---|---|---|---|
| `operator` | `scada123` | `OPERATOR` | Read, commands, alarm actions, fault injection, OTA flash and abort |
| `engineer` | `eng123` | `ENGINEER` | Read, commands, alarm actions, fault injection, OTA flash and abort |
| `viewer` | `view123` | `VIEWER` | Read-only access. Mutating routes return HTTP `403` |

- Read routes require no token. Mutating routes return `401` on invalid JWT and `403` for `VIEWER`.
- Manual pump, manual valve, OTA upload, and OTA release flash require `confirmed=true` or return HTTP `400`.
- `AuditLogger` logs logins, commands with STM32 ACK status, alarm actions, fault injections, and OTA calls with client IP. During DB outages it buffers up to `500` entries in memory.
- `backend/app/ota.py` indexes `.bin` releases in `firmware/build/releases/` or `OTA_RELEASES_DIR` with CRC-32, SHA-256, vector checks, and `is_test_rollback`. Uploads must fit `256 B to 128 KB`, and `safe_to_apply` requires both actuators off in `AUTO_IDLE` or `FAULT_LATCHED`.
- `_ota_watcher` polls Tier 2 at `0.25 s` during transfer and `3.0 s` idle, attaching `ota` state to `/ws/telemetry`.

### Tier 3 HTTP and WebSocket Route Summary

| Domain | Endpoints |
|---|---|
| System and Auth | `GET /health`, `POST /api/auth/login`, `GET /api/auth/me` |
| Ingest and Telemetry | `POST /api/internal/ingest`, `GET /api/process/state`, `WS /ws/ingest`, `WS /ws/telemetry` at `10 Hz` plus on-change coalesced at `45 ms` above `20 Hz` |
| Commands, `OPR`/`ENG` | `POST /api/commands/mode`, `POST /api/commands/pump` with `confirmed=true`, `POST /api/commands/valve` with `confirmed=true`, `POST /api/commands/setpoint`, `POST /api/commands/thresholds`, `POST /api/commands/reset-fault`, `POST /api/commands/estop` |
| ISA-18.2 Alarms | `GET /api/alarms`, plus `OPR`/`ENG` `POST /api/alarms/{alarm_id}/ack`, `POST /api/alarms/{alarm_id}/shelve`, `POST /api/alarms/{alarm_id}/unshelve` |
| Historian and Audit | `GET /api/historian/trends`, `GET /api/historian/export.csv`, `GET /api/historian/status`, `GET /api/audit` |
| Diagnostics | `GET /api/diagnostics` merging live MCU metrics, `firmware/build/footprint.json`, historian, and alarm counts |
| SIL Fault Proxy | `GET /api/sil/faults`, plus `OPR`/`ENG` `POST` routes under `/api/sil/faults/` for `dry-supply`, `pipe-burst`, `sensor-freeze`, `sensor-spike`, `uart-corruption`, `clear`, and `POST /api/sil/reset-plant` |
| Wireless OTA | `GET /api/ota/status`, plus `OPR`/`ENG` `POST /api/ota/upload` with `confirmed=true`, `POST /api/ota/flash-release` with `confirmed=true`, `POST /api/ota/abort` |

## Tier 4 Classic Bench HMI

The HMI runs on port `5173` using React `19.3.1`, TypeScript `7.1.2`, and Vite `8.4.5`. Code linting uses `oxlint` `1.98.0`. All styling uses plain CSS in `hmi/src/index.css` with a classic industrial desktop aesthetic (beveled controls, crisp `1px` tables, tabular monospace readouts). Every P&ID schematic, 7-segment LED meter, STM32 `GPIOD` PCB strip, and multi-axis trend chart is hand-coded SVG with zero external chart libraries and zero Tailwind. Vite proxies `/api` and `/ws` to `http://127.0.0.1:${BACKEND_PORT}` (default `8010`). On startup, the client auto-signs in as `operator`.

### Navigation and Workspace Views

| Tab / Surface | Components | Operator Functions |
|---|---|---|
| Station Bar & Alarm Strip | `TopHeader.tsx`, `AlarmBanner.tsx`, `AlarmBadges.tsx` | Compact top bar with SIL link indicator, `FAULTS` drawer toggle (with active fault badge), and `E-STOP` trigger. Quiet 1-line `ALARMS: 0` strip when nominal that expands on active alarms or latched faults with priority badges, inline `ACK`, `SHELVE 15m`, and `ACK & RESET`. |
| `Process` Tab | `PidSchematic.tsx`, `HardwareBenchPanel.tsx`, `EquipmentFaceplate.tsx`, `SevenSegmentDisplay.tsx`, `ConfirmationModal.tsx` | Interactive SVG P&ID of `TK-101`, `P-101`, `XV-101`, `FT-101`, `LT-101`, `PT-101`, and `FT-102` with animated fluid pipes, `LL`/`L`/`SP`/`H`/`HH` ticks, compact `AUTO`/`MANUAL` + `SP` + collapsible `Limits` bar, and inline interlock status. Hardware bench below displays 4 skewed 7-segment panel meters (`LT-101 %`, `PT-101 kPa`, `FT-101 L/s`, `FT-102 L/s`) beside the dark-green STM32F4 `GPIOD` PCB (`PD12`–`PD15` LEDs and interactive `AUTO/MAN`, `P-101`, `XV-101` toggle switches). |
| `Trends` Tab | `HistorianTab.tsx` | White-paper multi-axis SVG trend chart (`1m`/`5m`/`15m`/`1h`, `Live`/`Paused`, `Sync`, `CSV` export) plotting `LT-101 %`, `SP %`, `FT-101 L/s`, `FT-102 L/s`, shaded normal band, `HH`/`H`/`L`/`LL` dashed lines, `P-101`/`XV-101` actuator duty step band, crosshair hover tooltip, and min/avg/max/peak summary. |
| `Alarms` Tab | `AlarmsAuditTab.tsx` | Filterable ISA-18.2 alarm table (`All`, `Active`, `Unack`, `Shelved`, `Cleared`) with `Refresh`, `ACK`, inline `Shelve` (`5m`/`15m`/`30m`/`60m` + reason), and `Unshelve` controls. |
| `MCU` Tab | `DiagnosticsTab.tsx`, `OtaManagerPanel.tsx` | Dense `MCU & LINK` and `RTOS STACKS & MEMORY` tables (IWDG, UART2, uptime, glass latency, DWT WCET/jitter, RX/CRC counters, blocky FreeRTOS stack HWM and Flash/SRAM bars) paired with the `OTA FIRMWARE` panel. |
| SIL Faults Drawer | `FaultInjectorDrawer.tsx` | Slide-over switchboard accessible from any tab (`Esc` to close) for Dry Supply, Pipe Burst (`0.5–10.0 L/s`), Sensor Freeze, Sensor Spike presets, UART Drop/Bit-Flip corruption, `Clear All`, and plant level resets (`25%`, `45%`, `85%`, or custom). |

### Equipment Faceplates, Safety Confirmation, and Alarm Limits

Clicking `P-101` or `XV-101` on the schematic (or toggling its PCB switch while in `AUTO`) opens the docked `EquipmentFaceplate.tsx` with live `PD12`/`PD13` state, `AUTO`/`MANUAL` toggle, `START`/`STOP` or `OPEN`/`CLOSE` buttons, runtime/cycles readouts, and an interlock checklist. Manual actuator commands, E-STOP, and OTA firmware flashes are gated by `ConfirmationModal.tsx`, which sends `confirmed=true`. Clicking `Limits` on the control bar expands the inline `LL / L / H / HH` threshold editor.

![Figure 9: Pump faceplate](docs/screenshots/fig02_pump_faceplate_manual.png)
*Figure 9: Pump faceplate*

![Figure 10: Confirmation dialog](docs/screenshots/fig03_confirmation_modal.png)
*Figure 10: Confirmation dialog*

![Figure 11: Alarm limits editor](docs/screenshots/fig04_limits_editor.png)
*Figure 11: Alarm limits editor*

### Process Trends

`HistorianTab.tsx` merges PostgreSQL / SQLite WAL historian data with the live WebSocket stream to render high-contrast white-paper process waveforms and actuator duty bands, with one-click RFC 4180 CSV export.

![Figure 12: Process trends chart](docs/screenshots/fig11_trends_chart.png)
*Figure 12: Process trends chart*

### MCU Diagnostics and OTA Firmware Manager

`DiagnosticsTab.tsx` and `OtaManagerPanel.tsx` show real-time STM32F407VG telemetry, FreeRTOS stack watermarks, Flash/SRAM utilization, bootloader status (`vX.Y.Z`, state, SHA-256, CRC-32, boot attempts, rollbacks), the 5-sector Flash layout bar, safety gate status, prebuilt release selector with `Auto-Apply`, and a collapsible `Custom .bin` upload panel with SemVer validation.

![Figure 13: MCU diagnostics & OTA](docs/screenshots/fig12_mcu_diagnostics.png)
*Figure 13: MCU diagnostics & OTA*

![Figure 14: Custom firmware upload](docs/screenshots/fig13_ota_custom_upload.png)
*Figure 14: Custom firmware upload*

## Quickstart, Ports, and Prerequisites

### Verified Toolchain Versions

- `arm-none-eabi-gcc` `13.2.1` and `cmake` `3.28.3` (optional on Windows when using prebuilt binaries in `firmware/build/`)
- Renode `v1.17.1` (auto-detected on Windows in `E:\Renode\`, `C:\Program Files\Renode\`, or via `RENODE_BIN`; on Linux at `/home/antigravity/tools/renode/renode` or via `RENODE_BIN`)
- PostgreSQL `16.16` (optional for quick UI testing; backend buffers seamlessly to local SQLite WAL spool when PostgreSQL is offline)
- Python `3.12` in `.venv/`
- Node.js `v22` and `npm`

### Starting and Stopping the Live Stack (Windows)

One-click batch launcher (auto-detects Renode, launches all 4 tiers in parallel with backend on `:8010`, plant `:8001`, Renode `:3456` / monitor `:1234`, and HMI `:5173`, then opens `http://127.0.0.1:5173`):

```bat
start_scada.bat
```

Pass `--no-browser` to start headlessly without opening a browser tab:

```bat
start_scada.bat --no-browser
```

Stop all 4 Windows stack processes:

```bat
stop_scada.bat
```

Alternatively, use the PowerShell launcher (writes logs to `.run_logs/` and PIDs to `.run_pids/`):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_stack.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\stop_stack.ps1
```

### Starting and Stopping the Live Stack (Linux)

Start all four tiers plus PostgreSQL 16:

```bash
./scripts/run_stack.sh
```

`run_stack.sh` initializes `.pgdata/` and `tank_scada` if missing, then starts PostgreSQL 16 and Renode with `renode/tank_sil.resc`. It also starts the FastAPI backend (port `8000`), physics plant at `--initial-level 45.0`, and Vite HMI. Runtime logs go to `.run_logs/` and PIDs go to `.run_pids/`.

Stop HMI, plant, backend, and Renode while keeping PostgreSQL 16 running:

```bash
./scripts/stop_stack.sh
```

Stop the entire stack including PostgreSQL 16 via `pg_ctl stop -m fast`:

```bash
./scripts/stop_stack.sh --stop-pg
```

### Network Ports

| Service | Live Stack Port | Test and Benchmark Ports |
|---|---:|---|
| Tier 4 HMI Vite Server | `5173` | Not launched in headless tests |
| Tier 3 FastAPI Backend | `8010` (Windows) / `8000` (Linux) | `18000` in `run_benchmarks.py`, `18010` in `test_sil_benchmarks.py` |
| Tier 2 Physics Plant | `8001` | `18001` in `run_benchmarks.py`, `18011` in `test_sil_benchmarks.py` |
| Tier 1 Renode USART2 TCP | `3456` | `3466` smoke, `3470` OTA E2E, `13456` benchmarks, `13466` SIL pytest |
| Tier 1 Renode Monitor TCP | `1234` | `1246` smoke, `1250` OTA E2E, `11234` benchmarks, `11244` SIL pytest |
| PostgreSQL 16 `tank_scada` | `5432` | Shared `5432` across live stack, `run_benchmarks.py`, and `test_sil_benchmarks.py` |

## Build, Test, and Benchmark Commands

Cross-compile the bootloader, application, release binaries, and `firmware/build/footprint.json`:

```bash
cmake -S firmware -B firmware/build
cmake --build firmware/build -j
```

Tier 1 native host C unit tests pass `17/17` with zero compiler warnings:

```bash
cmake -S firmware/tests -B firmware/tests/build
cmake --build firmware/tests/build -j
ctest --test-dir firmware/tests/build --output-on-failure
```

The Tier 1 Renode smoke test verifies the binary UART link and telemetry end to end:

```bash
.venv/bin/python firmware/tests/renode_smoke_test.py --uart-port 3466 --mon-port 1246
```

The real-Flash optimization and wireless OTA E2E suite passes `6/6` in `166.31 s`:

```bash
.venv/bin/pytest -v -s tests/test_ota_and_optimization.py
```

Tier 2 plant unit and integration tests pass `50/50`:

```bash
.venv/bin/pytest -v plant/tests
```

Tier 3 backend unit and integration tests pass `24/24`:

```bash
.venv/bin/pytest -v backend/tests
```

Tier 4 HMI production build and `oxlint` complete with `0` TypeScript errors and `0` lint warnings:

```bash
npm --prefix hmi run build
npm --prefix hmi run lint
```

Stop the live stack before executing SIL benchmarks. Both `tests/test_sil_benchmarks.py` and `benchmarks/run_benchmarks.py` share PostgreSQL on port `5432`. They truncate `tank_scada` tables and restart PostgreSQL 16 via `pg_ctl`.

The headless SIL benchmark pytest suite passes `9/9`:

```bash
./scripts/stop_stack.sh
.venv/bin/pytest -v tests/test_sil_benchmarks.py
```

The standalone 5-category benchmark runner executes full `10,000`-cycle and `60 s` outage checks. Append `--quick` for `1,000` cycles, `4 s` UART stress, `50` WS frames, and a `6 s` outage:

```bash
./scripts/stop_stack.sh
.venv/bin/python benchmarks/run_benchmarks.py
```

Pass `--keep-db-rows` to inspect PostgreSQL rows after a benchmark run.

## Repository Layout

```text
industrial-tank-scada/
|-- docs/
|   |-- INTERFACE_CONTRACT.md    Canonical 4-tier wire, REST, WS, and OTA contract
|   +-- screenshots/             14 live 1440x900 UI figures embedded in README.md
|-- firmware/                    Tier 1 STM32F407VG bootloader, FreeRTOS app, OTA, tests
|   |-- bootloader/              bootloader.h, main.c, startup_boot.s
|   |-- cmake/                   arm-none-eabi.cmake
|   |-- include/                 Public headers for tasks, protocol, FSM, OTA, and Flash
|   |-- src/                     C11 firmware implementation and syscalls
|   |-- linker/                  stm32f407vg_boot.ld, stm32f407vg_app.ld, stm32f407vg.ld
|   |-- scripts/                 gen_footprint.py
|   |-- startup/                 startup_stm32f407xx.s
|   |-- tests/                   CMakeLists.txt, test_firmware.c, renode_smoke_test.py
|   |-- third_party/             FreeRTOS-Kernel v11.1.0
|   +-- build/                   Prebuilt ELFs, BINs, footprint.json, releases/ (3 BINs)
|-- renode/                      stm32f4_tank.repl, tank_sil.resc
|-- plant/                       Tier 2 50 Hz RK2 plant, fault injector, OTA client, server
|   +-- tests/                   5 pytest modules, 50 cases
|-- backend/                     Tier 3 FastAPI SCADA, SQLite WAL spool, PG 16, ISA-18.2, OTA
|   |-- app/                     main, config, db, models, schemas, historian, alarms, auth, audit, ws, ota
|   +-- tests/                   5 pytest modules, 24 cases
|-- hmi/                         Tier 4 Classic Bench React 19, TypeScript, Vite 8 HMI
|   |-- public/                  Static assets
|   +-- src/                     App, index.css, api/client, hooks, types, components/
|-- benchmarks/                  run_benchmarks.py, benchmark_results.json
|-- tests/                       test_ota_and_optimization.py, test_sil_benchmarks.py
|-- scripts/                     run_stack.ps1, stop_stack.ps1, run_stack.sh, stop_stack.sh
|-- start_scada.bat              Windows one-click 4-tier launcher (Backend :8010)
|-- stop_scada.bat               Windows stack stopper
|-- BENCHMARK_REPORT.md          Measured Cat 1 to 6 verification and OTA report
+-- README.md                    Project technical reference
```

Runtime directories created by the launch scripts are `.pgdata/`, `.pgrun/`, `.run_logs/`, and `.run_pids/`. Python dependencies live in `.venv/`.

[contract]: docs/INTERFACE_CONTRACT.md
[bench]: BENCHMARK_REPORT.md
