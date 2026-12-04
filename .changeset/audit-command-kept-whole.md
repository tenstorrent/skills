---
"tt-project": patch
---

The coordinator audit log keeps a Bash command whole up to 8 KB (it was cut at 500 characters), marks a longer one as cut with the number of characters left out, and masks stored secrets before it writes the line. `ttp audit fixes` lists the full command under its display line.
