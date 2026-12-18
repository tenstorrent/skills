# The site file

Where: `--site <path>`, else `$TTP2_BOXES_FILE`, else `~/.tt-project2/boxes.json`, else
`~/.tt-project/boxes.json` when only that one exists. Never commit it, and never copy its values
into a repo, a prompt or a skill.

```json
{"version": 1,
 "boxes": {"<box-alias>": {
   "route": "slurm", "workdir_root": "/<shared-path>", "excluded_nodes": ["<node>"],
   "slurm": {"login": "<login-alias>",
             "partitions": [{"name": "<partition>", "chips": 4, "board": "<board-type>"}]}}},
 "mcp": {"glean": "<glean-mcp-url>"},
 "connectors": {"<family>": ["<connector>"]}}
```

Entries always sit inside the `version`/`boxes` wrapper; a file of bare entries fails the check
with `missing version/boxes wrapper`. Unknown keys are warnings.

| Field | Needed | What |
|---|---|---|
| key in `boxes` | yes | the box's alias: one word, the same as its ssh config alias |
| `route` | yes | `bare`, `ird` or `slurm` |
| `workdir_root` | yes | absolute path on the box for checkouts, builds and run folders (shared storage on a cluster) |
| `scratch_root` | no | absolute node-local scratch: fast, may be wiped when a job ends |
| `jump` | no | ssh alias of the jump host (the box's `ProxyJump`) |
| `user`, `admin` | no | the user's own login (`box.py account entry` writes it); the admin account's ssh alias while still needed |
| `ird.mgmt`, `ird.pools` | `ird` | the management host's ssh alias; the pools you may reserve from (first is the default) |
| `ird.user`, `ird.arch` | no | your user on the management host (else `id -un` there); the arch `ird_e2e.sh` reserves |
| `ird.mgmt_ssh` | no | ssh options for `ird.mgmt` (`HostName`, `User`, `Port`, `IdentityFile`, `IdentitiesOnly`, `CertificateFile`, `ProxyJump`), for `ird_e2e.sh` |
| `slurm.login` | `slurm` | ssh alias of the login node |
| `slurm.partitions` | `slurm` | list of `name`, `board`, `chips` (whole number > 0; leave out or `"unknown"` until measured), optional `exclusive` (whole-node only) |
| `slurm.container_run` | no | command prefix that runs one command in the site's build image, for `build`, `test`, `cases` |
| `slurm.state_dir` | no | shared folder for the bad-node list (default `<workdir_root>/state`) |
| `demo_nodes`, `excluded_nodes` | no | nodes kept for demos and nodes never to use: never allocated or reserved |
| `mcp` | no | MCP endpoints by server name, top-level or per box (the box's wins); `agents install` adds `mcp.glean` |
| `connectors` | no | top-level: adds or extends claude.ai connector families for `box.py connectors check` |
| `setup` | no | new-box answers, written by `box.py setup save`; never edit by hand |
| `note` | no | free text |

- Keep what must outlive a job (checkouts, builds, logs, rc files) under `workdir_root`; use
  `scratch_root` only for data the job copies back before it ends.
- Never assume a path: take both from the site file and check space with `df <path>`.
- `box.py site check`: exit 0 with one `ok <alias> route=<route>` line per box; exit 1 with one
  line per problem, also when the file is missing. `box.py site show <alias>`: one entry as JSON.
- No entry for a box: ask the user for its route and aliases, then write it.
