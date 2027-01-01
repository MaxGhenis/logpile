"""A private session stays private until its owner changes that by hand."""

import json
import sqlite3
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

from logpile import db, sync
from logpile.cli import cli
from logpile.sync import sync_sessions

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")

MARKER = "# logpile:private"
KINDS = ("claude", "codex")


class Sessions:
    """A home whose files each hold what somebody said, line by line."""

    def __init__(self, root: Path) -> None:
        self.home, self.shared = root / "home", root / "data" / "shared"
        self.db = root / "data" / "x.db"

    def write(self, kind, folder, *said, name="one", session="one") -> Path:
        if kind == "claude":
            top = self.home / ".claude/projects" / folder / "root/subagents"
            ids = {"agentId": session, "sessionId": "root", "cwd": "/work"}
            lines = [
                {"type": "user", "message": {"role": "user", "content": text}, **ids}
                for text in said
            ]
        else:
            # Codex keeps finished sessions in a second folder.
            top = self.home / ".codex" / folder
            lines = [{"type": "session_meta", "payload": {"id": name, "cwd": "/work"}}]
            for text in said:
                content = [{"type": "input_text", "text": text}]
                message = {"type": "message", "role": "user", "content": content}
                lines.append({"type": "response_item", "payload": message})
        path = top / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = {"timestamp": "2026-12-01T10:00:00Z"}
        path.write_text("".join(json.dumps(stamp | line) + "\n" for line in lines))
        return path

    def sync(self, user="alice"):
        return sync_sessions(self.shared, self.db, user, "machine-1", self.home)

    def row(self):
        """The one session in the index. Its copy lies where it belongs."""
        with db.get_db(self.db) as conn:
            [row] = conn.execute("SELECT * FROM sessions").fetchall()
        copy = Path(row["shared_path"])
        private = row["visibility"] == "private"
        assert copy.exists() and copy.is_relative_to(self.shared) != private
        assert list(self.shared.rglob("*.jsonl")) == ([] if private else [copy])
        return row

    def rows(self) -> int:
        with db.get_db(self.db) as conn:
            return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    def by_hand(self, level: str) -> None:
        with db.get_db(self.db) as conn:
            [(name,)] = conn.execute("SELECT session_id FROM sessions").fetchall()
            db.set_session_visibility(conn, name, level, shared_dir=self.shared)

    def apply_rules(self, **options) -> None:
        with db.get_db(self.db) as conn:
            db.recompute_session_visibility(conn, shared_dir=self.shared, **options)

    def delete_rule(self, rule: int) -> None:
        with db.get_db(self.db) as conn:
            db.delete_visibility_rule(conn, rule, shared_dir=self.shared)

    def default(self, level: str) -> None:
        db.init_db(self.db)
        with db.get_db(self.db) as conn:
            db.ensure_user(conn, "alice")
            db.update_user(conn, "alice", default_session_visibility=level)

    def rule(self, pattern: str, visibility="private", priority=100) -> int:
        db.init_db(self.db)
        with db.get_db(self.db) as conn:
            db.ensure_user(conn, "alice")
            return db.create_visibility_rule(
                conn,
                "alice",
                field="source_path",
                match_mode="contains",
                pattern=pattern,
                visibility=visibility,
                priority=priority,
            )["id"]


@pytest.fixture
def sessions(tmp_path):
    return Sessions(tmp_path)


def why(row) -> tuple:
    return tuple(
        row[f"visibility{part}"] for part in ("", "_source", "_rule_id", "_reason")
    )


def folders(kind) -> tuple[str, str]:
    return ("a", "b") if kind == "claude" else ("sessions", "archived_sessions")


@pytest.mark.parametrize("kind", KINDS)
def test_a_private_rule_holds_until_the_owner_releases_it(sessions, kind):
    first, second = folders(kind)
    rule = sessions.rule(f"/{first}/")
    path = sessions.write(kind, first, "hello")
    sessions.sync()
    before = why(sessions.row())
    assert before[:3] == ("private", "rule", rule)

    path.unlink()
    sessions.write(kind, second, "hello", "more")
    sessions.sync()
    row = sessions.row()
    assert why(row) == before and row["user_message_count"] == 2
    sessions.apply_rules()
    assert why(sessions.row()) == before
    with db.get_db(sessions.db) as conn:
        preview = db.preview_session_visibility(conn, row["session_id"])
    assert why(preview["decision"]) == before

    sessions.delete_rule(rule)
    assert sessions.row()["visibility"] == "private"
    sessions.apply_rules(include_private=True)
    assert why(sessions.row())[:2] == ("unlisted", "default")


def test_rules_apply_says_how_many_sessions_are_private(sessions):
    def apply(*options) -> str:
        files = ["--db", str(sessions.db), "--shared", str(sessions.shared)]
        result = CliRunner().invoke(cli, ["rules", "apply", *files, *options])
        assert result.exit_code == 0, result.output
        return result.output

    sessions.default("private")
    sessions.rule("ruled")
    for name in ("ruled-1", "ruled-2", "other-1", "other-2"):
        sessions.write("codex", "sessions", "hello", name=name)
    sessions.sync()
    assert "Recomputed 4 session(s). Private now: 4." in apply()

    # The rule still asks for two of them. The other two stay private as well.
    sessions.default("unlisted")
    with pytest.warns(RuntimeWarning, match="make 2 private session"):
        assert "Recomputed 2 session(s). Private now: 4." in apply()
    assert "Private now: 1." in apply("--session", "ruled-1")
    assert "Private now: 2." in apply("--include-private", "--user", "alice")


def test_no_other_rule_default_or_user_makes_it_visible(sessions):
    sessions.rule("one.jsonl")
    sessions.write("codex", "sessions", "hello")
    sessions.sync()
    before = why(sessions.row())
    other = sessions.rule("/sessions/", "unlisted", priority=1)
    sessions.apply_rules()
    sessions.delete_rule(other)
    assert why(sessions.row()) == before

    sessions.write("codex", "sessions", "hello", "more")
    sessions.sync("bob")
    row = sessions.row()
    assert why(row) == before and row["username"] == "bob"
    sessions.apply_rules()
    assert why(sessions.row()) == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_private_default_holds_until_the_owner_releases_it(sessions, kind):
    sessions.default("private")
    folder, _ = folders(kind)
    sessions.write(kind, folder, "hello")
    sessions.sync()
    sessions.default("unlisted")
    sessions.write(kind, folder, "hello", "more")
    sessions.sync()
    row = sessions.row()
    assert row["visibility"] == "private" and row["user_message_count"] == 2
    sessions.apply_rules()
    sessions.delete_rule(sessions.rule("/elsewhere/"))
    assert sessions.row()["visibility"] == "private"
    sessions.apply_rules(include_private=True)
    assert sessions.row()["visibility"] == "unlisted"


def test_only_both_options_undo_a_private_setting_by_hand(sessions):
    sessions.write("codex", "sessions", "hello")
    sessions.sync()
    sessions.by_hand("private")
    for options in ({}, {"include_manual": True}, {"include_private": True}):
        sessions.apply_rules(**options)
        assert sessions.row()["visibility"] == "private"
    sessions.apply_rules(include_manual=True, include_private=True)
    assert sessions.row()["visibility"] == "unlisted"


def test_writing_a_session_again_keeps_it_private_and_why(sessions):
    rule = sessions.rule("one.jsonl")
    sessions.write("codex", "sessions", "hello")
    sessions.sync()
    before = sessions.row()
    assert before["visibility_rule_id"] == rule
    with db.get_db(sessions.db) as conn:
        db.upsert_session(
            conn,
            {
                **dict(before),
                "visibility": "unlisted",
                "visibility_source": "default",
                "visibility_rule_id": None,
                "visibility_reason": "default:unlisted",
            },
        )
    assert why(sessions.row()) == why(before)


def test_an_old_index_keeps_its_private_sessions_private(sessions):
    sessions.db.parent.mkdir(parents=True)
    with sqlite3.connect(sessions.db) as conn:
        texts = "source username project source_path shared_path machine model"
        texts += (
            " first_timestamp last_timestamp first_user_message file_hash synced_at"
        )
        numbers = "duration_seconds user_message_count assistant_message_count"
        numbers += " tool_call_count error_count total_input_tokens total_output_tokens"
        columns = [f"{name} TEXT DEFAULT ''" for name in texts.split()]
        columns += [f"{name} INTEGER DEFAULT 0" for name in numbers.split()]
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, "
            f"{', '.join(columns)}, is_private INTEGER DEFAULT 0)"
        )
        conn.executemany(
            "INSERT INTO sessions (session_id, source, username, is_private) "
            "VALUES (?, 'codex', 'alice', ?)",
            [("one", 1), ("two", 0)],
        )
    conn.close()
    db.init_db(sessions.db)

    def levels():
        with db.get_db(sessions.db) as conn:
            return dict(conn.execute("SELECT session_id, visibility FROM sessions"))

    assert levels() == {"one": "private", "two": "unlisted"}
    with (
        db.get_db(sessions.db) as conn,
        mock.patch.object(sync, "reconcile_session_storage"),  # Their files are gone.
    ):
        db.recompute_session_visibility(conn, shared_dir=sessions.shared)
    assert levels() == {"one": "private", "two": "unlisted"}


@pytest.mark.parametrize("kind", KINDS)
def test_a_move_takes_what_the_index_describes(sessions, kind):
    folder, _ = folders(kind)
    sessions.write(kind, folder, "hello")
    sessions.sync()
    stored = sessions.row()
    text = Path(stored["shared_path"]).read_bytes()

    def same(row) -> None:
        kept = ("file_size", "file_hash")
        assert [row[key] for key in kept] == [stored[key] for key in kept]
        assert Path(row["shared_path"]).read_bytes() == text
        assert row["source_path"] == stored["source_path"]

    # The file goes on. Only the next sync takes its new line.
    path = sessions.write(kind, folder, "hello", "more")
    for level in ("private", "unlisted"):
        sessions.by_hand(level)
        same(sessions.row())
    rule = sessions.rule("one.jsonl")
    sessions.apply_rules(include_manual=True)
    same(sessions.row())
    sessions.delete_rule(rule)
    sessions.apply_rules(include_private=True)
    same(sessions.row())

    sessions.sync()
    row = sessions.row()
    assert row["file_size"] == path.stat().st_size
    assert Path(row["shared_path"]).read_bytes() == path.read_bytes()


def test_a_released_copy_gets_the_name_that_its_file_has_now(sessions):
    path = sessions.write("claude", "a", "hello", name="old", session="one")
    sessions.sync()
    sessions.by_hand("private")
    path.unlink()
    sessions.write("claude", "a", "hello", "more", name="new", session="one")
    sessions.sync()
    # The first name is free again, and another agent takes it.
    sessions.write("claude", "a", "other", name="old", session="two")
    sessions.sync()

    with db.get_db(sessions.db) as conn:
        db.set_session_visibility(
            conn, "agent-one", "unlisted", shared_dir=sessions.shared
        )
    with db.get_db(sessions.db) as conn:
        rows = conn.execute("SELECT * FROM sessions ORDER BY session_id").fetchall()
    copies = [Path(row["shared_path"]) for row in rows]
    assert [copy.name for copy in copies] == ["new.jsonl", "old.jsonl"]
    for row, copy in zip(rows, copies, strict=True):
        assert copy.read_bytes() == Path(row["source_path"]).read_bytes()


@pytest.mark.parametrize("kind", KINDS)
def test_a_marker_holds_until_the_owner_decides(sessions, kind):
    folder, _ = folders(kind)
    sessions.write(kind, folder, "hello")
    sessions.sync()
    sessions.write(kind, folder, MARKER)
    sessions.sync()
    before = why(sessions.row())
    assert before[:2] == ("private", "marker")

    sessions.write(kind, folder, "hello", "more")
    sessions.sync()
    row = sessions.row()
    assert why(row) == before and row["user_message_count"] == 2
    rule = sessions.rule("one.jsonl", "unlisted")
    sessions.apply_rules(include_private=True, include_manual=True)
    sessions.delete_rule(rule)
    assert why(sessions.row()) == before

    sessions.by_hand("unlisted")
    sessions.write(kind, folder, "hello", "more", "and more")
    sessions.sync()
    row = sessions.row()
    assert why(row)[:2] == ("unlisted", "manual") and row["user_message_count"] == 3


@pytest.mark.parametrize("kind", KINDS)
def test_a_session_that_a_marker_kept_out_comes_in_private(sessions, kind):
    folder, _ = folders(kind)
    sessions.write(kind, folder, MARKER)
    sessions.sync()
    assert sessions.rows() == 0
    for said in (["hello"], ["hello", "more"]):
        sessions.write(kind, folder, *said)
        sessions.sync()
        assert why(sessions.row())[:2] == ("private", "marker")


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("marked", [0, 1])
@pytest.mark.parametrize("kind", ["claude", "claude, other name", "codex"])
def test_a_marker_in_either_file_counts(sessions, kind, marked, together):
    kind, _, other = kind.partition(", ")
    names = ("one", "two") if other else ("one", "one")
    places = list(zip(folders(kind), names, strict=True))
    if other:
        places = [(places[0][0], name) for name in names]
    (folder, name), (plain, plain_name) = places[marked], places[1 - marked]

    sessions.write(kind, plain, "hello", name=plain_name)
    if not together:
        sessions.sync()
        assert sessions.row()["visibility"] == "unlisted"
    path = sessions.write(kind, folder, MARKER, name=name)
    for _ in range(2):
        sessions.sync()
        assert sessions.rows() == 0 or sessions.row()["visibility"] == "private"

    path.unlink()
    sessions.write(kind, plain, "hello", "more", name=plain_name)
    sessions.sync()
    assert why(sessions.row())[:2] == ("private", "marker")


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_the_owner_decides_after_a_marker_in_another_file(sessions, kind):
    folder, second = folders(kind)
    name = "one" if kind == "codex" else "two"
    sessions.write(kind, folder, "hello")
    sessions.sync()
    sessions.write(kind, folder if kind == "claude" else second, MARKER, name=name)
    sessions.sync()
    assert sessions.row()["visibility"] == "private"
    sessions.by_hand("unlisted")
    for _ in range(2):
        sessions.sync()
        assert why(sessions.row())[:2] == ("unlisted", "manual")


@pytest.mark.parametrize("marked", ["same file", "other file"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_marker_counts_again_when_its_file_changes(sessions, kind, marked):
    folder, second = folders(kind)
    place, name = folder, "one"
    if marked == "other file":
        place, name = (folder, "a") if kind == "claude" else (second, "one")
    sessions.write(kind, folder, "hello")
    sessions.sync()
    sessions.write(kind, place, MARKER, name=name)
    sessions.sync()
    assert sessions.row()["visibility"] == "private"
    sessions.by_hand("unlisted")
    if marked == "same file":  # The marker goes, and another one comes.
        sessions.write(kind, folder, "hello", "more")
        sessions.sync()
        assert sessions.row()["visibility"] == "unlisted"
    sessions.write(kind, place, "# ccshare:private", "more", name=name)
    sessions.sync()
    assert why(sessions.row())[:2] == ("private", "marker")


def test_an_old_marker_does_not_hold_up_the_session(sessions):
    """The owner decided after it, so the session goes on as any other."""
    sessions.write("claude", "a", "hello", name="z")
    sessions.sync()
    sessions.write("claude", "a", MARKER, name="a")
    sessions.sync()
    sessions.by_hand("unlisted")
    sessions.write("claude", "a", "hello", "more", name="z")
    sessions.sync()
    row = sessions.row()
    assert why(row)[:2] == ("unlisted", "manual") and row["user_message_count"] == 2
    sessions.write("claude", "a", MARKER, "hello", "more", name="z")
    sessions.sync()
    assert sessions.row()["visibility"] == "private"


@pytest.mark.parametrize("kind", KINDS)
def test_all_files_are_asked_before_one_is_copied(sessions, kind):
    first, second = folders(kind)
    sessions.write(kind, first, "hello")
    sessions.write(kind, second, MARKER)
    with mock.patch.object(sync, "_prepare_shared_storage") as shared:
        sessions.sync()
    assert not shared.called


@pytest.mark.parametrize("kind", KINDS)
def test_a_failed_move_does_not_lose_the_marker(sessions, kind):
    folder, second = folders(kind)
    sessions.write(kind, folder, "hello")
    sessions.sync()
    copy = Path(sessions.row()["shared_path"])
    place, name = (folder, "a") if kind == "claude" else (second, "one")
    marked = sessions.write(kind, place, MARKER, name=name)
    failing = mock.Mock(side_effect=PermissionError)
    with mock.patch.object(sync, "_prepare_private_storage", failing):
        sessions.sync()
    assert failing.called and copy.exists()
    with db.get_db(sessions.db) as conn:
        assert conn.execute("SELECT visibility FROM sessions").fetchone()[0] == (
            "private"
        )
    marked.unlink()
    sessions.sync()
    assert why(sessions.row())[:2] == ("private", "marker")
    assert not copy.exists()


def test_a_marker_counts_when_the_disk_is_full(sessions):
    sessions.write("codex", "sessions", "hello")
    sessions.sync()
    sessions.write("codex", "archived_sessions", MARKER)
    sessions.write("codex", "sessions", "other", name="zero")
    full = mock.Mock(side_effect=sync._CopyDeferred("full"))
    with mock.patch.object(sync, "_sync_shared_copy", full):
        sessions.sync()
    assert full.called and sessions.row()["visibility"] == "private"
