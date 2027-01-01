"""``logpile archive``: the encrypted cloud archive's commands.

Output is counts and reasons only, never a session's name, path or text.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import click

from .agents import agent_session
from .archive_gate import Keeper
from .archive_policy import (
    PolicyError,
    index_stamp,
    load_rules,
    open_index,
    select,
)

STATE = Path.home() / ".logpile-archive"
TIDY = "Claude Code may tidy old sessions away again; the archive keeps them."
BEHIND = "This machine's catalog is behind. Run 'archive rebuild'."
RECOVERY_NOTE = b"""Encrypted archive of agent sessions, made by Logpile.

To recover on a new computer you need access to this bucket and the ten words.
Type them in small letters with a dash between each two, as age showed them.
If there are several README files here, follow the newest.

With Logpile (https://github.com/MaxGhenis/logpile): install it with its "cloud"
extra, age (1.3 or later) and zstd. Set LOGPILE_R2_BUCKET, LOGPILE_R2_ACCOUNT_ID,
LOGPILE_R2_ACCESS_KEY_ID and LOGPILE_R2_SECRET_ACCESS_KEY. (If this isn't Cloudflare
R2, set LOGPILE_R2_ENDPOINT_URL instead of the account ID.) Then run

    logpile archive rebuild
    logpile archive restore --all

Without Logpile: make a new, empty folder for each object. Put the .age file from
recovery/ and one object from sessions/ in it, open Terminal there, then run

    set -o pipefail
    age -d -i KEYFILE.age OBJECT | zstd -d --long=27 | tar -xkpf -

It must ask for the ten words. If it does not, stop: that is not your key file.
Each folder under sessions/ holds one stored version of a session. "data" is the
session itself. "record-..." is small and says which session it is, so open the
records first, with the same command. Each gives a record.json. If several have the
same "session_id", take the one with the latest "archived_at".

Then open its "data" the same way, and put the session's .jsonl file back where
"source_path" in record.json says. If your home folder has another path now, change
the start of it: "home" in record.json is the old home folder, so
/Users/old/.claude/... becomes /Users/new/.claude/... The folder of the same name
goes beside that file.

Several .age files with the same start hold the same key; any one that opens will do.
The file SESSION.logpile-archive.json lists the SHA-256 of every other file.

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


def _own_key(folder: Path, catalog) -> Path:
    """This machine's sealed key file, as the owner's words opened it."""

    from .archive import ArchiveError, key_file_name

    recipient = catalog.setting("checked_recipient")
    path = folder / key_file_name(recipient or "")
    if not recipient or not path.exists():
        raise ArchiveError(
            "This machine has no key file. Run 'archive rebuild'. If no copy in the "
            "bucket opens, run 'archive rebuild --key FILE' with the one you kept."
        )
    if _digest(path.read_bytes()) != catalog.setting("sealed_key"):
        raise ArchiveError(
            "This machine's key file isn't the one that the ten words opened. Run "
            "'archive rebuild' to take the bucket's copy, or 'archive rebuild --key "
            "FILE' with the one you kept if none of those opens. If nothing was stored "
            "yet, move catalog.db out of the .logpile-archive folder and run "
            "'archive init'."
        )
    return path


def _ask_words() -> None:
    click.echo(
        "age asks for the ten words. Type them in small letters with a dash between "
        "each two, as age showed them."
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _owner_only() -> None:
    """Keep the private key away from agents and out of their transcripts."""

    if agent_session():
        _fail(RuntimeError("only the owner runs this, in the Terminal app."))
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        _fail(RuntimeError("this needs a real terminal."))


def _choose(policy: Path, db: Path):
    """Read the lists and the index; confirm the index stood still meanwhile."""

    if not policy.exists():
        raise PolicyError(
            f"There is no {policy.name} in {policy.parent}, so nothing may go up. The "
            "README says how to write it. A new computer needs it again."
        )
    if not db.exists():
        raise PolicyError(f"There is no index at {db}. Run 'logpile sync' first.")
    rules = load_rules(policy)
    before = index_stamp(db)
    conn = open_index(db)
    try:
        chosen = select(conn, rules, Keeper(db, Path.home()))
    finally:
        conn.close()
    if index_stamp(db) != before:
        raise PolicyError("The index changed while it was read. Try again.")
    return chosen


def _show(counts: Counter) -> None:
    for name, label in (
        ("allow", "may go up"),
        ("excluded", "excluded"),
        ("kept", "kept here by this machine's own rules"),
        ("unsure", "unsure"),
    ):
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
            "Write them on paper AND save them in your password manager, with the\n"
            "dashes and in small letters."
        )
        recipient = make_owner_key(key)
        sealed_key = _digest(key.read_bytes())  # Of what the words will open.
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
        own = key.rename(folder / key_file_name(recipient))
        catalog.set(checked_recipient=recipient, sealed_key=sealed_key)
        catalog.close()
    except ArchiveError as exc:
        _fail(exc)
    click.echo(
        "Both copies of the words work. Press Cmd-K to clear this window.\n"
        f"Keep a copy of this file too, in your password manager for example: {own}\n"
        "It is useless without the words, but without any copy of it so are they."
    )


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
@click.option("--settle-days", type=click.FloatRange(min=1), default=14.0)
@click.option("--new-trial", is_flag=True, help="Owner: choose new trial sessions.")
def archive_push(policy, db, settle_days, new_trial):
    """Upload settled sessions, then download and compare each one."""

    if new_trial:
        _owner_only()  # Every list lets a few more sessions up.
    from .archive import (
        ArchiveError,
        Catalog,
        Contradiction,
        Patience,
        check_ready,
        push,
        recovery_files,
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
                raise ArchiveError(
                    "This machine has no key yet. If this archive already exists, run "
                    "'archive rebuild', or 'archive rebuild --key FILE' with the copy "
                    "you kept if none in the bucket opens. Only for a new archive does "
                    "the owner run 'archive init'."
                )
            sealed_key = _own_key(folder, catalog).read_bytes()
            store = _store()
            listing = check_ready(store, catalog, recipient)
            files = recovery_files(recipient, sealed_key, RECOVERY_NOTE)
            store_recovery(store, files, patience := Patience(store))
            result = push(
                store,
                catalog,
                chosen,
                recipient,
                listing,
                settle_days=settle_days,
                still_allowed=lambda: load_rules(policy).digest == chosen.rules.digest,
                new_trial=new_trial,
                say=click.echo,
                patience=patience,
            )
            sessions, versions = catalog.held()
            known = set(catalog.ids())
            listed, unknown = len(listing.data.keys() & known), listing.ids() - known
    except (ArchiveError, PolicyError) as exc:
        _fail(exc)
    for reason, count in sorted(result.counts.items()):
        click.echo(f"{reason}: {count}")
    click.echo(
        f"Noted here: {sessions} sessions in {versions} versions. The bucket lists "
        f"{listed} of these versions, and {len(unknown)} that aren't noted here."
    )
    if catalog.mistaken():
        click.echo(Contradiction())
    if result.stopped:
        click.echo(f"Stopped early: {result.stopped}")
    if result.trial and result.good and not result.stuck:
        click.echo(
            f"{result.good} of the {result.trial} trial sessions are stored. Nothing else "
            "goes up until the owner runs 'archive verify --open'."
        )
    elif result.trial:
        click.echo(
            f"{result.trial - result.good} of the {result.trial} trial sessions are "
            "damaged or not stored. If that stays so, the owner runs 'archive push --new-trial'."
        )
    if not result.clean:
        raise SystemExit(1)


@archive_group.command("verify")
@click.option("--sample", type=click.IntRange(min=0), default=50, show_default=True)
@click.option(
    "--all",
    "everything",
    is_flag=True,
    help="Download every object whose loss would matter.",
)
@click.option("--open", "with_key", is_flag=True, help="Owner: also open each one.")
def archive_verify(sample, everything, with_key):
    """Compare the bucket with the catalog. Asks for the words only with --open."""

    from .archive import (
        MISTAKEN,
        UNKNOWN,
        UNSAVED,
        ArchiveError,
        Catalog,
        Contradiction,
        load_identity,
        nothing_wrong,
        recovery_files,
        single_run,
        verify,
    )

    folder = _state()
    if with_key:
        _owner_only()
    try:
        with single_run(folder):
            catalog = Catalog(folder / "catalog.db")
            was_on_trial = bool(catalog.trial())
            recipient = catalog.setting("checked_recipient")
            own = _own_key(folder, catalog)
            if with_key:
                _ask_words()
            counts = verify(
                _store(),
                catalog,
                None if everything else sample,
                load_identity(own) if with_key else None,
                recovery_files(recipient, own.read_bytes(), RECOVERY_NOTE),
            )
            on_trial = bool(catalog.trial())
    except ArchiveError as exc:
        _fail(exc)
    for reason, count in sorted(counts.items()):
        if count:
            click.echo(f"{reason}: {count}")
    if not everything:
        click.echo(
            f"Downloaded: what was in doubt and up to {sample} others, picked at random. "
            "That may not be everything; --all downloads every session noted here."
        )
    if counts[MISTAKEN]:
        click.echo(Contradiction())
    if counts[UNKNOWN]:
        click.echo(BEHIND)
    if counts[UNSAVED]:
        click.echo("The next 'archive push' stores the recovery files again.")
    if was_on_trial and not on_trial:
        click.echo("The trial is passed: the owner's key opened every trial session.")
    elif on_trial and with_key:
        click.echo("The trial is not passed: some of its sessions didn't open.")
    if not nothing_wrong(counts) or (on_trial and with_key):
        raise SystemExit(1)


@archive_group.command("restore")
@click.argument("session_id", required=False)
@click.option("--all", "everything", is_flag=True, help="Every session noted here.")
@click.option("--to", "dest", type=click.Path(path_type=Path), help="Another folder.")
@click.option("--version", type=click.IntRange(min=1), default=1, help="1 is newest.")
@_key
def archive_restore(session_id, everything, dest, version, key):
    """Bring sessions back exactly as they were. Never replaces a file."""

    if bool(session_id) == everything or (everything and version != 1):
        raise click.UsageError("Give one session's ID, or --all without --version.")
    _owner_only()
    from .archive import (
        OLDER,
        RESTORED,
        UNKNOWN,
        AlreadyThere,
        ArchiveError,
        Catalog,
        Contradiction,
        all_restored,
        load_identity,
        restore_all,
        restore_session,
    )

    folder = _state()
    try:
        catalog = Catalog(folder / "catalog.db")
        if catalog.setting("rebuild"):
            click.echo(
                "The last rebuild didn't read everything, so newer versions may be "
                "missing here. Run 'archive rebuild' to look again."
            )
        if catalog.mistaken():
            click.echo(Contradiction())
        source = key or _own_key(folder, catalog)
        _ask_words()
        identity = load_identity(source)
        if everything:
            counts = restore_all(_store(), catalog, identity, dest=dest, say=click.echo)
            for reason, count in sorted(counts.items()):
                click.echo(f"{reason}: {count}")
            place = dest.resolve() if dest else "its old place in the home folder"
            if counts[RESTORED] or counts[OLDER]:
                click.echo(f"What came back is in {place}.")
                if not dest:
                    click.echo(TIDY)
            if counts[UNKNOWN]:
                click.echo(BEHIND)
            if not all_restored(counts):
                raise SystemExit(1)
            return
        path = restore_session(
            _store(),
            catalog,
            session_id,
            identity,
            dest=dest,
            version=version,
        )
    except AlreadyThere as exc:
        click.echo(exc)
        return
    except (ArchiveError, OSError) as exc:
        _fail(exc)
    if (versions := len(catalog.find(session_id))) > 1:
        click.echo(f"Version {version} of {versions}; --version picks another.")
    click.echo(f"Restored and checked: {path}")
    if ".claude/projects/" in str(path):
        click.echo(
            f"To reopen it, run: claude --resume {session_id}\n"
            "If Claude Code doesn't find it, run that in the folder where the session ran."
        )
        click.echo(TIDY)


@archive_group.command("rebuild")
@_key
def archive_rebuild(key):
    """On a new machine: learn what the archive holds."""

    _owner_only()
    from .archive import (
        ArchiveError,
        Catalog,
        Patience,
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
            own = folder / key_file_name(catalog.setting("checked_recipient") or "")
            identity, sealed, patience = None, None, Patience(store)
            for source in [key] if key else _key_files(store, folder, own, patience):
                sealed = source.read_bytes()  # What the words will open.
                which = {key: "the file you gave", own: "this machine's copy"}
                click.echo(f"Key file: {which.get(source, 'a copy from the bucket')}.")
                _ask_words()
                try:
                    identity = load_identity(source)
                    check_owner_key(recipient_of(identity), identity)
                    break
                except ArchiveError as exc:
                    identity = None
                    click.echo(exc)
            if sealed is None:
                raise ArchiveError("The bucket gave no key file. Run this again.")
            if identity is None:
                raise ArchiveError(
                    "No key file could be opened. If you aren't sure of the words, run "
                    "this again. If they are right, use another copy of the archive's "
                    ".age file with --key FILE."
                )

            def keep_key(recipient: str) -> str:
                """Keep the file that was just tested, under its own key's name."""

                place = folder / key_file_name(recipient)
                if place.exists() and place.read_bytes() != sealed:
                    earlier = place.rename(folder / f"earlier-{time.time_ns()}.age")
                    click.echo(
                        f"The words opened this copy, so it replaces {place.name}. The "
                        f"old file is kept as {earlier.name}."
                    )
                if not place.exists():
                    place.write_bytes(sealed)
                    place.chmod(0o600)
                return _digest(sealed)

            found = rebuild_catalog(store, catalog, identity, keep_key, patience)
    except ArchiveError as exc:
        _fail(exc)
    click.echo(
        f"Noted here: {found.sessions} sessions in {found.versions} versions; "
        f"{found.added} are new."
    )
    if found.unreadable:
        click.echo(
            f"{found.unreadable} could not be opened: damaged, or not written by this "
            "version of Logpile with this key."
        )
    if found.silent:
        click.echo(f"{found.silent} gave no answer. Run 'archive rebuild' again.")
    if not found.clean:
        raise SystemExit(1)


def _key_files(store, folder: Path, own: Path, patience):
    """Key files to try: this machine's own, then each copy in the bucket."""

    from .archive import ArchiveError, Missing, recovery_keys

    keys = recovery_keys(store)
    if own.exists() and (own.stem in keys or not keys):
        yield own
    if own.stem in keys:
        copies = keys[own.stem]
    elif len(keys) == 1:
        (copies,) = keys.values()
    else:
        raise ArchiveError(
            f"The bucket has {len(keys) or 'no'} key files. Use --key with yours."
        )
    for name in copies:
        source, data = folder / "from-bucket.age", None
        with patience.asking(), contextlib.suppress(Missing):
            data = b"".join(store.get(name))
        if data is None:
            click.echo(f"{Path(name).name} didn't come.")
            continue
        source.write_bytes(data)
        source.chmod(0o600)
        yield source
