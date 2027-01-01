"""A delegated run is one id from its start to its end, and that id is never its parent's (CANDYS-65).

Codex published every subagent as its own parent: the child's id was in the payload and the session's id
was used for both. Claude Code and Hermes named the child when it started and the session when it ended, so
nothing could say which child had finished.
"""
import unittest

from hook_runner import published

SESSION = "01a1b7e2-c01f-7471-8568-20f0b3666031"
CHILD = "01a1b7e4-1953-7663-a749-508f8861fa6d"

# (cli, start hook, end hook, the payload both carry)
RUNS = [
    ("codex", "SubagentStart", "SubagentStop",
     {"session_id": SESSION, "turn_id": "t1", "agent_id": CHILD, "agent_type": "default"}),
    ("claude", "SubagentStart", "SubagentStop", {"session_id": SESSION, "agent_id": CHILD, "agent_type": "Explore"}),
    ("kimi", "SubagentStart", "SubagentStop", {"session_id": SESSION, "agent_id": CHILD}),
    ("copilot", "subagentStart", "subagentStop", {"sessionId": SESSION, "agentId": CHILD}),
    ("hermes", "subagent_start", "subagent_stop", {"session_id": SESSION, "extra": {"child_session_id": CHILD}}),
]


class DelegatedRuns(unittest.TestCase):
    def test_the_child_carries_its_own_id_from_start_to_end(self):
        for cli, start, end, payload in RUNS:
            with self.subTest(cli=cli):
                started = published(cli, start, payload)
                ended = published(cli, end, payload)
                self.assertEqual(started["type"], "bloodbank.agent.invocation.started")
                self.assertEqual(ended["type"], "bloodbank.agent.invocation.completed")
                self.assertEqual((started["data"]["invocation_id"], ended["data"]["invocation_id"]), (CHILD, CHILD))
                self.assertEqual(started["data"]["parent_invocation_id"], SESSION)
                self.assertEqual(started["correlationid"], SESSION)

    def test_a_client_that_does_not_name_the_child_claims_no_parent(self):
        for cli, start, _end, payload in RUNS:
            with self.subTest(cli=cli):
                data = published(cli, start, {k: v for k, v in payload.items()
                                              if k not in ("agent_id", "agentId", "extra")})["data"]
                self.assertEqual(data["invocation_id"], SESSION)
                self.assertNotIn("parent_invocation_id", data)

    def test_claude_codes_own_side_agents_are_not_published(self):
        """It fires SubagentStop for them and never SubagentStart, so the finish would have no start (BB-133)."""
        payload = {"session_id": SESSION, "agent_id": CHILD, "agent_type": ""}
        with self.assertRaises(AssertionError) as refused:
            published("claude", "subagent-stopped", payload)
        self.assertEqual(refused.exception.args[0], ("claude", "subagent-stopped", 0, 0))  # exit 0, nothing sent
        for named in ({**payload, "agent_type": "Explore"}, {"session_id": SESSION, "agent_id": CHILD}):
            self.assertEqual(published("claude", "subagent-stopped", named)["data"]["invocation_id"], CHILD)


if __name__ == "__main__":
    unittest.main()
