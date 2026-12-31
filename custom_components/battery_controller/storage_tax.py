"""Storage tax credit: no energy tax on grid energy that a battery feeds back.

From 1 January 2027 a supplier may leave energy that was taken from the grid,
only stored in a home battery and fed back through the same connection out of
the energy tax: https://zoek.officielebekendmakingen.nl/stcrt-2026-41157.html

The credit is never part of the feed-in price, because solar energy does not
earn it. It is paid on battery export, times the share of the battery content
that came from the grid. The rules are those of the Dynamic Energy Contract
Calculator:

- grid to battery = min(import, charge), the rest of the charge is solar energy;
- battery to grid = min(export, discharge), the rest is used at home;
- discharging takes grid and solar energy in proportion to their share.

Only the content above the minimum SoC counts, and energy of unknown origin
counts as solar energy.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime

from homeassistant.util import dt as dt_util

from .battery_model import BatteryConfig
from .const import DC_TO_AC_INVERTER_EFFICIENCY
from .efficiency_curve import EfficiencyCurve, interpolate_efficiency
from .optimizer import (
    OptimizationResult,
    _calculate_schedule_total_cost,
    base_terminal_price,
    credited_terminal_price,
    optimize_battery_schedule,
)

# The first day the rule applies. An earlier start date has no effect.
STORAGE_TAX_START = date(2027, 1, 1)

# How many plans are made with the credit, next to the one without it.
_MAX_PASSES = 2
# What a plan with the credit must gain, so that a tie keeps the normal plan.
_MIN_GAIN_EUR = 1e-6
# Shares closer than this (times the credit, in EUR/kWh) are the same plan.
_CREDIT_TOLERANCE = 0.0005


def parse_start_date(value: object) -> date:
    """Return the configured start date, never before the rule applies."""
    try:
        return max(date.fromisoformat(str(value)), STORAGE_TAX_START)
    except ValueError:
        return STORAGE_TAX_START


def credit_per_step(
    credit_per_kwh: float,
    start_date: date,
    step_starts: list[datetime],
    horizon_end: datetime,
) -> list[float]:
    """Credit in EUR/kWh for each step, and for the energy left at the end."""
    return [
        credit_per_kwh if dt_util.as_local(moment).date() >= start_date else 0.0
        for moment in (*step_starts, horizon_end)
    ]


@dataclass(frozen=True)
class BatteryContent:
    """Energy above the minimum SoC, and the share that came from the grid."""

    kwh: float = 0.0
    grid_share: float = 0.0

    def stored(self, kwh: float, from_grid_kwh: float) -> BatteryContent:
        """Return the content after storing ``kwh``, part of it from the grid."""
        total = self.kwh + kwh
        if total <= 0:
            return self
        grid = self.kwh * self.grid_share + min(from_grid_kwh, kwh)
        return BatteryContent(total, min(1.0, grid / total))

    def drawn(self, kwh: float) -> BatteryContent:
        """Return the content after drawing ``kwh``; the shares stay the same."""
        return BatteryContent(max(0.0, self.kwh - kwh), self.grid_share)

    def measured(self, kwh: float, tolerance_kwh: float) -> BatteryContent:
        """Return the content corrected to a measured amount.

        More energy than expected has an unknown origin, so it dilutes the grid
        share. Differences within the tolerance stay, or small errors in the
        efficiency would add up unnoticed.
        """
        if kwh <= self.kwh:
            return BatteryContent(max(0.0, kwh), self.grid_share)
        if kwh - self.kwh <= tolerance_kwh:
            return self
        return BatteryContent(kwh, self.grid_share * self.kwh / kwh)


@dataclass(frozen=True)
class PlanInputs:
    """Everything optimize_battery_schedule() needs, for a horizon of n steps."""

    battery_config: BatteryConfig
    current_soc_kwh: float
    price_forecast: list[float]
    feed_in_forecast: list[float]
    pv_forecast: list[float]
    consumption_forecast: list[float]
    step_durations_hours: list[float]
    degradation_cost_per_kwh: float
    min_price_spread: float
    pv_dc_forecast: list[float] | None = None
    charge_eff_curve_override: EfficiencyCurve | None = None
    discharge_eff_curve_override: EfficiencyCurve | None = None

    def optimize(self, export_credit: list[float] | None) -> OptimizationResult:
        """Run the optimizer with this credit per kWh of battery export."""
        return optimize_battery_schedule(
            self.battery_config,
            self.current_soc_kwh,
            self.price_forecast,
            self.feed_in_forecast,
            self.pv_forecast,
            self.consumption_forecast,
            self.step_durations_hours,
            self.degradation_cost_per_kwh,
            self.min_price_spread,
            self.pv_dc_forecast,
            self.charge_eff_curve_override,
            self.discharge_eff_curve_override,
            export_credit,
        )


@dataclass(frozen=True)
class _JudgedPlan:
    """A plan priced with the credit its own grid energy earns."""

    result: OptimizationResult
    export_credit: list[float]
    total_cost: float
    credit_eur: float
    objective: float


def grid_shares(
    plan: OptimizationResult,
    inputs: PlanInputs,
    credit: list[float],
    initial_share: float,
) -> list[float]:
    """Follow the plan and return the grid share before each step and at the end.

    Energy charged before the credit applies does not count as grid energy.
    """
    config = inputs.battery_config
    charge_curve = (
        inputs.charge_eff_curve_override or config.charge_efficiency_curve_parsed
    )
    soc = plan.soc_schedule_kwh
    content = BatteryContent(max(0.0, soc[0] - config.min_soc_kwh), initial_share)
    shares = [content.grid_share]
    for t, power_kw in enumerate(plan.power_schedule_kw):
        delta_kwh = soc[t + 1] - soc[t]
        above_min_kwh = max(0.0, soc[t + 1] - config.min_soc_kwh) - content.kwh
        if delta_kwh <= 0 or above_min_kwh <= 0:
            content = content.drawn(-above_min_kwh)
        else:
            from_grid = 0.0
            if power_kw > 0 and credit[t] > 0:
                hours = inputs.step_durations_hours[t]
                ac_stored_kwh = (
                    power_kw * hours * interpolate_efficiency(charge_curve, power_kw)
                )
                # DC panels first charge the battery; the rest covers AC demand.
                dc_pv_kw = inputs.pv_dc_forecast[t] if inputs.pv_dc_forecast else 0.0
                dc_stored_kw = max(0.0, delta_kwh - ac_stored_kwh) / hours
                dc_to_ac_kw = max(
                    0.0, dc_pv_kw - dc_stored_kw / config.pv_dc_efficiency
                )
                net_kw = (
                    inputs.consumption_forecast[t]
                    - inputs.pv_forecast[t]
                    - dc_to_ac_kw * DC_TO_AC_INVERTER_EFFICIENCY
                    + power_kw
                )
                from_grid = min(max(net_kw, 0.0), power_kw) / power_kw
                # The rest was stored by the panels on the DC side.
                from_grid *= min(1.0, ac_stored_kwh / delta_kwh)
            content = content.stored(above_min_kwh, above_min_kwh * from_grid)
        shares.append(content.grid_share)
    return shares


def _judge(
    result: OptimizationResult,
    inputs: PlanInputs,
    credit: list[float],
    initial_share: float,
) -> _JudgedPlan:
    """Price a plan with the credit that its own energy flows earn."""
    config = inputs.battery_config
    shares = grid_shares(result, inputs, credit, initial_share)
    export_credit = [c * share for c, share in zip(credit, shares, strict=True)]
    hurdle = max(0.0, inputs.min_price_spread) / 2.0
    durations = inputs.step_durations_hours

    def cost(credit_forecast: list[float] | None, terminal_price: float) -> float:
        return _calculate_schedule_total_cost(
            battery_config=config,
            power_schedule_kw=result.power_schedule_kw,
            soc_schedule_kwh=result.soc_schedule_kwh,
            price_forecast=inputs.price_forecast,
            feed_in_forecast=inputs.feed_in_forecast,
            pv_forecast=inputs.pv_forecast,
            consumption_forecast=inputs.consumption_forecast,
            step_durations_hours=durations,
            degradation_cost_per_kwh=inputs.degradation_cost_per_kwh,
            terminal_price=terminal_price,
            pv_dc_forecast=inputs.pv_dc_forecast,
            export_credit_forecast=credit_forecast,
        )

    terminal_price = _terminal_price(inputs, export_credit[-1])
    total_cost = cost(export_credit, terminal_price)
    throughput_kwh = sum(
        power
        * hours
        * interpolate_efficiency(config.charge_efficiency_curve_parsed, power)
        if power > 0
        else -power
        * hours
        / interpolate_efficiency(config.discharge_efficiency_curve_parsed, -power)
        for power, hours in zip(result.power_schedule_kw, durations, strict=False)
    )
    return _JudgedPlan(
        result=result,
        export_credit=export_credit,
        total_cost=total_cost,
        credit_eur=cost(None, terminal_price) - total_cost,
        objective=total_cost + throughput_kwh * hurdle,
    )


def _terminal_price(inputs: PlanInputs, export_credit_per_kwh: float) -> float:
    durations = inputs.step_durations_hours
    return credited_terminal_price(
        base_terminal_price(
            inputs.feed_in_forecast,
            durations[1] if len(durations) > 1 else durations[0],
        ),
        export_credit_per_kwh,
        inputs.battery_config,
        inputs.degradation_cost_per_kwh,
        max(0.0, inputs.min_price_spread) / 2.0,
    )


def optimize_with_storage_credit(
    inputs: PlanInputs, credit: list[float], grid_share: float
) -> OptimizationResult:
    """Plan with the storage tax credit, and never worse than without it.

    Which part of an export earns the credit depends on what the plan charged
    before, and the optimizer cannot follow that: its state is the SoC alone.
    So it plans with an assumed grid share per step, first as if everything in
    the battery came from the grid, then with the shares that plan leads to.

    Each plan is then priced with the credit its own energy flows earn, plus
    losses, wear and the user's price spread. A plan made with the credit is
    only used when it beats the plan made without it on those terms.

    Args:
        inputs: The planning problem.
        credit: Credit in EUR/kWh per step, see credit_per_step().
        grid_share: Share of the energy now above min SoC that came from the grid.
    """
    plain = inputs.optimize(None)
    if not plain.power_schedule_kw or not any(c > 0 for c in credit):
        return plain

    without = _judge(plain, inputs, credit, grid_share)
    assumed = credit
    best = without
    for _ in range(_MAX_PASSES):
        plan = _judge(inputs.optimize(assumed), inputs, credit, grid_share)
        if any(plan.export_credit) and plan.objective < best.objective - _MIN_GAIN_EUR:
            best = plan
        if all(
            abs(a - b) < _CREDIT_TOLERANCE
            for a, b in zip(assumed, plan.export_credit, strict=True)
        ):
            break
        assumed = plan.export_credit

    if not any(best.export_credit):
        return plain

    # The schedule keeps the shadow price and the assumed credit of the solve that
    # made it, or hybrid mode would veto a plan with the threshold of another one.
    initial_kwh = inputs.current_soc_kwh - inputs.battery_config.min_soc_kwh
    initial_value = initial_kwh * _terminal_price(inputs, credit[-1] * grid_share)
    filter_cost = best.result.total_cost - (best.result.raw_total_cost or 0.0)
    savings = plain.baseline_cost - initial_value - best.total_cost
    return replace(
        best.result,
        total_cost=best.total_cost,
        savings=savings,
        raw_total_cost=best.total_cost - filter_cost,
        raw_savings=savings + filter_cost,
        solar_shadow_price_eur_kwh=plain.shadow_price_eur_kwh,
        storage_tax_credit_eur=best.credit_eur,
    )
