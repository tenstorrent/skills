# Pinned checks Python env tests (runnerenv) of tests/test_tt_project_runtime.py, which runs this file
# in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file,
# and pytest collects these tests under its name. Add new runnerenv tests here, not there.
from __future__ import annotations


def _fake_base(tmp_path, monkeypatch):
    """runnerenv with a stand-in base interpreter: its `-m venv` makes an env whose python runs this
    the real base one and whose `-m pip install` fails on a lock naming nosuchpkg; builds counts the
    venvs made."""
    from ttp import runnerenv
    real = shlex.quote(runnerenv._base_python())   # outside any venv: the user site beats system packages
    monkeypatch.delenv("TTP_TEST_CHECKS_PYTHON_ENV", raising=False)
    monkeypatch.setenv("TTP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(runnerenv, "_ready", {})
    builds = tmp_path / "builds"
    py = shlex.quote(sys.executable)
    envpy = ('#!/bin/sh\nif [ "$1 $2" = "-m pip" ]; then\n'
             '  if grep -q nosuchpkg "$6"; then echo "ERROR: No matching distribution found for nosuchpkg==1" >&2; exit 1; fi\n'
             f'  exit 0\nfi\nexec {real} "$@"\n')
    base = tmp_path / "base-python"
    base.write_text('#!/bin/sh\nif [ "$1 $2" = "-m venv" ]; then\n'
                    f'  echo "$4" >> {shlex.quote(str(builds))}\n  mkdir -p "$4/bin"\n'
                    f'  cat > "$4/bin/python" <<\'EOF\'\n{envpy}EOF\n'
                    '  chmod +x "$4/bin/python"\n  ln -s python "$4/bin/python3"\n  exit 0\nfi\n'
                    f'exec {py} "$@"\n')
    base.chmod(0o755)
    monkeypatch.setattr(runnerenv, "_base_python", lambda: str(base))
    n = lambda: len(builds.read_text().splitlines()) if builds.exists() else 0
    return runnerenv, n


def test_runnerenv_reuses_an_env_and_a_lock_change_builds_beside_it(tmp_path, monkeypatch):
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    first = runnerenv.ensure(lock)
    assert builds() == 1 and first["lock_sha256"] == hashlib.sha256(lock.read_bytes()).hexdigest()
    assert (runnerenv.root() / first["key"]).resolve() == Path(first["path"])
    runnerenv._ready.clear()   # a new process: the link is read, nothing is built
    assert runnerenv.ensure(lock)["path"] == first["path"] and builds() == 1
    lock.write_text("pytest==8.4.3\n")   # a new lock: a new env beside the old, which stays
    second = runnerenv.ensure(lock)
    assert builds() == 2 and second["key"] != first["key"] and Path(first["path"]).is_dir()
    assert "python env " + second["key"] in runnerenv.describe(second)



def test_runnerenv_without_build_reuses_a_ready_env_and_never_makes_one(tmp_path, monkeypatch):
    # ensure(build=False), as a spill host runs it with checks.spill_install off: no env, no build (NO_INSTALL)
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    with pytest.raises(runnerenv.Unavailable, match="install off"):
        runnerenv.ensure(lock, build=False)
    assert builds() == 0 and not runnerenv.root().exists()
    made = runnerenv.ensure(lock)
    runnerenv._ready.clear()
    assert runnerenv.ensure(lock, build=False)["path"] == made["path"] and builds() == 1

def test_runnerenv_rebuilds_a_broken_env_into_a_new_folder_and_moves_the_link(tmp_path, monkeypatch):
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    old = runnerenv.ensure(lock)
    (Path(old["path"]) / "bin" / "python").unlink()   # broken: its python is gone
    runnerenv._ready.clear()
    replaced = []
    real = os.replace
    monkeypatch.setattr(runnerenv.os, "replace", lambda a, b: replaced.append((a, b)) or real(a, b))
    new = runnerenv.ensure(lock)
    assert builds() == 2 and new["path"] != old["path"] and Path(old["path"]).is_dir()
    assert replaced and Path(replaced[0][1]) == runnerenv.root() / old["key"], "the link moves in one rename"
    assert (runnerenv.root() / old["key"]).resolve() == Path(new["path"])


def test_runnerenv_builds_once_for_concurrent_callers(tmp_path, monkeypatch):
    import threading
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    got, errs = [], []
    def go():
        try:
            got.append(runnerenv.ensure(lock)["path"])
        except Exception as e:   # noqa: BLE001 - reported below
            errs.append(e)
    ts = [threading.Thread(target=go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not errs and len(got) == 2 and len(set(got)) == 1 and builds() == 1


def test_runnerenv_fails_closed_on_an_unreadable_lock_or_a_failed_install(tmp_path, monkeypatch):
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    with pytest.raises(runnerenv.Unavailable, match="cannot be read.*checks.python_lock"):
        runnerenv.ensure(tmp_path / "missing.lock")
    bad = tmp_path / "bad.lock"
    bad.write_text("--no-index\nnosuchpkg==1\n")
    with pytest.raises(runnerenv.Unavailable, match="nosuchpkg.*never fall back to ~/.local"):
        runnerenv.ensure(bad)
    home = runnerenv.root()
    assert builds() == 1 and not [q for q in home.iterdir() if not q.name.startswith(".")], \
        "no link and no half-built folder stay"
    assert not [q for q in home.iterdir() if q.name.endswith(".link")]


def test_runnerenv_lock_of_reads_a_relative_lock_in_the_checkout(tmp_path):
    from ttp import runnerenv
    assert runnerenv.lock_of({}) == runnerenv.LOCK == runnerenv.lock_of({"checks": {"python_lock": "  "}})
    assert runnerenv.lock_of({"checks": {"python_lock": "ci/py.lock"}}, tmp_path) == tmp_path / "ci" / "py.lock"
    assert runnerenv.lock_of({"checks": {"python_lock": "/x/py.lock"}}, tmp_path) == Path("/x/py.lock")
    assert runnerenv.LOCK.is_file() and "--hash=sha256:" in runnerenv.LOCK.read_text()


def test_check_env_turns_the_user_site_off_and_fronts_the_pinned_env(tmp_path, monkeypatch):
    from ttp import push
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = tmp_path / "a.lock"
    lock.write_text("pytest==8.4.2\n")
    monkeypatch.setenv("PIP_USER", "1")
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = push.check_env("task", "", str(tmp_path), lock=lock)
    info = runnerenv.ensure(lock)
    assert env["PYTHONNOUSERSITE"] == "1" and "PIP_USER" not in env and env["TTP_CHECKS_PYTHON_ENV"] == info["key"]
    assert env["PATH"].split(os.pathsep)[1] == str(Path(info["path"]) / "bin"), "after the device stubs"


@pytest.mark.parametrize("inside", [False, True])
def test_a_runs_checks_and_a_batchs_checks_resolve_the_same_python3(env, tmp_path, monkeypatch, capsys, inside):
    # With the project's venv on, `ttp checks` (from a shell inside that venv or not) and the push queue's
    # checks put the same python3 first: the pinned env's, then the venv's, so a run's pass carries.
    import shutil
    from types import SimpleNamespace
    from ttp import batch, cli
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    venv = p.root / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    for name in ("python", "python3"):
        (venv / "bin" / name).symlink_to(sys.executable)
    pinned = str(Path(runnerenv.ensure()["path"]) / "bin" / "python3")
    if inside:   # a worker shell with the venv activated
        monkeypatch.setenv("VIRTUAL_ENV", str(venv))
        monkeypatch.setenv("PATH", f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}")
    else:
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    out = tmp_path / "which"
    cli.main(["checks", "--", "sh", "-c", f"command -v python3 > {out}"])
    assert out.read_text().strip() == pinned
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)   # the daemon's push queue has no venv of its own
    me = SimpleNamespace(p=p, wt=repo, tip="", check_run_dir=str(run), branch="b")
    benv = batch.Batch._check_env(me)
    assert shutil.which("python3", path=benv["PATH"]) == pinned
    assert benv["VIRTUAL_ENV"] == str(venv.resolve()) and str(venv.resolve() / "bin") in benv["PATH"].split(os.pathsep)


def test_ttp_checks_never_import_a_newer_pytest_from_the_user_site(env, tmp_path, monkeypatch, capsys):
    # A pytest 99.0 in the user site (as `pip install --user` puts it) is what python3 imports without
    # the pinned env; a `ttp checks` run never sees it.
    from ttp import cli
    from ttp import runnerenv
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    base = runnerenv._base_python()   # the env's python runs it (_fake_base)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    userbase = tmp_path / "userbase"
    plain = {k: v for k, v in os.environ.items() if k not in ("PYTHONNOUSERSITE", "PYTHONPATH")}
    plain["PYTHONUSERBASE"] = str(userbase)
    site_dir = subprocess.run([base, "-c", "import site; print(site.getusersitepackages())"],
                              env=plain, capture_output=True, text=True, check=True).stdout.strip()
    (Path(site_dir) / "pytest").mkdir(parents=True)
    (Path(site_dir) / "pytest" / "__init__.py").write_text("__version__ = '99.0'\n")
    probe = "import importlib.util as u; s = u.find_spec('pytest'); print('PYTEST-AT', s and s.origin)"
    seen = subprocess.run([base, "-c", probe], env=plain, capture_output=True, text=True).stdout
    assert str(userbase) in seen, f"control: the fake user-site pytest loads without the env: {seen}"
    monkeypatch.setenv("PYTHONUSERBASE", str(userbase))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    out = tmp_path / "out"
    cli.main(["checks", "--", "sh", "-c", f"python3 -c \"{probe}\" > {out}"])
    assert "PYTEST-AT" in out.read_text() and str(userbase) not in out.read_text()
    rec = json.loads((run / "checks.json").read_text())
    assert rec["python_env"]["key"] == runnerenv.ensure()["key"]
    assert "python env " in capsys.readouterr().out


def test_ttp_checks_and_the_push_queue_run_nothing_without_the_pinned_env(env, tmp_path, monkeypatch, capsys):
    # An env the host cannot make is the host's fault, never the change's: nothing runs, ttp checks
    # waits on an env-fault marker (75), the push queue's batch is held (envfault.Fault), not failed.
    from types import SimpleNamespace
    from ttp import batch, cli, envfault, push
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    bad = tmp_path / "py.lock"   # outside the checkout: no commit changed it
    bad.write_text("--no-index\nnosuchpkg==1\n")
    monkeypatch.setattr(runnerenv, "lock_of", lambda cfg, top=None: bad)
    monkeypatch.setattr(runnerenv, "ready", lambda lock: False)   # no background build here
    ran = tmp_path / "ran"
    with pytest.raises(SystemExit) as ex:
        cli.main(["checks", "--", "sh", "-c", f"touch {ran}"])
    assert ex.value.code == 75 and not ran.exists()
    assert "ttp checks: not run:" in capsys.readouterr().out
    mark = json.loads((run / envfault.MARKER).read_text())
    assert mark["kind"] == "pyenv" and mark["sig"].startswith(runnerenv.FAULT) and "nosuchpkg" in mark["why"]
    assert mark["sig"] in envfault.open_faults(p), "recorded, so `ttp checks --env-ok` waits on it"
    assert cli._checks_env_ok(p, [mark["sig"]]) == 1
    # The push queue: the batch's check raises the host fault, runs nothing.
    monkeypatch.setattr(push, "version_guard", lambda d: False)
    monkeypatch.setattr(push, "applicable", lambda *a: (["touch " + str(ran)], []))
    me = SimpleNamespace(checks_at=None, _checkout=lambda h: None, d={}, wt=repo, tip="", checks={"runs": 0},
                         check_run_dir=str(run), branch="b", p=SimpleNamespace(config=lambda: {}, root=tmp_path))
    me._check_env = lambda head="": batch.Batch._check_env(me, head)
    with pytest.raises(envfault.Fault) as fe:
        batch.Batch._check(me, "a" * 40, ["touch " + str(ran)])
    assert fe.value.fault["kind"] == "pyenv" and not ran.exists()
    # ... and ttp land and ttp push wait (BUSY), not CHECKS_FAILED.
    said = []
    assert push.env_wait(None, repo, "", "HEAD", runnerenv.Unavailable("x"), said.append) == push.BUSY
    assert "environment fault " + runnerenv.FAULT in said[0]


def test_a_lock_the_checked_commit_changed_fails_it_when_its_env_cannot_be_made(env, tmp_path, monkeypatch, capsys):
    # The one exception: a checks.python_lock in the checkout that the change itself edited.
    from types import SimpleNamespace
    from ttp import batch, cli, envfault, push
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    base = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "py.lock").write_text("--no-index\nnosuchpkg==1\n")
    subprocess.run([*git, "add", "py.lock"], check=True)
    subprocess.run([*git, "commit", "-qm", "lock"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    cfg = {"checks": {"python_lock": "py.lock"}}
    assert runnerenv.changed_by(repo, cfg, base, head) and not runnerenv.changed_by(repo, cfg, head, head)
    assert not runnerenv.changed_by(repo, {}, base, head), "the plugin's own lock is never the change's"
    monkeypatch.setattr(runnerenv, "lock_of", lambda c, top=None: Path(top or ".") / "py.lock")
    ran = tmp_path / "ran"
    with pytest.raises(SystemExit) as ex:
        cli.main(["checks", "--", "sh", "-c", f"touch {ran}"])
    assert ex.value.code == 1 and not ran.exists() and not (run / envfault.MARKER).exists()
    monkeypatch.setattr(push, "version_guard", lambda d: False)
    monkeypatch.setattr(push, "applicable", lambda *a: (["touch " + str(ran)], []))
    me = SimpleNamespace(checks_at=None, _checkout=lambda h: None, d={}, wt=repo, tip=base, checks={"runs": 0},
                         check_run_dir=str(run), branch="b", p=SimpleNamespace(config=lambda: cfg, root=tmp_path))
    me._check_env = lambda head="": batch.Batch._check_env(me, head)
    got = batch.Batch._check(me, head, ["touch " + str(ran)])
    assert got[0] == "python env" and "nosuchpkg" in got[1] and not ran.exists()


def test_ttp_checks_builds_the_env_from_the_checked_commits_lock_not_the_worktrees(env, tmp_path, monkeypatch, capsys):
    # sa44: the worktree's uncommitted lock edit is not the commit's; the env comes from the commit's.
    from ttp import cli
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    (repo / "py.lock").write_text("# nothing pinned\n")
    subprocess.run([*git, "add", "py.lock"], check=True)
    subprocess.run([*git, "commit", "-qm", "lock"], check=True)
    (repo / "py.lock").write_text("--no-index\nnosuchpkg==1\n")   # uncommitted
    monkeypatch.setattr(runnerenv, "lock_of", lambda c, top=None: Path(top or ".") / "py.lock")
    ran = tmp_path / "ran"
    with pytest.raises(SystemExit):   # the dirty tree is refused, after the env is made from the commit's lock
        cli.main(["checks", "--", "sh", "-c", f"touch {ran}"])
    out = capsys.readouterr().out
    want = hashlib.sha256(b"# nothing pinned\n").hexdigest()[:12]
    assert "not run:" not in out and f"lock {want} from {run}/" in out, out


def test_runnerenv_base_python_is_outside_any_venv(tmp_path):
    # Made from a venv's python, the env would see that venv's packages (and before Python 3.11
    # sys._base_executable names the venv's own python).
    from ttp import runnerenv
    venv = tmp_path / "v"
    subprocess.run([runnerenv._base_python(), "-m", "venv", "--without-pip", str(venv)], check=True)
    code = "from ttp import runnerenv; print(runnerenv._base_python())"
    got = subprocess.run([str(venv / "bin" / "python"), "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(Path(runnerenv.__file__).parents[1])}).stdout.strip()
    assert got and not Path(os.path.abspath(got)).is_relative_to(os.path.abspath(venv)), got
    assert Path(got).resolve() == Path(runnerenv._base_python()).resolve()


def test_ttp_checks_freeze_lock_pins_the_user_sites_packages_the_lock_does_not_name(env, tmp_path, monkeypatch, capsys):
    # A project whose checks import packages from ~/.local pins them: the default pins (hashes dropped,
    # since pip's hash mode needs every line hashed), plus the user site's other packages at their
    # versions; a user-site pytest never replaces the lock's own. Nothing is installed.
    from ttp import cli, runnerenv
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    userbase = tmp_path / "userbase"
    plain = {k: v for k, v in os.environ.items() if k != "PYTHONNOUSERSITE"}
    site_dir = Path(subprocess.run([runnerenv._base_python(), "-c", "import site; print(site.getusersitepackages())"],
                                   env={**plain, "PYTHONUSERBASE": str(userbase)}, capture_output=True, text=True,
                                   check=True).stdout.strip())
    for name, ver in (("Some_Pkg", "1.2.3"), ("pytest", "99.0")):
        info = site_dir / f"{name}-{ver}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n")
    monkeypatch.setenv("PYTHONUSERBASE", str(userbase))
    out = tmp_path / "py.lock"
    with pytest.raises(SystemExit) as ex:
        cli.main(["checks", "--freeze-lock", str(out)])
    assert ex.value.code == 0
    lines = [ln for ln in out.read_text().splitlines() if not ln.startswith("#")]
    assert "Some_Pkg==1.2.3" in lines and "pytest==8.4.2" in lines and "pytest==99.0" not in lines
    assert "--hash" not in out.read_text() and "Some_Pkg==1.2.3" in capsys.readouterr().out
    assert "# requires-python: >=3.10" in out.read_text().splitlines(), "the frozen lock keeps the Python it needs"
    assert not (run / "checks.json").exists(), "it runs no check"


def test_a_remote_check_runs_in_the_hosts_pinned_env_and_never_without_it(tmp_path):
    # A check on another host (delivery.checks_host, a spill host) makes the pinned env there from the
    # same lock and runs with the user site off; where it cannot be made the check does not run and
    # it is that host's fault (FAULT_RC), so the run goes again elsewhere.
    from ttp import remotecheck
    repo = _rc_repo(tmp_path)
    seen = tmp_path / "seen"
    # the second entry: the first is the device stubs
    cmd = f'printf "%s|%s|%s" "$PYTHONNOUSERSITE" "${{PIP_USER-unset}}" "$(echo $PATH | cut -d: -f2)" > {seen}'
    rc, said = _rc_run(tmp_path, repo, cmd, PIP_USER="1")
    assert rc == 0, said
    nsite, pip_user, first = seen.read_text().split("|")
    assert (nsite, pip_user) == ("1", "unset")
    assert os.path.realpath(first) == os.path.realpath(os.environ["TTP_TEST_CHECKS_PYTHON_ENV"] + "/bin")
    assert "TTP_ENV_" not in said and _rc_left(tmp_path) == []
    seen.unlink()
    rc, said = _rc_run(tmp_path, repo, cmd, TTP_TEST_CHECKS_PYTHON_ENV=str(tmp_path / "none"))
    assert rc == remotecheck.FAULT_RC and not seen.exists(), said
    assert "pinned Python env could not be made there" in said and _rc_left(tmp_path) == []


def test_a_pinned_env_fault_closes_once_its_env_is_made_or_its_lock_is_gone(tmp_path, monkeypatch):
    from ttp import envfault, runnerenv
    lock = tmp_path / "py.lock"
    lock.write_text("# nothing pinned\n")
    f = runnerenv.fault(lock, "pip failed")
    assert f["sig"].startswith(runnerenv.FAULT + hashlib.sha256(lock.read_bytes()).hexdigest()[:12] + "-py")
    assert "pinned Python env cannot be made" in envfault.line(f)
    assert envfault._still(f) is None, "the suite's ready stand-in env: made"
    monkeypatch.setenv("TTP_TEST_CHECKS_PYTHON_ENV", str(tmp_path / "none"))
    assert envfault._still(f) == f, "not made: still open, the probe never waits for a build"
    lock.unlink()
    assert envfault._still(f) is None


def test_a_pinned_env_fault_names_its_python_and_never_holds_a_run_under_another(tmp_path, monkeypatch):
    # A run under macOS's own python3 3.9 could not make the env of a lock needing 3.10; its fault
    # was keyed on the lock alone, so it held every check run and the push queue, those under 3.12 too.
    from ttp import envfault, runnerenv
    lock = tmp_path / "py.lock"
    lock.write_text("# nothing pinned\n")
    monkeypatch.setenv("TTP_TEST_CHECKS_PYTHON_ENV", str(tmp_path / "none"))   # no env made: a fault stays
    mine = runnerenv.fault(lock, "pip failed")
    assert mine["python"] == runnerenv._base_python() and mine["python_version"] == sys.version.split()[0]
    assert runnerenv.applies(mine) and envfault._still(mine) == mine, "this Python's own fault: open"
    old = tmp_path / "py39" / "bin" / "python3"
    old.parent.mkdir(parents=True)
    old.write_text("")
    monkeypatch.setattr(runnerenv, "_base_python", lambda: str(old))
    monkeypatch.setattr(runnerenv.sys, "version", "3.9.6 (default)")
    other = runnerenv.fault(lock, "pip failed")
    assert other["python"] == str(old) and other["python_version"] == "3.9.6"
    assert other["sig"] != mine["sig"] and other["sig"].split("-py")[0] == mine["sig"].split("-py")[0]
    monkeypatch.undo()
    monkeypatch.setenv("TTP_TEST_CHECKS_PYTHON_ENV", str(tmp_path / "none"))
    assert not runnerenv.applies(other) and envfault._still(other) is None, "another Python's fault: not held here"
    assert envfault._still(mine) == mine
    legacy = {k: v for k, v in mine.items() if k not in ("python", "python_version")}
    assert runnerenv.applies(legacy), "a fault recorded before faults named their Python: as before"


def test_runnerenv_key_skips_a_lock_line_for_another_platform_so_its_env_is_reused(tmp_path, monkeypatch):
    # PyYAML is pinned for macOS only (its Pythons ship none; Linux distributions' do): adding that
    # line must not change a Linux host's key, or a lab box with no package index could never rebuild.
    from ttp import runnerenv
    base = "pytest==8.4.2 --hash=sha256:aa\n# a comment; sys_platform == \"darwin\"\nexceptiongroup==1.3.1 ; python_version < \"3.11\"\n"
    mac = ('pyyaml==6.0.3 ; sys_platform == "darwin" \\\n    --hash=sha256:bb \\\n    --hash=sha256:cc\n'
           "colorama==0.4.6 ; sys_platform=='win32' --hash=sha256:dd\n")
    both = "pyyaml==6.0.3 ; sys_platform == \"darwin\" and python_version >= \"3.9\"\n"
    notmac = "pyyaml==6.0.3 ; sys_platform != 'darwin'\n"
    for host, kept in (("linux", ""), ("darwin", mac.split("colorama")[0])):
        monkeypatch.setattr(runnerenv.sys, "platform", host)
        assert runnerenv._for_host((base + mac).encode()) == (base + kept).encode(), host
        assert (runnerenv.key_of((base + mac).encode(), "/usr/bin/python3")
                == runnerenv.key_of(base.encode(), "/usr/bin/python3")) == (host == "linux")
        assert runnerenv._for_host((base + both).encode()) == (base + both).encode(), "a compound marker always counts"
        assert runnerenv._for_host((base + notmac).encode()) == (base + notmac * (host == "linux")).encode()
    # The shipped lock: on macOS it pins PyYAML (the smoke's yaml-importing tests collect there), with a
    # hash for each macOS CPython wheel; on Linux it reads exactly as without that line.
    text = runnerenv.LOCK.read_bytes()
    monkeypatch.setattr(runnerenv.sys, "platform", "darwin")
    yaml_line = [ln for ln in runnerenv._for_host(text).decode().splitlines() if ln.startswith("pyyaml==")]
    assert len(yaml_line) == 1 and 'sys_platform == "darwin"' in yaml_line[0] and yaml_line[0].count("--hash=sha256:") >= 2
    monkeypatch.setattr(runnerenv.sys, "platform", "linux")
    assert b"pyyaml" not in runnerenv._for_host(text).lower()
    req = b"# requires-python: >=3.10\n"   # picks the interpreter, which the key names itself
    assert req in text and runnerenv._for_host(text) == text.replace((yaml_line[0] + "\n").encode(), b"").replace(req, b"")


def test_runnerenv_makes_the_env_from_a_python_the_locks_requires_python_allows(tmp_path, monkeypatch):
    # ttp under macOS's /usr/bin/python3 (3.9) made the default lock's env with it, and pip found no
    # iniconfig 2.3.1 (it needs 3.10): the env is made from a Python that meets the lock's
    # requires-python line instead, keyed by that Python, or nothing runs and the error names both.
    runnerenv, builds = _fake_base(tmp_path, monkeypatch)
    monkeypatch.setattr(runnerenv, "_found", {})
    monkeypatch.setattr(runnerenv, "_PY_DIRS", ())
    assert runnerenv.requires(runnerenv.LOCK.read_bytes()) == [(">=", (3, 10))]
    assert runnerenv.requires(b"# Requires-Python:>=3.10, <3.14\npytest==1\n") == [(">=", (3, 10)), ("<", (3, 14))]
    assert runnerenv.requires(b"pytest==1\n# requires-python is read by runnerenv\n") is None
    for bad in (b"# requires-python: 3.10\n", b"# requires-python: >=3.10 (pluggy)\n", b"# requires-python:\n"):
        with pytest.raises(runnerenv.Unavailable, match="requires-python line"):
            runnerenv.requires(bad)
    meets = runnerenv._meets
    assert meets((3, 10, 0), [(">=", (3, 10))]) and not meets((3, 9, 6), [(">=", (3, 10))])
    assert meets((3, 10, 4), [("==", (3, 10))]) and not meets((3, 11, 0), [("==", (3, 10))])
    assert meets((3, 10, 5), [(">", (3, 10))]) and not meets((3, 13, 1), [("<", (3, 13))])
    assert not meets((3, 12, 4), [("<=", (3, 12))]) and meets((3, 13, 0), [(">=", (3, 10)), ("!=", (3, 12))])
    # Candidates: a PATH folder with a non-Python, a Python too old and one that meets the lock (its
    # base is the stand-in base, so its env builds as _fake_base's do).
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    fake_base = runnerenv._base_python()
    for name, body in (("python3", "exit 1"),
                       ("python3.19", f'touch "{tmp_path}/old-probed"; echo \'["{tmp_path}/py41", "41.0.0 (old)", [41, 0, 0]]\''),
                       ("python3.17", f'echo \'["{fake_base}", "42.1.0 (new)", [42, 1, 0]]\'')):
        (bin_ / name).write_text(f'#!/bin/sh\n[ "$3" = --interpreter ] || exit 2\n{body}\n')
        (bin_ / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    lock = tmp_path / "a.lock"
    lock.write_text("# requires-python: >=42\npytest==1\n")
    assert runnerenv.interpreter(lock.read_bytes()) == (fake_base, "42.1.0 (new)")
    assert (tmp_path / "old-probed").exists(), "the too-old Python was probed (the scan reaches it), then skipped"
    info = runnerenv.ensure(lock)
    assert builds() == 1 and info["key"] == runnerenv.key_of(lock.read_bytes(), fake_base, "42.1.0 (new)")
    assert info["key"] != runnerenv.key_of(lock.read_bytes(), fake_base), "the key names the Python it was made from"
    runnerenv._ready.clear()
    assert runnerenv.ensure(lock)["key"] == info["key"] and builds() == 1 and runnerenv.ready(lock)
    # None meets it: nothing is built and the error names the Python needed and the one found.
    lock.write_text("# requires-python: >=43\npytest==1\n")
    with pytest.raises(runnerenv.Unavailable, match=r"needs Python >=43.*runs under Python \d+\.\d+.*install a Python >=43"):
        runnerenv.ensure(lock)
    assert builds() == 1 and not runnerenv.ready(lock)
    # A lock without the line, or one this Python meets, keeps this Python and its key as before.
    lock.write_text(f"# requires-python: >={sys.version_info[0]}.{sys.version_info[1]}\npytest==1\n")
    assert runnerenv.interpreter(lock.read_bytes()) == (fake_base, sys.version)
    assert runnerenv.key_of(lock.read_bytes(), fake_base) == runnerenv.key_of(b"pytest==1\n", fake_base)


def test_runnerenv_probes_a_real_python_for_its_base_and_version(tmp_path, monkeypatch):
    from ttp import runnerenv
    monkeypatch.setattr(runnerenv, "_found", {})
    base, version, info = runnerenv._probe(sys.executable)
    assert info == tuple(sys.version_info[:3]) and version == sys.version
    assert Path(base).resolve() == Path(runnerenv._base_python()).resolve(), "a venv's python gives its base"
    assert runnerenv._probe(str(tmp_path / "nope")) is None


def _ignored_live_lock(p, repo, missing=False):
    """Point the project's checks.python_lock at a file its code repo git-ignores (as one under the
    installed harness runtime is), so no commit and no fresh worktree ever has it: the live file,
    under the project's root. Written unless `missing` (the missing-everywhere case)."""
    p.set_config("checks.python_lock", "tt-project/harness/pins/python.lock")
    (repo / ".gitignore").write_text("tt-project/\n")
    lock = p.base / "harness" / "pins" / "python.lock"
    if not missing:
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("pytest==8.4.2\n")
    return lock


def test_push_queue_batch_checks_read_a_git_ignored_lock_live_from_the_project_root(env, tmp_path, monkeypatch):
    # A checks.python_lock the checkout ignores is in no commit, so the batch's fresh worktree never
    # has it: the checks' env is pinned from the live file under the project's root, as `ttp checks`.
    from types import SimpleNamespace
    from ttp import batch
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo)
    me = SimpleNamespace(wt=repo, tip="", check_run_dir=str(run), branch="b", p=p)
    got = batch.Batch._check_env(me)
    assert got[runnerenv.LOCK_ENV] == str(lock.resolve()), got.get(runnerenv.LOCK_ENV)
    info = runnerenv.ensure(lock)
    assert got["TTP_CHECKS_PYTHON_ENV"] == info["key"] and info["lock_sha256"] == \
        hashlib.sha256(lock.read_bytes()).hexdigest()
    assert "TTP_CHECKS_PYTHON_LOCK" not in os.environ   # only the checks' env carries it


def test_land_checks_read_a_git_ignored_lock_live_from_the_project_root(env, tmp_path, monkeypatch):
    # `ttp land` replays into a scratch worktree that lacks the ignored lock just the same.
    from ttp import land
    out = tmp_path / "lock-seen"
    land, p, repo, t, head = _land_setup(env, monkeypatch, [f'printf "%s" "$TTP_CHECKS_PYTHON_LOCK" > {out}'])
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo)
    said = []
    assert land.land(p, repo, head, t, said.append) == 0, said
    assert out.read_text() == str(lock.resolve()), out.read_text()
    # the landing's checks really ran in the pinned env of that lock
    assert runnerenv.ensure(lock)["lock_sha256"] == hashlib.sha256(lock.read_bytes()).hexdigest()


def test_ttp_push_from_a_fresh_worktree_reads_a_git_ignored_lock_live_from_the_project_root(env, tmp_path, monkeypatch):
    # `ttp push` run in a task's worktree: the ignored lock is only under the project's root.
    out = tmp_path / "lock-seen"
    p, repo, origin, other = _push_setup(env, monkeypatch, [f'printf "%s" "$TTP_CHECKS_PYTHON_LOCK" > {out}'])
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo)
    _commit(repo, ".gitignore", "tt-project/\n")
    wt = tmp_path / "wt"
    _git_out(repo, "worktree", "add", "-q", "-b", "t1", str(wt))
    _commit(wt, "mine.txt", "mine\n")
    monkeypatch.chdir(wt)
    assert not (wt / "tt-project").exists()
    assert _ttp("push") == 0
    assert out.read_text() == str(lock.resolve()), out.read_text()
    assert _git_out(origin, "rev-parse", "proj") == _git_out(wt, "rev-parse", "HEAD")


def test_post_landing_checks_read_a_git_ignored_lock_live_from_the_project_root(env, tmp_path, monkeypatch):
    # The post-landing driver is a fresh process with no lock of its own: its checks run in the pinned
    # env of the project's checks.python_lock, an ignored one read live from the project's root.
    from ttp import postland
    out = tmp_path / "lock-seen"
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"printf %s \\\"$TTP_CHECKS_PYTHON_LOCK\\\" > {out}; {_PL_PASS}\"")
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, p.root)
    assert postland.tend(p, p.config()).startswith("post-landing checks started")
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert out.read_text() == str(lock.resolve()), out.read_text()


def test_post_landing_checks_whose_ignored_lock_is_missing_everywhere_do_not_run_unpinned(env, tmp_path, monkeypatch):
    from ttp import envfault, postland
    ran = tmp_path / "ran"
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"touch {ran}; {_PL_PASS}\"")
    _fake_base(tmp_path, monkeypatch)
    _ignored_live_lock(p, p.root, missing=True)
    postland.tend(p, p.config())
    said = postland.tend(p, p.config())
    assert f"{pushed[:10]}: not run: " in said and "is ignored by git and missing at" in said, said
    assert not ran.exists()
    assert any(k.startswith("env:python-env:") for k in envfault.open_faults(p)), "no fault kept open"


def test_post_land_checks_fault_a_lock_in_no_commit_under_the_projects_own_lock(env, tmp_path, monkeypatch):
    # A checks.python_lock that is in no commit and not git-ignored: the fault drive records names
    # the project's configured lock, as push.env_wait records it, never the harness's own LOCK. With no
    # file to wait for it closes at once, so the run reports why it did not happen and holds nothing.
    from ttp import envfault, postland
    ran = tmp_path / "ran"
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"touch {ran}; {_PL_PASS}\"")
    p.set_config("checks.python_lock", "pins/not-in-commit.lock")
    seen, record = [], envfault.record
    monkeypatch.setattr(envfault, "record", lambda p, f, *a, **k: seen.append(f) or record(p, f, *a, **k))
    postland.tend(p, p.config())
    postland.tend(p, p.config())
    last = p.db.kv(postland.KEY)["last"]
    assert last["outcome"] == "error" and "is not in commit" in last["why"], last
    assert not ran.exists(), "the checks never ran"
    (fault,) = seen
    assert Path(fault["lock"]) == p.root / "pins/not-in-commit.lock", fault["lock"]
    assert not envfault.open_faults(p) and not p.db.kv(postland.KEY).get("env")


def test_the_fault_of_a_lock_missing_everywhere_stays_open_until_the_file_exists(env, tmp_path, monkeypatch):
    # The fault names the live path the lock is expected at, not the worktree's: a batch worktree's
    # removal or the missing file never clears it, so no batch or landing retries at once and faults again.
    from ttp import envfault
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    _ignored_live_lock(p, repo, missing=True)
    wt = tmp_path / "gone-worktree"
    with pytest.raises(runnerenv.Unavailable) as ex:
        runnerenv.worktree_lock(p.config(), wt, repo)
    f = runnerenv.fault(wt / "tt-project/harness/pins/python.lock", ex.value)
    assert Path(f["lock"]) == repo / "tt-project/harness/pins/python.lock" and f["missing"]
    envfault.record(p, f, None)
    monkeypatch.setattr(runnerenv, "ready", lambda lock: True)
    assert f["sig"] in envfault.recheck(p), "still missing: still open"
    Path(f["lock"]).parent.mkdir(parents=True, exist_ok=True)
    Path(f["lock"]).write_text("pytest==8.4.2\n")
    assert f["sig"] not in envfault.recheck(p), "the file exists and its env is ready: closed"


def test_a_live_ignored_lock_whose_env_cannot_be_made_holds_its_fault_on_that_live_file(env, tmp_path, monkeypatch):
    # The fault is the live file's (its content in the signature), never the worktree's missing path,
    # whose recheck would read as "lock gone" and retry at once: batch, landing and `ttp push` alike.
    from types import SimpleNamespace
    from ttp import batch, envfault, push
    bad = "--no-index\nnosuchpkg==1\n"
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo)
    lock.write_text(bad)
    me = SimpleNamespace(wt=repo, tip="", check_run_dir=str(run), branch="b", p=p)
    with pytest.raises(envfault.Fault) as fe:
        batch.Batch._check_env(me)
    assert Path(fe.value.fault["lock"]).resolve() == lock.resolve(), fe.value.fault["lock"]
    land, p2, repo2, t, head = _land_setup(env, monkeypatch, ["true"])
    lock2 = _ignored_live_lock(p2, repo2)
    lock2.write_text(bad)
    assert land.land(p2, repo2, head, t, [].append) == push.BUSY
    assert runnerenv.fault(lock2, "")["sig"] in envfault.open_faults(p2)
    p3, repo3, origin, other = _push_setup(env, monkeypatch, ["true"])
    lock3 = _ignored_live_lock(p3, repo3)
    lock3.write_text(bad + "# push\n")
    _commit(repo3, ".gitignore", "tt-project/\n")
    wt = tmp_path / "wt"
    _git_out(repo3, "worktree", "add", "-q", "-b", "t1", str(wt))
    _commit(wt, "mine.txt", "mine\n")
    monkeypatch.chdir(wt)
    assert _ttp("push") == push.BUSY
    assert runnerenv.fault(lock3, "")["sig"] in envfault.open_faults(p3)


def test_a_push_batch_split_probe_runs_in_the_pinned_env_of_the_batchs_full_checks(env, tmp_path, monkeypatch):
    # A split probe of a few test ids runs in the env of the batch's full checks (Batch._check_env): the
    # project's lock, here a git-ignored one read live from the project root, never the plugin's default.
    from types import SimpleNamespace
    from ttp import batch
    p, repo, origin, other = _push_setup(env, monkeypatch, [_FLAKY_CHECK, _SECOND_CHECK])
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo)
    tip = _git_out(origin, "rev-parse", "proj")
    _ids_stub(monkeypatch, tip, lambda tree, sel: {_NEW_ID} if (tree / "e3.txt").exists() else set())
    stub, probed = batch._stream, []

    def seen(cmd, cwd, env=None, **kw):
        if (env or {}).get("TTP_PYTEST_SELECT"):
            probed.append(env.get(runnerenv.LOCK_ENV))
        return stub(cmd, cwd, env, **kw)
    monkeypatch.setattr(batch, "_stream", seen)
    rc, m = _run_batch(p, _batch_marker(p, _entries(repo, 4)), monkeypatch)
    assert m["checks"]["id_probes"] == 2 and set(probed) == {str(lock.resolve())}, (probed, m)
    # An env `head`'s own lock edit cannot make: the probe cannot tell, the full checks decide.
    def broken(head=""):
        raise runnerenv.Unavailable("x")
    me = SimpleNamespace(_check_env=broken)
    assert batch.Batch._ids_check(me, "a" * 40, ("pytest", "tail"), [_NEW_ID]) is False


def test_a_checks_python_lock_ignored_and_missing_everywhere_names_what_to_fix(env, tmp_path, monkeypatch):
    # No live file either: the batch's checks and a landing each say the lock is ignored by git and
    # where it is missing, and wait on the host fault rather than run unpinned or fail the change.
    from types import SimpleNamespace
    from ttp import batch, envfault, land, push
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, repo, missing=True)
    me = SimpleNamespace(wt=repo, tip="", check_run_dir=str(run), branch="b", p=p)
    with pytest.raises(envfault.Fault) as fe:
        batch.Batch._check_env(me)
    assert "is ignored by git and missing at" in fe.value.fault["why"]
    land, p2, repo2, t, head = _land_setup(env, monkeypatch, ["true"])
    _ignored_live_lock(p2, repo2, missing=True)
    said = []
    assert land.land(p2, repo2, head, t, said.append) == push.BUSY, said
    assert [m for m in said if "ignored by git and missing at" in m], said
    assert not lock.exists() and "TTP_CHECKS_PYTHON_LOCK" not in os.environ
