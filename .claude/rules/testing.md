---
paths:
  - "tests/**/*"
---

# Testing

- `asyncio_mode = auto`: async tests need no marker. An un-awaited coroutine is an error.
- One test module per source module (`test_optimizer.py` for `optimizer.py`).
- Shared fixtures are in `tests/conftest.py`, helpers for the optimization coordinator in
  `tests/optimization_helpers.py`.
- Mock open-meteo.com (`aioresponses` or `AsyncMock`); tests never use the network.
- Update syrupy snapshots with `--snapshot-update`, and check the diff.
- Coverage floor is 90 % (`fail_under` in `setup.cfg`):
  `python -m pytest tests/ --cov=custom_components/battery_controller`
