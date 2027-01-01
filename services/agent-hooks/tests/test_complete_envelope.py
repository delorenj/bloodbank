"""A hand-written envelope is completed or refused before it reaches the bus (BB-46)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import nats_publish  # noqa: E402
from core.nats_publish import complete_envelope  # noqa: E402
from core.validate import validate_envelope  # noqa: E402

SUBJECT = "bloodbank.evt.repo.decision.recorded"
DATA = {"repo": "demo", "decision": "Keep the smaller change."}


def sent(**env: object) -> dict:
    return json.loads(complete_envelope(SUBJECT, json.dumps(env).encode()))


class CompleteEnvelopeTest(unittest.TestCase):
    def test_a_decision_with_only_its_desk_and_its_text_validates(self) -> None:
        for who in ({"source": "hermes://agent/demo-pm"}, {"producer": "hermes-agent:demo-pm"},
                    {"source": "hermes://agent/demo-pm", "producer": "demo-pm"}):      # no desk prefix: resolves to nobody
            with self.subTest(who):
                env = sent(**who, actor={"type": "agent_api", "agent_id": "demo-pm"}, data=DATA)
                validate_envelope(env)
                self.assertEqual((env["producer"], env["source"]), ("hermes-agent:demo-pm", "hermes://agent/demo-pm"))
                self.assertEqual((env["service"], env["domain"], env["kind"]), ("hermes-agent", "repo", "event"))
                self.assertEqual((env["correlationid"], env["ordering_key"]), (env["id"], "repo:demo"))

    def test_the_shape_that_was_being_thrown_away(self) -> None:
        """Every lost decision since December had these headers and no service; some had no domain or time either."""
        env = {"specversion": "1.0", "id": "b6c3c1a8-6c0c-4b0e-9d3b-0d7d2b1f7a11", "type": "bloodbank.repo.decision.recorded",
               "source": "hermes://agent/demo-pm", "producer": "hermes-agent:demo-pm", "kind": "event",
               "actor": {"type": "agent_api", "agent_id": "demo-pm"}, "datacontenttype": "application/json", "data": DATA}
        out = sent(**env)
        validate_envelope(out)
        self.assertEqual({k: out[k] for k in env}, env)           # what the sender wrote is never changed

    def test_a_complete_envelope_is_sent_byte_for_byte(self) -> None:
        body = json.dumps(sent(producer="hermes-agent:demo-pm", service="demo", data=DATA), indent=3).encode()
        self.assertIs(complete_envelope(SUBJECT, body), body)

    def test_what_cannot_be_filled_in_is_refused(self) -> None:
        for env, message in (({"data": DATA}, "no source, producer, service"),
                             ({"producer": "hermes-agent:demo-pm"}, "no data"),
                             ({"producer": "x", "source": "y", "data": DATA, "type": "bloodbank.repo.other.recorded"}, "type is")):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                sent(**env)
        with self.assertRaisesRegex(ValueError, "not a JSON envelope"):
            complete_envelope(SUBJECT, b"decision: yes")

    def test_a_refused_envelope_never_opens_a_connection(self) -> None:
        with mock.patch.object(nats_publish, "_connect") as connect, self.assertRaises(ValueError):
            nats_publish.publish(SUBJECT, b"{}")
        connect.assert_not_called()

    def test_other_subjects_are_left_alone(self) -> None:
        for subject in ("deckard.evt.attention", "_INBOX.1", "bloodbank.evt.repo"):
            self.assertEqual(complete_envelope(subject, b"{}"), b"{}")


if __name__ == "__main__":
    unittest.main()
