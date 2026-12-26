"""Sessions that no search and no page may show, though they stay in the index.

``<database>.hidden`` beside the database lists them, one SHA-256 per line, of a
session's id or of a folder's name (a workflow run, say)::

    printf %s SESSION_ID | shasum -a 256

A name hides its session and everything below it: sub-agents, and all that lies
in a folder of that name. The list holds hashes so that it doesn't point to what
it hides. Nothing is deleted, and nothing of a hidden session is opened.

Every connection that shows sessions calls ``hide``. It puts filtered views in
front of ``sessions`` and ``session_catalog``, for that connection only. A copy
of the database takes the list along, an upload leaves hidden files out, and
what the cloud commands read is filtered too. This is a filter for Logpile's own
commands and pages: whoever opens the database file or the shared copies
directly goes around it.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

SUFFIX = ".hidden"
_HASH = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The web page (web/src/lib/hidden.ts) reads the same columns by the same rules.
COLUMNS = (
    "session_id",
    "thread_id",
    "parent_session_id",
    "parent_thread_id",
    "source_path",
    "shared_path",
)
SHADOWED = ("sessions", "session_catalog")


class HiddenListError(RuntimeError):
    """The list is there but can't be used, so nothing may be shown."""


def read_list(db_path: Path | str) -> frozenset[str]:
    path = f"{os.path.realpath(db_path)}{SUFFIX}"
    try:
        with open(path, encoding="utf-8") as handle:
            lines = [line.strip().lower() for line in handle]
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError):
        raise HiddenListError(
            "The list of hidden sessions can't be read, so nothing is shown."
        ) from None
    hashes = [line for line in lines if line and not line.startswith("#")]
    if not all(_HASH.fullmatch(line) for line in hashes):
        raise HiddenListError(
            "The list of hidden sessions has a line that is no SHA-256, so nothing "
            "is shown."
        )
    return frozenset(hashes)


def matcher(hashes: frozenset[str]):
    """A function that says whether an id or a path names something on the list.

    A name counts whole, as a part of the path, without its ending, or as a UUID
    inside a longer name. The index has far fewer folders than sessions, so each
    folder is looked at once.
    """

    @functools.lru_cache(maxsize=1 << 16)
    def name_listed(name: str) -> bool:
        names = {name, name.split(".")[0], *_UUID.findall(name)}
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
                folder, _, name = str(value).lower().rpartition("/")
                if name_listed(name) or (folder and folder_listed(folder)):
                    return 1
        return 0

    return is_hidden


def hide(conn: sqlite3.Connection, db_path: Path | str) -> None:
    """Show no hidden session on this connection. Without a list it does nothing."""

    hashes = read_list(db_path)
    if not hashes:
        return
    conn.create_function(
        "logpile_hidden", len(COLUMNS), matcher(hashes), deterministic=True
    )
    for name in SHADOWED:
        # A temporary view comes before the table or view of the same name. A
        # write to it fails, so such a connection can only read sessions.
        conn.execute(
            f"CREATE TEMP VIEW {name} AS SELECT * FROM main.{name} "
            f"WHERE NOT logpile_hidden({', '.join(COLUMNS)})"
        )


def shown_rows(rows: list[dict], db_path: Path | str) -> list[dict]:
    """The rows of a cloud answer that belong to no hidden session."""

    is_hidden = matcher(read_list(db_path))
    keys = ("session_id", "relative_path", "source_path")
    return [row for row in rows if not is_hidden(*(row.get(key) for key in keys))]


def hidden_files(db_path: Path | str | None) -> Callable[[Path], bool] | None:
    """Says whether a transcript file is hidden; None if there is no list.

    The path of Logpile's own copy doesn't name the session above it, and a
    reviewed copy is named by its content, so the index says which are hidden.
    """

    hashes = read_list(db_path) if db_path else frozenset()
    if not hashes:
        return None
    is_hidden = matcher(hashes)
    names: set[str] = set()
    if Path(db_path).is_file():
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.create_function("logpile_hidden", len(COLUMNS), is_hidden)
            for paths in conn.execute(
                "SELECT source_path, shared_path, reviewed_artifact_path FROM sessions "
                f"WHERE logpile_hidden({', '.join(COLUMNS)})"
            ):
                names.update(Path(path).name for path in paths if path)
    return lambda path: path.name in names or bool(is_hidden(path))


def copy_list(source: Path, destination: Path) -> None:
    """Put the list beside a copy of the database, before the copy is there."""

    hashes = read_list(source)
    if not hashes:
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
