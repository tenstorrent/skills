# The ssh access bridge (`ttp bridge`, bridge.py), of tests/test_tt_project_runtime.py, which runs this file
# in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
# No test reaches the network or starts a service.
from __future__ import annotations


def _bridge_cfg(**box):
    b = {"login": {"agent": "~/agents/login.sock", "identity": "~/keys/login.pub"},
         "agents": {"auto": {"agent": "env", "forward": [
             {"name": "build-a", "aliases": ["ba"], "target": "build-a.example.com", "port": 2301, "user": "builder"},
             {"name": "build-b", "target": "10.0.0.2", "port": 2302, "adopt": True, "host_key_alias": "build-b"}]},
             "git": {"agent": "~/agents/with space/git.sock", "direct": [{"name": "git.example.com", "user": "git"}]}}}
    b.update(box)
    from ttp import bridge
    return bridge.parse({"boxes": {"box-1": b}})


def test_bridge_config_parses_hosts_ports_and_agents():
    cfg = _bridge_cfg()
    assert cfg["socket_dir"] == "~/.ssh/tt-agent"
    a = cfg["boxes"]["box-1"]["agents"]
    assert [h["port"] for h in a["auto"]["forward"]] == [2301, 2302]
    assert a["auto"]["forward"][0]["host_key_alias"] == "build-a.example.com"   # defaults to the target
    assert a["auto"]["forward"][1]["adopt"] is True
    assert a["git"]["direct"] == [{"name": "git.example.com", "aliases": [], "user": "git",
                                     "target": "", "host_key_alias": ""}]


def test_bridge_direct_host_may_name_its_address_and_known_host_key():
    # cells: direct-hostname
    # a lab host whose older config entry elsewhere names a stale known-hosts alias: the block's own
    # HostName and HostKeyAlias come first, so they win
    import pytest
    from ttp import bridge
    cfg = _bridge_cfg(agents={"auto": {"agent": "env", "direct": [
        {"name": "peer", "aliases": ["peer-long"], "target": "10.0.0.9", "host_key_alias": "10.0.0.9", "user": "u"}]}})
    block = bridge.render_block(cfg, "box-1")
    host = block[block.index("Host peer peer-long"):]
    assert "  HostName 10.0.0.9\n  HostKeyAlias 10.0.0.9\n  User u" in host
    with pytest.raises(bridge.BadConfig):
        bridge.parse({"boxes": {"b": {"agents": {"a": {"agent": "env", "direct": [{"name": "h", "target": "-oX"}]}}}}})


def test_bridge_forwarded_host_turns_off_an_older_proxy_and_only_that():
    # cells: proxy-none
    # an older entry further down (a dead route's proxy, IdentitiesOnly with its own key file) must not take
    # over a name the bridge forwards; `ProxyCommand none` is the one proxy line the block may hold
    import pytest
    from ttp import bridge
    block = bridge.render_block(_bridge_cfg(), "box-1")
    fwd = block[block.index("Host build-a"):block.index("Host build-b")]
    assert "  ProxyCommand none\n  IdentitiesOnly no\n" in fwd
    for bad in ("  ProxyCommand nc %h %p", "  ProxyCommand none extra", "  ProxyJump none"):
        with pytest.raises(bridge.BadConfig):
            bridge.check_block(block.replace("Match all", bad + "\nMatch all"))


def test_bridge_hold_check_keeps_a_held_host_refused():
    # cells: hold-check
    # with a box's hold check set, the proxy goes off only for a forwarded name the check does not hold, so a
    # hold's refusing proxy further down still applies to a held name
    import pytest
    from ttp import bridge
    cfg = _bridge_cfg()
    cfg["boxes"]["box-1"]["hold_check"] = "/opt/hold/ssh-hold-match"
    block = bridge.render_block(cfg, "box-1")
    fwd = block[block.index("Host build-a"):block.index("Host build-b")]
    assert "ProxyCommand" not in fwd
    tail = block[block.index("Match originalhost"):]
    assert tail.startswith('Match originalhost build-a,') and \
        'exec "sh -c \'/opt/hold/ssh-hold-match %n %h; [ $? -eq 1 ]\'"\n  ProxyCommand none\n' in tail
    for bad in ("relative/hold", "/opt/x; rm", '/opt/"x"'):
        with pytest.raises(bridge.BadConfig):
            bridge.parse({"boxes": {"b": {"hold_check": bad, "agents": {"a": {"agent": "env",
                          "forward": [{"name": "h", "target": "h.example.com", "port": 2301}]}}}}})


def test_bridge_target_is_a_plain_host_name():
    # cells: percent-target, equals-target
    from ttp import bridge
    for bad in ("h%vpn0", "a=b"):
        with pytest.raises(bridge.BadConfig, match="target"):
            box = {"login": {}, "agents": {"a": {"agent": "env", "forward": [{"name": "h", "target": bad, "port": 2301}]}}}
            bridge.parse({"boxes": {"b": box}})
    ok = {"login": {}, "agents": {"a": {"agent": "env", "forward": [{"name": "h", "target": "h.example.com", "port": 2301}]}}}
    assert bridge.parse({"boxes": {"b": ok}})["boxes"]["b"]["agents"]["a"]["forward"][0]["target"] == "h.example.com"


def test_bridge_config_refuses_unsafe_or_ambiguous_entries():
    import pytest
    from ttp import bridge
    host = {"name": "h", "target": "h.example.com", "port": 2301}
    bad = [
        {"boxes": {"-oProxyCommand=x": {"agents": {"a": {"agent": "env", "forward": [host]}}}}},   # option as a box
        {"boxes": {"b": {"login": {"identity": "~/keys/login"}, "agents": {"a": {"agent": "env", "forward": [host]}}}}},
        {"boxes": {"b": {"agents": {"a": {"agent": "env", "forward": [{**host, "port": 22}]}}}}},       # privileged port
        {"boxes": {"b": {"agents": {"a": {"agent": "env", "forward": [{**host, "target": "h.example.com:443"}]}}}}},
        {"boxes": {"b": {"agents": {"a": {"agent": "env", "forward": [host, {**host, "name": "h2"}]}}}}},   # port twice
        {"boxes": {"b": {"agents": {"a": {"agent": "env", "forward": [host, {**host, "port": 2302}]}}}}},   # name twice
        {"boxes": {"b": {"agents": {"a": {"agent": "env"}}}}},                                             # no hosts
        {"socket_dir": "/tmp/x", "boxes": {"b": {"agents": {"a": {"agent": "env", "forward": [host]}}}}},
    ]
    for data in bad:
        with pytest.raises(bridge.BadConfig):
            bridge.parse(data)


def test_bridge_session_forwards_one_agent_and_only_ssh_ports_on_its_own_connection(tmp_path, monkeypatch):
    from ttp import bridge
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _bridge_cfg()
    argv = bridge.ssh_argv(cfg, "box-1", "auto", ssh="ssh")
    line = " ".join(argv)
    assert "ControlMaster=no" in line and "ControlPath=none" in line and "ExitOnForwardFailure=yes" in line
    # 'env': the service's own SSH_AUTH_SOCK, under a name ssh's IdentityAgent does not overwrite
    assert argv[:2] == ["/bin/sh", "-c"] and 'TTP_BRIDGE_AGENT="$SSH_AUTH_SOCK"' in argv[2] and argv[4] == "ssh"
    assert "ForwardAgent=${TTP_BRIDGE_AGENT}" in argv and "ForwardAgent=yes" not in argv
    assert argv[argv.index("-R") + 1].endswith("bridge-relay/box-1.auto/build-a.sock")   # a name: the relay carries it
    assert argv.count("-R") == 1   # the adopted port is someone else's forward
    assert "-D" not in argv and "-L" not in argv and "ProxyJump" not in line   # no route for other traffic
    assert f"IdentityFile={tmp_path}/keys/login.pub" in argv and "IdentitiesOnly=yes" in argv
    assert argv[-2] == "box-1"
    remote = argv[-1]
    assert 'ln -sfn "$SSH_AUTH_SOCK" "$HOME/.ssh/tt-agent/auto.sock"' in remote
    assert 'while [ -S "$SSH_AUTH_SOCK" ]' in remote and "exit 3" in remote
    git = bridge.ssh_argv(cfg, "box-1", "git", ssh="ssh")
    assert f'ForwardAgent="{tmp_path}/agents/with space/git.sock"' in git and "-R" not in git


def test_bridge_box_block_names_agent_links_and_no_key_file():
    from ttp import bridge
    block = bridge.render_block(_bridge_cfg(), "box-1")
    assert block.startswith(bridge.BEGIN) and block.rstrip().endswith(bridge.END)
    assert "Host build-a ba\n  HostName 127.0.0.1\n  Port 2301\n  HostKeyAlias build-a.example.com" in block
    assert "Host build-b\n  HostName 127.0.0.1\n  Port 2302" in block
    assert block.count("IdentityAgent ~/.ssh/tt-agent/auto.sock") == 2
    assert "Host git.example.com\n  IdentityAgent ~/.ssh/tt-agent/git.sock\n  User git" in block
    assert "\nMatch all\n" in block   # what follows the block is not scoped to its last Host
    assert "IdentityFile" not in block and "ForwardAgent" not in block and "ProxyJump" not in block
    assert [ln for ln in block.splitlines() if "Proxy" in ln] == ["  ProxyCommand none"] * 2   # off, never a proxy


def test_bridge_block_check_refuses_key_files_key_text_and_proxies():
    import pytest
    from ttp import bridge
    for bad in ("Host x\n  IdentityFile ~/.ssh/id_ed25519\n", "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----\n",
                "Host x\n  ProxyJump ws\n", "Host x\n  DynamicForward 1080\n", "Host x\n  ForwardAgent yes\n"):
        with pytest.raises(bridge.BadConfig):
            bridge.check_block(bridge.BEGIN + "\n" + bad + bridge.END + "\n")


def test_bridge_merge_puts_block_first_replaces_an_old_one_and_keeps_the_rest():
    from ttp import bridge
    block = bridge.render_block(_bridge_cfg(), "box-1")
    old = "Include other/config\nHost legacy\n  HostName 127.0.0.1\n  Port 2301\n"
    new = bridge.merge(old, block)
    assert new.startswith(block) and new.endswith(old)
    assert bridge.merge(new, block) == new   # idempotent
    stale = "Host first\n  User a\n\n" + bridge.BEGIN + "\nHost gone\n" + bridge.END + "\nHost last\n"
    again = bridge.merge(stale, block)
    assert "Host gone" not in again and again.count(bridge.BEGIN) == 1
    assert again.startswith(block) and "Host first\n  User a\n" in again and again.endswith("Host last\n")
    assert bridge.strip(again) == "Host first\n  User a\n\nHost last\n"
    assert bridge.merge("", block) == block


def test_bridge_probe_reads_agents_ports_and_stray_files():
    from ttp import bridge
    p = bridge.parse_probe("block yes\nagent auto up 1\nagent git down 0\nup 2301\ndown 2302\n"
                           "file sock auto.sock\nfile other id_ed25519\n")
    assert p == {"block": True, "agents": {"auto": {"up": True, "dead": False, "keys": 1},
                                           "git": {"up": False, "dead": False, "keys": 0}},
                 "ports": {2301: True, 2302: False}, "port_state": {2301: "up", 2302: "down"},
                 "other_files": ["id_ed25519"]}
    script = bridge.probe_script(_bridge_cfg(), "box-1")
    assert script.startswith("bash -c ") and "/dev/tcp/127.0.0.1/$1" in script and "ssh-add -l" in script
    assert "read -r -t $2 -n 255" in script and "SSH-2.0-?*" in script and "\nwait\n" in script
    assert bridge.parse_probe("up 2301\ndown 2302\nnone 2303\n")["ports"] == {2301: True, 2302: False, 2303: False}


def test_bridge_status_probe_leaves_banners_unknown_without_timeout(tmp_path):
    # cells: no-timeout-tool-banner-unknown
    import shlex
    import shutil
    import subprocess
    from ttp import bridge
    bash = shutil.which("bash")
    assert bash
    empty = tmp_path / "bin"
    empty.mkdir()
    script = shlex.split(bridge.probe_script(_bridge_cfg(), "box-1"))[2]
    r = subprocess.run([bash, "-c", script], env={"PATH": str(empty), "HOME": str(tmp_path)},
                       capture_output=True, timeout=2)
    assert r.returncode == 0 and b"agent auto down 0" in r.stdout
    assert not any(ln.startswith((b"up ", b"down ", b"none ")) for ln in r.stdout.splitlines())
    tool = empty / "timeout"
    tool.write_text("#!/bin/sh\nprintf 'SSH-2.0-OpenSSH\\r\\n\\n'\n")
    tool.chmod(0o755)
    r = subprocess.run([bash, "-c", script], env={"PATH": str(empty), "HOME": str(tmp_path)},
                       capture_output=True, timeout=2)
    assert r.returncode == 0
    assert {ln for ln in r.stdout.splitlines() if ln.startswith(b"up ")} == {b"up 2301", b"up 2302"}


def test_bridge_banner_read_executes_real_bash_against_stub_input():
    # cells: valid-banner, fragmented-banner, non-banner, eof, read-timeout
    import shutil
    import subprocess
    from ttp import bridge
    assert shutil.which("bash")
    command = "exec 3<&0; " + bridge.BANNER_READ
    for payload in (b"SSH-2.0-OpenSSH\r\n", b"SSH-1.99-OpenSSH\r\n", b"SSH-2.0-\n", b"not ssh\n", b""):
        r = subprocess.run(["bash", "-c", command, "_", "2301", "0.05"], input=payload, capture_output=True, timeout=2)
        valid = payload.startswith((b"SSH-2.0-", b"SSH-1.99-")) and payload != b"SSH-2.0-\n"
        assert (r.returncode, r.stdout) == ((0, payload.rstrip(b"\n")) if valid else (1, b""))
    r = subprocess.run(["sh", "-c", "{ printf 'SSH-2.'; printf '0-OpenSSH\\r\\n'; } | bash -c " +
                       repr("exec 3<&0; " + bridge.BANNER_READ) + " _ 2301 1"], capture_output=True, timeout=2)
    assert r.returncode == 0 and r.stdout == b"SSH-2.0-OpenSSH\r"
    for payload in (b"", b"SSH-2.0-OpenSSH"):
        p = subprocess.Popen(["bash", "-c", command, "_", "2301", "0.05"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        p.stdin.write(payload)
        p.stdin.flush()
        assert p.wait(timeout=2) == 1 and p.stdout.read() == b""   # silence or a partial banner hits the deadline
        p.stdin.close()


def test_bridge_hold_check_lifts_the_refusing_proxy_only_on_a_clear_not_held(tmp_path):
    # cells: hold-check-fail-closed
    # ssh itself reads the block (ssh -G, no connection, a scratch home and config): exit 1 lifts the older
    # entry's refusing proxy; exit 0 (held), a failing check and a missing one all keep it
    import shutil
    import subprocess
    import pytest
    from ttp import bridge
    # the one test that needs the real client: `ssh -G -F <scratch config>` reads no other config and connects nowhere
    import conftest
    ssh = conftest.real_ssh(os.environ.get("PATH", ""))
    if not ssh:
        pytest.skip("no ssh client")
    home = tmp_path / "h"
    home.mkdir()
    check = tmp_path / "hold-check"
    cfg = _bridge_cfg()
    cfg["boxes"]["box-1"]["hold_check"] = str(check)
    conf = tmp_path / "config"
    conf.write_text(bridge.render_block(cfg, "box-1") + "\nHost build-a\n  ProxyCommand false held\n")
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHELL": "/bin/sh"}

    def proxy() -> str:
        r = subprocess.run([ssh, "-G", "-F", str(conf), "build-a"], capture_output=True, text=True, env=env, timeout=30)
        assert r.returncode == 0, r.stderr
        return next((ln.split(None, 1)[1] for ln in r.stdout.splitlines() if ln.startswith("proxycommand ")), "")

    for rc, held in ((1, False), (0, True), (2, True), (None, True)):
        if rc is None:
            check.unlink()
        else:
            check.write_text(f"#!/bin/sh\nexit {rc}\n")
            check.chmod(0o755)
        assert (proxy() == "false held") is held, rc


def test_bridge_example_config_parses_with_placeholder_hosts_only():
    import json
    from ttp import bridge
    path = pathlib.Path(__file__).resolve().parents[1] / "plugins" / "tt-project" / "docs" / "access-bridge.example.json"
    cfg = bridge.parse(json.loads(path.read_text()))
    for box in cfg["boxes"]:
        bridge.render_block(cfg, box)
        for h in [h for a in cfg["boxes"][box]["agents"].values() for h in a["forward"]]:
            assert h["target"].endswith(".example.com") or h["target"].startswith("192.0.2.")


def test_bridge_service_runs_the_session_and_restarts_it(tmp_path, monkeypatch):
    from ttp import bridge
    monkeypatch.setenv("HOME", str(tmp_path))
    argv = bridge.ssh_argv(_bridge_cfg(), "box-1", "auto", ssh="ssh")
    pl = bridge.launchd_plist("box-1", "auto", argv)
    assert pl["Label"] == "com.tt-project.bridge.box-1.auto" and pl["KeepAlive"] and pl["ProgramArguments"] == argv
    unit = bridge.systemd_unit("box-1", "auto", argv)
    assert "Restart=always" in unit and "$$SSH_AUTH_SOCK" in unit   # systemd would expand a bare $VAR


def test_bridge_interface_hosts_go_through_the_relay_socket(tmp_path, monkeypatch):
    from ttp import bridge, tunnel
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    cfg = _bridge_cfg()
    cfg["boxes"]["box-1"]["agents"]["auto"]["forward"][0]["interface"] = "vpn0"
    argv = bridge.ssh_argv(cfg, "box-1", "auto", ssh="ssh")
    sock = tmp_path / "bridge-relay" / "box-1.auto" / "build-a.sock"
    assert argv[argv.index("-R") + 1] == f"127.0.0.1:2301:{sock}"
    svc = bridge.service_argv(cfg, "box-1", "auto", ssh="ssh")
    assert svc[:4] == ["/bin/sh", "-c", tunnel.SPREAD_SH, str(tmp_path / "bridge-box-1-auto.start")]   # the start delay
    assert svc[5:12] == [str(tmp_path / "bridge_relay.py"), "--tag", "box-1/auto", "--link", bridge.link(cfg, "auto"),
                        str(sock.parent), "build-a=build-a.example.com%vpn0"]
    assert svc[svc.index("--") + 1:] == argv
    plain = bridge.service_argv(_bridge_cfg(), "box-1", "auto", ssh="ssh")   # a name with no interface: carried too
    assert plain[5:11] == [str(tmp_path / "bridge_relay.py"), "--tag", "box-1/auto", "--link", bridge.link(cfg, "auto"),
                           str(sock.parent)]
    assert plain[11:13] == ["build-a=build-a.example.com", "--"] and plain[13] == "/bin/sh"
    assert plain[11:13] == ["build-a=build-a.example.com", "--"] and plain[13] == "/bin/sh"


def test_bridge_named_targets_go_through_the_relay_and_literals_stay_raw(tmp_path, monkeypatch):
    # cells: named-target, ip-literal, localhost, no-spec-for-literals
    from ttp import bridge
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "named", "target": "h1.example.com", "port": 2301},
        {"name": "literal", "target": "192.0.2.10", "port": 2302},
        {"name": "local", "target": "localhost", "port": 2303}]}}}}})
    argv = bridge.ssh_argv(cfg, "box-1", "auto", ssh="ssh")
    want = [f"127.0.0.1:{p}:{d}" for p, d in [(2301, f"{tmp_path}/bridge-relay/box-1.auto/named.sock"),
                                               (2302, "192.0.2.10:22"), (2303, "localhost:22")]]
    rs = [i + 1 for i, a in enumerate(argv) if a == "-R"]
    assert [argv[i] for i in rs] == want   # a name goes to the relay socket; a literal stays raw
    svc = bridge.service_argv(cfg, "box-1", "auto", ssh="ssh")
    specs = svc[svc.index(str(tmp_path / "bridge-relay" / "box-1.auto")) + 1:svc.index("--")]
    assert specs == ["named=h1.example.com"]   # the named target's spec carries no interface



def test_kept_ssh_services_wait_a_random_start_delay_but_not_on_the_start_that_installs_them(tmp_path, monkeypatch):
    # cells: spread-wait, spread-first-start, spread-bound, spread-env-agent, spread-own-connection
    import plistlib
    from ttp import bridge, hoststate, tunnel
    monkeypatch.delenv("TTP_TEST_NO_BRIDGE_REFRESH", raising=False)
    for mod in (bridge, tunnel):
        monkeypatch.setattr(mod, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "sleep").write_text('#!/bin/sh\nprintf "slept %s\\n" "$1"\n')
    (fake / "ssh").write_text(f'#!/bin/sh\nprintf "%s\\0" "${bridge.ENV_AGENT}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    path = {"PATH": f"{fake}:{os.environ['PATH']}"}
    # The plist and the unit both carry the wait; the unit's escaping reads back as the same argv.
    cfg = _bridge_cfg()
    svc = bridge.service_argv(cfg, "box-1", "auto", platform="linux")
    marker = bridge.bridge_marker("box-1", "auto")
    assert svc[:4] == ["/bin/sh", "-c", tunnel.SPREAD_SH, str(marker)] and "/dev/urandom" in tunnel.SPREAD_SH
    assert bridge.launchd_plist("box-1", "auto", svc)["ProgramArguments"] == svc
    (tmp_path / "units").mkdir()
    bridge.service_file("box-1", "auto", "linux").write_text(bridge.systemd_unit("box-1", "auto", svc))
    assert bridge.installed_argv("box-1", "auto", "linux") == svc
    # Its ssh keeps its own connection, and the session after the relay's "--" is the same argv as before.
    assert svc[svc.index("--") + 1:] == bridge.ssh_argv(cfg, "box-1", "auto")
    assert "ControlMaster=no" in svc and "ControlPath=none" in svc
    # A restart without the marker sleeps 0..RECONNECT_SPREAD_S s, then execs the command.
    runs = [subprocess.run(tunnel.spread(["echo", "ran"], marker), env=path, capture_output=True, text=True,
                           timeout=30).stdout.split("\n") for _ in range(40)]
    waits = [int(r[0].split()[1]) for r in runs]
    assert all(r[0].startswith("slept ") and r[1] == "ran" for r in runs), runs[:2]
    assert all(0 <= w <= tunnel.RECONNECT_SPREAD_S for w in waits) and len(set(waits)) > 1, waits
    # The start an install or restart means skips it once, using up the marker.
    tunnel.skip_next_wait(svc)
    assert marker.is_file()
    r = subprocess.run(tunnel.spread(["echo", "ran"], marker), env=path, capture_output=True, text=True, timeout=30)
    assert r.stdout == "ran\n" and not marker.exists()
    # The env-agent form inside it still execs ssh with the same argv (the agent under its own name).
    ssh = bridge.ssh_argv(cfg, "box-1", "auto", ssh=str(fake / "ssh"))
    assert ssh[:2] == ["/bin/sh", "-c"]
    marker.touch()
    r = subprocess.run(tunnel.spread(ssh, marker), env={**path, "SSH_AUTH_SOCK": "/agents/env.sock"},
                       capture_output=True, text=True, timeout=30)
    assert r.stdout.split("\0")[:-1] == ["/agents/env.sock", *ssh[5:]], r
    # bridge start (Linux): enabled, then one restart (which also starts a stopped unit) with the marker there.
    seen = []
    monkeypatch.setattr(bridge, "_run", lambda argv, *a, **k: seen.append((argv[2], marker.is_file()))
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    assert not marker.exists()
    bridge.start("box-1", "auto", svc, "linux")
    assert seen[1:] == [("enable", False), ("restart", True)], seen
    # A kept tunnel: installed with the wait, its first start (and a restart) prompt, its ssh on its own connection.
    calls = []
    monkeypatch.setattr(tunnel, "_run", lambda *argv: calls.append((argv, tunnel.tunnel_marker("demo").is_file()))
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    assert tunnel.keep("demo", "box", 18700, lambda port: port, "linux")[0] == 18800
    have = tunnel.installed("demo", "linux")
    assert have["spread"] and have["own"] and have["host"] == "box" and have["local"] == 18800
    assert any(a[2:4] == ("enable", "--now") and m for a, m in calls), calls
    tunnel.tunnel_marker("demo").unlink()
    calls.clear()
    assert tunnel.restart("demo", "linux") == "restarted" and calls[-1][1]
    # An older kept tunnel without the wait is re-installed by setup/upgrade on its port; a current one is left.
    old = tunnel.ssh_argv("box", 18900, 18750)
    tunnel.service_file("older", "linux").write_text(tunnel.systemd_unit("older", old))
    assert tunnel.refresh_kept("linux") == ["tunnel older: start delay added; replaced the kept tunnel "
                                       f"(systemd user unit, {tunnel.service_file('older', 'linux')})"]
    assert tunnel.installed("older", "linux")["spread"] and tunnel.installed("older", "linux")["local"] == 18900
    assert tunnel.refresh_kept("linux") == []
    plist = tunnel.launchd_plist("older", tunnel.spread(old, tunnel.tunnel_marker("older")))
    assert plistlib.loads(plistlib.dumps(plist))["ProgramArguments"][-1] == "box"   # the host stays argv's last word
    tunnel.unkeep("older", "linux")
    assert not tunnel.tunnel_marker("older").exists()

def test_bridge_relay_carries_one_connection_and_exits_with_its_session(monkeypatch, request):
    import shutil
    import socket
    import tempfile
    import threading
    from ttp import bridge_relay
    # a short folder: macOS's per-user temp path makes a unix socket path too long
    tmp_path = Path(tempfile.mkdtemp(prefix="br", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    assert bridge_relay.parse_spec("h=10.0.0.2%vpn0") == ("h", "10.0.0.2", "vpn0")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def echo():
        c, _ = srv.accept()
        c.sendall(b"SSH-2.0-test\r\n" + c.recv(10))
        c.close()

    threading.Thread(target=echo, daemon=True).start()
    seen = []
    monkeypatch.setattr(bridge_relay, "bound_connect",
                        lambda host, iface: seen.append((host, iface)) or socket.create_connection(("127.0.0.1", port)))
    path = str(tmp_path / "h.sock")
    bridge_relay.listen(path, "10.0.0.2", "vpn0")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    c = socket.socket(socket.AF_UNIX)
    c.connect(path)
    c.sendall(b"ping")
    data = b""
    while len(data) < 18:
        chunk = c.recv(64)
        if not chunk:
            break
        data += chunk
    assert data == b"SSH-2.0-test\r\nping" and seen == [("10.0.0.2", "vpn0")]
    rc = bridge_relay.main([str(tmp_path / "d"), "x=10.0.0.3%vpn0", "--", sys.executable, "-c", "raise SystemExit(7)"])
    assert rc == 7 and not (tmp_path / "d" / "x.sock").exists()


def test_bridge_relay_spec_without_an_interface_binds_no_interface(monkeypatch):
    # cells: spec-no-interface, empty-iface-no-bind
    import socket
    from ttp import bridge_relay
    assert bridge_relay.parse_spec("h=h1.example.com") == ("h", "h1.example.com", "")
    assert bridge_relay.parse_spec("h=10.0.0.2%vpn0") == ("h", "10.0.0.2", "vpn0")

    class NoBind:   # a connect that records which socket options it is asked for
        binds = []

        def __init__(self, *a):
            pass

        def setsockopt(self, level, opt, val):
            if (level, opt) in ((socket.SOL_SOCKET, bridge_relay.SO_BINDTODEVICE),
                                 (socket.IPPROTO_IP, bridge_relay.IP_BOUND_IF),
                                 (socket.IPPROTO_IPV6, bridge_relay.IPV6_BOUND_IF)):
                NoBind.binds.append((level, opt))

        def settimeout(self, t):
            pass

        def connect(self, addr):
            pass

        def close(self):
            pass

    monkeypatch.setattr(bridge_relay.socket, "socket", NoBind)
    monkeypatch.setattr(bridge_relay.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 22))])
    bridge_relay.bound_connect("h9.example.invalid", "")   # an empty interface binds to none
    assert NoBind.binds == []


def _tcp_echo() -> int:
    """A local echo server; returns its port (loopback only, for a stubbed relay connect)."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def echo():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return

            def one(c=c):
                c.recv(64)
                c.sendall(b"pong")
                c.close()

            threading.Thread(target=one, daemon=True).start()

    threading.Thread(target=echo, daemon=True).start()
    return srv.getsockname()[1]


def _relay_refused(path: str) -> bool:
    """A client that connects and reads EOF: the listener refused it without a byte."""
    import socket
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(10)
    c.connect(path)
    try:
        return c.recv(1) == b""
    finally:
        c.close()


def test_bridge_relay_refuses_only_a_dead_named_target_and_keeps_serving_the_rest(monkeypatch, request):
    # cells: bad-name-refuses-only-that-connection, others-still-served
    import socket
    from ttp import bridge_relay
    d = _relay_dir(request)
    echo_port = _tcp_echo()
    real_gai = socket.getaddrinfo

    def stub_getaddrinfo(host, *a, **k):
        if host.endswith(".invalid"):
            raise OSError("name or service not known")   # a stubbed resolver: never real DNS
        return real_gai(host, *a, **k)

    monkeypatch.setattr(bridge_relay.socket, "getaddrinfo", stub_getaddrinfo)
    calls = []
    real_bc = bridge_relay.bound_connect

    def stub_connect(host, iface, port=22, timeout=None):
        calls.append((host, iface))
        if host.endswith(".invalid"):
            return real_bc(host, iface, port, timeout)
        return socket.create_connection(("127.0.0.1", echo_port), timeout=2)

    monkeypatch.setattr(bridge_relay, "bound_connect", stub_connect)
    bad = bridge_relay.listen(str(d / "bad.sock"), "gone.example.invalid", "")
    good = bridge_relay.listen(str(d / "good.sock"), "10.0.0.9", "")
    assert _relay_refused(str(d / "bad.sock")) and _relay_refused(str(d / "bad.sock"))   # twice: it stays up
    c = socket.socket(socket.AF_UNIX)   # the other listener still serves
    c.settimeout(10)
    c.connect(str(d / "good.sock"))
    c.sendall(b"ping")
    assert c.recv(64) == b"pong"
    c.close()
    assert calls == [("gone.example.invalid", ""), ("gone.example.invalid", ""), ("10.0.0.9", "")]
    bad.close()
    good.close()


def _relay_dir(request):
    import shutil
    import tempfile
    # a short folder: macOS's per-user temp path makes a unix socket path too long
    d = Path(tempfile.mkdtemp(prefix="br", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(d, ignore_errors=True))
    return d


def _relay_echo_upstream(monkeypatch, bridge_relay):
    """bound_connect reaches a local echo server instead of a host; returns the upstream sockets it accepted."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    ups = []

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            ups.append(c)

            def echo(c=c):
                try:
                    while True:
                        b = c.recv(64)
                        if not b:
                            return
                        c.sendall(b)
                except OSError:
                    pass

            threading.Thread(target=echo, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(bridge_relay, "bound_connect",
                        lambda host, iface: socket.create_connection(("127.0.0.1", port)))
    return srv, ups


def _relay_roundtrip(path, payload=b"ping"):
    import socket
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(5)
    c.connect(path)
    c.sendall(payload)
    data = b""
    while len(data) < len(payload):
        chunk = c.recv(64)
        if not chunk:
            break
        data += chunk
    c.close()
    return data


def test_bridge_relay_keeps_accepting_after_running_out_of_descriptors(monkeypatch, request):
    # cells: emfile-retry
    import errno
    import socket
    from ttp import bridge_relay
    d = _relay_dir(request)
    _relay_echo_upstream(monkeypatch, bridge_relay)
    monkeypatch.setattr(bridge_relay, "ACCEPT_BACKOFF_MAX_S", 0.05)
    fails = {"n": 3}

    class Starved(socket.socket):
        def accept(self):
            if fails["n"]:
                fails["n"] -= 1
                raise OSError(errno.EMFILE, "Too many open files")
            return super().accept()

    path = str(d / "h.sock")
    lst = bridge_relay.listen(path, "10.0.0.2", "vpn0", sock=Starved)
    request.addfinalizer(lambda: lst.close(unlink=True))
    assert _relay_roundtrip(path, b"one") == b"one"
    assert fails["n"] == 0 and lst.thread.is_alive() and lst.problem() == ""
    assert _relay_roundtrip(path, b"two") == b"two"   # a later connection is carried too


def test_bridge_relay_closes_both_sockets_when_the_upstream_goes_silent(monkeypatch, request):
    # cells: bounded-close
    import socket
    import threading
    import time
    from ttp import bridge_relay
    monkeypatch.setattr(bridge_relay, "DRAIN_S", 0.3)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    request.addfinalizer(srv.close)
    port = srv.getsockname()[1]
    made = []

    def connect(host, iface):
        made.append(socket.create_connection(("127.0.0.1", port)))
        return made[-1]

    monkeypatch.setattr(bridge_relay, "bound_connect", connect)
    a, b = socket.socketpair()
    t = threading.Thread(target=bridge_relay._handle, args=(b, "10.0.0.2", "vpn0"), daemon=True)
    t.start()
    up, _ = srv.accept()   # a peer that takes the connection and never answers or closes
    request.addfinalizer(up.close)
    a.sendall(b"hello")
    a.close()   # the client is done; the upstream stays silent
    t.join(5)
    assert not t.is_alive()   # without the bound it waits on the silent peer forever
    assert b.fileno() == -1 and made[0].fileno() == -1   # both relay descriptors closed
    up.settimeout(2)
    got = b""
    t0 = time.monotonic()
    while time.monotonic() - t0 < 2:
        try:
            chunk = up.recv(64)
        except OSError:
            break
        if not chunk:
            break
        got += chunk
    assert got == b"hello"


def test_bridge_relay_upstream_gets_keepalive():
    # cells: keepalive
    import socket
    from ttp import bridge_relay
    s = socket.socket()
    try:
        bridge_relay.keepalive(s)
        assert s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == bridge_relay.KEEPALIVE[0]
        if hasattr(socket, "TCP_KEEPCNT"):
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == bridge_relay.KEEPALIVE[2]
    finally:
        s.close()


def test_bridge_relay_supervisor_relistens_a_lost_listener(monkeypatch, request):
    # cells: relisten-file-gone, relisten-file-replaced, relisten-accept-ended
    import socket
    from ttp import bridge_relay
    d = _relay_dir(request)
    _relay_echo_upstream(monkeypatch, bridge_relay)
    path = str(d / "h.sock")
    lst = bridge_relay.listen(path, "10.0.0.2", "vpn0")
    request.addfinalizer(lambda: lst.close(unlink=True))
    fails = {}
    assert bridge_relay.supervise_once([lst], fails) and lst.problem() == ""
    os.unlink(path)   # the socket file is gone: forwards get "No such file"
    assert lst.problem() == "its socket file is gone"
    assert bridge_relay.supervise_once([lst], fails) and lst.problem() == ""
    assert _relay_roundtrip(path) == b"ping"
    os.unlink(path)   # replaced by another socket: forwards reach no relay
    other = socket.socket(socket.AF_UNIX)
    other.bind(path)
    other.close()
    assert lst.problem() == "its socket file was replaced"
    assert bridge_relay.supervise_once([lst], fails) and lst.problem() == ""
    assert _relay_roundtrip(path) == b"ping"
    old = lst.thread
    lst.srv.shutdown(socket.SHUT_RDWR)   # the accept loop ends on an error it does not retry
    old.join(5)
    assert not old.is_alive() and lst.problem() in ("its accept loop ended", "its socket is closed")
    assert bridge_relay.supervise_once([lst], fails) and lst.problem() == "" and lst.thread is not old
    assert _relay_roundtrip(path) == b"ping" and fails == {}


def test_bridge_relay_exits_after_two_failed_relistens(monkeypatch, request):
    # cells: relisten-gives-up, relay-lost-exit
    import socket
    import threading
    from ttp import bridge_relay
    d = _relay_dir(request)
    path = str(d / "h.sock")
    lst = bridge_relay.listen(path, "10.0.0.2", "vpn0")
    request.addfinalizer(lambda: lst.close(unlink=True))

    class NoBind(socket.socket):
        def bind(self, addr):
            raise OSError(98, "Address in use")

    lst.sock = NoBind
    os.unlink(path)
    fails = {}
    assert bridge_relay.supervise_once([lst], fails) and fails == {path: 1}
    assert not bridge_relay.supervise_once([lst], fails)   # the second failure in a row gives up
    lost = []
    lst2 = bridge_relay.Listener(str(d / "g.sock"), "10.0.0.2", "vpn0", sock=NoBind)
    monkeypatch.setattr(bridge_relay, "SUPERVISE_S", 0.01)
    stop = threading.Event()
    bridge_relay.supervise([lst2], stop, lambda: lost.append(1))
    assert lost == [1]
    # main: a listener that cannot be restored ends the session and exits RELAY_LOST for a restart
    real = bridge_relay.listen

    def listen(path, host, iface):
        x = real(path, host, iface)
        x.sock = NoBind
        os.unlink(path)
        return x

    monkeypatch.setattr(bridge_relay, "listen", listen)
    rc = bridge_relay.main([str(d / "m"), "x=10.0.0.3%vpn0", "--", sys.executable, "-c", "import time; time.sleep(30)"])
    assert rc == bridge_relay.RELAY_LOST and not (d / "m" / "x.sock").exists()


def test_bridge_relay_caps_its_carried_connections_and_takes_new_ones_once_they_end(monkeypatch, request, capfd):
    # cells: cap-refuse, cap-reopen, cap-relay-wide, cap-one-log-per-burst
    import socket
    import threading
    import time
    from ttp import bridge_relay
    d = _relay_dir(request)
    monkeypatch.setattr(bridge_relay, "MAX_CARRIED", 2)
    monkeypatch.setattr(bridge_relay, "ALL", bridge_relay.Gate(100))
    release = threading.Event()

    def hang(host, iface):   # an upstream that holds each carried connection until released
        release.wait(10)
        raise OSError("upstream down")

    monkeypatch.setattr(bridge_relay, "bound_connect", hang)
    path = str(d / "h.sock")
    lst = bridge_relay.listen(path, "10.0.0.2", "vpn0")
    request.addfinalizer(lambda: lst.close(unlink=True))

    def connect():
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        c.connect(path)
        return c

    held = [connect(), connect()]
    t0 = time.monotonic()
    while lst.gate.n < 2 and time.monotonic() - t0 < 5:
        time.sleep(0.01)
    assert lst.gate.n == 2
    over = [connect() for _ in range(3)]
    for c in over:   # over the cap: closed at once, not left waiting for an upstream
        assert c.recv(1) == b""
    assert lst.gate.n == 2 and bridge_relay.ALL.n == 2 and lst.thread.is_alive()
    assert capfd.readouterr().err.count("closing new ones until some end") == 1
    release.set()
    for c in held:
        assert c.recv(1) == b""
        c.close()
    t0 = time.monotonic()
    while lst.gate.n and time.monotonic() - t0 < 5:
        time.sleep(0.01)
    assert lst.gate.n == 0 and bridge_relay.ALL.n == 0
    _relay_echo_upstream(monkeypatch, bridge_relay)
    monkeypatch.setattr(bridge_relay, "DRAIN_S", 0.2)
    assert _relay_roundtrip(path, b"again") == b"again"   # carried again once the earlier ones ended
    t0 = time.monotonic()
    while lst.gate.n and time.monotonic() - t0 < 5:
        time.sleep(0.01)
    monkeypatch.setattr(bridge_relay, "ALL", bridge_relay.Gate(0))   # the relay-wide cap refuses too
    c = connect()
    assert c.recv(1) == b"" and lst.gate.n == 0
    c.close()
    assert bridge_relay.fit_carried(256) == (256 - bridge_relay.FD_RESERVE) // 2
    assert bridge_relay.fit_carried(1 << 20) == bridge_relay.MAX_CARRIED_ALL
    assert bridge_relay.fit_carried(None) == bridge_relay.MAX_CARRIED_ALL   # unknown limit: left as it was


def test_bridge_relay_upstream_connect_has_one_deadline_across_every_address(monkeypatch):
    # cells: deadline-all-addresses, deadline-lookup, deadline-handle-closes
    import socket
    import threading
    import time
    from ttp import bridge_relay
    tries = []

    class Hangs:   # a connect into a dead route: it waits out whatever timeout it is given
        def __init__(self, *a):
            self.timeout = None

        def setsockopt(self, *a):
            pass

        def settimeout(self, t):
            self.timeout = t

        def connect(self, addr):
            tries.append(self.timeout)
            time.sleep(self.timeout)
            raise socket.timeout("timed out")

        def close(self):
            pass

    addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"10.0.0.{i}", 22)) for i in range(2, 6)]
    monkeypatch.setattr(bridge_relay.socket, "getaddrinfo", lambda *a, **k: addrs)
    monkeypatch.setattr(bridge_relay.socket, "socket", Hangs)
    monkeypatch.setattr(bridge_relay.socket, "if_nametoindex", lambda n: 1, raising=False)
    monkeypatch.setattr(bridge_relay, "CONNECT_DEADLINE_S", 0.4)
    t0 = time.monotonic()
    with pytest.raises(OSError):
        bridge_relay.bound_connect("box", "vpn0")
    took = time.monotonic() - t0
    assert took < 0.7 and len(tries) < len(addrs), (took, tries)   # one deadline, not 0.4 s per address

    stuck = threading.Event()
    monkeypatch.setattr(bridge_relay.socket, "getaddrinfo", lambda *a, **k: (stuck.wait(5), addrs)[1])
    t0 = time.monotonic()
    with pytest.raises(OSError, match="lookup timed out"):
        bridge_relay.bound_connect("box", "vpn0")
    assert time.monotonic() - t0 < 0.7   # a lookup stuck on a dead network counts against it too
    stuck.set()

    closed = []

    class Client:
        def shutdown(self, how):
            pass

        def close(self):
            closed.append(time.monotonic())

    t0 = time.monotonic()
    bridge_relay._handle(Client(), "box", "vpn0")
    assert closed and closed[0] - t0 < 0.7   # the client side is closed within the deadline


def test_bridge_relay_raises_its_open_file_limit_before_the_session_starts(monkeypatch, request):
    # cells: nofile-before-ssh
    import sys
    from ttp import bridge_relay
    d = _relay_dir(request)
    order = []
    monkeypatch.setattr(bridge_relay, "raise_nofile", lambda *a, **k: order.append("raise") or 1024)

    def run(ssh, tag, dd, state, link="", active=60):
        order.append("ssh")
        return 0

    monkeypatch.setattr(bridge_relay, "run", run)
    monkeypatch.setattr(bridge_relay, "ALL", bridge_relay.Gate(bridge_relay.MAX_CARRIED_ALL))
    assert bridge_relay.main([str(d / "m"), "--", sys.executable, "-c", "pass"]) == 0
    assert order == ["raise", "ssh"] and bridge_relay.ALL.cap == (1024 - bridge_relay.FD_RESERVE) // 2
    if sys.platform == "win32":
        return
    import resource
    import subprocess
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = soft - 1 if soft > 64 else soft
    monkeypatch.undo()
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    request.addfinalizer(lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard)))
    got = bridge_relay.raise_nofile(want=soft)
    out = subprocess.run([sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])"],
                         capture_output=True, text=True, check=True).stdout
    assert int(out) == got == soft   # a child spawned after the raise inherits the raised limit


def test_bridge_relay_raises_its_open_file_limit_within_the_hard_limit():
    # cells: nofile-raise, nofile-hard-lower, nofile-unlimited, nofile-refused
    from ttp import bridge_relay

    class RL:
        RLIMIT_NOFILE, RLIM_INFINITY = 7, -1

        def __init__(self, soft, hard, refuse=False):
            self.lim, self.refuse, self.set = (soft, hard), refuse, []

        def getrlimit(self, which):
            return self.lim

        def setrlimit(self, which, lim):
            if self.refuse:
                raise ValueError("not allowed")
            self.set.append(lim)

    rl = RL(256, 1 << 20)
    assert bridge_relay.raise_nofile(rl=rl) == 4096 and rl.set == [(4096, 1 << 20)]
    rl = RL(256, 1024)
    assert bridge_relay.raise_nofile(rl=rl) == 1024 and rl.set == [(1024, 1024)]
    rl = RL(1024, 1024)   # the hard limit is not above the soft one: nothing to raise
    assert bridge_relay.raise_nofile(rl=rl) == 1024 and rl.set == []
    rl = RL(256, RL.RLIM_INFINITY)
    assert bridge_relay.raise_nofile(rl=rl) == 4096 and rl.set == [(4096, RL.RLIM_INFINITY)]
    rl = RL(8192, 1 << 20)   # already higher: left alone
    assert bridge_relay.raise_nofile(rl=rl) == 8192 and rl.set == []
    assert bridge_relay.raise_nofile(rl=RL(256, 1024, refuse=True)) == 256   # refused: never fails

# --- offline mode: short-lived certificates (`ttp bridge cert`, bridge_cert.py) ------------------
# A stub ssh-keygen and ssh on PATH: no key is made, nothing is signed for real, no host is reached.
# The stub "box" is a folder used as HOME by `sh -c <script>`; a stub certificate carries its
# fields as base64 JSON, which the stub's -L prints the way ssh-keygen does.

_CERT_STUB_KEYGEN = r'''
import base64, hashlib, json, os, sys, time
a = sys.argv[1:]
log = os.environ.get("STUB_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"argv": a, "auth_sock": os.environ.get("SSH_AUTH_SOCK", "")}) + "\n")
def fp(line):
    f = line.split()
    if f[0].endswith("-cert-v01@openssh.com"):
        return json.loads(base64.b64decode(f[1]))["key"]
    return "SHA256:" + hashlib.sha256(f[1].encode()).hexdigest()[:24]
def arg(flag):
    return a[a.index(flag) + 1]
if "-t" in a:   # make a key: two placeholder lines, no key material
    path = arg("-f")
    open(path, "w").write("placeholder box key\n")
    open(path + ".pub", "w").write("ssh-ed25519 Qm94S2V5" + base64.b16encode(os.urandom(4)).decode() + " box\n")
elif "-l" in a:
    print("256 " + fp(open(arg("-f")).read()) + " c (ED25519)")
elif "-L" in a:
    c = json.loads(base64.b64decode(open(arg("-f")).read().split()[1]))
    ts = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))
    print(arg("-f") + ":")
    print("        Type: ssh-ed25519-cert-v01@openssh.com " + ("user" if c.get("user", True) else "host") + " certificate")
    print("        Public key: ED25519-CERT " + c["key"])
    print("        Signing CA: ED25519 " + c["ca"] + " (using ssh-ed25519)")
    print('        Key ID: "' + c["id"] + '"')
    print("        Serial: 0")
    print("        Valid: from " + ts(c["from"]) + " to " + ts(c["to"]))
    print("        Principals: " + ("" if c["principals"] else "(none)"))
    for p in c["principals"]:
        print("                " + p)
    print("        Critical Options: " + ("" if c["options"] else "(none)"))
    for k, v in c["options"].items():
        print("                " + k + " " + v)
    print("        Extensions: " + ("" if c["ext"] else "(none)"))
    for e in c["ext"]:
        print("                " + e)
elif "-s" in a:   # sign: the -V window and -O options as asked (STUB_TO_MIN overrides the end)
    now = int(time.time())
    lo, hi = arg("-V").split(":")
    to = now + int(os.environ.get("STUB_TO_MIN") or hi.strip("+m")) * 60
    opts = [a[i + 1] for i, w in enumerate(a) if w == "-O"]
    c = {"key": fp(open(a[-1]).read()), "ca": fp(open(arg("-s")).read()), "id": arg("-I"),
         "from": now + int(lo.strip("m")) * 60, "to": to, "principals": arg("-n").split(","),
         "options": dict(o.split("=", 1) for o in opts if "=" in o),
         "ext": [o for o in opts if o.startswith("permit-")], "user": "-U" in a}
    out = a[-1][:-4] + "-cert.pub"
    open(out, "w").write("ssh-ed25519-cert-v01@openssh.com " + base64.b64encode(json.dumps(c).encode()).decode() + " c\n")
else:
    sys.exit(9)
'''

_CERT_STUB_SSH = r'''
import os, sys
os.environ["HOME"] = os.environ["STUB_BOX_HOME"]
os.execvp("sh", ["sh", "-c", sys.argv[-1]])
'''


def _cert_env(tmp_path, monkeypatch, **cert):
    """A bridge config with a cert section, stub ssh/ssh-keygen on PATH and an empty stub box."""
    import json
    import sys
    from ttp import bridge
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in (("ssh-keygen", _CERT_STUB_KEYGEN), ("ssh", _CERT_STUB_SSH)):
        (bin_ / name).write_text(f"#!{sys.executable}\n{body}")
        (bin_ / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    box_home = tmp_path / "box"
    box_home.mkdir()
    monkeypatch.setenv("STUB_BOX_HOME", str(box_home))
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "keygen.log"))
    monkeypatch.delenv("STUB_TO_MIN", raising=False)
    (tmp_path / "ca.pub").write_text("ssh-ed25519 Q0FrZXlwbGFjZWhvbGRlcg ca\n")
    c = {"signer": {"kind": "agent-ca", "ca_public_key": str(tmp_path / "ca.pub"), "agent": str(tmp_path / "ca.sock")},
         "principals": ["builder", "git"], "boxes": {"box-1": {"source_address": "10.0.0.9", "hosts": [
             {"name": "build-a", "aliases": ["ba"], "target": "build-a.example.com", "user": "builder"}]}}}
    c.update(cert)
    raw = {"boxes": {"box-1": {"agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "aliases": ["ba"], "target": "build-a.example.com", "port": 2301, "user": "builder"}]}}}},
           "cert": c}
    from ttp import bridge
    return bridge.parse(raw), box_home


def _cert_log(tmp_path):
    import json
    return [json.loads(x) for x in (tmp_path / "keygen.log").read_text().splitlines()]


def _cert_dir(box):
    return box / ".config" / "tt-project" / "bridge-cert"


def test_bridge_cert_signs_the_box_key_through_the_agent_ca_and_puts_it_back(tmp_path, monkeypatch):
    # cells: cert-sign-stub
    from ttp import bridge_cert
    cfg, box = _cert_env(tmp_path, monkeypatch)
    lines, rc = bridge_cert.renew(cfg, ["box-1"])
    assert rc == 1 and "--make-key" in lines[0]                      # no box key: says how, makes none
    lines, rc = bridge_cert.renew(cfg, ["box-1"], make=True)
    assert rc == 0 and "renewed, valid until" in lines[0], lines
    d = _cert_dir(box)
    assert {p.name for p in d.iterdir()} == {"id_ed25519", "id_ed25519.pub", "id_ed25519-cert.pub", "valid"}
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    sign = [x for x in _cert_log(tmp_path) if "-s" in x["argv"]]
    assert len(sign) == 1
    argv = sign[0]["argv"]
    assert argv[argv.index("-s") + 1] == str(tmp_path / "ca.pub") and "-U" in argv   # the CA's public half only
    assert sign[0]["auth_sock"] == str(tmp_path / "ca.sock")
    opts = [argv[i + 1] for i, w in enumerate(argv) if w == "-O"]
    assert opts == ["clear", "source-address=10.0.0.9", "permit-pty"]
    assert argv[argv.index("-n") + 1] == "builder,git" and argv[argv.index("-V") + 1] == "-5m:+4315m"
    i = bridge_cert.inspect((d / "id_ed25519-cert.pub").read_text())
    assert i["user"] and i["options"] == {"source-address": "10.0.0.9"} and i["extensions"] == ["permit-pty"]
    (tmp_path / "x").mkdir()
    cfg2, _ = _cert_env(tmp_path / "x", monkeypatch, pty=False)
    assert bridge_cert.renew(cfg2, ["box-1"], make=True)[1] == 0
    assert "permit-pty" not in [x for x in _cert_log(tmp_path / "x") if "-s" in x["argv"]][0]["argv"]


def test_bridge_cert_renews_only_below_half_its_life(tmp_path, monkeypatch):
    # cells: cert-renew-half-life
    from ttp import bridge_cert
    cfg, box = _cert_env(tmp_path, monkeypatch)
    monkeypatch.setenv("STUB_TO_MIN", str(40 * 60))                 # 40 h of 72 left: more than half
    assert bridge_cert.renew(cfg, ["box-1"], make=True)[1] == 0
    lines, rc = bridge_cert.renew(cfg, ["box-1"])
    assert rc == 0 and "current" in lines[0]
    monkeypatch.setenv("STUB_TO_MIN", str(30 * 60))
    assert "renewed" in bridge_cert.renew(cfg, ["box-1"], force=True)[0][0]
    monkeypatch.delenv("STUB_TO_MIN")                                # 30 h left: below half, signs again
    lines, rc = bridge_cert.renew(cfg, ["box-1"])
    assert rc == 0 and "renewed" in lines[0]
    assert "current" in bridge_cert.renew(cfg, ["box-1"])[0][0]
    assert len([x for x in _cert_log(tmp_path) if "-s" in x["argv"]]) == 3


def test_bridge_cert_expired_fails_closed(tmp_path, monkeypatch):
    # cells: cert-expired-fails-closed
    import subprocess
    import time
    import pytest
    from ttp import bridge, bridge_cert
    cfg, box = _cert_env(tmp_path, monkeypatch)
    v = tmp_path / "valid"
    v.write_text(bridge_cert.valid_script(int(time.time()) - 5, "box-1"))
    r = subprocess.run(["sh", str(v)], capture_output=True, text=True)
    assert r.returncode == 1 and "certificate of box-1 ended" in r.stderr and "renews it" in r.stderr
    r = subprocess.run(["sh", str(v), "quiet"], capture_output=True, text=True)
    assert r.returncode == 1 and r.stderr == ""
    v.write_text(bridge_cert.valid_script(int(time.time()) + 600, "box-1"))
    assert subprocess.run(["sh", str(v)]).returncode == 0
    # the block: direct with the box's key only while the link is down and the certificate valid;
    # after that every login method is off for the host, so no other key is tried
    block = bridge.render_block(cfg, "box-1")
    k = "~/.config/tt-project/bridge-cert"
    assert (f'Match originalhost build-a,ba !exec "{bridge_cert.match_quote(bridge_cert.agent_up(".ssh/tt-agent/auto.sock"))}" '
            f'exec "sh {k}/valid"') in block
    assert f'!exec "sh {k}/valid quiet"' in block and "  PubkeyAuthentication no" in block
    assert f"  IdentityFile {k}/id_ed25519\n  CertificateFile {k}/id_ed25519-cert.pub" in block
    assert block.index("Match originalhost") < block.index("Host build-a")   # first match wins
    assert "%" not in block.split("Host build-a")[0].replace("%%", "")       # ssh would expand a lone %
    for bad in ("  IdentityFile ~/keys/other", "  CertificateFile ~/keys/other-cert.pub"):
        with pytest.raises(bridge.BadConfig):
            bridge.check_block(block.replace("Match all", bad + "\nMatch all"), bridge_cert.block_lines(cfg, "box-1")[1])
    # a signer returning an already ended certificate: refused, nothing installed
    monkeypatch.setenv("STUB_TO_MIN", "-10")
    lines, rc = bridge_cert.renew(cfg, ["box-1"], make=True)
    assert rc == 1 and "refusing" in lines[0]
    assert not (_cert_dir(box) / "id_ed25519-cert.pub").exists()


def test_bridge_cert_status_reports_until_source_and_expiry(tmp_path, monkeypatch):
    # cells: cert-status
    import base64
    import json
    import time
    from ttp import bridge_cert
    cfg, box = _cert_env(tmp_path, monkeypatch)
    lines, rc = bridge_cert.status(cfg, ["box-1"])
    assert rc == 1 and "no key" in lines[0]
    bridge_cert.renew(cfg, ["box-1"], make=True)
    lines, rc = bridge_cert.status(cfg, ["box-1"])
    assert rc == 0 and lines[0].startswith("box-1: OK valid until ") and "source 10.0.0.9" in lines[0]
    assert "principals builder,git" in lines[0] and "signer agent-ca" in lines[0]
    cert = _cert_dir(box) / "id_ed25519-cert.pub"
    f, b64, rest = cert.read_text().split()
    c = json.loads(base64.b64decode(b64))
    c["to"] = int(time.time()) - 60
    cert.write_text(f"{f} {base64.b64encode(json.dumps(c).encode()).decode()} {rest}\n")
    lines, rc = bridge_cert.status(cfg, ["box-1"])
    assert rc == 1 and lines[0].startswith("box-1: EXPIRED")
    assert bridge_cert.remove(cfg, ["box-1"]) == ["box-1: key and certificate removed"]
    assert not _cert_dir(box).exists()


def test_bridge_cert_trust_prints_one_restricted_line_and_edits_nothing(tmp_path, monkeypatch, capsys):
    # cells: trust-print
    import json
    import pytest
    from ttp import bridge_cert, cli
    cfg, box = _cert_env(tmp_path, monkeypatch)
    line = bridge_cert.trust_line(cfg)
    assert line == ('cert-authority,principals="builder,git",no-agent-forwarding,no-port-forwarding,'
                    'no-X11-forwarding,no-user-rc ssh-ed25519 Q0FrZXlwbGFjZWhvbGRlcg ttp-bridge-ca')
    for text in ("ssh-ed25519 AAAA a\nssh-ed25519 BBBB b\n", "not a public key\n"):
        (tmp_path / "ca.pub").write_text(text)
        with pytest.raises(RuntimeError):
            bridge_cert.trust_line(cfg)
    conf = tmp_path / "bridge.json"
    conf.write_text(json.dumps({"boxes": {"box-1": {"agents": {"a": {"agent": "env", "direct": [{"name": "h"}]}}}}}))
    with pytest.raises(SystemExit):
        cli.main(["bridge", "cert", "trust", "--print", "--config", str(conf)])
    assert "certificate mode is off" in capsys.readouterr().err


def test_bridge_options_may_follow_or_sit_between_the_words(tmp_path, monkeypatch):
    # cells: options-after-words
    from ttp import cli
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = []
    monkeypatch.setattr(cli, "cmd_bridge", lambda a: seen.append((a.action, a.boxes, a.make_key, a.force,
                                                                  a.config, a.remove)))
    for argv in (["bridge", "cert", "renew", "--make-key", "box-2"], ["bridge", "--make-key", "cert", "renew", "box-2"],
                 ["bridge", "cert", "renew", "box-2", "--make-key"]):
        cli.main(argv)
    cli.main(["bridge", "cert", "--force", "renew", "--config", "c.json", "box-1", "box-2"])
    cli.main(["bridge", "stop", "--remove", "box-1", "--config=d.json"])
    assert seen == [("cert", ["renew", "box-2"], True, False, None, False)] * 3 + [
        ("cert", ["renew", "box-1", "box-2"], False, True, "c.json", False),
        ("stop", ["box-1"], False, False, "d.json", True)]
    assert cli._bridge_argv(["web", "x", "--keep"]) == ["web", "x", "--keep"]


def test_bridge_cert_command_signer_gets_the_request_and_overbroad_certs_are_refused(tmp_path, monkeypatch):
    # cells: signer-command
    import json
    import sys
    from ttp import bridge_cert
    signer = tmp_path / "signer.py"
    signer.write_text(
        "import json, os, subprocess, sys, tempfile\n"
        "pub = sys.stdin.read()\n"
        f"open({str(tmp_path / 'req.json')!r}, 'w').write(json.dumps(dict({{k: v for k, v in os.environ.items() "
        "if k.startswith('TTP_CERT_')}, pub=pub)))\n"
        "d = tempfile.mkdtemp(); open(d + '/k.pub', 'w').write(pub)\n"
        "n = os.environ.get('STUB_PRINCIPALS') or os.environ['TTP_CERT_PRINCIPALS']\n"
        "o = ['-O', 'source-address=' + os.environ['TTP_CERT_SOURCE_ADDRESS']]\n"
        "o += ['-O', os.environ['STUB_EXTRA']] if os.environ.get('STUB_EXTRA') else []\n"
        f"subprocess.run(['ssh-keygen', '-s', {str(tmp_path / 'ca.pub')!r}, '-U', '-I', os.environ['TTP_CERT_KEY_ID'], "
        "'-n', n, '-V', '-5m:+' + os.environ['TTP_CERT_VALIDITY_MINUTES'] + 'm'] + o + [d + '/k.pub'], check=True)\n"
        "sys.stdout.write(open(d + '/k-cert.pub').read())\n")
    cfg, box = _cert_env(tmp_path, monkeypatch, signer={"kind": "command", "ca_public_key": str(tmp_path / "ca.pub"),
                                                        "command": [sys.executable, str(signer)]}, validity_hours=24)
    lines, rc = bridge_cert.renew(cfg, ["box-1"], make=True)
    assert rc == 0 and "renewed" in lines[0], lines
    req = json.loads((tmp_path / "req.json").read_text())
    assert req["pub"].startswith("ssh-ed25519 ") and req["TTP_CERT_PRINCIPALS"] == "builder,git"
    assert req["TTP_CERT_VALIDITY_MINUTES"] == "1440" and req["TTP_CERT_SOURCE_ADDRESS"] == "10.0.0.9"
    assert req["TTP_CERT_KEY_ID"].startswith("ttp-bridge:box-1:") and req["TTP_CERT_PERMIT_PTY"] == "1"
    cert = _cert_dir(box) / "id_ed25519-cert.pub"
    good = cert.read_text()
    for env, value in (("STUB_PRINCIPALS", "root"), ("STUB_EXTRA", "permit-port-forwarding")):
        monkeypatch.setenv(env, value)
        lines, rc = bridge_cert.renew(cfg, ["box-1"], force=True)
        assert rc == 1 and "refusing" in lines[0], lines
        assert cert.read_text() == good                               # nothing broader is installed
        monkeypatch.delenv(env)


def test_bridge_cert_config_is_checked_and_off_by_default(tmp_path, monkeypatch):
    import pytest
    from ttp import bridge, bridge_cert
    cfg = _bridge_cfg()
    assert "cert" not in cfg and bridge_cert.block_lines(cfg, "box-1") == ([], set())
    assert "IdentityFile" not in bridge.render_block(cfg, "box-1")
    good, _ = _cert_env(tmp_path, monkeypatch)
    assert good["cert"]["validity_hours"] == 72 and good["cert"]["pty"] is True
    base = {"signer": {"kind": "agent-ca", "ca_public_key": "~/ca.pub"}, "principals": ["u"],
            "boxes": {"box-1": {"source_address": "10.0.0.9", "hosts": [{"name": "h"}]}}}
    raw = {"boxes": {"box-1": {"agents": {"a": {"agent": "env", "direct": [{"name": "h"}]}}}}}
    bad = [{"signer": {"kind": "agent-ca", "ca_public_key": "~/ca"}},          # not a public key file
           {"signer": {"kind": "command", "ca_public_key": "~/ca.pub"}},       # no command
           {"validity_hours": 24 * 30}, {"principals": []}, {"key_dir": "/tmp/k"},
           {"boxes": {"other": {"source_address": "10.0.0.9", "hosts": [{"name": "h"}]}}},
           {"boxes": {"box-1": {"source_address": "any", "hosts": [{"name": "h"}]}}},
           {"boxes": {"box-1": {"source_address": "10.0.0.9", "hosts": []}}}]
    for b in bad:
        with pytest.raises(bridge.BadConfig):
            bridge.parse({**raw, "cert": {**base, **b}})


def test_bridge_writes_to_a_box_only_when_the_content_changed(tmp_path, monkeypatch):
    # other projects watch the box's ssh folder: a re-run with nothing changed must write nothing there
    import subprocess
    from ttp import bridge
    cfg, box = _cert_env(tmp_path, monkeypatch)
    scratch = tmp_path / "boxtmp"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    sshd, conf = box / ".ssh", box / ".ssh" / "config"
    assert bridge.write_block(cfg, "box-1") == "block written (new config)"
    first = conf.read_text()

    def frozen():
        os.utime(conf, (1, 1))
        os.utime(sshd, (1, 1))
        return sorted(p.name for p in sshd.iterdir())

    names = frozen()
    assert bridge.write_block(cfg, "box-1") == "block already current"
    r = bridge._run_box("box-1", bridge.replace_config_script("x"), inp=first)   # the box compares too
    assert r.returncode == 0 and r.stdout.strip() == "unchanged"
    assert sorted(p.name for p in sshd.iterdir()) == names and conf.read_text() == first
    assert conf.stat().st_mtime == 1 and sshd.stat().st_mtime == 1 and not list(scratch.iterdir())
    conf.write_text("Host mine\n  User me\n\n" + first)
    assert bridge.write_block(cfg, "box-1").startswith("block written (backup")
    assert conf.read_text().startswith(bridge.BEGIN) and "Host mine" in conf.read_text() and any(".bak-ttp-bridge-" in n for n in os.listdir(sshd))
    assert not [n for n in os.listdir(sshd) if n.endswith(".tmp")] and not list(scratch.iterdir())
    assert bridge.remove_block("box-1") == "block removed" and bridge.BEGIN not in conf.read_text()
    assert bridge.remove_block("box-1") == "no block"
    # the agent link: made once, left alone while it already points at this session's agent
    env = {**os.environ, "HOME": str(box), "SSH_AUTH_SOCK": str(tmp_path / "agent-1")}
    cmd = bridge.remote_command(cfg, "auto")
    assert subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, timeout=20).returncode == 0
    assert cfg["socket_dir"].startswith("~/")
    d = box / cfg["socket_dir"][2:]
    ln = d / "auto.sock"
    assert os.readlink(ln) == env["SSH_AUTH_SOCK"] and oct(d.stat().st_mode & 0o777) == "0o700"
    os.utime(ln, (1, 1), follow_symlinks=False)
    os.utime(d, (1, 1))
    assert subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, timeout=20).returncode == 0
    assert ln.lstat().st_mtime == 1 and d.stat().st_mtime == 1
    env["SSH_AUTH_SOCK"] = str(tmp_path / "agent-2")
    assert subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, timeout=20).returncode == 0
    assert os.readlink(ln) == env["SSH_AUTH_SOCK"]


def _box_sh(home, script, inp=None, **env):
    """A box's shell, faked locally: the script runs with HOME at a scratch folder."""
    return subprocess.run(["sh", "-c", script], input=inp, capture_output=True, text=True, timeout=20,
                          env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env})


@pytest.mark.needs_forked_runner
def test_bridge_box_link_is_touched_only_on_change_and_fails_closed(tmp_path):
    from ttp import bridge
    home = tmp_path / "box-home"
    home.mkdir()
    agent = _bind_unix(tmp_path, "a.sock")
    remote = bridge.remote_command(_bridge_cfg(), "auto")
    assert remote.split("while [")[0].count("ln -sfn") == 1 and 'readlink "$HOME/.ssh/tt-agent/auto.sock"' in remote
    link_part = remote.split("while [")[0] + "true"   # without the stay-up loop
    run = lambda: _box_sh(home, link_part, SSH_AUTH_SOCK=str(tmp_path / "a.sock"))
    d = home / ".ssh" / "tt-agent"
    assert run().returncode == 0
    assert os.readlink(d / "auto.sock") == str(tmp_path / "a.sock") and stat.S_IMODE(os.stat(d).st_mode) == 0o700
    seen = lambda: (os.lstat(d / "auto.sock").st_ino, os.lstat(d / "auto.sock").st_mtime_ns, os.stat(d).st_ctime_ns)
    before = seen()
    assert run().returncode == 0 and seen() == before   # a reconnect to the same agent path changes nothing
    os.chmod(d, 0o755)
    assert run().returncode == 0 and stat.S_IMODE(os.stat(d).st_mode) == 0o700   # a loosened folder is tightened
    shutil.rmtree(d)
    other = tmp_path / "other"
    other.mkdir()
    os.chmod(other, 0o755)   # explicit: a host umask such as 027 would trim mkdir's mode
    os.symlink(other, d)
    r = run()
    assert r.returncode == 4 and "not a private folder" in r.stderr
    assert not (other / "auto.sock").exists() and stat.S_IMODE(os.stat(other).st_mode) == 0o755


_STAMP_RE = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} ttp bridge"   # e.g. 2001-02-03T04:05:06-0800


@pytest.mark.needs_forked_runner
def test_bridge_box_echo_lines_are_stamped(tmp_path):
    # The remote command's own lines carry the local time with its offset, as the relay's do.
    import re
    from ttp import bridge
    home = tmp_path / "box-home"
    home.mkdir()
    _bind_unix(tmp_path, "a.sock")
    link_part = bridge.remote_command(_bridge_cfg(), "auto").split("while [")[0] + "true"
    r = _box_sh(home, link_part, SSH_AUTH_SOCK=str(tmp_path / "a.sock"))
    assert r.returncode == 0 and re.match(_STAMP_RE + r": auto agent linked$", r.stdout.strip()), r.stdout
    r = _box_sh(home, link_part)
    assert r.returncode == 3 and re.match(_STAMP_RE + r": no forwarded agent", r.stderr), r.stderr


def test_bridge_relay_log_lines_are_stamped_once(capsys):
    # The relay heads its own lines and ssh's with the local time; a line the box already stamped keeps its one.
    import io
    import re
    from ttp import bridge_relay
    bridge_relay.log("ttp bridge: the session ended after a steady run; redialing at once")
    assert re.match(_STAMP_RE + r": the session ended", capsys.readouterr().err)

    class Child:
        stderr = io.BytesIO(b"ttp bridge: box-1: untimed line\n"
                            b"2001-02-03T04:05:06-0800 ttp bridge: auto agent linked\n"
                            b"ttp-bridge-end 0\n")
    sess = {"failed": False}
    bridge_relay.pass_stderr(Child, sess)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2 and sess["end"] == 0
    assert re.match(_STAMP_RE + r": box-1: untimed line$", lines[0])
    assert lines[1] == "2001-02-03T04:05:06-0800 ttp bridge: auto agent linked"


def test_bridge_box_config_is_written_only_when_its_content_changes(tmp_path, monkeypatch):
    from ttp import bridge
    home = tmp_path / "box-home"
    home.mkdir()
    reads = []

    def box(name, script, timeout=40, inp=None):
        r = _box_sh(home, script, inp)
        if inp is None and reads:
            r.stdout = reads.pop(0)   # a stale read: the file changed after it was read
        return r

    monkeypatch.setattr(bridge, "_run_box", box)
    cfg = _bridge_cfg()
    conf = home / ".ssh" / "config"
    assert bridge.write_block(cfg, "box-1") == "block written (new config)"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600 and bridge.BEGIN in conf.read_text()
    st = conf.stat()
    assert bridge.write_block(cfg, "box-1") == "block already current"
    reads.append("")
    assert bridge.write_block(cfg, "box-1") == "block already current"   # compared on the box as well
    assert (conf.stat().st_ino, conf.stat().st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    assert sorted(p.name for p in conf.parent.iterdir()) == ["config"]   # no backup, no temp file left
    conf.write_text("Host other\n  User someone\n")
    assert bridge.write_block(cfg, "box-1").startswith("block written (backup")
    assert conf.read_text().startswith(bridge.BEGIN) and conf.read_text().endswith("Host other\n  User someone\n")
    assert len(list(conf.parent.glob("config.bak-ttp-bridge-*"))) == 1
    assert bridge.remove_block("box-1") == "block removed" and conf.read_text() == "Host other\n  User someone\n"


def test_bridge_relay_refuses_a_shared_or_linked_socket_dir_and_installs_on_change(tmp_path, monkeypatch):
    from ttp import bridge, bridge_relay
    d = tmp_path / "relay"
    d.mkdir(mode=0o755)
    assert bridge_relay.private_dir(str(d)) and stat.S_IMODE(d.stat().st_mode) == 0o700   # tightened
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    os.symlink(other, tmp_path / "linked")
    assert not bridge_relay.private_dir(str(tmp_path / "linked"))
    (tmp_path / "file").write_text("")
    assert not bridge_relay.private_dir(str(tmp_path / "file"))
    ran = tmp_path / "ran"
    rc = bridge_relay.main([str(tmp_path / "linked"), "x=10.0.0.3%vpn0", "--", "touch", str(ran)])
    assert rc == 4 and not ran.exists() and not (other / "x.sock").exists()   # fails closed, no session
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "copy" / "bridge_relay.py")
    bridge.install_relay()
    st = bridge.RELAY.stat()
    assert bridge.RELAY.read_bytes() == pathlib.Path(bridge.__file__).with_name("bridge_relay.py").read_bytes()
    bridge.install_relay()
    assert (bridge.RELAY.stat().st_ino, bridge.RELAY.stat().st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    monkeypatch.setenv("HOME", str(tmp_path))
    argv = bridge.ssh_argv(_bridge_cfg(), "box-1", "auto", ssh="ssh")
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "-R"]
    assert binds and all(b.startswith("127.0.0.1:") for b in binds)   # never a non-loopback listener


# --- stale-session recovery (bridge_relay --tag) ----------------------------------------------------
# A fake ssh (a Python script) plays each session from a plan and logs its argv; no host is reached.

_BRIDGE_FAKE_SSH = """
import json, os, sys
d = os.path.dirname(os.path.abspath(sys.argv[0]))
log = os.path.join(d, 'calls.jsonl')
calls = [json.loads(ln) for ln in open(log)] if os.path.exists(log) else []
open(log, 'a').write(json.dumps(sys.argv[1:]) + '\\n')
if 'ttp-bridge-clean' in sys.argv[-1]:
    print('ended 2301 4242 3600')
    print("kept 2302 4343 not this computer's session")
    print('ended rec 4545 7200')
    if sum(1 for c in calls if 'ttp-bridge-clean' in c[-1]) < int(os.environ.get('FAKE_HELD_N', '0')):
        print('held 2301 4242')   # this many cleanups in a row leave the port held
    sys.exit(0)
step = json.load(open(os.path.join(d, 'plan.json')))[sum(1 for c in calls if 'ttp-bridge-clean' not in c[-1])]
if step == 'fwd':
    sys.stderr.write('Error: remote port forwarding failed for listen port 2301\\n')
    sys.exit(255)
if step == 'drop':   # the transport fails: ssh's keepalive gives up
    sys.stderr.write('Timeout, server not responding.\\n')
    sys.exit(255)
if step == 'auth':
    sys.stderr.write('user@box-a: Permission denied (publickey).\\n')
    sys.exit(255)
if step == 'linger':   # the remote command ended, but open agent channels keep ssh up; it ignores SIGTERM
    import signal, subprocess, time
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    kid = subprocess.Popen(['sleep', '120'])   # a helper in ssh's process group (ProxyCommand-like)
    open(os.path.join(d, 'kid.pid'), 'w').write(str(kid.pid))
    sys.stderr.write('ttp-bridge-end 5\\n'); sys.stderr.flush()
    time.sleep(120)
if step == 'hold':     # a healthy session that stays up a few seconds
    import time
    time.sleep(float(os.environ.get('FAKE_HOLD_S', '3')))
sys.exit(0)
"""


def _fake_relay_ssh(d, plan, agent="/agents/a.sock"):
    import json
    import sys
    d.mkdir(parents=True, exist_ok=True)
    (d / "plan.json").write_text(json.dumps(plan))
    ssh = d / "fake-ssh"
    ssh.write_text(f"#!{sys.executable}\n" + _BRIDGE_FAKE_SSH)
    ssh.chmod(0o755)
    return [str(ssh), "-T", "-n", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=20",
            "-o", "IdentitiesOnly=yes", "-o", "IdentityFile=/keys/login.pub", "-o", f"ForwardAgent={agent}",
            "-R", "127.0.0.1:2301:build-a.example.com:22", "-R", "127.0.0.1:2302:build-b.example.com:22",
            "--", "box-a", "echo linked"]


def _calls(d):
    import json
    return [json.loads(ln) for ln in (d / "calls.jsonl").read_text().splitlines()]


def test_bridge_forward_failure_cleans_once_and_retries(tmp_path, capfd):
    # cells: forward-fail-retry
    from ttp import bridge_relay
    argv = _fake_relay_ssh(tmp_path / "s", ["fwd", "ok"])
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    calls = _calls(tmp_path / "s")
    assert rc == 0 and len(calls) == 3
    cid = (tmp_path / "relay" / "computer-id").read_text().strip()
    first, clean, retry = calls
    tag = f"ttp-bridge-tag={cid}/box-a/auto/"
    assert first[-1].startswith(": " + tag) and retry[-1].startswith(": " + tag) and first[-1] != retry[-1]
    assert "-R" not in clean and "ForwardAgent=/agents/a.sock" not in clean and "ExitOnForwardFailure=yes" not in clean
    assert {"-a", "ForwardAgent=no", "ClearAllForwardings=yes", "ConnectTimeout=10", "BatchMode=yes",
            "IdentityFile=/keys/login.pub"} <= set(clean)
    assert clean[clean.index("--") + 1] == "box-a" and clean[-1].endswith(f" {tag} bridge-{cid}+box-a+auto+ '' 60 2301 2302")
    err = capfd.readouterr().err
    assert "remote port forwarding failed" in err   # passed through to the log
    assert "box-a: ended a stale session holding port 2301 (pid 4242, 3600 s old)" in err
    assert "box-a: ended a stale session found by its record (pid 4545, 7200 s old)" in err


def test_bridge_second_forward_failure_exits_after_one_cleanup(tmp_path, capfd):
    # cells: forward-fail-twice
    from ttp import bridge_relay
    argv = _fake_relay_ssh(tmp_path / "s", ["fwd", "fwd", "ok"])
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    calls = _calls(tmp_path / "s")
    assert rc == 255 and len(calls) == 3 and sum("ttp-bridge-clean" in c[-1] for c in calls) == 1
    assert "failed again right after the cleanup" in capfd.readouterr().err


def test_bridge_auth_or_connect_failure_does_no_cleanup(tmp_path):
    # cells: auth-no-cleanup
    from ttp import bridge_relay
    argv = _fake_relay_ssh(tmp_path / "s", ["auth", "ok"])
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 255 and len(_calls(tmp_path / "s")) == 1
    argv = _fake_relay_ssh(tmp_path / "u", ["fwd"])   # untagged (an older service's command): no recovery either
    assert bridge_relay.main([str(tmp_path / "relay" / "x"), "--", *argv]) == 255
    assert len(_calls(tmp_path / "u")) == 1


def test_bridge_box_cleanup_ends_only_this_computers_tagged_session(tmp_path):
    # cells: box-cleanup-scope
    # Real processes named like sshd sessions; a fake `ss` says which pid listens on which port.
    import os
    import shlex
    import subprocess
    from ttp import bridge_relay
    tag = "ttp-bridge-tag=aaaaaaaaaaaa/box-a/auto/"

    def session(child):
        return subprocess.Popen(["bash", "-c", f'exec -a "sshd: u@notty" bash -c {shlex.quote(child + " & wait")}'])

    stale = session(f"sh -c ': {tag}0001; sleep 300; :'")
    login = session("sh -c 'sleep 300; :'")                                                  # interactive: no tag
    other = session("sh -c ': ttp-bridge-tag=bbbbbbbbbbbb/box-a/auto/0002; sleep 300; :'")   # another computer
    foreign = _fake_sshd()
    procs = [stale, login, other, foreign]
    try:
        for p in procs[:3]:
            _sshd_up(p, child=True)
        bin_ = tmp_path / "bin"
        bin_.mkdir()
        _ps_shows_other_account(bin_, foreign.pid)
        rows = [(2301, stale.pid), (2302, login.pid), (2303, other.pid), (2304, foreign.pid), (2309, stale.pid)]
        (bin_ / "ss").write_text("#!/bin/sh\ncat <<'X'\n" + "".join(
            f'LISTEN 0 128 127.0.0.1:{p} 0.0.0.0:* users:(("sshd",pid={pid},fd=9))\n' for p, pid in rows) + "X\n")
        (bin_ / "ss").chmod(0o755)
        env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", XDG_CACHE_HOME=str(tmp_path / "cache"))
        r = subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", tag, "bridge-aaaaaaaaaaaa+box-a+auto+", "", "0",
                            "2301", "2302", "2303", "2304"],
                           capture_output=True, text=True, env=env, timeout=30)
        out = r.stdout.splitlines()
        assert [ln.split()[:3] for ln in out if ln.startswith("ended")] == [["ended", "2301", str(stale.pid)]]
        assert f"kept 2302 {login.pid} not this computer's session" in out
        assert f"kept 2303 {other.pid} not this computer's session" in out
        assert f"kept 2304 {foreign.pid} another account" in out
        stale.wait(timeout=10)
        assert login.poll() is None and other.poll() is None and foreign.poll() is None
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()


def test_bridge_refresh_reinstalls_a_service_whose_command_changed(tmp_path, monkeypatch):
    # cells: refresh-argv
    import json
    import plistlib
    from ttp import bridge, hoststate
    monkeypatch.delenv("TTP_TEST_NO_BRIDGE_REFRESH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    conf = tmp_path / "bridge.json"
    conf.write_text(json.dumps({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}}))
    started = []
    monkeypatch.setattr(bridge, "start", lambda box, an, argv, platform=None: started.append(argv) or "restarted")
    from ttp import bridge_watch
    monkeypatch.setattr(bridge_watch, "install", lambda platform=None: "unchanged")
    cfg = bridge.load(conf)
    new = bridge.service_argv(cfg, "box-1", "auto", platform="darwin")
    assert "--keep-awake" in new
    old = bridge.ssh_argv(cfg, "box-1", "auto")   # what an older release installed: the bare session
    f = bridge.service_file("box-1", "auto", "darwin")
    f.parent.mkdir(parents=True)
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", old)))
    assert bridge.refresh("darwin", conf) == ["bridge box-1 auto: service command changed; restarted"]
    assert started == [new] and bridge.RELAY.is_file()
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", new)))
    assert bridge.launchd_plist("box-1", "auto", new)["ProgramArguments"][6:8] == ["--tag", "box-1/auto"]
    assert bridge.refresh("darwin", conf) == [] and len(started) == 1   # unchanged: left running
    nowake = [a for a in new if a != "--keep-awake"]   # a relay command from before the keep-awake flag
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", nowake)))
    assert bridge.refresh("darwin", conf) == ["bridge box-1 auto: service command changed; restarted"]
    assert started[-1] == new   # an upgrade rolls the flag out without a manual reinstall
    started.clear()
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", new)))
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    (tmp_path / "units").mkdir()
    unit = bridge.systemd_unit("box-1", "auto", new)
    assert "--tag box-1/auto" in unit
    bridge.service_file("box-1", "auto", "linux").write_text(unit)
    assert bridge.installed_argv("box-1", "auto", "linux") == new
    monkeypatch.setenv("TTP_TEST_NO_BRIDGE_REFRESH", "1")
    assert bridge.refresh("darwin", conf) == []


def test_bridge_refresh_restarts_a_session_whose_relay_copy_changed_and_the_check_follows_it(tmp_path, monkeypatch):
    # cells: relay_restart_on_change
    import json
    import plistlib
    from ttp import bridge
    monkeypatch.delenv("TTP_TEST_NO_BRIDGE_REFRESH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    conf = tmp_path / "bridge.json"
    conf.write_text(json.dumps({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}}))
    started = []
    monkeypatch.setattr(bridge, "start", lambda box, an, argv, platform=None: started.append(argv) or "restarted")
    from ttp import bridge_watch
    monkeypatch.setattr(bridge_watch, "install", lambda platform=None: "unchanged")
    argv = bridge.service_argv(bridge.load(conf), "box-1", "auto", platform="darwin")
    f = bridge.service_file("box-1", "auto", "darwin")
    f.parent.mkdir(parents=True)
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", argv)))
    bridge.RELAY.write_text("# an older release's relay\n")
    restarted = {}
    assert bridge.refresh("darwin", conf, restarted=restarted) == ["bridge box-1 auto: relay changed; restarted"]
    assert started == [argv] and bridge.RELAY.read_bytes() == \
        pathlib.Path(bridge.__file__).with_name("bridge_relay.py").read_bytes(), "the same command, the new relay"
    assert restarted == {("box-1", "auto"): "restarted"}, "refresh_checked then checks the restarted session"
    assert bridge.refresh("darwin", conf) == [] and len(started) == 1, "relay and command unchanged: left running"
    checked = []
    monkeypatch.setattr(bridge, "status", lambda *a, **k: checked.append(a) or ([], 0), raising=False)
    bridge.RELAY.write_text("# older again\n")
    out, rc = bridge.refresh_checked("darwin", conf, wait_s=0)
    assert out[0] == "bridge box-1 auto: relay changed; restarted" and len(started) == 2


# --- a dead agent behind a live-looking link (box loop, wrapper reconnect, host watch) --------------
# A stub ssh-add answers by marker files next to the socket it is asked about: <sock>.dead (exit 2),
# <sock>.fetch (exit 1, a failed exchange), <sock>.empty (exit 1, no keys). No real agent or key.

_BRIDGE_STUB_SSH_ADD = """#!/bin/sh
t=$SSH_AUTH_SOCK
[ -L "$t" ] && t=$(readlink "$t")
[ -e "$t.hang" ] && exec sleep 60
[ -e "$t.dead" ] && { echo "Could not open a connection to your authentication agent." >&2; exit 2; }
[ -e "$t.fetch" ] && { echo "error fetching identities: communication with agent failed" >&2; exit 1; }
[ -e "$t.empty" ] && { echo "The agent has no identities."; exit 1; }
echo "256 SHA256:stub test (ED25519)"
"""


def _bind_unix(folder, name):
    """A listening Unix socket `folder/name`, bound by a relative name so a deep temp root passes the AF_UNIX path limit."""
    here = os.getcwd()
    os.chdir(folder)
    try:
        s = socket.socket(socket.AF_UNIX)
        s.bind(name)
        s.listen(1)
        return s
    finally:
        os.chdir(here)


def _bridge_stub_agents(tmp_path, *names):
    """A stub ssh-add first on PATH, and a listening Unix socket per agent name."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "ssh-add").write_text(_BRIDGE_STUB_SSH_ADD)
    (bin_dir / "ssh-add").chmod(0o755)
    socks = [_bind_unix(tmp_path, f"{n}.sock") for n in names]
    return f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", socks


@pytest.mark.needs_forked_runner
def test_bridge_stub_agents_bind_under_a_temp_root_deeper_than_the_socket_path_limit(tmp_path):
    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    assert len(str(deep / "auto.sock")) > 108
    cwd = os.getcwd()
    _path, socks = _bridge_stub_agents(deep, "auto")
    assert os.path.exists(deep / "auto.sock") and os.getcwd() == cwd
    socks[0].close()


def _bridge_box_loop(tmp_path, monkeypatch, own, linked):
    """The box side's stay-up loop with a link already pointing at `linked` (its first link step off)."""
    import shutil
    from ttp import bridge
    monkeypatch.setattr(bridge, "CHECK_S", 0.1)
    monkeypatch.setattr(bridge, "AGENT_DOWN_CHECK_S", 0.3)
    home = tmp_path / "box-home"
    d = home / ".ssh" / "tt-agent"
    d.mkdir(parents=True)
    d.chmod(0o700)
    os.symlink(tmp_path / f"{linked}.sock", d / "auto.sock")
    remote = bridge.remote_command(_bridge_cfg(), "auto").replace("ln -sfn", "true", 1)
    path, socks = _bridge_stub_agents(tmp_path, own, linked)
    assert os.path.dirname(shutil.which("ssh-add", path=path)) == str(tmp_path / "bin")   # the stub is the one that runs
    proc = subprocess.Popen(["sh", "-c", remote], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={"HOME": str(home), "PATH": path, "SSH_AUTH_SOCK": str(tmp_path / f"{own}.sock")})
    return proc, d / "auto.sock", socks


def _bridge_wait(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.needs_forked_runner
def test_bridge_box_loop_relinks_a_dead_link_and_keeps_the_session_when_its_own_agent_dies(tmp_path, monkeypatch):
    # cells: box-relink, box-own-dead, box-own-recovers
    (tmp_path / "old.sock.dead").touch()   # an earlier session's link whose agent died
    proc, ln, _socks = _bridge_box_loop(tmp_path, monkeypatch, "mine", "old")
    try:
        assert _bridge_wait(lambda: os.readlink(ln) == str(tmp_path / "mine.sock"))
        (tmp_path / "mine.sock.fetch").touch()   # exit 1 with a failed exchange is a dead agent too
        time.sleep(1.5)   # several checks
        assert proc.poll() is None
        (tmp_path / "mine.sock.fetch").unlink()   # the agent answers again
        time.sleep(1.0)
        assert proc.poll() is None
    finally:
        proc.kill()
    out, err = proc.communicate()
    assert "relinked" in out and "answers again" in out
    assert err.count("stopped answering ssh-add exit 1, the session stays up") == 1 and "SHA256" not in out + err
    assert os.readlink(ln) == str(tmp_path / "mine.sock")


@pytest.mark.needs_forked_runner
def test_bridge_status_shows_an_agent_that_stopped_answering_and_clears_when_it_answers(tmp_path, monkeypatch):
    # cells: status-agent-down, status-agent-recovers
    import shutil
    import subprocess
    from ttp import bridge
    path, _socks = _bridge_stub_agents(tmp_path, "mine")
    monkeypatch.setenv("PATH", path)
    assert os.path.dirname(shutil.which("ssh-add")) == str(tmp_path / "bin")   # the stub is the one that runs
    home = tmp_path / "box-home"
    d = home / ".ssh" / "tt-agent"
    d.mkdir(parents=True)
    d.chmod(0o700)
    os.symlink(tmp_path / "mine.sock", d / "auto.sock")
    cfg = _bridge_cfg(agents={"auto": {"agent": "env", "direct": [{"name": "git.example.com", "user": "git"}]}})
    monkeypatch.setattr(bridge, "running", lambda *a, **k: True)
    monkeypatch.setattr(bridge, "_run_box", lambda box, script, *a, **k: subprocess.run(
        ["sh", "-c", script], env={"HOME": str(home), "PATH": path}, capture_output=True, text=True, timeout=30))
    (tmp_path / "mine.sock.dead").touch()
    lines, rc = bridge.status(cfg, ["box-1"], deep=True)
    assert rc == 1 and any("auto: DOWN" in ln and "agent link down: not answering" in ln for ln in lines), lines
    assert any("forwards stay up" in ln for ln in lines)
    (tmp_path / "mine.sock.dead").unlink()
    lines, rc = bridge.status(cfg, ["box-1"])
    assert any("auto: OK" in ln and "agent link up, 1 key(s)" in ln for ln in lines), lines


@pytest.mark.needs_forked_runner
def test_bridge_box_loop_leaves_a_link_whose_agent_answers(tmp_path, monkeypatch):
    # cells: box-live-kept
    (tmp_path / "newer.sock.empty").touch()   # a newer session's live agent, holding no keys
    proc, ln, _socks = _bridge_box_loop(tmp_path, monkeypatch, "mine", "newer")
    try:
        time.sleep(1.0)   # about ten checks
        assert proc.poll() is None and os.readlink(ln) == str(tmp_path / "newer.sock")
    finally:
        proc.kill()
        proc.communicate(timeout=5)


@pytest.mark.needs_forked_runner
def test_bridge_cert_agent_probe_counts_a_hung_agent_as_down(tmp_path):
    # cells: cert-probe-timeout
    # The Match exec probe of the offline route: an answering agent (keys or none) is up; a dead one or
    # one whose ssh-add hangs is down within the probe's time limit, so ssh falls through, never hangs.
    import os
    import subprocess
    import time
    from ttp import bridge_cert
    path, socks = _bridge_stub_agents(tmp_path, "a")
    probe = bridge_cert.agent_up("a.sock")
    env = dict(os.environ, PATH=path, HOME=str(tmp_path))

    def up():
        (tmp_path / "a.sock.up").unlink(missing_ok=True)   # each state asks the agent (no cached answer)
        t0 = time.monotonic()
        rc = subprocess.run(["sh", "-c", probe], env=env, stdin=subprocess.DEVNULL, timeout=30).returncode
        return rc == 0, time.monotonic() - t0
    assert up()[0]
    (tmp_path / "a.sock.empty").write_text("")
    assert up()[0]
    (tmp_path / "a.sock.empty").unlink()
    (tmp_path / "a.sock.dead").write_text("")
    assert not up()[0]
    (tmp_path / "a.sock.dead").unlink()
    (tmp_path / "a.sock.hang").write_text("")
    ok, took = up()
    assert not ok and took < bridge_cert.PROBE_S + 3
    for s in socks:
        s.close()


@pytest.mark.needs_forked_runner
def test_bridge_cert_agent_probe_reuses_a_healthy_answer_briefly(tmp_path):
    # cells: cert-probe-cache
    # ssh runs the probe at every config parse (twice per bridged host, multiplexed clients too): a burst
    # of 20 ssh calls asks the agent once, not 20 times; a down agent is never cached, a garbled or old
    # cache entry is ignored, and the probe still has no double quotes, backslashes or percent signs.
    import os
    import subprocess
    from ttp import bridge_cert
    path, socks = _bridge_stub_agents(tmp_path, "a")
    log = tmp_path / "asks"
    real = tmp_path / "bin" / "ssh-add"
    (tmp_path / "bin" / "ssh-add.real").write_text(real.read_text())
    (tmp_path / "bin" / "ssh-add.real").chmod(0o755)
    real.write_text(f'#!/bin/sh\necho x >> {log}\nexec {tmp_path}/bin/ssh-add.real "$@"\n')
    probe = bridge_cert.agent_up("a.sock")
    assert not any(c in probe for c in '"\\') and '%%' not in probe   # match_quote doubles % for ssh
    env = dict(os.environ, PATH=path, HOME=str(tmp_path))

    def up():
        return subprocess.run(["sh", "-c", probe], env=env, stdin=subprocess.DEVNULL, timeout=30).returncode == 0

    def asks():
        return len(log.read_text().splitlines()) if log.exists() else 0
    assert all(up() for _ in range(20))
    assert asks() == 1 and (tmp_path / "a.sock.up").is_file()
    (tmp_path / "a.sock.up").write_text("garbage\n")
    assert up() and asks() == 2
    (tmp_path / "a.sock.up").write_text("1\n")   # long expired
    assert up() and asks() == 3
    (tmp_path / "a.sock.up").unlink()
    (tmp_path / "a.sock.dead").write_text("")
    assert not up() and not up() and asks() == 5
    assert not (tmp_path / "a.sock.up").exists()
    assert not list(tmp_path.glob("a.sock.up.*"))
    for s in socks:
        s.close()


def _bridge_alive(pid):
    """A process that still runs (a zombie has ended)."""
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_bridge_remote_command_reports_its_end(tmp_path):
    # cells: relay-end-marker
    # tagged()'s EXIT trap writes the remote command's exit code as its last stderr line and keeps that code.
    import os
    import subprocess
    from ttp import bridge_relay
    for tail, rc in (("exit 5", 5), ("true", 0)):
        cmd = bridge_relay.tagged(["ssh", "--", "box-a", tail], "aaaaaaaaaaaa/box-a/auto/0001")[-1]
        r = subprocess.run(["sh", "-c", cmd], env=dict(os.environ, XDG_CACHE_HOME=str(tmp_path)),
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == rc and r.stderr.splitlines()[-1] == f"ttp-bridge-end {rc}"
        assert bridge_relay.END.match(r.stderr.splitlines()[-1])


def test_bridge_ssh_left_up_after_its_remote_command_is_ended_and_reconnects(tmp_path, monkeypatch, capfd):
    # cells: relay-linger-kill
    # The remote command ended, but ssh stays up (and ignores SIGTERM): the relay ends its whole
    # process group (SIGKILL after the grace) and exits with the command's code to the service.
    import time
    from ttp import bridge_relay
    monkeypatch.setattr(bridge_relay, "END_GRACE_S", 0.3)
    monkeypatch.setattr(bridge_relay, "KILL_GRACE_S", 0.5)
    argv = _fake_relay_ssh(tmp_path / "s", ["linger"])
    t0 = time.monotonic()
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 5 and len(_calls(tmp_path / "s")) == 1 and time.monotonic() - t0 < 30
    kid = int((tmp_path / "s" / "kid.pid").read_text())
    assert _bridge_wait(lambda: not _bridge_alive(kid), 10)   # the group went with it
    err = capfd.readouterr().err
    assert "the remote command ended (exit 5) but ssh stayed up" in err
    assert "ttp-bridge-end" not in err   # the marker is read, not passed through


@pytest.mark.needs_forked_runner
def test_bridge_hung_local_agent_keeps_the_session_and_logs_once_each_way(tmp_path, monkeypatch, capfd):
    # cells: relay-agent-hang, relay-agent-recovers
    # The local agent the session forwards stops answering (ssh-add -l hangs past its timeout, twice):
    # the relay logs why once and keeps the running ssh; once the agent answers again it logs that once.
    import shutil
    import threading
    from ttp import bridge_relay
    path, socks = _bridge_stub_agents(tmp_path, "a")
    monkeypatch.setenv("PATH", path)
    assert os.path.dirname(shutil.which("ssh-add")) == str(tmp_path / "bin")
    monkeypatch.setenv("FAKE_HOLD_S", "5")
    for k, v in (("LOCAL_CHECK_S", 0.2), ("LOCAL_TIMEOUT_S", 0.5), ("LOCAL_RECHECK_S", 0.1), ("LOCAL_BACKOFF_S", 0.4)):
        monkeypatch.setattr(bridge_relay, k, v)
    sock = tmp_path / "a.sock"
    hang = tmp_path / "a.sock.hang"
    hang.write_text("")
    argv = _fake_relay_ssh(tmp_path / "s", ["hold"], agent=str(sock))
    threading.Timer(2.5, hang.unlink).start()
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 0 and len(_calls(tmp_path / "s")) == 1
    err = capfd.readouterr().err
    assert err.count("the local agent this session forwards stopped answering (ssh-add -l got no answer") == 1
    assert "the session stays up" in err and err.count("answers again") == 1
    for s in socks:
        s.close()


@pytest.mark.needs_forked_runner
def test_bridge_a_failed_transport_or_forward_still_ends_the_session_while_the_agent_is_down(tmp_path, monkeypatch, capfd):
    # cells: relay-transport-fails, relay-forward-fails-agent-down
    import shutil
    from ttp import bridge_relay
    path, socks = _bridge_stub_agents(tmp_path, "a")
    monkeypatch.setenv("PATH", path)
    assert os.path.dirname(shutil.which("ssh-add")) == str(tmp_path / "bin")
    (tmp_path / "a.sock.dead").touch()
    relay = ["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--"]
    argv = _fake_relay_ssh(tmp_path / "s", ["drop", "ok"], agent=str(tmp_path / "a.sock"))
    assert bridge_relay.main([*relay, *argv]) == 255 and len(_calls(tmp_path / "s")) == 1   # exits to the service
    argv = _fake_relay_ssh(tmp_path / "t", ["fwd", "ok"], agent=str(tmp_path / "a.sock"))
    assert bridge_relay.main([*relay, *argv]) == 0
    calls = _calls(tmp_path / "t")
    assert sum("ttp-bridge-clean" in c[-1] for c in calls) == 1 and len(calls) == 3   # cleanup, then the redial
    for s in socks:
        s.close()


@pytest.mark.needs_forked_runner
def test_bridge_healthy_local_agent_leaves_the_session_alone(tmp_path, monkeypatch, capfd):
    # cells: relay-agent-healthy
    from ttp import bridge_relay
    path, socks = _bridge_stub_agents(tmp_path, "a")
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("FAKE_HOLD_S", "2")
    monkeypatch.setattr(bridge_relay, "LOCAL_CHECK_S", 0.2)
    monkeypatch.setattr(bridge_relay, "LOCAL_TIMEOUT_S", 2.0)
    argv = _fake_relay_ssh(tmp_path / "s", ["hold"], agent=str(tmp_path / "a.sock"))
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 0 and len(_calls(tmp_path / "s")) == 1
    assert "stopped answering" not in capfd.readouterr().err
    for s in socks:
        s.close()


def test_bridge_relay_reads_the_forwarded_agent_socket(monkeypatch):
    # cells: relay-agent-socket
    from ttp import bridge_relay
    env = {"SSH_AUTH_SOCK": "/run/agent.sock", "OTHER": "/run/other.sock", "HOME": "/home/u"}
    def fa(v):
        return bridge_relay.forwarded_agent(["ssh", "-o", f"ForwardAgent={v}", "--", "box", "true"], env)
    assert fa("/a/b.sock") == "/a/b.sock" and fa("yes") == "/run/agent.sock" and fa("no") == ""
    assert fa("${TTP_BRIDGE_AGENT}") == "/run/agent.sock" and fa("$OTHER") == "/run/other.sock"
    assert bridge_relay.forwarded_agent(["ssh", "--", "box", "-o ForwardAgent=/x"], env) == ""


def _bridge_watch_setup(env, tmp_path, monkeypatch, block=None):
    """A daemon and an ssh config whose bridge block names one stub agent link (`auto`); the link is dead
    while `<tmp>/auto.sock.dead` exists. Returns (project, daemon, config, eps(), chat())."""
    from ttp import bridge
    from ttp.daemon import Daemon
    path, _socks = _bridge_stub_agents(tmp_path, "auto")
    monkeypatch.setenv("PATH", path)
    link = str(tmp_path / "auto.sock")
    cfg = tmp_path / "ssh-config"
    cfg.write_text(block or f"{bridge.BEGIN}\nHost build-a\n  IdentityAgent {link}\n{bridge.END}\n")
    p = make(env)
    d = Daemon(p.base)
    key = "bridge-agent:auto"

    def eps():
        return p.db.q("SELECT * FROM alerts WHERE key=? ORDER BY id", (key,))

    def chat():
        return [m for m in p.db.q("SELECT * FROM messages WHERE ref=? AND direction='out'", (key,))
                if m["channel"] == "chat"]
    return p, d, cfg, eps, chat


@pytest.mark.needs_forked_runner
def test_bridge_host_watch_shows_a_status_line_at_once_then_alerts_after_an_hour_and_clears(env, tmp_path, monkeypatch):
    # cells: host-status-line, host-alert-after-hour, host-clear-steady, host-quiet
    from ttp import alerts, bridge, bridgewatch
    link = str(tmp_path / "auto.sock")
    block = (f"Host other\n  IdentityAgent {tmp_path / 'elsewhere.sock'}\n\n{bridge.BEGIN}\n\n"
             f"Host build-a ba\n  HostName 127.0.0.1\n  IdentityAgent {link}\n\n"
             f"Host build-b\n  IdentityAgent {link}\n{bridge.END}\n")
    p, d, cfg, eps, chat = _bridge_watch_setup(env, tmp_path, monkeypatch, block)
    assert bridgewatch.links(cfg.read_text()) == {link: ["build-a", "ba", "build-b"]}
    key = "bridge-agent:auto"
    now = time.time()
    assert bridgewatch.check(d, now, cfg) == [] and not p.db.q("SELECT id FROM alerts")   # answers: quiet
    (tmp_path / "auto.sock.dead").touch()
    assert bridgewatch.check(d, now + 60, cfg) == []   # the first failed check: a low status line at once
    assert len(eps()) == 1 and eps()[0]["severity"] == "low" and not chat()
    assert alerts.holds(p.db, key, now + 60, now + 70)   # the line stays up while the link is down
    for t in range(120, 3600, 60):   # down nearly an hour: the one line, no chat post
        assert bridgewatch.check(d, now + t, cfg) == []
    assert len(eps()) == 1 and not chat()
    assert bridgewatch.check(d, now + 60 + 3600, cfg) == [key]   # down an hour: the user is told once, normal
    sent = chat()
    assert len(sent) == 1 and sent[0]["severity"] == "normal" and sent[0]["kind"] == "alert"
    t = sent[0]["text"]
    assert "auto agent" in t and "none" not in t and "build-a, ba, build-b" in t
    assert "workstation is down and reconnects by itself" in t
    assert "127.0.0.1" not in t and "VPN" not in t
    assert bridgewatch.check(d, now + 5400, cfg) == [] and len(chat()) == 1   # once per outage
    (tmp_path / "auto.sock.dead").unlink()
    assert bridgewatch.check(d, now + 5460, cfg) == []   # one good probe: not cleared yet
    assert not any(e["cleared"] for e in eps()) and alerts.holds(p.db, key, now + 60, now + 5470)
    for t in range(5520, 5460 + 15 * 60, 60):
        bridgewatch.check(d, now + t, cfg)
    assert not any(e["cleared"] for e in eps())
    assert bridgewatch.check(d, now + 5460 + 15 * 60, cfg) == []   # answered steadily for 15 min: cleared
    assert all(e["cleared"] for e in eps())
    assert not alerts.holds(p.db, key, now + 121, now + 6500)
    assert not p.db.kv(bridgewatch.STATE_KEY, {})
    assert len([m for m in chat() if m["kind"] == "alert"]) == 1


@pytest.mark.needs_forked_runner
def test_bridge_host_watch_a_ten_minute_flap_posts_nothing_to_the_chat(env, tmp_path, monkeypatch):
    # cells: host-short-drop, host-flap-one-outage
    from ttp import alerts, bridgewatch
    p, d, cfg, eps, chat = _bridge_watch_setup(env, tmp_path, monkeypatch)
    key = "bridge-agent:auto"
    now = time.time()
    dead = tmp_path / "auto.sock.dead"
    # The 11-12 pattern: down 4 min, back 5, down 1, back 3, down 2 min, then steady.
    for start, end, down in [(0, 240, 1), (240, 540, 0), (540, 600, 1), (600, 780, 0), (780, 900, 1),
                             (900, 1140, 0)]:
        dead.touch() if down else dead.unlink(missing_ok=True)
        for s in range(start, end, 60):
            assert bridgewatch.check(d, now + s, cfg) == []
    assert len(eps()) == 1 and not chat()   # one quiet line for the whole flap
    st = p.db.kv(bridgewatch.STATE_KEY, {})
    rec = next(iter(st.values()))
    assert rec["since"] == now and rec["flaps"] == 2   # the clock was never reset
    assert alerts.holds(p.db, key, now, now + 1000)
    for s in range(1140, 900 + 15 * 60 + 60, 60):   # steady from 15:00 on: cleared quietly at 30:00
        bridgewatch.check(d, now + s, cfg)
    assert all(e["cleared"] for e in eps()) and not chat()
    assert not p.db.q("SELECT id FROM messages WHERE ref=? AND channel='chat'", (key,))


@pytest.mark.needs_forked_runner
def test_bridge_host_watch_a_flapping_outage_alerts_once_by_its_first_drop(env, tmp_path, monkeypatch):
    # cells: host-flap-keeps-clock, host-threshold-setting
    from ttp import alerts, bridgewatch
    p, d, cfg, eps, chat = _bridge_watch_setup(env, tmp_path, monkeypatch)
    key = "bridge-agent:auto"
    now = time.time()
    dead = tmp_path / "auto.sock.dead"
    # Down 10 min, back 10 min, down again: never down an hour straight, but one outage past an hour.
    t = 0
    while t <= 3600 + 60:
        if (t // 600) % 2 == 0:
            dead.touch()
        else:
            dead.unlink(missing_ok=True)
        bridgewatch.check(d, now + t, cfg)
        t += 60
    assert [m["severity"] for m in chat() if m["kind"] == "alert"] == ["normal"]
    assert "brief return" in chat()[0]["text"]
    assert len(eps()) == 1
    assert bridgewatch.after_s({}) == 3600 and bridgewatch.steady_s({}) == 15 * 60
    assert bridgewatch.after_s({"bridge": {"agent_alert_after_min": "x"}}) == 3600
    assert bridgewatch.after_s({"bridge": {"agent_alert_after_min": 0}}) == bridgewatch.FLOOR_S
    d.cfg = {**d.cfg, "bridge": {"agent_alert_after_min": 5, "agent_steady_min": 3}}
    dead.unlink(missing_ok=True)
    for s in range(3720, 3720 + 4 * 60, 60):   # steady for 3 min (the setting): cleared
        bridgewatch.check(d, now + s, cfg)
    assert all(e["cleared"] for e in eps())
    dead.touch()
    bridgewatch.check(d, now + 4000, cfg)
    assert bridgewatch.check(d, now + 4000 + 301, cfg) == [key]   # a new outage, past the 5 min set here
    assert not alerts.holds(p.db, "bridge-agent:none", now, now + 5000)


@pytest.mark.needs_forked_runner
def test_bridge_host_watch_reads_an_older_state_record(env, tmp_path, monkeypatch):
    # cells: host-old-record
    from ttp import bridgewatch
    p, d, cfg, eps, chat = _bridge_watch_setup(env, tmp_path, monkeypatch)
    now = time.time()
    link = str(tmp_path / "auto.sock")
    p.db.set_kv(bridgewatch.STATE_KEY, {link: {"since": now - 7200, "stage": 3, "alerted": True}})
    (tmp_path / "auto.sock.dead").touch()
    assert bridgewatch.check(d, now, cfg) == [] and not chat()   # told under the older stages: not again
    assert p.db.kv(bridgewatch.STATE_KEY, {})[link]["stage"] == 2


@pytest.mark.needs_forked_runner
def test_bridge_host_watch_skips_ssh_identityagent_keywords(env, tmp_path, monkeypatch):
    # cells: host-real-name
    from ttp import bridge, bridgewatch
    from ttp.daemon import Daemon
    path, _socks = _bridge_stub_agents(tmp_path, "auto")
    monkeypatch.setenv("PATH", path)
    link = str(tmp_path / "auto.sock")
    cfg = tmp_path / "ssh-config"
    # The offline-cert fallback writes `IdentityAgent none` inside the block; ssh also takes
    # SSH_AUTH_SOCK and an environment variable. None of them is a bridge link.
    cfg.write_text(f"{bridge.BEGIN}\nHost build-a\n  IdentityAgent {link}\n\nHost cert-a\n  IdentityAgent none\n\n"
                   f"Host cert-b\n  IdentityAgent \"none\"\n\nHost login\n  IdentityAgent SSH_AUTH_SOCK\n\n"
                   f"Host envy\n  IdentityAgent $MY_AGENT\n{bridge.END}\n")
    assert bridgewatch.links(cfg.read_text()) == {link: ["build-a"]}
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    (tmp_path / "auto.sock.dead").touch()
    bridgewatch.check(d, now, cfg)
    assert bridgewatch.check(d, now + 3600 + 1, cfg) == ["bridge-agent:auto"]
    assert not p.db.q("SELECT id FROM alerts WHERE key LIKE '%none%' OR key LIKE '%SSH_AUTH%'")


def _fake_launchctl(tmp_path, monkeypatch, fails):
    """A `launchctl` on PATH (never the real one) answering like launchd: its first `fails` bootstraps (None:
    all) fail with error 5 as right after a bootout; `print` shows a loaded job running. Returns its call log."""
    bin_ = tmp_path / "fakebin"
    bin_.mkdir()
    log = tmp_path / "launchctl.calls"
    (bin_ / "launchctl").write_text(f"""#!/bin/sh
d={shlex.quote(str(tmp_path))}
echo "$*" >> "$d/launchctl.calls"
case "$1" in
  bootout) rm -f "$d/loaded" ;;
  bootstrap)
    n=$(cat "$d/failed" 2>/dev/null || echo 0)
    if [ {-1 if fails is None else fails} -lt 0 ] || [ "$n" -lt {0 if fails is None else fails} ]; then
      echo $((n+1)) > "$d/failed"; echo "Bootstrap failed: 5: Input/output error" >&2; exit 5
    fi
    touch "$d/loaded" ;;
  print) [ -e "$d/loaded" ] || exit 113; echo "	state = running" ;;
esac
exit 0
""")
    (bin_ / "launchctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    from ttp import service
    monkeypatch.setattr(service, "BOOTSTRAP_RETRY_S", 0)
    return lambda: log.read_text().splitlines() if log.exists() else []


def _restarting_bridge(tmp_path, monkeypatch):
    """A bridge config with box-1's session installed at an older command (so a refresh restarts it) and a
    box that answers the status probe with its link and port up. Returns the config path."""
    import json
    import plistlib
    from ttp import bridge
    monkeypatch.delenv("TTP_TEST_NO_BRIDGE_REFRESH", raising=False)
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    conf = tmp_path / "bridge.json"
    conf.write_text(json.dumps({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}}))
    f = tmp_path / "Library" / "LaunchAgents" / f"{bridge.label('box-1', 'auto')}.plist"
    f.parent.mkdir(parents=True)
    f.write_bytes(plistlib.dumps(bridge.launchd_plist("box-1", "auto", ["ssh", "an-older-command"])))
    monkeypatch.setattr(bridge, "_run_box", lambda box, script, *a, **k: subprocess.CompletedProcess(
        [], 0, "block yes\nagent auto up 1\nup 2301\n", ""))
    from ttp import bridge_watch
    monkeypatch.setattr(bridge_watch, "install", lambda platform=None: "unchanged")
    return conf


def test_bridge_restart_retries_launchd_error_5_and_checks_the_links(tmp_path, monkeypatch):
    # cells: bootstrap-retry
    from ttp import bridge
    calls = _fake_launchctl(tmp_path, monkeypatch, fails=1)
    conf = _restarting_bridge(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    out, rc = bridge.refresh_checked("darwin", conf, wait_s=0)
    assert [c.split()[0] for c in calls() if not c.startswith("print")] == ["bootout", "bootstrap", "bootstrap"]
    assert rc == 0 and out[0] == "bridge box-1 auto: service command changed; launchd agent started", out
    assert out[1].startswith("bridge status: box-1 auto: OK (session running; agent link up, 1 key(s)"), out


def test_upgrade_fails_naming_the_links_a_bridge_restart_left_down(env, tmp_path, monkeypatch):
    # cells: upgrade-bridge-down
    import contextlib
    import io
    from ttp import bridge, cli, service
    p = make(env)
    calls = _fake_launchctl(tmp_path, monkeypatch, fails=None)
    conf = _restarting_bridge(tmp_path, monkeypatch)
    real = bridge.refresh_checked

    def checked():
        with monkeypatch.context() as m:   # only the bridge's own files live in the test's HOME
            m.setenv("HOME", str(tmp_path))
            return real("darwin", conf, wait_s=0)
    monkeypatch.setattr(bridge, "refresh_checked", checked)
    monkeypatch.setattr(service, "restart", lambda p, **kw: "restarted")
    monkeypatch.setattr(cli, "_upgrade", lambda *a, **k: None)   # the template merge is not under test
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), pytest.raises(SystemExit) as e:
        cli.main(["upgrade", p.name])
    assert e.value.code == 1, (out.getvalue(), err.getvalue())
    assert [c for c in calls() if c.startswith("bootstrap")] and all(
        c.split()[0] in ("bootout", "bootstrap", "print") for c in calls())
    assert sum(c.startswith("bootstrap") for c in calls()) == service.BOOTSTRAP_TRIES
    said = out.getvalue()
    assert "bridge status: box-1 auto: DOWN (session stopped" in said, said
    assert ("bridge: still down after its restart: box-1 auto (launchd refused it: Bootstrap failed: 5: "
            "Input/output error)") in said, said
    assert "the access bridge is still down after its restart" in err.getvalue()


def test_bridge_agent_alert_grace_min_is_retired_and_an_upgrade_drops_it(env):
    """0.2.1158 replaced bridge.agent_alert_grace_min with agent_alert_after_min and agent_steady_min: `ttp
    config` names the retirement and `ttp upgrade` removes the key from project.json, keeping the rest."""
    from ttp import cli
    from ttp.project import unknown_key_hint
    hint = unknown_key_hint("bridge.agent_alert_grace_min")
    assert hint and "retired" in hint and "agent_alert_after_min" in hint and "agent_steady_min" in hint
    assert unknown_key_hint("bridge.agent_alert_after_min") is None and unknown_key_hint("bridge.agent_steady_min") is None
    p = make(env)
    raw = p.raw_config()
    raw.setdefault("bridge", {}).update({"agent_alert_grace_min": 60, "agent_steady_min": 20})
    p.config_path.write_text(json.dumps(raw))
    notes = cli._drop_retired_keys(p)
    assert len(notes) == 1 and "bridge.agent_alert_grace_min" in notes[0], notes
    assert p.raw_config()["bridge"] == {"agent_steady_min": 20}
    assert cli._drop_retired_keys(p) == [], "a rerun is a no-op"


def test_bridge_session_record_is_written_private_and_outlives_its_command(tmp_path):
    # cells: session-record
    # The tagged remote command run here by sh, as the box's login shell would, under a temp cache dir.
    # Its parent (this test, standing in for the session's sshd) still runs: the record stays after it.
    import os
    import subprocess
    from ttp import bridge_relay
    cache = tmp_path / "cache"
    seen = tmp_path / "seen"
    for tail, rc in ((f'cat "$ttp_rec" > {seen}; stat -c %a "$ttp_rec" >> {seen}; echo "$$" >> {seen}', 0),
                     ("exit 3", 3)):
        cmd = bridge_relay.tagged(["ssh", "--", "box-a", tail], "aaaaaaaaaaaa/box a/auto/0001")[-1]
        r = subprocess.run(["sh", "-c", cmd], env=dict(os.environ, XDG_CACHE_HOME=str(cache)), timeout=30,
                           stderr=subprocess.PIPE, text=True)
        assert r.returncode == rc and r.stderr.splitlines()[-1] == f"ttp-bridge-end {rc}"
        assert [f.name for f in (cache / "tt-project").iterdir()] == ["bridge-aaaaaaaaaaaa+box_a+auto+0001.pid"]
    sshd_pid, shell_pid, start, mode, own = seen.read_text().split()
    assert sshd_pid == str(os.getpid()) and shell_pid == own and mode == "600"
    assert start == _start_time(os.getpid())


def test_bridge_session_drops_earlier_records_whose_pids_are_all_gone(tmp_path):
    # cells: session-record-prune
    # A record stays after its session: the next session of the same tag drops it once both
    # pids are gone, with no forward failure; a record naming a live pid and another tag's stay.
    import os
    import subprocess
    from ttp import bridge_relay
    dead = subprocess.Popen(["true"])
    dead.wait()
    recs = tmp_path / "cache" / "tt-project"
    recs.mkdir(parents=True)
    mine = "bridge-aaaaaaaaaaaa+box-a+auto+"
    (recs / f"{mine}0001.pid").write_text(f"{dead.pid} {dead.pid}\n")
    (recs / f"{mine}0002.pid").write_text(f"{dead.pid} {os.getpid()}\n")
    (recs / f"bridge-aaaaaaaaaaaa+box-b+auto+0003.pid").write_text(f"{dead.pid} {dead.pid}\n")
    cmd = bridge_relay.tagged(["ssh", "--", "box-a", "true"], "aaaaaaaaaaaa/box-a/auto/0004")[-1]
    r = subprocess.run(["sh", "-c", cmd], env=dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache")), timeout=30)
    assert r.returncode == 0
    assert sorted(f.name for f in recs.iterdir()) == [f"{mine}0002.pid", f"{mine}0004.pid",   # 0004: the new one
                                                      "bridge-aaaaaaaaaaaa+box-b+auto+0003.pid"]


def test_bridge_box_cleanup_reads_session_records_and_spares_reused_pids(tmp_path):
    # cells: record-cleanup
    # The box's sshd made the stale session non-dumpable: ss shows no pid for its port (a fake ss says
    # nothing), so only its record finds it. A record whose pids are all dead is dropped; a record
    # naming a live pid (another program, another account, our own sshd) stays, and its processes
    # are left alone; another computer's record stays.
    import shlex
    import subprocess
    tag = "ttp-bridge-tag=aaaaaaaaaaaa/box-a/auto/"
    procs = []
    try:
        stale = _sshd_up(subprocess.Popen(["bash", "-c", 'exec -a "sshd: u@notty" bash -c ' + shlex.quote(
            f"sh -c ': {tag}0001; sleep 300; :' & wait")]), child=True)
        procs.append(stale)
        procs.append(reused := subprocess.Popen(["sleep", "300"]))
        procs.append(other := _fake_sshd())
        dead = subprocess.Popen(["true"])
        dead.wait()
        recs = tmp_path / "cache" / "tt-project"
        recs.mkdir(parents=True)
        mine = "bridge-aaaaaaaaaaaa+box-a+auto+"
        for sid, pids in (("0001", f"{stale.pid} {stale.pid + 1}"), ("0002", f"{reused.pid} {reused.pid}"),
                          ("0003", f"{other.pid} {other.pid}"), ("0004", f"{dead.pid} {dead.pid}")):
            (recs / f"{mine}{sid}.pid").write_text(pids + "\n")
        (recs / "bridge-bbbbbbbbbbbb+box-a+auto+0005.pid").write_text(f"{stale.pid} 1\n")
        out = _box_cleanup(tmp_path, [], other=other.pid)
        assert [ln.split()[:3] for ln in out if ln.startswith("ended")] == [["ended", "rec", str(stale.pid)]]
        assert f"kept rec {reused.pid} not an sshd session" in out
        assert f"kept rec {other.pid} another account" in out
        assert not any(f" {dead.pid} " in f" {ln} " for ln in out)
        mine_left = sorted(f.name for f in recs.iterdir() if f.name.startswith("bridge-aaaaaaaaaaaa"))
        # 0001: its sshd was live when read, the next cleanup or session drops it; 0002/0003 name a
        # live pid (a reused one, another account's); 0004's pids are all dead: dropped.
        assert mine_left == ["bridge-aaaaaaaaaaaa+box-a+auto+0001.pid", "bridge-aaaaaaaaaaaa+box-a+auto+0002.pid",
                             "bridge-aaaaaaaaaaaa+box-a+auto+0003.pid"]
        stale.wait(timeout=10)
        assert reused.poll() is None and other.poll() is None
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()


def test_bridge_box_cleanup_keeps_a_record_with_one_dead_and_one_live_pid(tmp_path):
    # cells: record-cleanup
    # A record is dropped only when every pid it names is gone: one live pid, here the second,
    # keeps the record, and nothing is ended.
    import os
    import subprocess
    from ttp import bridge_relay
    dead = subprocess.Popen(["true"])
    dead.wait()
    live = subprocess.Popen(["sleep", "300"])
    try:
        recs = tmp_path / "cache" / "tt-project"
        recs.mkdir(parents=True)
        name = "bridge-aaaaaaaaaaaa+box-a+auto+0001.pid"
        (recs / name).write_text(f"{dead.pid} {live.pid}\n")
        bin_ = tmp_path / "bin"
        bin_.mkdir()
        (bin_ / "ss").write_text("#!/bin/sh\nexit 0\n")
        (bin_ / "ss").chmod(0o755)
        env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", XDG_CACHE_HOME=str(tmp_path / "cache"))
        r = subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", "ttp-bridge-tag=aaaaaaaaaaaa/box-a/auto/",
                            "bridge-aaaaaaaaaaaa+box-a+auto+", "", "0", "2301"],
                           capture_output=True, text=True, env=env, timeout=30)
        assert not [ln for ln in r.stdout.splitlines() if ln.startswith("ended")]
        assert (recs / name).exists()          # the live second pid keeps the record
        assert live.poll() is None
    finally:
        if live.poll() is None:
            live.kill()
            live.wait()


def test_bridge_box_cleanup_ends_a_recorded_sshd_whose_session_command_ended(tmp_path):
    # cells: record-sshd-outlives-command
    # A reset session: its remote command ran and exited, but its sshd stays, holding the forward port,
    # with ss hiding its pid and no agent link. The record the command left still names that sshd with
    # its start time: the cleanup ends it, and the port is free for the redial.
    import os
    import shlex
    import subprocess
    import sys
    import time
    from ttp import bridge_relay
    cmd = bridge_relay.tagged(["ssh", "--", "box-a", "true"], "aaaaaaaaaaaa/box-a/auto/0001")[-1]
    code = "import subprocess, sys, time; subprocess.run(['sh', '-c', sys.argv[1]]); time.sleep(300)"
    rec = tmp_path / "cache" / "tt-project" / "bridge-aaaaaaaaaaaa+box-a+auto+0001.pid"
    stale = subprocess.Popen(["bash", "-c", f'exec -a "sshd: u@notty" {shlex.quote(sys.executable)} -c '
                              f'{shlex.quote(code)} {shlex.quote(cmd)}'],
                             env=dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache")))
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not (rec.exists() and len(rec.read_text().split()) == 3
                                              and not subprocess.run(["pgrep", "-P", str(stale.pid)],
                                                                     capture_output=True).stdout):
            time.sleep(0.1)
        assert rec.read_text().split()[0] == str(stale.pid)   # the command is gone; its record names the sshd
        out = _box_cleanup(tmp_path, [(2301, stale.pid, 0)])
        assert [ln.split()[:3] for ln in out if ln.startswith("ended")] == [["ended", "rec", str(stale.pid)]]
        assert not [ln for ln in out if ln.startswith("held")]
        assert stale.wait(timeout=10) is not None
    finally:
        if stale.poll() is None:
            stale.kill()
            stale.wait()


def test_bridge_box_cleanup_spares_a_record_naming_a_reused_pid_another_account_or_agent(tmp_path):
    # cells: record-sshd-spared
    # Records the cleanup must not act on: a start time that is not the process's (its pid was reused
    # by another sshd), another account's process, and another agent's or computer's record that names
    # a live sshd with its right start time. Nothing is ended and those processes keep running.
    procs = []
    try:
        for _ in range(3):
            procs.append(_fake_sshd())
        reused, other_agent, other_account = procs
        recs = tmp_path / "cache" / "tt-project"
        recs.mkdir(parents=True)
        mine = "bridge-aaaaaaaaaaaa+box-a+auto+"
        (recs / f"{mine}0001.pid").write_text(f"{reused.pid} {reused.pid + 1} {int(_start_time(reused.pid)) + 1}\n")
        (recs / f"{mine}0002.pid").write_text(f"{other_account.pid} {other_account.pid} {_start_time(other_account.pid)}\n")
        for name in ("bridge-aaaaaaaaaaaa+box-a+other+0003.pid", "bridge-bbbbbbbbbbbb+box-a+auto+0004.pid"):
            (recs / name).write_text(f"{other_agent.pid} {other_agent.pid + 1} {_start_time(other_agent.pid)}\n")
        out = _box_cleanup(tmp_path, [(2301, "-", 0)], other=other_account.pid)
        assert not [ln for ln in out if ln.startswith("ended")]
        assert f"kept rec {reused.pid} a reused pid" in out
        assert f"kept rec {other_account.pid} another account" in out
        assert not any(f" {other_agent.pid} " in f" {ln} " for ln in out)
        assert "held 2301 ?" in out
        assert reused.poll() is None and other_agent.poll() is None and other_account.poll() is None
        assert len(list(recs.iterdir())) == 4
    finally:
        for p in procs:
            p.kill()
            p.wait()


_FAKE_SS = """#!/bin/sh
# Rows of ROWS (port, pid or -, 1 when ss may show the pid) whose pid still runs (a zombie has ended).
while read -r port pid vis; do
  [ "$pid" = - ] || case "$(ps -o stat= -p "$pid" 2>/dev/null)" in ''|*Z*) continue;; esac
  u=; case "$1" in *p*) [ "$vis" = 1 ] && u=" users:((\\"sshd\\",pid=$pid,fd=9))";; esac
  echo "LISTEN 0 128 127.0.0.1:$port 0.0.0.0:*$u"
done < ROWS
"""


def _start_time(pid):
    """A process's start time in clock ticks, /proc/<pid>/stat field 22, as the box-side record keeps it."""
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(") ", 1)[1].split()[19]


def _sshd_up(proc, child=False):
    """proc once it runs under its sshd name (its exec done) and, with child, has started its session command;
    one that never does is killed, not left running."""
    import subprocess

    def up():
        try:
            name = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
        except OSError:
            return False
        return name.startswith(b"sshd") and (not child or bool(subprocess.run(
            ["pgrep", "-P", str(proc.pid)], capture_output=True).stdout.strip()))
    if not _wait_for(up):
        proc.kill()
        proc.wait()
        raise AssertionError(f"pid {proc.pid} never came up as an sshd session")
    return proc


def _fake_sshd(ignore_term=False):
    """A process named like an sshd session with no child (its session command already ended)."""
    import shlex
    import subprocess
    import sys
    code = ("import signal, time; " + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
            + "time.sleep(300)")
    return _sshd_up(subprocess.Popen(
        ["bash", "-c", f'exec -a "sshd: u@notty" {shlex.quote(sys.executable)} -c {shlex.quote(code)}']))


def _ps_shows_other_account(bin_, pid):
    """A `ps` in bin_ that shows pid under another account (one uid above ours), whatever this host shows."""
    import os
    import shutil
    (bin_ / "ps").write_text(f'#!/bin/sh\ncase " $* " in *" uid= -p {pid} "*) echo {os.getuid() + 1}; exit 0;; esac\n'
                             f'exec {shutil.which("ps")} "$@"\n')
    (bin_ / "ps").chmod(0o755)


def _box_cleanup(tmp_path, rows, link_pid=None, agent_rc=2, ports=("2301",), other=None):
    """Run the box cleanup with a fake ss (rows), a fake ssh-add (agent_rc) and, when link_pid is set,
    an agent link under a scratch HOME pointing at a live socket named agent.<link_pid>. With other, a
    `ps` that shows that pid under another account (one uid above ours), whether or not this host shows
    other accounts' processes at all. Its stdout lines."""
    import os
    import shutil
    import socket
    import subprocess
    import tempfile
    from ttp import bridge_relay
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (tmp_path / "rows").write_text("".join(f"{port} {pid} {vis}\n" for port, pid, vis in rows))
    (bin_ / "ss").write_text(_FAKE_SS.replace("ROWS", str(tmp_path / "rows")))
    (bin_ / "ssh-add").write_text(f"#!/bin/sh\necho agent >&2\nexit {agent_rc}\n")
    (bin_ / "ps").unlink(missing_ok=True)
    if other is not None:
        _ps_shows_other_account(bin_, other)
    for f in ("ss", "ssh-add"):
        (bin_ / f).chmod(0o755)
    home, sockdir, srv = tmp_path / "home", tempfile.mkdtemp(prefix="ttb"), None   # a short path: sockets fit
    (home / "links").mkdir(parents=True, exist_ok=True)
    try:
        if link_pid is not None:
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(os.path.join(sockdir, f"agent.{link_pid}"))
            os.symlink(os.path.join(sockdir, f"agent.{link_pid}"), home / "links" / "auto.sock")
        env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", HOME=str(home), XDG_CACHE_HOME=str(tmp_path / "cache"))
        r = subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", "ttp-bridge-tag=aaaaaaaaaaaa/box-a/auto/",
                            "bridge-aaaaaaaaaaaa+box-a+auto+", "~/links/auto.sock", "0", *ports],
                           capture_output=True, text=True, env=env, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()
    finally:
        if srv is not None:
            srv.close()
        shutil.rmtree(sockdir, ignore_errors=True)
        (home / "links" / "auto.sock").unlink(missing_ok=True)


def test_bridge_box_cleanup_ends_the_session_its_stale_agent_link_names(tmp_path):
    # cells: link-cleanup
    # The stale session's sshd is non-dumpable: ss lists its port with no pid, and it left no record.
    # The agent link still points at agent.<its pid>, whose agent no longer answers: that finds it.
    stale = _fake_sshd()
    try:
        out = _box_cleanup(tmp_path, [(2301, stale.pid, 0)], link_pid=stale.pid, agent_rc=2)
        assert [ln.split()[:3] for ln in out if ln.startswith("ended")] == [["ended", "link", str(stale.pid)]]
        assert not [ln for ln in out if ln.startswith("held")]   # the port is free again
        assert stale.wait(timeout=10) is not None
    finally:
        if stale.poll() is None:
            stale.kill()
            stale.wait()


def test_bridge_box_cleanup_ends_a_childless_port_owner_and_kills_it_while_the_port_stays_held(tmp_path):
    # cells: port-owner-cleanup, held-after-term
    # ss shows the pid on the port; the session's command already ended (no child), and it ignores
    # SIGTERM, so the port is still held after the grace: SIGKILL follows and the port is free.
    import signal
    stale = _fake_sshd(ignore_term=True)
    try:
        out = _box_cleanup(tmp_path, [(2301, stale.pid, 1)])
        assert [ln.split()[:3] for ln in out if ln.startswith("ended")] == [["ended", "2301", str(stale.pid)]]
        assert not [ln for ln in out if ln.startswith("held")]
        assert stale.wait(timeout=10) == -signal.SIGKILL
    finally:
        if stale.poll() is None:
            stale.kill()
            stale.wait()


def test_bridge_box_cleanup_refuses_live_agents_other_accounts_its_own_session_and_portless_pids(tmp_path):
    # cells: link-refusals, held-reported
    import os
    procs = []
    try:
        for _ in range(3):
            procs.append(_fake_sshd())
        # live: the link's agent answers (another computer's live session, say); bystander: an sshd of this
        # account that neither holds a port nor is linked; other: another account's, whose agent link no longer answers
        live, bystander, other = procs
        out = _box_cleanup(tmp_path, [(2301, live.pid, 0)], link_pid=live.pid, agent_rc=0)
        assert f"kept link {live.pid} its agent answers" in out and "held 2301 ?" in out
        assert not [ln for ln in out if ln.startswith("ended")] and live.poll() is None
        mine = _box_cleanup(tmp_path, [], link_pid=os.getpid())   # an ancestor of the cleanup
        assert mine == [f"kept link {os.getpid()} the cleanup's own session"]
        assert _box_cleanup(tmp_path, [], link_pid=other.pid, other=other.pid) == [f"kept link {other.pid} another account"]
        assert live.poll() is None and bystander.poll() is None and other.poll() is None
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()


def test_bridge_cleanup_that_leaves_a_port_held_is_a_failure_and_runs_again(tmp_path, capfd, monkeypatch):
    # cells: held-is-failure, held-retries
    from ttp import bridge_relay
    monkeypatch.setattr(bridge_relay, "CLEAN_RETRY_S", (0, 0, 0))
    monkeypatch.setenv("FAKE_HELD_N", "2")   # two cleanups leave the port held, the third frees it
    argv = _fake_relay_ssh(tmp_path / "s", ["fwd", "ok"])
    rc = bridge_relay.main(["--tag", "box-a/auto", "--link", "~/links/auto.sock", str(tmp_path / "relay" / "box-a.auto"),
                            "--", *argv])
    calls = _calls(tmp_path / "s")
    assert rc == 0 and [("ttp-bridge-clean" in c[-1]) for c in calls] == [False, True, True, True, False]
    assert calls[1][-1].endswith(" '~/links/auto.sock' 60 2301 2302")
    err = capfd.readouterr().err
    assert err.count("box-a: port 2301 is still held, by pid 4242") == 2
    assert err.count("cleaning up again in 0s before reconnecting") == 2
    monkeypatch.setenv("FAKE_HELD_N", "9")   # held every time: the relay exits for the service to restart it
    argv = _fake_relay_ssh(tmp_path / "t", ["fwd", "ok"])
    assert bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv]) == 255
    assert sum("ttp-bridge-clean" in c[-1] for c in _calls(tmp_path / "t")) == 4
    assert "the forward ports stay held after 4 cleanups; exiting" in capfd.readouterr().err


def test_bridge_status_says_could_not_check_when_the_probe_did_not_run(monkeypatch):
    # cells: status-unknown
    import subprocess
    from ttp import bridge
    cfg = _bridge_cfg()
    monkeypatch.setattr(bridge, "running", lambda *a, **k: True)
    for rc, out, err, want in (
            (255, "", "Connection timed out", "box-1: unreachable from here"),
            (124, "", "timed out after 40s", "box-1: could not check (link down or no answer; exit 124: timed out"),
            (1, "", "", "box-1: could not check (link down or no answer; exit 1)"),
            (0, "block no\nagent auto up 1\nup 2301\nup 2302\nagent git up 1\n", "",
             "box-1: the ssh config block is missing")):
        monkeypatch.setattr(bridge, "_run_box", lambda *a, **k: subprocess.CompletedProcess([], rc, out, err))
        lines, code = bridge.status(cfg, ["box-1"])
        assert code == 1 and lines[0].startswith(want), lines
        assert ("missing" in " ".join(lines)) == (out != "")


@pytest.mark.parametrize("platform", [None, "linux", "darwin"])
def test_bridge_status_requires_a_banner_and_classifies_a_dead_forward(monkeypatch, platform):
    # cells: banner-ok, far-side-unreachable, tunnel-down, no-listener, destination-timeout, missing-probe
    import subprocess
    from ttp import bridge, bridge_relay, bridge_watch
    cfg = _bridge_cfg()
    monkeypatch.setattr(bridge, "running", lambda *a, **k: True)
    probe = {"text": "down 2302", "far": "unreachable"}
    monkeypatch.setattr(bridge, "_run_box", lambda *a, **k: subprocess.CompletedProcess(
        [], 0, "block yes\nagent auto up 1\nagent git up 1\nup 2301\n" + probe["text"] + "\n", ""))
    class Conn:
        def settimeout(self, timeout):
            pass

        def recv(self, limit):
            if probe["far"] == "unknown":   # connected, but silent past the banner deadline
                raise TimeoutError("no banner")
            return b"SSH-2.0-OpenSSH\r\n" if probe["far"] == "up" else b"not ssh\n"

        def close(self):
            pass

    resolutions = []
    monkeypatch.setattr(bridge_watch, "dest_resolves", lambda h: resolutions.append(h) or probe["far"] != "unresolved")
    bound_calls = []

    def bound(*args, **kwargs):
        bound_calls.append(args)
        if probe["far"] == "unreachable":
            raise OSError("no route")
        if probe["far"] == "connect timeout":
            raise socket.timeout("timed out")
        return Conn()

    monkeypatch.setattr(bridge_relay, "bound_connect", bound)
    lines, code = bridge.status(cfg, ["box-1"], platform=platform)
    assert code == 1 and "build-a:2301 SSH banner ok" in lines[0]
    assert "build-b:2302 no SSH banner (far side unreachable from the bridge)" in lines[0]
    probe["far"] = "up"
    lines, code = bridge.status(cfg, ["box-1"], platform=platform)
    assert code == 1 and "build-b:2302 no SSH banner (tunnel down)" in lines[0]
    probe["text"] = "none 2302"
    for far in ("up", "unreachable", "unknown"):
        probe["far"] = far
        resolutions.clear()
        bound_calls.clear()
        lines, _ = bridge.status(cfg, ["box-1"], platform=platform)
        assert "build-b:2302 no SSH banner (tunnel down)" in lines[0]
        assert not resolutions and not bound_calls
    probe.update(text="down 2302", far="unresolved")
    bound_calls.clear()
    lines, _ = bridge.status(cfg, ["box-1"], platform=platform)
    assert "far side unreachable from the bridge" in lines[0] and not bound_calls and resolutions
    probe.update(text="down 2302", far="unknown")
    lines, _ = bridge.status(cfg, ["box-1"], platform=platform)
    assert "build-b:2302 no SSH banner (far-side probe timed out)" in lines[0]
    probe["far"] = "connect timeout"   # a box that is off or firewalled: the connect never finishes
    lines, _ = bridge.status(cfg, ["box-1"], platform=platform)
    assert "build-b:2302 no SSH banner (far side unreachable from the bridge)" in lines[0]
    probe["text"] = ""
    lines, _ = bridge.status(cfg, ["box-1"], platform=platform)
    assert "build-b:2302 SSH banner unknown (box probe did not report)" in lines[0]


class _FakeAwake:
    """A fake Popen for the relay's sleep assertion: records argv, and whether it was ended."""
    made: list = []

    def __init__(self, argv, **kw):
        self.argv, self.kw, self.ended = argv, kw, False
        _FakeAwake.made.append(self)

    def terminate(self):
        self.ended = True

    def wait(self, timeout=None):
        return 0


def _relay_run(tmp_path, args, platform, spawn=_FakeAwake):
    import os
    from ttp import bridge_relay
    _FakeAwake.made = []
    argv = _fake_relay_ssh(tmp_path / "s", ["ok"])
    rc = bridge_relay.main([*args, str(tmp_path / "relay" / "box-a.auto"), "--", *argv],
                           platform=platform, awake_spawn=spawn)
    return rc, list(_FakeAwake.made), os.getpid()


def test_bridge_relay_on_macos_holds_exactly_one_charger_only_assertion_and_ends_it(tmp_path):
    # cells: keep-awake-darwin, keep-awake-argv, keep-awake-restart
    rc, made, pid = _relay_run(tmp_path, ["--tag", "box-a/auto", "--keep-awake"], "darwin")
    assert rc == 0 and len(made) == 1
    assert made[0].argv == ["/usr/bin/caffeinate", "-s", "-w", str(pid)]
    assert not {"-d", "-i", "-u", "-m"} & set(made[0].argv)
    assert made[0].ended, "the assertion ends with the relay"
    # a restart is a new relay process: the old one's assertion is already ended, so one is held at a time
    rc2, made2, _ = _relay_run(tmp_path / "again", ["--tag", "box-a/auto", "--keep-awake"], "darwin")
    assert rc2 == 0 and len(made2) == 1 and made2[0].ended


def test_bridge_relay_spawns_no_assertion_when_off_or_not_on_macos(tmp_path):
    # cells: keep-awake-off, keep-awake-other-platform
    rc, made, _ = _relay_run(tmp_path / "a", ["--tag", "box-a/auto"], "darwin")   # the flag is absent: setting off
    assert rc == 0 and made == []
    for plat in ("linux", "win32"):
        rc, made, _ = _relay_run(tmp_path / plat, ["--tag", "box-a/auto", "--keep-awake"], plat)
        assert rc == 0 and made == []


def test_bridge_relay_survives_a_missing_caffeinate(tmp_path, capfd):
    # cells: keep-awake-missing
    def boom(argv, **kw):
        raise FileNotFoundError(2, "No such file or directory")
    rc, made, _ = _relay_run(tmp_path, ["--keep-awake"], "darwin", spawn=boom)
    assert rc == 0 and "could not keep the computer awake" in capfd.readouterr().err


def test_bridge_keep_awake_setting_drives_the_service_command_and_the_status_line(tmp_path, monkeypatch):
    # cells: keep-awake-setting, keep-awake-status
    import pytest
    from ttp import bridge
    box = {"agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301, "user": "builder"}]}}}

    def cfg(**top):
        return bridge.parse({"boxes": {"box-1": box}, **top})
    assert cfg()["keep_awake"] is True and cfg(keep_awake="off")["keep_awake"] is False
    assert cfg(keep_awake=False)["keep_awake"] is False and cfg(keep_awake="ON")["keep_awake"] is True
    with pytest.raises(bridge.BadConfig, match="keep_awake"):
        cfg(keep_awake="sometimes")
    assert "--keep-awake" in bridge.service_argv(cfg(), "box-1", "auto", platform="darwin")
    assert "--keep-awake" not in bridge.service_argv(cfg(keep_awake="off"), "box-1", "auto", platform="darwin")
    assert "--keep-awake" not in bridge.service_argv(cfg(), "box-1", "auto", platform="linux")
    # the status line: not on macOS / off by setting / not held yet / held
    assert bridge.keep_awake_line(cfg(), ["box-1"], "linux") == "keep-awake: not on macOS (nothing is held)"
    assert bridge.keep_awake_line(cfg(keep_awake="off"), ["box-1"], "darwin").startswith("keep-awake: off by setting")
    monkeypatch.setattr(bridge, "running", lambda *a, **k: True)
    monkeypatch.setattr(bridge, "installed_argv", lambda *a, **k: ["py", "relay"])
    assert "not held now" in bridge.keep_awake_line(cfg(), ["box-1"], "darwin")
    monkeypatch.setattr(bridge, "installed_argv", lambda *a, **k: ["py", "relay", "--keep-awake"])
    line = bridge.keep_awake_line(cfg(), ["box-1"], "darwin")
    assert line == "keep-awake: held (charger power only; the display may sleep)"
    # status() ends with that one line
    import subprocess
    monkeypatch.setattr(bridge, "_run_box", lambda *a, **k: subprocess.CompletedProcess(
        [], 0, "block yes\nagent auto up 1\nup 2301\n", ""))
    lines, _ = bridge.status(cfg(), ["box-1"], "darwin")
    assert lines[-1] == line and sum(ln.startswith("keep-awake:") for ln in lines) == 1


def test_daemon_keep_awake_never_holds_the_display_or_the_battery():
    # cells: daemon-awake-pin
    from ttp import awake
    a = awake.argv(4242)
    assert a[0] == "caffeinate" and not {"-d", "-u", "-m"} & set(a) and "-s" in a and a[-2:] == ["-w", "4242"]


def _unbounded_ssh_adds(root):
    """Each `ssh-add` the plugin runs or ships with no bound: a subprocess call without `timeout=`, or a
    shell command string (ssh-add after SSH_AUTH_SOCK=, `$(`, a separator or at its start, with shell syntax
    in the string) not run under `timeout` (`$t ssh-add`, `timeout N ssh-add`) or a kill watchdog
    (`ssh-add ... & p=$!`). Docstrings, comments, messages and bare names (deny lists) are text."""
    import ast
    import re
    cmd = re.compile(r"(?:SSH_AUTH_SOCK=\S*\s+|\$\(\s*|(?:^|[;&|(])\s*)(?:\$t\s+|timeout \d+\s+)?ssh-add\b")
    bounded = re.compile(r"(\$t|timeout \d+)\s+ssh-add|ssh-add[^;|]*&\s*p=\$!")
    shell = re.compile(r"[$|>;&]")
    bad = []
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.suffix not in (".py", ".sh", "") or "__pycache__" in f.parts:
            continue
        try:
            text = f.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        if "ssh-add" not in text:
            continue
        if f.suffix != ".py" and not text.startswith("#!"):
            continue
        if f.suffix != ".py":
            for n, ln in enumerate(text.splitlines(), 1):
                code = ln.split("#", 1)[0] if not ln.lstrip().startswith("#") else ""
                if cmd.search(code) and not bounded.search(code):
                    bad.append(f"{f.relative_to(root)}:{n}")
            continue
        tree = ast.parse(text)
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        parts = {id(x) for j in ast.walk(tree) if isinstance(j, ast.JoinedStr) for x in j.values}
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                first = n.args[0] if n.args else None
                if isinstance(first, (ast.List, ast.Tuple)) and first.elts and \
                        isinstance(first.elts[0], ast.Constant) and first.elts[0].value == "ssh-add" and \
                        not any(k.arg == "timeout" for k in n.keywords):
                    bad.append(f"{f.relative_to(root)}:{n.lineno}")
            elif isinstance(n, ast.JoinedStr) or isinstance(n, ast.Constant) and isinstance(n.value, str) \
                    and id(n) not in docs and id(n) not in parts:
                v = n.value if isinstance(n, ast.Constant) else "".join(
                    x.value if isinstance(x, ast.Constant) else "{}" for x in n.values)
                if cmd.search(v) and shell.search(v) and not bounded.search(v):
                    bad.append(f"{f.relative_to(root)}:{n.lineno}")
    return bad


def test_every_ssh_add_the_plugin_runs_or_ships_is_bounded_so_a_dead_forward_never_hangs_it(tmp_path):
    # cells: sshadd_bounded, sshadd_guard_test
    from ttp import bridge
    plugin = RUNTIME.parent
    assert _unbounded_ssh_adds(plugin) == [], "bound it: subprocess timeout=, `timeout 10` (with a fallback) or a watchdog"
    script = bridge.probe_script(_bridge_cfg(), "box-1")
    assert 't="timeout 10"' in script and "$t ssh-add -l" in script, "the bridge's box probe is bounded too"
    (tmp_path / "x.py").write_text('import subprocess\nsubprocess.run(["ssh-add", "-l"])\n'
                                   'CMD = "SSH_AUTH_SOCK=$s ssh-add -l | grep -c SHA256"\n'
                                   'OK = "timeout 10 ssh-add -l"\nNOTE = "load keys with `ssh-add`"\n')
    (tmp_path / "y").write_text("#!/bin/sh\nn=$(ssh-add -l)   # count keys\n# ssh-add -l in a comment\n")
    assert _unbounded_ssh_adds(tmp_path) == ["x.py:2", "x.py:3", "y:2"], "the guard catches what it should"


def _port_holder(argv0):
    """A real local process of this test listening on a free 127.0.0.1 port and accepting (then closing) each
    connection, named argv0: (process, port)."""
    import shlex
    import socket
    import subprocess
    import sys
    import time
    code = ("import socket, sys; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(8); "
            "print(s.getsockname()[1], flush=True)\nwhile True: s.accept()[0].close()")
    p = subprocess.Popen(["bash", "-c", f'exec -a {shlex.quote(argv0)} {shlex.quote(sys.executable)} -c {shlex.quote(code)}'],
                         stdout=subprocess.PIPE, text=True)
    port = int(p.stdout.readline())
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    return p, port


def _hidden_cleanup(tmp_path, port):
    """The box cleanup with ss hiding every listener's pid (as for this account's sshd sessions): its stdout lines."""
    import os
    import shutil
    import subprocess
    from ttp import bridge_relay
    real = shutil.which("ss")
    if not real:
        import pytest
        pytest.skip("no ss here")
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "ss").write_text(f"#!/bin/sh\n{real} \"$@\" | sed 's/ users:.*//'\n")
    (bin_ / "ss").chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", HOME=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / "cache"))
    r = subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", "ttp-bridge-tag=aaaaaaaaaaaa/watch/",
                        "bridge-aaaaaaaaaaaa+watch+", "~/links/none.sock", "0", str(port)],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.splitlines()


def test_bridge_cleanup_leaves_every_session_alone_when_ss_hides_the_owner(tmp_path):
    # cells: hidden-owner-untouched, no-signal-to-others
    # This account's sshd sessions are not dumpable, so ss shows no pid for their forwards: the owner cannot be
    # identified, so no session is ended, paused or signalled, and the port is reported held.
    sshd, port = _port_holder("sshd: u@notty")
    bystander, _ = _port_holder("sshd: u@notty")
    try:
        out = _hidden_cleanup(tmp_path, port)
        assert out == [f"held {port} ?"], out
        for p in (sshd, bystander):
            assert p.poll() is None
            with open(f"/proc/{p.pid}/stat") as f:
                assert f.read().split(") ", 1)[1].split()[0] != "T"
    finally:
        for p in (sshd, bystander):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_bridge_cleanup_sends_only_term_to_the_identified_owner(tmp_path):
    # cells: owner-ended, bystander-untouched
    import os
    import subprocess
    from ttp import bridge_relay
    owner, port = _port_holder("sshd: u@notty")
    bystander, _ = _port_holder("sshd: u@notty")
    try:
        env = dict(os.environ, HOME=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / "cache"))
        r = subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", "ttp-bridge-tag=aaaaaaaaaaaa/watch/",
                            "bridge-aaaaaaaaaaaa+watch+", "~/links/none.sock", "0", str(port)],
                           capture_output=True, text=True, env=env, timeout=60)
        assert r.returncode == 0, r.stderr
        assert owner.wait(timeout=15) == -15, r.stdout   # killed by SIGTERM, nothing else
        assert bystander.poll() is None
        with open(f"/proc/{bystander.pid}/stat") as f:
            assert f.read().split(") ", 1)[1].split()[0] != "T"
    finally:
        for p in (owner, bystander):
            if p.poll() is None:
                p.kill()
                p.wait()


def _watch_env(tmp_path, monkeypatch, platform, answers, loaded=True, watch=None, agents=True, misses=1, busy=False):
    """A watcher with a fake box (answers: the check's stdout per call, None for an unreachable box), a fake
    launchctl/systemctl (loaded: the service is meant to run) and a fake release: the calls it saw. The tests
    of the older rules restart on the first miss (misses=1) and see no traffic on the session (busy=False);
    the several-misses and byte-guard rules' tests set misses=3 and busy=None (the real check, on stubbed reads)."""
    import json
    import plistlib
    import subprocess
    from ttp import bridge, bridge_watch, hoststate
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path / "ttp")
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(bridge_watch, "NET_PATHS", {"darwin": [str(tmp_path / "netconf")]})
    data = {"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}}
    if watch:
        data["watch"] = watch
    monkeypatch.setitem(bridge.HEALTH, "misses", misses)   # a config parsed later in the test takes it too
    cfg = bridge.parse(json.loads(json.dumps(data)))
    if agents:
        f = bridge.service_file("box-1", "auto", platform)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(plistlib.dumps({"Label": "x"}) if platform == "darwin" else b"[Service]\n")
    seen = {"box": [], "run": [], "release": []}
    answers = list(answers)

    def box(b, script, timeout=40, inp=None):
        seen["box"].append(b)
        a = answers.pop(0)
        return subprocess.CompletedProcess([], 255 if a is None else 0, a or "", "" if a else "no route to host")

    def run(argv, timeout=60, inp=None):
        seen["run"].append(" ".join(argv))
        if argv[:2] == ["launchctl", "print"]:
            return subprocess.CompletedProcess(argv, 0 if loaded else 113, "", "")
        if argv[1:3] == ["--user", "is-active"]:
            state = loaded if isinstance(loaded, str) else "active" if loaded else "inactive"
            return subprocess.CompletedProcess(argv, 0 if state == "active" else 3, state + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(bridge, "_run_box", box)
    monkeypatch.setattr(bridge, "_run", run)
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    monkeypatch.setattr(bridge_watch, "dest_resolves", lambda d: True)
    if busy is not None:
        monkeypatch.setattr(bridge_watch, "moving", lambda *a, **k: busy)
    monkeypatch.setattr(bridge_watch, "release",
                        lambda cfg, t, ports: seen["release"].append((t["service"], t["agent"], ports)) or True)
    return cfg, seen


def test_bridge_watch_offline_keeps_retrying_and_restarts_its_bridges_on_a_pace(tmp_path, monkeypatch):
    # cells: offline-retries, restart-paced, backoff, network-change, never-silent
    import os
    from ttp import bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [None] * 12)
    kicks = lambda: sum("kickstart" in c for c in seen["run"])   # noqa: E731
    t0 = 1_000_000.0
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert seen["release"] == [] and kicks() == 1   # the first miss restarts the bridge service (its ssh resolves the route again)
    assert out == ["box-1: not reachable; restarted its bridges to retry the route"]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 20) == [] and len(seen["box"]) == 1   # backing off
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 31)
    assert len(seen["box"]) == 2 and kicks() == 1   # the restart pace: not again within a minute
    assert out == ["box-1: not reachable; next check in 60s or on a network change"]   # every attempt is logged
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 61) == [] and len(seen["box"]) == 2   # the second miss waits 60s
    bridge_watch.run_pass(cfg, "darwin", t0 + 92)
    assert len(seen["box"]) == 3 and kicks() == 2   # a minute after the first restart: restarted again
    (tmp_path / "netconf").write_text("x")   # a network change checks at once
    os.utime(tmp_path / "netconf", (t0, t0))
    bridge_watch.run_pass(cfg, "darwin", t0 + 93)
    os.utime(tmp_path / "netconf", (t0 + 94, t0 + 94))
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 94)
    assert len(seen["box"]) == 4
    assert max(bridge_watch.BACKOFF_S) <= 60   # the pause never passes a minute
    cfg, seen = _watch_env(tmp_path / "c", monkeypatch, "linux", [None] * 12)
    for i in range(12):   # an hour down: a check each minute, every one logged, never a silent stretch
        assert any(ln.startswith("box-1: not reachable") for ln in bridge_watch.run_pass(cfg, "linux", t0 + 61 * i))
    assert len(seen["box"]) == 12
    assert sum("systemctl --user restart" in c for c in seen["run"]) == 4   # on the 0/60/120/300 s pace, never every check


def test_bridge_watch_alerts_once_after_five_minutes_down_and_once_when_back(tmp_path, monkeypatch):
    # cells: no-alert-before-5min, one-alert-at-5min, no-repeat, recovery-note-with-length, short-outage-no-note, alert-failure-survives
    import subprocess
    from ttp import bridge, bridge_watch, notifier
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, *a, **k: shown.append((title, body)))
    t0 = 1_000_000.0
    clock = [t0]
    up_at = [t0 + 725]   # the box answers from here on

    def pass_at(cfg, dt):
        clock[0] = t0 + dt
        return bridge_watch.run_pass(cfg, "darwin", clock[0])
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [])

    def box(b, script, timeout=40, inp=None):
        seen["box"].append(b)
        if clock[0] < up_at[0]:
            return subprocess.CompletedProcess([], 255, "", "no route to host")
        return subprocess.CompletedProcess([], 0, "up 2301\nttp-watch-done\n", "")
    monkeypatch.setattr(bridge, "_run_box", box)
    lines = []
    for i in range(10):   # a pass every 30 s: down from t0 to t0 + 270
        lines += pass_at(cfg, 30 * i)
    assert shown == [] and not any("alerted" in ln for ln in lines)
    alerted = []
    for i in range(10, 24):   # the first failed check at or after 5 min alerts (within a backoff step), once
        if any("user alerted" in ln for ln in pass_at(cfg, 30 * i)):
            alerted.append(30 * i)
    assert len(alerted) == 1 and 300 <= alerted[0] <= 300 + max(bridge_watch.BACKOFF_S) and len(shown) == 1
    assert "unreachable" in shown[0][0]
    assert len(shown) == 1
    out = pass_at(cfg, 750)   # the box answers
    assert len(shown) == 2 and "again" in shown[1][0] and "750s" in shown[1][1]
    assert any("reachable again after 750s" in ln for ln in out)
    assert "box-1" not in bridge_watch._load()["boxes"]
    pass_at(cfg, 780)
    assert len(shown) == 2   # one note only
    # a box that went down just before a long sleep, and answers on waking, alerts nothing
    clock[0], up_at[0] = t0, t0 + 100_000
    (tmp_path / "ttp" / "bridge-watch.json").unlink()
    pass_at(cfg, 0)
    shown.clear()
    up_at[0] = t0 + 28_000
    pass_at(cfg, 28_800)
    assert shown == []
    # one that is still down on waking (the network not back yet) counts its outage from waking, not from
    # before the sleep: no alert at once, one after 5 min of failed checks
    up_at[0] = t0 + 100_000
    (tmp_path / "ttp" / "bridge-watch.json").unlink()
    pass_at(cfg, 0)
    shown.clear()
    assert not any("alerted" in ln for ln in pass_at(cfg, 28_800)) and shown == []
    assert bridge_watch._load()["boxes"]["box-1"]["since"] == t0 + 28_800
    woke = [ln for i in range(1, 13) for ln in pass_at(cfg, 28_800 + 30 * i)]
    assert len(shown) == 1 and any("unreachable for 3" in ln and "user alerted" in ln for ln in woke), woke
    # a short outage never alerts, so its recovery says nothing either
    shown.clear()
    clock[0], up_at[0] = t0, t0 + 100
    (tmp_path / "ttp" / "bridge-watch.json").unlink()
    pass_at(cfg, 0)
    pass_at(cfg, 31)
    assert pass_at(cfg, 100) == [] and shown == []
    # a notifier that raises never breaks the pass
    monkeypatch.setattr(notifier, "show", lambda *a, **k: 1 / 0)
    up_at[0] = t0 + 10_000
    (tmp_path / "ttp" / "bridge-watch.json").unlink()
    assert any("user alerted" in ln for i in range(15) for ln in pass_at(cfg, 30 * i))


def test_bridge_watch_project_host_reboot_every_box_down_retries_paced_and_alerts_once_each(tmp_path, monkeypatch):
    # cells: reboot-all-down, retried-each-minute, no-restart-stampede, one-alert-per-box, recovery-per-box
    import json
    import plistlib
    import subprocess
    from ttp import bridge, bridge_watch, notifier
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [])
    names = ["box-1", "box-2", "box-3"]
    data = {"boxes": {b: {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}} for b in names}}
    cfg = bridge.parse(json.loads(json.dumps(data)))
    for b in names:
        f = bridge.service_file(b, "auto", "darwin")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(plistlib.dumps({"Label": "x"}))
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, *a, **k: shown.append(title))
    t0, back = 1_000_000.0, 1_000_000.0 + 450   # the host reboots: every box is down 7.5 minutes
    clock = [t0]

    def box(b, script, timeout=40, inp=None):
        seen["box"].append(b)
        if clock[0] < back:
            return subprocess.CompletedProcess([], 255, "", "no route to host")
        return subprocess.CompletedProcess([], 0, "up 2301\nttp-watch-done\n", "")
    monkeypatch.setattr(bridge, "_run_box", box)
    logged = {b: 0 for b in names}
    for i in range(0, 15):   # launchd runs a pass every 30 s while the host is down
        clock[0] = t0 + 30 * i
        for ln in bridge_watch.run_pass(cfg, "darwin", clock[0]):
            logged[ln.split(":")[0]] += ln.split(": ", 1)[1].startswith("not reachable")
    kicks = {b: sum("kickstart" in c and bridge.label(b, "auto") in c for c in seen["run"]) for b in names}
    assert all(seen["box"].count(b) >= 7 for b in names)   # each box asked again at least once a minute
    assert all(logged[b] == seen["box"].count(b) for b in names)   # every attempt is logged
    assert all(kicks[b] == 3 for b in names)   # restarted at 0, 60 and 180 s: never on every check
    assert sorted(shown) == sorted(f"tt-project: {b} unreachable" for b in names)   # one alert per box
    clock[0] = back + 30
    out = bridge_watch.run_pass(cfg, "darwin", clock[0])
    assert sum("reachable again" in ln for ln in out) == 3 and len(shown) == 6
    assert bridge_watch.run_pass(cfg, "darwin", back + 60) == [] and len(shown) == 6


def _watch_clock(t):
    now = [t]

    def sleep(s):
        now[0] += s
    return now, (lambda: now[0]), sleep


def test_bridge_watch_rechecks_fast_after_a_network_change_then_steady(tmp_path, monkeypatch):
    # cells: no-change-one-pass, change-checks-at-once, fast-rechecks, window-capped, back-to-backoff, all-answer-ends-window
    import os
    from ttp import bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [None] * 60)
    stamp = tmp_path / "netconf"
    stamp.write_text("x")
    t0 = 1_000_000.0
    os.utime(stamp, (t0 - 1000, t0 - 1000))
    now, clock, sleep = _watch_clock(t0)
    out = list(bridge_watch.run_window(cfg, "darwin", clock, sleep))   # no network change: one pass, as before
    assert out == ["box-1: not reachable; restarted its bridges to retry the route"]
    assert len(seen["box"]) == 1 and now[0] == t0
    now[0] = t0 + 20
    assert list(bridge_watch.run_window(cfg, "darwin", clock, sleep)) == [] and len(seen["box"]) == 1   # backing off
    os.utime(stamp, (t0 + 21, t0 + 21))   # a network change: checked at once, then every FAST_STEP_S
    list(bridge_watch.run_window(cfg, "darwin", clock, sleep))
    fast = len(seen["box"]) - 1
    assert fast == bridge_watch.FAST_S // bridge_watch.FAST_STEP_S and now[0] - (t0 + 20) < bridge_watch.FAST_S
    assert seen["release"] == [] and sum("kickstart" in c for c in seen["run"]) == 2   # paced: now, then a minute on, not on every fast check
    end = now[0]
    now[0] = end + 30   # the window is over: the backoff holds again, capped at a minute
    assert list(bridge_watch.run_window(cfg, "darwin", clock, sleep)) == [] and len(seen["box"]) == 1 + fast
    now[0] = end + 61
    list(bridge_watch.run_window(cfg, "darwin", clock, sleep))
    assert len(seen["box"]) == 2 + fast and now[0] == end + 61
    assert (bridge_watch.INTERVAL_S, bridge_watch.BACKOFF_S) == (30, (30, 60))
    # a network change that broke nothing: one pass, the window closes at once
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", ["up 2301\nttp-watch-done\n"] * 3)
    stamp = tmp_path / "b" / "netconf"
    stamp.write_text("x")
    os.utime(stamp, (t0 - 1000, t0 - 1000))
    now, clock, sleep = _watch_clock(t0)
    list(bridge_watch.run_window(cfg, "darwin", clock, sleep))
    os.utime(stamp, (t0 + 1, t0 + 1))
    assert list(bridge_watch.run_window(cfg, "darwin", clock, sleep)) == []
    assert len(seen["box"]) == 2 and now[0] == t0 and "fast_until" not in bridge_watch._load()


def test_bridge_watch_heals_within_a_minute_of_the_network_back_after_a_wake(tmp_path, monkeypatch):
    # cells: sleep-wake-replay, one-restart, heal-under-60s-of-network-back, window-closes-on-heal
    import json
    import os
    import subprocess
    from ttp import bridge, bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [])
    t0 = 1_000_000.0   # the computer sleeps; it wakes at +21, the network changes at +22 and is back at +30
    wake_change, net_back = t0 + 22, t0 + 30
    now, clock, sleep = _watch_clock(t0 - 30)

    stamped = []   # when each restart ran (seen at the next check)

    def box(b, script, timeout=40, inp=None):   # each check takes a second; a restarted session logs in for 8s
        seen["box"].append(b)
        at = now[0]
        now[0] += 1
        stamped.extend([at] * (sum("kickstart" in c for c in seen["run"]) - len(stamped)))
        if t0 <= at < net_back:
            return subprocess.CompletedProcess([], 255, "", "no route to host")
        good = [k for k in stamped if k >= net_back]   # a restart while the network is down cannot log in
        state = "up" if at < t0 or good and at >= good[0] + 8 else "none" if stamped else "down"
        return subprocess.CompletedProcess([], 0, f"{state} 2301\nttp-watch-done\n", "")

    monkeypatch.setattr(bridge, "_run_box", box)
    svc = bridge.label("box-1", "auto")
    stamp = tmp_path / "netconf"
    stamp.write_text("x")
    os.utime(stamp, (t0 - 1000, t0 - 1000))
    assert list(bridge_watch.run_window(cfg, "darwin", clock, sleep)) == []   # healthy before the sleep
    os.utime(stamp, (wake_change, wake_change))
    now[0] = wake_change   # launchd runs the watch on the network change
    out = list(bridge_watch.run_window(cfg, "darwin", clock, sleep))
    assert out[0].startswith("box-1: not reachable") and any("did not answer (check 1 in a row" in ln and ln.endswith("; restarted") for ln in out)
    assert sum("not reachable" in ln for ln in out) >= 2   # every failed attempt in the window is logged
    assert out[-1].startswith(f"{svc}: answers again after")
    rec = json.loads((tmp_path / "ttp" / "bridge-heal.log").read_text())
    assert rec["restarts"] == 1 and rec["event"] == "network change"
    assert rec["healed_at"] - net_back <= 60 and len(seen["release"]) == 1
    assert stamped[0] < net_back <= stamped[-1]   # bridges were restarted during the outage and again once it was back
    assert now[0] - wake_change < bridge_watch.FAST_S and "fast_until" not in bridge_watch._load()


def test_bridge_watch_frees_the_stale_port_restarts_and_heals_within_60s(tmp_path, monkeypatch):
    # cells: stale-freed-then-restarted, heal-under-60s, heal-log, stopped-left-alone
    import json
    import os
    from ttp import bridge, bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin",
                           ["up 2301\nttp-watch-done\n", "down 2301\nttp-watch-done\n", "up 2301\nttp-watch-done\n"])
    t0 = 1_000_000.0
    assert bridge_watch.run_pass(cfg, "darwin", t0 - 600) == []
    out = bridge_watch.run_pass(cfg, "darwin", t0)   # the first pass after a sleep: the forward is stale
    svc = bridge.label("box-1", "auto")
    assert seen["release"] == [(svc, "auto", [2301])]
    assert seen["run"][-1] == f"launchctl kickstart -k gui/{os.getuid()}/{svc}"
    assert bridge.bridge_marker("box-1", "auto").is_file()   # the restart skips the random start delay
    assert len(out) == 1 and out[0].startswith(f"{svc}: port 2301 on box-1 did not answer (check 1 in a row, round trip ")
    assert out[0].endswith("); restarted")
    out = bridge_watch.run_pass(cfg, "darwin", t0 + bridge_watch.INTERVAL_S)   # the next default pass
    assert out == [f"{svc}: answers again after 30s"]
    rec = json.loads((tmp_path / "ttp" / "bridge-heal.log").read_text())
    assert rec["event"] == "" and rec["restarts"] == 1 and rec["seconds"] <= 60
    lines = bridge_watch.heal_lines("darwin")
    assert lines[0].startswith("self-heal watch: not installed") and " after a " not in lines[2]
    assert "answering again 30s later" in lines[2]
    # a session `ttp bridge stop` stopped is left stopped
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", ["down 2301\nttp-watch-done\n"], loaded=False)
    assert bridge_watch.run_pass(cfg, "darwin", t0) == [] and seen["release"] == []
    assert not any("kickstart" in c for c in seen["run"])


def test_bridge_watch_leaves_a_session_alone_when_a_forwards_destination_is_down(tmp_path, monkeypatch):
    # cells: target-down-no-restart, target-up-heals, no-listener-heals
    from ttp import bridge_watch
    down = "down 2301\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down, down])
    answered = []
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: answered.append(d) or "unreachable")
    t0 = 1_000_000.0
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert [h["target"] for h in answered] == ["build-a.example.com"] and seen["release"] == []
    assert not any("kickstart" in c for c in seen["run"])
    assert len(out) == 1 and "far side unreachable from the bridge" in out[0]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 300) == [] and seen["release"] == []   # logged once
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", [down])
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert len(seen["release"]) == 1 and any("kickstart" in c for c in seen["run"]) and out[0].endswith("restarted")
    # no listener on the box is a tunnel failure even when its target is also unreachable
    cfg, seen = _watch_env(tmp_path / "c", monkeypatch, "darwin", ["none 2301\nttp-watch-done\n"])
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "unreachable")
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert len(seen["release"]) == 1 and any("kickstart" in c for c in seen["run"]) and out[0].endswith("restarted")



def test_bridge_watch_reopens_only_the_session_whose_forward_loses_its_banner(tmp_path, monkeypatch):
    # cells: mixed-forward-misses, selective-reopen, recovery-resets-failure
    from ttp import bridge, bridge_watch
    mixed = "up 2301\ndown 2302\nttp-watch-done\n"
    healthy = "up 2301\nup 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [mixed, mixed, mixed, healthy], misses=3, busy=None)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    monkeypatch.setattr(bridge_watch, "session_pid", lambda t, platform: "4242")
    monkeypatch.setattr(bridge_watch, "io_bytes", lambda p, platform: 1000)
    t0, svc = 1_000_000.0, bridge.label("box-1", "auto")
    for i in (0, 1):
        out = bridge_watch.run_pass(cfg, "darwin", t0 + i * bridge_watch.INTERVAL_S)
        assert "2302" in out[0] and "not restarted" in out[0]
        assert seen["release"] == []
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 2 * bridge_watch.INTERVAL_S)
    assert out[0].endswith("restarted") and seen["release"] == [(svc, "auto", [2302])]
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 3 * bridge_watch.INTERVAL_S)
    assert out == [f"{svc}: answers again after {bridge_watch.INTERVAL_S}s"]


def test_bridge_watch_alternating_forward_failures_do_not_make_a_consecutive_streak(tmp_path, monkeypatch):
    # cells: alternating-ports-reset-streaks
    from ttp import bridge, bridge_watch
    a = "down 2301\nup 2302\nttp-watch-done\n"
    b = "up 2301\ndown 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [a, b, a], misses=3, busy=None)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    monkeypatch.setattr(bridge_watch, "moving", lambda *a, **k: False)
    for i in range(3):
        out = bridge_watch.run_pass(cfg, "darwin", 1_000_000.0 + i * bridge_watch.INTERVAL_S)
        assert "miss 1 of 3" in out[0]
    assert seen["release"] == []


def test_bridge_watch_migrates_service_misses_only_to_failing_forwards(tmp_path, monkeypatch):
    # cells: old-service-count-inherited-by-bad-forward-only
    import json
    from ttp import bridge, bridge_watch
    mixed = "up 2301\ndown 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [mixed, mixed], misses=3)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    monkeypatch.setattr(bridge_watch, "moving", lambda *a, **k: False)
    svc, t0 = bridge.label("box-1", "auto"), 1_000_000.0
    state = bridge.HOME_DIR / bridge_watch.STATE
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"miss": {svc: {"n": 1}}}))
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert "port 2302" in out[0] and "miss 2 of 3" in out[0] and seen["release"] == []
    assert json.loads(state.read_text())["miss"][svc]["ports"] == {"2302": 2}
    out = bridge_watch.run_pass(cfg, "darwin", t0 + bridge_watch.INTERVAL_S)
    assert out[0].endswith("restarted") and seen["release"] == [(svc, "auto", [2302])]


def test_bridge_watch_destination_timeout_is_unknown_not_far_side_down(tmp_path, monkeypatch):
    # cells: fragmented-destination-timeout-unknown-no-restart
    from ttp import bridge_relay, bridge_watch
    real_dest_state = bridge_watch.dest_state
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", ["down 2301\nttp-watch-done\n"] * 3)
    monkeypatch.setattr(bridge_watch, "dest_state", real_dest_state)
    clock = [0.0]
    monkeypatch.setattr(bridge_relay.time, "monotonic", lambda: clock[0])

    class Slow:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

        def recv(self, limit):
            clock[0] += 4
            return b"S"

        def close(self):
            pass

    sock = Slow()
    monkeypatch.setattr(bridge_relay, "bound_connect", lambda *a, **k: sock)
    out = bridge_watch.run_pass(cfg, "darwin", 1_000_000.0)
    assert "far-side probe timed out" in out[0] and "far side unreachable" not in out[0]
    assert seen["release"] == [] and sock.timeouts == [5, 1]
    for i in (1, 2):   # logged once per episode
        assert bridge_watch.run_pass(cfg, "darwin", 1_000_000.0 + i * bridge_watch.INTERVAL_S) == []
    assert seen["release"] == []


def test_bridge_watch_a_far_side_connect_timeout_is_unreachable_and_logged_once(tmp_path, monkeypatch):
    # cells: connect-timeout-unreachable-once
    from ttp import bridge_relay, bridge_watch
    real_dest_state = bridge_watch.dest_state
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", ["down 2301\nttp-watch-done\n"] * 3)
    monkeypatch.setattr(bridge_watch, "dest_state", real_dest_state)

    def bound(*a, **k):
        raise socket.timeout("timed out")

    monkeypatch.setattr(bridge_relay, "bound_connect", bound)
    outs = [bridge_watch.run_pass(cfg, "darwin", 1_000_000.0 + i * bridge_watch.INTERVAL_S) for i in range(3)]
    assert len(outs[0]) == 1 and "far side unreachable from the bridge" in outs[0][0] and outs[1:] == [[], []]
    assert seen["release"] == [] and not any("kickstart" in c for c in seen["run"])


def test_bridge_watch_never_probes_the_far_side_of_a_port_with_no_listener(tmp_path, monkeypatch):
    # cells: no-listener-not-probed
    from ttp import bridge, bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", ["none 2301\ndown 2302\nttp-watch-done\n"])
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    asked = []
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: asked.append(d["target"]) or "up")
    out = bridge_watch.run_pass(cfg, "darwin", 1_000_000.0)
    assert asked == ["build-b.example.com"] and out[0].endswith("restarted")


def test_bridge_watch_reopens_a_dead_forward_while_the_sessions_other_forward_carries_traffic(tmp_path, monkeypatch):
    # cells: busy-session-dead-forward-reopened, healthy-forward-cut-by-restart
    from ttp import bridge, bridge_watch
    mixed = "up 2301\ndown 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [mixed] * 3, misses=3, busy=None)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    monkeypatch.setattr(bridge_watch, "session_pid", lambda t, platform: "4242")
    size = {"v": 0}

    def grows(pid, platform):   # the healthy forward's traffic: more than ACTIVE_BYTES on every pass
        size["v"] += 10 * bridge_watch.ACTIVE_BYTES
        return size["v"]

    monkeypatch.setattr(bridge_watch, "io_bytes", grows)
    t0, svc = 1_000_000.0, bridge.label("box-1", "auto")
    for i in (0, 1):
        out = bridge_watch.run_pass(cfg, "darwin", t0 + i * bridge_watch.INTERVAL_S)
        assert "miss" in out[0] and seen["release"] == []
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 2 * bridge_watch.INTERVAL_S)
    # only the dead port's own connections are asked about on the box; the one ssh is restarted, which also
    # cuts the healthy forward's open connections
    assert seen["release"] == [(svc, "auto", [2302])] and out[0].endswith("restarted")
    assert sum("kickstart" in c for c in seen["run"]) == 1


def test_bridge_watch_reopens_each_failed_forward_and_paces_restarts(tmp_path, monkeypatch):
    # cells: mixed-forward-reopens-only-failed, restart-gap, all-silent-restarts, far-side-unreachable-kept
    from ttp import bridge, bridge_relay, bridge_watch
    real_dest_state = bridge_watch.dest_state
    routes, closed, off = [], [], set()

    class Conn:
        def settimeout(self, timeout):
            pass

        def recv(self, limit):
            return b"SSH-2.0-OpenSSH\r\n"

        def close(self):
            closed.append(True)

    def bound(host, iface, port=22, timeout=None):
        routes.append((host, iface, port, timeout))
        if host in off:
            raise OSError("no route")
        return Conn()

    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", ["up 2301\ndown 2302\nttp-watch-done\n",
                           "down 2301\ndown 2302\nttp-watch-done\n", "down 2301\ndown 2302\nttp-watch-done\n",
                           "none 2301\nnone 2302\nttp-watch-done\n"])
    monkeypatch.setattr(bridge_watch, "dest_state", real_dest_state)
    monkeypatch.setattr(bridge_relay, "bound_connect", bound)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    t0, svc = 1_000_000.0, bridge.label("box-1", "auto")
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert seen["release"] == [(svc, "auto", [2302])] and out[0].endswith("restarted")
    assert routes == [("build-b.example.com", "", 22, 5)] and closed == [True]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 30) == []   # the failed forward's restart gap
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 60)   # every forward silent: reopen the same session once
    assert seen["release"][-1] == (svc, "auto", [2301, 2302]) and out[0].endswith("restarted")
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 90) == [] and len(seen["release"]) == 2
    two = cfg
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", ["up 2301\ndown 2302\nttp-watch-done\n"])
    monkeypatch.setattr(bridge_watch, "dest_state", real_dest_state)
    off.add("build-b.example.com")
    out = bridge_watch.run_pass(two, "darwin", t0)
    assert seen["release"] == [] and len(out) == 1 and "port 2302" in out[0] and "far side unreachable from the bridge" in out[0]


def test_bridge_watch_heals_a_session_rebuilt_while_a_destination_was_off(tmp_path, monkeypatch):
    # cells: target-off-logged, target-back-still-failing-restarted, healed-next-pass, recovered-forward-new-streak
    from ttp import bridge, bridge_watch
    mixed, both = "up 2301\ndown 2302\nttp-watch-done\n", "up 2301\nup 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [mixed, mixed, both, mixed, mixed])
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    off = {"build-b.example.com"}   # build-b's host is off (its VPN reconnecting) when the session was rebuilt
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up" if d["target"] not in off else "unreachable")
    t0, svc = 1_000_000.0, bridge.label("box-1", "auto")
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert len(out) == 1 and "port 2302" in out[0] and "far side unreachable from the bridge" in out[0]
    assert seen["release"] == []
    off.clear()   # its host answers again, but the session's forward to it still closes before the banner:
    #               the next pass restarts it, though the session's other port answers
    out = bridge_watch.run_pass(cfg, "darwin", t0 + bridge_watch.INTERVAL_S)
    assert seen["release"] == [(svc, "auto", [2302])] and out[0].endswith("restarted")
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 2 * bridge_watch.INTERVAL_S)   # healed within 2 passes
    assert out == [f"{svc}: answers again after {bridge_watch.INTERVAL_S}s"]
    # a healed forward starts a new count: it reopens once, then observes the restart gap
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 3 * bridge_watch.INTERVAL_S)[0].endswith("restarted")
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 4 * bridge_watch.INTERVAL_S) == []
    assert len(seen["release"]) == 2


def test_bridge_watch_keeps_the_owed_restart_when_the_restart_is_refused(tmp_path, monkeypatch):
    # cells: owed-restart-refused-stays-owed, restarted-on-a-later-pass, persistent-failure-paced
    from ttp import bridge, bridge_watch
    mixed = "up 2301\ndown 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [mixed] * 40)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    off = {"build-b.example.com"}
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up" if d["target"] not in off else "unreachable")
    said = ["restart refused: service not loaded", "restarted", "restarted"]
    monkeypatch.setattr(bridge_watch, "restart", lambda t, platform: said.pop(0))
    t0, step = 1_000_000.0, bridge_watch.INTERVAL_S
    bridge_watch.run_pass(cfg, "darwin", t0)   # the session rebuilt while build-b's host was off
    off.clear()
    out = bridge_watch.run_pass(cfg, "darwin", t0 + step)
    assert len(seen["release"]) == 1 and "refused" in out[-1], out
    t = t0 + 2 * step
    while len(seen["release"]) < 2 and t < t0 + 3600:   # the refused restart is still owed
        bridge_watch.run_pass(cfg, "darwin", t)
        t += step
    assert len(seen["release"]) == 2 and said == ["restarted"]
    bridge_watch.run_pass(cfg, "darwin", t)   # the second restart's gap is still in force
    assert len(seen["release"]) == 2
    bridge_watch.run_pass(cfg, "darwin", t + 4000)   # a persistent tunnel failure is reopened after backoff
    assert len(seen["release"]) == 3 and said == []


def test_bridge_watch_keeps_the_owed_restart_through_the_restart_gap(tmp_path, monkeypatch):
    # cells: restarted-before-outage, owed-restart-waits-the-gap, no-false-heal, restarted-once-the-gap-passes
    from ttp import bridge, bridge_watch
    mixed, down = "up 2301\ndown 2302\nttp-watch-done\n", "down 2301\ndown 2302\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down, down] + [mixed] * 8)
    cfg = bridge.parse({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301},
        {"name": "build-b", "target": "build-b.example.com", "port": 2302}]}}}}})
    off = set()
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up" if d["target"] not in off else "unreachable")
    t0, svc, step = 1_000_000.0, bridge.label("box-1", "auto"), bridge_watch.INTERVAL_S
    bridge_watch.run_pass(cfg, "darwin", t0)              # both down: the first restart
    bridge_watch.run_pass(cfg, "darwin", t0 + 2 * step)   # still down: the second, so the next waits its gap
    assert len(seen["release"]) == 2
    off.add("build-b.example.com")   # the session came back while build-b's host was off
    bridge_watch.run_pass(cfg, "darwin", t0 + 3 * step)
    off.clear()
    gap = bridge_watch.RESTART_GAP_S[2]
    t = t0 + 4 * step
    while t < t0 + 2 * step + gap:   # build-b answers, its forward still fails: the restart waits out the gap
        assert not any("answers again" in ln for ln in bridge_watch.run_pass(cfg, "darwin", t)), t
        assert len(seen["release"]) == 2
        t += step
    out = bridge_watch.run_pass(cfg, "darwin", t)
    assert seen["release"][-1] == (svc, "auto", [2302]) and out[-1].endswith("restarted"), out


def test_bridge_watch_spares_a_session_still_logging_in(tmp_path, monkeypatch):
    # cells: young-login-spared, old-login-restarted, unknown-age-restarted, systemd-main-pid, etime-days
    import json
    import subprocess
    from ttp import bridge, bridge_watch
    none = "none 2301\nttp-watch-done\n"
    for platform, show in (("darwin", "\tstate = running\n\tpid = 4242\n"), ("linux", "4242\n")):
        cfg, seen = _watch_env(tmp_path / platform, monkeypatch, platform, [none] * 4)
        fake, ps = bridge._run, {"pgrep": "4250\n", "etime": "00:08\n"}

        def run(argv, timeout=60, inp=None, fake=fake, ps=ps, show=show):
            if argv[:2] == ["launchctl", "print"] or argv[1:4] == ["--user", "show", "-p"]:
                seen["run"].append(" ".join(argv))
                return subprocess.CompletedProcess(argv, 0, show, "")
            if argv[0] == "pgrep":
                assert argv[-2:] == ["4242", "ssh"]   # the service's own ssh child, by exact name
                return subprocess.CompletedProcess(argv, 0 if ps["pgrep"] else 1, ps["pgrep"], "")
            if argv[:3] == ["ps", "-o", "comm="]:   # the service itself is a relay, not an ssh
                return subprocess.CompletedProcess(argv, 0, "python3\n", "")
            if argv[0] == "ps":
                assert argv[-1] == "4250"
                return subprocess.CompletedProcess(argv, 0, ps["etime"], "")
            return fake(argv, timeout, inp)

        monkeypatch.setattr(bridge, "_run", run)
        t0, svc = 1_000_000.0, bridge.label("box-1", "auto")
        # its service manager started it 8 s ago: no listener yet is a login still under way, not a stale session
        assert bridge_watch.run_pass(cfg, platform, t0 - 30) == [f"{svc}: still logging in (8s); not restarted this pass"]
        assert seen["release"] == [] and not any("kickstart" in c or "restart --" in c for c in seen["run"])
        assert not json.loads((bridge.HOME_DIR / bridge_watch.STATE).read_text())["fail"]   # no failure: no heal later
        ps["etime"] = "10:00\n"   # a session up 10 min with no listener is stale: restarted on the first pass
        out = bridge_watch.run_pass(cfg, platform, t0)
        assert seen["release"] == [(svc, "auto", [2301])] and out[0].endswith("restarted")
        ps["etime"] = "00:08\n"   # the restarted session logging in is spared too, once its restart gap has passed
        t1 = t0 + bridge_watch.RESTART_GAP_S[1]
        assert bridge_watch.run_pass(cfg, platform, t1) == [f"{svc}: still logging in (8s); not restarted this pass"]
        assert len(seen["release"]) == 1
        ps["etime"] = "1-02:03:04\n"
        assert bridge_watch.login_age({"service": svc}, platform) == 93784
        ps["etime"] = "garbage\n"
        assert bridge_watch.login_age({"service": svc}, platform) is None
        # no ssh yet (its random start wait) or an unreadable age: restarted as before, once its gap allows
        ps["pgrep"] = ""
        out = bridge_watch.run_pass(cfg, platform, t1 + 30)
        assert len(seen["release"]) == 2 and out[0].endswith("restarted")


def test_bridge_watch_dest_state_by_the_route_the_relay_takes(monkeypatch):
    # cells: direct-target, interface-target
    from ttp import bridge_relay, bridge_watch
    calls = []
    monkeypatch.setattr(bridge_relay.time, "monotonic", lambda: 0)

    class Conn:
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def settimeout(self, timeout):
            calls.append(("read timeout", timeout))

        def recv(self, limit):
            calls.append(("read", limit))
            chunk = self.chunks.pop(0) if self.chunks else b""
            if isinstance(chunk, Exception):
                raise chunk
            return chunk

        def close(self):
            calls.append("closed")

    def bound(host, iface, port=22, timeout=None):
        calls.append((host, iface, port, timeout))
        if host == "h2":
            raise OSError("no route")
        if host in ("h9", "h10"):
            raise socket.timeout("timed out") if host == "h9" else TimeoutError(f"{host}: connect timed out")
        if host == "h8":
            return Conn([b"SSH-1.99-OpenSSH\r\n"])
        if host in ("h4", "h5", "h6", "h7"):
            payload = (b"HTTP/1.1 400\r\n" if host == "h4" else TimeoutError("no banner") if host == "h6"
                       else b"SSH-2.0-\n" if host == "h7" else b"")
            return Conn([payload])
        return Conn([b"SSH-2.", b"0-OpenSSH\r\n"])

    monkeypatch.setattr(bridge_relay, "bound_connect", bound)
    assert bridge_watch.dest_state({"target": "h1", "interface": ""}) == "up"   # a bounded lookup, no interface
    assert bridge_watch.dest_state({"target": "h2", "interface": "en9"}) == "unreachable"
    assert bridge_watch.dest_state({"target": "h3", "to": 8022, "interface": ""}) == "up"
    assert bridge_watch.dest_state({"target": "h4", "interface": ""}) == "no banner"
    assert bridge_watch.dest_state({"target": "h5", "interface": ""}) == "no banner"   # EOF without a banner
    assert bridge_watch.dest_state({"target": "h6", "interface": ""}) == "unknown"   # a bounded read times out
    assert bridge_watch.dest_state({"target": "h7", "interface": ""}) == "no banner"   # nonempty software version
    assert bridge_watch.dest_state({"target": "h8", "interface": ""}) == "up"   # SSH 1.x compatibility banner
    assert bridge_watch.dest_state({"target": "h9", "interface": ""}) == "unreachable"   # connect timeout
    assert bridge_watch.dest_state({"target": "h10", "interface": ""}) == "unreachable"   # connect deadline spent
    assert calls == [
        ("h1", "", 22, 5), ("read timeout", 5), ("read", 64), ("read timeout", 5), ("read", 64), "closed",
        ("h2", "en9", 22, 5),
        ("h3", "", 8022, 5), ("read timeout", 5), ("read", 64), ("read timeout", 5), ("read", 64), "closed",
        ("h4", "", 22, 5), ("read timeout", 5), ("read", 64), "closed",
        ("h5", "", 22, 5), ("read timeout", 5), ("read", 64), "closed",
        ("h6", "", 22, 5), ("read timeout", 5), ("read", 64), "closed",
        ("h7", "", 22, 5), ("read timeout", 5), ("read", 64), "closed",
        ("h8", "", 22, 5), ("read timeout", 5), ("read", 64), "closed",
        ("h9", "", 22, 5), ("h10", "", 22, 5)]

def test_bridge_banner_read_has_one_overall_deadline(monkeypatch):
    # cells: fragmented-input-cannot-extend-deadline
    from ttp import bridge_relay
    clock = [0.0]
    monkeypatch.setattr(bridge_relay.time, "monotonic", lambda: clock[0])

    class Slow:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

        def recv(self, limit):
            clock[0] += 4
            return b"S"

    sock = Slow()
    with pytest.raises(TimeoutError):
        bridge_relay.banner_ok(sock, timeout=5)
    assert sock.timeouts == [5, 1] and clock[0] == 8


def test_bridge_watch_resolves_a_destination_within_a_bound_before_probing_it(monkeypatch):
    # cells: resolve-ok, resolve-refused, resolve-bounded
    import time
    from ttp import bridge_relay, bridge_watch
    monkeypatch.setattr(bridge_relay, "_resolve", lambda host, port, t: [(2, 1, 6, "", ("127.0.0.1", port))])
    assert bridge_watch.dest_resolves({"target": "h.example.invalid", "interface": ""})
    monkeypatch.setattr(bridge_relay, "_resolve", lambda host, port, t: (_ for _ in ()).throw(OSError("no such name")))
    assert not bridge_watch.dest_resolves({"target": "gone.example.invalid", "interface": ""})
    real_gai = bridge_relay.socket.getaddrinfo
    monkeypatch.setattr(bridge_watch, "RESOLVE_S", 0.2)
    monkeypatch.setattr(bridge_relay.socket, "getaddrinfo",
                        lambda *a, **k: (time.sleep(30), real_gai(*a, **k)))
    t0 = time.monotonic()
    assert not bridge_watch.dest_resolves({"target": "slow.example.invalid", "to": 8022, "interface": ""})
    assert time.monotonic() - t0 < 4.5   # the lookup is bounded, not waited out


def test_bridge_watch_never_probes_a_forward_whose_destination_does_not_resolve(tmp_path, monkeypatch):
    # cells: unresolvable-skipped-and-logged-once, no-restart, probe-skipped
    from ttp import bridge_watch
    watch = [{"label": "my-forward", "box": "box-2", "port": 2400, "target": "gone.example.invalid:22"}]
    cfg, seen = _watch_env(tmp_path, monkeypatch, "linux", ["ttp-watch-done\n"] * 3, watch=watch, agents=False)
    asked = []
    monkeypatch.setattr(bridge_watch, "dest_resolves", lambda d: False)
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: asked.append(d) or "up")
    out = bridge_watch.run_pass(cfg, "linux", 1_000_000.0)
    assert "2400" not in seen["box"][0]   # the port is never probed on the box
    assert asked == []                     # nor its destination: nothing connects to either end
    assert len(out) == 1 and "far side unreachable from the bridge" in out[0] and "nothing restarted" in out[0]
    assert seen["release"] == [] and not any("restart" in c for c in seen["run"])
    assert bridge_watch.run_pass(cfg, "linux", 1_050_000.0) == []   # logged once per state change


def test_bridge_watch_check_distinguishes_a_banner_silence_and_no_listener_with_stubs(tmp_path, monkeypatch):
    # cells: check-up, check-non-banner-down, check-eof-down, check-none, check-connect-deadline, check-done
    import os
    import shutil
    import subprocess
    import time
    from ttp import bridge_watch
    fake = tmp_path / "bin" / "bash"
    fake.parent.mkdir()
    fake.write_text("""#!/bin/sh
case "$4" in
  2301) printf 'SSH-2.'; printf '0-OpenSSH\r\n' ;;
  2302) exit 1 ;;   # the real probe prints nothing when the data is not an SSH banner
  2303) exit 0 ;;
  2304) exit 7 ;;
  2305) sleep 2 ;;   # the outer timeout bounds the whole probe, not only its banner read
esac
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent) + os.pathsep + os.environ["PATH"])
    assert shutil.which("bash") == str(fake)
    started = time.monotonic()
    r = subprocess.run(["sh", "-c", bridge_watch.CHECK, "x", "0.1", "2301", "2302", "2303", "2304", "2305"],
                       capture_output=True, text=True, timeout=10)
    lines = r.stdout.splitlines()
    assert r.returncode == 0 and lines[-1] == "ttp-watch-done"
    assert sorted(lines[:-2]) == ["down 2302", "down 2303", "down 2305", "none 2304", "up 2301"]
    assert lines[-2].startswith("ttp-watch-took ") and time.monotonic() - started < 1.5


def test_bridge_watch_resets_a_failed_systemd_unit_before_restarting_it(tmp_path, monkeypatch):
    # cells: failed-reset-then-restart
    from ttp import bridge, bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "linux", ["down 2301\nttp-watch-done\n"], loaded="failed")
    out = bridge_watch.run_pass(cfg, "linux", 1_000_000.0)
    unit = bridge.label("box-1", "auto") + ".service"
    assert seen["run"][-2:] == [f"systemctl --user reset-failed -- {unit}", f"systemctl --user restart -- {unit}"]
    assert out[0].endswith("restarted")


def test_bridge_watch_heals_a_listed_hand_made_service(tmp_path, monkeypatch):
    # cells: hand-made-healed, restart-paced, watch-config
    import pytest
    from ttp import bridge, bridge_watch
    watch = [{"label": "my-forward", "box": "box-2", "port": 2400}]
    cfg, seen = _watch_env(tmp_path, monkeypatch, "linux", ["down 2400\nttp-watch-done\n"] * 3, watch=watch,
                           agents=False)
    t0 = 1_000_000.0
    out = bridge_watch.run_pass(cfg, "linux", t0)
    assert seen["box"] == ["box-2"] and seen["release"] == [("my-forward", "", [2400])]
    assert seen["run"][-1] == "systemctl --user restart -- my-forward.service" and out[0].endswith("restarted")
    bridge_watch.run_pass(cfg, "linux", t0 + 30)   # still down, but just restarted: no second restart yet
    assert len(seen["release"]) == 1
    for bad in ([{"label": "x y", "box": "b", "port": 2400}], [{"label": "x", "box": "b", "port": 22}],
                [{"label": "x", "box": "b"}], {"x": 1}, [{"label": "x", "box": "b", "port": 2400, "target": "h"}],
                [{"label": "x", "box": "b", "port": 2400, "target": "-h:22"}],
                [{"label": "x", "box": "b", "port": 2400, "target": "h:22", "interface": "e n"}],
                [{"label": "x", "box": "b", "port": 2400, "interface": "en9"}],
                [{"label": "x", "box": "b", "port": 2400, "extra": 1}]):
        with pytest.raises(bridge.BadConfig):
            bridge.parse({"boxes": {"b": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [{"name": "h", "target": "h.example.com", "port": 2301}]}}}}, "watch": bad})
    assert bridge.parse({"boxes": {"b": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [{"name": "h", "target": "h.example.com", "port": 2301}]}}}}})["watch"] == []


def test_bridge_watch_hand_made_service_without_a_target_is_restarted_once_while_it_stays_silent(tmp_path, monkeypatch):
    # cells: no-target-one-heal, logged-once, heals-again-on-change, held-across-sleep
    from ttp import bridge_watch
    watch = [{"label": "my-forward", "box": "box-2", "port": 2400}]
    down, none = "down 2400\nttp-watch-done\n", "none 2400\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "linux", [down, down, down, none, down, down, down, down],
                           watch=watch, agents=False)
    t0 = 1_000_000.0
    assert bridge_watch.run_pass(cfg, "linux", t0)[0].endswith("restarted") and len(seen["release"]) == 1
    out = bridge_watch.run_pass(cfg, "linux", t0 + 60)   # still silent: it may be a live forward whose target is off
    assert len(seen["release"]) == 1 and len(out) == 1 and "names no target" in out[0]
    assert bridge_watch.run_pass(cfg, "linux", t0 + 120) == [] and len(seen["release"]) == 1   # logged once
    bridge_watch.run_pass(cfg, "linux", t0 + 180)   # its check changed: no listener now, so it is healed again
    assert len(seen["release"]) == 2
    bridge_watch.run_pass(cfg, "linux", t0 + 240)   # changed back to silent: one more heal, paced, then it waits
    bridge_watch.run_pass(cfg, "linux", t0 + 330)
    bridge_watch.run_pass(cfg, "linux", t0 + 400)
    assert len(seen["release"]) == 3
    bridge_watch.run_pass(cfg, "linux", t0 + 700)   # a gap like a sleep changes nothing: still held
    assert len(seen["release"]) == 3
    assert sum(c == "systemctl --user restart -- my-forward.service" for c in seen["run"]) == 3


def test_bridge_watch_takes_no_decision_from_the_time_between_passes(tmp_path, monkeypatch):
    # cells: slow-pass-keeps-backoff, slow-pass-keeps-hold, sleep-heals-first-pass, network-change-lifts-hold, caps
    import os
    from ttp import bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [None, None, None])
    t0 = 1_000_000.0
    bridge_watch.run_pass(cfg, "darwin", t0)
    bridge_watch.run_pass(cfg, "darwin", t0 + 31)   # second miss: next check 60s later
    assert len(seen["box"]) == 2
    # a pass 50s later (after a slow one) is still inside the 60s wait: no early check
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 31 + 50) == [] and len(seen["box"]) == 2
    bridge_watch.run_pass(cfg, "darwin", t0 + 31 + 50 + 600)   # the first pass after a sleep asks the box
    assert len(seen["box"]) == 3
    # a hand-made forward with no target stays held across the same gaps; a network change lifts it once
    down = "down 2400\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", [down] * 6,
                           watch=[{"label": "my-forward", "box": "box-2", "port": 2400}], agents=False)
    bridge_watch.run_pass(cfg, "darwin", t0)
    for t in (t0 + 60, t0 + 150, t0 + 245):   # slow passes and long gaps
        bridge_watch.run_pass(cfg, "darwin", t)
    assert len(seen["release"]) == 1
    (tmp_path / "b" / "netconf").write_text("x")
    os.utime(tmp_path / "b" / "netconf", (t0 + 300, t0 + 300))
    bridge_watch.run_pass(cfg, "darwin", t0 + 300)   # the first stamp only records the network state
    assert len(seen["release"]) == 1
    os.utime(tmp_path / "b" / "netconf", (t0 + 330, t0 + 330))
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 330)
    assert len(seen["release"]) == 2 and out[0].endswith("restarted")
    assert max(bridge_watch.BACKOFF_S) <= 60 and not hasattr(bridge_watch, "WAKE_GAP_S")


def test_bridge_watch_hand_made_service_with_a_target_heals_only_when_the_target_answers(tmp_path, monkeypatch):
    # cells: watch-target-down-left-alone, watch-target-up-heals, watch-target-config
    from ttp import bridge, bridge_watch
    watch = [{"label": "my-forward", "box": "box-2", "port": 2400, "target": "host-9.example.com:8022",
              "interface": "en9"}]
    down = "down 2400\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "linux", [down, down], watch=watch, agents=False)
    assert cfg["watch"][0] == {"label": "my-forward", "box": "box-2", "port": 2400,
                                    "target": "host-9.example.com", "to": 8022, "interface": "en9"}
    asked = []
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: asked.append(d) or "unreachable")
    t0 = 1_000_000.0
    out = bridge_watch.run_pass(cfg, "linux", t0)
    assert asked == [{"target": "host-9.example.com", "to": 8022, "interface": "en9"}]
    assert seen["release"] == [] and not any("restart" in c for c in seen["run"])
    assert len(out) == 1 and "far side unreachable from the bridge" in out[0]
    assert bridge_watch.run_pass(cfg, "linux", t0 + 60) == [] and seen["release"] == []   # logged once
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "linux", [down, down], watch=watch, agents=False)
    monkeypatch.setattr(bridge_watch, "dest_state", lambda d: "up")
    assert bridge_watch.run_pass(cfg, "linux", t0)[0].endswith("restarted")
    assert seen["release"] == [("my-forward", "", [2400])]
    bridge_watch.run_pass(cfg, "linux", t0 + 60)   # its target answers, so a silent port is stale: healed again
    assert len(seen["release"]) == 2
    assert bridge.parse({"boxes": {"b": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [{"name": "h", "target": "h.example.com", "port": 2301}]}}}}, "watch": [{"label": "m", "box": "b", "port": 2400, "target": "10.0.0.5:22"}]})[
        "watch"][0]["interface"] == ""


def test_bridge_watch_service_runs_every_interval_and_on_network_change(tmp_path, monkeypatch):
    # cells: launchd-plist, systemd-timer
    import plistlib
    from ttp import bridge_watch
    monkeypatch.setenv("HOME", str(tmp_path))
    plist = plistlib.loads(bridge_watch.contents("darwin")[0])
    assert plist["StartInterval"] <= 30 and plist["WatchPaths"] == ["/Library/Preferences/SystemConfiguration"]
    assert plist["ProgramArguments"][-2:] == ["bridge", "watch"] and "KeepAlive" not in plist
    svc, timer = (c.decode() for c in bridge_watch.contents("linux"))
    assert "Type=oneshot" in svc and "bridge watch" in svc and "OnUnitActiveSec=30" in timer


def test_bridge_services_run_the_installed_release_wherever_setup_ran_from(tmp_path, monkeypatch):
    # cells: watch-launchd, watch-systemd, gh-pull, cert-renew-launchd, cert-renew-systemd, no-install-this-copy
    import plistlib
    import subprocess
    from pathlib import Path
    from ttp import bridge, bridge_cert, bridge_watch, ghqueue, hoststate, release
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None: subprocess.CompletedProcess(argv, 0, "", ""))
    here = str(Path(bridge_watch.__file__).resolve().parent.parent)   # the copy setup runs from (a worktree's, say)

    def written() -> dict:
        cert = {}
        for platform in ("darwin", "linux"):
            bridge_cert.schedule(None, platform)
            cert[platform] = ((tmp_path / "Library" / "LaunchAgents" / f"{bridge_cert.LABEL}.plist").read_bytes()
                              if platform == "darwin" else
                              b"".join(f.read_bytes() for f in sorted((tmp_path / "units").glob(f"{bridge_cert.LABEL}*"))))
        return {"watch-launchd": " ".join(plistlib.loads(bridge_watch.contents("darwin")[0])["ProgramArguments"]),
                "watch-systemd": bridge_watch.contents("linux")[0].decode(),
                "gh-pull": " ".join(ghqueue.service_argv("box-1")),
                "cert-renew-launchd": str(plistlib.loads(cert["darwin"])["EnvironmentVariables"]),
                "cert-renew-systemd": cert["linux"].decode()}
    for mod in (release, bridge_cert):
        monkeypatch.setattr(mod, "HOME_DIR", tmp_path / "ttp")
    # no `ttp setup` has installed a release yet: this copy is the only one there is
    assert all(f"PYTHONPATH={here}" in v or f"'PYTHONPATH': '{here}'" in v for v in written().values())
    rt = tmp_path / "ttp" / "lib" / "9.9.9" / "runtime"
    (rt / "ttp").mkdir(parents=True)
    (rt / "ttp" / "__init__.py").write_text('__version__ = "9.9.9"\n')
    (tmp_path / "ttp" / "lib" / "current").symlink_to("9.9.9")
    # setup installed 9.9.9 and points current at it: every service it writes runs that release, never this copy,
    # by its versioned path (an upgrade changes the unit, so its service restarts onto the new code)
    for cell, v in written().items():
        assert str(rt.resolve()) in v and here not in v, cell


def test_bridge_watch_release_runs_the_box_cleanup_for_only_the_dead_ports(tmp_path, monkeypatch):
    # cells: release-argv
    import json
    from ttp import bridge, bridge_relay, bridge_watch
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    got = []
    monkeypatch.setattr(bridge_relay, "clean", lambda ssh, prefix, ports, link="", active_s=60, moving=None: got.append((ssh, prefix, ports)) or True)
    cfg = bridge.parse(json.loads(json.dumps({"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}})))
    assert bridge_watch.release(cfg, {"service": "s", "box": "box-1", "ports": [2301], "agent": "auto"}, [2301])
    assert bridge_watch.release(cfg, {"service": "m", "box": "box-2", "ports": [2400], "agent": ""}, [2400])
    (ssh1, p1, ports1), (ssh2, p2, ports2) = got
    cid = bridge_relay.computer_id(str(bridge.relay_dir("box-1", "auto")))
    assert p1 == f"{cid}/box-1/auto/" and ports1 == [2301] and "-R" in ssh1   # the session's own login options
    assert p2 == f"{cid}/watch/" and ports2 == [2400] and ssh2[-2:] == ["box-2", "true"] and "-R" not in ssh2


def test_a_machine_hold_tears_down_refuses_and_hands_back_only_that_boxs_bridge(env, tmp_path, monkeypatch):
    # cells: hold-teardown, hold-refuse, hold-status, hold-handback
    # A box whose machine is held for every project (or out whole) loses its bridge sessions (agent forwarding
    # and the gh bridge) at the watcher's next pass, gets no new one, no certificate renewal and no ssh at all,
    # with the hold's reason; once the hold ends they start again. Other boxes are untouched.
    import json
    import subprocess
    from ttp import bridge, bridge_watch, fleethold, hoststate, machines
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path / "ttp")
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(bridge_watch, "install", lambda platform=None: "installed")
    seen = {"box": [], "run": []}
    monkeypatch.setattr(bridge, "_run_box", lambda b, script, timeout=40, inp=None: seen["box"].append(b)
                        or subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None: seen["run"].append(" ".join(argv))
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    box = {"login": {}, "gh_pull": True, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}
    cfg = bridge.parse(json.loads(json.dumps({"boxes": {"box-a": box, "box-b": box}})))
    for h in ("box-a", "box-b"):
        machines.add(h)
    bridge.setup(cfg, ["box-a", "box-b"], "linux")
    sessions = [(b, an) for b in ("box-a", "box-b") for an in ("auto", bridge.GH_PULL)]
    assert all(bridge.service_file(b, an, "linux").is_file() for b, an in sessions)
    fleethold.set_hold("box-a", "lent to another team", "user", "beta")
    seen["box"].clear(), seen["run"].clear()
    out = bridge_watch.run_pass(cfg, "linux", 1_000_000.0)
    assert [ln for ln in out if ln.startswith("box-a")] == [
        f"box-a {an}: stopped and removed (held machine-wide (hold 1) by beta for the user: lent to another team)"
        for an in ("auto", bridge.GH_PULL)], out
    assert not any(ln.startswith("box-b") and "stopped" in ln for ln in out)
    assert [s for s in sessions if bridge.service_file(*s, "linux").is_file()] == sessions[2:], "only box-a's go"
    assert all("box-a" in c for c in seen["run"] if "disable" in c) and "box-a" not in seen["box"], "no ssh to box-a"
    got = bridge.setup(cfg, ["box-a", "box-b"], "linux")
    assert got[0].startswith("box-a: refused: held machine-wide (hold 1)") and "lent to another team" in got[0]
    assert "box-a" not in seen["box"] and not bridge.service_file("box-a", "auto", "linux").is_file()
    assert any(ln.startswith("box-b auto: ") for ln in got), "box-b is set up as before"
    lines, rc = bridge.status(cfg, ["box-a"], "linux")
    assert lines[0].startswith("box-a: held, not probed (held machine-wide") and "box-a" not in seen["box"]
    from ttp import bridge_cert
    for check in (bridge_cert.renew, bridge_cert.status):
        lines, rc = check({"cert": {}}, ["box-a"])
        assert (lines, rc) == ([lines[0]], 0) and lines[0].startswith("box-a: held, not probed (held machine-wide")
    assert "box-a" not in seen["box"], "no certificate ssh either"
    bridge_watch.run_pass(cfg, "linux", 1_000_100.0)
    assert "box-a" not in seen["box"] and "box-b" in seen["box"], "the watcher checks box-b only"
    fleethold.lift("box-a", True, "test")
    out = bridge_watch.run_pass(cfg, "linux", 1_000_200.0)
    assert [ln for ln in out if ln.startswith("box-a ")] == [
        f"box-a {an}: systemd user unit started (its hold ended)" for an in ("auto", bridge.GH_PULL)], out
    assert "box-a" in seen["box"], "and it is checked again"
    assert all(bridge.service_file(b, an, "linux").is_file() for b, an in sessions)
    assert bridge.hold_pass(cfg, "linux") == [], "handed back once"


def test_bridge_setup_installs_the_relay_copy_and_starts_one_service_per_session(tmp_path, monkeypatch):
    """setup() through its own door: it writes the box's block over ssh, starts one service per session
    (_start_service: the agent's and the gh-pull loop's) and installs the relay copy the session's
    service argv names, readable by this account only."""
    # cells: setup-entry, setup-relay-copy
    import stat
    import subprocess
    from pathlib import Path
    from ttp import bridge, bridge_watch, hoststate, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)   # held_boxes reads fleet holds, outages and pauses
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "RELAY", tmp_path / "bridge_relay.py")
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(bridge_watch, "install", lambda platform=None: "installed")
    ran = {"box": [], "run": []}
    monkeypatch.setattr(bridge, "_run_box", lambda b, script, timeout=40, inp=None:
                        ran["box"].append(b) or subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None:
                        ran["run"].append(" ".join(argv)) or subprocess.CompletedProcess(argv, 0, "", ""))
    login_sock = str(tmp_path / "agents" / "login.sock")
    cfg = bridge.parse({"boxes": {"box-1": {"login": {"agent": login_sock}, "gh_pull": True,
                                   "agents": {"auto": {"agent": "env", "forward": [
                                       {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}})
    out = bridge.setup(cfg, ["box-1"], "linux")
    assert out == ["box-1: block written (new config)", "box-1 auto: systemd user unit started",
                   "box-1 gh-pull: systemd user unit started", "self-heal watch: installed"], out
    assert bridge.RELAY.read_bytes() == Path(bridge.__file__).with_name("bridge_relay.py").read_bytes()
    assert stat.S_IMODE(bridge.RELAY.stat().st_mode) == 0o600   # RELAY_MODE: this account reads it only
    auto = (tmp_path / "units" / "com.tt-project.bridge.box-1.auto.service").read_text()
    assert str(bridge.RELAY) in auto, "the session service runs the installed relay copy"
    assert login_sock in auto, "the session service logs in through the agent socket under tmp_path"
    assert "gh-pull" in (tmp_path / "units" / "com.tt-project.bridge.box-1.gh-pull.service").read_text()
    assert ran["box"] == ["box-1", "box-1"], ran["box"]   # the block write: one read, one write, over ssh
    assert all("systemctl" in c for c in ran["run"]) and len(ran["run"]) == 6, ran["run"]


def test_bridge_status_flags_a_gh_pull_loop_that_keeps_restarting(tmp_path, monkeypatch):
    """Each start of `ttp bridge gh-pull --loop` is recorded; status (the bridge heal check) fails with a
    CRASH LOOP line once it started CRASH_STARTS times within CRASH_WINDOW_S with no round finished, though its service file is there."""
    import subprocess
    from ttp import bridge
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge, "_run_box", lambda *a, **k: subprocess.CompletedProcess([], 255, "", "no route"))
    agents = {"a": {"agent": "env", "direct": [{"name": "h"}]}}
    cfg = bridge.parse({"boxes": {"box-1": {"agents": agents, "gh_pull": True}}})
    now = time.time()
    for i in range(bridge.CRASH_STARTS - 1):
        bridge.loop_started("box-1", now - 60 * i)
    bridge.loop_started("box-1", now - bridge.CRASH_WINDOW_S - 5)   # an old start does not count
    assert bridge.crash_loop("box-1", now) == 0
    lines, _ = bridge.status(cfg, ["box-1"], "linux")
    assert not any("CRASH LOOP" in ln for ln in lines)
    (tmp_path / f"bridge-box-1-{bridge.GH_PULL}.log").write_text("Traceback ...\nTypeError: answer() got 3 args\n")
    bridge.loop_started("box-1", now)
    assert bridge.crash_loop("box-1", now) == bridge.CRASH_STARTS
    lines, rc = bridge.status(cfg, ["box-1"], "linux")
    assert rc == 1 and lines[0] == (f"box-1 gh-pull: CRASH LOOP (started {bridge.CRASH_STARTS} times in the last 60 min; "
                                    "its queued gh calls are not answered; log: TypeError: answer() got 3 args)"), lines
    bridge.loop_ok("box-1")   # once a round finishes the loop is no crash loop, at once
    lines, rc = bridge.status(cfg, ["box-1"], "linux")
    assert not any("CRASH LOOP" in ln for ln in lines)
    for _ in range(30):
        bridge.loop_started("box-1", now)
    assert len((tmp_path / f"bridge-box-1-{bridge.GH_PULL}.starts").read_text().split()) <= 2 * bridge.CRASH_STARTS + 1


def test_bridge_refresh_moves_an_installed_watch_onto_the_new_runtime_with_no_bridge_config(tmp_path, monkeypatch):
    # cells: watch-moves-darwin, watch-moves-linux
    # A Mac whose bridge config is gone (or never written) still runs the watch from an old release:
    # `ttp setup` (bridge.refresh) rewrites it to the runtime of the release it installs.
    import plistlib
    import subprocess
    from ttp import bridge, bridge_watch, hoststate, release
    monkeypatch.delenv("TTP_TEST_NO_BRIDGE_REFRESH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path / "ttp")
    monkeypatch.setattr(hoststate, "unit_dir", lambda: tmp_path / "units")
    ran = []
    monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None: ran.append(argv) or
                        subprocess.CompletedProcess(argv, 113 if argv[:2] == ["launchctl", "print"] else 0, "", ""))
    monkeypatch.setattr(release, "service_runtime", lambda: tmp_path / "lib" / "0.0.1" / "runtime")
    conf = tmp_path / "no-bridge.json"
    for platform in ("darwin", "linux"):
        assert bridge.refresh(platform, conf) == []   # no watch installed: nothing is put there
        bridge_watch.install(platform)
        monkeypatch.setattr(release, "service_runtime", lambda: tmp_path / "lib" / "0.0.2" / "runtime")
        out = bridge.refresh(platform, conf)
        assert out and out[0].startswith("bridge self-heal watch: "), out
        f = bridge_watch.service_files(platform)[0]
        text = " ".join(plistlib.loads(f.read_bytes())["ProgramArguments"]) if platform == "darwin" else f.read_text()
        assert "lib/0.0.2/runtime" in text and "0.0.1" not in text, text
        assert bridge.refresh(platform, conf) == []   # already on it
        monkeypatch.setattr(release, "service_runtime", lambda: tmp_path / "lib" / "0.0.1" / "runtime")


def test_bridge_relay_redials_a_steady_session_that_ends_well(tmp_path, capfd, monkeypatch):
    # cells: relay-redial
    # A session that ran at least STEADY_S and lost no forward ends and redials inside the relay,
    # not through the service manager's restart pacing; a forward failure still cleans up.
    # The relay's clock is a test clock: the first session is made to span STEADY_S by advancing
    # it, so how long the fake ssh really takes on a loaded host decides nothing.
    import types
    from ttp import bridge_relay
    offset = [0.0]
    monkeypatch.setattr(bridge_relay, "time", types.SimpleNamespace(
        **{**vars(time), "monotonic": lambda: time.monotonic() + offset[0]}))
    real_session, sessions = bridge_relay.session, []

    def session(*a, **kw):
        out = real_session(*a, **kw)
        if not sessions:
            offset[0] += bridge_relay.STEADY_S
        sessions.append(1)
        return out
    monkeypatch.setattr(bridge_relay, "session", session)
    argv = _fake_relay_ssh(tmp_path / "s", ["hold", "", ""])
    monkeypatch.setenv("FAKE_HOLD_S", "0")
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 0
    calls = [c for c in _calls(tmp_path / "s") if "ttp-bridge-clean" not in c[-1]]
    assert len(calls) == 2, "the steady session redialed once; the quick session that followed ends it"
    err = capfd.readouterr().err
    assert "redialing at once" in err and "remote port forwarding failed" not in err


def test_bridge_relay_exits_on_a_session_that_dies_quickly(tmp_path, capfd):
    # cells: relay-short-session
    # A session that never reached STEADY_S still exits to the service manager, so a dying
    # session keeps its backoff.
    from ttp import bridge_relay
    argv = _fake_relay_ssh(tmp_path / "s", ["", ""])
    rc = bridge_relay.main(["--tag", "box-a/auto", str(tmp_path / "relay" / "box-a.auto"), "--", *argv])
    assert rc == 0 and len(_calls(tmp_path / "s")) == 1
    assert "redialing at once" not in capfd.readouterr().err


def _links_stubbed(tmp_path, monkeypatch):
    """Bridge and tunnel refreshes recorded, and an `ssh` on PATH that records any call: nothing real runs."""
    from ttp import bridge, tunnel
    calls = []
    monkeypatch.setattr(bridge, "refresh_checked", lambda: calls.append("bridge") or (["bridge: restarted"], 0))
    monkeypatch.setattr(tunnel, "refresh_kept", lambda *a: calls.append("tunnel") or ["tunnel: replaced"])
    fake = tmp_path / "fakebin"
    fake.mkdir()
    log = tmp_path / "ssh.log"
    (fake / "ssh").write_text(f"#!/bin/sh\necho \"$@\" >> {log}\nexit 255\n")
    (fake / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    return calls, log


@pytest.mark.parametrize("cmd", ["setup", "upgrade"])
@pytest.mark.parametrize("no_refresh", [False, True])
def test_setup_and_upgrade_no_refresh_restart_no_bridge_session_or_kept_tunnel(env, tmp_path, monkeypatch, capsys,
                                                                                cmd, no_refresh):
    # cells: setup-no-refresh, upgrade-no-refresh
    from ttp import cli, notifier, service
    calls, ssh_log = _links_stubbed(tmp_path, monkeypatch)
    monkeypatch.setattr(notifier, "refresh", lambda *a, **k: [])
    monkeypatch.setattr(service, "restart", lambda p, **kw: "restarted")
    monkeypatch.setattr(cli, "_upgrade", lambda *a, **k: None)   # the template merge is not under test
    argv = ["setup", "--bin-dir", str(tmp_path / "bin"), "--force"] if cmd == "setup" else ["upgrade", make(env).name]
    try:
        cli.main(argv + (["--no-refresh"] if no_refresh else []))
    except SystemExit as e:
        assert e.code in (0, None, cli.RESTART_DEFERRED), capsys.readouterr()
    out = capsys.readouterr().out
    if no_refresh:
        assert calls == [] and not ssh_log.exists(), (calls, out)
        assert "bridge sessions and kept tunnels: not restarted (--no-refresh)" in out, out
    else:
        assert calls == ["bridge", "tunnel"], out
        assert "bridge: restarted" in out and "tunnel: replaced" in out and "--no-refresh" not in out, out


def test_ship_runtime_passes_no_refresh_to_the_remote_setup(monkeypatch):
    from ttp import cli
    cmds = []
    monkeypatch.setattr(cli, "remote_version", lambda host: "")
    monkeypatch.setattr(cli, "source_commit", lambda: "abc")
    monkeypatch.setattr(cli.subprocess, "check_call", lambda c, **k: cmds.append(c))
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: types.SimpleNamespace(stdout=None, wait=lambda: 0))
    cli.ship_runtime("box", ("--no-refresh",))
    cli.ship_runtime("box")
    setups = [c[-1] for c in cmds if "bin/ttp setup" in c[-1]]
    assert setups[0].endswith("bin/ttp setup --no-refresh >/dev/null") and setups[1].endswith("bin/ttp setup >/dev/null")


def test_bridge_watch_probe_limit_follows_the_measured_round_trip_within_its_bounds():
    # cells: limit-floor, limit-scaled, limit-cap, rtt-less-box-time, rtt-no-took-slow-probe, rtt-keeps-eight
    from ttp import bridge, bridge_watch
    pol = dict(bridge.HEALTH)
    limit = bridge_watch.probe_limit
    assert limit({}, pol) == 6 and limit({"rtt": [0.05, 0.3]}, pol) == 6   # a fast link keeps the floor
    assert limit({"rtt": [0.1, 2.0, 0.2]}, pol) == 10                       # the slowest recent login, five round trips
    assert limit({"rtt": [1.5]}, pol) == 8                                  # whole seconds, rounded up
    assert limit({"rtt": [20.0]}, pol) == 30                                # the cap
    assert limit({"rtt": [20.0]}, {**pol, "probe_cap_s": 12, "probe_floor_s": 9}) == 12
    st = {}
    bridge_watch.note_rtt(st, 3.5, "up 2301\nttp-watch-took 3000\nttp-watch-done\n")   # the box's own 3 s are not the link's
    assert st["rtt"] == [0.5]
    bridge_watch.note_rtt(st, 9.0, "down 2301\nttp-watch-done\n")   # a slow probe and no took line: nothing to learn
    assert st["rtt"] == [0.5]
    bridge_watch.note_rtt(st, 0.4, "up 2301\nttp-watch-done\n")
    assert st["rtt"] == [0.5, 0.4]
    for i in range(10):
        bridge_watch.note_rtt(st, 1.0 + i, "up 2301\nttp-watch-done\n")
    assert len(st["rtt"]) == bridge_watch.RTT_KEEP and st["rtt"][-1] == 10.0


def test_bridge_watch_check_gets_a_time_limit_that_grows_with_the_link(tmp_path, monkeypatch):
    # cells: limit-in-script, limit-from-state, rtt-saved
    import json
    from ttp import bridge, bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", ["up 2301\nttp-watch-done\n"] * 2)
    scripts = []
    inner = bridge._run_box
    monkeypatch.setattr(bridge, "_run_box", lambda b, script, timeout=40, inp=None: scripts.append((script, timeout)) or inner(b, script, timeout, inp))
    assert bridge_watch.run_pass(cfg, "darwin", 1_000_000.0) == []
    assert " ttp-watch 6 2301" in scripts[0][0]                      # no round trip seen yet: the floor
    st = json.loads((tmp_path / "ttp" / "bridge-watch.json").read_text())
    assert len(st["rtt"]) == 1 and st["rtt"][0] < 1                  # this check's login time is kept
    st["rtt"] = [2.0]   # the link got slow
    (tmp_path / "ttp" / "bridge-watch.json").write_text(json.dumps(st))
    assert bridge_watch.run_pass(cfg, "darwin", 1_000_031.0) == []
    assert " ttp-watch 10 2301" in scripts[1][0] and scripts[1][1] == 10 + 34   # its login may wait as long as the probe


def test_bridge_watch_one_missed_check_never_restarts_and_a_heal_resets_the_count(tmp_path, monkeypatch):
    # cells: miss-1-kept, miss-2-kept, heal-resets, third-in-a-row-restarts, restart-logged-with-reason
    import json
    from ttp import bridge, bridge_watch
    down, up = "down 2301\nttp-watch-done\n", "up 2301\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down, down, up, down, down, down], misses=3)
    t0 = 1_000_000.0
    svc = bridge.label("box-1", "auto")
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert out == [f"{svc}: port 2301 on box-1 did not answer (miss 1 of 3); not restarted"]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 30) == [f"{svc}: port 2301 on box-1 did not answer (miss 2 of 3); not restarted"]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 60) == []   # it answered: the count starts over
    assert not any("kickstart" in c for c in seen["run"]) and seen["release"] == []
    assert "(miss 1 of 3)" in bridge_watch.run_pass(cfg, "darwin", t0 + 90)[0]
    assert "(miss 2 of 3)" in bridge_watch.run_pass(cfg, "darwin", t0 + 120)[0]
    assert seen["release"] == [] and not any("kickstart" in c for c in seen["run"])
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 150)
    assert len(out) == 1 and "(check 3 in a row, round trip " in out[0] and out[0].endswith("; restarted")
    assert seen["release"] == [(svc, "auto", [2301])] and any("kickstart" in c for c in seen["run"])
    rows = [json.loads(ln) for ln in (tmp_path / "ttp" / "bridge-restarts.log").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["service"] == svc and rows[0]["box"] == "box-1" and rows[0]["at"] == t0 + 150
    assert rows[0]["why"] == "port 2301 did not answer in 3 checks in a row"
    assert rows[0]["probe_limit_s"] == 6 and "rtt_s" in rows[0]


def test_bridge_watch_the_miss_count_is_the_config_keys(tmp_path, monkeypatch):
    # cells: misses-from-config
    from ttp import bridge, bridge_watch
    down = "down 2301\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down] * 5, misses=2)
    assert bridge.HEALTH["misses"] == 2   # (the helper's monkeypatched default)
    cfg["health"] = {**cfg["health"], "misses": 5}
    for i in range(4):
        assert "not restarted" in bridge_watch.run_pass(cfg, "darwin", 1_000_000.0 + 30 * i)[0]
    assert seen["release"] == []
    assert bridge_watch.run_pass(cfg, "darwin", 1_000_000.0 + 120)[0].endswith("; restarted")


def test_bridge_watch_an_unreachable_box_needs_several_misses_before_its_bridges_restart(tmp_path, monkeypatch):
    # cells: unreachable-1-kept, unreachable-2-kept, unreachable-3-restarts, restart-logged
    import json
    from ttp import bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [None] * 4, misses=3)
    t0 = 1_000_000.0
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert out == ["box-1: not reachable; 1 of 3 checks missed, nothing restarted; next check in 30s"]
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 30)
    assert out == ["box-1: not reachable; 2 of 3 checks missed, nothing restarted; next check in 60s"]
    assert not any("kickstart" in c for c in seen["run"])
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 90)
    assert out == ["box-1: not reachable; restarted its bridges to retry the route"]
    assert sum("kickstart" in c for c in seen["run"]) == 1
    rows = [json.loads(ln) for ln in (tmp_path / "ttp" / "bridge-restarts.log").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["why"] == "box not reachable for 3 checks in a row"


def test_bridge_watch_io_bytes_reads_linux_proc_and_macos_nettop_and_says_unknown(monkeypatch):
    # cells: linux-proc, linux-unreadable, macos-nettop, macos-garbage, macos-missing-tool
    import os
    import subprocess
    from pathlib import Path
    from ttp import bridge, bridge_watch
    if Path("/proc/self/io").exists():
        a = bridge_watch.io_bytes(str(os.getpid()), "linux")
        with open(os.devnull, "wb") as f:
            f.write(b"x" * 5000)
        assert a is not None and bridge_watch.io_bytes(str(os.getpid()), "linux") >= a
    assert bridge_watch.io_bytes("999999999", "linux") is None   # no such process: unknown
    nettop = ("time,,interface,state,bytes_in,bytes_out,rx_dupe,rx_ooo,re-tx,rtt_avg,rcvsize,tx_win,tc_class,tc_mgt,"
              "cc_algo,P,C,R,W,arch,\n12:00:00.1,ssh.4242,,,1500,700,0,0,0,,,,,,,,,,,\n")
    monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None: seen.append(argv) or subprocess.CompletedProcess(argv, 0, nettop, ""))
    seen = []
    assert bridge_watch.io_bytes("4242", "darwin") == 2200
    assert seen == [["nettop", "-P", "-L", "1", "-x", "-p", "4242"]]
    for text in ("", "nothing useful\n", "time,,bytes_in,bytes_out,\n"):   # not the shape, or no row: unknown
        monkeypatch.setattr(bridge, "_run", lambda argv, timeout=60, inp=None, t=text: subprocess.CompletedProcess(argv, 0, t, ""))
        assert bridge_watch.io_bytes("4242", "darwin") is None
    def missing(argv, timeout=60, inp=None):
        raise FileNotFoundError("nettop")
    monkeypatch.setattr(bridge, "_run", missing)
    assert bridge_watch.io_bytes("4242", "darwin") is None


def test_bridge_watch_moving_counts_growth_unknown_as_active_and_no_ssh_as_idle(monkeypatch):
    # cells: baseline-counts-moved, growth-keeps-moving, keepalive-ages-out, new-ssh-new-baseline, unknown-is-active, no-ssh-idle
    from ttp import bridge, bridge_watch
    pol, t, st = dict(bridge.HEALTH), {"service": "svc"}, {}
    pid, size = {"v": "100"}, {"v": 1000}
    monkeypatch.setattr(bridge_watch, "session_pid", lambda t, platform: pid["v"])
    monkeypatch.setattr(bridge_watch, "io_bytes", lambda p, platform: size["v"])
    now = 1_000_000.0
    assert bridge_watch.moving(t, "darwin", now, st, pol)                    # the first sample of this ssh: no history, active
    size["v"] += 100   # a keepalive's bytes
    assert bridge_watch.moving(t, "darwin", now + 30, st, pol)               # still inside the window of that first sample
    assert not bridge_watch.moving(t, "darwin", now + 61, st, pol)           # nothing but keepalives for 60 s: idle
    size["v"] += 10_000   # a transfer
    assert bridge_watch.moving(t, "darwin", now + 70, st, pol)
    assert bridge_watch.moving(t, "darwin", now + 100, st, pol) and not bridge_watch.moving(t, "darwin", now + 131, st, pol)
    pid["v"] = "200"   # a new login: its counter says nothing of the past
    assert bridge_watch.moving(t, "darwin", now + 140, st, pol) and st["io"]["svc"]["pid"] == "200"
    assert not bridge_watch.moving(t, "darwin", now + 201, st, pol)
    assert not bridge_watch.moving(t, "darwin", now + 201, st, {**pol, "active_s": 1})
    size["v"] = None   # this system will not say: unknown counts as active, however long it has been
    assert bridge_watch.moving(t, "darwin", now + 9999, st, pol)
    pid["v"] = None    # no ssh at all: nothing is moving
    assert not bridge_watch.moving(t, "darwin", now + 9999, st, pol)


def test_bridge_watch_never_restarts_a_session_that_moved_bytes_in_the_last_minute(tmp_path, monkeypatch):
    # cells: busy-kept-one-line, idle-restarts, growth-keeps, restart-logged-after-idle
    import json
    from ttp import bridge, bridge_watch
    down = "down 2301\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down] * 4, misses=1, busy=None)
    size = {"v": 1000}
    monkeypatch.setattr(bridge_watch, "session_pid", lambda t, platform: "4242")
    monkeypatch.setattr(bridge_watch, "io_bytes", lambda p, platform: size["v"])
    svc, t0 = bridge.label("box-1", "auto"), 1_000_000.0
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert out == [f"{svc}: port 2301 on box-1 did not answer, but its session moved bytes in the last 60s; not restarted"]
    size["v"] += 300   # only a keepalive
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 30) == []   # said once
    assert seen["release"] == [] and not any("kickstart" in c for c in seen["run"])
    size["v"] += 50_000   # a transfer
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 61) == [] and seen["release"] == []
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 125)   # a quiet minute and more since the transfer
    assert len(out) == 1 and out[0].endswith("; restarted") and seen["release"] == [(svc, "auto", [2301])]
    assert len((tmp_path / "ttp" / "bridge-restarts.log").read_text().splitlines()) == 1
    st = json.loads((tmp_path / "ttp" / "bridge-watch.json").read_text())
    assert svc not in st["io"]   # a restarted session starts a new count


def test_bridge_watch_an_unreachable_box_keeps_the_session_that_is_moving_bytes(tmp_path, monkeypatch):
    # cells: unreachable-busy-kept, unreachable-idle-restarts
    from ttp import bridge_watch
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [None] * 3, misses=1, busy=True)
    out = bridge_watch.run_pass(cfg, "darwin", 1_000_000.0)
    assert len(out) == 1 and out[0].startswith("box-1: not reachable; kept ") and "moved bytes in the last 60s" in out[0]
    assert not any("kickstart" in c for c in seen["run"])
    cfg, seen = _watch_env(tmp_path / "b", monkeypatch, "darwin", [None], misses=1, busy=False)
    assert bridge_watch.run_pass(cfg, "darwin", 1_000_000.0) == ["box-1: not reachable; restarted its bridges to retry the route"]


def test_bridge_watch_a_cleanup_that_found_traffic_leaves_the_session_and_logs_once(tmp_path, monkeypatch):
    # cells: cleanup-kept-no-restart, said-once, restart-after-quiet
    from ttp import bridge, bridge_watch
    down = "down 2301\nttp-watch-done\n"
    cfg, seen = _watch_env(tmp_path, monkeypatch, "darwin", [down] * 3, misses=1)
    answers = iter([None, None, True])   # the box saw data on its forwards twice, then not
    monkeypatch.setattr(bridge_watch, "release",
                        lambda cfg, t, ports: seen["release"].append((t["service"], t["agent"], ports)) or next(answers))
    svc, t0 = bridge.label("box-1", "auto"), 1_000_000.0
    out = bridge_watch.run_pass(cfg, "darwin", t0)
    assert out == [f"{svc}: port 2301 on box-1 did not answer, but connections through them moved data in the last 60s; not restarted"]
    assert bridge_watch.run_pass(cfg, "darwin", t0 + 30) == [] and not any("kickstart" in c for c in seen["run"])
    out = bridge_watch.run_pass(cfg, "darwin", t0 + 60)
    assert out[0].endswith("; restarted") and any("kickstart" in c for c in seen["run"]) and len(seen["release"]) == 3


def test_bridge_watch_release_is_none_when_the_box_kept_a_moving_session(tmp_path, monkeypatch):
    # cells: release-kept-none, release-freed-true, active-s-passed
    import json
    from ttp import bridge, bridge_relay, bridge_watch
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    got = []
    outcome = {"kept": True}

    def clean(ssh, prefix, ports, link="", active_s=60, moving=None):
        got.append(active_s)
        if outcome["kept"]:
            moving.append("4242")
        return True
    monkeypatch.setattr(bridge_relay, "clean", clean)
    cfg = bridge.parse(json.loads(json.dumps({"health": {"active_s": 90}, "boxes": {"box-1": {"login": {}, "agents": {"auto": {
        "agent": "env", "forward": [{"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}})))
    t = {"service": "s", "box": "box-1", "ports": [2301], "agent": "auto"}
    assert bridge_watch.release(cfg, t, [2301]) is None
    outcome["kept"] = False
    assert bridge_watch.release(cfg, t, [2301]) is True and got == [90, 90]


def test_bridge_relay_clean_reports_the_session_the_box_left_for_moving_bytes(monkeypatch, capfd):
    # cells: kept-moving-collected, kept-other-not-collected, active-s-in-argv
    import subprocess
    from ttp import bridge_relay
    seen = []
    out = "kept 2301 777 moving bytes in the last 60s\nkept rec 888 a reused pid\nheld 2301 777\n"
    monkeypatch.setattr(bridge_relay.subprocess, "run", lambda argv, **k: seen.append(argv) or subprocess.CompletedProcess(argv, 0, out, ""))
    moving = []
    ssh = ["ssh", "-o", "BatchMode=yes", "--", "box-1", "true"]
    assert bridge_relay.clean(ssh, "x/box-1/auto/", [2301], active_s=75, moving=moving) is False   # still held
    assert moving == ["777"]
    assert seen[0][-1].endswith(" 75 2301")   # the window reaches the box script
    assert "is left alone: moving bytes in the last 60s" in capfd.readouterr().err
    assert bridge_relay.clean(ssh, "x/box-1/auto/", [2301]) is False   # without a list nothing breaks


def test_bridge_cleanup_leaves_a_session_alone_whose_forwards_moved_bytes_lately(tmp_path):
    # cells: moving-kept, quiet-ended, act-off-ended, other-port-traffic-ignored, retry-flow-ignored, no-byte-count-ignored, closing-socket-ignored
    import os
    import shutil
    import subprocess
    from ttp import bridge_relay
    real = shutil.which("ss")
    if not real:
        import pytest
        pytest.skip("no ss here")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    fixture = tmp_path / "ss.txt"
    (bin_ / "ss").write_text(f'#!/bin/sh\ncase "$*" in *-Htni*) cat {fixture};; *) exec {real} "$@";; esac\n')
    (bin_ / "ss").chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", HOME=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / "cache"))

    def run(port, rows, act):
        fixture.write_text(rows.replace("PORT", str(port)))
        return subprocess.run(["sh", "-c", bridge_relay.CLEANUP, "x", "ttp-bridge-tag=aaaaaaaaaaaa/watch/",
                               "bridge-aaaaaaaaaaaa+watch+", "~/links/none.sock", str(act), str(port)],
                              capture_output=True, text=True, env=env, timeout=60)
    flow = "ESTAB 0 0 127.0.0.1:PORT 127.0.0.1:50000\n\t cubic rto:200 bytes_acked:900000 lastsnd:{s} lastrcv:{r} lastack:{s}\n"
    for rows, act, kept in ((flow.format(s=500, r=900), 60, True),          # data went through a second ago
                            (flow.format(s=70000, r=90000), 60, False),     # silent for over a minute
                            (flow.format(s=500, r=900), 0, False),          # the guard is switched off
                            (flow.replace("bytes_acked:900000 ", "").format(s=5, r=5), 60, False),   # no byte count: a probe
                            (flow.replace("127.0.0.1:PORT", "127.0.0.1:9").format(s=5, r=5), 60, False),   # another port's traffic
                            # a client retrying a dead forward: fresh, but a banner's worth of bytes
                            (flow.replace("bytes_acked:900000", "bytes_acked:90 bytes_received:60").format(s=5, r=5), 60, False),
                            # a closing socket listed after a quiet forwarded flow is neither that flow's traffic nor a live flow
                            (flow.format(s=70000, r=90000)
                             + flow.replace("ESTAB", "CLOSE-WAIT").replace(":50000", ":50001").format(s=5, r=5), 60, False)):
        holder, port = _port_holder("sshd: u@notty")
        try:
            r = run(port, rows, act)
            assert r.returncode == 0, r.stderr
            if kept:
                assert r.stdout.splitlines()[0] == f"kept {port} {holder.pid} moving bytes in the last 60s", r.stdout
                assert holder.poll() is None
            else:
                assert holder.wait(timeout=15) == -15, r.stdout   # ended by SIGTERM
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait()


def test_bridge_config_health_is_validated_and_the_relay_gets_the_active_window(tmp_path):
    # cells: health-defaults, health-override, health-bad-keys, health-bad-values, health-bounds, argv-active-s
    import json
    import pytest
    from ttp import bridge
    box = {"boxes": {"box-1": {"login": {}, "agents": {"auto": {"agent": "env", "forward": [
        {"name": "build-a", "target": "build-a.example.com", "port": 2301}]}}}}}
    assert bridge.parse(json.loads(json.dumps(box)))["health"] == bridge.HEALTH
    cfg = bridge.parse({**json.loads(json.dumps(box)), "health": {"misses": 5, "active_s": 90}})
    assert cfg["health"] == {**bridge.HEALTH, "misses": 5, "active_s": 90}
    assert bridge.parse({**json.loads(json.dumps(box)), "health": {"misses": 2}})["health"]["misses"] == 2   # the least allowed
    for bad in ({"misses": 0}, {"misses": 1}, {"misses": "3"}, {"misses": True}, {"nap": 3}, [], {"probe_floor_s": 40}, {"probe_cap_s": 2}):
        with pytest.raises(bridge.BadConfig, match="health"):
            bridge.parse({**json.loads(json.dumps(box)), "health": bad})
    base = bridge.service_argv(bridge.parse(json.loads(json.dumps(box))), "box-1", "auto")
    assert "--active-s" not in base   # the default window needs no flag
    argv = bridge.service_argv(cfg, "box-1", "auto")
    assert argv[argv.index("--active-s") + 1] == "90"


def test_bridge_status_shows_the_restarts_of_the_last_hour(tmp_path, monkeypatch):
    # cells: restarts-zero, restarts-counted, old-ones-not-counted, last-reason-and-rtt
    import json
    import time
    from ttp import bridge, bridge_watch
    monkeypatch.setattr(bridge, "HOME_DIR", tmp_path)
    monkeypatch.setattr(bridge_watch, "service_files", lambda platform=None: [tmp_path / "none"])
    assert bridge_watch.heal_lines("darwin")[1] == "  restarts in the last hour: 0"
    now = time.time()
    rows = [{"at": round(now - 7200), "service": "old", "box": "b", "why": "w", "rtt_s": 0.1, "probe_limit_s": 6},
            {"at": round(now - 1800), "service": "svc-a", "box": "b", "why": "port 2301 did not answer in 3 checks in a row",
             "rtt_s": 0.4, "probe_limit_s": 6},
            {"at": round(now - 60), "service": "svc-b", "box": "b", "why": "box not reachable for 3 checks in a row",
             "rtt_s": 0.45, "probe_limit_s": 8}]
    (tmp_path / "bridge-restarts.log").write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    line = bridge_watch.heal_lines("darwin")[1]
    assert line == "  restarts in the last hour: 2 (last: svc-b, box not reachable for 3 checks in a row, round trip 0.45s)"


def test_bridge_watch_session_pid_is_the_ssh_child_else_the_service_when_it_is_an_ssh(monkeypatch):
    # cells: ssh-child, service-is-ssh, service-is-relay-without-ssh, no-service, ssh-wrapper-is-not-the-session, macos-full-path
    import subprocess
    from ttp import bridge, bridge_watch

    def run_with(main, child, comm, platform="linux"):
        def fake(argv, **kw):
            out = ""
            if argv[0] == "systemctl":
                out = f"{main}\n"
            elif argv[0] == "launchctl":
                out = f"\tstate = running\n\tpid = {main}\n"
            elif argv[0] == "pgrep":
                out = f"{child}\n" if child else ""
            elif argv[0] == "ps":
                out = f"{comm}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        monkeypatch.setattr(bridge, "_run", fake)
        return bridge_watch.session_pid({"service": "svc", "unit": "svc.service"}, platform)
    assert run_with(100, 200, "python3") == "200"
    assert run_with(100, "", "ssh") == "100"
    assert run_with(100, "", "python3") is None
    assert run_with(0, "", "ssh") is None
    assert run_with(100, "", "autossh") is None   # a wrapper between its ssh children carries no session
    assert run_with(100, "", "/usr/bin/ssh", "darwin") == "100"   # macOS ps prints the whole path
