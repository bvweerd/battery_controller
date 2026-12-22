---
paths:
  - "custom_components/**/*.py"
  - "tests/**/*.py"
---

# Code Style

## Formatter
- `ruff-format` (via pre-commit) — line length 88

## Linter
- `ruff` with `--fix` (via pre-commit)

## Type checking
- `mypy` targeting Python 3.14 (matches the lint job and Home Assistant's floor)
- `ignore_missing_imports = true`; `follow_imports = silent`
- Add type hints to all public functions and method signatures

## HA-specific conventions
- `_LOGGER = logging.getLogger(__name__)` at module level
- `async def` for all I/O-bound operations — no blocking calls in async context
- Entity classes: `_attr_has_entity_name = True`, set `_attr_translation_key`, never `_attr_name` (it overrides the translation)
- Config flow: inherit from `config_entries.ConfigFlow`; options flow from `config_entries.OptionsFlowWithConfigEntry`
- Import `section()` and `SectionConfig` from `homeassistant.data_entry_flow`
- Use `coordinator.data` pattern; raise `UpdateFailed` on errors in `_async_update_data`
