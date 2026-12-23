# Battery Controller

**Home battery cost optimization for Home Assistant**

<!-- ha-marketplace:exclude-start -->
[![GitHub Release](https://img.shields.io/github/release/bvweerd/battery_controller.svg?style=flat-square)](https://github.com/bvweerd/battery_controller/releases)
[![License](https://img.shields.io/github/license/bvweerd/battery_controller.svg?style=flat-square)](LICENSE)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-orange.svg?style=flat-square)](https://www.home-assistant.io/blog/2026/11/04/release-202611/)
<!-- ha-marketplace:exclude-end -->

Battery Controller works out when your home battery should charge and discharge to keep your
electricity bill as low as possible. It plans up to 36 hours ahead with dynamic programming,
from electricity prices, PV and consumption forecasts, and the losses and wear of your battery.

It works with any battery and inverter: it reads sensors and publishes a setpoint, which **you
connect to your inverter with an automation**.

> **⚠️ For technically experienced users.** You need to set up sensors, efficiency, wear and a
> control mode, and write the automation. A wrong configuration gives poor schedules or no
> control. Limits set in your inverter and BMS remain your protection.

![Dashboard with electricity prices, battery schedule and SoC](docs/assets/battery-with-prediction.png)

## Features

- **Price arbitrage** that accounts for losses and battery wear
- **Self-consumption** of PV, with real-time zero-grid control
- **Five control modes**: zero-grid, follow schedule, hybrid, hybrid+ and manual
- **Several batteries and PV arrays**, AC- or DC-coupled
- **Prices** from Nordpool, ENTSO-E, OMIE, the
  [Dynamic Energy Contract Calculator](https://github.com/bvweerd/dynamic_energy_contract_calculator)
  or any sensor with a forecast, extended with a model learned from history
- **PV forecast** from open-meteo.com, or from an integration such as
  [Solcast](https://github.com/BJReplay/ha-solcast-solar)
- **Storage tax credit** (Netherlands, from 2027, off by default): plans with the energy tax
  your supplier may leave out on stored grid energy.
  [Your supplier decides](https://bvweerd.github.io/battery_controller/configuration/#storage-tax-credit) whether you get it
- **Suggestions at negative prices**: curtail PV, or use as much power as possible

## Quick start

<!-- ha-marketplace:exclude-start -->
**Install** via Settings → Marketplace → **Battery Controller** (Home Assistant 2026.11+), or
via HACS on older versions, followed by a restart.

<!-- ha-marketplace:exclude-end -->
1. **[Check your sensors](https://bvweerd.github.io/battery_controller/installation/).** The price sensor needs
   a forecast, energy sensors need `state_class: total_increasing`.
2. **Add the integration**: Settings → Devices & Services → Add Integration.
3. **Add your hardware** as subentries: at least one battery, and a PV array per roof
   orientation.
4. **[Connect your inverter](https://bvweerd.github.io/battery_controller/inverter-control/)** with the
   blueprint: pick the **Battery Setpoint** sensor and the actions of your inverter.

Give it [2–4 weeks](https://bvweerd.github.io/battery_controller/how-it-works/#learning-period-give-the-optimizer-time-to-calibrate)
to learn your consumption and prices.

## Documentation

**[bvweerd.github.io/battery_controller](https://bvweerd.github.io/battery_controller/)**:
[configuration](https://bvweerd.github.io/battery_controller/configuration/) ·
[control modes](https://bvweerd.github.io/battery_controller/control-modes/) ·
[entities](https://bvweerd.github.io/battery_controller/entities/) ·
[how it works](https://bvweerd.github.io/battery_controller/how-it-works/) ·
[algorithm](https://bvweerd.github.io/battery_controller/algorithm/) ·
[efficiency curves](https://bvweerd.github.io/battery_controller/efficiency-curves/) ·
[FAQ](https://bvweerd.github.io/battery_controller/faq/) ·
[troubleshooting](https://bvweerd.github.io/battery_controller/troubleshooting/)

## Diagnostics analyzer

**[Open the analyzer](https://bvweerd.github.io/battery_controller/analyzer/)** and load your diagnostics
file (Settings → Devices & Services → Battery Controller → three-dot menu → Download
diagnostics). It explains every decision for your own setup. It runs in your browser and
uploads nothing.

[![Screenshot of the analyzer](docs/assets/analyzer.png)](https://bvweerd.github.io/battery_controller/analyzer/)

## Contributing

The documentation in [`docs/`](docs/) is published on every push to `dev`. Preview it with
`pip install -r requirements-docs.txt` and `mkdocs serve`. The analyzer is a static app in
[`docs/analyzer/`](docs/analyzer/), tested with `npm test`.

## License

See [LICENSE](LICENSE).
