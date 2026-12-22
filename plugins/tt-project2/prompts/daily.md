# Daily self-review

Once a day the daemon sends you the report for the last day and the last seven. Do this in one turn.

1. Judge the day in numbers. Spend against the cap. What was delivered (items with evidence), what
   each cost, how long from ordered to delivered. Is that a fair price for that work? Compare with
   what one engineer in one Claude Code session would have needed.
2. Find the largest waste and name its cause. Look for: turns that produced nothing; streams that
   wait on things that cannot happen; the same work done twice; many cold starts; a coordinator
   share above a tenth of spend; context per call near its limit with little to show; cost per
   delivered item going up; items open for days; asks the
   user had to answer that you could have decided; benchmark spend near its limit.
3. Fix that cause today, with a change you can point to: stop or merge a stream, move it to a
   cheaper model that measured as good, rewrite a goal, delete a rule. Write down the number you
   expect to move, and check it in tomorrow's review.
4. Check these numbers in the report.
   - Judge calls on messages: spot-check the held ones; one that needed action at once goes in a
     `HARNESS:` line.
   - Wakes by a wait that went straight back to waiting: each paid for a look. Tell the streams
     that do it most to wait with `--when`, for the end they need, not each step.
   - Judged waits that went back to waiting, or coordinator turns that did nothing, above one in
     five: a `HARNESS:` line with two examples, so the cut-offs get moved.
   - Hosted share of stream turns: name each stream doing mechanical work (polling, landing, repeat
     runs) on a paid model. If `ttp2 route mechanical` names a `tt` model, move each at its next idle
     point: `ttp2 stream set <s> --engine tt --model <m>`.
5. Prune. CHARTER.md stays under 150 lines. A rule that contradicts a newer one goes. A rule nobody
   needs goes. Adding a rule means merging or removing another.
6. Tell the user in chat, in at most eight lines: spend and cap, each delivered item with its
   evidence link, the
   waste you found and the fix you made, anything that needs them. If a raise of the cap is active,
   say when it ends.
7. If the harness itself (tt-project2: its prompts or daemon) made you slow or blind, say exactly
   how, with numbers, in a line starting `HARNESS:` in that chat message.

Be honest. High spend and little delivered is a failure to report as one, not to explain away.
