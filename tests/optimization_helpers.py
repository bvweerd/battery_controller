"""Shared builders for the optimization coordinator tests."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from homeassistant.util import dt as dt_util

from custom_components.battery_controller.battery_model import (
    BatteryConfig,
    BatteryState,
)
from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    CONF_BATTERY_ENERGY_CHARGED_SENSOR,
    CONF_BATTERY_ENERGY_DISCHARGED_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CHARGE_EFFICIENCY_CURVE,
    CONF_CONTROL_MODE,
    CONF_DISCHARGE_EFFICIENCY_CURVE,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_SOC_PERCENT,
    CONF_MIN_SOC_PERCENT,
    CONF_PRICE_SENSOR,
    CONF_PV_DC_COUPLED,
    CONF_PV_DC_PEAK_POWER_KWP,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_ZERO_GRID_DEADBAND_W,
    MODE_FOLLOW_SCHEDULE,
    MODE_HYBRID,
)
from custom_components.battery_controller.coordinator_optimization import (
    OptimizationCoordinator,
)
from custom_components.battery_controller.optimization_fleet import _mode_from_power_kw
from custom_components.battery_controller.optimizer import OptimizationResult

from .conftest import make_optimization_coordinator


def _make_coordinator(hass, **kwargs):
    """Coordinator for the scheduling tests.

    1.2 kW and a 10-100 % SoC window: the numbers the assertions in this module
    are written against. Everything else comes from the shared factory.
    """
    kwargs.setdefault("max_charge_kw", 1.2)
    kwargs.setdefault("max_discharge_kw", 1.2)
    kwargs.setdefault("max_soc_percent", 100.0)
    return make_optimization_coordinator(hass, **kwargs)


def _make_dc_coordinator(hass):
    """Build a coordinator whose entry-level config declares DC-coupled PV."""
    weather_coordinator = MagicMock()
    weather_coordinator.data = {}
    forecast_coordinator = MagicMock()
    forecast_coordinator.data = None
    forecast_coordinator.async_add_listener = MagicMock(return_value=lambda: None)
    config = {
        "entry_id": "test-entry",
        CONF_PRICE_SENSOR: "sensor.test_price",
        CONF_CONTROL_MODE: MODE_FOLLOW_SCHEDULE,
        CONF_PV_DC_COUPLED: True,
        CONF_PV_DC_PEAK_POWER_KWP: 3.5,
        "battery_subentries": [
            (
                "bat1",
                {
                    CONF_MAX_CHARGE_POWER_KW: 1.2,
                    CONF_MAX_DISCHARGE_POWER_KW: 1.2,
                    CONF_ROUND_TRIP_EFFICIENCY: 0.92,
                    CONF_MIN_SOC_PERCENT: 10.0,
                    CONF_MAX_SOC_PERCENT: 100.0,
                    CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                },
            )
        ],
    }
    return OptimizationCoordinator(
        hass, weather_coordinator, forecast_coordinator, config
    )


async def _run_hybrid_realtime_charge_tick(
    hass,
    monkeypatch,
    grid_w: float,
    battery_power_kw: float,
    shadow_price: float,
    feed_in_price: float = 0.07,
) -> dict:
    """One realtime tick on a cached 3 kW charge plan, in hybrid mode.

    Returns the kwargs the zero-grid controller was called with, so the test
    can see which mode and setpoint the tick resolved to without a DP run.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    # What the last 15-min run left behind: follow the schedule at 1.2 kW.
    coord._effective_mode = "charging"
    coord._controller_schedule_w = 1200.0
    coord._scheduled_charge_w = 1200.0
    coord._last_feed_in_price = feed_in_price
    coord._last_grid_price = 0.10
    coord._last_degradation_cost_per_kwh = 0.01
    coord.data = {
        "control_action": {
            "target_power_kw": 1.2,
            "action_mode": "charging",
            "raw_target_w": 1200.0,
            "dp_schedule_w": 1200.0,
            "mode": "follow_schedule",
        },
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=battery_power_kw, mode="charging"
        ),
        "per_battery_states": {},
    }
    coord._last_result = MagicMock()
    coord._last_result.optimal_mode = "charging"
    coord._last_result.optimal_power_kw = 1.2
    coord._last_result.shadow_price_eur_kwh = shadow_price

    captured: dict = {}
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    coord.zero_grid_controller.get_control_action = MagicMock(
        side_effect=lambda **kw: (
            captured.update(kw)
            or {
                "target_power_kw": 0.0,
                "target_power_w": 0.0,
                "action_mode": kw["mode"],
                "raw_target_w": 0.0,
                "dp_schedule_w": kw["dp_schedule_w"],
                "mode": kw["mode"],
            }
        )
    )
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=5.0,
            soc_percent=50.0,
            power_kw=battery_power_kw,
            mode=_mode_from_power_kw(battery_power_kw),
        ),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: grid_w)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: None)
    live_entry = MagicMock()
    live_entry.options = {}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: live_entry)

    await coord._handle_realtime_update(datetime.now(timezone.utc))
    return captured


def _make_fake_result(
    mode_schedule: list[str],
    soc_schedule_kwh: list[float],
    **overrides,
) -> OptimizationResult:
    """Build a minimal OptimizationResult; override any field by keyword."""
    fields = {
        "power_schedule_kw": [1.0] * len(mode_schedule),
        "mode_schedule": mode_schedule,
        "soc_schedule_kwh": soc_schedule_kwh,
        "total_cost": 0.0,
        "baseline_cost": 0.0,
        "savings": 0.0,
        "optimal_power_kw": 1.0,
        "optimal_mode": mode_schedule[0] if mode_schedule else "idle",
        "shadow_price_eur_kwh": 0.10,
        "price_forecast": [0.20],
        "pv_forecast": [0.0],
        "consumption_forecast": [0.5],
    }
    fields.update(overrides)
    return OptimizationResult(**fields)


def _mark_plan_executed(coord) -> None:
    """Simulate that the previous DP plan was commanded to the controller unchanged."""
    coord._effective_mode = coord._last_result.mode_schedule[0]
    coord._controller_schedule_w = coord._last_result.power_schedule_kw[0] * 1000


def _calibration(coord, action=ACTION_CHARGING, index=0):
    """One battery's calibration for one direction."""
    sid, _data = coord._battery_subentries[index]
    return coord.battery_calibrations[sid].for_action(action)


def _plan_battery_step(
    coord,
    *,
    planned_delta_kwh: float,
    actual_delta_kwh: float | None = None,
    action: str = ACTION_CHARGING,
    index: int = 0,
    step_hours: float = 1.0,
    prev_soc_kwh: float = 5.0,
    executed: bool = True,
):
    """Give one battery a previous step: what it was told, and what it did.

    Calibration scores each pack against the setpoint the dispatcher gave *it*,
    so a test states the SoC change that was planned and this works back to the
    setpoint producing it at that battery's own efficiency. ``actual_delta_kwh``
    of None leaves the pack's SoC unmeasured, for the counter-driven cases.
    """
    sid, _data = coord._battery_subentries[index]
    cfg = dict(coord._individual_battery_configs)[sid]
    charging = action == ACTION_CHARGING
    efficiency = cfg.charge_efficiency if charging else cfg.discharge_efficiency
    power_kw = (
        planned_delta_kwh / (step_hours * efficiency)
        if charging
        else planned_delta_kwh * efficiency / step_hours
    )
    signed_kw = power_kw if charging else -power_kw

    coord._last_result = _make_fake_result(
        mode_schedule=[action],
        soc_schedule_kwh=[prev_soc_kwh, prev_soc_kwh + planned_delta_kwh],
        power_schedule_kw=[signed_kw],
    )
    if coord.data is None:
        coord.data = {}
    coord.data = {**coord.data, "step_durations_hours": [step_hours]}
    coord._last_battery_setpoints[sid] = signed_kw
    coord._soc_snapshot_kwh[sid] = prev_soc_kwh
    if actual_delta_kwh is not None:
        reached = (
            prev_soc_kwh + actual_delta_kwh
            if charging
            else prev_soc_kwh - actual_delta_kwh
        )
        coord._per_battery_states[sid] = BatteryState(
            soc_kwh=reached,
            soc_percent=reached / max(cfg.capacity_kwh, 1e-9) * 100,
            power_kw=signed_kw,
            mode=action,
        )
    if executed:
        _mark_plan_executed(coord)
    return sid


def _make_two_battery_coord(hass, soc1_kwh: float, soc2_kwh: float):
    """Helper: coordinator with two identical 10 kWh batteries at given SoC levels."""
    from custom_components.battery_controller.battery_model import (
        BatteryConfig,
        BatteryState,
    )

    coord = _make_coordinator(hass)
    cfg = BatteryConfig(
        capacity_kwh=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        charge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        discharge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )
    coord._individual_battery_configs = [("bat1", cfg), ("bat2", cfg)]
    coord._per_battery_states = {
        "bat1": BatteryState(
            soc_kwh=soc1_kwh, soc_percent=soc1_kwh * 10, power_kw=0.0, mode="idle"
        ),
        "bat2": BatteryState(
            soc_kwh=soc2_kwh, soc_percent=soc2_kwh * 10, power_kw=0.0, mode="idle"
        ),
    }
    return coord


# ---------------------------------------------------------------------------

# Hybrid mode: planned charging vs PV export surplus
# ---------------------------------------------------------------------------


async def _run_hybrid_charge_case(
    hass,
    monkeypatch,
    grid_w: float,
    shadow_price: float = 0.15,
    battery_power_kw: float = 0.0,
    control_mode: str = MODE_HYBRID,
    feed_in_price: float | None = None,
):
    """Run one hybrid optimization with a 3 kW planned charge and given grid power.

    ``shadow_price`` decides whether buying the uncovered part of the plan from
    the grid is worth it (the buy price is 0.10); ``battery_power_kw`` is what
    the battery is already doing, which the grid meter reading includes.
    ``feed_in_price`` overrides the fixed feed-in price the run falls back to.
    """

    coord = _make_coordinator(hass)
    coord.control_mode = control_mode
    if feed_in_price is not None:
        coord.config[CONF_FIXED_FEED_IN_PRICE] = feed_in_price
    fixed_now = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coord.forecast_coordinator.data = {
        "pv_forecast_kw": [0.5, 0.5],
        "consumption_forecast_kw": [0.3, 0.3],
        "current_pv_kw": 0.5,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.3,
    }
    hass.states.async_set("sensor.test_price", "0.10")
    monkeypatch.setattr(coord, "_refresh_battery_config", lambda: None)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=5.0,
            soc_percent=50.0,
            power_kw=battery_power_kw,
            mode=_mode_from_power_kw(battery_power_kw),
        ),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: grid_w)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {"bat1": kw})
    monkeypatch.setattr(coord._price_model, "has_data", lambda: False)
    monkeypatch.setattr(coord._feed_in_price_model, "has_data", lambda: False)
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.10, 0.12], [fixed_now, fixed_now + timedelta(hours=1)], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.compute_step_durations_hours",
        lambda *a: [1.0, 1.0],
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: fixed_now,
    )
    live_entry = MagicMock()
    live_entry.options = {}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: live_entry)

    fake_result = OptimizationResult(
        power_schedule_kw=[3.0, 0.0],
        mode_schedule=["charging", "idle"],
        soc_schedule_kwh=[5.0, 7.8, 7.8],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=3.0,
        optimal_mode="charging",
        shadow_price_eur_kwh=shadow_price,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    coord.zero_grid_controller.get_control_action = MagicMock(
        return_value={
            "target_power_kw": 0.0,
            "target_power_w": 0.0,
            "action_mode": "idle",
            "raw_target_w": 0.0,
            "dp_schedule_w": 0.0,
            "mode": "idle",
        }
    )
    with patch(
        "custom_components.battery_controller.coordinator_optimization.optimize_battery_schedule",
        return_value=fake_result,
    ):
        data = await coord._run_optimization()
    # Handy for assertions on the state the run leaves behind for the realtime
    # loop; not part of the coordinator's own result.
    data["coordinator"] = coord
    return data


async def _run_hybrid_mode_sequence(
    hass,
    monkeypatch,
    fake_result: OptimizationResult,
    grid_sequence: list[float],
    deadband_w: float | None = None,
    control_mode: str = MODE_HYBRID,
    **coordinator_kwargs,
) -> list[str]:
    """Run hybrid optimization repeatedly on one coordinator, varying grid power.

    Used to verify hysteresis: unlike `_run_hybrid_charge_case`, which builds a
    fresh coordinator per call (so it can't observe state carried between
    realtime-update ticks), this reuses the same coordinator so the
    `_last_hybrid_idle_decision` / `_last_hybrid_charge_decision` hysteresis
    state persists across the calls in grid_sequence.

    Extra keyword arguments go to the coordinator factory, so a test can vary
    the battery (efficiency curves) or the fixed feed-in price.
    """

    coord = _make_coordinator(hass, **coordinator_kwargs)
    coord.control_mode = control_mode
    fixed_now = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coord.forecast_coordinator.data = {
        "pv_forecast_kw": [0.5, 0.5],
        "consumption_forecast_kw": [0.3, 0.3],
        "current_pv_kw": 0.5,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.3,
    }
    hass.states.async_set("sensor.test_price", "0.10")
    monkeypatch.setattr(coord, "_refresh_battery_config", lambda: None)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {"bat1": kw})
    monkeypatch.setattr(coord._price_model, "has_data", lambda: False)
    monkeypatch.setattr(coord._feed_in_price_model, "has_data", lambda: False)
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.10, 0.12], [fixed_now, fixed_now + timedelta(hours=1)], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.compute_step_durations_hours",
        lambda *a: [1.0, 1.0],
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: fixed_now,
    )
    live_entry = MagicMock()
    live_entry.options = (
        {} if deadband_w is None else {CONF_ZERO_GRID_DEADBAND_W: deadband_w}
    )
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: live_entry)

    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    coord.zero_grid_controller.get_control_action = MagicMock(
        return_value={
            "target_power_kw": 0.0,
            "target_power_w": 0.0,
            "action_mode": "idle",
            "raw_target_w": 0.0,
            "dp_schedule_w": 0.0,
            "mode": "idle",
        }
    )

    modes: list[str] = []
    with patch(
        "custom_components.battery_controller.coordinator_optimization.optimize_battery_schedule",
        return_value=fake_result,
    ):
        for grid_w in grid_sequence:
            monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda gw=grid_w: gw)
            data = await coord._run_optimization()
            modes.append(data["optimal_mode"])
    return modes


# A measured home-battery curve, where the representative scalar and the curve
# disagree sharply. The 5..95 % mean is 0.8704 per direction, but the curve is
# worth 0.900 at 1 kW: it is dominated by the inverter's idle loss at the low
# end and flat from ~0.4 kW up. Thresholds derived from the scalar are
# therefore ~4 % pessimistic at the powers real decisions are taken at.
_MEASURED_CURVE = (
    "0.05:0.623, 0.1:0.764, 0.2:0.857, 0.3:0.890, "
    "0.5:0.909, 0.8:0.908, 1.2:0.892, 1.5:0.878"
)


_CURVE_BATTERY = {
    "battery_subentries": [
        (
            "bat1",
            {
                CONF_MAX_CHARGE_POWER_KW: 1.2,
                CONF_MAX_DISCHARGE_POWER_KW: 1.2,
                CONF_MIN_SOC_PERCENT: 10.0,
                CONF_MAX_SOC_PERCENT: 100.0,
                CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                CONF_CHARGE_EFFICIENCY_CURVE: _MEASURED_CURVE,
                CONF_DISCHARGE_EFFICIENCY_CURVE: _MEASURED_CURVE,
            },
        )
    ],
}


def _discharge_plan_result(shadow_price: float) -> OptimizationResult:
    """Optimizer result planning a discharge now (sell before prices fall)."""
    return OptimizationResult(
        power_schedule_kw=[-1.0, 0.0],
        mode_schedule=["discharging", "idle"],
        soc_schedule_kwh=[5.0, 4.0, 4.0],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=-1.0,
        optimal_mode="discharging",
        shadow_price_eur_kwh=shadow_price,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )


def _idle_plan_result(shadow_price: float) -> OptimizationResult:
    """Optimizer result planning idle now and charging later (cheap surplus)."""
    return OptimizationResult(
        power_schedule_kw=[0.0, 3.0],
        mode_schedule=["idle", "charging"],
        soc_schedule_kwh=[5.0, 5.0, 7.8],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=0.0,
        optimal_mode="idle",
        shadow_price_eur_kwh=shadow_price,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )


def _hour_coded_model(recorder: list[dict] | None = None):
    """Price model whose forecast encodes the local hour it is predicting.

    Local hour H becomes 1.0 + H/100 EUR/kWh, so any misalignment between the
    hours the model is asked for and the steps its answer lands on is directly
    readable from the resulting series. The model buckets by local hour-of-day,
    which is why the coding is local too.
    """

    def _forecast(hours, start_time=None, ghi_forecast=None, wind_forecast=None):
        if recorder is not None:
            recorder.append(
                {
                    "hours": hours,
                    "start_time": start_time,
                    "ghi_forecast": ghi_forecast,
                    "wind_forecast": wind_forecast,
                }
            )
        # Same default as PriceForecastModel.forecast: the current local hour.
        start = start_time or dt_util.now().replace(minute=0, second=0, microsecond=0)
        return [1.0 + (start + timedelta(hours=h)).hour / 100 for h in range(hours)]

    model = MagicMock()
    model.has_data = lambda: True
    model.forecast = _forecast
    return model


def _quarter_hourly_day_ahead_run(h) -> None:
    """Set up a run like a 15-minute price sensor published through midnight.

    13:22 local, prices known through 23:45 local: 43 live steps covering a
    non-integral number of hours from the top of the current hour. The
    remaining 101 steps of the 36-hour horizon come from the price model.
    """
    h.now = datetime(2026, 8, 12, 11, 22, 34, tzinfo=timezone.utc)
    h.price_interval = 15
    h.price_start_times = [
        datetime(2026, 8, 12, 11, 15, tzinfo=timezone.utc) + timedelta(minutes=15 * i)
        for i in range(43)
    ]
    h.prices = [0.20] * 43
    h.price_model_has_data = True
    h.real_step_durations = True
    h.forecast_data = {
        "pv_forecast_kw": [0.0] * 144,
        "consumption_forecast_kw": [0.5] * 144,
        "forecast_interval_minutes": 15,
        "forecast_start_utc": h.now,
        "current_pv_kw": 0.0,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.5,
    }
    h.result = _make_fake_result(
        mode_schedule=["idle"] * 144, soc_schedule_kwh=[5.0] * 145
    )


def _coordinator_with_counters(hass, capacity_kwh=10.0, soc_state="50"):
    """Coordinator whose battery subentry carries kWh throughput counters."""
    coord = _make_coordinator(hass)
    coord._battery_subentries = [
        (
            "bat1",
            {
                CONF_MAX_CHARGE_POWER_KW: 5.0,
                CONF_MAX_DISCHARGE_POWER_KW: 5.0,
                CONF_MIN_SOC_PERCENT: 10.0,
                CONF_MAX_SOC_PERCENT: 90.0,
                CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                CONF_BATTERY_ENERGY_CHARGED_SENSOR: "sensor.bat_charged",
                CONF_BATTERY_ENERGY_DISCHARGED_SENSOR: "sensor.bat_discharged",
            },
        )
    ]
    coord._individual_battery_configs = [
        ("bat1", BatteryConfig(capacity_kwh=capacity_kwh))
    ]
    hass.states.async_set("sensor.test_soc", soc_state, {"unit_of_measurement": "%"})
    return coord


def _start_commanded_window(coord, start):
    """Open a step baseline whose commanded energy is tracked segment by segment."""
    coord._soc_snapshot_time = start
    coord._commanded_since = start
    coord._commanded = {}
    coord._active_since = start


def _discharge_result(power_kw: float, shadow: float) -> OptimizationResult:
    return OptimizationResult(
        power_schedule_kw=[power_kw],
        mode_schedule=[ACTION_DISCHARGING],
        soc_schedule_kwh=[5.0, 5.0 + power_kw * 0.25],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=power_kw,
        optimal_mode=ACTION_DISCHARGING,
        shadow_price_eur_kwh=shadow,
        price_forecast=[0.35],
        pv_forecast=[0.0],
        consumption_forecast=[1.5],
    )
