---
"tt-project": patch
---

`tt-project`: a PR list such as `PRs 7 and 8` is now checked number by number against `links.pr_repos` and the fallback repo, the same way it is linked, so an unresolved number is reported and a resolved one is not; a relative `links.pr_repos` TSV path is read from the project root. The new non-negative integer `links.own_pr_max` setting (default `0`, off) reports an unmapped bare PR above the project repo's highest known PR number without changing link rendering.
