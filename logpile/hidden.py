"""Sessions that no search and no page may show, though they stay in the index.

``<database>.hidden`` beside the database lists them, one SHA-256 per line, of a
session's id or of a folder's name (a workflow run, say)::

    printf %s SESSION_ID | shasum -a 256

A name hides its session and everything below it: sub-agents, and all that lies
in a folder of that name. The list holds hashes so that it doesn't point to what
it hides. Nothing is deleted, and nothing of a hidden session is opened.

Every connection that shows sessions calls ``hide``. It puts filtered views in
front of ``sessions`` and ``session_catalog``, for that connection only. This is a
filter for Logpile's own commands and pages: whoever opens the database file
or the shared copies directly goes around it.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import sqlite3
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
