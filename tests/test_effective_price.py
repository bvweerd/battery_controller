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


def _price(net_kw, power_kw, charge_value=0.2, feed_in=0.1):
    return effective_prices(
        [net_kw],
        [power_kw],
        [0.3],
        None if feed_in is None else [feed_in],
        charge_value,
    )[0]


@pytest.mark.parametrize("power_kw", [-1.0, 0.0, 1.0])
def test_buy_price_while_importing_and_feed_in_price_while_exporting(power_kw):
    assert _price(0.5, power_kw) == 0.3
    assert _price(-1.0, power_kw) == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("surplus_kw", "price"), [(0.0, 0.3), (0.13, 0.274), (0.5, 0.2), (1, 0.1), (3, 0.1)]
)
def test_a_small_surplus_covers_part_of_the_load(surplus_kw, price):
    assert _price(-surplus_kw, 0.0) == pytest.approx(price)


def test_exported_stored_and_bought_energy_are_averaged():
    # 0.2 kW at 0.1, 0.5 kW at 0.2 and 0.3 kW at 0.3
    assert _price(-0.2, 0.5) == pytest.approx(0.21)


@pytest.mark.parametrize("net_kw", [0.0, 0.05])
def test_stored_value_only_while_the_battery_takes_up_the_surplus(net_kw):
    assert _price(net_kw, 1.05) == pytest.approx(0.2)
    assert _price(net_kw, -1.0) == 0.3  # covering the house
    assert _price(net_kw, 0.0) == 0.3


def test_stored_value_stays_between_the_two_prices():
    assert _price(0.0, 1.0, charge_value=0.02) == pytest.approx(0.1)
    assert _price(0.0, 1.0, charge_value=0.9) == pytest.approx(0.3)


def test_storage_tax_credit_counts_for_exported_battery_energy_only():
    def price(net_kw, power_kw):
        return effective_prices(
            [net_kw], [power_kw], [0.3], [0.1], 0.2, export_credit_forecast=[0.09]
        )[0]

    assert price(-1.0, -1.5) == pytest.approx(0.19)
    assert price(-2.5, -1.5) == pytest.approx(0.1)  # PV goes first
    assert price(-1.5, -1.0) == pytest.approx(0.145)  # half PV, half battery
    assert price(-1.0, 0.0) == pytest.approx(0.1)
    assert price(1.0, -1.5) == 0.3


def test_buy_price_without_feed_in_prices():
    assert _price(-1.0, 0.0, feed_in=None) == pytest.approx(0.3)
