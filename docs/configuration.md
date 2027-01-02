# Configuration reference

Battery Controller is configured in three places, all under **Settings → Devices & Services →
Battery Controller**:

1. **The main entry**: meters, prices and advanced settings.
2. **Battery subentries**: one per battery.
3. **PV array subentries**: one per array.

Settings you may want to change from an automation are
[number entities](#runtime-tuning-number-entities).

---

## Main entry

### Optional sensors

Only the **electricity price sensor** is required; see
[verifying it](installation.md#verifying-your-price-sensor).

| Parameter | Unit | Description |
|-----------|------|-------------|
| Feed-in price sensor | €/kWh | When empty, **Fixed feed-in price** is used |
| Grid import power sensors | W | Live grid meter, for zero-grid control |
| Grid export power sensors | W | Live export side. Leave empty if you never export |
| Grid import sensors | kWh | Counter: drawn from the grid |
| Grid export sensors | kWh | Counter: delivered to the grid |
| PV production sensors | kWh | Counter: total PV production |
| Household load sensors | kWh | Counter: gross household load. Replaces the derivation below |
| Outdoor temperature sensor | °C | Makes the consumption forecast [follow the weather](#heat-pump-or-electric-heating) |

!!! danger "Do not confuse the kWh fields with the W fields"
    The W fields are live readings for real-time control; the kWh fields are counters for
    learning your consumption. They are not interchangeable.

All configured power sensors must report. If one is missing, the grid reading counts as
incomplete and is not used.

### Household load

The consumption forecast is learned from the **gross household load**: everything the house
draws, from the grid, PV or battery. Few homes measure that (point A), so it is derived from
the meters:

```mermaid
flowchart LR
    GRID(["Grid"]) ---|"B"| INV
    PV(["PV panels"]) --> INV
    INV["Hybrid inverter<br/>+ battery"] ---|"A"| HOUSE(["House loads"])

    B_LBL["<b>B: grid meter</b><br/>Grid import / export sensors"]
    A_LBL["<b>A: household load</b><br/>Household load sensors<br/><i>optional override</i>"]

    B_LBL -.-> GRID
    A_LBL -.-> HOUSE

    style B_LBL fill:#b4530922,stroke:#b45309
    style A_LBL fill:#0f766e22,stroke:#0f766e
```

```
gross = import − export + PV + discharge − charge
```

The battery counters are set in each [battery subentry](#battery-subentry).

- **Fill in every term.** Without export, the PV you deliver to the grid counts as
  consumption. Without the battery counters, charging from the grid does. Each missing term
  logs a warning.
- Without PV sensors, the integration's own PV forecast history is used, which is less
  accurate.
- **If you have a meter between the inverter and the house**, use **Household load sensors**.
  The derivation is then skipped. This is more accurate, and sometimes the only option with
  DC-coupled PV.

!!! warning "DC-coupled PV: match the PV sensor to the battery counter"
    The PV sensor and the charged counter must sit on the same side of the DC bus. Example:
    5 kWh DC production, of which 3 kWh charges the battery and 2 kWh reaches the house:

    | PV sensor | Charged counter | Derived load | |
    |-----------|-----------------|--------------|---|
    | 5 kWh, all panels | 3 kWh, includes DC charging | 2 kWh | correct |
    | AC arrays only | AC charging only | 0 kWh | 2 kWh too low |
    | 5 kWh, all panels | AC charging only | 5 kWh | 3 kWh too high |

    If your hardware does not report the first pair, use **Household load sensors**.

### Heat pump or electric heating

By default each hour is the average of the same hour and weekday in the last 14 days, so two
samples. That misses a change in the weather. With an **Outdoor temperature sensor**, each hour
is learned from all 14 days, as a function of the average outdoor temperature of the past 24
hours below 16 °C. The forecast then uses the Open-Meteo temperature,
corrected for the average difference with your sensor over the past day.

- The sensor needs long-term statistics (`state_class: measurement`).
- Weekdays are no longer told apart. Leave the field empty when your weekly routine matters more
  than the weather.
- Until 7 days of shared history exist, or when the temperature is unknown, the weekday pattern
  is used.

### Advanced

| Parameter | Default | Range | Description |
|-----------|---------|-------|-------------|
| Fixed feed-in price | €0.04/kWh | −1–10 | Used without a feed-in sensor. Negative for contracts that charge for feed-in |
| Zero-grid control enabled | on | | Run the real-time loop. **Requires grid power sensors.** Without them, or when off, zero-grid steps publish 0 W and leave balancing to the battery itself |
| Zero-grid update interval | 10 s | 1–300 | How often the loop corrects. Not shorter than your battery takes to respond |
| Max grid connection power | 0 kW | 0–1000 | Import and export limit, 0 = unlimited. See [grid connection cap](inverter-control.md#grid-connection-cap) |

### Storage tax credit

Dutch contracts only, off by default. From 1 January 2027 a supplier may leave out the
energy tax on energy that came from the grid, was stored in your battery and is fed back.

!!! warning "Your supplier decides"
    Ask your supplier whether it takes part and whether your battery qualifies: control by a
    third party can rule that out. Leave the credit at 0 until you know. The amounts shown
    are an estimate, not what appears on your bill.

| Parameter | Default | Description |
|-----------|---------|-------------|
| Credit per kWh | €0/kWh (off) | What the supplier leaves out or pays per kWh. The energy tax for 2027 is about €0.088, or €0.106 with VAT |
| Start date | 2027-01-01 | First day it applies. An earlier date counts as 1 January 2027 |

- **Solar energy gets no credit**, and the credit is never part of the feed-in price.
- It needs a **grid import power sensor** and a **power sensor for every battery**, to follow where
  the stored energy came from. Without them the credit stays off and a repair issue says so.
- The battery only cycles more when the credit covers the losses, the wear and your
  **Minimum Price Spread**. See [the algorithm](algorithm.md#13-storage-tax-credit).
- Planning takes up to three times as long.

If you also use the Dynamic Energy Contract Calculator, enter the same amount there. That
integration estimates what you received; this one only uses the amount to plan.

---

## Battery subentry

| Parameter | Default | Range | Description |
|-----------|---------|-------|-------------|
| Name | | | Optional |
| Capacity (kWh) | 10.0 | 0.1–1000 | Total capacity |
| Max charge / discharge power (kW) | 5.0 | 0.1–1000 | What the hardware sustains, not its peak |
| Charge / discharge efficiency curve | `0.9487` | | See below |
| Minimum SoC (%) | 10 | 0–50 | Must be lower than the maximum |
| Maximum SoC (%) | 90 | 50–100 | |
| Battery SoC sensor | | | % or kWh, **required** |
| Battery power sensor | | | W or kW, **positive = charging** ([sign conventions](inverter-control.md#sign-conventions)). Optional, but [needed for good Hybrid decisions](control-modes.md#hybrid-recommended) |
| Invert battery power sign | off | | For a battery power sensor that is positive while discharging |
| Battery charged / discharged sensor | | | kWh counters, for the [household load](#household-load) |
| DC coupling efficiency | 0.97 | 0.01–1.0 | For DC-coupled PV on this inverter |
| High-SoC threshold (%) and derated charge power (kW) | | 50–100, 0–1000 | See below |
| Low-SoC threshold (%) and derated discharge power (kW) | | 0–50, 0–1000 | See below |

### Efficiency curves

Either one number, or `power:efficiency` pairs in kW:

```text
0.1:0.73, 0.5:0.91, 5:0.95
```

The default `0.9487` is √0.90, a round trip of 90 %. Use a real curve if you can: inverters
are much less efficient at low power, and with a flat number the optimizer takes trades that
lose money. [Efficiency curves](efficiency-curves.md) has curves to paste for many systems, and
a method to derive your own.

### SoC-dependent power derating

Many batteries charge slower when nearly full and discharge slower when nearly empty. If the
derating fields are empty, the optimizer plans full power everywhere. For a battery that
charges at 1.5 kW above 85 %, set the high-SoC threshold to `85` and its charge power to `1.5`.

---

## PV array subentry

| Parameter | Default | Range | Description |
|-----------|---------|-------|-------------|
| Name | | | Optional |
| Peak power (kWp) | 1.0 | ≥ 0.01 | |
| Orientation (°) | 180 | 0–360 | 0 = north, 90 = east, 180 = south, 270 = west |
| Tilt (°) | 35 | 0–90 | 0 = flat |
| System efficiency | 0.85 | 0.01–1.0 | Shading, soiling and inverter losses |
| DC-coupled | off | | See below |
| PV forecast sensors | | | Replace the built-in model for the hours they cover |
| Measured production sensor | | | kWh counter of this array; corrects its forecast ([how](algorithm.md#pv-forecast)) |

### AC-coupled versus DC-coupled

| | Path | Typical efficiency |
|---|---|---|
| **AC-coupled** | Panels → own inverter → AC → battery inverter → battery | ~85 % |
| **DC-coupled** | Panels → MPPT → DC bus → battery. What the battery cannot absorb goes to AC at ~96 % | ~97 % |

Set **DC-coupled** only for arrays wired to the DC input of the battery inverter (a hybrid
inverter). When in doubt, leave it off.

### Using Solcast or another PV forecast integration

For [Solcast](https://github.com/BJReplay/ha-solcast-solar), select both the **Forecast Today**
and **Forecast Tomorrow** sensors. Also supported are [Volcast](https://volcast.app/), sensors
with a generic `forecast` attribute (`period_start` or `datetime`, plus `pv_estimate` or
`watts`), and `watts` mappings as in Forecast.Solar.

Always set orientation, tilt and peak power as well. The built-in model fills the hours that
the sensors do not cover.

---

## Runtime tuning (number entities)

| Entity | Range | Default | Description |
|--------|-------|---------|-------------|
| Degradation Cost per Cycle | 0–1.00 EUR/cycle | 0.42 | Battery wear per full charge and discharge |
| Minimum Price Spread | 0–0.50 EUR/kWh | 0.05 | Margin a cycle must earn **on top of** losses and wear |
| Zero Grid Deadband | 0–500 W | 50 | Smaller setpoint changes are not sent |
| Zero Grid Offset | −500 to 500 W | 0 | Grid power that zero-grid control regulates to; positive = import, negative = export |
| Manual Power Setpoint | ± max power (W) | 0 | Used in `manual` mode; positive = discharge |

The deadband applies around the offset: a steady error below about twice the deadband is left
alone. To keep the house from exporting, set the offset to at least twice the deadband. Short
exports after a sudden load change remain possible. The offset needs the real-time loop, so it
does nothing without grid power sensors, and it does not change the plan.

A trade is planned when the spread exceeds roughly
`(2 × degradation per kWh + min_price_spread) / √RTE`. With both at zero, the battery trades
on any spread that covers its losses, and wears for nothing.

**Minimum Price Spread is a margin, not the price difference.** 0.00–0.02 is usually enough.
Example: prices from €0.200 to €0.315 give a spread of €0.115. About €0.047 goes to losses at
85 % round trip and €0.044 to wear, which leaves €0.024. A setting of 0.05 keeps the battery
idle; 0.02 lets it trade.
