"""Comprehensive tests for plant/physics.py (mass balance, pump inertia, Torricelli, noise)."""

from __future__ import annotations

import math
import statistics

import pytest

from plant.physics import PlantConfig, TankPlant


class TestTankPhysics:
    def test_contract_process_constants_and_hydrostatic_pressure(self) -> None:
        plant = TankPlant(
            initial_level_pct=100.0,
            config=PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0),
        )
        assert math.isclose(plant.volume_l, 1000.0, abs_tol=1e-9)
        assert math.isclose(plant.height_m, 2.0, abs_tol=1e-9)
        assert math.isclose(plant.true_pressure_kpa, 19.62, abs_tol=1e-6)

        # Full-head Torricelli outflow ~= 8.0 L/s
        q_full = plant.torricelli_outflow_lps(height_m=2.0, valve_pos=1.0)
        assert math.isclose(q_full, 8.0, abs_tol=0.02)

    def test_mass_balance_conservation_fill_drain_and_leak(self) -> None:
        cfg = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        plant = TankPlant(initial_level_pct=50.0, config=cfg, seed=42)
        v0 = plant.volume_l

        # Phase 1: Fill for 10 s (500 ticks at 50 Hz)
        for _ in range(500):
            plant.step(pump_cmd=True, valve_cmd=False)

        # Phase 2: Simultaneous pump + drain + hidden pipe leak for 10 s
        for _ in range(500):
            plant.step(pump_cmd=True, valve_cmd=True, pipe_burst_lps=1.5)

        # Phase 3: Coast down with drain + leak for 10 s
        for _ in range(500):
            plant.step(pump_cmd=False, valve_cmd=True, pipe_burst_lps=1.0)

        assert 0.0 < plant.volume_l < cfg.v_max_l
        expected_v = v0 + plant.total_inflow_l - plant.total_outflow_l - plant.total_leak_l
        assert math.isclose(plant.volume_l, expected_v, abs_tol=1e-6)
        assert plant.plant_time_ms == 30_000

    def test_pump_first_order_inertia_matches_analytical_exponential(self) -> None:
        cfg = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        plant = TankPlant(initial_level_pct=20.0, config=cfg, seed=1)

        # Step for 1.2 s (1 time constant tau_pump = 1.2 s -> 60 ticks at 50 Hz)
        for _ in range(60):
            snap = plant.step(pump_cmd=True, valve_cmd=False)

        expected_1tau = 12.0 * (1.0 - math.exp(-1.0))
        assert math.isclose(snap.q_in_lps, expected_1tau, abs_tol=5e-3)
        assert snap.q_in_lps < cfg.q_pump_max_lps

        # Step another 4.8 s (total 5*tau = 6.0 s) -> approaches 99.3% of 12.0 L/s
        for _ in range(240):
            snap = plant.step(pump_cmd=True, valve_cmd=False)
        expected_5tau = 12.0 * (1.0 - math.exp(-5.0))
        assert math.isclose(snap.q_in_lps, expected_5tau, abs_tol=5e-3)

        # Now turn pump OFF and verify first-order exponential coast-down
        q_start = snap.q_in_lps
        for _ in range(60):  # 1.2 s
            snap = plant.step(pump_cmd=False, valve_cmd=False)
        expected_decay = q_start * math.exp(-1.0)
        assert math.isclose(snap.q_in_lps, expected_decay, abs_tol=5e-3)

    def test_dry_supply_stops_inflow_even_when_pump_on(self) -> None:
        cfg = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        plant = TankPlant(initial_level_pct=40.0, config=cfg, seed=1)

        for _ in range(250):  # 5 s
            snap = plant.step(pump_cmd=True, valve_cmd=False, dry_supply=True)

        assert snap.q_in_lps == 0.0
        assert math.isclose(snap.volume_l, 400.0, abs_tol=1e-9)

    def test_torricelli_outflow_head_dependence_and_valve_stroke(self) -> None:
        cfg = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        # High head (h = 2.0 m)
        p_high = TankPlant(initial_level_pct=100.0, config=cfg, seed=1)
        # Valve takes 0.25 s = 12.5 ticks to open fully; check mid-stroke vs full-open
        snap_mid = p_high.step(pump_cmd=False, valve_cmd=True)
        assert 0.0 < snap_mid.valve_pos < 1.0
        for _ in range(15):
            snap_high = p_high.step(pump_cmd=False, valve_cmd=True)
        assert math.isclose(snap_high.valve_pos, 1.0, abs_tol=1e-9)

        # Quarter head (h ~ 0.5 m) -> sqrt(h) is 1/2
        p_low = TankPlant(initial_level_pct=25.0, config=cfg, seed=1)
        for _ in range(16):
            snap_low = p_low.step(pump_cmd=False, valve_cmd=True)
        assert math.isclose(snap_low.valve_pos, 1.0, abs_tol=1e-9)

        # Verify Q_out proportional to sqrt(h)
        ratio_q = snap_high.q_out_lps / snap_low.q_out_lps
        ratio_sqrt_h = math.sqrt(snap_high.height_m / snap_low.height_m)
        assert math.isclose(ratio_q, ratio_sqrt_h, rel_tol=1e-6)
        assert snap_high.q_out_lps > snap_low.q_out_lps

        # Closing valve returns Q_out strictly to 0.0 after 0.25 s
        for _ in range(15):
            snap_closed = p_high.step(pump_cmd=False, valve_cmd=False)
        assert snap_closed.valve_pos == 0.0
        assert snap_closed.q_out_lps == 0.0

    def test_hidden_pipe_burst_drains_tank_invisible_to_ft102(self) -> None:
        cfg = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        plant = TankPlant(initial_level_pct=60.0, config=cfg, seed=1)

        for _ in range(250):  # 5.0 s at 2.0 L/s leak -> loses 10.0 L
            snap = plant.step(pump_cmd=False, valve_cmd=False, pipe_burst_lps=2.0)

        assert math.isclose(snap.volume_l, 590.0, abs_tol=1e-5)
        assert snap.measured_outflow_lps == 0.0  # FT-102 sees 0.0 L/s!
        assert snap.q_leak_lps == 2.0
        assert math.isclose(snap.net_flow_lps, -2.0, abs_tol=1e-9)

    def test_ultrasonic_noise_bounds_and_sloshing_and_seed_determinism(self) -> None:
        # Idle tank -> slosh = 0, pure Gaussian noise sigma = 0.15%
        p1 = TankPlant(initial_level_pct=50.0, seed=12345)
        p2 = TankPlant(initial_level_pct=50.0, seed=12345)

        errors = []
        for _ in range(2000):
            s1 = p1.step(pump_cmd=False, valve_cmd=False)
            s2 = p2.step(pump_cmd=False, valve_cmd=False)
            assert s1.measured_level_pct == s2.measured_level_pct
            assert s1.measured_pressure_kpa == s2.measured_pressure_kpa
            errors.append(s1.measured_level_pct - s1.true_level_pct)

        stdev = statistics.stdev(errors)
        mean = statistics.mean(errors)
        assert abs(mean) < 0.03
        assert 0.12 < stdev < 0.18  # sigma = 0.15%

        # Active flow adds sloshing wave of amplitude 0.25% at 0.4 Hz
        cfg_slosh = PlantConfig(level_noise_sigma_pct=0.0, pressure_noise_sigma_kpa=0.0)
        p_slosh = TankPlant(initial_level_pct=20.0, config=cfg_slosh, seed=1)
        slosh_vals = []
        for _ in range(400):  # 8 s (> 3 full 0.4 Hz wave cycles)
            s = p_slosh.step(pump_cmd=True, valve_cmd=False)
            if p_slosh.sim_time_s > 4.0:
                slosh_vals.append(s.measured_level_pct - s.true_level_pct)

        assert max(slosh_vals) > 0.20
        assert min(slosh_vals) < -0.20
        assert max(abs(v) for v in slosh_vals) <= 0.2501

    def test_reset_preserves_or_resets_clock(self) -> None:
        plant = TankPlant(initial_level_pct=50.0, seed=7)
        for _ in range(50):
            plant.step(pump_cmd=True, valve_cmd=False)
        assert plant.plant_time_ms == 1000

        snap = plant.reset(initial_level_pct=35.0, reset_clock=False)
        assert math.isclose(snap.true_level_pct, 35.0, abs_tol=1e-9)
        assert snap.q_in_lps == 0.0
        assert snap.plant_time_ms == 1000

        snap2 = plant.reset(initial_level_pct=70.0, reset_clock=True)
        assert math.isclose(snap2.true_level_pct, 70.0, abs_tol=1e-9)
        assert snap2.plant_time_ms == 0
