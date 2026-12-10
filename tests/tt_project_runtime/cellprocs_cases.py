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


def test_a_timeout_returns_once_every_process_it_killed_has_exited_or_its_wait_is_over(monkeypatch):
    from ttp import cellprocs
    import types
    # a process tree under this process (1) on a test clock: 50 ran before the command and starts a child every
    # scan; 70 ended and is not this process's to collect; 100 is the command's and forks 101 between the scan
    # that finds it and its kill; a killed process stays runnable for 100 scans (a loaded host); 101's child 102
    # moves to this process as 101 exits, missed by the scan that sees 101 ended
    state, parent, killed, clock = {50: "S", 70: "Z", 100: "S"}, {50: 1, 70: 1, 100: 1}, [], [0.0]
    dying, moving, forks = {}, {}, iter(range(1000, 10**6))

    def scan(root, prune=()):
        parent.update(moving)
        moving.clear()
        kid = next(forks)
        state[kid], parent[kid] = "S", 50
        for pid in list(dying):
            dying[pid] -= 1
            if dying[pid] <= 0:
                state[pid], _ = "Z", dying.pop(pid)
                moving.update({c: 1 for c, p in parent.items() if p == pid})   # its children move to 1
                if pid == 101:
                    state[102], moving[102] = "S", 1
        out, todo = set(), [root]
        while todo:
            kids = {c for c, p in parent.items() if p == todo[-1] and c not in moving}
            todo.pop()
            out |= kids
            todo += [c for c in kids if c not in prune]
        return out

    def kill(pid, _sig):
        killed.append(pid)
        if pid == 100 and 101 not in state:
            state[101], parent[101] = "S", 100
        dying.setdefault(pid, 100 if pid != 200 else float("inf"))

    def waitpid(pid, _flags):
        if state.get(pid) != "Z" or pid == 70:
            raise ChildProcessError(pid)
        del state[pid], parent[pid]

    def sleep(s):
        clock[0] += s

    monkeypatch.setattr(cellprocs, "descendants", scan)
    monkeypatch.setattr(cellprocs, "_state_letter", lambda pid: state.get(pid, "X"))
    monkeypatch.setattr(cellprocs, "os", types.SimpleNamespace(getpid=lambda: 1, kill=kill, waitpid=waitpid,
                                                               WNOHANG=os.WNOHANG))
    monkeypatch.setattr(cellprocs, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    cellprocs.end_new({50})
    assert not {100, 101, 102} & set(state) and set(killed) == {100, 101, 102}, \
        "it returns only once what it killed has exited, and reaps it; what 50 started stays"
    assert clock[0] < cellprocs.SWEEP_S, "a process it cannot collect, or one 50 starts, never holds it"
    # one that never exits (stuck in the kernel) holds it only until its wait is over
    state[200], parent[200], start = "S", 1, clock[0]
    cellprocs.end_new({50})
    assert state[200] == "S" and cellprocs.SWEEP_S <= clock[0] - start < cellprocs.SWEEP_S + 1
    # reap only: no kill, no wait
    state[300], parent[300], killed[:] = "S", 1, []
    cellprocs.end_new(set(), 0)
    assert not killed


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux /proc only")
def test_a_process_tree_scan_does_not_look_below_the_processes_it_skips():
    from ttp import cellprocs
    import time
    sh, kids = subprocess.Popen(["sh", "-c", "sleep 300 & wait"]), set()
    try:
        deadline = time.monotonic() + 30
        while not kids and time.monotonic() < deadline:   # until sh has started its sleep
            kids = cellprocs.descendants(sh.pid)
            time.sleep(0.01)
        assert kids and kids <= cellprocs.descendants(os.getpid())
        pruned = cellprocs.descendants(os.getpid(), {sh.pid})
        assert sh.pid in pruned and not kids & pruned
    finally:
        for pid in kids | {sh.pid}:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        sh.wait()
