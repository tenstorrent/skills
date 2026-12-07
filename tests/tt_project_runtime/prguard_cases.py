# Worker gh guard tests (prguard.py: drafts, ready and reviewers over gh api) of tests/test_tt_project_runtime.py,
# which runs this file in its own namespace (see _include_cases there): helpers, fixtures and imports come
# from that file, and pytest collects these tests under its name. Add new gh guard route tests here.
from __future__ import annotations

_READY = 'query=mutation{markPullRequestReadyForReview(input:{pullRequestId:"PR_kwDOabc123"}){clientMutationId}}'
_CREATE = 'query=mutation{createPullRequest(input:{repositoryId:"R_1",title:"t"%s}){clientMutationId}}'
_REVIEW = 'query=mutation{requestReviews(input:{pullRequestId:"PR_kwDOabc123",userIds:["U_1"]}){clientMutationId}}'


def _approve_7(p):
    from ttp import prguard
    p.db.set_kv(prguard.APPROVALS_KEY, {"acme/widgets#7": {"answer": 1, "head": HEAD, "spent": None}})
    _heads_seen(p, "acme/widgets#7")


_GHE_GRAPHQL = ("https://ghe.example.com/api/graphql", "https://GHE.example.com/API/GraphQL/")


def test_every_graphql_endpoint_spelling_gets_the_shared_write_decision():
    from ttp import aitag, credguard, ghqueue, hook, prbabysit, prbody, prguard
    cfg = {"pr_babysit": {"no_post_prs": ["acme/widgets#7"]}}
    for endpoint in ("graphql", "/graphql", "graphql/", "GraphQL", *_GHE_GRAPHQL):
        assert prbody.is_graphql(endpoint), endpoint
        command = ["gh", "api", "-X", "GET", endpoint, "-f", "query=mutation{x}"]
        assert hook._gh_write(command), endpoint
        assert not hook._gh_write(["gh", "api", endpoint, "-f", "query=query{viewer{login}}"]), endpoint
        assert "GET reads only" in ghqueue.allowed(["api", "-X", "GET", endpoint, "-f", "query=query{viewer{login}}"]), endpoint
        assert credguard.ref_write(endpoint, "GET", "mutation{createRef}"), endpoint
        post = 'query=mutation{addComment(input:{subjectId:"I_1",body:"hi"}){clientMutationId}}'
        assert aitag._api_problem([endpoint, "-f", post], aitag.DEFAULT, None, None), endpoint
        why = prbabysit.guard(["api", endpoint, "-f", "query=mutation{addComment}"], "/nonexistent/gh", None, cfg)
        assert why and "no_post_prs" in why, (endpoint, why)
    # A host-stripped GHE endpoint keeps its api/ prefix: is_graphql reads it, no caller needs a rewrite.
    assert [prguard._api_target([e])[0] for e in _GHE_GRAPHQL] == ["api/graphql", "API/GraphQL/"]


def test_workers_gh_marks_ready_over_every_api_route_only_with_the_users_approval(env, tmp_path, monkeypatch):
    """Each gh api spelling that takes a PR out of draft gets gh pr ready's decision: refused without the
    user's recorded approval, let through once with it."""
    p = make(env)
    gh = _gh_runner(p, tmp_path)
    routes = [("api", "graphql", "-f", _READY), ("api", "/graphql", "-f", _READY), ("api", "graphql/", "-f", _READY),
              ("api", "GraphQL", "-f", _READY), ("api", "https://api.github.com/graphql", "-f", _READY),
              ("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-F", "draft=false"),
              ("api", "-X", "PATCH", "repositories/123/pulls/7", "-F", "draft=false"),
              ("api", "-X", "PATCH", "/repositories/123/pulls/7/", "-F", "draft=false")]
    for args in routes + [("pr", "ready", "7")]:
        rc, err, ran = gh(*args)
        assert rc == 1 and "without the user's recorded approval" in err and ran == [], (args, err)
    for args in routes + [("pr", "ready", "7")]:
        _approve_7(p)
        rc, err, ran = gh(*args)
        assert rc == 0 and ran == [" ".join(args)], (args, err)
        rc, err, ran = gh(*args)   # the approval is spent
        assert rc == 1 and ran == [], args
    # Back to draft needs no approval, like gh pr ready --undo.
    rc, err, ran = gh("api", "/graphql", "-f",
                      'query=mutation{convertPullRequestToDraft(input:{pullRequestId:"PR_kwDOabc123"}){clientMutationId}}')
    assert rc == 0 and ran, err
    # GitHub Enterprise: an absolute URL (gh sends it as-is; GraphQL is at /api/graphql) is the same
    # route, and its PR is looked up on that host.
    monkeypatch.setenv("FAKE_GH_PR_HOST", "ghe.example.com")
    gh = _gh_runner(p, tmp_path)
    ghe = [("api", ep, "-f", _READY) for ep in _GHE_GRAPHQL]
    ghe += [("api", "-X", "PATCH", "https://ghe.example.com/api/v3/repos/acme/widgets/pulls/7", "-F", "draft=false")]
    for args in ghe:
        rc, err, ran = gh(*args)
        assert rc == 1 and "without the user's recorded approval" in err and ran == [], (args, err)
        _approve_7(p)
        rc, err, ran = gh(*args)
        assert rc == 0 and ran == [" ".join(args)], (args, err)


def test_workers_gh_opens_drafts_only_over_every_api_route(env, tmp_path):
    """Like gh pr create without --draft, a create without the draft flag is refused on every route,
    approval or not; with it, it runs."""
    p = make(env)
    gh = _gh_runner(p, tmp_path)
    _approve_7(p)
    for ep in ("graphql", "/graphql", "graphql/", "GRAPHQL", *_GHE_GRAPHQL):
        rc, err, ran = gh("api", ep, "-f", _CREATE % "")
        assert rc == 1 and "drafts only" in err and ran == [], (ep, err)
        rc, err, ran = gh("api", ep, "-f", _CREATE % ",draft:true")
        assert rc == 0 and ran, (ep, err)
    for ep in ("repos/acme/widgets/pulls", "repositories/123/pulls", "/repositories/123/pulls/",
               "https://ghe.example.com/api/v3/repos/acme/widgets/pulls"):
        rc, err, ran = gh("api", ep, "-f", "title=t", "-f", "head=x", "-f", "base=main")
        assert rc == 1 and "drafts only" in err and ran == [], (ep, err)
        rc, err, ran = gh("api", ep, "-F", "draft=true", "-f", "title=t")
        assert rc == 0 and ran, (ep, err)
    rc, err, ran = gh("pr", "create", "-t", "t", "-b", "b")
    assert rc == 1 and "refused" in err and ran == [], err


def test_workers_gh_never_requests_human_reviewers_over_any_api_route(env, tmp_path):
    p = make(env)
    gh = _gh_runner(p, tmp_path)
    _approve_7(p)   # an approval to leave draft is not one to request reviews
    refused = [("api", ep, "-f", _REVIEW) for ep in ("graphql", "/graphql", "graphql/", "GraphQL", *_GHE_GRAPHQL)]
    refused += [("api", "repositories/123/pulls/7/requested_reviewers", "-f", "reviewers[]=someone"),
                ("api", "-X", "POST", "/repositories/123/pulls/7/requested_reviewers/", "-f", "team_reviewers[]=core"),
                ("api", "/graphql", "-f", _REVIEW.replace("requestReviews", "requestReviewsByLogin"))]
    for args in refused:
        rc, err, ran = gh(*args)
        assert rc == 1 and "never request human reviewers" in err and ran == [], (args, err)
    allowed = [("api", "repositories/123/pulls/7/requested_reviewers", "-f",
                "reviewers[]=copilot-pull-request-reviewer[bot]"),
               ("api", "-X", "DELETE", "repositories/123/pulls/7/requested_reviewers", "-f", "reviewers[]=someone"),
               ("api", "repositories/123/pulls/7/requested_reviewers")]
    for args in allowed:
        rc, err, ran = gh(*args)
        assert rc == 0 and ran == [" ".join(args)], (args, err)


# --- the project's gh pre-hooks (bin/gh.d) ---------------------------------------------------------

def _gh_hook(p, name, body, mode=0o755):
    d = p.harness / "bin" / "gh.d"
    d.mkdir(exist_ok=True)
    (d / name).write_text(body)
    (d / name).chmod(mode)
    return d / name


def _gh_main(p, tmp_path, args, data=b"", fake=None, timeout_s=None, stdin=None):
    """bin/gh's prguard.main run in a child with `data` on stdin, its real gh `fake` (default FAKE_GH)."""
    from ttp import prguard
    if fake is None:
        _gh_runner(p, tmp_path)
        fake = tmp_path / "realbin"
    code = ("import sys; from ttp import prguard; "
            + (f"prguard.HOOK_TIMEOUT_S = {timeout_s}; " if timeout_s else "")
            + f"sys.exit(prguard.main(['gh', *{list(args)!r}], sys.argv[1]))")
    env = {**os.environ, "PATH": f"{p.harness / 'bin'}:{fake}:{os.environ['PATH']}", "TTP_PROJECT": str(p.base),
           "FAKE_GH_LOG": str(tmp_path / "gh.log")}
    env.pop("TTP_RUN_DIR", None)
    kw = {"stdin": stdin} if stdin is not None else {"input": data}
    return subprocess.run([sys.executable, "-c", code, str(p.harness / "bin")], capture_output=True, timeout=60,
                          env=env, cwd=str(pathlib.Path(prguard.__file__).parents[1]), **kw)


def test_gh_pre_hooks_can_only_refuse_and_the_draft_guard_still_runs_after_them(env, tmp_path):
    p = make(env)
    readme = p.harness / "bin" / "gh.d" / "README.md"
    assert readme.is_file() and "can only refuse" in readme.read_text()   # a fresh project gets the contract
    gh = _gh_runner(p, tmp_path)
    seen = tmp_path / "hook.log"
    _gh_hook(p, "10-public-text", f'#!/bin/sh\necho "$@" >> {seen}\n'
             'case "$*" in *secret*) echo "public text names a secret" >&2; exit 3;; esac\n')
    _gh_hook(p, "20-off", "#!/bin/sh\nexit 1\n", mode=0o644)      # not executable: skipped
    _gh_hook(p, ".30-hidden", "#!/bin/sh\nexit 1\n")               # hidden: skipped
    rc, err, ran = gh("pr", "comment", "7", "-b", "a secret [authored by AI]")
    assert rc == 1 and ran == [] and "public text names a secret" in err and "gh.d/10-public-text (exit 3)" in err, err
    rc, err, ran = gh("pr", "comment", "7", "-b", "fine [authored by AI]")
    assert rc == 0 and ran == ["pr comment 7 -b fine [authored by AI]"], err
    # A passing hook grants nothing: the draft guard still refuses an unapproved ready.
    rc, err, ran = gh("pr", "ready", "7")
    assert rc == 1 and ran == [] and "without the user's recorded approval" in err, err
    assert seen.read_text().splitlines() == ["pr comment 7 -b a secret [authored by AI]",
                                             "pr comment 7 -b fine [authored by AI]", "pr ready 7"]
    # A hook that cannot start refuses, naming it.
    broken = _gh_hook(p, "40-broken", "#!/nonexistent/interpreter\n")
    rc, err, ran = gh("pr", "list")
    assert rc == 1 and ran == [] and "gh.d/40-broken could not run" in err, err
    broken.unlink()
    rc, err, ran = gh("pr", "list")
    assert rc == 0 and ran == ["pr list"], err


def test_gh_pre_hooks_and_gh_get_the_same_stdin_and_a_slow_hook_or_stdin_refuses(env, tmp_path):
    p = make(env)
    fake = tmp_path / "stdinbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!{sys.executable}\nimport sys\n"
                             f"open({str(tmp_path / 'gh.stdin')!r}, 'wb').write(sys.stdin.buffer.read())\n")
    (fake / "gh").chmod(0o755)
    for n in ("10-a", "20-b"):
        _gh_hook(p, n, f"#!/bin/sh\ncat > {tmp_path / n}.stdin\n")
    data = bytes(range(256)) * 600 + "Type: fix [authored by AI]\n".encode()   # over one read, not UTF-8
    r = _gh_main(p, tmp_path, ["issue", "comment", "7", "--body-file", "-"], data, fake=fake)
    assert r.returncode == 0, r.stderr
    assert [(tmp_path / f).read_bytes() for f in ("10-a.stdin", "20-b.stdin", "gh.stdin")] == [data] * 3
    text = "Type: docs\nbody\n"                                       # stdin the draft guard reads too
    r = _gh_main(p, tmp_path, ["pr", "create", "--draft", "-t", "t", "--body-file", "-"], text.encode(), fake=fake)
    assert r.returncode == 0, r.stderr
    assert [(tmp_path / f).read_text() for f in ("10-a.stdin", "20-b.stdin", "gh.stdin")] == [text] * 3
    # A hook past its timeout refuses, and the real gh never runs.
    (tmp_path / "gh.stdin").unlink()
    _gh_hook(p, "30-slow", "#!/bin/sh\nsleep 30\n")
    t0 = time.monotonic()
    r = _gh_main(p, tmp_path, ["pr", "list"], fake=fake, timeout_s=1)
    assert r.returncode == 1 and b"gh.d/30-slow ran past 1 s" in r.stderr and time.monotonic() - t0 < 20, r.stderr
    assert not (tmp_path / "gh.stdin").exists()
    (p.harness / "bin" / "gh.d" / "30-slow").unlink()
    # A stdin gh reads that never ends refuses instead of hanging.
    rd, wr = os.pipe()
    try:
        r = _gh_main(p, tmp_path, ["issue", "comment", "7", "--body-file", "-"], fake=fake, timeout_s=1, stdin=rd)
    finally:
        os.close(rd)
        os.close(wr)
    assert r.returncode == 1 and b"stdin did not end within 1 s" in r.stderr and not (tmp_path / "gh.stdin").exists()


def test_gh_needs_stdin_only_for_the_forms_that_read_it():
    from ttp.prguard import needs_stdin
    reads = [["api", "x", "--input", "-"], ["api", "x", "--input=-"], ["api", "x", "-F", "b=@-"], ["api", "x", "-Fb=@-"],
             ["api", "x", "-F=b=@-"], ["api", "x", "--field", "b=@-"], ["api", "x", "--field=b=@-"],
             ["pr", "create", "--body-file", "-"], ["pr", "edit", "7", "--body-file=-"], ["pr", "comment", "7", "-F", "-"],
             ["issue", "comment", "7", "-F-"], ["pr", "review", "7", "-F=-"], ["release", "create", "v1", "--notes-file", "-"],
             ["gist", "create"], ["secret", "set", "X"], ["variable", "set", "X"], ["auth", "login", "--with-token"],
             ["auth", "git-credential", "get"], ["auth", "git-credential", "store"], ["auth", "git-credential", "erase"],
             ["ssh-key", "add", "-"], ["alias", "import", "-"], ["some-extension", "x"],
             ["pr", "comment", "7", "--body-file", "/dev/stdin"], ["pr", "edit", "7", "--body-file=/dev/fd/0"],
             ["release", "create", "v1", "--notes-file", "/dev/stdin"], ["pr", "comment", "7", "-F", "/dev/stdin"],
             ["issue", "comment", "7", "-F/proc/self/fd/0"], ["api", "x", "--input", "/dev/stdin"],
             ["api", "x", "--input=/proc/self/fd/0"], ["api", "x", "-F", "b=@/dev/stdin"],
             ["api", "x", "--field", "b=@/proc/self/fd/0"], ["api", "x", "-F=b=@/dev/fd/0"],
             ["ssh-key", "add", "/dev/stdin"], ["gist", "view", "/dev/fd/0"], ["codespace", "ssh", "-c", "c", "cat"]]
    quiet = [["api", "repos/<owner>/<repo>/commits?sha=main&per_page=1", "--jq", ".[0].sha"],
             ["api", "x", "-f", "b=@-"], ["api", "x", "--raw-field", "b=@-"], ["api", "x", "-F", "b=@file"],
             ["api", "x", "--input", "body.json"], ["api", "x", "--input=-x"], ["pr", "create", "--body-file", "b.md"],
             ["pr", "list"], ["pr", "view", "7", "--json", "body"], ["--version"], [],
             ["api", "x", "-f", "b=@/dev/stdin"], ["api", "x", "-F", "b=/dev/stdin"], ["api", "x", "-F", "b=-"],
             ["pr", "create", "--body-file", "/dev/stdinx"], ["codespace", "list"]]
    assert [a for a in reads if not needs_stdin(a)] == [] and [a for a in quiet if needs_stdin(a)] == []


_STDIN_STATE_GH = """#!{python}
import os, select, sys
r = select.select([0], [], [], 0)[0]
state = ("eof" if not os.read(0, 1) else "data") if r else "open"
open({out!r}, "w").write(state)
"""


def test_gh_and_its_hooks_never_stall_on_an_open_stdin_pipe_gh_does_not_read(env, tmp_path):
    """A parent's stdin pipe that nobody writes to or closes: a gh call that does not read stdin answers at
    once, its gh.d hooks and the real gh see EOF (/dev/null), not a hang until HOOK_TIMEOUT_S."""
    p = make(env)
    fake = tmp_path / "statebin"
    fake.mkdir()
    (fake / "gh").write_text(_STDIN_STATE_GH.format(python=sys.executable, out=str(tmp_path / "gh.state")))
    (fake / "gh").chmod(0o755)
    args = ["api", "repos/<owner>/<repo>/commits?sha=main&per_page=1", "--jq", ".[0].sha"]
    for hooked in (False, True):
        if hooked:
            _gh_hook(p, "10-reads", f"#!/bin/sh\ncat > {tmp_path / 'hook.stdin'}\n")
        rd, wr = os.pipe()
        try:
            t0 = time.monotonic()
            r = _gh_main(p, tmp_path, args, fake=fake, stdin=rd)   # the default 30 s hook timeout
            took = time.monotonic() - t0
        finally:
            os.close(rd)
            os.close(wr)
        assert r.returncode == 0 and took < 5, (hooked, took, r.stderr)
        assert (tmp_path / "gh.state").read_text() == "eof", hooked
        assert not hooked or (tmp_path / "hook.stdin").read_bytes() == b""


def test_gh_auth_git_credential_gets_git_s_request_on_stdin(env, tmp_path):
    """git runs `gh auth git-credential get|store|erase` as its credential helper and writes the request on
    stdin: bin/gh passes it through to the real gh, never /dev/null."""
    p = make(env)
    fake = tmp_path / "credbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!/bin/sh\ncat > {tmp_path / 'gh.stdin'}\n")
    (fake / "gh").chmod(0o755)
    request = b"protocol=https\nhost=github.com\n\n"
    for op in ("get", "store", "erase"):
        (tmp_path / "gh.stdin").unlink(missing_ok=True)
        r = _gh_main(p, tmp_path, ["auth", "git-credential", op], data=request, fake=fake)
        assert r.returncode == 0, (op, r.stderr)
        assert (tmp_path / "gh.stdin").read_bytes() == request, op


def test_gh_api_stdin_forms_still_reach_hooks_and_gh_intact(env, tmp_path):
    p = make(env)
    fake = tmp_path / "stdinbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!{sys.executable}\nimport sys\n"
                             f"open({str(tmp_path / 'gh.stdin')!r}, 'wb').write(sys.stdin.buffer.read())\n")
    (fake / "gh").chmod(0o755)
    _gh_hook(p, "10-a", f"#!/bin/sh\ncat > {tmp_path / 'hook.stdin'}\n")
    ep = "repos/<owner>/<repo>/issues/7/comments"
    for i, extra in enumerate((["--input", "-"], ["--input=-"], ["-F", "body=@-"], ["--field=body=@-"])):
        data = f'{{"body": "comment {i} [authored by AI]"}}\n'.encode()
        r = _gh_main(p, tmp_path, ["api", ep, *extra], data, fake=fake)
        assert r.returncode == 0, (extra, r.stderr)
        assert (tmp_path / "hook.stdin").read_bytes() == data and (tmp_path / "gh.stdin").read_bytes() == data, extra


def test_gh_body_file_dev_stdin_reaches_gh_intact(env, tmp_path):
    """`echo body | gh pr comment 7 --body-file /dev/stdin`: gh reads the piped body, not /dev/null."""
    p = make(env)
    fake = tmp_path / "stdinbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!{sys.executable}\nimport sys\n"
                             f"open({str(tmp_path / 'gh.stdin')!r}, 'wb').write(open(sys.argv[-1], 'rb').read())\n")
    (fake / "gh").chmod(0o755)
    for hooked in (False, True):
        if hooked:
            _gh_hook(p, "10-a", f"#!/bin/sh\ncat > {tmp_path / 'hook.stdin'}\n")
        data = f"hello body {hooked} [authored by AI]\n".encode()
        r = _gh_main(p, tmp_path, ["pr", "comment", "7", "--body-file", "/dev/stdin"], data, fake=fake)
        assert r.returncode == 0, (hooked, r.stderr)
        assert (tmp_path / "gh.stdin").read_bytes() == data, hooked
        assert not hooked or (tmp_path / "hook.stdin").read_bytes() == data


def test_upgrade_leaves_the_projects_gh_pre_hooks_alone(env, monkeypatch):
    from ttp import cli, service
    p = make(env)
    monkeypatch.setattr(service, "restart", lambda p, **kw: "restarted")
    mine = _gh_hook(p, "10-mine", "#!/bin/sh\nexit 0\n")
    _git_out(p.harness, "add", "-A")
    _git_out(p.harness, "commit", "-q", "-m", "a gh pre-hook")
    loose = _gh_hook(p, "20-uncommitted", "#!/bin/sh\nexit 0\n")
    _install_template(env)
    (env["home"] / "lib" / "current" / "runtime" / "ttp" / "SOURCE_COMMIT").write_text("dddd4444\n")
    cli.main(["upgrade", "demo"])
    for f in (mine, loose):
        assert f.read_text() == "#!/bin/sh\nexit 0\n" and os.access(f, os.X_OK), f
    assert (p.harness / "bin" / "gh.d" / "README.md").is_file()
    assert "(dddd4444)" in _git_out(p.harness, "log", "-1", "--format=%s", "upstream")
    assert _git_out(p.harness, "ls-tree", "--name-only", "upstream", "bin/gh.d/") == "bin/gh.d/README.md"


def test_only_a_harness_task_edits_the_gh_wrapper_and_its_pre_hooks(env, tmp_path, monkeypatch):
    from ttp import hook
    p = make(env)
    code = p.db.add_task("Fix it", "x", kind="code", tier="standard", origin="coordinator")
    harness = p.db.add_task("Add a gh hook", "x", kind="harness", tier="standard", origin="coordinator")
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    bin_ = p.harness / "bin"

    def denied(tool, **inp):
        payload = {"tool_name": tool, "tool_input": inp, "cwd": str(tmp_path)}
        out, _ = hook.pre_tool_use(payload)
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"

    edits = [("Edit", {"file_path": str(bin_ / "gh.d" / "10-x")}), ("Write", {"file_path": str(bin_ / "gh")}),
             ("Write", {"file_path": str(bin_ / "gh.d")}), ("MultiEdit", {"file_path": str(bin_ / "gh.d" / "a")}),
             ("Edit", {"file_path": os.path.relpath(bin_ / "gh.d" / "10-x", tmp_path)})]
    bash = ["rm $TTP_PROJECT/harness/bin/gh.d/10-x", f"chmod -x {bin_}/gh.d/10-x", f"mv {bin_}/gh /tmp/x",
            "cd $TTP_PROJECT/harness/bin && rm -r gh.d", "echo exit 0 > \"$TTP_PROJECT/harness/bin/gh\""]
    for task in (code, None):
        monkeypatch.setenv("TTP_TASK", str(task or ""))
        for tool, inp in edits:
            assert denied(tool, **inp), (task, tool, inp)
        for cmd in bash:
            assert denied("Bash", command=cmd), (task, cmd)
    assert not denied("Edit", file_path=str(tmp_path / "gh.d" / "x"))
    assert not denied("Write", file_path=str(p.harness / "prompts" / "worker.md"))
    assert not denied("Bash", command="gh pr list") and not denied("Bash", command="ls template/bin/gh.d")
    monkeypatch.setenv("TTP_TASK", str(harness))
    for tool, inp in edits:
        assert not denied(tool, **inp), (tool, inp)
    for cmd in bash:
        assert not denied("Bash", command=cmd), cmd


def test_a_patch_to_the_gh_wrapper_is_refused_like_an_edit_on_every_provider(env, tmp_path, monkeypatch):
    """Codex's apply_patch reaches the hook with the patch in tool_input.command: each add, update, delete
    or move target is checked as an Edit's file_path is, also a patch in a shell command and relative paths."""
    from ttp import hook
    p = make(env)
    code = p.db.add_task("Fix it", "x", kind="code", tier="standard", origin="coordinator")
    harness = p.db.add_task("Add a gh hook", "x", kind="harness", tier="standard", origin="coordinator")
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    bin_ = p.harness / "bin"

    def denied(tool, body, cwd=tmp_path, key="command"):
        text = f"*** Begin Patch\n{body}\n*** End Patch"
        inp = {key: f"apply_patch <<'EOF'\n{text}\nEOF" if tool == "Bash" else text}
        out, _ = hook.pre_tool_use({"tool_name": tool, "tool_input": inp, "cwd": str(cwd)})
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"

    bad = [(f"*** Update File: {bin_ / 'gh'}\n@@\n-a\n+b", tmp_path), (f"*** Add File: {bin_ / 'gh.d' / '10-x'}\n+x", tmp_path),
           (f"*** Delete File: {bin_ / 'gh.d' / 'README.md'}", tmp_path),
           ("*** Update File: notes.txt\n*** Move to: " + str(bin_ / "gh"), tmp_path),
           ("  *** Update File:   gh\n@@\n-a\n+b", bin_), ("*** Add File: gh.d/20-y\n+x", bin_),
           ("*** Add File: src/a.py\n+x\n*** Update File: " + os.path.relpath(bin_ / "gh", tmp_path), tmp_path)]
    ok = [("*** Add File: src/a.py\n+x", tmp_path), ("*** Update File: gh\n@@\n-a\n+b", tmp_path),
          (f"*** Update File: {p.harness / 'prompts' / 'worker.md'}\n@@\n-a\n+b", tmp_path)]
    for task in (code, None):
        monkeypatch.setenv("TTP_TASK", str(task or ""))
        for body, cwd in bad:
            assert denied("apply_patch", body, cwd), (task, body)
            assert denied("apply_patch", body, cwd, key="input"), (task, body)
            assert denied("Bash", body, cwd), (task, body)
        for body, cwd in ok:
            assert not denied("apply_patch", body, cwd) and not denied("Bash", body, cwd), body
    monkeypatch.setenv("TTP_TASK", str(harness))
    for body, cwd in bad:
        assert not denied("apply_patch", body, cwd) and not denied("Bash", body, cwd), body


def test_draft_guard_allows_a_path_that_keeps_the_harness_bin_first(env, tmp_path, monkeypatch):
    """A test may put a fake gh behind the wrapper; every PATH that drops the wrapper or puts it behind
    another dir stays refused."""
    from ttp import hook
    base = tmp_path / "proj"
    bin_ = base / "harness" / "bin"
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(base))
    monkeypatch.delenv("TTP_TASK", raising=False)
    (tmp_path / "ok.sh").write_text('PATH="$TTP_PROJECT/harness/bin:/tmp/fake:$PATH"\ngh pr ready 7\n')
    (tmp_path / "bad.sh").write_text('PATH="/tmp/fake:$TTP_PROJECT/harness/bin:$PATH"\ngh pr ready 7\n')

    def denied(cmd):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(tmp_path)})
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"

    allowed = [f"PATH={bin_}:/tmp/fake:$PATH gh pr ready 7", f"PATH='{bin_}/:/tmp/fake' gh pr ready 7",
               'PATH="$TTP_PROJECT/harness/bin:/tmp/fake:$PATH" gh pr create -t t',
               "export PATH=${TTP_PROJECT}/harness/bin:/tmp/fake:$PATH; gh api -X PATCH repos/a/b/pulls/7 -F draft=false",
               "env PATH=$TTP_PROJECT/harness/bin/:/tmp/fake gh pr ready 7", "PATH=$TTP_PROJECT/harness/bin gh pr ready 7",
               "bash ok.sh", f"PATH={bin_}:/tmp/fake:$PATH bash ok.sh",
               'PATH="$TTP_PROJECT/harness/bin":/tmp/fake:$PATH gh pr ready 7',
               f"PATH='{bin_}'; gh pr ready 7", 'PATH="$TTP_PROJECT/harness/bin/" gh pr ready 7']
    for cmd in allowed:
        assert not denied(cmd), cmd
    refused = ["env -u PATH gh pr ready 7", "unset PATH; gh pr ready 7", "env -i gh pr ready 7",
               "PATH=/usr/bin gh pr ready 7", "PATH=/tmp/fake:$TTP_PROJECT/harness/bin:$PATH gh pr ready 7",
               f"PATH=/tmp/fake:{bin_}:$PATH gh pr ready 7", f"PATH={bin_}x:$PATH gh pr ready 7",
               "PATH=$TTP_PROJECT/harness/bin2:$PATH gh pr ready 7",
               "PATH=$TTP_PROJECT/harness/bin/../../x:$PATH gh pr ready 7",
               "PATH='$TTP_PROJECT/harness/bin:/tmp/fake' gh pr ready 7",          # single quotes: no expansion
               "TTP_PROJECT=/tmp/x; PATH=$TTP_PROJECT/harness/bin:$PATH gh pr ready 7",
               "export TTP_PROJECT=/tmp/x PATH=$TTP_PROJECT/harness/bin:$PATH; gh pr ready 7",
               "PATH=${TTP_PROJECT:-/tmp/x}/harness/bin:$PATH gh pr ready 7",
               'n=TTP_PROJ; eval "${n}ECT=/tmp/x"; PATH=$TTP_PROJECT/harness/bin:$PATH gh pr ready 7',
               'n=TTP_PROJ; export "${n}ECT=/tmp/x"; PATH=$TTP_PROJECT/harness/bin:$PATH gh pr ready 7',
               f"PATH={bin_}:$PATH; PATH=/tmp/fake:$PATH gh pr ready 7", "/usr/bin/gh pr ready 7",
               "command -p gh pr ready 7", "PATH=$PATH:/tmp/fake command -p gh pr ready 7",
               "bash bad.sh", "TTP_PROJECT=/tmp/x bash ok.sh", "PATH=/tmp/fake:$PATH bash ok.sh",
               # a closing quote followed by more of the same word: the value goes on past the bin dir
               'PATH="$TTP_PROJECT/harness/bin"/../../../tmp/fake:$PATH gh pr ready 7',
               f'PATH="{bin_}"/../../../tmp/fake:$PATH gh pr ready 7',
               f"PATH='{bin_}'/../../../tmp/fake:$PATH gh pr ready 7",
               'PATH="$TTP_PROJECT/harness/bin"x:$PATH gh pr ready 7',
               'export PATH="${TTP_PROJECT}/harness/bin""/../../../tmp/fake:$PATH"; gh pr ready 7',
               f"PATH='{bin_}/'x:$PATH gh pr ready 7", 'PATH="$TTP_PROJECT/harness/bin"\'/x\':$PATH gh pr ready 7']
    for cmd in refused:
        assert denied(cmd), cmd


def test_draft_guard_counts_a_path_change_only_where_it_reaches_gh(env, tmp_path, monkeypatch):
    """A script may run one command in a clean environment and call gh by its name, or through the harness
    queue, on another; a PATH change on the gh call, one that outlives its command, or one the hook cannot
    place stays refused."""
    from ttp import hook
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(tmp_path / "proj"))
    monkeypatch.delenv("TTP_TASK", raising=False)
    clean = "env -i HOME=/tmp/x PATH=/usr/local/bin:/usr/bin:/bin python3 -c 'print(1)'\n"

    def denied(script):
        (tmp_path / "s.sh").write_text(script)
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "bash s.sh"}, "cwd": str(tmp_path)})
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"

    allowed = [clean + "ttp gh-queue run -- git-publish\n", clean + "gh pr view 1\n",
               "# a clean env -i run; gh calls go through the queue\n" + clean
               + "Q='ttp gh-queue run --'\n$Q api repos/o/r/releases/tags/t\necho \"no gh call here\"\n",
               "env -i PATH=/usr/bin make test && gh pr ready 1\n",
               clean + "ttp gh-queue run -- gh pr create --draft --title t --body b\n"]
    for script in allowed:
        assert not denied(script), script
    refused = ["PATH=/tmp/x gh pr ready 1\n", "env -i PATH=/usr/bin gh pr ready 1\n", "/usr/bin/gh pr ready 1\n",
               "env PATH=/x gh pr ready 1\n", clean + "export PATH=/x\ngh pr ready 1\n", "PATH=/x\ngh pr ready 1\n",
               "PATH=/x :\ngh pr ready 1\n", "if true; then PATH=/x; fi\ngh pr ready 1\n",
               'E=(env -i PATH=/x)\n"${E[@]}" gh pr ready 1\n', "f() { gh pr ready 1; }\nenv -i PATH=/x f\n",
               "shopt -s expand_aliases\nalias f='gh pr ready 1'\nPATH=/x f\n",
               "f() { gh pr ready 1; }\nexport -f f\nenv PATH=/x bash -c f\n",
               "n=f\neval \"$n() { gh pr ready 1; }\"\nPATH=/x f\n",
               "shopt -s expand_aliases\nali\"\"as f='gh pr ready 1'\nPATH=/x f\n",
               "C='gh pr ready 1'\nenv -i PATH=/x GC=\"$C\" python3 run.py\n",
               "env -i PATH=/x python3 \\\n  -c 'import os; os.system(\"gh pr ready 1\")'\n",
               "echo 'gh pr ready 1' | env -i PATH=/x bash\n",
               "python3 - <<EOF\nx = 'env -i PATH=/x true'\nos.system(x.replace('true', 'gh pr ready 1'))\nEOF\n"]
    for script in refused:
        assert denied(script), script


# --- the form of every PR body (prguard.body_form_problem) -------------------------------------------

def test_pr_body_internal_refs_are_ids_not_github_refs_counts_or_versions():
    from ttp.prguard import internal_refs
    for text, want in (("Seen in run 250, and run 290.", ["run 250", "run 290"]), ("per review #45", ["review #45"]),
                       ("task #29 and task 29", ["task #29", "task 29"]), ("Run #7 failed", ["Run #7"]),
                       ("runs 250 or 290", ["runs 250 or 290"]), ("(rerun 12)", ["rerun 12"]),
                       ("ask #3, ask 12", ["ask #3", "ask 12"]), ("user msg #4; msg 9", ["user msg #4", "msg 9"]),
                       ("o1084 holds", ["o1084"]), ("Task#29, r\u200bun 250", ["Task#29", "run 250"]), ("on ttp/t8900-x-y", ["ttp/t8900-x-y"]), ("see t8900-fix-x.", ["t8900-fix-x"]),
                       ("in tt-project/state/runs/123", ["tt-project/state/runs/123"]),
                       ("at worktrees/t8900/a.py", ["worktrees/t8900/a.py"])):
        assert internal_refs(text) == want, (text, internal_refs(text))
    for text in ("Fixes #123", "owner/repo#12", "https://github.com/o/r/pull/9", "sha 89a2ea3bd", "0.2.1339, v1.2.3",
                 "step 2", "a test run", "run 3 times", "runs 2 jobs", "runs on N150", "run 3-4 times", "run 1.5 hours",
                 "run 2x faster", "-O2 and o3", "run 100 iterations", "review 2 files", "ask 3 questions",
                 "run 8 tests in parallel", "tests/t3000/x.py", "runs on t3000 and n300", "the run's state", "runs 10 seconds"):
        assert internal_refs(text) == [], (text, internal_refs(text))


def test_pr_body_word_cap_skips_comments_code_and_template_lines(tmp_path):
    from ttp.prguard import body_form_problem, prose_words
    repo = tmp_path / "repo"
    (repo / ".github").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    template = "## Why\n\n## How it was tested\n" + "".join(f"- [ ] checklist item number {i}\n" for i in range(80))
    (repo / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(template)
    assert prose_words("<!-- a b c -->\n```\nx y z\n```\n~~~\nq\n~~~\nOne two, three.\n| - |") == 3
    assert body_form_problem([template], {}, str(repo)) is None   # a template alone never trips it
    long = template + "word " * 301
    why = body_form_problem([long], {}, str(repo))
    assert why and "301 words of prose, over the cap of 300 (delivery.pr_body_max_words)" in why, why
    assert "2-3 sentences of why on top" in why and "no internal run, task or review ids" in why
    assert body_form_problem([long], {"delivery": {"pr_body_max_words": 400}}, str(repo)) is None
    assert body_form_problem([long], {"delivery": {"pr_body_max_words": "lots"}}, str(repo))   # bad value: default
    assert body_form_problem([long], {}, str(tmp_path)) and body_form_problem(["", "  "], {}) is None


def test_pr_body_edit_cap_compares_the_new_prose_with_the_live_body(env, tmp_path, monkeypatch):
    p = make(env)
    p.set_config("delivery.pr_body_max_words", 360)
    run, live = tmp_path / "run", tmp_path / "live.md"
    run.mkdir()
    live.write_text("word\n" * 385)
    gh = _gh_runner(p, tmp_path, run_dir=run, body=live, pulls="7")

    from ttp import prguard
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    same = "changed\n" + "word\n" * 384
    plain_issue = ["issue", "edit", "12", "--body", same]
    assert prguard.form_problem(plain_issue, str(tmp_path), cfg=p.config()) is None
    for other in ("other/repo", "ghe.example/acme/widgets"):
        monkeypatch.setenv("GH_REPO", other)
        assert gh("pr", "view", "7")[0] == 0
        monkeypatch.setenv("GH_REPO", "acme/widgets")
        added = ["pr", "edit", "7", "--body", same]
        why = prguard.form_problem(added, str(tmp_path), cfg=p.config())
        assert why and "385 words of prose, over the cap of 360" in why, (other, why)
    monkeypatch.delenv("GH_REPO")

    monkeypatch.setenv("GH_HOST", "github.com")
    assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
    monkeypatch.setenv("GH_HOST", "ghe.example")
    added = ["pr", "edit", "7", "-R", "acme/widgets", "--body", same]
    why = prguard.form_problem(added, str(tmp_path), cfg=p.config())
    assert why and "385 words of prose, over the cap of 360" in why, why
    monkeypatch.delenv("GH_HOST")

    assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
    edit = tmp_path / "edit.md"
    edit.write_text(same)
    from ttp import hook

    def hook_result(args):
        return hook._pre_tool_use({"tool_name": "Bash", "cwd": str(tmp_path),
                                   "tool_input": {"command": shlex.join(("gh", *args))}})[0]

    def hook_allows(args):
        out = hook_result(args)
        assert not (out and out["hookSpecificOutput"]["permissionDecision"] == "deny"), out

    args = ("pr", "edit", "7", "-R", "acme/widgets", "--body-file", str(edit))
    hook_allows(args)
    rc, err, ran = gh(*args)
    assert rc == 0 and len(ran) == 1, err

    live.write_text(same)
    for args in (("issue", "edit", "7", "-R", "acme/widgets", "--body", same),
                 ("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-f", f"body={same}")):
        read = ("pr", "view", "7", "-R", "acme/widgets") if args[0] == "issue" else \
            ("api", "repos/acme/widgets/pulls/7")
        assert gh(*read)[0] == 0
        hook_allows(args)
        rc, err, ran = gh(*args)
        assert rc == 0 and ran, (args, err)

    edit.write_text(same + "added\n")
    assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body-file", str(edit))
    assert rc == 1 and ran == [] and "386 words of prose, over the cap of 360" in err, err
    edit.write_text(same)
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body-file", str(edit))
    assert rc == 0 and len(ran) == 1, err   # a refusal must not make the corrected retry stale

    create = tmp_path / "create.md"
    create.write_text("word\n" * 361)
    rc, err, ran = gh("pr", "create", "--draft", "--body-file", str(create))
    assert rc == 1 and ran == [] and "361 words of prose, over the cap of 360" in err, err

    no_record = _gh_runner(p, tmp_path, body=live)
    rc, err, ran = no_record("pr", "edit", "7", "--body", same)
    assert rc == 1 and ran == [] and "385 words of prose, over the cap of 360" in err, err
    rc, err, ran = no_record("issue", "edit", "12", "-R", "acme/widgets", "--body", same)
    assert rc == 0 and ran, err   # a plain issue is not a PR body


def test_workers_gh_refuses_a_pr_body_with_internal_ids_or_over_the_cap_on_every_route(env, tmp_path):
    """Every project: nothing is sent, the refusal names each phrase and tells the run to rewrite."""
    p = make(env)
    gh = _gh_runner(p, tmp_path)
    bad, long = tmp_path / "bad.md", tmp_path / "long.md"
    bad.write_text("Why: run 250 showed it.\n\nSee review #45 and task #29.\n")
    long.write_text("Plain words. " * 160)
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"body": "per run 290"}))
    for args in (("pr", "create", "--draft", "-t", "t", "-b", "from run 250"), ("pr", "create", "-d", "-tt", "-F", str(bad)),
                 ("pr", "create", "--draft", "--body-file", str(long)), ("pr", "edit", "7", "--body=task #29"),
                 ("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-f", "body=see review #45"),
                 ("api", "repos/acme/widgets/pulls", "-F", "draft=true", "--input", str(inp)),
                 ("api", "graphql", "-f", _CREATE % ',draft:true,body:"ask #3"')):
        rc, err, ran = gh(*args)
        assert rc == 1 and ran == [] and "Rewrite the body and retry" in err, (args, err)
        assert "320 words of prose, over the cap of 300" in err if args[-1] == str(long) else "internal" in err, err
    rc, err, _ = gh("pr", "create", "--draft", "-F", str(bad))
    assert "'run 250', 'review #45', 'task #29'" in err, err
    rc, err, ran = gh("pr", "create", "--draft", "-F", "/dev/null")   # a pipe or device: gh would get nothing
    assert rc == 1 and ran == [] and "regular file" in err, err
    p.set_config("delivery.pr_body_max_words", 400)   # only project config raises the cap
    for args in (("pr", "create", "--draft", "--body-file", str(long)), ("pr", "create", "--draft", "--fill"),
                 ("pr", "create", "--draft", "-t", "t"), ("pr", "create", "--draft", "-b", "Fixes #12; run 3 times."),
                 ("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-f", "title=t")):
        rc, err, ran = gh(*args)
        assert rc == 0 and ran == [" ".join(args)], (args, err)


def test_workers_gh_checks_a_pr_body_from_stdin_and_passes_gh_the_same_bytes(env, tmp_path):
    p = make(env)
    fake = tmp_path / "stdinbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!{sys.executable}\nimport sys\n"
                             f"open({str(tmp_path / 'gh.stdin')!r}, 'wb').write(sys.stdin.buffer.read())\n")
    (fake / "gh").chmod(0o755)
    for path in ("-", "/dev/stdin"):
        r = _gh_main(p, tmp_path, ["pr", "create", "--draft", "-t", "t", "--body-file", path], b"as run 250 found\n", fake=fake)
        assert r.returncode == 1 and b"'run 250'" in r.stderr and not (tmp_path / "gh.stdin").exists(), (path, r.stderr)
        data = "Faster startup — caches warm.\n".encode()
        r = _gh_main(p, tmp_path, ["pr", "edit", "7", "--body-file", path], data, fake=fake)
        assert r.returncode == 0 and (tmp_path / "gh.stdin").read_bytes() == data, (path, r.stderr)
        (tmp_path / "gh.stdin").unlink()


def _ghhold_bins(tmp_path):
    """A stand-in harness gh wrapper and a stand-in real gh, each in its own folder."""
    shim, real = tmp_path / "wrap", tmp_path / "sysbin"
    for d, text in ((shim, "#!/bin/sh\n# from ttp.prguard import main\n"), (real, "#!/bin/sh\necho real\n")):
        d.mkdir()
        (d / "gh").write_text(text)
        (d / "gh").chmod(0o755)
    return shim, real


def test_ghhold_holds_the_gh_credentials_for_the_wrapper_only_and_marks_a_path_that_skips_it(tmp_path):
    """The agent's env carries no gh token and an empty GH_CONFIG_DIR; the wrapper's restore() puts them
    back; git's github.com helper goes through the wrapper; a PATH whose first gh is not the wrapper marks
    the run; with no wrapper on PATH nothing changes."""
    from ttp import ghhold
    shim, real = _ghhold_bins(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    base = {"PATH": f"{shim}:{real}:/usr/bin", "HOME": str(tmp_path), "GH_TOKEN": "tok-a", "GITHUB_TOKEN": "tok-b",
            "GH_CONFIG_DIR": str(tmp_path / "ghconf"), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "x"}
    out = ghhold.hold(base, run)
    assert not {"GH_TOKEN", "GITHUB_TOKEN"} & set(out) and out["GH_CONFIG_DIR"] == str(run / ghhold.EMPTY)
    assert not list((run / ghhold.EMPTY).iterdir()) and out[ghhold.BIN_ENV] == str(shim)
    assert out["TTP_GH_HELD_GH_TOKEN"] == "tok-a" and out["TTP_GH_HELD_GH_CONFIG_DIR"] == str(tmp_path / "ghconf")
    assert out["GIT_CONFIG_COUNT"] == "3" and out["GIT_CONFIG_KEY_0"] == "user.name"
    assert out["GIT_CONFIG_KEY_1"] == out["GIT_CONFIG_KEY_2"] == "credential.https://github.com.helper"
    assert out["GIT_CONFIG_VALUE_1"] == "" and out["GIT_CONFIG_VALUE_2"] == f"!{shim / 'gh'} auth git-credential"
    assert (run / ghhold.ZDOT / ".zshrc").is_file() and out["ZDOTDIR"] == str(run / ghhold.ZDOT)
    assert not ghhold.marked(str(run)) and ghhold.hold(out, run) == out, "held once"
    back = dict(out)
    ghhold.restore(back)
    assert {k: back.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", ghhold.HOLD_ENV)} == {
        "GH_TOKEN": "tok-a", "GITHUB_TOKEN": "tok-b", "GH_CONFIG_DIR": str(tmp_path / "ghconf"), ghhold.HOLD_ENV: None}
    assert not [k for k in back if k.startswith(ghhold.HELD)]
    bare = {**base, "PATH": f"{real}:/usr/bin"}
    assert ghhold.hold(bare, run) == bare, "no wrapper to restore them: nothing held"
    other = tmp_path / "run2"
    other.mkdir()
    ghhold.hold({**base, "PATH": f"{real}:{shim}"}, other)
    assert ghhold.marked(str(other)) and str(real / "gh") in (other / ghhold.MARK).read_text()


def test_ghhold_wrapper_runs_the_real_gh_with_the_held_credentials(env, tmp_path):
    """bin/gh restores what hold() held before it runs the real gh: the token the agent never saw."""
    from ttp import ghhold
    p = make(env)
    fake = tmp_path / "realbin"
    fake.mkdir()
    (fake / "gh").write_text(f"#!{sys.executable}\nimport os\n"
                             "print(os.environ.get('GH_TOKEN'), os.environ.get('GH_CONFIG_DIR'), "
                             f"os.environ.get('{ghhold.HOLD_ENV}'))\n")
    (fake / "gh").chmod(0o755)
    run = tmp_path / "run"
    run.mkdir()
    agent = ghhold.hold({**os.environ, "PATH": f"{p.harness / 'bin'}:{fake}:{os.environ['PATH']}",
                         "GH_TOKEN": "tok-held", "TTP_PROJECT": str(p.base), "TTP_PYTHON": sys.executable}, run)
    agent.pop("PYTHONPATH", None)
    assert "GH_TOKEN" not in agent
    r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, env=agent, timeout=60)
    assert r.stdout.split() == ["tok-held", str(os.environ.get("GH_CONFIG_DIR")), "None"], (r.stdout, r.stderr)
    r = subprocess.run([str(fake / "gh"), "auth", "status"], capture_output=True, text=True, env=agent, timeout=60)
    assert r.stdout.split() == ["None", str(run / ghhold.EMPTY), str(run / ghhold.EMPTY)], "around the wrapper"


def test_hook_refuses_a_pr_body_with_internal_refs_or_over_the_cap_on_any_gh_path(env, tmp_path, monkeypatch):
    """The tool hook applies the wrapper's PR body rule before the command runs, so a bare gh a login
    shell's PATH resolves around the wrapper gets it too; a short plain body passes."""
    from ttp import hook
    p = make(env)
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))

    def why(cmd):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(tmp_path)})
        spec = (out or {}).get("hookSpecificOutput") or {}
        return spec.get("permissionDecisionReason", "") if spec.get("permissionDecision") == "deny" else None

    long = " ".join(["word"] * 400)
    (tmp_path / "body.md").write_text("Fixes the flaky retry; found in task #29.\n")
    assert "internal" in why('gh pr create --draft --title t --body "Found by run 250 for task #29."')
    assert "internal" in why("cd . && gh pr create --draft --title t --body-file body.md")
    assert "words" in why(f'gh pr edit 7 --body "{long}"')
    assert why('gh pr create --draft --title t --body "Retries now back off, so a slow server no longer '
               'fails the sync."') is None
    assert why("gh pr view 7") is None
    assert why("/usr/bin/" + 'gh pr create --draft --title t --body "ok"'), "a path to gh is refused outright"


def test_hook_refuses_gh_writes_in_a_run_whose_first_gh_was_not_the_wrapper(env, tmp_path, monkeypatch):
    from ttp import ghhold, hook
    p = make(env)
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))

    def denied(cmd):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(tmp_path)})
        spec = (out or {}).get("hookSpecificOutput") or {}
        return spec.get("permissionDecision") == "deny" and spec.get("permissionDecisionReason", "")

    assert not denied('gh pr comment 7 --body "Looks fine now."')
    ghhold.mark(tmp_path, "first gh on PATH: /usr/bin/gh")
    assert "not the harness gh wrapper" in denied('gh pr comment 7 --body "Looks fine now."')
    assert "not the harness gh wrapper" in denied("gh api -X PATCH repos/acme/widgets/pulls/7 -f title=x")
    assert not denied("gh pr view 7") and not denied("gh api repos/acme/widgets/pulls/7")


def test_worker_agent_env_holds_the_gh_token_behind_the_wrapper(env, monkeypatch):
    """A worker's agent sees no gh token and an empty GH_CONFIG_DIR (the runner's hold, on every provider)."""
    from ttp.daemon import Daemon
    p = make(env)
    monkeypatch.setenv("GH_TOKEN", "tok-worker")
    monkeypatch.setenv("TTP_FAKE_SHELL", 'env > "$TTP_RUN_DIR/agent-env.txt"')
    tid = p.db.add_task("look at the env", "s", kind="work", tier="light", origin="user")
    d = Daemon(p.base)
    d.dispatch()
    _finish_runs(p, d)
    run = pathlib.Path(p.db.one("SELECT dir FROM runs WHERE task=?", (tid,))["dir"])
    seen = dict(line.split("=", 1) for line in (run / "agent-env.txt").read_text().splitlines() if "=" in line)
    assert "GH_TOKEN" not in seen and seen.get("GH_CONFIG_DIR") == str(run / "gh-empty"), seen.get("GH_CONFIG_DIR")
    assert seen.get("TTP_RUN_BIN") == str(p.harness / "bin") and seen.get("ZDOTDIR") == str(run / "zdotdir")


# A write form that runs across two commands (a header option whose value is the next line's write) is still a
# write: only a match wholly inside one literal read-only curl is excused
API = "https://api." + "github.com/repos/o/r/"
SPLIT_REPROS = ("curl -s " + API + "pulls/1 -H -X\nPUT -c application/json " + API + "pulls/1/merge",
                "curl -s " + API + "git/refs/heads/main -H --request\nPOST -c application/json " + API + "git/refs")


def test_split_write_forms_stay_refused_through_the_hook(tmp_path, monkeypatch):
    from ttp import hook
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    for cmd in SPLIT_REPROS:
        out = hook._pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(tmp_path)})[0]
        assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


# Write text inside a curl's quoted words, or that the curl prints and a shell then runs, is still a write: the
# draft guard grants no read relief to a curl that names a write anywhere
QUOTE_REPROS = ('curl ">" -XPOST ">" --data=@b ' + API + "{}",
                "curl '>' -XPATCH '>' --data=@b " + API + "{}",
                "curl '\"'$A-X PATCH " + API + "{} -H $A'\"' -H '\"'$A-d @b -H $A'\"'",
                "$(curl -s -o /dev/null -w 'curl -X PATCH -d @q.json " + API + "{}' " + API + "pulls/1)",
                "curl -s -o /dev/null -w 'curl -X PATCH -d @q.json " + API + "{}' " + API + "pulls/1 | sh",
                "curl -sv -H 'X: y; curl -X PATCH -d @q.json " + API + "{}' " + API + "pulls/1 |& bash",
                "curl -o '/x/$(curl -X PATCH -d @b " + API + "{})' " + API + "pulls/1 |& bash",
                "curl 'http://[$(curl -X PATCH -d @q.json " + API + "{})]/' |& sed -n 2p | bash",
                "curl -s -H PATCH " + API + "{}",
                # a shell made to run curl's words, curl's stderr piped into a shell, and headers dumped into the
                # curl config the next curl reads
                "hash -p /bin/bash curl; echo 'eval \"$*\"' | curl -s '/usr/bin/curl -X' PATCH " + API + "{} 'x -d@b'",
                "hash -p /bin/bash curl; echo 'eval \"$*\"' | curl -s -H 'X: 1' '/usr/bin/curl -X PATCH -d @b " + API
                + "{}'",
                "curl -s 'http://[ curl -X PATCH -d @b " + API + "{} ]/' |& sed -n 's/.*\\[//;s/\\].*//p' | bash",
                "curl -s 'http://[ curl -X PATCH -d @b " + API + "{} ]/' |& grep -o 'curl -X.*' | sh",
                "curl -s -D ~/.curlrc https://example.com/x; curl -s " + API + "{}",
                "curl -s -D h -H 'X-HTTP-Method: PATCH' " + API + "{}")


def test_curl_write_text_stays_refused_wherever_it_sits(tmp_path, monkeypatch):
    from ttp import hook
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    for cmd in QUOTE_REPROS:
        assert hook.draft_bypass(cmd.format("pulls/1")), cmd
        assert hook.api_ref_write(cmd.format("git/refs/heads/main")), cmd
        out = hook._pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd.format("pulls/1")},
                                  "cwd": str(tmp_path)})[0]
        assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


# GitHub writes whose method, body or config hides behind quoting, a variable, a config read from stdin or another
# command's output stay refused: none of them is a fully literal read-only curl
HIDDEN_WRITES = ('curl ">" -XPOST ">" --data=@b ' + API + "pulls",
                 'curl ">" -XPATCH ">" --data=@b ' + API + "git/refs/heads/main",
                 "curl '\"'$A-X PATCH " + API + "pulls/1 -H $A'\"' -H '\"'$A-d @b -H $A'\"'",
                 "wget curl -s " + API + "git/refs/heads/main -H --method=PATCH --body-data='{\"sha\":\"abc\"}'; "
                 "curl -s " + API + "git/refs/heads/main -H --method; true",
                 "\"cur\"l 'a;curl -H ' -d @body.json " + API + "pulls ';'",
                 "printf '%s\\n' -X PATCH -d @b | curl -K - " + API + "pulls/1",
                 "curl -K - " + API + "pulls/1 <<EOF\n-X PATCH\nEOF",
                 "printf '%s\\n' -X PATCH -d @b | curl --conf - " + API + "pulls/1",
                 "curl --conf - " + API + "pulls/1 <<EOF\n-X PATCH\nEOF",
                 "ARGS='-X POST -d @b.json'; curl $ARGS " + API + "pulls",
                 "printf '%s\\n' -X POST -d @b.json | xargs curl " + API + "pulls")


def test_hidden_github_writes_stay_refused():
    from ttp import hook
    for cmd in HIDDEN_WRITES:
        assert hook.draft_bypass(cmd), cmd


_GET_CLIENT = '''#!/usr/bin/env python3
"""List a repository's open pull requests. Usage: prs.py OWNER/REPO [--json]"""
import json, sys, urllib.request

API = "https://api.github.com"


def main():
    req = urllib.request.Request(f"{API}/repos/{sys.argv[1]}/pulls?state=open")
    with urllib.request.urlopen(req) as r:
        rows = json.load(r)
    print(json.dumps(rows) if "--json" in sys.argv else "\\n".join(str(x["number"]) for x in rows))


main()
'''
_DRAFT_PATCH = '''import json, sys, urllib.request
req = urllib.request.Request("https://api.github.com/repos/x/y/pulls/7", method="PATCH",
                             data=json.dumps({"draft": False}).encode())
urllib.request.urlopen(req)
'''


def _script_verdict(cwd, cmd):
    from ttp import hook
    out = hook._pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)})[0]
    return bool(out and out["hookSpecificOutput"]["permissionDecision"] == "deny")


def test_a_read_only_api_script_runs_only_while_its_hash_is_listed(env, tmp_path, monkeypatch):
    """guards.readonly_api_scripts frees exactly the listed content: an edited copy, a draft-changing script
    and inline draft changes stay refused."""
    import hashlib
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    (tmp_path / "prs.py").write_text(_GET_CLIENT)
    (tmp_path / "flip.py").write_text(_DRAFT_PATCH)
    runs = ("python3 prs.py x/y --json", "python3 prs.py --help")
    assert all(_script_verdict(tmp_path, c) for c in runs)
    p.set_config("guards.readonly_api_scripts", [hashlib.sha256(_GET_CLIENT.encode()).hexdigest()])
    assert not any(_script_verdict(tmp_path, c) for c in runs)
    assert _script_verdict(tmp_path, "python3 flip.py")
    assert _script_verdict(tmp_path, "python3 prs.py --help; python3 flip.py")
    for inline in ("python3 -c 'import urllib.request as u; u.urlopen(u.Request(\"https://api.github.com/repos/x/y/"
                   "pulls/7\", method=\"PATCH\", data=b\"{\\\"draft\\\":false}\"))'",
                   "curl -X PATCH -d '{\"draft\":false}' https://api.github.com/repos/x/y/pulls/7"):
        assert _script_verdict(tmp_path, inline), inline
    (tmp_path / "prs.py").write_text(_GET_CLIENT.replace("open", "opeN", 1))
    assert all(_script_verdict(tmp_path, c) for c in runs)


def test_a_malformed_script_pin_list_skips_nothing_and_keeps_every_check(env, tmp_path, monkeypatch):
    """A guards.readonly_api_scripts value set by hand or through its section never breaks the hook: the script
    stays refused and the other checks run."""
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    (tmp_path / "prs.py").write_text(_GET_CLIENT)
    for bad in (5, [[1]], "x"):
        p.set_config("guards", {**p.raw_config().get("guards", {}), "readonly_api_scripts": bad})
        assert _script_verdict(tmp_path, "python3 prs.py --help"), bad


def _body_race(env, tmp_path, pulls="7"):
    p = make(env)
    run, live = tmp_path / "run", tmp_path / "live.md"
    run.mkdir(parents=True)
    live.write_text("owner's description\n")
    (tmp_path / "mine.md").write_text("the run's description\n")
    return _gh_runner(p, tmp_path, run_dir=run, body=live, pulls=pulls), run, live


def test_a_pr_body_edit_on_a_stale_read_is_refused_and_the_live_body_saved(env, tmp_path):
    gh, run, live = _body_race(env, tmp_path)
    assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
    live.write_text("owner's description, edited on GitHub\n")
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body-file", str(tmp_path / "mine.md"))
    saved = run / "pr-body-acme-widgets-7.md"
    assert rc == 1 and ran == [] and str(saved) in err and "merge" in err
    assert saved.read_text() == "owner's description, edited on GitHub\n"


def test_a_pr_body_edit_after_a_fresh_read_goes_through(env, tmp_path):
    gh, run, live = _body_race(env, tmp_path)
    live.write_text("owner's description, edited on GitHub\n")
    assert gh("pr", "view", "7", "-R", "acme/widgets", "--json", "title,body")[0] == 0
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "merged text")
    assert rc == 0 and len(ran) == 1 and ran[0].startswith("pr edit 7"), err
    live.write_text("merged text")   # its own write does not make the next edit stale
    rc, err, ran = gh("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-f", "body=again")
    assert rc == 0, err
    live.write_text("edited again on GitHub")
    assert gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 1   # the refusal reads it
    live.write_text("edited a third time")
    assert gh("api", "repos/acme/widgets/pulls/7", "--jq", ".title")[0] == 0   # shows no body: no read
    assert gh("pr", "view", "7", "-R", "acme/widgets", "--json", "body", "-q", ".title")[0] == 0
    assert gh("issue", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 1
    live.write_text("edited a fourth time")
    assert gh("api", "repos/acme/widgets/pulls/7")[0] == 0
    assert gh("api", "-X", "PATCH", "repos/acme/widgets/issues/7", "-f", "body=y")[0] == 0


@pytest.mark.parametrize("message", ["gh (tt-project): `gh pr view` is queued for the user's workstation", ""])
def test_a_pr_body_edit_whose_live_body_read_is_queued_exits_75(env, tmp_path, monkeypatch, message):
    monkeypatch.setenv("FAKE_GH_BODY_RC", "75")
    monkeypatch.setenv("FAKE_GH_BODY_ERROR", message)
    gh, _, _ = _body_race(env, tmp_path)
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "x")
    assert rc == 75 and ran == [] and "queued" in err


def test_a_pr_body_edit_whose_live_body_read_fails_still_refuses(env, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_GH_BODY_RC", "1")
    gh, _, _ = _body_race(env, tmp_path)
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "x")
    assert rc == 1 and ran == [] and "could not read" in err


def test_a_plain_pr_body_read_still_runs_when_the_guard_fetch_is_queued(env, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_GH_BODY_RC", "75")
    gh, _, _ = _body_race(env, tmp_path)
    rc, err, _ = gh("pr", "view", "7", "-R", "acme/widgets", "--json", "title,body")
    assert rc == 0, err


def test_a_pr_body_edit_with_no_read_is_refused_once_then_passes(env, tmp_path):
    gh, run, live = _body_race(env, tmp_path)
    edit = ("api", "-X", "PATCH", "repos/acme/widgets/pulls/7", "-f", "body=new")
    rc, err, ran = gh(*edit)
    assert rc == 1 and ran == [] and (run / "pr-body-acme-widgets-7.md").read_text() == live.read_text()
    rc, err, ran = gh(*edit)
    assert rc == 0 and len(ran) == 1, err


def test_a_pr_body_edit_whose_live_body_cannot_be_read_or_goes_over_graphql_is_refused(env, tmp_path):
    gh, run, live = _body_race(env, tmp_path)
    live.unlink()   # the fetch fails
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "x")
    assert rc == 1 and ran == [] and "could not read" in err
    query = 'query=mutation{updatePullRequest(input:{pullRequestId:"PR_kwDOabc123",body:"x"}){clientMutationId}}'
    for ep in ("graphql", "/graphql", "graphql/", "GraphQL", *_GHE_GRAPHQL):
        rc, err, ran = gh("api", ep, "-f", query)
        assert rc == 1 and ran == [] and "gh pr edit --body-file" in err, ep
    assert gh("issue", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 1   # a PR, unreadable
    assert gh("pr", "edit", "7", "8", "-R", "acme/widgets", "--body", "x")[0] == 1   # one PR per edit
    gh = _body_race(env, tmp_path / "plain", pulls="")[0]   # issue 7 is a plain issue
    assert gh("issue", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 0
    assert gh("api", "-X", "PATCH", "repos/acme/widgets/issues/7", "-f", "body=y")[0] == 0
    gh = _body_race(env, tmp_path / "offline", pulls="offline")[0]   # cannot tell: checked, never read
    assert gh("issue", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 1


def test_pr_body_edits_from_stdin_or_naming_several_issues_check_only_the_pr(env, tmp_path):
    gh, run, live = _body_race(env, tmp_path, pulls="13")
    assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body-file", "/dev/stdin", stdin="piped text")
    assert rc == 0 and len(ran) == 1, err
    live.write_text("piped text")   # its own piped write does not make the next edit stale
    assert gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "x")[0] == 0
    assert gh("issue", "edit", "12", "14", "-R", "acme/widgets", "--body", "x")[0] == 0   # plain issues
    rc, err, ran = gh("issue", "edit", "12", "13", "-R", "acme/widgets", "--body", "x")
    assert rc == 1 and ran == [] and (run / "pr-body-acme-widgets-13.md").exists(), err   # 13 is a PR, unread
    assert gh("issue", "edit", "12", "13", "-R", "acme/widgets", "--body", "x")[0] == 0
    live.write_text("edited on GitHub")
    link = "https://github.com/acme/widgets/issues/13"   # a PR named by its issue link
    assert gh("pr", "view", "13", "-R", "acme/widgets")[0] == 0
    rc, err, ran = gh("issue", "edit", link, "--body", "x")
    assert rc == 0 and len(ran) == 1, err


def test_the_is_it_a_pr_lookup_runs_on_the_gh_route(env, monkeypatch):
    from ttp import ghroute, prbody
    not_found = [sys.executable, "-c", "import sys; sys.exit('gh: Not Found (HTTP 404)')"]
    monkeypatch.setattr(ghroute, "routed", lambda args, cfg=None, cwd=None: not_found)
    assert prbody.is_pull("/no/gh/here", "repos/acme/widgets", "12") is False


def test_concurrent_pr_body_reads_keep_every_hash(env, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time
    from ttp import prread

    run = tmp_path / "run"
    run.mkdir()
    (run / prread.STATE).write_text("{}")
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    both = threading.Barrier(2)

    def live(real, args):
        both.wait(timeout=5)
        return f"acme/widgets#{args[2]}", f"body {args[2]}"

    loads = prread.json.loads

    def slow_loads(raw):
        seen = loads(raw)
        time.sleep(0.1)   # both unlocked readers parse before either can write
        return seen

    monkeypatch.setattr(prread, "_gh_fetch", live)
    monkeypatch.setattr(prread.json, "loads", slow_loads)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda n: prread.gate_body_edit(["pr", "view", n], "gh", None), ("7", "8"))) == [None, None]
    assert loads((run / prread.STATE).read_text()) == {
        f"acme/widgets#{n}": prread._body_hash(f"body {n}") for n in ("7", "8")}


def test_concurrent_allowed_edits_recheck_the_recorded_body(tmp_path, monkeypatch):
    import threading
    from ttp import prread

    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    live = "acme/widgets#7", "live"
    (run / prread.STATE).write_text(prread.json.dumps({"acme/widgets#7": prread._body_hash("live")}))
    monkeypatch.setattr(prread, "_gh_fetch", lambda real, args: live)
    both = threading.Barrier(2)

    def allow():
        both.wait(timeout=5)

    def edit(body):
        why = prread.gate_body_edit(["pr", "edit", "7", "--body", body], "gh", None, allow=allow)
        refused.append(why)

    refused = []
    threads = [threading.Thread(target=edit, args=(body,)) for body in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(why is None for why in refused) == 1, refused
    assert sum(bool(why and "changed" in why) for why in refused) == 1, refused


def test_a_refused_edit_refreshes_the_recorded_live_body(tmp_path, monkeypatch):
    from ttp import prread

    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    (run / prread.STATE).write_text(prread.json.dumps({"acme/widgets#7": prread._body_hash("live")}))
    monkeypatch.setattr(prread, "_gh_fetch", lambda real, args: ("acme/widgets#7", "live"))
    why = prread.gate_body_edit(["pr", "edit", "7", "--body", "new"], "gh", None,
                                allow=lambda: "refused: cap")
    assert why == "refused: cap"
    assert list(prread.read_dict(run / prread.LIVE_STATE).values()) == ["live"]


def test_a_non_object_pr_body_state_is_rebuilt(env, tmp_path):
    from ttp import prread
    gh, run, live = _body_race(env, tmp_path)
    for raw in ("null", "[]", '\"text\"'):
        (run / prread.STATE).write_text(raw)
        (run / prread.LIVE_STATE).write_text(raw)
        assert gh("pr", "view", "7", "-R", "acme/widgets")[0] == 0
        assert prread.read_dict(run / prread.LIVE_STATE)
        assert gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "merged")[0] == 0
    live.write_text("changed remotely")
    rc, err, ran = gh("pr", "edit", "7", "-R", "acme/widgets", "--body", "merged")
    assert rc == 1 and ran == [] and "changed since this run last read" in err


def test_concurrent_stale_edits_keep_the_saved_body_with_its_hash(tmp_path, monkeypatch):
    import threading
    import time
    from ttp import prread

    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    both = threading.Barrier(2)

    def live(real, args):
        text = threading.current_thread().name
        both.wait(timeout=5)
        if text == "B":
            time.sleep(0.05)   # A records its live body first
        return "acme/widgets#7", text

    write = prread.durable_write

    def ordered_write(path, text):
        if path.name != prread.STATE and threading.current_thread().name == "A":
            time.sleep(0.2)   # unlocked, the older live body overwrites the newer saved one
        write(path, text)

    monkeypatch.setattr(prread, "_gh_fetch", live)
    monkeypatch.setattr(prread, "durable_write", ordered_write)
    refused = []

    def edit():
        why = prread.gate_body_edit(["pr", "edit", "7", "--body", "mine"], "gh", None)
        refused.append(bool(why and "changed" in why))

    threads = [threading.Thread(name=n, target=edit) for n in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads) and refused == [True, True]
    assert (run / "pr-body-acme-widgets-7.md").read_text() == "B"
    assert prread.read_dict(run / prread.STATE) == {"acme/widgets#7": prread._body_hash("B")}
