---
"tt-project": patch
---

`ttp ack-wait probe --terminal` now counts a reply that reports a measured result with a verdict (failed, worse, regressed, did not help, final result) stated as a fact, not a rule or condition, as the answer, a negative result too, when nothing in it is partial or still going and any plan beside it only decides on the result ("we will revert", "we will not pursue it"). A reply calling itself the final result may also list an open item ("full conformance pending"). Acknowledgements, plans and interim numbers still wait.
