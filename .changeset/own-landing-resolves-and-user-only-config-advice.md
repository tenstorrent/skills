---
"tt-project": patch
---

A code task that lands its own change records the upstream notes its hand-off resolves as soon as its landing is on the push branch, without waiting for the post-landing checks to settle. A hand-off that names a `ttp config <project> <key> <value>` command whose key a run may not set gets "user-only setting: ask the user" next to it in the task event and the digest, using the same check `ttp config` applies, and a hand-off shortened for either never cuts inside such a command.
