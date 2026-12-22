"""Select platform for Battery Controller integration."""

from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_CONTROL_MODE,
    CONTROL_MODES,
)
from .coordinator import OptimizationCoordinator

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Battery Controller select entities from a config entry."""
    data = entry.runtime_data
    if data is None:
        _LOGGER.warning(
            "Skipping select setup for %s: runtime_data missing", entry.entry_id
        )
        return

    device = data.device
    optimization_coordinator = data.optimization_coordinator
    if device is None or optimization_coordinator is None:
        _LOGGER.warning(
            "Skipping select setup for %s: incomplete runtime_data", entry.entry_id
        )
        return

    entities = [
        BatteryControlModeSelect(hass, entry, device, optimization_coordinator),
    ]

    async_add_entities(entities)


class BatteryControlModeSelect(
    CoordinatorEntity[OptimizationCoordinator], SelectEntity
):
    """Select entity for battery control mode."""

    _attr_has_entity_name = True
    _attr_translation_key = "control_mode"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = CONTROL_MODES

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: DeviceInfo,
        optimization_coordinator: OptimizationCoordinator,
    ):
        """Initialize the select entity."""
        super().__init__(optimization_coordinator)
        self.hass = hass
        self._entry = entry
        self._attr_device_info = device
        self._attr_unique_id = f"{entry.entry_id}_control_mode"

    @property
    def available(self) -> bool:
        """Always usable: a failing optimizer is when one wants to switch mode."""
        return True

    @property
    def current_option(self) -> str:
        """Return the current control mode."""
        return str(self.coordinator.control_mode)

    async def async_select_option(self, option: str) -> None:
        """Set the control mode."""
        if option not in CONTROL_MODES:
            _LOGGER.warning("Invalid control mode: %s", option)
            return

        _LOGGER.info("Setting control mode to: %s", option)
        self.coordinator.control_mode = option

        # Persist control mode to config entry options only
        self.hass.config_entries.async_update_entry(
            self._entry,
            options={**self._entry.options, CONF_CONTROL_MODE: option},
        )

        # Trigger re-optimization with new mode
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()
