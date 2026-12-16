# Own-suite detection tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects these
# tests under its name. Add new ownsuite.py tests (a code task's own pytest run past 30 min) here.
from __future__ import annotations


def _os_job(p, tid, command, age_s, name="suite", kind="code", status="running"):
    """A task of `kind` with one detached job `name` of `age_s` seconds, recorded `status`."""
    t = p.db.add_task("change it", "s", kind=kind)
    p.db.update_task(t, status="waiting")
    run_dir = p.runs / f"own-{t}-{name}"
    run_dir.mkdir(parents=True, exist_ok=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (t, "worker", "fake", time.time() - age_s - 60, "ok", str(run_dir)))
    (run_dir / "detached.json").write_text(json.dumps([{
        "rc": str(run_dir / f"{name}.rc"), "name": name, "command": command, "status": status,
        "started": time.time() - age_s, "task": t}]))
    return t


def test_own_suite_classifies_only_pytest_that_could_run_pooled():
    from ttp import ownsuite
    assert ownsuite.is_suite("python3 -m pytest -q tests/")
    assert not ownsuite.is_suite("ttp checks --detach -- python3 -m pytest -q tests/")
    assert not ownsuite.is_suite("python3 -m pytest -q models/bench/test_sweep.py")   # a bench
    assert not ownsuite.is_suite("python3 -m pytest -q models/demos/llama --device-id 0")
    assert not ownsuite.is_suite("python3 bench.py --tokens 128")
    assert not ownsuite.is_suite("make build")
    assert ownsuite.is_suite("python3 -m pytest -q tests/tt_project_runtime/devq_cases.py")   # a tests path is no device word
    assert not ownsuite.is_suite("python3 -m pytest tests/ttnn/unit_tests/operations/test_matmul.py")   # a device folder
    assert ownsuite.is_suite("python3 -m pytest -q tests/ -k 'device_lock or bench_gate'")   # a -k picks tests
    assert ownsuite.is_suite("python3 -m pytest -q -m device_mock tests/")
    assert not ownsuite.is_suite("python3 -m pytest -q -k device_lock --device-id 0")
    assert not ownsuite.is_suite("python3 -m tracy -r -m pytest tests/test_model.py")   # a runner's -m is no pick
    assert not ownsuite.is_suite("pytest -q tests/tt_metal/test_kernels.py -k add")


def test_own_suite_raises_one_item_per_long_pytest_job_of_a_code_task(env, monkeypatch):
    """A code task's detached pytest run past 30 min raises one must-act item naming the task and job, once;
    a young run, a bench job, a pooled run and a task of another kind raise nothing."""
    from ttp import jobstop, mustact, ownsuite
    monkeypatch.setattr(jobstop, "running", lambda rc: True)
    p = make(env)
    long = _os_job(p, 0, "python3 -m pytest -q tests/", 1900)
    _os_job(p, 0, "python3 -m pytest -q tests/", 600, name="young")
    _os_job(p, 0, "python3 bench.py --tokens 128", 5000, name="bench")
    _os_job(p, 0, "ttp checks --detach", 5000, name="pooled")
    _os_job(p, 0, "python3 -m pytest -q tests/", 5000, name="work", kind="work")
    assert ownsuite.sweep(p) == [f"own-suite-{long}-suite"]
    (ev,) = mustact.events(p.db)
    assert ev["kind"] == mustact.OWN_SUITE_KIND and ev["task"] == long
    assert mustact.item(ev)["tasks"] == [long] and "ttp checks" in ev["text"] and "31 min" in ev["text"]
    assert ownsuite.sweep(p) == []   # once per job
    monkeypatch.setattr(jobstop, "running", lambda rc: False)   # an ended job raises nothing
    _os_job(p, 0, "python3 -m pytest -q tests/", 1900, name="ended")
    assert ownsuite.sweep(p) == []


def test_own_suite_item_is_acted_on_by_naming_it_or_steering_the_task(env):
    from ttp import mustact
    it = {"key": "own-suite-7-suite", "chat": "all", "tasks": [7], "kind": mustact.OWN_SUITE_KIND}
    assert not mustact.acted(it, [{"type": "reply", "text": "all well", "chat": "all"}], {0})
    assert not mustact.acted(it, [{"type": "config_set", "key": "a.b", "value": 1}], {0})
    assert mustact.acted(it, [{"type": "task_update", "id": 7, "spec": "run ttp checks"}], {0})
    assert mustact.acted(it, [{"type": "noop", "why": "own-suite-7-suite stays: it is a soak"}], {0})


def test_own_suite_item_is_owed_no_rewake_once_its_job_ended(env, monkeypatch):
    """An item left untouched is raised once more only while its job still runs."""
    from ttp import jobstop, mustact, ownsuite
    monkeypatch.setattr(jobstop, "running", lambda rc: True)
    p = make(env)
    tid = _os_job(p, 0, "python3 -m pytest -q tests/", 1900)
    ownsuite.sweep(p)
    ids = [e["id"] for e in mustact.events(p.db)]
    monkeypatch.setattr(jobstop, "running", lambda rc: False)
    assert mustact.settle(p, ids, [], set()) == []
    assert not [e for e in mustact.events(p.db) if e["kind"] == mustact.REWAKE_KIND]
    monkeypatch.setattr(jobstop, "running", lambda rc: True)
    mustact.settle(p, ids, [], set())
    assert [e for e in mustact.events(p.db) if e["kind"] == mustact.REWAKE_KIND and e["task"] == tid]
