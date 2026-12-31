# Battery Controller

Home Assistant custom integration (domain `battery_controller`) that plans home battery
charging and discharging with dynamic programming. It controls real batteries. Design:
`docs/how-it-works.md` and `docs/algorithm.md`.

## Commands
- Install: `pip install -r requirements.txt`
- Tests: `python -m pytest tests/ -v`
- Types: `mypy custom_components/battery_controller/` (strict)
- Lint and format: `pre-commit run --all-files` (ruff, codespell)
- Analyzer: `npm test`
- Docs: `pip install -r requirements-docs.txt`, then `mkdocs build --strict`

## After every code change
1. Run the tests and pre-commit; fix failures before going on.
2. Update `docs/algorithm.md` if the algorithm, efficiency model or DP behaviour changed.
3. Update `simulate/simulate_diagnostics.py` if inputs, outputs or data structures changed.
4. Update `docs/analyzer/index.html` if the simulator UI or displayed parameters changed.

## Pull requests
- **Always run `/code-review` on the diff before opening a PR** and fix the valid findings.
- PRs target `dev`; `dev` goes to `main` in a separate PR.
- The release tag sets the version (`release.yml`); the one in `manifest.json` is a placeholder.

## Three DP implementations, always identical
`optimizer.py` is the source of truth. Mirror every change to these parts in
`docs/analyzer/analyzer.js` and `simulate/simulate_diagnostics.py`:
- SoC transitions (charge, discharge, idle, efficiency split, passive DC PV)
- `calculate_step_cost` (grid cost, degradation, DC PV path, grid cap)
- Action generation (power steps, limits, boundary actions)
- Terminal condition (terminal price, `V[T]`) and the fallback for unreachable states
- Shadow price formula and sign
- Oscillation filter thresholds
- `SOC_RESOLUTION_WH`, `POWER_STEP_W`, `DC_TO_AC_INVERTER_EFFICIENCY`

## Invariants
- **Fail-safe**: a setpoint never outlives what justified it. `_stand_down_reason_for` in
  `optimization_fail_safe.py` is the one place that decides (no SoC for 15 min, expired plan, no
  complete grid reading, paused optimizer); `tests/test_fail_safe.py` covers each case. Never
  invent a reading, and never use a partial grid sum.
- **Sign**: positive is charging inside the code, discharging in the sensors we publish.
- **Feed-in price** is never `None` for the optimizer: it falls back to
  `CONF_FIXED_FEED_IN_PRICE` (€0.04). With `None` the DP uses the buy price and PV decisions go
  wrong.
- **RTE split**: `charge_eff = discharge_eff = sqrt(RTE)`, so that their product is the RTE.
- **Arbitrage hurdle** is in the DP objective: `min_price_spread / 2` per kWh of commanded
  throughput. It is not part of reported costs.
- **Oscillation filter** removes pairs with a spread below
  `(2 × degradation + min_price_spread) / sqrt(RTE)` within `max(2 h, usable_kWh /
  max_discharge_kW)`. The result is only kept when it does not cost money.
- **DC PV** is about 97 % efficient (MPPT only), AC PV about 85 %. Excess DC goes to AC at 96 %.
- **Existing users must keep working**: never change unique IDs, and migrate config entries.

## Home Assistant conventions
- `_attr_has_entity_name = True`. Name entities only through `_attr_translation_key`, never
  `_attr_name`: that overrides the translation (`tests/test_entity_names.py`).
- `strings.json` is a copy of `translations/en.json`; keep `nl.json` in step.
- `section()` and `SectionConfig` come from `homeassistant.data_entry_flow`.
- All I/O is async; no blocking calls in the event loop.
- Raise `UpdateFailed` on errors in `_async_update_data`.
- Options flow: `config_entries.OptionsFlowWithConfigEntry`.
- Type hints on all functions; `_LOGGER = logging.getLogger(__name__)` per module.

## Compaction: always preserve
- Modified files and their key changes
- Test failure messages (full traceback)
- The domain name and the version from `manifest.json`
