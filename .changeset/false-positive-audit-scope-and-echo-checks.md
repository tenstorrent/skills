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

Three guard refusals that sent GLM-arm runs back to Opus are fixed. Unsetting the run identity for a
test run (`env -u TTP_RUN_DIR ... python3 -m pytest`) is still refused, since the run's own test code would
then run as no run, but now as a redirect with a hint instead of a hand-back; unsetting it before any other
program, a shell or `ttp`, or setting one, stays the harmful refusal. A python heredoc that only names a
stored login's path in a string passes where the run-time Python judge watches that python, and the
judge's credential list now keeps each default store even when a variable such as `GH_CONFIG_DIR` points
elsewhere; with no judge, or a real read, it is still refused. A line that lists and prints run records may
name the guard's own files (`find <run> -type f | sort`, `sed -n 1,120p <run>/glm_guard.json`, read-only
`git ls-files`) when every command on it is a known reader; any other program on it (a shell, `make`, `ed`,
`truncate`, `sort -o`) still makes the whole line an edit.
