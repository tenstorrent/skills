# Memory-reading tests (`ttp memory --search --full`, `--pinned`) of tests/test_tt_project_runtime.py, which
# runs this file in its own namespace (see _include_cases there): helpers, fixtures and imports come from
# that file. Both only read memory/.
from __future__ import annotations


def _mr_run(*args):
    from ttp import cli
    with contextlib.redirect_stdout(io.StringIO()) as out:
        cli.main(["memory", "demo", *args])
    return out.getvalue()


def _mr_pinned(p):
    p.add_memory("Never touch the shared box.", kind="restriction")
    p.add_memory("Prefer short answers.", kind="preference")
    p.add_memory("Check the queue before every push.", kind="decision", standing=True)
    p.add_memory("An ordinary decision.", kind="decision")
    p.add_memory("Only the coordinator reads this.", kind="preference", audience="coordinator")
    p.add_memory("Workers read this fact.", kind="fact", audience="workers")
    p.add_memory("The deploy host is the big one. " * 12, kind="resource", title="deploy host")
    return p


def test_memory_search_full_prints_the_whole_body_and_its_scope(env):
    p = make(env)
    body = "The widget build needs the large runner.\n" + "Second paragraph line. " * 30
    live = p.add_memory(body, kind="restriction", audience="workers", applies_to=["code"],
                        end={"until": "the runner moves"})
    gone = p.add_memory("The widget used to build on the small runner.", kind="decision")
    p.forget_memory(gone.stem)
    assert body.strip() not in _mr_run("--search", "widget", "build")   # the default stays clipped
    out = _mr_run("--search", "widget", "--full")
    assert body.strip() in out and "…" not in out
    head = next(x for x in out.splitlines() if x.startswith(f"[{live.stem}]"))
    assert f"{len(body.strip())} chars" in head and "audience: workers" in head and "applies_to: code" in head
    assert "when the runner moves" in head
    assert f"[{gone.stem}] (decision, archived) 45 chars" in out.splitlines()   # a default expiry stays hidden
    assert "2 entries found" in out


def test_memory_pinned_coordinator_lists_the_set_and_total_its_prompt_counts(env):
    from ttp.coordinator import COORDINATOR_MEMORY_CHARS
    p = _mr_pinned(make(env))
    shown, use = p.memory_select(COORDINATOR_MEMORY_CHARS)
    want = shown[:use["pinned"]]
    out = _mr_run("--pinned", "coordinator")
    names = re.findall(r"^\[([^\]]+)\] \(", out, re.M)
    assert names == [e["name"] for e in want] and len(names) == 5   # not the ordinary decision, nor workers-only ones
    sizes = [int(n) for n in re.findall(r"(\d+) chars", "\n".join(out.splitlines()[:-1]))]
    assert sizes == [len(e["line"]) + 1 for e in want] and sum(sizes) == use["pinned_chars"]
    assert out.splitlines()[-1] == f"5 pinned for coordinator: {use['pinned_chars']} of {use['limit']} chars"
    assert "Prefer short answers." not in out and "Prefer short answers." in _mr_run("--pinned", "coordinator", "--full")


def test_memory_pinned_workers_lists_the_set_and_total_their_prompt_counts(env):
    from ttp.coordinator import pinned_memory_line, worker_usage
    p = _mr_pinned(make(env))
    long_rule = "Scoped rule for devices: " + "never touch a shared board. " * 30
    p.add_memory(long_rule, kind="restriction", applies_to=["device"], title="scoped rule")
    use = worker_usage(p)
    out = _mr_run("--pinned", "workers", "--full")
    names = re.findall(r"^\[([^\]]+)\] \(", out, re.M)
    assert len(names) == use["pinned"] == 5
    assert "Only the coordinator reads this." not in out and "An ordinary decision." not in out
    sizes = [int(n) for n in re.findall(r"^\[[^\]]+\] \(.*?(\d+) chars", out, re.M)]
    assert sum(sizes) == use["pinned_chars"]
    assert out.splitlines()[-1] == f"5 pinned for workers: {use['pinned_chars']} of {use['memory_limit']} chars"
    assert f"workers {use['pinned_chars']} of {use['memory_limit']} chars" in pinned_memory_line(p)
    assert ("The deploy host is the big one. " * 12).strip() in out and long_rule.strip() in out


def test_memory_pinned_workers_includes_the_entries_their_prompt_only_points_to(env):
    from ttp.prompts import worker_context
    p = make(env)
    for i in range(5):
        p.add_memory(f"Fact {i} for workers. " + "It is long. " * 220, kind="fact", audience="workers")
    use = worker_context(p)[2]
    assert use["pointers"] and use["pinned_chars"] > use["memory_limit"]
    out = _mr_run("--pinned", "workers")
    names = re.findall(r"^\[([^\]]+)\] \(", out, re.M)
    assert len(names) == use["pinned"] and {x["name"] for x in use["pointers"]} <= set(names)
    sizes = [int(n) for n in re.findall(r"(\d+) chars", "\n".join(out.splitlines()[:-1]))]
    assert sum(sizes) == use["pinned_chars"]


def test_memory_full_alone_is_refused(env):
    import pytest
    make(env)
    with pytest.raises(SystemExit, match="separate reads"):
        _mr_run("--pinned", "workers", "--search", "x")
    with pytest.raises(SystemExit, match="--full goes with"):
        _mr_run("--full")
