"""The atom contracts judge what a probe saw: a good observation passes, and every expectation can fail (BB-121)."""
from __future__ import annotations

import copy
import importlib.util
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("atom-probe")
WRITE, IDENTITY = "artifact.write.v1.toml", "artifact.identity.v1.toml"
URL = "https://s3.delo.sh/projects/bloodbank/2026-12-31/p/index.html"


def contract(name: str) -> dict:
    return tomllib.loads((runner.CONTRACTS / name).read_text(encoding="utf-8"))


def fact(event: str, command: str, **artifact: str) -> dict:
    return {"id": event, "producer": "artifact-service", "service": "artifact-service", "causationid": command,
            "data": {"origin": {"basis": "artifact_service"}, "artifact": artifact}}


def write_seen() -> dict:
    return {
        "before": {"statuses": [404, 404]},
        "publish": {"exit": 0, "ok": True, "state": "published", "command_id": "c1", "event_ids": ["e1"],
                    "entry_url": URL, "last_line": URL},
        "served": [{"path": p, "status": 200, "sha256": p, "sent_sha256": p} for p in ("index.html", "data.txt")],
        "published_facts": [fact("e1", "c1", artifact_id="a1", entry_url=URL)],
        "direct_writes": [{"alias": a, "result": "AccessDenied", "served_status": 404} for a in ("artifacts", "delo")],
        "delete": {"state": "deleted", "objects_deleted": 2, "command_id": "c2"},
        "after": {"statuses": [404, 404]},
        "deleted_facts": [fact("e2", "c2", artifact_id="a1")],
        "cleanup": {"clean": True},
    }


def identity_seen() -> dict:
    def step(place: str, content: str, command: str) -> dict:
        ids = {"artifact_id": place, "manifest_sha256": content}
        return {"receipt": {"state": "published", "command_id": command, "idempotency_key": place + content},
                "facts": [fact(place + content, command, **ids)], "recomputed": {**ids, "event_id": place + content}}

    again = step("here", "one", "c2")
    again["receipt"]["state"], again["facts"] = "duplicate", []
    return {"first": step("here", "one", "c1"), "again": again, "edited": step("here", "two", "c3"),
            "elsewhere": step("there", "one", "c4"), "cleanup": {"clean": True}}


def both(step: str, field: str, value: str):
    """The service changed its rule and the probe's formula agrees: only the rule itself can catch it."""
    return [((step, "facts", 0, "data", "artifact", field), value), ((step, "recomputed", field), value)]


# One violation per expectation, in contract order: the (path, value) edits that make the live box break it.
VIOLATIONS = {
    WRITE: [
        [(("before", "statuses", 0), 200)],
        [(("publish", "state"), "pending")],
        [(("publish", "last_line"), "done")],
        [(("served", 1, "sha256"), "other bytes")],
        [(("published_facts",), [])],
        [(("published_facts", 0, "producer"), "publish.py")],
        [(("published_facts", 0, "data", "origin", "basis"), "skill_publish")],
        [(("published_facts", 0, "causationid"), "c9")],
        [(("published_facts", 0, "id"), "e9")],
        [(("published_facts", 0, "data", "artifact", "entry_url"), "https://elsewhere")],
        [(("direct_writes", 1, "result"), "written")],
        [(("delete", "objects_deleted"), 1)],
        [(("after", "statuses", 1), 200)],
        [(("deleted_facts",), [])],
        [(("deleted_facts", 0, "producer"), "publish.py")],
        [(("deleted_facts", 0, "causationid"), "c1")],
        [(("deleted_facts", 0, "data", "artifact", "artifact_id"), "a9")],
        [(("cleanup", "clean"), False)],
    ],
    IDENTITY: [
        [(("elsewhere", "facts"), [])],
        [(("edited", "facts", 0, "causationid"), "c9")],
        [(("first", "facts", 0, "data", "artifact", "artifact_id"), "random")],
        [(("first", "facts", 0, "data", "artifact", "manifest_sha256"), "random")],
        [(("first", "facts", 0, "id"), "random")],
        [(("again", "receipt", "state"), "published")],
        [(("again", "facts"), [fact("hereone", "c2")])],
        both("edited", "artifact_id", "moved"),
        both("edited", "manifest_sha256", "one"),
        both("elsewhere", "artifact_id", "here"),
        both("elsewhere", "manifest_sha256", "three"),
        [(("cleanup", "clean"), False)],
    ],
}


def broken(seen: dict, edits: list) -> dict:
    out = copy.deepcopy(seen)
    for path, value in edits:
        at = out
        for key in path[:-1]:
            at = at[key]
        at[path[-1]] = value
    return out


@unittest.skipUnless(shutil.which("jq"), "jq is not installed")
class Judging(unittest.TestCase):
    def test_every_expectation_passes_and_can_fail(self):
        for name, seen in ((WRITE, write_seen()), (IDENTITY, identity_seen())):
            (probe,) = contract(name)["probe"]
            self.assertEqual(runner.judge(probe, seen), [], name)
            self.assertEqual(len(probe["expect"]), len(VIOLATIONS[name]), f"{name}: one violation per expectation")
            for expression, edits in zip(probe["expect"], VIOLATIONS[name]):
                with self.subTest(contract=name, expect=expression):
                    failures = runner.judge(probe, broken(seen, edits))
                    self.assertTrue(any(f.startswith(expression) for f in failures), failures)

    def test_an_empty_observation_fails_every_probe(self):
        for name in VIOLATIONS:
            self.assertTrue(runner.judge(contract(name)["probe"][0], {}), name)


class Contracts(unittest.TestCase):
    def test_every_contract_is_well_formed(self):
        paths = sorted(runner.CONTRACTS.glob("*.toml"))
        self.assertGreaterEqual(len(paths), 2)
        for path in paths:
            self.assertEqual(runner.shape_errors(path, contract(path.name)), [], path.name)

    def test_a_misnamed_or_unprobed_contract_is_refused(self):
        doc = contract(WRITE)
        self.assertTrue(runner.shape_errors(Path("artifact.write.v2.toml"), doc))
        self.assertTrue(runner.shape_errors(Path(WRITE), {**doc, "probe": []}))

    def test_a_probe_that_stops_or_prints_nothing_is_a_failure(self):
        self.assertIn("exit 3", runner.observe({"run": ["sh", "-c", "exit 3"]})[1])
        self.assertIn("JSON", runner.observe({"run": ["true"]})[1])

    def test_the_atlas_record_must_link_the_contract(self):
        atom, path = contract(WRITE)["atom"], Path(WRITE)
        with tempfile.TemporaryDirectory() as folder:
            record = Path(folder) / "artifact-service.yaml"
            link = f"  artifact.write: bloodbank/contracts/atoms/{WRITE}\n"
            for text, good in ((f"id: x\ncontracts:\n{link}kind: service\n", True), ("id: x\n", False),
                               (f"contracts: {{}}\nnotes:\n{link}", False), (f"contracts:\n{link}".replace(".v1", ".v2"), False)):
                record.write_text(text, encoding="utf-8")
                self.assertEqual(runner.atlas_errors(path, atom, Path(folder)) == [], good, text)
        self.assertTrue(runner.atlas_errors(path, atom, None))


if __name__ == "__main__":
    unittest.main()
