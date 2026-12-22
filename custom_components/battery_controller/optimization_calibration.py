"""Efficiency calibration: score each step's plan against the measurement."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util

from .battery_model import BatteryConfig
from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    CONF_BATTERY_ENERGY_CHARGED_SENSOR,
    CONF_BATTERY_ENERGY_DISCHARGED_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_NAME,
    CONF_PV_DC_COUPLED,
    CONF_TIME_STEP_MINUTES,
    DEFAULT_TIME_STEP_MINUTES,
)
from .efficiency_calibration import (
    CALIBRATION_APPLY_THRESHOLD,
    CALIBRATION_DC_COUPLED,
    CALIBRATION_DELTA_TOO_SMALL,
    CALIBRATION_DERATING,
    CALIBRATION_NO_PLAN,
    CALIBRATION_NO_RESULT,
    CALIBRATION_NO_SOC_SOURCE,
    CALIBRATION_NOT_DISPATCHED,
    CALIBRATION_PLAN_NOT_EXECUTED,
    CALIBRATION_SAMPLED,
    CALIBRATION_STEP_INCOMPLETE,
    CHARGE_CALIBRATION,
    DISCHARGE_CALIBRATION,
    BatteryCalibration,
    CalibrationSpec,
    DirectionCalibration,
    aggregate_correction,
    aggregate_last_result,
    counter_delta_kwh,
    min_planned_delta_kwh,
)
from .efficiency_curve import interpolate_efficiency
from .helpers import (
    battery_energy_sensor_ids,
    usable_state,
)
from .optimization_fleet import FleetReadings

_LOGGER = logging.getLogger(__name__)

# Energy commanded in the opposite direction within a scored step, as a
# fraction of the direction being scored, above which the step is not sampled.
_MIXED_STEP_TOLERANCE = 0.02


class CalibrationScoring(FleetReadings):
    """Learns how much energy a planned step really moves, per battery."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Add the calibration state to the coordinator's."""
        super().__init__(*args, **kwargs)

        # Efficiency calibration, one per direction per battery: a rolling
        # window of (actual_delta / planned_delta) samples collected on steps
        # that planned that direction for that pack. The smoothed correction
        # scales the DP's SoC transition for that direction only — never the
        # economic cost model — so a charging-speed problem is not
        # double-counted as extra energy cost. Only non-DC-coupled systems are
        # sampled, to avoid confounding with passive PV. The DP plans one fleet
        # SoC, so it is handed the capacity-weighted aggregate of these.
        # See efficiency_calibration.py.
        self._battery_calibrations: dict[str, BatteryCalibration] = {
            sid: self._build_battery_calibration(sid, data)
            for sid, data in self._battery_subentries
        }

        # Cumulative throughput counters per battery as they stood when
        # _last_result was planned, and the SoC each pack held at that moment.
        # The difference against the next read is the energy that battery
        # actually moved over the step — a far finer measurement than the SoC
        # delta, which on a whole-percent sensor quantises at capacity/100
        # (0.1 kWh on a 10 kWh pack).
        self._energy_counter_snapshot: dict[str, dict[str, float | None]] = {}
        self._soc_snapshot_kwh: dict[str, float] = {}
        self._soc_snapshot_time: datetime | None = None
        # Commanded energy per battery since the current step baseline, built
        # from every setpoint actually dispatched (full runs and real-time
        # ticks alike), so a power change inside a step is scored segment by
        # segment instead of crediting the last setpoint with the whole step.
        self._active_setpoints: dict[str, float] = {}
        self._active_since: datetime | None = None
        self._commanded: dict[str, dict[str, float]] = {}
        self._commanded_since: datetime | None = None

    def _build_battery_calibration(
        self, subentry_id: str, data: dict[str, Any]
    ) -> BatteryCalibration:
        """Create one battery's two calibrations, with their own storage keys.

        ``legacy_store`` points at the fleet-wide key these used to share, so a
        system that has already learned something keeps it as a starting point
        instead of restarting from nominal. See DirectionCalibration.async_load.
        """
        entry_id = self.config.get("entry_id", "unknown")
        label = str(data.get(CONF_NAME) or subentry_id)

        def _for(spec: CalibrationSpec) -> DirectionCalibration:
            return DirectionCalibration(
                spec=spec,
                store=storage.Store(
                    self.hass,
                    1,
                    f"battery_controller_{entry_id}_{subentry_id}_{spec.name}_eff",
                ),
                label=label,
                legacy_store=storage.Store(
                    self.hass, 1, f"battery_controller_{entry_id}_{spec.name}_eff"
                ),
            )

        return BatteryCalibration(
            subentry_id=subentry_id,
            charge=_for(CHARGE_CALIBRATION),
            discharge=_for(DISCHARGE_CALIBRATION),
        )

    @property
    def battery_calibrations(self) -> dict[str, BatteryCalibration]:
        """Per-battery efficiency calibration, keyed by subentry id."""
        return self._battery_calibrations

    def battery_calibration_state(
        self, subentry_id: str, action: str
    ) -> tuple[float, int, bool, str]:
        """One battery's (correction, samples, applied, last_result).

        The entity-facing view. ``applied`` is per battery here — whether this
        pack's own measurement is far enough from nominal to matter — while the
        fleet sensors report whether the aggregate changes the DP's plan.
        """
        calibration = self._battery_calibrations.get(subentry_id)
        if calibration is None:
            return (1.0, 0, False, CALIBRATION_NO_RESULT)
        direction = calibration.for_action(action)
        return (
            direction.correction,
            direction.sample_count,
            direction.applied,
            direction.last_result,
        )

    def battery_dispatch_fidelity(
        self, subentry_id: str, action: str
    ) -> tuple[float | None, int]:
        """One battery's (measured/commanded throughput, samples) for a direction.

        None until the energy counters have measured a dispatched step. Reported
        rather than applied: it says whether the device followed its setpoint,
        which the correction cannot — see DirectionCalibration.record_dispatch.
        """
        calibration = self._battery_calibrations.get(subentry_id)
        if calibration is None:
            return (None, 0)
        direction = calibration.for_action(action)
        return (direction.dispatch_fidelity, direction.dispatch_sample_count)

    def dispatch_fidelity(self, action: str) -> tuple[float | None, int]:
        """The fleet's dispatch fidelity for one direction.

        A plain mean over the batteries that have measured something: unlike the
        correction this never reaches the DP, so there is no single figure it has
        to be faithful to — it only has to make a device that stopped following
        its setpoint visible.
        """
        measured = [
            (cal.dispatch_fidelity, cal.dispatch_sample_count)
            for cal in self._direction_calibrations(action)
            if cal.dispatch_fidelity is not None
        ]
        if not measured:
            return (None, 0)
        total = sum(value for value, _n in measured if value is not None)
        return (total / len(measured), sum(n for _v, n in measured))

    def battery_calibration_report(self) -> dict[str, dict[str, Any]]:
        """Every battery's calibration, for diagnostics."""
        report: dict[str, dict[str, Any]] = {}
        for sid, data in self._battery_subentries:
            calibration = self._battery_calibrations.get(sid)
            if calibration is None:
                continue
            entry: dict[str, Any] = {"name": data.get(CONF_NAME) or sid}
            for direction in calibration.both():
                fidelity = direction.dispatch_fidelity
                entry[direction.spec.name] = {
                    "correction": round(direction.correction, 4),
                    "samples": direction.sample_count,
                    "applied": direction.applied,
                    "last_result": direction.last_result,
                    "dispatch_fidelity": (
                        round(fidelity, 4) if fidelity is not None else None
                    ),
                    "dispatch_samples": direction.dispatch_sample_count,
                }
            report[sid] = entry
        return report

    def _direction_calibrations(self, action: str) -> list[DirectionCalibration]:
        """One direction's calibration for every battery, in configured order."""
        return [
            self._battery_calibrations[sid].for_action(action)
            for sid, _ in self._battery_subentries
            if sid in self._battery_calibrations
        ]

    def _aggregate_correction(self, action: str) -> float:
        """The fleet correction the DP plans with, for one direction."""
        capacity = {
            sid: cfg.capacity_kwh for sid, cfg in self._individual_battery_configs
        }
        weighted: list[tuple[float, float]] = []
        for sid, _ in self._battery_subentries:
            calibration = self._battery_calibrations.get(sid)
            if calibration is None:
                continue
            direction = calibration.for_action(action)
            # A pack that has never sampled carries no evidence, so it gets no
            # weight rather than a nominal 1.0 that would dilute its sibling.
            weight = capacity.get(sid, 0.0) if direction.sample_count else 0.0
            weighted.append((direction.correction, weight))
        return aggregate_correction(weighted)

    @property
    def charge_eff_correction(self) -> float:
        """Learned multiplier on the charge-side SoC transition (1.0 = nominal).

        The fleet figure the DP plans with: the capacity-weighted aggregate of
        the per-battery corrections. Already published in ``data`` and in
        diagnostics; exposed here so the current value can be read without a
        completed run, the same way control_mode and optimization_enabled are.
        """
        return self._aggregate_correction(ACTION_CHARGING)

    @property
    def charge_eff_sample_count(self) -> int:
        """Observations behind charge_eff_correction, across all batteries."""
        return sum(
            cal.sample_count for cal in self._direction_calibrations(ACTION_CHARGING)
        )

    @property
    def discharge_eff_correction(self) -> float:
        """Learned multiplier on the discharge-side SoC transition."""
        return self._aggregate_correction(ACTION_DISCHARGING)

    @property
    def discharge_eff_sample_count(self) -> int:
        """Observations behind discharge_eff_correction, across all batteries."""
        return sum(
            cal.sample_count for cal in self._direction_calibrations(ACTION_DISCHARGING)
        )

    @property
    def charge_eff_applied(self) -> bool:
        """Whether the charge correction currently changes the DP's plan.

        The aggregate is only handed to the optimizer below 0.995: a value at or
        above that is within measurement noise of nominal and is stored but
        never applied. Same gate as curve_override(). Judged on the
        aggregate, because that is what the DP is given — a single derated pack
        can be applied on its own sensor and still leave the fleet at nominal.
        """
        return self.charge_eff_correction < CALIBRATION_APPLY_THRESHOLD

    @property
    def discharge_eff_applied(self) -> bool:
        """Whether the discharge correction currently changes the DP's plan."""
        return self.discharge_eff_correction < CALIBRATION_APPLY_THRESHOLD

    @property
    def charge_eff_last_result(self) -> str:
        """What the last charge-calibration attempt did, and why."""
        return aggregate_last_result(
            cal.last_result for cal in self._direction_calibrations(ACTION_CHARGING)
        )

    @property
    def discharge_eff_last_result(self) -> str:
        """What the last discharge-calibration attempt did, and why."""
        return aggregate_last_result(
            cal.last_result for cal in self._direction_calibrations(ACTION_DISCHARGING)
        )

    async def _async_load_charge_eff_calibration(self) -> None:
        """Load every battery's persisted charge calibration from storage."""
        await asyncio.gather(
            *(cal.async_load() for cal in self._direction_calibrations(ACTION_CHARGING))
        )

    async def _async_save_charge_eff_calibration(self) -> None:
        """Persist every battery's charge calibration to storage."""
        await asyncio.gather(
            *(cal.async_save() for cal in self._direction_calibrations(ACTION_CHARGING))
        )

    async def async_reset_charge_eff_calibration(self) -> None:
        """Reset every battery's charge calibration to the nominal state."""
        await asyncio.gather(
            *(
                cal.async_reset()
                for cal in self._direction_calibrations(ACTION_CHARGING)
            )
        )

    async def _async_load_discharge_eff_calibration(self) -> None:
        """Load every battery's persisted discharge calibration from storage."""
        await asyncio.gather(
            *(
                cal.async_load()
                for cal in self._direction_calibrations(ACTION_DISCHARGING)
            )
        )

    async def _async_save_discharge_eff_calibration(self) -> None:
        """Persist every battery's discharge calibration to storage."""
        await asyncio.gather(
            *(
                cal.async_save()
                for cal in self._direction_calibrations(ACTION_DISCHARGING)
            )
        )

    async def async_reset_discharge_eff_calibration(self) -> None:
        """Reset every battery's discharge calibration to the nominal state."""
        await asyncio.gather(
            *(
                cal.async_reset()
                for cal in self._direction_calibrations(ACTION_DISCHARGING)
            )
        )

    def _read_counter_kwh(self, sensor_id: str) -> float | None:
        """Read one cumulative energy counter, in kWh."""
        state = usable_state(self.hass, sensor_id)
        if state is None:
            return None
        try:
            value = float(state.state)
        except (ValueError, TypeError):
            return None
        unit = str(state.attributes.get("unit_of_measurement") or "kWh")
        if unit == "Wh":
            return value / 1000.0
        if unit == "MWh":
            return value * 1000.0
        if unit != "kWh":
            self._warn_unit_once(sensor_id, unit, "treating value as kWh")
        return value

    def _read_energy_total_kwh(self, conf_key: str) -> float | None:
        """Sum the configured cumulative energy counters, in kWh.

        Returns None when no counter is configured or any of them is
        unavailable: a partial sum would look like a jump backwards on the next
        read and poison the delta.
        """
        sensor_ids = battery_energy_sensor_ids(self._battery_subentries, conf_key)
        if not sensor_ids:
            return None
        total = 0.0
        for sensor_id in sensor_ids:
            value = self._read_counter_kwh(sensor_id)
            if value is None:
                return None
            total += value
        return total

    def _read_energy_totals(self) -> dict[str, dict[str, float | None]]:
        """Read every battery's throughput counters at one instant.

        Keyed by subentry, because a fleet sum cannot say which pack moved the
        energy — and with the dispatcher concentrating on one battery at a time,
        that is exactly the question the calibration asks.
        """
        return {
            sid: {
                "charged": self._read_counter_kwh(
                    data.get(CONF_BATTERY_ENERGY_CHARGED_SENSOR) or ""
                )
                if data.get(CONF_BATTERY_ENERGY_CHARGED_SENSOR)
                else None,
                "discharged": self._read_counter_kwh(
                    data.get(CONF_BATTERY_ENERGY_DISCHARGED_SENSOR) or ""
                )
                if data.get(CONF_BATTERY_ENERGY_DISCHARGED_SENSOR)
                else None,
            }
            for sid, data in self._battery_subentries
        }

    def _battery_soc_quantum_kwh(
        self, data: dict[str, Any], cfg: BatteryConfig
    ) -> float:
        """Resolution of one battery's SoC measurement, in kWh.

        Derived from the decimals the SoC sensor actually reports: a state of
        "47" is whole-percent, "47.3" is ten times finer. Returns 0.0 when
        nothing can be determined, which leaves the caller on its fixed floor.
        """
        sensor_id = data.get(CONF_BATTERY_SOC_SENSOR)
        if not sensor_id:
            return 0.0
        state = usable_state(self.hass, sensor_id)
        if state is None:
            return 0.0
        raw = state.state.strip()
        decimals = len(raw.split(".", 1)[1]) if "." in raw else 0
        step = 10.0**-decimals
        unit = str(state.attributes.get("unit_of_measurement") or "%")
        if unit == "kWh":
            return step
        if unit == "Wh":
            return step / 1000.0
        # percent (or unitless, which is treated as percent elsewhere)
        return step / 100.0 * cfg.capacity_kwh

    def _soc_quantum_kwh(self) -> float:
        """Estimate the resolution of the aggregated SoC measurement, in kWh.

        Summed across packs because the aggregate SoC is a sum and the
        individual quantisation errors can align.
        """
        return sum(
            self._battery_soc_quantum_kwh(data, cfg)
            for (_sid, cfg), (_sid2, data) in zip(
                self._individual_battery_configs, self._battery_subentries
            )
        )

    def _previous_step_complete(self) -> bool:
        """Return whether the previously planned first step has elapsed.

        Charge-efficiency calibration compares the current SoC against the
        previous optimizer run's first planned charging step. That comparison is
        only valid once the entire scheduled step has finished; otherwise we
        would compare a partial real-world step against a full-step plan and
        systematically underestimate efficiency.

        If timing metadata is unavailable or unparsable, fall back to the
        previous behaviour and allow calibration rather than silently disabling
        it.
        """
        if not isinstance(self.data, dict):
            return True

        step_start_times = self.data.get("step_start_times_iso")
        step_durations = self.data.get("step_durations_hours")
        if not step_start_times or not step_durations:
            return True

        step_start_raw = step_start_times[0]
        if isinstance(step_start_raw, str):
            step_start = dt_util.parse_datetime(step_start_raw)
        elif isinstance(step_start_raw, datetime):
            step_start = step_start_raw
        else:
            return True

        if step_start is None:
            return True

        try:
            step_duration_hours = float(step_durations[0])
        except (TypeError, ValueError, IndexError):
            return True

        step_end_utc = dt_util.as_utc(step_start) + timedelta(hours=step_duration_hours)
        return bool(dt_util.utcnow() >= step_end_utc)

    def _planned_first_step_was_executed(self, planned_action: str) -> bool:
        """Return whether the previous run's planned first step was commanded as-is.

        The DP plan is not always what gets executed: hybrid mode can resolve a
        planned charge/discharge to zero_grid, and zero_grid/manual control modes
        ignore the schedule entirely. Efficiency calibration must only sample steps
        where the correct direction was sent to the controller — otherwise the actual
        SoC delta reflects the mode resolution, not battery efficiency.

        The commitment filter may lock a different power level within the same price
        period, but the direction is unchanged and the per-battery planned_delta
        already uses the committed setpoint from _last_battery_setpoints, so a power
        mismatch here does not invalidate the measurement.
        """
        if self._effective_mode != planned_action:
            return False
        if self._last_result is None:
            return False
        return True

    def _fleet_calibration_block(self, action: str) -> str | None:
        """Why no battery can be sampled for ``action`` this run, if any.

        These conditions are properties of the plan and of the system as a
        whole, so they are answered once rather than per battery.
        """
        result = self._last_result
        if result is None:
            return CALIBRATION_NO_RESULT
        if len(result.mode_schedule) < 1 or len(result.soc_schedule_kwh) < 2:
            return CALIBRATION_NO_RESULT
        if result.mode_schedule[0] != action:
            return CALIBRATION_NO_PLAN
        # Only sample when the plan was actually commanded; mode resolution
        # (hybrid → zero_grid, commitment filter, zero_grid/manual control)
        # would otherwise drag the correction towards the 0.5 clip floor.
        if not self._planned_first_step_was_executed(action):
            return CALIBRATION_PLAN_NOT_EXECUTED
        if not self._previous_step_complete():
            return CALIBRATION_STEP_INCOMPLETE
        if self.config.get(CONF_PV_DC_COUPLED, False):
            return CALIBRATION_DC_COUPLED
        return None

    def _previous_step_hours(self) -> float:
        """Length of the step being scored, in hours.

        Normally returns the first-step duration from the last published run.
        When a mid-period correction run has overwritten self.data with a shorter
        partial step, the SoC snapshot age gives the correct measurement window
        instead: the snapshot is taken once per price step, so the elapsed time
        since the last snapshot equals the full step that the measurement covers.

        Example: optimizer runs every 7.5 min within a 15-min price period.
        At t=7.5 the mid-period run writes step_durations[0]=0.125 h. At t=15
        _previous_step_complete fires and calibration runs. data_hours=0.125 h,
        but the snapshot is 15 min old (0.25 h). Using 0.125 h would halve the
        planned_delta and push it below the step_too_small_to_measure threshold
        even though the actual measurement window is a full price step.

        The snapshot age is only preferred when it exceeds the data-derived value,
        so tests and startup cases that have no snapshot still work correctly.
        """
        data_hours: float | None = None
        if isinstance(self.data, dict):
            durations = self.data.get("step_durations_hours")
            if durations:
                try:
                    data_hours = float(durations[0])
                except (TypeError, ValueError, IndexError):
                    pass

        if self._soc_snapshot_time is not None and data_hours is not None:
            elapsed = (
                dt_util.utcnow() - self._soc_snapshot_time
            ).total_seconds() / 3600
            if elapsed > data_hours:
                return elapsed

        if data_hours is not None:
            return data_hours
        return (
            float(self.config.get(CONF_TIME_STEP_MINUTES, DEFAULT_TIME_STEP_MINUTES))
            / 60.0
        )

    def _refresh_step_baseline(
        self,
        now_utc: datetime,
        price_interval: float,
        energy_totals_now: dict[str, dict[str, float | None]] | None,
    ) -> None:
        """Snapshot each pack's SoC and energy counters at the start of a step.

        The next scoring run measures throughput against this baseline, so it
        is only refreshed once per price step: a mid-period correction run
        must not reset it, or the measured delta covers only the part of the
        step since that run while the commanded energy covers all of it.

        The counters and the SoC share one baseline for that reason. The
        counters used to be refreshed on every run, so with the mid-period run
        at half the price interval they only saw the second half of each step
        and the published dispatch fidelity sat at ~0.5 on a pack that was
        following its setpoint exactly.
        """
        step_seconds = price_interval * 60
        snapshot_age = (
            (now_utc - self._soc_snapshot_time).total_seconds()
            if self._soc_snapshot_time is not None
            else float("inf")
        )
        if snapshot_age < step_seconds * 0.9:
            return
        self._energy_counter_snapshot = energy_totals_now or {}
        self._soc_snapshot_kwh = {
            sid: state.soc_kwh for sid, state in self._per_battery_states.items()
        }
        self._soc_snapshot_time = now_utc
        self._accumulate_commanded(now_utc)
        self._commanded = {}
        self._commanded_since = now_utc

    @staticmethod
    def _battery_efficiency(cfg: BatteryConfig, action: str, power_kw: float) -> float:
        """This pack's own efficiency for ``action`` at ``power_kw``."""
        if action == ACTION_CHARGING:
            curve, scalar = cfg.charge_efficiency_curve_parsed, cfg.charge_efficiency
        else:
            curve = cfg.discharge_efficiency_curve_parsed
            scalar = cfg.discharge_efficiency
        return interpolate_efficiency(curve, power_kw) if curve else float(scalar)

    def _accumulate_commanded(self, now: datetime) -> None:
        """Credit the setpoints in force since the last call to the step totals.

        Per battery and direction this keeps the commanded AC energy and the
        SoC change that energy should have produced at that pack's efficiency
        for that power, so a step that ran at two power levels is planned as
        the sum of both instead of the last one held for the whole step.
        """
        since, self._active_since = self._active_since, now
        if since is None:
            return
        hours = (now - since).total_seconds() / 3600
        if hours <= 0:
            return
        for sid, cfg in self._individual_battery_configs:
            setpoint_kw = self._active_setpoints.get(sid, 0.0)
            if abs(setpoint_kw) < 1e-6:
                continue
            action = ACTION_CHARGING if setpoint_kw > 0 else ACTION_DISCHARGING
            energy_kwh = abs(setpoint_kw) * hours
            efficiency = self._battery_efficiency(cfg, action, abs(setpoint_kw))
            if efficiency <= 0:
                continue
            totals = self._commanded.setdefault(sid, {})
            totals[action] = totals.get(action, 0.0) + energy_kwh
            totals[f"{action}_soc"] = totals.get(f"{action}_soc", 0.0) + (
                energy_kwh * efficiency
                if action == ACTION_CHARGING
                else energy_kwh / efficiency
            )

    def _record_dispatched_setpoints(
        self, setpoints: dict[str, float], now: datetime
    ) -> None:
        """Close the running segment and start one at the new setpoints."""
        self._accumulate_commanded(now)
        self._active_setpoints = dict(setpoints)

    def _step_commanded(self, subentry_id: str) -> dict[str, float] | None:
        """Commanded totals for the step being scored, if they cover all of it.

        None when accumulation did not start together with the current
        baseline (startup, or state set up without it); the caller then falls
        back to the last setpoint held for the whole step.
        """
        if (
            self._commanded_since is None
            or self._commanded_since != self._soc_snapshot_time
        ):
            return None
        return self._commanded.get(subentry_id, {})

    def _planned_battery_delta_kwh(
        self, spec: CalibrationSpec, setpoint_kw: float, cfg: BatteryConfig
    ) -> float:
        """SoC change this battery was expected to make over the step, in kWh.

        Derived from the setpoint the dispatcher actually gave this pack and
        this pack's own efficiency curve at that power — not from the fleet SoC
        schedule. The dispatcher concentrates a setpoint on one battery at a
        time, so the fleet plan says nothing about what any single pack was
        asked to do, and the curves are power-dependent, so a battery running at
        1.2 kW is not modelled by the fleet's 2.4 kW point.
        """
        energy_kwh = abs(setpoint_kw) * self._previous_step_hours()
        efficiency = self._battery_efficiency(cfg, spec.action, abs(setpoint_kw))
        if efficiency <= 0:
            return 0.0
        # Charging puts less into the pack than it draws; discharging takes more
        # out of the pack than it delivers.
        return (
            energy_kwh * efficiency
            if spec.action == ACTION_CHARGING
            else energy_kwh / efficiency
        )

    def _update_eff_calibration(
        self,
        spec: CalibrationSpec,
        energy_totals_now: dict[str, dict[str, float | None]] | None,
    ) -> None:
        """Score the previous plan against reality, per battery, and fold it in.

        This method decides *eligibility* and records why on each battery's
        calibration; DirectionCalibration.record does the arithmetic and the
        persistence.

        Both directions ask the same question: did this battery move as much
        energy within the step as the plan assumed? A sample is only taken when:
        - The previous optimizer step planned this direction actively
        - The planned step was actually commanded unchanged (no hybrid/zero_grid
          override, no commitment-filter power lock)
        - The full planned step has elapsed
        - DC-coupled PV is not active: passive PV charging inflates the measured
          charge delta and offsets the measured discharge delta
        - The dispatcher gave *this* battery a setpoint in this direction. A
          pack that sat idle while its sibling did the work has nothing to say
          about its own efficiency, and attributing the sibling's throughput to
          it is what a single fleet-wide ratio used to do.
        - The planned delta is large enough to be measurable at the resolution
          of whatever measured it (energy counter or SoC sensor)
        - The step does not cross that battery's derating threshold. The plan
          holds full power for the whole step while the inverter throttles once
          the threshold is passed mid-step, so the ratio would reflect the
          derating rather than an efficiency loss.

        Each battery's correction is the mean of its last CALIBRATION_WINDOW
        ratios, clamped for use; the DP is handed their capacity-weighted
        aggregate. It scales the SoC transition for this direction only; the
        economic cost model is untouched.

        When no sample is taken, ``last_result`` names the reason. Several of
        those reasons are permanent for a given setup (a DC-coupled system never
        samples at all, and a control mode that does not execute the DP plan
        never will either), so the reason is published rather than leaving the
        user with a sample count stuck at zero.
        """
        blocked = self._fleet_calibration_block(spec.action)
        if blocked is not None:
            for calibration in self._direction_calibrations(spec.action):
                calibration.last_result = blocked
            return

        for (sid, cfg), (_sid, data) in zip(
            self._individual_battery_configs, self._battery_subentries
        ):
            battery = self._battery_calibrations.get(sid)
            if battery is None:
                continue
            self._update_battery_eff_calibration(
                battery.for_action(spec.action),
                sid,
                cfg,
                data,
                (energy_totals_now or {}).get(sid),
            )

    def _update_battery_eff_calibration(
        self,
        calibration: DirectionCalibration,
        subentry_id: str,
        cfg: BatteryConfig,
        data: dict[str, Any],
        counters_now: dict[str, float | None] | None,
    ) -> None:
        """Fold one battery's outcome for one direction into its correction."""
        spec = calibration.spec
        commanded = self._step_commanded(subentry_id)
        if commanded is not None:
            commanded_kwh = commanded.get(spec.action, 0.0)
            opposite = (
                ACTION_DISCHARGING
                if spec.action == ACTION_CHARGING
                else ACTION_CHARGING
            )
            if commanded_kwh <= 0:
                calibration.last_result = CALIBRATION_NOT_DISPATCHED
                return
            if commanded.get(opposite, 0.0) > _MIXED_STEP_TOLERANCE * commanded_kwh:
                # The pack ran both ways within the step; its net SoC change
                # says nothing about either direction's efficiency.
                calibration.last_result = CALIBRATION_PLAN_NOT_EXECUTED
                return
            planned_delta = commanded.get(f"{spec.action}_soc", 0.0)
        else:
            setpoint_kw = self._last_battery_setpoints.get(subentry_id, 0.0)
            # Setpoints are positive for charge, negative for discharge.
            dispatched = (
                setpoint_kw > 0 if spec.action == ACTION_CHARGING else setpoint_kw < 0
            )
            if not dispatched:
                calibration.last_result = CALIBRATION_NOT_DISPATCHED
                return
            commanded_kwh = abs(setpoint_kw) * self._previous_step_hours()
            planned_delta = self._planned_battery_delta_kwh(spec, setpoint_kw, cfg)
        prev_soc = self._soc_snapshot_kwh.get(subentry_id)
        planned_next_soc: float | None = None
        if prev_soc is not None:
            planned_next_soc = (
                prev_soc + planned_delta
                if spec.action == ACTION_CHARGING
                else prev_soc - planned_delta
            )

        # The energy counters answer a different question than the SoC sensor.
        # A counter sits on the same side of the inverter as the setpoint that
        # drove it, so measured-over-commanded is dispatch fidelity, not
        # efficiency; the SoC delta is the only measurement that spans the
        # conversion and can price it. The counter reading is therefore recorded
        # as a diagnostic and kept out of the correction entirely.
        snapshot = self._energy_counter_snapshot.get(subentry_id) or {}
        counter_delta = (
            counter_delta_kwh(
                spec.counter_key,
                snapshot.get(spec.counter_key),
                counters_now.get(spec.counter_key),
            )
            if counters_now is not None
            else None
        )
        if counter_delta is not None:
            calibration.record_dispatch(commanded_kwh, counter_delta)

        if planned_delta < min_planned_delta_kwh(
            self._battery_soc_quantum_kwh(data, cfg)
        ):
            # Too small to measure reliably at this resolution; skip.
            calibration.last_result = CALIBRATION_DELTA_TOO_SMALL
            return

        if spec.derate_limit_kw(cfg) > 0 and planned_next_soc is not None:
            threshold_kwh = spec.derate_threshold_pct(cfg) / 100 * cfg.capacity_kwh
            if (
                min(prev_soc or 0.0, planned_next_soc)
                < threshold_kwh
                <= max(prev_soc or 0.0, planned_next_soc)
            ):
                _LOGGER.debug(
                    "%s efficiency calibration: skipping sample — step crosses "
                    "%s derating threshold (%.1f%% / %.2f kWh)",
                    calibration.who,
                    spec.derate_label,
                    spec.derate_threshold_pct(cfg),
                    threshold_kwh,
                )
                calibration.last_result = CALIBRATION_DERATING
                return

        if prev_soc is None:
            calibration.last_result = CALIBRATION_NO_RESULT
            return
        state = self._per_battery_states.get(subentry_id)
        if state is None:
            calibration.last_result = (
                CALIBRATION_NO_SOC_SOURCE
                if counter_delta is not None
                else CALIBRATION_NO_RESULT
            )
            return
        measured = (
            state.soc_kwh - prev_soc
            if spec.action == ACTION_CHARGING
            else prev_soc - state.soc_kwh
        )
        actual_delta = max(0.0, measured)

        moved = calibration.record(planned_delta, actual_delta, "SoC delta")
        # Always persist after a sample, not only when the correction moves.
        # When the correction is at the cap (1.05) every new sample is added to
        # the rolling window but never triggers a save, so the file on disk stays
        # in the old raw_ratio format and is re-migrated on every restart.
        if moved or calibration.last_result == CALIBRATION_SAMPLED:
            self.hass.async_create_task(calibration.async_save())

    def _update_charge_eff_calibration(
        self,
        energy_totals_now: dict[str, dict[str, float | None]] | None = None,
    ) -> None:
        """Fold the previous charging step's outcome into the charge corrections."""
        self._update_eff_calibration(CHARGE_CALIBRATION, energy_totals_now)

    def _update_discharge_eff_calibration(
        self,
        energy_totals_now: dict[str, dict[str, float | None]] | None = None,
    ) -> None:
        """Fold the previous discharging step's outcome into the discharge corrections."""
        self._update_eff_calibration(DISCHARGE_CALIBRATION, energy_totals_now)
