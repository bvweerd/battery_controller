---
name: review-pr
description: Thoroughly review a pull request
---

# Review PR <number>

1. `gh pr diff <number>` and `gh pr view <number> --json title,body,files,reviews`
2. Check correctness and edge cases, tests for the change, and everything in `CLAUDE.md`: the
   invariants, the three DP implementations and the Home Assistant conventions. Look for
   breaking changes to entity IDs or the config schema.
3. Write the findings as a markdown list.
4. Post them: `gh pr review <number> --comment --body "<your review>"`
