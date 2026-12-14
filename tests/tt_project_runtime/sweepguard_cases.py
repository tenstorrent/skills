# Worker sweep guard and `ttp du` tests (sweepguard.py, ducache.py, through hook.py's PreToolUse and the GLM
# shell) of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases
# there): helpers, fixtures and imports come from that file, and pytest collects these tests under its name.
# Add new sweep guard and `ttp du` tests here. Temp folders only: nothing here walks a real tree.
from __future__ import annotations


def _sw(cmd, cwd):
    from ttp import hook, sweepguard
    return sweepguard.refusal(hook._all_segments(cmd), str(cwd))


def test_sweep_guard_refuses_searches_rooted_at_the_drive_or_home_folder_through_wrappers(tmp_path):
    for cmd in ("bfs / -name x", "find / -name x -type f", "find ~", "find $HOME -name x", f"find {os.path.dirname(os.path.expanduser('~'))}", "find ${HOME}/",
                "grep -rn foo $HOME", "grep -R x ~/", "grep -e foo -r /", "egrep --recursive foo /", "rg foo ~", "rg -e foo /",
                "fd foo /", "fdfind -H x ~", "ag foo /", "ack foo ~", "updatedb", "sudo find /", "sh -c 'find / -name x'",
                "echo hi | grep -R x ~/", "nice -n 19 bfs / -name ttexalens", "find /* -name ttexalens", "bfs /* -name x",
                "grep -r foo ~/*", "find ~/* -name y", "cd / && bfs . -name x", "cd ~ && find . -name x", "cd && grep -r x",
                "cd $HOME && rg foo", "pushd / && find . -name x", "cd ~/ && find . -name x", "cd ${HOME}/ && grep -r foo .",
                "find /[a-z]* -name x", "find ~/[!.]* -name x", "find -- / -name x"):
        why = _sw(cmd, tmp_path)
        assert why and "ttp" in why, cmd
    assert "`ttp paths`" in _sw("find / -name x", tmp_path) and "`ttp du <path>`" in _sw("find / -name x", tmp_path)
    assert _sw("grep -r foo", os.path.expanduser("~")) , "no root named: the working folder is the home folder"
    assert _sw("rg foo", os.path.expanduser("~")) and _sw("rg foo", "/"), "rg with no root walks the working folder"
    assert _sw("du -sh /srv/x", "/"), "a working folder that is a root allows no du"
    assert _sw("grep -r foo .", os.path.expanduser("~")), "a dot is the home folder there"


def test_sweep_guard_allows_searches_inside_the_tree_and_shallow_or_shell_built_roots(tmp_path):
    (tmp_path / "sub").mkdir()
    for cmd in ("find . -name x", "find sub -name x", f"find {tmp_path}/sub -name x", "find / -maxdepth 1", "find / -maxdepth 2 -name x",
                "grep -r foo .", "grep -r foo sub", "grep foo /etc/hosts", "grep -rn foo /etc", "rg foo", "echo x | rg foo",
                "rg foo sub", "fd foo sub", "fd foo", "find $X -name y", "find $(pwd) -name y", "grep -r foo ~/*.log", "cd sub && find . -name x", "cd $X && find . -name y",
                "grep foo ~/notes.txt", "ls ~", "cat /etc/hosts"):
        assert _sw(cmd, tmp_path) is None, cmd


def test_sweep_guard_refuses_du_outside_the_tasks_folders_and_allows_inside(tmp_path, monkeypatch):
    from ttp import project
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    monkeypatch.delenv("TTP_PROJECT", raising=False)
    for cmd in ("du -sxBG /srv/someone/data", "du -sh /", f"du {os.path.expanduser('~')}", "du -sh ~", "du -sh /srv/data /tmp/x", "du -sh ~/*", "du -sxBG /srv/other/dat?", "cd / && du -sh .",
                "sudo du -sh /var/lib"):
        why = _sw(cmd, tmp_path)
        assert why and "`ttp du <path>`" in why, cmd
    for cmd in ("du", "du -sh .", "du -sh sub", "du -sh /tmp/x", f"du -sh {tmp_path}/a", f"du -sh {run}", f"du -sh {tempfile.gettempdir()}/q",
                "du -sh $X", f"du -sh {project.HOME_DIR}/state"):
        assert _sw(cmd, tmp_path) is None, cmd


def test_sweep_guard_refuses_a_search_over_the_whole_runs_folder_and_allows_one_run(tmp_path, monkeypatch):
    from ttp import project
    base = tmp_path / "proj"
    runs = project.Project(base).runs
    (runs / "7").mkdir(parents=True)
    monkeypatch.setenv("TTP_PROJECT", str(base))
    why = _sw(f"find results {runs} work -name busbar.peak", tmp_path)
    assert why and "run folder" in why and "ttp runs" in why
    assert _sw(f"grep -r x {runs}", tmp_path)
    assert _sw(f"find {runs}/7 -name busbar.peak", tmp_path) is None
    assert _sw(f"grep -r x {runs}/7", tmp_path) is None
    assert _sw("find results work -name busbar.peak", tmp_path) is None


def test_sweep_guard_is_a_hook_rule_and_a_glm_shell_rule(rule_home, monkeypatch):
    why = _rg_deny("bfs / -name ttexalens", rule_home.work)
    assert why and "whole drive" in why and "ttp paths" in why
    monkeypatch.setenv("HOME", "/srv/homes/u1")   # a home folder outside the temp folders a du is allowed in
    for home in ("/srv/homes/u1", "~", "$HOME"):
        assert _rg_deny(f"du -sxBG {home}/data", rule_home.work), home
    assert _rg_deny("find . -name x && grep -r foo .", rule_home.work) is None
    from ttp import glmenv
    assert glmenv.refusal("bfs / -name ttexalens", str(rule_home.work), str(rule_home.run))
    assert glmenv.refusal("find . -name x", str(rule_home.work), str(rule_home.run)) is None


def test_ttp_du_starts_a_background_walk_once_then_answers_from_the_cache_without_walking(tmp_path, monkeypatch):
    from ttp import ducache, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "f").write_bytes(b"x" * 4096)
    started = []
    with monkeypatch.context() as m:   # only the refresh's Popen: measure runs du through boundedchild
        m.setattr(ducache.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)))
        assert "not measured yet" in ducache.answer(tree) and "not measured yet" in ducache.answer(tree)
    assert len(started) == 1, "one background walk at a time"
    assert "PYTHONPATH" in started[0][1]["env"] and started[0][0][-3:] == ["du", "--refresh", str(tree)]
    assert ducache.measure(tree)["bytes"] > 0   # what the background walk does
    walks = []
    monkeypatch.setattr(ducache, "measure", lambda p: walks.append(p))
    first, second = ducache.answer(tree), ducache.answer(tree)
    assert not walks and len(started) == 1, "answered from the cache: no walk, no new refresh"
    assert first.endswith(f"{tree}; cached, 0 min old") and second == first and first.split("\t")[0].endswith("GiB")


def test_ttp_du_saves_nothing_for_a_walk_cut_short(tmp_path, monkeypatch):
    from ttp import boundedchild, ducache, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(boundedchild, "run", lambda *a, **kw: SimpleNamespace(out="", rc=-15))
    assert ducache.measure(tmp_path) == {} and not list((tmp_path / "home").rglob("*.json"))


def test_ttp_du_refreshes_a_stale_answer_once_in_the_background_and_refuses_roots(tmp_path, monkeypatch):
    from ttp import ducache, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    tree = tmp_path / "tree"
    tree.mkdir()
    ducache.measure(tree)
    started = []
    monkeypatch.setattr(ducache.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    monkeypatch.setattr(ducache, "measure", lambda p: pytest.fail("a stale answer is not walked in the foreground"))
    later = time.time() + ducache.FRESH_S + 60
    line = ducache.answer(tree, now=later)
    assert "refreshing in the background" in line and "min old" in line
    ducache.answer(tree, now=later)
    assert len(started) == 1 and started[0][-3:] == ["du", "--refresh", str(tree)], "one refresh at a time"
    assert ducache.answer("/") is None and ducache.answer(os.path.expanduser("~")) is None


def test_ttp_du_command_prints_sizes_and_exits_2_for_a_root(tmp_path, monkeypatch, capsys):
    from ttp import cli, ducache, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    tree = tmp_path / "tree"
    tree.mkdir()
    cli.cmd_du(SimpleNamespace(paths=[str(tree)], refresh=True))   # what the background walk runs
    cli.cmd_du(SimpleNamespace(paths=[str(tree)], refresh=False))
    assert f"{tree}; cached" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.cmd_du(SimpleNamespace(paths=["/"], refresh=False))
    assert e.value.code == 2 and "ttp paths" in capsys.readouterr().out
