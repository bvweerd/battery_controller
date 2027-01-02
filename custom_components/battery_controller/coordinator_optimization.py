"""Optimization coordinator for the Battery Controller integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    BATTERY_POWER_CHANGE_THRESHOLD_KW,
    CONF_DEGRADATION_COST_PER_CYCLE,
    CONF_FEED_IN_PRICE_SENSOR,
    CONF_MIN_PRICE_SPREAD,
    DC_TO_AC_INVERTER_EFFICIENCY,
    DEFAULT_DEGRADATION_COST_PER_CYCLE,
    DEFAULT_MIN_PRICE_SPREAD,
    DOMAIN,
    GRID_READING_ALIVE_W,
    MODE_FOLLOW_SCHEDULE,
    MODE_HYBRID,
    MODE_HYBRID_PLUS,
    MODE_MANUAL,
    MODE_ZERO_GRID,
    NOWCAST_SAMPLE_INTERVAL_S,
    PRICE_CHANGE_REOPTIMIZE_ABS_EUR,
    PRICE_CHANGE_REOPTIMIZE_THRESHOLD,
    PRICE_SENSOR_GRACE_S,
    SETPOINT_STABLE_THRESHOLD_KW,
    WATCHDOG_INTERVAL_S,
)
from .efficiency_calibration import (
    curve_override,
)
from .forecast_models import PriceForecastModel
from .helpers import (
    compute_step_durations_hours,
    extract_price_forecast_with_timestamps,
    hold_missing_periods,
    resample_to_steps,
    started_prices_today,
    state_has_value,
    synthesize_timestamps,
    usable_state,
)
from .net_load_nowcast import forecast_net_load_kw
from .optimization_fail_safe import (
    STAND_DOWN_NO_SOC,
    STAND_DOWN_PLAN_EXPIRED,
    STAND_DOWN_UNTIL_NEXT_RUN,
    FailSafeControl,
)
from .optimizer import (
    effective_prices,
    follow_net_load,
    optimize_battery_schedule,
    planned_net_grid_kw,
)
from .storage_tax import PlanInputs, optimize_with_storage_credit
from .storage_tax_tracker import GridShareTracker

_LOGGER = logging.getLogger(__name__)


class OptimizationCoordinator(FailSafeControl):
    """Coordinator for battery optimization."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the coordinator."""
        super().__init__(*args, **kwargs)
        self.grid_share_tracker = GridShareTracker(self)

    @property
    def control_mode(self) -> str:
        """Get current control mode."""
        return self._control_mode

    @control_mode.setter
    def control_mode(self, mode: str) -> None:
        """Set control mode and reset commitment state to prevent stale locks."""
        if mode == self._control_mode:
            # Re-selecting the active mode (e.g. an automation periodically
            # calling select.select_option) must not reset the commitment
            # filter or force the real-time loop through an idle setpoint —
            # nothing changed, so there is no stale state to clear.
            return
        self._control_mode = mode
        self._committed_action = ACTION_IDLE
        self._committed_price = 0.0
        self._committed_power = 0.0
        self._committed_step_start = None
        self._last_surplus_capture_decision = "zero_grid"
        self._surplus_capture_blocked = False
        # The hybrid hysteresis memories describe decisions taken under the
        # previous mode. Reset them to exactly the state a fresh start has
        # (the values __init__ sets), so a mode switch behaves like starting
        # in that mode rather than inheriting whichever side of each band the
        # previous mode happened to leave it on.
        self._last_hybrid_decision = "zero_grid"
        self._last_hybrid_idle_decision = ACTION_IDLE
        self._last_idle_upgrade_decision = ACTION_IDLE
        self._last_hybrid_charge_decision = ACTION_CHARGING
        self._last_grid_charge_decision = ACTION_CHARGING
        self._grid_charge_vetoed = False
        # Reset cached setpoint so the real-time loop uses idle immediately
        # instead of applying stale setpoints from the previous mode while the
        # re-optimization triggered by the mode change is still running.
        self._effective_mode = ACTION_IDLE
        self._controller_schedule_w = 0.0
        self._optimization_trigger_source = "mode_change"

    @property
    def optimization_enabled(self) -> bool:
        """Return whether the optimizer is enabled."""
        return self._optimization_enabled

    @optimization_enabled.setter
    def optimization_enabled(self, value: bool) -> None:
        """Enable or disable the optimizer."""
        self._optimization_enabled = value

    @property
    def pv_curtailed(self) -> bool:
        """Return whether PV curtailment mode is active."""
        return self._pv_curtailed

    @pv_curtailed.setter
    def pv_curtailed(self, value: bool) -> None:
        """Enable or disable PV curtailment mode.

        Propagated to the forecast coordinator: while production is
        deliberately suppressed, the shortfall against the PV forecast is not a
        forecast error and must not be learned as a per-array correction.
        """
        self._pv_curtailed = value
        self.forecast_coordinator.pv_curtailed = value

    async def _handle_price_model_refresh(self, now: datetime) -> None:
        """Refresh historical price model from HA recorder (daily timer)."""
        _LOGGER.debug("Daily price model refresh triggered at %s", now)
        await asyncio.gather(
            self._price_model.async_update_pattern(),
            self._feed_in_price_model.async_update_pattern(),
        )

    async def async_setup(self) -> None:
        """Set up event tracking for price changes and real-time control."""
        await asyncio.gather(
            self._price_model.async_update_pattern(),
            self._feed_in_price_model.async_update_pattern(),
            self._async_load_charge_eff_calibration(),
            self._async_load_discharge_eff_calibration(),
        )

        await self.grid_share_tracker.async_start()

        # Re-learn price pattern every 24 h so new data is picked up automatically,
        # and so the model becomes available shortly after a fresh install.
        self._unsub_price_model_refresh = async_track_time_interval(
            self.hass,
            self._handle_price_model_refresh,
            timedelta(hours=24),
        )

        if self._price_sensor:
            self._unsub_price = async_track_state_change_event(
                self.hass,
                [self._price_sensor],
                self._handle_price_change,
            )
            _LOGGER.debug("Tracking price sensor: %s", self._price_sensor)

        if (
            self._feed_in_price_sensor
            and self._feed_in_price_sensor != self._price_sensor
        ):
            self._unsub_feed_in_price = async_track_state_change_event(
                self.hass,
                [self._feed_in_price_sensor],
                self._handle_feed_in_price_change,
            )
            _LOGGER.debug(
                "Tracking feed-in price sensor: %s", self._feed_in_price_sensor
            )

        if self._battery_soc_sensors:
            self._unsub_soc = async_track_state_change_event(
                self.hass,
                self._battery_soc_sensors,
                self._handle_soc_available,
            )
            _LOGGER.debug("Tracking SoC sensors: %s", self._battery_soc_sensors)

        self._unsub_watchdog = async_track_time_interval(
            self.hass,
            self._handle_watchdog,
            timedelta(seconds=WATCHDOG_INTERVAL_S),
        )

        if self._power_consumption_sensors or self._power_production_sensors:
            self._unsub_nowcast = async_track_time_interval(
                self.hass,
                self._sample_net_load,
                timedelta(seconds=NOWCAST_SAMPLE_INTERVAL_S),
            )

        @callback
        def _on_forecast_update() -> None:
            """Trigger optimization when forecast data first becomes available."""
            if self.forecast_coordinator.data is not None and self.data is None:
                self._optimization_trigger_source = "forecast_available"
                self.hass.async_create_task(self.async_request_refresh())

        self._unsub_forecast = self.forecast_coordinator.async_add_listener(
            _on_forecast_update
        )

        # Set up real-time zero_grid control via a periodic timer.
        # A timer avoids the double-trigger problem that occurs when multiple
        # sensors (e.g. DSMR consumption + production) update simultaneously:
        # with state-change tracking each sensor fires a separate event,
        # causing the zero_grid integrator to run twice in rapid succession
        # and double the setpoint. A fixed interval reads all sensors at once.
        realtime_control = self._realtime_control_enabled
        if realtime_control:
            # Single source: create_zero_grid_controller already parsed this
            # from the config, so re-reading it here could drift.
            interval_s = self.zero_grid_controller.config.response_time_s
            self._unsub_realtime = async_track_time_interval(
                self.hass,
                self._handle_realtime_update,
                timedelta(seconds=interval_s),
            )
            _LOGGER.debug(
                "Real-time zero_grid control enabled, interval=%.1fs, sensors: %s",
                interval_s,
                self._power_consumption_sensors + self._power_production_sensors,
            )

    @callback
    def _handle_price_change(self, event: Event[EventStateChangedData]) -> None:
        """Handle price sensor state changes.

        Triggers optimization at each price period boundary and schedules a
        single mid-period correction run for SoC drift.  For sensors without
        timestamp attributes, falls back to a >10% threshold check.
        """
        new_state = event.data.get("new_state")
        if not new_state:
            return

        if not state_has_value(new_state):
            return
        try:
            new_price = float(new_state.state)
        except (ValueError, TypeError):
            return  # Not a price, ignore

        old_state = event.data.get("old_state")
        was_unavailable = self._last_price is None or not state_has_value(old_state)

        # Try to read the current period start from sensor timestamps.
        try:
            _, start_times, interval_minutes = extract_price_forecast_with_timestamps(
                new_state
            )
            period_start: datetime | None = start_times[0] if start_times else None
        except Exception:  # noqa: BLE001
            period_start = None
            interval_minutes = 60

        if was_unavailable:
            _LOGGER.debug(
                "Price sensor '%s' became available (%.4f), triggering optimization",
                self._price_sensor,
                new_price,
            )
            self._last_price = new_price
            self._last_period_start = period_start
            self._schedule_mid_period_run(period_start, interval_minutes)
            self._optimization_trigger_source = "price_available"
            self.hass.async_create_task(self.async_request_refresh())
        elif period_start is not None and period_start != self._last_period_start:
            # New price period — primary optimization trigger.
            _LOGGER.debug(
                "New price period started at %s, triggering optimization", period_start
            )
            self._last_price = new_price
            self._last_period_start = period_start
            self._schedule_mid_period_run(period_start, interval_minutes)
            self._optimization_trigger_source = "price_boundary"
            self.hass.async_create_task(self.async_request_refresh())
        elif self._last_price is not None:
            # Same period or no timestamp info — fallback threshold check.
            if abs(self._last_price) > 1e-9:
                change_pct = abs(new_price - self._last_price) / abs(self._last_price)
                significant = change_pct >= PRICE_CHANGE_REOPTIMIZE_THRESHOLD
            else:
                # Relative change is undefined at a zero price (free hour):
                # fall back to an absolute threshold so the trigger does not
                # go dead — previously the price also never updated from 0,
                # permanently disabling this fallback path.
                significant = (
                    abs(new_price - self._last_price) >= PRICE_CHANGE_REOPTIMIZE_ABS_EUR
                )
            if significant:
                _LOGGER.debug(
                    "Significant price change: %.4f -> %.4f, triggering optimization",
                    self._last_price,
                    new_price,
                )
                self._optimization_trigger_source = "price_spike"
                self.hass.async_create_task(self.async_request_refresh())
            self._last_price = new_price

    @callback
    def _handle_feed_in_price_change(self, event: Event[EventStateChangedData]) -> None:
        """Handle feed-in price sensor state changes.

        When the feed-in price is a separate sensor from the buy price, its
        period boundaries are not covered by _handle_price_change. Without
        this listener, current_feed_in_price (and PVCurtailmentSensor) would
        only refresh when the buy price sensor happens to change, the
        mid-period timer fires, or the 60-min base update_interval elapses —
        so it can lag the actual feed-in price by up to an hour.
        """
        new_state = event.data.get("new_state")
        if not new_state:
            return

        try:
            float(new_state.state)
        except (ValueError, TypeError):
            return  # Sensor is unavailable/unknown, ignore

        old_state = event.data.get("old_state")
        was_unavailable = (
            self._last_feed_in_period_start is None or not state_has_value(old_state)
        )

        try:
            _, start_times, _ = extract_price_forecast_with_timestamps(new_state)
            period_start: datetime | None = start_times[0] if start_times else None
        except Exception:  # noqa: BLE001
            period_start = None

        if was_unavailable or (
            period_start is not None and period_start != self._last_feed_in_period_start
        ):
            _LOGGER.debug(
                "Feed-in price period changed at %s, triggering optimization",
                period_start,
            )
            self._last_feed_in_period_start = period_start
            self._optimization_trigger_source = "feed_in_price_change"
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _schedule_mid_period_run(
        self, period_start: datetime | None, interval_minutes: int
    ) -> None:
        """Schedule a single mid-period correction run at period_start + interval/2.

        Cancels any previously scheduled mid-period timer.  Skipped when the
        mid-point is already in the past (e.g. HA restart late in a period).
        """
        if self._unsub_mid_period_timer:
            self._unsub_mid_period_timer()
            self._unsub_mid_period_timer = None

        if period_start is None:
            return

        mid_point = period_start + timedelta(minutes=interval_minutes / 2)
        now = dt_util.utcnow()
        if mid_point <= now:
            _LOGGER.debug(
                "Mid-period correction point %s is already past, skipping", mid_point
            )
            return

        @callback
        def _fire(_now: datetime) -> None:
            self._unsub_mid_period_timer = None
            _LOGGER.debug("Mid-period correction run triggered at %s", _now)
            self._optimization_trigger_source = "mid_period"
            self.hass.async_create_task(self.async_request_refresh())

        self._unsub_mid_period_timer = async_track_point_in_time(
            self.hass, _fire, mid_point
        )
        _LOGGER.debug(
            "Mid-period correction scheduled for %s (%d min from now)",
            mid_point,
            int((mid_point - now).total_seconds() / 60),
        )

    @callback
    def _sample_net_load(self, now: datetime) -> None:
        """Compare the measured net load with its forecast, for the nowcast."""
        if self._pv_curtailed:
            # The forecast knows nothing of suppressed production
            self._net_load_nowcast.clear()
            return
        measured_kw = self._measured_net_load_kw()
        forecast_kw = forecast_net_load_kw(self.forecast_coordinator.data, now)
        if measured_kw is not None and forecast_kw is not None:
            self._net_load_nowcast.add(now, measured_kw, forecast_kw)

    @callback
    def _handle_soc_available(self, event: Event[EventStateChangedData]) -> None:
        """Trigger refresh when SoC sensor transitions from unavailable to available."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not state_has_value(old_state) and state_has_value(new_state):
            _LOGGER.debug(
                "SoC sensor '%s' became available, triggering optimization",
                event.data.get("entity_id"),
            )
            self._optimization_trigger_source = "soc_available"
            self.hass.async_create_task(self.async_request_refresh())

    async def _handle_realtime_update(self, now: datetime) -> None:
        """Periodic real-time update for zero_grid control.

        Runs every CONF_ZERO_GRID_RESPONSE_TIME_S seconds and recalculates
        the zero_grid setpoint from current sensor values. Using a timer
        instead of state-change events avoids double-triggers when multiple
        sensors (e.g. DSMR consumption + production) update simultaneously.
        """
        if self.data is None or self._last_result is None:
            return  # No optimization result yet

        # Read actual grid power from DSMR sensor
        current_grid_w = self._get_realtime_grid_w()
        if current_grid_w is None:
            _LOGGER.debug(
                "Grid power sensors unavailable; real-time zero_grid update skipped"
            )
            if self._grid_missing_since is None:
                self._grid_missing_since = dt_util.utcnow()
            self._stand_down_if_needed()
            return
        self._grid_missing_since = None

        # Stale sensor detection (P4.1): if any contributing grid sensor has
        # not reported recently its reading may be unreliable. The check covers
        # all configured power sensors and uses last_reported, so a live push
        # sensor holding a steady value (e.g. production at 0 W overnight) is
        # not flagged. On-change-only sources (template/MQTT) do stop reporting
        # whenever the grid is steady — including a grid held steady by the
        # battery's own action. We therefore do NOT unconditionally skip:
        # misclassifying that as "stale" and skipping would freeze the
        # controller in an over-committed setpoint (e.g. the battery left
        # discharging after a Quooker/kettle spike), which only the next full
        # optimizer run would clear. Instead the flag is handled per-mode below.
        stale_limit_s = self._grid_stale_limit_s()
        grid_sensor_stale = self._find_stale_power_sensor(stale_limit_s) is not None
        # A sensor that has not reported is only untrustworthy if the reading it
        # feeds has stopped moving too. The common false positive is a sensor
        # that is legitimately constant: an import meter reads exactly 0 W for
        # as long as the house exports, so an on-change source stops publishing
        # it and the whole set is flagged — during precisely the export the
        # loop is supposed to be correcting (issue #174). A summed reading that
        # keeps changing is proof the set is alive, and a frozen sum is the
        # runaway condition the guard actually cares about, so it is the better
        # signal on both counts.
        if (
            grid_sensor_stale
            and self._last_grid_reading_w is not None
            and abs(current_grid_w - self._last_grid_reading_w) >= GRID_READING_ALIVE_W
        ):
            grid_sensor_stale = False
        self._last_grid_reading_w = current_grid_w

        # Read current battery state
        battery_state = self.get_current_battery_state()
        self._check_power_signs()

        # Re-derive effective mode from the current control mode so that a
        # mode switch (e.g. hybrid → follow_schedule) takes effect in the
        # real-time loop immediately, without waiting for the next 15-min run.
        if self._control_mode == MODE_ZERO_GRID:
            if self._pv_curtailed:
                # Follow the cached DP schedule (set during the last 15-min run)
                # instead of the live grid sensor — same logic as hybrid/follow_schedule.
                rt_effective_mode = self._effective_mode
                controller_schedule_w = self._controller_schedule_w
            else:
                rt_effective_mode = "zero_grid"
                controller_schedule_w = 0.0
        elif self._control_mode == MODE_MANUAL:
            # Manual reads the live setpoint (may change between 15-min runs)
            rt_effective_mode = "manual"
            manual_w = self._get_manual_setpoint_w()
            self._controller_schedule_w = manual_w
            controller_schedule_w = manual_w
        else:
            # follow_schedule / hybrid: use cached values from last optimisation
            # run (includes commitment filter). This avoids bypassing the filter
            # and publishing jittery setpoints.
            rt_effective_mode = self._effective_mode
            controller_schedule_w = self._controller_schedule_w
            if (
                self._control_mode in (MODE_HYBRID, MODE_HYBRID_PLUS)
                and self._last_result.optimal_mode == ACTION_CHARGING
            ):
                # A planned charge is the one decision that cannot wait for the
                # next run: it is taken on forecast PV, and when that PV does
                # not arrive the schedule imports from the grid until the price
                # period ends (issue #174). The arbitration itself is a handful
                # of comparisons on the cached plan — no DP — so it is repeated
                # here on live sensor values. Everything else stays cached.
                rt_effective_mode, rt_power_kw = self._resolve_charge_mode(
                    self._last_result,
                    self._net_surplus_w(current_grid_w, battery_state.power_kw * 1000),
                    self._last_feed_in_price,
                    self._last_grid_price,
                    self._last_degradation_cost_per_kwh,
                    self._hybrid_deadband_w(),
                )
                controller_schedule_w = (
                    # Return to the run's committed power, not the raw plan:
                    # the commitment filter may have capped it. The arbitration
                    # can cap it further (a charge trimmed to the surplus at a
                    # negative feed-in price), so take whichever is lower.
                    min(self._scheduled_charge_w, rt_power_kw * 1000)
                    if rt_effective_mode == ACTION_CHARGING
                    else rt_power_kw * 1000
                )

        stand_down_reason = None
        if rt_effective_mode in (ACTION_CHARGING, ACTION_DISCHARGING):
            # The cached charge/discharge is only valid for the step it was
            # planned for. Plan-independent control is unaffected.
            stand_down_reason = self._stand_down_reason_for("follow_schedule")
            if stand_down_reason:
                rt_effective_mode = ACTION_IDLE
                controller_schedule_w = 0.0

        controller_mode = self._resolve_controller_mode(
            rt_effective_mode, current_grid_w, battery_state.power_kw * 1000
        )
        if self._soc_unknown:
            # No mode may move energy without a SoC to limit it. This comes
            # after the resolution above, which can turn idle into zero_grid.
            stand_down_reason = STAND_DOWN_NO_SOC
            rt_effective_mode = ACTION_IDLE
            controller_mode = ACTION_IDLE
            controller_schedule_w = 0.0
        elif (
            stand_down_reason is None
            and controller_mode == ACTION_IDLE
            and self._stand_down_reason in STAND_DOWN_UNTIL_NEXT_RUN
        ):
            # Standing down dropped the plan, so nothing above asks for power
            # any more; the battery is still held for the same reason.
            stand_down_reason = self._stand_down_reason_for("follow_schedule")
        self._note_stand_down(stand_down_reason)

        # A stale grid reading is only relevant to grid-driven control. For
        # follow_schedule / manual / idle the setpoint comes from the DP schedule
        # or the user, not the live grid, so holding the last setpoint (as before)
        # is correct and safe.
        if (
            grid_sensor_stale
            and controller_mode != "zero_grid"
            and stand_down_reason is None
        ):
            _LOGGER.debug(
                "Grid power sensor stale (>%.0f s); holding %s setpoint",
                stale_limit_s,
                controller_mode,
            )
            return

        # Recalculate zero_grid setpoint with actual sensor data
        saved_last_target_w = self.zero_grid_controller.last_target_w
        control_action = self._control_action(
            current_grid_w=current_grid_w,
            current_soc_kwh=battery_state.soc_kwh,
            current_battery_w=battery_state.power_kw * 1000,
            dp_schedule_w=controller_schedule_w,
            mode=controller_mode,
            grid_is_live=True,
        )

        # Stale sensor in zero_grid: the live grid drives the setpoint. Acting on
        # a steady reading is exactly what breaks a self-locking over-commitment
        # (reducing battery power changes the grid and wakes an on-change sensor).
        # A genuinely dead sensor stays frozen, though, so a move AWAY from zero —
        # a larger charge/discharge, or a reversal — is rationed: one per stale
        # episode, then the setpoint holds until a sensor reports again.
        #
        # Refusing those moves outright deadlocks (issue #174). The grid can sit
        # far from zero while the setpoint sits near it — a correction the
        # downstream inverter or automation ignored, say — and then every input
        # is frozen: the battery does not move, so the grid does not move, so an
        # on-change sensor never reports, so the reading stays "stale" and the
        # correction that would fix it is exactly the one being refused. One
        # bounded step breaks that, because acting moves the grid, which is what
        # wakes the sensor. If it does not wake, nothing further happens.
        if grid_sensor_stale:
            prev_w = (
                self.data.get("control_action", {}).get("target_power_w", 0.0)
                if self.data
                else 0.0
            )
            new_w = control_action["target_power_w"]
            moves_away_from_zero = abs(new_w) > abs(prev_w) or (new_w * prev_w < 0)
            if moves_away_from_zero and self._stale_escape_used:
                # This episode already spent its step — restore and hold.
                self.zero_grid_controller.reset_setpoint(saved_last_target_w)
                _LOGGER.debug(
                    "Grid power sensor stale; holding zero_grid setpoint "
                    "(rejected %.0f W -> %.0f W, away from zero, escape spent)",
                    prev_w,
                    new_w,
                )
                return
            if moves_away_from_zero:
                self._stale_escape_used = True
                _LOGGER.debug(
                    "Grid power sensor stale; allowing one correction away from "
                    "zero (%.0f W -> %.0f W) to break a possible deadlock",
                    prev_w,
                    new_w,
                )
        else:
            # A sensor reported again: the next episode starts with its step.
            self._stale_escape_used = False
        if controller_mode == "zero_grid":
            self._zero_grid_corrected_at = dt_util.utcnow()

        prev_target = (
            self.data.get("control_action", {}).get("target_power_kw")
            if self.data
            else None
        )
        new_target = control_action["target_power_kw"]
        setpoint_stable = (
            prev_target is not None
            and abs(new_target - prev_target) < SETPOINT_STABLE_THRESHOLD_KW
            and not self._excluded_battery_commanded()
        )

        if setpoint_stable:
            # Setpoint unchanged — still update battery state if power changed,
            # so that BatteryPowerSensor stays current even when setpoint is stable.
            old_state = self.data.get("battery_state") if self.data else None
            if (
                old_state is None
                or abs(battery_state.power_kw - old_state.power_kw)
                > BATTERY_POWER_CHANGE_THRESHOLD_KW
            ):
                self.async_set_updated_data(
                    {
                        **self.data,
                        "battery_state": battery_state,
                        "per_battery_states": dict(self._per_battery_states),
                        "updated_at": dt_util.now().isoformat(),
                    }
                )
            return

        # Setpoint changed — full update including control action and setpoints
        # Append to real-time setpoint history for diagnostics
        self._setpoint_log.append(
            {
                "timestamp": dt_util.now().isoformat(),
                "schedule_kw": round(controller_schedule_w / 1000, 3),
                "setpoint_kw": round(control_action["target_power_kw"], 3),
                "raw_target_kw": round(control_action["raw_target_w"] / 1000, 3),
                "mode": control_action["mode"],
                "effective_mode": rt_effective_mode,
                "soc_kwh": round(battery_state.soc_kwh, 3),
                "soc_percent": round(battery_state.soc_percent, 1),
                "grid_kw": round(current_grid_w / 1000, 3),
                "battery_kw": round(battery_state.power_kw, 3),
                "soc_limited": (
                    abs(control_action["dp_schedule_w"]) > 50
                    and abs(control_action["raw_target_w"])
                    < abs(control_action["dp_schedule_w"]) - 50
                ),
            }
        )

        battery_setpoints = self._split_setpoint(
            control_action["target_power_kw"], self._control_mode
        )
        self._record_dispatched_setpoints(battery_setpoints, dt_util.utcnow())
        self.async_set_updated_data(
            {
                **self.data,
                "control_action": control_action,
                "battery_state": battery_state,
                "per_battery_states": dict(self._per_battery_states),
                "battery_setpoints": battery_setpoints,
                "optimal_power_kw": control_action["target_power_kw"],
                # Report the effective control mode (e.g. "zero_grid"), matching
                # what the full optimizer run publishes. Using the instantaneous
                # physical action here would flip the "Optimal Mode" sensor to
                # "discharging"/"charging" between optimizer runs whenever the
                # zero-grid loop moves the battery — even though the control mode
                # is still zero_grid. The physical action is already visible via
                # the Battery Power / Setpoint sensors.
                "optimal_mode": rt_effective_mode,
                # When this snapshot was taken. `timestamp` marks the last full
                # optimizer run; this marks the last publish of any kind, so a
                # consumer can tell a live reading from one the loop stopped
                # refreshing (every early return below leaves the previous
                # values in place, including battery_state).
                "updated_at": dt_util.now().isoformat(),
            }
        )

    async def async_shutdown(self) -> None:
        """Clean up event tracking."""
        for attr in (
            "_unsub_price",
            "_unsub_feed_in_price",
            "_unsub_soc",
            "_unsub_forecast",
            "_unsub_mid_period_timer",
            "_unsub_price_model_refresh",
            "_unsub_realtime",
            "_unsub_watchdog",
            "_unsub_nowcast",
        ):
            unsub = getattr(self, attr)
            if unsub:
                unsub()
                setattr(self, attr, None)
        self._power_sign_monitor.clear()
        await self.grid_share_tracker.async_stop()
        await super().async_shutdown()

    async def _async_update_data(self) -> dict[str, Any]:
        """Run battery optimization."""
        _LOGGER.debug("OptimizationCoordinator: _async_update_data started.")

        # Guard against concurrent optimizer runs (timer + price-change overlap).
        # Queue one pending re-run so triggers that arrive mid-run are not lost (P3.2).
        if self._optimization_running:
            _LOGGER.debug(
                "OptimizationCoordinator: previous run still in progress, queuing."
            )
            self._pending_optimization = True
            if self.data is not None:
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="optimization_in_progress",
            )

        # When disabled via switch, skip re-running the optimizer but keep the
        # 15-minute scheduler alive so re-enabling resumes without any manual nudge.
        if not self._optimization_enabled:
            _LOGGER.debug(
                "OptimizationCoordinator: Optimization disabled, returning cached data."
            )
            if self.data is not None:
                return self._paused_data(self.data)

        self._optimization_running = True
        self._pending_optimization = False
        try:
            return await self._run_optimization()
        except Exception as err:
            if not isinstance(err, UpdateFailed):  # those recorded their reason
                self._last_failure_reason = f"{type(err).__name__}: {err}"
            if self.data is not None:
                if self._control_mode == MODE_MANUAL:
                    # The user takes over precisely when the optimizer fails.
                    _LOGGER.warning(
                        "Optimization failed (%s); manual control continues",
                        self._last_failure_reason,
                    )
                    return self._manual_data(self.data)
                if self._commands_left_manual_mode(self.data):
                    self.data = self._stood_down_data(
                        self.data, STAND_DOWN_PLAN_EXPIRED
                    )
            raise
        finally:
            self._optimization_running = False
            if self._pending_optimization:
                self._pending_optimization = False
                _LOGGER.debug(
                    "OptimizationCoordinator: pending trigger detected, scheduling re-run."
                )
                self._optimization_trigger_source = "pending_rerun"
                self.hass.async_create_task(self.async_request_refresh())

    def _weather_hour_offset(self, weather: dict[str, Any], target: datetime) -> int:
        """Index into the weather series for the hour containing ``target``.

        The weather series is anchored to the hour of its own last fetch, which
        is up to one refresh interval behind the optimizer run. Deriving the
        offset from that anchor — rather than assuming element 0 is the current
        hour — keeps the model's GHI/wind features on the hours they describe.
        """
        start = weather.get("forecast_start_utc")
        if isinstance(start, str):
            start = dt_util.parse_datetime(start)
        if not isinstance(start, datetime):
            # No anchor published: fall back to the current hour, which is what
            # the weather coordinator writes when it does publish one.
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        offset = int(
            (dt_util.as_utc(target) - dt_util.as_utc(start)).total_seconds() // 3600
        )
        return max(0, offset)

    def _model_series(
        self,
        model: PriceForecastModel,
        step_starts: list[datetime],
        step_durations_hours: list[float],
    ) -> list[float]:
        """Project the historical model's hourly prediction onto step windows.

        The model is asked for the hours the steps actually occupy, its weather
        features are sliced to the same instant, and its hourly output is
        projected back onto the step windows. Anchoring on real timestamps is
        what keeps the prediction on the hours it describes: deriving the anchor
        from a step count instead placed the series up to a full hour late
        whenever the steps did not start on the hour — which is every run with a
        15-minute price sensor, and moved the next day's charge and discharge
        windows with it.
        """
        if not step_starts:
            return []
        weather = self.weather_coordinator.data or {}
        # The model buckets by local hour-of-day and weekday, so the anchor is
        # the start of the local hour containing the first step.
        model_start = dt_util.as_local(step_starts[0]).replace(
            minute=0, second=0, microsecond=0
        )
        last_duration = step_durations_hours[-1] if step_durations_hours else 1.0
        horizon_end = step_starts[-1] + timedelta(hours=last_duration)
        span_s = (horizon_end - model_start).total_seconds()
        total_hours = max(1, int(-(-span_s // 3600)))  # ceiling
        offset = self._weather_hour_offset(weather, model_start)
        ghi = weather.get("radiation_forecast", [])
        wind = weather.get("wind_speed_forecast", [])
        raw = model.forecast(
            hours=total_hours,
            start_time=model_start,
            ghi_forecast=ghi[offset:] if ghi else None,
            wind_forecast=wind[offset:] if wind else None,
        )
        series = resample_to_steps(
            raw, model_start, 60, step_starts, step_durations_hours
        )
        # A step past the end of the model output keeps the last known value:
        # both callers need one value per step, and the model can only run out
        # at the very end of the horizon.
        while len(series) < len(step_starts):
            series.append(series[-1] if series else 0.0)
        return series[: len(step_starts)]

    def _model_extension(
        self,
        model: PriceForecastModel,
        extension_start: datetime,
        steps_needed: int,
        interval_minutes: int,
    ) -> list[float]:
        """Extend a price series past the live forecast with a historical model.

        ``extension_start`` is the start of the first step the extension fills;
        the steps after it follow at one price period each.
        """
        step_starts = [
            extension_start + timedelta(minutes=i * interval_minutes)
            for i in range(steps_needed)
        ]
        return self._model_series(
            model, step_starts, [interval_minutes / 60.0] * steps_needed
        )

    async def _run_optimization(self) -> dict[str, Any]:
        """Inner optimization logic (called only when not already running)."""
        # Re-read SoC limits and other hardware parameters from live options
        self._refresh_battery_config()

        # First run before any data exists: fall through to normal path so we
        # get valid initial data even when starting in the disabled state.
        _LOGGER.debug("OptimizationCoordinator: Fetching forecast data.")
        # Get forecast data
        forecast_data = self.forecast_coordinator.data
        _LOGGER.debug(
            "OptimizationCoordinator: Forecast data fetched (available: %s).",
            forecast_data is not None,
        )
        if not forecast_data:
            _LOGGER.error(
                "OptimizationCoordinator: Forecast data is not available. Cannot run optimization."
            )
            self._last_failure_reason = "No forecast data available"
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="no_price_data",
                retry_after=60,
            )

        # Get price forecast
        if not self._price_sensor:
            _LOGGER.error(
                "OptimizationCoordinator: No price sensor configured. Cannot run optimization."
            )
            self._last_failure_reason = "No price sensor configured"
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="no_price_sensor",
            )

        _LOGGER.debug(
            "OptimizationCoordinator: Fetching price sensor state for %s.",
            self._price_sensor,
        )
        price_state = usable_state(self.hass, self._price_sensor)
        price_forecast: list[float] = []
        price_start_times: list[datetime] = []
        price_interval: int = 60
        price_forecast_source: str = "live"

        sensor_ok = price_state is not None
        _LOGGER.debug(
            "OptimizationCoordinator: Price sensor state fetched (available: %s).",
            sensor_ok,
        )

        if sensor_ok and price_state is not None:
            price_forecast, price_start_times, price_interval = (
                extract_price_forecast_with_timestamps(price_state)
            )

        if not price_forecast:
            # Sensor unavailable or has no forecast attributes: try historical model
            if self._price_model.has_data():
                # Anchor the model on real hour boundaries, through the same
                # helper the horizon extension uses: it slices the weather
                # features to those hours and buckets by local hour-of-day.
                # Asking the model for "24 hours from now" instead put the
                # series up to an hour off and fed it weather from the hour of
                # the last weather fetch.
                hour_start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
                price_start_times = [hour_start + timedelta(hours=i) for i in range(24)]
                price_forecast = self._model_series(
                    self._price_model, price_start_times, [1.0] * 24
                )
                price_interval = 60
                price_forecast_source = "historical_model"
                _LOGGER.info(
                    "Using historical price model as fallback (price sensor %s)",
                    "unavailable" if not sensor_ok else "has no forecast",
                )
            elif sensor_ok and price_state is not None:
                # No model data yet; fall back to current price as single value
                try:
                    price_forecast = [float(price_state.state)]
                    price_interval = 60
                    price_forecast_source = "current_only"
                except (ValueError, TypeError) as e:
                    _LOGGER.error(
                        "OptimizationCoordinator: Cannot extract numeric price data "
                        "from sensor '%s' (state: %s). Error: %s",
                        self._price_sensor,
                        price_state.state,
                        e,
                    )
                    self._last_failure_reason = (
                        f"Cannot extract price data from '{self._price_sensor}'"
                    )
                    raise UpdateFailed(
                        translation_domain=DOMAIN,
                        translation_key="price_parse_error",
                        translation_placeholders={
                            "sensor": self._price_sensor,
                            "error": str(e),
                        },
                    ) from e
            else:
                # Sensor unavailable and no model data. Right after a restart that
                # is normal: many price sensors load later than this integration.
                # Only an outage that lasts is worth a repair issue.
                now = dt_util.utcnow()
                if self._price_missing_since is None:
                    self._price_missing_since = now
                if now - self._price_missing_since < timedelta(
                    seconds=PRICE_SENSOR_GRACE_S
                ):
                    _LOGGER.info(
                        "Waiting for price sensor '%s'; no historical price model "
                        "data yet",
                        self._price_sensor,
                    )
                else:
                    _LOGGER.error(
                        "OptimizationCoordinator: Price sensor '%s' not available and "
                        "no historical price model data yet.",
                        self._price_sensor,
                    )
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        "price_sensor_unavailable",
                        is_fixable=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="price_sensor_unavailable",
                        translation_placeholders={"sensor": self._price_sensor},
                    )
                self._last_failure_reason = (
                    f"Price sensor '{self._price_sensor}' not available"
                )
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="price_sensor_unavailable",
                    translation_placeholders={"sensor": self._price_sensor},
                    retry_after=60,
                )

        # Price forecast obtained successfully — clear any prior repair issue
        self._price_missing_since = None
        ir.async_delete_issue(self.hass, DOMAIN, "price_sensor_unavailable")

        # Get feed-in price forecast
        feed_in_is_dynamic = False  # True when feed-in came from a live sensor forecast
        # Native interval of the feed-in forecast; may differ from the grid
        # price sensor (e.g. hourly feed-in vs 15-min grid prices).
        feed_in_interval = price_interval
        # Anchor of feed_in_forecast[0]. A fixed price has no timeline of its
        # own, so it inherits the run time and lines up with step 0 by
        # construction; a sensor forecast carries its own period starts.
        feed_in_start: datetime = dt_util.utcnow()
        feed_in_sensor = self.config.get(CONF_FEED_IN_PRICE_SENSOR)
        feed_in_forecast: list[float] = []
        feed_in_state = usable_state(self.hass, feed_in_sensor)
        if feed_in_state is not None:
            feed_in_forecast, feed_in_starts, feed_in_interval = (
                extract_price_forecast_with_timestamps(feed_in_state)
            )
            if feed_in_forecast:
                if feed_in_starts:
                    feed_in_start = feed_in_starts[0]
                    feed_in_forecast = hold_missing_periods(
                        feed_in_forecast, feed_in_starts, feed_in_interval
                    )
                feed_in_is_dynamic = True
        if not feed_in_forecast:
            # One fallback for every way of having no feed-in series: no
            # sensor configured, the sensor unavailable, or a readable sensor
            # without a usable period (all elapsed, non-numeric state). An
            # empty list used to reach the optimizer as None, which then
            # priced every export at the grid BUY price — the failure
            # CLAUDE.md warns about.
            feed_in_forecast = [self._fixed_feed_in_price()] * len(price_forecast)
            feed_in_interval = price_interval

        # Get optimization parameters — read runtime-tunable values from live options
        degradation_cost = self._live_option(
            CONF_DEGRADATION_COST_PER_CYCLE, DEFAULT_DEGRADATION_COST_PER_CYCLE
        )
        min_spread = self._live_option(CONF_MIN_PRICE_SPREAD, DEFAULT_MIN_PRICE_SPREAD)
        hybrid_deadband_w = self._hybrid_deadband_w()

        # Synthesise start_times for fallback paths that have no real timestamps
        now_utc = dt_util.utcnow()
        if not price_start_times and price_forecast:
            price_start_times = synthesize_timestamps(
                now_utc, price_interval, len(price_forecast)
            )

        # price_forecast is already at native price_interval resolution — no resample needed.
        resampled_prices = price_forecast
        known_steps = (
            0 if price_forecast_source == "historical_model" else len(price_forecast)
        )

        # Extend horizon with historical model if live forecast covers less than 36 hours
        min_horizon_steps = 36 * 60 // price_interval
        if len(resampled_prices) < min_horizon_steps and self._price_model.has_data():
            steps_needed = min_horizon_steps - len(resampled_prices)
            original_steps = len(resampled_prices)
            # The extension starts one price period after the last live step,
            # and the model must be anchored on that same instant.
            last_ts = price_start_times[-1] if price_start_times else now_utc
            extension_start = last_ts + timedelta(minutes=price_interval)
            resampled_prices = resampled_prices + self._model_extension(
                self._price_model, extension_start, steps_needed, price_interval
            )
            # Synthesise timestamps for the extension steps
            for i in range(1, len(resampled_prices) - original_steps + 1):
                price_start_times.append(
                    last_ts + timedelta(minutes=i * price_interval)
                )
            if price_forecast_source == "live":
                price_forecast_source = "live+historical_model"
            _LOGGER.debug(
                "Extended price horizon from %d to %d steps with historical model",
                original_steps,
                len(resampled_prices),
            )

        # Compute per-step durations: first step = remaining time in current price period,
        # subsequent steps = full price_interval each.
        step_durations_hours = compute_step_durations_hours(
            price_start_times, price_interval, now_utc
        )
        # Ensure step_durations_hours matches the number of price steps
        if len(step_durations_hours) < len(resampled_prices):
            step_durations_hours += [price_interval / 60.0] * (
                len(resampled_prices) - len(step_durations_hours)
            )

        # Compute absolute UTC start time for each schedule step so the chart
        # can render correct timestamps regardless of when the sensor is read.
        # Step 0 starts at the current optimizer run time (now_utc); subsequent
        # steps start at the price-period boundaries from the sensor.
        step_start_times_iso: list[str] = [now_utc.isoformat()]
        for ts in price_start_times[1 : len(resampled_prices)]:
            step_start_times_iso.append(ts.isoformat())

        # Absolute step windows, used to project every other series onto the
        # DP's own time grid. Step 0 runs from now to the next price boundary;
        # each later step spans one full price period.
        step_starts: list[datetime] = [now_utc] + list(
            price_start_times[1 : len(resampled_prices)]
        )
        while len(step_starts) < len(resampled_prices):
            step_starts.append(
                step_starts[-1] + timedelta(minutes=price_interval)
                if step_starts
                else now_utc
            )

        # Generate model forecast for price accuracy comparison. Always computed
        # when live prices are used, so users can compare prediction vs actual.
        # Projected onto the DP step windows, which is why it is built here and
        # not next to the horizon extension above.
        price_forecast_model: list[float] | None = None
        if self._price_model.has_data() and price_forecast_source.startswith("live"):
            price_forecast_model = self._model_series(
                self._price_model, step_starts, step_durations_hours
            )

        resampled_feed_in = None
        if feed_in_forecast:
            # Project the feed-in series onto the DP step windows using its own
            # start time. Resampling by interval alone assumed both series began
            # at the same instant, which silently shifted the feed-in prices by
            # up to one grid-price period whenever the two sensors publish at
            # different resolutions (e.g. hourly feed-in with 15-min prices).
            resampled_feed_in = resample_to_steps(
                feed_in_forecast,
                feed_in_start,
                feed_in_interval,
                step_starts,
                step_durations_hours,
            )
            if not resampled_feed_in:
                # A feed-in series that does not reach the first step window
                # yields an empty list. An empty feed-in forecast must
                # never reach the optimizer: each step would fall back to the
                # grid buy price and the terminal value of stored energy would
                # become 0, making PV arbitrage look unprofitable. Fall back to
                # the fixed feed-in price (same as an unavailable sensor).
                resampled_feed_in = [self._fixed_feed_in_price()] * len(
                    resampled_prices
                )

        # Project PV / consumption onto the DP step windows. The forecast
        # pipeline anchors its series to the current quarter hour, the DP steps
        # to price-period boundaries; with hourly prices those differ by up to
        # 45 minutes, so resampling by interval length alone shifted the whole
        # series (see resample_to_steps).
        fc_interval = int(forecast_data.get("forecast_interval_minutes", 60))
        fc_start = forecast_data.get("forecast_start_utc") or now_utc
        pv_forecast = resample_to_steps(
            forecast_data.get("pv_forecast_kw", []),
            fc_start,
            fc_interval,
            step_starts,
            step_durations_hours,
        )
        consumption_forecast = resample_to_steps(
            forecast_data.get("consumption_forecast_kw", []),
            fc_start,
            fc_interval,
            step_starts,
            step_durations_hours,
        )

        # Horizon = length of price forecast (the binding constraint)
        n_steps = len(resampled_prices)

        # Get DC-coupled PV forecast if available
        pv_dc_forecast = None
        if forecast_data.get("pv_dc_coupled"):
            raw_dc = forecast_data.get("pv_dc_forecast_kw", [])
            if raw_dc and any(v > 0 for v in raw_dc):
                pv_dc_forecast = resample_to_steps(
                    raw_dc, fc_start, fc_interval, step_starts, step_durations_hours
                )

        # PV curtailment override: zero out all PV when the switch is active.
        # The optimizer then plans charging from the grid instead of relying on
        # phantom solar production.
        if self._pv_curtailed:
            _LOGGER.debug(
                "PV curtailment active: zeroing AC PV (%d steps) and DC PV forecast",
                len(pv_forecast),
            )
            pv_forecast = [0.0] * len(pv_forecast)
            if pv_dc_forecast is not None:
                pv_dc_forecast = [0.0] * len(pv_dc_forecast)

        # Pad shorter forecasts to match price horizon.
        # Priority: own feed-in model → grid model × ratio → last value.
        if resampled_feed_in and len(resampled_feed_in) < n_steps:
            steps_needed = n_steps - len(resampled_feed_in)
            if feed_in_is_dynamic and self._feed_in_price_model.has_data():
                # Own feed-in model has historical data — use it directly. The
                # feed-in series is already projected onto the DP step windows,
                # so the extension picks up at the first step it does not cover.
                resampled_feed_in.extend(
                    self._model_series(
                        self._feed_in_price_model,
                        step_starts[len(resampled_feed_in) :],
                        step_durations_hours[len(resampled_feed_in) :],
                    )
                )
                _LOGGER.debug(
                    "Extended feed-in horizon by %d steps using own feed-in model",
                    steps_needed,
                )
            else:
                resampled_feed_in.extend([resampled_feed_in[-1]] * steps_needed)
        while len(pv_forecast) < n_steps:
            pv_forecast.append(0.0)
        while len(consumption_forecast) < n_steps:
            consumption_forecast.append(
                consumption_forecast[-1] if consumption_forecast else 0.5
            )
        if pv_dc_forecast is not None:
            while len(pv_dc_forecast) < n_steps:
                pv_dc_forecast.append(0.0)

        # Derive feed-in predicted forecast for accuracy comparison.
        # Priority: own feed-in model → grid model × ratio.
        feed_in_price_forecast_model: list[float] | None = None
        if (
            feed_in_is_dynamic
            and price_forecast_source.startswith("live")
            and self._feed_in_price_model.has_data()
        ):
            feed_in_price_forecast_model = self._model_series(
                self._feed_in_price_model, step_starts, step_durations_hours
            )

        # Get current battery state
        battery_state = self.get_current_battery_state()
        self._check_power_signs()

        # Cumulative throughput counters, read once: they close the previous
        # planned step and open the new one at the same instant.
        energy_totals_now = self._read_energy_totals()
        self._accumulate_commanded(dt_util.utcnow())

        # Charge efficiency calibration: compare the previous plan against what
        # each battery actually moved, to detect systematic over-estimation of
        # charge efficiency (e.g. CV-phase).
        self._update_charge_eff_calibration(energy_totals_now)
        # Discharge efficiency calibration: same principle for discharging steps.
        self._update_discharge_eff_calibration(energy_totals_now)

        battery_config = self.battery_config

        # Calibration overrides replace the nominal curves for SoC TRANSITIONS
        # only; economic costs always use the nominal curves so a charging- or
        # discharging-speed problem is not double-counted as extra energy cost
        # or degradation. See efficiency_calibration.py for the two directions'
        # opposite arithmetic, and for the threshold below which a correction is
        # stored but not applied.
        charge_eff_correction = self.charge_eff_correction
        discharge_eff_correction = self.discharge_eff_correction
        charge_eff_curve_override = curve_override(
            battery_config.charge_efficiency_curve_parsed,
            charge_eff_correction,
        )
        discharge_eff_curve_override = curve_override(
            battery_config.discharge_efficiency_curve_parsed,
            discharge_eff_correction,
        )
        if charge_eff_curve_override is not None:
            _LOGGER.debug(
                "Charge efficiency correction %.3f applied to curve",
                charge_eff_correction,
            )
        if discharge_eff_curve_override is not None:
            _LOGGER.debug(
                "Discharge efficiency correction %.3f applied to curve",
                discharge_eff_correction,
            )

        _LOGGER.debug("OptimizationCoordinator: Calling optimize_battery_schedule.")
        # Run optimization
        _LOGGER.debug(
            "Running optimization: SoC=%.1f%%, %d steps, %d prices",
            battery_state.soc_percent,
            n_steps,
            len(resampled_prices),
        )

        # Convert degradation cost from per-cycle to per-kWh throughput for the optimizer.
        # One full cycle moves the usable capacity (max_soc_kwh - min_soc_kwh) through
        # the battery TWICE: once charging and once discharging. The optimizer applies
        # degradation to throughput in both directions, so divide by 2 × usable_kwh —
        # dividing by usable_kwh alone would make a full cycle cost double the
        # configured per-cycle value.
        usable_kwh = battery_config.max_soc_kwh - battery_config.min_soc_kwh
        degradation_cost_per_kwh = (
            degradation_cost / (2 * usable_kwh) if usable_kwh > 0 else degradation_cost
        )

        storage_credit = self.grid_share_tracker.credit_forecast(
            step_starts[:n_steps],
            step_starts[n_steps - 1]
            + timedelta(hours=step_durations_hours[n_steps - 1]),
        )
        if storage_credit is None or resampled_feed_in is None:
            result = await self.hass.async_add_executor_job(
                optimize_battery_schedule,
                battery_config,
                battery_state.soc_kwh,
                resampled_prices,
                resampled_feed_in,
                pv_forecast,
                consumption_forecast,
                step_durations_hours,
                degradation_cost_per_kwh,
                min_spread,
                pv_dc_forecast,
                charge_eff_curve_override,
                discharge_eff_curve_override,
            )
        else:
            result = await self.hass.async_add_executor_job(
                optimize_with_storage_credit,
                PlanInputs(
                    battery_config=battery_config,
                    current_soc_kwh=battery_state.soc_kwh,
                    price_forecast=resampled_prices,
                    feed_in_forecast=resampled_feed_in,
                    pv_forecast=pv_forecast,
                    consumption_forecast=consumption_forecast,
                    step_durations_hours=step_durations_hours,
                    degradation_cost_per_kwh=degradation_cost_per_kwh,
                    min_price_spread=min_spread,
                    pv_dc_forecast=pv_dc_forecast,
                    charge_eff_curve_override=charge_eff_curve_override,
                    discharge_eff_curve_override=discharge_eff_curve_override,
                ),
                storage_credit,
                self.grid_share_tracker.grid_share,
            )

        self._last_result = result
        # The setpoints themselves are snapshotted further down, once the split
        # is known.
        self._refresh_step_baseline(now_utc, price_interval, energy_totals_now)

        # Get current grid power: prefer real sensor, fall back to estimate
        realtime_grid_w = self._get_realtime_grid_w()
        if realtime_grid_w is not None:
            current_grid = realtime_grid_w
        else:
            # Estimate from forecast data and battery state
            current_pv_kw = forecast_data.get("current_pv_kw", 0.0)
            current_dc_pv_kw = forecast_data.get("current_dc_pv_kw", 0.0)
            current_consumption_kw = forecast_data.get("current_consumption_kw", 0.0)
            dc_pv_to_ac_kw = current_dc_pv_kw * DC_TO_AC_INVERTER_EFFICIENCY
            total_pv_kw = current_pv_kw + dc_pv_to_ac_kw
            current_grid = (
                current_consumption_kw - total_pv_kw + battery_state.power_kw
            ) * 1000  # Convert to W

        # Use the price period start (datetime) for commitment comparison, not the
        # ISO string. This avoids fragile string equality for timestamp comparison.
        current_step_start: datetime | None = (
            price_start_times[0] if price_start_times else None
        )

        current_price = resampled_prices[0] if resampled_prices else 0.0
        effective_mode, effective_power = self._resolve_effective_mode(
            result,
            current_grid,
            resampled_feed_in,
            hybrid_deadband_w,
            battery_state.power_kw * 1000,
            current_price,
            degradation_cost_per_kwh,
        )
        (
            effective_mode,
            effective_power,
            commitment_locked,
            commitment_reason,
        ) = self._apply_commitment_filter(
            effective_mode,
            effective_power,
            battery_state=battery_state,
            battery_config=battery_config,
            current_price=current_price,
            current_step_start=current_step_start,
            degradation_cost_per_kwh=degradation_cost_per_kwh,
            min_spread=min_spread,
        )

        if self._soc_unknown:
            effective_mode = ACTION_IDLE
            effective_power = 0.0

        controller_schedule_w = (
            effective_power * 1000 if effective_mode != ACTION_IDLE else 0.0
        )

        # Store for real-time control loop
        self._effective_mode = effective_mode
        self._effective_power = effective_power
        self._controller_schedule_w = controller_schedule_w
        # Inputs the realtime loop needs to repeat the charge arbitration
        # between runs. _scheduled_charge_w is the setpoint to return to when
        # the surplus recovers: the committed power when this run followed the
        # schedule, the raw plan when it refused the import — whether it
        # downgraded to zero_grid/idle or only trimmed the charge to the
        # surplus. Storing the trimmed power there would latch it: the realtime
        # loop caps its own result with it, so the charge could never climb back
        # to the plan the sun can now cover.
        self._last_feed_in_price = self._current_feed_in_price(resampled_feed_in)
        self._last_grid_price = current_price
        self._last_degradation_cost_per_kwh = degradation_cost_per_kwh
        if result.optimal_mode == ACTION_CHARGING:
            self._scheduled_charge_w = (
                controller_schedule_w
                if effective_mode == ACTION_CHARGING and not self._grid_charge_vetoed
                else result.optimal_power_kw * 1000
            )
        else:
            self._scheduled_charge_w = 0.0

        # Calculate zero-grid control action using the resolved effective mode
        controller_mode = self._resolve_controller_mode(
            effective_mode, current_grid, battery_state.power_kw * 1000
        )
        # Not the start of the next step: unpublished prices leave a gap there.
        self._plan_valid_until = now_utc + timedelta(hours=step_durations_hours[0])
        self._watchdog_refresh_at = None
        realtime_control = self._realtime_control_enabled
        controller_grid_w = current_grid
        if (
            controller_mode == "zero_grid"
            and realtime_control
            and realtime_grid_w is None
        ):
            # The forecast estimate is good enough to pick a mode, not to
            # regulate on: the loop would integrate an error nobody measured.
            # Zero error holds the setpoint until the outage lasts too long.
            controller_grid_w = 0.0
            if self._grid_missing_since is None:
                self._grid_missing_since = dt_util.utcnow()
        stand_down_reason = self._stand_down_reason_for(controller_mode)
        if stand_down_reason:
            controller_mode = ACTION_IDLE
        self._note_stand_down(stand_down_reason)

        control_action = self._control_action(
            grid_is_live=realtime_grid_w is not None,
            hold_zero_grid=self._realtime_loop_corrects,
            current_grid_w=controller_grid_w,
            current_soc_kwh=battery_state.soc_kwh,
            current_battery_w=battery_state.power_kw * 1000,
            dp_schedule_w=controller_schedule_w,
            mode=controller_mode,
        )

        # Battery-controlled zero_grid: without our own real-time loop (no grid
        # power sensors, or zero-grid control switched off) a zero_grid step
        # publishes 0 W and the battery inverter balances with its own sensors.
        if not realtime_control and effective_mode == "zero_grid":
            control_action["target_power_w"] = 0.0
            control_action["target_power_kw"] = 0.0
            control_action["action_mode"] = "zero_grid"
            # The next run limits from the setpoint that was really commanded.
            self.zero_grid_controller.reset_setpoint(0.0)

        _LOGGER.debug(
            "OptimizationCoordinator: Recording successful run at %s.",
            dt_util.utcnow(),
        )
        # Record successful run
        self._last_failure_reason = None
        self._last_success_time = dt_util.utcnow()

        # Append to optimizer run history for diagnostics
        self._optimizer_run_log.append(
            {
                "timestamp": dt_util.now().isoformat(),
                "trigger_source": self._optimization_trigger_source,
                "control_mode": self._control_mode,
                "dp_mode": result.optimal_mode,
                "dp_power_kw": round(result.optimal_power_kw, 3),
                "effective_mode": effective_mode,
                # The mode the real-time controller actually ran in. This can
                # differ from effective_mode: idle is upgraded to zero_grid on
                # PV surplus (see _resolve_controller_mode). In that case
                # effective_power_kw stays 0 by design while the controller
                # publishes a real setpoint, so consumers must not read the
                # difference as the battery having hit a limit.
                "controller_mode": controller_mode,
                "effective_power_kw": round(effective_power, 3),
                "setpoint_kw": round(control_action["target_power_kw"], 3),
                "raw_target_kw": round(control_action["raw_target_w"] / 1000, 3),
                "soc_kwh": round(battery_state.soc_kwh, 3),
                "soc_percent": round(battery_state.soc_percent, 1),
                "current_price": round(resampled_prices[0], 4)
                if resampled_prices
                else None,
                "current_feed_in_price": round(resampled_feed_in[0], 4)
                if resampled_feed_in
                else None,
                "shadow_price_eur_kwh": round(result.shadow_price_eur_kwh, 4),
                "grid_kw": round(current_grid / 1000, 3),
                # Surplus the hybrid branches judged, measured independently of
                # the battery's own action (see _net_surplus_w).
                "surplus_kw": round(
                    self._net_surplus_w(current_grid, battery_state.power_kw * 1000)
                    / 1000,
                    3,
                ),
                "grid_charge_vetoed": self._grid_charge_vetoed,
                "commitment_locked": commitment_locked,
                "commitment_reason": commitment_reason,
                "charge_eff_correction": round(self.charge_eff_correction, 4),
                "charge_eff_samples": self.charge_eff_sample_count,
                "charge_eff_last_result": self.charge_eff_last_result,
                "discharge_eff_correction": round(self.discharge_eff_correction, 4),
                "discharge_eff_samples": self.discharge_eff_sample_count,
                "discharge_eff_last_result": self.discharge_eff_last_result,
            }
        )
        self._optimization_trigger_source = "unknown"

        published_power = effective_power
        if stand_down_reason:
            published_power = 0.0
        elif control_action.get("grid_limited"):
            published_power = control_action["target_power_kw"]

        # Split combined setpoint across individual batteries
        combined_setpoint_kw = control_action["target_power_kw"]  # positive=charge
        battery_setpoints = self._split_setpoint(
            combined_setpoint_kw, self._control_mode
        )
        # Which pack was asked to do what, for the calibration that scores this
        # step on the next run. The dispatcher concentrates on one battery at a
        # time, so without this the fleet plan would be credited to every pack.
        self._last_battery_setpoints = dict(battery_setpoints)
        self._record_dispatched_setpoints(battery_setpoints, dt_util.utcnow())

        # Storing a kWh also costs wear and half the price spread, as in the
        # objective of the plan.
        charge_value = battery_config.charge_efficiency * (
            result.surplus_value_eur_kwh
            - degradation_cost_per_kwh
            - max(0.0, min_spread) / 2
        )
        net_grid_power_kw = result.power_schedule_kw
        net_grid_kw = planned_net_grid_kw(
            battery_config,
            result.power_schedule_kw,
            result.soc_schedule_kwh,
            pv_forecast,
            consumption_forecast,
            step_durations_hours,
            pv_dc_forecast,
        )
        # For the effective price only: the plan itself keeps to the forecast, so
        # that it does not change each time the heat pump starts or stops.
        net_load_error_kw: float | None = None
        if not self._pv_curtailed:
            net_load_error_kw = self._net_load_nowcast.error_kw(now_utc)
            corrections_kw = self._net_load_nowcast.corrections_kw(now_utc, step_starts)
            if corrections_kw is not None:
                net_grid_kw, net_grid_power_kw = follow_net_load(
                    battery_config,
                    net_grid_kw,
                    result.power_schedule_kw,
                    result.soc_schedule_kwh,
                    pv_forecast,
                    step_durations_hours,
                    corrections_kw,
                    resampled_feed_in,
                    charge_value,
                    balances=self._control_mode != MODE_FOLLOW_SCHEDULE,
                )

        return {
            "optimization_result": result,
            "battery_state": battery_state,
            "per_battery_states": dict(self._per_battery_states),
            "control_action": control_action,
            "battery_setpoints": battery_setpoints,
            "control_mode": self._control_mode,
            "optimal_power_kw": published_power,
            "optimal_mode": ACTION_IDLE if stand_down_reason else effective_mode,
            "schedule_power_kw": result.optimal_power_kw,
            "schedule_mode": result.optimal_mode,
            "power_schedule_kw": result.power_schedule_kw,
            "mode_schedule": result.mode_schedule,
            "soc_schedule_kwh": result.soc_schedule_kwh,
            "step_durations_hours": step_durations_hours[:n_steps],
            "step_start_times_iso": step_start_times_iso[:n_steps],
            "total_cost": result.total_cost,
            "baseline_cost": result.baseline_cost,
            "savings": round(result.savings, 2),
            "shadow_price_eur_kwh": round(result.shadow_price_eur_kwh, 4),
            "raw_total_cost": result.raw_total_cost,
            "raw_savings": result.raw_savings,
            "grid_energy_share": (
                self.grid_share_tracker.grid_share
                if self.grid_share_tracker.enabled
                else None
            ),
            "current_export_credit": result.current_export_credit,
            "current_price": resampled_prices[0] if resampled_prices else 0.0,
            "current_feed_in_price": self._current_feed_in_price(resampled_feed_in),
            "price_forecast_source": price_forecast_source,
            "price_forecast_model": price_forecast_model,
            "feed_in_price_forecast_model": feed_in_price_forecast_model,
            "feed_in_price_forecast": resampled_feed_in,
            "effective_price_forecast": effective_prices(
                net_grid_kw,
                net_grid_power_kw,
                resampled_prices,
                resampled_feed_in,
                charge_value=charge_value,
                export_credit_forecast=result.export_credit_forecast,
            ),
            # What the net load was off by lately; None without measurements.
            "net_load_error_kw": net_load_error_kw,
            "price_period_starts": price_start_times[:n_steps],
            # Buy prices of today so far, for graphs that look back.
            "started_prices_today": (
                started_prices_today(price_state) if price_state is not None else {}
            ),
            # Prices from here on are estimates of the historical model.
            "estimated_prices_from": (
                price_start_times[known_steps]
                if known_steps < min(n_steps, len(price_start_times))
                else None
            ),
            "price_interval": price_interval,
            "charge_eff_correction": round(self.charge_eff_correction, 4),
            "charge_eff_samples": self.charge_eff_sample_count,
            "charge_eff_applied": self.charge_eff_applied,
            "charge_eff_last_result": self.charge_eff_last_result,
            "discharge_eff_correction": round(self.discharge_eff_correction, 4),
            "discharge_eff_samples": self.discharge_eff_sample_count,
            "discharge_eff_applied": self.discharge_eff_applied,
            "discharge_eff_last_result": self.discharge_eff_last_result,
            "battery_calibration": self.battery_calibration_report(),
            "timestamp": dt_util.utcnow(),
            "updated_at": dt_util.now().isoformat(),
        }
