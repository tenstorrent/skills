# Model contract

Write new contracts with `schema_version: 2`. Validate before implementation:

```bash
python "$TT_MODEL_BRINGUP_ROOT/scripts/check_model_contract.py" \
  MODEL_DIR/doc/model_contract.json --print-plan
```

## Required objects

- `model`: `name`, `category`, `task`, source and weight identities.
- `model.config_scope`: explicit pinned or generic configuration choice.
- `execution`: `profile`, `topology`, `serving`, `state`, multichip reason.
- `paths`: reference, weights, target, write and forbidden roots.
- `validation`: boundaries, risks, outputs, metrics and acceptance thresholds.
- `assets`: external sources, weights, checkpoints, and datasets.

## Values

- Categories: `text`, `vision`, `multimodal`, `vla`, `other`.
- Profiles: `functional`, `optimized`, `release`.
- Topologies: `single-chip`, `auto`, `multichip`.
- Serving: `none`, `task-api`, `vllm`.
- State: `stateless`, `temporal`, `iterative`, `kv-cache`.

Pure vision cannot use `vllm`. Functional work requires `serving=none`. Text, multimodal and VLA
can use KV-cache state. Source revision must be a full Git commit. Vision may set the optional
boolean `execution.benchmark`. A VLA contract requires task `vision-language-action` and
`execution.action_mode` (`tokens`, `continuous` or `iterative`). Partition VLA raw outputs
using `validation.stage_outputs.integration` and `validation.stage_outputs.action`. See the
[stage evidence format](stage-evidence.md) and the
[composed workflow](composed-workflows.md) for component boundaries and supported execution.

Ask the user to select configuration scope before implementation. `pinned` names exactly one
configuration. `generic` names at least two initially supported configurations. Set
`selection_source` to `explicit-user-choice`; never derive scope from the selected checkpoint.

Each asset records `kind`, `name`, `source`, `license`, optional `license_url`, `commercial_use`,
`redistribution`, `included_in_package`, and `notes`. Commercial and redistribution policy values
are `allowed`, `restricted`, or `unknown`. Report uncertainty explicitly. Do not interpret license
terms beyond their authoritative source.

## Example

```json
{
  "schema_version": 2,
  "model": {
    "name": "example-vision-model",
    "category": "vision",
    "task": "classification",
    "source_repository": "https://github.com/example/model",
    "source_revision": "<40-character-commit>",
    "weights": "example/model",
    "weights_revision": "<immutable-weight-version>",
    "weights_digest": "sha256:<64-character-digest>",
    "weights_file": "model.pth",
    "config_scope": {
      "mode": "generic",
      "configs": ["small", "base"],
      "selection_source": "explicit-user-choice"
    }
  },
  "execution": {
    "profile": "functional",
    "topology": "single-chip",
    "serving": "none",
    "state": "stateless"
  },
  "paths": {
    "reference_root": "<upstream-checkout>",
    "weights_root": "<downloaded-weights-directory>",
    "target_dir": "models/autoports/example/run-1",
    "write_root": "models/autoports/example/run-1",
    "forbidden_read_roots": []
  },
  "validation": {
    "reference_framework": "pytorch",
    "raw_outputs": ["logits"],
    "metrics": ["top-1", "top-5"],
    "dataset": "ImageNet-1K",
    "preprocessing": ["resize", "crop", "normalize"],
    "postprocessing": ["argmax logits"],
    "risks": ["residual downsample shape"],
    "acceptance": {
      "logits": {
        "metric": "pcc", "operator": ">=", "value": 0.95, "unit": "ratio",
        "data_unit": "image", "reducer": "min"
      },
      "top-1": {
        "metric": "absolute_delta", "operator": "<=", "value": 0.01, "unit": "fraction",
        "data_unit": "dataset", "reducer": "identity"
      },
      "top-5": {
        "metric": "absolute_delta", "operator": "<=", "value": 0.01, "unit": "fraction",
        "data_unit": "dataset", "reducer": "identity"
      }
    }
  },
  "assets": [
    {
      "kind": "source",
      "name": "example-model source",
      "source": "https://github.com/example/model",
      "license": "Apache-2.0",
      "license_url": "https://github.com/example/model/blob/main/LICENSE",
      "commercial_use": "allowed",
      "redistribution": "allowed",
      "included_in_package": false,
      "notes": []
    },
    {
      "kind": "weights",
      "name": "example pretrained weights",
      "source": "example/model",
      "license": "unknown",
      "license_url": null,
      "commercial_use": "unknown",
      "redistribution": "unknown",
      "included_in_package": false,
      "notes": ["Resolve terms before redistribution"]
    },
    {
      "kind": "dataset",
      "name": "ImageNet-1K",
      "source": "https://www.image-net.org/",
      "license": "ImageNet terms of access",
      "license_url": "https://www.image-net.org/download.php",
      "commercial_use": "restricted",
      "redistribution": "restricted",
      "included_in_package": false,
      "notes": ["Dataset is not redistributed"]
    }
  ]
}
```

For sharded weights, omit `weights_file` and use `manifest:<repository-relative-json>`. The manifest
contains an `artifacts` list; each row has only `path` and a 64-character `sha256`, relative to
`weights_root`. The checker reads every artifact and verifies its digest. It rejects unknown keys,
source-origin mismatches and reference checkouts that do not match the pinned commit or have
staged, unstaged or non-ignored untracked files. Use a fresh checkout and keep generated artifacts
outside the reference tree.

`validation.preprocessing` entries must state the exact input convention (channel order, mean, std,
value range, resize/pad), each with the evidence that fixed it (upstream doc location, checkpoint
statistic, real-sample check); see
[input preprocessing provenance](../../functional-vision/references/validation-gates.md#input-preprocessing-provenance).
A name such as `normalize` alone is not enough.

Acceptance metrics use `pcc`, `cosine_similarity`, error, delta, `exact`, or `task_score` rules.
Higher-is-better metrics require `>=`; errors and deltas require `<=`; every rule names its unit.
Choose PCC thresholds using the [shared acceptance policy](pcc-acceptance.md): the defaults are
`0.999` for one operator, `0.99` for a block or module, and `0.95` for a complete end-to-end model.
Keep stricter stage-specific rules. A lower threshold requires a passing real task-accuracy comparison
and its dataset, protocol, scores, delta and justification in the contract and work log. Multichip
topology requires `execution.multichip_reason`.

For vision, use the [evaluation protocol](../../functional-vision/references/evaluation-protocol.md)
to record the architecture boundary, data unit, reducer and pairing for numerical and semantic
checks. In new vision contracts, each rule in `validation.acceptance` includes the task-evaluation
`data_unit` and `reducer`, such as `volume` and `min`. Use `identity` for a metric computed once on
the declared unit, such as a single dataset-wide mAP. Additional task-only gates, such as
foreground-slice PCC, are named in `validation.metrics`. Record the dataset and split in
`validation.dataset` and the full comparison plan in `doc/reference/golden_plan.md`. These rule
fields apply to CV stage 05, where the [evidence checker](stage-evidence.md#cv-task-protocol) matches
them against the reported measurements.

Schema one remains accepted only for resuming existing runs. New runs must use schema two and its
configuration-scope and asset disclosures.

## Restricted bring-up

Leave `paths.forbidden_read_roots` empty unless the user explicitly requests a read restriction
or a binding rule requires one. Neither a request to start from scratch nor the presence of an
existing port implies a restriction. List only the restricted repository-relative paths.
The list applies to every stage in `multigoal`. `paths.write_root` can sit inside a forbidden path.
Golden outputs still come from the pinned upstream runtime.

The run uses the normal checkout. The runner adds the restriction to each goal. After each stage it
audits the commands logged for every attempt, including those of subagents, and writes
`<stage>.source-access.log` in the run directory:

- `read`: a command opened, searched or imported a forbidden path, or its output shows forbidden file
  content. The runner rejects the attempt, even if the stage's own checks passed.
- `listing`: a command only listed names. This is reported and does not stop the run.

After a read, the runner waits for running commands to finish, interrupts the agent and its subagents,
and restarts the stage once with a new agent. It first restores `paths.write_root` to its state before
the stage, including staged changes and `git add -N` entries in that directory. On resume the runner
tracks in-progress commands reported in the resumed turn and command notifications received during
reattachment. The rejected output and logs move to `<stage>.rejected/` in the run directory, which the
new agent must not read. Commits made by the rejected attempt stay in the history, followed by a
commit that restores the files.

The runner stops with exit code 8 if the restarted attempt also reads a forbidden source, or if it cannot
restore the stage: the attempt changed files outside `paths.write_root`, switched branches or rewrote
history. Older snapshots that cannot distinguish a staged empty file from an intent-to-add entry also
prevent automatic rollback. Edits outside `paths.write_root` during the stage prevent the restart.
Background device jobs keep running after an interrupt; check the device queue before resuming.

Review the recorded command after a stop. After a real read, discard the stage output and start a new
run. After a false alarm, run the remaining prompts in a new log directory and copy
`cv-eval-baseline.json` there for vision runs.

This check detects accidental reuse; it does not block access. It cannot see reads made inside a script or
through a relative path after `cd`. Claims of independent development need stronger isolation.
