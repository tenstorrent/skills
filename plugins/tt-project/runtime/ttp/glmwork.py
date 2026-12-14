"""The GLM work route (`route.glm_work`): on a covered project, every run the model-free keep-core checks
(keeps_core) do not hold goes to the chat provider's work model at max effort, apart from a seeded Claude
holdout that is the project's live quality baseline (glmshare.judge).

Covered: `route.glm_work.on` true, from the project's own project.json or the `glm_work` release flag
(rollout.py: waves under level auto). Code tasks take the guarded GLM code arm (codearm.py: its harness,
policy bounce and switch-back guard); other kinds route here (daemon._glm_route). Every arm is logged per
task (kv `glm_work_arm:<id>`). The holdout is `holdout` while the project is in its wave and `holdout_held`
once its wave gate says its quality holds (kv HELD_KV, set hourly by the daemon from glmshare.judge).
A run the endpoint refuses, is over capacity for or cannot seat in time starts on core with the fallback
model (Sonnet at high effort by default), and its note names that model.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from .glmguard import CONNECTOR
from .util import num_in, task_labels

KEY = "glm_work"                    # a route entry's and a run note's field: the arm this run took
ARM_KV = "glm_work_arm:"            # kv glm_work_arm:<task id>: {"arm": "glm"|"holdout", "why", "share", "ts"}
HELD_KV = "glm_work_held"           # kv: {"state", "why", "ts"}: the wave gate's last verdict for this project
HOUR_KV = "glm_work_hour:"          # kv glm_work_hour:<YYYY-MM-DDTHH>: {"starts", "fallbacks": {why: n}, "wait_s"}
HOUR_KEEP = 48
ARMS = ("glm", "holdout")
KINDS = ("code", "work", "question", "harness")
HOLDOUT = 0.10                      # in its wave
HOLDOUT_HELD = 0.05                 # once its wave gate says its quality holds
FALLBACK = {"provider": "claude", "model": "sonnet", "effort": "high"}
# Reasons a routed run starts on core (the route entry's `fallback`, route.REASONS) that take the fallback model:
# the endpoint refused or is cooling down after a fault (route.FAULTS), had no room in time, or its token quota
# is short (paced, glmquota.py). A rerun after the endpoint refused the task's model mid-run takes it too; a rerun
# after the task's own routed run failed and an escalation keep their core model.
FALLBACK_ON = ("down", "error", "rate_limit", "quota", "auth", "malformed", "model_missing", "busy", "slots",
               "busy_wait_expired", "paced", "flash")

# A run told to talk to a person (GLM never does): an instruction to post, comment, reply, send or notify (a
# sentence or list item that opens with the verb, `then`/`also`/`please` and the like aside) to a person or a channel,
# opening a PR (or rebasing or filing work as a draft PR), or to run the command that posts. A spec that only
# mentions such words (a task about the comment handler, a `gh pr comment` bug) is no instruction: only `reply_chat`
# or an instruction keeps a run on core.
PERSON = re.compile(
    r"(?im)(?:^|[.,;:!?]\s+|\bgoal:\s*)[ \t>*#\d.)-]*(?:(?:then|also|and|finally|next|please|mechanical:|you\s+(?:must|should|will)|must|should)\s+)*"
    r"(?:(?:post|send|reply|respond|comment|message|e-?mail|answer|notify)(?:\s+back)?\b[^\n.]{0,60}?"
    r"\b(?:to|on|in|at)\s+(?:the\s+|a\s+|an\s+)?(?:slack|jira|github|gh|e-?mail|user|requester|reviewer|author|person|"
    r"people|channel|thread|pr|pull\s+request|issue|chat)\b"
    r"|(?:open|create|raise)\s+(?:(?:a|an|the|one)\s+){0,2}(?:(?:draft|pull)\s+)?(?:pr|pull\s+request)\b(?![-/\w])"
    r"|(?:rebase|file|push)\s+[^\n.;]{0,60}?\bas\s+(?:a\s+|one\s+)?draft\s+(?:pr|pull\s+request)\b(?![-/\w]))"
    r"|(?i:\b(?:run|use|call|via|with)\s+`?(?:gh\s+(?:pr|issue)\s+(?:comment|review|create)"
    r"|ttp\s+(?:notify|urgent-reply))\b)")
# A first spec line that only names the goal ('Goal:', 'mechanical:'), the words after it on the next line.
GOAL_HEADER = re.compile(r"(?i)[ \t>*#-]*(?:goal|mechanical|task)\s*:\s*$")
# A harness task whose goal edits a project file outside its worktree (a notes file) or removes a temporary
# worktree of its own: the guard refuses every such write, so the run starts on core.
OUTSIDE_WORKTREE = re.compile(
    r"(?i)\b(?:add|edit|update|append|write|amend)\b[^\n.]{0,60}?(?<![\w/.-])notes/[\w.-]+\.md\b"
    r"|\b(?:remove|delete|rm(?:\s+-\w+)?)\s+(?:`?<tmp>`?|`?\S*worktrees/\S+)")
# Optimization, design or hard-debug work (Opus keeps it), besides codearm.JUDGMENT, read in the task's own goal
# (goal_spec). Metric and debug words (latency, throughput, root cause, bisect) are no design: they mostly name fixes,
# deflakes and measurements.
DESIGN = re.compile(
    r"(?i)\boptimi[sz](?:e|es|ed|er|ers|ing|ation|ations)\b|\bre-?design\w*|\bdesign\s+(?:a|an|the|how|which)\b"
    r"|\barchitect\w*|\bpropose\b[^\n.]{0,40}\b(?:plan|design|approach)\b|\bhard[- ]debug\w*|\bdeadlock"
    r"|\brace\s+condition")
# A question or work task that reviews another task (Opus reviews), not a fix of one.
REVIEW_TITLE = re.compile(r"(?i)^(?!\s*fix\b).*?(?:\breview\s+(?:of\s+)?#\d+|\bsecond\s+reviewer\b)")
# A job the goal runs through a box's device broker (tierfloor.DEVICE_SPEC names resets, soaks and device tests),
# submits as a broker job or smoke, or runs as a smoke on a named host (an alias with a digit, or `host <name>`).
# A spec about the broker's code (broker.py, its job parser) is no job: only a run, submit or through.
BROKER_JOB = re.compile(
    r"(?i)\bthrough\s+(?:(?:its|the|a|each|every)\s+)?(?:[\w.'-]+\s+){0,2}broker\b(?!\.\w)"
    r"|\b(?:run|submit|queue|launch|start)\s+(?:(?:a|an|the|one|its)\s+)?(?:[\w-]+\s+)?broker\s+(?:smoke|job)s?\b"
    r"|\b(?:run|submit|launch|start)\s+(?:(?:a|an|the|one|its)\s+)?(?:[\w-]+\s+)?smoke(?:\s+tests?)?s?\s+on\s+"
    r"(?:host\s+[\w.-]+|[a-z][a-z-]*\d[\w.-]*\b)")
# A publish to an outside branch (the GLM guard refuses it, so such a run always bounces): an instruction to `git
# push` (not a spec about push code), a push to the PR's or the same branch, the review-fix spec's "publish the
# fix to the same branch", a push of a branch or commit to an owner/repo or a fast-forward push,
# filing a branch as a push request (a push into a shared mirror), moving a release or channel tag (or a tag
# forward), or a step (_STEP) that is a `publish:` or a publish of `#N`'s work, or that pushes the task's own branch
# (`ttp push --own`); not after a never, no or not (NEGATED), nor with one among its words. Opening a PR is PERSON's.
_WORDS = r"(?:(?!(?:no|not|never)\b)[\w./-]+\s+)"
# Where a step starts: a line, a sentence or clause, or after run/then/and/use/via/with.
_STEP = r"(?:^|[.;:!?]\s+|\b(?:run|then|and|use|via|with)\s+)[ \t>*\d.)-]*"
# A step that reads through a connector: a sentence or step opening with a read of Slack, Jira, Confluence or a GitHub
# search (`search Slack for`, `read the Jira issue`, `find the thread on Slack`), a call of a connector tool or a
# `gh search`. The GLM guard refuses each (glmguard.CONNECTOR, a `gh` call outside glmguard.GH_READS), so such a run
# would read nothing. A service named as code (`slack.send`, `the Slack notifier`, `Jira keys`) is no read.
_SERVICE = (r"(?:slack|jira|confluence|github\s+code(?:\s+search)?|github\s+search)(?![\w./-])"
            r"(?!\s+(?:notifier|module|helper|client|handler|parser|bot|integration|code|key|label|field|format|test"
            r"|token|importer|api|formatter|webhook|config)s?\b)")
_LEAD = rf"{_STEP}(?:(?:first|then|also|please)\s+)*"
_READ = (rf"{_LEAD}(?:search|read|fetch|pull|query|look(?:\s+(?:at|in|into|through|up))?|go\s+through|check|get|find|open"
         r"|review|scan|summari[sz]e)\b")
CONNECTOR_READ = re.compile(
    rf"(?im){_READ}\s+(?:(?:the|its|a|an)\s+)?{_SERVICE}"
    rf"|{_READ}[^\n.;:]{{0,40}}?\b(?:in|on|from|through|via|using)\s+(?:(?:the|a|an)\s+)?{_SERVICE}"
    rf"|{_LEAD}search\s+(?:on\s+)?github(?![\w./-])"
    rf"|\b(?:use|using|call|via|through)\s+(?:the\s+)?(?:`?{CONNECTOR}\w+|(?:slack|jira|confluence|github)\s+(?:connector|mcp|search)\b)"
    rf"|{_STEP}`?gh\s+search\b")
PUBLISH = re.compile(
    r"(?im)(?:^|[.;:!?]\s+|\b(?:run|then|and|use|via)\s+)[ \t>*\d.)-]*`?git\s+push\b"
    r"|\bpublish\s+(?:the\s+|your\s+|this\s+)?(?:fix|change|commit)e?s?\s+(?:to|onto)\s+the\s+same\s+branch\b"
    r"|\bpush\s+(?:[\w-]+\s+){0,3}?(?:to|onto)\s+(?:the\s+)?(?:same|pr|pull\s+request|contributor'?s|fork'?s?|"
    r"external|upstream|their)\b[^\n.]{0,20}?\bbranch\b"
    r"|\bpush\s+(?:(?:a|an|the|its|this|that|our)\s+)?(?:[\w-]+\s+){0,2}?(?:branch|commit|change|fix|head)e?s?\s+"
    r"(?:[\w./-]+\s+)?(?:\([\w.-]+\)\s+)?(?:to|onto)\s+(?:the\s+)?[\w.-]+/[\w.-]+"
    r"|\b(?:with|by|as|through)\s+(?:a\s+|one\s+)?fast[\s-]forward(?:[\s-]only)?\s+push(?:es)?\b"
    rf"|\b(?:file|submit|send)\s+{_WORDS}{{0,6}}?(?:as\s+)?(?:a\s+|the\s+|one\s+)?push[\s-]requests?\b"
    rf"|\b(?:move|push)\s+{_WORDS}{{0,4}}?(?:(?:release|channel)\s+tag\b|tag\b[^\n.;]{{0,60}}?\bforward\b)"
    rf"|{_STEP}(?:publish(?::[ \t]|[ \t]+(?:#|t)?\d+\b)|`?ttp\s+push\s+--own\b)")
# Merging, landing or promoting a branch: a merge or land onto main, master, a release or rollout branch, a title
# `<branch> onto main:`, a batch-land step, or a promote (a canary's or to a branch). The run publishes, which the GLM
# guard refuses, so it would always bounce; not after a never, no or not (NEGATED).
_BRANCH = r"(?:the\s+)?(?:main|master|release[\w./-]*|rollout[\w./-]*|stable|production)\b"
MERGES = re.compile(
    rf"(?im)\b(?:merge|land|promote)\s+{_WORDS}{{0,3}}?(?:onto|into|to)\s+{_BRANCH}"
    r"|^[\w./-]+\s+onto\s+(?:main|master)\s*:"
    r"|\bcanary\b[^\n.;]{0,40}?\bpromote\b"
    rf"|{_STEP}`?(?:ttp\s+)?batch[\s-]land\b")
NEGATED = re.compile(r"(?i)\b(?:never|not|no|nothing|without|don't|avoid)\b[^\n.;]{0,25}$")
# An ssh or scp call: work on another box (a spec's own words; with glm_device off the guard refuses ssh options and
# remote writes, so such a run bounces). A host must follow the options: `ssh -F/-o` or `ssh -R fails` named as a
# topic is no call, nor is `ssh -G` (it prints the config and connects nowhere).
_SSH_OPT = r"-(?!G\b)\w+(?:=[^\s`]*)?(?:[ \t]+(?:'[^'\n]*'|\"[^\"\n]*\"|(?![-<])[^\s`'\"]+))??[ \t]+"
REMOTE_CMD = re.compile(rf"(?i)(?<![\w/-])(?:ssh|scp)\s+(?:{_SSH_OPT})*(?:[\w.-]+@|[a-z][\w.-]*\d[\w.-]*(?![\w=]))"
                        r"|(?<![\w/-])scp\s[^\n`]*?[\w.-]+:[~/\w]")
# A `ttp machines` call a spec names, to the end of its code span, clause or line: the guard refuses each one that
# glmguard.read_only does not call a read (a machine-ledger write), so such a run bounces too (_ledger_write).
MACHINES_CALL = re.compile(r"\bttp\s+(machines\b(?:[^\n`;|&),.]|\.(?=\S))*)")

# A step that writes the live copy a project runs from (its live bin, checkout or refs), which no run's worktree holds.
LIVE_WRITE = re.compile(
    r"(?i)\blive[- ]bin[- ]sync\b"
    r"|\b(?:sync|copy|install|deploy|update)\w*\b[^\n.;]{0,40}?\b(?:in)?to\s+(?:the\s+|its\s+)?live\s+(?:bin|harness|checkout|tree|copy)\b"
    r"|\bfast[- ]?forward\w*\b[^\n.;]{0,40}?\blive\b|\blive\s+(?:refs?|branch(?:es)?|checkout)\b[^\n.;]{0,40}?\bfast[- ]?forward")
# A bench or replay scratch tree a spec names under the harness's home folder: its runs clear it themselves, and the
# guard refuses a delete there that the run did not make.
SCRATCH_TREE = re.compile(r"\.tt-project/(?:scratch|model-bench)/")
# A path a spec names in a project's tt-project folder (its logs, records and rules): a write there is refused.
HARNESS_PATH = re.compile(r"(?<![\w.-])((?:~|/)[\w.~/-]*?/tt-project)/(?:logs|state|memory|harness|CHARTER\.md|config\.json)\b")

# A spec that has the run commit into the project's harness tree, outside its worktree: the guard refuses
# every such write, so Opus does that work.
HARNESS_COMMIT = re.compile(r"(?i)\b(?:commit|deliver)\w*\b[^.\n]{0,40}\bin the harness\b")


def publishes(text: str) -> bool:
    """Whether `text` tells the run to publish to an outside branch (PUBLISH, not after a never/no/not)."""
    return _unnegated(PUBLISH, text or "")


# Where a spec's own goal ends: its first `Context:` or `Restrictions:` line (`Restrictions (binding):` too).
GOAL_END = re.compile(r"(?im)^[ \t#>*-]*(?:context|restrictions)\b(?:\s*\([^)\n]*\))?\**\s*:")


# the GLM guard's own source (its rules, side-effect reader and tool hook): a task working on them runs on core
GUARD_SOURCE = re.compile(r"\b(?:glmguard|sidefx)\.py\b|\bttp/hook\.py\b")
WHERE_LINE = re.compile(r"^\s*Where:.*$", re.M)


def goal_spec(spec) -> str:
    """The spec above its first Context or Restrictions line (the whole spec without one): quoted user words,
    findings and restated rules below it name no design or device work of the task's own."""
    spec = str(spec or "")
    m = GOAL_END.search(spec)
    return spec[:m.start()] if m else spec


def own_spec(spec, words: bool = False) -> str:
    """goal_spec without quoted text (untrusted.QUOTED words, data spans and `>` lines): the one rule for which
    words of a spec are the task's own, read by keeps_core and modelpick.hard (so route.protected and
    modelpick.rules). `words` keeps quoted words (only data spans and `>` lines go): the device keeper's
    input, since a quoted command ("tt-smi -r 0") is the task's own instruction."""
    from . import untrusted
    text = untrusted.unquoted(goal_spec(spec))
    return text if words else untrusted.QUOTED.sub(" ", text)


def own_words(task: dict) -> str:
    """`task`'s title and own_spec."""
    return f"{task.get('title') or ''}\n{own_spec(task.get('spec'))}"


def _raw(cfg: dict) -> dict:
    got = (cfg.get("route") or {}).get(KEY)
    return got if isinstance(got, dict) else {}


def device_only(cfg: dict) -> bool:
    """glm_work is off for the project (rolled back or its flag off) while glm_device covers it: only its device
    tasks keep the GLM route (ring_gate sets `route.glm_work.device_only`)."""
    g = _raw(cfg)
    return g.get("on") is not True and g.get("device_only") is True


def covered(cfg: dict) -> bool:
    return _raw(cfg).get("on") is True


def model(cfg: dict) -> str:
    """The work model: `route.glm_work.model`, else the code arm's `route.code_sonnet.glm.model`."""
    got = str(_raw(cfg).get("model") or "").strip()
    if got:
        return got
    cs = (cfg.get("route") or {}).get("code_sonnet")
    arm = cs.get("glm") if isinstance(cs, dict) and isinstance(cs.get("glm"), dict) else {}
    return str(arm.get("model") or "").strip()


SCOPES = ("all", "single_defect")


def scope(cfg: dict) -> str:
    """`route.glm_work.scope` on a covered project: `single_defect` narrows its code tasks to one-defect repairs
    (scope_keeps); anything else is `all`, which changes nothing."""
    got = _raw(cfg).get("scope")
    return got if covered(cfg) and got in SCOPES else "all"


def settings(cfg: dict, device: bool = False) -> dict | None:
    """The route's settings on a covered project with a work model, else None. `device`: the device path's read,
    which also covers a device_only project."""
    g = _raw(cfg)
    if not (covered(cfg) or device and device_only(cfg)) or not (m := model(cfg)):
        return None
    fb = g.get("fallback") if isinstance(g.get("fallback"), dict) else {}
    kinds = g.get("kinds")
    return {"provider": str(g.get("provider") or "chat"), "model": m, "effort": str(g.get("effort") or "max"),
            "harness": str(g.get("harness") or "mini-swe-agent"),
            "holdout": num_in(g.get("holdout"), 0, 1, HOLDOUT), "holdout_held": num_in(g.get("holdout_held"), 0, 1,
                                                                                  HOLDOUT_HELD),
            "seed": str(g.get("seed") or ""),
            "kinds": tuple(str(k) for k in kinds) if isinstance(kinds, list) else KINDS,
            "untrusted_ok": g.get("untrusted_ok") is True,
            "keep_urgent": g.get("keep_urgent") is True,
            "scope": scope(cfg),
            "fallback": {k: str(fb.get(k) or v) for k, v in FALLBACK.items()}}


def untrusted_ok(cfg: dict) -> bool:
    """`route.glm_work.untrusted_ok` (default off): a task labelled untrusted_input may take the GLM routes."""
    return bool((settings(cfg) or {}).get("untrusted_ok"))


def person_writeup(cfg: dict) -> bool:
    """Whether a GLM run of a task that answers a chat leaves the words to Opus (`route.glm_work.person_writeup`,
    default on; false keeps such a task whole on core). It acts only where route.glm_work is on."""
    return _raw(cfg).get("person_writeup") is not False


def drafts_on(cfg: dict) -> bool:
    """Whether a GLM run's outward post becomes a draft for the Opus coordinator (glmguard `redirect`)."""
    from . import glmguard
    return glmguard.refusal_settings(cfg)["redirect"]


def bounce_on(cfg: dict) -> bool:
    """Whether a GLM run's hand-off asking for Opus or deep thinking sends its task back (`route.glm_work.bounce`,
    default on; false keeps the old way: such a hand-off stands as the run's end, and only later runs keep core)."""
    return _raw(cfg).get("bounce") is not False


def bounce_reason(res, cfg: dict) -> str:
    """Why a GLM run's hand-off `res` sends its task back to Opus, '' when it does not: `needs_opus` as on the
    code arm (codearm.bounce_reason), or `needs_deep` on any end but done. Model-free; '' with bounce off."""
    from . import codearm, effort
    if not bounce_on(cfg) or not isinstance(res, dict):
        return ""
    if got := codearm.bounce_reason(res):
        return got
    if str(res.get("status") or "") != "done" and effort.wants_deep(res):
        return f"needs deep thinking: {str(res.get(effort.NEEDS_DEEP)).strip()}"[:300]
    return ""


# The hand-off field a GLM run on a code task gives when the task needs no change: without it, a done whose branch
# has no commit of its own did not do the task (empty_done).
NO_CHANGE = "no_change"
NO_COMMIT_LINE = ("\n\nA code task's done needs a commit of its own on your branch (yours or an earlier run's). If the task "
                  f"needs no change (its premise is false, it is already fixed), say why in result.json as `\"{NO_CHANGE}\": "
                  "\"<why>\"`; a done with neither goes back to Opus.\n")
# A task that compares against another commit (a base, an older head): the read-only ways that pass the GLM guard.
COMPARE_LINE = ("\nTo read or run another commit's files, copy them into your scratch folder: `git show <rev>:<path> > "
                '"$TMPDIR/<name>"` or `mkdir -p "$TMPDIR/<dir>" && git archive <rev> [paths] | tar -x -C "$TMPDIR/<dir>"`, '
                "then run there with `PYTHONPATH` set to it. Never use `git worktree`, `git checkout`, `git commit` or "
                "`git stash` outside your own worktree, and keep scratch files under `$TMPDIR`, not `/tmp`.\n")
# Work and commits stay in the worktree the run was given: one it makes itself is outside what the guard allows.
WORKTREE_LINE = ("\nWork and commit only in the worktree you were given. Never run `git worktree add` or work in a copy "
                 "under `/tmp`, even if the task text says to work in your own worktree.\n")
# The three labelled lines a GLM code run's `self_check` carries (handoffcheck.selfcheck_gap reads the labels)
SELF_LABELS = ("holds", "defined", "tests")
SELF_CHECK_LINE = ("\n\n## Before you hand off: three lines in `self_check`\n"
                   "Put each on its own line of `self_check`, with its label:\n"
                   f"- `{SELF_LABELS[0]}:` each \"do not\" or \"no other change\" line of the spec, with the diff hunk "
                   "that shows it holds (`none` when the spec has no such line).\n"
                   f"- `{SELF_LABELS[1]}:` for every ref, tag, key or symbol your change reads or writes, the file:line "
                   "where the harness defines it (`none` when it uses none).\n"
                   f"- `{SELF_LABELS[2]}:` the whole test file of each module you touched, run, with its pass and fail "
                   "counts.\n"
                   "A hand-off without them goes back to you once.\n")


def code_lines(advisor: bool = False) -> str:
    """The prompt blocks a TT-arm run on a code task gets after the task text."""
    from .prereview import PROMPT_LINE
    return size_check(advisor) + SELF_CHECK_LINE + PROMPT_LINE + NO_COMMIT_LINE + COMPARE_LINE + WORKTREE_LINE


def empty_done(res, kind: str, fork: str, head: str) -> str:
    """Why a GLM run's done on a code task is no done, '' when it stands: its branch head `head` is still the
    commit `fork` its worktree started from (no commit of its own, from this run or an earlier one) and its hand-off
    `res` gives no NO_CHANGE reason. Model-free; '' when either commit is unknown."""
    if kind != "code" or not fork or fork != head or not isinstance(res, dict) or res.get("status") != "done":
        return ""
    if str(res.get(NO_CHANGE) or "").strip():
        return ""
    return f"no commit: a done on a code task added no commit past {fork[:12]} and gave no `{NO_CHANGE}` reason"


def contract() -> str:
    """The prompt block a non-code GLM run gets while bounce_on: how to hand its task back (code arm runs get
    codearm.contract)."""
    return ("\n\n## Needs Opus or deep thinking (your exit)\n"
            "You run on the cheaper model. If the task needs a choice its spec does not settle, a root cause you cannot "
            "find, or deeper thinking than you can give, stop and hand it back: write result.json with "
            '`{"status": "blocked", "needs_opus": "<one-line reason>", "summary": "<what you found and did>"}` '
            "(or `needs_deep` in place of `needs_opus`). The task restarts fresh on Opus with your summary as its "
            "previous attempt; no attempt is spent. On that exit never run `ttp push`, `git push` or publish anything.")


def run_lines(cfg: dict, task: dict, routed: dict | None, run_prov: str, note: dict) -> tuple[str, bool]:
    """(the blocks a run's prompt gets for the route it took, whether it runs on a code arm): the bounce contract,
    the ask-Opus switches, the GLM code review lines, the device lines and the guard's deny-list. The daemon's
    dispatch and the bench's GLM arms (benchpack.arm_blocks) both build them here; `note` gets the switches."""
    from . import codearm, deviceplan, glmassist, glmguard
    prompt = ""
    on_arm = bool(routed and routed.get(codearm.KEY) and run_prov == routed["to"])
    if on_arm:   # the arm's run may hand the task back to Opus (codearm.BOUNCE)
        prompt += codearm.contract()
    elif routed and routed.get(KEY) == "glm" and run_prov == routed["to"] and bounce_on(cfg):
        prompt += contract()   # so may a GLM work run (bounce_reason)
    on_glm = on_arm or bool(routed and routed.get(KEY) and run_prov == routed.get("to")
                            and not routed.get("fallback_model"))
    assist = glmassist.for_run(cfg) if on_glm else None
    is_device = deviceplan.device(task, cfg)
    if on_glm and is_device and deviceplan.on(cfg):   # Opus plans, GLM runs only that plan
        assist, note[deviceplan.KEY] = deviceplan.assist(assist, cfg, task), True
    if assist and assist.get("plan_first") and task.get("kind") == "code" and not assist.get("device"):
        assist = {**assist, "code": True}   # its plan adds the acceptance checklist (glmassist.CODE_PLAN)
    if assist:   # ask-Opus switches, logged per run
        note[glmassist.KEY] = assist
        prompt += glmassist.prompt_lines(assist)
    if on_glm and task.get("kind") == "code":
        prompt += code_lines(bool(assist and assist.get("advisor")))
    prompt += deviceplan.glm_lines(task.get("kind") == "code") if note.get(deviceplan.KEY) else deviceplan.prompt_lines(is_device)
    if glmguard.run_env(run_prov, note):   # its TMPDIR is a scratch folder of its own (daemon start_run)
        prompt += f"\n\n{glmguard.deny_list()}\n\n{glmguard.SCRATCH_LINE}\n"
        if task["kind"] in ("code", "harness"):
            prompt += f"\n{glmguard.HANDOFF_LINE}\n"
    return prompt, on_arm


def size_check(advisor: bool = False) -> str:
    """The prompt block a GLM run on a code task gets: the correctness and size reviews its change meets before it
    can land, run by the run itself first. GLM changes fail their first review mostly on correctness (an input the
    new logic mishandles, a spec step done in a weaker form, a trust hole), so with the Opus advisor on its first
    question after the last commit is a correctness review of the final diff, never the size lane."""
    ask = ("Keep one `ttp advise` call for it, after your last commit: write the spec's goal and steps and the ask "
           "for the 3 inputs or cases most likely to make the change wrong or miss a spec step, each with an "
           "example, to a file, then run `{ cat <that file>; git diff <base>..HEAD; } | ttp advise -`. Do the size "
           "review below yourself, not through `ttp advise`: the reviewer reruns it. " if advisor else "")
    return ("\n\n## Before you hand off: the correctness review (most GLM changes fail on it)\n"
            "The reviewer tries to break your change: an input the new logic mishandles, a spec step done in a "
            "weaker form (another source, no refresh, no recheck after a failure), a pattern matching more than it "
            "must, two tasks or callers sharing one record, a stale cache or ref, an older peer rejecting a new "
            "flag, a file any run can write trusted as a grant, a secret reaching text others read. Follow every "
            "changed option, message and value through its real caller: `git grep` callers and old spellings, run "
            "the real parser or command, and reject a fixture the real path cannot produce. When deleting or "
            "condensing tests, compare their assertions and behaviour coverage with the base; line coverage alone "
            "cannot show a lost assertion. " + ask +
            "Reread your diff as that reviewer and put the 3 inputs most likely to break it in your self_check. Add "
            "a test that fails before the fix for each real one, fix it and commit."
            "\n\n## Before you hand off: the size review (your change is failed on these)\n"
            "A separate reviewer asks whether this is the smallest change that solves the task. Reread your own diff "
            "as that reviewer before result.json, and fix what it would flag: a helper, string, rule or table that "
            "exists once already (call it, never copy it); dead code, unused parameters, fields, imports or options; "
            "a layer or fallback the spec did not ask for; comments that narrate history or an incident; a citation "
            "of a spec or id that is not defined where you cite it; a test that passes without your change, asserts "
            "only that some text is present, or repeats a rule another test asserts. Run `ttp slop --diff "
            "<base>..HEAD` and clear what it lists. Keep every fact and behaviour the task needs: cut size, not "
            "correctness. Never widen what a change reads or runs on a device or live service beyond what the spec "
            "names, and bound any new read of one in time."
            "\n\n## Before you hand off: tests and spec steps\n"
            "Tests use tmp_path and monkeypatch, never the real /tmp, /home or ~, nor code whose default paths are "
            "the real ones. Each new test must fail on the base commit: run it there and put the command and its "
            "failing result in your self_check. When you change what a field, function or file holds, or stop "
            "writing one, grep every reader, update it and list the readers in your self_check. Your self_check "
            "names each numbered spec step with done, or not done and why.")


def ring_gate(cfg: dict, project: str, raw: dict | None) -> dict:
    """Apply the `glm_work` release flag (rollout.py) to `cfg`, in place, and return it. The project's own
    `route.glm_work.on` in its project.json wins as written; else the flag decides (off in doubt). With the flag
    off for the project, the device route still follows glm_device (device_only)."""
    from . import deviceplan, rollout
    try:
        if rollout.own_setting(raw, rollout.FLAGS[KEY]["key"]):
            return _scoped(deviceplan.gate(cfg, project, raw), project)
        on = rollout.on(KEY, project, raw)
    except Exception:
        on = False
    g = {**_raw(cfg), "on": on}
    g.pop("device_only", None)
    cfg["route"] = {**(cfg.get("route") or {}), KEY: g}
    deviceplan.gate(cfg, project, raw)
    if not on and deviceplan.settings(cfg)["on"]:
        cfg["route"][KEY] = {**_raw(cfg), "device_only": True}
    return _scoped(cfg, project)


def _scoped(cfg: dict, project: str) -> dict:
    """`cfg` with the scope a re-arm gave `project` (rollout.scope) unless its own `route.glm_work.scope` is set."""
    from . import rollout
    if covered(cfg) and "scope" not in _raw(cfg):
        cfg["route"] = {**cfg["route"], KEY: {**_raw(cfg), "scope": rollout.scope(KEY, project)}}
    return cfg


def holdout(db, cfg: dict) -> float:
    """This project's holdout share now: `holdout_held` once its wave gate said ok, else `holdout`."""
    s = settings(cfg) or {"holdout": HOLDOUT, "holdout_held": HOLDOUT_HELD}
    got = db.kv(HELD_KV)
    return s["holdout_held"] if isinstance(got, dict) and got.get("state") == "ok" else s["holdout"]


def mark_held(db, verdict: dict, now: float | None = None) -> bool:
    """Keep the wave gate's verdict (glmshare.judge) for the holdout; True when the state changed."""
    state = str((verdict or {}).get("state") or "")
    got = db.kv(HELD_KV)
    if isinstance(got, dict) and got.get("state") == state:
        return False
    db.set_kv(HELD_KV, {"state": state, "why": str((verdict or {}).get("why") or "")[:300],
                        "ts": time.time() if now is None else now})
    return True


def coin(task_id, share: float, seed: str = "") -> bool:
    """True: the task is in the Claude holdout (`share` of tasks), the same side for the same task and seed."""
    h = hashlib.sha256(f"glm-work:{seed}:{task_id}".encode()).hexdigest()
    return int(h[:8], 16) % 1000 < share * 1000


def recorded(db, task_id) -> dict | None:
    got = db.kv(f"{ARM_KV}{task_id}")
    return got if isinstance(got, dict) and got.get("arm") in ARMS else None


def arm(db, cfg: dict, task: dict, peek: bool = False) -> dict | None:
    """The task's arm: {"arm": "glm" or "holdout", "why", "share", "ts"}, recorded on its first call (unless
    `peek`); a follow-up takes its lineage's arm. None when the route is off."""
    s = settings(cfg, device=True)
    if not s or not task or not task.get("id"):
        return None
    tid = int(task["id"])
    if got := recorded(db, tid):
        return got
    from . import chaincap
    try:
        ch = chaincap.chain(db, tid) or [task]
    except Exception:
        ch = [task]
    parent = next((a for t in reversed(ch[:-1]) if (a := recorded(db, t["id"]))), None)
    share = holdout(db, cfg)
    if parent:
        got = {"arm": parent["arm"], "why": f"lineage of #{ch[0]['id']}", "share": share}
    else:
        side = coin(tid, share, s["seed"])
        got = {"arm": "holdout" if side else "glm", "why": f"coin at holdout {share:g}", "share": share}
    got["ts"] = time.time()
    if not peek:
        db.set_kv(f"{ARM_KV}{tid}", got)
    return got


INFRA_CAUSES = ("timeout", "failed")   # route.RUN_CAUSES that are the infrastructure's: no GLM miss (escalation)
INFRA_ENDS = ("failed", "timeout", "stalled", "lost", "request_error", "killed")   # a run row's ends with no hand-off


def infra_failed(db, task: dict) -> bool:
    """Whether the task's last worker run ended on the infrastructure (an endpoint error, a crash, a timeout, a
    stall, a kill) with no hand-off: a retry of it is no GLM miss. A run that handed off (even `failed`) or
    ended clean without a hand-off finished its attempt, so its retry is a tier-up on Opus."""
    from .db import load_result
    if not task.get("id") or str(load_result(task.get("result")).get("status") or "") in ("failed", "done", "blocked"):
        return False
    try:
        row = db.one("SELECT status FROM runs WHERE task=? AND role='worker' ORDER BY id DESC LIMIT 1", (task["id"],))
    except Exception:   # in doubt, the old way: core
        return False
    return bool(row) and str(row["status"] or "") in INFRA_ENDS


def _unnegated(rx: re.Pattern, text: str, keep=None) -> bool:
    """`rx` matches in `text` other than after a never, no or not (NEGATED), in a match `keep` passes if given."""
    return any(not NEGATED.search(text[max(0, m.start() - 40):m.start()]) and (keep is None or keep(m))
               for m in rx.finditer(text))


def device_words(task: dict) -> bool:
    """`task`'s title and own_spec (quoted words kept) name a broker job, an ssh or scp call or a machine-ledger
    write: device-side work beside the resources and test words deviceplan.device reads."""
    text = f"{task.get('title') or ''}\n{own_spec(task.get('spec'), words=True)}"
    return bool(BROKER_JOB.search(text) or _unnegated(REMOTE_CMD, text) or _unnegated(MACHINES_CALL, text, _ledger_write))


def _device(task: dict, cfg: dict) -> bool:
    """keeps_core's device keeper: deviceplan.device over `task`'s own words, quoted words kept."""
    from . import deviceplan
    return deviceplan.device({**task, "spec": own_spec(task.get("spec"), words=True)}, cfg)


def _follows_device(db, task: dict, cfg: dict, hops: int = 3) -> bool:
    """A `follows:<id>` continuation runs under the task it finishes ("under #N's spec"), whose resources and steps
    its own spec drops: that task's device work keeps it on core too, up the chain to `hops` tasks."""
    seen = {task.get("id")}
    while db is not None and hops > 0:
        ids = [lb[8:] for lb in task_labels(task) if lb.startswith("follows:") and lb[8:].isdigit()]
        try:
            task = db.task(int(ids[0])) if ids and int(ids[0]) not in seen else None
        except Exception:   # an unreadable chain: the task's own words decide, as before
            return False
        if not task:
            return False
        if _device(task, cfg):
            return True
        seen.add(task.get("id"))
        hops -= 1
    return False


def _ledger_write(m: re.Match) -> bool:
    """A MACHINES_CALL match the guard refuses: glmguard.read_only does not call its words a read."""
    from . import glmguard
    words = m[1].split()
    return not glmguard.read_only([w for w in words if w[:1] != "-"], [w for w in words if w[:1] == "-"])


def _foreign_harness(m: re.Match, db) -> bool:
    """A HARNESS_PATH match in another project's tt-project folder than `db`'s own (known only with `db`)."""
    from . import glmguard
    own = os.path.realpath(Path(db.path).parent.parent) if db is not None else ""
    d = os.path.realpath(os.path.expanduser(m[1]))
    return bool(own) and d != own and glmguard.project_dir(Path(d))


def _goal_line(task: dict) -> str:
    """`task`'s title and the first line of its own words: what the task is for, apart from later steps."""
    lines = [ln for ln in own_spec(task.get("spec")).splitlines() if ln.strip()]
    if lines and GOAL_HEADER.match(lines[0]):
        lines = lines[1:]   # a bare 'Goal:' header: the goal is the line below it
    spec = lines[0] if lines else ""
    return f"{task.get('title') or ''}\n{spec}"


def plan_check_skips(reason: str) -> bool:
    """Whether a read-only planned check may skip this Claude-stay reason; only the person keep is safe to skip."""
    return reason == "person"


# What a single-defect code repair says (scope `single_defect`): restore, deflake or fix one named nit or regression.
SINGLE_FIX = re.compile(
    r"(?i)\b(?:restor(?:e|es|ing)|re-?add(?:s|ing)?|put\s+back|de-?flak\w*|flak(?:y|iness)|typos?|nits?|nitpicks?"
    r"|fix(?:es|ing)?\b[^\n.]{0,30}?\b(?:regression|off-by-one|failing|broken|crash))\b")
# A numbered or `Part N` step line: two of them are several requirements, not one defect.
STEP_LINE = re.compile(r"(?im)^[ \t>*#-]*(?:\d+[.)]|(?:part|step)\s+\d+\b)")
# Prose that adds a second requirement: also, as well, both, edge or error paths, or a count of things to fix.
MORE_WORK = re.compile(r"(?i)\b(?:also|additionally|as\s+well|in\s+addition|both|edge\s+cases?|error\s+paths?"
                       r"|(?:two|three|four|several|multiple|many|each|every)\s+(?:things|defects|bugs|issues|fixes|cases|places))\b")
# The cuts to the test suite, new rule or verdict logic and outside-repo input that make a change more than a repair.
TEST_TRIM = re.compile(r"(?i)\b(?:delet\w+|remov\w+|drop\w*|trim\w*|prun\w+|cut)\b[^\n.]{0,50}?\b(?:tests?|test\s+cases?|assertions?)\b"
                       r"|\bnet\s+test\s+(?:deletion|removal|loss)\b")
NEW_LOGIC = re.compile(r"(?i)\b(?:add|adds|adding|introduc\w+|implement\w*|creat\w+|new)\b[^\n.]{0,40}?"
                       r"\b(?:rules?|verdicts?|gates?|classifiers?|detectors?|heuristics?|polic(?:y|ies))\b|\bverdict\s+logic\b")
OUTSIDE_INPUT = re.compile(r"(?i)\b(?:port|cherry-?pick|backport|salvage)\w*\b[^\n.]{0,60}?\b(?:pr|pull\s+request|patch|diff|branch|upstream)\b"
                           r"|/pull/\d+|\bpull\s+request\s+#?\d+|\bPR\s*#?\d+|https?://")


def scope_keeps(task: dict, cfg: dict) -> str:
    """Why the project's scope keeps a code `task` on Claude ('' when it fits or the scope is `all`). With scope
    `single_defect` only a one-defect repair goes to the TT arm: its title or goal restores, deflakes or fixes one
    nit (SINGLE_FIX), and its own words hold no second requirement (STEP_LINE, MORE_WORK), test deletion (TEST_TRIM), new rule
    or verdict logic (NEW_LOGIC) or outside-repo input such as a PR to port (OUTSIDE_INPUT). A task none of these
    places goes to Claude. Model-free; other kinds are not read."""
    if scope(cfg) != "single_defect" or str(task.get("kind") or "") != "code":
        return ""
    text, own = f"{task.get('title') or ''}\n{own_spec(task.get('spec'))}", own_spec(task.get("spec"))
    if len(STEP_LINE.findall(own)) > 1 or _unnegated(MORE_WORK, text):
        return "scope: more than one requirement, not a single defect"
    for rx, what in ((TEST_TRIM, "removes tests"), (NEW_LOGIC, "adds rule or verdict logic"),
                     (OUTSIDE_INPUT, "takes input from outside the repo")):
        if _unnegated(rx, text):
            return f"scope: {what}, not a single-defect repair"
    return "" if SINGLE_FIX.search(_goal_line(task)) else "scope: not placed as a single-defect repair"


def keeps_core(db, cfg: dict, task: dict, tier: str, cls: str | None = None, picked: dict | None = None) -> str:
    """Why a run of `task` stays on the core provider on a covered project ('' when GLM may take it). Model-free,
    in order: coordinator, plan and review runs, deep, a provider or model pin, outside text
    (untrusted_input), a tier-up retry after a finished attempt (infra_failed: not one after a crash, timeout or
    endpoint error, though a recorded fallback pins the task to core, route.fell_back_before), a GLM bounce (needs Opus or deep), a run that talks to a person (`reply_chat` with
    person_writeup off, or an instruction to post, comment or notify with the outward-drafts redirect off: with
    them on, Opus writes the words and GLM does the work; a task whose goal line opens with a post goes to Opus either way), a task titled as a review of another, optimization or
    design work, a publish to an outside branch (publishes) or a merge, land or promote of one (MERGES), a commit
    in the harness tree (HARNESS_COMMIT: the guard refuses every such write; a harness task's notes-file edit or temporary-worktree removal, OUTSIDE_WORKTREE), the GLM guard's own files
    (glmguard.GUARD_FILE, its source files GUARD_SOURCE in the own words or a Where line: a run that works on them meets the guard's tamper rule), any other step the guard refuses a GLM run
    (glmguard.named_steps: a ttp control call, the project's database, a device reset), device work (a broker job, a smoke on a named host, or an ssh or machine-ledger
    command too, REMOTE_CMD and MACHINES_CALL; with glm_device on it runs on GLM under an Opus plan, deviceplan.py), urgent (only with keep_urgent), a kind off the list.
    The design and judgment keepers read the title and own_spec; the publish
    and device keepers the title and own_spec with quoted words kept (a quoted command is the task's own),
    besides its resources."""
    from . import codearm, effort, modelpick, untrusted, urgent
    kind = str(task.get("kind") or "")
    if cls == "coordinator" or kind in ("plan", "review"):
        return kind if kind in ("plan", "review") else "coordinator"
    labels = task_labels(task)
    if tier == "deep" or any(lb in ("user_deep", "needs_deep") for lb in labels) or effort.wants_deep(task.get("result")):
        return "deep"
    if str(task.get("provider") or "") or str(task.get("model") or ""):
        return "pin"
    if (untrusted.labelled(task) or modelpick.UNTRUSTED in labels) and not untrusted_ok(cfg):
        return "untrusted"
    if (picked or {}).get("by") == "retry" and not infra_failed(db, task):
        return "retry"   # GLM finished and the work failed: Opus
    if task.get("id") and codearm.bounced(db, task["id"]):
        return "bounced"
    # A `conclusion:` line alone keeps nothing: that hand-off reaches only the Opus coordinator. A chat reply
    # stays on core only with person_writeup off (else Opus writes the post, writeup.py); an instruction to post
    # only with the outward-drafts redirect off (else the post is a draft the Opus coordinator relays, glmguard.py).
    if task.get("reply_chat") and not person_writeup(cfg):
        return "person"
    if why := spec_keeps(task, cfg, db):
        return why
    s = settings(cfg) or {}
    if s.get("keep_urgent") and urgent.is_urgent(task):
        return "urgent"
    if kind not in s.get("kinds", KINDS):
        return f"kind {kind or 'none'}"
    return ""


def spec_keeps(task: dict, cfg: dict, db=None) -> str:
    """The keepers of keeps_core that read only the task (its title, spec and resources) and `cfg`, in its order: why
    the router keeps `task` on core from what it says ('' when none does). Without `db` a device task is read from its
    own words and resources only. A bounce of a task this keeps was a routing miss, not the arm's (glmshare.quality)."""
    from . import codearm, deviceplan, glmguard
    kind = str(task.get("kind") or "")
    text = raw = f"{task.get('title') or ''}\n{task.get('spec') or ''}"   # raw: a steer's notes count too (the refusals they name)
    if PERSON.search(text) and not drafts_on(cfg) or any(map(PERSON.match, _goal_line(task).splitlines())):
        return "person"   # a task whose goal line opens with an outward post runs on Opus whatever the redirect
    if kind in ("question", "work") and REVIEW_TITLE.search(str(task.get("title") or "")):
        return "review"
    goal = own_words(task)
    if DESIGN.search(goal) or codearm.JUDGMENT.search(goal):
        return "design"
    own = {**task, "spec": own_spec(task.get("spec"), words=True)}
    if publishes(f"{task.get('title') or ''}\n{own['spec']}"):
        return "publish: pushes to an outside branch (GLM never publishes)"
    if _unnegated(MERGES, f"{task.get('title') or ''}\n{own['spec']}"):
        return "publish: merges, lands or promotes a branch (GLM never publishes)"
    text = f"{task.get('title') or ''}\n{own['spec']}"
    if _unnegated(HARNESS_COMMIT, text):
        return "harness: the run commits in the harness tree, which its worktree does not hold"
    if _unnegated(LIVE_WRITE, text):
        return "guard: the task writes a live copy (a live bin, checkout or refs), which the GLM guard refuses, so it runs on Opus"
    if _unnegated(CONNECTOR_READ, text):
        return "guard: the task reads through a connector (Slack, Jira, a GitHub search), which the GLM guard refuses, so it runs on Opus"
    if kind == "harness" and _unnegated(OUTSIDE_WORKTREE, own_words(task)):
        return "harness: the run writes outside its worktree, which the guard refuses"
    where = "\n".join(WHERE_LINE.findall(str(task.get("spec") or "")))   # a Where line below Context counts too
    if _unnegated(glmguard.GUARD_FILE, text) or _unnegated(GUARD_SOURCE, f"{text}\n{where}"):
        return "guard: the run works on the GLM guard's own files, which a GLM run may not touch"
    if not deviceplan.on(cfg) and (_device(task, cfg) or db is not None and _follows_device(db, task, cfg)):
        return "device"   # with glm_device on, a device task runs on GLM under an Opus plan (deviceplan.py)
    for rx, keep, what in ((glmguard.SERVICE_RE, None, "a service stop, start or restart"),
                           (MACHINES_CALL, _ledger_write, "a machine-ledger write"),
                           (SCRATCH_TREE, None, "a bench or replay scratch tree"),
                           (HARNESS_PATH, lambda m: _foreign_harness(m, db), "another project's harness path")):
        if _unnegated(rx, raw, keep):
            return f"guard: the task names {what}, which the GLM guard may refuse, so it runs on Opus"
    step = next((w for pos, w in glmguard.named_steps(text, not deviceplan.on(cfg))
                 if not NEGATED.search(text[max(0, pos - 40):pos])), "")
    if step:
        return f"guard: the task needs a step the GLM guard refuses ({step}), so it runs on Opus"
    return scope_keeps(task, cfg)


def talks_to_person(task: dict) -> bool:
    """`task` answers a chat (`reply_chat`) or its title or spec tells it to post to a person (PERSON)."""
    return bool(task.get("reply_chat") or PERSON.search(f"{task.get('title') or ''}\n{task.get('spec') or ''}"))


def fallback(cfg: dict, why: str, db=None, after: int | None = None, task: dict | None = None) -> dict | None:
    """The model a glm_work run that cannot start on the endpoint (`why`, the route entry's fallback) takes on
    core: {"provider", "model", "effort"}, or None when `why` is no endpoint refusal (it starts on core as is).
    A `rerun` after the task's own run (`after`) was refused its model mid-run is that refusal. A task that
    answers a chat or is told to post to a person (PERSON) keeps its tier's model: the fallback run's own text
    would reach the person."""
    s, task = settings(cfg), task or {}
    if not s or talks_to_person(task):
        return None
    if why == "rerun" and db is not None and after:
        from . import route
        row = db.one("SELECT note FROM runs WHERE id=?", (after,))
        why = (route.of(row["note"]) or {}).get("fallback") if row else ""
    return dict(s["fallback"]) if why in FALLBACK_ON else None


def log_hour(db, why: str, wait_s: float | None = None, now: float | None = None) -> None:
    """Count one routed start for this hour: `why` its fallback ('none': it ran on the endpoint), `wait_s`
    the seconds it waited for room. Kept HOUR_KEEP hours."""
    now = time.time() if now is None else now
    hour = time.strftime("%Y-%m-%dT%H", time.gmtime(now))
    got = db.kv(f"{HOUR_KV}{hour}")
    got = got if isinstance(got, dict) else {"starts": 0, "fallbacks": {}, "wait_s": 0.0}
    got["starts"] = int(got.get("starts") or 0) + 1
    if why and why != "none":
        fb = got.get("fallbacks") if isinstance(got.get("fallbacks"), dict) else {}
        fb[why] = int(fb.get(why) or 0) + 1
        got["fallbacks"] = fb
    got["wait_s"] = round(float(got.get("wait_s") or 0) + float(wait_s or 0), 1)
    db.set_kv(f"{HOUR_KV}{hour}", got)
    old = time.strftime("%Y-%m-%dT%H", time.gmtime(now - HOUR_KEEP * 3600))
    try:
        db.x("DELETE FROM kv WHERE key LIKE ? AND key < ?", (f"{HOUR_KV}%", f"{HOUR_KV}{old}"))
    except Exception:
        pass


def hours(db, n: int = 24) -> list[dict]:
    """The last `n` hours' counts, newest first: {"hour", "starts", "fallbacks", "wait_s"}."""
    try:
        rows = db.q("SELECT key, value FROM kv WHERE key LIKE ? ORDER BY key DESC LIMIT ?", (f"{HOUR_KV}%", n))
    except Exception:
        return []
    out = []
    for r in rows:
        try:
            v = json.loads(r["value"])
        except (TypeError, ValueError):
            continue
        if isinstance(v, dict):
            out.append({"hour": r["key"][len(HOUR_KV):], **v})
    return out
