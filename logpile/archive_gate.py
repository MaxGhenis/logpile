"""What this machine's own rules keep here, whatever the archive's lists allow.

The archive's lists (archive_policy.py) say which sessions may go up. Two others
speak of single files too: the hidden sessions (hidden.py) and the local rules
(local_rules.py). A session goes up with its whole folder, in which the index
doesn't know every file. So both are asked about each file of a session, right
before it is read and again before it goes, and about the folders it names. If
one file has to stay, the whole session stays.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from .archive_policy import IndexedSession, PolicyError, Unit, open_index
from .hidden import HiddenListError, hidden_sessions, matcher, read_list
from .local_rules import Gate, LocalRulesError, load_local_rules
from .sync import repository_roots

if TYPE_CHECKING:
    from .archive import Member


class Keeper:
    """Asks the hidden list and the local rules as they are at that moment."""

    def __init__(self, db: Path, home: Path) -> None:
        self._db = db
        self._home = home
        self._roots = repository_roots()

    @contextlib.contextmanager
    def _asking(self, conn: sqlite3.Connection | None = None) -> Iterator[Gate]:
        """A gate that knows no older answer. Any doubt about the rules stops all."""

        own = None
        try:
            if conn is None:
                conn = own = open_index(self._db)
            rules = load_local_rules(self._home, conn, remember=False)
            gate = Gate(rules, conn, self._roots, remember=False)
            if hashes := read_list(self._db):
                gate.listed = matcher(hashes)
            yield gate
        except (HiddenListError, LocalRulesError) as exc:
            raise PolicyError(str(exc)) from None
        except sqlite3.Error:
            raise PolicyError("The index can't be read.") from None
        finally:
            if own is not None:
                own.close()

    def kept(
        self, conn: sqlite3.Connection, sessions: Iterable[IndexedSession]
    ) -> set[str]:
        """The ids of those that have to stay, by what the index knows of them."""

        with self._asking(conn) as gate:
            hidden = hidden_sessions(conn, gate.listed) if gate.listed else set()
            return gate.closed_rows(s.values for s in sessions) | hidden

    def may_read(self, unit: Unit, members: list[Member]) -> bool:
        """Whether each file that would go up may be opened."""

        with self._asking() as gate:
            files = [(member.path, _row(unit, member)) for member in members]
            gate.learn(files)
            return all(gate.allows(path, row) for path, row in files)

    def may_send(
        self, unit: Unit, members: list[Member], hashes: dict[str, str]
    ) -> bool:
        """Whether that still holds, and holds for each folder that they name.

        Raises OSError if a file isn't the one whose hash is given.
        """

        if not self.may_read(unit, members):
            return False
        with self._asking() as gate:
            return all(
                gate.looks_open(
                    member.path,
                    member.size,
                    hashes[member.name],
                    # One that names no folder belongs to the main session's.
                    _row(unit, member) or unit.main.values,
                )
                for member in members
                if member.name.endswith(".jsonl")
            )


def _row(unit: Unit, member: Member) -> dict[str, object] | None:
    """What the index knows of this file, which can be nothing."""

    column = "shared_path" if member.from_copy else "source_path"
    return next((s.values for s in unit.members if s[column] == str(member.path)), None)
