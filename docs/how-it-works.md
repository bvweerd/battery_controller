# How it works

The moving parts and their timing. For the mathematics, see
[the algorithm page](algorithm.md).

## Architecture

| Part | Runs | Reads | Produces |
|------|------|-------|----------|
| **Weather** | every 30 min | open-meteo.com | Solar irradiance and wind forecast |
| **Forecast** | every 15 min, and on new weather | Weather, energy meters | PV and consumption forecast |
| **Optimization** | on events, see below | Prices, forecast, battery SoC | Schedule, shadow price, setpoint |
| **Zero-grid loop** | every response time (default 10 s) | Grid power, battery | Setpoint |

```mermaid
flowchart TD
    API["open-meteo.com"] --> WC["<b>Weather</b>"] --> FC
    EM["Energy meters<br/>(recorder history)"] --> FC["<b>Forecast</b><br/>PV + consumption"] --> OC
    PS["Price sensor"] --> OC
    SOC["Battery SoC"] --> OC
    OC["<b>Optimization</b><br/>runs the DP"] --> SCHED["Schedule<br/>Shadow price"]
    OC --> ZG
    GRID["Grid power meter"] --> ZG["<b>Zero-grid loop</b>"] --> SETP["Battery Setpoint (W)"]

    style WC fill:#0f766e22,stroke:#0f766e
    style FC fill:#0f766e22,stroke:#0f766e
    style OC fill:#0f766e22,stroke:#0f766e
    style ZG fill:#b4530922,stroke:#b45309
```

The optimizer runs when a price period starts, halfway through it, when the price changes
clearly, and when a price or SoC sensor returns. If those triggers fail there is a run after
60 minutes at the latest.

Every run solves the whole horizon (up to 36 hours) again from the current SoC. All
batteries are planned as one; the setpoint is then
[divided over them](algorithm.md#10-dividing-the-setpoint-over-batteries).

When an input disappears, the battery is
[stood down to 0 W](inverter-control.md#when-the-battery-is-stood-down) rather than left on
its last command.

---

## Historical price model (pre-day-ahead fallback)

Day-ahead prices are published around 13:00 CET. Before that, and whenever live prices cover
less than 36 hours, a model learned from your recorder history fills the missing hours. It
looks up prices by hour, weekday, solar irradiance and wind speed: the last two because high
supply lowers prices.

---

## Learning period: give the optimizer time to calibrate

!!! warning "Judge the performance after 2–4 weeks"
    The price model and the consumption pattern learn from recorder history. Until then
    forecasts are rough, and the plan changes more often.

**Two runs a few minutes apart can give different schedules. That is expected.** Battery
capacity is limited, so each run weighs using the current window against keeping room for a
better one. A new price, a changed PV forecast or a slightly different SoC can shift that
balance.

### Checking what has been learned

| Sensor | Device | Compares |
|---|---|---|
| *Charge / Discharge Efficiency Correction* | main | SoC change of the fleet with the plan. The optimizer uses this one |
| *Charge / Discharge Efficiency Correction* | each battery | The same for that battery. An ageing battery shows here |
| *PV Forecast Correction* | each PV array | Measured production with the forecast |

100 % means "matches", but it is also the starting value. The attributes tell which:

- `samples`: number of observations; 0 means nothing learned yet.
- `applied`: whether the correction changes the plan.
- `last_result`: why the last step gave no sample.

| `last_result` | Meaning |
|---|---|
| `dc_coupled_pv` | Not possible on DC-coupled systems: PV charges the battery during the step |
| `plan_not_executed` | The battery did something else than planned. Normal in Zero Grid and Manual, common in Hybrid |
| `direction_not_planned` | No recent plan in this direction. Wait |
| `battery_not_dispatched` | Another battery did the work |
| `no_measured_production_sensor` | The PV array has no production counter |
| `production_outside_usable_band` | Production below 10 % or above 90 % of the rating |

To start over, call `battery_controller.reset_charge_efficiency_calibration`,
`reset_discharge_efficiency_calibration` or `reset_pv_calibration`.
[Verifying a curve](efficiency-analysis-from-db.md) explains how to interpret the values.

---

## Known limitations

- **Price forecast needed.** Without future prices only the historical model is used, which
  makes arbitrage less accurate.
- **One virtual battery.** Batteries with very different chemistry or SoC range may not be
  divided optimally.
- **Efficiency does not depend on SoC**, which fits LFP but not every chemistry.
- **No hardware communication.** [Your automation](inverter-control.md) sends the setpoint to
  the inverter.
- **Nothing within a time step is visible to the optimizer.** It prices the net exchange of a
  step; see [Follow Schedule](control-modes.md#follow-schedule).
- **A frozen SoC sensor is not detected.** The battery is stood down when the sensor becomes
  unavailable, not when it keeps reporting an old value.
