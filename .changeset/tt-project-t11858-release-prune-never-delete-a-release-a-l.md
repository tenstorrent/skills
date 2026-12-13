---
"tt-project": patch
---

`tt-project`:

- release prune keeps releases live processes run from and ones replaced within keep_releases_hours; reports a failed delete; says when the setup lock cannot open
- release prune scans only cwd, exe and open files for live processes; validates setup.keep_releases settings; docs
- rename the release setting reader
- release prune reads live processes through lsof where /proc is missing
