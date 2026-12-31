"""Tests for the planned grid exchange and the effective price derived from it."""

from __future__ import annotations

import pytest

from custom_components.battery_controller.battery_model import BatteryConfig
from custom_components.battery_controller.optimizer import (
    calculate_step_cost,
    effective_prices,
    planned_net_grid_kw,
)


@pytest.mark.parametrize("dc_coupled", [False, True])
@pytest.mark.parametrize("power_kw", [-2.0, 0.0, 1.0])
@pytest.mark.parametrize("soc_kwh", [2.0, 8.95])
@pytest.mark.parametrize("dc_kw", [0.0, 3.0])
def test_net_grid_matches_the_cost_model(dc_coupled, power_kw, soc_kwh, dc_kw):
    """At 1 EUR/kWh both ways and no wear, the step cost is the net energy."""
    config = BatteryConfig(
        capacity_kwh=10.0,
        max_charge_power_kw=3.0,
        max_discharge_power_kw=3.0,
        charge_efficiency_curve="0:0.90, 3:0.95",
        pv_dc_coupled=dc_coupled,
    )
    hours = 0.25
    cost = calculate_step_cost(
        time_step_hours=hours,
        soc_wh=soc_kwh * 1000,
        action_w=power_kw * 1000,
        grid_price=1.0,
        feed_in_price=1.0,
        pv_production_w=700.0,
        consumption_w=500.0,
        charge_curve=config.charge_efficiency_curve_parsed,
        discharge_curve=config.discharge_efficiency_curve_parsed,
        degradation_cost_per_kwh=0.0,
        battery_config=config,
        pv_dc_production_w=dc_kw * 1000,
    )
    net = planned_net_grid_kw(
        config, [power_kw], [soc_kwh, soc_kwh], [0.7], [0.5], [hours], [dc_kw]
    )
    assert net == [pytest.approx(cost / hours)]


def _price(net_kw, power_kw, charge_value=0.2, discharge_value=0.25, feed_in=0.1):
    return effective_prices(
        [net_kw],
        [power_kw],
        [0.3],
        None if feed_in is None else [feed_in],
        charge_value,
        discharge_value,
    )[0]


@pytest.mark.parametrize("power_kw", [-1.0, 0.0, 1.0])
def test_buy_price_while_importing_and_feed_in_price_while_exporting(power_kw):
    assert _price(0.5, power_kw) == 0.3
    assert _price(-0.5, power_kw) == 0.1


@pytest.mark.parametrize("net_kw", [-0.05, 0.0, 0.05])
def test_stored_value_while_the_battery_balances_the_house(net_kw):
    assert _price(net_kw, 1.0) == 0.2
    assert _price(net_kw, -1.0) == 0.25
    assert _price(net_kw, 0.0) == 0.3  # idle: the next kWh is bought


def test_stored_value_stays_between_the_two_prices():
    assert _price(0.0, 1.0, charge_value=0.02) == 0.1
    assert _price(0.0, -1.0, discharge_value=0.9) == 0.3


def test_buy_price_without_feed_in_prices():
    assert _price(-1.0, 0.0, feed_in=None) == 0.3
