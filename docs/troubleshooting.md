# Troubleshooting

For questions about how things are supposed to work, see the [FAQ](faq.md).

!!! tip "Start with the analyzer"
    Load your diagnostics file (**Settings → Devices & Services → Battery Controller →
    three-dot menu → Download diagnostics**) in the [analyzer](analyzer/index.html). It runs
    the optimizer on your data and names the cause of most problems on this page.

## Enabling debug logging

```yaml
logger:
  logs:
    custom_components.battery_controller: debug
```

---

## No charge/discharge schedule is generated

- Is the **Optimization Enabled** switch on?
- What is the **Optimization Status** sensor? `failed` means there is an error in **Settings →
  System → Logs**.
- Does the [price sensor](installation.md#verifying-your-price-sensor) have a forecast?
  A price sensor may load up to 5 minutes after a restart before a repair message appears;
  the message goes away by itself once there is a price.

## The battery is not charging or discharging as expected

- Is **Control Mode** set to `manual`?
- Does your automation read **Battery Setpoint**, and not **Optimal Power**? Does that entity ID
  exist? It [depends on your language](inverter-control.md#which-sensor-to-read), and a wrong ID
  gives no error.
- Is the sign right? In `manual` mode, a **Manual Power Setpoint** of −500 W must *charge*.
- In `follow_schedule` mode an earlier setpoint may be held until the end of its price period.

## The setpoint stays at 0 W

The `stand_down_reason` attribute of **Optimization Status** (disabled by default) names the
missing input. See
[when the battery is stood down](inverter-control.md#when-the-battery-is-stood-down).

If the attribute is empty, check that the **grid power sensors (W)** are configured. Zero-grid
control publishes 0 W without them.

## The zero-grid setpoint stops moving while the grid is far from zero

- **The correction is within the deadband.** The loop corrects half the error per tick and
  skips changes smaller than **Zero Grid Deadband** (50 W). A steady error below about twice
  the deadband is left alone. Lower the deadband to change that.
- **A Zero Grid Offset is set.** The loop then regulates to that grid power instead of 0 W.
- **Your automation or inverter ignores small setpoints.** The grid then does not change, a
  sensor that only reports changes goes quiet, and its reading counts as stale. The log shows
  `Grid power sensor stale; allowing one correction away from zero`. Raising the
  **Zero-grid update interval** also raises the limit for stale readings (twice the interval,
  at least 60 s).

## The optimizer always schedules idle / never does arbitrage

- Do the price differences cover losses, wear and margin together? Try a **Minimum Price
  Spread** of 0.00–0.02; see [runtime tuning](configuration.md#runtime-tuning-number-entities).
- **Upgraded from 2.10.x?** Since 2.11.0 the margin counts for every cycle, and the default
  **Degradation Cost per Cycle** went from 0.04 to 0.42 EUR. Set both to match your battery.
- Is the feed-in price right? Set a feed-in sensor or a fixed price.
- Does the [efficiency curve](efficiency-curves.md) fit your battery?

## Entities are unavailable

A coordinator failed to update. Check the logs, for instance for errors from open-meteo.com.
The switches, **Control Mode** and **Optimization Status** always stay available, so you can
pause the optimizer or take over.

## The consumption forecast is far too low

Usually nothing has been learned yet, and you are looking at the built-in pattern of 0.4–0.6 kW.
Turn on debug logging, reload the integration, and look for:

```text
Updated consumption pattern from 1 energy sensors, 0 hourly buckets, 0 seasonal buckets
```

| Log | Cause |
|-----|-------|
| `No statistics found for energy sensors` | The sensor has no long-term statistics |
| 0 hourly buckets, statistics exist | Wrong type, usually a `state_class` of `measurement`. See [verifying your consumption sensors](installation.md#verifying-your-consumption-sensors) |
| A few hundred buckets, still too low | A term of the [household load](configuration.md#household-load) is missing. Each one logs a warning |

Waiting does not help. After you correct the sensor, the last 14 days are read again
within 24 hours, or right away when you reload the integration.

If the forecast is only too low on cold days, set an
[outdoor temperature sensor](configuration.md#heat-pump-or-electric-heating).

If the forecast is too **high**, check the battery counters: without them, charging from the
grid counts as consumption.

## The PV forecast is always zero

- Check peak power, orientation and tilt, and whether open-meteo.com is reachable.
- With Solcast or similar, look in the debug log for
  `PV forecast from [...]: 137 of 141 steps from sensor data`. A low number means the sensors
  do not cover the horizon: select both *Today* and *Tomorrow*.

## The mode oscillates between idle, charging and zero_grid

First check the sign of the [battery power sensor](inverter-control.md#sign-conventions). It must be
positive while the battery charges. With the wrong sign a solar charge drops to 0 W and starts again
on every tick. Turn on **Invert battery power sign** for that battery.

If the sign is right, raise the **Zero Grid Deadband**, and check whether the grid power sensor is
noisy.

## Optimization takes a long time

Up to a few seconds is normal, and longer on slow hardware. Quarter-hourly prices need four
times as many steps as hourly ones. Battery size matters little, since the number of SoC
states is capped.

---

## Reporting a problem

[Open an issue](https://github.com/bvweerd/battery_controller/issues) with the diagnostics file,
the versions of the integration and Home Assistant, relevant debug log lines, and what you
expected. The diagnostics file contains your configuration, schedule and forecasts; have a look
at it before you post it publicly.
