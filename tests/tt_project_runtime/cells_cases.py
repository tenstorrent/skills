# Requested-cells (a spec's `cells:` line) tests of tests/test_tt_project_runtime.py, which runs this file
# in its own namespace (see _include_cases there). Add new requested-cells tests here, not there.
from __future__ import annotations

from ttp.db import load_result

SWEEP = "Measure throughput at each power level.\ncells: 150W, 200W; 250W\nReport each as a metric."


def _finish_cells(env, p, spec, result, kind="question", title="power sweep", **kw):
    """A `kind` task with `spec` that hands off `result`; its done event's row."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    tid = p.db.add_task(title, spec, kind=kind, tier="standard", origin="coordinator", **kw)
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(result))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    return tid, p.db.one("SELECT * FROM events WHERE task=? AND kind='task_done'", (tid,))


def test_the_cells_line_is_parsed_with_either_separator_and_compared_normalised():
    from ttp import cells
    assert cells.requested(SWEEP) == ["150W", "200W", "250W"]
    assert cells.requested("cells: model A x 1 chip; model A  x 4 chips,") == ["model A x 1 chip",
                                                                             "model A x 4 chips"]
    # A list bullet and a capital are fine; a later line replaces an earlier one; a repeat counts once.
    assert cells.requested("- Cells: a, b\n  cells: B; c") == ["B", "c"]
    assert cells.requested("cells: a, A, b") == ["a", "b"]
    # Only the explicit line counts: never prose, a title or a cell named mid-line.
    assert cells.requested("Sweep cells: 1, 2, 3 in the title\nthe `cells:` line lists them") == []
    assert cells.requested("") == cells.requested(None) == [] and cells.check("no line", {}) is None
    # Case, whitespace and surrounding quotes are ignored; extra cells beyond the requested ones are fine.
    assert cells.check(SWEEP, {"cells": ["150 w", "`200W`", "250w", "300W"]})["missing"] == []
    assert cells.check(SWEEP, {"cells": "150W; 250W"})["missing"] == ["200W"]
    # Non-string entries never count as finished; an absent or junk field is unreported.
    assert cells.check(SWEEP, {"cells": [True, None, {"c": "150W"}, "150W"]})["missing"] == ["200W", "250W"]
    assert cells.check(SWEEP, {})["missing"] is None and cells.check(SWEEP, {"cells": 3})["missing"] is None
    assert cells.prefix(cells.check(SWEEP, {"cells": []})) == "partial: 0 of 3 cells (missing: 150W, 200W, 250W). "
    assert cells.prefix(cells.check(SWEEP, {})) == "cells unreported: 3 requested. "



def test_a_cell_name_ending_a_sentence_matches_its_hand_off_cell_without_the_punctuation():
    from ttp import cells
    # A one-word cell that ends the spec's sentence is still that cell, in a list or dict hand-off.
    spec = "Build the bundle.\ncells: report_card."
    assert cells.requested(spec) == ["report_card"]
    assert cells.check(spec, {"cells": {"report_card": {"valid": True, "entries": 30}}})["missing"] == []
    assert cells.check(spec, {"cells": ["report_card"]})["missing"] == []
    assert cells.check("cells: alpha, beta.", {"cells": ["alpha", "beta"]})["missing"] == []
    assert cells.check("cells: alpha; beta!", {"cells": "alpha, beta?"})["missing"] == []
    # Inside quotes or backticks too, and a hand-off key with a period matches the clean name.
    assert cells.requested('cells: `alpha.`, "beta?"') == ["`alpha`", '"beta"']
    assert cells.check("cells: alpha", {"cells": {"alpha.": 1}})["missing"] == []
    # A device id ends in a digit and keeps its dots; it matches only itself.
    assert cells.requested("cells: 81:00.0, 0000:82:00.0.") == ["81:00.0", "0000:82:00.0"]
    assert cells.check("cells: 81:00.0", {"cells": ["81:00"]})["missing"] == ["81:00.0"]
    assert cells.check("cells: 81:00.0", {"cells": ["81:00.0"]})["missing"] == []
    # A still-missing cell is named without its period.
    assert cells.prefix(cells.check("cells: alpha, beta.", {"cells": ["alpha"]})) == \
        "partial: 1 of 2 cells (missing: beta). "
    # A descriptive line stays refused.
    assert cells.problem("cells: one row per chip with its cause.") is not None


def test_a_done_whose_spec_cell_ends_with_a_period_is_not_partial_and_gets_no_hop(env):
    p = make(env)
    res = {"status": "done", "summary": "bundle built", "cells": {"report_card": {"valid": True, "entries": 30}}}
    tid, done = _finish_cells(env, p, "Build the bundle.\ncells: report_card.", res, title="bundle")
    assert load_result(p.db.task(tid)["result"])["summary"] == "bundle built"
    assert "partial" not in done["text"]
    assert not p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
    # A missing one hops under its clean name.
    tid2, done2 = _finish_cells(env, p, "cells: report_card, ledger.", dict(res, summary="half"), title="bundle")
    assert "missing: ledger)" in load_result(p.db.task(tid2)["result"])["summary"]


def test_a_dict_cells_field_counts_valid_rows_and_normalises_keys():
    from ttp import cells
    rows = {" 150 w ": {"tok_s": 41.2}, "`200W`": {"tok_s": 40.1, "valid": True}, "250w": "ok", "300W": None}
    assert cells.check(SWEEP, {"cells": rows}) == {"requested": ["150W", "200W", "250W"], "missing": [],
                                                 "unrunnable": []}
    # A number is a measurement, 0 included; True is a plain 'finished'.
    assert cells.check(SWEEP, {"cells": {"150W": 0, "200W": 0.0, "250W": True}})["missing"] == []


def test_a_dict_cell_marked_invalid_or_falsy_is_not_finished(env):
    from ttp import cells
    ok = {"150W": {"tok_s": 41.2}, "250W": {"tok_s": 39.0}}
    for bad in ("Invalid: reset by other project", "INVALID", "  invalid result", None, "", "  ", {},
                {"valid": False, "tok_s": 1}, False, []):
        got = cells.check(SWEEP, {"cells": dict(ok, **{"200W": bad})})
        assert got["missing"] == ["200W"], bad
        assert cells.prefix(got) == "partial: 2 of 3 cells (missing: 200W). ", bad
    # The daemon path names it in the summary and follows it up.
    p = make(env)
    res = {"status": "done", "summary": "measured", "cells": dict(ok, **{"200W": "Invalid: reset by other project"})}
    tid, done = _finish_cells(env, p, SWEEP, res)
    mark = "partial: 2 of 3 cells (missing: 200W). measured"
    assert load_result(p.db.task(tid)["result"])["summary"] == mark and mark in done["text"]
    hops = p.db.q("SELECT spec FROM tasks WHERE parent=?", (tid,))
    fup = p.db.q("SELECT text FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
    assert cells.requested(hops[0]["spec"] if hops else fup[0]["text"]) == ["200W"]


def test_the_list_form_is_unchanged_next_to_the_dict_form():
    from ttp import cells
    for listed, rows, missing in ((["150w", "250W"], {"150w": {"v": 1}, "250W": 2}, ["200W"]),
                                  (["150W", "200W", "250W"], {c: "ok" for c in ("150W", "200W", "250W")}, []),
                                  ([], {}, ["150W", "200W", "250W"])):
        assert cells.check(SWEEP, {"cells": listed})["missing"] == missing
        assert cells.check(SWEEP, {"cells": rows})["missing"] == missing
    # List entries are names, never rows: a dict or None entry still does not count.
    assert cells.check(SWEEP, {"cells": [{"150W": 1}, None, "200W"]})["missing"] == ["150W", "250W"]

def test_a_done_hand_off_covering_all_requested_cells_stays_unchanged(env):
    p = make(env)
    res = {"status": "done", "summary": "all three levels measured", "cells": ["150W", "200W", "250W"]}
    tid, done = _finish_cells(env, p, SWEEP, res)
    task = p.db.task(tid)
    assert task["status"] == "done" and load_result(task["result"])["summary"] == "all three levels measured"
    assert "partial" not in done["text"] and "cells unreported" not in done["text"]
    assert not p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))


def test_a_partial_done_is_marked_and_gets_a_continue_follow_up_for_only_the_missing_cells(env):
    from ttp import cells
    p = make(env)
    # 200W ran without a valid result, so the worker does not list it as finished.
    res = {"status": "done", "summary": "measured the sweep", "cells": ["150w"], "metrics": {"150W": "41.2"}}
    tid, done = _finish_cells(env, p, SWEEP, res)
    task = p.db.task(tid)
    mark = "partial: 1 of 3 cells (missing: 200W, 250W). measured the sweep"
    assert task["status"] == "done" and load_result(task["result"])["summary"] == mark
    assert mark in done["text"]
    # The missing cells' `continue:` follow-up: the daemon queues it as the next hop when it may, else it
    # is proposed to the coordinator, never added silently twice.
    hops = p.db.q("SELECT * FROM tasks WHERE parent=?", (tid,))
    fup = p.db.q("SELECT text FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
    spec = hops[0]["spec"] if hops else fup[0]["text"]
    assert len(hops) + (0 if hops else len(fup)) == 1, (hops, fup)
    assert f"continue: missing cells of #{tid} power sweep" in (hops[0]["title"] if hops else fup[0]["text"])
    assert cells.requested(spec) == ["200W", "250W"], spec
    assert "Measure throughput at each power level." in spec
    # The coordinator is woken by it unless the daemon queued the hop itself.
    assert done["status"] == ("handled" if hops else "queued")
    # A worker's own `continue:` follow-up with a cells line is kept instead of a second one.
    own = {"title": "continue: rest of the sweep", "spec": "Measure the rest.\ncells: 200W, 250W"}
    tid2, _ = _finish_cells(env, p, SWEEP, dict(res, followups=[own]))
    fups = [e["text"] for e in p.db.q("SELECT text FROM events WHERE task=? AND kind='followup_proposed'", (tid2,))]
    assert len(fups) == 1 and "continue: rest of the sweep" in fups[0], fups
    assert all(t["title"] == "continue: rest of the sweep"
               for t in p.db.q("SELECT title FROM tasks WHERE parent=?", (tid2,)))


def test_a_done_without_the_cells_field_is_marked_unreported_with_no_follow_up(env):
    p = make(env)
    tid, done = _finish_cells(env, p, SWEEP, {"status": "done", "summary": "sweep finished"})
    task = p.db.task(tid)
    assert task["status"] == "done"
    assert load_result(task["result"])["summary"] == "cells unreported: 3 requested. sweep finished"
    assert "cells unreported: 3 requested. sweep finished" in done["text"] and done["status"] == "queued"
    assert not p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))


def test_a_task_without_a_cells_line_is_unchanged_whatever_its_hand_off_holds(env):
    from ttp import cells
    p = make(env)
    assert cells.check("Measure throughput at 150W, 200W and 250W.", {"cells": ["150W"]}) is None
    for res in ({"status": "done", "summary": "measured it"}, {"status": "done", "summary": "measured it",
                                                                "cells": ["150W"]}):
        tid, done = _finish_cells(env, p, "Measure throughput at 150W, 200W and 250W.", res)
        assert load_result(p.db.task(tid)["result"])["summary"] == "measured it"
        assert "partial" not in done["text"] and "unreported" not in done["text"]
        assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
    # A failed or blocked hand-off on a cells line is not marked either: only a done one claims the cells.
    tid, _ = _finish_cells(env, p, SWEEP, {"status": "blocked", "summary": "no access", "question": "q"})
    assert load_result(p.db.task(tid)["result"])["summary"] == "no access"
    # Nor is a review's verdict, even when its spec quotes the reviewed task's cells line.
    tid, _ = _finish_cells(env, p, f"Review #1.\n{SWEEP}", {"status": "done", "summary": "approved"}, kind="review")
    assert load_result(p.db.task(tid)["result"])["summary"] == "approved"


def test_the_digest_recently_finished_line_shows_the_cells_prefix(env):
    from ttp import coordinator as coord
    p = make(env)
    tid, _ = _finish_cells(env, p, SWEEP, {"status": "done", "summary": "done", "cells": ["250W"]})
    tid2, _ = _finish_cells(env, p, SWEEP, {"status": "done", "summary": "also done"}, title="other sweep")
    p.db.x("UPDATE events SET status='handled'")
    digest = coord.digest(p, {}, [], [])
    line = next(x for x in digest.splitlines() if x.startswith(f"- #{tid} "))
    assert "partial: 1 of 3 cells (missing: 150W, 200W). done" in line, line
    line2 = next(x for x in digest.splitlines() if x.startswith(f"- #{tid2} "))
    assert "cells unreported: 3 requested. also done" in line2, line2


def test_only_a_worker_whose_spec_has_a_cells_line_is_told_about_the_cells_field(env):
    p = make(env)
    with_line = p.db.add_task("power sweep", SWEEP, kind="question", tier="light", origin="user")
    without = p.db.add_task("power sweep", "Measure throughput at 150W.", kind="question", tier="light", origin="user")
    prompt = worker_prompt(p, p.db.task(with_line), str(p.root), None)
    assert '"cells": [' in prompt and "A cell that ran without a valid result is not finished" in prompt
    assert "`cells` may also be\n  a dict name -> row" in prompt and "a string starting `invalid` is not finished" in prompt
    prompt = worker_prompt(p, p.db.task(without), str(p.root), None)
    assert '"cells": [' not in prompt and "valid result is not finished" not in prompt


def test_a_worker_written_partial_summary_still_gets_the_missing_cells_follow_up(env):
    p = make(env)
    res = {"status": "done", "summary": "partial: only 150W ran", "cells": ["150W"]}
    tid, _ = _finish_cells(env, p, SWEEP, res)
    got = load_result(p.db.task(tid)["result"])
    assert got["summary"] == "partial: only 150W ran" and got["cells_checked"] is True
    hops = p.db.q("SELECT spec FROM tasks WHERE parent=?", (tid,))
    fup = p.db.q("SELECT text FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
    assert len(hops) + (0 if hops else len(fup)) == 1, (hops, fup)


def test_a_summary_the_daemon_already_marked_is_not_marked_or_followed_up_twice(env):
    p = make(env)
    res = {"status": "done", "summary": "measured", "cells": ["150W"]}
    tid, _ = _finish_cells(env, p, SWEEP, res)
    sealed = load_result(p.db.task(tid)["result"])
    assert sealed["summary"].count("partial:") == 1
    n = len(p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))) + \
        len(p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,)))
    tid2, _ = _finish_cells(env, p, SWEEP, sealed)
    again = load_result(p.db.task(tid2)["result"])
    assert again["summary"] == sealed["summary"] and len(again["followups"]) == len(sealed["followups"])
    assert n == 1


def test_a_complete_matrix_gets_no_mark_or_seal(env):
    p = make(env)
    res = {"status": "done", "summary": "ok", "cells": ["150W", "200W", "250W"]}
    tid, _ = _finish_cells(env, p, SWEEP, res)
    got = load_result(p.db.task(tid)["result"])
    assert got["summary"] == "ok" and "cells_checked" not in got


DESCRIBED = "cells: one row per remaining chip from step 1: unit, location, k/N, cause or clean"


def test_only_an_enumerable_cells_line_requests_cells():
    """A descriptive `cells:` line split on its commas into fake cells ('location', 'k/N', ...) and marked
    full hand-offs partial: a line counts only when every part is a short name."""
    from ttp import cells
    assert cells.requested(DESCRIBED) == [] and cells.check(DESCRIBED, {"cells": ["unit"]}) is None
    assert cells.ignored(DESCRIBED) == [DESCRIBED.split(":", 1)[1].strip()]
    # Bare device ids keep their ':' (one space-free token); a ':' after free text or before a space is prose.
    assert cells.requested("cells: 81:00.0, 0000:82:00.0; c1") == ["81:00.0", "0000:82:00.0", "c1"]
    assert cells.requested("cells: a, b, c") == ["a", "b", "c"]
    for bad in ("cells: per chip: a, b", "cells: chip 81:00.0, b", "cells: a:, b", "cells: :a",
                "cells: a (one per chip), b", "cells: a, [b]", "cells: the full sweep at each level, then a summary",
                "cells: a, run every test on every chip.", "cells: " + "x" * 41):
        assert cells.requested(bad) == [] and cells.ignored(bad) and cells.problem(bad), bad
    # One descriptive line does not void an enumerable one beside it; a spec without lines has no problem.
    assert cells.requested(f"{DESCRIBED}\ncells: a, b") == ["a", "b"]
    assert cells.problem(SWEEP) is None and cells.problem("no line") is None and cells.problem(None) is None


def test_a_descriptive_cells_line_is_refused_at_task_add_and_task_update(env):
    from ttp import coordinator as coord
    p = make(env)
    count = lambda: p.db.one("SELECT COUNT(*) n FROM tasks")["n"]
    before = count()
    out = coord.apply(p, [{"type": "task_add", "title": "chip scan", "kind": "work", "spec": f"Scan.\n{DESCRIBED}"}])
    assert len(out) == 1 and "task_add rejected" in out[0] and "one short name per measurement or test" in out[0]
    assert count() == before
    assert coord.apply(p, [{"type": "task_add", "title": "chip scan", "kind": "work",
                            "spec": "Scan.\ncells: 81:00.0, 82:00.0"}]) == []
    tid = p.db.one("SELECT id FROM tasks WHERE title='chip scan'")["id"]
    spec = p.db.task(tid)["spec"]
    out = coord.apply(p, [{"type": "task_update", "id": tid, "spec": DESCRIBED}])
    assert len(out) == 1 and f"#{tid} rejected" in out[0] and "description" in out[0]
    assert p.db.task(tid)["spec"] == spec


def test_a_stored_descriptive_cells_line_never_marks_a_done_partial_or_starts_a_continue(env):
    """A spec stored before the spec check refused such lines: the done stays as reported, with a log line."""
    p = make(env)
    for res in ({"status": "done", "summary": "all chips clean", "cells": ["chip 0", "chip 1"]},
                {"status": "done", "summary": "all chips clean"}):
        tid, done = _finish_cells(env, p, f"Scan every chip.\n{DESCRIBED}", res, title="chip scan")
        got = load_result(p.db.task(tid)["result"])
        assert got["summary"] == "all chips clean" and "cells_checked" not in got
        assert "partial" not in done["text"] and "unreported" not in done["text"]
        assert not p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))
        assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
        assert f"task {tid}: ignored a non-enumerable cells: line" in (p.logs / "daemon.log").read_text()


GRID = "Run each model at each effort.\ncells: model-a lo, model-b hi, model-c lo, model-d lo"


def _hop_cells_of(p, tid):
    """The cells of #tid's `continue:` hop, queued or proposed; None when there is neither."""
    from ttp import cells
    hops = p.db.q("SELECT spec FROM tasks WHERE parent=? AND title LIKE 'continue:%'", (tid,))
    fup = [e["text"] for e in p.db.q("SELECT text FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
           if "continue:" in e["text"]]
    assert len(hops) + len(fup) <= 1, (hops, fup)
    return cells.requested(hops[0]["spec"]) if hops else cells.requested(fup[0]) if fup else None


def test_the_unrunnable_field_takes_a_dict_lines_or_rows_and_needs_a_reason():
    from ttp import cells
    want = {"model-blo": "gone", "81:00.0": "card removed"}
    for got in ({"model-b lo": "gone", "81:00.0": "card removed", "x": ""},
                ["model-b lo: gone", "81:00.0: card removed", "x", {"cell": "y"}],
                "model-b lo: gone\n81:00.0: card removed; x:",
                [{"cell": "Model-B  lo", "why": "gone"}, {"cell": "81:00.0", "reason": "card removed"}]):
        assert {k: v[1] for k, v in cells.unrunnable({"cells_unrunnable": got}).items()} == want, got
    assert cells.unrunnable({"cells_unrunnable": 3}) == {} and cells.unrunnable(None) == {}


def test_a_tried_rejection_counts_only_as_the_newest_entry_naming_the_whole_cell():
    from ttp import cells
    rej = {"title": "model-a lo at max", "outcome": "rejected", "result": "404 model_not_found"}
    assert list(cells.rejected([rej], ["model-a lo", "model-a"])) == ["model-alo"]
    assert cells.rejected([rej, {"title": "model-a lo retry", "outcome": "kept"}], ["model-a lo"]) == {}
    assert cells.rejected([{"title": "model-a lot", "outcome": "rejected"}], ["model-a lo"]) == {}
    assert list(cells.rejected([{"title": "x", "outcome": "kept"}, rej], ["model-a lo"])) == ["model-alo"]


def test_a_partial_whose_missing_cells_no_hop_can_produce_gets_no_hop_and_a_recorded_reason(env):
    p = make(env)
    # model-c lo is another open task's; reviews and finished tasks naming a cell own nothing.
    owner = p.db.add_task("work: run model-c", "Run it.\ncells: model-c lo", kind="work")
    p.db.add_task("review #1", "Check it.\ncells: model-d lo", kind="review")
    gone = p.db.add_task("work: run model-d", "Run it.\ncells: model-d lo", kind="work")
    p.db.update_task(gone, status="done")
    res = {"status": "done", "summary": "ran the grid", "cells": ["model-a lo"],
           "cells_unrunnable": {"model-b hi": "provider returns 404 model_not_found"},
           "tried": [{"title": "model-d lo", "outcome": "rejected", "result": "not listed by the provider"}]}
    tid, done = _finish_cells(env, p, GRID, res)
    got = load_result(p.db.task(tid)["result"])
    assert got["summary"].startswith("partial: 1 of 4 cells (missing: model-c lo, model-d lo; unrunnable: model-b hi).")
    assert _hop_cells_of(p, tid) is None and got["followups"] == []
    assert got["cells_no_hop"] == ["model-b hi: unrunnable (provider returns 404 model_not_found)",
                                   f"model-c lo: owned by open #{owner}",
                                   "model-d lo: tried and rejected: not listed by the provider"]
    assert "No continue hop for missing cells" in done["text"] and f"owned by open #{owner}" in done["text"]
    assert done["status"] == "queued"   # the coordinator sees the reason


def test_a_continue_hop_whose_every_missing_cell_is_unrunnable_or_rejected_queues_no_further_hop(env):
    # A `continue:` hop that ran nothing new: its one missing cell belongs to work it must not duplicate.
    # Neither the unrunnable reason nor a tried rejection of that cell may make the done path hop again.
    p = make(env)
    spec = "Finish the re-measure.\ncells: measure-after"
    first = p.db.add_task("re-measure", spec, kind="work")
    p.db.update_task(first, status="done")
    for extra in ({"cells_unrunnable": {"measure-after": "owned by a later task that runs it once the change lands"},
                   "tried": [{"title": "run measure-after in this hop", "outcome": "rejected",
                              "result": "duplicate of the later task"}]},
                  {"tried": [{"title": "measure-after", "outcome": "rejected", "result": "duplicate of the later task"}]}):
        res = {"status": "done", "summary": "ran nothing new", "cells": {"ref-cache": "done"}, **extra}
        tid, done = _finish_cells(env, p, spec, res, kind="work", title="continue: missing cells of re-measure",
                                  parent=first)
        got = load_result(p.db.task(tid)["result"])
        why = "unrunnable" if "cells_unrunnable" in extra else "missing"
        assert got["summary"].startswith(f"partial: 0 of 1 cells ({why}: measure-after)."), got["summary"]
        assert _hop_cells_of(p, tid) is None and got["followups"] == [], extra
        assert not p.db.q("SELECT id FROM tasks WHERE parent=?", (tid,))
        assert len(got["cells_no_hop"]) == 1 and got["cells_no_hop"][0].startswith("measure-after: ")
        assert "No continue hop for missing cells" in done["text"]


def test_a_mixed_partial_hops_only_for_its_runnable_unowned_cells(env):
    p = make(env)
    p.db.add_task("work: run model-c", "Run it.\ncells: model-c lo", kind="work")
    res = {"status": "done", "summary": "ran the grid", "cells": ["model-a lo"],
           "cells_unrunnable": ["model-b hi: provider returns 404 model_not_found"]}
    tid, done = _finish_cells(env, p, GRID, res)
    assert _hop_cells_of(p, tid) == ["model-d lo"]
    got = load_result(p.db.task(tid)["result"])
    assert [x.split(":")[0] for x in got["cells_no_hop"]] == ["model-b hi", "model-c lo"]
    assert "No continue hop for missing cells" in done["text"]


def test_a_plain_partial_hops_for_every_missing_cell_as_before(env):
    p = make(env)
    # A rejection with newer evidence after it, and one for a finished cell, take nothing out.
    res = {"status": "done", "summary": "ran the grid", "cells": ["model-a lo"],
           "tried": [{"title": "model-b hi", "outcome": "rejected"}, {"title": "model-b hi", "outcome": "kept"},
                     {"title": "model-a lo", "outcome": "rejected"}]}
    tid, done = _finish_cells(env, p, GRID, res)
    assert _hop_cells_of(p, tid) == ["model-b hi", "model-c lo", "model-d lo"]
    assert "cells_no_hop" not in load_result(p.db.task(tid)["result"])
    assert "No continue hop" not in done["text"]


def test_a_rejection_by_an_earlier_hop_of_the_chain_counts_for_a_day(env):
    import time as _t
    p = make(env)
    first = p.db.add_task("grid", GRID, kind="question")
    p.db.update_task(first, status="done", result=json.dumps(
        {"status": "done", "tried": [{"title": "model-b hi", "outcome": "rejected", "result": "404"}]}))
    res = {"status": "done", "summary": "ran more", "cells": ["model-a lo", "model-c lo"]}
    tid, _ = _finish_cells(env, p, GRID, res, title="continue: missing cells of grid", parent=first)
    assert _hop_cells_of(p, tid) == ["model-d lo"]
    # Older than a day, it is no evidence any more.
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (_t.time() - 2 * 86400, first))
    tid2, _ = _finish_cells(env, p, GRID, res, title="continue: missing cells of grid", parent=first)
    assert _hop_cells_of(p, tid2) == ["model-b hi", "model-d lo"]


def _wrongly_partial(env, p, monkeypatch, res, title="power sweep"):
    """A done SWEEP task an older, buggy cells check marked as finishing none of its cells, then the check
    fixed; its daemon `continue:` hop (queued as a task when the daemon did not queue it itself)."""
    from ttp import cells
    with monkeypatch.context() as m:
        m.setattr(cells, "check", lambda spec, r: {"requested": cells.requested(spec),
                                                    "missing": cells.requested(spec)})
        tid, _ = _finish_cells(env, p, SWEEP, res, title=title)
    assert load_result(p.db.task(tid)["result"])["summary"].startswith("partial: 0 of 3 cells")
    hop = p.db.one("SELECT id FROM tasks WHERE parent=? AND title=?", (tid, cells.hop_title(p.db.task(tid))))
    hop_id = hop["id"] if hop else p.db.add_task(cells.hop_title(p.db.task(tid)), "cells: 150W", parent=tid,
                                                 origin="coordinator")
    return tid, hop_id


def _rejudge(p, capsys, *args):
    from ttp import cli
    code = 0
    try:
        cli.main(["task", p.name, "rejudge", *map(str, args)])
    except SystemExit as e:
        code = e.code
    out = capsys.readouterr()
    return code, out.out + out.err


ALL_CELLS = {"status": "done", "summary": "measured the sweep", "cells": ["150W", "200W", "250W"]}


def test_rejudge_clears_a_wrong_partial_mark_cancels_its_unstarted_hop_and_a_second_run_is_a_no_op(
        env, monkeypatch, capsys):
    from ttp import cells
    p = make(env)
    tid, hop = _wrongly_partial(env, p, monkeypatch, ALL_CELLS)
    code, out = _rejudge(p, capsys, tid)
    assert code == 0, out
    got = load_result(p.db.task(tid)["result"])
    assert got["summary"] == "measured the sweep" and "cells_checked" not in got, got
    assert not any(f.get("title") == cells.hop_title(p.db.task(tid)) for f in got.get("followups") or [])
    assert p.db.task(tid)["status"] == "done"
    assert "- summary: partial: 0 of 3 cells" in out and "+ summary: measured the sweep" in out, out
    assert f"cancelled #{hop}" in out, out
    h = p.db.task(hop)
    assert h["status"] == "cancelled" and f"rejudge of #{tid}" in h["blocked_reason"], h
    ev = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_rejudged'", (tid,))
    assert len(ev) == 1 and "partial: 0 of 3" in ev[0]["text"], ev
    data = json.loads(ev[0]["data"])
    assert data["before"]["prefix"].startswith("partial: 0 of 3") and data["before"]["keys"]["cells_checked"]
    assert data["after"] == {"prefix": "", "keys": {}} and data["cancelled"] == [hop], data
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed' AND status='queued'", (tid,))
    # Idempotent: the same verdict changes nothing and logs nothing.
    row = p.db.task(tid)["result"]
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and "nothing to change" in out, out
    assert p.db.task(tid)["result"] == row
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='task_rejudged'", (tid,))) == 1


def test_rejudge_keeps_a_hop_that_started_and_reports_it(env, monkeypatch, capsys):
    p = make(env)
    tid, hop = _wrongly_partial(env, p, monkeypatch, ALL_CELLS)
    p.db.update_task(hop, status="running")
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and f"kept #{hop}" in out and "(running)" in out, out
    assert p.db.task(hop)["status"] == "running"
    assert load_result(p.db.task(tid)["result"])["summary"] == "measured the sweep"
    # A queued hop that already had a run (a retry) started too: kept.
    tid2, hop2 = _wrongly_partial(env, p, monkeypatch, ALL_CELLS, title="second sweep")
    p.db.x("INSERT INTO runs(task, role, started, status) VALUES(?, 'worker', ?, 'failed')", (hop2, time.time()))
    code, out = _rejudge(p, capsys, tid2)
    assert code == 0 and f"kept #{hop2}" in out and p.db.task(hop2)["status"] == "queued", out


def test_rejudge_dry_run_shows_the_change_and_writes_nothing(env, monkeypatch, capsys):
    p = make(env)
    tid, hop = _wrongly_partial(env, p, monkeypatch, ALL_CELLS)
    row = p.db.task(tid)["result"]
    code, out = _rejudge(p, capsys, tid, "--dry-run")
    assert code == 0 and "dry run" in out and "+ summary: measured the sweep" in out, out
    assert f"would cancel #{hop}" in out, out
    assert p.db.task(tid)["result"] == row and p.db.task(hop)["status"] == "queued"
    assert not p.db.q("SELECT id FROM events WHERE kind='task_rejudged'")


def test_rejudge_never_clears_a_mark_the_cells_or_a_project_check_still_earn(env, monkeypatch, capsys):
    from ttp import cells
    p = make(env)
    # 250W is really missing: the mark is updated to the true detail, the seal and the hop stay.
    tid, hop = _wrongly_partial(env, p, monkeypatch, dict(ALL_CELLS, cells=["150W", "200W"]))
    code, out = _rejudge(p, capsys, tid)
    got = load_result(p.db.task(tid)["result"])
    assert code == 0 and got["summary"] == "partial: 2 of 3 cells (missing: 250W). measured the sweep", (out, got)
    assert got["cells_checked"] is True and p.db.task(hop)["status"] == "queued"
    assert any(f.get("title") == cells.hop_title(p.db.task(tid)) for f in got.get("followups") or [])
    row = p.db.task(tid)["result"]
    code, out = _rejudge(p, capsys, tid)
    assert "nothing to change" in out and p.db.task(tid)["result"] == row
    # A project hand-off check that fails leaves the wrong-looking record as it is, exit 1.
    tid2, hop2 = _wrongly_partial(env, p, monkeypatch, ALL_CELLS, title="second sweep")
    row = p.db.task(tid2)["result"]
    cfg = json.loads(p.config_path.read_text())
    cfg["worker"] = {"handoff_checks": [{"name": "verified", "run": "echo not verified; exit 1"}]}
    p.config_path.write_text(json.dumps(cfg))
    code, out = _rejudge(p, capsys, tid2)
    assert code == 1 and "'verified' still fails" in out and "not verified" in out, out
    assert p.db.task(tid2)["result"] == row and p.db.task(hop2)["status"] == "queued"


def test_rejudge_keeps_a_true_mark_on_a_failed_task_and_adds_none(env, monkeypatch, capsys):
    """A partial task requeued and its run reaped as failed keeps its stored hand-off: the cells verdict
    still runs on it, so a mark the cells earn is updated, never cleared, and its hop stays queued."""
    from ttp import cells
    p = make(env)
    tid, hop = _wrongly_partial(env, p, monkeypatch, dict(ALL_CELLS, cells=["150W", "200W"]))
    p.db.update_task(tid, status="failed")
    code, out = _rejudge(p, capsys, tid)
    got = load_result(p.db.task(tid)["result"])
    assert code == 0 and got["summary"] == "partial: 2 of 3 cells (missing: 250W). measured the sweep", (out, got)
    assert got["cells_checked"] is True and p.db.task(hop)["status"] == "queued", out
    assert any(f.get("title") == cells.hop_title(p.db.task(tid)) for f in got.get("followups") or [])
    assert p.db.task(tid)["status"] == "failed"
    # A wrong mark on a failed task whose cells all finished is still cleared.
    tid2, hop2 = _wrongly_partial(env, p, monkeypatch, ALL_CELLS, title="second sweep")
    p.db.update_task(tid2, status="failed")
    code, out = _rejudge(p, capsys, tid2)
    assert code == 0 and load_result(p.db.task(tid2)["result"])["summary"] == "measured the sweep", out
    assert p.db.task(hop2)["status"] == "cancelled"
    # A failed task the daemon never marked gets no mark (the daemon marks only done hand-offs).
    tid3 = p.db.add_task("third sweep", SWEEP, origin="coordinator")
    row = json.dumps({"status": "failed", "summary": "box died", "cells": ["150W"]})
    p.db.update_task(tid3, status="failed", result=row)
    code, out = _rejudge(p, capsys, tid3)
    assert code == 0 and "nothing to change" in out and p.db.task(tid3)["result"] == row, out


def test_rejudge_is_refused_for_an_unfinished_task_or_from_another_projects_run(env, monkeypatch, capsys):
    p = make(env)
    tid = p.db.add_task("still queued", SWEEP, origin="coordinator")
    code, out = _rejudge(p, capsys, tid)
    assert code and "needs a done or failed task" in out, out
    monkeypatch.setenv("TTP_PROJECT", str(env["tmp"] / "another-root"))
    code, out = _rejudge(p, capsys, tid)
    assert code and "another project" in out, out


# A pair grid named '<group> x <seed>/<seed>': '/' is part of a cell's name, never a separator.
PAIRS = ("grp-a x 101/202", "grp-a x 303/404", "grp-a x 505/606", "grp-b x 101/202", "grp-b x 303/404",
         "grp-b x 505/606")
PAIR_SPEC = "Score each seed pair against the sheet.\n\ncells: " + ", ".join(PAIRS) + "\n\nReturn: one row per cell."


def test_a_cells_line_keeps_names_with_a_slash_whole():
    from ttp import cells
    assert cells.requested(PAIR_SPEC) == list(PAIRS)
    assert cells.split("grp-a/101, grp-a/202; grp-b/101/202") == ["grp-a/101", "grp-a/202", "grp-b/101/202"]
    assert cells.enumerable(", ".join(PAIRS)) and cells.ignored(PAIR_SPEC) == []
    row = {"verdict": "pass", "score": 0.25}
    assert cells.check(PAIR_SPEC, {"cells": {c: row for c in PAIRS}})["missing"] == []
    assert cells.check(PAIR_SPEC, {"cells": "grp-a x 101/202, grp-b x 505/606"})["missing"] == list(PAIRS[1:5])


def _slash_split_mark(env, p, cells_done, started=False):
    """A done task whose stored hand-off a project-local cells rule marked by splitting its cells line on '/'
    as well: a 'partial: 0 of 32' prefix over the worker's summary (cut to 1500 chars), the finding under
    `partial` and a `continue:` follow-up with a `cells:` line, which a hop task and a queued proposal took
    up. The worker's own result.json stays in its run's folder. (task id, hop id, the stored result)"""
    import itertools
    tid = p.db.add_task("score the pair grid", PAIR_SPEC, kind="work", origin="coordinator")
    own = {"status": "done", "summary": "scored all six pairs; every one passes",
           "cells": {c: {"verdict": "pass"} for c in cells_done},
           "followups": [{"title": "enable the anchor for both groups", "spec": "Turn it on and check one job."}]}
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(own))
    p.db.x("INSERT INTO runs(task, role, started, ended, dir, status) VALUES(?, 'worker', ?, ?, ?, 'ok')",
           (tid, time.time() - 60, time.time(), str(run_dir)))
    bogus = ["/".join(x) for x in itertools.product(*[("grp-a", "101/202/303/404")] * 5)]   # names over 40 chars
    head = f"partial: 0 of {len(bogus)} cells (missing: {', '.join(bogus)})"
    title = f"continue: score the pair grid: cells {', '.join(bogus)}"[:200]
    stored = {**own, "summary": f"{head}. Not finished: never report this as the full result. {own['summary']}"[:1500],
              "partial": {"have": 0, "of": len(bogus), "valid": [], "missing": bogus},
              "followups": [*own["followups"], {"title": title, "spec": f"Finish #{tid}.\ncells: {', '.join(bogus)}"}]}
    p.db.update_task(tid, status="done", result=json.dumps(stored))
    hop = p.db.add_task(title, f"cells: {', '.join(bogus)}", parent=tid, origin="coordinator")
    if started:
        p.db.update_task(hop, status="running")
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
           (time.time(), "daemon", "followup_proposed", "low", f"#{tid} proposes: {title}", "queued", tid))
    return tid, hop, stored


def test_rejudge_drops_a_cells_mark_a_project_rule_built_by_splitting_on_slash(env, monkeypatch, capsys):
    p = make(env)
    tid, hop, stored = _slash_split_mark(env, p, PAIRS)
    row = p.db.task(tid)["result"]
    # The dry run names every change and writes nothing.
    code, out = _rejudge(p, capsys, tid, "--dry-run")
    assert code == 0 and "nothing to change" not in out, out
    assert "- summary: partial: 0 of 32 cells" in out and "+ summary: scored all six pairs" in out, out
    assert "all 6 requested cells reported" in out, out
    assert "- key: partial" in out and f"- followup: {stored['followups'][1]['title']}" in out, out
    assert f"would cancel #{hop}" in out, out
    assert p.db.task(tid)["result"] == row and p.db.task(hop)["status"] == "queued"
    assert not p.db.q("SELECT id FROM events WHERE kind='task_rejudged'")
    # The real run applies exactly those changes.
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and f"cancelled #{hop}" in out, out
    got = load_result(p.db.task(tid)["result"])
    assert got["summary"] == "scored all six pairs; every one passes" and "partial" not in got, got
    assert [f["title"] for f in got["followups"]] == ["enable the anchor for both groups"], got
    assert got["cells"] == stored["cells"] and p.db.task(tid)["status"] == "done"
    assert p.db.task(hop)["status"] == "cancelled"
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed' AND status='queued'", (tid,))
    ev = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_rejudged'", (tid,))
    assert len(ev) == 1 and "partial: 0 of 32 cells" in ev[0]["text"], ev
    assert json.loads(ev[0]["data"])["cancelled"] == [hop]
    # A second run finds the record right.
    row = p.db.task(tid)["result"]
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and "nothing to change" in out and p.db.task(tid)["result"] == row, out


def test_rejudge_keeps_a_started_hop_of_a_dropped_project_rule_mark_and_reports_it(env, monkeypatch, capsys):
    p = make(env)
    tid, hop, _ = _slash_split_mark(env, p, PAIRS, started=True)
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and f"kept #{hop}" in out and "(running)" in out, out
    assert p.db.task(hop)["status"] == "running"
    assert load_result(p.db.task(tid)["result"])["summary"] == "scored all six pairs; every one passes"


def test_rejudge_keeps_a_project_rule_mark_the_cells_still_earn_or_cannot_place(env, monkeypatch, capsys):
    from pathlib import Path
    p = make(env)
    # Two pairs really missing from the hand-off: the mark, its finding, follow-up and hop all stay.
    tid, hop, stored = _slash_split_mark(env, p, PAIRS[:4])
    code, out = _rejudge(p, capsys, tid)
    got = load_result(p.db.task(tid)["result"])
    assert code == 0 and got["summary"] == stored["summary"] and got["partial"] == stored["partial"], out
    assert got["followups"] == stored["followups"] and p.db.task(hop)["status"] == "queued", out
    assert "all 6 requested" not in out and "cancel" not in out, out
    # A spec with no `cells:` line (the rule enumerated a title or labelled lines): nothing to judge it by.
    tid, hop, _ = _slash_split_mark(env, p, PAIRS)
    p.db.update_task(tid, spec="Score each seed pair against the sheet (a sweep).")
    row = p.db.task(tid)["result"]
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and "nothing to change" in out and p.db.task(tid)["result"] == row, out
    # The run's result.json is not this hand-off (another run, or gone): the mark is not provably the
    # daemon's, so it stays.
    for change in ("other", "gone"):
        tid, hop, _ = _slash_split_mark(env, p, PAIRS)
        rdir = Path(p.db.one("SELECT dir FROM runs WHERE task=?", (tid,))["dir"])
        if change == "gone":
            (rdir / "result.json").unlink()
        else:
            (rdir / "result.json").write_text(json.dumps({"status": "done", "summary": "x", "cells": {}}))
        row = p.db.task(tid)["result"]
        code, out = _rejudge(p, capsys, tid)
        assert code == 0 and "nothing to change" in out and p.db.task(tid)["result"] == row, (change, out)
    # A worker that wrote the 'partial:' words itself keeps them.
    tid = p.db.add_task("score again", PAIR_SPEC, kind="work", origin="coordinator")
    own = {"status": "done", "summary": "partial: 0 of 9 cells (missing: x). my words",
           "cells": {c: {"verdict": "pass"} for c in PAIRS}}
    rdir = env["tmp"] / f"run-{tid}"
    rdir.mkdir()
    (rdir / "result.json").write_text(json.dumps(own))
    p.db.x("INSERT INTO runs(task, role, started, dir, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (tid, time.time(), str(rdir)))
    p.db.update_task(tid, status="done", result=json.dumps(own))
    code, out = _rejudge(p, capsys, tid)
    assert code == 0 and "nothing to change" in out, out


def test_a_run_of_another_project_reads_tasks_here_but_never_changes_them(env, monkeypatch, capsys):
    # A dry-run worker replaying a real task's spec once ran its `ttp task <real project> superseded` here.
    from ttp import cli
    p = make(env)
    tid = p.db.add_task("landed elsewhere", "Goal: x.", origin="coordinator")
    p.db.update_task(tid, status="done")

    def task(*args):
        try:
            cli.main(["task", p.name, *map(str, args)])
        except SystemExit as e:
            return e.code, capsys.readouterr()
        return 0, capsys.readouterr()

    monkeypatch.setenv("TTP_RUN_DIR", str(env["tmp"] / "run"))
    monkeypatch.setenv("TTP_PROJECT", str(env["tmp"] / "another-root"))
    for args in (("superseded", tid, "#9"), ("cancel", tid), ("add", "sneaked in")):
        code, out = task(*args)
        assert code and "another project is refused" in out.out + out.err, (args, out)
    assert p.db.task(tid)["status"] == "done" and len(p.db.q("SELECT id FROM tasks")) == 1
    code, out = task("show", tid)
    assert not code and "landed elsewhere" in out.out, out
    monkeypatch.setenv("TTP_PROJECT", str(p.base))   # its own project: unchanged
    code, out = task("cancel", tid)
    assert "another project is refused" not in out.out + out.err, out


def test_cells_one_trailing_parenthetical_remark_is_dropped_and_the_names_are_the_cells(env):
    """Refused: `task_add rejected: its `cells: glm-codex, sonnet-codex, sonnet-mini, glm-mini-anchor (8 tasks
    each)` line is a description, not a list of cells`. One trailing parenthetical is a remark on the list: the
    four names are the cells, the spec stays as sent. A line still a description without it stays refused."""
    from ttp import cells, coordinator as coord
    p = make(env)
    spec = ("Run the four arms on the same tasks.\n"
            "cells: glm-codex, sonnet-codex, sonnet-mini, glm-mini-anchor (8 tasks each)\nReport each arm's pass rate.")
    assert coord.apply(p, [{"type": "task_add", "title": "arm bench", "kind": "work", "spec": spec}]) == []
    stored = p.db.one("SELECT spec FROM tasks WHERE title='arm bench'")["spec"]
    assert "glm-mini-anchor (8 tasks each)" in stored
    assert cells.requested(stored) == ["glm-codex", "sonnet-codex", "sonnet-mini", "glm-mini-anchor"]
    assert cells.ignored(stored) == []
    bad = "Run each chip.\ncells: one cell per chip id on the board (8 tasks each)"
    out = coord.apply(p, [{"type": "task_add", "title": "chip bench", "kind": "work", "spec": bad}])
    assert len(out) == 1 and "is a description, not a list of cells" in out[0], out
    assert cells.requested(bad) == [] and p.db.one("SELECT id FROM tasks WHERE title='chip bench'") is None
    more = "Check each project.\ncells: restore, ledger (plus one per other project the list shows)"
    out = coord.apply(p, [{"type": "task_add", "title": "project sweep", "kind": "work", "spec": more}])
    assert len(out) == 1 and "is a description, not a list of cells" in out[0], out   # the remark adds cells
    assert cells.requested(more) == [] and not cells.enumerable("a, b (+ one per box)")


def test_the_last_enumerable_cells_line_is_the_requested_set_never_the_union(env):
    from ttp import cells
    # A task_update appends a newer `cells:` line that replaces the first; a later description line
    # requests nothing, so it never wipes the list before it.
    spec = "Measure the grid.\ncells: a, b, c\n\nUpdate: measure these instead.\ncells: d, e"
    assert cells.requested(spec) == ["d", "e"]
    assert cells.requested(spec + "\ncells: one row per chip: unit, cause") == ["d", "e"]
    assert cells.check(spec, {"cells": ["d", "e"]}) == {"requested": ["d", "e"], "missing": [], "unrunnable": []}
    p = make(env)
    tid, done = _finish_cells(env, p, spec, {"status": "done", "summary": "measured d and e", "cells": ["d", "e"]})
    assert load_result(p.db.task(tid)["result"])["summary"] == "measured d and e"
    assert "partial" not in done["text"] and _hop_cells_of(p, tid) is None
    # A hop's spec: its own line first, the parent's spec without its lines after; an update to the hop
    # appending a newer line wins there too.
    hop = cells.followup({"id": tid, "title": "grid", "spec": spec}, ["e"])["spec"]
    assert cells.requested(hop) == ["e"] and cells.requested(hop + "\ncells: f") == ["f"]
    # Another open task owns only the cells of its newest line.
    assert cells.owners([{"id": 7, "spec": spec}], ["a", "d"]) == {"d": 7}


def test_a_whole_spec_replace_s_cells_win_over_a_cells_line_its_kept_safety_text_carries(env):
    """A `replace:` keeps the earlier spec's safety lines after the new text; a `cells:` line among them is
    retired: the replacement's cells are the requested set, a hand-off reporting them is complete and no hop
    is scheduled for a retired cell. A later update's line still wins."""
    from ttp import cells
    from ttp.coordinator import spec_edits
    old = ("Profile the voice path.\nRestrictions (binding):\n- no resets\n"
           "cells: flash_source_binding, correctness_trace, profile_findings")
    new_cells = ["voice_baseline_binding", "profile_cost_breakdown", "optimization_candidates"]
    spec = spec_edits(old, "replace:\nCost the voice path.\ncells: " + ", ".join(new_cells))[0]
    assert "cells: flash_source_binding" in spec.split("Kept from the earlier spec")[1], spec   # safety text kept
    assert cells.requested(spec) == new_cells and cells.ignored(spec) == []
    p = make(env)
    res = {"status": "done", "summary": "costed the voice path", "cells": new_cells}
    tid, done = _finish_cells(env, p, spec, res)
    assert load_result(p.db.task(tid)["result"])["summary"] == "costed the voice path"
    assert "partial" not in done["text"] and _hop_cells_of(p, tid) is None
    assert cells.requested(spec + "\n\n## Update\ncells: d, e") == ["d", "e"]


def test_an_unrunnable_cell_is_named_unrunnable_in_the_partial_mark_never_missing(env):
    from ttp import cells
    p = make(env)
    for off in ({"model-b hi": "provider returns 404 model_not_found"},
                ["model-b hi: provider returns 404 model_not_found"]):
        res = {"status": "done", "summary": "ran the grid", "cells": ["model-a lo"], "cells_unrunnable": off}
        tid, done = _finish_cells(env, p, GRID, res)
        got = load_result(p.db.task(tid)["result"])
        mark = "partial: 1 of 4 cells (missing: model-c lo, model-d lo; unrunnable: model-b hi). "
        assert got["summary"] == mark + "ran the grid" and cells.mark_of(got["summary"]) == mark, got["summary"]
        assert _hop_cells_of(p, tid) == ["model-c lo", "model-d lo"]
    every = cells.check("cells: x", {"cells": [], "cells_unrunnable": {"x": "card removed"}})
    assert cells.prefix(every) == "partial: 0 of 1 cells (unrunnable: x). "
    assert cells.mark_of(cells.prefix(every) + "ran nothing") == cells.prefix(every)


def test_a_review_hand_off_is_never_checked_against_the_work_tasks_cells_line(env):
    """A review run's verdict carries no `cells`, yet the work task's record keeps the cells its
    work run reported, is left unmarked, and a receipt naming the task is accepted."""
    from ttp import obligations as ob
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    oid = ob.add(p, "the deliverable", [tid])
    for role, result in ((None, {"status": "done", "summary": "measured",
                                 "cells": ["150W", "200W", "250W"]}),
                         ("reviewer", {"status": "done", "summary": "approved"})):
        run_dir = env["tmp"] / f"run-{tid}-{role or 'work'}"
        run_dir.mkdir()
        (run_dir / "result.json").write_text(json.dumps(result))
        Daemon(p.base)._finish_worker({"task": tid, "role": role} if role else {"task": tid},
                                       Usage(cost_usd=1.0), "ok", run_dir)
    res = load_result(p.db.task(tid)["result"])
    assert res["summary"] == "approved" and res["cells"] == ["150W", "200W", "250W"]
    assert "has its receipt" in ob.record(p, oid, "receipt", f"delivered by #{tid}", tid)
    assert ob.get(p.db, oid)["receipt"] is not None


def test_a_marked_work_hand_off_keeps_its_mark_through_the_review(env):
    """A work hand-off that left cells unreported keeps its mark once its review's hand-off replaces
    the record: the mark is about the work run, not the review, and still refuses a receipt."""
    from ttp import obligations as ob
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    oid = ob.add(p, "the deliverable", [tid])
    for role, result in ((None, {"status": "done", "summary": "sweep finished"}),
                         ("reviewer", {"status": "done", "summary": "approved"})):
        run_dir = env["tmp"] / f"run-{tid}-{role or 'work'}"
        run_dir.mkdir()
        (run_dir / "result.json").write_text(json.dumps(result))
        Daemon(p.base)._finish_worker({"task": tid, "role": role} if role else {"task": tid},
                                       Usage(cost_usd=1.0), "ok", run_dir)
    assert load_result(p.db.task(tid)["result"])["summary"] == "cells unreported: 3 requested. approved"
    assert "recorded as progress, not a receipt" in ob.record(p, oid, "receipt", f"delivered by #{tid}", tid)
    assert ob.get(p.db, oid)["receipt"] is None


def test_a_work_hand_off_still_gets_its_cells_mark(env):
    """A worker's own hand-off without `cells` is still marked unreported and refuses a receipt."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    from ttp import obligations as ob
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    oid = ob.add(p, "the deliverable", [tid])
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "sweep finished"}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    assert load_result(p.db.task(tid)["result"])["summary"] == "cells unreported: 3 requested. sweep finished"
    assert "recorded as progress, not a receipt" in ob.record(p, oid, "receipt", f"delivered by #{tid}", tid)
    assert ob.get(p.db, oid)["receipt"] is None


def _hand_off_run(p, env, tid, name, result, role=None):
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    run_dir = env["tmp"] / f"run-{tid}-{name}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(result))
    Daemon(p.base)._finish_worker({"task": tid, **({"role": role} if role else {})}, Usage(cost_usd=1.0), "ok", run_dir)
    return load_result(p.db.task(tid)["result"])


def test_a_fix_run_after_a_failed_inline_review_keeps_the_cells_the_work_run_reported(env):
    """The worker run that fixes review findings repeats no cells: its hand-off replaces the
    review's, which carries the work run's, so the record keeps them and is left unmarked."""
    from ttp import carry
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    _hand_off_run(p, env, tid, "work", {"status": "done", "summary": "measured", "cells": ["150W", "200W", "250W"]})
    _hand_off_run(p, env, tid, "review", {"status": "done", "summary": "changes needed"}, role="reviewer")
    carry.advance(p.db, tid, carry.FIX)
    res = _hand_off_run(p, env, tid, "fix", {"status": "done", "summary": "fixed the findings"})
    assert res["summary"] == "fixed the findings" and res["cells"] == ["150W", "200W", "250W"]


def test_a_fix_run_keeps_the_mark_the_work_run_earned(env):
    from ttp import carry
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    _hand_off_run(p, env, tid, "work", {"status": "done", "summary": "measured", "cells": ["150W"]})
    _hand_off_run(p, env, tid, "review", {"status": "done", "summary": "changes needed"}, role="reviewer")
    carry.advance(p.db, tid, carry.FIX)
    res = _hand_off_run(p, env, tid, "fix", {"status": "done", "summary": "fixed the findings"})
    assert res["summary"].startswith("partial: 1 of 3 cells (missing: 200W, 250W). fixed the findings")
    assert res["cells"] == ["150W"]


def test_a_fix_run_that_reports_its_own_cells_is_checked_against_them_not_the_earlier_mark(env):
    from ttp import carry
    p = make(env)
    tid = p.db.add_task("power sweep", SWEEP, kind="code", tier="standard", origin="coordinator")
    _hand_off_run(p, env, tid, "work", {"status": "done", "summary": "measured", "cells": ["150W"]})
    _hand_off_run(p, env, tid, "review", {"status": "done", "summary": "changes needed"}, role="reviewer")
    carry.advance(p.db, tid, carry.FIX)
    res = _hand_off_run(p, env, tid, "fix", {"status": "done", "summary": "re-measured", "cells": ["150W", "200W", "250W"]})
    assert res["summary"] == "re-measured"


# A comma-separated string `cells` naming every requested cell (an upstream report had a project-local rule read it
# as 'partial: 0 of 4'): the plugin's own check and hand-off refusal both take it.
STRING_SPEC = "Run the on/off matrix.\ncells: lx-on, lx-offB, hf-on, hf-offB\nEach cell's numbers go in the summary."
STRING_CELLS = "lx-on, lx-offB, hf-on, hf-offB"


def test_a_string_cells_naming_every_requested_cell_is_complete_in_the_daemon_check(env):
    from ttp import cells
    p = make(env)
    assert cells.check(STRING_SPEC, {"cells": STRING_CELLS})["missing"] == []
    tid, ev = _finish_cells(env, p, STRING_SPEC, {"status": "done", "summary": "lx-on 1.0, lx-offB 2.0, hf-on 3.0, hf-offB 4.0",
                                                  "cells": STRING_CELLS}, kind="work")
    res = load_result(p.db.task(tid)["result"])
    assert not res["summary"].startswith(("partial:", "cells unreported:")) and not res.get("followups")


def _cells_handoff(tmp_path, result):
    (tmp_path / "result.json").write_text(json.dumps(result))
    return tmp_path / "result.json"


def test_a_done_hand_off_with_unreported_cells_is_refused_with_the_form_that_passes(tmp_path):
    from ttp import hook
    req = cells_req = ["lx-on", "lx-offB", "hf-on", "hf-offB"]
    # No `cells` field: the table in the summary is never read.
    why = hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "summary": "| lx-on | 1 |"}), cells_req=req)
    assert why and "has no `cells`" in why and '["lx-on", "lx-offB", "hf-on", "hf-offB"]' in why
    assert f'the string "{STRING_CELLS}"' in why and "cells_unrunnable" in why
    # A `cells` that leaves one out names it.
    why = hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "cells": ["lx-on", "hf-on"]}), cells_req=cells_req)
    assert why and "lx-offB, hf-offB" in why
    # A cell named with an invalid row is not finished either: it is named in the refusal.
    why = hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "cells": {**{c: 1 for c in req[:3]}, "hf-offB": {"valid": False}}}), cells_req=req)
    assert why and "hf-offB" in why and "valid result" in why
    # Every cell named, as a string, a list or a dict, passes; so does a cell marked unrunnable.
    for got in (STRING_CELLS, req, {c: {"valid": True} for c in req}):
        assert not hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "cells": got}), cells_req=req)
    assert not hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "cells": req[:3],
                                    "cells_unrunnable": {"hf-offB": "no board"}}), cells_req=req)
    # Only a done hand-off is held to it; a spec with no cells holds nothing.
    assert not hook.handoff_problem(_cells_handoff(tmp_path, {"status": "waiting", "summary": "x"}), cells_req=req)
    assert not hook.handoff_problem(_cells_handoff(tmp_path, {"status": "done", "summary": "x"}), cells_req=[])


def test_a_labelled_string_cells_and_all_cells_unrunnable_without_a_cells_field_are_complete(tmp_path):
    from ttp import cells, hook
    spec, req = "cells: a, b", ["a", "b"]
    for got in ("cells: a, b", "a, b"):
        res = {"status": "done", "cells": got}
        assert not hook.handoff_problem(_cells_handoff(tmp_path, res), cells_req=req)
        assert cells.prefix(cells.check(spec, res)) == ""
    res = {"status": "done", "cells_unrunnable": {"a": "no board", "b": "no board"}}
    assert not hook.handoff_problem(_cells_handoff(tmp_path, res), cells_req=req)
    assert cells.prefix(cells.check(spec, res)).startswith("partial: 0 of 2 cells (unrunnable: a, b)")
    # One cell still unnamed and not unrunnable stays a real gap.
    res = {"status": "done", "cells_unrunnable": {"a": "no board"}}
    assert hook.handoff_problem(_cells_handoff(tmp_path, res), cells_req=req)
    assert cells.prefix(cells.check(spec, res)).startswith("cells unreported")


def test_the_stop_hook_bounces_a_done_hand_off_with_unreported_cells_on_the_run_env(monkeypatch, tmp_path):
    from ttp import cells, hook
    for k, v in (("TTP_RUN_DIR", str(tmp_path)), ("TTP_TASK", "7"), ("TTP_HANDOFF_GUARD", "1"),
                 (cells.ENV, json.dumps(cells.requested(STRING_SPEC)))):
        monkeypatch.setenv(k, v)
    _cells_handoff(tmp_path, {"status": "done", "summary": "all four measured"})
    out, _ = hook.stop({"stop_hook_active": False})
    assert out["decision"] == "block" and "`cells:` line requests 4 cell(s)" in out["reason"]
    _cells_handoff(tmp_path, {"status": "done", "summary": "all four measured", "cells": STRING_CELLS})
    assert hook.stop({"stop_hook_active": False})[0] is None


def test_the_daemon_names_the_cells_a_worker_run_must_report_and_none_for_a_review_or_fix_run(env):
    from ttp import carry
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    tid = p.db.add_task("matrix", STRING_SPEC, kind="code", tier="standard", origin="coordinator")
    task = p.db.task(tid)
    assert d._cells_guard(task, "worker") == ["lx-on", "lx-offB", "hf-on", "hf-offB"]
    assert d._cells_guard(task, "reviewer") == [] and d._cells_guard({**task, "kind": "review"}, "worker") == []
    carry.advance(p.db, tid, carry.FIX)
    assert d._cells_guard(task, "worker") == []


def test_a_run_that_ended_with_a_done_hand_off_missing_cells_is_still_marked_by_the_daemon(env):
    p = make(env)
    tid, ev = _finish_cells(env, p, STRING_SPEC, {"status": "done", "summary": "measured all four"}, kind="work")
    res = load_result(p.db.task(tid)["result"])
    assert res["summary"].startswith("cells unreported: 4 requested. ") and res["cells_checked"]
