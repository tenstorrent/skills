# `ttp config` commands a coordinator reply, notify or ask quotes for the user (runtime/ttp/configquote.py,
# coordinator.apply): one the CLI would refuse is rejected with its error before anything is posted.
# Run from test_tt_project_runtime.py.

_CQ_REFUSED = "Run `ttp config --account checks.spill_install true` to turn it on."
_CQ_TAKEN = "Run `ttp config myproject checks.spill_install true` to turn it on."


def test_a_quoted_account_command_for_a_project_key_is_refused_naming_the_per_project_form():
    from ttp import configquote
    why = configquote.refused(_CQ_REFUSED)
    assert why.startswith("reply rejected") and "ttp config --account checks.spill_install true" in why
    assert "not an account-level setting" in why
    assert "ttp config <project> checks.spill_install VALUE" in why


def test_quoted_commands_the_cli_takes_and_plain_text_pass():
    from ttp import configquote
    for text in (_CQ_TAKEN, "No commands here.", "", None,
                 "Set it with `ttp config <project> <key> <value>`.",
                 "`ttp config --account budget.global_daily_usd 50`", "`ttp config --account KEY VALUE`",
                 "`ttp config myproject checks`", "`ttp config myproject --add x`",
                 "`ttp config --why checks.spill_install`", "Use `ttp status` first."):
        assert configquote.refused(text) == "", text


def test_an_unknown_key_a_host_wide_key_per_project_or_a_project_key_with_no_project_is_refused():
    from ttp import configquote
    assert "did you mean" in configquote.problem("ttp config checks.spill_instal true")
    assert "ttp config --account machine.max_workers VALUE" in configquote.problem(
        "ttp config myproject machine.max_workers 3")
    assert "ttp config --account machine.max_workers VALUE" in configquote.problem("ttp config machine.max_workers 3")
    assert "did you mean" in configquote.problem("ttp config myproject checks.spill_instal true")
    assert "ttp config <project> checks.spill_install true" in configquote.problem(
        "ttp config checks.spill_install true")


def test_a_command_on_its_own_line_in_a_code_fence_is_checked_too():
    from ttp import configquote
    assert "ttp config <project> checks.spill_install" in configquote.refused(
        "Run:\n```\n$ ttp config --account checks.spill_install true\n```\n")
    assert configquote.refused("Run:\n```sh\nttp config myproject checks.spill_install true\n```\n") == ""
    assert configquote.refused("Wrap commands in ``` fences.\nRun `ttp config --account checks.spill_install true`.\n"
                               "See ```x```"), "a mid-line ``` hides no command"


def test_a_shell_comment_or_a_following_command_is_not_read_as_arguments():
    from ttp import configquote
    assert configquote.refused("```\nttp config myproject checks.spill_install true  # turn it on\n```") == ""
    assert configquote.refused("`ttp config myproject checks.spill_install true && ttp restart`") == ""
    assert configquote.refused("`ttp config myproject checks.spill_install true; ttp restart`") == ""
    assert configquote.refused("`ttp config myproject checks.spill_install true|tee x`") == ""


def test_the_cli_error_names_the_per_project_form():
    import pytest
    from ttp import project
    with pytest.raises(ValueError, match=r"set per project: ttp config <project> checks.spill_install VALUE"):
        project.set_account_setting("checks.spill_install", True)


def test_apply_rejects_a_reply_notify_or_ask_quoting_a_refused_command_and_posts_nothing(env):
    from ttp import coordinator as coord
    p = make(env)
    problems = coord.apply(p, [{"type": "reply", "chat": "c1", "text": _CQ_REFUSED},
                               {"type": "notify", "text": _CQ_REFUSED, "severity": "normal"},
                               {"type": "ask_user", "text": _CQ_REFUSED, "severity": "normal", "blocking": "review",
                                "recommendation": "yes"}])
    assert len(problems) == 3, problems
    for prob, what in zip(problems, ("reply", "notify", "ask_user")):
        assert f"{what} rejected" in prob and "ttp config <project> checks.spill_install" in prob, prob
    assert not p.db.q("SELECT id FROM messages WHERE direction='out'"), "nothing of it was posted"
    assert coord.apply(p, [{"type": "reply", "chat": "c1", "text": _CQ_TAKEN}]) == []
