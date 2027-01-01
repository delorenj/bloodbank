"""BB-115: every prompt event says who sent the prompt."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.prompt_origin import KINDS, origin_kind  # noqa: E402
from hook_runner import published  # noqa: E402

SESSION = "01a1b7e2-c01f-7471-8568-20f0b3666031"
SCHEMA = ROOT.parents[1] / "schemas/bloodbank/conversation/turn.started.json"


@pytest.mark.parametrize("text, at_the_desk, headless", [
    ("fix the login page", "operator", "unknown"),
    ("[crank] continue with the next ticket", "crank", "crank"),
    ("  [Crank Relay] ship it", "crank_relay", "crank_relay"),
    ("an unsent draft of mine [crank] continue", "crank", "unknown"),
    ("<task-notification>\n<task-id>a1</task-id>", "automated", "automated"),
    ("<agent-message from=\"worker\"> [crank] was quoted here", "automated", "automated"),
    ("<cross-session-message from=\"uds:/run/x\">", "automated", "automated"),
    ("[IMPORTANT: You are running as a scheduled cron job.", "automated", "automated"),
    ("a [crankshaft] drawing", "operator", "unknown"),
    ("", "unknown", "unknown"),
    (None, "unknown", "unknown"),
])
def test_the_sender_is_read_from_the_marks_it_leaves(text, at_the_desk, headless):
    assert origin_kind(text, attended=True) == at_the_desk
    assert origin_kind(text, attended=False) == headless


def test_the_schema_lists_exactly_these_senders():
    data = json.loads(SCHEMA.read_text())["properties"]["data"]["properties"]
    assert tuple(data["origin_kind"]["enum"]) == KINDS


def sender(monkeypatch, cli, hook, prompt, attended, **payload):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    if attended is not None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", attended)
    return published(cli, hook, {"session_id": SESSION, "prompt": prompt, **payload})["data"]


@pytest.mark.parametrize("attended, kind", [("1", "operator"), ("0", "unknown"), (None, "unknown")])
def test_claude_code_says_whether_somebody_is_there(monkeypatch, attended, kind):
    data = sender(monkeypatch, "claude", "prompt-submitted", "fix the login page", attended)
    assert (data["origin_kind"], data["prompt_text"]) == (kind, "fix the login page")


def test_another_cli_started_from_an_attended_session_claims_no_operator(monkeypatch):
    """The variable is inherited by everything Claude Code starts, so only Claude Code's own hook may read it."""
    assert sender(monkeypatch, "codex", "UserPromptSubmit", "review this", "1")["origin_kind"] == "unknown"
    assert sender(monkeypatch, "codex", "UserPromptSubmit", "[crank] go on", "1")["origin_kind"] == "crank"


def test_a_session_whose_words_are_withheld_still_says_who_spoke(monkeypatch, tmp_path):
    (tmp_path / ".no-operator-memory").touch()
    data = sender(monkeypatch, "claude", "prompt-submitted", "[crank] go on", "1", cwd=str(tmp_path))
    assert data["origin_kind"] == "crank"
    assert "go on" not in json.dumps(data)


def test_only_a_prompt_has_a_sender():
    assert "origin_kind" not in published("claude", "Stop", {"session_id": SESSION})["data"]


def test_the_hook_client_passes_the_attended_flag_to_the_hub():
    assert '"CLAUDE_CODE_SESSION_ATTENDED"' in (ROOT.parent / "hook-hub/client/bb-hook").read_text()
