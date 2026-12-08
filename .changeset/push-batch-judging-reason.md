---
"tt-project": patch
---

A push or express batch that does not judge a failed check's failing tests now says why in one batch log line: the check runs on a remote host, is not one pytest run, sets its own pytest options, did not exit 1, stopped early, lists its failing tests incompletely or names too many. A check that sets its own PYTHONPATH is now judged like any other, in the batch and in `ttp checks`, since its reruns still load the select plugin; only resuming a cut-short run still needs the harness's own PYTHONPATH.
