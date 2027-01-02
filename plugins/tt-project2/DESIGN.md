# tt-project2: design

## Why a second harness

tt-project (the first one) was measured on one deployment over 16 days and five projects:

| Finding | Number |
|---|---|
| Spend through the harness | $57k; days up to $7k |
| Worker runs that started a new session | over 97% (1,511 of 1,514 in one project) |
| Context re-read per worker run | 2.7 million cached tokens; cache writes were 37 to 46% of cost |
| Coordinator turns | about 720 a day, a fifth of all spend, mostly on its own bookkeeping events |
| "Done" tasks in a week against changes that landed | 3,209 against 182 |
| Size | 300,000 lines of Python, a 68 KB coordinator prompt, a 24 KB worker prompt |

One engineer in one Claude Code session did the same kind of work about ten times faster. The
difference was not the model. It was that the session kept its context, and nothing stood between
it and the work: no task queue, no review stage, no test stage, no landing queue, no prompt built
fresh for every step.

So tt-project2 is that session, kept alive. Everything else is as small as it can be.

## Principles

1. **The session is the memory.** A coordinator and each work stream is one persistent Claude Code
   or Codex session. Every turn resumes it. Nothing is rebuilt from state files, and follow-up
   work goes to the session that already knows the area. Context is not free: every model call
   re-reads the whole session, so cost per call grows with its size, and a session left to itself
   can grow to a million tokens. A Claude session therefore compacts at a set size (`context` in
   models.json: 200k, which compacts near 165k; replay of 28,700 calls of 12-23..28: flat between 165k
   and 240k, and 150k cost coordinators $7 a day more in rewritten context). Turns of one session come minutes
   apart, so a turn asks for the one-hour prompt cache: with the five-minute one almost every turn
   would write its whole context again. A write costs 40 times a read, so an idle Claude session of 30k
   tokens or more in a project with open items gets a no-op 55 minutes after its last model call, at most 24 in a row (22 hours): the
   turn's own command with one step, every tool refused and nothing saved, so it reads the context and
   the cache lasts another hour. It is no turn: it wakes nobody and changes no state. Measured
   12-22..24, 48.5 hours at four in a row: 138 cold starts
   avoided ($113), 380 no-ops ($9); of the 34 still cold 22 were idle past the fourth ($17). Replay of
   434 idle gaps of 6 days: at most 4 nets $260, 8 $282, 16 $303, 24 $306, 48 $302. Compacting such a
   session before it cools costs a call and still leaves about 50k tokens to write; eight more no-ops
   cost $0.20. The daily report shows the turns that started after the cache ran out, so both are
   tuned from measurements.
   A session gets its role's rules once, when it starts: a resumed Claude Code session keeps the
   system prompt it began with (measured). So when a rules file changes, each running session's
   next turn opens with a line telling it to read the file again.
2. **The loop is model-free.** The daemon holds no model. It starts turns, keeps clocks and reads
   exit codes. A wait costs nothing. The coordinator is woken only by the user, by a stream that is
   done, blocked or spinning, by a stream's ask, by open work that nobody moves or by the daily
   review.
3. **Never block on the user.** Projects decide engineering choices themselves; a stream's question
   goes to its coordinator. The user is asked only when a step could hurt people or they kept the
   call for themselves; such a question waits and is shown again in full once a day. The CLI's own question dialog is switched off,
   because a dialog cannot be unblocked afterwards.
4. **There is always a cap.** One daily cap per machine, across all projects. It counts every Claude Code
   session on the machine (ttp2 turns, old-harness projects, the user's chats), priced from their logs,
   or ttp2's own ledger when that is more. A raise ends by itself. Agents cannot change it, nor put a
   stream on Fable without the user's order (`--ordered`). Every change is written to chat.
5. **Quality without stages.** A stream runs only the tests that cover its change, the wider suite
   once before human review, and exactly one review just before the PR is reported ready. The PR stays draft: only the user
   takes it out of draft, asks for reviewers or merges (the gh shim refuses those from agents). Nobody calls a PR ready before it is: see Ready PRs.
6. **Measured routing.** A stream runs on the default of its class: hard work (research, optimize,
   planning, hard code) on Opus (user, 12-22), mechanical work on Sonnet. No stream runs on a hosted
   model; those take plain work (`ttp2 do`, the first look at a wake): the fastest one that fails at
   most `margin` of a valid benchmark's cases for plain work (class `mechanical`). With no valid row
   none does, so an unmeasured model never gets work by accident. A row counts only with at least
   `min_n` cases known to be solvable: the model whose own past work produced them (the origin)
   passes at least `origin_min` of them on the same set. A set its own origin fails measures the cases or the
   grader, not the models. A row set aside by hand (`aside`) stays out, and hosted models in `tt.reserved` (kept
   for other people's work) get no work or benchmark arm of ours.
   A hosted call that fails (404, 5xx, timeout, empty or broken answer) goes at once to the next
   model, inside the call: those with a valid row for plain work within `margin` of all it passes,
   fastest first, whose window holds the conversation. A 429 "server is full" passes within seconds
   (12-28: never longer than 12 s): the same model is asked for about 20 s, then the next; when all
   are full, the call waits up to 5 minutes, and a full model is not taken out. A 404
   takes a model out for 10 minutes, a used-up quota till the hour's end, and 10 minutes also 3
   failures in its last 10 calls that another model could answer (if none can, TT Cloud is down and
   Claude Code tries again). Then one probe brings it back. A benchmark's calls stay on its model.
   Hosted turns at once: `tt.turns`, one more every 10 minutes while calls are answered, all
   were in use and waiting for TT Cloud took at most 5% of the turns' time, one less when it took over
   25%. How many calls were refused does not count: that is everybody's load. hosted.jsonl has a row for every call and every change of what is used.
   A stream put on another model (`ttp2 stream set`) keeps its session, unless it goes to or from
   Codex. No stream changes models turn by turn: each change writes its context to a cold cache.
   TT Cloud's list of models is read once a day, and once more when a model answers 404. A name that is
   gone leaves every list at once and comes back when it is listed again. A model under `tt.min_b`
   (100) billion parameters is never used or tested; its size is in its name or on its public model
   card, else the coordinator is asked once (`tt.sizes`). A new big one must call a tool and find a
   value in a long answer (which measures its window); then the command `tt.bench` in models.json,
   given the names, measures it in steps: 3 easy cases with speed, 3 hard ones, the full 12. The
   first failed step ends it for good. A refusal (429, 5xx) is no failure: it is tried again the next
   day, on 3 days at most. Only with a full row does it get work.
7. **It watches itself.** Once a day each coordinator gets its own numbers (saving on like
   jobs, waste, cold starts, failed turns, its own share of spend) and must fix the largest waste and prune
   its rules. One project, started with `--self` on a checkout of this source, also gets every
   project's numbers and what they said about the harness, and must fix the harness's largest
   waste and prune its prompts and code (`prompts/daily-harness.md`).
8. **Small enough to read.** The runtime is at most 4,165 lines (4,140 when `tt.lot` comes out) and each prompt under 7 KB; tests fail
   when either grows past that.

## Parts

| Part | File | What it does |
|---|---|---|
| Daemon | `ttp2/daemon.py` | One per machine. Each tick, per project: collect finished turns, run out ask clocks, check waits, look at watched PRs, the daily review, start turns |
| Turn runner | `ttp2/engine.py` | One turn = `claude -p --resume <session>` (or `codex exec resume`) as a detached shell line that leaves output and exit code on disk, so a restarted daemon picks running turns up again |
| Money | `ttp2/budget.py` | The cap for all projects on every machine (machines swap their day's figures through the hub), its gates by kind of work, project shares, self-ending raises, the ledger |
| Judge | `ttp2/screen.py` | Decisions that need reading but no work, taken by Jev (a typed-decision model: a probability for a yes/no question, about 0.1 s and $0.00002) instead of a model turn; the fastest free hosted model with room stands in (by its measured answer time), and with no judge the safe side is taken. It decides whether a note or a tell to a waiting stream wakes its receiver, and whether what an agent waits for has happened or broken, read from its check's output (`ttp2 wait --cmd --when`), and which earlier ask a message to the user speaks of. It only records whether a coordinator turn did anything. The user's messages always wake. See The judge |
| Report | `ttp2/report.py` | The status block on top of each coordinator turn, and the daily numbers |
| Routing | `ttp2/route.py` | A stream's model from its class; the hosted model for plain work from benchmark rows that pass the validity rules |
| PR watcher | `ttp2/prwatch.py` | Polls a PR with `gh` and sends only what changed: new comments, check results, merge. Says what a PR lacks to be called ready, and which PRs a text calls that. See Ready PRs |
| Bridge | `ttp2/bridge.py` | Lets Claude Code drive a Tenstorrent-hosted model: Anthropic Messages in, OpenAI chat completions out. The upstream key stays in the daemon |
| Discovery | `ttp2/discover.py` | Once a day: which hosted models are gone, which are new, how big they are, the test of a new big one and the start of its benchmark |
| Legwork | `ttp2/do.py`, `hooks/legwork.py`, `prompts/do.md` | `ttp2 do "<task>" --check "<command>"`: a hosted model with a shell does one scoped task in the stream's folder, without chips, BMC or sudo. The harness runs the check: failed, it gets one more try, then the stream does it itself. A hook counts the calls by hand of an Opus stream that a hosted agent could have made and refuses all past the 10th, with this command in the answer. A task handed over opens 5 more, one that comes back undone 10: with 10, streams worked by hand up to the limit again and again (12-30: the turns past 10 calls were $113 of the $186 on this side). `ttp2 do --by-hand` opens 10, once between two tasks; for the hosted agent it refuses what cannot be undone. `ttp2 do --off` ends both for a project. For a comparison, each `[model, effort]` in `tt.lot` of models.json (none by default: it costs money) gets one in ten of the tasks with a check, by lot, until it has 40: benchmark spend, a line in `ttp2 report`. Rows in `do.jsonl`; `ttp2 report` shows them beside the paid dollars |
| First reader | `do.reader`, `daemon.after_read`, `hooks/looks.py`, `prompts/wake.md`, `prompts/work.md` | A stream's wake that is only the end of a wait goes first to a hosted model, on a copy of the session that is not saved. It only looks: the hook lets through a list of reading commands, here and over ssh, and `ttp2 wait`. It may do one thing, wait on with a new wait set; the stream's own model reads of it with its next turn, at the latest after five such wakes. All else, and every failure, goes to the own model at once, with what was found. A reader that also did the steps the plan spells out ran on a random half of them on 12-29 and 12-30: it settled 0 of 17 where the look-only one settled 6 of 22, the paid turn after it was no cheaper, and with wider leave to wait on it settled 1 of these 39 in a replay, wrongly. It was taken out. A wake by other agents' messages (never the user's, nor one the coordinator passes on in a turn the user woke) goes to a hosted model with `prompts/work.md` for up to 10 min: it does the legwork, also edits, under the limits of a hosted agent, and always hands over to the own model. Only in jobs whose lot is "tt" (What it saves). No coordinator: of 32 past events 3 were routine, one of them judged wrongly |
| GitHub | `bin/gh`, `ttp2/ghshim.py`, `ttp2/relay.py` | Adds "[Authored by AI]" to every post. On a machine with no GitHub login, calls are queued and run by the user's workstation, which pulls them |
| Holds | `bin/ssh`, `bin/scp`, `bin/rsync`, `ttp2/hold.py` | `ttp2 hold add <names> --why ...` keeps every project off a lent or reserved machine: the three commands refuse a held name. Who placed a hold lifts it (the user's, only the user; a loan, also its borrower) |
| AI mark | `hooks/ai_tag.py`, `ttp2/ghshim.py` | No agent writes as the user. A PreToolUse hook in every Claude session of the user refuses a Slack, Jira, Confluence, mail or document call, and a plain `gh` or `curl` post, whose text does not end with "[Authored by AI]". It also holds back agents' progress posts (The judge, Posts). `ttp2 say` adds it to a draft under `POST to <link>:`. Not checked: edits under 500 characters inside an existing document, and files uploaded as base64 |
| CLI | `ttp2/cli.py` | The user's chat and the agents use the same commands |
| Links | `ttp2/links.py`, `hooks/check_links.py` | Every reference in chat is a link. An agent's `say` and `ask` get links for bare Jira keys (tenstorrent.atlassian.net unless the project's `links` map says otherwise), PR/issue numbers and commits of the project root's GitHub repo; a reference it cannot link refuses the post. The user's chat sessions get the same check, plus bare file paths, as a Stop hook; it never sends a reply back (it would show twice) but hands the missing links to the next one |
| Long work | `hooks/handover.py` | In a chat of the user that ran `ttp2 listen`, what outlives the turn is refused and sent to the project: a workflow, a background subagent or command, a job started to run on, and in any subagent a command that works on a machine. The way out is to hand it over with `ttp2 say`; the user's computer stays the jump host to a box only it reaches (user 12-30, #185). Until that route works the chat may keep the work: registered as an item (A stream's turn), its number named in the call. Look-ups, the listener and the chat's own foreground commands pass. At the end of a turn, and after a compaction or restart, the chat is told what is still open; a turn does not end while an item it keeps is past its report time. An old ttp2 on that machine has no such hook: `ttp2 listen` prints the command that updates it, once a day; nothing updates it unasked, since the user's computer has rights the box must not reach |
| Asks | `ttp2/cli.py`, `ttp2/report.py` | A question for the user is kept in `asks.json`. The harness, not the agent, adds its full text, recommendation and outcome to every message an agent posts with `say` that speaks of it. The user's own chat writes the question into its reply itself (SKILL.md); a hook does not add it, since hook text shows as raw "Stop says:" lines. See The judge for how it finds which |
| Prompts | `prompts/` | Coordinator, stream, the two daily reviews, charter template |
| Skills | `skills/` | The chat side, Tenstorrent boxes and devices, benchmarks, coding style |

State is plain files under `~/.tt-project2/` (or `$TTP2_HOME`): one JSON file per agent, JSON-lines
logs for chat, events, the work list and the spend ledger.

## A stream's turn

A turn starts when a message is in the stream's inbox (the coordinator, the user, GitHub, a wait
that passed). It ends with one line:

| Line | The daemon then |
|---|---|
| `STATE: done - ...` | tells the coordinator; with its next turn only, if the stream was done before and only other streams woke it, and the judge finds nothing to act on |
| `STATE: blocked - ...` | tells the coordinator |
| `STATE: waiting - ...` | wakes the stream when its `ttp2 wait` check passes, its PR changes, an ask is answered or the time is up. A wait with nothing set to end it is ended after 30 minutes, then at doubling gaps up to a day. A check that reaches nothing (ssh, tunnel, host key) wakes it within 30 minutes; one that prints the same for 4 hours, too, and again after a day, also when the same wait was set again before it ended: is the job still there? `ttp2 wait --minutes` over 30 for something that runs is refused: it needs a `--cmd` |
| `STATE: working - ...` | continues it at once, eight times at most, then tells the coordinator it is spinning |
| none | tells the coordinator |

Open work that nobody moves, checked by the daemon with no model: an open item of the work list, or a stream with none, that nothing
tied to it has covered for 30 minutes. The coordinator is woken; 30 minutes later, if nothing moved, the user reads it in chat, once,
and the coordinator is woken again, then at doubling gaps up to a day, until something is set for it or it is closed. Each item is
judged alone; what its owner waits for otherwise covers nothing. What covers it:
- a wait, a watched PR or an open ask of its owner that is for it: `--item <n>[,<m>]` on `ttp2 wait`, `pr watch` and `ask`. With no
  `--item` it is for a stream's only open item, and for none if there are several (or for the coordinator); the command says for which,
  and which of the owner's items nothing is set for;
- a message or a turn of its stream that names it (`#<n>`); any, when it is the stream's only item, or the turn its first;
- a time to report: `ttp2 item report <n> "<why>" --within <minutes>`;
- `ttp2 item report <n> "<why>" --behind <m>`: queued behind item #m, as long as that one is open and itself covered.
A `ttp2 keep` job or a watcher covers nothing by itself: the wait for its end does. Nor does a stopped owner's wait, or the one ttp2 sets
for a stream that again set none. A wait older than 2.0.57 is for all
of its stream's items until it is replaced; an older PR watch or ask only for a stream's one item.

Work a chat of the user keeps, until the project has a route to the box, is an item too: `ttp2 item add "<goal>" --chat <name> --next
--check --within <minutes, at most 120>`. When its report is due, that chat hears it (a chat line only its listener prints), 30 minutes
later the user and the coordinator, also when the chat or its machine is gone. `ttp2 item report` or `done` moves it on.

At most `max_parallel` stream turns (8) run at once on a machine. One that carries the user's own
message, or one the coordinator passed on in a turn the user's message woke, may use 4 slots more
(12 in all): past that it waits, and gets the next free slot before other work.

A failed turn is retried with growing pauses (up to 30 minutes). After three failures the
coordinator is told; after six a stream is held for a day, until someone writes to it. A turn that
stops at its own spend limit is not retried: the coordinator decides whether going on is worth the
money. The coordinator itself, stopped at its limit, goes on after one hour, then two, four and so
on up to a day, or at once on the user's word. A session the CLI can no longer resume is replaced by
a new one that gets the goal and the last report. A turn over its time limit is stopped and counted
at an estimated cost.

When Claude's account limit is reached or its sign-in has ended, no failure is counted: all Claude
turns on the machine wait, hosted work (`ttp2 do`, first readers) goes on, and every chat is told once, with the command only the
user can run (`claude auth login`). One Claude turn tries every 15 minutes, or at once when the
sign-in file changes; when it works, all go on and the chats are told.

## Ready PRs
A PR takes a person's time only when nothing of ours is open on it (user, 12-31). `ttp2 pr check <url>` reads it from GitHub and says pass, or
each item that is missing with its link. No model is asked, and nothing is posted.

- **Read from GitHub:** a conflict; a commit of main missing for over 24 hours (or any, where the repository wants PRs up to date); a check of
  the present head that failed, has not finished or was skipped; an open thread; a comment of a person or a bot without an answer; a description of
  over 2,500 characters without its links. A skipped check passes when the PR names it or its workflow (in the description or a comment of ours). A
  failed one passes when the PR names it and it failed on one of the last 15 commits of main too. A comment is answered by a later one of ours that
  names its writer or links it; a hidden comment and a short word with an approval need none.
- **Recorded by the owner**, as GitHub cannot tell: `ttp2 pr tested <url> --commit --box --log` and `ttp2 pr reviewed <url> --commit --note`, only for
  the present head. The box test holds for the PR's files as they are at that head; the review for the lines the PR changes and the words of its
  description. So a new change ends both, an edited description ends the review, and a merge of main alone ends neither, except the box test when
  main changed a file that the PR touches: then the box has not seen the two together. A PR that needs no box says so: `--box none --log "<why>"`.
- **For the merge** there are two more: the repository's review decision, and an approval older than the last change (merges of main do not count). Only a
  reviewer can clear them, so they do not stop "ready for review".
- **`ttp2 say` and `ttp2 ask`** refuse a text that calls a PR ready while its check fails, and print what is missing. Which words do is a pattern
  (`prwatch.called`), tried on all 225 messages of the projects that said "ready" near a PR: "not ready yet", "ready once CI passes", a question and a
  quote are no such call. When GitHub cannot be read, the answer is "unknown" and the text is not sent.
- **From then on** the PR watcher goes through the same list every 5 minutes until the PR is merged or closed, also out of draft, and wakes the stream once for each item
  that starts to fail. Commits on main wake nobody before one is missing for 72 hours: each update runs CI again, on machines that all share.

## The judge

Measured 12-18..21, before it: 320 stream turns and 83 coordinator turns were wakes by a wait, 22% of
all turn spend; 257 of the 320 went straight back to waiting (median $0.24, 66 s, 55 of them cold).
An exit code cannot say "finished or broken", so agents woke up to look. A judged wait lets the
daemon look for them.

- Jev answers typed questions about a text with calibrated probabilities and writes nothing. One
  condition per question, phrased so that yes is the high value; combine the answers in code. It does
  no arithmetic or date math: compute those first.
- Messages: held only when "must act now" is under 0.5 and "runs against the clock" is under 0.7.
  Replay of 78 real notes and tells: 7 held, none needed action at once; the single question alone
  held a window proposal that started "now". Notes between coordinators mostly do need action, so
  this saves little; what Jev adds here is 0.1 s and no failures (the hosted judge: 3 s, 4 of 79 failed).
- Orders wake without the judge: "stop", "kill", "halt", "abort" or "revert" that opens a line or a
  clause or follows "please", "can you", "I need you to"; "urgent", "asap" and the like anywhere. "To
  stop it: touch ..." is no order, so the judge reads it. Of the 47 different notes a bare word woke
  in 6 days (12-18..23) the judge would hold 14, none an order: 11 are now held, 3 still wake
  ("2. Stop check in warmup()"). With no judge the bare word wakes.
- Answers: a calm "yes, no reply needed" scores as news, so on 12-22 one came too late. When the
  receiver has open notes to the sender's project (its last 3 since a note from there last woke it), a
  held note is judged once more with those next to it: does it give what was asked for (0.5)? Replay of
  322 notes of 12-18..22: 180 met an open note, 61 of them held; 33 of the 61 now wake, 1 that woke is
  held (its score moves between runs). The old two questions on both texts are worse: news then wakes on
  the first note's deadlines, and that "yes" stays held.
- Lines to a stream: a chat line that opens with "@stream" (also "07:52: @stream", "**@stream: ..." or
  "For @stream: ...") goes straight to it, from the user and from streams. The coordinator reads
  the user's with its next turn, and is woken at once when the line
  names it, nobody, a stopped or unknown stream or one more further on, or when the stream is in a
  turn and the judge says half an hour is too late (0.5; no judge: woken). The same question decides
  whether messages waiting over 15 min wake it: 13 of 23 such wakes of 12-22 are held, the two that led
  to a step are not. The user's own wake it anyway after an hour, or when the stream is not in a turn.
  A stream's line that opens with "@coordinator" is read with its next turn (39 in a day in sulphur,
  mostly news, never read before). Which "done" reports need the coordinator the judge cannot tell
  (AUC 0.55 on 34), so who woke the stream decides, and "must act now" is the net. A note or a `stream tell` for a done stream
  starts it; thanks from another stream in chat do not. Replay
  of 291 coordinator turns of 12-22 (Quad, FastH3, sulphur): 35 fall away, 18 of the 78 that did
  nothing; their share goes from 27% to 23%.
- What wakes a stream, for one that waits and for one in a turn (its next turn then starts at once, or not):
  the judge also reads the stream's own last status, and two more questions. "Only informs, confirms,
  thanks" from 0.4: it is read with the next turn. "Ten minutes later does no harm" from 0.5, with no
  time in it and no open note of its own: it wakes the stream after 10 min, together with what else came. Replay of 263 messages of
  12-28 that each had a turn of their own: 26 of the 111 whose turn did nothing (2 calls or fewer) are now
  held, and 8 of 152 others (cut-off of time first: 11 fewer held, 8 of them such idle turns); with the 10 min, 6 to 8% fewer turns.
  A hosted judge answers only the first question, so then all is as before.
- A hosted task whose check passed waits up to 10 min for the stream's other tasks that still run: one turn reads them all.
- Waits: "happened" from 0.5, "broke" from 0.6, "its process is gone" from 0.9 (asked apart: "broke"
  reads "the trainer is not running" as not broken); nothing printed, or only "no such file", needs
  no judge. On 43 kinds of check output (running, finished, failed, killed, queued, unreachable,
  stale, process gone, PR and server states) the wake decision is right on 42: all 18 that should
  not wake stay asleep; the one miss of the 25 that should is a PR closed unmerged while waiting for
  its merge. Each case was
  run once; the cut-offs are fitted to few cases, so the report counts judged wakes that went back
  to waiting and the daily review moves them. One real wait ran end to end against the live Jev.
- The check must be able to say "gone": `pgrep -f <name>` inside the check matches the check's own
  shell, so it never does; `kill -0 <pid>` does.
- A wrong "happened" costs one turn. A wrong "not yet" lasts to the wait's time limit. With no judge
  answering, a wait goes on to its limit and a message wakes.
- Asks: agents were told six times to give old questions in full and did not, so the harness adds the
  text. An ask is found by its number ("ask 4", "question #4"; not a bare #4, nor in backticks), else
  by the judge, in the open asks and the last 8, else by the wording ("my open question"). The judge
  is asked three things, since posts on the same box or ticket score high on any single one: does the
  message speak of a question put to the user (any), does it point back to this one (back), would the
  user have to look this one up (need). Yes from need 0.8, or from 0.7 for the lowest of any, back and
  need + 0.25. A closed one must also share the message's subject (same, 0.7): a post about asks in
  general got one added in 1 of 60 runs, now in none. Replay of 1,250 posts of 12-18..23 (1,159 with
  an earlier ask), three times: 28 to 32 get a text; 11 are refused, a decision with no ask behind
  it. Scores move by 0.1 between runs. With no judge only open asks count: 15 and 16. $0.20 a run.
- Chat: agents post only an answer or a final verdict that needs a human (user, 12-24); the harness
  holds what plainly is neither. Asked with the user's messages of the last 24 h and those it cites:
  does this need nothing from the user (hold), does it answer or deliver what they asked for (answers),
  must they see it (must). Held from hold 0.6 and hold - answers - must -0.05, or 0.25 when the user
  wrote since the agent's last shown message; 0.25 less for a line to other agents. A held one stays in
  the chat log ("not shown"), wakes no listener, still reaches the agents it names, and the sender is
  told. Never held: asks, "POST to" drafts, "For <project>: ..." (its only way to another machine),
  "you" or "please" to the user, urgent words; no judge: it goes through. Replay of 1,188 messages of
  12-22..24, three times: 100 to 102 held, none labelled wanted, 97 the same each time. Of the 732 that
  fresh readers labelled it holds 92 to 94 of the 401 not wanted: the prompts must do the rest. The
  cut-offs are set on those same messages; at -0.15 one wanted message was held in two of three runs.
  The report lists the held ones.
- The chat side's own words (user, 12-24: "NEVER impersonate a user"): `ttp2 say` stores a message with
  its marks ("[Mac chat ...", "[Authored by AI]" at the end, "Relayer's decision") as from "chat", unless
  a sign in it says it carries the user's words; in doubt it is the user's. Agents read it as advice, it
  wakes them only if a judge says so, closes no ask and takes none of the user's money. An agent's message
  that cites only such rows of the last day is held from hold 0.4 with answers under 0.9; any other held
  one is asked once more against the chat's rows. If it answers them (0.5) the listener still gets it,
  marked "to this chat, not for the user". Replay of sulphur and Quad, 12-23 08:00 to 12-25 08:00,
  388 agent messages, two runs, all held ones read: held 17-19 before, 60-62 now (sulphur 8 -> 47-50, Quad
  9-10 -> 12-13). Of those 18 stay out of sight (none that needed the user) and 41-45 go to the chat side. Of
  738 messages stored as the user's in all projects 264 are the chat side's by this rule, none the user's own.
- Posts: the same order for Jira, Slack and GitHub (user, 12-24). A new Jira comment or Slack
  message (hooks/ai_tag.py) and a new comment on an issue or pull request (`gh`) is refused from
  news 0.45: is it progress, a plan, interim numbers, or an addition that an edit of the agent's
  earlier post there (its last 3 in 48 h, posts.jsonl) would serve? The refusal names the way out.
  Never refused: an edit, a review or a reply in one, a new ticket or pull request; a Slack thread
  reply where no agent of the project posted in 48 h; a text with "you", "please", "thanks", an @ or
  a question; urgent words; the same text sent again; no judge. So a second post on a matter is
  refused only when it also reads as news: "same matter" alone scored wanted posts .75 to .91.
  Replay of the 84 such posts of 12-18..24, three times: 6, 6 and 4 refused, none of the 74 labelled
  wanted, of the 10 not wanted. The cut-off is set on those same 84, the labels are from readers of
  one model. An answer with none of these signs can be refused; the refusal says how to send it. Not
  checked: posts by `curl` or `executeWrite`, `gh ... close --comment`, the user's own sessions, and
  drafts the chat side sends.
- Measure-only until the review finds it right: whether a coordinator turn did anything, read from
  its closing text alone (45 real turns: the 7 under 0.3 all end "nothing needed" or with a bare
  waiting line, $5.73 of turns). Three more records went on 12-23: nothing was ever held on them, all
  39 posts to others read as needed, and a bare link as evidence cannot be judged.
- Judge calls run in the daemon's loop. Jev answers in 0.1 s and gets 4 s; after a failure it rests
  a minute and a hosted model answers, in seconds, so waits are then read five times less often.

## Money rules

| Rule | Value |
|---|---|
| Cap | $1000 a day for all projects on every machine (the user's word, 12-17), outside-project Claude spend included; 0 or a broken setting means the default, never "no limit". A machine that cannot be reached counts at the last figure it sent; a cap set on one machine reaches the others |
| Background work stops | at 98% of the cap, so the user's own messages still get answers. Only this and the cap itself stop a project |
| Benchmarks | at most 10% of the cap |
| Harness self-work | at most 5%; only work the harness starts by itself (daily review, clean-up), not items the user or lead ordered |
| One project | its budget (`ttp2 budget share <project> 0.3`, the user's) is a yardstick, never a stop while the total has room: past it, the coordinator hears so once a day with the numbers. Only in the last 10% before work stops (88-98%) does a project past its budget give way to those still under theirs |
| A stream that misbehaves | stops alone, never its project; the coordinator hears which rule fired and that a message to it lifts the stop. Rules: 8 turns in a row ending `working`; a turn that reaches its own limit ($30); 6 failed turns in a row (held a day). Benchmarks past 10% of the day hold bench turns until the reset |
| Held for money | said in chat once a day per rule, by the daemon and with no model |
| One turn | at most $6 (coordinator), $30 (stream), and never more than what is left |
| A raise | needs an amount, hours (24 at most) and a reason; ends by itself |

Known limits: turns that are already running when the cap is reached may finish, so a day can end
over the cap by at most the running turns' own limits. Agents run as the same operating-system user
as the daemon. The cap holds against mistakes and runaway loops (an agent's `ttp2` calls are told
from the user's by the process tree, not only by its environment), but not against an agent that
sets out to edit the files; for that, run the daemon under another user. A turn that is killed leaves no bill; it is
counted at the week's average cost per second for its model. Codex reports tokens, not dollars, so
its turns count as $0 against the cap; so do turns on Tenstorrent-hosted models, which are not
billed per token. Each machine's meter reads its own Claude logs; the hub (the workstation that runs
the GitHub relay) swaps the day's figures with each lab box once a minute, so chats on the workstation
count too. Codex sessions outside ttp2 are not in it.

## What it saves

Paid dollars are never divided by delivered items (user 12-29, chat #176: items differ too much). `ttp2 report` has three
numbers instead; their rules were written down before the first result.

- **A job** is one thing that wakes an agent, and all that is paid because of it: a message of the user, the
  chat side or GitHub, a clock, a coordinator's order. Its id goes with every message, wait, ask, item and
  `ttp2 do` task that the turn makes (`store.mark`, `TTP2_JOB`) and stands on each ledger line; a turn woken by several
  splits its cost evenly over them. A coordinator's answer to a stream's own message stays in that stream's job; after
  the stream's `done` its next word is a new order. An order's job belongs to the family of the job it came from.
- **The lot** is drawn once per family, in pairs within project and kind (`jobs.jsonl`). "tt": hosted models go
  first (first reader, 10-call rule, `ttp2 do`). "opus": none of these. A turn woken by several jobs follows the
  newest, and what it sends or waits for goes on with that one alone, or old jobs would never end. The report shows the
  share of dollars in turns of both sides, which pull the number towards 0.
- **Saving** of a kind = 1 - mean cost "tt" / mean cost "opus", over jobs that ended, each side cut at its
  own 95th percentile (one cap for both hides saving: in a replay of 12-28 with every "tt" job at half cost it
  showed 37% of a true 43%). The plain means stand beside it. Kinds count by their share of paid spend; coordinators
  and streams that are not on Opus count as 0% saved. Kinds under 10 families a side are put together. The range is 95%, with a
  family as one unit and the spread of the uncapped costs (with the capped one it held the truth only 83 to 89% of the time);
  over 20 points either way there is no verdict. Rows of kind "bench" are left out.
- **Waste** is paid spend that led to nothing. Each turn counts once, by the first rule that fits: it failed; all items
  of its family were dropped; an item was reopened in its family before it; it did nothing (one model
  call in under a minute, not begun by the user's own message; a longer turn of "one call" had background work, which the count of
  calls leaves out). Until 12-31 the same STATE line as the turn before counted too, but most of those turns had acted. Keep-warm no-ops are shown apart.
- **Quality** is judged on what was delivered (user 12-29, #178, #180): items reopened at most 25 points more often in "tt", and
  the median time from a job's start to its last turn at most 25% longer. A kind past either limit, with enough jobs to be sure,
  leaves "TT first". Failed turns are shown only for information: what they cost is in the saving.

## What was left out on purpose

- Tasks, task kinds, a task database, review tasks, check stages, a landing queue.
- A web app or dashboard. All talk is chat.
- Prompts built from state files, hand-off documents between runs, memory files next to the session.
- Provider failover tables, effort pickers.
- A machine registry and a device queue. The charter lists machines; `ttp2 hold` keeps every
  project off a machine that is lent out or reserved (its `ssh`, `scp` and `rsync` refuse the held
  names; a name that is not listed passes, so hold every name); `ttp2 lock` serialises a shared
  one; a device job runs detached and `ttp2 wait` watches its result file.

A need that comes back with evidence gets the smallest thing that meets it. The daily review is
where that evidence is weighed, and where a rule that no longer earns its place is removed.

## Moving a project from tt-project

1. Install tt-project2 beside tt-project (they share nothing) and set its cap to the user's whole limit:
   it counts the old projects' sessions too.
2. Start the project anew with its goal and a short charter: the standing rules that still hold,
   the machines, the repositories. Do not import old tasks or memory files.
3. Start its model-free watchers on the new side (`ttp2 watch add`) before the old project is
   paused: pausing it stops its command schedules too. Stop the old project (`ttp stop <name>`)
   once the new one has taken over its open work.
4. Compare after a week: waste, quality and what was delivered, from `ttp2 report --days 7`.
