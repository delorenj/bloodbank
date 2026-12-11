"""Exercise profile primitives against BB-84's checked-in public vectors."""

import copy
import json
from pathlib import Path
import unittest

import wire


ROOT = Path(__file__).resolve().parents[2]
VECTORS = ROOT / "docs/contracts/ephemeral-secret-ingress-vectors.json"


class Vectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v = json.loads(VECTORS.read_text(encoding="utf-8"))
        cls.command = copy.deepcopy(cls.v["envelope_without_mac"])
        cls.command["ephemeralproof"]["mac"] = cls.v["command_mac_b64"]
        cls.signing_key = wire.b64decode(cls.v["signing_key_b64"], length=32)
        cls.journal_key = wire.b64decode(cls.v["journal_key_b64"], length=32)

    def test_canonical_and_mac(self):
        self.assertEqual(wire.canonical(self.v["submit"]["scope"]).decode(),
                         self.v["canonical_scope_utf8"])
        self.assertEqual(wire.canonical(wire.unsigned_envelope(self.command)).decode(),
                         self.v["canonical_envelope_without_mac_utf8"])
        self.assertTrue(wire.verify_command(self.command, self.signing_key))
        self.assertEqual(wire.b64encode(wire.journal_fingerprint(self.command, self.journal_key)),
                         self.v["journal_fingerprint_b64"])

    def test_signed_fields_are_bound(self):
        replacements = {
            "time": "2026-01-01T00:00:01Z", "type": "changed",
            "subject": "changed", "source": "changed", "actor": {},
            "command_id": "changed", "id": "changed", "delivery": "changed",
            "idempotency_key": "changed",
        }
        for field, value in replacements.items():
            with self.subTest(field=field):
                command = copy.deepcopy(self.command)
                command[field] = value
                self.assertFalse(wire.verify_command(command, self.signing_key))

    def test_invalid_wire(self):
        for value in [b'{"x":1,"x":2}', b'{"x":{"a":1,"a":2}}',
                      b'{"x":-0}', b'{"x":1.0}', b'{"x":1e0}',
                      b'{"x":NaN}', b'{"x":9007199254740992}',
                      b'{"x":"\\ud800"}', b'{"x":"\\u0080"}',
                      b'\xef\xbb\xbf{}', b'{} {}', b'[]', b'\xff', b' ' * 16385]:
            with self.subTest(value=value[:40]), self.assertRaises(wire.WireError):
                wire.parse_wire(value)

    def test_json_and_base64_canonical_rules(self):
        self.assertEqual(wire.parse_wire(b'{"z": [true, null], "a": "ok"}'),
                         {"z": [True, None], "a": "ok"})
        self.assertEqual(wire.canonical({"z": "\x7f\x00/", "a": 1}),
                         b'{"a":1,"z":"\\u007f\\u0000/"}')
        for invalid in ("Zg==", "Zh", "A", "AA ", "ø"):
            with self.subTest(value=invalid), self.assertRaises(wire.WireError):
                wire.b64decode(invalid)
        self.assertEqual(wire.b64decode("Zg"), b"f")

    def test_bad_proof_shapes_and_key_lengths(self):
        for proof in ({}, {"version": wire.VERSION, "key_id": "key", "mac": "bad"},
                      {**self.command["ephemeralproof"], "extra": 1}):
            command = copy.deepcopy(self.command)
            command["ephemeralproof"] = proof
            with self.subTest(proof=proof), self.assertRaises(wire.WireError):
                wire.verify_command(command, self.signing_key)
        with self.assertRaises(wire.WireError):
            wire.verify_command(self.command, b"short")


if __name__ == "__main__":
    unittest.main()
