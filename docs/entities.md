# Entity reference

!!! abstract "Sign convention"
    Power sensors of the integration are **positive for discharge, negative for charge**. The
    battery power sensor you configure is the opposite. See
    [sign conventions](inverter-control.md#sign-conventions).

Entities marked † are disabled by default, to limit recorder load. Enable them in the entity
registry.

Names are shown in English. In another language Home Assistant translates them, and derives the
entity IDs from the translation: [find yours](inverter-control.md#which-sensor-to-read).

---

## Sensors

### Battery and plan

| Entity | Unit | Description |
|--------|------|-------------|
| **Battery Setpoint** | W | The power the battery should deliver now. **Read this one in automations** |
| Battery Setpoint *[Name]* | W | The same, per battery |
| Optimal Power | W | Power planned for the current price period. For diagnosis only |
| Optimal Mode | | `charging`, `discharging`, `idle` or `zero_grid` |
| Schedule † | | The full schedule, in the attributes |
| Total State of Charge | % | All batteries, weighted by capacity |
| State of Charge *[Name]* | % | Per battery |
| Total Battery Power | kW | Measured power of all batteries |
| Shadow Price of Storage | EUR/kWh | [Value of one more kWh](algorithm.md#8-shadow-price) in the battery now. Usable as a threshold in your own automations |
| Effective Electricity Price | EUR/kWh | What an extra load of 1 kW costs per kWh now: the feed-in price for the part the plan would export, the value of stored energy for the part the battery would store from PV, and the buy price for the rest. With 0.3 kW of surplus, 30% of it is solar. Assumes the battery follows the plan. With grid power sensors, and a power sensor for every battery, the first three hours are corrected with the consumption and PV measured in the last quarter of an hour (`net_load_error_kw`; not with DC-coupled PV); the battery plan itself is not. The forecast is in `raw_today` and `raw_tomorrow` (Nord Pool format): whole days, where the hours that have passed keep the price they had (the buy price if that is not known) and hours beyond the plan have an empty value. From `estimated_from` it rests on estimated prices |
| Estimated Savings | EUR | Benefit of the **current plan** over its horizon, compared with no battery action. Recalculated every run, so not a running total. Attributes: `baseline_cost`, `optimized_cost`, and with a [storage tax credit](configuration.md#storage-tax-credit) `storage_tax_credit` (estimate in EUR) and `grid_energy_share` |

### Forecast

The full forecast is in the attributes.

| Entity | Unit | Description |
|--------|------|-------------|
| PV Forecast | kW | Total PV production, AC- and DC-coupled. The split is in the attributes |
| PV Forecast *[Name]* † | kW | Per array |
| Consumption Forecast | kW | Household load |
| Net Grid Forecast | kW | Consumption − PV, so without the battery |

### Diagnostics

| Entity | Unit | Description |
|--------|------|-------------|
| Optimization Status † | | `ok`, `stale` (no successful run for two price periods, at least 30 min), `failed`, `disabled` or `initializing`. The `stand_down_reason` attribute says why the battery is [held at 0 W](inverter-control.md#when-the-battery-is-stood-down) |
| Control Mode † | | Copy of the select entity |
| Current Grid Power † | kW | Grid exchange as used by zero-grid control |
| Charge / Discharge Efficiency Correction | % | Measured against configured efficiency, for all batteries and [per battery](how-it-works.md#checking-what-has-been-learned) |
| PV Forecast Correction | % | Measured against forecast production, per array |
| Solar Irradiance, Wind Speed | W/m², m/s | From open-meteo. Their recorder history trains the [price model](how-it-works.md#historical-price-model-pre-day-ahead-fallback), so keep them recorded |

---

## Binary sensors

Suggestions for your own automations; the integration does not act on them.

| Entity | On when |
|--------|---------|
| PV Curtailment Suggested | The feed-in price is negative, so exporting costs money |
| Use Maximum Power Suggested | The buy price is negative, so using power pays |

---

## Controls

| Entity | Description |
|--------|-------------|
| Control Mode (select) | See [control modes](control-modes.md) |
| Optimization Enabled (switch) | Pauses the optimizer. No planned charge or discharge is executed; zero-grid and manual control keep working |
| PV Curtailed (switch) | Tells the optimizer that your PV inverter has shut down. See [the algorithm](algorithm.md#8-shadow-price) |
| Degradation Cost per Cycle, Minimum Price Spread, Zero Grid Deadband, Zero Grid Offset, Manual Power Setpoint (number) | See [runtime tuning](configuration.md#runtime-tuning-number-entities) |

---

## Actions

| Action | Effect |
|--------|--------|
| `battery_controller.reset_charge_efficiency_calibration` | Forgets the learned charge corrections |
| `battery_controller.reset_discharge_efficiency_calibration` | Forgets the learned discharge corrections |
| `battery_controller.reset_pv_calibration` | Forgets the learned PV corrections |

Each takes an optional `entry_id`; without it, all entries are reset.
