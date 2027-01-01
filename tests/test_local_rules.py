"""The local rules: closed transcripts are never opened, and any doubt closes."""

import builtins
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from logpile import sync
from logpile.cli import cli
from logpile.db import get_meta, init_db
from logpile.discovery import every_transcript_file
from logpile.local_rules import Gate, LocalRules, LocalRulesError, load_local_rules
from logpile.search import backfill_search_index, search_sessions
from logpile.sync import sync_sessions

CLOSE = "def closed(paths):\n    return {p for p in paths if '/closed' in p}\n"


class World:
    """A home with transcripts and rules, and a list of what a sync opened."""

    def __init__(self, root):
        self.home, self.shared = root / "home", root / "data" / "shared"
        self.home.mkdir()
        self.db = root / "data" / "x.db"
        self.opened: list[str] = []
        self.rules = root / "rules.py"

    def use(self, rules=CLOSE):
        self.rules.write_text(rules)
        (self.home / ".logpile-rules").write_text(f"{self.rules}\n")

    def claude(self, name, text, *, ran_in="/open/a", folder="p", more=()):
        path = self.home / ".claude" / "projects" / folder / f"{name}.jsonl"
        lines = [
            {
                "type": "user",
                "timestamp": "2026-12-01T10:00:00Z",
                "sessionId": name,
                "message": {"role": "user", "content": said},
                **({"cwd": ran_in} if ran_in else {}),
            }
            for said in (text, *more)
        ]
        return self._write(path, lines)

    def codex(self, name, text, *, ran_in="/open/a", folder="2026"):
        path = self.home / ".codex" / "sessions" / folder / f"{name}.jsonl"
        said = {"type": "input_text", "text": text}
        lines = [
            {"type": "session_meta", "payload": {"id": name, "cwd": ran_in}},
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [said]},
            },
        ]
        stamped = [{"timestamp": "2026-12-01T10:00:00Z", **line} for line in lines]
        return self._write(path, stamped)

    def _write(self, path, lines):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return path

    def sync(self):
        """Sync, and return the transcripts it opened, by name."""

        self.opened.clear()
        self.places = []
        said = io.StringIO()
        real_open, real_os_open = builtins.open, os.open

        def spy(real, where):
            def opening(file, *args, **kwargs):
                if str(file).endswith(".jsonl") and str(file).startswith(str(where)):
                    self.opened.append(Path(file).stem)
                    self.places.append(str(file))
                return real(file, *args, **kwargs)

            return opening

        with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stderr(said):
            patch.setattr(builtins, "open", spy(real_open, self.home.parent))
            patch.setattr(io, "open", spy(real_open, self.home.parent))
            # On its own copies a sync uses os.open to set who may read them.
            patch.setattr(os, "open", spy(real_os_open, self.home))
            sync_sessions(self.shared, self.db, "alice", "machine-1", self.home)
        self.said = said.getvalue()
        return set(self.opened)

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return {row[0] for row in conn.execute("SELECT session_id FROM sessions")}

    def finds(self, text):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            return bool(search_sessions(conn, text))

    def holds(self, text):
        """Whether anything that Logpile keeps has this text."""

        kept = self.db.parent.rglob("*")
        return any(text.encode() in p.read_bytes() for p in kept if p.is_file())


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_closed_files_are_never_opened(world):
    world.use()
    world.claude("one", "applesauce")
    world.claude("two", "bananabread", folder="closed")
    world.codex("three", "cherrypie")
    world.codex("four", "damsonjam", folder="closed-2026")
    assert world.sync() == {"one", "three"} == world.rows()
    assert "kept 2 transcript(s) closed" in world.said
    assert world.finds("applesauce") and world.finds("cherrypie")
    assert not world.holds("bananabread") and not world.holds("damsonjam")
    assert "closed/" not in world.said  # Counts only.


def test_a_new_session_from_a_closed_folder_is_looked_at_once_and_not_kept(world):
    world.use()
    world.claude("one", "applesauce", ran_in="/closed/a")
    world.codex("two", "bananabread", ran_in="/closed/b")
    world.claude("three", "cherrypie", ran_in=None)  # No folder is a doubt.
    assert world.sync() == {"one", "two", "three"} and world.rows() == set()
    for text in ("applesauce", "bananabread", "cherrypie"):
        assert not world.holds(text)
    world.claude("one", "applesauce", ran_in="/closed/a", more=["later"])
    assert world.sync() == set()
    assert "kept 3 transcript" in world.said and world.rows() == set()

    # Rules that no longer close the folder let it in.
    world.use("def closed(paths):\n    return ()\n")
    assert world.sync() == {"one", "two"} == world.rows()


def test_what_was_indexed_before_stays_and_is_not_read_again(world):
    path = world.claude("one", "applesauce", ran_in="/closed/a")
    world.codex("two", "bananabread", ran_in="/closed/b", folder="f")
    world.claude("three", "cherrypie")
    assert world.sync() == {"one", "two", "three"}
    world.use()
    world.claude("one", "applesauce", ran_in="/closed/a", more=["damsonjam"])
    world.claude("three", "cherrypie", more=["elderberry"])
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        # As after an upgrade: nothing proves the text of these two.
        conn.execute(
            "UPDATE session_search_state SET last_error = "
            "'Text not yet compared with its file' WHERE session_id != 'three'"
        )
    for _ in range(2):
        assert "one" not in world.sync() and "two" not in world.opened
        assert world.rows() == {"one", "two", "three"}
        assert world.finds("applesauce") and world.finds("bananabread")
        assert world.finds("elderberry") and not world.holds("damsonjam")
        assert "2 session(s) left unread" in world.said
        assert "not confirmed" not in world.said
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "home", lambda: world.home)
        asked = CliRunner().invoke(
            cli, ["may-move", "one", "three", "--db", str(world.db)]
        )
    assert asked.output == "one\tno\tlocal rules keep its file closed\nthree\tyes\n"

    # Without rules again, everything is caught up with.
    (world.home / ".logpile-rules").write_text("none")
    world.sync()
    assert world.finds("damsonjam") and path.exists()


def test_with_one_copy_closed_no_copy_is_opened(world):
    world.use()
    world.claude("one", "applesauce", folder="a")
    world.claude("one", "applesauce", folder="closed")
    world.claude("two", "bananabread", folder="a")
    world.claude("two", "bananabread", folder="b")
    assert world.sync() == {"two"} == world.rows()


def sync_and(world, change, after=1):
    """Sync, with this change once the rules were asked about copies so many times."""

    ask = Gate.learn_copies
    asked = []

    def then_it_changes(gate, paths, rows):
        ask(gate, paths, rows)
        asked.append(gate)
        if len(asked) == after:
            change()

    with mock.patch.object(Gate, "learn_copies", then_it_changes):
        world.sync()
    assert len(asked) >= after


def comes_late(world, path, after=1):
    aside = path.rename(world.home / "aside")
    sync_and(world, lambda: aside.rename(path), after)
    assert path.exists()


def test_a_closed_copy_that_comes_while_a_sync_runs_is_not_opened(world):
    world.use()
    late = world.claude("one", "cherrypie", folder="closed")
    world.claude("one", "applesauce", folder="a")
    world.claude("two", "bananabread", folder="a")
    comes_late(world, late)
    assert str(late) not in world.places and world.rows() == {"two"}
    assert not world.holds("cherrypie") and not world.holds("closed/one")


@pytest.mark.parametrize("folder", ["sessions/closed", "archived_sessions/closed"])
def test_a_closed_codex_file_that_comes_while_a_sync_runs_counts(world, folder):
    world.use()
    late = world.codex("one", "cherrypie", folder=f"../{folder}")
    world.codex("one", "applesauce", folder="a")
    world.codex("two", "bananabread", folder="a")
    comes_late(world, late)
    assert set(world.opened) == {"two"} == world.rows()
    assert not world.holds("applesauce") and not world.holds("cherrypie")


def test_a_closed_codex_file_that_comes_to_a_folder_already_listed_counts(world):
    world.use()
    late = world.codex("one", "cherrypie", folder="closed")
    world.codex("one", "applesauce", folder="../archived_sessions/a")
    world.codex("two", "bananabread", folder="a")
    comes_late(world, late, after=2)
    assert set(world.opened) == {"two"} == world.rows()


def test_a_link_that_leads_to_a_closed_file_while_a_sync_runs_counts(world):
    world.use()
    world.codex("one", "applesauce", folder="../archived_sessions/a")
    world.codex("two", "bananabread", folder="a")
    link = world.home / ".codex-2" / "sessions" / "one.jsonl"
    link.parent.mkdir(parents=True)
    for folder in ("open", "closed"):
        (world.home / folder).mkdir()
        (world.home / folder / "x.jsonl").write_text("{}\n")
    link.symlink_to(world.home / "open" / "x.jsonl")

    def leads_elsewhere():
        link.unlink()
        link.symlink_to(world.home / "closed" / "x.jsonl")

    sync_and(world, leads_elsewhere, after=2)
    # The other file may have been asked for its marker until the next list.
    assert world.rows() == {"two"} and not world.holds("applesauce")
    assert str(link) not in world.places


@pytest.mark.parametrize("archive", ["sessions", "archived_sessions"])
def test_a_folder_with_the_name_of_a_transcript_closes_nothing(world, archive):
    world.use()
    world.codex("one", "applesauce", folder="a")
    world.claude("two", "bananabread", folder="a")
    (world.home / ".codex" / archive / "closed" / "one.jsonl").mkdir(parents=True)
    (world.home / ".claude/projects/closed/two.jsonl").mkdir(parents=True)
    assert world.sync() == {"one", "two"} == world.rows()


def agent(world, folder, ran_in="/open/a"):
    """An agent's file. The index has its session under another name."""

    path = world.claude("name", "applesauce", folder=folder, ran_in=ran_in)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    return world._write(path, [{**line, "isSidechain": True} for line in lines])


def test_a_search_repair_opens_no_agent_with_a_closed_copy(world):
    agent(world, "a")
    world.sync()
    world.use()
    agent(world, "closed")
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("DELETE FROM session_search_documents")
        conn.execute("DELETE FROM session_search_state")
    assert world.sync() == set() and world.rows() == {"agent-name"}


@pytest.mark.parametrize("late", [False, True])
def test_a_copy_of_an_agent_from_a_closed_folder_is_not_opened(world, late):
    agent(world, "a", "/closed/a")
    world.sync()
    assert world.rows() == {"agent-name"}
    world.use()
    second = agent(world, "b", "/open/b")
    world.claude("two", "bananabread", folder="a")
    comes_late(world, second) if late else world.sync()
    assert set(world.opened) == {"two"} and world.rows() == {"agent-name", "two"}


def test_an_ignored_copy_closes_nothing(world):
    world.use()
    (world.home / ".logpile-ignore").write_text("*/closed/*\n")
    world.claude("one", "applesauce", folder="a")
    world.claude("one", "applesauce", folder="closed")
    assert world.sync() == {"one"} == world.rows()


def test_a_closed_public_session_is_not_even_hashed(world):
    """A sync hashes public sessions to see whether they changed."""
    path = world.claude("one", "applesauce")
    world.sync()
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        conn.row_factory = sqlite3.Row
        (row,) = map(dict, conn.execute("SELECT * FROM sessions"))
        row["copy_retry_pending"] = 0
        for folder, hashes in (("/open/a", 1), ("/closed/a", 0)):
            row |= {"visibility": "public", "workspace_root": folder}
            rules = LocalRules(lambda paths: [p for p in paths if p == "/closed/a"])
            with mock.patch(
                "logpile.sync.file_hash", return_value=row["file_hash"]
            ) as hashed:
                sync._preflight_shared_copy_volume(
                    home=world.home,
                    shared_dir=world.shared,
                    existing={path.stem: row},
                    patterns=[],
                    disk_guarded=True,
                    gate=Gate(rules, conn),
                )
            assert hashed.call_count == hashes


def test_a_repair_from_logpiles_own_copy_asks_first(world):
    """With the source gone, a newer parser reads the copy again."""
    paths = [
        world.claude("one", "applesauce", ran_in="/closed/a"),
        world.codex("two", "bananabread", ran_in="/closed/b"),
        world.claude("three", "cherrypie"),
    ]
    world.sync()
    for path in paths:
        path.unlink()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE sessions SET token_version = 1")
    assert world.sync() == {"three"}
    assert world.rows() == {"one", "two", "three"} and world.finds("applesauce")


def _add(path, *lines):
    with path.open("a") as handle:
        handle.writelines(json.dumps(line) + "\n" for line in lines)


def _moves(world):
    """A session that moved into a closed folder, and a fork of a closed one."""

    moved = world.claude("one", "applesauce", ran_in="/open/a")
    _add(moved, {"type": "user", "cwd": "/closed/a", "message": {"content": "x"}})
    fork = world.codex("two", "bananabread", ran_in="/open/b")
    _add(fork, {"type": "session_meta", "payload": {"id": "o", "cwd": "/closed/b"}})
    return moved, fork


def test_every_folder_that_a_transcript_names_counts(world):
    world.use()
    _moves(world)
    assert world.sync() == {"one", "two"} and world.rows() == set()
    assert not world.holds("applesauce") and not world.holds("bananabread")
    assert world.sync() == set()


@pytest.mark.parametrize("sources", ["here", "gone"])
@pytest.mark.parametrize("due", ["search", "tokens"])
def test_sessions_indexed_before_get_their_look_from_any_reader(world, due, sources):
    paths = _moves(world)
    world.claude("three", "cherrypie")
    world.sync()
    if sources == "gone":
        for path in paths:
            path.unlink()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        if due == "search":
            conn.execute("DELETE FROM session_search_documents")
            conn.execute("DELETE FROM session_search_state")
        else:
            conn.execute(
                "UPDATE sessions SET token_version = 1, first_user_message = 'old'"
            )
    assert {"one", "two"} <= world.sync()
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        texts = conn.execute(
            "SELECT DISTINCT session_id FROM session_search_documents "
            "WHERE transcript_text IS NOT NULL"
        ).fetchall()
        # The search index was emptied, and only the open session came back.
        assert due == "tokens" or texts == [("three",)]
        told = dict(conn.execute("SELECT session_id, first_user_message FROM sessions"))
        assert (told["one"] == "old") == (due == "tokens") and len(told) == 3
    assert world.sync() == set()


def test_may_move_looks_too(world):
    _moves(world)
    world.claude("three", "cherrypie")
    world.sync()
    world.use()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "home", lambda: world.home)
        asked = CliRunner().invoke(
            cli, ["may-move", "one", "two", "three", "--db", str(world.db)]
        )
    assert [line.split("\t")[1] for line in asked.output.splitlines()] == [
        *("no", "no", "yes")
    ]


def test_what_one_look_shows_holds_for_the_rest_of_the_sync(world):
    path = world.claude("one", "applesauce")
    world.sync()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE session_search_state SET last_error = 'x'")
    _add(path, {"type": "user", "cwd": "/closed/a", "message": {"content": "x"}})
    copies = world.shared.rglob("*.jsonl")
    before = {copy: copy.stat().st_atime_ns for copy in copies}
    assert world.sync() == {"one"}
    assert not any(str(world.shared) in name for name in world.places)
    assert before and world.finds("applesauce")


def test_only_a_records_own_folder_counts(world):
    """Not one that a tool was called with, and never a relative one."""
    world.use(
        "import os\n\ndef closed(paths):\n"
        "    return {p for p in paths if os.path.commonpath([p, '/closed']) != '/'}\n"
    )
    for name, folder in (("one", "web"), ("two", "/closed/a")):
        call = {"type": "tool_use", "name": "x", "input": {"cwd": folder}}
        path = world.claude(name, name + "needle")
        _add(path, {"type": "assistant", "message": {"content": [call]}})
    world.claude("three", json.dumps('they set "cwd": "/closed/c" there'))
    world.claude("four", "applesauce", ran_in="web")  # Its own, but relative.
    world.sync()
    assert world.rows() == {"one", "two", "three"}
    assert world.sync() == set()


def _tells(path, text):
    said = {"type": "input_text", "text": text}
    message = {"type": "message", "role": "user", "content": [said]}
    _add(path, {"type": "response_item", "payload": message})


def test_a_folder_that_codex_tells_only_in_a_message(world):
    def write(
        name, text, *folders, form="<environment_context>{}</environment_context>"
    ):
        path = world.codex(name, text, ran_in=None)
        for folder in folders:
            _tells(path, form.format(f"\n  <cwd>{folder}</cwd>\n"))
        return path

    before = write("before", "damsonjam", "/open/a")
    world.sync()
    world.use()
    write("one", "applesauce", "/open/a")
    write("two", "bananabread", "/open/a", "/closed/a")
    write("three", "cherrypie", "/open/a", form="{}")
    write("four", "damsonjam", "/closed/a", form="{}")
    _add(before, {"type": "event_msg", "payload": {"type": "x"}})
    assert world.sync() == {"before", "one", "two", "three", "four"}
    assert world.rows() == {"before", "one", "three"}
    assert not world.holds("bananabread")
    assert world.sync() == set()


@pytest.mark.parametrize(
    "text",
    [
        "why does it use `<cwd>(.*?)</cwd>`?",
        "set <cwd>/closed/x</cwd> in the test",
        "<environment_context><cwd>...</cwd></environment_context>",
    ],
)
def test_a_message_about_a_folder_shuts_nothing(world, text):
    world.use()
    _tells(world.codex("one", "applesauce"), text)
    world.sync()
    assert world.rows() == {"one"}


def test_codex_may_tell_of_a_move_only_in_a_message(world):
    world.use()
    told = "<environment_context>\\n<cwd>/closed/a</cwd>\\n</environment_context>"
    _tells(world.codex("one", "applesauce"), told)
    assert world.sync() == {"one"} and world.rows() == set()


@pytest.mark.parametrize("write", ["claude", "codex"])
def test_a_marker_in_a_copy_without_a_folder_still_holds(world, write):
    world.use()
    make = getattr(world, write)
    make("one", "applesauce", folder="b")
    marked = make("one", "logpile:private", ran_in=None, folder="a")
    os.utime(marked, (time.time() + 9, time.time() + 9))
    for _ in range(3):
        world.sync()
        assert world.rows() == set() and not world.holds("applesauce")


def _archived(world, name, text, **options):
    """A second file of a Codex session, among the finished ones."""
    path = world.codex(name, text, folder="aside", **options)
    archived = world.home / ".codex" / "archived_sessions" / path.name
    archived.parent.mkdir(exist_ok=True)
    return path.rename(archived)


def test_a_closed_second_file_is_not_opened_for_its_marker(world):
    world.use("def closed(paths):\n    return {p for p in paths if '/arch' in p}\n")
    second = _archived(world, "one", "logpile:private")
    world.codex("one", "applesauce")
    with mock.patch.object(Gate, "learn_copies"):  # It came after the rules' answer.
        for _ in range(2):
            world.sync()
            assert str(second) not in world.places


def test_a_second_file_from_a_closed_folder_gives_no_marker(world):
    world.use()
    second = _archived(world, "one", "logpile:private", ran_in="/closed/a")
    world.codex("one", "applesauce")
    with mock.patch("logpile.sync.find_private_marker", return_value=None) as asked:
        world.sync()
    assert mock.call(second) not in asked.call_args_list
    assert world.rows() == set()  # A session is open only if all its files are.


def test_a_marker_in_a_second_file_without_a_folder_counts_in_the_index(world):
    world.use()
    world.codex("one", "applesauce")
    world.sync()
    _archived(world, "one", "logpile:private", ran_in=None)
    for _ in range(2):
        world.sync()
        with contextlib.closing(sqlite3.connect(world.db)) as conn:
            [(level,)] = conn.execute("SELECT visibility FROM sessions")
        assert level == "private"


@pytest.mark.parametrize("write", ["claude", "codex"])
def test_a_marker_without_a_folder_counts_for_the_session_it_is_of(world, write):
    if write == "claude":  # An agent's session goes by the id in the file.
        one = world.claude("a", "applesauce")
        two = world.claude("b", "logpile:private", ran_in=None)
        for path in (one, two):
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            world._write(path, [{**line, "agentId": "one"} for line in lines])
        world.use()
        world.sync()
    else:  # It was in the index before there were rules.
        path = world.codex("one", "applesauce", ran_in=None)
        world.sync()
        world.use()
        with path.open("a") as handle:
            handle.write(path.read_text().replace("applesauce", "logpile:private"))
    for _ in range(2):
        world.sync()
        with contextlib.closing(sqlite3.connect(world.db)) as conn:
            [(level,)] = conn.execute("SELECT visibility FROM sessions")
        assert level == "private" and not list(world.shared.rglob("*.jsonl"))


def test_unchanged_second_files_are_read_once(world):
    world.use()
    second = _archived(world, "one", "applesauce")
    world.codex("one", "applesauce")
    world.sync()
    assert str(second) in world.places
    world.sync()
    assert world.places == []


def test_public_sessions_get_their_look_too(world):
    path, _ = _moves(world)
    world.sync()
    artifact = world.shared.parent / "reviewed.jsonl"
    artifact.write_bytes(path.read_bytes())
    rules = LocalRules(lambda paths: [p for p in paths if "/closed" in p])
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "UPDATE sessions SET visibility = 'public', reviewed_artifact_path = ? "
            "WHERE session_id = 'one'",
            (str(artifact),),
        )
        conn.execute("DELETE FROM session_search_state")
        gate = Gate(rules, conn)
        with mock.patch("logpile.search.replace_session_search_index") as indexed:
            stats = backfill_search_index(conn, gate=gate)
        assert stats.closed == 2 and not indexed.called
        assert gate.closed_rows(conn.execute("SELECT * FROM sessions")) == {
            "one",
            "two",
        }


def test_the_plan_looks_at_a_public_source_once(world):
    path, _ = _moves(world)
    world.sync()
    rules = LocalRules(lambda paths: [p for p in paths if "/closed" in p])
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM sessions WHERE session_id = 'one'")
        row = dict(rows.fetchone()) | {"visibility": "public", "copy_retry_pending": 0}
        with mock.patch("logpile.sync.file_hash") as hashed:
            for looks in (1, 0):
                with mock.patch.object(
                    Gate, "looks_open", autospec=True, side_effect=Gate.looks_open
                ) as looked:
                    sync._preflight_shared_copy_volume(
                        home=world.home,
                        shared_dir=world.shared,
                        existing={path.stem: row},
                        patterns=[],
                        disk_guarded=True,
                        gate=Gate(rules, conn),
                    )
                assert looked.call_count == looks and not hashed.called


def test_odd_records_stop_nothing(world):
    world.use()
    one = world.codex("one", "applesauce")
    _tells(one, "<environment_context><cwd>~nobody-here/x</cwd></environment_context>")
    two = world.claude("two", "bananabread")
    _add(two, {"type": ["a"], "cwd": "/open/b"}, ["a"], {"cwd": 7}, {"payload": 7})
    three = world.claude("three", "cherrypie")
    with three.open("ab") as handle:
        handle.write(b'{"type": "user", "cwd": "/closed/a", "x": "\xff"}\n')
    world.sync()
    assert world.rows() == {"one", "two"}
    assert "three" not in world.sync()


def test_a_no_is_found_again_by_the_sessions_id(world):
    """Its id may come from inside the file, not from the file's name."""
    path = world.claude("name", "applesauce")
    _add(path, {"type": "user", "cwd": "/closed/a", "message": {"content": "x"}})
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text(
        "".join(json.dumps({**line, "isSidechain": True}) + "\n" for line in lines)
    )
    world.sync()
    assert world.rows() == {"agent-name"}
    path.unlink()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE session_search_state SET last_error = 'x'")
    assert len(world.sync()) == 1 and world.sync() == set()


def test_git_runs_once_for_each_folder(tmp_path):
    asked = []
    with mock.patch(
        "logpile.sync._git_output",
        side_effect=lambda *a: asked.append(a) or f"{tmp_path}/tree\n{tmp_path}/r/.git",
    ):
        roots = sync.repository_roots()
        for _ in range(3):
            assert roots(str(tmp_path)) == [f"{tmp_path}/tree", f"{tmp_path}/r"]
    assert len(asked) == 1


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("write", ["claude", "codex"])
def test_a_copy_without_a_folder_shuts_nobody_out(world, write, known):
    world.use()
    make = getattr(world, write)
    stub = make("one", "stub", ran_in=None, folder="a")
    os.utime(stub, (time.time() + 9, time.time() + 9))  # The newer one counts.
    if known:
        assert world.sync() == {"one"} and world.rows() == set()
    make("one", "applesauce", folder="b")
    world.sync()
    if write == "claude" and not known:
        world.sync()  # Which one counts was settled before the look.
    assert world.rows() == {"one"} and world.finds("applesauce")


def test_nothing_runs_in_a_closed_folder(tmp_path):
    """Git tells the repository, so it is asked last, and not through a link."""
    (tmp_path / "closed").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "closed")
    init_db(tmp_path / "x.db")
    rules = LocalRules(lambda paths: [p for p in paths if "/closed" in p])
    asked = []
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as conn:
        gate = Gate(rules, conn, lambda folder: asked.append(folder) or ())
        for name in ("closed", "link", "open"):
            path = tmp_path / f"{name}.jsonl"
            _add(path, {"cwd": str(tmp_path / name)})
            size = path.stat().st_size
            assert gate.looks_open(path, size) == (name == "open")
    assert asked == [str(tmp_path / "open")]


def test_a_later_folder_may_be_a_link_to_a_closed_one(world, tmp_path):
    (tmp_path / "closed").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "closed")
    world.use()
    path = world.claude("one", "applesauce")
    _add(path, {"type": "x", "cwd": str(tmp_path / "link")})
    assert world.sync() == {"one"} and world.rows() == set()


@pytest.mark.parametrize("kind", ["link", "repository", "worktree"])
def test_a_folder_counts_by_each_of_its_names(world, tmp_path, kind):
    real = tmp_path / "real"
    (real / "below").mkdir(parents=True)
    ran_in = real / "below"
    closed = real
    if kind == "link":
        ran_in = closed = tmp_path / "link"
        ran_in.symlink_to(real)
    else:
        git = ["git", "-C", str(real), "-c", "user.name=a", "-c", "user.email=a@b.c"]
        subprocess.run([*git, "init", "-q"], check=True)
        if kind == "worktree":
            subprocess.run([*git, "commit", "-qm", "a", "--allow-empty"], check=True)
            ran_in = tmp_path / "tree"
            subprocess.run([*git, "worktree", "add", "-q", str(ran_in)], check=True)
        closed = real.resolve()
    world.use(f"def closed(paths):\n    return {{{str(closed)!r}}} & set(paths)\n")
    world.claude("one", "applesauce", ran_in=str(ran_in))
    world.claude("two", "logpile:private", ran_in=str(ran_in))
    assert world.sync() == {"one", "two"} and world.rows() == set()
    assert not world.holds("applesauce")
    assert world.sync() == set()


@pytest.mark.parametrize("write", ["claude", "codex"])
def test_a_private_marker_changes_nothing_about_the_one_look(world, write):
    world.use()
    getattr(world, write)("one", "logpile:private", ran_in="/closed/a")
    assert world.sync() == {"one"}
    assert world.sync() == set() == world.rows()


def test_a_look_is_remembered_however_the_sync_ends(world):
    world.claude("one", "applesauce", ran_in="/closed/a")
    two = world.claude("two", "bananabread", ran_in="/odd/a")
    _add(two, {"type": "x", "cwd": "/fine/a"})  # Which of them failed isn't said.
    world.use(
        "def closed(paths):\n    assert not any('/odd' in p for p in paths)\n"
        "    return {p for p in paths if '/closed' in p}\n"
    )
    for opened in ({"one", "two"}, set()):  # Then it stops at the name alone.
        with pytest.raises(LocalRulesError):
            world.sync()
        assert set(world.opened) == opened


def test_a_file_that_names_no_folder_yet_is_looked_at_again_once_it_grew(world):
    # Such rules can't be asked about an empty path.
    world.use(
        "import os\n\ndef closed(paths):\n"
        "    return {p for p in paths if os.path.commonpath([p, '/closed']) != '/'}\n"
    )
    world.claude("one", "applesauce", ran_in=None)
    world.claude("two", "bananabread")
    assert world.sync() == {"one", "two"} and world.rows() == {"two"}
    assert world.sync() == set()
    path = world.claude("one", "applesauce", ran_in=None)
    _add(path, {"type": "user", "cwd": "/open/a"})
    assert world.sync() == {"one"} and world.rows() == {"one", "two"}


def test_a_file_that_names_no_folder_goes_by_its_row(world):
    path = world.claude("one", "applesauce", ran_in=None)
    world.sync()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE sessions SET workspace_root = '/open/a'")
    world.use()
    _add(path, {"type": "user", "message": {"role": "user", "content": "damsonjam"}})
    assert world.sync() == {"one"} and world.finds("damsonjam")


def test_an_indexed_session_without_a_folder_is_a_doubt(world):
    world.claude("one", "applesauce", ran_in=None)
    world.sync()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE session_search_state SET last_error = 'x'")
    assert world.sync() == set() and world.finds("applesauce")


def test_no_copy_of_a_session_is_read_if_one_is_closed(world):
    world.claude("one", "applesauce", folder="a")
    world.sync()
    world.claude("one", "applesauce", folder="closed")
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE session_search_state SET last_error = 'x'")
    assert world.sync() == set() and world.finds("applesauce")


def test_a_closed_public_session_stays_searchable_here(world):
    world.claude("one", "applesauce", ran_in="/closed/a")
    world.sync()
    world.use()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE sessions SET visibility = 'public', session_goal = 'new'")
        for _ in range(2):
            rules = LocalRules(lambda paths: [p for p in paths if "/closed" in p])
            stats = backfill_search_index(conn, gate=Gate(rules, conn))
            assert (stats.closed, stats.errors, stats.unconfirmed) == (1, 0, 0)
            assert search_sessions(conn, "applesauce")


def test_rules_are_asked_in_few_calls(world):
    for index in range(12):
        world.claude(f"s{index}", f"text{index}")
    world.sync()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE sessions SET token_version = 1")
    calls = world.home.parent / "calls"
    world.use(
        f"def closed(paths):\n    open({str(calls)!r}, 'a').write('x')\n    return ()\n"
    )
    assert len(world.sync()) == 12
    assert len(calls.read_text()) <= 4


@pytest.mark.parametrize("odd", ["\0", "\ud800"], ids=["null", "surrogate"])
@pytest.mark.parametrize("write", [World.claude, World.codex])
def test_a_folder_that_no_disk_can_have_stops_nothing(world, write, odd):
    world.use()
    write(world, "shut", "applesauce", ran_in=f"/closed/a{odd}b")
    write(world, "one", "bananabread")
    # Only its first record counts for the index, and all of them for the rules.
    _add(write(world, "two", "cherrypie"), {"cwd": f"/open/b{odd}"}, {"cwd": f"~{odd}"})
    world.sync()
    assert world.rows() == {"one", "two"}
    assert world.sync() == set()  # A no is remembered under any name.


def test_a_name_on_which_the_rules_fail_is_asked_first_from_then_on(world, tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "sub").mkdir()
    (tmp_path / "link").symlink_to(repo / "sub")
    fails = "def closed(paths):\n    if {!r} in paths:\n        1 / 0\n    return []\n"
    for name, ran_in in ((repo, repo / "sub"), (repo / "sub", tmp_path / "link")):
        path = world.claude("one", "applesauce", ran_in=str(ran_in))
        world.use(fails.format(str(name.resolve())))
        for opened in ({"one"}, set(), set()):
            with pytest.raises(LocalRulesError):
                world.sync()
            assert set(world.opened) == opened
        world.use()  # Once they work, nothing holds the session back.
        world.sync()
        assert world.rows() == {"one"}
        path.unlink()
        world.db.unlink()


def test_a_bare_carriage_return_ends_a_record(world):
    world.use()
    path = world.claude("one", "applesauce")
    with path.open("ab") as handle:
        handle.write(b'{"type": "user"}\r{"type": "user", "cwd": "/closed/a"}\r')
    world.sync()
    assert world.rows() == set()


def test_no_file_of_a_public_session_is_hashed_without_a_look(world):
    # The plan looks at the first of its files, and the work at the newest.
    first = world.claude("one", "applesauce", folder="a")
    os.utime(first, (1_700_000_000,) * 2)
    path = world.claude("one", "applesauce", folder="b")
    _add(path, {"type": "user", "cwd": "/closed/a", "message": {"content": "x"}})
    world.sync()
    options = ["--db", str(world.db), "--shared", str(world.shared)]
    approve = ["publish", "approve", "one", *options, "--visibility", "public"]
    assert CliRunner().invoke(cli, approve).exit_code == 0
    world.sync()
    world.use()
    with mock.patch("logpile.sync.file_hash", side_effect=sync.file_hash) as hashed:
        world.sync()
        assert world.sync() == set()
    assert path not in [call.args[0] for call in hashed.call_args_list]


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_public_session_goes_on_in_its_next_file_if_one_cannot_be_read(world):
    live = world.codex("one", "applesauce")
    world.sync()
    options = ["--db", str(world.db), "--shared", str(world.shared)]
    approve = ["publish", "approve", "one", *options, "--visibility", "public"]
    assert CliRunner().invoke(cli, approve).exit_code == 0
    world.use()
    world.sync()
    kept = world.home / ".codex" / "archived_sessions" / "one.jsonl"
    kept.parent.mkdir()
    kept.write_text(live.read_text())
    _tells(kept, "bananabread")
    live.chmod(0)
    world.sync()
    assert world.finds("bananabread")


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize(
    "closed",
    [
        ".codex",
        ".openclaw",
        ".openclaw/agents/a",
        ".subfleet",
        ".subfleet/lanes",
        ".subfleet/lanes/codex-1",
        ".subfleet/lanes/codex-1/sessions",
    ],
)
def test_a_folder_that_cannot_be_looked_into_is_not_a_missing_one(world, closed):
    path = world.codex("one", "applesauce")
    other = world.home / ".openclaw/agents/a/agent/codex-home/sessions/two.jsonl"
    other.parent.mkdir(parents=True)
    other.write_text(path.read_text())
    lane = world.home / ".subfleet/lanes/codex-1/sessions/three.jsonl"
    lane.parent.mkdir(parents=True)
    lane.write_text(path.read_text())
    assert set(every_transcript_file(world.home)) == {path, other, lane}
    around = world.home / closed
    around.chmod(0)
    try:
        with pytest.raises(PermissionError):
            list(every_transcript_file(world.home))
    finally:
        around.chmod(0o700)


def test_a_closed_lane_log_is_not_opened(world):
    log = world.codex("one", "applesauce")
    for lane in ("closed", "codex-1"):
        path = world.home / ".subfleet/lanes" / lane / f"sessions/{lane}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(log.read_text())
        _tells(path, f"{lane}bread")
    world.use(IN_CLOSED)
    assert world.sync() == {"one", "codex-1"} == world.rows()
    assert world.finds("codex-1bread") and not world.finds("closedbread")


IN_CLOSED = "def closed(paths):\n    return [p for p in paths if '/closed/' in p]\n"


@pytest.mark.parametrize("link", [".", "lanes", "lanes/b", "lanes/b/sessions"])
def test_a_lane_behind_a_link_is_judged_by_where_it_leads(world, link):
    log = world.codex("one", "applesauce")
    end = (Path("lanes/b/sessions") / "two.jsonl").relative_to(link)
    (world.home / "closed" / end).parent.mkdir(parents=True)
    (world.home / "closed" / end).write_text(log.read_text())
    at = world.home / ".subfleet" / link
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(world.home / "closed")
    world.use(IN_CLOSED)
    assert world.sync() == {"one"} == world.rows()
    world.use("def closed(paths):\n    return []\n")
    assert world.sync() == {"two"} and world.rows() == {"one", "two"}


def test_a_folder_that_becomes_a_link_during_a_sync_is_judged_anew(world):
    path = world.codex("one", "applesauce")
    top = world.home / ".codex"
    world.use(IN_CLOSED)
    plan = sync._preflight_shared_copy_volume

    def then_link(*args, **kwargs):
        done = plan(*args, **kwargs)
        top.rename(world.home / "closed")
        top.symlink_to(world.home / "closed")
        _tells(path, "bananabread")
        return done

    with mock.patch("logpile.sync._preflight_shared_copy_volume", then_link):
        world.sync()
    assert not world.finds("bananabread")


@pytest.mark.parametrize("again", [False, True])
def test_a_folder_that_became_a_link_is_judged_by_where_it_leads(world, again):
    path = world.codex("one", "applesauce")
    if again:  # Its stored path is known then.
        world.sync()
    top = world.home / ".codex"
    top.rename(world.home / "closed")
    top.symlink_to(world.home / "closed")
    _tells(path, "bananabread")
    world.use(IN_CLOSED)
    assert world.sync() == set()
    assert not world.finds("bananabread")


def test_a_stored_path_in_a_lane_that_became_a_link_is_not_opened(world):
    log = world.codex("one", "applesauce")
    lane = world.home / ".subfleet/lanes/a"
    path = lane / "sessions/two.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(log.read_text())
    assert world.sync() == {"one", "two"} == world.rows()
    lane.rename(world.home / "closed")
    lane.symlink_to(world.home / "closed")
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        for (copy,) in conn.execute("SELECT shared_path FROM sessions"):
            Path(copy).unlink()
        conn.execute("UPDATE session_search_state SET search_version = 0")
        conn.commit()
    world.use(IN_CLOSED)
    assert "two" not in world.sync()


BROKEN = {
    "missing": None,
    "no function": "closing = 1\n",
    "not Python": "def closed(:\n",
    "raises": "def closed(paths):\n    raise OSError('/closed/secret')\n",
    "stops": "raise SystemExit(0)\n",
    "nothing": "def closed(paths):\n    return None\n",
    "a path": "def closed(paths):\n    return paths[0]\n",
    "unasked": "def closed(paths):\n    return {'/else'}\n",
    "a word": "def closed(paths):\n    return ''\n",
}


@pytest.mark.parametrize("kind", BROKEN)
def test_with_broken_rules_nothing_is_opened(world, kind):
    world.claude("one", "applesauce")
    world.use(BROKEN[kind] or "")
    if BROKEN[kind] is None:
        world.rules.unlink()
    with pytest.raises(LocalRulesError) as stopped:
        world.sync()
    assert not world.opened and world.rows() == set()
    assert "secret" not in str(stopped.value)


def test_rules_that_never_worked_are_not_forgotten(world):
    world.claude("one", "applesauce")
    world.use("broken(\n")
    with pytest.raises(LocalRulesError):
        world.sync()
    (world.home / ".logpile-rules").unlink()
    with pytest.raises(LocalRulesError, match="is gone"):
        world.sync()
    assert not world.opened


def test_rules_may_be_an_ordinary_module(world):
    world.claude("one", "applesauce", folder="closed")
    world.use(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n\n"
        "@dataclass\nclass Rule:\n    word: str\n\n"
        "def closed(paths):\n    return [p for p in paths if Rule('/closed').word in p]\n"
    )
    assert world.sync() == set()


def test_losing_the_setting_opens_nothing(world):
    world.use()
    world.claude("one", "applesauce")
    world.sync()
    setting = world.home / ".logpile-rules"
    setting.unlink()
    world.claude("one", "applesauce", more=["later"])
    with pytest.raises(LocalRulesError, match="is gone"):
        world.sync()
    assert not world.opened
    setting.write_text("none\n")
    assert world.sync() == {"one"}
    setting.unlink()  # Nothing was in use any more.
    world.claude("one", "applesauce", more=["later", "still"])
    assert world.sync() == {"one"}


def test_the_setting_needs_a_whole_path(tmp_path):
    db = tmp_path / "x.db"
    init_db(db)
    setting = tmp_path / ".logpile-rules"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert not load_local_rules(tmp_path, conn).in_use
        for odd in ("rules.py", "", " \n", "NONE", "/a.py\n/b.py"):
            setting.write_text(odd)
            with pytest.raises(LocalRulesError):
                load_local_rules(tmp_path, conn)
        setting.write_bytes(b"\xff")
        with pytest.raises(LocalRulesError):
            load_local_rules(tmp_path, conn)
        setting.write_text("none")
        assert not load_local_rules(tmp_path, conn).in_use
        assert get_meta(conn, "local_rules_in_use") is None


STEPS = st.lists(
    st.tuples(
        st.sampled_from(["claude", "codex"]),
        st.integers(0, 3),  # Which session.
        st.sampled_from(["p", "q", "closed"]),  # Where its file lies.
        st.sampled_from(["/open/a", "/closed/a"]),  # Where it ran.
        st.booleans(),  # Whether the rules are in use from here on.
    ),
    max_size=8,
)


@settings(
    max_examples=int(os.environ.get("RULE_RUNS", "60")),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(steps=STEPS)
def test_no_order_of_events_opens_a_file_known_to_be_closed(tmp_path_factory, steps):
    world = World(tmp_path_factory.mktemp("w"))
    known: dict[str, str] = {}  # The folder that an earlier sync has seen.
    ruled = False
    for turn, (kind, number, folder, ran_in, rules) in enumerate(steps):
        name = f"{kind}{number}"
        path = getattr(world, kind)(name, f"text{turn}x", ran_in=ran_in, folder=folder)
        if rules and not ruled:
            world.use()
            ruled = True
        before = world.rows() if turn else set()
        opened = world.sync()
        files = [p for p in world.home.rglob("*.jsonl") if p.stem == name]
        if ruled and (
            any("/closed" in str(p) for p in files) or "/closed" in known.get(name, "")
        ):
            assert name not in opened, (kind, folder, ran_in)
        elif name in opened and path in files:
            known[name] = ran_in
        assert before <= world.rows()  # Nothing is ever taken out.
        if ruled and name not in opened:
            assert not world.finds(f"text{turn}x")
