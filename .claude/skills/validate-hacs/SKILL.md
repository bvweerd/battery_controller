---
name: validate-hacs
description: Validate the HACS integration for compliance
---

# Validate HACS

1. `manifest.json` has domain, name, version, requirements, codeowners, iot_class and
   config_flow. The version is a placeholder; the release tag sets the real one.
2. `hacs.json` has name, homeassistant, zip_release and filename.
3. `strings.json` is an exact copy of `translations/en.json`.
4. `README.md` exists in the repository root.
5. Hassfest and HACS validation run in CI: `gh run list --branch dev`.
6. Report issues and suggest fixes.
