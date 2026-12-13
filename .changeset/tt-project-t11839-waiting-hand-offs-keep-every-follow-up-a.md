---
"tt-project": patch
---

`tt-project`:

- Waiting hand-offs record every follow-up once; task show says 'filed as an upstream note' only for a filed note
- Waiting hand-offs file their upstream notes; an open follow-up keeps the title its event recorded
- Waiting hand-offs: the final hand-off records no follow-up twice; a note is filed with its first event only
- Final hand-offs wake the coordinator for follow-ups a waiting hand-off recorded and file no note twice
- Final hand-offs mark a recorded follow-up folded; task show finds a re-routed upstream follow-up's id
- A final hand-off rewrites the follow-up event a waiting hand-off recorded; notes unfiled by an inbox error are recorded later
