"""Sensor readings and the battery fleet of the optimization coordinator."""

from __future__ import annotations

import logging
import math
from datetime import timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .battery_model import BatteryConfig, BatteryState, aggregate_battery_configs
from .battery_power_sign import battery_power_sign
from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    BATTERY_MODE_THRESHOLD_W,
    CONF_BATTERY_POWER_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    NOWCAST_MAX_AGE_S,
    SOC_MAX_AGE_S,
    STALE_SENSOR_MIN_LIMIT_S,
    STALE_SENSOR_MULTIPLIER,
)
from .efficiency_curve import interpolate_efficiency
from .helpers import (
    get_sensor_value,
    usable_state,
)
from .optimization_state import OptimizationState

_LOGGER = logging.getLogger(__name__)


def _mode_from_power_kw(power_kw: float) -> str:
    """Classify a measured battery power as charging, discharging or idle."""
    power_w = power_kw * 1000
    if power_w > BATTERY_MODE_THRESHOLD_W:
        return ACTION_CHARGING
    if power_w < -BATTERY_MODE_THRESHOLD_W:
        return ACTION_DISCHARGING
    return ACTION_IDLE


class FleetReadings(OptimizationState):
    """What the sensors say, and which batteries can be controlled."""

    def _charge_efficiency_at(self, power_kw: float) -> float:
        """Charge efficiency for a specific AC power, from the curve.

        The DP values every action at its curve efficiency, so the thresholds
        that arbitrate between the DP plan and zero-grid must use the same
        number. The representative scalar (``charge_efficiency``) is a mean over
        5..95 % of nominal power and sits well below the curve at the powers a
        real decision is taken at, which biases those comparisons against the
        DP's own decision. It is only the fallback for a power of zero, where
        the curve's idle-loss point says nothing useful.
        """
        power_kw = abs(power_kw)
        if power_kw <= 0:
            return float(self.battery_config.charge_efficiency)
        return interpolate_efficiency(
            self.battery_config.charge_efficiency_curve_parsed, power_kw
        )

    def _discharge_efficiency_at(self, power_kw: float) -> float:
        """Discharge efficiency for a specific AC power, from the curve.

        Mirrors _charge_efficiency_at for the discharge direction.
        """
        power_kw = abs(power_kw)
        if power_kw <= 0:
            return float(self.battery_config.discharge_efficiency)
        return interpolate_efficiency(
            self.battery_config.discharge_efficiency_curve_parsed, power_kw
        )

    def _grid_stale_limit_s(self) -> float:
        """Age from which a grid reading no longer counts as current."""
        return float(
            max(
                STALE_SENSOR_MULTIPLIER
                * self.zero_grid_controller.config.response_time_s,
                STALE_SENSOR_MIN_LIMIT_S,
            )
        )

    @property
    def _blind_batteries(self) -> set[str]:
        """Batteries whose SoC has been unknown for too long to control them."""
        now = dt_util.utcnow()
        limit = timedelta(seconds=SOC_MAX_AGE_S)
        return {
            sid
            for sid, data in self._battery_subentries
            if data.get(CONF_BATTERY_SOC_SENSOR)
            and (sid not in self._soc_seen_at or now - self._soc_seen_at[sid] > limit)
        }

    @property
    def _soc_unknown(self) -> bool:
        """Whether no battery at all has a usable SoC."""
        configs = self._dispatcher.configs
        return bool(configs) and not self._dispatcher.active_configs

    def _find_stale_power_sensor(
        self, stale_limit_s: float
    ) -> tuple[str, float] | None:
        """Return the first available-but-stale realtime power sensor, or None.

        Only sensors that currently report a value are checked: an unavailable
        sensor is already excluded from the grid sum, but an available sensor
        that silently stopped reporting keeps feeding an outdated value into it.

        Uses last_reported rather than last_updated: a live push sensor (e.g.
        DSMR) keeps reporting even when the value is constant — such as a
        production sensor reading 0 W all night — and last_updated only
        advances when the value actually changes, which would flag every
        steady sensor as stale.
        """
        now = dt_util.utcnow()
        for sensor_id in (
            *self._power_consumption_sensors,
            *self._power_production_sensors,
        ):
            state = usable_state(self.hass, sensor_id)
            if state is None:
                continue
            reported = state.last_reported or state.last_updated
            age_s = (now - reported).total_seconds()
            if age_s > stale_limit_s:
                return sensor_id, age_s
        return None

    def _get_realtime_grid_w(self) -> float | None:
        """Read current grid power from DSMR power sensors.

        Calculates grid power as: sum(consumption) - sum(production).

        Note: DSMR sensors already include battery power in their readings:
        - consumption = household + battery_charging
        - production = PV - battery_discharging (or + depending on config)
        So the result already reflects the net grid flow including battery impact.
        We don't need to subtract battery_power separately.

        Returns:
            Grid power in W (positive = import), or None if no sensors are
            configured or any of them has no usable reading. A partial sum is
            not a grid reading: with the import meter gone, an export of 0 W
            looks like a balanced house.
        """
        if not (self._power_consumption_sensors or self._power_production_sensors):
            return None

        total_w = 0.0
        for sensor_ids, sign in (
            (self._power_consumption_sensors, 1.0),
            (self._power_production_sensors, -1.0),
        ):
            for sensor_id in sensor_ids:
                value = self._read_power_sensor_w(sensor_id)
                if value is None:
                    return None
                total_w += sign * value
        return total_w

    def _measured_net_load_kw(self) -> float | None:
        """Consumption minus PV of the house in kW, None if any part is unknown.

        Not with DC-coupled PV: whether the battery sensor includes it differs
        per inverter.
        """
        grid_w = self._get_realtime_grid_w()
        if grid_w is None or self.battery_config.pv_dc_coupled:
            return None
        grid_ids = {*self._power_consumption_sensors, *self._power_production_sensors}
        # One meter may rightly be silent (no export all night), not all of them.
        if all(self._is_silent(sensor_id) for sensor_id in grid_ids):
            return None
        # Batteries can share the sensor of one inverter: count it once.
        battery_signs: dict[str, int] = {}
        for _, data in self._battery_subentries:
            if not (sensor_id := data.get(CONF_BATTERY_POWER_SENSOR)):
                return None
            battery_signs[sensor_id] = battery_power_sign(data)
        battery_w = 0.0
        for sensor_id, sign in battery_signs.items():
            value_w = self._read_power_sensor_w(sensor_id)
            if value_w is None:
                return None
            battery_w += value_w * sign
        # Zero can last for hours, any other power varies: this one hangs.
        if any(
            self._is_silent(sensor_id)
            and abs(self._read_power_sensor_w(sensor_id) or 0.0)
            > BATTERY_MODE_THRESHOLD_W
            for sensor_id in {*grid_ids, *battery_signs}
        ):
            return None
        return (grid_w - battery_w) / 1000

    def _is_silent(self, sensor_id: str) -> bool:
        """Whether a power sensor has not reported for NOWCAST_MAX_AGE_S."""
        state = usable_state(self.hass, sensor_id)
        if state is None:
            return True
        reported = state.last_reported or state.last_updated
        return bool((dt_util.utcnow() - reported).total_seconds() > NOWCAST_MAX_AGE_S)

    def _read_power_sensor_w(self, sensor_id: str) -> float | None:
        """Read one power sensor and convert its value to W.

        Sensors without a unit attribute are assumed to report W. Sensors with
        an unrecognized power unit are skipped (with a one-time warning):
        silently assuming W would be off by orders of magnitude for e.g. MW.
        """
        state = usable_state(self.hass, sensor_id)
        if state is None:
            return None
        try:
            value = float(state.state)
        except (ValueError, TypeError):
            return None
        unit = state.attributes.get("unit_of_measurement", "W")
        if unit in ("W", ""):
            return value
        if unit == "kW":
            return value * 1000
        self._warn_unit_once(
            sensor_id, unit, "no grid reading, and no zero-grid control, without it"
        )
        return None

    def _read_battery_state(
        self,
        subentry_data: dict[str, Any],
        battery_config: BatteryConfig,
        fallback_soc_percent: float = 50.0,
        subentry_id: str = "",
    ) -> BatteryState:
        """Read state for one battery subentry."""
        soc_sensor = subentry_data.get(CONF_BATTERY_SOC_SENSOR)
        power_sensor = subentry_data.get(CONF_BATTERY_POWER_SENSOR)

        # NaN marks a missing reading, which includes text such as "error".
        soc_value = get_sensor_value(self.hass, soc_sensor, math.nan)
        power_value = get_sensor_value(self.hass, power_sensor, 0.0)

        if soc_sensor:
            state = usable_state(self.hass, soc_sensor)
            if state is not None and math.isfinite(soc_value):
                self._soc_seen_at[subentry_id] = dt_util.utcnow()
                unit = state.attributes.get("unit_of_measurement", "")
                if unit in ("kWh", "Wh"):
                    soc_kwh = soc_value / 1000 if unit == "Wh" else soc_value
                    soc_percent = (
                        (soc_kwh / battery_config.capacity_kwh) * 100
                        if battery_config.capacity_kwh > 0
                        else 0.0
                    )
                else:
                    if unit not in ("%", ""):
                        self._warn_unit_once(
                            soc_sensor, unit, "treating value as percent"
                        )
                    soc_percent = soc_value
                    soc_kwh = (soc_percent / 100) * battery_config.capacity_kwh
            else:
                soc_percent = fallback_soc_percent
                soc_kwh = (soc_percent / 100) * battery_config.capacity_kwh
        else:
            soc_percent = fallback_soc_percent
            soc_kwh = (soc_percent / 100) * battery_config.capacity_kwh

        # Without a power sensor there is nothing to convert. With one, a
        # missing unit is read as W (the common default for power sensors).
        power_kw = power_value
        if power_sensor:
            state = self.hass.states.get(power_sensor)
            if state:
                unit = state.attributes.get("unit_of_measurement", "W")
                if unit == "W":
                    power_kw = power_value / 1000  # Convert W → kW
                elif unit == "kW":
                    power_kw = power_value  # Already kW
                else:
                    self._warn_unit_once(power_sensor, unit, "treating value as kW")
            # + 0.0 turns the -0.0 of an inverted zero into a plain zero.
            power_kw = power_kw * battery_power_sign(subentry_data) + 0.0

        # Use the previous run's setpoint for mode classification instead of
        # the power sensor value: the sensor may briefly read 0 between samples,
        # which would show "idle" while the battery is actively charging/discharging.
        setpoint_kw = self._last_battery_setpoints.get(subentry_id, 0.0)
        return BatteryState(
            soc_kwh=soc_kwh,
            soc_percent=soc_percent,
            power_kw=power_kw,
            mode=_mode_from_power_kw(setpoint_kw),
        )

    def _check_power_signs(self) -> None:
        """Compare each battery's power with the setpoint it is executing.

        Call this after reading the battery state and before publishing a new
        setpoint, so that the reading belongs to the published one.
        """
        setpoints = (self.data or {}).get("battery_setpoints") or {}
        now = dt_util.utcnow()
        for sid, data in self._battery_subentries:
            battery = self._per_battery_states.get(sid)
            reading = usable_state(self.hass, data.get(CONF_BATTERY_POWER_SENSOR))
            if battery is not None and sid in setpoints and reading is not None:
                self._power_sign_monitor.check(
                    sid,
                    data,
                    setpoints[sid],
                    battery.power_kw,
                    reading.last_reported or reading.last_updated,
                    now,
                )

    def get_current_battery_state(self) -> BatteryState:
        """Get combined battery state from all battery subentries.

        Also caches per-battery states in self._per_battery_states for setpoint
        splitting, and takes batteries without a usable SoC out of the fleet.
        """
        if not self._individual_battery_configs:
            # No battery subentries — return safe default
            return BatteryState(
                soc_kwh=0.0, soc_percent=50.0, power_kw=0.0, mode="idle"
            )

        per_battery: dict[str, BatteryState] = {}
        total_soc_kwh = 0.0
        total_power_kw = 0.0
        total_capacity_kwh = 0.0

        for (sid, battery_config), (_, subentry_data) in zip(
            self._individual_battery_configs, self._battery_subentries
        ):
            # Use cached state as fallback SoC
            cached = self._per_battery_states.get(sid)
            fallback = cached.soc_percent if cached else 50.0

            state = self._read_battery_state(
                subentry_data, battery_config, fallback, sid
            )
            per_battery[sid] = state
            total_power_kw += state.power_kw

        self._per_battery_states = per_battery
        self._exclude_batteries(self._blind_batteries)
        for sid, battery_config in (
            self._dispatcher.active_configs or self._individual_battery_configs
        ):
            total_soc_kwh += per_battery[sid].soc_kwh
            total_capacity_kwh += battery_config.capacity_kwh

        combined_soc_percent = (
            (total_soc_kwh / total_capacity_kwh) * 100.0
            if total_capacity_kwh > 0
            else 50.0
        )
        # Use the combined setpoint for fleet-level mode (avoids sensor sampling gaps).
        total_setpoint_kw = (
            sum(self._last_battery_setpoints.values())
            if self._last_battery_setpoints
            else 0.0
        )
        return BatteryState(
            soc_kwh=total_soc_kwh,
            soc_percent=combined_soc_percent,
            power_kw=total_power_kw,
            mode=_mode_from_power_kw(total_setpoint_kw),
        )

    def _exclude_batteries(self, blind: set[str]) -> None:
        """Plan and dispatch without the batteries in ``blind``."""
        if blind == self._dispatcher.excluded:
            return
        if blind:
            _LOGGER.warning(
                "Not controlling batteries without a usable SoC: %s",
                ", ".join(sorted(blind)),
            )
        else:
            _LOGGER.info("All batteries report a SoC again")
        self._dispatcher.excluded = blind
        self._rebuild_fleet_config()
        if self.data is None:
            return
        # The current plan was made for another fleet.
        if self._optimization_running:
            self._pending_optimization = True
        else:
            self._optimization_trigger_source = "battery_availability"
            self.hass.async_create_task(self.async_request_refresh())

    def _split_setpoint(self, total_kw: float, mode: str = "") -> dict[str, float]:
        """Split the combined setpoint across batteries (see BatteryDispatcher)."""
        return self._dispatcher.split_setpoint(total_kw, mode)

    def _refresh_battery_config(self) -> None:
        """Re-read BatteryConfigs from live battery subentry data.

        Called at the start of each optimization run so that SoC limit changes
        made in the subentry config flow take effect without a full reload.
        """
        entry_id = self.config.get("entry_id", "")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return

        # Keep the subentry data list and the config list in lockstep: several
        # loops zip the two, so dropping a removed battery from one but not the
        # other paired one pack's config with another pack's sensors. The
        # sensor ids are refreshed together with the specs for the same reason.
        live = [
            (sid, dict(entry.subentries[sid].data))
            for sid, _ in self._battery_subentries
            if sid in entry.subentries
        ]
        self._battery_subentries = live
        self._individual_battery_configs = [
            (sid, BatteryConfig.from_subentry(data)) for sid, data in live
        ]
        self._rebuild_fleet_config()

    def _rebuild_fleet_config(self) -> None:
        """Aggregate the controllable batteries into the fleet configuration."""
        self.battery_config = aggregate_battery_configs(
            [
                cfg
                for _, cfg in self._dispatcher.active_configs
                or self._individual_battery_configs
            ]
        )
        self._apply_entry_level_config()
        # The zero-grid controller clamps every real-time setpoint with these
        # limits. It holds its own reference, so rebinding self.battery_config
        # above would otherwise leave it clamping on the configuration captured
        # at integration setup — SoC limits and power ratings changed in a
        # battery subentry would reach the DP but not the ~5 s control loop.
        self.zero_grid_controller.battery_config = self.battery_config
