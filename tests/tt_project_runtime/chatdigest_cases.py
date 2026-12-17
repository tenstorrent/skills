# Chat digest: routine coordinator posts batched per chat (runtime/ttp/chatdigest.py) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations


def _cd_ids(p, *ids):
    """Tasks with these ids, so a status line naming them names real tasks (a reply naming an id
    of nothing is rejected)."""
    for n in ids:
        p.db.x("INSERT INTO tasks(id,created,title,spec) VALUES(?,?,?,?)", (n, 0, f"t{n}", ""))


def _cd_out(p, chat="c1"):
    return [m["text"] for m in p.db.q("SELECT text FROM messages WHERE direction='out' AND chat=? ORDER BY id",
                                      (chat,))]


def test_ack_progress_and_forecast_correction_replies_wait_for_the_digest(env, monkeypatch):
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    n = p.db.add_task("soak the cache", "s", origin="user")   # a bare id must be a task of this project
    routine = ["Got it, on it.",
               f"#{n} is queued for a worker; expected finish 14:10 PST.",
               f"Correction: #{n} needs two passes on the checks queue, not one.",
               f"#{n} still waits on the checks queue, which runs 4 at a time."]
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": t} for t in routine], turn=1)
    assert _cd_out(p) == []
    held = p.db.kv(chatdigest.KV)["held"]["c1"]
    assert [h["text"] for h in held] == routine   # kept whole, never dropped
    assert [h["why"] for h in held] == ["ack", "progress", "forecast correction", "progress"]
    assert any("chat digest:" in n for n in p.db.kv(coord.NOTES_KEY, []))   # the coordinator hears of it
    assert chatdigest.counts(p.db)["c1"] == {"sent": 0, "held": 4, "digests": 0, "deduped": 0,
                                               "waiting": 4}


def test_results_decisions_outages_and_asks_go_at_once(env, monkeypatch):
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    tid = p.db.add_task("t", "s", kind="work", status="done")
    important = [{"type": "reply", "chat": "c1", "text": f"#{tid} finished: the suite passes at 1a2b3c."},
                 {"type": "reply", "chat": "c1", "text": "I decided to run the soak on the spare host; say if you "
                                                       "want the other one."},
                 {"type": "reply", "chat": "c1", "text": "The build host is down since 09:10 PST."},
                 {"type": "reply", "chat": "c1", "text": "Which branch should the release use?"},
                 {"type": "reply", "chat": "c1", "text": "On it.", "delivers": [f"#{tid}"]}]
    coord.apply(p, important, turn=1)
    assert _cd_out(p) == [a["text"] for a in important]
    assert chatdigest.counts(p.db)["c1"]["sent"] == 5 and not ((p.db.kv(chatdigest.KV) or {}).get("held") or {}).get("c1")
    # A high notify always goes; a routine one waits like a reply.
    coord.apply(p, [{"type": "notify", "text": "Still waiting on the queue.", "severity": "high"},
                    {"type": "notify", "text": "Still waiting on the queue.", "severity": "low"}], turn=2)
    alerts = p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='alert'")
    assert [m["text"] for m in alerts] == ["Still waiting on the queue."]
    assert chatdigest.counts(p.db)["all"]["held"] == 1


def test_a_reply_to_the_users_question_goes_at_once(env, monkeypatch):
    from ttp import coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    for i in range(12):   # the task the texts below name (#12) exists, so its reference has a link
        p.db.add_task(f"task {i + 1}", "s", origin="user")
    p.db.post("in", "where is #12 now", chat="c1")
    p.db.post("in", "is #12 still queued?", chat="c1")
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "#12 is queued for a worker, ETA 14:10 PST."}], turn=1)
    assert _cd_out(p) == ["#12 is queued for a worker, ETA 14:10 PST."]


def test_the_status_footer_leaves_a_sent_post_for_the_digest(env, monkeypatch):
    from ttp import chatdigest, coordinator as coord, onhost
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    tid = p.db.add_task("power cycle the box", "s", kind="work", status="queued", reply_chat="c1",
                        labels=["resource:box1-device"])
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Power cycling box1 now, nothing else touches it.",
                     "owners": [tid]}], turn=1)
    (got,) = _cd_out(p)
    assert onhost.MARK in got and "Status now:" not in got   # the honesty mark stays, the footer goes
    (held,) = p.db.kv(chatdigest.KV)["held"]["c1"]
    assert held["why"] == "status footer" and f"#{tid}: queued for a worker" in held["text"]


def test_the_digest_goes_at_most_every_n_hours_and_only_with_content(env, monkeypatch):
    from ttp import chatdigest
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_h", 2)
    cfg, t0 = p.config(), 1_800_000_000.0
    assert chatdigest.flush(p, cfg, t0) == []   # nothing held: no digest
    chatdigest.hold(p.db, "c1", "#12 is queued for a worker.", "progress", t0)
    chatdigest.hold(p.db, "c1", "Got it.", "ack", t0 + 600)
    assert chatdigest.flush(p, cfg, t0 + 3600) == []   # the oldest waited 1 h of 2
    [mid] = chatdigest.flush(p, cfg, t0 + 2 * 3600)
    text = p.db.one("SELECT text, chat FROM messages WHERE id=?", (mid,))
    assert text["chat"] is None and text["text"].startswith("Digest: 2 routine updates since ")
    assert "#12 is queued for a worker." in text["text"] and "Got it." in text["text"]
    chatdigest.hold(p.db, "c1", "#13 is queued.", "progress", t0 + 2 * 3600 + 60)
    assert chatdigest.flush(p, cfg, t0 + 3 * 3600 + 120) == []   # 2 h since the last digest not yet passed
    assert len(chatdigest.flush(p, cfg, t0 + 4 * 3600 + 60)) == 1
    assert chatdigest.counts(p.db)["c1"] == {"sent": 0, "held": 3, "digests": 2, "waiting": 0, "deduped": 0}


def test_the_digest_stays_in_the_web_app(env, monkeypatch):
    """The digest is recorded for the web app only: no chat, the quiet
    channel, so no relay delivers it; it names the chat it was for."""
    from ttp import alerts, chatdigest
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_h", 2)
    t0 = 1_800_000_000.0
    chatdigest.hold(p.db, "c1", "#12 is queued for a worker.", "progress", t0)
    [mid] = chatdigest.flush(p, p.config(), t0 + 2 * 3600)
    m = p.db.one("SELECT * FROM messages WHERE id=?", (mid,))
    assert m["chat"] is None and m["channel"] == alerts.QUIET and "(for chat c1)" in m["text"]
    assert "#12 is queued for a worker." in m["text"] and _cd_out(p) == []
    assert not p.db.unread_for_chat("c1", 0)   # no relay delivers it


def test_a_held_reminder_keeps_its_full_command_in_the_digest(env, monkeypatch):
    from ttp import chatdigest
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    cmd = "Still waiting for you to run `gh auth login --hostname github.com --git-protocol ssh` " + "x" * 400
    chatdigest.hold(p.db, "c1", cmd, "progress", 1_800_000_000.0)
    [mid] = chatdigest.flush(p, p.config(), 1_800_000_000.0 + 4 * 3600)
    assert cmd in p.db.one("SELECT text FROM messages WHERE id=?", (mid,))["text"]


def test_with_the_digest_off_every_post_goes_at_once(env, monkeypatch):
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_h", 0)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Got it."}], turn=1)
    assert _cd_out(p) == ["Got it."] and chatdigest.counts(p.db) == {}


def test_an_unacted_must_act_item_reaches_the_digest_not_the_chat(env, monkeypatch):
    """The overdue promise ignored for two turns: the update from the records waits in c1's digest."""
    from ttp import chatdigest, mustact
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p, d, ev, o, turn, told, check = _must_act_setup(env, monkeypatch)
    turn([{"type": "noop"}])
    turn([{"type": "noop"}])
    assert p.db.q("SELECT id FROM messages WHERE direction='out' AND text LIKE 'Automatic%'") == []
    (held,) = p.db.kv(chatdigest.KV)["held"]["c1"]
    assert "promise overdue" in held["text"] and held["why"] == "must-act not acted on"
    assert told and told[0][2] == f"must-act:{ev['fingerprint']}"
    [mid] = chatdigest.flush(p, p.config(), held["ts"] + 3 * 3600)
    assert "promise overdue" in p.db.one("SELECT text FROM messages WHERE id=?", (mid,))["text"]


def test_only_a_whole_acknowledgement_waits_as_an_ack_and_a_fact_after_an_ack_word_goes_at_once(env):
    from ttp import chatdigest
    p = make(env)
    for t in ("Got it, on it.", "Thanks, looking into it now.", "I\u2019m on it.", "Ack, investigating now.",
              "_On it._", "Working on it.", "Let me check.", "On it, will update shortly."):
        assert chatdigest.why_hold(p.db, t, {"type": "reply"}, "c1") == "ack", t
    for t in ("Thanks, the stream is live again after a restart.", "Yes, the encoder crashed; restarting it now.",
              "Ok, \u043f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u0442\u0438\u043b."):   # a word in another script
        assert chatdigest.why_hold(p.db, t, {"type": "reply"}, "c1") == "", t


def test_promises_claims_and_steps_for_the_user_go_at_once_and_are_tracked(env, monkeypatch):
    """A post that commits to a time, carries claims or asks the user to act is never held: a held promise
    would skip promise tracking, and a held ask would leave the user's step unseen for hours."""
    from ttp import chatdigest, coordinator as coord, obligations
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    posts = ["Got it; I'll send the table by 02:00 PST.",
             "Queued for a worker, ETA 02:10 PST.",
             "Correction: the ETA is now 15:40 PST, not 14:10 PST.",
             "Waiting on your sign-in: run `gh auth login` on your laptop, then reply here.",
             "Still waiting: run `make setup` in your checkout so the worker can start."]
    for t in posts:
        assert chatdigest.why_hold(p.db, t, {"type": "reply"}, "c1") == "", t
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": posts[0]}], turn=1)
    assert _cd_out(p) == [posts[0]]
    assert [o for o in obligations.items(p.db) if (o.get("promise") or {}).get("due")]   # tracked as a promise
    claims = {"type": "reply", "chat": "c1", "text": "#12 still waits on the checks queue.",
              "claims": [{"text": "#12 waits on the checks queue", "expect": "true"}]}
    assert chatdigest.why_hold(p.db, claims["text"], claims, "c1") == ""


def test_an_unacted_outage_item_reaches_the_chat_at_once(env, monkeypatch):
    """A must-act item about an outage, ignored for two turns, is posted to its chat at once, not held."""
    from ttp import chatdigest, mustact, obligations
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p, d, ev, o, turn, told, check = _must_act_setup(env, monkeypatch)
    st = p.db.kv(obligations.KV)
    st["items"][mustact.item(ev)["key"]]["text"] += " The build host is down."
    p.db.set_kv(obligations.KV, st)
    turn([{"type": "noop"}])
    turn([{"type": "noop"}])
    assert p.db.q("SELECT id FROM messages WHERE direction='out' AND chat='c1' AND text LIKE 'Automatic%'")
    assert not ((p.db.kv(chatdigest.KV) or {}).get("held") or {}).get("c1")
    assert told and "told model-free" in told[0][1]


def test_an_unacted_queue_wait_reaches_no_chat(env):
    """A qwait item nobody acted on is raised again at its next mark; it never becomes a chat message."""
    from ttp import mustact, queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    queuewait.scan(p, QW_CFG, now, host)
    ev = _qw_events(p)[0]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    mustact.settle(p, [ev["id"]], [{"type": "noop"}], [0], now)
    mustact.settle(p, [ev["id"]], [{"type": "noop"}], [0], now + 60)
    assert p.db.q("SELECT id FROM messages WHERE direction='out'") == []


def test_a_chat_can_set_its_own_digest_hours_and_a_high_floor_elsewhere_hides_nothing(env, monkeypatch):
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_chats", {"c2": 0})
    assert chatdigest.every_s(p.config(), "c1") == 3 * 3600 and chatdigest.every_s(p.config(), "c2") == 0
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Got it."},
                    {"type": "reply", "chat": "c2", "text": "Got it."}], turn=1)
    assert _cd_out(p, "c1") == [] and _cd_out(p, "c2") == ["Got it."]


def _cd_chats(p, *ids):
    import time
    for c in ids:
        p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES(?,?,?,?,0)",
               (c, time.time(), None, time.time()))


def test_a_status_goes_at_most_once_per_gap_and_answers_asks_and_outages_still_go(env, monkeypatch):
    """cells: chat_interval. A second status within coordinator.chat_status_gap_h waits for the digest; an
    answer to the user's question and an outage go at once; after the gap a status goes again."""
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_ids(p, 40, 41, 42)
    assert chatdigest.status_gap_s(p.config(), "c1") == 3600
    first, second = ("Backlog: 12 tasks open, 3 queued; #40 done.", "Backlog: 11 tasks open, 4 queued; #41 done.")
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": first}], turn=1)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": second}], turn=2)
    assert _cd_out(p) == [first]
    assert [h["why"] for h in p.db.kv(chatdigest.KV)["held"]["c1"]] == ["status gap"]
    assert any("chat_status_gap_h" in n for n in p.db.kv(coord.NOTES_KEY, []))
    p.db.post("in", "how many tasks are left?", chat="c1")
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "11 tasks left, 4 queued."}], turn=3)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "The build host is down; 11 tasks wait for it."}], turn=4)
    assert _cd_out(p)[1:] == ["11 tasks left, 4 queued.", "The build host is down; 11 tasks wait for it."]
    st = p.db.kv(chatdigest.KV)
    st["status"]["c1"] -= 3601
    p.db.set_kv(chatdigest.KV, st)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Backlog: 9 tasks open, 2 queued; #42 done."}], turn=5)
    assert _cd_out(p)[-1] == "Backlog: 9 tasks open, 2 queued; #42 done."
    p.set_config("coordinator.chat_status_gap_chats", {"c1": 0})
    assert chatdigest.status_gap_s(p.config(), "c1") == 0 and chatdigest.status_gap_s(p.config(), "c2") == 3600


def test_a_near_repeat_to_another_chat_of_the_user_is_not_sent_within_the_hour(env, monkeypatch):
    """cells: cross_chat_dedupe."""
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_ids(p, 40)
    status = "Backlog: 12 tasks open, 3 queued; #40 done, the rest by 15:10."
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": status}], turn=1)
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": "Backlog now: 12 tasks open, 3 queued; #40 done, the "
                                                             "rest by 15:10."}], turn=2)
    assert _cd_out(p, "c1") == [status] and _cd_out(p, "c2") == []
    assert chatdigest.counts(p.db)["c2"]["deduped"] == 1
    assert any("nearly repeats message #" in n for n in p.db.kv(coord.NOTES_KEY, []))
    other = "I picked the spare host for the soak runs."
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": other}], turn=3)
    assert _cd_out(p, "c2") == [other]
    p.set_config("coordinator.chat_users", {"c1": "a", "c3": "b"})   # another user's chat gets its own copy
    coord.apply(p, [{"type": "reply", "chat": "c3", "text": status}], turn=4)
    assert _cd_out(p, "c3") == [status]
    p.db.x("UPDATE messages SET ts = ts - 3700")
    p.set_config("coordinator.chat_users", {})
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": status}], turn=5)
    assert _cd_out(p, "c2") == [other, status]   # an hour on, it goes again
    assert chatdigest.near("The build host is down.", "The build host is up.") is False


def test_the_first_post_delivers_the_other_chats_promise_on_the_same_topic(env, monkeypatch):
    """cells: promise_merge. A promise made in c2 is delivered by the post the user read in c1, when the
    dropped c2 repeat itself carried `delivers`; a dropped progress repeat without it delivers nothing."""
    from ttp import coordinator as coord, obligations
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    tid = p.db.add_task("table", "s", kind="work", status="queued")
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": f"I'll send the #{tid} backlog table by 23:00."}], turn=1)
    o = next(o for o in obligations.open_promises(p.db) if o["promise"]["chat"] == "c2")
    p.db.x("UPDATE messages SET ts = ts - 7200")
    table = f"#{tid} backlog table is ready: 3 of 4 cells pass, 1 queued."
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": table}], turn=2)
    first = p.db.one("SELECT id FROM messages WHERE chat='c1' ORDER BY id DESC LIMIT 1")["id"]
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": f"#{tid} backlog table is ready now: 3 of 4 cells pass, 1 queued.",
                     "delivers": [o["id"]]}], turn=3)
    assert _cd_out(p, "c2") == [f"I'll send the #{tid} backlog table by 23:00."]
    got = next(x for x in obligations.items(p.db) if x["id"] == o["id"])
    assert got["delivered"]["message"] == first and got["delivered"]["via"] == "repeat"
    assert any(f"delivered by reply #{first}" in n for n in p.db.kv(coord.NOTES_KEY, []))


def test_a_dropped_progress_repeat_never_delivers_the_other_chats_promise(env, monkeypatch):
    """cells: promise_merge. Review #8333: a progress post naming #N, dropped as a repeat in c2, must not
    mark c2's results promise delivered, so it stays owed after #N finishes."""
    from ttp import chatdigest, coordinator as coord, obligations
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    tid = p.db.add_task("bench", "s", kind="work", status="queued")
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": f"I'll post the before/after numbers once #{tid} "
                                                             f"lands, by 07:30."}], turn=1)
    o = next(o for o in obligations.open_promises(p.db) if o["promise"]["chat"] == "c2")
    p.db.x("UPDATE messages SET ts = ts - 7200")
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": f"#{tid} still queued, 3 tasks queued, ETA 06:30."}], turn=2)
    coord.apply(p, [{"type": "reply", "chat": "c2", "text": f"#{tid} is still queued, 3 tasks queued, ETA 06:30."}],
                turn=3)
    assert chatdigest.counts(p.db)["c2"]["deduped"] == 1   # the repeat was dropped
    got = next(x for x in obligations.items(p.db) if x["id"] == o["id"])
    assert not got.get("delivered")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    obligations.check(p)
    assert o["id"] in {x["id"] for x in obligations.open_promises(p.db)}


def test_the_digest_shows_a_chats_own_status_interval(env, monkeypatch):
    """cells: digest_line."""
    from ttp import coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_chats(p, "c1", "c2")
    p.set_config("coordinator.chat_status_gap_chats", {"c2": 2})
    chats = coord.digest(p, {}, [], []).split("## Chats attached")[1].split("\n## ")[0]
    assert "- c2 (chat), active 0 min ago, status at most every 2 h" in chats
    assert "status at most" not in next(line for line in chats.splitlines() if line.startswith("- c1"))


def _cd_task(p, title, chat="main"):
    t = p.db.add_task(title, "spec")
    p.db.x("UPDATE tasks SET reply_chat=? WHERE id=?", (chat, t))
    return dict(p.db.task(t))


def _cd_due(p, tid):
    """The reply_due row a finished reply_chat task raised, or None."""
    return p.db.one("SELECT * FROM events WHERE kind='reply_due' AND task=? ORDER BY id DESC", (tid,))


def _cd_hand_offs(rows) -> list[str]:
    """The hand-off texts enclosed in reply_due event rows: the event text carries the spans-wrapped
    hand-off after 'Hand-off: '. Shared by the reply, writeup and handoffcheck case files."""
    from ttp import spans
    return [spans.strip(r["text"].partition("Hand-off: ")[2]).strip() for r in rows]


def test_a_finished_reply_chat_task_raises_reply_due_and_never_posts_its_hand_off(env, monkeypatch):
    """cells: handoff. The user's chat gets the coordinator's plain outcome summary, never a
    worker's raw hand-off. The daemon raises one reply_due event naming the chat and the landing
    facts, with the hand-off enclosed as data, and arms the fallback."""
    from ttp import chatdigest, coordinator as coord, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Queued for a worker."},
                    {"type": "task_add", "title": "tidy the docs", "spec": "tidy", "kind": "work", "tier": "light",
                     "priority": 3, "reply_chat": "c1"}], turn=1)
    t = dict(p.db.one("SELECT * FROM tasks WHERE reply_chat='c1' ORDER BY id DESC LIMIT 1"))
    before = _cd_out(p)
    pushq._reply(p.db, t, "done", "Docs tidied. Two pages merged.")
    assert _cd_out(p) == before, "no part of the hand-off reaches the out queue"
    ev = _cd_due(p, t["id"])
    assert ev and ev["status"] == "queued" and ev["kind"] == "reply_due"
    assert json.loads(ev["data"])["chat"] == "c1"          # names the chat
    assert json.loads(ev["data"])["facts"]["status"] == "done"
    assert "Docs tidied" in ev["text"]                      # the hand-off goes in as enclosed data
    armed = p.db.kv(chatdigest.FALLBACK_KV)
    assert len(armed) == 1 and armed[0]["task"] == t["id"]  # the fallback is armed for that chat


def test_a_landed_code_change_carries_its_landing_facts_to_the_event(env, monkeypatch):
    """The reply_due event of a task the push queue settled carries what landed where, and claims nothing
    about whether it is installed or live: that is the coordinator's own reply to say."""
    from ttp import chatdigest, pushq
    p = make(env)
    t = _cd_task(p, "fix the reply path", chat="c1")
    pushq._reply(p.db, t, "done", "Fixed.", facts=pushq.landing_facts("abcdef1234", "0.2.1520", "relay/x"))
    ev = _cd_due(p, t["id"])
    assert ev
    f = json.loads(ev["data"])["facts"]
    assert (f["landed"], f["sha"], f["version"], f["branch"]) == (True, "abcdef1234", "0.2.1520", "relay/x")
    assert "deploy" not in f
    assert not any(w in chatdigest.outcome_words(f) for w in ("deploy", "install", "live"))
    assert "landed as abcdef1" in ev["text"]


# A sanitized fixture shaped like a worker's hand-off plus its shipped-by tail (the shape of the
# post the user objected to), with no hostnames, names or internal URLs in it.
_CD_HANDOFF = """Two fixes are on the branch (commit 16b5701a4, on top of cf33224a2). It is ready for review.

**1. Older hosts keep the listener alive**
- The `--holder` retry is now one helper, `_drop_unrecognized`: when the host rejects the flag, it drops the flag and its value and retries.
- A project upgraded before its host keeps its listener. Tests fail without the change.

**2. A late base is picked up**
- While the base is unset it is decided again for each batch and each reconnect.
- The forward path records one row per change of the base.

Tests: 4 new tests. The smoke suite and the plugin validation passed; run 20377. Some remote and
timezone tests fail the same way at the base commit."""
_CD_SHIPPED = "(shipped by review #9674: pushed b40ca7854 as 0.2.1519 to relay/x)"
_CD_FIXTURE = _CD_HANDOFF + "\n" + _CD_SHIPPED


def test_a_replay_of_the_raw_hand_off_reply_never_reaches_the_chat(env, monkeypatch):
    """A finished reply_chat task's hand-off, with its shipped-by tail, never posts to the chat:
    it goes to the coordinator as a reply_due event, and only a record-built outcome line can reach
    the chat, after the bound."""
    from ttp import chatdigest, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    t = _cd_task(p, "Message links: older hosts keep the forwarded listener alive", chat="c1")
    now = time.time()
    pushq._reply(p.db, t, "done", _CD_FIXTURE, facts=pushq.landing_facts("b40ca7854", "0.2.1519", "relay/x"))
    assert not [m for m in p.db.q("SELECT text FROM messages WHERE direction='out'")], "nothing posts"
    for bad in ("16b5701a4", "smoke suite", "shipped by review", "Two fixes are on the branch"):
        assert not any(bad in m["text"] for m in p.db.q("SELECT text FROM messages")), bad
    ev = _cd_due(p, t["id"])
    assert ev and json.loads(ev["data"])["chat"] == "c1"
    assert "16b5701a4" in ev["text"] and "Hand-off" in ev["text"]      # enclosed data only
    assert chatdigest.fallbacks(p, now + 10) == [], "the coordinator is still answering"


def test_the_fallback_outcome_line_posts_from_records_only_once_the_bound_passes(env, monkeypatch):
    """No coordinator reply within `coordinator.reply_fallback_s`: one short model-free outcome line
    built from records (never hand-off prose) posts to the chat; a chat the coordinator answered in
    time gets nothing."""
    from ttp import chatdigest, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    t = _cd_task(p, "Reply path: the user's chat gets the coordinator's plain summary", chat="c1")
    pushq._reply(p.db, t, "done", _CD_FIXTURE, facts=pushq.landing_facts("b40ca7854", "0.2.1519", "relay/x"))
    now = time.time()
    assert chatdigest.fallbacks(p, now + 10) == []       # inside the bound: nothing posts
    got = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    assert got and len(got) == 1
    text = p.db.one("SELECT text FROM messages WHERE id=?", (got[0],))["text"]
    assert len(text) <= 300 and "landed as b40ca78" in text and "0.2.1519" in text
    assert not any(w in text for w in ("16b5701a4", "smoke suite", "shipped by review", "Opus"))
    assert not any(w in text for w in ("deploy", "install", "live")), "no claim about deploy state"
    assert p.db.kv(chatdigest.FALLBACK_KV) == [], "armed once, spent once"
    # A chat the coordinator answered in time gets no fallback line; a routine info post is not an
    # answer, and the fallback still fires.
    t2 = _cd_task(p, "second task", chat="c2")
    pushq._reply(p.db, t2, "done", "Rows posted.", facts={"need": "run the Mac upgrade"})
    p.db.post("out", "Finished since the last status (1):", chat="c2", kind="info", severity="normal")
    got2 = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    assert got2 and len(got2) == 1
    p.db.post("out", "The fix is live as 0.2.1519; run the Mac upgrade.", chat="c2", kind="reply")
    assert chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60) == []


def test_the_coordinator_s_reply_closes_the_delivery(env, monkeypatch):
    """The coordinator's reply to the chat, `delivers` naming the task, is the delivery: the promise
    the task's hand-off recorded closes on it, and no fallback line follows."""
    from ttp import chatdigest, coordinator as coord, obligations, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    tid = _cd_promised_task(p)
    pushq._reply(p.db, dict(p.db.task(tid)), "done", _CD_TABLE,
                 facts=pushq.landing_facts("b40ca7854", "0.2.1519", "relay/x"))
    assert _cd_due(p, tid)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "The column is in: GLM-5.3 agrees on 9 of 12.",
                     "delivers": [f"#{tid}"]}], turn=2)
    owed = next(o for o in obligations.items(p.db) if (o.get("promise") or {}).get("chat") == "c1")
    assert owed["delivered"], "the reply with `delivers` is the delivery"
    now = time.time()
    assert chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60) == []


def test_one_task_s_fallback_line_never_disarms_another_s_in_the_same_chat(env, monkeypatch):
    """Two tasks finish in one chat and the coordinator stays silent (the case the fallback exists
    for). The first task's bound passes first and its line posts; that reply-shaped row must not
    read as the coordinator's answer for the second task, whose line still posts at its bound."""
    from ttp import chatdigest, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    a = _cd_task(p, "first task", chat="c1")
    b = _cd_task(p, "second task", chat="c1")
    pushq._reply(p.db, a, "done", "First done.")
    pushq._reply(p.db, b, "done", "Second done.")
    assert len(p.db.kv(chatdigest.FALLBACK_KV)) == 2
    st = p.db.kv(chatdigest.FALLBACK_KV)     # the first task finishes minutes before the second
    for item in st:
        if item["task"] == a["id"]:
            item["due"] = time.time() - 1
    p.db.set_kv(chatdigest.FALLBACK_KV, st)
    first = chatdigest.fallbacks(p)
    assert len(first) == 1
    texts = [m["text"] for m in p.db.q("SELECT text FROM messages WHERE chat='c1' ORDER BY id")]
    assert len(texts) == 1 and texts[0].startswith(f"#{a['id']} ")
    assert p.db.one("SELECT ref FROM messages WHERE id=?", (first[0],))["ref"] == chatdigest.FALLBACK_REF
    now = time.time()
    got = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    texts = [m["text"] for m in p.db.q("SELECT text FROM messages WHERE chat='c1' ORDER BY id")]
    assert len(got) == 1 and len(texts) == 2 and texts[1].startswith(f"#{b['id']} "), "B still posts"
    assert p.db.kv(chatdigest.FALLBACK_KV) == [], "armed once, spent once"


def test_a_reply_delivering_one_task_leaves_the_other_s_fallback_armed(env, monkeypatch):
    """A coordinator reply about one task is not an answer for another in the same chat: a
    reply whose `delivers` names only A leaves B armed, and B's outcome line still posts."""
    from ttp import chatdigest, coordinator as coord, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    a = _cd_promised_task(p)      # its promise gives the reply's `delivers` a record to land on
    pushq._reply(p.db, dict(p.db.task(a)), "done", "Column posted.")
    b = _cd_task(p, "second task", chat="c1")
    pushq._reply(p.db, b, "done", "Second done.")
    now = time.time()
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "The column is in: 9 of 12 agree.",
                     "delivers": [f"#{a}"]}], turn=2)
    got = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    lines = p.db.q("SELECT text FROM messages WHERE ref=?", (chatdigest.FALLBACK_REF,))
    assert len(got) == 1 and len(lines) == 1, "only B's fallback line posts"
    assert lines[0]["text"].startswith(f"#{b['id']} ")
    texts = [m["text"] for m in p.db.q("SELECT text FROM messages WHERE chat='c1' ORDER BY id")]
    assert any(t.startswith("The column is in") for t in texts), "the reply itself reached the chat"
    assert p.db.kv(chatdigest.FALLBACK_KV) == []


def _cd_three_reported(env, monkeypatch, web_base, reply_after_end_s=None, new="done"):
    """Three reply_chat tasks in chat c1 whose worker runs ended ten minutes ago (their reviews five minutes
    later), then end as `new`, and one coordinator reply that delivers the first and names all three as
    'task #N': sent after they end, or, with `reply_after_end_s`, before their fallbacks arm (as a landing
    arms one after the reply that reported it), that many seconds after their worker runs ended (negative:
    before). The project and the tasks."""
    from ttp import coordinator as coord, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    if web_base:
        p.set_config("links.web_base", web_base)
    ended = time.time() - 600
    tasks = [_cd_task(p, f"finished task {n}", chat="c1") for n in range(3)]
    for task in tasks:
        for role, end in (("worker", ended), ("reviewer", ended + 300)):   # its review ends later
            p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?,?,?,?,?)",
                   (task["id"], role, end - 60, end, "ok"))
    reply = [{"type": "reply", "chat": "c1", "text": "All three landed: "
              + ", ".join(f"task #{t['id']}" for t in tasks) + ".", "delivers": [f"#{tasks[0]['id']}"]}]
    if reply_after_end_s is not None:
        coord.apply(p, reply, turn=2)
        p.db.x("UPDATE messages SET ts=? WHERE direction='out' AND kind='reply'", (ended + reply_after_end_s,))
    for task in tasks:
        pushq._reply(p.db, task, new, f"{task['title']} {new}.")
    if reply_after_end_s is None:
        coord.apply(p, reply, turn=2)
    return p, tasks


@pytest.mark.parametrize("web_base", ["", "https://example.com/app"])
@pytest.mark.parametrize("reply_after_end_s", [None, 60])
def test_a_reply_naming_each_finished_task_disarms_all_their_fallbacks(env, monkeypatch, web_base,
                                                                         reply_after_end_s):
    """One coordinator reply can report several tasks: its `delivers` entry and each 'task #N' it names,
    stored plain or linked, count as that task's report, also when its fallback arms after the reply."""
    from ttp import chatdigest
    p, _tasks = _cd_three_reported(env, monkeypatch, web_base, reply_after_end_s)
    assert chatdigest.fallbacks(p, time.time() + chatdigest.DEFAULT_FALLBACK_S + 60) == []
    assert p.db.q("SELECT id FROM messages WHERE ref=?", (chatdigest.FALLBACK_REF,)) == []
    assert p.db.kv(chatdigest.FALLBACK_KV) == []


def test_a_reply_naming_tasks_before_they_ended_leaves_their_fallbacks_armed(env, monkeypatch):
    """A reply naming tasks before their last runs ended ('task #N will fix it') is not their outcome:
    when they then end failed with no later reply, each outcome line still posts."""
    from ttp import chatdigest
    p, tasks = _cd_three_reported(env, monkeypatch, "", -60, new="failed")
    assert len(chatdigest.fallbacks(p, time.time() + chatdigest.DEFAULT_FALLBACK_S + 60)) == 3
    lines = [m["text"] for m in p.db.q("SELECT text FROM messages WHERE ref=? ORDER BY id", (chatdigest.FALLBACK_REF,))]
    assert [l.split(" ", 1)[0] for l in lines] == [f"#{t['id']}" for t in tasks]


def test_a_reply_delivering_one_obligation_free_task_leaves_the_other_s_fallback_armed(env, monkeypatch):
    """Two plain reply_chat tasks (no obligation between them) in one chat: a reply whose `delivers`
    names only A is about A, never the chat's answer for B, so B's outcome line still posts."""
    from ttp import chatdigest, coordinator as coord, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    a, b = _cd_task(p, "first task", chat="c1"), _cd_task(p, "second task", chat="c1")
    pushq._reply(p.db, a, "done", "First done.")
    pushq._reply(p.db, b, "done", "Second done.")
    now = time.time()
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "The first one is done and live.",
                     "delivers": [f"#{a['id']}"]}], turn=2)
    got = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    lines = p.db.q("SELECT text FROM messages WHERE ref=?", (chatdigest.FALLBACK_REF,))
    assert len(got) == 1 and len(lines) == 1, "only B's fallback line posts"
    assert lines[0]["text"].startswith(f"#{b['id']} ")
    assert p.db.kv(chatdigest.FALLBACK_KV) == [], "armed once, spent once"


def test_a_promise_in_a_finished_task_s_hand_off_is_owed_until_the_coordinator_replies(env, monkeypatch):
    """#8608 posted 'I will post the finished rows when they end.'; the promise records from the
    hand-off (by_task), a later task replying there adopts it, and its own reply delivers it."""
    from ttp import chatdigest, coordinator as coord, obligations, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    first = _cd_task(p, "the reference rows", chat="c1")
    mid = p.db.post("in", "post the new table with the same columns", chat="c1")
    obligations.add_order(p, "post the new table", mid, [first["id"]], due=time.time() + 7200, action_class="change")
    chatdigest.handoff(p.db, p.config(), first, "done",
                       "Rows so far. The open models are slow; I will post the finished rows when they end.", p=p)
    owed = [o for o in obligations.items(p.db) if obligations._open(o) and (o.get("promise") or {}).get("chat") == "c1"
            and (o.get("promise") or {}).get("order") is None]
    assert owed and not owed[0]["promise"]["tasks"]
    coord.apply(p, [{"type": "task_add", "title": "finish the open-model rows", "spec": "finish them",
                     "kind": "work", "tier": "light", "priority": 2, "reply_chat": "c1"}], turn=2)
    tid = p.db.one("SELECT id FROM tasks WHERE reply_chat='c1' ORDER BY id DESC LIMIT 1")["id"]
    got = next(o for o in obligations.items(p.db) if o["id"] == owed[0]["id"])
    assert tid in got["promise"]["tasks"], "the new task adopted the promise"


def test_every_daemon_chat_post_of_kind_info_or_reply_keeps_the_chat_pace():
    """Built from the posting code itself: every call in the runtime that posts an out message of kind
    'info' or 'reply' to a chat (chat not None) must sit in a function that applies the chat's pace
    (status_wait, hold, checked or handoff). A new posting path that skips it fails here."""
    import ast
    pace = {"status_wait", "hold", "checked", "handoff", "mark_status"}
    found, bad = [], []
    for f in sorted((RUNTIME / "ttp").glob("*.py")):
        tree = ast.parse(f.read_text())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(fn)
                     if isinstance(n, (ast.Attribute, ast.Name))}
            for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
                func = call.func
                if not (isinstance(func, ast.Attribute) and func.attr == "post"):
                    continue
                kw = {k.arg: k.value for k in call.keywords if k.arg}
                is_db = (call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value == "out")
                is_parts = isinstance(func.value, ast.Name) and func.value.id == "msgparts"
                kind = kw.get("kind")
                chat = kw.get("chat")
                if not (is_db or is_parts) or not (isinstance(kind, ast.Constant) and kind.value in ("info", "reply")):
                    continue
                if chat is None or (isinstance(chat, ast.Constant) and chat.value is None):
                    continue   # a broadcast to every chat, not one chat's status
                if fn.name == "cmd_urgent_reply":
                    continue   # the coordinator's own mid-turn reply to a user's urgent message: never paced
                found.append(f"{f.name}:{call.lineno}")
                if fn.name == "cmd_urgent_reply":
                    continue   # an urgent message's first finding is exempt from the chat's pace on purpose
                if fn.name == "fallbacks":
                    continue   # the daemon's one bounded outcome line (chatdigest.fallbacks): at most
                    # once per finished task, only past the reply bound, built from records only
                if not names & pace:
                    bad.append(f"{f.name}:{call.lineno} in {fn.name}")
    assert found, "the scan found no posting call: the guard is broken"
    assert not bad, f"chat posts that skip the chat's status pace: {bad}"


# #8657: a reply_chat task whose result the coordinator promised in its chat, or that owns the user's order
# there, finished done (normally and model-free through its on_pass_cmd) and was held as one status line.
_CD_TABLE = "| model | passed |\n|---|---|\n| GLM-5.3 | 9/12 |\n| Opus 5.5 | 11/12 |"
_CD_PROMISE = ("That pass is queued now. I'll post its column and how often it agrees with Opus here when it "
               "finishes.")


def _cd_promised_task(p, chat="c1"):
    """The coordinator's batch: a reply promising the result in `chat`, and the task that makes it."""
    from ttp import coordinator as coord
    coord.apply(p, [{"type": "reply", "chat": chat, "text": _CD_PROMISE},
                    {"type": "task_add", "title": "score the open model's column", "spec": "score it", "kind": "work",
                     "tier": "light", "priority": 2, "reply_chat": chat}], turn=1)
    return p.db.one("SELECT id FROM tasks WHERE reply_chat=? ORDER BY id DESC LIMIT 1", (chat,))["id"]


def test_the_promise_detector_reads_the_column_and_rows_promises():
    from ttp import obligations
    assert obligations.commitments(_CD_PROMISE)
    assert obligations.commitments("The host is slow, so I will post the finished rows when they end.")
    assert not obligations.commitments("I will tighten the filter next.")
    assert not obligations.commitments("If you want, I'll post the rows.")


def test_a_reply_the_user_asked_for_goes_at_once_after_a_status_and_a_late_repeat_waits(env, monkeypatch):
    """cells: held_reply. Upstream note d12a28e292fd1e82: a reply whose `order` names the user's request for an
    ETA and a plan (no '?') is a requested result, never status: the status gap a minute-old status post
    started does not hold it. The same order on a status post past the answer window is status again
    (correction #2617: status tables keep the hourly pace)."""
    from ttp import chatdigest, coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_ids(p, 12, 40, 41)
    first = "Backlog: 12 tasks open, 3 queued; #40 done."
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": first}], turn=1)
    m = p.db.post("in", "Send an ETA and the plan in one line, then the per-box times once measured.", chat="c1")
    eta = "ETA 15:40 PST: plan is the 3 boxes in parallel, 2 queued behind #12; per-box times once measured."
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": eta}], turn=2)   # no order: a status, held
    assert _cd_out(p) == [first]
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": eta, "order": m, "no_order": "answered"}], turn=3)
    assert _cd_out(p) == [first, eta]
    assert chatdigest.requested(p.db, {"type": "reply", "order": m}, "c1") == m
    assert chatdigest.requested(p.db, {"type": "reply", "order": m}, "c2") is None   # another chat's request
    p.db.x("UPDATE messages SET ts=ts-? WHERE direction='out' AND chat='c1'", (chatdigest.ANSWER_S + 1,))
    st = p.db.kv(chatdigest.KV)
    st["status"]["c1"] = time.time() - 60
    p.db.set_kv(chatdigest.KV, st)
    later = "Backlog: 10 tasks open, 2 queued; #41 done."
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": later, "order": m}], turn=4)
    assert _cd_out(p) == [first, eta]
    assert [h["text"] for h in p.db.kv(chatdigest.KV)["held"]["c1"]][-1] == later
    nonask = p.db.post("in", "fine, carry on", chat="c1")
    assert chatdigest.requested(p.db, {"type": "reply", "order": nonask}, "c1") is None


def test_a_held_reply_answers_no_order_and_its_note_says_the_chat_never_got_it(env, monkeypatch):
    """cells: held_order, digest_line. A reply the status gap held never reached the chat: its `no_order`
    covers nothing (order_gap refuses naming the message), and the coordinator's
    note on it says it went to the web app only, with the order id."""
    from ttp import coordinator as coord, turnrules
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_ids(p, 40, 41)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Backlog: 12 tasks open, 3 queued; #40 done."}], turn=1)
    m = p.db.post("in", "fine, carry on", chat="c1")
    actions = [{"type": "reply", "chat": "c1", "text": "Backlog: 11 tasks open, 4 queued; #41 done.",
                "order": m, "no_order": "status read"}]
    held: list = []
    coord.apply(p, actions, turn=2, held=held)
    assert held == [0] and len(_cd_out(p)) == 1
    note = [n for n in p.db.kv(coord.NOTES_KEY, []) if "NOT delivered" in n][-1]
    assert "web app" in note and f"order #{m}" in note
    gap = turnrules.order_gap(p.db, set(), actions, set(), [m], held=held)
    assert gap and gap.startswith(turnrules.PREFIX) and f"#{m}" in gap and "NOT delivered" in gap
    p.db.set_kv(turnrules.NO_ORDER_REFUSED_KEY, [])
    assert turnrules.order_gap(p.db, set(), actions, set(), [m]) is None   # sent: its no_order covers it


def test_a_reply_held_after_a_charter_update_in_one_batch_is_held_never_a_tuple_crash(env, monkeypatch):
    """cells: held_after_charter. Upstream note 2c792038ccca2c77: a charter_update earlier in the batch once
    rebound apply()'s `held` list to a tuple, so a later reply the digest held crashed on `held.append`
    (AttributeError), was reported as not applied and asked to be resent, and order_gap never saw it held."""
    from ttp import coordinator as coord
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    _cd_ids(p, 40, 41)
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Backlog: 12 tasks open, 3 queued; #40 done."}], turn=1)
    actions = [{"type": "charter_update", "section": "Goals", "text": "Keep the docs short."},
               {"type": "reply", "chat": "c1", "text": "Backlog: 11 tasks open, 4 queued; #41 done."}]
    held: list = []
    problems = coord.apply(p, actions, turn=2, held=held)
    assert not any(pr.startswith("reply:") for pr in problems), problems
    assert held == [1] and len(_cd_out(p)) == 1
    assert not p.db.q("SELECT id FROM events WHERE kind='action_fault'")


def test_a_reply_fault_after_its_post_is_not_resent_and_one_before_it_is(env, monkeypatch):
    """cells: fault_after_post, fault_before_post. A reply that reached the chat and then hit an internal
    error is recorded as sent (a note, a harness fault event), never asked to be resent; one that failed
    before its post is rejected for a resend with a harness fault event: no message is lost or doubled."""
    from ttp import coordinator as coord
    p = make(env)

    def boom(*a, **k):
        raise AttributeError("'tuple' object has no attribute 'append'")
    monkeypatch.setattr(coord.turnrules, "record_cites", boom)
    tid = p.db.add_task("send the summary", "s", kind="work", reply_chat="c1")
    problems = coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Thanks, noted.", "delivers": [f"#{tid}"]}],
                           turn=1)
    assert problems == [] and _cd_out(p) == ["Thanks, noted."], (problems, _cd_out(p))
    assert [d["tasks"] for d in coord.obligations.delivered_since(p.db, 0)] == [[tid]]   # its delivery is kept
    note = [n for n in p.db.kv(coord.NOTES_KEY, []) if n.startswith("reply:")][-1]
    assert "posted as message #" in note and "not resent" in note and "Resend" not in note, note
    ev = p.db.q("SELECT text FROM events WHERE kind='action_fault'")
    assert len(ev) == 1 and "not resent" in ev[0]["text"], ev
    monkeypatch.undo()
    monkeypatch.setattr(coord, "_deploy_checked", boom)
    (got,) = coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Thanks, noted again."}], turn=2)
    assert got.startswith("reply: not applied: an internal harness error") and "Resend" in got, got
    assert _cd_out(p) == ["Thanks, noted."]
    assert len(p.db.q("SELECT id FROM events WHERE kind='action_fault'")) == 2


def test_a_reply_plain_error_after_its_post_is_not_resent_and_leaves_a_fault_event(env, monkeypatch):
    """cells: plain_error_after_post. A later step of a posted reply failing on a plain error (no internal
    harness error) is not resent either, and still leaves one harness fault event: never a silent note."""
    from ttp import coordinator as coord
    p = make(env)

    def locked(*a, **k):
        raise ValueError("database is locked")
    monkeypatch.setattr(coord.turnrules, "record_cites", locked)
    problems = coord.apply(p, [{"type": "reply", "chat": "c1", "text": "Thanks, noted."}], turn=1)
    assert problems == [] and _cd_out(p) == ["Thanks, noted."], (problems, _cd_out(p))
    note = [n for n in p.db.kv(coord.NOTES_KEY, []) if n.startswith("reply:")][-1]
    assert "posted as message #" in note and "database is locked" in note and "not resent" in note, note
    ev = p.db.q("SELECT text FROM events WHERE kind='action_fault'")
    assert len(ev) == 1 and "database is locked" in ev[0]["text"] and "not resent" in ev[0]["text"], ev
    assert "internal" not in ev[0]["text"], ev


def test_a_web_app_only_digest_does_not_start_the_chats_status_gap(env, monkeypatch):
    """Upstream note d12a28e292fd1e82: a digest the chat never got (the web app only) leaves its status
    gap alone."""
    from ttp import chatdigest
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_h", 2)
    t0 = 1_800_000_000.0
    chatdigest.hold(p.db, "c1", "#12 is queued for a worker.", "progress", t0)
    assert chatdigest.flush(p, p.config(), t0 + 2 * 3600)
    assert chatdigest.status_wait(p.db, p.config(), "c1", t0 + 2 * 3600 + 1) == 0


def test_a_hand_back_to_opus_never_reaches_the_chat_as_a_user_step(env, monkeypatch):
    """A run's own hand-back ('needs Opus: guard: refusal 4') is no step for the user. The
    fallback line says in plain words that the task needs another run and nothing is needed from the user,
    and a coordinator reply quoting a hand-off's 'Needs from you:' line with such a reason is refused. A real
    user step still reads 'Needs from you:'."""
    from ttp import chatdigest, coordinator as coord, handback
    machine, tid = "needs Opus: guard: refusal 4", 7
    assert handback.need_line(7, "") == ""
    assert handback.need_line(tid, machine) == f"\nTask #{tid} needs another run; nothing is needed from you."
    assert handback.need_line(7, "run the Mac upgrade") == "\nNeeds from you: run the Mac upgrade"
    line = chatdigest.outcome_line({"task": 7, "title": "x"}, {"need": machine})
    assert "Needs from you" not in line and "refusal" not in line and "nothing is needed from you" in line
    assert "Needs from you: run the Mac upgrade" in chatdigest.outcome_line({"task": 7, "title": "x"},
                                                                             {"need": "run the Mac upgrade"})
    assert handback.refused(f"Task #{tid} is blocked. Needs from you: needs Opus: guard: refusal 4")
    assert handback.refused("Needs from you: guard: 4 refusals")
    assert handback.refused("Needs from you: run the Mac upgrade") == ""
    assert handback.refused(f"Task #{tid} needs another run; nothing is needed from you.") == ""
    p = make(env)
    _cd_ids(p, tid)
    probs = coord.apply(p, [{"type": "reply", "chat": "c1", "text": f"Task #{tid} stopped. Needs from you: {machine}"}])
    assert len(probs) == 1 and "reply rejected" in probs[0] and "Needs from you" in probs[0], probs
    assert not p.db.q("SELECT id FROM messages WHERE direction='out'"), "the hand-back line was not posted"
    assert coord.apply(p, [{"type": "reply", "chat": "c1",
                            "text": f"Task #{tid} needs another run; nothing is needed from you."}]) == []
    assert p.db.q("SELECT id FROM messages WHERE direction='out'")


def test_a_reply_due_hand_off_shows_whole_in_the_digest_and_a_longer_one_cuts_at_a_line_end(env):
    """The hand-off is what the coordinator answers from: past the default event cap its result rows
    still show; one past the hand-off cap ends at a line end and says where the whole text is."""
    from ttp import chatdigest, coordinator as coord
    p = make(env)
    rows = "".join(f"| model {i} | {i * 7} tok/s | passed on the second try |\n" for i in range(40))
    task = _cd_task(p, "the result table", chat="c1")
    chatdigest.handoff(p.db, p.config(), task, "done", "The table:\n" + rows + "Last row: model 39.", p=p)
    digest = coord.digest(p, {}, [_cd_due(p, task["id"])["id"]], [])
    assert "| model 39 | 273 tok/s |" in digest and "Last row: model 39." in digest and "[cut]" not in digest
    long = _cd_task(p, "the long table", chat="c1")
    chatdigest.handoff(p.db, p.config(), long, "done", rows * 3)   # as the push queue calls it, with no project
    body = _cd_due(p, long["id"])["text"].split("Hand-off:", 1)[1]
    assert f"chars; the whole hand-off: `ttp task {p.name} show {long['id']}`]" in body
    kept = body.split("\n[", 1)[0]
    assert kept.rstrip().endswith("passed on the second try |"), kept[-80:]
    assert "[cut]" not in coord.digest(p, {}, [_cd_due(p, long["id"])["id"]], []), "the event shows whole"


def _nl_gate(p, title, when):
    tid = p.db.add_task(title, "s", origin="user")
    p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps([f"start_when:{when}"]), tid))
    return tid


def test_a_wait_on_our_own_jobs_never_reads_as_needs_from_you(env):
    """The chat's need line and `ttp status` say 'needs you' only for a real ask of the user: an open ask
    naming the task, or a gate only the user's word passes. A start_when on the task's own run files or on a
    time, a wait on checks or a deploy, a dependency read as a plain wait, 'nothing is needed from you'."""
    from ttp import chatdigest, handback, waits
    from ttp.cli import status_text
    p = make(env)
    own = _nl_gate(p, "replay", f"d={p.root}/runs/7; test -e $d/replay-claude.rc && test -e $d/replay-tt.rc "
                                f"|| test $(date +%s) -gt 4102444800")
    word = _nl_gate(p, "marker", f"test -e {p.root}/state/user-go-ahead || exit 1")
    asked = p.db.add_task("asked", "s", origin="user")
    p.db.post("out", f"Please decide on task #{asked}.", kind="ask", severity="high")
    out = status_text(p)
    assert f"needs you (#{own}," not in out, out                       # (1) its own files or a time
    assert f"needs you (#{word}, gated on your word)" in out, out       # (3) the user's marker
    assert [t["id"] for t in waits.gated_on_ask(p.db)] == [word]

    def line(tid, need):
        w = handback.need_wait(p.db, tid, need)
        return handback.need_line(tid, need, w), w
    mine = "waiting on its own detached replay drivers to finish"
    text, w = line(own, mine)
    assert "Needs from you" not in text and w["kind"] != "user", text                                       # (1)
    for reason in ("waiting for the checks to finish", "waiting for your go-ahead to push", "dependency #3 failed"):
        text, w = line(own, reason)                # (4) a blocked worker's words, a failed dependency: no claim
        assert "Needs from you" not in text and "nothing is needed" not in text and w["kind"] == "coordinator", text
    p.db.x("UPDATE tasks SET blocked_reason='waiting for the checks to finish' WHERE id=?", (own,))   # queued
    assert waits.wait_kind(p.db.task(own), [], cfg={})["kind"] == "resource"      # the daemon's own note
    text, w = line(asked, "needs your call on the plan")
    assert text == "\nNeeds from you: needs your call on the plan" and w["kind"] == "user"                       # (2)
    p.db.x("UPDATE tasks SET status='blocked', labels=? WHERE id=?",   # a hold's anchor lives only on a blocked task
           (json.dumps([f"waits:when:test -e {p.root}/state/user-go-ahead"]), word))
    text, w = line(word, "waiting for the go-ahead")                                                             # (3)
    assert w["kind"] == "user" and text.startswith("\nNeeds from you:"), text
    item = {"task": own, "title": "replay"}
    fb = chatdigest.outcome_line(item, {"need": mine, "wait": handback.need_wait(p.db, own, mine)})
    assert "Needs from you" not in fb and f"Task #{own} waits on" in fb, fb


def _finish_blocked(p, tid, chat_run=False):
    from ttp import replymsg
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage
    run_dir = p.base / f"blocked-{tid}"
    run_dir.mkdir()
    result = {"status": "blocked", "summary": "The task is blocked.",
              "question": "waiting for the user's go-ahead"}
    if chat_run:
        result[replymsg.CHAT_RUN] = True
    (run_dir / "result.json").write_text(json.dumps(result))
    Daemon(p.base)._finish_worker({"task": tid, "note": "{}"}, RunUsage(cost_usd=0.1), "ok", run_dir)


def test_a_blocked_and_chain_with_a_user_marker_is_the_users_until_the_marker_exists(env):
    """A blocked `when:` hold uses the same user-marker gate as a start gate, from the project root."""
    from ttp import handback, waits
    p = make(env)
    probe = "test -e state/user-go && test -e runs/7/done.rc"
    tid = p.db.add_task("gated", "s", kind="work", status="blocked", labels=[f"waits:when:{probe}"],
                        blocked_reason="waiting for the go-ahead")
    assert [t["id"] for t in waits.blocked(p.db)[0]] == [tid]
    assert handback.need_wait(p.db, tid, "waiting for the go-ahead")["kind"] == "user"
    (p.root / "state").mkdir()
    (p.root / "state" / "user-go").touch()
    p.db.update_task(tid, result=json.dumps({"status": "blocked", "waiting_for": "the user's reply"}))
    from ttp import obligations
    obligations.add(p, f"deliverable of #{tid}", owners=[tid])
    assert [t["id"] for t in waits.blocked(p.db)[1]] == [tid]
    assert handback.need_wait(p.db, tid, "waiting for the go-ahead")["kind"] != "user"


def test_on_user_reads_project_settings_once_for_blocked_and_gated_tasks(env, monkeypatch):
    """The shared needs-you count loads the project's settings and root once, not once per component."""
    from ttp import waits
    p = make(env)
    real = waits.config_root
    calls = []
    def counted(db):
        calls.append(db)
        return real(db)
    probe = "test -e state/user-go && test -e runs/7/done.rc"
    blocked = p.db.add_task("blocked marker", "s", status="blocked", labels=[f"waits:when:{probe}"])
    gated = p.db.add_task("start marker", "s", status="queued", labels=[f"start_when:{probe}"])
    monkeypatch.setattr(waits, "config_root", counted)
    got = waits.on_user(p.db)
    assert [t["id"] for t in got["tasks"]] == [blocked]
    assert [t["id"] for t in got["gated"]] == [gated]
    assert len(calls) == 1


def test_a_blocked_finish_without_reply_chat_does_not_classify_a_user_need(env, monkeypatch):
    """A blocked finish with no chat hand-off does no open-ask or settings reads for a line nobody sends."""
    from ttp import handback
    p = make(env)
    tid = p.db.add_task("no chat", "s", kind="work", status="running")
    calls = []
    monkeypatch.setattr(handback, "need_wait", lambda *args: calls.append(args))
    _finish_blocked(p, tid)
    assert calls == []


@pytest.mark.parametrize("chat_run", [False, True])
def test_a_reply_chat_blocked_finish_survives_a_wait_classifier_error(env, monkeypatch, chat_run):
    """A classifier failure leaves the wait fact unknown; no immediate or fallback line asks the user."""
    from ttp import chatdigest, handback
    p = make(env)
    tid = p.db.add_task("chat", "s", kind="work", status="running", reply_chat="c1")
    def broken(*args):
        raise OSError("settings unavailable")
    monkeypatch.setattr(handback, "need_wait", broken)
    _finish_blocked(p, tid, chat_run)
    ev = _cd_due(p, tid)
    facts = json.loads(ev["data"])["facts"]
    assert facts["wait"] is None and facts["wait_error"] is True
    text = _cd_hand_offs([ev])[0]
    assert "Needs from you" not in text and "waits on the coordinator" in text
    item = next(i for i in p.db.kv(chatdigest.FALLBACK_KV) if i["task"] == tid)
    fallback = chatdigest.outcome_line(item, item["facts"])
    assert "Needs from you" not in fallback and "waits on the coordinator" in fallback


def test_the_push_queue_reply_survives_a_wait_classifier_error(env, monkeypatch):
    """A push-queue reply uses the same neutral fallback and still raises its real reply_due event."""
    from ttp import chatdigest, handback, pushq
    p = make(env)
    tid = p.db.add_task("push reply", "s", kind="work", status="blocked", reply_chat="c1")
    def broken(*args, **kwargs):
        raise OSError("settings unavailable")
    monkeypatch.setattr(handback, "need_wait", broken)
    pushq._reply(p.db, p.db.task(tid), "blocked", "The push was refused.", "waiting for the go-ahead")
    ev = _cd_due(p, tid)
    facts = json.loads(ev["data"])["facts"]
    assert facts["wait"] is None and facts["wait_error"] is True
    text = _cd_hand_offs([ev])[0]
    assert "Needs from you" not in text and "waits on the coordinator" in text


def test_the_daemons_blocked_reply_due_text_uses_the_real_user_gate_and_keeps_coordinator_need(env):
    """The daemon's actual reply_due hand-off distinguishes a real user ask from coordinator work."""
    from ttp import handback
    p = make(env)
    probe = "test -e state/user-go && test -e runs/7/done.rc"
    gated = p.db.add_task("gated", "s", kind="work", status="blocked", reply_chat="c-gate",
                          labels=[f"waits:when:{probe}"])
    before = p.db.task(gated)
    _finish_blocked(p, gated)
    text = _cd_hand_offs([_cd_due(p, gated)])[0]
    assert before["labels"] and "Needs from you: waiting for the user's go-ahead" in text

    tid = p.db.add_task("chat ask", "s", kind="work", status="running", reply_chat="c1")
    p.db.post("out", f"Please decide on task #{tid}.", kind="ask", severity="high")
    _finish_blocked(p, tid)
    text = _cd_hand_offs([_cd_due(p, tid)])[0]
    assert "Needs from you: waiting for the user's go-ahead" in text

    own = p.db.add_task("coordinator decision", "s", kind="work", status="running", reply_chat="c1")
    _finish_blocked(p, own)
    text = _cd_hand_offs([_cd_due(p, own)])[0]
    assert "Needs from you" not in text
    assert "waits on the coordinator: waiting for the user's go-ahead" in text
    line = handback.need_line(own, "Which layout should we use? Also decide whether to retry.",
                              {"kind": "coordinator", "text": "waits on the coordinator"})
    assert line == f"\nTask #{own} waits on the coordinator: Which layout should we use?"


def test_the_overview_reads_a_projects_user_markers_without_writing_to_it(env):
    """`ttp overview` counts another project's 'waiting on you' read-only: it tests that project's user
    markers from its own settings and root, also when it reads a snapshot of its database, and writes
    nothing into it (no last good copy of project.json)."""
    from ttp import overview
    p = make(env)
    _nl_gate(p, "shut", "test -e marks/user-shut || exit 1")                  # a user pause: waits on you
    _nl_gate(p, "opened", "test -e marks/user-opened && test -e marks/job.rc")   # the user's word is given
    _nl_gate(p, "gone", "test -e marks/user-gone && test -e marks/job.rc")       # not given (found from its root)
    (p.root / "marks").mkdir()
    (p.root / "marks" / "user-opened").touch()
    owed = p.db.add_task("owed user reply", "s", kind="work", status="blocked")
    p.db.update_task(owed, blocked_reason="still waiting after 25 tries: the user's reply",
                     result=json.dumps({"status": "blocked", "waiting_for": "the user's reply"}))
    from ttp import obligations
    obligations.add(p, f"deliverable of #{owed}", owners=[owed])
    from ttp import waits
    assert [t["id"] for t in waits.on_user(p.db)["tasks"]] == [owed]
    good = p.state / "project.last-good.json"
    now = time.time()
    for checkpoint in (False, True):   # frames still in its -wal (read from a snapshot), then folded in
        if checkpoint:
            p.db.x("PRAGMA wal_checkpoint(TRUNCATE)")
        good.unlink(missing_ok=True)
        row = overview.project_status("demo", {"dir": str(p.root)}, now, "here", "unknown", (now - 86400, now))
        assert not good.exists() and row["wait_tasks"] == 3, row


def test_a_wait_that_ran_out_of_tries_needs_the_user_only_when_it_waited_on_them(env):
    """A wait past budget.max_waits blocks as 'still waiting after N tries: <what>': it still waits on what
    the task waited for (its own jobs here), not on the user; only a hand-off that waited on a step of the
    user's (a sign-in) reads 'Needs from you'. The board shows the same wait."""
    from ttp import handback, web
    from ttp.daemon import Daemon
    from ttp.db import dump_result
    from ttp.providers.base import RunUsage
    p = make(env)
    for kind, what in (("self", "its own detached replay drivers to finish"), ("user", "your sign-in on the device page"),
                       ("owed", "the user's reply")):
        tid = p.db.add_task(f"replay {kind}", "s", kind="work", origin="user")
        p.db.update_task(tid, status="running", result=dump_result({"status": "waiting", "waits": 24}))
        if kind == "user":
            user_tid = tid
        if kind == "owed":
            owed_tid = tid
            from ttp import obligations
            obligations.add(p, f"deliverable of #{tid}", owners=[tid])
        run_dir = p.base / f"spent-{tid}"
        run_dir.mkdir()
        handoff = {"status": "waiting", "summary": "still waiting", "retry_after_s": 600, "waiting_for": what}
        if kind != "owed":
            handoff["wait_kind"] = kind
        (run_dir / "result.json").write_text(json.dumps(handoff))
        Daemon(p.base)._finish_worker({"task": tid, "note": "{}"}, RunUsage(cost_usd=0.1), "ok", run_dir)
        reason = p.db.task(tid)["blocked_reason"]
        assert reason == f"still waiting after 25 tries: {what}", reason   # the daemon's own words
        w = handback.need_wait(p.db, tid, reason)
        text = handback.need_line(tid, reason, w)
        board = {t["id"]: t["wait"] for t in web.state_payload(p, p.db)["tasks"]}[tid]
        if kind in ("user", "owed"):
            assert w["kind"] == board["kind"] == "user" and text == f"\nNeeds from you: {reason}", (w, board, text)
            if kind == "owed":
                assert w["text"].endswith("the user's reply"), w
        else:
            assert w["kind"] == board["kind"] and w["kind"] not in ("user", "coordinator"), (w, board)
            assert text == f"\nTask #{tid} {w['text']}; nothing is needed from you." and what in text, text
            assert "coordinator" not in text, text
    explicit = p.db.add_task("explicit resource", "s", kind="work", status="blocked",
                             labels=["waits:resource:board"])
    p.db.update_task(explicit, blocked_reason="still waiting after 25 tries: the user's reply",
                     result=json.dumps({"status": "blocked", "waiting_for": "the user's reply"}))
    obligations.add(p, f"deliverable of #{explicit}", owners=[explicit])
    assert handback.need_wait(p.db, explicit, p.db.task(explicit)["blocked_reason"])["kind"] == "resource"
    mixed = p.db.add_task("explicit self wait", "s", kind="work", status="blocked")
    p.db.update_task(mixed, blocked_reason=p.db.task(explicit)["blocked_reason"],
                     result=json.dumps({"status": "waiting", "wait_kind": "self",
                                        "waiting_for": "the user's reply"}))
    obligations.add(p, f"deliverable of #{mixed}", owners=[mixed])
    assert handback.need_wait(p.db, mixed, p.db.task(mixed)["blocked_reason"])["kind"] == "resource"
    coordinated = p.db.add_task("coordinator expired", "s", kind="work", status="blocked",
                                labels=["waits:coordinator:decision"])
    p.db.update_task(coordinated, blocked_reason=p.db.task(explicit)["blocked_reason"],
                     result=json.dumps({"status": "waiting", "waiting_for": "the user's reply"}))
    obligations.add(p, f"deliverable of #{coordinated}", owners=[coordinated])
    assert handback.need_wait(p.db, coordinated, p.db.task(coordinated)["blocked_reason"])["kind"] == "coordinator"

    # the daemon's other give-up reason, on the hand-off that waited on your sign-in: still yours
    what = "your sign-in on the device page"
    stale = (f"no progress after 3 wakes waiting for {what}: needs a re-plan (a probe that tells when the wait is "
             f"over, or another route)")
    w = handback.need_wait(p.db, user_tid, stale)
    assert w["kind"] == "user" and handback.need_line(user_tid, stale, w) == f"\nNeeds from you: {stale}", w
    owed_stale = stale.replace(what, "the user's reply")
    w = handback.need_wait(p.db, owed_tid, owed_stale)
    assert w["kind"] == "user" and handback.need_line(owed_tid, owed_stale, w) == f"\nNeeds from you: {owed_stale}", w


def test_a_deferred_hand_off_that_landed_nothing_never_posts_its_wait_text_to_the_chat(env, monkeypatch):
    """The fallback for a blocked hand-off that landed nothing and needs nothing from the user folds into the
    chat's digest as one plain line (once), with none of its wait text, and posts nothing to the chat; one
    the coordinator already answered by naming the task gets no line at all; one that landed, or that needs
    a step from the user, still posts."""
    from ttp import chatdigest, pushq
    monkeypatch.setenv("TTP_TEST_CHAT_DIGEST", "on")
    p = make(env)
    p.set_config("coordinator.chat_digest_h", 2)
    raw = "waiting on the soak to finish; resumes once its probe passes"
    a = _cd_task(p, "blocked, no user step", chat="c1")
    b = _cd_task(p, "answered by the coordinator", chat="c1")
    c = _cd_task(p, "needs the user", chat="c1")
    pushq._reply(p.db, b, "blocked", "Held.", raw)
    p.db.post("out", f"Task #{b['id']} is waiting; nothing is needed from you.", chat="c1", kind="reply")
    for t in (a, a):   # the same task handed off blocked twice
        pushq._reply(p.db, t, "blocked", "Held.", raw)
    chatdigest.handoff(p.db, None, c, "blocked", "Held.", facts={
        "need": "run the Mac upgrade", "wait": {"kind": "user", "text": "waits on the user"}})
    now = time.time()
    got = chatdigest.fallbacks(p, now + chatdigest.DEFAULT_FALLBACK_S + 60)
    posted = [p.db.one("SELECT text FROM messages WHERE id=?", (i,))["text"] for i in got]
    assert len(posted) == 1 and "Needs from you: run the Mac upgrade" in posted[0], posted
    held = p.db.kv(chatdigest.KV)["held"]["c1"]
    assert [h["text"] for h in held] == [f"#{a['id']} blocked, no user step: blocked, not landed"], held
    assert not any(raw in m["text"] or "waits on the coordinator" in m["text"]
                   for m in p.db.q("SELECT text FROM messages WHERE direction='out'"))
