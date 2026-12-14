---
"tt-project": patch
---

`tt-project`:

- guard: a search's pattern (git grep, sed -n, awk, find) is data, not a service command
- guard: one sed-prints rule in hook, git grep's abbreviated pager option stays refused
- guard: git grep pager options stay refused after -e --, less of a file is data
- guard: a search with a shell-expanded word stays a command (options can hide in an expansion)
- guard: join a backslash-newline as the shell does, drop less from the searches
- guard: a continued line keeps its search words as commands; backslash-newline join stays a space
- guard: git grep's abbreviated pager option is matched without a length literal
- guard: pager-option abbreviation check keeps refusing an empty option name
