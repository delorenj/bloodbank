"""Hub pages: the canonical renderer, output pinned by the golden fixtures under tests/fixtures/hubs (they matched the legacy render until 5.5 deleted it)."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from artifact_service import hubs
from artifact_service.fake_storage import MemoryStore
from artifact_service.hubs import HubConfigError, StoreHubs, mc_time, render_day, render_project
from conftest import PUBLIC, make_command, view_of

FIXTURES = Path(__file__).parent / "fixtures" / "hubs"
TOKEN = "0123456789abcdef"
HUB = f"index-{TOKEN}.html"
EST = timezone(timedelta(hours=-5))



# ---------------------------------------------------------------- mc_time


@pytest.mark.parametrize(
    "moment,tz,expected",
    [
        (datetime(2026, 11, 21, 19, 33, 36, 220000, tzinfo=timezone.utc), EST, "2026-11-21T14:33:36.22-05:00"),
        (datetime(2026, 11, 21, 19, 33, 36, tzinfo=timezone.utc), EST, "2026-11-21T14:33:36-05:00"),
        (datetime(2026, 11, 21, 19, 33, 36, 123456, tzinfo=timezone.utc), timezone.utc, "2026-11-21T19:33:36.123456Z"),
        (datetime(2026, 11, 21, 19, 33, 36, 100000, tzinfo=timezone.utc), timezone.utc, "2026-11-21T19:33:36.1Z"),
        (datetime(2026, 11, 21, 19, 33, 36, 5, tzinfo=timezone.utc), timezone.utc, "2026-11-21T19:33:36.000005Z"),
        (datetime(2026, 11, 21, 19, 33, 36, tzinfo=timezone.utc), timezone(timedelta(hours=5, minutes=30)),
         "2026-11-22T01:03:36+05:30"),
        (datetime(2026, 11, 21, 19, 33, 36, tzinfo=EST), timezone.utc, "2026-11-22T00:33:36Z"),
    ],
)
def test_mc_time_matches_mcs_lastmodified_form(moment, tz, expected):
    assert mc_time(moment, tz) == expected


def test_mc_time_with_no_tz_uses_the_system_zone(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        winter = datetime(2026, 11, 21, 19, 33, 36, 220000, tzinfo=timezone.utc)
        summer = datetime(2026, 7, 21, 19, 33, 36, tzinfo=timezone.utc)
        assert mc_time(winter) == "2026-11-21T14:33:36.22-05:00"
        assert mc_time(summer) == "2026-07-21T15:33:36-04:00"
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
        assert mc_time(winter) == "2026-11-21T19:33:36.22Z"
    finally:
        monkeypatch.undo()
        time.tzset()


# ---------------------------------------------------------------- golden bytes


def listing(name):
    return json.loads((FIXTURES / name).read_text())


def test_render_day_equals_the_committed_golden_fixture():
    assert render_day("demo", "2026-12-04", HUB, listing("listing_day.json")) == (FIXTURES / "day.html").read_bytes()


def test_render_project_equals_the_committed_golden_fixture():
    assert render_project("demo", HUB, listing("listing_project.json")) == (FIXTURES / "project.html").read_bytes()


def test_the_day_page_rows_sort_newest_first_with_stable_ties_and_escape_names():
    text = (FIXTURES / "day.html").read_text()
    names = re.findall(r'<span class="n">([^<]*)</span>', text)
    assert names[0] == "café" and names[-1] == "untimed"
    assert "notes &lt;&amp;&gt; &quot;q&quot;" in text  # escaped
    assert "1 files</span>" in text  # a row with no time keeps the legacy "1 files"
    assert '<a href="caf%C3%A9/index.htm">' in text  # .htm entry when there is no index.html (URL-quoted, DW-11)


def test_a_hub_href_is_url_quoted_and_the_link_text_stays_plain():
    """DW-11: an entry with a space, '#', '?' or '%' must not break the link."""
    one = render_day("demo", "2026-12-04", HUB, [{"key": "n1/a b#c?.html", "lastModified": "2026-12-04T10:00:00Z"}]).decode()
    assert '<a href="n1/a%20b%23c%3F.html">' in one and '<span class="n">n1</span>' in one
    pct = render_day("demo", "2026-12-04", HUB, [{"key": "n1/100%.html"}]).decode()
    assert '<a href="n1/100%25.html">' in pct
    uni = render_day("demo", "2026-12-04", HUB, [{"key": "n2/dir/é&x.html"}]).decode()
    assert '<a href="n2/dir/%C3%A9%26x.html">' in uni
    # the name is quoted too, and an entry keeps its '/' separators
    odd = render_day("demo", "2026-12-04", HUB, [{"key": "we ird/sub dir/p.html"}]).decode()
    assert '<a href="we%20ird/sub%20dir/p.html">' in odd and '<span class="n">we ird</span>' in odd


def test_render_equals_the_golden_pages_for_the_fixture_listings():
    """The hub bytes are pinned by golden files. They were byte-identical to the legacy publish.py build_indexes()
    render when that code existed (story 1.5); story 5.5 deleted it, so the service's renderer is the only copy and
    these files are what keeps its output from drifting."""
    day_rows, project_rows = listing("listing_day.json"), listing("listing_project.json")
    assert render_day("demo", "2026-12-04", HUB, day_rows) == (FIXTURES / "golden_day.html").read_bytes()
    assert render_project("demo", HUB, project_rows) == (FIXTURES / "golden_project.html").read_bytes()


# ---------------------------------------------------------------- StoreHubs


def store_with_artifacts():
    """A store with artifacts on two days, put times 1 minute apart (EST wall clock below)."""
    clock = [datetime(2026, 12, 4, 19, 0, 0, 500000, tzinfo=timezone.utc)]

    def tick():
        clock[0] += timedelta(minutes=1)
        return clock[0]

    store = MemoryStore(clock=tick)
    for key in (
        "demo/2026-11-21/old/index.html",
        "demo/2026-12-04/atlas/index.html",
        "demo/2026-12-04/atlas/assets/app.js",
        "demo/2026-12-04/zeta/a.txt",
        "demo/2026-12-04/zeta/note ü.html",
        "other/2026-12-04/alien/index.html",
    ):
        store.put("minio-projects", key, b"x", "text/plain")
    return store


def view(slug="demo", url_date="2026-12-04", **kw):
    return view_of(make_command(slug=slug, url_date=url_date, name="atlas", **kw))


def test_rewrite_lists_renders_puts_day_then_project_and_returns_both_urls():
    store = store_with_artifacts()
    order = []
    real_put = store.put
    store.put = lambda host, key, data, ctype: (order.append((host, key, ctype)), real_put(host, key, data, ctype))[1]
    result = StoreHubs(store, TOKEN, PUBLIC + "/", tz=EST).rewrite(view())
    assert result == {
        "date_index_url": f"{PUBLIC}/projects/demo/2026-12-04/{HUB}",
        "project_index_url": f"{PUBLIC}/projects/demo/{HUB}",
    }
    assert order == [
        ("minio-projects", f"demo/2026-12-04/{HUB}", "text/html; charset=utf-8"),
        ("minio-projects", f"demo/{HUB}", "text/html; charset=utf-8"),
    ]
    day = store.get("minio-projects", f"demo/2026-12-04/{HUB}").decode()
    assert '<a href="atlas/index.html">' in day and '<a href="zeta/a.txt">' not in day  # zeta has a .html file
    assert '<a href="zeta/note%20%C3%BC.html">' in day  # URL-quoted (DW-11)
    assert "2 artifacts in demo" in day
    assert "alien" not in day
    project = store.get("minio-projects", f"demo/{HUB}").decode()
    assert '<a href="2026-12-04/' in project and '<a href="2026-11-21/' in project
    assert project.index("2026-12-04") < project.index("2026-11-21")  # newest date first
    assert "alien" not in project and "other" not in project


def test_rewrite_times_use_the_service_zone_not_utc():
    store = store_with_artifacts()
    StoreHubs(store, TOKEN, PUBLIC, tz=EST).rewrite(view())
    day = store.get("minio-projects", f"demo/2026-12-04/{HUB}").decode()
    # atlas: newest put of the three keys is 19:03Z -> 14:03 EST; zeta: 19:05Z / 19:04Z -> 14:05 EST
    assert "2 files · 14:03" in day and "2 files · 14:05" in day
    day_utc = StoreHubs(store, TOKEN, PUBLIC, tz=timezone.utc)
    day_utc.rewrite(view())
    assert "2 files · 19:03" in store.get("minio-projects", f"demo/2026-12-04/{HUB}").decode()


def test_urls_are_quoted_like_entry_url():
    hub = StoreHubs(MemoryStore(), TOKEN, PUBLIC)
    assert hub._url("my project/2026-12-04/x y/" + HUB) == f"{PUBLIC}/projects/my%20project/2026-12-04/x%20y/{HUB}"


def test_a_malformed_or_missing_token_is_a_config_error_that_never_prints_the_value():
    for bad in ("", None, "  ", "short", "UPPERCASEHEX0123456789", "x" * 20, "a" * 65):
        with pytest.raises(HubConfigError) as info:
            StoreHubs(MemoryStore(), bad, PUBLIC)
        assert hubs.HUB_TOKEN_ENV in str(info.value)
        if bad and bad.strip():
            assert bad not in str(info.value)
    assert hubs.check_token(f" {TOKEN}\n") == TOKEN
    assert hubs.HUB_TOKEN_RE.fullmatch("a" * 12) and hubs.HUB_TOKEN_RE.fullmatch("0" * 64)
    assert TOKEN not in repr(StoreHubs(MemoryStore(), TOKEN, PUBLIC))


def test_store_hubs_urls_and_bytes_for_one_store():
    """StoreHubs writes the day and project hub under the token name and returns their public URLs."""
    store = store_with_artifacts()
    result = StoreHubs(store, TOKEN, PUBLIC, tz=EST).rewrite(view())
    assert (result["date_index_url"], result["project_index_url"]) == (
        f"{PUBLIC}/projects/demo/2026-12-04/{HUB}", f"{PUBLIC}/projects/demo/{HUB}")
    day = store.get("minio-projects", f"demo/2026-12-04/{HUB}")
    project = store.get("minio-projects", f"demo/{HUB}")
    assert day.startswith(b"<!doctype html>") and project.startswith(b"<!doctype html>")
    assert b'href="' in day and b'href="2026-12-04/' + HUB.encode() in project


# ---------------------------------------------------------------- through the pipeline


def with_real_hubs(r, tz=EST):
    r.pipeline.ports.hubs = StoreHubs(r.store, TOKEN, PUBLIC, tz=tz)
    return r


def test_a_published_page_rewrites_both_hubs_and_the_reply_carries_the_urls(r):
    with_real_hubs(r)
    r.deliver(make_command(name="first"))
    outcome, _ = r.deliver(make_command(name="second", files={"index.html": "<p>two</p>\n"}))
    assert outcome.state == "published"
    (_, reply) = r.bus.reply_docs()
    assert reply["data"]["indexes"] == {
        "date_index_url": f"{PUBLIC}/projects/bloodbank/2026-12-04/{HUB}",
        "project_index_url": f"{PUBLIC}/projects/bloodbank/{HUB}",
    }
    day = r.store.objects[("minio-projects", f"bloodbank/2026-12-04/{HUB}")]
    assert day[1] == "text/html; charset=utf-8"
    text = day[0].decode()
    assert '<a href="first/index.html">' in text and '<a href="second/index.html">' in text
    assert "2 artifacts in bloodbank" in text
    project = r.store.objects[("minio-projects", f"bloodbank/{HUB}")][0].decode()
    assert f'<a href="2026-12-04/{HUB}">' in project and "2 artifacts" in project


def test_hubs_run_after_prune_and_before_the_commit(rig):
    r = with_real_hubs(rig(recording=True))
    real_put = r.store.put

    def tagged(host, key, data, ctype):
        if f"/{HUB}" in f"/{key}":
            r.log.append(f"hub:{key}")  # the hub pages, in the same event sequence as the rest
        real_put(host, key, data, ctype)

    r.store.put = tagged
    # a stale key under the artifact's own prefix forces the prune's list AND delete
    r.store.seed("minio-projects", "bloodbank/2026-12-04/order/stale.txt")
    r.deliver(make_command(name="order"))
    day, project = f"hub:bloodbank/2026-12-04/{HUB}", f"hub:bloodbank/{HUB}"
    assert day in r.log and project in r.log
    assert r.log.index(day) < r.log.index(project)  # day first, then project
    assert max(i for i, e in enumerate(r.log) if e == "delete") < r.log.index(day)  # after the prune
    assert max(i for i, e in enumerate(r.log) if e == "list") < r.log.index(day)
    assert max(i for i, e in enumerate(r.log) if e == "verify") < r.log.index(day)
    assert r.log.index(project) < r.log.index("commit")  # before the ledger commit
    keys = r.store.keys()
    assert f"bloodbank/2026-12-04/{HUB}" in keys and f"bloodbank/{HUB}" in keys


def test_index_false_writes_no_hub_and_the_reply_has_no_indexes(r):
    with_real_hubs(r)
    outcome, _ = r.deliver(make_command(name="quiet", index=False))
    assert outcome.state == "published"
    assert all("index-" not in k for k in r.store.keys())
    (reply,) = r.bus.reply_docs()
    assert "indexes" not in reply["data"]


def test_a_hub_error_still_publishes_without_indexes(r):
    with_real_hubs(r)
    real_put = r.store.put

    def failing(host, key, data, ctype):
        if "index-" in key:
            raise OSError("hub store down")
        real_put(host, key, data, ctype)

    r.store.put = failing
    outcome, delivery = r.deliver(make_command(name="hubfail"))
    assert outcome.state == "published" and delivery.naks == []
    (reply,) = r.bus.reply_docs()
    assert "indexes" not in reply["data"]
    assert len(r.bus.fact_docs()) == 1


def test_a_share_artifact_gets_no_hub(r):
    with_real_hubs(r)
    outcome, _ = r.deliver(make_command(name="shared", share=True))
    assert outcome.state == "published"
    assert all("index-" not in k for k in r.store.keys("minio-share")) and r.store.keys() == []


def test_a_private_artifact_gets_no_hub(r):
    with_real_hubs(r)
    outcome, _ = r.deliver(make_command(name="captured", private=True, index=True))
    assert outcome.state == "published"
    (reply,) = r.bus.reply_docs()
    assert "indexes" not in reply["data"]
    assert all("index-" not in k for k in r.store.keys("minio-private")) and r.store.keys() == []
    assert r.store.keys("minio-share") == []


def test_a_duplicate_does_not_rewrite_the_hubs(r):
    with_real_hubs(r)
    r.deliver(make_command(name="dup"))
    puts = r.store.put_count
    outcome, _ = r.deliver(make_command(name="dup"))
    assert outcome.state == "duplicate" and r.store.put_count == puts


def test_hubs_module_is_stdlib_only():
    text = Path(hubs.__file__).read_text()
    assert "boto3" not in text and "nats" not in text


# ---------------------------------------------------------------- token rotation


def test_retire_stale_moves_every_hub_to_the_current_token_and_removes_the_old_pages():
    store, old = MemoryStore(), f"index-{'f' * 16}.html"
    for key in ("p/2026-12-04/a/index.html", f"p/2026-12-04/{old}", f"p/{old}", f"p/2026-12-04/a/{old}",
                "q/2026-12-05/b/index.html", f"q/{HUB}"):
        store.put("minio-projects", key, b"x", "text/html")
    port = StoreHubs(store, TOKEN, PUBLIC, EST)
    before = store.list_keys("minio-projects", "")
    assert port.retire_stale() == {"applied": False, "stale": 2, "rewritten": 0, "projects": 1}
    assert store.list_keys("minio-projects", "") == before
    assert port.retire_stale(apply=True)["rewritten"] == 2
    keys = store.list_keys("minio-projects", "")
    assert {f"p/{HUB}", f"p/2026-12-04/{HUB}"} <= set(keys)
    assert not {f"p/{old}", f"p/2026-12-04/{old}"} & set(keys)
    assert f"p/2026-12-04/a/{old}" in keys  # a file inside an artifact is not a hub
    assert port.retire_stale(apply=True)["stale"] == 0
