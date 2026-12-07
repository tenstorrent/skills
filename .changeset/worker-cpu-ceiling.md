---
"tt-project": patch
---

`tt-project`: worker and reviewer runs, check commands and `ttp detach` jobs can run under a CPU ceiling (`runner.cpu_ceiling_pct`, a share of the cores the daemon may use) in a systemd --user scope of their own with a low CPU weight, inside one shared slice whose quota (account `runner.host_cpu_pct`, default 85) keeps all projects' worker and check CPU under the core count, so one project's test cannot starve every project's daemon and coordinator. The daemon and coordinator stay outside it. Off until the `worker_cpu_ceiling` rollout flag arms a ring or a project sets it. Where no scope can limit CPU, runs and jobs drop to nice 19 and status says "no CPU ceiling" and why. `ttp status`, the run view and the web app show each run's ceiling.
