"""50 Hz Differential-Equation Fluid Dynamics Plant for Tank TK-101.

Implements mass-balance ODE integration (RK2 Heun with sub-stepping) matching
docs/INTERFACE_CONTRACT.md Section 1:
- Tank TK-101: V_max = 1000.0 L, A_tank = 0.50 m^2, H_max = 2.00 m
- Fluid: rho = 1000.0 kg/m^3, g = 9.81 m/s^2 (max hydrostatic pressure 19.62 kPa)
- Pump P-101: First-order inertia dQ_in/dt = (Q_target - Q_in) / tau_pump
  (Q_pump_max = 12.0 L/s, tau_pump = 1.2 s; Q_target = 0.0 when dry_supply is active)
- Drain Valve XV-101: Torricelli outflow Q_out = valve_pos * C_d * A_valve * sqrt(2*g*h) * 1000.0
  (C_d = 0.62, A_valve = 0.00206 m^2, smooth fast valve stroke 0.25 s)
- Hidden pipe burst leak: Q_leak = pipe_burst_lps (drains tank without appearing on FT-102)
- Ultrasonic level sensor LT-101: true level % + Gaussian noise (sigma=0.15%) +
  sloshing wave (0.25% * sin(2*pi*0.4*t) scaled by active flow)
- Hydrostatic pressure transmitter PT-101: P_kpa = rho * g * h / 1000.0 + sensor noise
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True, slots=True)
class PlantConfig:
    """Process parameters for TK-101 matching docs/INTERFACE_CONTRACT.md."""

    v_max_l: float = 1000.0
    a_tank_m2: float = 0.50
    h_max_m: float = 2.00
    rho_kg_m3: float = 1000.0
    g_m_s2: float = 9.81
    q_pump_max_lps: float = 12.0
    tau_pump_s: float = 1.2
    c_d: float = 0.62
    a_valve_m2: float = 0.00206
    tau_valve_s: float = 0.25
    dt_s: float = 0.02  # 50 Hz
    substeps: int = 4
    level_noise_sigma_pct: float = 0.15
    slosh_amp_pct: float = 0.25
    slosh_freq_hz: float = 0.4
    pressure_noise_sigma_kpa: float = 0.02


@dataclass(slots=True)
class PlantSnapshot:
    """Instantaneous physical state and sensor measurements at one plant tick."""

    sim_time_s: float
    plant_time_ms: int
    volume_l: float
    height_m: float
    true_level_pct: float
    measured_level_pct: float
    q_in_lps: float
    q_out_lps: float
    q_leak_lps: float
    net_flow_lps: float
    valve_pos: float
    true_pressure_kpa: float
    measured_pressure_kpa: float
    measured_inflow_lps: float
    measured_outflow_lps: float
    pump_cmd: bool
    valve_cmd: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sim_time_s": round(self.sim_time_s, 4),
            "plant_time_ms": self.plant_time_ms,
            "volume_l": round(self.volume_l, 4),
            "height_m": round(self.height_m, 5),
            "true_level_pct": round(self.true_level_pct, 4),
            "measured_level_pct": round(self.measured_level_pct, 4),
            "q_in_lps": round(self.q_in_lps, 4),
            "q_out_lps": round(self.q_out_lps, 4),
            "q_leak_lps": round(self.q_leak_lps, 4),
            "net_flow_lps": round(self.net_flow_lps, 4),
            "valve_pos": round(self.valve_pos, 4),
            "true_pressure_kpa": round(self.true_pressure_kpa, 4),
            "measured_pressure_kpa": round(self.measured_pressure_kpa, 4),
            "measured_inflow_lps": round(self.measured_inflow_lps, 4),
            "measured_outflow_lps": round(self.measured_outflow_lps, 4),
            "pump_cmd": self.pump_cmd,
            "valve_cmd": self.valve_cmd,
        }


class TankPlant:
    """Real-time differential-equation model of Tank TK-101, Pump P-101, and Valve XV-101."""

    def __init__(
        self,
        initial_level_pct: float = 50.0,
        config: Optional[PlantConfig] = None,
        seed: Optional[int] = None,
    ) -> None:
        self.config: PlantConfig = config or PlantConfig()
        self._seed = seed
        self._rng = random.Random(seed)

        self.sim_time_s: float = 0.0
        self.plant_time_ms: int = 0
        self.tick_count: int = 0

        clamped_pct = max(0.0, min(100.0, float(initial_level_pct)))
        self.volume_l: float = (clamped_pct / 100.0) * self.config.v_max_l
        self.q_in_lps: float = 0.0
        self.valve_pos: float = 0.0
        self.q_out_lps: float = 0.0
        self.q_leak_lps: float = 0.0
        self.pump_cmd: bool = False
        self.valve_cmd: bool = False

        # Integrated cumulative volumes for exact mass-balance auditing
        self.total_inflow_l: float = 0.0
        self.total_outflow_l: float = 0.0
        self.total_leak_l: float = 0.0

        self.last_snapshot: PlantSnapshot = self._make_snapshot(
            measured_level_pct=self.true_level_pct,
            measured_pressure_kpa=self.true_pressure_kpa,
        )

    @property
    def height_m(self) -> float:
        """Current fluid head height in meters."""
        return (self.volume_l / 1000.0) / self.config.a_tank_m2

    @property
    def true_level_pct(self) -> float:
        """True tank fill percentage in [0.0, 100.0]."""
        return (self.volume_l / self.config.v_max_l) * 100.0

    @property
    def true_pressure_kpa(self) -> float:
        """True hydrostatic pressure at tank bottom in kPa."""
        return (self.config.rho_kg_m3 * self.config.g_m_s2 * self.height_m) / 1000.0

    def torricelli_outflow_lps(self, height_m: float, valve_pos: float = 1.0) -> float:
        """Compute Torricelli drain outflow Q_out in L/s for given head and valve position."""
        if height_m <= 0.0 or valve_pos <= 0.0:
            return 0.0
        return (
            valve_pos
            * self.config.c_d
            * self.config.a_valve_m2
            * math.sqrt(2.0 * self.config.g_m_s2 * height_m)
            * 1000.0
        )

    def reset(
        self,
        initial_level_pct: float = 50.0,
        *,
        reset_clock: bool = False,
        seed: Optional[int] = None,
    ) -> PlantSnapshot:
        """Reset tank volume and actuator states.

        By default preserves monotonic plant_time_ms so live SIL/historian
        streams remain monotonically ordered across plant resets.
        """
        clamped_pct = max(0.0, min(100.0, float(initial_level_pct)))
        if seed is not None:
            self._seed = seed
            self._rng = random.Random(seed)
        elif reset_clock and self._seed is not None:
            self._rng = random.Random(self._seed)

        if reset_clock:
            self.sim_time_s = 0.0
            self.plant_time_ms = 0
            self.tick_count = 0

        self.volume_l = (clamped_pct / 100.0) * self.config.v_max_l
        self.q_in_lps = 0.0
        self.valve_pos = 0.0
        self.q_out_lps = 0.0
        self.q_leak_lps = 0.0
        self.pump_cmd = False
        self.valve_cmd = False

        self.total_inflow_l = 0.0
        self.total_outflow_l = 0.0
        self.total_leak_l = 0.0

        self.last_snapshot = self._make_snapshot(
            measured_level_pct=self.true_level_pct,
            measured_pressure_kpa=self.true_pressure_kpa,
        )
        return self.last_snapshot

    def step(
        self,
        pump_cmd: bool,
        valve_cmd: bool,
        *,
        dry_supply: bool = False,
        pipe_burst_lps: float = 0.0,
        dt_s: Optional[float] = None,
    ) -> PlantSnapshot:
        """Advance fluid dynamics ODE by one timestep (default 0.02 s = 50 Hz) using RK2."""
        cfg = self.config
        dt = cfg.dt_s if dt_s is None else float(dt_s)
        if dt <= 0.0:
            raise ValueError(f"dt_s must be positive, got {dt}")

        leak_rate_cmd = max(0.0, float(pipe_burst_lps))
        self.pump_cmd = bool(pump_cmd)
        self.valve_cmd = bool(valve_cmd)

        # Dry supply fault: pump spins dry -> zero fluid inflow target
        q_target = cfg.q_pump_max_lps if (self.pump_cmd and not dry_supply) else 0.0

        substeps = max(1, cfg.substeps)
        h_sub = dt / substeps
        valve_rate = 1.0 / cfg.tau_valve_s if cfg.tau_valve_s > 0.0 else float("inf")

        vol = self.volume_l
        q_in = self.q_in_lps
        v_pos = self.valve_pos

        for _ in range(substeps):
            # Smooth fast valve stroke over tau_valve_s (0.25 s)
            v_start = v_pos
            if self.valve_cmd:
                v_end = 1.0 if math.isinf(valve_rate) else min(1.0, v_start + valve_rate * h_sub)
            else:
                v_end = 0.0 if math.isinf(valve_rate) else max(0.0, v_start - valve_rate * h_sub)

            # Stage 1 (Euler slope at start of substep)
            h1 = max(0.0, min(cfg.h_max_m, (vol / 1000.0) / cfg.a_tank_m2))
            q_out1 = self.torricelli_outflow_lps(h1, v_start)
            q_leak1 = leak_rate_cmd if vol > 0.0 else 0.0
            dq_in1 = (q_target - q_in) / cfg.tau_pump_s
            dvol1 = q_in - q_out1 - q_leak1

            # Predictor state
            vol_pred = max(0.0, min(cfg.v_max_l, vol + h_sub * dvol1))
            q_in_pred = max(0.0, min(cfg.q_pump_max_lps, q_in + h_sub * dq_in1))

            # Stage 2 (slope at predicted end of substep)
            h2 = max(0.0, min(cfg.h_max_m, (vol_pred / 1000.0) / cfg.a_tank_m2))
            q_out2 = self.torricelli_outflow_lps(h2, v_end)
            q_leak2 = leak_rate_cmd if vol_pred > 0.0 else 0.0
            dq_in2 = (q_target - q_in_pred) / cfg.tau_pump_s
            dvol2 = q_in_pred - q_out2 - q_leak2

            # RK2 (Heun) corrector update
            q_in_avg = 0.5 * (q_in + q_in_pred)
            q_out_avg = 0.5 * (q_out1 + q_out2)
            q_leak_avg = 0.5 * (q_leak1 + q_leak2)

            vol_unclamped = vol + 0.5 * h_sub * (dvol1 + dvol2)
            vol_next = max(0.0, min(cfg.v_max_l, vol_unclamped))
            q_in_next = max(0.0, min(cfg.q_pump_max_lps, q_in + 0.5 * h_sub * (dq_in1 + dq_in2)))

            # Track integrated volumes (exact inside tank limits)
            self.total_inflow_l += q_in_avg * h_sub
            self.total_outflow_l += q_out_avg * h_sub
            self.total_leak_l += q_leak_avg * h_sub

            vol = vol_next
            q_in = q_in_next
            v_pos = v_end

        # Clean near-zero exponential pump tail when commanded OFF
        if q_target == 0.0 and q_in < 1e-6:
            q_in = 0.0

        self.volume_l = vol
        self.q_in_lps = q_in
        self.valve_pos = v_pos
        self.q_out_lps = self.torricelli_outflow_lps(self.height_m, self.valve_pos)
        self.q_leak_lps = leak_rate_cmd if self.volume_l > 0.0 else 0.0

        self.tick_count += 1
        self.sim_time_s += dt
        self.plant_time_ms = int(round(self.sim_time_s * 1000.0))

        # Ultrasonic level sensor LT-101: true level % + Gaussian noise + flow-scaled sloshing
        noise_pct = (
            self._rng.gauss(0.0, cfg.level_noise_sigma_pct)
            if cfg.level_noise_sigma_pct > 0.0
            else 0.0
        )
        total_flow = abs(self.q_in_lps) + abs(self.q_out_lps) + abs(self.q_leak_lps)
        flow_scale = min(1.0, total_flow / cfg.q_pump_max_lps) if cfg.q_pump_max_lps > 0.0 else 0.0
        slosh_pct = (
            cfg.slosh_amp_pct
            * flow_scale
            * math.sin(2.0 * math.pi * cfg.slosh_freq_hz * self.sim_time_s)
        )
        measured_level_pct = max(0.0, min(100.0, self.true_level_pct + noise_pct + slosh_pct))

        # Hydrostatic pressure PT-101: P = rho * g * h / 1000 + small noise
        p_noise = (
            self._rng.gauss(0.0, cfg.pressure_noise_sigma_kpa)
            if cfg.pressure_noise_sigma_kpa > 0.0
            else 0.0
        )
        measured_pressure_kpa = max(0.0, self.true_pressure_kpa + p_noise)

        self.last_snapshot = self._make_snapshot(
            measured_level_pct=measured_level_pct,
            measured_pressure_kpa=measured_pressure_kpa,
        )
        return self.last_snapshot

    def _make_snapshot(
        self,
        *,
        measured_level_pct: float,
        measured_pressure_kpa: float,
    ) -> PlantSnapshot:
        return PlantSnapshot(
            sim_time_s=self.sim_time_s,
            plant_time_ms=self.plant_time_ms,
            volume_l=self.volume_l,
            height_m=self.height_m,
            true_level_pct=self.true_level_pct,
            measured_level_pct=measured_level_pct,
            q_in_lps=self.q_in_lps,
            q_out_lps=self.q_out_lps,
            q_leak_lps=self.q_leak_lps,
            net_flow_lps=self.q_in_lps - self.q_out_lps - self.q_leak_lps,
            valve_pos=self.valve_pos,
            true_pressure_kpa=self.true_pressure_kpa,
            measured_pressure_kpa=measured_pressure_kpa,
            measured_inflow_lps=self.q_in_lps,
            measured_outflow_lps=self.q_out_lps,  # FT-102 intentionally excludes hidden pipe leak
            pump_cmd=self.pump_cmd,
            valve_cmd=self.valve_cmd,
        )
