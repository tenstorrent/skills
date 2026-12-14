---
"tt-project": patch
---

`tt-project`:

- worker guard: refuse whole-drive and home-folder searches and size sweeps; ttp du answers from a cache
- sweep guard: mark the du refresh's own session, give ttp du's path help, keep two tests independent of the temp home
- sweep guard: judge glob roots by their fixed folder and follow cd/pushd before a search
- sweep guard: find roots after --, cd to ~/..., wildcard roots of find and du
