---
"tt-project": patch
---

A checks spill wait raises one coordinator item for each cause: the project host's hold reason plus the refusal reasons of the spill hosts. Other runs that wait for the same cause join that item instead of waking the coordinator again. The item retires when the last waiting run starts or ends. A daemon mute keeps the item silent while the mute holds, and the mute's escalation still applies.

When the spill wrapper is missing on every spill host, one wrapper-setting event is raised for each checks config and reason, even while each host has its own missing-wrapper fact. A spill host that is not in `ttp machines` now also gets that fact.
