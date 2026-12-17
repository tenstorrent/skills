# Rule checks built from a project's own settings (ruleguard.py, through hook.py's PreToolUse and the
# GLM shell) of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see
# _include_cases there): helpers, fixtures and imports come from that file. Every test runs under a
# scratch HOME, XDG_CONFIG_HOME and GH_CONFIG_DIR, with fake squeue, sinfo and ssh first on PATH.
from __future__ import annotations


RG_FAKE_SSH = '#!/bin/bash\necho "$@" >> "$FAKE_SLURM/ssh.log"\neval "${@: -1}"\n'
RG_FAKE_SQUEUE = ('#!/bin/sh\necho "$@" >> "$FAKE_SLURM/squeue.log"\ncase "$*" in *" -j "*)\n'
                  '  [ -e "$FAKE_SLURM/jobs-timeout" ] && sleep 3\n'
                  '  [ -e "$FAKE_SLURM/gone" ] && { if [ -s "$FAKE_SLURM/gone" ]; then case "$3" in '
                  '*"$(cat "$FAKE_SLURM/gone")"*) echo "slurm_load_jobs error: Invalid job id specified" >&2; exit 1 ;; esac; '
                  'else echo "slurm_load_jobs error: Invalid job id specified" >&2; exit 1; fi; }\n'
                  '  [ -e "$FAKE_SLURM/jobs-broken" ] && { echo "slurm_load_jobs error: Unable to contact slurm controller" >&2; exit 1; }\n'
                  # the rows of job $3 (an array's tasks too) of the `id|user|state` file, in format $5
                  '  awk -F"|" -v j="$3" -v f="$5" \'{i = $1; gsub(/[][]/, "", i)} i == j || index(i, j "_") == 1 '
                  '{print (f == "%u %i") ? $2 " " $1 : $0}\' "$FAKE_SLURM/job" ;; *"%N|%u|%P"*) cat "$FAKE_SLURM/running" ;; *) cat "$FAKE_SLURM/nodes" ;; esac\n')
RG_FAKE_SCONTROL = ('#!/bin/sh\necho "$@" >> "$FAKE_SLURM/scontrol.log"\n[ -e "$FAKE_SLURM/scontrol-broken" ] && exit 1\n'
                    'case "$*" in *"show partition"*) cat "$FAKE_SLURM/partitions" ;;\n'
                    '  *"show job"*) if [ -e "$FAKE_SLURM/jobinfo-$5" ]; then cat "$FAKE_SLURM/jobinfo-$5"; '
                    'else cat "$FAKE_SLURM/jobinfo"; fi ;; esac\n')
RG_PARTITIONS = ("PartitionName=shared Nodes=node[1-9] PriorityTier=1 PreemptMode=CANCEL Default=YES\n"
                 "PartitionName=other Nodes=node[1-9] PriorityTier=1 PreemptMode=CANCEL\n"
                 "PartitionName=mine Nodes=node[1-9] PriorityTier=2 PreemptMode=CANCEL\n")
RG_FAKE_SINFO = '#!/bin/sh\necho "$@" >> "$FAKE_SLURM/sinfo.log"\n[ -e "$FAKE_SLURM/broken" ] && exit 1\ncat "$FAKE_SLURM/sinfo"\n'


@pytest.fixture
def rule_home(tmp_path, monkeypatch):
    """A scratch home, a run dir (the hook counts fires there), fake Slurm tools and ssh on PATH, and
    the project settings the hook reads (`cfg`, empty until a test fills it)."""
    import pwd
    from types import SimpleNamespace
    from ttp import aitag, project
    home, work, run, fake, acct = (tmp_path / n for n in ("h", "w", "run", "fake", "acct"))
    for d in (home / ".config" / "gh", work, run, fake / "bin", acct):
        d.mkdir(parents=True)
    for name, text in (("ssh", RG_FAKE_SSH), ("squeue", RG_FAKE_SQUEUE), ("sinfo", RG_FAKE_SINFO), ("scontrol", RG_FAKE_SCONTROL)):
        (fake / "bin" / name).write_text(text)
        (fake / "bin" / name).chmod(0o755)
    for name in ("nodes", "job", "sinfo", "running", "jobinfo"):
        (fake / name).write_text("")
    (fake / "partitions").write_text(RG_PARTITIONS)
    for var, val in (("HOME", home), ("XDG_CONFIG_HOME", home / ".config"), ("GH_CONFIG_DIR", home / ".config" / "gh"),
                     ("TTP_RUN_DIR", run), ("FAKE_SLURM", fake), ("PATH", f"{fake / 'bin'}:{os.environ['PATH']}")):
        monkeypatch.setenv(var, str(val))
    for var in ("TTP_PROJECT", "SLURM_JOB_ID"):   # a run inside a Slurm allocation must not make every srun a job step
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(project, "HOME_DIR", acct)
    cfg: dict = {}
    monkeypatch.setattr(aitag, "project_config", lambda: cfg)
    return SimpleNamespace(home=home, work=work, run=run, fake=fake, cfg=cfg, me=pwd.getpwuid(os.getuid()).pw_name)


def _rg_deny(cmd, cwd, tool="Bash", tool_input=None):
    """The hook's refusal text for one tool call, or None when it lets the call run."""
    from ttp import hook
    out, _ = hook.pre_tool_use({"tool_name": tool, "tool_input": tool_input or {"command": cmd}, "cwd": str(cwd)})
    spec = (out or {}).get("hookSpecificOutput") or {}
    return spec.get("permissionDecisionReason", "").removeprefix("tt-project: ") if spec.get("permissionDecision") == "deny" else None


def _rg_fired(run):
    from ttp import ruleguard
    return [r["rule"] for r in ruleguard.fires(run)]


def test_protected_paths_refuses_writes_under_a_served_tree_here_and_over_ssh(rule_home):
    rule_home.cfg["guards"] = {"protected_paths": ["/srv/site", "~/served/*"]}
    for tool, inp in (("Write", {"file_path": "/srv/site/index.html", "content": "x"}),
                      ("Bash", {"command": "echo x > /srv/site/a"}),
                      ("Bash", {"command": "rm -rf ~/served/docs/old"}),
                      ("Bash", {"command": "ssh box 'cp a /srv/site/b'"})):
        why = _rg_deny("", rule_home.work, tool, inp)
        assert why and why.startswith("protected_paths (guards.protected_paths)"), (tool, inp, why)
    assert _rg_deny("echo x > /srv/other/a", rule_home.work) is None
    assert _rg_deny("cat /srv/site/index.html", rule_home.work) is None
    assert _rg_fired(rule_home.run) == ["protected_paths"] * 4


def test_slurm_nodes_refuses_srun_onto_a_node_another_user_holds(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "nodes").write_text(f"someone-else 4411\n{rule_home.me} 4412\n")
    (rule_home.fake / "sinfo").write_text("node7 allocated\n")
    why = _rg_deny("srun -w node7 -N1 hostname", rule_home.work)
    assert why and why.startswith("slurm_nodes (guards.slurm)") and "4411" in why and "4412" not in why
    # The same call through ssh to a login host asks the queue there
    why = _rg_deny("ssh login 'sbatch --nodelist=node7 job.sh'", rule_home.work)
    assert why and "4411" in why
    assert "login" in (rule_home.fake / "ssh.log").read_text()
    assert _rg_fired(rule_home.run) == ["slurm_nodes", "slurm_nodes"]


def test_slurm_nodes_refuses_a_drained_node_and_another_users_job(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "sinfo").write_text("node8 drained\n")
    assert "node8" in _rg_deny("salloc -w node8", rule_home.work)
    (rule_home.fake / "job").write_text("5150|someone-else|RUNNING\n")
    assert "5150" in _rg_deny("srun --jobid 5150 nvidia-smi", rule_home.work)


def test_slurm_nodes_lets_free_nodes_and_own_jobs_pass(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "nodes").write_text(f"4412|{rule_home.me}|RUNNING\n")
    (rule_home.fake / "sinfo").write_text("node7 mixed\nnode9 idle\n")
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|RUNNING\n")
    assert _rg_deny("srun -w node7,node9 hostname", rule_home.work) is None
    assert _rg_deny("srun --jobid=4412 hostname", rule_home.work) is None
    assert _rg_deny("sbatch job.sh", rule_home.work) is None   # the scheduler picks: nothing to ask


def test_slurm_nodes_lets_a_queue_only_sbatch_name_busy_nodes_only_when_the_project_says_so(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "nodes").write_text("someone-else 4411\n")
    (rule_home.fake / "sinfo").write_text("node8 drained\n")
    assert "4411" in _rg_deny("sbatch -w node8 job.sh", rule_home.work)
    rule_home.cfg["guards"]["slurm_queue_pinned"] = True
    assert _rg_deny("sbatch -w node8 job.sh", rule_home.work) is None
    assert _rg_deny("ssh login 'sbatch --nodelist=node8 -t 30 job.sh'", rule_home.work) is None
    # Calls that block for the node, or join or follow another user's job, are still refused
    for cmd in ("sbatch -I -w node8 job.sh", "sbatch --immediate -w node8 job.sh", "srun -w node8 hostname",
                "salloc -w node8"):
        assert "4411" in _rg_deny(cmd, rule_home.work), cmd
    (rule_home.fake / "job").write_text("5150|someone-else|RUNNING\n")
    for cmd in ("sbatch -w node8 --dependency=afterok:5150 job.sh", "sbatch -d afterany:5150+5 job.sh",
                "srun --jobid=5150 hostname"):
        assert "5150" in _rg_deny(cmd, rule_home.work), cmd
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|RUNNING\n")
    assert _rg_deny("sbatch -w node8 --dependency=afterany:4412 job.sh", rule_home.work) is None


def test_slurm_nodes_checks_the_owner_of_each_job_mutation_and_keeps_placement_updates_pending(rule_home, monkeypatch):
    from ttp import ruleguard
    rule_home.cfg["guards"] = {"slurm": True}
    for name in ("ssh", "squeue", "sinfo", "scontrol"):
        assert shutil.which(name) == str(rule_home.fake / "bin" / name)
    job = rule_home.fake / "job"
    (rule_home.fake / "jobinfo").write_text(f"JobId=4412 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
                                            "ExcNodeList=(null)\n")
    placements = ("scontrol update JobId=4412 ExcNodeList=node-a01", "scontrol UPDATE JobId=4412 ExcNodeList=node-a01",
                  "scontrol -o update JobId=4412 ExcNodeList=node-a01", "scontrol update JobId=4412 NodeList=node-a01",
                  "scontrol update JobId=4412 ReqNodeList=node-a01", "scontrol update JobId=4412 Partition=shared",
                  "scontrol update JobId=4412 E=node-a01", "scontrol update JobId=4412 E=node-a01 State=DRAIN",
                  "scontrol update JobId=4412 N=node-a01 Partition=other")
    others = ("scontrol --oneliner hold 4412", "scontrol hold 4412", "scontrol release 4412",
              "scontrol update JobId=4412 TimeLimit=30", "scancel 4412", "scancel -s9 4412", "scancel --signal=9 4412")
    job.write_text(f"4412|{rule_home.me}|PENDING\n")
    for cmd in placements + others:
        for name in ("squeue", "scontrol", "sinfo"):
            (rule_home.fake / f"{name}.log").unlink(missing_ok=True)
        assert _rg_deny(cmd, rule_home.work) is None, cmd
        assert "-h -j 4412 -o %i|%u|%T" in (rule_home.fake / "squeue.log").read_text(), cmd
        assert (rule_home.fake / "scontrol.log").exists() == (cmd in placements), cmd   # only a placement reads partitions
    # the caller's running job may be held, released, retimed or cancelled, but not moved
    job.write_text(f"4412|{rule_home.me}|RUNNING\n")
    for cmd in others:
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for cmd in (*placements, "ssh login 'scontrol update JobId=4412 ExcNodeList=node-a01'"):
        assert "PENDING" in _rg_deny(cmd, rule_home.work), cmd
    job.write_text("4412|someone-else|PENDING\n")
    for cmd in ("ssh login 'scontrol update JobId=4412 ExcNodeList=node-a01'", "ssh login 'scancel 4412'",
                "scontrol -o update JobId=4412 TimeLimit=30", "scontrol --oneliner hold 4412", "scancel 4412"):
        assert "4412" in _rg_deny(cmd, rule_home.work), cmd
    job.write_text(f"4412|{rule_home.me}|PENDING\n4413|{rule_home.me}|RUNNING\n")
    for cmd in ("scancel 4412 4413", "scancel 4412,4413", "scontrol hold 4412,4413"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    assert "4413" in _rg_deny("scontrol update JobId=4412,4413 ExcNodeList=node-a01", rule_home.work)
    job.write_text(f"4412|{rule_home.me}|PENDING\n4413|someone-else|PENDING\n")
    assert "4413" in _rg_deny("scancel 4412 4413", rule_home.work)
    assert "someone-else" in _rg_deny("scancel 4412 -u someone-else", rule_home.work)
    (rule_home.fake / "jobs-broken").write_text("")
    (rule_home.fake / "squeue.log").unlink(missing_ok=True)
    for cmd in ("scancel -n 4412", "scancel -n4412", "scancel --name 4412", "scancel --name=4412"):
        assert "explicit job ids" in _rg_deny(cmd, rule_home.work), cmd
    assert not (rule_home.fake / "squeue.log").exists()
    for cmd in ("scancel 4412 -n shared-name", "scancel -n4412 4412", "scancel --name=shared-name 4412"):
        assert "selection filters" in _rg_deny(cmd, rule_home.work), cmd
    why = _rg_deny("scontrol release 4412", rule_home.work)
    assert why and "exited 1" in why and "Unable to contact slurm controller" in why and "squeue -h -j 4412" in why
    (rule_home.fake / "jobs-broken").unlink()
    for rows in ("4412|x\n", f"4412|{rule_home.me}|PENDING|extra\n"):
        job.write_text(rows)
        assert "could not be read" in _rg_deny("scontrol hold 4412", rule_home.work), rows
    job.write_text(f"4412_[1]|{rule_home.me}|PENDING\n")
    assert _rg_deny("scancel 4412_1", rule_home.work) is None
    job.write_text("4412_[1]|someone-else|PENDING\n")
    assert "4412_1" in _rg_deny("scancel 4412_1", rule_home.work)
    monkeypatch.setattr(ruleguard, "QUERY_TIMEOUT_S", 1)
    (rule_home.fake / "jobs-timeout").write_text("")
    why = _rg_deny("scontrol release 4412", rule_home.work)
    assert why and "timed out" in why and "squeue -h -j 4412" in why
    time.sleep(3)   # let the timed-out fake squeue child exit before the fixture checks its processes


def test_slurm_nodes_refuses_scancel_of_another_users_job_and_node_state_updates(rule_home):
    from ttp import hook
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text("5150|someone-else|PENDING\n5150_2|someone-else|PENDING\n")
    (rule_home.fake / "jobinfo").write_text("JobId=5150 Partition=mine ReqNodeList=(null) ExcNodeList=(null)\n")
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {
        "command": "scontrol update JobId=5150 Node=node1"}, "cwd": str(rule_home.work)})
    reason = ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")
    assert "5150" in reason, out
    assert "-h -j 5150 -o %i|%u|%T" in (rule_home.fake / "squeue.log").read_text()
    for cmd in ("scancel 5150", "ssh login 'scancel -s 9 5150'", "scancel --signal=TERM 5150_2"):
        assert "5150" in _rg_deny(cmd, rule_home.work), cmd
    assert "someone-else" in _rg_deny("scancel -u someone-else", rule_home.work)
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|PENDING\n")
    assert "node's state" in _rg_deny(
        "scontrol hold 4412; scontrol update NodeName=node8 State=DRAIN Reason=x", rule_home.work)
    assert _rg_deny("scancel 4412", rule_home.work) is None
    assert _rg_deny(f"scancel -u {rule_home.me} -s 9", rule_home.work) is None
    for cmd in ("scontrol update NodeName=node8 State=DRAIN Reason=x", "scontrol -o update NodeName=node8 State=DRAIN Reason=x",
                "ssh login 'scontrol update nodename=node8 state=resume'", "scontrol UPDATE NoDeNaMe=node8 StAtE=DRAIN",
                "scontrol update NodeN=node8 St=DRAIN", "scontrol update Node=node8 State=DRAIN",
                "scontrol update JobId=4412 NodeName=node8 State=DRAIN Reason=x",
                "scontrol update JobId=4412 N=node-a01 State=DRAIN"):
        assert "node's state" in _rg_deny(cmd, rule_home.work), cmd
    assert _rg_deny("scontrol show node node8", rule_home.work) is None
    (rule_home.fake / "jobinfo").write_text(f"JobId=4412 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
                                            "ExcNodeList=(null) Command=/bin/job.sh\n")
    for cmd in ("scontrol update JobId=4412 NodeName=node8 State=DRAIN ReqNodeList=node1",
                "scontrol update JobId=4412 Node=node8 State=DRAIN ReqNodeList=node1"):
        assert "node's state" in _rg_deny(cmd, rule_home.work), cmd
    assert _rg_deny("scontrol update JobId=4412 TimeLimit=30", rule_home.work) is None


def test_slurm_nodes_refuses_unrecognized_scontrol_global_options(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    assert _rg_deny("scontrol -a show partition", rule_home.work) is None
    assert _rg_deny("scontrol --all show partition", rule_home.work) is None
    job = rule_home.fake / "job"
    for owner, state, cmd in (
            ("someone-else", "PENDING", "scontrol --future update JobId=4412 ExcNodeList=node-a01"),
            (rule_home.me, "RUNNING", "ssh login 'scontrol --future update JobId=4412 ExcNodeList=node-a01'"),
            (rule_home.me, "PENDING", "scontrol -o --future hold 4412"),
            (rule_home.me, "PENDING", "scontrol --future update NodeName=node8 State=DRAIN Reason=x"),
            (rule_home.me, "PENDING", "ssh login 'scontrol --future update NodeName=node8 State=DRAIN Reason=x'")):
        job.write_text(f"4412|{owner}|{state}\n")
        why = _rg_deny(cmd, rule_home.work)
        assert why and "global option" in why, cmd
    for name in ("ssh", "squeue", "sinfo", "scontrol"):
        assert not (rule_home.fake / f"{name}.log").exists()


def test_slurm_nodes_scancel_value_options_do_not_become_job_ids(rule_home):
    from ttp.ruleguard import SCANCEL_VALUE_OPTS
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|PENDING\n")
    for short, long in SCANCEL_VALUE_OPTS.items():
        if not short:
            continue
        value = rule_home.me if short == "-u" else "9" if short == "-s" else "5150"
        for cmd in (f"scancel {short}{value} 4412", f"scancel {short} {value} 4412",
                    f"scancel {long}={value} 4412", f"scancel {long} {value} 4412"):
            why = _rg_deny(cmd, rule_home.work)
            if short in ("-s", "-u"):
                assert why is None, (cmd, why)
            else:
                assert why and "selection filters" in why, (cmd, why)
    for cmd in ("scancel --wckey 5150", "scancel --wckey=5150 4412"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and ("explicit job ids" in why or "selection filters" in why), (cmd, why)


def test_slurm_nodes_scancel_flag_options_and_option_terminator(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|PENDING\n")
    for option in ("-v", "--verbose"):
        assert _rg_deny(f"scancel {option} 4412", rule_home.work) is None
    (rule_home.fake / "job").write_text("4412|someone-else|PENDING\n")
    assert "4412" in _rg_deny("scancel --verbose 4412", rule_home.work)
    for cmd in ("scancel --name", "scancel -n", "scancel --verbose -s -v 4412", "scancel -n --verbose 4412"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "needs a value" in why, (cmd, why)
    for cmd in ("scancel -z 4412", "scancel --not-an-option 4412"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "unknown scancel option" in why, (cmd, why)
    why = _rg_deny("scancel --verbose=yes 4412", rule_home.work)
    assert why and "takes no value" in why
    assert _rg_deny("scancel --verbose -u someone-else 4412", rule_home.work)
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|PENDING\n")
    assert _rg_deny("scancel -- 4412", rule_home.work) is None
    why = _rg_deny("scancel -- not-a-job", rule_home.work)
    assert why and "literal numeric job id" in why


def test_slurm_nodes_reads_user_variables_as_the_caller_and_an_ended_job_as_held_by_nobody(rule_home):
    """`scancel -u $USER` (also over ssh, also ${USER}, $LOGNAME, $(whoami)) names the caller; scancel or a
    --dependency of a job squeue no longer lists ('Invalid job id') has no live holder and runs. Another
    user's live job, another user by name and a queue that cannot be read are still refused."""
    rule_home.cfg["guards"] = {"slurm": True}
    for cmd in ("scancel -u $USER --name x", "ssh login 'scancel -u $USER --name x'", 'scancel -u "${USER}" -s 9',
                "scancel --user=$LOGNAME", "scancel -u $(whoami)", 'scancel -u "$(id -un)"', "scancel -u `whoami`"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    assert "someone-else" in _rg_deny("scancel -u someone-else --name x", rule_home.work)
    # the caller's own substitution must sit in the scancel's own text, not in another command's
    for cmd in ("scancel -u $(cat f); squeue -u $(whoami)", "squeue -u $(whoami) && scancel -u $(cat f)",
                "ssh login 'scancel -u $(cat f)'; echo $(whoami) | squeue -u $(id -un)",
                "scancel -u $(whoami) -u $(cat f)", "scancel --user=$(cat f) -u $(whoami)",
                "scancel --name $(echo x) -u $(cat f)", "echo scancel -u $(whoami); scancel -u $(cat f)"):
        assert _rg_deny(cmd, rule_home.work), cmd
    assert _rg_deny("squeue -u $(whoami); scancel -u $(whoami) --name x", rule_home.work) is None
    (rule_home.fake / "gone").write_text("")
    for cmd in ("scancel 7001", "ssh login 'scancel 7001'", "scontrol hold 7001", "sbatch --dependency=afterany:7001 job.sh"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    assert "PENDING" in _rg_deny("scontrol update JobId=7001 ExcNodeList=node1", rule_home.work)   # nothing to move
    (rule_home.fake / "gone").unlink()
    (rule_home.fake / "job").write_text("5150|someone-else|PENDING\n")
    assert "5150" in _rg_deny("scancel 5150", rule_home.work)
    (rule_home.fake / "jobs-broken").write_text("")
    assert "could not be read" in _rg_deny("scancel 7001", rule_home.work)


def test_slurm_nodes_refuses_when_the_queue_cannot_be_read(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "broken").write_text("")
    why = _rg_deny("srun -w node7 hostname", rule_home.work)
    assert why and "could not tell who holds node7" in why


def test_slurm_nodes_refuses_a_submit_that_may_preempt_another_users_lower_tier_job(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text(f"node[3-4]|someone-else|other\nnode5|{rule_home.me}|other\n")
    for cmd in ("sbatch -p mine job.sh", "srun --partition=mine -N1 hostname", "ssh login 'salloc -p mine -w node[3,6]'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why and "partition other" in why and "--exclude" in why, (cmd, why)
    assert "node4" in _rg_deny("sbatch -p mine job.sh", rule_home.work) and "node5" not in _rg_deny("sbatch -p mine job.sh", rule_home.work)
    # the same tier, our own job, an excluded node, a node the -w list leaves out and a lower-tier submit all pass
    assert _rg_deny("sbatch -p other job.sh", rule_home.work) is None
    assert _rg_deny("sbatch -p mine -x node[3-4] job.sh", rule_home.work) is None
    assert _rg_deny("sbatch -p mine --exclude=node3 --exclude=node4 job.sh", rule_home.work) is None
    assert _rg_deny("srun -p mine -w node5 hostname", rule_home.work) is None
    assert _rg_deny("sbatch job.sh", rule_home.work) is None   # the default partition is the lower tier
    (rule_home.fake / "running").write_text(f"node5|{rule_home.me}|other\n")
    assert _rg_deny("sbatch -p mine job.sh", rule_home.work) is None


def test_slurm_nodes_reads_the_batch_scripts_own_sbatch_lines_and_an_all_partition(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    script = rule_home.work / "job.sh"
    script.write_text("#!/bin/sh\n#SBATCH --partition=mine\n#SBATCH -N1\nhostname\n")
    why = _rg_deny(f"sbatch {script}", rule_home.work)
    assert why and "node3" in why and "partition other" in why
    script.write_text("#!/bin/sh\n#SBATCH -p mine\n#SBATCH -x node3\nhostname\n")
    assert _rg_deny(f"sbatch {script}", rule_home.work) is None
    assert _rg_deny(f"sbatch -p other {script}", rule_home.work) is None   # the command line wins over the script
    (rule_home.fake / "partitions").write_text(RG_PARTITIONS.replace("mine Nodes=node[1-9]", "mine Nodes=ALL"))
    script.write_text("#!/bin/sh\n#SBATCH -p mine\n")
    assert "node3" in _rg_deny("sbatch -p mine job.sh", rule_home.work)
    assert "node3" in _rg_deny("sbatch job.sh", rule_home.work)   # a script path relative to the call's folder
    (rule_home.fake / "partitions").write_text(RG_PARTITIONS.replace("Nodes=node[1-9]", "Nodes=ALL"))
    assert "node3" in _rg_deny("sbatch -p mine job.sh", rule_home.work)   # the running jobs name the nodes ALL covers
    (rule_home.fake / "running").write_text("")
    assert _rg_deny("sbatch -p mine job.sh", rule_home.work) is None   # nothing runs anywhere: nothing to preempt


def test_slurm_nodes_checks_calls_inside_quoted_substitutions_and_backticks(rule_home, monkeypatch):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    for cmd in ('echo "$(srun -p mine hostname)"', "echo `srun -p mine hostname`", 'echo "`srun -p mine hostname`"',
                'echo "$(echo "$(srun -p mine hostname)")"', 'echo "x $(srun -p mine hostname"', "echo $(srun -p mine hostname)"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why, (cmd, why)
    for cmd in ('squeue -u $(whoami)', 'echo "$(whoami)"', "echo `date`"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    monkeypatch.setenv("SLURM_JOB_ID", "4412")
    assert _rg_deny("srun -p mine hostname", rule_home.work) is None   # the inherited job: a step
    for cmd in ("x=$(srun -p mine hostname)", 'echo "$(srun -p mine hostname)"', "echo `srun -p mine hostname`"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd   # nothing changed it: still a step
    for cmd in ('unset SLURM_JOB_ID; echo "$(srun -p mine hostname)"', "unset SLURM_JOB_ID; echo `srun -p mine hostname`"):
        assert "node3" in _rg_deny(cmd, rule_home.work), cmd


def test_slurm_nodes_checks_substitutions_in_the_text_handed_to_a_shell_or_ssh(rule_home, monkeypatch):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    for cmd in ("bash -c 'echo \"$(srun -p mine hostname)\"'", "bash -c 'echo `srun -p mine hostname`'",
                "sh -c 'x=\"$(srun -p mine hostname)\"; echo $x'", "xargs -I{} bash -c 'echo \"$(srun -p mine hostname)\"'",
                "bash -c 'bash -c \"echo $(srun -p mine hostname)\"'", "eval 'echo \"$(srun -p mine hostname)\"'",
                "ssh login 'echo \"$(srun -p mine hostname)\"'", "ssh login 'bash -c \"echo $(srun -p mine hostname)\"'",
                "ssh login bash -c \"'echo \\$(srun -p mine hostname)'\"", 'bash -c "echo \\"\\$(srun -p mine hostname)\\""',
                "ssh login 'bash -c \"srun -p mine hostname\"'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why, (cmd, why)
    (rule_home.fake / "ssh.log").write_text("")
    _rg_deny("ssh -p 22 login 'echo \"$(srun -p mine hostname)\"'", rule_home.work)
    assert "-p 22 login" in (rule_home.fake / "ssh.log").read_text()   # the remote text's call is checked on its host
    assert "two ssh hops" in _rg_deny("ssh login \"ssh other 'echo \\\"\\$(srun -p mine hostname)\\\"'\"", rule_home.work)
    assert "two ssh hops" in _rg_deny("ssh login 'ssh other srun -p mine hostname'", rule_home.work)
    for cmd in ("eval \"$(echo srun -p mine hostname)\"", "bash -c \"$(printf 'srun -p mine hostname')\"",
                "$(echo srun) -p mine hostname", "`echo srun` -p mine hostname"):   # what runs cannot be read
        assert "command substitution" in _rg_deny(cmd, rule_home.work), cmd
    for cmd in ("bash -c 'echo \"$(whoami)\"'", "ssh login 'echo `date`'", "ssh login 'ssh other hostname'",
                "bash -c 'squeue -u $(whoami)'", "$(command -v python3) -c 'print(1)'"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    monkeypatch.setenv("SLURM_JOB_ID", "4412")
    assert _rg_deny("bash -c 'echo \"$(srun -p mine hostname)\"'", rule_home.work) is None   # the inherited job: a step
    assert "node3" in _rg_deny("ssh login 'echo \"$(srun -p mine hostname)\"'", rule_home.work)   # a local allocation says nothing of login
    assert "node3" in _rg_deny("bash -c 'env -i bash -c \"echo \\\"\\$(srun -p mine hostname)\\\"\"'", rule_home.work)   # a nested shell's env is unknown
    for cmd in ("env -i bash -c 'echo \"$(srun -p mine hostname)\"'", "sudo bash -c 'echo `srun -p mine hostname`'",
                "unset SLURM_JOB_ID; bash -c 'echo \"$(srun -p mine hostname)\"'",
                "bash -c 'echo \"$(srun -p mine hostname)\"'; env -i bash -c 'echo \"$(srun -p mine hostname)\"'",
                "bash -c 'echo \"\\$(srun -p mine hostname)\"'; "
                "bash -c 'env -i bash -c \"echo \\\"\\$(srun -p mine hostname)\\\"\"'"):   # a cleared env starts a job
        assert "node3" in _rg_deny(cmd, rule_home.work), cmd


def test_slurm_nodes_reads_a_single_quoted_shell_body_as_written(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    for cmd in ("bash -c 'echo \\\\`srun -p mine hostname`'", "bash -c 'echo \"\\\\$(srun -p mine hostname)\"'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why, (cmd, why)


def test_slurm_nodes_lets_an_srun_job_step_pass_the_preemption_check(rule_home, monkeypatch):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|RUNNING\n")
    assert "node3" in _rg_deny("srun -p mine hostname", rule_home.work)   # a new job is still checked
    assert _rg_deny("srun --jobid 4412 -p mine hostname", rule_home.work) is None
    assert _rg_deny("srun --jobid=4412 -p mine hostname", rule_home.work) is None
    assert _rg_deny("srun --exclusive --jobid 4412 -N 1 hostname", rule_home.work) is None
    assert _rg_deny("SLURM_JOB_ID=4412 srun -p mine hostname", rule_home.work) is None
    assert "node3" in _rg_deny("SLURM_JOB_ID=4412 sbatch -p mine job.sh", rule_home.work)   # sbatch always starts a job
    for cmd in ("echo SLURM_JOB_ID=4412; srun -p mine hostname", "SLURM_JOB_ID= srun -p mine hostname",
                "srun -p mine ./train --jobid=4412", "srun -p mine --exclusive ./train --jobid=4412",
                "srun -p mine hostname; SLURM_JOB_ID=4412 srun -p mine hostname"):   # a word of another command, an empty value, the program's own option
        assert "node3" in _rg_deny(cmd, rule_home.work), cmd
    assert "node3" in _rg_deny("ssh login 'srun -p mine hostname'", rule_home.work)   # a local allocation says nothing of login
    monkeypatch.setenv("SLURM_JOB_ID", "4412")
    assert _rg_deny("srun -p mine hostname", rule_home.work) is None
    assert "node3" in _rg_deny("SLURM_JOB_ID= srun -p mine hostname", rule_home.work)
    for cmd in ("env -u SLURM_JOB_ID srun -p mine hostname", "env --unset=SLURM_JOB_ID srun -p mine hostname",
                "env -i PATH=/bin srun -p mine hostname", "unset SLURM_JOB_ID; srun -p mine hostname",
                "SLURM_JOB_ID=; srun -p mine hostname", "export SLURM_JOB_ID=; srun -p mine hostname",
                "export -n SLURM_JOB_ID; srun -p mine hostname", "builtin unset SLURM_JOB_ID; srun -p mine hostname",
                "sudo srun -p mine hostname",
                'SLURM_JOB_ID=4412 srun -p mine hostname; bash -c "srun -p mine hostname"'):   # a cleared env or a nested call starts a job
        assert "node3" in _rg_deny(cmd, rule_home.work), cmd
    (rule_home.fake / "job").write_text("5150|someone-else|RUNNING\n")
    assert "5150" in _rg_deny("srun --jobid 5150 -p mine hostname", rule_home.work)   # the held-job check stays


def test_slurm_nodes_reads_every_srun_value_option_before_jobid(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|RUNNING\n")
    for opt in ("--ntasks-per-node 4", "--mem-per-cpu 2G", "-C gpu", "--constraint gpu", "-G 2", "--gpus 2",
                "--export ALL", "--cpu-bind none", "--time-min 5", "--tmp 10G"):
        assert _rg_deny(f"srun {opt} --jobid 4412 -p mine hostname", rule_home.work) is None, opt
    assert "node3" in _rg_deny("srun --ntasks-per-node 4 -p mine hostname", rule_home.work)   # no --jobid: a new job
    assert "node3" in _rg_deny("srun -p mine --bcast ./train --jobid 4412", rule_home.work)   # --bcast's value is optional: the program's own option


def test_slurm_nodes_counts_only_an_env_reset_as_a_cleared_env(rule_home, monkeypatch):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    monkeypatch.setenv("SLURM_JOB_ID", "4412")
    for cmd in ("nice -n 5 srun -p mine hostname", "timeout -s KILL 60 srun -p mine hostname",
                "timeout 60 srun -p mine hostname", "exec srun -p mine hostname"):   # a wrapper's own option keeps the allocation's env
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for cmd in ("env -uSLURM_JOB_ID srun -p mine hostname", "env -i srun -p mine hostname",
                "env --ignore-environment srun -p mine hostname", "nice env -u SLURM_JOB_ID srun -p mine hostname",
                "env - srun -p mine hostname", "env --ignore-env srun -p mine hostname", "env -0i srun -p mine hostname",
                "exec -c srun -p mine hostname", "exec -lc srun -p mine hostname",
                "nice -n srun env -i srun -p mine hostname"):   # the program's name also appears earlier, as a wrapper's option value
        assert "node3" in _rg_deny(cmd, rule_home.work), cmd


def test_slurm_nodes_credits_only_shell_assignments_to_a_calls_env(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    for cmd in ("xargs -I SLURM_JOB_ID=5 srun -p mine hostname", "echo x | xargs -E SLURM_JOB_ID=5 srun -p mine hostname",
                "timeout -s SLURM_JOB_ID=5 60 srun -p mine hostname",
                "nice -n 5 SLURM_JOB_ID=5 srun -p mine hostname"):   # a wrapper's option value or argument sets no env
        assert "node3" in (_rg_deny(cmd, rule_home.work) or ""), cmd
    for cmd in ("for j in 77; do SLURM_JOB_ID=$j srun -p mine hostname; done", "env SLURM_JOB_ID=5 srun -p mine hostname",
                "if SLURM_JOB_ID=5 srun -p mine hostname; then :; fi", "! SLURM_JOB_ID=5 srun -p mine hostname",
                "SLURM_JOB_ID=5 xargs srun -p mine hostname"):   # after a reserved word or env, or inherited through a wrapper
        assert _rg_deny(cmd, rule_home.work) is None, cmd


def test_slurm_nodes_names_an_unknown_partition_and_lets_an_idle_all_partition_pass(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    why = _rg_deny("sbatch -p nosuch job.sh", rule_home.work)
    assert why and "unknown partition nosuch" in why and "could not be read" not in why
    assert "unknown partition nosuch" in _rg_deny("srun --partition=mine,nosuch hostname", rule_home.work)
    (rule_home.fake / "partitions").write_text(RG_PARTITIONS.replace("Nodes=node[1-9]", "Nodes=ALL"))
    (rule_home.fake / "running").write_text(f"node3|{rule_home.me}|other\nnode4|someone-else|mine\n")   # ours, or not lower
    assert _rg_deny("sbatch -p mine job.sh", rule_home.work) is None
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    assert "node3" in _rg_deny("sbatch -p mine job.sh", rule_home.work)


def test_slurm_nodes_ignores_a_lower_tier_job_whose_partition_is_not_preempted(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "partitions").write_text(RG_PARTITIONS.replace("other Nodes=node[1-9] PriorityTier=1 PreemptMode=CANCEL",
                                                                     "other Nodes=node[1-9] PriorityTier=1 PreemptMode=OFF"))
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    assert _rg_deny("sbatch -p mine job.sh", rule_home.work) is None


@pytest.mark.parametrize("action", ["hold", "uhold", "release", "requeue", "requeuehold", "suspend", "resume", "top"])
def test_slurm_nodes_refuses_new_job_actions_on_another_users_job(rule_home, action):
    from ttp import hook
    rule_home.cfg["guards"] = {"slurm": True}
    job = rule_home.fake / "job"
    job.write_text("4412|someone-else|RUNNING\n")
    cmd = f"scontrol {action} 4412"
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
    decision = out["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny" and "4412" in decision["permissionDecisionReason"], cmd
    why = _rg_deny(f"ssh login 'scontrol {action} 4412'", rule_home.work)
    assert why and "4412" in why
    job.write_text(f"4412|{rule_home.me}|RUNNING\n")
    for cmd in (f"scontrol {action} 4412", f"ssh login 'scontrol {action} 4412'"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    job.write_text(f"4412|{rule_home.me}|RUNNING\n4413|someone-else|RUNNING\n")
    for cmd in (f"scontrol {action} 4412,4413", f"ssh login 'scontrol {action} 4412,4413'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "4413" in why, cmd
    (rule_home.fake / "jobs-broken").write_text("")
    why = _rg_deny(f"scontrol {action} 4412", rule_home.work)
    assert why and "could not be read" in why and "exited 1" in why


@pytest.mark.parametrize("cmd", [
    "scontrol update JobId=77,78 Partition=mine",
    "scontrol update JobId=77 JobId=78 Partition=mine",
    "ssh login 'scontrol update JobId=77,78 Partition=mine'",
])
def test_slurm_nodes_checks_preemption_for_every_job_in_a_placement_update(rule_home, cmd):
    from ttp import hook
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n78|{rule_home.me}|PENDING\n")
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    safe = (f"JobId=77 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
            "ExcNodeList=node[1-4]\n")
    (rule_home.fake / "jobinfo").write_text(safe)   # the first job is harmless
    (rule_home.fake / "jobinfo-77").write_text(safe)
    (rule_home.fake / "jobinfo-78").write_text(
        f"JobId=78 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) ExcNodeList=node[1-2]\n")
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
    decision = out["hookSpecificOutput"]
    why = decision["permissionDecisionReason"]
    assert decision["permissionDecision"] == "deny" and "node3" in why and "--exclude" in why
    log = (rule_home.fake / "scontrol.log").read_text().splitlines()
    assert log == ["-a -o show partition", "-a -o show job 77",
                   "-a -o show partition", "-a -o show job 78"]
    (rule_home.fake / "jobinfo-78").write_text("")
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
    decision = out["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny" and "could not be read" in decision["permissionDecisionReason"]


def test_slurm_nodes_abbreviated_jobid_checks_the_owner(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text("77|someone-else|PENDING\n")
    why = _rg_deny("scontrol update J=77 Exc=node1", rule_home.work)
    assert why and "not all the caller's PENDING jobs" in why


def test_slurm_nodes_ended_job_does_not_hide_a_live_foreign_one(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text("4412|someone-else|PENDING\n")
    (rule_home.fake / "gone").write_text("7001")
    why = _rg_deny("scancel 4412,7001", rule_home.work)
    assert why and "4412" in why and "not all the caller's jobs" in why


def test_slurm_nodes_resolves_literal_loop_job_ids(rule_home):
    from ttp import glmenv, hook
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    (rule_home.fake / "jobinfo").write_text(f"JobId=77 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
                                            "ExcNodeList=node[1-4] Command=/bin/job.sh a=b\n")
    for cmd in ("for j in 77; do scontrol update JobId=$j ExcNodeList=node-a01; done",
                "ssh login 'for j in 77; do scontrol update JobId=$j ExcNodeList=node-a01; done'"):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
        assert out is None, (cmd, out)
        assert glmenv.refusal(cmd, str(rule_home.work)) is None
    for cmd in ("for j in 77; do scontrol update JobId=$j ExcNodeList=node-a01; done",
                "ssh login 'for j in 77; do scontrol update JobId=$j ExcNodeList=node-a01; done'"):
        (rule_home.fake / "job").write_text("77|someone-else|PENDING\n")
        assert "77" in _rg_deny(cmd, rule_home.work)
        assert "77" in (glmenv.refusal(cmd, str(rule_home.work)) or "")
        (rule_home.fake / "job").write_text(f"77|{rule_home.me}|RUNNING\n")
        assert "PENDING" in _rg_deny(cmd, rule_home.work)
        assert "PENDING" in (glmenv.refusal(cmd, str(rule_home.work)) or "")
    (rule_home.fake / "scontrol.log").unlink(missing_ok=True)
    cmd = "for j in 77; do SLURM_JOB_ID=$j srun hostname; done"
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
    assert out is None, out
    assert not (rule_home.fake / "scontrol.log").exists()
    cmd = "ssh login 'for j in 5150_2; do scancel $j; done'"
    (rule_home.fake / "job").write_text(f"5150_2|{rule_home.me}|PENDING\n")
    assert _rg_deny(cmd, rule_home.work) is None
    (rule_home.fake / "job").write_text("5150_2|someone-else|PENDING\n")
    assert "5150_2" in _rg_deny(cmd, rule_home.work)


def test_slurm_nodes_unresolved_loop_job_id_names_the_literal_id_form(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    why = _rg_deny("ssh login 'for j in $JOB_IDS; do scontrol update JobId=$j ExcNodeList=node-a01; done'", rule_home.work)
    assert why and "literal numeric job id" in why and "JobId=123" in why
    why = _rg_deny("for j in 77*; do scancel $j; done", rule_home.work)
    assert why and "literal numeric job id" in why and "JobId=123" in why
    (rule_home.work / "771").write_text("")
    (rule_home.fake / "job").write_text(f"771|{rule_home.me}|RUNNING\n")
    why = _rg_deny("ssh login 'for j in 77*; do scancel $j; done'", rule_home.work)
    assert why and "literal numeric job id" in why and "JobId=123" in why


def test_slurm_nodes_refuses_malformed_identity_output(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "identity").write_text("not a username\n")
    (rule_home.fake / "bin" / "id").write_text('#!/bin/sh\ncat "$FAKE_SLURM/identity"\n')
    (rule_home.fake / "bin" / "id").chmod(0o755)
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    for cmd in ("scontrol hold 77", "sbatch -p mine job.sh", "srun -w node7 hostname"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "identity" in why, (cmd, why)


def test_slurm_nodes_scontrol_empty_key_is_not_a_placement_update(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|RUNNING\n")
    why = _rg_deny("scontrol update JobId=77 =x", rule_home.work)
    assert why is None, why
    assert not (rule_home.fake / "scontrol.log").exists()


def test_slurm_nodes_refuses_a_job_update_that_widens_onto_a_preemptable_node(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    (rule_home.fake / "jobinfo").write_text(f"JobId=77 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
                                            "ExcNodeList=node[1-4] Command=/bin/job.sh a=b\n")
    for cmd in ("scontrol update jobid=77 ExcNodeList=node[1-2]",
                "ssh login 'scontrol update JobId=77 ExcNodeList=node1,node2,node4'",
                "scontrol update job=77 Partition=mine ExcNodeList=",
                "scontrol update jobid=77 Exc=node[1-2]", "scontrol update jobid=77 Part=mine Exc="):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why and "--exclude" in why, (cmd, why)
    assert _rg_deny("scontrol update jobid=77 ExcNodeList=node[1-4]", rule_home.work) is None
    assert _rg_deny("scontrol update jobid=77 TimeLimit=10", rule_home.work) is None
    assert _rg_deny("scontrol update jobid=77 Partition=other ExcNodeList=", rule_home.work) is None
    (rule_home.fake / "jobinfo").write_text("")
    assert "could not be read" in _rg_deny("scontrol update jobid=77 ExcNodeList=node1", rule_home.work)


def test_slurm_nodes_own_pending_update_reads_job_with_scontrol_options_first(rule_home):
    from ttp import hook
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    (rule_home.fake / "running").write_text("node3|someone-else|mine\n")
    (rule_home.fake / "jobinfo").write_text(f"JobId=77 Partition=mine ReqNodeList=(null) ExcNodeList=(null)\n")
    assert shutil.which("scontrol") == str(rule_home.fake / "bin" / "scontrol")
    for cmd in ("scontrol update JobId=77 ExcNodeList=node[1-4]",
                "ssh login 'scontrol update JobId=77 Exc=node1,node2,node4'"):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(rule_home.work)})
        assert out is None, (cmd, out)
    log = (rule_home.fake / "scontrol.log").read_text().splitlines()
    assert log == ["-a -o show partition", "-a -o show job 77"] * 2


def test_slurm_nodes_refuses_scontrol_that_reads_its_commands_from_stdin(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text("4412|someone-else|RUNNING\n")
    for cmd in ("scontrol", "scontrol -o", "scontrol --oneliner", "scontrol < cmds.txt", "scontrol -o < cmds.txt",
                "scontrol <<EOF\nupdate jobid=4412 hold\nEOF", "scontrol <<< 'hold 4412'",
                "echo 'update NodeName=node8 State=DRAIN' | scontrol", "printf 'hold 4412' | scontrol -o",
                "ssh login 'scontrol <<EOF\nhold 4412\nEOF'", "ssh login 'echo hold 4412 | scontrol'",
                "command -v scontrol; scontrol <<EOF\nhold 4412\nEOF", "command -v scontrol && echo 'hold 4412' | scontrol",
                "command -v scontrol && ssh login 'echo hold 4412 | scontrol'",   # a lookup beside it is no cover
                "command time -v scontrol < cmds.txt", "command env -v scontrol < cmds.txt",
                "command timeout -v 10 scontrol <<EOF\nhold 4412\nEOF"):   # another wrapper's -v is no lookup
        why = _rg_deny(cmd, rule_home.work)
        assert why and "stdin" in why, cmd
    for name in ("ssh", "squeue", "sinfo", "scontrol"):
        assert not (rule_home.fake / f"{name}.log").exists(), name
    for cmd in ("scontrol show job 4412", "scontrol -o show node node8", "command -v scontrol",
                "command -V scontrol", "command -v scontrol >/dev/null && echo ok"):   # a lookup runs nothing
        assert _rg_deny(cmd, rule_home.work) is None, cmd


@pytest.mark.parametrize("word,form", [
    ("sus", "{w} 4412"), ("susp", "{w} 4412"), ("holdu", "{w} 4412"), ("uh", "{w} 4412"), ("req", "{w} 4412"),
    ("rel", "{w} 4412"), ("res", "{w} 4412"), ("requeueh", "{w} 4412"), ("to", "{w} 4412"), ("ho", "{w} 4412"),
    ("u", "{w} 4412"), ("re", "{w} 4412"), ("HOLDU", "{w} 4412"),
    ("up", "{w} JobId=4412 ExcNodeList=node-a01"), ("upd", "{w} JobId=4412 TimeLimit=30"),
    ("u", "{w} JobId=4412 TimeLimit=30"),
])
def test_slurm_nodes_reads_a_shortened_scontrol_action_as_the_actions_it_may_be(rule_home, word, form):
    rule_home.cfg["guards"] = {"slurm": True}
    job = rule_home.fake / "job"
    cmd = "scontrol " + form.format(w=word)
    job.write_text("4412|someone-else|RUNNING\n")
    why = _rg_deny(cmd, rule_home.work)
    assert why and "4412" in why and "not all" in why, (cmd, why)
    why = _rg_deny(f"ssh login '{cmd}'", rule_home.work)
    assert why and "4412" in why, cmd
    job.write_text(f"4412|{rule_home.me}|RUNNING\n")
    if "ExcNodeList" not in cmd:
        assert _rg_deny(cmd, rule_home.work) is None, cmd


@pytest.mark.parametrize("cmd", [
    "scontrol upd NodeName=node8 State=DRAIN Reason=x", "scontrol u NodeName=node8 State=DRAIN Reason=x",
    "scontrol up nodename=node8 state=resume", "scontrol update NodeNam=node8 Sta=DOWN", "scontrol update Nod=node8 State=DRAIN",
    "ssh login 'scontrol up JobId=4412 NodeName=node8 State=DRAIN'", "scontrol update NodeName=node8 S=DRAIN",
    "scontrol update Node=node8 St=DOWN",
])
def test_slurm_nodes_refuses_node_state_updates_by_shortened_action_or_key(rule_home, cmd):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"4412|{rule_home.me}|PENDING\n")
    assert "node's state" in _rg_deny(cmd, rule_home.work), cmd


def test_slurm_nodes_checks_the_owner_of_a_job_named_by_a_shortened_key_or_beside_a_node_key(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|RUNNING\n4412|someone-else|RUNNING\n")
    for cmd in ("scontrol update JobId=77 JobI=4412 TimeLimit=5", "scontrol update Job=4412 TimeLimit=5",
                "scontrol update NodeName=node8 JobId=4412 Weight=2", "scontrol update jobid=4412 Node=node8 Weight=2"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "4412" in why, cmd
    assert _rg_deny("scontrol update JobId=77 TimeLimit=5", rule_home.work) is None
    assert _rg_deny("scontrol update NodeName=node8 Weight=2", rule_home.work) is None   # a node update naming no job


def test_slurm_nodes_refuses_a_scontrol_action_that_comes_from_a_shell_expansion(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text("4412|someone-else|RUNNING\n")
    for cmd in ("scontrol $(echo hold) 4412", "scontrol `echo hold` 4412", "scontrol ${A} 4412", "scontrol $A 4412"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "expansion" in why, cmd
    assert "4412" in _rg_deny("A=hold; scontrol $A 4412", rule_home.work)   # a variable the call sets reads as its value


def test_slurm_nodes_keeps_the_preemption_check_for_a_placement_update_by_shortened_action(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    (rule_home.fake / "jobinfo").write_text(f"JobId=77 UserId={rule_home.me}(1) Partition=mine ReqNodeList=(null) "
                                            "ExcNodeList=node[1-4]\n")
    for cmd in ("scontrol up jobid=77 ExcNodeList=node[1-2]", "scontrol upd JobId=77 Part=mine Exc=",
                "ssh login 'scontrol -o u JobId=77 ExcNodeList=node[1-2]'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "node3" in why and "--exclude" in why, cmd
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|RUNNING\n")
    assert "PENDING" in _rg_deny("scontrol up jobid=77 ExcNodeList=node[1-4]", rule_home.work)   # only a pending job moves
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    assert _rg_deny("scontrol up jobid=77 ExcNodeList=node[1-4]", rule_home.work) is None


@pytest.mark.parametrize("action,option", [("requeue", "Incomplete"), ("requeue", "State=SpecialExit"),
                                           ("requeuehold", "State=SpecialExit"), ("requeuehold", "incomplete"),
                                           ("req", "State=SpecialExit"), ("requeueh", "Incomplete")])
def test_slurm_nodes_skips_a_requeue_option_word_when_it_collects_the_job_ids(rule_home, action, option):
    rule_home.cfg["guards"] = {"slurm": True}
    job = rule_home.fake / "job"
    job.write_text(f"4412|{rule_home.me}|RUNNING\n")
    for cmd in (f"scontrol {action} {option} 4412", f"scontrol {action} 4412 {option}", f"ssh login 'scontrol -o {action} {option} 4412'"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    job.write_text("4412|someone-else|RUNNING\n")
    for cmd in (f"scontrol {action} {option} 4412", f"scontrol {action} 4412 {option}"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "4412" in why and "numeric id" not in why, (cmd, why)


def test_slurm_nodes_refuses_a_preemption_check_the_cluster_cannot_answer(rule_home):
    rule_home.cfg["guards"] = {"slurm": True}
    (rule_home.fake / "scontrol-broken").write_text("")
    (rule_home.fake / "job").write_text(f"77|{rule_home.me}|PENDING\n")
    for cmd in ("sbatch -p mine job.sh", "scontrol update jobid=77 ExcNodeList=node1",
                "ssh login 'scontrol update JobId=77 ExcNodeList=node1'"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and "could not be read" in why and "exited 1" in why and "no stderr" in why, (cmd, why)
    (rule_home.fake / "scontrol-broken").unlink()
    (rule_home.fake / "running").write_text("node3|someone-else|gone\n")   # a partition the table lacks
    assert "could not be read" in _rg_deny("sbatch -p mine job.sh", rule_home.work)


def test_slurm_hostlist_expands_ranges():
    from ttp import ruleguard
    assert ruleguard._hostlist("n[01-03,7],m2,(null)") == ["n01", "n02", "n03", "n7", "m2"]
    assert ruleguard._hostlist("a0[6-9]u[02,08]") == ["a06u02", "a06u08", "a07u02", "a07u08", "a08u02", "a08u08", "a09u02", "a09u08"]


def test_slurm_nodes_stays_off_until_the_project_turns_it_on(rule_home):
    (rule_home.fake / "nodes").write_text("someone-else 4411\n")
    (rule_home.fake / "running").write_text("node3|someone-else|other\n")
    assert _rg_deny("srun -w node7 hostname", rule_home.work) is None
    assert _rg_deny("ssh login 'sbatch -p mine job.sh'", rule_home.work) is None
    assert not (rule_home.fake / "ssh.log").exists()


def test_landing_push_refuses_a_raw_push_to_the_push_branch_and_channel_tags(rule_home):
    rule_home.cfg["delivery"] = {"push_branch": "origin/team/landing", "fast_forward_also": ["team/stable"],
                                 "channel_tags": ["team/release"]}
    for cmd in ("git push origin HEAD:team/landing", "git push -f origin +work:refs/heads/team/stable",
                "git -C repo push origin team/release", "git push --tags origin", "git push --all origin"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and why.startswith("landing_push (delivery.push_branch") and "ttp push" in why, cmd
    assert _rg_deny("git push origin HEAD:team/my-work", rule_home.work) is None
    # No refspec: the current branch decides
    repo = rule_home.work / "repo"
    subprocess.run(["git", "init", "-q", "-b", "team/landing", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "i"], check=True)
    assert _rg_deny("git push origin", repo)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "team/my-work"], check=True)
    assert _rg_deny("git push origin", repo) is None


def test_landing_push_ships_empty_and_lets_every_push_pass(rule_home):
    assert _rg_deny("git push origin HEAD:main", rule_home.work) is None


# One user-ordered entry of each undo shape; none may refuse an everyday command (ruleguard.COMMON_FORMS).
UNDO_SHAPES = {41: "ssh box-a rm -rf /srv/work/soak", 42: "sudo systemctl enable --now box-recovery.timer",
               43: "ssh box-a 'sudo -n bash -s' < /srv/work/a.sh", 44: "bash -c 'rm -f /srv/work/flag'",
               45: "python3 /srv/work/undo.py --apply", 47: "/srv/work/undo-keep.sh", 48: "bash /srv/work/undo-box-a.sh",
               46: "ssh box-a 'sudo bash -s' <<'EOF'\nsystemctl restart box-agent.service\nEOF"}


def _undo_shapes(monkeypatch, extra=()):
    from ttp import machine_ledger
    entries = [{"id": i, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": u} for i, u in UNDO_SHAPES.items()]
    entries += list(extra)
    monkeypatch.setattr(machine_ledger, "changes", lambda aliases=None, open_only=True: entries)
    return entries


def test_user_undo_refuses_each_undo_shape_and_none_of_the_common_commands(rule_home, monkeypatch):
    """A step with no operands (a shell fed a script on stdin) no longer matches every command naming its
    program: its `< file` is matched as a whole path, a bare step only with the same options (and the same
    path, for a script run by path), and an undo with nothing distinctive is not matched at all (fails open)."""
    from ttp import ruleguard
    bare = {"id": 49, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": "cat | ssh box-a 'sudo -n bash -s'"}
    _undo_shapes(monkeypatch, [bare])
    for cmd in ruleguard.COMMON_FORMS + ("bash -s < /srv/work/a.sh.bak", "bash -s < /srv/work", "bash x.sh /",
                                        "python3 /srv/work/undo.py.orig --apply", "rm -f /srv/work/flag-2", "/opt/other/undo-keep.sh", "cat /srv/work/undo-keep.sh",
                                        "ttp machines change add box-a k --undo 'ssh box-a rm /srv/work/tmp' --expires 1h",
                                        "ttp machines change add box-a k --undo \"ssh box-a 'sudo -n bash -s' < /srv/work/b.sh\"",
                                        "ssh box-a 'sudo bash -x' <<'EOF'\nsystemctl status box-agent.service\nEOF"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for i, undo in UNDO_SHAPES.items():
        why = _rg_deny(undo, rule_home.work)
        assert why and f"#{i} " in why, undo
    for cmd in ("ssh box-b sudo bash -s < /srv/work/a.sh", "bash /srv/work/a.sh", "sh -c 'bash -s < /srv/work/a.sh'"):
        assert "#43 " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    for cmd in ("sh /srv/work/undo-keep.sh", "ssh box-a sudo /srv/work/undo-keep.sh"):
        assert "#47 " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    multi = {51: "rm -rf /srv/work/x; bash -s < /srv/work/b.sh", 52: "cat /srv/work/c.sh | ssh box-a 'sudo -n bash -s'",
             53: "ssh box-a 'rm -rf /srv/work/y && sudo bash -s' < /srv/work/d.sh",
             54: "ttp machines add box-a --unshared --no-ssh-check", 55: "sh -s < /srv/work/e.sh; sh -s < /srv/work/f.sh",
             56: "ssh box-a 'sudo -n sh -s' < \"/srv/work/g.sh\"",
             57: "ssh box-a 'sudo python3 -' <<'EOF'\nimport shutil\nshutil.rmtree('/srv/work/z')\nEOF"}
    _undo_shapes(monkeypatch, [{"id": i, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": u}
                               for i, u in multi.items()])
    for i, undo in multi.items():   # the stdin file feeds its own step; the other steps match by their operands
        assert f"#{i} " in (_rg_deny(undo, rule_home.work) or ""), undo
    for cmd in ("cat /srv/work/c.sh; bash -s < /srv/work/other.sh", "ssh box-a 'sudo bash -s' < /srv/work/d.sh",
                "ttp machines change add box-a 'kept' --undo 'ttp machines remove box-a' --expires 7d",
                "python3 - <<'EOF'\nfrom pathlib import Path\np = Path('scripts/a.py')\np.write_text(p.read_text())\nEOF"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for text in ("ssh box-a 'sudo rm -rf /srv/<user>/<dir>'", "ssh box-a 'sudo rm -rf /srv/<dev node N>'"):
        assert ruleguard.undo_steps(text)[0][1] == (), "a placeholder is no file"
    assert not ruleguard.undo_guarded(bare) and ruleguard.undo_guarded(bare, guardable=False)
    assert _rg_deny(bare["undo"], rule_home.work) is None, "nothing distinctive to match: fails open"


# Undos whose steps hold `;`, `|` or `&` (a sed script, inline code, a quoted pipeline) or free text.
SEPARATOR_UNDOS = {61: "ssh box-a 'sudo sed -i \"/keep-a/d;/keep-b/d\" /etc/box/list.conf'",
                   62: "python3 -c \"import sys;sys.path.insert(0,'/srv/work');import undo;undo.run()\"",
                   63: "ssh box-a 'crontab -l | sed \"s|^#held# ||\" | crontab -'",
                   64: "bash /srv/work/undo.sh (only the first unit, stepped 1.2->1.1 V with a check per step)",
                   65: "move /srv/work data back first; then sudo umount UUID=abc-123"}


def _ledger_of(monkeypatch, undos):
    """A ledger holding one user-ordered entry per undo, and no other."""
    from ttp import machine_ledger
    entries = [{"id": i, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": u} for i, u in undos.items()]
    monkeypatch.setattr(machine_ledger, "changes", lambda aliases=None, open_only=True: entries)


def test_user_undo_matches_the_script_a_shell_runs_only_as_itself(rule_home, monkeypatch):
    """A folder never stands for the script an interpreter step runs, nor for a shell a later word: a `/` or parent
    folder later in the same line (prose in a heredoc a program reads, a script's argument) or the script's path
    after a shell running something else runs no undo, while running the script itself, here, over ssh, fed on
    stdin or through sh -c or a shell's heredoc, stays refused."""
    _undo_shapes(monkeypatch)
    hand_off = ("python3 - <<'PY'\nimport json, os\njson.dump({'summary': 'box-b and box-c done, bash checks rerun on box-b"
                " only, entries 12 and 13 stay, the other project entry 77 / its undo untouched'},"
                " open(os.environ['TTP_RUN_DIR'] + '/result.json', 'w'))\nPY")
    for cmd in (hand_off, "bash /srv/work/run.sh --root /srv", "sh /srv/work", "bash /",
                "python3 - <<'PY'\nprint('bash checks on box-b, see /srv/work/undo-box-a.sh')\nPY",
                "python3 /srv/work/other.py --root /srv --apply"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    s = "/srv/work/undo-box-a.sh"
    for cmd in (f"bash {s}", f"sudo -n bash {s}", f"bash -x {s} --now", "bash //srv/work/undo-box-a.sh",
                f"ssh box-a bash {s}", f"ssh box-a 'sudo bash {s}'", f"ssh box-a bash -s < {s}", f"sh -c 'bash {s}'",
                f"bash <<'E'\nbash {s}\nE", f"python3 - <<'PY'\nimport subprocess\nsubprocess.run('bash {s}', shell=True)\nPY"):
        assert "#48 " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    assert "#45 " in (_rg_deny("python3 -u /srv/work/undo.py --apply", rule_home.work) or "")


def test_user_undo_refuses_an_exact_replay_of_an_undo_whose_steps_hold_separators_or_free_text(rule_home, monkeypatch):
    """A step's words are cut where the replay's parts are cut, so a sed script, inline code, a quoted pipeline
    or free text in an undo is refused when replayed as written, and no everyday command is refused."""
    from ttp import ruleguard
    _ledger_of(monkeypatch, SEPARATOR_UNDOS)
    for i, undo in SEPARATOR_UNDOS.items():
        assert f"#{i} " in (_rg_deny(undo, rule_home.work) or ""), undo
    for cmd in ruleguard.COMMON_FORMS + ("bash /srv/work/undo.sh", "sed -i /other/d /etc/box/list.conf", "crontab -l",
                                         "python3 -c 'import sys; print(sys.version)'", "sed -i '/keep-a/d' /etc/other.conf",
                                         "python3 -c 'import sys;sys.path.insert(0, \"/x\")'"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd


def test_user_undo_matches_the_verb_chain_as_a_run_and_the_operands_as_a_set(rule_home, monkeypatch):
    """Options before or between the verbs, a second target and a sudo prefix do not hide the undo; the same
    program with another verb, or `machines add` for `machines change add`, is not it."""
    from ttp import ruleguard
    undos = {71: "systemctl disable box-recovery.timer", 72: "ttp --x machines change add box-z"}
    _ledger_of(monkeypatch, undos)
    for cmd in ("systemctl disable box-recovery.timer", "sudo systemctl disable box-recovery.timer",
                "systemctl disable --now box-recovery.timer", "systemctl --now disable box-recovery.timer",
                "ssh -o BatchMode=yes box-a systemctl disable box-recovery.timer",
                "systemctl -H box-a disable box-recovery.timer", "systemctl disable other.timer box-recovery.timer"):
        assert "#71 " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    for cmd in ("ttp machines change add box-z", "ttp --y machines change add box-z", "ttp -q --z machines change add box-z"):
        assert "#72 " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    for cmd in ("systemctl enable box-recovery.timer", "systemctl status box-recovery.timer", "ttp machines add box-z",
                "ttp --x machines add box-z", *ruleguard.COMMON_FORMS):
        assert _rg_deny(cmd, rule_home.work) is None, cmd


def test_user_undo_matches_a_bare_step_by_its_feed_and_a_stdin_file_by_its_own_redirect_or_script(rule_home, monkeypatch):
    """A bare `bash -s` fed by a pipe or heredoc in the undo needs the same feed in the command; its stdin file
    is matched only as the part's own `< file` or the script a shell runs, not as a word of `bash -n`, `bash -c`
    or `cat`."""
    from ttp import ruleguard
    undos = {81: "cat /srv/work/c.sh | ssh box-a 'sudo -n bash -s'",
             82: "ssh box-a 'sudo bash -s' <<'EOF'\nsystemctl restart box-agent.service\nEOF",
             83: "ssh box-a 'sudo -n bash -s' < /srv/work/a.sh"}
    _ledger_of(monkeypatch, undos)
    for i, undo in undos.items():
        assert f"#{i} " in (_rg_deny(undo, rule_home.work) or ""), undo
    for cmd in ("ssh box-b sudo bash -s < /srv/work/a.sh", "bash /srv/work/a.sh", "bash -x /srv/work/a.sh",
                "cat /srv/work/c.sh | ssh box-a 'sudo -n bash -s'"):
        assert _rg_deny(cmd, rule_home.work), cmd
    for cmd in ("cat /srv/work/c.sh; ssh box-a 'sudo -n bash -s'", "ssh box-a 'sudo bash -s'; systemctl restart box-agent.service",
                "bash -n /srv/work/a.sh", "bash -lc 'cat /srv/work/a.sh'", "ssh box-a bash -c 'sha256sum /srv/work/a.sh'",
                "cat /srv/work/a.sh; ssh box-a 'sudo -n bash -s'", *ruleguard.COMMON_FORMS):
        assert "#8" not in (_rg_deny(cmd, rule_home.work) or ""), cmd
    for cmd in ("bash /srv/work/a.sh -n 3", "bash /srv/work/a.sh -c x", "bash -o pipefail /srv/work/a.sh"):
        assert "#83 " in (_rg_deny(cmd, rule_home.work) or ""), cmd


def test_guards_selftest_user_undo_names_each_entry_and_common_command_it_refuses(rule_home, monkeypatch, capsys):
    from ttp import cli, ruleguard
    _undo_shapes(monkeypatch)
    with pytest.raises(SystemExit) as e:
        cli.main(["guards", "--selftest", "user_undo"])
    assert e.value.code == 0 and f"against {len(UNDO_SHAPES)} guarded entries" in capsys.readouterr().out
    monkeypatch.setattr(ruleguard, "COMMON_FORMS", ruleguard.COMMON_FORMS + ("python3 /srv/work/undo.py --apply",))
    with pytest.raises(SystemExit) as e:
        cli.main(["guards", "--selftest", "user_undo"])
    assert e.value.code == 1 and "FAIL entry #45 refuses `python3 /srv/work/undo.py --apply`" in capsys.readouterr().out


def test_user_undo_refuses_replaying_the_undo_of_a_user_ordered_change(rule_home, monkeypatch):
    from ttp import machine_ledger
    entries = [{"id": 7, "user_msg": 42, "undo": "sudo systemctl enable --now box-recovery.timer"},
               {"id": 8, "undo": "sudo rm /etc/box/drop-in.conf"}]
    monkeypatch.setattr(machine_ledger, "changes", lambda open_only=True: entries)
    why = _rg_deny("ssh box 'sudo systemctl  enable --now \"box-recovery.timer\"'", rule_home.work)
    assert why and why.startswith("user_undo") and "7" in why
    assert _rg_deny("ssh box sudo rm /etc/box/drop-in.conf", rule_home.work) is None   # not user-ordered
    assert _rg_fired(rule_home.run) == ["user_undo"]



def test_user_undo_guards_where_the_undo_runs_and_refuses_when_it_cannot_tell(rule_home, monkeypatch):
    """An entry guards its alias's machine and this ledger's host, unless it says where its undo runs (its
    `undo_on`, or an undo that is `ssh <alias> ...`): run elsewhere in the list it passes; run where it is
    guarded, or on a target the list cannot name, it is refused, and the refusal names --undo-on."""
    import json
    from ttp import project
    (project.HOME_DIR / "machines.json").write_text(json.dumps({"machines": {
        "box-a": {"hostname": "box-a.example.net"}, "box-b": {"hostname": "box-b.example.net"}, "box-c": {}}}))
    entries = [{"id": 61, "alias": "box-b", "what": "kept", "user_msg": 5, "undo": "sudo sysctl -w vm.swappiness=60"},
               {"id": 62, "alias": "box-b", "what": "kept", "user_msg": 5, "undo": "sudo rm /etc/sysctl.d/90-box.conf",
                "undo_on": "box-b"},
               {"id": 63, "alias": "box-b", "what": "kept", "user_msg": 5, "undo": "ssh box-b sudo rm /etc/fan.conf"},
               {"id": 64, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": "sudo rm /etc/sysctl.d/91-a.conf"}]
    monkeypatch.setattr("ttp.machine_ledger.changes", lambda aliases=None, open_only=True: entries)
    monkeypatch.setenv("TTP_HOST", "box-a")   # this ledger's host
    for cmd in ("sudo rm /etc/sysctl.d/90-box.conf", "timeout 60 sudo rm /etc/sysctl.d/90-box.conf",   # undo_on box-b
                "sudo rm /etc/fan.conf",   # its undo runs on box-b over ssh
                "ssh box-c sudo sysctl -w vm.swappiness=60", "ssh me@box-c 'sudo rm /etc/sysctl.d/91-a.conf'",
                "ssh box-b.example.net sudo rm /etc/sysctl.d/91-a.conf"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for cmd, i in (("sudo sysctl -w vm.swappiness=60", 61),   # a bare undo may run here: it stays refused
                   ("ssh box-b sudo sysctl -w vm.swappiness=60", 61),
                   ("ssh me@box-b.example.net 'sudo rm /etc/sysctl.d/90-box.conf'", 62),
                   ("ssh box-b sudo rm /etc/fan.conf", 63),
                   ("sudo rm /etc/sysctl.d/91-a.conf", 64),   # a local entry, run here
                   ("ssh box-z sudo rm /etc/sysctl.d/90-box.conf", 62),   # not in the list
                   ("sbatch --wrap 'sudo rm /etc/sysctl.d/90-box.conf'", 62),   # a node no word names
                   ("pdsh -w b1 sudo rm /etc/fan.conf", 63),   # a launcher's target, by a name not listed
                   ("ttp detach --remote box-b fix -- sudo rm /etc/sysctl.d/90-box.conf", 62)):   # names the machine
        assert f"#{i} " in (_rg_deny(cmd, rule_home.work) or ""), cmd
    assert "--undo-on" in _rg_deny("sudo sysctl -w vm.swappiness=60", rule_home.work)
    monkeypatch.setenv("TTP_HOST", "box-q")   # this machine not in the list
    assert "#62 " in (_rg_deny("sudo rm /etc/sysctl.d/90-box.conf", rule_home.work) or "")


def test_user_undo_matches_only_the_machine_and_path_of_the_change(rule_home, monkeypatch):
    """Only the commands that run an undo step say where it runs (a `cd`, `df` or `rm` of another path beside an
    ssh runs none),
    and a path joined to an expansion names an unknown folder, never `/`: cleanup of other files on another box
    passes, while a replay of the undo on its own machine stays refused."""
    import json
    from ttp import project
    (project.HOME_DIR / "machines.json").write_text(json.dumps({"machines": {
        "box-a": {"hostname": "box-a.example.net"}, "box-b": {}, "box-c": {}}}))
    drop = "/etc/systemd/system/svc.service.d/zz-old.conf"
    entries = [{"id": 71, "alias": "box-b", "what": "kept", "user_msg": 5,
                "undo": f"ssh 10.0.0.14 'sudo rm {drop}; sudo systemctl daemon-reload'"},
               {"id": 72, "alias": "box-a", "what": "kept", "user_msg": 5, "undo": "sudo rm -f /etc/app/warm-skip"},
               {"id": 73, "alias": "box-b", "what": "kept", "user_msg": 5,
                "undo": "ssh 10.0.0.14 sudo rm -f /etc/x.conf; ssh 10.0.0.15 sudo rm -f /etc/y.conf"},
               {"id": 74, "alias": "box-a", "what": "kept", "user_msg": 5,
                "undo": "sudo rm -f /etc/app/x.conf; sudo systemctl restart app"}]
    monkeypatch.setattr("ttp.machine_ledger.changes", lambda aliases=None, open_only=True: entries)
    monkeypatch.setenv("TTP_HOST", "box-a")
    cleanup = ("set -eu; df -h /data | tail -1; B=/data/me/moved; for n in a b; do rm -rf \"${B:?}/$n\"; done; "
               "sudo -n rm -f /etc/systemd/system/svc.service.d/zz-new.conf; sudo -n systemctl daemon-reload")
    for cmd in (f"cd /srv; ssh box-c 'sudo rm {drop}; sudo systemctl daemon-reload'",
                f"ttp lock --cpu box-c -- ssh -o BatchMode=yes box-c 'sudo rm {drop}; sudo systemctl daemon-reload'",
                f"cd /srv; ttp lock --cpu box-c -- ssh -o BatchMode=yes box-c '{cleanup}'",
                "rm -f /tmp/x; ssh box-c sudo rm -f /etc/app/warm-skip",
                f"rm -f /tmp/scratch.log; ssh box-c 'sudo rm {drop}; sudo systemctl daemon-reload'",
                f"sudo systemctl daemon-reload; ssh box-c 'sudo rm {drop}; sudo systemctl daemon-reload'",
                'rm -rf "${B:?}/$n"', 'sudo rm -rf "${D}/etc/app"', 'rm -rf "$(pwd)/etc"', "rm -rf `pwd`/etc"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    for cmd, i in ((f"cd /srv; ssh box-b 'sudo rm {drop}; sudo systemctl daemon-reload'", 71),
                   (f"cd /srv; sudo rm {drop}; sudo systemctl daemon-reload", 71),
                   ("cd /tmp; sudo rm -f /etc/app/warm-skip", 72), ("ssh box-a sudo rm -f /etc/app/warm-skip", 72),
                   ("ssh box-a sudo rm -rf /etc", 72), ("ssh 10.0.0.14 sudo rm -f /etc/x.conf; ssh 10.0.0.15 sudo rm -f /etc/y.conf", 73),
                   ("sudo rm -f /etc/app/x.conf; ssh box-c sudo systemctl restart app", 74), ("sudo rm -rf /etc/app", 72)):
        assert f"#{i} " in (_rg_deny(cmd, rule_home.work) or ""), cmd


def test_user_undo_refuses_only_a_command_that_runs_the_undo_compared_by_whole_paths(rule_home, monkeypatch):
    """The undo's own commands, run here, over ssh or read by a shell, are refused, and so is removing a
    parent of its path; text that only records or quotes the undo (a `--undo` value, a heredoc of notes,
    echoed data) passes, and so does a sub-folder or a sibling sharing a name prefix."""
    from ttp import machine_ledger
    entries = [{"id": 31, "alias": "box-a", "what": "scratch folder for the soak run", "user_msg": 5,
                "undo": "ssh box-a rm -rf /srv/work/soak"}]
    monkeypatch.setattr(machine_ledger, "changes", lambda aliases=None, open_only=True: entries)
    for cmd in ("ssh box-a rm -rf /srv/work/soak",
                "ssh box-a 'sudo rm -rf /srv/work/soak/'",
                # a shell drops backslash escapes and joins a continued line
                "ssh box-a \\rm -rf /srv/work/soak",
                'ssh box-a "\\rm -rf /srv/work/soak"',
                "ssh box-a r\\m -rf /srv/work/soak",
                "ssh box-a rm -rf /srv/work/soak\\;",
                "ssh box-a rm -rf /srv/work/soak\\&\\&true",
                "ssh box-a rm -rf \\\n/srv/work/soak",
                "/opt/bin/ttp machines change add box-a x; ssh box-a rm -rf /srv/work/soak",
                "ssh box-a rm -r -f /srv/work",
                "ssh box-a rm -rf --no-preserve-root /",
                "ssh box-a rm -rf //srv/work",
                "ssh box-a rm -rf -- /srv/work/soak",
                "ssh box-a 'rm -rf /srv/work/*'",
                "ssh box-a bash <<'EOF'\nrm -rf /srv/work/soak\nEOF",
                "echo 'rm -rf /srv/work/soak' | ssh box-a",
                "printf 'rm -rf /srv/work/soak\\n' | ssh box-a bash",
                # a program that runs the text it is given: inline code, a stdin script, a launcher
                "python3 -c \"import subprocess; subprocess.run('ssh box-a rm -rf /srv/work/soak', shell=True)\"",
                "python3 -c \"import subprocess; subprocess.run(['ssh', 'box-a', 'rm', '-rf', '/srv/work/soak'])\"",
                "python3 - <<'EOF'\nimport subprocess\nsubprocess.run('ssh box-a rm -rf /srv/work/soak', shell=True)\nEOF",
                "timeout 60 node -e \"require('child_process').execSync('ssh box-a rm -rf /srv/work/soak')\"",
                'sbatch --wrap "ssh box-a rm -rf /srv/work/soak"',
                "ttp devq submit -- ssh box-a rm -rf /srv/work/soak",
                "su -c 'ssh box-a rm -rf /srv/work/soak' worker",
                "tmux new-session -d 'ssh box-a rm -rf /srv/work/soak'",
                "systemd-run --user ssh box-a rm -rf /srv/work/soak",
                "salloc ssh box-a rm -rf /srv/work/soak",
                "docker exec c1 ssh box-a rm -rf /srv/work/soak",
                "busybox sh -c 'ssh box-a rm -rf /srv/work/soak'",
                "/opt/bin/ttp devq submit -- ssh box-a rm -rf /srv/work/soak",
                "cat > /tmp/u.sh <<'E'\nssh box-a rm -rf /srv/work/soak\nE\nbash /tmp/u.sh",
                # a recorded --undo value passes only itself, not a run beside it
                'ttp machines change edit 31 --undo "ssh box-a rm -rf /srv/work/soak" && ssh box-a rm -rf /srv/work/soak',
                'ttp machines change add box-a x --undo "$(ssh box-a rm -rf /srv/work/soak)"',
                "ttp machines change add box-a x --undo 'ssh box-a rm -rf /srv/work/soak'; "
                "sh -c \"$1\" --undo 'ssh box-a rm -rf /srv/work/soak'"):
        assert _rg_deny(cmd, rule_home.work), cmd
    for cmd in ('ttp machines change add box-a "soak run-2 folder" --undo "ssh box-a rm -rf /srv/work/soak/run-2"'
                " --expires 2h",
                "cat >> notes.md <<'EOF'\nrecorded: ssh box-a rm -rf /srv/work/soak/run-2\nEOF",
                "cat >> notes.md <<'EOF'\nchange 31 undo: ssh box-a rm -rf /srv/work/soak\nEOF",
                "echo 'change 31 undo: ssh box-a rm -rf /srv/work/soak' >> notes.md",
                "printf '%s\\n' 'undo: ssh box-a rm -rf /srv/work/soak' >> notes.md",
                "git commit -qm 'record the undo: ssh box-a rm -rf /srv/work/soak'",
                "python3 -c \"import subprocess; subprocess.run('ssh box-a rm -rf /srv/work/soak/run-2', shell=True)\"",
                'sbatch --wrap "ssh box-a ls /srv/work/soak"',
                'ttp machines change edit 31 --undo "ssh box-a rm -rf /srv/work/soak"',
                'ttp machines change add box-a "sibling" --undo "ssh box-a rm -rf /srv/work/soak-2" --expires 2h',
                "cat >> notes.md <<'EOF'\nundo of the sibling: ssh box-a rm -rf /srv/work/soak-2\nEOF",
                # an rm and a parent path in different commands run no undo
                "rm -f /tmp/a.txt; ls /", "rm -f /tmp/a.txt\nls /", "bash <<'E'\nrm -f /tmp/a\nls /srv\nE", "git rm -q old.py && ls /srv/work", "ssh box-a 'rm -f /tmp/x.log; df -h /'",
                "/opt/bin/ttp machines change add box-a x --undo 'ssh box-a rm -rf /srv/work/soak'",
                "ssh box-a rm -rf /srv/work/soak/run-2",
                "ssh box-a rm -rf \\\n/srv/work/soak/run-2",
                "ssh box-a rm -rf /srv/work/soak-old",
                "ssh box-a ls /srv/work/soak"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd


def test_user_undo_reads_a_literal_backslash_n_as_both_a_line_break_and_an_escaped_n(rule_home, monkeypatch):
    from ttp import machine_ledger, ruleguard
    entries = [{"id": 32, "alias": "box-a", "what": "scratch folder", "user_msg": 5,
                "undo": "ssh box-a rm -rf /srv/run"}]
    monkeypatch.setattr(machine_ledger, "changes", lambda aliases=None, open_only=True: entries)
    for cmd in ("ssh box-a rm -rf /srv/ru\\n",   # the shell reads the escaped n: /srv/run
                "ssh box-a rm -rf /srv/ru\\n; echo done",
                "printf 'true\\nssh box-a rm -rf /srv/run' | bash"):   # a program reads the line break
        assert ruleguard.undo_refusal(cmd), cmd
    assert ruleguard.undo_refusal("ssh box-a rm -rf /srv/ru") is None
    assert ruleguard.undo_refusal("echo 'ssh box-a rm -rf /srv/ru\\n'") is None


def test_user_undo_refusal_names_the_change_its_alias_and_text(rule_home, monkeypatch):
    from ttp import machine_ledger
    entries = [{"id": 31, "alias": "box-a", "what": "scratch folder for the soak run", "user_msg": 5,
                "undo": "ssh box-a rm -rf /srv/work/soak"}]
    monkeypatch.setattr(machine_ledger, "changes", lambda aliases=None, open_only=True: entries)
    why = _rg_deny("ssh box-a rm -rf /srv/work/soak", rule_home.work)
    assert why.startswith("user_undo") and "#31" in why and "box-a" in why \
        and "scratch folder for the soak run" in why and "--order-ends" in why


def _rg_ordered(env, text):
    """A project, a machine and the user's logged message `text` (its id)."""
    from ttp import machines as mm
    p = make(env)
    mm.add("box-a", tags="device")
    return p, p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', ?)", (time.time(), text))


def test_user_undo_stays_refused_until_the_end_the_users_order_named_has_passed(env, monkeypatch, capsys):
    """A user-ordered change's undo is refused with no order end, and while its recorded order end has not
    passed, even once its --expires has; its owner's daemon stamps the end once its time passes, and the undo
    may run then. Recording the end on an entry already made (edit) works the same way."""
    from ttp import cli, machine_ledger as ml, ruleguard
    p, msg = _rg_ordered(env, "Turn the recovery timer off until the soak is done, then back on.")
    now = time.time()
    undo = "sudo systemctl enable --now box-recovery-{}.timer"   # one per entry: a closed entry keeps its guard

    def refused(t, n):
        ml.Probes(p, log=lambda m: None).tick(t)
        return ruleguard.undo_refusal(f"ssh box-a '{undo.format(n)}'")

    bare = ml.add_change("box-a", "recovery timer off", undo.format(1), p.name, expires=now + 60, now=now,
                         extra={"user_msg": msg})
    assert str(bare["id"]) in refused(now + 120, 1), "no order end: refused, expiry or not"
    assert "--order-ends" in refused(now + 120, 1), "the refusal says how to record the order end"
    timed = ml.add_change("box-a", "recovery timer off", undo.format(2), p.name, expires=now + 60, now=now,
                          extra={"user_msg": msg}, project=p,
                          order_end={"words": "until the soak is done", "at": now + 3600})
    assert timed["order_end"]["at"] == now + 3600
    assert refused(now + 120, 2), "its --expires passed, its order end has not"
    assert refused(now + 3601, 2) is None, "the order end passed and was stamped"
    assert refused(now + 3601, 1), "the entry with no order end stays refused"
    got = next(c for c in ml.changes() if c["id"] == timed["id"])
    assert got["order_ended_at"] and "passed" in got["order_end_evidence"]
    late = ml.add_change("box-a", "recovery timer off", undo.format(3), p.name, expires=now + 60, now=now,
                         extra={"user_msg": msg})
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["machines", "change", "edit", str(late["id"]), "--order-ends", "until the soak is done",
              "--order-end-at", "10m"])
    at = next(c for c in ml.changes() if c["id"] == late["id"])["order_end"]["at"]
    assert "edited" in capsys.readouterr().out and refused(at - 1, 3) and refused(at + 1, 3) is None


def test_user_undo_lifts_once_the_order_end_probe_exits_0(env):
    from ttp import ends, machine_ledger as ml, ruleguard
    p, msg = _rg_ordered(env, "keep the fan floor raised until the burn-in run finishes")
    flag = p.base / "burn-in-done"
    now = time.time()
    undo = "fanctl reset --floor default"
    c = ml.add_change("box-a", "fan floor raised", undo, p.name, expires=now + 60, now=now, extra={"user_msg": msg},
                      project=p, order_end={"words": "until the burn-in run finishes", "probe": f"test -e {flag}"})
    stopped = ml.Probes(p, log=lambda m: None)   # a daemon stopping leaves no order-end probe running unwatched
    stopped._order_ends(now)
    assert stopped._oprocs
    stopped.stop()
    assert not stopped._oprocs
    probes = ml.Probes(p, log=lambda m: None)

    def probe_round(t):
        probes._order_ends(t)
        probes._oprocs[c["id"]][0].wait(timeout=30)
        probes._order_ends(t + 1)
        return ruleguard.undo_refusal(undo)

    every = ends.PROBE_EVERY_S
    assert probe_round(now) and probe_round(now + every), "its probe says not yet, past its --expires too"
    flag.touch()
    assert probe_round(now + 2 * every) is None
    assert "probe exited 0" in next(x for x in ml.changes() if x["id"] == c["id"])["order_end_evidence"]


def test_order_ends_words_not_in_the_users_message_or_an_unreadable_one_are_refused(env):
    from ttp import machine_ledger as ml
    p, msg = _rg_ordered(env, "pin the clocks low until the thermal test is over")
    now = time.time()
    end = {"words": "until the thermal test is over", "at": now + 3600}
    base = dict(expires=now + 60, now=now, project=p)
    for kw, why in (({"extra": {"user_msg": msg}, "order_end": {**end, "words": "until tomorrow morning"}},
                     "not in the user's own words"),
                    ({"extra": {"user_msg": msg + 99}, "order_end": end}, "cannot be read"),
                    ({"extra": {"user_msg": msg}, "order_end": end, "project": None}, "cannot be read"),
                    ({"order_end": end}, "only on a user-ordered change"),
                    ({"extra": {"user_msg": msg}, "order_end": {**end, "probe": "test -e /x"}}, "one of"),
                    ({"extra": {"user_msg": msg}, "order_end": {"at": now + 3600}}, "one of")):
        with pytest.raises(ValueError, match=why):
            ml.add_change("box-a", "clocks pinned", "clk reset", p.name, **{**base, **kw})
    c = ml.add_change("box-a", "clocks pinned", "clk reset", p.name, extra={"user_msg": msg}, **base)
    with pytest.raises(ValueError, match="not in the user's own words"):
        ml.edit_change(c["id"], p.name, project=p, order_end={**end, "words": "until the weekend is over"})
    assert "order_end" not in next(x for x in ml.changes() if x["id"] == c["id"])
    with pytest.raises(ValueError, match="no machine change"):
        ml.edit_change(c["id"] + 99, p.name, project=p, order_end=end)
    # an end that passed long before it is recorded (an older entry) is taken as passed now, never refused
    ml.edit_change(c["id"], p.name, project=p, now=now, order_end={**end, "at": "2000-01-01T00:00Z"})
    assert next(x for x in ml.changes() if x["id"] == c["id"])["order_end"]["at"] == now


def test_order_ends_may_cite_a_later_message_newer_than_the_change_and_records_it(env, monkeypatch, capsys):
    """`--order-end-msg`: a later user message that ended the order is cited instead of the change's own one;
    the words are checked against it, it must be newer than the change, the entry records it and, alone, it ends
    the order at its time. The change's own message keeps working."""
    from ttp import cli, machine_ledger as ml, ruleguard
    p, msg = _rg_ordered(env, "Keep the fan floor raised on box-a.")
    now = time.time()
    undo = "fanctl reset --floor default-{}"
    c = ml.add_change("box-a", "fan floor raised", undo.format(1), p.name, expires=now + 60, now=now,
                      extra={"user_msg": msg})
    later = p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', ?)",
                   (now + 10, "The burn-in is done, put the fan floor back to default."))
    older = p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', ?)",
                   (now - 10, "The burn-in is done, put the fan floor back to default."))
    words = "put the fan floor back to default"
    for oe, why in (({"words": words, "msg": older}, "not newer than the change"),
                    ({"words": "leave it raised", "msg": later}, "not in the user's own words of message"),
                    ({"words": words, "msg": later + 99}, "cannot be read"),
                    ({"words": words}, "one of")):
        with pytest.raises(ValueError, match=why):
            ml.edit_change(c["id"], p.name, project=p, now=now + 20, order_end=oe)
    with pytest.raises(ValueError, match="not in the user's own words"):   # the change's own message has no end
        ml.edit_change(c["id"], p.name, project=p, now=now + 20, order_end={"words": words, "at": now + 30})
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["machines", "change", "edit", str(c["id"]), "--order-ends", words, "--order-end-msg", str(later)])
    assert "edited" in capsys.readouterr().out
    got = next(x for x in ml.changes() if x["id"] == c["id"])["order_end"]
    assert got["msg"] == later and got["at"] == pytest.approx(now + 10)
    ml.Probes(p, log=lambda m: None).tick(now + 20)
    ended = next(x for x in ml.changes() if x["id"] == c["id"])
    assert f"message #{later}" in ended["order_end_evidence"]
    assert ruleguard.undo_refusal(f"ssh box-a '{undo.format(1)}'") is None
    # on add, the later message must be newer than the change's start: --since backdates it
    late = {"words": words, "msg": later}
    with pytest.raises(ValueError, match="not newer than the change"):
        ml.add_change("box-a", "fan floor raised", undo.format(3), p.name, expires=now + 60, now=now + 20,
                      extra={"user_msg": msg}, project=p, order_end=late)
    back = ml.add_change("box-a", "fan floor raised", undo.format(3), p.name, expires=now + 60, now=now + 20,
                         since=now, extra={"user_msg": msg}, project=p, order_end=late)
    assert back["order_end"]["msg"] == later
    # the change's own message: as before, no `msg` recorded
    own = ml.add_change("box-a", "fan floor raised", undo.format(2), p.name, expires=now + 60, now=now,
                        extra={"user_msg": later}, project=p, order_end={"words": words, "at": now + 30, "msg": later})
    assert own["order_end"] == {"words": words, "at": now + 30}



def test_order_ends_reads_a_relayed_owner_order_of_the_change_itself_in_agent_mode_only(env):
    """A change resting on the owner's order relayed by the owner's agent (its words only in the row's context)
    takes an order end from those words with coordinator.agent_orders_as_user on, and only then; a plain user
    message's own words count either way."""
    from ttp import machine_ledger as ml
    p, plain = _rg_ordered(env, "Hold the fan floor raised on box-a until the burn-in is done.")
    relayed = p.db.x("INSERT INTO messages(ts, direction, kind, text, context) VALUES (?, 'in', 'finding', '', ?)",
                     (time.time(), "The owner says: keep the fan floor raised until the burn-in is done."))
    now = time.time()
    end = {"words": "until the burn-in is done", "at": now + 3600}

    def record(msg, **oe):
        c = ml.add_change("box-a", "fan floor raised", "fanctl reset --floor default", p.name, expires=now + 60,
                          now=now, extra={"user_msg": msg})
        return ml.edit_change(c["id"], p.name, project=p, now=now, order_end={**end, **oe})

    with pytest.raises(ValueError, match="cannot be read"):
        record(relayed)
    assert record(plain)
    p.set_config("coordinator.agent_orders_as_user", True)
    assert record(relayed)
    with pytest.raises(ValueError, match="not in the user's own words"):
        record(relayed, words="until the weekend is over")
    assert record(plain)


def test_change_edit_measures_a_later_message_from_since_and_records_undo_on(env, monkeypatch, capsys):
    """A backdated entry's --order-end-msg needs to be newer than its `since` only; `--undo-on` records the
    machine its undo runs on (a known alias only) and who set it."""
    from ttp import cli, machine_ledger as ml
    p, msg = _rg_ordered(env, "Keep the fan floor raised on box-a.")
    now = time.time()
    c = ml.add_change("box-a", "fan floor raised", "fanctl reset --floor default", p.name, expires=now + 60, now=now,
                      since=now - 30, extra={"user_msg": msg})
    later = p.db.x("INSERT INTO messages(ts, direction, kind, text) VALUES (?, 'in', 'user', ?)",
                   (now - 10, "The burn-in is done, put the fan floor back to default."))
    ml.edit_change(c["id"], p.name, project=p, now=now + 20,
                   order_end={"words": "put the fan floor back to default", "msg": later})
    with pytest.raises(ValueError, match="no machine"):
        ml.edit_change(c["id"], p.name, undo_on="box-zz", now=now + 20)
    monkeypatch.setenv("TTP_TASK", "7")   # a task's run cannot free a user-ordered undo
    with pytest.raises(ValueError, match="coordinator's or the user's"):
        ml.edit_change(c["id"], p.name, undo_on="box-a", now=now + 20)
    monkeypatch.delenv("TTP_TASK")
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["machines", "change", "edit", str(c["id"]), "--undo-on", "BOX-A"])
    assert "edited" in capsys.readouterr().out
    got = next(x for x in ml.changes() if x["id"] == c["id"])
    assert (got["undo_on"], got["undo_on_by"], got["order_end"]["msg"]) == ("box-a", f"{p.name} (user)", later)

def test_user_undo_leaves_a_change_that_is_not_user_ordered_unchanged(env):
    from ttp import machine_ledger as ml, ruleguard
    p, _ = _rg_ordered(env, "anything")
    now = time.time()
    ml.add_change("box-a", "drop-in", "sudo rm /etc/box/drop-in.conf", p.name, expires=now + 60, now=now)
    ml.Probes(p, log=lambda m: None).tick(now + 120)
    assert ruleguard.undo_refusal("ssh box-a sudo rm /etc/box/drop-in.conf") is None


def _rg_power_shims(rule_home):
    """reboot, shutdown, systemctl, ipmitool and kexec shims first on PATH that only log: no test reaches a
    real power call."""
    for name in ("reboot", "shutdown", "systemctl", "ipmitool", "kexec"):
        (rule_home.fake / "bin" / name).write_text(f'#!/bin/sh\necho {name} "$@" >> "$FAKE_SLURM/power.log"\n')
        (rule_home.fake / "bin" / name).chmod(0o755)
    return rule_home.fake / "power.log"


REBOOTS = ("sudo reboot", "shutdown -r now", "systemctl reboot", "sudo systemctl --no-pager poweroff",
           "systemctl start reboot.target", "kexec -e", "echo b | sudo tee /proc/sysrq-trigger",
           "echo b > /proc/sysrq-trigger", "sh -c 'sync; reboot'", "init 6", "sudo -n reboot", "sudo -u root -n reboot",
           "sudo -nu root reboot", "echo b | sudo dd of=/proc/sysrq-trigger", "python3 -c \"open('/proc/sysrq-trigger','w').write('b')\"",
           "busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager Reboot b true")


def test_host_reboot_refuses_a_reboot_with_no_power_cycle_intent_on_the_ledger(rule_home, monkeypatch):
    from ttp import devguard, machine_ledger
    log = _rg_power_shims(rule_home)
    monkeypatch.setenv("TTP_HOST", "testhost")
    monkeypatch.setattr(machine_ledger, "changes", lambda open_only=True: [])
    monkeypatch.setattr(devguard, "allow_refusal", lambda kind, alias: "")   # the device guard has its own cases
    for cmd in REBOOTS + ("ssh box sudo reboot", "ssh -p 22 me@box 'echo b > /proc/sysrq-trigger'",
                          "ipmitool -I lanplus -H box-bmc -U admin chassis power cycle", "ipmitool -H box-bmc power off",
                          "curl -X POST http://box:8080/power_cycle", "ipmitool -H box-bmc raw 0x00 0x02 0x02"):
        why = _rg_deny(cmd, rule_home.work)
        assert why and why.startswith("host_reboot") and "--power-cycle-at" in why, cmd
    for cmd in ("systemctl status reboot.target", "shutdown -c", "kexec -l /boot/vmlinuz", "echo reboot later",
                "ipmitool -H box-bmc chassis power status", "git log --grep reboot", "ipmitool raw 0x06 0x01",
                "ttp machines change add box 'kernel update' --power-cycle-at 10m"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd
    assert not log.exists(), "the hook only decides: nothing ran"
    assert set(_rg_fired(rule_home.run)) == {"host_reboot"}


def test_host_reboot_refuses_inside_the_lead_time_and_passes_an_announced_intent_for_that_host(rule_home, monkeypatch):
    from ttp import devguard, glmenv, machine_ledger, ruleguard
    log = _rg_power_shims(rule_home)
    monkeypatch.setenv("TTP_HOST", "testhost")
    monkeypatch.setattr(devguard, "allow_refusal", lambda kind, alias: "")   # the device guard has its own cases
    now = time.time()
    entries = [{"id": 5, "alias": "testhost", "kind": machine_ledger.POWER_CYCLE, "at": now + 60, "added": now - 30,
                "announced": now - 20},
               {"id": 6, "alias": "box", "kind": machine_ledger.POWER_CYCLE, "at": now + 60, "added": now - 600,
                "announced": now - 590},
               {"id": 7, "alias": "far", "kind": machine_ledger.POWER_CYCLE, "at": now + 7200, "added": now - 600,
                "announced": now - 590},
               {"id": 8, "alias": "mute", "kind": machine_ledger.POWER_CYCLE, "at": now + 60, "added": now - 600}]
    monkeypatch.setattr(machine_ledger, "changes", lambda open_only=True: entries)
    why = _rg_deny("sudo reboot", rule_home.work)
    assert why and why.startswith("host_reboot") and f"{ruleguard.REBOOT_LEAD_S}s" in why, "recorded 30s ago: too soon"
    assert glmenv.refusal("sudo systemctl reboot", str(rule_home.work)), "the GLM shell asks it too"
    for cmd in ("ssh box sudo reboot", "ipmitool -H box-bmc chassis power cycle", "ssh me@box 'echo b > /proc/sysrq-trigger'"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd   # box's intent was recorded 10 minutes ago
    for cmd in ("ssh box sudo tee /proc/sysrq-trigger",
                "ssh box busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager Reboot b false"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd   # unquoted, so it runs on box
    assert _rg_deny("ssh box cat > /proc/sysrq-trigger", rule_home.work), "a local redirect is this host's"
    for cmd in ("ssh box sudo bash <<EOF\necho b > /proc/sysrq-trigger\nEOF", "ssh box sudo bash <<EOF\nreboot\nEOF",
                "cat <<EOF | ssh box bash\nreboot\nEOF"):
        assert _rg_deny(cmd, rule_home.work) is None, cmd   # a heredoc fed to ssh runs on box
    for cmd in ("ssh other <<EOF\necho b > /proc/sysrq-trigger\nEOF", "ssh other sudo bash <<EOF\nreboot\nEOF",
                "bash <<EOF\necho b > /proc/sysrq-trigger\nEOF", "cat <<EOF | bash\necho b > /proc/sysrq-trigger\nEOF",
                "cat <<EOF | ssh other bash\nreboot\nEOF", "ssh box sudo ssh other <<EOF\nreboot\nEOF"):
        assert _rg_deny(cmd, rule_home.work), cmd
    assert _rg_deny("ssh other sudo reboot", rule_home.work), "another host's intent does not cover this one"
    assert _rg_deny("ssh far sudo reboot", rule_home.work), "outside the intent's window"
    assert _rg_deny("ssh mute sudo reboot", rule_home.work), "an intent never announced in its chat"
    assert _rg_deny("ssh box 'echo b > /proc/sysrq-trigger'; echo b > /proc/sysrq-trigger", rule_home.work), \
        "box's intent does not cover the local write beside it"
    entries[0]["added"] = now - 600
    assert _rg_deny("sudo reboot", rule_home.work) is None
    rule_home.cfg["guards"] = {"reboot_lead_s": 900}
    assert _rg_deny("sudo reboot", rule_home.work), "the project's lead time"
    rule_home.cfg["guards"] = {"reboot_lead_s": 0}
    assert ruleguard.reboot_lead_s(rule_home.cfg) == ruleguard.REBOOT_LEAD_MIN_S, "never under a minute"
    monkeypatch.setattr(machine_ledger, "changes", lambda open_only=True: 1 / 0)
    assert "could not run" in _rg_deny("sudo reboot", rule_home.work), "an unreadable ledger refuses"
    assert _rg_deny("ls", rule_home.work) is None, "only reboot commands read it"
    assert not log.exists()


def test_guards_off_turns_one_rule_off_and_only_the_user_may_set_it(rule_home, monkeypatch):
    from ttp import coordinator, glmenv, machine_ledger
    monkeypatch.setattr(machine_ledger, "changes", lambda open_only=True: [
        {"id": 7, "user_msg": 42, "undo": "systemctl enable box-recovery.timer"}])
    rule_home.cfg.update({"delivery": {"push_branch": "team/landing"},
                          "guards": {"protected_paths": ["/srv/site"], "off": ["landing_push", "protected_paths"]}})
    assert _rg_deny("git push origin HEAD:team/landing", rule_home.work) is None
    assert _rg_deny("echo x > /srv/site/a", rule_home.work) is None
    assert _rg_deny("systemctl enable box-recovery.timer", rule_home.work)   # still on
    assert glmenv.refusal("systemctl enable box-recovery.timer", str(rule_home.work))   # the GLM shell asks it too
    assert coordinator.NEEDS_USER.get("guards.off")


def test_ttp_guards_lists_each_rule_and_ttp_stats_counts_fires_per_rule_and_model(env, capsys, monkeypatch):
    from ttp import cli, ruleguard
    p = make(env)
    p.set_config("guards.slurm", True)
    monkeypatch.setattr(ruleguard, "PAUSED", frozenset({"user_undo"}))   # a rule a release ships off
    capsys.readouterr()
    cli.main(["guards", "demo"])
    out = capsys.readouterr().out
    assert [ln.split(":")[0] for ln in out.splitlines()] == list(ruleguard.RULES)
    assert "guards.slurm: on" in out and "user_undo: off (this release)" in out
    now = time.time()
    for model in ("glm-5.3", "claude-opus-5-5"):
        rid = p.db.x("INSERT INTO runs(role,provider,model,started,status) VALUES('worker','x',?,?,'ok')", (model, now))
        (p.runs / str(rid)).mkdir(parents=True, exist_ok=True)
        (p.runs / str(rid) / ruleguard.FIRES).write_text(json.dumps({"ts": now, "rule": "landing_push", "why": "w"}) + "\n")
    assert ruleguard.counts(p, now - 60, now + 60)["landing_push"] == {"glm-5.3": 1, "claude-opus-5-5": 1}
    cli.main(["stats", "demo", "--guards", "--json"])
    assert json.loads(capsys.readouterr().out)["landing_push"]["glm-5.3"] == 1


def test_a_closed_user_ordered_change_can_take_its_order_end_and_is_stamped(env, monkeypatch, capsys):
    """Closing a user-ordered entry keeps its undo refused, so a closed entry still takes an order end (alone:
    any other edit of a closed entry is refused), and its owner's daemon stamps it once it passed."""
    from ttp import cli, machine_ledger as ml, ruleguard
    p, msg = _rg_ordered(env, "Hold the clocks low until the thermal survey ends.")
    now = time.time()
    undo = "sudo tt-clock restore --all"
    c = ml.add_change("box-a", "clocks held low", undo, p.name, expires=now + 60, now=now, extra={"user_msg": msg})
    ml.close_change(c["id"], "closed early", p.name)
    with pytest.raises(ValueError, match="closed"):
        ml.edit_change(c["id"], p.name, what="clocks held lower", project=p, now=now,
                       order_end={"words": "until the thermal survey ends", "at": now + 600})
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["machines", "change", "edit", str(c["id"]), "--order-ends", "until the thermal survey ends",
              "--order-end-at", "10m"])
    assert "edited" in capsys.readouterr().out
    at = next(x for x in ml.changes(open_only=False) if x["id"] == c["id"])["order_end"]["at"]
    probes = ml.Probes(p, log=lambda m: None)
    probes._order_ends(at - 1)
    assert ruleguard.undo_refusal(undo), "closed, its order end not passed yet"
    probes._order_ends(at + 1)
    assert ruleguard.undo_refusal(undo) is None


def test_the_guards_listing_names_a_spill_hosts_ssh_config_apart_from_protected_paths():
    """`ttp guards` reads what each rule protects: a spill host's ssh config file is protected by the
    rule itself, so the listing names it apart from the guards.protected_paths entries, which stay the
    user's own."""
    from ttp import ruleguard
    cfg = {"guards": {"protected_paths": ["/srv/keys"]},
           "delivery": {"checks_spill_hosts": [{"host": "check-host-a", "ssh_config": "/etc/ttp-test/ssh-check-host-a.conf"}]}}
    line = next(x for x in ruleguard.listing(cfg) if x.startswith("protected_paths"))
    assert "guards.protected_paths: /srv/keys" in line and "spill hosts' ssh configs:" in line \
        and "/etc/ttp-test/ssh-check-host-a.conf" in line


def test_machine_change_list_shows_a_closed_entry_whose_undo_the_guard_still_refuses(env, monkeypatch, capsys):
    """The guard refuses the undo of a closed user-ordered entry until its order ends, so the default list
    shows it, marked; a closed entry that is not guarded stays off it. With the rule off, neither is marked."""
    from ttp import cli, machine_ledger as ml, ruleguard
    p, msg = _rg_ordered(env, "Keep the soak folder until the survey ends.")
    now = time.time()
    held = ml.add_change("box-a", "soak folder kept", "rm -rf /srv/work/soak", p.name, expires=now + 60, now=now,
                         extra={"user_msg": msg})
    plain = ml.add_change("box-a", "drop-in", "sudo rm /etc/box/drop-in.conf", p.name, expires=now + 60, now=now)
    spent = ml.add_change("box-a", "tray marker", "none: nothing left to undo", p.name, expires=now + 60, now=now,
                          extra={"user_msg": msg})
    for c in (held, plain, spent):
        ml.close_change(c["id"], "closed early", p.name)
    ml.add_change("box-a", "link cap kept", "cat | ssh box-a 'sudo -n bash -s'", p.name, expires=now + 60, now=now,
                  extra={"user_msg": msg})
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["machines", "change", "list", "box-a"])
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if "soak folder kept" in x)
    assert f"#{held['id']}" in line and "user-ordered" in line and "refused" in line
    assert "undo not guardable: re-record it with its script as an operand" \
        in next(x for x in out.splitlines() if "link cap kept" in x)
    assert "drop-in" not in out and "tray marker" not in out
    monkeypatch.setattr(ruleguard, "PAUSED", frozenset({"user_undo"}))
    cli.main(["machines", "change", "list", "box-a"])
    out = capsys.readouterr().out
    assert "link cap kept" in out and "soak folder kept" not in out and "user-ordered" not in out
