---
name: tt-profiler
description: Measure where device time goes on a Tenstorrent part — per-zone kernel timings from the streaming profiler (Blackhole) or, as the fallback, the Device Program Profiler, and host-plus-device traces through Tracy. Use when a kernel or op is slower than expected and you need cycles attributed to named scopes, when you want a profile_log_device.csv read, when you want your own callback on profiler records, or when you need to instrument a kernel with DeviceZoneScopedN.
metadata:
  tier: kernel
  upstream:
    - repo: tenstorrent/tt-metal
      ref: 058b93d450f21b9b86a6ddf58f6f8f2c7744f8f1
      path: docs/source/tt-metalium/tools/device_program_profiler.rst
    - repo: tenstorrent/tt-metal
      ref: 058b93d450f21b9b86a6ddf58f6f8f2c7744f8f1
      path: docs/source/tt-metalium/tools/tracy_profiler.rst
    - repo: tenstorrent/tt-metal
      ref: 058b93d450f21b9b86a6ddf58f6f8f2c7744f8f1
      path: tt_metal/tools/profiler/kernel_profiler.hpp
    - repo: tenstorrent/tt-metal
      ref: 058b93d450f21b9b86a6ddf58f6f8f2c7744f8f1
      path: tt_metal/llrt/rtoptions.cpp
    - repo: tenstorrent/tt-metal
      ref: 8b53dfa87b68638895c1f48ad5eef24f62d54808
      path: tools/tracy/perf_counter_multipass.py
    - repo: tenstorrent/tt-metal
      ref: 8b53dfa87b68638895c1f48ad5eef24f62d54808
      path: tools/tracy/process_ops_logs.py
    - repo: tenstorrent/tt-metal
      ref: 5d54be8805315b56cb7d9f5a5050e86b95d5b74a
      path: tt_metal/tools/profiler/STREAMING_PROFILER_DETAILED.md
    - repo: tenstorrent/tt-metal
      ref: 5d54be8805315b56cb7d9f5a5050e86b95d5b74a
      path: tt_metal/api/tt-metalium/experimental/streaming_profiler.hpp
---

# tt-profiler

Scope-based timing on the device, the same shape as Tracy on the host. Zones are
compiled into the kernel; the runtime reads their timestamps off the device and
writes a CSV, and optionally streams the whole thing — host and device — into
Tracy.

## Which profiler

Use the **streaming profiler** where the checkout has it: Blackhole only. It is
there if either path exists:

```bash
ls tt_metal/api/tt-metalium/experimental/streaming_profiler.hpp \
   tt_metal/tools/profiler/STREAMING_PROFILER.md
```

It drains records continuously, so the device profiler's per-core buffer, its
drain calls and its dropped-marker limit do not apply. The rings are finite: a
full ring stalls the producer (a `PROFILER-STALL` zone), and a host callback
that falls behind drops records, counted by `dropped_bytes()`. Capture runs
continuously across kernel and program boundaries, with records on one host-clock
timeline synced across chips over Ethernet.

```bash
TT_METAL_STREAMING_PROFILER=1 TT_METAL_STREAMING_PROFILER_TRACY=1 ./your_program
TT_METAL_STREAMING_PROFILER=1 TT_METAL_STREAMING_PROFILER_OPS_CSV=ops.csv pytest <test id>
```

Build with `./build_metal.sh` (Tracy is on by default). A plain
`TT_METAL_STREAMING_PROFILER=1` run writes nothing: pick an output (`_OPS_CSV`,
`_ZONE_CSV`, `_TRACY=1` or a host callback). Sink options are in
`references/capture.md`. For op names and a headless Tracy capture, see
`references/op-report.md`. It uses idle Ethernet cores. `python -m tracy` sets
`TT_METAL_DEVICE_PROFILER=1` unless given `--no-device`, and setting both
profilers is a fatal error. Options (including
`_SYNC_EVENTS` and `_SYNC_CHECK`) and the callback API:
[STREAMING_PROFILER_DETAILED.md](https://github.com/tenstorrent/tt-metal/blob/main/tt_metal/tools/profiler/STREAMING_PROFILER_DETAILED.md).

### Host API

Include `<tt-metalium/experimental/streaming_profiler.hpp>`, namespace
`tt::tt_metal::experimental::streaming_profiler`. Register a callback to compute
the numbers you need:

```c++
using namespace tt::tt_metal::experimental::streaming_profiler;
Callback zones = RegisterCallback([](const Batch<Zone>& batch) {
    for (const Zone& z : batch.records<Zone>()) { /* z.core(), z.descriptor() ... */ }
}, "my-tool");
// destroying `zones`, or zones.reset(), unregisters it
```

`Batch<Ts...>` also carries `TimestampedData` (with `payload()`) and `Event`
records, plus `dropped_bytes()` and `stall_count()`. Callbacks must not block
and must not register or unregister callbacks.

### Device markers

After `#include "api/debug/kernel_profiler.hpp"` (one header for both profilers;
the streaming example kernel notes DPRINT cannot share the run):

```c++
DeviceZoneScopedN("NAME");                    // a timed scope
DeviceTimestampedData("NAME", uint64_value);  // a value at a point in time
DeviceRecordEvent("NAME");                    // an event; the name is compile-time
```

Seen on device runs, tested on a 32-chip Blackhole Galaxy (as of 2026-11-20,
check current behaviour):

- **On a full model, profile the steady part of the run and check that every op
  is on every chip before trusting per-op numbers.** The ops CSV can miss
  frames with no sign in its rows; the only sign is
  `[streaming profiler] consumer "ops-csv" missed N bytes of frames` in the log.
  On a full model run (about 37k ops on each of 32 chips) it missed 28 of the
  63 GB captured, all on the first clip: 46% of that clip's ops were missing on
  some or all chips. The steady clip after it was complete on all 32 chips
  (12,576 ops); a 10-op run dropped nothing. So profile only the steady part, or
  run it last; check the log for the warning; and check that every
  `GLOBAL CALL COUNT` in your span appears on every chip before you sum. Whether
  the loss always falls early in a run is not tested.
- The first run recompiles every kernel with `-DPROFILE_STREAMING`; time the second.
- The CSVs are written in one go when the mesh closes, and teardown is a slow
  drain, not a deadlock: 474 s for 63 GB of frames, about 13 s per 1,000 ops on
  32 chips, with the ops CSV at 0 bytes until it ended. A job runner's hang
  timeout must allow for it: two jobs stopped about 5 min after PASSED lost all
  output. Let the process exit by itself, then read the CSV.
- Ops-CSV durations are spans that include waits on other chips, and
  `EXECUTION` 1 rows add to their op (`references/csv-format.md`). Summed per-op
  time still matched a device-bound stage's wall time within 0.5%.
- The steady step time was the same with the profiler on and off (2.25 s).
- Too few idle Ethernet cores for the sync is a `TT_FATAL` at bring-up.
- The zone CSV is about 1,000 rows per op per chip: on a full model write only
  the ops CSV.

Known gaps as of 2026-11-19 (check their current status):

- tt-metal #64832 — the ops and zone CSVs carry per-chip cycles, not synced times.
- tt-metal #64712 — perf-test timing through the streaming profiler; instrumented
  kernels can overflow the kernel-config buffer.
- tt-metal #61277 — on a non-Tracy build, setting `TT_METAL_STREAMING_PROFILER`
  or `TT_METAL_DEVICE_PROFILER` to any value, even `0`, is a `TT_FATAL`.

The **device profiler** below is the fallback: Wormhole, a checkout without the
streaming profiler, or when you need the ops-perf CSV (tt-perf-report, perf
counters, tt-npe), which `python -m tracy -p -r` builds with it. It is built by
default and **off at runtime**, so the overhead only arrives when you ask for it.

## When to invoke

- A kernel or op is slower than expected and you want cycles attributed to named
  scopes rather than to the whole launch.
- You have a `profile_log_device.csv` and need it read.
- You want to instrument a kernel with `DeviceZoneScopedN`.
- You want host and device on one timeline.
- You want your own code to consume profiler records (a callback).

## Surface (device profiler)

```bash
TT_METAL_DEVICE_PROFILER=1 ./build/programming_examples/profiler/test_full_buffer
```

| Variable | Effect |
|---|---|
| `TT_METAL_DEVICE_PROFILER=1` | The whole feature. Nothing is collected without it. |
| `TT_METAL_DEVICE_PROFILER_DISPATCH` | Also profile the dispatch cores. |
| `TT_METAL_PROFILER_MID_RUN_DUMP` | Dump during the run, for long-lived serving jobs. |

Post-processing knobs — `_SUM`, `_ACCUMULATE`, `_SYNC`,
`_DISABLE_DUMP_TO_FILES`, `_DISABLE_PUSH_TO_TRACY`, `_CPP_POST_PROCESS`,
`_TRACE_TRACKING`, `_PROGRAM_SUPPORT_COUNT` — in `references/capture.md`, along
with the Tracy entry points (`python -m tracy`, `tracy-capture`) and long runs,
traced replay and many-chip meshes, where the buffer overflows.

For the workflow question "which op dominates?" the answer is the ranked
`tt-perf-report` on the ops-perf-results CSV that Tracy writes with
`-p -r -v -m pytest`, one folder per run under
`generated/profiler/reports/<timestamp>/`. Recipe, pandas fallback and the
per-RISC bottleneck tags, and profiling a warm forward rather than model load:
`references/op-report.md`. For measured FPU, SFPU and Math utilisation per op
(not the estimated `PM FPU UTIL (%)`): `references/perf-counters.md`. NoC, DRAM
and Ethernet bandwidth columns, which need tt-npe: `references/noc-bandwidth.md`.

In-kernel, after `#include <tools/profiler/kernel_profiler.hpp>` (older checkouts;
current ones use `"api/debug/kernel_profiler.hpp"`):

```c++
void kernel_main() {
    DeviceZoneScopedN("MyCustomZone");
    // measured
}
```

## Force the state

```bash
TT_METAL_DEVICE_PROFILER=1 ./build/programming_examples/profiler/test_full_buffer
```

Its kernel wraps a `nop` loop in `DeviceZoneScopedN("TEST-FULL")`, so the CSV
comes back with a user zone next to the firmware ones.

## Output

`$TT_METAL_HOME/generated/profiler/.logs/profile_log_device.csv` — note
`TT_METAL_HOME`, unlike watcher, DPRINT and Inspector, which follow
`TT_METAL_LOGS_PATH` or the working directory.

Two header lines then one row per zone boundary:

```
ARCH: wormhole_b0, CHIP_FREQ[MHz]: 1000, Max Compute Cores: 64
PCIe slot, core_x, core_y, RISC processor type, timer_id, time[cycles since reset], data, run host ID, trace id, trace id counter, zone name, type, source line, source file, meta data
0,9,9,TRISC_2,27919,64479520316,0,0,,,TEST-FULL,ZONE_START,11,.../full_buffer_compute.cpp,
0,9,9,TRISC_2,27919,64479520541,0,0,,,TEST-FULL,ZONE_END,11,.../full_buffer_compute.cpp,
```

Times are **cycles since reset**, so a duration is the difference between a
matched `ZONE_START` and `ZONE_END`, converted with the `CHIP_FREQ[MHz]` from
line 1. Column meanings and how to pair rows: `references/csv-format.md`.

## Traps

**It cannot share a run with watcher or kernel prints.** All three consume
significant on-chip SRAM and conflict. Upstream is explicit that
`TT_METAL_DPRINT_CORES`, `TT_METAL_WATCHER` and `TT_METAL_DEVICE_PROFILER` must
not be set simultaneously.

**Device profiler: results are read at device close.** Nothing lands until
`CloseDevice`, and past roughly 1000 kernel runs the buffer needs draining sooner —
`detail::ReadDeviceProfilerResults(device)` after the program of interest.

**`DeviceZoneScopedN` costs time.** Timings from heavily annotated code include
the annotation overhead. Instrument selectively, and do not compare an annotated
run against an unannotated one.

**The doc's CSV header is out of date.** It shows `stat value, Run ID, zone name,
zone phase` and phases of `begin`/`end`. The current file has 15 columns and the
phase column is `type`, with `ZONE_START` / `ZONE_END`. Parse the header row
rather than assuming positions.

**Volume.** `test_full_buffer` alone produces over 1.6 million rows. Filter by
zone name and core before reading, and never open it whole in an agent context.
