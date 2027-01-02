"""Setpoints that never outlive what justified them."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    MODE_MANUAL,
    PLAN_EXPIRY_GRACE_S,
    WATCHDOG_INTERVAL_S,
    WATCHDOG_RETRY_S,
)
from .optimization_modes import ModeResolution

_LOGGER = logging.getLogger(__name__)

# Why the battery is held at 0 W although a mode or plan asks for power.
STAND_DOWN_PAUSED = "optimizer_paused"
STAND_DOWN_PLAN_EXPIRED = "plan_expired"
STAND_DOWN_NO_SOC = "soc_unavailable"
STAND_DOWN_NO_GRID = "grid_sensors_unavailable"
# These drop the plan: only a new run may command power again. The other reasons
# end by themselves, when the sensor returns.
STAND_DOWN_UNTIL_NEXT_RUN = (STAND_DOWN_PAUSED, STAND_DOWN_PLAN_EXPIRED)


class FailSafeControl(ModeResolution):
    """Commands a setpoint, or 0 W when nothing justifies one."""

    @property
    def stand_down_reason(self) -> str | None:
        """Why the battery is held at 0 W, or None in normal operation."""
        return self._stand_down_reason

    def _plan_expired(self) -> bool:
        """Whether the step being executed ended without a run replacing it."""
        return (
            self._plan_valid_until is not None
            and dt_util.utcnow()
            > self._plan_valid_until + timedelta(seconds=PLAN_EXPIRY_GRACE_S)
        )

    def _stand_down_reason_for(self, controller_mode: str) -> str | None:
        """Why ``controller_mode`` may not command power now, or None if it may.

        A setpoint may never outlive what justified it:

        - every mode needs a SoC, or the SoC limits cannot be enforced;
        - a planned charge or discharge needs an optimizer that is running and
          a step that has not ended;
        - zero-grid control needs a grid reading.
        """
        if self._soc_unknown:
            return STAND_DOWN_NO_SOC
        if controller_mode == "follow_schedule":
            if not self._optimization_enabled:
                return STAND_DOWN_PAUSED
            if self._plan_expired():
                return STAND_DOWN_PLAN_EXPIRED
        if (
            controller_mode == "zero_grid"
            and self._grid_missing_since is not None
            and (dt_util.utcnow() - self._grid_missing_since).total_seconds()
            >= self._grid_stale_limit_s()
        ):
            return STAND_DOWN_NO_GRID
        return None

    def _note_stand_down(self, reason: str | None) -> None:
        """Record the fail-safe state and log each change once."""
        if reason == self._stand_down_reason:
            return
        self._stand_down_reason = reason
        if reason in (None, STAND_DOWN_PAUSED):
            _LOGGER.info("Battery control: %s", reason or "back to normal operation")
        else:
            _LOGGER.warning("Holding the battery at 0 W: %s", reason)

    @callback
    def _stand_down_if_needed(self) -> None:
        """Publish 0 W when the setpoint now commanded lost its justification."""
        if self.data is None:
            return
        self.get_current_battery_state()  # refreshes which batteries are blind
        action = self.data.get("control_action", {})
        reason = self._stand_down_reason_for(action.get("mode", ""))
        if reason is None:
            self._keep_setpoint_within_limits()
            return
        self._note_stand_down(reason)
        if action.get("target_power_w", 0.0) != 0.0:
            self.async_set_updated_data(self._stood_down_data(self.data, reason))

    def _keep_setpoint_within_limits(self) -> None:
        """Re-check the commanded setpoint where the real-time loop cannot.

        Applies the SoC limits and the battery selection as they are now, but
        never raises the setpoint: that takes a grid reading or a new run.
        """
        action = self.data.get("control_action", {})
        target_w = action.get("target_power_w", 0.0)
        if target_w == 0.0:
            return
        if action.get("mode") in ("follow_schedule", "manual"):
            state = self.get_current_battery_state()
            limited_w = self.zero_grid_controller.calculate_battery_setpoint(
                0.0, state.soc_kwh, target_w, action["mode"]
            )
            grid_w = self._get_realtime_grid_w()
            cap_w = self.battery_config.max_grid_power_kw * 1000
            over_cap = grid_w is not None and 0 < cap_w < abs(grid_w)
            if (
                limited_w == target_w
                and not over_cap
                and not self._excluded_battery_commanded()
            ):
                return  # and leave the split over the batteries alone
            new_data = self._data_with_action(self.data, action["mode"], target_w)
            new_data["optimal_mode"] = self.data.get("optimal_mode")
        elif self._excluded_battery_commanded():
            setpoints = self._split_setpoint(target_w / 1000, self._control_mode)
            self._record_dispatched_setpoints(setpoints, dt_util.utcnow())
            new_data = {**self.data, "battery_setpoints": setpoints}
        else:
            return
        self.async_set_updated_data(new_data)

    def _excluded_battery_commanded(self) -> bool:
        """Whether a battery without a usable SoC still has a setpoint."""
        setpoints = self.data.get("battery_setpoints") or {}
        return any(setpoints.get(sid) for sid in self._dispatcher.excluded)

    @callback
    def _handle_watchdog(self, now: datetime) -> None:
        """Replace a plan that ran out, and stand down when that fails.

        Runs next to the real-time loop, which is absent without grid sensors
        and returns early without a grid reading. The coordinator's own refresh
        interval cannot do this: every setpoint the loop publishes restarts it.
        """
        now_utc = dt_util.utcnow()
        if (
            self._optimization_enabled
            and self._plan_valid_until is not None
            and now_utc
            > self._plan_valid_until + timedelta(seconds=WATCHDOG_INTERVAL_S)
            and (
                self._watchdog_refresh_at is None
                or now_utc - self._watchdog_refresh_at
                >= timedelta(seconds=WATCHDOG_RETRY_S)
            )
        ):
            self._watchdog_refresh_at = now_utc
            self._optimization_trigger_source = "plan_expired"
            self.hass.async_create_task(self.async_request_refresh())
        self._stand_down_if_needed()

    def _limit_to_grid_connection(
        self, action: dict[str, Any], current_grid_w: float, previous_target_w: float
    ) -> None:
        """Trim a setpoint that would push the grid connection over its cap.

        The DP plans within the cap using forecasts; the house does not have to
        follow them. Only reduces the setpoint: it never starts a discharge to
        shave a peak the house causes on its own.

        Works from the previous setpoint and the headroom left on the meter,
        like zero-grid control does, and in the real-time loop with the same
        gain: a meter that lags the setpoint by a tick would otherwise make the
        limit oscillate around the cap.
        """
        cap_w = self.battery_config.max_grid_power_kw * 1000
        if cap_w <= 0 or action["target_power_w"] == 0:
            return
        target_w = action["target_power_w"]
        gain = (
            self.zero_grid_controller.config.loop_gain
            if self._realtime_control_enabled
            else 1.0  # minutes between runs: the meter has long settled
        )
        if target_w > 0:
            limit_w = previous_target_w + gain * (cap_w - current_grid_w)
            limited_w = min(target_w, max(0.0, limit_w))
        else:
            limit_w = previous_target_w - gain * (cap_w + current_grid_w)
            limited_w = max(target_w, min(0.0, limit_w))
        if limited_w == target_w:
            return
        _LOGGER.debug(
            "Grid connection cap %.0f W: setpoint %.0f W -> %.0f W (grid %.0f W)",
            cap_w,
            target_w,
            limited_w,
            current_grid_w,
        )
        action["grid_limited"] = True
        action["target_power_w"] = limited_w
        action["target_power_kw"] = limited_w / 1000
        if abs(limited_w) <= self.zero_grid_controller.config.deadband_w:
            action["action_mode"] = ACTION_IDLE
        self.zero_grid_controller.reset_setpoint(limited_w)

    @property
    def _realtime_loop_corrects(self) -> bool:
        """Whether the real-time loop is keeping the zero_grid setpoint right.

        Every correction takes half of the error off. An optimizer run next to a
        real-time tick would take the other half off the same reading, before the
        battery and the meter show the first correction. So while the loop runs,
        it is the only one that corrects. A loop that missed a tick, or that has
        not corrected yet, leaves the correction to the run.
        """
        if self._zero_grid_corrected_at is None:
            return False
        age = dt_util.utcnow() - self._zero_grid_corrected_at
        limit_s = 1.5 * self.zero_grid_controller.config.response_time_s
        return timedelta(0) <= age < timedelta(seconds=limit_s)

    def _control_action(
        self,
        *,
        grid_is_live: bool = False,
        hold_zero_grid: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Ask the zero-grid controller for a setpoint, with the live tuning.

        The only way the coordinator calls get_control_action. The number
        entities write the deadband and offset without a reload, and the
        controller used to keep the value it was created with; syncing them here
        rather than at each call site means a new caller cannot forget them.

        ``grid_is_live`` says that ``current_grid_w`` was measured, which is
        what the grid connection cap needs to be enforced. Without it there is
        no offset either: the caller passes 0 W to hold the setpoint.

        ``hold_zero_grid`` keeps a zero_grid setpoint as it is. The SoC limits
        and the grid connection cap still apply.
        """
        self.zero_grid_controller.config.deadband_w = self._hybrid_deadband_w()
        self.zero_grid_controller.config.offset_w = (
            self._zero_grid_offset_w()
            if grid_is_live and self._zero_grid_offset_applies
            else 0.0
        )
        previous_target_w = self.zero_grid_controller.last_target_w
        if kwargs["mode"] != "zero_grid":
            # The next zero_grid step starts from a setpoint that was never
            # corrected, so there is nothing worth holding.
            self._zero_grid_corrected_at = None
        if hold_zero_grid and kwargs["mode"] == "zero_grid":
            # Exactly on target: no error to correct.
            on_target_w = self.zero_grid_controller.config.offset_w
            action = self.zero_grid_controller.get_control_action(
                **{**kwargs, "current_grid_w": on_target_w}
            )
            action["current_grid_w"] = kwargs["current_grid_w"]
        else:
            action = self.zero_grid_controller.get_control_action(**kwargs)
        if grid_is_live:
            self._limit_to_grid_connection(
                action, kwargs["current_grid_w"], previous_target_w
            )
        return action

    def _paused_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """Cached data with any planned charge/discharge stood down.

        While the optimizer is paused its plan is no longer refreshed, so the
        cached first step must not stay commanded. The real-time loop already
        stands it down every tick, but without that loop (no grid power
        sensors, or zero-grid control switched off) the cached control action
        was republished unchanged for as long as the switch stayed off.
        """
        if self._control_mode == MODE_MANUAL:
            return self._manual_data(data)
        if self._effective_mode not in (
            ACTION_CHARGING,
            ACTION_DISCHARGING,
        ) and not self._commands_left_manual_mode(data):
            return data
        self._note_stand_down(STAND_DOWN_PAUSED)
        return self._stood_down_data(data, STAND_DOWN_PAUSED)

    def _manual_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """Coordinator data with the manual setpoint, which needs no plan."""
        self.get_current_battery_state()  # refreshes which batteries are blind
        if self._soc_unknown:
            self._note_stand_down(STAND_DOWN_NO_SOC)
            return self._stood_down_data(data, STAND_DOWN_NO_SOC)
        self._note_stand_down(None)
        return self._data_with_action(data, "manual", self._get_manual_setpoint_w())

    def _commands_left_manual_mode(self, data: dict[str, Any]) -> bool:
        """Whether a manual setpoint is still commanded after leaving that mode."""
        action = data.get("control_action", {})
        return (
            self._control_mode != MODE_MANUAL
            and action.get("mode") == "manual"
            and action.get("target_power_w", 0.0) != 0.0
        )

    def _stood_down_data(self, data: dict[str, Any], reason: str) -> dict[str, Any]:
        """Coordinator data with the battery commanded to 0 W."""
        if reason in STAND_DOWN_UNTIL_NEXT_RUN:
            self._effective_mode = ACTION_IDLE
            self._effective_power = 0.0
            self._controller_schedule_w = 0.0
        return self._data_with_action(data, ACTION_IDLE, 0.0)

    def _data_with_action(
        self, data: dict[str, Any], mode: str, setpoint_w: float
    ) -> dict[str, Any]:
        """Coordinator data with the control action replaced, without a new run."""
        battery_state = self.get_current_battery_state()
        grid_w = self._get_realtime_grid_w()
        control_action = self._control_action(
            grid_is_live=grid_w is not None,
            current_grid_w=float(
                data.get("control_action", {}).get("current_grid_w", 0.0)
                if grid_w is None
                else grid_w
            ),
            current_soc_kwh=battery_state.soc_kwh,
            current_battery_w=battery_state.power_kw * 1000,
            dp_schedule_w=setpoint_w,
            mode=mode,
        )
        target_kw = control_action["target_power_kw"]
        battery_setpoints = self._split_setpoint(target_kw, self._control_mode)
        self._last_battery_setpoints = dict(battery_setpoints)
        self._record_dispatched_setpoints(battery_setpoints, dt_util.utcnow())
        return {
            **data,
            "control_action": control_action,
            "battery_state": battery_state,
            "per_battery_states": dict(self._per_battery_states),
            "battery_setpoints": battery_setpoints,
            "control_mode": self._control_mode,
            "optimal_power_kw": target_kw,
            "optimal_mode": mode,
            "updated_at": dt_util.now().isoformat(),
        }
