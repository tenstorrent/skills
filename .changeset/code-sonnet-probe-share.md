---
"tt-project": patch
---

A code kind the hourly quality check moves back to Opus keeps a small stable share of its tasks on Sonnet (`route.code_sonnet.probe_share`, default 0.2; 0 holds them all), so the comparison keeps getting new outcomes instead of only ageing out; a daily guard trip still holds every code task on Opus. The check now compares Sonnet with Opus tasks the route would have sent to Sonnet, spread over at least a day, and a kind on full Sonnet stays there while Sonnet is no worse than the remaining Opus tasks. The alert quotes the daily guard's latest verdict, including when it has too few reviews to compare.
