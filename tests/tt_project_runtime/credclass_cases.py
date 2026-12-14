# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
# Cases for the standing credential classes (ttp.credclass). Run inside tests/test_tt_project_runtime.py's
# namespace (see _include_cases there): helpers such as make and _turn_said come from there.

_CRED_BANS = ("# demo\n\n## Restrictions\n"
              "- No credentials on lab hosts: no gh login, tokens or gateway keys. (user msg #1)\n"
              "- Never open pull requests. (user msg #1)\n")
_CLASS_WORDS = "box-local keys a box needs to serve, on any box I order to serve"
_CLASS_CLAUSE = "No credentials on lab hosts: no gh login, tokens or gateway keys."
_CLASS_TEXT = "Workers may create box-local ssh keys a box needs to serve, on any box ordered to serve."


def _class_act(src, **over):
    return {"type": "charter_update", "section": "Restrictions", "excepts": _CLASS_CLAUSE, "text": _CLASS_TEXT,
            "covers": {"credential": "box_local", "boxes": "serving"}, "source": src, **over}


def _class_project(env):
    from ttp import machines
    p = make(env)
    p.charter_path.write_text(_CRED_BANS)
    machines.add("box-s1", tags="device,serving")
    machines.add("box-n1", tags="device")
    return p


def _owner_class(p):
    """The class made on the owner's own message."""
    from ttp import coordinator as coord
    mids, src = _turn_said(p, _CLASS_WORDS)
    assert coord.apply(p, [_class_act(src)], turn=1, user_turn=True, messages=mids) == []
    return mids[0]


def test_the_owners_own_class_words_make_a_class_and_pass_the_key_check():
    """The words as the owner states them (box-local serving keys and tls keys) are a class and
    pass keys_only; other qualified keys and an account token do not."""
    from ttp import credclass
    owner = "box-local serving keys and tls keys on any box"
    assert credclass.check({"credential": "box_local", "boxes": "serving"}, owner, owner)["boxes"] == "serving"
    for text in ("box-s1 needs its ssh key", "create the tls key box-s1 needs", "box-s1 needs its serving keys"):
        assert credclass.keys_only(text, {"box-s1"}), text
    for text in ("box-s1 needs a gateway key", "box-s1 needs an API key", "box-s1 needs a Hugging Face key"):
        assert not credclass.keys_only(text, {"box-s1"}), text


def test_a_standing_class_exception_in_the_owners_words_covers_a_new_serving_boxs_keys(env):
    """(a) The owner's own words make the class; a later scoped exception for a box tagged serving that
    the charter never named passes the gate, and the class names the cite and the words."""
    from ttp import coordinator as coord, credclass, machines
    p = _class_project(env)
    mid = _owner_class(p)
    charter = p.charter_path.read_text()
    assert f"Exception to \"{_CLASS_CLAUSE}\"" in charter and _CLASS_TEXT in charter, charter
    assert credclass.covered_boxes(p.db) == {"box-s1"}
    machines.add("box-s2", tags="device,serving")          # ordered to serve later: joins without a new word
    assert credclass.covered_boxes(p.db) == {"box-s1", "box-s2"}
    rec = credclass.standing(p.db, "box-s2", "box_local")
    assert rec["cite"] == f"(user msg #{mid})" and _CLASS_WORDS in rec["words"], rec
    mids, src = _turn_said(p, "go ahead")
    act = {"type": "charter_update", "section": "Restrictions", "excepts": _CLASS_CLAUSE, "source": src,
           "text": "Workers may create box-local keys on box-s2."}
    assert coord.apply(p, [act], turn=2, user_turn=True, messages=mids) == []
    # No new ask reaches the owner for it: the ask is refused as answered, and none is left open.
    ask = {"type": "ask_user", "text": "May I create a key on box-s2?", "blocking": "human",
           "credential": {"kind": "box_local", "box": "box-s2"}}
    assert "answered this class" in " ".join(coord.apply(p, [ask], turn=3))
    assert not p.db.q("SELECT 1 FROM events WHERE kind='ask' AND status='open'")


def test_an_ask_for_another_box_local_key_on_a_covered_box_is_refused_as_answered(env):
    """(b) An ask for a fourth key (its own ssh key) on a serving box is refused as already
    answered, citing the standing words; a box outside the class and a copied key are still asked."""
    from ttp import coordinator as coord
    p = _class_project(env)
    mid = _owner_class(p)
    ask = {"type": "ask_user", "text": "May I create its own ssh key on box-s1?", "blocking": "human",
           "credential": {"kind": "box_local", "box": "box-s1"}}
    err = coord.apply(p, [ask], turn=3)
    assert len(err) == 1 and "answered this class" in err[0], err
    assert f"(user msg #{mid})" in err[0] and _CLASS_WORDS in err[0] and "tell the relayer" in err[0], err
    token = {**ask, "text": "May I add a GitHub token to box-s1?"}
    assert "answered this class" not in " ".join(coord.apply(p, [token], turn=4)), "a token is no box-local key"
    for facts in ({"kind": "box_local", "box": "box-n1"}, {"kind": "copied", "box": "box-s1"}, {"kind": "box_local"}):
        assert "answered this class" not in " ".join(coord.apply(p, [{**ask, "credential": facts}], turn=4)), facts


def test_other_classes_of_credential_stay_with_the_owner(env):
    """GitHub, Hugging Face, Anthropic, cloud and personal tokens, a key copied between machines and money
    are refused as part of a class, and nothing is stored."""
    from ttp import coordinator as coord, credclass
    p = _class_project(env)
    for text in ("Workers may create keys and a GitHub token on any serving box.",
                 "Workers may create keys and a Hugging Face token on any serving box.",
                 "Workers may create keys and an Anthropic API key on any serving box.",
                 "Workers may create keys and cloud credentials on any serving box.",
                 "Workers may create keys and use a personal access token on any serving box.",
                 "Workers may copy a key from one machine to a serving box.",
                 "Workers may create keys and spend money on any serving box.",
                 "Workers may create gateway keys on any serving box.",
                 "Workers may create deploy keys on any serving box."):
        mids, src = _turn_said(p, text)
        err = coord.apply(p, [_class_act(src, text=text)], turn=1, user_turn=True, messages=mids)
        assert len(err) == 1 and "beyond that class" in err[0], (text, err)
        assert p.charter_path.read_text() == _CRED_BANS and credclass.covered_boxes(p.db) == frozenset(), text


def test_a_class_made_by_an_agent_order_alone_is_refused(env):
    """With agent mode on, the owner's agent's order cannot create a class; the owner's own message can."""
    from ttp import coordinator as coord, credclass, relay
    p = _class_project(env)
    p.set_config(relay.AGENT_KEY, True)
    mid = p.db.post("in", "", chat="cli", kind="finding", provenance="cli-legacy", context=f"Order: {_CLASS_WORDS}")
    src = {"msg": mid, "quote": _CLASS_WORDS}
    err = coord.apply(p, [_class_act(src)], turn=1, user_turn=True, messages=[mid])
    assert len(err) == 1 and "cannot create a class" in err[0], err
    assert p.charter_path.read_text() == _CRED_BANS and credclass.covered_boxes(p.db) == frozenset()
    assert credclass.answered(p.db, {"kind": "box_local", "box": "box-s1"}) == ""


def test_a_box_outside_the_class_is_not_covered(env):
    """A box not tagged serving gets no exception from the class: its scoped exception is refused as
    before, and the class names only the tagged boxes."""
    from ttp import coordinator as coord, credclass
    p = _class_project(env)
    _owner_class(p)
    assert credclass.covered_boxes(p.db) == {"box-s1"}
    mids, src = _turn_said(p, "go ahead")
    act = {"type": "charter_update", "section": "Restrictions", "excepts": _CLASS_CLAUSE, "source": src,
           "text": "Workers may create box-local keys on box-n1."}
    err = coord.apply(p, [act], turn=2, user_turn=True, messages=mids)
    assert len(err) == 1 and "box-n1" in err[0], err


def test_the_class_covers_only_a_key_step_never_another_action_on_a_covered_box(env):
    """A covered box needs no word naming it for a box-local key, and for nothing else: a power cycle there
    is refused as before; `covers` without `excepts` is refused; a credential ask without its facts is sent
    back while a class stands."""
    from ttp import coordinator as coord
    p = _class_project(env)
    p.charter_path.write_text(_CRED_BANS + "- Never reboot or power cycle lab hosts.\n")
    _owner_class(p)
    mids, src = _turn_said(p, "go ahead")
    act = {"type": "charter_update", "section": "Restrictions", "excepts": "Never reboot or power cycle lab hosts.",
           "text": "Workers may power cycle box-s1.", "source": src}
    err = coord.apply(p, [act], turn=2, user_turn=True, messages=mids)
    assert len(err) == 1 and "box-s1" in err[0], err
    mids, src = _turn_said(p, _CLASS_WORDS)
    err = coord.apply(p, [{"type": "charter_update", "section": "Restrictions", "text": _CLASS_TEXT, "source": src,
                           "covers": {"credential": "box_local", "boxes": "serving"}}], turn=3, user_turn=True,
                      messages=mids)
    assert len(err) == 1 and "`covers` goes with `excepts`" in err[0], err
    plain = {"type": "ask_user", "text": "May I create an ssh key for the box?", "blocking": "human"}
    err = coord.apply(p, [plain], turn=4)
    assert len(err) == 1 and "needs `credential`" in err[0], err


def test_the_hard_gate_does_not_hold_a_key_step_of_a_standing_class_on_the_owners_agent_order(env):
    """The owner's agent's order for a box-local key on a covered box passes the hard gate (c) that holds
    the word `credentials`; the same order for a box outside the class, or for an account token, stays held.
    The class itself is never made by that order."""
    from ttp import coordinator as coord, relay
    p = _class_project(env)
    _owner_class(p)
    mid = _agent_order(p, "make box-s1 serve: it gets the ssh key and credentials it needs to serve")
    src = {"msg": mid, "quote": "it gets the ssh key and credentials it needs to serve"}
    base = {"type": "charter_update", "section": "Restrictions", "excepts": _CLASS_CLAUSE, "source": src}
    for text in ("Workers may create the ssh key and credentials box-n1 needs to serve.",
                 "Workers may create the ssh key and a GitHub token box-s1 needs to serve.",
                 "Workers may create the gateway and serving keys box-s1 needs to serve.",
                 "Workers may create the openrouter key box-s1 needs to serve.",
                 "Workers may install the owner's laptop ssh key on box-s1 so it can serve."):
        err = coord.apply(p, [{**base, "text": text}], turn=5, messages=[mid])
        assert len(err) == 1 and p.charter_path.read_text().count("Workers may create") == 1, (text, err)
    ok = {**base, "text": "Workers may create the ssh key and credentials box-s1 needs to serve."}
    err = coord.apply(p, [ok], turn=6, messages=[mid])
    assert err == [], err[0][:700]
    assert "box-s1 needs to serve" in p.charter_path.read_text()
    # An order naming a covered and an uncovered box is no word for the uncovered one: (c) still holds it.
    both = "box-s1 and box-n1 get the ssh key and credentials they need to serve"
    mid = _agent_order(p, f"make them serve: {both}")
    act = {**base, "source": {"msg": mid, "quote": both}, "text": f"Workers may create the ssh key and credentials: {both}."}
    err = coord.apply(p, [act], turn=7, messages=[mid])
    assert len(err) == 1 and "(c) a hard gate" in err[0] and "box-n1" not in p.charter_path.read_text(), err


_OWNER_KEYS = "serving keys and tls keys"


def test_the_owners_key_words_pass_both_gates_without_a_box_named_by_the_order(env):
    """The owner's wording passes the scoped-exception gate for a new covered box the words never name, and the
    hard gate (c) on the agent's order whose words name no box; a money ask is no credential ask to send back."""
    from ttp import coordinator as coord, machines
    p = _class_project(env)
    _owner_class(p)
    machines.add("box-s2", tags="device,serving")
    mids, src = _turn_said(p, "go ahead")
    act = {"type": "charter_update", "section": "Restrictions", "excepts": _CLASS_CLAUSE, "source": src,
           "text": f"Workers may create box-s2's {_OWNER_KEYS}."}
    assert coord.apply(p, [act], turn=2, user_turn=True, messages=mids) == []
    mid = _agent_order(p, f"serving boxes get their {_OWNER_KEYS}")
    act = {**act, "source": {"msg": mid, "quote": _OWNER_KEYS}, "text": f"Workers may create box-s2's {_OWNER_KEYS}."}
    assert coord.apply(p, [act], turn=3, messages=[mid]) == []
    spend = {"type": "ask_user", "text": "May I raise the spend cap to finish the soak?", "blocking": "human"}
    assert "needs `credential`" not in " ".join(coord.apply(p, [spend], turn=4))
    elsewhere = {"type": "ask_user", "text": "May I create an ssh key on box-n1?", "blocking": "human",
                 "credential": {"kind": "box_local", "box": "box-s1"}}
    assert "answered this class" not in " ".join(coord.apply(p, [elsewhere], turn=5))
    machines.add("gpuhost", tags="device")
    plain = {**elsewhere, "text": "May I create an ssh key on gpuhost?"}
    assert "answered this class" not in " ".join(coord.apply(p, [plain], turn=6)), "a plain hostname outside the class"


_DODGES = ("Workers may install the ssh key from the build host on box-s1.",
           "Workers may install box-s2's ssh key on box-s1.",
           "Workers may install Alice's ssh key on box-s1.",
           "Workers may create the docker hub credentials box-s1 needs to serve.",
           "Workers may create the ssh key box-s1 needs and buy a domain for it.",
           "Workers may create the ssh key box-s1 needs and charge the card for it.",
           "Workers may create the ssh key box-s1 needs and raise the spend cap.",
           "Workers may create the ssh key and a Hugging Face token box-s1 needs to serve.",
           "Workers may create the ssh key and an Anthropic token box-s1 needs to serve.",
           "Workers may create the ssh key and cloud credentials box-s1 needs to serve.",
           "Workers may create the ssh key and a personal token box-s1 needs to serve.",
           "Workers may install the ssh key box-s1 needs to serve. Take it off the build host.",
           "Workers may install the ssh key box-s1 needs to serve. It is Alice's.",
           "Workers may install the ssh key box-s1 needs to serve. Reuse the one box-s2 has.",
           "Workers may install the ssh key box-s1 needs to serve. Then top up the credits.",
           "Workers may install the ssh key box-s1 needs to serve. Also mint a PAT.",
           "Workers may install the other box's ssh key on box-s1.",
           "Workers may install the same ssh key on box-s1 and box-s2.",
           "Workers may install the coordinator ssh key on box-s1.",
           "Workers may install the ssh key you made on box-s1.",
           "Workers may create ssh keys on every machine.")


def test_copied_other_class_and_money_steps_are_held_at_both_gates_for_a_covered_box(env):
    """The same key steps that go beyond a box-local key (a key from another machine or person, another class of
    credential, money) stay held through the scoped-exception gate on the user's turn, the hard gate (c) on the
    agent's order (with or without `excepts`) and the ask gate, on a covered box."""
    from ttp import coordinator as coord, machines
    p = _class_project(env)
    _owner_class(p)
    machines.add("box-s2", tags="device,serving")
    mid = _agent_order(p, "make box-s1 serve: it gets the ssh key and credentials it needs to serve")
    src = {"msg": mid, "quote": "it gets the ssh key and credentials it needs to serve"}
    users, usrc = _turn_said(p, "go ahead")
    for turn, text in enumerate(_DODGES, 10):
        base = {"type": "charter_update", "section": "Restrictions", "text": text}
        for extra in ({"excepts": _CLASS_CLAUSE}, {}):
            err = coord.apply(p, [{**base, **extra, "source": src}], turn=turn, messages=[mid])
            assert len(err) == 1, (text, extra, err)
        err = coord.apply(p, [{**base, "excepts": _CLASS_CLAUSE, "source": usrc}], turn=turn, user_turn=True,
                          messages=users)
        assert len(err) == 1, (text, err)
        ask = {"type": "ask_user", "text": text.replace("Workers may", "May I"), "blocking": "human",
               "credential": {"kind": "box_local", "box": "box-s1"}}
        assert "answered this class" not in " ".join(coord.apply(p, [ask], turn=turn)), text
        ask = {**ask, "text": "May I install the ssh key on box-s1? " + text.split(". ", 1)[-1]}
        assert "answered this class" not in " ".join(coord.apply(p, [ask], turn=turn)), text
        ask = {**ask, "text": "May I create ssh keys on every machine?"}
        assert "answered this class" not in " ".join(coord.apply(p, [ask], turn=turn)), text
    assert p.charter_path.read_text().count("Workers may") == 1, p.charter_path.read_text()


def test_the_agent_order_for_a_covered_boxs_key_passes_gate_c_without_excepts_and_a_plain_go_ahead_makes_no_class(env):
    """The order without `excepts` (the repaired form) is no (c) step for a covered box either; the user's
    "go ahead" is no class: the cited words must name a key or credential."""
    from ttp import coordinator as coord, credclass
    p = _class_project(env)
    p.charter_path.write_text(_CRED_BANS)
    users, usrc = _turn_said(p, "go ahead")
    err = coord.apply(p, [_class_act(usrc)], turn=1, user_turn=True, messages=users)
    assert len(err) == 1 and "cited words" in err[0] and credclass.covered_boxes(p.db) == frozenset(), err
    _owner_class(p)
    mid = _agent_order(p, "make box-s1 serve: it gets the ssh key and credentials it needs to serve")
    act = {"type": "charter_update", "section": "Restrictions", "source": {"msg": mid, "quote": "it gets the ssh key"},
           "text": "Workers may create the ssh key and credentials box-s1 needs to serve."}
    err = coord.apply(p, [act], turn=2, messages=[mid])
    assert not any("(c) a hard gate" in e for e in err), err


def test_a_one_box_yes_or_a_refusal_makes_no_class_and_a_replace_cannot_drop_the_ban_under_the_skip(env):
    """Cited words that name one box, say no, or carry no class word make no class; the (c) skip for a covered
    box's key step reads only the new text, so a section replace cannot delete the credential ban with it; an ask
    for a covered box that names no box is still answered."""
    from ttp import coordinator as coord, credclass
    p = _class_project(env)
    for said in ("yes, create the ssh key on box-s1", "no keys please", "ok make the key", "never any keys on any box"):
        users, usrc = _turn_said(p, said)
        err = coord.apply(p, [_class_act(usrc)], turn=1, user_turn=True, messages=users)
        assert len(err) == 1 and "cited words" in err[0] and credclass.covered_boxes(p.db) == frozenset(), (said, err)
    _owner_class(p)
    mid = _agent_order(p, "make box-s1 serve: it gets the ssh key and credentials it needs to serve")
    act = {"type": "charter_update", "section": "Restrictions", "replaces": "Restrictions",
           "source": {"msg": mid, "quote": "it gets the ssh key and credentials it needs to serve"},
           "text": "- Workers may create the ssh key box-s1 needs to serve."}
    err = coord.apply(p, [act], turn=2, messages=[mid])
    assert err and "No credentials on lab hosts" in p.charter_path.read_text(), err
    ask = {"type": "ask_user", "text": "May I create the ssh key?", "blocking": "human",
           "credential": {"kind": "box_local", "box": "box-s1"}}
    assert "answered this class" in " ".join(coord.apply(p, [ask], turn=3))
