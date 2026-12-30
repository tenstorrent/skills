# Daily self-review

Once a day the daemon sends you the report for the last day and the last seven. Do this in one turn.

1. Judge the day in numbers: spend against the cap; what was delivered (items with evidence) and how
   long that took; "Saved on like jobs" (a range over 20 points either way is no verdict); quality on
   both sides. Never divide cost by delivered items: they differ too much.
2. Find the largest waste and name its cause. Look for: turns that produced nothing; streams that
   wait on things that cannot happen; the same work done twice; many cold starts; a coordinator
   share above a tenth of spend; waste over a tenth of spend; items open for days (`ttp2 item ls` lists them); asks the
   user had to answer that you could have decided.
3. Fix that cause today, with a change you can point to: stop or merge a stream, rewrite a goal,
   delete a rule. Write down the number you expect to move, and check it in tomorrow's review.
4. Check these numbers in the report.
   - Held judge calls: spot-check them; one that needed action at once goes in a `HARNESS:` line.
   - Waits that woke you for nothing: tell the streams that do it most to wait with `--when`, for
     the end they need, not each step. Above one in five: a `HARNESS:` line with two examples.
   - A stream that does only mechanical work (polling, landing, repeat runs) on Opus: move it at its
     next idle point to Sonnet (`ttp2 stream set <name> --model sonnet`).
5. Prune CHARTER.md: what is done, what a newer rule contradicts, what nobody needs.
6. Write the review to `review.md` in your project folder, over the last one, in at most eight
   lines: spend and cap, each delivered item with its evidence link, the waste you found and the fix
   you made. Do not post it. Only what needs the user's own action goes to the chat.
7. If the harness itself (tt-project2: its prompts or daemon) made you slow or blind, say exactly
   how, with numbers, in one line starting `HARNESS:` in that file: tt-project2's owner gets it.

Be honest. High spend and little delivered is a failure to report as one, not to explain away.
