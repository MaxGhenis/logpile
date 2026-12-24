"""Which transcripts Logpile may open on this machine.

A machine can have session files that no script may open. A rule file says
which. It belongs to the machine, so its place is a setting and not part of
Logpile: ``~/.logpile-rules`` holds the path of a Python file with one function::

    closed(paths) -> the ones among them that must stay closed

It is asked about transcripts and about the folders that sessions ran in. Any
doubt keeps a file closed: if the rule file is missing, broken or unclear, a
sync opens nothing. Once a sync has used rules, one without the setting stops
too, so that losing it can't open everything. The single word ``none`` in the
setting means that nothing is off limits.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path

from .db import get_meta, set_meta

SETTING = ".logpile-rules"
_IN_USE = "local_rules_in_use"


class LocalRulesError(RuntimeError):
    """The rules can't be trusted, so nothing may be opened."""


class LocalRules:
    """Answers of one rule file, each asked for once."""

    def __init__(self, closed: Callable[[list[str]], Iterable[str]] | None) -> None:
        self._closed = closed
        self._open: dict[str, bool] = {}
        self.in_use = closed is not None

    def learn(self, paths: Iterable[str | Path | None]) -> None:
        """Ask about all of these at once. Each call reads the rules' lists."""

        if self._closed is None:
            return
        asked = sorted({str(path or "") for path in paths} - self._open.keys())
        if not asked:
            return
        try:
            closed = set(self._closed(list(asked)))
        except (Exception, SystemExit) as exc:
            # Its message could hold what the rules are about.
            raise LocalRulesError(
                f"The local rules failed ({type(exc).__name__}); nothing was opened."
            ) from None
        if not closed <= set(asked):
            raise LocalRulesError("The local rules named files nobody asked about.")
        self._open.update((path, path not in closed) for path in asked)

    def allow(self, *paths: str | Path | None) -> bool:
        """Whether every one of these is open. An empty path is a doubt."""

        if self._closed is None:
            return True
        self.learn(paths)
        return all(path and self._open[str(path)] for path in paths)


NO_RULES = LocalRules(None)


def load_local_rules(
    home: Path, conn: sqlite3.Connection, *, remember: bool = True
) -> LocalRules:
    """This machine's rules, or a stop if they were in use and are gone.

    ``remember`` notes in the index that rules are in use, or no longer.
    """

    setting = Path(home) / SETTING
    try:
        place = setting.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if get_meta(conn, _IN_USE) == "1":
            raise LocalRulesError(
                f"The setting ~/{SETTING} is gone, so nothing was opened. Put it "
                "back, or write the word none into it to sync without rules."
            ) from None
        return NO_RULES
    except (OSError, ValueError):
        raise LocalRulesError(f"~/{SETTING} can't be read.") from None
    if place == "none":
        if remember:
            set_meta(conn, _IN_USE, None)
        return NO_RULES
    if remember:
        set_meta(conn, _IN_USE, "1")
    path = Path(place).expanduser()
    if not path.is_absolute():
        raise LocalRulesError(f"~/{SETTING} must hold an absolute path, or none.")
    try:
        spec = importlib.util.spec_from_file_location("_logpile_local_rules", path)
        rules = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)
        return LocalRules(rules.closed)
    except (Exception, SystemExit) as exc:
        raise LocalRulesError(
            f"The local rules can't be loaded ({type(exc).__name__}); nothing was opened."
        ) from None
