# Set up a new box

Ask the user first: not every box needs a broker, a workspace or agent CLIs. Nothing is
assumed; an unanswered question stays open. The box needs its site entry first (`site.md`).

## 1. Ask and save

```
box.py setup journalcheck <alias> --save          # first: skips the journal question when readable
box.py setup questions <alias> [--all]            # JSON batches for a multiple-choice question tool
box.py setup questions <alias> --format numbered  # a numbered prompt; replies like `1 b`, `3 a,c` or a typed value
box.py setup save <alias> --set broker=none --set host_checks=driver,pcie
box.py setup save <alias> --json '{"broker": "install", "broker.ref": "latest-release"}'
```

- It asks about: your account, a device broker (tt-device-mcp) and its ref, read-only host
  checks, journal access, a shared mount (`storage.md`), a workspace and Python env, agent CLIs
  and editor (`agent-clis.md`), which projects may use the box, and the disk guard (free GB to
  keep under `workdir_root`; 150 suggested, `0` off).
- The JSON gives each question's `id` and each option's `value`: those go to `save`. A batch has
  at most 4 questions of 2-4 options; use `header`, `question`, `multiSelect`, `label` and
  `description` as given. The tool's free-text choice is how the user types a value.
- From a stream, send the numbered prompt with `ttp2 ask` and do other work meanwhile.
- Answers go into the site entry (`setup`). A rerun asks only what is new, reworded, or a
  follow-up of a changed answer: run `questions` again after each save. Lists are
  comma-separated; `none` alone clears a multi-choice answer.

## 2. Plan, act, check

`box.py setup plan <alias>` refuses while a question is open. Else it prints one step per answer:
an action and the check that proves it. Do each action, run its check, report both. A failed
check is reported, not skipped.

- Account first (below); run `plan` again after `account entry`, so later steps use the new
  `workdir_root`.
- Broker `install`: the tenstorrent/tt-device-mcp repository's documented installer and upgrade
  path at the chosen ref (`latest-release`, `main`, a tag or branch). Check:
  `box.py bare check <alias>`. Broker `none`: `bare-metal.md`.
- Host checks: `box.py setup hostcheck <alias> [--only driver,firmware,hugepages,pcie]` reads
  sysfs, `/proc` and `/dev/tenstorrent` listings; it opens no device. Exit 0 ok, 1 a problem,
  255 ssh failed. Fixes: tt-buddy's `recipes/developer-setup.md`.
- Journal `add`, never done silently: `sudo usermod -aG systemd-journal <login>` on the box
  (`sudo -n`; with a password, the user runs it once). It applies from the next login, and to
  running user services from the next reboot: never reboot a shared box for it. Check:
  `box.py setup journalcheck <alias>` (exit 0 readable, 1 not, 255 ssh failed).
- Workspace and Python env: tt-buddy's recipes and `bare-metal.md`.
- Projects: name the box under "Machines" in each project's `CHARTER.md`; the plan edits none.

## The user's own account

A box is set up in the user's own account, not the admin or site account access came through.

```
box.py account ids [here | <ssh-alias> | <path-on-box> --via <admin-alias>]
box.py account probe|create <alias> --via <admin-alias> --user <user> --ids-from <source>
box.py account keys <alias> [--pubkey <file.pub>]
box.py account migrate <alias> --via <admin-alias> --user <user> --path <abs-path> [--path ...]
box.py account entry <alias> --user <user> [--admin <admin-alias>] [--workdir <path>]
```

- `<admin-alias>` is the admin login's own ssh alias; `Host <alias>` is the user's login.
- uid and gid come from an existing machine, or from the owner of the user's files on a shared
  mount, so ownership on shared storage matches.
- `probe` is read-only and checks as root (`sudo -n test`).
- `create`, `keys` and `migrate` are dry runs without `--run`: read the root script they print.
- `create` runs through the admin login's `sudo -n`: the account with that uid/gid, a home and a
  login shell; sudo (a sudoers.d drop-in) only if the admin login has it; the docker group if
  there is one; authorized_keys (`--pubkey`, default: every `~/.ssh/*.pub` here); linger, so
  user services run.
- It never changes another account. It stops, changing nothing, when the login exists with other
  ids, the uid is someone else's, the home has another owner, or the admin login has no
  passwordless sudo for a root shell (`sudo -n -l bash`, never `sudo -n true`). Then the box's
  admin creates the account: ask the user.
- Own login already works: `account keys --run`, then `ssh <alias> loginctl enable-linger`.
- Outbound keys (git over ssh from the box): the user copies their own key files into `~/.ssh`
  there, mode 600. Agents never handle private keys.
- `migrate --run` moves each path to the same place under the user's home (`mv`, `chown`, never
  a delete); the dry run shows each as to move, moved, missing or refused. Rebuild every venv and
  build tree it lists (`rebuild:`). Then remove from the admin account only what this set-up added.
- `entry` writes `user`, `admin` (while needed) and a `workdir_root` under the home (the current
  one if already there, else `<home>/work`).
- In the home: checkouts, builds, venvs, logs, agent and gh logins. System-wide: the broker,
  packages, drivers, shared mounts, `/opt`, `/usr/local`.
- A distro's gh can be too old for a newer `hosts.yml`: install gh from GitHub's own apt
  repository, then `gh auth login` as the user.
