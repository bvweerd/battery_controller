"""Corrects the net load of the coming hours with what was just measured.

The forecast of consumption minus PV is right on average but not per hour: a heat
pump that runs or stands still is easily a kilowatt. What it was off by in the last
quarter of an hour says a lot about the next one, and little about three hours on.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import datetime, timedelta
from statistics import fmean
from typing import Any

from .const import (
    NOWCAST_HALF_LIFE_H,
    NOWCAST_HORIZON_H,
    NOWCAST_MIN_SAMPLES,
    NOWCAST_WINDOW_MIN,
)


def forecast_net_load_kw(
    forecast_data: Mapping[str, Any] | None, now: datetime
) -> float | None:
    """Return the forecast consumption minus AC PV of this moment, if known."""
    data = forecast_data or {}
    start = data.get("forecast_start_utc")
    consumption = data.get("consumption_forecast_kw") or []
    pv = data.get("pv_forecast_kw") or []
    if start is None or now < start:
        return None
    minutes = int(data.get("forecast_interval_minutes", 60))
    step = (now - start) // timedelta(minutes=minutes)
    if step >= min(len(consumption), len(pv)):
        return None
    return float(consumption[step]) - float(pv[step])


class NetLoadNowcast:
    """How far the net load forecast was off in the last quarter of an hour."""

    def __init__(self) -> None:
        """Start without measurements."""
        self._errors: deque[tuple[datetime, float]] = deque()

    def add(self, now: datetime, measured_kw: float, forecast_kw: float) -> None:
        """Record a measurement next to the forecast for that moment."""
        self._errors.append((now, measured_kw - forecast_kw))
        self._drop_old(now)

    def clear(self) -> None:
        """Forget everything, when measurement and forecast cannot be compared."""
        self._errors.clear()

    def error_kw(self, now: datetime) -> float | None:
        """Mean error (positive = more net load than forecast), None if unknown."""
        self._drop_old(now)
        if len(self._errors) < NOWCAST_MIN_SAMPLES:
            return None
        return fmean(error for _, error in self._errors)

    def corrections_kw(
        self, now: datetime, step_starts: list[datetime]
    ) -> list[float] | None:
        """What to add to the net load of each step, None without measurements."""
        if (error := self.error_kw(now)) is None:
            return None
        hours = [max(0.0, (s - now).total_seconds() / 3600) for s in step_starts]
        return [
            error * 0.5 ** (h / NOWCAST_HALF_LIFE_H) if h < NOWCAST_HORIZON_H else 0.0
            for h in hours
        ]

    def _drop_old(self, now: datetime) -> None:
        oldest = now - timedelta(minutes=NOWCAST_WINDOW_MIN)
        while self._errors and self._errors[0][0] <= oldest:
            self._errors.popleft()
