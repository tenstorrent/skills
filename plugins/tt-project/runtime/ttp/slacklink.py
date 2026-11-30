# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A message's text as Slack shows it: stored markdown links become Slack's `<url|label>`.

The stored text is what the chat, the web app and `ttp status` show (markdown). Slack does not read
markdown links, so `deliver_outbound` sends this instead. Task, run and review ids are linked only
with the user-set `links.web_base`, and only once `weblink.checked_base` says it answers as this
project (the one decider of a link base): a loopback or tunnel address a Slack reader cannot open
is never used. The web token never enters a link.
"""
from __future__ import annotations

import re

from . import links, weblink

_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def _label(text: str) -> str:
    return re.sub(r"[<>|]", " ", text).strip() or "link"


def labels(text: str) -> str:
    """`text` with each markdown link cut to its label: what a reader of the Slack post sees, so a check
    that reads a post back (prguard) compares words, not link syntax."""
    return _MD_LINK.sub(lambda m: _label(m.group(1)), text)


def mrkdwn(p, text: str) -> str:
    """`text` for a Slack post: references still bare are linked, markdown links become `<url|label>`."""
    set_ = links._set_base(p)
    base = weblink.checked_base(set_, p.name) if set_ else None   # None: no id links Slack readers cannot open
    try:
        text = links.linkify(text, links.config(p, base=base), links.MD)
    except Exception:   # a linker fault never holds a message back
        pass

    def one(m: re.Match) -> str:
        label, url = m.group(1), m.group(2).split("#token=")[0]
        if set_ and not base and url.startswith(set_):   # a page of a web app Slack readers cannot reach
            return label
        return f"<{url}|{_label(label)}>"
    return _MD_LINK.sub(one, text)
