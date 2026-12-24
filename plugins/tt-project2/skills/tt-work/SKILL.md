---
name: tt-work
description: "How to do Tenstorrent device work: get a box (bare metal, IRD reservation or Slurm), work on it over ssh in its own checkout, run device jobs, recover it, and behave on shared machines."
---

# tt-work: Tenstorrent boxes and device work

Read this before you first use a box, a device, Slurm or a broker. Device work happens on the box,
over ssh, in a checkout that lives there; this machine only drives it.

- `box.py` in every page is `~/.tt-project2/lib/current/skills/tt-work/scripts/box.py` (the copy
  `ttp2 install` keeps; else `scripts/box.py` beside this file). `--help` lists each command's flags.
- Site values (aliases, paths, partitions, pools) are in the local site file, never in a repo: `site.md`.
- There is no machine registry. The project's `CHARTER.md` ("Machines") lists the boxes you may use
  and the held ones (why, until when). A change you make to a machine goes there as one line with
  its undo command; undo it when done.

## Route picker

`box.py site check`, then `box.py site show <alias>`: the entry's `route` picks the page.

| You have | Route | Page |
|---|---|---|
| A machine you ssh to and use directly | `bare` | `bare-metal.md` |
| A reservation system with a management host | `ird` | `ird.md` |
| A Slurm cluster | `slurm` | `slurm.md` |
| No entry yet | ask the user for route and aliases, write the entry | `site.md` |
| A fresh box to set up | ask first, then act and check | `new-box.md` |

## Etiquette on shared machines

1. Get a box only through its scheduler or reservation system. Never ssh into a node you hold no
   allocation or reservation for.
2. Never take a node or box that is allocated, drained, reserved, held or down. Never cancel,
   preempt, join or share another user's allocation or job.
3. Reserve or allocate only for the run, release right after, re-reserve when needed. Never
   auto-extend. Hold nothing idle: an editor, tmux or agent session is not use.
4. Before a deploy, restart, test, benchmark, warm-up or reset on a box that may serve live users,
   look at what runs there (processes, the broker's queue, the service's own status) and stay off
   while it is in use. A preemptable job queued through the box's broker is always fine.
5. Never reset, reboot, power-cycle or reload the driver on a box where someone else's job or
   tenant runs: its owner decides. A label, a neighbouring host or a site habit is no hold; real
   use, a lock, a charter hold or a pause is. A test suite can send a real reset: on a host with
   chips run it as `nohw <command>`, and tests that need chips as a broker job.
6. Hold the device only while a command uses it: through the box's broker, else
   `ttp2 lock <alias>-device -- <command>`. Never go around a held lock.
7. Never start a second broker. Never stop, restart, reconfigure or hand-edit the box's broker.
8. Never delete, move or kill another user's files, worktrees or processes, not even to free disk.
9. Sources reach a box only through git: no rsync, scp or sshfs of a source tree.
10. Host key checking stays on. Never copy a private key or a login token, never print a secret
    (`ttp2 secret run <name>=<VAR> -- <command>`), never ask for one in chat.
11. Never edit the user's `~/.ssh/config` yourself: show the lines and ask them to add them.
12. Work in the user's own account, never a shared admin login, never as root.
13. The charter can narrow these rules (which machines, how long); it never widens them.

An act that could seriously hurt someone's interests (their data, a machine they use) needs
`ttp2 ask "<question>" --default "<what I will do>" --harm`. Anything else that needs the user
(a login link, a root step) goes to chat with `ttp2 ask`, and the work goes on elsewhere.

## Pages

| Need | Page |
|---|---|
| The site file: schema, fields, check | `site.md` |
| Aliases, jump hosts, worktrees on the box, detached jobs, `ttp2 wait` | `ssh-workflow.md` |
| A box you use directly, its broker and device lock | `bare-metal.md` |
| Reserve, extend, release and reboot an IRD machine | `ird.md` |
| Slurm: what is free, batch jobs, build once and test in parallel | `slurm.md` |
| Device jobs: broker, time limits, chunks, build stamp, copying | `device-runs.md` |
| Shared network storage that survives a reboot | `storage.md` |
| Blackhole Galaxy: reset, tray drops, tenants, parts and their names | `galaxy.md` |
| Set up a fresh box; the user's own account there | `new-box.md` |
| Agent CLIs, logins, editor extensions, Glean and claude.ai connectors | `agent-clis.md` |
| Benchmarks | `bench.md` |

Build and run recipes for tt-metal are the tt-buddy plugin's (`recipes/`, the `tt-buddy:run`
skill); profiling is the `tt-profiler` skill of tt-debug-tools. When one is not installed, say so;
do not reconstruct it.

## Report

When box work ends or pauses, say: the box's alias (never a raw hostname), the checkout path, the
commit and whether it is pushed, job and reservation ids with start and end, each result's build
stamp, and what still runs or is held on the box ("nothing" only after checking).
