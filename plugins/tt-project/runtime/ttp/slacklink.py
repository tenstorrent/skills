# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A message's text as Slack shows it: stored markdown links become Slack's `<url|label>`.

The stored text is what the chat, the web app and `ttp status` show (markdown), linked when it was
posted (DB.post) with the user-set `links.web_base`. Slack does not read markdown links, so
`deliver_outbound` sends this instead. It only rewrites links, so one stored text always gives one
Slack text (find_post still matches it after a restart): a link to a loopback address, which a Slack
reader cannot open, goes as its plain label, so with no reachable `links.web_base` a task, run or
message id stays plain there. The web token never enters a link.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import netwait

_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def _label(text: str) -> str:
    return re.sub(r"[<>|]", " ", text).strip() or "link"


def labels(text: str) -> str:
    """`text` with each markdown link cut to its label: what a reader of the Slack post sees, so a check
    that reads a post back (prguard) compares words, not link syntax."""
    return _MD_LINK.sub(lambda m: _label(m.group(1)), text)


def mrkdwn(text: str) -> str:
    """`text` for a Slack post: each markdown link becomes `<url|label>`, one to a loopback address its label."""
    def one(m: re.Match) -> str:
        label, url = _label(m.group(1)), m.group(2).split("#token=")[0]
        return label if netwait.loopback(urlsplit(url).hostname or "") else f"<{url}|{label}>"
    return _MD_LINK.sub(one, text)
