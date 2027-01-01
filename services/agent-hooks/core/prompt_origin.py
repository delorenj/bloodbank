"""Who put a prompt into a session: `origin_kind` on `bloodbank.conversation.turn.started` (BB-115).

Prompts reach an agent from the operator, from Crank, and from software: a finished background task, another agent, a
scheduler. They all arrive through the same hook, so without this every reader has to guess from the words.

    crank, crank_relay  Crank typed it. Every Crank message carries a tag; `[crank relay]` marks a draft of the
                        operator's that Crank submitted.
    automated           Software wrote it, recognised by how it starts.
    operator            A prompt in a session somebody is sitting at, with neither mark. That is the operator by his
                        own rule, not by proof: a tool that types without a tag looks the same.
    wingman             Reserved for the operator's dictated words. Wingman leaves no mark yet, so nothing sets it and
                        those prompts read `operator`.
    unknown             None of the above could be established: a headless run, or a CLI that does not say whether
                        anybody is there.

Only Claude Code says whether a session is attended, so for every other CLI an unmarked prompt is `unknown`.
"""
from __future__ import annotations

import re

FIELD = "origin_kind"
KINDS = ("operator", "crank", "crank_relay", "wingman", "automated", "unknown")

_TAG = re.compile(r"\[crank( relay)?\]", re.I)
# What software writes at the very start of a prompt. Lower case; matched after leading blanks.
MACHINE_PREFIXES = (
    "<task-notification", "<agent-message", "<teammate-message", "<cross-session-message", "<system-reminder",
    "[system notification", "automatic message from", "fallback wake:", "you are a subagent spawned",
    "[important: you are running as a scheduled cron",
    "this session is being continued",  # the summary Claude writes after a compaction
)


def origin_kind(text: object, *, attended: bool) -> str:
    """The sender of one prompt, from its words and whether somebody is at the session."""
    words = text.lstrip() if isinstance(text, str) else ""
    if words.lower().startswith(MACHINE_PREFIXES):
        return "automated"
    tag = _TAG.search(words)
    # Crank adds its message after whatever the operator had left unsent, and everything from the tag on is Crank's.
    # Away from a prompt box a tag inside the text is a quotation: dispatched work often describes Crank.
    if tag and (attended or tag.start() == 0):
        return "crank_relay" if tag.group(1) else "crank"
    return "operator" if attended and words else "unknown"
