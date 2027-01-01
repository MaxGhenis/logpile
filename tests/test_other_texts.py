"""A transcript with other text than its stored copy is kept beside that copy."""

import contextlib
import errno
import hashlib
import io
import os
import sqlite3
from pathlib import Path
from unittest import mock

import pytest
from test_private_stays_private import KINDS, Sessions, folders

from logpile import sync
from logpile.backup import discover_raw_paths
from logpile.discovery import discover_transcripts
from logpile.parsers import transcript_lineage
from logpile.sync import sync_sessions

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


class World(Sessions):
    def loud(self) -> str:
        """Sync with -v, and return what it says about sessions left alone."""
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            sync_sessions(
                self.shared, self.db, "alice", "machine-1", self.home, verbose=True
            )
        lines = said.getvalue().splitlines()
        return "\n".join(line for line in lines if line.startswith(("Kept", "  ")))

    def others(self) -> list[bytes]:
        root = self.shared.parent / ".shared-private" / ".other-texts"
        files = sorted(path for path in root.rglob("*") if path.is_file())
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in files)
        return [path.read_bytes() for path in files]

    def stored(self) -> tuple:
        """What the index, its search and the one copy have of the session."""
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            texts = conn.execute(
                "SELECT field_label, transcript_text FROM session_search_documents"
            ).fetchall()
        row = self.row()
        return row["file_hash"], Path(row["shared_path"]).read_bytes(), texts


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.mark.parametrize("kind", KINDS)
def test_other_text_is_kept_and_grows_with_its_transcript(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple", "pear")
    world.sync()
    before = world.stored()
    first = world.write(kind, here, "APPLE", "pear", "plum").read_bytes()
    said = world.loud()
    assert world.others() == [first] and world.stored() == before
    name = world.row()["session_id"]
    assert f"Left as stored: {name} " in said and ".other-texts" in said
    for _ in range(2):  # Nothing new, nothing more.
        world.sync()
        assert world.others() == [first]
    longer = world.write(kind, here, "APPLE", "pear", "plum", "fig").read_bytes()
    world.sync()
    assert world.others() == [longer]
    second = world.write(kind, here, "APPLE", "cherry").read_bytes()
    world.sync()
    world.sync()
    assert world.others() == [longer, second]
    # Back at an earlier text, which is there already.
    path = world.write(kind, here, "APPLE", "pear", "plum")
    world.sync()
    path.unlink()
    world.sync()
    assert world.others() == [longer, second] and world.stored() == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_shorter_transcript_is_named_but_holds_nothing_new(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple", "pear")
    world.sync()
    before = world.stored()
    world.write(kind, here, "apple")
    said = world.loud()
    assert "Left as stored: " in said and ".other-texts" not in said
    assert world.others() == [] and world.stored() == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_private_session_is_not_named(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple", "pear")
    world.sync()
    world.by_hand("private")
    other = world.write(kind, here, "APPLE", "pear").read_bytes()
    said = world.loud()
    assert "Left as stored" not in said and "1 more are private" in said
    assert world.others() == [other]


@pytest.mark.parametrize("kind", KINDS)
def test_a_session_that_the_rules_close_is_neither_kept_nor_named(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple", "pear")
    world.sync()
    rules = world.home / "rules.py"
    rules.write_text("def closed(paths):\n    return set(paths)\n")
    (world.home / ".logpile-rules").write_text(f"{rules}\n")
    world.write(kind, here, "APPLE", "pear")
    assert "Left as stored" not in world.loud() and world.others() == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("grown", [False, True])
def test_a_failed_copy_loses_nothing_and_is_done_again(world, kind, grown):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    before, there = world.stored(), []
    if grown:
        there = [world.write(kind, here, "APPLE").read_bytes()]
        world.sync()
    other = world.write(kind, here, "APPLE", "pear").read_bytes()
    with mock.patch.object(
        sync, "_secure_copy_file", side_effect=OSError(errno.EIO, "made up")
    ):
        world.sync()
    assert world.others() == there and world.stored() == before
    with mock.patch.object(sync, "file_hash", return_value="0" * 64):
        world.sync()
    assert world.others() == there and world.stored() == before
    world.sync()
    assert world.others() == [other] and world.stored() == before


def test_a_link_in_the_folder_is_not_followed(world, tmp_path):
    world.write("claude", "a", "apple")
    world.sync()
    before = world.stored()
    (tmp_path / "elsewhere").mkdir()
    (world.shared.parent / ".shared-private").mkdir(exist_ok=True)
    link = world.shared.parent / ".shared-private" / ".other-texts"
    link.symlink_to(tmp_path / "elsewhere")
    world.write("claude", "a", "APPLE")
    assert "its other text isn't stored" in world.loud()
    assert list((tmp_path / "elsewhere").rglob("*")) == []
    assert world.stored() == before


@pytest.mark.parametrize("kind", KINDS)
def test_other_text_stays_where_it_is_and_goes_nowhere(world, kind):
    """Neither a change of visibility nor a backup takes it along."""
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    other = world.write(kind, here, "APPLE", "pear").read_bytes()
    world.sync()
    for level in ("private", "unlisted"):
        world.by_hand(level)
        world.sync()
        assert world.others() == [other]
    found = discover_transcripts(world.home, db_path=world.db, shared_dir=world.shared)
    assert not [path for path in found if ".other-texts" in str(path)]


def other_files(world) -> list[Path]:
    root = world.shared.parent / ".shared-private" / ".other-texts"
    return sorted(path for path in root.rglob("*") if not path.is_dir())


@pytest.mark.parametrize("kind", KINDS)
def test_a_closed_place_is_neither_read_nor_named_nor_replaced(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    there = world.write(kind, here, "APPLE").read_bytes()
    world.sync()
    [kept] = other_files(world)
    rules = world.home / "rules.py"
    rules.write_text(
        f"def closed(paths):\n    return [p for p in paths if p == {str(kept)!r}]\n"
    )
    (world.home / ".logpile-rules").write_text(f"{rules}\n")
    said = world.loud()  # Nothing has changed but the rules.
    assert "its other text isn't stored" in said and kept.name not in said
    longer = world.write(kind, here, "APPLE", "pear").read_bytes()
    touched, real = [], os.open

    def spy(path, *args, **kwargs):
        touched.append(str(path))
        return real(path, *args, **kwargs)

    with (
        mock.patch.object(os, "open", spy),
        mock.patch.object(sync, "_same_start", wraps=sync._same_start) as compared,
    ):
        said = world.loud()
    assert "its other text isn't stored" in said and kept.name not in said
    assert str(kept) not in touched + [
        str(a) for c in compared.mock_calls for a in c[1]
    ]
    assert other_files(world) == [kept] and kept.read_bytes() == there

    rules.write_text("def closed(paths):\n    return []\n")
    world.sync()
    assert world.others() == [longer]


@pytest.mark.parametrize("kind", KINDS)
def test_a_link_in_the_place_of_a_copy_is_no_copy(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    path = world.write(kind, here, "APPLE")
    world.sync()
    [kept] = other_files(world)
    kept.unlink()
    kept.symlink_to(path)
    assert "its other text isn't stored" in world.loud()
    kept.unlink()
    world.sync()
    assert not kept.is_symlink() and world.others() == [path.read_bytes()]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("grown", [False, True])
def test_a_stop_while_copying_leaves_no_part_under_the_last_name(world, kind, grown):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    there = []
    if grown:
        there = [world.write(kind, here, "APPLE").read_bytes()]
        world.sync()
    other = world.write(kind, here, "APPLE", "pear").read_bytes()
    copy = sync._secure_copy_file

    def cut(src, dst, **options):
        copy(src, dst, **options)
        os.truncate(dst, len(other) - 9)

    # After a kill, nothing is rolled back.
    with (
        mock.patch.object(sync, "_secure_copy_file", cut),
        mock.patch.object(sync.PrivateStorageTransition, "rollback"),
    ):
        world.sync()
    assert [path.read_bytes() for path in other_files(world)] == there
    world.sync()
    assert world.others() == [other]


@pytest.mark.parametrize("kind", KINDS)
def test_what_has_not_changed_is_not_read_again(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple", "pear")
    world.sync()
    for said in (["APPLE", "pear"], ["apple"]):  # Another text, a shorter one.
        world.write(kind, here, *said)
        world.sync()
        world.sync()  # This one reads what was stored, and remembers it.
        with (
            mock.patch.object(sync, "_same_start", wraps=sync._same_start) as compared,
            mock.patch.object(sync, "file_hash", wraps=sync.file_hash) as hashed,
            mock.patch.object(sync, "_start_hash", wraps=sync._start_hash) as begun,
        ):
            world.sync()
        # At most the one comparison that finds the two texts different.
        assert len(compared.mock_calls) <= 1
        assert ".other-texts" not in str(compared.mock_calls)
        assert not hashed.mock_calls and not begun.mock_calls
    [kept] = other_files(world)
    world.write(kind, here, "APPLE", "pear")
    world.sync()
    kept.write_bytes(b"somebody else's")  # This is noticed.
    world.sync()
    assert len(world.others()) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_only_what_stayed_the_same_while_it_was_read_is_remembered(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    text = world.write(kind, here, "APPLE", "pear").read_bytes()
    world.sync()
    [kept] = other_files(world)
    begin = sync._start_hash

    def read_then_change(path, size):
        found = begin(path, size)
        if path == kept:
            kept.write_bytes(b"somebody else's")
        return found

    with mock.patch.object(sync, "_start_hash", read_then_change):
        world.sync()
    assert world.others() == [b"somebody else's"]
    world.sync()
    assert text in world.others()


@pytest.mark.parametrize("kind", KINDS)
def test_nothing_is_made_in_a_closed_place(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    rules = world.home / "rules.py"
    rules.write_text(
        "def closed(paths):\n    return [p for p in paths if '.other-texts' in p]\n"
    )
    (world.home / ".logpile-rules").write_text(f"{rules}\n")
    world.write(kind, here, "APPLE")
    assert "its other text isn't stored" in world.loud()
    assert not (world.shared.parent / ".shared-private" / ".other-texts").exists()


@pytest.mark.parametrize("kind", KINDS)
def test_a_remembered_copy_behind_a_link_is_no_copy(world, kind, tmp_path):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    world.write(kind, here, "APPLE")
    for _ in range(3):
        world.sync()
    folder = world.shared.parent / ".shared-private" / ".other-texts"
    folder.rename(tmp_path / "elsewhere")
    folder.symlink_to(tmp_path / "elsewhere")
    assert "its other text isn't stored" in world.loud()


@pytest.mark.parametrize("kind", KINDS)
def test_a_link_in_the_place_of_the_stored_copy_holds_nothing(world, kind, tmp_path):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    path = world.write(kind, here, "APPLE", "pear")
    stored = Path(world.row()["shared_path"])
    stored.unlink()
    (tmp_path / "target").write_bytes(path.read_bytes())
    stored.symlink_to(tmp_path / "target")
    for text in (path.read_bytes(), b"something else"):
        (tmp_path / "target").write_bytes(text)
        assert "its other text isn't stored" in world.loud()


@pytest.mark.parametrize("trouble", ["link", "closed"])
@pytest.mark.parametrize("kind", KINDS)
def test_trouble_with_one_text_leaves_the_others_alone(world, kind, trouble, tmp_path):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    for text in ("APPLE", "Apple"):  # One after the other, each remembered.
        world.write(kind, here, text)
        world.sync()
        world.sync()
    first, second = sorted(other_files(world))
    if trouble == "link":
        second.rename(tmp_path / "elsewhere")
        second.symlink_to(tmp_path / "elsewhere")
    else:
        rules = world.home / "rules.py"
        rules.write_text(
            "def closed(paths):\n    return [p for p in paths if 'one.2.jsonl' in p]\n"
        )
        (world.home / ".logpile-rules").write_text(f"{rules}\n")
    grown = world.write(kind, here, "APPLE", "pear").read_bytes()
    world.sync()
    assert first.read_bytes() == grown


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_no_backup_takes_another_text(world, kind, gone):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    world.write(kind, here, "APPLE")
    world.sync()
    [other] = other_files(world)
    row = world.row()
    if gone:
        Path(row["source_path"]).unlink()
    found = set(
        discover_raw_paths(world.home, db_path=world.db, shared_dir=world.shared)
    )
    assert Path(row["shared_path" if gone else "source_path"]) in found
    assert other not in found and other.resolve() not in found


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("above", ["hidden", "unknown", "known", "shut", "far shut"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_text_that_names_a_new_parent_is_kept_only_if_that_is_open(
    world, kind, above, marked
):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    if above not in ("hidden", "unknown"):  # The index knows it and what is above it.
        with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
            conn.execute("CREATE TEMP TABLE new AS SELECT * FROM sessions")
            conn.execute(
                "UPDATE new SET session_id = 'mother', thread_id = 'mother', "
                "parent_thread_id = NULL, parent_session_id = NULL, "
                "source_path = '/gone/mother.jsonl', shared_path = ''"
            )
            conn.execute("INSERT INTO sessions SELECT * FROM new")
            conn.execute("UPDATE new SET session_id = 'far', thread_id = 'far'")
            conn.execute("INSERT INTO sessions SELECT * FROM new")
            conn.execute(
                "UPDATE sessions SET parent_thread_id = 'far' "
                "WHERE session_id = 'mother'"
            )
            if "shut" in above:
                conn.execute(
                    "UPDATE sessions SET worktree_root = '/shut' WHERE session_id = ?",
                    ("far" if "far" in above else "mother",),
                )
    name = "mother" if above == "hidden" else "somebody"
    if "shut" in above:  # Local rules, and no hidden list.
        rules = world.home / "rules.py"
        rules.write_text("def closed(paths): return [p for p in paths if 'shut' in p]")
        (world.home / ".logpile-rules").write_text(str(rules))
    else:
        listed = hashlib.sha256(name.encode()).hexdigest()
        Path(f"{world.db}.hidden").write_text(f"{listed}\n")
    said = ["APPLE", "# logpile:private"] if marked else ["APPLE"]
    path = world.write(kind, here, *said)
    if kind == "claude":
        text = path.read_text().replace('"sessionId": "root"', '"sessionId": "mother"')
    else:
        text = path.read_text().replace(
            '"id": "one"', '"id": "one", "parent_thread_id": "mother"'
        )
    path.write_text(text)
    for _ in range(2):
        loud = world.loud()
        assert "mother" not in loud
        kept = [text.encode()] if above == "known" else []
        assert world.others() == kept


@pytest.mark.parametrize("top", ["hidden", "unknown", "known"])
def test_a_fork_names_all_above_it_in_the_history_it_carries(world, top):
    """The index may know less of its parent than the copied history says."""
    here, _ = folders("codex")
    for name in ["mother", "one", *(["top"] if top == "known" else [])]:
        world.write("codex", here, f"apple {name}", name=name)
    world.sync()
    listed = hashlib.sha256(b"top" if top == "hidden" else b"somebody").hexdigest()
    Path(f"{world.db}.hidden").write_text(f"{listed}\n")
    path = world.write("codex", here, "APPLE")
    first, *rest = path.read_text().splitlines(keepends=True)
    text = [
        first.replace('"id": "one"', '"id": "one", "forked_from_id": "mother"'),
        first.replace('"id": "one"', '"id": "mother", "forked_from_id": "top"'),
        first.replace('"id": "one"', '"id": "top"'),
        first,  # A session that goes on can name itself again.
        *rest,
    ]
    path.write_text("".join(text))
    world.sync()
    assert world.others() == (["".join(text).encode()] if top == "known" else [])


@pytest.mark.parametrize("hidden", [True, False])
def test_each_session_that_a_claude_file_has_lines_of_is_asked_about(world, hidden):
    here, _ = folders("claude")
    world.write("claude", here, "apple root", name="root", session="root")
    world.write("claude", here, "apple two", name="two", session="two")
    world.write("claude", here, "apple")
    world.sync()
    listed = hashlib.sha256(b"agent-two" if hidden else b"somebody").hexdigest()
    path = world.write("claude", here, "APPLE", "pear")
    first, second = path.read_text().splitlines(keepends=True)
    second = second.replace('"sessionId": "root"', '"sessionId": "agent-two"')
    path.write_text(first.replace('"root"', '"agent-root"') + second)
    Path(f"{world.db}.hidden").write_text(f"{listed}\n")
    world.sync()
    assert world.others() == ([] if hidden else [path.read_bytes()])


def test_an_old_codex_file_has_its_id_in_its_first_line(world):
    here, _ = folders("codex")
    world.write("codex", here, "apple")
    world.sync()
    listed = hashlib.sha256(b"legacy-1").hexdigest()
    Path(f"{world.db}.hidden").write_text(f"{listed}\n")
    path = world.write("codex", here, "APPLE")
    _, *rest = path.read_text().splitlines(keepends=True)
    first = '{"id": "legacy-1", "timestamp": "2026-12-01T10:00:00Z"}\n'
    path.write_text(first + "".join(rest))
    world.sync()
    assert not world.others()


@pytest.mark.parametrize("kind", KINDS)
def test_a_text_whose_parents_cannot_be_read_is_not_kept(world, kind):
    here, _ = folders(kind)
    world.write(kind, here, "apple")
    world.sync()
    Path(f"{world.db}.hidden").write_text("0" * 64 + "\n")
    world.write(kind, here, "APPLE")

    def fail(source, path, size):
        text = mock.MagicMock()
        text.__enter__.return_value.__iter__.side_effect = OSError("made up")
        with mock.patch("logpile.transcript_io.open_text_range", return_value=text):
            return transcript_lineage(source, path, size)

    with mock.patch.object(sync, "transcript_lineage", fail):
        world.sync()
    assert not world.others()
    world.sync()
    assert len(world.others()) == 1
