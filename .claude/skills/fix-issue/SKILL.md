---
name: fix-issue
description: Fetch a GitHub issue, analyze it, fix it, and open a PR
---

# Fix issue #<number>

1. `gh issue view <number> --json title,body,labels,comments`
2. Reproduce it with a failing test, then fix it.
3. Follow "After every code change" and "Pull requests" in `CLAUDE.md`.
4. Commit: `fix: resolves #<number> - <short description>`
5. `gh pr create --base dev --title "fix: #<number> <title>" --body "Fixes #<number>"`
