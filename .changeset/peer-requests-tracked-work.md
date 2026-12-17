---
"tt-project": patch
---

Peer requests: an addressed note from another project now opens a tracked request (`peerreq.py`) that the daemon never rule-settles. Unowned past `peer.request_owner_s` (default 1800 s) it raises one `peer_request_unowned` must-act item; an owner (a task naming the request key, or one the coordinator attaches with an `obligation` action) with no change for `peer.owner_stall_s` (default 7200 s) raises one per stall. It closes only on a terminal reply, the owner's receipt, or the coordinator's drop with a reason; an interim acknowledgement never closes it. The digest lists each open request. `ttp note --to <project> --fyi` marks a note as information only: it opens no request.
