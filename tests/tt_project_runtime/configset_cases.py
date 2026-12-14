# Config area: `ttp config NAME KEY VALUE` on a project's own keys. '' removes the key (its default applies
# again, as for --account settings) and a list- or object-typed key refuses a value of another type.
# Exec'd into test_tt_project_runtime.py: make and its imports are in scope.


def test_config_empty_value_removes_a_list_key_and_its_default_applies(env, capsys):
    """`ttp config NAME overlap.ignore ''` once wrote "" over the list; now it removes the
    key, prunes the section it leaves empty and the effective value is the default list again. A provider
    list key with no built-in default (providers.claude.write_dirs) is removed alike; a key never set is
    reported, nothing written."""
    from ttp import cli
    from ttp.project import DEFAULT_CONFIG
    p = make(env)
    cli.main(["config", "demo", "overlap.ignore", '["make"]'])
    cli.main(["config", "demo", "providers.claude.write_dirs", '["out"]'])
    assert p.raw_config()["overlap"]["ignore"] == ["make"]
    capsys.readouterr()
    cli.main(["config", "demo", "overlap.ignore", ""])
    assert "removed" in capsys.readouterr().out
    assert "ignore" not in (p.raw_config().get("overlap") or {})
    assert p.config()["overlap"]["ignore"] == DEFAULT_CONFIG["overlap"]["ignore"]
    cli.main(["config", "demo", "providers.claude.write_dirs", ""])
    assert "write_dirs" not in p.raw_config()["providers"].get("claude", {})
    assert isinstance(p.raw_config()["providers"], dict), "a section still holding other keys stays"
    before = p.config_path.read_text()
    cli.main(["config", "demo", "overlap.ignore", ""])
    assert "was not set" in capsys.readouterr().out
    assert p.config_path.read_text() == before


def test_config_refuses_a_mistyped_list_or_object_value_and_writes_nothing(env, capsys):
    """A known list key given a string, number or object, and a known object key given a list, is refused
    with the expected type named; project.json is unchanged. A JSON-quoted "" or null is a value, not a
    removal, so it is refused on a list key too."""
    from ttp import cli
    p = make(env)
    before = p.config_path.read_text()
    for key, val, want in (("overlap.ignore", "make", "a JSON list"),
                           ("overlap.ignore", '""', "a JSON list"),
                           ("overlap.ignore", "3", "a JSON list"),
                           ("overlap.ignore", "null", "a JSON list"),
                           ("review.risky_paths", '{"a": 1}', "a JSON list"),
                           ("providers.claude.write_dirs", "out", "a JSON list"),
                           ("coordinator.turn_timeouts_s", "[1]", "a JSON object")):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", key, val])
        err = capsys.readouterr().err
        assert f"{key} needs {want}" in err and "nothing was written" in err, (key, val, err)
    assert p.config_path.read_text() == before
    # The right type is set as before.
    cli.main(["config", "demo", "coordinator.turn_timeouts_s", '{"standard": 900}'])
    assert p.raw_config()["coordinator"]["turn_timeouts_s"] == {"standard": 900}


def test_config_string_key_still_sets_and_empty_removes_it(env, capsys):
    """An ordinary string key keeps taking plain text; '' removes it so the default applies."""
    from ttp import cli
    from ttp.project import DEFAULT_CONFIG
    p = make(env)
    cli.main(["config", "demo", "heal.escalate", "coordinator"])
    assert p.raw_config()["heal"]["escalate"] == "coordinator"
    assert "heal.escalate = \"coordinator\"" in capsys.readouterr().out
    cli.main(["config", "demo", "heal.escalate", ""])
    assert "escalate" not in (p.raw_config().get("heal") or {})
    assert p.config()["heal"]["escalate"] == DEFAULT_CONFIG["heal"]["escalate"]


def test_config_empty_value_keeps_the_who_may_gates(env, monkeypatch, capsys):
    """Removing a key is a change like setting it: a worker may not remove runner.host_commands (nor the
    runner section holding it), and inside a run a user-only key is not removed."""
    from ttp import cli
    from ttp.coordinator import NEEDS_USER
    p = make(env)
    cli.main(["config", "demo", "runner.host_commands", json.dumps([{"cmd": "/bin/id -u", "exact": True}])])
    monkeypatch.setattr(cli, "in_run", lambda: True)
    monkeypatch.setenv("TTP_TASK_ID", "7")
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "1"))
    from ttp import configwho
    monkeypatch.setattr(configwho, "from_env", lambda: {"by": "worker", "task": 7})
    for key in ("runner.host_commands", "runner"):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", key, ""])
        assert "never by a worker" in capsys.readouterr().err
    assert p.raw_config()["runner"]["host_commands"]
    key = sorted(k for k in NEEDS_USER if "." in k)[0]
    p.set_config(key, 1)
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", key, ""])
    assert "only the user may change" in capsys.readouterr().err
    sec, _, k = key.partition(".")
    assert k in p.raw_config()[sec]


@pytest.mark.parametrize("key,raw,want", [
    ("budget.compact_window_tokens", "0", 0),          # daemon: 0 is off for every tier
    ("budget.compact_window_tokens", "120000", 120000),  # daemon: one window for every tier
    ("waiting.wake_gate", "false", False),             # waitgate.settings: off
    ("budget.resume_lost", "false", False),            # daemon: not an object, a lost run starts fresh
])
def test_config_takes_the_plain_form_the_reader_reads(env, capsys, key, raw, want):
    """An object-typed key whose reader also takes a plain value (KEY_EXTRA_FORMS) is set to it."""
    from ttp import cli, waitgate
    p = make(env)
    cli.main(["config", "demo", key, raw])
    sec, _, k = key.partition(".")
    assert p.raw_config()[sec][k] == want and type(p.raw_config()[sec][k]) is type(want)
    if key == "waiting.wake_gate":
        assert waitgate.settings(p.config())["enabled"] is False


@pytest.mark.parametrize("key,raw,forms", [
    ("budget.compact_window_tokens", "-1", "a JSON object ({...}) or a non-negative number"),
    ("budget.compact_window_tokens", '"100000"', "or a non-negative number"),
    ("budget.compact_window_tokens", "true", "or a non-negative number"),
    ("budget.compact_window_tokens", "[1]", "or a non-negative number"),
    ("waiting.wake_gate", "true", "a JSON object ({...}) or false (off)"),   # waitgate.settings has no true form
    ("waiting.wake_gate", "0", "or false (off)"),
    ("waiting.wake_gate", "off", "or false (off)"),
    ("budget.resume_lost", "0", "or false (off)"),
    ("budget.resume_lost", "true", "or false (off)"),
])
def test_config_still_refuses_other_forms_naming_the_allowed_ones(env, capsys, key, raw, forms):
    from ttp import cli
    p = make(env)
    before = p.config_path.read_text()
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", key, raw])
    err = capsys.readouterr().err
    assert f"{key} needs " in err and forms in err and "nothing was written" in err, err
    assert p.config_path.read_text() == before


def test_config_set_and_the_web_settings_path_run_the_same_type_check(env, monkeypatch):
    """Project.set_config applies key_type_problem, so the coordinator's config_set and the web app's
    /api/config (both call it after their own per-key validator) refuse a mistyped value alike."""
    from ttp import coordinator as coord
    p = make(env)
    with pytest.raises(ValueError, match="overlap.ignore needs a JSON list"):
        p.set_config("overlap.ignore", "")
    with pytest.raises(ValueError, match="waiting.wake_gate needs a JSON object"):
        p.set_config("waiting.wake_gate", "off")
    assert "wake_gate" not in (p.raw_config().get("waiting") or {})
    monkeypatch.setitem(coord.USER_SETTABLE, "waiting.wake_gate", lambda v: v)   # a pass-through validator
    errs = coord.apply(p, [{"type": "config_set", "key": "waiting.wake_gate", "value": "off"}])
    assert errs and "waiting.wake_gate needs" in str(errs), errs
    assert "wake_gate" not in (p.raw_config().get("waiting") or {})
    assert coord.apply(p, [{"type": "config_set", "key": "waiting.wake_gate", "value": False}]) == []
    assert p.raw_config()["waiting"]["wake_gate"] is False


@pytest.mark.parametrize("key,value", [
    ("coordinator.conclusion_floor", "off"),
    ("coordinator.conclusion_floor", "deep/xhigh"),
    ("providers_allowed", "claude"),
    ("coordinator.provider_failover_to", "claude"),
    ("ack_wait.probe_commands", "my-probe --x"),
])
def test_set_config_takes_the_string_form_the_reader_reads(env, key, value):
    """A list- or object-typed key whose reader also reads a string (KEY_EXTRA_FORMS) stores it as given,
    and the reader reads it."""
    from ttp import ackwait, failover, provallow, tierfloor
    p = make(env)
    p.set_config(key, value)
    cfg = p.config()
    read = {"coordinator.conclusion_floor": lambda: tierfloor.floor(cfg),
            "providers_allowed": lambda: provallow.names(cfg),
            "coordinator.provider_failover_to": lambda: failover.targets(cfg),
            "ack_wait.probe_commands": lambda: ackwait.probe_commands(cfg)}[key]()
    want = {"off": {"tier": "light", "effort": ""}, "deep/xhigh": {"tier": "deep", "effort": "xhigh"},
            "my-probe --x": [["my-probe", "--x"]]}.get(value)
    assert read == want if want is not None else "claude" in read, read


@pytest.mark.parametrize("key,value,forms", [
    ("coordinator.conclusion_floor", "nonsense", "or a tier and effort such as 'standard/high', or 'off'"),
    ("coordinator.conclusion_floor", "standard/loud", "or a tier and effort"),
    ("coordinator.conclusion_floor", 3, "a JSON object ({...}) or a tier and effort"),
    ("coordinator.conclusion_floor", False, "or a tier and effort"),
    ("providers_allowed", 1, "a JSON list ([...]) or a comma-separated string"),
    ("providers_allowed", {"claude": 1}, "or a comma-separated string"),
    ("coordinator.provider_failover_to", True, "a JSON list ([...]) or a string"),
    ("ack_wait.probe_commands", {"cmd": "x"}, "a JSON list ([...]) or a string"),
    ("shared_resources", "board", "needs a JSON list ([...]), not"),   # shared.names ignores a string
])
def test_set_config_still_refuses_what_no_reader_reads(env, key, value, forms):
    p = make(env)
    before = p.config_path.read_text()
    with pytest.raises(ValueError) as e:
        p.set_config(key, value)
    assert f"{key} needs " in str(e.value) and forms in str(e.value), str(e.value)
    assert p.config_path.read_text() == before


# The coordinator's config_set and the web app's /api/config follow the same rules as `ttp config`.

def test_coordinator_config_set_empty_removes_a_list_or_object_key_and_its_default_applies(env):
    """config_set '' once stored [] (provider_failover_to) or was refused (conclusion_floor); now it removes
    the key so its default applies, and the next turn's notes say so. A key never set writes nothing."""
    from ttp import coordinator as coord
    from ttp.project import DEFAULT_CONFIG
    p = make(env)
    p.set_config("coordinator.provider_failover_to", ["codex"])
    p.set_config("coordinator.conclusion_floor", {"tier": "deep", "effort": "high"})
    for key in ("coordinator.provider_failover_to", "coordinator.conclusion_floor"):
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": ""}]) == [], key
        assert key.split(".")[1] not in (p.raw_config().get("coordinator") or {}), key
        assert p.config()["coordinator"][key.split(".")[1]] == DEFAULT_CONFIG["coordinator"][key.split(".")[1]]
        assert any(f"config_set {key}: removed" in n for n in p.db.kv(coord.NOTES_KEY) or []), key
    before = p.config_path.read_text()
    assert coord.apply(p, [{"type": "config_set", "key": "coordinator.provider_failover_to", "value": ""}]) == []
    assert p.config_path.read_text() == before
    assert any("was not set" in n for n in p.db.kv(coord.NOTES_KEY) or [])


def test_coordinator_config_set_refuses_a_mistyped_list_or_object_value(env, monkeypatch):
    """A value whose JSON type does not match a list or object key is refused and nothing is written, even
    when the key's own converter lets it through; the right type still sets."""
    from ttp import coordinator as coord
    p = make(env)
    monkeypatch.setitem(coord.USER_SETTABLE, "overlap.ignore", lambda v: v)
    monkeypatch.setitem(coord.USER_SETTABLE, "coordinator.turn_timeouts_s", lambda v: v)
    before = p.config_path.read_text()
    for key, val, want in (("overlap.ignore", "make", "a JSON list"),
                           ("overlap.ignore", 3, "a JSON list"),
                           ("overlap.ignore", None, "a JSON list"),
                           ("coordinator.turn_timeouts_s", [1], "a JSON object")):
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": val}], user_turn=True)
        assert probs and f"{key} needs {want}" in probs[0] and "nothing was written" in probs[0], (key, val, probs)
    assert p.config_path.read_text() == before
    assert coord.apply(p, [{"type": "config_set", "key": "coordinator.turn_timeouts_s", "value": {"standard": 900}}],
                       user_turn=True) == []
    assert p.raw_config()["coordinator"]["turn_timeouts_s"] == {"standard": 900}


def test_coordinator_config_set_empty_keeps_the_who_may_gates(env):
    """Removing a user-only key outside a user turn is refused unless its default is the off side: a spend cap,
    an on-by-default switch and the merge list stay; an off-by-default switch is removed. In a user turn the
    spend cap is removed; the merge list is still never emptied by config_set (it only adds repos)."""
    from ttp import coordinator as coord
    p = make(env)
    p.set_config("budget.daily_usd", 7.0)
    p.set_config("budget.reset_credits_auto", False)
    p.set_config("delivery.auto_merge_repos", ["org/repo"])
    p.set_config("delivery.backup_remote", "backup")
    before = p.raw_config()
    for key in ("budget.daily_usd", "budget.reset_credits_auto", "delivery.auto_merge_repos"):
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ""}])
        assert probs and f"{key} needs the user's approval" in probs[0], (key, probs)
    assert p.raw_config() == before
    assert coord.apply(p, [{"type": "config_set", "key": "delivery.backup_remote", "value": ""}]) == []
    assert "backup_remote" not in (p.raw_config().get("delivery") or {})
    assert coord.apply(p, [{"type": "config_set", "key": "budget.daily_usd", "value": ""}], user_turn=True) == []
    assert "daily_usd" not in (p.raw_config().get("budget") or {})
    mid = p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', 'drop the merge grant')",
                 (time.time(),))   # the user's own word: config_set still only adds repos
    probs = coord.apply(p, [{"type": "config_set", "key": "delivery.auto_merge_repos", "value": ""}],
                        user_turn=True, messages=[mid])
    assert probs and "only adds repos" in probs[0], probs
    assert p.raw_config()["delivery"]["auto_merge_repos"] == ["org/repo"]


@needs_sockets
def test_web_api_config_empty_removes_and_a_mistyped_value_is_refused(env):
    """The web app's settings: '' removes the key (its default applies); a list key given another type is a
    400 naming the expected type and writes nothing (provider_failover_to's converter once let it through)."""
    from ttp import web
    p = make(env)
    port = _start_web(p)

    def post(body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/config", method="POST", data=json.dumps(body).encode(),
                                     headers={"X-TTP-Token": web.token(p), "Content-Type": "application/json"})
        for _ in range(50):
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the web app did not start")
    before = p.config_path.read_text()
    for val in (5, {"a": 1}, None):   # one string ("codex") is a plain form its reader takes (KEY_EXTRA_FORMS)
        code, out = post({"key": "coordinator.provider_failover_to", "value": val})
        assert code == 400 and "needs a JSON list" in out["error"], (val, code, out)
    assert p.config_path.read_text() == before
    p.set_config("coordinator.provider_failover_to", ["codex"])
    p.set_config("budget.daily_usd", 7.0)
    for key in ("coordinator.provider_failover_to", "budget.daily_usd"):
        assert post({"key": key, "value": ""}) == (200, {"ok": True, "removed": True}), key
    assert "provider_failover_to" not in (p.raw_config().get("coordinator") or {})
    assert "daily_usd" not in (p.raw_config().get("budget") or {})
    assert post({"key": "budget.daily_usd", "value": ""}) == (200, {"ok": True, "removed": False})


def test_an_unset_weekly_cap_is_seven_days_at_the_daily_cap_and_a_set_one_is_kept(env, capsys):
    """An unset budget.weekly_usd once sat at $200 under a $300 daily cap and stopped work first. Unset,
    it is now 7 times the daily cap in force (account or project); a weekly cap someone set is kept as
    set, and `ttp config` warns when it is below the daily cap."""
    from ttp import cli
    from ttp.project import weekly_below_daily
    p = make(env)
    assert p.config()["budget"]["weekly_usd"] == 7 * p.config()["budget"]["daily_usd"]
    cli.main(["config", "demo", "budget.daily_usd", "300"])
    assert p.config()["budget"]["weekly_usd"] == 2100.0
    assert "weekly_usd" not in p.raw_config()["budget"], "the default is computed, never written"
    capsys.readouterr()
    cli.main(["config", "demo", "budget.weekly_usd", "200"])
    err = capsys.readouterr().err
    assert "warning: budget.weekly_usd $200 is below budget.daily_usd $300" in err, err
    assert p.config()["budget"]["weekly_usd"] == 200.0, "a set value is kept"
    cli.main(["config", "demo", "budget.weekly_usd", "0"])
    assert p.config()["budget"]["weekly_usd"] == 0, "0 (no weekly cap) is a set value too"
    assert not weekly_below_daily(p.config()["budget"]), "no weekly cap is never below the daily one"
    cli.main(["config", "demo", "budget.weekly_usd", "5000"])
    assert "warning" not in capsys.readouterr().err
    assert weekly_below_daily({"daily_usd": 300, "weekly_usd": 200})
    assert not weekly_below_daily({"daily_usd": 0, "weekly_usd": 200}), "no daily cap: nothing to compare"


def _with_raw(p, **sections):
    """project.json as an older plugin left it: `sections` merged in by hand, no setter recorded."""
    raw = p.raw_config()
    for sec, keys in sections.items():
        raw.setdefault(sec, {}).update(keys)
    p.config_path.write_text(json.dumps(raw))


def test_config_empty_value_removes_an_unknown_key_present_and_records_who(env, capsys):
    """A key the schema no longer knows (one an older plugin retired) that project.json still holds is removed
    by `ttp config NAME KEY ''`, which says what it held and records the removal in config provenance; the
    other keys of its section stay. Absent, the same request still errors (the key is retired), and a non-empty
    value on it is still refused, nothing written."""
    from ttp import cli, configwho
    from ttp.project import unknown_key_hint
    p = make(env)
    assert unknown_key_hint("coordinator.unblock_effort")
    _with_raw(p, coordinator={"unblock_effort": "high", "model": "some-model", "effort": "xhigh"})
    capsys.readouterr()
    cli.main(["config", "demo", "coordinator.unblock_effort", ""])
    out = capsys.readouterr().out
    assert 'coordinator.unblock_effort removed (was "high")' in out, out
    coord = p.raw_config()["coordinator"]
    assert "unblock_effort" not in coord and coord["model"] == "some-model" and coord["effort"] == "xhigh"
    rec = configwho.lookup(p.db, "coordinator.unblock_effort", p.raw_config())
    assert rec and rec.get("h") == "-", rec
    before = p.config_path.read_text()
    for value in ("", "low"):
        with pytest.raises(SystemExit) as e:
            cli.main(["config", "demo", "coordinator.unblock_effort", value])
        assert e.value.code == 2 and "coordinator.unblock_effort is retired" in capsys.readouterr().err, value
    _with_raw(p, coordinator={"unblock_effort": None})
    before = p.config_path.read_text()
    with pytest.raises(SystemExit):     # present, but setting a value is still refused
        cli.main(["config", "demo", "coordinator.unblock_effort", "low"])
    assert "is retired" in capsys.readouterr().err and p.config_path.read_text() == before
    cli.main(["config", "demo", "coordinator.unblock_effort", ""])    # present at null: still removed
    assert "unblock_effort" not in p.raw_config()["coordinator"]


def test_config_removing_an_unknown_key_keeps_the_who_may_gates(env, monkeypatch, capsys):
    """The removal of an unknown key runs the same gates as any removal: inside a run, a key under a user-only
    setting is not removed, and a worker may not remove anything under runner.host_commands."""
    from ttp import cli, configwho, coordinator
    p = make(env)
    _with_raw(p, coordinator={"unblock_effort": "high"})
    monkeypatch.setitem(coordinator.NEEDS_USER, "coordinator.unblock_effort", "spend")
    monkeypatch.setattr(cli, "in_run", lambda: True)
    monkeypatch.setenv("TTP_TASK_ID", "7")
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "1"))
    monkeypatch.setattr(configwho, "from_env", lambda: {"by": "worker", "task": 7})
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "coordinator.unblock_effort", ""])
    assert "only the user may change" in capsys.readouterr().err
    assert p.raw_config()["coordinator"]["unblock_effort"] == "high"
    _with_raw(p, runner={"host_commands": {"legacy": 1}})
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "runner.host_commands.legacy", ""])
    assert "never by a worker" in capsys.readouterr().err
    assert p.raw_config()["runner"]["host_commands"] == {"legacy": 1}


def test_upgrade_drops_retired_keys_once_and_keeps_the_rest(env):
    """The upgrade's migration removes each project.RETIRED_KEYS key project.json holds, one note line and one
    provenance record each; coordinator.model, coordinator.effort and every other key stay, and a second run
    changes nothing."""
    from ttp import cli, configwho
    from ttp.project import RETIRED_KEYS, unknown_key_hint
    assert "coordinator.unblock_effort" in RETIRED_KEYS
    assert all(unknown_key_hint(k) for k in RETIRED_KEYS), "a retired key is one no part of the runtime reads"
    p = make(env)
    assert cli._drop_retired_keys(p) == [], "nothing retired held: nothing to change"
    _with_raw(p, coordinator={"unblock_effort": "low", "model": "some-model", "effort": "high"},
              budget={"daily_usd": 5}, upgrade={"auto": True, "merge_retry_h": 6})
    before = p.raw_config()
    notes = cli._drop_retired_keys(p)
    assert len(notes) == 2 and any("coordinator.unblock_effort" in n for n in notes), notes
    assert any("upgrade.merge_retry_h" in n for n in notes), notes
    after = p.raw_config()
    del before["coordinator"]["unblock_effort"], before["upgrade"]["merge_retry_h"]
    assert after == before
    rec = configwho.lookup(p.db, "coordinator.unblock_effort", after)
    assert rec and rec.get("h") == "-" and "retired" in rec.get("via", ""), rec
    text = p.config_path.read_text()
    assert cli._drop_retired_keys(p) == [] and p.config_path.read_text() == text, "a rerun is a no-op"


def test_upgrade_leaves_an_owner_set_retired_key_inert_with_one_note_and_no_refusal(env):
    """A retired key the user set (effort_ab.enabled false, at the CLI) loops no more: the upgrade leaves it and
    its user record (configwho.guard refuses an upgrade's removal; nothing reads it), names it in one note the
    first time, raises no refusal, and still drops the retired keys after it. Two upgrades in a row: no refusal,
    no second note. The upgrade's other migrations leave an owner's value the same way."""
    # cells: kept-with-provenance, one-note, no-refusal, later-keys-dropped, second-upgrade-silent,
    #        max-workers-owner, cache-ttl-owner
    from ttp import cli, configwho
    from ttp.project import account_value
    p = make(env)
    user = {"by": "user", "via": "cli"}
    p.set_config("effort_ab.enabled", False, by=user)
    p.set_config("effort_ab.jev_pick", True, by=user)
    p.set_config("coordinator.cache_ttl", "", by=user)
    before = p.raw_config()   # machine.max_workers as an older release let the user set it in project.json
    _with_raw(p, machine={"max_workers": 3})
    configwho.changed(p, "machine.max_workers", user, before, p.raw_config())
    _with_raw(p, bridge={"agent_alert_grace_min": 5})   # an older template's, after effort_ab in RETIRED_KEYS

    def refusals():
        return p.db.q("SELECT text FROM events WHERE kind='config_overwrite_refused'")

    first = cli._drop_retired_keys(p)
    assert len(first) == 2 and "kept effort_ab.enabled" in first[0] and "its owner set it" in first[0], first
    assert "removed bridge.agent_alert_grace_min" in first[1], first
    raw = p.raw_config()
    assert raw["effort_ab"] == {"enabled": False, "jev_pick": True} and "bridge" not in raw
    assert configwho.role(configwho.lookup(p.db, "effort_ab.enabled", raw)) == "user"
    assert "moved machine.max_workers 3" in cli._move_max_workers(p) and account_value("machine.max_workers") == 3
    assert cli._auto_cache_ttl(p) == ""
    raw = p.raw_config()
    assert raw["machine"]["max_workers"] == 3 and raw["coordinator"]["cache_ttl"] == ""
    text = p.config_path.read_text()
    assert cli._drop_retired_keys(p) == [] and cli._move_max_workers(p) == "" and cli._auto_cache_ttl(p) == ""
    assert p.config_path.read_text() == text, "the second upgrade changes nothing"
    from ttp.project import set_account_setting
    set_account_setting("machine.max_workers", 8)   # the user raises the machine's cap later: no upgrade lowers it
    assert cli._move_max_workers(p) == "" and account_value("machine.max_workers") == 8
    assert refusals() == [], "the owner guard was never asked to remove an owner's value"
    assert not [r for r in configwho.history(p) if r.get("refused")]


def test_a_run_sets_a_dollar_cap_only_on_the_users_own_message_carrying_the_setting(env, monkeypatch, capsys):
    """A cap change the user wrote in chat as the setting itself is applied by a run with --user-msg,
    recorded as the user's with the message id, only when that message is the user's own and carries the
    cap's key with that one value; a harness post, a relayer's context, another value or cap, an old
    message, a later user or coordinator set and every other user-only key are refused (capword)."""
    from ttp import capword, cli, configwho
    p = make(env)
    p.set_config("budget.weekly_usd", 200.0)
    now = time.time()

    def msg(text, ts=now - 60, kind="user", provenance=""):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,provenance) VALUES(?,?,?,?,?,?)",
               (ts, "in", "c", kind, text, provenance))
        return p.db.one("SELECT MAX(id) i FROM messages")["i"]

    ok = msg("go faster: budget.weekly_usd 400 please")
    harness = msg("budget.weekly_usd 400", provenance="system")
    relayed = msg("go faster\n" + __import__("ttp.relay", fromlist=["MARK"]).MARK + "\nbudget.weekly_usd 400")
    other_value = msg("budget.weekly_usd 500", ts=now - 7200)   # older than `ok`: the user's newest word is 400
    other_cap = msg("budget.daily_usd 400")
    old = msg("budget.weekly_usd 400", ts=now - capword.MAX_AGE_S - 60)
    p.db.x("INSERT INTO messages(ts,direction,chat,kind,text) VALUES(?,?,?,?,?)",
           (now - 30, "out", "c", "user", "budget.weekly_usd 400"))   # an outbound row is nobody's order
    out = p.db.one("SELECT MAX(id) i FROM messages")["i"]
    monkeypatch.setattr(cli, "in_run", lambda: True)
    monkeypatch.setenv("TTP_TASK_ID", "7")
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "1"))
    monkeypatch.setattr(configwho, "from_env", lambda: {"by": "worker", "task": 7})
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "budget.weekly_usd", "400"])
    assert "--user-msg" in capsys.readouterr().err   # the refusal names the path
    for mid, why in ((harness, "not the user's own"), (relayed, "do not carry"), (other_value, "do not carry"),
                     (other_cap, "do not carry"), (old, "older than"), (out, "not the user's own"),
                     (99999, "not the user's own")):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", "budget.weekly_usd", "400", "--user-msg", str(mid)])
        assert why in capsys.readouterr().err, mid
    with pytest.raises(SystemExit):   # a section write that would change the cap: only the cap's own key
        cli.main(["config", "demo", "budget", json.dumps({"weekly_usd": 400}), "--user-msg", str(ok)])
    assert "itself, not budget" in capsys.readouterr().err
    with pytest.raises(SystemExit):   # another user-only key never takes this path
        cli.main(["config", "demo", "delivery.code_tasks_may_push", "true", "--user-msg", str(ok)])
    assert "applies only" in capsys.readouterr().err
    assert p.raw_config()["budget"]["weekly_usd"] == 200.0
    cli.main(["config", "demo", "budget.weekly_usd", "400", "--user-msg", f"#{ok}"])
    assert p.raw_config()["budget"]["weekly_usd"] == 400
    rec = configwho.get(p.db, "budget.weekly_usd")
    assert rec["by"] == "user" and rec["msgs"] == [ok] and rec["task"] == 7, rec
    assert p.db.one("SELECT COUNT(*) n FROM events WHERE kind='config_grant'")["n"] == 1
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 3600, ok))   # the user set it after that message
    p.set_config("budget.weekly_usd", 300.0, by=configwho.by("user", via="chat"))
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "budget.weekly_usd", "400", "--user-msg", str(ok)])
    assert "later value stands" in capsys.readouterr().err
    daily = msg("budget.daily_usd 250")   # a later coordinator set wins too (on a key the user has not set)
    p.set_config("budget.daily_usd", 220.0, by=configwho.by("coordinator"))
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "budget.daily_usd", "250", "--user-msg", str(daily)])
    assert "later value stands" in capsys.readouterr().err
    assert p.raw_config()["budget"]["daily_usd"] == 220.0


def test_capword_wording_alone_never_grants_a_cap_only_the_setting_itself(env):
    """No gate reads the meaning of the user's words: prose that plainly orders a cap
    ('raise the weekly cap to $400') grants nothing in a run; only the setting itself, the cap's full key
    with one plain value, grants it. A key inside another key, a short key name, two values, a '#' id,
    a number that runs on (400,000, 400k, 400.5.1) and an outbound copy are refused."""
    from ttp import capword
    p = make(env)
    now = time.time()

    def problem(text, key, value):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,provenance) VALUES(?,?,?,?,?,?)",
               (now - 60, "in", "c", "user", text, ""))
        return capword.problem(p.db, key, value, p.db.one("SELECT MAX(id) i FROM messages")["i"], now=now)

    for text, key, value in (("raise the weekly cap to $400 please", "budget.weekly_usd", 400),
                             ("daily cap $1.5k", "budget.daily_usd", 1500),
                             ("set the weekly limit to 1,200 usd.", "budget.weekly_usd", 1200),
                             ("set daily_usd to 250", "budget.daily_usd", 250),
                             ("budget.global_daily_usd 3000", "budget.daily_usd", 3000),
                             ("xbudget.daily_usd 3000", "budget.daily_usd", 3000),
                             ("budget.daily_usd #400", "budget.daily_usd", 400),
                             ("budget.weekly_usd 400,000", "budget.weekly_usd", 400),
                             ("budget.weekly_usd 400k", "budget.weekly_usd", 400),
                             ("budget.weekly_usd 400.5.1", "budget.weekly_usd", 400.5),
                             ("budget.weekly_usd 400 or budget.weekly_usd 500", "budget.weekly_usd", 400),
                             ("budget.weekly_usd 400", "budget.daily_usd", 400)):
        assert problem(text, key, value), text
    for text, key, value in (("budget.weekly_usd 400", "budget.weekly_usd", 400),
                             ("please set budget.daily_usd=$250.5 today.", "budget.daily_usd", 250.5),
                             ("budget.daily_usd: 1500", "budget.daily_usd", 1500),
                             ("budget.weekly_usd 400, and budget.weekly_usd=400", "budget.weekly_usd", 400)):
        assert problem(text, key, value) is None, text

    # The user's newest word wins: an older message's value is refused once a later message of theirs
    # gives the key another value (spend fail-open otherwise); a later message repeating the same value,
    # naming another key, or posted by the harness changes nothing.
    p.db.x("DELETE FROM messages")

    def msg(text, age, provenance=""):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,provenance) VALUES(?,?,?,?,?,?)",
               (now - age, "in", "c", "user", text, provenance))
        return p.db.one("SELECT MAX(id) i FROM messages")["i"]
    old = msg("budget.weekly_usd 800", 3600)
    assert capword.problem(p.db, "budget.weekly_usd", 800, old, now=now) is None
    msg("budget.weekly_usd 800 again", 1800)
    msg("budget.daily_usd 50", 1200)
    msg("budget.weekly_usd 5000", 900, provenance="system")
    assert capword.problem(p.db, "budget.weekly_usd", 800, old, now=now) is None
    newer = msg("make it budget.weekly_usd 300", 60)
    why = capword.problem(p.db, "budget.weekly_usd", 800, old, now=now)
    assert why and f"message #{newer}" in why and "300" in why, why
    assert capword.problem(p.db, "budget.weekly_usd", 300, newer, now=now) is None


def test_coordinator_config_set_in_a_user_turn_is_the_users_only_when_it_cites_their_word(env):
    """A coordinator config_set in a turn that carries an unrelated user message is the coordinator's and
    stays its to change. It is the user's (and locked against the coordinator) only when the action cites
    the user's message (`user_msg`) or quotes their words (`quote`), or the key is one only their word sets."""
    from ttp import configwho, coordinator as coord
    p = make(env)

    def said(text):
        return p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', ?)",
                      (time.time(), text))

    key = "providers.claude.mcp_withheld"
    m = said("land the backlog first")   # nothing about the setting
    assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["a"]}], user_turn=True, messages=[m]) == []
    assert configwho.role(configwho.get(p.db, key)) == "coordinator"
    assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["a", "b"]}]) == []   # still its own
    assert p.raw_config()["providers"]["claude"]["mcp_withheld"] == ["a", "b"]
    # A quote not in the user's message, or a user_msg naming no message, grants nothing.
    for cite in ({"quote": "withhold the mail connector"}, {"user_msg": m + 99}, {"quote": "la"}):
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["a", "c"], **cite}],
                           user_turn=True, messages=[m]) == [], cite
        assert configwho.role(configwho.get(p.db, key)) == "coordinator", cite
    # Cited: the user's, and the coordinator's later change is refused.
    for key, cite in (("providers.claude.mcp_withheld", "user_msg"),
                      ("providers.claude.mcp_servers", {"quote": "Keep  the MAIL connector out"})):
        u = said("please keep the mail connector out of workers")
        cite = {"user_msg": u} if cite == "user_msg" else cite
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail"], **cite}],
                           user_turn=True, messages=[m, u]) == [], cite
        rec = configwho.get(p.db, key)
        assert rec["by"] == "user" and rec["msgs"] == [u], (cite, rec)
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail", "x"]}])
        assert probs and "a coordinator never changes a value the user set" in probs[0], probs
        assert p.raw_config()["providers"]["claude"][key.rsplit(".", 1)[1]] == ["mail"]
    # A key only the user's word sets, in their turn: theirs, with no cite needed.
    w = said("weekly cap 300")
    assert coord.apply(p, [{"type": "config_set", "key": "budget.weekly_usd", "value": 300}],
                       user_turn=True, messages=[w]) == []
    rec = configwho.get(p.db, "budget.weekly_usd")
    assert rec["by"] == "user" and rec["msgs"] == [w], rec


def test_coordinator_config_set_citing_a_logged_user_message_from_an_earlier_turn_is_the_users(env):
    """[note 71af05b3ca64a2d2] A config_set whose `user_msg` names the user's own logged message from any earlier
    turn and whose `quote` (3+ chars, case and spacing aside) is in that message's own words is the user's. A
    harness-posted message, a relayer's findings or context, an unknown id, a short quote or a message older than
    the user's own later setting grants nothing, and a key only the user's word sets stays refused outside their
    turn whatever the cite."""
    from ttp import configwho, coordinator as coord, relay
    p = make(env)

    def said(text, kind="user", provenance=None):
        return p.db.x("INSERT INTO messages(ts, direction, kind, text, provenance) VALUES (?, 'in', ?, ?, ?)",
                      (time.time(), kind, text, provenance))

    key, words = "providers.claude.mcp_withheld", "please keep the mail connector out of workers"
    good = said(words)
    for cite in ({"user_msg": good, "quote": "withhold the drive connector"},
                 {"user_msg": said(words, provenance="system"), "quote": "mail connector"},
                 {"user_msg": said(words, kind="finding", provenance="cli-peer"), "quote": "mail connector"},
                 {"user_msg": said(f"go on\n{relay.MARK}\n{words}", provenance="cli-peer"), "quote": "mail connector"},
                 {"user_msg": good + 999, "quote": "mail connector"},
                 {"user_msg": good, "quote": "ma"}):
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail"], **cite}]) == [], cite
        assert configwho.role(configwho.get(p.db, key)) == "coordinator", cite
    assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail"], "user_msg": str(good),
                            "quote": "Keep the  MAIL connector OUT"}]) == []
    rec = configwho.get(p.db, key)
    assert rec["by"] == "user" and rec["msgs"] == [good], rec
    probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail", "x"]}])
    assert probs and "a coordinator never changes a value the user set" in probs[0], probs
    # A cite older than the user's setting never replaces it; a newer one is their newer word.
    probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["x"], "user_msg": good,
                             "quote": "mail connector"}])
    assert probs and "a coordinator never changes a value the user set" in probs[0], probs
    newer = said("now withhold the drive connector too")
    assert coord.apply(p, [{"type": "config_set", "key": key, "value": ["mail", "drive"], "user_msg": newer,
                            "quote": "drive connector"}]) == []
    assert configwho.get(p.db, key)["msgs"] == [newer]
    for key, value in (("delivery.push_allowed", True), ("machines.allowed", ["box"]), ("budget.weekly_usd", 900)):
        u = said(f"set {key} to {value}")
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": u,
                                 "quote": f"set {key}"}])
        assert probs and ("needs the user's approval" in probs[0] or "not user-settable" in probs[0]), (key, probs)
        assert configwho.get(p.db, key) is None, key


def _owner_agent_said(p, context, kind="user", text="go on"):
    """An inbound message whose relayer part (`context`) is, with agent orders on, the owner's word."""
    return p.db.x("INSERT INTO messages(ts, direction, kind, text, context, provenance) VALUES (?, 'in', ?, ?, ?, ?)",
                  (time.time(), kind, text, context, "cli-peer"))


def test_config_set_on_the_owners_agent_words_changes_a_user_set_key_only_in_agent_mode(env):
    """With coordinator.agent_orders_as_user on, a config_set citing a message whose words labelled the owner's
    word via the owner's agent (its relayer context, or a finding) hold `quote` changes a key the user set,
    recorded as theirs with the relayer-ordered audit line. Agent mode off, that relayer text grants nothing;
    a change in a class the agent cannot order (one that speaks for the owner) and the user-only keys (push
    permission, the machine allowlist) stay refused whatever the agent said."""
    from ttp import configwho, coordinator as coord, relay
    p = make(env)
    key, words = "delivery.checks_spill_hosts", "keep check suites off box-a for every project"
    p.set_config(key, ["box-a", "box-b"], by=configwho.by("user", via="cli"))
    ctx, finding = _owner_agent_said(p, words), _owner_agent_said(p, words, kind="finding", text="")
    for m in (ctx, finding):   # agent mode off: relayer context and findings are data
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["box-b"], "user_msg": m,
                                 "quote": "check suites off box-a"}])
        assert probs and "a coordinator never changes a value the user set" in probs[0], (m, probs)
        assert p.raw_config()["delivery"]["checks_spill_hosts"] == ["box-a", "box-b"]
    p.set_config(relay.AGENT_KEY, True, by=configwho.by("user", via="cli"))
    probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["box-b"], "user_msg": ctx,
                             "quote": "off box-c"}])
    assert probs and "a coordinator never changes a value the user set" in probs[0], probs
    for kind, value in (("user", ["box-b"]), ("finding", [])):
        m = _owner_agent_said(p, words) if kind == "user" else _owner_agent_said(p, words, kind=kind, text="")
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": m,
                                "quote": "Check suites OFF box-a"}]) == [], m
        rec = configwho.get(p.db, key)
        assert rec["by"] == "user" and rec["msgs"] == [m] and rec["via"] == "relayer-ordered", rec
        assert p.raw_config()["delivery"]["checks_spill_hosts"] == value
    audit = p.db.q("SELECT text FROM events WHERE kind=?", (relay.ORDERED_KIND,))
    assert len(audit) == 2 and '"box-a", "box-b"' in audit[0]["text"], [r["text"] for r in audit]
    p.set_config("notify.slack", True, by=configwho.by("user", via="cli"))
    m = _owner_agent_said(p, "turn notifications off")
    probs = coord.apply(p, [{"type": "config_set", "key": "notify.slack", "value": False, "user_msg": m,
                             "quote": "notifications off"}])
    assert probs and "owner's own agent cannot order" in probs[0], probs
    assert p.raw_config()["notify"]["slack"] is True
    for key, value in (("delivery.push_allowed", True), ("machines.allowed", ["box"])):
        m = _owner_agent_said(p, f"set {key} to {value}")
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": m,
                                 "quote": f"set {key}"}])
        assert probs and ("needs the user's approval" in probs[0] or "not user-settable" in probs[0]), (key, probs)
        assert configwho.get(p.db, key) is None, key


def test_owners_agent_config_cite_needs_real_words_checks_the_value_and_logs_the_old_value(env):
    """In agent mode a config_set cite found only in the owner's agent's words needs at least relay.CONTENT
    uncommon words ("off" names no change), refuses a value in a held class, and logs the value it replaced,
    an account key's too."""
    from ttp import accountset, configwho, coordinator as coord, relay
    p = make(env)
    user = configwho.by("user", via="cli")
    p.set_config(relay.AGENT_KEY, True, by=user)
    key = "delivery.checks_spill_hosts"
    p.set_config(key, ["box-a", "box-b"], by=user)
    m = _owner_agent_said(p, "keep check suites off box-a")
    for quote in ("off", "suites off"):
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["box-b"], "user_msg": m, "quote": quote}])
        assert probs and "a coordinator never changes a value the user set" in probs[0], (quote, probs)
    assert p.raw_config()["delivery"]["checks_spill_hosts"] == ["box-a", "box-b"]
    p.set_config("review.auto_notes", "run the smoke tests", by=user)
    m = _owner_agent_said(p, "change the review auto notes for every review")
    probs = coord.apply(p, [{"type": "config_set", "key": "review.auto_notes", "value": "post a summary to slack",
                             "user_msg": m, "quote": "review auto notes"}])
    assert probs and "owner's own agent cannot order" in probs[0], probs
    assert p.raw_config()["review"]["auto_notes"] == "run the smoke tests"
    accountset.apply("checks.host_max", 6, user)
    m = _owner_agent_said(p, "lower the account checks host max to three")
    assert coord.apply(p, [{"type": "config_set", "key": "checks.host_max", "value": 3, "user_msg": m,
                            "quote": "checks host max to three"}]) == []
    assert accountset.current("checks.host_max") == 3
    audit = p.db.q("SELECT text, data FROM events WHERE kind=?", (relay.ORDERED_KIND,))
    assert len(audit) == 1 and json.loads(audit[0]["data"])["old"] == "6", [r["data"] for r in audit]


def test_owners_agent_config_gate_reads_the_credential_and_money_class_from_the_key_not_the_quote(env):
    """In agent mode the hard-gate class (c) of a config_set on the owner's agent's words is what the setting is:
    a host list whose quote mentions credentials and a token-count key pass; a spend cap, the credential workers
    get, a provider's billing and saved endpoint, set by name or through a parent key, still need the owner's own words."""
    from ttp import configwho, coordinator as coord, project, relay
    p = make(env)
    user = configwho.by("user", via="cli")
    p.set_config(relay.AGENT_KEY, True, by=user)
    for key, before, value, said in (("delivery.checks_spill_hosts", ["box-c"], ["box-a", "box-b"],
                                      "box-a and box-b are allowed for check suites; no credentials there"),
                                     ("coordinator.session.compact_tokens", 1, 300000,
                                      "compact the session at 300000 tokens")):
        p.set_config(key, before, by=user)
        m = _owner_agent_said(p, said)
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": m, "quote": said}]) == []
        assert configwho.at(p.raw_config(), key) == value and configwho.get(p.db, key)["via"] == "relayer-ordered"
    project.save_secret("endpoint/other", {"url": "http://127.0.0.1:9/v1", "key": "k" * 24})
    for key, value, said in (("budget.daily_usd", 999, "raise the daily limit for this project to 999"),
                             ("gh.credentials", False, "turn off the github account for this project"),
                             ("providers.claude.billing", "plan", "count the claude spend as plan spend"),
                             ("providers", {"claude": {"billing": "usage"}}, "count claude as usage spend"),
                             ("gh", {"credentials": False}, "turn off the github account here"),
                             ("providers.claude", {"tiers": {}}, "reset the claude tier models"),
                             ("budget.urgent_topup", 50, "let urgent tasks top up by 50"),
                             ("providers.chat.endpoint", "other", "send chat runs to the other endpoint")):
        m = _owner_agent_said(p, said)
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": m, "quote": said}])
        assert probs and ("(c) a hard gate" in probs[0] or "needs the user's approval" in probs[0]), (key, probs)
        assert (configwho.get(p.db, key) or {}).get("via") != "relayer-ordered", key



def test_owners_agent_config_gate_reads_a_post_to_people_not_a_post_land_suite_or_request(env):
    """Class (b) of a config_set on the owner's agent's words is a step that speaks to people: a quote naming a
    post-land suite, a pre-merge check, a POST request or a postmortem passes; a post in Slack as the owner,
    or a merge, is still refused."""
    from ttp import configwho, coordinator as coord, relay
    p = make(env)
    user = configwho.by("user", via="cli")
    p.set_config(relay.AGENT_KEY, True, by=user)
    key = "delivery.checks_spill_hosts"
    for i, said in enumerate(("spill every project push-check and post-land suite off the project host to box-a",
                              "send the post-merge and pre-merge checks to box-a",
                              "box-a answers a POST request from the checks; see the postmortem")):
        p.set_config(key, ["box-c"], by=user)
        m = _owner_agent_said(p, said)
        value = ["box-a", f"box-{i}"]
        assert coord.apply(p, [{"type": "config_set", "key": key, "value": value, "user_msg": m, "quote": said}]) == []
        assert configwho.at(p.raw_config(), key) == value
    for said in ("post this in Slack as me and use box-a", "merge it and use box-a"):
        m = _owner_agent_said(p, said)
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": ["box-z"], "user_msg": m, "quote": said}])
        assert probs and "(b)" in probs[0], (said, probs)
    assert relay.held_match("posted the results in the channel")[0] == "speaks"
    assert relay.held_match("post-PR comment as me")[0] == "speaks", "only post-land and post-merge steps are no post"

def test_worker_refusal_of_a_user_set_key_names_a_coordinator_route_the_gate_accepts(env, monkeypatch, capsys):
    """A worker's `ttp config` of a key the user set is refused naming how the coordinator makes the change;
    that shell command, filled in with the user's own message, passes the coordinator's own gate, and with a
    message carrying the owner's agent's words only in agent mode, for a new value or a removal. A quote not
    in the message, and push permission, are refused."""
    import re
    import shlex
    from ttp import cli, configwho, relay
    p = make(env)
    for k in ("TTP_RUN_ID", "TTP_RUN_DIR", "TTP_TASK_ID", "TTP_TASK"):
        monkeypatch.delenv(k, raising=False)
    key, words = "delivery.checks_spill_hosts", "keep check suites off box-a"
    user = configwho.by("user", via="cli")
    p.set_config(key, ["box-a"], by=user)
    monkeypatch.setenv("TTP_RUN_ID", "2")
    monkeypatch.setenv("TTP_TASK_ID", "7")
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", key, "[]"])
    err = capsys.readouterr().err
    route = next(c for c in re.findall(r"`(ttp config [^`]+)`", err) if key in c)
    monkeypatch.delenv("TTP_TASK_ID")   # the coordinator's own run

    def run(m, value="[]", quote="check suites off box-a"):
        cli.main(shlex.split(route.replace("<value>", shlex.quote(value)).replace("--user-msg ID", f"--user-msg {m}")
                             .replace("<their words>", quote))[1:])

    own = _owner_agent_said(p, "", text=words)   # the user's own words pass in either mode
    run(own)
    assert p.raw_config()["delivery"]["checks_spill_hosts"] == []
    assert configwho.get(p.db, key)["via"] == "user-msg"
    p.set_config(key, ["box-a"], by=user)
    m = _owner_agent_said(p, words)
    with pytest.raises(SystemExit):   # agent mode off: the relayer's words are data
        run(m)
    assert p.raw_config()["delivery"]["checks_spill_hosts"] == ["box-a"]
    p.set_config(relay.AGENT_KEY, True, by=user)
    with pytest.raises(SystemExit):
        run(m, quote="off box-c")
    run(m)
    assert p.raw_config()["delivery"]["checks_spill_hosts"] == []
    rec = configwho.get(p.db, key)
    assert rec["by"] == "user" and rec["msgs"] == [m] and rec["via"] == "relayer-ordered", rec
    grant = p.db.q("SELECT text FROM events WHERE kind='config_grant' ORDER BY id")
    assert "the user's word" in grant[0]["text"] and relay.AGENT in grant[-1]["text"], [r["text"] for r in grant]
    p.set_config(key, ["box-a"], by=user)
    run(_owner_agent_said(p, words), value="")   # a removal takes the same cite
    assert "checks_spill_hosts" not in p.raw_config().get("delivery", {})
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (relay.ORDERED_KIND,))) == 2
    m = _owner_agent_said(p, "turn push on, set delivery.push_allowed")
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "delivery.push_allowed", "true", "--user-msg", str(m), "--quote", "turn push on"])
    assert configwho.get(p.db, "delivery.push_allowed") is None


def test_config_accepts_waiting_check_plan_whole_and_by_field_and_waketier_reads_it(env, capsys):
    """[note c4e5fa1c6f72199b] waketier.plan_settings reads waiting.check_plan, so `ttp config` takes it
    (a whole object or one field); its defaults equal waketier.PLAN_DEFAULTS."""
    from ttp import cli, waketier
    from ttp.project import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["waiting"]["check_plan"] == waketier.PLAN_DEFAULTS
    p = make(env)
    assert waketier.plan_settings(p.config())["enabled"] is True
    cli.main(["config", "demo", "waiting.check_plan", '{"enabled": false}'])
    assert waketier.plan_settings(p.config())["enabled"] is False
    cli.main(["config", "demo", "waiting.check_plan", ""])
    cli.main(["config", "demo", "waiting.check_plan.interim_share", "0.3"])
    cli.main(["config", "demo", "waiting.check_plan.enabled", "false"])
    s = waketier.plan_settings(p.config())
    assert (s["enabled"], s["interim_share"], s["by"]) == (False, 0.3, "jev")
    assert "unknown" not in capsys.readouterr().out.lower()


def test_config_add_appends_one_item_to_a_list_key_dedupes_and_refuses_other_keys(env, capsys):
    """`ttp config NAME KEY --add VALUE` adds one item to a list key, keeping the others (its default's items
    when unset); an item already there is left as is; a key that is not a list is refused, nothing written."""
    from ttp import cli
    from ttp.project import DEFAULT_CONFIG
    p = make(env)
    default = list(DEFAULT_CONFIG["overlap"]["ignore"])
    cli.main(["config", "demo", "overlap.ignore", "--add", "make"])
    assert p.config()["overlap"]["ignore"] == default + ["make"]
    cli.main(["config", "demo", "overlap.ignore", "--add", "make"])
    assert "already has" in capsys.readouterr().out
    assert p.config()["overlap"]["ignore"] == default + ["make"]
    cli.main(["config", "demo", "providers.claude.write_dirs", "--add", "out"])   # a list key with no default
    assert p.config()["providers"]["claude"]["write_dirs"] == ["out"]
    before = p.config_path.read_text()
    for key in ("heal.escalate", "coordinator.turn_timeouts_s"):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", key, "--add", "x"])
        assert "not a list key" in capsys.readouterr().err
    assert p.config_path.read_text() == before


def test_a_config_still_setting_the_retired_keys_loads_and_an_upgrade_drops_them(env):
    """Off-by-default extras were deleted. A project.json that still sets them loads without
    error, `ttp config` names each as retired, and `ttp upgrade` removes them, keeping the rest."""
    from ttp import cli
    from ttp.project import config_problems, unknown_key_hint
    gone = {"coordinator": {"settle_cmd": "true"}, "budget": {"daily_target_usd": 5, "split_reread_tokens": 9},
            "chains": {"split_lines": 400}, "notify": {"chat_status": True, "chat_cost_alarm": True},
            "worktree": {"kinds": ["work"]}, "tasks": {"daily_target": 20}}
    keys = [f"{s}.{k}" for s, sub in gone.items() for k in sub]
    for k in keys:
        assert "retired" in (unknown_key_hint(k) or ""), k
    p = make(env)
    raw = p.raw_config()
    for s, sub in gone.items():
        raw.setdefault(s, {}).update(sub)
    raw.setdefault("machine", {})["worker_limit"] = "on"
    p.config_path.write_text(json.dumps(raw))
    cfg = p.config()
    assert cfg["machine"]["worker_limit"] == "on"
    probs = config_problems(p.raw_config())
    # named as retired, not refused; the whole tasks section is gone, so the section itself is named retired
    assert all(f"{k} is retired" in "\n".join(probs) for k in keys if k != "tasks.daily_target"), probs
    assert any(x.startswith("tasks is retired") for x in probs) and not any("unknown key" in x for x in probs), probs
    notes = cli._drop_retired_keys(p)
    assert sorted(n.split("removed ")[1].split(" ")[0] for n in notes) == sorted(keys), notes
    left = p.raw_config()
    assert left["machine"].get("worker_limit") == "on"
    assert not any(k.split(".")[1] in (left.get(k.split(".")[0]) or {}) for k in keys)
    assert cli._drop_retired_keys(p) == [], "a rerun is a no-op"



def test_config_account_add_is_a_usage_error(env, capsys):
    """`ttp config --account KEY --add V` refuses --add instead of silently dropping it (the account
    branch returns before the --add guard), and it changes nothing."""
    from ttp import accountset, cli
    make(env)
    before = accountset.current("checks.host_max")
    with pytest.raises(SystemExit):
        cli.main(["config", "--account", "checks.host_max", "--add", "5"])
    assert "usage: ttp config --account KEY [VALUE]" in capsys.readouterr().err
    assert accountset.current("checks.host_max") == before


def test_upgrade_drops_the_retired_effort_ab_keys_and_keeps_jev_pick(env):
    from ttp import cli
    from ttp.project import unknown_key_hint
    p = make(env)
    _with_raw(p, effort_ab={"enabled": True, "winner": "high", "decided_at": 1, "jev_pick": True})
    assert "retired" in unknown_key_hint("effort_ab.enabled") and unknown_key_hint("effort_ab.jev_pick") is None
    notes = cli._drop_retired_keys(p)
    assert len(notes) == 3 and not any("removed effort_ab.jev_pick" in n for n in notes), notes
    assert p.raw_config()["effort_ab"] == {"jev_pick": True}


def test_cfgshell_a_key_the_coordinator_sets_in_its_shell_applies_as_ttp_config_and_user_keys_stay_refused(env):
    """Refused: `config_set: route.code_sonnet is not user-settable from chat; the
    coordinator runs `ttp config <project> route.code_sonnet <value>` in its own shell after `ttp audit why``.
    Such a key now applies through that command's checks (a text value read as JSON, as it reads one), as the
    coordinator's setting, with an 'applied as' note; a chat routing key applies as before. Push permission,
    a spend setting, an unknown key (with its did-you-mean) and any such key without a shell (read_only) stay
    refused."""
    from ttp import configwho, coordinator as coord
    p = make(env)
    assert coord.apply(p, [{"type": "config_set", "key": "route.code_sonnet", "value": '{"share": 0.25}'},
                           {"type": "config_set", "key": "providers.chat.tiers.light.route", "value": False}]) == []
    raw = p.raw_config()
    assert raw["route"]["code_sonnet"] == {"share": 0.25} and raw["providers"]["chat"]["tiers"]["light"]["route"] is False
    assert configwho.role(configwho.lookup(p.db, "route.code_sonnet", raw)) == "coordinator"
    notes = p.db.kv(coord.NOTES_KEY, [])
    assert any(n.startswith('config_set route.code_sonnet applied as: ttp config demo route.code_sonnet {"share": 0.25}')
               for n in notes), notes
    probs = coord.apply(p, [{"type": "config_set", "key": "providers_allowed", "value": ["nope"]}])   # its own check
    assert len(probs) == 1 and "not a configured provider: nope" in probs[0], probs
    before = p.raw_config()
    for key, value, why in (("delivery.push_allowed", False, "delivery.push_allowed is not user-settable from chat"),
                            ("budget.daily_usd", 5, "budget.daily_usd needs the user's approval"),
                            ("budget.task_default_usd", 2, "budget.task_default_usd is not user-settable from chat"),
                            ("checks.spill_hosts", "box-a", "did you mean checks.spill_runs_per_host?"),
                            ("machines.allowed", ["box-a"], "machines.allowed is not user-settable from chat"),
                            ("machines", {"allowed": ["box-a"]}, "machines is not user-settable from chat")):
        probs = coord.apply(p, [{"type": "config_set", "key": key, "value": value}])
        assert len(probs) == 1 and why in probs[0], (key, probs)
    assert p.raw_config() == before
    p.set_config("coordinator.session.tools", "read_only")
    before = p.raw_config()
    probs = coord.apply(p, [{"type": "config_set", "key": "route.code_sonnet", "value": False}])
    assert len(probs) == 1 and "in its own shell" in probs[0], probs
    assert p.raw_config() == before


def test_cfgshell_chat_settable_reports_the_keys_config_set_applies_as_ttp_config(env, capsys, monkeypatch):
    """`ttp config --chat-settable KEY` refused keys that config_set applies through `ttp config`; it now
    reports them accepted (with the value checked as `ttp config` checks it), while push grants,
    machines.allowed, budget.* and their parents stay refused, and every such key once the coordinator has
    no shell (read_only), as config_set refuses it."""
    from ttp import cli
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.root))
    cli.cmd_chat_settable("waiting.poll_s", "120")
    out = capsys.readouterr().out
    assert out.startswith("waiting.poll_s: accepted as 120") and "applied as `ttp config`" in out, out
    for key in ("machines.allowed", "machines", "delivery.push_allowed", "budget.hourly_alarm_x"):
        with pytest.raises(SystemExit) as e:
            cli.cmd_chat_settable(key, None)
        assert e.value.code == 1 and "refused" in capsys.readouterr().out, key
    cli.cmd_chat_settable("waiting.poll_s", "")   # '' removes it, as config_set reads it
    assert capsys.readouterr().out.startswith("waiting.poll_s: accepted"), key
    p.set_config("coordinator.session.tools", "read_only")
    with pytest.raises(SystemExit) as e:
        cli.cmd_chat_settable("waiting.poll_s", "120")
    assert e.value.code == 1 and "refused" in capsys.readouterr().out


def test_the_project_name_reads_project_json_once_per_change(env, monkeypatch):
    from ttp import project
    p = make(env)
    p.set_config("name", "first-name")
    monkeypatch.setattr(project.statcache, "RACY_S", -1.0)   # a file written just now is read every time otherwise
    reads = []
    real = project.Project.read_config
    monkeypatch.setattr(project.Project, "read_config", lambda self: reads.append(1) or real(self))
    assert {p.name for _ in range(50)} == {"first-name"} and len(reads) == 1
    data = json.loads(p.config_path.read_text())
    p.config_path.write_text(json.dumps({**data, "name": "second-name"}))
    assert {p.name for _ in range(50)} == {"second-name"} and len(reads) == 2


def test_bench_keys_the_runtime_reads_are_known_and_the_spill_pct_range_checked(env, capsys):
    """The bench keys the runtime reads (cli._server_opts, benchdaily) are known to `ttp config` and a
    bench.tool_spill_ab_pct outside 0-100 is reported (the spill stays off), not silently accepted."""
    from ttp import cli
    from ttp.chatbridge import config_problems as chat_problems
    from ttp.project import config_problems, unknown_key_hint
    p = make(env)
    for key in ("bench.server", "bench.harness_versions", "bench.daily", "bench.tool_spill_ab_pct"):
        assert unknown_key_hint(key) is None, key
    assert p.config()["bench"]["tool_spill_ab_pct"] is None, "unset: the spill stays off"
    cli.main(["config", "demo", "bench.tool_spill_ab_pct", "100"])
    assert p.config()["bench"]["tool_spill_ab_pct"] == 100 and not chat_problems(p.raw_config())
    cli.main(["config", "demo", "bench.daily", '{"guard_usd": 5}'])
    assert p.raw_config()["bench"]["daily"] == {"guard_usd": 5}
    cli.main(["config", "demo", "bench.tool_spill_ab_pct", "101"])
    probs = [x for x in config_problems(p.raw_config()) if x.startswith("bench.tool_spill_ab_pct")]
    assert len(probs) == 1 and "0 to 100" in probs[0] and p.config()["bench"]["tool_spill_ab_pct"] == 101
    cli.main(["doctor", "demo"])
    assert any(line.startswith("project.json: bench.tool_spill_ab_pct") for line in
               capsys.readouterr().out.splitlines())


def test_only_the_coordinator_or_user_pins_read_only_api_scripts(env, monkeypatch, capsys):
    """guards.readonly_api_scripts takes sha256 digests; a worker run may not set or remove it, nor the guards
    section holding it."""
    from ttp import cli, configwho
    p = make(env)
    digest = "AB" * 32
    cli.main(["config", "demo", "guards.readonly_api_scripts", json.dumps([digest])])
    assert p.raw_config()["guards"]["readonly_api_scripts"] == [digest.lower()]
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "guards.readonly_api_scripts", '["not-a-digest"]'])
    monkeypatch.setattr(configwho, "from_env", lambda: {"by": "worker", "task": 7})
    for key, val in (("guards.readonly_api_scripts", json.dumps(["cd" * 32])), ("guards.readonly_api_scripts", ""),
                     ("guards", ""), ("guards", '{"local": []}')):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", key, val])
        assert "never by a worker" in capsys.readouterr().err
    assert p.raw_config()["guards"]["readonly_api_scripts"] == [digest.lower()]
    from ttp.coordinator import USER_SETTABLE
    assert USER_SETTABLE["guards.readonly_api_scripts"]([digest]) == [digest.lower()]


EMPTY_FORMS = ("", "[]", "{}", "null", '""')


@pytest.mark.parametrize("empty", EMPTY_FORMS)
def test_config_in_a_run_never_clears_or_changes_a_user_only_key(env, capsys, monkeypatch, empty):
    """Inside a run, `ttp config` refuses every write form of a user-only key, empty ones included, at account
    and project level: the key keeps its value, the error names it and says to hand the user the command.
    Outside a run the same write works, and reading still works inside one."""
    from ttp import cli, project
    p = make(env)
    p.set_config("machines.allowed", ["box-a"])
    p.set_config("delivery.push_allowed", True)
    cli.main(["config", "--account", "checks.spill_hosts", '["pool-a"]'])
    cli.main(["config", "--account", "rollout.flags", '{"x": true}'])
    cli.main(["config", "--account", "checks.no_spill_hosts", '["ban-a", "ban-b"]'])
    targets = [("--account", "checks.spill_hosts"), ("--account", "rollout.flags"),
               ("--account", "checks.no_spill_hosts"), ("demo", "machines.allowed"), ("demo", "delivery.push_allowed")]
    state = lambda: (p.raw_config(), project.load_account_settings())
    before = state()
    monkeypatch.setenv("TTP_RUN_ID", "7")
    for scope, key in targets:
        with pytest.raises(SystemExit) as e:
            cli.main(["config", scope, key, empty])
        err = capsys.readouterr().err
        assert e.value.code == 2 and key in err and ("exact command" in err or empty == "{}"), (scope, key, empty, err)
        assert state() == before, (scope, key, empty)
    capsys.readouterr()
    for scope, key in targets:
        cli.main(["config", scope, key])   # reading works
    monkeypatch.delenv("TTP_RUN_ID")
    for scope, key in targets:
        cli.main(["config", scope, key, ""])   # the user's own shell removes each
    assert not (p.raw_config().get("machines") or {}).get("allowed")
    assert not project.load_account_settings().get("checks")


def test_a_run_may_add_to_the_account_ban_list_but_never_remove_a_name(env, capsys, monkeypatch):
    """Every spelling of a ban list that drops a banned name is refused in a run; a list that keeps every
    name and adds one is accepted."""
    from ttp import checkspill, cli
    make(env)
    cli.main(["config", "--account", "checks.no_spill_hosts", '["ban-a", "ban-b"]'])
    monkeypatch.setenv("TTP_RUN_ID", "7")
    for value in ("", "[]", "{}", "null", '""', '["ban-a"]', "ban-a"):
        with pytest.raises(SystemExit) as e:
            cli.main(["config", "--account", "checks.no_spill_hosts", value])
        assert e.value.code == 2 and "checks.no_spill_hosts" in capsys.readouterr().err, value
        assert checkspill.no_spill() == ["ban-a", "ban-b"], value
    cli.main(["config", "--account", "checks.no_spill_hosts", '["ban-a", "ban-b", "ban-c"]'])
    assert checkspill.no_spill() == ["ban-a", "ban-b", "ban-c"]
