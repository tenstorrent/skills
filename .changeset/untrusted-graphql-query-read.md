---
"tt-project": patch
---

Untrusted-input guard: `gh api graphql` with one inline query document that holds no `mutation` or `subscription` now counts as a read. A file or `--input` body, another method, an unknown flag, a mutation anywhere in the document and, where the call bypasses the run's gh wrapper, a shell expansion in the document stay writes.
