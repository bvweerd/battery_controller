---
name: run-tests
description: Run the full test suite and provide a summary
---

# Run tests

1. `python -m pytest tests/ -v --tb=short`
2. Report how many passed, failed and were skipped.
3. For failures, show only the FAILED and ERROR lines with their traceback, and suggest a fix.
4. For snapshot failures, suggest `--snapshot-update` only if the change was intended.
