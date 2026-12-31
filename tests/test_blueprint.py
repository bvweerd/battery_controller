"""The blueprint that connects the setpoint to an inverter, run by Home Assistant."""

from __future__ import annotations

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

BLUEPRINT = Path(__file__).parents[1] / "blueprints/automation/control_inverter.yaml"
# What a Dutch Home Assistant names it: the blueprint must not care.
SETPOINT = "sensor.battery_controller_batterij_setpoint"


@pytest.fixture
async def inverter(hass, tmp_path):
    """Automation from the blueprint; returns a builder for its command log."""
    hass.config.config_dir = str(tmp_path)
    folder = tmp_path / "blueprints/automation/bvweerd"
    folder.mkdir(parents=True)
    shutil.copy(BLUEPRINT, folder)
    calls = async_mock_service(hass, "test", "command")

    def command(name: str) -> list[dict]:
        data = {"name": name, "power": "{{ power_w }}"}
        return [{"action": "test.command", "data": data}]

    async def _build(**inputs):
        inputs = {
            "setpoint_sensor": SETPOINT,
            "charge_actions": command("charge"),
            "discharge_actions": command("discharge"),
            "stop_actions": command("stop"),
            **inputs,
        }
        blueprint = {"path": "bvweerd/control_inverter.yaml", "input": inputs}
        config = {"automation": {"use_blueprint": blueprint}}
        assert await async_setup_component(hass, "automation", config)
        await hass.async_block_till_done()
        assert hass.states.get("automation.automation_0").state == "on"

        async def _set(value) -> list[tuple[str, int]]:
            calls.clear()
            hass.states.async_set(SETPOINT, str(value))
            await hass.async_block_till_done()
            return [(c.data["name"], c.data["power"]) for c in calls]

        async def _wait(minutes: int) -> list[tuple[str, int]]:
            calls.clear()
            async_fire_time_changed(
                hass, dt_util.utcnow() + timedelta(minutes=minutes, seconds=1)
            )
            await hass.async_block_till_done()
            return [(c.data["name"], c.data["power"]) for c in calls]

        return _set, _wait, command

    return _build


async def test_the_setpoint_reaches_the_inverter_with_the_right_sign(inverter):
    set_to, _, _ = await inverter()
    assert await set_to(-4900) == [("charge", 4900)]
    assert await set_to(1500.4) == [("discharge", 1500)]
    assert await set_to(-50) == [("stop", 50)]
    assert await set_to(0) == [("stop", 0)]


@pytest.mark.parametrize("missing", ["unavailable", "unknown"])
async def test_a_missing_setpoint_sends_nothing(inverter, missing):
    """A reload of the integration must not interrupt the battery."""
    set_to, wait, _ = await inverter()
    await set_to(-4900)
    assert await set_to(missing) == []
    assert await wait(6) == []
    assert await set_to(-4000) == [("charge", 4000)]


async def test_a_setpoint_that_stays_away_runs_the_chosen_actions(inverter):
    actions = [{"action": "test.command", "data": {"name": "safe", "power": 0}}]
    set_to, wait, _ = await inverter(missing_actions=actions)
    await set_to(1500)
    assert await set_to("unavailable") == []
    assert await wait(4) == []
    assert await wait(6) == [("safe", 0)]
