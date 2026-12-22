#!/usr/bin/env python3
"""Freeze the plans of optimizer.py as they were before the storage tax credit.

The fixture was written with the optimizer of commit 29bda71, the last one
without the credit. Only run this again when the algorithm changes on purpose.
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

FIXTURE = REPO / "tests" / "fixtures" / "plans_without_credit.json"
FIELDS = (
    "power_schedule_kw",
    "mode_schedule",
    "soc_schedule_kwh",
    "total_cost",
    "baseline_cost",
    "savings",
    "shadow_price_eur_kwh",
    "raw_total_cost",
    "raw_savings",
)


def scenario(seed: int) -> tuple[dict, dict]:
    """Return the battery settings and the optimizer arguments for a seed."""
    rng = random.Random(seed)
    step_h = (0.25, 1.0)[seed % 2]
    n = 40 if step_h == 0.25 else 24
    battery = {
        "capacity_kwh": 5.0,
        "max_charge_power_kw": 2.5,
        "max_discharge_power_kw": 2.0,
        "charge_efficiency_curve": "0:0.88, 2.5:0.95",
        "discharge_efficiency_curve": "0:0.9, 2.0:0.94",
        "pv_dc_coupled": seed % 3 == 0,
        "max_grid_power_kw": 3.0 if seed % 4 == 0 else 0.0,
    }
    prices = [
        0.24 + 0.1 * ((i * step_h) % 12 > 6) + rng.uniform(-0.04, 0.04)
        for i in range(n)
    ]
    arguments = {
        # The battery floor is 0.5 kWh: every fifth scenario starts below it.
        "current_soc_kwh": 0.2 if seed % 5 == 4 else rng.uniform(0.6, 4.4),
        "price_forecast": prices,
        "feed_in_forecast": [p - 0.13 for p in prices],
        "pv_forecast": [max(0.0, rng.uniform(-1.5, 3.0)) for _ in range(n)],
        "consumption_forecast": [rng.uniform(0.2, 1.5) for _ in range(n)],
        "step_durations_hours": [step_h * 0.4] + [step_h] * (n - 1),
        "degradation_cost_per_kwh": rng.uniform(0.0, 0.03),
        "min_price_spread": rng.choice([0.0, 0.02, 0.05]),
        "pv_dc_forecast": [max(0.0, rng.uniform(-1.0, 2.0)) for _ in range(n)]
        if seed % 3 == 0
        else None,
    }
    return battery, arguments


def main() -> None:
    from custom_components.battery_controller.battery_model import BatteryConfig
    from custom_components.battery_controller.optimizer import (
        optimize_battery_schedule,
    )

    plans = []
    for seed in range(12):
        battery, arguments = scenario(seed)
        result = optimize_battery_schedule(BatteryConfig(**battery), **arguments)
        plans.append({field: getattr(result, field) for field in FIELDS})
    with open(FIXTURE, "w", encoding="utf-8", newline="\n") as f:
        json.dump(plans, f, indent=1)
        f.write("\n")


if __name__ == "__main__":
    main()
