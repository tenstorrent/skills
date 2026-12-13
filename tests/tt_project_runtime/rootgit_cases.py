# Root-checkout git tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): a task run's git (the harness's bin/git, then gitguard) never changes
# branches or commits in the project root, while the same commands in a worktree, a coordinator run's
# and plain reads pass.
from __future__ import annotations


def _root_git(p, tmp_path, *args, cwd=None, coordinator=False, task="7"):
    """Run the plugin's bin/git as a task run in `cwd` (default: the project root)."""
    import pathlib
    import ttp
    wrapper = pathlib.Path(ttp.__file__).resolve().parents[2] / "template" / "bin" / "git"
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")} | {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if task:
        run_env |= {"TTP_TASK": task, "TTP_PROJECT": str(p.base), "TTP_PYTHON": sys.executable}
    if coordinator:
        run_env["TTP_ROLE"] = "coordinator"
    return subprocess.run([str(wrapper), *args], cwd=str(cwd or p.root), env=run_env, capture_output=True, text=True)


def test_a_task_run_never_switches_branches_or_commits_in_the_project_root(env, tmp_path):
    p = make(env)
    _git_out(p.root, "config", "user.name", "t")
    _git_out(p.root, "config", "user.email", "t@t")
    head = _git_out(p.root, "rev-parse", "HEAD").strip()
    (p.root / "note.txt").write_text("x\n")
    for args in (("checkout", "-b", "ttp/t7-x"), ("switch", "-c", "ttp/t7-y"), ("switch", "-"), ("checkout", "-"),
                 ("checkout", "--detach", head), ("add", "note.txt"), ("commit", "-m", "x", "--allow-empty"),
                 ("rebase", "HEAD"), ("reset", "--hard"), ("-C", str(p.root), "checkout", "-b", "ttp/t7-z"),
                 ("-c", "alias.co=checkout", "co", "-b", "ttp/t7-w")):
        r = _root_git(p, tmp_path, *args)
        assert r.returncode == 1 and "project root" in r.stderr and "code task" in r.stderr, (args, r.stderr)
    assert _git_out(p.root, "rev-parse", "HEAD").strip() == head
    assert not _git_out(p.root, "branch", "--list", "ttp/t7-*").strip()
    # Reached from elsewhere with -C, or by a task run's cd, the root is the same root.
    r = _root_git(p, tmp_path, "-C", str(p.root), "commit", "-m", "x", "--allow-empty", cwd=tmp_path)
    assert r.returncode == 1 and "project root" in r.stderr
    sub = p.root / "sub"
    sub.mkdir()
    assert _root_git(p, tmp_path, "add", "note.txt", cwd=sub).returncode == 1


def test_a_root_run_commits_only_its_own_tt_project_notes_with_commit_only(env, tmp_path):
    p = make(env)
    notes = p.base / "t123"
    notes.mkdir(parents=True)
    (notes / "NOTES.md").write_text("n\n")
    for sub in ("harness", "state", "worktrees"):
        (p.base / sub).mkdir(exist_ok=True)
        (p.base / sub / "f.md").write_text("x\n")
    (p.root / "outside.md").write_text("x\n")
    for sub in ("harness", "state", "worktrees"):
        _git_out(p.root, "add", "-f", str(p.base / sub / "f.md"))
    _git_out(p.root, "add", "-f", str(notes / "NOTES.md"), "outside.md")
    (p.root / "link.md").symlink_to(notes / "NOTES.md")
    _git_out(p.root, "add", "-f", "link.md")
    head = _git_out(p.root, "rev-parse", "HEAD").strip()
    for args in (("commit", "--only", "-m", "x", "link.md"),
                 ("commit", "--only", "-m", "x", str(p.base / "State" / "f.md")),
                 ("commit", "-a", "-m", "x"), ("commit", "--amend", "-m", "x"), ("commit", "-p", "-m", "x"),
                 ("commit", "-m", "x", "--only", str(notes / "NOTES.md"), "--pathspec-from-file=f"),
                 ("commit", "-m", "x"), ("commit", "--only", "-m", "x"),
                 ("commit", "-o", "-mm", str(p.root / "outside.md"), str(notes / "NOTES.md")),
                 ("commit", "-o", "-Fm", str(p.root / "outside.md"), str(notes / "NOTES.md")),
                 ("commit", "--only", "-m", "x", str(p.base / "state.noindex" / "f.md")),
                 ("commit", "--only", "-m", "x", str(p.root / "outside.md")),
                 ("commit", "--only", "-m", "x", str(p.base)),
                 ("commit", "--only", "-m", "x", str(notes / ".." / ".." / "outside.md")),
                 ("commit", "--only", "-m", "x", str(p.base / "*")),
                 ("commit", "--only", "-m", "x", ":(top)outside.md"),
                 ("-c", "core.editor=true", "commit", "--only", "-m", "x", str(notes / "NOTES.md")),
                 *(("commit", "--only", "-m", "x", str(p.base / sub / "f.md")) for sub in ("harness", "state", "worktrees")),
                 ("checkout", "-b", "ttp/t7-x")):
        r = _root_git(p, tmp_path, *args)
        assert r.returncode == 1 and "project root" in r.stderr, (args, r.stderr)
    assert _git_out(p.root, "rev-parse", "HEAD").strip() == head
    (notes / "NOTES.md").write_text("changed\n")
    r = _root_git(p, tmp_path, "commit", "--only", "-m", "notes", str(notes / "NOTES.md"))
    assert r.returncode == 0, r.stderr
    assert _git_out(p.root, "show", "--name-only", "--format=", "HEAD").split() == [
        os.path.relpath(notes / "NOTES.md", p.root)]
    (notes / "NOTES.md").write_text("again\n")
    r = _root_git(p, tmp_path, "-C", str(p.root), "commit", "-qo", "-m", "notes", "--",
                  os.path.relpath(notes / "NOTES.md", p.root))
    assert r.returncode == 0, r.stderr
    # A message attached to its flag is the value, not a path (git reads -mX and -omX that way).
    for flag in ("-mnotes", "-omnotes"):
        (notes / "NOTES.md").write_text(flag + "\n")
        r = _root_git(p, tmp_path, "commit", "-o", flag, str(notes / "NOTES.md"))
        assert r.returncode == 0, (flag, r.stderr)


def test_a_root_run_stages_and_commits_a_new_tt_project_notes_file(env, tmp_path):
    p = make(env)
    notes = p.base / "t123"
    notes.mkdir(parents=True)
    new = notes / "NOTES.md"
    new.write_text("n\n")
    # Without the add, commit --only cannot see the untracked file.
    assert _root_git(p, tmp_path, "commit", "--only", "-m", "n", str(new)).returncode != 0
    r = _root_git(p, tmp_path, "add", "-f", "--", str(new))
    assert r.returncode == 0, r.stderr
    r = _root_git(p, tmp_path, "commit", "--only", "-m", "n", str(new))
    assert r.returncode == 0, r.stderr
    rel = os.path.relpath(new, p.root)
    assert _git_out(p.root, "show", "--name-only", "--format=", "HEAD").split() == [rel]
    # A relative path from inside tt-project/ or under -C passes the same way; a folder does not.
    (notes / "run.sh").write_text("x\n")
    assert _root_git(p, tmp_path, "add", "-f", "t123/run.sh", cwd=p.base).returncode == 0
    assert _root_git(p, tmp_path, "-C", str(p.base), "add", "--force", "--", "t123/NOTES.md").returncode == 0
    # A folder of notes is refused by name, not as a branch change in the project root.
    for args, cwd in ((("add", "-f", "t123"), p.base), (("add", "-f", str(notes)), None),
                      (("add", "-f", "--", str(new), str(notes)), None)):
        r = _root_git(p, tmp_path, *args, cwd=cwd)
        assert r.returncode == 1 and "give file paths, not a directory:" in r.stderr, (args, r.stderr)
        assert "project root" not in r.stderr


def test_a_root_run_add_outside_tt_project_notes_stays_refused(env, tmp_path):
    p = make(env)
    notes = p.base / "t123"
    notes.mkdir(parents=True)
    (notes / "NEW.md").write_text("n\n")
    for sub in ("harness", "state", "worktrees"):
        (p.base / sub).mkdir(exist_ok=True)
        (p.base / sub / "f.md").write_text("x\n")
    (p.root / "outside.md").write_text("x\n")
    (p.root / "link.md").symlink_to(notes / "NEW.md")
    head = _git_out(p.root, "rev-parse", "HEAD").strip()
    ok = str(notes / "NEW.md")
    for args in (("add", "-A"), ("add", "."), ("add", "-u"), ("add", "-p"), ("add", "--all", "--", ok),
                 ("add", "-f", "-fA", ok), ("add", "-f"), ("add", "-f", "--"), ("add", "--pathspec-from-file=f"),
                 ("add", "-f", "--", ok, "outside.md"), ("add", "-f", str(p.root / "outside.md")),
                 ("add", "-f", str(p.base)), ("add", "-f", "--", str(notes / "*")), ("add", "-f", ":(top)outside.md"),
                 ("add", "-f", str(notes / ".." / ".." / "outside.md")), ("add", "-f", "link.md"),
                 ("-c", "core.hooksPath=x", "add", "-f", ok),
                 *(("add", "-f", str(p.base / sub / "f.md")) for sub in ("harness", "state", "worktrees")),
                 ("stage", ok), ("rm", "-f", ok), ("mv", ok, str(notes / "B.md")), ("update-index", "--add", ok),
                 ("checkout", "-b", "ttp/t7-x"), ("reset", "--hard"), ("rebase", "HEAD")):
        r = _root_git(p, tmp_path, *args)
        assert r.returncode == 1 and "project root" in r.stderr, (args, r.stderr)
    assert _git_out(p.root, "rev-parse", "HEAD").strip() == head
    assert "NEW.md" not in _git_out(p.root, "diff", "--cached", "--name-only")


def test_the_same_git_commands_pass_in_a_worktree_for_a_coordinator_run_and_as_reads(env, tmp_path):
    p = make(env)
    wt = p.base / "worktrees" / "t7"
    _git_out(p.root, "worktree", "add", "-q", "-b", "ttp/t7-x", str(wt))
    (wt / "a.txt").write_text("a\n")
    for args in (("add", "a.txt"), ("commit", "-qm", "a"), ("checkout", "-q", "-b", "ttp/t7-y"),
                 ("switch", "-q", "ttp/t7-x"), ("rebase", "-q", "ttp/t7-y")):
        r = _root_git(p, tmp_path, *args, cwd=wt)
        assert r.returncode == 0, (args, r.stderr)
    # A path restore, a read and a branch listing change no branch in the root.
    (p.root / "note.txt").write_text("x\n")
    for args in (("checkout", "--", "note.txt"), ("status", "--short"), ("branch", "--list"), ("log", "-1")):
        r = _root_git(p, tmp_path, *args)
        assert "project root" not in r.stderr, (args, r.stderr)
    # No task: not a run's git. The coordinator's runs are not this guard's.
    r = _root_git(p, tmp_path, "checkout", "-q", "-b", "ttp/t7-c", task=None)
    assert r.returncode == 0, r.stderr
    _git_out(p.root, "checkout", "-q", "-")
    r = _root_git(p, tmp_path, "checkout", "-q", "-b", "ttp/t7-d", coordinator=True)
    assert "project root" not in r.stderr


def test_a_continues_follow_up_keeps_the_kind_the_coordinator_set(env):
    from ttp import chaincap, coordinator as coord
    from ttp.db import continues_id
    p = make(env)
    parent = p.db.add_task("Gather facts", "code: read the logs", kind="work", tier="light", origin="coordinator")
    p.db.update_task(parent, status="failed")
    assert chaincap.hop_kind(p.db.task(parent), {"kind": "work"}) == "work"
    coord.apply(p, [{"type": "task_add", "title": "Gather facts again", "kind": "work", "continues": parent,
                     "spec": "code: read the logs again"}])
    (new,) = p.db.q("SELECT * FROM tasks WHERE title='Gather facts again'")
    assert new["kind"] == "work" and continues_id(new) == parent
