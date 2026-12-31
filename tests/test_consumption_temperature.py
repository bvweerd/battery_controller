"""Tests for the temperature-dependent consumption forecast."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battery_controller.forecast_models import (
    ConsumptionForecastModel,
    _TemperatureFit,
)

NOW = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=14)


def _hours(start: datetime, end: datetime) -> list[datetime]:
    count = int((end - start).total_seconds() // 3600)
    return [start + timedelta(hours=h) for h in range(count)]


def _day_temperature(moment: datetime) -> float:
    """Alternate cold and mild spells of three days."""
    return 0.0 if (moment - START).days // 3 % 2 else 10.0


def _load(moment: datetime) -> float:
    return 0.4 + 0.1 * (16.0 - _day_temperature(moment))


async def _learn(model: ConsumptionForecastModel, stats: dict) -> list:
    """Run the learner against fake statistics; return the recorder calls."""

    def _fake(_func, _hass, start, end, ids, *_args):
        return {
            sid: [
                {**row, "start": row["start"].timestamp()}
                for row in stats.get(sid, [])
                if start <= row["start"] < end
            ]
            for sid in ids
            if sid in stats
        }

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=_fake)
    with (
        patch(
            "homeassistant.components.recorder.util.get_instance",
            return_value=instance,
        ),
        patch.object(dt_util, "utcnow", return_value=NOW),
    ):
        await model.async_update_pattern()
    return instance.async_add_executor_job.await_args_list


def _model(**kwargs) -> ConsumptionForecastModel:
    return ConsumptionForecastModel(
        hass=MagicMock(), gross_load_sensors=["sensor.load"], **kwargs
    )


def _stats(temperature_from: datetime = START - timedelta(days=1)) -> dict:
    return {
        "sensor.load": [{"start": h, "change": _load(h)} for h in _hours(START, NOW)],
        "sensor.outside": [
            {"start": h, "mean": _day_temperature(h)}
            for h in _hours(temperature_from, NOW)
        ],
    }


async def test_colder_weather_raises_the_forecast():
    model = _model(outdoor_temperature_sensor="sensor.outside")
    calls = await _learn(model, _stats())
    assert len(model._temperature_fits) == 24
    # The recorder converts, so a Fahrenheit sensor works too.
    assert calls[-1].args[6] == {"temperature": "°C"}

    start = dt_util.as_local(NOW)
    cold = model.forecast(48, start, temperature_forecast=[0.0] * 48)
    mild = model.forecast(48, start, temperature_forecast=[12.0] * 48)
    assert cold[40] == pytest.approx(2.0, abs=0.25)
    assert mild[40] == pytest.approx(0.8, abs=0.25)


async def test_without_sensor_the_temperature_is_ignored():
    model = _model()
    await _learn(model, _stats())
    start = dt_util.as_local(NOW)
    assert model.forecast(24, start, temperature_forecast=[-10.0] * 24) == (
        model.forecast(24, start)
    )
    assert not model._outdoor_temperatures


async def test_falls_back_to_the_pattern_without_temperature_history(caplog):
    model = _model(outdoor_temperature_sensor="sensor.missing")
    await _learn(model, _stats())
    plain = _model()
    await _learn(plain, _stats())
    assert "Not enough shared history" in caplog.text
    start = dt_util.as_local(NOW)
    assert model.forecast(24, start) == plain.forecast(24, start)


async def test_hours_beyond_the_temperature_forecast_use_the_pattern():
    model = _model(outdoor_temperature_sensor="sensor.outside")
    await _learn(model, _stats())
    plain = _model()
    await _learn(plain, _stats())
    start = dt_util.as_local(NOW)
    result = model.forecast(48, start, temperature_forecast=[0.0] * 12)
    assert result[30:] == plain.forecast(48, start)[30:]


async def test_passed_forecast_hours_bridge_the_daily_sensor_read():
    """A day after learning, the past day is known from earlier forecasts."""
    model = _model(outdoor_temperature_sensor="sensor.outside")
    await _learn(model, _stats())
    start = dt_util.as_local(NOW)
    for hour in range(24):
        model.forecast(1, start + timedelta(hours=hour), temperature_forecast=[0.0])
    later = start + timedelta(hours=23)
    assert model._heating_degrees(later) == pytest.approx(16.0)
    with patch.object(dt_util, "now", return_value=later):
        assert model.get_current_consumption() == model.forecast(1, later)[0]


def test_fit_never_lowers_the_load_when_it_gets_colder():
    fit = _TemperatureFit.from_samples([(0.0, 2.0), (10.0, 0.5)] * 5)
    assert fit.slope == 0.0
    assert fit.load(20.0) == pytest.approx(1.25)


def test_fit_limits_extrapolation():
    fit = _TemperatureFit.from_samples([(4.0, 0.5), (12.0, 1.5)] * 7)
    assert fit.load(15.0) == fit.load(40.0)


async def _pattern_with_counters(changes: dict[str, list[float]], **kwargs):
    """Learn from one hour a day, at the same hour on consecutive weeks."""
    first = NOW - timedelta(days=14)
    stats = {
        sid: [
            {"start": first + timedelta(days=7 * i), "change": value}
            for i, value in enumerate(values)
        ]
        for sid, values in changes.items()
    }
    model = ConsumptionForecastModel(
        hass=MagicMock(),
        grid_import_sensors=["sensor.import"],
        grid_export_sensors=["sensor.export"],
        **kwargs,
    )
    await _learn(model, stats)
    local = dt_util.as_local(first)
    return model._hourly_pattern.get((local.hour, local.weekday()))


async def test_pv_counter_jump_uses_its_usual_production(caplog):
    pattern = await _pattern_with_counters(
        {
            "sensor.import": [0.5, 0.5],
            "sensor.export": [0.0, 0.0],
            "sensor.pv": [0.4, 7440.0],
        },
        pv_production_sensors=["sensor.pv"],
    )
    assert pattern == pytest.approx(0.9)
    assert "sensor.pv jumped" in caplog.text


async def test_pv_counter_with_only_jumps_drops_the_hour():
    pattern = await _pattern_with_counters(
        {"sensor.import": [0.5], "sensor.export": [0.0], "sensor.pv": [7440.0]},
        pv_production_sensors=["sensor.pv"],
    )
    assert pattern is None


@pytest.mark.parametrize("counter", ["sensor.export", "sensor.charged"])
async def test_jump_in_a_subtracted_counter_is_not_learned_as_zero(counter):
    changes = {
        "sensor.import": [0.8, 0.8],
        "sensor.export": [0.0, 0.0],
        "sensor.charged": [0.0, 0.0],
    }
    changes[counter] = [0.0, 5000.0]
    pattern = await _pattern_with_counters(
        changes, battery_charge_sensors=["sensor.charged"]
    )
    assert pattern == pytest.approx(0.8)


async def test_large_export_is_not_a_jump():
    """65 kWh export in an hour is ordinary for a large PV array."""
    pattern = await _pattern_with_counters(
        {"sensor.import": [0.0], "sensor.export": [65.0], "sensor.pv": [67.0]},
        pv_production_sensors=["sensor.pv"],
    )
    assert pattern == pytest.approx(2.0)


async def test_small_export_jump_is_not_learned_as_zero():
    pattern = await _pattern_with_counters(
        {"sensor.import": [0.8, 0.8], "sensor.export": [0.0, 125.0]}
    )
    assert pattern == pytest.approx(0.8)


async def test_fits_are_dropped_when_the_sensor_loses_its_history():
    model = _model(outdoor_temperature_sensor="sensor.outside")
    await _learn(model, _stats())
    assert model._temperature_fits
    model._outdoor_temperatures.clear()
    stats = _stats()
    del stats["sensor.outside"]
    await _learn(model, stats)
    assert not model._temperature_fits


async def test_temperature_failure_names_the_sensor_and_keeps_the_pattern(caplog):
    model = _model(outdoor_temperature_sensor="sensor.outside")
    with patch.object(
        model, "_async_learn_temperature", AsyncMock(side_effect=ValueError("boom"))
    ):
        await _learn(model, _stats())
    assert "outdoor temperature history of sensor.outside" in caplog.text
    assert "Failed to update consumption pattern" not in caplog.text
    assert model._hourly_pattern


async def test_a_sensor_that_reads_warmer_gives_the_same_forecast():
    """The weather forecast is moved to the scale of the sensor."""
    start = dt_util.as_local(NOW)
    past = _hours(NOW - timedelta(days=1), NOW)
    results = []
    for bias in (0.0, 3.0):
        stats = _stats()
        for row in stats["sensor.outside"]:
            row["mean"] += bias
        model = _model(outdoor_temperature_sensor="sensor.outside")
        await _learn(model, stats)
        model.update_temperature_offset({h: _day_temperature(h) for h in past})
        assert model._temperature_offset == pytest.approx(bias)
        results.append(model.forecast(48, start, temperature_forecast=[4.0] * 48))
        assert len(model.temperature_diagnostics["fits"]) == 24
    assert results[0] == pytest.approx(results[1], abs=0.01)


def test_offset_is_kept_when_too_few_hours_overlap():
    model = _model(outdoor_temperature_sensor="sensor.outside")
    model._temperature_offset = 1.5
    # Half a day, such as the night alone, says nothing about the daily mean.
    half_day = _hours(NOW - timedelta(hours=12), NOW)
    model._measured_temperatures = dict.fromkeys(half_day, 9.0)
    model.update_temperature_offset(dict.fromkeys(half_day, 2.0))
    assert model._temperature_offset == 1.5


async def test_warning_names_the_jumping_counter(caplog):
    await _pattern_with_counters(
        {"sensor.import": [0.8, 0.8], "sensor.export": [0.0, 7000.0]}
    )
    assert "or a jump in sensor.export" in caplog.text
