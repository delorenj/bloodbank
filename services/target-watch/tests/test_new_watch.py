import os

from target_watch.bus import Publisher
from target_watch.gmail import Gog, poll
from target_watch.targets import load_targets

from test_gmail import FakeGog, gog_message

RECEIVED = 1793814190  # internalDate of gog_message()


def write(folder, target_id, email="", phrase="", saved=0):
    watch = folder / ".watch"
    watch.mkdir(parents=True, exist_ok=True)
    path = watch / f"{target_id}.toml"
    handles = f'[target.handles]\nemail = ["{email}"]\n' if email else ""
    topic = f'[target.topic]\nsubject_any = ["{phrase}"]\n' if phrase else ""
    path.write_text(f'[target]\nid = "{target_id}"\ndisplay_name = "{target_id}"\n{handles}{topic}'
                    '[sink]\nkind = "notify_only"\nnotify = ["telegram:1"]\n')
    os.utime(path, (saved, saved))
    return path


def targets(tmp_path):
    found, errors = load_targets([str(tmp_path / "*/.watch/*.toml")])
    assert errors == []
    return found


async def run(tmp_path, state, fake_js, *messages):
    return await poll(targets(tmp_path), Gog(FakeGog(list(messages)), account="operator@example.net"), state, Publisher(fake_js))


async def test_a_new_watch_never_rings_for_older_mail(tmp_path, state, fake_js):
    write(tmp_path / "a", "first", email="first@example.com", saved=RECEIVED + 50)
    await run(tmp_path, state, fake_js)  # the first poll ever: an existing watch keeps all its mail
    write(tmp_path / "b", "late", email="late@example.com", phrase="past due", saved=RECEIVED + 50)
    summary = await run(
        tmp_path, state, fake_js,
        gog_message("m1", sender="first@example.com"),
        gog_message("m2", sender="late@example.com"),
        gog_message("m3", sender="x@example.net", subject="Your bill is past due"),
    )
    assert (summary["published"], summary["skipped"], summary["failed"]) == (1, 2, 0)
    assert fake_js.calls[0][1]["data"]["sender"]["handle"] == "first@example.com"


async def test_mail_after_the_file_was_saved_rings_even_if_the_poll_came_later(tmp_path, state, fake_js):
    write(tmp_path / "a", "first", email="first@example.com")
    await run(tmp_path, state, fake_js)
    write(tmp_path / "b", "late", email="late@example.com", phrase="past due", saved=RECEIVED - 50)
    summary = await run(tmp_path, state, fake_js, gog_message("m2", sender="late@example.com"),
                        gog_message("m3", sender="x@example.net", subject="Your bill is past due"))
    assert summary["published"] == 2
    # A later edit of the file does not move the start.
    write(tmp_path / "b", "late", email="late@example.com", phrase="past due", saved=RECEIVED + 50)
    assert (await run(tmp_path, state, fake_js, gog_message("m4", sender="late@example.com")))["published"] == 1


def test_a_linked_worktree_copy_is_not_a_second_watch(tmp_path):
    main = write(tmp_path / "repo", "jane", email="jane@example.com")
    (tmp_path / "repo/.git").mkdir()
    write(tmp_path / "a-copy", "jane", email="jane@example.com")
    (tmp_path / "a-copy/.git").write_text("gitdir: /x/repo/.git/worktrees/a-copy\n")
    write(tmp_path / "sub", "joe", email="joe@example.com")
    (tmp_path / "sub/.git").write_text("gitdir: ../.git/modules/sub\n")
    found = targets(tmp_path)
    assert {t.id: t.path for t in found}["jane"] == main.resolve()
    assert {t.id for t in found} == {"jane", "joe"}
