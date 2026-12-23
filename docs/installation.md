# Installation

## Prerequisites

- **Home Assistant 2026.2 or later**. From 2026.11 the built-in **Marketplace** replaces
  [HACS](https://hacs.xyz/).
- An electricity price sensor with forecast attributes, such as Nordpool, ENTSO-E or the
  [Dynamic Energy Contract Calculator](https://github.com/bvweerd/dynamic_energy_contract_calculator).
- A battery SoC sensor from your inverter integration.

Most "it does not work" reports come from a price sensor without a forecast, or an energy
sensor with the wrong `state_class`. Check both first.

---

## Verifying your price sensor

Open **Developer Tools → States**, find the sensor, and check that its attributes contain a
list of future prices in one of these formats:

=== "Nordpool / ENTSO-E"

    ```yaml
    raw_today:
      - start: "2026-03-16T00:00:00+01:00"
        end:   "2026-03-16T01:00:00+01:00"
        value: 0.1234
    raw_tomorrow:
      - start: "2026-03-17T00:00:00+01:00"
        value: 0.2345
    ```

=== "Generic forecast list"

    ```yaml
    forecast:
      - datetime: "2026-03-16T12:00:00+00:00"
        price: 0.1580
      - datetime: "2026-03-16T13:00:00+00:00"
        price: 0.2210
    ```

=== "Dynamic Energy Contract Calculator"

    `prices_today` and `prices_tomorrow` as lists of numbers, one per hour, or a combined
    `price_forecast` list.

=== "OMIE (Spain/Portugal)"

    From the [OMIE integration](https://github.com/luuuis/hass_omie), hourly or per quarter
    hour:

    ```yaml
    today_hours:
      "2026-03-16T00:00:00+00:00": 96.9
      "2026-03-16T01:00:00+00:00": 85.2
    tomorrow_hours: null   # published around 13:30 CET
    ```

Prices in €/MWh are converted, based on the unit of the sensor. A sensor with the unit of
something else, such as a gas price in €/m³, is refused.

!!! failure "A price sensor without a forecast will not work"
    The optimizer then sees a flat price and has nothing to trade on. Use another sensor, or
    put the Dynamic Energy Contract Calculator on top of it.

---

## Verifying your consumption sensors

The consumption forecast is learned from the long-term statistics of your
[kWh meters](configuration.md#household-load). Each needs:

| Attribute | Required value |
|-----------|----------------|
| `state_class` | `total_increasing` (or `total`) |
| `device_class` | `energy` |
| `unit_of_measurement` | `kWh` |

!!! danger "A `state_class` of `measurement` is the most common mistake"
    It gives averages instead of sums, so nothing can be learned, and the integration falls
    back to a built-in pattern. This happens easily with template or Riemann-sum helpers. For
    a *price* sensor, `measurement` is correct.

**To check:** open **Developer Tools → Statistics** and search for the sensor. It must be
listed without an issue.

The learner reads the past 14 days from the recorder, so a sensor with history works at once.
Until then a built-in pattern of about 3500 kWh a year is used.

---

## Installing the integration

=== "Marketplace (2026.11+)"

    1. Open **Settings → Marketplace**.
    2. Search for **Battery Controller** and select **Install**.

    A first install needs no restart; updates do, and a repair offers it. An earlier HACS
    installation is migrated automatically.

=== "HACS (2026.10 and older)"

    1. Open **HACS → Integrations**.
    2. Search for **Battery Controller** and download it.
    3. Restart Home Assistant.

=== "Manual"

    1. Copy `custom_components/battery_controller` to your `custom_components` directory.
    2. Restart Home Assistant.

---

## Setup

1. **Settings → Devices & Services → Add Integration → Battery Controller**.
2. Open the integration and add a **Battery** subentry for each battery. At least one is
   required.
3. Add a **PV Array** subentry for each roof orientation.
4. [Connect your inverter](inverter-control.md) with an automation.

The [configuration reference](configuration.md) explains every field.

---

## Removal

1. Open **Settings → Devices & Services → Battery Controller**.
2. Select **Delete** in the three-dot menu and confirm. This removes the integration with its
   subentries and entities, and what it learned about your batteries and PV.
3. Restart Home Assistant.

Entities that remain can be deleted under **Settings → Devices & Services → Entities**: filter
by `battery_controller`. Disable your inverter automation too, and return the inverter to its
automatic mode.
