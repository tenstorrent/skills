---
"tt-project": patch
---

`tt-project`:

- Loaded-settings readback: ttp deployed --needs and hand-off needs_settings compare what a change needs with what each project has loaded (inert, mismatch, duplicates)
- settingsreadback: reuse claimcheck's dotted setting lookup
- settingsreadback: false mark first, registered inert keys, schedule duplicates, config read as the daemon reads it; guide
- settingsreadback: needs_settings hand-off line in the code prompt, with its cap room
- tests: supersededchecks_cases keeps its own stub-sleep name (it clashed with checkcap_cases and failed the case-file collision test)
- settingsreadback: a repeated name in schedules.json reads as a rejected file; docstring and cap comment fixes
