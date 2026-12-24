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
from .parsers import _extract_text, _normalize_codex_record

SETTING = ".logpile-rules"
_IN_USE = "local_rules_in_use"
_MODULE = "_logpile_local_rules"
# Where a line may give a working folder. _own_folders tells whether it does.
_HINT = re.compile(rb'"cwd"\s*:\s*"(?:[^"\\]|\\.)*"|<cwd>(?:[^"\\<]|\\.)*</cwd>')
_TOLD = re.compile(r"<cwd>(.*?)</cwd>", re.DOTALL)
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

        asked = sorted(set(paths) - self._open.keys() - {""})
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
        if get_meta(conn, _IN_USE) == "1":
            raise LocalRulesError(
                f"The setting ~/{SETTING} is gone, so nothing was opened. Put it "
                "back, or write the word none into it to go on without rules."
            ) from None
        return LocalRules(None)
    except (OSError, ValueError):
        raise LocalRulesError(f"~/{SETTING} can't be read.") from None
    if remember:
        set_meta(conn, _IN_USE, None if place == "none" else "1")
        conn.commit()
    if place == "none":
        return LocalRules(None)
    path = Path(place).expanduser()
    if not path.is_absolute():
        raise LocalRulesError(f"~/{SETTING} must hold an absolute path, or none.")
    try:
        spec = importlib.util.spec_from_file_location(_MODULE, path)
        rules = sys.modules[_MODULE] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)
        return LocalRules(rules.closed)
    except (Exception, SystemExit) as exc:
        raise LocalRulesError(
            f"The local rules can't be loaded ({type(exc).__name__})."
        ) from None


def _own_folders(line: bytes) -> set[str]:
    """The working folders that one record itself gives, not one it talks about."""

    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return set()  # Nothing reads such a line.
    if not isinstance(record, dict):
        return set()
    kind, payload, _ = _normalize_codex_record(record)
    found = {
        part["cwd"]
        for part in (record, record.get("payload"), payload)
        if isinstance(part, dict) and isinstance(part.get("cwd"), str)
    }
    if kind == "message" and payload.get("role") == "user":
        # Codex tells the folder here too, and once told it only here.
        found.update(_TOLD.findall(_extract_text(payload.get("content", []))))
    return {folder.strip() for folder in found if folder.strip()}


def folders_named(path: Path, size: int, sha256: str | None = None) -> set[str]:
    """Every working folder that the first ``size`` bytes of a transcript give.

    A session can move, and a fork carries the history of the session it came
    from, so one folder isn't enough. Raises OSError if the bytes aren't the ones
    whose hash is given.
    """

    folders: set[str] = set()
    seen: set[bytes] = set()
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while size > 0 and (line := handle.readline(size)):
            size -= len(line)
            digest.update(line)
            # Most lines repeat a folder that was read before.
            if hints := set(_HINT.findall(line)) - seen:
                own = _own_folders(line)
                folders |= own
                seen |= {hint for hint in hints if _plain(hint) in own}
    if sha256 is not None and digest.hexdigest() != sha256:
        raise OSError(errno.ESTALE, "The transcript changed while it was read")
    return folders


def _plain(hint: bytes) -> str | None:
    """The folder in a hint, which stands in the line as JSON writes it."""

    try:
        value = json.loads(hint.partition(b":")[2] or b'"' + hint[5:-6] + b'"')
    except ValueError:
        return None
    return value.strip() if isinstance(value, str) else None


def _resolved(folder: str) -> str:
    try:
        return str(Path(folder).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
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
        self._conn = conn if remember else None
        self._roots_of = roots_of
        self._copies: set[str] = set()
        self._folders: dict[str, set[str]] = {}
        self._unnamed: dict[str, int] = {}
        if rules.in_use:
            for path, folder, size in conn.execute(
                "SELECT source_path, folder, size FROM closed_transcripts"
            ):
                self._note(path, folder, size)

    def _note(self, path: str, folder: str, size: int) -> None:
        if folder:
            self._folders.setdefault(Path(path).stem, set()).add(folder)
        else:
            self._unnamed[path] = size

    def _names(self, session_id: str, path: Path | None, row: Any) -> list[str]:
        """All that is known of a session: its files and its folders."""

        names = [str(path)] if path is not None else []
        if row is not None:
            columns = ("source_path", "shared_path", *_FOLDER_COLUMNS)
            names += [row[column] for column in columns if row[column]]
        return [*names, *sorted(self._folders.get(session_id, ()))]

    def learn(self, files: Iterable[tuple[Path, Any]]) -> None:
        """Ask about these files, with their rows, at once."""

        if self.rules.in_use:
            self.rules.learn(
                name
                for path, row in files
                for name in self._names(path.stem, path, row)
            )

    def learn_copies(self, paths: Iterable[Path], rows: Mapping[str, Any]) -> None:
        """Close each session with several files here if one of them is closed.

        Which file counts is read from them, or depends on their order.
        """

        if not self.rules.in_use:
            return
        paths = list(paths)
        times = Counter(path.stem for path in paths)
        copies = [path for path in paths if times[path.stem] > 1]
        self.learn((path, rows.get(path.stem)) for path in copies)
        self._copies |= {
            path.stem
            for path in copies
            if not self.rules.allow(self._names(path.stem, path, rows.get(path.stem)))
        }

    def may_count(self, path: Path) -> bool:
        """Whether this may be the file that counts of a session's several."""

        return path.stem not in self._copies and not self.names_nothing(path)

    def names_nothing(self, path: Path) -> bool:
        """Whether the last look found no folder and the file is as it was."""

        if str(path) not in self._unnamed:
            return False
        try:
            return path.stat().st_size == self._unnamed[str(path)]
        except OSError:
            return True

    def allows(self, path: Path, row: Any) -> bool:
        """Whether this transcript may be looked at, as far as is known."""

        if not self.rules.in_use:
            return True
        allowed = (
            path.stem not in self._copies
            and self.rules.allow(self._names(path.stem, path, row))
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
        named = sorted(folders_named(path, size, sha256))
        if not named and row is not None and any(row[c] for c in _FOLDER_COLUMNS):
            return True
        whole = [str(Path(folder).expanduser()) for folder in named]
        if not whole or not all(Path(folder).is_absolute() for folder in whole):
            self._shut_out(path, "", size)
            return False
        try:
            shut = (
                self._closed_among(whole)
                or self._closed_among(map(_resolved, whole))
                or self._closed_among(
                    root for folder in whole for root in self._roots_of(folder)
                )
            )
        except LocalRulesError:
            # The next work stops at this folder's name, before it opens the file.
            self._shut_out(path, whole[0], size)
            raise
        if shut:
            self._shut_out(path, shut, size)
        return shut is None

    def _closed_among(self, folders: Iterable[str | None]) -> str | None:
        folders = sorted({folder for folder in folders if folder})
        self.rules.learn(folders)
        return next((f for f in folders if not self.rules.allow([f])), None)

    def _shut_out(self, path: Path, folder: str, size: int) -> None:
        self.closed_files.add(str(path))
        self._note(str(path), folder, size)
        if self._conn is not None:
            self._conn.execute(
                "INSERT OR REPLACE INTO closed_transcripts VALUES (?, ?, ?)",
                (str(path), folder, size),
            )
            self._conn.commit()

    def closed_rows(self, rows: Iterable[Any]) -> set[str]:
        """The sessions among these rows of the index whose files stay closed."""

        if not self.rules.in_use:
            return set()
        rows = list(rows)
        names = {
            row["session_id"]: self._names(row["session_id"], None, row) for row in rows
        }
        self.rules.learn(name for several in names.values() for name in several)
        return {
            row["session_id"]
            for row in rows
            if row["session_id"] in self._copies
            or not any(row[column] for column in _FOLDER_COLUMNS)
            or not self.rules.allow(names[row["session_id"]])
        }
