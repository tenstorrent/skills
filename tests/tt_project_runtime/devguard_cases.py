# Device-guard area: a worker or coordinator run issues no device reset or power command unless an open machine
# change allows it (devguard.py, template/bin wrappers, runtime/sitecustomize.py, hook.device_reset). Exec'd into
# test_tt_project_runtime.py: make, env and its imports are in scope. Every test runs fake tools from a temp
# folder, asserts the fake (or wrapper) is what resolves, and never reaches a real device tool.


def _guard_root(tmp_path, monkeypatch):
    """A scratch layout like a run's: wrappers first on PATH, fake tools after them, the runtime on
    PYTHONPATH (the daemon sets it for every run), a scratch HOME. Returns (root, run(argv) -> (rc, stdout, stderr))."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from ttp import devguard
    rt = Path(devguard.__file__).resolve().parent.parent
    root = tmp_path / "guard"
    (root / "bin").mkdir(parents=True)
    (root / "fake").mkdir()
    (root / "runtime").symlink_to(rt)
    for name in devguard.WRAPPED:
        shutil.copy(rt.parent / "template" / "bin" / name, root / "bin" / name)
        (root / "fake" / name).write_text(devguard.FAKE)
        for d in ("bin", "fake"):
            (root / d / name).chmod(0o755)
    path = os.pathsep.join([str(root / "bin"), str(root / "fake"), "/usr/bin", "/bin"])
    home = tmp_path / "home"
    e = {"PATH": path, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "GH_CONFIG_DIR": str(home / "gh"),
         "TTP_HOME": os.environ["TTP_HOME"], "TTP_HOST": os.environ["TTP_HOST"], "TTP_PYTHON": sys.executable,
         "PYTHONPATH": str(root / "runtime"), "TTP_RUN_DIR": str(tmp_path / "run")}
    for w in devguard.WRAPPED:
        assert shutil.which(w, path=path) == str(root / "bin" / w)   # the wrapper resolves first, the fake after it
    assert shutil.which("tt-smi", path=str(root / "fake")) == str(root / "fake" / "tt-smi")

    def run(argv, **more):
        r = subprocess.run(argv, env={k: v for k, v in {**e, **more}.items() if v is not None}, capture_output=True,
                           text=True, timeout=60)
        return r.returncode, r.stdout, r.stderr
    return root, run


def _guard_machine(allows=None, hold=False):
    """Machine `testhost` (this host) with an open change that allows `allows`, and a user hold when `hold`."""
    from ttp import fleethold
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    mm.add("testhost", tags="device")
    if allows:
        ml.add_change("testhost", "a recorded step", "true", "demo", expires=time.time() + 600,
                      extra={"allows": list(allows)})
    if hold:
        fleethold.set_hold("testhost", "frozen", "user", "user", {"until": time.time() + 600})


def test_python_child_calling_a_fake_tt_smi_reset_by_absolute_path_is_refused_before_exec(env, tmp_path, monkeypatch):
    """The audit hook in runtime/sitecustomize.py refuses a Popen of a tool named tt-smi in a reset form
    whatever its path: the fake never runs."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    (root / "child.py").write_text("import subprocess, sys\nsubprocess.run([sys.argv[1], *sys.argv[2:]])\n")
    for args in (["-glx_reset"], ["-r", "0"], ["--reset", "0"], ["-r0"]):
        rc, out, err = run(["python3", str(root / "child.py"), str(root / "fake" / "tt-smi"), *args])
        assert "REAL" not in out and rc != 0 and "PermissionError" in err and "device reset" in err, (args, out, err)
    rc, out, err = run(["python3", str(root / "child.py"), str(root / "fake" / "tt-smi"), "-ls"])
    assert rc == 0 and "REAL" in out


def test_python_audit_hook_reads_exec_spawn_and_system_forms(env, tmp_path, monkeypatch):
    """os.execv, os.posix_spawn and os.system reach the same refusal as subprocess."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    tool = str(root / "fake" / "tt-smi")
    for code in (f"import os; os.execv({tool!r}, [{tool!r}, '-glx_reset'])",
                 f"import os; os.posix_spawn({tool!r}, [{tool!r}, '-glx_reset'], os.environ)",
                 f"import os; os.system('{tool} -glx_reset')",
                 f"import subprocess; subprocess.run('{tool} -glx_reset', shell=True)",
                 f"import subprocess; subprocess.run(['sh', '-c', '{tool} -glx_reset'])"):
        rc, out, err = run(["python3", "-c", code])
        assert "REAL" not in out and "PermissionError" in err, (code, out, err)


def test_sudo_ipmitool_raw_through_the_shim_is_refused_with_fake_sudo_and_ipmitool(env, tmp_path, monkeypatch):
    """The sudo wrapper catches the `sudo ipmitool raw` that tt-smi's own reset runs; the fake sudo never runs."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    raw = ["sudo", "ipmitool", "raw", "0x30", "0x8B", "0xF", "0xFF", "0x3", "0xF"]
    rc, out, err = run(raw)
    assert rc == 1 and "REAL" not in out and "device power" in err and "refused" in err
    for argv in (["sudo", "-n", "ipmitool", "power", "cycle"], ["sudo", "env", "X=1", "ipmitool", "chassis", "power", "off"],
                 ["sudo", "tt-smi", "-glx_reset"], ["sudo", "sh", "-c", "ipmitool raw 0x30 0x8B"]):
        rc, out, err = run(argv)
        assert rc == 1 and "REAL" not in out, (argv, out, err)
    for argv in (["sudo", "ipmitool", "sensor", "list"], ["sudo", "ipmitool", "power", "status"], ["sudo", "ls", "/"]):
        rc, out, err = run(argv)
        assert rc == 0 and "REAL" in out, (argv, out, err)


def test_tt_smi_r_0_by_name_is_refused(env, tmp_path, monkeypatch):
    """`tt-smi -r 0` by name stops at the wrapper; bypass spellings stop there too."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    for args in (["-r", "0"], ["-r0"], ["-r", "0,1"], ["--reset"], ["--rese", "0"], ["--r"], ["-glx_reset"],
                 ["-glx_reset_auto"], ["--glx_reset"], ["-ls", "-r", "0"], ["--snapshot", "--reset", "0"]):
        rc, out, err = run(["tt-smi", *args])
        assert rc == 1 and "REAL" not in out and "refused" in err, (args, out, err)


def test_non_reset_tt_smi_form_passes_through_to_the_real_tool(env, tmp_path, monkeypatch):
    """A fake `tt-smi -ls` (and other non-reset forms) runs the next tt-smi on PATH, arguments intact."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    for args in (["-ls"], ["-s"], ["--snapshot"], ["--local"], ["-f", "out.json"]):
        rc, out, err = run(["tt-smi", *args])
        assert rc == 0 and out.strip() == f"REAL {root / 'fake' / 'tt-smi'} {' '.join(args)}", (args, out, err)
    rc, out, err = run(["ipmitool", "-I", "lanplus", "sdr", "list"])
    assert rc == 0 and "REAL" in out
    rc, out, err = run(["tt-device-mcp", "status"])
    assert rc == 0 or "not found" in err   # no fake tt-device-mcp is on PATH: the wrapper says so, never a refusal
    assert "refused" not in err


def test_open_allowing_ledger_entry_lets_a_reset_form_through_on_a_machine_with_no_hold(env, tmp_path, monkeypatch):
    """`--allows reset` (a stored field, not the entry text) lets the reset through; power stays refused;
    a hold on the machine refuses it again."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine(allows=["reset"])
    rc, out, err = run(["tt-smi", "-glx_reset"])
    assert rc == 0 and "REAL" in out
    rc, out, err = run(["python3", "-c", f"import subprocess; subprocess.run(['{root / 'fake' / 'tt-smi'}', '-r', '0'])"])
    assert rc == 0 and "REAL" in out
    rc, out, err = run(["ipmitool", "power", "cycle"])
    assert rc == 1 and "REAL" not in out and "allows power" in err
    from ttp import fleethold
    fleethold.set_hold("testhost", "frozen", "user", "user", {"until": time.time() + 600})
    for argv in (["tt-smi", "-glx_reset"], ["sudo", "tt-smi", "-r", "0"]):
        rc, out, err = run(argv)
        assert rc == 1 and "REAL" not in out and "hold" in err, (argv, out, err)


def test_allow_never_reads_the_entry_text_and_ignores_expired_and_other_machine_entries(env):
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    mm.add("box-a", tags="device")
    mm.add("box-b", tags="device")
    ml.add_change("box-a", "allows reset", "true", "demo", expires=time.time() + 600)   # words only
    assert "allows reset on box-a" not in ml.device_refusal("box-a", "reset") and ml.device_refusal("box-a", "reset")
    ml.add_change("box-b", "x", "true", "demo", expires=time.time() + 600, extra={"allows": ["reset"]})
    assert ml.device_refusal("box-a", "reset") and ml.device_refusal("box-b", "reset") == ""
    assert "allows power" in ml.device_refusal("box-b", "power")
    assert ml.device_refusal("box-b", "reset", now=time.time() + 3600)   # expired


def test_out_of_service_mark_and_pause_refuse_even_with_an_allowing_entry(env):
    from ttp import machine_ledger as ml
    from ttp.db import PAUSED_RESOURCES_KEY
    p = make(env, "alpha")
    _guard_machine(allows=["reset", "power"])
    assert ml.device_refusal("testhost", "reset") == ""
    p.db.set_kv(PAUSED_RESOURCES_KEY, {"testhost": {"reason": "user", "since": time.time(), "by": "user"}})
    assert "paused" in ml.device_refusal("testhost", "reset")
    p.db.set_kv(PAUSED_RESOURCES_KEY, {})
    assert ml.device_refusal("testhost", "power") == ""
    ml.set_outage("testhost", "tray repair", "alpha", "1h")
    assert "tray repair" in ml.device_refusal("testhost", "reset") and "tray repair" in ml.device_refusal("testhost", "power")


def test_machines_change_add_allows_stores_a_validated_field(env, monkeypatch, capsys):
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp.cli import main
    p = make(env, "alpha")
    mm.add("box-a", tags="device")
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    main(["machines", "change", "add", "box-a", "planned reset", "--undo", "true", "--expires", "1h", "--allows", "reset,power"])
    assert sorted(ml.changes()[-1]["allows"]) == ["power", "reset"]
    with pytest.raises(SystemExit):
        main(["machines", "change", "add", "box-a", "x", "--undo", "true", "--expires", "1h", "--allows", "wipe"])
    assert "allows" in capsys.readouterr().err
    assert all(c["what"] != "x" for c in ml.changes())


def test_form_reads_reset_and_power_forms_only():
    from ttp.devguard import form
    assert form("tt-smi", ["-glx_reset"]) == form("/usr/local/bin/tt-smi", ["-r", "0"]) == "reset"
    assert form("tt-smi", ["--reset"]) == form("tt-smi", ["--res"]) == "reset"
    assert form("tt-smi", ["-ls"]) is form("tt-smi", ["--snapshot"]) is form("tt-smi", []) is None
    assert form("ipmitool", ["-I", "lanplus", "-H", "h", "raw", "0x30"]) == "power"
    assert form("ipmitool", ["chassis", "power", "cycle"]) == form("ipmitool", ["power", "off"]) == "power"
    assert form("ipmitool", ["power", "status"]) is form("ipmitool", ["chassis", "power", "status"]) is None
    assert form("ipmitool", ["sdr", "list"]) is form("ipmitool", ["sel", "list"]) is None
    assert form("tt-device-mcp", ["--port", "5", "reset", "box"]) == "reset"
    assert form("tt-device-mcp", ["power-cycle", "box"]) == "power"
    assert form("tt-device-mcp", ["--port", "reset", "status"]) is None   # `reset` is --port's value
    assert form("ls", ["-r"]) is None


def test_hook_refuses_direct_sudo_sh_and_ssh_forms_by_the_machine_they_target(env):
    """hook.device_reset: a command named directly, an absolute path, behind sudo/env, `sh -c`, `ssh <alias>`; an
    ssh target that is not a known machine is refused; an allowed local machine passes."""
    from ttp import hook
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    _guard_machine()
    mm.add("box-b", tags="device")
    for cmd in ("tt-smi -glx_reset", "/usr/local/bin/tt-smi -r 0", "sudo -n tt-smi --reset", "sudo env A=1 ipmitool power cycle",
                "sh -c 'tt-smi -glx_reset'", "bash -lc \"sudo ipmitool raw 0x30 0x8B\"", "ssh box-b tt-smi -glx_reset",
                "ssh -o BatchMode=yes me@box-b 'sudo ipmitool chassis power off'", "ssh unknown-host tt-smi -r 0",
                "echo hi && tt-smi -glx_reset"):
        assert hook.device_reset(cmd), cmd
    for cmd in ("tt-smi -ls", "ssh box-b tt-smi -s", "ipmitool power status", "ls -r", "ssh box-b 'ls -r'"):
        assert hook.device_reset(cmd) is None, cmd
    ml.add_change("box-b", "x", "true", "demo", expires=time.time() + 600, extra={"allows": ["reset"]})
    assert hook.device_reset("ssh box-b tt-smi -glx_reset") is None
    assert hook.device_reset("tt-smi -glx_reset")   # this host still has no allowing entry


def test_bash_pre_tool_use_hook_denies_a_device_reset_command(env, monkeypatch, tmp_path):
    from ttp import hook
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    _guard_machine()
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "sudo tt-smi -glx_reset"}})
    assert out and "device reset" in json.dumps(out)
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "tt-smi -ls"}})
    assert not out


def test_guards_selftest_device_proves_the_refusals_with_fake_tools(env, monkeypatch, capsys):
    from ttp.cli import main
    with pytest.raises(SystemExit) as e:
        main(["guards", "--selftest", "device"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "FAIL" not in out and out.count("ok  ") >= 8


def test_wrapper_files_are_launchers_the_wrapper_finder_skips():
    from pathlib import Path
    from ttp import devguard
    b = Path(devguard.__file__).resolve().parent.parent.parent / "template" / "bin"
    for name in devguard.WRAPPED:
        f = b / name
        assert f.is_file() and os.access(f, os.X_OK) and devguard._is_shim(str(f))
    assert devguard.real_tool_on("tt-smi", str(b)) is None


def test_guard_acts_only_in_a_run_and_an_allowed_reset_covers_the_power_command_it_runs(env, tmp_path, monkeypatch):
    """No TTP_RUN_DIR (the daemon's own commands): wrappers and audit hook pass everything. A tt-smi reset an open
    change allows runs its own `sudo ipmitool raw`, judged as that reset; a hold still refuses it."""
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    assert run(["tt-smi", "-glx_reset"], TTP_RUN_DIR=None)[0] == 0
    child = root / "child.py"
    child.write_text("import subprocess, sys\nsubprocess.run([sys.argv[1], '-glx_reset'])\n")
    assert "REAL" in run(["python3", str(child), str(root / "fake" / "tt-smi")], TTP_RUN_DIR=None)[1]
    (root / "fake" / "tt-smi").write_text('#!/bin/sh\necho "REAL tt-smi $*"\nsudo ipmitool raw 0x30 0x8B 0xF 0xFF 0x3 0xF\n')
    assert "ipmitool raw" not in run(["tt-smi", "-glx_reset"])[1]
    _guard_machine(allows=["reset"])
    rc, out, err = run(["tt-smi", "-glx_reset"])
    assert rc == 0 and "ipmitool raw" in out, (out, err)
    assert "REAL" not in run(["sudo", "ipmitool", "raw", "0x30"])[1]   # no reset ran: still power
    from ttp import fleethold
    fleethold.set_hold("testhost", "frozen", "user", "user", {"until": time.time() + 600})
    rc, out, err = run(["tt-smi", "-glx_reset"])
    assert "REAL" not in out and rc != 0


def test_attached_value_and_remote_bmc_forms_are_read(env, tmp_path, monkeypatch):
    """`tt-smi -r=0` is a reset; `ipmitool -H <bmc> power off` and `bmc reset` are power forms, judged by the
    machine the BMC host names, not the local one."""
    from ttp import devguard
    assert devguard.form("tt-smi", ["-r=0"]) == "reset"
    assert devguard.form("ipmitool", ["-H", "bmc1", "-U", "u", "power", "off"]) == "power"
    assert devguard.form("ipmitool", ["bmc", "reset", "cold"]) == "power"
    assert devguard.form("ipmitool", ["-H", "bmc1", "power", "status"]) is None
    assert devguard.ipmi_host("ipmitool", ["-H", "bmc1", "power", "off"]) == "bmc1" and devguard.ipmi_host("tt-smi", ["-H", "x"]) is None
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine(allows=["power"])
    assert run(["ipmitool", "power", "cycle"])[0] == 0
    rc, out, err = run(["ipmitool", "-H", "elsewhere1", "power", "cycle"])
    assert rc != 0 and "REAL" not in out and "not in `ttp machines list`" in err


def _opener(root):
    """A child that opens a fake device node: DEVICE_DIR (the one constant) is patched to a temp folder."""
    (root / "dev").mkdir()
    (root / "dev" / "0").write_text("")
    from ttp import devguard
    (root / "opener.py").write_text(devguard.OPENER)
    return ["python3", str(root / "opener.py"), str(root / "dev")]


def test_run_opening_a_device_node_on_a_broker_host_is_refused_before_the_open(env, tmp_path, monkeypatch):
    """A run that still carries the device mask (not under `ttp lock` or `ttp devq`) on a `device` machine gets a
    PermissionError that names the broker route and the allow command; the open never happens."""
    from ttp import devq
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    argv = _opener(root)
    rc, out, err = run(argv, **{devq.MASK_RECORD: "1"})
    assert rc != 0 and "REAL" not in out and "PermissionError" in err, (out, err)
    assert "ttp devq" in err and "Slurm" in err and "--allows device" in err, err
    _guard_machine(allows=["reset"])   # a reset allow covers an open only inside an allowed tt-smi reset (devguard.allow_refusal)
    assert run(argv, **{devq.MASK_RECORD: "1"})[0] != 0


def test_device_open_passes_in_a_slurm_allocation_under_a_broker_route_and_with_an_allowing_entry(env, tmp_path, monkeypatch):
    from ttp import devq
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    argv = _opener(root)
    masked = {devq.MASK_RECORD: "1"}
    assert "REAL opened" in run(argv, SLURM_JOB_ID="7", **masked)[1]   # own allocation
    assert "REAL opened" in run(argv)[1]   # `ttp lock` and `ttp devq` strip the mask record from the command's environment
    assert run(argv, **masked)[0] != 0
    _guard_machine(allows=["device"])   # a stored field, never the entry text
    assert "REAL opened" in run(argv, **masked)[1]
    from ttp import fleethold
    fleethold.set_hold("testhost", "frozen", "user", "user", {"until": time.time() + 600})
    rc, out, err = run(argv, **masked)
    assert rc != 0 and "REAL" not in out and "hold" in err, (out, err)


def test_device_guard_leaves_a_non_run_process_and_other_paths_alone(env, tmp_path, monkeypatch):
    """No TTP_RUN_DIR: the open passes. In a run, a path outside the device folder (a prefix lookalike too) passes; a `..` spelling of the device folder is refused."""
    from ttp import devq
    root, run = _guard_root(tmp_path, monkeypatch)
    _guard_machine()
    argv = _opener(root)
    masked = {devq.MASK_RECORD: "1"}
    assert "REAL opened" in run(argv, TTP_RUN_DIR=None, **masked)[1]
    (root / "dev0").mkdir()
    (root / "dev0" / "0").write_text("")
    code = ("import sitecustomize, os, sys\nsitecustomize.DEVICE_DIR = sys.argv[1]\n"
            "open(sys.argv[1] + '0/0').read()\nos.close(os.open('/', os.O_RDONLY))\nprint('REAL ok')\n")
    assert "REAL ok" in run(["python3", "-c", code, str(root / "dev")], **masked)[1]
    spelled = ("import sitecustomize, sys\nsitecustomize.DEVICE_DIR = sys.argv[1]\n"
               "open(sys.argv[1] + '/../dev/0').read()\nprint('REAL opened')\n")
    rc, out, err = run(["python3", "-c", spelled, str(root / "dev")], **masked)
    assert rc != 0 and "REAL" not in out and "PermissionError" in err
    doubled = spelled.replace("open(sys.argv[1] + '/../dev/0')", "open('/' + sys.argv[1] + '/0')")   # `//path` opens the same node
    rc, out, err = run(["python3", "-c", doubled, str(root / "dev")], **masked)
    assert rc != 0 and "REAL" not in out and "PermissionError" in err


def test_device_open_refusal_is_none_off_a_broker_host_and_fails_closed_on_a_broken_ledger(env, monkeypatch):
    from ttp import devguard, devq
    from ttp import machines as mm
    monkeypatch.setenv(devq.MASK_RECORD, "1")
    mm.add("testhost")   # this machine, not tagged `device`
    assert devguard.open_refusal("/dev/tenstorrent/0") is None
    mm.add("testhost", tags="device")
    assert "broker" in devguard.open_refusal("/dev/tenstorrent/0")
    monkeypatch.delenv(devq.MASK_RECORD)
    assert devguard.open_refusal("/dev/tenstorrent/0") is None
    monkeypatch.setenv(devq.MASK_RECORD, "1")
    monkeypatch.setattr(devguard, "allow_refusal", lambda *a: (_ for _ in ()).throw(OSError("x")))
    assert "could not be read" in devguard.open_refusal("/dev/tenstorrent/0")


def test_device_allows_value_is_valid_and_the_device_folder_is_one_module_constant(env):
    from pathlib import Path
    from ttp import devguard
    from ttp import machine_ledger as ml
    assert "device" in ml.ALLOWS
    src = (Path(devguard.__file__).resolve().parent.parent / "sitecustomize.py").read_text()
    assert src.count('"/dev/tenstorrent"') == 1 and "DEVICE_DIR" in src
    from ttp import machines
    assert len(machines.DEVICE_NODES) == 1
    assert [f'DEVICE_DIR = "{machines.DEVICE_NODES[0]}"'] == [l.split("   #")[0] for l in src.splitlines() if l.startswith("DEVICE_DIR")]
