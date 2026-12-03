---
"tt-project": patch
---

The anonymous PR monitor reads every page of a head's check runs and commit statuses instead of its first 100 rows; a read the call budget or an unreadable page stops is marked partial, so a PR is never judged clean from part of its rows, and a pin from a first-page-only read is re-read. The workstation CI wait pages a head's workflow runs the same way.
