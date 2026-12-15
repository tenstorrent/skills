# Unattended runs with Claude Code

`scripts/claude_multigoal.py` runs the same goal prompts as `scripts/multigoal` (Codex) by driving
headless Claude Code sessions (`claude -p`). Use it for text (and any other `*.txt` goal list) when no
Codex is available. For vision contracts use `cv_multigoal.py`, which still launches the Codex runner.

```bash
python "$TT_MODEL_BRINGUP_ROOT/scripts/claude_multigoal.py" \
  "$TT_MODEL_BRINGUP_ROOT"/prompts/model_bringup_multigoal/0[1-5]*.txt \
  --repo "$PWD" --log-dir /localdev/$USER/model_bringup/bringup/<model>/<run-id> \
  --replace HF_MODEL=org/model --replace MODEL_DIR=models/autoports/org_model \
  --contract MODEL_DIR/doc/model_contract.json --devices 0,1,2,3 \
  --max-usd 150 --stage-timeout-min 480 --keepalive-cmd '<command that extends the reservation>'
```

Add `--dry-run` first: it expands every prompt and lists the stages and check scripts without starting Claude.

## What it does per stage
1. One Claude session per stage: runner preamble + the goal text (the leading `/goal` removed).
2. The agent ends with `STAGE_COMPLETE` (all requirements met, stage review clean-pass) or
   `STAGE_BLOCKED: <reason>` (the goal's own stop rule). A reply with neither is resumed with a
   "continue" message, up to `--max-continues` times, in the same session.
3. The stage's `.check.sh` runs with the multigoal exit codes (0 pass, 1 advisory, 2 critical). A failure
   resumes the session with the check log as a bug report, up to `--check-retries`.
4. The bring-up log gets `stage_start`, `gate` (check results) and `stage_end` events by `runner`, plus token
   usage from the session transcripts. See [bring-up log](bringup-log.md).
5. Every tool call is audited for contract-forbidden read roots and for `git push`, new remotes, `ird`, `gh pr|repo|api`;
   the same things are denied through `--settings`. A hit stops the run (`audit-violation`).
6. The first stage that does not complete stops the run. `state.json` and `STATUS.md` in the log directory record it.
   Rerun the same command with the same `--log-dir` to continue: completed stages are skipped and an open stage resumes
   its session.

## Hardware
`--devices` lists every device the agent must lock together; the preamble tells the agent to run device commands with
`bringup_log.py devrun --device <list> ...`, which takes the per-device locks in ascending order and sets
`TT_VISIBLE_DEVICES`. `devrun --timeout SECONDS` kills a command (whole process group) that does not return and releases the locks (exit 124); the preamble tells the agent to pass it (`--devrun-timeout`, default 3600) because a device run that never returns holds the boards and can wedge them. The agent may not reserve, release or extend machines. Pass `--keepalive-cmd` (run every
`--keepalive-min` minutes, default 60) for a command that extends the reservation; failures go to `keepalive.log` and never stop the run.

## Moving a run to another machine
Copy the log directory (without `scratch/`) to the same path on the new host and rerun the same command there with `--resume-note FILE`
saying what changed. A stage that ended `blocked` is resumed in its recorded session (the transcripts live in the shared home).

## Limits
- The deny rules and the audit block the obvious routes; there is no filesystem sandbox.
- `--max-usd` and `--stage-timeout-min` apply to each Claude invocation, not to the whole stage; read `STATUS.md` for cost.
- The completion marker is the agent's claim. The check scripts and the stage review are the evidence.
