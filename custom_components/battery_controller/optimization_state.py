"""State and options of the optimization coordinator.

The coordinator is built in layers, each in its own module and each using only
the ones below it: state, fleet, calibration, modes, fail-safe, and on top
``coordinator_optimization``, which schedules the runs and publishes the result.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .battery_dispatch import BatteryDispatcher
from .battery_model import BatteryConfig, BatteryState, aggregate_battery_configs
from .battery_power_sign import PowerSignMonitor
from .const import (
    ACTION_CHARGING,
    ACTION_IDLE,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CONTROL_MODE,
    CONF_FEED_IN_PRICE_SENSOR,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MANUAL_POWER_SETPOINT_W,
    CONF_MAX_GRID_POWER_KW,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_PRICE_SENSOR,
    CONF_PV_DC_COUPLED,
    CONF_PV_DC_PEAK_POWER_KWP,
    CONF_ZERO_GRID_DEADBAND_W,
    CONF_ZERO_GRID_ENABLED,
    CONF_ZERO_GRID_OFFSET_W,
    DEFAULT_CONTROL_MODE,
    DEFAULT_FIXED_FEED_IN_PRICE,
    DEFAULT_MANUAL_POWER_SETPOINT_W,
    DEFAULT_MAX_GRID_POWER_KW,
    DEFAULT_ZERO_GRID_DEADBAND_W,
    DEFAULT_ZERO_GRID_ENABLED,
    DEFAULT_ZERO_GRID_OFFSET_W,
)
from .coordinator_forecast import ForecastCoordinator
from .coordinator_weather import WeatherDataCoordinator
from .forecast_models import PriceForecastModel
from .net_load_nowcast import NetLoadNowcast
from .optimizer import OptimizationResult
from .zero_grid_controller import create_zero_grid_controller

_LOGGER = logging.getLogger(__name__)


class OptimizationState(DataUpdateCoordinator):
    """State shared by all layers of the optimization coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        weather_coordinator: WeatherDataCoordinator,
        forecast_coordinator: ForecastCoordinator,
        config: dict[str, Any],
    ):
        """Initialize the optimization coordinator."""
        # Use a 60-minute fallback interval for the DataUpdateCoordinator's own
        # retry/backoff mechanism.  The primary scheduling is now event-driven:
        # price-period boundary (via _handle_price_change) + one mid-period
        # correction run.  The DC interval only fires when those triggers miss.
        super().__init__(
            hass,
            _LOGGER,
            name="Battery Controller Optimization",
            update_interval=timedelta(minutes=60),
        )

        self.weather_coordinator = weather_coordinator
        self.forecast_coordinator = forecast_coordinator
        self.config = config

        # Battery subentries: list of (subentry_id, subentry_data_dict)
        self._battery_subentries: list[tuple[str, dict[str, Any]]] = config.get(
            "battery_subentries", []
        )

        # Build per-battery configs and aggregate for optimizer. The dispatcher
        # owns the per-battery configs and states; the coordinator reaches them
        # through the properties below.
        self._dispatcher = BatteryDispatcher(
            [
                (sid, BatteryConfig.from_subentry(d))
                for sid, d in self._battery_subentries
            ]
        )
        self.battery_config = aggregate_battery_configs(
            [cfg for _, cfg in self._individual_battery_configs]
        )
        self._apply_entry_level_config()

        # Zero-grid controller
        self.zero_grid_controller = create_zero_grid_controller(
            config, self.battery_config
        )

        # Control mode (restore from config or use default)
        self._control_mode: str = str(
            config.get(CONF_CONTROL_MODE, DEFAULT_CONTROL_MODE)
        )

        # Price sensor tracking
        self._price_sensor = config.get(CONF_PRICE_SENSOR)
        self._unsub_price: Any | None = None
        self._last_price: float | None = None
        # Since when there is neither a price nor a price model to plan with.
        self._price_missing_since: datetime | None = None

        # Feed-in price sensor tracking (separate entity from the buy price
        # sensor, so it needs its own period-boundary tracking to keep
        # current_feed_in_price — and PVCurtailmentSensor — in sync).
        self._feed_in_price_sensor = config.get(CONF_FEED_IN_PRICE_SENSOR)
        self._unsub_feed_in_price: Any | None = None
        self._last_feed_in_period_start: datetime | None = None

        # Real-time sensors for zero_grid control (grid power only; battery sensors in subentries)
        self._power_consumption_sensors = config.get(CONF_POWER_CONSUMPTION_SENSORS, [])
        self._power_production_sensors = config.get(CONF_POWER_PRODUCTION_SENSORS, [])
        self._unsub_realtime: Any | None = None
        # Sensors already warned about for unexpected units (avoid log spam)
        self._warned_sensor_units: set[str] = set()

        # SoC sensors of all batteries (used for availability tracking)
        self._battery_soc_sensors: list[str] = [
            data[CONF_BATTERY_SOC_SENSOR]
            for _, data in self._battery_subentries
            if data.get(CONF_BATTERY_SOC_SENSOR)
        ]

        self._net_load_nowcast = NetLoadNowcast()
        self._unsub_nowcast: Any | None = None
        self._power_sign_monitor = PowerSignMonitor(
            hass, str(config.get("entry_id", "unknown"))
        )

        # Fail-safe state, see _stand_down_reason_for.
        # End of the step now being executed; None until the first run.
        self._plan_valid_until: datetime | None = None
        self._watchdog_refresh_at: datetime | None = None
        # When each battery's SoC sensor last had a reading.
        self._soc_seen_at: dict[str, datetime] = {}
        self._grid_missing_since: datetime | None = None
        self._stand_down_reason: str | None = None
        self._unsub_watchdog: Any | None = None

        # Last optimization result and effective mode (persists between real-time updates)
        self._last_result: OptimizationResult | None = None
        self._effective_mode: str = ACTION_IDLE
        self._effective_power: float = 0.0
        # Schedule power currently sent to the controller after all mode resolution
        # and commitment filtering. This is not necessarily the raw optimizer output.
        self._controller_schedule_w: float = 0.0

        # Commitment filter: prevent switching active charge/discharge to idle unless
        # the price has moved enough to make the change economically justified.
        self._committed_action: str = ACTION_IDLE
        self._committed_price: float = 0.0
        self._committed_power: float = 0.0
        self._committed_step_start: datetime | None = None

        # Failure tracking and cascade listeners
        self._last_failure_reason: str | None = None
        self._last_success_time: datetime | None = None
        self._unsub_soc: Any | None = None
        self._unsub_forecast: Any | None = None
        self._unsub_mid_period_timer: Any | None = None
        self._unsub_price_model_refresh: Any | None = None
        # Last seen price period start; used to detect period boundary transitions.
        self._last_period_start: datetime | None = None

        # Historical price forecast model (fallback when day-ahead not yet published)
        self._price_model = PriceForecastModel(
            hass=hass,
            price_sensor_id=config.get(CONF_PRICE_SENSOR, ""),
            entry_id=config.get("entry_id"),
            history_days=28,
        )
        # Separate historical model for feed-in price (learns its own pattern)
        self._feed_in_price_model = PriceForecastModel(
            hass=hass,
            price_sensor_id=config.get(CONF_FEED_IN_PRICE_SENSOR, ""),
            entry_id=config.get("entry_id"),
            history_days=28,
        )

        # Enabled flag: when False _async_update_data returns cached data immediately
        # without re-running the optimizer. The scheduler keeps running so it
        # is trivial to re-enable without manual intervention.
        self._optimization_enabled: bool = True

        # PV curtailment flag: when True the optimizer receives zeroed PV forecasts
        # and zero_grid mode follows the DP schedule instead of the live grid sensor.
        # Intended for use when the solar inverter curtails production at negative prices.
        self._pv_curtailed: bool = False

        # Guard against concurrent optimizer runs (e.g. price change + timer overlap).
        self._optimization_running: bool = False

        # When a trigger arrives while an optimization is already running, queue one
        # re-run rather than dropping the request entirely (P3.2).
        self._pending_optimization: bool = False

        # Human-readable label for what triggered the current/pending optimization
        # run. Set before each async_request_refresh() call; recorded in the run log.
        self._optimization_trigger_source: str = "unknown"

        # Last hybrid mode decision for hysteresis (P3.1).
        # Tracks whether we were in "discharging" (schedule) or "zero_grid" state
        # so small oscillations around the shadow-price threshold are damped.
        self._last_hybrid_decision: str = "zero_grid"

        # Hysteresis state for the hybrid idle branch: tracks whether we were in
        # "idle" or "zero_grid" so grid power hovering near 0 W doesn't flip the
        # mode every realtime-update tick.
        self._last_hybrid_idle_decision: str = ACTION_IDLE

        # Hysteresis state for the realtime idle→zero_grid upgrade in
        # _resolve_controller_mode. The 15-min run damps its own idle/zero_grid
        # decision (see _last_hybrid_idle_decision), but the realtime loop
        # re-derives the controller mode from the live grid reading on every
        # tick, so it needs its own band and memory or a surplus appearing
        # mid-period flips idle/zero_grid until the next run.
        self._last_idle_upgrade_decision: str = ACTION_IDLE

        # Hysteresis state for the hybrid charging branch: tracks whether we were
        # following the DP schedule ("charging") or capturing PV surplus only
        # ("zero_grid") so surplus hovering near the coverage threshold doesn't
        # flip the mode every realtime-update tick.
        self._last_hybrid_charge_decision: str = ACTION_CHARGING

        # Hysteresis state for the surplus-capture decision: tracks whether the
        # last decision was to store PV surplus ("zero_grid") or export it
        # ("idle") so a shadow price hovering near the feed-in price doesn't
        # flip the mode every optimization run.
        self._last_surplus_capture_decision: str = "zero_grid"

        # Hysteresis state for the grid-charge economics test: tracks whether
        # buying the planned charge from the grid was last found worthwhile
        # ("charging") or not ("zero_grid"), so a shadow price hovering near the
        # buy price doesn't flip the mode every tick.
        self._last_grid_charge_decision: str = ACTION_CHARGING

        # Previous tick's summed grid reading, for the liveness check in
        # _handle_realtime_update. None until the first reading.
        self._last_grid_reading_w: float | None = None

        # Whether the current stale-sensor episode has already spent its one
        # allowed correction away from zero. Reset as soon as a sensor reports
        # again. See the stale-sensor handling in _handle_realtime_update.
        self._stale_escape_used: bool = False

        # When the real-time loop last corrected the zero_grid setpoint. See
        # _realtime_loop_corrects.
        self._zero_grid_corrected_at: datetime | None = None

        # Whether the hybrid charge arbitration refused grid import for the
        # planned charge (the DP planned a charge whose price the shadow price
        # does not justify — a planned PV charge the sun did not deliver). Set
        # both when the charge is dropped altogether and when it is only capped
        # at the available surplus. Lets the commitment filter release an active
        # charge instead of suppressing the veto until the end of the price
        # period, and keeps the raw plan as the setpoint the realtime loop
        # returns to once the surplus recovers.
        self._grid_charge_vetoed: bool = False

        # Charge setpoint the last run would apply when following the schedule,
        # in W. The realtime loop re-runs the charge arbitration on live sensor
        # values and needs the run's committed power to return to, not the raw
        # plan (which ignores the commitment filter).
        self._scheduled_charge_w: float = 0.0

        # Inputs of the last run's charge arbitration, so the realtime loop can
        # repeat it between runs without re-running the DP.
        self._last_feed_in_price: float = 0.0
        self._last_grid_price: float = 0.0
        self._last_degradation_cost_per_kwh: float = 0.0

        # Whether the last optimizer run found PV-surplus capture uneconomical
        # (exporting at the current feed-in price is worth more than storing).
        # Gates the realtime idle→zero_grid upgrade in _resolve_controller_mode
        # so a surplus appearing between optimizer runs isn't captured anyway.
        self._surplus_capture_blocked: bool = False

        # Whether a hybrid zero_grid step may only store PV surplus, because the
        # plan holds the battery or a trade with the grid was refused. Such a
        # step regulates to 0 W: the offset would buy or sell regardless.
        self._zero_grid_capture_only: bool = False
        # The outcome for the current tick, set by _resolve_controller_mode.
        self._zero_grid_offset_applies: bool = False

        # Diagnostic history ring buffers (not persisted across restarts).
        # optimizer_run_log: one entry per 15-min optimizer run (24 h @ 15 min = 96).
        # setpoint_log: one entry every time the real-time setpoint changes.
        self._optimizer_run_log: deque[dict[str, Any]] = deque(maxlen=96)
        self._setpoint_log: deque[dict[str, Any]] = deque(maxlen=576)

        # The setpoint each battery was given for the step being scored. The
        # dispatcher concentrates on one pack at a time, so this is what says
        # whose plan the measured throughput belongs to.
        self._last_battery_setpoints: dict[str, float] = {}

    @property
    def last_failure_reason(self) -> str | None:
        """Return the reason for the last failed update, or None if last update succeeded."""
        return self._last_failure_reason

    @property
    def last_success_time(self) -> datetime | None:
        """Return the UTC timestamp of the last successful optimization, or None."""
        return self._last_success_time

    @property
    def _individual_battery_configs(self) -> list[tuple[str, BatteryConfig]]:
        """Per-battery configs, owned by the dispatcher."""
        return self._dispatcher.configs

    @_individual_battery_configs.setter
    def _individual_battery_configs(
        self, value: list[tuple[str, BatteryConfig]]
    ) -> None:
        self._dispatcher.configs = value

    @property
    def _per_battery_states(self) -> dict[str, BatteryState]:
        """Per-battery state cache, owned by the dispatcher."""
        return self._dispatcher.states

    @_per_battery_states.setter
    def _per_battery_states(self, value: dict[str, BatteryState]) -> None:
        self._dispatcher.states = value

    def _live_option(self, key: str, default: float) -> float:
        """Read a runtime-tunable option from the live config entry.

        Number entities write straight into entry.options, so reading them from
        the live entry (rather than the snapshot taken at setup) is what lets
        them take effect without an integration reload. Falls back to the setup
        snapshot, then to the default.
        """
        entry = self.hass.config_entries.async_get_entry(
            self.config.get("entry_id", "")
        )
        options = entry.options if entry is not None else {}
        return float(options.get(key, self.config.get(key, default)))

    def _get_manual_setpoint_w(self) -> float:
        """Read the live manual power setpoint from entry options.

        The number entity uses the sensor convention (positive = discharge,
        negative = charge). We negate here to match the internal controller
        convention (positive = charge, negative = discharge).
        """
        # Negate: user enters positive=discharge, controller expects positive=charge
        return -self._live_option(
            CONF_MANUAL_POWER_SETPOINT_W, DEFAULT_MANUAL_POWER_SETPOINT_W
        )

    def _fixed_feed_in_price(self) -> float:
        """Configured fallback feed-in price, in EUR/kWh."""
        return float(
            self.config.get(CONF_FIXED_FEED_IN_PRICE, DEFAULT_FIXED_FEED_IN_PRICE)
        )

    def _current_feed_in_price(self, feed_in_forecast: list[float] | None) -> float:
        """Feed-in price for the step being executed.

        Never None: an empty forecast falls back to the configured fixed price,
        because a missing feed-in price makes the optimizer treat exports at the
        grid buy price and PV arbitrage stops looking profitable.
        """
        if feed_in_forecast:
            return feed_in_forecast[0]
        return self._fixed_feed_in_price()

    def _hybrid_deadband_w(self) -> float:
        """Return the hysteresis band for the hybrid mode transitions, in W.

        Reuses the user-tunable zero-grid deadband: the idle/zero_grid and
        charging/zero_grid transitions address the same real-time sensor-noise
        problem the deadband already exists to solve. Read from the live entry
        options so the number entity takes effect without a reload.
        """
        return self._live_option(
            CONF_ZERO_GRID_DEADBAND_W, DEFAULT_ZERO_GRID_DEADBAND_W
        )

    def _zero_grid_offset_w(self) -> float:
        """Return the grid power zero-grid regulates to, in W (positive = import)."""
        return self._live_option(CONF_ZERO_GRID_OFFSET_W, DEFAULT_ZERO_GRID_OFFSET_W)

    @property
    def _realtime_control_enabled(self) -> bool:
        """Whether this integration runs the real-time zero-grid loop itself.

        Needs grid power sensors to measure against, and the user can switch it
        off (CONF_ZERO_GRID_ENABLED) to leave zero-grid to the battery's own
        controller — the same behaviour as having no power sensors: no ~5 s
        loop, and a zero_grid step publishes a 0 W setpoint.
        """
        if not bool(self.config.get(CONF_ZERO_GRID_ENABLED, DEFAULT_ZERO_GRID_ENABLED)):
            return False
        return bool(self._power_consumption_sensors or self._power_production_sensors)

    def _warn_unit_once(self, sensor_id: str, unit: str, action: str) -> None:
        """Warn about an unexpected sensor unit, once per sensor."""
        if sensor_id in self._warned_sensor_units:
            return
        self._warned_sensor_units.add(sensor_id)
        _LOGGER.warning(
            "Sensor '%s' has unexpected unit '%s'; %s", sensor_id, unit, action
        )

    def _apply_entry_level_config(self) -> None:
        """Overlay entry-level settings onto the aggregated battery config.

        Two groups of settings live on the config entry rather than on a
        battery subentry, so ``BatteryConfig.from_subentry`` (the only factory
        the coordinator uses) can never populate them:

        - **DC coupling** is configured on the PV-array subentries. Without
          this overlay the optimizer always sees ``pv_dc_coupled=False`` and
          never models passive DC MPPT charging.
        - **The grid capacity cap** is a property of the house connection, not
          of any single battery. ``aggregate_battery_configs`` treats an
          unset per-battery cap as "unlimited", so without this overlay the
          configured cap silently never reaches ``calculate_step_cost`` and the
          optimizer plans (and the baseline credits) grid flows beyond the
          physical connection.
        """
        self.battery_config.max_grid_power_kw = float(
            self.config.get(CONF_MAX_GRID_POWER_KW, DEFAULT_MAX_GRID_POWER_KW)
        )
        if not self.config.get(CONF_PV_DC_COUPLED):
            return
        self.battery_config.pv_dc_coupled = True
        self.battery_config.pv_dc_peak_power_kwp = float(
            self.config.get(CONF_PV_DC_PEAK_POWER_KWP, 0.0)
        )
