"""Byte-exact transcript scanning for incremental sync.

A transcript is append-only while its agent runs. Incremental sync resumes
parsing at a checkpoint: the byte offset just past the last line terminator
it consumed. Resuming is only sound when the bytes before that offset are the
ones parsed last time, so one sequential read computes the whole-file SHA-256
(the session's ``file_hash``), the SHA-256 of the old checkpoint prefix, and
the SHA-256 of the new checkpoint prefix, without a second pass.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_READ_CHUNK = 1024 * 1024
# Universal-newline terminators, matching text-mode iteration in parsers.py.
_TERMINATORS = (b"\n", b"\r")


@dataclass(frozen=True)
class TranscriptScan:
    """One consistent read of ``size`` bytes of a transcript."""

    size: int
    sha256: str
    dev: int
    ino: int
    mtime: float
    # SHA-256 of bytes [0, offset) for each requested offset <= size.
    prefix_sha256s: dict[int, str]
    # Offset just past the last line terminator in [0, size), and the SHA-256
    # of the bytes before it. Bytes after it form an unterminated tail.
    line_end: int
    line_end_sha256: str
    # The running hash at each of those offsets, to carry on from there.
    prefix_hashes: dict[int, Any] = field(repr=False, compare=False)

    def hash_from(self, offset: int) -> Any:
        """A hash of bytes [0, offset), ready for the bytes that follow."""
        return self.prefix_hashes[offset].copy() if offset else hashlib.sha256()

    def prefix_matches(self, offset: int | None, expected_sha256: str | None) -> bool:
        """Whether bytes [0, offset) are exactly the ones hashed earlier."""
        return bool(
            offset is not None
            and expected_sha256
            and self.prefix_sha256s.get(offset) == expected_sha256
        )


def _last_terminator_end(chunk: bytes) -> int:
    """Index just past the last universal-newline terminator, or -1."""
    return max(chunk.rfind(terminator) for terminator in _TERMINATORS) + 1 or -1


def scan_transcript(
    path: Path,
    *,
    prefix_offsets: Iterable[int | None] = (),
    limit: int | None = None,
) -> TranscriptScan:
    """Hash exactly the bytes present at open time, or the first ``limit``.

    The size is taken from ``fstat`` on the open descriptor, and the read
    stops there even if the writer appends meanwhile, so ``sha256`` always
    describes exactly ``size`` bytes. Raises OSError like ``open``/``read``.
    """
    wanted = sorted({offset for offset in prefix_offsets if offset is not None})
    if any(offset < 0 for offset in wanted):
        raise ValueError("prefix offsets must be non-negative")
    with open(path, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, f"not a regular file: {path}")
        size = info.st_size if limit is None else min(info.st_size, limit)
        whole = hashlib.sha256()
        prefixes: dict[int, Any] = {}
        if wanted and wanted[0] == 0:
            prefixes[0] = whole.copy()
        line_end = 0
        line_end_hash = hashlib.sha256()
        position = 0
        while position < size:
            chunk = handle.read(min(_READ_CHUNK, size - position))
            if not chunk:
                break
            chunk_start = position
            chunk_end = position + len(chunk)
            for offset in wanted:
                if chunk_start < offset <= chunk_end:
                    prefix_hash = whole.copy()
                    prefix_hash.update(chunk[: offset - chunk_start])
                    prefixes[offset] = prefix_hash
            terminator_end = _last_terminator_end(chunk)
            if terminator_end > 0:
                line_end_hash = whole.copy()
                line_end_hash.update(chunk[:terminator_end])
                line_end = chunk_start + terminator_end
            whole.update(chunk)
            position = chunk_end
        # A file truncated underneath us is described by what was read.
        size = position
    prefixes = {offset: found for offset, found in prefixes.items() if offset <= size}
    return TranscriptScan(
        size=size,
        sha256=whole.hexdigest(),
        dev=info.st_dev,
        ino=info.st_ino,
        mtime=info.st_mtime,
        prefix_sha256s={k: found.hexdigest() for k, found in prefixes.items()},
        line_end=line_end,
        line_end_sha256=line_end_hash.hexdigest(),
        prefix_hashes=prefixes,
    )


def find_revision(
    path: Path, matches: Callable[[str], bool], line: int | None = None
) -> int | None:
    """How many of the file's first bytes are the revision ``matches`` accepts.

    For a transcript that has grown since its hash was recorded without a usable
    size. The end of the file and of each line are tried, the latter before, in
    and after its terminator. If none fits, the revision may have ended within
    the line that begins at ``line``, and every byte of that one is tried.
    """
    seen = hashlib.sha256()
    position = 0
    unfinished = None
    with open(path, "rb") as handle:
        while chunk := handle.read(_READ_CHUNK):
            for piece in chunk.splitlines(keepends=True):
                text = piece.rstrip(b"\r\n")
                for part in (text, *map(bytes, zip(piece[len(text) :]))):
                    if position == line:
                        unfinished = seen.copy()
                    seen.update(part)
                    position += len(part)
                    if matches(seen.hexdigest()):
                        return position
        if unfinished is not None:
            handle.seek(line)
            for position, byte in enumerate(handle.readline(), line + 1):
                unfinished.update(bytes((byte,)))
                if matches(unfinished.hexdigest()):
                    return position
    return 0 if matches(hashlib.sha256().hexdigest()) else None


class _ByteRange(io.RawIOBase):
    """Read-only raw stream over bytes [start, end) of an open file."""

    def __init__(self, handle, start: int, end: int, digest: Any = None) -> None:
        super().__init__()
        self._handle = handle
        self._digest = digest
        self._digested = start
        # Parser warnings label the stream by name, like a file object.
        self.name = getattr(handle, "name", "<transcript range>")
        self._start = start
        self._end = max(start, end)
        self._position = start

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position - self._start

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = self._start + offset
        elif whence == io.SEEK_CUR:
            target = self._position + offset
        elif whence == io.SEEK_END:
            target = self._end + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        self._position = min(max(self._start, target), self._end)
        return self._position - self._start

    def readinto(self, buffer) -> int:
        remaining = self._end - self._position
        if remaining <= 0:
            return 0
        if self._digest is not None and self._position != self._digested:
            raise OSError(errno.EINVAL, "a hashed range is read once, in order")
        view = memoryview(buffer)[: min(len(buffer), remaining)]
        self._handle.seek(self._position)
        count = self._handle.readinto(view)
        if not count:
            return 0
        self._position += count
        if self._digest is not None:
            self._digest.update(view[:count])
            self._digested = self._position
        return count


def open_text_range(
    handle, start: int, end: int, *, digest: Any = None
) -> io.TextIOWrapper:
    """Text view of bytes [start, end) with parsers.py's decoding rules.

    UTF-8 with replacement and universal newlines, exactly like
    ``open(path, encoding="utf-8", errors="replace")``. ``start`` must sit
    on a line boundary so no record straddles two ranges. The caller keeps
    ``handle`` open for the wrapper's lifetime; closing the wrapper does not
    close it. ``digest`` is updated with every byte that is read.
    """
    raw = _ByteRange(handle, start, end, digest)
    return io.TextIOWrapper(
        io.BufferedReader(raw, buffer_size=_READ_CHUNK),
        encoding="utf-8",
        errors="replace",
    )
