---
"tt-project": patch
---

config: the bench keys the runtime reads (`bench.server`, `bench.harness_versions`, `bench.daily`, `bench.tool_spill_ab_pct`) are known keys, so `ttp config` sets them instead of refusing them as unknown, and a `bench.tool_spill_ab_pct` outside 0-100 is reported by the config problems walk instead of silently leaving the bench spill off.
