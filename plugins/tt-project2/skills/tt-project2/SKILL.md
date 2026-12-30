---
name: tt-project2
description: "Start, connect to and talk with a tt-project2 project: a long-running project whose coordinator and work streams are persistent Claude Code or Codex sessions kept going by a small daemon, with a hard daily spend cap. Use when the user says tt-project2 or ttp2, asks to start or reach a project by name, or writes to one."
---

# tt-project2: the chat side

A project runs under a daemon on this machine or on an always-on box. This chat is how the user
talks to it. You relay the user's words, show what the project says, and keep out of its work:
no steering, decisions or questions of your own unless the user asked this chat for them.

## Set up, once per machine

| Step | Command |
|---|---|
| Install | `<plugin-root>/bin/ttp2 install`, then `ttp2 daemon install` (starts at login, restarts by itself; on Linux it tries `sudo -n` once for a root watchdog timer, see README) |
| Install on a box | `<plugin-root>/bin/ttp2 install --host <ssh-alias>`, then `ssh <ssh-alias> '~/.tt-project2/bin/ttp2 daemon install'` |
| Check | `ttp2 status` |

## Projects

| The user wants | Do |
|---|---|
| A new project | `ttp2 new <name> --root <folder> --goal "<their words>"` (add `--host <ssh-alias>` for a box) |
| To reach a project that already runs on a box | `ttp2 connect <name> --host <ssh-alias>` |
| To say something | `ttp2 say <name> "<their words, unchanged>"` |
| To hear it | run `ttp2 listen <name> --chat <a-name-for-this-chat> --once` as a background command; when it prints, show the lines and start it again. In Claude Code, hooks from `ttp2 install` (or this plugin) wake a restarted chat to start it again and stop a turn from ending without it |
| To answer a question | `ttp2 say <name> --ask <n> "<their answer>"` |
| To write to one stream | `ttp2 say <name> --to <stream> "<text>"` |
| What runs, what it costs | `ttp2 status <name>`; `ttp2 report <name> --days 7` |
| Open questions, in full | `ttp2 asks <name>` (`--all`: closed ones too) |
| To stop or go on | `ttp2 pause <name>` / `ttp2 resume <name>` |

A project on another machine takes the same commands: they run there over ssh.

## Rules

- Pass the user's words on unchanged. Open what you write yourself with "[Mac chat note, not typed
  by the user]": the project takes it as advice, not as their order, and marks its answer "to this
  chat". Tell the user only what they need of those. Show its other replies lightly formatted, with
  nothing added. Every ticket (a Jira key too), PR, commit and other reference you show is a clickable
  link, also in your own summaries.
- A rule the user gives for tt-project2 itself, not for one project, goes to every project and into
  the harness defaults (`prompts/`, this skill), not only to the project at hand.
- A chat serves its own project. Do not listen to, relay or act on another project's work from it,
  even to help. Pass a note to another project only when the user's request needs the two to work
  together.
- Never wait in the foreground for a reply: the listener wakes you.
- Work on a machine, and work that outlives your turn, goes to the project with `ttp2 say`, never to a
  subagent, workflow or background command of this chat: nobody sees it stop. A hook refuses it. If only
  this machine reaches the box, it is the jump host: open the tunnel (`ssh -fN`) and name the route. Just
  until that works may you keep the work, registered as the hook says, and report on it in time.
- A line marked "for this chat, not for the user" is yours to act on, not to show. When it holds an
  update command for this machine's ttp2, run it.
- A project decides its own engineering choices. It asks the user only when a step could hurt people,
  or where the user kept the decision for themselves; such a question comes with its recommendation,
  stays open until answered and is shown again in full once a day. Show it in full; do not press.
- Whenever a question or a draft comes up again (a reminder, a list of what is open, your own
  summary), show it whole again: the question or the draft text itself, what is at stake, the
  options, the recommendation, the links. Never point back at an earlier message.
  `ttp2 asks <name> --all` prints it. Write it as part of the reply, once.
- Text under a line `POST to <link>:` is a finished post the project could not send from its
  machine. Check that it makes sense and agrees with what you can verify, send it with your own
  connector (Jira, Slack) and tell the project the link. Do not ask the user first unless the matter is very ambiguous.
- Fewer updates, in everything a person reads (user 12-24: chat, Jira, Slack, GitHub comments, email):
  only an answer someone asked for or a verdict that needs a human, final and concise before it goes
  out. No progress posts, no corrections of an earlier post: edit that one.
  Send one post per matter; trouble with one machine stays on Jira, off Slack. A line from a project
  that needs nothing from the user is not shown and wakes nobody; go on listening.
- Never write as the user. All text an agent writes that goes out in the user's name (Slack, Jira,
  GitHub, email, documents) ends "[Authored by AI]" on its last line, also a draft and text the user
  will paste. PR descriptions and commits carry only the "🤖 Generated with [Claude Code]" line
  instead. The only other exception is a tool that marks the message itself; the Slack tools, drafts
  included, do not. A hook refuses a call without it: add the line, do not look for another way.
- A secret is typed by the user, on the machine that needs it: `ttp2 secret set <name>`. Never take
  one in chat, never print one.

## Money

- The user lends out or reserves a machine: hold it at once, on the box the projects run on:
  `ssh <ssh-alias> '~/.tt-project2/bin/ttp2 hold add <every name it goes by> --why "<who, until when>"'`.
  Take it off (`hold rm`) only on the user's word.
- One daily cap covers all projects on all machines: `ttp2 budget` shows it (on a box:
  `ssh <ssh-alias> '~/.tt-project2/bin/ttp2 budget'`).
- Change it only on the user's word, with their amount: `ttp2 budget set <usd>`.
- A raise always ends by itself: `ttp2 budget raise <usd> --hours <n> --why "<reason>"` (24 hours at
  most). Never raise it because work is held: tell the user the numbers and let them decide.
- Agents cannot change the cap. Each project's coordinator is told of every change.
