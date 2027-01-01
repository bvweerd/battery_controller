"""Which mode to execute, given the plan, the prices and the live surplus."""

from __future__ import annotations

import logging
from datetime import datetime

from .battery_model import BatteryConfig, BatteryState
from .const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    ACTION_IDLE,
    MODE_FOLLOW_SCHEDULE,
    MODE_HYBRID,
    MODE_HYBRID_PLUS,
    MODE_MANUAL,
    MODE_ZERO_GRID,
)
from .optimization_calibration import CalibrationScoring
from .optimizer import OptimizationResult

_LOGGER = logging.getLogger(__name__)

# Hybrid mode: when the DP plans charging while the grid is exporting, switch
# to zero_grid (surplus-following) only if the export surplus covers at least
# this fraction of the planned charge power. Below it, the DP evidently wants
# grid charging beyond the surplus and the schedule is followed instead.
_SURPLUS_COVERS_PLAN_FRACTION = 0.8


class ModeResolution(CalibrationScoring):
    """Turns the plan and the control mode into the mode to execute."""

    def _should_capture_surplus(
        self,
        shadow_price_eur_kwh: float,
        current_feed_in: float,
        surplus_kw: float,
    ) -> bool:
        """Return whether PV surplus is worth storing rather than exporting.

        Storing 1 kWh of AC surplus puts ``charge_eff`` kWh in the battery, each
        worth the DP shadow price λ — the marginal value of stored energy given
        the full price and PV forecast. Exporting the same kWh yields the
        current feed-in price. When λ × charge_eff is below the feed-in price,
        the forecast says the battery can be filled more cheaply later (e.g.
        the midday PV peak at low prices), so exporting now is worth more than
        storing.

        Applies a ±5% hysteresis band around the feed-in threshold (same
        pattern as the hybrid discharge decision) so a shadow price hovering
        near the feed-in price doesn't flip the decision every run.

        Args:
            shadow_price_eur_kwh: DP shadow price λ (value per stored kWh).
            current_feed_in: Feed-in price for the step being executed.
            surplus_kw: AC surplus that would be stored, in kW. Prices the
                charge at its curve efficiency instead of a nominal scalar.
        """
        if current_feed_in <= 0:
            # Exporting earns nothing (or costs money): always capture.
            self._last_surplus_capture_decision = "zero_grid"
            return True
        store_value = shadow_price_eur_kwh * self._charge_efficiency_at(surplus_kw)
        if self._last_surplus_capture_decision == "zero_grid":
            should_capture = bool(store_value >= current_feed_in * 0.95)
        else:
            should_capture = bool(store_value >= current_feed_in * 1.05)
        self._last_surplus_capture_decision = (
            "zero_grid" if should_capture else ACTION_IDLE
        )
        return should_capture

    @staticmethod
    def _net_surplus_w(current_grid_w: float, battery_power_w: float) -> float:
        """PV surplus of the house in W, independent of what the battery does.

        The grid meter reads ``load + battery - pv``, so the surplus the house
        actually has is ``pv - load = battery - grid``. Measuring it that way
        matters for every hybrid decision: the raw meter reading includes the
        battery's own action, so a charge started from the DP schedule drives
        the meter positive and makes the surplus look gone — the arbitration
        that should downgrade that charge to zero_grid then never runs again
        (it latches), and a zero_grid capture holding the meter at ~0 W keeps
        reading as "surplus" long after the sun stopped delivering one.

        Positive = PV exceeds consumption (exportable), negative = the house is
        short and needs grid or battery power.

        Args:
            current_grid_w: Grid power in W (positive = import).
            battery_power_w: Battery power in W (positive = charge).
        """
        return battery_power_w - current_grid_w

    def _capturable_surplus_w(self, surplus_w: float) -> float:
        """PV surplus that is left for the battery when zero-grid runs, in W.

        With an export offset the loop leaves that much for the grid, and would
        discharge to reach it when the surplus is smaller. Such a surplus is
        nothing to capture. An import offset adds no surplus: counting it would
        start a charge from the grid while the plan holds the battery.
        """
        return surplus_w + min(0.0, self._zero_grid_offset_w())

    def _should_charge_from_grid(
        self,
        shadow_price_eur_kwh: float,
        current_price: float,
        charge_kw: float,
        degradation_cost_per_kwh: float,
    ) -> bool:
        """Return whether buying the planned charge from the grid is worth it.

        The mirror image of _should_capture_surplus, against the buy price
        instead of the feed-in price. Importing 1 kWh of AC stores
        ``charge_eff`` kWh, so a stored kWh costs ``price / charge_eff`` plus
        the degradation of putting it through the battery. It is worth buying
        while the DP shadow price λ — the marginal value of a stored kWh given
        the whole price and PV forecast — covers that.

        This is what separates the two reasons the DP plans a charge. Planned
        grid arbitrage (a cheap hour) keeps λ above the cost of buying, so the
        schedule is followed and the import is deliberate. A charge planned
        against forecast PV that failed to show up does not: λ then reflects
        that the battery can be filled from the sun later, well below what the
        grid charges now, and importing to keep the plan on paper is a real
        loss (issue #174).

        Applies the same ±5% hysteresis band as the other hybrid thresholds so
        a shadow price hovering near the buy price doesn't flip the decision.

        Args:
            shadow_price_eur_kwh: DP shadow price λ (value per stored kWh).
            current_price: Grid buy price for the step being executed.
            charge_kw: Planned charge power, used to price the charge at its
                curve efficiency instead of a nominal scalar.
            degradation_cost_per_kwh: Battery wear per kWh stored.
        """
        charge_eff = self._charge_efficiency_at(charge_kw)
        cost_per_stored_kwh = (
            current_price / charge_eff if charge_eff > 0 else current_price
        ) + degradation_cost_per_kwh
        if cost_per_stored_kwh <= 0:
            # Free or paid-for import (negative prices): always worth it, and
            # the ±5% band is meaningless on a negative threshold.
            self._last_grid_charge_decision = ACTION_CHARGING
            return True
        if self._last_grid_charge_decision == ACTION_CHARGING:
            worthwhile = bool(shadow_price_eur_kwh >= cost_per_stored_kwh * 0.95)
        else:
            worthwhile = bool(shadow_price_eur_kwh >= cost_per_stored_kwh * 1.05)
        self._last_grid_charge_decision = ACTION_CHARGING if worthwhile else "zero_grid"
        return worthwhile

    def _resolve_controller_mode(
        self,
        effective_mode: str,
        current_grid_w: float,
        battery_power_w: float = 0.0,
    ) -> str:
        """Map effective mode to zero_grid_controller mode.

        For idle mode with PV surplus, upgrades to zero_grid when real-time
        power sensors are available. The surplus is measured as
        ``battery - grid`` (see _net_surplus_w), so it stays valid once the
        upgrade takes effect: a zero_grid capture holds the meter near 0 W,
        which on the raw reading is indistinguishable from "no surplus left".
        The decision is damped with a band of ±zero_grid_deadband_w (the
        user-tunable number entity, default 50 W) around the 0 W crossing,
        remembered across calls: enter zero_grid only once the surplus exceeds
        the band, then stay there until it goes solidly negative.

        Without that band sensor noise around the crossing would flip the mode
        at tick rate; the setpoint deadband does not damp that, because the
        swing between the zero_grid setpoint and idle's 0 W is far larger than
        the deadband.

        The upgrade is suppressed while the last optimizer run found surplus
        capture uneconomical (exporting is worth more than storing per the
        shadow price), so idle genuinely means "export the surplus" — otherwise
        the realtime loop would re-capture the surplus the run just refused.

        Args:
            effective_mode: The resolved mode from optimization logic.
            current_grid_w: Current grid power in W (positive = import).
            battery_power_w: Current battery power in W (positive = charge).

        Returns:
            Controller mode string for ZeroGridController.
        """
        realtime_control = self._realtime_control_enabled

        if effective_mode == "zero_grid":
            return "zero_grid"
        # Upgrade idle → zero_grid only in zero_grid/hybrid/hybrid+ modes (not
        # follow_schedule or manual, where idle must mean truly stop), and only
        # while the last optimizer run found surplus capture economical.
        if effective_mode == ACTION_IDLE:
            upgrade_allowed = (
                self._control_mode not in (MODE_FOLLOW_SCHEDULE, MODE_MANUAL)
                and not self._surplus_capture_blocked
                and realtime_control
            )
            if not upgrade_allowed:
                # Reset the memory so a later upgrade starts from the strict
                # entry threshold rather than the sticky one.
                self._last_idle_upgrade_decision = ACTION_IDLE
                return ACTION_IDLE
            band = self._hybrid_deadband_w()
            surplus_w = self._capturable_surplus_w(
                self._net_surplus_w(current_grid_w, battery_power_w)
            )
            if self._last_idle_upgrade_decision == "zero_grid":
                # Was capturing surplus; keep doing so until it has genuinely
                # disappeared (the house draws more than the PV delivers).
                has_pv_surplus = surplus_w > -band
            else:
                # Was idle; only start capturing once the surplus is solid, so
                # near-zero sensor noise does not trigger it.
                has_pv_surplus = surplus_w > band
            self._last_idle_upgrade_decision = (
                "zero_grid" if has_pv_surplus else ACTION_IDLE
            )
            return "zero_grid" if has_pv_surplus else ACTION_IDLE
        if effective_mode == "manual":
            return "manual"
        if effective_mode in (ACTION_CHARGING, ACTION_DISCHARGING):
            return "follow_schedule"
        return self._control_mode

    def _resolve_effective_mode(
        self,
        result: OptimizationResult,
        current_grid: float,
        resampled_feed_in: list[float] | None,
        hybrid_deadband_w: float,
        battery_power_w: float = 0.0,
        current_price: float = 0.0,
        degradation_cost_per_kwh: float = 0.0,
    ) -> tuple[str, float]:
        """Turn the DP schedule into what the controller should actually do.

        follow_schedule executes the plan verbatim; zero_grid and manual ignore
        it; hybrid and hybrid+ arbitrate between the plan and surplus-following
        per step. Every branch is damped with hysteresis so a value hovering at
        a threshold does not flip the mode on every run.

        All hybrid branches judge the PV surplus as ``battery - grid``
        (_net_surplus_w) rather than as the raw meter reading, so the battery's
        own action does not mask the surplus it is running on.

        Returns:
            (effective_mode, effective_power_kw)
        """
        # Only the hybrid charge branch below can raise the veto; clearing it
        # here keeps it from outliving the run that decided it.
        self._grid_charge_vetoed = False
        if self._control_mode == MODE_ZERO_GRID:
            if self._pv_curtailed:
                # PV is unavailable: follow the DP schedule so the battery charges
                # from the grid at negative prices instead of trying to maintain
                # zero-grid by discharging.
                effective_mode = result.optimal_mode
                effective_power = result.optimal_power_kw
            else:
                effective_mode = "zero_grid"
                effective_power = 0.0
        elif self._control_mode == MODE_MANUAL:
            manual_w = self._get_manual_setpoint_w()
            effective_mode = "manual"
            effective_power = manual_w / 1000  # kW for output sensors
        elif self._control_mode in (MODE_HYBRID, MODE_HYBRID_PLUS):
            # Hybrid: DP schedule for arbitrage, zero_grid for self-consumption.
            # Hybrid+ additionally consults the price forecast (via the shadow
            # price) before storing PV surplus, so surplus is exported when the
            # battery can be filled more cheaply later.
            # Default to allowing capture; the idle and discharge branches
            # overrule it so a block never outlives the run that decided it.
            self._surplus_capture_blocked = False
            # The surplus every branch below reasons about: what the house has
            # spare regardless of what the battery is doing with it.
            surplus_w = self._net_surplus_w(current_grid, battery_power_w)
            if result.optimal_mode == ACTION_IDLE:
                # Optimizer wants to preserve battery capacity.
                # This means: don't charge (even with PV surplus) and don't discharge.
                #
                # Why? Two common cases:
                # 1. High feed-in price now → better to export than store
                # 2. Upcoming expensive periods → preserve capacity for discharge
                #
                # Exception: if there's consumption (grid importing), use zero_grid
                # to reduce import with available PV, without cycling the battery.
                has_upcoming_discharge = any(
                    m == ACTION_DISCHARGING for m in result.mode_schedule[1:]
                )
                # Hysteresis: use a ±hybrid_deadband_w band (the user-tunable
                # zero-grid deadband) around the 0 W crossing so a surplus
                # hovering near zero (e.g. consumption ≈ PV production) doesn't
                # flip idle/zero_grid every realtime tick.
                capturable_w = self._capturable_surplus_w(surplus_w)
                if self._last_hybrid_idle_decision == "zero_grid":
                    # Was capturing surplus; keep doing so until it has
                    # genuinely disappeared.
                    has_pv_surplus = capturable_w > -hybrid_deadband_w
                else:
                    # Was idle; only start capturing once surplus is solid.
                    has_pv_surplus = capturable_w > hybrid_deadband_w
                # Hybrid+: check the forecast before capturing surplus. The
                # shadow price λ already prices in upcoming cheap-surplus hours
                # (e.g. the midday PV peak at low prices): when λ × sqrt(RTE)
                # is below the current feed-in price, exporting now is worth
                # more than storing, so surplus capture is blocked.
                capture_blocked = False
                if self._control_mode == MODE_HYBRID_PLUS:
                    current_feed_in = self._current_feed_in_price(resampled_feed_in)
                    capture_blocked = not self._should_capture_surplus(
                        result.surplus_value_eur_kwh,
                        current_feed_in,
                        max(0.0, surplus_w) / 1000.0,
                    )
                self._surplus_capture_blocked = capture_blocked
                if has_upcoming_discharge and not has_pv_surplus:
                    # Preserve capacity (discharge planned, no PV surplus)
                    effective_mode = ACTION_IDLE
                elif capture_blocked and has_pv_surplus:
                    # Hybrid+: export the surplus at the current feed-in price
                    # instead of storing it; the DP schedule charges later when
                    # surplus is cheaper.
                    effective_mode = ACTION_IDLE
                else:
                    # Either no discharge planned, or PV surplus to capture
                    effective_mode = "zero_grid"
                self._last_hybrid_idle_decision = effective_mode
                effective_power = 0.0
            elif result.optimal_mode == ACTION_DISCHARGING:
                # Decide: full-rate export vs zero_grid (self-consumption only).
                # Use shadow price as the threshold: net value per kWh stored =
                # delivered value × discharge_eff at the planned power — the
                # same efficiency the DP priced this action with. If that
                # exceeds the shadow price (the value of keeping the energy for
                # future use), discharging now is better.
                #
                # Hysteresis (P3.1): apply a ±5% band around the threshold to prevent
                # oscillation when shadow_price ≈ net_sell_value.
                # • Was discharging → continue unless net_sell_value < threshold × 0.95
                # • Was not discharging → start only if net_sell_value ≥ threshold × 1.05
                current_feed_in = self._current_feed_in_price(resampled_feed_in)
                # Value each delivered kWh by where it goes: the part that
                # covers the house's own shortfall displaces import at the buy
                # price, only the remainder is exported at the feed-in price.
                # Pricing all of it at feed-in (as before) vetoed planned
                # self-consumption discharges while the house imported at the
                # peak price. Same split as the oscillation filter's
                # get_discharge_value.
                discharge_kw = abs(result.optimal_power_kw)
                to_self_kw = min(discharge_kw, max(0.0, -surplus_w) / 1000.0)
                export_value = current_feed_in + result.current_export_credit
                delivered_value = (
                    (
                        to_self_kw * current_price
                        + (discharge_kw - to_self_kw) * export_value
                    )
                    / discharge_kw
                    if discharge_kw > 0
                    else export_value
                )
                net_sell_value = delivered_value * self._discharge_efficiency_at(
                    result.optimal_power_kw
                )
                threshold = result.shadow_price_eur_kwh
                if self._last_hybrid_decision == ACTION_DISCHARGING:
                    should_discharge = net_sell_value >= threshold * 0.95
                else:
                    should_discharge = net_sell_value >= threshold * 1.05

                if should_discharge:
                    effective_mode = ACTION_DISCHARGING
                    effective_power = result.optimal_power_kw
                    self._last_hybrid_decision = ACTION_DISCHARGING
                    self._surplus_capture_blocked = False
                else:
                    # Shadow price > sell value: energy is more valuable later.
                    # That is a decision to *hold*, so falling back to zero_grid
                    # unconditionally would be a contradiction: zero_grid buys
                    # PV surplus that would otherwise be exported, at the cost
                    # of the feed-in price the veto just refused to sell at.
                    # Only capture the surplus when storing it actually beats
                    # exporting it (λ × charge_eff ≥ feed_in); otherwise hold
                    # and let the surplus go to the grid. Unlike the idle
                    # branch, this test runs in plain hybrid too — hybrid's
                    # unconditional surplus capture applies when the DP has no
                    # opinion, not when it is overruling an explicit plan.
                    capture = self._should_capture_surplus(
                        result.surplus_value_eur_kwh,
                        current_feed_in,
                        max(0.0, surplus_w) / 1000.0,
                    )
                    effective_mode = "zero_grid" if capture else ACTION_IDLE
                    effective_power = 0.0
                    self._last_hybrid_decision = effective_mode
                    self._surplus_capture_blocked = not capture
            elif result.optimal_mode == ACTION_CHARGING:
                effective_mode, effective_power = self._resolve_charge_mode(
                    result,
                    surplus_w,
                    self._current_feed_in_price(resampled_feed_in),
                    current_price,
                    degradation_cost_per_kwh,
                    hybrid_deadband_w,
                )
            else:
                effective_mode = result.optimal_mode
                effective_power = result.optimal_power_kw
        else:
            # follow_schedule: execute DP schedule exactly
            effective_mode = result.optimal_mode
            effective_power = result.optimal_power_kw

        return effective_mode, effective_power

    def _resolve_charge_mode(
        self,
        result: OptimizationResult,
        surplus_w: float,
        current_feed_in: float,
        current_price: float,
        degradation_cost_per_kwh: float,
        deadband_w: float,
    ) -> tuple[str, float]:
        """Arbitrate a planned charge between the DP schedule and the surplus.

        Runs whichever way the grid meter points. The earlier version only ran
        while the grid was exporting, which left the one case that needs it
        uncovered: a charge planned against forecast PV that failed to arrive
        imports from the grid, which makes the meter positive, which skipped
        this arbitration entirely and followed the plan to the end of the price
        period (issue #174).

        In order:
        1. Negative feed-in — exporting costs money, so keep a commanded charge
           (curtailing PV would otherwise deadlock zero_grid at ~0 W), capped at
           the surplus so it is still paid for by the sun and not by the grid.
        2. The surplus covers (most of) the plan — zero_grid tracks the real
           surplus instead of a fixed setpoint that imports whenever a cloud
           passes.
        3. Buying the rest is worth it per the shadow price — follow the
           schedule; this is the planned grid arbitrage the DP asked for.
        4. Otherwise the import is not justified: capture whatever surplus
           there is (zero_grid), or hold at idle when there is none.

        Both coverage and surplus tests carry the usual hysteresis so a value
        hovering at a threshold doesn't flip the mode every tick.

        Args:
            result: The optimization result being executed.
            surplus_w: House PV surplus in W (see _net_surplus_w).
            current_feed_in: Feed-in price for the step being executed.
            current_price: Grid buy price for the step being executed.
            degradation_cost_per_kwh: Battery wear per kWh stored.
            deadband_w: Hysteresis band in W (the zero-grid deadband).

        Returns:
            (effective_mode, effective_power_kw)
        """
        plan_w = result.optimal_power_kw * 1000
        if current_feed_in < 0 and surplus_w > 0:
            # Negative feed-in: exporting costs money. Keep a commanded charge
            # rather than zero_grid, so curtailing PV (grid → ~0) doesn't cause
            # a zero_grid deadlock that stops charging.
            #
            # The command is capped at the surplus the house actually has,
            # though. A negative feed-in price says exporting is worthless; it
            # says nothing about what importing costs, and the buy price is
            # usually still positive. Following the plan verbatim on a surplus
            # that is short of it therefore buys the difference — the case
            # reported on issue #174: a planned PV charge held at full power
            # through scattered cloud, importing at the buy price the whole
            # time. Rule 3 is what decides that buying is justified, so it is
            # consulted before the cap applies.
            if surplus_w >= plan_w or self._should_charge_from_grid(
                result.shadow_price_eur_kwh,
                current_price,
                result.optimal_power_kw,
                degradation_cost_per_kwh,
            ):
                self._last_hybrid_charge_decision = ACTION_CHARGING
                return ACTION_CHARGING, result.optimal_power_kw
            # Charging exactly the surplus is self-correcting: the grid settles
            # at ~0 W, and as PV recovers the surplus (battery - grid) grows
            # with it, so the setpoint climbs back to the plan on its own.
            self._grid_charge_vetoed = True
            _LOGGER.debug(
                "Hybrid charge capped to surplus at negative feed-in: "
                "plan %.0f W, surplus %.0f W, price %.3f, shadow price %.3f",
                plan_w,
                surplus_w,
                current_price,
                result.shadow_price_eur_kwh,
            )
            self._last_hybrid_charge_decision = ACTION_CHARGING
            return ACTION_CHARGING, surplus_w / 1000

        # From here on the surplus is what zero_grid would store.
        surplus_w = self._capturable_surplus_w(surplus_w)

        # Hysteresis: apply a ±5% band around the coverage threshold (same
        # pattern as the discharge decision) so PV surplus hovering near
        # _SURPLUS_COVERS_PLAN_FRACTION of the planned charge power doesn't
        # flip zero_grid/charging every tick.
        # • Was zero_grid → stay unless surplus drops below 95% of threshold
        # • Was charging → switch only once surplus reaches 105% of threshold
        if self._last_hybrid_charge_decision == "zero_grid":
            coverage_threshold = _SURPLUS_COVERS_PLAN_FRACTION * 0.95
        else:
            coverage_threshold = _SURPLUS_COVERS_PLAN_FRACTION * 1.05
        if surplus_w >= plan_w * coverage_threshold:
            # PV surplus covers (most of) the planned charge: use zero_grid to
            # dynamically match the actual surplus instead of fixed-rate
            # charging. Fixed charging may import from grid when clouds pass.
            self._last_hybrid_charge_decision = "zero_grid"
            return "zero_grid", 0.0

        if self._should_charge_from_grid(
            result.shadow_price_eur_kwh,
            current_price,
            result.optimal_power_kw,
            degradation_cost_per_kwh,
        ):
            # The DP planned substantially more charging than the current
            # surplus and the shadow price justifies buying the difference —
            # e.g. a cheap price hour that happens to coincide with a small PV
            # surplus. Zero_grid would forfeit that arbitrage, so follow the
            # schedule.
            self._last_hybrid_charge_decision = ACTION_CHARGING
            return ACTION_CHARGING, result.optimal_power_kw

        # The plan counted on PV that is not there, and grid power is worth
        # less stored than it costs to buy. Never import for it: charge on
        # whatever surplus exists, and hold when there is none. The DP charges
        # later, when the sun (or a cheaper hour) delivers.
        self._grid_charge_vetoed = True
        if self._last_hybrid_charge_decision == "zero_grid":
            surplus_present = surplus_w > -deadband_w
        else:
            surplus_present = surplus_w > deadband_w
        _LOGGER.debug(
            "Hybrid charge veto: plan %.0f W, surplus %.0f W, price %.3f, "
            "shadow price %.3f -> %s",
            plan_w,
            surplus_w,
            current_price,
            result.shadow_price_eur_kwh,
            "zero_grid" if surplus_present else ACTION_IDLE,
        )
        self._last_hybrid_charge_decision = (
            "zero_grid" if surplus_present else ACTION_IDLE
        )
        return ("zero_grid", 0.0) if surplus_present else (ACTION_IDLE, 0.0)

    def _apply_commitment_filter(
        self,
        effective_mode: str,
        effective_power: float,
        *,
        battery_state: BatteryState,
        battery_config: BatteryConfig,
        current_price: float,
        current_step_start: datetime | None,
        degradation_cost_per_kwh: float,
        min_spread: float,
    ) -> tuple[str, float, bool, str]:
        """Hold an active charge/discharge unless the economics really changed.

        Re-optimizing every 15 minutes within one price period would otherwise
        produce erratic setpoints; the commitment is only released when the
        price moves past the same spread the post-DP oscillation filter uses,
        when the SoC hits a limit, or when the plan reverses direction.

        Returns:
            (effective_mode, effective_power_kw, commitment_locked, reason)
        """
        commitment_locked = False
        commitment_reason = ""
        if self._control_mode not in (MODE_ZERO_GRID, MODE_MANUAL):
            sqrt_rte = battery_config.round_trip_efficiency**0.5
            # Same economics as the post-DP oscillation filter in optimizer.py:
            # min_arbitrage_spread = (2 x degradation + min_spread) / sqrt(RTE).
            commit_spread = (2.0 * degradation_cost_per_kwh + min_spread) / sqrt_rte
            # A band of 2 % of the usable range on both ends. Multiplying the
            # limits themselves made the band asymmetric (20 Wh at a 1 kWh
            # floor, 180 Wh at a 9 kWh ceiling) and zero at min_soc = 0 %.
            soc_margin_kwh = 0.02 * max(
                0.0, battery_config.max_soc_kwh - battery_config.min_soc_kwh
            )
            soc_at_limit = (
                battery_state.soc_kwh <= battery_config.min_soc_kwh + soc_margin_kwh
                or battery_state.soc_kwh >= battery_config.max_soc_kwh - soc_margin_kwh
            )
            same_price_period = (
                current_step_start is not None
                and current_step_start == self._committed_step_start
            )
            direction_flip = (
                self._committed_action == ACTION_CHARGING
                and effective_mode == ACTION_DISCHARGING
            ) or (
                self._committed_action == ACTION_DISCHARGING
                and effective_mode == ACTION_CHARGING
            )
            if self._committed_action == ACTION_CHARGING:
                price_jumped = current_price > self._committed_price + commit_spread
            elif self._committed_action == ACTION_DISCHARGING:
                price_jumped = current_price < self._committed_price - commit_spread
            else:
                price_jumped = False

            if (
                self._committed_action in (ACTION_CHARGING, ACTION_DISCHARGING)
                and same_price_period
                and not price_jumped
                and not soc_at_limit
                and not direction_flip
                # A vetoed grid charge is not the 15-min re-planning jitter the
                # commitment exists to damp — it is a measurement saying the
                # plan's PV never arrived. Holding it would import for the rest
                # of the price period.
                and not self._grid_charge_vetoed
            ):
                if effective_mode == self._committed_action:
                    # Same direction within the same price period: lock power so
                    # the 15-min re-optimizations don't produce erratic setpoints.
                    _LOGGER.debug(
                        "Commitment filter: locking %s power at %.0fW "
                        "(price Δ=%.3f < commit_spread=%.3f)",
                        self._committed_action,
                        self._committed_power * 1000,
                        abs(current_price - self._committed_price),
                        commit_spread,
                    )
                    effective_power = self._committed_power
                    commitment_locked = True
                    commitment_reason = "power_locked"
                elif effective_mode == ACTION_IDLE:
                    # Prevent switching an active charge/discharge to idle.
                    _LOGGER.debug(
                        "Commitment filter: keeping %s (price Δ=%.3f < commit_spread=%.3f, "
                        "soc_at_limit=%s)",
                        self._committed_action,
                        abs(current_price - self._committed_price),
                        commit_spread,
                        soc_at_limit,
                    )
                    effective_mode = self._committed_action
                    effective_power = self._committed_power
                    commitment_locked = True
                    commitment_reason = "idle_suppressed"
                else:
                    # Direction flip bypassed the guard — update commitment.
                    self._committed_action = effective_mode
                    self._committed_price = current_price
                    self._committed_power = effective_power
                    self._committed_step_start = current_step_start
            else:
                self._committed_action = effective_mode
                self._committed_price = current_price
                self._committed_power = effective_power
                self._committed_step_start = current_step_start

        return effective_mode, effective_power, commitment_locked, commitment_reason
