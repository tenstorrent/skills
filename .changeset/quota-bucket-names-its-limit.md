---
"tt-project": patch
---

A chat-endpoint quota 429 now names what ran out (requests or tokens, and its minute, hourly or daily window). The model's empty-bucket record keeps that with each empty window, and the daily review's quota line and `ttp stats --glm-share` say which limit emptied the bucket, since when and its own reset, so a long empty stretch is no longer a bare list of minutes. A new model-free check raises one normal event per model per day when a bucket was empty more than `coordinator.quota_empty_alert_h` hours (default 4) of the last 24; a short dip stays quiet.
