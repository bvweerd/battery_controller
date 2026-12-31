"""The storage tax credit in the plan."""

from __future__ import annotations

import json
import math
import random
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from custom_components.battery_controller.battery_model import BatteryConfig
from custom_components.battery_controller.optimizer import (
    OptimizationResult,
    credited_terminal_price,
    optimize_battery_schedule,
)
from custom_components.battery_controller.storage_tax import (
    STORAGE_TAX_START,
    BatteryContent,
    PlanInputs,
    credit_per_step,
    grid_shares,
    optimize_with_storage_credit,
    parse_start_date,
)

from .fixtures.generate_plans_without_credit import FIXTURE, scenario

CREDIT = 0.1065
ETA = 0.95
FROZEN = json.loads(Path(FIXTURE).read_text(encoding="utf-8"))


def _inputs(
    prices: list[float],
    feed_in: list[float],
    *,
    soc_kwh: float = 1.0,
    pv: float | list[float] = 0.0,
    load: float | list[float] = 0.0,
    degradation: float = 0.01,
    spread: float = 0.02,
    **config: float,
) -> PlanInputs:
    n = len(prices)
    return PlanInputs(
        battery_config=BatteryConfig(
            charge_efficiency_curve=str(ETA),
            discharge_efficiency_curve=str(ETA),
            **{"max_charge_power_kw": 4.0, "max_discharge_power_kw": 4.0, **config},
        ),
        current_soc_kwh=soc_kwh,
        price_forecast=prices,
        feed_in_forecast=feed_in,
        pv_forecast=pv if isinstance(pv, list) else [pv] * n,
        consumption_forecast=load if isinstance(load, list) else [load] * n,
        step_durations_hours=[1.0] * n,
        degradation_cost_per_kwh=degradation,
        min_price_spread=spread,
    )


def _credit(inputs: PlanInputs, credit: float = CREDIT) -> list[float]:
    return [credit] * (len(inputs.price_forecast) + 1)


# --- off means off -----------------------------------------------------------


@pytest.mark.parametrize("seed", range(len(FROZEN)))
def test_plans_without_credit_are_bit_for_bit_unchanged(seed: int) -> None:
    """The fixture holds the plans of the optimizer before this feature."""
    battery, arguments = scenario(seed)
    config = BatteryConfig(**battery)
    n = len(arguments["price_forecast"])

    off = optimize_battery_schedule(config, **arguments)
    assert {field: getattr(off, field) for field in FROZEN[seed]} == FROZEN[seed]
    assert off.export_credit_forecast is None
    assert off.surplus_value_eur_kwh == off.shadow_price_eur_kwh

    inputs = PlanInputs(battery_config=config, **arguments)
    assert optimize_with_storage_credit(inputs, [0.0] * (n + 1), 1.0) == off
    zero = inputs.optimize([0.0] * (n + 1))
    assert replace(zero, export_credit_forecast=None) == off


def test_credit_never_applies_before_2027() -> None:
    """An earlier start date moves to the first day of the rule."""
    assert parse_start_date("2026-01-01") == STORAGE_TAX_START
    assert parse_start_date("2027-04-01") == date(2027, 4, 1)
    assert parse_start_date(None) == STORAGE_TAX_START
    assert parse_start_date("soon") == STORAGE_TAX_START


async def test_credit_starts_at_local_midnight(hass) -> None:
    """Steps before the start date earn nothing, also in the same plan."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    first = datetime(2026, 12, 31, 21, 0, tzinfo=timezone.utc)  # 22:00 local
    starts = [first + timedelta(hours=i) for i in range(4)]
    assert credit_per_step(
        CREDIT, STORAGE_TAX_START, starts, first + timedelta(hours=4)
    ) == [0.0, 0.0, CREDIT, CREDIT, CREDIT]


# --- which energy earns it ---------------------------------------------------


def test_solar_battery_gets_nothing() -> None:
    """Energy that came from the panels gives exactly the normal plan."""
    inputs = _inputs(
        [0.30] * 12,
        [0.05] * 6 + [0.20] * 6,
        pv=[3.0] * 6 + [0.0] * 6,
        load=[0.5] * 12,
    )
    plain = inputs.optimize(None)
    assert "discharging" in plain.mode_schedule
    assert optimize_with_storage_credit(inputs, _credit(inputs), 0.0) == plain


def _break_even_credit(
    buy: float, sell: float, degradation: float, spread: float
) -> float:
    """Credit from which 1 kWh bought and fed back pays for itself."""
    wear = 2 * degradation + spread
    return (buy + wear * ETA) / ETA**2 - sell


@pytest.mark.parametrize("margin", [-0.004, 0.004])
def test_break_even(margin: float) -> None:
    """A cycle appears only when the credit covers losses, wear and the spread."""
    buy, sell, degradation, spread = 0.22, 0.20, 0.01, 0.02
    inputs = _inputs(
        [buy] * 4 + [0.40] * 4 + [buy] * 4,
        [0.05] * 4 + [sell] * 4 + [0.0] * 4,
        degradation=degradation,
        spread=spread,
    )
    assert set(inputs.optimize(None).mode_schedule) == {"idle"}

    credit = _break_even_credit(buy, sell, degradation, spread) + margin
    result = optimize_with_storage_credit(inputs, _credit(inputs, credit), 0.0)
    if margin < 0:
        assert set(result.mode_schedule) == {"idle"}
        assert result.storage_tax_credit_eur == 0.0
    else:
        assert "charging" in result.mode_schedule[:4]
        assert "discharging" in result.mode_schedule[4:8]
        exported = -sum(p for p in result.power_schedule_kw if p < 0)
        assert result.storage_tax_credit_eur == pytest.approx(exported * credit)
        assert result.savings > 0


def test_energy_used_at_home_earns_nothing() -> None:
    """Only battery export earns the credit, not what the house uses."""
    inputs = _inputs(
        [0.10] * 4 + [0.40] * 4, [0.0] * 8, load=[2.0] * 8, max_discharge_power_kw=2.0
    )
    result = optimize_with_storage_credit(inputs, _credit(inputs, 0.01), 1.0)
    assert "discharging" in result.mode_schedule
    assert result.storage_tax_credit_eur == 0.0


def test_grid_content_is_not_dumped_for_the_credit() -> None:
    """At a flat price, waiting is worth as much as exporting now."""
    inputs = _inputs([0.30] * 8, [0.10] * 8, soc_kwh=8.0)
    result = optimize_with_storage_credit(inputs, _credit(inputs), 1.0)
    assert set(result.mode_schedule) == {"idle"}


def test_terminal_price_is_never_above_a_real_export() -> None:
    """The energy left at the end is worth its export after losses and wear."""
    config = BatteryConfig(discharge_efficiency_curve=str(ETA))
    assert credited_terminal_price(0.08, 0.0, config, 0.01, 0.01) == 0.08
    assert credited_terminal_price(0.08, 0.001, config, 0.01, 0.01) == 0.08
    assert credited_terminal_price(0.08, 0.10, config, 0.01, 0.01) == pytest.approx(
        ETA * 0.18 - 0.02
    )


def test_content_mixes_and_never_guesses() -> None:
    """Shares mix in proportion, and unknown energy counts as solar energy."""
    content = BatteryContent().stored(4.0, 1.0)
    assert content == BatteryContent(4.0, 0.25)
    assert content.drawn(2.0) == BatteryContent(2.0, 0.25)
    assert content.drawn(9.0).kwh == 0.0
    assert BatteryContent().stored(0.0, 0.0) == BatteryContent()
    # Never more grid energy than was stored
    assert BatteryContent().stored(1.0, 5.0).grid_share == 1.0

    assert content.measured(3.0, 0.1) == BatteryContent(3.0, 0.25)
    assert content.measured(4.05, 0.1) == content
    assert content.measured(8.0, 0.1) == BatteryContent(8.0, 0.125)


def test_charge_before_the_start_does_not_count() -> None:
    """Grid energy stored in 2026 earns nothing in 2027."""
    inputs = _inputs([0.10] * 2 + [0.40] * 2, [0.05] * 2 + [0.38] * 2)
    plan = inputs.optimize(None)
    assert plan.mode_schedule[0] == "charging"
    assert (
        grid_shares(plan, inputs, [0.0, 0.0, CREDIT, CREDIT, CREDIT], 0.0) == [0.0] * 5
    )


def test_solar_on_the_dc_side_dilutes_the_share() -> None:
    """Panels behind the battery inverter charge it with solar energy."""
    inputs = replace(
        _inputs(
            [0.10, 0.40, 0.40],
            [0.02, 0.36, 0.36],
            pv_dc_coupled=True,
            max_charge_power_kw=2.0,
        ),
        pv_dc_forecast=[0.95 / 0.97, 0.0, 0.0],
    )
    plan = replace(
        inputs.optimize(None),
        power_schedule_kw=[1.0, 0.0, 0.0],
        soc_schedule_kwh=[1.0, 1.0 + ETA + 0.95, 2.9, 2.9],
    )
    assert grid_shares(plan, inputs, _credit(inputs), 0.0)[1] == pytest.approx(
        ETA / (ETA + 0.95)
    )


def test_solar_from_the_dc_side_covers_the_charge() -> None:
    """DC solar energy that the battery cannot take directly replaces import."""
    inputs = replace(
        _inputs([0.10, 0.40], [0.02, 0.36], pv_dc_coupled=True, max_charge_power_kw=5),
        pv_dc_forecast=[8.0, 0.0],
    )
    plan = replace(
        inputs.optimize(None),
        power_schedule_kw=[2.0, 0.0],
        soc_schedule_kwh=[1.0, 6.0, 6.0],
    )
    assert grid_shares(plan, inputs, _credit(inputs), 0.0)[1] == 0.0


def test_credit_shows_when_the_normal_plan_already_earns_it() -> None:
    """A wide spread needs no other plan, but the estimate still counts."""
    inputs = _inputs([0.05] * 3 + [0.60] * 3, [0.03] * 3 + [0.50] * 3, soc_kwh=1.0)
    plain = inputs.optimize(None)
    result = optimize_with_storage_credit(inputs, [*[CREDIT] * 6, 0.0], 0.0)
    assert result.power_schedule_kw == plain.power_schedule_kw
    exported = -sum(p for p in result.power_schedule_kw if p < 0)
    assert exported > 5
    assert result.storage_tax_credit_eur == pytest.approx(exported * CREDIT, rel=0.01)
    assert result.savings == pytest.approx(
        plain.savings + result.storage_tax_credit_eur
    )


@pytest.mark.parametrize("seed", range(12))
def test_shadow_price_belongs_to_the_schedule(seed: int, monkeypatch) -> None:
    """Hybrid checks a plan with the threshold of the solve that made it."""
    solves: list[OptimizationResult] = []
    optimize = PlanInputs.optimize

    def _record(self, credit):
        solves.append(optimize(self, credit))
        return solves[-1]

    monkeypatch.setattr(PlanInputs, "optimize", _record)
    battery, arguments = scenario(seed)
    inputs = PlanInputs(battery_config=BatteryConfig(**battery), **arguments)
    result = optimize_with_storage_credit(inputs, _credit(inputs), 0.0)
    source = next(
        s for s in solves if s.export_credit_forecast is result.export_credit_forecast
    )
    assert result.power_schedule_kw == source.power_schedule_kw
    assert result.shadow_price_eur_kwh == source.shadow_price_eur_kwh
    assert result.current_export_credit == (source.export_credit_forecast or [0.0])[0]


# --- no plan that loses money ------------------------------------------------


def _money(plan: OptimizationResult, inputs: PlanInputs, share: float) -> dict:
    """Follow a plan by hand: money, credited kWh and grid kWh put in.

    Written apart from storage_tax.py on purpose, with separate grid and solar
    amounts as in the Dynamic Energy Contract Calculator.
    """
    config = inputs.battery_config
    start = inputs.current_soc_kwh - config.min_soc_kwh
    grid, solar = start * share, start * (1 - share)
    grid_in, credited, euro = grid, 0.0, 0.0
    for t, power in enumerate(plan.power_schedule_kw):
        net = inputs.consumption_forecast[t] - inputs.pv_forecast[t] + power
        if power > 0:
            from_grid = min(max(net, 0.0), power) * ETA
            grid += from_grid
            grid_in += from_grid
            solar += power * ETA - from_grid
        elif power < 0:
            part = min(1.0, -power / ETA / (grid + solar))
            to_grid = min(max(-net, 0.0), -power)
            kwh = to_grid * grid / (grid + solar)
            credited += kwh
            euro -= kwh * CREDIT
            grid, solar = grid * (1 - part), solar * (1 - part)
        euro += net * (
            inputs.price_forecast[t] if net > 0 else inputs.feed_in_forecast[t]
        )
        stored = power * ETA if power > 0 else -power / ETA
        euro += stored * inputs.degradation_cost_per_kwh
    return {"euro": euro, "credited": credited, "grid_in": grid_in, "left": grid}


@pytest.mark.parametrize("seed", range(24))
def test_credit_never_makes_the_plan_worse(seed: int) -> None:
    """Counted by hand, the plan with the credit is at least as good.

    The feed-in price ends at zero, so energy left at the end has no value and
    cannot hide a loss.
    """
    rng = random.Random(seed)
    n = 26
    wave = rng.uniform(0.02, 0.12)
    spot = [
        0.09 + wave * math.sin((i - 3) / 6 * math.pi) + rng.uniform(-0.02, 0.02)
        for i in range(n)
    ]
    peak = rng.choice([0.0, 2.0, 5.0])
    capacity = rng.choice([4.0, 6.0])
    inputs = _inputs(
        [p + 0.13 for p in spot],
        [p - 0.01 for p in spot[:-1]] + [0.0],
        soc_kwh=rng.uniform(0.15, 0.85) * capacity,
        pv=[max(0.0, peak * math.sin((i % 24 - 6) / 12 * math.pi)) for i in range(n)],
        load=[rng.uniform(0.2, 1.5) for _ in range(n)],
        spread=rng.choice([0.0, 0.03]),
        capacity_kwh=capacity,
        max_charge_power_kw=2.0,
        max_discharge_power_kw=2.0,
    )
    # No credit on what is left, for the same reason
    credit = [*_credit(inputs)[:-1], 0.0]
    share = rng.choice([0.0, 0.5, 1.0])

    plain = _money(inputs.optimize(None), inputs, share)
    result = optimize_with_storage_credit(inputs, credit, share)
    money = _money(result, inputs, share)

    assert money["euro"] <= plain["euro"] + 1e-6
    if result.export_credit_forecast is not None:
        # What the plan promises is what the ledger gives, and no more
        assert result.storage_tax_credit_eur == pytest.approx(
            money["credited"] * CREDIT, abs=1e-6
        )
    # Every kWh from the grid is credited at most once, after both losses
    assert money["credited"] <= (money["grid_in"] - money["left"]) * ETA + 1e-9


def test_optimizer_rejects_a_credit_without_a_terminal_value() -> None:
    """A list without the last value would shift the credit silently."""
    inputs = _inputs([0.2, 0.3], [0.1, 0.2])
    with pytest.raises(ValueError, match="one value per step plus one"):
        inputs.optimize([0.1, 0.1])
