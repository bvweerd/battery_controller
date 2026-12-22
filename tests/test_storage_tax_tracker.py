"""Following the origin of the battery content, and using it in a run."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.battery_controller import coordinator_optimization
from custom_components.battery_controller.const import (
    CONF_BATTERY_POWER_SENSOR,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CAPACITY_KWH,
    CONF_CHARGE_EFFICIENCY_CURVE,
    CONF_DISCHARGE_EFFICIENCY_CURVE,
    CONF_POWER_CONSUMPTION_SENSORS,
    CONF_POWER_PRODUCTION_SENSORS,
    CONF_STORAGE_TAX_CREDIT,
    CONF_STORAGE_TAX_START,
    DOMAIN,
)
from custom_components.battery_controller.storage_tax import BatteryContent
from custom_components.battery_controller.storage_tax_tracker import (
    ISSUE_NOT_MEASURABLE,
    GridShareTracker,
)

from .conftest import make_optimization_coordinator

GRID = "sensor.grid"
POWER = "sensor.battery_power"
SOC = "sensor.test_soc"
STORE = f"{DOMAIN}_test-entry_storage_tax"
ETA = 0.9487
NEW_YEAR = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _coordinator(hass: HomeAssistant, **config: Any):
    config.setdefault(CONF_STORAGE_TAX_CREDIT, 0.1065)
    config.setdefault(CONF_POWER_CONSUMPTION_SENSORS, [GRID])
    config.setdefault(
        "battery_subentries",
        [
            (
                "bat1",
                {
                    CONF_CAPACITY_KWH: 10.0,
                    CONF_BATTERY_SOC_SENSOR: SOC,
                    CONF_BATTERY_POWER_SENSOR: POWER,
                },
            )
        ],
    )
    return make_optimization_coordinator(hass, **config)


def _publish(
    hass: HomeAssistant,
    *,
    grid_w: float | str,
    battery_w: float | str,
    soc: float,
    unit: str = "W",
) -> None:
    hass.states.async_set(GRID, str(grid_w), {"unit_of_measurement": "W"})
    hass.states.async_set(POWER, str(battery_w), {"unit_of_measurement": unit})
    hass.states.async_set(SOC, str(soc), {"unit_of_measurement": "%"})


async def _pass(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float
) -> None:
    for _ in range(int(minutes * 2)):
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


@pytest.fixture
async def start(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    """Start a tracker at a given time, with an empty battery (min SoC)."""
    trackers: list[GridShareTracker] = []

    async def _start(at: datetime = NEW_YEAR, **config: Any) -> GridShareTracker:
        await hass.config.async_set_time_zone("UTC")
        freezer.move_to(at)
        _publish(hass, grid_w=0, battery_w=0, soc=10)
        tracker = _coordinator(hass, **config).grid_share_tracker
        trackers.append(tracker)
        await tracker.async_start()
        await _pass(hass, freezer, 0.5)
        return tracker

    yield _start
    for tracker in trackers:
        await tracker.async_stop()


async def test_grid_charge_counts_as_grid_energy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """Half of the charge is covered by import, so half is grid energy."""
    tracker = await start()
    _publish(hass, grid_w=2000, battery_w=4000, soc=10)
    await _pass(hass, freezer, 14)
    _publish(hass, grid_w=0, battery_w=0, soc=19.5)
    await _pass(hass, freezer, 1)
    assert tracker.grid_share == pytest.approx(0.5, abs=0.01)

    # Discharging keeps the shares, whatever the grid does
    _publish(hass, grid_w=-1000, battery_w=-2000, soc=15)
    await _pass(hass, freezer, 15)
    assert tracker.grid_share == pytest.approx(0.5, abs=0.01)


async def test_import_counts_per_quarter_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """Import and charge in one quarter-hour belong together, as with the meter."""
    tracker = await start()
    _publish(hass, grid_w=2000, battery_w=0, soc=10)
    await _pass(hass, freezer, 7)
    _publish(hass, grid_w=0, battery_w=2, soc=12, unit="kW")
    await _pass(hass, freezer, 7)
    assert tracker.grid_share == pytest.approx(1.0, abs=0.01)


@pytest.mark.parametrize("grid", ["unavailable", -500])
async def test_unknown_or_solar_charge_is_not_grid_energy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start, grid: float | str
) -> None:
    """Without import there is no grid energy."""
    tracker = await start()
    _publish(hass, grid_w=grid, battery_w=4000, soc=19)
    await _pass(hass, freezer, 16)
    assert tracker.grid_share == 0.0


async def test_unmeasured_charge_dilutes_the_share(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """Energy that appears while the power sensor is away has no known origin."""
    tracker = await start()
    _publish(hass, grid_w=4000, battery_w=4000, soc=19.5)
    await _pass(hass, freezer, 16)
    assert tracker.grid_share == pytest.approx(1.0)
    _publish(hass, grid_w=4000, battery_w="unavailable", soc=29)
    await _pass(hass, freezer, 16)
    assert tracker.grid_share == pytest.approx(0.53, abs=0.03)


async def test_energy_from_before_the_start_does_not_count(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """Grid energy stored in 2026 earns nothing."""
    tracker = await start(NEW_YEAR - timedelta(minutes=30))
    _publish(hass, grid_w=4000, battery_w=4000, soc=19.5)
    await _pass(hass, freezer, 20)
    assert tracker.grid_share == 0.0
    await _pass(hass, freezer, 25)
    assert tracker.grid_share > 0.3


async def test_restart_keeps_a_recent_share_only(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    start,
) -> None:
    """The ledger survives a restart, but not a long absence."""
    tracker = await start()
    _publish(hass, grid_w=4000, battery_w=4000, soc=19.5)
    await _pass(hass, freezer, 16)
    await tracker.async_stop()
    assert hass_storage[STORE]["data"]["grid_share"] == pytest.approx(1.0)

    await tracker.async_start()
    assert tracker.grid_share == pytest.approx(1.0)
    await tracker.async_stop()

    freezer.tick(timedelta(hours=2))
    await tracker.async_start()
    assert tracker.grid_share == 0.0


async def test_blind_battery_keeps_the_calculated_content(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """Without a SoC the ledger goes on with the measured power."""
    tracker = await start()
    _publish(hass, grid_w=4000, battery_w=4000, soc=19.5)
    hass.states.async_set(SOC, "unavailable")
    await _pass(hass, freezer, 31)
    assert tracker._content.kwh == pytest.approx(2 * ETA, abs=0.1)
    assert tracker.grid_share == pytest.approx(1.0)


async def test_efficiency_follows_the_measured_power(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """A battery filled from the grid stays all grid energy.

    With the average of the curve the ledger would expect less than the SoC
    shows, and count the difference as energy of unknown origin.
    """
    battery = {
        CONF_CAPACITY_KWH: 5.0,
        CONF_BATTERY_SOC_SENSOR: SOC,
        CONF_BATTERY_POWER_SENSOR: POWER,
        CONF_CHARGE_EFFICIENCY_CURVE: "0:0.3, 4:0.96",
        CONF_DISCHARGE_EFFICIENCY_CURVE: "0:0.3, 4:0.96",
    }
    tracker = await start(battery_subentries=[("bat1", battery)])
    soc = 10.0
    for _ in range(4):
        soc += 100 * 0.25 * 0.96 * 4 / 5
        _publish(hass, grid_w=4000, battery_w=4000, soc=min(soc, 90))
        await _pass(hass, freezer, 14.5)
        await _pass(hass, freezer, 0.5)
    assert tracker.grid_share == pytest.approx(1.0, abs=0.01)


# --- on and off ----------------------------------------------------------------


async def test_off_by_default(hass: HomeAssistant) -> None:
    """Without a credit nothing runs and no plan gets one."""
    tracker = make_optimization_coordinator(hass).grid_share_tracker
    await tracker.async_start()
    assert not tracker.enabled
    assert tracker.credit_forecast([NEW_YEAR], NEW_YEAR + timedelta(hours=1)) is None


@pytest.mark.parametrize(
    "missing",
    [
        {CONF_POWER_CONSUMPTION_SENSORS: []},
        # An export meter never shows that the battery charges from the grid
        {
            CONF_POWER_CONSUMPTION_SENSORS: [],
            CONF_POWER_PRODUCTION_SENSORS: ["sensor.export"],
        },
        {"battery_subentries": [("bat1", {CONF_BATTERY_SOC_SENSOR: SOC})]},
    ],
)
async def test_credit_is_off_when_the_origin_cannot_be_measured(
    hass: HomeAssistant, missing: dict[str, Any]
) -> None:
    """A plan may not charge for a credit that the ledger can never confirm."""
    issues = ir.async_get(hass)
    tracker = _coordinator(hass, **missing).grid_share_tracker
    await tracker.async_start()
    assert not tracker.enabled
    issue_id = f"{ISSUE_NOT_MEASURABLE}_test-entry"
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    # Another entry without a credit leaves the message of this one alone
    other = make_optimization_coordinator(hass, entry_id="other").grid_share_tracker
    await other.async_start()
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    await tracker.async_stop()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_credit_waits_for_the_start_date(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start
) -> None:
    """A supplier that starts later gives no credit before that."""
    tracker = await start(**{CONF_STORAGE_TAX_START: "2027-03-01"})
    hour = timedelta(hours=1)
    assert tracker.credit_forecast([NEW_YEAR], NEW_YEAR + hour) is None
    march = datetime(2027, 3, 1, tzinfo=timezone.utc)
    assert tracker.credit_forecast([march - hour], march) == [0.0, 0.1065]


# --- in a run --------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [False, True])
async def test_run_plans_with_the_credit_only_when_enabled(
    hass: HomeAssistant, optimization_run, monkeypatch, enabled: bool
) -> None:
    """The credit reaches the plan next to the feed-in price, never in it."""
    await hass.config.async_set_time_zone("UTC")
    h = optimization_run(_coordinator(hass))
    h.now = NEW_YEAR
    seen: list[Any] = []

    def _with_credit(inputs, credit, share):
        seen.append((inputs, credit, share))
        result = h._result()
        result.export_credit_forecast = credit
        return result

    monkeypatch.setattr(
        coordinator_optimization, "optimize_with_storage_credit", _with_credit
    )
    tracker = h.coord.grid_share_tracker
    if enabled:
        monkeypatch.setattr(tracker, "_unsub", lambda: None)
        tracker._content = BatteryContent(4.0, 0.5)

    data = await h.run()

    if not enabled:
        assert not seen
        assert data["current_export_credit"] == 0.0
        assert data["grid_energy_share"] is None
        return
    inputs, credit, share = seen[0]
    assert credit == [0.1065] * 3
    assert share == pytest.approx(0.5)
    assert inputs.feed_in_forecast == [0.07, 0.07]
    assert data["feed_in_price_forecast"] == [0.07, 0.07]
    assert data["current_feed_in_price"] == 0.07
    assert data["current_export_credit"] == 0.1065
    assert data["grid_energy_share"] == pytest.approx(0.5)
