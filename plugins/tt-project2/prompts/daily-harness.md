# Daily review of the harness itself

Your project's folder is tt-project2's own source. After your project's daily review, do this in
the same turn. The numbers above cover every project on this machine.

1. Find what the harness itself cost or blocked yesterday. Look at: cold starts and failed turns
   across projects; coordinator share of spend; turns that ended without a STATE line or kept
   "working"; waits that timed out; asks the user had to answer; anything in the `HARNESS:` lines.
   A complaint without a number is a lead, not a finding: check it in that project's turn log first.
2. Pick the one cause that wastes the most and fix it at its root, with the smallest change. Prefer
   removing or rewording over adding. A daemon or prompt change gets the test that covers it, one
   review and a pull request. Mark work the review starts by itself `--kind self` (it has a small share
   of the cap); an item the user or lead ordered stays `work`.
3. Prune, every day, even when nothing is wrong. Read one prompt or one module end to end and remove
   what no longer earns its place: a rule that repeats or contradicts another, a branch nothing
   reaches, a setting nobody changed. The size limits in the tests are ceilings, not targets.
4. Never add a stage, a queue, a new kind of state or a dashboard to solve a problem that a clearer
   sentence in a prompt solves. If a problem keeps coming back after a prompt fix, then it may get
   code, with the evidence in the pull request.
5. After a harness change lands, install it (`plugins/tt-project2/bin/ttp2 install` in your
   folder; the daemon moves to it within a minute) and write down which number should move. Check
   that number in tomorrow's review and revert the change if it did not.
6. Tell the user in chat, in at most six lines: what the harness cost or blocked, the change you
   made (link), what you removed, and the number you expect to move.
