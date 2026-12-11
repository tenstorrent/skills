---
"tt-project": patch
---

`tt-project`: spill hosts that all fail their health check behind forwarded loopback routes with a bare `ssh failed`, a connection reset or a broken pipe are the workstation tunnel dropping, so they go out quietly under the one tunnel event and no high config-fault event wakes the coordinator. Hosts with direct routes, and auth or env failures, still raise the config fault.
