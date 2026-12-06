# Placeholder tests (placeholders.py: `#ACTION<n>` and template tokens in a coordinator reply or notify) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there):
# helpers, fixtures and imports come from that file. Add new placeholder tests here.
from __future__ import annotations


def _ph_task(title="t"):
    return {"type": "task_add", "title": title, "spec": "x", "kind": "work", "tier": "light", "priority": 3}


def _ph_posted(p):
    return [m["text"] for m in p.db.q("SELECT text FROM messages WHERE direction='out' ORDER BY id")]


@pytest.mark.parametrize("kind", ["reply", "notify"])
def test_action_placeholder_is_filled_with_the_batch_tasks_id(env, kind):
    from ttp import coordinator as coord
    p = make(env)
    p.set_config("links.web_base", "https://example.org/app")
    p.db.post("in", "an earlier chat message")   # its id overlaps the new task id
    extra = {"chat": "c1"} if kind == "reply" else {}
    probs = coord.apply(p, [_ph_task(), {"type": kind, "text": "Task #ACTION0 is queued.", **extra}])
    tid = p.db.q("SELECT id FROM tasks ORDER BY id DESC LIMIT 1")[0]["id"]
    out = _ph_posted(p)
    assert probs == [], probs
    assert len(out) == 1 and "ACTION" not in out[0] and f"[Task #{tid}](http" in out[0], out


@pytest.mark.parametrize("kind", ["reply", "notify"])
def test_action_placeholder_is_filled_when_the_reply_is_listed_before_its_task_add(env, kind):
    from ttp import coordinator as coord
    p = make(env)
    extra = {"chat": "c1"} if kind == "reply" else {}
    probs = coord.apply(p, [{"type": kind, "text": "Task #ACTION1 is queued.", **extra}, _ph_task()])
    tid = p.db.q("SELECT id FROM tasks ORDER BY id DESC LIMIT 1")[0]["id"]
    assert probs == [], probs
    assert f"Task #{tid}" in _ph_posted(p)[0] and "ACTION" not in _ph_posted(p)[0]


@pytest.mark.parametrize("kind", ["reply", "notify"])
def test_action_placeholder_of_a_rejected_task_add_refuses_the_text(env, kind):
    from ttp import coordinator as coord
    p = make(env)
    extra = {"chat": "c1"} if kind == "reply" else {}
    bad = dict(_ph_task(), priority=9, kind="nonsense")
    probs = coord.apply(p, [bad, {"type": kind, "text": "Task #ACTION0 is queued.", **extra}])
    refused = [x for x in probs if x.startswith(kind) and "#ACTION0" in x]
    assert refused and "not applied" in refused[0], probs
    assert not _ph_posted(p)


def test_action_placeholder_naming_no_task_add_refuses_the_reply(env):
    from ttp import coordinator as coord
    p = make(env)
    for n in (0, 7):   # action 0 is the reply itself; 7 is past the batch
        probs = coord.apply(p, [{"type": "reply", "chat": "c1", "text": f"Task #ACTION{n} is queued."}])
        assert any(f"#ACTION{n}" in x and "no task_add" in x for x in probs), probs
    assert not _ph_posted(p)


def test_other_unfilled_template_tokens_are_refused_but_quoted_code_is_not(env):
    from ttp import coordinator as coord
    p = make(env)
    for text in ("Task <id> is queued.", "Task %s is queued.", "Task {task} is queued."):
        probs = coord.apply(p, [{"type": "reply", "chat": "c1", "text": text}])
        assert probs and "unfilled template token" in probs[0], (text, probs)
        probs = coord.apply(p, [{"type": "notify", "text": text}])
        assert probs and "unfilled template token" in probs[0], (text, probs)
    assert not _ph_posted(p)
    ok = coord.apply(p, [{"type": "reply", "chat": "c1",
                          "text": 'Run `ttp config <project> <key> <value>`; the word "#ACTION" in quotes, '
                                  '`#ACTION0`, a set {1, 2} and a draft for <name> stay literal.'}])
    assert ok == [] and "#ACTION0" in _ph_posted(p)[0], (ok, _ph_posted(p))


def test_an_unmatched_fence_does_not_hide_a_placeholder_but_an_indented_code_fence_does(env):
    from ttp import coordinator as coord
    p = make(env)
    for text in ("Unmatched fence:\n```\nTask #ACTION0", "[Task #ACTION0](https://example.com)"):
        bad = coord.apply(p, [{"type": "reply", "chat": "c1", "text": text}])
        assert any("#ACTION0" in x for x in bad), (text, bad)
    assert not _ph_posted(p)
    ok = coord.apply(p, [{"type": "reply", "chat": "c1", "text": "    ```\n    Task #ACTION0\n    ```"}])
    assert ok == [] and "#ACTION0" in _ph_posted(p)[0], (ok, _ph_posted(p))



@pytest.mark.parametrize("kind", ["reply", "notify"])
def test_an_open_ask_quoted_into_a_message_keeps_its_placeholder_and_is_not_refused(env, kind):
    from ttp import coordinator as coord, coordprecheck
    p = make(env)
    ask = p.db.post("out", "Open <id> or task #ACTION0?", chat=None, kind="ask", severity="high")
    p.db.x("UPDATE messages SET ref='blocking:restriction' WHERE id=?", (ask,))
    action = {"type": kind, "text": f"Ask {ask} is still open."}
    if kind == "reply":
        action["chat"] = "c1"
    assert coordprecheck.problems(p, [_ph_task(), action]) == []
    probs = coord.apply(p, [_ph_task(), action])
    assert probs == [] and "Open <id> or task #ACTION0?" in _ph_posted(p)[-1], (probs, _ph_posted(p))


def test_the_structured_output_precheck_refuses_a_placeholder_in_the_same_turn(env, tmp_path, monkeypatch):
    from ttp import coordprecheck
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    run = tmp_path / "precheck"
    run.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    reply = {"type": "reply", "chat": "c1", "text": "Task #ACTION0 is queued."}
    good = {"tool_input": {"actions": [_ph_task(), reply]}}
    assert coordprecheck.refusal(good) is None
    bad = {"tool_input": {"actions": [dict(_ph_task(), kind="nonsense"), reply]}}
    why = coordprecheck.refusal(bad)
    assert why and "#ACTION0" in why, why



def test_action_placeholder_uses_the_normalized_action_type(env):
    from ttp import coordinator as coord
    p = make(env)
    old = p.db.add_task("Fix the parser", "Fix it.", kind="code")
    p.db.update_task(old, status="done")
    update = {"type": "task_update", "id": old, "pr_branch": "fix-parser-2"}
    reply = {"type": "reply", "chat": "c1", "text": "Task #ACTION0 is queued."}
    probs = coord.apply(p, [update, reply])
    new = p.db.one("SELECT id FROM tasks WHERE id > ?", (old,))
    assert probs == [] and new, (probs, new)
    assert f"Task #{new['id']}" in _ph_posted(p)[0]

    p = make(env)
    old = p.db.add_task("t", "x", kind="work")
    before = [r["id"] for r in p.db.q("SELECT id FROM tasks")]
    probs = coord.apply(p, [_ph_task(), reply])
    assert any("#ACTION0" in x and "no task_add" in x for x in probs), probs
    assert [r["id"] for r in p.db.q("SELECT id FROM tasks")] == before


def test_a_malformed_action_at_the_placeholder_index_refuses_the_reply():
    from ttp import placeholders
    with pytest.raises(ValueError) as e:
        placeholders.filled("Task #ACTION0", ["not an action"], {})
    assert "#ACTION0" in str(e.value) and "no task_add" in str(e.value)


def test_precheck_defers_a_late_application_rejection_to_apply(env):
    from ttp import coordinator as coord, coordprecheck
    p = make(env)
    actions = [_ph_task(), {"type": "reply", "chat": "c1", "text": "Task #ACTION0 is queued."}]
    assert coordprecheck.problems(p, actions) == []
    probs = coord.apply(p, actions, skip_actions={0})
    assert any("#ACTION0" in x and "not applied" in x for x in probs), probs
    assert not _ph_posted(p)


@pytest.mark.parametrize("kind", ["reply", "notify"])
def test_a_two_part_message_naming_an_action_is_sent_in_part_order(env, kind):
    from ttp import coordinator as coord
    p = make(env)
    extra = {"chat": "c1"} if kind == "reply" else {}
    first = {"type": kind, "text": "Part 1/2: added task #ACTION2. Details below:", **extra}
    actions = [first, {"type": kind, "text": "Part 2/2: the rest", **extra}, _ph_task()]
    assert [i for i, _ in coord._application_order(actions)] == [2, 0, 1]
    probs = coord.apply(p, actions)
    tid = p.db.q("SELECT id FROM tasks ORDER BY id DESC LIMIT 1")[0]["id"]
    out = _ph_posted(p)
    assert probs == [] and len(out) == 2, (probs, out)
    assert out[0].startswith("Part 1/2") and f"task #{tid}" in out[0] and out[1].startswith("Part 2/2"), out


def test_an_ask_user_placeholder_is_filled_and_a_template_token_is_refused(env):
    from ttp import coordinator as coord, coordprecheck
    p = make(env)
    p.db.x("UPDATE messages SET handled=1 WHERE direction='in'")
    ask = {"type": "ask_user", "text": "Merge the fix from task #ACTION1?", "severity": "high", "blocking": "merge",
           "recommendation": "yes, once task #action1 passes"}
    assert coordprecheck.problems(p, [ask, _ph_task()]) == []
    probs = coord.apply(p, [ask, _ph_task()])
    tid = p.db.q("SELECT id FROM tasks ORDER BY id DESC LIMIT 1")[0]["id"]
    sent = p.db.one("SELECT text FROM messages WHERE kind='ask' ORDER BY id DESC LIMIT 1")
    assert probs == [] and sent and "#ACTION" not in sent["text"].upper(), (probs, sent)
    assert sent["text"].count(f"task #{tid}") == 2, sent["text"]

    bad = dict(ask, text="Merge task <id>?", recommendation="yes")
    assert [i for i, why in coordprecheck.problems(p, [bad]) if "<id>" in why] == [0]
    probs = coord.apply(p, [bad])
    assert any(x.startswith("ask_user") and "<id>" in x for x in probs), probs
    assert p.db.one("SELECT text FROM messages WHERE kind='ask' ORDER BY id DESC LIMIT 1") == sent


def test_an_action_placeholder_keeps_the_matched_prefix_case():
    from ttp import placeholders
    assert placeholders.has_action("see #action0")
    assert placeholders.filled("See task #action0.", [{"type": "task_add"}], {0: 7}) == "See task #7."
    assert placeholders.filled("See _task #ACTION0_.", [{"type": "task_add"}], {0: 7}) == "See _task #7_."
    assert placeholders.filled("Task #ACTION0 is queued.", [{"type": "task_add"}], {0: 12}) == "Task #12 is queued."


def test_waits_on_ask_new_names_the_ask_listed_before_it_when_messages_move(env):
    import json
    from ttp import anchors, coordinator as coord
    p = make(env)
    p.db.x("UPDATE messages SET handled=1 WHERE direction='in'")
    tid = p.db.add_task("needs access", "x", kind="work")
    ask = {"type": "ask_user", "severity": "high", "blocking": "merge", "recommendation": "yes"}
    actions = [dict(ask, text="Merge the parser fix?"), dict(ask, text="Merge the docs fix?"),
               {"type": "task_update", "id": tid, "status": "blocked", "text": "needs access", "waits_on": "ask:new"},
               {"type": "reply", "chat": "c1", "text": "Queued task #ACTION4."}, _ph_task()]
    probs = coord.apply(p, actions)
    asks = [r["id"] for r in p.db.q("SELECT id FROM messages WHERE kind='ask' ORDER BY id")]
    labels = json.loads(p.db.task(tid)["labels"] or "[]")
    assert probs == [] and len(asks) == 2 and anchors.label("ask", str(asks[1])) in labels, (probs, asks, labels)


def test_a_reordered_reply_passes_only_unapplied_actions_to_the_onhost_check(env, monkeypatch):
    from ttp import coordinator as coord
    p = make(env)
    seen = []
    original = coord._onhost_checked

    def checked(project, text, chat, action, rest, *args):
        seen.append(rest)
        return original(project, text, chat, action, rest, *args)

    monkeypatch.setattr(coord, "_onhost_checked", checked)
    probs = coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Task #ACTION1 is queued."}, _ph_task()])
    assert probs == [] and seen == [[]], (probs, seen)

    seen.clear()
    ordinary = {"type": "reply", "chat": "c1", "text": "An ordinary reply keeps its place."}
    probs = coord.apply(p, [ordinary, _ph_task("later")])
    assert probs == [] and len(seen) == 1 and [i for i, _ in seen[0]] == [1], (probs, seen)
