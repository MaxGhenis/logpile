"""Which transcripts Logpile may open on this machine.

A machine can have session files that no script may open. A rule file says
which. It belongs to the machine, so its place is a setting and not part of
Logpile: ``~/.logpile-rules`` holds the path of a Python file with one function::

    closed(paths) -> the ones among them that must stay closed

It is asked about transcripts and about the folders that sessions ran in. Any
doubt keeps a file closed: if the rule file is missing, broken or unclear, a
sync stops. Once a sync has used rules, one without the setting stops too, so
that losing it can't open everything. The single word ``none`` in the setting
means that nothing is off limits.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.machinery
import importlib.util
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .db import get_meta, set_meta
from .parsers import (
    _extract_text,
    _malformed_record_field,
    _normalize_codex_record,
    claude_session_id,
    find_private_marker,
)

SETTING = ".logpile-rules"
IN_USE = "local_rules_in_use"
_MODULE = "_logpile_local_rules"
# Where a line may give a working folder. _own_folders tells whether it does.
_HINT = re.compile(rb'"cwd"\s*:\s*"(?:[^"\\]|\\.)*"|<cwd>(?:[^"\\<]|\\.)*</cwd>')
_TOLD = re.compile(r"<cwd>(.*?)</cwd>", re.DOTALL)
_ENVIRONMENT = re.compile(r"<environment_context>.*?</environment_context>", re.DOTALL)
_FOLDER_COLUMNS = ("workspace_root", "worktree_root", "repo_root")


class LocalRulesError(RuntimeError):
    """The rules can't be trusted, so nothing more may be opened."""


class LocalRules:
    """Answers of one rule file, each asked for once."""

    def __init__(self, closed: Callable[[list[str]], Iterable[str]] | None) -> None:
        self._closed = closed
        self._open: dict[str, bool] = {}
        self.in_use = closed is not None

    def learn(self, paths: Iterable[str]) -> None:
        """Ask about all of these at once. Each call reads the rules' lists."""

        asked = sorted({p for p in paths if p and p not in self._open})
        if self._closed is None or not asked:
            return
        try:
            answer = self._closed(list(asked))
            if isinstance(answer, str | bytes):
                raise TypeError
            closed = set(answer)
        except (Exception, SystemExit) as exc:
            # Its message could hold what the rules are about.
            raise LocalRulesError(
                f"The local rules failed ({type(exc).__name__}), so the work stopped."
            ) from None
        if not closed <= set(asked):
            raise LocalRulesError("The local rules named files nobody asked about.")
        self._open.update((path, path not in closed) for path in asked)

    def allow(self, paths: Iterable[str]) -> bool:
        """Whether every one of these is open."""

        paths = [path for path in paths if path]
        self.learn(paths)
        return self._closed is None or all(self._open[path] for path in paths)


class _FromText(importlib.machinery.SourceFileLoader):
    """Loads the rules as they are written now.

    Python keeps a compiled copy of a file and misses a change of the same length
    in the same second. Without the file's time it neither uses nor makes one.
    """

    def path_stats(self, path: str) -> dict:
        raise OSError


def load_local_rules(
    home: Path, conn: sqlite3.Connection, *, remember: bool = True
) -> LocalRules:
    """This machine's rules, or a stop if they were in use and are gone.

    ``remember`` notes in the index, at once, that rules are in use or no longer.
    """

    setting = Path(home) / SETTING
    try:
        place = setting.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if get_meta(conn, IN_USE) == "1":
            raise LocalRulesError(
                f"The setting ~/{SETTING} is gone, so nothing was opened. Put it "
                "back, or write the word none into it to go on without rules."
            ) from None
        return LocalRules(None)
    except (OSError, ValueError):
        raise LocalRulesError(f"~/{SETTING} can't be read.") from None
    if remember:
        set_meta(conn, IN_USE, None if place == "none" else "1")
        conn.commit()
    if place == "none":
        return LocalRules(None)
    path = Path(place).expanduser()
    if not path.is_absolute():
        raise LocalRulesError(f"~/{SETTING} must hold an absolute path, or none.")
    try:
        loader = _FromText(_MODULE, str(path))
        spec = importlib.util.spec_from_file_location(_MODULE, path, loader=loader)
        rules = sys.modules[_MODULE] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)
        return LocalRules(rules.closed)
    except (Exception, SystemExit) as exc:
        raise LocalRulesError(
            f"The local rules can't be loaded ({type(exc).__name__})."
        ) from None


def _own_folders(line: bytes) -> tuple[set[str], set[str]]:
    """The working folders that one record gives, and those it only mentions.

    Codex tells the folder in a message too, and once told it only there. A
    message can also be about such a line, and then it says nothing. A folder
    that a tool was called with counts as neither.
    """

    try:
        record = json.loads(line.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return set(), set()  # Nothing reads such a line.
    if not isinstance(record, dict):
        return set(), set()
    payload = record.get("payload")
    given = {
        part["cwd"].strip()
        for part in (record, payload)
        if isinstance(part, dict) and isinstance(part.get("cwd"), str)
    }
    mentioned: set[str] = set()
    if not _malformed_record_field(record):
        kind, message, _ = _normalize_codex_record(record)
        if kind == "message" and message.get("role") == "user":
            text = _extract_text(message.get("content", []))
            for told in _ENVIRONMENT.findall(text):
                given.update(map(str.strip, _TOLD.findall(told)))
            mentioned.update(map(str.strip, _TOLD.findall(text)))
    return given - {""}, mentioned - {""}


def folders_named(path: Path, size: int, sha256: str | None = None) -> set[str]:
    """Every working folder that the first ``size`` bytes of a transcript give.

    A session can move, and a fork carries the history of the session it came
    from, so one folder isn't enough. Raises OSError if the bytes aren't the ones
    whose hash is given.
    """

    folders: set[str] = set()
    mentioned: set[str] = set()
    seen: set[bytes] = set()
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while size > 0 and (line := handle.readline(size)):
            size -= len(line)
            digest.update(line)
            for part in line.split(b"\r"):  # The parser ends a line there too.
                # Most lines repeat a folder that was read before.
                if hints := set(_HINT.findall(part)) - seen:
                    own, others = _own_folders(part)
                    folders |= own
                    mentioned |= others
                    seen |= {hint for hint in hints if _plain(hint) in own}
    if sha256 is not None and digest.hexdigest() != sha256:
        raise OSError(errno.ESTALE, "The transcript changed while it was read")
    return folders or mentioned


def _plain(hint: bytes) -> str | None:
    """The folder in a hint, which stands in the line as JSON writes it."""

    try:
        value = json.loads(hint.partition(b":")[2] or b'"' + hint[5:-6] + b'"')
    except ValueError:
        return None
    return value.strip() if isinstance(value, str) else None


def _whole(folder: str) -> str | None:
    """A folder as an absolute path, if it is one."""

    try:
        path = Path(folder).expanduser()
    except (RuntimeError, ValueError):
        return None  # Nobody has such a home.
    return str(path) if path.is_absolute() else None


def _resolved(folder: str) -> str:
    try:
        return str(Path(folder).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return folder


def _storable(folder: str) -> str | bytes:
    """A name for the index, whose text can't hold every string JSON can."""

    try:
        folder.encode()
    except UnicodeEncodeError:
        return folder.encode("utf-8", "surrogatepass")
    return folder


class Gate:
    """Asks the rules before anything of a transcript is read, and counts each no.

    A session is open only if all its files, all its folders and their
    repositories are. What is known of them comes from the index and from earlier
    looks. A file may name another folder, and only a look at the file shows that,
    so each file is looked at before anything of it is used. A no is remembered
    at once, so a closed file isn't opened again.
    """

    def __init__(
        self,
        rules: LocalRules,
        conn: sqlite3.Connection,
        roots_of: Callable[[str], Iterable[str | None]] = lambda folder: (),
        *,
        remember: bool = True,
    ) -> None:
        self.rules = rules
        self.closed_files: set[str] = set()
        self.listed: Callable[..., int] | None = None
        self.hidden: set[str] = set()
        self.aliases: dict[str, str] = {}
        self.refused: set[str] = set()
        self._conn = conn if remember else None
        self._roots_of = roots_of
        self._copies: set[str] = set()
        self._folders: dict[str, set[str]] = {}
        # The size at the last look, and whether the file has a privacy marker.
        self._unnamed: dict[str, tuple[int, bool]] = {}
        # Those that have one: the session, the file and its size.
        self.marked: set[tuple[str, str, int]] = set()
        if rules.in_use:
            for known in conn.execute(
                "SELECT source_path, session_id, folder, size, marked "
                "FROM closed_transcripts"
            ):
                self._note(*known)

    def _note(
        self, path: str, session_id: str, folder: str | bytes, size: int, marked: int
    ) -> None:
        if isinstance(folder, bytes):
            folder = folder.decode("utf-8", "surrogatepass")
        if folder:
            self._folders.setdefault(session_id, set()).add(folder)
        else:
            self._unnamed[path] = (size, bool(marked))
            if marked:
                self.marked.add((session_id, path, size))

    def _names(self, path: Path | None, row: Any) -> list[str]:
        """All that is known of a session: its files and its folders."""

        names, ids = [], []
        if path is not None:
            names, ids = [str(path)], [path.stem]
            if path.is_symlink():
                names.append(_resolved(str(path)))
        if row is not None:
            columns = ("source_path", "shared_path", *_FOLDER_COLUMNS)
            names += [row[column] for column in columns if row[column]]
            if "reviewed_artifact_path" in row.keys() and row["reviewed_artifact_path"]:
                names.append(row["reviewed_artifact_path"])
            ids.append(row["session_id"])
        return [*names, *(f for i in ids for f in sorted(self._folders.get(i, ())))]

    def learn(self, files: Iterable[tuple[Path, Any]]) -> None:
        """Ask about these files, with their rows, at once."""

        if self.rules.in_use:
            self.rules.learn(
                name for path, row in files for name in self._names(path, row)
            )

    def learn_copies(self, paths: Iterable[Path], rows: Mapping[str, Any]) -> None:
        """Close each session with several files here if one of them is closed.

        Which file counts is read from them, or depends on their order.
        """

        if not self.rules.in_use:
            return
        paths = list(paths)
        times = Counter(path.stem for path in paths)
        copies = [
            (path, rows.get(self.key(path))) for path in paths if times[path.stem] > 1
        ]
        self.learn(copies)
        self._copies |= {
            path.stem
            for path, row in copies
            if not self.rules.allow(self._names(path, row))
        }

    def is_hidden(self, path: Path) -> bool:
        if self.key(path) in self.hidden:
            return True
        return bool(self.listed) and bool(
            self.listed(path)
            or path.is_symlink()
            or self.hidden.intersection(path.parts)
        )

    def hides_lineage(self, info) -> bool:
        if self.listed and hasattr(info, "thread_id"):
            own = (info.session_id, info.thread_id)
            ids = (*own, info.parent_session_id, info.parent_thread_id)
            if self.listed(*ids) or not self.hidden.isdisjoint(ids):
                self.hidden.update(filter(None, own))
        return info.session_id in self.hidden

    def key(self, path: Path) -> str:
        return self.aliases.get(str(path), path.stem)

    def may_count(self, path: Path) -> bool:
        """Whether this may be the file that counts of a session's several."""

        if self.is_hidden(path):
            return False
        return path.stem not in self._copies and not self.steps_aside(path)

    def steps_aside(self, path: Path) -> bool:
        """Whether another file of the session may count instead of this one.

        It says nothing of where it belongs. But a privacy marker in it still
        holds for the whole session.
        """

        return self.names_nothing(path) and not self._unnamed[str(path)][1]

    def names_nothing(self, path: Path) -> bool:
        """Whether the last look found no folder and the file is as it was."""

        if str(path) not in self._unnamed:
            return False
        try:
            return path.stat().st_size == self._unnamed[str(path)][0]
        except OSError:
            return True

    def allows(self, path: Path, row: Any) -> bool:
        """Whether this transcript may be looked at, as far as is known."""

        if self.is_hidden(path):
            return False
        if not self.rules.in_use:
            return True
        allowed = (
            path.stem not in self._copies
            and self.rules.allow(self._names(path, row))
            and not self.names_nothing(path)
        )
        if not allowed:
            self.closed_files.add(str(path))
        return allowed

    def looks_open(
        self, path: Path, size: int, sha256: str | None = None, row: Any = None
    ) -> bool:
        """Look at a file for its folders. Nothing of it may be used on a no.

        One that names no folder goes by its row in the index. Without either it
        is a doubt until it has grown.
        """

        if not self.rules.in_use:
            return True
        named = map(_whole, folders_named(path, size, sha256))
        folders = sorted({folder for folder in named if folder})
        if not folders:
            if row is not None and any(row[column] for column in _FOLDER_COLUMNS):
                return True
            self._shut_out(path, row, [""], size)
            return False
        for names_of in (lambda f: [f], lambda f: [_resolved(f)], self._roots_of):
            names = {name for folder in folders for name in names_of(folder) if name}
            try:
                self.rules.learn(names)
            except LocalRulesError:
                # The next work stops at these names, before it opens the file.
                self._shut_out(path, row, sorted({*folders, *names}), size)
                raise
            if shut := [name for name in sorted(names) if not self.rules.allow([name])]:
                self._shut_out(path, row, shut[:1], size)
                return False
        return True

    def _shut_out(self, path: Path, row: Any, folders: list[str], size: int) -> None:
        self.closed_files.add(str(path))
        session_id = path.stem if row is None else row["session_id"]
        for folder in folders:
            marked = not folder and find_private_marker(path) is not None
            if marked and row is None:  # Its name may not be the session's id.
                session_id = claude_session_id(path, size)
            known = (str(path), session_id, _storable(folder), size, int(marked))
            self._note(*known)
            if self._conn is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO closed_transcripts VALUES (?, ?, ?, ?, ?)",
                    known,
                )
        if self._conn is not None:
            self._conn.commit()

    def closed_rows(self, rows: Iterable[Any]) -> set[str]:
        """The sessions among these rows of the index whose files stay closed."""

        if not self.rules.in_use and not self.listed:
            return set()
        rows = list(rows)
        names = {row["session_id"]: self._names(None, row) for row in rows}
        self.rules.learn(name for several in names.values() for name in several)
        return {
            row["session_id"]
            for row in rows
            if row["session_id"] in self._copies
            # An agent's session has another name than its file.
            or Path(row["source_path"]).stem in self._copies
            or Path(row["source_path"]).is_symlink()
            or (row["shared_path"] and Path(row["shared_path"]).is_symlink())
            or (self.rules.in_use and not any(row[c] for c in _FOLDER_COLUMNS))
            or not self.rules.allow(names[row["session_id"]])
        }
