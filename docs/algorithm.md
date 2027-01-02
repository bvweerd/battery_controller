# Optimization algorithm

How the dynamic programming (DP) engine turns prices and forecasts into a schedule. For
the moving parts around it, see [How it works](how-it-works.md).

The source of truth is `optimizer.py`. `docs/analyzer/analyzer.js` and
`simulate/simulate_diagnostics.py` implement the same algorithm; tests compare them.

```mermaid
flowchart TD
    IN["<b>Inputs</b><br/>prices, PV and consumption forecast,<br/>battery specs, current SoC"] --> DISC
    DISC["<b>Discretize</b><br/>time steps x SoC states x power actions"] --> TERM
    TERM["<b>Terminal condition</b><br/>value of energy left at the horizon"] --> BACK
    BACK["<b>Backward pass</b><br/>V[t][s] = min(step_cost + V[t+1][s'])"] --> FWD
    FWD["<b>Forward pass</b><br/>best action from the real SoC"] --> FILT
    FILT["<b>Filters</b><br/>oscillation, micro-cycles"] --> OUT["<b>Schedule</b>"]
    BACK -.->|"-dV[0]/dSoC"| SHADOW["<b>Shadow price</b>"]

    style BACK fill:#0f766e22,stroke:#0f766e
    style SHADOW fill:#b4530922,stroke:#b45309
```

## 1. Problem

Given the current state of charge (SoC) and forecasts of prices, PV and consumption, which
battery power in each time step minimizes the total cost? Cost is grid import, minus
export revenue, plus battery wear. SoC stays within `[min_soc, max_soc]` and power within
`[-max_discharge, max_charge]`.

| Input | Unit | Notes |
|-------|------|-------|
| `price_forecast[t]`, `feed_in_forecast[t]` | EUR/kWh | Buy and sell price. The feed-in price is never `None`: that would make the DP use the buy price and distort every PV decision, so the coordinator falls back to the fixed feed-in price |
| `pv_forecast[t]`, `pv_dc_forecast[t]` | kW | AC-side and DC-coupled PV |
| `consumption_forecast[t]` | kW | Gross household load |
| `step_durations_hours[t]` | h | One price period; the first step is what is left of the current one |
| `degradation_cost_per_kwh` | EUR/kWh | `degradation_cost_per_cycle / (2 × usable_kwh)`: a cycle is charge plus discharge |
| `min_price_spread` | EUR/kWh | Margin a cycle must earn on top of losses and wear (§4.4) |

Battery parameters are described in the
[configuration reference](configuration.md#battery-subentry).

## 2. State space

### SoC grid

```
soc_res_target    = max(SOC_RESOLUTION_WH, (max_soc_wh - min_soc_wh) / MAX_SOC_STATES)
n_soc_states      = round((max_soc_wh - min_soc_wh) / soc_res_target) + 1
soc_resolution_wh = (max_soc_wh - min_soc_wh) / (n_soc_states - 1)
```

- The base resolution is 10 Wh. `MAX_SOC_STATES` (1000) caps the count, so above 10 kWh of
  usable range the grid gets coarser instead of the solve slower. At the cap a state is
  0.1 % of the usable range, well below SoC sensor accuracy.
- The grid divides the usable range exactly, so the top state is `max_soc` itself.
- SoC limits are rounded to whole Wh, which avoids comparisons such as
  `212.0 < 212.00000000000003`.
- **Starting below `min_soc`** (BMS reserve, raised setting, self-discharge): the grid is
  extended downward so the real SoC is covered. The deficit shares the state budget.
  Discharging to below `min_soc` stays forbidden. Without these states every small charge
  was rounded away and the plan came out idle exactly when the battery needed charging
  (issue #215).

### Power actions

```
power_step_w = max(POWER_STEP_W, soc_resolution_wh / full_step_hours)   # at least 100 W
```

- The minimum step prevents trickle actions at marginal prices. `full_step_hours` is a
  regular step: a shortened first step must not change the grid for the whole horizon.
- Charge actions are tried highest first. The first of equal costs wins, so charging is
  front-loaded.
- **Boundary actions** drain exactly to `min_soc` or fill exactly to `max_soc`, which the
  100 W grid cannot reach. Their power depends on the efficiency at that same power and is
  solved by fixed-point iteration (two passes).

## 3. Efficiency model

Each direction has a curve of AC power (kW) to efficiency, linearly interpolated and flat
outside its range. A scalar is a flat curve. Curves of real systems rise steeply from low
power, because the fixed overhead of the inverter dominates there; see
[Efficiency curves](efficiency-curves.md) for formats, measured curves and the reasoning.

The setpoint is AC power, so losses appear in the SoC transition:

```
charging:    new_soc = soc + P × dt × charge_eff(P)
discharging: new_soc = soc − P × dt / discharge_eff(P)
```

- **DC-coupled PV** takes its own path (`pv_dc_efficiency`, about 0.97, MPPT only). What the
  battery cannot absorb reaches the AC side at 96 %.
- **Representative scalar.** Some places need one number: the oscillation filter and the
  displayed thresholds. It is the mean of the curve at 10 points from 5 to 95 % of nominal
  power, and `RTE = charge_repr × discharge_repr`. The value at zero power is the worst
  point of a realistic curve and overstates thresholds by about 20 %. The hybrid decisions
  use the curve at the power in question instead.
- **Calibration** changes the SoC transition only, never the cost (§9).

**Several batteries** are planned as one. Their curves are combined on the power axis, with
each pack at the power the dispatcher would give it (§10). With pack `w` as the one that
takes the setpoint up to its rating and the others sharing the overflow:

```
p_w = min(P, max_w);   p_i = (P − p_w) × max_i / Σ_{j≠w} max_j
charge:    eff_w(P) = Σ p_i × eff_i(p_i) / P
discharge: eff_w(P) = P / Σ p_i / eff_i(p_i)
```

Which pack that is depends on the SoC at dispatch, so the fleet curve is the mean over all
packs (harmonic when discharging). Where a proportional split loses less, that efficiency is
used.

## 4. Step cost

### 4.1 Battery flows

| Action | Grid side | Battery throughput |
|--------|-----------|--------------------|
| Charge at `P` | draws `P` | `P × dt × charge_eff` stored |
| Discharge at `P` | delivers `P` | `P × dt / discharge_eff` drawn |
| Idle | 0 | 0 |

DC-coupled PV keeps charging the battery during idle and on top of an AC charge. The MPPT
does not follow the setpoint, but the two share the charge rating:

```
headroom_wh       = max(0, max_soc_wh − soc_wh − ac_stored_wh)
charge_budget_wh  = max_charge_power_w × dt − ac_stored_wh
passive_charge_wh = min(pv_dc_w × pv_dc_efficiency × dt, headroom_wh, charge_budget_wh)
```

While discharging, all DC PV goes to the AC side.

### 4.2 Grid exchange

```
net_grid_w = consumption_w − (pv_w + dc_excess_w × 0.96) + battery_w
grid_cost  = net_grid_kwh × buy_price       when importing
           = net_grid_kwh × feed_in_price   when exporting (negative: revenue)
```

### 4.3 Grid connection cap

**Export** is clamped at `max_grid_power_kw`: what cannot be exported is curtailed and earns
nothing.

**Import** is not clamped in the cost. That would make import above the cap free, and the DP
would charge at full power exactly when the cap binds (a 4 kW cap once gave plans of
7.1 kW). The cap limits the actions instead:

```
charge_limit_w = max(0, max_grid_power_w − consumption_w + ac_pv_w)
```

DC-coupled PV is left out of this, because how much of it reaches the AC side depends on the
battery. In real time the setpoint is also limited on the measured grid power; see
[Connecting your inverter](inverter-control.md#grid-connection-cap).

### 4.4 Wear and the arbitrage hurdle

```
step_cost = grid_cost
          + (commanded_kwh + passive_kwh) × degradation_cost_per_kwh
          + commanded_kwh × min_price_spread / 2
```

A full cycle therefore has to earn `2 × degradation + min_price_spread` on top of its
losses. Passive DC charging is exempt from the hurdle, since it is not a decision. Storing
PV surplus is commanded throughput and is not exempt: the setting means "do not cycle below
this margin".

The hurdle steers decisions but is not money. Reported costs and savings leave it out.
It is part of the objective because applying it only afterwards, as a filter, cost 12 to
61 % of the achievable savings on quarter-hourly prices in simulated scenarios.

## 5. Terminal condition

Energy left at the end of the horizon needs a value, or the DP would sell everything in the
last steps:

```
V[T][s]        = −stored_kwh × terminal_price        stored_kwh = (soc − min_soc) / 1000
terminal_price = max(0, min(feed_in[-1], tail_average))
```

`tail_average` is the mean feed-in price over the last 6 hours, clipped at the forecast
median, so a price spike at the edge does not set the value.

- The shadow price of the previous run is deliberately not used here. It is close to
  `√RTE × best price`, which would make discharging at the best hour break even.
- Below `min_soc` the deficit costs more than the most expensive way to store a kWh anywhere
  in the horizon, so the DP refills to `min_soc` when it can, in the cheapest steps:

```
deficit_penalty = 2 × (max(0, highest price) + degradation + hurdle) / min(charge curve) + 0.10
```

## 6. Backward and forward pass

The backward pass runs from the last step to the first and computes the lowest cost from
each state to the end of the horizon:

```python
for t in range(N - 1, -1, -1):
    for s in soc_states:
        for a in actions:
            if a exceeds the power limit at this SoC, or the grid cap: skip
            s2 = transition(s, a, t)
            if s2 is outside the SoC limits: skip
            if a != 0 and s2 rounds to the same state as s: skip
            V[t][s] = min(V[t][s], step_cost(t, s, a) + V[t + 1][s2])
```

- **Power derating** near the SoC limits is part of the skip rule, so the DP plans around it,
  for example by discharging earlier while full power is still available.
- **Actions too small to change the state** are skipped. They would look free.

The forward pass starts at the real, continuous SoC. At each step it evaluates the same
actions again against `V` instead of looking up the action of the nearest state, which keeps
rounding errors from adding up.

The step cost depends on the SoC only through DC PV headroom, so it is cached per action.
That made the solve about 3.4 times faster without changing results
(`tests/test_cross_impl.py` compares with the uncached implementation).

## 7. Filters after the DP

### Oscillation filter

Removes a charge and discharge that follow each other within a window when their spread is
below:

```
(2 × degradation + min_price_spread) / √RTE
```

The window is `max(2 h, usable_kwh / max_discharge_kw)`. A charge on PV surplus is priced at
the feed-in price it gives up. Since the hurdle moved into the objective this is a safety net
that rarely changes anything. **It is only applied when the filtered plan does not cost more
real money than the original**: the filter works with a rough model and the DP with the exact
one.

### Micro-cycle filter

A block of charging or discharging that moves less than `MIN_CYCLE_KWH` (0.2 kWh, measured
in the battery) becomes idle. This is not gated on cost, because the wear per cycle that it
avoids is not in the cost model. It costs around 2 % of the achievable savings on
quarter-hourly prices. Two exceptions:

- a block that starts below `min_soc` is a refill, and stays;
- the first step is judged as if it were a full one, since its length only depends on when
  the optimizer ran.

## 8. Shadow price

The value of one more stored kWh now:

```
λ = −dV[0]/dSoC = (V[0][s−1] − V[0][s+1]) / (2 × ΔSoC_kwh)
```

One-sided at the limits, and only from states at or above `min_soc`. The filters do not
change it. As a rule of thumb, charging pays below `λ × charge_eff` and exporting pays above
`λ / discharge_eff`.

The hybrid modes use λ, at the curve efficiency of the power in question and with 5 %
hysteresis, to check the plan against what is happening. For what this means in use, see
[Control modes](control-modes.md#hybrid-recommended).

| Planned | Executed when | Otherwise |
|---------|---------------|-----------|
| Discharge | `value × discharge_eff ≥ λ`. `value` is the buy price for the part that covers the house, the feed-in price for the exported rest | Hold; capture PV surplus only if `λ × charge_eff ≥ feed_in` |
| Charge | The surplus covers at least about 80 % of the plan: follow the surplus. Or `λ ≥ price / charge_eff + degradation`: follow the plan | Charge on the surplus there is, or hold |
| Charge, feed-in price negative | As planned if the surplus covers it or buying pays | Capped at the surplus |
| Idle | A discharge follows later in the plan: hold, but capture PV surplus. None follows: full zero-grid control | Hybrid+ exports the surplus when `λ × charge_eff < feed_in` |

The surplus is measured as `battery − grid`, which equals `PV − load` whatever the battery is
doing. The meter alone also shows the battery's own action, and decisions based on it locked
themselves in (issue #174). A negative feed-in price keeps a fixed charge command because
zero-grid would stall at 0 W once the PV inverter curtails.

The **Zero Grid Offset** applies in Zero Grid mode, and in the hybrid modes when a planned idle
has no later discharge or the surplus covers a planned charge. In the other zero-grid steps the
plan holds the battery, a trade with the grid was refused, or Hybrid+ found storing not
worthwhile, so those regulate to 0 W. The
offset only steers the real-time loop; the DP does not know it.

**One correction per reading.** Every zero-grid correction takes half of the error off. While the
real-time loop runs, only the loop corrects, and an optimizer run holds the setpoint within the SoC
limits and the grid connection cap. A run does correct at the start, after a missed tick, after
another mode, and when a silent grid sensor makes the loop hold.

**PV Curtailed switch.** For PV inverters that shut down at negative prices: the optimizer
gets a PV forecast of zero, and zero-grid mode follows the schedule instead of the meter.
Meant to be set by an automation that watches the inverter.

## 9. Calibration

### Battery efficiency

Each battery learns, per direction, how much its SoC really changed compared to the plan:

```
planned = Σ setpoint × hours × charge_eff(setpoint)      charging
        = Σ setpoint × hours / discharge_eff(setpoint)   discharging
factor  = measured efficiency / curve efficiency          (below 1.0: worse than the curve)
```

- The sum runs over every setpoint sent to that battery during the price step.
- The correction is the mean of the last 20 samples, limited to 0.5–1.05. Samples outside
  0.5–1.5 are dropped.
- **It only ever makes the plan more careful.** A factor below 0.995 scales the curve for the
  SoC transition; anything above confirms the curve you entered. The cost model keeps the
  original curve, so a slow battery is not also charged as extra cost.
- The measurement is the SoC. The battery's kWh counters sit on the same side of the inverter
  as the setpoint, so their ratio shows whether the battery follows its command
  (`dispatch_fidelity` attribute), not its efficiency.
- No sample is taken on DC-coupled systems, when the plan was not executed, when the battery
  worked in both directions, when a derating threshold was crossed, or when the change is
  small against the resolution of the SoC sensor. The sensor's `last_result` attribute gives
  the reason.
- The DP plans one fleet SoC and gets the capacity-weighted mean of the batteries that have
  measured something.

One direction on its own can mislead: a wrong capacity or a drifting SoC estimate pushes the
two apart. See [Verifying a curve](efficiency-analysis-from-db.md).

### PV forecast

An array with a production counter gets a factor `sum(measured) / sum(forecast)` over its
last 200 samples. Weighting by energy keeps cloudy quarter hours from dominating.

- Samples count between 10 and 90 % of the array's rating: below is noise, above is inverter
  clipping.
- The factor applies from 60 samples, limited to 0.5–1.5. Fewer samples mostly describe the
  weather of one afternoon.
- It corrects a constant error, such as a wrong tilt, soiling or a string that is down. It
  cannot correct shading, which depends on the position of the sun.

## 10. Dividing the setpoint over batteries

```
rel_soc = (soc − min_soc) / (max_soc − min_soc)
gap     = highest rel_soc − lowest rel_soc
```

| Gap | Strategy |
|-----|----------|
| below 0.10 | One battery does the work, unless a proportional split loses less |
| 0.10 or more | Split in proportion to headroom (charging) or energy (discharging) |

One battery at a time avoids running two inverters at low power, where they are least
efficient. Near rated power a split can be better: two Venus A packs at 0.6 kW reach 0.909,
one at 1.2 kW 0.892. The dispatcher compares both from the curves and switches only for a
gain of more than 0.5 % of the setpoint.

| Mode | Battery chosen |
|------|----------------|
| `zero_grid`, `hybrid`, `hybrid_plus` | Closest to 50 % relative SoC: most room in both directions |
| Planned charge | Lowest relative SoC |
| Planned discharge | Highest relative SoC |

It changes battery only when another scores more than 0.05 better. What exceeds the limit of
one battery goes to the others. A battery without a usable SoC gets nothing.

**Derating of a fleet**: the first threshold reached by any battery applies, and the limit
beyond it is the sum of what each battery can still do there.

## 11. Time steps

The price sensor sets the time step: 15, 30 or 60 minutes, detected from the first
timestamps, or 60 without timestamps. The first step covers the rest of the current period.
The horizon is extended to 36 hours with the
[historical price model](how-it-works.md#historical-price-model-pre-day-ahead-fallback).

Forecasts of PV, consumption and feed-in prices are projected on these steps by timestamp,
as a time-weighted mean (`resample_to_steps`). Matching them by index shifted them by up to
45 minutes on hourly prices, because the series start at different moments. The historical
model is anchored to timestamps for the same reason.

A price that is not published is left out together with its period.

## 12. Savings

```
savings = baseline_cost − value of the energy now stored − total_cost
```

The baseline is the same house without a battery: AC surplus is exported, and all DC PV goes
through the inverter at 96 %. `total_cost` is recalculated from the filtered schedule and
includes the terminal value, so an idle plan saves nothing. `raw_total_cost` is the DP value
before the filters; the difference is what the filters cost.

Below `min_soc` the deficit is valued at `terminal_price`. Only the cost check of the
oscillation filter uses `deficit_penalty`, so that it cannot remove a refill.

## 13. Storage tax credit

Only with a [credit set](configuration.md#storage-tax-credit), and only for steps on or after
the start date. Without it nothing in this section runs.

**Ledger.** Per quarter-hour, `min(import, charge)` is grid energy and the rest of the charge
is solar energy. Both mix in the battery, and discharging takes them in proportion. The
measured SoC corrects the amount; energy of unknown origin counts as solar energy, and so does
everything stored before the start date.

**Assumption over the horizon.** The credit of an export depends on earlier charging, but the
state of the DP is the SoC alone. The DP therefore gets a fixed credit per step,
`export_credit[t] = credit × grid share[t]`:

1. Plan without the credit.
2. Plan as if everything in the battery came from the grid.
3. Follow the ledger through that plan, and plan again with the shares it gives.
4. Price every plan with the credit its **own** energy flows earn, plus losses, wear and the
   arbitrage hurdle. Plan 2 or 3 is used only when it beats plan 1; otherwise the schedule is
   that of plan 1.

In the DP the credit is a separate term in the step cost, for battery export only:

```
battery_export = min(net_export, discharge_power)
step_cost     −= battery_export × duration × export_credit[t]
```

**Energy left at the end** can earn the credit later, but only by being discharged:

```
terminal_price = max(terminal_price,
                     η_d × (terminal_price + export_credit[n]) − degradation − hurdle)
```

**Shadow price.** It comes from the solve that made the plan, so it includes the credit
assumed there. Hybrid adds
`export_credit[0]` to the feed-in price when it checks a planned export. Storing PV surplus
uses the lower of the shadow prices with and without the credit, because solar energy never
earns it.
