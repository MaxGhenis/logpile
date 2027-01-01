"""What this machine's own rules keep here, whatever the archive's lists allow.

The archive's lists (archive_policy.py) say which sessions may go up. Two others
speak of single files too: the hidden sessions (hidden.py) and the local rules
(local_rules.py). A session goes up with its whole folder, in which the index
doesn't know every file. So both are asked about each file of a session, right
before it is read and again before it goes, and about the folders it names. If
one file has to stay, the whole session stays.

An upload of many sessions takes hours, and the lists and the index go on
meanwhile. So each of these questions reads them anew, and asks about the whole
family of the session as the index has it then: what it was forked from, its
forks and its agents. If that isn't the family that was chosen, the session waits
for the next push, which chooses anew.
"""

from __future__ import annotations

import contextlib
import errno
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from .archive_policy import (
    IndexedSession,
    PolicyError,
    Unit,
    families,
    load_sessions,
    open_index,
)
from .hidden import (
    HiddenListError,
    hidden_sessions,
    matcher,
    read_lists,
)
from .local_rules import Gate, LocalRulesError, load_local_rules
from .sync import repository_roots

if TYPE_CHECKING:
    from .archive import Member


# These change with every line of a session. In a relative they say nothing new.
_GROWS = ("file_hash", "file_size")


class _Families:
    """The sessions of one moment, by family."""

    def __init__(self, sessions: Iterable[IndexedSession]) -> None:
        sessions = list(sessions)
        self._name_of = families(sessions)
        self._rows: dict[str, dict[str, dict]] = defaultdict(dict)
        for session in sessions:
            name = self._name_of[session.session_id]
            self._rows[name][session.session_id] = session.values

    def of(self, unit: Unit) -> dict[str, dict]:
        return self._rows.get(self._name_of.get(unit.main.session_id), {})


class Keeper:
    """Asks the hidden list and the local rules as they are at that moment."""

    def __init__(self, db: Path, home: Path) -> None:
        self._db = db
        self._home = home
        self._roots = repository_roots()
        # What was there once must not be gone later in the same run.
        self._had_rules, self._had_lists = False, frozenset()
        self._chosen = _Families([])
        self._families = self._chosen
        self._families_at: tuple | None = None

    def _gate(self, conn: sqlite3.Connection) -> Gate:
        rules = load_local_rules(self._home, conn, remember=False)
        gate = Gate(rules, conn, self._roots, remember=False)
        lists = read_lists(self._db)
        if hashes := frozenset().union(*lists.values()):
            gate.listed = matcher(hashes)
        if (self._had_rules and not rules.in_use) or not self._had_lists <= set(lists):
            raise PolicyError(
                "The local rules or the list of hidden sessions were there when this "
                "began and are gone. Look at them, then start again."
            )
        self._had_rules, self._had_lists = rules.in_use, frozenset(lists)
        return gate

    @contextlib.contextmanager
    def _asking(self) -> Iterator[tuple[sqlite3.Connection, Gate]]:
        """The index and the rules as they are now. Any doubt about them stops all."""

        stamp = self._stamp()
        with _doubt_stops(), contextlib.closing(open_index(self._db)) as conn:
            self._look_again(conn, stamp)
            yield conn, self._gate(conn)

    def kept(
        self, conn: sqlite3.Connection, sessions: Iterable[IndexedSession]
    ) -> set[str]:
        """The ids of those that have to stay, by what the index knows of them."""

        sessions = list(sessions)
        self._chosen = _Families(sessions)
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
        now = self._families.of(unit)
        files = []  # Each with its row, and so with the session's folders.
        for member in members:
            known = unit.session_of(member.path, member.from_copy)
            files.append((member.path, now.get(known.session_id) if known else None))
        # All at once, as each question costs much the same.
        gate.learn([*files, *((None, row) for row in now.values())])
        if gate.listed and hidden_sessions(conn, gate.listed, now):
            return False
        if gate.closed_rows(now.values()):
            return False
        if not all(gate.allows(path, row) for path, row in files):
            return False
        own = {session.session_id for session in unit.members}

        def known(family: dict[str, dict]) -> dict[str, dict]:
            return {
                name: row if name in own else {**row, **dict.fromkeys(_GROWS)}
                for name, row in family.items()
            }

        if known(now) != known(self._chosen.of(unit)):
            raise OSError(errno.ESTALE, "The index has changed")
        return True

    def _look_again(self, conn: sqlite3.Connection, stamp: tuple) -> None:
        """Take the families from what ``conn`` sees, if anything may be new.

        ``stamp`` is older than the connection. While it holds, nothing was
        written before or after the connection's first look.
        """

        conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()  # That look.
        if self._stamp() == stamp and self._families_at == stamp:
            return
        self._families = _Families(load_sessions(conn))
        self._families_at = stamp if self._stamp() == stamp else None

    def _stamp(self) -> tuple:
        stats = []
        db = self._db.resolve()  # SQLite writes beside the real file.
        for path in (db, Path(f"{db}-wal")):
            with contextlib.suppress(FileNotFoundError):
                stat = path.stat()
                stats.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        return tuple(stats)


@contextlib.contextmanager
def _doubt_stops() -> Iterator[None]:
    try:
        yield
    except (HiddenListError, LocalRulesError) as exc:
        raise PolicyError(str(exc)) from None
    except sqlite3.Error:
        raise PolicyError("The index can't be read.") from None
