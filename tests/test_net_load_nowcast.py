"""Tests for correcting the effective price with the measured net load."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battery_controller.battery_model import BatteryConfig
from custom_components.battery_controller.const import (
    CONF_BATTERY_POWER_SENSOR,
    CONF_CONTROL_MODE,
    CONF_INVERT_BATTERY_POWER,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    MODE_HYBRID_PLUS,
)
from custom_components.battery_controller.net_load_nowcast import (
    NetLoadNowcast,
    forecast_net_load_kw,
)
from custom_components.battery_controller.optimizer import follow_net_load

from .conftest import make_optimization_coordinator

NOW = datetime(2026, 3, 21, 10, 0, tzinfo=timezone.utc)
CONFIG = BatteryConfig(
    capacity_kwh=10.0, max_charge_power_kw=2.0, max_discharge_power_kw=2.0
)


def _filled(error_kw: float, now: datetime = NOW, count: int = 30) -> NetLoadNowcast:
    nowcast = NetLoadNowcast()
    for i in range(count, 0, -1):
        nowcast.add(now - timedelta(seconds=30 * i - 1), 1.0 + error_kw, 1.0)
    return nowcast


def test_correction_fades_and_stops_after_three_hours():
    starts = [NOW + timedelta(hours=h) for h in (-0.5, 0, 1.5, 3)]
    assert _filled(-0.8).corrections_kw(NOW, starts) == pytest.approx(
        [-0.8, -0.8, -0.4, 0.0]
    )


def test_no_correction_without_a_full_window_of_measurements():
    assert _filled(-0.8, count=19).error_kw(NOW) is None
    assert _filled(-0.8).error_kw(NOW + timedelta(minutes=10)) is None
    assert NetLoadNowcast().corrections_kw(NOW, [NOW]) is None


def test_forecast_of_the_moment():
    data = {
        "forecast_start_utc": NOW,
        "forecast_interval_minutes": 15,
        "consumption_forecast_kw": [1.0, 2.0],
        "pv_forecast_kw": [0.2, 0.5],
    }
    assert forecast_net_load_kw(data, NOW + timedelta(minutes=14)) == 0.8
    assert forecast_net_load_kw(data, NOW + timedelta(minutes=15)) == 1.5
    assert forecast_net_load_kw(data, NOW + timedelta(minutes=30)) is None
    assert forecast_net_load_kw(data, NOW - timedelta(minutes=1)) is None
    assert forecast_net_load_kw(None, NOW) is None


def _follow(net, power, correction, *, pv=2.0, soc=5.0, value=0.2, balances=True):
    nets, powers = follow_net_load(
        CONFIG,
        [net],
        [power],
        [soc],
        [pv],
        [1.0],
        [correction],
        [0.1],
        value,
        balances,
    )
    return pytest.approx((nets[0], powers[0]))


@pytest.mark.parametrize(
    ("net", "power", "correction", "expected"),
    [
        (0.3, 0.0, -0.8, (0.0, 0.5)),  # unseen surplus is stored
        (0.3, 0.0, -3.3, (-1.0, 2.0)),  # and what does not fit is exported
        (0.0, -0.8, -0.5, (0.0, -0.3)),  # covers no more than the house uses
        (0.0, -0.8, 0.5, (0.5, -0.8)),
        (0.0, 1.0, -0.5, (0.0, 1.5)),  # stores the whole surplus
        (0.0, 1.0, 1.5, (0.5, 0.0)),  # the surplus is gone
        (-0.5, 1.0, 0.3, (-0.2, 1.0)),  # exports the rest on purpose
        (1.5, 1.0, -0.2, (1.3, 1.0)),  # charges from the grid on purpose
        (-1.0, -1.5, -0.2, (-1.2, -1.5)),  # exports on purpose
        (0.3, 0.0, 0.0, (0.3, 0.0)),
    ],
)
def test_battery_follows_the_house(net, power, correction, expected):
    assert _follow(net, power, correction) == expected


def test_surplus_is_exported_when_storing_does_not_pay_or_fit():
    exported = (-0.5, 0.0)
    assert _follow(0.3, 0.0, -0.8, value=0.05) == exported
    assert _follow(0.3, 0.0, -0.8, soc=CONFIG.max_soc_kwh) == exported
    assert _follow(0.3, 0.0, -0.8, balances=False) == exported


def test_no_surplus_without_sun():
    assert _follow(0.3, 0.0, -0.8, pv=0.0) == (0.0, 0.0)


def test_surplus_is_limited_near_sunset():
    nets, _ = follow_net_load(
        CONFIG, [0.4], [0.0], [5.0], [0.05], [1.0], [-1.0], [0.1], 0.05
    )
    assert nets == pytest.approx([-0.1])


def test_extra_storage_takes_up_room_in_later_steps():
    room_kwh = 1.0 * CONFIG.charge_efficiency
    nets, powers = follow_net_load(
        CONFIG,
        [0.0] * 2,
        [0.0] * 2,
        [CONFIG.max_soc_kwh - room_kwh] * 2,
        [2.0] * 2,
        [1.0] * 2,
        [-0.8] * 2,
        [0.1] * 2,
        0.2,
    )
    assert powers == pytest.approx([0.8, 0.2])
    assert nets == pytest.approx([0.0, -0.6])


def _coordinator(hass, **battery):
    return make_optimization_coordinator(
        hass,
        battery_subentries=[("bat1", {CONF_BATTERY_POWER_SENSOR: "sensor.bat"})]
        if not battery
        else [("bat1", battery)],
        **{
            CONF_POWER_CONSUMPTION_SENSORS: ["sensor.import"],
            CONF_POWER_PRODUCTION_SENSORS: ["sensor.export"],
        },
    )


def _measure(hass, grid_import="100", export="600", battery="400"):
    for name, value in (("import", grid_import), ("export", export), ("bat", battery)):
        hass.states.async_set(
            f"sensor.{name}", value, {"unit_of_measurement": "W"}, force_update=True
        )


async def test_measured_net_load_leaves_out_the_battery(hass):
    _measure(hass)
    assert _coordinator(hass)._measured_net_load_kw() == pytest.approx(-0.9)
    inverted = _coordinator(
        hass,
        **{CONF_BATTERY_POWER_SENSOR: "sensor.bat", CONF_INVERT_BATTERY_POWER: True},
    )
    assert inverted._measured_net_load_kw() == pytest.approx(-0.1)


async def test_no_net_load_from_partial_or_dead_readings(hass, monkeypatch):
    coord = _coordinator(hass)
    _measure(hass, battery="unavailable")
    assert coord._measured_net_load_kw() is None
    _measure(hass, export="unavailable")
    assert coord._measured_net_load_kw() is None
    _measure(hass)
    assert _coordinator(hass, max_charge_power_kw=1.0)._measured_net_load_kw() is None
    coord.battery_config.pv_dc_coupled = True
    assert coord._measured_net_load_kw() is None
    coord.battery_config.pv_dc_coupled = False
    later = dt_util.utcnow() + timedelta(minutes=6)
    monkeypatch.setattr(dt_util, "utcnow", lambda: later)
    assert coord._measured_net_load_kw() is None


async def test_hanging_battery_sensor_is_not_used(hass, monkeypatch):
    coord = _coordinator(hass)
    _measure(hass)
    monkeypatch.setattr(
        coord, "_is_silent", lambda sensor_id: sensor_id == "sensor.bat"
    )
    assert coord._measured_net_load_kw() is None
    _measure(hass, battery="0")
    assert coord._measured_net_load_kw() == pytest.approx(-0.5)


async def test_shared_battery_sensor_counts_once(hass):
    _measure(hass)
    battery = {CONF_BATTERY_POWER_SENSOR: "sensor.bat"}
    coord = _coordinator(hass)
    coord._battery_subentries = [("bat1", battery), ("bat2", battery)]
    assert coord._measured_net_load_kw() == pytest.approx(-0.9)


async def test_samples_are_dropped_while_pv_is_curtailed(hass):
    coord = _coordinator(hass)
    _measure(hass)
    coord.forecast_coordinator.data = {
        "forecast_start_utc": NOW,
        "consumption_forecast_kw": [0.5],
        "pv_forecast_kw": [0.0],
    }
    for i in range(20):
        coord._sample_net_load(NOW + timedelta(seconds=30 * i))
    end = NOW + timedelta(minutes=10)
    assert coord._net_load_nowcast.error_kw(end) == pytest.approx(-1.4)
    coord._pv_curtailed = True
    coord._sample_net_load(end)
    assert coord._net_load_nowcast.error_kw(end) is None


async def test_run_corrects_the_price_but_not_the_plan(optimization_run):
    """A surplus the forecast missed: the price drops, the plan stays."""
    h = optimization_run(**{CONF_CONTROL_MODE: MODE_HYBRID_PLUS})
    h.prices = [0.30] * 4
    h.pv = [0.4] * 4
    h.result = replace(h._result(), shadow_price_eur_kwh=0.05)
    before = await h.run()
    assert before["effective_price_forecast"] == pytest.approx([0.30] * 4)
    assert before["net_load_error_kw"] is None
    plan_input = dict(h.captured)

    h.coord._net_load_nowcast = _filled(-0.6, h.now)
    data = await h.run()

    # The surplus is 0.5, 0.28 and 0.14 kW; beyond the horizon there is none
    surplus = [0.6 * 0.5 ** (hours / 1.5) - 0.1 for hours in (0, 1, 2)] + [0.0]
    assert data["effective_price_forecast"] == pytest.approx(
        [0.30 - kw * (0.30 - 0.07) for kw in surplus]
    )
    assert data["net_load_error_kw"] == pytest.approx(-0.6)
    assert data["power_schedule_kw"] == before["power_schedule_kw"]
    assert h.captured["consumption"] == plan_input["consumption"]
    assert h.captured["pv"] == plan_input["pv"]
