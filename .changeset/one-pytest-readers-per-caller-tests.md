---
"tt-project": patch
---

Tests for the one-pytest readers that had none: the pre-stage base rerun and derive, the tests gate, the daemon precheck and shared hold, `ttp checks` and its spill-host read each read only pytest's last summary section, and a cut log is read whole and never counts as a complete list.
