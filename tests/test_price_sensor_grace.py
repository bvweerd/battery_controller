"""A price sensor that loads later than the integration, on a real config entry."""

from __future__ import annotations

from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.battery_controller.const import DOMAIN, PRICE_SENSOR_GRACE_S

from .test_entity_names import _setup

PRICE_SENSOR = "sensor.price"
ISSUE = (DOMAIN, "price_sensor_unavailable")


async def _wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    """Let time pass in steps short enough for every retry to run."""
    for _ in range(int(seconds // 30)):
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


def _publish_price(hass: HomeAssistant) -> None:
    start = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set(
        PRICE_SENSOR,
        "0.20",
        {
            "raw_today": [
                {
                    "start": (start + timedelta(hours=i)).isoformat(),
                    "end": (start + timedelta(hours=i + 1)).isoformat(),
                    "value": 0.20,
                }
                for i in range(6)
            ]
        },
    )


@pytest.fixture
async def entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry set up before its price sensor exists."""
    config_entry, _ = await _setup(hass, price=None)
    return config_entry


async def test_late_price_sensor_raises_no_issue(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry
) -> None:
    """The normal start: the price arrives within the grace period."""
    issues = ir.async_get(hass)
    assert issues.async_get_issue(*ISSUE) is None

    await _wait(hass, freezer, 60)
    _publish_price(hass)
    await _wait(hass, freezer, PRICE_SENSOR_GRACE_S * 2)

    assert issues.async_get_issue(*ISSUE) is None
    assert entry.runtime_data.optimization_coordinator.last_update_success


async def test_missing_price_sensor_raises_an_issue_that_clears_itself(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry
) -> None:
    """A lasting outage is reported, and withdrawn once the price is back."""
    issues = ir.async_get(hass)
    await _wait(hass, freezer, PRICE_SENSOR_GRACE_S + 120)
    assert issues.async_get_issue(*ISSUE) is not None

    _publish_price(hass)
    await _wait(hass, freezer, 60)
    assert issues.async_get_issue(*ISSUE) is None
