# Control modes

The control mode decides what the setpoint follows: the schedule, the live grid meter, or
both. Set it with the **Control Mode** select entity. The default is Hybrid.

| Mode | Follows the schedule | Reacts to the meter | Use when |
|------|----------------------|---------------------|----------|
| `zero_grid` | no | yes | You only want self-consumption, no arbitrage |
| `follow_schedule` | exactly | no | You want a predictable setpoint |
| `hybrid` | for arbitrage | for self-consumption | **Recommended**: robust against forecast errors |
| `hybrid_plus` | for arbitrage | when storing pays more than exporting | As Hybrid, but surplus may be exported when that is worth more |
| `manual` | no | no | Testing, or control by your own logic |

---

## Zero Grid

The setpoint follows the measured grid power, every **Zero-grid update interval**. The
optimizer still publishes its schedule, but it is not used.

**This needs the grid power sensors (W).** Without them there is no real-time loop, and this mode
publishes 0 W.

Each tick corrects half of the remaining error:

```
target = last_target − 0.5 × (grid_power − offset)
```

The **Zero Grid Offset** is 0 W by default. Set it to 50 W to aim for a small import, or to
−50 W for a small export. In the hybrid modes it applies
when the plan leaves the battery free, not when the battery only stores surplus during a hold.
The battery does what the offset asks: at 50 W it charges from the grid when the house draws less.

A step in load is compensated to within 5 % after about 4 ticks (40 s by default). With a full
correction, one tick of delay in the meter or inverter made the loop swing forever between 0
and −4 kW on a steady 2 kW load. For a faster response, lower the interval.

## Follow Schedule

Executes the schedule exactly. Within a price period an active charge or discharge is kept
(the commitment filter), so the setpoint does not chatter.

!!! warning "No real-time correction"
    This mode executes the planned battery power, whatever the house does. If the forecast is
    wrong, the difference goes through the meter.

    The optimizer prices the net exchange per time step. When import and export have different
    prices, a cloud that passes within a step costs you the difference without the plan
    showing it. This matters most when the planned grid flow is near zero. Hybrid hands those
    periods to zero-grid.

## Hybrid (recommended)

Follows the schedule for arbitrage and uses zero-grid for self-consumption. The exact
conditions are in [the algorithm](algorithm.md#8-shadow-price).

- **Planned idle, with a discharge later in the plan:** the battery does not discharge, but PV
  surplus is stored, even when exporting it would pay more. That costs a little profit, and
  keeps energy available for unexpected consumption.
- **Planned idle, with no discharge later in the plan:** full zero-grid control, so the battery
  also covers the house.
- **Planned discharge:** executed when using the energy now is worth at least what it is worth
  later (the shadow price). Otherwise the battery holds.
- **Planned charge:** follows the PV surplus when that covers most of the plan. Buying the rest
  from the grid happens only when the shadow price justifies it. A cheap hour passes that
  test; a charge planned on sunshine that did not come does not.
- **Negative feed-in price:** a planned charge stays commanded, but not above the surplus
  unless buying pays.

A planned charge, and whether there is surplus during a planned idle, are judged again on every
real-time tick. The decision to discharge and the price check of Hybrid+ only change when the
optimizer runs.

!!! warning "Sensors that the hybrid modes need"
    - **Grid power sensors:** without them zero-grid steps publish 0 W, and only planned charges
      and discharges are executed.
    - **Battery power sensor:** the surplus is calculated as battery − grid. Without this sensor
      the power of the battery itself is taken for house load or surplus, which gives wrong
      decisions.

## Hybrid+

As Hybrid, except for planned idle: the surplus is stored only when that is worth more than
exporting it now. With a sunny, cheap midday ahead, the surplus of the morning is exported and
the battery charges later. With little sun ahead, stored energy is valuable and Hybrid+ does
the same as Hybrid.

## Manual

The setpoint is the number entity **Manual Power Setpoint**: positive discharges, negative
charges. SoC and power limits still apply. The optimizer keeps publishing its plan
for comparison.

---

Next: [connecting your inverter](inverter-control.md).
