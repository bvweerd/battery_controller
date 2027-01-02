"""The sign of the battery power sensors the user configures.

Positive is charging inside the integration, but many inverters report the
opposite. Every hybrid decision calculates the surplus as ``battery - grid``, so
a wrong sign makes the surplus look gone as soon as the battery charges on it:
the charge stops, the surplus is back, and the setpoint oscillates.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_BATTERY_POWER_SENSOR,
    CONF_INVERT_BATTERY_POWER,
    DOMAIN,
    POWER_SIGN_MAX_GAP_S,
    POWER_SIGN_MIN_DURATION_S,
    POWER_SIGN_MIN_POWER_KW,
    POWER_SIGN_MIN_SAMPLES,
)

ISSUE_POWER_SIGN = "battery_power_sign"


def battery_power_sign(subentry_data: Mapping[str, Any]) -> int:
    """Return the factor that makes the configured sensor positive for charging."""
    return -1 if subentry_data.get(CONF_INVERT_BATTERY_POWER) else 1


@dataclass
class _Evidence:
    charging: bool  # direction of the last setpoint that was not about zero
    counted_at: datetime  # only a reading reported after this moment counts
    since: datetime | None = None  # first contradiction
    last: datetime | None = None  # latest contradiction
    samples: int = 0


class PowerSignMonitor:
    """Reports a battery that keeps moving against its setpoint.

    The sign is never corrected automatically: a wrong guess would disturb the
    control of a real battery. An inverter takes a while to reverse and a sensor
    may report slowly, so every reading counts once, only when it is newer than
    the last reversal, and the contradiction has to last. One reading that agrees
    clears it.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Start without evidence for any battery."""
        self._hass = hass
        self._entry_id = entry_id
        self._evidence: dict[str, _Evidence] = {}
        self._reported: set[str] = set()

    @callback
    def check(
        self,
        subentry_id: str,
        subentry_data: Mapping[str, Any],
        setpoint_kw: float,
        power_kw: float,
        reported_at: datetime,
        now: datetime,
    ) -> None:
        """Compare the measured power with the setpoint (positive = charge)."""
        if abs(setpoint_kw) < POWER_SIGN_MIN_POWER_KW:
            return  # says nothing about the direction
        charging = setpoint_kw > 0
        evidence = self._evidence.get(subentry_id)
        if evidence is None:
            evidence = self._evidence[subentry_id] = _Evidence(charging, now)
            return
        if evidence.charging != charging:
            # Readings from before the reversal are still about the old direction.
            evidence.charging = charging
            evidence.counted_at = now
            return
        if (
            reported_at <= evidence.counted_at
            or abs(power_kw) < POWER_SIGN_MIN_POWER_KW
        ):
            return
        evidence.counted_at = reported_at
        if charging == (power_kw > 0):
            evidence.since = evidence.last = None
            evidence.samples = 0
            if subentry_id in self._reported:
                self._reported.discard(subentry_id)
                ir.async_delete_issue(self._hass, DOMAIN, self._issue_id(subentry_id))
            return
        if (
            evidence.since is None
            or evidence.last is None
            or now - evidence.last > timedelta(seconds=POWER_SIGN_MAX_GAP_S)
        ):
            evidence.since = now
            evidence.samples = 0
        evidence.last = now
        evidence.samples += 1
        if (
            subentry_id in self._reported
            or evidence.samples < POWER_SIGN_MIN_SAMPLES
            or now - evidence.since < timedelta(seconds=POWER_SIGN_MIN_DURATION_S)
        ):
            return
        self._reported.add(subentry_id)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._issue_id(subentry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_POWER_SIGN,
            translation_placeholders={
                "sensor": str(subentry_data.get(CONF_BATTERY_POWER_SENSOR))
            },
        )

    @callback
    def clear(self) -> None:
        """Withdraw the reports; a reload starts with a clean slate."""
        for subentry_id in self._reported:
            ir.async_delete_issue(self._hass, DOMAIN, self._issue_id(subentry_id))
        self._reported.clear()
        self._evidence.clear()

    def _issue_id(self, subentry_id: str) -> str:
        return f"{ISSUE_POWER_SIGN}_{self._entry_id}_{subentry_id}"
