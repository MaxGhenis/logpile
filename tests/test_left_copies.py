"""The shared folder holds only the copies that the index names."""

import json
import os
from pathlib import Path
from unittest import mock

import pytest
from test_private_stays_private import KINDS, MARKER, Sessions, folders

from logpile import db

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


@pytest.fixture
def sessions(tmp_path):
    return Sessions(tmp_path)


def shared(sessions) -> set[Path]:
    return set(sessions.shared.rglob("*.jsonl"))


def named(sessions) -> set[Path]:
    with db.get_db(sessions.db) as conn:
        rows = conn.execute("SELECT shared_path FROM sessions").fetchall()
    return {Path(row[0]) for row in rows}


def noted(sessions) -> int:
    with db.get_db(sessions.db) as conn:
        return conn.execute("SELECT COUNT(*) FROM replaced_copies").fetchone()[0]


def sync_without_clearing(sessions, old: Path) -> None:
    """A sync that can't move this one copy away."""
    replace = os.replace

    def fail(src, dst, **options):
        if Path(src) == old:
            raise PermissionError(1, "not now", str(src))
        return replace(src, dst, **options)

    with mock.patch("os.replace", fail), pytest.raises(PermissionError):
        sessions.sync()


@pytest.mark.parametrize("marked", [True, False])
def test_the_next_sync_clears_a_replaced_copy(sessions, marked):
    path = sessions.write("claude", "a", "hello", name="old")
    sessions.sync()
    [old] = shared(sessions)
    text = old.read_bytes()

    # The agent's log goes on under another name.
    path.unlink()
    path = sessions.write("claude", "a", "hello", "more", name="new")
    if marked:
        sessions.write("claude", "a", MARKER, name="second")
    sync_without_clearing(sessions, old)
    assert old.read_bytes() == text and noted(sessions)

    sessions.sync()
    row = sessions.row()  # Its copy is the only one, and lies where it belongs.
    assert row["visibility"] == ("private" if marked else "unlisted")
    assert Path(row["shared_path"]).read_bytes() == path.read_bytes()
    sessions.sync()
    assert not noted(sessions)


def test_a_replaced_copy_with_more_text_is_never_deleted(sessions):
    path = sessions.write("claude", "a", "hello", name="old")
    sessions.sync()
    [old] = shared(sessions)
    path.unlink()
    sessions.write("claude", "a", "hello", "more", name="new")
    sync_without_clearing(sessions, old)
    with old.open("ab") as copy:
        copy.write(b"only here\n")
    text = old.read_bytes()

    sessions.sync()
    assert old.read_bytes() == text  # The session is visible, so it stays.
    sessions.by_hand("private")
    sessions.sync()
    assert shared(sessions) == set()
    kept = (sessions.shared.parent / ".shared-private").rglob("*")
    assert text in [file.read_bytes() for file in kept if file.is_file()]


def test_two_sessions_of_one_name_leave_one_copy(sessions):
    sessions.rule("/sessions/")
    path = sessions.write("claude", "a", "hello")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    path.unlink()
    path = path.parents[2] / "one.jsonl"  # Not an agent's log, but a session's.
    for line in lines:
        del line["agentId"]
    path.write_text("".join(json.dumps(line | {"sessionId": "one"}) for line in lines))
    sessions.write("codex", "sessions", "other")
    for _ in range(2):
        sessions.sync()
        assert shared(sessions) <= named(sessions)
        row = sessions.row()
        assert row["source"] == "claudecode"
        assert Path(row["shared_path"]).read_bytes() == path.read_bytes()


def test_two_logs_of_one_agent_leave_one_copy(sessions):
    sessions.write("claude", "a", "hello", name="first")
    sessions.write("claude", "a", "other", name="second")
    for _ in range(2):
        sessions.sync()
        assert shared(sessions) == named(sessions)


@pytest.mark.parametrize("kind", KINDS)
def test_a_second_file_is_read_again_after_any_change(sessions, kind):
    first, second = folders(kind)
    sessions.write(kind, first, "hello", "more")
    path = sessions.write(kind, second, "x" * len(MARKER))
    sessions.sync()
    assert sessions.row()["visibility"] == "unlisted"

    before = path.stat()
    sessions.write(kind, second, MARKER)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    sessions.sync()
    assert sessions.row()["visibility"] == "private"
