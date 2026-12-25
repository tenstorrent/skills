# Daily self-review

Once a day the daemon sends you the report for the last day and the last seven. Do this in one turn.

1. Judge the day in numbers. Spend against the cap. What was delivered (items with evidence), what
   each cost, how long from ordered to delivered. Is that a fair price for that work? Compare with
   what one engineer in one Claude Code session would have needed.
2. Find the largest waste and name its cause. Look for: turns that produced nothing; streams that
   wait on things that cannot happen; the same work done twice; many cold starts; a coordinator
   share above a tenth of spend; cost per delivered item going up; items open for days; asks the
   user had to answer that you could have decided.
3. Fix that cause today, with a change you can point to: stop or merge a stream, rewrite a goal,
   delete a rule. Write down the number you expect to move, and check it in tomorrow's review.
4. Check these numbers in the report.
   - Held judge calls: spot-check them; one that needed action at once goes in a `HARNESS:` line.
   - Waits that woke you for nothing: tell the streams that do it most to wait with `--when`, for
     the end they need, not each step. These, or coordinator turns that did nothing, above one in
     five: a `HARNESS:` line with two examples.
   - A stream that does only mechanical work (polling, landing, repeat runs) on Opus: move it at its
     next idle point to what `ttp2 route mechanical` names.
5. Prune CHARTER.md: what is done, what a newer rule contradicts, what nobody needs.
6. Write the review to `review.md` in your project folder, over the last one, in at most eight
   lines: spend and cap, each delivered item with its evidence link, the waste you found and the fix
   you made. Do not post it. Only what needs the user's own action goes to the chat.
7. If the harness itself (tt-project2: its prompts or daemon) made you slow or blind, say exactly
   how, with numbers, in one line starting `HARNESS:` in that file: tt-project2's owner gets it.

Be honest. High spend and little delivered is a failure to report as one, not to explain away.
