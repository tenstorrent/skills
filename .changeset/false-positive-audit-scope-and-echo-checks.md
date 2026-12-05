---
"tt-project": patch
---

Remove four false positives: read-only shell loops no longer prompt for a change rationale; a run's
recorded output folders count as its own in the side-effect scan and no-effects claim; quoted owner
words cannot make a scoped exception look general; and a retired-rule echo needs four plain prose
words, a distinctive name or a `ttp` command instead of matching a common short phrase.

The credential-folder write guard no longer re-reads an interpreter's `-c` code as a shell command line,
which treated a relative file the code opens as a script that runs and refused a plain read; that code
is still checked as code, and its writes and the commands it runs are still refused.
