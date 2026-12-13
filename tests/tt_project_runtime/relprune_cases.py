# Pruning old installed releases under ~/.tt-project/lib (release.prunable_releases, `ttp prune --releases`) tests of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there):
# helpers, fixtures and imports come from that file.
from __future__ import annotations


def _lib(tmp_path, monkeypatch, versions, current):
    """A fake HOME_DIR whose lib/ holds a complete release per version, lib/current -> `current`; the unit,
    agent, crontab and project readers are stubbed (nothing real is read). Returns (lib, stubs)."""
    from ttp import project, release, uninstall
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    monkeypatch.setattr(release, "HOME_DIR", tmp_path)
    lib = tmp_path / "lib"
    for v in versions:
        d = lib / v
        (d / "runtime" / "ttp").mkdir(parents=True)
        (d / "runtime" / "ttp" / "__init__.py").write_text(f'__version__ = "{v}"\n')
        (d / "template").mkdir()
        (d / "bin").mkdir()
        (d / "bin" / "ttp").write_text("x" * 10)
    release.point_current(lib / current)
    for d in lib.iterdir():
        os.utime(d, (1e9, 1e9))                          # installed long ago: outside the keep_releases_hours window
    stubs = {"units": [], "crontab": "", "projects": {}, "live": {}}
    monkeypatch.setattr(release, "_live_pids", lambda: stubs["live"])
    monkeypatch.setattr(uninstall, "_units", lambda: stubs["units"])
    monkeypatch.setattr(uninstall, "_agents", lambda: [])
    monkeypatch.setattr(uninstall, "_crontab", lambda: stubs["crontab"])
    monkeypatch.setattr(uninstall, "local_projects", lambda **k: stubs["projects"])
    return lib, stubs


def _names(pairs):
    return {d.name: why for d, why in pairs}


def test_prune_releases_keeps_current_newest_harness_service_forced_and_newer(tmp_path, monkeypatch):
    """Each keep reason holds on its own; only a release none of them names goes."""
    from ttp import release
    vs = [f"0.1.{n}" for n in range(1, 11)]
    lib, stubs = _lib(tmp_path, monkeypatch, vs, "0.1.7")
    h = tmp_path / "proj" / "tt-project" / "harness" / "runtime" / "ttp"
    h.mkdir(parents=True)
    (h / "__init__.py").write_text('__version__ = "0.1.2"\n')
    stubs["projects"] = {"p": tmp_path / "proj"}
    unit = tmp_path / "u.service"
    unit.write_text(f"Environment=PYTHONPATH={lib}/0.1.3/runtime\n")
    stubs["units"] = [unit]
    from ttp.service import CRON_TAG
    stubs["crontab"] = (f"* * * * * PYTHONPATH={lib}/0.1.5/runtime python3 -m ttp.daemon /b x {CRON_TAG}/b\n"
                        f"* * * * * PYTHONPATH={lib}/0.1.4/runtime mine\n")   # the second is the user's own line
    (lib / "forced-downgrade").write_text("0.1.1\n")
    kept, gone = release.prunable_releases(1)
    why = _names(kept)
    assert why["0.1.7"] == "current" and why["0.1.2"].startswith("harness of p")
    assert why["0.1.3"] == "run by a service" and why["0.1.1"] == "forced downgrade"
    assert {"0.1.8", "0.1.9", "0.1.10"} <= set(why) and all(why[v] == "newer than current" for v in ("0.1.8", "0.1.9"))
    assert _names(kept)["0.1.5"] == "run by a service"
    assert sorted(d.name for d in gone) == ["0.1.4", "0.1.6"]
    kept, gone = release.prunable_releases(5)   # the newest 5 count the newer ones too: 10, 9, 8, 7, 6
    assert _names(kept)["0.1.6"] == "one of the newest 5" and [d.name for d in gone] == ["0.1.4"]


def test_prune_releases_removes_old_ones_and_dry_run_changes_nothing(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.2.{n}" for n in range(1, 7)], "0.2.6")
    before = sorted(p.name for p in lib.iterdir())
    out = release.prune_releases(2, dry_run=True)
    assert sorted(p.name for p in lib.iterdir()) == before
    assert "would remove 0.2.1 (32 bytes)" in out and out[-1] == "would free 128 bytes in 4 release(s)"
    out = release.prune_releases(2)
    assert sorted(p.name for p in lib.iterdir()) == ["0.2.5", "0.2.6", "current"] and out[-1] == "freed 128 bytes in 4 release(s)"
    assert (lib / "current").resolve() == (lib / "0.2.6").resolve()


def test_prune_releases_skips_while_a_setup_journal_exists_and_without_current(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, ["0.3.1", "0.3.2", "0.3.3"], "0.3.3")
    (lib / release.SETUP_JOURNAL).write_text("{}")
    kept, gone = release.prunable_releases(0)
    assert gone == [] and len(kept) == 3
    (lib / release.SETUP_JOURNAL).unlink()
    (lib / "current").unlink()
    assert release.prunable_releases(0)[1] == []
    release.point_current(lib / "0.3.3")
    assert sorted(d.name for d in release.prunable_releases(0)[1]) == ["0.3.1", "0.3.2"]


def test_prune_releases_never_follows_a_symlink_or_touches_other_entries(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, ["0.4.1", "0.4.2", "0.4.3"], "0.4.3")
    outside = tmp_path / "outside"
    (outside / "runtime" / "ttp").mkdir(parents=True)
    (outside / "runtime" / "ttp" / "__init__.py").write_text('__version__ = "0.4.0"\n')
    (outside / "template").mkdir()
    (outside / "bin").mkdir()
    (outside / "bin" / "ttp").write_text("x")
    (lib / "0.4.0").symlink_to(outside)                  # a release-shaped symlink out of lib/
    (lib / "setup-source").write_text("/src\n")
    (lib / ".setup.lock").write_text("")
    (lib / "0.4.9").mkdir()                              # not a complete release
    (lib / "0.4.1" / "link").symlink_to(outside)         # a link inside a release that goes
    release.prune_releases(2)
    assert (outside / "runtime" / "ttp" / "__init__.py").is_file() and (lib / "0.4.0").is_symlink()
    assert (lib / "setup-source").is_file() and (lib / ".setup.lock").is_file() and (lib / "0.4.9").is_dir()
    assert not (lib / "0.4.1").exists() and (lib / "0.4.2").is_dir()


def test_prune_releases_reads_the_account_setting_and_the_cli_mode_needs_no_project(tmp_path, monkeypatch, capsys):
    from ttp import cli, release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.5.{n}" for n in range(1, 6)], "0.5.5")
    (tmp_path / "settings.json").write_text('{"setup": {"keep_releases": 4}}')
    assert [d.name for d in release.prunable_releases()[1]] == ["0.5.1"]
    monkeypatch.setattr(sys, "argv", ["ttp", "prune", "--releases", "--dry-run"])
    cli.main()
    out = capsys.readouterr().out
    assert "would remove 0.5.1" in out and (lib / "0.5.1").is_dir()
    lock = cli._setup_lock(wait=True)                    # a setup holds the lock: the command refuses
    try:
        monkeypatch.setattr(sys, "argv", ["ttp", "prune", "--releases"])
        with pytest.raises(SystemExit):
            cli.main()
    finally:
        os.close(lock)
    assert (lib / "0.5.1").is_dir()


def test_prune_without_a_project_or_releases_names_the_missing_argument(capsys):
    import argparse
    from ttp import cli
    with pytest.raises(SystemExit):
        cli.cmd_prune(argparse.Namespace(name=None, releases=False))
    assert "ttp prune --releases" in capsys.readouterr().err


def test_a_service_path_through_a_symlinked_home_keeps_its_release(tmp_path, monkeypatch):
    from ttp import release
    real = tmp_path / "real"
    lib, stubs = _lib(real, monkeypatch, ["0.6.1", "0.6.2", "0.6.3", "0.6.4", "0.6.5"], "0.6.5")
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(release, "HOME_DIR", link)
    unit = tmp_path / "svc.service"
    unit.write_text(f"Environment=PYTHONPATH={real}/lib/0.6.1/runtime\n")
    stubs["units"].append(unit)
    assert _names(release.prunable_releases(1)[0])["0.6.1"] == "run by a service"


def test_setup_prune_prints_removals_only_and_an_error_never_fails_it(tmp_path, monkeypatch, capsys):
    from ttp import cli, release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.7.{n}" for n in range(1, 6)], "0.7.5")
    cli._prune_after_setup()
    out = capsys.readouterr().out
    assert "removed 0.7.1" in out and "keep " not in out and not (lib / "0.7.1").exists()
    monkeypatch.setattr(release, "prune_releases", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    cli._prune_after_setup()
    assert "release prune skipped: boom" in capsys.readouterr().err


def test_prune_releases_keeps_what_a_live_process_runs_from(tmp_path, monkeypatch):
    from ttp import release
    lib, stubs = _lib(tmp_path, monkeypatch, [f"0.8.{n}" for n in range(1, 6)], "0.8.5")
    assert [d.name for d in release.prunable_releases(1)[1]] == ["0.8.4", "0.8.3", "0.8.2", "0.8.1"]
    stubs["live"] = {"0.8.2": 4242}
    kept, gone = release.prunable_releases(1)
    assert _names(kept)["0.8.2"] == "run by live process 4242" and "0.8.2" not in [d.name for d in gone]


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_live_pids_sees_a_working_directory_an_executable_and_an_open_file_in_a_release(tmp_path, monkeypatch):
    import subprocess
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.9.{n}" for n in range(1, 5)], "0.9.4")
    monkeypatch.undo()                                   # _lib's stubs: the real scan runs here
    monkeypatch.setattr(release, "HOME_DIR", tmp_path)
    code = "import sys, time; f = open(sys.argv[1]); time.sleep(60)"
    sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    exe = lib / "0.9.3" / "bin" / "sleep"
    shutil.copy(shutil.which("sleep"), exe)              # exe links resolve symlinks: a real copy
    procs = {"0.9.1": subprocess.Popen([sys.executable, "-c", code, str(lib / "0.9.1" / "runtime" / "ttp" / "__init__.py")]),
             "0.9.2": subprocess.Popen(sleep, cwd=lib / "0.9.2" / "bin"),
             "0.9.3": subprocess.Popen([str(exe), "60"])}
    other = subprocess.Popen([*sleep, str(lib / "0.9.4" / "bin" / "ttp")], env={**os.environ, "PYTHONPATH": str(lib / "0.9.4")})
    try:
        for _ in range(100):
            seen = release._live_pids()
            if all(v in seen for v in procs):
                break
            time.sleep(0.05)
        assert {v: seen.get(v) for v in procs} == {v: p.pid for v, p in procs.items()}
        assert "0.9.4" not in seen                       # a path in its command line or environment is not read
    finally:
        for p in (*procs.values(), other):
            p.kill()
            p.wait()


def test_live_pids_reads_lsof_without_proc(tmp_path, monkeypatch):
    import subprocess
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, ["0.9.1", "0.9.2"], "0.9.2")
    monkeypatch.undo()
    monkeypatch.setattr(release, "HOME_DIR", tmp_path)
    real_listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p: real_listdir(p) if p != "/proc" else (_ for _ in ()).throw(OSError()))
    calls = []
    out = f"p77\nn{lib}/0.9.1/runtime/ttp/__init__.py\np78\nn/etc/hosts\n"
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, out, ""))
    assert release._live_pids() == {"0.9.1": 77}
    assert calls[0][0] == "lsof" and "-Fpn" in calls[0]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert release._live_pids() == {}


def test_the_cli_module_holds_its_release_open():
    from ttp import cli
    assert os.path.realpath(cli._RELEASE_HOLD.name) == os.path.realpath(Path(cli.__file__).with_name("__init__.py"))
    assert not cli._RELEASE_HOLD.closed


def test_setup_release_settings_are_validated_through_ttp_config_account(tmp_path, monkeypatch, capsys):
    from ttp import cli, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    for args in (["setup.keep_releases", "100"], ["setup.keep_releases_hours", "0.5"]):
        monkeypatch.setattr(sys, "argv", ["ttp", "config", "--account", *args])
        cli.main()
    assert json.loads((tmp_path / "settings.json").read_text())["setup"] == {"keep_releases": 100, "keep_releases_hours": 0.5}
    for args in (["setup.keep_releases", "2.5"], ["setup.keep_releases", "-1"], ["setup.keep_releases_hours", '"x"']):
        monkeypatch.setattr(sys, "argv", ["ttp", "config", "--account", *args])
        with pytest.raises(SystemExit):
            cli.main()
        assert ">= 0" in capsys.readouterr().err
    assert json.loads((tmp_path / "settings.json").read_text())["setup"]["keep_releases"] == 100


def test_prune_releases_keeps_one_replaced_within_the_window_and_the_setting_ends_it(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.10.{n}" for n in range(1, 6)], "0.10.5")
    os.utime(lib / "0.10.4", None)                       # 0.10.4 was installed just now: 0.10.3 was replaced just now
    kept, gone = release.prunable_releases(1)
    assert _names(kept)["0.10.3"] == "replaced less than 48 h ago"
    assert [d.name for d in gone] == ["0.10.4", "0.10.2", "0.10.1"]
    (tmp_path / "settings.json").write_text('{"setup": {"keep_releases_hours": 0}}')
    assert "0.10.3" in [d.name for d in release.prunable_releases(1)[1]]


def test_prune_releases_reports_a_failed_delete_and_finishes_it_next_time(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.11.{n}" for n in range(1, 5)], "0.11.4")
    real = shutil.rmtree

    def broken(path, *a, **k):
        if Path(path).name.endswith("0.11.1"):
            (Path(path) / "runtime" / "ttp" / "__init__.py").unlink()   # half deleted
            raise PermissionError("denied")
        return real(path, *a, **k)
    monkeypatch.setattr(shutil, "rmtree", broken)
    out = release.prune_releases(1)
    assert "could not remove 0.11.1: denied" in " ".join(out) and "removed 0.11.2 (33 bytes)" in out
    assert out[-1] == "freed 66 bytes in 2 release(s)"
    assert not (lib / "0.11.1").exists() and (lib / ".prune-0.11.1").is_dir()   # never listed as a release
    assert [d.name for d, _ in release.prunable_releases(1)[0]] == ["0.11.4"]
    monkeypatch.setattr(shutil, "rmtree", real)
    out = release.prune_releases(1)
    assert "removed 0.11.1 (10 bytes)" in out and not (lib / ".prune-0.11.1").exists()


def test_prune_releases_keeps_the_harness_of_another_hosts_registry_entry(tmp_path, monkeypatch):
    from ttp import project, release, uninstall
    lib, _ = _lib(tmp_path, monkeypatch, [f"0.12.{n}" for n in range(1, 5)], "0.12.4")
    monkeypatch.undo()
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    monkeypatch.setattr(release, "HOME_DIR", tmp_path)
    monkeypatch.setattr(release, "_live_pids", lambda: {})
    for mod, name, val in ((uninstall, "_units", []), (uninstall, "_agents", []), (uninstall, "_crontab", "")):
        monkeypatch.setattr(mod, name, lambda val=val: val)
    h = tmp_path / "shared" / "tt-project" / "harness" / "runtime" / "ttp"
    h.mkdir(parents=True)
    (h / "__init__.py").write_text('__version__ = "0.12.1"\n')
    monkeypatch.setattr(project, "hostname", lambda: "here")
    monkeypatch.setattr(project, "load_registry", lambda: {"projects": {
        "far": {"dir": str(tmp_path / "shared"), "host": "elsewhere"}, "gone": {"dir": str(tmp_path / "none"), "host": "x"}}})
    assert _names(release.prunable_releases(1)[0])["0.12.1"] == "harness of far"


def test_prune_releases_says_when_the_setup_lock_cannot_be_opened(tmp_path, monkeypatch, capsys):
    from ttp import cli
    lib, _ = _lib(tmp_path, monkeypatch, ["0.13.1", "0.13.2"], "0.13.2")
    (lib / cli.SETUP_LOCK).mkdir()                       # not openable as a file
    monkeypatch.setattr(sys, "argv", ["ttp", "prune", "--releases"])
    with pytest.raises(SystemExit):
        cli.main()
    err = capsys.readouterr().err
    assert "cannot open the setup lock" in err and "a setup is running" not in err


def test_setup_ends_with_the_release_prune(tmp_path, monkeypatch):
    import argparse
    from ttp import cli
    lib, _ = _lib(tmp_path, monkeypatch, [cli.__version__], cli.__version__)
    called = []
    monkeypatch.setattr(cli, "RUNTIME", lib / cli.__version__ / "runtime")   # already in place: nothing is copied
    monkeypatch.setattr(cli, "PLUGIN_ROOT", lib / cli.__version__)
    for name in ("_cycle_hold", "stale_install_warning", "_write_markets", "sync_all"):
        monkeypatch.setattr(cli, name, lambda *a, **k: None)
    monkeypatch.setattr(cli, "source_commit", lambda: "c")
    monkeypatch.setattr(cli, "_prune_after_setup", lambda: (called.append(1), (_ for _ in ()).throw(SystemExit(0)))[1])
    with pytest.raises(SystemExit):
        cli.cmd_setup(argparse.Namespace(force=False, stage=False, promote=False, bin_dir=str(tmp_path / "bin")))
    assert called == [1]
