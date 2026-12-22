#!/bin/bash
# session.sh RUNDIR start|resume|restore|stop [ARG] : the run's Claude session in tmux, with the values in RUNDIR/run.vars.
#   start  (launch.sh, as a user service): open tmux with the prompt as first message.
#   resume CAUSE (watch.sh): Claude exited and its pane is a shell: restart it there with its history.
#   restore CAUSE (watch.sh, as a user service): the whole tmux session is gone (e.g. killed by the out-of-memory
#     guard): open a new one with Claude and its history.
#   stop [GRACE_S [WHY]] (you, the setup session, or watch.sh at the budget): ask the run to wrap up (free the boards,
#     update and commit REPORT.md); after GRACE_S (default 420) or once the boards are free and it is idle, end what
#     still holds the boards, write COST.md and a final PULSE line, close the session, stop the services.
# Both first mark the checkout as trusted in the Claude config, so the folder-trust dialog never appears (its default
# answer is "No, exit").
RD=$1
# shellcheck source=/dev/null
. "$RD/run.vars"   # RUN CK CB CM CE CCD HF_TOKEN_PATH RUN_ENV NO_VENV
export HF_TOKEN_PATH   # a user service does not inherit launch.sh's environment
export TMUX_TMPDIR=$RD/tmux PATH=$HOME/.local/bin:$PATH CLAUDE_CODE_ENABLE_AWAY_SUMMARY=0   # no session recaps: nobody reads the run's screen
[ -n "$CCD" ] && export CLAUDE_CONFIG_DIR=$CCD
FLAGS="--plugin-dir $RD/kit --permission-mode auto --model $CM --effort $CE -n $RUN"
python3 - "$CK" <<'PY'
import json, os, sys
f = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json") if os.environ.get("CLAUDE_CONFIG_DIR") \
    else os.path.expanduser("~/.claude.json")
d = json.load(open(f)) if os.path.exists(f) else {}
for p in {sys.argv[1], os.path.realpath(sys.argv[1])}:   # the path as given and with symlinks resolved
    d.setdefault("projects", {}).setdefault(p, {})["hasTrustDialogAccepted"] = True
json.dump(d, open(f, "w"), indent=2)
PY
case ${2:-} in
start)
  cd "$CK" || exit 1
  # shellcheck disable=SC2163,SC2086  # RUN_ENV holds NAME=value words
  [ -n "$RUN_ENV" ] && export $RUN_ENV
  # shellcheck source=/dev/null
  [ -z "$NO_VENV" ] && [ -f python_env/bin/activate ] && source python_env/bin/activate
  exec tmux new-session -d -s "$RUN" -x 200 -y 50 "$CB $FLAGS \"\$(cat $RD/prompt.md)\"; exec bash";;
restore)
  cd "$CK" || exit 1
  # shellcheck disable=SC2163,SC2086  # RUN_ENV holds NAME=value words
  [ -n "$RUN_ENV" ] && export $RUN_ENV
  # shellcheck source=/dev/null
  [ -z "$NO_VENV" ] && [ -f python_env/bin/activate ] && source python_env/bin/activate
  exec tmux new-session -d -s "$RUN" -x 200 -y 50 "$CB --continue $FLAGS 'Session restarted after ${3:-its loss}; continue.'; exec bash";;
resume)
  tmux send-keys -t "$RUN" -l "cd $CK && $CB --continue $FLAGS 'Session restarted after ${3:-an exit}; continue.'"
  tmux send-keys -t "$RUN" Enter;;
stop)
  GRACE=${3:-420} WHY=${4:-Stop requested by the user}
  ts(){ date -u +%FT%TZ; }
  held(){ lsof -a -u "$USER" -t /dev/tenstorrent/* 2>/dev/null | sort -u | tr '\n' ' '; }
  busy(){ tmux capture-pane -p -t "$RUN" 2>/dev/null | grep -v '^[[:space:]]*$' | tail -2 | grep -q 'esc to interrupt'; }
  if tmux has-session -t "$RUN" 2>/dev/null; then
    tmux send-keys -t "$RUN" -l "$WHY: wrap up now. Within $((GRACE / 60)) minutes: stop your evals, servers and device jobs so the boards are free; leave the branch on the last version you kept (accuracy within bounds, served-check passed; it need not have run the evals), with unfinished work on a separate branch; make REPORT.md and the status line describe that version, which version each eval score belongs to, and what is not done; commit. Start nothing new."
    tmux send-keys -t "$RUN" Enter
    end=$(( $(date +%s) + GRACE )) quiet=0; sleep 30
    while [ "$(date +%s)" -lt $end ]; do
      if [ -z "$(held)" ] && ! busy; then quiet=$((quiet + 1)); [ $quiet -ge 3 ] && break; else quiet=0; fi
      sleep 10
    done
  fi
  p=$(held)
  # shellcheck disable=SC2086,SC2046  # held prints several pids
  if [ -n "$p" ]; then kill $p 2>/dev/null; sleep 10; kill -9 $(held) 2>/dev/null
    echo "$(ts) stop: ended processes still holding the boards: $p" >> "$RD/ATTENTION"; fi
  python3 "$RD/run_cost.py" --checkout "$CK" ${CCD:+--config "$CCD"} > "$RD/COST.md" 2>&1
  # shellcheck disable=SC2012
  r=$(ls -t "$CK"/models/autoports/*/REPORT.md 2>/dev/null | head -1)
  st=$([ -n "$r" ] && grep -m1 -i status "$r" | cut -c1-300)
  cost=$(head -1 "$RD/COST.md" | grep -o '\$[0-9,]*' | head -1)
  echo "$(ts) run finished ($WHY): ${st:-no status line} · ${cost:-?} API-equivalent (COST.md) · report ${r:-none}" >> "$RD/PULSE"
  pp=$(tmux display -p -t "$RUN" '#{pane_pid}' 2>/dev/null)   # end Claude itself: closing tmux alone can leave it running
  [ -n "$pp" ] && { pkill -P "$pp" 2>/dev/null; sleep 5; pkill -9 -P "$pp" 2>/dev/null; }
  tmux kill-session -t "$RUN" 2>/dev/null
  systemctl --user stop "bringup-$RUN" 2>/dev/null
  systemctl --user stop "watch-$RUN" 2>/dev/null;;   # last: the watcher may be the caller
*) echo "usage: session.sh RUNDIR start|resume|restore|stop [ARG]" >&2; exit 2;;
esac
