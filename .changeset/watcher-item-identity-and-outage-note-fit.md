---
"tt-project": patch
---

Watcher duplicate grouping: a key naming an item as `<owner>/<repo>#<number>` keeps that reference as part of its kind, so conditions about different items are never grouped as one, while a count or request id after it still is. A watcher's own keyed or whole error lines (`watcher-error:<name>`) now get the same subject as its reports. A machine-outage or machine-hold note to a project with too many items on the machine for one note gives a count of each kind and the commands that list them instead of every item, so the notice is never refused.

After the upgrade, a watcher error line kept whole that is already open is recorded once more under its new subject (one wake); the old record closes after its quiet period.
