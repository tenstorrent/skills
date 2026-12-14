---
"tt-project": patch
---

`ttp machines change edit <id> --order-ends "<words>"` (and `change add`) now checks the words against the change's own message in agent mode too (`coordinator.agent_orders_as_user`): an entry recorded under an owner order relayed by the owner's agent can get its order end recorded, so its undo is no longer refused until the entry expires. With agent mode off, a relayed order's context still does not count; a plain user message works as before.
