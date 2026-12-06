"""Content policy: credential-named files and private-key material, same rules as publish.py guard()."""
from __future__ import annotations

import base64
import dataclasses
from pathlib import Path

import pytest

from artifact_service import policy
from artifact_service.policy import KEY_SCAN_LIMIT, ContentPolicy
from conftest import make_command, view_of
from artifact_service.pipeline import Material

PEM = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n"


def items_for(env):
    view = view_of(env)
    out = []
    for spec in view.files:
        data = spec.data.encode() if spec.encoding == "utf8" else base64.b64decode(spec.data)
        out.append(Material(spec, data))
    return view, out


def check(files, **kw):
    view, items = items_for(make_command(files=files, **kw))
    return ContentPolicy().check(view, items)


@pytest.mark.parametrize(
    "path",
    [".env", "deploy/.env.prod", "id_rsa.pub", "x.pem", "credentials.json", ".s3cfg", ".pgpass", "a/b/server.key",
     "id_ed25519", "id_ecdsa", "sub/credentials-prod.yaml", ".env.local",
     # DW-10: case variants and keystore formats
     ".ENV", ".Env.Prod", "ID_RSA", "Id_Ed25519", "Credentials.json", "x.PEM", "a.KEY", ".S3CFG", ".PGPASS",
     "a.p12", "cert.PFX", "app.jks", "release.keystore", "putty.ppk", "vault.kdbx", ".netrc", "home/.NETRC"],
)
def test_a_credential_name_is_refused_by_basename(path):
    files = {"index.html": "<p>ok</p>\n", path: "x\n"}
    refusal = check(files)
    assert refusal is not None and refusal.code == "credential_file"
    assert refusal.message == f"refusing to make {path} public: it looks like a credential file"


@pytest.mark.parametrize(
    "path", ["environment.md", "keys.txt", "public-key.pem.txt", "my.env.md", "docs/credentials/index.html",
             "key.pub", "idrsa", "envfile",
             # DW-10 negatives: a widened pattern must not eat look-alikes
             "keyboard.html", "monkey.pem.md", "pfx.md", "p12.txt", "keystore.md", "netrc.md", "a.jks.md"],
)
def test_near_misses_pass(path):
    # "docs/credentials/index.html": REFUSE_FILES sees the basename only, never a directory
    assert check({"index.html": "<p>ok</p>\n", path: "plain\n"}) is None


def test_key_material_in_an_innocent_file_is_refused():
    refusal = check({"index.html": "<p>ok</p>\n", "notes.txt": PEM})
    assert refusal is not None and refusal.code == "key_material"
    assert refusal.message == "refusing to make notes.txt public: it contains private key material"
    assert "abc" not in refusal.message and "BEGIN" not in refusal.message


@pytest.mark.parametrize("header", ["RSA PRIVATE KEY", "EC PRIVATE KEY", "PRIVATE KEY", "ENCRYPTED PRIVATE KEY"])
def test_every_pem_private_key_flavour_is_refused(header):
    refusal = check({"k.txt": f"-----BEGIN {header}-----\nx\n"})
    assert refusal is not None and refusal.code == "key_material"


@pytest.mark.parametrize(
    "block",
    ["-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\nabc\n", "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\n",
     "-----BEGIN " + "DSA PRIVATE KEY-----\n"],
)
def test_pgp_and_putty_private_key_blocks_are_refused(block):
    """DW-10: the armored PGP header has no `<type> PRIVATE KEY` form, and a PuTTY .ppk has no BEGIN line."""
    refusal = check({"index.html": "<p>ok</p>\n", "notes.txt": block})
    assert refusal is not None and refusal.code == "key_material"


def test_a_pgp_public_key_block_passes():
    assert check({"index.html": "<p>ok</p>\n", "notes.txt": "-----BEGIN " + "PGP PUBLIC KEY BLOCK-----\nabc\n"}) is None


def test_a_public_key_or_a_begin_line_without_private_key_passes():
    assert check({"k.txt": "-----BEGIN PUBLIC KEY-----\nx\n", "c.txt": "-----BEGIN CERTIFICATE-----\nx\n"}) is None


def test_key_material_is_found_in_binary_bytes():
    blob = b"\x00\x01" + PEM.encode() + b"\xff"
    refusal = check({"blob.bin": blob})
    assert refusal is not None and refusal.code == "key_material"


def test_key_scan_stops_at_the_size_limit():
    pem = PEM.encode()
    just_under = pem + b"x" * (KEY_SCAN_LIMIT - 1 - len(pem))
    assert len(just_under) == KEY_SCAN_LIMIT - 1
    view, items = items_for(make_command(files={"index.html": "<p>ok</p>\n"}))
    spec = items[0].file
    assert ContentPolicy().check(view, [Material(spec, just_under)]).code == "key_material"
    at_limit = pem + b"x" * (KEY_SCAN_LIMIT - len(pem))
    assert len(at_limit) == KEY_SCAN_LIMIT
    assert ContentPolicy().check(view, [Material(spec, at_limit)]) is None  # legacy: size < 5_000_000


def test_first_file_in_manifest_order_wins_and_the_name_check_comes_first():
    view, items = items_for(make_command(files={"a.txt": PEM, "b.pem": "x\n", "index.html": "<p>ok</p>\n"}))
    # manifest order is the command's file order: a.txt (key) before b.pem (name)
    assert ContentPolicy().check(view, items).code == "key_material"
    assert ContentPolicy().check(view, items[::-1]).code == "credential_file"
    # one file that trips both rules: the credential-name check is first
    view, items = items_for(make_command(files={"id_rsa": PEM, "index.html": "<p>ok</p>\n"}))
    assert ContentPolicy().check(view, items).code == "credential_file"


def test_rules_are_an_ordered_tuple_one_can_be_appended():
    assert policy.DEFAULT_RULES == (policy.credential_file, policy.key_material, policy.internal_link)

    def no_secrets_word(view, item):
        return policy.Refusal("custom", "no") if b"secret" in item.data else None

    view, items = items_for(make_command(files={"index.html": "a secret\n"}))
    assert ContentPolicy().check(view, items) is None
    refusal = ContentPolicy((*policy.DEFAULT_RULES, no_secrets_word)).check(view, items)
    assert refusal is not None and refusal.code == "custom"


def test_policy_module_is_stdlib_only_and_has_no_runtime_imports():
    text = Path(policy.__file__).read_text()
    assert "boto3" not in text and "import nats" not in text


# ---------------------------------------------------------------- the pipeline refuses, writes nothing


@pytest.fixture
def pr(rig):
    """A rig whose policy is the real ContentPolicy."""
    r = rig()
    r.pipeline.ports.policy = ContentPolicy()
    return r


@pytest.mark.parametrize(
    "files,code",
    [
        ({"index.html": "<p>ok</p>\n", ".env": "SECRET=1\n"}, "credential_file"),
        ({"index.html": "<p>ok</p>\n", "deploy/.env.prod": "SECRET=1\n"}, "credential_file"),
        ({"index.html": "<p>ok</p>\n", "notes.txt": PEM}, "key_material"),
    ],
)
def test_a_refusal_is_rejected_with_nothing_written_pruned_hubbed_or_published(pr, files, code):
    r = pr
    pre = "bloodbank/2026-12-04/contract-probe-artifact-create/"
    r.store.seed("minio-projects", pre + "stale.txt")  # prune must not run
    outcome, delivery = r.deliver(make_command(files=files))
    assert outcome.state == "rejected" and outcome.code == code
    assert delivery.acked == 1 and delivery.naks == []
    assert r.store.put_count == 0
    assert r.store.keys() == [pre + "stale.txt"]  # untouched: no write, no prune
    assert "delete" not in r.log and "hubs" not in r.log
    assert r.hubs.calls == 0
    assert r.bus.fact_publishes == []
    (reply,) = r.bus.reply_docs()
    assert reply["data"]["state"] == "rejected" and reply["data"]["error"]["code"] == code
    assert reply["data"]["error"]["retryable"] is False
    assert "SECRET=1" not in r.table_text() and "BEGIN" not in r.table_text().replace("BEGIN IMMEDIATE", "")
    row = r.ledger.row(reply["data"]["command_id"])
    assert row["state"] == "rejected" and row["final"] == 1
    assert r.ledger.counts()["outbox_pending"] == 0 and r.ledger.counts()["outbox_published"] == 0


def test_the_refusal_is_final_a_resend_replays_it(pr):
    r = pr
    env = make_command(files={".env": "SECRET=1\n"})
    r.deliver(env)
    outcome, _ = r.deliver(env)
    assert outcome.replayed and outcome.state == "rejected"
    assert r.store.put_count == 0


def test_near_miss_names_publish(pr):
    r = pr
    outcome, _ = r.deliver(make_command(files={"index.html": "<p>ok</p>\n", "environment.md": "# env\n"}))
    assert outcome.state == "published"
    assert any(k.endswith("/environment.md") for k in r.store.keys())


def test_the_policy_constants_are_the_services_own():
    """publish.py's guard() copy was deleted in story 5.5: these are the only rules, and the limits are pinned."""
    assert policy.REFUSE_FILES.search(".env") and policy.REFUSE_FILES.search(".env.prod")
    assert policy.KEY_MATERIAL.search(b"-----BEGIN " + b"RSA PRIVATE KEY-----")
    assert policy.KEY_SCAN_LIMIT == 5_000_000
    assert ".html" in policy.SHARE_LINT_EXT and ".yaml" in policy.SHARE_LINT_EXT


# ---------------------------------------------------------------- share internal-link lint (story 2.3)

TOKEN = "0123456789abcdef" * 2  # a test constant, not a credential
LEAKY = (
    '<a href="https://grafana.delo.sh/d/x">a</a> <a href="http://192.168.1.5:3000/">b</a> '
    '<a href="op://DeLoSecrets/x/y">c</a> <a href="https://s3.delo.sh/projects/p/2026-12-04/n/i.html">d</a>\n'
)


def check_share(files, **kw):
    kw.setdefault("share", True)
    return check(files, **kw)


def test_internal_links_in_a_share_are_refused_with_path_and_hits():
    refusal = check_share({"index.html": LEAKY})
    assert refusal is not None and refusal.code == "internal_link"
    assert refusal.message.startswith("refusing to share index.html: internal links/addresses found")
    for hit in ("index.html: grafana.delo.sh", "index.html: 192.168.1.5", "index.html: op://",
                "index.html: s3.delo.sh/projects"):
        assert hit in refusal.message
    assert TOKEN not in refusal.message


def test_share_lint_hits_are_sorted_unique_and_capped_at_twelve():
    page = "".join(f"<a href='https://svc{i:02d}.delo.sh/'>x</a> " for i in range(20)) + "svc00.delo.sh svc00.delo.sh"
    refusal = check_share({"index.html": page})
    listed = refusal.message.split("deliberate one): ", 1)[1].split("; ")
    assert listed == sorted(listed) and len(listed) == 12 and len(set(listed)) == 12
    assert listed[0] == "index.html: svc00.delo.sh"


def test_allow_link_substring_permits_only_the_hits_it_matches():
    assert check_share({"index.html": "<a href='https://grafana.delo.sh/'>x</a>"}, allow_link=["grafana.delo.sh"]) is None
    refusal = check_share({"index.html": LEAKY}, allow_link=["grafana.delo.sh"])
    assert refusal is not None and "grafana.delo.sh" not in refusal.message and "192.168.1.5" in refusal.message


def test_an_internal_artifact_is_never_linted():
    assert check({"index.html": LEAKY}) is None


def test_lint_scope_is_text_like_files_of_any_size():
    assert check_share({"index.html": "<p>ok</p>\n", "pic.png": LEAKY}) is None  # png is not text
    view, items = items_for(make_command(files={"index.html": "<p>ok</p>\n"}, share=True))
    spec = items[0].file
    big = LEAKY.encode() + b"\n" * (6_000_000 - len(LEAKY))  # DW-18: the 5 MB skip is gone
    assert ContentPolicy().check(view, [Material(spec, big)]).code == "internal_link"
    assert check_share({"index.html": "<p>ok</p>\n", "dotfile/.html": LEAKY}) is None  # Path(".html").suffix is "" and the type is the default


@pytest.mark.parametrize(
    "path", ["data.yaml", "c.yml", "conf.toml", "app.js.map", "x.webmanifest", "nb.ipynb", "feed.xml", "t.csv", "t.tsv"],
)
def test_the_wider_text_extensions_are_linted(path):
    refusal = check_share({"index.html": "<p>ok</p>\n", path: "see https://grafana.delo.sh/d/x\n"})
    assert refusal is not None and refusal.code == "internal_link" and f"{path}: grafana.delo.sh" in refusal.message


@pytest.mark.parametrize("media_type", ["text/plain", "text/x-unknown", "application/json", "application/ld+json",
                                        "application/atom+xml", "application/xml", "text/html; charset=utf-8"])
def test_a_text_media_type_is_linted_whatever_the_extension(media_type):
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    spec = dataclasses.replace(items[0].file, path="blob.dat", media_type=media_type)
    refusal = ContentPolicy().check(view, [Material(spec, b"see grafana.delo.sh")])
    assert refusal is not None and refusal.code == "internal_link"


def test_a_binary_media_type_with_no_text_extension_is_not_linted():
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    spec = dataclasses.replace(items[0].file, path="blob.dat", media_type="application/octet-stream")
    assert ContentPolicy().check(view, [Material(spec, b"see grafana.delo.sh")]) is None


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-8-sig"])
def test_a_bom_marked_unicode_page_is_linted(codec):
    import codecs

    boms = {"utf-16": codecs.BOM_UTF16, "utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE,
            "utf-32": codecs.BOM_UTF32, "utf-8-sig": codecs.BOM_UTF8}
    body = "<a href='https://grafana.delo.sh/d/x'>x</a>"
    data = boms[codec] + body.encode("utf-16-le" if codec == "utf-16" else
                                     "utf-32-le" if codec == "utf-32" else codec.replace("-sig", ""))
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    refusal = ContentPolicy().check(view, [Material(items[0].file, data)])
    assert refusal is not None and "grafana.delo.sh" in refusal.message


def test_a_utf16_page_without_a_clean_link_passes():
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    data = b"\xff\xfe" + "https://example.com/ok".encode("utf-16-le")
    assert ContentPolicy().check(view, [Material(items[0].file, data)]) is None


def test_a_large_word_run_over_the_old_limit_is_still_linted_in_linear_time():
    import time

    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    start = time.monotonic()
    assert ContentPolicy().check(view, [Material(items[0].file, b"a" * 20_000_000)]) is None
    assert time.monotonic() - start < 5


def test_lint_extension_is_case_insensitive_and_binary_decodes_with_replace():
    assert check_share({"PAGE.HTML": LEAKY}, entry="PAGE.HTML").code == "internal_link"
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    data = b"\xff\xfe " + b"see grafana.delo.sh"
    assert ContentPolicy().check(view, [Material(items[0].file, data)]).code == "internal_link"


def test_s3_delo_sh_share_links_and_public_hosts_pass():
    page = "<a href='https://s3.delo.sh/share/abc/x/index.html'>s</a> https://v.delo.sh/t/n https://example.com"
    assert check_share({"index.html": page}) is None


def test_credential_rules_still_run_first_on_a_share():
    refusal = check_share({"index.html": LEAKY, ".env": "A=1\n"})
    assert refusal.code == "internal_link"  # first file in manifest order
    assert check_share({".env": LEAKY, "index.html": "ok"}).code == "credential_file"


def test_an_internal_link_in_a_share_is_rejected_and_nothing_is_written(pr):
    r = pr
    env = make_command(files={"index.html": LEAKY}, share=True, token=TOKEN)
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and outcome.code == "internal_link"
    assert delivery.acked == 1 and delivery.naks == []
    assert r.store.put_count == 0 and r.store.keys("minio-share") == [] and r.hubs.calls == 0
    (reply,) = r.bus.reply_docs()
    assert reply["data"]["error"]["code"] == "internal_link" and reply["data"]["error"]["retryable"] is False
    assert TOKEN not in r.bus.replies[0][0].decode() and TOKEN not in r.table_text()
    assert r.bus.fact_publishes == []
    # the real message survives the reply builder (no silent fallback to a generic one)
    message = reply["data"]["error"]["message"]
    assert message.startswith("refusing to share index.html: internal links/addresses found")
    assert "grafana.delo.sh" in message and "s3.delo.sh/projects" in message


def test_the_same_page_with_allow_link_is_published(pr):
    r = pr
    page = "<a href='https://grafana.delo.sh/d/x'>x</a>\n"
    env = make_command(files={"index.html": page}, share=True, token=TOKEN, allow_link=["grafana.delo.sh"])
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    assert r.store.keys("minio-share") == [f"{TOKEN}/contract-probe-artifact-create/index.html"]


def test_allow_link_is_case_insensitive_like_the_regex():
    page = "<a href='https://Grafana.delo.sh/d/x'>x</a>\n"
    assert check_share({"index.html": page}).code == "internal_link"
    assert check_share({"index.html": page}, allow_link=["grafana.delo.sh"]) is None
    assert check_share({"index.html": page.lower()}, allow_link=["GRAFANA.DELO.SH"]) is None


def test_a_long_word_run_is_linted_in_linear_time():
    import time

    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    data = b"a" * 2_000_000
    start = time.monotonic()
    assert ContentPolicy().check(view, [Material(items[0].file, data)]) is None
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "link, hit",
    [
        ("https://api.hs.delo.sh/memory", "api.hs.delo.sh"),
        ("https://minio.s3.delo.sh/", "minio.s3.delo.sh"),
        ("https://a.b.c.delo.sh/x", "a.b.c.delo.sh"),
        ("https://s3.delo.sh:9001/", "s3.delo.sh:9001"),
    ],
)
def test_multi_label_internal_hosts_and_the_s3_port_are_refused(link, hit):
    """DW-18 (epic 2 gate): the lint is the only enforcement on the default path, so a link to a
    multi-label private host (the Hindsight API) must not leave in a share."""
    refusal = check_share({"index.html": f"<a href='{link}'>x</a>"})
    assert refusal is not None and refusal.code == "internal_link" and hit in refusal.message


def test_the_public_hosts_still_pass_with_the_wider_host_pattern():
    page = "https://s3.delo.sh/share/t/n/i.html https://v.delo.sh/t/n s3.delo.sh https://delo.sh"
    assert check_share({"index.html": page}) is None


# ---------------------------------------------------------------- chunked lint (REP: a 1 GiB share outlives ack_wait)

def _whole_text_hits(data: bytes) -> set[str]:
    """The reference: the regex over each whole decoded reading, as the lint did before it was chunked."""
    out: set[str] = set()
    for codec in policy._readings(data):
        for m in policy.INTERNAL_LINK.finditer(data.decode(codec, errors="replace")):
            out.add(m.group(0))
    return out


def _chunked_hits(data: bytes, chunk: int, monkeypatch) -> set[str]:
    monkeypatch.setattr(policy, "LINT_CHUNK_BYTES", chunk)
    return policy._link_hits(data, (), None)


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7, 16, 64, 1000])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32", "utf-8-sig"])
def test_chunked_lint_finds_exactly_what_the_whole_text_does(chunk, encoding, monkeypatch):
    text = (
        "café see grafana.delo.sh and s3.delo.sh/share/ok then s3.delo.sh/projects/x; "
        "10.0.0.5, 192.168.1.15x, 110.1.2.3 op://DeLoSecrets/x/y éé localhost:8080 "
        "a.b.c.delo.sh/x host.burro-salmon.ts.net 127.0.0.1\n"
    ) * 6 + "tail.ts.net"
    data = text.encode(encoding)
    if encoding == "utf-16":
        data = codecs_bom16() + text.encode("utf-16-le")
    assert _chunked_hits(data, chunk, monkeypatch) == _whole_text_hits(data)


def codecs_bom16() -> bytes:
    import codecs

    return codecs.BOM_UTF16_LE


def test_chunked_lint_has_no_false_hit_for_a_share_link_split_across_a_chunk(monkeypatch):
    data = b"x s3.delo.sh/share/ok y"
    for chunk in range(1, len(data) + 1):
        assert _chunked_hits(data, chunk, monkeypatch) == set(), chunk


def test_chunked_lint_finds_a_link_at_the_end_of_a_run_longer_than_a_chunk(monkeypatch):
    data = b"a." * 5000 + b"delo.sh"  # one unbroken token, far past the chunk size
    assert _chunked_hits(data, 64, monkeypatch) == _whole_text_hits(data) != set()


def test_chunked_lint_keeps_the_lookbehind_context_across_a_cut(monkeypatch):
    data = b"aa 10.0.0.1 b110.0.0.1 x-192.168.0.1"
    for chunk in range(1, len(data) + 1):
        assert _chunked_hits(data, chunk, monkeypatch) == _whole_text_hits(data), chunk


def test_a_long_scan_ticks_progress_between_chunks(monkeypatch):
    monkeypatch.setattr(policy, "LINT_CHUNK_BYTES", 1_000_000)
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    ticks = []
    data = b"row,value, 1234\n" * 400_000  # 6.4 MB
    assert ContentPolicy().check(view, [Material(items[0].file, data)], progress=lambda: ticks.append(1)) is None
    assert len(ticks) >= 5
    ticks.clear()
    assert ContentPolicy().check(view, [Material(items[0].file, data)]) is None  # progress is optional


def test_progress_does_not_leak_into_a_later_check_without_one(monkeypatch):
    view, items = items_for(make_command(files={"index.html": "x"}, share=True))
    ContentPolicy().check(view, items, progress=lambda: None)
    assert policy._progress.get() is None
