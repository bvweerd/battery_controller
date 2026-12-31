# Efficiency curves

Values to paste into the **Charge efficiency curve** and **Discharge efficiency curve**
fields. If your system is not listed, see [deriving your own](#deriving-your-own-curve).

| Source | Systems | Confidence |
| --- | --- | --- |
| Lab measurement | [Installed hybrids](#installed-hybrid-systems): KOSTAL, FRONIUS, SMA, FOX ESS, RCT, SAX, ENERGY DEPOT, BYD | High: the curve itself was measured |
| Measured by owners | [Marstek Venus A and E](#plug-in-batteries) | Good: several power points, few units |
| Model | [Zendure, HomeWizard](#plug-in-batteries) | Indicative: one measured round trip, shape borrowed from the Marstek |

---

## What a curve means

Each value is the one-way efficiency between the AC terminals and the cells, including
inverter, DC stage, BMS and cells:

| Direction | SoC transition | Meaning |
| --- | --- | --- |
| Charging | `soc += P_ac × Δt × charge_eff(P_ac)` | fraction of AC energy that ends up **stored** |
| Discharging | `soc -= P_ac × Δt / discharge_eff(P_ac)` | fraction of **stored** energy that reaches AC |

`charge_eff × discharge_eff` is the round-trip efficiency (RTE) at that power.

**Format:** `power_kw:efficiency` pairs, for example `0.05:0.78, 0.1:0.84, 0.5:0.94, 10:0.958`.
Values in between are interpolated; outside the range the nearest value applies. A single
number is a flat curve.

!!! warning "Efficiency rises with power"
    A converting inverter burns a fixed 30–60 W, whether 100 W or 5 kW flows. At 100 W that
    is a third to half of the energy. Real curves therefore rise steeply and then flatten,
    with a mild drop near rated power where resistive losses take over.

    Home batteries run at 100–300 W for much of the night, exactly where the curve is worst.
    A flat `0.9487` makes a Marstek look more than twice as good at 100 W as it is, and the
    optimizer then takes trades that lose money. With a real curve it prefers short bursts:
    500 W for two hours instead of 100 W for ten.

---

## Installed hybrid systems

From the **HTW Berlin / aquu "Stromspeicher-Inspektion 2026"**
([study page](https://solar.htw-berlin.de/studien/stromspeicher-inspektion-2026/),
[PDF](https://solar.htw-berlin.de/wp-content/uploads/HTW-aquu-Stromspeicher-Inspektion-2026.pdf)),
an independent annual lab test and the only public source with part-load curves for named
products. The curves below combine three of its measurements:

```
discharge_eff(P) = η_inverter,discharge(P) × √η_battery     figures 19 and 20
charge_eff       = η_inverter,charge (mean) × √η_battery    figure 16
η_battery        = cells + BMS, both directions             figure 12
```

The 100 W values come from the study text. All others were read off its charts and are
accurate to about 1–2 percentage points, which is less than the spread between units.

### Curves to paste

The last point is nominal power, from the mean path efficiency. Charging uses the mean,
because no part-load charge curves are published.

#### RCT POWER Power Storage DC 10.0 + Power Battery 11.5
*Best part-load behaviour measured — 86 % already at 100 W.*
```
charge:    0.957
discharge: 0.05:0.784, 0.1:0.843, 0.15:0.882, 0.2:0.901, 0.25:0.911, 0.3:0.921, 0.4:0.931, 0.5:0.941, 10:0.958
```

#### FOX ESS PQ-H3-Ultra-10.0 + EQ3300-5
*Overall test winner in the 10 kW class; strong at high power, average at part load.*
```
charge:    0.963
discharge: 0.05:0.562, 0.1:0.729, 0.15:0.798, 0.2:0.838, 0.25:0.857, 0.3:0.877, 0.4:0.897, 0.5:0.916, 10:0.962
```

#### ENERGY DEPOT Centurio 10 + DOMUS 2.5
```
charge:    0.948
discharge: 0.05:0.616, 0.1:0.763, 0.15:0.812, 0.2:0.832, 0.25:0.851, 0.3:0.871, 0.4:0.880, 0.5:0.890, 10:0.947
```

#### FRONIUS Symo GEN24 10.0 Plus SC + Reserva 12.6
```
charge:    0.943
discharge: 0.05:0.556, 0.1:0.722, 0.15:0.790, 0.2:0.829, 0.25:0.848, 0.3:0.858, 0.4:0.878, 0.5:0.897, 10:0.946
```

#### KOSTAL PLENTICORE G3 M 10 + BYD Battery-Box Premium HVS 12.8
```
charge:    0.948
discharge: 0.05:0.480, 0.1:0.666, 0.15:0.745, 0.2:0.794, 0.25:0.813, 0.3:0.833, 0.4:0.862, 0.5:0.892, 10:0.949
```

#### SAX Power Home Plus
*Best part-load behaviour in the 5 kW class (multi-level topology).*
```
charge:    0.953
discharge: 0.025:0.568, 0.05:0.734, 0.075:0.793, 0.1:0.822, 0.15:0.871, 0.2:0.891, 0.25:0.910, 0.3:0.920, 0.4:0.930, 0.45:0.940, 4.6:0.956
```

#### SMA Sunny Boy Smart Energy 5.0 + Home Storage 6.5
```
charge:    0.935
discharge: 0.05:0.594, 0.1:0.740, 0.15:0.798, 0.2:0.837, 0.25:0.857, 0.3:0.876, 0.4:0.896, 0.45:0.915, 5:0.937
```

#### KOSTAL PLENTICORE MP G3 M 4.6 + BYD Battery-Box HVS+ 7.7
```
charge:    0.925
discharge: 0.05:0.595, 0.1:0.732, 0.15:0.790, 0.2:0.829, 0.25:0.849, 0.3:0.868, 0.4:0.888, 0.45:0.898, 4.6:0.928
```

#### System not listed

| Profile | charge | discharge |
| --- | --- | --- |
| Modern hybrid inverter, good part load | `0.95` | `0.05:0.75, 0.1:0.84, 0.2:0.90, 0.5:0.93, 10:0.95` |
| Typical hybrid inverter (use if unsure) | `0.94` | `0.05:0.58, 0.1:0.73, 0.2:0.84, 0.5:0.91, 10:0.95` |
| AC-coupled retrofit / older inverter | `0.92` | `0.05:0.45, 0.1:0.55, 0.2:0.70, 0.5:0.86, 10:0.93` |
| Flat curve (pre-curve behaviour, RTE 0.90) | `0.9487` | `0.9487` |

### Measured inverter efficiency when discharging

Without the battery's own losses.

#### 5 kW class

| AC output | SAX Power Home Plus | SMA Sunny Boy Smart Energy 5.0 | KOSTAL PLENTICORE MP G3 M 4.6 |
| ---: | ---: | ---: | ---: |
| 25 W | 58 % | — | — |
| 50 W | 75 % | 61 % | 61 % |
| 75 W | 81 % | 70 % | 69 % |
| **100 W** | **84 %** | **76 %** | **75 %** |
| 150 W | 89 % | 82 % | 81 % |
| 200 W | 91 % | 86 % | 85 % |
| 250 W | 93 % | 88 % | 87 % |
| 300 W | 94 % | 90 % | 89 % |
| 400 W | 95 % | 92 % | 91 % |
| 450 W | 96 % | 94 % | 92 % |
| **reaches 90 %** | **at 167 W** | **at 280 W** | **at 351 W** |

Bold: stated in the study text. The first point of each curve is the inverter's minimum AC
output (SMA states it can serve loads from 1 W).

#### 10 kW class

| AC output | RCT POWER Power Storage DC 10.0 | ENERGY DEPOT Centurio 10 | FOX ESS PQ-H3-Ultra-10.0 | FRONIUS Symo GEN24 10.0 Plus SC | KOSTAL PLENTICORE G3 M 10 | least efficient tested |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 W | 80 % | 63 % | 57 % | 57 % | 49 % | — |
| 75 W | 84 % | 72 % | 67 % | 67 % | 60 % | 45 % |
| **100 W** | **86 %** | 78 % | 74 % | 74 % | 68 % | **54 %** |
| 150 W | 90 % | 83 % | 81 % | 81 % | 76 % | 64 % |
| 200 W | 92 % | 85 % | 85 % | 85 % | 81 % | 70 % |
| 250 W | 93 % | 87 % | 87 % | 87 % | 83 % | 74 % |
| 300 W | 94 % | 89 % | 89 % | 88 % | 85 % | 77 % |
| 400 W | 95 % | 90 % | 91 % | 90 % | 88 % | 82 % |
| 500 W | 96 % | 91 % | 93 % | 92 % | 91 % | 86 % |

### Battery and mean path efficiency

Path efficiencies are the mean over 5–95 % of nominal power.

| System | Product | Battery η | AC→battery (mean) | battery→AC (mean) |
| --- | --- | ---: | ---: | ---: |
| A1 | SAX Power Home Plus | 95.8 % | 97.4 % | 97.7 % |
| B1 | KOSTAL PLENTICORE MP G3 M 4.6 (AC) + BYD Battery-Box HVS+ 7.7 | 95.2 % | 94.8 % | 95.1 % |
| B2 | KOSTAL PLENTICORE G3 M 10 (AC) + BYD Battery-Box Premium HVS 12.8 | 96.0 % | 96.8 % | 96.9 % |
| B3 | KOSTAL PLENTICORE MP G3 M 4.6 (DC) + BYD Battery-Box HVS+ 7.7 | 95.2 % | 94.8 % | 95.1 % |
| B4 | KOSTAL PLENTICORE G3 M 10 (DC) + BYD Battery-Box Premium HVS 12.8 | 96.0 % | 96.8 % | 96.9 % |
| C1 | SMA Sunny Boy Smart Energy 5.0 + Home Storage 6.5 | 94.8 % | 96.0 % | 96.2 % |
| D1 | FRONIUS Symo GEN24 10.0 Plus SC + Reserva 12.6 | 95.1 % | 96.7 % | 97.0 % |
| E1 | FOX ESS PQ-H3-Ultra-10.0 + EQ3300-5 | 97.1 % | 97.7 % | 97.6 % |
| F1 | RCT POWER Power Storage DC 10.0 + Power Battery 11.5 | 96.0 % | 97.7 % | 97.8 % |
| G1 | ENERGY DEPOT Centurio 10 + DOMUS 2.5 | 95.7 % | 96.9 % | 96.8 % |
| H1 | (manufacturer withheld consent) | 95.2 % | — | 91.2 % |
| I1 | (manufacturer withheld consent) | 87.9 % | 95.0 % | 95.6 % |
| **Ø** | average of all 12 | **95.0 %** | **96.6 %** | **96.2 %** |

---

## Plug-in batteries

No lab publishes curves for plug-in batteries. These fit a two-term loss model to
measurements by owners:

| System | Loss model | Anchored on |
| --- | --- | --- |
| Marstek Venus A | `30 W + 7.95e-5 × P²` | Full cycles at 100 and 200 W, and about 300 kWh at 1200 W, from two owners |
| Marstek Venus E | `55 W + 2.7e-5 × P²` | Charge efficiency at four powers; discharge scaled to the full-power RTE |
| Zendure, HomeWizard | overhead ~42 W and ~50 W | One measured RTE each |

### Marstek Venus A

1500 W in both directions, RTE 83 % at 500–800 W.

```
charge:    0.05:0.623, 0.1:0.764, 0.2:0.857, 0.3:0.890, 0.5:0.909, 0.8:0.908, 1.2:0.892, 1.5:0.878
discharge: 0.05:0.623, 0.1:0.764, 0.2:0.857, 0.3:0.890, 0.5:0.909, 0.8:0.908, 1.2:0.892, 1.5:0.878
```

Set both power limits to 1.5 kW. Some reviews list 1800 W charging, but Marstek specifies
1500 W and owners confirm it; 1200/1440 W are the ratings of the backup output.

| Power | Round trip | Full discharge (3.52 kWh) |
| ---: | ---: | ---: |
| 300 W | 79 % | 11.7 h |
| **500 W** | **83 %** | 7.0 h |
| **800 W** | **83 %** | 4.4 h |
| 1200 W | 80 % | 2.9 h |
| 1500 W | 77 % | 2.3 h |

800 W is the better default: as efficient as 500 W in half the time.

| Measurement | Source | Target | Fit |
| --- | --- | ---: | ---: |
| Discharge at 100 W against 200 W (1550 and 1750 Wh out of 2230 Wh in) | [smartzone.de](https://www.smartzone.de/marstek-venus-a-im-test-das-budget-modell-mit-grossartiger-leistung/) | 0.886 | 0.891 |
| Full cycle, 200 W discharge | smartzone.de | 0.785 | 0.781 |
| Round trip at 1200 W | Owner, ~300 kWh on counters that [exclude standby](#check-what-your-own-figure-includes) | 0.795 | 0.797 |

A full cycle does not separate charging from discharging, so both directions share one
curve. The low-power points are from a 2.12 kWh unit, the 1200 W point from 4.24 kWh units
with the same inverter.

!!! failure "Withdrawn: the 'production' curve (these values × 1.0492)"
    Published in September 2026, withdrawn in October. It peaked at 91 % round trip. It was
    based on charge corrections at their upper limit and on discharge corrections read the
    wrong way round. The units deliver about 80–82 %, which is the curve above. See
    [Verifying a curve](efficiency-analysis-from-db.md).

### Marstek Venus E, Zendure, HomeWizard

**Marstek Venus E 3.0 / 4.0** — 2500 W, overhead 55 W, measured RTE 82–83 %
```
charge:    0.05:0.476, 0.1:0.644, 0.2:0.781, 0.3:0.839, 0.5:0.890, 0.8:0.917, 1.2:0.927, 2:0.925, 2.5:0.918
discharge: 0.05:0.466, 0.1:0.631, 0.2:0.765, 0.3:0.822, 0.5:0.872, 0.8:0.898, 1.2:0.908, 2:0.905, 2.5:0.899
```

**Zendure SolarFlow 2400 PRO / AC+** — 2400 W, overhead ~42 W, measured RTE 87–88 % at 1200 W
```
charge:    0.05:0.541, 0.1:0.701, 0.2:0.821, 0.3:0.870, 0.5:0.910, 0.8:0.930, 1.2:0.935, 2.4:0.922
discharge: 0.05:0.541, 0.1:0.701, 0.2:0.821, 0.3:0.870, 0.5:0.910, 0.8:0.930, 1.2:0.935, 2.4:0.922
```

**HomeWizard Plug-In Battery** — 800 W, overhead ~50 W, measured RTE 78.4 % at 800 W
```
charge:    0.05:0.501, 0.1:0.665, 0.2:0.791, 0.3:0.840, 0.5:0.876, 0.8:0.885
discharge: 0.05:0.501, 0.1:0.665, 0.2:0.791, 0.3:0.840, 0.5:0.876, 0.8:0.885
```

The Venus E fit follows measurements on the
[Photovoltaikforum](https://www.photovoltaikforum.com/thread/241171-marstek-venus-c-e-ac-speicher-5-12-kwh-erfahrungen-installation-leistung-im-allt/):
64 % at 100 W, 90 % at 500 W, 93 % around 1500 W and 92 % at 2000–2200 W.

### Round trip by power

| AC power | Marstek Venus A | Marstek Venus E | Zendure 2400 | HomeWizard |
| ---: | ---: | ---: | ---: | ---: |
| 100 W | 58 % | **41 %** | 49 % | 44 % |
| 300 W | 79 % | 69 % | 76 % | 71 % |
| 500 W | **83 %** (peak) | 78 % | 83 % | 77 % |
| 800 W | 82 % | 84 % | 87 % | 78 % |
| rated | 80 % | 83 % | 85 % | 78 % |

Look at the 100 W row rather than the rated one. Below about 100 W, arbitrage and zero-grid
tracking hardly pay on these units. HomeWizard owners who track household baseload report
about 74 %, which this table puts at roughly 400 W.

**Two RTE figures are only comparable at the same power.** Reviews give the Venus A 78.5 % (at
200 W) and the Venus E 82–83 % (near full power), yet the A is the more efficient one at
part load.

---

## Deriving your own curve

### From one or two round trips

```
P_loss(P)  = P_overhead + b × P²
η(P)       = P / (P + P_loss(P))

loss(P_ref) = P_ref / √RTE − P_ref
P_overhead  = loss(P_ref) − b × P_ref²
```

Run a full charge and a full discharge at one fixed power, and repeat at a second power. With
one measurement only, take `b × P_rated²` as 6–7 % of the rating for a plug-in battery.
Installed hybrids do better: the KOSTAL PLENTICORE G3 M 10 loses about 50 W idling and 228 W
in total at 10 kW.

!!! warning "Do not use the standby figure from the datasheet"
    Standby is what a sleeping unit draws; overhead is what a converting one burns. The Venus E
    has 7 W standby and 55 W overhead, the Venus A 0.1 W and 30 W. A curve based on standby
    predicts 86 % at 100 W for the Venus E, where owners measure 64 %.

### By measuring each point

1. Discharge at a constant power (say 200 W) for at least 30 minutes.
2. Divide the AC energy delivered by `SoC drop × capacity`.
3. Repeat at 100 W, 500 W, 1 kW and near nominal power, and do the same for charging.

Stay away from the SoC limits, where the BMS throttles.

### Check what your own figure includes

A wall meter includes standby. The battery's own counters may or may not. To find out, leave
the battery idle overnight and compare the charged counter before and after:

- **Unchanged:** the figure is conversion efficiency; use it directly.
- **Increased:** standby is included; take it out first.

```
conversion_RTE = metered_RTE × energy_in / (energy_in − standby_W × 24 × days / 1000)
```

At 300 kWh, 6 W of standby makes 82 % over two months, or 87 % over six.

Do not put standby in the curve. The battery draws it whether or not it trades, so it must
not influence whether a trade pays.

### Sanity checks

- Values lie in `(0, 1]` and rise over the part-load region.
- At nominal power the round trip is 0.86–0.93 for an installed hybrid, 0.78–0.88 for a
  plug-in unit. Above 0.95, a loss is missing.
- At 100 W it is 0.5–0.75 for a hybrid, 0.4–0.6 for a plug-in unit.

---

## Sources

**Installed hybrid systems**

- [Stromspeicher-Inspektion 2026 — HTW Berlin](https://solar.htw-berlin.de/studien/stromspeicher-inspektion-2026/)
- [Stromspeicher-Inspektion 2026 (full PDF)](https://solar.htw-berlin.de/wp-content/uploads/HTW-aquu-Stromspeicher-Inspektion-2026.pdf)
- [Stromspeicher-Inspektion overview — HTW Berlin](https://solar.htw-berlin.de/themen/stromspeicher-inspektion/)
- [Battery Storage Inspection 2026 — heise online](https://www.heise.de/en/news/Battery-Storage-Inspection-2026-Large-differences-in-efficiency-and-warranty-11200179.html)

**Dutch-market plug-in batteries**

- [HomeWizard Plug-in Battery review — energienerds.nl](https://energienerds.nl/index.php/2026/03/26/homewizard-plug-in-battery-review) (RTE 78.4 % over four cycles at 800 W; idle draw)
- [Waarom RTE niet hetzelfde is als efficiency — HomeWizard](https://www.homewizard.com/nl/blog/rte-efficiency-thuisbatterij/) (manufacturer's own 70–80 % real-world range)
- [Marstek Venus E 3.0 review — energienerds.nl](https://energienerds.nl/index.php/2025/11/06/review-stekkerbatterij-marstek-venus-e-3-0-ac-thuisbatterij)
- [Marstek Venus E — jeroen.nl](https://jeroen.nl/energie/opslaan/thuisbatterij/stekkerbatterij/marstek-venus-e) (standby draw ~7 W)
- [Zendure SolarFlow 2400 PRO & AC+ technical deep-dive — Jay's Desk](https://www.jaysdesk.com/en/energie/zendure-2400-pro-ac-plus-review) (RTE ~87–88 %, ~93–94 % per direction, standby < 5 W)

**User measurements**

- [MARSTEK VENUS C/E AC-Speicher — Photovoltaikforum](https://www.photovoltaikforum.com/thread/241171-marstek-venus-c-e-ac-speicher-5-12-kwh-erfahrungen-installation-leistung-im-allt/) — the Venus E charge-efficiency points (64 % @ 100 W, 90 % @ 500 W, 93 % @ ~1500 W, 92 % @ 2000–2200 W)
- [Marstek Venus A im Test — smartzone.de](https://www.smartzone.de/marstek-venus-a-im-test-das-budget-modell-mit-grossartiger-leistung/) — the Venus A full cycle at two discharge powers (2230 Wh in; 1750 Wh out at 200 W, 1550 Wh out at 100 W) plus the 0.1 W standby figure
- [Marstek Venus E 3.0 Roundtrip Effizienz gemessen — Photovoltaikforum](https://www.photovoltaikforum.com/thread/258512-marstek-venus-e-3-0-roundtrip-effizienz-gemessen/)
- [Wirkungsgrad nur 74 % — Photovoltaikforum](https://www.photovoltaikforum.com/thread/261419-wirkungsgrad-nur-74/)
- [Marstek VENUS-E 5.12 kWh Erfahrungen — Akkudoktor Forum](https://akkudoktor.net/t/marstek-venus-e-5-12-kwh-erfahrungen/27846)
