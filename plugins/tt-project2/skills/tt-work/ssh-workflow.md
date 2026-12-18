# ssh workflow

## Aliases, jump hosts, keys

- Reach every box by its ssh config alias, the same name as in the site file. Never put a raw
  hostname in a prompt, a chat message or a repo.
- A box behind a jump host has `ProxyJump`; the site file names the same alias as `jump`. You
  show the lines, the user adds them:

```
Host <box-alias>
    HostName <box-host>
    User <user>
    ProxyJump <jump-alias>
    ControlMaster auto
    ControlPath ~/.ssh/cm-%C
    ControlPersist 10m
```

- The `Control*` lines reuse one connection for many short commands.
- `StrictHostKeyChecking=no` and `UserKnownHostsFile=/dev/null` are never allowed. The user
  verifies a stable host key (bare metal, cluster nodes) once, in their own `known_hosts`. IRD
  reservations get a fresh key each time: `ird.md`.
- The box uses its own key or a deploy key the user set up. Use agent forwarding
  (`ForwardAgent`) only where the user's ssh config already sets it.

## Scripted calls

- Always `ssh -o BatchMode=yes -o ConnectTimeout=15 <alias> <command>`: a missing key or a dead
  host then fails at once.
- Exit 255 is ssh itself failing (unreachable, auth); any other code is the remote command's.
- A route through the user's laptop is down while it sleeps. Do not retry in a loop:
  `ttp2 wait --cmd "ssh -o BatchMode=yes -o ConnectTimeout=15 <alias> true" --note "<alias> is back"`.

## Long work: detached, then `ttp2 wait`

Builds and device jobs never run in a held ssh session. Start them detached, writing a log and,
last, an exit-code file:

```
ssh <alias> 'mkdir -p <workdir_root>/runs/<name> && cd <workdir_root>/runs/<name> &&
  setsid nohup bash -c "<command>; echo \$? > job.rc" > job.log 2>&1 < /dev/null &'
ttp2 wait --cmd "ssh -o BatchMode=yes -o ConnectTimeout=15 <alias> test -e <workdir_root>/runs/<name>/job.rc" \
  --every 60 --minutes <limit> --note "<what runs where>"
```

- The check exits 0 once the rc file exists, 1 while it does not, 255 while ssh fails.
- `--every` is at least 30 s; `--minutes` is the time limit (default 60 with `--cmd`, at most 1440).
- Then end the turn; never poll in a loop.
- On waking, read `job.rc` and quote the last 20 lines of `job.log` before diagnosing a failure.
- tmux works too. On Slurm the job is an `sbatch` job (`slurm.md`); on a broker box the device
  step goes through the broker (`device-runs.md`).
- Copy a script to the box under a temporary name and `mv` it into place; never overwrite a
  running one. A script finds its own folder (`$(dirname "$0")`), never a hard-coded path.

## Checkouts and worktrees on the box

- One clone per repository, `<workdir_root>/<repo>`; one `git worktree` per stream or branch,
  `<workdir_root>/<repo>-wt/<stream-or-branch>`.
- Fetch before branching: `git -C <workdir_root>/<repo> fetch origin`. In a shared clone that
  moves `origin/*` (it may then show "behind N"), never its checkout.
- `git worktree add` does not populate submodules: run `git submodule update --init --recursive`
  in the new worktree before building.
- Commit in the worktree and push: `git push` on the box, or `ttp2 push` where ttp2 is installed
  on it (that works with no GitHub login there). Else report `git -C <path> rev-parse HEAD` and
  a diff.
- Then remove only your own worktree: `git -C <workdir_root>/<repo> worktree remove <own path>`.
  Keep build trees others reuse.
- Never run a bare `git worktree prune` on a shared clone: it deletes the records of every
  worktree whose folder it cannot see, and git cannot make them again. Pruning is the clone owner's.
