"""A zero_grid error is corrected once, by the real-time loop or by the run."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.battery_controller.battery_model import BatteryState
from custom_components.battery_controller.const import (
    CONF_CONTROL_MODE,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_ZERO_GRID_RESPONSE_TIME_S,
    MODE_ZERO_GRID,
)

from .conftest import make_optimization_coordinator
from .harness import OptimizationRunHarness

GRID = "sensor.grid"


@pytest.fixture
def harness(hass: HomeAssistant, monkeypatch) -> OptimizationRunHarness:
    """A system that exports 1023 W while the battery charges with 268 W."""
    hass.states.async_set(GRID, "-1023", {"unit_of_measurement": "W"})
    coordinator = make_optimization_coordinator(
        hass,
        **{
            CONF_CONTROL_MODE: MODE_ZERO_GRID,
            CONF_POWER_CONSUMPTION_SENSORS: [GRID],
            CONF_ZERO_GRID_RESPONSE_TIME_S: 20.0,
        },
    )
    harness = OptimizationRunHarness(hass, monkeypatch, coordinator)
    harness.real_zero_grid_controller = True
    harness.grid_w = -1023.0
    return harness


async def _run(harness: OptimizationRunHarness, after_s: float = 0) -> float:
    harness.now += timedelta(seconds=after_s)
    harness.coord.data = await harness.run()
    return harness.coord.data["control_action"]["target_power_w"]


async def _tick(harness: OptimizationRunHarness, after_s: float = 0) -> float:
    harness.now += timedelta(seconds=after_s)
    await harness.coord._handle_realtime_update(harness.now)
    return harness.coord.data["control_action"]["target_power_w"]


async def _started(harness: OptimizationRunHarness, setpoint_w: float = 268.0) -> None:
    """Complete a first run, then continue from a known setpoint."""
    await _run(harness)
    harness.coord._find_stale_power_sensor = lambda limit_s: None
    harness.coord.zero_grid_controller.reset_setpoint(setpoint_w)


@pytest.mark.parametrize("after_s", [2, 19, 21])
async def test_run_next_to_a_tick_does_not_correct_again(
    harness: OptimizationRunHarness, after_s: float
) -> None:
    """The run used to go on to 1291 W on the same reading."""
    await _started(harness)
    assert await _tick(harness) == pytest.approx(779.5)
    assert await _run(harness, after_s) == pytest.approx(779.5)
    action = harness.coord.data["control_action"]
    assert action["mode"] == "zero_grid"
    assert action["current_grid_w"] == -1023.0
    # The loop goes on from there.
    assert await _tick(harness, 20) == pytest.approx(1291.0)


async def test_run_corrects_when_the_loop_does_not(
    harness: OptimizationRunHarness,
) -> None:
    """At the start, and when the loop has missed a tick."""
    assert await _run(harness) == pytest.approx(511.5)
    await _started(harness)
    await _tick(harness)
    assert await _run(harness, 31) == pytest.approx(1291.0)


async def test_silent_sensor(harness: OptimizationRunHarness) -> None:
    """A silent sensor gets one step per tick or run, and a run frees the loop."""
    await _started(harness)
    harness.coord._find_stale_power_sensor = lambda limit_s: (GRID, 99.0)
    harness.coord._last_grid_reading_w = -1023.0
    # The one step away from zero that a silent sensor is allowed.
    assert await _tick(harness) == pytest.approx(779.5)
    assert await _run(harness, 2) == pytest.approx(779.5)
    # After that the loop refuses, and a later run may correct.
    assert await _tick(harness, 20) == pytest.approx(779.5)
    assert await _run(harness, 20) == pytest.approx(1291.0)


async def test_setpoint_of_another_mode_is_not_held(
    harness: OptimizationRunHarness,
) -> None:
    """A manual charge must not go on after switching back to zero_grid."""
    await _started(harness)
    await _tick(harness)
    harness.coord.data = harness.coord._data_with_action(
        harness.coord.data, "manual", 3000.0
    )
    harness.grid_w = 2000.0
    assert await _run(harness, 2) == pytest.approx(2000.0)


async def test_held_setpoint_respects_the_limits(
    harness: OptimizationRunHarness,
) -> None:
    """Holding must not charge a full battery or overload the connection."""
    await _started(harness, 2000.0)
    await _tick(harness)
    harness.coord.battery_config.max_grid_power_kw = 1.0
    harness.grid_w = 3000.0
    capped = await _run(harness, 2)
    assert capped == pytest.approx(2511.5 - 0.5 * 2000)

    harness.battery_state = BatteryState(
        soc_kwh=harness.coord.battery_config.max_soc_kwh,
        soc_percent=90.0,
        power_kw=1.5,
        mode="charging",
    )
    assert await _run(harness, 2) == 0.0
