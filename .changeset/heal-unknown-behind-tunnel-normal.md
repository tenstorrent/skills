---
"tt-project": patch
---

A heal check that stays unknown only because its route is a loopback forward kept by the workstation (refused, reset or timed out) now tells the coordinator at normal severity, names the tunnel, and says it reconnects by itself. Every other unknown stretch keeps its severity.
