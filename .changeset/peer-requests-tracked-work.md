---
"tt-project": patch
---

Peer requests: an addressed note from another project now opens a tracked request (`peerreq.py`) that the daemon never rule-settles. While it has no owner it raises one `peer_request_unowned` must-act item in each `peer.request_owner_s` window (default 1800 s); an owner (a task naming the request key, or one the coordinator attaches with an `obligation` action; a failed, cancelled or superseded task owns nothing) with no change raises one in each `peer.owner_stall_s` window (default 7200 s), so an answer that leaves it unowned or quiet settles only one window's item. An `obligation` action that attaches no owner and gives no reason fails. It closes only on a terminal reply, the owner's receipt, or the coordinator's drop with a reason; an interim acknowledgement never closes it. The digest lists the ten oldest open requests, one line each, and counts the rest. `ttp note --to <project> --fyi` marks a note as information only: it opens no request.
