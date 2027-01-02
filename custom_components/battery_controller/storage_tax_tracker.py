"""Follows which share of the battery content came from the grid.

The plan needs that share for the storage tax credit (see storage_tax.py). The
ledger is settled per quarter-hour from the power readings of the grid meter and
the batteries, and corrected with the measured SoC.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_power_sign import battery_power_sign
from .const import (
    CONF_BATTERY_POWER_SENSOR,
    CONF_STORAGE_TAX_CREDIT,
    CONF_STORAGE_TAX_START,
    DEFAULT_STORAGE_TAX_CREDIT,
    DOMAIN,
    STORAGE_TAX_MAX_GAP_S,
    STORAGE_TAX_SAMPLE_INTERVAL_S,
    STORAGE_TAX_STORED_MAX_AGE_S,
)
from .helpers import get_sensor_value, usable_state
from .storage_tax import BatteryContent, credit_per_step, parse_start_date

if TYPE_CHECKING:
    from .optimization_fleet import FleetReadings

_LOGGER = logging.getLogger(__name__)

ISSUE_NOT_MEASURABLE = "storage_tax_not_measurable"
_QUARTER_SECONDS = 900


class GridShareTracker:
    """The grid share of the battery content, and the credit it can earn."""

    def __init__(self, coordinator: FleetReadings) -> None:
        """Read the settings; nothing runs until async_start()."""
        self._coordinator = coordinator
        config = coordinator.config
        self.credit_per_kwh = max(
            0.0, float(config.get(CONF_STORAGE_TAX_CREDIT, DEFAULT_STORAGE_TAX_CREDIT))
        )
        entry_id = config.get("entry_id", "unknown")
        self.start_date = parse_start_date(config.get(CONF_STORAGE_TAX_START))
        self._store: Store[dict[str, Any]] = Store(
            coordinator.hass,
            1,
            f"{DOMAIN}_{entry_id}_storage_tax",
        )
        self._issue_id = f"{ISSUE_NOT_MEASURABLE}_{entry_id}"
        self._content = BatteryContent()
        # kWh in the current quarter-hour: at the meter and the inverter...
        self._import = self._charge = 0.0
        # ...and in the battery
        self._stored = self._drawn = 0.0
        self._sampled_at: datetime | None = None
        self._unsub: Callable[[], None] | None = None

    @property
    def enabled(self) -> bool:
        """Whether plans may count on the credit.

        Without readings the grid share would stay 0 while the plan charges for
        a credit that never comes, so the credit is off then.
        """
        return self._unsub is not None

    async def async_start(self) -> None:
        """Restore the ledger and start following the meters."""
        hass = self._coordinator.hass
        wanted = self.credit_per_kwh > 0
        if wanted and not self._measurable:
            ir.async_create_issue(
                hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NOT_MEASURABLE,
            )
            return
        ir.async_delete_issue(hass, DOMAIN, self._issue_id)
        if not wanted:
            return
        self._content = self._restore(await self._store.async_load())
        self._unsub = async_track_time_interval(
            hass,
            self._handle_sample,
            timedelta(seconds=STORAGE_TAX_SAMPLE_INTERVAL_S),
        )

    async def async_stop(self) -> None:
        """Stop following the meters and write the ledger."""
        ir.async_delete_issue(self._coordinator.hass, DOMAIN, self._issue_id)
        if self._unsub is None:
            return
        self._unsub()
        self._unsub = None
        self._content = self._settled(dt_util.utcnow())
        self._import = self._charge = self._stored = self._drawn = 0.0
        self._sampled_at = None
        await self._store.async_save(self._data_to_save())

    def credit_forecast(
        self, step_starts: list[datetime], horizon_end: datetime
    ) -> list[float] | None:
        """Credit per step for the plan, or None when none of them earns any."""
        if not self.enabled:
            return None
        credit = credit_per_step(
            self.credit_per_kwh, self.start_date, step_starts, horizon_end
        )
        return credit if any(credit) else None

    @property
    def grid_share(self) -> float:
        """Share of the energy above min SoC that came from the grid."""
        return self._settled(dt_util.utcnow()).grid_share

    # --- readings ----------------------------------------------------------

    @property
    def _measurable(self) -> bool:
        coordinator = self._coordinator
        # An export meter alone never shows an import.
        return bool(coordinator._power_consumption_sensors) and all(
            data.get(CONF_BATTERY_POWER_SENSOR)
            for _, data in coordinator._battery_subentries
        )

    def _battery_w(self) -> float | None:
        """Total battery power in W (positive = charge), or None if incomplete."""
        hass = self._coordinator.hass
        total_w = 0.0
        for _, data in self._coordinator._battery_subentries:
            sensor_id = data.get(CONF_BATTERY_POWER_SENSOR)
            value = get_sensor_value(hass, sensor_id, float("nan"))
            state = usable_state(hass, sensor_id)
            if state is None or value != value:
                return None
            unit = state.attributes.get("unit_of_measurement", UnitOfPower.WATT)
            # Like the battery state: any other unit is read as kW.
            value_w = value if unit == UnitOfPower.WATT else value * 1000
            total_w += value_w * battery_power_sign(data)
        return total_w

    def _measured_kwh(self) -> float | None:
        """Energy above min SoC, or None when not every battery reports."""
        coordinator = self._coordinator
        # Reading the state also notes which batteries still report a SoC.
        state = coordinator.get_current_battery_state()
        if coordinator._blind_batteries:
            return None
        return max(0.0, state.soc_kwh - coordinator.battery_config.min_soc_kwh)

    @callback
    def _handle_sample(self, _now: datetime) -> None:
        """Add the energy since the last sample; settle a finished quarter-hour."""
        coordinator = self._coordinator
        now = dt_util.utcnow()
        previous, self._sampled_at = self._sampled_at, now
        if previous is None:
            return
        elapsed_s = (now - previous).total_seconds()
        battery_w = self._battery_w()
        if 0 < elapsed_s <= STORAGE_TAX_MAX_GAP_S and battery_w is not None:
            kwh_per_w = elapsed_s / 3_600_000
            battery_kw = battery_w / 1000
            if battery_w > 0:
                charged = battery_w * kwh_per_w
                self._charge += charged
                self._stored += charged * coordinator._charge_efficiency_at(battery_kw)
            elif battery_w < 0:
                self._drawn += (
                    -battery_w
                    * kwh_per_w
                    / coordinator._discharge_efficiency_at(battery_kw)
                )
            # Without a grid reading the charge counts as solar energy.
            grid_w = coordinator._get_realtime_grid_w() or 0.0
            self._import += max(grid_w, 0.0) * kwh_per_w
        if _quarter(now) == _quarter(previous):
            return
        self._content = self._settled(previous)
        self._import = self._charge = self._stored = self._drawn = 0.0
        self._store.async_delay_save(self._data_to_save, 1)

    # --- the ledger --------------------------------------------------------

    def _settled(self, moment: datetime) -> BatteryContent:
        """Return the ledger including the quarter-hour that ``moment`` is in."""
        if dt_util.as_local(moment).date() < self.start_date:
            # Energy stored before the rule applies never earns the credit.
            return BatteryContent(self._measured_kwh() or 0.0)
        config = self._coordinator.battery_config
        from_grid = min(1.0, self._import / self._charge) if self._charge > 0 else 0.0
        content = self._content.stored(self._stored, self._stored * from_grid).drawn(
            self._drawn
        )
        measured = self._measured_kwh()
        if measured is None:
            return content
        # 3 % of the capacity: SoC sensors often report whole percents.
        return content.measured(measured, 0.03 * config.capacity_kwh)

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "kwh": self._content.kwh,
            "grid_share": self._content.grid_share,
            "saved_at": dt_util.utcnow().isoformat(),
        }

    @staticmethod
    def _restore(stored: dict[str, Any] | None) -> BatteryContent:
        """Return the stored ledger, or an unknown content when it is too old."""
        if not stored:
            return BatteryContent()
        saved_at = dt_util.parse_datetime(str(stored.get("saved_at")))
        if saved_at is None or dt_util.utcnow() - saved_at > timedelta(
            seconds=STORAGE_TAX_STORED_MAX_AGE_S
        ):
            _LOGGER.info("Stored grid share is too old; starting again from zero")
            return BatteryContent()
        return BatteryContent(
            float(stored.get("kwh", 0.0)), float(stored.get("grid_share", 0.0))
        )


def _quarter(moment: datetime) -> int:
    return int(moment.timestamp() // _QUARTER_SECONDS)
