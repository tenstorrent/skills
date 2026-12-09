#!/bin/bash
# watch.sh RUNDIR : the run's watcher, a user service started by launch.sh. Plain shell, no model. Every 5 min:
# - Claude exited (its pane's shell runs nothing), or the whole tmux session is gone (e.g. the out-of-memory guard):
#   restart it with its history (session.sh resume / restore), at most 3 times in all; ATTENTION for each.
# - a dialog on screen (a permission prompt, ...): never answered here; an ATTENTION line asks the setup session to deal
#   with it.
# - idle at its prompt for 15 min with nothing running: one line typed in, with the time and budget used.
# - hourly: one line to PULSE (status line, how long ago the last commit was, tokens spent so far as API-equivalent $). A long eval running before
#   the gate (half of budget_hours, unless decode reached dram_util_target): a speed note typed in, information only.
# - stalled: for 60 min no model call (no transcript written), nothing on the boards and no CPU work of the run's user:
#   a hung foreground command is interrupted (Esc) and one line typed in; still stalled an hour later, an ATTENTION
#   line asks the setup session to find what is stuck and unblock it. Idle at its prompt with nothing running an hour
#   after the idle line (finished early?): an ATTENTION line with its status line, for the setup session.
# - at budget_hours: session.sh stop with an hour to wrap up (boards freed, COST.md, final PULSE line, all closed).
# Typed lines say they are automated; nothing is typed while a dialog or a shell is on the run's screen.
RD=$1
# shellcheck source=/dev/null
. "$RD/run.vars"   # RUN CK CCD ...
export TMUX_TMPDIR=$RD/tmux
STEP=${W_STEP:-300} HOUR=${W_HOUR:-3600} IDLE=${W_IDLE:-900} STALL=${W_STALL:-3600}   # seconds (overridable for tests)
IN=$RD/run_spec.json
S=$(date -d "$(jq -r .started_at "$IN")" +%s); B=$(jq -r .budget_hours "$IN")
HALF=$(awk -v s="$S" -v b="$B" 'BEGIN{printf "%d", s+b*1800}'); END=$(awk -v s="$S" -v b="$B" 'BEGIN{printf "%d", s+b*3600}')
TGT=$(jq -r '.dram_util_target | "\(.util*100|round)% of the DRAM floor at batch \(.batch), context \(.context)"' "$IN")
TGTP=$(jq -r '.dram_util_target.util*100' "$IN")
LONG=$(jq -r '.long_evals[]' "$IN" | sed 's/\([a-z]\)\([0-9]\)/\1-?\2/' | paste -sd'|')   # gpqa198 -> gpqa-?198
DIALOG='Enter to confirm|Esc to cancel|Do you want to|Allow this|\(y/n\)|❯ 1\.|trust this folder'

ts(){ date -u +%FT%TZ; }
hm(){ date -u -d @"$1" +%H:%MZ; }
pulse(){ printf '%s %s\n' "$(ts)" "$*" >> "$RD/PULSE"; }
attn(){ printf '%s %s\n' "$(ts)" "$*" >> "$RD/ATTENTION"; pulse "NEEDS ATTENTION: $*"; }
say(){ tmux send-keys -t "$RUN" -l "Automated check (not from the user): $*"; tmux send-keys -t "$RUN" Enter; }
used(){ awk -v n="$(date +%s)" -v s="$S" 'BEGIN{printf "%.1f", (n-s)/3600}'; }
# shellcheck disable=SC2012
report(){ ls -t "$CK"/models/autoports/*/REPORT.md 2>/dev/null | head -1; }
TR=${CCD:-$HOME/.claude}/projects/$(realpath "$CK" | sed 's/[^a-zA-Z0-9]/-/g')   # the run's transcripts (and worktrees: TR*)
# activity in the last step: a transcript written (a model call), a process on the boards, or >10 s CPU in a process of yours
active(){ [ -n "$(find "$TR"* -name '*.jsonl' -mmin -$((STEP / 60 + 1)) 2>/dev/null | head -1)" ] && return 0
  [ -n "$(lsof -t /dev/tenstorrent/* 2>/dev/null | head -1)" ] && return 0
  ps -u "$USER" -o pid=,times=,comm= | awk '$3 !~ /^(claude|node)$/' > "$RD/.cpu_now"
  local b; b=$(awk 'NR==FNR{p[$1]=$2; next} ($1 in p) && $2 - p[$1] > 10 {print 1; exit}' "$RD/.cpu_prev" "$RD/.cpu_now" 2>/dev/null)
  mv "$RD/.cpu_now" "$RD/.cpu_prev"; [ -n "$b" ]; }
status(){ local r; r=$(report); [ -n "$r" ] && grep -m1 -i 'status' "$r" | sed 's/^[^A-Za-z]*//' | cut -c1-300; }

resumes=0 idle0='' nudged='' said_dialog='' last_hour=$S quiet0='' stall_step=0
while sleep "$STEP"; do
  now=$(date +%s)
  # the budget: an hour to wrap up, then the same stop as a soft stop (boards freed, COST.md, session closed)
  [ "$now" -ge "$END" ] && { pulse "budget reached"; exec bash "$RD/session.sh" "$RD" stop "$HOUR" "Budget reached"; }
  if ! tmux has-session -t "$RUN" 2>/dev/null; then
    if [ $resumes -lt 3 ]; then resumes=$((resumes + 1)) quiet0='' idle0=''
      systemctl --user stop "bringup-$RUN" 2>/dev/null
      systemd-run --user --unit="bringup-$RUN" --property=Type=forking --property=KillMode=none --collect \
        bash "$RD/session.sh" "$RD" restore "its tmux session was lost at $(hm "$now") (killed, e.g. by the out-of-memory guard)" >/dev/null 2>&1
      attn "the run's tmux session was gone; restarted it with its history ($resumes of 3)"
    elif [ $resumes = 3 ]; then resumes=4; attn "the run's tmux session is gone again; not restarted after 3 restarts: setup session, restart it or end the run"; fi
    continue
  fi
  P=$(tmux capture-pane -p -t "$RUN" | grep -v '^[[:space:]]*$' | tail -15)   # the bottom: prompt, footer, dialogs
  # Claude exited: the pane's shell runs nothing (right after start the pane is a shell running Claude as a child)
  if [ -z "$(pgrep -P "$(tmux display -p -t "$RUN" '#{pane_pid}')")" ]; then
    if [ $resumes -lt 3 ]; then resumes=$((resumes + 1))
      bash "$RD/session.sh" "$RD" resume "an exit at $(hm "$now")"
      attn "Claude had exited; restarted with its history ($resumes of 3)"
    elif [ $resumes = 3 ]; then resumes=4; attn "Claude exited again; not restarted after 3 restarts: setup session, restart it or end the run"; fi
    continue
  fi
  if echo "$P" | grep -Eq "$DIALOG"; then
    d=$(echo "$P" | grep -E -B3 "$DIALOG" | tr -s ' \n' ' ' | cut -c1-300)
    [ "$d" = "$said_dialog" ] || attn "a dialog waits on the run's screen (setup session, deal with it): $d"; said_dialog=$d; continue; fi
  said_dialog=
  # stalled: nothing at all has happened for STALL seconds (e.g. waiting on agents or a wait that never returns)
  if active; then quiet0='' stall_step=0; else quiet0=${quiet0:-$now}
    f=$(echo "$P" | tail -2 | grep -oE '[0-9]+ (shells?|monitors?|background[a-z ]*)' | head -1)
    busy=$(echo "$P" | tail -2 | grep -Ec 'esc to interrupt|[0-9]+ (shells?|monitors?|background)')
    if [ $stall_step = 0 ] && [ $((now - quiet0)) -ge "$STALL" ] && [ "$busy" = 0 ]; then stall_step=2
      # idle at its prompt with nothing running, an hour after the idle line: finished early, or lost its way
      attn "idle at its prompt with nothing running since $(hm "$quiet0"), after the idle line; status: $(status | cut -c1-200). Setup session: if the run is done, end it early (session.sh stop); otherwise get it going again"
    elif [ $stall_step = 0 ] && [ $((now - quiet0)) -ge "$STALL" ]; then stall_step=1
      echo "$P" | tail -2 | grep -q 'esc to interrupt' && { tmux send-keys -t "$RUN" Escape; sleep 5; }
      say "nothing of the run has moved since $(hm "$quiet0"): no model call, nothing on the boards, no CPU work${f:+, while $f show}. Something you or an agent waits on will not return: find it, stop it, and continue."
      attn "stalled since $(hm "$quiet0")${f:+ ($f)}: interrupted any foreground command and told the session"
    elif [ $stall_step = 1 ] && [ $((now - quiet0)) -ge $((2 * STALL)) ]; then stall_step=2
      attn "still stalled since $(hm "$quiet0")${f:+ ($f)}, an hour after telling the session: setup session, find what is stuck and unblock it"
    fi
  fi
  # idle: not working, no background shells or monitors
  # working, or idle with background shells or monitors: the footer says 'esc to interrupt' or '1 shell', '2 monitors'
  if echo "$P" | tail -2 | grep -Eq 'esc to interrupt|[0-9]+ (shells?|monitors?|background)'; then
    idle0='' nudged=''
  else
    idle0=${idle0:-$now}
    if [ -z "$nudged" ] && [ $((now - idle0)) -ge "$IDLE" ]; then nudged=1
      say "the session is idle at its prompt since $(hm "$idle0") with nothing running; $(used) of $B h used."; fi
  fi
  [ $((now - last_hour)) -ge "$HOUR" ] || continue
  last_hour=$now
  st=$(status); lc=$(git -C "$CK" log -1 --format='%cr: %s' 2>/dev/null | cut -c1-120)
  cost=$(timeout 120 python3 "$RD/run_cost.py" --checkout "$CK" ${CCD:+--config "$CCD"} 2>/dev/null | head -1 | grep -oE '\$[0-9,]+' | head -1)
  pulse "$(used)/$B h · ${st:-no status line yet} · last commit $lc · ${cost:-?} in tokens"
  # the gate: a long eval named as the current item before half the budget, utilization below target or not given
  cur=${st%%| next*}
  if [ "$now" -lt "$HALF" ] && echo "$cur" | grep -Eiq "($LONG)([^-a-z0-9]|$)"; then   # not tb21-short
    u=$(echo "$st" | grep -oiE 'DRAM[^0-9|]{0,40}[0-9.]+ ?%' | grep -oE '[0-9.]+ ?%' | head -1 | tr -d ' %')
    if [ -z "$u" ] || awk -v u="$u" -v t="$TGTP" 'BEGIN{exit !(u < t)}'; then
      v=${u:+$u%}; v=${v:-not recorded}
      say "speed note, information only: a long eval is running before half the budget ($(hm "$HALF"), $(awk -v h="$HALF" -v n="$now" 'BEGIN{printf "%.1f", (h-n)/3600}') h from now). Decode DRAM utilization on the status line: $v; the target is $TGT. Decode speed has more to gain, more than half the budget remains for the long evals, and long evals run later on a faster model also finish faster."
    fi
  fi
done
