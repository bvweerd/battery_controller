# Connecting your inverter

Battery Controller does not talk to hardware. It publishes a setpoint, and **an automation you
write** turns that into commands for your inverter.

---

## Which sensor to read

Read **Battery Setpoint** (W) on the *Battery Controller* device, in every control mode. With
several batteries, read the *Battery Setpoint* on each battery's own device; the setpoint is
already [divided over them](algorithm.md#10-dividing-the-setpoint-over-batteries).

!!! info "The entity ID depends on the language of Home Assistant"
    In English it is `sensor.battery_controller_battery_setpoint`, and
    `sensor.<battery name>_battery_setpoint` per battery. In Dutch it ends in
    `_batterij_setpoint`. An automation with an ID that does not exist does nothing and gives
    no error. To find yours: **Settings → Devices & Services → Battery Controller**, open the
    device, select the sensor, then the cogwheel. The blueprint below lets you pick it instead.

!!! warning "Do not drive your inverter from `optimal_power`"
    That is the plan, for diagnosis. It differs from the setpoint when a step is held until
    the end of its price period, and when zero-grid control takes over.

---

## Sign conventions

The input and output conventions are **opposite**:

| | Positive means | Negative means |
|---|---|---|
| Sensors **created by** the integration (Battery Setpoint, Total Battery Power, Optimal Power) | discharge | charge |
| The battery power sensor **you configure** | charge | discharge |

If your battery power sensor is positive for discharge, turn on **Invert battery power sign** in
the settings of that battery. Do not also invert it in a template sensor.

With the wrong sign the setpoint can [oscillate](troubleshooting.md#the-mode-oscillates-between-idle-charging-and-zero_grid).
The integration raises a repair issue when a battery keeps moving against its setpoint for five
minutes. It never changes the sign by itself.

!!! tip "How to check you got it right"
    Select `manual` mode and set **Manual Power Setpoint** to −500 W. The battery should
    **charge**. If it discharges, your automation has the sign backwards.

---

## Blueprint

[![Import the blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbvweerd%2Fbattery_controller%2Fblob%2Fdev%2Fblueprints%2Fautomation%2Fcontrol_inverter.yaml)

1. Import the blueprint and create an automation from it.
2. Pick the setpoint sensor.
3. Fill in what your inverter needs to **charge**, **discharge** and **stop**, for example a
   mode and a power. Use `{{ power_w }}` for the power: in W, never negative.
4. Fill in **Setpoint missing** too, usually with the same actions as **Stop**. It runs when the
   sensor has had no value for 5 minutes. Left empty, the inverter then keeps running on its
   last command.

Setpoints up to 50 W count as stop, which keeps the automation from flapping between charging
and discharging. Match it to your **Zero Grid Deadband**.

## Writing the automation yourself

Replace the first entity ID with [your own](#which-sensor-to-read), and the `number.inverter_*`
and `select.inverter_mode` entities with those of your inverter integration.

```yaml
automation:
  - alias: "Battery Controller - Inverter Control"
    triggers:
      - trigger: state
        entity_id: sensor.battery_controller_battery_setpoint
    actions:
      - variables:
          power_w: "{{ trigger.to_state.state | float(0) }}"
      - choose:
          - conditions: "{{ power_w < -50 }}" # Charging
            sequence:
              - action: number.set_value
                target: { entity_id: number.inverter_charge_power }
                data: { value: "{{ power_w | abs }}" }
          - conditions: "{{ power_w > 50 }}" # Discharging
            sequence:
              - action: number.set_value
                target: { entity_id: number.inverter_discharge_power }
                data: { value: "{{ power_w }}" }
        default:
          - action: select.select_option
            target: { entity_id: select.inverter_mode }
            data: { option: "Auto" }
```

- **Keep the `float(0)`.** The setpoint sensor becomes `unavailable` when no setpoint can be
  computed. Without a default the template fails, no command is sent, and the inverter keeps
  running on its last one.
- Some inverters ignore a power setpoint until they are in a manual or forced mode. Set that
  mode in the same branch that writes the power, and return to automatic in `default`.

---

## When the battery is stood down

The integration publishes a setpoint of **0 W** when what it commands can no longer be
justified. The **Optimization Status** sensor gives the reason in its
`stand_down_reason` attribute:

| Reason | What happened | Ends when |
|--------|---------------|-----------|
| `soc_unavailable` | No battery has reported a SoC for 15 minutes, or none has since the start. Applies in every mode, `manual` included. Up to that point the last known SoC is used | A SoC sensor reports |
| `plan_expired` | The planned charge or discharge ended more than 5 minutes ago and no optimizer run replaced it. The run is retried every 5 minutes | A run succeeds |
| `grid_sensors_unavailable` | Zero-grid control has had no complete grid reading for 60 s (or twice the response time, if longer). One missing power sensor makes the reading incomplete | All grid sensors report |
| `optimizer_paused` | **Optimization Enabled** is off while a charge or discharge was planned | The switch is turned on |

A sensor state that is not a number counts as no reading. Without a grid reading the SoC
limits still apply, and `manual` mode keeps working while the optimizer fails.

With several batteries, only the one without a SoC gets 0 W; the others carry on, and the
optimizer plans with their capacity alone.

!!! danger "Give the inverter its own safety net"
    None of this helps when Home Assistant itself stops. If your inverter has a
    communication timeout or watchdog, set it, so that it returns to its automatic mode
    when commands stop coming.

---

## Practical guidance

### Write rate

In the zero-grid and hybrid modes the setpoint can change at every **Zero-grid update interval**
(default 10 s). Many inverters behind Modbus or a cloud API cannot follow that, and some report
a fault. Raise the interval first. The **Zero Grid Deadband** (default 50 W) skips small changes.

### Power limits

Set the maximum powers to what the hardware sustains, not its peak, and fill in the
[derating fields](configuration.md#soc-dependent-power-derating) if it slows down near the SoC
limits. Otherwise the plan counts on power that never comes.

### Grid connection cap

Set **Max grid connection power** if your connection is limited, by a small fuse or by a tariff
with a capacity component. The optimizer plans within it, and with grid power sensors the
setpoint is also trimmed when the house draws more than forecast. That takes a few updates
(20–60 s by default), so leave a margin below the fuse rating.

It only limits the battery. It does not discharge to shave a peak of the house itself, and it
does not replace a fuse.

---

## Sharing a working configuration

There are no recipes per brand here, because entity names differ per integration and firmware.
If you have a working automation, please
[open an issue or pull request](https://github.com/bvweerd/battery_controller/issues) with the
inverter model and HA integration, the entities you write to and their units, whether a mode
change is needed first, the update interval that proved stable, and the sign convention of the
inverter.
