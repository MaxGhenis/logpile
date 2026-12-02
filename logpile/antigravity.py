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

The export only ever grows. Antigravity clears old steps of a long
conversation in place (their status becomes 5 and their content goes), so a
fresh build would lose what an earlier run already exported. The state file
records, per conversation, a fingerprint of every step already exported
(its type and creation time), the steps exported before they finished, and
the size and SHA-256 of the file; the next run appends records for new steps
only, then the late results of steps that have since finished. Steps after
the last finished one wait until they finish. Appending in place keeps
Logpile's prefix checkpoints and the APFS clones of its shared copies on
their blocks. A step whose fingerprint changed (the app rewrote history) is
exported again at the end; the earlier copy stays. Only a missing state entry
or a file that no longer matches its state triggers a full rebuild, and that
appends the rebuilt lines the file lacks rather than replacing it, so no
earlier line is ever lost. Stores are read from a
private snapshot (the database with its ``-wal`` and ``-shm`` files); the
live files are never opened by SQLite, written or locked.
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
_MARK_WIDTH = 8  # hex characters per step fingerprint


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
    merged: int = 0
    rebuilt: int = 0
    rewritten: int = 0
    failed: int = 0
    steps_exported: int = 0
    steps_late: int = 0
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


def _mark(step: Step) -> str:
    """A step's fingerprint: its type and creation time.

    Inferred, not observed: cleared steps in real stores still carry both,
    but no step has been seen both before and after the app cleared it. If
    clearing changed either, the export would append those steps again (and
    count the conversation as rewritten) rather than lose anything.
    """
    seconds = _int(step.payload, 5, 1, 1)
    if seconds is None:
        key = f"{step.step_type}:@{step.idx}"
    else:
        key = f"{step.step_type}:{seconds}:{_int(step.payload, 5, 1, 2) or 0}"
    return hashlib.blake2b(key.encode(), digest_size=_MARK_WIDTH // 2).hexdigest()


@dataclass
class Progress:
    """What one conversation's export already holds."""

    marks: str = ""  # one fingerprint per step already considered, in order
    pending: list[int] = field(default_factory=list)  # exported before finishing
    open_calls: list[str] = field(default_factory=list)  # planner calls, no result yet
    model_written: bool = False
    timestamp: str | None = None
    started: bool = False  # session_meta is in the file

    def to_state(self) -> dict:
        return {
            "marks": self.marks,
            "pending": self.pending,
            "open_calls": self.open_calls,
            "model_written": self.model_written,
            "timestamp": self.timestamp,
            "started": self.started,
        }

    @classmethod
    def from_state(cls, data: object) -> Progress | None:
        """The saved progress, or None if it is missing or malformed."""
        if not isinstance(data, dict):
            return None
        marks, pending = data.get("marks"), data.get("pending")
        open_calls, timestamp = data.get("open_calls"), data.get("timestamp")
        model_written, started = data.get("model_written"), data.get("started")
        valid = (
            isinstance(marks, str)
            and len(marks) % _MARK_WIDTH == 0
            and isinstance(pending, list)
            and all(type(item) is int and item >= 0 for item in pending)
            and isinstance(open_calls, list)
            and all(isinstance(item, str) for item in open_calls)
            and (timestamp is None or isinstance(timestamp, str))
            and isinstance(model_written, bool)
            and isinstance(started, bool)
        )
        if not valid:
            return None
        return cls(
            marks, list(pending), list(open_calls), model_written, timestamp, started
        )


class _Builder:
    def __init__(
        self,
        conversation_id: str,
        steps: list[Step],
        progress: Progress,
        model: str | None,
        stats: ExportStats,
    ) -> None:
        self.steps = steps
        self.progress = progress
        self.model = model
        self.stats = stats
        self.records: list[dict] = []
        self.answered: set[str] = set()
        self.session_id = SESSION_PREFIX + conversation_id

    def emit(self, record: dict) -> None:
        if not self.progress.started:
            first = next(
                (ts for ts in (_timestamp(s.payload, 5, 1) for s in self.steps) if ts),
                None,
            )
            self.records.append(
                _record(
                    first,
                    "session_meta",
                    {"id": self.session_id, "timestamp": first, "originator": SOURCE},
                )
            )
            self.progress.started = True
        self.records.append(record)

    def planner_content(self, step: Step, timestamp: str | None) -> None:
        payload = step.payload
        thinking = _text(payload, 20, 3)
        if thinking and thinking.strip():
            self.emit(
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
            self.emit(_message(timestamp, "assistant", reply))
        for number, call in enumerate(_get(payload, 20, 7)):
            if not isinstance(call, bytes):
                continue
            call_id = _text(call, 1) or f"antigravity-step{step.idx}-{number}"
            if call_id not in self.progress.open_calls:
                self.progress.open_calls.append(call_id)
            self.emit(
                _function_call(
                    timestamp,
                    _text(call, 2) or "unknown",
                    _text(call, 3) or "{}",
                    call_id,
                )
            )

    def tool_output(self, step: Step, call_id: str, timestamp: str | None) -> bool:
        output = _tool_output(step)
        if output is None:
            return False
        self.emit(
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
        return True

    def add(self, position: int) -> None:
        """Export a step for the first time."""
        step, stats, progress = self.steps[position], self.stats, self.progress
        if step.step_format != 0:
            stats.skip(f"format {step.step_format}")
            return
        timestamp = _timestamp(step.payload, 5, 1) or progress.timestamp
        progress.timestamp = timestamp
        payload = step.payload

        if step.step_type == STEP_USER_INPUT:
            text = _text(payload, 19, 2) or _text(payload, 19, 3, 1)
            if not (text and text.strip()):
                stats.skip("empty user input")
                return
            self.emit(_message(timestamp, "user", text))

        elif step.step_type == STEP_PLANNER_RESPONSE:
            if self.model and not progress.model_written:
                self.emit(_record(timestamp, "turn_context", {"model": self.model}))
                progress.model_written = True
            if step.status not in _FINISHED:
                progress.pending.append(position)
                stats.steps_pending += 1
                return
            self.planner_content(step, timestamp)

        elif step.step_type == STEP_TOOL_RESULT:
            # The result step repeats its call in metadata (payload field 5.4),
            # which covers calls the planner never recorded, such as the app's
            # own focus updates.
            call_id = _text(payload, 5, 4, 1) or f"antigravity-step{step.idx}"
            if call_id in progress.open_calls:
                progress.open_calls.remove(call_id)
            elif call_id not in self.answered:
                stats.calls_from_results += 1
                self.emit(
                    _function_call(
                        timestamp,
                        _text(payload, 5, 4, 2) or "unknown",
                        _text(payload, 5, 4, 3) or "{}",
                        call_id,
                    )
                )
            self.answered.add(call_id)
            has_output = self.tool_output(step, call_id, timestamp)
            if not has_output and step.status not in _FINISHED:
                progress.pending.append(position)  # its output comes later
                stats.steps_pending += 1

        else:
            stats.skip(f"type {step.step_type}")
            return
        stats.steps_exported += 1

    def finish(self, position: int) -> None:
        """Export what a step exported while unfinished has gained since."""
        step = self.steps[position]
        timestamp = _timestamp(step.payload, 5, 1) or self.progress.timestamp
        if step.step_type == STEP_PLANNER_RESPONSE:
            self.planner_content(step, timestamp)
        elif step.step_type == STEP_TOOL_RESULT:
            call_id = _text(step.payload, 5, 4, 1) or f"antigravity-step{step.idx}"
            self.tool_output(step, call_id, timestamp)
        self.stats.steps_late += 1


def extend_records(
    conversation_id: str,
    steps: list[Step],
    progress: Progress,
    *,
    model: str | None = None,
    stats: ExportStats | None = None,
) -> list[dict]:
    """Records ``progress`` does not hold yet, in append order; updates ``progress``.

    Steps after the last finished step are left out until they finish. A step
    exported while unfinished (a running tool, a planner still writing) is
    finished later by appending what it gained.
    """
    stats = stats if stats is not None else ExportStats()
    marks = [_mark(step) for step in steps]
    old = [
        progress.marks[i : i + _MARK_WIDTH]
        for i in range(0, len(progress.marks), _MARK_WIDTH)
    ]
    start = 0
    while start < min(len(old), len(marks)) and old[start] == marks[start]:
        start += 1
    if start < len(old):
        stats.rewritten += 1  # steps already exported were replaced or removed

    finished = [i for i, step in enumerate(steps) if step.status in _FINISHED]
    end = max(finished[-1] + 1 if finished else 0, start)
    stats.steps_pending += len(steps) - end

    builder = _Builder(conversation_id, steps, progress, model, stats)
    waiting = progress.pending
    progress.pending = []
    for position in waiting:
        if position >= start:
            continue  # rewritten: exported again below
        if steps[position].status in _FINISHED:
            builder.finish(position)
        else:
            progress.pending.append(position)
            stats.steps_pending += 1
    for position in range(start, end):
        builder.add(position)
    progress.marks = "".join(marks[:end])
    return builder.records


def build_records(
    conversation_id: str,
    steps: list[Step],
    *,
    model: str | None = None,
    stats: ExportStats | None = None,
) -> list[dict]:
    """A conversation's full export, built from scratch."""
    return extend_records(conversation_id, steps, Progress(), model=model, stats=stats)


def serialize(records: list[dict]) -> bytes:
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


def _read_export(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(errno.EINVAL, f"export is not a regular file: {path.name}")
        return handle.read()


def _append(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def write_export(path: Path, data: bytes) -> str:
    """Make ``path`` hold every line of ``data`` without dropping any it has.

    Returns created, unchanged, appended (``data`` extends the file) or merged
    (the lines of ``data`` the file lacks were appended in order). An
    incomplete last line, left by a write that stopped, is cut first.
    """
    existing = _read_export(path)
    if existing is None:
        _atomic_write(path, data)
        return "created"
    if existing == data:
        return "unchanged"
    if data.startswith(existing):
        _append(path, data[len(existing) :])
        return "appended"
    complete = existing[: existing.rfind(b"\n") + 1]
    if len(complete) < len(existing):
        os.truncate(path, len(complete))
    present = set(complete.splitlines(keepends=True))
    missing = b"".join(
        line for line in data.splitlines(keepends=True) if line not in present
    )
    if not missing:
        return "unchanged"
    _append(path, missing)
    return "merged"


def _load_state(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (FileNotFoundError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _matching_progress(previous: object, path: Path, existing: bytes | None):
    """The saved progress if the export is exactly what it describes, else None.

    An export that holds the described bytes plus a tail (a run that appended
    but stopped before saving its state) is cut back to the described size.
    """
    if not isinstance(previous, dict) or existing is None:
        return None
    progress = Progress.from_state(previous.get("progress"))
    size, digest = previous.get("size"), previous.get("sha256")
    if progress is None or not progress.started or type(size) is not int:
        return None
    if len(existing) < size or _sha256(existing[:size]) != digest:
        return None
    if len(existing) > size:
        os.truncate(path, size)
    return progress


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
                    isinstance(previous, dict)
                    and previous.get("signature") == signature
                    and (previous.get("size") == 0 or out_path.is_file())
                ):
                    stats.unchanged += 1
                    continue
                snapshot, signature = _snapshot(store, workdir)
                steps, model = read_store(snapshot)
                existing = _read_export(out_path)
                progress = _matching_progress(previous, out_path, existing)
                if progress is not None:
                    data = serialize(
                        extend_records(
                            conversation_id, steps, progress, model=model, stats=stats
                        )
                    )
                    final = existing[: previous["size"]] + data
                    if data:
                        _append(out_path, data)
                        stats.appended += 1
                    else:
                        stats.unchanged += 1
                else:
                    if existing is not None:
                        stats.rebuilt += 1  # its state was lost or no longer matches
                    progress = Progress()
                    data = serialize(
                        extend_records(
                            conversation_id, steps, progress, model=model, stats=stats
                        )
                    )
                    outcome = write_export(out_path, data) if data else None
                    if outcome == "created":
                        stats.written += 1
                    elif outcome == "appended":
                        stats.appended += 1
                    elif outcome == "merged":
                        stats.merged += 1
                    else:
                        stats.unchanged += 1
                    final = data if outcome == "created" else _read_export(out_path)
                    if final:
                        progress.started = True  # the file keeps its session_meta
                state[conversation_id] = {
                    "signature": signature,
                    "size": len(final or b""),
                    "sha256": _sha256(final or b""),
                    "progress": progress.to_state(),
                }
                _atomic_write(
                    state_path, json.dumps(state, sort_keys=True).encode("utf-8")
                )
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
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if verbose and (
        stats.written or stats.appended or stats.failed or stats.rebuilt or stats.merged
    ):
        print(
            f"Antigravity: {stats.written} written, {stats.appended} extended,"
            f" {stats.unchanged} unchanged, {stats.rebuilt} rebuilt"
            f" ({stats.merged} merged), {stats.rewritten} rewritten,"
            f" {stats.failed} failed"
        )
        for error in stats.errors:
            print(f"  Antigravity export skipped {error}")
    return stats
