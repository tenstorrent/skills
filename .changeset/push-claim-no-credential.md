---
"tt-project": patch
---

Claimed-push check: on a host that keeps no git credential (it pushes through the workstation route), a `git ls-remote` the remote refuses for want of a credential no longer fails the task as "not on the remote". The task's push record (its detached push that ended pushed, at that commit and target) proves the claim; with no record the task stays in `pushing`, saying it waits for a push record. A push whose record says it failed still fails (as "could not be verified on the remote" when this host cannot read it), a remote that answers without the ref still fails as before, and a remote that stays unreadable for another reason fails after 6 h as "could not be verified on the remote".
