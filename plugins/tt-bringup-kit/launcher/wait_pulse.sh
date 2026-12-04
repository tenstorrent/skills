#!/bin/bash
# wait_pulse.sh RUNDIR [attention] : for the setup session. Waits until the run's PULSE file has a line it has not
# shown yet (ATTENTION lines are copied into PULSE too), prints the new lines and exits. With "attention" it waits
# only for lines that need the setup session (NEEDS ATTENTION, and the final "run finished") and skips the hourly
# ones. Run it in the background (one notification per wake, no expiry) and start it again after each; a cursor
# file keeps lines from being missed.
P=$1/PULSE C=$1/.pulse_seen M=${2:-all}; touch "$P"
n=$(cat "$C" 2>/dev/null || wc -l < "$P")
while :; do
  until [ "$(wc -l < "$P")" -gt "$n" ]; do sleep 20; done; sleep 2
  m=$(wc -l < "$P"); new=$(sed -n "$((n + 1)),${m}p" "$P"); n=$m; echo "$m" > "$C"
  [ "$M" = attention ] && new=$(echo "$new" | grep -E 'NEEDS ATTENTION|run finished')
  [ -n "$new" ] && { echo "$new"; exit 0; }
done
