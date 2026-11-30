# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A message's text as Slack shows it: stored markdown links become Slack's `<url|label>`.

The stored text is what the chat, the web app and `ttp status` show (markdown), linked when it was
posted (DB.post) with the user-set `links.web_base`. Slack does not read markdown links, so
`deliver_outbound` sends this instead. A Slack post reaches people with no forward to the web app,
so a link to a loopback or private address (weblink.public_url) goes as its plain label: by design, a
task, run or message id links in Slack only when `links.web_base` is a public address, and PR, issue,
ticket and commit links stay links. Only the stored text decides, with no probe, so one stored text
always gives one Slack text (find_post still matches it after a restart). The web token never enters
a link.
"""
from __future__ import annotations

import re

from . import weblink

_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def _slack_label(text: str) -> str:
    return re.sub(r"[<>|]", " ", text).strip() or "link"


def link_labels(text: str) -> str:
    """`text` with each markdown link cut to its label: what a reader of the Slack post sees, so a check
    that reads a post back (prguard) compares words, not link syntax."""
    return _MD_LINK.sub(lambda m: _slack_label(m.group(1)), text)


def mrkdwn(text: str) -> str:
    """`text` for a Slack post: each markdown link becomes `<url|label>`, one to a page other machines cannot
    open its label."""
    def one(m: re.Match) -> str:
        label, url = _slack_label(m.group(1)), m.group(2).split("#token=")[0]
        return f"<{url}|{label}>" if weblink.public_url(url) else label
    return _MD_LINK.sub(one, text)
