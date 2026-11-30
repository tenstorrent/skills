---
"tt-project": patch
---

`tt-project`: smaller worker prompts. A review's own-branch push section no longer repeats the plain push's hand-off and exit codes while the push queue is off (about 600 bytes per review run). The coordinator context a worker gets from disk is capped at about 4000 characters: the open order ledger first and never cut, then the newest chat exchange, the session note and the earlier exchanges newest first, with the oldest chat cut first and a last line naming the file that holds the full text.
