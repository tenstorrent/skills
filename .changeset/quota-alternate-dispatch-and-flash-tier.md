---
"tt-project": patch
---

modelquota: a tier or route whose model id says flash is used only while the flash refusal rule passes (`modelquota.flash_ok`, shared with the alternates; FLASH_MAX refusals over at least FLASH_MIN_CALLS calls), with the `glm_quota_alt` flag on; otherwise the run takes the core provider with fallback `flash`, no fault and no cool-down. Tests also pin that a light run on an empty bucket starts on the alternate (a standard run, whose tier no alternate serves, takes the core provider) and that a light run refused by a quota 429 restarts on the alternate.
