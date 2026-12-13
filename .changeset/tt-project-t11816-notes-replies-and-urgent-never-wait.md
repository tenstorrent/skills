---
"tt-project": patch
---

`tt-project`:

- notes between projects: a reply (`--reply`), `--urgent` or `--severity high` note is filed at once and never waits behind the hourly cap; each sender may file `notes.urgent_per_hour` (default 60, of which `notes.high_per_hour` default 15 may be high-severity ones) of them an hour, and a note past that goes first in the outbox
- notes between projects: the normal hourly cap is the setting `notes.per_hour` (default 30, was 10), per project with the account value as the default; the queued line and the outbox-stuck alert print it
