"""Tests for the runs, triggers and published data of OptimizationCoordinator."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.battery_controller.battery_model import (
    BatteryState,
)
from custom_components.battery_controller.const import (
    ACTION_CHARGING,
    CONF_CONTROL_MODE,
    CONF_DEGRADATION_COST_PER_CYCLE,
    CONF_FEED_IN_PRICE_SENSOR,
    CONF_FIXED_FEED_IN_PRICE,
    CONF_MANUAL_POWER_SETPOINT_W,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_PRICE_SENSOR,
    CONF_ZERO_GRID_DEADBAND_W,
    CONF_ZERO_GRID_OFFSET_W,
    MODE_FOLLOW_SCHEDULE,
    MODE_HYBRID,
    MODE_MANUAL,
    MODE_ZERO_GRID,
    PRICE_SENSOR_GRACE_S,
)
from custom_components.battery_controller.coordinator_optimization import (
    OptimizationCoordinator,
)
from custom_components.battery_controller.helpers import (
    extract_price_forecast_with_timestamps,
)

from .conftest import make_optimization_coordinator
from .optimization_helpers import (
    _hour_coded_model,
    _make_coordinator,
    _make_dc_coordinator,
    _quarter_hourly_day_ahead_run,
    _run_hybrid_realtime_charge_tick,
)


@pytest.mark.asyncio
async def test_price_period_boundary_triggers_optimization(hass, monkeypatch):
    """A new price period (start_times[0] change) must trigger optimization."""
    coordinator = _make_coordinator(hass)

    period_a = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    period_b = datetime(2026, 3, 21, 11, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.20, 0.22], [period_b, period_b + timedelta(hours=1)], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period_b,
    )

    coordinator._last_price = 0.20
    coordinator._last_period_start = period_a  # previous period

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_mock = MagicMock()
    old_mock.state = "0.20"
    new_mock = MagicMock()
    new_mock.state = "0.22"
    event = MagicMock()
    event.data = {"old_state": old_mock, "new_state": new_mock}

    coordinator._handle_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called, "optimization should be triggered at period boundary"
    assert coordinator._last_period_start == period_b


@pytest.mark.asyncio
async def test_same_period_no_trigger_below_threshold(hass, monkeypatch):
    """Within the same price period, small price changes must not trigger optimization."""
    coordinator = _make_coordinator(hass)

    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coordinator._last_price = 0.20
    coordinator._last_period_start = period

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.201], [period], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period + timedelta(minutes=5),
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_mock = MagicMock()
    old_mock.state = "0.20"
    new_mock = MagicMock()
    new_mock.state = "0.201"
    event = MagicMock()
    event.data = {"old_state": old_mock, "new_state": new_mock}

    coordinator._handle_price_change(event)
    await hass.async_block_till_done()

    assert not refresh_called, (
        "small intra-period change should not trigger optimization"
    )


@pytest.mark.asyncio
async def test_async_setup_tracks_distinct_feed_in_price_sensor(hass):
    """A feed-in price sensor different from the buy price sensor gets its own tracker."""

    coord = make_optimization_coordinator(
        hass,
        battery_subentries=[],
        feed_in_price_sensor="sensor.test_feed_in_price",
    )
    coord._price_model = MagicMock()
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model = MagicMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()

    tracked_entities = []
    with (
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_time_interval",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_state_change_event",
            side_effect=lambda h, ids, cb: (
                tracked_entities.extend(ids) or (lambda: None)
            ),
        ),
    ):
        await coord.async_setup()

    assert "sensor.test_price" in tracked_entities
    assert "sensor.test_feed_in_price" in tracked_entities


@pytest.mark.asyncio
async def test_async_setup_skips_feed_in_tracker_when_same_as_price_sensor(hass):
    """No duplicate tracker is registered when feed-in price reuses the buy price sensor."""

    coord = make_optimization_coordinator(
        hass,
        battery_subentries=[],
        feed_in_price_sensor="sensor.test_price",
    )
    coord._price_model = MagicMock()
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model = MagicMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()

    tracked_calls = []
    with (
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_time_interval",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_state_change_event",
            side_effect=lambda h, ids, cb: tracked_calls.append(ids) or (lambda: None),
        ),
    ):
        await coord.async_setup()

    # Only the buy price sensor is tracked — no duplicate for feed-in.
    assert tracked_calls == [["sensor.test_price"]]


def test_handle_feed_in_price_change_no_new_state(hass):
    """_handle_feed_in_price_change returns early when new_state is None."""
    coord = _make_coordinator(hass)
    event = MagicMock()
    event.data = {"new_state": None, "old_state": None}

    coord._handle_feed_in_price_change(event)

    assert coord._last_feed_in_period_start is None


def test_handle_feed_in_price_change_unavailable_state(hass):
    """_handle_feed_in_price_change ignores unavailable/unknown states."""
    coord = _make_coordinator(hass)
    new_state = MagicMock()
    new_state.state = "unavailable"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": None}

    coord._handle_feed_in_price_change(event)

    assert coord._last_feed_in_period_start is None


@pytest.mark.asyncio
async def test_handle_feed_in_price_change_period_boundary_triggers(hass, monkeypatch):
    """A new feed-in price period must trigger optimization even when the buy
    price sensor is a separate, unchanged entity."""
    coordinator = _make_coordinator(hass)

    period_a = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    period_b = datetime(2026, 3, 21, 11, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.05], [period_b], 60),
    )

    coordinator._last_feed_in_period_start = period_a

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_state = MagicMock()
    old_state.state = "0.10"
    new_state = MagicMock()
    new_state.state = "0.05"
    event = MagicMock()
    event.data = {"old_state": old_state, "new_state": new_state}

    coordinator._handle_feed_in_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called, (
        "optimization should be triggered at feed-in price period boundary"
    )
    assert coordinator._last_feed_in_period_start == period_b


@pytest.mark.asyncio
async def test_handle_feed_in_price_change_same_period_no_trigger(hass, monkeypatch):
    """No refresh is triggered when the feed-in price period hasn't changed."""
    coordinator = _make_coordinator(hass)
    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.05], [period], 60),
    )

    coordinator._last_feed_in_period_start = period

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_state = MagicMock()
    old_state.state = "0.05"
    new_state = MagicMock()
    new_state.state = "0.05"
    event = MagicMock()
    event.data = {"old_state": old_state, "new_state": new_state}

    coordinator._handle_feed_in_price_change(event)
    await hass.async_block_till_done()

    assert not refresh_called


@pytest.mark.asyncio
async def test_handle_feed_in_price_change_was_unavailable_triggers(hass, monkeypatch):
    """Sensor becoming available for the first time triggers a refresh."""
    coordinator = _make_coordinator(hass)
    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.05], [period], 60),
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coordinator, "async_request_refresh", fake_refresh)

    old_state = MagicMock()
    old_state.state = "unavailable"
    new_state = MagicMock()
    new_state.state = "0.05"
    event = MagicMock()
    event.data = {"old_state": old_state, "new_state": new_state}

    coordinator._handle_feed_in_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called


def test_schedule_mid_period_run_future(hass, monkeypatch):
    """Mid-period timer is registered when mid-point is in the future."""
    coordinator = _make_coordinator(hass)

    period_start = datetime(2026, 3, 21, 11, 0, 0, tzinfo=timezone.utc)
    now = datetime(2026, 3, 21, 11, 5, 0, tzinfo=timezone.utc)  # 5 min into period

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: now,
    )

    registered = []
    with patch(
        "custom_components.battery_controller.coordinator_optimization.async_track_point_in_time",
        side_effect=lambda hass, cb, t: registered.append(t) or (lambda: None),
    ):
        coordinator._schedule_mid_period_run(period_start, 60)

    assert len(registered) == 1
    assert registered[0] == period_start + timedelta(minutes=30)


def test_price_change_rearms_mid_period_run_after_rollover(hass, monkeypatch):
    """A rolled-over price array must still advance the period and re-arm.

    The other half of issue #187: the period start is read from the same
    forecast the optimizer plans on, so an array that still begins at midnight
    pins it. Then no later state change looks like a new period, the mid-period
    timer is never re-armed because its mid-point is already past, and the ~7
    minute cadence collapses to the hourly base interval until HA restarts.
    """
    coordinator = _make_coordinator(hass)
    coordinator._last_price = 0.30
    coordinator._last_period_start = None

    midnight = datetime(2026, 8, 24, 0, 0, 0, tzinfo=timezone.utc)
    now = midnight + timedelta(hours=5, minutes=20)
    entries = [
        {"start": (midnight + timedelta(minutes=15 * i)).isoformat(), "value": 0.30}
        for i in range(96)
    ]
    new_state = MagicMock()
    new_state.state = "0.30"
    new_state.attributes = {"net_prices_tomorrow": entries}
    old_state = MagicMock()
    old_state.state = "0.30"
    old_state.attributes = {}
    event = MagicMock()
    event.data = {"old_state": old_state, "new_state": new_state}

    for module in (
        "custom_components.battery_controller.coordinator_optimization",
        "custom_components.battery_controller.helpers",
    ):
        monkeypatch.setattr(f"{module}.dt_util.utcnow", lambda: now)
        monkeypatch.setattr(f"{module}.dt_util.now", lambda: now)
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())

    registered = []
    with patch(
        "custom_components.battery_controller.coordinator_optimization.async_track_point_in_time",
        side_effect=lambda hass, cb, t: registered.append(t) or (lambda: None),
    ):
        coordinator._handle_price_change(event)

    # The current period, not midnight — otherwise every later change looks
    # like the same period and nothing fires again.
    assert coordinator._last_period_start == midnight + timedelta(hours=5, minutes=15)
    assert registered, "the mid-period timer must be re-armed"
    assert registered[0] > now


def test_schedule_mid_period_run_past(hass, monkeypatch):
    """Mid-period timer is skipped when mid-point is already past."""
    coordinator = _make_coordinator(hass)

    period_start = datetime(2026, 3, 21, 11, 0, 0, tzinfo=timezone.utc)
    now = datetime(2026, 3, 21, 11, 35, 0, tzinfo=timezone.utc)  # past the 30-min mid

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: now,
    )

    registered = []
    with patch(
        "custom_components.battery_controller.coordinator_optimization.async_track_point_in_time",
        side_effect=lambda hass, cb, t: registered.append(t) or (lambda: None),
    ):
        coordinator._schedule_mid_period_run(period_start, 60)

    assert not registered, "should not schedule a timer when mid-point is past"


def test_schedule_mid_period_run_cancels_previous(hass, monkeypatch):
    """Scheduling a new mid-period run cancels any existing timer."""
    coordinator = _make_coordinator(hass)

    cancelled = []
    coordinator._unsub_mid_period_timer = lambda: cancelled.append(True)

    period_start = datetime(2026, 3, 21, 11, 0, 0, tzinfo=timezone.utc)
    now = datetime(2026, 3, 21, 11, 5, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: now,
    )

    with patch(
        "custom_components.battery_controller.coordinator_optimization.async_track_point_in_time",
        return_value=lambda: None,
    ):
        coordinator._schedule_mid_period_run(period_start, 60)

    assert cancelled, "previous mid-period timer must be cancelled"


def test_control_mode_getter(hass):
    """control_mode property getter returns _control_mode."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_HYBRID
    assert coord.control_mode == MODE_HYBRID


def test_last_failure_reason_getter(hass):
    """last_failure_reason property returns _last_failure_reason."""
    coord = _make_coordinator(hass)
    coord._last_failure_reason = "sensor unavailable"
    assert coord.last_failure_reason == "sensor unavailable"


def test_last_success_time_getter(hass):
    """last_success_time property returns _last_success_time."""

    coord = _make_coordinator(hass)
    t = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)
    coord._last_success_time = t
    assert coord.last_success_time == t


def test_optimization_enabled_getter(hass):
    """optimization_enabled property getter returns _optimization_enabled."""
    coord = _make_coordinator(hass)
    coord._optimization_enabled = False
    assert coord.optimization_enabled is False


def test_optimization_enabled_setter(hass):
    """optimization_enabled setter updates _optimization_enabled."""
    coord = _make_coordinator(hass)
    coord.optimization_enabled = False
    assert coord._optimization_enabled is False
    coord.optimization_enabled = True
    assert coord._optimization_enabled is True


@pytest.mark.asyncio
async def test_handle_price_model_refresh(hass):
    """_handle_price_model_refresh calls async_update_pattern on both models."""

    coord = _make_coordinator(hass)
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()

    await coord._handle_price_model_refresh(datetime.now(timezone.utc))

    coord._price_model.async_update_pattern.assert_called_once()
    coord._feed_in_price_model.async_update_pattern.assert_called_once()


def test_handle_price_change_no_new_state(hass):
    """_handle_price_change returns early when new_state is None."""
    coord = _make_coordinator(hass)
    event = MagicMock()
    event.data = {"new_state": None, "old_state": None}

    coord._handle_price_change(event)

    # Nothing recorded, nothing scheduled: the handler did not act on a
    # state it cannot read.
    assert coord._last_price is None
    assert coord._last_period_start is None


def test_handle_price_change_unavailable_state(hass, monkeypatch):
    """_handle_price_change returns early when state is unavailable."""
    coord = _make_coordinator(hass)
    new_state = MagicMock()
    new_state.state = "unavailable"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": None}

    coord._handle_price_change(event)

    assert coord._last_price is None
    assert coord._last_period_start is None


@pytest.mark.asyncio
async def test_handle_price_change_exception_in_extract(hass, monkeypatch):
    """_handle_price_change handles exceptions from extract_price_forecast."""
    coord = _make_coordinator(hass)

    def raise_exception(state):
        raise RuntimeError("parse error")

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        raise_exception,
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc),
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coord, "async_request_refresh", fake_refresh)

    # was_unavailable=True path (first price update) — triggers optimization even with exception
    coord._last_price = None
    new_state = MagicMock()
    new_state.state = "0.20"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": None}

    coord._handle_price_change(event)
    await hass.async_block_till_done()

    # was_unavailable=True so optimization is triggered
    assert refresh_called


@pytest.mark.asyncio
async def test_handle_price_change_was_unavailable(hass, monkeypatch):
    """was_unavailable=True triggers optimization."""
    coord = _make_coordinator(hass)
    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.20], [period], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period,
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coord, "async_request_refresh", fake_refresh)

    # old_state is unavailable → was_unavailable = True
    coord._last_price = None  # Also makes was_unavailable=True
    old_state = MagicMock()
    old_state.state = "unavailable"
    new_state = MagicMock()
    new_state.state = "0.20"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": old_state}

    coord._handle_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called
    assert coord._last_price == 0.20
    assert coord._last_period_start == period


def test_schedule_mid_period_run_period_start_none(hass, monkeypatch):
    """_schedule_mid_period_run with period_start=None returns immediately."""
    coord = _make_coordinator(hass)

    registered = []
    with patch(
        "custom_components.battery_controller.coordinator_optimization.async_track_point_in_time",
        side_effect=lambda hass, cb, t: registered.append(t) or (lambda: None),
    ):
        coord._schedule_mid_period_run(None, 60)

    assert not registered


@pytest.mark.asyncio
async def test_async_shutdown_unsubscribes_all(hass):
    """async_shutdown calls all unsub callables and clears them."""
    coord = _make_coordinator(hass)

    unsub_calls = {}
    for attr in (
        "_unsub_price",
        "_unsub_feed_in_price",
        "_unsub_soc",
        "_unsub_forecast",
        "_unsub_mid_period_timer",
        "_unsub_price_model_refresh",
        "_unsub_realtime",
    ):
        calls = []
        unsub_calls[attr] = calls
        setattr(coord, attr, lambda c=calls: c.append(True))

    await coord.async_shutdown()

    for attr, calls in unsub_calls.items():
        assert calls, f"{attr} unsub was not called"
        assert getattr(coord, attr) is None


@pytest.mark.asyncio
async def test_async_shutdown_no_unsubs(hass):
    """async_shutdown is safe when no unsub callables are set."""
    coord = _make_coordinator(hass)

    await coord.async_shutdown()

    # Every unsubscribe handle is still None; shutdown neither set nor
    # required one.
    for attr in (
        "_unsub_price",
        "_unsub_feed_in_price",
        "_unsub_soc",
        "_unsub_forecast",
        "_unsub_mid_period_timer",
        "_unsub_price_model_refresh",
        "_unsub_realtime",
    ):
        assert getattr(coord, attr) is None


def test_find_stale_power_sensor_fresh_sensors(hass):
    """Fresh sensors are not reported as stale."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = ["sensor.consumption"]
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.consumption", "500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.production", "200", {"unit_of_measurement": "W"})

    assert coord._find_stale_power_sensor(20.0) is None


def test_find_stale_power_sensor_detects_stale_production(hass, monkeypatch):
    """Production sensors are also covered by the staleness check."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = []
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.production", "200", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.production").last_reported
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=30),
    )

    stale = coord._find_stale_power_sensor(20.0)
    assert stale is not None
    sensor_id, age_s = stale
    assert sensor_id == "sensor.production"
    assert age_s == pytest.approx(30.0, abs=1.0)


def test_find_stale_power_sensor_skips_unavailable(hass, monkeypatch):
    """Unavailable sensors are excluded from the grid sum, so an old
    unavailable state must not flag the reading as stale (that would block
    every realtime update e.g. overnight)."""
    coord = _make_coordinator(hass)
    coord._power_consumption_sensors = []
    coord._power_production_sensors = ["sensor.production"]

    hass.states.async_set("sensor.production", "unavailable")
    prod_time = hass.states.get("sensor.production").last_reported
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: prod_time + timedelta(seconds=30),
    )

    assert coord._find_stale_power_sensor(20.0) is None


@pytest.mark.asyncio
async def test_handle_soc_available_triggers_refresh(hass):
    """_handle_soc_available triggers refresh when SoC becomes available."""
    coord = _make_coordinator(hass)

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    coord.async_request_refresh = fake_refresh

    old_state = MagicMock()
    old_state.state = "unavailable"
    new_state = MagicMock()
    new_state.state = "75.0"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": old_state}

    coord._handle_soc_available(event)
    await hass.async_block_till_done()

    assert refresh_called


def test_handle_soc_available_no_trigger_when_already_available(hass):
    """_handle_soc_available does not trigger when both old and new are available."""

    coord = _make_coordinator(hass)
    refresh_called = []
    coord.async_request_refresh = lambda: refresh_called.append(True)

    old_state = MagicMock()
    old_state.state = "70.0"
    new_state = MagicMock()
    new_state.state = "75.0"
    event = MagicMock()
    event.data = {"new_state": new_state, "old_state": old_state}

    coord._handle_soc_available(event)
    assert not refresh_called


@pytest.mark.asyncio
async def test_async_setup_with_power_sensors(hass):
    """async_setup with power sensors registers a realtime timer."""

    coord = make_optimization_coordinator(
        hass,
        battery_subentries=[],
        power_consumption_sensors=["sensor.grid_consumption"],
    )
    coord._price_model = MagicMock()
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model = MagicMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()

    registered_intervals = []
    with (
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_time_interval",
            side_effect=lambda h, cb, interval: (
                registered_intervals.append(interval) or (lambda: None)
            ),
        ),
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_state_change_event",
            return_value=lambda: None,
        ),
    ):
        await coord.async_setup()

    coord._price_model.async_update_pattern.assert_called_once()
    coord._feed_in_price_model.async_update_pattern.assert_called_once()
    # price_model_refresh, watchdog, nowcast and realtime intervals
    assert len(registered_intervals) == 4


@pytest.mark.asyncio
async def test_async_update_data_concurrency_guard_with_data(hass):
    """_async_update_data returns cached data when already running."""
    coord = _make_coordinator(hass)
    coord._optimization_running = True
    coord.data = {"control_mode": "cached"}

    result = await coord._async_update_data()
    assert result == {"control_mode": "cached"}
    assert coord._pending_optimization is True


@pytest.mark.asyncio
async def test_async_update_data_concurrency_guard_no_data_raises(hass):
    """_async_update_data raises UpdateFailed when running and no cached data."""

    coord = _make_coordinator(hass)
    coord._optimization_running = True
    coord.data = None

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


@pytest.mark.asyncio
async def test_async_update_data_disabled_returns_cached(hass):
    """_async_update_data returns cached data when optimization disabled."""
    coord = _make_coordinator(hass)
    coord._optimization_enabled = False
    coord.data = {"control_mode": "cached_disabled"}

    result = await coord._async_update_data()
    assert result == {"control_mode": "cached_disabled"}


@pytest.mark.asyncio
async def test_async_update_data_pending_schedules_rerun(hass, monkeypatch):
    """When _pending_optimization is set during a run, a re-run task is scheduled."""
    coord = _make_coordinator(hass)
    coord._optimization_running = False
    coord._pending_optimization = False

    async def fake_run():
        coord._pending_optimization = True
        return {"control_mode": "result"}

    monkeypatch.setattr(coord, "_run_optimization", fake_run)

    tasks = []

    def capture_task(coro):
        """Record the scheduled coroutine, then dispose of it.

        The real async_request_refresh is not patched here, so this receives a
        genuine coroutine object. Stashing it without ever scheduling it leaves
        it to be garbage collected un-awaited, which raises

            RuntimeWarning: coroutine 'DataUpdateCoordinator.async_request_refresh'
            was never awaited

        Closing it keeps the assertion below meaningful — the call still
        happened and is still recorded — without leaving a dangling coroutine
        that masks the same warning coming from real code.
        """
        tasks.append(coro)
        coro.close()

    monkeypatch.setattr(coord.hass, "async_create_task", capture_task)

    result = await coord._async_update_data()
    assert result == {"control_mode": "result"}
    assert tasks  # re-run was scheduled


def test_get_manual_setpoint_w_no_entry(hass):
    """_get_manual_setpoint_w returns default when entry not found."""
    from custom_components.battery_controller.const import (
        DEFAULT_MANUAL_POWER_SETPOINT_W,
    )

    coord = _make_coordinator(hass)
    coord.config["entry_id"] = "nonexistent-entry-id"

    result = coord._get_manual_setpoint_w()
    assert result == DEFAULT_MANUAL_POWER_SETPOINT_W


@pytest.mark.asyncio
async def test_handle_realtime_update_no_data_returns_early(hass):
    """_handle_realtime_update returns early when data is None."""
    coord = _make_coordinator(hass)
    coord.data = None
    coord._last_result = None
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    # No plan to follow, so no setpoint is computed or published.
    coord.zero_grid_controller.get_control_action.assert_not_called()
    assert coord.data is None


@pytest.mark.asyncio
async def test_handle_realtime_update_no_grid_returns_early(hass, monkeypatch):
    """_handle_realtime_update returns early when grid sensors unavailable."""
    coord = _make_coordinator(hass)
    hass.states.async_set("sensor.test_soc", "50", {"unit_of_measurement": "%"})
    coord.data = {"control_action": {}}
    coord._last_result = MagicMock()
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0

    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: None)

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    # Without a grid reading there is nothing to correct against, so no
    # setpoint is computed rather than one computed from a fictitious 0 W.
    coord.zero_grid_controller.get_control_action.assert_not_called()


@pytest.mark.asyncio
async def test_handle_realtime_update_changed_setpoint(hass, monkeypatch):
    """Changed setpoint triggers full data update with setpoint log."""

    coord = _make_coordinator(hass)
    old_state = BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle")
    coord.data = {
        "control_action": {
            "target_power_kw": 0.5,
            "action_mode": "idle",
            "raw_target_w": 500.0,
            "dp_schedule_w": 500.0,
            "mode": "follow_schedule",
        },
        "battery_state": old_state,
        "per_battery_states": {},
        "battery_setpoints": {},
        "optimal_power_kw": 0.5,
        "optimal_mode": "idle",
    }
    coord._last_result = MagicMock()
    coord._effective_mode = "idle"
    coord._controller_schedule_w = 500.0

    new_battery_state = BatteryState(
        soc_kwh=5.0, soc_percent=50.0, power_kw=-1.5, mode="charging"
    )
    monkeypatch.setattr(coord, "get_current_battery_state", lambda: new_battery_state)
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -300.0)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {"bat1": kw})
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    coord.zero_grid_controller.get_control_action = MagicMock(
        return_value={
            "target_power_kw": 1.5,  # Changed from 0.5
            "action_mode": "charging",
            "raw_target_w": 1500.0,
            "dp_schedule_w": 500.0,
            "mode": "follow_schedule",
        }
    )

    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert updated
    assert updated[-1]["control_action"]["target_power_kw"] == 1.5


@pytest.mark.asyncio
async def test_on_forecast_update_triggers_refresh_when_no_data(hass):
    """_on_forecast_update triggers refresh when forecast arrives and data is None."""

    weather_coordinator = MagicMock()
    weather_coordinator.data = {}
    forecast_coordinator = MagicMock()
    forecast_coordinator.data = {"pv_forecast_kw": [0.5]}

    listener_callbacks = []

    def mock_add_listener(callback):
        listener_callbacks.append(callback)
        return lambda: None

    forecast_coordinator.async_add_listener = mock_add_listener

    config = {
        "entry_id": "test-entry",
        CONF_PRICE_SENSOR: "sensor.test_price",
        CONF_CONTROL_MODE: MODE_FOLLOW_SCHEDULE,
        CONF_FIXED_FEED_IN_PRICE: 0.07,
        CONF_POWER_CONSUMPTION_SENSORS: [],
        CONF_POWER_PRODUCTION_SENSORS: [],
        "battery_subentries": [],
    }

    coord = OptimizationCoordinator(
        hass, weather_coordinator, forecast_coordinator, config
    )
    coord._price_model = MagicMock()
    coord._price_model.async_update_pattern = AsyncMock()
    coord._feed_in_price_model = MagicMock()
    coord._feed_in_price_model.async_update_pattern = AsyncMock()
    coord.data = None  # No data yet

    with (
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_time_interval",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.battery_controller.coordinator_optimization.async_track_state_change_event",
            return_value=lambda: None,
        ),
    ):
        await coord.async_setup()

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    coord.async_request_refresh = fake_refresh

    assert listener_callbacks, "async_add_listener should have been called"
    listener_callbacks[0]()
    await hass.async_block_till_done()

    assert refresh_called


@pytest.mark.asyncio
async def test_handle_price_change_significant_threshold_triggers(hass, monkeypatch):
    """_handle_price_change re-optimizes on >=10% price change within same period."""
    coord = _make_coordinator(hass)
    period = datetime(2026, 3, 21, 10, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.extract_price_forecast_with_timestamps",
        lambda state: ([0.20], [period], 60),
    )
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: period,
    )

    refresh_called = []

    async def fake_refresh():
        refresh_called.append(True)

    monkeypatch.setattr(coord, "async_request_refresh", fake_refresh)

    # Same period — only the threshold branch fires
    coord._last_price = 0.20
    coord._last_period_start = period

    old_mock = MagicMock()
    old_mock.state = "0.20"
    new_mock = MagicMock()
    new_mock.state = "0.25"  # 25% increase → above 10% threshold
    event = MagicMock()
    event.data = {"old_state": old_mock, "new_state": new_mock}

    coord._handle_price_change(event)
    await hass.async_block_till_done()

    assert refresh_called
    assert coord._last_price == pytest.approx(0.25)


def test_dc_pv_config_applied_to_battery_config(hass):
    """Entry-level DC-PV settings must reach the aggregated battery config.

    DC coupling lives on the PV-array subentries; battery subentries carry no
    DC-PV keys, so without the overlay pv_dc_coupled would always be False and
    the DP would never model passive DC MPPT charging.
    """
    coord = _make_dc_coordinator(hass)
    assert coord.battery_config.pv_dc_coupled is True
    assert coord.battery_config.pv_dc_peak_power_kwp == pytest.approx(3.5)


def test_dc_pv_config_not_applied_when_ac_only(hass):
    """Without entry-level DC coupling the battery config stays AC-only."""
    coord = _make_coordinator(hass)
    assert coord.battery_config.pv_dc_coupled is False
    assert coord.battery_config.pv_dc_peak_power_kwp == pytest.approx(0.0)


def test_get_manual_setpoint_w_with_entry(hass, monkeypatch):
    """_get_manual_setpoint_w reads setpoint from live entry options."""

    coord = _make_coordinator(hass)

    mock_entry = MagicMock()
    mock_entry.options = {CONF_MANUAL_POWER_SETPOINT_W: 800.0}
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: mock_entry)

    result = coord._get_manual_setpoint_w()
    # Negated: user enters positive=discharge, controller expects positive=charge
    assert result == pytest.approx(-800.0)


@pytest.mark.asyncio
async def test_handle_realtime_update_stale_sensor_returns_early(hass, monkeypatch):
    """_handle_realtime_update returns early when power sensor is stale."""
    coord = _make_coordinator(hass)
    hass.states.async_set("sensor.test_soc", "50", {"unit_of_measurement": "%"})
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord.data = {"control_action": {"target_power_kw": 1.0}}
    coord._last_result = MagicMock()
    coord._effective_mode = "follow_schedule"
    coord._controller_schedule_w = 1000.0

    hass.states.async_set("sensor.grid_w", "500", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.grid_w").last_updated

    # Mock utcnow past the stale limit: max(2.0 × 10.0, STALE_SENSOR_MIN_LIMIT_S)
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=90),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 500.0)

    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert not updated, "stale sensor must prevent any data update"


@pytest.mark.asyncio
async def test_stale_zero_grid_unwinds_toward_zero(hass, monkeypatch):
    """A stale (steady) grid sensor in zero_grid must still unwind an
    over-committed discharge toward zero.

    Reproduces the post-spike self-lock: after a Quooker/kettle spike the
    integrator is left discharging ~1.5 kW, which holds the grid at a steady
    export so an on-change power sensor stops updating and reads as "stale".
    The correction must not be skipped — reducing battery power changes the
    grid and wakes the sensor.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    # Battery left over-discharging 1500 W after a spike.
    coord.zero_grid_controller.reset_setpoint(-1500.0)
    coord.data = {
        "control_action": {"target_power_kw": -1.5, "target_power_w": -1500.0},
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-1.5, mode="discharging"
        ),
        "per_battery_states": {},
    }

    hass.states.async_set("sensor.grid_w", "-1300", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.grid_w").last_updated
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=90),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -1300.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-1.5, mode="discharging"
        ),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert updated, "stale steady grid must still correct an over-commitment"
    new_w = updated[-1]["control_action"]["target_power_w"]
    # Moved toward zero (covers only base load now), not held at -1500 W.
    assert -1500.0 < new_w <= 0.0
    assert abs(new_w) < 1500.0
    # The control mode is still zero_grid — not the instantaneous action.
    assert updated[-1]["optimal_mode"] == "zero_grid"


@pytest.mark.asyncio
async def test_realtime_zero_grid_reports_zero_grid_mode(hass, monkeypatch):
    """In zero_grid the real-time loop must report optimal_mode='zero_grid',
    not the instantaneous physical action, so the Optimal Mode sensor does not
    flip to 'discharging'/'charging' between optimizer runs.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(0.0)
    coord.data = {
        "control_action": {"target_power_kw": 0.0, "target_power_w": 0.0},
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }

    # Fresh sensor reading (not stale): importing 500 W → controller discharges.
    hass.states.async_set("sensor.grid_w", "500", {"unit_of_measurement": "W"})
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 500.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert updated, "a setpoint change must publish an update"
    # Physical action is discharging (covers the load) ...
    assert updated[-1]["control_action"]["action_mode"] == "discharging"
    # ... but the reported control mode stays zero_grid.
    assert updated[-1]["optimal_mode"] == "zero_grid"


@pytest.mark.asyncio
async def test_stale_zero_grid_rations_moves_away_from_zero(hass, monkeypatch):
    """A stale grid sensor gets exactly one correction away from zero, then holds.

    The step exists to break the deadlock in issue #174: refusing every such
    move can leave the setpoint parked near zero while the grid sits far from
    it, with nothing able to move either. Acting once changes the grid, which is
    what wakes an on-change sensor. A sensor that stays frozen gets no more:
    the second attempt is refused, so a dead reading cannot wind the battery up.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(-200.0)
    coord.data = {
        "control_action": {"target_power_kw": -0.2, "target_power_w": -200.0},
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-0.2, mode="discharging"
        ),
        "per_battery_states": {},
    }

    # Sensor frozen at a large import value.
    hass.states.async_set("sensor.grid_w", "2000", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.grid_w").last_updated
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=90),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 2000.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-0.2, mode="discharging"
        ),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    # First tick: one step is allowed — target = -200 - 0.5 x 2000 = -1200 W.
    await coord._handle_realtime_update(datetime.now(timezone.utc))
    assert updated, "the first correction away from zero must go through"
    assert updated[-1]["control_action"]["target_power_w"] == pytest.approx(-1200.0)
    coord.data = updated[-1]

    # Second tick on the same frozen reading: refused, setpoint held.
    updated.clear()
    await coord._handle_realtime_update(datetime.now(timezone.utc))
    assert not updated, "a frozen sensor must not wind the battery up further"
    # Integrator memory restored — not wound up further.
    assert coord.zero_grid_controller.last_target_w == pytest.approx(-1200.0)


@pytest.mark.asyncio
async def test_stale_zero_grid_escapes_small_setpoint_deadlock(hass, monkeypatch):
    """The reported deadlock: setpoint parked at 44 W while 580 W is exported.

    From the diagnostics on issue #174. The loop had just stepped the setpoint
    from -245 W up through +44 W; the house surplus is 334 W (battery - grid),
    so the next correction is upwards. Downstream ignored the 44 W command, so
    nothing moved, the sensor went quiet, and the old rule refused every further
    step because each one increases the setpoint. The escape must lift it.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(44.5)
    coord.data = {
        "control_action": {"target_power_kw": 0.0445, "target_power_w": 44.5},
        "battery_state": BatteryState(
            soc_kwh=3.253, soc_percent=65.06, power_kw=-0.246, mode="discharging"
        ),
        "per_battery_states": {},
    }

    hass.states.async_set("sensor.grid_w", "-580", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.grid_w").last_updated
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=90),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -580.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=3.253, soc_percent=65.06, power_kw=-0.246, mode="discharging"
        ),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert updated, "the setpoint must not stay parked while the grid exports"
    # 44.5 - 0.5 x (-580) = 334.5 W — the surplus the house actually has.
    assert updated[-1]["control_action"]["target_power_w"] == pytest.approx(334.5)


@pytest.mark.asyncio
async def test_realtime_publish_stamps_updated_at(hass, monkeypatch):
    """Every realtime publish records when it happened.

    Without it a snapshot the loop stopped refreshing is indistinguishable from
    a live one — the battery reported as discharging in the diagnostics on
    issue #174 was measured minutes before the file was read.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(0.0)
    coord.data = {
        "control_action": {"target_power_kw": 0.0, "target_power_w": 0.0},
        "battery_state": BatteryState(
            soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }
    hass.states.async_set("sensor.grid_w", "-800", {"unit_of_measurement": "W"})
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -800.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert updated, "a 800 W export must move the setpoint"
    assert "updated_at" in updated[-1]
    # Parseable ISO timestamp, not a bare object.
    datetime.fromisoformat(updated[-1]["updated_at"])


@pytest.mark.asyncio
async def test_moving_grid_reading_overrides_stale_timestamps(hass, monkeypatch):
    """A reading that keeps moving is not stale, whatever the timestamps say.

    The reported case (issue #174): an import meter reads exactly 0 W for as
    long as the house exports, so an on-change source stops publishing it and
    every configured sensor counts as stale — during the export the loop is
    meant to correct. The summed reading was changing on every tick throughout,
    so the loop must keep correcting instead of spending its one rationed step.
    """
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(0.0)
    coord.data = {
        "control_action": {"target_power_kw": 0.0, "target_power_w": 0.0},
        "battery_state": BatteryState(
            soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }
    # Timestamps say stale for the whole test.
    hass.states.async_set("sensor.grid_w", "-800", {"unit_of_measurement": "W"})
    state_time = hass.states.get("sensor.grid_w").last_updated
    monkeypatch.setattr(
        "custom_components.battery_controller.coordinator_optimization.dt_util.utcnow",
        lambda: state_time + timedelta(seconds=300),
    )
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    updated = []
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: updated.append(d))

    # Three ticks on a reading that keeps moving: every one must correct.
    for grid_w in (-800.0, -600.0, -400.0):
        monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda v=grid_w: v)
        await coord._handle_realtime_update(datetime.now(timezone.utc))
        if updated:
            coord.data = updated[-1]

    assert len(updated) == 3, "a moving reading must not be rationed as stale"
    # 0 + 400, then 400 + 300, then 700 + 200 — each tick corrects half the error.
    assert updated[-1]["control_action"]["target_power_w"] == pytest.approx(900.0)
    assert not coord._stale_escape_used


@pytest.mark.asyncio
async def test_stale_escape_resets_when_a_sensor_reports_again(hass, monkeypatch):
    """The one-step ration is per stale episode, not once per lifetime."""
    coord = _make_coordinator(hass)
    coord._stale_escape_used = True
    coord._control_mode = MODE_ZERO_GRID
    coord._power_consumption_sensors = ["sensor.grid_w"]
    coord._last_result = MagicMock()
    coord.zero_grid_controller.reset_setpoint(0.0)
    coord.data = {
        "control_action": {"target_power_kw": 0.0, "target_power_w": 0.0},
        "battery_state": BatteryState(
            soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }
    # Sensor reporting normally — not stale.
    hass.states.async_set("sensor.grid_w", "-400", {"unit_of_measurement": "W"})
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: -400.0)
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=3.0, soc_percent=60.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: None)

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    assert not coord._stale_escape_used


@pytest.mark.asyncio
async def test_handle_realtime_update_mode_zero_grid(hass, monkeypatch):
    """_handle_realtime_update uses zero_grid schedule when control mode is zero_grid."""
    coord = _make_coordinator(hass)
    coord._control_mode = MODE_ZERO_GRID
    coord._effective_mode = "charging"
    coord._controller_schedule_w = 1200.0
    coord.data = {
        "control_action": {
            "target_power_kw": 1.0,
            "action_mode": "charging",
            "raw_target_w": 1000.0,
            "dp_schedule_w": 1000.0,
            "mode": "follow_schedule",
        },
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }
    coord._last_result = MagicMock()

    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    captured = {}
    coord.zero_grid_controller.get_control_action = MagicMock(
        side_effect=lambda **kw: (
            captured.update(kw)
            or {
                "target_power_kw": 0.0,
                "target_power_w": 0.0,
                "action_mode": "zero_grid",
                "raw_target_w": 0.0,
                "dp_schedule_w": 0.0,
                "mode": "zero_grid",
            }
        )
    )
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 50.0)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: None)

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    # Zero-grid mode: dp_schedule_w must be 0
    assert captured.get("dp_schedule_w") == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_realtime_tick_stops_uneconomical_charge_import(hass, monkeypatch):
    """A charge importing on failed PV is released between runs, not after 15 min.

    The cached plan charges 1.2 kW; the meter says 0.5 kW is coming from the
    grid and the shadow price does not justify buying it. The tick must drop
    the setpoint rather than hold it until the next optimizer run.
    """
    captured = await _run_hybrid_realtime_charge_tick(
        hass, monkeypatch, grid_w=500.0, battery_power_kw=1.2, shadow_price=0.06
    )
    assert captured["mode"] == "zero_grid"
    assert captured["dp_schedule_w"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_realtime_tick_keeps_charge_when_grid_charging_pays(hass, monkeypatch):
    """Planned grid arbitrage survives the realtime re-check at its committed power."""
    captured = await _run_hybrid_realtime_charge_tick(
        hass, monkeypatch, grid_w=500.0, battery_power_kw=1.2, shadow_price=0.30
    )
    assert captured["mode"] == "follow_schedule"
    assert captured["dp_schedule_w"] == pytest.approx(1200.0)


@pytest.mark.asyncio
async def test_handle_realtime_update_mode_manual(hass, monkeypatch):
    """_handle_realtime_update reads live manual setpoint in MODE_MANUAL."""

    coord = _make_coordinator(hass)
    coord._control_mode = MODE_MANUAL
    coord._effective_mode = "idle"
    coord._controller_schedule_w = 0.0
    coord.data = {
        "control_action": {
            "target_power_kw": 0.0,
            "action_mode": "idle",
            "raw_target_w": 0.0,
            "dp_schedule_w": 0.0,
            "mode": "manual",
        },
        "battery_state": BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=0.0, mode="idle"
        ),
        "per_battery_states": {},
    }
    coord._last_result = MagicMock()

    monkeypatch.setattr(coord, "_get_manual_setpoint_w", lambda: -1000.0)

    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    captured = {}
    coord.zero_grid_controller.get_control_action = MagicMock(
        side_effect=lambda **kw: (
            captured.update(kw)
            or {
                "target_power_kw": -1.0,
                "target_power_w": -1000.0,
                "action_mode": "manual",
                "raw_target_w": -1000.0,
                "dp_schedule_w": -1000.0,
                "mode": "manual",
            }
        )
    )
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(
            soc_kwh=5.0, soc_percent=50.0, power_kw=-1.0, mode="discharging"
        ),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 100.0)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {})
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: None)

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    # Manual mode: schedule_w must come from _get_manual_setpoint_w (-1000 W)
    assert captured.get("dp_schedule_w") == pytest.approx(-1000.0)


@pytest.mark.asyncio
async def test_run_optimization_no_forecast_data_raises(hass, monkeypatch):
    """_run_optimization raises UpdateFailed when forecast data is None."""

    coord = _make_coordinator(hass)
    coord.forecast_coordinator.data = None
    monkeypatch.setattr(coord, "_refresh_battery_config", lambda: None)

    with pytest.raises(UpdateFailed):
        await coord._run_optimization()


@pytest.mark.asyncio
async def test_run_optimization_no_price_sensor_raises(hass, monkeypatch):
    """_run_optimization raises UpdateFailed when no price sensor configured."""

    coord = _make_coordinator(hass)
    coord._price_sensor = ""
    coord.forecast_coordinator.data = {
        "pv_forecast_kw": [0.0],
        "consumption_forecast_kw": [0.5],
        "current_pv_kw": 0.0,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.5,
    }
    monkeypatch.setattr(coord, "_refresh_battery_config", lambda: None)

    with pytest.raises(UpdateFailed):
        await coord._run_optimization()


@pytest.mark.asyncio
async def test_run_optimization_price_sensor_unavailable_creates_issue(
    hass, monkeypatch
):
    """A price sensor that stays away without model data becomes a repair issue."""

    coord = _make_coordinator(hass)
    coord._price_missing_since = dt_util.utcnow() - timedelta(
        seconds=PRICE_SENSOR_GRACE_S
    )
    coord.forecast_coordinator.data = {
        "pv_forecast_kw": [0.0],
        "consumption_forecast_kw": [0.5],
        "current_pv_kw": 0.0,
        "current_dc_pv_kw": 0.0,
        "current_consumption_kw": 0.5,
    }
    monkeypatch.setattr(coord, "_refresh_battery_config", lambda: None)
    monkeypatch.setattr(coord._price_model, "has_data", lambda: False)
    hass.states.async_set("sensor.test_price", "unavailable")

    with patch(
        "custom_components.battery_controller.coordinator_optimization.ir.async_create_issue"
    ) as mock_create_issue:
        with pytest.raises(UpdateFailed):
            await coord._run_optimization()

    mock_create_issue.assert_called_once()
    assert "not available" in coord.last_failure_reason


@pytest.mark.asyncio
async def test_run_optimization_price_sensor_unavailable_uses_model_fallback(
    hass, optimization_run, monkeypatch
):
    """With no live prices the historical model supplies the forecast."""
    h = optimization_run()
    h.price_sensor_state = "unavailable"
    h.price_model_has_data = True
    h.extract_price = lambda state: ([], [], 60)
    monkeypatch.setattr(
        h.coord._price_model, "forecast", lambda **kw: [0.21, 0.22] * 12
    )

    data = await h.run()

    assert h.captured["prices"][:2] == [0.21, 0.22]
    assert data["price_forecast_source"] == "historical_model"


@pytest.mark.asyncio
async def test_run_optimization_feed_in_sensor_unavailable_uses_fixed_price(
    hass, optimization_run
):
    """An unavailable feed-in sensor falls back to CONF_FIXED_FEED_IN_PRICE.

    Handing the optimizer nothing would make every step fall back to the grid
    buy price and zero the terminal value of stored energy, which makes PV
    arbitrage look unprofitable.
    """
    h = optimization_run()
    h.coord.config[CONF_FEED_IN_PRICE_SENSOR] = "sensor.feed_in"
    hass.states.async_set("sensor.feed_in", "unavailable")

    await h.run()

    # the factory configures CONF_FIXED_FEED_IN_PRICE = 0.07
    assert h.captured["feed_in"] == [0.07, 0.07]


@pytest.mark.asyncio
async def test_run_optimization_mode_zero_grid(hass, optimization_run):
    """zero_grid publishes the mode itself, not the DP's schedule power."""
    h = optimization_run()
    h.coord._control_mode = MODE_ZERO_GRID

    data = await h.run()

    assert data["optimal_mode"] == "zero_grid"
    assert data["optimal_power_kw"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_run_optimization_mode_manual(hass, optimization_run, monkeypatch):
    """manual reads the live setpoint rather than the DP schedule."""

    h = optimization_run()
    h.coord._control_mode = MODE_MANUAL
    h.grid_w = 50.0
    h.control_action = {
        "target_power_kw": -0.9,
        "target_power_w": -900.0,
        "action_mode": "manual",
        "raw_target_w": -900.0,
        "dp_schedule_w": -900.0,
        "mode": "manual",
    }
    monkeypatch.setattr(h.coord, "_get_manual_setpoint_w", lambda: -900.0)

    data = await h.run()

    assert data["optimal_mode"] == "manual"
    assert data["optimal_power_kw"] == pytest.approx(-0.9)


@pytest.mark.asyncio
async def test_degradation_per_cycle_converted_to_per_kwh_throughput(
    hass, optimization_run
):
    """One cycle moves the usable capacity twice, so divide by 2 x usable_kwh.

    Dividing by usable_kwh alone would make a full cycle cost double the
    configured per-cycle value.
    """
    h = optimization_run(max_soc_percent=100.0)
    h.entry_options = {CONF_DEGRADATION_COST_PER_CYCLE: 0.05}

    await h.run()

    usable_kwh = h.coord.battery_config.max_soc_kwh - h.coord.battery_config.min_soc_kwh
    assert usable_kwh == pytest.approx(9.0)
    assert h.captured["degradation_cost_per_kwh"] == pytest.approx(
        0.05 / (2 * usable_kwh)
    )


# Feed-in interval handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feed_in_forecast_resampled_from_native_interval(hass, optimization_run):
    """Hourly feed-in prices are projected onto the 15-min grid price steps."""
    h = optimization_run()
    h.coord.config[CONF_FEED_IN_PRICE_SENSOR] = "sensor.feed_in"
    h.prices = [0.20, 0.21, 0.22, 0.23]
    h.price_interval = 15
    # Two HOURLY feed-in values via the generic forecast attribute.
    hass.states.async_set("sensor.feed_in", "0.10", {"forecast": [0.10, 0.20]})

    real_extract = extract_price_forecast_with_timestamps

    def _extract(state):
        if state.entity_id == "sensor.test_price":
            return (h.prices, h._times(), 15)
        return real_extract(state)

    h.extract_price = _extract

    await h.run()

    # The first hourly value covers all four quarter-hour steps; without
    # interval-aware projection the second value would appear at step 1.
    assert h.captured["feed_in"][:4] == pytest.approx([0.10, 0.10, 0.10, 0.10])


@pytest.mark.asyncio
async def test_missing_feed_in_price_does_not_move_the_later_ones(
    hass, optimization_run
):
    """An unpublished feed-in hour keeps the price before it, not the one after."""
    h = optimization_run()
    h.coord.config[CONF_FEED_IN_PRICE_SENSOR] = "sensor.feed_in"
    h.prices = [0.20, 0.21, 0.22, 0.23]
    hass.states.async_set(
        "sensor.feed_in", "0.10", {"forecast": [0.10, None, 0.30, 0.40]}
    )

    real_extract = extract_price_forecast_with_timestamps

    def _extract(state):
        if state.entity_id == "sensor.test_price":
            return (h.prices, h._times(), 60)
        return real_extract(state)

    h.extract_price = _extract

    await h.run()

    assert h.captured["feed_in"] == pytest.approx([0.10, 0.10, 0.30, 0.40])


@pytest.mark.asyncio
async def test_feed_in_forecast_not_overlapping_horizon_uses_fixed_price(
    hass, optimization_run
):
    """A feed-in series that misses the horizon entirely falls back to the fixed price.

    An empty feed-in forecast must never reach the optimizer: every step would
    fall back to the grid buy price and the terminal value of stored energy
    would become 0, making PV arbitrage look unprofitable.
    """
    h = optimization_run()
    h.coord.config[CONF_FEED_IN_PRICE_SENSOR] = "sensor.feed_in"
    hass.states.async_set("sensor.feed_in", "0.10")

    def _extract(state):
        if state.entity_id == "sensor.test_price":
            return (h.prices, h._times(), 60)
        # Only tomorrow's prices published: no step window overlaps them.
        return (
            [0.10, 0.10],
            [h.now + timedelta(days=1, minutes=15 * i) for i in range(2)],
            15,
        )

    h.extract_price = _extract

    await h.run()

    assert h.captured["feed_in"], "optimizer must not receive an empty feed-in list"
    assert h.captured["feed_in"] == pytest.approx([0.07, 0.07])


@pytest.mark.asyncio
async def test_model_extension_lands_on_the_hours_it_predicts(hass, optimization_run):
    """The modelled tail must not be shifted off the steps it fills.

    A 15-minute price sensor publishing through the end of the day leaves a
    live series covering a non-integral number of hours from the top of the
    current hour. Deriving the model's start from that step count (instead of
    from the first uncovered step's own timestamp) placed the whole modelled
    tail an hour late, moving the next day's charge and discharge windows with
    it.
    """
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    h = optimization_run()
    _quarter_hourly_day_ahead_run(h)
    h.coord._price_model = _hour_coded_model()

    data = await h.run()

    prices = h.captured["prices"]
    # 36 hours of horizon at 15 minutes per step.
    assert len(prices) == 144
    # Steps 0..42 are the live prices; the model fills the rest, starting at
    # the step right after the last live one — 00:00 local, not 23:00.
    assert prices[:43] == [0.20] * 43
    assert prices[43:47] == pytest.approx([1.00] * 4)
    # Each following hour keeps its own value, four steps at a time.
    assert prices[47:51] == pytest.approx([1.01] * 4)
    assert prices[51:55] == pytest.approx([1.02] * 4)
    # And the tail of the horizon is still on the hour: step 143 starts at
    # 01:00 local on the day after tomorrow.
    assert prices[143] == pytest.approx(1.01)

    # The reference series published for comparison follows the same grid.
    model_series = data["price_forecast_model"]
    assert len(model_series) == 144
    # Step 0 is the 13:22-13:30 remainder of the current period, still hour 13.
    assert model_series[0] == pytest.approx(1.13)
    # Step 3 starts at 14:00 — the hour must turn over with the clock, not one
    # step later because step 0 was a partial period.
    assert model_series[2] == pytest.approx(1.13)
    assert model_series[3] == pytest.approx(1.14)
    assert model_series[43] == pytest.approx(1.00)


@pytest.mark.asyncio
async def test_model_extension_slices_weather_from_its_own_anchor(
    hass, optimization_run
):
    """GHI/wind must be sliced relative to the weather series' own start.

    The weather coordinator refreshes on its own schedule and anchors its
    series to the hour of its last fetch, which can be an hour behind the
    optimizer run. Assuming element 0 is the current hour fed the model the
    wrong hours' weather.
    """
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    calls: list[dict] = []
    h = optimization_run()
    _quarter_hourly_day_ahead_run(h)
    h.coord._price_model = _hour_coded_model(calls)
    # Weather last fetched at 10:00 UTC — an hour before the run. Element i is
    # the hour 10:00 + i, so the extension starting at 22:00 UTC needs element
    # 12 and the reference series, starting at 11:00 UTC, element 1.
    h.coord.weather_coordinator.data = {
        "forecast_start_utc": datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc),
        "radiation_forecast": [float(i) for i in range(48)],
        "wind_speed_forecast": [float(i) / 10 for i in range(48)],
    }

    await h.run()

    by_start = {dt_util.as_utc(c["start_time"]): c for c in calls}
    extension = by_start[datetime(2026, 8, 12, 22, 0, tzinfo=timezone.utc)]
    assert extension["ghi_forecast"][0] == pytest.approx(12.0)
    assert extension["wind_forecast"][0] == pytest.approx(1.2)
    reference = by_start[datetime(2026, 8, 12, 11, 0, tzinfo=timezone.utc)]
    assert reference["ghi_forecast"][0] == pytest.approx(1.0)
    assert reference["wind_forecast"][0] == pytest.approx(0.1)


def test_controller_tuning_follows_the_live_options(hass, monkeypatch):
    """The number entities' tuning reaches the controller without a reload."""
    coord = _make_coordinator(hass)
    live_entry = MagicMock()
    live_entry.options = {
        CONF_ZERO_GRID_DEADBAND_W: 300.0,
        CONF_ZERO_GRID_OFFSET_W: 60.0,
    }
    monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda eid: live_entry)

    coord._zero_grid_offset_applies = True
    coord._control_action(
        grid_is_live=True,
        current_grid_w=0.0,
        current_soc_kwh=5.0,
        current_battery_w=0.0,
        dp_schedule_w=0.0,
        mode="idle",
    )

    assert coord.zero_grid_controller.config.deadband_w == 300.0
    assert coord.zero_grid_controller.config.offset_w == 60.0


@pytest.mark.asyncio
async def test_realtime_does_not_execute_a_stale_plan_while_disabled(hass, monkeypatch):
    """With the optimizer paused, the cached charge step is not executed."""
    coord = _make_coordinator(hass)
    coord.data = {
        "control_action": {"target_power_kw": 1.0, "target_power_w": 1000.0},
        "battery_state": BatteryState(soc_kwh=5.0, soc_percent=50.0),
        "per_battery_states": {},
    }
    coord._last_result = MagicMock()
    coord._effective_mode = ACTION_CHARGING
    coord._controller_schedule_w = 1000.0
    coord.optimization_enabled = False
    monkeypatch.setattr(
        coord,
        "get_current_battery_state",
        lambda: BatteryState(soc_kwh=5.0, soc_percent=50.0),
    )
    monkeypatch.setattr(coord, "_get_realtime_grid_w", lambda: 0.0)
    monkeypatch.setattr(coord, "_split_setpoint", lambda kw, _mode="": {"bat1": kw})
    monkeypatch.setattr(coord, "async_set_updated_data", lambda d: None)
    coord.zero_grid_controller = MagicMock()
    coord.zero_grid_controller.config.response_time_s = 10.0
    coord.zero_grid_controller.get_control_action = MagicMock(
        return_value={
            "target_power_kw": 0.0,
            "target_power_w": 0.0,
            "raw_target_w": 0.0,
            "dp_schedule_w": 0.0,
            "mode": "idle",
        }
    )

    await coord._handle_realtime_update(datetime.now(timezone.utc))

    kwargs = coord.zero_grid_controller.get_control_action.call_args.kwargs
    assert kwargs["mode"] == "idle"
    assert kwargs["dp_schedule_w"] == 0.0


@pytest.mark.asyncio
async def test_feed_in_sensor_without_usable_periods_uses_fixed_price(
    hass, optimization_run
):
    """A readable feed-in sensor whose periods have all elapsed never yields None.

    The empty list used to reach the optimizer as None, which then priced every
    export at the grid buy price.
    """
    h = optimization_run()
    h.coord.config[CONF_FEED_IN_PRICE_SENSOR] = "sensor.feed_in"
    hass.states.async_set("sensor.feed_in", "0.10")

    def _extract(state):
        if state.entity_id == "sensor.test_price":
            return (h.prices, h._times(), 60)
        return ([], [], 60)

    h.extract_price = _extract

    await h.run()

    assert h.captured["feed_in"] == pytest.approx([0.07, 0.07])


@pytest.mark.asyncio
async def test_effective_price_is_the_feed_in_price_during_a_surplus(optimization_run):
    """Only the hour the plan exports in is priced at the feed-in price."""
    h = optimization_run()
    h.prices = [0.20, 0.22, 0.24]
    h.pv = [0.0, 3.0, 0.0]

    data = await h.run()

    assert data["effective_price_forecast"] == pytest.approx([0.20, 0.07, 0.24])
    assert data["price_period_starts"] == [
        h.now + timedelta(hours=hour) for hour in range(3)
    ]
    assert data["estimated_prices_from"] is None


@pytest.mark.asyncio
async def test_stored_surplus_is_priced_after_wear_and_spread(optimization_run):
    """Charging from PV: stored value minus what storing costs."""
    h = optimization_run()
    h.prices = [0.30, 0.30]
    h.pv = [1.5, 0.0]
    h.entry_options = {"min_price_spread": 0.04}
    h.result = replace(
        h._result(),
        power_schedule_kw=[1.0, -0.5],
        mode_schedule=["charging", "discharging"],
        shadow_price_eur_kwh=0.25,
    )

    data = await h.run()

    config = h.captured["battery_config"]
    wear = h.captured["degradation_cost_per_kwh"]
    assert wear > 0
    stored = config.charge_efficiency * (0.25 - wear - 0.02)
    assert 0.07 < stored < 0.30
    # The battery covers the house in the second hour: the buy price
    assert data["effective_price_forecast"] == pytest.approx([stored, 0.30])


@pytest.mark.asyncio
async def test_estimated_prices_are_marked(optimization_run, monkeypatch):
    """The model extends the horizon; its first period is published."""
    h = optimization_run()
    h.price_model_has_data = True
    monkeypatch.setattr(
        h.coord._price_model, "forecast", lambda hours=24, **_kw: [0.2] * hours
    )

    data = await h.run()

    assert data["estimated_prices_from"] == h.now + timedelta(hours=2)


@pytest.mark.asyncio
async def test_zero_grid_disabled_publishes_battery_controlled_setpoint(
    hass, optimization_run
):
    """zero_grid_enabled = False leaves zero-grid to the battery itself."""
    h = optimization_run()
    h.coord._control_mode = MODE_ZERO_GRID
    h.coord._power_consumption_sensors = ["sensor.import_w"]
    h.coord.config["zero_grid_enabled"] = False
    h.control_action = {"target_power_kw": 0.8, "target_power_w": 800.0}

    data = await h.run()

    assert h.coord._realtime_control_enabled is False
    assert data["control_action"]["target_power_w"] == 0.0


@pytest.mark.asyncio
async def test_historical_price_fallback_is_anchored_on_the_hour(
    hass, optimization_run, monkeypatch
):
    """The model fallback asks for whole hours, not 'now + n hours'."""
    h = optimization_run()
    h.now = h.now.replace(minute=23)
    h.price_sensor_state = "unavailable"
    h.price_model_has_data = True
    calls = []

    def _forecast(hours=24, start_time=None, **_kw):
        calls.append(start_time)
        return [0.2] * hours

    monkeypatch.setattr(h.coord._price_model, "forecast", _forecast)

    await h.run()

    assert calls, "historical model was not consulted"
    assert calls[0].minute == 0 and calls[0].second == 0


@pytest.mark.asyncio
async def test_paused_optimizer_stands_down_cached_plan_without_realtime_loop(
    hass, monkeypatch
):
    """With no real-time loop, a paused optimizer must not republish a charge."""
    coord = _make_coordinator(hass)
    hass.states.async_set("sensor.test_soc", "50", {"unit_of_measurement": "%"})
    coord.data = {
        "control_action": {"target_power_w": 1200.0, "current_grid_w": 0.0},
        "battery_state": BatteryState(soc_kwh=5.0, soc_percent=50.0),
        "battery_setpoints": {"bat1": 1.2},
        "optimal_mode": ACTION_CHARGING,
        "optimal_power_kw": 1.2,
    }
    coord._effective_mode = ACTION_CHARGING
    coord._controller_schedule_w = 1200.0
    coord.zero_grid_controller.reset_setpoint(1200.0)
    coord.optimization_enabled = False

    data = await coord._async_update_data()

    assert data["control_action"]["target_power_w"] == 0.0
    assert data["optimal_mode"] == "idle"
    assert data["battery_setpoints"] == {"bat1": 0.0}
