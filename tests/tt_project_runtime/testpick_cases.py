# Targeted task checks (testpick.py, the ttp_pytest_select plugin's TTP_PYTEST_SELECT_FILES and the
# cmd_checks hook): tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there). Add new targeted-checks tests here, not there.
from __future__ import annotations

_PICK_FILES = ["tests/test_r.py", "tests/test_plugin_catalogue.py"]
_PICK_CMD = "python3 -m pytest -q tests/test_r.py tests/test_plugin_catalogue.py"


def _pick_git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           *args], capture_output=True, text=True, check=True).stdout.strip()


def _pick_repo(tmp_path):
    """A repo with runtime modules foo, bar and wide, an aggregator tests/test_r.py with case files and
    its own tests, a catalogue test, a conftest and a manifest; returns (repo, base sha)."""
    repo = tmp_path / "repo"
    files = {
        "plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 1\n",
        "plugins/x/runtime/ttp/bar.py": "X = 1\n\n\ndef bar_one():\n    return 1\n\n\ndef bar_two():\n    return 2\n",
        "plugins/x/runtime/ttp/push.py": "def run():\n    pass\n",
        "plugins/x/runtime/ttp/nobody.py": "def lonely():\n    pass\n",
        "plugins/x/.claude-plugin/plugin.json": "{}\n",
        "plugins/x/docs/guide.md": "guide\n",
        "tests/conftest.py": "",
        "tests/helpers.py": "def shared():\n    pass\n",
        "tests/test_plugin_catalogue.py": "def test_cat():\n    pass\n",
        "tests/test_r.py": ("def _h():\n    return 'guide.md'\n\n\ndef test_top():\n    assert _h()\n\n\n"
                            "def test_alone():\n    pass\n"),
        "tests/r/foo_cases.py": "from ttp import foo\n\n\ndef test_foo():\n    assert foo.foo_one()\n",
        "tests/r/bar_cases.py": ("from ttp import bar\n\n\ndef test_bar_one():\n    assert bar.bar_one()\n\n\n"
                                 "def test_bar_two():\n    assert bar.bar_two()\n"),
        "tests/r/other_cases.py": "".join(f"def test_other_{i}():\n    pass\n\n\n" for i in range(12)),
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    _pick_git(repo, "add", "-A")
    _pick_git(repo, "commit", "-qm", "base")
    return repo, _pick_git(repo, "rev-parse", "HEAD")


def _pick_change(repo, base, changes):
    """Commit `changes` (path: new text, None deletes) on a branch off `base`; returns its head."""
    _pick_git(repo, "checkout", "-q", "-B", "work", base)
    for rel, text in changes.items():
        if text is None:
            (repo / rel).unlink()
        else:
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
    _pick_git(repo, "add", "-A")
    _pick_git(repo, "commit", "-qm", "change")
    return _pick_git(repo, "rev-parse", "HEAD")


def test_targeted_checks_run_the_case_files_naming_a_changed_module(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    entries, why = testpick.pick(repo, base, head, _PICK_FILES)
    assert (entries, why) == (["tests/r/foo_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "")
    assert testpick.summary(entries) == "targeted: 1 case files, 1 tests in 1 test files"


def test_targeted_checks_run_a_changed_case_file_and_the_tests_using_a_changed_helper(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {
        "tests/r/bar_cases.py": ("from ttp import bar\n\n\ndef test_bar_one():\n    pass\n\n\n"
                                 "def test_bar_two():\n    assert bar.bar_two()\n"),
        "tests/test_r.py": ("def _h():\n    return 'guide.md!'\n\n\ndef test_top():\n    assert _h()\n\n\n"
                            "def test_alone():\n    pass\n")})
    entries, why = testpick.pick(repo, base, head, _PICK_FILES)
    assert why == "" and entries == ["tests/r/bar_cases.py", "tests/test_plugin_catalogue.py::test_cat",
                                     "tests/test_r.py::test_top"]


def test_a_module_most_tests_name_runs_the_tests_naming_its_changed_functions(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    many = "".join(f"from ttp import bar\n\n\ndef test_b{i}():\n    assert bar.X\n\n\n" for i in range(30))
    head = _pick_change(repo, base, {"tests/r/other_cases.py": many})
    base = head   # bar is now named by most tests
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/bar.py":
                                     "X = 1\n\n\ndef bar_one():\n    return 1\n\n\ndef bar_two():\n    return 3\n"})
    assert testpick.pick(repo, base, head, _PICK_FILES) == (
        ["tests/r/bar_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "")
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/bar.py":
                                     "X = 2\n\n\ndef bar_one():\n    return 1\n\n\ndef bar_two():\n    return 2\n"})
    assert testpick.pick(repo, base, head, _PICK_FILES) == ([], "module-level code of plugins/x/runtime/ttp/bar.py changed")


@pytest.mark.parametrize("rel, text, reason", [
    ("tests/conftest.py", "X = 1\n", "conftest.py"),
    ("tests/helpers.py", "def shared():\n    return 1\n", "tests/helpers.py"),
    ("plugins/x/runtime/ttp/push.py", "def run():\n    return 1\n", "checks runner"),
    ("plugins/x/.claude-plugin/plugin.json", '{"version": "1"}\n', "plugin.json"),
    ("plugins/x/runtime/ttp/__init__.py", "", "__init__.py"),
    ("pyproject.toml", "[tool.pytest]\n", "pyproject.toml"),
    ("plugins/x/runtime/ttp/nobody.py", "def lonely():\n    return 1\n", "nobody.py"),
    ("tests/test_r.py", "X = 1\n\n\ndef _h():\n    return 1\n\n\ndef test_top():\n    assert _h()\n\n\n"
                        "def test_alone():\n    pass\n", "module-level code of tests/test_r.py"),
    ("tests/r/other_cases.py", "".join(f"def test_other_{i}():\n    pass\n\n\n" for i in range(12)) + "".join(
        f"def test_more_{i}():\n    pass\n\n\n" for i in range(40)), "the diff reaches"),
    ("tests/r/bar_cases.py", "N = 1\n\n\ndef test_bar_one():\n    pass\n", "module-level code of tests/r/bar_cases.py"),
])
def test_targeted_checks_run_in_full_where_the_diff_can_reach_anything(tmp_path, rel, text, reason):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {rel: text})
    entries, why = testpick.pick(repo, base, head, _PICK_FILES)
    assert entries == [] and reason in why, why


_PICK_QUEUE = {"delivery": {"push_queue": True, "push_branch": "work-branch"}}


@pytest.mark.parametrize("changes, entries, left", [
    ({"plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n"},
     ["tests/test_plugin_catalogue.py::test_cat"], "no test imports or names plugins/x/runtime/ttp/nobody.py"),
    ({"plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n",
      "plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"},
     ["tests/r/foo_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "no test imports or names"),
    ({"plugins/x/notes.txt": "x\n"}, ["tests/test_plugin_catalogue.py::test_cat"], "no test names plugins/x/notes.txt"),
])
def test_a_push_queue_project_runs_only_the_targeted_tests_and_leaves_the_rest_to_the_batch(tmp_path, changes,
                                                                                           entries, left):
    from ttp import push, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, changes)
    assert testpick.pick(repo, base, head, _PICK_FILES)[0] == [], "without the push queue it runs in full"
    soft: list[str] = []
    assert testpick.pick(repo, base, head, _PICK_FILES, soft=soft) == (entries, "") and left in soft[0]
    own = push.check_list([_PICK_CMD])
    todo, lines = testpick.narrow(repo, base, head, list(own), own, _PICK_QUEUE)
    assert todo[0].targeted and lines[0].startswith(f"{_PICK_CMD}: targeted: ") \
        and f"; the push batch runs the rest: {soft[0]}" in lines[0], lines
    # a project without the push queue (or with it set but pushing off) keeps today's full task checks
    for cfg in (None, {"delivery": {"push_queue": False, "push_branch": "b"}},
                {"delivery": {"push_queue": True, "push_branch": "b", "push_allowed": False}}):
        todo, lines = testpick.narrow(repo, base, head, list(own), own, cfg)
        assert todo == list(own) and lines[0].startswith(f"{_PICK_CMD}: full: "), (cfg, lines)


def test_a_push_queue_project_narrows_a_wide_modules_module_level_and_checks_function_changes(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    many = "".join(f"from ttp import bar\n\n\ndef test_b{i}():\n    assert bar.X\n\n\n" for i in range(30))
    base = _pick_change(repo, base, {"tests/r/other_cases.py": many,
                                     "tests/r/run_cases.py": "def test_run():\n    assert _checks_run\n"})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/bar.py":
                                     "X = 2\n\n\ndef bar_one():\n    return 1\n\n\ndef bar_two():\n    return 2\n"})
    soft: list[str] = []
    assert testpick.pick(repo, base, head, _PICK_FILES, soft=soft) == (["tests/test_plugin_catalogue.py::test_cat"], "")
    assert soft == ["module-level code of plugins/x/runtime/ttp/bar.py changed"]
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/bar.py": "X = 1\n\n\ndef bar_one():\n    return 1\n\n\n"
                                     "def bar_two():\n    return 2\n\n\ndef _checks_run():\n    return 3\n"})
    assert testpick.pick(repo, base, head, _PICK_FILES)[1] == "the checks runner changed (plugins/x/runtime/ttp/bar.py)"
    soft = []
    assert testpick.pick(repo, base, head, _PICK_FILES, soft=soft) == (
        ["tests/r/run_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "")
    assert soft == ["the checks runner changed (plugins/x/runtime/ttp/bar.py)"]


@pytest.mark.parametrize("rel, text, reason, extra", [
    ("tests/conftest.py", "X = 1\n", "conftest.py", []),
    ("tests/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef bar_one():\n    return 1\n", "conftest.py",
     ["tests/r/bar_cases.py"]),
    ("tests/helpers.py", "def shared():\n    return 1\n", "tests/helpers.py", []),
    ("plugins/x/runtime/ttp/push.py", "def run():\n    return 1\n", "checks runner", []),
    ("plugins/x/.claude-plugin/plugin.json", '{"version": "1"}\n', "plugin.json", []),
    ("pyproject.toml", "[tool.pytest]\n", "pyproject.toml", []),
    ("tests/test_r.py", "X = 1\n\n\ndef _h():\n    return 1\n\n\ndef test_top():\n    assert _h()\n\n\n"
                        "def test_alone():\n    pass\n", "module-level code of tests/test_r.py",
     ["tests/test_r.py::test_alone", "tests/test_r.py::test_top"]),
    ("tests/r/bar_cases.py", "N = 1\n\n\ndef test_bar_one():\n    pass\n", "module-level code of tests/r/bar_cases.py",
     ["tests/r/bar_cases.py"]),
])
def test_a_push_queue_project_runs_only_what_a_whole_suite_change_reaches(tmp_path, rel, text, reason, extra):
    """With the push queue on, a task's checks never run the whole suite; a conftest, shared
    helper, runner, manifest, config or module-level change widens only to the units importing or naming it
    (or naming a function or fixture it changes), and the push train runs the rest. Without the push queue
    the same change still runs in full."""
    from ttp import push, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {rel: text, "plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    own = push.check_list([_PICK_CMD])
    todo, lines = testpick.narrow(repo, base, head, list(own), own, _PICK_QUEUE)
    assert todo[0].targeted and lines[0].startswith(f"{_PICK_CMD}: targeted: ") and reason in lines[0], lines
    want = sorted({"tests/r/foo_cases.py", "tests/test_plugin_catalogue.py::test_cat", *extra})
    assert dict(todo[0].env)[testpick.FILES_ENV].split("\n") == want
    todo, lines = testpick.narrow(repo, base, head, list(own), own, None)
    assert todo == list(own) and lines[0].startswith(f"{_PICK_CMD}: full: ") and reason in lines[0], lines


def test_a_tasks_ttp_checks_full_is_refused_with_the_push_queue_on_unless_the_user_allows_it(env, tmp_path,
                                                                                           monkeypatch, capsys):
    """The push train is the only full run; `ttp checks --full` from a task or review is
    refused with one line, unless the user set delivery.checks_task_full; the push queue off keeps it."""
    from ttp import cli, testpick
    assert testpick.full_refusal(None) == "" and testpick.full_refusal({"delivery": {"push_queue": False}}) == ""
    assert "--full is refused" in testpick.full_refusal(_PICK_QUEUE)
    assert testpick.full_refusal({"delivery": {**_PICK_QUEUE["delivery"], "checks_task_full": True}}) == ""
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    p.set_config("delivery.push_branch", "work")
    p.set_config("delivery.push_queue", True)
    with pytest.raises(SystemExit) as refused:
        cli.main(["checks", "--full", "--", "true"])
    err = capsys.readouterr().err
    assert refused.value.code == 2 and "--full is refused" in err and len(err.strip().splitlines()) == 1, err
    assert not (run / "checks.json").exists(), "nothing ran"


def test_a_push_queue_project_keeps_a_selection_of_most_of_the_suite_targeted(tmp_path):
    # #7217: runs 14448 (65%) and 14462 (76%) ran in full for "the diff reaches N% of the tests" though the push
    # batch runs the full suite anyway; with the push queue on such a selection stays targeted.
    from ttp import push, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"tests/r/other_cases.py": "".join(
        f"def test_other_{i}():\n    assert {i} >= 0\n\n\n" for i in range(15))})
    entries, why = testpick.pick(repo, base, head, _PICK_FILES)
    assert entries == [] and why == "the diff reaches 76% of the tests", why
    sizes: dict = {}
    assert testpick.pick(repo, base, head, _PICK_FILES, soft=[], sizes=sizes) == (
        ["tests/r/other_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "")
    assert sizes == {"tests": 16, "of": 21}
    own = push.check_list([_PICK_CMD])
    todo, lines = testpick.narrow(repo, base, head, list(own), own, _PICK_QUEUE)
    assert todo[0].targeted and lines == [f"{_PICK_CMD}: targeted: 1 case files, 1 tests in 1 test files"], lines
    todo, lines = testpick.narrow(repo, base, head, list(own), own, None)
    assert todo == list(own) and lines == [f"{_PICK_CMD}: full: the diff reaches 76% of the tests"], lines
    # a conftest with the push queue on runs only what it reaches and leaves the rest to the push train (#2220)
    head = _pick_change(repo, base, {"tests/r/other_cases.py": "def test_other_0():\n    pass\n",
                                     "tests/conftest.py": "X = 1\n"})
    todo, lines = testpick.narrow(repo, base, head, list(own), own, _PICK_QUEUE)
    assert todo[0].targeted and "the push batch runs the rest: tests/conftest.py changed" in lines[0], lines


def test_a_changed_case_file_helper_also_runs_the_case_files_and_tests_calling_it(tmp_path):
    # case files run in one shared namespace: b_cases.py calls a_cases.py's helper, and test_r.py's test too
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {
        "tests/r/a_cases.py": "import os\n\n\ndef _a_help():\n    return os.sep\n\n\ndef test_a():\n    assert _a_help()\n",
        "tests/r/b_cases.py": "def test_b():\n    assert _a_help()\n",
        "tests/test_r.py": ("def _h():\n    return 'guide.md'\n\n\ndef test_top():\n    assert _h()\n\n\n"
                            "def test_alone():\n    assert _a_help()\n")})
    base = head
    pairs = {"tests/r/a_cases.py": "import os\n\n\ndef _a_help():\n    return os.sep * 2\n\n\ndef test_a():\n    assert _a_help()\n"}
    head = _pick_change(repo, base, pairs)
    assert testpick.pick(repo, base, head, _PICK_FILES) == (
        ["tests/r/a_cases.py", "tests/r/b_cases.py", "tests/test_plugin_catalogue.py::test_cat",
         "tests/test_r.py::test_alone"], "")
    # a changed test of the case file runs only that file
    base = head
    head = _pick_change(repo, base, {"tests/r/a_cases.py": pairs["tests/r/a_cases.py"].replace(
        "assert _a_help()", "assert _a_help() or 1")})
    assert testpick.pick(repo, base, head, _PICK_FILES) == (
        ["tests/r/a_cases.py", "tests/test_plugin_catalogue.py::test_cat"], "")


_PICK_IMPORTS = "import os\n\n\ndef _a_help():\n    return 1\n\n\ndef test_a():\n    assert _a_help()\n"


@pytest.mark.parametrize("rel", ["tests/r/a_cases.py", "tests/test_r.py"])
@pytest.mark.parametrize("old, new, full", [
    ("import os\n", "", True),                       # removed: another function may still use it
    ("import os\n", "import sys\n", True),          # changed
    ("import os\n", "import os\nimport sys\n", False),   # a pure addition
    ("import os\n", "import os, sys\n", False),         # a changed line keeping every name it bound
    ("import os\n", "import os as o\n", True),
    ("import os\n", "from os import (\n    sep,\n)\n", True),   # parts of a multi-line import
])
def test_a_removed_or_changed_top_level_import_runs_in_full_and_an_added_one_stays_targeted(
        tmp_path, rel, old, new, full):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    base = _pick_change(repo, base, {rel: _PICK_IMPORTS})
    head = _pick_change(repo, base, {rel: _PICK_IMPORTS.replace(old, new)})
    entries, why = testpick.pick(repo, base, head, _PICK_FILES)
    assert testpick.changed_defs(repo, base, head, rel) == (None if full else set())
    if full:
        assert entries == [] and why == f"module-level code of {rel} changed", why
    elif rel.endswith("_cases.py"):
        assert (entries, why) == ([rel, "tests/test_plugin_catalogue.py::test_cat"], "")
    else:
        assert entries == [] and why == f"no test uses what {rel} changes"   # nothing changed that runs


@pytest.mark.parametrize("rel", ["tests/r/a_cases.py", "tests/test_r.py"])
def test_a_changed_multi_line_import_header_runs_in_full(tmp_path, rel):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    text = _PICK_IMPORTS.replace("import os\n", "from os import (\n    sep,\n)\n")
    base = _pick_change(repo, base, {rel: text})
    head = _pick_change(repo, base, {rel: text.replace("from os import (", "from posixpath import (")})
    assert testpick.changed_defs(repo, base, head, rel) is None


def test_narrow_records_targeted_or_full_and_keeps_the_full_pass_key_apart(tmp_path):
    from ttp import cli, push, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    own = push.check_list([_PICK_CMD])
    todo, lines = testpick.narrow(repo, base, head, list(own), own, None)
    assert lines == [f"{_PICK_CMD}: targeted: 1 case files, 1 tests in 1 test files"]
    c = todo[0]
    assert str(c) == _PICK_CMD and c.targeted
    assert dict(c.env)[testpick.FILES_ENV] == "tests/r/foo_cases.py\ntests/test_plugin_catalogue.py::test_cat"
    assert cli._command_key(c) != cli._command_key(own[0])   # a targeted pass is never the full check's
    assert testpick.narrow(repo, base, head, list(own), own, None, full=True)[1] == [f"{_PICK_CMD}: full: --full"]
    off = {"delivery": {"checks_targeted": False}}
    todo, lines = testpick.narrow(repo, base, head, list(own), own, off)
    assert todo == list(own) and not getattr(todo[0], "env", ()) \
        and lines == [f"{_PICK_CMD}: full: delivery.checks_targeted is false"]
    # a command given after `--` (not the project's own) and one with shell syntax run as written
    extra = push.check_list(["python3 -m pytest tests/test_r.py && true"])
    assert testpick.narrow(repo, base, head, list(own) + list(extra), own, None)[0][1] is extra[0]


def test_a_targeted_check_is_priced_and_labelled_by_its_scope_never_as_the_full_suite(tmp_path):
    # #7109: a narrowed check keeps its size (testpick.narrow); its lane cost (checklane.cost) is the full
    # checks' median times its share of their tests (or its own recorded median), and its lane label says
    # 'targeted: N tests' instead of the full command.
    from ttp import checklane, checkwall, cli, push, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    own = push.check_list([_PICK_CMD])
    todo, _ = testpick.narrow(repo, base, head, list(own), own, None)
    assert todo[0].scope == {"tests": 2, "of": 18} and todo[0].full is own[0]
    state = tmp_path / "state"
    state.mkdir()
    key, full_key = cli._commands_hash(todo), cli._commands_hash([getattr(c, "full", c) for c in todo])
    assert full_key == cli._commands_hash(list(own)) != key
    for s in (1200, 1260, 1300):
        checkwall.record_run(state, s, True, key=full_key)
    whole = checklane.cost(state, full_key, list(own))
    mine = checklane.cost(state, key, todo, None, full_key)
    assert whole == {"cls": checklane.SUITE, "est_s": 1260.0}
    assert mine == {"cls": checklane.SUITE, "est_s": 140.0, "tests": 2, "of": 18}
    assert checklane.cheaper(mine, whole) and checklane.much_cheaper(mine, whole)
    assert checklane.cost(state, key, todo) == {"cls": checklane.SUITE, "tests": 2, "of": 18}, "no full key"
    checkwall.record_run(state, 90, True, key=key)
    assert checklane.cost(state, key, todo, None, full_key)["est_s"] == 90.0, "its own median once recorded"
    # Beside another full suite, the whole median stands.
    other = push.check_list(["python3 -m pytest -q tests/test_other.py"])
    both = todo + list(other)
    checkwall.record_run(state, 1500, True, key=cli._commands_hash(list(own) + list(other)))
    assert checklane.cost(state, cli._commands_hash(both), both, None,
                          cli._commands_hash([getattr(c, "full", c) for c in both]))["est_s"] == 1500.0
    assert checklane.scope_text(todo) == "targeted: 2 tests"
    assert checklane.scope_text(both) == "targeted: 2 tests && python3 -m pytest -q tests/test_other.py"
    assert checklane.scope_text(list(own)) == _PICK_CMD and checklane.cost(state, full_key, list(own)) == whole


def test_a_targeted_ttp_checks_run_queues_for_its_lane_labelled_and_priced_by_its_scope(env, tmp_path, monkeypatch):
    # #7109: the lane `ttp checks` queues for (cli._checks_slot -> testslots.suite_hold) is labelled
    # 'targeted: N tests' and priced from the full checks' median by its share, never as the full suite.
    from ttp import checkwall, cli, push, testpick, testslots
    p, _, run, _ = _checks_repo(env, tmp_path, monkeypatch)
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    own = push.check_list([_PICK_CMD])
    todo, _ = testpick.narrow(repo, base, head, list(own), own, None)
    checkwall.record_run(p.state, 1260, True, key=cli._commands_hash(list(own)))
    seen = []

    class Seen(Exception):
        pass

    def hold(*a, **k):
        seen.append(k)
        raise Seen

    monkeypatch.setattr(testslots, "suite_hold", hold)
    for cmds in (todo, list(own)):
        with pytest.raises(Seen):
            cli._checks_slot(p, run, io.StringIO(), head, cmds=cmds, top=str(repo))
    assert seen[0]["what"] == "targeted: 2 tests" and seen[0]["cost"]["est_s"] == 140.0, seen[0]
    assert seen[1]["what"] == _PICK_CMD and seen[1]["cost"] == {"cls": 2, "est_s": 1260.0}, seen[1]


def test_the_select_plugin_keeps_only_the_listed_case_files_and_tests(tmp_path):
    from ttp import pushpass
    t = tmp_path / "proj"
    (t / "tests" / "r").mkdir(parents=True)
    (t / "tests" / "r" / "a_cases.py").write_text("def test_a1():\n    pass\n\n\ndef test_a2():\n    pass\n")
    (t / "tests" / "r" / "b_cases.py").write_text("def test_b1():\n    pass\n")
    (t / "tests" / "test_r.py").write_text(
        "import pathlib\nfor _p in sorted((pathlib.Path(__file__).parent / 'r').glob('*_cases.py')):\n"
        "    exec(compile(_p.read_text(), str(_p), 'exec'))\n\n\ndef test_top():\n    pass\n\n\n"
        "def test_other():\n    pass\n")
    (t / "tests" / "test_cat.py").write_text("def test_cat():\n    pass\n")
    env = {**os.environ, "PYTHONPATH": str(pushpass.PLUGIN_DIR), "PYTEST_ADDOPTS": "",
           "TTP_PYTEST_SELECT_FILES": "tests/r/a_cases.py\ntests/test_r.py::test_top\n"}
    env.pop("TTP_PYTEST_SELECT", None)
    env.pop("TTP_PYTEST_SELECT_IDS", None)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", pushpass.SELECT_PLUGIN, "-p", "no:cacheprovider",
                        "--rootdir", str(t), "tests/test_r.py", "tests/test_cat.py", "-rA"],
                       cwd=t, env=env, capture_output=True, text=True, timeout=120)
    ran = sorted(re.findall(r"^PASSED \S+::(\w+)", r.stdout, re.M))
    assert ran == ["test_a1", "test_a2", "test_top"], r.stdout[-2000:]



def test_a_selection_too_long_for_one_variable_goes_compressed_and_stays_targeted(tmp_path, monkeypatch):
    # #7854: runs 15844, 15845 and 15894 ran the whole required suite alone for "the selection is too long"
    # (over testpick.MAX_ENV), holding a check slot for the full run. Such a selection goes zlib-compressed
    # in TTP_PYTEST_SELECT_FILES_Z, which the select plugin reads like TTP_PYTEST_SELECT_FILES.
    from ttp import push, pushpass, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    big = [f"tests/test_tt_project_runtime.py::test_a_long_descriptive_test_name_{i}" for i in range(2000)]
    assert len("\n".join(big)) > testpick.MAX_ENV
    sent = testpick._select(big)
    assert list(sent) == [testpick.FILES_Z_ENV] and len(sent[testpick.FILES_Z_ENV]) < testpick.MAX_ENV
    assert testpick.unpack(sent[testpick.FILES_Z_ENV]).split("\n") == big
    assert testpick._select(big[:2]) == {testpick.FILES_ENV: "\n".join(big[:2])}   # a short one stays plain
    own = push.check_list([_PICK_CMD])
    for cfg in (None, _PICK_QUEUE):   # pick sizes the list as it will be sent
        monkeypatch.setattr(testpick, "pack", lambda text: "z")
        monkeypatch.setattr(testpick, "MAX_ENV", 20)
        todo, lines = testpick.narrow(repo, base, head, list(own), own, cfg)
        env = dict(getattr(todo[0], "env", ()))
        assert env.get(testpick.FILES_Z_ENV) == "z" and testpick.FILES_ENV not in env, lines
        monkeypatch.undo()
    monkeypatch.setattr(testpick, "MAX_ENV", 2)   # even compressed it does not fit: the full suite
    assert testpick.narrow(repo, base, head, list(own), own, None)[1] == [f"{_PICK_CMD}: full: the selection is too long"]
    t = tmp_path / "proj"
    (t / "tests").mkdir(parents=True)
    (t / "tests" / "test_r.py").write_text("def test_top():\n    pass\n\n\ndef test_other():\n    pass\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TTP_PYTEST_SELECT")}
    env.update(PYTHONPATH=str(pushpass.PLUGIN_DIR), PYTEST_ADDOPTS="",
               TTP_PYTEST_SELECT_FILES_Z=testpick.pack("tests/test_r.py::test_top"))
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", pushpass.SELECT_PLUGIN, "-p", "no:cacheprovider",
                        "--rootdir", str(t), "tests/test_r.py", "-rA"],
                       cwd=t, env=env, capture_output=True, text=True, timeout=120)
    assert re.findall(r"^PASSED \S+::(\w+)", r.stdout, re.M) == ["test_top"], r.stdout[-2000:]


_NESTED_OUTER = """import os, subprocess, sys, pathlib


def test_outer():
    leaked = [k for k in os.environ if k.startswith("TTP_PYTEST_SELECT")]
    assert not leaked and "ttp_pytest_select" not in os.environ.get("PYTEST_ADDOPTS", ""), os.environ
    assert PLUGIN_DIR not in os.environ.get("PYTHONPATH", "").split(os.pathsep)
    inner = pathlib.Path(__file__).parent / "inner"
    for pp in ("", os.environ.get("PYTHONPATH", "")):   # a test that sets its own PYTHONPATH, and one that keeps it
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(inner),
                            str(inner)], cwd=inner, env={**os.environ, "PYTHONPATH": pp},
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr
"""


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["serial", "xdist"])
def test_a_nested_pytest_a_targeted_test_starts_runs_its_own_tests(tmp_path, workers):
    """The targeted checks' select setting (testpick.narrow: PYTEST_ADDOPTS, TTP_PYTEST_SELECT_FILES and the
    plugin folder on PYTHONPATH) acts only in the checks' own pytest and its xdist workers: a pytest a test
    starts neither fails on the missing plugin module nor deselects all its tests (exit 5), nor has its own ini
    pythonpath replaced by the select plugin's folder (pushpass.select_opts)."""
    from ttp import pushpass
    if workers:
        pytest.importorskip("xdist")
    t = tmp_path / "proj"
    (t / "tests" / "inner" / "lib").mkdir(parents=True)
    (t / "tests" / "inner" / "pytest.ini").write_text("[pytest]\npythonpath = lib\n")
    (t / "tests" / "inner" / "lib" / "inner_mod.py").write_text("")
    (t / "tests" / "inner" / "test_inner.py").write_text("import inner_mod\n\ndef test_inner():\n    pass\n")
    (t / "tests" / "test_outer.py").write_text(_NESTED_OUTER.replace("PLUGIN_DIR", repr(str(pushpass.PLUGIN_DIR))))
    (t / "tests" / "test_other.py").write_text("def test_other():\n    pass\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TTP_PYTEST_", "PYTEST_XDIST"))}
    env.update({"PYTHONPATH": str(pushpass.PLUGIN_DIR), "TTP_PYTEST_SELECT_FILES": "tests/test_outer.py\n",
                "PYTEST_ADDOPTS": pushpass.select_opts(str(pushpass.PLUGIN_DIR))})
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(t), *workers,
                        "tests/test_outer.py", "tests/test_other.py", "-rA"],
                       cwd=t, env=env, capture_output=True, text=True, timeout=300)
    ran = sorted(re.findall(r"^PASSED \S+::(\w+)", r.stdout, re.M))
    assert r.returncode == 0 and ran == ["test_outer"], r.stdout[-3000:] + r.stderr[-2000:]


_NESTED_OUTER_INHERITED = """import os, subprocess, sys, pathlib


def test_outer():
    inner = pathlib.Path(__file__).parent / "inner"
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(inner),
                        str(inner)], cwd=inner, env=dict(os.environ), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr
"""


@pytest.mark.parametrize("form", ["-p ttp_pytest_rerun", "-pttp_pytest_rerun"])
def test_a_nested_pytest_an_added_tests_rerun_test_starts_runs_its_own_tests(tmp_path, form):
    """The added-tests rerun of a targeted `ttp checks` loads the rerun and the select plugin from the same
    folder: the select plugin keeps that folder on PYTHONPATH while PYTEST_ADDOPTS still loads another plugin
    from it, so a pytest a test starts with the inherited environment imports it and runs its own tests."""
    from ttp import addedtests, pushpass
    t = tmp_path / "proj"
    (t / "tests" / "inner").mkdir(parents=True)
    (t / "tests" / "inner" / "test_inner.py").write_text("def test_inner():\n    pass\n")
    (t / "tests" / "test_outer.py").write_text(_NESTED_OUTER_INHERITED)
    (t / "tests" / "test_other.py").write_text("def test_other():\n    pass\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TTP_PYTEST_", "PYTEST_XDIST"))}
    env.update({"PYTHONPATH": os.pathsep.join([str(pushpass.PLUGIN_DIR)] * 2),
                "PYTEST_ADDOPTS": f"{form} -p {pushpass.SELECT_PLUGIN}",
                addedtests.ENV: json.dumps({"root": str(t), "tests": [["tests/test_outer.py", "test_outer"]],
                                            "rounds": 1}),
                "TTP_PYTEST_SELECT_FILES": "tests/test_outer.py\n", "PWD": str(t)})
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(t),
                        "tests/test_outer.py", "tests/test_other.py", "-rA"],
                       cwd=t, env=env, capture_output=True, text=True, timeout=300)
    ran = sorted(re.findall(r"^PASSED \S+::(\w+)", r.stdout, re.M))
    assert r.returncode == 0 and ran == ["test_outer"], r.stdout[-3000:] + r.stderr[-2000:]


@pytest.mark.parametrize("path", ["gate_rerun", "cap_probe"])
def test_a_push_batch_gate_rerun_or_cap_probe_leaves_no_select_setting_in_a_nested_pytest(tmp_path, path):
    """A push batch's failing-test rerun (gatejudge.select_env) and cap probe (pushpass.select_env) load the
    select plugin too: it selects only their tests, and a pytest such a test starts gets none of its setting,
    so a real failure there is never masked as one on both head and tip."""
    from ttp import gatejudge, pushpass
    t = tmp_path / "proj"
    (t / "tests" / "inner").mkdir(parents=True)
    (t / "tests" / "inner" / "test_inner.py").write_text("def test_inner():\n    pass\n")
    (t / "tests" / "test_outer.py").write_text(_NESTED_OUTER.replace("PLUGIN_DIR", repr(str(pushpass.PLUGIN_DIR))))
    (t / "tests" / "test_other.py").write_text("def test_other():\n    pass\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TTP_PYTEST_", "PYTEST_XDIST"))}
    env.pop("PYTEST_ADDOPTS", None)
    sel = (gatejudge.select_env(["tests/test_outer.py::test_outer"], env) if path == "gate_rerun"
           else pushpass.select_env("^test_outer$", env))
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(t),
                        "tests/test_outer.py", "tests/test_other.py", "-rA"],
                       cwd=t, env={**env, **sel}, capture_output=True, text=True, timeout=300)
    ran = sorted(re.findall(r"^PASSED \S+::(\w+)", r.stdout, re.M))
    assert r.returncode == 0 and ran == ["test_outer"], r.stdout[-3000:] + r.stderr[-2000:]


def test_only_a_tasks_ttp_checks_narrows_so_every_push_batch_runs_the_full_suite():
    import ttp
    root = pathlib.Path(ttp.__file__).parent
    users = sorted(p.name for p in root.rglob("*.py") if p.name != "testpick.py"
                   and re.search(r"import testpick|testpick\.narrow\(", p.read_text(encoding="utf-8", errors="replace")))
    # batch.py narrows only an express landing's smoke checks (_express_checks); a normal batch runs the full set
    # handoffcheck.py reads testpick's selection helpers to name covering tests; it never narrows a check run
    # daemon.py reads testpick.checks_children to find a run's compare-side checks folders; it narrows nothing
    assert users == ["batch.py", "cli.py", "daemon.py", "handoffcheck.py"]
    from ttp import batch, cli, handoffcheck
    import inspect
    assert inspect.getsource(batch).count("testpick.narrow(") == 1 and "testpick.narrow(" in inspect.getsource(batch.Batch._express_checks)
    assert inspect.getsource(cli).count("testpick.narrow(") == 1 and "testpick.narrow(" in inspect.getsource(cli._cmd_checks)
    assert "testpick.narrow(" not in inspect.getsource(handoffcheck)


def test_a_tasks_ttp_checks_runs_delivery_task_checks_while_the_push_train_keeps_the_push_checks(env, tmp_path,
                                                                                               monkeypatch):
    """#7854: a task's own `ttp checks` runs the project's quick per-task set,
    delivery.task_checks, else the push checks (the smoke set gating a landing); a release run and the
    push train keep the push checks, so nothing lands without them."""
    from ttp import cli, project, push, testpick
    d = {"push_checks": ["full"], "task_checks": ["smoke"]}
    assert testpick.task_set(d, ["full"], "delivery.push_checks") == (["smoke"], "delivery.task_checks")
    assert testpick.task_set(d, ["full"], "delivery.push_checks", release=True) == (["full"], "delivery.push_checks")
    assert testpick.task_set({"push_checks": ["full"]}, ["full"], "delivery.push_checks") == (["full"], "delivery.push_checks")
    assert testpick.task_set(d, ["h"], push.HARNESS_UNSET) == (["h"], push.HARNESS_UNSET)
    assert "task_checks" in project.EXTRA_KEYS["delivery"]
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    smoke, full = tmp_path / "smoke.log", tmp_path / "full.log"
    p.set_config("delivery.push_checks", [f"echo full >> {full}"])
    p.set_config("delivery.task_checks", [f"echo smoke >> {smoke}"])
    try:
        cli.main(["checks"])
    except SystemExit as e:
        assert not e.code, e.code
    assert smoke.read_text() == "smoke\n" and not full.exists()



def test_delivery_checks_targeted_settings_are_validated():
    from ttp import project
    assert "checks_targeted" in project.EXTRA_KEYS["delivery"] and "checks_targeted_always" in project.EXTRA_KEYS["delivery"]
    assert "checks_task_full" in project.EXTRA_KEYS["delivery"]


def test_a_narrowed_check_spills_and_runs_its_selection_on_a_spill_host(tmp_path, monkeypatch):
    """A targeted check may spill as a full one does: spill_to ships the select plugin with the copy of
    the commit and points its PYTHONPATH entry and pythonpath option there, never at this host's folder, so on a stand-in spill
    host (fake ssh), only its selection runs."""
    from ttp import checkspill, cli, push, pushpass, remotecheck, testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    own = push.check_list([_PICK_CMD])
    c = testpick.narrow(repo, base, head, list(own), own, None)[0][0]
    assert c.targeted and checkspill.check_spills(c) and checkspill.spillable([c])
    s = cli._spill_to([c], "box1", {})[0]
    assert s.spilled and cli._command_key(s) == cli._command_key(c), "a spilled pass is reused by a run here"
    argv = push.check_argv(s, commit=head)
    env = json.loads(argv[argv.index("--env") + 1])
    assert str(pushpass.PLUGIN_DIR) not in json.dumps(env), "never this host's path there"
    assert env["PYTHONPATH"].startswith(f"$PWD/{remotecheck.SHIP_DIR}")
    there = f"$PWD/{remotecheck.SHIP_DIR}"
    assert {k: v for k, v in env.items() if k != "PYTHONPATH"} == \
        {k: v.replace(str(pushpass.PLUGIN_DIR), there) for k, v in c.env if k != "PYTHONPATH"}
    py = json.loads(argv[argv.index("--py") + 1])
    assert str(pushpass.PLUGIN_DIR / f"{pushpass.SELECT_PLUGIN}.py") in py and len(py) == len(set(py))
    s.ship_py = (py[0],)   # one already shipped (a tests gate rerun, cli._remote_select) is shipped once
    assert json.loads((a := push.check_argv(s, commit=head))[a.index("--py") + 1]) == py[:1] + sorted(set(py) - {py[0]})
    s.ship_py = ()
    a = push.check_argv(push.spill_to(list(own), "box1", {})[0], commit=head)
    assert "--py" not in a and json.loads(a[a.index("--env") + 1]) == {}, "a full check ships nothing"
    bin_, remote = _rc_fake_ssh(tmp_path)
    fake = {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "FAKE_REMOTE_TMP": str(remote)}
    run = {**os.environ, **fake}
    r = subprocess.run(push.check_argv(s, commit=head), cwd=repo, env=run, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "1 passed, 2 deselected" in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("flags", [["--release", "--full"], ["--release"]])
def test_a_release_check_runs_in_full_with_the_push_queue_on(env, tmp_path, monkeypatch, capsys, flags):
    """Review #7629: the release cut's required suite runs through `ttp checks --release`; with the push queue
    on it is never refused (--full), narrowed (testpick.narrow full=True) or fast-pathed."""
    from ttp import testpick
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"docs/n.md": "hi\n"}, True)
    p.set_config("delivery.push_queue", True)
    calls, real = [], testpick.narrow
    monkeypatch.setattr(testpick, "narrow", lambda *a, **k: (calls.append(k.get("full")), real(*a, **k))[1])
    cli.main(["checks", *flags])
    out = capsys.readouterr().out
    assert "FAST PATH" not in out and mark.exists(), "the release check skipped the project's checks"
    assert calls == [True], calls
    rec = json.loads((run / "checks.json").read_text())
    assert rec["passed"] is True and "fast_path" not in rec


def test_the_fast_path_advice_names_a_command_the_push_queue_does_not_refuse(env, tmp_path, monkeypatch, capsys):
    """Review #7629: the fast-path messages (ttp checks, prguard, the daemon's checks wait) named `ttp checks
    --full`, which a push-queue project refuses; the command they name runs the project's checks there."""
    import inspect
    import re
    from ttp import daemon, prguard
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"docs/n.md": "hi\n"}, True)
    p.set_config("delivery.push_queue", True)
    cli.main(["checks"])
    out = capsys.readouterr().out
    assert "FAST PATH" in out and not mark.exists()
    named = set()
    for said in (out, prguard._checks_problem(os.getcwd()), inspect.getsource(daemon.Daemon._checks_wait)):
        said = said[re.search(r"fast.path", said, re.I).start():]   # the advice after the fast-path text
        hits = re.findall(r"`ttp checks([^`]*)`", said)
        assert hits, said
        named.add(tuple(hits[0].split()))
    assert len(named) == 1, named
    [flags] = named
    cli.main(["checks", *flags])
    assert "FAST PATH" not in capsys.readouterr().out and mark.exists(), "the advice ran no project check"
    rec = json.loads((run / "checks.json").read_text())
    assert rec["passed"] is True and prguard.candidate_record(rec) and not rec.get("fast_path")


def _select_module(folder):
    """The select plugin loaded from a copy in `folder`, as a checks env imports it."""
    import importlib.util
    import shutil
    from ttp import pushpass
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy(pushpass.PLUGIN_DIR / f"{pushpass.SELECT_PLUGIN}.py", folder)
    spec = importlib.util.spec_from_file_location("ttp_select_copy", folder / f"{pushpass.SELECT_PLUGIN}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_select_plugin_puts_back_the_ini_pythonpath_its_override_replaced_from_the_ini_file(tmp_path, monkeypatch):
    """pytest 9 merges `-o pythonpath=<plugin dir>` into the config's inicfg: the project's own value is
    read from its ini file, never from inicfg."""
    import sys
    from types import SimpleNamespace
    here = tmp_path / "plug"
    mod = _select_module(here)
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = src lib\n")
    cleanups = []
    cfg = SimpleNamespace(getini=lambda name: [str(here)], inicfg={"pythonpath": str(here)},
                          inipath=tmp_path / "pytest.ini", invocation_params=SimpleNamespace(dir=tmp_path),
                          add_cleanup=cleanups.append)
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[:2] == [str(tmp_path / "src"), str(tmp_path / "lib")]
    cleanups[0]()
    assert str(tmp_path / "src") not in sys.path


def test_the_select_plugin_unwraps_pytest9s_configvalue_wrapped_override(tmp_path, monkeypatch):
    """A pytest 9 inicfg value is a ConfigValue object even when it holds our own `-o` override:
    the override is spotted (resolved it equals what getini returns) and the run's own value is
    then read from the ini file, not the override's entries."""
    import sys
    mod = _select_module(tmp_path / "plug")
    plug = str(tmp_path / "plug")
    cfg = _cfg(tmp_path, "[pytest]\npythonpath = own-file-entry\n", _ConfigValue(f"'{plug}' own"),
               "pytest.ini", given=[plug, str(tmp_path / "own")])
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[0] == str(tmp_path / "own-file-entry")


def test_the_select_plugin_unwraps_pytest9s_configvalue_wrapped_own_value(tmp_path, monkeypatch):
    """A pytest 9 inicfg value holding the ini file's own entries (not the override) is used as it
    is once unwrapped, restoring those entries, never dropped for being a ConfigValue object."""
    import sys
    mod = _select_module(tmp_path / "plug")
    plug = str(tmp_path / "plug")
    cfg = _cfg(tmp_path, "", _ConfigValue("own-entry"), "pytest.ini", given=[plug, str(tmp_path / "elsewhere")])
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[0] == str(tmp_path / "own-entry")


def test_the_select_option_names_the_plugin_folder_then_the_projects_own_ini_pythonpath(tmp_path):
    """The option carries the plugin folder first and the ini's own entries after it, so a `-p` plugin loaded
    from them imports before the plugin could restore them (pytest 8.4+); with no ini it names the folder only."""
    from ttp import pushpass
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = src 'my lib'\n")
    opts = shlex.split(pushpass.select_opts("/plug in", "-x", str(tmp_path)))
    assert opts[:2] == ["-o", "pythonpath='/plug in' src 'my lib'"] and opts[2:] == ["-x", "-p", pushpass.SELECT_PLUGIN]
    assert shlex.split(pushpass.select_opts("/plug in"))[:2] == ["-o", "pythonpath='/plug in'"]


def test_ini_pythonpath_never_reads_an_ini_above_the_tree_root_itself(tmp_path):
    """The tree pytest runs in is the unit: pytest's config search walks up, so an ini in a folder
    above the tree root (a parent of the checkout) is never the tree's own ini, plain read as sha read."""
    from ttp import pushpass
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = above\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    assert pushpass.ini_pythonpath(str(tree)) == []


def test_the_select_option_reads_the_ini_pythonpath_of_the_commit_a_remote_base_rerun_copies(tmp_path):
    """A remote base rerun runs the base commit's tree, so the option carries that commit's ini entries,
    never the head checkout's edited ones."""
    from ttp import pushpass
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = lib\n")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = src\n")
    assert pushpass.ini_pythonpath(str(tmp_path)) == ["src"]
    assert pushpass.ini_pythonpath(str(tmp_path), base) == ["lib"]
    (tmp_path / "pytest.ini").unlink()
    assert pushpass.ini_pythonpath(str(tmp_path)) == [] and pushpass.ini_pythonpath(str(tmp_path), base) == ["lib"]


def test_a_nested_pytest_loses_the_select_plugins_pythonpath_option_for_a_folder_with_a_space(tmp_path, monkeypatch):
    from ttp import pushpass
    here = tmp_path / "a b"
    mod = _select_module(here)
    import shlex
    monkeypatch.setenv("PYTEST_ADDOPTS", pushpass.select_opts(str(here), "-x"))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    mod._strip_env()
    assert os.environ["PYTEST_ADDOPTS"] == "-x"


def test_a_narrowed_check_on_a_spill_host_names_the_shipped_plugin_folder_in_every_variable():
    from ttp import push, pushpass, remotecheck
    local = str(pushpass.PLUGIN_DIR)
    env, py = push._ship_plugins({"PYTHONPATH": local, "PYTEST_ADDOPTS": pushpass.select_opts(local)}, ())
    assert py and not any(local in v for v in env.values())
    opt = shlex.split(env["PYTEST_ADDOPTS"])[1]   # the option's raw value: one word in PYTEST_ADDOPTS
    assert shlex.split(opt)[0] == "pythonpath=$PWD/" + remotecheck.SHIP_DIR
    assert opt.startswith("pythonpath='$PWD/" + remotecheck.SHIP_DIR + "'"), opt


def _cfg(tmp_path, ini_text, inicfg_value, ininame, given=None):
    from types import SimpleNamespace
    (tmp_path / ininame).write_text(ini_text)
    return SimpleNamespace(getini=lambda name: given or [str(tmp_path / "plug")],
                           inicfg={"pythonpath": inicfg_value},
                           inipath=tmp_path / ininame, invocation_params=SimpleNamespace(dir=tmp_path),
                           add_cleanup=lambda fn: None)


class _ConfigValue:
    """A pytest 9 inicfg value: every one is a ConfigValue object holding the raw value, not the
    str or list pytest 8 and older keep in inicfg."""
    def __init__(self, value):
        self.value = value


def test_the_select_plugin_restores_a_setup_cfg_pythonpath(tmp_path, monkeypatch):
    """The ini read is standard library only (no _pytest import), so it must still cover pytest's
    other ini shapes: a setup.cfg value comes from its [tool:pytest] section."""
    import sys
    mod = _select_module(tmp_path / "plug")
    cfg = _cfg(tmp_path, "[tool:pytest]\npythonpath = src\n", str(tmp_path / "plug"), "setup.cfg")
    before = list(sys.path)
    monkeypatch.setattr(sys, "path", before)
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[0] == str(tmp_path / "src")


def test_the_select_plugin_keeps_the_ini_value_pytest8_reads_from_a_toml_file(tmp_path, monkeypatch):
    """A config whose value inicfg already holds (pytest 8 and older: inicfg is the file's own) is
    used as it is: the file read is only for the merged inicfg pytest 9 leaves."""
    import sys
    mod = _select_module(tmp_path / "plug")
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = 'src'\n")
    cfg = _cfg(tmp_path, "", str(tmp_path / "src"), "pyproject.toml")
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[0] == str(tmp_path / "src")


def test_the_select_plugin_restores_a_toml_lists_entries_whole(tmp_path, monkeypatch):
    """A toml pythonpath is a list whose each element is one entry, as pytest's ini `paths` type
    reads it: an entry with a space in it is restored whole, never split into bogus folders."""
    import sys
    mod = _select_module(tmp_path / "plug")
    cfg = _cfg(tmp_path, "", ["src", "my lib"], "pyproject.toml")
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[:2] == [str(tmp_path / "src"), str(tmp_path / "my lib")]


def test_the_select_plugin_restores_nothing_when_it_cannot_read_the_ini_file(tmp_path, monkeypatch):
    """A merged inicfg (pytest 9) whose ini file has no readable value — a toml ini has no Python
    3.9 parser, a missing file none at all — restores nothing, never its own override value."""
    import sys
    mod = _select_module(tmp_path / "plug")
    before = list(sys.path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name, text in (("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = 'src'\n"),
                       ("pytest.ini", "")):
        cfg = _cfg(tmp_path, text, str(tmp_path / "plug"), name)
        mod.pytest_load_initial_conftests(cfg)
        assert sys.path == before, name


def test_the_select_plugin_recognizes_its_own_override_through_a_symlinked_plugin_folder(tmp_path, monkeypatch):
    """The override check compares realpaths, as the hook's own entry gate does: a plugin folder
    reached through a symlink still counts as our `-o` override, not as the project's value."""
    import os
    import sys
    mod = _select_module(tmp_path / "plug")
    os.symlink(tmp_path / "plug", tmp_path / "link")
    cfg = _cfg(tmp_path, "[pytest]\npythonpath = src\n", str(tmp_path / "link"), "pytest.ini")
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.pytest_load_initial_conftests(cfg)
    assert sys.path[0] == str(tmp_path / "src")


def test_a_select_rerun_from_a_nested_folder_imports_the_runs_own_ini_pythonpath(tmp_path):
    """The select option carries the tree top's ini pythonpath, which pytest resolves against the
    run's own ini folder: a rerun run from a nested folder (cd sub && pytest) still imports what
    its own ini's pythonpath names, not only the top's entries."""
    from ttp import pushpass
    t = tmp_path / "proj"
    (t / "lib").mkdir(parents=True)
    (t / "pytest.ini").write_text("[pytest]\npythonpath = lib\n")
    (t / "sub" / "src").mkdir(parents=True)
    (t / "sub" / "pytest.ini").write_text("[pytest]\npythonpath = src\n")
    (t / "sub" / "src" / "inner_mod.py").write_text("X = 1\n")
    (t / "sub" / "tests" / "test_sub.py").parent.mkdir(parents=True)
    (t / "sub" / "tests" / "test_sub.py").write_text("import inner_mod\n\ndef test_sub():\n    assert inner_mod.X == 1\n")
    env = _pytest_child_env()
    env.update({"PYTHONPATH": str(pushpass.PLUGIN_DIR),
                "PYTEST_ADDOPTS": pushpass.select_opts(str(pushpass.PLUGIN_DIR), "", str(t))})
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                       cwd=t / "sub", env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr


def test_a_select_rerun_under_another_ini_imports_that_inis_own_pythonpath(tmp_path):
    """A rerun told to run under another ini (`pytest -c other.ini`) keeps that ini's own pythonpath
    too: the plugin restores it, as the option only replaced it with the tree top's entries."""
    from ttp import pushpass
    t = tmp_path / "proj"
    (t / "src").mkdir(parents=True)
    (t / "pytest.ini").write_text("[pytest]\npythonpath = lib\n")
    (t / "other.ini").write_text("[pytest]\npythonpath = src\n")
    (t / "src" / "inner_mod.py").write_text("X = 1\n")
    (t / "tests").mkdir()
    (t / "tests" / "test_c.py").write_text("import inner_mod\n\ndef test_c():\n    assert inner_mod.X == 1\n")
    env = _pytest_child_env()
    env.update({"PYTHONPATH": str(pushpass.PLUGIN_DIR),
                "PYTEST_ADDOPTS": pushpass.select_opts(str(pushpass.PLUGIN_DIR), "", str(t))})
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", "other.ini", "tests"],
                       cwd=t, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr


def test_a_landings_smoke_run_adds_the_changes_own_new_tests_and_what_its_files_reach(tmp_path):
    # Five landings passed the smoke suite and failed after landing on tests the smoke list did not hold,
    # tests testpick would have picked: the smoke run now adds them, the change's own new tests first.
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {
        "plugins/x/runtime/ttp/bar.py": "X = 1\n\n\ndef bar_one():\n    return 2\n\n\ndef bar_two():\n    return 2\n",
        "tests/r/foo_cases.py": ("from ttp import foo\n\n\ndef test_foo():\n    assert foo.foo_one()\n\n\n"
                                 "def test_foo_new():\n    assert foo.foo_one()\n")})
    got, note = testpick.also(repo, base, head, _PICK_FILES)
    assert got[0] == "tests/r/foo_cases.py::test_foo_new" and "tests/r/foo_cases.py" not in got, got
    assert "tests/r/bar_cases.py::test_bar_one" in got and note == "2 tests added", (got, note)   # a case file adds its nearest tests
    # Over the cap the change's own test stays and the units its files reach are left to the run after landing.
    got, note = testpick.also(repo, base, head, _PICK_FILES, cap=1)
    assert got == ["tests/r/foo_cases.py::test_foo_new"] and "1 more in 1 units left" in note, (got, note)


def test_a_changed_helper_of_a_test_file_adds_the_tests_that_use_it_not_only_its_own_tests(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"tests/test_r.py": (
        "def _h():\n    return 'guide.md!'\n\n\ndef test_top():\n    assert _h()\n\n\ndef test_alone():\n    pass\n")})
    got, _ = testpick.also(repo, base, head, _PICK_FILES)
    assert got == ["tests/test_r.py::test_top"], got


def test_the_units_word_index_finds_the_same_units_as_the_regex_search(tmp_path):
    from ttp import testpick
    repo, _ = _pick_repo(tmp_path)
    us = testpick.units(repo, _PICK_FILES)
    for word in ("foo_one", "bar_two", "test_top", "guide", "guide.md", "nothing_here", "_h"):
        assert testpick._naming(us, word, False) == testpick._naming(dict(us), word, False), word


def test_a_changed_conftest_helper_keeps_an_unchanged_test_of_a_changed_test_file_that_names_it(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    text = (repo / "tests/test_r.py").read_text()
    base = _pick_change(repo, base, {"tests/conftest.py": "def arm_alarm():\n    return 0\n",
                                     "tests/test_r.py": text + "\n\ndef test_armed():\n    assert arm_alarm\n"})
    head = _pick_change(repo, base, {"tests/conftest.py": "def arm_alarm():\n    return 1\n",
                                     "tests/test_r.py": text.replace("def test_alone():\n    pass",
                                                                     "def test_alone():\n    assert 1")
                                     + "\n\ndef test_armed():\n    assert arm_alarm\n"})
    got, _ = testpick.also(repo, base, head, _PICK_FILES)
    assert got == ["tests/test_r.py::test_alone", "tests/test_r.py::test_armed"], got


def test_the_nearest_tests_come_first_under_a_small_cap_the_module_importers_last(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    base = _pick_change(repo, base, {"tests/r/aaa_cases.py": "from ttp import foo\n\n\ndef test_aaa():\n    pass\n"})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"})
    assert testpick.also(repo, base, head, _PICK_FILES, cap=1)[0] == ["tests/r/foo_cases.py::test_foo"]
    got, note = testpick.also(repo, base, head, _PICK_FILES, cap=2)
    assert got == ["tests/r/foo_cases.py::test_foo", "tests/r/aaa_cases.py"], got


def test_a_case_file_reached_through_a_changed_function_adds_only_its_tests_that_name_it_or_its_callers(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    mod = "def inner():\n    return {}\n\n\ndef outer():\n    return inner()\n"
    base = _pick_change(repo, base, {
        "plugins/x/runtime/ttp/hop.py": mod.format(1),
        "tests/r/hop_cases.py": ("from ttp import hop\n\n\ndef test_hop_outer():\n    assert hop.outer()\n\n\n"
                                 "def test_hop_none():\n    pass\n")})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/hop.py": mod.format(2)})
    assert testpick._hot(repo, base, head, ["plugins/x/runtime/ttp/hop.py"], testpick.units(repo, _PICK_FILES)) \
        == {"inner": 0, "outer": 1}
    got, _ = testpick.also(repo, base, head, _PICK_FILES)
    assert got == ["tests/r/hop_cases.py::test_hop_outer"], got


def test_a_test_two_hops_from_a_changed_function_or_scanning_its_folder_ranks_after_the_one_naming_it(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    mod = "def leaf():\n    return {}\n\n\ndef mid():\n    return leaf()\n\n\ndef top():\n    return mid()\n"
    base = _pick_change(repo, base, {
        "plugins/x/runtime/ttp/chain.py": mod.format(1),
        "tests/r/chain_cases.py": ("from ttp import chain\n\n\ndef test_chain_leaf():\n    assert chain.leaf()\n\n\n"
                                   "def test_chain_top():\n    assert chain.top()\n")})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/chain.py": mod.format(2)})
    got, _ = testpick.also(repo, base, head, _PICK_FILES)
    assert got == ["tests/r/chain_cases.py::test_chain_leaf", "tests/r/chain_cases.py::test_chain_top"], got
    assert testpick.also(repo, base, head, _PICK_FILES, cap=1)[0] == ["tests/r/chain_cases.py::test_chain_leaf"]


def test_a_test_that_parses_a_changed_modules_source_outranks_the_many_that_only_quote_its_name(tmp_path):
    # Cycle 11485: a test that parses push.py's source ranked about 166 among the tests quoting "push", past the cap.
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    quote = "from ttp import push\n\n\n" + "".join(f"def test_quote_{i}():\n    assert push, \"push\"\n\n\n" for i in range(4))
    base = _pick_change(repo, base, {
        "tests/r/aaa_cases.py": quote,
        "tests/r/zzz_cases.py": ("import ast\nfrom ttp import push\n\n\ndef test_zzz_loads_every_module():\n"
                                 "    assert ast.parse(open(\"push.py\").read(), \"push\")\n")})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/push.py": "def run():\n    pass\n\n\ndef landed():\n    pass\n"})
    assert testpick.also(repo, base, head, _PICK_FILES, cap=1)[0] == ["tests/r/zzz_cases.py::test_zzz_loads_every_module"]


def test_a_test_naming_several_changed_files_outranks_those_naming_one_and_a_manifest_names_nothing(tmp_path):
    # Cycle 11497: the host_reboot tests name two of the change's wrapper files, 420 tests named one of them (or the manifest).
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    one = "".join(f"def test_one_{i}():\n    assert \"sudo\", \"plugin.json\"\n\n\n" for i in range(4))
    base = _pick_change(repo, base, {
        "tests/r/aaa_cases.py": one,
        "tests/r/zzz_cases.py": "def test_zzz_reboot():\n    assert \"sudo\", \"ipmitool\"\n"})
    head = _pick_change(repo, base, {"plugins/x/template/bin/sudo": "#!/bin/sh\n", "plugins/x/template/bin/ipmitool": "#!/bin/sh\n",
                                     "plugins/x/.claude-plugin/plugin.json": "{\"version\": \"2\"}\n"})
    assert testpick.also(repo, base, head, _PICK_FILES, cap=1)[0] == ["tests/r/zzz_cases.py::test_zzz_reboot"]


def test_the_select_plugin_runs_added_tests_beside_a_marker_selected_run(tmp_path):
    from ttp import pushpass
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "pytest.ini").write_text("[pytest]\nmarkers =\n    tt_smoke\n")
    (proj / "tests" / "test_a.py").write_text(
        "import pytest\n\n\n@pytest.mark.tt_smoke\ndef test_smoke():\n    pass\n\n\ndef test_added():\n    pass\n\n\n"
        "def test_left():\n    pass\n")

    def run(env):
        r = subprocess.run([sys.executable, "-m", "pytest", "-p", "ttp_pytest_select", "-m", "tt_smoke",
                            "tests/test_a.py", "-v"], cwd=proj, capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": str(pushpass.PLUGIN_DIR), **env})
        return {w for w in ("test_smoke", "test_added", "test_left") if f"::{w} PASSED" in r.stdout}, r.stdout
    assert run({})[0] == {"test_smoke"}
    ran, out = run({"TTP_PYTEST_SELECT_ALSO": "tests/test_a.py::test_added", "TTP_PYTEST_SELECT_ALSO_MARK": "tt_smoke"})
    assert ran == {"test_smoke", "test_added"}, out


def test_a_batch_widens_its_smoke_check_with_the_added_tests_unless_the_project_turns_it_off(tmp_path):
    import types
    from ttp import batch, push
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"tests/r/foo_cases.py": (
        "from ttp import foo\n\n\ndef test_foo():\n    assert foo.foo_one()\n\n\ndef test_foo_new():\n    pass\n")})
    cfg: dict = {}
    me = types.SimpleNamespace(
        wt=repo, entries=[{"head": head}], p=types.SimpleNamespace(config=lambda: cfg, state=tmp_path / 'state'),
        _checkout=lambda sha: _pick_git(repo, "checkout", "-q", "--detach", sha))
    checks = [push.Check("python3 -m pytest -q -m tt_smoke tests/test_r.py tests/test_plugin_catalogue.py")]
    out = batch.Batch._smoke_also(me, base, checks)
    env = dict(out[0].env)
    assert env["TTP_PYTEST_SELECT_ALSO"] == "tests/r/foo_cases.py::test_foo_new", env
    assert env["TTP_PYTEST_SELECT_ALSO_MARK"] == "tt_smoke" and not getattr(out[0], "targeted", False)
    assert _pick_git(repo, "rev-parse", "HEAD") == base   # left on the tip it was given
    cfg["delivery"] = {"smoke_also": False}
    assert batch.Batch._smoke_also(me, base, checks) == checks
    assert batch.Batch._smoke_also(me, base, [push.Check("python3 -m pytest -q tests/test_r.py")]) \
        == [push.Check("python3 -m pytest -q tests/test_r.py")]


def test_the_cover_map_keeps_each_test_its_newest_functions_and_drops_the_ones_most_tests_call(tmp_path):
    import json
    from ttp import testcover
    state, rec = tmp_path / "state", tmp_path / "rec"
    state.mkdir(), rec.mkdir()
    assert testcover.load(state) == {} and testcover.due(state) and testcover.merge(state, rec) == 0
    (rec / "1.json").write_text(json.dumps({"t.py::a": ["m.py:one", "m.py:all"], "t.py::b": ["m.py:all", "m.py:two"]}))
    (rec / "2.json").write_text("not json")
    assert testcover.merge(state, rec, "abc") == 2 and not testcover.due(state)
    assert testcover.load(state) == {"m.py:one": ["t.py::a"], "m.py:all": ["t.py::a", "t.py::b"], "m.py:two": ["t.py::b"]}
    (rec / "1.json").write_text(json.dumps({"t.py::a": ["m.py:three"]}))   # a re-run test replaces its functions
    testcover.merge(state, rec)
    got = testcover.load(state)
    assert got["m.py:three"] == ["t.py::a"] and "m.py:one" not in got and got["m.py:two"] == ["t.py::b"], got
    assert testcover.due(state, now=time.time() + testcover.MAX_AGE_S + 5)
    (rec / "1.json").write_text(json.dumps({f"t.py::{i}": ["m.py:busy"] for i in range(testcover.MAX_TESTS + 1)}))
    testcover.merge(state, rec)
    assert "m.py:busy" not in testcover.load(state)   # no signal in a function that many tests call
    (state / testcover.FILE).write_text("[1]")
    assert testcover.load(state) == {}
    cover = {"m.py:f": ["t::a", "t::b"], "m.py:g": ["t::b"]}
    assert testcover.covering(cover, {"m.py": {"f", "g", "h"}, "o.py": {"f"}}) == {"t::a": 2, "t::b": 1}


def test_a_cover_map_adds_the_tests_that_call_a_changed_function_though_nothing_links_them_statically(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n\n\ndef rare():\n    pass\n"})
    assert testpick.also(repo, base, head, _PICK_FILES)[0] == []   # no map: the static pick, unchanged
    cover = {"plugins/x/runtime/ttp/nobody.py:lonely": ["tests/r/other_cases.py::test_other_3", "tests/test_r.py::test_alone",
                                                        "tests/r/other_cases.py::test_gone"],
             "plugins/x/runtime/ttp/nobody.py:other": ["tests/r/foo_cases.py::test_foo"]}
    got, _ = testpick.also(repo, base, head, _PICK_FILES, cover=cover)
    assert sorted(got) == ["tests/r/other_cases.py::test_other_3", "tests/test_r.py::test_alone"], got   # not the unknown test
    cover["plugins/x/runtime/ttp/nobody.py:lonely"] = ["tests/r/foo_cases.py::test_foo", "tests/test_r.py::test_alone"]
    cover["plugins/x/runtime/ttp/nobody.py:rare"] = ["tests/test_r.py::test_alone"]
    assert testpick.also(repo, base, head, _PICK_FILES, cap=1, cover=cover)[0] == ["tests/test_r.py::test_alone"]
    assert testpick.also(repo, base, head, _PICK_FILES, cover={})[0] == []


def test_a_cover_map_keeps_a_share_of_the_cap_for_its_tests_when_the_static_pick_fills_it(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    head = _pick_change(repo, base, {
        "plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n",
        "plugins/x/runtime/ttp/bar.py": "X = 1\n\n\ndef bar_one():\n    return 2\n\n\ndef bar_two():\n    return 3\n",
        "plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n"})
    static, _ = testpick.also(repo, base, head, _PICK_FILES, cap=3)
    assert sorted(static) == ["tests/r/bar_cases.py::test_bar_one", "tests/r/bar_cases.py::test_bar_two", "tests/r/foo_cases.py::test_foo"]
    callers = ["tests/r/other_cases.py::test_other_3"] + [f"tests/x.py::t{i}" for i in range(19)]   # a function 20 tests call
    got, _ = testpick.also(repo, base, head, _PICK_FILES, cap=3, cover={"plugins/x/runtime/ttp/nobody.py:lonely": callers})
    assert "tests/r/other_cases.py::test_other_3" in got and len(got) == 3 and set(got) < set(static) | set(got), got


def test_the_cover_plugin_records_the_functions_each_test_calls_and_leaves_a_child_pytest_alone(tmp_path):
    import json
    from ttp import testcover
    proj, rec = tmp_path / "proj", tmp_path / "rec"
    (proj / "lib").mkdir(parents=True), (proj / "tests").mkdir(), rec.mkdir()
    (proj / "lib/mod.py").write_text("def used():\n    return helper()\n\n\ndef helper():\n    return 1\n\n\ndef idle():\n    pass\n")
    (proj / "tests/test_a.py").write_text(
        "import sys\nimport pytest\nsys.path.insert(0, 'lib')\nimport mod\n\n\n"
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_a(n):\n    assert mod.used() == n or n == 2\n\n\n"
        "def test_b():\n    pass\n\n\ndef test_child_has_no_plugin():\n    import os\n"
        "    assert 'TTP_PYTEST_COVER' not in os.environ and 'ttp_pytest_cover' not in os.environ.get('PYTEST_ADDOPTS', '')\n")
    env = {**os.environ, **testcover.env(rec, os.environ)}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_a.py"], cwd=proj,
                       capture_output=True, text=True, env=env)
    assert "4 passed" in r.stdout, r.stdout
    assert testcover.merge(tmp_path / "state", rec) == 3
    got = testcover.load(tmp_path / "state")
    assert got["lib/mod.py:used"] == ["tests/test_a.py::test_a"] and got["lib/mod.py:helper"] == ["tests/test_a.py::test_a"], got
    assert "lib/mod.py:idle" not in got and not any(f.startswith("tests/") for f in got), got
    assert not any("ttp_pytest_cover" in f for f in got), got
    # Under xdist the controller keeps the variable for its workers, which record.
    pytest.importorskip("xdist")
    rec2 = tmp_path / "rec2"
    rec2.mkdir()
    env = {**os.environ, **testcover.env(rec2, os.environ)}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "2", "tests/test_a.py"],
                       cwd=proj, capture_output=True, text=True, env=env)
    assert "4 passed" in r.stdout, r.stdout
    assert testcover.merge(tmp_path / "state2", rec2) == 3
    assert testcover.load(tmp_path / "state2")["lib/mod.py:used"] == ["tests/test_a.py::test_a"]


def test_narrow_to_entries_narrows_every_plain_pytest_check_to_the_entries_and_refuses_what_it_cannot(tmp_path):
    from ttp import cli, push, testpick
    repo, _ = _pick_repo(tmp_path)
    smoke = "python3 -m pytest -q -m slow tests/test_r.py"
    own = push.check_list([_PICK_CMD, "python3 -m pytest -q -k foo tests/test_r.py", smoke, "ruff check ."])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py", "tests/test_plugin_catalogue.py::test_cat"])
    assert not why and [str(c) for c in todo] == [_PICK_CMD, smoke]   # a -k run and a lint command are left out
    assert todo[0].targeted and dict(todo[0].env)[testpick.FILES_ENV] == \
        "tests/test_r.py\ntests/test_plugin_catalogue.py::test_cat"
    assert cli._command_key(todo[0]) != cli._command_key(own[0])   # never the full check's pass
    assert todo[0].scope == {"tests": 3, "of": 18} and "of" in todo[1].scope   # priced by its own size
    assert dict(todo[1].env)["TTP_PYTEST_SELECT_ALSO_MARK"] == "slow"   # a smoke check runs the named tests too
    assert "(commit it first): tests/nope.py" in testpick.narrow_to_entries(repo, "HEAD", own, ["tests/nope.py"])[1]
    assert "no plain local pytest check of the project holds" in testpick.narrow_to_entries(repo, "HEAD", [own[1], own[3]], ["tests/test_r.py"])[1]


@pytest.mark.parametrize("flags", [["--full"], ["--release"], ["--purpose", "harness"], ["--", "true"]])
def test_ttp_checks_tests_runs_only_the_named_tests_so_it_refuses_a_whole_run_flag(env, tmp_path, monkeypatch,
                                                                                capsys, flags):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"tests/t.py": "def test_t():\n    pass\n"}, True)
    with pytest.raises(SystemExit):
        cli.main(["checks", "--tests", "tests/t.py", *flags])
    assert "--tests runs only the named tests" in capsys.readouterr().err and not mark.exists()


@pytest.mark.parametrize("check", ["python3 -m pytest -q tests/t.py tests/u.py",
                                   "python3 -m pytest -q -m smoke tests/t.py tests/u.py"])
def test_ttp_checks_tests_runs_the_named_file_and_keeps_its_record_apart_from_the_full_pass(env, tmp_path,
                                                                                         monkeypatch, capsys, check):
    from ttp import prguard
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "tests/t.py": "def test_t():\n    pass\n", "tests/u.py": "def test_u():\n    assert False\n"}, False)
    p.set_config("delivery.push_checks", [check])
    with pytest.raises(SystemExit):
        cli.main(["checks"])
    full = (run / "checks.json").read_text()
    assert json.loads(full)["passed"] is False   # the full run fails on u
    capsys.readouterr()
    cli.main(["checks", "--tests", "tests/t.py"])
    rec = json.loads((run / prguard.NARROW_FILE).read_text())
    assert rec["passed"] is True and rec["narrow"] == ["tests/t.py"], capsys.readouterr().out
    assert (run / "checks.json").read_text() == full   # the narrow pass replaced nothing
    assert "1 passed, 1 deselected" in (run / "checks.log").read_text()   # only t ran, u was deselected
    with pytest.raises(SystemExit):
        cli.main(["checks", "--tests", "tests/nope.py"])
    assert "(commit it first): tests/nope.py" in capsys.readouterr().err


def test_a_full_run_on_a_tree_with_only_a_narrow_pass_runs_the_checks(env, tmp_path, monkeypatch, capsys):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "tests/t.py": "def test_t():\n    pass\n", "tests/u.py": "def test_u():\n    assert False\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py tests/u.py"])
    cli.main(["checks", "--tests", "tests/t.py"])   # passes: u is deselected
    capsys.readouterr()
    with pytest.raises(SystemExit):   # the full run is no recorded pass: it runs u and fails
        cli.main(["checks"])
    assert "(recorded)" not in capsys.readouterr().out and json.loads((run / "checks.json").read_text())["passed"] is False


def test_a_narrow_run_never_joins_the_queue_a_full_run_of_the_task_waits_in(env, tmp_path, monkeypatch):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"tests/t.py": "def test_t():\n    pass\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    monkeypatch.setenv("TTP_TASK", "7")   # a record needs the run's task
    from ttp import checkjoin
    recs = []
    real = cli._checks_join_register

    def register(*a, **k):
        me = real(*a, **k)
        if me is not None:
            recs.append(checkjoin.read(me))
        return me

    monkeypatch.setattr(cli, "_checks_join_register", register)
    cli.main(["checks", "--tests", "tests/t.py"])
    assert len(recs) == 1 and not recs[0].get("lane"), "a narrow run records no lane of the full runs"
    cli.main(["checks"])
    assert len(recs) == 2 and recs[1].get("lane"), recs


def test_a_narrow_run_that_ends_without_a_verdict_leaves_the_full_pass_record_alone(env, tmp_path, monkeypatch, capsys):
    from ttp import prguard
    from ttp import cli
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("def test_t():\n    pass\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "t"], check=True)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    stub, ran = _fake_python(tmp_path, find_rc=3)   # the checks' python cannot import pytest: no verdict
    _as_checks_python_env(tmp_path, monkeypatch, stub)
    monkeypatch.setenv("PATH", f"{stub}{os.pathsep}{os.environ['PATH']}")
    (run / "checks.json").write_text('{"passed": true}')
    with pytest.raises(SystemExit) as e:
        cli.main(["checks", "--fresh", "--tests", "tests/t.py"])
    assert e.value.code == 75 and json.loads((run / "checks.json").read_text()) == {"passed": True}
    assert json.loads((run / prguard.NARROW_FILE).read_text())["env_fault"] == "env:missing-runner:pytest"
    capsys.readouterr()


def test_a_foreground_narrow_run_is_no_pass_for_result_passed(tmp_path):
    from ttp import cli
    (tmp_path / "checks.running").write_text(json.dumps({"since": 5.0, "pid": os.getpid(), "ended": 6.0, "rc": 0,
                                                        "tests": ["tests/t.py"]}))
    assert cli._checks_passed(tmp_path) == 1


def test_ttp_checks_tests_refuses_a_test_file_the_head_does_not_hold(env, tmp_path, monkeypatch, capsys):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"tests/t.py": "def test_t():\n    pass\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    Path("tests/new.py").write_text("def test_n():\n    pass\n")   # not committed
    for extra in ([], ["--base", "HEAD"]):
        for entry in ("tests/new.py", "tests"):   # a file not in the head, a directory
            with pytest.raises(SystemExit):
                cli.main(["checks", "--tests", entry, *extra])
            got = capsys.readouterr()
            assert f"(commit it first): {entry}" in got.err + got.out


def test_narrow_to_entries_gives_each_check_only_the_entries_it_holds(tmp_path):
    from ttp import push, testpick
    repo, _ = _pick_repo(tmp_path)
    one = push.check_list(["python3 -m pytest -q tests/test_r.py", "python3 -m pytest -q tests/test_plugin_catalogue.py"])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", one, ["tests/test_r.py"])
    assert not why and [str(c) for c in todo] == [str(one[0])]   # the other check would collect nothing (rc 5)


def _compare_record(run):
    """The one record of the one `--base` invocation made in `run`."""
    (one,) = (run / "compare").glob("*/checks-compare.json")
    return one


def test_ttp_checks_tests_base_runs_each_entry_on_the_base_and_the_head(env, tmp_path, monkeypatch, capsys):
    from ttp import cli
    cli_, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n",
        "tests/w.py": "def test_w():\n    pass\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py tests/w.py"])
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py", "tests/w.py", "--base", "HEAD~1"])
    out = capsys.readouterr().out
    assert r.value.code == 1, out   # t is new (fails on the base, passes on the head), w passes on the base too
    got = json.loads(_compare_record(run).read_text())
    assert got["files"] == {"tests/t.py": {"base": "fail", "head": "pass"},
                            "tests/w.py": {"base": "pass", "head": "pass"}} and got["proven_new"] is False
    assert "tests/t.py: base fail, head pass: fails on the base" in out and "tests/w.py: base pass, head pass: NOT" in out
    assert subprocess.run(["git", "worktree", "list"], capture_output=True, text=True).stdout.count("\n") == 1


def test_ttp_checks_tests_base_proves_a_new_test_and_refuses_a_ref_that_names_no_commit(env, tmp_path, monkeypatch,
                                                                                    capsys):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py", "--base", "no-such-ref"])
    assert r.value.code == 2 and "names no commit here" in capsys.readouterr().err
    with pytest.raises(SystemExit) as r:   # fix.txt is new in the head: t fails on the base, passes on the head
        cli.main(["checks", "--tests", "tests/t.py", "--base", "HEAD~1"])
    assert r.value.code == 0 and json.loads(_compare_record(run).read_text())["proven_new"] is True


def test_the_base_proof_runs_no_repo_hook_and_adds_no_linked_worktree(env, tmp_path, monkeypatch, capsys):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    for hook in ("pre-commit", "commit-msg"):
        path = Path(".git") / "hooks" / hook
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\nexit 1\n")
        path.chmod(0o755)
    before = subprocess.run(["git", "worktree", "list"], capture_output=True, text=True).stdout
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py", "--base", "HEAD~1"])
    assert r.value.code == 0 and json.loads(_compare_record(run).read_text())["proven_new"] is True
    assert subprocess.run(["git", "worktree", "list"], capture_output=True, text=True).stdout == before
    assert not list((run / "compare").glob("*/base"))


def test_ttp_checks_tests_base_proves_a_new_test_in_a_project_whose_only_checks_are_wrappers(env, tmp_path, monkeypatch,
                                                                                           capsys):
    """No check is one plain pytest run: the named tests run as `python3 -m pytest <ids>` in the checks env, or
    through checks.tests_cmd where the project's script checks give pytest an env (PYTHONPATH) of their own."""
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "lib/helper.py": "WANT = 'fix.txt'\n",
        "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n",
        "tests/h.py": "import os\n\nimport helper\n\n\ndef test_h():\n    assert os.path.exists(helper.WANT)\n"}, False)
    p.set_config("delivery.push_checks", ["sh -c 'python3 -m pytest -q tests/'", "sh -c 'PYTHONPATH=lib python3 -m pytest -q tests/h.py'"])
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py::test_t", "--base", "HEAD~1"])
    assert r.value.code == 0, capsys.readouterr().out
    assert json.loads(_compare_record(run).read_text())["files"]["tests/t.py::test_t"] == {"base": "fail",
                                                                                                    "head": "pass"}
    with pytest.raises(SystemExit) as r:   # helper imports only with the script's PYTHONPATH: say what to set
        cli.main(["checks", "--tests", "tests/h.py", "--base", "HEAD~1"])
    out = capsys.readouterr().out
    assert r.value.code == 1 and "NOT proven" in out and "checks.tests_cmd to that pytest command" in out, out
    p.set_config("checks.tests_cmd", "env PYTHONPATH=lib python3 -m pytest -q")
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/h.py", "--base", "HEAD~1"])
    out = capsys.readouterr().out
    assert r.value.code == 0 and "sets checks.tests_cmd" not in out, out


def test_the_named_run_takes_the_host_the_projects_checks_get(env, tmp_path, monkeypatch, capsys):
    """`--host` (and delivery.checks_host, the same routing) applies to the named tests' run as to the checks."""
    from ttp import push
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"tests/t.py": "def test_t():\n    pass\n"}, False)
    p.set_config("delivery.push_checks", ["sh -c 'python3 -m pytest -q tests/'"])
    seen, real = [], push.force_host
    monkeypatch.setattr(push, "force_host", lambda cs, alias, cfg: seen.extend((str(c), alias) for c in cs) or real(cs, alias, cfg))
    cli.main(["checks", "--tests", "tests/t.py", "--host", "local"])
    assert "1 check(s) passed" in capsys.readouterr().out
    assert ("python3 -m pytest tests/t.py", "local") in seen, seen


def test_with_a_named_run_each_check_is_routed_to_the_host_once(env, tmp_path, monkeypatch, capsys):
    """Beside a plain pytest check that holds some named tests, only the named run is routed again: the plain
    check, already routed with the project's checks, is not forced a second time."""
    from ttp import push
    files = {"tests/t.py": "def test_t():\n    pass\n", "tests/u.py": "def test_u():\n    pass\n"}
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, files, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    p.set_config("checks.tests_cmd", "python3 -m pytest -q")
    seen, real = [], push.force_host
    monkeypatch.setattr(push, "force_host", lambda cs, alias, cfg: seen.extend(str(c) for c in cs) or real(cs, alias, cfg))
    cli.main(["checks", "--tests", "tests/t.py", "tests/u.py", "--host", "local"])
    assert "2 check(s) passed" in capsys.readouterr().out
    assert sorted(seen) == sorted(set(seen)) and "python3 -m pytest -q tests/u.py" in seen, seen


def test_narrow_to_entries_runs_what_no_check_holds_through_checks_tests_cmd(tmp_path):
    from ttp import push, testpick
    repo, _ = _pick_repo(tmp_path)
    own = push.check_list(["python3 -m pytest -q tests/test_r.py"])   # holds only the first entry
    entries = ["tests/test_r.py", "tests/test_plugin_catalogue.py::test_cat"]
    why = testpick.narrow_to_entries(repo, "HEAD", own, entries)[1]
    assert why.startswith("no check of the project runs: tests/test_plugin_catalogue.py::test_cat") and \
        why.endswith(". Or set checks.tests_cmd to the pytest command the named tests run with."), why
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, entries,
                                           {"checks": {"tests_cmd": "env X=1 python3 -m pytest"}})
    assert not why and [str(c) for c in todo] == ["python3 -m pytest -q tests/test_r.py",
                                                  "env X=1 python3 -m pytest tests/test_plugin_catalogue.py::test_cat"]
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, entries,
                                           {"checks": {"tests_cmd": ["env", "X=1", "python3", "-m", "pytest"]}})
    assert str(todo[1]) == "env X=1 python3 -m pytest tests/test_plugin_catalogue.py::test_cat"


def test_the_default_named_run_is_marked_as_the_command_no_project_chose(tmp_path):
    """named_run marks the check it builds with ttp's own default command (checks.tests_cmd unset), so an
    import failure of it is charged to that command's env, never to a spill host; a command the project
    set is not that command."""
    from ttp import testpick
    for cfg in (None, {}, {"delivery": {"checks": {}}}):
        assert getattr(testpick.named_run(["tests/a.py"], cfg), "default_cmd", False) is True, cfg
    assert testpick.named_run(["tests/a.py"], {"checks": {"tests_cmd": "  "}}).default_cmd is True, "a blank one is unset"
    for cfg in ({"checks": {"tests_cmd": "env X=1 python3 -m pytest"}},
                {"checks": {"tests_cmd": ["env", "X=1", "python3", "-m", "pytest"]}}):
        assert getattr(testpick.named_run(["tests/a.py"], cfg), "default_cmd", True) is False, cfg


def test_the_named_run_is_priced_as_the_targeted_run_it_is(tmp_path):
    from ttp import checklane, testpick
    c = testpick.named_run(["tests/a.py", "tests/b.py::test_b"], None)
    assert c.scope == {"tests": 2, "of": 2}
    assert checklane.cost(None, "k", [c])["tests"] == 2


def test_the_named_run_goes_to_the_host_the_projects_pytest_check_is_pinned_to(tmp_path):
    from ttp import push, testpick
    repo, _ = _pick_repo(tmp_path)
    cfg = {"checks": {"tests_cmd": "python3 -m pytest"}}
    pinned = [{"run": "python3 -m pytest -q tests/test_r.py", "host": "box-1"}, "ruff check ."]
    todo, why = testpick.narrow_to_entries(repo, "HEAD", push.with_host(push.check_list(pinned), "box-2"), ["tests/test_r.py"], cfg)
    assert not why and todo[-1].named and push.remote_host(todo[-1]) == "box-1"
    two = push.check_list([{"run": "python3 -m pytest tests/test_r.py", "host": "box-1"},
                           {"run": "python3 -m pytest tests/test_plugin_catalogue.py", "host": "box-3"}])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", push.with_host(two, "box-2"), ["tests/test_r.py"], cfg)
    assert push.remote_host(push.with_host(todo[-1:], "box-2")[0]) == "box-2"   # no one pinned host: the project's checks host
    mixed = push.check_list([{"run": "python3 -m pytest tests/test_r.py", "host": "box-1"}, "python3 -m pytest tests/test_plugin_catalogue.py"])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", mixed, ["tests/test_r.py"], cfg)
    assert push.remote_host(todo[-1]) != "box-1"   # one pytest check is pinned, another is not: the named run stays with the unpinned one
    here = push.with_host(push.check_list([{"run": "python3 -m pytest -q tests/test_r.py", "host": "local"}]), "box-2")
    todo, why = testpick.narrow_to_entries(repo, "HEAD", here, ["tests/test_plugin_catalogue.py"], cfg)
    assert push.remote_host(push.with_host(todo[-1:], "box-2")[0]) == ""   # pinned here: not moved to the checks host
    todo, why = testpick.narrow_to_entries(repo, "HEAD", push.with_host(push.check_list(pinned[:1]), "box-2"),
                                           ["tests/test_r.py"], None)
    assert why   # no named run without checks.tests_cmd while the check is a plain pytest run


def test_a_checks_lock_the_checkout_ignores_is_read_live_not_from_the_commit(tmp_path, monkeypatch):
    """A lock in a harness folder the project's checkout ignores (the default lock too, where the harness sits in
    the checkout) is in no commit: the live file is used, in the checkout or else the project's root."""
    from ttp import runnerenv
    root, wt = tmp_path / "root", tmp_path / "wt"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    lock = root / "harness" / "runtime" / "ttp" / "checks-python.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("pytest==8.0\n")
    (root / "harness" / ".gitignore").write_text("*\n")   # as the harness ignores itself: a rule no clone has
    (root / "a.txt").write_text("a\n")
    subprocess.run([*git, "-C", str(root), "add", "-A"], check=True)
    subprocess.run([*git, "-C", str(root), "commit", "-qm", "c"], check=True)
    subprocess.run(["git", "clone", "-q", str(root), str(wt)], check=True)
    monkeypatch.setattr(runnerenv, "LOCK", lock)
    assert runnerenv.at_commit(None, root, "HEAD", tmp_path / "out") == lock
    cfg = {"checks": {"python_lock": "harness/runtime/ttp/checks-python.lock"}}
    assert runnerenv.at_commit(cfg, root, "HEAD", tmp_path / "out") == lock
    assert runnerenv.at_commit(cfg, wt, "HEAD", tmp_path / "out", root) == lock   # a clone without the harness
    with pytest.raises(runnerenv.Unavailable, match="is not in commit"):   # a lock the project tracks, uncommitted
        runnerenv.at_commit({"checks": {"python_lock": "pins.lock"}}, root, "HEAD", tmp_path / "out")
    lock.unlink()
    with pytest.raises(runnerenv.Unavailable, match="is ignored by git and missing at"):
        runnerenv.at_commit(cfg, wt, "HEAD", tmp_path / "out", root)


@pytest.mark.parametrize("rc,want", [(1, "ttp checks: --tests: hint"), (2, "ttp checks: --tests: hint"),
                                     (0, "ttp checks: no slot"), (75, "ttp checks: no slot"),
                                     ("killed", "ttp checks: no slot")])
def test_a_sides_why_is_its_tests_line_only_when_its_tests_ran_or_were_refused(tmp_path, rc, want):
    from ttp import testpick
    (tmp_path / "checks.out").write_text("ttp checks: start\nttp checks: --tests: hint\nE boom\nttp checks: no slot\n")
    assert testpick._side_why(rc, tmp_path) == want


def test_a_sides_why_does_not_depend_on_its_verdict_wording(tmp_path, monkeypatch):
    from ttp import testpick
    monkeypatch.setattr(testpick, "_side_verdict", lambda rc, sub, since: "no result")
    def sub_checks(*a):
        (tmp_path / "checks.out").write_text("ttp checks: --tests: hint\nttp checks: busy\n")
        return 1
    monkeypatch.setattr(testpick, "_sub_checks", sub_checks)
    verdict, rc = testpick._run_side("tests/t.py", "tree", tmp_path, {}, 5)
    assert verdict == "no result" and testpick._side_why(rc, tmp_path) == "ttp checks: --tests: hint"


@pytest.mark.parametrize("rec,rc,want", [
    ({"passed": True}, 0, "pass"), ({"passed": False}, 1, "fail"),
    (None, 1, "no verdict (exit 1)"),   # refused before any test ran: no record
    ({"passed": False, "ts": 1}, 1, "no verdict (exit 1)"),   # an earlier run's record
    ({"passed": False, "env_fault": "x"}, 1, "no verdict (exit 1)"), ({"passed": False, "killed": "x"}, 1,
                                                                      "no verdict (exit 1)"),
    ({"passed": False}, 0, "no verdict (exit 0)"), ({"passed": False}, 75, "no verdict (exit 75)")])
def test_a_base_side_is_pass_or_fail_only_when_its_own_record_says_its_tests_ran(tmp_path, rec, rc, want):
    from ttp import prguard, testpick
    if rec is not None:
        (tmp_path / prguard.NARROW_FILE).write_text(json.dumps({"ts": time.time() + 5, **rec}))
    assert testpick._side_verdict(rc, tmp_path, time.time()) == want


@pytest.mark.parametrize("flags", [[], ["--detach"]])
def test_ttp_checks_base_needs_tests_and_the_foreground(env, tmp_path, monkeypatch, capsys, flags):
    cli, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {"tests/t.py": "def test_t():\n    pass\n"}, True)
    with pytest.raises(SystemExit):
        cli.main(["checks", "--base", "HEAD~1", *(["--tests", "tests/t.py"] if flags else []), *flags])
    assert "--base goes with --tests, in the foreground" in capsys.readouterr().err


def test_a_detached_narrow_checks_run_is_no_pass_for_on_pass_cmd(env, tmp_path, capsys):
    from ttp import cli
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "checks.rc").write_text("0\n")
    (run_dir / "checks.pid").write_text(json.dumps({"pid": os.getpid(), "start": 0}))
    assert cli._checks_passed(run_dir) == 0   # the same run without --tests passes
    (run_dir / "checks.pid").write_text(json.dumps({"pid": os.getpid(), "start": 0, "tests": ["tests/t.py"]}))
    assert cli._checks_passed(run_dir) == 1 and "narrow --tests run" in capsys.readouterr().out


def test_a_detached_narrow_checks_run_keeps_its_tests_across_a_daemon_restart(env, monkeypatch):
    import argparse
    from ttp import checkdirs, cli, worktree
    from ttp import daemon as dmod
    p = make(env)
    run_dir = env["tmp"] / "nar"
    run_dir.mkdir()
    argvs, children = [], []
    real = subprocess.Popen

    def popen(argv, **kw):   # the launcher's child: recorded, then a stand-in that waits for its go
        if list(argv[1:4]) != ["-m", "ttp", "checks"]:
            return real(argv, **kw)
        argvs.append(list(argv))
        children.append(real([sys.executable, "-c", "import sys; sys.stdin.read()"], **kw))
        return children[-1]
    monkeypatch.setattr(cli.subprocess, "Popen", popen)
    cleanup = checkdirs.cleanup
    monkeypatch.setattr(checkdirs, "cleanup", lambda *x, **k: (children[0].wait(timeout=60), cleanup(*x, **k)))
    a = argparse.Namespace(fresh=False, full=False, light=False, no_device=False, release=False, purpose=None,
                           cmd=[], tests=["tests/t.py", "tests/u.py::test_u"])
    cli._checks_start(a, run_dir, "", "a" * 40, {**os.environ, "TTP_PROJECT": str(p.base)})
    assert children[0].wait(timeout=60) == 0
    info = cli._read_checks_pid(run_dir)
    assert info["tests"] == a.tests and argvs[0][argvs[0].index("--tests") + 1:][:2] == a.tests
    monkeypatch.setattr(worktree, "is_git", lambda _p: True)
    monkeypatch.setattr(worktree, "_git", lambda _p, *args: "a" * 40 if args[0] == "rev-parse" else "")
    d = dmod.Daemon(p.base)
    started = []
    monkeypatch.setattr(d, "_start_checks", lambda path, out, run_id, tid, extra, arrived=None: started.append(extra) or True)
    assert d._restart_checks(1, run_dir, {**info, "worktree": str(env["tmp"])}, "r1") == ""
    assert started[0][started[0].index("--tests") + 1:] == a.tests


_PICK_AUDITS = (
    "from pathlib import Path\n\n\n"
    "def test_top():\n    pass\n\n\n"
    "def test_every_doc_has_a_title():\n"
    "    for f in Path('plugins').rglob('*.md'):\n        f.read_text()\n\n\n"
    "def test_every_state_write_is_durable_or_exempt_with_a_reason():\n"
    "    import ast\n    exempt = {'bar.py': 'a scratch file'}\n"
    "    for f in Path('plugins').rglob('*.py'):\n        ast.parse(f.read_text())\n\n\n"
    "def test_every_foo_call_is_traced():\n"
    "    import subprocess\n    subprocess.run(['git', 'log'])\n    Path('plugins/x/runtime/ttp/foo.py').read_text()\n\n\n"
    "def test_every_greeting_is_polite():\n    assert 'hi'\n")
_AUDIT_DOC, _AUDIT_STATE, _AUDIT_FOO = (f"tests/test_r.py::test_every_{n}" for n in (
    "doc_has_a_title", "state_write_is_durable_or_exempt_with_a_reason", "foo_call_is_traced"))
_WRITER = "def save(path):\n    open(path, 'w').write('x')\n"


@pytest.mark.parametrize("changes, want", [
    # a new module that writes state (it is in no exemption): the audit reading every module runs
    ({"plugins/x/runtime/ttp/writer.py": _WRITER}, {_AUDIT_STATE}),
    # a markdown change: the audit scanning markdown; one that parses code runs only when its text names the file
    ({"plugins/x/docs/guide.md": "guide!\n"}, {_AUDIT_DOC}),
    ({"plugins/x/runtime/ttp/foo.py": "def foo_one():\n    return 2\n"}, {_AUDIT_STATE, _AUDIT_FOO}),
])
def test_a_change_adds_the_audit_tests_that_scan_the_files_it_changes(tmp_path, changes, want):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    base = _pick_change(repo, base, {"tests/test_r.py": _PICK_AUDITS})
    head = _pick_change(repo, base, changes)
    for got in (testpick.pick(repo, base, head, _PICK_FILES, soft=[])[0], testpick.also(repo, base, head, _PICK_FILES)[0]):
        assert {e for e in got if "test_every_" in e} == want, got


@pytest.mark.parametrize("changes", [
    {"plugins/x/.claude-plugin/plugin.json": "{\"a\": 1}\n"},                 # no audit scans json
    {"tests/r/foo_cases.py": "from ttp import foo\n\n\ndef test_foo():\n    assert foo.foo_one() == 1\n"},
    {".changeset/a.md": "note\n"},
])
def test_a_change_touching_nothing_an_audit_scans_keeps_the_pick_small(tmp_path, changes):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    base = _pick_change(repo, base, {"tests/test_r.py": _PICK_AUDITS})
    head = _pick_change(repo, base, changes)
    got = testpick.pick(repo, base, head, _PICK_FILES, soft=[])[0] + testpick.also(repo, base, head, _PICK_FILES)[0]
    assert not {e for e in got if "test_every_" in e}, got


def test_an_audit_test_in_a_case_file_is_picked_and_added_by_a_change_it_scans(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    audit = "tests/r/audit_cases.py::test_every_module_is_listed"
    base = _pick_change(repo, base, {"tests/r/audit_cases.py": (
        "from pathlib import Path\n\n\ndef test_every_module_is_listed():\n"
        "    for f in Path('plugins').rglob('*.py'):\n        f.read_text()\n")})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n"})
    assert audit in testpick.pick(repo, base, head, _PICK_FILES, soft=[])[0]
    got, _ = testpick.also(repo, base, head, _PICK_FILES)
    assert audit in got and len(got) == len(set(got))


def test_an_audit_in_a_case_file_picked_whole_is_listed_once(tmp_path):
    from ttp import testpick
    repo, base = _pick_repo(tmp_path)
    case = "tests/r/audit_cases.py"
    base = _pick_change(repo, base, {case: (
        "from pathlib import Path\nfrom ttp import nobody\n\n\ndef test_imports():\n    assert nobody\n\n\n"
        "def test_every_module_is_listed():\n    for f in Path('plugins').rglob('*.py'):\n        f.read_text()\n")})
    head = _pick_change(repo, base, {"plugins/x/runtime/ttp/nobody.py": "def lonely():\n    return 1\n"})
    assert case in testpick.pick(repo, base, head, _PICK_FILES, (), [], audit=False)[0]
    got, note = testpick.also(repo, base, head, _PICK_FILES, cap=2)   # the file's 2 tests count its audit once
    assert got == [case] and note.startswith("2 tests added"), (got, note)
    got, _ = testpick.also(repo, base, head, _PICK_FILES, cap=1)   # the file is cut: its audit still runs
    assert got == [f"{case}::test_every_module_is_listed"], got


def test_narrow_to_entries_narrows_a_check_with_its_own_env_or_host_local_and_names_what_it_leaves_whole(tmp_path):
    from ttp import push, testpick
    repo, _ = _pick_repo(tmp_path)
    own = push.check_list([
        {"run": "python3 -m pytest -q tests/test_r.py", "env": {"MY_FLAG": "1"}},
        {"run": "python3 -m pytest -q tests/test_plugin_catalogue.py", "host": "local"}])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py", "tests/test_plugin_catalogue.py"])
    assert not why and [str(c) for c in todo] == [str(c) for c in own]
    assert dict(todo[0].env)["MY_FLAG"] == "1" and testpick.FILES_ENV in dict(todo[0].env)   # its own env stays
    own = push.check_list([
        {"run": "python3 -m pytest -q -k 'not slow' tests/test_r.py"},
        {"run": "python3 -m pytest -q tests/test_r.py", "env": {"PYTEST_ADDOPTS": "-x"}},
        {"run": "python3 -m pytest -q tests/test_r.py", "host": "box-1"}])
    why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_top"])[1]
    assert "selects with -k" in why and "sets PYTEST_ADDOPTS itself" in why and "runs on box-1" in why, why
    assert 'set "host": "local"' in why and "By hand: run the check's own command with the test id" in why
    assert "base and once at the head" in why
    own = push.check_list([{"run": "bash scripts/host_tests.sh", "pytest": True}])   # a script that runs pytest once
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_top"])
    assert not why and [str(c) for c in todo] == ["python3 -m pytest tests/test_r.py::test_top"], why


def test_narrow_to_entries_takes_a_test_file_and_test_name_for_a_test_in_its_case_file(tmp_path):
    from ttp import push, testpick
    repo, _ = _pick_repo(tmp_path)
    own = push.check_list([_PICK_CMD])
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_foo", "tests/test_r.py::test_top"])
    assert not why and dict(todo[0].env)[testpick.FILES_ENV] == "tests/r/foo_cases.py::test_foo\ntests/test_r.py::test_top"
    why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_fooo"])[1]   # a misspelt name
    assert "no test test_fooo in tests/test_r.py" in why, why
    (repo / "tests/r/dup_cases.py").write_text("def test_foo():\n    pass\n")   # two case files define it
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_foo"])
    assert not todo and "<case file>::<test>" in why and "lists no test file" not in why, why
    (repo / "tests/r/dup_cases.py").unlink()
    (repo / "tests/test_s.py").write_text("def test_s():\n    pass\n")   # a file the check does not run
    _pick_git(repo, "add", "-A")
    _pick_git(repo, "commit", "-qm", "s")
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_s.py::test_foo"])   # another file's test name
    assert not todo and why, (todo, why)   # refused, never run as tests/r/foo_cases.py::test_foo
    todo, why = testpick.narrow_to_entries(repo, "HEAD", own, ["tests/test_r.py::test_top", "tests/test_r.py::test_nothing"])
    assert not todo and "no check of the project runs: tests/test_r.py::test_nothing" in why and "<case file>" in why


def _fake_side(tmp_path, monkeypatch, runs):
    """testpick._sub_checks answering from `runs` (rc, what it leaves in the folder): its calls are recorded."""
    from ttp import prguard, testpick
    calls = []

    def fake(entry, tree, sub, env):
        rc, rec, pid, ended = runs[len(calls)]
        calls.append(entry)
        if rec is not None:
            (sub / prguard.NARROW_FILE).write_text(json.dumps({"ts": time.time() + 5, **rec}))
        if pid:
            (sub / "checks.pid").write_text(json.dumps({"pid": 1}))
        if ended is not None:
            (sub / "checks.rc").write_text(f"{ended}\n")
        return rc
    monkeypatch.setattr(testpick, "_sub_checks", fake)
    monkeypatch.setattr(testpick, "SIDE_POLL_S", 0.01)
    return calls


def test_a_side_that_hands_over_to_a_detached_run_is_waited_for_and_read_from_its_own_record(tmp_path, monkeypatch):
    from ttp import testpick
    calls = _fake_side(tmp_path, monkeypatch, [(75, {"passed": False}, True, 1)])
    assert testpick._run_side("tests/t.py", "tree", tmp_path, {}, 5) == ("fail", 1) and calls == ["tests/t.py"]


def test_a_side_queued_for_the_daemon_is_waited_for_as_one_started(tmp_path, monkeypatch):
    from ttp import detach, testpick
    calls = _fake_side(tmp_path, monkeypatch, [(75, {"passed": True}, False, None)])   # no checks.pid: only queued

    def pending(rc):   # queued now; the daemon has run it by the next look
        done = rc.exists()
        rc.write_text("0\n")
        return not done
    monkeypatch.setattr(detach, "pending", pending)
    assert testpick._run_side("tests/t.py", "tree", tmp_path, {}, 5) == ("pass", 0) and len(calls) == 1


def test_a_side_still_running_after_the_wait_is_running_not_a_no_verdict(tmp_path, monkeypatch):
    from ttp import cli, testpick
    _fake_side(tmp_path, monkeypatch, [(75, None, True, None)])
    monkeypatch.setattr(cli, "_checks_report", lambda run_dir: 1)
    assert testpick._run_side("tests/t.py", "tree", tmp_path, {}, 0) == ("running", None)


def test_a_side_busy_with_no_detached_run_is_no_verdict_and_is_not_retried_at_once(tmp_path, monkeypatch):
    from ttp import testpick
    calls = _fake_side(tmp_path, monkeypatch, [(75, None, False, None)])
    assert testpick._run_side("tests/t.py", "tree", tmp_path, {}, 5) == ("no verdict (exit 75)", 75) and len(calls) == 1


def test_a_base_proof_started_while_an_earlier_side_still_runs_gets_a_folder_of_its_own(tmp_path, monkeypatch):
    from ttp import testpick
    repo, _ = _pick_repo(tmp_path)
    run = tmp_path / "run"
    side = run / "compare" / "earlier" / "0-base"
    side.mkdir(parents=True)
    (side / "checks.pid").write_text(json.dumps({"pid": 1}))
    (side.parent / "base").mkdir()
    (side.parent / "base" / "kept").write_text("tree\n")
    monkeypatch.setattr(testpick, "_sub_checks", lambda *a: 1)
    monkeypatch.setattr(testpick, "_side_ended", lambda sub: sub != side)   # the earlier side still runs
    assert testpick.base_vs_head(str(repo), "HEAD", "HEAD", ["tests/test_r.py::test_foo"], run) == 1
    assert (side.parent / "base" / "kept").exists() and (side / "checks.pid").exists()
    assert len(list((run / "compare").glob("*/checks-compare.json"))) == 1


def test_the_base_proof_does_not_decide_while_a_side_runs_and_keeps_the_base_tree_for_it(env, tmp_path, monkeypatch, capsys):
    from ttp import cli, testpick
    cli_, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    _fake_side(tmp_path, monkeypatch, [(75, None, True, None)])
    monkeypatch.setattr(cli, "_checks_report", lambda run_dir: 1)
    monkeypatch.setattr(testpick, "side_wait_s", lambda p: 0)
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py", "--base", "HEAD~1"])
    out = capsys.readouterr().out
    assert r.value.code == 75 and "base run is still going" in out and "NOT proven" not in out, out
    assert "ttp checks --result" in out and list((run / "compare").glob("*/base"))
    assert json.loads(_compare_record(run).read_text())["proven_new"] is None


def test_the_base_proof_copies_a_test_files_case_files_to_the_base_tree(tmp_path, monkeypatch):
    from ttp import testpick
    repo, _ = _pick_repo(tmp_path)
    seen = []
    monkeypatch.setattr(testpick, "_sub_checks", lambda e, tree, sub, env: seen.append(
        sorted(str(f.relative_to(tree)) for f in Path(tree).glob("tests/r/*_cases.py"))) or 1)
    (repo / "tests/r/new_cases.py").write_text("def test_new():\n    pass\n")   # on disk only: the head lacks it
    testpick.base_vs_head(str(repo), "HEAD", "HEAD", ["tests/test_r.py::test_foo"], tmp_path / "run")
    assert "tests/r/foo_cases.py" in seen[0] and "tests/r/new_cases.py" not in seen[0], seen


def test_two_base_proofs_in_one_run_folder_keep_their_own_trees_and_records(tmp_path, monkeypatch):
    from ttp import testpick
    repo, _ = _pick_repo(tmp_path)
    run = tmp_path / "run"
    entry = ["tests/test_r.py::test_foo"]
    trees, inner, started = [], [], []

    def side(e, tree, sub, env):
        if not started:   # the first proof is mid-run when the second starts and ends
            started.append(1)
            inner.append(testpick.base_vs_head(str(repo), "HEAD", "HEAD", entry, run))
        trees.append((Path(tree).is_dir(), sub.parent))
        return 1
    monkeypatch.setattr(testpick, "_sub_checks", side)
    assert testpick.base_vs_head(str(repo), "HEAD", "HEAD", entry, run) == 1 and inner == [1]
    assert all(ok for ok, _ in trees) and len({d for _, d in trees}) == 2, trees
    assert len(list((run / "compare").glob("*/checks-compare.json"))) == 2


def test_a_side_that_ends_after_the_wait_has_its_base_tree_removed_by_ttp_checks_result(env, tmp_path, monkeypatch):
    from ttp import cli, testpick
    cli_, p, run, mark = _fast_cli(env, tmp_path, monkeypatch, {
        "fix.txt": "x\n", "tests/t.py": "import os\n\n\ndef test_t():\n    assert os.path.exists('fix.txt')\n"}, False)
    p.set_config("delivery.push_checks", ["python3 -m pytest -q tests/t.py"])
    _fake_side(tmp_path, monkeypatch, [(75, None, True, None)])
    monkeypatch.setattr(cli, "_checks_report", lambda run_dir: 1)
    monkeypatch.setattr(testpick, "side_wait_s", lambda p: 0)
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--tests", "tests/t.py", "--base", "HEAD~1"])
    assert r.value.code == 75
    (tree,) = (run / "compare").glob("*/base")
    side = tree.parent / "0-base"
    with pytest.raises(SystemExit):
        cli.main(["checks", "--result", str(side)])   # the side still runs
    assert tree.is_dir()
    monkeypatch.setattr(cli, "_checks_report", lambda run_dir: 0)   # it has ended now
    with pytest.raises(SystemExit):
        cli.main(["checks", "--result", str(side)])
    assert not tree.exists() and (tree.parent / "checks-compare.json").is_file() and side.is_dir()


def test_the_next_base_proof_removes_the_trees_of_finished_invocations_and_keeps_the_rest(tmp_path, monkeypatch):
    from ttp import testpick
    repo, _ = _pick_repo(tmp_path)
    run = tmp_path / "run"
    ended = {"done": True}
    monkeypatch.setattr(testpick, "_side_ended", lambda sub: ended.get(sub.parent.name, True))

    def folder(name, record=False, owner=None, side="0-base"):
        d = run / "compare" / name
        (d / "base").mkdir(parents=True)
        (d / side).mkdir()
        if record:
            (d / "checks-compare.json").write_text("{}")
        if owner:
            (d / testpick.OWNER_FILE).write_text(str(owner))
        return d
    over, killed, mid_run, side_runs = (folder("over", record=True), folder("killed", owner=2 ** 22 + 7),
                                        folder("mid", owner=os.getpid()), folder("running", record=True))
    ended["running"] = False
    monkeypatch.setattr(testpick, "_sub_checks", lambda *a: 1)
    testpick.base_vs_head(str(repo), "HEAD", "HEAD", ["tests/test_r.py::test_foo"], run)
    assert [d.name for d in (over, killed, mid_run, side_runs) if (d / "base").exists()] == ["mid", "running"]
    assert (over / "0-base").is_dir() and (over / "checks-compare.json").is_file()


def test_the_sweep_skips_a_stray_file_and_a_vanished_folder_and_keeps_the_result_exit_code(env, tmp_path, monkeypatch):
    import shutil
    from ttp import cli, testpick
    compare = tmp_path / "run" / "compare"
    for name in ("a-gone", "b-over"):
        (compare / name / "base").mkdir(parents=True)
        (compare / name / "0-base").mkdir()
        (compare / name / testpick.COMPARE_FILE).write_text("{}")
    (compare / "0-stray.txt").write_text("x")

    def ended(sub):
        if sub.parent.name == "a-gone":
            shutil.rmtree(sub.parent)   # another invocation removes the folder mid-sweep
            raise FileNotFoundError(str(sub))
        return True
    monkeypatch.setattr(testpick, "_side_ended", ended)
    monkeypatch.setattr(cli, "_checks_report", lambda run_dir: 3)
    with pytest.raises(SystemExit) as r:
        cli.main(["checks", "--result", str(compare / "b-over" / "0-base")])
    assert r.value.code == 3
    assert not (compare / "b-over" / "base").exists() and (compare / "0-stray.txt").is_file()


def test_a_failed_base_clone_leaves_no_compare_folder(tmp_path, monkeypatch):
    from ttp import cleantree, testpick
    repo, _ = _pick_repo(tmp_path)
    run = tmp_path / "run"

    def fail(*a, **k):
        raise cleantree.Error("clone failed")
    monkeypatch.setattr(cleantree, "clone", fail)
    with pytest.raises(ValueError, match="clone failed"):
        testpick.base_vs_head(str(repo), "HEAD", "HEAD", ["tests/test_r.py::test_foo"], run)
    assert not list((run / "compare").iterdir())
