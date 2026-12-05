"""Epic 2 gate fixes: a late resend never moves the order fence past the newest first attempt
(AD-12), and one share URL is one location whichever project slug published it (AD-15)."""
from __future__ import annotations

from conftest import make_command, view_of

A = {"index.html": "<p>A</p>\n"}
B = {"index.html": "<p>B</p>\n"}
KEY = ("minio-projects", "bloodbank/2026-12-04/contract-probe-artifact-create/index.html")
TOKEN = "0123456789abcdef" * 2  # a test constant, not a credential


def served(r) -> bytes:
    return r.store.objects[KEY][0]


# ---------------------------------------------------------------- AD-12: intent beats a late sequence


def test_a_late_duplicate_resend_does_not_supersede_the_newest_first_attempt(r):
    """A (seq 50) is live. B, the newest intent, is a first attempt at seq 100 whose put fails and
    is nak'd. A1, an older resend of A, then lands at seq 101 and answers duplicate (head_seq 101).
    B's redelivery (seq 100) must still publish: it is newer than everything applied."""
    assert r.deliver(make_command(files=A, requested_at="2026-12-04T10:00:00Z"), seq=50)[0].state == "published"
    a1 = make_command(files=A, requested_at="2026-12-04T11:00:00Z")
    b = make_command(files=B, requested_at="2026-12-04T12:00:00Z")
    r.store.fail_put = RuntimeError("minio hiccup")
    assert r.deliver(b, seq=100)[0].disposition == "nak"
    r.store.fail_put = None
    assert r.deliver(a1, seq=101, headers={"Bb-Resend": "1"})[0].state == "duplicate"
    outcome, delivery = r.deliver(b, n=2, seq=100)
    assert outcome.state == "published" and delivery.acked == 1
    assert served(r) == b"<p>B</p>\n"


def test_a_late_applied_resend_does_not_supersede_the_newest_first_attempt(r):
    """Same race, but the resend carries other bytes and is newer than the watermark: it applies
    (B has not landed), then B's redelivery applies over it. The newest intent is what is served."""
    r.deliver(make_command(files={"index.html": "<p>A0</p>\n"}, requested_at="2026-12-04T10:00:00Z"), seq=50)
    a1 = make_command(files={"index.html": "<p>A1</p>\n"}, requested_at="2026-12-04T11:00:00Z")
    b = make_command(files=B, requested_at="2026-12-04T12:00:00Z")
    r.store.fail_put = RuntimeError("minio hiccup")
    r.deliver(b, seq=100)
    r.store.fail_put = None
    assert r.deliver(a1, seq=101, headers={"Bb-Resend": "1"})[0].state == "published"
    assert r.deliver(b, n=2, seq=100)[0].state == "published"
    assert served(r) == b"<p>B</p>\n"


def test_in_stream_order_the_newest_is_served_and_the_late_resend_is_superseded(r):
    r.deliver(make_command(files=A, requested_at="2026-12-04T10:00:00Z"), seq=50)
    b = make_command(files=B, requested_at="2026-12-04T12:00:00Z")
    a1 = make_command(files=A, requested_at="2026-12-04T11:00:00Z")
    assert r.deliver(b, seq=100)[0].state == "published"
    assert r.deliver(a1, seq=101, headers={"Bb-Resend": "1"})[0].state == "superseded"
    assert served(r) == b"<p>B</p>\n"


def test_a_lower_sequence_that_is_not_newer_is_still_superseded(r):
    """The AD-12 race rule is unchanged for a command that is not newer than the watermark,
    including one that carries the same producer clock."""
    same = "2026-12-04T10:00:05Z"
    b = make_command(files=B, requested_at=same)
    a = make_command(files=A, requested_at=same)
    assert r.deliver(b, seq=11)[0].state == "published"
    assert r.deliver(a, n=2, seq=10)[0].state == "superseded"
    assert served(r) == b"<p>B</p>\n"


# ---------------------------------------------------------------- AD-15: one share URL, one location


def share_cmd(slug: str, files: dict, at: str, **kw) -> dict:
    return make_command(files=files, share=True, token=TOKEN, slug=slug, requested_at=at, **kw)


def test_a_share_url_is_one_location_across_project_slugs(r):
    x = share_cmd("repo-x", {"index.html": "<p>new</p>\n"}, "2026-12-04T12:00:00Z")
    y = share_cmd("repo-y", {"index.html": "<p>old</p>\n", "extra.txt": "x\n"}, "2026-12-04T11:00:00Z")
    vx, vy = view_of(x), view_of(y)
    assert vx.prefix == vy.prefix  # the physical address is token + name
    assert vx.location == vy.location  # so the ordering key is too
    assert vx.artifact_id != vy.artifact_id  # the wire ids still follow the AD-5 formula (slug included)


def test_an_older_late_resend_from_another_slug_cannot_overwrite_a_newer_share(r):
    x = share_cmd("repo-x", {"index.html": "<p>new</p>\n"}, "2026-12-04T12:00:00Z")
    y = share_cmd("repo-y", {"index.html": "<p>old</p>\n", "extra.txt": "x\n"}, "2026-12-04T11:00:00Z")
    assert r.deliver(x, seq=10)[0].state == "published"
    outcome, _ = r.deliver(y, seq=11, headers={"Bb-Resend": "2"})
    assert outcome.state == "superseded"
    keys = sorted(k for h, k in r.store.objects if h == "minio-share")
    assert keys == [f"{TOKEN}/contract-probe-artifact-create/index.html"]
    assert r.store.objects[("minio-share", keys[0])][0] == b"<p>new</p>\n"


def test_a_newer_republish_of_a_share_from_another_slug_replaces_and_prunes(r):
    """`--share-token T` from another repo keeps the URL: a newer command wins and prunes."""
    x = share_cmd("repo-x", {"index.html": "<p>one</p>\n", "extra.txt": "x\n"}, "2026-12-04T10:00:00Z")
    y = share_cmd("repo-y", {"index.html": "<p>two</p>\n"}, "2026-12-04T11:00:00Z")
    assert r.deliver(x, seq=1)[0].state == "published"
    assert r.deliver(y, seq=2)[0].state == "published"
    keys = sorted(k for h, k in r.store.objects if h == "minio-share")
    assert keys == [f"{TOKEN}/contract-probe-artifact-create/index.html"]
    assert r.store.objects[("minio-share", keys[0])][0] == b"<p>two</p>\n"
