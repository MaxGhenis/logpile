"""What this machine's own rules keep here, whatever the archive's lists allow.

The archive's lists (archive_policy.py) say which sessions may go up. Two others
speak of single files too: the hidden sessions (hidden.py) and the local rules
(local_rules.py). A session goes up with its whole folder, in which the index
doesn't know every file. So both are asked about each file of a session, right
before it is read and again before it goes, and about the folders it names. If
one file has to stay, the whole session stays.

An upload of many sessions takes hours, and the lists and the index go on
meanwhile. So each of these questions reads them anew. Nothing is taken from the
moment when the sessions were chosen, except that there were rules or a list.
"""

from __future__ import annotations

import contextlib
import errno
import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from .archive_policy import (
    IndexedSession,
    PolicyError,
    Unit,
    load_sessions,
    open_index,
)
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
        # What was there once must not be gone later in the same run.
        self._had_rules = self._had_list = False

    def _gate(self, conn: sqlite3.Connection) -> Gate:
        rules = load_local_rules(self._home, conn, remember=False)
        gate = Gate(rules, conn, self._roots, remember=False)
        if hashes := read_list(self._db):
            gate.listed = matcher(hashes)
        if (self._had_rules and not rules.in_use) or (self._had_list and not hashes):
            raise PolicyError(
                "The local rules or the list of hidden sessions were there when this "
                "began and are gone. Look at them, then start again."
            )
        self._had_rules, self._had_list = rules.in_use, bool(hashes)
        return gate

    @contextlib.contextmanager
    def _asking(self) -> Iterator[tuple[sqlite3.Connection, Gate]]:
        """The index and the rules as they are now. Any doubt about them stops all."""

        with _doubt_stops(), contextlib.closing(open_index(self._db)) as conn:
            yield conn, self._gate(conn)

    def kept(
        self, conn: sqlite3.Connection, sessions: Iterable[IndexedSession]
    ) -> set[str]:
        """The ids of those that have to stay, by what the index knows of them."""

        with _doubt_stops():
            gate = self._gate(conn)
            hidden = hidden_sessions(conn, gate.listed) if gate.listed else set()
            return gate.closed_rows(s.values for s in sessions) | hidden

    def may_read(self, unit: Unit, members: list[Member]) -> bool:
        """Whether each file that would go up may be opened.

        Raises OSError if the index says something else of the session by now.
        """

        with self._asking() as (conn, gate):
            return self._all_open(conn, gate, unit, members)

    def may_send(
        self, unit: Unit, members: list[Member], hashes: dict[str, str]
    ) -> bool:
        """Whether that still holds, and holds for each folder that they name.

        Raises OSError also if a file isn't the one whose hash is given.
        """

        with self._asking() as (conn, gate):
            return self._all_open(conn, gate, unit, members) and all(
                gate.looks_open(
                    member.path,
                    member.size,
                    hashes[member.name],
                    # One that names no folder belongs to the main session's.
                    (
                        unit.session_of(member.path, member.from_copy) or unit.main
                    ).values,
                )
                for member in members
                if member.name.endswith(".jsonl")
            )

    def _all_open(
        self, conn: sqlite3.Connection, gate: Gate, unit: Unit, members: list[Member]
    ) -> bool:
        ids = [session.session_id for session in unit.members]
        now = {s.session_id: s.values for s in load_sessions(conn, ids)}
        files = []  # Each with its row, and so with the session's folders.
        for member in members:
            known = unit.session_of(member.path, member.from_copy)
            files.append((member.path, now.get(known.session_id) if known else None))
        gate.learn(files)  # All at once, as each question costs much the same.
        if gate.listed and hidden_sessions(conn, gate.listed, ids):
            return False
        if not all(gate.allows(path, row) for path, row in files):
            return False
        if any(now.get(s.session_id) != s.values for s in unit.members):
            raise OSError(errno.ESTALE, "The index has changed")
        return True


@contextlib.contextmanager
def _doubt_stops() -> Iterator[None]:
    try:
        yield
    except (HiddenListError, LocalRulesError) as exc:
        raise PolicyError(str(exc)) from None
    except sqlite3.Error:
        raise PolicyError("The index can't be read.") from None
