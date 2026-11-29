"""HOLOC-80: car desk exchanges reach every Hermes session of the agent (desk_context.py, concerns car-desk-context)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concerns
import desk_context as dc

NOW = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)
TELEGRAM = {"source": "telegram", "chat_id": "7564050286", "parent_session_id": None}


def t(minutes_ago: float) -> str:
    return dc.iso(NOW - timedelta(minutes=minutes_ago))


def routed(memo: str, minutes_ago: float, action: str = "reply", say: str | None = "Sure, I'll keep it short.",
           agent: str = "holocene-pm", conv: str = "conv-1", heard: str | None = None, **extra) -> dict:
    data = {"memo_id": memo, "target_agent_id": agent, "conv_id": conv, "action": action, "say": say,
            "occurred_at": t(minutes_ago), **extra}
    if heard is not None:
        data["heard_text"] = heard
    return {"type": dc.ROUTED, "time": t(minutes_ago), "correlationid": memo, "data": data}


def transcribed(memo: str, minutes_ago: float, text: str) -> dict:
    return {"type": dc.TRANSCRIBED, "time": t(minutes_ago), "correlationid": memo,
            "data": {"memo_id": memo, "transcript_text": text}}


def replied(memo: str, minutes_ago: float, text: str, session: str) -> dict:
    return {"type": dc.REPLIED, "time": t(minutes_ago), "correlationid": memo,
            "data": {"memo_id": memo, "reply_text": text, "session_id": session}}


class FakeStore:
    """Candystore's /events: type, correlationid and from filters, newest first."""

    def __init__(self, *events: dict) -> None:
        self.events = list(events)
        self.queries: list[dict] = []
        self.down = False
        self.lookups_down = False

    def __call__(self, params: dict) -> list[dict]:
        self.queries.append(dict(params))
        if self.down or (self.lookups_down and params.get("correlationid")):
            raise dc.Unavailable("connection refused")
        types = set(str(params.get("type", "")).split(","))
        out = [e for e in self.events if e["type"] in types]
        if params.get("correlationid"):
            out = [e for e in out if e["correlationid"] == params["correlationid"]]
        if params.get("from"):
            out = [e for e in out if e["time"] >= params["from"]]
        out.sort(key=lambda e: e["time"], reverse=True)
        return out[: int(params.get("limit", 100))]


class DeskContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name,
                                               "HERMES_AGENTS_REGISTRY": str(Path(self.tmp.name) / "none.yaml")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, store: FakeStore, session: str = "tg-1", row: dict | None = None, now: datetime = NOW,
              profile: str = "holocene-pm", platform: str = ""):
        return dc.build(profile, session, platform, now=now, fetch=store, session=lambda p, s: dict(row or TELEGRAM))

    def test_a_desk_reply_reaches_the_telegram_session_once(self):
        store = FakeStore(routed("m1", 5, heard="Keep the summary short today"))
        reason, text = self.build(store)
        self.assertEqual(reason, "car_desk_exchanges_injected")
        self.assertIn("<car-desk-exchanges>", text)
        self.assertIn('Jarad: "Keep the summary short today"', text)
        self.assertIn('the desk answered as you: "Sure, I\'ll keep it short."', text)
        self.assertEqual(self.build(store), ("nothing_new", ""))  # once per session
        # A second session of the same agent gets it too: every session, once each.
        self.assertEqual(self.build(store, session="bb-7")[0], "car_desk_exchanges_injected")

    def test_another_agents_exchanges_stay_out(self):
        store = FakeStore(routed("m1", 5, agent="tolt-pm", heard="tolt stuff"))
        self.assertEqual(self.build(store), ("nothing_new", ""))

    def test_the_drivers_words_fall_back_to_the_transcribed_fact(self):
        store = FakeStore(routed("m1", 5), transcribed("m1", 6, "What is on the board today?"))
        _, text = self.build(store)
        self.assertIn('Jarad: "What is on the board today?"', text)

    def test_a_handed_over_memo_waits_for_its_answer_then_carries_it(self):
        store = FakeStore(routed("m1", 3, action="direct", say=None, heard="Ship HOLOC-80"))
        self.assertEqual(self.build(store), ("car_desk_pending", ""))  # still being answered
        store.events.append(replied("m1", 1, "Shipped and verified.", session="bb-m1"))
        reason, text = self.build(store, now=NOW + timedelta(minutes=30))
        self.assertEqual(reason, "car_desk_exchanges_injected")
        self.assertIn('you answered in a separate car session: "Shipped and verified."', text)

    def test_a_handed_over_memo_that_never_answered_is_reported_after_the_wait(self):
        store = FakeStore(routed("m1", 50, action="direct", say=None, heard="Do the thing"))
        _, text = self.build(store)
        self.assertIn("no answer was recorded", text)

    def test_the_session_that_answered_a_memo_is_not_told_about_it(self):
        store = FakeStore(routed("m1", 5, action="direct", say=None, heard="x"), replied("m1", 4, "done", "bb-m1"))
        row = {"source": "bloodbank", "chat_id": "other", "parent_session_id": None}
        self.assertEqual(self.build(store, session="bb-m1", row=row), ("nothing_new", ""))

    def test_a_memos_own_session_skips_its_car_conversation_but_not_others(self):
        store = FakeStore(routed("m0", 9, conv="conv-1", heard="earlier in this drive"),
                          routed("m1", 5, action="direct", say=None, conv="conv-1", heard="now do it"),
                          routed("m9", 30, conv="conv-0", heard="an older drive"))
        for chat in ("m1", "bloodbank:m1"):  # older sessions store the bare id, newer ones the prefixed thread
            row = {"source": "bloodbank", "chat_id": chat, "parent_session_id": None}
            _, text = self.build(store, session=f"bb-{chat}", row=row)
            self.assertIn("an older drive", text)
            self.assertNotIn("earlier in this drive", text)
            self.assertNotIn("now do it", text)
        row = {"source": "bloodbank", "chat_id": "m1", "parent_session_id": None}
        _, text = self.build(store, session="bb-m1-again", row=row)
        self.assertIn("an older drive", text)
        self.assertNotIn("earlier in this drive", text)
        self.assertNotIn("now do it", text)

    def test_subagents_and_unattended_runs_are_skipped(self):
        store = FakeStore(routed("m1", 5, heard="x"))
        for source in ("subagent", "cron", "oneshot", "kanban"):
            row = {"source": source, "chat_id": None, "parent_session_id": "tg-1"}
            self.assertEqual(self.build(store, row=row), (f"{source}_session", ""))
        # a first turn whose row is not written yet: the payload's platform decides
        self.assertEqual(self.build(store, row={"source": None}, platform="cron"), ("cron_session", ""))
        self.assertEqual(store.queries, [])

    def test_a_telegram_chat_continued_after_new_keeps_its_place(self):
        store = FakeStore(routed("m1", 5, heard="before the reset"))
        self.assertEqual(self.build(store, session="tg-old")[0], "car_desk_exchanges_injected")
        child = {"source": "telegram", "chat_id": "7564050286", "parent_session_id": "tg-old"}
        self.assertEqual(self.build(store, session="tg-new", row=child), ("nothing_new", ""))  # not re-injected
        store.events.append(routed("m2", 1, heard="after the reset"))
        _, text = self.build(store, session="tg-new", row=child)
        self.assertIn("after the reset", text)

    def test_a_failed_lookup_leaves_the_exchange_for_the_next_turn(self):
        store = FakeStore(routed("m1", 50, action="direct", say=None, heard="Do the thing"))
        store.lookups_down = True  # the replied lookup fails: not "no answer was recorded"
        self.assertEqual(self.build(store), ("car_desk_pending", ""))
        store.lookups_down = False
        store.events.append(replied("m1", 49, "Done it.", session="bb-m1"))
        _, text = self.build(store)
        self.assertIn('"Done it."', text)

    def test_state_db_follows_the_profile_home_hermes_sets_for_hooks(self):
        home = Path(self.tmp.name) / "hermes"
        (home / "profiles/navi-pm").mkdir(parents=True)
        import sqlite3
        con = sqlite3.connect(home / "profiles/navi-pm/state.db")
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, chat_id TEXT, parent_session_id TEXT)")
        con.execute("INSERT INTO sessions VALUES ('s1', 'subagent', NULL, 'p1')")
        con.commit()
        con.close()
        for hermes_home in (str(home / "profiles/navi-pm"), str(home)):
            with mock.patch.dict(os.environ, {"HERMES_HOME": hermes_home}):
                self.assertEqual(dc.session_row("navi-pm", "s1")["source"], "subagent")

    def test_old_exchanges_beyond_the_lookback_are_not_injected(self):
        store = FakeStore(routed("m1", 60 * 24, heard="yesterday"))
        self.assertEqual(self.build(store), ("nothing_new", ""))

    def test_a_late_published_fact_inside_the_overlap_is_still_found(self):
        store = FakeStore(routed("m2", 1, heard="second"))
        self.assertEqual(self.build(store)[0], "car_desk_exchanges_injected")
        store.events.append(routed("m1", 3, heard="first, published late"))  # older time, arrives after
        _, text = self.build(store)
        self.assertIn("first, published late", text)
        self.assertNotIn("second", text)

    def test_only_the_newest_exchanges_fit_and_the_rest_are_counted(self):
        store = FakeStore(*(routed(f"m{i}", 100 - i, heard=f"memo {i} " + "words " * 60) for i in range(30)))
        _, text = self.build(store)
        self.assertLessEqual(len(text), dc.TOTAL_CHARS)
        self.assertIn("memo 29", text)
        self.assertNotIn("memo 0 ", text)
        shown = text.count("\n- ") - 1
        self.assertIn(f"({30 - shown} earlier car exchanges not shown)", text)
        self.assertEqual(self.build(store), ("nothing_new", ""))  # the rest is never re-read

    def test_propose_and_confirm_name_the_brief(self):
        store = FakeStore(routed("m1", 6, action="propose", say="Draft for Holocene PM: ship it.", title="Ship it",
                                heard="have holocene ship it"),
                          routed("m2", 5, action="confirm", say="Sending to Holocene PM: Ship it",
                                 title="Ship it", delegate_to="holocene-pm", heard="send it"))
        _, text = self.build(store)
        self.assertIn('the desk drafted a brief and read it back "Ship it"', text)
        self.assertIn('the desk sent the brief to holocene-pm "Ship it"', text)

    def test_candystore_down_fails_open(self):
        store = FakeStore(routed("m1", 5))
        store.down = True
        self.assertEqual(self.build(store), ("candystore_unreachable", ""))

    def test_identity_survives_a_payload_cut_at_one_mebibyte(self):
        full = json.dumps({"hook_event_name": "pre_llm_call", "tool_name": None, "tool_input": None,
                           "session_id": "20261020_120133_6e634d", "cwd": "/x", "profile": "holocene-pm",
                           "extra": {"conversation_history": [{"content": '"profile": "decoy", "session_id": "no"'}]}})
        cut = full[: len(full) - 10]
        self.assertEqual(dc.identity({"raw": cut}), ("holocene-pm", "20261020_120133_6e634d", ""))
        self.assertEqual(dc.identity({"profile": "a", "session_id": "b", "extra": {"platform": "telegram"}}),
                         ("a", "b", "telegram"))
        self.assertEqual(dc.identity({}), ("", "", ""))


class ConcernTests(unittest.TestCase):
    def test_hermes_turn_returns_hermes_context_json(self):
        with mock.patch.dict(os.environ, {"BB_HOOK_CLI": "hermes", "BB_HOOK_NATIVE": "pre_llm_call"}), \
             mock.patch.object(concerns, "disabled", return_value=False), \
             mock.patch("desk_context.build", return_value=("car_desk_exchanges_injected", "<car-desk-exchanges>x")) as b:
            out = concerns.dispatch("car-desk-context", {"profile": "holocene-pm", "session_id": "s1", "extra": {}})
        b.assert_called_once_with("holocene-pm", "s1", "")
        self.assertEqual(out["_hook_hub"]["status"], "succeeded")
        self.assertEqual(json.loads(out["stdout"]), {"context": "<car-desk-exchanges>x"})

    def test_other_clis_and_the_kill_switch_skip(self):
        with mock.patch.dict(os.environ, {"BB_HOOK_CLI": "claude", "BB_HOOK_NATIVE": "UserPromptSubmit"}), \
             mock.patch.object(concerns, "disabled", return_value=False):
            self.assertEqual(concerns.dispatch("car-desk-context", {})["_hook_hub"]["reason"], "not_a_hermes_turn")
        with mock.patch.dict(os.environ, {"BB_HOOK_CLI": "hermes", "BB_HOOK_NATIVE": "pre_llm_call",
                                          "CAR_DESK_CONTEXT": "0"}), \
             mock.patch.object(concerns, "disabled", return_value=False):
            self.assertEqual(concerns.dispatch("car-desk-context", {})["_hook_hub"]["reason"], "context_disabled")

    def test_the_shipped_row_runs_on_every_hermes_turn(self):
        rows = tomllib.loads((Path(concerns.__file__).parent / "handlers.toml").read_text())["handler"]
        row = next(r for r in rows if r["id"] == "car-desk-context")
        self.assertEqual((row["mode"], row["on_native"], row["clis"], row["enabled"]),
                         ("sync", ["pre_llm_call"], ["hermes"], True))
        self.assertEqual(row["command"][-1], "car-desk-context")


if __name__ == "__main__":
    unittest.main()
