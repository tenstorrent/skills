---
"tt-project": patch
---

Push checks: the failing-test rerun (base and head) now loads its test-selection plugin even when the check's own script sets PYTHONPATH, locally and on spill hosts. The plugin's folder also goes in as pytest's `pythonpath` option, and the plugin puts the project's own ini `pythonpath` back. Before, such a check died on `No module named 'ttp_pytest_select'` and its failure was never tested at the base.
