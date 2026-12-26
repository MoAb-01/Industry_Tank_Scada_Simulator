"""Deterministic scriptable fault injector for SIL physics & UART verification.

Supports both direct Python method calls (for headless pytest benchmarks) and
REST API invocation via plant/server.py:
- inject_dry_supply(enabled)
- inject_pipe_burst(rate_lps)
- inject_sensor_freeze(enabled)
- inject_sensor_spike(enabled, magnitude_pct, duration_ms, persistent)
- inject_uart_corruption(drop_rate, bit_flip_rate)
- clear_all_faults()
- get_status()
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(slots=True)
class SensorReading:
    """Sensor values sent to STM32F4 in OP_SENSOR_UPDATE after fault injection."""

    level_pct: float
    inflow_lps: float
    outflow_lps: float
    pressure_kpa: float


class FaultInjector:
    """Deterministic process, sensor, and UART wire fault injector."""

    def __init__(self, seed: Optional[int] = None) -> None:
        self._seed = seed
        self._rng = random.Random(seed)

        # Process faults
        self.dry_supply: bool = False
        self.pipe_burst_lps: float = 0.0

        # Sensor faults
        self.sensor_freeze: bool = False
        self.frozen_value_pct: Optional[float] = None

        self.sensor_spike: bool = False
        self.spike_magnitude_pct: float = 55.0
        self.spike_duration_ms: int = 200
        self.spike_persistent: bool = False
        self._spike_elapsed_ms: int = 0
        self._spike_samples_emitted: int = 0

        # Wire (UART) corruption faults
        self.uart_drop_rate: float = 0.0
        self.uart_bit_flip_rate: float = 0.0

        # Cumulative fault injection counters
        self.injected_drops: int = 0
        self.injected_bit_flips: int = 0

    def inject_dry_supply(self, enabled: bool = True) -> dict[str, Any]:
        """Simulate dry inlet suction line (Q_target = 0 even when P-101 is ON)."""
        self.dry_supply = bool(enabled)
        return self.get_status()

    def inject_pipe_burst(self, rate_lps: float) -> dict[str, Any]:
        """Inject hidden upstream pipe burst leak in L/s (0.0 disables)."""
        rate = float(rate_lps)
        if rate < 0.0:
            raise ValueError(f"pipe_burst rate_lps must be >= 0.0, got {rate}")
        self.pipe_burst_lps = rate
        return self.get_status()

    def inject_sensor_freeze(
        self,
        enabled: bool = True,
        *,
        frozen_value_pct: Optional[float] = None,
    ) -> dict[str, Any]:
        """Lock ultrasonic level reading LT-101 at a fixed value with 0.0 variance."""
        self.sensor_freeze = bool(enabled)
        if self.sensor_freeze:
            self.frozen_value_pct = (
                float(frozen_value_pct) if frozen_value_pct is not None else None
            )
        else:
            self.frozen_value_pct = None
        return self.get_status()

    def inject_sensor_spike(
        self,
        enabled: bool = True,
        magnitude_pct: float = 55.0,
        duration_ms: int = 200,
        persistent: bool = False,
    ) -> dict[str, Any]:
        """Inject transient or sustained level sensor spike.

        - Transient 1-sample glitch (e.g., duration_ms=20, persistent=False):
          tests STM32 median filter rejection without faulting.
        - Sustained/persistent slew jump or >105% spike (e.g., duration_ms=200 or
          persistent=True): trips ERR_SENSOR_SLEW_RATE / ERR_SENSOR_OUT_OF_RANGE.
        """
        if duration_ms < 0:
            raise ValueError(f"duration_ms must be >= 0, got {duration_ms}")

        self.sensor_spike = bool(enabled)
        if self.sensor_spike:
            self.spike_magnitude_pct = float(magnitude_pct)
            self.spike_duration_ms = int(duration_ms)
            self.spike_persistent = bool(persistent)
            self._spike_elapsed_ms = 0
            self._spike_samples_emitted = 0
        else:
            self._spike_elapsed_ms = 0
            self._spike_samples_emitted = 0
        return self.get_status()

    def inject_uart_corruption(
        self,
        drop_rate: float,
        bit_flip_rate: float,
    ) -> dict[str, Any]:
        """Configure outgoing wire-frame drop and single-bit-flip probabilities [0.0, 1.0]."""
        drop = float(drop_rate)
        flip = float(bit_flip_rate)
        if not (0.0 <= drop <= 1.0):
            raise ValueError(f"drop_rate must be in [0.0, 1.0], got {drop}")
        if not (0.0 <= flip <= 1.0):
            raise ValueError(f"bit_flip_rate must be in [0.0, 1.0], got {flip}")

        self.uart_drop_rate = drop
        self.uart_bit_flip_rate = flip
        return self.get_status()

    def clear_all_faults(self, *, reset_counters: bool = False) -> dict[str, Any]:
        """Disable all active process, sensor, and UART wire faults."""
        self.dry_supply = False
        self.pipe_burst_lps = 0.0
        self.sensor_freeze = False
        self.frozen_value_pct = None
        self.sensor_spike = False
        self.spike_persistent = False
        self._spike_elapsed_ms = 0
        self._spike_samples_emitted = 0
        self.uart_drop_rate = 0.0
        self.uart_bit_flip_rate = 0.0

        if reset_counters:
            self.reset_counters()

        return self.get_status()

    def reset_counters(self) -> None:
        """Reset cumulative UART drop and bit-flip injection counters."""
        self.injected_drops = 0
        self.injected_bit_flips = 0

    def apply_sensor_faults(
        self,
        measured_level_pct: float,
        measured_inflow_lps: float,
        measured_outflow_lps: float,
        measured_pressure_kpa: float,
        *,
        dt_ms: int = 20,
    ) -> SensorReading:
        """Apply active sensor-layer faults (freeze, spike) to plant sensor readings."""
        level = float(measured_level_pct)

        if self.sensor_freeze:
            if self.frozen_value_pct is None:
                self.frozen_value_pct = level
            level = self.frozen_value_pct

        if self.sensor_spike:
            if self.spike_persistent:
                level += self.spike_magnitude_pct
                self._spike_samples_emitted += 1
                self._spike_elapsed_ms += dt_ms
            else:
                if (
                    self._spike_samples_emitted == 0
                    or self._spike_elapsed_ms < self.spike_duration_ms
                ):
                    level += self.spike_magnitude_pct
                    self._spike_samples_emitted += 1
                    self._spike_elapsed_ms += dt_ms
                    if self._spike_elapsed_ms >= self.spike_duration_ms:
                        self.sensor_spike = False
                else:
                    self.sensor_spike = False

        return SensorReading(
            level_pct=level,
            inflow_lps=float(measured_inflow_lps),
            outflow_lps=float(measured_outflow_lps),
            pressure_kpa=float(measured_pressure_kpa),
        )

    def apply_wire_faults(self, wire_frame: bytes) -> Optional[bytes]:
        """Apply outgoing UART wire corruption BEFORE TCP transmit.

        Returns:
            - None if the frame was randomly dropped (increments injected_drops).
            - Corrupted frame bytes if a random bit was flipped (increments injected_bit_flips).
            - Original wire_frame bytes if no corruption occurred.
        """
        if not wire_frame:
            return wire_frame

        if self.uart_drop_rate > 0.0 and self._rng.random() < self.uart_drop_rate:
            self.injected_drops += 1
            return None

        if self.uart_bit_flip_rate > 0.0 and self._rng.random() < self.uart_bit_flip_rate:
            buf = bytearray(wire_frame)
            # Flip a bit inside the encoded COBS payload/header/CRC (excluding final 0x00 delimiter)
            end_idx = len(buf) - 1 if (len(buf) > 1 and buf[-1] == 0x00) else len(buf)
            if end_idx > 0:
                byte_idx = self._rng.randrange(0, end_idx)
                bit_idx = self._rng.randrange(0, 8)
                buf[byte_idx] ^= 1 << bit_idx
                self.injected_bit_flips += 1
            return bytes(buf)

        return wire_frame

    def get_ingest_faults(self) -> dict[str, Any]:
        """Exact 6-field injected_faults schema from docs/INTERFACE_CONTRACT.md."""
        return {
            "dry_supply": self.dry_supply,
            "pipe_burst_lps": self.pipe_burst_lps,
            "sensor_freeze": self.sensor_freeze,
            "sensor_spike": self.sensor_spike,
            "uart_drop_rate": self.uart_drop_rate,
            "uart_bit_flip_rate": self.uart_bit_flip_rate,
        }

    def get_status(self) -> dict[str, Any]:
        """Return full status dictionary including fault parameters and wire counters."""
        return {
            "dry_supply": self.dry_supply,
            "pipe_burst_lps": self.pipe_burst_lps,
            "sensor_freeze": self.sensor_freeze,
            "frozen_value_pct": self.frozen_value_pct,
            "sensor_spike": self.sensor_spike,
            "spike_magnitude_pct": self.spike_magnitude_pct,
            "spike_duration_ms": self.spike_duration_ms,
            "spike_persistent": self.spike_persistent,
            "uart_drop_rate": self.uart_drop_rate,
            "uart_bit_flip_rate": self.uart_bit_flip_rate,
            "injected_drops": self.injected_drops,
            "injected_bit_flips": self.injected_bit_flips,
        }
