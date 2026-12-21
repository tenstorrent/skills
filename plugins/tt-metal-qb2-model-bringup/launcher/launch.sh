#!/bin/bash
# launch.sh run.env : starts a bring-up on this host. Checks what is missing; fills the run folder (kit, prompt,
# run_spec.json with started_at, scripts, run.vars). LAUNCH=here stops there: the setup session runs the prompt itself.
# Otherwise it starts the run's Claude session (session.sh) as a service and
# waits until it is working (a dialog or no start in 5 min fails loudly); then starts the watcher (watch.sh).
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd); KIT=$(dirname "$D")
# shellcheck source=/dev/null
source "${1:?usage: launch.sh run.env}"
CK=${CHECKOUT:-$WORK/tt-metal} RD=${RUNBASE:-$WORK/runs}/$RUN IN=${RUN_SPEC:-$KIT/run_spec.json}
CTR=$(grep -o 'bringup-[A-Za-z0-9_.-]*' "$WORK/claude-ctr" 2>/dev/null | head -1 || true)   # prep.sh's container, if any
CB=${CLAUDE_BIN:-$([ -n "$CTR" ] && echo "$WORK/claude-ctr" || echo claude)}
CCD=${RUN_CLAUDE_CONFIG:-${CLAUDE_CONFIG_DIR:-}}       # the run uses this session's Claude login
export TMUX_TMPDIR=$RD/tmux HF_TOKEN_PATH=${HF_TOKEN_PATH:-$HOME/.cache/huggingface/token}

# 1. what is missing (all listed, then stop)
bad=0; no(){ echo "MISSING: $*"; bad=1; }
H=; [ "${LAUNCH:-here}" = here ] && H=1   # here: no tmux session, no Claude started
for c in $([ -z "$H" ] && echo tmux) jq git python3; do command -v $c >/dev/null || no "$c on this host"; done
[ -z "$H" ] && tmux has-session -t "$RUN" 2>/dev/null && no "a new run name: a run named $RUN is already running"
[ -e "$CK/.git" ] || no "checkout at $CK (run prep.sh)"
${CTR:+docker exec $CTR} test -x "$CK/python_env/bin/python" || no "python_env in $CK (run prep.sh)"
lsof /dev/tenstorrent/* >/dev/null 2>&1 && no "free boards; in use by: $(lsof /dev/tenstorrent/* | awk 'NR>1{print $1"/"$2}' | sort -u | tr '\n' ' ')"
[ -n "$H" ] || [ -f "${CCD:-$HOME/.claude}/.credentials.json" ] || no "Claude login (claude auth login)"
grep -qiE '"(deep-?)?swe' "$IN" && ! docker info >/dev/null 2>&1 && no "Docker for $USER (SWE-style evals run each task in a container)"
for r in "model:$HF_MODEL" $(grep -q '"gpqa' "$IN" && echo dataset:Idavidrein/gpqa) \
         $(grep -qi '"deep-\?swe' "$IN" && echo dataset:datacurve/deep-swe); do   # gated eval datasets: terms accepted
  ${CTR:+docker exec -i -e HF_TOKEN_PATH $CTR} "$CK/python_env/bin/python" - "$r" 2>/dev/null <<'PY' || no "Hugging Face access to ${r#*:} (hf auth login; accept the terms on its page if gated)"
import sys; from huggingface_hub import HfApi
t, n = sys.argv[1].split(":", 1); HfApi().auth_check(n, repo_type=t)
PY
done
awk '/MemAvailable/{printf "RAM available %.0f GB\n", $2/1048576}' /proc/meminfo
df -BG --output=avail "$CK" | tail -1 | awk '{print "disk free", $1; if ($1+0 < 150) print "WARNING: under 150 GB free; SWE pulls one image per task"}'
loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes || echo "WARNING: no linger: the run stops at logout (sudo loginctl enable-linger $USER)"
[ $bad = 0 ] || exit 2

# 2. the run folder, and the settings and cost script in the checkout
mkdir -p "$RD/kit" "$RD/tmux" "$CK/bringup"
tar -C "$KIT" --exclude=.git --exclude=launcher --exclude=CLAUDE.md --exclude=skills/start-bringup -cf - . | tar -C "$RD/kit" -xf -
sed "s#HF_MODEL#$HF_MODEL#g" "$KIT/prompt.md" > "$RD/prompt.md"
[ -z "${PROMPT_EXTRA:-}" ] || { echo; cat "$PROMPT_EXTRA"; } >> "$RD/prompt.md"
jq --arg t "$(date -u +%FT%TZ)" '. + {started_at: $t}' "$IN" > "$RD/run_spec.json"
[ -f "$CK/bringup/run_spec.json" ] || cp "$RD/run_spec.json" "$CK/bringup/"; cp "$D/run_cost.py" "$CK/bringup/"
cp "$D/session.sh" "$D/watch.sh" "$D/wait_pulse.sh" "$D/run_cost.py" "$RD/"
printf '%s=%q\n' RUN "$RUN" CK "$CK" CB "$CB" CM "${RUN_MODEL:-claude-opus-5-5}" CE "${RUN_EFFORT:-medium}" \
  CCD "$CCD" RUN_ENV "${RUN_ENV:-}" NO_VENV "${NO_VENV:-}" > "$RD/run.vars"

[ -z "$H" ] || { printf '\nEnvironment: in this checkout, with python_env activated and %s set.\n' "${RUN_ENV:-nothing else}" >> "$RD/prompt.md"
  echo "ready to run here: prompt $RD/prompt.md, spec $CK/bringup/run_spec.json"; exit 0; }

# 3. the session (outlives logout), then the watcher once it works
systemd-run --user --unit="bringup-$RUN" --property=Type=forking --property=KillMode=none --collect \
  bash "$RD/session.sh" "$RD" start
for _ in $(seq 60); do
  sleep 5; P=$(tmux capture-pane -p -t "$RUN" 2>/dev/null || true)
  if echo "$P" | grep -q 'esc to interrupt'; then
    systemd-run --user --unit="watch-$RUN" --collect bash "$RD/watch.sh" "$RD"
    echo "run is working. Attach: TMUX_TMPDIR=$RD/tmux tmux attach -t $RUN; progress: $RD/PULSE, problems: $RD/ATTENTION"
    exit 0
  fi
  echo "$P" | grep -Eq 'Enter to confirm|Esc to cancel|Do you want to|\(y/n\)|trust this folder' && break
done
echo "$P" | tail -25
echo "FAILED: the run is not working (dialog above, or no start in 5 min). Attach: TMUX_TMPDIR=$RD/tmux tmux attach -t $RUN"
echo "Once it works, start the watcher: systemd-run --user --unit=watch-$RUN --collect bash $RD/watch.sh $RD"
exit 1
