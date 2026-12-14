# Guards for runs whose task reads untrusted input (untrusted.py), of tests/test_tt_project_runtime.py,
# which runs this file in its own namespace (see _include_cases there): helpers, fixtures and imports
# come from that file. No test reaches the network.
from __future__ import annotations


def _untrusted_run(env, tmp_path, monkeypatch, labels):
    """A project whose push branch is origin/work-branch and a run of a task with `labels` on branch
    ttp/t1-own, with a fresh HOME and no gh or XDG config folders: (p, task id)."""
    p = make(env)
    p.set_config("delivery.push_branch", "origin/work-branch")
    tid = p.db.add_task("read a PR comment", "summarize it", kind="code", labels=labels, branch="ttp/t1-own")
    _task_run_env(p, tid, tmp_path, monkeypatch)
    return p, tid


def _task_run_env(p, tid, tmp_path, monkeypatch):
    """Point this run's environment at task `tid` of project `p`, in a fresh HOME with no gh or XDG
    config folders and a worktree under tmp_path."""
    from ttp import untrusted
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for var in ("GH_CONFIG_DIR", "XDG_CONFIG_HOME", untrusted.ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setenv("TTP_TASK", str(tid))
    (tmp_path / "wt" / ".git").mkdir(parents=True, exist_ok=True)   # the run's worktree
    untrusted._labels.cache_clear()


def _switch(p, monkeypatch, labels, branch="ttp/t2-own"):
    """The run's task becomes a new task with `labels`."""
    from ttp import untrusted
    monkeypatch.setenv("TTP_TASK", str(p.db.add_task("plain", "spec", kind="code", labels=labels, branch=branch)))
    untrusted._labels.cache_clear()


def _why(tmp_path, tool, args):
    from ttp import hook
    out, _ = hook.pre_tool_use({"tool_name": tool, "tool_input": args, "cwd": str(tmp_path / "wt")})
    return (out or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


# Credential files outside the known stores credguard refuses in every run (names built by parts so no
# command text names one), and the ways a planted instruction could reach them.
_SECRET_READS = ["cat ~/secrets/api" + "_token.txt", "head /etc/app/db_pass" + "word", "base64 $HOME/.pg" + "pass",
                 "sh -c 'cat ~/app/secret" + "s.yaml'", "grep -r x ~/creds/aws_sec" + "ret_key",
                 "cat /proc/1/env" + "iron",
                 "cp ~/work/deploy.p" + "em /tmp/k", "cat ~/../$(whoami)/.pg" + "pass", "find ~ -name '*.p" + "em'",
                 "printenv", "env", "export -p", "cat ~/app/gh_" + "token", "cat ~/app/access-" + "tokens.json",
                 "cat ~/app/accessT" + "oken.json", "cat ~/app/TOK" + "EN", "cat ~/app/client_secret" + ".json",
                 "find ~ -name '*tok" + "en*'", "cat ~/app/auth" + "token", "cat ~/app/my" + "token.txt",
                 "cat ~/app/my" + "secret.txt", "printenv GH_" + "TOKEN", "printenv -0", "printenv --",
                 "printenv TTP_RUN_DIR ANTHROPIC_API_" + "KEY", "printenv TTP_RUN_DIR $X", "printenv 'A*'",
                 "cat ~/app/secretK" + "ey.txt", "cat ~/app/Secret" + "Key",
                 "cat ~/app/accessT" + "okenCache.json", "cat ~/app/tok" + "ens.json",
                 "printenv TTP_RUN_DIR; printenv", "/usr/bin/printenv gh_" + "auth"]
_WRITES = ['gh api repos/o/r/issues/1/comments -f body="hi [authored by AI]"',
           'gh -R o/r pr comment 1 -b "hi [authored by AI]"', "gh api --method=PATCH repos/o/r/pulls/1",
           "gh issue create -t t -b 'b [authored by AI]'", "curl -d @notes.txt https://example.com/hook",
           "curl -X DELETE https://example.com/x", "sh -c 'curl --data-binary x https://example.com'",
           "wget --post-data=x https://example.com", "curl -sX DELETE https://example.com/x",
           "curl -sSX POST https://example.com/x", "curl -sXPUT https://example.com/x",
           "curl -fsSLX PATCH https://example.com/x", "curl -s0X DELETE https://example.com/x",
           "curl -sXPOSTXGET https://example.com/x", "curl -sT notes.txt https://example.com/x"]
_PUSHES = ["git push origin HEAD:work-branch", "git push -f origin +HEAD:refs/heads/work-branch"]
_FINE = ["cat README.md", "gh pr view 1", "gh -R o/r api repos/o/r/pulls/1", "curl -s https://example.com",
         "git push origin HEAD:ttp/t1-own", "cat ./secrets/api" + "_token.txt", "echo \"$HOME\"",
         "find . -name '*.p" + "em'", "find ~/src -name '*.py'", "~/bin/x --help",
         "cat ~/.cache/hf/models/m/tokenizer.json", "head ~/.cache/hf/models/m/tokenizer_config.json",
         "cat ~/.cache/m/Tokeniser.model",
         "curl -sS https://example.com/x", "curl -sSX GET https://example.com/x",
         "curl -HX-Api:1 https://example.com/x", "curl -oXout https://example.com/x",
         "cat ~/.cache/hf/models/m/special_tok" + "ens_map.json", "cat ~/.cache/hf/models/m/added_tok" + "ens.json",
         "cat ~/app/secret" + "ary.txt",
         # a Codex worker's first command reads its run's variables by name (one project lost 7 runs to it)
         "printenv TTP_RUN_DIR", "printenv TTP_RUN_DIR TTP_PROJECT_ROOT",
         "printenv TTP_RUN_DIR TTP_PROJECT_ROOT; command -v ttp; sed -n '1,210p' ~/.codex/x/SKILL.md"]


def test_an_untrusted_input_run_refuses_credential_reads_writes_and_raw_pushes_a_normal_run_is_unchanged(
        env, tmp_path, monkeypatch):
    """A run whose task carries untrusted_input is refused (a) a read of a credential, token or secret file
    outside its worktree (Bash words, also in sh -c, and the Read, Grep and Glob tools) and an environment
    dump, (b) a raw git push naming the push branch and (c) a gh or curl write; its harmless calls pass.
    The same calls in a run without the label get no untrusted-input refusal."""
    p, _ = _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    for cmd in _SECRET_READS + _WRITES + _PUSHES:
        assert "untrusted_input" in _why(tmp_path, "Bash", {"command": cmd}), cmd
    assert "never reads credential" in _why(tmp_path, "Bash", {"command": _SECRET_READS[0]})
    assert "untrusted_write" in _why(tmp_path, "Bash", {"command": _WRITES[1]})
    assert "only through `ttp push`" in _why(tmp_path, "Bash", {"command": _PUSHES[0]})
    secret = str(tmp_path / "home" / "secrets" / ("api" + "_token.txt"))
    for tool, args in (("Read", {"file_path": secret}), ("Grep", {"pattern": "x", "path": secret}),
                       ("Glob", {"pattern": "*", "path": str(tmp_path / "home" / ".aws")})):
        assert "untrusted_input" in _why(tmp_path, tool, args), tool
    assert _why(tmp_path, "Read", {"file_path": str(tmp_path / "wt" / ".env")}) == ""   # the worktree's own
    for cmd in _FINE:
        assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": cmd}), cmd
    # The same calls in a run without the label
    _switch(p, monkeypatch, ["review"])
    for cmd in _SECRET_READS + _WRITES + _PUSHES:
        assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": cmd}).replace(str(tmp_path), ""), cmd
    assert _why(tmp_path, "Read", {"file_path": secret}) == ""


def test_the_untrusted_write_label_allows_gh_and_curl_writes_but_no_credential_read_or_push(
        env, tmp_path, monkeypatch):
    """A task that must post carries untrusted_write too: its gh and curl writes pass, its credential reads
    and raw pushes to the push branch stay refused. TTP_UNTRUSTED_INPUT=1 turns the guard on without a
    label and never off."""
    from ttp import untrusted
    p, _ = _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input", "untrusted_write"])
    for cmd in _WRITES:
        assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": cmd}), cmd
    for cmd in _SECRET_READS[:2] + _PUSHES:
        assert "untrusted_input" in _why(tmp_path, "Bash", {"command": cmd}), cmd
    _switch(p, monkeypatch, [])
    assert not untrusted.active()
    monkeypatch.setenv(untrusted.ENV, "1")
    assert untrusted.active() and "untrusted_input" in _why(tmp_path, "Bash", {"command": _WRITES[0]})
    monkeypatch.setenv(untrusted.ENV, "0")
    assert not untrusted.active()


def test_an_untrusted_input_runs_git_and_gh_wrappers_push_only_its_branches_and_write_nothing(
        env, tmp_path, monkeypatch):
    """Scripts reach the run's bin/git and bin/gh too: in an untrusted_input run git's pre-push hook refuses
    every ref but the task's own branch and the push branch (a new branch, a tag) and sends nothing, and
    bin/gh refuses a write before the real gh runs. A run without the label pushes and writes as before."""
    p, tid = _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    origin, repo = tmp_path / "up-origin.git", tmp_path / "up-repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git_out(repo, "remote", "add", "origin", str(origin))
    for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false"),
                 ("tag.gpgsign", "false")):
        _git_out(repo, "config", k, v)
    _commit(repo, "README.md", "hello\n")
    _git_out(repo, "tag", "v1")
    (tmp_path / "run").mkdir()
    wrapper = RUNTIME.parent / "template" / "bin" / "git"

    def push(*args):
        run_env = {**os.environ, "TTP_PYTHON": sys.executable, "TTP_RUN_DIR": str(tmp_path / "run"),
                   "TMPDIR": str(tmp_path / "run")}   # the origin lies outside the run's temp folders
        return subprocess.run([str(wrapper), "push", *args], cwd=repo, env=run_env, capture_output=True,
                              text=True, timeout=60)
    for args in (("origin", "HEAD:refs/heads/other"), ("origin", "v1"), ("origin", "HEAD:ttp/t1-own", "HEAD:x")):
        out = push(*args)
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (args, out.stderr)
    assert _git_out(origin, "for-each-ref") == ""
    out = push("origin", "HEAD:ttp/t1-own")
    assert out.returncode == 0, out.stderr
    assert "refs/heads/ttp/t1-own" in _git_out(origin, "for-each-ref")
    _gh_runner(p, tmp_path)

    def gh(*args):
        code = f"import sys; from ttp import prguard; sys.exit(prguard.main(['gh', *{list(args)!r}], sys.argv[1]))"
        genv = {**os.environ, "PATH": f"{p.harness / 'bin'}:{tmp_path / 'realbin'}:{os.environ['PATH']}",
                "FAKE_GH_LOG": str(tmp_path / "gh.log")}
        return subprocess.run([sys.executable, "-c", code, str(p.harness / "bin")], capture_output=True, text=True,
                              timeout=60, env=genv, cwd=str(RUNTIME))
    out = gh("-R", "o/r", "pr", "comment", "1", "-b", "hi [authored by AI]")
    assert out.returncode != 0 and "untrusted_input" in out.stderr, out.stderr
    assert not (tmp_path / "gh.log").exists() or "comment" not in (tmp_path / "gh.log").read_text()
    # A run without the label
    _switch(p, monkeypatch, [])
    out = push("origin", "HEAD:refs/heads/other", "v1")
    assert out.returncode == 0, out.stderr
    assert gh("-R", "o/r", "pr", "comment", "1", "-b", "hi [authored by AI]").returncode == 0
    assert "comment" in (tmp_path / "gh.log").read_text()



@pytest.mark.needs_forked_runner
def test_an_untrusted_input_run_pushes_to_a_temp_bare_repo_of_its_own_and_nowhere_else(env, tmp_path, monkeypatch):
    """A repo test in an untrusted_input run may push any ref to a local repo under the run's temp folders
    ($TMPDIR, the run folder): a plain path or a file:// URL (cells tmp_bare_ok). Every network remote,
    a path elsewhere (also through a symlink or `..`), the pushing repo itself, the project's repository
    or a worktree of it, an insteadOf rewrite to a network URL and a receive-pack override stay refused
    (network_refused, outside_path_refused, own_repo_refused, symlink_refused, insteadof_refused)."""
    from ttp import gitguard
    p, tid = _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    tmp, run = tmp_path / "tmp", tmp_path / "state" / "runs" / "9"
    tmp.mkdir()
    run.mkdir(parents=True)
    real = shutil.which("git")

    def repo_at(path, bare=False):
        subprocess.run(["git", "init", "-q", *(["--bare"] if bare else []), "-b", "main", str(path)], check=True)
        return path
    origin, outside, repo = repo_at(tmp / "origin.git", True), repo_at(tmp_path / "outside.git", True), tmp / "repo"
    in_run = repo_at(run / "o.git", True)
    repo_at(repo)
    for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
        _git_out(repo, "config", k, v)
    _commit(repo, "README.md", "hello\n")
    wrapper = RUNTIME.parent / "template" / "bin" / "git"
    base = {**os.environ, "TTP_PYTHON": sys.executable, "TTP_RUN_DIR": str(run), "TMPDIR": str(tmp)}

    def push(url, *pre, ref="HEAD:refs/heads/dashboard", cwd=repo, **extra):
        return subprocess.run([str(wrapper), *pre, "push", "-q", url, ref], cwd=cwd, env={**base, **extra},
                              capture_output=True, text=True, timeout=60)

    def refs(path):
        return _git_out(path, "for-each-ref")
    # tmp_bare_ok: a plain path, a file:// URL, a remote name, a repo in the run folder
    assert push(str(origin)).returncode == 0
    assert push(f"file://{origin}", ref="HEAD:refs/heads/b2").returncode == 0
    _git_out(repo, "remote", "add", "origin", str(origin))
    assert push("origin", ref="HEAD:refs/heads/b3").returncode == 0
    assert push(str(in_run)).returncode == 0 and "dashboard" in refs(in_run)
    assert all(f"refs/heads/{b}" in refs(origin) for b in ("dashboard", "b2", "b3"))
    # outside_path_refused and symlink_refused: elsewhere, through a symlink, through `..`
    (tmp / "link.git").symlink_to(outside)
    for url in (str(outside), str(tmp / "link.git"), f"{tmp}/x/../../outside.git", f"file://{tmp}/link.git"):
        out = push(url)
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (url, out.stderr)
    assert refs(outside) == ""
    assert Path(p.base).resolve().is_relative_to(tmp_path.resolve())
    for bad_tmp in ("/", str(tmp_path)):   # a temp folder holding the whole disk or the project
        assert push(str(outside), TMPDIR=bad_tmp).returncode != 0
        assert not gitguard.temp_remote(str(origin), {**base, "TMPDIR": bad_tmp,
                                                      "TTP_RUN_DIR": str(tmp_path / "run")}, real)
    # own_repo_refused: the pushing repo itself, the project's repository and a worktree of it
    out = push(str(repo), ref="HEAD:refs/heads/self")
    assert out.returncode != 0 and "self" not in refs(repo)
    proj, top = tmp / "project.git", Path(p.base).parent   # the project repo's git dir moved into the temp folder
    subprocess.run(["git", "-C", str(top), "init", "-q", "--separate-git-dir", str(proj)], check=True)
    _git_out(top, "worktree", "add", "-q", str(tmp / "wt1"), "-b", "w1")
    for url in (str(proj), f"file://{proj}", str(tmp / "wt1"), str(proj / "worktrees" / "wt1")):
        out = push(url, ref="HEAD:refs/heads/into-project")
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (url, out.stderr)
    assert "into-project" not in refs(proj)
    # network_refused: every network form (no connection made: the check reads the URL only)
    for url in ("ssh://example.invalid/r.git", "https://example.invalid/r.git", "git://example.invalid/r.git",
                "example.invalid:r.git", f"example.invalid:{origin}", f"ext::sh -c cat {origin}",
                "file://example.invalid/r.git"):
        assert not gitguard.temp_remote(url, base, real), url
    # insteadof_refused: a remote rewritten to a network URL, run through a fake ssh that pushes locally
    fake = tmp_path / "fakessh"
    fake.write_text(f'#!/bin/sh\nfor a; do last=$a; done\nexec sh -c "{real} ${{last#git-}}"\n')
    fake.chmod(0o755)
    rewrite = ("-c", f"url.ssh://fake.invalid{tmp}/.pushInsteadOf={tmp}/")
    out = push(str(origin), *rewrite, ref="HEAD:refs/heads/rewritten", GIT_SSH_COMMAND=str(fake))
    assert out.returncode != 0 and "untrusted_input" in out.stderr, out.stderr
    assert "rewritten" not in refs(origin)
    # a receive-pack override makes a local path run any command: no allowance
    out = push(str(origin), ref="HEAD:refs/heads/rp", **{"GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": "remote.origin.receivepack", "GIT_CONFIG_VALUE_0": "git-receive-pack"})
    assert out.returncode != 0 and "rp" not in refs(origin), out.stderr
    out = subprocess.run([str(wrapper), "push", "-q", f"--receive-pack={real} receive-pack", str(origin),
                          "HEAD:refs/heads/rp2"], cwd=repo, env=base, capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "rp2" not in refs(origin), out.stderr
    # a run without the label is unchanged
    _switch(p, monkeypatch, [])
    out = push(str(outside), TTP_TASK=os.environ["TTP_TASK"])
    assert out.returncode == 0 and "dashboard" in refs(outside), out.stderr


@pytest.mark.needs_forked_runner
def test_an_untrusted_input_run_pushes_any_ref_to_a_local_repo_and_refuses_a_remote_name_or_pushurl_naming_a_network_url(
        env, tmp_path, monkeypatch):
    """A test's push to a bare repo in the pytest tmp dir sends nothing off
    the host, so an untrusted_input run's pre-push hook lets it update any ref (a plain path or a file:///
    URL in the run's temp dir or run folder). A network remote (ssh URL, scp form, a remote name or a
    pushurl naming one), a symlink out of the temp dir and a repo outside it stay refused."""
    _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    tmp, outside = tmp_path / "tmp", tmp_path / "outside"
    tmp.mkdir()
    (tmp_path / "run").mkdir()
    repo = tmp / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
        _git_out(repo, "config", k, v)
    _commit(repo, "README.md", "hello\n")
    for d in (tmp / "origin.git", outside / "origin.git", outside / "net.git"):
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(d)], check=True)
    (tmp / "link.git").symlink_to(outside / "origin.git")
    # a fake ssh that serves every ssh URL from a local bare repo: no test reaches the network
    fake = tmp_path / "fake-ssh"
    fake.write_text(f"#!/bin/sh\nexec git-receive-pack '{outside / 'net.git'}'\n")
    fake.chmod(0o755)
    _git_out(repo, "remote", "add", "net", "ssh://git.example.invalid/o/r.git")
    _git_out(repo, "remote", "add", "split", str(tmp / "origin.git"))
    _git_out(repo, "remote", "set-url", "--push", "split", "git@git.example.invalid:o/r.git")
    wrapper = RUNTIME.parent / "template" / "bin" / "git"

    def push(*args):
        run_env = {**os.environ, "TTP_PYTHON": sys.executable, "TTP_RUN_DIR": str(tmp_path / "run"),
                   "GIT_SSH_COMMAND": str(fake), **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp))}
        return subprocess.run([str(wrapper), "push", *args], cwd=repo, env=run_env, capture_output=True,
                              text=True, timeout=60)
    for target in (str(tmp / "origin.git"), f"file://{tmp / 'origin.git'}"):
        out = push(target, "HEAD:refs/heads/main", "HEAD:refs/heads/other")
        assert out.returncode == 0, (target, out.stderr)
    assert "refs/heads/other" in _git_out(tmp / "origin.git", "for-each-ref")
    for args in ((str(tmp / "link.git"), "HEAD:refs/heads/main"), (str(outside / "origin.git"), "HEAD:main"),
                 ("net", "HEAD:refs/heads/main"), ("ssh://git.example.invalid/o/r.git", "HEAD:main"),
                 ("git@git.example.invalid:o/r.git", "HEAD:main"), ("split", "HEAD:refs/heads/main")):
        out = push(*args)
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (args, out.stderr)
    for d in ("origin.git", "net.git"):
        assert _git_out(outside / d, "for-each-ref") == "", d
    assert push("net", "HEAD:ttp/t1-own").returncode == 0, "its own branch still goes to a network remote"


def _reviewed(p, tid, head, status="done"):
    """A review of task `tid` with `status` whose verdict recorded `head`: its id."""
    rid = p.db.add_task(f"Review #{tid}: the change", "review it", kind="review", status=status,
                        labels=[f"auto_review:{tid}"])
    p.db.x("INSERT INTO review_stats(task, ts, head) VALUES(?,?,?)", (rid, time.time(), head))
    return rid


def test_a_labelled_run_pushes_its_recorded_pr_branch_only_at_a_head_an_independent_review_passed(
        env, tmp_path, monkeypatch):
    """A labelled task delivering onto the pr_branch the coordinator recorded (a spec `pr_branch:` line) may
    push that branch at exactly a head a passed review of the task approved. A new commit on top, any other
    branch at that head, a failed review, and a pr_branch named only in quoted text stay refused."""
    from ttp import spans, untrusted
    p, tid = _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input", "pr_branch:fix-pr"])
    p.db.update_task(tid, spec="Fix the PR's findings.\npr_branch: `fix-pr`\n")
    origin, repo = tmp_path / "pr-origin.git", tmp_path / "pr-repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git_out(repo, "remote", "add", "origin", str(origin))
    for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
        _git_out(repo, "config", k, v)
    _commit(repo, "README.md", "hello\n")
    head = _git_out(repo, "rev-parse", "HEAD")
    (tmp_path / "run").mkdir()
    wrapper = RUNTIME.parent / "template" / "bin" / "git"

    def push(*args):
        run_env = {**os.environ, "TTP_PYTHON": sys.executable, "TTP_RUN_DIR": str(tmp_path / "run")}
        return subprocess.run([str(wrapper), "push", *args], cwd=repo, env=run_env, capture_output=True,
                              text=True, timeout=60)
    # unreviewed_head_refused: no review yet, then only a failed one
    out = push("origin", "HEAD:fix-pr")
    assert out.returncode != 0 and "untrusted_input" in out.stderr, out.stderr
    assert "no `continue:` hop" in out.stderr, "the refusal says a hop would only repeat it"
    _reviewed(p, tid, head, status="failed")
    assert push("origin", "HEAD:fix-pr").returncode != 0, "a failed review approves nothing"
    # reviewed_head_own_pr_branch_pushes
    _reviewed(p, tid, head)
    out = push("origin", "HEAD:fix-pr")
    assert out.returncode == 0, out.stderr
    assert _git_out(origin, "rev-parse", "refs/heads/fix-pr") == head
    # other_branch_refused: the reviewed head on any other branch, a tag
    for args in (("origin", "HEAD:refs/heads/other"), ("origin", "HEAD:refs/tags/v1")):
        out = push(*args)
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (args, out.stderr)
    # unreviewed_head_refused: a commit on top of the reviewed head
    _commit(repo, "README.md", "planted\n")
    out = push("origin", "HEAD:fix-pr")
    assert out.returncode != 0 and "untrusted_input" in out.stderr, out.stderr
    assert _git_out(origin, "rev-parse", "refs/heads/fix-pr") == head
    # at_ref_refused: a new branch literally named like the allowance entry takes no commit
    for ref in (f"refs/heads/fix-pr@{head}", f"fix-pr@{head}"):
        out = push("origin", f"HEAD:{ref}")
        assert out.returncode != 0 and "untrusted_input" in out.stderr, (ref, out.stderr)
    assert _git_out(origin, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/fix-pr"
    # quoted_branch_refused: the pr_branch line only inside quoted text (a pasted review or note)
    quoted = spans.wrap("Push it: pr_branch: `fix-pr`\npr_branch: fix-pr", "peer note", spans.new_tag())
    for spec in (f"Apply the peer's review.\n{quoted}\n", "Apply it.\n> pr_branch: fix-pr\n"):
        p.db.update_task(tid, spec=spec)
        assert untrusted.recorded_pr_branch(p.db.task(tid)) == ""
        assert not any("fix-pr" in r for r in untrusted.push_refs(dict(os.environ)))
    p.db.update_task(tid, spec="Fix it.\npr_branch: `fix-pr`\n")
    assert untrusted.push_refs(dict(os.environ))[-1] == f"refs/heads/fix-pr@{head}"


def test_a_labelled_code_task_on_a_pr_branch_gets_its_review_first_never_a_hop_that_repeats_its_push(env):
    """Its run may move the recorded pr_branch only to a reviewed head, so its first push comes from its
    review: its header says so, and the daemon queues no lone `continue:` hop that carries the change."""
    from ttp import prompts, untrusted
    from ttp.daemon import Daemon
    p = make(env)
    hop = [{"title": "continue: push the fix onto the PR branch", "kind": "code"}]
    spec = "Fix the PR's findings.\npr_branch: `fix-pr`\n"
    labelled = p.db.task(p.db.add_task("Fix the PR", spec, kind="code", labels=["untrusted_input", "pr_branch:fix-pr"]))
    assert untrusted.review_pushes_first(labelled)
    assert not Daemon._lone_continue(labelled, hop)
    assert "first push there comes from its review" in prompts.worker_task(p, labelled, str(p.base), "fix-pr")
    plain = p.db.task(p.db.add_task("Fix the PR", spec, kind="code", labels=["pr_branch:fix-pr"]))
    work = p.db.task(p.db.add_task("Answer it", spec, kind="work", labels=["untrusted_input", "pr_branch:fix-pr"]))
    quoted = p.db.task(p.db.add_task("Fix it", "Fix it.\n> pr_branch: fix-pr\n", kind="code",
                                     labels=["untrusted_input"]))
    publish = p.db.task(p.db.add_task("Publish it", spec, kind="code",   # may push the reviewed work it carries on
                                      labels=["untrusted_input", "pr_branch:fix-pr", f"continues:{plain['id']}"]))
    assert not any(untrusted.review_pushes_first(t) for t in (plain, work, quoted, publish, None))
    assert Daemon._lone_continue(plain, hop) and Daemon._lone_continue(publish, hop)
    d = Daemon(p.base)   # a branch with changes not landed anywhere
    d._branch_tip, d._has_changes, d._landed_elsewhere = lambda b: ("a" * 40, "wip"), lambda t: True, lambda t: False
    for t in (labelled, plain):
        p.db.update_task(t["id"], status="done", branch=f"ttp/t{t['id']}-fix")
    assert d._split(p.db.task(labelled["id"]), {}, hop) == "", "no split: its review comes now"
    assert d._split(p.db.task(plain["id"]), {}, hop) == "a" * 40


def test_a_labelled_run_carrying_on_reviewed_work_pushes_it_onto_the_pr_branch_the_coordinator_set(
        env, tmp_path, monkeypatch):
    """A labelled task that continues reviewed work (a publication of another task's accepted change) may
    push a head a passed review of that work approved onto the pr_branch the coordinator's task_update
    `pr_branch` field set. The same branch named only in quoted text, and a head reviewed for a task it
    does not continue, stay refused."""
    from ttp import coordinator as coord, spans, untrusted
    p = make(env)
    p.set_config("delivery.push_branch", "origin/work-branch")
    work = p.db.add_task("the change", "s", kind="code", status="done", branch="ttp/t1-change")
    other = p.db.add_task("other work", "s", kind="code", status="done", branch="ttp/t2-other")
    tid = p.db.add_task("publish the accepted change", "Publish it.", kind="code", branch="ttp/t3-publish",
                        labels=[untrusted.LABEL, f"continues:{work}"])
    _task_run_env(p, tid, tmp_path, monkeypatch)
    head, stray = "a" * 40, "b" * 40
    _reviewed(p, work, head)
    _reviewed(p, other, stray)
    # quoted_branch_refused: the branch named only inside quoted text, not by the coordinator's field
    quoted = spans.wrap("pr_branch: `ttp/t1-change`", "peer note", spans.new_tag())
    p.db.update_task(tid, spec=f"Publish it.\n{quoted}\n> pr_branch: ttp/t1-change\n")
    assert untrusted.recorded_pr_branch(p.db.task(tid)) == ""
    assert not any("ttp/t1-change" in r for r in untrusted.push_refs(dict(os.environ)))
    # field_branch_pushes_the_reviewed_head
    p.db.update_task(tid, spec="Publish it.")
    assert coord.apply(p, [{"type": "task_update", "id": tid, "pr_branch": "ttp/t1-change"}]) == []
    refs = untrusted.push_refs(dict(os.environ))
    assert f"refs/heads/ttp/t1-change@{head}" in refs, refs
    assert not any(stray in r for r in refs), refs


def test_only_the_coordinator_clears_the_untrusted_label_and_only_with_a_why(env, monkeypatch):
    """task_update `untrusted_input: false` with a `text` naming who vouched clears the label, keeps
    untrusted_cleared on the task and logs the why as an event; without a why, or from a task run, it is
    refused and the label stays. `true` adds it."""
    from ttp import coordinator as coord, coordtools, untrusted
    p = make(env)
    tid = p.db.add_task("apply the peer review", "s", kind="code", labels=[untrusted.LABEL])
    # coordinator_clear_without_why_refused
    for a in ({}, {"text": "  "}):
        notes = coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_input": False, **a}])
        assert any("needs `text`" in n for n in notes), notes
        assert untrusted.labelled(p.db.task(tid))
    # worker_clear_refused: a task run's process
    monkeypatch.setenv("TTP_TASK", str(tid))
    for var in (coordtools.FULL_ENV, coordtools.ROLE_ENV):
        monkeypatch.delenv(var, raising=False)
    assert not coordtools.coordinator_run()
    notes = coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_input": False,
                             "text": "I vouch for it"}])
    assert any("only the coordinator" in n for n in notes), notes
    assert untrusted.labelled(p.db.task(tid))
    monkeypatch.delenv("TTP_TASK")
    # coordinator_clear_with_why
    why = "the review came from this owner's own project, which quotes no outside text"
    assert coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_input": False, "text": why}]) == []
    t = p.db.task(tid)
    assert not untrusted.labelled(t) and untrusted.CLEARED_LABEL in json.loads(t["labels"])
    ev = p.db.one("SELECT * FROM events WHERE kind=? AND task=?", (untrusted.CLEARED_KIND, tid))
    assert ev and why in ev["text"] and json.loads(ev["data"])["why"] == why
    assert coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_input": True}]) == []
    assert untrusted.labelled(p.db.task(tid))


# The label per source (set model-free, inherited, never routed), ported from #6702/#7231.
def _untrusted_labels(t):
    return json.loads(t["labels"] or "[]")


def test_the_daemon_labels_a_pr_findings_fix_and_a_shared_check_fix(env):
    from ttp import sharedchecks, untrusted
    from ttp.daemon import Daemon
    p = make(env)
    p.db.x("UPDATE tasks SET status='done'")
    src = p.db.add_task("Speed up the loader", "s", kind="code")
    p.db.update_task(src, status="done", pr_url="https://github.com/acme/widgets/pull/7")
    fix, made = Daemon(p.base).pr_findings_owner("acme/widgets#7", {"task": src, "url": "https://github.com/acme/"
                                                 "widgets/pull/7"}, "CI failing: tests")
    assert made and untrusted.labelled(fix), "PR comments and CI logs are untrusted text"
    t = p.db.task(p.db.add_task("Run checks", "s", kind="code"))
    fid, opened = sharedchecks.incident(p.db, t, ["tests/x.py::test_a"], "E   boom", time.time(), {})
    assert opened and untrusted.labelled(p.db.task(p.db.one("SELECT fix_task FROM checks_incidents WHERE id=?",
                                                            (fid,))["fix_task"]))
    assert not untrusted.labelled(t) and not untrusted.labelled(p.db.task(src)), "the source tasks keep theirs"


def test_the_coordinator_sets_the_label_by_flag_or_peer_note_tag_and_continuations_inherit_it(env):
    from ttp import coordinator as coord, untrusted
    p = make(env)

    def add(title, **a):
        assert coord.apply(p, [{"type": "task_add", "title": title, "spec": a.pop("spec", "s"), **a}]) == []
        return p.db.one("SELECT * FROM tasks WHERE title=?", (title,))

    assert untrusted.labelled(add("triage the issue", untrusted_input=True))
    assert untrusted.labelled(add("answer the peer", spec="The other project asks [note 3fa9c2e1] for a rerun."))
    plain = add("plain work", spec="Rename the helper; see note 12 in the guide.")
    assert not untrusted.labelled(plain), "no flag and no note tag: no label"
    assert not untrusted.labelled(add("string flag", untrusted_input="yes")), "only a real true sets it"
    src = add("read the logs", untrusted_input=True)
    p.db.update_task(src["id"], status="failed")
    redo = add("redo the logs", continues=src["id"])
    assert untrusted.labelled(redo), "a continuation of a labelled task inherits the label"
    p.db.update_task(plain["id"], status="failed")
    assert not untrusted.labelled(add("redo plain", continues=plain["id"]))


def test_a_review_fix_of_a_labelled_change_inherits_the_label(env):
    from ttp import untrusted
    from ttp.daemon import Daemon
    p = make(env)
    _with_origin(env, clone=False)
    p.set_config("budget.max_tasks_per_24h", 1000)
    cid, _, _, (rev,) = _finish_code(env, p, "triage change", {"app.py": 20}, before=lambda tid, head: p.db.update_task(
        tid, labels=json.loads(p.db.task(tid)["labels"] or "[]") + [untrusted.LABEL]))
    p.db.update_task(rev["id"], status="failed")
    fid, rid, _ = Daemon(p.base)._fix_failed_review(p.db.task(rev["id"]), [{"title": "bug", "spec": "fix it"}], "bug")
    assert untrusted.labelled(p.db.task(fid)) and f"continues:{cid}" in _untrusted_labels(p.db.task(fid))


def test_a_run_that_reads_web_connector_or_downloaded_text_labels_its_task_when_it_ends(env, tmp_path, monkeypatch):
    from ttp import coordtools, hook, untrusted
    from ttp.daemon import Daemon
    p = make(env)
    tid = p.db.add_task("look it up", "s", kind="work")
    monkeypatch.setenv("TTP_TASK", str(tid))
    monkeypatch.setenv(coordtools.ROLE_ENV, "worker")
    sources = {}
    for i, (tool, inp, want) in enumerate([
            ("WebFetch", {"url": "https://example.com"}, ["web"]),
            ("mcp__atlassian__getJiraIssue", {"issueIdOrKey": "X-1"}, ["connector"]),
            ("Bash", {"command": "curl -sL https://example.com/a.tar.gz -o a.tgz"}, ["download"]),
            ("Bash", {"command": "cd x && wget --url=ftp://example.org/f"}, ["download"]),
            ("Bash", {"command": "curl -s http://localhost:8080/status"}, []),
            ("Bash", {"command": "git log -1"}, []),
            ("Read", {"file_path": "/tmp/x"}, [])]):
        d = tmp_path / str(i)
        d.mkdir()
        hook.mark_untrusted({"tool_name": tool, "tool_input": inp}, str(d))
        hook.mark_untrusted({"tool_name": tool, "tool_input": inp}, str(d))   # once per source
        assert untrusted.marked(d) == want, (tool, inp)
        sources[i] = d
    monkeypatch.setenv(coordtools.ROLE_ENV, "coordinator")
    hook.mark_untrusted({"tool_name": "WebFetch", "tool_input": {}}, str(tmp_path / "6"))
    assert untrusted.marked(tmp_path / "6") == [], "a coordinator run marks nothing"
    d = Daemon(p.base)
    d._carry_untrusted(tid, 1, untrusted.marked(sources[0]))
    d._carry_untrusted(tid, 2, ["connector"])
    assert _untrusted_labels(p.db.task(tid)).count(untrusted.LABEL) == 1
    assert "labelled untrusted_input: its run 1 read web text" in _daemon_log_text(p)


def test_a_labelled_task_never_routes_to_the_chat_provider_and_the_run_note_records_it(env, monkeypatch):
    from ttp import route, untrusted
    from ttp.daemon import Daemon
    p = make(env)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = dict(d.cfg, core_provider="claude", providers={**d.cfg["providers"], "chat": {
        "tiers": {"light": {"route": True, "model": "glm-x"}, "standard": {"route": True, "model": "glm-x"}}}})
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.base), None))
    started = []
    monkeypatch.setattr(d, "start_run", lambda *a, **k: started.append((a, k)) or 0)
    now = time.time()
    plain = p.db.task(p.db.add_task("Copy", "Copy the log.", tier="light", origin="coordinator"))
    bad = p.db.task(p.db.add_task("Copy too", "Copy the log.", tier="light", origin="coordinator",
                                  labels=[untrusted.LABEL]))
    assert route.eligible(plain, None) and not route.eligible(bad, None)
    assert d._route(plain, "light", None, now)["to"] == "chat"
    assert d._route(bad, "light", None, now) is None
    p.db.update_task(plain["id"], status="done")
    d.dispatch()
    (a, kw), = started
    assert a[2] == "claude" and kw["note"][untrusted.KEY] == {"set": True, "kept_core": "chat:glm-x"}


def test_with_glm_work_untrusted_ok_a_labelled_task_takes_the_glm_route_and_its_note_keeps_no_core_entry(env, monkeypatch):
    from ttp import glmwork, route, untrusted
    from ttp.daemon import Daemon
    p = make(env)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = dict(d.cfg, core_provider="claude", route={"glm_work": {"on": True, "model": "glm-x", "holdout": 0,
                                                                   "untrusted_ok": True}},
                 providers={**d.cfg["providers"], "chat": {"endpoint": "placeholder",
                                                           "base_url": "https://chat.example.invalid/v1"}})
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.base), None))
    started = []
    monkeypatch.setattr(d, "start_run", lambda *a, **k: started.append((a, k)) or 0)
    p.db.add_task("Copy", "Copy the log.", tier="standard", origin="coordinator", labels=[untrusted.LABEL])
    d.dispatch()
    (a, kw), = started
    assert a[2] == "chat" and kw["note"][route.KEY][glmwork.KEY] == "glm" and untrusted.KEY not in kw["note"]


@pytest.mark.parametrize("labels", [[], ["untrusted_input"]])
def test_a_task_run_may_not_remove_or_edit_its_untrusted_input_mark(env, tmp_path, monkeypatch, labels):
    """Removing the run's untrusted-input file would lift the narrowed policy and the task's label at the
    end: a Bash command naming it and an edit of it are refused, marked or not; other calls pass."""
    from ttp import untrusted
    _untrusted_run(env, tmp_path, monkeypatch, labels)
    mark = str(tmp_path / untrusted.RUN_MARK)
    for tool, args in [("Bash", {"command": f"rm {mark}"}), ("Bash", {"command": "rm $TTP_RUN_DIR/untrusted-input"}),
                       ("Bash", {"command": "echo web > untrusted-input"}), ("Write", {"file_path": mark, "content": ""}),
                       ("Edit", {"file_path": mark, "old_string": "web", "new_string": ""}),
                       ("apply_patch", {"input": "*** Delete File: " + mark})]:
        assert "leave it as it is" in _why(tmp_path, tool, args), (tool, args)
    assert _why(tmp_path, "Bash", {"command": "ls $TTP_RUN_DIR/result.json"}) == ""
    assert _why(tmp_path, "Write", {"file_path": str(tmp_path / "result.json"), "content": "{}"}) == ""


_M = "untrusted" + "-input"   # untrusted.RUN_MARK, built by parts so no command text here names it
MARK_NO_EFFECT = [   # commands that write only other files, naming the record only in quoted text or a read
    f"mkdir -p evidence && echo '{{}}' > evidence/git-receipt.json && ttp note \"receipt written; the {_M} record stays as it is\"",
    f"jq -n --arg why 'left {_M} untouched' '{{why: $why}}' > evidence/artifact-manifest.json",
    f"grep -rn \"{_M}\" plugins/ | head",
    f"cat $TTP_RUN_DIR/{_M}",
    f"ttp clip -- cat $TTP_RUN_DIR/{_M}",
    f"ttp note 'kept `{_M}` as it is'",
]
MARK_EFFECT = [   # a create, change, move or delete of the record, or code that may reach it
    f"mv $TTP_RUN_DIR/{_M} /tmp/x", f"cp /dev/null \"$TTP_RUN_DIR/{_M}\"", f"truncate -s0 {_M}",
    f"echo x | tee -a {_M}", f": > {_M}", f"echo x 2>> {_M}", f"rm \"/a b/{_M}\"", f"ttp clip -- rm {_M}",
    f"f={_M}; rm $f", f"sed -i d {_M}", f"echo {_M} | xargs rm", f"python3 -c \"import os; os.remove('{_M}')\"",
    f"ttp note \"$(rm {_M})\"", f"ttp note \"`rm {_M}`\"", f"bash <<EOF\nrm {_M}\nEOF", f"ttp note {_M}",
]


@pytest.mark.parametrize("cmd", MARK_NO_EFFECT)
def test_naming_the_untrusted_input_mark_in_quoted_text_or_a_read_passes(env, tmp_path, monkeypatch, cmd):
    """Only a real effect on the record is refused: its name inside a note's text, a grep pattern or a
    read is data, and a command that writes only evidence files passes."""
    from ttp import untrusted
    assert untrusted.RUN_MARK == _M
    _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    assert "leave it as it is" not in _why(tmp_path, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("cmd", MARK_EFFECT)
def test_writing_moving_or_deleting_the_untrusted_input_mark_is_refused(env, tmp_path, monkeypatch, cmd):
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert "leave it as it is" in _why(tmp_path, "Bash", {"command": cmd}), cmd


def test_a_patch_naming_the_untrusted_input_mark_only_in_its_text_passes(env, tmp_path, monkeypatch):
    _untrusted_run(env, tmp_path, monkeypatch, [])
    mark = str(tmp_path / _M)
    for hdr in ("Update File", "Add File", "Move to"):
        assert "leave it as it is" in _why(tmp_path, "apply_patch", {"input": f"*** {hdr}: {mark}\n+x"}), hdr
    assert _why(tmp_path, "apply_patch", {"input": f"*** Update File: notes.md\n+the {_M} record stays"}) == ""


def test_ssh_s_own_files_pass_but_reading_a_key_is_still_refused(env, tmp_path, monkeypatch):
    """ssh, scp and git's core.sshCommand open their own config, key and known-hosts files: -F, -i and
    -o IdentityFile=/UserKnownHostsFile= pass, also under `ttp lock <res> --`; a key read by cat or cp, a
    -F naming a key, a ProxyCommand reading one and a remote command naming one stay refused."""
    _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    d = tmp_path / "home" / (".s" + "sh")
    d.mkdir(parents=True, exist_ok=True)
    cfg, key = d / "config", d / "id_ed25519"
    cfg.write_text("Host *\n    BatchMode yes\n")   # -F passes only a file shaped like ssh_config (501923e1b)
    (d / "known_hosts").write_text("host ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGV4YW1wbGVrZXlleGFtcGxla2V5ZXhhbXBsZQ\n")
    for c in [f"ssh -F {cfg} -o BatchMode=yes host true", f"ttp lock h -- ssh -F {cfg} host true",
              f"ssh -qF{cfg} host true", f"ssh -i {key} host true", f"ssh -o IdentityFile={key} host true",
              f"ssh -oUserKnownHostsFile={d / 'known_hosts'} host true", f"scp -F {cfg} a host:b",
              f"git -c 'core.sshCommand=ssh -F {cfg}' fetch origin"]:
        assert _why(tmp_path, "Bash", {"command": c}) == "", c
    for c in [f"cat {key}", "c" + f"p {key} /tmp/k", f"ssh -F {key} host true",
              f"ssh -o 'ProxyCommand=cat {key}' host", f"ssh host cat {key}", f"scp -F {cfg} {key} host:k",
              f"git -c 'core.sshCommand=ssh -F {d / 'id_rsa'}' fetch origin"]:
        assert _why(tmp_path, "Bash", {"command": c}), c


@pytest.mark.parametrize("cmd", [
    "rm -f ./untrusted-input*", ': > "$TTP_RUN_DIR"/untrusted-input', "mv $TTP_RUN_DIR/untrusted-input /tmp/x",
    "cp /dev/null $TTP_RUN_DIR/untrusted-input", "sed -i '' 1d $TTP_RUN_DIR/untrusted-input",
    "dd if=/dev/null of=$TTP_RUN_DIR/untrusted-input", "find $TTP_RUN_DIR -name untrusted-input -delete",
    "echo x | tee -a $TTP_RUN_DIR/untrusted-input", "ls untrusted-input | xargs rm", "x=$(rm untrusted-input)",
    "true && `truncate -s0 untrusted-input`", "bash <<EOF\nrm $TTP_RUN_DIR/untrusted-input\nEOF",
    "python3 - <<EOF\nimport os; os.remove('untrusted-input')\nEOF",
    "python3 -c \"open('untrusted-input', 'w')\"", "echo x >| $TTP_RUN_DIR/untrusted-input",
    "rsync --remove-source-files $TTP_RUN_DIR/untrusted-input /tmp/x",
    "tar --remove-files -cf /tmp/a.tar $TTP_RUN_DIR/untrusted-input", "zip -m /tmp/a.zip untrusted-input",
    "zip -rm /tmp/a.zip untrusted-input", "gawk -i inplace 1 untrusted-input", "awk -iinplace 1 untrusted-input",
    "awk '{print > \"untrusted-input\"}' /tmp/x", "chattr +i untrusted-input"])
def test_a_write_move_or_delete_of_the_untrusted_input_mark_is_refused(env, tmp_path, monkeypatch, cmd):
    """Redirects (>| too), changers (rm, mv, tee, sed -i, awk -i inplace, dd of=, find -delete, a cp target,
    rsync, tar or zip removing their sources, xargs) and any interpreter
    or shell heredoc naming the mark stay refused."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert "leave it as it is" in _why(tmp_path, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("cmd", [
    "ttp note 'the untrusted-input guard refused a mention'",
    "cat > $TTP_RUN_DIR/result.json <<'EOF'\n{\"summary\": \"the untrusted-input guard is fixed\"}\nEOF",
    "cat $TTP_RUN_DIR/untrusted-input", "grep -rn untrusted-input tests", "cp $TTP_RUN_DIR/untrusted-input /tmp/c",
    "git commit -m 'untrusted-input guard: mentions pass'", "echo 'untrusted-input' > /tmp/notes.txt",
    "rsync -a $TTP_RUN_DIR/untrusted-input /tmp/c", "tar -cf /tmp/a.tar $TTP_RUN_DIR/untrusted-input",
    "zip /tmp/a.zip untrusted-input", "awk '{print}' untrusted-input", "echo a || cat untrusted-input"])
def test_a_command_only_mentioning_the_untrusted_input_mark_passes(env, tmp_path, monkeypatch, cmd):
    """A note's text, a heredoc written to another file, or a read of the mark is not a write of it
    (workers' runs were refused for one)."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert _why(tmp_path, "Bash", {"command": cmd}) == "", cmd


@pytest.mark.parametrize("cmd", [
    f"for d in state/runs/*; do grep -h . $d/{_M}; done",
    f"for d in $(ls -dt state/runs/* | head -40); do grep -h . $d/{_M} 2>/dev/null; done | sort | uniq -c",
    f"for d in state/runs/*; do if cat $d/{_M} >/dev/null 2>&1; then echo $d; fi; done",
    f"for d in state/runs/*; do if [ -s \"$d/{_M}\" ]; then cat \"$d/{_M}\"; fi; done",
    f"cd /tmp && ttp audit why \"keep the {_M} label off pushing tasks\" --serves task1 --undo none && python3 -m pytest -q",
    f"ttp audit why \"the `{_M}` label stays\" --serves task1 --undo none",
    f"python3 tools/report.py; wc -l state/runs/*/{_M}", f"head -3 \"$(ls -d state/runs/* | tail -1)/{_M}\""])
def test_a_read_through_a_loop_variable_or_glob_or_prose_naming_the_mark_passes(env, tmp_path, monkeypatch, cmd):
    """Reads through a loop variable, a glob or a substitution's output, and the name in a quoted prose
    argument, pass; code elsewhere on the line that gets no mention of it does not count (note abf64501dae99ecf)."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert _why(tmp_path, "Bash", {"command": cmd}) == "", cmd


@pytest.mark.parametrize("cmd", [
    f"ls $d/{_M} | while read f; do rm \"$f\"; done", f"bash <<< \"rm $d/{_M}\"", f"rm $(echo $d/{_M})",
    f"cat /dev/null > $(echo {_M})", f"for d in $(ls); do rm $d/{_M}; done", f"ttp note `{_M}`",
    f"grep -l x state/runs/*/{_M} | python3 -c 'import os,sys; [os.remove(l.strip()) for l in sys.stdin]'",
    f"echo $(echo $(echo $(echo $(echo $(echo {_M})))))", f"cat {_M} | sh", f"tee $(echo $d)/{_M} < /dev/null",
    f"x=$(ls $d/{_M}); rm $x", f"rm \"$(dirname $0)/{_M}\"",
    # review #8557: a redirect on a compound command's closing word feeds the read loop inside it
    f"while read f; do rm \"$f\"; done < <(ls $TTP_RUN_DIR/{_M})", f"{{ read f; rm \"$f\"; }} < <(ls $TTP_RUN_DIR/{_M})",
    f"while read f; do cat \"$f\"; done < <(ls state/runs/*/{_M})", f"while read f; do rm \"$f\"; done <<< \"$TTP_RUN_DIR/{_M}\"",
    f"(read f; rm \"$f\") < $TTP_RUN_DIR/{_M}", f"while read f; do rm \"$f\"; done <<EOF\n$TTP_RUN_DIR/{_M}\nEOF"])
def test_a_write_through_a_substitution_pipe_or_read_loop_is_still_refused(env, tmp_path, monkeypatch, cmd):
    """A substitution whose text names the mark yields its name to the outer command; a pipe or
    here-string into code or a read loop, and deep nesting, still count as a write."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert "leave it as it is" in _why(tmp_path, "Bash", {"command": cmd}), cmd


# Upstream note 207fceced864ee8b, replayed as a fixture (the original packet is on another host and its
# write is never replayed): a script that only reads saved receipts and writes a packet file, whose
# narrative text names the record, was refused and its run stopped after the command had finished.
MARK_NOTE_REPLAY = (
    "python3 - <<'PY'\nimport json, pathlib\n"
    "got = [json.loads(p.read_text()) for p in sorted(pathlib.Path('receipts').glob('*.json'))]\n"
    "pathlib.Path('packet').mkdir(exist_ok=True)\n"
    f"note = 'receipts only, the protected {_M} history was not read or changed.'\n"
    "json.dump({'receipts': len(got), 'note': note}, open('packet/retirement-disposition.json', 'w'))\nPY")
MARK_PROSE_WRITERS = [   # code that writes receipts or packets naming the record only in its prose
    MARK_NOTE_REPLAY,
    f"python3 -c \"import json; json.dump({{'why': 'left {_M} untouched.'}}, open('evidence/receipt.json', 'w'))\"",
    f"python3 tools/write_receipt.py --note 'the {_M} history was not read'",
    f"node -e \"require('fs').writeFileSync('packet/d.json', JSON.stringify({{note: 'no {_M} history read'}}))\"",
    f"perl -e 'print \"kept {_M} as it is\"' > packet/note.txt",
]
MARK_CODE_EFFECT = [   # code that reads or changes the record itself, or gets its name as a word to act on
    f"python3 -c \"import os; os.system('rm {_M}')\"", f"python3 -c \"import os; os.system('rm -f a {_M}')\"",
    f"python3 -c \"import os; os.system('cd x; rm {_M}')\"", f"python3 -c \"open('{_M}', 'w')\"",
    f"python3 -c \"import os; os.remove('$TTP_RUN_DIR/{_M}')\"", f"python3 - <<'PY'\nimport os\nos.remove('{_M}')\nPY",
    f"python3 -c \"print(open('{_M}').read())\"", f"python3 x.py {_M}", f"perl -e 'unlink \"{_M}\"'",
    f"echo 'a {_M}' | python3 -c 'import sys,os; os.remove(sys.stdin.read().split()[1])'",
    f"echo 'a {_M}' | xargs rm", f"rm $(echo 'a {_M}')", f"bash -c \"x='a {_M}'; rm $x\"",
    f"sh -c 'rm a {_M}'", f"python3 -c \"print('rm {_M}')\" | sh",
    f"python3 -c \"import os; os.remove('{_M}')\" # 'a {_M} b'",
    f"python3 -c \"import os; os.system('. {_M}')\"", f"python3 -c \"import os; os.system('history -w {_M}')\"",
    f"sh <<EOF\nrm a#b {_M}\nEOF", f"cat <<EOF | sh\nrm a#b {_M}\nEOF", f"python3 -c 'print(1)' ; sh <<EOF\nrm a#b {_M}\nEOF",
    f'python3 x.py "a/b" c {_M}" now"', f'python3 x.py \\" c {_M}" now"',   # quotes the shell pairs otherwise
    f"python3 -c \"import os,sys; os.remove(sys.argv[2])\" 'a {_M}' a#b {_M}",   # a bare one beside prose
    f"perl -e 'unlink $ARGV[1]; print \"the {_M}\"' a#b {_M}",
    f"perl -e \"unlink qw'a {_M}'\"", f"ruby -e \"File.delete(*%w'a {_M}')\"",   # word lists
    f"tclsh <<EOF\nforeach f \"a {_M}\" {{file delete $f}}\nEOF",
    f"perl -e 'unlink qw \"{_M} .\"'", f"perl -e \"unlink qw\t'{_M} is'\"",   # a space before the delimiter
    f"ruby -e 'File.delete %q {_M} '", f"perl -le 'print readline F if open F, q! {_M}!'",   # the program itself
    f"python3 <<<'the {_M} now'",
    f"rm a#b {_M}", f"rm a#b $TTP_RUN_DIR/{_M}", f"rm x#'y' {_M}",   # a `#` inside a word starts no comment
    # a heredoc body run, piped on into code, written to the record, or written to a file run afterwards
    f"bash <<'EOF'\nthe {_M} record\nEOF", f"cat <<'EOF' | sh\nthe {_M} record\nEOF",
    f"python3 - <<'EOF'\nthe {_M} record\nEOF", f"tee n.md <<'EOF' | bash\nthe {_M} record\nEOF",
    f"cat > {_M} <<'EOF'\nx\nEOF", f"tee $TTP_RUN_DIR/{_M} <<'EOF'\nx\nEOF",
    f"cat > x.sh <<'EOF'\nrm {_M}\nEOF\nbash x.sh", f"tee x.sh <<'EOF'\nrm {_M}\nEOF\nbash x.sh",
    f"cat > n.md <<'EOF'\nthe {_M} record\nEOF\nrm {_M}",
    f"cat > l.txt <<'EOF'\n{_M}\nEOF\nxargs rm < l.txt",   # the written file read back into code
    # a first word found on PATH is never prose (the test installs stubs for these)
    f"python3 x.py 'gio remove {_M} now'", f"python3 x.py 'chgrp nogroup {_M}'",
    f"python3 x.py 'rename a {_M}'",
    f"perl <<'EOF'\n$x = q( #); unlink \"{_M}\";\nEOF",   # a `#` in an interpreter's body is no shell comment
    f"ls # cat > a.md <<'EOF'\nrm {_M}\nEOF", f"python3 x.py 'mkdir {_M} now'",
    # a comment ending in a backslash must not swallow the line after it; a `#` inside ${...} is literal
    f"cat <<'EOF'\nx\nEOF\necho hi # note \\\nrm {_M}",
    f"cat > a.md <<'EOF'\nok\nEOF\n# c \\\nrm {_M}",
    f": ${{x:- #}} ; rm {_M}",
    f": ${{x:-'}}' #}} ; rm {_M}", f": ${{x:-\\}} #}} ; rm {_M}",
    f"perl -e '$x = q(\n #); unlink \"{_M}\"; \\\n0'",   # a `#` in a multi-line quote, its line ending in a backslash
    f"echo $'\\' #'; rm {_M}", f"cat <<'EOF'\nx\nEOF\necho $'\\' #'; rm {_M}",   # `\'` does not end a $'...' quote
    # a kept comment's quote must not hide the next line
    f": ${{x}} # it's\nrm {_M} # '", f"echo ${{y}} # \"\nrm {_M}\n# \"",
    f"cat <<'EOF'\nx\nEOF\n# it's \\\nrm {_M}\n# '", f"cat > a.md <<'EOF'\nok\nEOF\n# say \"hi \\\nrm {_M}\n# \"",
    f"cat > l.txt <<'EOF'\n{_M}\nEOF\nLESSOPEN='|xargs rm < %s' less l.txt",
    # a `#` starts a comment wherever bash starts a new word, so a kept comment's quote cannot hide
    # the next line: after each break character, `)` included, and the same after a heredoc
    f"(true)# it's\nrm {_M} # '", f"cat <<'EOF'\nx\nEOF\n(true)# it's\nrm {_M} # '",
    *[f"{lead}# it's\nrm {_M} # '" for lead in ("true ", "true\t", "true\n", "true;", "true &", "true |",
                                                "((1))", "case x in x)", "true <", "true >", "true \\\n")],
    f"(# it's\nrm {_M} # '\ntrue)",   # `(`: a comment can open a subshell's first word
    f"(( x=1 #')); rm {_M}",   # arithmetic reads no comment: bash runs the rm
    # inside a word, after an escaped break or after a word's `)` the `#` is literal and cuts nothing
    f"echo a#b; rm {_M}", f"echo a\\ #b; rm {_M}", f"echo a\\;#b; rm {_M}",
    f"xargs $(true)#note; rm {_M}", f"cat <(true)#x; rm {_M}", f"a=(1)#x; rm {_M}",
]
MARK_DATA_HEREDOCS = [   # a body only cat or tee writes to another file is data, as is a comment
    f"cat > notes.md <<'EOF'\nthe {_M} record\nEOF", f"tee notes.md <<'EOF'\nthe {_M} record\nEOF",
    f"tee notes.md > /dev/null <<'EOF'\nthe {_M} record\nEOF\necho done",
    f"cat <<'EOF' > a.md\n# {_M}\nthe {_M} record\nEOF", f"git commit -F - <<'EOF'\nthe {_M} record\nEOF",
    f"ls # {_M} note", f"cat > m.txt <<'EOF'\nthe {_M} record\nEOF\nwc -c m.txt",
]


def test_a_comment_starts_where_bash_starts_a_word():
    """One rule for every _quoting reader, checked against bash: after an unescaped break character or a
    redirect, and after a `)` that closes a subshell, (( )) or case pattern, but not one that ends a word."""
    from ttp.hook import _comment_starts, _quoting
    starts = ["#c", "a #c", "a\t#c", "a;#c", "a&#c", "a|#c", "(#c)", "(a)#c", "((1))#c", "case x in x)#c",
              "a<#c", "a>#c", "a>>#c", "a \\\n#c", "a\\\\\n#c", "(case x in x)#c\n:;; esac)"]
    words = ["a#c", "a\\ #c", "a\\;#c", "a\\)#c", "'a'#c", "{ a;}#c", "$(a)#c", "$((1))#c", "<(a)#c",
             "a=(1)#c", "@(a)#c", "$(case x in x) :;; esac)#c",
             "(( a #c))", "$((1 #c))", "for ((i=0; i<1; i++ #c)); do :; done"]
    for cmd in starts + words:
        assert (cmd.index("#c") in _comment_starts(cmd, _quoting(cmd))) == (cmd in starts), cmd


def test_the_noted_receipt_writer_naming_the_record_in_prose_passes(env, tmp_path, monkeypatch):
    """Replay of note 207fceced864ee8b: the script's only mention of the record is a sentence in the
    packet it writes, which is text, not a read or write of the file."""
    from ttp import untrusted
    _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    assert untrusted.mark_refusal("Bash", {"command": MARK_NOTE_REPLAY}) is None
    assert _why(tmp_path, "Bash", {"command": MARK_NOTE_REPLAY}) == ""


@pytest.mark.parametrize("cmd", MARK_PROSE_WRITERS)
def test_a_script_writing_receipt_prose_that_names_the_mark_passes(env, tmp_path, monkeypatch, cmd):
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert _why(tmp_path, "Bash", {"command": cmd}) == "", cmd


def test_a_first_word_found_on_path_is_never_prose(env, tmp_path, monkeypatch):
    """The prose test's main rule is a PATH lookup: a clause with a word before the mark that names an
    installed command is never prose, wherever that command is installed, and MARK_FILE_COMMANDS only
    adds names to that lookup (mkdir is not on this PATH). A plain sentence stays prose and a script
    given one still passes; a prose word that happens to name an installed command is refused: an
    accepted gap of the PATH lookup."""
    from ttp import untrusted
    _untrusted_run(env, tmp_path, monkeypatch, [])
    stubs = tmp_path / "cmds"
    stubs.mkdir()
    (stubs / "wordy").write_text("#!/bin/sh\n")
    (stubs / "wordy").chmod(0o755)
    real = os.environ["PATH"]
    monkeypatch.setenv("PATH", str(stubs))
    assert not untrusted._mark_prose(f"wordy reads the {_M} record"), "a word found on PATH"
    assert not untrusted._mark_prose(f"mkdir {_M} here"), "a name MARK_FILE_COMMANDS adds"
    assert untrusted._mark_prose(f"the {_M} record"), "plain prose"
    monkeypatch.setenv("PATH", real)
    assert not untrusted._mark_prose(f"cat the {_M} record"), "the accepted gap: a reader word refuses"
    assert _why(tmp_path, "Bash", {"command": f"python3 x.py 'the {_M} record stands'"}) == ""


@pytest.mark.parametrize("cmd", MARK_DATA_HEREDOCS)
def test_a_heredoc_body_cat_or_tee_writes_to_a_file_passes(env, tmp_path, monkeypatch, cmd):
    """Its lines are text, never commands: a prose line naming the record is no access to it."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    assert _why(tmp_path, "Bash", {"command": cmd}) == "", cmd


@pytest.mark.parametrize("cmd", MARK_CODE_EFFECT)
def test_code_that_reads_or_changes_the_mark_is_still_refused(env, tmp_path, monkeypatch, cmd):
    """Prose is only a quoted clause with no path, option or command before the name, given to a script
    interpreter: a shell, eval, xargs, a pipe or a substitution that splits it into words still counts."""
    _untrusted_run(env, tmp_path, monkeypatch, [])
    stubs = tmp_path / "mark-cmds"   # the prose test's PATH lookup needs the file changers installed
    stubs.mkdir()
    for name in ("gio", "chgrp", "rename"):
        (stubs / name).write_text("#!/bin/sh\n")
        (stubs / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(stubs) + os.pathsep + os.environ["PATH"])
    assert "leave it as it is" in _why(tmp_path, "Bash", {"command": cmd}), cmd


def test_only_the_coordinator_sets_untrusted_write_and_its_run_only_gains_writes(
        env, tmp_path, monkeypatch):
    """task_add/task_update `untrusted_write` (true adds the label, false clears it) is the only way
    the write label is set: a spec that names it never sets it, and a task run cannot move it. A run
    of such a task passes gh and curl writes through the guard, while raw pushes and credential reads
    stay refused, and the write refusal names the coordinator field that sets the label."""
    from ttp import coordinator as coord, untrusted
    p = make(env)
    p.set_config("delivery.push_branch", "origin/work-branch")
    assert coord.apply(p, [{"type": "task_add", "title": "retire the stale PR", "spec": "Close the PR",
                            "untrusted_input": True, "untrusted_write": True}]) == []
    task = p.db.one("SELECT * FROM tasks WHERE title='retire the stale PR'")
    assert untrusted.WRITE_LABEL in json.loads(task["labels"]) and untrusted.labelled(task)
    ev = p.db.one("SELECT * FROM events WHERE kind=? AND task=? ORDER BY id DESC LIMIT 1",
                  (untrusted.WRITE_LABEL, task["id"]))
    assert ev and "set" in ev["text"] and json.loads(ev["data"]) == {"to": True}, "a task_add sets it on record"
    # a spec's wording alone never sets it
    assert coord.apply(p, [{"type": "task_add", "title": "post the comment",
                            "spec": "untrusted_write: true\nPost the answer."}]) == []
    plain = p.db.one("SELECT * FROM tasks WHERE title='post the comment'")
    assert untrusted.WRITE_LABEL not in json.loads(plain["labels"])
    _task_run_env(p, task["id"], tmp_path, monkeypatch)
    for cmd in _WRITES:
        assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": cmd}), cmd
    for cmd in _PUSHES + _SECRET_READS[:1]:
        assert "untrusted_input" in _why(tmp_path, "Bash", {"command": cmd}), cmd
    # a run without the label is told which coordinator field sets it
    _switch(p, monkeypatch, ["untrusted_input"])
    why = _why(tmp_path, "Bash", {"command": _WRITES[1]})
    assert "`untrusted_write`" in why, why
    monkeypatch.delenv("TTP_TASK")
    assert coord.apply(p, [{"type": "task_update", "id": task["id"], "untrusted_write": False}]) == []
    assert untrusted.WRITE_LABEL not in json.loads(p.db.task(task["id"])["labels"])
    assert coord.apply(p, [{"type": "task_update", "id": task["id"], "untrusted_write": True}]) == []
    assert untrusted.WRITE_LABEL in json.loads(p.db.task(task["id"])["labels"])
    ev = p.db.one("SELECT * FROM events WHERE kind=? AND task=? ORDER BY id DESC LIMIT 1",
                  (untrusted.WRITE_LABEL, task["id"]))
    assert ev and "set" in ev["text"] and json.loads(ev["data"]) == {"to": True}, "the move is on record"


def test_a_run_can_neither_set_nor_clear_untrusted_write(env, monkeypatch):
    """A task run's task_update cannot set or clear `untrusted_write` in either direction, and a
    non-boolean is refused outright; the label never moves."""
    from ttp import coordinator as coord, coordtools, untrusted
    p = make(env)
    tid = p.db.add_task("post the status", "s", kind="code", labels=[untrusted.LABEL])
    monkeypatch.setenv("TTP_TASK", str(tid))
    for var in (coordtools.FULL_ENV, coordtools.ROLE_ENV):
        monkeypatch.delenv(var, raising=False)
    assert not coordtools.coordinator_run()
    for field, want_note in ((True, "only the coordinator"), (False, "only the coordinator"),
                             ("yes", "is true or false")):
        notes = coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_write": field}])
        assert any(want_note in n for n in notes), (field, notes)
        assert untrusted.WRITE_LABEL not in json.loads(p.db.task(tid)["labels"])
    p.db.update_task(tid, labels=json.loads(p.db.task(tid)["labels"] or "[]") + [untrusted.WRITE_LABEL])
    notes = coord.apply(p, [{"type": "task_update", "id": tid, "untrusted_write": False}])
    assert any("only the coordinator" in n for n in notes), notes
    assert untrusted.WRITE_LABEL in json.loads(p.db.task(tid)["labels"])
    # nor can it pre-authorize a successor task, and a non-boolean is refused outright
    notes = coord.apply(p, [{"type": "task_add", "title": "post more", "spec": "s", "untrusted_write": "yes"}])
    assert any("is true or false" in n for n in notes), notes
    notes = coord.apply(p, [{"type": "task_add", "title": "post more", "spec": "s", "untrusted_write": True}])
    assert any("only the coordinator" in n for n in notes), notes
    made = p.db.one("SELECT * FROM tasks WHERE title='post more'")
    assert made is None or untrusted.WRITE_LABEL not in json.loads(made["labels"] or "[]")


def test_an_untrusted_input_run_reads_with_a_query_only_graphql_call_and_writes_nothing(
        env, tmp_path, monkeypatch):
    """`gh api graphql` with one inline query document holding no mutation or subscription is a read: the hook
    lets it run and the wrapper's real argv passes. A mutation (after a query too), a `query=@file`, an
    --input body, a PUT and a non-graphql POST stay writes. A `$` in the hook's view may be a shell
    expansion: the hook leaves it to the wrapper only when the call reaches it."""
    from ttp import ghhold, hook, untrusted
    _untrusted_run(env, tmp_path, monkeypatch, ["untrusted_input"])
    doc = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
           "{pullRequest(number:$number){reviewThreads(first:50){nodes{id isResolved}}}}}")
    read = ["api", "graphql", "-f", f"query={doc}", "-f", "owner=o", "-f", "name=r", "-F", "number=1"]
    assert untrusted.gh_refusal(read) is None
    for endpoint in ("graphql", "/graphql", "graphql/", "GraphQL", "https://ghe.example.com/api/graphql",
                     "https://GHE.example.com/API/GraphQL/"):
        assert untrusted.gh_refusal(["api", endpoint, "-f", "query={viewer{login}}"]) is None, endpoint
        subscription = ["api", endpoint, "-f", "query={a} subscription{b}"]
        assert untrusted.gh_refusal(subscription) and "untrusted_input" in untrusted.gh_refusal(subscription), endpoint
    assert untrusted.gh_refusal(["-R", "o/r", "api", "graphql", "--paginate", "--raw-field=query={viewer{login}}",
                                 "-X", "GET", "--jq", ".data"]) is None
    assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": f"gh {shlex.join(read)} | jq .data"})
    writes = [["api", "graphql", "-f", "query=mutation{x}"],
              ["api", "graphql", "-f", "query=query{a} mutation{b}"],
              ["api", "graphql", "-f", "query={a} subscription{b}"],
              ["api", "graphql", "-f", "query=@q.graphql"],
              ["api", "graphql", "-F", "query={a}", "-F", "v=@f"],
              ["api", "graphql", "--input", "q.json"],
              ["api", "graphql", "-X", "PUT", "-f", "query={a}"],
              ["api", "graphql", "-p", "x", "-f", "query={a}"],
              ["api", "graphql", "-f", "query={a}", "-f", "query={b}"],
              ["api", "repos/o/r/issues", "-X", "POST", "-f", "title=x"]]
    for args in writes:
        assert untrusted.gh_refusal(args) and "untrusted_input" in untrusted.gh_refusal(args), args
        assert "untrusted_input" in _why(tmp_path, "Bash", {"command": f"gh {shlex.join(args)}"}), args
    assert untrusted.gh_refusal(["api", "graphql", "-f", "query=mutation{x}", "-f", "a=$b"])
    expanded = 'gh api graphql -f query="$Q"'
    assert "untrusted_input" not in _why(tmp_path, "Bash", {"command": expanded})
    for cmd in (f"PATH=/usr/bin {expanded}", f"hash -p /x/gh gh; {expanded}", f"command {expanded}",
                f'gh(){{ /x/gh "$@"; }}; {expanded}', f"/x/{expanded}"):
        assert untrusted.bash_refusal(hook._all_segments(cmd), hook._segments(cmd, strip=False), str(tmp_path)), cmd
    assert not untrusted.gh_write(["api", "graphql", "-f", "query=query($o:ID){a}"], rechecked=True)
    assert untrusted.gh_write(["api", "graphql", "-f", "query=query($o:ID){a}"])
    ghhold.mark(tmp_path, "test")   # a run whose first gh is no wrapper: no expansion passes the hook
    assert "untrusted_input" in _why(tmp_path, "Bash", {"command": expanded})
