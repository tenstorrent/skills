---
"tt-project": patch
---

cells: a worker's done hand-off whose `cells` is missing or leaves a requested cell unnamed is refused at hand-off time (the Stop hook, or one resume for a provider without one), with the exact forms that pass (a list, a dict or a `cells: a, b` string); prose or tables in `summary` are never read. The daemon's after-the-fact check stays the backstop. A plain or `cells:`-labelled string `cells` naming every requested cell stays complete, and so does a hand-off with no `cells` that lists every requested cell in `cells_unrunnable`.
