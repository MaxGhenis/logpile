"""``logpile archive``: the encrypted cloud archive's commands.

Output is counts and reasons only, never a session's name, path or text.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import click

from .archive_policy import (
    PolicyError,
    index_stamp,
    load_rules,
    open_index,
    select,
)

STATE = Path.home() / ".logpile-archive"
TRIAL = 25
# What makes a check fail.
BAD = (
    "missing",
    "wrong size",
    "downloaded and different",
    "catalog parts missing",
    "catalog parts damaged",
    "catalog parts unknown here",
    "catalog gaps",
    "not in the stored catalog yet",
)


def _bad(counts) -> bool:
    return any(counts[reason] for reason in BAD)


RECOVERY_NOTE = b"""Encrypted archive of agent sessions, made by Logpile.

To recover on a new computer you need this bucket and the ten words.

With Logpile: install it with age (1.3 or later) and zstd, then run

    logpile archive rebuild
    logpile archive restore SESSION_ID

Without Logpile: make a new, empty folder. Put the .age file from recovery/ and
one object in it, open Terminal there, then run

    set -o pipefail
    age -d -i KEYFILE.age OBJECT | zstd -d --long=27 | tar -xkpf -

It must ask for the ten words. If it does not, stop: that is not your key file.
Objects under catalog/ open the same way. They list which session each object
under sessions/ holds. The last file in each session lists the SHA-256 of every
other file.

If the ten words are lost, nobody can open this archive.
"""


def _fail(error: Exception) -> None:
    click.echo(f"Stopped: {error}", err=True)
    raise SystemExit(1)


def _state() -> Path:
    STATE.mkdir(mode=0o700, exist_ok=True)
    return STATE


def _store():
    from .archive import S3Store
    from .backup import r2_config_from_env

    try:
        return S3Store(r2_config_from_env())
    except ValueError as exc:
        _fail(exc)


def _own_key(folder: Path, recipient: str | None) -> Path:
    """This machine's sealed key file, which is named after the key it holds."""

    from .archive import ArchiveError, key_file_name

    path = folder / key_file_name(recipient or "")
    if not recipient or not path.exists():
        raise ArchiveError("This machine has no key file. Run 'archive rebuild'.")
    return path


def _owner_only() -> None:
    """Keep the private key away from agents and out of their transcripts."""

    if os.environ.get("CLAUDECODE") or os.environ.get("CODEX_SANDBOX"):
        _fail(RuntimeError("only the owner runs this, in the Terminal app."))
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        _fail(RuntimeError("this needs a real terminal."))


def _choose(policy: Path, db: Path):
    """Read the lists and the index; confirm the index stood still meanwhile."""

    rules = load_rules(policy)
    before = index_stamp(db)
    conn = open_index(db)
    try:
        chosen = select(conn, rules)
    finally:
        conn.close()
    if index_stamp(db) != before:
        raise PolicyError("The index changed while it was read. Try again.")
    return chosen


def _show(counts: Counter) -> None:
    for name in ("allow", "excluded", "unsure"):
        label = {"allow": "may go up", "excluded": "excluded", "unsure": "unsure"}[name]
        click.echo(
            f"{label}: {counts[f'{name}_sessions']} sessions, "
            f"{counts[f'{name}_bytes'] / 1e9:.1f} GB before compression"
        )


def _database(value: str | None) -> Path:
    from .cli import DEFAULT_DB

    return Path(value) if value else DEFAULT_DB


_policy = click.option(
    "--policy", type=click.Path(path_type=Path), default=STATE / "policy.json"
)
_db = click.option("--db", default=None, help="Logpile's index.")
_key = click.option(
    "--key",
    type=click.Path(path_type=Path, exists=True),
    default=None,
    help="The key file (default: the one init made).",
)


@click.group(name="archive")
def archive_group():
    """Encrypted archive of whole sessions in private cloud storage."""


@archive_group.command("init")
def archive_init():
    """Make the archive's key. The owner runs this, in the Terminal app."""

    _owner_only()
    from .archive import (
        ArchiveError,
        Catalog,
        check_owner_key,
        key_file_name,
        load_identity,
        make_owner_key,
    )

    folder = _state()
    key = folder / "new-key.age"
    try:
        catalog = Catalog(folder / "catalog.db")
        if catalog.setting("checked_recipient"):
            raise ArchiveError("This archive already has its key; nothing changed.")
        if key.exists():
            # An earlier try stopped before both copies of its words were tested,
            # so nothing was ever encrypted to that key.
            key.rename(folder / f"unused-{time.time_ns()}.age")
        click.echo(
            "At 'Enter passphrase', press Return and type nothing. Ten words appear.\n"
            "Write them on paper AND save them in your password manager."
        )
        recipient = make_owner_key(key)
        for source in ("the paper", "your password manager"):
            for tries_left in (2, 1, 0):
                click.echo(f"Now enter the ten words from {source}:")
                try:
                    check_owner_key(recipient, load_identity(key))
                    break
                except ArchiveError:
                    if not tries_left:
                        raise
                    click.echo("Those words did not open the key. Try again.")
        if not click.confirm("Did age make those words (not you)?"):
            raise ArchiveError("Run init again; the words must be age's own.")
        key.rename(folder / key_file_name(recipient))
        catalog.set("checked_recipient", recipient)
        catalog.close()
    except ArchiveError as exc:
        _fail(exc)
    click.echo("Both copies of the words work. Press Cmd-K to clear this window.")


@archive_group.command("plan")
@_policy
@_db
def archive_plan(policy, db):
    """Count what may go up and what is left out. Contacts nothing."""

    try:
        chosen = _choose(policy, _database(db))
    except (PolicyError, sqlite3.Error) as exc:
        _fail(exc if isinstance(exc, PolicyError) else RuntimeError("index unreadable"))
    _show(chosen.counts)
    click.echo(f"{len(chosen.allowed)} archive objects")


@archive_group.command("push")
@_policy
@_db
@click.option("--limit", type=click.IntRange(min=1), help="Upload at most N sessions.")
@click.option("--settle-days", type=click.FloatRange(min=1), default=14.0)
def archive_push(policy, db, limit, settle_days):
    """Upload settled sessions, then download and compare each one."""

    from .archive import (
        ArchiveError,
        Catalog,
        check_ready,
        push,
        single_run,
        store_recovery,
    )

    folder = _state()
    try:
        with single_run(folder):
            chosen = _choose(policy, _database(db))
            _show(chosen.counts)
            catalog = Catalog(folder / "catalog.db")
            recipient = catalog.setting("checked_recipient")
            if not recipient:
                raise ArchiveError("The owner has not run 'archive init' yet.")
            sealed_key = _own_key(folder, recipient).read_bytes()
            store = _store()
            check_ready(store, catalog, recipient)
            on_trial = not catalog.setting("opened")
            if on_trial:
                # Nothing shows the owner can open real objects until one was.
                left = max(0, TRIAL - catalog.archived())
                limit = min(left if limit is None else limit, left)
            store_recovery(store, recipient, sealed_key, RECOVERY_NOTE)
            result = push(
                store,
                catalog,
                chosen,
                recipient,
                settle_days=settle_days,
                limit=limit,
                still_allowed=lambda: load_rules(policy).digest == chosen.rules.digest,
                say=click.echo,
            )
            number, sha256 = catalog.chain()
            if on_trial and not left and not result.unlisted:
                # The push above still stored what an earlier one left unlisted.
                raise ArchiveError("The owner must first run 'archive verify --open'.")
    except (ArchiveError, PolicyError) as exc:
        _fail(exc)
    for reason, count in sorted(result.counts.items()):
        click.echo(f"{reason}: {count}")
    click.echo(f"HEAD {number} {sha256[:16]}")
    if result.stopped:
        click.echo(f"Stopped early: {result.stopped}")
    if (
        result.counts["failed"]
        or result.counts["changed or unreadable"]
        or result.unlisted
        or (result.stopped and result.stopped != "limit reached")
    ):
        raise SystemExit(1)


@archive_group.command("verify")
@click.option("--sample", type=click.IntRange(min=0), default=50, show_default=True)
@click.option("--all", "everything", is_flag=True, help="Download every object.")
@click.option("--open", "with_key", is_flag=True, help="Owner: also open each one.")
def archive_verify(sample, everything, with_key):
    """Compare the bucket with the catalog. Needs no key unless --open."""

    from .archive import ArchiveError, Catalog, load_identity, single_run, verify

    folder = _state()
    if with_key:
        _owner_only()
    try:
        with single_run(folder):
            catalog = Catalog(folder / "catalog.db")
            identity = None
            if with_key:
                own = _own_key(folder, catalog.setting("checked_recipient"))
                identity = load_identity(own)
            counts = verify(_store(), catalog, None if everything else sample, identity)
            enough = max(1, min(TRIAL, catalog.archived()))
            if counts["opened and equal"] >= enough and not _bad(counts):
                catalog.set("opened", "yes")
    except ArchiveError as exc:
        _fail(exc)
    for reason, count in sorted(counts.items()):
        if count:
            click.echo(f"{reason}: {count}")
    if not everything:
        click.echo(f"Downloaded a random sample of up to {sample}, not everything.")
    if counts["catalog parts unknown here"]:
        click.echo("This machine's catalog is behind. Run 'archive rebuild'.")
    if _bad(counts):
        raise SystemExit(1)


@archive_group.command("restore")
@click.argument("session_id")
@click.option("--to", "dest", type=click.Path(path_type=Path), help="Another folder.")
@click.option("--version", type=click.IntRange(min=1), default=1, help="1 is newest.")
@_key
def archive_restore(session_id, dest, version, key):
    """Bring one session back exactly as it was. Never replaces a file."""

    _owner_only()
    from .archive import ArchiveError, Catalog, load_identity, restore_session

    folder = _state()
    try:
        catalog = Catalog(folder / "catalog.db")
        path = restore_session(
            _store(),
            catalog,
            session_id,
            load_identity(
                key or _own_key(folder, catalog.setting("checked_recipient"))
            ),
            dest=dest,
            version=version,
        )
    except ArchiveError as exc:
        _fail(exc)
    if (versions := len(catalog.find(session_id))) > 1:
        click.echo(f"Version {version} of {versions}; --version picks another.")
    click.echo(f"Restored and checked: {path}")
    if ".claude/projects/" in str(path):
        click.echo(
            f"To reopen it, go to its project folder and run: claude --resume {session_id}"
        )
        click.echo(
            "Claude Code may tidy old sessions away again; the archive keeps it."
        )


@archive_group.command("rebuild")
@click.option("--head", help="The HEAD line push printed, to rule out an older copy.")
@_key
def archive_rebuild(head, key):
    """On a new machine: learn what the archive holds."""

    _owner_only()
    from .archive import (
        RECOVERY_PREFIX,
        ArchiveError,
        Catalog,
        check_owner_key,
        key_file_name,
        load_identity,
        rebuild_catalog,
        recipient_of,
        single_run,
    )

    folder, store = _state(), _store()
    try:
        with single_run(folder):
            catalog = Catalog(folder / "catalog.db")
            source = key
            if source is None and (known := catalog.setting("checked_recipient")):
                source = _own_key(folder, known)
            if source is None:
                source = folder / "from-bucket.age"
                names = [
                    n for n, _ in store.sizes(RECOVERY_PREFIX) if n.endswith(".age")
                ]
                if len(names) != 1:
                    raise ArchiveError(
                        f"The archive has {len(names)} key files. Download yours; use --key."
                    )
                source.write_bytes(b"".join(store.get(names[0])))
                source.chmod(0o600)
            identity = load_identity(source)
            recipient = recipient_of(identity)
            check_owner_key(recipient, identity)
            found = rebuild_catalog(store, catalog, identity, head)
            # Install the file that was just tested, under its own key's name.
            sealed, own = source.read_bytes(), folder / key_file_name(recipient)
            if own.exists() and own.read_bytes() != sealed:
                own.rename(folder / f"earlier-{time.time_ns()}.age")
            if not own.exists():
                own.write_bytes(sealed)
                own.chmod(0o600)
            catalog.set("checked_recipient", recipient)
    except ArchiveError as exc:
        _fail(exc)
    number, _, sha256 = found.head.partition(" ")
    click.echo(f"{found.sessions} archived objects known. HEAD {number} {sha256[:16]}")
    if found.set_aside:
        click.echo(f"{found.set_aside} catalog parts could not be read; set aside.")
    if found.other_version:
        click.echo(
            f"{found.other_version} of them are from another version of Logpile."
        )
    if found.missing:
        click.echo(f"{found.missing} of those objects are not in the bucket.")
    if found.unnamed:
        click.echo(
            f"{found.unnamed} objects are in no catalog part. An upload that was cut "
            "off leaves one; many mean that a part was lost."
        )
    if found.broken:
        click.echo(
            "Parts of the catalog are missing or damaged. Restores work; uploads stop."
        )
    if found.broken or found.missing:
        raise SystemExit(3)
    if head is None:
        click.echo("Without --head, nothing rules out that newer entries were removed.")
