---
"tt-project": patch
---

The access bridge frees the forward ports of its own reset session on a box at once. A session's record on the box now keeps its sshd's start time and stays after the session's command ends, because a reset session's sshd can keep its ports for many minutes after that. When the next dial cannot bind, the cleanup ends the recorded sshd only while it is still the same process: same account, an sshd and the recorded start time, so a reused pid is left alone. Records of other agents and other computers are never read. Records whose pids are all gone are dropped as before.
