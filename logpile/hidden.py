"""Sessions that no search and no page may show, though they stay in the index.

``<database>.hidden`` beside the database lists them, one SHA-256 per line, of a
session's id or of a folder's name (a workflow run, say)::

    printf %s SESSION_ID | shasum -a 256

A name hides its session, all that lies in a folder of that name, and every
session below it that the index can trace to it: sub-agents and Codex forks at
any depth. A copy that Claude Code makes of a session (a branch, say) doesn't
name its original there, and a Claude sub-agent names only its root session, not
the sub-agent that started it; both need a line of their own. The list holds hashes so
that it doesn't point to what it hides. Nothing is deleted.

Every connection that shows sessions calls ``hide``. It puts filtered views in
front of ``sessions`` and ``session_catalog``, for that connection only. A copy
of the database takes the list along. Readable uploads and searches in the cloud
don't run while there is a list, since their files and rows can't all be traced
to a session. This is a filter for Logpile's own commands and pages: whoever
opens the database file or the shared copies directly goes around it.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import sqlite3
import tempfile
from pathlib import Path

import click

SUFFIX = ".hidden"
# As shasum prints it: the hash alone, or followed by the name of what it read.
_LINE = re.compile(r"([0-9a-f]{64})(?:\s+\*?-)?")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The web page (web/src/lib/hidden.ts) uses the same views and the same rules.
VIEWS = ("sessions", "session_catalog")
_COLUMNS = {"thread_id", "parent_session_id", "parent_thread_id", "shared_path"}
# A session is hidden if it or any session above it names something on the list.
# A Codex session knows only the one directly above it, so the filter climbs.
SHOWN = """
    NOT EXISTS (
        WITH RECURSIVE line(id) AS (
            SELECT own.session_id
            UNION
            SELECT above.session_id
            FROM line
            JOIN main.sessions AS below ON below.session_id = line.id
            JOIN main.sessions AS above
              ON above.session_id IN (below.parent_session_id, below.parent_thread_id)
              OR (
                  above.source = below.source
                  AND above.username = below.username
                  AND above.thread_id = below.parent_thread_id
              )
        )
        SELECT 1
        FROM line
        JOIN main.sessions AS s ON s.session_id = line.id
        WHERE logpile_hidden(
            s.session_id, s.thread_id, s.parent_session_id,
            s.parent_thread_id, s.source_path, s.shared_path
        )
    )
"""


class HiddenListError(click.ClickException, RuntimeError):
    """The list is there and stands in the way, so nothing may be shown."""


def _list_paths(db_path: Path | str) -> list[str]:
    """Beside the database, and beside the real file if that name is a link."""

    names = (os.path.abspath(db_path), os.path.realpath(db_path))
    return [f"{name}{SUFFIX}" for name in dict.fromkeys(names)]


def read_list(db_path: Path | str) -> frozenset[str]:
    hashes: set[str] = set()
    for path in _list_paths(db_path):
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HiddenListError("The list of hidden sessions can't be read.") from exc
        problem = "can't be read"
        try:
            with open(path, encoding="utf-8") as handle:
                lines = [line.strip().lower() for line in handle]
        except (OSError, ValueError):
            lines = None
        else:
            matches = [_LINE.fullmatch(x) for x in lines if x and x[0] != "#"]
            if matches and all(matches):
                hashes.update(match[1] for match in matches)
                continue
            problem = "has a line that is no SHA-256" if matches else "is empty"
        raise HiddenListError(
            f"Nothing is shown, because the list of hidden sessions {problem}: "
            f"{path}. Repair the list, or remove it if nothing is to be hidden."
        )
    return frozenset(hashes)


def matcher(hashes: frozenset[str]):
    """A function that says whether an id or a path names something on the list.

    A name counts whole, as a part of the path, as a file's name without its
    ending, or as a UUID inside a longer name; as written or in lower case. The
    index has far fewer folders than sessions, so each folder is looked at once.
    """

    @functools.lru_cache(maxsize=1 << 16)
    def name_listed(name: str) -> bool:
        names = {name, *_UUID.findall(name.lower())}
        names |= {n.lower() for n in names}
        return any(
            hashlib.sha256(n.encode("utf-8", "replace")).hexdigest() in hashes
            for n in names
            if n
        )

    @functools.lru_cache(maxsize=1 << 16)
    def folder_listed(folder: str) -> bool:
        return any(name_listed(name) for name in folder.split("/"))

    def is_hidden(*values: object) -> int:
        for value in values:
            if value:
                folder, _, name = str(value).rpartition("/")
                if name_listed(name) or name_listed(name.rpartition(".")[0]):
                    return 1
                if folder and folder_listed(folder):
                    return 1
        return 0

    return is_hidden


def remember_codex_parents(conn, listed, username, transcripts) -> None:
    """A fork names its parent's thread, even when only the stem is listed.

    Rows whose names left the list go again: the next look reads those files.
    """
    from .db import BARE_CODEX

    rows = []
    for item in transcripts:
        if listed and item.source.startswith("codex") and listed(item.path):
            stem = item.path.stem
            thread = stem[-36:] if _UUID.fullmatch(stem[-36:].lower()) else None
            rows.append((stem, str(item.path), username, thread))
    bare = f"SELECT session_id, source_path FROM sessions s WHERE {BARE_CODEX}"
    gone = [(k,) for k, p in conn.execute(bare) if not (listed and listed(k, p))]
    conn.executemany("DELETE FROM sessions WHERE session_id = ?", gone)
    conn.executemany(
        """INSERT INTO sessions
           (session_id, source, source_path, username, thread_id, shared_path, is_private)
           VALUES (?, 'codex', ?, ?, ?, '', 1) ON CONFLICT(session_id) DO UPDATE
           SET source_path = excluded.source_path, username = excluded.username""",
        rows,
    )
    # The corpus scan comes next, and nobody should wait for it.
    conn.commit()


def hidden_sessions(conn: sqlite3.Connection, listed) -> set[str]:
    """Use hide's ancestry test without installing read-only views on a writer."""
    conn.create_function("logpile_hidden", 6, listed, deterministic=True)
    sql = f"SELECT session_id, source_path, thread_id FROM main.sessions own WHERE NOT ({SHOWN})"
    # A Claude agent's id need not be the stem of its file.
    return {n for key, p, t in conn.execute(sql) for n in (key, p, t) if n}


def hide(conn: sqlite3.Connection, db_path: Path | str) -> None:
    """Show no hidden session on this connection. Without a list it does nothing."""

    hashes = read_list(db_path)
    if not hashes:
        return
    there = {row[1] for row in conn.execute("PRAGMA main.table_info(sessions)")}
    if not there.issuperset(_COLUMNS):
        raise HiddenListError(
            "Nothing is shown, because this index is too old for its list of hidden "
            "sessions. Run 'logpile sync' first."
        )
    conn.create_function("logpile_hidden", 6, matcher(hashes), deterministic=True)
    for name in VIEWS:
        # A temporary view comes before the table or view of the same name. A
        # write to it fails, so such a connection can only read sessions.
        conn.execute(
            f"CREATE TEMP VIEW {name} AS SELECT own.* FROM main.{name} AS own "
            f"WHERE {SHOWN}"
        )


def refuse_beside_list(*db_paths: Path | str) -> None:
    """Stop what can't be filtered reliably: readable uploads, cloud searches."""

    for db_path in db_paths:
        if read_list(db_path):
            raise HiddenListError(
                "This doesn't run while there is a list of hidden sessions beside "
                f"{db_path}, because it could pass them on. Searches work with "
                "--backend local."
            )


def copy_list(source: Path, destination: Path) -> None:
    """Put the list beside a copy of the database, before the copy is there."""

    hashes = read_list(source)
    if not hashes or os.path.realpath(source) == os.path.realpath(destination):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    target = Path(os.path.realpath(destination.parent)) / destination.name
    lines = sorted(hashes | read_list(target))
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(f"{line}\n" for line in lines)
        os.replace(name, f"{target}{SUFFIX}")
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
