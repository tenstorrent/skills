---
"tt-project": patch
---

pr-watch pins empty completed commit statuses, revalidates expired anonymous GitHub responses with ETags (a 304 still counts as a call, as GitHub charges anonymous 304s), and reads never-cached PRs first.
