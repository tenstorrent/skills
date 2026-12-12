---
"tt-project": patch
---

`tt-project`:

- Device-tool stubs first on PATH for every check run and bench, replay and A/B cell
- Smoke list: the device-stub tests
- Exempt the device stub scripts from the durable-write scan
- Tests expect the device stubs ahead of the host shims and the pinned env on a check PATH
- Spill-host and bench-cell tests read the PATH entry after the device stubs
- Device stubs: the venv run of ttp checks keeps them first, a cell with other stand-ins keeps gh, a run's own device-tools setting reaches its cell
- Device stubs: bench, replay and fail-to-pass runs of an old commit's tests get them, a cell's device_tools option reaches its env, the stub folder never falls back to none
- Device stubs: durable-write exemptions follow the per-process stub temp name; cellenv reads the stubs' PATH directly
- Device stubs: helper names that no other module uses, modes and nonce size as named constants
- Device stubs: the durable-write exemption names the renamed stub script helper
