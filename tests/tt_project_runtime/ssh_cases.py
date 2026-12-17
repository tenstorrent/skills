# ssh command tests (sshcmd.py and its callers) of tests/test_tt_project_runtime.py, which runs this
# file in its own namespace (see _include_cases there): helpers, fixtures and imports come from that
# file, and pytest collects these tests under its name. Add new ssh command tests here.
from __future__ import annotations

_EVIL_DIR = "/srv/p;touch /tmp/pwned"


def _host_and_cmd(argv: list) -> tuple[str, str]:
    """(the host, the remote command) of an ssh argv; asserts '--' comes right before the host."""
    i = argv.index("--")
    return argv[i + 1], argv[i + 2]


def test_a_remote_folder_with_shell_characters_is_quoted_in_every_remote_command(env, monkeypatch, capsys):
    import shlex
    from types import SimpleNamespace
    from ttp import cli, notifier, sshcmd, tunnel, weblink
    entry = {"host": "host-a", "dir": _EVIL_DIR}
    want = shlex.quote(f"{_EVIL_DIR}/tt-project/harness/bin/ttp")
    # cli: every command forwarded to the project there
    host, cmd = _host_and_cmd(cli._ssh_cmd(entry, ["status", "demo"]))
    assert host == "host-a" and cmd.startswith(want + " ") and shlex.split(cmd)[0] == f"{_EVIL_DIR}/tt-project/harness/bin/ttp"
    # notifier: the minute alert poll
    seen = []
    monkeypatch.setattr(notifier.subprocess, "run", lambda argv, **k: seen.append(argv)
                        or SimpleNamespace(returncode=0, stdout="[]", stderr=""))
    assert notifier._remote_alerts(entry, "demo", 0, "high") == ([], True, None)
    host, cmd = _host_and_cmd(seen[-1])
    assert host == "host-a" and cmd.startswith(want + " ") and len(shlex.split(cmd.split(" --health")[0])) == 8, cmd
    # weblink: the daemon restart when the kept tunnel's link does not answer
    seen.clear()
    monkeypatch.setattr(weblink, "verify", lambda url, name: ("down", "no answer"))
    monkeypatch.setattr(tunnel, "installed", lambda name: {"host": "host-a"})
    monkeypatch.setattr(tunnel, "keep", lambda *a, **k: (18800, "kept"))
    monkeypatch.setattr(tunnel, "restart", lambda name: "restarted")
    monkeypatch.setattr(weblink.subprocess, "run", lambda argv, **k: seen.append(argv)
                        or SimpleNamespace(returncode=0, stdout="ok", stderr=""))
    weblink.remote("demo", entry, 18700, "tok")
    assert [_host_and_cmd(a)[0] for a in seen] == ["host-a", "host-a"], seen   # the ssh check, then the restart
    host, cmd = _host_and_cmd(seen[-1])
    assert cmd == f"{want} restart demo", cmd
    # cli web: asking the daemon there for its link
    seen.clear()
    monkeypatch.setattr(cli, "resolve", lambda name: (None, entry))
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **k: seen.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "web app: http://127.0.0.1:18700/#token=abc123\n", ""))
    monkeypatch.setattr(tunnel, "installed", lambda name: None)
    cli.main(["web", "demo"])
    host, cmd = _host_and_cmd(seen[0])
    assert cmd == f"{want} web demo", cmd
    assert sshcmd.remote_cmd(entry, ["x"]) == f"{want} x"


def test_an_ssh_host_starting_with_a_dash_is_refused_everywhere(env, monkeypatch, capsys):
    from ttp import cli, notifier, sshcmd, tunnel, weblink
    entry = {"host": "-oProxyCommand=evil", "dir": "/srv/p"}
    for bad in ("-oFoo", "", "-"):
        with pytest.raises(sshcmd.BadHost):
            sshcmd.check_host(bad)
    assert sshcmd.check_host("host-a") == "host-a"
    with pytest.raises(sshcmd.BadHost):
        sshcmd.host({"host": "host-a", "ssh": "-oFoo"})   # the ssh alias wins, and is checked too
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail(f"ssh ran: {a}"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail(f"ssh ran: {a}"))
    with pytest.raises(SystemExit) as e:
        cli._ssh_cmd(entry, ["status"])
    assert e.value.code == 2 and "refusing ssh host" in capsys.readouterr().err
    with pytest.raises(sshcmd.BadHost):
        tunnel.ssh_argv("-oFoo", 18800, 18700)
    monkeypatch.setattr(tunnel, "keep", lambda *a, **k: pytest.fail("no tunnel to a refused host"))
    line, rc = weblink.remote("demo", entry, 18700, "tok")
    assert rc == weblink.UNVERIFIED and "refusing ssh host" in line, line
    assert notifier._remote_alerts(entry, "demo", 0, "high") == (None, False, None)
    monkeypatch.setattr(cli, "resolve", lambda name: (None, entry))
    with pytest.raises(SystemExit):
        cli.main(["web", "demo"])
    assert "refusing ssh host" in capsys.readouterr().err


def test_chat_log_markers_with_shell_characters_or_a_dash_host_are_not_matched(env, monkeypatch, tmp_path, capsys):
    from ttp import cli
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    logs = tmp_path / "userhome" / ".claude" / "projects" / "x"
    logs.mkdir(parents=True)
    (logs / "a.jsonl").write_text('{"text": "tt-project://demo@host-a:/srv/p;touch /tmp/x"}\n'
                                  '{"text": "tt-project://demo@-oFoo:/srv/q"}\n'
                                  '{"text": "tt-project://demo@host-b:~/w/demo-1.x/sub_dir"}\n'
                                  '{"text": "tt-project://demo@host-c:/srv/$(id)"}\n')
    hits = cli.search_transcripts("demo")
    # '/srv/p;touch' stops at ';' and '/srv/$(id)' at '$': only the safe prefix is a folder
    assert {(h["host"], h["dir"]) for h in hits} == {("host-a", "/srv/p"), ("host-c", "/srv/")}, hits
    # a '~' folder is not absolute, so it was never a marker
    assert all(";" not in h["dir"] and "$" not in h["dir"] for h in hits)


def test_resolve_says_which_host_and_folder_a_chat_log_hit_registers(env, monkeypatch, capsys):
    from ttp import cli
    seen = "/logs/session.jsonl"
    monkeypatch.setattr(cli, "local_project", lambda name: None)
    monkeypatch.setattr(cli, "remote_entry", lambda name: None)
    monkeypatch.setattr(cli, "search_transcripts", lambda name, cap_s=None: [{"host": "host-a", "dir": "/srv/p", "seen_in": seen, "mtime": 1}])
    registered = []
    monkeypatch.setattr(cli, "register", lambda name, entry: registered.append((name, entry)))
    p, entry = cli.resolve("demo")
    err = capsys.readouterr().err
    assert p is None and entry == {"host": "host-a", "dir": "/srv/p"} and registered == [("demo", entry)]
    assert "registered demo at host-a:/srv/p" in err and seen in err, err


def test_a_kept_tunnel_unit_keeps_percent_and_dollar_literal(env, tmp_path, monkeypatch):
    from ttp import tunnel
    argv = tunnel.ssh_argv("host-a", 18800, 18700, ssh="/opt/ssh%i/$HOME/ssh")
    unit = tunnel.systemd_unit("demo", argv)
    line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
    assert "/opt/ssh%%i/$$HOME/ssh" in line and "%i" not in line.replace("%%", ""), line
    assert "$HOME" not in line.replace("$$", ""), line
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    f = tunnel.service_file("demo", "linux")
    f.parent.mkdir(parents=True)
    f.write_text(unit)
    got = tunnel.installed("demo", "linux")
    assert got["host"] == "host-a" and got["local"] == 18800 and got["remote"] == 18700 and got["own"], got


def _chat_logs_at(tmp_path, monkeypatch, n: int) -> list:
    """`n` Claude Code chat logs in a fake home, file i modified at time i (so the last is newest)."""
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    logs = tmp_path / "userhome" / ".claude" / "projects" / "x"
    logs.mkdir(parents=True)
    files = []
    for i in range(n):
        f = logs / f"s{i}.jsonl"
        f.write_text('{"text": "hello"}\n')
        os.utime(f, (1000 + i, 1000 + i))
        files.append(f)
    return files


def test_a_mistyped_name_stops_the_chat_log_search_at_its_cap_newest_logs_first(env, monkeypatch, tmp_path, capsys):
    import subprocess as sp
    from ttp import cli
    files = _chat_logs_at(tmp_path, monkeypatch, 5)
    clock = [0.0]
    monkeypatch.setattr(cli, "_mono", lambda: clock[0])
    monkeypatch.setattr(cli, "_GREP_BATCH", 1)
    monkeypatch.setenv("TTP_CHATLOG_SEARCH_S", "10")
    real_run, searched = sp.run, []

    def slow_grep(cmd, *a, **kw):   # each log takes 4 s of the fake clock
        searched.append(cmd[-1])
        clock[0] += 4
        return real_run(cmd, *a, **kw)
    monkeypatch.setattr(cli.subprocess, "run", slow_grep)
    with pytest.raises(SystemExit):
        cli.need("demo-typo", ["status"])
    # 10 s of budget: three 4 s logs at most, the newest first
    assert searched == [str(f) for f in files[::-1][:3]], searched
    err = capsys.readouterr().err
    assert "chat-log search cut after 10s" in err and "ttp find demo-typo" in err, err


def test_a_second_miss_for_the_same_name_skips_the_search_until_the_cache_expires(env, monkeypatch, tmp_path):
    import stat
    from ttp import cli
    _chat_logs_at(tmp_path, monkeypatch, 2)
    now = [5000.0]
    monkeypatch.setattr(cli, "_now", lambda: now[0])
    calls = []
    real = cli.search_transcripts
    monkeypatch.setattr(cli, "search_transcripts", lambda name, cap_s=None: calls.append(cap_s) or real(name, cap_s=cap_s))
    assert cli.resolve("demo-typo") == (None, None) and calls == [10.0]
    cache = cli._miss_cache_path()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    now[0] += 599
    assert cli.resolve("demo-typo") == (None, None) and calls == [10.0], "a cached miss searches again"
    assert cli.resolve("other-typo") == (None, None) and calls == [10.0, 10.0], "the cache is per name"
    now[0] += 2
    assert cli.resolve("demo-typo") == (None, None) and calls == [10.0, 10.0, 10.0], "an expired miss is searched"


def test_ttp_find_searches_every_chat_log_even_after_a_cached_miss_and_a_hit_registers(env, monkeypatch, tmp_path, capsys):
    from ttp import cli
    from ttp.project import load_registry
    files = _chat_logs_at(tmp_path, monkeypatch, 3)
    calls = []
    real = cli.search_transcripts
    monkeypatch.setattr(cli, "search_transcripts", lambda name, cap_s=None: calls.append(cap_s) or real(name, cap_s=cap_s))
    assert cli.resolve("demo") == (None, None)
    files[0].write_text('{"text": "tt-project://demo@host-a:/srv/demo"}\n')   # the oldest log
    assert cli.resolve("demo") == (None, None) and calls == [10.0]
    with pytest.raises(SystemExit):   # a miss is never cached for ttp find
        cli.main(["find", "nosuch"])
    cli.main(["find", "demo"])
    assert calls == [10.0, None, None], calls
    out, err = capsys.readouterr()
    assert "tt-project://demo@host-a:/srv/demo" in out and "registered demo at host-a:/srv/demo" in err
    assert load_registry()["projects"]["demo"].items() >= {"host": "host-a", "dir": "/srv/demo"}.items()


def test_a_chat_log_hit_still_registers_through_the_capped_search(env, monkeypatch, tmp_path, capsys):
    from ttp import cli
    from ttp.project import load_registry
    files = _chat_logs_at(tmp_path, monkeypatch, 3)
    files[1].write_text('{"text": "tt-project://demo@host-a:/srv/demo"}\n')
    assert cli.resolve("demo") == (None, {"host": "host-a", "dir": "/srv/demo"})
    assert load_registry()["projects"]["demo"].items() >= {"host": "host-a", "dir": "/srv/demo"}.items()
    assert not cli._miss_cache_path().exists()


_FAKE_SSH_G = """#!/bin/sh
# Stands in for ssh in tests: only `ssh -G <alias>`, from the made-up config below; never connects.
[ "$1" = -G ] || { echo "fake ssh: only -G" >&2; exit 2; }
case "$2" in
  box-a) printf 'host box-a\\nhostname box-a.example.test\\nproxyjump none\\nproxycommand none\\n' ;;
  box-j) printf 'host box-j\\nhostname box-j\\nproxyjump gw-a\\n' ;;
  box-bad) echo "/fake/config line 3: Bad configuration option: hostnme" >&2; exit 255 ;;
  *) printf 'host %s\\nhostname %s\\nproxyjump none\\n' "$2" "$2" ;;
esac
"""


def _fake_ssh_resolve(tmp_path, monkeypatch):
    bin_ = tmp_path / "fake-ssh-bin"
    bin_.mkdir()
    (bin_ / "ssh").write_text(_FAKE_SSH_G)
    (bin_ / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("TTP_TEST_NO_SSH_CHECK", raising=False)


def test_machines_add_refuses_an_ssh_alias_that_resolves_nowhere_and_saves_a_defined_one(env, tmp_path, monkeypatch, capsys):
    """`ttp machines add|set` asks `ssh -G` (read-only, a fake ssh here) and refuses an alias with no
    Host entry that is no host name either, naming the fix; a Host entry, a jump host, a bare name
    that resolves, this machine's own name and --no-ssh-check are saved; ssh it cannot run says nothing."""
    import socket
    from ttp import cli
    from ttp import machines as mm
    _fake_ssh_resolve(tmp_path, monkeypatch)
    real = socket.getaddrinfo
    looked: list[str] = []

    def lookup(name, *a, **kw):   # no network: only box-dns exists
        looked.append(name)
        if name == "box-dns":
            return real("127.0.0.1", None)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    with pytest.raises(SystemExit):
        cli.main(["machines", "add", "box-b", "--tags", "device"])
    err = capsys.readouterr().err
    assert "ssh alias 'box-b' does not resolve" in err and "Host box-b" in err and "--no-ssh-check" in err, err
    assert "box-b" not in mm.load(), "a refused alias is not saved"
    with pytest.raises(SystemExit):
        cli.main(["machines", "set", "box-bad"])
    assert "Bad configuration option" in capsys.readouterr().err
    for alias in ("box-a", "box-j", "box-dns", "testhost"):
        cli.main(["machines", "add", alias, "--tags", "device"])
        assert alias in mm.load(), alias
    assert "box-a" not in looked and "box-j" not in looked, "a Host entry is enough: no lookup"
    cli.main(["machines", "add", "box-b", "--no-ssh-check"])
    assert "box-b" in mm.load()
    # A known machine: only a new host name asks again (its own name here is no ssh route needed).
    cli.main(["machines", "set", "box-b", "--note", "edited"])
    with pytest.raises(SystemExit):
        cli.main(["machines", "set", "box-b", "--hostname", "box-b-01"])
    capsys.readouterr()
    cli.main(["machines", "set", "box-b", "--hostname", "testhost"])
    assert mm.load()["box-b"]["hostname"] == "testhost"
    # ssh missing or slow, or a resolver that does not answer: cannot say, so saved.
    assert mm.route_problem("box-c") and mm.route_problem("box-c", timeout=0.0) == ""
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror(socket.EAI_AGAIN, "Temporary failure")))
    assert mm.route_problem("box-c") == ""
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    assert mm.route_problem("box-b") == ""


@pytest.mark.parametrize("err, gone", [
    ("ssh: Could not resolve hostname box-a: Name or service not known", "box-a"),
    ("ssh: Could not resolve hostname box-a.example.test: No address associated with hostname", "box-a.example.test"),
    ("ssh: Could not resolve hostname box-a: Temporary failure in name resolution", ""),
    ("ssh: Could not resolve hostname box-a: nodename nor servname provided, or not known", ""),
    ("ssh: connect to host box-a port 22: Connection refused", ""),
])
def test_an_ssh_name_that_does_not_exist_is_a_broken_route_never_an_unreachable_wait(err, gone):
    """sshfail.unresolved picks out the resolver's 'no such name' answer; netwait.confirm then reads the
    probe's 255 as broken (it wakes its task for a fix) without asking any host, never as unreachable."""
    from ttp import netwait, sshfail
    assert sshfail.unresolved(err) == gone
    asked: list[str] = []
    why = netwait.confirm("ssh box-a true", err, answered=lambda h: asked.append(h) or False)
    if gone:
        assert f"ssh cannot resolve {gone}" in why and "not an outage" in why and not asked, why
    else:
        assert why == "" and asked == ["box-a"], "still confirmed against the host"


def test_ttp_new_on_another_host_quotes_every_forwarded_word_so_empty_or_spaced_ones_survive(env, monkeypatch, tmp_path):
    import shlex
    import subprocess as sp
    from types import SimpleNamespace
    from ttp import cli, coordinator, machines, sshcmd, timefmt
    words = ["~/my project/root", "", "a b", "x;touch pwned", "$HOME", "~/", "plain"]
    remote = sshcmd.remote_words(words)
    assert shlex.split(remote) == [("$HOME/" + w[2:]) if w.startswith("~/") else w for w in words], remote
    # the remote shell sees the same words, with only the leading ~/ expanded to its home
    out = sp.run(["bash", "-c", f"printf '<%s>\\n' {remote}"], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                 capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [f"<{tmp_path}/my project/root>", "<>", "<a b>", "<x;touch pwned>", "<$HOME>",
                                f"<{tmp_path}/>", "<plain>"], out
    # new_remote forwards --dir, --name and --provider through it
    seen = []
    monkeypatch.setattr(cli, "ship_runtime", lambda host, *_: "~/stage dir/bin/ttp")
    monkeypatch.setattr(cli, "load_secrets", lambda: {})
    monkeypatch.setattr(machines, "push", lambda host: "machines: pushed")
    monkeypatch.setattr(timefmt, "in_ssh_login", lambda: True)
    monkeypatch.setattr(cli, "register", lambda name, entry: None)
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **k: seen.append(argv)
                        or SimpleNamespace(returncode=0, stdout="", stderr=""))
    a = SimpleNamespace(dir="~/my project/root", host="host-a", no_secrets=False, name="demo", provider="",
                        no_service=True, coordinator_effort=coordinator.DEFAULT_EFFORT)
    monkeypatch.setattr(cli, "detect_provider", lambda: "")
    cli.new_remote(a, "brief")
    assert shlex.split(seen[-1][-1]) == ["$HOME/stage dir/bin/ttp", "new", "demo", "--dir", "$HOME/my project/root",
                                         "--provider", "", "--no-service", "--describe-file", "-"], seen[-1]


# ssh connection reuse (template/bin/ssh, sshmux.py). A fake "real ssh" further down PATH records its
# argv; the wrapper is a copy of the template's.
_FAKE_SSH = """#!/bin/sh
# The wrapper's control check talks to the local socket only: it is not logged, and answers by FAKE_MASTER (a file
# that exists while a master is up; unset: always up) and names the master's pid (the file FAKE_MPID, else 4242) as
# ssh does. `-fN` is the wrapper's command-less master open.
case " $* " in *ControlMaster=auto*" -O check "*) [ -z "${FAKE_MASTER+x}" ] || [ -e "$FAKE_MASTER" ] || exit 1
  # FAKE_CHECK_HANG: a file counting checks; the check numbered FAKE_CHECK_HANG_AT hangs.
  [ -z "$FAKE_CHECK_HANG" ] || { echo >> "$FAKE_CHECK_HANG"
    [ "$(wc -l < "$FAKE_CHECK_HANG")" -ne "$FAKE_CHECK_HANG_AT" ] || exec sleep 30; }
  echo "Master running (pid=$(cat "$FAKE_MPID" 2>/dev/null || echo 4242))" >&2; exit 0 ;; esac
# `-G` prints its words and the resolved config (not logged): FAKE_HOSTS holds "alias=hostname=port" words; other names
# resolve to themselves.
if case " $* " in *" -G "*) true ;; *) false ;; esac; then
  for d; do :; done; h=$d; p=22
  for m in $FAKE_HOSTS; do case $m in "$d="*) m=${m#*=}; h=${m%%=*}; p=${m#*=} ;; esac; done
  printf 'args %s\\nhostname %s\\nport %s\\n' "$*" "$h" "$p"
  [ -z "$FAKE_CP" ] || printf 'controlpath %s\\n' "$FAKE_CP"; exit 0
fi
printf '%s\\n' "$*" >> "$FAKE_LOG"
case " $* " in *" -O stop "*) exit "${FAKE_STOP_RC:-0}" ;; esac
case " $* " in *" -fN "*)
  sleep "${FAKE_OPEN_DELAY:-0}"
  [ -z "$FAKE_OPEN_ERR" ] || echo "$FAKE_OPEN_ERR" >&2
  [ -z "$FAKE_RM_ERR" ] || rm -f "$TTP_SSH_CM_DIR"/*.err
  [ "${FAKE_RC:-0}" != 0 ] || [ -z "$FAKE_MASTER" ] || : > "$FAKE_MASTER"
  exit "${FAKE_RC:-0}" ;; esac
# The wrapper's slow-master probe (ControlMaster=no) replaces the master first (FAKE_SWAP: a new pid in FAKE_MPID),
# takes FAKE_PROBE_DELAY s, logs its end (also when TERM ends it), and fails with FAKE_PROBE_RC when set; the caller's
# own command takes FAKE_CMD_DELAY s. Its rc 143 on TERM stands for a slow channel open only: a real mux client
# installs its TERM handler once the session opens, and then exits 255.
case " $* " in *" ControlMaster=no "*) [ -z "$FAKE_SWAP" ] || echo 777 > "$FAKE_MPID"
  [ -z "$FAKE_PROBE_DELAY" ] || { trap 'kill $z; echo probe-end >> "$FAKE_LOG"; exit 143' TERM
    sleep "$FAKE_PROBE_DELAY" & z=$!; wait $z; echo probe-end >> "$FAKE_LOG"; }
  [ -z "$FAKE_PROBE_RC" ] || exit "$FAKE_PROBE_RC" ;;
  *ControlMaster=auto*) [ -z "$FAKE_CMD_DELAY" ] || sleep "$FAKE_CMD_DELAY" ;; esac
[ -n "$FAKE_PID" ] && { echo $$ > "$FAKE_PID"; exec sleep "${FAKE_SLEEP:-30}"; }
case " $* " in *"ControlMaster=auto"*) [ -n "$FAKE_MUX_FAIL" ] && { echo "mux_client_hello_exchange: write packet: Broken pipe" >&2; exit 255; } ;; esac
exit "${FAKE_RC:-0}"
"""


def _copy_ssh_bin(dst):
    """The template's ssh launcher and its library into folder `dst`."""
    import shutil
    src = RUNTIME.parent / "template" / "bin"
    shutil.copytree(src / "lib", dst / "lib", dirs_exist_ok=True)
    shutil.copy(src / "ssh", dst / "ssh")


def _run_wrapper(tmp_path, args, **extra):
    import shutil
    import subprocess
    wbin, rbin, home = tmp_path / "wbin", tmp_path / "rbin", tmp_path / "home"
    for d in (wbin, rbin, home):
        d.mkdir(exist_ok=True)
    _copy_ssh_bin(wbin)
    (rbin / "ssh").write_text(_FAKE_SSH)
    (rbin / "ssh").chmod(0o755)
    log = tmp_path / "log"
    log.unlink(missing_ok=True)
    e = {"PATH": f"{wbin}:{rbin}:/usr/bin:/bin", "HOME": str(home), "FAKE_LOG": str(log), "TMPDIR": str(tmp_path),
         **{k: str(v) for k, v in extra.items()}}
    r = subprocess.run([str(wbin / "ssh"), *args], env=e, capture_output=True, text=True, timeout=30)
    return r, (log.read_text().splitlines() if log.exists() else [])


def test_the_ssh_wrapper_adds_connection_reuse_in_a_private_folder(tmp_path):
    import shutil
    import stat
    import tempfile
    home = pathlib.Path(tempfile.mkdtemp(prefix="h", dir="/tmp"))   # short: a pytest tmp_path may be over 45
    try:
        r, log = _run_wrapper(tmp_path, ["-F", "cfg", "-J", "jump", "-o", "BatchMode=yes", "host-a", "true"],
                              HOME=home)
        cm = home / ".tt-project" / "cm"
        mode = stat.S_IMODE(cm.stat().st_mode)
    finally:
        shutil.rmtree(home)
    assert r.returncode == 0 and len(log) == 1
    for opt in ("ControlMaster=auto", f"ControlPath={cm}/%C", "ControlPersist=600",
                "ServerAliveInterval=15", "ServerAliveCountMax=3"):
        assert f"-o {opt}" in log[0]
    assert log[0].endswith("-F cfg -J jump -o BatchMode=yes host-a true")   # -F, ProxyJump, BatchMode kept
    assert mode == 0o700
    assert "/.ssh" not in log[0]
    assert not list(tmp_path.glob("ttp-ssh.*"))                              # its stderr copy is removed


@pytest.mark.parametrize("args,extra", [
    (["host-a", "true"], {"TTP_SSH_REUSE": "0"}),
    (["-S", "/x/sock", "host-a", "true"], {}),
    (["-o", "ControlMaster=no", "host-a", "true"], {}),
    (["-oControlPath=none", "host-a", "true"], {}),
    (["-o", "controlpath=/x/%C", "host-a", "true"], {}),
    (["-O", "check", "host-a"], {}),
    (["-L", "8080:localhost:80", "host-a"], {}),
    (["-N", "host-a"], {}),
    (["-G", "host-a"], {}),
    (["-p", "22", "-fN", "host-a"], {}),
    (["-v", "host-a", "true"], {}),
    (["-o", "BatchMode=yes", "-vvv", "host-a", "true"], {}),
])
def test_the_ssh_wrapper_leaves_calls_that_set_their_own_sharing_or_forward(tmp_path, args, extra):
    r, log = _run_wrapper(tmp_path, args, **extra)
    ran = log + [x[5:] for x in r.stdout.splitlines() if x.startswith("args ")]   # -G answers unlogged
    assert r.returncode == 0 and ran == [" ".join(args)]


def test_the_ssh_wrapper_never_reads_the_remote_commands_words(tmp_path):
    """A remote command's words (-Rf) and an option's value (-i -N) are not read as ssh options."""
    r, log = _run_wrapper(tmp_path, ["-i", "-N", "host-a", "rm", "-Rf", "/tmp/x"])
    assert r.returncode == 0 and "ControlMaster=auto" in log[0]
    assert log[0].endswith("-i -N host-a rm -Rf /tmp/x")


def test_options_after_the_host_open_no_master_but_the_commands_words_still_do(tmp_path, short_cm):
    """OpenSSH reads options after the destination too, so a master opened from the words before it would
    differ: a plain one (-p 2222) runs with the mux options and opens none, a forward runs unshared, and
    a remote command's own words (ls -p) are not ssh's."""
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, args=("box-a", "-p", "2222", "true"))
    assert out[0][0] == 0 and not _opens(log) and log == [log[-1]] and log[-1].endswith("box-a -p 2222 true")
    assert "ControlMaster=auto" in log[-1]
    (tmp_path / "log").unlink()
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, args=("box-a", "-L", "1:h:2", "true"))
    assert out[0][0] == 0 and log == ["box-a -L 1:h:2 true"]   # not shared at all
    (tmp_path / "log").unlink()
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, args=("box-a", "ls", "-p", "2222"))
    assert out[0][0] == 0 and len(_opens(log)) == 1 and log[-1].endswith("box-a ls -p 2222")


def test_the_ssh_wrapper_passes_the_remote_exit_code_without_a_retry(tmp_path):
    r, log = _run_wrapper(tmp_path, ["host-a", "exit 3"], FAKE_RC=3)
    assert r.returncode == 3 and len(log) == 1
    r, log = _run_wrapper(tmp_path, ["host-a", "false"], FAKE_RC=255)   # 255 without a sharing error
    assert r.returncode == 255 and len(log) == 1


def test_a_broken_shared_connection_is_left_to_ssh_itself(tmp_path):
    """OpenSSH with ControlMaster=auto removes a stale socket and connects directly; the wrapper adds no retry
    of its own and passes ssh's exit code and stderr through."""
    r, log = _run_wrapper(tmp_path, ["-o", "BatchMode=yes", "host-a", "exit 4"], FAKE_MUX_FAIL=1, FAKE_RC=4)
    assert r.returncode == 255 and len(log) == 1 and "ControlMaster=auto" in log[0]
    assert "mux_client_hello" in r.stderr


def _wrapper_env(tmp_path, **extra):
    import shutil
    wbin, rbin, home = tmp_path / "wbin", tmp_path / "rbin", tmp_path / "home"
    for d in (wbin, rbin, home):
        d.mkdir(exist_ok=True)
    _copy_ssh_bin(wbin)
    (rbin / "ssh").write_text(_FAKE_SSH)
    (rbin / "ssh").chmod(0o755)
    return wbin / "ssh", {"PATH": f"{wbin}:{rbin}:/usr/bin:/bin", "HOME": str(home), "FAKE_LOG": str(tmp_path / "log"),
                          "TMPDIR": str(tmp_path), **{k: str(v) for k, v in extra.items()}}


def _ssh_alive(pid):
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _ssh_pid_from(path, s=10.0):
    import time
    end = time.monotonic() + s
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.02)
    raise AssertionError(f"{path} never written")


def test_a_sigterm_to_the_ssh_wrapper_stops_the_real_ssh_at_once(tmp_path):
    """The wrapper execs the real ssh: the caller's pid is ssh's, so its SIGTERM reaches ssh, not a shell that
    waits for its child (measured before the fix: 36 s for a 37 s child)."""
    import signal
    import subprocess
    import time
    w, e = _wrapper_env(tmp_path, FAKE_PID=tmp_path / "pid", FAKE_SLEEP=30)
    proc = subprocess.Popen([str(w), "host-a", "sleep 30"], env=e)
    try:
        pid = _ssh_pid_from(tmp_path / "pid")
        assert pid == proc.pid                     # exec: no wrapper process between the caller and ssh
        t = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=2)
        assert time.monotonic() - t < 2 and not _ssh_alive(pid)
    finally:
        proc.kill()
        proc.wait()


def test_a_timeout_kill_of_the_ssh_wrapper_leaves_no_real_ssh_running(tmp_path):
    """subprocess.run's timeout SIGKILLs the pid it started (stepclock.kill_tree on macOS has no /proc to
    find descendants): that pid is the real ssh, so nothing is left under pid 1."""
    import subprocess
    w, e = _wrapper_env(tmp_path, FAKE_PID=tmp_path / "pid", FAKE_SLEEP=30)
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run([str(w), "host-a", "sleep 30"], env=e, timeout=1)
    pid = _ssh_pid_from(tmp_path / "pid")
    assert not _ssh_alive(pid), f"real ssh {pid} outlived the kill"


def test_the_ssh_wrapper_keeps_its_socket_path_under_the_unix_limit(tmp_path):
    import os
    r, log = _run_wrapper(tmp_path, ["host-a", "true"], TTP_SSH_CM_DIR=tmp_path / ("d" * 70))
    want = f"/tmp/ttp-cm-{os.getuid()}"
    assert r.returncode == 0 and f"ControlPath={want}/%C" in log[0]
    # %C is 40 hex characters and ssh appends a 17-character suffix while it binds: a folder of at most
    # 45 characters (the wrapper's limit) keeps the path and its NUL within macOS's 104-byte limit.
    assert 45 + 1 + 40 + 17 + 1 <= 104 and len(want) <= 45
    r, log = _run_wrapper(tmp_path, ["host-a", "true"], TTP_SSH_CM_DIR="/tmp/" + "d" * 40)   # 45: kept
    assert f"ControlPath=/tmp/{'d' * 40}/%C" in log[0]
    os.rmdir("/tmp/" + "d" * 40)


def _slow_mux_run(tmp_path, calls=1, stop=None, term_group=False, **extra):
    """Wrapper calls to a master that is up, with the slow-master probe; waits for the stop's record (stop
    "logged"), the stop call ("called") or the probe's end. With term_group, the caller's process group gets a TERM
    once the probe session starts. The log of the fake ssh and the stop records."""
    import os
    import signal
    import shutil
    import subprocess
    import tempfile
    import time
    cm = pathlib.Path(tempfile.mkdtemp(prefix="cm", dir="/tmp"))   # short, and none of another test's stamps
    th = tmp_path / "th"
    try:
        (tmp_path / "log").unlink(missing_ok=True)
        ssh, e = _wrapper_env(tmp_path, TTP_SSH_CM_DIR=cm, TTP_HOME=th, **extra)
        for _ in range(calls):
            r = subprocess.Popen([str(ssh), "-o", "BatchMode=yes", "host-a", "uptime"], env=e,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            assert r.wait(timeout=30) == 0
        stops, end = th / "ssh-mux-stops.log", time.time() + 15
        if term_group:
            while "ControlMaster=no" not in (tmp_path / "log").read_text() and time.time() < end:
                time.sleep(0.05)
            os.killpg(r.pid, signal.SIGTERM)
        mark = {"called": " -O stop ", None: "probe-end"}.get(stop)
        while extra["TTP_SSH_SLOW_MUX_S"] and time.time() < end \
                and not (mark in (tmp_path / "log").read_text() if mark else stops.exists() and stops.read_text()):
            time.sleep(0.1)
        time.sleep(1)   # a stop after the probe's end, the stop's record after the stop, or a second stop
        return (tmp_path / "log").read_text().splitlines(), cm, stops.read_text().splitlines() if stops.exists() else []
    finally:
        shutil.rmtree(cm)


def test_the_ssh_wrapper_stops_a_master_whose_session_setup_is_slow_once(tmp_path):
    log, cm, stops = _slow_mux_run(tmp_path, calls=2, stop="logged", TTP_SSH_SLOW_MUX_S=2, FAKE_PROBE_DELAY=3,
                                   FAKE_CP="/x/0123abcd")
    probes = [x for x in log if "ControlMaster=no" in x]
    assert len(probes) == 1 and probes[0].endswith("-o BatchMode=yes host-a true")   # never the caller's command
    assert "ControlMaster=auto" not in probes[0] and f"ControlPath={cm}/%C" in probes[0]
    halt = [x for x in log if " -O stop " in x]
    assert len(halt) == 1 and f"ControlPath={cm}/%C" in halt[0] and halt[0].endswith("-O stop -o BatchMode=yes host-a")
    assert len(stops) == 1 and stops[0].split()[1:3] == ["host-a", "0123abcd"] and int(stops[0].split()[3]) >= 2


def test_the_ssh_wrapper_records_no_stop_that_ssh_refused(tmp_path):
    log, _, stops = _slow_mux_run(tmp_path, stop="called", TTP_SSH_SLOW_MUX_S=2, FAKE_PROBE_DELAY=30, FAKE_STOP_RC=255)
    assert len([x for x in log if " -O stop " in x]) == 1 and not stops


@pytest.mark.parametrize("extra", [{"FAKE_PROBE_DELAY": 0}, {"FAKE_PROBE_DELAY": 0, "FAKE_CMD_DELAY": 4},
                                   {"FAKE_PROBE_DELAY": 1, "FAKE_PROBE_RC": 255}, {"FAKE_PROBE_DELAY": 3, "FAKE_SWAP": 1},
                                   {"FAKE_PROBE_DELAY": 0, "FAKE_PROBE_RC": 143}],
                         ids=["fast setup", "long remote command", "probe failed", "master replaced meanwhile",
                              "probe ended by another TERM"])
def test_the_ssh_wrapper_keeps_a_master_whose_session_setup_is_quick(tmp_path, extra):
    log, _, stops = _slow_mux_run(tmp_path, TTP_SSH_SLOW_MUX_S=2, FAKE_MPID=tmp_path / "mpid", **extra)
    assert "probe-end" in log and not [x for x in log if " -O stop " in x] and not stops


def test_the_ssh_wrapper_keeps_a_master_when_a_term_to_the_callers_group_hits_the_probe(tmp_path):
    log, _, stops = _slow_mux_run(tmp_path, term_group=True, TTP_SSH_SLOW_MUX_S=4, FAKE_PROBE_DELAY=2)
    assert "probe-end" in log and not [x for x in log if " -O stop " in x] and not stops


@pytest.mark.parametrize("at,delay", [(2, 0), (3, 30)], ids=["check before the session", "check after it"])
def test_the_ssh_wrapper_probe_ends_a_hanging_control_check_at_the_threshold(tmp_path, at, delay):
    """The wrapper's own check is the first; the probe's come second and, after a slow session, third."""
    import fcntl
    import shutil
    import subprocess
    import tempfile
    import time
    cm = pathlib.Path(tempfile.mkdtemp(prefix="cm", dir="/tmp"))
    try:
        ssh, e = _wrapper_env(tmp_path, TTP_SSH_CM_DIR=cm, TTP_HOME=tmp_path / "th", TTP_SSH_SLOW_MUX_S=2,
                              FAKE_PROBE_DELAY=delay, FAKE_CHECK_HANG=tmp_path / "checks", FAKE_CHECK_HANG_AT=at)
        r = subprocess.run([str(ssh), "-o", "BatchMode=yes", "host-a", "uptime"], env=e, capture_output=True,
                           timeout=30, start_new_session=True)
        assert r.returncode == 0
        checks, end = tmp_path / "checks", time.time() + 2 * 2 + 3   # each step of the probe ends by the threshold
        while len(checks.read_text().splitlines()) < at and time.time() < end:   # the hang began: the lock is held
            time.sleep(0.05)
        with open(next(cm.glob("*.probe.lock")), "a") as f:
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    assert time.time() < end, "the probe still holds its lock"
                    time.sleep(0.1)
        log = (tmp_path / "log").read_text()
        assert len(checks.read_text().splitlines()) == at and " -O stop " not in log
    finally:
        shutil.rmtree(cm)


def test_the_ssh_wrapper_probes_no_master_when_slow_mux_s_is_0(tmp_path):
    log, _, stops = _slow_mux_run(tmp_path, TTP_SSH_SLOW_MUX_S=0, FAKE_PROBE_DELAY=3)
    assert not [x for x in log if "ControlMaster=no" in x or " -O stop " in x] and not stops
    log, _, stops = _slow_mux_run(tmp_path, stop="logged", TTP_SSH_SLOW_MUX_S=2, FAKE_PROBE_DELAY=3)   # the same call, on
    assert len([x for x in log if " -O stop " in x]) == 1 and len(stops) == 1


def test_sshmux_routes_bare_ssh_to_the_wrapper_unless_reuse_is_off():
    from ttp import sshmux
    assert sshmux.enabled(None) and sshmux.enabled({"ssh": {"reuse": True}})
    assert not sshmux.enabled({"ssh": {"reuse": False}}) and not sshmux.enabled({"ssh": {"reuse": "off"}})
    assert sshmux.env({"ssh": {"reuse": False}}) == {"TTP_SSH_REUSE": "0", "TTP_SSH_SLOW_MUX_S": "20"}
    assert sshmux.env({"ssh": {"slow_mux_s": 0}})["TTP_SSH_SLOW_MUX_S"] == "0"
    for bad in ("x", True, float("inf"), float("nan"), -5):
        assert sshmux.env({"ssh": {"slow_mux_s": bad}})["TTP_SSH_SLOW_MUX_S"] == "0", bad
    w = sshmux.wrapper()
    assert w and w.endswith("/bin/ssh")
    assert sshmux.argv(["ssh", "-o", "BatchMode=yes", "h", "true"], {}) == [w, "-o", "BatchMode=yes", "h", "true"]
    assert sshmux.argv(["ssh", "h"], {"TTP_SSH_REUSE": "0"}) == ["ssh", "h"]
    assert sshmux.argv(["/usr/bin/ssh", "h"], {}) == ["/usr/bin/ssh", "h"]
    assert sshmux.argv("ssh h", {}) == "ssh h"


def test_stepclock_sends_the_daemons_ssh_through_the_wrapper(monkeypatch):
    from ttp import sshmux, stepclock
    seen = []
    monkeypatch.setitem(stepclock._orig, "init", lambda self, args, *a, **kw: seen.append(args))
    stepclock._init(None, ["ssh", "h", "true"], env={"TTP_SSH_REUSE": "1"})
    stepclock._init(None, ["ssh", "h", "true"], env={"TTP_SSH_REUSE": "0"})
    assert seen[0][0] == sshmux.wrapper() and seen[1][0] == "ssh"


def test_project_commands_carry_the_ssh_reuse_switch(env):
    from ttp.project import command_env
    p = _device_project(env, device=False)
    assert command_env(p).get("TTP_SSH_REUSE") == "1"
    p.set_config("ssh.reuse", False)
    assert command_env(p).get("TTP_SSH_REUSE") == "0"


def test_the_ssh_wrapper_removes_a_non_socket_left_in_its_socket_folder(tmp_path):
    """ssh runs unshared past a plain file or symlink at the socket path: the wrapper removes those from its own
    folder before ssh starts, and keeps sockets, subfolders and anything outside the folder."""
    import shutil
    import socket
    import tempfile
    cm = pathlib.Path(tempfile.mkdtemp(prefix="c", dir="/tmp"))   # short: the wrapper's folder limit is 45
    s = socket.socket(socket.AF_UNIX)
    try:
        bad, link, hidden, outside = cm / ("a" * 40), cm / ("b" * 40), cm / ".x", tmp_path / "keep"
        for f in (bad, hidden, outside):
            f.write_text("")
        link.symlink_to(outside)
        s.bind(str(cm / ("c" * 40)))
        (cm / "sub").mkdir()
        r, log = _run_wrapper(tmp_path, ["host-a", "true"], TTP_SSH_CM_DIR=cm)
        assert r.returncode == 0 and len(log) == 1
        assert sorted(x.name for x in cm.iterdir()) == ["c" * 40, "sub"]
        assert outside.exists()
    finally:
        s.close()
        shutil.rmtree(cm)


def test_ssh_reuse_off_reaches_the_daemons_own_ssh_calls(env, monkeypatch):
    """launchd and systemd start the daemon without TTP_SSH_REUSE: each config load sets it from ssh.reuse, so a
    daemon-side subprocess ssh with no env= runs the plain ssh while reuse is off and the wrapper while on."""
    from ttp import daemon, sshmux, stepclock
    seen = []
    monkeypatch.setitem(stepclock._orig, "init", lambda self, args, *a, **kw: seen.append(args))
    monkeypatch.setenv("TTP_SSH_REUSE", "1")   # recorded, so the value the daemon sets is undone after
    monkeypatch.delenv("TTP_SSH_REUSE")
    p = make(env)
    p.set_config("ssh.reuse", False)
    d = daemon.Daemon(p.base)
    stepclock._init(None, ["ssh", "h", "true"])
    assert seen[-1][0] == "ssh"
    p.set_config("ssh.reuse", True)
    d._load_config()
    stepclock._init(None, ["ssh", "h", "true"])
    assert seen[-1][0] == sshmux.wrapper()


# A password manager's ssh agent that is locked or waits for approval (sshagent.py). Every test stubs
# ssh and uses a made-up socket path: no real agent, key or ssh folder is read, and no key is made.
_AGENT_ERR = ('sign_and_send_pubkey: signing failed for ED25519 "unattended" from agent: agent refused operation\n'
              "box-a: Permission denied (publickey).")
_PM_SOCK = "/fake-home/Group Containers/ABC.com.1password/t/agent.sock"


def test_an_agent_refusal_is_the_ssh_agent_here_not_the_host(env, monkeypatch):
    from types import SimpleNamespace
    from ttp import hostmap, sshagent
    assert sshagent.password_manager(_PM_SOCK) and sshagent.password_manager("/fake-home/bitwarden-agent")
    assert not sshagent.password_manager("/tmp/ssh-XYZ/agent.123") and not sshagent.password_manager("")
    # ssh's 255 with the agent's words: "not yet" (1), or 14 when classified; never auth (11) or unreachable
    assert hostmap.classify(255, _AGENT_ERR) == 1
    assert hostmap.classify(255, _AGENT_ERR, classified=True) == hostmap.AGENT_RC
    assert hostmap.classify(255, "box-a: Permission denied (publickey).") == hostmap.AUTH_RC
    assert hostmap.classify(255, "communication with agent failed") == 1
    monkeypatch.setattr(hostmap.subprocess, "run", lambda argv, **k: SimpleNamespace(
        returncode=255, stdout="", stderr=_AGENT_ERR))
    assert hostmap.preflight("box-a", classified=True)[0] == hostmap.AGENT_RC

    # A BatchMode ssh that hangs: the agent waits for approval when a password manager serves it
    def hang(argv, **k):
        raise subprocess.TimeoutExpired(argv, 1)
    monkeypatch.setattr(hostmap.subprocess, "run", hang)
    monkeypatch.setenv("SSH_AUTH_SOCK", _PM_SOCK)
    rc, out = hostmap.preflight("box-a", timeout=1)
    assert rc == 1 and sshagent.WHY in out
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-XYZ/agent.123")
    assert hostmap.preflight("box-a", timeout=1)[0] == 255   # a plain agent: the host did not answer


def test_a_locked_agent_raises_one_alert_and_one_coordinator_offer_per_episode(env):
    from ttp import alerts, sshagent
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    assert sshagent.seen(d, "task #1's probe", _AGENT_ERR, now)
    assert not sshagent.seen(d, "task #2's probe", _AGENT_ERR, now + 60)   # the same episode
    eps = p.db.q("SELECT * FROM alerts WHERE key=?", (sshagent.KEY,))
    assert len(eps) == 1 and eps[0]["cleared"] is None and eps[0]["severity"] == "normal"
    assert sshagent.WHY in eps[0]["text"] and "unlock the password manager" in eps[0]["text"]
    assert alerts.holds(p.db, sshagent.KEY, now, now + 60)
    evs = p.db.q("SELECT * FROM events WHERE kind=?", (sshagent.EVENT,))
    assert len(evs) == 1
    # the fallback goes only through the coordinator's ask path, and never as an unattended key
    assert "ask_user (blocking access)" in evs[0]["text"] and "Never create a key unattended" in evs[0]["text"]
    assert "IdentitiesOnly" in evs[0]["text"] and "never forwarded" in evs[0]["text"]
    assert not sshagent.settle(d, now + 60 + sshagent.QUIET_S - 1)
    assert sshagent.settle(d, now + 60 + sshagent.QUIET_S + 1)
    assert p.db.one("SELECT cleared FROM alerts WHERE key=?", (sshagent.KEY,))["cleared"]
    assert sshagent.seen(d, "task #1's probe", _AGENT_ERR, now + 2 * sshagent.QUIET_S + 120)   # a new episode
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (sshagent.EVENT,))) == 2


def test_a_waiting_probe_refused_by_the_agent_sleeps_on_without_a_host_fault(env, monkeypatch):
    from ttp import daemon as dmod, sshagent
    p = make(env)
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    b = p.harness / "bin"
    b.mkdir(parents=True, exist_ok=True)
    (b / "ssh").write_text("#!/bin/sh\nprintf '%s\\n' 'sign_and_send_pubkey: signing failed for ED25519 \"k\" from "
                           "agent: agent refused operation' 'Permission denied (publickey).' >&2\nexit 255\n")
    (b / "ssh").chmod(0o755)
    d = dmod.Daemon(p.base)
    hosts = []
    monkeypatch.setattr(d, "_check_hosts", lambda h, now: hosts.extend(h))
    tid = _due_waiting_task(p, "ssh -o BatchMode=yes box-a test -e /tmp/marker")
    p.db.update_task(tid, not_before=time.time() + 3600)
    _settle_probe(d, tid)
    assert d._probe_rc[tid][0] == 1 and not _ready(p, tid)   # not yet: it sleeps on
    assert hosts == [] and not p.db.kv("network_outage")       # no host checked, no outage counted
    assert not p.db.q("SELECT id FROM alerts WHERE key LIKE 'machine%' OR key LIKE 'network%'")
    assert len(p.db.q("SELECT id FROM alerts WHERE key=? AND cleared IS NULL", (sshagent.KEY,))) == 1
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (sshagent.EVENT,))) == 1


def _agent_stub_ssh(p, body):
    b = p.harness / "bin"
    b.mkdir(parents=True, exist_ok=True)
    (b / "ssh").write_text("#!/bin/sh\n" + body)   # stub: never the real ssh, no key or agent read
    (b / "ssh").chmod(0o755)
    for tool in ("ssh-add", "ssh-keygen"):   # any call would be a bug: they leave a marker
        (b / tool).write_text(f"#!/bin/sh\ntouch '{p.base}/{tool}-ran'\nexit 1\n")
        (b / tool).chmod(0o755)


def _assert_agent_not_host(p, d, tid):
    from ttp import downwait, sshagent
    assert d._probe_rc[tid][0] == 1 and not _ready(p, tid)   # not yet: it sleeps on
    assert not downwait.episodes(p.db) and not p.db.kv("network_outage")
    assert not p.db.q("SELECT id FROM events WHERE kind IN ('host_down','probe_broken')")
    assert not p.db.q("SELECT id FROM alerts WHERE key LIKE 'machine%' OR key LIKE 'network%'")
    assert len(p.db.q("SELECT id FROM alerts WHERE key=? AND cleared IS NULL", (sshagent.KEY,))) == 1
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (sshagent.EVENT,))) == 1
    assert not list(p.base.glob("ssh-*-ran"))


def test_a_probe_that_drops_stderr_is_still_told_apart_by_the_daemons_own_host_check(env, monkeypatch):
    """The probe's 255 carries no agent words (2>/dev/null): the daemon's confirm ssh (netwait.answers)
    sees the agent's refusal, so the host is neither down nor up and the wait goes on."""
    from ttp import daemon as dmod
    p = make(env)
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    _agent_stub_ssh(p, "echo 'sign_and_send_pubkey: signing failed for ED25519 \"k\" from agent: "
                       "agent refused operation' >&2\nexit 255\n")
    d = dmod.Daemon(p.base)
    tid = _due_waiting_task(p, "ssh box-a test -e /m 2>/dev/null")
    p.db.update_task(tid, not_before=time.time() + 3600)
    _settle_probe(d, tid)
    _assert_agent_not_host(p, d, tid)


def test_a_host_check_that_hangs_on_a_password_manager_agent_is_not_yet(env, monkeypatch):
    """The probe exits 255 with no words; the confirm ssh hangs while SSH_AUTH_SOCK names a password
    manager's agent (a made-up path): the agent waiting for approval, not the host."""
    from ttp import daemon as dmod, netwait
    p = make(env)
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    monkeypatch.setattr(netwait, "CONFIRM_TIMEOUT_S", -18)   # the confirm ssh is cut after 2 s
    monkeypatch.setenv("SSH_AUTH_SOCK", "/fake-home/1password/agent.sock")
    _agent_stub_ssh(p, 'case "$*" in *" true") exec sleep 30;; -G*) exit 0;; esac\nexit 255\n')
    d = dmod.Daemon(p.base)
    tid = _due_waiting_task(p, "ssh box-a test -e /m 2>/dev/null")
    p.db.update_task(tid, not_before=time.time() + 3600)
    _settle_probe(d, tid)
    _assert_agent_not_host(p, d, tid)


def test_a_heal_check_refused_by_the_agent_is_unknown_never_a_fault(env):
    from ttp import heal, sshagent
    p, d, up = _heal_setup(env)
    spec, now = _heal_spec(p), time.time()
    chk = "echo 'sign_and_send_pubkey: signing failed: agent refused operation' >&2; exit 255"
    status, _ = heal.run(d, "svc", dict(spec, check=chk), now)
    assert status.startswith("ok (unknown: the ssh agent here") and heal.state(p.db, "svc").get("status") != "unhealthy"
    assert not up.exists() and not heal.state(p.db, "svc").get("task")   # no fix ran or was queued
    assert len(p.db.q("SELECT id FROM alerts WHERE key=?", (sshagent.KEY,))) == 1


def test_a_remote_check_refused_by_the_agent_is_an_environment_fault_naming_the_agent(monkeypatch):
    from types import SimpleNamespace
    from ttp import remotecheck, sshagent
    monkeypatch.setattr(remotecheck.subprocess, "run", lambda argv, **k: SimpleNamespace(
        returncode=255, stdout="", stderr=_AGENT_ERR))
    why = remotecheck.reachable("box-a")
    assert sshagent.WHY in why and "cannot reach" not in why
    said = []
    monkeypatch.setattr(remotecheck, "_say", said.append)
    assert remotecheck._fault("box-a", why) == remotecheck.FAULT_RC   # waits and retries; the change never fails
    assert "Not the host and not the change" in said[-1]


def test_no_runtime_code_runs_ssh_keygen_or_ssh_add():
    # Only the guards name them (to block or watch them); nothing in the runtime makes or loads a key,
    # except the documented allowlist: bridge_cert.py (`ttp bridge cert`) reads fingerprints, signs a box's
    # public key with the CA held in the user's ssh agent (never a private key file) and has the box make
    # its own key; its module docstring says so.
    import re as _re
    import ttp
    root = Path(ttp.__file__).parent
    guards = {"credguard.py", "pathguard.py", "credwatch.py", "sidefx.py", "bridge_cert.py"}
    # `ssh-add -l` only lists an agent's keys (bridgewatch.answers): it neither makes nor loads one.
    call = _re.compile(r"""["']ssh-keygen["']\s*[,\]]|["']ssh-add["']\s*(?:\]|,(?!\s*["']-[lL]["']))"""
                       r"""|\bssh-keygen\s+-[tf]""")
    hits = [f.name for f in root.rglob("*.py") if f.name not in guards and call.search(f.read_text())]
    assert hits == [], hits


@pytest.fixture
def short_cm(tmp_path):
    """A socket folder short enough for the wrapper to keep (its limit is 45), removed afterwards."""
    import shutil
    import tempfile
    cm = pathlib.Path(tempfile.mkdtemp(prefix="c", dir="/tmp"))
    yield cm
    shutil.rmtree(cm, ignore_errors=True)


def _spawn_wrappers(tmp_path, cm, n, args=("box-a", "true"), **extra):
    """n parallel wrapper calls sharing one home, socket folder, log and stub; returns their exit codes and stderr."""
    import subprocess
    w, e = _wrapper_env(tmp_path, FAKE_MASTER=tmp_path / "master", TTP_SSH_CM_DIR=cm, **extra)
    procs = [subprocess.Popen([str(w), *args], env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(n)]
    out = [(p.wait(timeout=30), p.stderr.read()) for p in procs]
    log = tmp_path / "log"
    return out, (log.read_text().splitlines() if log.exists() else [])


def _opens(log):
    return [x for x in log if " -fN " in f" {x} "]


def test_parallel_ssh_wrapper_calls_open_one_master_and_the_rest_reuse_it(tmp_path, short_cm):
    out, log = _spawn_wrappers(tmp_path, short_cm, 20, FAKE_OPEN_DELAY=0.5)
    assert [rc for rc, _ in out] == [0] * 20
    assert len(_opens(log)) == 1 and " -fN " in f" {log[0]} "     # the open is first: nothing ran beside it
    assert len(log) == 21                                          # 20 commands and the one open


_REFUSED = "kex_exchange_identification: read: Connection reset by peer"


def _backoff_rec(tmp_path):
    f = tmp_path / "home" / ".tt-project" / "ssh-backoff" / "box-a"
    return f.read_text().split() if f.exists() else None


def test_a_refused_connection_start_backs_off_for_every_caller_and_doubles_per_step(tmp_path, short_cm):
    import time
    refused = dict(FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED, FAKE_OPEN_DELAY=0.3)
    out, log = _spawn_wrappers(tmp_path, short_cm, 20, **refused)
    assert [rc for rc, _ in out] == [255] * 20 and len(log) == 1 and len(_opens(log)) == 1
    until, step = _backoff_rec(tmp_path)
    assert step == "60" and 0 < int(until) - time.time() <= 60
    assert all("box-a" in err for _, err in out)                    # each caller's stderr names the alias
    out, log2 = _spawn_wrappers(tmp_path, short_cm, 5, **refused)   # during the backoff: no start reaches ssh
    assert [rc for rc, _ in out] == [255] * 5 and log2 == log
    rec = tmp_path / "home" / ".tt-project" / "ssh-backoff" / "box-a"
    for prev, step in ((60, "120"), (120, "240"), (240, "480"), (480, "900"), (900, "900")):   # one start per step
        rec.write_text(f"1 {prev}\n")
        out, log2 = _spawn_wrappers(tmp_path, short_cm, 20, **refused)
        assert [rc for rc, _ in out] == [255] * 20 and len(_opens(log2)) == len(_opens(log)) + 1
        assert _backoff_rec(tmp_path)[1] == step
        log = log2
    rec.write_text("1 900\n")                                       # a success clears the record
    out, log2 = _spawn_wrappers(tmp_path, short_cm, 20, FAKE_OPEN_DELAY=0.3)
    assert [rc for rc, _ in out] == [0] * 20 and _backoff_rec(tmp_path) is None and (tmp_path / "master").exists()


def test_a_refused_start_on_a_loopback_forward_reads_route_down_and_starts_no_backoff(tmp_path, short_cm):
    for err in (_REFUSED, "ssh: connect to host 127.0.0.1 port 2222: Connection refused",
                "Connection timed out during banner exchange\n"
                "ssh: connect to host 127.0.0.1 port 2222: Connection refused"):
        out, log = _spawn_wrappers(tmp_path, short_cm, 3, args=("127.0.0.1", "true"), FAKE_RC=255,
                                   FAKE_OPEN_ERR=err, FAKE_OPEN_DELAY=0.3)
        assert [rc for rc, _ in out] == [255] * 3 and len(_opens(log)) == 1
        assert all("route (bridge or tunnel) down" in e and "backing off" not in e for _, e in out)
        assert not (tmp_path / "home" / ".tt-project" / "ssh-backoff").exists()
        (tmp_path / "log").unlink()
        for f in short_cm.glob("*.fail"):
            f.unlink()
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED)   # a real host still backs off
    assert "backing off" in out[0][1] and _backoff_rec(tmp_path)[1] == "60"


_FENCED = "kex_exchange_identification: Connection closed by remote host\nConnection closed by UNKNOWN port 65535"
_NO_BANNER = ("no ssh banner through the forward: the far host's ssh or the forward's far side does not answer; "
              "cannot tell which from here")


def test_a_loopback_start_accepted_without_an_ssh_banner_is_not_route_down(tmp_path, short_cm):
    for err in ("Connection timed out during banner exchange",
                "Connection timed out during banner exchange\nConnection to UNKNOWN port 65535 timed out"):
        out, _ = _spawn_wrappers(tmp_path, short_cm, 1, args=("127.0.0.1", "true"), FAKE_RC=255,
                                 FAKE_OPEN_ERR=err)
        assert out[0][0] == 255
        assert _NO_BANNER in out[0][1] and "route (bridge or tunnel) down" not in out[0][1], out
        assert "backing off" not in out[0][1]
        assert not (tmp_path / "home" / ".tt-project" / "ssh-backoff").exists()
        fail = next(short_cm.glob("*.fail")).read_text()
        assert _NO_BANNER in fail and "route (bridge or tunnel) down" not in fail
        (tmp_path / "log").unlink()
        for f in short_cm.glob("*.fail"):
            f.unlink()


def test_a_start_a_proxy_command_or_config_fence_refused_is_named_so_not_route_down(tmp_path, short_cm):
    # A ProxyCommand that exits (an ssh config fence holding the box) leaves only ssh's own closure lines.
    out, log = _spawn_wrappers(tmp_path, short_cm, 3, args=("127.0.0.1", "true"), FAKE_RC=255,
                               FAKE_OPEN_ERR=_FENCED, FAKE_OPEN_DELAY=0.3)
    assert [rc for rc, _ in out] == [255] * 3 and len(_opens(log)) == 1
    assert all("refused by a proxy command or ssh config fence (not the forward)" in e
               and "route (bridge or tunnel) down" not in e and "backing off" not in e for _, e in out), out
    fail = next(short_cm.glob("*.fail")).read_text()
    assert "ssh config fence" in fail and "route (bridge or tunnel) down" not in fail
    assert not (tmp_path / "home" / ".tt-project" / "ssh-backoff").exists()
    # A ProxyJump hop whose own loopback forward refused, reset or closed, or could not open the next hop: route down.
    for hop in ("ssh: connect to host 127.0.0.1 port 2222: Connection refused",
                "channel 0: open failed: connect failed: Connection refused\nstdio forwarding failed",
                "kex_exchange_identification: read: Connection reset by peer\nConnection reset by 127.0.0.1 port 2222",
                "kex_exchange_identification: Connection closed by remote host\nConnection closed by 127.0.0.1 port 2222"):
        (tmp_path / "log").unlink()
        for f in short_cm.glob("*.fail"):
            f.unlink()
        out, _ = _spawn_wrappers(tmp_path, short_cm, 1, args=("127.0.0.1", "true"), FAKE_RC=255,
                                 FAKE_OPEN_ERR=hop if "timed out" in hop else f"{hop}\n{_FENCED}")
        assert "route (bridge or tunnel) down" in out[0][1] and "fence" not in out[0][1], (hop, out)


def test_aliases_resolving_to_loopback_forwards_are_keyed_apart_and_never_back_off(tmp_path, short_cm):
    # Two made-up aliases whose HostName is 127.0.0.1 on different ports are forwards to two different boxes:
    # a refusal on one reads as that route down, starts no host-limit backoff, and never holds the other.
    hosts = {"FAKE_HOSTS": "fwd-one=127.0.0.1=2201 fwd-two=127.0.0.1=2202"}
    home = tmp_path / "home" / ".tt-project" / "ssh-backoff"
    home.mkdir(parents=True)
    (home / "fwd-two").write_text(f"{int(__import__('time').time()) + 600} 60\n")   # a host-limit record kept by alias
    out, log = _spawn_wrappers(tmp_path, short_cm, 3, args=("fwd-one", "true"), FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED,
                               FAKE_OPEN_DELAY=0.3, **hosts)
    assert [rc for rc, _ in out] == [255] * 3 and len(_opens(log)) == 1
    assert all("route (bridge or tunnel) down" in e and "backing off" not in e for _, e in out)
    assert sorted(f.name for f in home.iterdir()) == ["fwd-two"], "no backoff record for the forward"
    assert (short_cm / "fwd-one.port2201.fail").exists() and (short_cm / "fwd-one.port2201.lock").exists()
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, args=("fwd-two", "true"), **hosts)
    assert out[0][0] == 0 and len(_opens(log)) == 2, "the other forward starts: neither its alias record nor fwd-one's failure holds it"
    assert (short_cm / "fwd-two.port2202.lock").exists() and not (short_cm / "fwd-two.port2202.fail").exists()
    (tmp_path / "master").unlink()   # fwd-two's master is up: the next host has none
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED, **hosts)
    assert "backing off" in out[0][1] and _backoff_rec(tmp_path)[1] == "60", "a plain remote alias still backs off"


def test_a_start_that_fails_without_a_refusal_line_starts_no_backoff(tmp_path, short_cm):
    out, log = _spawn_wrappers(tmp_path, short_cm, 3, FAKE_OPEN_DELAY=0.3,
                               FAKE_RC=255, FAKE_OPEN_ERR="Permission denied (publickey).")
    assert [rc for rc, _ in out] == [255] * 3 and _backoff_rec(tmp_path) is None
    assert len(_opens(log)) == 1 and all("Permission denied" in err for _, err in out)   # ssh's own answer each


def test_a_start_whose_error_file_is_gone_says_so_in_one_line(tmp_path, short_cm):
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_RM_ERR=1)
    rc, err = out[0]
    assert rc == 255 and err.strip() == "ssh box-a: no control-master error file", err
    fail = next(short_cm.glob("*.fail"))
    assert fail.read_text().splitlines()[1:] == ["ssh box-a: no control-master error file"]


def test_callers_queued_behind_a_failed_start_fail_with_it_instead_of_retrying(tmp_path, short_cm):
    """A start that fails without a refusal line (host down) runs once: callers queued behind it fail
    at once with its rc and stderr, so N callers do not wait N x the connect timeout."""
    import time
    down = "ssh: connect to host box-a port 22: Connection timed out"
    t0 = time.monotonic()
    out, log = _spawn_wrappers(tmp_path, short_cm, 5, FAKE_RC=255, FAKE_OPEN_ERR=down, FAKE_OPEN_DELAY=0.8)
    took = time.monotonic() - t0
    assert [rc for rc, _ in out] == [255] * 5
    assert len(_opens(log)) == 1                               # the stub's -fN ran once, not per caller
    assert all(down in err for _, err in out)                 # each carries the failed start's stderr
    assert 0.8 <= took < 2.4, took                            # about one open delay, not five (4.0 s)


def test_a_failed_start_from_before_a_call_began_waiting_does_not_fail_it(tmp_path, short_cm):
    down = "ssh: connect to host box-a port 22: Connection timed out"
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=down)
    assert out[0][0] == 255
    (tmp_path / "log").unlink()
    out, log = _spawn_wrappers(tmp_path, short_cm, 1)         # the host is back: this call opens again
    assert out[0][0] == 0 and len(_opens(log)) == 1 and not list(short_cm.glob("*.fail"))


def test_a_queued_caller_with_other_options_runs_its_own_start(tmp_path, short_cm):
    """The fail-fast is for callers with the same words: a plain call queued behind a failing -p 2222 start
    tries its own start (and gets ssh's own answer) rather than the other port's error."""
    import subprocess, time
    w, e = _wrapper_env(tmp_path, FAKE_MASTER=tmp_path / "master", TTP_SSH_CM_DIR=short_cm, FAKE_RC=255,
                        FAKE_OPEN_ERR="ssh: connect to host box-a port 2222: Connection timed out", FAKE_OPEN_DELAY=0.6)
    first = subprocess.Popen([str(w), "-p", "2222", "box-a", "true"], env=e, stderr=subprocess.PIPE, text=True)
    time.sleep(0.2)
    second = subprocess.Popen([str(w), "box-a", "true"], env=e, stderr=subprocess.PIPE, text=True)
    assert first.wait(timeout=30) == 255 and second.wait(timeout=30) == 255
    assert len(_opens((tmp_path / "log").read_text().splitlines())) == 2   # the plain caller started its own


def test_a_call_with_options_after_the_host_honours_the_backoff(tmp_path, short_cm):
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED)
    assert out[0][0] == 255 and _backoff_rec(tmp_path) is not None
    out, log2 = _spawn_wrappers(tmp_path, short_cm, 1, args=("box-a", "-p", "2222", "true"))
    assert out[0][0] == 255 and log2 == log                        # no call reached ssh during the backoff


def test_a_name_resolution_failure_never_starts_a_host_limit_backoff(tmp_path, short_cm):
    """A start whose name did not resolve, alone or beside a hop's refusal lines (a ProxyJump's inner ssh
    prints its resolve error, then ssh its own kex closure), reads as a name lookup failure: no host-limit
    backoff starts, the fail record names the cause, and reach's own classifier marks the probe untried."""
    from ttp import reach
    for err in ("ssh: could not resolve hostname box-a: Name or service not known",
                "ssh: connect to host box-a port 22: Temporary failure in name resolution",
                "kex_exchange_identification: Connection closed by remote host\n"
                "ssh: Could not resolve hostname jump-box: Temporary failure in name resolution"):
        out, _ = _spawn_wrappers(tmp_path, short_cm, 3, FAKE_RC=255, FAKE_OPEN_ERR=err, FAKE_OPEN_DELAY=0.3)
        assert [rc for rc, _ in out] == [255] * 3, err
        assert all("name lookup failed" in e and "backing off" not in e for _, e in out), (err, out)
        assert _backoff_rec(tmp_path) is None, err
        fail = next(short_cm.glob("*.fail")).read_text()
        assert err in fail and "name lookup failed" in fail
        d = reach._detail_of({"rc": 255, "s": 0.1, "err": out[0][1]})
        assert d["lookup"] is True, "the reach record classifies the probe as not testing the machine"
        (tmp_path / "log").unlink()
        for f in short_cm.glob("*.fail"):
            f.unlink()
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED)
    assert "backing off" in out[0][1] and _backoff_rec(tmp_path)[1] == "60", "a real refused start still backs off"
    from ttp import spillhealth
    assert spillhealth.SHIM_BACKOFF in out[0][1], "the spill health check recognises the shim's back-off line"


def test_a_loopback_forward_that_accepted_the_start_and_cut_it_is_named_apart_from_a_refusal(tmp_path, short_cm):
    """A reset or closure that names the loopback forward came after the forward accepted the start: the
    forward is up and its far hop ended it, which is not the forward refusing the connection. Both stay
    route down and start no host-limit backoff."""
    accepted = "kex_exchange_identification: read: Connection reset by peer\nConnection reset by 127.0.0.1 port 2247"
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, args=("127.0.0.1", "true"), FAKE_RC=255, FAKE_OPEN_ERR=accepted)
    assert out[0][0] == 255 and "route (bridge or tunnel) down" in out[0][1]
    assert "accepted the start and its far side cut it" in out[0][1] and "backing off" not in out[0][1]
    assert not (tmp_path / "home" / ".tt-project" / "ssh-backoff").exists()
    (tmp_path / "log").unlink()
    for f in short_cm.glob("*.fail"):
        f.unlink()
    out, _ = _spawn_wrappers(tmp_path, short_cm, 1, args=("127.0.0.1", "true"), FAKE_RC=255,
                             FAKE_OPEN_ERR="ssh: connect to host 127.0.0.1 port 2247: Connection refused")
    assert out[0][0] == 255 and "the loopback forward refused the connection" in out[0][1]
    assert "accepted the start" not in out[0][1] and "backing off" not in out[0][1]


def test_a_backoff_record_is_per_destination_and_survives_the_socket_folder_cleanup(tmp_path, short_cm):
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED)
    out, log = _spawn_wrappers(tmp_path, short_cm, 1, args=("box-b", "true"), FAKE_RC=255, FAKE_OPEN_ERR=_REFUSED)
    assert len(_opens(log)) == 2 and out[0][0] == 255              # box-b was started although box-a is backing off
    assert (short_cm / "box-a.lock").exists() and _backoff_rec(tmp_path) is not None


def _no_flock_env(tmp_path, short_cm, fast_poll=False, **extra):
    """The wrapper and its environment on a host without flock; fast_poll shrinks the lock's 0.1 s poll to 2 ms."""
    import shutil
    import subprocess
    nof = tmp_path / "noflock"
    nof.mkdir()
    for d in ("/usr/bin", "/bin"):
        for f in pathlib.Path(d).iterdir():
            if f.name != "flock" and not (nof / f.name).is_symlink():
                (nof / f.name).symlink_to(f)
    w, e = _wrapper_env(tmp_path, FAKE_MASTER=tmp_path / "master", TTP_SSH_CM_DIR=short_cm, **extra)
    e["PATH"] = f"{w.parent}:{tmp_path / 'rbin'}:{nof}"
    if fast_poll:
        fast = tmp_path / "fast"
        fast.mkdir()
        (fast / "sleep").write_text(f'#!/bin/sh\n[ "$1" = 0.1 ] && set -- 0.002\nexec {shutil.which("sleep")} "$@"\n')
        (fast / "sleep").chmod(0o755)
        e["PATH"] = f"{fast}:{e['PATH']}"
    assert subprocess.run(["sh", "-c", "command -v flock"], env=e).returncode != 0
    return w, e


def test_parallel_ssh_wrapper_calls_open_one_master_on_a_host_without_flock(tmp_path, short_cm):
    import subprocess
    w, e = _no_flock_env(tmp_path, short_cm, FAKE_OPEN_DELAY=0.5)
    procs = [subprocess.Popen([str(w), "box-a", "true"], env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
             for _ in range(8)]
    assert [p.wait(timeout=30) for p in procs] == [0] * 8
    assert len(_opens((tmp_path / "log").read_text().splitlines())) == 1 and not (short_cm / "box-a.lockd").exists()


def test_a_mkdir_lock_whose_holder_is_dead_is_taken_over_at_once(tmp_path, short_cm):
    import subprocess
    w, e = _no_flock_env(tmp_path, short_cm)
    (short_cm / "box-a.lockd").mkdir()
    (short_cm / "box-a.lockd" / "pid").write_text(f"{_dead_pid()}\n")
    r = subprocess.run([str(w), "box-a", "true"], env=e, timeout=10)
    assert r.returncode == 0 and len(_opens((tmp_path / "log").read_text().splitlines())) == 1
    assert not (short_cm / "box-a.lockd").exists()


def test_a_mkdir_lock_is_kept_while_its_holder_runs_however_long_it_takes(tmp_path, short_cm):
    """The first call holds the lock through a 6 s start; with a 2 ms poll the second waits through well over
    300 polls (the old 30 s takeover) and must still not open a second master beside it."""
    import subprocess
    import time
    w, e = _no_flock_env(tmp_path, short_cm, fast_poll=True, FAKE_OPEN_DELAY=6)
    first = second = subprocess.Popen([str(w), "box-a", "true"], env=e)
    try:
        end = time.monotonic() + 10
        while not (short_cm / "box-a.lockd").exists() and time.monotonic() < end:
            time.sleep(0.02)
        second = subprocess.Popen([str(w), "box-a", "true"], env=e)
        assert first.wait(timeout=30) == 0 and second.wait(timeout=30) == 0
    finally:
        for p in (first, second):
            if p.poll() is None:
                p.kill()
    assert len(_opens((tmp_path / "log").read_text().splitlines())) == 1


def test_a_killed_ssh_wrapper_leaves_no_temp_file_lock_or_start_behind(tmp_path, short_cm):
    import signal
    import subprocess
    import time
    w, e = _wrapper_env(tmp_path, FAKE_MASTER=tmp_path / "master", TTP_SSH_CM_DIR=short_cm, FAKE_OPEN_DELAY=5)
    proc = subprocess.Popen([str(w), "box-a", "true"], env=e)
    try:
        end = time.monotonic() + 10
        while not list(short_cm.glob("box-a.*.err")) and time.monotonic() < end:
            time.sleep(0.02)
        assert list(short_cm.glob("box-a.*.err"))                  # killed in the middle of its start
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=2) != 0
    finally:
        proc.kill()
        proc.wait()
    assert not [f.name for f in short_cm.iterdir() if f.name.endswith(".err") or ".fail." in f.name]


def test_the_socket_folder_cleanup_drops_temp_files_of_a_dead_pid_and_keeps_a_live_ones(tmp_path, short_cm):
    import os
    import subprocess
    w, e = _wrapper_env(tmp_path, TTP_SSH_CM_DIR=short_cm)
    dead, live = _dead_pid(), os.getpid()
    names = [f"box-a.{dead}.err", f"box-a.fail.{dead}", f"box-a.{live}.err", f"box-a.fail.{live}", "box-a.fail"]
    for n in names:
        (short_cm / n).write_text("x\n")
    assert subprocess.run([str(w), "box-a", "true"], env=e, timeout=10).returncode == 0
    assert sorted(f.name for f in short_cm.iterdir()) == sorted(names[2:])


def _launcher_dir(tmp_path):
    """A harness-like bin folder (the template's launcher and library) and a fake real ssh after it on PATH."""
    import shutil
    wbin, rbin = tmp_path / "wbin", tmp_path / "rbin"
    for d in (wbin, rbin, tmp_path / "home"):
        d.mkdir(exist_ok=True)
    _copy_ssh_bin(wbin)
    (rbin / "ssh").write_text(_FAKE_SSH)
    (rbin / "ssh").chmod(0o755)
    return wbin, {"PATH": f"{wbin}:{rbin}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
                  "FAKE_LOG": str(tmp_path / "log"), "TMPDIR": str(tmp_path)}


def test_the_ssh_launcher_runs_a_projects_ssh_local_check_before_the_wrapper(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    (wbin / "ssh.local").write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/hook\n[ -e {tmp_path}/refuse ] && exit 7\nexit 0\n')
    (wbin / "ssh.local").chmod(0o755)
    run = lambda: subprocess.run([str(wbin / "ssh"), "host-a", "true"], env=env, capture_output=True, text=True, timeout=30)
    assert run().returncode == 0
    assert (tmp_path / "hook").read_text() == "host-a true\n"
    assert "ControlMaster=auto" in (tmp_path / "log").read_text()        # the wrapper still ran after the check
    (tmp_path / "log").unlink()
    (tmp_path / "refuse").write_text("")
    assert run().returncode == 7 and not (tmp_path / "log").exists()      # a refusing check stops the call


def test_the_ssh_library_chains_from_a_projects_own_guard_in_the_bin_folder(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    (wbin / "ssh").unlink()
    (wbin / "ssh").write_text('#!/bin/sh\nexec "${0%/*}/lib/ttp-ssh" "$@"\n')     # the project's guard, no marker
    (wbin / "ssh").chmod(0o755)
    r = subprocess.run([str(wbin / "ssh"), "host-a", "true"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "ControlMaster=auto" in (tmp_path / "log").read_text()   # real ssh, not the guard again


def test_a_wrapper_copy_skips_a_chaining_guard_folder_when_it_looks_for_the_real_ssh(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    gbin = tmp_path / "gbin"
    gbin.mkdir()
    _copy_ssh_bin(gbin)
    (gbin / "ssh").write_text('#!/bin/sh\nexec sh "${0%/*}/lib/ttp-ssh" "$@"\n')       # the project's guard, no marker
    env["PATH"] = f"{gbin}:{tmp_path / 'rbin'}:/usr/bin:/bin"
    r = subprocess.run(["sh", str(wbin / "ssh"), "-V", "host-a"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "-V" in (tmp_path / "log").read_text()
    (gbin / "ssh").write_text('#!/bin/sh\n[ "$1" = prod ] && exit 9\nexec sh "${0%/*}/lib/ttp-ssh" "$@"\n')
    r = subprocess.run(["sh", str(wbin / "ssh"), "prod", "true"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 9                                                     # the guard's own check still runs


def test_a_nested_ssh_call_still_reaches_a_projects_guard_after_a_chained_call(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    gbin = tmp_path / "gbin"
    gbin.mkdir()
    _copy_ssh_bin(gbin)
    (gbin / "ssh").write_text('#!/bin/sh\nexec sh "${0%/*}/lib/ttp-ssh" "$@"\n')
    (tmp_path / "rbin" / "ssh").write_text(f'#!/bin/sh\ncase " $* " in *" -O "*|*" -fN "*) exit 0 ;; esac\necho "chained=${{TTP_SSH_CHAINED-unset}}" > {tmp_path}/seen\n')
    env["PATH"] = f"{wbin}:{gbin}:{tmp_path / 'rbin'}:/usr/bin:/bin"
    assert subprocess.run(["sh", str(wbin / "ssh"), "host-a", "true"], env=env, timeout=30).returncode == 0
    assert (tmp_path / "seen").read_text().strip() == "chained=unset"   # a nested ssh starts with no guard list
    (gbin / "ssh").write_text('#!/bin/sh\n[ "$1" = prod ] && exit 9\nexec sh "${0%/*}/lib/ttp-ssh" "$@"\n')
    assert subprocess.run(["sh", str(wbin / "ssh"), "prod", "true"], env=env, timeout=30).returncode == 9


def test_two_guards_that_run_their_body_as_a_child_each_run_once_and_reach_the_real_ssh(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    for g in ("g1", "g2"):
        (tmp_path / g).mkdir()
        _copy_ssh_bin(tmp_path / g)
        (tmp_path / g / "ssh").write_text(f'#!/bin/sh\necho {g} >> {tmp_path}/guards\nsh "${{0%/*}}/lib/ttp-ssh" "$@"\n')
    (tmp_path / "rbin" / "ssh").write_text('#!/bin/sh\ncase " $* " in *" -O "*|*" -fN "*) exit 0 ;; esac\nexit 0\n')
    env["PATH"] = f"{wbin}:{tmp_path / 'g1'}:{tmp_path / 'g2'}:{tmp_path / 'rbin'}:/usr/bin:/bin"
    assert subprocess.run(["sh", str(wbin / "ssh"), "host-a", "true"], env=env, timeout=30).returncode == 0
    assert (tmp_path / "guards").read_text().split() == ["g1", "g2"]


def _launcher_with_check(folder, tmp_path, name):
    """A project bin folder: the template launcher and library plus an ssh.local that logs its run and refuses 'prod'."""
    folder.mkdir()
    _copy_ssh_bin(folder)
    (folder / "ssh.local").write_text(f'#!/bin/sh\necho {name} >> {tmp_path}/checks\n[ "$1" = prod ] && exit 9\nexit 0\n')
    (folder / "ssh.local").chmod(0o755)


def _real_ssh_calls(tmp_path):
    log = tmp_path / "log"
    return [l for l in (log.read_text().splitlines() if log.exists() else []) if " -O " not in f" {l} " and " -fN " not in f" {l} "]


@pytest.mark.parametrize("both_checked", [False, True])
def test_a_wrapper_copy_hands_the_call_to_a_launcher_folder_whose_ssh_local_check_runs_once(tmp_path, both_checked):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    if both_checked:                                   # the copy's own folder has a check too: neither runs twice
        (wbin / "ssh.local").write_text(f'#!/bin/sh\necho a >> {tmp_path}/checks\nexit 0\n')
        (wbin / "ssh.local").chmod(0o755)
    _launcher_with_check(tmp_path / "p", tmp_path, "p")
    env["PATH"] = f"{tmp_path / 'p'}:{wbin}:{tmp_path / 'rbin'}:/usr/bin:/bin"
    run = lambda *a: subprocess.run(["sh", str(wbin / "ssh"), *a], env=env, capture_output=True, text=True, timeout=30)
    r = run("prod", "true")
    assert r.returncode == 9 and _real_ssh_calls(tmp_path) == []           # the project's check refuses; ssh never starts
    (tmp_path / "checks").unlink()
    r = run("host-a", "true")
    assert r.returncode == 0 and len(_real_ssh_calls(tmp_path)) == 1
    assert sorted((tmp_path / "checks").read_text().split()) == (["a", "p"] if both_checked else ["p"])


def test_the_ssh_launcher_gives_ssh_local_no_stdin_and_keeps_the_callers_for_ssh(tmp_path):
    import subprocess
    wbin, env = _launcher_dir(tmp_path)
    (wbin / "ssh.local").write_text(f'#!/bin/sh\ncat > {tmp_path}/hookin\n')
    (wbin / "ssh.local").chmod(0o755)
    (tmp_path / "rbin" / "ssh").write_text(f'#!/bin/sh\ncase " $* " in *" -O "*|*" -fN "*) exit 0 ;; esac\ncat > {tmp_path}/sshin\n')
    r = subprocess.run([str(wbin / "ssh"), "host-a", "true"], env=env, input="data", capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and (tmp_path / "hookin").read_text() == "" and (tmp_path / "sshin").read_text() == "data"


def test_sshmux_leaves_ssh_to_a_projects_own_guard_in_bin_ssh(tmp_path, monkeypatch):
    from ttp import sshmux
    root = tmp_path / "harness"
    (root / "runtime" / "ttp").mkdir(parents=True)
    (root / "bin").mkdir()
    _copy_ssh_bin(root / "bin")
    (root / "bin" / "ssh").unlink()
    (root / "bin" / "ssh").symlink_to("/bin/true")                         # the project's own guard
    monkeypatch.setattr(sshmux, "__file__", str(root / "runtime" / "ttp" / "sshmux.py"))
    assert sshmux.wrapper() is None                                         # PATH reaches the guard, never past it


def test_an_upgrade_keeps_a_projects_symlinked_bin_ssh_without_a_conflict(tmp_path, capsys):
    import subprocess
    from ttp import cli
    h = tmp_path / "h"
    h.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(h), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                  capture_output=True, text=True, check=True)
    g("init", "-q", "-b", "upstream")
    (h / "bin").mkdir()
    (h / "bin" / "ssh").write_text("#!/bin/sh\n# tt-project ssh wrapper\nold\n")
    g("add", "."), g("commit", "-q", "-m", "template")
    g("branch", "main")
    g("checkout", "-q", "main")
    (h / "bin" / "ssh").unlink()
    (h / "bin" / "ssh").symlink_to("guard")
    (h / "bin" / "guard").write_text("#!/bin/sh\n")
    g("add", "."), g("commit", "-q", "-m", "project guard")
    g("checkout", "-q", "upstream")
    (h / "bin" / "ssh").write_text("#!/bin/sh\n# tt-project ssh wrapper\nnew\n")
    g("commit", "-qam", "template changes")
    g("checkout", "-q", "main")
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    merge = subprocess.run(["git", "-C", str(h), *ident, "merge", "--no-edit", "upstream"], capture_output=True, text=True)
    assert merge.returncode != 0                                            # git itself reports the type conflict
    files = g("diff", "--name-only", "--diff-filter=U").stdout.split()
    assert files == ["bin/ssh", "bin/ssh~upstream"]                         # where git put the template's file
    assert cli._settle_merge(h, ident, files) == ""
    assert (h / "bin" / "ssh").is_symlink() and os.readlink(h / "bin" / "ssh") == "guard"
    out = capsys.readouterr().out
    assert "bin/ssh.local" in out and "bin/lib/ttp-ssh" in out
    assert g("status", "--porcelain").stdout == "" and not (h / "bin" / "ssh~upstream").exists()


def test_machines_add_local_only_saves_here_without_ssh_or_a_copy(env, monkeypatch, capsys):
    """`machines add --local-only` saves the alias on this host only: no `ssh -G` route check and no
    copy of the list to the other hosts, which a plain add starts."""
    from ttp import cli
    from ttp import machines as mm
    from ttp.project import register
    register("far", {"host": "far-host", "dir": "/p1"})
    monkeypatch.delenv("TTP_TEST_NO_SSH_CHECK", raising=False)
    copies, routes = [], []
    monkeypatch.setattr(mm, "push_background", lambda hosts: copies.append(hosts) or "log")
    monkeypatch.setattr(mm, "route_problem", lambda *a: routes.append(a) or "no route")
    cli.main(["machines", "add", "box-a", "--tags", "device", "--local-only"])
    assert "not copied to other hosts (--local-only" in capsys.readouterr().out
    assert mm.load()["box-a"]["tags"] == ["device"] and copies == [] and routes == []
    cli.main(["machines", "set", "box-a", "--tags", "x", "--no-ssh-check"])
    assert copies == [["far-host"]]
