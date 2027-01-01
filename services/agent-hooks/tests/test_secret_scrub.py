"""No secret in a prompt, a reply or a tool argument reaches the bus (BB-130). Every value here is made up."""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

from hook_runner import published

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from core.secret_scrub import FIELD, scrub, scrub_text

SESSION = "01a1b7e2-c01f-7471-8568-20f0b3666031"
# Put together at run time, so that no scanner takes this file for a leak.
FAKE = "Madeup0Value1For2Tests3"
SK = "sk-" + "or-v1-" + FAKE
GITHUB = "gh" + "p_" + FAKE
SLACK = "xo" + "xb-" + FAKE
AWS = "AK" + "IA" + "MADEUP0VALUE1234"
JWT = ".".join(("ey" + "J" + FAKE, FAKE, FAKE))
KEY = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n" + FAKE + "\n-----END OPENSSH " + "PRIVATE KEY-----"

# (kind, text with the secret in it, the same text afterwards)
CASES = [
    ("api_key", f"export OPENROUTER_API_KEY={SK} && run", "export OPENROUTER_API_KEY=[redacted:api_key] && run"),
    ("github_token", f"gh auth login --with-token {GITHUB}", "gh auth login --with-token [redacted:github_token]"),
    ("slack_token", f"token: {SLACK}.", "token: [redacted:slack_token]."),
    ("aws_access_key_id", f"id={AWS} region=x", "id=[redacted:aws_access_key_id] region=x"),
    ("jwt", f"cookie={JWT}; path=/", "cookie=[redacted:jwt]; path=/"),
    ("bearer_token", f'curl -H "Authorization: Bearer {FAKE}" https://x.test',
     'curl -H "Authorization: Bearer [redacted:bearer_token]" https://x.test'),
    ("api_key_header", f"curl -H 'X-API-Key: {FAKE}' https://x.test",
     "curl -H 'X-API-Key: [redacted:api_key_header]' https://x.test"),
    ("api_key_header", f'{{"x-api-key": "{FAKE}", "a": 1}}', '{"x-api-key": "[redacted:api_key_header]", "a": 1}'),
    ("password", "PGPASSWORD=hunter2 psql -h db", "PGPASSWORD=[redacted:password] psql -h db"),
    ("password", "PGPASSWORD='two words' psql", "PGPASSWORD='[redacted:password]' psql"),
    ("password", 'bash -c "PGPASSWORD=\\"hunter2\\" psql"', 'bash -c "PGPASSWORD=\\"[redacted:password]\\" psql"'),
    ("url_password", "psql postgresql://me:hunter2@127.0.0.1:5432/app -c 'select 1'",
     "psql postgresql://me:[redacted:url_password]@127.0.0.1:5432/app -c 'select 1'"),
    ("url_password", "redis://:hunter2@cache/0", "redis://:[redacted:url_password]@cache/0"),
    ("private_key", f"before\n{KEY}\nafter", "before\n[redacted:private_key]\nafter"),
    ("private_key", KEY[:60], "[redacted:private_key]"),  # cut off before its end
    ("private_key", KEY.replace("\n", "\\n")[:-36] + '", "next": 1',  # one line, as JSON in a string
     '[redacted:private_key]", "next": 1'),
]
LEFT_ALONE = [
    "op read op://DeLoSecrets/Item/credential",
    "PGPASSWORD=$PGPASSWORD psql", 'PGPASSWORD="${DB_PASS}" psql', "PGPASSWORD=$(op read op://V/I/f) psql",
    "PGPASSWORD=op://DeLoSecrets/Item/password", "postgres://me:$PW@db/app", "postgres://me:${PW}@db/app",
    'f"postgres://{user}:{password}@{host}/app"', "postgres://<user>:<password>@host/app",
    'curl -H "Authorization: Bearer $TOKEN"', 'curl -H "X-API-Key: ${KEY}"', "X-API-Key: op://V/I/credential",
    "http://127.0.0.1:8683/events?a=b@c", "git@github.com:me/repo.git", "https://host:8080/path",
    "the bearer misconfiguration was found", "sk-" + "learn-style-estimator-names", "risk-adjusted-2027-return-figures",
    "ask-me-anything-2027-edition-one", "a file that sets `PGPASSWORD=` in it",
    "grep -l -e '-----BEGIN " + "PRIVATE KEY-----' -r . && echo the rest of the command stays",
]


class SecretScrub(unittest.TestCase):
    def test_only_the_secret_goes(self):
        for kind, before, after in CASES:
            with self.subTest(kind=kind, after=after):
                found: set[str] = set()
                self.assertEqual(scrub_text(before, found), after)
                self.assertEqual(found, {kind})
                self.assertEqual(scrub_text(after, set()), after)  # a second pass changes nothing

    def test_a_name_of_a_secret_is_left_alone(self):
        for text in LEFT_ALONE:
            with self.subTest(text=text):
                found: set[str] = set()
                self.assertEqual(scrub_text(text, found), text)
                self.assertEqual(found, set())

    def test_every_depth_and_a_key_that_names_the_secret(self):
        data = {"arguments": {"steps": [{"env": {"PGPASSWORD": "hunter2", "HOME": "/x"}},
                                        {"headers": {"X-API-Key": FAKE}}, [f"echo {SK}", 7, None, True]]}}
        out = scrub(data)
        self.assertEqual(out["arguments"]["steps"], [
            {"env": {"PGPASSWORD": "[redacted:password]", "HOME": "/x"}},
            {"headers": {"X-API-Key": "[redacted:api_key_header]"}},
            ["echo [redacted:api_key]", 7, None, True]])
        self.assertEqual(out[FIELD], ["api_key", "api_key_header", "password"])
        self.assertEqual(data["arguments"]["steps"][0]["env"]["PGPASSWORD"], "hunter2")  # the caller's copy is its own

    def test_clean_data_is_the_same_object_without_the_field(self):
        data = {"env": {"PGPASSWORD": "$PW"}, "arguments": {"command": "ls"}}
        self.assertIs(scrub(data), data)
        self.assertNotIn(FIELD, data)

    def test_every_cli_publishes_a_prompt_and_a_command_without_the_secret(self):
        for cli, hook, payload in (
            ("claude", "tool-request", {"tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": f"x {SK}"}}),
            ("codex", "PreToolUse", {"tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": f"x {SK}"}}),
            ("claude", "prompt-submitted", {"prompt": f"use {SK}"}),
            ("codex", "UserPromptSubmit", {"prompt": f"use {SK}"}),
            ("kimi", "UserPromptSubmit", {"prompt": f"use {SK}"}),
            ("copilot", "userPromptSubmitted", {"prompt": f"use {SK}"}),
        ):
            with self.subTest(cli=cli, hook=hook):
                event = published(cli, hook, {"session_id": SESSION, "sessionId": SESSION, **payload})
                self.assertNotIn(SK, json.dumps(event))
                self.assertIn("[redacted:api_key]", json.dumps(event["data"]))
                self.assertEqual(event["data"][FIELD], ["api_key"])

    def test_the_saved_envelope_a_replay_sends_is_the_redacted_one(self):
        from core.session import SessionState
        kept: list[dict] = []
        original = SessionState.prepare_publication
        try:
            SessionState.prepare_publication = lambda self, pinned, envelope: (
                kept.append(json.loads(json.dumps(envelope))), original(self, pinned, envelope))[1]
            sent = published("claude", "tool-request", {
                "session_id": SESSION, "tool_name": "Bash", "tool_use_id": "t",
                "tool_input": {"command": "PGPASSWORD=hunter2 psql"}})
        finally:
            SessionState.prepare_publication = original
        self.assertEqual(kept, [sent])
        self.assertNotIn("hunter2", json.dumps(kept))

    def test_a_hostile_megabyte_stays_cheap(self):
        """This runs inside every hook. The limit is far above the cost and far below a quadratic pattern's."""
        for unit in ("://a:", "sk-", "bearer ", "eyJabcdefghijk.", "x-api-key:", "PGPASSWORD=", "xoxb-", "ghp_",
                     "-----BEGIN " + "PRIVATE KEY-----", "sk-a", "a.b-c_d/e+f=", "://" + "u" * 300, "word word\n"):
            with self.subTest(unit=unit[:20]):
                text = (unit * (1_000_000 // len(unit) + 1))[:1_000_000]
                began = time.process_time()
                scrub_text(text, set())
                self.assertLess(time.process_time() - began, 3.0)


if __name__ == "__main__":
    unittest.main()
