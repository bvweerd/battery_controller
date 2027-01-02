# Frequently asked questions

From [the issue tracker](https://github.com/bvweerd/battery_controller/issues). For things
that go wrong, see [Troubleshooting](troubleshooting.md).

---

## Modes and scheduling

### My inverter cannot export to the grid. Should I use Zero Grid or Hybrid?

**Hybrid.** Zero Grid never charges from the grid in cheap hours, so you would lose the
arbitrage. For a system without export:

- Set **Max grid connection power** to your limit.
- Keep the feed-in price at or near 0, so no export is planned.
- Leave the grid export power sensors empty.
- Add DC-coupled panels as PV arrays with **DC-coupled** on.

### Does `discharging` mean "export to the grid"?

No. The battery delivers power, normally to your own loads, in place of expensive import.
Export only happens when it delivers more than the house uses.

| Mode | Meaning |
|------|---------|
| `idle` | Neither charging nor discharging |
| `charging` | Charging from cheap grid power, PV surplus or both |
| `discharging` | Delivering power in an expensive period |
| `zero_grid` | Regulating the grid exchange toward zero |

### The schedule says `discharging` but the battery is charging

In Hybrid and Hybrid+ the schedule is a plan. **Optimal Mode** shows what is really done. A
planned discharge is skipped when the energy is worth more later, and PV surplus may then be
stored. See [Hybrid](control-modes.md#hybrid-recommended).

### Why does the schedule change between two runs a few minutes apart?

Each run solves the whole horizon again, and the first step gets shorter as the price period
passes. When two plans are almost equally good, that is enough to change the choice. See
[the learning period](how-it-works.md#learning-period-give-the-optimizer-time-to-calibrate).
If you do not want trades this marginal, raise **Minimum Price Spread**.

### Why does it not re-optimize every few seconds?

Prices and forecasts do not change within a period, and the value of stored energy barely
does. A solve takes seconds, so it would cost a lot and return the same answer. The zero-grid
loop does the real-time correction.

### The optimizer stopped charging in the cheapest window

- **Max SoC** was reached.
- A better window comes later, and room is kept for it.
- The spread no longer covers losses, wear and the
  [Minimum Price Spread](configuration.md#runtime-tuning-number-entities).

The [analyzer](analyzer/index.html) explains each decision.

### Can I charge at maximum power instead of following the setpoint?

Yes. The next run starts from the real SoC. You lose some money when charging runs into more
expensive minutes, and the setpoint's limit to your grid connection.

---

## Sensors and forecasts

### Where do I put my P1 meter, and why is there no "consumption" field?

Its kWh registers go in **Grid import / export sensors**, its live power in **Grid import /
export power sensors**. Household load is
[derived from the meters](configuration.md#household-load).

### My PV Forecast sensor shows a flat zero, but I do have solar

The sensor shows the total of AC- and DC-coupled arrays, so zero in daylight is a fault. See
[Troubleshooting](troubleshooting.md#the-pv-forecast-is-always-zero). Only the `forecast_kw`
attribute is zero when all arrays are DC-coupled; use `total_forecast_kw` for charts.

### What does "Net Grid Forecast" mean?

The grid exchange without a battery: `consumption − PV`. Negative is export. **Estimated
Savings** compares the plan with this.

### My prices are in €/MWh. Do I need to convert them?

No. The unit of the sensor is read and converted.

### The forecast coordinator finished in 0.001 s. Did it skip something?

No, it only does arithmetic. The optimizer is the slow part, at up to a few seconds.

---

## Control and hardware

### Which sensor should my automation read?

**Battery Setpoint**, not **Optimal Power**. Its entity ID depends on your language, see
[which sensor to read](inverter-control.md#which-sensor-to-read).

### The setpoint is positive while the battery discharges

Positive **is** discharge for every sensor the integration creates. The battery power sensor
you configure uses the opposite sign, unless you invert it in the battery settings. See
[sign conventions](inverter-control.md#sign-conventions).

### Can I use several inverters or batteries?

Yes, add a battery subentry for each. They are planned as one, and the setpoint is
[divided over them](algorithm.md#10-dividing-the-setpoint-over-batteries).
