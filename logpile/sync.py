"""Sync JSONL sessions to a shared directory and update the SQLite index."""

import errno
import fcntl
import fnmatch
import hashlib
import itertools
import json
import math
import os
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from itertools import chain
from pathlib import Path

from . import apfs, hidden
from .db import (
    SEARCH_INDEX_VERSION,
    apply_message_claims,
    defer_storage_transition,
    defer_storage_transitions,
    delete_transcript_checkpoint,
    drain_native_refresh,
    ensure_user,
    get_db,
    get_meta,
    get_transcript_checkpoint,
    get_user_by_identifier,
    heed_marker,
    init_db,
    insert_session_daily_usage,
    insert_session_paths,
    insert_tool_calls,
    iter_transcript_checkpoints,
    normalize_username,
    put_transcript_checkpoint,
    queue_native_refresh,
    refresh_native_usage,
    refresh_session_publication_metadata,
    resolve_session_visibility,
    set_meta,
    settled_visibility,
    storage_locked,
    transition_session_visibility,
    upsert_session,
)
from .discovery import (
    claude_projects_root,
    codex_session_roots,
    discover_transcripts,
    transcripts_under,
)
from .diskguard import DiskGuardPolicy, check_disk_space, list_local_snapshots
from .local_rules import Gate, load_local_rules
from .objectives import SESSION_OBJECTIVE_VERSION, derive_session_objective
from .origins import SESSION_ORIGIN_VERSION, derive_session_origin
from .parsers import (
    PrivateSessionMarker,
    claude_session_id,
    file_hash,
    find_private_marker,
    parse_claudecode_session,
    parse_codex_session,
    parse_transcript,
    remove_parse_state,
    transcript_lineage,
)
from .search import (
    SearchTranscriptReadError,
    backfill_search_index,
    holds_indexed_text,
    holds_recorded_revision,
    update_session_search_index,
)
from .transcript_io import TranscriptScan, scan_transcript

SESSION_ACTIVITY_VERSION = 1
SESSION_NARRATIVE_VERSION = 1
SESSION_IDENTITY_VERSION = 1
# 4: codex replay-burst deltas (resume snapshots no longer re-count history),
#    Claude cache_creation capture, per-day usage rows, file size/mtime.
# 5: cross-session Claude dedup — parses emit message_claims and native_*
#    columns are claims-derived (db.CLAIMS_TOKEN_VERSION).
# 6: ISO-8601 timestamps are normalized to UTC before daily usage bucketing.
# 7: structural Codex replay/reset accounting, explicit residual daily usage,
#    and exact Claude cache-creation subtype accounting.
# v8 restricts first-user extraction to explicit plaintext content blocks.
# Reparse v7 rows so tool-result/thinking dictionaries cannot survive in
# first_user_message or its derived session_goal and then enter search.
# v9 additionally keeps isMeta (harness-injected) records out of
# first_user_message and its derived session_goal.
# v10 keeps injected codex AGENTS.md payloads out of first_user_message —
# the v9 fix covered Claude isMeta records only, so the ~12.6k polluted
# codex titles survived the v9 reparse.
SESSION_TOKEN_VERSION = 10
# Stamped on a row whenever a full parse recomputes its structural fields
# (workspace/worktree/repo, activity, narrative, origin, session paths). The
# legacy "structure missing" heuristics below cannot tell a never-computed
# field from a legitimately empty one (a session run from "/" has no repo
# name; tool calls without file arguments leave no path rows), so a stamped
# row is settled even when those fields are empty.
SESSION_STRUCTURE_VERSION = 1

# Default wall-clock budget for one sync. A budget-limited sync commits what
# it finished and the next run resumes; see SyncLimits.
DEFAULT_SYNC_BUDGET_SECONDS = 900.0
# Transcripts at least this large that were modified within the idle window
# keep a resumable parse state, so an append is parsed from where the last
# sync stopped instead of from byte 0. Smaller or idle transcripts reparse.
DEFAULT_PARSE_STATE_MIN_BYTES = 1024 * 1024
DEFAULT_PARSE_STATE_MAX_IDLE_SECONDS = 3 * 24 * 3600.0


class SyncStatus(str, Enum):
    COMPLETED = "completed"
    LOCK_CONTENDED = "lock_contended"
    # Nothing was written: the free-space guard deferred the whole run.
    DISK_DEFERRED = "disk_deferred"
    # The run stopped early (budget, free space, or a termination signal)
    # after committing finished sessions; the next run resumes.
    PARTIAL = "partial"


class SyncResult(tuple):
    """Tuple-compatible sync counts with a machine-readable completion status."""

    status = SyncStatus.COMPLETED
    reason: str | None = None

    def __new__(cls, new: int, updated: int, skipped: int):
        return super().__new__(cls, (new, updated, skipped))

    @property
    def new(self) -> int:
        return self[0]

    @property
    def updated(self) -> int:
        return self[1]

    @property
    def skipped(self) -> int:
        return self[2]


class SyncLockContended(SyncResult):
    status = SyncStatus.LOCK_CONTENDED


class SyncDiskDeferred(SyncResult):
    status = SyncStatus.DISK_DEFERRED

    def __new__(cls, reason: str):
        result = super().__new__(cls, 0, 0, 0)
        result.reason = reason
        return result


class SyncPartial(SyncResult):
    status = SyncStatus.PARTIAL

    def __new__(cls, new: int, updated: int, skipped: int, reason: str):
        result = super().__new__(cls, new, updated, skipped)
        result.reason = reason
        return result


def _env_float(environ, name: str, default: float | None) -> float | None:
    raw = (environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"none", "off", "unlimited"}:
        return None
    value = float(raw)
    if math.isnan(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return None if math.isinf(value) else value


@dataclass(frozen=True)
class SyncLimits:
    """Bounds on one sync run.

    ``budget_seconds`` is a wall-clock budget (None or 0 means unlimited).
    When it runs out, the sync stops at the next session boundary, runs
    this run's native refreshes, gives each end-of-run backfill its one
    bounded step, commits, and reports a partial result. When the disk
    guard trips or SIGTERM arrives it stops the same way but skips the
    backfills, whose work stays queued for the next run.
    """

    budget_seconds: float | None = DEFAULT_SYNC_BUDGET_SECONDS
    disk: DiskGuardPolicy = field(default_factory=DiskGuardPolicy)
    disk_recheck_seconds: float = 30.0
    snapshot_recheck_seconds: float = 300.0
    parse_state_min_bytes: int = DEFAULT_PARSE_STATE_MIN_BYTES
    parse_state_max_idle_seconds: float = DEFAULT_PARSE_STATE_MAX_IDLE_SECONDS

    @classmethod
    def unlimited(cls) -> "SyncLimits":
        return cls(budget_seconds=None, disk=DiskGuardPolicy.disabled())

    @classmethod
    def from_env(cls, environ=None) -> "SyncLimits":
        """Defaults, overridable with LOGPILE_SYNC_* environment variables.

        LOGPILE_SYNC_BUDGET_SECONDS (0, "none" or "off" for no budget),
        LOGPILE_SYNC_MIN_FREE_GIB, LOGPILE_SYNC_MIN_FREE_GIB_WITH_SNAPSHOT,
        LOGPILE_SYNC_DISK_GUARD ("0"/"off" disables the guard), and
        LOGPILE_PARSE_STATE_MIN_BYTES.
        """
        environ = os.environ if environ is None else environ
        budget = _env_float(
            environ, "LOGPILE_SYNC_BUDGET_SECONDS", DEFAULT_SYNC_BUDGET_SECONDS
        )
        guard_flag = (environ.get("LOGPILE_SYNC_DISK_GUARD") or "").strip().lower()
        disk = DiskGuardPolicy.from_gib(
            _env_float(environ, "LOGPILE_SYNC_MIN_FREE_GIB", 40.0) or 0.0,
            _env_float(environ, "LOGPILE_SYNC_MIN_FREE_GIB_WITH_SNAPSHOT", 60.0) or 0.0,
            enabled=guard_flag not in {"0", "off", "false", "no"},
        )
        min_state_bytes = _env_float(
            environ, "LOGPILE_PARSE_STATE_MIN_BYTES", DEFAULT_PARSE_STATE_MIN_BYTES
        )
        return cls(
            budget_seconds=budget or None,
            disk=disk,
            parse_state_min_bytes=int(
                DEFAULT_PARSE_STATE_MIN_BYTES
                if min_state_bytes is None
                else min_state_bytes
            ),
        )


class _SyncControl:
    """Decides, at safe points, whether a sync should stop early."""

    def __init__(
        self,
        limits: SyncLimits,
        guarded_paths: list[Path],
        *,
        clock=time.monotonic,
    ) -> None:
        self.limits = limits
        self._paths = guarded_paths
        self._clock = clock
        self.started = clock()
        budget = limits.budget_seconds
        self.deadline = self.started + budget if budget else None
        self.stop_reason: str | None = None
        self.signal_name: str | None = None
        self._hard_stop = False
        self.progress = 0
        self._next_disk_check = self.started + limits.disk_recheck_seconds
        self._next_snapshot_check = self.started + limits.snapshot_recheck_seconds
        self._snapshots: tuple[str, ...] | None = None

    def note_progress(self) -> None:
        self.progress += 1

    def check_disk(self) -> str | None:
        """Full disk check (forks tmutil once); returns a deferral reason."""
        if not self.limits.disk.enabled:
            return None
        self._snapshots = list_local_snapshots()
        decision = check_disk_space(
            self._paths,
            self.limits.disk,
            snapshots=self._snapshots,
            snapshots_known=True,
        )
        return None if decision.ok else decision.reason

    def look_at_disk_next(self) -> None:
        """Check the free space before the next session, not at the next interval."""
        self._next_disk_check = self._clock()

    def stop_requested(self) -> bool:
        """A reason to stop now, whatever this run has finished: a
        termination signal or free space below the floor (not the budget).

        End-of-run backfills take this as ``should_stop`` and the budget as
        their ``deadline``, so a signal or low disk skips them outright while
        a spent budget still lets them make their bounded progress."""
        if self._hard_stop:
            return True
        if self.signal_name is not None:
            self.stop_reason = f"received {self.signal_name}"
            self._hard_stop = True
            return True
        now = self._clock()
        if self.limits.disk.enabled and now >= self._next_disk_check:
            self._next_disk_check = now + self.limits.disk_recheck_seconds
            if now >= self._next_snapshot_check:
                # A snapshot taken mid-run raises the floor from then on.
                self._next_snapshot_check = now + self.limits.snapshot_recheck_seconds
                self._snapshots = list_local_snapshots()
            decision = check_disk_space(
                self._paths,
                self.limits.disk,
                snapshots=self._snapshots,
                snapshots_known=True,
            )
            if not decision.ok:
                self.stop_reason = decision.reason
                self._hard_stop = True
                return True
        return False

    def should_stop(self) -> bool:
        """Whether to stop before the next session (or backfilled row)."""
        if self.stop_reason is not None or self.stop_requested():
            return True
        # Every run finishes at least one session before the budget can stop
        # it, so a budget shorter than one session still converges.
        if (
            self.deadline is not None
            and self._clock() >= self.deadline
            and self.progress
        ):
            self.stop_reason = (
                f"wall-clock budget of {self.limits.budget_seconds:.0f}s exhausted"
            )
            return True
        return False


@contextmanager
def _graceful_termination(control: _SyncControl) -> Iterator[None]:
    """Turn the first SIGTERM into a cooperative stop at the next safe point.

    A launchd or supervisor SIGTERM would otherwise kill the process without
    rolling back uncommitted storage moves. The handler never raises (an
    exception at an arbitrary bytecode could land between a commit and its
    storage finalization); it restores the previous disposition, so a second
    SIGTERM terminates the process as it would have without this handler.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)

    def handle(signum, _frame) -> None:
        control.signal_name = signal.Signals(signum).name
        # getsignal() returns None for a handler installed outside Python.
        signal.signal(
            signal.SIGTERM, previous if previous is not None else signal.SIG_DFL
        )

    signal.signal(signal.SIGTERM, handle)
    try:
        yield
    finally:
        signal.signal(
            signal.SIGTERM, previous if previous is not None else signal.SIG_DFL
        )


class SyncLockError(RuntimeError):
    """The platform or filesystem could not provide the required sync lock."""


class StorageSafetyError(RuntimeError):
    """A storage transition could not preserve the only durable transcript."""


def _contains_copy(path: Path, stored: Path, limit: int | None = None) -> bool:
    """Compare the stored bytes with the installed file or the scanned prefix."""
    try:
        old = stored.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(old.st_mode) or (limit is not None and old.st_size > limit):
        return False
    return _same_start(stored, path, old.st_size)


def _same_start(first: Path, second: Path, size: int) -> bool:
    """Whether both files have these first bytes, and the same ones."""
    with first.open("rb") as one, second.open("rb") as other:
        while size > 0:
            chunk = one.read(min(1024 * 1024, size))
            if not chunk or other.read(len(chunk)) != chunk:
                return False
            size -= len(chunk)
    return True


@dataclass
class PrivateStorageTransition:
    """Filesystem changes that can be finalized or reversed around a DB update."""

    archive_path: Path
    changed: bool = False
    rollback_moves: list[tuple[Path, Path]] = field(default_factory=list)
    rollback_unlinks: list[Path] = field(default_factory=list)
    commit_unlinks: list[Path] = field(default_factory=list)
    retire: dict[Path, Path] = field(default_factory=dict)
    rollback_quarantine_root: Path | None = None
    active: bool = True

    def install(self, src, stored, *, sha256: str | None = None, **options):
        """Rename a new copy over the old one, which keeps a second name.

        With ``sha256``, a copy of other bytes never gets the name.
        """
        dst = self.archive_path
        # A name that ``reclone-shared`` clears if a killed run leaves it behind.
        staged = dst.with_name(
            f".{dst.name}.{secrets.token_hex(8)}{_CLONE_TEMP_SUFFIX}"
        )
        try:
            try:
                _secure_copy_file(src, staged, **options)
            except _CopyDeferred:
                if not stored or "private_root" not in options or _CONTROL.get():
                    raise
                os.link(stored, staged, follow_symlinks=False)
            if sha256 and file_hash(staged) != sha256:
                raise OSError(errno.EIO, "the transcript changed while it was copied")
            if stored and not _contains_copy(staged, stored):
                raise OSError(errno.EIO, "archival copy hash mismatch")
            if _lexists(dst) and stat.S_ISREG(dst.lstat().st_mode):
                root = self.rollback_quarantine_root
                if root:
                    saved = _private_quarantine_path(root, dst, "publish-rollback")
                else:
                    saved = _temporary_sibling(dst, "rollback")
                _link_or_copy(dst, saved)
                self.rollback_moves.append((saved, dst))
                self.commit_unlinks.append(saved)
            else:
                self.rollback_unlinks.append(dst)
            os.replace(staged, dst)
        finally:
            _discard_temporary(staged)

    def rollback(self) -> None:
        if not self.active:
            return
        errors: list[OSError] = []
        for path in reversed(self.rollback_unlinks):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                quarantined = False
                if self.rollback_quarantine_root is not None and _lexists(path):
                    try:
                        quarantine_dir = (
                            self.rollback_quarantine_root / ".rollback-quarantine"
                        )
                        _secure_private_mkdir(
                            quarantine_dir, self.rollback_quarantine_root
                        )
                        quarantine = _temporary_sibling(
                            quarantine_dir / path.name, "rollback"
                        )
                        os.replace(path, quarantine)
                        os.chmod(quarantine, 0o600)
                        quarantined = True
                    except OSError as quarantine_exc:
                        errors.append(quarantine_exc)
                    except StorageSafetyError as quarantine_exc:
                        errors.append(OSError(str(quarantine_exc)))
                if not quarantined:
                    errors.append(exc)
        for current, original in reversed(self.rollback_moves):
            try:
                if current.exists() or current.is_symlink():
                    _secure_mkdir(original.parent)
                    os.replace(current, original)
            except OSError as exc:
                errors.append(exc)
        self.active = False
        if errors:
            raise StorageSafetyError(
                f"Could not roll back private transcript storage: {errors[0]}"
            ) from errors[0]

    def commit(self) -> None:
        if not self.active:
            return
        for path, root in self.retire.items():
            if _lexists(path):
                saved = _private_quarantine_path(root, path, "shared-rollback")
                os.replace(path, saved)
                self.commit_unlinks.append(saved)
        for path in self.commit_unlinks:
            try:
                if _contains_copy(self.archive_path, path):
                    path.unlink(missing_ok=True)
            except OSError:
                # Quarantine files are already private and outside the shared
                # tree. A later cleanup is preferable to rolling visibility
                # back after the durable archive has been created.
                pass
        self.active = False


_TEST_PATTERNS = (
    re.compile(r"\b(pytest|py\.test|vitest|jest|nosetests|rspec)\b"),
    re.compile(r"\bpython(?:\d+(?:\.\d+)?)?\s+-m\s+(pytest|unittest)\b"),
    re.compile(r"\b(go|deno|mix)\s+test\b"),
    re.compile(r"\bcargo\s+test\b"),
    re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b"),
    re.compile(r"\buv\s+run\s+pytest\b"),
)
_LINT_PATTERNS = (
    re.compile(
        r"\b(?:ruff(?:\s+check)?|flake8|pylint|eslint|shellcheck|hadolint|mypy|pyright)\b"
    ),
    re.compile(r"\bbiome\s+check\b"),
    re.compile(r"\bgolangci-lint\b"),
    re.compile(r"\btsc\b.*--noemit\b"),
    re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?lint\b"),
)
_BUILD_PATTERNS = (
    re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?build\b"),
    re.compile(r"\b(?:next|vite|webpack|rollup|parcel)\s+build\b"),
    re.compile(r"\bcargo\s+build\b"),
    re.compile(r"\bgo\s+build\b"),
    re.compile(r"\bpython(?:\d+(?:\.\d+)?)?\s+-m\s+build\b"),
    re.compile(r"\btsc\b(?!.*--noemit\b)"),
)
_FORMAT_PATTERNS = (
    re.compile(r"\b(?:prettier|black|isort|gofmt|rustfmt|clang-format|stylua)\b"),
    re.compile(r"\bruff\s+format\b"),
    re.compile(r"\bbiome\s+format\b"),
    re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?format\b"),
)


def _safe_expanduser(path: Path) -> Path:
    try:
        return path.expanduser()
    except RuntimeError:
        return path


def _secure_mkdir(path: Path, *, harden_existing: bool = True) -> None:
    """Create private runtime directories without umask-readable intermediates."""
    path = Path(path)
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
    if harden_existing and path.exists() and not path.is_symlink():
        path.chmod(0o700)


def _harden_regular_file(path: Path) -> bool:
    """Set an existing regular file to 0600 without following symlinks.

    O_NONBLOCK prevents an attacker-controlled FIFO replacement from hanging
    sync between the lstat and open.  The descriptor check closes the race
    before fchmod.
    """
    path = Path(path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        os.fchmod(fd, 0o600)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _harden_managed_artifact(path: Path, root: Path) -> bool:
    """Harden a regular artifact and its managed directory ancestry."""
    path = _lexical_path(path)
    root = _lexical_path(root)
    try:
        relative_parent = path.parent.relative_to(root)
    except ValueError:
        return False

    directories = [root]
    current = root
    for component in relative_parent.parts:
        current /= component
        directories.append(current)
    for directory in directories:
        try:
            mode = directory.lstat().st_mode
            if not stat.S_ISDIR(mode):
                return False
            directory.chmod(0o700)
        except OSError:
            return False
    return _harden_regular_file(path)


def _lexical_path(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _is_within(path: Path, root: Path) -> bool:
    try:
        _lexical_path(path).relative_to(_lexical_path(root))
        return True
    except ValueError:
        return False


def _secure_managed_mkdir(path: Path, root: Path, *, label: str) -> None:
    """Create a managed directory without traversing symlink components."""
    path = _lexical_path(path)
    root = _lexical_path(root)
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise StorageSafetyError(
            f"{label.title()} path escapes its configured root: {path}"
        ) from exc

    current = root
    components = (Path(), *relative.parts)
    for component in components:
        if component != Path():
            current = current / component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
                mode = current.lstat().st_mode
            except FileExistsError:
                # A concurrent replacement won the create race; validate it
                # with lstat below instead of following it.
                mode = current.lstat().st_mode
        except OSError as exc:
            raise StorageSafetyError(
                f"Cannot inspect {label} directory {current}: {exc}"
            ) from exc

        if not stat.S_ISDIR(mode):
            kind = "symlink" if stat.S_ISLNK(mode) else "non-directory"
            raise StorageSafetyError(f"Refusing {kind} {label} component: {current}")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(current, flags)
            try:
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise StorageSafetyError(
                        f"Refusing replaced {label} component: {current}"
                    )
                os.fchmod(fd, 0o700)
            finally:
                os.close(fd)
        except StorageSafetyError:
            raise
        except OSError as exc:
            raise StorageSafetyError(
                f"Cannot secure {label} directory {current}: {exc}"
            ) from exc


def _secure_private_mkdir(path: Path, private_root: Path) -> None:
    _secure_managed_mkdir(path, private_root, label="private archive")


def _secure_shared_mkdir(path: Path, shared_root: Path) -> None:
    _secure_managed_mkdir(path, shared_root, label="shared storage")


def _validate_private_archive_file(path: Path, private_root: Path) -> None:
    """Validate the archive ancestry and reject non-regular archive leaves."""
    path = _lexical_path(path)
    _secure_private_mkdir(path.parent, private_root)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StorageSafetyError(
            f"Cannot inspect private archive artifact {path}: {exc}"
        ) from exc
    if not stat.S_ISREG(mode):
        kind = "symlink" if stat.S_ISLNK(mode) else "non-regular"
        raise StorageSafetyError(f"Refusing {kind} private archive artifact: {path}")


def _lexists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _private_archive_root(shared_dir: Path) -> Path:
    shared_dir = _lexical_path(shared_dir)
    return shared_dir.parent / f".{shared_dir.name}-private"


def _storage_component(value: str | None, fallback: str) -> str:
    component = Path((value or "").strip()).name
    return component if component not in {"", ".", ".."} else fallback


def _private_archive_path(
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
) -> Path:
    return (
        _private_archive_root(shared_dir)
        / _storage_component(username, "user")
        / _storage_component(source, "unknown")
        / _storage_component(project, "unknown")
        / _storage_component(filename, "session.jsonl")
    )


def _temporary_sibling(path: Path, suffix: str) -> Path:
    for index in range(1000):
        candidate = path.with_name(f".{path.name}.{os.getpid()}.{index}.{suffix}")
        if not _lexists(candidate):
            return candidate
    raise StorageSafetyError(f"Could not reserve temporary storage beside {path}")


def _private_quarantine_path(private_root: Path, original: Path, suffix: str) -> Path:
    """Reserve a rollback path outside the shared/public storage tree."""
    quarantine_dir = private_root / ".transition-quarantine"
    _secure_private_mkdir(quarantine_dir, private_root)
    return _temporary_sibling(quarantine_dir / original.name, suffix)


# Below private storage: transcripts that became different from their stored copy.
_OTHER_TEXTS = ".other-texts"
_CLONE_TEMP_SUFFIX = ".tmp-sync"
_CLONE_NAME_ATTEMPTS = 100
# Staging files beside a managed copy: ".{name}.{16 hex}.tmp-sync" from the
# clone path, ".{name}.{8 mkstemp chars}.tmp-sync" from the byte-copy path.
# A process killed between staging and os.replace leaves one behind.  sync
# never sweeps them; ``logpile reclone-shared`` lists them and, with --apply,
# removes the ones that are byte-identical to the copy beside them.
STAGING_NAME_PATTERN = re.compile(
    r"^\.(?P<name>.+)\.(?:[0-9a-f]{16}|[a-z0-9_]{8})"
    + re.escape(_CLONE_TEMP_SUFFIX)
    + "$"
)

# BSD file flags (<sys/stat.h>), which clonefile(2) copies from the source
# along with its other attributes.  A byte copy starts with none.
_UF_SETTABLE = 0x0000FFFF  # the owner-changeable flags
_UF_TRACKED = 0x00000040
# Source flags a clone may inherit: all owner-changeable, and _finalize_clone
# clears every one but UF_COMPRESSED.  Anything else sends the copy down the
# byte-copy path: UF_IMMUTABLE ("uchg") and UF_APPEND ("uappnd") would make
# the clone refuse fchmod and unlink, and superuser flags cannot be cleared
# by the owner at all.
_CLONEABLE_SOURCE_FLAGS = (
    stat.UF_NODUMP | stat.UF_HIDDEN | stat.UF_COMPRESSED | _UF_TRACKED
)
# UF_COMPRESSED marks a decmpfs file whose bytes live in an extended
# attribute.  Clearing it on a compressed clone leaves an empty file, so the
# flag stays: the clone then reads back exactly as its source does.
_KEPT_CLONE_FLAGS = stat.UF_COMPRESSED
_USER_LOCK_FLAGS = stat.UF_IMMUTABLE | stat.UF_APPEND


def _clone_allowed_by_flags(source: os.stat_result) -> bool:
    """Whether a source with these BSD flags may be cloned (see above)."""
    return not getattr(source, "st_flags", 0) & ~_CLONEABLE_SOURCE_FLAGS


def _clear_user_lock_flags(path: str | Path) -> None:
    """Best effort: drop owner-settable immutable/append-only flags on path."""
    lchflags = getattr(os, "lchflags", None)
    if lchflags is None:
        return
    try:
        flags = getattr(os.lstat(path), "st_flags", 0)
        if flags & _USER_LOCK_FLAGS:
            lchflags(path, flags & ~_USER_LOCK_FLAGS)
    except OSError:
        pass


def _discard_temporary(path: Path) -> None:
    """Best-effort removal of a staging path this process created.

    A clone of a directory (a source swapped for a directory mid-copy) is a
    whole tree whose directories keep their source modes, possibly without
    owner write, so grant owner access before retrying a failed removal.  A
    clone also keeps its source's immutable or append-only flag if one was
    set after the flag check, so clear those before retrying too.
    """
    try:
        mode = path.lstat().st_mode
    except OSError:
        return
    try:
        if not stat.S_ISDIR(mode):
            try:
                path.unlink()
            except PermissionError:
                _clear_user_lock_flags(path)
                path.unlink()
            return

        def _grant_and_retry(function, target, _exc) -> None:
            parent = os.path.dirname(target)
            for entry in (parent, target):
                _clear_user_lock_flags(entry)
                try:
                    if stat.S_ISDIR(os.lstat(entry).st_mode):
                        os.chmod(entry, 0o700)
                except OSError:
                    pass
            function(target)

        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_grant_and_retry)
        else:  # pragma: no cover - exercised only on Python 3.11
            shutil.rmtree(
                path,
                onerror=lambda function, target, info: _grant_and_retry(
                    function, target, info[1]
                ),
            )
    except OSError:
        pass


def _finalize_clone(src: Path, tmp: Path) -> tuple[int, int] | None:
    """Make a fresh clone private, regular, and durable before it is published.

    Clears the BSD flags the clone copied from its source, except
    UF_COMPRESSED, so the result matches the flag-free byte copy.  Returns
    None, and the caller discards the clone and byte-copies instead, when the
    clone carries a flag only the superuser can clear or an extended ACL, and
    otherwise returns the (st_dev, st_ino) it verified.  A
    clone never copies the source's ACL (CLONE_ACL is not passed), but
    clonefile(2) applies the destination directory's inheritable ACEs; the
    byte copy then receives the same inherited ACEs, so the fallback keeps
    exactly what a copy produced before cloning.  Raises StorageSafetyError
    for anything but a regular file.
    """
    staged = tmp.lstat()
    mode = staged.st_mode
    if not stat.S_ISREG(mode):
        kind = (
            "directory"
            if stat.S_ISDIR(mode)
            else "symlink"
            if stat.S_ISLNK(mode)
            else "non-regular"
        )
        raise StorageSafetyError(f"Refusing {kind} clone of {src}: {tmp}")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(tmp, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            staged.st_dev,
            staged.st_ino,
        ):
            raise StorageSafetyError(f"Refusing replaced clone of {src}: {tmp}")
        file_flags = getattr(opened, "st_flags", 0)
        if file_flags & ~_UF_SETTABLE:
            return None
        if file_flags & ~_KEPT_CLONE_FLAGS:
            # Through the verified descriptor, never the path.
            apfs.set_file_flags(fd, file_flags & _KEPT_CLONE_FLAGS)
            if os.fstat(fd).st_flags != file_flags & _KEPT_CLONE_FLAGS:
                raise StorageSafetyError(f"Could not clear clone flags on {tmp}")
        os.fchmod(fd, 0o600)
        if apfs.has_extended_acl(fd):
            return None
        os.fsync(fd)
    finally:
        os.close(fd)
    return (opened.st_dev, opened.st_ino)


def _truncate_clone(tmp: Path, size: int, identity: tuple[int, int]) -> None:
    """Cut a fresh staging clone back to the bytes sync hashed.

    A live agent appends every few seconds, so the source can grow between
    hashing and cloning; without this the verification hash never matches a
    busy transcript. Truncating the private staging clone releases only its
    tail blocks. The clone's times are restored so it keeps its source's
    modified time, like an untruncated clone.
    """
    flags = os.O_WRONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(tmp, flags)
    try:
        info = os.fstat(fd)
        # Only the exact file _finalize_clone verified may be truncated.
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
            raise StorageSafetyError(f"Refusing to truncate replaced clone: {tmp}")
        if info.st_size > size:
            os.ftruncate(fd, size)
            os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.fsync(fd)
    finally:
        os.close(fd)


def _clone_to_temporary_sibling(
    src: Path, dst: Path, *, size_limit: int | None = None
) -> Path | None:
    """Clone src into a new 0600 regular file beside dst, or return None.

    None means cloning does not apply here and the caller should byte-copy:
    the platform or volume cannot clone, src (after following symlinks, the
    same semantics as ``src.open``) is not a regular file or carries BSD
    flags a clone must not inherit, the staging directory is reachable by
    other users, or the clone carries an ACL or a flag only the superuser
    can clear.  Any other failure raises, and no staging file survives
    either outcome.

    clonefile(2) copies the source's mode bits, so the clone can briefly be
    0644 before the fchmod in _finalize_clone.  Every managed caller creates
    or re-secures dst.parent as 0700 (_secure_managed_mkdir for the shared and
    private roots, _secure_mkdir otherwise) before calling this, so that mode
    is never visible to another user.  The group/other check below enforces
    that precondition instead of assuming it.
    """
    if not apfs.clone_available():
        return None
    # Follows symlinks like src.open(); errors (missing source, EACCES)
    # propagate exactly as the byte-copy path would raise them.
    source = os.stat(src)
    if not stat.S_ISREG(source.st_mode) or not _clone_allowed_by_flags(source):
        return None
    if os.stat(dst.parent).st_mode & 0o077:
        return None

    tmp: Path | None = None
    for _ in range(_CLONE_NAME_ATTEMPTS):
        candidate = dst.with_name(
            f".{dst.name}.{secrets.token_hex(8)}{_CLONE_TEMP_SUFFIX}"
        )
        try:
            apfs.clonefile(src, candidate)
        except FileExistsError:
            # Someone else's file: never discard it, just pick a new name.
            continue
        except apfs.CloneUnsupported:
            return None
        except BaseException:
            # clonefile(2) is atomic, but an interrupt can land after it
            # returned; the random name in a 0700 directory is ours.
            _discard_temporary(candidate)
            raise
        tmp = candidate
        break
    if tmp is None:
        raise StorageSafetyError(f"Could not reserve a clone name beside {dst}")

    try:
        identity = _finalize_clone(src, tmp)
        if identity is None:
            _discard_temporary(tmp)
            return None
        if size_limit is not None:
            _truncate_clone(tmp, size_limit, identity)
    except BaseException:
        _discard_temporary(tmp)
        raise
    return tmp


# Called after each full copy. The plan at the start of a sync counts on clones,
# which take next to no space, so a sync looks at the disk after each of these.
_AFTER_FULL_COPY: ContextVar[Callable[[], None]] = ContextVar(
    "after_full_copy", default=lambda: None
)
_CONTROL: ContextVar[_SyncControl | None] = ContextVar("control", default=None)


class _CopyDeferred(StorageSafetyError):
    """Unwind the current storage transition and stop at this session."""


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError:
        _secure_copy_file(src, dst)


def _secure_copy_file(
    src: Path,
    dst: Path,
    *,
    private_root: Path | None = None,
    shared_root: Path | None = None,
    size_limit: int | None = None,
) -> None:
    """Copy src to a 0600 staging file and atomically replace lexical dst.

    On APFS the staging file is a copy-on-write clone: an independent file
    that shares data blocks with src until either side changes, so the copy
    survives the source being appended or deleted.  Volumes or platforms that
    cannot clone fall back to the byte copy below.  ``size_limit`` copies
    only the first bytes of a source that may still be growing.
    """
    if private_root is not None and shared_root is not None:
        raise ValueError("A copy destination cannot have two managed roots")
    if private_root is not None:
        _validate_private_archive_file(dst, private_root)
    elif shared_root is not None:
        _secure_shared_mkdir(dst.parent, shared_root)
    else:
        _secure_mkdir(dst.parent)
    clone = _clone_to_temporary_sibling(src, dst, size_limit=size_limit)
    if clone is not None:
        try:
            os.replace(clone, dst)
        except BaseException:
            _discard_temporary(clone)
            raise
        return
    control = _CONTROL.get()
    policy = (control.limits if control else SyncLimits.from_env()).disk
    if policy.enabled:
        floor = policy.min_free_bytes
        snapshots = control._snapshots if control else list_local_snapshots()
        if snapshots:
            floor = max(floor, policy.min_free_with_snapshot_bytes)
        size = size_limit if size_limit is not None else src.stat().st_size
        if shutil.disk_usage(dst.parent).free < size + floor:
            if not control:
                raise _CopyDeferred("Full copy would breach the free-space floor")
            control.stop_reason = "full copy would drop below the free-space floor"
            control._hard_stop = True
            raise _CopyDeferred
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{dst.name}.", suffix=_CLONE_TEMP_SUFFIX, dir=dst.parent
    )
    tmp = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with src.open("rb") as source_file, os.fdopen(fd, "wb") as target_file:
            fd = -1
            if size_limit is None:
                shutil.copyfileobj(source_file, target_file)
            else:
                remaining = size_limit
                while remaining > 0:
                    chunk = source_file.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    target_file.write(chunk)
                    remaining -= len(chunk)
            target_file.flush()
            os.fsync(target_file.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        _AFTER_FULL_COPY.get()()
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _file_state(path: Path) -> list[int]:
    """Changes with every change of the file, even one that puts its time back."""
    info = path.lstat()
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _start_hash(path: Path, size: int) -> str:
    """The SHA-256 of a file's first bytes, as a scan of so many gives it."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while size > 0 and (chunk := handle.read(min(1024 * 1024, size))):
            digest.update(chunk)
            size -= len(chunk)
    return digest.hexdigest()


def _keep_other_text(
    conn,
    path: Path,
    scan: TranscriptScan,
    stored: Path,
    shared_dir: Path,
    check_lineage: Callable[[], None],
) -> Path | None:
    """Store a transcript that its session's copy doesn't hold beside that copy.

    The copy, the index and search go on with the text they have. This one is
    only kept, always in private storage, and grows as the transcript does. If
    the transcript parts from it too, the next one gets its own file. Returns
    the file that holds the transcript's text, or None if the copy itself does.
    ``check_lineage`` stops a text that may not be kept. It is called only before
    something is stored, as it reads the transcript.
    """
    shared_dir = _lexical_path(shared_dir)
    private_root = _private_archive_root(shared_dir)
    roots = [r for r in (private_root, shared_dir) if _is_within(stored, r)]
    if not roots:
        raise StorageSafetyError(f"Stored copy outside the managed folders: {stored}")

    def check(file: Path, root: Path) -> None:
        """Ask the rules first, then see that no link leads to another place."""
        try:
            _check_storage_paths(file, stored)
        except PermissionError as exc:
            raise StorageSafetyError(str(exc)) from None
        _secure_managed_mkdir(file.parent, root, label="storage")
        if _lexists(file) and not stat.S_ISREG(file.lstat().st_mode):
            raise StorageSafetyError(f"Refusing what isn't a plain file: {file}")

    def state(kept: str) -> str:
        files = [file for file in (str(stored), kept) if file]
        return json.dumps([scan.sha256, *([f, *_file_state(Path(f))] for f in files)])

    def holds(file: Path) -> bool:
        """Whether a file begins with the whole transcript, as it was scanned.

        A yes is remembered if nothing has changed while the file was read.
        """
        if file.lstat().st_size < scan.size:
            return False
        kept = "" if file == stored else str(file)
        before = state(kept)
        if _start_hash(file, scan.size) != scan.sha256:
            return False
        if state(kept) == before:
            conn.execute(
                "INSERT OR REPLACE INTO other_texts VALUES (?, ?, ?)",
                (str(path), before, kept),
            )
        return True

    check(stored, roots[0])
    known = conn.execute(
        "SELECT state, kept FROM other_texts WHERE source_path = ?", (str(path),)
    ).fetchone()
    if (
        known  # What was noted of an earlier text says nothing of this one.
        and json.loads(known["state"])[0] == scan.sha256
        and (not known["kept"] or _is_within(Path(known["kept"]), private_root))
    ):
        kept = Path(known["kept"]) if known["kept"] else None
        if kept:
            check(kept, private_root)
        with suppress(FileNotFoundError):
            if known["state"] == state(known["kept"]):
                return kept
    if holds(stored):
        return None
    folder = private_root / _OTHER_TEXTS / stored.relative_to(roots[0]).parent
    for number in itertools.count(1):
        kept = folder / f"{stored.stem}.{number}.jsonl"
        check(kept, private_root)
        if _lexists(kept):
            if holds(kept):
                return kept
            size = kept.lstat().st_size
            if size >= scan.size or not _same_start(kept, path, size):
                continue
        check_lineage()
        transition = PrivateStorageTransition(kept)
        try:
            # An older file under this name is deleted only after the commit, and
            # only if this one holds all of it.
            transition.install(
                path,
                None,
                sha256=scan.sha256,
                private_root=private_root,
                size_limit=scan.size,
            )
        except BaseException:
            transition.rollback()
            raise
        defer_storage_transition(conn, transition)
        return kept


def _unchanged_on_disk(
    existing_row,
    jsonl_path: Path,
    shared_dir: Path,
    *,
    preflight_source: tuple[int, float, str] | None = None,
) -> bool:
    """Cheap no-op check for a synced session: same path, same size+mtime,
    and the shared copy (when one is expected) still present.

    file_hash() reads the whole file, and _copy_session hashes both sides
    again — tens of GB per sync once immutable archives are scanned. Any
    mismatch here just falls through to the full hash-and-parse path.
    """
    if (
        "copy_retry_pending" in existing_row.keys()
        and existing_row["copy_retry_pending"]
    ):
        return False
    # Full SHA-256 replaced the legacy 16-character prefix.  Force one
    # verified reparse/copy so old rows cannot remain on the cheap fast path.
    if len(existing_row["file_hash"] or "") != 64:
        return False
    if existing_row["file_size"] is None or existing_row["file_mtime"] is None:
        return False
    if existing_row["source_path"] != str(jsonl_path):
        return False
    try:
        stat = jsonl_path.stat()
    except OSError:
        return False
    if existing_row["file_size"] != stat.st_size:
        return False
    if abs(existing_row["file_mtime"] - stat.st_mtime) > 1e-6:
        return False
    # Published revisions get a streaming content check even when an attacker
    # or restore operation preserves size+mtime.  Public bytes stay frozen in
    # the reviewed artifact, but any source drift must still be requeued.
    if existing_row["visibility"] == "public":
        try:
            source_hash = (
                preflight_source[2]
                if preflight_source is not None
                and preflight_source[0] == stat.st_size
                and abs(preflight_source[1] - stat.st_mtime) <= 1e-6
                else file_hash(jsonl_path)
            )
            if source_hash != existing_row["file_hash"]:
                return False
        except OSError:
            return False
    shared_path = existing_row["shared_path"] or ""
    if existing_row["visibility"] == "private":
        if not shared_path:
            # Older rows could predate private archival copies.  Treat the
            # missing managed artifact as repair work so preflight accounts
            # for its volume and the normal copy-and-verify path heals it.
            return False
        return _harden_managed_artifact(
            Path(shared_path), _private_archive_root(shared_dir)
        )
    if not shared_path:
        return False
    return _harden_managed_artifact(Path(shared_path), shared_dir)


def _record_copy_retry(
    conn,
    *,
    source_path: Path,
    session_id: str,
    expected_sha256: str,
    file_stat,
    error: BaseException,
) -> None:
    conn.execute(
        """
        INSERT INTO sync_copy_retries (
            source_path, session_id, expected_sha256, expected_size,
            expected_mtime, last_error, attempted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_path) DO UPDATE SET
            session_id = excluded.session_id,
            expected_sha256 = excluded.expected_sha256,
            expected_size = excluded.expected_size,
            expected_mtime = excluded.expected_mtime,
            last_error = excluded.last_error,
            attempted_at = excluded.attempted_at
        """,
        (
            str(source_path),
            session_id,
            expected_sha256,
            file_stat.st_size,
            file_stat.st_mtime,
            str(error),
            datetime.now(UTC).isoformat(),
        ),
    )
    print(
        f"Warning: archival copy for {source_path} was not verified; "
        "source hash/mtime were not advanced and sync will retry.",
        file=sys.stderr,
    )


def _clear_copy_retry(conn, source_path: Path, session_id: str) -> None:
    conn.execute(
        "DELETE FROM sync_copy_retries WHERE source_path = ? OR session_id = ?",
        (str(source_path), session_id),
    )


def _resolve_sync_username(conn, requested_username: str) -> str:
    direct = get_user_by_identifier(conn, requested_username)
    if direct:
        return direct["username"]

    normalized = normalize_username(requested_username)
    direct = get_user_by_identifier(conn, normalized)
    if direct:
        return direct["username"]

    return normalized


def _copy_session(src: Path, dst: Path) -> bool:
    """Copy a session file into the shared directory.

    Atomic: writes to a 0600 temp file beside dst, then os.replace()s it into
    place, so the shared copy is always a complete regular file (old or new).
    ENOSPC and all other write errors fail closed; no source-pointing symlink
    is ever created.
    """
    _secure_shared_mkdir(dst.parent, dst.parent)
    if _harden_regular_file(dst) and file_hash(dst) == file_hash(src):
        return False
    _secure_copy_file(src, dst, shared_root=dst.parent)
    return True


def _check_storage_paths(*paths):
    control = _CONTROL.get()
    if not control:
        return
    # Two spellings can be one file, so names that differ only in case are one.
    *wanted, own = (str(p).casefold() for p in paths)
    if any(p != own and p in control.taken for p in wanted):
        raise PermissionError("Another session owns this destination")
    if control.gate.listed and control.gate.listed(*paths):
        raise PermissionError("Hidden storage path")
    if not control.gate.rules.allow(str(p) for p in paths if p):
        raise PermissionError("Local rules keep this storage path closed")


def _prepare_private_storage(
    *,
    src: Path,
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
    existing_shared_path: str | None,
    size_limit: int | None = None,
) -> PrivateStorageTransition:
    """Prepare a reversible move from shared storage into private storage."""
    shared_dir = _lexical_path(shared_dir)
    _secure_shared_mkdir(shared_dir, shared_dir)
    private_root = _private_archive_root(shared_dir)
    _secure_private_mkdir(private_root, private_root)
    desired_shared = _desired_shared_path(
        shared_dir, username, source, project, filename
    )
    archive = _private_archive_path(shared_dir, username, source, project, filename)

    existing_path = Path(existing_shared_path) if existing_shared_path else None
    if existing_path and _is_within(existing_path, private_root):
        archive = _lexical_path(existing_path)
    elif (
        existing_path
        and _lexists(existing_path)
        and not _is_within(existing_path, shared_dir)
    ):
        raise StorageSafetyError(
            f"Refusing to privatize transcript outside the configured shared tree: {existing_path}"
        )
    _check_storage_paths(archive, desired_shared, existing_path)
    _validate_private_archive_file(archive, private_root)

    shared_candidates: list[Path] = []
    for candidate in (existing_path, desired_shared):
        if not candidate or not _is_within(candidate, shared_dir):
            continue
        lexical = _lexical_path(candidate)
        if lexical not in shared_candidates and _lexists(lexical):
            if not _harden_managed_artifact(lexical, shared_dir):
                raise StorageSafetyError(
                    f"Refusing non-regular or unsafe shared transcript: {lexical}"
                )
            shared_candidates.append(lexical)

    transition = PrivateStorageTransition(archive_path=archive)
    try:
        if (
            existing_path
            and _lexists(existing_path)
            and not (src.exists() and _contains_copy(src, existing_path, size_limit))
        ):
            src, size_limit = existing_path, None
        if src.exists() or _lexists(archive) or len(shared_candidates) == 1:
            if not src.exists():
                src = archive if _lexists(archive) else shared_candidates[0]
            if src in shared_candidates and not _lexists(archive):
                _link_or_copy(src, archive)
                transition.rollback_unlinks.append(archive)
                transition.changed = True
            elif src != archive:
                transition.install(
                    src, existing_path, private_root=private_root, size_limit=size_limit
                )
                transition.changed = True
            for shared_path in shared_candidates:
                transition.retire[shared_path] = private_root
                transition.changed = True
        elif len(shared_candidates) > 1:
            raise StorageSafetyError(
                "Refusing private transition with multiple surviving shared transcripts."
            )
        else:
            raise StorageSafetyError(
                "Cannot make session private: no source or shared transcript survives."
            )
    except BaseException:
        transition.rollback()
        raise
    return transition


def _file_to_move(row) -> Path:
    """What is stored moves, whatever the original holds now.

    The index describes the stored bytes. Newer ones come with the next sync.
    """
    stored = row["shared_path"]
    if stored and _lexists(Path(stored)):
        return Path(stored)
    return Path(row["source_path"])


def prepare_private_session_storage(
    row,
    *,
    shared_dir: Path,
    size_limit: int | None = None,
    as_stored: bool = False,
) -> PrivateStorageTransition:
    """``as_stored`` moves the stored copy, and reads the original only without one."""
    src = Path(row["source_path"])
    shared_path = row["shared_path"] or ""
    filename = src.name or (Path(shared_path).name if shared_path else "session.jsonl")
    return _prepare_private_storage(
        src=_file_to_move(row) if as_stored else src,
        shared_dir=shared_dir,
        username=row["username"],
        source=row["source"],
        project=row["project"] or "unknown",
        filename=filename,
        existing_shared_path=shared_path or None,
        size_limit=size_limit,
    )


def _prepare_shared_storage(
    *,
    src: Path,
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
    existing_shared_path: str | None,
    expected: tuple[int, str] | None = None,
) -> PrivateStorageTransition:
    """Prepare a reversible materialization into the lexical shared tree.

    ``expected`` is the (size, sha256) sync hashed: the copy takes exactly
    that many bytes, and an existing copy already holding them is kept.
    """
    shared_dir = _lexical_path(shared_dir)
    _secure_shared_mkdir(shared_dir, shared_dir)
    desired = _desired_shared_path(shared_dir, username, source, project, filename)
    _secure_shared_mkdir(desired.parent, shared_dir)
    existing = Path(existing_shared_path) if existing_shared_path else None
    private_root = _private_archive_root(shared_dir)
    _secure_private_mkdir(private_root, private_root)
    if (
        existing
        and _lexists(existing)
        and not (_is_within(existing, shared_dir) or _is_within(existing, private_root))
    ):
        raise StorageSafetyError(
            f"Refusing to publish transcript from outside managed storage: {existing}"
        )

    _check_storage_paths(desired, existing)
    copy_src = src
    if existing and _is_within(existing, private_root):
        _validate_private_archive_file(existing, private_root)
    elif (
        existing
        and _is_within(existing, shared_dir)
        and _lexists(existing)
        and not _harden_managed_artifact(existing, shared_dir)
    ):
        raise StorageSafetyError(
            f"Refusing non-regular or unsafe shared transcript: {existing}"
        )
    limit = expected[0] if expected else None
    if (
        existing
        and _lexists(existing)
        and (not src.exists() or not _contains_copy(src, existing, limit))
    ):
        copy_src = existing
    if not copy_src.exists():
        raise StorageSafetyError(
            "Cannot make session non-private: no source or private archive survives."
        )

    transition = PrivateStorageTransition(
        archive_path=desired,
        rollback_quarantine_root=private_root,
    )
    try:
        same_lexical_path = _lexical_path(copy_src) == _lexical_path(desired)
        if expected is not None and copy_src == src:
            identical = (
                not same_lexical_path
                and _harden_managed_artifact(desired, shared_dir)
                and desired.stat().st_size == expected[0]
                and file_hash(desired) == expected[1]
            )
        else:
            identical = (
                not same_lexical_path
                and _harden_managed_artifact(desired, shared_dir)
                and file_hash(desired) == file_hash(copy_src)
            )
        if same_lexical_path and not _harden_managed_artifact(desired, shared_dir):
            raise StorageSafetyError(
                f"Managed shared transcript is not a regular file: {desired}"
            )
        if not same_lexical_path and not identical:
            transition.install(
                copy_src,
                existing,
                shared_root=shared_dir,
                size_limit=expected[0]
                if expected is not None and copy_src == src
                else None,
            )
            transition.changed = True

        if (
            existing
            and _lexical_path(existing) != _lexical_path(desired)
            and _lexists(existing)
            and not existing.samefile(desired)  # Another spelling of the same name.
        ):
            transition.retire[existing] = private_root
            transition.changed = True
    except BaseException:
        transition.rollback()
        raise
    return transition


def prepare_shared_session_storage(
    row,
    *,
    shared_dir: Path,
) -> PrivateStorageTransition:
    src = Path(row["source_path"])
    existing = row["shared_path"] or ""
    filename = src.name or (Path(existing).name if existing else "session.jsonl")
    return _prepare_shared_storage(
        src=_file_to_move(row),
        shared_dir=shared_dir,
        username=row["username"],
        source=row["source"],
        project=row["project"] or "unknown",
        filename=filename,
        existing_shared_path=existing or None,
    )


def _desired_shared_path(
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
) -> Path:
    return (
        shared_dir
        / _storage_component(username, "user")
        / _storage_component(source, "unknown")
        / _storage_component(project, "unknown")
        / _storage_component(filename, "session.jsonl")
    )


def _prepare_sync_shared_copy(
    *,
    src: Path,
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
    visibility: str,
    existing_shared_path: str | None = None,
    expected: tuple[int, str] | None = None,
) -> PrivateStorageTransition:
    if visibility == "private":
        return _prepare_private_storage(
            src=src,
            shared_dir=shared_dir,
            username=username,
            source=source,
            project=project,
            filename=filename,
            existing_shared_path=existing_shared_path,
            size_limit=expected[0] if expected is not None else None,
        )
    return _prepare_shared_storage(
        src=src,
        shared_dir=shared_dir,
        username=username,
        source=source,
        project=project,
        filename=filename,
        existing_shared_path=existing_shared_path,
        expected=expected,
    )


def _sync_shared_copy(
    *,
    conn,
    src: Path,
    shared_dir: Path,
    username: str,
    source: str,
    project: str,
    filename: str,
    visibility: str,
    expected_sha256: str,
    expected_size: int | None = None,
    existing_shared_path: str | None = None,
) -> tuple[str, bool]:
    transition = _prepare_sync_shared_copy(
        src=src,
        shared_dir=shared_dir,
        username=username,
        source=source,
        project=project,
        filename=filename,
        visibility=visibility,
        existing_shared_path=existing_shared_path,
        expected=(expected_size, expected_sha256)
        if expected_size is not None
        else None,
    )
    copied_path = transition.archive_path
    managed_root = (
        _private_archive_root(shared_dir) if visibility == "private" else shared_dir
    )
    try:
        if not _harden_managed_artifact(copied_path, managed_root):
            raise OSError(
                errno.EIO,
                f"archival copy is not a safe regular file: {copied_path}",
            )
        copied_sha256 = file_hash(copied_path)
        if copied_sha256 != expected_sha256:
            raise OSError(
                errno.EIO,
                "archival copy hash mismatch; source metadata was not advanced",
            )
    except BaseException:
        transition.rollback()
        raise
    defer_storage_transition(conn, transition)
    if control := _CONTROL.get():
        control.taken.add(str(copied_path).casefold())
    return str(transition.archive_path), transition.changed


@storage_locked
def reconcile_session_storage(
    conn,
    *,
    shared_dir: Path,
    session_id: str | None = None,
    session_id_prefix: str | None = None,
    username: str | None = None,
) -> int:
    clauses: list[str] = []
    params: list[str] = []
    if session_id:
        clauses.append("session_id = ?")
        params.append(session_id)
    if session_id_prefix:
        clauses.append("session_id LIKE ?")
        params.append(f"{session_id_prefix}%")
    if username:
        clauses.append("username = ?")
        params.append(username)
    where = " AND ".join(clauses) if clauses else "1 = 1"

    rows = conn.execute(
        f"""
        SELECT
            session_id,
            username,
            source,
            project,
            source_path,
            shared_path,
            visibility
        FROM sessions
        WHERE {where}
        """,
        params,
    ).fetchall()

    updated = 0
    transitions: list[PrivateStorageTransition] = []
    try:
        for row in rows:
            src = _file_to_move(row)
            current_shared_path = row["shared_path"] or ""
            transition: PrivateStorageTransition | None = None

            if row["visibility"] == "private":
                transition = _prepare_sync_shared_copy(
                    src=src,
                    shared_dir=shared_dir,
                    username=row["username"],
                    source=row["source"],
                    project=row["project"] or "unknown",
                    filename=Path(row["source_path"]).name,
                    visibility="private",
                    existing_shared_path=current_shared_path or None,
                )
            elif Path(row["source_path"]).exists() or (
                current_shared_path
                and _is_within(
                    Path(current_shared_path), _private_archive_root(shared_dir)
                )
                and _lexists(Path(current_shared_path))
            ):
                transition = _prepare_sync_shared_copy(
                    src=src,
                    shared_dir=shared_dir,
                    username=row["username"],
                    source=row["source"],
                    project=row["project"] or "unknown",
                    filename=Path(row["source_path"]).name,
                    visibility=row["visibility"],
                    existing_shared_path=current_shared_path or None,
                )

            if transition is None:
                continue
            transitions.append(transition)
            next_shared_path = str(transition.archive_path)
            if transition.changed or next_shared_path != current_shared_path:
                conn.execute(
                    "UPDATE sessions SET shared_path = ? WHERE session_id = ?",
                    (next_shared_path, row["session_id"]),
                )
                updated += 1
    except BaseException as operation_error:
        first_rollback_error: BaseException | None = None
        for transition in reversed(transitions):
            try:
                transition.rollback()
            except BaseException as rollback_error:
                if first_rollback_error is None:
                    first_rollback_error = rollback_error
        if first_rollback_error is not None:
            raise first_rollback_error from operation_error
        raise

    defer_storage_transitions(conn, transitions)
    return updated


def _name_kept_sessions(gate: Gate, existing, other_texts: dict[str, str]) -> None:
    """Say which sessions a sync left as they are stored. Private ones stay unnamed."""
    rows = [existing[key] for key in sorted(gate.refused) if existing.get(key)]
    unnamed = gate.closed_rows(rows) | gate.hidden
    named = [
        row
        for row in rows
        if row["visibility"] != "private" and row["session_id"] not in unnamed
    ]
    for row in named:
        more = other_texts.get(row["session_id"])
        print(
            f"  Left as stored: {row['session_id']} ({row['project']})"
            + (f"; {more}" if more else ""),
            file=sys.stderr,
        )
    if left := len(gate.refused) - len(named):
        print(f"  {left} more are private, hidden or closed.", file=sys.stderr)


def _clear_replaced_copies(conn, existing, shared_dir: Path) -> None:
    """Clear the replaced copies that an earlier change couldn't clear.

    They lie in the shared folder or, once a session is visible again, in private
    storage. One with text that the copy of a visible session lacks stays there.
    """
    private_root = _private_archive_root(shared_dir)
    noted = conn.execute("SELECT path, kept FROM replaced_copies").fetchall()
    sessions = {row["shared_path"]: row for row in existing.values()} if noted else {}
    for path, kept in noted:
        old, row = Path(path), sessions.get(kept)
        root = next((r for r in (private_root, shared_dir) if _is_within(old, r)), None)
        if root is None:
            continue
        if _lexists(old) and path not in sessions:
            try:
                _check_storage_paths(old, Path(kept))
                if not _harden_managed_artifact(old, root):
                    continue
                visible = row is not None and row["visibility"] != "private"
                if visible and not _contains_copy(Path(kept), old):
                    continue
                retire = {old: private_root}
                PrivateStorageTransition(Path(kept), retire=retire).commit()
            except (OSError, StorageSafetyError):
                continue  # The next sync tries again.
        conn.execute("DELETE FROM replaced_copies WHERE path = ?", (path,))


def _clear_left_copies(existing, shared_dir: Path, owned: set, gate: Gate) -> None:
    """Clear the copies a killed sync left behind after their sessions moved on."""
    left = [p for p in shared_dir.glob("*/*/*/*.jsonl") if str(p) not in owned]
    sessions = {}
    for row in existing.values() if left else ():
        for name in {row["session_id"], Path(row["source_path"]).stem}:
            sessions.setdefault((row["username"], name), []).append(row)
    for path in left:
        same = sessions.get((path.parts[-4], path.stem), [])
        own = [Path(row["shared_path"]) for row in same]
        with suppress(OSError, StorageSafetyError):
            if gate.closed_rows(same) or gate.hidden & {r["session_id"] for r in same}:
                continue
            if any(c.parent.samefile(path.parent) and c.samefile(path) for c in own):
                continue  # The copy in force, under another spelling.
            for copy, row in zip(own, same, strict=True):
                _check_storage_paths(path, copy)
                if _harden_managed_artifact(path, shared_dir) and (
                    _contains_copy(copy, path) or row["visibility"] == "private"
                ):
                    retire = {path: _private_archive_root(shared_dir)}
                    PrivateStorageTransition(copy, retire=retire).commit()


def load_ignore_patterns(home: Path) -> list[str]:
    patterns = []
    for name in (".logpile-ignore", ".agentus-ignore"):
        ignore_file = home / name
        if not ignore_file.exists():
            continue
        with open(ignore_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    patterns.append(line)
    return patterns


def should_ignore(path: Path, patterns: list[str]) -> bool:
    name = str(path)
    for pattern in patterns:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(path.name, pattern):
            return True
    return False


def _format_copy_volume(value: int) -> str:
    amount = float(max(0, value))
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    unit = units[0]
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            break
        amount /= 1024
    return f"{amount:.1f} {unit}"


def _preflight_shared_copy_volume(
    *,
    home: Path,
    shared_dir: Path,
    existing: dict[str, object],
    patterns: list[str],
    disk_guarded: bool,
    gate: Gate,
) -> tuple[int, int, dict[str, tuple[int, float, str]]]:
    """Plan the archival-copy volume before mutating storage.

    A clone shares its blocks with the source, so the files that can be cloned
    are reported but need no room. If they don't clone after all, the free-space
    guard ends the sync at its floor. Without that guard every file must fit.
    Files that the local rules keep closed are neither opened nor planned.
    """
    planned: list[tuple[Path, object, os.stat_result]] = []
    planned_bytes = 0
    planned_files = 0
    cloned_bytes = 0
    clone_device = (
        os.stat(shared_dir).st_dev if disk_guarded and apfs.clone_available() else None
    )
    public_source_hashes: dict[str, tuple[int, float, str]] = {}
    seen_session_ids: set[tuple[str, str]] = set()
    transcripts = [
        discovered
        for discovered in discover_transcripts(home)
        if not should_ignore(discovered.path, patterns)
        and not (
            discovered.source == "claudecode"
            and _is_claude_workflow_journal(discovered.path)
        )
    ]
    if gate.rules.in_use:
        gate.learn_copies((found.path for found in transcripts), existing)
        # Even an unchanged row opens its copy to repair permissions.
        gate.learn(
            (found.path, row)
            for found in transcripts
            if (row := existing.get(gate.key(found.path))) is not None
        )
    for discovered in transcripts:
        jsonl_path = discovered.path
        session_key = (discovered.source, jsonl_path.stem)
        if session_key in seen_session_ids:
            continue
        seen_session_ids.add(session_key)
        row = existing.get(gate.key(jsonl_path))
        if row is not None and not gate.allows(jsonl_path, row):
            continue
        preflight_source = None
        if row is not None and row["visibility"] == "public":
            try:
                source_stat = jsonl_path.stat()
                if not gate.looks_open(jsonl_path, source_stat.st_size, row=row):
                    continue
                preflight_source = (
                    source_stat.st_size,
                    source_stat.st_mtime,
                    file_hash(jsonl_path),
                )
                public_source_hashes[str(jsonl_path)] = preflight_source
            except OSError:
                preflight_source = None
        if row is not None and _unchanged_on_disk(
            row,
            jsonl_path,
            shared_dir,
            preflight_source=preflight_source,
        ):
            continue
        try:
            source_stat = jsonl_path.stat()
        except OSError:
            continue
        planned.append((jsonl_path, row, source_stat))

    gate.learn((path, row) for path, row, _stat in planned)
    for jsonl_path, row, source_stat in planned:
        if not gate.allows(jsonl_path, row):
            continue
        size = max(0, source_stat.st_size)
        planned_bytes += size
        planned_files += 1
        if source_stat.st_dev == clone_device and _clone_allowed_by_flags(source_stat):
            cloned_bytes += size

    if not planned_files:
        return 0, 0, public_source_hashes
    free_bytes = shutil.disk_usage(shared_dir).free
    message = (
        "Archival shared-copy preflight plans "
        f"{_format_copy_volume(planned_bytes)} across {planned_files} transcript(s), "
        f"{_format_copy_volume(cloned_bytes)} of it as clones that share their blocks; "
        f"{_format_copy_volume(free_bytes)} free at {shared_dir}."
    )
    print(f"Warning: {message}", file=sys.stderr)
    if planned_bytes - cloned_bytes > free_bytes:
        raise StorageSafetyError(
            f"{message} Not enough free space; no transcript copies were started."
        )
    return planned_bytes, planned_files, public_source_hashes


def project_from_claude_path(jsonl_path: Path) -> str:
    """
    Claude encodes project paths as directory names like:
      -Users-maxghenis-PolicyEngine-policyengine-us
    We decode and return the leaf directory name.
    """
    # A sidechain lives below
    #   <encoded-project>/<root-session>/subagents/<agent>.jsonl
    # (and some workflow journals nest more deeply below ``subagents``).
    # The immediate parent is therefore not the encoded project directory.
    parts = jsonl_path.parts
    if "subagents" in parts:
        subagents_index = len(parts) - 1 - tuple(reversed(parts)).index("subagents")
        project_index = subagents_index - 2
        dir_name = (
            parts[project_index] if project_index >= 0 else jsonl_path.parent.name
        )
    else:
        dir_name = jsonl_path.parent.name
    dir_name = dir_name.removeprefix("-")
    # Claude replaces '/' with '-', but so does '-' in repo names, so just take last segment
    parts = dir_name.split("-")
    # Return the last non-empty, non-UUID-looking part
    for part in reversed(parts):
        if part and len(part) > 1:
            return part
    return dir_name or "unknown"


def _is_claude_workflow_journal(jsonl_path: Path) -> bool:
    """Claude workflow progress journals are not standalone transcripts.

    They repeat the same agentId as the full ``agent-*.jsonl`` transcript and
    contain only started/result progress records. Indexing both would make the
    zero-usage journal overwrite the real agent row; every journal is also
    literally named ``journal.jsonl``, so archived copies would collide.
    """
    return (
        jsonl_path.name == "journal.jsonl"
        and "subagents" in jsonl_path.parts
        and "workflows" in jsonl_path.parts
    )


def _git_output(workspace: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(workspace), *args],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    output = result.stdout.strip()
    return output or None


def _resolve_repo_metadata(
    workspace_root: str | None,
    cache: dict[str, dict[str, str | int | None]],
) -> dict[str, str | int | None]:
    key = (workspace_root or "").strip()
    if key in cache:
        return cache[key]

    if not key or key == "unknown":
        cache[key] = {
            "worktree_root": None,
            "repo_root": None,
            "repo_name": None,
            "git_branch": None,
            "git_commit": None,
            "git_dirty": 0,
        }
        return cache[key]

    workspace = _safe_expanduser(Path(key))
    if workspace.exists():
        try:
            workspace = workspace.resolve()
        except OSError:
            pass
    fallback_worktree_root = str(workspace)
    fallback_repo_name = workspace.name or None
    metadata: dict[str, str | int | None] = {
        "worktree_root": fallback_worktree_root,
        "repo_root": None,
        "repo_name": fallback_repo_name,
        "git_branch": None,
        "git_commit": None,
        "git_dirty": 0,
    }
    if not workspace.exists():
        cache[key] = metadata
        return metadata

    worktree_root = _git_output(
        workspace,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
    )
    if not worktree_root:
        cache[key] = metadata
        return metadata

    common_dir = _git_output(
        workspace,
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
    )
    repo_root = worktree_root
    if common_dir:
        common_path = Path(common_dir)
        if common_path.name == ".git":
            repo_root = str(common_path.parent)

    git_branch = _git_output(workspace, "rev-parse", "--abbrev-ref", "HEAD")
    if git_branch == "HEAD":
        git_branch = None

    metadata = {
        "worktree_root": worktree_root,
        "repo_root": repo_root,
        "repo_name": Path(repo_root).name
        or Path(worktree_root).name
        or fallback_repo_name,
        "git_branch": git_branch,
        "git_commit": _git_output(workspace, "rev-parse", "HEAD"),
        "git_dirty": 1 if _git_output(workspace, "status", "--porcelain") else 0,
    }
    cache[key] = metadata
    return metadata


def _normalize_workspace_root(workspace_root: str | None) -> str | None:
    value = (workspace_root or "").strip()
    if not value or value == "unknown":
        return None
    path = _safe_expanduser(Path(value))
    if path.exists():
        try:
            path = path.resolve()
        except OSError:
            pass
    return str(path)


def repository_roots() -> Callable[[str], list[str]]:
    """A function that names the worktree and the repository around a folder."""
    known: dict[str, list[str]] = {}

    def roots(folder: str) -> list[str]:
        workspace = _normalize_workspace_root(folder) or folder
        if workspace not in known:
            try:
                found = _git_output(
                    Path(workspace),
                    *("rev-parse", "--path-format=absolute"),
                    *("--show-toplevel", "--git-common-dir"),
                )
            except UnicodeDecodeError:
                raise  # There is a repository, and its name can't be read.
            except ValueError:
                found = None  # No folder can have such a name.
            known[workspace] = [
                # A repository's own folder is the one that .git lies in.
                str(Path(line).parent) if Path(line).name == ".git" else line
                for line in (found or "").splitlines()
            ]
        return known[workspace]

    return roots


def _public_source_closed(
    gate: Gate, path: Path, row, looked_at: Mapping[str, object]
) -> bool:
    """Whether a public session's file must stay shut.

    Unlike others it is read even if nothing changed. The space plan looks at
    only one of a session's files, and another may be the one that counts.
    """
    if row is None or row["visibility"] != "public":
        return False
    if not gate.allows(path, row):
        return True
    if not gate.rules.in_use or str(path) in looked_at:
        return False
    try:
        return not gate.looks_open(path, path.stat().st_size, row=row)
    except OSError:
        return True


def _repo_relative_path(normalized_path: str | None, root: str | None) -> str | None:
    if not normalized_path or not root:
        return None
    # A path captured from tool-call args can contain a null byte (or other
    # garbage); such a string can't be a real repo-relative path, and
    # Path.resolve() raises ValueError on it. Skip it rather than crash sync.
    if "\x00" in normalized_path or "\x00" in root:
        return None
    path = _safe_expanduser(Path(normalized_path))
    root_path = _safe_expanduser(Path(root))
    try:
        path = path.resolve(strict=False)
    except (OSError, ValueError):
        pass
    try:
        root_path = root_path.resolve(strict=False)
    except (OSError, ValueError):
        pass
    try:
        relative = str(path.relative_to(root_path))
    except ValueError:
        return None
    return relative if relative not in {"", "."} else None


class _AnnotatedSessionPaths:
    """Reusable lazy view that adds repo-relative paths without a list."""

    def __init__(
        self,
        session_paths,
        canonical_root: str | None,
    ) -> None:
        self._session_paths = session_paths
        self._canonical_root = canonical_root

    def __iter__(self):
        for session_path in self._session_paths:
            yield replace(
                session_path,
                repo_relative_path=_repo_relative_path(
                    session_path.normalized_path,
                    self._canonical_root,
                ),
            )

    def __len__(self) -> int:
        return len(self._session_paths)


def _annotate_session_paths(
    session_paths,
    *,
    repo_root: str | None,
    worktree_root: str | None,
    workspace_root: str | None,
) -> _AnnotatedSessionPaths:
    canonical_root = worktree_root or workspace_root
    return _AnnotatedSessionPaths(session_paths, canonical_root)


def _matches_any(command: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pattern.search(command) for pattern in patterns)


def _derive_session_activity(tool_calls, session_paths) -> dict[str, int]:
    metrics = {
        "write_path_count": 0,
        "read_path_count": 0,
        "search_path_count": 0,
        "test_run_count": 0,
        "test_failure_count": 0,
        "lint_run_count": 0,
        "lint_failure_count": 0,
        "build_run_count": 0,
        "build_failure_count": 0,
        "format_run_count": 0,
        "format_failure_count": 0,
        "git_status_count": 0,
        "git_diff_count": 0,
        "git_commit_count": 0,
        "activity_version": SESSION_ACTIVITY_VERSION,
    }

    if len(session_paths):
        with tempfile.TemporaryDirectory(prefix="logpile-path-counts-") as td:
            count_db_path = Path(td) / "paths.sqlite"
            fd = os.open(
                count_db_path,
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            os.close(fd)
            count_db = sqlite3.connect(count_db_path)
            try:
                count_db.execute("PRAGMA journal_mode = OFF")
                count_db.execute("PRAGMA synchronous = OFF")
                count_db.execute("PRAGMA temp_store = FILE")
                count_db.execute("PRAGMA cache_size = -1024")
                count_db.execute("PRAGMA mmap_size = 0")
                count_db.execute(
                    """
                    CREATE TABLE unique_paths (
                        operation TEXT NOT NULL,
                        normalized_path TEXT NOT NULL,
                        PRIMARY KEY (operation, normalized_path)
                    ) WITHOUT ROWID
                    """
                )
                count_db.executemany(
                    "INSERT OR IGNORE INTO unique_paths VALUES (?, ?)",
                    (
                        (path.operation, path.normalized_path)
                        for path in session_paths
                        if path.operation in {"write", "read", "search"}
                    ),
                )
                for operation, count in count_db.execute(
                    "SELECT operation, COUNT(*) FROM unique_paths GROUP BY operation"
                ):
                    metrics[f"{operation}_path_count"] = int(count)
            finally:
                count_db.close()

    for tool_call in tool_calls:
        command = (tool_call.command or "").strip().lower()
        if not command:
            continue

        is_test = _matches_any(command, _TEST_PATTERNS)
        is_lint = _matches_any(command, _LINT_PATTERNS)
        is_build = _matches_any(command, _BUILD_PATTERNS)
        is_format = _matches_any(command, _FORMAT_PATTERNS)

        if is_test:
            metrics["test_run_count"] += 1
            if tool_call.is_error:
                metrics["test_failure_count"] += 1
        if is_lint:
            metrics["lint_run_count"] += 1
            if tool_call.is_error:
                metrics["lint_failure_count"] += 1
        if is_build:
            metrics["build_run_count"] += 1
            if tool_call.is_error:
                metrics["build_failure_count"] += 1
        if is_format:
            metrics["format_run_count"] += 1
            if tool_call.is_error:
                metrics["format_failure_count"] += 1
        if re.search(r"\bgit\s+status\b", command):
            metrics["git_status_count"] += 1
        if re.search(r"\bgit\s+diff\b", command):
            metrics["git_diff_count"] += 1
        if re.search(r"\bgit\s+commit\b", command):
            metrics["git_commit_count"] += 1

    return metrics


def _clip_text(value: str | None, limit: int = 160) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _sample_paths(session_paths: list, limit: int = 2) -> list[str]:
    samples: list[str] = []
    seen: set[str] = set()
    for session_path in session_paths:
        if session_path.operation != "write":
            continue
        label = (
            session_path.repo_relative_path
            or session_path.relative_path
            or session_path.display_path
        )
        if not label or label in seen:
            continue
        seen.add(label)
        samples.append(label)
        if len(samples) >= limit:
            break
    return samples


def _status_from_activity(activity: dict[str, int], error_count: int) -> str:
    made_changes = (
        (activity.get("write_path_count") or 0) > 0
        or (activity.get("format_run_count") or 0) > 0
        or (activity.get("git_commit_count") or 0) > 0
    )
    passed_checks = any(
        (activity.get(total_key) or 0) > (activity.get(failure_key) or 0)
        for total_key, failure_key in (
            ("test_run_count", "test_failure_count"),
            ("build_run_count", "build_failure_count"),
            ("lint_run_count", "lint_failure_count"),
        )
    )
    has_failures = (
        error_count > 0
        or (activity.get("test_failure_count") or 0) > 0
        or (activity.get("build_failure_count") or 0) > 0
        or (activity.get("lint_failure_count") or 0) > 0
        or (activity.get("format_failure_count") or 0) > 0
    )
    if has_failures:
        if made_changes or passed_checks:
            return "partial"
        return "failed"
    if made_changes or passed_checks:
        return "success"
    return "exploration"


def _derive_session_narrative(
    *,
    source: str,
    project: str,
    repo_name: str | None,
    first_user_message: str | None,
    error_count: int,
    activity: dict[str, int],
    session_paths: list,
) -> dict[str, str | int | None]:
    goal = _clip_text(first_user_message, limit=180)
    status = _status_from_activity(activity, error_count)

    scope = (
        repo_name or (project if project and project != "unknown" else None) or source
    )
    summary_bits: list[str] = [f"Worked in {scope}."]

    write_count = activity.get("write_path_count") or 0
    if write_count:
        path_samples = _sample_paths(session_paths)
        path_fragment = f" ({', '.join(path_samples)})" if path_samples else ""
        summary_bits.append(
            f"Touched {write_count} file{'s' if write_count != 1 else ''}{path_fragment}."
        )

    for label, total_key, failure_key in (
        ("tests", "test_run_count", "test_failure_count"),
        ("lint checks", "lint_run_count", "lint_failure_count"),
        ("builds", "build_run_count", "build_failure_count"),
    ):
        total = activity.get(total_key) or 0
        failures = activity.get(failure_key) or 0
        if not total:
            continue
        fragment = f"Ran {label} {total} time{'s' if total != 1 else ''}"
        if failures:
            fragment += f" with {failures} failure{'s' if failures != 1 else ''}"
        summary_bits.append(f"{fragment}.")

    commit_count = activity.get("git_commit_count") or 0
    if commit_count:
        summary_bits.append(
            f"Made {commit_count} git commit{'s' if commit_count != 1 else ''}."
        )
    elif not write_count and not any(
        (activity.get(key) or 0) > 0
        for key in ("test_run_count", "lint_run_count", "build_run_count")
    ):
        summary_bits.append("Primarily inspected files and commands.")

    if status == "success":
        if commit_count:
            outcome = f"Ended with {commit_count} git commit{'s' if commit_count != 1 else ''}."
        elif write_count:
            outcome = "Ended with code changes and no recorded failing checks."
        else:
            outcome = "Completed without recorded failures."
    elif status == "partial":
        failure_parts = []
        for label, key in (
            ("test", "test_failure_count"),
            ("lint", "lint_failure_count"),
            ("build", "build_failure_count"),
        ):
            count = activity.get(key) or 0
            if count:
                failure_parts.append(
                    f"{count} {label} failure{'s' if count != 1 else ''}"
                )
        joined = ", ".join(failure_parts) if failure_parts else "recorded errors"
        outcome = f"Made progress, but left {joined}."
    elif status == "failed":
        failure_parts = []
        for label, key in (
            ("test", "test_failure_count"),
            ("lint", "lint_failure_count"),
            ("build", "build_failure_count"),
        ):
            count = activity.get(key) or 0
            if count:
                failure_parts.append(
                    f"{count} {label} failure{'s' if count != 1 else ''}"
                )
        joined = ", ".join(failure_parts) if failure_parts else "errors"
        outcome = f"Ended with {joined} and no successful publish signal."
    else:
        outcome = "No decisive code-change outcome was recorded."

    return {
        "session_goal": goal,
        "session_summary": " ".join(summary_bits),
        "session_outcome": outcome,
        "session_status": status,
        "narrative_version": SESSION_NARRATIVE_VERSION,
    }


def _compute_duration(t1: str, t2: str) -> float | None:
    if not t1 or not t2:
        return None
    try:
        from datetime import datetime

        d1 = datetime.fromisoformat(t1)
        d2 = datetime.fromisoformat(t2)
        return max(0.0, (d2 - d1).total_seconds())
    except Exception:
        return None


def _backfill_tokens_from_shared(
    conn,
    verbose: bool = False,
    control: _SyncControl | None = None,
    gate: Gate | None = None,
) -> tuple[int, set[str]]:
    """Re-parse stale sessions whose source is gone but shared copy survives.

    Claude Code rotates transcripts after ~30 days and Codex sessions can be
    deleted outright; the ledger keeps their rows. Without this, those rows
    could never pick up parser fixes. Refresh every parser-derived field that
    replay detection can suppress: identity/lineage, timestamps, message and
    tool counts, tool rows, token components, daily usage, and claims. Repo,
    Most narrative, visibility, and storage metadata remains untouched because
    it depends on sync-time context rather than transcript parsing. The goal is
    the clipped first user message, so it is refreshed alongside that field to
    remove payload text admitted by older parser versions.

    Returns (backfilled_count, session ids needing a native_* refresh).
    """
    rows = conn.execute(
        """
        SELECT session_id, source, source_path, shared_path, file_size,
               sessions.file_hash, session_search_state.file_hash AS indexed_file_hash,
               transcript_offset AS indexed_transcript_offset,
               workspace_root, worktree_root, repo_root
        FROM sessions
        LEFT JOIN session_search_state USING (session_id)
        WHERE (
                COALESCE(token_version, 0) < ?
                OR COALESCE(identity_version, 0) < ?
              )
          AND shared_path IS NOT NULL AND shared_path != ''
        """,
        (SESSION_TOKEN_VERSION, SESSION_IDENTITY_VERSION),
    ).fetchall()
    backfilled = 0
    affected: set[str] = set()
    if gate is not None:
        excluded = gate.hidden | gate.refused
        rows = [row for row in rows if row["session_id"] not in excluded]
    closed = gate.closed_rows(rows) if gate is not None else set()
    for row in rows:
        if control is not None and control.should_stop():
            break
        if row["session_id"] in closed:
            continue
        if Path(row["source_path"]).exists():
            continue  # live files belong to the main scan loops
        shared_file = Path(row["shared_path"])
        if not shared_file.exists():
            continue
        parser = (
            parse_claudecode_session
            if row["source"] == "claudecode"
            else parse_codex_session
        )
        try:
            size = shared_file.stat().st_size
            if not (
                size >= (row["file_size"] or 0)
                and holds_recorded_revision(row, shared_file)
                and holds_indexed_text(row, shared_file, size, row["file_hash"])
            ):
                if gate is not None:
                    gate.refused.add(row["session_id"])
                continue
            if gate is not None and not gate.looks_open(shared_file, size, row=row):
                continue
            info = parser(shared_file)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise
            if verbose:
                print(
                    f"  Skipped unavailable shared copy {shared_file}: {exc}",
                    file=sys.stderr,
                )
            continue
        if info is None or isinstance(info, PrivateSessionMarker):
            continue
        conn.execute(
            """
            UPDATE sessions
            SET first_timestamp = ?,
                last_timestamp = ?,
                duration_seconds = ?,
                user_message_count = ?,
                assistant_message_count = ?,
                tool_call_count = ?,
                error_count = ?,
                total_input_tokens = ?,
                total_output_tokens = ?,
                fresh_input_tokens = ?,
                cached_input_tokens = ?,
                cache_creation_input_tokens = ?,
                cache_creation_5m_input_tokens = ?,
                cache_creation_1h_input_tokens = ?,
                cache_creation_unknown_input_tokens = ?,
                reasoning_output_tokens = ?,
                token_version = ?,
                first_user_message = ?,
                session_goal = ?,
                parent_session_id = ?,
                spawn_depth = ?,
                thread_id = ?,
                parent_thread_id = ?,
                identity_version = ?,
                model = COALESCE(?, model)
            WHERE session_id = ?
            """,
            (
                info.first_timestamp,
                info.last_timestamp,
                _compute_duration(info.first_timestamp, info.last_timestamp),
                info.user_message_count,
                info.assistant_message_count,
                info.tool_call_count,
                info.error_count,
                info.total_input_tokens,
                info.total_output_tokens,
                info.fresh_input_tokens,
                info.cached_input_tokens,
                info.cache_creation_input_tokens,
                info.cache_creation_5m_input_tokens,
                info.cache_creation_1h_input_tokens,
                info.cache_creation_unknown_input_tokens,
                info.reasoning_output_tokens,
                SESSION_TOKEN_VERSION,
                info.first_user_message,
                _clip_text(info.first_user_message, limit=180),
                info.parent_session_id if row["source"] == "claudecode" else None,
                info.spawn_depth,
                info.thread_id,
                info.parent_thread_id,
                SESSION_IDENTITY_VERSION,
                info.model,
                row["session_id"],
            ),
        )
        refresh_session_publication_metadata(
            conn,
            row["session_id"],
            reason="rotated transcript metadata drifted from the reviewed revision",
        )
        insert_tool_calls(conn, row["session_id"], info.tool_calls)
        insert_session_daily_usage(conn, row["session_id"], info.daily_usage)
        affected.add(row["session_id"])
        if row["source"] == "claudecode":
            affected |= apply_message_claims(
                conn, row["session_id"], info.message_usage
            )
        backfilled += 1
        if control is not None:
            control.note_progress()
        if backfilled % 200 == 0:
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if verbose:
            print(
                f"  Backfilled parsed state from shared copy: {row['session_id'][:20]}…"
            )
    return backfilled, affected


def _resolve_canonical_parents(conn) -> None:
    """Resolve raw thread parentage to exact, same-owner session keys.

    Codex stores a thread UUID in transcript metadata while the ledger uses
    the full rollout filename stem as its primary key. Resolution is deferred
    until every live and rotated transcript has been parsed so a child may be
    encountered before its parent. Raw ``parent_thread_id`` remains available
    even when no canonical parent exists; ``parent_session_id`` is NULL unless
    it joins an actual same-user, same-source row and never points to itself.
    """
    # Guarded: an UPDATE that rewrites an indexed column with its current
    # value still rewrites the index entry, so only changed rows are touched.
    conn.execute(
        """
        WITH resolved AS (
            SELECT
                child.session_id AS session_id,
                (
                    SELECT parent.session_id
                    FROM sessions AS parent
                    WHERE parent.username = child.username
                      AND parent.source = child.source
                      AND parent.thread_id = child.parent_thread_id
                      AND (
                          child.thread_id IS NULL
                          OR parent.thread_id != child.thread_id
                      )
                      AND parent.session_id != child.session_id
                    ORDER BY COALESCE(parent.first_timestamp, ''), parent.session_id
                    LIMIT 1
                ) AS parent_session_id
            FROM sessions AS child
            WHERE child.parent_thread_id IS NOT NULL
              AND child.parent_thread_id != ''
        )
        UPDATE sessions
        SET parent_session_id = resolved.parent_session_id
        FROM resolved
        WHERE sessions.session_id = resolved.session_id
          AND sessions.parent_session_id IS NOT resolved.parent_session_id
        """
    )
    # A current Codex row without raw parent evidence is a root. Older raw UUID
    # values in parent_session_id must not survive as dangling pseudo-keys.
    conn.execute(
        """
        UPDATE sessions
        SET parent_session_id = NULL
        WHERE source = 'codex'
          AND (parent_thread_id IS NULL OR parent_thread_id = '')
          AND parent_session_id IS NOT NULL
        """
    )
    # Claude parents are already canonical session ids, but validate them with
    # the same graph-integrity rule and clear unresolved/self references.
    conn.execute(
        """
        UPDATE sessions AS child
        SET parent_session_id = NULL
        WHERE child.parent_session_id IS NOT NULL
          AND (
            child.parent_session_id = child.session_id
            OR NOT EXISTS (
                SELECT 1
                FROM sessions AS parent
                WHERE parent.session_id = child.parent_session_id
                  AND parent.username = child.username
                  AND parent.source = child.source
            )
          )
        """
    )


def _is_rotation_error(exc: OSError) -> bool:
    return exc.errno in {errno.ENOENT, getattr(errno, "ESTALE", errno.ENOENT)}


def _report_rotation_skip(path: Path, exc: OSError, verbose: bool) -> None:
    if verbose:
        print(f"  Skipped rotating session {path}: {exc}", file=sys.stderr)


def _tighten_private_marker(
    conn,
    *,
    existing_row,
    jsonl_path: Path,
    shared_dir: Path,
    marker: PrivateSessionMarker,
    fhash: str,
    file_stat,
    now: str,
) -> Path:
    storage_row = dict(existing_row)
    storage_row["source_path"] = str(jsonl_path)
    transition = prepare_private_session_storage(
        storage_row, shared_dir=shared_dir, size_limit=file_stat.st_size
    )
    try:
        if (
            not _harden_managed_artifact(
                transition.archive_path,
                _private_archive_root(shared_dir),
            )
            or file_hash(transition.archive_path) != fhash
        ):
            raise OSError(
                errno.EIO,
                "private marker archival copy hash mismatch; source metadata was not advanced",
            )
        conn.execute(
            """
            UPDATE sessions
            SET source_path = ?,
                file_hash = ?,
                file_size = ?,
                file_mtime = ?,
                synced_at = ?
            WHERE session_id = ?
            """,
            (
                str(jsonl_path),
                fhash,
                file_stat.st_size,
                file_stat.st_mtime,
                now,
                existing_row["session_id"],
            ),
        )
        transition_session_visibility(
            conn,
            existing_row["session_id"],
            "private",
            shared_dir=shared_dir,
            transition_source="marker",
            reason=f"inline {marker.marker}",
            manage_storage=False,
            storage_transition=transition,
        )
        _clear_copy_retry(conn, jsonl_path, existing_row["session_id"])
        return transition.archive_path
    except OSError as exc:
        if transition.active:
            transition.rollback()
        _record_copy_retry(
            conn,
            source_path=jsonl_path,
            session_id=existing_row["session_id"],
            expected_sha256=fhash,
            file_stat=file_stat,
            error=exc,
        )
        conn.commit()
        raise
    except BaseException:
        if transition.active:
            transition.rollback()
        raise


_STRUCTURE_VERSION_COLUMNS = (
    ("activity_version", SESSION_ACTIVITY_VERSION),
    ("narrative_version", SESSION_NARRATIVE_VERSION),
    ("objective_version", SESSION_OBJECTIVE_VERSION),
    ("origin_version", SESSION_ORIGIN_VERSION),
    ("token_version", SESSION_TOKEN_VERSION),
    ("identity_version", SESSION_IDENTITY_VERSION),
)


class _CopyMarkerCache:
    """Which privacy marker, if any, each duplicate transcript copy holds.

    Keyed by path and remembered with the copy's (dev, ino, size, mtime, ctime),
    so a copy is only read again after it changes. The last one moves with every
    change, even one that puts the time back. Stored as a small 0600 JSON file
    beside the parse states; losing it only costs a rescan.
    """

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "copy-markers.json"
        try:
            self.entries = json.loads(self.path.read_text())
            if not isinstance(self.entries, dict):
                self.entries = {}
        except (OSError, ValueError):
            self.entries = {}
        self.dirty = False
        self.used: set[str] = set()

    def _look(self, path: Path) -> tuple[list, list | None]:
        info = path.stat()
        identity = [info.st_dev, info.st_ino, info.st_size, info.st_mtime]
        identity.append(info.st_ctime_ns)
        cached = self.entries.get(str(path))
        if isinstance(cached, list) and len(cached) == 6 and cached[:5] == identity:
            return identity, cached
        return identity, None

    def knows(self, path: Path) -> bool:
        """Whether the file is as it was when it was read."""
        return self._look(path)[1] is not None

    def marker(self, path: Path) -> str | None:
        identity, cached = self._look(path)
        self.used.add(str(path))
        if cached:
            return cached[5]
        marker = find_private_marker(path)
        self.entries[str(path)] = [*identity, marker]
        self.dirty = True
        return marker

    def state(self, path: Path) -> tuple[int, float]:
        """The size and time of the file as it was when it was read."""
        return tuple(self.entries[str(path)][2:4])

    def save(self, *, complete: bool) -> None:
        """Write what was learned. After a complete sync, forget all other files."""
        stale = set(self.entries) - self.used if complete else set()
        for key in stale:
            del self.entries[key]
        if not (self.dirty or stale):
            return
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(self.entries, handle)
            os.replace(tmp, self.path)
        except OSError:
            # Only a cache: a later sync rescans what it cannot remember.
            tmp.unlink(missing_ok=True)


def _canonical_claude_copies(
    paths: list[Path], patterns: list[str], markers: _CopyMarkerCache, alternatives
) -> dict[str, Path | None]:
    """For session ids with several transcript files, the one copy to sync.

    One session id can have a transcript under more than one project
    directory. Rows are keyed by session id, so syncing every copy made the
    row flip between them, and every copy was reparsed and every derived row
    rewritten on every run. A copy carrying a privacy marker wins, so the
    session stays private even when a newer copy lacks the marker (and that
    newer copy's content is then never indexed); otherwise the most recently
    modified copy wins. Ties go to the last path in sorted order, the copy
    whose row used to survive a run. When any copy cannot be read, the id
    maps to None and no copy is synced this run: without every copy's
    marker, sync cannot tell whether the session opted out.
    """
    by_stem: dict[str, list[Path]] = {}
    for path in paths:
        if should_ignore(path, patterns) or _is_claude_workflow_journal(path):
            continue
        by_stem.setdefault(path.stem, []).append(path)

    chosen: dict[str, Path | None] = {}
    for stem, copies in by_stem.items():
        if len(copies) < 2:
            continue
        try:
            ranked = [
                (markers.marker(path) is not None, path.stat().st_mtime, str(path))
                for path in copies
            ]
        except OSError as exc:
            print(
                f"Warning: skipped session {stem} this sync: a copy could not be "
                f"read to check for a privacy marker ({exc}).",
                file=sys.stderr,
            )
            chosen[stem] = None
            continue
        ranked.sort(reverse=True)
        chosen[stem] = Path(ranked[0][2])
        if not ranked[0][0]:
            # The next one has its turn if this one doesn't extend what is stored.
            order = [Path(item[2]) for item in ranked]
            for priority, (path, other) in enumerate(zip(order, [*order[1:], None])):
                alternatives[path] = (priority, other)
    return chosen


def _needs_structure_backfill(existing_row) -> bool:
    """Whether an existing row must be reparsed even if its file is unchanged."""
    if not existing_row:
        return False
    # A marker-private session keeps the stats it had before the marker; a
    # reparse returns the marker again, so only a content change (the normal
    # change check) is worth a reparse.
    if existing_row["visibility_source"] == "marker":
        return False
    if any(
        (existing_row[column] or 0) < version
        for column, version in _STRUCTURE_VERSION_COLUMNS
    ):
        return True
    if (existing_row["structure_version"] or 0) >= SESSION_STRUCTURE_VERSION:
        return False
    # Legacy rows written before structure_version: empty structural fields
    # meant "never computed".
    return (
        (existing_row["workspace_root"] or "") == ""
        or (existing_row["worktree_root"] or "") == ""
        or (existing_row["repo_name"] or "") == ""
        or (existing_row["session_status"] or "") == ""
        or (existing_row["session_summary"] or "") == ""
        or (existing_row["session_origin"] or "") == ""
        or (
            (existing_row["tool_call_count"] or 0) > 0
            and not existing_row["path_count"]
        )
    )


def _stamp_structure(conn, session_id: str) -> None:
    conn.execute(
        "UPDATE sessions SET structure_version = ? "
        "WHERE session_id = ? AND structure_version IS NOT ?",
        (SESSION_STRUCTURE_VERSION, session_id, SESSION_STRUCTURE_VERSION),
    )


def _stamp_settled_structure(conn) -> None:
    """Settle legacy rows whose only 'missing' structure is legitimately empty.

    A row at every current parser version was written by one full parse that
    set its workspace, repo and path rows together, so an empty repo name
    (cwd "/") or zero path rows (tool calls without file arguments) is that
    parse's answer, not a gap. Before structure_version existed, those rows
    failed the legacy heuristics on every sync and were reparsed forever.
    Runs once per structure version.
    """
    marker = str(SESSION_STRUCTURE_VERSION)
    if get_meta(conn, "structure_version_settled") == marker:
        return
    current = " AND ".join(
        f"COALESCE({column}, 0) >= {int(version)}"
        for column, version in _STRUCTURE_VERSION_COLUMNS
    )
    conn.execute(
        f"""
        UPDATE sessions
        SET structure_version = ?
        WHERE COALESCE(structure_version, 0) < ?
          AND {current}
          AND COALESCE(workspace_root, '') != ''
          AND COALESCE(worktree_root, '') != ''
          AND COALESCE(session_status, '') != ''
          AND COALESCE(session_summary, '') != ''
          AND COALESCE(session_origin, '') != ''
          AND (
              COALESCE(repo_name, '') = ''
              OR (
                  COALESCE(tool_call_count, 0) > 0
                  AND NOT EXISTS (
                      SELECT 1 FROM session_paths sp
                      WHERE sp.session_id = sessions.session_id
                  )
              )
          )
        """,
        (SESSION_STRUCTURE_VERSION, SESSION_STRUCTURE_VERSION),
    )
    set_meta(conn, "structure_version_settled", marker)


@dataclass(frozen=True)
class _ScanStat:
    """The size/mtime a scan observed, in os.stat_result's attribute names."""

    st_size: int
    st_mtime: float


@dataclass(frozen=True)
class _SyncTranscript:
    scan: TranscriptScan
    stat: _ScanStat
    checkpoint: object | None  # parsers.ParseCheckpoint
    state_file: str | None


def parse_state_dir(db_path: Path) -> Path:
    """Directory holding resumable parse states, beside the database."""
    return Path(f"{db_path}.parse-state")


def _parse_state_name(jsonl_path: Path) -> str:
    digest = hashlib.sha256(str(jsonl_path).encode("utf-8", "surrogateescape"))
    return f"{digest.hexdigest()[:32]}.sqlite"


def _scan_for_sync(
    conn, jsonl_path: Path, session_id: str, *, resume: bool
) -> _SyncTranscript:
    entry = get_transcript_checkpoint(conn, str(jsonl_path)) if resume else None
    checkpoint, state_file = entry if entry else (None, None)
    search_row = conn.execute(
        "SELECT transcript_offset FROM session_search_state WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    scan = scan_transcript(
        jsonl_path,
        prefix_offsets=[
            checkpoint.offset if checkpoint is not None else None,
            search_row[0] if search_row is not None else None,
        ],
    )
    return _SyncTranscript(
        scan=scan,
        stat=_ScanStat(st_size=scan.size, st_mtime=scan.mtime),
        checkpoint=checkpoint,
        state_file=state_file,
    )


def _keeps_parse_state(scan: TranscriptScan, limits: SyncLimits) -> bool:
    """Only large, recently written transcripts are worth a resumable state."""
    return (
        scan.size >= limits.parse_state_min_bytes
        and time.time() - scan.mtime <= limits.parse_state_max_idle_seconds
    )


def _parse_for_sync(
    source: str,
    jsonl_path: Path,
    transcript: _SyncTranscript,
    state_dir: Path,
    limits: SyncLimits,
):
    state_path = None
    if _keeps_parse_state(transcript.scan, limits):
        state_path = state_dir / _parse_state_name(jsonl_path)
    elif transcript.state_file:
        remove_parse_state(state_dir / transcript.state_file)
    if state_path is None:
        return parse_transcript(source, jsonl_path, transcript.scan)
    try:
        return parse_transcript(
            source,
            jsonl_path,
            transcript.scan,
            state_path=state_path,
            checkpoint=transcript.checkpoint,
        )
    except sqlite3.Error as exc:
        remove_parse_state(state_path)
        if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF == sqlite3.SQLITE_FULL:
            raise OSError(errno.ENOSPC, f"parse state: {exc}") from exc
        # A damaged state file only costs the resume: parse from byte 0.
        return parse_transcript(source, jsonl_path, transcript.scan)


def _record_parse_checkpoint(
    conn,
    *,
    jsonl_path: Path,
    session_id: str,
    source: str,
    transcript: _SyncTranscript,
    parsed,
    now: str,
) -> None:
    """Point the database at the parse state this sync committed, if any.

    Written in the same transaction as the session's rows. A state file that
    ran ahead of a rolled-back transaction carries a generation the row does
    not name, so the next sync reparses from byte 0 instead of resuming.
    """
    if parsed.checkpoint is None:
        if transcript.checkpoint is not None:
            delete_transcript_checkpoint(conn, str(jsonl_path))
        return
    put_transcript_checkpoint(
        conn,
        source_path=str(jsonl_path),
        session_id=session_id,
        source=source,
        checkpoint=parsed.checkpoint,
        state_file=_parse_state_name(jsonl_path),
        file_mtime=transcript.scan.mtime,
        now=now,
    )


class _ParseSlot:
    """Holds the one open parse whose lazy sequences sync is still reading."""

    def __init__(self) -> None:
        self._parsed = None

    def hold(self, parsed) -> None:
        self.release()
        self._parsed = parsed

    def release(self) -> None:
        if self._parsed is not None:
            parsed, self._parsed = self._parsed, None
            parsed.close()


def _revoke_kept_publication(conn, session_id: str) -> None:
    """Unpublish a session whose file has other text than was reviewed."""
    sql = "SELECT visibility FROM sessions WHERE session_id = ?"
    if conn.execute(sql, (session_id,)).fetchone()[0] != "public":
        return
    transition_session_visibility(
        conn,
        session_id,
        "unlisted",
        shared_dir=None,
        transition_source="drift",
        reason="source changed; publication revoked and requeued",
        manage_storage=False,
    )
    conn.execute(
        "UPDATE sessions SET publication_state = 'source_drift' WHERE session_id = ?",
        (session_id,),
    )
    conn.commit()


def _move_private_copies(conn, shared_dir: Path, gate: Gate, looked_at: set) -> None:
    """Move the private sessions' copies out of the shared folder.

    A session gets private in the index first, so a move that fails or a sync that
    is killed leaves only this to do, whether or not the session has a file yet.
    The copies of closed sessions stay, but for the ``looked_at``.
    """
    sql = "SELECT * FROM sessions WHERE visibility = 'private' AND shared_path != ''"
    rows = [
        row
        for row in conn.execute(sql).fetchall()
        if _is_within(Path(row["shared_path"]), shared_dir)
        and _lexists(Path(row["shared_path"]))
    ]
    closed = gate.closed_rows(rows) - looked_at if rows else ()
    failed = 0
    for row in rows:
        if row["session_id"] in closed:
            continue
        # What is stored goes there, whatever the file holds now.
        kept = {**dict(row), "source_path": row["shared_path"]}
        try:
            transition = prepare_private_session_storage(kept, shared_dir=shared_dir)
        except (OSError, StorageSafetyError):
            failed += 1
            continue
        conn.execute(
            "UPDATE sessions SET shared_path = ? WHERE session_id = ?",
            (str(transition.archive_path), row["session_id"]),
        )
        defer_storage_transition(conn, transition)
    if failed:
        print(
            f"Warning: the copies of {failed} private session(s) are still in the "
            "shared folder. The next sync tries again.",
            file=sys.stderr,
        )


def _collect_parse_states(conn, state_dir: Path, limits: SyncLimits) -> None:
    """Drop parse states for idle transcripts and files no row points at."""
    keep: set[str] = set()
    stale: list[tuple[str, str]] = []
    now = time.time()
    for source_path, state_file, file_mtime in iter_transcript_checkpoints(conn):
        if (
            file_mtime is None
            or now - file_mtime > limits.parse_state_max_idle_seconds
            or not Path(source_path).exists()
        ):
            stale.append((source_path, state_file))
        else:
            keep.add(state_file)
    for source_path, state_file in stale:
        delete_transcript_checkpoint(conn, source_path)
    conn.commit()
    for source_path, state_file in stale:
        remove_parse_state(state_dir / state_file)
    try:
        entries = list(state_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        name = entry.name
        base = name.removesuffix("-journal")
        if base.endswith(".sqlite") and base not in keep:
            remove_parse_state(state_dir / base)


def sync_sessions(
    shared_dir: Path,
    db_path: Path,
    username: str,
    machine: str,
    home: Path,
    verbose: bool = False,
    limits: SyncLimits | None = None,
) -> SyncResult:
    """
    Discover, parse, and copy sessions.
    Returns tuple-compatible counts plus a typed completion status.

    A second hard link to a closed file cannot be recognized.
    Known hidden descendants stay unopened. When only the transcript names
    a hidden parent, sync can read it to learn that, but won't copy or index it.

    Holds an exclusive lock for the duration: a concurrent sync (e.g. the
    usage-tracker launchd job overlapping a manual run) returns a typed
    lock-contended result instead of interleaving copies onto shared files.

    ``limits`` (default: SyncLimits.from_env()) bounds the run: a sync that
    would start on a volume below the free-space floor returns
    SyncDiskDeferred without writing anything, and one that runs out of
    budget, falls below the floor, or receives SIGTERM stops at a session
    boundary and returns SyncPartial.
    """
    limits = SyncLimits.from_env() if limits is None else limits
    with sync_lock(db_path) as acquired:
        if not acquired:
            # Always audible: a silent (0, 0, 0) reads as "synced, all quiet"
            # to humans and scripts checking the summary line.
            print("Skipped: another logpile sync holds the lock.", file=sys.stderr)
            return SyncLockContended(0, 0, 0)
        control = _SyncControl(limits, [Path(db_path), Path(shared_dir)])
        deferral = control.check_disk()
        if deferral is not None:
            print(f"Deferred: {deferral}; sync did not start.", file=sys.stderr)
            return SyncDiskDeferred(deferral)
        token = _AFTER_FULL_COPY.set(control.look_at_disk_next)
        copy_token = _CONTROL.set(control)
        try:
            with _graceful_termination(control):
                return _sync_sessions(
                    shared_dir, db_path, username, machine, home, verbose, control
                )
        finally:
            _AFTER_FULL_COPY.reset(token)
            _CONTROL.reset(copy_token)


def sync_lock_path(db_path: Path) -> Path:
    return Path(f"{db_path}.sync.lock")


@contextmanager
def sync_lock(db_path: Path) -> Iterator[bool]:
    """Hold the exclusive per-database storage lock that serializes syncs.

    Yields True while the lock is held, or False (holding nothing) when
    another process holds it.  Raises SyncLockError when the lock path is
    unsafe or the filesystem cannot lock, so callers never mistake a broken
    lock for mere contention.  sync and reclone-shared take this lock, so
    they never interleave.  Visibility transitions (``logpile private``,
    ``logpile visibility``, publish approval, visibility-rule recomputation)
    and reconciliation also hold it through database and storage cleanup.
    """
    lock_path = sync_lock_path(db_path)
    _secure_mkdir(lock_path.parent, harden_existing=False)
    lock_fd: int | None = None
    try:
        lock_flags = os.O_WRONLY | os.O_CREAT
        lock_flags |= getattr(os, "O_CLOEXEC", 0)
        lock_flags |= getattr(os, "O_NOFOLLOW", 0)
        lock_flags |= getattr(os, "O_NONBLOCK", 0)
        lock_fd = os.open(lock_path, lock_flags, 0o600)
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise SyncLockError(f"Refusing non-regular sync lock path: {lock_path}")
        os.fchmod(lock_fd, 0o600)
    except SyncLockError:
        if lock_fd is not None:
            os.close(lock_fd)
        raise
    except OSError as exc:
        if lock_fd is not None:
            os.close(lock_fd)
        raise SyncLockError(
            f"Could not safely open sync lock {lock_path}: {exc}"
        ) from exc
    with os.fdopen(lock_fd, "w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise SyncLockError(
                    f"Could not acquire sync lock {lock_path}: {exc}"
                ) from exc
            yield False
            return
        yield True


def _sync_sessions(
    shared_dir: Path,
    db_path: Path,
    username: str,
    machine: str,
    home: Path,
    verbose: bool,
    control: _SyncControl,
) -> SyncResult:
    """Locked body of sync_sessions."""
    limits = control.limits
    hashes = hidden.read_list(db_path)
    init_db(db_path)
    _secure_shared_mkdir(shared_dir, shared_dir)
    patterns = load_ignore_patterns(home)
    now = datetime.now(UTC).isoformat()
    new_count = updated_count = skipped_count = 0

    with get_db(db_path) as conn:
        canonical_username = _resolve_sync_username(conn, username)
        canonical_username = ensure_user(
            conn, canonical_username, display_name=canonical_username
        )
        user_row = conn.execute(
            "SELECT default_session_visibility FROM users WHERE username = ?",
            (canonical_username,),
        ).fetchone()
        default_visibility = (
            user_row["default_session_visibility"] if user_row else "unlisted"
        )
        # Before loading rows, so this run already treats them as settled.
        _stamp_settled_structure(conn)
        existing = {
            row["session_id"]: row
            for row in conn.execute(
                """
                SELECT
                    session_id,
                    thread_id,
                    username,
                    file_hash,
                    visibility,
                    visibility_source,
                    tool_call_count,
                    activity_version,
                    narrative_version,
                    session_status,
                    session_summary,
                    objective_family,
                    objective_version,
                    session_origin,
                    origin_version,
                    token_version,
                    identity_version,
                    reviewed_artifact_path,
                    workspace_root,
                    worktree_root,
                    repo_root,
                    repo_name,
                    shared_path,
                    source,
                    source_path,
                    project,
                    file_size,
                    file_mtime,
                    structure_version,
                    EXISTS (
                        SELECT 1 FROM sync_copy_retries scr
                        WHERE scr.source_path = sessions.source_path
                    ) AS copy_retry_pending,
                    (
                        SELECT COUNT(*)
                        FROM session_paths sp
                        WHERE sp.session_id = sessions.session_id
                    ) AS path_count
                FROM sessions
                """
            )
        }
        gate = Gate(load_local_rules(home, conn), conn, repository_roots())
        control.gate = gate
        gate.aliases = {r["source_path"]: k for k, r in existing.items()}
        control.owned = {row["shared_path"] for row in existing.values()}
        control.taken = {path.casefold() for path in control.owned}
        if hashes:
            gate.listed = hidden.matcher(hashes)
            gate.hidden = hidden.hidden_sessions(conn, gate.listed)
        listed = set(gate.hidden)  # Marked sessions join these during the passes.
        _planned_bytes, _planned_files, preflight_source_hashes = (
            _preflight_shared_copy_volume(
                home=home,
                shared_dir=shared_dir,
                existing=existing,
                patterns=patterns,
                # A floor of nothing would let failing clones fill the disk.
                disk_guarded=limits.disk.enabled and limits.disk.min_free_bytes > 0,
                gate=gate,
            )
        )
        _clear_replaced_copies(conn, existing, _lexical_path(shared_dir))
        _clear_left_copies(existing, _lexical_path(shared_dir), control.owned, gate)
        processed_count = 0
        repo_metadata_cache: dict[str, dict[str, str | int | None]] = {}
        # Sessions whose native_* aggregates must be recomputed before this
        # sync finishes: everything (re)parsed plus previous owners of stolen
        # claims. Each is also queued durably (native_refresh_queue) in the
        # same transaction as the claim change that owes it, so a sync killed
        # before its refresh leaves exactly those sessions for the next run.
        affected_native: set[str] = set()
        # Search replacement commits in bounded batches during a full corpus
        # backfill. Persist the owed-refresh bit first so an interruption can
        # resume from durable per-session state on an otherwise unchanged
        # next sync.
        set_meta(conn, "search_refresh_pending", "1")
        conn.commit()
        state_dir = parse_state_dir(db_path)
        _secure_mkdir(state_dir)
        parse_slot = _ParseSlot()
        markers = _CopyMarkerCache(state_dir)

        def refresh_session_search(
            session_id: str, path: Path, scan: TranscriptScan
        ) -> None:
            try:
                # The archival copy holds exactly the scanned bytes, so the
                # index appends only what this sync added (see search.py).
                update_session_search_index(
                    conn,
                    session_id,
                    transcript_path=path,
                    scan=scan,
                    shared_dir=shared_dir,
                )
            except SearchTranscriptReadError as exc:
                # The parser already avoided committing partial session state.
                # Preserve the prior complete FTS revision and let the
                # end-of-sync resumable pass retry a managed/shared copy.
                if verbose:
                    print(f"  Search index deferred for {path}: {exc}", file=sys.stderr)

        def flush_if_needed() -> None:
            nonlocal processed_count
            processed_count += 1
            control.note_progress()
            if processed_count % 50 == 0:
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        def row_now(session_id: str):
            """A session's row, also one that this sync has just added."""
            if session_id not in existing:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    return None
                existing[session_id] = row
            return existing[session_id]

        def refresh_agent(key):
            if key.startswith("agent-"):
                existing[key] = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (key,)
                ).fetchone()

        def heed(session_id: str, path: Path, marker: str, state) -> None:
            size, mtime = state
            if heed_marker(
                conn,
                session_id,
                marker,
                source_path=str(path),
                size=size,
                mtime=mtime,
            ):
                existing[session_id] = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()

        def heed_unread() -> None:
            """Files that say nothing of where they belong aren't taken, but count."""
            for session_id, path, size in sorted(gate.marked):
                heed(session_id, Path(path), "marker", (size, 0.0))

        # What became of the text of each session that is left as it is stored.
        other_texts: dict[str, str] = {}

        def family_above(ids: set[str]) -> dict:
            """What the index knows of these sessions and of all above them."""
            found, todo = {}, list(ids)
            while todo:
                known = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?1 OR thread_id = ?1",
                    (todo.pop(),),
                )
                for row in known.fetchall():
                    if row["session_id"] not in found:
                        found[row["session_id"]] = row
                        parents = (row["parent_session_id"], row["parent_thread_id"])
                        todo += filter(None, parents)
            return found

        def check_lineage(row, path: Path, size: int) -> None:
            """The text may name other parents than the index knows."""
            if not gate.listed and not gate.rules.in_use:
                return
            own, above = transcript_lineage(row["source"], path, size)
            mine = conn.execute(
                "SELECT parent_session_id, parent_thread_id FROM sessions "
                "WHERE session_id = ?",
                (row["session_id"],),
            ).fetchone()
            before = {parent for parent in mine if parent}
            if not all(family_above({parent}) for parent in above - before):
                raise StorageSafetyError("its family isn't known")
            family = family_above(above | before)
            # The session itself is among the hidden ones too if it has a marker.
            ids = (own | above | before | family.keys()) - {row["session_id"]}
            if (
                (gate.listed and gate.listed(*own, *above, *before))
                or not gate.hidden.isdisjoint(ids)
                or gate.closed_rows(family.values())
            ):
                raise StorageSafetyError("its family isn't open")

        def loses_copy(row, path: Path, scan: TranscriptScan, info=None) -> bool:
            stored = row and row["shared_path"]
            if row and row["session_id"] != path.stem:
                old = Path(row["source_path"])
                if (
                    old != path
                    and old.exists()
                    and (not stored or _contains_copy(old, Path(stored)))
                ):
                    gate.refused.add(row["session_id"])
                    if isinstance(info, PrivateSessionMarker):
                        state = (scan.size, path.stat().st_mtime)
                        heed(row["session_id"], path, info.marker, state)
                    return True
            if stored and not _contains_copy(path, Path(stored), scan.size):
                key = row["session_id"]
                gate.refused.add(key)
                if marker := markers.marker(path):
                    heed(key, path, marker, markers.state(path))
                _revoke_kept_publication(conn, key)
                refresh_agent(key)
                if existing[key]["visibility_source"] == "marker":
                    gate.hidden.add(key)
                try:
                    kept = _keep_other_text(
                        *(conn, path, scan, Path(stored), shared_dir),
                        lambda: check_lineage(row, path, scan.size),
                    )
                    other_texts[key] = f"its other text is in {kept}" if kept else ""
                except StorageSafetyError as exc:
                    other_texts[key] = f"its other text isn't stored: {exc}"
                return True
            return False

        def run_claude_pass() -> None:
            nonlocal new_count, updated_count, skipped_count, affected_native
            # ── Claude Code sessions ───────────────────────────────────────────────
            claude_root = claude_projects_root(home)
            if claude_root.exists():
                claude_paths = transcripts_under(claude_root)
                # A file may have come since the rules were asked.
                gate.learn_copies(
                    (
                        path
                        for path in claude_paths
                        if not should_ignore(path, patterns)
                        and not _is_claude_workflow_journal(path)
                    ),
                    existing,
                )
                alternatives = {}
                canonical = _canonical_claude_copies(
                    [path for path in claude_paths if gate.may_count(path)],
                    patterns,
                    markers,
                    alternatives,
                )
                claude_paths.sort(key=lambda p: alternatives.get(p, (0, None))[0])
                for jsonl_path in claude_paths:
                    parse_slot.release()
                    if control.should_stop():
                        return
                    if should_ignore(jsonl_path, patterns):
                        skipped_count += 1
                        continue

                    session_id = gate.key(jsonl_path)
                    existing_row = row_now(session_id)
                    if _is_claude_workflow_journal(jsonl_path):
                        skipped_count += 1
                        continue
                    if canonical.get(jsonl_path.stem, jsonl_path) != jsonl_path:
                        # Another copy of this session id is the one synced.
                        skipped_count += 1
                        continue
                    needs_structure_backfill = _needs_structure_backfill(existing_row)

                    if _public_source_closed(
                        gate, jsonl_path, existing_row, preflight_source_hashes
                    ):
                        skipped_count += 1
                        continue
                    if (
                        existing_row
                        and not needs_structure_backfill
                        and gate.allows(jsonl_path, existing_row)
                        and _unchanged_on_disk(
                            existing_row,
                            jsonl_path,
                            shared_dir,
                            preflight_source=preflight_source_hashes.get(
                                str(jsonl_path)
                            ),
                        )
                    ):
                        if jsonl_path.stem in canonical:
                            look_for_marker(jsonl_path, session_id)
                        skipped_count += 1
                        continue
                    if not gate.allows(jsonl_path, existing_row):
                        skipped_count += 1
                        continue

                    try:
                        # One read hashes exactly the bytes present at open time
                        # (fstat size), plus the prefixes a resumed parse and a
                        # resumed search index must verify. Later appends make
                        # the stored size/mtime stale and are picked up next sync.
                        transcript = _scan_for_sync(
                            conn,
                            jsonl_path,
                            session_id,
                            resume=not needs_structure_backfill,
                        )
                        scan = transcript.scan
                        looks_open = gate.looks_open(
                            jsonl_path, scan.size, scan.sha256, existing_row
                        )
                        if looks_open and loses_copy(existing_row, jsonl_path, scan):
                            if other := alternatives.get(jsonl_path, (0, None))[1]:
                                gate.refused.discard(session_id)
                                canonical[jsonl_path.stem] = other
                            skipped_count += 1
                            continue
                    except OSError as exc:
                        if exc.errno == errno.ENOSPC:
                            raise
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        skipped_count += 1
                        continue

                    if not looks_open:
                        skipped_count += 1
                        continue
                    fhash = scan.sha256
                    file_stat = transcript.stat
                    if (
                        existing_row
                        and existing_row["file_hash"] == fhash
                        and not needs_structure_backfill
                    ):
                        try:
                            shared_path, storage_changed = _sync_shared_copy(
                                conn=conn,
                                src=jsonl_path,
                                shared_dir=shared_dir,
                                username=canonical_username,
                                source=existing_row["source"],
                                project=existing_row["project"]
                                or project_from_claude_path(jsonl_path),
                                filename=jsonl_path.name,
                                visibility=existing_row["visibility"],
                                expected_sha256=fhash,
                                expected_size=scan.size,
                                existing_shared_path=existing_row["shared_path"],
                            )
                        except OSError as exc:
                            _record_copy_retry(
                                conn,
                                source_path=jsonl_path,
                                session_id=session_id,
                                expected_sha256=fhash,
                                file_stat=file_stat,
                                error=exc,
                            )
                            conn.commit()
                            _report_rotation_skip(jsonl_path, exc, verbose)
                            skipped_count += 1
                            continue
                        _clear_copy_retry(conn, jsonl_path, session_id)
                        row_moved = (
                            existing_row["source_path"] != str(jsonl_path)
                            or existing_row["file_size"] != file_stat.st_size
                            or existing_row["file_mtime"] is None
                            or abs(existing_row["file_mtime"] - file_stat.st_mtime)
                            > 1e-6
                        )
                        if (
                            storage_changed
                            or row_moved
                            or shared_path != (existing_row["shared_path"] or "")
                        ):
                            conn.execute(
                                """
                                UPDATE sessions
                                SET shared_path = ?, source_path = ?, file_size = ?,
                                    file_mtime = ?, synced_at = ?
                                WHERE session_id = ?
                                """,
                                (
                                    shared_path,
                                    str(jsonl_path),
                                    file_stat.st_size,
                                    file_stat.st_mtime,
                                    now,
                                    session_id,
                                ),
                            )
                            refresh_agent(session_id)
                            flush_if_needed()
                            updated_count += 1
                        else:
                            skipped_count += 1
                        continue

                    try:
                        parsed = _parse_for_sync(
                            "claudecode", jsonl_path, transcript, state_dir, limits
                        )
                        parse_slot.hold(parsed)
                        info = parsed.info
                        if isinstance(info, PrivateSessionMarker):
                            key = session_id
                            if existing_row is None:
                                key = claude_session_id(jsonl_path, scan.size)
                            info = replace(info, session_id=key)
                        refused = info is None or gate.hides_lineage(info)
                        if not refused and info.session_id != session_id:
                            # The file's name isn't its session's id.
                            session_id = info.session_id
                            existing_row = row_now(session_id)
                            refused = not gate.allows(
                                jsonl_path, existing_row
                            ) or loses_copy(existing_row, jsonl_path, scan, info)
                    except OSError as exc:
                        if exc.errno == errno.ENOSPC:
                            raise
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        skipped_count += 1
                        continue
                    if refused:
                        skipped_count += 1
                        continue
                    if isinstance(info, PrivateSessionMarker):
                        gate.hidden.add(session_id)
                        _record_parse_checkpoint(
                            conn,
                            jsonl_path=jsonl_path,
                            session_id=session_id,
                            source="claudecode",
                            transcript=transcript,
                            parsed=parsed,
                            now=now,
                        )
                        state = (file_stat.st_size, file_stat.st_mtime)
                        heed(session_id, jsonl_path, info.marker, state)
                        if existing_row:
                            try:
                                copy = _tighten_private_marker(
                                    conn,
                                    existing_row=existing_row,
                                    jsonl_path=jsonl_path,
                                    shared_dir=shared_dir,
                                    marker=info,
                                    fhash=fhash,
                                    file_stat=file_stat,
                                    now=now,
                                )
                            except OSError as exc:
                                if exc.errno == errno.ENOSPC:
                                    raise
                                _report_rotation_skip(jsonl_path, exc, verbose)
                                skipped_count += 1
                                continue
                            refresh_session_search(session_id, copy, scan)
                            flush_if_needed()
                            updated_count += 1
                        else:
                            skipped_count += 1
                        continue

                    project = project_from_claude_path(jsonl_path)
                    workspace_root = _normalize_workspace_root(
                        info.workspace_root
                        or (info.project if info.project != "unknown" else None)
                    )
                    repo_metadata = _resolve_repo_metadata(
                        workspace_root, repo_metadata_cache
                    )
                    session_paths = _annotate_session_paths(
                        info.session_paths,
                        repo_root=repo_metadata["repo_root"],
                        worktree_root=repo_metadata["worktree_root"],
                        workspace_root=workspace_root,
                    )
                    activity = _derive_session_activity(info.tool_calls, session_paths)
                    narrative = _derive_session_narrative(
                        source="claudecode",
                        project=project,
                        repo_name=repo_metadata["repo_name"],
                        first_user_message=info.first_user_message,
                        error_count=info.error_count,
                        activity=activity,
                        session_paths=session_paths,
                    )
                    origin = derive_session_origin(
                        source="claudecode",
                        session_id=info.session_id,
                        first_user_message=info.first_user_message,
                        project=project,
                        workspace_root=workspace_root,
                        source_path=str(jsonl_path),
                    )
                    objective = derive_session_objective(
                        narrative["session_goal"],
                        info.first_user_message,
                        narrative["session_summary"],
                    )
                    visibility = resolve_session_visibility(
                        conn,
                        username=canonical_username,
                        source="claudecode",
                        default_visibility=default_visibility,
                        session_data={
                            "project": project,
                            "source_path": str(jsonl_path),
                            "first_user_message": info.first_user_message,
                            "model": info.model,
                            "machine": machine,
                            "username": canonical_username,
                        },
                    )
                    # The copy goes where the session's visibility says.
                    visibility = settled_visibility(conn, info.session_id, visibility)
                    try:
                        shared_path, _ = _sync_shared_copy(
                            conn=conn,
                            src=jsonl_path,
                            shared_dir=shared_dir,
                            username=canonical_username,
                            source="claudecode",
                            project=project,
                            filename=jsonl_path.name,
                            visibility=str(visibility["visibility"]),
                            expected_sha256=fhash,
                            expected_size=scan.size,
                            existing_shared_path=existing_row["shared_path"]
                            if existing_row
                            else None,
                        )
                    except OSError as exc:
                        _record_copy_retry(
                            conn,
                            source_path=jsonl_path,
                            session_id=info.session_id,
                            expected_sha256=fhash,
                            file_stat=file_stat,
                            error=exc,
                        )
                        conn.commit()
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        skipped_count += 1
                        continue
                    _clear_copy_retry(conn, jsonl_path, info.session_id)

                    upsert_session(
                        conn,
                        {
                            "session_id": info.session_id,
                            "source": "claudecode",
                            "username": canonical_username,
                            "machine": machine,
                            "project": project,
                            "workspace_root": workspace_root,
                            "worktree_root": repo_metadata["worktree_root"],
                            "repo_root": repo_metadata["repo_root"],
                            "repo_name": repo_metadata["repo_name"],
                            "git_branch": repo_metadata["git_branch"],
                            "git_commit": repo_metadata["git_commit"],
                            "git_dirty": repo_metadata["git_dirty"],
                            "source_path": str(jsonl_path),
                            "shared_path": shared_path,
                            "first_timestamp": info.first_timestamp,
                            "last_timestamp": info.last_timestamp,
                            "duration_seconds": _compute_duration(
                                info.first_timestamp, info.last_timestamp
                            ),
                            "user_message_count": info.user_message_count,
                            "assistant_message_count": info.assistant_message_count,
                            "tool_call_count": info.tool_call_count,
                            "error_count": info.error_count,
                            "total_input_tokens": info.total_input_tokens,
                            "total_output_tokens": info.total_output_tokens,
                            "fresh_input_tokens": info.fresh_input_tokens,
                            "cached_input_tokens": info.cached_input_tokens,
                            "cache_creation_input_tokens": info.cache_creation_input_tokens,
                            "cache_creation_5m_input_tokens": info.cache_creation_5m_input_tokens,
                            "cache_creation_1h_input_tokens": info.cache_creation_1h_input_tokens,
                            "cache_creation_unknown_input_tokens": info.cache_creation_unknown_input_tokens,
                            "reasoning_output_tokens": info.reasoning_output_tokens,
                            "token_version": SESSION_TOKEN_VERSION,
                            "identity_version": SESSION_IDENTITY_VERSION,
                            "first_user_message": info.first_user_message,
                            "parent_session_id": info.parent_session_id,
                            "thread_id": info.thread_id,
                            "parent_thread_id": info.parent_thread_id,
                            "spawn_depth": info.spawn_depth,
                            "visibility": visibility["visibility"],
                            "visibility_source": visibility["visibility_source"],
                            "visibility_rule_id": visibility["visibility_rule_id"],
                            "visibility_reason": visibility["visibility_reason"],
                            "is_private": 1
                            if visibility["visibility"] == "private"
                            else 0,
                            "file_hash": fhash,
                            "file_size": file_stat.st_size,
                            "file_mtime": file_stat.st_mtime,
                            "synced_at": now,
                            "model": info.model,
                            **activity,
                            **narrative,
                            **objective,
                            **origin,
                        },
                    )
                    insert_tool_calls(conn, info.session_id, info.tool_calls)
                    insert_session_paths(conn, info.session_id, session_paths)
                    insert_session_daily_usage(conn, info.session_id, info.daily_usage)
                    owed_native = {info.session_id} | apply_message_claims(
                        conn, info.session_id, info.message_usage
                    )
                    queue_native_refresh(conn, owed_native)
                    affected_native |= owed_native
                    _record_parse_checkpoint(
                        conn,
                        jsonl_path=jsonl_path,
                        session_id=info.session_id,
                        source="claudecode",
                        transcript=transcript,
                        parsed=parsed,
                        now=now,
                    )
                    _stamp_structure(conn, info.session_id)
                    refresh_agent(info.session_id)
                    refresh_session_search(info.session_id, Path(shared_path), scan)
                    flush_if_needed()

                    action = "Updated" if existing_row else "Added"
                    if existing_row:
                        updated_count += 1
                    else:
                        new_count += 1

                    if verbose:
                        print(f"  {action}: {session_id[:12]}… ({project})")
            parse_slot.release()

        def look_for_marker(path: Path, session_id: str) -> None:
            """Let a file that isn't the one that counts still say it's private."""
            row = existing.get(session_id)
            try:
                if not gate.allows(path, row) or not (
                    markers.knows(path)
                    or gate.looks_open(path, path.stat().st_size, row=row)
                ):
                    return
                if marker := markers.marker(path):
                    heed(session_id, path, marker, markers.state(path))
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise
                _report_rotation_skip(path, exc, verbose)

        def run_codex_pass() -> None:
            nonlocal new_count, updated_count, skipped_count, affected_native
            # ── Codex sessions ─────────────────────────────────────────────────────
            seen_codex_stems: set[str] = set()
            threads = (r["thread_id"] for r in existing.values())
            parents = dict.fromkeys(threads) if gate.listed else {}
            deferred = []
            roots = codex_session_roots(home)
            came: set[Path] = set()
            by_stem: dict[str, list[Path]] = {}
            for codex_root in (*roots, None):
                paths = transcripts_under(codex_root) if codex_root else deferred
                if codex_root:
                    # As above. A file under another root closes its session too,
                    # and one may have come there while the last root was read.
                    again = roots if gate.rules.in_use or not came else ()
                    others = (transcripts_under(r) for r in again if r != codex_root)
                    new = set(chain(paths, *others)) - came
                    came |= new
                    new = sorted(p for p in new if not should_ignore(p, patterns))
                    for path in new:
                        by_stem.setdefault(path.stem, []).append(path)
                    # Even with nothing new: a link may lead elsewhere by now.
                    gate.learn_copies(chain(*by_stem.values()), existing)
                    # Every file of a session has its say before anything is copied.
                    for session_id in dict.fromkeys(path.stem for path in new):
                        copies = by_stem[session_id]
                        for path in copies if len(copies) > 1 else ():
                            if control.should_stop():
                                return
                            look_for_marker(path, session_id)
                for jsonl_path in paths:
                    parse_slot.release()
                    if control.should_stop():
                        return
                    if should_ignore(jsonl_path, patterns):
                        skipped_count += 1
                        continue

                    session_id = jsonl_path.stem  # full filename stem as unique ID
                    if codex_root and session_id in seen_codex_stems:
                        look_for_marker(jsonl_path, session_id)
                        skipped_count += 1
                        continue
                    seen_codex_stems.add(session_id)
                    gate.refused.discard(session_id)
                    existing_row = row_now(session_id)
                    needs_structure_backfill = _needs_structure_backfill(existing_row)

                    if _public_source_closed(
                        gate, jsonl_path, existing_row, preflight_source_hashes
                    ):
                        if str(jsonl_path) not in gate.closed_files:
                            # It couldn't be read, so the next file has its turn.
                            seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue
                    if (
                        existing_row
                        and not needs_structure_backfill
                        and gate.allows(jsonl_path, existing_row)
                        and _unchanged_on_disk(
                            existing_row,
                            jsonl_path,
                            shared_dir,
                            preflight_source=preflight_source_hashes.get(
                                str(jsonl_path)
                            ),
                        )
                    ):
                        skipped_count += 1
                        continue
                    if not gate.allows(jsonl_path, existing_row):
                        if gate.steps_aside(jsonl_path):
                            seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue

                    try:
                        # One consistent scan — see the Claude loop.
                        transcript = _scan_for_sync(
                            conn,
                            jsonl_path,
                            session_id,
                            resume=not needs_structure_backfill,
                        )
                        scan = transcript.scan
                        looks_open = gate.looks_open(
                            jsonl_path, scan.size, scan.sha256, existing_row
                        )
                        if looks_open and loses_copy(existing_row, jsonl_path, scan):
                            if not markers.marker(jsonl_path):
                                seen_codex_stems.discard(session_id)
                            skipped_count += 1
                            continue
                    except OSError as exc:
                        if exc.errno == errno.ENOSPC:
                            raise
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue

                    if not looks_open:
                        if gate.steps_aside(jsonl_path):
                            seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue
                    fhash = scan.sha256
                    file_stat = transcript.stat
                    if (
                        existing_row
                        and existing_row["file_hash"] == fhash
                        and not needs_structure_backfill
                    ):
                        try:
                            shared_path, storage_changed = _sync_shared_copy(
                                conn=conn,
                                src=jsonl_path,
                                shared_dir=shared_dir,
                                username=canonical_username,
                                source=existing_row["source"],
                                project=existing_row["project"] or "unknown",
                                filename=jsonl_path.name,
                                visibility=existing_row["visibility"],
                                expected_sha256=fhash,
                                expected_size=scan.size,
                                existing_shared_path=existing_row["shared_path"],
                            )
                        except OSError as exc:
                            _record_copy_retry(
                                conn,
                                source_path=jsonl_path,
                                session_id=session_id,
                                expected_sha256=fhash,
                                file_stat=file_stat,
                                error=exc,
                            )
                            conn.commit()
                            _report_rotation_skip(jsonl_path, exc, verbose)
                            seen_codex_stems.discard(session_id)
                            skipped_count += 1
                            continue
                        _clear_copy_retry(conn, jsonl_path, session_id)
                        row_moved = (
                            existing_row["source_path"] != str(jsonl_path)
                            or existing_row["file_size"] != file_stat.st_size
                            or existing_row["file_mtime"] is None
                            or abs(existing_row["file_mtime"] - file_stat.st_mtime)
                            > 1e-6
                        )
                        if (
                            storage_changed
                            or row_moved
                            or shared_path != (existing_row["shared_path"] or "")
                        ):
                            conn.execute(
                                """
                                UPDATE sessions
                                SET shared_path = ?, source_path = ?, file_size = ?,
                                    file_mtime = ?, synced_at = ?
                                WHERE session_id = ?
                                """,
                                (
                                    shared_path,
                                    str(jsonl_path),
                                    file_stat.st_size,
                                    file_stat.st_mtime,
                                    now,
                                    session_id,
                                ),
                            )
                            flush_if_needed()
                            updated_count += 1
                        else:
                            skipped_count += 1
                        continue

                    try:
                        parsed = _parse_for_sync(
                            "codex", jsonl_path, transcript, state_dir, limits
                        )
                    except OSError as exc:
                        if exc.errno == errno.ENOSPC:
                            raise
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue
                    parse_slot.hold(parsed)
                    info = parsed.info
                    if info is None:
                        # _load_jsonl deliberately contains read errors and returns
                        # no records. If Codex archived the rollout between hashing
                        # and parsing, let the later archived-root pass retry the
                        # same stem instead of treating the vanished live path as
                        # the winning copy for this run.
                        if not jsonl_path.exists():
                            seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue
                    if isinstance(info, PrivateSessionMarker):
                        _record_parse_checkpoint(
                            conn,
                            jsonl_path=jsonl_path,
                            session_id=session_id,
                            source="codex",
                            transcript=transcript,
                            parsed=parsed,
                            now=now,
                        )
                        state = (file_stat.st_size, file_stat.st_mtime)
                        heed(session_id, jsonl_path, info.marker, state)
                        if existing_row:
                            try:
                                copy = _tighten_private_marker(
                                    conn,
                                    existing_row=existing_row,
                                    jsonl_path=jsonl_path,
                                    shared_dir=shared_dir,
                                    marker=info,
                                    fhash=fhash,
                                    file_stat=file_stat,
                                    now=now,
                                )
                            except OSError as exc:
                                if exc.errno == errno.ENOSPC:
                                    raise
                                _report_rotation_skip(jsonl_path, exc, verbose)
                                seen_codex_stems.discard(session_id)
                                skipped_count += 1
                                continue
                            refresh_session_search(session_id, copy, scan)
                            flush_if_needed()
                            updated_count += 1
                        else:
                            skipped_count += 1
                        continue

                    if gate.hides_lineage(info):
                        skipped_count += 1
                        continue
                    if gate.listed and not existing_row:
                        parent = parents[info.thread_id] = info.parent_thread_id
                        trail = set()
                        while parent and parent in parents and parent not in trail:
                            trail.add(parent)
                            parent = parents[parent]
                        if parent in gate.hidden:
                            skipped_count += 1
                            continue
                        if codex_root and parent and parent not in trail:
                            deferred.append(jsonl_path)
                            continue
                    # Use leaf of cwd as project name
                    project = (
                        Path(info.project).name
                        if info.project != "unknown"
                        else "unknown"
                    )
                    workspace_root = _normalize_workspace_root(
                        info.workspace_root
                        or (info.project if info.project != "unknown" else None)
                    )
                    repo_metadata = _resolve_repo_metadata(
                        workspace_root, repo_metadata_cache
                    )
                    session_paths = _annotate_session_paths(
                        info.session_paths,
                        repo_root=repo_metadata["repo_root"],
                        worktree_root=repo_metadata["worktree_root"],
                        workspace_root=workspace_root,
                    )
                    activity = _derive_session_activity(info.tool_calls, session_paths)
                    narrative = _derive_session_narrative(
                        source="codex",
                        project=project,
                        repo_name=repo_metadata["repo_name"],
                        first_user_message=info.first_user_message,
                        error_count=info.error_count,
                        activity=activity,
                        session_paths=session_paths,
                    )
                    origin = derive_session_origin(
                        source="codex",
                        session_id=session_id,
                        first_user_message=info.first_user_message,
                        project=project,
                        workspace_root=workspace_root,
                        source_path=str(jsonl_path),
                    )
                    objective = derive_session_objective(
                        narrative["session_goal"],
                        info.first_user_message,
                        narrative["session_summary"],
                    )
                    visibility = resolve_session_visibility(
                        conn,
                        username=canonical_username,
                        source="codex",
                        default_visibility=default_visibility,
                        session_data={
                            "project": project,
                            "source_path": str(jsonl_path),
                            "first_user_message": info.first_user_message,
                            "model": info.model,
                            "machine": machine,
                            "username": canonical_username,
                        },
                    )
                    # The copy goes where the session's visibility says.
                    visibility = settled_visibility(conn, session_id, visibility)
                    try:
                        shared_path, _ = _sync_shared_copy(
                            conn=conn,
                            src=jsonl_path,
                            shared_dir=shared_dir,
                            username=canonical_username,
                            source="codex",
                            project=project,
                            filename=jsonl_path.name,
                            visibility=str(visibility["visibility"]),
                            expected_sha256=fhash,
                            expected_size=scan.size,
                            existing_shared_path=existing_row["shared_path"]
                            if existing_row
                            else None,
                        )
                    except OSError as exc:
                        _record_copy_retry(
                            conn,
                            source_path=jsonl_path,
                            session_id=session_id,
                            expected_sha256=fhash,
                            file_stat=file_stat,
                            error=exc,
                        )
                        conn.commit()
                        _report_rotation_skip(jsonl_path, exc, verbose)
                        seen_codex_stems.discard(session_id)
                        skipped_count += 1
                        continue
                    _clear_copy_retry(conn, jsonl_path, session_id)

                    # Use file_stem as session_id (unique per file)
                    upsert_session(
                        conn,
                        {
                            "session_id": session_id,
                            "source": "codex",
                            "username": canonical_username,
                            "machine": machine,
                            "project": project,
                            "workspace_root": workspace_root,
                            "worktree_root": repo_metadata["worktree_root"],
                            "repo_root": repo_metadata["repo_root"],
                            "repo_name": repo_metadata["repo_name"],
                            "git_branch": repo_metadata["git_branch"],
                            "git_commit": repo_metadata["git_commit"],
                            "git_dirty": repo_metadata["git_dirty"],
                            "source_path": str(jsonl_path),
                            "shared_path": shared_path,
                            "first_timestamp": info.first_timestamp,
                            "last_timestamp": info.last_timestamp,
                            "duration_seconds": None,
                            "user_message_count": info.user_message_count,
                            "assistant_message_count": info.assistant_message_count,
                            "tool_call_count": info.tool_call_count,
                            "error_count": info.error_count,
                            "total_input_tokens": info.total_input_tokens,
                            "total_output_tokens": info.total_output_tokens,
                            "fresh_input_tokens": info.fresh_input_tokens,
                            "cached_input_tokens": info.cached_input_tokens,
                            "cache_creation_input_tokens": info.cache_creation_input_tokens,
                            "cache_creation_5m_input_tokens": info.cache_creation_5m_input_tokens,
                            "cache_creation_1h_input_tokens": info.cache_creation_1h_input_tokens,
                            "cache_creation_unknown_input_tokens": info.cache_creation_unknown_input_tokens,
                            "reasoning_output_tokens": info.reasoning_output_tokens,
                            "token_version": SESSION_TOKEN_VERSION,
                            "identity_version": SESSION_IDENTITY_VERSION,
                            "first_user_message": info.first_user_message,
                            # Codex metadata carries a raw thread UUID here; the exact
                            # rollout-key parent is resolved after the complete scan.
                            "parent_session_id": None,
                            "thread_id": info.thread_id,
                            "parent_thread_id": info.parent_thread_id,
                            "spawn_depth": info.spawn_depth,
                            "visibility": visibility["visibility"],
                            "visibility_source": visibility["visibility_source"],
                            "visibility_rule_id": visibility["visibility_rule_id"],
                            "visibility_reason": visibility["visibility_reason"],
                            "is_private": 1
                            if visibility["visibility"] == "private"
                            else 0,
                            "file_hash": fhash,
                            "file_size": file_stat.st_size,
                            "file_mtime": file_stat.st_mtime,
                            "synced_at": now,
                            "model": info.model,
                            **activity,
                            **narrative,
                            **objective,
                            **origin,
                        },
                    )
                    insert_tool_calls(conn, session_id, info.tool_calls)
                    insert_session_paths(conn, session_id, session_paths)
                    insert_session_daily_usage(conn, session_id, info.daily_usage)
                    queue_native_refresh(conn, [session_id])
                    affected_native.add(session_id)
                    _record_parse_checkpoint(
                        conn,
                        jsonl_path=jsonl_path,
                        session_id=session_id,
                        source="codex",
                        transcript=transcript,
                        parsed=parsed,
                        now=now,
                    )
                    _stamp_structure(conn, session_id)
                    refresh_session_search(session_id, Path(shared_path), scan)
                    flush_if_needed()

                    action = "Updated" if session_id in existing else "Added"
                    if existing_row:
                        updated_count += 1
                    else:
                        new_count += 1

                    if verbose:
                        short = session_id[-20:] if len(session_id) > 20 else session_id
                        print(f"  {action}: …{short} ({project})")
            parse_slot.release()

        # Each pass stops at a session boundary when the budget, the disk
        # guard or SIGTERM says so. Sessions it finished are committed and
        # unchanged next time, so the next run moves past them; after a pass
        # is cut short, the next run starts with the other pass so neither
        # source can starve the other while a backlog drains.
        passes = {"claudecode": run_claude_pass, "codex": run_codex_pass}
        order = ["claudecode", "codex"]
        if get_meta(conn, "sync_first_pass") == "codex":
            order.reverse()
        interrupted_pass = None
        heed_unread()
        try:
            for pass_name in order:
                passes[pass_name]()
                if control.stop_reason is not None:
                    interrupted_pass = pass_name
                    break
        except _CopyDeferred:
            interrupted_pass = pass_name
        finally:
            parse_slot.release()
        heed_unread()
        looked_at = {session_id for session_id, _path, _size in gate.marked}
        _move_private_copies(conn, _lexical_path(shared_dir), gate, looked_at)
        markers.save(complete=interrupted_pass is None)
        next_first = "codex" if interrupted_pass == "claudecode" else "claudecode"
        if (get_meta(conn, "sync_first_pass") or "claudecode") != next_first:
            set_meta(conn, "sync_first_pass", next_first)

        gate.hidden = listed
        backfilled, backfill_affected = _backfill_tokens_from_shared(
            conn, verbose=verbose, control=control, gate=gate
        )
        updated_count += backfilled
        affected_native |= backfill_affected
        queue_native_refresh(conn, backfill_affected)

        _resolve_canonical_parents(conn)
        # This run's own refreshes are proportional to the work it did, so
        # they always run: stats read right after a partial sync are current
        # for every session it touched.
        refresh_native_usage(conn, affected_native)

        # Run committing batches only after all ordinary sync work and this
        # run's native refresh have succeeded. This preserves the existing
        # promise that a late sync failure rolls back uncommitted
        # visibility/storage transitions instead of letting a backfill commit
        # them early. Refreshes owed by earlier, interrupted runs drain here
        # within the budget.
        native_backlog = drain_native_refresh(
            conn, deadline=control.deadline, should_stop=control.stop_requested
        )
        search_backfill = backfill_search_index(
            conn,
            shared_dir=shared_dir,
            verbose=verbose,
            deadline=control.deadline,
            should_stop=control.stop_requested,
            gate=gate,
        )
        if gate.closed_files:
            print(
                f"Local rules kept {len(gate.closed_files)} transcript(s) closed.",
                file=sys.stderr,
            )
        if search_backfill.closed:
            print(
                f"Search index: {search_backfill.closed} session(s) left unread, as "
                "the local rules keep their files closed.",
                file=sys.stderr,
            )
        if search_backfill.indexed or search_backfill.missing or search_backfill.errors:
            gib = search_backfill.indexed_bytes / (1024**3)
            print(
                "Search index: "
                f"{search_backfill.indexed} session(s), {gib:.2f} GiB scanned "
                f"in {search_backfill.elapsed_seconds:.1f}s; "
                f"{search_backfill.missing} missing, {search_backfill.errors} error(s).",
                file=sys.stderr,
            )
        if search_backfill.unconfirmed:
            print(
                f"Search index: {search_backfill.unconfirmed} session(s) have a file "
                "here that search has not confirmed yet; later syncs go on.",
                file=sys.stderr,
            )
        if (
            search_backfill.missing
            or search_backfill.errors
            or search_backfill.deferred
            or search_backfill.unconfirmed != 0
        ):
            set_meta(conn, "search_refresh_pending", "1")
        else:
            set_meta(conn, "search_index_version", str(SEARCH_INDEX_VERSION))
            set_meta(conn, "search_refresh_pending", "0")
        set_meta(
            conn,
            "search_backfill_last_elapsed_seconds",
            f"{search_backfill.elapsed_seconds:.6f}",
        )
        set_meta(conn, "search_backfill_last_sessions", str(search_backfill.indexed))
        set_meta(conn, "search_backfill_last_bytes", str(search_backfill.indexed_bytes))
        conn.commit()
        _collect_parse_states(conn, state_dir, control.limits)

    if gate.refused:
        print(
            f"Kept stored data for {len(gate.refused)} session(s) with shorter or different transcripts.",
            file=sys.stderr,
        )
        if verbose:
            _name_kept_sessions(gate, existing, other_texts)
    stop_reason = control.stop_reason
    if stop_reason is None and (native_backlog or search_backfill.deferred):
        stop_reason = "wall-clock budget exhausted during end-of-run passes"
    if stop_reason is not None:
        deferred = []
        if native_backlog:
            deferred.append(f"{native_backlog} native refresh(es)")
        if search_backfill.deferred:
            deferred.append(f"{search_backfill.deferred} search index session(s)")
        suffix = f"; deferred {', '.join(deferred)}" if deferred else ""
        print(
            f"Stopped early: {stop_reason}{suffix}. "
            "Finished sessions are committed; the next sync resumes.",
            file=sys.stderr,
        )
        return SyncPartial(new_count, updated_count, skipped_count, stop_reason)
    return SyncResult(new_count, updated_count, skipped_count)
