"""Weather data coordinator for the Battery Controller integration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class WeatherDataCoordinator(DataUpdateCoordinator):
    """Coordinator for weather and radiation data from open-meteo.com."""

    def __init__(self, hass: HomeAssistant):
        """Initialize the weather data coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Battery Controller Weather",
            update_interval=timedelta(minutes=30),
        )
        self.latitude = hass.config.latitude
        self.longitude = hass.config.longitude
        self.session = async_get_clientsession(hass)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch weather and radiation data from open-meteo.com."""
        _LOGGER.debug(
            "Fetching weather data for %.4f, %.4f", self.latitude, self.longitude
        )

        url = "https://api.open-meteo.com/v1/forecast?" + urlencode(
            {
                "latitude": self.latitude,
                "longitude": self.longitude,
                "hourly": "temperature_2m,shortwave_radiation,direct_normal_irradiance,diffuse_radiation,wind_speed_10m",
                "wind_speed_unit": "ms",
                "timezone": "UTC",
                # Three days, not two: the series starts at 00:00 UTC today,
                # so with two days the evening runs had barely 25 h left and
                # the last hours of the 36 h DP horizon got no PV at all.
                "forecast_days": "3",
                # The past day shows how far an own outdoor sensor is off.
                "past_days": "1",
            }
        )

        try:
            async with self.session.get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    raise UpdateFailed(
                        translation_domain=DOMAIN,
                        translation_key="api_error",
                        translation_placeholders={"status": str(resp.status)},
                    )
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="connection_error",
                translation_placeholders={"error": str(err)},
            ) from err

        # Extract hourly forecasts
        hourly = data.get("hourly", {})
        times = hourly.get("time", [])
        radiation = hourly.get("shortwave_radiation", [])
        dni = hourly.get("direct_normal_irradiance", [])
        diffuse = hourly.get("diffuse_radiation", [])
        wind_speed = hourly.get("wind_speed_10m", [])

        if not times or not radiation:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="no_forecast_data",
            )

        # Find current hour index
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start_idx = 0
        for i, ts in enumerate(times):
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=dt_util.UTC)
            except ValueError:
                continue
            if t >= now:
                start_idx = i
                break

        # Radiation is the mean of the preceding hour: what the sun does from 10:00
        # to 11:00 is stamped 11:00. Temperature and wind are instantaneous.
        sun_idx = start_idx + 1

        # Extract next 48 hours. Open-meteo occasionally returns null for
        # individual hours (typically at the forecast edge); treat those as
        # 0.0 instead of failing the whole update.
        def _to_float(value: Any) -> float:
            return float(value) if value is not None else 0.0

        try:
            radiation_forecast = [
                _to_float(v) for v in radiation[sun_idx : sun_idx + 48]
            ]
            n = len(radiation_forecast)
            dni_forecast = (
                [_to_float(v) for v in dni[sun_idx : sun_idx + 48]]
                if dni
                else [0.0] * n
            )
            diffuse_forecast = (
                [_to_float(v) for v in diffuse[sun_idx : sun_idx + 48]]
                if diffuse
                else [0.0] * n
            )
            wind_speed_forecast = (
                [_to_float(v) for v in wind_speed[start_idx : start_idx + 48]]
                if wind_speed
                else [0.0] * n
            )
            temperature = hourly.get("temperature_2m", [])
            # A missing temperature is not 0 °C: repeat the last known one. A
            # gap at the start takes the first known value.
            temperature_forecast: list[float] = []
            window = temperature[start_idx : start_idx + 48]
            last_known = next((float(v) for v in window if v is not None), None)
            if last_known is not None:
                for v in window:
                    last_known = float(v) if v is not None else last_known
                    temperature_forecast.append(last_known)
            # The 24 hours before forecast_start_utc, oldest first; None = unknown.
            temperature_past = [
                float(v) if v is not None else None
                for v in temperature[max(0, start_idx - 24) : start_idx]
            ]
        except (TypeError, ValueError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="no_forecast_data",
            ) from err

        result = {
            "radiation_forecast": [round(v, 1) for v in radiation_forecast],
            "dni_forecast": [round(v, 1) for v in dni_forecast],
            "diffuse_forecast": [round(v, 1) for v in diffuse_forecast],
            "wind_speed_forecast": [round(v, 1) for v in wind_speed_forecast],
            "temperature_forecast": [round(v, 1) for v in temperature_forecast],
            "temperature_past": temperature_past,
            "forecast_start_utc": now,
            "timestamp": dt_util.utcnow(),
        }

        _LOGGER.debug(
            "Weather data updated: %d hours of radiation/wind forecast",
            len(radiation_forecast),
        )

        return result
