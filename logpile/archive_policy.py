"""Which sessions the encrypted archive may upload.

The rule is default deny. A session goes up only when every fact the index
holds about it, and about every session related to it, points inside a folder
on the owner's allow list and matches nothing on the exclusion lists. The
decision uses the local index only: no transcript is opened to make it, and
results are reported as counts, never as names.

The lists live outside this repository. ``policy.json`` names them::

    {"allow": ["/abs/allow.txt"],
     "exclude": ["/abs/typed-list.txt"],
     "exclude_ids": ["/abs/session-ids.txt"],
     "unsure_words": ["/abs/words.txt"],
     "neutral": ["/abs/neutral.txt"]}

An allow file holds one repository root per line: code confirmed as public. A
neutral file (optional) holds folders a session may touch without that making
it eligible or doubtful. An id file holds one id per line. A word file
(optional) holds words, one per line, whose mention in a transcript makes it
doubtful, such as the names of mail and chat tools. A typed exclusion file holds
one directive per line:

    prefix PATH               path starts with this string
    path-contains TEXT        path contains this text
    component-contains TEXT   some folder or file name contains this text
    name-contains TEXT        the file name contains this text
    ids-file PATH             file of ids, one per line
    endings-file PATH         file of name endings, one per line

A file named by a directive may carry a pin, ``PATH@SHA256``. It must match.

``#`` starts a comment line. Matching ignores case. A missing, unreadable or
empty list, or a directive this module does not know, stops the run.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from .parsers import _PRIVATE_MARKERS, _malformed_record_field, _private_marker

ALLOW = "allow"
EXCLUDED = "excluded"
UNSURE = "unsure"
KEPT = "kept"  # By this machine's own rules (archive_gate.py).
MARKED = "marked"  # By a privacy marker in its text, whatever else it holds.
_RANK = {ALLOW: 0, UNSURE: 1, KEPT: 2, EXCLUDED: 3, MARKED: 4}

_SESSION_COLUMNS = (
    "session_id",
    "source",
    "project",
    "workspace_root",
    "worktree_root",
    "repo_root",
    "repo_name",
    "git_branch",
    "source_path",
    "shared_path",
    "parent_session_id",
    "parent_thread_id",
    "thread_id",
    "file_hash",
    "file_size",
    "visibility",
    "visibility_source",
    "reviewed_artifact_path",
)
_FOLDER_COLUMNS = ("workspace_root", "worktree_root", "repo_root")
_TEXT_COLUMNS = (
    "project",
    "workspace_root",
    "worktree_root",
    "repo_root",
    "repo_name",
    "git_branch",
    "source_path",
    "shared_path",
)
# Paths outside the home folder that hold no one's work.
_NEUTRAL_PREFIXES = (
    "/bin/",
    "/dev/",
    "/etc/",
    "/opt/homebrew/",
    "/private/etc/",
    "/private/tmp/",
    "/private/var/folders/",
    "/tmp/",
    "/usr/",
    "/var/folders/",
)
_UUID = re.compile(rb"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# A working folder is a whole string, or null where a record has none. Anything
# else after one of these keys could not be read, so it is unsure.
_CWD_KEY = re.compile(rb'"(?:cwd|workdir)"\s*(?::|\Z)')
_CWD = re.compile(rb'"(?:cwd|workdir)"\s*:\s*(?:null\b|"((?:[^"\\\n]|\\.)+)")')
# Codex keeps a call's arguments as JSON inside a string, and some calls are
# code, where a folder cannot be read.
_ARGUMENTS_KEY = re.compile(rb'"arguments"\s*:\s*"')
_ARGUMENTS = re.compile(rb'"arguments"\s*:\s*("(?:[^"\\\n]|\\.)*")')
_FOLDER_IN_CODE = re.compile(rb'"input"\s*:\s*"(?:[^"\\\n]|\\.)*?\bworkdir\b')
# A slash, or characters outside ASCII, that JSON writes as escapes. Some
# characters take two, so a run is read as one.
_ESCAPED = re.compile(r"(?:\\u(?:002[fF]|(?!00[0-7])[0-9a-fA-F]{4}))+")
_PATH_REST = rb"/[^\s\"'`<>|\\*?,;:)(\]\[{}$]+"
_TILDE_PATH = re.compile(rb"(?<![\w~/.-])~" + _PATH_REST)
# What the text check cannot judge: pictures and documents inside a transcript,
# and answers from connected accounts such as mail, chat or health data.
_IMAGE = re.compile(rb'"type"\s*:\s*"base64"|data:[\w.+-]+/[\w.+-]+;base64,')
_CONNECTED = re.compile(
    rb'"(?:name|namespace)"\s*:\s*"mcp__|"mcp_tool_call|\btools\.mcp__|codex_apps'
)
_SCAN_LIMIT = 256 * 1024 * 1024
# Raise this when the rules below change, so no older answer is used again.
_RULES_VERSION = b"5"


class PolicyError(RuntimeError):
    """The lists cannot be trusted, so nothing may be uploaded."""


def _read_lines(path: Path, digest, pin: str | None = None) -> list[str]:
    try:
        data = path.read_bytes()
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PolicyError(f"Cannot read an archive list ({type(exc).__name__}).") from (
            None
        )
    if pin is not None and hashlib.sha256(data).hexdigest() != pin:
        raise PolicyError("A pinned archive list has changed.")
    digest.update(len(data).to_bytes(8, "big") + data)
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    if not lines:
        raise PolicyError("An archive list is empty.")
    return lines


def _fold(text: str) -> str:
    """One form for every spelling: letter case, and accents kept apart or not."""

    return unicodedata.normalize("NFC", text).casefold()


@functools.lru_cache(maxsize=4096)
def dashed_names(path: str) -> frozenset[str]:
    """Claude Code's folder name for a working directory.

    Each character outside a-z and 0-9 becomes a dash, so an accent that is
    stored apart from its letter gives another name than one that isn't.
    """

    forms = (_fold(path), unicodedata.normalize("NFD", _fold(path)))
    return frozenset(re.sub(r"[^a-z0-9]", "-", form) for form in forms)


def _deepest(value: str, roots: frozenset[str]) -> int:
    """Length of the longest root that is ``value`` or contains it, else 0."""

    end = len(value)
    while end > 0:
        if value[:end] in roots:
            return end
        end = value.rfind("/", 0, end)
    return 0


@dataclass(frozen=True)
class Rules:
    allow: tuple[str, ...]
    prefixes: tuple[str, ...] = ()
    contains: tuple[str, ...] = ()
    components: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()
    endings: tuple[str, ...] = ()
    neutral: tuple[str, ...] = ()
    doubts: tuple[str, ...] = ()
    # Repositories the index knows that are not on the allow list. One nested
    # inside an allowed folder is still not allowed.
    foreign: tuple[str, ...] = ()
    digest: str = ""

    # A plan judges millions of paths against hundreds of folders and ids.
    @functools.cached_property
    def _allow_set(self) -> frozenset[str]:
        return frozenset(self.allow)

    @functools.cached_property
    def _foreign_set(self) -> frozenset[str]:
        return frozenset(self.foreign)

    @functools.cached_property
    def _id_starts(self) -> tuple[int, frozenset[str]]:
        width = min(map(len, self.ids), default=0)
        return width, frozenset(item[:width] for item in self.ids)

    def _holds_id(self, value: str) -> bool:
        width, starts = self._id_starts
        return any(
            value[at : at + width] in starts for at in range(len(value) - width + 1)
        ) and any(item in value for item in self.ids)

    def excludes_text(self, text: str) -> bool:
        """Whether one path-like value matches any exclusion."""

        value = _fold(os.path.expanduser(text))
        parts = [part for part in value.split("/") if part]
        encoded = [part for part in parts if part.startswith("-")]
        return (
            any(value.startswith(prefix) for prefix in self.prefixes)
            or any(
                part.startswith(name)
                for part in encoded
                for prefix in self.prefixes
                for name in dashed_names(prefix.rstrip("/"))
            )
            or any(item in value for item in self.contains)
            or any(
                name in part
                for part in encoded
                for item in self.contains
                for name in dashed_names(item)
            )
            or any(item in part for item in self.components for part in parts)
            or bool(parts and any(item in parts[-1] for item in self.names))
            or self._holds_id(value)
            or any(part.endswith(item) for item in self.endings for part in parts)
        )

    def allows_path(self, text: str) -> bool:
        """Whether the deepest known folder around ``text`` is an allowed one."""

        value = _fold(os.path.normpath(os.path.expanduser(text)))
        return _deepest(value, self._allow_set) > _deepest(value, self._foreign_set)

    def allows_repo(self, text: str) -> bool:
        """Whether ``text`` is an allowed root itself, or one of its worktrees."""

        value = _fold(os.path.normpath(os.path.expanduser(text)))
        return any(
            value == root or value.startswith(root + "/.claude/worktrees/")
            for root in self.allow
        )

    def tolerates_path(self, text: str) -> bool:
        value = _fold(os.path.normpath(os.path.expanduser(text)))
        home = _fold(os.path.normpath(str(Path.home())))
        return (
            self.allows_path(text)
            or (
                value.startswith(_NEUTRAL_PREFIXES)
                and not _deepest(value, frozenset({home}))
            )
            or _deepest(value, frozenset(self.neutral))
            > _deepest(value, self._foreign_set)
        )


def load_rules(policy_path: Path) -> Rules:
    """Read every list once. Any doubt raises ``PolicyError``."""

    digest = hashlib.sha256(_RULES_VERSION)
    raw = "\n".join(_read_lines(policy_path, digest))
    try:
        config = json.loads(raw)
    except ValueError:
        raise PolicyError("policy.json is not valid JSON.") from None
    known = {"allow", "exclude", "exclude_ids", "unsure_words", "neutral"}
    if not isinstance(config, dict) or set(config) - known:
        raise PolicyError("policy.json holds a key this version does not know.")
    for key in known:
        value = config.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise PolicyError(f"policy.json: {key} must be a list of file paths.")
    if not config.get("allow") or not config.get("exclude"):
        raise PolicyError("policy.json must name an allow list and an exclusion list.")

    def lines(name: str) -> list[str]:
        pinned = re.fullmatch(r"(.+)@([0-9a-f]{64})", name)
        path = Path(os.path.expanduser(pinned[1] if pinned else name))
        if not path.is_absolute():
            raise PolicyError("An archive list's path is not absolute.")
        return _read_lines(path, digest, pinned[2] if pinned else None)

    home = _fold(os.path.normpath(str(Path.home())) + "/")

    def folders(names: list[str]) -> tuple[str, ...]:
        roots = set()
        for name in names:
            for line in lines(name):
                root = _fold(os.path.normpath(os.path.expanduser(line)))
                if not os.path.isabs(root) or home.startswith(root.rstrip("/") + "/"):
                    # "/", "/Users" and the home folder would allow everything.
                    raise PolicyError("A folder list holds a folder that is too broad.")
                roots.add(root)
        return tuple(sorted(roots))

    allow = folders(config["allow"])
    found: dict[str, list[str]] = defaultdict(list)
    for name in config.get("exclude_ids", []):
        found["ids"] += [line.split()[0] for line in lines(name)]
    for name in config.get("unsure_words", []):
        found["doubts"] += lines(name)
    fields = {
        "prefix": "prefixes",
        "path-contains": "contains",
        "component-contains": "components",
        "name-contains": "names",
    }
    for name in config["exclude"]:
        for line in lines(name):
            directive, _, argument = line.partition(" ")
            argument = argument.strip()
            if not argument:
                raise PolicyError("An exclusion line has no value.")
            if directive in fields:
                if directive == "prefix":
                    argument = os.path.expanduser(argument)
                found[fields[directive]].append(argument)
            elif directive == "ids-file":
                found["ids"] += [item.split()[0] for item in lines(argument)]
            elif directive == "endings-file":
                found["endings"] += [item.split()[0] for item in lines(argument)]
            else:
                raise PolicyError("An exclusion list holds an unknown directive.")
    return Rules(
        allow=allow,
        neutral=folders(config.get("neutral", [])),
        digest=digest.hexdigest(),
        **{key: tuple(sorted({_fold(v) for v in vals})) for key, vals in found.items()},
    )


@dataclass(frozen=True)
class IndexedSession:
    """The index's facts about one session."""

    session_id: str
    values: dict[str, object]

    def __getitem__(self, key: str):
        return self.values.get(key)


@dataclass
class Unit:
    """One main transcript and the subagent transcripts stored beneath it."""

    main: IndexedSession
    children: list[IndexedSession] = field(default_factory=list)

    @property
    def members(self) -> list[IndexedSession]:
        return [self.main, *self.children]

    def session_of(self, path: Path, from_copy: bool) -> IndexedSession | None:
        """Whose transcript, or stored copy, this is. The index may not know it."""

        column = "shared_path" if from_copy else "source_path"
        return next((s for s in self.members if s[column] == str(path)), None)


class Asked(Protocol):
    """Whoever asks this machine's own rules (archive_gate.Keeper)."""

    def kept(self, conn, sessions: Iterable[IndexedSession]) -> set[str]: ...

    def may_read(self, unit: Unit, members: list) -> bool: ...

    def may_send(self, unit: Unit, members: list, hashes: dict[str, str]) -> bool: ...


@dataclass
class Selection:
    allowed: list[Unit]
    counts: Counter
    rules: Rules
    excluded_ids: frozenset[str]
    keeper: Asked


def open_index(db_path: Path) -> sqlite3.Connection:
    """Open the index without writing beside it.

    A WAL database whose ``-wal`` file is gone cannot be opened read-only the
    usual way, because SQLite would have to create one. It is then complete in
    its main file, so ``immutable`` reads it. The
    caller compares ``index_stamp`` before and after to rule out a writer.
    """

    wal = Path(f"{db_path}-wal")
    suffix = "?mode=ro" if wal.exists() else "?mode=ro&immutable=1"
    conn = sqlite3.connect(db_path.resolve().as_uri() + suffix, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN")  # Every later read sees the index as it is now.
    return conn


def index_stamp(db_path: Path) -> tuple:
    stat = db_path.stat()
    return (
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        Path(f"{db_path}-wal").exists(),
    )


def load_sessions(
    conn: sqlite3.Connection, among: Iterable[str] | None = None
) -> list[IndexedSession]:
    """What the index knows of its sessions, or only of these, by id."""

    present = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if not present.issuperset(_SESSION_COLUMNS):
        raise PolicyError("The index lacks columns the exclusions need.")
    sql, ids = f"SELECT {', '.join(_SESSION_COLUMNS)} FROM sessions", ()
    if among is not None:
        sql += " WHERE session_id IN (SELECT value FROM json_each(?))"
        ids = (json.dumps(list(among)),)
    return [
        IndexedSession(row["session_id"], dict(row)) for row in conn.execute(sql, ids)
    ]


def touched_paths(conn: sqlite3.Connection, session_id: str) -> Iterator[str]:
    for row in conn.execute(
        "SELECT raw_path, normalized_path FROM session_paths WHERE session_id = ?",
        (session_id,),
    ):
        yield from row


def used_tools(conn: sqlite3.Connection, session_id: str) -> set[str | None]:
    rows = conn.execute(
        "SELECT DISTINCT tool_name FROM tool_calls WHERE session_id = ?", (session_id,)
    )
    return {row[0] for row in rows}


def _judge_facts(rules: Rules, session: IndexedSession) -> str:
    texts = [str(session[name]) for name in _TEXT_COLUMNS if session[name]]
    ids = [
        _fold(str(session[name]))
        for name in ("session_id", "thread_id", "parent_session_id", "parent_thread_id")
        if session[name]
    ]
    if any(item in value for item in rules.ids for value in ids):
        return EXCLUDED
    if session["visibility"] == "private":
        return EXCLUDED
    if any(rules.excludes_text(text) for text in texts):
        return EXCLUDED
    if not all(session[n] for n in ("session_id", "workspace_root", "source_path")):
        return UNSURE
    if session["visibility"] not in ("unlisted", "public"):
        return UNSURE
    # The index records no repository when a worktree was gone by sync time;
    # its folder still says which repository it belonged to.
    repo = session["repo_root"] or session["workspace_root"]
    if session["file_size"] is None or not rules.allows_repo(str(repo)):
        return UNSURE
    folders = [str(session[name]) for name in _FOLDER_COLUMNS if session[name]]
    return ALLOW if all(rules.allows_path(folder) for folder in folders) else UNSURE


def _judge_path(rules: Rules, text: str) -> str:
    if not text or not text.strip():
        return UNSURE
    try:
        if rules.excludes_text(text):
            return EXCLUDED
        expanded = os.path.expanduser(text)
    except ValueError:
        return UNSURE  # No folder can have this name.
    if os.path.isabs(expanded):
        return ALLOW if rules.tolerates_path(expanded) else UNSURE
    # Relative paths stay in the working folder unless they climb out.
    return UNSURE if ".." in Path(text).parts else ALLOW


def _judge_touched(judge: Callable[[str], str], paths: Iterable[str]) -> str:
    verdict = ALLOW
    for text in paths:
        found = judge(text)
        if found == EXCLUDED:
            return EXCLUDED
        if found == UNSURE:
            verdict = UNSURE
    return verdict


def _whole_words(words: Iterable[str]) -> re.Pattern | None:
    """Match any of these on its own; a short one turns up inside others."""

    # JSON writes a quote or a backslash with another backslash.
    forms = {f for w in words for f in (w, json.dumps(w, ensure_ascii=False)[1:-1])}
    if not forms:
        return None
    word = b"|".join(re.escape(form.encode()) for form in sorted(forms))
    return re.compile(rb"(?<![a-z0-9])(?:" + word + rb")(?![a-z0-9])")


def _text_patterns(
    rules: Rules,
) -> tuple[list[bytes], re.Pattern | None, re.Pattern | None, re.Pattern]:
    """What to look for in a transcript: exact texts, words, doubts, home paths."""

    home = _fold(os.path.normpath(str(Path.home())))
    exact = {
        *rules.ids,
        *rules.prefixes,
        *(n for prefix in rules.prefixes for n in dashed_names(prefix.rstrip("/"))),
        *(prefix.replace(home, "~") for prefix in rules.prefixes),
    }
    words = {*rules.contains, *rules.components, *rules.names, *rules.endings}
    words |= {name for word in words for name in dashed_names(word)}
    exact |= {json.dumps(item, ensure_ascii=False)[1:-1] for item in exact}
    return (
        [item.encode() for item in exact],
        _whole_words(words),
        _whole_words(rules.doubts),
        re.compile(re.escape(home.encode()) + _PATH_REST),
    )


def _read_whole(handle) -> bytes | None:
    """The file in one piece, so nothing hides at an edge; None if too long."""

    parts, size = [], 0
    while part := handle.read(4 * 1024 * 1024):
        parts.append(part)
        size += len(part)
        if size > _SCAN_LIMIT:
            return None
    return b"".join(parts)


def _named_folders(text: bytes) -> tuple[set[str], bool]:
    """The working folders a text names, and whether each could be read whole."""

    found: set[str] = set()
    whole = len(_CWD_KEY.findall(text)) == len(_CWD.findall(text))
    whole = whole and not _FOLDER_IN_CODE.search(text)
    arguments = _ARGUMENTS.findall(text)
    whole = whole and len(arguments) == len(_ARGUMENTS_KEY.findall(text))
    for raw in set(_CWD.findall(text)) - {b""}:
        try:
            found.add(json.loads(b'"' + raw + b'"'))
        except ValueError:
            whole = False
    for raw in set(arguments):
        try:
            inside = json.loads(raw)
            json.loads(inside)
            more, readable = _named_folders(inside.encode())
        except (ValueError, RecursionError):
            whole = False
        else:
            found |= more
            whole = whole and readable
    return found, whole


def _all_records(name: str, text: bytes) -> bool:
    """Whether the text is whole, and each line of a transcript a whole record."""

    if b"\0" in text:
        return False
    try:
        text.decode()
        return not name.endswith(".jsonl") or all(
            isinstance(json.loads(line), dict)
            for line in text.split(b"\n")
            if line.strip()
        )
    except (ValueError, RecursionError):
        return False


def _is_transcript(name: str) -> bool:
    """Every transcript names its folder; a workflow's journal of results doesn't."""

    return name.endswith(".jsonl") and not name.endswith("/journal.jsonl")


def worst(*verdicts: str) -> str:
    """The one that weighs most."""

    return max(verdicts, key=_RANK.__getitem__)


def _says_private(name: str, text: bytes) -> bool:
    """Whether a transcript carries a privacy marker, as a sync would find it.

    Any other file, such as a tool's long answer or a workflow's results, holds
    no messages, so there the marker counts wherever it stands. So it does in a
    record of an unknown shape, which a sync passes over.
    """

    if not _is_transcript(name):
        return any(marker.encode() in text for marker in _PRIVATE_MARKERS)
    if b"private" not in text and b"\\u00" not in text:
        return False
    for line in text.split(b"\n"):
        with contextlib.suppress(ValueError, RecursionError):
            record = json.loads(line)
            if not isinstance(record, dict):
                continue
            if _malformed_record_field(record):
                plain = json.dumps(record, ensure_ascii=False)
                if any(marker in plain for marker in _PRIVATE_MARKERS):
                    return True
            elif _private_marker([record]):
                return True
    return False


def scan(rules: Rules, excluded_ids: frozenset[str], name: str, handle) -> str:
    """Judge an already allowed file by its own text, on this machine only.

    The index knows a session's first working folder but not later ones, does
    not know every fork, and does not see what a shell command read. This looks
    for any excluded path, name or session id, for a privacy marker, which may be
    newer than the last sync, and for any working folder or path in the home
    folder that lies outside the allowed ones. What it cannot
    read whole (long, broken or binary files, pictures) or place (connected
    accounts) is unsure.
    """

    text = _read_whole(handle)
    if text is None:
        return UNSURE
    if _says_private(name, text):
        return MARKED
    exact, words, doubts, home_paths = _text_patterns(rules)
    plain = _ESCAPED.sub(
        lambda run: json.loads(f'"{run[0]}"'), text.decode("utf-8", "replace")
    )
    folded = _fold(plain).replace("\\/", "/").encode("utf-8", "replace")
    if any(item in folded for item in exact) or (words and words.search(folded)):
        return EXCLUDED
    if any(m.decode() in excluded_ids for m in set(_UUID.findall(folded))):
        return EXCLUDED
    folders, certain = _named_folders(text)
    transcript = _is_transcript(name)
    certain = (
        certain
        and (any(_CWD.findall(text)) or not transcript)
        and _all_records(name, text)
        and not _IMAGE.search(text)
        and not _CONNECTED.search(text)
        and not (doubts and doubts.search(folded))
    )
    for raw in {*home_paths.findall(folded), *_TILDE_PATH.findall(folded)}:
        # A full stop may end the sentence, and "/.." may belong to the path.
        for path in (raw.rstrip(b"./"), re.sub(rb"(?<![/.])\.+$|/+$", b"", raw)):
            folders.add(path.decode("utf-8", "replace"))
    for folder in folders:
        try:
            if rules.excludes_text(folder):
                return EXCLUDED
            certain = certain and rules.tolerates_path(folder)
        except ValueError:
            certain = False  # No folder can have this name.
    return ALLOW if certain else UNSURE


def _families(sessions: list[IndexedSession]) -> dict[str, str]:
    """Map each session to its family: parents, children and shared folders."""

    root: dict[str, str] = {}

    def find(key: str) -> str:
        root.setdefault(key, key)
        while root[key] != key:
            root[key] = root[root[key]]
            key = root[key]
        return key

    for session in sessions:
        own = find(f"s:{session.session_id}")
        links = [
            f"s:{session[name]}" for name in ("parent_session_id",) if session[name]
        ]
        links += [
            f"t:{session[name]}"
            for name in ("thread_id", "parent_thread_id")
            if session[name]
        ]
        if session["source_path"]:
            links.append(f"p:{main_transcript(str(session['source_path']))}")
        for link in links:
            root[find(link)] = own
            own = find(own)
    return {s.session_id: find(f"s:{s.session_id}") for s in sessions}


def main_transcript(source_path: str) -> str:
    """The main transcript a path belongs to (itself, unless a subagent's)."""

    head, marker, _ = source_path.partition("/subagents/")
    return f"{head}.jsonl" if marker else source_path


def select(conn: sqlite3.Connection, rules: Rules, keeper: Asked) -> Selection:
    """Choose the sessions that may go up; count the rest by reason."""

    sessions = load_sessions(conn)
    known_roots = {
        _fold(os.path.normpath(str(s["repo_root"]))) for s in sessions if s["repo_root"]
    }
    rules = replace(
        rules,
        foreign=tuple(sorted(r for r in known_roots if not rules.allows_repo(r))),
    )
    family_of = _families(sessions)
    threads = {str(s["thread_id"]) for s in sessions if s["thread_id"]}
    present = {s.session_id for s in sessions}
    paths = Counter(str(s["source_path"]) for s in sessions)
    verdicts: dict[str, str] = defaultdict(lambda: ALLOW)

    def worsen(session: IndexedSession, verdict: str) -> None:
        family = family_of[session.session_id]
        if _RANK[verdict] > _RANK[verdicts[family]]:
            verdicts[family] = verdict

    for session in sessions:
        worsen(session, _judge_facts(rules, session))
        parent, thread = session["parent_session_id"], session["parent_thread_id"]
        if (parent and parent not in present) or (thread and thread not in threads):
            worsen(session, UNSURE)  # Nothing is known about where it came from.
        path = str(session["source_path"])
        if paths[path] > 1 or not paths[main_transcript(path)]:
            worsen(session, UNSURE)  # Two sessions in one file, or no main session.
    # An unsure family is still checked for excluded paths: a transcript that
    # names an excluded session is excluded too, so that list must be whole.
    # Sessions share many of their paths, so recent answers are kept.
    judge = functools.lru_cache(maxsize=1 << 18)(functools.partial(_judge_path, rules))
    for session in sessions:
        if verdicts[family_of[session.session_id]] != EXCLUDED:
            worsen(
                session, _judge_touched(judge, touched_paths(conn, session.session_id))
            )
        if verdicts[family_of[session.session_id]] == ALLOW:
            tools = used_tools(conn, session.session_id)
            # Logpile records a call without a name as "unknown".
            if any(
                (name or "").strip() in ("", "unknown")
                or name.startswith(("mcp__", "_"))
                for name in tools
            ):
                worsen(session, UNSURE)  # It may have read a connected account.
    # Last, as this machine's rules take a while for many sessions.
    left = [s for s in sessions if verdicts[family_of[s.session_id]] == ALLOW]
    kept = keeper.kept(conn, left)
    for session in left:
        if session.session_id in kept:
            worsen(session, KEPT)

    counts: Counter = Counter()
    units: dict[str, Unit] = {}
    children: list[IndexedSession] = []
    for session in sessions:
        verdict = verdicts[family_of[session.session_id]]
        counts[f"{verdict}_sessions"] += 1
        counts[f"{verdict}_bytes"] += int(session["file_size"] or 0)
        if verdict != ALLOW:
            continue
        path = str(session["source_path"])
        if main_transcript(path) == path:
            units[path] = Unit(session)
        else:
            children.append(session)
    for child in children:
        units[main_transcript(str(child["source_path"]))].children.append(child)
    return Selection(
        allowed=[units[path] for path in sorted(units)],
        counts=counts,
        rules=rules,
        excluded_ids=frozenset(
            match.decode()
            for session in sessions
            if verdicts[family_of[session.session_id]] == EXCLUDED
            for name in ("session_id", "thread_id")
            if session[name]
            for match in _UUID.findall(str(session[name]).lower().encode())
        ),
        keeper=keeper,
    )
