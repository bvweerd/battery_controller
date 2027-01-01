"""What the integration commands when its inputs stop being trustworthy.

Every case here ends in one of two outcomes: the battery keeps following inputs
that are still valid, or it is stood down to 0 W. Nothing in between: a cached
charge or discharge must never outlive the data that justified it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    ACTION_IDLE,
    CONF_BATTERY_POWER_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CAPACITY_KWH,
    CONF_MAX_CHARGE_POWER_KW,
    CONF_MAX_DISCHARGE_POWER_KW,
    CONF_MAX_GRID_POWER_KW,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    MODE_MANUAL,
    MODE_ZERO_GRID,
)
from custom_components.battery_controller.helpers import (
    extract_price_forecast_with_timestamps,
)
from custom_components.battery_controller.number import ManualPowerSetpointNumber
from custom_components.battery_controller.select import BatteryControlModeSelect
from custom_components.battery_controller.sensor import OptimizationStatusSensor
from custom_components.battery_controller.switch import (
    BatteryOptimizationSwitch,
    PVCurtailmentSwitch,
)

from .conftest import make_optimization_coordinator

NOW = datetime(2026, 3, 21, 10, 0, tzinfo=timezone.utc)
MODULE = "custom_components.battery_controller.coordinator_optimization"


def _pack(name: str, **extra) -> tuple[str, dict]:
    return (
        name,
        {
            CONF_CAPACITY_KWH: 10.0,
            CONF_MAX_CHARGE_POWER_KW: 5.0,
            CONF_MAX_DISCHARGE_POWER_KW: 5.0,
            CONF_BATTERY_SOC_SENSOR: f"sensor.{name}_soc",
            CONF_BATTERY_POWER_SENSOR: f"sensor.{name}_power",
            **extra,
        },
    )


class _Rig:
    """A coordinator on real sensor states, with a clock the test moves."""

    def __init__(self, hass, monkeypatch, packs=("bat1",), **config) -> None:
        self.hass = hass
        self.now = NOW
        monkeypatch.setattr(f"{MODULE}.dt_util.utcnow", lambda: self.now)
        monkeypatch.setattr(f"{MODULE}.dt_util.now", lambda: self.now)
        config.setdefault(CONF_POWER_CONSUMPTION_SENSORS, ["sensor.grid_import"])
        config.setdefault(CONF_POWER_PRODUCTION_SENSORS, ["sensor.grid_export"])
        self.coord = make_optimization_coordinator(
            hass, battery_subentries=[_pack(p) for p in packs], **config
        )
        self.coord._last_result = MagicMock(optimal_mode=ACTION_IDLE)
        self.coord.async_request_refresh = AsyncMock()
        self._setpoints: list[float] = []
        self.grid(0.0)
        for pack in packs:
            self.soc(50, pack)
            self.battery_w(0, pack)

    def grid(self, net_w: float | None) -> None:
        values = (
            ("unavailable", "unavailable")
            if net_w is None
            else (max(0.0, net_w), max(0.0, -net_w))
        )
        for name, value in zip(("import", "export"), values, strict=True):
            self.set(f"sensor.grid_{name}", value, "W")

    def soc(self, value, pack: str = "bat1") -> None:
        self.set(f"sensor.{pack}_soc", value, "%")

    def battery_w(self, value, pack: str = "bat1") -> None:
        self.set(f"sensor.{pack}_power", value, "W")

    def set(self, entity_id: str, value, unit: str) -> None:
        self.hass.states.async_set(
            entity_id,
            str(value),
            {"unit_of_measurement": unit},
            force_update=True,
            timestamp=self.now.timestamp(),
        )

    def command(self, mode: str, power_w: float, *, valid_h: float = 1.0) -> None:
        """Pretend an optimizer run just commanded this."""
        coord = self.coord
        coord.get_current_battery_state()
        controller_mode = "zero_grid" if mode == "zero_grid" else "follow_schedule"
        coord._effective_mode = mode
        coord._controller_schedule_w = power_w if mode != "zero_grid" else 0.0
        coord._plan_valid_until = self.now + timedelta(hours=valid_h)
        coord.zero_grid_controller.reset_setpoint(power_w)
        coord.data = {
            "control_action": {
                "target_power_w": power_w,
                "target_power_kw": power_w / 1000,
                "mode": controller_mode,
            },
            "battery_state": coord.get_current_battery_state(),
            "per_battery_states": {},
            "battery_setpoints": {"bat1": power_w / 1000},
            "optimal_mode": mode,
        }

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta)

    async def tick(self) -> float:
        """One real-time tick; returns the published setpoint in W."""
        await self.coord._handle_realtime_update(self.now)
        return self.setpoint_w

    async def settle(self, house_w: float, *, lag: int = 0, ticks: int = 20) -> float:
        """Run the loop with a battery that follows and a meter ``lag`` ticks behind."""
        for _ in range(ticks):
            self._setpoints.append(self.setpoint_w)
            self.battery_w(self.setpoint_w)
            self.grid(house_w + self._setpoints[max(-len(self._setpoints), -1 - lag)])
            await self.tick()
        return self.setpoint_w

    async def watchdog(self) -> float:
        self.coord._handle_watchdog(self.now)
        return self.setpoint_w

    @property
    def setpoint_w(self) -> float:
        return self.coord.data["control_action"]["target_power_w"]


@pytest.fixture
def rig(hass, monkeypatch):
    rigs = []

    def _build(**kwargs) -> _Rig:
        rigs.append(_Rig(hass, monkeypatch, **kwargs))
        return rigs[-1]

    yield _build
    for built in rigs:
        # async_set_updated_data schedules the coordinator's next refresh.
        built.coord._async_unsub_refresh()


# -- an expired plan ----------------------------------------------------------


async def test_expired_plan_is_stood_down_by_the_realtime_loop(rig):
    """A failing optimizer must not leave its last charge running."""
    r = rig()
    r.command(ACTION_CHARGING, 3000.0)
    r.advance(minutes=59)
    r.grid(3000)
    assert await r.tick() == 3000.0

    r.advance(minutes=7)
    r.grid(3000)
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "plan_expired"


async def test_expired_plan_is_stood_down_without_a_realtime_loop(rig):
    r = rig(**{CONF_POWER_CONSUMPTION_SENSORS: [], CONF_POWER_PRODUCTION_SENSORS: []})
    r.command(ACTION_CHARGING, 3000.0)
    r.advance(minutes=66)
    assert await r.watchdog() == 0.0
    assert r.coord.data["battery_setpoints"] == {"bat1": 0.0}


async def test_watchdog_replaces_a_plan_that_ran_out(rig):
    """The refresh fallback never fires while the loop keeps publishing."""
    r = rig()
    r.command(ACTION_CHARGING, 3000.0)
    await r.watchdog()
    r.coord.async_request_refresh.assert_not_called()

    r.advance(minutes=62)
    await r.watchdog()
    await r.hass.async_block_till_done()
    r.coord.async_request_refresh.assert_awaited_once()

    r.advance(minutes=1)
    await r.watchdog()
    await r.hass.async_block_till_done()
    r.coord.async_request_refresh.assert_awaited_once()


async def test_an_expired_plan_leaves_zero_grid_control_alone(rig):
    r = rig(control_mode=MODE_ZERO_GRID)
    r.command("zero_grid", -500.0)
    r.advance(hours=3)
    r.grid(400)
    assert await r.tick() == pytest.approx(-700.0)


async def test_optimizer_run_sets_the_plan_expiry(optimization_run):
    h = optimization_run()
    await h.run()
    assert h.coord._plan_valid_until == h.now + timedelta(hours=1)


async def test_a_price_gap_does_not_extend_the_plan(optimization_run):
    h = optimization_run()
    h.prices = [0.10, 0.30]
    h.price_start_times = [h.now, h.now + timedelta(hours=3)]
    await h.run()
    assert h.coord._plan_valid_until == h.now + timedelta(hours=1)


async def test_a_run_that_stands_down_reports_idle(optimization_run):
    """Optimal Mode kept saying "charging" next to a 0 W setpoint."""
    h = optimization_run()
    h.coord._optimization_enabled = False
    h.result = h._result()
    h.result.optimal_mode = ACTION_CHARGING
    h.result.optimal_power_kw = 3.0
    data = await h.run()
    assert data["optimal_mode"] == ACTION_IDLE
    assert data["optimal_power_kw"] == 0.0


async def test_stand_down_reason_lasts_while_the_optimizer_is_paused(rig):
    """The reason used to vanish with the plan: "back to normal operation"."""
    r = rig()
    r.command(ACTION_CHARGING, 3000.0)
    r.coord._optimization_enabled = False
    r.coord.data = await r.coord._async_update_data()
    assert r.coord.stand_down_reason == "optimizer_paused"
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "optimizer_paused"


async def test_stand_down_reason_lasts_until_an_expired_plan_is_replaced(rig):
    r = rig()
    r.command(ACTION_CHARGING, 3000.0)
    r.advance(minutes=66)
    r.grid(0.0)
    assert await r.watchdog() == 0.0
    assert r.coord.stand_down_reason == "plan_expired"
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "plan_expired"


async def test_unexpected_optimizer_error_is_reported(hass, monkeypatch):
    coord = make_optimization_coordinator(hass)
    monkeypatch.setattr(
        coord, "_run_optimization", AsyncMock(side_effect=ZeroDivisionError("boom"))
    )
    with pytest.raises(ZeroDivisionError):
        await coord._async_update_data()
    assert coord.last_failure_reason == "ZeroDivisionError: boom"


# -- state of charge ----------------------------------------------------------


async def test_no_power_until_the_soc_has_been_seen(rig):
    """A guessed 50 % must not justify a discharge."""
    r = rig(control_mode=MODE_ZERO_GRID)
    r.coord._per_battery_states = {}
    r.coord._soc_seen_at = {}
    r.soc("unavailable")
    r.command("zero_grid", 0.0)
    r.grid(2000)
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "soc_unavailable"


async def test_soc_outage_rides_on_the_last_value_then_stands_down(rig):
    r = rig()
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.soc("unavailable")
    r.advance(minutes=10)
    r.grid(3000)
    assert await r.tick() == 3000.0

    r.advance(minutes=6)
    r.grid(3000)
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "soc_unavailable"


async def test_manual_mode_also_needs_a_soc(rig):
    r = rig(control_mode=MODE_MANUAL, manual_power_setpoint_w=-2000)
    r.command("manual", 2000.0)
    r.soc("unavailable")
    r.advance(minutes=16)
    r.grid(2000)
    assert await r.tick() == 0.0


async def test_a_pack_without_soc_leaves_the_fleet_to_the_others(rig):
    r = rig(packs=("bat1", "bat2"))
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.soc("unavailable", "bat2")
    r.advance(minutes=16)
    r.soc(50, "bat1")
    r.coord.get_current_battery_state()

    assert r.coord.battery_config.max_charge_power_kw == 5.0
    assert r.coord._split_setpoint(3.0) == {"bat1": 3.0, "bat2": 0.0}
    assert r.coord.get_current_battery_state().soc_kwh == pytest.approx(5.0)

    r.soc(50, "bat2")
    r.coord.get_current_battery_state()
    assert r.coord.battery_config.max_charge_power_kw == 10.0


async def test_a_pack_without_soc_loses_its_running_setpoint(rig):
    """The fleet target is unchanged, so the loop saw nothing to publish."""
    r = rig(packs=("bat1", "bat2"))
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.coord.data["battery_setpoints"] = {"bat1": 0.0, "bat2": 3.0}
    r.soc("unavailable", "bat2")
    r.advance(minutes=16)
    r.soc(50, "bat1")
    r.grid(3000)
    await r.tick()
    assert r.coord.data["battery_setpoints"] == {"bat1": 3.0, "bat2": 0.0}


async def test_a_pack_without_soc_is_stopped_by_the_watchdog(rig):
    r = rig(
        packs=("bat1", "bat2"),
        **{CONF_POWER_CONSUMPTION_SENSORS: [], CONF_POWER_PRODUCTION_SENSORS: []},
    )
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.coord.data["battery_setpoints"] = {"bat1": 0.0, "bat2": 3.0}
    r.soc("unavailable", "bat2")
    r.advance(minutes=16)
    r.soc(50, "bat1")
    await r.watchdog()
    assert r.coord.data["battery_setpoints"] == {"bat1": 3.0, "bat2": 0.0}
    assert r.coord.data["optimal_mode"] == ACTION_CHARGING


async def test_watchdog_does_not_record_a_split_it_does_not_publish(rig):
    """The ledger would credit a battery that never got the command."""
    r = rig(packs=("bat1", "bat2"))
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.soc(80, "bat1")
    r.soc(20, "bat2")
    r.coord._record_dispatched_setpoints = MagicMock()
    before = r.coord.data
    await r.watchdog()
    assert r.coord.data is before
    r.coord._record_dispatched_setpoints.assert_not_called()


async def test_a_pack_lost_during_a_run_queues_another_run(rig):
    r = rig(packs=("bat1", "bat2"))
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.coord._optimization_running = True
    r.soc("unavailable", "bat2")
    r.advance(minutes=16)
    r.soc(50, "bat1")
    r.coord.get_current_battery_state()
    assert r.coord._pending_optimization


@pytest.mark.parametrize("value", ["error", "none", ""])
async def test_text_from_a_soc_sensor_is_not_a_reading(rig, value):
    r = rig()
    r.command(ACTION_CHARGING, 3000.0, valid_h=5)
    r.set("sensor.bat1_soc", value, "")
    r.advance(minutes=16)
    r.grid(3000)
    assert await r.tick() == 0.0


async def test_nan_soc_in_kwh_is_not_read_as_the_fallback_percentage(rig):
    r = rig()
    r.coord.get_current_battery_state()
    r.set("sensor.bat1_soc", "nan", "kWh")
    assert r.coord.get_current_battery_state().soc_kwh == pytest.approx(5.0)


# -- grid sensors -------------------------------------------------------------


async def test_half_a_grid_reading_is_no_grid_reading(rig):
    """Import gone and export at 0 W reads as a balanced grid."""
    r = rig()
    r.set("sensor.grid_import", "unavailable", "W")
    r.set("sensor.grid_export", 0, "W")
    assert r.coord._get_realtime_grid_w() is None


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
async def test_non_finite_grid_reading_is_no_reading(rig, value):
    r = rig()
    r.set("sensor.grid_import", value, "W")
    assert r.coord._get_realtime_grid_w() is None


async def test_zero_grid_stands_down_when_the_grid_reading_stays_away(rig):
    r = rig(control_mode=MODE_ZERO_GRID)
    r.command("zero_grid", -2000.0)
    r.grid(None)
    assert await r.tick() == -2000.0
    r.advance(seconds=30)
    assert await r.tick() == -2000.0
    r.advance(seconds=31)
    assert await r.tick() == 0.0
    assert r.coord.stand_down_reason == "grid_sensors_unavailable"

    r.grid(1000)
    assert await r.tick() == pytest.approx(-500.0)
    assert r.coord.stand_down_reason is None


async def test_missing_grid_reading_does_not_stop_a_valid_schedule(rig):
    r = rig()
    r.command(ACTION_CHARGING, 3000.0)
    r.grid(None)
    await r.tick()
    r.advance(minutes=5)
    assert await r.tick() == 3000.0


async def test_optimizer_run_does_not_balance_on_an_estimated_grid(optimization_run):
    """With meters configured but silent, zero-grid has nothing to regulate."""
    h = optimization_run()
    h.coord._control_mode = MODE_ZERO_GRID
    h.coord._power_consumption_sensors = ["sensor.grid_import"]
    h.grid_w = None
    await h.run()
    # A dropout holds the setpoint (zero error) before it stands down.
    kwargs = h.coord.zero_grid_controller.get_control_action.call_args.kwargs
    assert kwargs["mode"] == "zero_grid"
    assert kwargs["current_grid_w"] == 0.0

    h.coord._grid_missing_since -= timedelta(seconds=61)
    await h.run()
    kwargs = h.coord.zero_grid_controller.get_control_action.call_args.kwargs
    assert kwargs["mode"] == ACTION_IDLE
    assert h.coord.stand_down_reason == "grid_sensors_unavailable"


async def test_grid_dropout_holds_the_setpoint_with_an_offset(
    optimization_run, monkeypatch
):
    """An offset must not make the loop integrate while the meter is silent."""
    h = optimization_run()
    h.coord._control_mode = MODE_ZERO_GRID
    h.coord._power_consumption_sensors = ["sensor.grid_import"]
    monkeypatch.setattr(h.coord, "_zero_grid_offset_w", lambda: 200.0)
    h.grid_w = None
    await h.run()

    controller = h.coord.zero_grid_controller
    assert controller.get_control_action.call_args.kwargs["mode"] == "zero_grid"
    assert controller.get_control_action.call_args.kwargs["current_grid_w"] == 0.0
    assert controller.config.offset_w == 0.0


@pytest.mark.parametrize("lag", [0, 1])
@pytest.mark.parametrize("offset_w", [100.0, -100.0])
async def test_zero_grid_mode_settles_at_the_offset(rig, offset_w, lag):
    """The meter ends at the offset, also when it lags a tick."""
    r = rig(
        control_mode=MODE_ZERO_GRID,
        zero_grid_offset_w=offset_w,
        zero_grid_deadband_w=0.0,
    )
    r.command("zero_grid", 0.0)
    setpoint = await r.settle(house_w=1000, lag=lag, ticks=40)
    assert 1000 + setpoint == pytest.approx(offset_w, abs=5)


async def test_soc_limit_still_applies_without_a_grid_reading(rig):
    """A manual discharge used to run past the minimum until the next run."""
    r = rig(control_mode=MODE_MANUAL, manual_power_setpoint_w=3000)
    r.command("manual", -3000.0)
    r.coord.data["control_action"]["mode"] = "manual"
    r.set("sensor.grid_export", "unavailable", "W")
    assert await r.tick() == -3000.0
    r.soc(5)
    assert await r.tick() == 0.0


# -- grid connection cap ------------------------------------------------------


async def test_charge_is_trimmed_to_the_grid_connection(rig):
    """House load the forecast missed must not push the import over the cap."""
    r = rig(**{CONF_MAX_GRID_POWER_KW: 6.0})
    r.command(ACTION_CHARGING, 5000.0)
    assert await r.settle(house_w=3000) == pytest.approx(3000.0, abs=60)
    assert await r.settle(house_w=1000) == pytest.approx(5000.0, abs=60)


@pytest.mark.parametrize("lag", [0, 1])
async def test_grid_cap_does_not_oscillate_on_a_slow_meter(rig, lag):
    """Computing the house load from a lagging meter flips between 1 and 5 kW."""
    r = rig(**{CONF_MAX_GRID_POWER_KW: 6.0})
    r.command(ACTION_CHARGING, 5000.0)
    await r.settle(house_w=3000, lag=lag)
    for _ in range(6):
        assert await r.settle(house_w=3000, lag=lag, ticks=1) == pytest.approx(
            3000.0, abs=60
        )


async def test_discharge_is_trimmed_to_the_grid_connection(rig):
    r = rig(**{CONF_MAX_GRID_POWER_KW: 6.0})
    r.command("discharging", -5000.0)
    # 3 kW of PV surplus on top of the battery
    assert await r.settle(house_w=-3000) == pytest.approx(-3000.0, abs=60)


async def test_grid_cap_never_reverses_the_battery(rig):
    """The cap limits what was asked for; it does not start peak shaving."""
    r = rig(**{CONF_MAX_GRID_POWER_KW: 6.0})
    r.command(ACTION_CHARGING, 5000.0)
    assert await r.settle(house_w=8000) == 0.0


# -- prices -------------------------------------------------------------------


def test_an_unpublished_price_does_not_move_the_later_ones(rig):
    r = rig()
    r.hass.states.async_set(
        "sensor.price", "0.10", {"forecast": [0.10, None, 0.30, 0.40]}
    )
    prices, starts, _ = extract_price_forecast_with_timestamps(
        r.hass.states.get("sensor.price")
    )
    assert prices == [0.10, 0.30, 0.40]
    assert [(s - NOW).total_seconds() / 3600 for s in starts] == [0, 2, 3]


def test_the_current_period_without_a_price_uses_the_state(rig):
    """The plan starts now, so the 11:00 price must not be applied at 10:00."""
    r = rig()
    r.hass.states.async_set("sensor.price", "0.25", {"forecast": [None, 0.05, 0.40]})
    prices, starts, _ = extract_price_forecast_with_timestamps(
        r.hass.states.get("sensor.price")
    )
    assert prices == [0.25, 0.05, 0.40]
    assert starts[0] == NOW


# -- controls -----------------------------------------------------------------


async def test_controls_stay_usable_while_the_optimizer_fails():
    """Failing is exactly when the user wants to pause it or take over."""
    coord = MagicMock(last_update_success=False)
    entry = MagicMock(entry_id="e1")
    args = (MagicMock(), entry, MagicMock(), coord)
    assert BatteryOptimizationSwitch(*args).available
    assert PVCurtailmentSwitch(*args).available
    assert BatteryControlModeSelect(*args).available


async def test_manual_setpoint_takes_effect_without_a_realtime_loop(rig):
    r = rig(
        control_mode=MODE_MANUAL,
        **{CONF_POWER_CONSUMPTION_SENSORS: [], CONF_POWER_PRODUCTION_SENSORS: []},
    )
    entry = MagicMock(options={}, data={})
    entry.runtime_data.optimization_coordinator = r.coord
    number = ManualPowerSetpointNumber(r.hass, entry, MagicMock(), {})
    number.async_write_ha_state = MagicMock()
    number.hass = MagicMock()
    await number.async_set_native_value(500)
    r.coord.async_request_refresh.assert_awaited_once()


async def test_manual_mode_stays_adjustable_while_paused(rig):
    r = rig(control_mode=MODE_MANUAL, manual_power_setpoint_w=1000)
    r.command("manual", 0.0)
    r.coord.optimization_enabled = False
    data = await r.coord._async_update_data()
    assert data["control_action"]["target_power_w"] == -1000.0


@pytest.mark.parametrize("paused", [True, False])
async def test_leaving_manual_mode_stops_the_manual_setpoint(rig, paused):
    """Neither a paused nor a failing optimizer replaces it."""
    r = rig(
        control_mode="follow_schedule",
        **{CONF_POWER_CONSUMPTION_SENSORS: [], CONF_POWER_PRODUCTION_SENSORS: []},
    )
    r.command(ACTION_IDLE, -2000.0)
    r.coord.data["control_action"]["mode"] = "manual"
    if paused:
        r.coord.optimization_enabled = False
        r.coord.data = await r.coord._async_update_data()
    else:
        r.coord._run_optimization = AsyncMock(side_effect=UpdateFailed("x"))
        with pytest.raises(UpdateFailed):
            await r.coord._async_update_data()
    assert r.setpoint_w == 0.0
    assert r.coord.data["battery_setpoints"] == {"bat1": 0.0}


async def test_manual_mode_works_while_the_optimizer_fails(rig):
    r = rig(control_mode=MODE_MANUAL, manual_power_setpoint_w=1000)
    r.command(ACTION_CHARGING, 3000.0)
    r.coord._run_optimization = AsyncMock(side_effect=UpdateFailed("x"))
    data = await r.coord._async_update_data()
    assert data["control_action"]["target_power_w"] == -1000.0


async def test_paused_manual_setpoint_respects_the_grid_cap(rig):
    r = rig(
        control_mode=MODE_MANUAL,
        manual_power_setpoint_w=-5000,
        zero_grid_enabled=False,
        **{CONF_MAX_GRID_POWER_KW: 6.0},
    )
    r.command("manual", 0.0)
    r.grid(3000)
    r.coord.optimization_enabled = False
    data = await r.coord._async_update_data()
    assert data["control_action"]["target_power_w"] == pytest.approx(3000.0)


def test_status_reports_a_failure_the_realtime_loop_papered_over():
    coord = MagicMock(
        last_update_success=True, last_failure_reason="boom", optimization_enabled=True
    )
    sensor = OptimizationStatusSensor.__new__(OptimizationStatusSensor)
    sensor.coordinator = coord
    assert sensor.native_value == "failed"
    coord.last_update_success = False
    assert sensor.available


async def test_update_failed_keeps_its_own_reason(hass, monkeypatch):
    coord = make_optimization_coordinator(hass)
    coord._last_failure_reason = "No forecast data available"
    monkeypatch.setattr(
        coord, "_run_optimization", AsyncMock(side_effect=UpdateFailed("x"))
    )
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord.last_failure_reason == "No forecast data available"
