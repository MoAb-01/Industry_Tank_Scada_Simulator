"""Comprehensive tests for plant/fault_injector.py (process, sensor, and UART wire faults)."""

from __future__ import annotations

import math
import statistics

import pytest

from plant.fault_injector import FaultInjector
from plant.physics import TankPlant
from plant.protocol import FrameStreamDecoder, SensorUpdate, encode_sensor_update


class TestFaultInjector:
    def test_dry_supply_and_pipe_burst_lifecycle(self) -> None:
        fi = FaultInjector(seed=1)
        st = fi.inject_dry_supply(True)
        assert st["dry_supply"] is True

        st = fi.inject_pipe_burst(3.5)
        assert math.isclose(st["pipe_burst_lps"], 3.5)

        with pytest.raises(ValueError):
            fi.inject_pipe_burst(-0.1)

        fi.clear_all_faults()
        st = fi.get_status()
        assert st["dry_supply"] is False
        assert st["pipe_burst_lps"] == 0.0

    def test_sensor_freeze_has_exact_zero_variance(self) -> None:
        plant = TankPlant(initial_level_pct=45.0, seed=99)
        fi = FaultInjector(seed=99)
        fi.inject_sensor_freeze(True)

        reported = []
        for _ in range(150):
            snap = plant.step(pump_cmd=True, valve_cmd=False)
            reading = fi.apply_sensor_faults(
                snap.measured_level_pct,
                snap.measured_inflow_lps,
                snap.measured_outflow_lps,
                snap.measured_pressure_kpa,
            )
            reported.append(reading.level_pct)

        # True level rose substantially, while frozen sensor stayed identically constant
        assert plant.true_level_pct > 47.0
        assert statistics.pvariance(reported) == 0.0
        assert len(set(reported)) == 1

        # Unfreezing restores live reading
        fi.inject_sensor_freeze(False)
        snap = plant.step(pump_cmd=False, valve_cmd=False)
        reading = fi.apply_sensor_faults(
            snap.measured_level_pct,
            snap.measured_inflow_lps,
            snap.measured_outflow_lps,
            snap.measured_pressure_kpa,
        )
        assert abs(reading.level_pct - plant.true_level_pct) < 1.0

    def test_sensor_spike_transient_single_sample_and_sustained_and_persistent(self) -> None:
        fi = FaultInjector(seed=1)

        # 1) Single-sample glitch (20 ms = 1 tick at 50 Hz) for median filter testing
        fi.inject_sensor_spike(enabled=True, magnitude_pct=55.0, duration_ms=20, persistent=False)
        r1 = fi.apply_sensor_faults(50.0, 0.0, 0.0, 9.81, dt_ms=20)
        r2 = fi.apply_sensor_faults(50.0, 0.0, 0.0, 9.81, dt_ms=20)
        assert math.isclose(r1.level_pct, 105.0)
        assert math.isclose(r2.level_pct, 50.0)
        assert fi.sensor_spike is False

        # 2) Sustained 200 ms spike (10 ticks at 50 Hz) -> trips slew/out-of-range
        fi.inject_sensor_spike(enabled=True, magnitude_pct=60.0, duration_ms=200, persistent=False)
        vals = [
            fi.apply_sensor_faults(50.0, 0.0, 0.0, 9.81, dt_ms=20).level_pct
            for _ in range(12)
        ]
        assert all(math.isclose(v, 110.0) for v in vals[:10])
        assert all(math.isclose(v, 50.0) for v in vals[10:])
        assert fi.sensor_spike is False

        # 3) Persistent spike remains active until cleared
        fi.inject_sensor_spike(enabled=True, magnitude_pct=60.0, duration_ms=20, persistent=True)
        vals_p = [
            fi.apply_sensor_faults(50.0, 0.0, 0.0, 9.81, dt_ms=20).level_pct
            for _ in range(25)
        ]
        assert all(math.isclose(v, 110.0) for v in vals_p)
        assert fi.sensor_spike is True

        fi.clear_all_faults()
        r_after = fi.apply_sensor_faults(50.0, 0.0, 0.0, 9.81, dt_ms=20)
        assert math.isclose(r_after.level_pct, 50.0)

    def test_uart_corruption_drop_and_bit_flip_statistics(self) -> None:
        frame = encode_sensor_update(SensorUpdate(1000, 50.0, 5.0, 0.0, 9.81, 0), seq=1)

        # 100% drop rate
        fi_drop = FaultInjector(seed=10)
        fi_drop.inject_uart_corruption(drop_rate=1.0, bit_flip_rate=0.0)
        for _ in range(50):
            assert fi_drop.apply_wire_faults(frame) is None
        assert fi_drop.injected_drops == 50
        assert fi_drop.injected_bit_flips == 0

        # 100% bit-flip rate -> 100% rejected by FrameStreamDecoder
        fi_flip = FaultInjector(seed=20)
        fi_flip.inject_uart_corruption(drop_rate=0.0, bit_flip_rate=1.0)
        decoder = FrameStreamDecoder()
        for _ in range(200):
            corrupted = fi_flip.apply_wire_faults(frame)
            assert corrupted is not None
            assert corrupted != frame
            assert decoder.feed(corrupted) == []
        assert fi_flip.injected_bit_flips == 200
        assert decoder.rx_ok_frames == 0
        assert decoder.total_rx_errors >= 200

        # Mixed statistical verification (drop=0.20, bit_flip=0.25 of remaining)
        fi_mix = FaultInjector(seed=42)
        fi_mix.inject_uart_corruption(drop_rate=0.20, bit_flip_rate=0.25)
        dec_mix = FrameStreamDecoder()
        n = 2000
        for _ in range(n):
            out = fi_mix.apply_wire_faults(frame)
            if out is not None:
                dec_mix.feed(out)

        drop_ratio = fi_mix.injected_drops / n
        expected_flips = (n - fi_mix.injected_drops) * 0.25
        assert 0.17 < drop_ratio < 0.23
        assert abs(fi_mix.injected_bit_flips - expected_flips) < 50
        assert dec_mix.rx_ok_frames == n - fi_mix.injected_drops - fi_mix.injected_bit_flips
        assert dec_mix.total_rx_errors >= fi_mix.injected_bit_flips

        # Validation of bad rates
        with pytest.raises(ValueError):
            fi_mix.inject_uart_corruption(drop_rate=1.5, bit_flip_rate=0.0)
        with pytest.raises(ValueError):
            fi_mix.inject_uart_corruption(drop_rate=0.0, bit_flip_rate=-0.1)

    def test_ingest_faults_schema_exact_keys(self) -> None:
        fi = FaultInjector()
        ingest = fi.get_ingest_faults()
        assert set(ingest.keys()) == {
            "dry_supply",
            "pipe_burst_lps",
            "sensor_freeze",
            "sensor_spike",
            "uart_drop_rate",
            "uart_bit_flip_rate",
        }
