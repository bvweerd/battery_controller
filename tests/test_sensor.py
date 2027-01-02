"""Tests for the sensor platform.

One module per source module: the entity contracts, the per-battery and
per-array device logic, and the platform setup all live here.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.util import dt as dt_util

from custom_components.battery_controller.__init__ import BatteryControllerData
from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    BATTERY_SUBENTRY_TYPE,
    DOMAIN,
    PV_SUBENTRY_TYPE,
)
from custom_components.battery_controller.sensor import (
    BatteryControlModeSensor,
    BatteryDailySavingsSensor,
    BatteryGridSetpointSensor,
    BatteryOptimalModeSensor,
    BatteryOptimalPowerSensor,
    BatteryPowerSensor,
    BatteryScheduleSensor,
    BatteryShadowPriceSensor,
    BatterySoCSensor,
    BatterySubentryChargeCalibrationSensor,
    BatterySubentryDischargeCalibrationSensor,
    BatterySubentrySetpointSensor,
    BatterySubentrySoCSensor,
    ChargeEfficiencyCalibrationSensor,
    ConsumptionForecastSensor,
    CurrentGridPowerSensor,
    DischargeEfficiencyCalibrationSensor,
    EffectivePriceSensor,
    NetGridForecastSensor,
    OptimizationStatusSensor,
    PVArrayCalibrationSensor,
    PVArrayForecastSensor,
    PVForecastSensor,
    SolarIrradianceSensor,
    WindSpeedSensor,
    async_setup_entry,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_optimization_coordinator(per_battery_states=None, battery_setpoints=None):
    """Optimization coordinator carrying per-battery data (see _make_opt_coord)."""
    return _make_opt_coord(
        {
            "per_battery_states": per_battery_states or {},
            "battery_setpoints": battery_setpoints or {},
            "control_action": {},
        }
    )


def _make_forecast_coordinator(per_pv_array_forecasts=None):
    coord = MagicMock()
    coord.data = {
        "per_pv_array_forecasts": per_pv_array_forecasts or {},
        "pv_forecast_kw": [],
        "pv_dc_forecast_kw": [],
        "current_pv_kw": 0.0,
    }
    return coord


def _make_entry(entry_id="test_entry"):
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _make_device(entry_id="test_entry"):
    return DeviceInfo(identifiers={(DOMAIN, entry_id)})


# ---------------------------------------------------------------------------
# BatteryControllerData: battery_devices field
# ---------------------------------------------------------------------------


def test_battery_controller_data_has_battery_and_pv_devices():
    """BatteryControllerData must expose battery_devices and pv_devices dicts."""
    data = BatteryControllerData(
        weather_coordinator=MagicMock(),
        forecast_coordinator=MagicMock(),
        optimization_coordinator=MagicMock(),
        config={},
        device=MagicMock(),
        battery_devices={"sub1": MagicMock()},
        pv_devices={"pv1": MagicMock()},
    )
    assert "sub1" in data.battery_devices
    assert "pv1" in data.pv_devices


# ---------------------------------------------------------------------------
# Per-battery DeviceInfo construction (unit-tests for __init__ logic)
# ---------------------------------------------------------------------------


def test_battery_device_identifiers_are_subentry_id():
    """Each battery device must use the subentry_id as its identifier."""
    subentry_id = "abc123"
    device = DeviceInfo(
        identifiers={(DOMAIN, subentry_id)},
        name="My Battery",
        manufacturer="Custom",
        model="10 kWh Battery",
        via_device=(DOMAIN, "entry_xyz"),
    )
    assert (DOMAIN, subentry_id) in device["identifiers"]


def test_battery_device_links_to_parent_via_device():
    """Battery device must reference the parent entry via via_device."""
    entry_id = "parent_entry"
    subentry_id = "child_sub"
    device = DeviceInfo(
        identifiers={(DOMAIN, subentry_id)},
        name="Battery",
        via_device=(DOMAIN, entry_id),
    )
    assert device["via_device"] == (DOMAIN, entry_id)


def test_battery_device_model_includes_capacity():
    """Battery device model string should include capacity in kWh."""
    device = DeviceInfo(
        identifiers={(DOMAIN, "sub1")},
        name="Main Battery",
        model="10 kWh Battery",
        via_device=(DOMAIN, "entry1"),
    )
    assert "10" in device["model"]
    assert "kWh" in device["model"]


# ---------------------------------------------------------------------------
# PV subentry DeviceInfo construction
# ---------------------------------------------------------------------------


def test_pv_device_identifiers_are_subentry_id():
    """Each PV device must use the subentry_id as its identifier."""
    subentry_id = "pv_sub_abc"
    device = DeviceInfo(
        identifiers={(DOMAIN, subentry_id)},
        name="South Roof",
        model="4.0 kWp PV Array",
        via_device=(DOMAIN, "entry_xyz"),
    )
    assert (DOMAIN, subentry_id) in device["identifiers"]


def test_pv_device_links_to_parent_via_device():
    """PV device must reference the parent entry via via_device."""
    device = DeviceInfo(
        identifiers={(DOMAIN, "pv_sub1")},
        name="South Roof",
        via_device=(DOMAIN, "parent_entry"),
    )
    assert device["via_device"] == (DOMAIN, "parent_entry")


def test_pv_device_model_includes_kwp():
    """PV device model string should include peak power in kWp."""
    device = DeviceInfo(
        identifiers={(DOMAIN, "pv1")},
        name="East Array",
        model="6.5 kWp PV Array",
        via_device=(DOMAIN, "entry1"),
    )
    assert "6.5" in device["model"]
    assert "kWp" in device["model"]


# ---------------------------------------------------------------------------
# BatterySubentrySoCSensor
# ---------------------------------------------------------------------------


def _make_soc_sensor(subentry_id="sub1", battery_title="Main Battery"):
    coord = _make_optimization_coordinator()
    entry = _make_entry()
    device = _make_device()
    return BatterySubentrySoCSensor(coord, device, entry, subentry_id)


def test_soc_sensor_returns_none_when_no_coordinator_data():
    sensor = _make_soc_sensor()
    sensor.coordinator.data = None
    assert sensor.native_value is None


def test_soc_sensor_returns_none_when_subentry_not_in_per_states():
    coord = _make_optimization_coordinator(per_battery_states={})
    entry = _make_entry()
    device = _make_device()
    sensor = BatterySubentrySoCSensor(coord, device, entry, "sub_missing")
    assert sensor.native_value is None


def test_soc_sensor_returns_rounded_soc_percent():
    state = MagicMock()
    state.soc_percent = 72.345
    state.soc_kwh = 7.2345
    state.power_kw = -1.5
    state.mode = "charging"

    coord = _make_optimization_coordinator(per_battery_states={"sub1": state})
    entry = _make_entry()
    device = _make_device()
    sensor = BatterySubentrySoCSensor(coord, device, entry, "sub1")

    assert sensor.native_value == 72.3


def test_soc_sensor_extra_attributes_contain_kwh_power_mode():
    state = MagicMock()
    state.soc_percent = 50.0
    state.soc_kwh = 5.0
    state.power_kw = 2.5
    state.mode = "discharging"

    coord = _make_optimization_coordinator(per_battery_states={"sub1": state})
    entry = _make_entry()
    device = _make_device()
    sensor = BatterySubentrySoCSensor(coord, device, entry, "sub1")
    attrs = sensor.extra_state_attributes

    assert attrs["soc_kwh"] == 5.0
    assert attrs["power_kw"] == 2.5
    assert attrs["mode"] == "discharging"


def test_soc_sensor_extra_attributes_empty_when_no_data():
    sensor = _make_soc_sensor()
    sensor.coordinator.data = None
    assert sensor.extra_state_attributes == {}


def test_soc_sensor_extra_attributes_empty_when_subentry_missing():
    coord = _make_optimization_coordinator(per_battery_states={})
    entry = _make_entry()
    device = _make_device()
    sensor = BatterySubentrySoCSensor(coord, device, entry, "missing")
    assert sensor.extra_state_attributes == {}


def test_soc_sensor_unique_id_does_not_collide_with_global_soc():
    """Per-battery SoC unique_id must differ from the global SoC sensor unique_id."""
    entry = _make_entry("eid")
    coord = _make_optimization_coordinator()
    device = _make_device()
    sensor = BatterySubentrySoCSensor(coord, device, entry, "sub42")
    # Global SoC sensor uses key "soc" → unique_id "eid_soc"
    assert sensor.unique_id != "eid_soc"
    assert "sub42" in sensor.unique_id


def test_soc_sensor_device_class_is_battery():

    sensor = _make_soc_sensor()
    assert sensor._attr_device_class == SensorDeviceClass.BATTERY


# ---------------------------------------------------------------------------
# BatterySubentrySetpointSensor — device assignment
# ---------------------------------------------------------------------------


def test_setpoint_sensor_uses_battery_device_not_main_device():
    """Setpoint sensor must be registered on the battery subentry device."""
    main_device = DeviceInfo(identifiers={(DOMAIN, "entry1")})
    batt_device = DeviceInfo(
        identifiers={(DOMAIN, "sub1")},
        via_device=(DOMAIN, "entry1"),
    )
    coord = _make_optimization_coordinator()
    entry = _make_entry("entry1")

    sensor = BatterySubentrySetpointSensor(coord, batt_device, entry, "sub1")

    assert sensor._attr_device_info is batt_device
    assert sensor._attr_device_info is not main_device


def test_setpoint_sensor_unique_id_stable():
    """Unique ID must be stable (not change between calls)."""
    coord = _make_optimization_coordinator()
    entry = _make_entry("e1")
    device = _make_device()
    s1 = BatterySubentrySetpointSensor(coord, device, entry, "subXYZ")
    s2 = BatterySubentrySetpointSensor(coord, device, entry, "subXYZ")
    assert s1.unique_id == s2.unique_id


# ---------------------------------------------------------------------------
# PVArrayForecastSensor
# ---------------------------------------------------------------------------


def _make_pv_sensor(subentry_id="pv1", array_title="South Array"):
    coord = _make_forecast_coordinator()
    entry = _make_entry()
    device = _make_device()
    return PVArrayForecastSensor(coord, device, entry, subentry_id)


def test_pv_array_sensor_returns_none_when_no_coordinator_data():
    sensor = _make_pv_sensor()
    sensor.coordinator.data = None
    assert sensor.native_value is None


def test_pv_array_sensor_returns_first_forecast_value():
    coord = _make_forecast_coordinator(per_pv_array_forecasts={"pv1": [2.5, 3.0, 1.0]})
    entry = _make_entry()
    device = _make_device()
    sensor = PVArrayForecastSensor(coord, device, entry, "pv1")
    assert sensor.native_value == 2.5


def test_pv_array_sensor_returns_zero_for_empty_forecast():
    coord = _make_forecast_coordinator(per_pv_array_forecasts={"pv1": []})
    entry = _make_entry()
    device = _make_device()
    sensor = PVArrayForecastSensor(coord, device, entry, "pv1")
    assert sensor.native_value == 0.0


def test_pv_array_sensor_extra_attributes_contain_full_forecast():
    forecast = [1.0, 2.0, 3.0]
    coord = _make_forecast_coordinator(per_pv_array_forecasts={"pv1": forecast})
    entry = _make_entry()
    device = _make_device()
    sensor = PVArrayForecastSensor(coord, device, entry, "pv1")
    assert sensor.extra_state_attributes["forecast_kw"] == forecast


def test_pv_array_sensor_is_diagnostic_and_disabled_by_default():

    sensor = _make_pv_sensor()
    assert sensor._attr_entity_category == EntityCategory.DIAGNOSTIC
    assert sensor._attr_entity_registry_enabled_default is False


def test_pv_array_sensor_unique_id_contains_subentry_id():
    sensor = _make_pv_sensor(subentry_id="pvABC")
    assert "pvABC" in sensor.unique_id


# ---------------------------------------------------------------------------
# Coordinator per_pv_array_forecasts keyed by subentry_id
# ---------------------------------------------------------------------------


def test_per_pv_array_forecasts_keyed_by_subentry_id():
    """Forecast coordinator data must contain per_pv_array_forecasts with subentry keys."""
    coord = _make_forecast_coordinator(
        per_pv_array_forecasts={"sub_ac": [1.0, 2.0], "sub_dc": [0.5, 0.8]}
    )
    assert "sub_ac" in coord.data["per_pv_array_forecasts"]
    assert "sub_dc" in coord.data["per_pv_array_forecasts"]
    assert coord.data["per_pv_array_forecasts"]["sub_ac"] == [1.0, 2.0]


def _make_opt_coord(data=None):
    coord = MagicMock()
    coord.data = data
    coord.battery_config = MagicMock(round_trip_efficiency=0.9)
    coord.optimization_enabled = True
    coord.last_update_success = True
    coord.last_success_time = None
    coord.last_failure_reason = None
    coord.update_interval = timedelta(minutes=15)
    return coord


def _make_forecast_coord(data=None):
    coord = MagicMock()
    coord.data = data
    return coord


def _make_entry(entry_id="test_entry"):
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _make_device():
    return DeviceInfo(identifiers={(DOMAIN, "test_entry")})


# ---------------------------------------------------------------------------
# BatteryOptimalPowerSensor
# ---------------------------------------------------------------------------


class TestBatteryOptimalPowerSensor:
    def _sensor(self, data=None):
        return BatteryOptimalPowerSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_sign_inversion(self):
        # optimizer uses positive=charge, sensor uses positive=discharge
        sensor = self._sensor({"optimal_power_kw": 2.0})  # 2kW charge
        assert sensor.native_value == -2000.0

    def test_zero_returned_as_float(self):
        sensor = self._sensor({"optimal_power_kw": 0.0})
        assert sensor.native_value == 0.0

    def test_extra_attrs_with_data(self):
        data = {
            "optimal_power_kw": 1.0,
            "optimal_mode": ACTION_CHARGING,
            "current_price": 0.20,
        }
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["optimal_mode"] == ACTION_CHARGING
        assert attrs["current_price"] == 0.20


# ---------------------------------------------------------------------------
# BatteryOptimalModeSensor
# ---------------------------------------------------------------------------


class TestBatteryOptimalModeSensor:
    def _sensor(self, data=None):
        return BatteryOptimalModeSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_returns_mode(self):
        assert (
            self._sensor({"optimal_mode": ACTION_DISCHARGING}).native_value
            == ACTION_DISCHARGING
        )

    def test_default_idle(self):
        assert self._sensor({}).native_value == ACTION_IDLE


# ---------------------------------------------------------------------------
# BatteryScheduleSensor
# ---------------------------------------------------------------------------


class TestBatteryScheduleSensor:
    def _sensor(self, data=None):
        return BatteryScheduleSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_counts_modes(self):
        schedule = [ACTION_CHARGING, ACTION_CHARGING, ACTION_DISCHARGING, ACTION_IDLE]
        sensor = self._sensor({"mode_schedule": schedule})
        val = sensor.native_value
        assert "C:2" in val
        assert "D:1" in val
        assert "I:1" in val

    def test_extra_attrs_without_result(self):
        data = {
            "mode_schedule": [],
            "step_start_times_iso": [],
            "step_durations_hours": [],
            "power_schedule_kw": [],
            "soc_schedule_kwh": [],
        }
        attrs = self._sensor(data).extra_state_attributes
        assert "mode_schedule" in attrs
        assert "grid_price_forecast" not in attrs

    def test_extra_attrs_with_result(self):
        result = MagicMock()
        result.price_forecast = [0.20, 0.22]
        result.pv_forecast = [1.0, 0.5]
        result.consumption_forecast = [0.5, 0.6]
        data = {
            "mode_schedule": [],
            "step_start_times_iso": [],
            "step_durations_hours": [],
            "power_schedule_kw": [],
            "soc_schedule_kwh": [],
            "optimization_result": result,
        }
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["grid_price_forecast"] == [0.20, 0.22]

    def test_extra_attrs_with_price_forecast_model(self):
        data = {
            "mode_schedule": [],
            "step_start_times_iso": [],
            "step_durations_hours": [],
            "power_schedule_kw": [],
            "soc_schedule_kwh": [],
            "price_forecast_model": [0.20, 0.21],
        }
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["grid_price_forecast_predicted"] == [0.20, 0.21]

    def test_extra_attrs_with_feed_in_forecast(self):
        data = {
            "mode_schedule": [],
            "step_start_times_iso": [],
            "step_durations_hours": [],
            "power_schedule_kw": [],
            "soc_schedule_kwh": [],
            "feed_in_price_forecast": [0.07, 0.07],
        }
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["feed_in_price_forecast"] == [0.07, 0.07]

    def test_sign_inversion_in_power_schedule(self):
        data = {
            "mode_schedule": [],
            "step_start_times_iso": [],
            "step_durations_hours": [],
            "power_schedule_kw": [1.0, -0.5],
            "soc_schedule_kwh": [],
        }
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["power_schedule_kw"] == [-1.0, 0.5]

    def test_schedule_truncated_at_max_steps(self):
        """Attributes are capped at _MAX_SCHEDULE_STEPS (96)."""
        n = 120  # more than 96
        result = MagicMock()
        result.price_forecast = list(range(n))
        result.pv_forecast = list(range(n))
        result.consumption_forecast = list(range(n))
        data = {
            "mode_schedule": ["idle"] * n,
            "step_start_times_iso": [f"t{i}" for i in range(n)],
            "step_durations_hours": [0.25] * n,
            "power_schedule_kw": [0.0] * n,
            "soc_schedule_kwh": [5.0] * (n + 1),  # N+1 entries
            "optimization_result": result,
            "price_forecast_model": list(range(n)),
            "feed_in_price_forecast": [0.07] * n,
            "feed_in_price_forecast_model": [0.07] * n,
        }
        attrs = self._sensor(data).extra_state_attributes
        cap = BatteryScheduleSensor._MAX_SCHEDULE_STEPS
        assert len(attrs["mode_schedule"]) == cap
        assert len(attrs["step_start_times_iso"]) == cap
        assert len(attrs["step_durations_hours"]) == cap
        assert len(attrs["power_schedule_kw"]) == cap
        assert len(attrs["soc_schedule_kwh"]) == cap + 1  # N+1 for SoC
        assert len(attrs["grid_price_forecast"]) == cap
        assert len(attrs["pv_forecast_kw"]) == cap
        assert len(attrs["consumption_forecast_kw"]) == cap
        assert len(attrs["grid_price_forecast_predicted"]) == cap
        assert len(attrs["feed_in_price_forecast"]) == cap
        assert len(attrs["feed_in_price_forecast_predicted"]) == cap


# ---------------------------------------------------------------------------
# BatterySoCSensor
# ---------------------------------------------------------------------------


class TestBatterySoCSensor:
    def _sensor(self, data=None):
        return BatterySoCSensor(_make_opt_coord(data), _make_device(), _make_entry())

    def test_none_when_no_battery_state(self):
        assert self._sensor({"battery_state": None}).native_value is None

    def test_returns_rounded_soc_percent(self):
        bs = MagicMock(
            soc_percent=75.123, soc_kwh=7.512, power_kw=-1.0, mode="charging"
        )
        assert self._sensor({"battery_state": bs}).native_value == 75.1

    def test_extra_attrs_with_battery_state(self):
        bs = MagicMock(soc_percent=50.0, soc_kwh=5.0, power_kw=2.0, mode="discharging")
        attrs = self._sensor({"battery_state": bs}).extra_state_attributes
        assert attrs["soc_kwh"] == 5.0
        assert attrs["power_kw"] == 2.0
        assert attrs["mode"] == "discharging"

    def test_extra_attrs_empty_when_no_battery_state(self):
        assert self._sensor({"battery_state": None}).extra_state_attributes == {}


# ---------------------------------------------------------------------------
# BatteryPowerSensor
# ---------------------------------------------------------------------------


class TestBatteryPowerSensor:
    def _sensor(self, data=None):
        return BatteryPowerSensor(_make_opt_coord(data), _make_device(), _make_entry())

    def test_none_when_no_battery_state(self):
        assert self._sensor({"battery_state": None}).native_value is None

    def test_returns_power_kw(self):
        bs = MagicMock(power_kw=2.5)
        assert self._sensor({"battery_state": bs}).native_value == 2.5


# ---------------------------------------------------------------------------
# PVForecastSensor
# ---------------------------------------------------------------------------


class TestPVForecastSensor:
    def _sensor(self, data=None):
        return PVForecastSensor(
            _make_forecast_coord(data), _make_device(), _make_entry()
        )

    def test_returns_current_pv_kw(self):
        assert self._sensor({"current_pv_kw": 3.5}).native_value == 3.5

    def test_state_sums_ac_and_dc(self):
        data = {"current_pv_kw": 1.5, "current_dc_pv_kw": 2.0}
        assert self._sensor(data).native_value == pytest.approx(3.5)

    def test_state_reports_dc_only_system(self):
        """A fully DC-coupled system must not read a permanent 0 kW."""
        data = {"current_pv_kw": 0.0, "current_dc_pv_kw": 7.318}
        assert self._sensor(data).native_value == pytest.approx(7.318)

    def test_state_handles_none_values(self):
        data = {"current_pv_kw": None, "current_dc_pv_kw": None}
        assert self._sensor(data).native_value == 0.0

    def test_extra_attrs_basic(self):
        data = {"pv_forecast_kw": [1.0, 2.0], "pv_dc_forecast_kw": []}
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["forecast_kw"] == [1.0, 2.0]
        assert "dc_forecast_kw" not in attrs

    def test_extra_attrs_with_dc_forecast(self):
        data = {
            "pv_forecast_kw": [1.0],
            "pv_dc_forecast_kw": [0.5, 0.8],
            "current_dc_pv_kw": 0.5,
        }
        attrs = self._sensor(data).extra_state_attributes
        assert "dc_forecast_kw" in attrs
        assert attrs["current_dc_pv_kw"] == 0.5
        # zip stops at the shorter series
        assert attrs["total_forecast_kw"] == [1.5]

    def test_ac_split_exposed_in_attributes(self):
        data = {
            "pv_forecast_kw": [0.0],
            "pv_dc_forecast_kw": [7.0],
            "current_pv_kw": 0.0,
            "current_dc_pv_kw": 7.0,
        }
        attrs = self._sensor(data).extra_state_attributes
        # The AC part stays visible even though the state is now the total
        assert attrs["current_ac_pv_kw"] == 0.0
        assert attrs["current_dc_pv_kw"] == 7.0


# ---------------------------------------------------------------------------
# ConsumptionForecastSensor
# ---------------------------------------------------------------------------


class TestConsumptionForecastSensor:
    def _sensor(self, data=None):
        return ConsumptionForecastSensor(
            _make_forecast_coord(data), _make_device(), _make_entry()
        )

    def test_returns_current_consumption(self):
        assert self._sensor({"current_consumption_kw": 1.5}).native_value == 1.5

    def test_extra_attrs_with_forecast(self):
        attrs = self._sensor(
            {"consumption_forecast_kw": [0.4, 0.5]}
        ).extra_state_attributes
        assert attrs["forecast_kw"] == [0.4, 0.5]


# ---------------------------------------------------------------------------
# NetGridForecastSensor
# ---------------------------------------------------------------------------


class TestNetGridForecastSensor:
    def _sensor(self, data=None):
        return NetGridForecastSensor(
            _make_forecast_coord(data), _make_device(), _make_entry()
        )

    def test_returns_current_net_load(self):
        assert self._sensor({"current_net_load_kw": 0.8}).native_value == 0.8

    def test_extra_attrs(self):
        attrs = self._sensor(
            {"net_load_forecast_kw": [0.5, 0.6]}
        ).extra_state_attributes
        assert attrs["forecast_kw"] == [0.5, 0.6]


# ---------------------------------------------------------------------------
# SolarIrradianceSensor
# ---------------------------------------------------------------------------


class TestSolarIrradianceSensor:
    def _sensor(self, data=None):
        return SolarIrradianceSensor(
            _make_forecast_coord(data), _make_device(), _make_entry()
        )

    def test_returns_ghi(self):
        assert self._sensor({"current_ghi_wm2": 450.0}).native_value == 450.0


# ---------------------------------------------------------------------------
# WindSpeedSensor
# ---------------------------------------------------------------------------


class TestWindSpeedSensor:
    def _sensor(self, data=None):
        return WindSpeedSensor(
            _make_forecast_coord(data), _make_device(), _make_entry()
        )

    def test_returns_wind_speed(self):
        assert self._sensor({"current_wind_speed_ms": 3.5}).native_value == 3.5


# ---------------------------------------------------------------------------
# BatteryDailySavingsSensor
# ---------------------------------------------------------------------------


class TestBatteryDailySavingsSensor:
    def _sensor(self, data=None):
        return BatteryDailySavingsSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_returns_savings(self):
        assert self._sensor({"savings": 0.123}).native_value == 0.12

    def test_extra_attrs_with_costs(self):
        data = {"savings": 0.5, "baseline_cost": 1.0, "total_cost": 0.5}
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["baseline_cost"] == 1.0
        assert attrs["optimized_cost"] == 0.5
        assert "storage_tax_credit" not in attrs

    def test_storage_tax_attributes_only_when_enabled(self):
        result = MagicMock(storage_tax_credit_eur=0.2134)
        attrs = self._sensor(
            {"grid_energy_share": 0.25, "optimization_result": result}
        ).extra_state_attributes
        assert attrs["storage_tax_credit"] == 0.213
        assert attrs["grid_energy_share"] == 0.25


# ---------------------------------------------------------------------------
# BatteryShadowPriceSensor
# ---------------------------------------------------------------------------


class TestBatteryShadowPriceSensor:
    def _sensor(self, data=None):
        return BatteryShadowPriceSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_returns_shadow_price(self):
        assert self._sensor({"shadow_price_eur_kwh": 0.15}).native_value == 0.15

    def test_extra_attrs_thresholds(self):
        coord = _make_opt_coord({"shadow_price_eur_kwh": 0.20})
        coord.battery_config.round_trip_efficiency = 0.81  # sqrt = 0.9
        sensor = BatteryShadowPriceSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        # Both conversions lose sqrt(RTE): buy below lambda * sqrt(RTE), sell
        # above lambda / sqrt(RTE). The sell threshold is therefore the higher one.
        assert attrs["charge_threshold_eur_kwh"] == pytest.approx(0.20 * 0.9)
        assert attrs["discharge_threshold_eur_kwh"] == pytest.approx(
            0.20 / 0.9, abs=1e-4
        )
        assert attrs["charge_threshold_eur_kwh"] < attrs["discharge_threshold_eur_kwh"]

    def test_storage_tax_credit_lowers_the_sell_threshold(self):
        coord = _make_opt_coord(
            {"shadow_price_eur_kwh": 0.20, "current_export_credit": 0.05}
        )
        coord.battery_config.round_trip_efficiency = 0.81
        sensor = BatteryShadowPriceSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        assert attrs["discharge_threshold_eur_kwh"] == pytest.approx(
            0.20 / 0.9 - 0.05, abs=1e-4
        )


# ---------------------------------------------------------------------------
# EffectivePriceSensor
# ---------------------------------------------------------------------------


class TestEffectivePriceSensor:
    def _sensor(self, data=None):
        return EffectivePriceSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def _hourly(self, first_start, prices):
        return self._sensor(
            {
                "price_period_starts": [
                    first_start + timedelta(hours=i) for i in range(len(prices))
                ],
                "effective_price_forecast": prices,
                "price_interval": 60,
            }
        )

    def test_state_is_the_current_period(self):
        start = dt_util.utcnow() - timedelta(minutes=10)
        assert self._hourly(start, [0.123456, 0.3]).native_value == 0.12346

    def test_paused_plan_moves_on_with_the_clock(self):
        start = dt_util.utcnow() - timedelta(minutes=70)
        assert self._hourly(start, [0.1, 0.3]).native_value == 0.3

    def test_unknown_once_the_plan_has_run_out(self):
        start = dt_util.utcnow() - timedelta(hours=5)
        assert self._hourly(start, [0.1, 0.3]).native_value is None

    def test_unknown_without_a_plan(self):
        sensor = self._sensor({})
        assert sensor.native_value is None
        assert sensor.extra_state_attributes == {
            "raw_today": [],
            "raw_tomorrow": [],
            "estimated_from": None,
            "net_load_error_kw": None,
        }

    def test_forecast_covers_whole_local_days(self, freezer):
        midnight = dt_util.start_of_local_day() + timedelta(days=1)
        freezer.move_to(midnight - timedelta(minutes=20))
        first = dt_util.as_utc(midnight) - timedelta(minutes=30)
        attrs = self._sensor(
            {
                "price_period_starts": [
                    first + timedelta(minutes=15 * i) for i in range(4)
                ],
                "effective_price_forecast": [0.1, 0.2, 0.3, 0.4],
                "estimated_prices_from": dt_util.as_utc(midnight),
                "price_interval": 15,
            }
        ).extra_state_attributes
        today = [p["value"] for p in attrs["raw_today"]]
        tomorrow = [p["value"] for p in attrs["raw_tomorrow"]]
        # Position is time: unknown and unplanned periods keep their place
        assert today[-2:] == [0.1, 0.2]
        assert set(today[:-2]) == {None}
        assert tomorrow[:2] == [0.3, 0.4]
        assert set(tomorrow[2:]) == {None}
        assert attrs["raw_today"][-1]["end"] == attrs["raw_tomorrow"][0]["start"]
        assert attrs["raw_tomorrow"][0]["start"] == midnight.isoformat()
        assert attrs["estimated_from"] == midnight.isoformat()

    @pytest.mark.parametrize(
        "now, today, tomorrow",
        [
            ("2027-01-01T09:00:00+00:00", 96, 96),
            ("2027-03-28T09:00:00+00:00", 92, 96),  # clock forward today
            ("2027-10-30T09:00:00+00:00", 96, 100),  # clock back tomorrow
        ],
    )
    def test_day_length_follows_the_clock_change(self, freezer, now, today, tomorrow):
        zone = dt_util.get_default_time_zone()
        dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Amsterdam"))
        try:
            freezer.move_to(now)
            first = dt_util.utcnow()
            attrs = self._sensor(
                {
                    "price_period_starts": [
                        first + timedelta(minutes=15 * i) for i in range(144)
                    ],
                    "effective_price_forecast": [0.1] * 144,
                    "price_interval": 15,
                }
            ).extra_state_attributes
        finally:
            dt_util.set_default_time_zone(zone)
        assert len(attrs["raw_today"]) == today
        assert len(attrs["raw_tomorrow"]) == tomorrow

    def _planned(self, first, prices, **extra):
        return {
            "price_period_starts": [
                first + timedelta(minutes=15 * i) for i in range(len(prices))
            ],
            "effective_price_forecast": prices,
            "price_interval": 15,
            **extra,
        }

    def _values(self, sensor):
        midnight = dt_util.as_utc(dt_util.start_of_local_day())
        return {
            round(
                (dt_util.parse_datetime(p["start"]) - midnight).total_seconds() / 900
            ): p["value"]
            for p in sensor.extra_state_attributes["raw_today"]
        }

    def _update(self, sensor, data):
        sensor.coordinator.data = data
        with patch.object(sensor, "async_write_ha_state"):
            sensor._handle_coordinator_update()

    def test_passed_periods_keep_their_price(self, freezer):
        midnight = dt_util.start_of_local_day() + timedelta(days=1)
        utc = dt_util.as_utc(midnight)
        freezer.move_to(utc + timedelta(minutes=5))
        sensor = self._sensor(self._planned(utc, [0.1, 0.2, 0.3]))
        # A new plan for the same period replaces its price
        self._update(sensor, self._planned(utc, [0.15, 0.2, 0.3]))
        # The next plan starts two periods later
        freezer.move_to(utc + timedelta(minutes=35))
        self._update(
            sensor,
            self._planned(
                utc + timedelta(minutes=30),
                [0.33, 0.4],
                started_prices_today={utc: 0.9, utc + timedelta(minutes=15): 0.25},
            ),
        )
        values = self._values(sensor)
        # Kept, bought (no plan was seen in that period), planned
        assert [values[i] for i in range(4)] == [0.15, 0.25, 0.33, 0.4]
        # Yesterday is forgotten
        freezer.move_to(utc + timedelta(days=1, minutes=5))
        self._update(sensor, self._planned(utc + timedelta(days=1), [0.5]))
        assert list(sensor._started.values()) == [0.5]

    def test_prices_are_kept_when_the_model_extends_the_horizon(self, freezer):
        utc = dt_util.as_utc(dt_util.start_of_local_day() + timedelta(days=1))
        freezer.move_to(utc + timedelta(minutes=5))
        sensor = self._sensor(
            self._planned(utc, [0.1], price_forecast_source="live+historical_model")
        )
        assert sensor.extra_restore_state_data.as_dict() == {
            "started": {utc.isoformat(): 0.1}
        }

    def test_a_paused_plan_does_not_keep_its_estimated_part(self, freezer):
        utc = dt_util.as_utc(dt_util.start_of_local_day() + timedelta(days=1))
        freezer.move_to(utc + timedelta(minutes=5))
        plan = self._planned(
            utc,
            [0.1, 0.2, 0.9, 0.9],
            price_forecast_source="live+historical_model",
            estimated_prices_from=utc + timedelta(minutes=30),
        )
        sensor = self._sensor(plan)
        freezer.move_to(utc + timedelta(minutes=50))
        self._update(sensor, plan)
        assert list(sensor._started.values()) == [0.1, 0.2]

    def test_estimates_are_not_kept(self, freezer):
        """During an outage of the price sensor the plan rests on a model."""
        utc = dt_util.as_utc(dt_util.start_of_local_day() + timedelta(days=1))
        freezer.move_to(utc + timedelta(minutes=5))
        sensor = self._sensor(
            self._planned(utc, [0.9], price_forecast_source="historical_model")
        )
        freezer.move_to(utc + timedelta(minutes=20))
        self._update(
            sensor,
            self._planned(
                utc + timedelta(minutes=15), [0.3], started_prices_today={utc: 0.2}
            ),
        )
        assert self._values(sensor)[0] == 0.2

    async def test_passed_prices_survive_a_restart(self, freezer):
        utc = dt_util.as_utc(dt_util.start_of_local_day() + timedelta(days=1))
        freezer.move_to(utc + timedelta(minutes=5))
        before = self._sensor(self._planned(utc, [0.1, 0.2]))
        stored = before.extra_restore_state_data

        freezer.move_to(utc + timedelta(minutes=20))
        after = self._sensor(self._planned(utc + timedelta(minutes=15), [0.22]))
        with patch.object(
            after, "async_get_last_extra_data", AsyncMock(return_value=stored)
        ):
            await after.async_added_to_hass()
        values = self._values(after)
        assert [values[0], values[1]] == [0.1, 0.22]


# ---------------------------------------------------------------------------
# CurrentGridPowerSensor
# ---------------------------------------------------------------------------


class TestCurrentGridPowerSensor:
    def _sensor(self, data=None):
        return CurrentGridPowerSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_returns_grid_power_in_kw(self):
        sensor = self._sensor({"control_action": {"current_grid_w": 1500.0}})
        assert sensor.native_value == pytest.approx(1.5)

    def test_extra_attrs_importing(self):
        data = {"control_action": {"current_grid_w": 2000.0}}
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["direction"] == "importing"

    def test_extra_attrs_exporting(self):
        data = {"control_action": {"current_grid_w": -1000.0}}
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["direction"] == "exporting"

    def test_extra_attrs_balanced(self):
        data = {"control_action": {"current_grid_w": 0.0}}
        attrs = self._sensor(data).extra_state_attributes
        assert attrs["direction"] == "balanced"


# ---------------------------------------------------------------------------
# BatteryGridSetpointSensor
# ---------------------------------------------------------------------------


class TestBatteryGridSetpointSensor:
    def _sensor(self, data=None):
        return BatteryGridSetpointSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_sign_inversion(self):
        # target_power_w positive = charge, sensor positive = discharge
        sensor = self._sensor({"control_action": {"target_power_w": 1000.0}})
        assert sensor.native_value == -1000.0

    def test_zero_setpoint(self):
        sensor = self._sensor({"control_action": {}})
        assert sensor.native_value == 0.0

    def test_extra_attrs_is_control_action(self):
        action = {"target_power_w": 500.0, "current_grid_w": 100.0}
        attrs = self._sensor({"control_action": action}).extra_state_attributes
        assert attrs == action


# ---------------------------------------------------------------------------
# BatteryControlModeSensor
# ---------------------------------------------------------------------------


class TestBatteryControlModeSensor:
    def _sensor(self, data=None):
        return BatteryControlModeSensor(
            _make_opt_coord(data), _make_device(), _make_entry()
        )

    def test_returns_control_mode(self):
        assert self._sensor({"control_mode": "zero_grid"}).native_value == "zero_grid"

    def test_default_hybrid(self):
        assert self._sensor({}).native_value == "hybrid"


# ---------------------------------------------------------------------------
# OptimizationStatusSensor
# ---------------------------------------------------------------------------


class TestOptimizationStatusSensor:
    def _sensor(self, coord_kwargs=None):
        coord = _make_opt_coord({})
        if coord_kwargs:
            for k, v in coord_kwargs.items():
                setattr(coord, k, v)
        return OptimizationStatusSensor(coord, _make_device(), _make_entry())

    def test_initializing_when_no_data(self):
        coord = _make_opt_coord(None)
        sensor = OptimizationStatusSensor(coord, _make_device(), _make_entry())
        assert sensor.native_value == "initializing"

    def test_disabled_when_optimization_off(self):
        sensor = self._sensor({"optimization_enabled": False})
        assert sensor.native_value == "disabled"

    def test_failed_when_last_update_failed(self):
        sensor = self._sensor(
            {"last_update_success": False, "optimization_enabled": True}
        )
        assert sensor.native_value == "failed"

    def test_ok_when_recent_update(self):

        recent = dt_util.utcnow() - timedelta(minutes=5)
        sensor = self._sensor({"last_success_time": recent})
        assert sensor.native_value == "ok"

    def test_stale_when_old_update(self):
        """Quarter-hourly prices: stale after two missed periods (30 min)."""
        old = dt_util.utcnow() - timedelta(minutes=60)
        sensor = self._sensor({"last_success_time": old})
        sensor.coordinator.data = {"price_interval": 15}
        assert sensor.native_value == "stale"

    def test_stale_threshold_follows_hourly_prices(self):
        """Hourly prices: a run 60 min ago is fine, 130 min ago is stale."""
        sensor = self._sensor(
            {"last_success_time": dt_util.utcnow() - timedelta(minutes=60)}
        )
        sensor.coordinator.data = {"price_interval": 60}
        assert sensor.native_value == "ok"
        sensor.coordinator.last_success_time = dt_util.utcnow() - timedelta(minutes=130)
        assert sensor.native_value == "stale"

    def test_extra_attrs_basic(self):
        coord = _make_opt_coord({})
        sensor = OptimizationStatusSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        assert "last_update_success" in attrs

    def test_extra_attrs_with_result(self):
        result = MagicMock()
        result.power_schedule_kw = [1.0, 2.0]
        result.total_cost = 1.23
        result.baseline_cost = 2.00
        result.savings = 0.77
        coord = _make_opt_coord(
            {
                "optimization_result": result,
                "current_price": 0.22,
                "price_forecast_source": "live",
                "timestamp": "2026-01-01T00:00:00",
            }
        )
        sensor = OptimizationStatusSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        assert attrs["n_steps"] == 2
        assert attrs["total_cost"] == pytest.approx(1.23, abs=0.001)


# ---------------------------------------------------------------------------
# BatterySubentrySetpointSensor (additional coverage)
# ---------------------------------------------------------------------------


class TestBatterySubentrySetpointSensor:
    def test_none_when_no_data(self):
        coord = MagicMock()
        coord.data = None
        sensor = BatterySubentrySetpointSensor(
            coord, _make_device(), _make_entry(), "sub1"
        )
        assert sensor.native_value is None

    def test_returns_setpoint_inverted(self):
        coord = MagicMock()
        coord.data = {"battery_setpoints": {"sub1": 1.5}, "per_battery_states": {}}
        # 1.5 kW charge → sensor = -1500W discharge convention
        sensor = BatterySubentrySetpointSensor(
            coord, _make_device(), _make_entry(), "sub1"
        )
        assert sensor.native_value == -1500.0

    def test_extra_attrs_empty_when_no_state(self):
        coord = MagicMock()
        coord.data = {"battery_setpoints": {}, "per_battery_states": {}}
        sensor = BatterySubentrySetpointSensor(
            coord, _make_device(), _make_entry(), "sub1"
        )
        assert sensor.extra_state_attributes == {}

    def test_extra_attrs_with_state(self):
        state = MagicMock(
            soc_percent=60.0, soc_kwh=6.0, power_kw=1.0, mode="discharging"
        )
        coord = MagicMock()
        coord.data = {"battery_setpoints": {}, "per_battery_states": {"sub1": state}}
        sensor = BatterySubentrySetpointSensor(
            coord, _make_device(), _make_entry(), "sub1"
        )
        attrs = sensor.extra_state_attributes
        assert attrs["soc_percent"] == 60.0
        assert attrs["mode"] == "discharging"


# ---------------------------------------------------------------------------
# Additional coverage: missing branches in sensor.py
# ---------------------------------------------------------------------------


class TestGetOptimizationResultNone:
    """Cover _get_optimization_result when coordinator.data is None."""

    def test_returns_none_when_data_is_none(self):
        from custom_components.battery_controller.sensor import (
            BatteryOptimalPowerSensor,
        )

        coord = _make_opt_coord(data=None)
        sensor = BatteryOptimalPowerSensor(coord, _make_device(), _make_entry())
        # native_value calls _get_optimization_result which returns None when data=None
        assert sensor.native_value is None


class TestBatteryScheduleSensorFeedInForecastModel:
    """Cover BatteryScheduleSensor feed_in_price_forecast_model branch."""

    def test_feed_in_price_forecast_model_in_attrs(self):

        coord = MagicMock()
        coord.data = {
            "optimization_result": MagicMock(
                power_schedule_kw=[0.5, -0.5],
                mode_schedule=["charging", "discharging"],
                soc_schedule_kwh=[5.0, 5.1],
                price_forecast=[0.20, 0.25],
                pv_forecast=[0.0, 0.0],
                consumption_forecast=[0.5, 0.5],
            ),
            "step_durations_hours": [0.25, 0.25],
            "grid_price_forecast": [0.20, 0.25],
            "feed_in_price_forecast": [0.07, 0.07],
            "feed_in_price_forecast_model": [0.08, 0.08],  # triggers line 288
        }
        sensor = BatteryScheduleSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        assert "feed_in_price_forecast_predicted" in attrs


class TestConsumptionForecastSensorDataNone:
    """Cover ConsumptionForecastSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_no_data(self):
        coord = _make_forecast_coord(data=None)
        sensor = ConsumptionForecastSensor(coord, _make_device(), _make_entry())
        assert sensor.extra_state_attributes == {}


class TestNetGridForecastSensorDataNone:
    """Cover NetGridForecastSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_no_data(self):
        coord = _make_forecast_coord(data=None)
        sensor = NetGridForecastSensor(coord, _make_device(), _make_entry())
        assert sensor.extra_state_attributes == {}


class TestCurrentGridPowerSensorDataNone:
    """Cover CurrentGridPowerSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_no_data(self):
        coord = _make_opt_coord(data=None)
        sensor = CurrentGridPowerSensor(coord, _make_device(), _make_entry())
        assert sensor.extra_state_attributes == {}


class TestBatteryGridSetpointSensorDataNone:
    """Cover BatteryGridSetpointSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_no_data(self):
        coord = _make_opt_coord(data=None)
        sensor = BatteryGridSetpointSensor(coord, _make_device(), _make_entry())
        assert sensor.extra_state_attributes == {}


class TestBatterySubentrySetpointSensorDataNone:
    """Cover BatterySubentrySetpointSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_coord_data_none(self):
        coord = _make_opt_coord(data=None)
        from custom_components.battery_controller.sensor import (
            BatterySubentrySetpointSensor,
        )

        sensor = BatterySubentrySetpointSensor(
            coord, _make_device(), _make_entry(), "sub1"
        )
        assert sensor.extra_state_attributes == {}


class TestPVArrayForecastSensorDataNone:
    """Cover PVArrayForecastSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_empty_when_no_data(self):

        coord = _make_forecast_coord(data=None)
        sensor = PVArrayForecastSensor(coord, _make_device(), _make_entry(), "pv1")
        assert sensor.extra_state_attributes == {}


class TestOptimizationStatusSensorDataNone:
    """Cover OptimizationStatusSensor extra_state_attributes when data=None."""

    def test_extra_attrs_returns_basic_dict_when_no_data(self):
        coord = _make_opt_coord(data=None)
        sensor = OptimizationStatusSensor(coord, _make_device(), _make_entry())
        attrs = sensor.extra_state_attributes
        # Returns basic attrs dict, not crash
        assert "last_update_success" in attrs


# ---------------------------------------------------------------------------
# async_setup_entry — covers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sensor_async_setup_entry_no_subentries():
    """async_setup_entry with no subentries calls async_add_entities once."""

    opt_coord = _make_opt_coord()
    forecast_coord = _make_forecast_coord()
    device = DeviceInfo(identifiers={("battery_controller", "test")})

    runtime_data = MagicMock()
    runtime_data.optimization_coordinator = opt_coord
    runtime_data.forecast_coordinator = forecast_coord
    runtime_data.device = device
    runtime_data.battery_devices = {}
    runtime_data.pv_devices = {}

    entry = _make_entry()
    entry.runtime_data = runtime_data
    entry.subentries = {}

    hass = MagicMock()
    hass.states = MagicMock()

    added_calls = []

    def _add(entities, **kwargs):
        added_calls.append((entities, kwargs))

    with patch.object(dr, "async_get", return_value=MagicMock()):
        await async_setup_entry(hass, entry, _add)

    # Main entity list added
    assert len(added_calls) >= 1
    assert len(added_calls[0][0]) == 19  # 19 main sensors


@pytest.mark.asyncio
async def test_sensor_async_setup_entry_with_battery_subentry():
    """async_setup_entry with battery subentry creates per-battery sensors."""

    opt_coord = _make_opt_coord()
    forecast_coord = _make_forecast_coord()
    device = DeviceInfo(identifiers={("battery_controller", "test")})
    batt_device = DeviceInfo(identifiers={("battery_controller", "sub1")})

    runtime_data = MagicMock()
    runtime_data.optimization_coordinator = opt_coord
    runtime_data.forecast_coordinator = forecast_coord
    runtime_data.device = device
    runtime_data.battery_devices = {"sub1": batt_device}
    runtime_data.pv_devices = {}

    battery_subentry = MagicMock()
    battery_subentry.subentry_type = BATTERY_SUBENTRY_TYPE
    battery_subentry.subentry_id = "sub1"
    battery_subentry.title = "My Battery"

    entry = _make_entry()
    entry.runtime_data = runtime_data
    entry.subentries = {"sub1": battery_subentry}

    hass = MagicMock()

    added_calls = []

    def _add(entities, **kwargs):
        added_calls.append((entities, kwargs))

    with patch.object(dr, "async_get", return_value=MagicMock()):
        await async_setup_entry(hass, entry, _add)

    # Main entities + battery subentry entities
    assert len(added_calls) >= 2
    # Battery subentry adds setpoint, SoC and both calibration sensors
    battery_call = next(
        (c for c in added_calls if c[1].get("config_subentry_id") == "sub1"), None
    )
    assert battery_call is not None
    assert len(battery_call[0]) == 4


@pytest.mark.asyncio
async def test_sensor_async_setup_entry_with_pv_subentry():
    """async_setup_entry with PV subentry creates per-PV sensors."""

    opt_coord = _make_opt_coord()
    forecast_coord = _make_forecast_coord()
    device = DeviceInfo(identifiers={("battery_controller", "test")})
    pv_device = DeviceInfo(identifiers={("battery_controller", "pv1")})

    runtime_data = MagicMock()
    runtime_data.optimization_coordinator = opt_coord
    runtime_data.forecast_coordinator = forecast_coord
    runtime_data.device = device
    runtime_data.battery_devices = {}
    runtime_data.pv_devices = {"pv1": pv_device}

    pv_subentry = MagicMock()
    pv_subentry.subentry_type = PV_SUBENTRY_TYPE
    pv_subentry.subentry_id = "pv1"
    pv_subentry.title = "South Array"

    entry = _make_entry()
    entry.runtime_data = runtime_data
    entry.subentries = {"pv1": pv_subentry}

    hass = MagicMock()

    added_calls = []

    def _add(entities, **kwargs):
        added_calls.append((entities, kwargs))

    with patch.object(dr, "async_get", return_value=MagicMock()):
        await async_setup_entry(hass, entry, _add)

    pv_call = next(
        (c for c in added_calls if c[1].get("config_subentry_id") == "pv1"), None
    )
    assert pv_call is not None
    # Forecast series + calibration sensor
    assert len(pv_call[0]) == 2


@pytest.mark.asyncio
async def test_sensor_async_setup_entry_device_migration():
    """Migration removes None subentry device associations."""

    opt_coord = _make_opt_coord()
    forecast_coord = _make_forecast_coord()
    device = DeviceInfo(identifiers={(DOMAIN, "test")})
    batt_device = DeviceInfo(identifiers={(DOMAIN, "sub1")})

    runtime_data = MagicMock()
    runtime_data.optimization_coordinator = opt_coord
    runtime_data.forecast_coordinator = forecast_coord
    runtime_data.device = device
    runtime_data.battery_devices = {"sub1": batt_device}
    runtime_data.pv_devices = {}

    entry = _make_entry()
    entry.runtime_data = runtime_data
    entry.subentries = {}

    hass = MagicMock()

    # Mock device registry returning a device with None subentry association.
    # The spec leaves out config_entry_id: this is the multi-entry device model of
    # Home Assistant before 2026.10.
    mock_dev = MagicMock(spec=["id", "config_entries_subentries"])
    mock_dev.id = "dev_id_1"
    mock_dev.config_entries_subentries = {
        entry.entry_id: {None}
    }  # has None association

    mock_dr = MagicMock()
    mock_dr.async_get_device_by_identifier = MagicMock(return_value=mock_dev)  # new API
    mock_dr.async_update_device = MagicMock()

    def _add(entities, **kwargs):
        pass

    with patch.object(dr, "async_get", return_value=mock_dr):
        await async_setup_entry(hass, entry, _add)

    # Should call async_update_device to remove the None association
    mock_dr.async_update_device.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config_subentry_id", "expect_move"),
    [(None, True), ("sub1", False)],
)
async def test_sensor_async_setup_entry_device_migration_single_owner(
    config_subentry_id, expect_move
):
    """On the single config entry device model, a main-entry device is moved."""

    opt_coord = _make_opt_coord()
    forecast_coord = _make_forecast_coord()

    runtime_data = MagicMock()
    runtime_data.optimization_coordinator = opt_coord
    runtime_data.forecast_coordinator = forecast_coord
    runtime_data.device = DeviceInfo(identifiers={(DOMAIN, "test")})
    runtime_data.battery_devices = {"sub1": DeviceInfo(identifiers={(DOMAIN, "sub1")})}
    runtime_data.pv_devices = {}

    entry = _make_entry()
    entry.runtime_data = runtime_data
    entry.subentries = {}

    mock_dev = MagicMock(spec=["id", "config_entry_id", "config_subentry_id"])
    mock_dev.id = "dev_id_1"
    mock_dev.config_entry_id = entry.entry_id
    mock_dev.config_subentry_id = config_subentry_id

    mock_dr = MagicMock()
    mock_dr.async_get_device_by_identifier = MagicMock(return_value=mock_dev)
    mock_dr.async_update_device = MagicMock()

    with patch.object(dr, "async_get", return_value=mock_dr):
        await async_setup_entry(MagicMock(), entry, lambda entities, **kwargs: None)

    if expect_move:
        mock_dr.async_update_device.assert_called_once_with(
            "dev_id_1", new_config_subentry_id="sub1"
        )
    else:
        mock_dr.async_update_device.assert_not_called()


# ---------------------------------------------------------------------------
# The contract every sensor shares: no coordinator data, no state
# ---------------------------------------------------------------------------

# (sensor class, which coordinator it reads)
_NATIVE_VALUE_SENSORS = [
    (BatteryOptimalPowerSensor, "opt"),
    (BatteryOptimalModeSensor, "opt"),
    (BatteryScheduleSensor, "opt"),
    (BatterySoCSensor, "opt"),
    (BatteryPowerSensor, "opt"),
    (PVForecastSensor, "forecast"),
    (ConsumptionForecastSensor, "forecast"),
    (NetGridForecastSensor, "forecast"),
    (SolarIrradianceSensor, "forecast"),
    (WindSpeedSensor, "forecast"),
    (BatteryDailySavingsSensor, "opt"),
    (BatteryShadowPriceSensor, "opt"),
    (EffectivePriceSensor, "opt"),
    (CurrentGridPowerSensor, "opt"),
    (BatteryGridSetpointSensor, "opt"),
    (BatteryControlModeSensor, "opt"),
]

_EXTRA_ATTR_SENSORS = [
    (BatteryOptimalPowerSensor, "opt"),
    (BatteryScheduleSensor, "opt"),
    (BatterySoCSensor, "opt"),
    (PVForecastSensor, "forecast"),
    (BatteryDailySavingsSensor, "opt"),
    (BatteryShadowPriceSensor, "opt"),
    (EffectivePriceSensor, "opt"),
]


def _build(sensor_cls, kind, data=None):
    coord = _make_opt_coord(data) if kind == "opt" else _make_forecast_coord(data)
    return sensor_cls(coord, _make_device(), _make_entry())


@pytest.mark.parametrize(
    "sensor_cls, kind", _NATIVE_VALUE_SENSORS, ids=lambda v: getattr(v, "__name__", v)
)
def test_native_value_is_none_without_coordinator_data(sensor_cls, kind):
    """Every sensor reports unknown rather than inventing a value."""
    assert _build(sensor_cls, kind).native_value is None


@pytest.mark.parametrize(
    "sensor_cls, kind", _EXTRA_ATTR_SENSORS, ids=lambda v: getattr(v, "__name__", v)
)
def test_extra_attributes_empty_without_coordinator_data(sensor_cls, kind):
    """Attributes stay empty rather than exposing half-built values."""
    assert _build(sensor_cls, kind).extra_state_attributes == {}


# ---------------------------------------------------------------------------
# Calibration sensors
#
# These do not read coordinator.data: a correction exists from the moment the
# integration starts (restored from storage), long before the first successful
# optimizer run, so they read the coordinator's accessors directly.
# ---------------------------------------------------------------------------


def _make_calibration_coord(
    correction=0.94, samples=7, applied=True, last_result="sampled", fidelity=None
):
    coord = _make_opt_coord()
    coord.dispatch_fidelity = MagicMock(
        return_value=(fidelity, 0 if fidelity is None else samples)
    )
    coord.charge_eff_correction = correction
    coord.charge_eff_sample_count = samples
    coord.charge_eff_applied = applied
    coord.charge_eff_last_result = last_result
    coord.discharge_eff_correction = correction
    coord.discharge_eff_sample_count = samples
    coord.discharge_eff_applied = applied
    coord.discharge_eff_last_result = last_result
    return coord


@pytest.mark.parametrize(
    "sensor_cls",
    [ChargeEfficiencyCalibrationSensor, DischargeEfficiencyCalibrationSensor],
    ids=lambda v: v.__name__,
)
def test_efficiency_calibration_reports_percentage(sensor_cls):
    """The correction factor is published as a percentage of nominal."""
    sensor = sensor_cls(_make_calibration_coord(0.94), _make_device(), _make_entry())

    assert sensor.native_value == pytest.approx(94.0)


@pytest.mark.parametrize(
    "sensor_cls",
    [ChargeEfficiencyCalibrationSensor, DischargeEfficiencyCalibrationSensor],
    ids=lambda v: v.__name__,
)
def test_efficiency_calibration_publishes_sample_count_and_reason(sensor_cls):
    """A bare percentage cannot be read; the evidence behind it travels with it."""
    coord = _make_calibration_coord(
        correction=1.0, samples=0, applied=False, last_result="dc_coupled_pv"
    )
    sensor = sensor_cls(coord, _make_device(), _make_entry())

    attrs = sensor.extra_state_attributes

    assert attrs["samples"] == 0
    assert attrs["applied"] is False
    assert attrs["last_result"] == "dc_coupled_pv"
    assert attrs["correction_factor"] == pytest.approx(1.0)
    assert attrs["dispatch_fidelity"] is None
    assert attrs["dispatch_samples"] == 0


def test_efficiency_calibration_sensors_have_distinct_unique_ids():
    """Both directions must survive side by side in the entity registry."""
    coord = _make_calibration_coord()
    entry = _make_entry()

    charge = ChargeEfficiencyCalibrationSensor(coord, _make_device(), entry)
    discharge = DischargeEfficiencyCalibrationSensor(coord, _make_device(), entry)

    assert charge.unique_id != discharge.unique_id


def test_per_battery_calibration_reads_its_own_battery(hass):
    """Each pack's sensor must report that pack, not the fleet average.

    The fleet correction averages the batteries together; when they differ it
    describes neither, and a single derated pack is invisible in it.
    """
    coord = _make_opt_coord()
    coord.battery_calibration_state = MagicMock(
        side_effect=lambda sid, action: {
            ("bat1", ACTION_CHARGING): (0.82, 12, True, "sampled"),
            ("bat2", ACTION_CHARGING): (1.0, 0, False, "battery_not_dispatched"),
        }[(sid, action)]
    )
    coord.battery_dispatch_fidelity = MagicMock(
        side_effect=lambda sid, action: {
            ("bat1", ACTION_CHARGING): (0.99, 12),
            ("bat2", ACTION_CHARGING): (None, 0),
        }[(sid, action)]
    )
    entry = _make_entry()

    worked = BatterySubentryChargeCalibrationSensor(
        coord, _make_device(), entry, "bat1"
    )
    idle = BatterySubentryChargeCalibrationSensor(coord, _make_device(), entry, "bat2")

    assert worked.native_value == pytest.approx(82.0)
    assert worked.extra_state_attributes["samples"] == 12
    assert idle.native_value == pytest.approx(100.0)
    assert idle.extra_state_attributes["last_result"] == "battery_not_dispatched"
    assert worked.extra_state_attributes["dispatch_fidelity"] == pytest.approx(0.99)
    assert idle.extra_state_attributes["dispatch_fidelity"] is None
    assert worked.unique_id != idle.unique_id


def test_per_battery_calibration_names_the_battery_and_direction():
    """Two directions on two packs is four entities; each needs its own identity."""
    coord = _make_opt_coord()
    coord.battery_calibration_state = MagicMock(return_value=(1.0, 0, False, "sampled"))
    entry = _make_entry()

    charge = BatterySubentryChargeCalibrationSensor(
        coord, _make_device(), entry, "bat1"
    )
    discharge = BatterySubentryDischargeCalibrationSensor(
        coord, _make_device(), entry, "bat1"
    )

    assert charge.unique_id != discharge.unique_id
    # Names come from the translation keys (checked end to end in
    # test_entity_names.py); the two directions need distinct keys.
    assert charge.translation_key != discharge.translation_key


def _make_pv_calibration_coord(
    correction=1.12, samples=40, applied=True, last_result="sampled"
):
    coord = _make_forecast_coord()
    coord.pv_correction = MagicMock(return_value=correction)
    coord.pv_sample_count = MagicMock(return_value=samples)
    coord.pv_correction_applied = MagicMock(return_value=applied)
    coord.pv_last_result = MagicMock(return_value=last_result)
    return coord


def test_pv_array_calibration_reports_percentage():
    """A array producing 12% above forecast reads as 112%."""
    sensor = PVArrayCalibrationSensor(
        _make_pv_calibration_coord(1.12), _make_device(), _make_entry(), "pv1"
    )

    assert sensor.native_value == pytest.approx(112.0)


def test_pv_array_calibration_explains_an_array_that_never_learns():
    """Without a production meter an array sits at 100% forever; say so."""
    coord = _make_pv_calibration_coord(
        correction=1.0,
        samples=0,
        applied=False,
        last_result="no_measured_production_sensor",
    )
    sensor = PVArrayCalibrationSensor(coord, _make_device(), _make_entry(), "pv1")

    attrs = sensor.extra_state_attributes

    assert attrs["applied"] is False
    assert attrs["last_result"] == "no_measured_production_sensor"


def test_pv_array_calibration_is_scoped_to_its_own_array():
    """Each sensor must ask about its own subentry, not the first one."""
    coord = _make_pv_calibration_coord()
    sensor = PVArrayCalibrationSensor(coord, _make_device(), _make_entry(), "pv_east")

    _ = sensor.native_value

    coord.pv_correction.assert_called_with("pv_east")


def test_pv_array_calibration_sensors_have_distinct_unique_ids():
    """Two arrays must not collide in the entity registry."""
    coord = _make_pv_calibration_coord()
    entry = _make_entry()

    east = PVArrayCalibrationSensor(coord, _make_device(), entry, "pv_east")
    west = PVArrayCalibrationSensor(coord, _make_device(), entry, "pv_west")

    assert east.unique_id != west.unique_id


# ---------------------------------------------------------------------------
# Device class / state class compatibility
# ---------------------------------------------------------------------------


def test_every_sensor_pairs_a_legal_device_and_state_class():
    """No sensor may pair a device class with a state class HA forbids.

    Home Assistant validates the pair when the entity is added and logs an error
    naming this integration when it does not hold — a MONETARY sensor with state
    class MEASUREMENT was doing exactly that (issue #184). The rule is read from
    HA's own table rather than restated here, so this keeps testing what HA
    enforces as that table changes.

    The classes are instantiated rather than inspected: HA stores an entity's
    declared _attr_ values behind a descriptor, so reading them off the class
    yields the descriptor instead of the value and every pair would look empty.
    """
    from homeassistant.components.sensor import DEVICE_CLASS_STATE_CLASSES

    from custom_components.battery_controller import sensor as sensor_platform

    device, entry = _make_device(), _make_entry()
    offenders = []
    checked = 0
    for name, cls in vars(sensor_platform).items():
        if not isinstance(cls, type) or not issubclass(cls, SensorEntity):
            continue
        coord = (
            _make_forecast_coord()
            if issubclass(cls, sensor_platform.BatteryForecastSensor)
            else _make_opt_coord()
        )
        try:
            sensor = cls(coord, device, entry)
        except TypeError:
            # Per-subentry sensors take the subentry id and its title as well.
            try:
                sensor = cls(coord, device, entry, "sub1", "Sub One")
            except TypeError:
                continue
        checked += 1
        allowed = DEVICE_CLASS_STATE_CLASSES.get(sensor.device_class)
        if (
            sensor.device_class is not None
            and sensor.state_class is not None
            and allowed is not None
            and sensor.state_class not in allowed
        ):
            offenders.append(f"{name}: {sensor.device_class} + {sensor.state_class}")

    assert checked > 10, f"only {checked} sensors instantiated; the walk is broken"
    assert not offenders, "illegal device/state class pairs: " + ", ".join(offenders)
