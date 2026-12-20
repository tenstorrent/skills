#!/bin/sh
# ttp2 watchdog: <user> <uid> <ttp2 home>. Run each minute as root by ttp2-watchdog-<user>.timer, outside the user's own
# service manager, which may itself be dead (user@ has Restart=no). The daemon writes daemon.json once a minute; when it has
# not for 10 min while there are projects, restart ttp2.service (unless stopped on purpose), and if that fails the user's whole service manager.
# At most once in 15 min. The daemon, when back, says in every project's chat that it was down and that this restarted it.
# `watchdog.sh install <user> <uid> <home>` (as root, from `ttp2 daemon install`) puts a root-owned copy and the timer in place.
if [ "$1" = install ]; then
  shift; f=/usr/local/lib/ttp2-watchdog-$1.sh u=/etc/systemd/system/ttp2-watchdog-$1
  install -m 755 "$0" "$f" || exit 1
  printf '[Service]\nType=oneshot\nExecStart=/bin/sh %s %s %s %s\n' "$f" "$1" "$2" "$3" > "$u.service"
  printf '[Timer]\nOnBootSec=5min\nOnUnitActiveSec=1min\n\n[Install]\nWantedBy=timers.target\n' > "$u.timer"
  systemctl daemon-reload && exec systemctl enable --now "ttp2-watchdog-$1.timer"
fi
u=$1 uid=$2 h=$3 now=$(date +%s)
age() { echo $((now - $(stat -c %Y "$1" 2>/dev/null || echo 0))); }
log() { runuser -u "$u" -- sh -c 'echo "$(date -Is) $1" >> "$2"' - "$1" "$h/watchdog.log"; }    # as the user: root writes no user file
[ -s "$h/projects.json" ] && [ "$(age "$h/daemon.json")" -ge 600 ] && [ "$(age "$h/watchdog.log")" -ge 900 ] || exit 0
[ "$(timeout 30 systemctl --user -M "$u@" is-active ttp2.service)" = inactive ] && exit 0     # stopped on purpose: left so
log "no daemon beat for $(age "$h/daemon.json") s: restarting ttp2.service"
timeout 60 systemctl --user -M "$u@" restart ttp2.service && exit 0
log "that failed: restarting user@$uid.service, which starts the enabled ttp2.service"
systemctl restart "user@$uid.service"
