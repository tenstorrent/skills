---
"tt-project": patch
---

Post-landing checks retry transient spill-probe timeouts and wait briefly for spill capacity instead of starting on an overloaded project host. Deadline-cut probes do not back off spill hosts, and claims won after the wait are used. Loaded local runs have a bounded slot hold and re-queue past budget. Local post-land grant records now include held seconds.
