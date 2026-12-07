---
"tt-project": patch
---

With `coordinator.agent_orders_as_user` on, a coordinator change to a setting the user set is accepted when it cites a message whose words are labelled the owner's word via the owner's agent (`user_msg` and `quote` on `config_set`, or `ttp config NAME KEY VALUE --user-msg ID --quote WORDS` in the coordinator's shell). Push permission, the machine allowlist, spend and other user-only settings still need the user's own word, and with agent mode off nothing changes. A worker's refused `ttp config` of a user-set value now names only the route the coordinator's gate accepts.
