# A mini-swe-agent bench cell's commands, ended whole on a timeout (cellprocs.py), run by
# tests/test_tt_project_runtime.py in its own namespace (see _include_cases there).
# A stand-in for mini-swe-agent's local environment; real processes, never systemd, crontab or power.
from __future__ import annotations

_FAKE_MINI = '''import os, signal, subprocess

class _Config:
    def __init__(self, timeout=30):
        self.timeout, self.env, self.cwd = timeout, {}, ""

class LocalEnvironment:
    def __init__(self, **kw):
        self.config = _Config(**kw)

    def execute(self, action, cwd="", *, timeout=None):
        try:
            r = _run(action["command"], cwd or os.getcwd(), dict(os.environ) | self.config.env, timeout or self.config.timeout)
            return {"output": r.stdout, "returncode": r.returncode}
        except Exception as e:
            return {"output": "", "returncode": -1, "extra": {"exception_type": type(e).__name__}}

def _run(command, cwd, env, timeout):   # mini-swe-agent's: a timeout kills the command's group only
    p = subprocess.Popen(command, shell=True, text=True, cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out, _ = p.communicate()
        raise subprocess.TimeoutExpired(command, timeout, output=out)
    return subprocess.CompletedProcess(command, p.returncode, stdout=out)
'''

_AGENT = '''import json, os, sys
import cellprocs
env, d = cellprocs.CellEnvironment(timeout=2), sys.argv[1]
seen = {"path": os.environ.get("PYTHONPATH", "")}
# an earlier command that ended in time leaves a background process: kept, as before
seen["kept"] = env.execute({"command": f"setsid sleep 300 >/dev/null 2>&1 & echo $! > {d}/kept"})["returncode"]
# a command that starts a chain of new sessions, each starting the next, and outlives its timeout
seen["timed_out"] = env.execute({"command": f"setsid sh {d}/chain.sh 0 & sleep 300"}).get("extra")
seen["after"] = env.execute({"command": "echo still works"})["output"].strip()
print(json.dumps(seen))
'''


def _cell_proc_alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux /proc only")
def test_a_mini_cell_command_that_times_out_ends_what_it_started_in_new_sessions(tmp_path):
    from ttp import benchrun
    import signal
    run = tmp_path / "run"
    run.mkdir()
    arm = {"harness": "mini", "model": "org/m", "harness_install": {"bin": str(tmp_path / "mini")}}
    benchrun.harness_files(run, arm, arm["harness_install"], None, 900)
    assert "environment_class: cellprocs.CellEnvironment" in (run / "mini.yaml").read_text()
    assert f"export PYTHONPATH={run}" in (run / "harness.sh").read_text()
    fake = tmp_path / "fake" / "minisweagent" / "environments"
    fake.mkdir(parents=True)
    for f in (fake.parent / "__init__.py", fake / "__init__.py"):
        f.write_text("")
    (fake / "local.py").write_text(_FAKE_MINI)
    (tmp_path / "agent.py").write_text(_AGENT)
    # each link writes its pid, starts the next in a session of its own (at most 30), then waits
    (tmp_path / "chain.sh").write_text('echo $$ >> "$(dirname "$0")/chain"\n'
                                       '[ "$1" -lt 30 ] && setsid sh "$0" $(($1 + 1)) >/dev/null 2>&1 &\nexec sleep 300\n')
    env = {**os.environ, "PYTHONPATH": f"{run}{os.pathsep}{tmp_path / 'fake'}"}
    try:
        r = subprocess.run([sys.executable, str(tmp_path / "agent.py"), str(tmp_path)], capture_output=True,
                           text=True, timeout=60, env=env)
        assert r.returncode == 0, r.stderr
        seen = json.loads(r.stdout.splitlines()[-1])
        assert seen["timed_out"] == {"exception_type": "TimeoutExpired"} and seen["after"] == "still works"
        assert str(run) not in seen["path"], "the agent's commands do not inherit the harness folder"
        chain = [int(x) for x in (tmp_path / "chain").read_text().split()]
        assert len(chain) > 1 and not [p for p in chain if _cell_proc_alive(p)], "every link of the chain is gone"
        assert _cell_proc_alive(int((tmp_path / "kept").read_text())), "a command that ended in time: its background kept"
    finally:
        for f in ("chain", "kept"):
            for pid in ((tmp_path / f).read_text().split() if (tmp_path / f).exists() else ()):
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
