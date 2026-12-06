---
"tt-project": patch
---

The daily review no longer shows two different "guard bounces" numbers. Its per-day GLM line now counts only runs a guard refusal handed back, and calls them "guard hand-backs here" because it covers this project's GLM runs, while the bounce lines cover every project on the host. Plan, Opus check and harness-unavailable stops no longer count. The rollout judges read their own bounce notes and are unchanged.

The echo check treats a backticked short command (such as `make clean`) as a command, not common prose, also when it decides whether a newer user message or memory entry keeps the phrase current.

The GLM guard keeps its redirect for `env -u TTP_RUN_DIR python3 -m pytest`. With the run's identity unset, the run's own test code would act as no run, and the redirect already tells the run the allowed form: the same tests without `env -u`. A read-only line naming the guard's own files with a reader outside the plain-reader list (`sed -n` printing lines, `find` with no action, `sort` with no output option, `git ls-files`), with no output redirection and no `VAR=` prefix, is now redirected with "use cat, head, tail or grep to read the guard files" instead of being handed back as harmful. The plain-reader list is unchanged, and every edit of those files is still refused as harmful.

An action placeholder keeps the case of the words before it (`Task #ACTION0` becomes `Task #12`).

The fix task for a schedule that failed twice says whether it is still running (with its latest result) or switched off. `ttp schedules <p> run <name>` now prints on stderr that it is waiting for the daemon. Before, it printed nothing for up to two minutes until the daemon took the request.

The slop check no longer calls a head duplicate group new when its files are a subset of a base group of the same kind and name.
