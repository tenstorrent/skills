# Tests of spillhealth.apply's transient failure classes (a name that does not resolve, a route down, a
# refused start the host limits) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file. Add new tests
# of that classification here.
from __future__ import annotations


def _transient_setup(env, tmp_path, monkeypatch, hosts, res):
    """A health round driver over stubbed check() results: probe writes the shared record, apply acts."""
    from ttp import machines, netwait, spillhealth
    p = _health_setup(env, tmp_path, monkeypatch, hosts)
    for h in hosts:
        machines.add(h)
    monkeypatch.setattr(netwait, "_ssh_config", lambda h, env=None, p=None: {"hostname": h + ".example"})
    monkeypatch.setattr(spillhealth, "check", lambda h, w, *_: res.get(h, {"state": "ok", "why": ""}))

    def round_(t):
        spillhealth.probe(spillhealth.targets(cfg), t)
        return spillhealth.apply(p, cfg, t)

    cfg = p.config()
    return p, cfg, round_


def _health_events(p):
    """(fingerprint, severity, text) of the spill-health events, oldest first; other events left out."""
    return [(r["fingerprint"], r["severity"], r["text"]) for r in p.db.q(
        "SELECT fingerprint, severity, text FROM events WHERE fingerprint LIKE 'spill-health%' ORDER BY ts")]


def test_all_spill_hosts_failing_on_a_name_lookup_is_one_low_transient_event_never_a_config_fault(
        env, tmp_path, monkeypatch):
    """A resolver failure never pages as a config fault: the shim's name-lookup line makes the round one
    low transient event, the hosts go out of the pool quietly, and no per-host event is written."""
    from ttp import checkspill
    hosts = ["spill-a", "spill-b"]
    why = ("ssh failed: ssh spill-a: name lookup failed (could not resolve hostname): "
           "the host was never tried; no host-limit backoff "
           "ssh: Could not resolve hostname spill-a.example: Temporary failure in name resolution")
    res = {h: {"state": "fail", "why": why} for h in hosts}
    p, cfg, round_ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    assert sorted(round_(time.time())) == hosts
    ev = _health_events(p)
    assert [(fp, sev) for fp, sev, _ in ev] == [("spill-health-backoff:spill-a,spill-b", "low")], ev
    assert "name lookup failed" in ev[0][2] and "config fault" not in ev[0][2]
    assert all(checkspill.quarantined(p, h) for h in hosts)


def test_all_spill_hosts_backing_off_with_a_proxyjump_kex_closure_beside_stay_transient(
        env, tmp_path, monkeypatch):
    """A hop's kex closure line beside the shim's own back-off line (a ProxyJump start refused by the host)
    stays a back-off: the back-off line anywhere in the stored answer decides, so no high event and no
    per-host event, only the one low transient event."""
    from ttp import checkspill
    hosts = ["spill-a", "spill-b", "spill-c"]
    backing = ("ssh failed: ssh spill-b: backing off after a refused connection start "
               "(the host limits them); retry at 12:16:10, in 900s")
    kex = ("ssh failed: kex_exchange_identification: Connection closed by remote host "
           "Connection closed by UNKNOWN port 65535 ssh spill-a: backing off after a refused connection "
           "start (the host limits them); retry at 12:16:10, in 900s")
    res = {"spill-a": {"state": "fail", "why": kex}, "spill-b": {"state": "fail", "why": backing},
           "spill-c": {"state": "fail", "why": backing.replace("spill-b", "spill-c")}}
    p, cfg, round_ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    assert sorted(round_(time.time())) == hosts
    ev = _health_events(p)
    assert [(fp, sev) for fp, sev, _ in ev] == [("spill-health-backoff:spill-a,spill-b,spill-c", "low")], ev
    assert "backing off after a refused connection start" in ev[0][2]
    assert all(checkspill.quarantined(p, h) for h in hosts)


def test_all_spill_hosts_failing_on_a_route_down_forward_refusal_is_one_low_transient_event(
        env, tmp_path, monkeypatch):
    """The shim's route-down line (the forward refused the start) is as transient as a back-off: one low
    event, the high config fault never raised."""
    from ttp import checkspill
    hosts = ["spill-a", "spill-b"]
    why = ("ssh failed: ssh spill-a: route (bridge or tunnel) down: the loopback forward refused the "
           "connection; no host-limit backoff")
    res = {h: {"state": "fail", "why": why} for h in hosts}
    p, cfg, round_ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    assert sorted(round_(time.time())) == hosts
    ev = _health_events(p)
    assert [(fp, sev) for fp, sev, _ in ev] == [("spill-health-backoff:spill-a,spill-b", "low")], ev
    assert "route (bridge or tunnel) down" in ev[0][2]
    assert all(checkspill.quarantined(p, h) for h in hosts)


def test_all_spill_hosts_failing_on_a_non_transient_error_still_raises_the_high_config_fault(
        env, tmp_path, monkeypatch):
    """A real fault on every host still pages at high; a mix where the non-transient failures alone reach
    CONFIG_FAULT_HOSTS pages at high naming only them, while the transient host goes out quietly."""
    from ttp import checkspill, spillhealth
    hosts = ["spill-a", "spill-b", "spill-c", "spill-d"]
    res = {"spill-a": {"state": "fail", "why": "ssh failed: Permission denied (publickey)."},
           "spill-b": {"state": "fail", "why": "the pinned checks env could not be made: no venv"},
           "spill-c": {"state": "fail", "why": "ssh failed: Permission denied (publickey)."},
           "spill-d": {"state": "fail", "why": "the pinned checks env could not be made: no venv"}}
    p, cfg, round_ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    assert round_(time.time()) == []
    (fp, sev, text), = _health_events(p)
    assert fp == "spill-health-config" and sev == "high" and "a config fault" in text, (fp, sev, text)
    assert not any(checkspill.quarantined(p, h) for h in hosts), "the config fault takes none out"
    # a mix: one transient host beside enough real failures still raises high, naming the real ones only
    p.db.x("DELETE FROM events")
    res["spill-d"] = {"state": "fail", "why": "ssh failed: ssh spill-d: name lookup failed "
                                               "(could not resolve hostname): the host was never tried; "
                                               "no host-limit backoff"}
    round_(time.time() + spillhealth.EVERY_S + 1)
    ev = dict((fp, (sev, text)) for fp, sev, text in _health_events(p))
    assert set(ev) == {"spill-health-config", "spill-health-backoff:spill-d"}, ev
    sev, text = ev["spill-health-config"]
    assert sev == "high" and "spill-a" in text and "spill-b" in text and "spill-c" in text, text
    assert "spill-d" not in text, "the transient host is never named by the config fault"
    assert ev["spill-health-backoff:spill-d"][0] == "low"
    assert checkspill.quarantined(p, "spill-d"), "the transient host still goes out quietly"


def test_the_backoff_dedupe_fingerprint_covers_the_failing_host_set(env, tmp_path, monkeypatch):
    """The low transient event is deduplicated per failing host set: the same set is told once inside the
    dedupe window, a different set is a new event."""
    from ttp import spillhealth
    hosts = ["spill-a", "spill-b", "spill-c"]
    backing = "ssh failed: ssh spill-a: backing off after a refused connection start (the host limits them)"
    res = {h: {"state": "fail", "why": backing} for h in hosts}
    p, cfg, round_ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    now = time.time()
    round_(now)
    assert [fp for fp, _, _ in _health_events(p)] == ["spill-health-backoff:spill-a,spill-b,spill-c"]
    round_(now + spillhealth.EVERY_S + 1)
    assert len(_health_events(p)) == 1, "the same set stays deduplicated inside the window"
    # spill-b comes back: the failing set changes, so it is told again inside the same window
    res.pop("spill-b")
    round_(now + 2 * (spillhealth.EVERY_S + 1))
    assert [fp for fp, _, _ in _health_events(p)] == ["spill-health-backoff:spill-a,spill-b,spill-c",
                                                       "spill-health-backoff:spill-a,spill-c"]
    round_(now + 3 * (spillhealth.EVERY_S + 1))
    assert len(_health_events(p)) == 2, "the same set again is still deduplicated"


def test_the_daemon_spill_health_step_reports_a_transient_round_low_never_as_a_config_fault(
        env, tmp_path, monkeypatch):
    """Daemon.check_spill_health, the step the daemon really runs: a round every host fails for a
    reason the ssh shim marks as healing itself (a name that does not resolve) is one low transient
    event naming the hosts, never the high config fault, and the hosts go out of the pool quietly."""
    from ttp import checkspill, daemon as dm
    hosts = ["spill-a", "spill-b"]
    why = ("ssh failed: ssh spill-a: name lookup failed (could not resolve hostname): "
           "the host was never tried; no host-limit backoff")
    res = {h: {"state": "fail", "why": why.replace("spill-a", h)} for h in hosts}
    p, _, _ = _transient_setup(env, tmp_path, monkeypatch, hosts, res)
    monkeypatch.setenv("TTP_TEST_SPILL_HEALTH", "1")
    d = dm.Daemon(p.base)
    d.check_spill_health()   # the probe round runs in the daemon's own thread
    d._spill_health.join(10)
    d._spill_health_at = 0.0
    d.check_spill_health()   # and its shared results are applied by the daemon's step
    ev = _health_events(p)
    assert [(fp, sev) for fp, sev, _ in ev] == [("spill-health-backoff:spill-a,spill-b", "low")], ev
    assert "name lookup failed" in ev[0][2] and "config fault" not in ev[0][2]
    assert all(checkspill.quarantined(p, h) for h in hosts)
