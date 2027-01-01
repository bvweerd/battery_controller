"""Tests for the mode resolution of the optimization coordinator."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from custom_components.battery_controller.battery_model import (
    BatteryConfig,
    BatteryState,
)
from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    ACTION_DISCHARGING,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CONTROL_MODE,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_SOC_PERCENT,
    CONF_MIN_SOC_PERCENT,
    CONF_OPTIMIZATION_INTERVAL_MINUTES,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_PRICE_SENSOR,
    CONF_ROUND_TRIP_EFFICIENCY,
    MODE_FOLLOW_SCHEDULE,
    MODE_HYBRID,
    MODE_HYBRID_PLUS,
    MODE_ZERO_GRID,
)
from custom_components.battery_controller.coordinator_optimization import (
    OptimizationCoordinator,
)
from custom_components.battery_controller.optimizer import OptimizationResult

from .optimization_helpers import (
    _CURVE_BATTERY,
    _discharge_plan_result,
    _discharge_result,
    _idle_plan_result,
    _make_coordinator,
    _make_fake_result,
    _run_hybrid_charge_case,
    _run_hybrid_mode_sequence,
    _run_hybrid_realtime_charge_tick,
)


@pytest.mark.asyncio
async def test_follow_schedule_commitment_locks_published_setpoint(
    hass, optimization_run
):
    """Within one price period the published setpoint stays put.

    The DP re-plans every run; without the commitment filter follow_schedule
    would publish a different power each time inside the same price period.
    """
    h = optimization_run(min_soc_percent=12.0)
    h.now = datetime(2026, 3, 20, 11, 12, 0, tzinfo=timezone.utc)
    h.prices = [0.20, 0.20]
    h.price_interval = 15
    h.price_start_times = [h.now, h.now.replace(minute=15)]
    h.step_durations = [0.2, 0.25]
    h.battery_state = BatteryState(
        soc_kwh=2.0, soc_percent=25.0, power_kw=0.0, mode="idle"
    )
    h.consumption = [0.0, 0.0]
    h.control_action = {"target_power_kw": 1.2, "target_power_w": 1200.0}
    h.result = _make_fake_result(
        power_schedule_kw=[0.3, 0.4],
        mode_schedule=["charging", "charging"],
        soc_schedule_kwh=[2.0, 2.08],
        optimal_power_kw=0.4,
        optimal_mode="charging",
        price_forecast=[0.20, 0.20],
    )

    coord = h.coord
    coord._committed_action = "charging"
    coord._committed_power = 1.2
    coord._committed_price = 0.20
    coord._committed_step_start = h.now

    data = await h.run()

    # Raw DP recommendation is 0.4 kW, but the published setpoint stays 1.2 kW.
    assert data["schedule_power_kw"] == 0.4
    assert data["optimal_power_kw"] == 1.2
    assert data["control_action"]["target_power_kw"] == 1.2
    assert data["battery_setpoints"]["bat1"] == 1.2


@pytest.mark.asyncio
async def test_mode_switch_resets_commitment(hass):
    """Switching control mode must reset commitment state to prevent stale locks."""
    weather_coordinator = MagicMock()
    weather_coordinator.data = {}

    forecast_coordinator = MagicMock()
    forecast_coordinator.data = {
        "pv_forecast_kw": [0.0],
        "consumption_forecast_kw": [0.0],
        "current_pv_kw": 0.0,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.0,
    }

    config = {
        "entry_id": "test-entry",
        CONF_PRICE_SENSOR: "sensor.test_price",
        CONF_CONTROL_MODE: MODE_FOLLOW_SCHEDULE,
        CONF_OPTIMIZATION_INTERVAL_MINUTES: 15,
        CONF_FIXED_FEED_IN_PRICE: 0.04,
        CONF_POWER_CONSUMPTION_SENSORS: [],
        CONF_POWER_PRODUCTION_SENSORS: [],
        "battery_subentries": [
            (
                "bat1",
                {
                    CONF_MAX_CHARGE_POWER_KW: 1.2,
                    CONF_MAX_DISCHARGE_POWER_KW: 1.2,
                    CONF_ROUND_TRIP_EFFICIENCY: 0.90,
                    CONF_MIN_SOC_PERCENT: 10.0,
                    CONF_MAX_SOC_PERCENT: 100.0,
                    CONF_BATTERY_SOC_SENSOR: "sensor.test_soc",
                },
            )
        ],
    }

    coordinator = OptimizationCoordinator(
        hass, weather_coordinator, forecast_coordinator, config
    )

    # Simulate active commitment from a follow_schedule run
    fixed_now = datetime(2026, 3, 20, 11, 0, 0, tzinfo=timezone.utc)
    coordinator._committed_action = "charging"
    coordinator._committed_power = 1.2
    coordinator._committed_price = 0.25
    coordinator._committed_step_start = fixed_now

    # Switch to hybrid mode
    coordinator.control_mode = MODE_HYBRID

    assert coordinator._committed_action == "idle"
    assert coordinator._committed_power == 0.0
    assert coordinator._committed_price == 0.0
    assert coordinator._committed_step_start is None

    # Switch to zero_grid mode
    coordinator._committed_action = "discharging"
    coordinator._committed_power = 0.8
    coordinator.control_mode = MODE_ZERO_GRID

    assert coordinator._committed_action == "idle"
    assert coordinator._committed_power == 0.0

    # Mode switch must also reset cached setpoint so the real-time loop does
    # not apply stale setpoints from the previous mode while re-optimizing.
    coordinator._effective_mode = "zero_grid"
    coordinator._controller_schedule_w = 1200.0
    coordinator.control_mode = MODE_HYBRID

    assert coordinator._effective_mode == "idle"
    assert coordinator._controller_schedule_w == 0.0

    # Mode switch must mark the next optimization run as triggered by a mode change.
    assert coordinator._optimization_trigger_source == "mode_change"

    # Re-selecting the already-active mode is a no-op: it must NOT reset the
    # commitment filter or force the real-time loop through an idle setpoint
    # (e.g. an automation periodically calling select.select_option).
    coordinator._committed_action = "charging"
    coordinator._committed_power = 1.2
    coordinator._committed_price = 0.25
    coordinator._committed_step_start = fixed_now
    coordinator._effective_mode = "charging"
    coordinator._controller_schedule_w = 1200.0
    coordinator._optimization_trigger_source = "price_boundary"

    coordinator.control_mode = MODE_HYBRID  # same as current mode

    assert coordinator._committed_action == "charging"
    assert coordinator._committed_power == 1.2
    assert coordinator._committed_price == 0.25
    assert coordinator._committed_step_start == fixed_now
    assert coordinator._effective_mode == "charging"
    assert coordinator._controller_schedule_w == 1200.0
    assert coordinator._optimization_trigger_source == "price_boundary"


def test_resolve_controller_mode(hass):
    """_resolve_controller_mode returns correct mode string."""

    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.c"]

    # zero_grid effective mode → "zero_grid"
    assert coord._resolve_controller_mode("zero_grid", 100.0) == "zero_grid"

    # idle in non-follow/non-manual mode with a solid export surplus (beyond the
    # deadband band) → upgrade to zero_grid
    coord._control_mode = MODE_ZERO_GRID
    assert coord._resolve_controller_mode("idle", -200.0) == "zero_grid"

    # idle in follow_schedule mode → stays idle

    coord._control_mode = MODE_FOLLOW_SCHEDULE
    assert coord._resolve_controller_mode("idle", -200.0) == "idle"

    # manual mode
    assert coord._resolve_controller_mode("manual", 0.0) == "manual"

    # charging
    assert coord._resolve_controller_mode("charging", 0.0) == "follow_schedule"

    # discharging
    assert coord._resolve_controller_mode("discharging", 0.0) == "follow_schedule"


def test_resolve_controller_mode_idle_upgrade_hysteresis(hass):
    """The realtime idle→zero_grid upgrade is damped by the deadband band.

    Regression: the 15-min run damps its own idle/zero_grid decision, but the
    realtime loop re-derives the controller mode from the live grid reading on
    every tick. With a bare `current_grid_w < 0` test, a surplus appearing
    mid-period made the battery absorb it, which drove the grid to ~0 W, which
    read as "no surplus", which stopped the charge — flipping every tick until
    the next optimizer run.
    """

    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    coord._power_consumption_sensors = ["sensor.c"]
    band = coord._hybrid_deadband_w()

    # Near-zero import noise must not trigger the upgrade.
    assert coord._resolve_controller_mode("idle", -band / 2) == "idle"

    # A solid surplus does.
    assert coord._resolve_controller_mode("idle", -band * 4) == "zero_grid"

    # Now the battery absorbs it and the grid settles near zero. The mode must
    # hold rather than flipping back — this is the oscillation being damped.
    for grid_w in (-band / 2, 0.0, band / 2):
        assert coord._resolve_controller_mode("idle", grid_w) == "zero_grid"

    # Only once the grid climbs solidly positive has the surplus really gone.
    assert coord._resolve_controller_mode("idle", band * 4) == "idle"

    # And re-entry needs a solid surplus again, not just a dip below zero.
    assert coord._resolve_controller_mode("idle", -band / 2) == "idle"


def test_resolve_controller_mode_idle_upgrade_reads_surplus_through_battery(hass):
    """The upgrade decision must survive the battery hiding the surplus.

    While capturing, the zero-grid loop holds the meter at ~0 W, so the raw
    reading cannot tell "still 2 kW of sun" from "sun gone, house balanced".
    Measured as battery - grid it can: the capture continues while the surplus
    is real, and stops once the house is genuinely short.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    coord._power_consumption_sensors = ["sensor.c"]
    band = coord._hybrid_deadband_w()

    # Enter on a solid surplus, battery still idle.
    assert coord._resolve_controller_mode("idle", -band * 4, 0.0) == "zero_grid"

    # Capturing 2 kW of surplus: the meter sits at ~0 W but the surplus is real.
    assert coord._resolve_controller_mode("idle", 0.0, 2000.0) == "zero_grid"

    # The sun drops and the loop discharges to cover the house instead. That is
    # not a surplus, so the capture must stop.
    assert coord._resolve_controller_mode("idle", 0.0, -800.0) == "idle"


def test_resolve_controller_mode_idle_upgrade_resets_when_blocked(hass):
    """A blocked upgrade resets the memory to the strict entry threshold."""
    from custom_components.battery_controller.const import (
        MODE_FOLLOW_SCHEDULE,
        MODE_HYBRID,
    )

    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    coord._power_consumption_sensors = ["sensor.c"]
    band = coord._hybrid_deadband_w()

    assert coord._resolve_controller_mode("idle", -band * 4) == "zero_grid"

    # Switching to follow_schedule blocks the upgrade and clears the memory.
    coord._control_mode = MODE_FOLLOW_SCHEDULE
    assert coord._resolve_controller_mode("idle", -band * 4) == "idle"

    # Back in hybrid, a grid inside the band must not resume zero_grid.
    coord._control_mode = MODE_HYBRID
    assert coord._resolve_controller_mode("idle", -band / 2) == "idle"


def test_resolve_controller_mode_control_mode_fallback(hass):
    """_resolve_controller_mode returns control_mode for unhandled effective modes."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID

    # "zero_grid" as effective_mode falls through all if-branches
    result = coord._resolve_controller_mode("zero_grid", 100.0)
    assert result == MODE_ZERO_GRID


def test_resolve_controller_mode_unknown_effective_mode(hass):
    """_resolve_controller_mode returns control_mode for an unknown effective mode."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    coord._power_consumption_sensors = []

    # Any mode string that doesn't match the known branches falls through to line 636
    result = coord._resolve_controller_mode("unknown_mode", 0.0)
    assert result == MODE_HYBRID


@pytest.mark.asyncio
async def test_realtime_tick_caps_charge_at_surplus_on_negative_feed_in(
    hass, monkeypatch
):
    """The cap reaches the controller within a tick, not at the next run.

    Cached plan 1.2 kW, battery running it, 0.5 kW coming from the grid: the
    surplus is 0.7 kW and the negative feed-in price does not make the import
    worth it, so the setpoint must follow the surplus.
    """
    captured = await _run_hybrid_realtime_charge_tick(
        hass,
        monkeypatch,
        grid_w=500.0,
        battery_power_kw=1.2,
        shadow_price=0.06,
        feed_in_price=-0.05,
    )
    assert captured["mode"] == "follow_schedule"
    assert captured["dp_schedule_w"] == pytest.approx(700.0)


@pytest.mark.asyncio
async def test_realtime_tick_restores_plan_when_surplus_returns(hass, monkeypatch):
    """Once PV covers the plan again, the tick returns to the committed power."""
    captured = await _run_hybrid_realtime_charge_tick(
        hass,
        monkeypatch,
        grid_w=-300.0,
        battery_power_kw=1.2,
        shadow_price=0.06,
        feed_in_price=-0.05,
    )
    assert captured["mode"] == "follow_schedule"
    assert captured["dp_schedule_w"] == pytest.approx(1200.0)


@pytest.mark.asyncio
async def test_hybrid_small_surplus_follows_charge_schedule(hass, monkeypatch):
    """A 0.2 kW export surplus must not downgrade a 3 kW planned grid charge."""
    data = await _run_hybrid_charge_case(hass, monkeypatch, grid_w=-200.0)
    assert data["optimal_mode"] == "charging"
    assert data["optimal_power_kw"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_hybrid_large_surplus_uses_zero_grid(hass, monkeypatch):
    """When the surplus covers the planned charge, zero_grid follows the surplus."""
    data = await _run_hybrid_charge_case(hass, monkeypatch, grid_w=-3500.0)
    assert data["optimal_mode"] == "zero_grid"


@pytest.mark.asyncio
async def test_hybrid_charge_without_surplus_vetoes_grid_import(hass, monkeypatch):
    """A planned PV charge the sun did not deliver must not import (issue #174).

    The plan was made on forecast PV, so the shadow price (0.06) sits below the
    cost of buying a stored kWh at 0.10. Importing to keep the plan on paper is
    a loss, and the grid reading is positive, which used to skip the whole
    arbitration and follow the schedule.
    """
    data = await _run_hybrid_charge_case(
        hass, monkeypatch, grid_w=300.0, shadow_price=0.06
    )
    assert data["optimal_mode"] == "idle"
    assert data["optimal_power_kw"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_hybrid_charge_veto_captures_partial_surplus(hass, monkeypatch):
    """With PV short of the plan, charge on the surplus instead of importing.

    The reporter's case: a 3 kW plan, 0.9 kW of real surplus. Neither following
    the schedule (0.9 kW of import) nor idling (0.9 kW exported at the feed-in
    price while the DP wants the energy) is right — zero_grid charges exactly
    what the sun delivers.
    """
    data = await _run_hybrid_charge_case(
        hass, monkeypatch, grid_w=-900.0, shadow_price=0.06
    )
    assert data["optimal_mode"] == "zero_grid"


@pytest.mark.asyncio
async def test_negative_feed_in_charge_caps_at_surplus(hass, monkeypatch):
    """A negative feed-in price is no licence to import (issue #174).

    Exporting costs money, so the charge stays commanded rather than dropping
    to zero_grid — but the 3 kW plan counted on PV that scattered cloud did not
    deliver, and the 0.9 kW that did arrive is all it may run on. The buy price
    is still positive, and at λ = 0.06 buying the missing 2.1 kW is a loss.
    """
    data = await _run_hybrid_charge_case(
        hass,
        monkeypatch,
        grid_w=-900.0,
        shadow_price=0.06,
        feed_in_price=-0.05,
    )
    assert data["optimal_mode"] == "charging"
    assert data["optimal_power_kw"] == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_negative_feed_in_capped_charge_keeps_plan_to_return_to(
    hass, monkeypatch
):
    """The capped power must not become the setpoint the realtime loop returns to.

    Storing it would latch the trim: the tick caps its own result with this
    value, so the charge could never climb back to the plan once the sun covers
    it again.
    """
    data = await _run_hybrid_charge_case(
        hass,
        monkeypatch,
        grid_w=-900.0,
        shadow_price=0.06,
        feed_in_price=-0.05,
    )
    assert data["optimal_power_kw"] == pytest.approx(0.9)
    assert data["coordinator"]._scheduled_charge_w == pytest.approx(3000.0)


@pytest.mark.asyncio
async def test_negative_feed_in_full_surplus_follows_schedule(hass, monkeypatch):
    """With the surplus covering the plan, the whole plan is charged from PV."""
    data = await _run_hybrid_charge_case(
        hass,
        monkeypatch,
        grid_w=-3200.0,
        shadow_price=0.06,
        feed_in_price=-0.05,
    )
    assert data["optimal_mode"] == "charging"
    assert data["optimal_power_kw"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_negative_feed_in_import_kept_when_grid_charging_pays(hass, monkeypatch):
    """Planned grid arbitrage still runs at full power under a negative feed-in."""
    data = await _run_hybrid_charge_case(
        hass,
        monkeypatch,
        grid_w=-900.0,
        shadow_price=0.30,
        feed_in_price=-0.05,
    )
    assert data["optimal_mode"] == "charging"
    assert data["optimal_power_kw"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_hybrid_charge_follows_schedule_when_grid_charging_pays(
    hass, monkeypatch
):
    """Planned grid arbitrage keeps importing: λ covers the buy price."""
    data = await _run_hybrid_charge_case(
        hass, monkeypatch, grid_w=300.0, shadow_price=0.30
    )
    assert data["optimal_mode"] == "charging"
    assert data["optimal_power_kw"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_hybrid_plus_charge_veto_matches_hybrid(hass, monkeypatch):
    """The charge arbitration is shared: hybrid+ vetoes the same import."""
    data = await _run_hybrid_charge_case(
        hass,
        monkeypatch,
        grid_w=300.0,
        shadow_price=0.06,
        control_mode=MODE_HYBRID_PLUS,
    )
    assert data["optimal_mode"] == "idle"


@pytest.mark.asyncio
async def test_hybrid_charge_surplus_seen_through_own_charging(hass, monkeypatch):
    """The battery's own charge must not mask the surplus it runs on.

    Charging at 3 kW on 3.5 kW of surplus reads as 0.5 kW of *import* on the
    meter. Measured raw that looks like "no surplus" and the arbitration never
    re-runs; measured as battery - grid the surplus is still there and
    zero_grid keeps tracking it.
    """
    data = await _run_hybrid_charge_case(
        hass, monkeypatch, grid_w=-500.0, battery_power_kw=3.0
    )
    assert data["optimal_mode"] == "zero_grid"


@pytest.mark.asyncio
async def test_hybrid_charge_veto_releases_commitment(hass, monkeypatch):
    """The veto must not be suppressed by an active charge commitment.

    Without the exemption the commitment filter turns the vetoed idle back into
    charging for the rest of the price period — exactly the "sticking to the
    schedule" the issue describes.
    """
    coord = _make_coordinator(hass)
    coord.control_mode = MODE_HYBRID
    step_start = datetime(2026, 3, 21, 13, 0, 0, tzinfo=timezone.utc)
    coord._committed_action = "charging"
    coord._committed_price = 0.10
    coord._committed_power = 1.2
    coord._committed_step_start = step_start
    coord._grid_charge_vetoed = True

    mode, power, locked, reason = coord._apply_commitment_filter(
        "idle",
        0.0,
        battery_state=BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=1.2, mode="charging"
        ),
        battery_config=coord.battery_config,
        current_price=0.10,
        current_step_start=step_start,
        degradation_cost_per_kwh=0.01,
        min_spread=0.02,
    )

    assert mode == "idle"
    assert power == pytest.approx(0.0)
    assert not locked
    assert reason == ""


@pytest.mark.asyncio
async def test_hybrid_charge_surplus_hysteresis_prevents_flicker(hass, monkeypatch):
    """PV surplus hovering around the 80% coverage threshold must not flip the
    effective mode every realtime tick.

    Planned charge is 3 kW, so the coverage threshold is 2400 W. The first
    tick has a solid 2600 W surplus (enters zero_grid). The second tick drops
    to 2350 W: below the raw 2400 W threshold, but within the ±5% hysteresis
    band, so it must stay in zero_grid rather than flicker back to charging.
    """
    fake_result = OptimizationResult(
        power_schedule_kw=[3.0, 0.0],
        mode_schedule=["charging", "idle"],
        soc_schedule_kwh=[5.0, 7.8, 7.8],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=3.0,
        optimal_mode="charging",
        shadow_price_eur_kwh=0.15,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )
    modes = await _run_hybrid_mode_sequence(
        hass, monkeypatch, fake_result, grid_sequence=[-2600.0, -2350.0]
    )
    assert modes == ["zero_grid", "zero_grid"]


@pytest.mark.asyncio
async def test_hybrid_idle_zero_grid_hysteresis_prevents_flicker(hass, monkeypatch):
    """Grid power hovering near 0 W must not flip idle/zero_grid every tick.

    The optimizer wants idle (preserve capacity for an upcoming discharge).
    The first tick has a solid PV surplus (-100 W, below the default -50 W
    zero-grid-deadband band) so it enters zero_grid. The second tick is a
    small positive import (20 W) — within the ±50 W deadband — so it must
    stay in zero_grid rather than flicker back to idle.
    """
    fake_result = OptimizationResult(
        power_schedule_kw=[0.0, 2.0],
        mode_schedule=["idle", "discharging"],
        soc_schedule_kwh=[5.0, 5.0, 3.0],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=0.0,
        optimal_mode="idle",
        shadow_price_eur_kwh=0.15,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )
    modes = await _run_hybrid_mode_sequence(
        hass, monkeypatch, fake_result, grid_sequence=[-100.0, 20.0]
    )
    assert modes == ["zero_grid", "zero_grid"]


@pytest.mark.asyncio
async def test_hybrid_idle_zero_grid_deadband_is_configurable(hass, monkeypatch):
    """The hysteresis band width follows the user's zero_grid_deadband_w setting.

    Same grid sequence as the default-band test above, but with the deadband
    turned down to 10 W. The 20 W import on the second tick now exceeds the
    (smaller) band, so the mode must flip back to idle — proving the band
    width actually comes from the live config value, not a fixed constant.
    """
    fake_result = OptimizationResult(
        power_schedule_kw=[0.0, 2.0],
        mode_schedule=["idle", "discharging"],
        soc_schedule_kwh=[5.0, 5.0, 3.0],
        total_cost=0.0,
        baseline_cost=0.0,
        savings=0.0,
        optimal_power_kw=0.0,
        optimal_mode="idle",
        shadow_price_eur_kwh=0.15,
        price_forecast=[0.10, 0.12],
        pv_forecast=[0.5, 0.5],
        consumption_forecast=[0.3, 0.3],
    )
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        fake_result,
        grid_sequence=[-100.0, 20.0],
        deadband_w=10.0,
    )
    assert modes == ["zero_grid", "idle"]


@pytest.mark.asyncio
async def test_hybrid_plus_low_shadow_price_exports_surplus(hass, monkeypatch):
    """Hybrid+ exports PV surplus when the battery can be filled cheaper later.

    The optimizer plans idle now and charging later; its shadow price of
    0.02 EUR/kWh (× sqrt(0.92) ≈ 0.019) is well below the 0.07 EUR/kWh fixed
    feed-in price, so exporting the current surplus beats storing it and the
    mode must stay idle instead of upgrading to zero_grid.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _idle_plan_result(shadow_price=0.02),
        grid_sequence=[-2000.0],
        control_mode=MODE_HYBRID_PLUS,
    )
    assert modes == ["idle"]


@pytest.mark.asyncio
async def test_hybrid_plus_high_shadow_price_captures_surplus(hass, monkeypatch):
    """Hybrid+ still captures surplus when stored energy is worth more than feed-in.

    Shadow price 0.15 EUR/kWh (× sqrt(0.92) ≈ 0.144) exceeds the 0.07 EUR/kWh
    feed-in price, so storing the surplus beats exporting it — same behaviour
    as plain hybrid.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _idle_plan_result(shadow_price=0.15),
        grid_sequence=[-2000.0],
        control_mode=MODE_HYBRID_PLUS,
    )
    assert modes == ["zero_grid"]


@pytest.mark.asyncio
async def test_hybrid_captures_surplus_regardless_of_shadow_price(hass, monkeypatch):
    """Plain hybrid is unchanged: surplus is captured even at a low shadow price."""
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _idle_plan_result(shadow_price=0.02),
        grid_sequence=[-2000.0],
        control_mode=MODE_HYBRID,
    )
    assert modes == ["zero_grid"]


@pytest.mark.asyncio
async def test_hybrid_plus_self_consumption_not_gated(hass, monkeypatch):
    """The hybrid+ gate only affects surplus capture, not self-consumption.

    With the grid importing (no PV surplus) and no upcoming discharge, hybrid+
    must still resolve idle to zero_grid for self-consumption, even though the
    low shadow price blocks surplus capture.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _idle_plan_result(shadow_price=0.02),
        grid_sequence=[500.0],
        control_mode=MODE_HYBRID_PLUS,
    )
    assert modes == ["zero_grid"]


def test_capture_decision_hysteresis(hass):
    """The capture decision applies a ±5% band around the feed-in threshold.

    Test coordinator: flat 0.9592 curves; feed-in 0.07 EUR/kWh. Capture
    threshold while capturing: 0.07 × 0.95 = 0.0665; while exporting:
    0.07 × 1.05 = 0.0735 (both on the stored value λ × charge_eff).
    """
    coord = _make_coordinator(hass)
    # Initial state is capturing: keeps capturing down to the ×0.95 band edge
    assert coord._should_capture_surplus(0.10, 0.07, 2.0) is True
    # Stored value 0.0652 < 0.0665 → flips to exporting
    assert coord._should_capture_surplus(0.068, 0.07, 2.0) is False
    # Stored value 0.0691 is above the raw threshold but below ×1.05 → stays
    # exporting (this is the hysteresis: without it the decision would flip)
    assert coord._should_capture_surplus(0.072, 0.07, 2.0) is False
    # Stored value 0.0748 ≥ 0.0735 → flips back to capturing
    assert coord._should_capture_surplus(0.078, 0.07, 2.0) is True


def test_capture_decision_prices_the_charge_at_curve_efficiency(hass):
    """Surplus capture is valued at the curve efficiency for the surplus power.

    The curve is worth 0.900 at 1 kW but only 0.651 at 60 W, so the same
    shadow price stores far less value from a trickle of surplus. λ = 0.08
    with a 0.07 EUR/kWh feed-in straddles the two: 0.08 × 0.900 = 0.0720
    clears the ×0.95 band, 0.08 × 0.651 = 0.0521 does not. The representative
    scalar (0.8704 → 0.0696) would have captured both.
    """
    coord = _make_coordinator(hass, **_CURVE_BATTERY)
    assert coord._should_capture_surplus(0.08, 0.07, 1.0) is True
    assert coord._should_capture_surplus(0.08, 0.07, 0.06) is False


def test_negative_feed_in_always_captures(hass):
    """With zero/negative feed-in, exporting earns nothing: always capture."""
    coord = _make_coordinator(hass)
    assert coord._should_capture_surplus(0.0, -0.05, 2.0) is True
    assert coord._should_capture_surplus(0.0, 0.0, 2.0) is True


def test_resolve_controller_mode_blocks_surplus_upgrade(hass):
    """The realtime idle→zero_grid upgrade respects the capture block.

    The block applies in plain hybrid too: it is only ever set by a run that
    decided exporting beats storing, and the realtime loop must not re-capture
    the surplus that run refused.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID_PLUS
    coord._power_consumption_sensors = ["sensor.power"]

    coord._surplus_capture_blocked = True
    assert coord._resolve_controller_mode("idle", -500.0) == "idle"

    coord._surplus_capture_blocked = False
    assert coord._resolve_controller_mode("idle", -500.0) == "zero_grid"

    coord._control_mode = MODE_HYBRID
    coord._surplus_capture_blocked = True
    assert coord._resolve_controller_mode("idle", -500.0) == "idle"

    coord._surplus_capture_blocked = False
    assert coord._resolve_controller_mode("idle", -500.0) == "zero_grid"


@pytest.mark.asyncio
async def test_vetoed_discharge_exports_surplus_instead_of_charging(hass, monkeypatch):
    """A vetoed discharge holds and exports; it must not charge the surplus.

    The plan discharges at 1 kW, but the sell value (0.3432 × 0.900 = 0.3089)
    is below λ × 1.05 = 0.3252, so the discharge is vetoed: this energy is
    worth more later. Falling back to zero_grid would then buy the 610 W PV
    surplus at the 0.3432 EUR/kWh export price just refused, to store it at
    λ × 0.909 = 0.2814. Capture is uneconomical, so the mode must be idle —
    in plain hybrid too, where surplus capture is otherwise unconditional.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _discharge_plan_result(shadow_price=0.3097),
        grid_sequence=[-610.0],
        control_mode=MODE_HYBRID,
        **_CURVE_BATTERY,
        **{CONF_FIXED_FEED_IN_PRICE: 0.3432},
    )
    assert modes == ["idle"]


@pytest.mark.asyncio
async def test_vetoed_discharge_still_captures_worthwhile_surplus(hass, monkeypatch):
    """The veto only blocks capture when exporting actually beats storing.

    Same vetoed discharge, but λ = 0.60 makes stored energy worth
    0.60 × 0.909 = 0.545 against a 0.3432 EUR/kWh export: capturing the
    surplus is clearly better, so zero_grid remains the right fallback.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _discharge_plan_result(shadow_price=0.60),
        grid_sequence=[-610.0],
        control_mode=MODE_HYBRID,
        **_CURVE_BATTERY,
        **{CONF_FIXED_FEED_IN_PRICE: 0.3432},
    )
    assert modes == ["zero_grid"]


@pytest.mark.asyncio
async def test_discharge_decision_uses_curve_efficiency_at_planned_power(
    hass, monkeypatch
):
    """The discharge test prices the sale at the efficiency the DP used.

    λ = 0.29 sits between the two efficiencies: the representative scalar
    values the sale at 0.3432 × 0.8704 = 0.2987, below the 0.29 × 1.05 =
    0.3045 entry threshold, so the scalar would veto the DP's own decision.
    The curve at the planned 1 kW gives 0.3432 × 0.900 = 0.3089 and the
    discharge is executed as planned.
    """
    modes = await _run_hybrid_mode_sequence(
        hass,
        monkeypatch,
        _discharge_plan_result(shadow_price=0.29),
        grid_sequence=[-610.0],
        control_mode=MODE_HYBRID,
        **_CURVE_BATTERY,
        **{CONF_FIXED_FEED_IN_PRICE: 0.3432},
    )
    assert modes == ["discharging"]


def test_mode_change_resets_hybrid_hysteresis(hass):
    """A new control mode starts from the strict side of every hybrid band."""
    coord = _make_coordinator(hass)
    coord._last_hybrid_decision = ACTION_DISCHARGING
    coord._last_hybrid_charge_decision = "zero_grid"
    coord._last_grid_charge_decision = "zero_grid"
    coord._last_idle_upgrade_decision = "zero_grid"
    coord._grid_charge_vetoed = True

    coord.control_mode = MODE_HYBRID

    assert coord._last_hybrid_decision == "zero_grid"
    assert coord._last_hybrid_charge_decision == ACTION_CHARGING
    assert coord._last_grid_charge_decision == ACTION_CHARGING
    assert coord._last_idle_upgrade_decision == "idle"
    assert coord._grid_charge_vetoed is False


def test_commitment_releases_near_empty_with_zero_min_soc(hass):
    """The SoC-limit band exists at min_soc = 0 % too."""
    coord = _make_coordinator(hass)
    battery = BatteryConfig(capacity_kwh=10.0, min_soc_percent=0.0)
    step = datetime(2026, 3, 21, 10, 0, tzinfo=timezone.utc)
    coord._committed_action = ACTION_DISCHARGING
    coord._committed_price = 0.30
    coord._committed_power = -1.0
    coord._committed_step_start = step

    _mode, _power, locked, _reason = coord._apply_commitment_filter(
        "idle",
        0.0,
        battery_state=BatteryState(soc_kwh=0.1, soc_percent=1.0),
        battery_config=battery,
        current_price=0.30,
        current_step_start=step,
        degradation_cost_per_kwh=0.0,
        min_spread=0.0,
    )

    assert locked is False


def test_hybrid_discharge_for_own_load_is_valued_at_the_buy_price(hass):
    """A planned discharge that covers the house's own load is not vetoed.

    Valued at the feed-in price (0.10 x eff < shadow 0.20) the plan used to be
    overruled while the house imported at 0.35; covering own load it is worth
    the buy price.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID

    mode, power = coord._resolve_effective_mode(
        _discharge_result(-1.0, shadow=0.20),
        current_grid=1500.0,  # house short by 1.5 kW, battery idle
        resampled_feed_in=[0.10],
        hybrid_deadband_w=50.0,
        battery_power_w=0.0,
        current_price=0.35,
    )

    assert mode == ACTION_DISCHARGING
    assert power == pytest.approx(-1.0)


def test_hybrid_discharge_for_export_still_uses_the_feed_in_price(hass):
    """With no own load to cover, the export value decides as before."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID

    mode, _power = coord._resolve_effective_mode(
        _discharge_result(-1.0, shadow=0.20),
        current_grid=-500.0,  # PV surplus: everything discharged is exported
        resampled_feed_in=[0.10],
        hybrid_deadband_w=50.0,
        battery_power_w=0.0,
        current_price=0.35,
    )

    assert mode != ACTION_DISCHARGING


@pytest.mark.parametrize("credit", [0.0, 0.1])
def test_hybrid_export_of_grid_energy_counts_the_storage_tax_credit(hass, credit):
    """The credit comes on top of the export value, without being the price."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    result = _discharge_result(-1.0, shadow=0.15)
    result.export_credit_forecast = [credit, credit]

    mode, _power = coord._resolve_effective_mode(
        result,
        current_grid=0.0,
        resampled_feed_in=[0.10],
        hybrid_deadband_w=50.0,
        battery_power_w=0.0,
        current_price=0.35,
    )

    assert (mode == ACTION_DISCHARGING) is (credit > 0)


@pytest.mark.parametrize("solar_value", [None, 0.08])
def test_solar_surplus_is_not_captured_for_the_storage_tax_credit(hass, solar_value):
    """Stored solar energy never earns the credit, so it is valued without it."""
    result = _discharge_result(-1.0, shadow=0.20)
    result.solar_shadow_price_eur_kwh = solar_value
    assert result.surplus_value_eur_kwh == (solar_value or 0.20)

    coord = _make_coordinator(hass)
    captured = coord._should_capture_surplus(result.surplus_value_eur_kwh, 0.10, 1.0)
    assert captured is (solar_value is None)


def _offset_applies(coord, result, *, grid_w, feed_in=0.05, price=0.30):
    mode, _ = coord._resolve_effective_mode(
        result, grid_w, [feed_in], 50.0, current_price=price
    )
    assert coord._resolve_controller_mode(mode, grid_w) == "zero_grid"
    return coord._zero_grid_offset_applies


@pytest.mark.parametrize(
    ("optimal_mode", "power_kw", "shadow", "later", "grid_w", "applies"),
    [
        # The plan leaves the battery free.
        ("idle", 0.0, 0.20, "idle", 500.0, True),
        ("charging", 1.0, 0.20, "idle", -2000.0, True),
        # Held for a later discharge: surplus only.
        ("idle", 0.0, 0.20, "discharging", -500.0, False),
        # Buying the rest of the charge was refused.
        ("charging", 3.0, 0.10, "idle", -200.0, False),
        # The discharge was refused.
        ("discharging", -1.0, 0.50, "idle", -100.0, False),
    ],
)
def test_offset_only_applies_when_the_plan_leaves_the_battery_free(
    hass, optimal_mode, power_kw, shadow, later, grid_w, applies
):
    """An offset must not buy or sell what the plan or arbitration refused."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    coord._power_consumption_sensors = ["sensor.c"]
    result = MagicMock(
        optimal_mode=optimal_mode,
        optimal_power_kw=power_kw,
        shadow_price_eur_kwh=shadow,
        surplus_value_eur_kwh=shadow,
        current_export_credit=0.0,
        mode_schedule=[optimal_mode, later],
    )

    assert _offset_applies(coord, result, grid_w=grid_w) is applies

    # Switching to zero_grid mode does not inherit the hybrid verdict, and an
    # idle step that is upgraded to capture surplus never uses the offset.
    coord._control_mode = MODE_ZERO_GRID
    coord._resolve_controller_mode("zero_grid", grid_w)
    assert coord._zero_grid_offset_applies is True
    coord._control_mode = MODE_HYBRID
    coord._resolve_controller_mode("idle", -500.0)
    assert coord._zero_grid_offset_applies is False


@pytest.mark.parametrize(("shadow", "applies"), [(0.03, False), (0.30, True)])
def test_hybrid_plus_offset_does_not_store_what_is_not_worth_storing(
    hass, shadow, applies
):
    """When storing PV surplus does not pay, neither does an import offset."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID_PLUS
    coord._power_consumption_sensors = ["sensor.c"]
    result = MagicMock(
        optimal_mode="idle",
        optimal_power_kw=0.0,
        surplus_value_eur_kwh=shadow,
        mode_schedule=["idle", "idle"],
    )

    assert _offset_applies(coord, result, grid_w=50.0, feed_in=0.10) is applies
