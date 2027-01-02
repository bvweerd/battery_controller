"""Sensor platform for Battery Controller integration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, cast

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    BATTERY_SUBENTRY_TYPE,
    DOMAIN,
    PV_SUBENTRY_TYPE,
)
from .coordinator import ForecastCoordinator, OptimizationCoordinator

_LOGGER = logging.getLogger(__name__)

# All entities are updated by the coordinator (push model); no parallel polling.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Battery Controller sensors from a config entry."""
    data = entry.runtime_data
    optimization_coordinator = data.optimization_coordinator
    forecast_coordinator = data.forecast_coordinator
    device = data.device
    battery_devices = data.battery_devices
    pv_devices = data.pv_devices

    # Main-device sensors (associated with the config entry, not any subentry)
    async_add_entities(
        [
            # Optimization output sensors
            BatteryOptimalPowerSensor(optimization_coordinator, device, entry),
            BatteryOptimalModeSensor(optimization_coordinator, device, entry),
            BatteryScheduleSensor(optimization_coordinator, device, entry),
            # Battery state sensors
            BatterySoCSensor(optimization_coordinator, device, entry),
            BatteryPowerSensor(optimization_coordinator, device, entry),
            # Forecast sensors (use ForecastCoordinator)
            PVForecastSensor(forecast_coordinator, device, entry),
            ConsumptionForecastSensor(forecast_coordinator, device, entry),
            NetGridForecastSensor(forecast_coordinator, device, entry),
            # Weather logging sensors (stored in recorder for price model training)
            SolarIrradianceSensor(forecast_coordinator, device, entry),
            WindSpeedSensor(forecast_coordinator, device, entry),
            # Financial sensors
            BatteryDailySavingsSensor(optimization_coordinator, device, entry),
            BatteryShadowPriceSensor(optimization_coordinator, device, entry),
            EffectivePriceSensor(optimization_coordinator, device, entry),
            # Grid control sensors
            CurrentGridPowerSensor(optimization_coordinator, device, entry),
            BatteryGridSetpointSensor(optimization_coordinator, device, entry),
            BatteryControlModeSensor(optimization_coordinator, device, entry),
            # Diagnostics
            OptimizationStatusSensor(optimization_coordinator, device, entry),
            ChargeEfficiencyCalibrationSensor(optimization_coordinator, device, entry),
            DischargeEfficiencyCalibrationSensor(
                optimization_coordinator, device, entry
            ),
        ]
    )

    # Per-battery subentry sensors — each call associates entities with that subentry
    for subentry in entry.subentries.values():
        if subentry.subentry_type == BATTERY_SUBENTRY_TYPE:
            batt_device = battery_devices.get(subentry.subentry_id, device)
            async_add_entities(
                [
                    BatterySubentrySetpointSensor(
                        optimization_coordinator,
                        batt_device,
                        entry,
                        subentry.subentry_id,
                    ),
                    BatterySubentrySoCSensor(
                        optimization_coordinator,
                        batt_device,
                        entry,
                        subentry.subentry_id,
                    ),
                    # Per-battery calibration: the fleet sensors average the
                    # packs together, which describes neither when they differ.
                    BatterySubentryChargeCalibrationSensor(
                        optimization_coordinator,
                        batt_device,
                        entry,
                        subentry.subentry_id,
                    ),
                    BatterySubentryDischargeCalibrationSensor(
                        optimization_coordinator,
                        batt_device,
                        entry,
                        subentry.subentry_id,
                    ),
                ],
                config_subentry_id=subentry.subentry_id,
            )

    # Per-PV-array subentry sensors. The forecast series is disabled by default
    # (large list attributes); the calibration sensor is not — it is a single
    # number, and it is the only place a user can see whether the array's
    # forecast is being corrected and why.
    for subentry in entry.subentries.values():
        if subentry.subentry_type == PV_SUBENTRY_TYPE:
            pv_device = pv_devices.get(subentry.subentry_id, device)
            async_add_entities(
                [
                    PVArrayForecastSensor(
                        forecast_coordinator,
                        pv_device,
                        entry,
                        subentry.subentry_id,
                    ),
                    PVArrayCalibrationSensor(
                        forecast_coordinator,
                        pv_device,
                        entry,
                        subentry.subentry_id,
                    ),
                ],
                config_subentry_id=subentry.subentry_id,
            )

    # Migration: remove legacy None-subentry device associations.
    # Before per-subentry device support, battery/PV devices were registered under the
    # main config entry (subentry=None). After async_add_entities with config_subentry_id,
    # the device has both None and the subentry ID in its associations, causing it to
    # appear in both "not under a sub-item" and the correct subentry in the HA UI.
    device_registry = dr.async_get(hass)
    _get_dev = getattr(device_registry, "async_get_device_by_identifier", None)
    for sid in list(battery_devices) + list(pv_devices):
        if _get_dev is not None:
            dev = _get_dev((DOMAIN, sid), entry.entry_id)
        else:
            # Fallback for HA versions before async_get_device_by_identifier.
            dev = device_registry.async_get_device(identifiers={(DOMAIN, sid)})
        if dev is None:
            continue
        if hasattr(dev, "config_entry_id"):
            # Home Assistant 2026.10+: a device belongs to exactly one config entry
            # and subentry. Removing the main-entry link would delete the device, so
            # a device still outside its subentry is moved into it instead.
            if dev.config_entry_id == entry.entry_id and dev.config_subentry_id is None:
                # Passed as a mapping so the call type-checks against the
                # older Home Assistant releases this integration supports,
                # which do not have the keyword (the hasattr guard above keeps
                # it from running there).
                move: dict[str, Any] = {"new_config_subentry_id": sid}
                device_registry.async_update_device(dev.id, **move)
        elif None in dev.config_entries_subentries.get(entry.entry_id, set()):
            device_registry.async_update_device(
                dev.id,
                remove_config_entry_id=entry.entry_id,
                remove_config_subentry_id=None,
            )


class BatteryControllerSensor(CoordinatorEntity[OptimizationCoordinator], SensorEntity):
    """Base class for Battery Controller sensors backed by OptimizationCoordinator.

    Subclasses set ``_key``, the entity's suffix in the unique ID. Per-subentry
    sensors, whose key depends on the subentry, pass it to ``__init__`` instead.
    """

    _attr_has_entity_name = True
    coordinator: OptimizationCoordinator
    _key: str = ""

    def __init__(
        self,
        coordinator: OptimizationCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        key: str | None = None,
    ):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_device_info = device
        if key is not None:
            self._key = key
        self._attr_unique_id = f"{entry.entry_id}_{self._key}"

    def _get_optimization_result(self) -> Any:
        """Get the latest optimization result from the optimization coordinator."""
        if self.coordinator and self.coordinator.data:
            return self.coordinator.data.get("optimization_result")
        return None


class BatteryForecastSensor(CoordinatorEntity[ForecastCoordinator], SensorEntity):
    """Base class for Battery Controller sensors backed by ForecastCoordinator."""

    _attr_has_entity_name = True
    coordinator: ForecastCoordinator
    _key: str = ""

    def __init__(
        self,
        coordinator: ForecastCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        key: str | None = None,
    ):
        """Initialize the forecast sensor."""
        super().__init__(coordinator)
        self._attr_device_info = device
        if key is not None:
            self._key = key
        self._attr_unique_id = f"{entry.entry_id}_{self._key}"


class BatteryOptimalPowerSensor(BatteryControllerSensor):
    """Sensor for recommended battery power.

    Positive = discharge, Negative = charge (matches battery_setpoint convention).
    """

    _attr_translation_key = "optimal_power"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "optimal_power"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        # Convert kW to W and invert sign for consistency with battery_setpoint
        # Optimizer uses (positive=charge, negative=discharge)
        # Sensor uses (positive=discharge, negative=charge)
        value = -float(self.coordinator.data.get("optimal_power_kw", 0.0)) * 1000
        return round(value, 0) or 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return {
            "optimal_mode": self.coordinator.data.get("optimal_mode", ACTION_IDLE),
            "current_price": self.coordinator.data.get("current_price", 0.0),
        }


class BatteryOptimalModeSensor(BatteryControllerSensor):
    """Sensor for recommended battery mode."""

    _attr_translation_key = "optimal_mode"
    _key = "optimal_mode"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        return str(self.coordinator.data.get("optimal_mode", ACTION_IDLE))


class BatteryScheduleSensor(BatteryControllerSensor):
    """Sensor for the full battery schedule (as attributes)."""

    _attr_translation_key = "schedule"
    # Large list attributes (96-step schedules); disable by default to reduce
    # recorder load. Users who need these can enable them explicitly.
    _attr_entity_registry_enabled_default = False
    _key = "schedule"
    # Cap at 24 hours of schedule steps to keep attributes below the 16 KB
    # recorder limit. The optimizer may plan further ahead, but the extra steps
    # are not stored in the DB regardless, and the warning fires every run.
    _MAX_SCHEDULE_STEPS = 96  # 24 h × 4 steps/h at 15-min resolution

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        mode_schedule = self.coordinator.data.get("mode_schedule", [])
        n_charging = sum(1 for m in mode_schedule if m == ACTION_CHARGING)
        n_discharging = sum(1 for m in mode_schedule if m == ACTION_DISCHARGING)
        n_idle = sum(1 for m in mode_schedule if m == ACTION_IDLE)
        return f"C:{n_charging} D:{n_discharging} I:{n_idle}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        result = self.coordinator.data.get("optimization_result")
        cap = self._MAX_SCHEDULE_STEPS
        attrs = {
            "step_start_times_iso": self.coordinator.data.get(
                "step_start_times_iso", []
            )[:cap],
            "step_durations_hours": self.coordinator.data.get(
                "step_durations_hours", []
            )[:cap],
            "power_schedule_kw": [
                -v for v in self.coordinator.data.get("power_schedule_kw", [])[:cap]
            ],
            "mode_schedule": self.coordinator.data.get("mode_schedule", [])[:cap],
            "soc_schedule_kwh": self.coordinator.data.get("soc_schedule_kwh", [])[
                : cap + 1
            ],
        }
        if result is not None:
            attrs["grid_price_forecast"] = result.price_forecast[:cap]
            attrs["pv_forecast_kw"] = result.pv_forecast[:cap]
            attrs["consumption_forecast_kw"] = result.consumption_forecast[:cap]
        price_forecast_model = self.coordinator.data.get("price_forecast_model")
        if price_forecast_model is not None:
            attrs["grid_price_forecast_predicted"] = price_forecast_model[:cap]
        feed_in_price_forecast = self.coordinator.data.get("feed_in_price_forecast")
        if feed_in_price_forecast is not None:
            attrs["feed_in_price_forecast"] = feed_in_price_forecast[:cap]
        feed_in_price_forecast_model = self.coordinator.data.get(
            "feed_in_price_forecast_model"
        )
        if feed_in_price_forecast_model is not None:
            attrs["feed_in_price_forecast_predicted"] = feed_in_price_forecast_model[
                :cap
            ]
        return attrs


class BatterySoCSensor(BatteryControllerSensor):
    """Sensor for combined battery state of charge across all batteries."""

    _attr_translation_key = "soc"
    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "soc"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        battery_state = self.coordinator.data.get("battery_state")
        if battery_state:
            return float(round(battery_state.soc_percent, 1))
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        battery_state = self.coordinator.data.get("battery_state")
        if battery_state:
            return {
                "soc_kwh": round(battery_state.soc_kwh, 3),
                "power_kw": round(battery_state.power_kw, 3),
                "mode": battery_state.mode,
            }
        return {}


class BatteryPowerSensor(BatteryControllerSensor):
    """Sensor for current battery power."""

    _attr_translation_key = "battery_power"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "battery_power"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        battery_state = self.coordinator.data.get("battery_state")
        if battery_state:
            return float(round(battery_state.power_kw, 3))
        return None


class PVForecastSensor(BatteryForecastSensor):
    """Sensor for PV production forecast.

    Reports total panel production: AC-coupled plus DC-coupled arrays. The
    state used to be the AC series alone, which reads a permanent 0 kW on a
    fully DC-coupled system even while the panels are at full output — there
    the AC series is legitimately empty and everything sits in the DC series.
    The AC/DC split stays available in the attributes.

    No inverter derating is applied here: this is what the panels produce,
    not what reaches the AC bus. Grid exchange is the net load sensor's job,
    and that one does apply DC_TO_AC_INVERTER_EFFICIENCY.
    """

    _attr_translation_key = "pv_forecast"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "pv_forecast"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        ac_kw = self.coordinator.data.get("current_pv_kw", 0.0) or 0.0
        dc_kw = self.coordinator.data.get("current_dc_pv_kw", 0.0) or 0.0
        return round(float(ac_kw) + float(dc_kw), 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        ac_forecast = self.coordinator.data.get("pv_forecast_kw", [])
        attrs: dict[str, Any] = {
            "forecast_kw": ac_forecast,
            "forecast_interval_minutes": self.coordinator.data.get(
                "forecast_interval_minutes", 60
            ),
            "current_ac_pv_kw": round(
                float(self.coordinator.data.get("current_pv_kw", 0.0) or 0.0), 3
            ),
        }
        dc_forecast = self.coordinator.data.get("pv_dc_forecast_kw", [])
        if dc_forecast and any(v > 0 for v in dc_forecast):
            attrs["dc_forecast_kw"] = dc_forecast
            attrs["current_dc_pv_kw"] = self.coordinator.data.get(
                "current_dc_pv_kw", 0.0
            )
            # Total series, so a DC-coupled system can chart production
            # without having to add the two series itself.
            attrs["total_forecast_kw"] = [
                round(a + d, 3) for a, d in zip(ac_forecast, dc_forecast)
            ]
        return attrs


class ConsumptionForecastSensor(BatteryForecastSensor):
    """Sensor for consumption forecast."""

    _attr_translation_key = "consumption_forecast"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "consumption_forecast"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return cast(
            float | None, self.coordinator.data.get("current_consumption_kw", 0.0)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return {
            "forecast_kw": self.coordinator.data.get("consumption_forecast_kw", []),
            "forecast_interval_minutes": self.coordinator.data.get(
                "forecast_interval_minutes", 60
            ),
        }


class NetGridForecastSensor(BatteryForecastSensor):
    """Sensor for net grid power forecast (without battery = consumption - PV)."""

    _attr_translation_key = "net_grid_forecast"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "net_grid_forecast"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return cast(float | None, self.coordinator.data.get("current_net_load_kw", 0.0))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return {
            "forecast_kw": self.coordinator.data.get("net_load_forecast_kw", []),
            "forecast_interval_minutes": self.coordinator.data.get(
                "forecast_interval_minutes", 60
            ),
        }


class SolarIrradianceSensor(BatteryForecastSensor):
    """Sensor for solar irradiance (GHI) — logged to recorder for price model training."""

    _attr_translation_key = "ghi"
    _attr_native_unit_of_measurement = "W/m²"
    _attr_device_class = SensorDeviceClass.IRRADIANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key = "ghi"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return cast(float | None, self.coordinator.data.get("current_ghi_wm2"))


class WindSpeedSensor(BatteryForecastSensor):
    """Sensor for wind speed — logged to recorder for price model training."""

    _attr_translation_key = "wind_speed_ms"
    _attr_native_unit_of_measurement = "m/s"
    _attr_device_class = SensorDeviceClass.WIND_SPEED
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key = "wind_speed_ms"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return cast(float | None, self.coordinator.data.get("current_wind_speed_ms"))


class BatteryDailySavingsSensor(BatteryControllerSensor):
    """Estimated savings of the CURRENT plan over the optimization horizon.

    Not a running total. The value is a forward-looking estimate for the horizon
    the optimizer just solved (up to 36 h), recomputed from scratch on every run,
    so it moves both up and down as prices and forecasts change.

    That is why the state class is MEASUREMENT rather than TOTAL: TOTAL makes the
    recorder accumulate the difference between consecutive states into a
    long-term sum, which for a fluctuating forecast produces a meaningless
    running figure and an incorrect cost in the energy dashboard.

    Home Assistant allows only TOTAL alongside the MONETARY device class, and
    logs an error for anything else, so keeping MEASUREMENT means carrying no
    device class at all (issue #184). That is the right way round: MONETARY
    describes an amount of money held or spent, which a forward-looking estimate
    is not, and the alternatives both cost more than the currency styling is
    worth — TOTAL fabricates the running sum described above, and dropping the
    state class instead would give up the min/mean/max statistics that are
    exactly what a fluctuating estimate should be recorded as. The unit still
    says EUR, and the shadow-price sensor already reads EUR/kWh the same way.
    """

    _attr_translation_key = "daily_savings"
    _attr_native_unit_of_measurement = "EUR"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "daily_savings"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return round(float(self.coordinator.data.get("savings", 0.0)), 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        attrs = {
            "baseline_cost": round(self.coordinator.data.get("baseline_cost", 0.0), 3),
            "optimized_cost": round(self.coordinator.data.get("total_cost", 0.0), 3),
        }
        grid_share = self.coordinator.data.get("grid_energy_share")
        result = self.coordinator.data.get("optimization_result")
        if grid_share is not None and result is not None:
            # An estimate; the supplier decides whether the credit is paid.
            attrs["storage_tax_credit"] = round(result.storage_tax_credit_eur, 3)
            attrs["grid_energy_share"] = round(grid_share, 3)
        return attrs


class BatteryShadowPriceSensor(BatteryControllerSensor):
    """Sensor for the shadow price (marginal value) of stored energy.

    Represents how much future electricity costs decrease per additional kWh
    stored in the battery right now, derived from the DP value function.

    Use as a decision threshold:
    - Charge when buy_price < shadow_price * sqrt(RTE): buying 1 kWh AC stores
      only sqrt(RTE) kWh, each worth the shadow price.
    - Export/discharge when feed_in_price > shadow_price / sqrt(RTE): taking
      1 kWh out of the battery yields only sqrt(RTE) kWh at the meter.
    """

    _attr_translation_key = "shadow_price"
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "shadow_price"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return cast(float | None, self.coordinator.data.get("shadow_price_eur_kwh"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        shadow_price = self.coordinator.data.get("shadow_price_eur_kwh", 0.0)
        rte = self.coordinator.battery_config.round_trip_efficiency
        sqrt_rte_val = rte**0.5
        export_credit = self.coordinator.data.get("current_export_credit", 0.0)
        return {
            "shadow_price_eur_kwh": shadow_price,
            # Minimum sell price at which discharging/exporting captures full value:
            # 1 kWh drawn from the battery reaches the meter as sqrt(RTE) kWh, so
            # the sell price must exceed lambda / sqrt(RTE) to beat holding it.
            # A storage tax credit comes on top of the sell price.
            "discharge_threshold_eur_kwh": (
                round(shadow_price / sqrt_rte_val - export_credit, 4)
                if sqrt_rte_val > 0
                else None
            ),
            # Maximum buy price at which charging is still economically justified:
            # 1 kWh bought stores only sqrt(RTE) kWh, worth lambda * sqrt(RTE).
            "charge_threshold_eur_kwh": round(shadow_price * sqrt_rte_val, 4),
        }


class EffectivePriceSensor(BatteryControllerSensor, RestoreEntity):
    """Price per kWh of an extra load, given the forecasts and the plan.

    See effective_prices. It assumes that the battery follows the plan, so it
    does not reflect a manual setpoint.

    The plan only looks ahead. The price of every period that has started today
    is kept, also across a restart, so that a graph can show the whole day.
    """

    _attr_translation_key = "effective_price"
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    # Long lists that change every run: keep them out of the recorder.
    _unrecorded_attributes = frozenset({"raw_today", "raw_tomorrow"})
    _key = "effective_price"

    def __init__(
        self,
        coordinator: OptimizationCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device, entry)
        # UTC start of each period of today that has started → its price
        self._started: dict[datetime, float] = {}
        self._remember_started()

    async def async_added_to_hass(self) -> None:
        """Restore the prices of the periods before the restart."""
        await super().async_added_to_hass()
        if (stored := await self.async_get_last_extra_data()) is None:
            return
        restored: dict[datetime, float] = {}
        for stamp, price in (stored.as_dict().get("started") or {}).items():
            start = dt_util.parse_datetime(stamp)
            if start is not None and isinstance(price, (int, float)):
                restored[dt_util.as_utc(start)] = float(price)
        self._started = {**restored, **self._started}
        self._remember_started()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Return the prices to keep across a restart."""
        return RestoredExtraData(
            {"started": {s.isoformat(): price for s, price in self._started.items()}}
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._remember_started()
        super()._handle_coordinator_update()

    def _remember_started(self) -> None:
        """Keep the planned price of every period of today that has started.

        Not while the price sensor is away: those are estimates, possibly in
        longer periods, and the real prices are known once it is back.
        """
        data = self.coordinator.data or {}
        now = dt_util.utcnow()
        length = timedelta(minutes=data.get("price_interval") or 60)
        # "live+historical_model": only the hours beyond the sensor are estimated
        live = data.get("price_forecast_source", "live").startswith("live")
        estimated_from = data.get("estimated_prices_from")
        for start, price in zip(
            data.get("price_period_starts", []) if live else [],
            data.get("effective_price_forecast", []),
        ):
            # A paused plan can run on into its estimated part
            if estimated_from is not None and start >= estimated_from:
                break
            if start + length > now >= start:
                self._started[start] = price
            elif start <= now:
                # Over already: a later plan must not rewrite it
                self._started.setdefault(start, price)
        midnight = dt_util.as_utc(dt_util.start_of_local_day())
        self._started = {s: p for s, p in self._started.items() if s >= midnight}

    def _periods(self) -> list[tuple[datetime, datetime, float]]:
        """Start, end and price of every planned period that is not over yet.

        A paused optimizer keeps publishing its last plan, so the first entry
        of that plan is not necessarily the current one.
        """
        data = self.coordinator.data or {}
        length = timedelta(minutes=data.get("price_interval") or 60)
        now = dt_util.utcnow()
        return [
            (start, start + length, price)
            for start, price in zip(
                data.get("price_period_starts", []),
                data.get("effective_price_forecast", []),
            )
            if start + length > now
        ]

    @property
    def native_value(self) -> float | None:
        periods = self._periods()
        if not periods or periods[0][0] > dt_util.utcnow():
            return None
        return round(periods[0][2], 5)

    def _whole_day(
        self, day: datetime, periods: list[tuple[datetime, datetime, float]]
    ) -> list[dict[str, Any]]:
        """Every period of a local day; empty when the plan does not reach it.

        Price cards often place values by position instead of by time, so a
        period keeps its place. One that is over has the price it had; one
        without any price, such as beyond the horizon, has the value None.
        """
        midnight = dt_util.as_utc(day)
        next_midnight = dt_util.as_utc(day + timedelta(days=1))
        planned = {
            start: price
            for start, _, price in periods
            if midnight <= start < next_midnight
        }
        if not planned:
            return []
        length = periods[0][1] - periods[0][0]
        first_planned = periods[0][0]
        buy = (self.coordinator.data or {}).get("started_prices_today") or {}
        entries: list[dict[str, Any]] = []
        start = midnight
        while start < next_midnight:
            price = planned.get(start)
            if price is None and start < first_planned:
                # What it was, or else what buying cost then
                price = self._started.get(start, buy.get(start))
            entries.append(
                {
                    "start": dt_util.as_local(start).isoformat(),
                    "end": dt_util.as_local(start + length).isoformat(),
                    "value": None if price is None else round(price, 5),
                }
            )
            start += length
        return entries

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Forecast in the Nord Pool format, which many price cards can read."""
        if self.coordinator.data is None:
            return {}
        periods = self._periods()
        # Local midnights: adding a day to a zoned datetime keeps the wall clock,
        # also on the days the clock changes.
        today = dt_util.start_of_local_day()
        estimated_from = self.coordinator.data.get("estimated_prices_from")
        net_load_error = self.coordinator.data.get("net_load_error_kw")
        return {
            "raw_today": self._whole_day(today, periods),
            "raw_tomorrow": self._whole_day(today + timedelta(days=1), periods),
            # Later prices are not published yet but estimated from history.
            "estimated_from": (
                dt_util.as_local(estimated_from).isoformat() if estimated_from else None
            ),
            # Measured minus forecast consumption less PV, over the last quarter
            # of an hour; the coming hours are corrected with it.
            "net_load_error_kw": (
                None if net_load_error is None else round(net_load_error, 3)
            ),
        }


class CurrentGridPowerSensor(BatteryControllerSensor):
    """Sensor for current grid power (import/export)."""

    _attr_translation_key = "current_grid_power"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _key = "current_grid_power"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        action = self.coordinator.data.get("control_action", {})
        return round(float(action.get("current_grid_w", 0.0)) / 1000, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        action = self.coordinator.data.get("control_action", {})
        current_grid_kw = action.get("current_grid_w", 0.0) / 1000
        return {
            "direction": (
                "importing"
                if current_grid_kw > 0
                else "exporting"
                if current_grid_kw < 0
                else "balanced"
            ),
            "import_kw": round(max(0.0, current_grid_kw), 3),
            "export_kw": round(abs(min(0.0, current_grid_kw)), 3),
        }


class BatteryGridSetpointSensor(BatteryControllerSensor):
    """Sensor for the battery power setpoint (charge/discharge target).

    Positive = discharge, Negative = charge.

    Two modes:
    - With power sensors: real-time calculated setpoint (HA-controlled)
    - Without power sensors: 0 when optimal_mode is zero_grid (battery-controlled)
    """

    _attr_translation_key = "battery_setpoint"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "battery_setpoint"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        action = self.coordinator.data.get("control_action", {})
        # Invert sign: controller uses (positive=charge, negative=discharge)
        # but sensor convention is (positive=discharge, negative=charge)
        # Use `or 0.0` to avoid -0.0 display
        value = -action.get("target_power_w", 0.0)
        return round(value, 0) or 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return cast(dict[str, Any], self.coordinator.data.get("control_action", {}))


class BatterySubentrySetpointSensor(BatteryControllerSensor):
    """Per-battery setpoint sensor based on headroom-split of the combined setpoint.

    Positive = discharge, Negative = charge (sensor convention).
    """

    # Named through the translation key only: the subentry's own device
    # carries its name, and has_entity_name prefixes it.
    _attr_translation_key = "battery_subentry_setpoint"

    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: OptimizationCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        subentry_id: str,
    ):
        super().__init__(coordinator, device, entry, f"setpoint_{subentry_id}")
        self._subentry_id = subentry_id

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        setpoints = self.coordinator.data.get("battery_setpoints", {})
        kw = setpoints.get(self._subentry_id, 0.0)
        # Invert sign: controller positive=charge → sensor positive=discharge
        return round(-kw * 1000, 0) or 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        per_states = self.coordinator.data.get("per_battery_states", {})
        state = per_states.get(self._subentry_id)
        if state is None:
            return {}
        return {
            "soc_percent": round(state.soc_percent, 1),
            "soc_kwh": round(state.soc_kwh, 3),
            "power_kw": round(state.power_kw, 3),
            "mode": state.mode,
        }


class BatterySubentrySoCSensor(BatteryControllerSensor):
    """Per-battery state-of-charge sensor."""

    # Named through the translation key only: the subentry's own device
    # carries its name, and has_entity_name prefixes it.
    _attr_translation_key = "battery_subentry_soc"

    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: OptimizationCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        subentry_id: str,
    ):
        super().__init__(coordinator, device, entry, f"soc_{subentry_id}")
        self._subentry_id = subentry_id

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        per_states = self.coordinator.data.get("per_battery_states", {})
        state = per_states.get(self._subentry_id)
        if state is None:
            return None
        return float(round(state.soc_percent, 1))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        per_states = self.coordinator.data.get("per_battery_states", {})
        state = per_states.get(self._subentry_id)
        if state is None:
            return {}
        return {
            "soc_kwh": round(state.soc_kwh, 3),
            "power_kw": round(state.power_kw, 3),
            "mode": state.mode,
        }


class PVArrayForecastSensor(BatteryForecastSensor):
    """Diagnostic sensor for a single PV array's expected output and forecast."""

    # Named through the translation key only: the subentry's own device
    # carries its name, and has_entity_name prefixes it.
    _attr_translation_key = "pv_array_forecast"

    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: ForecastCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        subentry_id: str,
    ):
        super().__init__(coordinator, device, entry, f"pv_array_forecast_{subentry_id}")
        self._subentry_id = subentry_id

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        forecasts = self.coordinator.data.get("per_pv_array_forecasts", {})
        forecast = forecasts.get(self._subentry_id, [])
        return forecast[0] if forecast else 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        forecasts = self.coordinator.data.get("per_pv_array_forecasts", {})
        return {
            "forecast_kw": forecasts.get(self._subentry_id, []),
            "forecast_interval_minutes": self.coordinator.data.get(
                "forecast_interval_minutes", 60
            ),
        }


class BatteryControlModeSensor(BatteryControllerSensor):
    """Sensor for the current control mode."""

    _attr_translation_key = "control_mode"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _key = "control_mode"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        return str(self.coordinator.data.get("control_mode", "hybrid"))


class OptimizationStatusSensor(BatteryControllerSensor):
    """Sensor for optimization status / diagnostics."""

    _attr_translation_key = "optimization_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _key = "optimization_status"

    @property
    def available(self) -> bool:
        """Stay readable while the optimizer fails: this says why it does."""
        return True

    @property
    def native_value(self) -> str:
        """Return the native value of the sensor."""
        if self.coordinator.data is None:
            return "initializing"
        if not self.coordinator.optimization_enabled:
            return "disabled"
        # The reason, not only last_update_success: the real-time loop sets that
        # flag back to True on its next publish, seconds after a failed run.
        if (
            not self.coordinator.last_update_success
            or self.coordinator.last_failure_reason
        ):
            return "failed"
        last_success = self.coordinator.last_success_time
        if last_success is not None:
            age = dt_util.utcnow() - last_success
            if age > self._stale_after():
                return "stale"
        return "ok"

    def _stale_after(self) -> timedelta:
        """Age after which the last successful run counts as stale.

        Runs are driven by the price periods (a boundary run plus a mid-period
        run), not by the coordinator's 60-minute fallback interval, so two
        missed price periods is the meaningful threshold: 30 min with
        quarter-hourly prices, 2 h with hourly ones. Deriving it from the
        fallback interval left a stuck optimizer reported "ok" for 2.5 hours.
        """
        price_interval_min = 60.0
        if self.coordinator.data:
            try:
                price_interval_min = float(
                    self.coordinator.data.get("price_interval") or 60
                )
            except (TypeError, ValueError):
                price_interval_min = 60.0
        return timedelta(minutes=max(30.0, 2 * price_interval_min))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        last_success = self.coordinator.last_success_time
        interval = self.coordinator.update_interval or timedelta(minutes=15)
        age_minutes = (
            round((dt_util.utcnow() - last_success).total_seconds() / 60, 1)
            if last_success is not None
            else None
        )
        attrs: dict[str, Any] = {
            "last_update_success": self.coordinator.last_update_success,
            "failure_reason": self.coordinator.last_failure_reason,
            "stand_down_reason": self.coordinator.stand_down_reason,
            "last_success": str(last_success) if last_success else None,
            "age_minutes": age_minutes,
            "update_interval_minutes": interval.total_seconds() / 60,
            "stale_after_minutes": self._stale_after().total_seconds() / 60,
        }
        if self.coordinator.data is None:
            return attrs
        result = self.coordinator.data.get("optimization_result")
        if result is None:
            return attrs
        attrs.update(
            {
                "n_steps": len(result.power_schedule_kw),
                "total_cost": round(result.total_cost, 3),
                "baseline_cost": round(result.baseline_cost, 3),
                "savings": round(result.savings, 3),
                "current_price": self.coordinator.data.get("current_price", 0.0),
                "price_forecast_source": self.coordinator.data.get(
                    "price_forecast_source", "live"
                ),
                "timestamp": str(self.coordinator.data.get("timestamp", "")),
            }
        )
        return attrs


class BatteryEfficiencyCalibrationSensor(BatteryControllerSensor):
    """Base class for the learned battery efficiency corrections.

    The correction is reported as a percentage of nominal: 100% means the
    battery moves exactly as much energy within a step as the model assumes,
    96% means it manages 4% less and the DP plans accordingly.

    The number on its own is ambiguous — an untouched 100% looks identical to
    a measured 100% — so ``samples`` and ``last_result`` are published
    alongside it. Several values of ``last_result`` are permanent for a given
    setup rather than a passing condition: a DC-coupled system never samples
    at all, and a control mode that does not execute the DP schedule verbatim
    (zero_grid, manual) never will either.
    """

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def _calibration(self) -> tuple[float, int, bool, str]:
        """Return (correction, samples, applied, last_result) for this direction."""
        raise NotImplementedError

    def _dispatch(self) -> tuple[float | None, int]:
        """Return (measured/commanded throughput, samples) for this direction."""
        raise NotImplementedError

    @property
    def native_value(self) -> float:
        correction, _samples, _applied, _result = self._calibration()
        return round(correction * 100, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        correction, samples, applied, last_result = self._calibration()
        fidelity, fidelity_samples = self._dispatch()
        return {
            "correction_factor": round(correction, 4),
            "samples": samples,
            "applied": applied,
            "last_result": last_result,
            # Measured over commanded throughput from the energy counters.
            # Never applied to the curve: it sits on the same side of the
            # inverter as the setpoint, so it shows whether the device followed
            # its instruction, not what it lost carrying it out.
            "dispatch_fidelity": (round(fidelity, 4) if fidelity is not None else None),
            "dispatch_samples": fidelity_samples,
        }


class ChargeEfficiencyCalibrationSensor(BatteryEfficiencyCalibrationSensor):
    """Learned correction on the charge-side SoC transition, fleet-wide.

    The capacity-weighted aggregate of the per-battery corrections — what the
    DP is actually handed, since it plans one SoC for the whole fleet. The
    per-battery sensors say which pack the number came from.
    """

    _attr_translation_key = "charge_eff_correction"
    _key = "charge_eff_correction"

    def _calibration(self) -> tuple[float, int, bool, str]:
        return (
            self.coordinator.charge_eff_correction,
            self.coordinator.charge_eff_sample_count,
            self.coordinator.charge_eff_applied,
            self.coordinator.charge_eff_last_result,
        )

    def _dispatch(self) -> tuple[float | None, int]:
        return self.coordinator.dispatch_fidelity(ACTION_CHARGING)


class DischargeEfficiencyCalibrationSensor(BatteryEfficiencyCalibrationSensor):
    """Learned correction on the discharge-side SoC transition, fleet-wide."""

    _attr_translation_key = "discharge_eff_correction"
    _key = "discharge_eff_correction"

    def _calibration(self) -> tuple[float, int, bool, str]:
        return (
            self.coordinator.discharge_eff_correction,
            self.coordinator.discharge_eff_sample_count,
            self.coordinator.discharge_eff_applied,
            self.coordinator.discharge_eff_last_result,
        )

    def _dispatch(self) -> tuple[float | None, int]:
        return self.coordinator.dispatch_fidelity(ACTION_DISCHARGING)


class BatterySubentryCalibrationSensor(BatteryEfficiencyCalibrationSensor):
    """One battery's own learned efficiency correction.

    Reported per battery because the causes are per battery: the dispatcher
    concentrates a setpoint on one pack at a time, so a single fleet number
    describes whichever machine happened to be picked. A pack that is losing
    capacity shows up here as a correction below 100% while its sibling stays
    at nominal — on the fleet sensor the two are averaged into something that
    describes neither.

    ``last_result`` says why a pack is not learning; ``battery_not_dispatched``
    is the common one and is not a fault — it means the other battery has been
    doing the work.
    """

    _action: str = ACTION_CHARGING

    def __init__(
        self,
        coordinator: OptimizationCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        subentry_id: str,
    ):
        super().__init__(coordinator, device, entry, f"{self._key}_{subentry_id}")
        self._subentry_id = subentry_id

    def _calibration(self) -> tuple[float, int, bool, str]:
        return self.coordinator.battery_calibration_state(
            self._subentry_id, self._action
        )

    def _dispatch(self) -> tuple[float | None, int]:
        return self.coordinator.battery_dispatch_fidelity(
            self._subentry_id, self._action
        )


class BatterySubentryChargeCalibrationSensor(BatterySubentryCalibrationSensor):
    """One battery's learned charge-side correction."""

    _attr_translation_key = "battery_charge_eff_correction"
    _action = ACTION_CHARGING
    _key = "charge_eff_correction"


class BatterySubentryDischargeCalibrationSensor(BatterySubentryCalibrationSensor):
    """One battery's learned discharge-side correction."""

    _attr_translation_key = "battery_discharge_eff_correction"
    _action = ACTION_DISCHARGING
    _key = "discharge_eff_correction"


class PVArrayCalibrationSensor(BatteryForecastSensor):
    """Learned correction on one PV array's forecast.

    100% means the array produces what the model predicts. Below that the
    forecast is optimistic (soiling, a dead string, a wrong tilt or
    orientation entry); above it the array outperforms the model. Shading is
    a function of sun position rather than a constant gain, so it is not
    something this can capture.

    Reported per array because the causes are per array. ``applied`` stays
    False until the sample window has filled, and ``last_result`` says why an
    array is not learning — most often that it has no measured production
    sensor configured.
    """

    # Named through the translation key only: the subentry's own device
    # carries its name, and has_entity_name prefixes it.
    _attr_translation_key = "pv_array_calibration"

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: ForecastCoordinator,
        device: DeviceInfo,
        entry: ConfigEntry,
        subentry_id: str,
    ):
        super().__init__(coordinator, device, entry, f"pv_calibration_{subentry_id}")
        self._subentry_id = subentry_id

    @property
    def native_value(self) -> float:
        return round(self.coordinator.pv_correction(self._subentry_id) * 100, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "correction_factor": round(
                self.coordinator.pv_correction(self._subentry_id), 4
            ),
            "samples": self.coordinator.pv_sample_count(self._subentry_id),
            "applied": self.coordinator.pv_correction_applied(self._subentry_id),
            "last_result": self.coordinator.pv_last_result(self._subentry_id),
            "band_corrections": {
                str(b): round(c, 4)
                for b, c in self.coordinator.pv_band_corrections(
                    self._subentry_id
                ).items()
            },
        }
