# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A pull request without a model: what GitHub says of it (`read`), what it lacks before a person's time goes into it (`lacks`), whether a text calls it
ready (`called`) and the news for its stream (`diff`, polled by the daemon). Our own posts, which end "[Authored by AI]", are no news."""
from __future__ import annotations

import datetime, hashlib, json, re, subprocess, time
from concurrent.futures import ThreadPoolExecutor

from .ghshim import MARK
BAD = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR", "STALE"}
LONGEST = 2500                      # characters of a description that fits on one screen; addresses of links do not count
BEHIND_H, BEHIND_READY_H = 24, 72   # hours a commit of main may be missing: when a PR is called ready, and from then on. Each update runs CI again, on shared machines
PR = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
FIELDS = "title,url,state,body,mergeable,mergeStateStatus,reviewDecision,headRefOid,baseRefName,comments,reviews,commits,statusCheckRollup"
THREADS = """query{repository(owner:"%s",name:"%s"){pullRequest(number:%s){reviewThreads(last:100){nodes{isResolved path line comments(last:30){nodes{
databaseId createdAt url body author{login}}}}}}}}"""
ON_MAIN = """query{repository(owner:"%s",name:"%s"){object(expression:"%s"){... on Commit{history(first:15){nodes{checkSuites(first:60){nodes{
checkRuns(first:1,filterBy:{checkName:%s}){nodes{conclusion}}}}}}}}}}"""


def gh(*args) -> list:
    """`gh`, one JSON value a line; ValueError when GitHub cannot be read."""
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise ValueError("no GitHub relay answered in 90 s") from None
    if p.returncode:
        raise ValueError((p.stderr or p.stdout).strip()[-300:])
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]


def names(text: str, *words: str) -> bool:
    return any(re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", text, re.I) for w in words if w)


def read(url: str) -> dict:
    """The PR with, made here: checks, said (comments, reviews and threads; `open`: it waits for our answer), files, behind, on_main."""
    m = PR.fullmatch(url)
    repo, ask = f"repos/{m[1]}/{m[2]}", ("api", "graphql", "-f")
    with ThreadPoolExecutor() as pool:
        files = pool.submit(gh, "api", f"{repo}/pulls/{m[3]}/files?per_page=100", "--paginate", "--jq", ".[]|[.filename,.status,.sha,.patch]")
        threads = pool.submit(gh, *ask, "query=" + THREADS % m.groups(), "--jq", ".data.repository.pullRequest.reviewThreads.nodes[]")
        pr = gh("pr", "view", url, "--json", FIELDS)[0] | {"files": sorted(files.result(), key=lambda f: f[0])}
    said = pr["said"] = [{"url": url, **c, "at": c.get("createdAt") or c["submittedAt"], "id": k[0] + c["id"], "where": "", "open": not c.get("isMinimized")}
                         for k in ("comments", "reviews") for c in pr.pop(k) if c.get("state") != "PENDING"] + [
        {**c, "at": c["createdAt"], "id": f"i{c['databaseId']}", "where": f" on {t['path']}:{t['line']}", "open": not (t["isResolved"] or i)}
        for t in threads.result() for i, c in enumerate(t["comments"]["nodes"])]
    for c in said:
        c.update(user=(c["author"] or {}).get("login") or "?", ours=c["body"].rstrip().endswith(MARK))
    for c in said:                  # one without a thread is answered by a later post of ours that names its writer or links it; a short word with an approval needs none
        c["open"] &= bool(c["where"]) or not (c["ours"] or len(c["body"].strip()) < 40 * (c.get("state") == "APPROVED") + 1 or any(
            a["ours"] and a["at"] > c["at"] and (names(a["body"], c["user"]) or c["url"] != url and c["url"] in a["body"]) for a in said))
    text, checks = " ".join([pr["body"], *(c["body"] for c in said if c["ours"])]), {}
    for c in sorted(pr.pop("statusCheckRollup"), key=lambda c: (c.get("status", "COMPLETED") == "COMPLETED") * (c.get("startedAt") or "") or "~"):  # newest last
        flow, name = c.get("workflowName", ""), c.get("name") or c["context"]
        checks[flow, name] = {"name": name, "flow": flow, "end": c.get("conclusion") or c.get("state") or "PENDING", "url": c.get("detailsUrl") or c.get("targetUrl") or url,
                              "named": names(text, name, flow)}
    pr["checks"], base = [*checks.values()], pr["baseRefName"]
    if pr["state"] == "OPEN":
        pr["behind"] = gh("api", f"{repo}/compare/{pr['headRefOid']}...{base}?per_page=1", "--jq", "[.ahead_by,.commits[0].commit.committer.date]")[0]
        pr["on_main"] = [c["name"] for c in pr["checks"] if c["end"] in BAD and c["named"] and BAD - {"CANCELLED", "STALE"} & set(
            gh(*ask, "query=" + ON_MAIN % (m[1], m[2], base, json.dumps(c["name"])), "--jq", "[..|.conclusion? // empty]")[0])]
    return pr


def marks(pr: dict) -> dict:
    """What a record of the owner holds for. A box test: the PR's files as they are, so a merge of main ends it only if main changed one of them. A review:
    the lines the PR changes and its description, so a merge of main alone does not end it."""
    lines = [[name, how, [x for x in patch.splitlines() if x[:1] in "+-"] if patch else sha] for name, how, sha, patch in pr["files"]]
    return {k: hashlib.sha1(json.dumps(v).encode()).hexdigest() for k, v in (("test", [f[:3] for f in pr["files"]]), ("review", [lines, pr["body"].split()]))}


def lacks(pr: dict, agents: dict, late: float = BEHIND_H) -> dict[str, str]:
    """{item: what is wrong, with its link}, empty: ready. "merge ..." stands in the way of the merge only: a reviewer has to act. "wait ..." passes by itself.
    The owner's records are in the project's `agents`, with whichever stream made them."""
    url, base, now, (n, since) = pr["url"], pr["baseRefName"], marks(pr), pr["behind"]
    valid = {k for a in agents.values() for k, mark in now.items() if (a.get("prs") or {}).get(url, {}).get(k, {}).get("mark") == mark}
    old = n and time.time() - datetime.datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp() > late * 3600
    size = len(" ".join(re.sub(r"<!--.*?-->|\]\([^)\s]*\)|https?://\S+|🤖 Generated with.*", "", pr["body"], flags=re.S).split()))
    running = [f"[{c['name']}]({c['url']})" for c in pr["checks"] if c["end"] in ("PENDING", "EXPECTED")]
    coded = max((c["committedDate"] for c in pr["commits"] if not c["messageHeadline"].startswith("Merge ")), default="")     # a merge of main leaves an approval good
    rows = [("conflict", pr["mergeable"] == "CONFLICTING", f"conflict with {base}: {url}"),
            ("wait merge", pr["mergeable"] == "UNKNOWN", f"GitHub does not say yet whether it conflicts with {base}, ask again in a minute: {url}"),
            ("behind", old or n and late == BEHIND_H and pr["mergeStateStatus"] == "BEHIND", f"behind {base} by {n} commits, the first of {since}: {url}"),
            *((f"red {c['name']}", c["end"] in BAD and c["name"] not in pr["on_main"], f"check failing (one that fails on {base} too is named in the PR): [{c['name']}]({c['url']})")
              for c in pr["checks"]),
            ("wait checks", running or not pr["checks"], f"checks not finished: {', '.join(running)}" if running else f"no check ran on the present head: {url}/checks"),
            *((f"skipped {k}", True, f"skipped check to name in the PR, with why: [{k}]({u})") for k, u in {
                c["flow"] or c["name"]: c["url"] for c in pr["checks"] if c["end"] == "SKIPPED" and not c["named"]}.items()),
            ("length", size > LONGEST, f"description too long, {size} characters without links, at most {LONGEST} (problem, cause, fix, one result table, limits): {url}"),
            ("test", "test" not in valid, f"no box test of the present code on record: `ttp2 pr tested {url} --commit <sha> --box <box> --log <link>`"),
            ("review", "review" not in valid, "no review of the present change and description on record: one fresh subagent says what code can be cut and whether the "
             f"description is concise and true, then `ttp2 pr reviewed {url} --commit <sha> --note \"<its verdict on both>\"`"),
            *((c["id"], c["open"], f"{'open thread' if c['where'] else 'no answer (one that names or links it)'} to {c['user']}{c['where']}: {c['url']}") for c in pr["said"]),
            *((f"merge {c['id']}", c.get("state") == "APPROVED" and c["at"] < coded, f"for the merge: the approval of {c['user']} is for older code: {c['url']}") for c in {
                c["user"]: c for c in pr["said"] if c.get("state") in ("APPROVED", "DISMISSED", "CHANGES_REQUESTED")}.values()),
            ("merge", pr["reviewDecision"] in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"), f"for the merge: {str(pr['reviewDecision']).lower().replace('_', ' ')}: {url}")]
    return {k: text for k, wrong, text in rows if wrong}


GOOD = re.compile(r"\bready\b[^\n.;]{0,60}?\b(?:(?P<review>review\w*|out of draft)|merg\w+|land)\b|\b(?:good|safe|clear|fine) to (?:merge|land)\b|\byou can (?:now )?merge\b"
                  r"|\b(?:can|may) (?:now |safely )*be (?:merged|(?P<review2>reviewed))\b|\b(?:waits?|waiting) (?:only )?(?:for|on) your (?:(?P<review3>review)|merge|approval(?! of))"
                  r"|\bmerge-ready\b|\bplease (?:now )?(?:(?P<review4>review)|merge)\b|(?P<review5>(?:\bPRs?|\bpull requests?|\brelease|§)\W*(?:\([^)\n]*\)\W*)?"
                  r"(?:(?:is|are|now|all|both)\W+)*(?:ready|good)(?= to go\b|(?<=ready)\W*(?:$|[:.,;!)§])))", re.I)
NOT = re.compile(r"\b(?:not|never|no (?:ready|PRs?|gh|pull|one|longer|way)|almost|nearly|far from|soon|(?:was|were) ready|none|nothing|nor|cannot|until|unless|before|when|once|being|will be|would|could|should"
                 r"|expect\w*|if|whether|gets?|makes?)\b|n['’]t\b", re.I)
LATER = re.compile(r"\s*\(?[^\n.;(§]{0,30}?\b(?:once|as soon as|when|after|if|unless|until)\b(?! you)", re.I)


def called(text: str) -> dict[str, bool]:
    """The PRs this text calls ready for a person now: {link: only for the merge}. "Not ready yet", "ready once CI passes", questions, quotes and code are no such
    call. It is the PR named in the same sentence, else on the same line, else each one in the text; "" for one with no link. A link that `links` made of "o/r#7" says "issues"."""
    urls, out = [], {}
    text = PR.sub(lambda m: f"§{urls.append(m[0]) or len(urls) - 1}§", re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?<!\w)\"[^\"\n]*\"|“[^”\n]*”", " ", text.replace("/issues/", "/pull/")))
    for line in (text := re.sub(r"https?://\S+", "", text)).splitlines():
        for part in re.split(r"(?<=[.!?])\s+", line):
            for m in GOOD.finditer(part):
                if not (NOT.search(re.split(r"[,;:]\s|\b(?:and|but|so)\b", re.sub(r"\([^()]*\)", "", part[:m.start()]))[-1] + m[0]) or LATER.match(part[m.end():]) or part.endswith("?")):
                    its = next(filter(None, (re.findall(r"§(\d+)§", x) for x in (part, line, text))), [])
                    for u in [urls[int(i)] for i in its] or [""] * bool(re.search(r"\bPRs?\b|pull request|\bmerge", part, re.I)):
                        out[u] = out.get(u, True) and not any(m.groups())
    return out


def diff(url: str, snap: dict, output: str, agents: dict) -> tuple[dict, str]:
    """(what to change in the snapshot, text for the stream or ""). A PR called ready (`snap["ready"]`) brings each new item it lacks, until it is merged or closed;
    any other one only red or green checks and conflicts. Both bring new comments and reviews."""
    try:
        pr = json.loads(output)
    except ValueError:                                  # `ttp2 pr read` failed, and this is why
        errors = snap.get("errors", 0) + (fault := "no GitHub relay answered" not in output)            # else the workstation is away: nothing to tell
        return {"errors": errors}, (f"PR {url}: GitHub could not be read {errors} times in a row ({output.strip()[-300:]}). Check the link "
                                    "and gh access, or stop watching it (ttp2 pr unwatch)." if fault and errors == 6 else "")
    first, seen, ready, was = "seen" not in snap, set(snap.get("seen", [])), snap.get("ready"), snap.get("lacks", [])
    fresh = {c["id"]: c for c in pr["said"] if c["id"] not in seen and not c["ours"] and not first and (c["body"] or c.get("state") in ("CHANGES_REQUESTED", "APPROVED"))}
    news = [f"- @{c['user']}{c['where']}: {'[review: ' + c['state'] + '] ' if c.get('state') else ''}{c['body'].strip()[:700]} ({c['url']})" for c in fresh.values()]
    now = {k: t for k, t in lacks(pr, agents, BEHIND_READY_H).items() if ready or k.startswith(("conflict", "red", "wait"))} if pr["state"] == "OPEN" else {}
    news += [f"- {t}" for k, t in now.items() if k not in was and not k.startswith("wait") and k not in fresh]
    ci = "red" if any(k.startswith("red") for k in now) else snap.get("ci") if "wait checks" in now else "green"
    news += [f"- state: {pr['state']}"] if pr["state"] != "OPEN" else [f"- checks: all {len(pr['checks'])} good"] * (ci == "green" != snap.get("ci") and not ready)
    lead = " was called ready, and this is new: bring it back to the list (`ttp2 pr check <url>`)" if ready and pr["state"] == "OPEN" else ""
    return ({"errors": 0, "seen": sorted(seen | {c["id"] for c in pr["said"]}), "lacks": [*now, *["conflict"][:"wait merge" in now and "conflict" in was]], "ci": ci, "closed": pr["state"] != "OPEN"},
            f"PR {url} ({pr['title']}){lead}:\n" + "\n".join(news) if news else "")
