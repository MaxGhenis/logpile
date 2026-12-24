"""The local rules: closed transcripts are never opened, and any doubt closes."""

import builtins
import contextlib
import io
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from logpile import sync
from logpile.cli import cli
from logpile.db import get_meta, init_db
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
        said = io.StringIO()
        real_open, real_os_open = builtins.open, os.open

        def spy(real, where):
            def opening(file, *args, **kwargs):
                if str(file).endswith(".jsonl") and str(file).startswith(str(where)):
                    self.opened.append(Path(file).stem)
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


def test_every_folder_that_a_transcript_names_counts(world):
    """A session can move, and a fork carries another one's history."""
    world.use()
    moved = world.claude("one", "applesauce", ran_in="/open/a")
    fork = world.codex("two", "bananabread", ran_in="/open/b")
    for path, line in (
        (moved, {"type": "user", "cwd": "/closed/a", "message": {"content": "x"}}),
        (fork, {"type": "session_meta", "payload": {"id": "o", "cwd": "/closed/b"}}),
    ):
        with path.open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    told = {"type": "text", "text": 'they set "cwd": "/closed/c" there'}
    world.claude("three", json.dumps(told))  # Only talk about a folder.
    assert world.sync() == {"one", "two", "three"} and world.rows() == {"three"}
    assert not world.holds("applesauce") and not world.holds("bananabread")
    assert world.sync() == set()


def test_a_later_folder_may_be_a_link_to_a_closed_one(world, tmp_path):
    (tmp_path / "closed").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "closed")
    world.use()
    path = world.claude("one", "applesauce")
    with path.open("a") as handle:
        handle.write(json.dumps({"type": "x", "cwd": str(tmp_path / "link")}) + "\n")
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
    assert world.sync() == {"one"} and world.rows() == set()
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
    world.claude("two", "bananabread", ran_in="/odd/a")
    world.use(
        "def closed(paths):\n    assert not any('/odd' in p for p in paths)\n"
        "    return {p for p in paths if '/closed' in p}\n"
    )
    for opened in ({"one", "two"}, {"two"}):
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
    with path.open("a") as handle:
        handle.write(json.dumps({"type": "user", "cwd": "/open/a"}) + "\n")
    assert world.sync() == {"one"} and world.rows() == {"one", "two"}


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
            stats = backfill_search_index(
                conn, closed_rows=lambda rows: {row["session_id"] for row in rows}
            )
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
    max_examples=60,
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
