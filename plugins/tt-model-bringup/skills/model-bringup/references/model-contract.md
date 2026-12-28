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

`paths.forbidden_read_roots` applies to text, vision and other staged bring-ups through
`multigoal`. Use an empty list for normal access to approved implementation examples and shared
TTNN code. List specific repository-relative paths for an independently evaluated port or any
operator-imposed source restriction. Golden outputs still come from the pinned upstream runtime.

For a non-empty list, run the whole workflow inside an operator-prepared Docker or Podman
container. Prepare a disposable copy of the target tree with the forbidden paths excluded and
initialize a fresh Git repository from the curated files. Keep the copy and its Git directory
for stage commits and resumes. Mount the selected upstream checkout, weights, datasets and
plugins read-only, and give the run its own writable checkout, Codex state and logs. Use the
container paths in the contract and runner arguments. Pass through only the assigned TT device
and use a writable TT kernel cache. Use the same isolated workspace, contract and Codex state
for resumes.

Keep the original target checkout, its Git object store, the host home and the container engine
socket outside the container. The operator controls the container's other mounts and network
access and must also exclude copies of restricted sources from those inputs. Do not use a
privileged container. The runner checks that it is in a container, rejects visible forbidden
paths and checks reachable Git history. Those checks supplement the container's mount policy.
An output tree strictly inside a forbidden parent is supported when its ancestors expose only
the current run's output. In restricted runs, the runner checks the entire write tree and
accepts directories and regular files. Dry runs can still plan a restricted run outside the
container.

When Docker or Podman is unavailable on a Linux execution host, an operator may explicitly approve
the [user-namespace and Landlock fallback](unshare-isolation.md). It must preserve the same visibility,
write, device, persistent-state and resume boundaries. Do not use this fallback merely to bypass a
working runner sandbox, and do not start the live run when any isolation invariant fails.
