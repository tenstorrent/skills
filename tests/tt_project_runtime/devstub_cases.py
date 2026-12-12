# Device-tool stub tests (devstub) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file, and pytest
# collects these tests under its name. Add new devstub tests here, not there.
from __future__ import annotations


def _real_tools(tmp_path):
    """A folder of 'real' device tools that record a call in a log: reaching one is the failure."""
    real, log = tmp_path / "realdev", tmp_path / "reached.log"
    real.mkdir()
    for name in ("tt-device-mcp", "tt-smi", "ipmitool"):
        (real / name).write_text(f"#!/bin/sh\necho {name} >> {shlex.quote(str(log))}\nexit 0\n")
        (real / name).chmod(0o755)
    return real, log


def _run_tools(env, extra=None):
    out = {}
    for name in ("tt-device-mcp", "tt-smi", "ipmitool"):
        r = subprocess.run(["sh", "-c", f"{name} --version"], env={**env, **(extra or {})}, capture_output=True, text=True)
        out[name] = (r.returncode, r.stderr)
    return out


def test_a_check_env_puts_the_device_stubs_first_and_no_real_tool_is_reached(tmp_path, monkeypatch):
    from ttp import devstub, push
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    real, log = _real_tools(tmp_path)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    monkeypatch.setenv("PATH", f"{real}{os.pathsep}/usr/bin{os.pathsep}/bin")
    env = push.check_env("task", "", str(tmp_path), lock=lock)
    first = env["PATH"].split(os.pathsep)[0]
    assert first == env[devstub.BIN_ENV] and (Path(first) / devstub.MARK).exists()
    for name, (rc, err) in _run_tools(env).items():
        assert rc == devstub.EXIT and "refused by a harness stub" in err and name in err
    assert not log.exists(), "a real device tool ran"
    # an explicit exemption (a check's own env setting) reaches the real tool, which is the only way to it
    rc = {n: r[0] for n, r in _run_tools(env, {devstub.ENV: "real"}).items()}
    assert rc == {"tt-device-mcp": 0, "tt-smi": 0, "ipmitool": 0} and log.read_text().split() == [
        "tt-device-mcp", "tt-smi", "ipmitool"]


def test_a_nested_check_env_keeps_one_stub_folder_in_front(tmp_path):
    from ttp import devstub
    inner = devstub.front(devstub.front({"PATH": "/usr/bin"}, tmp_path / "a"), tmp_path / "b")
    assert inner["PATH"].split(os.pathsep) == [str(tmp_path / "b"), "/usr/bin"]


def test_a_cell_env_puts_the_device_stubs_before_its_venv(tmp_path):
    from ttp import cellenv, devstub
    real, log = _real_tools(tmp_path)
    e = cellenv.env(tmp_path / "venv", {"PATH": f"{real}{os.pathsep}/usr/bin"})
    assert e["PATH"].split(os.pathsep)[:2] == [e[devstub.BIN_ENV], str(tmp_path / "venv" / "bin")]
    assert all(rc == devstub.EXIT for rc, _ in _run_tools(e).values()) and not log.exists()
    assert all(rc == 0 for rc, _ in _run_tools(e, {devstub.ENV: "real"}).values()) and log.exists()


def test_a_spill_hosts_lines_put_the_device_stubs_first(tmp_path):
    from ttp import devstub, remotecheck
    real, log = _real_tools(tmp_path)
    script = devstub.remote_stub_lines("work/stubs") + "tt-device-mcp --x; echo rc=$?; command -v ipmitool\n"
    r = subprocess.run(["sh", "-c", script], cwd=str(tmp_path), capture_output=True, text=True,
                       env={"PATH": f"{real}{os.pathsep}/usr/bin{os.pathsep}/bin"})
    assert f"rc={devstub.EXIT}" in r.stdout and str(tmp_path / "work/stubs/devstub/ipmitool") in r.stdout, r.stdout + r.stderr
    assert not log.exists()
    # behind a wrapper that puts its own PATH first, the stubs go in front again
    again = subprocess.run(["sh", "-c", remotecheck.REFRONT + "tt-smi -s; echo rc=$?"], capture_output=True, text=True,
                           env={"PATH": f"{real}{os.pathsep}/usr/bin{os.pathsep}/bin",
                                devstub.BIN_ENV: str(tmp_path / "work/stubs/devstub")})
    assert f"rc={devstub.EXIT}" in again.stdout and not log.exists()


def test_a_namespaced_cell_gets_the_device_stubs_unless_it_says_it_needs_the_device(env, tmp_path):
    from ttp import benchrun, cellenv, devstub
    _any_namespace()
    p = make(env)
    got = {}
    for label, opts in (("stub", {"dry_run": True}), ("device", {"dry_run": True, "device_tools": "real"})):
        tmp = tmp_path / label
        ws = tmp / "work"
        ws.mkdir(parents=True)
        for args in (["init", "-q", "-b", "main"], ["-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q",
                                                    "--allow-empty", "-m", "s"]):
            subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
        cellenv.make(tmp / "venv", seed=())
        cell, problems = benchrun.isolate(tmp, ws, {"provider": "chat", "model": "m", "effort": "max"}, opts,
                                          [pathlib.Path(p.root).resolve(), pathlib.Path(p.state).resolve()], [str(p.root)])
        assert problems == [], problems
        r = subprocess.run(cell.wrap(["sh", "-c", "tt-device-mcp; echo rc=$?"]), cwd=str(ws), capture_output=True,
                           text=True, timeout=60, env={**os.environ, **cell.sets()})
        got[label] = r.stdout
    assert f"rc={devstub.EXIT}" in got["stub"] and f"rc={devstub.EXIT}" not in got["device"], got


def test_ttp_checks_with_the_project_venv_on_still_runs_with_the_device_stubs_first(env, tmp_path, monkeypatch):
    from ttp import cli, devstub
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    real, log = _real_tools(tmp_path)
    venv = p.root / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    for name in ("python", "python3"):
        (venv / "bin" / name).symlink_to(sys.executable)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", f"{real}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "seen"
    cli.main(["checks", "--", "sh", "-c", f"tt-smi -s 2> {out}; echo rc=$? >> {out}"])
    seen = out.read_text()
    assert "refused by a harness stub" in seen and f"rc={devstub.EXIT}" in seen and not log.exists(), seen


def test_a_namespaced_cell_with_other_stand_ins_keeps_the_default_gh_one(tmp_path):
    from ttp import cellns
    _any_namespace()
    ws = tmp_path / "cell" / "work"
    ws.mkdir(parents=True)
    stub = tmp_path / "stubs" / "tt-smi"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 97\n")
    cell = cellns.build(ws.parent, ws, [], python=sys.executable, standins={"tt-smi": stub})
    assert (ws.parent / "bin" / "gh").read_text() == cellns.GH_STANDIN and cell.gh == ""
    own = tmp_path / "stubs" / "gh"
    own.write_text("#!/bin/sh\nexit 0\n")
    cellns.build(tmp_path / "cell2", ws, [], python=sys.executable, standins={"gh": own})
    assert not (tmp_path / "cell2" / "bin" / "gh").exists(), "a stand-in gh of its own replaces the default"


def test_a_bench_runs_own_device_tools_setting_reaches_its_cell_env(monkeypatch, tmp_path):
    from ttp import benchrun, cellenv, devstub
    monkeypatch.setenv(devstub.ENV, "real")
    monkeypatch.setenv("TTP_RUN_ID", "9")
    base = benchrun._clean_env()
    assert base[devstub.ENV] == "real" and "TTP_RUN_ID" not in base
    assert cellenv.env(tmp_path / "venv", base)[devstub.ENV] == "real"


def test_a_bench_runs_device_tools_option_reaches_the_grade_and_agent_env(monkeypatch, tmp_path):
    from ttp import benchrun, cellenv, devstub
    monkeypatch.delenv(devstub.ENV, raising=False)
    assert devstub.ENV not in benchrun._clean_env({"device_tools": "stub"})
    base = benchrun._clean_env({"device_tools": "real"})
    assert cellenv.env(tmp_path / "venv", base)[devstub.ENV] == "real"


def test_the_runners_of_an_old_commits_tests_run_with_the_device_stubs_first(monkeypatch, tmp_path):
    from ttp import bench, benchcells, benchf2p, devstub
    real, log = _real_tools(tmp_path)
    monkeypatch.setenv("PATH", f"{real}{os.pathsep}{os.environ['PATH']}")
    seen = []

    def fake_run(*a, **kw):
        seen.append(kw.get("env"))
        raise subprocess.TimeoutExpired("x", 1)
    monkeypatch.setattr(subprocess, "run", fake_run)
    benchcells._run(["true"], tmp_path, 1)
    benchf2p._run("pytest", tmp_path, 1)
    monkeypatch.setattr(bench.addedtests, "env", lambda tests, out, base, rounds: seen.append(base) or (_ for _ in ()).throw(KeyError))
    with pytest.raises(KeyError):
        bench._passes(tmp_path / "w", [("t.py", "n")], 1, "pytest", 1)
    assert len(seen) == 3
    for e in seen:
        assert e["PATH"].split(os.pathsep)[0] == e[devstub.BIN_ENV], e["PATH"]
    assert not log.exists()


def test_the_stub_folder_falls_back_to_a_private_one_rather_than_no_stubs(tmp_path):
    from ttp import devstub
    blocker = tmp_path / "file"
    blocker.write_text("x")
    e = devstub.front({"PATH": "/usr/bin"}, blocker / "stubs")
    first = e["PATH"].split(os.pathsep)[0]
    assert first == e[devstub.BIN_ENV] and (Path(first) / "tt-smi").exists() and first != str(blocker / "stubs")
