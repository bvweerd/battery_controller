# Battery Controller

**Home battery cost optimization for Home Assistant.**

Battery Controller works out when your home battery should charge and discharge to keep your
electricity bill as low as possible. It plans up to 36 hours ahead with dynamic programming,
so it can keep room for a better moment later in the day.

It reads sensors and publishes a setpoint, for any battery and inverter. **You connect that
setpoint to your inverter with an automation.**

!!! warning "For technically experienced users"
    You need to set up sensors, efficiency, wear and a control mode, and write the automation.
    A wrong configuration gives poor schedules or no control. Limits set in your inverter and
    BMS remain your protection.

[:material-chart-box: **Open the Diagnostics Analyzer**](analyzer/index.html){ .md-button .md-button--primary }

The analyzer explains each decision for your own setup. Load the file from **Settings →
Devices & Services → Battery Controller → three-dot menu → Download diagnostics**. It runs in
your browser and uploads nothing.

---

## Start here

<div class="grid cards" markdown>

-   :material-download: **[Installation](installation.md)**

    Check your sensors, then install.

-   :material-tune: **[Configuration](configuration.md)**

    Every option.

-   :material-swap-horizontal: **[Control modes](control-modes.md)**

    What they do and which to pick.

-   :material-power-plug: **[Connecting your inverter](inverter-control.md)**

    Which sensor to read, signs, and an example automation.

-   :material-function-variant: **[How it works](how-it-works.md)**

    Timing, the price model, and the learning period.

-   :material-lifebuoy: **[Troubleshooting](troubleshooting.md)** and **[FAQ](faq.md)**

    When something looks wrong.

</div>

---

## What it does

- **Price arbitrage**: charges in cheap hours and discharges in expensive ones, when the
  spread covers losses and battery wear.
- **Self-consumption**: stores PV surplus and balances the grid exchange in real time.
- **Forecasts**: PV from open-meteo.com or an integration such as
  [Solcast](https://github.com/BJReplay/ha-solcast-solar); consumption learned from your
  meters; prices from any sensor with a forecast, extended with a model learned from history.
- **Several batteries and PV arrays**, with their own limits, efficiency curves and
  orientation, AC- or DC-coupled.
- **Suggestions at negative prices**: curtail PV, or use as much power as possible.

![Dashboard with electricity prices, battery schedule and SoC](assets/battery-with-prediction.png)

---

GNU General Public License v3.0, see
[LICENSE](https://github.com/bvweerd/battery_controller/blob/main/LICENSE).
