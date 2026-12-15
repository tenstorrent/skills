# Smoke list tests (tests/tt_project_smoke.txt, the `tt_smoke` marker of tests/conftest.py) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations


def defined(path):
    import ast
    return {n.name for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)}


def test_smoke_list_names_existing_tests_and_covers_each_area():
    import conftest
    tests = pathlib.Path(__file__).parent
    ids = conftest.smoke_ids(tests / "tt_project_smoke.txt")
    assert ids and ids == conftest.smoke_ids()
    by_file: dict[str, set[str]] = {}
    for i in ids:
        f, _, name = i.partition("::")
        by_file.setdefault(f, set()).add(name)
    assert set(by_file) <= {"tests/test_tt_project_plugin.py", "tests/test_tt_project_runtime.py",
                            "tests/test_plugin_catalogue.py"}

    here = {n for n, f in globals().items() if n.startswith("test_") and callable(f)}
    # each area's case file, the plugin manifests and catalogue, and the leak scan are in the smoke suite
    smoked = by_file["tests/test_tt_project_runtime.py"]
    # checkreap_cases reads other processes' environments (/proc), which macOS lacks: every test in it fails
    # on the Mac gate even on the base, so it runs after landing (delivery.post_land_checks) instead.
    mac_exempt = {"checkreap_cases"}
    bare = [c.stem for c in sorted(_CASES.glob("*_cases.py"))
            if c.stem not in mac_exempt and not defined(c) & smoked and defined(c) & here]
    assert not bare, (f"case files with no test in the smoke list: {bare}; add at least one fast test "
                      "of each to tests/tt_project_smoke.txt")
    assert {"test_no_local_leak_patterns_in_plugin"} <= by_file["tests/test_tt_project_plugin.py"]
    assert by_file["tests/test_plugin_catalogue.py"]


def _stale_smoke_names(ids, runtime_tests, tests):
    """The listed ids whose test no longer exists: `runtime_tests` are the runtime file's test names (this
    namespace holds its area case files' too), the plugin and catalogue files' are their own top-level defs.
    A name check, not a collection run."""
    defs = {"tests/test_tt_project_runtime.py": set(runtime_tests)}
    for f in ("test_tt_project_plugin.py", "test_plugin_catalogue.py"):
        defs[f"tests/{f}"] = defined(tests / f)
    return sorted(i for i in ids if i.partition("::")[2] not in defs.get(i.partition("::")[0], ()))


def test_smoke_list_lines_are_unique_ids_in_the_three_required_files():
    """The fast smoke stand-in for this file: every listed name still exists, so a rename fails before
    landing; the area coverage scan above (seconds of ast parsing) runs after landing."""
    import conftest
    text = conftest.SMOKE_LIST.read_text()
    ids = [s for line in text.splitlines() if (s := line.split("#", 1)[0].strip())]
    assert ids and len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    bad = [i for i in ids if not re.fullmatch(
        r"tests/(test_tt_project_plugin|test_tt_project_runtime|test_plugin_catalogue)\.py::test_\w+", i)]
    assert not bad, bad
    stale = _stale_smoke_names(ids, {n for n in globals() if n.startswith("test_")}, pathlib.Path(__file__).parent)
    assert not stale, f"tests/tt_project_smoke.txt names tests that no longer exist: {stale[:10]}"


def test_a_stale_smoke_list_name_is_found_by_the_fast_name_check():
    tests = pathlib.Path(__file__).parent
    real = "tests/test_tt_project_runtime.py::test_smoke_list_lines_are_unique_ids_in_the_three_required_files"
    stale = ["tests/test_tt_project_runtime.py::test_renamed_away", "tests/test_plugin_catalogue.py::test_gone"]
    assert _stale_smoke_names([real, *stale], {real.partition("::")[2]}, tests) == sorted(stale)
