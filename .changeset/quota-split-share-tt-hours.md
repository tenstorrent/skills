---
"tt-project": patch
---

quota alternates: an entry of `providers.chat.quota_alternates` marked `"split": true` now shares eligible runs with the primary model while it still has room, not only once its bucket is empty. The run goes to the model with the largest free share of its known limits (this minute's pace, and the tokens left this hour when a reading is fresh); a limit not learned yet counts as all free until a 429 teaches it, and a tie stays on the primary. Eligibility, the per-project rollback and the `glm_quota_alt` flag are unchanged, so a coordinator, plan, question, review, conclusion or chat-reply run and a device run never takes a share. `ttp stats --glm-share` and the digest share line also print the TT-model share: the hours on any chat-provider model, GLM and the alternates together.
