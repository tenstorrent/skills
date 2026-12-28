from __future__ import annotations

import importlib.util
import hashlib
import json
import pathlib
import subprocess
import sys

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "tt-model-bringup"
SCRIPTS = PLUGIN / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract_module = load("model_contract", SCRIPTS / "check_model_contract.py")
cv_runner = load("cv_multigoal", SCRIPTS / "cv_multigoal.py")
import bringup_isolation
import check_stage_evidence


def valid_contract(**execution_overrides):
    execution = {
        "profile": "functional",
        "topology": "single-chip",
        "serving": "none",
        "state": "stateless",
        **execution_overrides,
    }
    return {
        "schema_version": 2,
        "model": {
            "name": "example-vision-model",
            "category": "vision",
            "task": "classification",
            "source_repository": "https://github.com/example/model",
            "source_revision": "a" * 40,
            "weights": "example/model",
            "weights_revision": "IMAGENET1K_V2",
            "weights_digest": "sha256:" + "b" * 64,
            "weights_file": "resnet50.pth",
            "config_scope": {
                "mode": "pinned",
                "configs": ["default"],
                "selection_source": "explicit-user-choice",
            },
        },
        "execution": execution,
        "paths": {
            "reference_root": "/tmp/upstream-model",
            "weights_root": "/tmp/model-weights",
            "target_dir": "models/autoports/example/run-1",
            "write_root": "models/autoports/example/run-1",
            "forbidden_read_roots": ["models/experimental/example"],
        },
        "validation": {
            "reference_framework": "pytorch",
            "raw_outputs": ["logits"],
            "metrics": ["top-1", "top-5"],
            "dataset": "ImageNet-1K",
            "preprocessing": ["resize 256", "center crop 224", "normalize ImageNet"],
            "postprocessing": ["argmax logits"],
            "risks": ["residual downsample shape"],
            "acceptance": {
                "logits": {"metric": "pcc", "operator": ">=", "value": 0.99, "unit": "ratio"},
                "top-1": {
                    "metric": "absolute_delta", "operator": "<=", "value": 0.01, "unit": "fraction"
                },
                "top-5": {
                    "metric": "absolute_delta", "operator": "<=", "value": 0.01, "unit": "fraction"
                },
            },
        },
        "assets": [
            {
                "kind": "source",
                "name": "example source",
                "source": "https://github.com/example/model",
                "license": "Apache-2.0",
                "license_url": "https://github.com/example/model/blob/main/LICENSE",
                "commercial_use": "allowed",
                "redistribution": "allowed",
                "included_in_package": False,
                "notes": [],
            },
            {
                "kind": "weights",
                "name": "example weights",
                "source": "example/model",
                "license": "unknown",
                "license_url": None,
                "commercial_use": "unknown",
                "redistribution": "unknown",
                "included_in_package": False,
                "notes": ["Resolve before redistribution"],
            },
            {
                "kind": "dataset",
                "name": "ImageNet-1K",
                "source": "https://www.image-net.org/",
                "license": "ImageNet terms",
                "license_url": "https://www.image-net.org/download.php",
                "commercial_use": "restricted",
                "redistribution": "restricted",
                "included_in_package": False,
                "notes": ["Dataset is not redistributed"],
            },
        ],
    }


def legacy_contract():
    contract = valid_contract()
    contract["schema_version"] = 1
    del contract["model"]["config_scope"]
    del contract["assets"]
    return contract


def test_schema_one_remains_valid_for_existing_runs():
    assert contract_module.validate_contract(legacy_contract())["schema_version"] == 1


def test_schema_two_requires_explicit_config_scope():
    contract = valid_contract()
    del contract["model"]["config_scope"]
    with pytest.raises(contract_module.ContractError, match="config_scope"):
        contract_module.validate_contract(contract)


def test_pinned_config_scope_requires_exactly_one_config():
    contract = valid_contract()
    contract["model"]["config_scope"]["configs"] = ["small", "base"]
    with pytest.raises(contract_module.ContractError, match="exactly one"):
        contract_module.validate_contract(contract)


def test_generic_config_scope_requires_multiple_configs():
    contract = valid_contract()
    contract["model"]["config_scope"].update(mode="generic", configs=["tiny"])
    with pytest.raises(contract_module.ContractError, match="at least two"):
        contract_module.validate_contract(contract)


def test_generic_config_scope_accepts_multiple_configs():
    contract = valid_contract()
    contract["model"]["config_scope"].update(mode="generic", configs=["small", "base"])
    scope = contract_module.validate_contract(contract)["model"]["config_scope"]
    assert scope["mode"] == "generic"


def test_config_scope_requires_explicit_user_choice():
    contract = valid_contract()
    contract["model"]["config_scope"]["selection_source"] = "checkpoint-name"
    with pytest.raises(contract_module.ContractError, match="explicit-user-choice"):
        contract_module.validate_contract(contract)


def test_schema_two_requires_asset_disclosures():
    contract = valid_contract()
    del contract["assets"]
    with pytest.raises(contract_module.ContractError, match="assets"):
        contract_module.validate_contract(contract)


def test_assets_require_source_weights_and_dataset():
    contract = valid_contract()
    contract["assets"] = contract["assets"][:1]
    with pytest.raises(contract_module.ContractError, match="dataset"):
        contract_module.validate_contract(contract)


def test_assets_allow_explicit_unknown_license_policy():
    contract = valid_contract()
    weights = contract["assets"][1]
    weights.update(license="unknown", commercial_use="unknown", redistribution="unknown")
    assert contract_module.validate_contract(contract)["assets"][1] == weights


def test_assets_require_package_inclusion_disclosure():
    contract = valid_contract()
    del contract["assets"][0]["included_in_package"]
    with pytest.raises(contract_module.ContractError, match="included_in_package"):
        contract_module.validate_contract(contract)


def test_generated_readme_contract_requires_disclosures_and_structures():
    guide = (PLUGIN / "skills" / "functional-vision" / "references" / "generated-readme.md").read_text()
    assert "`Licensed Assets`" in guide
    assert "`PyTorch Model Structure`" in guide
    assert "torch_model_structure_<config>.txt" in guide
    assert "commercial-use" in guide


def test_functional_stateless_plan_stops_after_task_evaluation():
    plan = contract_module.vision_prompt_plan(valid_contract())
    assert plan == [
        "01-reference-contract.txt",
        "02-functional-modules.txt",
        "03-functional-model.txt",
        "05-task-eval.txt",
    ]


def test_temporal_plan_adds_sequence_gate():
    plan = contract_module.vision_prompt_plan(valid_contract(state="temporal"))
    assert "04-stateful-sequence.txt" in plan


def test_optimized_multichip_plan_is_explicit():
    contract = valid_contract(profile="optimized", topology="multichip")
    contract["execution"]["multichip_reason"] = "model weights exceed one device"
    plan = contract_module.vision_prompt_plan(contract)
    assert plan[-3:] == ["06-fused-model.txt", "07-optimized-model.txt", "08-multichip-model.txt"]


def test_release_task_api_plan_is_explicit():
    plan = contract_module.vision_prompt_plan(valid_contract(profile="release", serving="task-api"))
    assert plan[-2:] == ["09-task-api.txt", "10-release-evidence.txt"]


def test_functional_profile_rejects_serving():
    with pytest.raises(contract_module.ContractError, match="functional profile"):
        contract_module.validate_contract(valid_contract(serving="task-api"))


def test_pure_vision_rejects_vllm():
    contract = valid_contract(profile="release", serving="vllm")
    with pytest.raises(contract_module.ContractError, match="cannot use vllm"):
        contract_module.validate_contract(contract)


def test_target_must_stay_inside_write_root():
    contract = valid_contract()
    contract["paths"]["write_root"] = "models/autoports/other"
    with pytest.raises(contract_module.ContractError, match="inside paths.write_root"):
        contract_module.validate_contract(contract)


def test_unknown_contract_keys_are_rejected():
    contract = valid_contract()
    contract["validation"]["typo"] = "ignored"
    with pytest.raises(contract_module.ContractError, match="unknown keys"):
        contract_module.validate_contract(contract)


def test_acceptance_covers_every_output_and_metric():
    contract = valid_contract()
    del contract["validation"]["acceptance"]["top-5"]
    with pytest.raises(contract_module.ContractError, match="missing: top-5"):
        contract_module.validate_contract(contract)


def test_acceptance_rejects_wrong_direction_and_range():
    contract = valid_contract()
    contract["validation"]["acceptance"]["logits"].update(operator="<=", value=2.0)
    with pytest.raises(contract_module.ContractError, match="requires operator >="):
        contract_module.validate_contract(contract)


@pytest.mark.parametrize("threshold", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_load_contract_rejects_non_finite_acceptance_threshold(tmp_path, threshold):
    contract = valid_contract()
    contract["validation"]["acceptance"]["top-5"]["value"] = "THRESHOLD_PLACEHOLDER"
    path = tmp_path / "model_contract.json"
    path.write_text(json.dumps(contract).replace('"THRESHOLD_PLACEHOLDER"', threshold), encoding="utf-8")

    with pytest.raises(contract_module.ContractError, match=r"validation\.acceptance\.top-5\.value must be finite"):
        contract_module.load_contract(path)


def test_multichip_requires_a_reason():
    contract = valid_contract(profile="optimized", topology="multichip")
    with pytest.raises(contract_module.ContractError, match="multichip_reason"):
        contract_module.validate_contract(contract)


def test_text_and_multimodal_models_use_other_workflows():
    for category, task, message in [
        ("text", "text-generation", "text models"),
        ("multimodal", "vision-language", "hybrid workflow"),
    ]:
        contract = valid_contract()
        contract["model"].update(category=category, task=task)
        with pytest.raises(contract_module.ContractError, match=message):
            contract_module.vision_prompt_plan(contract)


def test_general_plan_routes_text_and_multimodal_models():
    text = valid_contract()
    text["model"].update(category="text", task="text-generation")
    assert contract_module.workflow_summary(text) == ["workflow=model_bringup_text", "runner=text_multigoal.py"]

    multimodal = valid_contract()
    multimodal["model"].update(category="multimodal", task="vision-language")
    assert contract_module.workflow_summary(multimodal)[0] == "workflow=model_bringup_hybrid"


def test_vla_routes_to_hybrid_with_action_before_task_eval():
    contract = valid_contract(action_mode="iterative")
    contract["model"].update(category="vla", task="vision-language-action")
    contract["validation"]["raw_outputs"].append("trajectory")
    contract["validation"]["acceptance"]["trajectory"] = {
        "metric": "max_abs_error", "operator": "<=", "value": 0.05, "unit": "m",
    }
    contract["validation"]["stage_outputs"] = {"integration": ["logits"], "action": ["trajectory"]}

    workflow, runner, *prompts = contract_module.workflow_summary(contract)
    assert workflow == "workflow=model_bringup_hybrid"
    assert runner == "runner=hybrid_multigoal.py"
    assert prompts[-3:] == [
        "model_bringup_hybrid/04-multimodal-integrate.txt",
        "model_bringup_hybrid/05-action.txt",
        "model_bringup_hybrid/06-task-eval.txt",
    ]
    assert all((PLUGIN / "prompts" / name).is_file() for name in prompts)


def test_vla_requires_action_mode():
    contract = valid_contract()
    contract["model"].update(category="vla", task="vision-language-action")

    with pytest.raises(contract_module.ContractError, match=r"execution\.action_mode"):
        contract_module.workflow_summary(contract)


@pytest.mark.parametrize(
    ("stage", "artifact", "category", "cases", "names"),
    [
        ("cv/03-functional-model", "functional_vision/parity.json", "vision", ["full_model"], ["logits"]),
        ("cv/04-stateful-sequence", "functional_vision/sequence_parity.json", "vision",
         ["initial", "next", "reset"], ["logits"]),
        ("cv/05-task-eval", "functional_vision/task_eval.json", "vision",
         ["task_eval"], ["logits", "top-1", "top-5"]),
        ("hybrid/04-multimodal-integrate", "multimodal/integration.json", "vla", ["composed"], ["logits"]),
        ("hybrid/05-action", "action/parity.json", "vla", ["upstream_conditioning", "composed"], ["trajectory"]),
        ("hybrid/06-task-eval", "multimodal/task_eval.json", "multimodal",
         ["task_eval"], ["logits", "top-1", "top-5"]),
        ("hybrid/06-task-eval", "multimodal/task_eval.json", "vla",
         ["task_eval"], ["logits", "trajectory", "top-1", "top-5"]),
    ],
)
def test_stage_gate_checks_packaged_evidence(tmp_path, monkeypatch, stage, artifact, category, cases, names):
    contract = valid_contract(state="temporal" if "sequence" in stage else "stateless")
    if category == "multimodal":
        contract["model"].update(category=category, task="vision-language")
    if category == "vla":
        contract["model"].update(category=category, task="vision-language-action")
        contract["execution"]["action_mode"] = "iterative"
        contract["validation"]["raw_outputs"].append("trajectory")
        contract["validation"]["acceptance"]["trajectory"] = {
            "metric": "max_abs_error", "operator": "<=", "value": 0.05, "unit": "m",
        }
        contract["validation"]["stage_outputs"] = {"integration": ["logits"], "action": ["trajectory"]}

    model_dir = tmp_path / contract["paths"]["target_dir"]
    evidence_path = model_dir / "doc" / artifact
    evidence_path.parent.mkdir(parents=True)
    contract_path = model_dir / "doc/model_contract.json"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setenv("MODEL_DIR", contract["paths"]["target_dir"])
    monkeypatch.setenv("MODEL_CONTRACT", str(contract_path))
    gate = PLUGIN / "prompts" / f"model_bringup_{stage}.check.sh"

    def run_gate():
        return subprocess.run(["bash", str(gate)], cwd=tmp_path, capture_output=True, text=True)

    missing = run_gate()
    assert missing.returncode == 2, missing.stderr
    rules = contract["validation"]["acceptance"]
    comparisons = {
        case: {
            "sample_count": 5,
            "results": {
                name: {key: rules[name][key] for key in ("metric", "unit", "value")} for name in names
            },
        }
        for case in cases
    }
    report = {
        "contract_sha256": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
        "configurations": {"default": comparisons},
    }
    evidence_path.write_text(json.dumps(report), encoding="utf-8")
    passed = run_gate()
    assert passed.returncode == 0, passed.stderr

    results = comparisons[cases[-1]]["results"]
    if cases == ["task_eval"]:
        for name in ("logits", "top-1"):
            row = results.pop(name)
            evidence_path.write_text(json.dumps(report), encoding="utf-8")
            missing_result = run_gate()
            assert missing_result.returncode == 2, missing_result.stderr
            assert f"task_eval/{name}" in missing_result.stderr
            results[name] = row

    for name in names:
        row = results[name]
        value = row["value"]
        row["value"] = 0 if rules[name]["operator"] == ">=" else value + 1
        evidence_path.write_text(json.dumps(report), encoding="utf-8")
        failed = run_gate()
        assert failed.returncode == 2, failed.stderr
        assert f"/{name}:" in failed.stderr
        assert "does not satisfy" in failed.stderr
        row["value"] = value


def test_functional_gate_requires_every_configuration():
    contract = valid_contract()
    contract["model"]["config_scope"].update(mode="generic", configs=["default", "large"])
    evidence = {
        "contract_sha256": "expected",
        "configurations": {
            "default": {"full_model": {"results": {"logits": {"metric": "pcc", "unit": "ratio", "value": 1.0}}}},
        },
    }
    with pytest.raises(check_stage_evidence.EvidenceError, match="large"):
        check_stage_evidence.validate_stage_evidence("cv-functional", contract, "expected", evidence)


def test_structured_cv_task_scope_must_match_the_measured_reduction(tmp_path):
    contract = valid_contract()
    rules = contract["validation"]["acceptance"]
    for rule in rules.values():
        rule.update(data_unit="volume", reducer="min")
    contract_module.validate_contract(contract)
    baseline = tmp_path / "cv-eval-baseline.json"
    check_stage_evidence.freeze_cv_protocol(contract, baseline)

    results = {name: {key: value for key, value in rule.items() if key != "operator"} for name, rule in rules.items()}
    report = {
        "contract_sha256": "expected",
        "configurations": {"default": {"task_eval": {"sample_count": 10, "results": results}}},
    }
    evidence = tmp_path / "task_eval.json"
    check_stage_evidence.check_cv_revision(contract, baseline, report, evidence, tmp_path)
    check_stage_evidence.validate_stage_evidence("cv-eval", contract, "expected", report)

    results["logits"]["data_unit"] = "slice"
    with pytest.raises(check_stage_evidence.EvidenceError, match="expected data_unit 'volume'"):
        check_stage_evidence.validate_stage_evidence("cv-eval", contract, "expected", report)
    results["logits"]["data_unit"] = "volume"
    del results["logits"]["reducer"]
    with pytest.raises(check_stage_evidence.EvidenceError, match="expected reducer 'min'"):
        check_stage_evidence.validate_stage_evidence("cv-eval", contract, "expected", report)

    del rules["logits"]["reducer"]
    with pytest.raises(contract_module.ContractError, match="acceptance.logits.reducer"):
        contract_module.validate_contract(contract)


def test_cv_post_result_protocol_revision_keeps_original_gate_evidence(tmp_path):
    contract = valid_contract()
    rules = contract["validation"]["acceptance"]
    for rule in rules.values():
        rule.update(data_unit="slice", reducer="min")
    baseline = tmp_path / "cv-eval-baseline.json"
    check_stage_evidence.freeze_cv_protocol(contract, baseline)
    frozen = baseline.read_bytes()
    rules["logits"]["data_unit"] = "volume"

    with pytest.raises(check_stage_evidence.EvidenceError, match="already exists"):
        check_stage_evidence.freeze_cv_protocol(contract, baseline)
    assert baseline.read_bytes() == frozen

    artifact = tmp_path / "task_eval.json"
    report = {}
    with pytest.raises(check_stage_evidence.EvidenceError, match="requires a protocol_revision"):
        check_stage_evidence.check_cv_revision(contract, baseline, report, artifact, tmp_path)

    revision = {
        "previous_sha256": check_stage_evidence._protocol_digest(json.loads(frozen)),
        "current_sha256": check_stage_evidence._protocol_digest(check_stage_evidence._cv_protocol(contract)),
        "timing": "after-results",
        "reason": "Evaluate the case volume protocol",
        "timing_evidence": "work log evaluation entry",
    }
    report["protocol_revision"] = revision
    with pytest.raises(check_stage_evidence.EvidenceError, match="operator_message"):
        check_stage_evidence.check_cv_revision(contract, baseline, report, artifact, tmp_path)
    revision.update(operator_message="operator message approving the volume gate", previous_evidence="original.json")
    with pytest.raises(check_stage_evidence.EvidenceError, match="preserved artifact"):
        check_stage_evidence.check_cv_revision(contract, baseline, report, artifact, tmp_path)
    (tmp_path / "original.json").write_text('{"logits": 0.92}', encoding="utf-8")
    check_stage_evidence.check_cv_revision(contract, baseline, report, artifact, tmp_path)


def test_cv_runner_builds_existing_prompt_paths(tmp_path):
    contract = valid_contract()
    contract_path = tmp_path / "contract.json"
    runner_args = ["--dry-run", "--effort", "high", "--replace=EXTRA_LABEL=example"]
    command = cv_runner.build_command(contract_path, contract, tmp_path, runner_args)
    assert command[command.index("--dry-run"):command.index("--bringup-workflow")] == runner_args
    assert command[command.index("--bringup-workflow") + 1] == "cv"
    assert command[-2:] == ["--bringup-contract", str(contract_path)]
    assert str(PLUGIN / "scripts" / "multigoal") in command
    assert all((PLUGIN / "prompts" / "model_bringup_cv" / name).is_file()
               for name in contract_module.vision_prompt_plan(contract))


@pytest.mark.parametrize(
    "runner_args,option",
    [
        (["--repo", "alternate"], "--repo"),
        (["--repo=alternate"], "--repo"),
        (["--bringup-c=alternate.json"], "--bringup-contract"),
        (["--bringup-workflow", "cv"], "--bringup-workflow"),
        (["--replace", "MODEL_DIR=alternate"], "--replace MODEL_DIR"),
        (["--repl=UPSTREAM_REVISION=alternate"], "--replace UPSTREAM_REVISION"),
    ],
)
def test_cv_launcher_rejects_reserved_runner_args(tmp_path, runner_args, option):
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(valid_contract()), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "cv_multigoal.py"), "--repo", str(tmp_path),
         "--contract", str(path), "--", *runner_args],
        capture_output=True, text=True,
    )

    assert result.returncode == 2, result.stderr
    assert f"Bring-up workflow rejected: {option} is set by" in result.stderr


@pytest.mark.parametrize("category", ["text", "vision"])
def test_forbidden_roots_require_a_container(tmp_path, monkeypatch, category):
    contract = valid_contract()
    contract["model"]["category"] = category
    if category == "text":
        contract["model"]["task"] = "text-generation"
    contract_module.validate_contract(contract)
    monkeypatch.setattr(bringup_isolation, "_in_container", lambda: False)
    with pytest.raises(ValueError, match="requires an isolated"):
        bringup_isolation.verify_run_isolation(contract, tmp_path)
    contract["paths"]["forbidden_read_roots"] = []
    bringup_isolation.verify_run_isolation(contract, tmp_path)


def test_shared_runner_detects_text_contract_without_explicit_flag(tmp_path, monkeypatch):
    contract = valid_contract()
    contract["model"].update(category="text", task="text-generation")
    model_dir = contract["paths"]["target_dir"]
    path = tmp_path / model_dir / "doc/model_contract.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))
    result = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "multigoal"),
            str(PLUGIN / "prompts/model_bringup_text/01-functional-decoder.txt"),
            "--repo", str(tmp_path), "--replace", "HF_MODEL=example/model",
            "--replace", f"MODEL_DIR={model_dir}",
        ],
        capture_output=True, text=True,
    )
    assert result.returncode == 2, result.stderr
    assert "Model bring-up rejected:" in result.stderr
    assert "isolated" in result.stderr


@pytest.mark.parametrize("category,task", [("vision", "classification"), ("multimodal", "vision-language")])
@pytest.mark.parametrize("explicit_contract", [False, True])
def test_text_launcher_rejects_wrong_contract_category(tmp_path, monkeypatch, category, task, explicit_contract):
    contract = valid_contract()
    contract["model"].update(category=category, task=task)
    model_dir = contract["paths"]["target_dir"]
    path = tmp_path / ("explicit.json" if explicit_contract else f"{model_dir}/doc/model_contract.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))
    command = [
        sys.executable, str(SCRIPTS / "text_multigoal.py"), "--repo", str(tmp_path),
        "--replace", "HF_MODEL=example/model", "--replace", f"MODEL_DIR={model_dir}",
    ]
    if explicit_contract:
        command.extend(["--bringup-contract", str(path)])

    result = subprocess.run(command, capture_output=True, text=True)

    assert result.returncode == 2, result.stderr
    assert f"text workflow requires model.category=text; contract declares {category}" in result.stderr
    assert not list(tmp_path.glob("bringup/artifacts/multigoal-runs/*/manifest.txt"))


def test_isolated_workspace_rejects_visible_or_historical_port(tmp_path, monkeypatch):
    contract = valid_contract()
    contract["paths"].update(
        forbidden_read_roots=["models"],
        write_root="models/autoports/example/run-1",
    )
    monkeypatch.setattr(bringup_isolation, "_in_container", lambda: True)

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    output = tmp_path / contract["paths"]["write_root"]
    output.mkdir(parents=True)
    (output / "generated.py").write_text("# Run output\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Run output")
    bringup_isolation.verify_run_isolation(contract, tmp_path)

    port = tmp_path / "models/existing.py"
    port.write_text("# Existing port\n")
    with pytest.raises(ValueError, match="forbidden read root is visible"):
        bringup_isolation.verify_run_isolation(contract, tmp_path)
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Existing port")
    git("rm", "-f", "models/existing.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Remove port")
    with pytest.raises(ValueError, match="present in Git history"):
        bringup_isolation.verify_run_isolation(contract, tmp_path)


@pytest.mark.parametrize("forbidden_root", ["models", "unrelated"])
@pytest.mark.parametrize("dangling", [False, True])
def test_isolation_rejects_nested_write_root_symlinks(tmp_path, monkeypatch, forbidden_root, dangling):
    contract = valid_contract()
    contract["paths"]["forbidden_read_roots"] = [forbidden_root]
    monkeypatch.setattr(bringup_isolation, "_in_container", lambda: True)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    output = tmp_path / contract["paths"]["write_root"]
    nested = output / "nested"
    nested.mkdir(parents=True)
    target = output / "generated.txt"
    if not dangling:
        target.write_text("Generated by this run\n", encoding="utf-8")
    bringup_isolation.verify_run_isolation(contract, tmp_path)

    (nested / "entry").symlink_to(target)

    with pytest.raises(ValueError, match=r"symlink in restricted paths\.write_root"):
        bringup_isolation.verify_run_isolation(contract, tmp_path)


@pytest.fixture
def pinned_reference_checkout(tmp_path):
    reference = tmp_path / "upstream"
    reference.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=reference, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=reference, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=reference, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/example/model.git"], cwd=reference, check=True
    )
    (reference / "model.py").write_text("MODEL = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "model.py"], cwd=reference, check=True)
    subprocess.run(["git", "commit", "-qm", "model"], cwd=reference, check=True)
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=reference, check=True, text=True, capture_output=True
    ).stdout.strip()
    contract = valid_contract()
    contract["model"]["source_revision"] = revision
    contract["paths"]["reference_root"] = str(reference)
    return reference, contract


def test_hybrid_launcher_accepts_multimodal_contract_with_shared_cv_stage(
    tmp_path, monkeypatch, pinned_reference_checkout
):
    _, contract = pinned_reference_checkout
    contract["model"].update(category="multimodal", task="vision-language")
    weights = tmp_path / "weights"
    weights.mkdir()
    artifact = weights / contract["model"]["weights_file"]
    artifact.write_bytes(b"weights")
    contract["paths"]["weights_root"] = str(weights)
    contract["model"]["weights_digest"] = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
    path = tmp_path / "model_contract.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))

    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "hybrid_multigoal.py"), "--repo", str(tmp_path),
         "--contract", str(path), "--", "--dry-run"],
        capture_output=True, text=True,
    )

    assert result.returncode == 0, result.stderr
    manifest, = tmp_path.glob("bringup/artifacts/multigoal-runs/*/manifest.txt")
    assert "/model_bringup_cv/01-reference-contract.txt" in manifest.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "problem,expected_error",
    [(None, None), ("reference", "reference checkout must be clean"), ("weights", "weight artifact SHA-256 mismatch")],
)
def test_text_launcher_validates_pinned_assets(tmp_path, monkeypatch, pinned_reference_checkout, problem, expected_error):
    reference, contract = pinned_reference_checkout
    contract["model"].update(category="text", task="text-generation")
    weights = tmp_path / "weights"
    weights.mkdir()
    artifact = weights / contract["model"]["weights_file"]
    artifact.write_bytes(b"weights")
    contract["paths"]["weights_root"] = str(weights)
    contract["model"]["weights_digest"] = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
    if problem == "reference":
        (reference / "model.py").write_text("MODEL = False\n", encoding="utf-8")
    if problem == "weights":
        artifact.write_bytes(b"different weights")

    model_dir = contract["paths"]["target_dir"]
    path = tmp_path / model_dir / "doc/model_contract.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(contract), encoding="utf-8")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))

    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "text_multigoal.py"), "--repo", str(tmp_path),
         "--replace", "HF_MODEL=example/model", "--replace", f"MODEL_DIR={model_dir}", "--dry-run"],
        capture_output=True, text=True,
    )

    if expected_error:
        assert result.returncode == 2, result.stderr
        assert expected_error in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_reference_checkout_must_match_pinned_commit(tmp_path, pinned_reference_checkout):
    reference, contract = pinned_reference_checkout
    assert contract_module.validate_reference_checkout(contract, tmp_path) == reference

    contract["model"]["source_revision"] = "c" * 40
    with pytest.raises(contract_module.ContractError, match="Git check failed"):
        contract_module.validate_reference_checkout(contract, tmp_path)


@pytest.mark.parametrize("change", ["unstaged", "staged", "untracked"])
def test_reference_checkout_must_be_clean(tmp_path, pinned_reference_checkout, change):
    reference, contract = pinned_reference_checkout
    file = reference / ("extra.py" if change == "untracked" else "model.py")
    file.write_text("MODEL = False\n", encoding="utf-8")
    if change == "staged":
        subprocess.run(["git", "add", file.name], cwd=reference, check=True)

    with pytest.raises(contract_module.ContractError, match="reference checkout must be clean"):
        contract_module.validate_reference_checkout(contract, tmp_path)


def test_weight_digest_manifest_is_structured(tmp_path):
    contract = valid_contract()
    contract["model"]["weights_digest"] = "manifest:weights.json"
    del contract["model"]["weights_file"]
    weights_root = tmp_path / "weights"
    weights_root.mkdir()
    artifact = weights_root / "model.bin"
    artifact.write_bytes(b"weights")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    contract["paths"]["weights_root"] = str(weights_root)
    manifest = tmp_path / "weights.json"
    manifest.write_text(
        json.dumps({"artifacts": [{"path": "model.bin", "sha256": digest}]}),
        encoding="utf-8",
    )
    assert contract_module.validate_weight_identity(contract, tmp_path) == manifest

    manifest.write_text(json.dumps({"artifacts": [{"path": "model.bin", "sha256": "short"}]}))
    with pytest.raises(contract_module.ContractError, match="64 lowercase hex"):
        contract_module.validate_weight_identity(contract, tmp_path)


def test_direct_weight_digest_hashes_the_artifact(tmp_path):
    contract = valid_contract()
    weights_root = tmp_path / "weights"
    weights_root.mkdir()
    artifact = weights_root / "resnet50.pth"
    artifact.write_bytes(b"weights")
    contract["paths"]["weights_root"] = str(weights_root)
    contract["model"]["weights_digest"] = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert contract_module.validate_weight_identity(contract, tmp_path) == artifact

    contract["model"]["weights_digest"] = "sha256:" + "e" * 64
    with pytest.raises(contract_module.ContractError, match="SHA-256 mismatch"):
        contract_module.validate_weight_identity(contract, tmp_path)


@pytest.mark.parametrize("digest_kind", ["direct", "manifest"])
def test_weight_digest_rejects_symlinks_outside_weights_root(tmp_path, digest_kind):
    contract = valid_contract()
    weights_root = tmp_path / "weights"
    weights_root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"weights")
    artifact = weights_root / "model.bin"
    artifact.symlink_to(outside)
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    contract["paths"]["weights_root"] = str(weights_root)

    if digest_kind == "direct":
        contract["model"]["weights_file"] = artifact.name
        contract["model"]["weights_digest"] = "sha256:" + digest
    else:
        contract["model"]["weights_digest"] = "manifest:weights.json"
        del contract["model"]["weights_file"]
        (tmp_path / "weights.json").write_text(
            json.dumps({"artifacts": [{"path": artifact.name, "sha256": digest}]}),
            encoding="utf-8",
        )

    with pytest.raises(contract_module.ContractError, match="outside paths.weights_root"):
        contract_module.validate_weight_identity(contract, tmp_path)


def test_weight_digest_rejects_non_regular_artifact(tmp_path):
    contract = valid_contract()
    weights_root = tmp_path / "weights"
    weights_root.mkdir()
    artifact = weights_root / "resnet50.pth"
    artifact.mkdir()
    contract["paths"]["weights_root"] = str(weights_root)

    with pytest.raises(contract_module.ContractError, match="not a regular file"):
        contract_module.validate_weight_identity(contract, tmp_path)


def test_cv_prompts_reference_packaged_skills():
    skill_names = {path.parent.name for path in (PLUGIN / "skills").glob("*/SKILL.md")}
    for prompt in (PLUGIN / "prompts" / "model_bringup_cv").glob("*.txt"):
        text = prompt.read_text(encoding="utf-8")
        assert text.startswith("/goal ")
        referenced = set(__import__("re").findall(r"\$([a-z][a-z0-9_-]+)", text))
        assert referenced <= skill_names, (prompt, referenced - skill_names)
