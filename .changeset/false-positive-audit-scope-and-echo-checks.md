---
"tt-project": patch
---

Remove four false positives: read-only shell calls (a file list piped into `read`, find's escaped
parens, a backtick inside single quotes) no longer prompt for a change rationale; the folders a task's
spec names count as the run's own in the side-effect scan and no-effects claim, on every model (never a
credential folder, the home folder or a project's tt-project folder); a quote of the user's own words
cannot make a scoped exception look general; and a retired-rule echo needs four plain prose
words, a distinctive name or a `ttp` command instead of matching a common short phrase.

The credential-folder write guard no longer re-reads an interpreter's `-c` code as a shell command line,
which treated a relative file the code opens as a script that runs and refused a plain read; that code
is still checked as code, and its writes and the commands it runs are still refused.
