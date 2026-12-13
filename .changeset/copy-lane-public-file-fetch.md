---
"tt-project": patch
---

Copy lane: a big upload of a publicly downloadable file (a sidecar `<file>.url`, or a Hugging Face hub cache path) no longer crosses the relay: an unauthenticated HEAD confirms the origin and size, the destination box downloads it itself and checks the sha256, and any failure falls back to the capped copy. No token or credential is sent. `copy.public_fetch` (default on) turns it off.
