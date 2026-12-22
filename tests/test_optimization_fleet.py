"""Tests for sensor readings and the battery fleet of the coordinator."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.battery_controller.battery_model import (
    BatteryConfig,
    BatteryState,
)
from custom_components.battery_controller.const import (
    CONF_BATTERY_POWER_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CONTROL_MODE,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_GRID_POWER_KW,
    CONF_MAX_SOC_PERCENT,
    CONF_MIN_SOC_PERCENT,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_PRICE_SENSOR,
    CONF_ROUND_TRIP_EFFICIENCY,
    MODE_FOLLOW_SCHEDULE,
    MODE_ZERO_GRID,
)
from custom_components.battery_controller.coordinator_optimization import (
    OptimizationCoordinator,
)

from .conftest import make_optimization_coordinator
from .optimization_helpers import (
    _make_coordinator,
    _make_dc_coordinator,
    _make_fake_result,
    _make_two_battery_coord,
    _plan_battery_step,
)


def test_get_realtime_grid_w_no_sensors(hass):
    """_get_realtime_grid_w returns None when no power sensors configured."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = []
    coord._power_production_sensors = []
    assert coord._get_realtime_grid_w() is None


def test_get_realtime_grid_w_with_sensors(hass):
    """_get_realtime_grid_w reads sensors and returns net grid power."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.consumption"]
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.consumption", "500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.production", "200", {"unit_of_measurement": "W"})

    result = coord._get_realtime_grid_w()
    assert result == pytest.approx(300.0)


def test_get_realtime_grid_w_kw_unit_conversion(hass):
    """_get_realtime_grid_w converts kW sensors to W (, 678-679)."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.consumption_kw"]
    coord._power_production_sensors = ["sensor.production_kw"]

    hass.states.async_set("sensor.consumption_kw", "0.5", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.production_kw", "0.2", {"unit_of_measurement": "kW"})

    result = coord._get_realtime_grid_w()
    assert result == pytest.approx(300.0)


def test_get_realtime_grid_w_all_sensors_unavailable_returns_none(hass):
    """All configured sensors unavailable must yield None, not a fictitious 0 W.

    Callers (realtime loop, full optimizer run) treat None as "no live
    reading" and fall back appropriately; 0.0 would be acted upon as a real
    balanced-grid measurement.
    """
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.consumption"]
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.consumption", "unavailable")
    hass.states.async_set("sensor.production", "unknown")

    assert coord._get_realtime_grid_w() is None


def test_get_realtime_grid_w_partial_unavailable_returns_none(hass):
    """Half a meter is not a grid reading: 200 W export may be 3 kW import."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.consumption"]
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.consumption", "unavailable")
    hass.states.async_set("sensor.production", "200", {"unit_of_measurement": "W"})

    assert coord._get_realtime_grid_w() is None


def test_split_setpoint_no_batteries(hass):
    """_split_setpoint returns empty dict when no battery subentries."""
    coord = _make_coordinator(hass)
    coord._individual_battery_configs = []
    assert coord._split_setpoint(1.0) == {}


def test_split_setpoint_charging(hass):
    """_split_setpoint proportionally splits charge when SoC gap >= threshold."""
    from custom_components.battery_controller.battery_model import (
        BatteryConfig,
        BatteryState,
    )

    coord = _make_coordinator(hass)
    cfg1 = BatteryConfig(
        capacity_kwh=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        charge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        discharge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )
    cfg2 = BatteryConfig(
        capacity_kwh=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        charge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        discharge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )
    coord._individual_battery_configs = [("bat1", cfg1), ("bat2", cfg2)]
    coord._per_battery_states = {
        "bat1": BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"),
        "bat2": BatteryState(soc_kwh=7.0, soc_percent=70.0, power_kw=0.0, mode="idle"),
    }

    result = coord._split_setpoint(2.0)  # 2 kW charging
    assert "bat1" in result
    assert "bat2" in result
    # bat1 has more headroom (9-5=4) than bat2 (9-7=2) → bat1 gets 2/3
    total = result["bat1"] + result["bat2"]
    assert total == pytest.approx(2.0, abs=0.01)


def test_split_setpoint_discharging(hass):
    """_split_setpoint sends full discharge to single battery when gap < threshold."""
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
    coord._individual_battery_configs = [("bat1", cfg)]
    coord._per_battery_states = {
        "bat1": BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"),
    }

    result = coord._split_setpoint(-1.0)  # 1 kW discharging
    assert result["bat1"] == pytest.approx(-1.0, abs=0.01)


def test_split_setpoint_idle(hass):
    """_split_setpoint returns zeros for idle."""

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
    coord._individual_battery_configs = [("bat1", cfg)]
    coord._per_battery_states = {}

    result = coord._split_setpoint(0.0)
    assert result["bat1"] == 0.0


def test_get_current_battery_state_no_subentries(hass):
    """get_current_battery_state returns default when no subentries."""
    coord = _make_coordinator(hass)
    coord._individual_battery_configs = []

    state = coord.get_current_battery_state()
    assert state.soc_percent == 50.0
    assert state.power_kw == 0.0


def test_get_current_battery_state_with_sensors(hass):
    """get_current_battery_state reads sensors and returns combined state."""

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
    coord._individual_battery_configs = [("bat1", cfg)]
    coord._battery_subentries = [("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.soc"})]

    hass.states.async_set("sensor.soc", "60")

    state = coord.get_current_battery_state()
    assert state.soc_percent == pytest.approx(60.0)
    assert state.soc_kwh == pytest.approx(6.0)


@pytest.mark.asyncio
async def test_async_setup_with_soc_sensor(hass):
    """async_setup with a battery SoC sensor registers SoC state tracking."""

    weather_coordinator = MagicMock()
    weather_coordinator.data = {}
    forecast_coordinator = MagicMock()
    forecast_coordinator.data = None
    forecast_coordinator.async_add_listener = MagicMock(return_value=lambda: None)

    config = {
        "entry_id": "test-entry",
        CONF_PRICE_SENSOR: "sensor.test_price",
        CONF_CONTROL_MODE: MODE_FOLLOW_SCHEDULE,
        CONF_FIXED_FEED_IN_PRICE: 0.07,
        CONF_POWER_CONSUMPTION_SENSORS: [],
        CONF_POWER_PRODUCTION_SENSORS: [],
        "battery_subentries": [
            (
                "bat1",
                {
                    CONF_MAX_CHARGE_POWER_KW: 1.2,
                    CONF_MAX_DISCHARGE_POWER_KW: 1.2,
                    CONF_ROUND_TRIP_EFFICIENCY: 0.92,
                    CONF_MIN_SOC_PERCENT: 10.0,
                    CONF_MAX_SOC_PERCENT: 90.0,
                    CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                },
            )
        ],
    }

    coord = OptimizationCoordinator(
        hass, weather_coordinator, forecast_coordinator, config
    )
    coord._price_model = MagicMock()
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model = MagicMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()

    soc_tracked = []
    with (
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_time_interval",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_state_change_event",
            side_effect=lambda h, ids, cb: soc_tracked.extend(ids) or (lambda: None),
        ),
    ):
        await coord.async_setup()

    assert "sensor.test_soc" in soc_tracked


def test_get_realtime_grid_w_value_error_skipped(hass):
    """_get_realtime_grid_w skips sensors that cannot be converted to float."""

    coord = make_optimization_coordinator(
        hass,
        battery_subentries=[],
        power_consumption_sensors=["sensor.bad_consumption"],
        power_production_sensors=["sensor.bad_production"],
    )

    hass.states.async_set("sensor.bad_consumption", "not_a_number")
    hass.states.async_set("sensor.bad_production", "also_bad")

    result = coord._get_realtime_grid_w()
    # Both sensors unreadable → no live reading (None), not a fictitious 0 W
    assert result is None


def test_read_battery_state_kwh_soc_unit(hass):
    """_read_battery_state reads SoC in kWh when unit_of_measurement is kWh."""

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
    subentry_data = {CONF_BATTERY_SOC_SENSOR: "sensor.soc_kwh"}
    hass.states.async_set("sensor.soc_kwh", "7.5", {"unit_of_measurement": "kWh"})

    state = coord._read_battery_state(subentry_data, cfg, 50.0)
    assert state.soc_kwh == pytest.approx(7.5)
    assert state.soc_percent == pytest.approx(75.0)


def test_read_battery_state_fallback_soc_when_unavailable(hass):
    """_read_battery_state uses fallback SoC when sensor is unavailable."""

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
    subentry_data = {CONF_BATTERY_SOC_SENSOR: "sensor.unavailable_soc"}
    hass.states.async_set("sensor.unavailable_soc", "unavailable")

    state = coord._read_battery_state(subentry_data, cfg, 65.0)
    assert state.soc_percent == pytest.approx(65.0)
    assert state.soc_kwh == pytest.approx(6.5)


def test_read_battery_state_no_soc_sensor_uses_fallback(hass):
    """_read_battery_state uses fallback SoC when no sensor key in subentry."""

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
    # No CONF_BATTERY_SOC_SENSOR in subentry_data — else branch uses fallback via get_sensor_value
    subentry_data = {}

    state = coord._read_battery_state(subentry_data, cfg, 40.0)
    assert state.soc_percent == pytest.approx(40.0)
    assert state.soc_kwh == pytest.approx(4.0)


def test_read_battery_state_charging_mode_w_unit(hass):
    """_read_battery_state detects charging mode from W-unit power sensor."""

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
    subentry_data = {
        CONF_BATTERY_SOC_SENSOR: "sensor.soc",
        CONF_BATTERY_POWER_SENSOR: "sensor.power_w",
    }
    hass.states.async_set("sensor.soc", "50")
    hass.states.async_set("sensor.power_w", "1500", {"unit_of_measurement": "W"})
    coord._last_battery_setpoints[""] = 1.5  # simulate previous run setpoint

    state = coord._read_battery_state(subentry_data, cfg, 50.0)
    assert state.mode == "charging"
    assert state.power_kw == pytest.approx(1.5)


def test_read_battery_state_discharging_mode_kw_unit(hass):
    """_read_battery_state detects discharging from kW-unit power sensor."""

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
    subentry_data = {
        CONF_BATTERY_SOC_SENSOR: "sensor.soc",
        CONF_BATTERY_POWER_SENSOR: "sensor.power_kw",
    }
    hass.states.async_set("sensor.soc", "50")
    hass.states.async_set("sensor.power_kw", "-2.5", {"unit_of_measurement": "kW"})
    coord._last_battery_setpoints[""] = -2.5  # simulate previous run setpoint

    state = coord._read_battery_state(subentry_data, cfg, 50.0)
    assert state.mode == "discharging"
    assert state.power_kw == pytest.approx(-2.5)


def test_read_battery_state_unknown_unit_warns(hass):
    """_read_battery_state logs a warning for unknown power sensor unit."""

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
    subentry_data = {
        CONF_BATTERY_SOC_SENSOR: "sensor.soc",
        CONF_BATTERY_POWER_SENSOR: "sensor.power_va",
    }
    hass.states.async_set("sensor.soc", "50")
    # Value "2.5" treated as kW (unknown unit treated as kW per warning message)
    hass.states.async_set("sensor.power_va", "2.5", {"unit_of_measurement": "VA"})

    # Should not raise; treats value as kW and logs a warning
    state = coord._read_battery_state(subentry_data, cfg, 50.0)
    assert state.power_kw == pytest.approx(2.5)


def test_get_current_battery_state_charging_mode(hass):
    """get_current_battery_state returns charging when combined power > threshold."""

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
    coord._individual_battery_configs = [("bat1", cfg)]
    coord._battery_subentries = [("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.soc"})]
    coord._last_battery_setpoints = {"bat1": 2.0}  # simulate previous run setpoint

    hass.states.async_set("sensor.soc", "50")
    # Simulate charging: positive power_kw (internal convention positive=charge)
    # We do this by setting per_battery_states directly after reading
    import unittest.mock as um

    with patch.object(
        coord,
        "_read_battery_state",
        return_value=um.MagicMock(
            soc_kwh=5.0, soc_percent=50.0, power_kw=2.0, mode="charging"
        ),
    ):
        state = coord.get_current_battery_state()

    assert state.mode == "charging"


def test_get_current_battery_state_discharging_mode(hass):
    """get_current_battery_state returns discharging when combined power < -threshold."""

    import unittest.mock as um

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
    coord._individual_battery_configs = [("bat1", cfg)]
    coord._battery_subentries = [("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.soc"})]
    coord._last_battery_setpoints = {"bat1": -2.0}  # simulate previous run setpoint
    hass.states.async_set("sensor.soc", "50")

    with patch.object(
        coord,
        "_read_battery_state",
        return_value=um.MagicMock(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-2.0, mode="discharging"
        ),
    ):
        state = coord.get_current_battery_state()

    assert state.mode == "discharging"


@pytest.mark.asyncio
async def test_handle_realtime_update_stable_setpoint_updates_battery_state(
    hass, monkeypatch
):
    """Stable setpoint still updates battery state when power changes."""

    coord = _make_coordinator(hass)
    old_battery_state = BatteryState(
        soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"
    )
    coord.data = {
        "control_action": {
            "target_power_kw": 1.0,
            "action_mode": "charging",
            "raw_target_w": 1000.0,
            "dp_schedule_w": 1000.0,
            "mode": "follow_schedule",
        },
        "battery_state": old_battery_state,
        "per_battery_states": {},
    }
    coord._last_result = MagicMock()
    coord._effective_mode = "charging"
    coord._controller_schedule_w = 1000.0

    new_battery_state = BatteryState(
        soc_kwh=5.0, soc_percent=50.0, power_kw=-1.2, mode="charging"
    )
    monkeypatch.setattr(coord, "get_current_battery_state", lambda: new_battery_state)
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -200.0)
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    # Same target_power_kw as cached → setpoint_stable
    coord.zero_grid_controller.get_control_action = MagicMock(
        return_value={
            "target_power_kw": 1.0,  # unchanged
            "action_mode": "charging",
            "raw_target_w": 1000.0,
            "dp_schedule_w": 1000.0,
            "mode": "follow_schedule",
        }
    )

    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    # Battery state should be updated even though setpoint was stable
    assert updated
    assert updated[-1]["battery_state"] is new_battery_state


def test_split_setpoint_charging_zero_headroom(hass):
    """_split_setpoint returns 0 when the concentrated battery is already at max SoC."""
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
        min_soc_percent=0.0,
        max_soc_percent=100.0,
    )
    coord._individual_battery_configs = [("bat1", cfg)]
    # Battery is at max SoC → headroom = 0
    coord._per_battery_states = {
        "bat1": BatteryState(
            soc_kwh=10.0, soc_percent=100.0, power_kw=0.0, mode="idle"
        ),
    }

    result = coord._split_setpoint(1.0)
    assert result["bat1"] == pytest.approx(0.0)


def test_split_setpoint_discharging_zero_available(hass):
    """_split_setpoint returns 0 when the concentrated battery is already at min SoC."""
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
        min_soc_percent=0.0,
        max_soc_percent=100.0,
    )
    coord._individual_battery_configs = [("bat1", cfg)]
    # Battery is at min SoC → available = 0
    coord._per_battery_states = {
        "bat1": BatteryState(soc_kwh=0.0, soc_percent=0.0, power_kw=0.0, mode="idle"),
    }

    result = coord._split_setpoint(-1.0)
    assert result["bat1"] == pytest.approx(0.0)


def test_refresh_battery_config_with_entry(hass, monkeypatch):
    """_refresh_battery_config re-reads BatteryConfig from live subentry data."""

    coord = _make_coordinator(hass)
    coord._battery_subentries = [("bat1", {})]

    mock_subentry = MagicMock()
    mock_subentry.data = {
        CONF_MAX_CHARGE_POWER_KW: 2.0,
        CONF_MAX_DISCHARGE_POWER_KW: 2.0,
        CONF_ROUND_TRIP_EFFICIENCY: 0.90,
        CONF_MIN_SOC_PERCENT: 10.0,
        CONF_MAX_SOC_PERCENT: 90.0,
    }

    mock_entry = MagicMock()
    mock_entry.subentries = {"bat1": mock_subentry}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: mock_entry)

    coord._refresh_battery_config()

    assert len(coord._individual_battery_configs) == 1
    sid, cfg = coord._individual_battery_configs[0]
    assert sid == "bat1"
    assert cfg.max_charge_power_kw == pytest.approx(2.0)


def test_refresh_battery_config_no_entry(hass, monkeypatch):
    """_refresh_battery_config returns early when entry is not found."""
    coord = _make_coordinator(hass)
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: None)
    before = coord.battery_config

    coord._refresh_battery_config()

    # The previous configuration is kept rather than replaced by defaults.
    assert coord.battery_config is before


def test_refresh_battery_config_preserves_dc_pv_overlay(hass, monkeypatch):
    """_refresh_battery_config must re-apply the DC-PV overlay after rebuilding."""
    coord = _make_dc_coordinator(hass)

    mock_subentry = MagicMock()
    mock_subentry.data = {
        CONF_MAX_CHARGE_POWER_KW: 2.0,
        CONF_MAX_DISCHARGE_POWER_KW: 2.0,
        CONF_ROUND_TRIP_EFFICIENCY: 0.90,
        CONF_MIN_SOC_PERCENT: 10.0,
        CONF_MAX_SOC_PERCENT: 90.0,
    }
    mock_entry = MagicMock()
    mock_entry.subentries = {"bat1": mock_subentry}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: mock_entry)

    coord._refresh_battery_config()

    assert coord.battery_config.max_charge_power_kw == pytest.approx(2.0)
    assert coord.battery_config.pv_dc_coupled is True
    assert coord.battery_config.pv_dc_peak_power_kwp == pytest.approx(3.5)


def test_split_setpoint_concentrate_small_charge(hass):
    """Below gap threshold: full charge setpoint goes to lowest-rel_soc battery."""
    # bat1 rel_soc=(5-1)/8=0.5, bat2 rel_soc=(5.2-1)/8=0.525 → gap=0.025 < 0.10
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    result = coord._split_setpoint(0.1, "follow_schedule")  # 100 W charge
    # bat1 has lower rel_soc → gets the setpoint; bat2 stays at 0
    assert result["bat1"] == pytest.approx(0.1, abs=1e-6)
    assert result["bat2"] == pytest.approx(0.0, abs=1e-6)


def test_split_setpoint_concentrate_small_discharge(hass):
    """Below gap threshold: full discharge setpoint goes to highest-rel_soc battery."""
    # bat1 rel_soc=0.5, bat2 rel_soc=0.525 → gap=0.025 < 0.10
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    result = coord._split_setpoint(-0.1, "follow_schedule")  # 100 W discharge
    # bat2 has higher rel_soc → gets the discharge
    assert result["bat2"] == pytest.approx(-0.1, abs=1e-6)
    assert result["bat1"] == pytest.approx(0.0, abs=1e-6)


def test_split_setpoint_proportional_above_gap(hass):
    """Above split threshold: proportional split is used to rebalance SoC."""
    # bat1 rel_soc=(3-1)/8=0.25, bat2 rel_soc=(7-1)/8=0.75 → gap=0.5 >= 0.10
    coord = _make_two_battery_coord(hass, soc1_kwh=3.0, soc2_kwh=7.0)
    result = coord._split_setpoint(2.0, "follow_schedule")
    # Both batteries should receive power
    assert result["bat1"] > 0
    assert result["bat2"] > 0
    assert result["bat1"] + result["bat2"] == pytest.approx(2.0, abs=0.01)
    # bat1 has more headroom (9-3=6) vs bat2 (9-7=2) → bat1 gets more
    assert result["bat1"] > result["bat2"]


def test_split_setpoint_overflow_redistribution(hass):
    """Power overflow above max_charge_power is redistributed to the other battery."""
    from custom_components.battery_controller.battery_model import (
        BatteryConfig,
        BatteryState,
    )

    coord = _make_coordinator(hass)
    cfg_small = BatteryConfig(
        capacity_kwh=5.0,
        max_charge_power_kw=1.0,  # low max
        max_discharge_power_kw=5.0,
        charge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        discharge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )
    cfg_large = BatteryConfig(
        capacity_kwh=5.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        charge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        discharge_efficiency_curve=f"{math.sqrt(0.9):.4f}",
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )
    # rel_soc: bat1=(2.5-0.5)/4=0.5, bat2=(3.0-0.5)/4=0.625 → gap=0.125 >= 0.05 → proportional
    coord._individual_battery_configs = [("bat1", cfg_small), ("bat2", cfg_large)]
    coord._per_battery_states = {
        "bat1": BatteryState(soc_kwh=2.5, soc_percent=50.0, power_kw=0.0, mode="idle"),
        "bat2": BatteryState(soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"),
    }
    result = coord._split_setpoint(4.0, "follow_schedule")
    # bat1 capped at 1 kW, bat2 absorbs remainder → total must equal 4 kW
    assert result["bat1"] == pytest.approx(1.0, abs=0.01)
    assert result["bat1"] + result["bat2"] == pytest.approx(4.0, abs=0.01)


def test_split_setpoint_zero_grid_closest_to_midpoint(hass):
    """Zero-grid: concentrate on battery closest to 50% rel_soc."""
    # bat1 rel_soc=0.5 (exact mid), bat2 rel_soc=0.525 → gap=0.025 < 0.10
    # zero_grid should pick bat1 (closer to 50%)
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    result = coord._split_setpoint(0.1, "zero_grid")
    assert result["bat1"] == pytest.approx(0.1, abs=1e-6)
    assert result["bat2"] == pytest.approx(0.0, abs=1e-6)


def test_split_setpoint_zero_grid_discharge_same_battery(hass):
    """Zero-grid: same battery used for discharge as for charge (no direction switch)."""
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    # First call: charge → bat1 selected (closest to 50%)
    coord._split_setpoint(0.1, "zero_grid")
    active_after_charge = coord._dispatcher.zero_grid_active
    # Second call: discharge → should stay on same battery (hysteresis, gap still < 0.10)
    coord._split_setpoint(-0.1, "zero_grid")
    assert coord._dispatcher.zero_grid_active == active_after_charge


def test_split_setpoint_hysteresis_prevents_switch(hass):
    """Active battery is not replaced unless challenger advantage exceeds hysteresis."""
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    # Initial selection for scheduled charge: bat1 (rel_soc=0.5 < 0.525)
    coord._split_setpoint(0.1, "follow_schedule")
    assert coord._dispatcher.scheduled_active == "bat1"
    # Nudge bat2 slightly lower but advantage still within hysteresis (< 0.05)

    coord._per_battery_states["bat2"] = BatteryState(
        soc_kwh=4.7, soc_percent=47.0, power_kw=0.0, mode="idle"
    )
    # bat2 rel_soc=(4.7-1)/8=0.4625, bat1=0.5 → advantage=0.0375 < 0.05 hysteresis
    # gap=0.0375 < 0.10 → still in concentration mode
    coord._split_setpoint(0.1, "follow_schedule")
    assert coord._dispatcher.scheduled_active == "bat1"  # no switch


def test_split_setpoint_hysteresis_allows_switch(hass):
    """Active battery switches when challenger advantage exceeds hysteresis (gap still < split threshold)."""
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    coord._split_setpoint(0.1, "follow_schedule")
    assert coord._dispatcher.scheduled_active == "bat1"
    # Drop bat2 so advantage = 0.5 - 0.3875 = 0.1125 > 0.05 hysteresis, gap=0.1125 > 0.10 split
    # → need gap in (0.05, 0.10): bat2 at rel_soc such that advantage > 0.05 but gap < 0.10
    # bat2 rel_soc = 0.5 - 0.07 = 0.43 → advantage=0.07 > 0.05, gap=0.07 < 0.10

    # rel_soc=0.43 → soc_kwh = 0.43*8 + 1 = 4.44
    coord._per_battery_states["bat2"] = BatteryState(
        soc_kwh=4.44, soc_percent=44.4, power_kw=0.0, mode="idle"
    )
    coord._split_setpoint(0.1, "follow_schedule")
    assert coord._dispatcher.scheduled_active == "bat2"  # switched


def test_split_setpoint_gap_resets_active_battery(hass):
    """When gap crosses split threshold, active battery state is cleared for fresh selection."""
    coord = _make_two_battery_coord(hass, soc1_kwh=5.0, soc2_kwh=5.2)
    coord._split_setpoint(0.1, "follow_schedule")
    assert coord._dispatcher.scheduled_active == "bat1"
    # Force SoC gap >= 0.10

    coord._per_battery_states["bat2"] = BatteryState(
        soc_kwh=7.5, soc_percent=75.0, power_kw=0.0, mode="idle"
    )
    # bat1 rel_soc=0.5, bat2 rel_soc=(7.5-1)/8=0.8125 → gap=0.3125 >= 0.10
    coord._split_setpoint(0.1, "follow_schedule")
    # Gap crossed threshold → proportional split → active battery reset to None
    assert coord._dispatcher.scheduled_active is None


def test_grid_power_kw_sensor_converted(hass):
    """kW grid sensors are converted to W."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.grid_kw"]
    hass.states.async_set("sensor.grid_kw", "1.5", {"unit_of_measurement": "kW"})
    assert coord._get_realtime_grid_w() == pytest.approx(1500.0)


def test_grid_power_unknown_unit_skipped(hass, caplog):
    """A grid sensor with an unrecognized unit is not misread as W."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.grid_mw", "sensor.grid_w"]
    hass.states.async_set("sensor.grid_mw", "2.0", {"unit_of_measurement": "MW"})
    hass.states.async_set("sensor.grid_w", "300", {"unit_of_measurement": "W"})
    assert coord._get_realtime_grid_w() is None
    assert "unexpected unit 'MW'" in caplog.text
    # Warning is emitted only once per sensor
    caplog.clear()
    coord._get_realtime_grid_w()
    assert "unexpected unit" not in caplog.text


def test_soc_sensor_in_wh_converted(hass):
    """A Wh SoC sensor is converted to kWh."""
    coord = _make_coordinator(hass)
    hass.states.async_set("sensor.test_soc", "5000", {"unit_of_measurement": "Wh"})
    sid, subentry = coord._battery_subentries[0]
    cfg = dict(coord._individual_battery_configs)[sid]
    state = coord._read_battery_state(subentry, cfg)
    assert state.soc_kwh == pytest.approx(5.0)
    assert state.soc_percent == pytest.approx(50.0)


def test_concentrate_redistributes_when_winner_full(hass):
    """A full concentration winner must not drop the charge setpoint."""
    # bat1 full (9.0 = max SoC), bat2 nearly full; gap below split threshold.
    coord = _make_two_battery_coord(hass, soc1_kwh=9.0, soc2_kwh=8.7)
    # Selection hysteresis keeps the previously active (now full) battery.
    coord._dispatcher.zero_grid_active = "bat1"
    result = coord._split_setpoint(1.0, MODE_ZERO_GRID)
    # bat1 has no headroom; the setpoint must go to bat2 instead of vanishing.
    assert result["bat1"] == pytest.approx(0.0, abs=1e-6)
    assert result["bat2"] == pytest.approx(1.0, abs=1e-6)


def test_concentrate_redistributes_when_winner_empty(hass):
    """An empty concentration winner must not drop the discharge setpoint."""
    # bat1 empty (1.0 = min SoC), bat2 slightly above; gap below split threshold.
    coord = _make_two_battery_coord(hass, soc1_kwh=1.0, soc2_kwh=1.3)
    coord._dispatcher.zero_grid_active = "bat1"
    result = coord._split_setpoint(-1.0, MODE_ZERO_GRID)
    assert result["bat1"] == pytest.approx(0.0, abs=1e-6)
    assert result["bat2"] == pytest.approx(-1.0, abs=1e-6)


@pytest.mark.asyncio
async def test_price_change_from_zero_uses_absolute_threshold(hass, monkeypatch):
    """A price moving away from exactly 0 must still trigger re-optimization."""
    coordinator = _make_coordinator(hass)

    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coordinator._last_price = 0.0  # free hour
    coordinator._last_period_start = period

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.05], [period], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period + timedelta(minutes=5),
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_mock = MagicMock()
    old_mock.state = "0.0"
    new_mock = MagicMock()
    new_mock.state = "0.05"
    event = MagicMock()
    event.data = {"old_state": old_mock, "new_state": new_mock}

    coordinator._handle_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called, "absolute threshold should trigger from a zero price"
    assert coordinator._last_price == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_price_change_from_zero_small_change_updates_price(hass, monkeypatch):
    """Tiny changes from 0 do not trigger, but _last_price must still update."""
    coordinator = _make_coordinator(hass)

    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coordinator._last_price = 0.0
    coordinator._last_period_start = period

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.001], [period], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period + timedelta(minutes=5),
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_mock = MagicMock()
    old_mock.state = "0.0"
    new_mock = MagicMock()
    new_mock.state = "0.001"
    event = MagicMock()
    event.data = {"old_state": old_mock, "new_state": new_mock}

    coordinator._handle_price_change(event)
    await hass.async_block_till_done()

    assert not refresh_called
    # Previously _last_price stayed stuck at 0 because the whole branch was
    # skipped for a zero price.
    assert coordinator._last_price == pytest.approx(0.001)


def test_entry_level_grid_cap_reaches_optimizer_config(hass):
    """The grid capacity cap lives on the entry, not on a battery subentry.

    BatteryConfig.from_subentry cannot read it and aggregate_battery_configs
    treats an unset per-battery cap as "unlimited", so without the overlay the
    configured cap silently never reached calculate_step_cost.
    """
    coordinator = _make_coordinator(hass)
    assert coordinator.battery_config.max_grid_power_kw == 0.0

    coordinator.config[CONF_MAX_GRID_POWER_KW] = 17.0
    coordinator._apply_entry_level_config()

    assert coordinator.battery_config.max_grid_power_kw == pytest.approx(17.0)


def test_entry_level_grid_cap_survives_config_refresh(hass, monkeypatch):
    """_refresh_battery_config rebuilds the aggregate; the cap must be re-applied."""
    coordinator = _make_coordinator(hass)
    coordinator.config[CONF_MAX_GRID_POWER_KW] = 17.0

    subentry = MagicMock()
    subentry.data = {
        CONF_MAX_CHARGE_POWER_KW: 1.2,
        CONF_MAX_DISCHARGE_POWER_KW: 1.2,
        CONF_MIN_SOC_PERCENT: 10.0,
        CONF_MAX_SOC_PERCENT: 100.0,
    }
    entry = MagicMock()
    entry.subentries = {"bat1": subentry}
    monkeypatch.setattr(
        coordinator.hass.config_entries, "async_get_entry", lambda _id: entry
    )

    coordinator._refresh_battery_config()

    assert coordinator.battery_config.max_grid_power_kw == pytest.approx(17.0)


def test_refresh_battery_config_updates_zero_grid_controller(hass, monkeypatch):
    """The real-time controller must clamp with the refreshed limits.

    It holds its own reference, so rebinding coordinator.battery_config alone
    left the ~5 s control loop clamping on setup-time SoC limits and power
    ratings for as long as the integration stayed loaded.
    """
    coordinator = _make_coordinator(hass)
    assert coordinator.zero_grid_controller.battery_config is coordinator.battery_config

    subentry = MagicMock()
    subentry.data = {
        CONF_MAX_CHARGE_POWER_KW: 3.5,
        CONF_MAX_DISCHARGE_POWER_KW: 3.5,
        CONF_MIN_SOC_PERCENT: 20.0,
        CONF_MAX_SOC_PERCENT: 80.0,
    }
    entry = MagicMock()
    entry.subentries = {"bat1": subentry}
    monkeypatch.setattr(
        coordinator.hass.config_entries, "async_get_entry", lambda _id: entry
    )

    coordinator._refresh_battery_config()

    controller_cfg = coordinator.zero_grid_controller.battery_config
    assert controller_cfg is coordinator.battery_config
    assert controller_cfg.max_charge_power_kw == pytest.approx(3.5)
    # A setpoint above the new rating must now be clamped to it.
    assert coordinator.zero_grid_controller._calculate_follow_schedule(
        5000.0, controller_cfg.min_soc_kwh + 1.0
    ) == pytest.approx(3500.0)


@pytest.mark.asyncio
async def test_pv_forecast_aligned_to_price_steps_on_mid_period_run(
    hass, optimization_run
):
    """A mid-period run must not shift the PV series onto later steps.

    The forecast pipeline anchors its quarter-hourly series to the current
    quarter; with hourly prices a run at HH:30 therefore starts half a period
    after the DP's own step grid. Resampling by interval length alone handed
    each step the production of the following half hour.
    """
    h = optimization_run()
    h.now = datetime(2026, 3, 21, 10, 30, 0, tzinfo=timezone.utc)
    h.prices = [0.20, 0.22, 0.24]
    # Period 0 started at 10:00, so step 0 is the 10:30-11:00 remainder.
    h.price_start_times = [
        datetime(2026, 3, 21, 10 + i, 0, 0, tzinfo=timezone.utc) for i in range(3)
    ]
    h.real_step_durations = True
    h.forecast_data = {
        # Quarter-hourly from 10:30: 1 kW until 11:00, then 5 kW, then 9 kW.
        "pv_forecast_kw": [1.0, 1.0] + [5.0] * 4 + [9.0] * 4,
        "consumption_forecast_kw": [0.5] * 10,
        "forecast_interval_minutes": 15,
        "forecast_start_utc": h.now,
        "current_pv_kw": 1.0,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.5,
    }
    h.result = _make_fake_result(mode_schedule=["idle"] * 3, soc_schedule_kwh=[5.0] * 4)

    await h.run()

    # Step 0 = 10:30-11:00 (half an hour), steps 1 and 2 are full hours.
    assert h.captured["durations"][:3] == pytest.approx([0.5, 1.0, 1.0])
    # Each step gets the production of its OWN window, not the next half hour.
    assert h.captured["pv"][:3] == pytest.approx([1.0, 5.0, 9.0])


def test_small_step_is_skipped_on_a_coarse_soc_sensor(hass):
    """Below the resolution-derived floor no sample is taken at all."""
    coord = _make_coordinator(hass)
    coord._individual_battery_configs = [("bat1", BatteryConfig(capacity_kwh=10.0))]
    coord._battery_subentries = [("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.test_soc"})]
    hass.states.async_set("sensor.test_soc", "50", {"unit_of_measurement": "%"})

    # planned delta = 0.2 kWh, below the 0.4 kWh floor this sensor implies
    _plan_battery_step(coord, planned_delta_kwh=0.2, actual_delta_kwh=0.1)

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    assert coord.charge_eff_sample_count == 0


def test_refresh_battery_config_keeps_sensors_aligned_with_configs(hass, monkeypatch):
    """Removing a battery drops its sensors together with its config."""
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            ("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.soc1"}),
            ("bat2", {CONF_BATTERY_SOC_SENSOR: "sensor.soc2"}),
        ],
    )
    live_entry = MagicMock()
    remaining = MagicMock()
    remaining.data = {CONF_BATTERY_SOC_SENSOR: "sensor.soc2_new"}
    live_entry.subentries = {"bat2": remaining}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: live_entry)

    coord._refresh_battery_config()

    assert [sid for sid, _ in coord._individual_battery_configs] == ["bat2"]
    assert coord._battery_subentries == [
        ("bat2", {CONF_BATTERY_SOC_SENSOR: "sensor.soc2_new"})
    ]
