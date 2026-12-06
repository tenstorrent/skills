# `ttp task list` tests (cli.list_tasks) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file. Add new task
# list tests here.
from __future__ import annotations


def _tl_three(p):
    """Three tasks: a blocked work task waiting on a queued code task, and a review that asked for changes."""
    code = p.db.add_task("build it", "the code spec", kind="code", tier="light", origin="user")
    work = p.db.add_task("use it", "the work spec", kind="work", tier="light", origin="user")
    p.db.update_task(work, status="blocked", blocked_reason=f"needs #{code}", depends_on=json.dumps([code]))
    review = p.db.add_task("check it", "the review spec", kind="review", tier="light", origin="user")
    p.db.update_task(review, status="failed", result=json.dumps({"status": "changes_needed"}))
    return code, work, review


def _tl(capsys, *args):
    from ttp import cli
    cli.main(["task", "demo", "list", *args])
    return capsys.readouterr()


def test_task_list_fields_returns_the_asked_columns_of_every_task_in_one_read_and_full_the_whole_record(
        env, capsys, monkeypatch):
    """--fields gives the asked columns (the shown status) of each task from one read-only connection, with
    no subprocess and no read through the project's own DB; --full the whole record; plain --json keeps
    its rows as they were."""
    import subprocess
    from ttp import db as dbmod
    p = make(env)
    code, work, review = _tl_three(p)
    asked = "id,status,kind,title,spec,depends_on,blocked_reason"

    def refused(*_a, **_k):
        raise AssertionError("no subprocess for a --fields list")
    read, q = [], dbmod.DB.q
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", refused)
        m.setattr(dbmod.DB, "q", lambda self, sql, args=(): read.append(sql) or q(self, sql, args))
        rows = json.loads(_tl(capsys, "--json", "--fields", asked).out)
    assert not [sql for sql in read if "FROM tasks" in sql], read
    assert [set(r) for r in rows] == [set(asked.split(","))] * 3
    assert [(r["id"], r["status"], r["kind"], r["spec"]) for r in rows] == [
        (review, "changes_needed", "review", "the review spec"), (work, "blocked", "work", "the work spec"),
        (code, "queued", "code", "the code spec")]
    assert rows[1]["blocked_reason"] == f"needs #{code}" and json.loads(rows[1]["depends_on"]) == [code]
    full = json.loads(_tl(capsys, "--json", "--full").out)
    cols = [c["name"] for c in p.db.q("PRAGMA table_info(tasks)")]
    assert [list(r) for r in full] == [cols] * 3 and full[2]["spec"] == "the code spec" and full[0]["status"] == "changes_needed"
    plain = json.loads(_tl(capsys, "--json").out)
    assert [list(r) for r in plain] == [["id", "status", "kind", "tier", "title"]] * 3


def test_task_list_filters_on_open_status_and_kind_and_refuses_unknown_fields(env, capsys):
    """--status open is every task not done, failed or cancelled, beside named statuses; --kind narrows to one
    kind; both go with plain output too. An unknown field is refused with the valid ones, and the new
    options go only with list and --json."""
    from ttp import cli
    p = make(env)
    code, work, review = _tl_three(p)
    p.db.update_task(p.db.add_task("done one", "s", kind="code", tier="light", origin="user"), status="done")
    assert [r["id"] for r in json.loads(_tl(capsys, "--json", "--status", "open", "--fields", "id").out)] == [work, code]
    assert [r["id"] for r in json.loads(_tl(capsys, "--json", "--status", "open,changes_needed").out)] == [review, work, code]
    assert [line.split("\t")[0] for line in _tl(capsys, "--kind", "code", "--status", "open").out.splitlines()] == [f"#{code}"]
    out = _tl(capsys, "--json", "--kind", "code")
    assert len(json.loads(out.out)) == 2 and out.err == ""
    for args, said in ((["list", "--json", "--fields", "id,bogus"], "unknown field(s): bogus; known: id, "),
                       (["list", "--fields", "id"], "--fields and --full need --json"),
                       (["list", "--json", "--fields", "id", "--full"], "do not go together"),
                       (["show", str(code), "--full"], "go with list"),
                       (["list", "--kind", "cod"], "--kind must be one of question, code,")):
        with pytest.raises(SystemExit) as e:
            cli.main(["task", "demo", *args])
        err = capsys.readouterr().err
        assert e.value.code == 2 and said in err, err
    cli.main(["task", "demo", "add", "default kind", "--spec", "s"])
    assert p.db.q("SELECT kind FROM tasks ORDER BY id DESC LIMIT 1")[0]["kind"] == "work"


def test_task_list_full_hides_model_provider_and_spend_from_a_blind_review(env, monkeypatch, capsys):
    """A blind review reading whole task records sees no model, provider, effort or spend, as `task show` hides them."""
    p = make(env)
    tid = p.db.add_task("opus did this", "a spec naming opus", kind="code", tier="light", origin="user")
    p.db.update_task(tid, model="claude-opus-5-5", provider="claude", spent_usd=1.5)
    assert "opus" in _tl(capsys, "--json", "--full").out
    monkeypatch.setenv("TTP_BLIND", "1")
    out = _tl(capsys, "--json", "--full").out
    row = json.loads(out)[0]
    assert "opus" not in out.lower() and not {"model", "provider", "spent_usd"} & set(row) and row["id"] == tid
