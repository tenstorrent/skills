---
"tt-metal-qb2-model-bringup": minor
---

The run spec names the product, and the run serves it: `product` holds seats, max context, inputs and API
(`"checkpoint"` takes all the checkpoint has). Decode batch sizes and the fp32 accuracy context follow from it.
The brief makes the served product the first outcome and an unmeasured outcome not done; accuracy may be traded
for memory as well as speed, within bounds checked up to `accuracy_long`. Skills point to product checks (tools,
reasoning, inputs, sampling options, runaways, seats at max context), parsers and chat template as model code,
eval setup at product settings, and timing traps.
