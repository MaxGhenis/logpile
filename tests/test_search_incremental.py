"""Appending search documents is exactly a full replacement of the same bytes.

The differential property: grow a transcript through arbitrary appends (cut
anywhere, including mid-line, with a final line that may lack its
terminator), call update_session_search_index after each append with a
fresh scan, and the documents, state and search results must equal a fresh
replace_session_search_index on the same bytes in a separate database.

The unit tests pin the fallbacks (public rows, prefix mismatch, missing
checkpoint), provisional tail retraction, and write-minimality (document ids
and a delete log). The backfill tests pin the SQL prefilter (exactly the
stale rows while the triggers hold), the chunked periodic verification with
its orphan heal, and the deadline.
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from click.testing import CliRunner
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from logpile import search
from logpile.cli import cli
from logpile.db import (
    SEARCH_INDEX_VERSION,
    get_db,
    get_meta,
    init_db,
    migrate_db,
    set_meta,
)
from logpile.parsers import SearchTranscriptReadError
from logpile.search import (
    SEARCH_CHECKPOINT_COLUMNS,
    backfill_search_index,
    ensure_search_checkpoint_columns,
    replace_session_search_index,
    search_checkpoint_offset,
    search_sessions,
    update_session_search_index,
)
from logpile.sync import sync_sessions
from logpile.transcript_io import scan_transcript

VOCABULARY = ["alpha", "bravo", "charlie", "delta", "echo", "needle"]
TEXT = st.sampled_from(
    [
        "alpha bravo",
        "charlie needle",
        "delta échelle ✓",
        "   ",
        "ok",
        "<system-reminder>hidden</system-reminder> echo ask",
        "echo " + "A" * 80,
        "bravo\ndelta across lines",
    ]
)
TERMINATORS = st.sampled_from(["\n", "\n", "\n", "\r\n", "\r"])


def _merge(*parts):
    merged = {}
    for part in parts:
        merged.update(part)
    return merged


claude_user = st.builds(
    lambda text, blocks, meta: _merge(
        {
            "type": "user",
            "message": {
                "content": [{"type": "text", "text": text}] if blocks else text
            },
        },
        {"isMeta": True} if meta else {},
    ),
    TEXT,
    st.booleans(),
    st.booleans(),
)
claude_tool_result = st.builds(
    lambda text: {
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": text},
                {"type": "text", "text": text},
            ]
        },
    },
    TEXT,
)
claude_assistant = st.builds(
    lambda text, thinking: {
        "type": "assistant",
        "message": {
            "id": "msg_a",
            "content": [
                {"type": "thinking", "thinking": thinking},
                {"type": "text", "text": text},
                {"type": "tool_use", "id": "toolu_a", "name": "Bash", "input": {}},
            ],
        },
    },
    TEXT,
    TEXT,
)
claude_other = st.sampled_from(
    [
        {"type": "summary", "summary": "alpha summary"},
        {"type": "system", "content": "bravo compacted"},
        {"type": "assistant", "message": "not a dict"},
    ]
)
claude_records = st.lists(
    st.one_of(claude_user, claude_tool_result, claude_assistant, claude_other),
    max_size=12,
)


def _codex_message(role, block, text, shape):
    if shape == "response_item":
        return {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": role,
                "content": [{"type": block, "text": text}],
            },
        }
    if shape == "legacy_bare_block":
        return {"type": "message", "role": role, "content": [{"text": text}]}
    return {"type": "message", "role": role, "content": text}


codex_message = st.builds(
    _codex_message,
    st.sampled_from(["user", "assistant", "developer", "system"]),
    st.sampled_from(["input_text", "output_text", "text", "image"]),
    st.one_of(
        TEXT,
        st.just("# AGENTS.md instructions for /Users/me/repo\n\n<INSTRUCTIONS>x"),
        st.just(
            "# Context from my IDE setup:\nfoo\n## My request for Codex:\ndelta ide ask"
        ),
        st.just("<environment_context>cwd</environment_context>"),
    ),
    st.sampled_from(["response_item", "legacy_bare_block", "legacy_string"]),
)
codex_other = st.sampled_from(
    [
        {"type": "session_meta", "payload": {"id": "leaf", "cwd": "/Users/me"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "x"}},
        {
            "type": "response_item",
            "payload": {"type": "function_call", "name": "shell", "call_id": "c"},
        },
    ]
)
codex_records = st.lists(
    st.one_of(codex_message, codex_message, codex_other), max_size=12
)
# Lines that are not records: a torn write, a blank line, and a line carrying
# an invalid UTF-8 byte inside an otherwise valid string.
JUNK_LINES = [
    b'{"truncated": ',
    b"",
    b'{"type": "user", "message": {"content": "\xff echo"}}',
    # A multi-byte sequence cut short inside a string and at the line end.
    b'{"type": "user", "message": {"content": "echo \xe2\x82"}}',
    b'{"type": "user", "message": {"content": "echo"}}\xe2\x82',
]


def _serialize(records, terminators, trailing, junk):
    lines = [
        json.dumps(record, ensure_ascii=False).encode("utf-8") for record in records
    ]
    for position, line in junk:
        lines.insert(position % (len(lines) + 1), line)
    data = bytearray()
    for index, line in enumerate(lines):
        data += line
        if index < len(lines) - 1 or trailing:
            data += terminators[index % len(terminators)].encode("ascii")
    return bytes(data)


def _cut_position(data, cut):
    """Byte length of the file after one append step.

    ``None`` means the whole file. Cuts just before a terminator leave a
    complete record without its newline (provisional documents); cuts just
    after one land on a checkpoint; anything else can tear a line.
    """
    if cut is None:
        return len(data)
    mode, value = cut
    ends = [index for index, byte in enumerate(data) if byte in b"\r\n"]
    if mode == "anywhere" or not ends:
        return value % (len(data) + 1)
    return ends[value % len(ends)] + (mode == "after_terminator")


def _file_revisions(primary, alternate, cuts, rewrites):
    """File contents after each step, ending with the whole of ``primary``.

    Steps grow ``primary`` monotonically (true appends), except rewrite
    steps, which put a prefix of ``alternate`` in place instead: a same-inode
    rewrite that is not an append, after which growth of ``primary`` is not
    an append either.
    """
    lengths = sorted(_cut_position(primary, cut) for cut in cuts)
    revisions = [primary[:length] for length in lengths] + [primary]
    for index in rewrites:
        if index < len(cuts):
            revisions[index] = alternate[: _cut_position(alternate, cuts[index])]
    return revisions


STEPS = st.lists(
    st.tuples(
        st.sampled_from(["anywhere", "before_terminator", "after_terminator"]),
        st.integers(0, 10**6),
    ),
    min_size=1,
    max_size=6,
)


_TEMPLATE: sqlite3.Connection | None = None


def _connect() -> sqlite3.Connection:
    """A fresh migrated in-memory database (copied from a migrated template)."""
    global _TEMPLATE
    if _TEMPLATE is None:
        _TEMPLATE = sqlite3.connect(":memory:")
        _TEMPLATE.row_factory = sqlite3.Row
        migrate_db(_TEMPLATE)
        _TEMPLATE.commit()
    conn = sqlite3.connect(":memory:")
    _TEMPLATE.backup(conn)
    conn.row_factory = sqlite3.Row
    return conn


def _insert_session(
    conn,
    session_id,
    *,
    source="claudecode",
    path=None,
    goal="",
    visibility="private",
):
    conn.execute(
        """
        INSERT INTO sessions (
            session_id, source, username, source_path, shared_path,
            first_timestamp, session_goal, repo_name, project, visibility
        ) VALUES (?, ?, 'alice', ?, ?, '2026-09-29T00:00:00Z', ?, 'demo-repo',
                  'demo-project', ?)
        """,
        (session_id, source, str(path or ""), str(path or ""), goal, visibility),
    )


def _set_revision(conn, session_id, scan, **columns):
    # Mirrors the sync upsert: a new file_hash fires sessions_search_stale.
    assignments = {"file_hash": scan.sha256, "file_size": scan.size, **columns}
    conn.execute(
        "UPDATE sessions SET {} WHERE session_id = ?".format(
            ", ".join(f"{column} = ?" for column in assignments)
        ),
        (*assignments.values(), session_id),
    )


def _index(conn, session_id, path, *, request_offset=True, **columns):
    """What sync does per changed transcript: scan, upsert, update."""
    offsets = [search_checkpoint_offset(conn, session_id)] if request_offset else []
    scan = scan_transcript(path, prefix_offsets=offsets)
    _set_revision(conn, session_id, scan, **columns)
    update_session_search_index(conn, session_id, transcript_path=path, scan=scan)
    return scan


def _documents(conn, session_id):
    return {
        (row["field_label"], row["chunk_index"]): (
            row["structured_text"],
            row["transcript_text"],
        )
        for row in conn.execute(
            "SELECT * FROM session_search_documents WHERE session_id = ?",
            (session_id,),
        )
    }


def _ids(conn, session_id):
    return {
        (row["field_label"], row["chunk_index"]): row["id"]
        for row in conn.execute(
            "SELECT id, field_label, chunk_index FROM session_search_documents "
            "WHERE session_id = ?",
            (session_id,),
        )
    }


def _order(conn, session_id):
    """Document keys in id order within each ranking tier.

    search_sessions keeps a session's best (tier, score, id), so id order is
    a tiebreak only among documents of one tier (structured_text or
    transcript_text column); order across tiers never matters.
    """
    keys = [
        (row[0], row[1])
        for row in conn.execute(
            "SELECT field_label, chunk_index FROM session_search_documents "
            "WHERE session_id = ? ORDER BY id",
            (session_id,),
        )
    ]
    transcript = [key for key in keys if key[0].startswith("transcript_")]
    structured = [key for key in keys if not key[0].startswith("transcript_")]
    return structured, transcript


def _state(conn, session_id):
    row = conn.execute(
        "SELECT * FROM session_search_state WHERE session_id = ?", (session_id,)
    ).fetchone()
    return None if row is None else dict(row)


def _common_state(conn, session_id):
    state = _state(conn, session_id)
    for column in ("indexed_at", *(name for name, _spec in SEARCH_CHECKPOINT_COLUMNS)):
        state.pop(column)
    return state


def _checkpoint(conn, session_id):
    state = _state(conn, session_id)
    return tuple(state[name] for name, _spec in SEARCH_CHECKPOINT_COLUMNS)


def _is_current(conn, session_id):
    row = conn.execute(
        f"{search._BACKFILL_ROWS_SQL} WHERE s.session_id = ?", (session_id,)
    ).fetchone()
    return search._state_is_current(row)


def _reference_documents(path, *, source="claudecode", goal="", size=None):
    """Documents of a fresh full replacement of ``path`` (or its first bytes)."""
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "reference.jsonl"
        data = path.read_bytes()
        copy.write_bytes(data if size is None else data[:size])
        conn = _connect()
        _insert_session(conn, "reference", source=source, path=copy, goal=goal)
        replace_session_search_index(conn, "reference", transcript_path=copy)
        return _documents(conn, "reference")


@contextlib.contextmanager
def _public_copy(content, *, then=None):
    """What open_verified_public_artifact yields; ``then`` rewrites it in place."""
    with tempfile.NamedTemporaryFile() as file:
        file.write(content)
        file.flush()
        with open(file.name, encoding="utf-8", errors="replace") as stream:
            if then is not None:
                Path(file.name).write_bytes(then)
            yield stream


def _shelved(conn, session_id):
    return [
        row[0]
        for row in conn.execute(
            "SELECT transcript_text FROM session_search_shelf "
            "JOIN session_search_shelf_state USING (shelf_key) "
            "WHERE session_id = ? AND transcript_text IS NOT NULL ORDER BY id",
            (session_id,),
        )
    ]


def _texts(conn, session_id):
    return [
        row[0]
        for row in conn.execute(
            "SELECT transcript_text FROM session_search_documents "
            "WHERE session_id = ? AND transcript_text IS NOT NULL ORDER BY id",
            (session_id,),
        )
    ]


def _assert_fts_consistent(conn):
    conn.execute(
        "INSERT INTO session_search_fts(session_search_fts) VALUES('integrity-check')"
    )


def _line(record) -> bytes:
    return json.dumps(record).encode("utf-8") + b"\n"


def _user(text):
    return {"type": "user", "message": {"content": text}}


def _assistant(text):
    return {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }


class _DeleteLog:
    """Temp trigger recording every document delete (each one makes FTS5
    re-tokenize the deleted text)."""

    def __init__(self, conn):
        self.conn = conn
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS deleted_documents "
            "(session_id TEXT, field_label TEXT, chunk_index INTEGER)"
        )
        conn.execute(
            """
            CREATE TEMP TRIGGER IF NOT EXISTS log_document_delete
            AFTER DELETE ON main.session_search_documents BEGIN
                INSERT INTO deleted_documents
                VALUES (old.session_id, old.field_label, old.chunk_index);
            END
            """
        )

    def take(self):
        rows = [
            (row[0], row[1])
            for row in self.conn.execute(
                "SELECT field_label, chunk_index FROM deleted_documents ORDER BY rowid"
            )
        ]
        self.conn.execute("DELETE FROM deleted_documents")
        return rows


class IncrementalSearchPropertyTests(unittest.TestCase):
    def _run_differential(self, source, revisions, goals):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "session.jsonl"
            path.write_bytes(b"")
            peer = Path(td) / "peer.jsonl"
            peer.write_bytes(
                b'{"type": "user", "message": {"content": "alpha peer"}}\n'
                b'{"type": "response_item", "payload": {"type": "message", '
                b'"role": "assistant", "content": [{"type": "output_text", '
                b'"text": "alpha peer"}]}}\n'
            )
            incremental = _connect()
            _insert_session(incremental, "grow", source=source, path=path)
            _insert_session(incremental, "peer", source=source, path=peer)
            replace_session_search_index(incremental, "peer", transcript_path=peer)
            written = b""
            resumed = retracted = 0
            for step, (content, goal) in enumerate(zip(revisions, goals, strict=False)):
                if content.startswith(written):
                    with path.open("ab") as handle:
                        handle.write(content[len(written) :])
                else:
                    # Same-inode truncate and rewrite: not an append.
                    with path.open("r+b") as handle:
                        handle.truncate(0)
                        handle.write(content)
                previous, written = written, content

                before = _state(incremental, "grow")
                before_ids = _ids(incremental, "grow")
                scan = _index(incremental, "grow", path, session_goal=goal)

                # A separate, freshly migrated database indexes the same bytes
                # with one full replacement.
                reference = _connect()
                _insert_session(reference, "peer", source=source, path=peer)
                replace_session_search_index(reference, "peer", transcript_path=peer)
                _insert_session(reference, "grow", source=source, path=path)
                _set_revision(reference, "grow", scan, session_goal=goal)
                replace_session_search_index(reference, "grow", transcript_path=path)

                label = f"step {step} ({len(written)} bytes)"
                self.assertEqual(
                    _documents(incremental, "grow"),
                    _documents(reference, "grow"),
                    label,
                )
                self.assertEqual(
                    _order(incremental, "grow"), _order(reference, "grow"), label
                )
                self.assertEqual(
                    _common_state(incremental, "grow"),
                    _common_state(reference, "grow"),
                    label,
                )
                self.assertTrue(_is_current(incremental, "grow"), label)
                self.assertEqual(
                    _checkpoint(incremental, "grow")[:2],
                    (scan.line_end, scan.line_end_sha256),
                    label,
                )

                # Whenever the old checkpoint prefix survived, every settled
                # document must have been kept, not rewritten.
                old_offset = before and before["transcript_offset"]
                if old_offset is not None and (
                    written[:old_offset] == previous[:old_offset]
                    and len(written) >= old_offset
                ):
                    resumed += 1
                    after_ids = _ids(incremental, "grow")
                    for role in ("user", "assistant"):
                        settled = before[f"{role}_chunks"]
                        for key, doc_id in before_ids.items():
                            if key[0] != f"transcript_{role}":
                                continue
                            if key[1] < settled:
                                self.assertEqual(after_ids.get(key), doc_id, label)
                            else:
                                retracted += 1

                _assert_fts_consistent(incremental)
                for word in VOCABULARY:
                    self.assertEqual(
                        search_sessions(incremental, word),
                        search_sessions(reference, word),
                        f"{label}: {word}",
                    )
            event(f"resumed steps={min(resumed, 3)}")
            event(f"provisional documents retracted={min(retracted, 2)}")

    @settings(
        max_examples=200,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(
        records=claude_records,
        alternate_records=claude_records,
        terminators=st.lists(TERMINATORS, min_size=1, max_size=4),
        trailing=st.booleans(),
        junk=st.lists(
            st.tuples(st.integers(0, 20), st.sampled_from(JUNK_LINES)), max_size=2
        ),
        steps=STEPS,
        rewrites=st.lists(st.integers(0, 5), max_size=1),
        goals=st.lists(st.sampled_from(["", "alpha goal", "needle goal"]), min_size=7),
    )
    def test_claude_appends_equal_full_replace(
        self,
        records,
        alternate_records,
        terminators,
        trailing,
        junk,
        steps,
        rewrites,
        goals,
    ):
        primary = _serialize(records, terminators, trailing, junk)
        alternate = _serialize(alternate_records, terminators, trailing, junk)
        revisions = _file_revisions(primary, alternate, steps, rewrites)
        self._run_differential("claudecode", revisions, goals)

    @settings(
        max_examples=200,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(
        records=codex_records,
        alternate_records=codex_records,
        terminators=st.lists(TERMINATORS, min_size=1, max_size=4),
        trailing=st.booleans(),
        junk=st.lists(
            st.tuples(st.integers(0, 20), st.sampled_from(JUNK_LINES)), max_size=2
        ),
        steps=STEPS,
        rewrites=st.lists(st.integers(0, 5), max_size=1),
        goals=st.lists(st.sampled_from(["", "alpha goal", "needle goal"]), min_size=7),
    )
    def test_codex_appends_equal_full_replace(
        self,
        records,
        alternate_records,
        terminators,
        trailing,
        junk,
        steps,
        rewrites,
        goals,
    ):
        primary = _serialize(records, terminators, trailing, junk)
        alternate = _serialize(alternate_records, terminators, trailing, junk)
        revisions = _file_revisions(primary, alternate, steps, rewrites)
        self._run_differential("codex", revisions, goals)


class IncrementalSearchUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "session.jsonl"
        self.conn = _connect()
        _insert_session(self.conn, "s", path=self.path, goal="alpha goal")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _append(self, data: bytes) -> None:
        with self.path.open("ab") as handle:
            handle.write(data)

    def _assert_equals_full_replace(self, **kwargs):
        goal = self.conn.execute(
            "SELECT session_goal FROM sessions WHERE session_id = 's'"
        ).fetchone()[0]
        self.assertEqual(
            _documents(self.conn, "s"),
            _reference_documents(self.path, goal=goal, **kwargs),
        )
        _assert_fts_consistent(self.conn)

    def test_append_keeps_settled_documents_and_moves_checkpoint(self):
        self.path.write_bytes(
            _line(_user("alpha one")) + _line(_assistant("bravo two"))
        )
        first = _index(self.conn, "s", self.path)
        self.assertEqual(_checkpoint(self.conn, "s"), (first.size, first.sha256, 1, 1))
        settled = _ids(self.conn, "s")
        log = _DeleteLog(self.conn)

        self._append(_line(_user("charlie three")))
        second = _index(self.conn, "s", self.path)

        self.assertEqual(log.take(), [])
        ids = _ids(self.conn, "s")
        self.assertEqual({key: ids[key] for key in settled}, settled)
        self.assertIn(("transcript_user", 1), ids)
        self.assertEqual(
            _checkpoint(self.conn, "s"), (second.size, second.sha256, 2, 1)
        )
        self.assertEqual(_state(self.conn, "s")["transcript_status"], "complete")
        self.assertTrue(_is_current(self.conn, "s"))
        self._assert_equals_full_replace()

    def test_tail_documents_are_retracted_when_the_line_is_completed(self):
        head = _line(_user("alpha one"))
        tail = json.dumps(_user("provisional needle")).encode()
        self.path.write_bytes(head + tail)
        scan = _index(self.conn, "s", self.path)
        # The unterminated record is indexed like a full replacement would,
        # but past the checkpoint.
        self.assertEqual(scan.line_end, len(head))
        self.assertEqual(_checkpoint(self.conn, "s")[0::2], (len(head), 1))
        self.assertEqual(
            _documents(self.conn, "s")[("transcript_user", 1)],
            (None, "provisional needle"),
        )
        self.assertTrue(search_sessions(self.conn, "provisional needle"))
        log = _DeleteLog(self.conn)

        self._append(b"\n")
        _index(self.conn, "s", self.path)
        self.assertEqual(log.take(), [("transcript_user", 1)])
        self.assertEqual(_checkpoint(self.conn, "s")[0::2], (len(head + tail) + 1, 2))
        self._assert_equals_full_replace()

    def test_tail_documents_disappear_when_the_line_turns_out_invalid(self):
        head = _line(_user("alpha one"))
        tail = json.dumps(_user("provisional needle")).encode()
        self.path.write_bytes(head + tail)
        _index(self.conn, "s", self.path)
        self.assertTrue(search_sessions(self.conn, "provisional needle"))

        # The writer had not finished the line: what looked like a complete
        # record is the start of a longer, here malformed, one.
        self._append(b' trailing"}\n' + _line(_assistant("bravo after")))
        _index(self.conn, "s", self.path)
        self.assertEqual(search_sessions(self.conn, "provisional needle"), [])
        self.assertTrue(search_sessions(self.conn, "bravo after"))
        self._assert_equals_full_replace()

    def test_structured_documents_untouched_when_metadata_unchanged(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        structured = {
            key: doc_id
            for key, doc_id in _ids(self.conn, "s").items()
            if not key[0].startswith("transcript_")
        }
        self.assertIn(("session_goal", 0), structured)
        log = _DeleteLog(self.conn)

        self._append(_line(_user("bravo two")))
        _index(self.conn, "s", self.path)
        self.assertEqual(log.take(), [])
        ids = _ids(self.conn, "s")
        self.assertEqual({key: ids[key] for key in structured}, structured)

        # A metadata change rewrites the structured rows (all of them, in
        # field order) and still leaves every transcript row alone.
        transcript = {k: v for k, v in ids.items() if k[0].startswith("transcript_")}
        _index(self.conn, "s", self.path, session_goal="charlie goal")
        deleted = log.take()
        self.assertTrue(deleted)
        self.assertTrue(
            all(not label.startswith("transcript_") for label, _ in deleted)
        )
        ids = _ids(self.conn, "s")
        self.assertEqual({key: ids[key] for key in transcript}, transcript)
        self.assertEqual(
            search_sessions(self.conn, "charlie goal")[0]["matched_field"],
            "session goal",
        )
        self.assertEqual(search_sessions(self.conn, "alpha goal"), [])
        self._assert_equals_full_replace()

    def test_prefix_mismatch_falls_back_to_full_replace(self):
        self.path.write_bytes(_line(_user("alpha one")) + _line(_user("bravo two")))
        _index(self.conn, "s", self.path)
        old = _ids(self.conn, "s")
        log = _DeleteLog(self.conn)

        # Same-inode rewrite that also grows: growth alone is not an append.
        with self.path.open("r+b") as handle:
            handle.write(
                _line(_user("ALPHA ONE"))
                + _line(_user("bravo two"))
                + _line(_user("charlie three"))
            )
        _index(self.conn, "s", self.path)
        deleted = set(log.take())
        self.assertEqual(deleted, set(old))
        self.assertEqual(search_sessions(self.conn, "alpha one")[0]["session_id"], "s")
        self._assert_equals_full_replace()
        self.assertTrue(_is_current(self.conn, "s"))

    def test_scan_without_the_checkpoint_offset_falls_back_to_full_replace(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        log = _DeleteLog(self.conn)
        self._append(_line(_user("bravo two")))

        _index(self.conn, "s", self.path, request_offset=False)
        self.assertIn(("transcript_user", 0), log.take())
        self._assert_equals_full_replace()
        # The full path recorded a fresh checkpoint, so the next append resumes.
        self._append(_line(_user("charlie three")))
        _index(self.conn, "s", self.path)
        self.assertEqual(log.take(), [])
        self._assert_equals_full_replace()

    def test_legacy_state_without_checkpoint_takes_one_full_replace(self):
        self.path.write_bytes(_line(_user("alpha one")))
        scan = scan_transcript(self.path)
        _set_revision(self.conn, "s", scan)
        replace_session_search_index(self.conn, "s", transcript_path=self.path)
        self.assertEqual(_checkpoint(self.conn, "s"), (None, None, None, None))
        self.assertIsNone(search_checkpoint_offset(self.conn, "s"))
        log = _DeleteLog(self.conn)

        self._append(_line(_user("bravo two")))
        _index(self.conn, "s", self.path)
        self.assertIn(("transcript_user", 0), log.take())
        self._append(_line(_user("charlie three")))
        _index(self.conn, "s", self.path)
        self.assertEqual(log.take(), [])
        self._assert_equals_full_replace()

        # And a plain replacement (no scan) clears the checkpoint again.
        replace_session_search_index(self.conn, "s", transcript_path=self.path)
        self.assertEqual(_checkpoint(self.conn, "s"), (None, None, None, None))

    def test_error_state_keeps_documents_and_resumes(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        checkpoint = _checkpoint(self.conn, "s")
        settled = _ids(self.conn, "s")
        row = search._session_row(self.conn, "s")
        search._record_search_error(self.conn, row, status="error", error="boom")
        self.assertEqual(_state(self.conn, "s")["transcript_status"], "error")
        self.assertEqual(_checkpoint(self.conn, "s"), checkpoint)

        self._append(_line(_user("bravo two")))
        _index(self.conn, "s", self.path)
        ids = _ids(self.conn, "s")
        self.assertEqual({key: ids[key] for key in settled}, settled)
        self._assert_equals_full_replace()

    def test_bytes_past_the_scan_are_never_indexed(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        self._append(_line(_user("bravo two")))
        scan = scan_transcript(
            self.path, prefix_offsets=[search_checkpoint_offset(self.conn, "s")]
        )
        _set_revision(self.conn, "s", scan)
        # A live writer appends after the scan and before indexing.
        self._append(_line(_user("late needle")))
        update_session_search_index(
            self.conn, "s", transcript_path=self.path, scan=scan
        )
        self.assertEqual(search_sessions(self.conn, "late needle"), [])
        self._assert_equals_full_replace(size=scan.size)

    def test_file_shorter_than_its_scan_raises_and_keeps_the_revision(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        before_docs = _documents(self.conn, "s")
        before_state = _state(self.conn, "s")
        self._append(_line(_user("bravo two")))
        scan = scan_transcript(
            self.path, prefix_offsets=[search_checkpoint_offset(self.conn, "s")]
        )
        with self.path.open("r+b") as handle:
            handle.truncate(scan.size - 3)
        with self.assertRaises(SearchTranscriptReadError):
            update_session_search_index(
                self.conn, "s", transcript_path=self.path, scan=scan
            )
        self.assertEqual(_documents(self.conn, "s"), before_docs)
        self.assertEqual(_state(self.conn, "s"), before_state)

    def test_unreadable_transcript_raises_search_error(self):
        self.path.write_bytes(_line(_user("alpha one")))
        scan = scan_transcript(self.path)
        self.path.unlink()
        with self.assertRaises(SearchTranscriptReadError):
            update_session_search_index(
                self.conn, "s", transcript_path=self.path, scan=scan
            )
        self.assertIsNone(_state(self.conn, "s"))

    def test_missing_session_row_removes_the_index(self):
        self.path.write_bytes(_line(_user("alpha one")))
        _index(self.conn, "s", self.path)
        self.conn.execute("DROP TRIGGER sessions_search_cleanup")
        self.conn.execute("DELETE FROM sessions WHERE session_id = 's'")
        scan = scan_transcript(self.path)
        result = update_session_search_index(
            self.conn, "s", transcript_path=self.path, scan=scan
        )
        self.assertEqual(result, "removed")
        self.assertEqual(_documents(self.conn, "s"), {})
        self.assertIsNone(_state(self.conn, "s"))

    def test_public_rows_take_the_verified_artifact_path(self):
        self.path.write_bytes(_line(_user("private transcript needle")))
        _index(self.conn, "s", self.path)
        self.assertIsNotNone(search_checkpoint_offset(self.conn, "s"))
        reviewed = _line(_user("reviewed artifact needle"))
        self.conn.execute(
            "UPDATE sessions SET visibility = 'public', reviewed_sha256 = ?"
            " WHERE session_id = 's'",
            (hashlib.sha256(reviewed).hexdigest(),),
        )
        scan = scan_transcript(self.path)
        with self.assertRaisesRegex(SearchTranscriptReadError, "shared directory"):
            update_session_search_index(
                self.conn, "s", transcript_path=self.path, scan=scan
            )

        seen = []
        rewritten = None

        def artifact(row, *, shared_dir):
            seen.append((row["session_id"], shared_dir))
            return _public_copy(reviewed, then=rewritten)

        with mock.patch("logpile.publish.open_verified_public_artifact", artifact):
            update_session_search_index(
                self.conn,
                "s",
                transcript_path=self.path,
                scan=scan,
                shared_dir=self.root,
            )
        self.assertEqual(seen, [("s", self.root)])
        state = _state(self.conn, "s")
        self.assertEqual(state["artifact_hash"], hashlib.sha256(reviewed).hexdigest())
        self.assertEqual(_checkpoint(self.conn, "s"), (None, None, None, None))
        self.assertTrue(search_sessions(self.conn, "reviewed artifact needle"))
        self.assertEqual(search_sessions(self.conn, "private transcript needle"), [])

        # Rewritten in place after its hash was checked: nothing is replaced.
        rewritten = _line(_user("unreviewed artifact text"))
        with (
            mock.patch("logpile.publish.open_verified_public_artifact", artifact),
            self.assertRaisesRegex(SearchTranscriptReadError, "rewritten"),
        ):
            search.replace_session_search_index(
                self.conn, "s", transcript_path=None, shared_dir=self.root
            )
        self.assertEqual(search_sessions(self.conn, "unreviewed artifact text"), [])
        self.assertTrue(search_sessions(self.conn, "reviewed artifact needle"))

        # Back to private: artifact-derived documents are never resumed.
        self.conn.execute(
            "UPDATE sessions SET visibility = 'private' WHERE session_id = 's'"
        )
        log = _DeleteLog(self.conn)
        _index(self.conn, "s", self.path)
        self.assertIn(("transcript_user", 0), log.take())
        self.assertEqual(search_sessions(self.conn, "reviewed artifact needle"), [])
        self._assert_equals_full_replace()


class _RacingConnection(sqlite3.Connection):
    """Runs a callback just before the indexing savepoint opens."""

    race_hook = None

    def execute(self, sql, *args):
        if self.race_hook is not None and str(sql).startswith(
            "SAVEPOINT replace_session_search_index"
        ):
            hook, self.race_hook = self.race_hook, None
            hook()
        return super().execute(sql, *args)


class IncrementalSearchRaceTests(unittest.TestCase):
    def test_session_mutation_during_update_defers_and_keeps_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "logpile.db"
            path = root / "session.jsonl"
            path.write_bytes(_line(_user("first revision text")))
            init_db(db_path)
            with get_db(db_path) as conn:
                _insert_session(conn, "racing", path=path, goal="original goal")
                _index(conn, "racing", path)
                checkpoint = _checkpoint(conn, "racing")
                documents = _documents(conn, "racing")
            with path.open("ab") as handle:
                handle.write(_line(_user("second revision text")))

            racing = sqlite3.connect(db_path, factory=_RacingConnection)
            racing.row_factory = sqlite3.Row
            try:

                def commit_redaction():
                    other = sqlite3.connect(db_path)
                    try:
                        other.execute(
                            "UPDATE sessions SET session_goal = 'redacted goal' "
                            "WHERE session_id = 'racing'"
                        )
                        other.commit()
                    finally:
                        other.close()

                scan = scan_transcript(
                    path, prefix_offsets=[search_checkpoint_offset(racing, "racing")]
                )
                racing.execute(
                    "UPDATE sessions SET file_hash = ? WHERE session_id = 'racing'",
                    (scan.sha256,),
                )
                racing.commit()
                racing.race_hook = commit_redaction
                with self.assertRaises(SearchTranscriptReadError):
                    update_session_search_index(
                        racing, "racing", transcript_path=path, scan=scan
                    )
            finally:
                racing.close()

            with get_db(db_path) as conn:
                self.assertEqual(_documents(conn, "racing"), documents)
                self.assertEqual(_checkpoint(conn, "racing"), checkpoint)
                self.assertEqual(_state(conn, "racing")["transcript_status"], "stale")
                self.assertEqual(search_sessions(conn, "redacted goal"), [])


class SearchBackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = _connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _session(self, session_id, *texts, goal=""):
        path = self.root / f"{session_id}.jsonl"
        path.write_bytes(b"".join(_line(_user(text)) for text in texts))
        _insert_session(self.conn, session_id, path=path, goal=goal)
        scan = scan_transcript(path)
        _set_revision(self.conn, session_id, scan)
        return path

    def _age_verification(self, days=8):
        stamp = datetime.now(UTC) - timedelta(days=days)
        set_meta(self.conn, "search_full_verify_at", stamp.isoformat())
        self.conn.commit()

    def test_backfill_records_a_resumable_checkpoint(self):
        path = self._session("a", "alpha one")
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.indexed, stats.errors), (1, 0))
        scan = scan_transcript(path)
        self.assertEqual(_checkpoint(self.conn, "a"), (scan.size, scan.sha256, 1, 0))
        settled = _ids(self.conn, "a")
        with path.open("ab") as handle:
            handle.write(_line(_user("bravo two")))
        _index(self.conn, "a", path)
        ids = _ids(self.conn, "a")
        self.assertEqual({key: ids[key] for key in settled}, settled)

    def test_up_to_date_corpus_hashes_no_rows(self):
        for name in ("a", "b", "c"):
            self._session(name, f"{name} text")
        first = backfill_search_index(self.conn)
        self.assertEqual(first.indexed, 3)
        self.assertEqual(
            get_meta(self.conn, "search_full_verify_version"), str(SEARCH_INDEX_VERSION)
        )
        with mock.patch.object(
            search, "search_metadata_hash", wraps=search.search_metadata_hash
        ) as hashed:
            stats = backfill_search_index(self.conn)
        self.assertEqual(hashed.call_count, 0)
        self.assertEqual((stats.scanned, stats.indexed, stats.deferred), (0, 0, 0))

    def test_metadata_only_change_is_found_and_resumed(self):
        self._session("a", "alpha one", "bravo two", goal="old goal")
        self._session("b", "charlie")
        backfill_search_index(self.conn)
        transcript = {
            key: doc_id
            for key, doc_id in _ids(self.conn, "a").items()
            if key[0].startswith("transcript_")
        }
        self.conn.execute(
            "UPDATE sessions SET session_goal = 'new goal' WHERE session_id = 'a'"
        )
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.scanned, stats.indexed), (1, 1))
        ids = _ids(self.conn, "a")
        self.assertEqual({key: ids[key] for key in transcript}, transcript)
        self.assertTrue(search_sessions(self.conn, "new goal"))
        self.assertEqual(search_sessions(self.conn, "old goal"), [])
        self.assertTrue(_is_current(self.conn, "a"))

    def test_periodic_full_verification_heals_a_trigger_bypass(self):
        self._session("a", "alpha one", goal="old goal")
        backfill_search_index(self.conn)
        self.conn.execute("DROP TRIGGER sessions_search_stale")
        self.conn.execute(
            "UPDATE sessions SET session_goal = 'bypassed goal' WHERE session_id = 'a'"
        )
        # The prefilter trusts the trigger, so a recent verification misses it.
        stats = backfill_search_index(self.conn)
        self.assertEqual(stats.scanned, 0)
        self.assertTrue(search_sessions(self.conn, "old goal"))

        self._age_verification()
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.scanned, stats.indexed), (1, 1))
        self.assertTrue(search_sessions(self.conn, "bypassed goal"))
        self.assertEqual(search_sessions(self.conn, "old goal"), [])

        # A version change also forces a full pass.
        self.conn.execute(
            "UPDATE sessions SET session_goal = 'second bypass' WHERE session_id = 'a'"
        )
        set_meta(self.conn, "search_full_verify_version", "0")
        stats = backfill_search_index(self.conn)
        self.assertEqual(stats.indexed, 1)
        self.assertTrue(search_sessions(self.conn, "second bypass"))

    def test_orphans_are_healed_only_by_the_verification_pass(self):
        self._session("a", "alpha one")
        self._session("gone", "orphan needle")
        backfill_search_index(self.conn)
        self.conn.execute("DROP TRIGGER sessions_search_cleanup")
        self.conn.execute("DELETE FROM sessions WHERE session_id = 'gone'")
        self.assertTrue(_documents(self.conn, "gone"))
        # Orphans are unreachable from search, which joins session_catalog.
        self.assertEqual(search_sessions(self.conn, "orphan needle"), [])

        backfill_search_index(self.conn)
        self.assertTrue(_documents(self.conn, "gone"))
        self.assertIsNotNone(_state(self.conn, "gone"))

        self._age_verification()
        backfill_search_index(self.conn)
        self.assertEqual(_documents(self.conn, "gone"), {})
        self.assertIsNone(_state(self.conn, "gone"))
        self.assertTrue(_documents(self.conn, "a"))
        _assert_fts_consistent(self.conn)

    def test_deadline_stops_after_one_transcript_and_a_later_call_finishes(self):
        names = [f"s{index}" for index in range(5)]
        # One load for all candidates, and one load per batch.
        for chunk in (2000, 2):
            with (
                self.subTest(chunk=chunk),
                mock.patch.object(search, "_BACKFILL_CHUNK", chunk),
            ):
                self.conn.close()
                self.conn = _connect()
                for name in names:
                    self._session(name, f"{name} text")
                expired = time.monotonic() - 1
                # Past its deadline a call still indexes one transcript (so
                # every call makes progress) and then stops, whatever the
                # batch size.
                first = backfill_search_index(self.conn, batch_size=2, deadline=expired)
                self.assertEqual((first.indexed, first.deferred), (1, 4))
                # An interrupted pass is not recorded as a verification.
                self.assertIsNone(get_meta(self.conn, "search_full_verify_at"))
                self.assertFalse(self.conn.in_transaction)

                second = backfill_search_index(
                    self.conn, batch_size=2, deadline=expired
                )
                self.assertEqual((second.indexed, second.deferred), (1, 3))
                final = backfill_search_index(self.conn, batch_size=2)
                self.assertEqual((final.indexed, final.deferred), (3, 0))
                self.assertIsNotNone(get_meta(self.conn, "search_full_verify_at"))
                self.assertTrue(all(_is_current(self.conn, name) for name in names))

    def test_should_stop_ends_backfill_before_any_transcript(self):
        for name in ("s0", "s1", "s2"):
            self._session(name, f"{name} text")
        self.conn.commit()
        stopped = backfill_search_index(self.conn, should_stop=lambda: True)
        self.assertEqual((stopped.indexed, stopped.deferred), (0, 3))
        self.assertIsNone(get_meta(self.conn, "search_full_verify_at"))
        self.assertFalse(self.conn.in_transaction)
        done = backfill_search_index(self.conn)
        self.assertEqual((done.indexed, done.deferred), (3, 0))

    def test_verification_resumes_across_calls_one_chunk_at_a_time(self):
        names = [f"s{index}" for index in range(5)]
        for name in names:
            self._session(name, f"{name} text", goal=f"{name} goal")
        backfill_search_index(self.conn)
        # An orphan between s2 and s3, and two changes the trigger missed.
        self._session("s2a", "orphan needle")
        _index(self.conn, "s2a", self.root / "s2a.jsonl")
        self.conn.execute("DROP TRIGGER sessions_search_cleanup")
        self.conn.execute("DROP TRIGGER sessions_search_stale")
        self.conn.execute("DELETE FROM sessions WHERE session_id = 's2a'")
        for name in ("s0", "s4"):
            self.conn.execute(
                "UPDATE sessions SET session_goal = 'bypassed goal' "
                "WHERE session_id = ?",
                (name,),
            )
        self._age_verification()
        aged = get_meta(self.conn, "search_full_verify_at")
        expired = time.monotonic() - 1

        with mock.patch.object(search, "_BACKFILL_CHUNK", 2):
            first = backfill_search_index(self.conn, deadline=expired)
            self.assertEqual((first.scanned, first.indexed), (2, 1))
            cursor = f"{SEARCH_INDEX_VERSION}:s1"
            self.assertEqual(get_meta(self.conn, "search_full_verify_cursor"), cursor)
            self.assertTrue(_documents(self.conn, "s2a"))

            second = backfill_search_index(self.conn, deadline=expired)
            self.assertEqual((second.scanned, second.indexed), (2, 0))
            self.assertEqual(_documents(self.conn, "s2a"), {})
            self.assertIsNone(_state(self.conn, "s2a"))
            self.assertEqual(get_meta(self.conn, "search_full_verify_at"), aged)

            third = backfill_search_index(self.conn, deadline=expired)
            self.assertEqual((third.scanned, third.indexed), (1, 1))
            self.assertIsNone(get_meta(self.conn, "search_full_verify_cursor"))
            self.assertNotEqual(get_meta(self.conn, "search_full_verify_at"), aged)

            fourth = backfill_search_index(self.conn, deadline=expired)
            self.assertEqual(fourth.scanned, 0)
        self.assertEqual(
            {row["session_id"] for row in search_sessions(self.conn, "bypassed goal")},
            {"s0", "s4"},
        )
        self.assertTrue(all(_is_current(self.conn, name) for name in names))
        _assert_fts_consistent(self.conn)

    def test_missing_transcript_is_recorded_without_a_checkpoint(self):
        path = self._session("a", "alpha one", goal="kept goal")
        path.unlink()
        stats = backfill_search_index(self.conn)
        self.assertEqual(stats.missing, 1)
        self.assertEqual(_state(self.conn, "a")["transcript_status"], "missing")
        self.assertEqual(_checkpoint(self.conn, "a"), (None, None, None, None))
        self.assertTrue(search_sessions(self.conn, "kept goal"))

    def test_indexed_text_outlives_the_transcript(self):
        path = self._session("a", "alpha needle", goal="old goal")
        self._session("b", "bravo")
        backfill_search_index(self.conn)
        path.unlink()
        self.conn.execute("UPDATE sessions SET session_goal = 'new goal'")
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.missing, stats.indexed), (1, 1))
        for phrase in ("alpha needle", "new goal"):
            found = {row["session_id"] for row in search_sessions(self.conn, phrase)}
            self.assertIn("a", found)
        self.assertEqual(search_sessions(self.conn, "old goal"), [])
        _assert_fts_consistent(self.conn)

        # Later runs and a verification pass leave it alone.
        settled = _ids(self.conn, "a")
        self._age_verification()
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.missing, stats.indexed), (0, 0))
        self.assertEqual(_ids(self.conn, "a"), settled)

        # A transcript that comes back with an append is indexed again.
        path.write_bytes(
            _line(_user("alpha needle")) + _line(_user("charlie returned"))
        )
        _set_revision(self.conn, "a", scan_transcript(path))
        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.missing, stats.indexed), (0, 1))
        self.assertTrue(search_sessions(self.conn, "charlie returned"))
        self.assertTrue(search_sessions(self.conn, "alpha needle"))
        self.assertTrue(_is_current(self.conn, "a"))

    def test_text_of_an_older_revision_is_kept_but_not_searchable(self):
        path = self._session("a", "alpha first", goal="lasting goal")
        backfill_search_index(self.conn)
        first = path.read_bytes()
        path.write_bytes(first + _line(_user("bravo second")))
        _set_revision(self.conn, "a", scan_transcript(path))
        row = search._session_row(self.conn, "a")
        search._record_search_error(self.conn, row, status="error", error="busy")
        path.unlink()
        backfill_search_index(self.conn)
        self.assertEqual(search_sessions(self.conn, "alpha first"), [])
        self.assertTrue(search_sessions(self.conn, "lasting goal"))
        self.assertEqual(_shelved(self.conn, "a"), ["alpha first"])

        # The revision it belongs to makes it searchable again.
        path.write_bytes(first)
        _set_revision(self.conn, "a", scan_transcript(path))
        path.unlink()
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "alpha first"))
        self.assertEqual(_shelved(self.conn, "a"), [])

    def _reset(self):
        set_meta(self.conn, "search_fts_generation", "0")
        self.conn.commit()
        migrate_db(self.conn)

    def test_an_older_file_that_comes_back_replaces_nothing(self):
        path = self._session("a", "alpha first")
        backfill_search_index(self.conn)
        first = path.read_bytes()
        path.write_bytes(_line(_user("bravo second")))
        # Seed the later revision directly. Backfill cannot replace an unrelated one.
        _index(self.conn, "a", path)
        for prepare in (self._reset, lambda: None, self._reset):
            prepare()
            path.write_bytes(first)
            stats = backfill_search_index(self.conn)
            self.assertEqual((stats.missing, stats.errors), (1, 0))
            self.assertTrue(search_sessions(self.conn, "bravo second"))
            self.assertEqual(search_sessions(self.conn, "alpha first"), [])
            path.unlink()
            backfill_search_index(self.conn)
            self.assertTrue(search_sessions(self.conn, "bravo second"))

        # Once sync has recorded the older file as the session's, it is indexed.
        path.write_bytes(first)
        _index(self.conn, "a", path)
        self.assertTrue(search_sessions(self.conn, "alpha first"))
        self.assertEqual(search_sessions(self.conn, "bravo second"), [])

    def test_a_file_that_grew_since_its_sync_is_indexed_as_it_was_recorded(self):
        path = self._session("a", "alpha first")
        path.write_bytes(path.read_bytes() + _line(_user("bravo later")))
        for goal in ("named", "renamed"):  # Before and after its first index.
            self.conn.execute("UPDATE sessions SET session_goal = ?", (goal,))
            stats = backfill_search_index(self.conn)
            self.assertEqual((stats.indexed, stats.missing), (1, 0))
            for phrase in ("alpha first", goal):
                self.assertTrue(search_sessions(self.conn, phrase))
            self.assertEqual(search_sessions(self.conn, "bravo later"), [])
            self.assertTrue(_is_current(self.conn, "a"))
        _index(self.conn, "a", path)
        for phrase in ("alpha first", "bravo later", "renamed"):
            self.assertTrue(search_sessions(self.conn, phrase))

    def test_a_wrong_recorded_size_does_not_hide_the_recorded_revision(self):
        for name, size in (("a", None), ("b", 3), ("c", 9999)):
            self._session(name, f"{name} needle")
            self.conn.execute(
                "UPDATE sessions SET file_size = ? WHERE session_id = ?", (size, name)
            )
        self.assertEqual(backfill_search_index(self.conn).indexed, 3)
        for name in ("a", "b", "c"):
            self.assertTrue(search_sessions(self.conn, f"{name} needle"))

    def test_a_grown_file_without_a_right_size_still_gives_its_revision(self):
        for number, size in enumerate((None, 0, 1, 9999)):
            path = self._session(f"s{number}", f"needle{number}", "second line")
            path.write_bytes(path.read_bytes() + _line(_user("not recorded yet")))
            self.conn.execute(
                "UPDATE sessions SET file_size = ? WHERE session_id = ?",
                (size, f"s{number}"),
            )
        self.assertEqual(backfill_search_index(self.conn).indexed, 4)
        for number in range(4):
            self.assertTrue(search_sessions(self.conn, f"needle{number}"))
        self.assertEqual(len(search_sessions(self.conn, "second line")), 4)
        self.assertEqual(search_sessions(self.conn, "not recorded yet"), [])

    def test_a_file_rewritten_in_place_after_its_scan_replaces_nothing(self):
        real = search.scan_transcript

        def scan_then_rewrite(scanned, **options):
            found = real(scanned, **options)
            scanned.write_bytes(scanned.read_bytes().replace(b"goodword", b"badxword"))
            return found

        for start in ("new", "on the shelf", "without a checkpoint", "grown"):
            with self.subTest(start):
                path = self._session(start, "first line", "goodword")
                kept = ["first line", "goodword"]
                if start == "new":
                    kept = []
                elif start == "grown":
                    whole = path.read_bytes()
                    path.write_bytes(_line(_user("first line")))
                    _index(self.conn, start, path)
                    path.write_bytes(whole)
                    _set_revision(self.conn, start, scan_transcript(path))
                    kept = ["first line"]
                else:
                    backfill_search_index(self.conn)
                if start == "on the shelf":
                    self._reset()
                elif start == "without a checkpoint":
                    self._as_an_older_logpile_left_it(start)
                with mock.patch.object(search, "scan_transcript", scan_then_rewrite):
                    stats = backfill_search_index(self.conn)
                self.assertGreaterEqual(stats.errors, 1)
                self.assertEqual(search_sessions(self.conn, "badxword"), [])
                self.assertEqual(
                    [*_shelved(self.conn, start), *_texts(self.conn, start)], kept
                )
                path.write_bytes(path.read_bytes().replace(b"badxword", b"goodword"))
                backfill_search_index(self.conn)
                self.assertTrue(_is_current(self.conn, start))
                self.assertEqual(_texts(self.conn, start), ["first line", "goodword"])
                self.assertEqual(_shelved(self.conn, start), [])

    def test_an_older_logpile_finds_no_text_it_would_delete(self):
        """It rewrites every row that isn't complete, with or without a file."""

        def would_rewrite():
            return {
                row[0]
                for row in self.conn.execute(
                    "SELECT session_id FROM session_search_state "
                    "WHERE transcript_status IS NOT 'complete'"
                )
            }

        for name in ("gone", "wrong", "shut"):
            self._session(name, f"{name} needle")
        backfill_search_index(self.conn)
        (self.root / "gone.jsonl").unlink()
        (self.root / "wrong.jsonl").write_bytes(_line(_user("another revision")))
        real = search.scan_transcript

        def scan(path, **options):
            if path.name == "shut.jsonl":
                raise PermissionError("shut")
            return real(path, **options)

        with mock.patch.object(search, "scan_transcript", scan):
            for prepare in (
                lambda: self._as_an_older_logpile_left_it("gone", "wrong", "shut"),
                lambda: self.conn.execute("UPDATE sessions SET session_goal = 'new'"),
                self._reset,
            ):
                prepare()
                for _ in range(2):
                    backfill_search_index(self.conn)
                    self.assertEqual(would_rewrite(), set())
                    for name in ("gone", "wrong", "shut"):
                        self.assertTrue(search_sessions(self.conn, f"{name} needle"))
        # Each is still waiting for its own file, and says why.
        for name, reason in (("gone", "No readable"), ("wrong", "No file at")):
            self.assertIn(reason, _state(self.conn, name)["last_error"])
        self.assertIn("shut", _state(self.conn, "shut")["last_error"])
        backfill_search_index(self.conn)
        self.assertIsNone(_state(self.conn, "shut")["last_error"])

    def test_a_backfill_counts_the_files_that_search_has_not_confirmed(self):
        names = "abcdef"
        paths = [self._session(name, f"{name} needle") for name in names]
        backfill_search_index(self.conn)
        for path in paths[:2]:
            path.unlink()
        self._as_an_older_logpile_left_it(*names)
        paths[2].write_bytes(_line(_user("another revision")))
        with mock.patch.object(search, "_BACKFILL_CHUNK", 2):
            turns = [backfill_search_index(self.conn) for _ in range(4)]
        # The file of c isn't its recorded revision, however often it is read.
        self.assertEqual([turn.unconfirmed for turn in turns], [4, 3, 1, 1])
        self.assertEqual([turn.deferred for turn in turns], [0, 0, 0, 0])
        # Those whose file is gone cost nothing more.
        self.assertEqual((turns[3].indexed, turns[3].missing), (0, 0))
        stopped = backfill_search_index(self.conn, should_stop=lambda: True)
        self.assertIsNone(stopped.unconfirmed)

    def test_a_failed_try_or_an_absent_disk_hides_no_unconfirmed_file(self):
        """The owner moves files once none is left to confirm, so none may hide."""
        names = "abcdef"
        for name in names:
            self._session(name, f"{name} needle")
        backfill_search_index(self.conn)
        self._as_an_older_logpile_left_it(*names)
        self.conn.execute(
            "UPDATE session_search_documents SET transcript_text = 'wrong' "
            "WHERE session_id = 'a' AND transcript_text IS NOT NULL"
        )
        self.conn.commit()
        with mock.patch.object(search, "_BACKFILL_CHUNK", 2):
            with mock.patch.object(
                search, "scan_transcript", side_effect=PermissionError("shut")
            ):
                first = backfill_search_index(self.conn)
            self.assertEqual((first.errors, first.unconfirmed), (2, 6))
            # The weekly check runs while the disk with the files is away.
            self._age_verification()
            away = self.root.with_name("away")
            self.root.rename(away)
            self.assertEqual(backfill_search_index(self.conn).unconfirmed, 0)
            away.rename(self.root)
            left = [backfill_search_index(self.conn).unconfirmed for _ in range(3)]
        self.assertEqual(left, [4, 2, 0])
        self.assertTrue(search_sessions(self.conn, "a needle"))
        self.assertEqual(search_sessions(self.conn, "wrong"), [])

    def test_shelved_text_is_never_settled_as_missing(self):
        path = self._session("b", "b needle")
        backfill_search_index(self.conn)
        path.unlink()
        self._reset()
        # An older Logpile's backfill comes first and finds no file.
        self.conn.execute(
            "INSERT INTO session_search_state (session_id, search_version, "
            "file_hash, metadata_hash, transcript_status, indexed_at) "
            "SELECT session_id, ?, file_hash, ?, 'missing', '' FROM sessions",
            (
                search.SEARCH_INDEX_VERSION,
                search.search_metadata_hash(search._session_row(self.conn, "b")),
            ),
        )
        self.conn.commit()
        self.assertEqual(search_sessions(self.conn, "b needle"), [])
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "b needle"))

    def test_an_unreadable_file_hides_no_session_without_text(self):
        self._session("a", goal="lasting goal")
        backfill_search_index(self.conn)
        self._as_an_older_logpile_left_it("a")
        self.conn.execute("UPDATE sessions SET session_goal = 'lasting aim'")
        with mock.patch.object(
            search, "scan_transcript", side_effect=PermissionError("shut")
        ):
            self.assertEqual(backfill_search_index(self.conn).errors, 1)
            self.assertTrue(search_sessions(self.conn, "lasting aim"))
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)

    def test_a_turn_that_finds_nothing_new_writes_nothing(self):
        self._session("wrong", "one").write_bytes(_line(_user("two")))
        self._session("shut", "three")
        real = search.scan_transcript

        def scan(path, **options):
            if path.name == "shut.jsonl":
                raise PermissionError("shut")
            return real(path, **options)

        with mock.patch.object(search, "scan_transcript", scan):
            first = backfill_search_index(self.conn)
            stamps = [_state(self.conn, n)["indexed_at"] for n in ("wrong", "shut")]
            before = self.conn.total_changes
            again = backfill_search_index(self.conn)
        for turn in (first, again):
            self.assertEqual((turn.missing, turn.errors), (1, 1))
        # Only the turn's own cursor.
        self.assertLessEqual(self.conn.total_changes - before, 1)
        self.assertEqual(
            [_state(self.conn, n)["indexed_at"] for n in ("wrong", "shut")], stamps
        )

    def test_an_error_makes_no_unproven_checkpoint_usable(self):
        path = self._session("a", "a needle")
        backfill_search_index(self.conn)
        self.conn.execute("UPDATE sessions SET file_hash = 'f' || file_hash")
        self.conn.execute(
            "UPDATE session_search_state SET transcript_status = 'complete', "
            "last_error = ?",
            (search._NOT_COMPARED,),
        )
        row = search._session_row(self.conn, "a")
        search._record_search_error(self.conn, row, status="error", error="busy")
        offset = path.stat().st_size
        self.assertEqual(_checkpoint(self.conn, "a")[:2], (offset, None))
        with path.open("ab") as stream:
            stream.write(_line(_user("new tail")))
        scan = scan_transcript(path, prefix_offsets=[offset])
        self.assertIsNone(search._resumable_checkpoint(self.conn, "a", scan))

    def test_a_reviewed_copy_of_the_same_bytes_replaces_doubtful_text(self):
        """A copy with other bytes, a redacted one say, replaces no kept text."""
        copies = {}
        for name in ("same", "redacted"):
            path = self._session(name, f"{name} needle")
            copies[name] = path.read_bytes()
        copies["redacted"] = _line(_user("redacted"))
        backfill_search_index(self.conn)
        self.conn.execute(
            "UPDATE session_search_documents SET transcript_text = 'wrong' "
            "WHERE session_id = 'same' AND transcript_text IS NOT NULL"
        )
        self._as_an_older_logpile_left_it("same", "redacted")

        def artifact(row, *, shared_dir):
            return _public_copy(copies[row["session_id"]])

        for name, content in copies.items():
            self.conn.execute(
                "UPDATE sessions SET visibility = 'public', reviewed_sha256 = ? "
                "WHERE session_id = ?",
                (hashlib.sha256(content).hexdigest(), name),
            )
            with mock.patch("logpile.publish.open_verified_public_artifact", artifact):
                search.replace_session_search_index(
                    self.conn, name, transcript_path=None, shared_dir=self.root
                )
            (self.root / f"{name}.jsonl").unlink()
        self.assertEqual(_shelved(self.conn, "same"), [])
        self.conn.execute(
            "UPDATE sessions SET visibility = 'private', reviewed_sha256 = NULL"
        )
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "same needle"))
        self.assertEqual(search_sessions(self.conn, "wrong"), [])
        self.assertTrue(search_sessions(self.conn, "redacted needle"))

    def test_a_file_may_move_only_once_its_very_bytes_were_indexed(self):
        def answers(*names):
            self.conn.commit()
            here = list(self.root.rglob("*.jsonl"))
            return dict(search.may_move_files(self.conn, names, here))

        names = (
            *("fine", "grown", "gone", "public", "short", "alone", "shut"),
            *("copied", "older copy", "linked", "hard link", "torn", "side"),
        )
        paths = {name: self._session(name, f"{name} needle") for name in names}
        # A side chain in a file of its own has an id from inside the file.
        paths["side"] = paths["side"].rename(self.root / "another name.jsonl")
        self.conn.execute(
            "UPDATE sessions SET source_path = ? WHERE session_id = 'side'",
            (str(paths["side"]),),
        )
        # Two sessions with one file, of which one was never recorded as it is.
        shared = self.root / "shared"
        for name in ("alone", "twin", "other"):
            (shared / name).mkdir(parents=True)
            copy = shared / name / f"{name}.jsonl"
            copy.write_bytes(paths["alone"].read_bytes())
            if name != "alone":
                _insert_session(self.conn, name, path=copy)
        self.conn.execute(
            "UPDATE sessions SET shared_path = ? WHERE session_id IN ('alone', 'other')",
            (str(paths["alone"]),),
        )
        _set_revision(self.conn, "twin", scan_transcript(copy))
        # A last line without its end is indexed all the same.
        paths["torn"].write_bytes(paths["torn"].read_bytes() + b'{"type": "x"}')
        _set_revision(self.conn, "torn", scan_transcript(paths["torn"]))
        set_meta(self.conn, "search_text_rechecked", None)
        with self.assertRaisesRegex(ValueError, "not been upgraded"):
            answers("fine")
        migrate_db(self.conn)
        self.assertEqual(answers("fine"), {"fine": search._UNCONFIRMED})
        backfill_search_index(self.conn)
        good = ("fine", "copied", "torn", "older copy", "linked")
        self.assertEqual(answers(*good), dict.fromkeys(good))

        with paths["grown"].open("ab") as handle:
            handle.write(_line(_user("not recorded yet")))
        paths["gone"].unlink()
        self.conn.execute(
            "UPDATE sessions SET visibility = 'public' WHERE session_id = 'public'"
        )
        self.conn.execute(
            "UPDATE sessions SET file_hash = substr(file_hash, 1, 16) "
            "WHERE session_id = 'short'"
        )
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "copied.jsonl").write_bytes(paths["copied"].read_bytes())
        (elsewhere / "older copy.jsonl").write_bytes(_line(_user("older")))
        (elsewhere / "a name.jsonl").symlink_to(paths["linked"])
        (elsewhere / "b name").hardlink_to(paths["hard link"])
        self.conn.commit()
        paths["shut"].chmod(0)
        found = answers(*names, "twin", "nobody")
        paths["shut"].chmod(0o600)
        self.assertEqual(list(found), [*names, "twin", "nobody"])
        for name, reason in {
            "grown": "its file has other bytes",
            "gone": "no file here",
            "public": "public",
            "short": "no full hash",
            "alone": "shares its file",
            "shut": "can't be read",
            "older copy": "another file with its id",
            "linked": "a link leads",
            "hard link": "a link leads",
            "nobody": "not in the index",
            "side": "its id isn't its file's name",
        }.items():
            self.assertIn(reason, found.pop(name) or "yes", name)
        self.assertEqual(found, dict.fromkeys(("fine", "copied", "torn", "twin")))

        # What an older Logpile indexed counts for nothing until it was compared.
        self._as_an_older_logpile_left_it("fine", "gone")
        self.assertEqual(
            answers("fine", "gone"),
            {
                "fine": search._UNCONFIRMED,
                "gone": f"no file here; {search._UNCONFIRMED}",
            },
        )

    def test_text_that_an_older_logpile_wrote_afterwards_is_not_trusted(self):
        """It may index an older copy of a file under the newer one's hash."""
        path = self._session("a", "first")
        older = scan_transcript(path)
        with path.open("ab") as handle:
            handle.write(_line(_user("second")))
        _set_revision(self.conn, "a", scan_transcript(path))
        backfill_search_index(self.conn)
        self.assertEqual(
            dict(search.may_move_files(self.conn, ["a"], [path])), {"a": None}
        )
        self.conn.execute(
            "UPDATE session_search_state SET transcript_offset = ?, "
            "transcript_prefix_sha256 = ?",
            (older.line_end, older.line_end_sha256),
        )
        self.conn.commit()
        self.assertEqual(
            dict(search.may_move_files(self.conn, ["a"], [path])),
            {"a": search._UNCONFIRMED},
        )

    def test_after_a_yes_a_whole_sync_keeps_the_text(self):
        """A sync that finds a file gone takes another one with the same id."""
        with tempfile.TemporaryDirectory() as td:
            home, shared, db = (Path(td) / name for name in ("home", "shared", "x.db"))
            projects = home / ".claude" / "projects"
            older, newer = (projects / name / "s1.jsonl" for name in "AB")
            for path, texts in ((older, ["apple"]), (newer, ["apple", "newerword"])):
                path.parent.mkdir(parents=True)
                path.write_bytes(b"".join(_line(_user(text)) for text in texts))
            os.utime(older, (1_700_000_000, 1_700_000_000))

            def sync():
                with contextlib.redirect_stderr(io.StringIO()):
                    sync_sessions(shared, db, "alice", "machine-1", home)

            def ask():
                with mock.patch.object(Path, "home", return_value=home):
                    return CliRunner().invoke(cli, ["may-move", "s1", "--db", str(db)])

            sync()
            self.assertIn("another file with its id", ask().output)
            older.write_bytes(newer.read_bytes())
            os.utime(older, (1_700_000_000, 1_700_000_000))
            self.assertEqual((ask().output, ask().exit_code), ("s1\tyes\n", 0))
            # In a folder that can't be listed there may be another copy.
            (projects / "C").mkdir(mode=0)
            self.assertEqual(ask().exit_code, 1)
            self.assertNotIn("yes", ask().output)
            self.assertNotIn(str(home), ask().output)
            (projects / "C").rmdir()
            with contextlib.closing(sqlite3.connect(db)) as conn:
                (copy,) = conn.execute("SELECT shared_path FROM sessions").fetchone()
            for leaves in ([newer, Path(copy)], [older]):
                for path in leaves:
                    path.unlink()
                for _ in range(2):
                    sync()
                with contextlib.closing(sqlite3.connect(db)) as conn:
                    conn.row_factory = sqlite3.Row
                    self.assertTrue(search_sessions(conn, "newerword"))

    def test_the_command_says_yes_or_no_and_changes_nothing(self):
        self._session("one", "one needle")
        self._session("two", "two needle")
        backfill_search_index(self.conn)
        (self.root / "two.jsonl").write_bytes(_line(_user("another")))
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "a #1.db"
            with contextlib.closing(sqlite3.connect(db)) as copy:
                self.conn.commit()
                self.conn.backup(copy)
            before = db.read_bytes()

            def ask(*args, **options):
                with mock.patch.object(Path, "home", return_value=Path(td)):
                    return CliRunner().invoke(
                        cli, ["may-move", *args, "--db", str(db)], **options
                    )

            yes = ask("one")
            self.assertEqual((yes.exit_code, yes.output), (0, "one\tyes\n"))
            both = ask("-", input="one\ntwo\n")
            self.assertEqual(both.exit_code, 1)
            self.assertEqual(both.output.splitlines()[0], "one\tyes")
            self.assertTrue(both.output.splitlines()[1].startswith("two\tno\tits file"))
            self.assertEqual(db.read_bytes(), before)
            self.assertNotIn("needle", both.output)
            # An empty variable in a script must never look like a yes.
            for args, given in (
                ([""], None),
                (["-"], ""),
                (["-"], "one\n\ntwo\n"),
                (["one\tyes"], None),
                ([" "], None),
            ):
                odd = ask(*args, input=given)
                self.assertEqual(odd.exit_code, 2, args)
                self.assertNotIn("yes\n", odd.output)
            self.assertEqual(ask("one", "").exit_code, 2)
            with contextlib.closing(sqlite3.connect(db)) as copy:
                copy.execute(
                    "DELETE FROM logpile_meta WHERE key = 'search_text_rechecked'"
                )
                copy.commit()
            refused = ask("one")
            self.assertEqual(refused.exit_code, 1)
            self.assertNotIn("yes", refused.output)
            self.assertEqual(ask("one", "--db", f"{db}.none").exit_code, 1)
            self.assertFalse(Path(f"{db}.none").exists())

    def test_a_session_made_public_just_before_its_turn_stops_nothing(self):
        for name in ("a", "b"):
            self._session(name, f"{name} needle").unlink()
        real = search._transcript_paths

        def publish_then_look(row):
            self.conn.execute(
                "UPDATE sessions SET visibility = 'public' WHERE session_id = 'a'"
            )
            return real(row)

        with mock.patch.object(search, "_transcript_paths", publish_then_look):
            stats = backfill_search_index(self.conn)
        self.assertEqual((stats.errors, stats.missing), (1, 1))
        self.assertEqual(_state(self.conn, "a")["transcript_status"], "error")

    def _as_an_older_logpile_left_it(self, *session_ids):
        """Complete, under the recorded hash, with no checkpoint to prove it."""
        for session_id in session_ids:
            self.conn.execute(
                "UPDATE session_search_state SET transcript_offset = NULL, "
                "transcript_prefix_sha256 = NULL, user_chunks = NULL, "
                "assistant_chunks = NULL WHERE session_id = ?",
                (session_id,),
            )
        set_meta(self.conn, "search_text_rechecked", None)
        self.conn.commit()
        migrate_db(self.conn)

    def test_an_upgrade_compares_unproven_text_with_its_file_once(self):
        for name in ("gone", "proven", "same", "wrong"):
            self._session(name, f"{name} needle")
        backfill_search_index(self.conn)
        for name in ("wrong", "gone"):
            self.conn.execute(
                "UPDATE session_search_documents SET transcript_text = ? "
                "WHERE session_id = ? AND transcript_text IS NOT NULL",
                (f"{name} older text", name),
            )
        gone = self.root / "gone.jsonl"
        content = gone.read_bytes()
        gone.unlink()
        before = {name: _ids(self.conn, name) for name in ("proven", "same")}
        self._as_an_older_logpile_left_it("gone", "same", "wrong")
        self.assertTrue(_is_current(self.conn, "proven"))
        # Nothing stops being searchable in the meantime.
        for phrase in ("same needle", "wrong older text", "gone older text"):
            self.assertTrue(search_sessions(self.conn, phrase))

        stats = backfill_search_index(self.conn)
        self.assertEqual((stats.indexed, stats.missing, stats.errors), (2, 1, 0))
        for name in ("proven", "same", "wrong"):
            self.assertTrue(search_sessions(self.conn, f"{name} needle"), name)
            self.assertTrue(_is_current(self.conn, name))
        self.assertEqual(search_sessions(self.conn, "wrong older text"), [])
        # Text that was right all along is not written again.
        for name, ids in before.items():
            self.assertEqual(_ids(self.conn, name), ids)
        # Without a file, the text stays as it is, and costs nothing more.
        self.assertTrue(search_sessions(self.conn, "gone older text"))
        self.assertEqual(backfill_search_index(self.conn).indexed, 0)
        gone.write_bytes(content)
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)
        self.assertTrue(search_sessions(self.conn, "gone needle"))
        self.assertEqual(search_sessions(self.conn, "gone older text"), [])
        _assert_fts_consistent(self.conn)

        # The comparison happens once.
        migrate_db(self.conn)
        self.assertEqual(backfill_search_index(self.conn).indexed, 0)

    def test_an_upgrade_and_a_reset_together_still_compare_the_text(self):
        path = self._session("a", "alpha recorded")
        content = path.read_bytes()
        backfill_search_index(self.conn)
        self.conn.execute(
            "UPDATE session_search_documents SET transcript_text = 'bravo stale' "
            "WHERE transcript_text IS NOT NULL"
        )
        path.unlink()
        self._as_an_older_logpile_left_it("a")
        self._reset()
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "bravo stale"))
        path.write_bytes(content)
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "alpha recorded"))
        self.assertEqual(search_sessions(self.conn, "bravo stale"), [])

    def test_waiting_sessions_take_turns_however_many_there_are(self):
        contents = {}
        for name in "abcdefg":
            path = self._session(name, f"{name} needle")
            contents[path] = path.read_bytes()
            path.unlink()
        backfill_search_index(self.conn)
        for path, content in contents.items():
            path.write_bytes(content)
        with mock.patch.object(search, "_BACKFILL_CHUNK", 3):
            turns = [backfill_search_index(self.conn) for _ in range(3)]
        self.assertEqual([turn.indexed for turn in turns], [3, 3, 1])
        # Those past a call's turn weren't cut off by its deadline.
        self.assertEqual([turn.deferred for turn in turns], [0, 0, 0])
        for name in "abcdefg":
            self.assertTrue(_is_current(self.conn, name))

    def test_an_upgrade_reads_the_right_file_beside_a_stale_copy(self):
        self._session("a", "alpha recorded")
        stale = self.root / "stale.jsonl"
        stale.write_bytes(_line(_user("bravo stale")))
        backfill_search_index(self.conn)
        self.conn.execute("UPDATE sessions SET shared_path = ?", (str(stale),))
        # An older Logpile read the copy and recorded the session's own hash.
        self.conn.execute(
            "UPDATE session_search_documents SET transcript_text = 'bravo stale'"
        )
        found = scan_transcript(stale)
        self.conn.execute(
            "UPDATE session_search_state SET transcript_offset = ?, "
            "transcript_prefix_sha256 = ?",
            (found.line_end, found.line_end_sha256),
        )
        self._as_an_older_logpile_left_it()
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)
        self.assertTrue(search_sessions(self.conn, "alpha recorded"))
        self.assertEqual(search_sessions(self.conn, "bravo stale"), [])

    def test_files_that_cannot_be_used_keep_no_other_session_waiting(self):
        for name in ("a", "b"):
            path = self._session(name, f"{name} first")
            older = path.read_bytes()
            path.write_bytes(_line(_user(f"{name} second")))
            _set_revision(self.conn, name, scan_transcript(path))
            backfill_search_index(self.conn)
            path.write_bytes(older)
        self.conn.execute("UPDATE sessions SET session_goal = 'renamed'")
        expired = time.monotonic() - 1
        for _ in range(3):
            backfill_search_index(self.conn, deadline=expired)
        self._session("c", "charlie new")
        stats = backfill_search_index(self.conn, deadline=expired)
        self.assertEqual((stats.indexed, stats.deferred), (1, 2))
        self.assertTrue(search_sessions(self.conn, "charlie new"))
        # They take turns, and neither holds up a due verification.
        for name in ("a", "b"):
            path = self.root / f"{name}.jsonl"
            path.write_bytes(_line(_user(f"{name} second")))
        for _ in range(2):
            backfill_search_index(self.conn, deadline=expired)
        self.assertTrue(all(_is_current(self.conn, name) for name in ("a", "b", "c")))

    def test_a_verification_ends_beside_files_that_cannot_be_used(self):
        for name in ("a", "b", "c", "d"):
            path = self._session(name, f"{name} text")
            path.write_bytes(_line(_user("another revision")))
        backfill_search_index(self.conn)
        self._age_verification()
        aged = get_meta(self.conn, "search_full_verify_at")
        for _ in range(5):
            backfill_search_index(self.conn, deadline=time.monotonic() - 1)
        self.assertNotEqual(get_meta(self.conn, "search_full_verify_at"), aged)

    def test_a_stale_copy_does_not_hide_the_source(self):
        path = self._session("a", "alpha recorded")
        stale = self.root / "stale.jsonl"
        stale.write_bytes(_line(_user("bravo stale")))
        self.conn.execute("UPDATE sessions SET shared_path = ?", (str(stale),))
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)
        self.assertTrue(search_sessions(self.conn, "alpha recorded"))
        self.assertEqual(search_sessions(self.conn, "bravo stale"), [])

        # Nor does one that cannot be read.
        self._reset()
        real = search.scan_transcript

        def scan(path, **options):
            if path == stale:
                raise OSError("busy")
            return real(path, **options)

        with mock.patch.object(search, "scan_transcript", scan):
            stats = backfill_search_index(self.conn)
        self.assertEqual((stats.indexed, stats.errors), (1, 0))
        self.assertTrue(search_sessions(self.conn, "alpha recorded"))
        self.assertTrue(path.exists())

    def test_a_session_without_a_hash_keeps_the_text_it_has(self):
        path = self._session("a", "alpha first")
        older = path.read_bytes()
        path.write_bytes(_line(_user("bravo second")))
        self.conn.execute("UPDATE sessions SET file_hash = NULL, file_size = NULL")
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)
        path.write_bytes(older)
        for prepare in (
            self._reset,
            lambda: self.conn.execute("UPDATE sessions SET session_goal = 'renamed'"),
            self._reset,
        ):
            prepare()
            backfill_search_index(self.conn)
            self.assertTrue(search_sessions(self.conn, "bravo second"))
            self.assertEqual(search_sessions(self.conn, "alpha first"), [])
            self.assertEqual(backfill_search_index(self.conn).scanned, 0)
        _index(self.conn, "a", path)
        self.assertTrue(search_sessions(self.conn, "alpha first"))
        self.assertEqual(search_sessions(self.conn, "bravo second"), [])

    def test_an_old_sixteen_character_hash_names_the_same_revision(self):
        path = self._session("a", "alpha first")
        backfill_search_index(self.conn)
        self.conn.execute("UPDATE sessions SET file_hash = substr(file_hash, 1, 16)")
        self.assertEqual(backfill_search_index(self.conn).indexed, 1)
        self.conn.execute(
            "UPDATE sessions SET file_hash = ?", (scan_transcript(path).sha256,)
        )
        path.unlink()
        backfill_search_index(self.conn)
        self.assertTrue(search_sessions(self.conn, "alpha first"))

    def test_an_upgrade_distrusts_the_revision_an_old_error_recorded(self):
        for session_id in ("other", "same"):
            self._session(session_id, f"{session_id} needle")
        # A last line without its end is indexed past the checkpoint, so even a
        # checkpoint that matches the new hash proves nothing about the text.
        with (self.root / "other.jsonl").open("ab") as handle:
            handle.write(_line(_user("other tail")).rstrip())
        _set_revision(self.conn, "other", scan_transcript(self.root / "other.jsonl"))
        backfill_search_index(self.conn)
        path = self.root / "other.jsonl"
        path.write_bytes(_line(_user("other needle")))
        _set_revision(self.conn, "other", scan_transcript(path))
        # What an older Logpile left after a failed read.
        self.conn.execute(
            "UPDATE session_search_state SET transcript_status = 'error', "
            "last_error = 'busy', file_hash = (SELECT file_hash FROM sessions "
            "WHERE sessions.session_id = session_search_state.session_id)"
        )
        set_meta(self.conn, "search_text_revisions_tracked", None)
        self.conn.commit()
        path.unlink()
        for prepare in (lambda: migrate_db(self.conn), self._reset, self._reset):
            prepare()
            backfill_search_index(self.conn)
            self.assertEqual(search_sessions(self.conn, "other tail"), [])
            self.assertEqual(
                _shelved(self.conn, "other"), ["other needle", "other tail"]
            )
            # This one's file is still there to read again.
            self.assertTrue(search_sessions(self.conn, "same needle"))

    def test_deleted_and_orphaned_sessions_leave_nothing_on_the_shelf(self):
        for session_id in ("a", "b"):
            self._session(session_id, f"{session_id} text").unlink()
            self.conn.execute(
                "INSERT INTO session_search_shelf (shelf_key, field_label, "
                "chunk_index, transcript_text) VALUES (?, 'transcript_user', 0, 'x')",
                (f"key {session_id}",),
            )
            self.conn.execute(
                "INSERT INTO session_search_shelf_state VALUES (?, ?, 'old')",
                (f"key {session_id}", session_id),
            )
        self.conn.execute("DELETE FROM sessions WHERE session_id = 'a'")
        self.assertEqual(_shelved(self.conn, "a"), [])
        self.conn.execute("DROP TRIGGER sessions_search_cleanup")
        self.conn.execute("DELETE FROM sessions WHERE session_id = 'b'")
        self.assertEqual(_shelved(self.conn, "b"), ["x"])
        backfill_search_index(self.conn)
        self.assertEqual(_shelved(self.conn, "b"), [])

    def test_a_reset_copies_no_text_and_the_cleanup_trigger_is_upgraded(self):
        for index in range(3):
            self._session(f"s{index}", f"text {index}")
        backfill_search_index(self.conn)
        self.conn.execute("DROP TRIGGER sessions_search_cleanup")
        self.conn.execute(
            "CREATE TRIGGER sessions_search_cleanup AFTER DELETE ON sessions BEGIN "
            "DELETE FROM session_search_state WHERE session_id = old.session_id; END"
        )
        set_meta(self.conn, "search_fts_generation", "0")
        self.conn.commit()
        with mock.patch.object(search, "_shelve_text") as copied:
            migrate_db(self.conn)
        copied.assert_not_called()
        self.assertEqual(_shelved(self.conn, "s1"), ["text 1"])
        self.conn.execute("DELETE FROM sessions WHERE session_id = 's1'")
        self.assertEqual(_shelved(self.conn, "s1"), [])


RETENTION_STEPS = st.lists(
    st.sampled_from(
        [
            "edit",
            "edit and lose",
            "lose",
            "return",
            "older file",
            "grow",
            "retitle",
            "error",
            "publish",
            "unpublish",
            "reset",
            "stopped reset",
            "index",
            "index",
            "index",
        ]
    ),
    max_size=14,
)


class TextRetentionPropertyTests(unittest.TestCase):
    """Whatever happens to its file, a session's text survives.

    It is searchable exactly while it belongs to the session's recorded
    revision, and it goes only when the file of that revision is indexed.
    """

    @settings(
        max_examples=300,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(steps=RETENTION_STEPS)
    def test_no_step_loses_the_only_text(self, steps):
        with tempfile.TemporaryDirectory() as td:
            self._run(Path(td), steps)

    def _run(self, root, steps):
        conn = _connect()
        path = root / "a.jsonl"
        revision = 0
        # The text the index must still hold, by revision, and what it shows.
        held, shown = {}, None

        def public():
            # A migration turns a public session without a review record back.
            return bool(
                conn.execute(
                    "SELECT 1 FROM sessions WHERE visibility = 'public'"
                ).fetchone()
            )

        def write(number):
            path.write_bytes(_line(_user(f"needle revision{number}")))

        def redacted(number):
            return f"redacted revision{number}"

        def edit():
            write(revision)
            reviewed = hashlib.sha256(_line(_user(redacted(revision)))).hexdigest()
            _set_revision(conn, "a", scan_transcript(path), reviewed_sha256=reviewed)

        def artifact(row, *, shared_dir):
            return _public_copy(_line(_user(redacted(revision))))

        def index():
            nonlocal shown
            prior = (_state(conn, "a") or {}).get("file_hash")
            own = f"needle revision{revision}"
            available = path.exists() and own in path.read_text()
            with mock.patch("logpile.publish.open_verified_public_artifact", artifact):
                stats = backfill_search_index(conn, shared_dir=root)
            # Each edit in this model rewrites the first line. None extends
            # the recorded revision, so a backfill must keep the old text.
            if (
                not public()
                and available
                and prior
                and prior != hashlib.sha256(_line(_user(own))).hexdigest()
            ):
                self.assertEqual(stats.errors, 1)
                self.assertEqual(_state(conn, "a")["file_hash"], prior)
                shown = None
                return
            self.assertEqual(stats.errors, 0)
            if public():
                shown = redacted(revision)
                held.setdefault(revision, shown)
                return
            if available:
                held.clear()
                held[revision] = own
            shown = held.get(revision)

        def reset():
            set_meta(conn, "search_fts_generation", "0")
            conn.commit()
            migrate_db(conn)

        def may_move():
            conn.commit()
            return dict(search.may_move_files(conn, ["a"], [path]))["a"] is None

        def kept():
            return {
                row[0]
                for table in ("session_search_documents", "session_search_shelf")
                for row in conn.execute(
                    f"SELECT transcript_text FROM {table} "
                    "WHERE transcript_text IS NOT NULL"
                )
            }

        _insert_session(conn, "a", path=path, goal="goal 0")
        edit()
        for number, step in enumerate([*steps, "index"]):
            if step in ("edit", "edit and lose"):
                revision += 1
                edit()
            if step in ("lose", "edit and lose"):
                path.unlink(missing_ok=True)
            elif step == "return":
                edit()
            elif step == "older file":
                write(max(0, revision - 1))
            elif step == "grow" and path.exists():
                with path.open("ab") as handle:
                    handle.write(_line(_user("not recorded yet")))
            elif step == "retitle":
                conn.execute(
                    "UPDATE sessions SET session_goal = ?", (f"goal {number}",)
                )
            elif step == "error":
                row = search._session_row(conn, "a")
                search._record_search_error(conn, row, status="error", error="x")
            elif step in ("publish", "unpublish"):
                conn.execute(
                    "UPDATE sessions SET visibility = ?, publication_state = 'reviewed'",
                    ("public" if step == "publish" else "private",),
                )
            elif step == "reset":
                reset()
            elif step == "stopped reset":
                for stop in (
                    "logpile.search.shelve_all_search_text",
                    "logpile.search.ensure_search_checkpoint_columns",
                ):
                    with (
                        mock.patch(stop, side_effect=KeyboardInterrupt),
                        self.assertRaises(KeyboardInterrupt),
                    ):
                        reset()
                    conn.rollback()
                migrate_db(conn)
            elif step == "index":
                index()
            self.assertLessEqual(set(held.values()), kept(), step)
            if may_move():
                # Search has exactly what a reading of this very file gives.
                texts = search.iter_session_search_text(path, "claudecode")
                self.assertEqual(_texts(conn, "a"), [text for _role, text in texts])

        may_go = may_move()
        if may_go:
            path.unlink()
            index()
        for number in range(revision + 1):
            for text in (
                f"needle revision{number}",
                redacted(number),
                "not recorded yet",
            ):
                found = bool(search_sessions(conn, text))
                self.assertEqual(found, text == shown, text)
        _assert_fts_consistent(conn)
        event(
            f"file {'here' if path.exists() else 'gone'}, public {public()}, "
            f"{len(held)} revisions held, {'might' if may_go else 'must not'} move"
        )


# Mutations applied through ordinary SQL, with every trigger intact.
MUTATIONS = st.lists(
    st.tuples(
        st.integers(0, 3),
        st.sampled_from(
            [
                ("file_hash", "f" * 64),
                ("session_goal", "changed goal"),
                ("session_summary", "changed summary"),
                ("first_user_message", "changed first message"),
                ("repo_name", "changed-repo"),
                ("project", "changed-project"),
                ("source", "codex"),
                ("visibility", "unlisted"),
                ("visibility", "public"),
                ("publication_state", "reviewed"),
                ("reviewed_sha256", "r" * 64),
                ("delete_state", None),
                ("error_state", None),
                ("delete_session", None),
                ("same_value", None),
            ]
        ),
    ),
    max_size=6,
)


class StaleCandidatePropertyTests(unittest.TestCase):
    @settings(max_examples=150, deadline=None)
    @given(mutations=MUTATIONS, extra_sessions=st.integers(0, 2))
    def test_prefilter_selects_exactly_the_stale_rows_while_triggers_hold(
        self, mutations, extra_sessions
    ):
        with tempfile.TemporaryDirectory() as td:
            conn = _connect()
            for index in range(4):
                path = Path(td) / f"s{index}.jsonl"
                path.write_bytes(_line(_user(f"text {index}")))
                _insert_session(conn, f"s{index}", path=path, goal=f"goal {index}")
                _index(conn, f"s{index}", path)
            for index, (column, value) in mutations:
                session_id = f"s{index}"
                if column == "delete_state":
                    conn.execute(
                        "DELETE FROM session_search_state WHERE session_id = ?",
                        (session_id,),
                    )
                elif column == "error_state":
                    row = search._session_row(conn, session_id)
                    if row is not None:
                        search._record_search_error(
                            conn, row, status="error", error="x"
                        )
                elif column == "delete_session":
                    conn.execute(
                        "DELETE FROM sessions WHERE session_id = ?", (session_id,)
                    )
                elif column == "same_value":
                    conn.execute(
                        "UPDATE sessions SET session_goal = session_goal "
                        "WHERE session_id = ?",
                        (session_id,),
                    )
                else:
                    conn.execute(
                        f"UPDATE sessions SET {column} = ? WHERE session_id = ?",
                        (value, session_id),
                    )
            for index in range(extra_sessions):
                _insert_session(conn, f"new{index}")

            stale = {
                row["session_id"]
                for row in conn.execute(search._BACKFILL_ROWS_SQL)
                if not search._state_is_current(row)
            }
            # Exact while the triggers hold: no stale row is missed, and no
            # current row is loaded or hashed.
            self.assertEqual(stale, set(search._stale_candidate_ids(conn)))


class CheckpointSchemaTests(unittest.TestCase):
    def test_columns_are_added_to_a_legacy_state_table_idempotently(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE session_search_state (
                session_id TEXT PRIMARY KEY, search_version INTEGER NOT NULL,
                file_hash TEXT, artifact_hash TEXT, metadata_hash TEXT NOT NULL,
                transcript_status TEXT NOT NULL, last_error TEXT,
                indexed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO session_search_state VALUES "
            "('old', 7, 'h', NULL, 'm', 'complete', NULL, 'now')"
        )
        ensure_search_checkpoint_columns(conn)
        ensure_search_checkpoint_columns(conn)
        columns = [
            row[1] for row in conn.execute("PRAGMA table_info(session_search_state)")
        ]
        for name, _spec in SEARCH_CHECKPOINT_COLUMNS:
            self.assertEqual(columns.count(name), 1)
        self.assertEqual(
            conn.execute(
                "SELECT transcript_offset, user_chunks FROM session_search_state"
            ).fetchone(),
            (None, None),
        )

    def test_migrate_db_adds_the_columns(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "logpile.db"
            init_db(db_path)
            with get_db(db_path) as conn:
                columns = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(session_search_state)")
                }
                self.assertIsNone(search_checkpoint_offset(conn, "unknown"))
            for name, _spec in SEARCH_CHECKPOINT_COLUMNS:
                self.assertIn(name, columns)


if __name__ == "__main__":
    unittest.main()
