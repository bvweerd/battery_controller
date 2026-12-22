# Troubleshooting

Symptom-driven. For "how is this supposed to work" questions, see the [FAQ](faq.md).

!!! tip "Start with the analyzer"
    Download diagnostics via **Settings → Devices & Services → Battery Controller →
    three-dot menu → Download diagnostics**, then upload the file to the
    [analyzer](analyzer/index.html). It re-runs the optimizer on your own data and names
    the likely cause of most of the problems on this page — including an empty
    consumption pattern, an all-DC PV setup, and trades blocked by an SoC limit.

## Enabling debug logging

Several checks below need the debug log. Add this to `configuration.yaml` and reload:

```yaml
logger:
  logs:
    custom_components.battery_controller: debug
```

---

## No charge/discharge schedule is generated

- Check **Settings → System → Logs** for errors from `battery_controller`.
- Verify the **Optimization Status** sensor is `ok` — not `failed` or `initializing`.
- Confirm your price sensor has forecast attributes: **Developer Tools → States** → find
  your sensor → check the attributes for `raw_today`, `raw_tomorrow`, or `forecast`. See
  [verifying your price sensor](installation.md#verifying-your-price-sensor).
- Check that the **Optimization Enabled** switch is on.

## The battery is not charging or discharging as expected

- Check the **Control Mode** select entity — it must not be `manual` unless you intend
  that.
- Verify your automation reads `sensor.battery_controller_battery_setpoint`, **not**
  `optimal_power`.
- In `follow_schedule` mode, the commitment filter may be holding an earlier setpoint
  within the same price period. Check the **Schedule** sensor attributes for the
  committed action.
- Confirm the sign convention in your automation. Put the integration in `manual` mode,
  set **Manual Power Setpoint** to −500 W, and verify the battery *charges*. See
  [sign conventions](inverter-control.md#sign-conventions).

## The zero-grid setpoint stops moving while the grid is far from zero

Two things can park it there, and the diagnostics tell them apart — the analyzer's
**Current Values** panel shows the measured grid power next to the setpoint the loop
produced from it.

- **The correction is smaller than the deadband.** `apply_deadband` compares the
  *change* in setpoint against **Zero Grid Deadband** (default 50 W), and the loop moves
  half the grid error per tick, so a steady error below roughly twice the deadband is
  left alone on purpose. Lower the deadband if you want it chased.
- **Something downstream is ignoring small setpoints.** If your automation or inverter
  has a minimum power, a setpoint below it does nothing, so the grid does not move
  either. The loop still corrects — it needs the next tick to raise the setpoint past
  that minimum — but while everything is steady an on-change-only power sensor
  (template, MQTT) stops reporting, and the controller then treats its own reading as
  stale. It takes one bounded correction to break out of that; if a sensor still does
  not report, the setpoint holds until one does. Turn on debug logging to see it:
  `Grid power sensor stale; allowing one correction away from zero`.

If your power sensors are on-change-only, raising **Zero Grid Response Time** also
raises the staleness limit that goes with it (twice the response time, and never below
60 s).

## The optimizer always schedules idle / never does arbitrage

- Ensure the price spread between cheap and expensive hours covers the round-trip losses,
  the **Degradation Cost per Cycle** (default 0.42 EUR/cycle) *and* the **Minimum Price Spread**
  (default 0.05 EUR/kWh) together. Minimum Price Spread is extra margin on top of losses
  and wear, so try 0.00–0.02 — see
  [runtime tuning](configuration.md#runtime-tuning-number-entities).
- **Upgraded from 2.10.x and trading stopped?** Nothing is broken. Since 2.11.0 Minimum
  Price Spread is part of the optimizer's cost for every cycle (before, it was only used by
  a post-filter that rarely triggered with hourly prices), and the default Degradation
  Cost rose from 0.04 to 0.42 EUR/cycle. Entries without an explicit degradation value
  picked up the new default. Lower Minimum Price Spread and set Degradation Cost per Cycle to match
  your battery.
- Check that the feed-in price is not equal to the grid price. If they are identical,
  arbitrage is much less profitable. Configure a separate feed-in price sensor, or set
  the fixed feed-in price.
- Check your efficiency curves. A curve that reports poor efficiency at the powers the
  optimizer would use makes every trade look unprofitable — see
  [efficiency curves](efficiency-curves.md).

## Entities are unavailable

- The integration marks entities unavailable when a coordinator fails to update. Check
  the logs for HTTP errors from open-meteo.com.
- The switches and the **Control Mode** select stay available, so you can always pause the
  optimizer or take over.

## The setpoint stays at 0 W

Check the `stand_down_reason` attribute of the **Optimization Status** sensor (disabled by
default). It names the input that is missing; see
[when the battery is stood down](inverter-control.md#when-the-battery-is-stood-down).

## The consumption forecast is far too low

Almost always this means **no consumption pattern has been learned yet**, so the forecast
is still the built-in cold-start curve (≈0.4–0.6 kW, shaped for a typical household). It
is not a scaling problem.

```mermaid
flowchart TD
    S["Consumption forecast<br/>looks far too low"] --> L{"Debug log after reload<br/>says how many buckets?"}
    L -->|"<b>0 hourly buckets</b>"| Q1{"Does the log also say<br/><i>No statistics found</i>?"}
    L -->|"a few hundred buckets"| OK["Pattern is learned —<br/>look elsewhere"]

    Q1 -->|Yes| NOSTAT["Sensor has no long-term<br/>statistics at all"]
    Q1 -->|No| WRONG{"Check the sensor's<br/>state_class"}

    WRONG -->|"<b>measurement</b>"| FIX1["Wrong statistics type.<br/>Change to total_increasing"]
    WRONG -->|"total_increasing"| FIX2["Sensor measures grid import,<br/>not gross household load.<br/>Point it at inverter → house"]

    style FIX1 fill:#b4530922,stroke:#b45309
    style FIX2 fill:#b4530922,stroke:#b45309
    style NOSTAT fill:#b4530922,stroke:#b45309
    style OK fill:#0f766e22,stroke:#0f766e
```

**Step 1 — confirm it.** With debug logging on, reload the integration and look for:

```text
Updated consumption pattern from 1 energy sensors, 0 hourly buckets, 0 seasonal buckets
```

**0 hourly buckets** means nothing was learned. The same is visible in the diagnostics
file as an empty `consumption_hourly_pattern`.

**Step 2 — find out why.**

- If the log says `No statistics found for energy sensors`, the sensor has no long-term
  statistics at all.
- If it reports 0 buckets while statistics *do* exist, the sensor is producing the wrong
  statistics **type**. A `state_class` of `measurement` instead of `total_increasing` is
  the usual cause — see
  [verifying your consumption sensors](installation.md#verifying-your-consumption-sensors).
- If *Grid import sensors* is set but *Grid export sensors*, *PV production sensors* or
  the battery counters are missing, the derived household load is wrong — each missing
  term logs its own warning. See
  [household load is derived](configuration.md#optional-sensors).

**Step 3 — do not wait.** Waiting does not help in any of these cases. Once the sensor is
configured correctly, the learner picks up the **existing** 14 days of recorder history
at the next refresh, within 15 minutes. Re-adding the integration does not affect this
either way.

!!! note "If the pattern is consistently too *high*"
    Check the battery counters. Without them, every kWh charged from the grid is derived
    as household load, so a nightly grid charge shows up as a large phantom night-time
    consumption.

## The PV forecast is always zero

- If **all** your arrays are DC-coupled, a flat zero on the `PV Forecast` sensor is
  expected — DC production is forecast in a separate series. See
  [the FAQ](faq.md#my-pv-forecast-sensor-shows-a-flat-zero-but-i-do-have-solar).
- Verify each PV array subentry has the correct peak power, orientation and tilt.
- Check that open-meteo.com is reachable from your Home Assistant instance.
- If you use Solcast or a similar integration, check the debug log for a line like
  `PV forecast from [...]: 137 of 141 steps from sensor data`. A low number means the
  sensors do not cover the horizon — select both the *Today* and *Tomorrow* sensors.

## The mode oscillates between idle, charging and zero_grid

Raise the **Zero Grid Deadband** so ordinary sensor noise does not cross the decision
threshold, and check whether your grid power sensor is itself noisy. Hysteresis was added
to the zero-crossing and surplus-coverage decisions in response to
[#81](https://github.com/bvweerd/battery_controller/issues/81), so make sure you are on a
current version.

## Optimization takes a long time

DP runtime scales with the number of time steps and SoC states. Several seconds for a
144-step horizon is normal. If it is much worse, check the horizon length and whether
your battery capacity combined with the 10 Wh SoC resolution produces a very large state
space.

Note that the *forecast* coordinator finishing in milliseconds is normal and does not
mean it skipped work — see [the FAQ](faq.md#the-forecast-coordinator-finished-in-0001-s-did-it-skip-something).

---

## Reporting a problem

[Open an issue](https://github.com/bvweerd/battery_controller/issues) and attach:

- the diagnostics file (**Download diagnostics**, as above)
- the integration version and your Home Assistant version
- relevant debug log lines
- what you expected versus what happened

The diagnostics file contains your configuration, the current schedule and the forecast
inputs, which is usually enough to answer the question without a round trip.
