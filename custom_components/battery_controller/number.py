"""Number platform for Battery Controller integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEGRADATION_COST_PER_CYCLE,
    CONF_MANUAL_POWER_SETPOINT_W,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MIN_PRICE_SPREAD,
    CONF_ZERO_GRID_DEADBAND_W,
    CONF_ZERO_GRID_OFFSET_W,
    DEFAULT_DEGRADATION_COST_PER_CYCLE,
    DEFAULT_MANUAL_POWER_SETPOINT_W,
    DEFAULT_MAX_CHARGE_POWER_KW,
    DEFAULT_MAX_DISCHARGE_POWER_KW,
    DEFAULT_MIN_PRICE_SPREAD,
    DEFAULT_ZERO_GRID_DEADBAND_W,
    DEFAULT_ZERO_GRID_OFFSET_W,
    MODE_MANUAL,
)

_LOGGER = logging.getLogger(__name__)

# Number entities are not polled; state is set by the user or coordinator.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Battery Controller number entities from a config entry."""
    data = entry.runtime_data
    if data is None:
        _LOGGER.warning(
            "Skipping number setup for %s: runtime_data missing", entry.entry_id
        )
        return

    config = data.config
    device = data.device
    if config is None or device is None:
        _LOGGER.warning(
            "Skipping number setup for %s: incomplete runtime_data", entry.entry_id
        )
        return

    entities = [
        DegradationCostNumber(hass, entry, device, config),
        MinPriceSpreadNumber(hass, entry, device, config),
        ZeroGridDeadbandNumber(hass, entry, device, config),
        ZeroGridOffsetNumber(hass, entry, device, config),
        ManualPowerSetpointNumber(hass, entry, device, config),
    ]

    async_add_entities(entities)


class BatteryControllerNumber(NumberEntity):
    """Base class for Battery Controller number entities.

    Subclasses declare where their value lives (``_conf_key``), what it falls
    back to (``_conf_default``) and the unique-id suffix (``_key``); reading and
    writing it is handled here.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _conf_key: str  # Config entry key read and written by this entity
    _conf_default: float  # Value used when the key is absent from the entry
    _key: str  # Unique-id suffix (kept distinct from _conf_key for stability)

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: DeviceInfo,
        config: dict[str, Any],
    ):
        """Initialize the number entity."""
        self.hass = hass
        self._entry = entry
        self._attr_device_info = device
        self._attr_unique_id = f"{entry.entry_id}_{self._key}"
        self._config = config

    def _get_runtime_value(self, key: str, default: float) -> float:
        """Get runtime value from config entry options or data."""
        raw_value = self._entry.options.get(key, self._entry.data.get(key, default))
        try:
            return float(raw_value)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Invalid runtime value for %s on %s: %r; using default %s",
                key,
                self._entry.entry_id,
                raw_value,
                default,
            )
            return float(default)

    async def _set_runtime_value(self, key: str, value: float) -> None:
        """Set a runtime value in the config entry options."""
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, key: value}
        )

    async def async_set_native_value(self, value: float) -> None:
        value = max(self.native_min_value, min(self.native_max_value, value))
        await self._set_runtime_value(self._conf_key, value)
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        return self._get_runtime_value(self._conf_key, self._conf_default)


class DegradationCostNumber(BatteryControllerNumber):
    """Number entity for degradation cost per cycle."""

    _conf_key = CONF_DEGRADATION_COST_PER_CYCLE
    _conf_default = DEFAULT_DEGRADATION_COST_PER_CYCLE
    _key = "degradation_cost"
    _attr_translation_key = "degradation_cost"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 1.00
    _attr_native_step = 0.01
    _attr_native_unit_of_measurement = "EUR/cycle"
    _attr_mode = NumberMode.BOX


class MinPriceSpreadNumber(BatteryControllerNumber):
    """Number entity for minimum price spread."""

    _conf_key = CONF_MIN_PRICE_SPREAD
    _conf_default = DEFAULT_MIN_PRICE_SPREAD
    _key = "min_price_spread"
    _attr_translation_key = "min_price_spread"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 0.50
    _attr_native_step = 0.01
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_mode = NumberMode.BOX


class ZeroGridDeadbandNumber(BatteryControllerNumber):
    """Number entity for zero-grid deadband."""

    _conf_key = CONF_ZERO_GRID_DEADBAND_W
    _conf_default = DEFAULT_ZERO_GRID_DEADBAND_W
    _key = "zero_grid_deadband"
    _attr_translation_key = "zero_grid_deadband"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 500.0
    _attr_native_step = 10.0
    _attr_native_unit_of_measurement = "W"
    _attr_mode = NumberMode.BOX


class ZeroGridOffsetNumber(BatteryControllerNumber):
    """Number entity for the grid power the zero-grid loop regulates to.

    Same sign as the grid power sensor: positive = import, negative = export.
    """

    _conf_key = CONF_ZERO_GRID_OFFSET_W
    _conf_default = DEFAULT_ZERO_GRID_OFFSET_W
    _key = "zero_grid_offset"
    _attr_translation_key = "zero_grid_offset"
    _attr_native_min_value = -500.0
    _attr_native_max_value = 500.0
    _attr_native_step = 10.0
    _attr_native_unit_of_measurement = "W"
    _attr_mode = NumberMode.BOX


class ManualPowerSetpointNumber(BatteryControllerNumber):
    """Number entity for the manual battery power setpoint.

    Active only in 'manual' control mode. Positive = discharge, negative = charge.
    Matches the sensor convention: the battery setpoint sensor mirrors this value.
    SoC limits and power limits are still respected.
    """

    _conf_key = CONF_MANUAL_POWER_SETPOINT_W
    _conf_default = DEFAULT_MANUAL_POWER_SETPOINT_W
    _key = "manual_power_setpoint"
    _attr_translation_key = "manual_power_setpoint"
    _attr_native_step = 100.0
    _attr_native_unit_of_measurement = "W"
    _attr_mode = NumberMode.BOX

    async def async_set_native_value(self, value: float) -> None:
        """Store the setpoint and command it right away in manual mode.

        The real-time loop would pick it up by itself, but it only exists with
        grid sensors; without them the old power kept running until the next
        optimizer run.
        """
        await super().async_set_native_value(value)
        coordinator = self._entry.runtime_data.optimization_coordinator
        if coordinator is not None and coordinator.control_mode == MODE_MANUAL:
            await coordinator.async_request_refresh()

    @property
    def native_min_value(self) -> float:
        try:
            max_charge_kw = float(
                self._config.get(CONF_MAX_CHARGE_POWER_KW, DEFAULT_MAX_CHARGE_POWER_KW)
            )
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Invalid max charge power in config for %s; using default %s",
                self._entry.entry_id,
                DEFAULT_MAX_CHARGE_POWER_KW,
            )
            max_charge_kw = DEFAULT_MAX_CHARGE_POWER_KW
        return -max_charge_kw * 1000

    @property
    def native_max_value(self) -> float:
        try:
            max_discharge_kw = float(
                self._config.get(
                    CONF_MAX_DISCHARGE_POWER_KW, DEFAULT_MAX_DISCHARGE_POWER_KW
                )
            )
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Invalid max discharge power in config for %s; using default %s",
                self._entry.entry_id,
                DEFAULT_MAX_DISCHARGE_POWER_KW,
            )
            max_discharge_kw = DEFAULT_MAX_DISCHARGE_POWER_KW
        return max_discharge_kw * 1000
