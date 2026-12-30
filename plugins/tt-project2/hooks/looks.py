# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Does a shell line only look? A list of what may run, here and over ssh; all else is refused (the hosted first reader of a wake, legwork.py)."""
import re

READS = set("""cat head tail grep egrep fgrep zgrep zcat rg ls stat wc sort uniq cut tr nl jq column diff cmp comm du df free uptime date echo printf test [ [[ true
 false : ps pgrep pstree ss ping hostname whoami id uname nproc md5sum sha256sum basename dirname realpath readlink which seq sleep cd wait lscpu sacct squeue sinfo sed
 awk find git gh curl ttp2 ssh kill systemctl journalctl docker scontrol tt-smi tt-device-mcp for break continue done fi } ]]""".split())
BEFORE = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "time", "nohw", "export"}        # a command follows
SETS = re.compile(r"(?!(?:PATH|HOME|XDG_\w*|IFS|ENV|BASH_\w*|LD_\w*|GIT_\w*|GH_\w*|PS4|PROMPT_\w*|\w*PAGER|\w*EDITOR|DOCKER_\w*|TTP2_\w*)=)\w+=.*", re.S)
O = r"(?:ConnectTimeout|BatchMode|StrictHostKeyChecking|ServerAlive\w+|ControlMaster|ControlPath|ControlPersist|LogLevel|ConnectionAttempts)=\S+"
SSH = re.compile(rf"(?:-[46nqTtxva]+\s|-o\s?{O}\s|-[ipl]\s\S+\s)*(?:\w+@)?\w[\w.-]*\s(?!-)(.+)", re.S)
RE = r"/(?:\\.|[^/\\])*/I?"
SED = rf"(?:(?:(?:\d+|\$|{RE})(?:,(?:[+~]?\d+|\$|{RE}))?!?)?(?:[pdq=]|s([/|#,@])(?:\\.|(?!\1)[^\\])*\1(?:\\.|(?!\1)[^\\])*\1[gpI\d]*)(?:[;\x01]+|$|(?=\s)))+"
ONLY = {k: re.compile(v, re.S) for k, v in {                   # for these the arguments decide: joined by spaces (one inside a word is \x01), they must match whole
    "printf": r"(?!-v).*", "sort": r"(?!.*(?:^|\s)(?:-\w*[oT]|--o|--c|--t|--f)).*", "uniq": r"(?:-\S+(?:\s\d+)?(?:\s|$))*", "date": r"(?:(?:\+\S*|-u|-R|-I\w*|-[dr]\s?\S+|--date=\S*)(?:\s|$))*", "hostname": r"(?:-\w+)?",
    "ss": r"(?!.*(?:-\w*[KD]|--k|--d)).*", "rg": r"(?!.*--(?:pre|hostname-bin)).*", "kill": r"-0(?:\s[^-\s]\S*)+", "tt-smi": r"-(?:s|ls)", "tt-device-mcp": r"(?:status|queue|logs)\b.*",
    "sed": rf"(?:-[nErsu]+\s)*(?:-e\s)?{SED}(?:\s(?!-)\S+)*",
    "awk": r"(?:-[Fv]\s?\S+\s)*(?!-)(?!\S*(?:system|getline|@|\|&|print\S*[>|]))\S+(?:\s(?!-)\S+)*", "find": r"(?!.*(?:^|\s)-(?:delete|exec|ok|fprint|fls)).*",
    "git": r"(?:-C\s\S+\s)?(?:(?:log|status|show|diff|rev-parse|rev-list|ls-remote|ls-files|blame|describe|merge-base|cat-file|grep|worktree\slist)(?!.*(?:--out|--op|--ex|--up|\s-\w*O))(?:\s.*)?"
           r"|branch(?:\s(?:-a|-r|-v+|--list|--show-current|--contains\s\S+))*)",
    "gh": r"(?:(?:pr|run|issue|release|workflow)\s(?:view|list|checks|status|diff)\b.*|api(?!.*\s(?:-\w*[XfF]|--(?!jq|paginate|cache)))\s.*)",
    "curl": r"(?:(?:-[sSfLkIivg]+|-[sSfLkIivg]*m\s?\d+|--(?:silent|show-error|fail|location|head|compressed|max-time\s\d+|connect-timeout\s\d+)|https?://\S+)(?:\s|$))+",
    "systemctl": r"(?:--(?:user|no-pager)\s)*(?:status|is-active|is-failed|is-enabled|show|cat|list-\w+)(?:\s.*)?", "docker": r"(?:ps|logs|inspect|images|top|stats|version|info)(?:\s.*)?",
    "scontrol": r"show\s.*", "journalctl": r"(?!.*--(?:v|ro|f[li]|sy|re|se|up|cursor-f)).*", "ttp2": r"(?:stream\s-p\s\S+\s(?:log|ls)|status|report|chatlog|asks|stream\s(?:log|ls)|item\sls|hold\sls)(?!.*--c)(?:\s.*)?"}.items()}


def split(line):
    """The simple commands of a shell line, each a list of words with quotes undone, and the lines inside $( ). In a word \x02 stands for what a
    $( ) gives and \x03 for the $ of a variable this shell fills in. ValueError: it cannot be read safely."""
    cmds, inner, word, i, n = [[]], [], None, 0, len(line)

    def sub(i):                                                 # from "$(": its text ends at the bracket that closes it
        depth, j, q = 0, i + 1, ""
        while j < n:
            c = line[j]
            if q:
                j += c == "\\" and q == '"'
                q = "" if line[j:j + 1] == q and c == q else q
            elif c in "'\"":
                q = c
            elif c == "\\":
                j += 1
            elif c in "()":
                depth += 1 if c == "(" else -1
                if not depth:
                    inner.append(line[i + 2:j])
                    return j + 1
            j += 1
        raise ValueError("an open $(")

    while i < n:
        c = line[i]
        if c == "`" or line[i:i + 2] in ("<<", "<(", ">(", "$'") or line[i:i + 3] == "$((":
            raise ValueError(f"{line[i:i + 3]!r}")
        if c == "\\":
            word, i = (word or "") + line[i + 1:i + 2].strip("\n"), i + 2
        elif c == "'":
            if (j := line.find("'", i + 1)) < 0:
                raise ValueError("an open quote")
            word, i = (word or "") + line[i + 1:j], j + 1
        elif c == '"':
            word, i = word or "", i + 1
            while line[i:i + 1] != '"':
                if i >= n or line[i] == "`":
                    raise ValueError("an open quote or a backtick")
                if line[i:i + 2] == "$(":
                    word, i = word + "\x02", sub(i)
                elif line[i] == "$":
                    word, i = word + "\x03", i + 1
                else:
                    i += line[i] == "\\" and line[i + 1:i + 2] in ('"', "\\", "$", "`", "\n")
                    word, i = word + line[i:i + 1], i + 1
            i += 1
        elif line[i:i + 2] == "$(":
            word, i = (word or "") + "\x02", sub(i)
        elif m := re.compile(r"(\d*|&)>>?\s*(/dev/null(?=[\s;|&)]|$)|&\d(?=[\s;|&)]|$))|<\s*(?=[\w./~$\"'])").match(line, i) if word is None or c in "<>&" else None:
            if word is not None:                                # what stands before it is a word of its own
                cmds[-1].append(word)
            word, i = None, m.end()
        elif c in "<>":
            raise ValueError("a file it writes")
        elif c in " \t" or c in ";|&()\n":
            if word is not None:
                cmds[-1].append(word)
                word = None
            if c in "()" and cmds[-1] and cmds[-1][0] not in BEFORE | {"[["}:
                raise ValueError("a bracket")
            if c not in " \t":
                cmds.append([])
            i += 1
        elif c == "#" and word is None:
            i = line.find("\n", i) if "\n" in line[i:] else n
        else:
            word, i = (word or "") + ("\x03" if c == "$" else c), i + 1
    return [x for x in cmds[:-1] + [cmds[-1] + [word] * (word is not None)] if x], inner


def acts(line, deep=0, odd=False):
    """The first thing in a shell line that is not on the list of what only looks; '' when it only looks. `odd`: a variable may hold more than a plain word."""
    try:
        cmds, inner = split(line)
    except ValueError as e:
        return str(e)
    odd = odd or any(re.search(r"[\x02;|&<>()`\n'\"\\]", w) for p in cmds for w in (p if "for" in p else [w for w in p if SETS.fullmatch(w)]))

    def there(text):                                            # a line another shell runs: what this one puts into it must be plain
        return "$( ) or a variable from one, put into a line another shell runs" if "\x02" in text or odd and "\x03" in text else acts(text.replace("\x03", "$"), deep + 1)

    for x in inner:
        if bad := deep > 4 and "too deep" or acts(x, deep + 1, odd):
            return bad
    for p in cmds:
        while p and (p[0] in BEFORE or SETS.fullmatch(p[0])):
            p = p[1:]
        if p[:1] == ["timeout"]:
            p = p[1:]
            while p and re.fullmatch(r"-k|-?[\d.]+[smh]?", p[0]):
                p = p[1:]
        if not p:
            continue
        name, rest = p[0], " ".join(re.sub(r"\s", "\x01", w) for w in p[1:])
        if name == "ttp2" and p[1:2] == ["wait"]:               # the daemon runs its --cmd again and again
            for flag, x in zip(p[2:], p[3:] + [""]):
                if flag.startswith("--c") and (bad := there(x if flag == "--cmd" else flag.partition("=")[2] if flag.startswith("--cmd=") else "`")):
                    return f"ttp2 wait --cmd: {bad}"
            continue
        if name == "ssh" and (bad := there(m[1]) if (m := SSH.fullmatch(" ".join(p[1:]))) else "no command"):
            return f"ssh: {bad}"
        if re.fullmatch(r"(?:\S*/)?[\w.]+-ssh", name):           # a project's own way to one box (Quad's exabox-ssh): all its words are the line run there
            if bad := there(" ".join(p[1:])) if p[1:] else "no command":
                return f"{name}: {bad}"
            continue
        if name not in READS or name in ONLY and not ONLY[name].fullmatch(rest):
            return re.sub("[\x01-\x03]", lambda m: " ?$"[ord(m[0]) - 1], f"{name} {rest}")[:90]
    return ""
