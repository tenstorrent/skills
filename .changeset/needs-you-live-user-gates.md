---
"tt-project": patch
---

Needs-you status now applies the same live user-marker gate to blocked `when:` holds and start gates, stops counting a plain user pause as soon as its marker exists, and reuses the user-hold classifier for timed-out waits owned by the user. Blocked chat replies keep their wait classification when no chat is attached, settings load once per needs-you count, and coordinator-owned needs retain their short reason.
