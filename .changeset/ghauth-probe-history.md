---
"tt-project": patch
---

ghauth: the host gh login state keeps a bounded ring of the last ten probe transitions (time, exit code, category logged_out, transport or unknown, and one redacted line of a failure), so a later successful probe no longer erases whether a failure was a logout or a network fault. Routing and failure reporting are unchanged.
