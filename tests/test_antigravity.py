"""Antigravity conversations: export to Codex rollouts, then sync, search, review.

Every store here is synthetic: protobuf payloads are encoded by hand in the
field layout logpile.antigravity reads, so no real conversation is needed.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import logpile.sync as sync_module
from logpile import antigravity as ag
from logpile.backup import _record_fragments
from logpile.db import RULE_SOURCE_SCOPES
from logpile.parsers import iter_session_search_text, parse_codex_session
from logpile.publish import review_publish_session
from logpile.search import search_sessions
from logpile.sources import transcript_format
from logpile.sync import sync_sessions

CONVERSATION = "11111111-2222-4333-8444-555555555555"
SECOND = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
BASE_SECONDS = 1_796_054_400  # 2026-11-30T16:00:00Z


# ── Protobuf encoding for fixtures ────────────────────────────────────────────


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def enc(*fields: tuple[int, object]) -> bytes:
    """Encode (number, value) pairs: int -> varint, str/bytes -> length-delimited."""
    out = bytearray()
    for number, value in fields:
        if isinstance(value, int):
            out += _varint(number << 3) + _varint(value)
        else:
            data = value.encode("utf-8") if isinstance(value, str) else value
            out += _varint(number << 3 | 2) + _varint(len(data)) + data
    return bytes(out)


def _created(offset: int) -> bytes:
    return enc((1, enc((1, BASE_SECONDS + offset), (2, 250_000_000))))


def user_step(text: str, offset: int, *, field: str = "19.2") -> bytes:
    body = enc((2, text)) if field == "19.2" else enc((3, enc((1, text))))
    return enc((1, 14), (4, 3), (5, _created(offset)), (19, body))


def planner_step(
    offset: int,
    *,
    reply: str | None = None,
    thinking: str | None = None,
    calls: list[tuple[str, str, dict]] = (),
    status: int = 3,
) -> bytes:
    fields: list[tuple[int, object]] = []
    if reply is not None:
        fields += [(1, reply), (8, reply)]
    if thinking is not None:
        fields.append((3, thinking))
    for call_id, name, args in calls:
        fields.append((7, enc((1, call_id), (2, name), (3, json.dumps(args)))))
    return enc((1, 15), (4, status), (5, _created(offset)), (20, enc(*fields)))


def result_step(
    offset: int,
    call_id: str,
    name: str,
    args: dict,
    *,
    output: str | None = None,
    status: int = 3,
    error: str | None = None,
) -> bytes:
    metadata = _created(offset) + enc(
        (4, enc((1, call_id), (2, name), (3, json.dumps(args))))
    )
    fields: list[tuple[int, object]] = [(1, 132), (4, status), (5, metadata)]
    if output is not None:
        fields.append((140, enc((2, enc((1, output))))))
    if error is not None:
        fields.append((31, enc((1, error))))
    return enc(*fields)


def notification_step(offset: int) -> bytes:
    return enc(
        (1, 101), (4, 3), (5, _created(offset)), (114, enc((1, "[Message] done")))
    )


BASIC_STEPS = [
    (14, 3, user_step("Audit the parser for zanzibar edge cases", 0)),
    (
        15,
        3,
        planner_step(
            5,
            thinking="Weighing which files hold the parser",
            calls=[("call_1", "run_command", {"CommandLine": "pytest -q"})],
        ),
    ),
    (
        132,
        3,
        result_step(
            9, "call_1", "run_command", {"CommandLine": "pytest -q"}, output="3 passed"
        ),
    ),
    (15, 3, planner_step(12, reply="The parser handles zanzibar input.")),
]


def make_store(
    directory: Path,
    conversation: str,
    steps: list[tuple[int, int, bytes]],
    *,
    model: str | None = "gemini-test-model",
    step_format: int = 0,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{conversation}.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER,"
            " status INTEGER, has_subtrajectory INTEGER, metadata BLOB,"
            " error_details BLOB, permissions BLOB, task_details BLOB,"
            " render_info BLOB, step_payload BLOB, step_format INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER PRIMARY KEY,"
            " data BLOB, size INTEGER)"
        )
        conn.execute("DELETE FROM steps")
        for idx, (step_type, status, payload) in enumerate(steps):
            conn.execute(
                "INSERT INTO steps (idx, step_type, status, step_payload, step_format)"
                " VALUES (?, ?, ?, ?, ?)",
                (idx, step_type, status, payload, step_format),
            )
        if model:
            conn.execute(
                "INSERT OR REPLACE INTO gen_metadata (idx, data) VALUES (0, ?)",
                (enc((1, enc((19, model)))),),
            )
        conn.commit()
    return path


def steps_of(raw: list[tuple[int, int, bytes]]) -> list[ag.Step]:
    return [
        ag.Step(idx=i, step_type=t, status=s, step_format=0, payload=p)
        for i, (t, s, p) in enumerate(raw)
    ]


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


# ── Records ───────────────────────────────────────────────────────────────────


def test_records_cover_messages_thinking_calls_and_results():
    records = ag.build_records(CONVERSATION, steps_of(BASIC_STEPS), model="gemini-x")
    kinds = [
        (r["type"], r["payload"].get("type"), r["payload"].get("role")) for r in records
    ]
    assert kinds == [
        ("session_meta", None, None),
        ("response_item", "message", "user"),
        ("turn_context", None, None),
        ("response_item", "reasoning", None),
        ("response_item", "function_call", None),
        ("response_item", "function_call_output", None),
        ("response_item", "message", "assistant"),
    ]
    meta = records[0]["payload"]
    assert meta["id"] == f"antigravity-{CONVERSATION}"
    assert meta["timestamp"] == "2026-11-30T16:00:00.250Z"
    assert records[2]["payload"] == {"model": "gemini-x"}
    call = records[4]["payload"]
    assert (call["name"], call["call_id"]) == ("run_command", "call_1")
    assert json.loads(call["arguments"]) == {"CommandLine": "pytest -q"}
    assert json.loads(records[5]["payload"]["output"])["output"] == "3 passed"


def test_user_text_falls_back_to_the_second_field():
    steps = steps_of([(14, 5, user_step("an edited first message", 0, field="19.3.1"))])
    records = ag.build_records(CONVERSATION, steps)
    assert records[1]["payload"]["content"][0]["text"] == "an edited first message"


def test_errors_cancels_and_cleared_results():
    steps = steps_of(
        [
            (14, 3, user_step("edit the file", 0)),
            (
                132,
                7,
                result_step(
                    1,
                    "c1",
                    "edit_file",
                    {"Path": "a"},
                    status=7,
                    error="target not found",
                ),
            ),
            (132, 6, result_step(2, "c2", "run_command", {}, status=6)),
            (132, 5, result_step(3, "c3", "read_file", {"Path": "b"}, status=5)),
        ]
    )
    stats = ag.ExportStats()
    records = ag.build_records(CONVERSATION, steps, stats=stats)
    outputs = {
        r["payload"]["call_id"]: json.loads(r["payload"]["output"])
        for r in records
        if r["payload"].get("type") == "function_call_output"
    }
    assert outputs["c1"] == {"output": "target not found", "is_error": True}
    assert outputs["c2"]["output"].startswith("[canceled]")
    assert "c3" not in outputs  # cleared: the call alone is kept
    calls = [
        r["payload"]["call_id"]
        for r in records
        if r["payload"].get("type") == "function_call"
    ]
    assert calls == ["c1", "c2", "c3"]  # taken from each result's own metadata
    assert stats.calls_from_results == 3


def test_unfinished_tail_waits_and_unknown_steps_are_counted():
    steps = steps_of(
        BASIC_STEPS
        + [
            (101, 3, notification_step(20)),
            (15, 4, planner_step(25, reply="still typing", status=4)),
        ]
    )
    stats = ag.ExportStats()
    records = ag.build_records(CONVERSATION, steps, stats=stats)
    texts = json.dumps(records)
    assert "still typing" not in texts
    assert stats.steps_pending == 1
    assert stats.steps_skipped == {"type 101": 1}


def test_a_step_in_an_unknown_format_is_skipped():
    steps = [
        ag.Step(
            idx=0,
            step_type=14,
            status=3,
            step_format=0,
            payload=user_step("first words", 0),
        ),
        ag.Step(
            idx=1,
            step_type=14,
            status=3,
            step_format=2,
            payload=user_step("other format", 1),
        ),
    ]
    stats = ag.ExportStats()
    text = json.dumps(ag.build_records(CONVERSATION, steps, stats=stats))
    assert "first words" in text and "other format" not in text
    assert stats.steps_skipped == {"format 2": 1}


def test_malformed_payloads_yield_no_records_and_no_crash():
    steps = [
        ag.Step(idx=0, step_type=14, status=3, step_format=0, payload=b"\xff\xff\xff")
    ]
    assert ag.serialize(ag.build_records(CONVERSATION, steps)) == b""


def test_export_parses_and_indexes_as_a_codex_rollout(tmp_path):
    path = tmp_path / f"antigravity-{CONVERSATION}.jsonl"
    path.write_bytes(
        ag.serialize(
            ag.build_records(CONVERSATION, steps_of(BASIC_STEPS), model="gemini-x")
        )
    )
    info = parse_codex_session(path)
    assert info.session_id == f"antigravity-{CONVERSATION}"
    assert (info.user_message_count, info.assistant_message_count) == (1, 1)
    assert info.tool_call_count == 1
    assert info.model == "gemini-x"
    assert info.first_user_message == "Audit the parser for zanzibar edge cases"

    indexed = list(iter_session_search_text(path, "antigravity"))
    assert indexed == [
        ("user", "Audit the parser for zanzibar edge cases"),
        ("assistant", "The parser handles zanzibar input."),
    ]  # thinking and tool output stay out of the index


# ── Writing exports ───────────────────────────────────────────────────────────


def test_write_export_extends_in_place_and_never_shrinks(tmp_path):
    path = tmp_path / "x.jsonl"
    assert ag.write_export(path, b"a\n") == "created"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    inode = path.stat().st_ino
    assert ag.write_export(path, b"a\n") == "unchanged"
    assert ag.write_export(path, b"a\nb\n") == "appended"
    assert path.stat().st_ino == inode
    assert ag.write_export(path, b"a\n") == "unchanged"
    assert path.read_bytes() == b"a\nb\n"
    assert ag.write_export(path, b"a\nz\n") == "merged"
    assert path.read_bytes() == b"a\nb\nz\n"
    assert path.stat().st_ino == inode
    with path.open("ab") as handle:
        handle.write(b'{"cut')  # a write that stopped mid-line
    assert ag.write_export(path, b"c\n") == "merged"
    assert path.read_bytes() == b"a\nb\nz\nc\n"


def test_export_reads_rows_still_in_the_wal_and_leaves_the_store_alone(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    store = make_store(source, CONVERSATION, BASIC_STEPS)
    holder = sqlite3.connect(
        store
    )  # the app keeps the store open: rows stay in the WAL
    try:
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute(
            "INSERT INTO steps (idx, step_type, status, step_payload, step_format)"
            " VALUES (4, 14, 3, ?, 0)",
            (user_step("a wal-only follow up", 30),),
        )
        holder.commit()
        assert Path(f"{store}-wal").stat().st_size > 0
        before = {p.name: p.read_bytes() for p in source.iterdir()}

        stats = ag.export_conversations(home)

        after = {p.name: p.read_bytes() for p in source.iterdir()}
    finally:
        holder.close()
    assert before == after
    assert stats.written == 1 and stats.failed == 0
    exported = ag.default_export_root(home) / f"antigravity-{CONVERSATION}.jsonl"
    assert "a wal-only follow up" in exported.read_text()


def test_a_growing_conversation_is_appended_and_an_unchanged_one_skipped(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS[:2])
    ag.export_conversations(home)
    exported = ag.default_export_root(home) / f"antigravity-{CONVERSATION}.jsonl"
    first = exported.read_bytes()
    inode = exported.stat().st_ino

    make_store(source, CONVERSATION, BASIC_STEPS)
    stats = ag.export_conversations(home)
    assert stats.appended == 1
    assert exported.stat().st_ino == inode
    assert exported.read_bytes().startswith(first)

    def no_snapshot(*args, **kwargs):
        raise AssertionError("an unchanged store must not be copied")

    monkeypatch.setattr(ag, "_snapshot", no_snapshot)
    stats = ag.export_conversations(home)
    assert stats.unchanged == 1


def _export_path(home: Path) -> Path:
    return ag.default_export_root(home) / f"antigravity-{CONVERSATION}.jsonl"


def test_appending_in_steps_matches_a_single_full_build(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    for count in (1, 2, 3, 4):
        make_store(source, CONVERSATION, BASIC_STEPS[:count])
        ag.export_conversations(home)
    full = ag.serialize(
        ag.build_records(CONVERSATION, steps_of(BASIC_STEPS), model="gemini-test-model")
    )
    assert _export_path(home).read_bytes() == full


def test_clearing_old_steps_never_rewrites_what_was_exported(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS)
    ag.export_conversations(home)
    exported = _export_path(home)
    first = exported.read_bytes()
    inode = exported.stat().st_ino

    # The app clears the first three steps in place: same types and creation
    # times, status 5, content gone. Then the conversation goes on.
    cleared = [
        (
            14,
            5,
            user_step("Audit the parser for zanzibar edge cases", 0, field="19.3.1"),
        ),
        (15, 5, planner_step(5, status=5)),
        (132, 5, result_step(9, "call_1", "run_command", {}, status=5)),
        BASIC_STEPS[3],
        (14, 3, user_step("Now check the quoting rules", 40)),
    ]
    make_store(source, CONVERSATION, cleared)
    stats = ag.export_conversations(home)

    assert (stats.appended, stats.rebuilt, stats.rewritten) == (1, 0, 0)
    assert exported.stat().st_ino == inode
    text = exported.read_text()
    assert exported.read_bytes().startswith(first)
    assert "Now check the quoting rules" in text
    assert text.count("Weighing which files hold the parser") == 1
    assert text.count("3 passed") == 1
    assert text.count("Audit the parser for zanzibar edge cases") == 1


def test_a_tool_that_finishes_later_gets_its_output_appended(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    running = [
        BASIC_STEPS[0],
        BASIC_STEPS[1],
        (132, 4, result_step(9, "call_1", "run_command", {}, status=4)),
        BASIC_STEPS[3],
    ]
    make_store(source, CONVERSATION, running)
    stats = ag.export_conversations(home)
    exported = _export_path(home)
    first = exported.read_bytes()
    assert b"function_call_output" not in first
    assert stats.steps_pending == 1

    running[2] = (
        132,
        3,
        result_step(9, "call_1", "run_command", {}, output="background job done"),
    )
    make_store(source, CONVERSATION, running)
    stats = ag.export_conversations(home)

    assert stats.appended == 1 and stats.steps_late == 1
    assert exported.read_bytes().startswith(first)
    last = read_jsonl(exported)[-1]["payload"]
    assert (last["type"], last["call_id"]) == ("function_call_output", "call_1")
    assert json.loads(last["output"])["output"] == "background job done"
    info = parse_codex_session(exported)
    assert info.tool_call_count == 1

    stats = ag.export_conversations(home)  # nothing left waiting
    assert stats.unchanged == 1


@pytest.mark.parametrize("damage", ["deleted", "garbled"])
def test_a_lost_state_after_clearing_keeps_every_exported_line(tmp_path, damage):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS)
    ag.export_conversations(home)
    exported = _export_path(home)
    first = exported.read_bytes()

    state_path = ag.default_export_root(home) / ag.STATE_FILENAME
    if damage == "deleted":
        state_path.unlink()
    else:
        state_path.write_text("{not json")
    cleared = [
        (
            14,
            5,
            user_step("Audit the parser for zanzibar edge cases", 0, field="19.3.1"),
        ),
        (15, 5, planner_step(5, status=5)),
        (132, 5, result_step(9, "call_1", "run_command", {}, status=5)),
        BASIC_STEPS[3],
        (14, 3, user_step("Now check the quoting rules", 40)),
    ]
    make_store(source, CONVERSATION, cleared)
    stats = ag.export_conversations(home)

    assert (stats.rebuilt, stats.merged) == (1, 1)
    text = exported.read_text()
    assert exported.read_bytes().startswith(first)
    assert text.count("Weighing which files hold the parser") == 1
    assert text.count("3 passed") == 1
    assert text.count("Now check the quoting rules") == 1

    make_store(source, CONVERSATION, cleared + [(14, 3, user_step("and then", 70))])
    stats = ag.export_conversations(home)  # state is whole again: plain append
    assert (stats.appended, stats.rebuilt) == (1, 0)


def test_rewritten_history_is_appended_and_the_old_copy_kept(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS)
    ag.export_conversations(home)
    exported = _export_path(home)
    first = exported.read_bytes()

    rewound = BASIC_STEPS[:3] + [(15, 3, planner_step(50, reply="A second answer"))]
    make_store(source, CONVERSATION, rewound)
    stats = ag.export_conversations(home)

    assert (stats.appended, stats.rewritten) == (1, 1)
    text = exported.read_text()
    assert exported.read_bytes().startswith(first)
    assert "The parser handles zanzibar input." in text
    assert text.count("A second answer") == 1


def test_an_unsaved_tail_is_cut_and_a_mismatched_export_rebuilt(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS[:2])
    ag.export_conversations(home)
    exported = _export_path(home)
    with exported.open("ab") as handle:  # a run appended, then stopped
        handle.write(b'{"partial":')

    make_store(source, CONVERSATION, BASIC_STEPS)
    stats = ag.export_conversations(home)
    assert (stats.appended, stats.rebuilt) == (1, 0)
    full = ag.serialize(
        ag.build_records(CONVERSATION, steps_of(BASIC_STEPS), model="gemini-test-model")
    )
    assert exported.read_bytes() == full

    exported.write_bytes(b"edited by hand\n")
    make_store(source, CONVERSATION, BASIC_STEPS + [(14, 3, user_step("more", 60))])
    stats = ag.export_conversations(home)
    assert (stats.rebuilt, stats.merged) == (1, 1)
    merged = exported.read_bytes()
    assert merged.startswith(b"edited by hand\n" + full)
    assert merged.count(b"\n") == 1 + full.count(b"\n") + 1

    state_path = ag.default_export_root(home) / ag.STATE_FILENAME
    state = json.loads(state_path.read_text())
    state[CONVERSATION]["progress"] = {"marks": 5}
    state[CONVERSATION]["signature"] = None
    state_path.write_text(json.dumps(state))
    stats = ag.export_conversations(home)
    assert (stats.rebuilt, stats.unchanged) == (1, 1)


def test_a_broken_store_keeps_its_export_and_does_not_stop_the_others(tmp_path):
    home = tmp_path / "home"
    source = ag.default_source_root(home)
    make_store(source, CONVERSATION, BASIC_STEPS)
    make_store(source, SECOND, BASIC_STEPS)
    ag.export_conversations(home)
    broken = ag.default_export_root(home) / f"antigravity-{CONVERSATION}.jsonl"
    kept = broken.read_bytes()

    store = source / f"{CONVERSATION}.db"
    with closing(sqlite3.connect(store)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    store.write_bytes(b"not a database" * 100)
    make_store(source, SECOND, BASIC_STEPS + [(14, 3, user_step("second grows", 40))])
    (source / "legacy.pb").write_bytes(os.urandom(64))

    stats = ag.export_conversations(home)
    assert stats.failed == 1 and CONVERSATION in stats.errors[0]
    assert stats.appended == 1
    assert stats.other_files == 1
    assert broken.read_bytes() == kept


def test_running_out_of_disk_stops_the_export(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ag, "write_export", full)
    with pytest.raises(OSError) as raised:
        ag.export_conversations(home)
    assert raised.value.errno == errno.ENOSPC


def test_no_antigravity_folder_writes_nothing(tmp_path):
    home = tmp_path / "home"
    stats = ag.export_conversations(home)
    assert stats.stores == 0
    assert not (home / ".logpile").exists()


# ── Sync, search, publish review ──────────────────────────────────────────────


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def _claude_and_codex(home: Path) -> None:
    _write_jsonl(
        home / ".claude" / "projects" / "-Users-alice-demo" / "claude-1.jsonl",
        [
            {
                "timestamp": "2026-04-10T10:00:00Z",
                "type": "user",
                "cwd": "/tmp/demo",
                "message": {"content": "hello from claude"},
            },
            {
                "timestamp": "2026-04-10T10:00:05Z",
                "type": "assistant",
                "message": {
                    "id": "msg-1",
                    "model": "claude-3.7",
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                    "content": [{"type": "text", "text": "hi"}],
                },
            },
        ],
    )
    _write_jsonl(
        home / ".codex" / "sessions" / "2026" / "04" / "10" / "rollout-1.jsonl",
        [
            {
                "timestamp": "2026-04-10T10:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "rollout-1",
                    "timestamp": "2026-04-10T10:00:00Z",
                    "cwd": "/tmp/demo",
                },
            },
            {
                "timestamp": "2026-04-10T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello from codex"}],
                },
            },
        ],
    )


def _rows(db_path: Path) -> dict[str, sqlite3.Row]:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return {
            row["session_id"]: row
            for row in conn.execute(
                "SELECT session_id, source, shared_path, project FROM sessions"
            )
        }


def test_sync_ingests_antigravity_beside_claude_and_codex(tmp_path):
    home = tmp_path / "home"
    _claude_and_codex(home)
    make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)
    db_path, shared = tmp_path / "logpile.db", tmp_path / "shared"

    sync_sessions(shared, db_path, "alice", "m1", home)

    rows = _rows(db_path)
    assert {row["source"] for row in rows.values()} == {
        "claudecode",
        "codex",
        "antigravity",
    }
    row = rows[f"antigravity-{CONVERSATION}"]
    assert "/antigravity/" in row["shared_path"].replace(os.sep, "/")
    assert Path(row["shared_path"]).is_file()

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        hits = search_sessions(conn, "zanzibar")
    assert [hit["session_id"] for hit in hits] == [f"antigravity-{CONVERSATION}"]

    result = sync_sessions(shared, db_path, "alice", "m1", home)
    assert result[0] == 0  # nothing new on a quiet second run


def test_sync_survives_an_exporter_crash(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    _claude_and_codex(home)
    make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)

    def crash(*args, **kwargs):
        raise RuntimeError("unexpected layout")

    monkeypatch.setattr(sync_module, "export_antigravity_conversations", crash)
    sync_sessions(tmp_path / "shared", tmp_path / "logpile.db", "alice", "m1", home)

    assert {row["source"] for row in _rows(tmp_path / "logpile.db").values()} == {
        "claudecode",
        "codex",
    }
    assert "Antigravity export skipped: unexpected layout" in capsys.readouterr().err


def test_sync_stops_when_the_export_runs_out_of_disk(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sync_module, "export_antigravity_conversations", full)
    with pytest.raises(OSError):
        sync_sessions(tmp_path / "shared", tmp_path / "logpile.db", "alice", "m1", home)


def test_every_stored_first_pass_still_syncs_all_three_sources(tmp_path):
    for first in ("claudecode", "codex", "antigravity", "retired-name"):
        root = tmp_path / first
        home = root / "home"
        _claude_and_codex(home)
        make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)
        db_path = root / "logpile.db"
        sync_sessions(
            root / "shared", db_path, "alice", "m1", home / "empty"
        )  # creates the db
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO logpile_meta (key, value)"
                " VALUES ('sync_first_pass', ?)",
                (first,),
            )
            conn.commit()
        sync_sessions(root / "shared", db_path, "alice", "m1", home)
        sources = {row["source"] for row in _rows(db_path).values()}
        assert sources == {"claudecode", "codex", "antigravity"}, first


def test_publish_review_scans_antigravity_sessions(tmp_path):
    home = tmp_path / "home"
    secret = "sk-ant-abcdefghijklmnopqrstuvwxyz1234567890"
    steps = BASIC_STEPS[:2] + [
        (132, 3, result_step(9, "call_1", "run_command", {}, output=f"token {secret}")),
    ]
    make_store(ag.default_source_root(home), CONVERSATION, steps)
    db_path = tmp_path / "logpile.db"
    sync_sessions(tmp_path / "shared", db_path, "alice", "m1", home)

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        review = review_publish_session(conn, f"antigravity-{CONVERSATION}")
    assert review is not None
    assert review.source == "antigravity"
    assert review.recommendation == "private"
    assert review.findings


def test_the_web_app_labels_and_renders_antigravity_sessions(tmp_path):
    from logpile.web.app import create_app

    home = tmp_path / "home"
    _claude_and_codex(home)
    make_store(ag.default_source_root(home), CONVERSATION, BASIC_STEPS)
    db_path, shared = tmp_path / "logpile.db", tmp_path / "shared"
    sync_sessions(shared, db_path, "alice", "m1", home)

    app = create_app(db_path=db_path, shared_dir=shared, public_mode=False)
    with app.test_client() as client:
        detail = client.get(f"/sessions/antigravity-{CONVERSATION}")
        listing = client.get("/sessions?source=antigravity")
        dashboard = client.get("/")

    assert detail.status_code == 200
    page = detail.get_data(as_text=True)
    assert "badge-source-antigravity" in page
    assert "Audit the parser for zanzibar edge cases" in page
    assert "The parser handles zanzibar input." in page
    assert ">Codex<" not in page.replace(" ", "").replace("\n", "")

    assert listing.status_code == 200
    rows = listing.get_data(as_text=True)
    assert 'value="antigravity" selected' in rows
    assert ">Antigravity</span>" in rows
    assert "hello from claude" not in rows
    assert dashboard.status_code == 200


def test_source_scopes_formats_and_backup_fragments():
    assert "antigravity" in RULE_SOURCE_SCOPES
    assert transcript_format("antigravity") == "codex"
    assert transcript_format("claudecode") == "claudecode"
    record = ag.build_records(CONVERSATION, steps_of(BASIC_STEPS[:1]))[1]
    assert _record_fragments(record, source="antigravity") == _record_fragments(
        record, source="codex"
    )
