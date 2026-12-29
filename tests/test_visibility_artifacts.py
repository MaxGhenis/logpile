import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from logpile import diskguard, sync
from logpile.cli import cli
from logpile.db import (
    create_visibility_rule,
    ensure_user,
    get_db,
    init_db,
    set_session_visibility,
    update_user,
)
from logpile.local_rules import Gate, LocalRules
from logpile.parsers import render_claudecode_transcript
from logpile.publish import open_verified_public_artifact
from logpile.sync import StorageSafetyError, sync_sessions
from logpile.web.app import create_app


def _write_session(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "timestamp": "2026-07-11T12:00:00Z",
            "type": "user",
            "cwd": "/tmp/demo",
            "message": {"content": body},
        },
        {
            "timestamp": "2026-07-11T12:00:01Z",
            "type": "assistant",
            "message": {
                "id": "msg-1",
                "model": "claude-test",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [{"type": "text", "text": "done"}],
            },
        },
    ]
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )


def _stored_files(shared: Path) -> dict[Path, bytes]:
    roots = (shared, shared.with_name(".shared-private"))
    paths = [path for root in roots for path in root.rglob("*")]
    return {path: path.read_bytes() for path in paths if path.is_file()}


def _connect(path: Path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


class VisibilityArtifactTests(unittest.TestCase):
    def _paths(self, root: Path) -> tuple[Path, Path, Path, Path]:
        home = root / "home"
        shared = root / "shared"
        db_path = root / "logpile.db"
        source = home / ".claude" / "projects" / "-Users-alice-demo" / "session-1.jsonl"
        return home, shared, db_path, source

    def _sync_private(self, root: Path, body: str = "Clean publish candidate."):
        home, shared, db_path, source = self._paths(root)
        init_db(db_path)
        with _connect(db_path) as conn:
            ensure_user(conn, "alice", display_name="Alice")
            update_user(conn, "alice", default_session_visibility="private")
        _write_session(source, body)
        sync_sessions(shared, db_path, "alice", "machine-1", home)
        return home, shared, db_path, source

    def _approve_public(self, db_path: Path, shared: Path):
        result = CliRunner().invoke(
            cli,
            [
                "publish",
                "approve",
                "session-1",
                "--db",
                str(db_path),
                "--shared",
                str(shared),
                "--visibility",
                "public",
            ],
        )
        self.assertEqual(result.exit_code, 0, result.output)
        return result

    def test_a_half_made_copy_has_a_name_that_reclone_clears(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "session.jsonl"
            stop = mock.Mock(side_effect=OSError)
            patch = mock.patch.object(sync, "_secure_copy_file", stop)
            with patch, self.assertRaises(OSError):
                sync.PrivateStorageTransition(copy).install(copy, None)
            name = sync.STAGING_NAME_PATTERN.match(stop.call_args.args[1].name)
            self.assertEqual(name and name["name"], copy.name)

    def test_a_sync_clears_the_shared_copy_that_a_killed_one_left(self) -> None:
        """However a session left the shared copy, the next sync clears it."""
        sync_again = "sync.sync_sessions(shared, db_path, 'alice', 'machine-1', home)"
        ways = {
            "marker": sync_again,
            "rule": sync_again,
            "by hand": "with get_db(db_path) as conn: set_session_visibility("
            "conn, 'session-1', 'private', shared_dir=shared)",
            "moved": sync_again,
            "moved, longer": sync_again,
            "marker, moved": sync_again,
            "marker, other name": sync_again,
            "marker, longer": sync_again,
            "marker, hidden": sync_again,
        }
        for way, change in ways.items():
            with self.subTest(way), tempfile.TemporaryDirectory() as td:
                home, shared, db_path, source = self._paths(Path(td))
                _write_session(source, "text of the session")
                if "name" in way:
                    # The index knows an agent's session by the id in its file.
                    source = source.rename(source.with_name("agent-one.jsonl"))
                    text = source.read_text()
                    source.write_text(text.replace("{", '{"agentId": "one", ', 1))
                sync_sessions(shared, db_path, "alice", "machine-1", home)
                with get_db(db_path) as conn:
                    [copy] = conn.execute("SELECT shared_path FROM sessions").fetchone()
                    if way == "rule":
                        create_visibility_rule(
                            conn,
                            "alice",
                            field="project",
                            match_mode="contains",
                            pattern="demo",
                            visibility="private",
                        )
                left, before = Path(copy), Path(copy).read_bytes()
                if "moved" in way:
                    moved = source.parent.with_name("-Users-alice-other") / source.name
                    moved.parent.mkdir()
                    source = source.rename(moved)
                if "name" in way:
                    source = source.rename(source.with_name("other.jsonl"))
                if way != "by hand":
                    word = "# logpile:private" if way.startswith("marker") else "more"
                    record = {"type": "user", "message": {"content": word}}
                    with source.open("a") as transcript:
                        transcript.write(json.dumps(record) + "\n")
                # The process ends between the index's commit and the clearing.
                script = f"""import os
from pathlib import Path
from logpile import sync
from logpile.db import get_db, set_session_visibility
home, shared, db_path = map(Path, {[str(home), str(shared), str(db_path)]})
sync.PrivateStorageTransition.commit = lambda self: self.retire and os._exit(9)
{change}
"""
                killed = subprocess.run([sys.executable, "-c", script], check=False)
                self.assertEqual(killed.returncode, 9)
                self.assertEqual(left.read_bytes(), before)
                with _connect(db_path) as conn:
                    [copy] = conn.execute("SELECT shared_path FROM sessions").fetchone()
                in_force = Path(copy).read_bytes()
                self.assertNotEqual(Path(copy), left)
                if way.endswith("longer"):
                    left.write_bytes(in_force + b"only here\n")
                if way.endswith("hidden"):
                    listed = hashlib.sha256(b"session-1").hexdigest()
                    Path(f"{db_path}.hidden").write_text(f"{listed}\n")

                stopped = _stored_files(shared)
                sync_sessions(shared, db_path, "alice", "machine-1", home)
                after = _stored_files(shared)
                self.assertEqual(after.pop(Path(copy)), in_force)
                if way in ("moved, longer", "marker, hidden"):
                    # Not this session's copy yet, or not to be opened: it stays.
                    self.assertEqual(after, {left: stopped[left]})
                elif way == "marker, longer":
                    [(aside, kept)] = after.items()
                    self.assertFalse(aside.is_relative_to(shared))
                    self.assertEqual(kept, in_force + b"only here\n")
                else:
                    self.assertEqual(after, {})
                settled = _stored_files(shared)
                sync_sessions(shared, db_path, "alice", "machine-1", home)
                self.assertEqual(_stored_files(shared), settled)

    def test_invalid_visibility_rejects_closed_and_public_requires_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)

            with (
                _connect(db_path) as conn,
                self.assertRaisesRegex(ValueError, "Unsupported visibility"),
            ):
                update_user(conn, "alice", default_session_visibility="typo-public")

            result = CliRunner().invoke(
                cli,
                [
                    "visibility",
                    "session-1",
                    "public",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                ],
            )
            self.assertEqual(result.exit_code, 1)
            self.assertIn("successful review", result.output)
            with _connect(db_path) as conn:
                row = conn.execute(
                    "SELECT visibility FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()
                self.assertEqual(row["visibility"], "private")

    def test_migration_repairs_invalid_stored_visibility_through_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, _shared, db_path, _source = self._sync_private(root)
            with _connect(db_path) as conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET visibility = 'typo-public', is_private = 0
                    WHERE session_id = 'session-1'
                    """
                )

            init_db(db_path)
            with _connect(db_path) as conn:
                row = conn.execute(
                    "SELECT visibility, is_private FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()
                transition = conn.execute(
                    """
                    SELECT from_visibility, to_visibility, transition_source
                    FROM visibility_transitions
                    WHERE session_id = 'session-1'
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()
            self.assertEqual(tuple(row), ("private", 1))
            self.assertEqual(
                tuple(transition),
                ("typo-public", "private", "migration"),
            )

    def test_private_to_unlisted_warns_and_is_audited(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            result = CliRunner().invoke(
                cli,
                [
                    "visibility",
                    "session-1",
                    "unlisted",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                ],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("local/link artifacts", result.output)
            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT from_visibility, to_visibility, warning
                    FROM visibility_transitions
                    WHERE session_id = 'session-1'
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()
            self.assertEqual(
                (row["from_visibility"], row["to_visibility"]), ("private", "unlisted")
            )
            self.assertIn("not served in public mode", row["warning"])

    def test_unlisted_approval_cannot_be_reused_as_public_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(
                root,
                body="Contact reviewer@example.com before release.",
            )
            runner = CliRunner()
            unlisted = runner.invoke(
                cli,
                [
                    "publish",
                    "approve",
                    "session-1",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                ],
            )
            self.assertEqual(unlisted.exit_code, 0, unlisted.output)

            promotion = runner.invoke(
                cli,
                [
                    "visibility",
                    "session-1",
                    "public",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                ],
            )
            self.assertEqual(promotion.exit_code, 1)
            self.assertIn("successful review", promotion.output)

            forced = runner.invoke(
                cli,
                [
                    "publish",
                    "approve",
                    "session-1",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                    "--visibility",
                    "public",
                    "--force",
                ],
            )
            self.assertEqual(forced.exit_code, 0, forced.output)
            with _connect(db_path) as conn:
                reviews = conn.execute(
                    """
                    SELECT approved_visibility, forced
                    FROM publication_reviews
                    WHERE session_id = 'session-1'
                    ORDER BY id
                    """
                ).fetchall()
                visibility = conn.execute(
                    "SELECT visibility FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()[0]
            self.assertEqual(
                [(row["approved_visibility"], row["forced"]) for row in reviews],
                [("unlisted", 0), ("public", 1)],
            )
            self.assertEqual(visibility, "public")

    def test_appended_marker_moves_the_stored_copy_at_the_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, source = self._paths(Path(td))
            _write_session(source, "initial")
            sync_sessions(shared, db, "alice", "machine", home)
            result = CliRunner().invoke(
                cli,
                [
                    "publish",
                    "approve",
                    source.stem,
                    "--db",
                    str(db),
                    "--shared",
                    str(shared),
                    "--visibility",
                    "public",
                    "--force",
                ],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            old = source.read_bytes()
            copy = next(shared.rglob(source.name))
            inode = copy.stat().st_ino
            source.write_bytes(old + old.replace(b"initial", b"logpile:private"))
            usage = namedtuple("usage", "total used free")(20_000, 0, 20_000)
            with (
                mock.patch.object(sync, "list_local_snapshots", return_value=()),
                mock.patch.object(
                    sync, "_clone_to_temporary_sibling", return_value=None
                ),
                mock.patch.object(sync.shutil, "disk_usage", return_value=usage),
            ):
                sync_sessions(
                    shared,
                    db,
                    "alice",
                    "machine",
                    home,
                    limits=sync.SyncLimits(
                        disk=diskguard.DiskGuardPolicy(min_free_bytes=19_800)
                    ),
                )
            with _connect(db) as conn:
                visibility, path, size = conn.execute(
                    "SELECT visibility, shared_path, file_size FROM sessions"
                ).fetchone()
            self.assertEqual(visibility, "private")
            self.assertEqual(size, len(old))
            self.assertFalse(copy.exists())
            self.assertEqual(Path(path).stat().st_ino, inode)
            self.assertEqual(Path(path).read_bytes(), old)
            sync_sessions(shared, db, "alice", "machine", home)
            self.assertEqual(Path(path).read_bytes(), source.read_bytes())

    def test_private_change_during_a_refusal_stays_private(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, source = self._sync_private(Path(td))
            self._approve_public(db, shared)
            source.write_text("{}\n")
            restrict = sync._restrict_kept_session

            def privatize_first(conn, row, *args):
                self.assertEqual(row["visibility"], "public")
                with get_db(db) as other, self.assertWarns(RuntimeWarning):
                    set_session_visibility(
                        other, source.stem, "private", shared_dir=shared
                    )
                restrict(conn, row, *args)

            with mock.patch.object(sync, "_restrict_kept_session", privatize_first):
                sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                (visibility,) = conn.execute(
                    "SELECT visibility FROM sessions"
                ).fetchone()
            self.assertEqual(visibility, "private")

    def test_agent_cannot_take_another_destination_or_a_live_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, base = self._paths(Path(td))

            def agent(parent, name, key):
                path = base.parent / parent / "subagents" / name
                _write_session(path, key)
                records = [json.loads(line) for line in path.read_text().splitlines()]
                records[0]["agentId"] = key
                path.write_text("".join(json.dumps(r) + "\n" for r in records))
                return path

            first = agent("p1", "review.jsonl", "first")
            live = agent("p1", "live.jsonl", "live")
            sync_sessions(shared, db, "alice", "machine", home)
            original = first.read_bytes()
            first.unlink()
            agent("p2", "review.jsonl", "other-longer")
            duplicate = agent("p2", "second.jsonl", "live")
            duplicate.write_bytes(live.read_bytes().replace(b"done", b"else") * 2)
            with _connect(db) as conn:
                conn.execute(
                    "UPDATE sessions SET token_version=0 WHERE session_id='agent-first'"
                )
                query = (
                    "SELECT session_id, source_path, shared_path, file_hash, "
                    "first_user_message FROM sessions ORDER BY session_id"
                )
                before = conn.execute(query).fetchall()
            sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                self.assertEqual(conn.execute(query).fetchall(), before)
                # The first agent's own copy still serves its backfill.
                self.assertFalse(
                    conn.execute(
                        "SELECT 1 FROM sessions WHERE token_version = 0"
                    ).fetchone()
                )
            self.assertEqual(next(shared.rglob(first.name)).read_bytes(), original)
            self.assertFalse(list(shared.rglob(duplicate.name)))

    def test_agent_moves_and_markers_use_the_internal_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, source = self._paths(Path(td))
            source = source.parent / "parent/subagents/review.jsonl"
            _write_session(source, "initial")
            records = [json.loads(line) for line in source.read_text().splitlines()]
            records[0]["agentId"] = "a"
            original = "".join(json.dumps(r) + "\n" for r in records)
            source.write_text(original)
            sync_sessions(shared, db, "alice", "machine", home)
            moved = source.rename(source.with_name("first.jsonl"))
            moved.write_text(original + original.replace("initial", "append"))
            second = moved.with_name("second.jsonl")
            second.write_text(original + original.replace("initial", "unrelated"))
            sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                (row,) = conn.execute("SELECT * FROM sessions")
                self.assertEqual(row["session_id"], "agent-a")
                self.assertEqual(
                    Path(row["shared_path"]).read_bytes(), moved.read_bytes()
                )
                self.assertEqual(row["source_path"], str(moved))
            second.unlink()
            result = CliRunner().invoke(
                cli,
                [
                    "publish",
                    "approve",
                    "agent-a",
                    "--db",
                    str(db),
                    "--shared",
                    str(shared),
                    "--visibility",
                    "public",
                    "--force",
                ],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            kept = moved.read_bytes()
            _write_session(moved, "logpile:private")
            with (
                mock.patch.object(
                    sync, "_clone_to_temporary_sibling", return_value=None
                ),
                mock.patch.object(
                    sync.shutil, "copyfileobj", side_effect=AssertionError("copied")
                ),
            ):
                sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                (row,) = conn.execute("SELECT visibility, shared_path FROM sessions")
                self.assertEqual(row["visibility"], "private")
                self.assertEqual(Path(row["shared_path"]).read_bytes(), kept)

    def test_marker_in_another_file_counts_for_its_agent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, base = self._paths(Path(td))
            source = base.parent / "root/subagents/agent-a.jsonl"
            _write_session(source, "initial")
            sync_sessions(shared, db, "alice", "machine", home)
            kept = source.read_bytes()
            source.unlink()
            other = source.with_name("review.jsonl")
            _write_session(other, "logpile:private")
            sync_sessions(shared, db, "alice", "machine", home)
            # Only what is appended after the marker names the agent.
            with other.open("a") as handle:
                handle.write(json.dumps({"type": "user", "agentId": "a"}) + "\n")
            sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                (row,) = conn.execute("SELECT * FROM sessions")
            self.assertEqual(
                (row["session_id"], row["visibility"]), ("agent-a", "private")
            )
            self.assertEqual(Path(row["shared_path"]).read_bytes(), kept)

    def test_second_file_takes_over_from_one_that_no_longer_extends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, base = self._paths(Path(td))
            own = base.parent / "root/subagents/agent-a.jsonl"
            _write_session(own, "initial")
            text = own.read_text().replace("{", '{"agentId": "a", ', 1)
            other = own.with_name("second.jsonl")
            own.write_text(text)
            other.write_text(text)
            sync_sessions(shared, db, "alice", "machine", home)
            own.write_text(text.replace("initial", "changed") * 2)
            other.write_text(text * 2)
            for _ in range(2):
                sync_sessions(shared, db, "alice", "machine", home)
                with _connect(db) as conn:
                    (row,) = conn.execute("SELECT * FROM sessions")
                self.assertEqual(row["source_path"], str(other))
                self.assertEqual(Path(row["shared_path"]).read_text(), text * 2)

    def test_files_of_agents_are_told_apart_by_the_id_inside(self) -> None:
        def text(parts: str) -> str:
            """A letter names the agent from there on, a digit is a message."""
            lines, key = [], {}
            for part in parts:
                if part.isdigit():
                    message = {"id": part, "model": "claude-test", "content": []}
                    message["usage"] = {"input_tokens": 1, "output_tokens": 1}
                    record = {"type": "assistant", "message": message, **key}
                    lines.append(json.dumps(record) + "\n")
                else:
                    key = {"agentId": part, "isSidechain": True}
            return "".join(lines)

        # The files that each sync finds changed, and what is stored after it.
        cases = {
            "a newer file of the same name conflicts": [
                ({"p1/first": "a0"}, ["a0"]),
                ({"p1/first": "a01", "p2/first": "a5"}, ["a01"]),
                ({"p1/first": "a012"}, ["a012"]),
            ],
            "two agents have files of the same name": [
                ({"p1/same": "a0"}, ["a0"]),
                ({"p1/same": "", "p2/same": "b34"}, ["a0", "b34"]),
                ({"p1/same": "a01", "p2/same": "b345"}, ["a01", "b345"]),
            ],
            "a file by the agent's own name comes later": [
                ({"p1/second": "a0"}, ["a0"]),
                ({"p1/second": "a01", "p1/agent-a": "a02"}, ["a01"]),
                ({"p1/second": "a013"}, ["a013"]),
            ],
            "two files are identical": [
                ({"p1/first": "a0", "p1/second": "a0"}, ["a0"]),
                ({"p1/first": "a01"}, ["a01"]),
                ({}, ["a01"]),
            ],
            "only the other file goes on": [
                ({"p1/agent-a": "a0"}, ["a0"]),
                ({"p1/second": "a01"}, ["a01"]),
                ({"p1/second": "a012"}, ["a012"]),
            ],
            "the file in force changes": [
                ({"p1/agent-a": "a0"}, ["a0"]),
                ({"p1/agent-a": "a5", "p1/second": "a01"}, ["a01"]),
            ],
            "the newer of two files of one name goes on": [
                ({"p1/agent-a": "a0"}, ["a0"]),
                ({"p1/agent-a": "a01", "p2/agent-a": "a023"}, ["a023"]),
                ({"p1/agent-a": "a014"}, ["a023"]),
            ],
            "a later line is the first to name the agent": [
                ({"p1/root/subagents/task": "0"}, ["0"]),
                ({"p1/root/subagents/task": "0a1"}, ["0a1"]),
                ({"p1/root/subagents/task": "0a12"}, ["0a12"]),
            ],
        }
        for name, syncs in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as td:
                home, shared, db, base = self._paths(Path(td))
                for later, (files, stored) in enumerate(syncs):
                    # The last one is the newest, however fast they are written.
                    for order, (file, parts) in enumerate(files.items()):
                        path = base.parent.parent / f"{file}.jsonl"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(text(parts))
                        os.utime(path, (1000 * later + order,) * 2)
                        if not parts:
                            path.unlink()
                    messages = io.StringIO()
                    with contextlib.redirect_stderr(messages):
                        sync_sessions(shared, db, "alice", "machine", home)
                    self.assertNotIn("Kept stored", messages.getvalue())
                    again = sync_sessions(shared, db, "alice", "machine", home)
                    self.assertEqual(again.updated, 0)
                    with _connect(db) as conn:
                        rows = conn.execute(
                            "SELECT shared_path, total_output_tokens FROM sessions "
                            "ORDER BY session_id"
                        ).fetchall()
                    self.assertEqual(
                        [(Path(copy).read_text(), tokens) for copy, tokens in rows],
                        [(text(s), sum(map(str.isdigit, s))) for s in stored],
                    )

    def test_the_same_name_in_another_case_is_the_same_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, source = self._paths(Path(td))
            source = source.with_name("AGENT-A.jsonl")
            _write_session(source, "text")
            source.write_text(source.read_text().replace("{", '{"agentId": "a", ', 1))
            if not source.parent.with_name(source.parent.name.upper()).exists():
                self.skipTest("this volume tells upper case from lower case")

            def stored() -> tuple[Path, list[Path]]:
                sync_sessions(shared, db, "alice", "machine", home)
                with _connect(db) as conn:
                    [copy] = conn.execute("SELECT shared_path FROM sessions").fetchone()
                return Path(copy), list(_stored_files(shared))

            before = stored()[0]
            # The project's folder gets another spelling, and the session grows.
            folder = source.parent.rename(source.parent.with_name("-Users-alice-DEMO"))
            source = folder / source.name
            source.write_text(source.read_text() * 2)
            copy, files = stored()
            self.assertNotEqual(copy, before)
            self.assertEqual(copy.read_text(), source.read_text())
            self.assertEqual(len(files), 1)
            # So does the copy, and it is all that is left of the session.
            copy.rename(copy.with_name("agent-a.jsonl"))
            text = source.read_text()
            source.unlink()
            self.assertEqual(stored()[0].read_text(), text)

    def test_no_other_file_of_a_marked_agent_is_taken(self) -> None:
        for kept in ("", "initial"):
            with self.subTest(kept=kept), tempfile.TemporaryDirectory() as td:
                home, shared, db, base = self._paths(Path(td))
                source = base.parent / "root/subagents/agent-a.jsonl"
                _write_session(source, "initial")
                text = source.read_text().replace("{", '{"agentId": "a", ', 1)
                source.write_text(text)
                sync_sessions(shared, db, "alice", "machine", home)
                source.unlink()
                # The marked file extends the stored copy, or has other text.
                marker = text.replace("initial", "logpile:private")
                source.with_name("b.jsonl").write_text(
                    text + marker if kept else marker
                )
                source.with_name("c.jsonl").write_text(text + text)
                sync_sessions(shared, db, "alice", "machine", home)
                with _connect(db) as conn:
                    (row,) = conn.execute("SELECT * FROM sessions")
                self.assertEqual(row["visibility"], "private")
                self.assertEqual(
                    Path(row["shared_path"]).read_text(),
                    text + marker if kept else text,
                )

    def test_second_file_of_an_agent_does_not_block_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, base = self._paths(Path(td))
            own = base.parent / "root/subagents/agent-a.jsonl"
            _write_session(own, "initial")
            text = own.read_text().replace("{", '{"agentId": "a", ', 1)
            own.write_text(text)
            own.with_name("a-second.jsonl").write_text(text)
            sync_sessions(shared, db, "alice", "machine", home)
            own.write_text(text * 2)
            sync_sessions(shared, db, "alice", "machine", home)
            with _connect(db) as conn:
                (copy,) = conn.execute("SELECT shared_path FROM sessions").fetchone()
            self.assertEqual(Path(copy).read_text(), text * 2)

    def test_closed_reviewed_artifact_is_not_opened_by_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db, _ = self._sync_private(root)
            result = CliRunner().invoke(
                cli,
                [
                    "publish",
                    "approve",
                    "session-1",
                    "--db",
                    str(db),
                    "--shared",
                    str(shared),
                    "--visibility",
                    "public",
                    "--force",
                ],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            with _connect(db) as conn:
                artifact = conn.execute(
                    "SELECT reviewed_artifact_path FROM sessions"
                ).fetchone()[0]
                conn.execute("UPDATE session_search_state SET last_error = 'retry'")
            rules = root / "rules.py"
            rules.write_text(
                f"def closed(paths):\n    return set(paths) & {{{artifact!r}}}\n"
            )
            (home / ".logpile-rules").write_text(str(rules))
            with (
                mock.patch(
                    "logpile.local_rules.folders_named",
                    side_effect=AssertionError("read"),
                ),
                mock.patch(
                    "logpile.publish.open_verified_public_artifact",
                    side_effect=AssertionError("read"),
                ),
            ):
                sync_sessions(shared, db, "alice", "machine", home)

    def test_approval_persists_hash_artifact_and_cleans_staging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            self._approve_public(db_path, shared)

            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT visibility, reviewed_sha256, reviewed_artifact_path,
                           publication_review_id, publication_state, file_hash
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
                review = conn.execute(
                    "SELECT * FROM publication_reviews WHERE id = ?",
                    (row["publication_review_id"],),
                ).fetchone()
            artifact = Path(row["reviewed_artifact_path"])
            self.assertEqual(row["visibility"], "public")
            self.assertEqual(row["publication_state"], "reviewed")
            self.assertEqual(len(row["reviewed_sha256"]), 64)
            self.assertEqual(row["reviewed_sha256"], row["file_hash"])
            self.assertEqual(review["successful"], 1)
            self.assertTrue(artifact.is_relative_to(shared / ".published"))
            self.assertTrue(artifact.is_file())
            self.assertFalse(artifact.is_symlink())
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list((shared / ".review-staging").iterdir()), [])

    def test_source_drift_revokes_public_and_never_exposes_new_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._sync_private(root)
            self._approve_public(db_path, shared)
            with _connect(db_path) as conn:
                reviewed_path = Path(
                    conn.execute(
                        "SELECT reviewed_artifact_path FROM sessions WHERE session_id = 'session-1'"
                    ).fetchone()[0]
                )
            reviewed_bytes = reviewed_path.read_bytes()

            public_client = create_app(db_path, shared, public_mode=True).test_client()
            self.assertEqual(public_client.get("/sessions/session-1").status_code, 200)

            _write_session(source, "DRIFT-METADATA-SENTINEL")
            sync_sessions(shared, db_path, "alice", "machine-1", home)

            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT visibility, publication_state, reviewed_artifact_path,
                           visibility_reason
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
            self.assertEqual(row["visibility"], "unlisted")
            self.assertEqual(row["publication_state"], "source_drift")
            self.assertIn("revoked and requeued", row["visibility_reason"])
            self.assertEqual(
                Path(row["reviewed_artifact_path"]).read_bytes(), reviewed_bytes
            )
            response = (
                create_app(db_path, shared, public_mode=True)
                .test_client()
                .get("/sessions/session-1")
            )
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(b"DRIFT-METADATA-SENTINEL", response.data)

            self._approve_public(db_path, shared)
            with _connect(db_path) as conn:
                republished = conn.execute(
                    """
                    SELECT visibility, publication_state, reviewed_artifact_path
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
            self.assertEqual(republished["visibility"], "public")
            self.assertEqual(republished["publication_state"], "reviewed")
            # The stored copy is what gets published again, not the changed file.
            self.assertEqual(Path(republished["reviewed_artifact_path"]), reviewed_path)
            self.assertEqual(reviewed_path.read_bytes(), reviewed_bytes)
            response = (
                create_app(db_path, shared, public_mode=True)
                .test_client()
                .get("/sessions/session-1")
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"DRIFT-METADATA-SENTINEL", response.data)

    def test_rotated_only_parser_backfill_revokes_stale_public_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._sync_private(
                root,
                body="Canonical rotated transcript title.",
            )
            with _connect(db_path) as conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET first_user_message = 'STALE PARSER TITLE',
                        token_version = 0
                    WHERE session_id = 'session-1'
                    """
                )
            self._approve_public(db_path, shared)

            with _connect(db_path) as conn:
                before = conn.execute(
                    """
                    SELECT reviewed_artifact_path, reviewed_metadata_sha256
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
            reviewed_path = Path(before["reviewed_artifact_path"])
            reviewed_bytes = reviewed_path.read_bytes()
            source.unlink()

            result = sync_sessions(shared, db_path, "alice", "machine-1", home)

            self.assertEqual(result.updated, 1)
            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT visibility, publication_state, first_user_message,
                           publication_metadata_sha256,
                           reviewed_metadata_sha256, visibility_reason
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
            self.assertEqual(row["visibility"], "unlisted")
            self.assertEqual(row["publication_state"], "source_drift")
            self.assertEqual(
                row["first_user_message"],
                "Canonical rotated transcript title.",
            )
            self.assertNotEqual(
                row["publication_metadata_sha256"],
                row["reviewed_metadata_sha256"],
            )
            self.assertIn(
                "rotated transcript metadata drifted", row["visibility_reason"]
            )
            self.assertEqual(reviewed_path.read_bytes(), reviewed_bytes)
            response = (
                create_app(
                    db_path,
                    shared,
                    public_mode=True,
                )
                .test_client()
                .get("/sessions/session-1")
            )
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(b"STALE PARSER TITLE", response.data)

    def test_same_size_restored_mtime_public_rewrite_is_requeued(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._sync_private(
                root,
                body="Clean publish candidate.",
            )
            self._approve_public(db_path, shared)
            original_stat = source.stat()
            original = source.read_bytes()
            changed = original.replace(
                b"Clean publish candidate.",
                b"DRIFT publish candidate.",
            )
            self.assertEqual(len(changed), len(original))
            source.write_bytes(changed)
            os.utime(
                source,
                ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
            )

            sync_sessions(shared, db_path, "alice", "machine-1", home)
            with _connect(db_path) as conn:
                row = conn.execute(
                    "SELECT visibility, publication_state FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()
            self.assertEqual(row["visibility"], "unlisted")
            self.assertEqual(row["publication_state"], "source_drift")

    def test_same_transcript_metadata_drift_revokes_before_public_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            self._approve_public(db_path, shared)
            with _connect(db_path) as conn:
                original_hash = conn.execute(
                    "SELECT file_hash FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()[0]
                conn.execute(
                    """
                    UPDATE sessions
                    SET session_goal = 'UNREVIEWED METADATA SENTINEL'
                    WHERE session_id = 'session-1'
                    """
                )

            response = (
                create_app(
                    db_path,
                    shared,
                    public_mode=True,
                )
                .test_client()
                .get("/sessions/session-1")
            )
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(b"UNREVIEWED METADATA SENTINEL", response.data)
            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT visibility, publication_state, file_hash
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
            self.assertEqual(row["file_hash"], original_hash)
            self.assertEqual(row["visibility"], "unlisted")
            self.assertEqual(row["publication_state"], "source_drift")

    def test_profile_metadata_drift_revokes_sessions_and_hides_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            with _connect(db_path) as conn:
                update_user(
                    conn,
                    "alice",
                    bio="Reviewed operator biography",
                    avatar_url="https://example.invalid/reviewed-avatar.png",
                )
            self._approve_public(db_path, shared)
            client = create_app(db_path, shared, public_mode=True).test_client()
            self.assertEqual(client.get("/sessions/session-1").status_code, 200)
            self.assertEqual(client.get("/u/alice").status_code, 200)
            reviewed_profile = client.get("/api/users/alice")
            self.assertEqual(reviewed_profile.status_code, 200)
            self.assertEqual(
                reviewed_profile.get_json()["user"]["bio"],
                "Reviewed operator biography",
            )

            injected = "sk-proj-" + ("A" * 32)
            with _connect(db_path) as conn:
                update_user(
                    conn,
                    "alice",
                    display_name=injected,
                    bio=f"unreviewed profile credential {injected}",
                    avatar_url=f"https://alice:{injected}@example.invalid/avatar",
                )
                row = conn.execute(
                    """
                    SELECT visibility, publication_state,
                           publication_metadata_sha256,
                           reviewed_metadata_sha256, visibility_reason
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
                transition = conn.execute(
                    """
                    SELECT transition_source, from_visibility, to_visibility
                    FROM visibility_transitions
                    WHERE session_id = 'session-1'
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()

            self.assertEqual(row["visibility"], "unlisted")
            self.assertEqual(row["publication_state"], "source_drift")
            self.assertNotEqual(
                row["publication_metadata_sha256"],
                row["reviewed_metadata_sha256"],
            )
            self.assertIn("user metadata drifted", row["visibility_reason"])
            self.assertEqual(
                tuple(transition),
                ("drift", "public", "unlisted"),
            )
            response = client.get("/sessions/session-1")
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(injected.encode(), response.data)
            self.assertEqual(client.get("/u/alice").status_code, 404)
            self.assertEqual(client.get("/api/users/alice").status_code, 404)
            people_response = client.get("/u")
            users_response = client.get("/api/users")
            self.assertNotIn(injected.encode(), people_response.data)
            self.assertNotIn(injected.encode(), users_response.data)
            listed_users = users_response.get_json()
            self.assertFalse(
                any(user["username"] == "alice" for user in listed_users),
                listed_users,
            )

    def test_reviewed_profile_metadata_allows_flask_public_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            with _connect(db_path) as conn:
                update_user(
                    conn,
                    "alice",
                    bio="Reviewed operator biography.",
                    avatar_url="https://example.invalid/alice.png",
                )
            self._approve_public(db_path, shared)

            client = create_app(db_path, shared, public_mode=True).test_client()
            self.assertEqual(client.get("/sessions/session-1").status_code, 200)
            profile = client.get("/u/alice")
            self.assertEqual(profile.status_code, 200)
            self.assertIn(b"Reviewed operator biography.", profile.data)

    def test_public_reader_rejects_symlinked_shared_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, _source = self._sync_private(root)
            self._approve_public(db_path, shared)
            real_shared = root / "real-shared"
            shared.rename(real_shared)
            shared.symlink_to(real_shared, target_is_directory=True)

            response = (
                create_app(
                    db_path,
                    shared,
                    public_mode=True,
                )
                .test_client()
                .get("/sessions/session-1")
            )
            self.assertEqual(response.status_code, 404)

    def test_public_mode_rejects_corrupt_or_symlinked_reviewed_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, source = self._sync_private(root)
            self._approve_public(db_path, shared)
            with _connect(db_path) as conn:
                artifact = Path(
                    conn.execute(
                        "SELECT reviewed_artifact_path FROM sessions WHERE session_id = 'session-1'"
                    ).fetchone()[0]
                )

            artifact.write_bytes(b"corrupt")
            client = create_app(db_path, shared, public_mode=True).test_client()
            self.assertEqual(client.get("/sessions/session-1").status_code, 404)

            artifact.unlink()
            artifact.symlink_to(source)
            self.assertEqual(client.get("/sessions/session-1").status_code, 404)

    def test_verified_public_reader_stays_bound_to_open_artifact_fd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _home, shared, db_path, source = self._sync_private(
                root,
                body="ORIGINAL REVIEWED SENTINEL",
            )
            self._approve_public(db_path, shared)
            with _connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT s.*, COALESCE(u.display_name, u.username, s.username)
                        AS user_display_name
                    FROM sessions s
                    LEFT JOIN users u ON u.username = s.username
                    WHERE s.session_id = 'session-1'
                    """
                ).fetchone()
            artifact = Path(row["reviewed_artifact_path"])
            moved = artifact.with_suffix(".verified-open")

            with open_verified_public_artifact(
                row,
                shared_dir=shared,
            ) as artifact_stream:
                self.assertIsNotNone(artifact_stream)
                artifact.rename(moved)
                _write_session(source, "UNREVIEWED SWAP SENTINEL")
                artifact.symlink_to(source)
                turns = render_claudecode_transcript(artifact_stream)

            rendered = json.dumps(turns)
            self.assertIn("ORIGINAL REVIEWED SENTINEL", rendered)
            self.assertNotIn("UNREVIEWED SWAP SENTINEL", rendered)

    def test_copy_mismatch_persists_retry_without_advancing_source_metadata(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._sync_private(root)
            # Move into shared archival storage so the update exercises H1.
            result = CliRunner().invoke(
                cli,
                [
                    "visibility",
                    "session-1",
                    "unlisted",
                    "--db",
                    str(db_path),
                    "--shared",
                    str(shared),
                ],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            with _connect(db_path) as conn:
                before = conn.execute(
                    "SELECT file_hash, file_mtime FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()

            revision = source.read_bytes()
            _write_session(source, "new revision")
            source.write_bytes(revision + source.read_bytes())

            def corrupt_copy(_src, dst, **_kwargs):
                Path(dst).write_bytes(b"corrupt archival copy")
                os.chmod(dst, 0o600)

            with mock.patch("logpile.sync._secure_copy_file", side_effect=corrupt_copy):
                sync_sessions(shared, db_path, "alice", "machine-1", home)

            with _connect(db_path) as conn:
                after = conn.execute(
                    "SELECT file_hash, file_mtime FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()
                retry = conn.execute(
                    "SELECT * FROM sync_copy_retries WHERE session_id = 'session-1'"
                ).fetchone()
            self.assertEqual(after["file_hash"], before["file_hash"])
            self.assertEqual(after["file_mtime"], before["file_mtime"])
            self.assertIsNotNone(retry)
            self.assertIn("hash mismatch", retry["last_error"])

            sync_sessions(shared, db_path, "alice", "machine-1", home)
            with _connect(db_path) as conn:
                final_hash = conn.execute(
                    "SELECT file_hash FROM sessions WHERE session_id = 'session-1'"
                ).fetchone()[0]
                retry_count = conn.execute(
                    "SELECT COUNT(*) FROM sync_copy_retries"
                ).fetchone()[0]
            self.assertNotEqual(final_hash, before["file_hash"])
            self.assertEqual(retry_count, 0)

    def test_legacy_private_row_without_archive_is_planned_and_healed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._sync_private(root)
            with _connect(db_path) as conn:
                archive = Path(
                    conn.execute(
                        "SELECT shared_path FROM sessions WHERE session_id = 'session-1'"
                    ).fetchone()[0]
                )
                archive.unlink()
                conn.execute(
                    "UPDATE sessions SET shared_path = '' WHERE session_id = 'session-1'"
                )
                before = conn.execute(
                    """
                    SELECT source_path, file_hash, file_size, file_mtime
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
                before_metadata = tuple(before)

            def corrupt_copy(_src, dst, **_kwargs):
                Path(dst).write_bytes(b"corrupt archival copy")
                os.chmod(dst, 0o600)

            first_stderr = io.StringIO()
            with (
                mock.patch("logpile.sync._secure_copy_file", side_effect=corrupt_copy),
                contextlib.redirect_stderr(first_stderr),
            ):
                sync_sessions(shared, db_path, "alice", "machine-1", home)

            self.assertIn(
                "Archival shared-copy preflight plans", first_stderr.getvalue()
            )
            self.assertIn("across 1 transcript(s)", first_stderr.getvalue())
            with _connect(db_path) as conn:
                failed = conn.execute(
                    """
                    SELECT source_path, file_hash, file_size, file_mtime, shared_path
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
                retry_count = conn.execute(
                    "SELECT COUNT(*) FROM sync_copy_retries WHERE session_id = 'session-1'"
                ).fetchone()[0]
            self.assertEqual(tuple(failed)[:4], before_metadata)
            self.assertEqual(failed["shared_path"], "")
            self.assertEqual(retry_count, 1)

            second_stderr = io.StringIO()
            with contextlib.redirect_stderr(second_stderr):
                sync_sessions(shared, db_path, "alice", "machine-1", home)
            self.assertIn(
                "Archival shared-copy preflight plans", second_stderr.getvalue()
            )
            with _connect(db_path) as conn:
                healed = conn.execute(
                    """
                    SELECT source_path, file_hash, file_size, file_mtime, shared_path
                    FROM sessions WHERE session_id = 'session-1'
                    """
                ).fetchone()
                retry_count = conn.execute(
                    "SELECT COUNT(*) FROM sync_copy_retries WHERE session_id = 'session-1'"
                ).fetchone()[0]

            self.assertEqual(tuple(healed)[:4], before_metadata)
            healed_archive = Path(healed["shared_path"])
            private_root = shared.parent / f".{shared.name}-private"
            self.assertTrue(healed_archive.is_relative_to(private_root))
            self.assertTrue(healed_archive.is_file())
            self.assertFalse(healed_archive.is_symlink())
            self.assertEqual(healed_archive.stat().st_mode & 0o777, 0o600)
            self.assertEqual(healed_archive.read_bytes(), source.read_bytes())
            self.assertEqual(retry_count, 0)

    def test_free_space_preflight_reports_plan_and_starts_no_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, shared, db_path, source = self._paths(root)
            _write_session(source, "planned copy")
            usage = namedtuple("usage", "total used free")(100, 100, 0)
            stderr = io.StringIO()
            with (
                mock.patch("logpile.sync.apfs.clone_available", return_value=False),
                mock.patch("logpile.sync.shutil.disk_usage", return_value=usage),
                contextlib.redirect_stderr(stderr),
                self.assertRaises(StorageSafetyError),
            ):
                sync_sessions(shared, db_path, "alice", "machine-1", home)
            self.assertIn("preflight plans", stderr.getvalue())
            self.assertIn("0.0 B free", stderr.getvalue())
            with _connect(db_path) as conn:
                count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            self.assertEqual(count, 0)

    def test_the_plan_needs_no_room_for_clones(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, _db_path, source = self._paths(Path(td))
            _write_session(source, "planned clone")
            shared.mkdir(parents=True, exist_ok=True)
            size = source.stat().st_size

            def plan(*, clones: bool, free: int, guarded: bool = True) -> str:
                usage = namedtuple("usage", "total used free")(free, 0, free)
                stderr = io.StringIO()
                with (
                    mock.patch(
                        "logpile.sync.apfs.clone_available", return_value=clones
                    ),
                    mock.patch("logpile.sync.shutil.disk_usage", return_value=usage),
                    contextlib.redirect_stderr(stderr),
                ):
                    sync._preflight_shared_copy_volume(
                        home=home,
                        shared_dir=shared,
                        existing={},
                        patterns=[],
                        disk_guarded=guarded,
                        gate=Gate(LocalRules(None), None),
                    )
                return stderr.getvalue()

            volume = sync._format_copy_volume(size)
            said = plan(clones=True, free=0)
            self.assertIn(f"plans {volume} across 1 transcript(s)", said)
            self.assertIn(f"{volume} of it as clones", said)
            plan(clones=False, free=size)
            for refused in (
                {"clones": False, "free": size - 1},
                # Nothing would end this one if the clones failed.
                {"clones": True, "free": size - 1, "guarded": False},
            ):
                with self.assertRaises(StorageSafetyError):
                    plan(**refused)
            # A file that can't be cloned still needs its room.
            with (
                mock.patch("logpile.sync._clone_allowed_by_flags", return_value=False),
                self.assertRaises(StorageSafetyError),
            ):
                plan(clones=True, free=size - 1)

    def test_refused_clone_must_leave_room_for_the_snapshot_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, shared, db, path = self._paths(Path(td))
            _write_session(path, "one byte too large")
            floor = 10_000
            usage = namedtuple("usage", "free")(floor + path.stat().st_size - 1)
            real = diskguard.check_disk_space
            with (
                mock.patch("logpile.sync.apfs.clone_available", return_value=True),
                mock.patch(
                    "logpile.sync._clone_to_temporary_sibling", return_value=None
                ) as clone,
                mock.patch("logpile.sync.shutil.disk_usage", return_value=usage),
                mock.patch("logpile.sync.list_local_snapshots", return_value=("snap",)),
                mock.patch(
                    "logpile.sync.check_disk_space",
                    side_effect=lambda *a, **kw: real(
                        *a, **kw, disk_usage=lambda _: usage
                    ),
                ),
            ):
                result = sync_sessions(
                    shared_dir=shared,
                    db_path=db,
                    username="alice",
                    machine="local",
                    home=home,
                    limits=sync.SyncLimits(disk=diskguard.DiskGuardPolicy(1, floor)),
                )
            clone.assert_called_once()
            self.assertEqual(result.status, sync.SyncStatus.PARTIAL)
            self.assertEqual(list(shared.rglob("*.jsonl")), [])

    def test_a_sync_whose_clones_fail_ends_at_the_floor(self) -> None:
        """It looks at the disk after each full copy, however fast they come."""
        with tempfile.TemporaryDirectory() as td:
            home, shared, db_path, source = self._paths(Path(td))
            sources = [source.with_name(f"session-{n}.jsonl") for n in range(1, 7)]
            for path in sources:
                _write_session(path, "a transcript that does not clone")
            size = sources[0].stat().st_size

            def run(floor: int, room: int) -> tuple[sync.SyncResult, int]:
                def usage(_path):
                    copied = sum(p.stat().st_size for p in shared.rglob("*.jsonl"))
                    free = floor + room - copied
                    return namedtuple("usage", "total used free")(free, 0, free)

                real = diskguard.check_disk_space
                with (
                    mock.patch(
                        "logpile.sync._clone_to_temporary_sibling", return_value=None
                    ),
                    mock.patch("logpile.sync.apfs.clone_available", return_value=True),
                    mock.patch("logpile.sync.shutil.disk_usage", side_effect=usage),
                    mock.patch(
                        "logpile.sync.check_disk_space",
                        side_effect=lambda *a, **k: real(*a, **k, disk_usage=usage),
                    ),
                    mock.patch("logpile.sync.list_local_snapshots", return_value=()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    result = sync_sessions(
                        shared,
                        db_path,
                        "alice",
                        "machine-1",
                        home,
                        limits=sync.SyncLimits(
                            budget_seconds=None,
                            disk=diskguard.DiskGuardPolicy(min_free_bytes=floor),
                        ),
                    )
                return result, len(list(shared.rglob("*.jsonl")))

            result, copies = run(floor=10_000, room=3 * size - 1)
            self.assertEqual(result.status, sync.SyncStatus.PARTIAL)
            self.assertIn("below", result.reason)
            # The third copy would pass the floor by one byte, so it isn't made.
            self.assertEqual(copies, 2)
            # With a floor of 0 nothing would end a sync, so its plan has to fit.
            with self.assertRaises(StorageSafetyError):
                run(floor=0, room=5 * size)
            # Outside a sync, a copy tells nobody.
            self.assertIsNone(sync._AFTER_FULL_COPY.get()())


if __name__ == "__main__":
    unittest.main()
