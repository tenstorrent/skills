# Worker prompt size tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects these
# tests under its name. Add new tests of what a worker prompt carries per task and the worker.prompt_max_bytes
# cap (and its per-role size line) here.
from __future__ import annotations


def _capped_project(env, goals=0):
    """A project whose charter has `goals` long Goals blocks (each its own paragraph), restrictions and a
    resource, and 30 memory entries (some pinned)."""
    p = make(env)
    blocks = "\n\n".join(f"Goal {i:02}: tune the {w} path in src/{w}.py. " + "g" * 600
                         for i, w in list(enumerate(["widget", "gadget", "sprocket", "flange"] * 8))[:goals])
    p.charter_path.write_text(
        "# demo charter\n\n## Goals\nShip a faster widget.\n\n" + blocks + "\n\n## Restrictions\n"
        "- Push only to branch dev/widget. Never push to main. (user msg #1)\n"
        "- Keep content generic: no hostnames or credentials. (user msg #2)\n\n"
        "## Policies\n- Style: answers stay short and plain. [workers]\n\n## Resources\n- Box A: the benchmark box.\n")
    _memories(p, [("restriction", "MEM-RULE: never delete another task's outputs."), ("preference", "Short replies.")]
              + [("resource", f"Box {i} is the spare runner. " + "b" * 300) for i in range(8)]
              + [("fact", f"FACT-{i:02} see notes/log.txt " + "f" * 300) for i in range(30)])
    return p


def _a_task(p, title="tune the flange path", spec="Edit src/flange.py only."):
    return p.db.task(p.db.add_task(title, spec, kind="code", tier="standard", origin="user"))


def _add_sized_run(p, role, text, system="", forked=False, note=None):
    from ttp import ctxfork
    tid = _a_task(p)["id"]
    rid = p.db.x("INSERT INTO runs(task,role,started,status,dir,note) VALUES(?,?,?,?,?,?)",
                 (tid, role, time.time(), "ok", str(p.runs / "x"), json.dumps(note or {})))
    d = p.runs / str(rid)
    d.mkdir(parents=True)
    (d / "system.md").write_text(system)
    (d / "prompt.md").write_text((ctxfork.FORK_HEAD + "\n" if forked else "") + text)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(d), rid))
    return d


def test_goals_are_one_line_each_in_the_digest_and_the_restrictions_stay_whole(env):
    """Each goal is one line in the digest, with a pointer to the charter file; its whole text is kept in
    charter_left for a task that shares its words, and the restrictions stay verbatim in the system prompt."""
    from ttp.prompts import charter_restrictions, restrictions_block, worker_context, worker_system
    p = _capped_project(env, goals=30)
    text, _, use = worker_context(p)
    assert len(use["charter_left"]) == 30 and "Ship a faster widget." in text   # the short goal is whole already
    assert not any(x == "Ship a faster widget." for x in use["charter_left"])
    assert "Goal 07: tune the flange path in src/flange.py." in text
    assert "g" * 300 not in text and str(p.charter_path) in text   # cut at GOAL_LINE_CHARS
    assert any("g" * 600 in x for x in use["charter_left"])
    system = worker_system(p)
    assert charter_restrictions(p.charter_path.read_text()) in system
    assert restrictions_block(p) in system


def _goals_digest(env, goals_text):
    from ttp.prompts import worker_context
    p = make(env)
    p.charter_path.write_text("# demo charter\n\n## Goals\n" + goals_text + "\n\n## Restrictions\n- Never push to main. (user msg #1)\n")
    return worker_context(p)


def test_numbered_goals_and_goals_with_abbreviations_show_their_content_in_the_digest(env):
    text, _, use = _goals_digest(env, "1. Reliability: no lost work.\n\n2) Cost: use e.g. fewer calls for the same outcome.\n\n"
                                       "Be quick, e.g. in review.")
    assert "1. Reliability: no lost work." in text and "2) Cost: use e.g. fewer calls for the same outcome." in text
    assert "Be quick, e.g. in review." in text and use["charter_left"] == []


def test_a_compact_goal_list_shows_each_item_past_the_first_goal_line_chars(env):
    from ttp.prompts import GOAL_LINE_CHARS
    first = "- Alpha: " + "a" * (GOAL_LINE_CHARS + 50)
    text, _, use = _goals_digest(env, first + "\n- Beta: ship it.\n  and keep going\n* Gamma: last one.")
    assert "- Beta: ship it. and keep going" in text and "* Gamma: last one." in text
    assert "a" * (GOAL_LINE_CHARS + 50) not in text and use["charter_left"] == [first]


def test_a_goals_block_the_digest_left_out_reaches_only_the_task_that_shares_its_words(env):
    """A left-out Goals block comes in the task prompt of a task that shares its words, and not in a
    task's that shares none."""
    from ttp.prompts import worker_context, worker_rules
    p = _capped_project(env, goals=30)
    left = worker_context(p)[2]["charter_left"]
    assert any("flange" in x for x in left) and not any("zebra" in x for x in left)
    mine = worker_rules(p, _a_task(p, "tune the flange path", "Edit src/flange.py."))
    other = worker_rules(p, _a_task(p, "zebra stripes", "Repaint src/zebra.py."))
    assert any(x in mine for x in left if "flange" in x)
    assert not any(x in other for x in left)


def test_memory_pointers_past_the_listed_few_are_one_count_line(env):
    """Pinned entries past their room are named for the first few and counted for the rest, never one line each."""
    from ttp.prompts import MEMORY_POINTERS_LISTED, worker_context, worker_memory_block
    p = make(env)
    _memories(p, [("decision", f"RULE-{i:02} " + "r" * 900, "workers") for i in range(40)])
    n = worker_context(p, reserve=1500)[2]["pinned_dropped"]
    assert n > MEMORY_POINTERS_LISTED
    lines = worker_memory_block(p).splitlines()
    assert sum(x.startswith("[") for x in lines) == 40 - n + MEMORY_POINTERS_LISTED   # entries shown whole, then the named pointers
    assert str(n - MEMORY_POINTERS_LISTED) in lines[-1]


def test_the_prompt_cap_trims_the_charter_then_memory_then_task_rules_and_never_the_task(env, monkeypatch):
    """Under a cap lower than the prompts weigh, the charter digest and the task's charter block lose lines first,
    memory and the task rules after; worker_system, the task and the restrictions pointer stay the same bytes."""
    from ttp import prompts
    p = _capped_project(env, goals=30)
    task = _a_task(p)
    size = lambda s: len(s.encode())
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: 0)
    system, free = prompts.worker_system(p, task), prompts.worker_task(p, task, str(p.root), None)
    memory, rules = prompts.worker_memory_block(p), prompts.worker_rules(p, task).split(f"# {prompts.TASK_RULES_HEADER}")[1]
    own = size(system) + size(free) - size(prompts.restrictions_block(p)) - size(free[free.index("# YOUR TASK #"):].split("\n# ", 1)[0])
    assert memory in free and rules in free and prompts.fitted_system(p, system) == system
    for cap, cut in ((own - 300, "charter"), (1, "all")):
        monkeypatch.setattr(prompts, "prompt_cap", lambda p, cap=cap: cap)
        got = prompts.worker_task(p, task, str(p.root), None)
        assert prompts.worker_system(p, task) == system
        assert "# YOUR TASK #" + str(task["id"]) in got and prompts.restrictions_pointer(p) in got
        assert size(got) + size(prompts.fitted_system(p, system)) < size(free) + size(system)
        if cut == "charter":
            assert rules in got and memory in got
        if cut == "all":
            assert rules not in got and memory in got   # its entries are all pinned: the floor keeps them
        monkeypatch.setattr(prompts, "prompt_cap", lambda p: 0)


def test_the_prompt_cap_is_a_setting_and_zero_turns_it_off(env, monkeypatch):
    from ttp import prompts
    p = _capped_project(env)
    task = _a_task(p)
    assert p.config()["worker"]["prompt_max_bytes"] == prompts.prompt_cap(p) == prompts.PROMPT_MAX_BYTES
    monkeypatch.setattr(p, "config", lambda: {"worker": {"prompt_max_bytes": 0}})
    assert prompts.prompt_cap(p) == 0
    assert prompts._fit(p, task, ["# YOUR TASK #1\nx", "a" * 100], ["", "a" * 100]) != []


def test_a_forked_run_is_not_counted_and_the_size_line_gives_the_median_per_role_and_the_runs_over_the_cap(env, monkeypatch):
    from ttp import promptdrift, prompts
    p = _capped_project(env)
    restrictions = prompts.restrictions_block(p)
    task = "# YOUR TASK #5: t\n" + "t" * 5000
    for n in (10000, 20000, 30000):
        _add_sized_run(p, "worker", "w" * n + "\n\n" + task + "\n\n# next", system=restrictions)
    forked = _add_sized_run(p, "worker", "x" * 90000, system=restrictions, forked=True)
    _add_sized_run(p, "reviewer", "r" * 2000, system="s" * 1000 + restrictions)
    assert promptdrift.counted_bytes(p, forked) is None
    got = promptdrift.sizes(p, time.time())
    assert got["worker"]["runs"] == 3 and got["worker"]["median"] == 20000 + len("\n\n") + len("\n# next")
    assert got["reviewer"] == {"median": 3000, "runs": 1, "over": 0, "cut": 0, "appended": 0}
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: 25000)
    again = promptdrift.sizes(p, time.time())
    assert again["worker"]["over"] == 1 and again["reviewer"]["over"] == 0
    assert "over" in promptdrift.size_line(p, time.time())
    assert promptdrift.size_line(p, time.time() + 3 * 86400) == ""


def test_a_system_prompt_inlined_into_the_prompt_counts_once(env):
    from ttp import promptdrift, prompts
    p = _capped_project(env)
    restrictions = prompts.restrictions_block(p)
    system = "s" * 20000 + restrictions
    task = "# YOUR TASK #5: t\n" + "t" * 500
    own = _add_sized_run(p, "worker", "w" * 3000 + "\n\n" + task, system=system)
    inline = _add_sized_run(p, "worker", system + "\n\n" + "w" * 3000 + "\n\n" + task, system=system)
    assert promptdrift.counted_bytes(p, inline) - promptdrift.counted_bytes(p, own) == len("\n\n")


def test_a_worker_run_sees_each_rule_sentence_once_across_its_system_prompt_and_task(env):
    """No rule sentence of worker.md or a kind prompt reaches a code, review or work run twice, in the
    system prompt and the task message together: each keeps one copy. The kind sections ride in the
    task message, so a provider that inlines the system prompt or has none still sees every rule."""
    import re
    from ttp.prompts import worker_system, worker_task
    p = _capped_project(env)
    system = worker_system(p)
    for kind in ("code", "review", "work"):
        t = p.db.task(p.db.add_task(f"tune the flange path {kind}", "Edit src/flange.py only.", kind=kind,
                                    tier="standard", origin="user"))
        task = worker_task(p, t, str(p.root), "b")
        if kind != "work":
            assert f"# {kind.capitalize()} task" in task and f"# {kind.capitalize()} task" not in system
        seen, twice = set(), []
        for part in (system, task):
            for s in re.split(r"(?<=[.:;!?])\s+", re.sub(r"\s+", " ", part)):
                s = s.lstrip("- ")
                if len(s) >= 60 and not s.startswith("#"):
                    if s in seen:
                        twice.append(s)
                    seen.add(s)
        assert not twice, (kind, twice[:3])


def test_with_own_pushes_off_a_code_run_gets_only_the_push_sections_it_can_use_and_stays_under_the_cap(env):
    """Own pushes off (only the push branch can be published): a code run that may not land itself is sent
    neither kind-code.md's landing section nor its pull request one, while the shared-branch push ban and
    worker.md's PR rules still reach it once each; a run that may land itself keeps the landing section, one
    that carries a PR branch the PR section. A code run of a project with a long charter and memory counts
    under the prompt cap."""
    from ttp import promptdrift, prompts
    p = _capped_project(env, goals=30)
    p.set_config("delivery.own_push", "off")
    t = _a_task(p)

    def sent(task, branch="ttp/t1-x"):
        prompt = prompts.worker_task(p, task, str(p.root), branch)
        return prompts.worker_system(p, task) + "\n\n" + prompt, prompt

    full, prompt = sent(t)
    assert prompts.LANDING_SECTION not in full and prompts.PR_SECTION not in full, prompt
    for rule in ("NEVER push to or force-push a shared branch", "NEVER mark a PR ready for review",
                 "NEVER merge, unless", "ends with the hidden line `<!-- ttp -->`",
                 "never plain `ttp push` in the background"):
        assert " ".join(full.split()).count(rule) == 1, rule
    p.set_config("delivery.push_branch", "dev/widget")
    p.set_config("delivery.code_tasks_may_push", True)
    full, prompt = sent(t)
    assert prompts.LANDING_SECTION in prompt and prompts.PR_SECTION not in prompt
    assert full.count("Exit codes (of `ttp push --detach`") == 1
    run = p.runs / "sized"   # the common code run: it lands itself and carries no PR
    run.mkdir(parents=True)
    (run / "system.md").write_text(prompts.worker_system(p, t))
    (run / "prompt.md").write_text(prompt)
    assert promptdrift.counted_bytes(p, run) < prompts.PROMPT_MAX_BYTES
    p.db.update_task(t["id"], pr_url="https://github.com/acme/widgets/pull/7")
    assert prompts.PR_SECTION in sent(p.db.task(t["id"]))[1]


def test_the_prompt_cap_records_what_it_cut_and_keeps_the_restrictions(env):
    """A prompt past worker.prompt_max_bytes loses its flex parts in the stated order, fit_cuts names each cut
    and the binding restrictions stay verbatim."""
    from ttp.prompts import fit_cuts, prompt_cap, restrictions_block, worker_system, worker_task
    p = _capped_project(env, goals=30)
    task = _a_task(p)
    worker_task(p, task, str(p.root), None)
    assert fit_cuts(p) is None
    p.set_config("worker.prompt_max_bytes", 6000)
    prompt = worker_task(p, task, str(p.root), None)
    cuts = fit_cuts(p)
    assert [c[0] for c in cuts["cut"]][:2] == ["charter_repeat", "charter_more"] and all(c[1] > 0 for c in cuts["cut"])
    assert restrictions_block(p) in worker_system(p, task) and "# YOUR TASK #" in prompt
    assert prompt_cap(p) == 6000


def test_the_size_line_counts_runs_whose_prompt_the_cap_cut_and_the_text_added_after_it(env):
    from ttp import promptdrift, prompts
    p = _capped_project(env)
    system = prompts.restrictions_block(p)
    cut = {"cut": [["memory", 900]], "over": 40, "appended": 1500}
    for n in (1000, 3000):
        _add_sized_run(p, "worker", "w" * n, system=system, note={"prompt_cuts": {**cut, "appended": n}})
    _add_sized_run(p, "worker", "w" * 500, system=system)
    _add_sized_run(p, "worker", "w" * 800, system=system, note={"prompt_cuts": {"cut": [], "over": 40, "appended": 5000}})
    got = promptdrift.sizes(p, time.time())["worker"]
    assert got["cut"] == 2, "a run over the cap only for the text added after _fit had nothing cut"
    assert got["appended"] == 3000   # the median over the three runs that have the note
    assert "2 worker runs had text cut to fit it, 3000 B added after the cut" in promptdrift.size_line(p, time.time())


def test_final_cuts_weighs_the_whole_prompt_and_is_empty_within_the_cap(env):
    from ttp import promptdrift
    from ttp.prompts import worker_system, worker_task
    p = _capped_project(env)
    p.set_config("worker.prompt_max_bytes", 60000)
    task = _a_task(p)
    prompt = worker_task(p, task, str(p.root), None)
    system = worker_system(p, task)
    assert promptdrift.final_cuts(p, system, prompt, len(prompt.encode())) is None
    long = prompt + "\n\n" + "x" * 70000   # appended after the fit: nothing cut, yet over the 60 000 B cap
    got = promptdrift.final_cuts(p, system, long, len(prompt.encode()))
    assert got["cut"] == [] and got["appended"] == 70002 and got["over"] > 10000


def test_each_banned_clause_an_exception_narrows_is_printed_once_and_each_exception_cites_its_ids(env):
    """The charter stores a scoped exception once per ban it narrows; the BINDING block states each such ban
    once: on its own item when that item is exactly the ban, else in a list, either way under an id. Each
    exception is printed once, where its first copy stood, citing the ids of its bans (a ban stored twice for
    it is cited once; a ban two exceptions narrow keeps one id). The other items keep their text and order."""
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import restrictions_block
    p = make(env)
    sec = ["Restrictions", "Restrictions (added 2026-01-02, turn 5.0)"]   # a dated section names itself in parentheses
    bans = [f"Never touch box {i} (rule {i})." for i in range(9)]
    items = [f"- {b} (user msg #{10 + i})" if i < 6 else f"- {b} Keep it tidy. (user msg #{10 + i})"
             for i, b in enumerate(bans)]   # a ban that is a whole item, and one that is a sentence of an item

    def stored(text, pairs):
        return ["- " + SCOPED_EXCEPTION.format(clause=bans[i], section=sec[i % 2]) + text for i in pairs]

    soak = "Exception (user msg #4): the nightly soak may use every box for one hour. " + "x" * 400 + " (user msg #4)"
    solo = "Exception (user msg #5): the audit may read boxes 0 and 7. (user msg #5)"
    cites = stored(soak, [0, 1, 1, 2, 3, 4, 5, 6, 8])
    body = "\n".join(items[:3] + cites[:4] + ["- Keep content generic: no hostnames. (user msg #2)"] + cites[4:]
                    + stored(solo, [7, 0]) + items[3:])
    p.charter_path.write_text("# demo\n\n## Restrictions\n" + body + "\n")
    block = restrictions_block(p)
    lines = block.split("\n")
    assert block.count(soak) == 1 and block.count(solo) == 1
    ids = {}
    for i, b in enumerate(bans):   # a whole-item ban is stated once, with its id; a sentence of an item is listed too
        assert block.count(b) == (1 if i < 6 else 2), (i, block.count(b))
        line = next(x for x in lines if x.startswith("- [B") and b in x)
        assert (f'"{b}" ({sec[i % 2]})' in line) == (i >= 6), line
        ids[i] = line.split()[1]
    assert len(set(ids.values())) == 9
    tagged = lambda i: f"- {ids[i]} " + items[i][2:] if i < 6 else items[i]
    first = lines.index(tagged(2)) + 1
    wins = ", which holds everywhere except inside this scope, where this item wins: "
    assert lines[first] == f"- Exception to {', '.join(ids[i] for i in (0, 1, 2, 3, 4, 5, 6, 8))}{wins}{soak}"
    assert lines[first + 1:] == ["- Keep content generic: no hostnames. (user msg #2)",
                                 f"- Exception to {ids[7]}, {ids[0]}{wins}{solo}"] + [tagged(i) for i in range(3, 9)]
    assert len(body) - len(block) > 7 * len(soak)   # the 8 extra stored copies of soak are gone


def test_a_numbered_excepted_ban_keeps_its_number_and_takes_its_id(env):
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import restrictions_block
    p = make(env)
    clause = "Never merge without review."
    for marker in ("1.", "2)"):
        p.charter_path.write_text(f"# demo\n\n## Restrictions\n{marker} {clause} (user msg #1)\n- "
                                  + SCOPED_EXCEPTION.format(clause=clause, section="Restrictions")
                                  + "Exception (user msg #2): reviewed automation may merge.\n")
        block = restrictions_block(p)
        assert f"{marker} [B1] {clause} (user msg #1)" in block and f'"{clause}"' not in block, block


def test_one_ban_stored_in_two_sections_keeps_each_exception_on_its_own_sections_ban(env):
    """The block keeps no section headings, so a clause excepted in two sections is listed with each
    section and its own id, whatever order the bans and exceptions stand in, and each render is the same."""
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import restrictions_block
    p = make(env)
    clause = "Never merge without review."
    secs = ["Restrictions", "Restrictions (added 2026-12-01)"]
    exc = lambda sec, text: "- " + SCOPED_EXCEPTION.format(clause=clause, section=sec) + text
    texts = ["Exception (user msg #2): reviewed automation may merge.",
             "Exception (user msg #3): the release check may merge."]
    after = (f"## {secs[0]}\n1. {clause} (user msg #1)\n\n## {secs[1]}\n1. {clause} (user msg #5)\n\n"
             f"## Restrictions (added 2026-12-02)\n{exc(secs[0], texts[0])}\n{exc(secs[1], texts[1])}\n")
    beside = "\n\n".join(f"## {sec}\n{n}. {clause} (user msg #{m})\n{exc(sec, text)}"
                          for sec, n, m, text in zip(secs, (1, 2), (1, 5), texts)) + "\n"
    for body in (after, beside):
        p.charter_path.write_text("# demo\n\n" + body)
        block = restrictions_block(p)
        for k, (sec, text) in enumerate(zip(secs, texts), 1):
            assert f'- [B{k}] "{clause}" ({sec})' in block, block
            assert f"- Exception to [B{k}], which holds everywhere except inside this scope, where this item wins: {text}" in block
        assert "[B1] " + clause not in block and "[B2] " + clause not in block, block
        assert restrictions_block(p) == block


def test_rendered_exceptions_keep_precedence_and_bans_keep_every_item_above(env):
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import restrictions_block
    p = make(env)
    rows = [
        ("Never start optional work.",
         "(user msg #1371) Never start optional work. This is a further limit on top of every item above, "
         "all of which still hold as written.", "Exception (user msg #4): required work may start."),
        ("Never start variant work.",
         "(user msg #2334) Never start variant work. This is a further limit on top of every item above: "
         "all other limits still hold.", "Exception (user msg #5): the base check may start."),
    ]
    p.charter_path.write_text("# demo\n\n## Restrictions\n" + "\n".join(
        f"- {ban}\n- " + SCOPED_EXCEPTION.format(clause=clause, section="Restrictions") + text
        for clause, ban, text in rows) + "\n")
    block = restrictions_block(p)
    assert block.count("every item above") == 2
    for k, (clause, ban, text) in enumerate(rows, 1):
        assert f"- {ban}" in block
        assert (f"- Exception to [B{k}], which holds everywhere except inside this scope, where this item wins: "
                f"{text}") in block


def test_a_multiline_excepted_ban_is_tagged_on_its_own_item():
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import group_exceptions
    clause = "Never touch box 0 (rule 0)."
    exception = "- " + SCOPED_EXCEPTION.format(clause=clause, section="Restrictions") + \
                "the audit may inspect box 0. (user msg #4)"
    block = group_exceptions("- Never touch box 0\n  (rule 0). (user msg #3)\n" + exception)
    assert block.count("Never touch box 0") == 1, block
    assert "- [B1] Never touch box 0\n  (rule 0)." in block, block
    assert '[B1] "Never touch box 0' not in block, block


def test_a_numbered_scoped_exception_is_grouped_and_keeps_its_marker():
    from ttp.coordinator import SCOPED_EXCEPTION
    from ttp.prompts import group_exceptions
    clause = "Never touch box 0."
    exception = "1. " + SCOPED_EXCEPTION.format(clause=clause, section="Restrictions") + \
                "the audit may inspect box 0. (user msg #4)"
    block = group_exceptions(f"2. {clause} (user msg #3)\n{exception}")
    assert "Exception to [B1]," in block and 'Exception to "' not in block, block
    assert "\n1. Exception to [B1]," in block and "2. [B1] Never touch box 0." in block, block


def test_a_charter_without_scoped_exceptions_renders_its_restrictions_as_stored(env):
    from ttp.prompts import restrictions_block
    p = make(env)
    plain = "- Never push to main. (user msg #1)\n- Keep content generic: no hostnames. (user msg #2)"
    p.charter_path.write_text("# demo\n\n## Restrictions\n" + plain + "\n\n## Policies\n- Short.\n")
    assert restrictions_block(p).endswith("\n" + plain) and "Exception to" not in restrictions_block(p)


def test_an_over_size_prompt_gives_up_charter_before_memory_and_counts_the_text_appended_after_it(env, monkeypatch):
    """Past worker.prompt_max_bytes the charter digest first drops the goal lines the task's own charter block
    carries whole, then that block and the digest are shortened, all before the memory block; every Restrictions
    item, the pinned memory and the task stay, and the text the daemon appends after the fit counts against the
    cap, so the prompt sent fits it."""
    from ttp import promptdrift, prompts
    p = _capped_project(env, goals=30)
    task = _a_task(p)
    pinned = ["MEM-RULE: never delete another task's outputs."] + [f"Box {i} is the spare runner." for i in range(8)]
    rules = [x for x in prompts.charter_restrictions(p.charter_path.read_text()).splitlines() if x.startswith("- ")]
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: 0)
    free = prompts.worker_task(p, task, str(p.root), None)
    full = promptdrift.counted_size(p, prompts.worker_system(p, task), free)
    memory = prompts.worker_memory_block(p)
    assert memory in free and f"# {prompts.TASK_CHARTER_HEADER}" in free
    tail = "\n\n# ADDED BY THE DAEMON AFTER THE FIT\n" + "a" * 2000
    cap = full - len(memory.encode()) // 2
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: cap)
    prompt = prompts.worker_task(p, task, str(p.root), None, reserve=len(tail.encode()))
    system = prompts.fitted_system(p, prompts.worker_system(p, task))
    assert promptdrift.counted_size(p, system, prompt + tail) <= cap
    assert memory in prompt, "the charter gave way first: the memory block is whole"
    assert [c[0] for c in prompts.fit_cuts(p)["cut"]][0] == "charter_repeat"
    assert all(x in system for x in rules) and prompts.restrictions_block(p) in system
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: 1)   # nothing fits: the floor stays
    prompt = prompts.worker_task(p, task, str(p.root), None, reserve=len(tail.encode()))
    system = prompts.fitted_system(p, prompts.worker_system(p, task))
    assert all(x in prompt for x in pinned)
    assert all(x in system for x in rules) and "Edit src/flange.py only." in prompt
    assert [c[0] for c in prompts.fit_cuts(p)["cut"]] == ["charter_repeat", "charter_more", "charter", "rules"]
    assert "# CHARTER (" in system and f"# {prompts.TASK_CHARTER_HEADER}" in prompt, "the headings stay"
    from ttp.coordinator import clip
    head = f"# {prompts.TASK_CHARTER_HEADER}\n"
    goals = free[free.find(head) + len(head):].split("\n\n# ")[0].split("\n\n")
    for cap in (full - 2000, full - 4000, 1):   # the task's goals stay, whole or as their digest lines
        monkeypatch.setattr(prompts, "prompt_cap", lambda p: cap)
        prompt = prompts.worker_task(p, task, str(p.root), None)
        assert "charter_more" in [c[0] for c in prompts.fit_cuts(p)["cut"]], cap
        assert all(x in prompt or clip(x, prompts.GOAL_LINE_CHARS) in prompt for x in goals), cap
    monkeypatch.setattr(prompts, "prompt_cap", lambda p: 1)
    memory += "".join(f"\nUNPINNED-{i} " + "u" * 200 for i in range(20))   # unpinned lines go, the pinned stay
    got = "\n\n".join(prompts._fit(p, task, ["# YOUR TASK #1\nx", memory], ["", memory]))
    assert all(x in got for x in pinned) and "UNPINNED-0" not in got and prompts.fit_cuts(p)["cut"][-1][0] == "memory"
    monkeypatch.setattr(prompts, "worker_system", lambda p, task: "# SYSTEM WITHOUT A CHARTER DIGEST\n" + "s" * 500)
    prompts._fit(p, task, ["# YOUR TASK #1\nx", memory], ["", memory])
    assert prompts.fitted_system(p, "unchanged") == "unchanged", "no digest: the system prompt is never shortened"
