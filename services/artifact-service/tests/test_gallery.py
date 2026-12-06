"""Story 3.4: ``kind: gallery`` through the video path, one test per I/O-matrix row, over fakes.

A gallery is every item encoded with the per-clip steps of a video, then ONE page, a ``gallery.json``
item manifest and the 2N item objects, all under one token and committed as one fact. The publish
order is the 3.3 one (put, verify, purge every mutable output, https check, prune, purge the pruned
URLs); a changed item has a new content-hashed key, so the old one falls to the prune."""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import subprocess

import pytest

from artifact_service import contract
from artifact_service.pipeline import MAX_DELIVER
from artifact_service.video import Output, RunResult, SubprocessRunner, VideoEncoder, Workspace, render_gallery
from conftest import (
    GALLERY_SOURCES,
    GALLERY_TOKEN,
    FakeRunner,
    assert_wire_valid,
    make_gallery_command,
    make_video_command,
    probe_json,
)

NAME = "contract-probe-gallery"
PREFIX = GALLERY_TOKEN + "/"
BASE = "https://v.delo.sh"
EXISTING = "e" * 24


@pytest.fixture
def g(rig):
    r = rig(video=True)
    r.runner.content_keyed = True  # like real ffmpeg: one source, one output, in any workspace
    return r


def replies(r):
    return r.bus.reply_docs()


def terminal(r):
    return [d for d in replies(r) if d["data"]["state"] != "accepted"][-1]


def fact_of(r):
    (doc,) = r.bus.fact_docs()
    return doc


def held(r, token=GALLERY_TOKEN):
    return sorted(k[len(token) + 1 :] for k in r.vsink.keys() if k.startswith(token + "/"))


def url_of(path="", token=GALLERY_TOKEN, name=NAME):
    return f"{BASE}/{token}/{path or name}"


def manifest_of(r, token=GALLERY_TOKEN, name=NAME):
    return json.loads(r.vsink.objects[f"{token}/gallery.json"][0])


def media_keys(r, letter, ext):
    return [p for p in held(r) if re.fullmatch(rf"{NAME}-{letter}-[0-9a-f]{{10}}\.{ext}", p)]


# ---------------------------------------------------------------- two-item gallery


def test_a_two_item_gallery_publishes_the_page_the_manifest_and_two_objects_per_item(g):
    env = make_gallery_command(g, notes=["Warmer grade.", None])
    outcome, delivery = g.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.kind, outcome.host) == ("acked", "published", "gallery", "r2-video")
    assert g.states() == ["accepted", "published"] and delivery.acked == 1
    accepted, published = replies(g)
    for doc in (accepted, published):
        assert doc["data"]["artifact"]["entry_url"] == url_of()
        assert doc["data"]["artifact"]["kind"] == "gallery"
        assert "url_changed" not in doc["data"]

    paths = held(g)
    assert sorted(re.sub(r"-[0-9a-f]{10}", "-H", p) for p in paths) == sorted(
        [NAME, "gallery.json", f"{NAME}-a-H.mp4", f"{NAME}-a-H.jpg", f"{NAME}-b-H.mp4", f"{NAME}-b-H.jpg"]
    )
    # the right type and cache policy on every object
    for path in paths:
        _, content_type, cache = g.vsink.objects[PREFIX + path]
        if path == NAME:
            assert (content_type, cache) == ("text/html; charset=utf-8", "public, max-age=60, no-transform")
        elif path == "gallery.json":
            assert (content_type, cache) == ("application/json", "public, max-age=60, no-transform")
        else:
            immutable = "public, max-age=31536000, immutable, no-transform"
            assert (content_type, cache) == (("video/mp4" if path.endswith(".mp4") else "image/jpeg"), immutable)
        sha = hashlib.sha256(g.vsink.objects[PREFIX + path][0]).hexdigest()
        assert g.vsink.shas[PREFIX + path] == sha
        if path.endswith((".mp4", ".jpg")):
            assert path.rsplit("-", 1)[1].split(".")[0] == sha[:10]  # named by its own sha256

    # exactly one fact, of kind gallery, whose files are exactly the outputs
    fact = fact_of(g)
    artifact = fact["data"]["artifact"]
    assert artifact["kind"] == "gallery" and artifact["host"] == "r2-video"
    assert artifact["entry_url"] == url_of()
    assert sorted(f["path"] for f in artifact["files"]) == paths
    assert published["data"]["event_ids"] == [fact["id"]]
    assert len(g.bus.facts_by_id) == 1 and fact["data"]["origin"]["basis"] == "artifact_service"
    assert "take-a.mp4" not in {f["path"] for f in artifact["files"]}  # the fact never lists a source

    # the page: 2 cards, labels, 2 Pick buttons naming the letter, label and mp4 URL
    page = g.vsink.objects[PREFIX + NAME][0].decode()
    assert page.count('<article class="card"') == 2 and page.count('class="pick"') == 2
    a_mp4, b_mp4 = media_keys(g, "a", "mp4")[0], media_keys(g, "b", "mp4")[0]
    assert f'data-msg="Pick A: Take A ({url_of(a_mp4)})"' in page
    assert f'data-msg="Pick B: Take B ({url_of(b_mp4)})"' in page
    assert "Warmer grade." in page
    assert_wire_valid(g.bus)
    assert g.work_dirs() == []


def test_the_item_manifest_lists_the_items_in_order_with_the_encoded_media(g):
    g.deliver(make_gallery_command(g, notes=["Warmer grade.", None], description="Two takes"))
    doc = manifest_of(g)
    assert set(doc) == {"gallery", "title", "url", "items"}
    assert (doc["gallery"], doc["title"], doc["url"]) == (NAME, "Contract probe: gallery", url_of())
    assert [i["letter"] for i in doc["items"]] == ["A", "B"]
    assert [i["label"] for i in doc["items"]] == ["Take A", "Take B"]
    assert [i["notes"] for i in doc["items"]] == ["Warmer grade.", ""]
    files = {f["path"]: f for f in fact_of(g)["data"]["artifact"]["files"]}
    sources = {i: hashlib.sha256(GALLERY_SOURCES[i]).hexdigest() for i in (0, 1)}
    for index, item in enumerate(doc["items"]):
        assert set(item) == {
            "letter", "label", "notes", "video", "poster", "video_url", "poster_url", "sha256", "bytes",
            "duration", "width", "height", "source_path", "source_sha256",
        }
        for key in ("video", "poster"):
            assert item[key] in files and "/" not in item[key]
        assert item["video_url"] == url_of(item["video"]) and item["poster_url"] == url_of(item["poster"])
        assert (item["sha256"], item["bytes"]) == (files[item["video"]]["sha256"], files[item["video"]]["bytes"])
        assert hashlib.sha256(g.vsink.objects[PREFIX + item["video"]][0]).hexdigest() == item["sha256"]
        assert (item["width"], item["height"], item["duration"]) == (1920, 1080, 12.0)
        assert item["source_path"] == f"take-{'ab'[index]}.mp4" and item["source_sha256"] == sources[index]
    # canonical JSON, byte for byte
    raw = g.vsink.objects[PREFIX + "gallery.json"][0]
    assert raw == json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert str(g.work_root) not in raw.decode() and "/home/" not in raw.decode()


def test_a_gallery_serves_up_to_26_items_and_labels_them_a_to_z(g):
    sources = [b"CLIP-%02d\x00" % i * 8 for i in range(26)]
    env = make_gallery_command(g, sources=sources)
    outcome, _ = g.deliver(env)
    assert outcome.state == "published", terminal(g)
    assert [i["letter"] for i in manifest_of(g)["items"]] == [chr(65 + i) for i in range(26)]
    assert len(held(g)) == 2 + 2 * 26
    assert len(fact_of(g)["data"]["artifact"]["files"]) == 54


def test_each_item_goes_through_the_video_steps_in_its_own_scratch_directory(g):
    g.deliver(make_gallery_command(g))
    calls = g.runner.calls
    probes = [c for c in calls if "ffprobe" in c[:2] and "-show_streams" in c]
    assert len(probes) == 4  # each item: the source, then the encoded file
    assert len(g.runner.encodes()) == 2
    scratch = sorted({c[-1].rsplit("/tmp/", 1)[1] for c in calls if c[-1].endswith(("video.mp4", "poster.jpg"))})
    assert scratch == ["0/poster.jpg", "0/video.mp4", "1/poster.jpg", "1/video.mp4"]
    assert not any("-i" in c and "captions" in " ".join(c) for c in calls)


# ---------------------------------------------------------------- republish


def test_republishing_with_one_item_changed_puts_only_the_new_media_and_prunes_the_old_after_the_purge(g):
    first = make_gallery_command(g)
    g.deliver(first)
    old = set(g.vsink.keys())
    old_a = {k for k in old if "-a-" in k}
    old_b = {k for k in old if "-b-" in k}
    puts_before = list(g.vsink.put_keys)
    again = make_gallery_command(
        g, sources=[GALLERY_SOURCES[0], b"A-DIFFERENT-TAKE-B" * 40], requested_at="2026-12-05T16:20:00Z"
    )
    outcome, _ = g.deliver(again)
    assert outcome.state == "published", terminal(g)
    new = set(g.vsink.keys())
    assert old_a <= new and not (old_b & new)  # A's media is untouched, the old B is gone
    new_puts = g.vsink.put_keys[len(puts_before):]
    assert not any("-a-" in k for k in new_puts)  # A matched its stored sha256: not put again
    assert sorted(re.sub(r"-[0-9a-f]{10}", "-H", k) for k in new_puts) == sorted(
        [PREFIX + p for p in ("gallery.json", NAME, f"{NAME}-b-H.mp4", f"{NAME}-b-H.jpg")]
    )
    assert new_puts[-1] == PREFIX + NAME and new_puts[-2] == PREFIX + "gallery.json"  # mutable last, page last of all
    assert set(g.vsink.deletes) == old_b
    # the purge: every mutable output first (page, then the manifest), then the pruned URLs
    assert g.purger.calls[1] == [url_of(), url_of("gallery.json")]
    assert sorted(g.purger.calls[2]) == sorted(url_of(k[len(PREFIX):]) for k in old_b)
    purges = [i for i, e in enumerate(g.log) if e == "purge"]
    assert purges[1] < g.log.index("vdelete") < purges[2]
    # one URL, one new fact, the manifest and the page both name the new B
    assert len(g.bus.facts_by_id) == 2
    assert replies(g)[-1]["data"]["artifact"]["entry_url"] == url_of()
    new_b = media_keys(g, "b", "mp4")[0]
    assert manifest_of(g)["items"][1]["video"] == new_b
    assert new_b in g.vsink.objects[PREFIX + NAME][0].decode()
    assert held(g) == sorted(f["path"] for f in g.bus.fact_docs()[-1]["data"]["artifact"]["files"])
    assert_wire_valid(g.bus)


def test_the_page_and_the_manifest_are_checked_in_full_and_the_media_by_length(g):
    g.deliver(make_gallery_command(g))
    checks = {c[0][len(BASE) + 1 :].split("/", 1)[1]: c[3] for c in g.vcheck.calls}
    for path, full in checks.items():
        assert full is (path in (NAME, "gallery.json")), path
    assert set(checks) == set(held(g))


def test_a_video_republished_as_a_gallery_prunes_instead_of_conflicting(g):
    g.deliver(make_video_command(g, name=NAME, token=GALLERY_TOKEN))
    assert held(g) and any(p.endswith(".vtt") for p in held(g))
    outcome, _ = g.deliver(make_gallery_command(g, requested_at="2026-12-05T17:00:00Z"))
    assert outcome.state == "published", terminal(g)
    assert not any(p.endswith(".vtt") for p in held(g))
    assert held(g) == sorted(f["path"] for f in g.bus.fact_docs()[-1]["data"]["artifact"]["files"])
    # and back: a video over a gallery sheds the gallery's objects
    outcome, _ = g.deliver(make_video_command(g, name=NAME, token=GALLERY_TOKEN, requested_at="2026-12-05T18:00:00Z"))
    assert outcome.state == "published", terminal(g)
    assert "gallery.json" not in held(g) and not media_keys(g, "a", "mp4")


# ---------------------------------------------------------------- token authority


def test_a_name_already_in_r2_keeps_its_token_and_the_whole_gallery_goes_under_it(g):
    g.vsink.objects[f"{EXISTING}/{NAME}"] = (b"<html>legacy</html>", "text/html", "x")
    env = make_gallery_command(g)
    outcome, _ = g.deliver(env)
    assert outcome.state == "published", terminal(g)
    for doc in replies(g):
        assert doc["data"]["url_changed"] is True
        assert doc["data"]["artifact"]["entry_url"] == url_of(token=EXISTING)
    assert len(held(g, EXISTING)) == 6 and held(g) == []
    doc = manifest_of(g, EXISTING)
    assert doc["url"] == url_of(token=EXISTING)
    assert all(i["video_url"].startswith(f"{BASE}/{EXISTING}/") for i in doc["items"])
    page = g.vsink.objects[f"{EXISTING}/{NAME}"][0].decode()
    assert f"({BASE}/{EXISTING}/" in page and GALLERY_TOKEN not in page
    (row,) = g.ledger.token_overrides()
    assert (row["name"], row["sent_token"], row["kept_token"]) == (NAME, GALLERY_TOKEN, EXISTING)
    assert fact_of(g)["data"]["artifact"]["entry_url"] == url_of(token=EXISTING)


def test_a_token_holding_another_names_page_is_rejected_before_any_put(g):
    g.vsink.objects[PREFIX + "other-video"] = (b"<html>", "text/html", "x")
    outcome, _ = g.deliver(make_gallery_command(g))
    assert (outcome.state, outcome.code) == ("rejected", "token_conflict")
    assert g.vsink.put_count == 0 and g.vsink.deletes == [] and g.runner.calls == []
    assert g.states() == ["accepted", "rejected"] and g.work_dirs() == []


@pytest.mark.parametrize("other", [f"{NAME}-c", f"{NAME}-ab-0123456789.mp4", f"{NAME}-a-0123456789.png", "gallery.json.bak"])
def test_a_look_alike_key_under_the_token_is_still_a_conflict(g, other):
    g.vsink.objects[PREFIX + other] = (b"x", "application/octet-stream", "x")
    outcome, _ = g.deliver(make_gallery_command(g))
    assert (outcome.state, outcome.code) == ("rejected", "token_conflict")
    assert g.vsink.put_count == 0 and g.vsink.deletes == []


# ---------------------------------------------------------------- failures and redelivery


@pytest.mark.parametrize("stage", ["probe", "encode", "poster"])
def test_item_b_refused_by_ffmpeg_is_one_rejected_reply_and_nothing_is_put(g, stage):
    second_source = "/src/1."
    if stage == "probe":
        match = lambda a: a[0] == "ffprobe" and second_source in a[-1]
    elif stage == "encode":
        match = lambda a: "libx264" in a and any(second_source in x for x in a)
    else:
        match = lambda a: a[0] == "ffmpeg" and a[-1].endswith("/1/poster.jpg")
    g.runner.overrides.append((match, RunResult(1, "", "bad media")))
    # the fake sources are HEVC 4K, so every item transcodes and "encode" is reachable
    env = make_gallery_command(g)
    outcome, delivery = g.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.code) == ("acked", "rejected", "media_rejected")
    assert delivery.acked == 1 and not delivery.naks
    assert g.states() == ["accepted", "rejected"]
    error = terminal(g)["data"]["error"]
    assert error["retryable"] is False and str(g.work_root) not in error["message"]
    assert error["message"].startswith("item B: ") and len(error["message"]) <= 300
    assert g.ledger.row(env["command_id"])["final"] == 1
    assert not g.vsink.objects and not g.bus.facts_by_id and g.work_dirs() == []
    assert_wire_valid(g.bus)


def test_an_audio_only_item_in_a_gallery_becomes_an_audiogram(g):
    audio = probe_json(audio_only=True, acodec="opus", duration=10.0)
    g.runner.overrides.append(
        (lambda a: a[0] == "ffprobe" and a[-1].endswith("/src/1.mp4"), RunResult(0, audio, ""))
    )
    outcome, _ = g.deliver(make_gallery_command(g))
    assert outcome.state == "published", terminal(g)
    grams = [c for c in g.runner.calls if any("showwaves" in a for a in c)]
    assert len(grams) == 1 and grams[0][:2] == ["/opt/fake/heavy", "ffmpeg"] and any(a.endswith("/src/1.mp4") for a in grams[0])
    assert len(g.runner.encodes()) == 2  # item A transcoded, item B's audiogram is libx264 too
    posters = [c for c in g.runner.calls if c[-1].endswith("/1/poster.jpg")]
    assert posters and posters[0][posters[0].index("-ss") + 1] == "4.000"  # 40% of 10 s
    assert len(media_keys(g, "b", "mp4")) == 1 and len(media_keys(g, "b", "jpg")) == 1
    item = manifest_of(g)["items"][1]
    assert (item["width"], item["height"]) == (1920, 1080) and item["letter"] == "B"


def test_an_item_that_encodes_to_no_video_stream_is_rejected(g):
    g.runner.output_probe = probe_json(audio_only=True, acodec="aac")
    outcome, _ = g.deliver(make_gallery_command(g))
    assert (outcome.state, outcome.code) == ("rejected", "media_rejected")
    assert not g.vsink.objects


def test_a_partial_upload_resumes_without_putting_any_object_twice(g):
    g.vsink.fail_put = OSError("R2 reset")
    g.vsink.fail_put_key = lambda key: key.endswith("/" + NAME)  # the page goes last
    env = make_gallery_command(g)
    outcome, delivery = g.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks
    assert len(g.vsink.keys()) == 5 and not any(k.endswith("/" + NAME) for k in g.vsink.keys())  # media and manifest, no page
    assert g.work_dirs() == [env["idempotency_key"]]  # the finished encode is kept

    g.vsink.fail_put = None
    outcome, _ = g.deliver(env, n=2)
    assert outcome.state == "published"
    assert len(g.runner.encodes()) == 2  # one per item, never re-encoded on the resume
    assert len(g.vsink.put_keys) == 6 and len(set(g.vsink.put_keys)) == 6
    assert held(g) == sorted(f["path"] for f in fact_of(g)["data"]["artifact"]["files"])
    assert g.work_dirs() == []


def test_a_public_check_failure_on_the_manifest_is_transient(g):
    g.vcheck.fail = RuntimeError("public check: the served bytes differ")
    g.vcheck.fail_when = lambda url, full: url.endswith("gallery.json")
    env = make_gallery_command(g)
    outcome, delivery = g.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks and "published" not in g.states()
    outcome, _ = g.deliver(env, n=MAX_DELIVER)
    assert outcome.state == "failed" and outcome.code == "retries_exhausted"


def test_a_failed_purge_of_the_mutable_outputs_publishes_but_keeps_the_old_media(g):
    g.deliver(make_gallery_command(g))
    old = set(g.vsink.keys())
    g.purger.fail_when = lambda urls: urls[0] == url_of()
    again = make_gallery_command(
        g, sources=[GALLERY_SOURCES[0], b"ANOTHER-B" * 40], requested_at="2026-12-05T16:20:00Z"
    )
    outcome, _ = g.deliver(again)
    assert outcome.state == "published"
    assert g.vsink.deletes == [] and old <= set(g.vsink.keys())


# ---------------------------------------------------------------- replay, duplicate, serving


def test_a_duplicate_is_accepted_then_duplicate_with_the_first_fact_and_no_encode(g):
    first = make_gallery_command(g)
    g.deliver(first)
    fact_id = fact_of(g)["id"]
    calls, puts = len(g.runner.calls), g.vsink.put_count
    second = make_gallery_command(g, requested_at="2026-12-05T16:20:00Z")
    assert second["idempotency_key"] == first["idempotency_key"] and second["command_id"] != first["command_id"]
    outcome, _ = g.deliver(second)
    assert outcome.state == "duplicate"
    assert g.states() == ["accepted", "published", "accepted", "duplicate"]
    assert terminal(g)["data"]["event_ids"] == [fact_id]
    assert len(g.runner.calls) == calls and g.vsink.put_count == puts and len(g.bus.facts_by_id) == 1
    assert_wire_valid(g.bus)


def test_a_duplicate_with_a_lost_item_object_rebuilds_instead(g):
    g.deliver(make_gallery_command(g))
    victim = next(k for k in g.vsink.keys() if "-b-" in k and k.endswith(".mp4"))
    del g.vsink.objects[victim]
    outcome, _ = g.deliver(make_gallery_command(g, requested_at="2026-12-05T16:20:00Z"))
    assert outcome.state == "published" and victim in g.vsink.objects


def test_a_replay_is_byte_identical_with_no_accepted_no_encode_no_put(g):
    env = make_gallery_command(g)
    g.deliver(env)
    first, n = g.bus.replies[-1][0], len(g.bus.replies)
    calls, puts = len(g.runner.calls), g.vsink.put_count
    outcome, _ = g.deliver(env, n=2)
    assert outcome.replayed and g.bus.replies[n][0] == first and len(g.bus.replies) == n + 1
    assert len(g.runner.calls) == calls and g.vsink.put_count == puts


def test_a_gallery_without_video_ports_is_kind_not_served_with_no_accepted(rig):
    plain = rig()
    env = make_gallery_command(plain)
    outcome, delivery = plain.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "kind_not_served")
    assert plain.states() == ["rejected"] and delivery.acked == 1
    assert not plain.store.objects and plain.ledger.pending_outbox() == []


def test_a_gallery_with_only_one_of_the_two_video_ports_is_not_served(rig):
    r = rig(video=True)
    r.pipeline.ports.encoder = None
    outcome, _ = r.deliver(make_gallery_command(r))
    assert outcome.code == "kind_not_served" and "accepted" not in r.states()


def test_the_command_view_carries_a_deep_copy_of_the_items_for_a_gallery_only(g):
    env = make_gallery_command(g, notes=["n", None])
    view = contract.validate_command(env)
    assert [i["label"] for i in view.items] == ["Take A", "Take B"] and view.items[0]["notes"] == "n"
    env["data"]["artifact"]["items"][0]["label"] = "mutated"
    assert view.items[0]["label"] == "Take A"
    assert contract.validate_command(make_video_command()).items is None


# ---------------------------------------------------------------- the page


def test_the_page_escapes_every_label_and_note_and_uses_relative_and_absolute_urls(g):
    labels = ['Take <b>"A"</b> & co', "B's <script>alert(1)</script>"]
    notes = ["<img src=x onerror=1>", None]
    env = make_gallery_command(g, labels=labels, notes=notes, title="T <i>&</i>", description='D "q" <u>')
    outcome, _ = g.deliver(env)
    assert outcome.state == "published", terminal(g)
    page = g.vsink.objects[PREFIX + NAME][0].decode()
    for raw in ("<b>", "<script>alert", "<img src=x", "<i>", "<u>"):
        assert raw not in page
    assert page.count("<script>") == 1  # only the page's own
    assert html.escape(labels[0]) in page and html.escape(notes[0]) in page and html.escape("T <i>&</i>") in page
    # cards in order, bare relative filenames for the player, absolute URLs for og and Pick
    cards = re.findall(r'<article class="card" id="([a-z])"', page)
    assert cards == ["a", "b"]
    a_mp4, b_mp4 = media_keys(g, "a", "mp4")[0], media_keys(g, "b", "mp4")[0]
    a_jpg = media_keys(g, "a", "jpg")[0]
    assert f'<source src="{a_mp4}" type="video/mp4">' in page and f'poster="{a_jpg}"' in page
    assert f'href="{b_mp4}" download' in page
    assert f'data-msg="{html.escape("Pick B: " + labels[1] + " (" + url_of(b_mp4) + ")")}"' in page
    assert f'<meta property="og:image" content="{url_of(a_jpg)}">' in page
    assert '<meta property="og:image:width" content="1280">' in page and 'og:image:height" content="720"' in page
    assert f'<link rel="canonical" href="{url_of()}">' in page and f'<meta property="og:url" content="{url_of()}">' in page
    assert '<meta name="robots" content="noindex">' in page
    assert 'src="https://' not in page and 'poster="https://' not in page  # the player is relative
    assert page.count('preload="none"') == 2 and "0:12" in page and "1920×1080" in page
    # the legacy clipboard behaviour is all there
    for needle in ("navigator.clipboard", "execCommand", 'id="toast"', 'classList.add("picked")', "o.pause()"):
        assert needle in page


def test_the_default_description_and_a_noindex_gallery_even_when_indexable_is_set(g):
    env = make_gallery_command(g)
    env["data"]["artifact"]["video"]["indexable"] = True
    # the contract says the indexable flag is the producer's to set; a gallery is never indexable
    from core.validate import project_artifact_create_idempotency_key

    env["idempotency_key"] = project_artifact_create_idempotency_key(env["data"])
    outcome, _ = g.deliver(env)
    assert outcome.state == "published", terminal(g)
    page = g.vsink.objects[PREFIX + NAME][0].decode()
    assert '<meta name="description" content="2 versions to choose from">' in page
    assert 'name="robots" content="noindex"' in page


def test_the_page_and_manifest_bytes_are_deterministic(g, rig):
    other = rig(video=True)
    other.runner.content_keyed = True
    g.deliver(make_gallery_command(g, notes=["n", None]))
    other.deliver(make_gallery_command(other, notes=["n", None], command_id="11111111-0000-4000-8000-000000000001"))
    for path in (NAME, "gallery.json"):
        assert g.vsink.objects[PREFIX + path][0] == other.vsink.objects[PREFIX + path][0]


def test_render_gallery_is_pure():
    item = {
        "id": "a", "letter": "A", "label": "L", "notes": "", "video": "g-a-0123456789.mp4",
        "poster": "g-a-0123456789.jpg", "video_url": BASE + "/t/g-a-0123456789.mp4",
        "poster_url": BASE + "/t/g-a-0123456789.jpg", "bytes": 5_000_000, "duration": 65.4,
        "width": 640, "height": 360, "poster_size": (640, 360),
    }
    first = render_gallery(url=BASE + "/t/g", title="T", desc="", items=[item, {**item, "id": "b", "letter": "B"}])
    again = render_gallery(url=BASE + "/t/g", title="T", desc="", items=[item, {**item, "id": "b", "letter": "B"}])
    assert first == again and b"1:05" in first and b"5.0 MB" in first


# ---------------------------------------------------------------- Pick, executed in a browser


def test_pick_copies_the_choice_and_marks_the_card_in_a_real_browser(tmp_path):
    sync_api = pytest.importorskip("playwright.sync_api")
    import http.server
    import threading

    item = {
        "id": "a", "letter": "A", "label": "Take A", "notes": "n", "video": "g-a-0123456789.mp4",
        "poster": "g-a-0123456789.jpg", "video_url": BASE + "/t/g-a-0123456789.mp4",
        "poster_url": BASE + "/t/g-a-0123456789.jpg", "bytes": 5_000_000, "duration": 65.4,
        "width": 640, "height": 360, "poster_size": (640, 360),
    }
    items = [item, {**item, "id": "b", "letter": "B", "label": "Take B", "video": "g-b-0123456789.mp4",
                    "video_url": BASE + "/t/g-b-0123456789.mp4"}]
    (tmp_path / "index.html").write_bytes(render_gallery(url=BASE + "/t/g", title="T", desc="", items=items))

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(tmp_path), **kw)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)  # 127.0.0.1 is a secure context
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:  # Chromium is not installed or cannot start here
                pytest.skip(f"Chromium cannot launch ({type(exc).__name__})")
            try:
                context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
                context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
                page = context.new_page()
                page.goto(origin + "/index.html", wait_until="domcontentloaded")
                button = page.locator("button.pick", has_text="Pick B")
                expected = button.get_attribute("data-msg")
                assert expected == f"Pick B: Take B ({BASE}/t/g-b-0123456789.mp4)"
                button.click()
                clipboard = ""
                for _ in range(50):  # .picked is set before the async write settles
                    clipboard = page.evaluate("navigator.clipboard.readText()")
                    if clipboard == expected:
                        break
                    page.wait_for_timeout(100)
                assert clipboard == expected
                assert "picked" in (page.locator("#b").get_attribute("class") or "").split()
                assert "picked" not in (page.locator("#a").get_attribute("class") or "").split()
            finally:
                browser.close()
    finally:
        server.shutdown()


# ---------------------------------------------------------------- progress between items


class _SilentRunner:
    """Wraps the fake runner but never calls the encoder's tick, so every tick the build reports on
    its own is the build's: the one between items."""

    def __init__(self, inner):
        self.inner = inner

    def run(self, argv, *, timeout, tick):
        return self.inner.run(argv, timeout=timeout, tick=lambda: None)


def test_the_build_ticks_before_every_item(tmp_path):
    runner = FakeRunner()
    encoder = VideoEncoder(tmp_path / "work", runner=_SilentRunner(runner), heavy=None)
    env = make_gallery_command(None, sources=[b"A" * 30, b"B" * 30, b"C" * 30])
    view = contract.validate_command(env)
    ws = encoder.workspace("k")
    ws.prepare()
    for index, spec in enumerate(view.files):
        ws.source_path(index, spec.path).write_bytes(b"src")
    ticks = []
    encoded = encoder.build_gallery(view, ws, lambda: ticks.append(1))
    assert len(ticks) == 3
    assert len(encoded.outputs) == 2 + 2 * 3
    assert ws.finished() is not None


def test_progress_goes_out_between_items_through_the_pipeline(g):
    outcome, delivery = g.deliver(make_gallery_command(g))
    assert outcome.state == "published"
    # a one-item-longer gallery asks for strictly more progress
    longer = make_gallery_command(g, sources=[*GALLERY_SOURCES, b"THIRD" * 20], name="another-gallery", token="c" * 16)
    _, longer_delivery = g.deliver(longer)
    assert longer_delivery.progress_calls > delivery.progress_calls


# ---------------------------------------------------------------- real ffmpeg


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")


def _lavfi_clip(path, pattern):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size=320x240:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(path)],
        check=True,
    )
    return path.read_bytes()


@needs_ffmpeg
def test_a_real_two_clip_gallery_is_encoded_published_and_every_item_decodes(tmp_path, rig):
    clips = [_lavfi_clip(tmp_path / "a.mkv", "testsrc"), _lavfi_clip(tmp_path / "b.mkv", "smptebars")]
    r = rig(video=True)
    r.restart()
    r.encoder.runner = SubprocessRunner(tick_interval=0.2)
    r.encoder.heavy = None
    env = make_gallery_command(r, sources=clips, labels=["Testsrc", "Bars"], notes=["first", None])
    outcome, _ = r.deliver(env)
    assert outcome.state == "published", terminal(r)
    doc = manifest_of(r)
    assert [i["label"] for i in doc["items"]] == ["Testsrc", "Bars"]
    for index, item in enumerate(doc["items"]):
        out = tmp_path / f"out{index}.mp4"
        out.write_bytes(r.vsink.objects[PREFIX + item["video"]][0])
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out)],
            capture_output=True, text=True, check=True,
        ).stdout)
        assert {s["codec_name"] for s in info["streams"]} == {"h264", "aac"}
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "null", "-"], check=True)
        assert r.vsink.objects[PREFIX + item["poster"]][0][:2] == b"\xff\xd8"
        assert (item["width"], item["height"]) == (320, 240)
    assert doc["items"][0]["sha256"] != doc["items"][1]["sha256"]
    assert r.work_dirs() == []
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- disk (DW-29)


def test_a_gallery_item_that_would_outgrow_the_disk_is_refused_before_ffmpeg_writes(g):
    from artifact_service.video import output_bytes_bound
    g.runner.source_probe = probe_json(duration=1800.0, kbps=200, size=45_000_000)
    need = output_bytes_bound({"duration": 1800.0, "bytes": 45_000_000}, transcode=True) + (1 << 30)
    g.free[0] = need - 1
    env = make_gallery_command(g)
    outcome, _ = g.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk")
    assert g.runner.encodes() == [] and g.work_dirs() == [] and not g.vsink.objects
    g.free[0] = need
    assert g.deliver(env)[0].state == "published"


def test_a_gallery_that_runs_out_of_disk_mid_encode_answers_insufficient_disk_and_cleans_up(g):
    from artifact_service.video import RunResult
    g.runner.overrides.append(
        (lambda a: "libx264" in a, RunResult(1, "", "Error writing trailer: No space left on device"))
    )
    env = make_gallery_command(g)
    outcome, _ = g.deliver(env)
    assert (outcome.state, outcome.code) == ("failed", "insufficient_disk")
    assert g.ledger.row(env["command_id"])["final"] == 0 and g.work_dirs() == [] and not g.vsink.objects
