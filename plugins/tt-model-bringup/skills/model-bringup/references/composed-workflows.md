# Composed vision-language bring-up

The hybrid runner supports experimental functional single-chip multimodal and VLA plans.
Use a schema-two model contract. For VLA, select `model.category=vla`,
`model.task=vision-language-action` and the observed `execution.action_mode`
(`tokens`, `continuous` or `iterative`).

```bash
python "$TT_MODEL_BRINGUP_ROOT/scripts/hybrid_multigoal.py" \
  --contract MODEL_DIR/doc/model_contract.json --repo "$PWD" -- --dry-run
```

Follow the [default execution sequence](../SKILL.md#default-execution-sequence).
Check telemetry, then remove `--dry-run` and run the same plan with multigoal. It executes stages in order
on the selected device. The two component stages share the same pinned fixture and can be
validated independently. Integration consumes both accepted outputs. Use the same contract,
workspace, Codex state and logs on resume. The shared source restriction applies.

## Reference component contract

In `MODEL_DIR/doc/reference/component_contract.md`, document the actual upstream boundaries
and point to the reproducible fixture for each configuration:

- Vision preprocessing, camera/frame ordering where applicable, encoder outputs and any
  projector or adapter. Record shapes, layouts, dtypes and token placement.
- Language/backbone input and output, including conditioning, masks, positions and cache
  lifecycle where used. Record whether the handoff uses embeddings, cross-attention, hidden
  state or an architecture-specific interface.
- For VLA, the conditioning consumed by the action path, additional observation or state inputs,
  output representation, horizon, coordinate conventions, units and postprocessing. Record the
  matched seed or initial noise for iterative output and how to compare intermediate steps.

Capture the fixtures by executing the pinned upstream model. Use upstream conditioning to validate
the decoder and action components independently. Use generated TTNN component outputs for the
end-to-end run. Evaluate offline on recorded inputs against the declared metrics.
Write [runner-checked stage evidence](stage-evidence.md) for integration, VLA actions and task
evaluation. In a VLA contract, partition raw outputs into the integration and action stages.

## Stage alignment

| Work | Text | Vision | Multimodal / VLA |
| --- | --- | --- | --- |
| Launcher | `text_multigoal.py` | `cv_multigoal.py` | `hybrid_multigoal.py` |
| Functional components | Decoder | Vision modules | Vision/adapter and language backbone |
| Full model | Full-model generator | Functional model | Multimodal integration; action path for VLA |
| Correctness | Decoder and full-model checks | Stateful sequence when applicable and task evaluation | Component parity and offline composed task evaluation |
| Performance | Fused/optimized stages, optional device topology, serving and benchmarks | Fused/optimized stages, multichip and task API when selected, optional standalone benchmark | Functional scope for the initial composed plans |

Run the vision workflow with `execution.benchmark: true` to add a measurement-only stage after
the selected implementation and task API stages, before release evidence. This leaves the
existing vision stage list and resume indices intact when the option is omitted.
