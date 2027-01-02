"""Battery Controller integration for Home Assistant."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    storage,
)
from homeassistant.helpers.device_registry import DeviceInfo

# Home Assistant looks up async_migrate_entry on the integration package
# (this module), not on config_flow — without this re-export, entries from
# older config versions fail setup with "Migration handler not found".
from .config_flow import async_migrate_entry  # noqa: F401
from .const import (
    BATTERY_SUBENTRY_TYPE,
    CONF_CAPACITY_KWH,
    CONF_CHARGE_EFFICIENCY_CURVE,
    CONF_CONTROL_MODE,
    CONF_DEGRADATION_COST_PER_CYCLE,
    CONF_DISCHARGE_EFFICIENCY_CURVE,
    CONF_HIGH_SOC_CHARGE_THRESHOLD_PCT,
    CONF_HIGH_SOC_MAX_CHARGE_KW,
    CONF_LOW_SOC_DISCHARGE_THRESHOLD_PCT,
    CONF_LOW_SOC_MAX_DISCHARGE_KW,
    CONF_MANUAL_POWER_SETPOINT_W,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_SOC_PERCENT,
    CONF_MIN_PRICE_SPREAD,
    CONF_MIN_SOC_PERCENT,
    CONF_NAME,
    CONF_PV_DC_COUPLED,
    CONF_PV_DC_EFFICIENCY,
    CONF_PV_DC_PEAK_POWER_KWP,
    CONF_ZERO_GRID_DEADBAND_W,
    CONF_ZERO_GRID_OFFSET_W,
    DEFAULT_MAX_CHARGE_POWER_KW,
    DEFAULT_MAX_DISCHARGE_POWER_KW,
    DOMAIN,
    PLATFORMS,
    PV_SUBENTRY_TYPE,
)
from .coordinator import (
    ForecastCoordinator,
    OptimizationCoordinator,
    WeatherDataCoordinator,
)

if TYPE_CHECKING:
    # Home Assistant 2026.10+ validates with probatio and aliases voluptuous to it
    # at runtime, so Core's signatures expect probatio types. Older releases still
    # ship voluptuous, which is why the runtime import stays as it is.
    import probatio as vol
else:
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

# A TypedDict before Home Assistant 2026.12, a dataclass from then on. Type
# checkers accept expanding a plain dict only for the latter.
_new_device_info = cast("Callable[..., DeviceInfo]", DeviceInfo)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Load version once at module import time (blocking I/O at module level is fine).
_MANIFEST: dict[str, Any] = json.loads(
    (Path(__file__).parent / "manifest.json").read_text(encoding="utf-8")
)
SERVICE_RESET_CHARGE_EFFICIENCY_CALIBRATION = "reset_charge_efficiency_calibration"
SERVICE_RESET_DISCHARGE_EFFICIENCY_CALIBRATION = (
    "reset_discharge_efficiency_calibration"
)
SERVICE_RESET_PV_CALIBRATION = "reset_pv_calibration"
SERVICE_ENTRY_ID = "entry_id"
SERVICE_RESET_SCHEMA = vol.Schema({vol.Optional(SERVICE_ENTRY_ID): cv.string})

# Keys stored in entry.options by number/select/switch entities that do NOT
# require a full reload of the integration when they change.  Everything else
# (sensor IDs, battery hardware specs, timing parameters) triggers a reload so
# the coordinators are re-initialised with the new structural configuration.
_NO_RELOAD_KEYS = frozenset(
    {
        CONF_DEGRADATION_COST_PER_CYCLE,
        CONF_MIN_PRICE_SPREAD,
        CONF_ZERO_GRID_DEADBAND_W,
        CONF_ZERO_GRID_OFFSET_W,
        CONF_MANUAL_POWER_SETPOINT_W,
        CONF_CONTROL_MODE,
    }
)


@dataclass
class BatteryControllerData:
    """Runtime data stored on the config entry."""

    weather_coordinator: WeatherDataCoordinator
    forecast_coordinator: ForecastCoordinator
    optimization_coordinator: OptimizationCoordinator
    config: dict[str, Any]
    device: DeviceInfo
    battery_devices: dict[str, DeviceInfo]  # keyed by subentry_id
    pv_devices: dict[str, DeviceInfo]  # keyed by subentry_id
    # entry.options exactly as they stood at setup. Used by _update_listener to
    # tell an options change from the derived keys `config` also carries.
    options: dict[str, Any] = field(default_factory=dict)
    # Subentries (type, title, data) exactly as they stood at setup. Adding,
    # removing or editing a battery or PV array changes the coordinators'
    # structure (sensors, per-battery dispatch, PV models), so it reloads.
    subentries: dict[str, tuple[str, str, dict[str, Any]]] = field(default_factory=dict)


# Battery subentry keys the optimization coordinator re-reads live at the start
# of every run (_refresh_battery_config), so editing them needs no reload.
# Capacity and power ratings are deliberately absent: they also size number
# entity ranges and name the battery device, which are fixed at setup.
_LIVE_BATTERY_KEYS = frozenset(
    {
        CONF_CHARGE_EFFICIENCY_CURVE,
        CONF_DISCHARGE_EFFICIENCY_CURVE,
        CONF_MIN_SOC_PERCENT,
        CONF_MAX_SOC_PERCENT,
        CONF_PV_DC_EFFICIENCY,
        CONF_HIGH_SOC_CHARGE_THRESHOLD_PCT,
        CONF_HIGH_SOC_MAX_CHARGE_KW,
        CONF_LOW_SOC_DISCHARGE_THRESHOLD_PCT,
        CONF_LOW_SOC_MAX_DISCHARGE_KW,
    }
)


def _subentry_snapshot(
    entry: ConfigEntry,
) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """Structural snapshot of an entry's subentries, for the reload decision.

    Live-refreshed battery keys are left out, so editing an SoC limit or an
    efficiency curve does not restart every coordinator (and lose the
    commitment lock, hysteresis and last-known SoC with it).
    """
    return {
        sid: (
            s.subentry_type,
            s.title,
            {
                k: v
                for k, v in s.data.items()
                if not (
                    s.subentry_type == BATTERY_SUBENTRY_TYPE and k in _LIVE_BATTERY_KEYS
                )
            },
        )
        for sid, s in entry.subentries.items()
    }


def _requested_entries(hass: HomeAssistant, call: ServiceCall) -> list[ConfigEntry]:
    """Return the entries an action applies to: the one named, or all of them.

    Raises:
        ServiceValidationError: The entry_id names no Battery Controller entry.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    requested_entry_id = call.data.get(SERVICE_ENTRY_ID)
    if requested_entry_id is None:
        return entries
    matched = [entry for entry in entries if entry.entry_id == requested_entry_id]
    if not matched:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_entry_id",
            translation_placeholders={"entry_id": requested_entry_id},
        )
    return matched


async def _async_handle_reset_efficiency_calibration(
    hass: HomeAssistant, call: ServiceCall, direction: str
) -> None:
    """Reset charge- or discharge-efficiency calibration for one or more entries."""
    for entry in _requested_entries(hass, call):
        runtime_data = getattr(entry, "runtime_data", None)
        if runtime_data is None:
            _LOGGER.warning(
                "Skipping %s efficiency reset for entry %s: runtime_data missing",
                direction,
                entry.entry_id,
            )
            continue
        coordinator = runtime_data.optimization_coordinator
        if direction == "charge":
            await coordinator.async_reset_charge_eff_calibration()
        else:
            await coordinator.async_reset_discharge_eff_calibration()


async def _async_handle_reset_pv_calibration(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Reset every per-array PV forecast correction for one or more entries."""
    for entry in _requested_entries(hass, call):
        runtime_data = getattr(entry, "runtime_data", None)
        if runtime_data is None:
            _LOGGER.warning(
                "Skipping PV calibration reset for entry %s: runtime_data missing",
                entry.entry_id,
            )
            continue
        await runtime_data.forecast_coordinator.async_reset_pv_calibration()


async def _async_handle_reset_charge_efficiency_calibration(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Reset charge-efficiency calibration for one or more entries."""
    await _async_handle_reset_efficiency_calibration(hass, call, "charge")


async def _async_handle_reset_discharge_efficiency_calibration(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Reset discharge-efficiency calibration for one or more entries."""
    await _async_handle_reset_efficiency_calibration(hass, call, "discharge")


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once.

    Each calibration that is persisted needs an escape hatch: without one a bad
    correction can only be cleared by editing .storage by hand.
    """
    if hass.services.has_service(DOMAIN, SERVICE_RESET_CHARGE_EFFICIENCY_CALIBRATION):
        return

    handlers: list[
        tuple[str, Callable[[HomeAssistant, ServiceCall], Coroutine[Any, Any, None]]]
    ] = [
        (
            SERVICE_RESET_CHARGE_EFFICIENCY_CALIBRATION,
            _async_handle_reset_charge_efficiency_calibration,
        ),
        (
            SERVICE_RESET_DISCHARGE_EFFICIENCY_CALIBRATION,
            _async_handle_reset_discharge_efficiency_calibration,
        ),
        (SERVICE_RESET_PV_CALIBRATION, _async_handle_reset_pv_calibration),
    ]
    for service, handler in handlers:
        hass.services.async_register(
            DOMAIN,
            service,
            partial(handler, hass),
            schema=SERVICE_RESET_SCHEMA,
        )


def _link_to_hub(
    info: dict[str, Any], hub: tuple[str, str], hub_device_id: str | None = None
) -> DeviceInfo:
    """Point a child device (battery, PV array) at the hub device it belongs to.

    Home Assistant 2026.9 replaced ``via_device`` (the hub's identifier tuple)
    with ``via_device_id`` (its device-registry id); the old key stops working
    in HA 2027.8. Where ``via_device_id`` exists and the hub is registered
    (``hub_device_id``) that is used; on older releases, which this
    integration still supports, the identifier tuple is written. Takes a plain
    dict because ``DeviceInfo`` is a dataclass from Home Assistant 2026.12 on.
    """
    if hub_device_id is not None and "via_device_id" in DeviceInfo.__annotations__:
        return _new_device_info(**info, via_device_id=hub_device_id)
    return _new_device_info(**info, via_device=hub)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry by forwarding to sensor & number platforms."""
    _LOGGER.info("Setting up entry %s", entry.entry_id)
    _async_register_services(hass)

    # Collect subentries by type
    pv_arrays = [
        {**s.data, "subentry_id": s.subentry_id}
        for s in entry.subentries.values()
        if s.subentry_type == PV_SUBENTRY_TYPE
    ]
    battery_subentries = [
        (s.subentry_id, dict(s.data))
        for s in entry.subentries.values()
        if s.subentry_type == BATTERY_SUBENTRY_TYPE
    ]

    # Derive DC-coupling summary from PV arrays
    pv_dc_coupled = any(bool(a.get("dc_coupled")) for a in pv_arrays)
    pv_dc_total_kwp = sum(
        float(a.get("peak_power_kwp", 0)) for a in pv_arrays if a.get("dc_coupled")
    )

    # Derive combined battery limits for number entity ranges
    combined_max_charge_kw = (
        sum(
            float(d.get(CONF_MAX_CHARGE_POWER_KW, DEFAULT_MAX_CHARGE_POWER_KW))
            for _, d in battery_subentries
        )
        or DEFAULT_MAX_CHARGE_POWER_KW
    )
    combined_max_discharge_kw = (
        sum(
            float(d.get(CONF_MAX_DISCHARGE_POWER_KW, DEFAULT_MAX_DISCHARGE_POWER_KW))
            for _, d in battery_subentries
        )
        or DEFAULT_MAX_DISCHARGE_POWER_KW
    )

    # Merge options and data for configuration; include entry_id for sensor lookups
    config = {
        **entry.data,
        **entry.options,
        "entry_id": entry.entry_id,
        "pv_arrays": pv_arrays,
        "battery_subentries": battery_subentries,
        CONF_PV_DC_COUPLED: pv_dc_coupled,
        CONF_PV_DC_PEAK_POWER_KWP: pv_dc_total_kwp,
        CONF_MAX_CHARGE_POWER_KW: combined_max_charge_kw,
        CONF_MAX_DISCHARGE_POWER_KW: combined_max_discharge_kw,
    }

    _LOGGER.debug("Initializing coordinators for entry %s", entry.entry_id)

    # 1. Weather data coordinator (API calls to open-meteo)
    # Use async_refresh() instead of async_config_entry_first_refresh() so a
    # transient open-meteo error does not block setup. The integration loads
    # with data=None; forecast/optimization coordinators fall back gracefully.
    weather_coordinator = WeatherDataCoordinator(hass)
    await weather_coordinator.async_refresh()

    # 2. Forecast coordinator (depends on weather coordinator)
    forecast_coordinator = ForecastCoordinator(hass, weather_coordinator, config)
    await forecast_coordinator.async_setup()
    await forecast_coordinator.async_refresh()

    # 3. Optimization coordinator (depends on forecast coordinator)
    optimization_coordinator = OptimizationCoordinator(
        hass, weather_coordinator, forecast_coordinator, config
    )
    await optimization_coordinator.async_setup()
    await optimization_coordinator.async_refresh()

    hub_info: dict[str, Any] = {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "Battery Controller",
        "manufacturer": "Custom",
        "model": "Battery Optimization Controller",
        "sw_version": _MANIFEST.get("version", "unknown"),
    }
    device = _new_device_info(**hub_info)
    # Register the hub first: children link to it by registry id where the
    # running Home Assistant supports that (see _link_to_hub).
    hub_device_id: str | None = None
    if "via_device_id" in DeviceInfo.__annotations__:
        hub_device_id = (
            dr.async_get(hass)
            .async_get_or_create(config_entry_id=entry.entry_id, **hub_info)
            .id
        )

    battery_devices: dict[str, DeviceInfo] = {}
    for subentry_id, subentry_data in battery_subentries:
        subentry = entry.subentries.get(subentry_id)
        title = (
            subentry.title
            if subentry is not None
            else subentry_data.get(CONF_NAME)
            or f"{subentry_data.get(CONF_CAPACITY_KWH, '?')} kWh"
        )
        capacity_kwh = subentry_data.get(CONF_CAPACITY_KWH, "?")
        battery_devices[subentry_id] = _link_to_hub(
            {
                "identifiers": {(DOMAIN, subentry_id)},
                "name": title,
                "manufacturer": "Custom",
                "model": f"{capacity_kwh} kWh Battery",
            },
            (DOMAIN, entry.entry_id),
            hub_device_id,
        )

    pv_devices: dict[str, DeviceInfo] = {}
    for s in entry.subentries.values():
        if s.subentry_type == PV_SUBENTRY_TYPE:
            kwp = s.data.get("peak_power_kwp", "?")
            pv_devices[s.subentry_id] = _link_to_hub(
                {
                    "identifiers": {(DOMAIN, s.subentry_id)},
                    "name": s.title,
                    "manufacturer": "Custom",
                    "model": f"{kwp} kWp PV Array",
                },
                (DOMAIN, entry.entry_id),
                hub_device_id,
            )

    entry.runtime_data = BatteryControllerData(
        weather_coordinator=weather_coordinator,
        forecast_coordinator=forecast_coordinator,
        optimization_coordinator=optimization_coordinator,
        config=config,
        options=dict(entry.options),
        subentries=_subentry_snapshot(entry),
        device=device,
        battery_devices=battery_devices,
        pv_devices=pv_devices,
    )

    _LOGGER.debug("Coordinators initialized successfully")

    entry.async_on_unload(entry.add_update_listener(_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _LOGGER.debug("Forwarded entry %s to platforms %s", entry.entry_id, PLATFORMS)
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update.

    Only reloads the integration when a structural config key changes.
    Runtime-tunable keys (SoC limits, degradation cost, manual setpoint, control
    mode) are re-read live by the coordinator and do not require a reload.
    """
    if entry.runtime_data is None:
        return

    # Options as they stood at setup. Compared against the live options over the
    # UNION of both key sets, so a structural key that was REMOVED counts too:
    # iterating the new options alone missed that case entirely, and clearing a
    # sensor selection left the coordinator running on the entity it was set up
    # with. The options are snapshotted in their own field rather than read off
    # `config`, which also carries entry.data and derived keys (pv_arrays,
    # battery_subentries, ...) that are absent from options by construction and
    # would every one of them read as a removal.
    old_options: dict[str, Any] = entry.runtime_data.options

    missing = object()
    needs_reload = any(
        old_options.get(key, missing) != entry.options.get(key, missing)
        for key in (set(old_options) | set(entry.options)) - _NO_RELOAD_KEYS
    )

    # Subentry changes reach this listener too (HA calls update listeners on
    # add/update/remove of a subentry) but leave the options untouched, so
    # without this check a new, edited or deleted battery or PV array only
    # took effect after a restart. Edits to live-refreshed battery keys are
    # excluded from the snapshot and take effect on the next run instead.
    needs_reload = needs_reload or (
        entry.runtime_data.subentries != _subentry_snapshot(entry)
    )

    if needs_reload:
        _LOGGER.debug("Structural config changed; reloading entry %s", entry.entry_id)
        await hass.config_entries.async_reload(entry.entry_id)
    else:
        _LOGGER.debug(
            "Runtime-only options changed; skipping reload for entry %s",
            entry.entry_id,
        )


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing stale subentry devices from the device registry."""
    for identifier in device_entry.identifiers:
        if identifier[0] != DOMAIN:
            continue
        device_id = identifier[1]
        if device_id == config_entry.entry_id:
            return False  # Main device — cannot remove while integration is active
        if device_id in config_entry.subentries:
            return False  # Subentry device still active
    return True  # Stale device, allow removal


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what a removed entry has learned; nothing can read it any more."""
    names = ["pv_cal", "storage_tax", "charge_eff", "discharge_eff"]
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type == BATTERY_SUBENTRY_TYPE:
            names += [f"{subentry_id}_charge_eff", f"{subentry_id}_discharge_eff"]
    for name in names:
        await storage.Store[dict[str, Any]](
            hass, 1, f"{DOMAIN}_{entry.entry_id}_{name}"
        ).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and its platforms."""
    _LOGGER.info("Unloading entry %s", entry.entry_id)

    # Platforms first: if they fail to unload the entry stays loaded, and its
    # entities must then still have running coordinators behind them.
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and entry.runtime_data is not None:
        for coord in (
            entry.runtime_data.forecast_coordinator,
            entry.runtime_data.optimization_coordinator,
            entry.runtime_data.weather_coordinator,
        ):
            try:
                await coord.async_shutdown()
            except Exception:
                _LOGGER.exception("Error shutting down coordinator %s", coord)

    if unload_ok:
        _LOGGER.debug("Successfully unloaded entry %s", entry.entry_id)
        remaining_entries = [
            cfg_entry
            for cfg_entry in hass.config_entries.async_entries(DOMAIN)
            if cfg_entry.entry_id != entry.entry_id
        ]
        if not remaining_entries:
            for service in (
                SERVICE_RESET_CHARGE_EFFICIENCY_CALIBRATION,
                SERVICE_RESET_DISCHARGE_EFFICIENCY_CALIBRATION,
                SERVICE_RESET_PV_CALIBRATION,
            ):
                if hass.services.has_service(DOMAIN, service):
                    hass.services.async_remove(DOMAIN, service)

    return unload_ok
