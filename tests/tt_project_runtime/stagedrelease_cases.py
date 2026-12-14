# A release installed but not yet moved onto lib/current (`ttp setup --stage`, `--promote`, `ttp upgrade --staged`,
# release.staged) tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see
# _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _staged_setup(env, tmp_path, *flags):
    from ttp import cli
    with contextlib.redirect_stdout(io.StringIO()) as out:
        cli.main(["setup", "--bin-dir", str(tmp_path / "bin"), *flags])
    return out.getvalue()


def _current_name(env):
    return (env["home"] / "lib" / "current").resolve().name


def test_setup_stage_installs_the_release_and_leaves_lib_current_until_promote(env, tmp_path):
    from ttp import __version__, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    out = _staged_setup(env, tmp_path, "--stage")
    assert _current_name(env) == "0.0.1" and release.staged() == lib / __version__
    assert (lib / __version__ / "runtime" / "ttp" / "__init__.py").is_file() and "staged" in out
    assert not (tmp_path / "bin" / "ttp").exists(), "the shim and the refreshes wait for the promote"
    out = _staged_setup(env, tmp_path, "--promote")
    assert _current_name(env) == __version__ and release.staged() is None
    assert not (lib / release.STAGED).exists() and (tmp_path / "bin" / "ttp").is_file() and "installed" in out
    assert not list(lib.glob(".current.*"))


def test_plain_setup_still_moves_lib_current_at_once(env, tmp_path):
    from ttp import __version__, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    _staged_setup(env, tmp_path)
    assert _current_name(env) == __version__ and release.staged() is None and not (lib / release.STAGED).exists()


def test_setup_stage_of_a_release_that_is_not_newer_moves_lib_current_at_once(env, tmp_path):
    """A rollback (an older release, with --force) and a first install have nothing to hold back."""
    from ttp import __version__, release
    _install_template(env)
    lib = env["home"] / "lib"
    (lib / "current").rename(lib / "9.9.9")
    init = lib / "9.9.9" / "runtime" / "ttp" / "__init__.py"
    init.write_text(init.read_text().replace(f'"{__version__}"', '"9.9.9"'))
    (lib / "current").symlink_to(lib / "9.9.9")
    _staged_setup(env, tmp_path, "--stage", "--force")
    assert _current_name(env) == __version__ and release.staged() is None
    shutil.rmtree(lib / __version__)
    (lib / "current").unlink()
    _staged_setup(env, tmp_path, "--stage")      # nothing installed yet: there is no shared copy to keep
    assert _current_name(env) == __version__


def test_setup_promote_without_a_fresh_staged_release_changes_nothing(env, tmp_path, capsys):
    from ttp import __version__, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    for _ in range(2):      # none staged, then one whose record expired
        with pytest.raises(SystemExit) as e:
            _staged_setup(env, tmp_path, "--promote")
        assert e.value.code == 1 and _current_name(env) == "0.0.1"
        _staged_setup(env, tmp_path, "--stage")
        (lib / release.STAGED).write_text(json.dumps({"version": __version__, "until": time.time() - 1}))
    assert "no fresh staged release" in capsys.readouterr().err


def test_upgrade_staged_merges_the_staged_release_and_leaves_lib_current(env, tmp_path, monkeypatch):
    from ttp import __version__, cli, release, service
    monkeypatch.setattr(service, "restart", lambda p, **kw: "restarted")
    p = make(env)
    _install_template(env)
    lib = _older_current(env, keep=False)
    cli.main(["upgrade", p.name])               # the harness runs the installed 0.0.1
    assert release.runtime_version(p.harness / "runtime") == "0.0.1"
    with pytest.raises(SystemExit) as e:
        cli.main(["upgrade", p.name, "--staged"])
    assert e.value.code == 1, "nothing staged"
    _staged_setup(env, tmp_path, "--stage")
    with contextlib.redirect_stdout(io.StringIO()):
        cli.main(["upgrade", p.name, "--staged"])
    assert release.runtime_version(p.harness / "runtime") == __version__
    assert _current_name(env) == "0.0.1" and release.staged() == lib / __version__


def test_a_plain_upgrade_does_not_refresh_the_stable_copy_while_a_release_is_staged(env, tmp_path, monkeypatch, capsys):
    from ttp import cli
    monkeypatch.delenv("TTP_TEST_NO_REFRESH")
    _install_template(env)
    _older_current(env, keep=False)
    _staged_setup(env, tmp_path, "--stage")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: ran.append(a))
    cli._refresh_stable_copy("demo")
    assert not ran and "stays at 0.0.1" in capsys.readouterr().out


def _staged_daemon(env, monkeypatch, tmp_path):
    p, d, _ = _release_daemon(env, monkeypatch, newer=False)
    lib = _older_current(env)           # lib/current -> 0.0.1; the harness's own release is still in lib/
    from ttp import __version__, release
    release.stage(__version__)
    return p, d, lib


def test_the_daemon_leaves_lib_current_while_a_fresh_staged_release_covers_its_harness(env, monkeypatch, tmp_path):
    from ttp import __version__, release
    p, d, lib = _staged_daemon(env, monkeypatch, tmp_path)
    assert release.staged() == lib / __version__
    d.check_older_release()
    assert _current_name(env) == "0.0.1" and not _release_alerts(p)


def _release_alerts(p):
    return p.db.q("SELECT ref, text, severity FROM messages WHERE kind='alert' AND ref LIKE 'release-%'")


def _expired_stage_repaired(env, monkeypatch, tmp_path):
    from ttp import __version__, release
    p, d, lib = _staged_daemon(env, monkeypatch, tmp_path)
    (lib / release.STAGED).write_text(json.dumps({"version": __version__, "until": time.time() - 1}))
    d.check_older_release()
    return p, d, lib


def test_the_daemon_points_lib_current_forward_once_the_staged_record_expires(env, monkeypatch, tmp_path):
    """The planned end of a stage hold reads as an automatic repair, never as a replacement or downgrade."""
    from ttp import __version__, release
    p, d, lib = _expired_stage_repaired(env, monkeypatch, tmp_path)
    note = _release_alerts(p)
    assert _current_name(env) == __version__ and [m["ref"] for m in note] == ["release-stage-expired"]
    assert note[0]["severity"] == "low" and "stage hold" in note[0]["text"] and "expired" in note[0]["text"]
    assert "had replaced" not in note[0]["text"] and "Nothing was replaced or downgraded" in note[0]["text"]
    assert release.stage_record() is None


def test_an_older_selector_after_the_expiry_repair_still_alerts_as_a_replacement(env, monkeypatch, tmp_path):
    p, d, lib = _expired_stage_repaired(env, monkeypatch, tmp_path)
    (lib / "current").unlink()      # an older plugin's setup that leaves no stage record of its own
    (lib / "current").symlink_to(lib / "0.0.1")
    d._release_due = 0
    d.check_release()
    note = [m for m in _release_alerts(p) if m["ref"] == "release-restored"]
    assert len(note) == 1 and "An older tt-project (0.0.1" in note[0]["text"]
    assert "had replaced the installed release" in note[0]["text"]


@pytest.mark.parametrize("fresh", [True, False])
def test_the_daemon_acts_when_the_staged_release_is_older_than_its_harness(env, monkeypatch, tmp_path, fresh):
    """A staged release that does not reach the harness's version does not excuse an older lib/current,
    and its expiry is no repair of this harness's release."""
    from ttp import __version__, release
    p, d, lib = _staged_daemon(env, monkeypatch, tmp_path)
    (lib / "0.0.2").mkdir()
    for part in ("runtime", "template", "bin"):
        shutil.copytree(lib / __version__ / part, lib / "0.0.2" / part)
    init = lib / "0.0.2" / "runtime" / "ttp" / "__init__.py"
    init.write_text(init.read_text().replace(f'"{__version__}"', '"0.0.2"'))
    release.stage("0.0.2")
    assert release.staged() == lib / "0.0.2"
    if not fresh:
        (lib / release.STAGED).write_text(json.dumps({"version": "0.0.2", "until": time.time() - 1}))
    d.check_older_release()
    assert _current_name(env) == __version__
    assert [m["ref"] for m in _release_alerts(p)] == ["release-restored"]
    assert (release.stage_record() is None) is not fresh


def test_prune_keeps_the_staged_release_by_name(tmp_path, monkeypatch):
    from ttp import release
    lib, _ = _lib(tmp_path, monkeypatch, ["0.4.1", "0.4.2", "0.4.3"], "0.4.1")
    release.stage("0.4.3")
    assert _names(release.prunable_releases(0)[0])["0.4.3"] == "staged"
    (lib / release.STAGED).write_text("{")      # an unreadable record stages nothing
    assert release.staged() is None
    assert _names(release.prunable_releases(0)[0])["0.4.3"] == "newer than current"


def test_a_plain_setup_clears_a_staged_record_and_a_stage_keeps_a_standing_forced_mark(env, tmp_path):
    from ttp import __version__, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    _staged_setup(env, tmp_path, "--stage")
    _staged_setup(env, tmp_path)
    assert release.staged() is None and not (lib / release.STAGED).exists()
    (lib / "current").unlink()
    (lib / "current").symlink_to(lib / "0.0.1")
    release.forced_mark().write_text("0.0.1\n")
    _staged_setup(env, tmp_path, "--stage")
    assert release.forced_version() == "0.0.1" and release.staged() == lib / __version__
    _staged_setup(env, tmp_path, "--promote")
    assert not release.forced_version() and _current_name(env) == __version__


def test_setup_stage_does_not_stage_over_a_real_lib_current_folder(env, tmp_path):
    from ttp import __version__, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    cur = lib / "current"
    target = cur.resolve()
    cur.unlink()
    shutil.copytree(target, cur)
    _staged_setup(env, tmp_path, "--stage")
    assert cur.is_symlink() and _current_name(env) == __version__ and release.staged() is None


def test_a_cut_short_staging_setup_is_recovered_as_a_stage(env):
    from ttp import __version__, cli, release
    _install_template(env)
    lib = _older_current(env, keep=False)
    rec = {"lib": str(lib / __version__), "source": str(cli.PLUGIN_ROOT), "commit": "abc", "stage": True,
           "prev": str((lib / "current").resolve())}
    cli._recover_setup_from(rec)
    assert _current_name(env) == "0.0.1" and release.staged() == lib / __version__
    (lib / release.STAGED).unlink()
    cli._recover_setup_from({**rec, "stage": False})
    assert _current_name(env) == __version__


def test_upgrade_staged_of_a_project_on_another_machine_ships_the_release_staged(env, monkeypatch):
    import types
    from ttp import cli, machines
    shipped = []
    monkeypatch.setattr(cli, "remote_entry", lambda name: {"host": "box"})
    monkeypatch.setattr(cli, "local_project", lambda name: None)
    monkeypatch.setattr(cli, "ship_runtime", lambda host, setup_args=(): shipped.append(setup_args))
    monkeypatch.setattr(machines, "push", lambda host: "")
    monkeypatch.setattr(cli, "forward", lambda entry, argv: 0)
    a = types.SimpleNamespace(project_dir=None, name="demo", no_refresh=True, staged=True)
    with pytest.raises(SystemExit):
        cli._upgrade_project(a)
    assert shipped == [("--no-refresh", "--stage")]


def test_setup_refuses_stage_and_promote_together(env, tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        _staged_setup(env, tmp_path, "--stage", "--promote")
    assert e.value.code == 2 and "not allowed with argument" in capsys.readouterr().err


def test_upgrade_staged_of_a_project_on_another_machine_runs_on_the_shipped_release(env, monkeypatch, tmp_path):
    """The far project's harness copy may predate --staged: the forwarded upgrade runs on the release ship_runtime
    staged there; a plain upgrade still runs on the project's own ttp."""
    import types
    from ttp import cli, machines
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "ssh").write_text(f'#!/bin/sh\nfor w in "$@"; do last="$w"; done\nprintf "%s\\n" "$last" >> {tmp_path}/ssh.log\n')
    (stub / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cli, "remote_entry", lambda name: {"host": "box-a", "dir": "/srv/work/demo"})
    monkeypatch.setattr(cli, "local_project", lambda name: None)
    monkeypatch.setattr(cli, "ship_runtime", lambda host, setup_args=(): "~/.tt-project/lib/9.9.9/bin/ttp")
    monkeypatch.setattr(machines, "push", lambda host: "")
    for staged in (True, False):
        monkeypatch.setattr(sys, "argv", ["ttp", "upgrade", "demo", *(["--staged"] if staged else [])])
        with pytest.raises(SystemExit) as e:
            cli._upgrade_project(types.SimpleNamespace(project_dir=None, name="demo", no_refresh=False, staged=staged))
        assert e.value.code == 0
    assert (tmp_path / "ssh.log").read_text().splitlines() == [
        "\"$HOME\"/.tt-project/lib/9.9.9/bin/ttp upgrade demo --staged", "/srv/work/demo/tt-project/harness/bin/ttp upgrade demo"]
