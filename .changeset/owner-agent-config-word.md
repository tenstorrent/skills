---
"tt-project": patch
---

With `coordinator.agent_orders_as_user` on, a coordinator change to a setting the user set is accepted when it cites a message whose words are labelled the owner's word via the owner's agent (`user_msg` and `quote` on `config_set`, or `ttp config NAME KEY VALUE --user-msg ID --quote WORDS` in the coordinator's shell, removals included). Such a change is recorded as relayer-ordered with its old value, and one that would speak for the owner or touch a held class is refused. Push permission, the machine allowlist, spend and other user-only settings still need the user's own word. The coordinator's shell route now also takes the user's own cited words, as `config_set` already did. A worker's refused `ttp config` of a user-set value names only the route the coordinator's gate accepts.
