---
"tt-project": patch
---

Pushes and push batches survive a runtime upgrade: a detached push and a push batch import every runtime module when they start, so a later lazy import does not mix old and new code (a module that would not import at start is still left to a lazy import). A detached push that dies from an unexpected exception while the installed runtime changed under it (and before git push began) is queued again for the daemon as a harness fault; a push batch that dies that way, or whose entry replay raises then, puts its entries back in the queue with no try counted, no backoff and no death, to run again at once. Both write the exception's traceback to their log.
