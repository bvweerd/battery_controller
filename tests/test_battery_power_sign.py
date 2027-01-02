"""Tests for the sign of the configured battery power sensors."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.battery_controller.battery_power_sign import (
    ISSUE_POWER_SIGN,
    PowerSignMonitor,
)
from custom_components.battery_controller.config_flow import (
    _build_battery_subentry_schema,
    _validate_battery_subentry,
)
from custom_components.battery_controller.const import (
    ACTION_IDLE,
    CONF_BATTERY_POWER_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CAPACITY_KWH,
    CONF_CONTROL_MODE,
    CONF_INVERT_BATTERY_POWER,
    CONF_POWER_CONSUMPTION_SENSORS,
    DOMAIN,
    MODE_HYBRID_PLUS,
)

from .conftest import make_optimization_coordinator

POWER = "sensor.battery_power"
SOC = "sensor.test_soc"
NOW = dt_util.utcnow()
DATA = {CONF_BATTERY_POWER_SENSOR: POWER}


def _coordinator(hass: HomeAssistant, *, invert: bool, **config: Any):
    battery = {
        CONF_CAPACITY_KWH: 10.0,
        CONF_BATTERY_SOC_SENSOR: SOC,
        CONF_BATTERY_POWER_SENSOR: POWER,
    }
    if invert:
        battery[CONF_INVERT_BATTERY_POWER] = True
    hass.states.async_set(SOC, "50", {"unit_of_measurement": "%"})
    return make_optimization_coordinator(
        hass, battery_subentries=[("bat1", battery)], **config
    )


def _issues(hass: HomeAssistant) -> list[str]:
    return [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith(ISSUE_POWER_SIGN)
    ]


# --- the option -----------------------------------------------------------------


@pytest.mark.parametrize(("value", "unit"), [("-800", "W"), ("-0.8", "kW")])
def test_option_inverts_the_battery_state(
    hass: HomeAssistant, value: str, unit: str
) -> None:
    """A sensor that is negative while charging reads as charging."""
    hass.states.async_set(POWER, value, {"unit_of_measurement": unit})
    plain = _coordinator(hass, invert=False).get_current_battery_state()
    inverted = _coordinator(hass, invert=True).get_current_battery_state()
    assert plain.power_kw == pytest.approx(-0.8)
    assert inverted.power_kw == pytest.approx(0.8)


def test_inverted_zero_has_no_sign(hass: HomeAssistant) -> None:
    """The sensor must not show -0.0 while the battery stands still."""
    hass.states.async_set(POWER, "0", {"unit_of_measurement": "W"})
    state = _coordinator(hass, invert=True).get_current_battery_state()
    assert str(state.power_kw) == "0.0"


def test_option_inverts_the_storage_tax_reading(hass: HomeAssistant) -> None:
    """The storage tax ledger reads the sensor itself and needs the same sign."""
    hass.states.async_set(POWER, "-800", {"unit_of_measurement": "W"})
    tracker = _coordinator(hass, invert=True).grid_share_tracker
    assert tracker._battery_w() == pytest.approx(800)


def test_surplus_capture_continues_with_an_inverted_sensor(
    hass: HomeAssistant,
) -> None:
    """Charging on surplus must not make that surplus look gone.

    House surplus 374 W, of which the battery takes 213 W: 161 W is exported.
    """
    hass.states.async_set(POWER, "-213", {"unit_of_measurement": "W"})
    modes = {}
    for invert in (False, True):
        coordinator = _coordinator(
            hass,
            invert=invert,
            **{
                CONF_CONTROL_MODE: MODE_HYBRID_PLUS,
                CONF_POWER_CONSUMPTION_SENSORS: ["sensor.grid"],
            },
        )
        coordinator._last_idle_upgrade_decision = "zero_grid"
        power_w = coordinator.get_current_battery_state().power_kw * 1000
        modes[invert] = coordinator._resolve_controller_mode(ACTION_IDLE, -161, power_w)
    assert modes[True] == "zero_grid"
    # The deadband is 50 W by default, so the wrong sign (-52 W) stops the charge.
    assert modes[False] == ACTION_IDLE


def test_option_is_stored_only_when_on() -> None:
    """Existing batteries keep their data; switching off removes the key."""
    data = {
        "capacity_kwh": 10.0,
        "max_charge_power_kw": 5.0,
        "max_discharge_power_kw": 5.0,
        "charge_efficiency_curve": "0.95",
        "discharge_efficiency_curve": "0.95",
        "min_soc_percent": 10.0,
        "max_soc_percent": 90.0,
        "battery_soc_sensor": SOC,
        "battery_power_sensor": POWER,
    }
    assert CONF_INVERT_BATTERY_POWER not in _validate_battery_subentry(data)
    on = _validate_battery_subentry({**data, CONF_INVERT_BATTERY_POWER: True})
    assert on[CONF_INVERT_BATTERY_POWER] is True
    off = _validate_battery_subentry({**on, CONF_INVERT_BATTERY_POWER: False})
    assert CONF_INVERT_BATTERY_POWER not in off
    # The form shows the stored choice.
    assert _build_battery_subentry_schema(on)(data)[CONF_INVERT_BATTERY_POWER] is True


# --- the repair issue -------------------------------------------------------------


def _feed(
    monitor: PowerSignMonitor,
    samples: list[tuple[float, float]],
    step_s: float,
    *,
    start_s: float = 0,
    report_every: int = 1,
) -> None:
    start = NOW + timedelta(seconds=start_s)
    for index, (setpoint_kw, power_kw) in enumerate(samples):
        reported = index - index % report_every
        monitor.check(
            "bat1",
            DATA,
            setpoint_kw,
            power_kw,
            start + timedelta(seconds=reported * step_s),
            start + timedelta(seconds=index * step_s),
        )


@pytest.mark.parametrize(
    ("samples", "step_s", "reported"),
    [
        pytest.param([(0.2, -0.2)] * 12, 30, True, id="charging"),
        pytest.param([(-0.2, 0.2)] * 12, 30, True, id="discharging"),
        pytest.param([(0.2, -0.2), (0.0, 0.0)] * 7, 30, True, id="oscillating"),
        pytest.param([(0.2, -0.2)] * 11, 30, False, id="too short"),
        pytest.param([(0.2, -0.2)] * 5, 900, False, id="too few samples"),
        pytest.param([(0.2, 0.2)] * 30, 30, False, id="right sign"),
        pytest.param([(0.2, -0.04)] * 30, 30, False, id="standby power"),
        pytest.param(
            ([(0.2, -0.2)] * 6 + [(0.2, 0.2)]) * 4, 30, False, id="slow inverter"
        ),
    ],
)
async def test_issue_only_for_a_lasting_contradiction(
    hass: HomeAssistant,
    samples: list[tuple[float, float]],
    step_s: float,
    reported: bool,
) -> None:
    """Lag, noise and a few stray samples are not a wrong sign."""
    _feed(PowerSignMonitor(hass, "entry"), samples, step_s)
    assert bool(_issues(hass)) is reported


async def test_contradictions_far_apart_do_not_add_up(hass: HomeAssistant) -> None:
    """A lag in the morning is no evidence for one in the evening."""
    monitor = PowerSignMonitor(hass, "entry")
    _feed(monitor, [(0.2, -0.2)] * 4, 30)
    _feed(monitor, [(0.2, -0.2)] * 8, 30, start_s=12 * 3600)
    assert not _issues(hass)


async def test_old_reading_is_counted_once(hass: HomeAssistant) -> None:
    """A slow sensor keeps showing the old direction after a reversal."""
    monitor = PowerSignMonitor(hass, "entry")
    _feed(monitor, [(-1.0, -1.0)] * 3, 30)
    _feed(monitor, [(1.0, -1.0)] * 40, 30, start_s=90, report_every=40)
    assert not _issues(hass)


async def test_issue_disappears(hass: HomeAssistant) -> None:
    """A reading that agrees, or a reload, withdraws the issue."""
    monitor = PowerSignMonitor(hass, "entry")
    for start_s, withdraw in (
        (0, lambda: _feed(monitor, [(0.2, 0.2)], 30, start_s=600)),
        (1000, monitor.clear),
    ):
        _feed(monitor, [(0.2, -0.2)] * 12, 30, start_s=start_s)
        assert _issues(hass) == ["battery_power_sign_entry_bat1"]
        withdraw()
        assert not _issues(hass)


@pytest.mark.parametrize("invert", [False, True])
async def test_coordinator_checks_the_executed_setpoint(
    hass: HomeAssistant, freezer, invert: bool
) -> None:
    """The published setpoint and the corrected reading are compared."""
    coordinator = _coordinator(hass, invert=invert)
    coordinator.data = {"battery_setpoints": {"bat1": 0.2}}
    for _ in range(12):
        hass.states.async_set(POWER, "-200", {"unit_of_measurement": "W"})
        coordinator.get_current_battery_state()
        coordinator._check_power_signs()
        freezer.tick(timedelta(seconds=30))
    assert bool(_issues(hass)) is not invert
    await coordinator.async_shutdown()
    assert not _issues(hass)


async def test_coordinator_ignores_a_missing_reading(
    hass: HomeAssistant, freezer
) -> None:
    """No data, no setpoint and no reading are all no evidence."""
    coordinator = _coordinator(hass, invert=False)
    hass.states.async_set(POWER, "unavailable")
    for data in (None, {}, {"battery_setpoints": {"bat1": 0.2}}):
        coordinator.data = data
        coordinator.get_current_battery_state()
        coordinator._check_power_signs()
    assert not coordinator._power_sign_monitor._evidence
