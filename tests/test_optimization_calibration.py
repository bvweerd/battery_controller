"""Tests for the efficiency calibration of the optimization coordinator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from custom_components.battery_controller.battery_model import (
    BatteryConfig,
    BatteryState,
)
from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    CONF_BATTERY_ENERGY_CHARGED_SENSOR,
    CONF_BATTERY_ENERGY_DISCHARGED_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CAPACITY_KWH,
    CONF_CONTROL_MODE,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_SOC_PERCENT,
    CONF_MIN_SOC_PERCENT,
    CONF_NAME,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_PRICE_SENSOR,
    CONF_PV_DC_COUPLED,
    CONF_ROUND_TRIP_EFFICIENCY,
    MODE_FOLLOW_SCHEDULE,
)
from custom_components.battery_controller.efficiency_calibration import (
    CALIBRATION_DC_COUPLED,
    CALIBRATION_NO_PLAN,
    CALIBRATION_NO_RESULT,
    CALIBRATION_NO_SOC_SOURCE,
    CALIBRATION_NOT_DISPATCHED,
    CALIBRATION_PLAN_NOT_EXECUTED,
    CALIBRATION_SAMPLED,
    min_planned_delta_kwh,
)

from .optimization_helpers import (
    _calibration,
    _coordinator_with_counters,
    _make_coordinator,
    _make_fake_result,
    _mark_plan_executed,
    _plan_battery_step,
    _start_commanded_window,
)


def test_calibration_no_sample_without_previous_result(hass):
    """No calibration sample when _last_result is None."""
    coord = _make_coordinator(hass)
    assert coord.charge_eff_correction == 1.0

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_correction == 1.0
    assert coord.charge_eff_sample_count == 0


def test_calibration_no_sample_for_idle_step(hass):
    """No sample collected when previous step was idle."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["idle", "charging"],
        soc_schedule_kwh=[5.0, 5.0, 6.2],
    )

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == 1.0


def test_calibration_no_sample_for_a_battery_that_was_not_dispatched(hass):
    """A pack that sat idle while its sibling worked has nothing to report.

    The dispatcher concentrates a setpoint on one battery at a time, so
    crediting the fleet plan to every pack would attribute one machine's
    throughput to another.
    """
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            ("bat1", {CONF_MAX_CHARGE_POWER_KW: 1.2, CONF_MAX_DISCHARGE_POWER_KW: 1.2}),
            ("bat2", {CONF_MAX_CHARGE_POWER_KW: 1.2, CONF_MAX_DISCHARGE_POWER_KW: 1.2}),
        ],
    )
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.8, index=0)
    coord._last_battery_setpoints["bat2"] = 0.0

    coord._update_charge_eff_calibration()

    assert _calibration(coord, index=0).sample_count == 1
    assert _calibration(coord, index=1).sample_count == 0
    assert _calibration(coord, index=1).last_result == CALIBRATION_NOT_DISPATCHED


def test_calibration_no_sample_when_planned_delta_too_small(hass):
    """No sample when planned charge delta is below 0.1 kWh threshold."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=0.05, actual_delta_kwh=0.03)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0


def test_calibration_perfect_efficiency_no_correction(hass):
    """When actual delta equals planned delta, correction stays at 1.0."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=1.0)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 1
    assert _calibration(coord).samples[0] == pytest.approx(1.0)
    assert coord.charge_eff_correction == pytest.approx(1.0)


def test_calibration_waits_until_previous_step_has_elapsed(hass, monkeypatch):
    """Do not sample halfway through the previously planned charging step."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.25)
    coord.data = {
        **coord.data,
        "step_start_times_iso": ["2026-04-15T10:00:00+00:00"],
    }

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: datetime(2026, 4, 15, 10, 15, tzinfo=timezone.utc),
    )

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == 1.0


def test_calibration_samples_after_previous_step_has_elapsed(hass, monkeypatch):
    """Collect a sample once the previous planned charging step has finished."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=1.0)
    coord.data = {
        **coord.data,
        "step_start_times_iso": ["2026-04-15T10:00:00+00:00"],
    }

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc),
    )

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 1
    assert _calibration(coord).samples[0] == pytest.approx(1.0)
    assert coord.charge_eff_correction == pytest.approx(1.0)


def test_calibration_low_efficiency_updates_correction(hass):
    """When battery only charged to 80% of plan, correction moves below 1."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=2.0, actual_delta_kwh=1.6)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 1
    assert _calibration(coord).samples[0] == pytest.approx(0.8)
    assert coord.charge_eff_correction == pytest.approx(0.8)


def test_calibration_rolling_average_converges(hass):
    """Multiple samples converge correction to their mean."""
    coord = _make_coordinator(hass)

    for _ in range(4):
        _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.85)
        coord._update_charge_eff_calibration()

    assert coord.charge_eff_correction == pytest.approx(0.85, abs=1e-9)


def test_calibration_drops_implausibly_low_ratio(hass):
    """A ratio below the acceptance window is dropped, not folded into the mean.

    Clipping it to the floor let one disturbed step drag the correction down;
    a quarter of the planned energy is not an efficiency, it is a step where
    something else happened.
    """
    coord = _make_coordinator(hass)
    # Actual delta 0.5 of a planned 2.0 → ratio 0.25, below the 0.5 floor.
    _plan_battery_step(coord, planned_delta_kwh=2.0, actual_delta_kwh=0.5)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == pytest.approx(1.0)


def test_calibration_drops_implausibly_high_ratio(hass):
    """A ratio above the acceptance window is dropped as well."""
    coord = _make_coordinator(hass)
    # Ratio 2.0, above the 1.5 acceptance ceiling.
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=2.0)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0


def test_calibration_correction_is_clamped_for_use(hass):
    """A believable over-delivery is sampled, but cannot raise the correction.

    The window is symmetric enough around 1.0 that noise cancels in the mean;
    the bound on what the optimizer is handed is applied to the mean instead.
    """
    coord = _make_coordinator(hass)
    # Ratio 1.4, inside the acceptance window but above the apply ceiling.
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=1.4)

    coord._update_charge_eff_calibration()

    assert _calibration(coord).samples[0] == pytest.approx(1.4)
    assert coord.charge_eff_correction == pytest.approx(1.05)


def test_calibration_not_applied_for_dc_coupled(hass):
    """DC-coupled PV systems are excluded from calibration (passive PV confounds delta).

    The DC-coupled flag lives in the top-level config dict (injected by async_setup_entry
    from PV subentries), not in the battery subentry, so that is where the check reads it.
    """

    weather_coordinator = MagicMock()
    weather_coordinator.data = {}
    forecast_coordinator = MagicMock()
    forecast_coordinator.data = None
    forecast_coordinator.async_add_listener = MagicMock(return_value=lambda: None)
    config = {
        "entry_id": "test-entry",
        CONF_PRICE_SENSOR: "sensor.test_price",
        CONF_CONTROL_MODE: MODE_FOLLOW_SCHEDULE,
        CONF_FIXED_FEED_IN_PRICE: 0.07,
        CONF_POWER_CONSUMPTION_SENSORS: [],
        CONF_POWER_PRODUCTION_SENSORS: [],
        # Top-level flag set by async_setup_entry from PV subentries
        CONF_PV_DC_COUPLED: True,
        "battery_subentries": [
            (
                "bat1",
                {
                    CONF_MAX_CHARGE_POWER_KW: 1.2,
                    CONF_MAX_DISCHARGE_POWER_KW: 1.2,
                    CONF_ROUND_TRIP_EFFICIENCY: 0.92,
                    CONF_MIN_SOC_PERCENT: 10.0,
                    CONF_MAX_SOC_PERCENT: 100.0,
                    CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                },
            )
        ],
    }
    from custom_components.battery_controller.coordinator_optimization import (
        OptimizationCoordinator as OC,
    )

    coord = OC(hass, weather_coordinator, forecast_coordinator, config)
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"],
        soc_schedule_kwh=[4.0, 6.0],
    )
    _mark_plan_executed(coord)

    coord._update_charge_eff_calibration()

    # No sample should have been added for DC-coupled system
    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == 1.0


def test_calibration_no_sample_when_plan_overridden_by_zero_grid(hass):
    """No sample when hybrid/zero_grid resolved the planned charge to zero_grid."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"],
        soc_schedule_kwh=[4.0, 6.0],
    )
    # Hybrid resolved the planned charge to zero_grid: schedule not executed.
    coord._effective_mode = "zero_grid"
    coord._controller_schedule_w = 0.0

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == 1.0


def test_calibration_no_sample_when_commitment_locked_other_power(hass):
    """No sample when the commitment filter locked a different power."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"],
        soc_schedule_kwh=[4.0, 6.0],
    )
    # Same direction but commitment filter locked 0.4 kW instead of planned 1.0 kW.
    coord._effective_mode = "charging"
    coord._controller_schedule_w = 400.0

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_correction == 1.0


def test_discharge_calibration_no_sample_when_plan_overridden(hass):
    """Discharge calibration is gated on the executed plan as well."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["discharging"],
        soc_schedule_kwh=[6.0, 4.0],
    )
    coord._effective_mode = "zero_grid"
    coord._controller_schedule_w = 0.0

    coord._update_discharge_eff_calibration()

    assert coord.discharge_eff_sample_count == 0
    assert coord.discharge_eff_correction == 1.0


def test_discharge_calibration_samples_when_plan_executed(hass):
    """A pack that loses less SoC than planned is discharging BETTER than modelled.

    The planned drop is `AC / eff`, so measured-below-planned means the pack
    beat its curve: the factor lands above 1.0, is stored, and is not handed to
    the DP — a measurement may confirm the user's entry, not make the DP bolder.
    """
    coord = _make_coordinator(hass)
    _plan_battery_step(
        coord,
        action=ACTION_DISCHARGING,
        planned_delta_kwh=2.0,
        actual_delta_kwh=1.6,
        prev_soc_kwh=6.0,
    )

    coord._update_discharge_eff_calibration()

    assert coord.discharge_eff_sample_count == 1
    assert _calibration(coord, ACTION_DISCHARGING).samples[0] == pytest.approx(1.25)
    assert coord.discharge_eff_correction == pytest.approx(1.05)  # clamped
    assert coord.discharge_eff_applied is False


def test_discharge_calibration_skips_when_crossing_low_soc_derating(hass):
    """No sample when the planned step crosses the low-SoC derating threshold.

    The BMS throttles discharge power mid-step once the threshold is reached,
    so actual < planned reflects derating, not efficiency. Sampling it would
    corrupt the persisted calibration (mirror of the high-SoC charge guard).
    """
    coord = _make_coordinator(hass)
    cfg = coord._individual_battery_configs[0][1]
    cfg.low_soc_discharge_threshold_pct = 50.0
    cfg.low_soc_max_discharge_kw = 0.5

    # capacity 10 kWh → threshold at 5.0 kWh; plan 6.0 → 4.0 crosses it
    _plan_battery_step(
        coord,
        action=ACTION_DISCHARGING,
        planned_delta_kwh=2.0,
        actual_delta_kwh=0.8,
        prev_soc_kwh=6.0,
    )

    coord._update_discharge_eff_calibration()

    assert coord.discharge_eff_sample_count == 0
    assert coord.discharge_eff_correction == pytest.approx(1.0)


def test_discharge_calibration_samples_above_low_soc_derating(hass):
    """Sampling continues when derating is configured but the step stays above it.

    Scored on a pack that emptied 2.5 kWh where 2.0 was planned: that is a
    discharge 20 % slower than its curve, the case the module exists to catch.
    Stored as a raw ratio it read as 1.25 and was discarded by the "only apply
    below nominal" rule; as an efficiency factor it is 0.8 and reaches the DP.
    """
    coord = _make_coordinator(hass)
    cfg = coord._individual_battery_configs[0][1]
    cfg.low_soc_discharge_threshold_pct = 20.0
    cfg.low_soc_max_discharge_kw = 0.5

    # threshold at 2.0 kWh; plan 6.0 → 4.0 stays well above it
    _plan_battery_step(
        coord,
        action=ACTION_DISCHARGING,
        planned_delta_kwh=2.0,
        actual_delta_kwh=2.5,
        prev_soc_kwh=6.0,
    )

    coord._update_discharge_eff_calibration()

    assert coord.discharge_eff_sample_count == 1
    assert _calibration(coord, ACTION_DISCHARGING).samples[0] == pytest.approx(0.8)
    assert coord.discharge_eff_correction == pytest.approx(0.8)
    assert coord.discharge_eff_applied is True


def test_energy_counter_never_drives_the_correction(hass):
    """The counter is on the setpoint's side of the inverter, so it cannot price it.

    Measured against a plan denominated in SoC, a counter reading returns the
    conversion loss a second time: the correction then cancels out the very
    efficiency the curve describes, and the DP starts believing in a round trip
    that loses nothing.
    """
    coord = _coordinator_with_counters(hass)
    coord._energy_counter_snapshot = {"bat1": {"charged": 100.0, "discharged": 50.0}}
    hass.states.async_set("sensor.bat_charged", "100.9", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.bat_discharged", "50.0", {"unit_of_measurement": "kWh"}
    )

    # The pack's SoC did move — by less than the counter counted, which is what
    # the conversion loss looks like from the two sides.
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.8)
    coord._energy_counter_snapshot = {"bat1": {"charged": 100.0, "discharged": 50.0}}

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    # The SoC delta, not the counter's 0.9
    assert _calibration(coord).samples[0] == pytest.approx(0.8)


def test_energy_counter_is_published_as_dispatch_fidelity(hass):
    """What the counter can answer: did the device deliver what it was told?"""
    coord = _coordinator_with_counters(hass)
    hass.states.async_set("sensor.bat_charged", "100.0", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.bat_discharged", "51.8", {"unit_of_measurement": "kWh"}
    )

    _plan_battery_step(
        coord,
        action=ACTION_DISCHARGING,
        planned_delta_kwh=2.0,
        actual_delta_kwh=1.9,
        prev_soc_kwh=6.0,
        step_hours=1.0,
    )
    coord._energy_counter_snapshot = {"bat1": {"charged": 100.0, "discharged": 50.0}}
    commanded = abs(coord._last_battery_setpoints["bat1"])

    coord._update_discharge_eff_calibration(coord._read_energy_totals())

    fidelity, samples = coord.battery_dispatch_fidelity("bat1", ACTION_DISCHARGING)
    assert fidelity == pytest.approx(1.8 / commanded)
    assert samples == 1
    # ...and it stayed out of the correction, which comes from the SoC delta.
    assert _calibration(coord, ACTION_DISCHARGING).samples[0] == pytest.approx(1 / 0.95)


def test_mid_period_run_keeps_the_step_baseline(hass):
    """Counters and SoC share one baseline per price step.

    The mid-period correction run used to re-snapshot the counters while the
    SoC baseline stayed put, so the counters only saw the second half of every
    step and the published dispatch fidelity read ~0.5 for a pack that followed
    its setpoint exactly.
    """
    coord = _make_coordinator(hass)
    coord._per_battery_states = {
        "bat1": BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle")
    }
    start = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    coord._refresh_step_baseline(
        start, 15, {"bat1": {"charged": 100.0, "discharged": 50.0}}
    )

    coord._per_battery_states["bat1"] = BatteryState(
        soc_kwh=4.5, soc_percent=45.0, power_kw=1.2, mode="discharging"
    )
    coord._refresh_step_baseline(
        start + timedelta(minutes=7.5),
        15,
        {"bat1": {"charged": 100.0, "discharged": 50.3}},
    )

    assert coord._soc_snapshot_time == start
    assert coord._soc_snapshot_kwh == {"bat1": 5.0}
    assert coord._energy_counter_snapshot == {
        "bat1": {"charged": 100.0, "discharged": 50.0}
    }

    # The next step's run moves both baselines together.
    coord._refresh_step_baseline(
        start + timedelta(minutes=15),
        15,
        {"bat1": {"charged": 100.0, "discharged": 50.6}},
    )
    assert coord._soc_snapshot_kwh == {"bat1": 4.5}
    assert coord._energy_counter_snapshot["bat1"]["discharged"] == 50.6


def test_setpoint_change_within_a_step_is_planned_per_segment(hass):
    """A mid-step power change is scored as two segments, not the last one.

    Crediting the final setpoint with the whole step planned 1.5 kW for an
    hour when the pack ran half an hour at 0.5 kW, and read the shortfall as
    a bad efficiency.
    """
    coord = _make_coordinator(hass)
    sid = _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=None)
    cfg = dict(coord._individual_battery_configs)[sid]
    start = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    _start_commanded_window(coord, start)

    coord._record_dispatched_setpoints({sid: 0.5}, start)
    coord._record_dispatched_setpoints({sid: 1.5}, start + timedelta(minutes=30))
    coord._accumulate_commanded(start + timedelta(minutes=60))

    eff_low = coord._battery_efficiency(cfg, ACTION_CHARGING, 0.5)
    eff_high = coord._battery_efficiency(cfg, ACTION_CHARGING, 1.5)
    planned = 0.25 * eff_low + 0.75 * eff_high
    totals = coord._step_commanded(sid)
    assert totals[ACTION_CHARGING] == pytest.approx(1.0)
    assert totals[f"{ACTION_CHARGING}_soc"] == pytest.approx(planned)

    coord._per_battery_states[sid] = BatteryState(
        soc_kwh=5.0 + planned, soc_percent=50.0, power_kw=1.5, mode=ACTION_CHARGING
    )
    coord._update_charge_eff_calibration()

    assert _calibration(coord).samples[-1] == pytest.approx(1.0)


def test_step_run_in_both_directions_is_not_sampled(hass):
    """A net SoC change across a charge and a discharge prices neither."""
    coord = _make_coordinator(hass)
    sid = _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.5)
    start = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    _start_commanded_window(coord, start)

    coord._record_dispatched_setpoints({sid: 1.0}, start)
    coord._record_dispatched_setpoints({sid: -1.0}, start + timedelta(minutes=40))
    coord._accumulate_commanded(start + timedelta(minutes=60))
    coord._update_charge_eff_calibration()

    assert _calibration(coord).sample_count == 0
    assert _calibration(coord).last_result == CALIBRATION_PLAN_NOT_EXECUTED


def test_dispatch_fidelity_uses_the_commanded_segments(hass):
    """Fidelity divides by what was actually commanded over the step."""
    coord = _coordinator_with_counters(hass)
    sid = _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=None)
    start = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    _start_commanded_window(coord, start)
    coord._energy_counter_snapshot = {sid: {"charged": 100.0, "discharged": 50.0}}

    coord._record_dispatched_setpoints({sid: 0.0}, start)
    coord._record_dispatched_setpoints({sid: 1.2}, start + timedelta(minutes=30))
    coord._accumulate_commanded(start + timedelta(minutes=60))
    hass.states.async_set("sensor.bat_charged", "100.6", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.bat_discharged", "50.0", {"unit_of_measurement": "kWh"}
    )

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    fidelity, _samples = coord.battery_dispatch_fidelity(sid, ACTION_CHARGING)
    assert fidelity == pytest.approx(1.0)


def test_counter_without_a_soc_reading_takes_no_sample(hass):
    """A counter alone cannot calibrate, and says so rather than sampling."""
    coord = _coordinator_with_counters(hass)
    hass.states.async_set("sensor.bat_charged", "100.9", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.bat_discharged", "50.0", {"unit_of_measurement": "kWh"}
    )

    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=None)
    coord._energy_counter_snapshot = {"bat1": {"charged": 100.0, "discharged": 50.0}}

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    calibration = _calibration(coord)
    assert calibration.sample_count == 0
    assert calibration.last_result == CALIBRATION_NO_SOC_SOURCE


def test_calibration_falls_back_to_soc_when_counters_absent(hass):
    """No counters configured: the SoC delta still drives the calibration."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.9)

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    assert _calibration(coord).samples[0] == pytest.approx(0.9)


def test_calibration_ignores_a_counter_reset(hass):
    """A total_increasing counter that jumped backwards must not be used."""
    coord = _coordinator_with_counters(hass)
    # Meter replaced: the total restarted from zero.
    hass.states.async_set("sensor.bat_charged", "0.4", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.bat_discharged", "50.0", {"unit_of_measurement": "kWh"}
    )

    # SoC says the step went fine, so the fallback path produces the sample.
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=0.9)
    coord._energy_counter_snapshot = {"bat1": {"charged": 100.0, "discharged": 50.0}}

    coord._update_charge_eff_calibration(coord._read_energy_totals())

    assert _calibration(coord).samples[0] == pytest.approx(0.9)


def test_calibration_ignores_an_unavailable_counter(hass):
    coord = _coordinator_with_counters(hass)
    hass.states.async_set("sensor.bat_charged", "unavailable")
    assert coord._read_energy_totals()["bat1"]["charged"] is None


def test_counters_are_read_per_battery(hass):
    """Each pack's throughput is kept apart; a fleet sum cannot say who moved it."""
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            (
                "bat1",
                {
                    CONF_BATTERY_ENERGY_CHARGED_SENSOR: "sensor.a_charged",
                    CONF_BATTERY_ENERGY_DISCHARGED_SENSOR: "sensor.a_discharged",
                },
            ),
            (
                "bat2",
                {
                    CONF_BATTERY_ENERGY_CHARGED_SENSOR: "sensor.b_charged",
                    CONF_BATTERY_ENERGY_DISCHARGED_SENSOR: "sensor.b_discharged",
                },
            ),
        ],
    )
    hass.states.async_set("sensor.a_charged", "10.0", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.a_discharged", "4.0", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.b_charged", "7000", {"unit_of_measurement": "Wh"})
    hass.states.async_set("sensor.b_discharged", "1.0", {"unit_of_measurement": "kWh"})

    totals = coord._read_energy_totals()

    assert totals["bat1"]["charged"] == pytest.approx(10.0)
    assert totals["bat2"]["charged"] == pytest.approx(7.0)
    assert totals["bat2"]["discharged"] == pytest.approx(1.0)


def test_soc_quantum_raises_the_sampling_threshold(hass):
    """A whole-percent SoC sensor cannot resolve a 0.1 kWh step on a 10 kWh pack."""
    coord = _make_coordinator(hass)
    coord._individual_battery_configs = [("bat1", BatteryConfig(capacity_kwh=10.0))]
    coord._battery_subentries = [("bat1", {CONF_BATTERY_SOC_SENSOR: "sensor.test_soc"})]

    hass.states.async_set("sensor.test_soc", "50", {"unit_of_measurement": "%"})
    assert coord._soc_quantum_kwh() == pytest.approx(0.1)
    # 4 x the quantum, well above the old fixed 0.1 kWh floor
    assert min_planned_delta_kwh(coord._soc_quantum_kwh()) == pytest.approx(0.4)

    # A sensor with one decimal resolves ten times finer.
    hass.states.async_set("sensor.test_soc", "50.5", {"unit_of_measurement": "%"})
    assert coord._soc_quantum_kwh() == pytest.approx(0.01)
    assert min_planned_delta_kwh(coord._soc_quantum_kwh()) == pytest.approx(0.1)


def test_symmetric_noise_does_not_bias_the_correction(hass):
    """Quantisation noise around a perfect battery must average out to 1.0.

    The old code capped the ratio at 1.05 while allowing it down to 0.5, so
    symmetric noise folded downward and applied a correction to a healthy
    battery.
    """
    coord = _coordinator_with_counters(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=1.0)

    charged = 100.0
    for actual in (0.8, 1.2, 0.9, 1.1, 1.3, 0.7):
        coord._energy_counter_snapshot = {
            "bat1": {"charged": charged, "discharged": 0.0}
        }
        charged += actual
        hass.states.async_set(
            "sensor.bat_charged", f"{charged}", {"unit_of_measurement": "kWh"}
        )
        hass.states.async_set(
            "sensor.bat_discharged", "0.0", {"unit_of_measurement": "kWh"}
        )
        coord._update_charge_eff_calibration(coord._read_energy_totals())

    assert coord.charge_eff_sample_count == 6
    assert coord.charge_eff_correction == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Why a calibration is not learning
#
# A sample count stuck at zero has several causes, and some of them are
# permanent for a given setup rather than a passing condition. The reason is
# published so the user is not left guessing at an untouched 100%.
# ---------------------------------------------------------------------------


def test_calibration_reports_a_taken_sample(hass):
    """The happy path names itself, so 'no reason given' is never ambiguous."""
    coord = _make_coordinator(hass)
    _plan_battery_step(coord, planned_delta_kwh=1.0, actual_delta_kwh=1.0)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_last_result == CALIBRATION_SAMPLED


def test_calibration_reports_dc_coupling_as_the_blocker(hass):
    """A DC-coupled system never samples; that is by design, not a fault."""
    coord = _make_coordinator(hass)
    coord.config[CONF_PV_DC_COUPLED] = True
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"], soc_schedule_kwh=[5.0, 6.0]
    )
    _mark_plan_executed(coord)

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_last_result == CALIBRATION_DC_COUPLED


def test_calibration_reports_a_plan_that_was_never_executed(hass):
    """In zero_grid or manual the DP plan is not what runs, so nothing is learnt."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"], soc_schedule_kwh=[5.0, 6.0]
    )
    # The controller was left on a different setpoint than the plan asked for.
    coord._effective_mode = "zero_grid"
    coord._controller_schedule_w = 0.0

    coord._update_charge_eff_calibration()

    assert coord.charge_eff_sample_count == 0
    assert coord.charge_eff_last_result == CALIBRATION_PLAN_NOT_EXECUTED


def test_calibration_reports_that_the_direction_was_not_planned(hass):
    """Discharge calibration is idle while the DP is charging, and says so."""
    coord = _make_coordinator(hass)
    coord._last_result = _make_fake_result(
        mode_schedule=["charging"], soc_schedule_kwh=[5.0, 6.0]
    )
    _mark_plan_executed(coord)

    coord._update_discharge_eff_calibration()

    assert coord.discharge_eff_last_result == CALIBRATION_NO_PLAN


def test_calibration_starts_out_admitting_it_knows_nothing(hass):
    """Before the first run there is no evidence, and the sensor must not imply any."""
    coord = _make_coordinator(hass)

    assert coord.charge_eff_last_result == CALIBRATION_NO_RESULT
    assert coord.discharge_eff_last_result == CALIBRATION_NO_RESULT
    assert coord.charge_eff_applied is False
    assert coord.discharge_eff_applied is False


def test_a_correction_within_noise_of_nominal_is_reported_as_not_applied(hass):
    """1.0 is stored but never handed to the optimizer; applied must reflect that."""
    coord = _make_coordinator(hass)
    calibration = _calibration(coord)
    calibration.samples.append(1.0)

    calibration.correction = 0.999
    assert coord.charge_eff_applied is False

    calibration.correction = 0.94
    assert coord.charge_eff_applied is True


def test_the_fleet_correction_is_capacity_weighted_across_batteries(hass):
    """The DP gets one number, and it has to reflect how much pack it describes."""
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            ("small", {CONF_MAX_CHARGE_POWER_KW: 1.0, CONF_CAPACITY_KWH: 5.0}),
            ("large", {CONF_MAX_CHARGE_POWER_KW: 1.0, CONF_CAPACITY_KWH: 15.0}),
        ],
    )
    for sid, correction in (("small", 0.80), ("large", 0.90)):
        direction = coord.battery_calibrations[sid].charge
        direction.samples.append(correction)
        direction.correction = correction

    # (0.80 x 5 + 0.90 x 15) / 20
    assert coord.charge_eff_correction == pytest.approx(0.875)


def test_the_calibration_report_names_every_battery_and_direction(hass):
    """Diagnostics has to carry the breakdown, or the fleet average is all there is."""
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            ("bat1", {CONF_NAME: "Marstek", CONF_MAX_CHARGE_POWER_KW: 1.2}),
            ("bat2", {CONF_MAX_CHARGE_POWER_KW: 1.2}),
        ],
    )
    charge = coord.battery_calibrations["bat1"].charge
    charge.samples.append(0.88)
    charge.correction = 0.88

    report = coord.battery_calibration_report()

    assert report["bat1"]["name"] == "Marstek"
    assert report["bat1"]["charge"]["correction"] == pytest.approx(0.88)
    assert report["bat1"]["charge"]["samples"] == 1
    assert report["bat1"]["discharge"]["samples"] == 0
    # A battery without a configured name still has to appear.
    assert report["bat2"]["name"] == "bat2"


def test_calibration_state_reports_the_battery_the_sensor_asked_for(hass):
    """The per-battery sensors read through this, one pack and one direction."""
    coord = _make_coordinator(hass)
    charge = _calibration(coord, ACTION_CHARGING)
    charge.samples.append(0.9)
    charge.correction = 0.9

    assert coord.battery_calibration_state("bat1", ACTION_CHARGING) == (
        pytest.approx(0.9),
        1,
        True,
        CALIBRATION_NO_RESULT,
    )
    correction, samples, applied, _ = coord.battery_calibration_state(
        "bat1", ACTION_DISCHARGING
    )
    assert (correction, samples, applied) == (1.0, 0, False)


def test_calibration_state_of_an_unknown_battery_admits_it_knows_nothing(hass):
    """A subentry the coordinator has never seen must not report a clean 100%."""
    coord = _make_coordinator(hass)

    correction, samples, applied, last_result = coord.battery_calibration_state(
        "not-a-battery", ACTION_CHARGING
    )

    assert (correction, samples, applied) == (1.0, 0, False)
    assert last_result == CALIBRATION_NO_RESULT


def test_the_fleet_reason_is_nothing_when_there_are_no_batteries(hass):
    """With no packs configured there is no evidence and no reason to invent one."""
    coord = _make_coordinator(hass, battery_subentries=[])

    assert coord.charge_eff_last_result == CALIBRATION_NO_RESULT
    assert coord.charge_eff_correction == 1.0


def test_an_unmeasured_battery_does_not_dilute_a_measured_one(hass):
    """A pack the dispatcher never used carries no evidence, so it carries no weight.

    Averaging its nominal 1.0 in would report half the derating that was
    actually observed on the pack that did the work.
    """
    coord = _make_coordinator(
        hass,
        battery_subentries=[
            ("worked", {CONF_MAX_CHARGE_POWER_KW: 1.0, CONF_CAPACITY_KWH: 10.0}),
            ("idle", {CONF_MAX_CHARGE_POWER_KW: 1.0, CONF_CAPACITY_KWH: 10.0}),
        ],
    )
    measured = coord.battery_calibrations["worked"].charge
    measured.samples.append(0.80)
    measured.correction = 0.80

    assert coord.charge_eff_correction == pytest.approx(0.80)


def test_soc_snapshot_not_refreshed_on_mid_step_rerun(hass):
    """_soc_snapshot_kwh must not reset on a mid-step optimizer re-run."""
    coord = _make_coordinator(hass)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    # Simulate first run: snapshot should be taken (age = inf).
    coord._per_battery_states = {"bat1": MagicMock(soc_kwh=5.0)}
    coord._soc_snapshot_time = None
    price_interval = 15  # 15-minute steps

    # First snapshot: age is inf → should refresh.
    step_seconds = price_interval * 60
    snapshot_age = float("inf")
    assert snapshot_age >= step_seconds * 0.9
    coord._soc_snapshot_kwh = {
        sid: state.soc_kwh for sid, state in coord._per_battery_states.items()
    }
    coord._soc_snapshot_time = now

    assert coord._soc_snapshot_kwh["bat1"] == 5.0

    # Mid-step re-run at +7 minutes: should NOT refresh.
    mid_step = now + timedelta(minutes=7)
    coord._per_battery_states = {"bat1": MagicMock(soc_kwh=5.3)}
    snapshot_age = (mid_step - coord._soc_snapshot_time).total_seconds()
    assert snapshot_age < step_seconds * 0.9
    # Snapshot must retain the original value.
    assert coord._soc_snapshot_kwh["bat1"] == 5.0

    # Full step later at +15 minutes: should refresh.
    full_step = now + timedelta(minutes=15)
    snapshot_age = (full_step - coord._soc_snapshot_time).total_seconds()
    assert snapshot_age >= step_seconds * 0.9
    coord._soc_snapshot_kwh = {
        sid: state.soc_kwh for sid, state in coord._per_battery_states.items()
    }
    coord._soc_snapshot_time = full_step
    assert coord._soc_snapshot_kwh["bat1"] == 5.3
