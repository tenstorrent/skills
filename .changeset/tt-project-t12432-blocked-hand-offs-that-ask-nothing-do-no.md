---
"tt-project": patch
---

`tt-project`:

- blocked hand-offs that ask nothing are filed waiting or done, their summary rides to the coordinator's next digest
- landings: own job time split by job type (full suite, targeted tests, validate, other); a wait on a pooled ttp checks run counts as checks time
- landings: reuse unblock's checks and other-work probe rules for a pooled-checks wait
- quiet blocked hand-offs: refile before the waiting checks and review verdict, blocked_reason counts as a question, a review never files done, blocked_status is a routine kind
- landings: read the job type from the wait's for text only, full suite before validate, a wait on a pooled checks or push result is not an own job
- quiet blocked hand-offs: the digest note makes no claim about the stored status
- quiet blocked hand-offs: reuse tried.SETTLED
- worker prompt: shorten the blocked-needs-a-question rule, add its budget line
- worker prompt budget: room for the blocked-needs-a-question rule
- quiet blocked hand-offs: assert the high severity, say when the digest rides, name outcomes and watches in the prompt
