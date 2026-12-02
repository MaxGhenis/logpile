"""Export Antigravity conversations as Codex-format rollout files.

Antigravity (Google's agent IDE, running Gemini models) keeps each
conversation in a SQLite store, ``~/.gemini/antigravity/conversations/<uuid>.db``,
whose ``steps`` table holds one protobuf message per step. The app ships no
schema. The field numbers below were read off real stores in December 2026;
an unknown step type or step format is counted and skipped, never guessed at.

Each store becomes ``antigravity-<uuid>.jsonl`` under the export root, written
in the record shapes Logpile's Codex parser already reads (``session_meta``,
``turn_context``, ``response_item`` messages, ``reasoning``, ``function_call``
and ``function_call_output``), so parsing, search, publish review and
rendering reuse that code unchanged.

The export grows append-only with its conversation. Steps after the last
finished one wait until they finish, and a file whose bytes are a prefix of
the new export is extended in place, so Logpile's prefix checkpoints and the
APFS clones of its shared copies keep their blocks. Any other difference
replaces the file atomically, except that a shorter export never overwrites a
longer one. Stores are read from a private snapshot (the database with its
``-wal`` and ``-shm`` files); the live files are never opened by SQLite,
written or locked.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

SOURCE = "antigravity"
SESSION_PREFIX = "antigravity-"
STATE_FILENAME = ".export-state.json"

# Step types (steps.step_type, also field 1 of the payload).
STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15
STEP_TOOL_RESULT = 132

# Step statuses. 3 is done. 5, 6 and 7 also end a step: 6 reads as
# canceled and 7 as an error in every store seen; 5 marks steps whose content
# the app has cleared or reverted (inferred: their payloads keep only the
# tool call, or nothing). Any other value (4 is a step still running) is
# unfinished.
STATUS_DONE = 3
STATUS_CLEARED = 5
STATUS_CANCELED = 6
STATUS_ERROR = 7
_FINISHED = frozenset({STATUS_DONE, STATUS_CLEARED, STATUS_CANCELED, STATUS_ERROR})

_STORE_NAME = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.db$"
)
_SNAPSHOT_ATTEMPTS = 3
_MAX_TIMESTAMP = 2**34


def default_source_root(home: Path) -> Path:
    return Path(home) / ".gemini" / "antigravity" / "conversations"


def default_export_root(home: Path) -> Path:
    return Path(home) / ".logpile" / "sources" / "antigravity"


# ── Protobuf, read by explicit field path ─────────────────────────────────────


class _Malformed(ValueError):
    pass


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(buf):
            raise _Malformed("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise _Malformed("varint too long")


def _fields(buf: bytes) -> dict[int, list[bytes | int]]:
    """Decode one message level; raise _Malformed unless it parses cleanly."""
    out: dict[int, list[bytes | int]] = {}
    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise _Malformed("field number 0")
        value: bytes | int
        if wire == 0:
            value, pos = _varint(buf, pos)
        elif wire == 1:
            value, pos = buf[pos : pos + 8], pos + 8
        elif wire == 5:
            value, pos = buf[pos : pos + 4], pos + 4
        elif wire == 2:
            length, pos = _varint(buf, pos)
            value, pos = buf[pos : pos + length], pos + length
        else:
            raise _Malformed(f"wire type {wire}")
        if pos > end:
            raise _Malformed("field runs past the message")
        out.setdefault(number, []).append(value)
    return out


def _get(buf: bytes, *path: int) -> list[bytes | int]:
    """Every value at ``path``; a level that is not a clean message yields none."""
    values: list[bytes | int] = [buf]
    for number in path:
        found: list[bytes | int] = []
        for value in values:
            if isinstance(value, bytes):
                try:
                    found.extend(_fields(value).get(number, ()))
                except _Malformed:
                    continue
        values = found
    return values


def _text(buf: bytes, *path: int) -> str | None:
    for value in _get(buf, *path):
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
    return None


def _int(buf: bytes, *path: int) -> int | None:
    for value in _get(buf, *path):
        if isinstance(value, int):
            return value
    return None


def _timestamp(buf: bytes, *path: int) -> str | None:
    """A google.protobuf.Timestamp at ``path`` as Codex-style ISO-8601 UTC."""
    seconds = _int(buf, *path, 1)
    if seconds is None or not 0 < seconds < _MAX_TIMESTAMP:
        return None
    nanos = _int(buf, *path, 2) or 0
    millis = min(max(nanos, 0) // 1_000_000, 999)
    moment = datetime.fromtimestamp(seconds, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis:03d}Z"


# ── Steps to Codex records ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Step:
    idx: int
    step_type: int
    status: int
    step_format: int
    payload: bytes


@dataclass
class ExportStats:
    stores: int = 0
    written: int = 0
    appended: int = 0
    unchanged: int = 0
    kept_longer: int = 0
    failed: int = 0
    steps_exported: int = 0
    steps_pending: int = 0
    steps_skipped: dict[str, int] = field(default_factory=dict)
    calls_from_results: int = 0
    other_files: int = 0
    errors: list[str] = field(default_factory=list)

    def skip(self, reason: str) -> None:
        self.steps_skipped[reason] = self.steps_skipped.get(reason, 0) + 1


def _record(timestamp: str | None, record_type: str, payload: dict) -> dict:
    return {"timestamp": timestamp, "type": record_type, "payload": payload}


def _message(timestamp: str | None, role: str, text: str) -> dict:
    block = "input_text" if role == "user" else "output_text"
    return _record(
        timestamp,
        "response_item",
        {"type": "message", "role": role, "content": [{"type": block, "text": text}]},
    )


def _function_call(
    timestamp: str | None, name: str, arguments: str, call_id: str
) -> dict:
    return _record(
        timestamp,
        "response_item",
        {
            "type": "function_call",
            "name": name,
            "arguments": arguments,
            "call_id": call_id,
        },
    )


def _tool_output(step: Step) -> dict | None:
    """The function_call_output body for a finished tool step, or None."""
    payload = step.payload
    if step.status == STATUS_DONE:
        text = (
            _text(payload, 140, 2, 1)  # output as the model saw it
            or _text(payload, 148, 3)  # a background task's captured output
            or _text(payload, 140, 2, 3, 1)  # a short status line
            or ""
        )
        return {"output": text, "metadata": {}}
    if step.status == STATUS_ERROR:
        return {"output": _text(payload, 31, 1) or "error", "is_error": True}
    if step.status == STATUS_CANCELED:
        text = _text(payload, 148, 3)
        return {"output": "[canceled]" + (f"\n{text}" if text else ""), "metadata": {}}
    return None  # cleared or still running: the call alone is kept


def build_records(
    conversation_id: str,
    steps: list[Step],
    *,
    model: str | None = None,
    stats: ExportStats | None = None,
) -> list[dict]:
    """Codex-format records for one conversation, deterministic in its steps.

    Steps after the last finished step are left out until they finish, so a
    growing conversation's export only ever gains records at its end.
    """
    stats = stats if stats is not None else ExportStats()
    finished = [i for i, step in enumerate(steps) if step.status in _FINISHED]
    if not finished:
        stats.steps_pending += len(steps)
        return []
    last = finished[-1]
    stats.steps_pending += len(steps) - last - 1
    steps = steps[: last + 1]

    session_id = SESSION_PREFIX + conversation_id
    first_timestamp = next(
        (ts for ts in (_timestamp(s.payload, 5, 1) for s in steps) if ts), None
    )
    records = [
        _record(
            first_timestamp,
            "session_meta",
            {"id": session_id, "timestamp": first_timestamp, "originator": SOURCE},
        )
    ]
    model_written = False
    emitted_calls: set[str] = set()
    timestamp = first_timestamp

    for step in steps:
        if step.step_format != 0:
            stats.skip(f"format {step.step_format}")
            continue
        timestamp = _timestamp(step.payload, 5, 1) or timestamp
        payload = step.payload

        if step.step_type == STEP_USER_INPUT:
            text = _text(payload, 19, 2) or _text(payload, 19, 3, 1)
            if text and text.strip():
                records.append(_message(timestamp, "user", text))
            else:
                stats.skip("empty user input")
                continue

        elif step.step_type == STEP_PLANNER_RESPONSE:
            if model and not model_written:
                records.append(_record(timestamp, "turn_context", {"model": model}))
                model_written = True
            if step.status not in _FINISHED:
                stats.skip("unfinished planner response")
                continue
            thinking = _text(payload, 20, 3)
            if thinking and thinking.strip():
                records.append(
                    _record(
                        timestamp,
                        "response_item",
                        {
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": thinking}],
                        },
                    )
                )
            reply = _text(payload, 20, 1) or _text(payload, 20, 8)
            if reply and reply.strip():
                records.append(_message(timestamp, "assistant", reply))
            for number, call in enumerate(_get(payload, 20, 7)):
                if not isinstance(call, bytes):
                    continue
                call_id = _text(call, 1) or f"antigravity-step{step.idx}-{number}"
                emitted_calls.add(call_id)
                records.append(
                    _function_call(
                        timestamp,
                        _text(call, 2) or "unknown",
                        _text(call, 3) or "{}",
                        call_id,
                    )
                )

        elif step.step_type == STEP_TOOL_RESULT:
            # The result step repeats its call in metadata (payload field 5.4),
            # which covers calls the planner never recorded, such as the app's
            # own focus updates.
            call_id = _text(payload, 5, 4, 1) or f"antigravity-step{step.idx}"
            if call_id not in emitted_calls:
                emitted_calls.add(call_id)
                stats.calls_from_results += 1
                records.append(
                    _function_call(
                        timestamp,
                        _text(payload, 5, 4, 2) or "unknown",
                        _text(payload, 5, 4, 3) or "{}",
                        call_id,
                    )
                )
            output = _tool_output(step)
            if output is not None:
                records.append(
                    _record(
                        timestamp,
                        "response_item",
                        {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(output, ensure_ascii=False),
                        },
                    )
                )

        else:
            stats.skip(f"type {step.step_type}")
            continue
        stats.steps_exported += 1

    return records


def serialize(records: list[dict]) -> bytes:
    if len(records) <= 1:
        return b""
    return b"".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
        for record in records
    )


# ── Reading a store from a private snapshot ───────────────────────────────────


class SnapshotError(RuntimeError):
    """The store kept changing, or its copy failed SQLite's own check."""


def _regular_stat(path: Path) -> list[int] | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SnapshotError(f"not a regular file: {path.name}")
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def store_signature(store: Path) -> list:
    """What must stay equal while a snapshot is copied (the -shm index is rebuilt)."""
    return [_regular_stat(store), _regular_stat(Path(f"{store}-wal"))]


def _snapshot(store: Path, workdir: Path) -> tuple[Path, list]:
    target = workdir / "store.db"
    for _ in range(_SNAPSHOT_ATTEMPTS):
        for suffix in ("", "-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        before = store_signature(store)
        if before[0] is None:
            raise FileNotFoundError(errno.ENOENT, "store vanished", str(store))
        for suffix in ("", "-wal", "-shm"):
            try:
                shutil.copyfile(f"{store}{suffix}", f"{target}{suffix}")
            except FileNotFoundError:
                if not suffix:
                    raise
        if store_signature(store) == before:
            return target, before
    raise SnapshotError("store changed during every snapshot attempt")


def _raise_if_disk_full(exc: sqlite3.Error) -> None:
    if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
        raise OSError(errno.ENOSPC, str(exc)) from exc


def read_store(snapshot: Path) -> tuple[list[Step], str | None]:
    """Steps and the first generation's model from a snapshot copy."""
    conn = sqlite3.connect(snapshot)
    try:
        try:
            check = conn.execute("PRAGMA quick_check").fetchall()
            if check != [("ok",)]:
                raise SnapshotError("snapshot failed quick_check")
            rows = conn.execute(
                "SELECT idx, step_type, status, step_format, step_payload"
                " FROM steps ORDER BY idx"
            ).fetchall()
            model_row = conn.execute(
                "SELECT data FROM gen_metadata ORDER BY idx LIMIT 1"
            ).fetchone()
        except sqlite3.Error as exc:
            _raise_if_disk_full(exc)
            raise SnapshotError(f"unreadable store: {exc}") from exc
    finally:
        conn.close()
    steps = [
        Step(
            idx=int(idx),
            step_type=int(step_type or 0),
            status=int(status or 0),
            step_format=int(step_format or 0),
            payload=bytes(payload or b""),
        )
        for idx, step_type, status, step_format, payload in rows
    ]
    model = None
    if model_row and model_row[0]:
        model = _text(bytes(model_row[0]), 1, 19)
    return steps, model


# ── Writing exports ───────────────────────────────────────────────────────────


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_export(path: Path, data: bytes) -> str:
    """Bring ``path`` to ``data``: created, unchanged, appended, kept-longer or replaced."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        _atomic_write(path, data)
        return "created"
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(errno.EINVAL, f"export is not a regular file: {path.name}")
        existing = handle.read()
    if existing == data:
        return "unchanged"
    if data.startswith(existing):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "ab") as handle:
            handle.write(data[len(existing) :])
            handle.flush()
            os.fsync(handle.fileno())
        return "appended"
    if existing.startswith(data):
        return "kept-longer"
    _atomic_write(path, data)
    return "replaced"


def _load_state(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (FileNotFoundError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def export_conversations(
    home: Path,
    *,
    source_root: Path | None = None,
    export_root: Path | None = None,
    should_stop: Callable[[], bool] | None = None,
    verbose: bool = False,
) -> ExportStats:
    """Export every Antigravity store that changed since the last export.

    A failure in one store is counted and reported, and its previous export
    is kept; running out of disk space propagates.
    """
    stats = ExportStats()
    source_root = default_source_root(home) if source_root is None else source_root
    export_root = default_export_root(home) if export_root is None else export_root
    try:
        entries = sorted(os.scandir(source_root), key=lambda entry: entry.name)
    except FileNotFoundError:
        return stats

    stores = []
    for entry in entries:
        match = _STORE_NAME.match(entry.name)
        if match and entry.is_file(follow_symlinks=False):
            stores.append((match.group(1), Path(entry.path)))
        elif not entry.name.endswith(("-wal", "-shm")):
            stats.other_files += 1  # legacy encrypted .pb files and the like
    if not stores:
        return stats

    export_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = export_root / STATE_FILENAME
    state = _load_state(state_path)
    workdir = Path(tempfile.mkdtemp(prefix="logpile-antigravity-"))
    try:
        for conversation_id, store in stores:
            if should_stop is not None and should_stop():
                break
            stats.stores += 1
            out_path = export_root / f"{SESSION_PREFIX}{conversation_id}.jsonl"
            try:
                signature = store_signature(store)
                previous = state.get(conversation_id)
                if (
                    previous is not None
                    and previous.get("signature") == signature
                    and out_path.is_file()
                ):
                    stats.unchanged += 1
                    continue
                snapshot, signature = _snapshot(store, workdir)
                steps, model = read_store(snapshot)
                data = serialize(
                    build_records(conversation_id, steps, model=model, stats=stats)
                )
                if data:
                    outcome = write_export(out_path, data)
                    if outcome in ("created", "replaced"):
                        stats.written += 1
                    elif outcome == "appended":
                        stats.appended += 1
                    elif outcome == "kept-longer":
                        stats.kept_longer += 1
                    else:
                        stats.unchanged += 1
                state[conversation_id] = {
                    "signature": signature,
                    "export_sha256": _sha256(data),
                }
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise
                stats.failed += 1
                stats.errors.append(f"{conversation_id}: {exc}")
            except Exception as exc:  # one bad store never stops the sync
                stats.failed += 1
                stats.errors.append(f"{conversation_id}: {exc}")
            finally:
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{workdir / 'store.db'}{suffix}").unlink(missing_ok=True)
        _atomic_write(state_path, json.dumps(state, sort_keys=True).encode("utf-8"))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if verbose and (stats.written or stats.appended or stats.failed):
        print(
            f"Antigravity: {stats.written} written, {stats.appended} extended,"
            f" {stats.unchanged} unchanged, {stats.failed} failed"
        )
        for error in stats.errors:
            print(f"  Antigravity export skipped {error}")
    return stats
