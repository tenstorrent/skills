---
name: device-jobs
description: "Checks a QB2 host before device work (firmware, free RAM, disk, Slurm allocation, other users of the boards) and runs device jobs safely: one at a time (importing ttnn opens the boards), timeout and hang watchdog, tt-smi reset only after an unclean exit, a frozen snapshot for validations. Use before the first device job, when a job hangs or the boards are busy, and whenever a subagent may import ttnn."
---

# Device jobs

## Host check (before the first device job, and before moving or rebooting)
- Board firmware: `cat /sys/class/tenstorrent/*/tt_fw_bundle_ver`.
- Free host RAM (`/proc/meminfo`): the board driver takes RAM over time and it shows in no process; a reboot frees
  it. Free disk (`df`); keep weights and caches on local disk, not on NFS or a quota-limited home.
- Slurm node? Work only inside an allocation (`scontrol`); a reboot ends it.
- An out-of-memory guard may kill big jobs and terminals when host RAM runs out, your own session included. Leave
  headroom.
- Anyone else on the boards: `lsof /dev/tenstorrent/*`. A process you did not start is never killed.

## Running jobs
- One device job at a time; two processes opening the boards hang them. Importing ttnn or converting weights to
  block-float on the host also opens the devices, so those go through the same queue.
- A timeout per job and a hang watchdog: no progress for N minutes → triage dump (`tt-triage`), kill, reset.
- `tt-smi -r` only after an unclean exit (signal, timeout, TT_THROW/TT_FATAL) or when the set of chips changes; a
  clean exit needs no reset. After a reset, wait 60 s before opening the device.
- The two chips of a p300c card share a reset: reset the card or the whole board, not one chip. `tt-smi -r` inherits
  `TT_VISIBLE_DEVICES`, so from a chip-scoped shell a "whole-board" reset touches only that chip.
- At the end of a job no process of yours still holds the boards (`lsof /dev/tenstorrent/*` empty).
- When disk runs low, clean only your own files; never the tt-metal kernel cache, weights or HF caches.
- A subagent's prompt cache lasts 5 minutes: after a longer pause its next call rewrites its whole context, about 20×
  the cost of a normal call. A quiet foreground wait that returns every few minutes keeps it warm.

## Worth building early
- A job runner: lock, per-job timeout, hang watchdog, reset on unclean exit, the 60 s wait, a log line per job
  (command, start, end, return code) for the hours record.
- A frozen snapshot to run validations from: a per-commit copy of the checkout (the model folder and any changed op
  exported from git at that commit), so edits in the working tree cannot reach a running job.
