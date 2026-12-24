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

SETTING = ".logpile-rules"
_IN_USE = "local_rules_in_use"
_MODULE = "_logpile_local_rules"
# A record's own working folder. Inside a tool's output the quotes are escaped.
_CWD = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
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


def folders_named(path: Path, size: int, sha256: str) -> set[str] | None:
    """Every working folder that these bytes of a transcript name.

    A session can move, and a fork carries the history of the session it came
    from, so one folder isn't enough. None if one of them can't be read. Raises
    OSError if the first ``size`` bytes aren't the ones that were hashed.
    """

    found: set[bytes] = set()
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while size > 0 and (line := handle.readline(size)):
            size -= len(line)
            digest.update(line)
            found.update(_CWD.findall(line))
    if digest.hexdigest() != sha256:
        raise OSError(errno.ESTALE, "The transcript changed while it was read")
    try:
        return {json.loads(b'"' + raw + b'"') for raw in found} - {""}
    except ValueError:
        return None


def _resolved(folder: str) -> str:
    try:
        return str(Path(folder).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return folder


class Gate:
    """Asks the rules before anything of a transcript is read, and counts each no.

    A session is open only if all its files and all its folders are. What is
    known of them comes from the index and from earlier looks. A new or changed
    file may name another folder, and only a look at the file shows that. It is
    remembered at once, so a closed file isn't opened again.
    """

    def __init__(self, rules: LocalRules, conn: sqlite3.Connection) -> None:
        self.rules = rules
        self.closed_files: set[str] = set()
        self._conn = conn
        self._copies: set[str] = set()
        self._folders: dict[str, set[str]] = {}
        self._unnamed: dict[str, int] = {}
        if rules.in_use:
            for path, folder, size in conn.execute(
                "SELECT source_path, folder, size FROM closed_transcripts"
            ):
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
            path.stem for path in copies if not self.allows(path, rows.get(path.stem))
        }

    def has_closed_copy(self, path: Path) -> bool:
        return path.stem in self._copies

    def allows(self, path: Path, row: Any) -> bool:
        """Whether this transcript may be opened, as far as is known."""

        if not self.rules.in_use:
            return True
        allowed = path.stem not in self._copies and self.rules.allow(
            self._names(path.stem, path, row)
        )
        if allowed and str(path) in self._unnamed:
            # It named no folder at the last look. Has it changed since?
            try:
                allowed = path.stat().st_size != self._unnamed[str(path)]
            except OSError:
                allowed = False
        if not allowed:
            self.closed_files.add(str(path))
        return allowed

    def allows_folders(
        self, path: Path, folders: Iterable[str | None] | None, size: int
    ) -> bool:
        """Whether a file that was just opened may be used, by its folders.

        Without a folder it is a doubt, until the file has grown and names one.
        """

        if not self.rules.in_use:
            return True
        named = sorted({str(folder) for folder in folders or () if folder})
        shut = self._shut(named)
        if named and not shut:
            # The same folder by another name, if a link leads there.
            shut = self._shut(sorted(map(_resolved, named)))
        if named and not shut:
            return True
        self.closed_files.add(str(path))
        self._conn.execute(
            "INSERT OR REPLACE INTO closed_transcripts VALUES (?, ?, ?)",
            (str(path), shut[0] if shut else "", size),
        )
        self._conn.commit()
        return False

    def _shut(self, folders: list[str]) -> list[str]:
        self.rules.learn(folders)
        return [folder for folder in folders if not self.rules.allow([folder])]

    def closed_rows(self, rows: Iterable[Any]) -> set[str]:
        """The sessions among these rows of the index whose files stay closed."""

        if not self.rules.in_use:
            return set()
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
