"""Tests for the published input of artifact-vault-projector (story 4.1).

Stdlib + pytest/unittest, no NATS and no network: a fake fetcher is injected
(the one real-fetcher test talks to a loopback http.server). Run:

    cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider .
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

import main as pm  # noqa: E402  (main.py puts agent-hooks on sys.path)
from core.validate import (  # type: ignore[import-not-found]  # noqa: E402
    project_artifact_manifest_sha256,
    project_artifact_published_ids,
    validate_envelope,
)

FIXTURES = Path(__file__).resolve().parents[1] / "agent-hooks" / "tests" / "fixtures"
BASE = "https://s3.delo.sh/projects"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_fact(
    files: dict[str, bytes] | None = None,
    *,
    slug: str = "bloodbank",
    name: str = "probe-page",
    url_date: str = "2026-12-04",
    published_at: str = "2026-12-04T16:00:02Z",
    host: str = "minio-projects",
    base: str = "service.json",
    null_sha: tuple[str, ...] = (),
    declared_bytes: dict[str, int] | None = None,
    share_token_sha256: str | None = None,
    kind: str = "page",
) -> dict:
    """A VALID published fact for the given bytes (ids, manifest and counts recomputed)."""
    env = _load(f"project.artifact.published.{base}")
    data = env["data"]
    art = data["artifact"]
    files = files if files is not None else {"index.html": b"<h1>hi</h1>", "assets/style.css": b"body{}"}
    art["name"] = name
    art["title"] = name
    art["kind"] = kind
    art["host"] = host
    data["project"] = {"slug": slug, "name": slug}
    env["ordering_key"] = f"project:{slug}"
    items = []
    for path, blob in sorted(files.items()):
        item = {"path": path, "sha256": sha(blob), "bytes": len(blob), "media_type": "text/plain"}
        if declared_bytes and path in declared_bytes:
            item["bytes"] = declared_bytes[path]
        if path in null_sha:
            item["sha256"] = None
            item["etag"] = "etag-" + path.replace("/", "-")
        items.append(item)
    art["files"] = items
    art["file_count"] = len(items)
    art["bytes_total"] = sum(i["bytes"] for i in items)
    art["manifest_sha256"] = project_artifact_manifest_sha256(items)
    if host == "minio-projects":
        art["url_date"] = url_date
        art["entry_url"] = pm.object_url(BASE, slug, url_date, name, items[0]["path"])
    else:
        art.pop("url_date", None)
        art.pop("entry_url", None)
        if host == "r2-video":
            art["entry_url"] = f"https://v.delo.sh/7e2c4f9a0b1d3856/{name}"
    if host == "minio-share":
        art["share_token_sha256"] = share_token_sha256 or sha(b"token")
    data["origin"]["published_at"] = published_at
    art["artifact_id"], env["id"] = project_artifact_published_ids(data)
    validate_envelope(env)  # a fixture that is not contract-valid would make every test lie
    return env


class FakeFetcher:
    """url -> bytes | Exception; records every call and the calling thread."""

    def __init__(self, fact: dict | None = None, blobs: dict[str, bytes] | None = None):
        self.objects: dict[str, bytes | Exception] = {}
        self.calls: list[tuple[str, int]] = []
        self.threads: set[int] = set()
        if fact is not None:
            art = fact["data"]["artifact"]
            slug = fact["data"]["project"]["slug"]
            for path, blob in (blobs or {}).items():
                self.objects[pm.object_url(BASE, slug, art["url_date"], art["name"], path)] = blob

    def put(self, fact: dict, path: str, value: bytes | Exception) -> None:
        art = fact["data"]["artifact"]
        slug = fact["data"]["project"]["slug"]
        self.objects[pm.object_url(BASE, slug, art["url_date"], art["name"], path)] = value

    def fetch(self, url: str, max_bytes: int) -> bytes:
        self.calls.append((url, max_bytes))
        self.threads.add(threading.get_ident())
        try:
            value = self.objects[url]
        except KeyError:
            raise pm.FetchError("GET answered HTTP 404", permanent=True) from None
        if isinstance(value, Exception):
            raise value
        return value[:max_bytes]


PAGE = {"index.html": b"<h1>hi</h1>", "assets/style.css": b"body{}"}


class PublishedBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault-published-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.vault = self.tmp / "vault"
        self.mapping = {"bloodbank": "Projects/Bloodbank"}

    def projector(self, fetcher, *, mapping=None, create_targets=True) -> pm.Projector:
        mapping = self.mapping if mapping is None else mapping
        if create_targets:
            for target in mapping.values():
                (self.vault / target).mkdir(parents=True, exist_ok=True)
        writer = pm.VaultWriter(self.vault, dict(mapping))
        state = pm.ProjectorState(self.tmp / "state.sqlite3")
        self.addCleanup(state.close)
        return pm.Projector(
            state=state, writer=writer, store_root=self.tmp / "store", tz="America/New_York",
            fetcher=fetcher, projects_base_url=BASE,
        )

    def tree(self, root: Path | None = None) -> list[str]:
        root = root or self.vault
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())

    def rows(self, proj: pm.Projector) -> list[dict]:
        return [dict(r) for r in proj.state._db.execute("SELECT * FROM projections")]

    @property
    def folder(self) -> Path:
        return self.vault / "Projects" / "Bloodbank" / "2026-12-04" / "probe-page"


class UrlAndDateTests(PublishedBase):
    def test_object_url_matches_the_fixtures_entry_url(self):
        fact = _load("project.artifact.published.service.json")
        art = fact["data"]["artifact"]
        url = pm.object_url(BASE, "bloodbank", art["url_date"], art["name"], "index.html")
        self.assertEqual(url, art["entry_url"])

    def test_object_url_quotes_each_segment(self):
        url = pm.object_url(BASE + "/", "bb", "2026-12-04", "n", "dir one/a (1)+b.txt")
        self.assertEqual(url, BASE + "/bb/2026-12-04/n/dir%20one/a%20%281%29%2Bb.txt")

    def test_url_date_wins_over_published_at(self):
        fact = make_fact(PAGE, url_date="2026-12-04", published_at="2026-12-07T12:00:00Z")
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        self.assertTrue((self.folder / "index.html").exists())

    def test_published_at_fallback_rolls_the_new_york_day(self):
        fact = make_fact(PAGE, published_at="2026-12-05T03:30:00Z")  # 22:30 on the 4th in NY
        art = fact["data"]["artifact"]
        del art["url_date"]  # not contract-valid for minio-projects: bypass the validator
        art["entry_url"] = "https://example.invalid/x"
        proj = self.projector(FakeFetcher())
        with unittest.mock.patch.object(pm, "validate_envelope"):
            result, plan = proj.prepare_published(fact)
        self.assertIsNone(result)
        self.assertEqual(plan.date_folder, "2026-12-04")
        fact["data"]["origin"]["published_at"] = "2026-12-05T05:30:00Z"  # 00:30 on the 5th
        with unittest.mock.patch.object(pm, "validate_envelope"):
            _result, plan = proj.prepare_published(fact)
        self.assertEqual(plan.date_folder, "2026-12-05")


class HappyPathTests(PublishedBase):
    def test_happy_page_lands_byte_identical_with_one_row(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual((self.folder / "index.html").read_bytes(), PAGE["index.html"])
        self.assertEqual((self.folder / "assets" / "style.css").read_bytes(), PAGE["assets/style.css"])
        [row] = self.rows(proj)
        self.assertEqual(row["event_id"], fact["id"])
        self.assertEqual(row["vault_path"], str(self.folder))
        self.assertEqual(row["project_slug"], "bloodbank")
        self.assertEqual(proj.state.counts(), {"bloodbank": 1})

    def test_read_is_bounded_to_declared_bytes_plus_one_and_is_anonymous(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        self.projector(fetcher).handle(fact)
        self.assertEqual(sorted(n for _u, n in fetcher.calls), sorted(len(b) + 1 for b in PAGE.values()))

    def test_every_producer_basis_projects(self):
        fact = make_fact(PAGE, base="sample.json")  # basis skill_publish, producer artifacts-skill
        self.assertEqual(fact["data"]["origin"]["basis"], "skill_publish")
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.assertEqual(proj.handle(fact)["kind"], "projected")

    def test_replay_is_duplicate(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher)
        proj.handle(fact)
        before = (self.tree(), len(fetcher.calls))
        self.assertEqual(proj.handle(fact)["kind"], "duplicate")
        self.assertEqual((self.tree(), len(fetcher.calls)), before)

    def test_replay_with_files_but_no_row_is_identical_with_no_extra_files(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        proj.handle(fact)
        files = self.tree()
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected")
        self.assertEqual(result["write"], "identical")
        self.assertEqual(self.tree(), files)
        self.assertEqual(len(self.rows(proj)), 1)

    def test_crash_mid_folder_replays_to_the_same_paths(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        (self.folder / "assets").mkdir(parents=True)
        (self.folder / "assets" / "style.css").write_bytes(PAGE["assets/style.css"])  # first write landed
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected")
        self.assertEqual(self.tree(self.folder), ["assets/style.css", "index.html"])
        self.assertEqual(len(self.rows(proj)), 1)

    def test_conflicting_file_is_kept_and_new_bytes_take_a_sha8_sibling(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.folder.mkdir(parents=True)
        (self.folder / "index.html").write_bytes(b"someone else's page")
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected")
        self.assertEqual((self.folder / "index.html").read_bytes(), b"someone else's page")
        sibling = self.folder / f"index-{sha(PAGE['index.html'])[:8]}.html"
        self.assertEqual(sibling.read_bytes(), PAGE["index.html"])
        # replay of a crash lands on the same sibling, no third file
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        files = self.tree()
        proj.handle(fact)
        self.assertEqual(self.tree(), files)

    def test_handle_async_runs_the_fetch_off_the_loop_thread(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher)
        loop_thread = []

        async def go():
            loop_thread.append(threading.get_ident())
            return await proj.handle_async(fact)

        self.assertEqual(asyncio.run(go())["kind"], "projected")
        self.assertTrue(fetcher.threads)
        self.assertNotIn(loop_thread[0], fetcher.threads)


class HoldTests(PublishedBase):
    def test_unmapped_slug_holds_then_projects_once_mapped(self):
        fact = make_fact(PAGE, slug="newproj")
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher, mapping={"bloodbank": "Projects/Bloodbank"})
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["hold_kind"]), ("held", "unmapped"))
        self.assertEqual(fetcher.calls, [])
        self.assertEqual(self.tree(), [])
        [hold] = proj.state.holds()
        self.assertEqual(hold["kind"], "unmapped")
        self.assertEqual(proj.state.held_slugs(), {"newproj": "unmapped"})
        # the operator maps it; the preserved envelope re-projects through the same dispatcher
        (self.vault / "Projects" / "NewProj").mkdir(parents=True)
        proj.writer.mapping["newproj"] = "Projects/NewProj"
        [again] = list(proj.reproject_iter("newproj", {"mapped_to": "Projects/NewProj"}))
        self.assertEqual(again["kind"], "projected", again)
        self.assertTrue((self.vault / "Projects" / "NewProj" / "2026-12-04" / "probe-page" / "index.html").exists())
        self.assertEqual(proj.state.holds(), [])

    def test_async_reprojection_of_a_published_hold(self):
        fact = make_fact(PAGE, slug="newproj")
        proj = self.projector(FakeFetcher(fact, PAGE))
        proj.handle(fact)
        (self.vault / "Projects" / "NewProj").mkdir(parents=True)
        proj.writer.mapping["newproj"] = "Projects/NewProj"
        rt = pm.Runtime(proj, resolve_mode="off")
        counts = asyncio.run(rt._reproject("newproj", {"mapped_to": "x"}))
        self.assertEqual(counts["projected"], 1)
        self.assertEqual(proj.state.holds(), [])

    def test_missing_project_dir_holds_and_is_never_created(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher, create_targets=False)
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["hold_kind"]), ("held", "missing-target"))
        self.assertFalse((self.vault / "Projects").exists())
        self.assertEqual(fetcher.calls, [])

    def _assert_mismatch_hold(self, proj, fact, result):
        self.assertEqual((result["kind"], result["hold_kind"]), ("held", "fetch-mismatch"), result)
        self.assertEqual(self.tree(), [])  # nothing of the fact was written
        self.assertEqual(self.rows(proj), [])
        [hold] = proj.state.holds()
        self.assertEqual(hold["kind"], "fetch-mismatch")
        self.assertEqual(hold["event_id"], fact["id"])
        self.assertIsNotNone(proj.state.hold_envelope(hold["hold_id"]))

    def test_sha_mismatch_on_a_later_file_writes_nothing(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, {"index.html": PAGE["index.html"], "assets/style.css": b"body{}"[::-1]})
        proj = self.projector(fetcher)
        self._assert_mismatch_hold(proj, fact, proj.handle(fact))

    def test_length_mismatch_too_long_and_too_short(self):
        for served in (PAGE["index.html"] + b"x", PAGE["index.html"][:-1]):
            with self.subTest(len=len(served)):
                self.setUp()
                fact = make_fact(PAGE)
                fetcher = FakeFetcher(fact, {**PAGE, "index.html": served})
                proj = self.projector(fetcher)
                self._assert_mismatch_hold(proj, fact, proj.handle(fact))

    def test_gone_object_is_a_permanent_hold(self):
        for code in (403, 404, 410):
            with self.subTest(code=code):
                self.setUp()
                fact = make_fact(PAGE)
                fetcher = FakeFetcher(fact, PAGE)
                fetcher.put(fact, "assets/style.css", pm.FetchError(f"GET answered HTTP {code}", permanent=True))
                proj = self.projector(fetcher)
                self._assert_mismatch_hold(proj, fact, proj.handle(fact))

    def test_transient_failure_errors_with_no_row_no_hold_no_write(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        fetcher.put(fact, "assets/style.css", pm.FetchError("GET failed: TimeoutError", permanent=False))
        proj = self.projector(fetcher)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "error")
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.rows(proj), [])
        self.assertEqual(proj.state.holds(), [])

    def test_fetch_mismatch_hold_is_retried_by_hold_retry(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, {**PAGE, "index.html": b"wrong"})
        proj = self.projector(fetcher)
        proj.handle(fact)
        mapping_file = self.tmp / "mapping.json"
        mapping_file.write_text(json.dumps(self.mapping))
        fetcher.objects.update(FakeFetcher(fact, PAGE).objects)  # the object is republished correctly
        args = argparse.Namespace(
            status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None,
            hold_retry=True, mapping=str(mapping_file), vault_root=str(self.vault),
        )
        env = {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(pm, "UrllibFetcher", lambda *_a, **_k: fetcher):
            self.assertEqual(asyncio.run(pm.amain(args)), 0)
        self.assertTrue((self.folder / "index.html").exists())
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st.holds(), [])
            self.assertEqual(st.counts(), {"bloodbank": 1})

    def test_malformed_fact_is_deadlettered_before_any_fetch(self):
        fact = make_fact(PAGE)
        fact["data"]["artifact"]["files"][0]["sha256"] = "0" * 64  # manifest no longer recomputes
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "deadletter")
        self.assertEqual(fetcher.calls, [])
        self.assertEqual(self.tree(), [])
        [hold] = proj.state.holds()
        self.assertEqual(hold["kind"], "malformed")

    def test_unsafe_paths_and_names_deadletter_with_nothing_written(self):
        cases = {
            "dot segment": ({"index.html": b"a", "a/./b.txt": b"b"}, "probe-page"),
            "empty segment": ({"index.html": b"a", "a//b.txt": b"b"}, "probe-page"),
            "newline in a file name": ({"index.html": b"a", "a\nb.txt": b"b"}, "probe-page"),
            "tab in a file name": ({"index.html": b"a", "a\tb.txt": b"b"}, "probe-page"),
            "bidi control in a file name": ({"index.html": b"a", "a\u202eb.txt": b"b"}, "probe-page"),
            "backslash in a file name": ({"index.html": b"a", "a\\b.txt": b"b"}, "probe-page"),
            "trailing newline in a name": ({"index.html": b"a"}, "probe-page\n"),
            "hidden name": ({"index.html": b"a"}, ".probe"),
            "dotdot name": ({"index.html": b"a"}, ".."),
            "name with a slash": ({"index.html": b"a"}, "a/b"),
        }
        for label, (files, name) in cases.items():
            with self.subTest(label):
                self.setUp()
                fact = make_fact(files, name=name)
                fetcher = FakeFetcher(fact, files)
                proj = self.projector(fetcher)
                result = proj.handle(fact)
                self.assertEqual(result["kind"], "deadletter", result)
                [hold] = proj.state.holds()
                self.assertEqual(hold["kind"], "unsafe-path", hold)
                self.assertEqual(fetcher.calls, [])
                self.assertEqual(self.tree(), [])

    def test_hidden_and_overlong_files_are_skipped_one_by_one_not_the_whole_fact(self):
        # `.memlog.md` and `.source.yaml` dead-lettered whole facts (no files, no note) until 2026-12-05.
        cases = {
            "dotfile": {"index.html": b"a", ".memlog.md": b"b"},
            "hidden dir": {"index.html": b"a", ".git/config": b"b"},
            "nested hidden": {"index.html": b"a", "docs/.source.yaml": b"b"},
            "over 200 bytes": {"index.html": b"a", "x" * 201 + ".txt": b"b"},
        }
        for label, files in cases.items():
            with self.subTest(label):
                self.setUp()
                fact = make_fact(files)
                fetcher = FakeFetcher(fact, files)
                proj = self.projector(fetcher)
                result = proj.handle(fact)
                self.assertEqual(result["kind"], "projected", result)
                self.assertEqual((self.folder / "index.html").read_bytes(), b"a")
                self.assertEqual(proj.state.holds(), [])
                kept = sorted(p.relative_to(self.folder).as_posix() for p in self.folder.rglob("*") if p.is_file())
                self.assertEqual(kept, ["index.html"])
                note = (self.folder.parent / "probe-page.md").read_text()
                self.assertIn("Not copied", note)
                self.assertEqual(len(fetcher.calls), 1)  # only what the vault holds is fetched

    def test_a_fact_of_only_hidden_files_still_gets_its_note(self):
        files = {".memlog.md": b"b", ".source.yaml": b"c"}
        fact = make_fact(files)
        proj = self.projector(FakeFetcher(fact, files))
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertTrue((self.folder.parent / "probe-page.md").exists())
        self.assertFalse(self.folder.exists())
        self.assertEqual(proj.state.holds(), [])

    def test_unsafe_segment_rule_directly(self):
        # `..` and NUL are already refused by the contract validator; the rule must not depend on that.
        for bad in ("", ".", "..", ".x", "a\nb", "a\x00b", "a\tb", "a\x7fb", "a\\b", "a/b", "x\n", "x" * 201,
                    "a\u200bb", "a\ud800b", "\u65e5" * 67, "\u00e9" * 101):
            self.assertTrue(pm.Projector._unsafe_segment(bad), repr(bad))
        for good in ("index.html", "_static", "_next", "a b", "caf\u00e9", "\u65e5\u672c", "x" * 200, "~tmp", "a-b_c.d",
                     "\u65e5" * 66, "\u00e9" * 100):
            self.assertFalse(pm.Projector._unsafe_segment(good), repr(good))

    def test_safe_segment_rule_accepts_what_the_service_publishes(self):
        files = {
            "index.html": b"<h1>a</h1>",
            "_static/app.css": b"body{}",
            "_next/x.js": b"1",
            "caf\u00e9 notes/r\u00e9sum\u00e9.txt": b"2",
            "\u65e5\u672c\u8a9e.txt": b"3",
        }
        fact = make_fact(files, name="site_v2 final")
        fetcher = FakeFetcher(fact, files)
        proj = self.projector(fetcher)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        folder = self.vault / "Projects" / "Bloodbank" / "2026-12-04" / "site_v2 final"
        for path, blob in files.items():
            self.assertEqual((folder / path).read_bytes(), blob, path)
        self.assertEqual(len(fetcher.calls), len(files))
        self.assertEqual(proj.state.holds(), [])

    def test_unmapped_then_mapped_then_mismatch_leaves_one_unresolved_hold(self):
        fact = make_fact(PAGE, slug="newproj")
        fetcher = FakeFetcher(fact, {**PAGE, "index.html": b"wrong"})
        proj = self.projector(fetcher, mapping={"bloodbank": "Projects/Bloodbank"})
        self.assertEqual(proj.handle(fact)["hold_kind"], "unmapped")
        self.assertEqual(proj.state.held_slugs(), {"newproj": "unmapped"})
        (self.vault / "Projects" / "NewProj").mkdir(parents=True)
        proj.writer.mapping["newproj"] = "Projects/NewProj"
        [again] = list(proj.reproject_iter("newproj", {"mapped_to": "Projects/NewProj"}))
        self.assertEqual((again["kind"], again["hold_kind"]), ("held", "fetch-mismatch"))
        unresolved = proj.state.holds()
        self.assertEqual([h["kind"] for h in unresolved], ["fetch-mismatch"])
        self.assertEqual(proj.state.held_slugs(), {})  # the mapped slug is no longer rescheduled
        everything = proj.state.holds(include_resolved=True)
        self.assertEqual(sorted(h["kind"] for h in everything), ["fetch-mismatch", "unmapped"])
        [old] = [h for h in everything if h["kind"] == "unmapped"]
        self.assertEqual(json.loads(old["resolution"]), {"superseded_by": "fetch-mismatch"})

    def test_unmapped_then_mapped_then_unsafe_path_supersedes_to_the_deadletter(self):
        fact = make_fact({"index.html": b"a", "a\nb.txt": b"b"}, slug="newproj")
        proj = self.projector(FakeFetcher(), mapping={"bloodbank": "Projects/Bloodbank"})
        self.assertEqual(proj.handle(fact)["hold_kind"], "unmapped")
        (self.vault / "Projects" / "NewProj").mkdir(parents=True)
        proj.writer.mapping["newproj"] = "Projects/NewProj"
        [again] = list(proj.reproject_iter("newproj", {}))
        self.assertEqual(again["kind"], "deadletter")
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["unsafe-path"])

    def test_a_fact_cycling_back_to_a_superseded_hold_kind_reopens_it(self):
        # fetch-mismatch -> missing-target -> fetch-mismatch: the first hold was
        # superseded (resolved); landing in it again must re-open it, or every
        # hold of the fact ends resolved and the fact is silently lost.
        fact = make_fact(PAGE, slug="newproj")
        fetcher = FakeFetcher(fact, {**PAGE, "index.html": b"wrong"})
        target = self.vault / "Projects" / "NewProj"
        target.mkdir(parents=True)
        proj = self.projector(fetcher, mapping={"bloodbank": "Projects/Bloodbank", "newproj": "Projects/NewProj"})
        self.assertEqual(proj.handle(fact)["hold_kind"], "fetch-mismatch")
        [mismatch_id] = [h["hold_id"] for h in proj.state.holds()]
        fetcher.put(fact, "index.html", PAGE["index.html"])
        target.rmdir()
        second = proj.handle(proj.state.hold_envelope(mismatch_id))
        self.assertEqual(second["hold_kind"], "missing-target")
        proj.settle_hold(mismatch_id, second, {})
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["missing-target"])
        fetcher.put(fact, "index.html", b"wrong")
        target.mkdir()
        [third] = list(proj.reproject_iter("newproj", {}))
        self.assertEqual(third["hold_kind"], "fetch-mismatch")
        unresolved = proj.state.holds()
        self.assertEqual([h["kind"] for h in unresolved], ["fetch-mismatch"])
        self.assertEqual(unresolved[0]["hold_id"], mismatch_id)  # the same hold, re-opened
        self.assertEqual(proj.state.held_slugs(), {})

    def test_the_same_hold_kind_again_is_not_superseded(self):
        fact = make_fact(PAGE, slug="newproj")
        proj = self.projector(FakeFetcher(), mapping={"bloodbank": "Projects/Bloodbank"})
        proj.handle(fact)
        [again] = list(proj.reproject_iter("newproj", {}))  # still unmapped
        self.assertEqual(again["hold_kind"], "unmapped")
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["unmapped"])

    def test_foreign_type_is_ignored(self):
        proj = self.projector(FakeFetcher())
        result = proj.handle({"id": "x", "type": "bloodbank.project.activity.recorded"})
        self.assertEqual(result["kind"], "ignored")


NOTE_DATE_DIR = ("Projects", "Bloodbank")


class PointerNoteTests(PublishedBase):
    """Story 4.2: every accepted published fact gets a `<name>.md` note."""

    def note_dir(self, date="2026-12-04") -> Path:
        return self.vault.joinpath(*NOTE_DATE_DIR, date)

    def _pointer_only(self, fact, *, date="2026-12-04", name=None):
        fetcher = FakeFetcher()
        proj = self.projector(fetcher)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(fetcher.calls, [])  # never fetched
        name = name or fact["data"]["artifact"]["name"]
        note = self.note_dir(date) / f"{name}.md"
        self.assertEqual(self.tree(), [str(note.relative_to(self.vault))])  # the note and nothing else
        [row] = self.rows(proj)
        self.assertEqual(row["event_id"], fact["id"])
        self.assertEqual(row["vault_path"], str(note))
        self.assertEqual(proj.state.counts(), {"bloodbank": 1})
        self.assertEqual(proj.state.holds(), [])
        return proj, note, note.read_text()

    def test_video_note_has_title_kind_host_date_and_the_public_link(self):
        fact = _load("project.artifact.published.video.json")  # published_at 2026-12-04T16:10:40Z, no url_date
        proj, note, text = self._pointer_only(fact)
        self.assertEqual(note.name, "contract-probe-video.md")
        self.assertIn('title: "Contract probe: video"', text)
        self.assertIn('kind: "video"', text)
        self.assertIn('host: "r2-video"', text)
        self.assertIn('date: "2026-12-04"', text)
        self.assertIn('entry_url: "https://v.delo.sh/7e2c4f9a0b1d3856/contract-probe-video"', text)
        self.assertIn("# Contract probe: video", text)
        self.assertIn("- Link: <https://v.delo.sh/7e2c4f9a0b1d3856/contract-probe-video>", text)
        self.assertIn("Bytes: not in the vault (host r2-video is pointer-only)", text)
        self.assertNotIn("vault_folder", text)
        self.assertNotIn("big-chungus", text)  # origin.machine
        self.assertNotIn("contract-probe\"", text)  # origin.agent
        self.assertEqual(proj.handle(fact)["kind"], "duplicate")

    def test_video_date_rolls_the_new_york_day(self):
        fact = _load("project.artifact.published.video.json")
        fact["data"]["origin"]["published_at"] = "2026-12-05T03:30:00Z"  # 22:30 on the 4th in NY
        self._pointer_only(fact, date="2026-12-04")
        self.setUp()
        fact["data"]["origin"]["published_at"] = "2026-12-05T05:30:00Z"  # 00:30 on the 5th
        self._pointer_only(fact, date="2026-12-05")

    def test_gallery_note_carries_the_gallery_kind(self):
        fact = make_fact({"index.html": b"<h1>g</h1>"}, host="r2-video", kind="gallery", name="shots")
        _proj, _note, text = self._pointer_only(fact)
        self.assertIn('kind: "gallery"', text)
        self.assertIn("Kind: gallery", text)

    def test_share_note_records_no_link_and_no_token(self):
        token_hash = sha(b"bearer-token-SECRET")
        fact = make_fact(PAGE, host="minio-share", share_token_sha256=token_hash, published_at="2026-12-04T16:00:02Z")
        proj, note, text = self._pointer_only(fact)
        self.assertIn('host: "minio-share"', text)
        self.assertIn("not recorded (share links are bearer secrets)", text)
        self.assertNotIn("entry_url", text)
        self.assertNotIn("Link: <", text)
        self.assertNotIn("/share/", text)
        self.assertNotIn(token_hash, text)
        self.assertNotIn("share_token_sha256", text)
        self.assertIsNone(pm._SHARE_URL_RE.search(text))

    def test_over_64_mib_is_a_note_only_with_the_entry_url(self):
        fact = make_fact({"big.bin": b"x"}, declared_bytes={"big.bin": 65 * 1024 * 1024}, name="bigfile")
        _proj, _note, text = self._pointer_only(fact)
        self.assertIn('entry_url: "https://s3.delo.sh/projects/bloodbank/2026-12-04/bigfile/big.bin"', text)
        self.assertIn("Bytes: not in the vault (over 64 MiB)", text)
        self.assertNotIn("vault_folder", text)

    def test_a_null_sha256_is_a_note_only_with_the_entry_url(self):
        fact = make_fact(PAGE, null_sha=("assets/style.css",))
        _proj, _note, text = self._pointer_only(fact, name="probe-page")
        self.assertIn("entry_url:", text)
        self.assertIn("Bytes: not in the vault (a file has no sha256)", text)

    def test_page_gets_files_plus_a_note_next_to_the_folder(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(
            self.tree(self.folder.parent),
            ["probe-page.md", "probe-page/assets/style.css", "probe-page/index.html"],
        )
        text = (self.folder.parent / "probe-page.md").read_text()
        art = fact["data"]["artifact"]
        self.assertIn(f'entry_url: "{art["entry_url"]}"', text)
        self.assertIn('vault_folder: "probe-page"', text)
        self.assertIn("Vault copy: `probe-page/` next to this note", text)
        [row] = self.rows(proj)
        self.assertEqual(row["vault_path"], str(self.folder))  # the folder, not the note
        # replay writes nothing new
        files, calls = self.tree(), len(fetcher.calls)
        self.assertEqual(proj.handle(fact)["kind"], "duplicate")
        self.assertEqual((self.tree(), len(fetcher.calls)), (files, calls))

    def test_the_note_carries_the_actual_folder_name_after_a_clash(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.folder.parent.mkdir(parents=True)
        self.folder.write_bytes(b"a created-input file")  # a file where the folder goes
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        sibling = f"probe-page-{fact['data']['artifact']['artifact_id'].replace('-', '')[:8]}"
        text = (self.folder.parent / "probe-page.md").read_text()
        self.assertIn(f'vault_folder: "{sibling}"', text)
        self.assertEqual(self.rows(proj)[0]["vault_path"], str(self.folder.parent / sibling))

    def test_crash_replay_lands_identical_with_one_row_and_no_extra_files(self):
        for fact, label in ((make_fact(PAGE), "page"), (_load("project.artifact.published.video.json"), "video")):
            with self.subTest(label):
                self.setUp()
                proj = self.projector(FakeFetcher(fact, PAGE) if label == "page" else FakeFetcher())
                self.assertEqual(proj.handle(fact)["kind"], "projected")
                files = self.tree()
                proj.state._db.execute("DELETE FROM projections")  # crash after the writes, before the row
                proj.state._db.commit()
                result = proj.handle(fact)
                self.assertEqual((result["kind"], result["write"]), ("projected", "identical"))
                self.assertEqual(self.tree(), files)
                self.assertEqual(len(self.rows(proj)), 1)

    def test_republish_of_the_same_location_leaves_the_note_identical(self):
        first = make_fact(PAGE)
        second = make_fact({**PAGE, "index.html": b"<h1>new bytes</h1>"})  # new fact id, new manifest, same location
        self.assertNotEqual(first["id"], second["id"])
        new_bytes = b"<h1>new bytes</h1>"
        fetcher = FakeFetcher(first, PAGE)  # the same URLs serve whatever the object holds now
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        note = self.folder.parent / "probe-page.md"
        before = note.read_bytes()
        # the republished object now serves the new bytes at the same URL
        fetcher.put(second, "index.html", new_bytes)
        self.assertEqual(proj.handle(second)["kind"], "projected")
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.parent.glob("*.md")], ["probe-page.md"])  # no -<sha8> sibling

    def test_republished_video_with_a_new_id_is_one_note(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        proj.handle(fact)
        again = json.loads(json.dumps(fact))
        again["id"] = "bf71492a-ba45-58cb-a5a7-58a2e5f9eab6"
        again["data"]["artifact"]["manifest_sha256"] = "0" * 64  # a different manifest
        with unittest.mock.patch.object(pm, "validate_envelope"):
            self.assertEqual(proj.handle(again)["kind"], "projected")
        self.assertEqual(len(self.tree()), 1)
        self.assertEqual(len(self.rows(proj)), 2)

    def test_note_name_taken_by_a_file_keeps_it_and_lands_at_a_sha8_sibling(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        taken = self.note_dir() / "contract-probe-video.md"
        taken.parent.mkdir(parents=True)
        taken.write_bytes(b"a created-input file titled like the note")
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        self.assertEqual(taken.read_bytes(), b"a created-input file titled like the note")
        [row] = self.rows(proj)
        landed = Path(row["vault_path"])
        self.assertRegex(landed.name, r"^contract-probe-video-[0-9a-f]{8}\.md$")
        self.assertIn("# Contract probe: video", landed.read_text())
        # replay lands on the same sibling
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        files = self.tree()
        proj.handle(fact)
        self.assertEqual(self.tree(), files)

    @staticmethod
    def _obsidian_rewrite(path: Path) -> None:
        """What the vault's Obsidian plugin does to a new note: unquote the
        frontmatter values and add `pipeline-status: new`."""
        lines = path.read_text().split("\n")
        end = lines.index("---", 1)
        front = []
        for line in lines[1:end]:
            key, _, value = line.partition(": ")
            front.append(f"{key}: {json.loads(value) if value.startswith(chr(34)) else value}")
        path.write_text("\n".join(["---", *front, "pipeline-status: new", *lines[end:]]))

    def test_a_note_rewritten_by_the_vault_editor_is_still_recognised(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        note = self.note_dir() / "contract-probe-video.md"
        self._obsidian_rewrite(note)
        rewritten = note.read_bytes()
        self.assertIn(b"pipeline-status: new", rewritten)
        # crash replay (no row) and a republish of the same location with a new title
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["write"]), ("projected", "identical"), result)
        again = json.loads(json.dumps(fact))
        again["id"] = "bf71492a-ba45-58cb-a5a7-58a2e5f9eab6"
        again["data"]["artifact"]["title"] = "A new title"
        with unittest.mock.patch.object(pm, "validate_envelope"):
            result = proj.handle(again)
        self.assertEqual((result["kind"], result["write"]), ("projected", "identical"), result)
        self.assertEqual(self.tree(), ["Projects/Bloodbank/2026-12-04/contract-probe-video.md"])
        self.assertEqual(note.read_bytes(), rewritten)  # never overwritten
        self.assertEqual({r["vault_path"] for r in self.rows(proj)}, {str(note)})

    def test_a_rewritten_sibling_note_is_recognised_and_never_a_collision_loop(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        taken = self.note_dir() / "contract-probe-video.md"
        taken.parent.mkdir(parents=True)
        taken.write_bytes(b"someone else's note")
        proj.handle(fact)
        sibling = Path(self.rows(proj)[0]["vault_path"])
        self.assertNotEqual(sibling, taken)
        self._obsidian_rewrite(sibling)
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["write"]), ("projected", "identical"), result)
        self.assertEqual(len(self.tree()), 2)

    def test_another_artifacts_pointer_note_at_the_name_is_not_ours(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        taken = self.note_dir() / "contract-probe-video.md"
        taken.parent.mkdir(parents=True)
        taken.write_text("---\nartifact: pointer\nartifact_id: 00000000-0000-5000-8000-000000000000\n---\n")
        self.assertEqual(proj.handle(fact)["write"], "kept-new")
        self.assertRegex(Path(self.rows(proj)[0]["vault_path"]).name, r"^contract-probe-video-[0-9a-f]{8}\.md$")

    def test_a_symlink_at_the_note_name_is_not_read_through(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        _result, plan = proj.prepare_published(fact)
        outside = self.tmp / "outside.md"
        outside.write_bytes(pm.pointer_note(plan, None))  # a valid pointer note for this very artifact_id
        before = outside.read_bytes()
        link = self.note_dir() / "contract-probe-video.md"
        link.parent.mkdir(parents=True)
        os.symlink(outside, link)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "error", result)
        self.assertEqual(self.rows(proj), [])
        self.assertEqual(outside.read_bytes(), before)
        self.assertTrue(link.is_symlink())
        self.assertEqual(sorted(p.name for p in link.parent.iterdir()), ["contract-probe-video.md"])

    def test_pointer_note_identity(self):
        self.assertEqual(pm.pointer_note_identity(b'---\nartifact: pointer\nartifact_id: "x-1"\n---\n'), "x-1")
        self.assertEqual(pm.pointer_note_identity(b"---\nartifact: 'pointer'\nartifact_id: x-1\n---\n"), "x-1")
        self.assertIsNone(pm.pointer_note_identity(b"---\nartifact_id: x-1\n---\n"))
        self.assertIsNone(pm.pointer_note_identity(b"# no frontmatter\nartifact: pointer\n"))
        self.assertIsNone(pm.pointer_note_identity(b"\xff\xfe"))

    def test_note_name_taken_by_a_directory_lands_at_a_sha8_sibling(self):
        fact = _load("project.artifact.published.video.json")
        proj = self.projector(FakeFetcher())
        (self.note_dir() / "contract-probe-video.md").mkdir(parents=True)
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        [row] = self.rows(proj)
        landed = Path(row["vault_path"])
        self.assertRegex(landed.name, r"^contract-probe-video-[0-9a-f]{8}\.md$")
        self.assertTrue(landed.is_file())
        self.assertTrue((self.note_dir() / "contract-probe-video.md").is_dir())

    def test_unmapped_pointer_only_fact_is_held_then_projects_once_mapped(self):
        fact = _load("project.artifact.published.video.json")  # slug bloodbank
        proj = self.projector(FakeFetcher(), mapping={"other": "Projects/Other"})
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["hold_kind"]), ("held", "unmapped"))
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.rows(proj), [])
        (self.vault / "Projects" / "Bloodbank").mkdir(parents=True)
        proj.writer.mapping["bloodbank"] = "Projects/Bloodbank"
        [again] = list(proj.reproject_iter("bloodbank", {"mapped_to": "Projects/Bloodbank"}))
        self.assertEqual(again["kind"], "projected", again)
        self.assertEqual(self.tree(), ["Projects/Bloodbank/2026-12-04/contract-probe-video.md"])
        self.assertEqual(proj.state.holds(), [])

    def test_pointer_only_fact_with_a_missing_project_dir_is_held_and_nothing_is_created(self):
        fact = make_fact(PAGE, host="minio-share")
        proj = self.projector(FakeFetcher(), create_targets=False)
        result = proj.handle(fact)
        self.assertEqual((result["kind"], result["hold_kind"]), ("held", "missing-target"))
        self.assertFalse((self.vault / "Projects").exists())

    def test_unsafe_name_on_a_pointer_only_fact_is_a_deadletter(self):
        for name in ("a/b", ".hidden", "line\nbreak", ".."):
            with self.subTest(name=name):
                self.setUp()
                fact = make_fact(PAGE, host="minio-share", name=name)
                proj = self.projector(FakeFetcher())
                result = proj.handle(fact)
                self.assertEqual((result["kind"], result["hold_kind"]), ("deadletter", "unsafe-path"))
                self.assertEqual(self.tree(), [])
                self.assertEqual(self.rows(proj), [])

    def test_manifest_paths_of_a_pointer_only_fact_are_not_checked_because_they_are_not_written(self):
        fact = make_fact({"index.html": b"a", ".hidden/x": b"b"}, host="r2-video", name="clip")
        proj = self.projector(FakeFetcher())
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        self.assertEqual(self.tree(), ["Projects/Bloodbank/2026-12-04/clip.md"])

    def test_note_is_valid_yaml_for_any_title(self):
        title = 'He said "hi"\nline two: \\ \u2028 \x85 # {x} \ud800'
        fact = make_fact(PAGE, host="r2-video")
        fact["data"]["artifact"]["title"] = title
        proj = self.projector(FakeFetcher())
        with unittest.mock.patch.object(pm, "validate_envelope"):
            self.assertEqual(proj.handle(fact)["kind"], "projected")
        raw = Path(self.rows(proj)[0]["vault_path"]).read_bytes()
        text = raw.decode("utf-8")  # valid UTF-8 even with a lone surrogate in the title
        front = text.split("---\n")[1]
        title_line = [ln for ln in front.splitlines() if ln.startswith("title: ")]
        self.assertEqual(len(title_line), 1)  # the newline did not break out of the scalar
        self.assertNotIn("\u2028", front)
        self.assertNotIn("\x85", front)
        body_title = [ln for ln in text.splitlines() if ln.startswith("# ")]
        self.assertEqual(len(body_title), 1)  # collapsed to one line

    def test_note_is_built_only_from_an_allowlist_and_unknown_hosts_get_no_link(self):
        base = dict(
            envelope={}, event_id="e", artifact_id="a", slug="bb", name="n", date_folder="2026-12-05",
            manifest_sha256="m" * 64, files=[], title="T", kind="page",
        )
        share = "https://s3.delo.sh/share/abc/def/index.html?X-Amz-Signature=zzz"
        for host in ("minio-share", "minio-private", "some-future-host"):
            with self.subTest(host=host):
                text = pm.pointer_note(pm.PublishedPlan(**base, host=host, entry_url="https://example.invalid/x"), None).decode()
                self.assertNotIn("example.invalid", text)
                self.assertIn("not recorded", text)
        for host in pm.PUBLIC_HOSTS:  # even a public host never writes a share-shaped URL
            with self.subTest(host=host, share=True):
                text = pm.pointer_note(pm.PublishedPlan(**base, host=host, entry_url=share), None).decode()
                self.assertNotIn("/share/", text)
                self.assertIsNone(pm._SHARE_URL_RE.search(text))
        text = pm.pointer_note(pm.PublishedPlan(**base, host="r2-video", entry_url="https://v.delo.sh/t/n"), None).decode()
        self.assertIn('entry_url: "https://v.delo.sh/t/n"', text)

    def test_a_link_with_angle_brackets_does_not_use_the_autolink_form(self):
        base = dict(
            envelope={}, event_id="e", artifact_id="a", slug="bb", name="n", date_folder="2026-12-05",
            manifest_sha256="m" * 64, files=[], title="T", kind="video", host="r2-video",
        )
        for url in ("https://v.delo.sh/t/a>b", "https://v.delo.sh/t/a<b"):
            with self.subTest(url=url):
                text = pm.pointer_note(pm.PublishedPlan(**base, entry_url=url), None).decode()
                lines = [ln for ln in text.splitlines() if ln.startswith("- Link: ")]
                self.assertEqual(len(lines), 1)
                self.assertNotIn("- Link: <", lines[0])


class OwnershipTests(PublishedBase):
    """DW-33 and the republish gate finding: the sink records (vault_path, sha) of every file it
    writes, replaces an untouched one in place, drops what the new manifest dropped, and keeps a
    -<sha8> sibling only for a file a human edited. Two artifacts never share a folder."""

    NEW = b"<h1>new bytes</h1>"

    def _republish(self, proj, fetcher, files, **kw):
        second = make_fact(files, **kw)
        for path, blob in files.items():
            fetcher.put(second, path, blob)
        return second, proj.handle(second)

    def test_republish_replaces_untouched_files_in_place(self):
        first = make_fact(PAGE)
        fetcher = FakeFetcher(first, PAGE)
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        second, result = self._republish(proj, fetcher, {**PAGE, "index.html": self.NEW})
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(result["write"], "written")
        self.assertEqual((self.folder / "index.html").read_bytes(), self.NEW)
        self.assertEqual(self.tree(self.folder.parent), sorted(
            ["probe-page.md", "probe-page/assets/style.css", "probe-page/index.html"]))  # no -<sha8> sibling

    def test_republish_removes_files_the_new_manifest_dropped(self):
        first = make_fact(PAGE)
        fetcher = FakeFetcher(first, PAGE)
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        _, result = self._republish(proj, fetcher, {"index.html": self.NEW})
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(self.tree(self.folder), ["index.html"])
        self.assertFalse((self.folder / "assets").exists())  # the emptied directory goes too

    def test_a_hand_edited_file_is_kept_and_the_new_bytes_take_a_sibling(self):
        first = make_fact(PAGE)
        fetcher = FakeFetcher(first, PAGE)
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        (self.folder / "index.html").write_bytes(b"my own words")
        _, result = self._republish(proj, fetcher, {**PAGE, "index.html": self.NEW})
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual((self.folder / "index.html").read_bytes(), b"my own words")
        self.assertEqual((self.folder / f"index-{sha(self.NEW)[:8]}.html").read_bytes(), self.NEW)

    def test_a_hand_edited_dropped_file_is_never_deleted(self):
        first = make_fact(PAGE)
        fetcher = FakeFetcher(first, PAGE)
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        (self.folder / "assets" / "style.css").write_bytes(b"mine")
        self._republish(proj, fetcher, {"index.html": PAGE["index.html"]})
        self.assertEqual((self.folder / "assets" / "style.css").read_bytes(), b"mine")

    def test_the_obsidian_plugin_frontmatter_is_not_an_edit(self):
        # The plugin prepends `pipeline-status: new` to every new .md: that must neither fork a
        # -<sha8> sibling on replay nor block a real republish.
        files = {"index.html": b"<h1>a</h1>", "notes.md": b"# notes\n"}
        first = make_fact(files)
        fetcher = FakeFetcher(first, files)
        proj = self.projector(fetcher)
        self.assertEqual(proj.handle(first)["kind"], "projected")
        md = self.folder / "notes.md"
        md.write_bytes(b"---\npipeline-status: new\n---\n" + files["notes.md"])
        proj.state._db.execute("DELETE FROM projections")  # crash/replay: the same fact lands again
        proj.state._db.commit()
        self.assertEqual(proj.handle(first)["kind"], "projected")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["index.html", "notes.md"])
        newer = {**files, "notes.md": b"# notes v2\n"}
        _, result = self._republish(proj, fetcher, newer)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(md.read_bytes(), b"# notes v2\n")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["index.html", "notes.md"])

    def test_a_second_artifact_of_the_same_name_gets_its_own_folder(self):
        first = make_fact(PAGE)
        proj = self.projector(FakeFetcher(first, PAGE))
        self.assertEqual(proj.handle(first)["kind"], "projected")
        other = make_fact({"index.html": b"<h1>another</h1>"}, slug="elsewhere")  # a different project, same name+day
        fetcher = FakeFetcher(other, {"index.html": b"<h1>another</h1>"})
        proj.fetcher = fetcher
        proj.writer.mapping["elsewhere"] = "Projects/Bloodbank"  # two slugs, one vault folder
        result = proj.handle(other)
        self.assertEqual(result["kind"], "projected", result)
        token = other["data"]["artifact"]["artifact_id"].replace("-", "")[:8]
        sibling = self.folder.with_name(f"probe-page-{token}")
        self.assertEqual((sibling / "index.html").read_bytes(), b"<h1>another</h1>")
        self.assertEqual((self.folder / "index.html").read_bytes(), PAGE["index.html"])  # the first one is untouched
        self.assertEqual(len(proj.state.folder_owners(str(self.folder))), 1)


class ShareLeakTests(PublishedBase):
    """No share token, share URL or share_token_sha256 in the vault, logs, results or hold/projection rows."""

    TOKEN = "tok-SECRET-9f3a"

    def _dump(self, proj) -> str:
        parts = []
        for path in sorted(self.vault.rglob("*")):
            if path.is_file():
                parts.append(path.read_text(errors="replace"))
        parts += [json.dumps(self.rows(proj)), json.dumps(proj.state.holds(include_resolved=True), default=str)]
        return "\n".join(parts)

    def _assert_clean(self, text: str, token_hash: str, label: str):
        self.assertIsNone(pm._SHARE_URL_RE.search(text), label)
        self.assertNotIn(token_hash, text, label)
        self.assertNotIn(self.TOKEN, text, label)
        self.assertNotIn("s3.delo.sh/share/", text, label)
        self.assertNotIn("share_token_sha256", text, label)

    def test_share_fact_through_handle_leaves_no_secret_anywhere(self):
        token_hash = sha(self.TOKEN.encode())
        fact = make_fact(PAGE, host="minio-share", share_token_sha256=token_hash)
        self.assertIn(token_hash, json.dumps(fact))  # the fact does carry the hash
        proj = self.projector(FakeFetcher())
        with self.assertLogs(level="DEBUG") as logs:
            result = proj.handle(fact)
            pm.log.debug("flush")  # assertLogs needs at least one record
        self.assertEqual(result["kind"], "projected")
        self._assert_clean(self._dump(proj) + json.dumps(result) + "\n".join(logs.output), token_hash, "handle")

    def test_unmapped_share_fact_then_mapped_through_the_runtime_leaves_no_secret(self):
        token_hash = sha(self.TOKEN.encode())
        fact = make_fact(PAGE, host="minio-share", slug="newproj", share_token_sha256=token_hash)
        proj = self.projector(FakeFetcher(), mapping={"bloodbank": "Projects/Bloodbank"})
        rt = pm.Runtime(proj, resolve_mode="off")
        msg = FakeMsg(pm.PUBLISHED_SUBJECT, fact)
        with self.assertLogs(level="DEBUG") as logs:
            asyncio.run(rt._handle(msg))
            self.assertTrue(msg.acked)
            self.assertEqual([h["kind"] for h in proj.state.holds()], ["unmapped"])
            (self.vault / "Projects" / "NewProj").mkdir(parents=True)
            proj.writer.mapping["newproj"] = "Projects/NewProj"
            counts = asyncio.run(rt._reproject("newproj", {"mapped_to": "Projects/NewProj"}))
            pm.log.debug("flush")
        self.assertEqual(counts["projected"], 1)
        self.assertEqual(self.tree(), ["Projects/NewProj/2026-12-04/probe-page.md"])
        self._assert_clean(self._dump(proj) + "\n".join(logs.output) + json.dumps(counts), token_hash, "runtime")
        # the held envelope is preserved for re-projection, and that is the only place the fact's hash lives
        # (it is a hash, not the token): the hold row's reason and detail columns stay clean.


class TwoInputTests(PublishedBase):
    def _created_write(self, proj, title: str, data: bytes):
        base = proj.writer.destination(slug="bloodbank", date_folder="2026-12-04", title=title)
        return proj.writer.write(path=base, data=data, sha=sha(data))

    def test_created_file_named_like_the_folder_sends_published_to_a_sibling_folder(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        outcome, path = self._created_write(proj, "probe-page", b"a created-input file")
        self.assertEqual(outcome, "written")
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        sibling = self.folder.with_name(f"probe-page-{fact['data']['artifact']['artifact_id'].replace('-', '')[:8]}")
        self.assertEqual(path.read_bytes(), b"a created-input file")  # untouched
        self.assertEqual((sibling / "index.html").read_bytes(), PAGE["index.html"])
        self.assertEqual((sibling / "assets" / "style.css").read_bytes(), PAGE["assets/style.css"])
        self.assertEqual(self.rows(proj)[0]["vault_path"], str(sibling))
        # replay (crash before the row) lands in the same sibling, no third entry
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        files = self.tree()
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        self.assertEqual(self.tree(), files)

    def test_published_folder_named_like_a_created_file_sends_the_file_to_a_sibling(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        data = b"a created-input file"
        outcome, path = self._created_write(proj, "probe-page", data)
        self.assertEqual(outcome, "kept-new")
        self.assertEqual(path.name, f"probe-page-{sha(data)[:8]}")
        self.assertEqual(path.read_bytes(), data)
        self.assertTrue((self.folder / "index.html").exists())  # the folder is untouched
        # the same write again is identical, not another sibling
        self.assertEqual(self._created_write(proj, "probe-page", data)[0], "kept-new")
        self.assertEqual(len([p for p in self.folder.parent.iterdir()]), 3)  # folder, created sibling, note

    def test_a_human_file_named_assets_inside_the_folder_sends_assets_to_a_sibling_directory(self):
        """DW-34: the substitution runs on every component from subst_from on, not only the folder itself
        (index >= subst_from). A regression to == would turn this nested clash into MappingError -> a hold."""
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.folder.mkdir(parents=True)
        human = self.folder / "assets"
        human.write_bytes(b"a file a human wrote, not a projection")
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual(human.read_bytes(), b"a file a human wrote, not a projection")  # untouched
        self.assertTrue(human.is_file() and not human.is_symlink())
        self.assertEqual((self.folder / "index.html").read_bytes(), PAGE["index.html"])
        sub = self.folder / f"assets-{fact['data']['artifact']['artifact_id'].replace('-', '')[:8]}"
        self.assertEqual((sub / "style.css").read_bytes(), PAGE["assets/style.css"])
        # replay lands in the same sibling directory, no third entry
        proj.state._db.execute("DELETE FROM projections")
        proj.state._db.commit()
        files = self.tree()
        self.assertEqual(proj.handle(fact)["kind"], "projected")
        self.assertEqual(self.tree(), files)

    def test_a_symlink_where_the_folder_goes_is_still_refused(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        target = self.tmp / "elsewhere"
        target.mkdir()
        self.folder.parent.mkdir(parents=True)
        os.symlink(target, self.folder)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "error")
        self.assertEqual(list(target.iterdir()), [])


class FakeMsg:
    def __init__(self, subject: str, envelope: dict, num_delivered: int = 1):
        self.subject = subject
        self.data = json.dumps(envelope).encode()
        self.metadata = unittest.mock.Mock(num_delivered=num_delivered)
        self.acked = False
        self.naked = False
        self.nak_delay: float | None = None

    async def ack(self):
        self.acked = True

    async def nak(self, delay=0):
        self.naked = True
        self.nak_delay = delay


class RuntimeRoutingTests(PublishedBase):
    def _send(self, proj, subject, envelope, num_delivered=1):
        rt = pm.Runtime(proj, resolve_mode="off")
        msg = FakeMsg(subject, envelope, num_delivered)
        asyncio.run(rt._handle(msg))
        return msg

    def test_published_message_projected_is_acked(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        msg = self._send(proj, pm.PUBLISHED_SUBJECT, fact)
        self.assertTrue(msg.acked and not msg.naked)
        self.assertTrue((self.folder / "index.html").exists())

    def test_a_deleted_fact_writes_and_deletes_nothing_in_the_vault(self):
        """Story 5.3 (AD-17): the vault sink never deletes. A ``deleted`` fact, however it is routed,
        leaves the vault copy, the pointer note and the projection row exactly as they were."""
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        self.assertTrue(self._send(proj, pm.PUBLISHED_SUBJECT, fact).acked)

        def snapshot():
            files = {
                str(p.relative_to(self.vault)): p.read_bytes() for p in sorted(self.vault.rglob("*")) if p.is_file()
            }
            return files, proj.state.counts(), proj.state.holds()

        before = snapshot()
        self.assertTrue(before[0] and before[1] == {"bloodbank": 1})
        deleted = _load("project.artifact.deleted.projects.json")
        self.assertEqual(deleted["type"], "bloodbank.project.artifact.deleted")
        for subject in (
            "bloodbank.evt.project.artifact.deleted", pm.PUBLISHED_SUBJECT, pm.PROJECTOR_SUBJECT,
        ):
            msg = self._send(proj, subject, deleted)
            self.assertTrue(msg.acked and not msg.naked, subject)  # foreign: acked, never retried
            self.assertEqual(snapshot(), before, subject)
        self.assertTrue((self.folder / "index.html").exists())

    def test_published_message_held_note_and_deadlettered_are_acked(self):
        proj = self.projector(FakeFetcher(), mapping={"bloodbank": "Projects/Bloodbank"})
        for fact in (
            make_fact(PAGE, slug="newproj"),  # held unmapped
            _load("project.artifact.published.video.json"),  # projected as a pointer note
            {**make_fact(PAGE, name="other"), "id": "not-a-uuid"},  # malformed
        ):
            msg = self._send(proj, pm.PUBLISHED_SUBJECT, fact)
            self.assertTrue(msg.acked and not msg.naked, fact["id"])

    def test_published_message_with_a_transient_fetch_failure_is_naked(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        fetcher.put(fact, "index.html", pm.FetchError("GET failed: TimeoutError", permanent=False))
        msg = self._send(self.projector(fetcher), pm.PUBLISHED_SUBJECT, fact)
        self.assertTrue(msg.naked and not msg.acked)

    def test_transient_nak_backs_off_exponentially_and_caps(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        fetcher.put(fact, "index.html", pm.FetchError("GET failed: TimeoutError", permanent=False))
        proj = self.projector(fetcher)
        delays = {n: self._send(proj, pm.PUBLISHED_SUBJECT, fact, n).nak_delay for n in (1, 2, 3, 6, 7, 9)}
        self.assertEqual(delays, {1: 5, 2: 10, 3: 20, 6: 160, 7: 300, 9: 300})
        self.assertEqual(proj.state.holds(), [])

    def test_the_last_delivery_records_a_retry_exhausted_hold_and_acks(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        fetcher.put(fact, "index.html", pm.FetchError("GET failed: TimeoutError", permanent=False))
        proj = self.projector(fetcher)
        msg = self._send(proj, pm.PUBLISHED_SUBJECT, fact, pm.MAX_DELIVER)
        self.assertTrue(msg.acked and not msg.naked)
        [hold] = proj.state.holds()
        self.assertEqual(hold["kind"], "retry-exhausted")
        self.assertEqual(hold["event_id"], fact["id"])
        self.assertIn("GET failed: TimeoutError", hold["reason"])
        self.assertEqual(self.rows(proj), [])
        self.assertEqual(self.tree(), [])
        # a redelivery that still fails changes nothing (the hold id is stable)
        self._send(proj, pm.PUBLISHED_SUBJECT, fact, pm.MAX_DELIVER)
        self.assertEqual(len(proj.state.holds()), 1)

    def test_a_crash_on_the_last_delivery_is_also_a_hold(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        with unittest.mock.patch.object(proj, "commit_published", side_effect=RuntimeError("boom")):
            msg = self._send(proj, pm.PUBLISHED_SUBJECT, fact, pm.MAX_DELIVER)
        self.assertTrue(msg.acked)
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["retry-exhausted"])

    def test_hold_retry_reprojects_a_retry_exhausted_hold(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        fetcher.put(fact, "index.html", pm.FetchError("GET failed: TimeoutError", permanent=False))
        proj = self.projector(fetcher)
        self._send(proj, pm.PUBLISHED_SUBJECT, fact, pm.MAX_DELIVER)
        mapping_file = self.tmp / "mapping.json"
        mapping_file.write_text(json.dumps(self.mapping))
        fetcher.put(fact, "index.html", PAGE["index.html"])  # MinIO is back
        args = argparse.Namespace(
            status=False, plan=False, holds=False, all=False, once=False, hold_resolve_map=None,
            hold_retry=True, mapping=str(mapping_file), vault_root=str(self.vault),
        )
        env = {"ARTIFACT_VAULT_STATE_DB": str(self.tmp / "state.sqlite3")}
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(pm, "UrllibFetcher", lambda *_a, **_k: fetcher):
            self.assertEqual(asyncio.run(pm.amain(args)), 0)
        self.assertTrue((self.folder / "index.html").exists())
        with pm.ProjectorState(self.tmp / "state.sqlite3") as st:
            self.assertEqual(st.holds(), [])
            self.assertEqual(st.counts(), {"bloodbank": 1})

    def test_created_message_error_keeps_the_fixed_nak(self):
        proj = self.projector(FakeFetcher())
        with unittest.mock.patch.object(proj, "_handle_created", return_value={"kind": "error", "detail": "no blob"}):
            msg = self._send(proj, pm.PROJECTOR_SUBJECT, {"id": "c1", "type": pm.ARTIFACT_TYPE}, pm.MAX_DELIVER)
        self.assertTrue(msg.naked and not msg.acked)
        self.assertEqual(msg.nak_delay, 5)
        self.assertEqual(proj.state.holds(), [])

    def test_a_crash_in_the_handler_is_naked(self):
        fact = make_fact(PAGE)
        proj = self.projector(FakeFetcher(fact, PAGE))
        with unittest.mock.patch.object(proj, "commit_published", side_effect=RuntimeError("boom")):
            msg = self._send(proj, pm.PUBLISHED_SUBJECT, fact)
        self.assertTrue(msg.naked and not msg.acked)

    def test_created_message_still_goes_to_the_old_path(self):
        proj = self.projector(FakeFetcher())
        created = {"id": "c1", "type": pm.ARTIFACT_TYPE}
        with unittest.mock.patch.object(proj, "_handle_created", return_value={"kind": "projected", "detail": "d"}) as h, \
                unittest.mock.patch.object(proj, "prepare_published") as prep:
            msg = self._send(proj, pm.PROJECTOR_SUBJECT, created)
        h.assert_called_once_with(created)
        prep.assert_not_called()
        self.assertTrue(msg.acked)

    def test_mismatched_subject_and_type_is_acked_as_foreign(self):
        fact = make_fact(PAGE)
        fetcher = FakeFetcher(fact, PAGE)
        proj = self.projector(fetcher)
        msg = self._send(proj, pm.PROJECTOR_SUBJECT, fact)  # published type on the created subject
        self.assertTrue(msg.acked)
        self.assertEqual(fetcher.calls, [])

    def test_parse_inputs(self):
        self.assertEqual(pm.parse_inputs("created,published"), ("created", "published"))
        self.assertEqual(pm.parse_inputs(" published "), ("published",))
        for bad in ("", "bogus", "created,bogus"):
            with self.assertRaises(ValueError):
                pm.parse_inputs(bad)

    def test_run_pumps_every_input_and_once_waits_for_all(self):
        proj = self.projector(FakeFetcher())
        rt = pm.Runtime(proj, resolve_mode="off")
        seen: list[str] = []

        class Sub:
            def __init__(self, name, msgs):
                self.name, self.msgs = name, msgs

            async def fetch(self, batch, timeout):
                if self.msgs:
                    out, self.msgs = self.msgs, []
                    return out
                await asyncio.sleep(0.01)
                raise TimeoutError

        async def handle(msg):
            seen.append(msg)

        rt._subs = {"created": Sub("c", ["c1"]), "published": Sub("p", ["p1", "p2"])}
        rt._handle = handle  # type: ignore[assignment]

        rt.once_idle_s = 0.05

        async def go():
            await rt.run(once=True)

        with unittest.mock.patch.object(pm.resolver, "jev_key", return_value=None):
            asyncio.run(go())
        self.assertEqual(sorted(seen), ["c1", "p1", "p2"])


class RuntimeConnectTests(PublishedBase):
    """Which durables Runtime.connect creates, and with which ConsumerConfig."""

    def _connect(self, **kwargs):
        calls: list[dict] = []

        class Js:
            async def consumer_info(self, stream, durable):
                raise pm.nats.js.errors.NotFoundError

            async def pull_subscribe(self, subject, durable, stream, config):
                calls.append({"subject": subject, "durable": durable, "stream": stream, "config": config})
                return object()

        class Nc:
            def jetstream(self):
                return Js()

        async def fake_connect(*_a, **_k):
            return Nc()

        rt = pm.Runtime(self.projector(FakeFetcher()), resolve_mode="off")
        with unittest.mock.patch.object(pm.nats, "connect", fake_connect):
            asyncio.run(rt.connect("nats://x", "bloodbank-artifact-vault", **kwargs))
        return rt, {c["config"].durable_name: c for c in calls}

    def test_both_inputs_by_default_with_their_own_configs(self):
        rt, made = self._connect()
        self.assertEqual(sorted(rt._subs), ["created", "published"])
        self.assertEqual(sorted(made), ["bloodbank-artifact-vault", "bloodbank-artifact-vault-published"])
        created = made["bloodbank-artifact-vault"]["config"]
        published = made["bloodbank-artifact-vault-published"]["config"]
        self.assertEqual(created.filter_subject, pm.PROJECTOR_SUBJECT)
        self.assertEqual(published.filter_subject, pm.PUBLISHED_SUBJECT)
        self.assertEqual(created.ack_wait, 30)
        self.assertEqual(published.ack_wait, 300)
        for cfg in (created, published):
            self.assertEqual(cfg.deliver_policy, pm.DeliverPolicy.NEW)
            self.assertEqual(cfg.ack_policy, pm.AckPolicy.EXPLICIT)
            self.assertEqual(cfg.max_deliver, pm.MAX_DELIVER)
        for call in made.values():
            self.assertEqual(call["stream"], pm.EVENTS_STREAM)
            self.assertEqual(call["subject"], call["config"].filter_subject)

    def test_backfill_replays_everything(self):
        _rt, made = self._connect(backfill=True)
        for call in made.values():
            self.assertEqual(call["config"].deliver_policy, pm.DeliverPolicy.ALL)

    def test_a_custom_published_durable_name(self):
        _rt, made = self._connect(published_durable="custom-published")
        self.assertEqual(sorted(made), ["bloodbank-artifact-vault", "custom-published"])

    def test_created_only_creates_one_durable(self):
        rt, made = self._connect(inputs=("created",))
        self.assertEqual(list(rt._subs), ["created"])
        self.assertEqual(list(made), ["bloodbank-artifact-vault"])

    def test_published_only_creates_one_durable(self):
        rt, made = self._connect(inputs=("published",))
        self.assertEqual(list(rt._subs), ["published"])
        self.assertEqual(list(made), ["bloodbank-artifact-vault-published"])

    def test_no_inputs_is_an_error(self):
        with self.assertRaises(ValueError):
            self._connect(inputs=())


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        if self.headers.get("Authorization") or self.headers.get("Cookie"):
            self.send_error(400)
            return
        if self.path == "/ok":
            body = b"0123456789" * 10
        elif self.path == "/empty":
            body = b""
        elif self.path in ("/gone", "/forbidden", "/missing"):
            self.send_error({"/gone": 410, "/forbidden": 403, "/missing": 404}[self.path])
            return
        else:
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeS3Client:
    """The one boto3 call S3PrivateFetcher makes: get_object, shaped like botocore's."""

    class Error(Exception):
        def __init__(self, code: str):
            super().__init__(code)
            self.response = {"Error": {"Code": code, "Message": "x"}}

    class Body:
        def __init__(self, data: bytes):
            self._data = data
            self.closed = False

        def read(self, n: int = -1) -> bytes:
            out, self._data = (self._data[:n], self._data[n:]) if n >= 0 else (self._data, b"")
            return out

        def close(self) -> None:
            self.closed = True

    def __init__(self, objects: dict[str, bytes | str] | None = None):
        self.objects = dict(objects or {})
        self.calls: list[dict] = []
        self.bodies: list = []

    def get_object(self, **kw):
        self.calls.append(kw)
        value = self.objects.get(kw["Bucket"] + "/" + kw["Key"])
        if value is None:
            raise self.Error("NoSuchKey")
        if isinstance(value, str):
            raise self.Error(value)  # an error code, e.g. AccessDenied
        body = self.Body(value)
        self.bodies.append(body)
        return {"Body": body}


def private_objects(fact: dict, blobs: dict[str, bytes]) -> dict[str, bytes]:
    art = fact["data"]["artifact"]
    slug = fact["data"]["project"]["slug"]
    return {
        f"artifact-private/{slug}/{art['name']}/{path}": blob for path, blob in blobs.items()
    }


class PrivateHostTests(PublishedBase):
    """Story 5.1: minio-private is fetched with the projector's OWN credential, and noted with no URL."""

    CRED = {
        "ARTIFACT_VAULT_PRIVATE_S3_ACCESS_KEY": "ak-test-only",
        "ARTIFACT_VAULT_PRIVATE_S3_SECRET_KEY": "sk-test-only",
    }

    def private_projector(self, client, env=None):
        fetcher = pm.HostDispatchFetcher(
            pm.UrllibFetcher(1), pm.S3PrivateFetcher(self.CRED if env is None else env, client=client)
        )
        return self.projector(fetcher)

    def private_fact(self, files=None, **kw):
        return make_fact(files or PAGE, host="minio-private", name="captured", **kw)

    @property
    def pfolder(self) -> Path:
        return self.vault / "Projects" / "Bloodbank" / "2026-12-04" / "captured"

    def test_private_fact_is_fetchable_not_pointer_only(self):
        fact = self.private_fact()
        self.assertIsNone(pm.pointer_reason_for(fact["data"]["artifact"]))
        self.assertEqual(pm.pointer_reason_for({"host": "minio-share", "files": []}), "host minio-share is pointer-only")

    def test_locator_is_the_raw_key_and_never_a_url(self):
        self.assertEqual(
            pm.private_locator("bloodbank", "captured", "dir one/a (1).md"),
            "s3://artifact-private/bloodbank/captured/dir one/a (1).md",
        )
        fact = self.private_fact()
        proj = self.projector(FakeFetcher())
        result, plan = proj.prepare_published(fact)
        self.assertIsNone(result)
        self.assertEqual(
            sorted(f.url for f in plan.files),
            ["s3://artifact-private/bloodbank/captured/assets/style.css", "s3://artifact-private/bloodbank/captured/index.html"],
        )
        self.assertTrue(all(not f.url.startswith("http") for f in plan.files))

    def test_files_land_in_the_vault_with_a_url_less_note(self):
        fact = self.private_fact()
        client = FakeS3Client(private_objects(fact, PAGE))
        proj = self.private_projector(client)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "projected", result)
        self.assertEqual((self.pfolder / "index.html").read_bytes(), PAGE["index.html"])
        self.assertEqual((self.pfolder / "assets" / "style.css").read_bytes(), PAGE["assets/style.css"])
        note = (self.pfolder.parent / "captured.md").read_text()
        self.assertIn('host: "minio-private"', note)
        self.assertIn("- Link: not recorded (private host, no link)", note)
        self.assertIn("vault_folder:", note)
        for needle in ("entry_url", "http://", "https://", "s3://", "artifact-private", "s3.delo.sh", "Link: <"):
            self.assertNotIn(needle, note)
        self.assertEqual(len(self.rows(proj)), 1)
        # every GET went to the private bucket, bounded to declared bytes + 1, bodies closed
        self.assertEqual({c["Bucket"] for c in client.calls}, {"artifact-private"})
        self.assertEqual(sorted(c["Key"] for c in client.calls), [
            "bloodbank/captured/assets/style.css", "bloodbank/captured/index.html",
        ])
        self.assertTrue(all(b.closed for b in client.bodies))

    def test_a_private_location_republished_on_a_later_day_lands_in_its_own_dated_folder(self):
        # no url_date for private: the dated folder follows the publish day, one per day, earlier ones kept
        day1 = self.private_fact(published_at="2026-12-04T16:00:02Z")
        v2 = {**PAGE, "index.html": b"<h1>v2</h1>"}
        day2 = self.private_fact(v2, published_at="2026-12-05T09:00:00Z")
        # the same keys hold different bytes on each day (the service superseded the location)
        proj = self.private_projector(FakeS3Client(private_objects(day1, PAGE)))
        self.assertEqual(proj.handle(day1)["kind"], "projected")
        project = self.vault / "Projects" / "Bloodbank"
        before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
        proj.fetcher.private = pm.S3PrivateFetcher(self.CRED, client=FakeS3Client(private_objects(day2, v2)))
        self.assertEqual(proj.handle(day2)["kind"], "projected")
        folder2 = project / "2026-12-05" / "captured"
        self.assertEqual((folder2 / "index.html").read_bytes(), b"<h1>v2</h1>")
        self.assertTrue((folder2.parent / "captured.md").is_file())
        self.assertEqual((self.pfolder / "index.html").read_bytes(), PAGE["index.html"])
        for path, blob in before.items():  # day 1 is untouched: the vault sink never deletes or rewrites
            self.assertEqual(path.read_bytes(), blob, path)

    def test_the_read_is_bounded(self):
        client = FakeS3Client({"artifact-private/bloodbank/captured/a.txt": b"x" * 100})
        fetcher = pm.S3PrivateFetcher(self.CRED, client=client)
        self.assertEqual(len(fetcher.fetch("s3://artifact-private/bloodbank/captured/a.txt", 11)), 11)

    def test_a_missing_object_is_a_permanent_fetch_mismatch_hold(self):
        fact = self.private_fact()
        client = FakeS3Client({k: v for k, v in private_objects(fact, PAGE).items() if k.endswith("index.html")})
        proj = self.private_projector(client)
        self._assert_mismatch_hold(proj, fact, proj.handle(fact))

    def _assert_mismatch_hold(self, proj, fact, result):
        self.assertEqual(result["kind"], "held", result)
        self.assertEqual(result["hold_kind"], "fetch-mismatch")
        self.assertEqual(self.tree(), [])
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["fetch-mismatch"])

    def test_access_denied_is_transient_never_a_hold(self):
        fact = self.private_fact()
        client = FakeS3Client({k: "AccessDenied" for k in private_objects(fact, PAGE)})
        proj = self.private_projector(client)
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "error", result)
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.rows(proj), [])
        self.assertEqual(proj.state.holds(), [])

    def test_a_missing_credential_writes_nothing_and_is_retried(self):
        fact = self.private_fact()
        proj = self.private_projector(FakeS3Client(private_objects(fact, PAGE)), env={})
        # no client injected: the fetcher must build one from the (empty) env and refuse
        proj.fetcher.private = pm.S3PrivateFetcher({})
        result = proj.handle(fact)
        self.assertEqual(result["kind"], "error", result)
        self.assertIn("not configured", result["detail"])
        self.assertNotIn("ak-test-only", result["detail"])
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.rows(proj), [])
        self.assertEqual(proj.state.holds(), [])

    def test_without_the_credential_the_last_delivery_records_a_retry_exhausted_hold(self):
        fact = self.private_fact()
        proj = self.private_projector(None, env={})
        proj.fetcher.private = pm.S3PrivateFetcher({})
        msg = RuntimeRoutingTests._send(self, proj, pm.PUBLISHED_SUBJECT, fact, pm.MAX_DELIVER)
        self.assertTrue(msg.acked)
        self.assertEqual([h["kind"] for h in proj.state.holds()], ["retry-exhausted"])
        self.assertEqual(self.tree(), [])

    def test_a_connection_error_is_transient(self):
        class Boom:
            def get_object(self, **kw):
                raise ConnectionResetError("reset")

        with self.assertRaises(pm.FetchError) as ctx:
            pm.S3PrivateFetcher(self.CRED, client=Boom()).fetch("s3://artifact-private/a/b/c", 10)
        self.assertFalse(ctx.exception.permanent)
        self.assertNotIn("sk-test-only", str(ctx.exception))

    def test_a_wrong_sha_is_a_permanent_hold_like_any_host(self):
        fact = self.private_fact()
        client = FakeS3Client(private_objects(fact, {**PAGE, "index.html": b"tampered!!!"}))
        proj = self.private_projector(client)
        self.assertEqual(proj.handle(fact)["hold_kind"], "fetch-mismatch")

    def test_the_dispatcher_never_sends_a_locator_to_the_anonymous_fetcher_nor_a_url_to_the_credential(self):
        public, private = FakeFetcher(), FakeFetcher()
        private.objects["s3://artifact-private/a/b/c"] = b"p"
        public.objects["https://s3.delo.sh/projects/a/b/c"] = b"u"
        disp = pm.HostDispatchFetcher(public, private)
        self.assertEqual(disp.fetch("s3://artifact-private/a/b/c", 5), b"p")
        self.assertEqual(disp.fetch("https://s3.delo.sh/projects/a/b/c", 5), b"u")
        self.assertEqual([u for u, _ in public.calls], ["https://s3.delo.sh/projects/a/b/c"])
        self.assertEqual([u for u, _ in private.calls], ["s3://artifact-private/a/b/c"])
        # and the stdlib fetcher alone refuses a locator, so a missing dispatcher can never leak a GET
        with self.assertRaises(pm.FetchError) as ctx:
            pm.UrllibFetcher(1).fetch("s3://artifact-private/a/b/c", 5)
        self.assertTrue(ctx.exception.permanent)

    def test_the_private_fetcher_refuses_another_bucket_and_a_plain_url(self):
        fetcher = pm.S3PrivateFetcher(self.CRED, client=FakeS3Client())
        for url in ("s3://projects/a/b/c", "s3://artifact-private", "https://s3.delo.sh/artifact-private/a/b/c"):
            with self.subTest(url=url), self.assertRaises(pm.FetchError) as ctx:
                fetcher.fetch(url, 5)
            self.assertTrue(ctx.exception.permanent)

    def test_the_public_hosts_list_is_unchanged(self):
        self.assertEqual(pm.PUBLIC_HOSTS, ("minio-projects", "r2-video"))

    def test_the_credential_is_only_read_by_the_private_fetcher(self):
        """The anonymous fetcher is built from no credential, and the default Projector wiring holds
        one dispatcher with both."""
        proj = self.projector(None)
        self.assertIsInstance(proj.fetcher, pm.HostDispatchFetcher)
        self.assertIsInstance(proj.fetcher.public, pm.UrllibFetcher)
        self.assertIsInstance(proj.fetcher.private, pm.S3PrivateFetcher)


class UrllibFetcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_reads_and_bounds_the_body(self):
        fetcher = pm.UrllibFetcher(5)
        self.assertEqual(len(fetcher.fetch(self.base + "/ok", 1000)), 100)
        self.assertEqual(len(fetcher.fetch(self.base + "/ok", 11)), 11)  # declared+1 detects an overrun
        self.assertEqual(fetcher.fetch(self.base + "/empty", 1), b"")

    def test_gone_is_permanent_and_server_trouble_is_transient(self):
        fetcher = pm.UrllibFetcher(5)
        for path in ("/gone", "/forbidden", "/missing"):
            with self.assertRaises(pm.FetchError) as ctx:
                fetcher.fetch(self.base + path, 10)
            self.assertTrue(ctx.exception.permanent, path)
        with self.assertRaises(pm.FetchError) as ctx:
            fetcher.fetch(self.base + "/boom", 10)
        self.assertFalse(ctx.exception.permanent)

    def test_connection_refused_is_transient_and_other_schemes_are_refused(self):
        fetcher = pm.UrllibFetcher(2)
        with self.assertRaises(pm.FetchError) as ctx:
            fetcher.fetch("http://127.0.0.1:1/x", 10)
        self.assertFalse(ctx.exception.permanent)
        with self.assertRaises(pm.FetchError) as ctx:
            fetcher.fetch("file:///etc/passwd", 10)
        self.assertTrue(ctx.exception.permanent)


if __name__ == "__main__":
    unittest.main()
