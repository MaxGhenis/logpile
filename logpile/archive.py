"""Encrypted, resumable archive of whole agent sessions in private object storage.

One object holds one session: a tar of the transcript and its side folder,
compressed with zstd and encrypted with age before a byte leaves the machine.
Someone with the owner's key needs no Logpile to open one::

    age -d -i key.age OBJECT | zstd -d | tar -xpf -

Keys. This machine holds only the owner's public key. Each object is also
encrypted to a one-time key that lives in this process's memory until the
object has been downloaded again, decrypted and compared file by file with
what was read from disk. Then it is dropped, and only the owner can open the
object. ``check_owner_key`` proves the owner's half before the first upload,
and ``verify`` with the owner's key proves it for stored objects. The public key
is never put in the bucket: whoever has it and can write there could add objects
that look genuine.

Files. Local transcripts are opened read-only and never changed or removed.
Everything streams: no transcript is copied to a temporary file on upload.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol

from .archive_policy import ALLOW, EXCLUDED, Selection, Unit, file_chunks, scan

PREFIX = "archive/v1/"
SESSION_PREFIX = f"{PREFIX}sessions/"
CATALOG_PREFIX = f"{PREFIX}catalog/"
RECOVERY_PREFIX = f"{PREFIX}recovery/"
META_SUFFIX = ".logpile-archive.json"
FORMAT = 2  # Drafts wrote 1; no archive of that format exists.
UPLOADED = "uploaded"
_CHUNK = 1024 * 1024
_CLASSIC = re.compile(r"age1[02-9ac-hj-np-z]{58}")
_POST_QUANTUM = re.compile(r"age1pq1[02-9ac-hj-np-z]{1900,2000}")
_SECRET = re.compile(rb"^AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]+$", re.MULTILINE)
_AGE_HEADER = b"age-encryption.org/v1\n"
_ARMOR = b"-----BEGIN AGE ENCRYPTED FILE-----"


class ArchiveError(RuntimeError):
    """An archive step failed. Messages never include paths or session names."""


class IntegrityError(ArchiveError):
    """What came back is not what was sent. The run must stop."""


class TransferError(ArchiveError):
    """The bucket did not answer in full. That says nothing about what it holds."""


class Missing(TransferError):
    """The bucket says it holds no such object."""


class UnreadablePart(ArchiveError):
    """What is stored under a catalog part's name could not be used as one."""

    def __init__(self, message: str, cipher: str, other_version: bool = False) -> None:
        super().__init__(message)
        self.cipher = cipher  # Hash of what came, so a change can be told apart.
        self.other_version = other_version


class SourceChanged(ArchiveError):
    """A local file is still changing, or is not a plain file."""


class Store(Protocol):
    place: str  # Which bucket this is, so a catalog is never used with another.

    def put(self, name: str, body: BinaryIO) -> None: ...
    def get(self, name: str) -> Iterator[bytes]: ...
    def sizes(self, prefix: str) -> Iterator[tuple[str, int]]: ...


class S3Store:
    """R2 through boto3, streaming both ways."""

    def __init__(self, config) -> None:
        try:
            import boto3
            from boto3.exceptions import Boto3Error
            from boto3.s3.transfer import TransferConfig
            from botocore.config import Config
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:
            raise ArchiveError("The archive needs the 'cloud' extra (boto3).") from exc
        self._errors = (Boto3Error, BotoCoreError, ClientError)
        self._bucket = config.bucket
        self.place = f"{config.endpoint_url.rstrip('/')}/{config.bucket}"
        # 16 MiB parts allow objects up to 156 GiB within the 10,000-part limit.
        self._transfer = TransferConfig(
            multipart_threshold=16 * _CHUNK,
            multipart_chunksize=16 * _CHUNK,
            max_concurrency=2,
        )
        self._client = boto3.client(
            "s3",
            endpoint_url=config.endpoint_url,
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            region_name="auto",
            # R2 does not take the newer trailing checksums on streamed bodies.
            config=Config(
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 5, "mode": "standard"},
            ),
        )

    @contextlib.contextmanager
    def _asking(self) -> Iterator[None]:
        try:
            yield
        except self._errors as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                raise Missing("The bucket holds no such object.") from None
            raise TransferError(
                f"The bucket did not answer as asked ({type(exc).__name__})."
            ) from None

    def put(self, name: str, body: BinaryIO) -> None:
        # An exception from ``body`` aborts the upload, so no object appears.
        with self._asking():
            self._client.upload_fileobj(
                body,
                self._bucket,
                name,
                ExtraArgs={"ContentType": "application/octet-stream"},
                Config=self._transfer,
            )

    def get(self, name: str) -> Iterator[bytes]:
        with self._asking():
            body = self._client.get_object(Bucket=self._bucket, Key=name)["Body"]
            with contextlib.closing(body):
                yield from body.iter_chunks(_CHUNK)

    def sizes(self, prefix: str) -> Iterator[tuple[str, int]]:
        pages = self._client.get_paginator("list_objects_v2")
        with self._asking():
            for page in pages.paginate(Bucket=self._bucket, Prefix=prefix):
                yield from ((o["Key"], o["Size"]) for o in page.get("Contents", []))


# --- Encryption -----------------------------------------------------------


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise ArchiveError(f"The archive needs the '{name}' command.")
    return path


def valid_recipient(text: str) -> str:
    text = text.strip()
    if not (_CLASSIC.fullmatch(text) or _POST_QUANTUM.fullmatch(text)):
        # Never echo it: someone may have pasted the private key by mistake.
        raise ArchiveError("That is not an age public key (it starts with 'age1').")
    return text


@dataclass(frozen=True)
class OneTimeKey:
    recipient: str
    identity: bytes

    @classmethod
    def like(cls, recipient: str) -> OneTimeKey:
        """A new key of the same kind; age refuses to mix the two kinds."""

        kind = ["-pq"] if _POST_QUANTUM.fullmatch(recipient) else []
        result = subprocess.run(
            [_tool("age-keygen"), *kind], capture_output=True, check=False
        )
        secret = _SECRET.findall(result.stdout)
        public = re.search(rb"public key: (age1\S+)", result.stdout)
        if result.returncode or len(secret) != 1 or public is None:
            raise ArchiveError("age-keygen failed.")
        return cls(valid_recipient(public[1].decode()), secret[0] + b"\n")


def make_owner_key(wrapped: Path) -> str:
    """Create the owner's key, sealed with a passphrase; return the public key.

    ``age-keygen | age -p`` connects the two programs directly. The private key
    never reaches this process, the screen or the disk. age asks for the
    passphrase on the terminal, and makes a strong one when given none.
    """

    if wrapped.exists():
        raise ArchiveError("A key file already exists there; left alone.")
    wrapped.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    maker = subprocess.Popen(
        [_tool("age-keygen"), "-pq"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    sealer = subprocess.Popen(
        [_tool("age"), "-p", "-a", "-o", str(wrapped)], stdin=maker.stdout
    )
    maker.stdout.close()
    note = maker.stderr.read()
    codes = (maker.wait(), sealer.wait())
    public = re.search(rb"(age1\S+)", note)
    if any(codes) or public is None or not wrapped.exists():
        raise ArchiveError("The key was not made.")
    os.chmod(wrapped, 0o600)
    return valid_recipient(public[1].decode())


def key_file_name(recipient: str) -> str:
    """Name the sealed key file after its key, so a new key never meets an old one."""

    return f"{hashlib.sha256(recipient.encode()).hexdigest()[:16]}.age"


def store_recovery(
    store: Store, recipient: str, sealed_key: bytes, note: bytes
) -> None:
    """Keep the passphrase-sealed key and the instructions beside the archive."""

    if _SECRET.search(sealed_key) or not sealed_key.startswith(_ARMOR):
        raise ArchiveError("The key file has no passphrase; not sent.")
    have = {name for name, _ in store.sizes(RECOVERY_PREFIX)}
    readme = f"README-{hashlib.sha256(note).hexdigest()[:8]}.txt"
    for name, data in ((readme, note), (key_file_name(recipient), sealed_key)):
        if RECOVERY_PREFIX + name not in have:
            store.put(RECOVERY_PREFIX + name, io.BytesIO(data))
        if b"".join(store.get(RECOVERY_PREFIX + name)) != data:
            raise IntegrityError("The bucket's key file is not this machine's.")


def load_identity(path: Path, *, plain_allowed: bool = False) -> bytes:
    """Read a key file; age asks for its passphrase.

    The private key stays in this process's memory and is never printed. A key
    file without a passphrase is refused unless asked for: one that turns up in
    the bucket was not made by ``init``.
    """

    data = path.read_bytes()
    if _SECRET.search(data) and not plain_allowed:
        raise ArchiveError("That key file has no passphrase, so it is not the owner's.")
    if not _SECRET.search(data):
        result = subprocess.run(
            [_tool("age"), "-d", str(path)], stdout=subprocess.PIPE, check=False
        )
        if result.returncode:
            raise ArchiveError("The key file could not be opened.")
        data = result.stdout
    secret = _SECRET.findall(data)
    if len(secret) != 1:
        raise ArchiveError("The key file does not hold exactly one key.")
    return secret[0] + b"\n"


def recipient_of(identity: bytes) -> str:
    result = subprocess.run(
        [_tool("age-keygen"), "-y"], input=identity, capture_output=True, check=False
    )
    if result.returncode:
        raise ArchiveError("That is not an age key.")
    return valid_recipient(result.stdout.decode())


class _Sealed(io.RawIOBase):
    """Reads ``tar | zstd | age``; fails at the end if any stage failed.

    A stage that dies early looks like a normal end of file to the reader, so
    ``read`` reports the end only after every stage has exited cleanly.
    Otherwise a cut-off object could be stored as if it were whole.
    """

    def __init__(self, write_plain: Callable[[BinaryIO], None], recipients) -> None:
        super().__init__()
        args = [arg for item in recipients for arg in ("-r", valid_recipient(item))]
        if not args:
            raise ArchiveError("No key to encrypt to.")
        quiet = subprocess.DEVNULL
        self._zstd = subprocess.Popen(
            [_tool("zstd"), "-q", "-c", "-9", "--long=27", "-T1"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=quiet,
        )
        self._age = subprocess.Popen(
            [_tool("age"), "-e", *args],
            stdin=self._zstd.stdout,
            stdout=subprocess.PIPE,
            stderr=quiet,
        )
        self._zstd.stdout.close()
        self._error: BaseException | None = None
        self._digest = hashlib.sha256()
        self._finished = False
        self.size = 0
        self._writer = threading.Thread(
            target=self._feed, args=(write_plain,), daemon=True
        )
        self._writer.start()

    def _feed(self, write_plain) -> None:
        try:
            write_plain(self._zstd.stdin)
        except BaseException as exc:
            self._error = exc
        finally:
            with contextlib.suppress(OSError):
                self._zstd.stdin.close()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        # A buffered pipe returns fewer bytes than asked only at its end. An
        # uploader may stop at that short read, so check the stages before
        # handing the last bytes over, not on the call after it.
        data = self._age.stdout.read(len(buffer))
        if len(data) < len(buffer) and not self._finished:
            self._writer.join()
            codes = (self._zstd.wait(), self._age.wait())
            if self._error is not None:
                raise self._error
            if any(codes):
                raise ArchiveError("Encryption stopped before the end.")
            self._finished = True
        if data:
            if not self.size and not data.startswith(_AGE_HEADER):
                raise ArchiveError("The object is not encrypted; not sent.")
            self._digest.update(data)
            self.size += len(data)
            buffer[: len(data)] = data
        return len(data)

    def sha256(self) -> str:
        if not self._finished:
            raise ArchiveError("The object was not read to its end.")
        return self._digest.hexdigest()

    def close(self) -> None:
        if not self.closed:
            for process in (self._zstd, self._age):
                if process.poll() is None:
                    process.kill()
            self._age.stdout.close()
            self._writer.join()
            self._zstd.wait()
            self._age.wait()
        super().close()


@contextlib.contextmanager
def _identity_file(identity: bytes) -> Iterator[tuple[str, int]]:
    """Offer a key to a child process through a pipe, never through a file."""

    read_end, write_end = os.pipe()
    try:
        # A key is far smaller than any pipe buffer, so this cannot block.
        if len(identity) > 4096:
            raise ArchiveError("That key is too long.")
        os.write(write_end, identity)
        os.close(write_end)
        write_end = -1
        yield f"/dev/fd/{read_end}", read_end
    finally:
        os.close(read_end)
        if write_end != -1:
            os.close(write_end)


@contextlib.contextmanager
def _opened(chunks: Iterable[bytes], identity: bytes) -> Iterator[tuple]:
    """Yield ``(plain_stream, received, finish)`` for an encrypted object.

    ``received()`` returns the SHA-256 and size of the ciphertext as it came
    from the bucket, whether or not this key opens it. ``finish()`` returns the
    same, but raises unless every byte also decrypted and decompressed. Nothing
    read from the stream may be trusted before it returns.
    """

    digest = hashlib.sha256()
    state: dict = {"size": 0, "error": None}
    with _identity_file(identity) as (path, descriptor):
        age = subprocess.Popen(
            [_tool("age"), "-d", "-i", path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(descriptor,),
        )
    zstd = subprocess.Popen(
        [_tool("zstd"), "-q", "-d", "-c", "--long=27"],
        stdin=age.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    age.stdout.close()

    def feed() -> None:
        wanted = True
        try:
            for chunk in chunks:
                digest.update(chunk)
                state["size"] += len(chunk)
                if wanted:
                    try:
                        age.stdin.write(chunk)
                    except BrokenPipeError:
                        wanted = False  # age's own exit code says why.
        except BaseException as exc:
            state["error"] = exc
        finally:
            with contextlib.suppress(OSError):
                age.stdin.close()

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()

    def received() -> tuple[str, int]:
        while zstd.stdout.read(_CHUNK):
            pass
        feeder.join()
        error = state["error"]
        if error is not None:
            if isinstance(error, Missing) or not isinstance(error, Exception):
                raise error
            raise TransferError("The download stopped before the end.") from error
        return digest.hexdigest(), state["size"]

    def finish() -> tuple[str, int]:
        found = received()
        if any((age.wait(), zstd.wait())):
            raise ArchiveError("The object could not be decrypted with this key.")
        return found

    try:
        yield zstd.stdout, received, finish
    except ArchiveError:
        received()  # If the download failed, say that instead.
        raise
    finally:
        for process in (age, zstd):
            if process.poll() is None:
                process.kill()
        zstd.stdout.close()
        feeder.join()
        age.wait()
        zstd.wait()


def check_owner_key(recipient: str, identity: bytes) -> None:
    """Prove that ``identity`` opens what is encrypted to ``recipient``.

    Sealed to a one-time key too, exactly as real objects are.
    """

    phrase = secrets.token_bytes(32)
    keys = [recipient, OneTimeKey.like(recipient).recipient]
    with contextlib.closing(_Sealed(lambda out: out.write(phrase), keys)) as sealed:
        cipher = sealed.read()
    with _opened([cipher], identity) as (plain, _, finish):
        answer = plain.read()
        finish()
    if not secrets.compare_digest(answer, phrase):
        raise ArchiveError("The key does not match the public key.")


# --- What one session consists of ------------------------------------------


@dataclass(frozen=True)
class Member:
    """One file of a session, named relative to the transcript's folder."""

    name: str
    path: Path
    size: int
    mtime_ns: int
    mode: int
    ino: int
    ctime_ns: int  # Moves with every change, even one that puts the time back.
    from_copy: bool = False


def _plain_file(name: str, path: Path, from_copy: bool = False) -> Member:
    try:
        info = os.lstat(path)
    except OSError:
        raise SourceChanged("A session file is gone.") from None
    if not stat.S_ISREG(info.st_mode):
        raise SourceChanged("A session holds something other than plain files.")
    return Member(
        name,
        path,
        info.st_size,
        info.st_mtime_ns,
        stat.S_IMODE(info.st_mode),
        info.st_ino,
        info.st_ctime_ns,
        from_copy,
    )


def session_members(unit: Unit) -> list[Member]:
    """List a session's files. Logpile's copy stands in for a missing original."""

    main = Path(str(unit.main["source_path"]))
    base = main.parent
    members: dict[str, Member] = {}
    side = main.with_suffix("")
    if side.is_symlink():
        raise SourceChanged("A session holds something other than plain files.")
    if side.is_dir():

        def fail(error: OSError) -> None:
            raise SourceChanged("A session folder cannot be read.") from None

        for folder, folders, files in os.walk(side, onerror=fail):
            for name in folders:
                if (Path(folder) / name).is_symlink():
                    raise SourceChanged("A session links to another folder.")
            for name in files:
                path = Path(folder) / name
                key = path.relative_to(base).as_posix()
                members[key] = _plain_file(key, path)
    for session in unit.members:
        original = Path(str(session["source_path"]))
        key = original.relative_to(base).as_posix()
        if key in members:
            continue
        if os.path.lexists(original):
            members[key] = _plain_file(key, original)
        elif session["shared_path"]:
            members[key] = _plain_file(key, Path(str(session["shared_path"])), True)
        else:
            raise SourceChanged("A session file is gone.")
    return [members[key] for key in sorted(members)]


def fingerprint(members: list[Member], indexed: dict[str, str]) -> str:
    """Stands for these exact files, so unchanged ones need not be read again."""

    facts = [
        (m.name, m.size, m.mtime_ns, m.mode, m.ino, m.ctime_ns)
        # A copy also stands for the original that the index expects.
        + ((indexed.get(m.name),) if m.from_copy else ())
        for m in members
    ]
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


@contextlib.contextmanager
def _open_source(member: Member) -> Iterator[BinaryIO]:
    """Open a session file read-only; fail if it is not the one listed."""

    wanted = (member.ino, member.size, member.mtime_ns, member.ctime_ns)
    try:
        descriptor = os.open(member.path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise SourceChanged("A session file is gone.") from None
    with os.fdopen(descriptor, "rb") as handle:
        for moment in ("before", "after"):
            now = os.fstat(handle.fileno())
            found = (now.st_ino, now.st_size, now.st_mtime_ns, now.st_ctime_ns)
            if found != wanted:
                raise SourceChanged("A session file is still changing.")
            if moment == "before":
                yield handle


class _HashingReader:
    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        self.digest.update(data)
        return data


def _tar_info(name: str, size: int, mtime_ns: int, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    info.mtime = seconds
    info.pax_headers = {"mtime": f"{seconds}.{nanoseconds:09d}"}
    info.mode = mode
    return info


def _session_writer(
    members: list[Member],
    meta: dict,
    hashes: dict[str, str],
    confirm: Callable[[], None],
) -> Callable[[BinaryIO], None]:
    """Write the session as a tar; fill ``hashes`` with what was really read.

    ``confirm`` runs before the end is written. If it raises, no object appears.
    """

    def write(out: BinaryIO) -> None:
        with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for member in members:
                with _open_source(member) as handle:
                    reader = _HashingReader(handle)
                    try:
                        tar.addfile(
                            _tar_info(
                                member.name, member.size, member.mtime_ns, member.mode
                            ),
                            reader,
                        )
                    except tarfile.ReadError:
                        raise SourceChanged("A session file shrank.") from None
                hashes[member.name] = reader.digest.hexdigest()
            confirm()
            # Last, because it lists the hashes of everything before it.
            data = _meta_bytes(meta, members, hashes)
            info = _tar_info(meta["stem"] + META_SUFFIX, len(data), 0, 0o600)
            tar.addfile(info, io.BytesIO(data))

    return write


def _meta_bytes(meta: dict, members: list[Member], hashes: dict[str, str]) -> bytes:
    record = {**meta, "files": _file_records(members, hashes)}
    return json.dumps(record, sort_keys=True).encode()


def _file_records(members: list[Member], hashes: dict[str, str]) -> list[dict]:
    return [
        {
            "name": m.name,
            "size": m.size,
            "mtime_ns": m.mtime_ns,
            "mode": m.mode,
            "sha256": hashes[m.name],
            "from_copy": m.from_copy,
        }
        for m in members
    ]


def _safe_name(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not name
        or "\0" in name
        or "\\" in name
        or path.is_absolute()
        or path.as_posix() != name
        or any(part in ("..", ".") for part in path.parts)
    ):
        raise ArchiveError("The archive holds an unsafe file name.")
    return name


def _read_members(plain: BinaryIO, keep: Callable | None = None) -> dict[str, tuple]:
    """Hash every tar member as ``name -> (size, sha256)``; ``keep`` may copy it."""

    seen: dict[str, tuple] = {}
    try:
        with tarfile.open(fileobj=plain, mode="r|") as tar:
            for info in tar:
                name = _safe_name(info.name)
                if not info.isreg() or name in seen:
                    raise ArchiveError("The archive holds something unexpected.")
                source = tar.extractfile(info)
                digest, size = hashlib.sha256(), 0
                sink = keep(name) if keep else None
                with sink or contextlib.nullcontext():
                    while chunk := source.read(_CHUNK):
                        digest.update(chunk)
                        size += len(chunk)
                        if sink:
                            sink.write(chunk)
                seen[name] = (size, digest.hexdigest())
    except (tarfile.TarError, EOFError):
        raise ArchiveError("The archive could not be read to its end.") from None
    return seen


# --- The local record of what has been uploaded ----------------------------

_CATALOG_SQL = """
CREATE TABLE objects (
    name TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source TEXT,
    source_path TEXT NOT NULL,
    home TEXT,
    fingerprint TEXT NOT NULL,
    recipient TEXT NOT NULL,
    -- 'verified' passed its last check here. 'unchecked' was learned from the
    -- bucket's catalog. 'failed' was missing or different at its last check.
    state TEXT NOT NULL
        CHECK (state IN ('uploading', 'verified', 'unchecked', 'failed')),
    cipher_sha256 TEXT,
    cipher_size INTEGER,
    files TEXT,
    verified_at TEXT,
    segment TEXT
);
CREATE INDEX objects_session ON objects(session_id);
CREATE TABLE scans (
    fingerprint TEXT PRIMARY KEY, rules TEXT NOT NULL, verdict TEXT NOT NULL
);
CREATE TABLE same_content (
    fingerprint TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (fingerprint, name)
);
CREATE TABLE segments (
    name TEXT PRIMARY KEY,
    number INTEGER,
    previous TEXT,
    sha256 TEXT,
    cipher_sha256 TEXT,
    -- 'sending' may or may not have arrived. 'damaged' was read once, and was
    -- missing or different at its last check. 'unread' was only ever seen in a
    -- list. 'set aside' was tried, and never readable.
    state TEXT NOT NULL CHECK (
        state IN ('sending', 'stored', 'damaged', 'unread', 'set aside')
    )
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
_ROW = (
    "name",
    "session_id",
    "source",
    "source_path",
    "home",
    "fingerprint",
    "recipient",
    "cipher_sha256",
    "cipher_size",
    "files",
    "verified_at",
)
_GENESIS = "0" * 64


class Catalog:
    """What is in the archive. Rebuildable from the archive with the key."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(path, 0o600)
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA synchronous = FULL")
            # On a Mac, only this makes the drive itself write before we go on.
            self.conn.execute("PRAGMA fullfsync = 1")
            sound = self.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            made_by = self.conn.execute("PRAGMA user_version").fetchone()[0]
            new = not self.conn.execute("SELECT 1 FROM sqlite_master").fetchone()
            if new:
                self.conn.executescript(
                    f"BEGIN; {_CATALOG_SQL} PRAGMA user_version = {FORMAT}; COMMIT;"
                )
        except sqlite3.DatabaseError:
            sound = False
        if not sound:
            raise ArchiveError("The local catalog is damaged. Move it and rebuild.")
        if not new and made_by != FORMAT:
            raise ArchiveError(
                "The local catalog is from another version of Logpile. "
                "Move it and rebuild."
            )

    def setting(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def marked(self, session_id: str, mark: str, recipient: str) -> list[sqlite3.Row]:
        """Versions made from, or found equal to, exactly these local files."""

        return [
            row
            for row in self.find(session_id)
            if row["recipient"] == recipient
            and (row["fingerprint"] == mark or self._same(mark, row["name"]))
        ]

    def _same(self, mark: str, name: str) -> bool:
        return bool(
            self.conn.execute(
                "SELECT 1 FROM same_content WHERE fingerprint = ? AND name = ?",
                (mark, name),
            ).fetchone()
        )

    def same(self, mark: str, name: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO same_content VALUES (?, ?)", (mark, name)
        )

    def scanned(self, mark: str, rules: str) -> str | None:
        row = self.conn.execute(
            "SELECT verdict FROM scans WHERE fingerprint = ? AND rules = ?",
            (mark, rules),
        ).fetchone()
        return row["verdict"] if row else None

    def record_scan(self, mark: str, rules: str, verdict: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO scans VALUES (?, ?, ?)", (mark, rules, verdict)
        )

    def begin(self, unit: Unit, mark: str, recipient: str) -> str:
        """Name the object to upload to, before anything is sent."""

        session_id = unit.main.session_id
        rows = self.conn.execute(
            "SELECT name FROM objects WHERE session_id = ? AND fingerprint = ? "
            "AND recipient = ? AND state = 'uploading'",
            (session_id, mark, recipient),
        ).fetchall()
        name = SESSION_PREFIX + secrets.token_hex(16)
        if rows:
            # Never write to a used name: a bucket lock would refuse it. What
            # the interrupted try left behind shows up as an orphan in verify.
            self.conn.execute(
                "UPDATE objects SET name = ? WHERE name = ?", (name, rows[0]["name"])
            )
            return name
        self.conn.execute(
            "INSERT INTO objects (name, session_id, source, source_path, home, "
            "fingerprint, recipient, state) VALUES (?, ?, ?, ?, ?, ?, ?, 'uploading')",
            (
                name,
                session_id,
                unit.main["source"],
                str(unit.main["source_path"]),
                str(Path.home()),
                mark,
                recipient,
            ),
        )
        return name

    def verified(self, name: str, sha256: str, size: int, files: list[dict]) -> None:
        self.conn.execute(
            "UPDATE objects SET state = 'verified', cipher_sha256 = ?, "
            "cipher_size = ?, files = ?, verified_at = ? WHERE name = ?",
            (
                sha256,
                size,
                json.dumps(files),
                datetime.now(UTC).isoformat(timespec="seconds"),
                name,
            ),
        )

    def _chain(self) -> tuple[list[str], bool]:
        """Hashes of the parts that follow one another, and if that is all of them.

        Worked out from every part this machine ever learned of, so nothing a
        bucket leaves out later can hide a gap that was seen before.
        """

        known: dict[int, set[tuple[str, str]]] = {}
        claimed = []
        for part in self.conn.execute("SELECT * FROM segments"):
            if part["state"] in ("stored", "damaged"):
                link = (part["previous"], part["sha256"])
                known.setdefault(part["number"], set()).add(link)
            elif part["state"] == "set aside":
                claimed.append(_part_number(part["name"]))
        hashes = [_GENESIS]
        while len(links := known.get(len(hashes), set())) == 1:
            ((previous, sha256),) = links
            if previous != hashes[-1]:
                break
            hashes.append(sha256)
        # An unreadable part that says it comes later may be the rest of the
        # chain, so adding to the chain here could split it.
        whole = set(known) == set(range(1, len(hashes))) and all(
            number < len(hashes) for number in claimed
        )
        return hashes, whole

    def chain(self) -> tuple[int, str]:
        """Number and hash of the newest catalog segment that nothing contradicts."""

        hashes, _ = self._chain()
        return len(hashes) - 1, hashes[-1]

    def has_gaps(self) -> bool:
        return not self._chain()[1]

    def notice(self, in_bucket: set[str]) -> None:
        """Remember parts seen in the bucket, even if it leaves them out later."""

        self.conn.executemany(
            "INSERT OR IGNORE INTO segments VALUES (?, NULL, NULL, NULL, NULL, 'unread')",
            [(name,) for name in in_bucket],
        )

    def check_chain(self, in_bucket: set[str]) -> None:
        """Refuse to add to a chain that this machine or the bucket has wrong."""

        self.notice(in_bucket)
        if self.has_gaps():
            raise ArchiveError("The archive's catalog has gaps. Nothing more is added.")
        if self.segment_names("damaged"):
            raise ArchiveError(
                "A part of the archive's catalog failed its last check. "
                "Nothing more is added."
            )
        if self.segment_names("unread"):
            # Going on would start a second chain beside the one already there.
            raise ArchiveError(
                "The archive has catalog parts this machine lacks. "
                "Run 'archive rebuild'."
            )
        if self.segment_names("stored") - in_bucket:
            raise ArchiveError(
                "The bucket lacks catalog parts stored there earlier. "
                "Nothing more is added."
            )

    def unlisted(self) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {', '.join(_ROW)} FROM objects "
            "WHERE state = 'verified' AND segment IS NULL ORDER BY name"
        )
        return [dict(row) for row in rows]

    def next_segment(self) -> dict | None:
        """Fix the next segment's content before it is sent.

        A try that failed may still have reached the bucket, so a retry must
        send the same content. Otherwise two segments would share a number.
        """

        if pending := self.setting("pending"):
            return json.loads(pending)
        rows = self.unlisted()
        if not rows:
            return None
        number, previous = self.chain()
        first = {
            "format": FORMAT,
            "segment": number + 1,
            "previous": previous,
            "rows": len(rows),
        }
        segment = {
            "number": number + 1,
            "previous": previous,
            "names": [row["name"] for row in rows],
            "lines": [json.dumps(line, sort_keys=True) for line in [first, *rows]],
        }
        self.set("pending", json.dumps(segment))
        return segment

    def sending(self, name: str, segment: dict, sha256: str) -> None:
        self.conn.execute(
            "INSERT INTO segments VALUES (?, ?, ?, ?, NULL, 'sending')",
            (name, segment["number"], segment["previous"], sha256),
        )

    def listed(self, segment: dict, name: str, cipher: str) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("DELETE FROM settings WHERE key = 'pending'")
        self.conn.execute(
            "UPDATE segments SET state = 'stored', cipher_sha256 = ? WHERE name = ?",
            (cipher, name),
        )
        self.conn.executemany(
            "UPDATE objects SET segment = ? WHERE name = ?",
            [(name, item) for item in segment["names"]],
        )
        self.conn.execute("COMMIT")

    def segment_names(self, state: str | None = None) -> set[str]:
        rows = self.conn.execute(
            "SELECT name FROM segments WHERE ? IS NULL OR state = ?", (state, state)
        )
        return {row["name"] for row in rows}

    def object_sizes(self) -> dict[str, int]:
        return dict(
            self.conn.execute(
                "SELECT name, cipher_size FROM objects WHERE state != 'uploading'"
            ).fetchall()
        )

    def archived(self) -> int:
        """How many objects are there as far as anyone knows."""

        return self.conn.execute(
            "SELECT count(*) FROM objects WHERE state IN ('verified', 'unchecked')"
        ).fetchone()[0]

    def checked(self, name: str, passed: bool) -> None:
        """Record a check. A failed object is sent again, and tried again too."""

        self.conn.execute(
            "UPDATE objects SET state = ? WHERE name = ?",
            ("verified" if passed else "failed", name),
        )

    def part_checked(self, name: str, passed: bool) -> None:
        self.conn.execute(
            "UPDATE segments SET state = ? WHERE name = ?",
            ("stored" if passed else "damaged", name),
        )

    def parts_came(self, ciphers: dict[str, str]) -> None:
        """Record which known parts came back with other bytes than they had."""

        self.conn.executemany(
            "UPDATE segments SET state = 'damaged' "
            "WHERE name = ? AND state = 'stored' AND cipher_sha256 != ?",
            list(ciphers.items()),
        )

    def learn(self, parts: list[Segment], unreadable: list[str]) -> None:
        """Add what a rebuild read to what this machine knew, and forget nothing."""

        facts = {
            row["name"]: row["sha256"]
            for row in self.conn.execute("SELECT name, sha256 FROM segments")
        }
        # A part never changes. One that reads differently now was replaced.
        replaced = [p.name for p in parts if facts.get(p.name) not in (None, p.sha256)]
        for part in parts:
            if part.name in replaced:
                continue
            self.conn.execute(
                "INSERT OR REPLACE INTO segments VALUES (?, ?, ?, ?, ?, 'stored')",
                (
                    part.name,
                    part.number,
                    part.previous,
                    part.sha256,
                    part.cipher_sha256,
                ),
            )
            for row in part.rows:
                self.add_from_archive(row, part.name)
        self.conn.executemany(
            "INSERT INTO segments VALUES (?, NULL, NULL, NULL, NULL, 'set aside') "
            "ON CONFLICT(name) DO UPDATE SET state = "
            "CASE state WHEN 'stored' THEN 'damaged' "
            "WHEN 'unread' THEN 'set aside' ELSE state END",
            [(name,) for name in [*unreadable, *replaced]],
        )
        pending = self.setting("pending")
        if pending and json.loads(pending)["number"] <= self.chain()[0]:
            # The bucket has that part, so what is still unlisted goes in the next.
            self.conn.execute("DELETE FROM settings WHERE key = 'pending'")

    def add_from_archive(self, row: dict, segment: str) -> None:
        # The archive's catalog says what was stored then, not what is there now.
        self.conn.execute(
            f"INSERT INTO objects ({', '.join(_ROW)}, state, segment) "
            f"VALUES ({', '.join('?' * len(_ROW))}, 'unchecked', ?) "
            "ON CONFLICT(name) DO UPDATE SET segment = excluded.segment",
            (*(row[key] for key in _ROW), segment),
        )

    def find(self, session_id: str) -> list[sqlite3.Row]:
        """Stored versions of a session: newest first, failed ones last."""

        return self.conn.execute(
            "SELECT * FROM objects WHERE session_id = ? AND state != 'uploading' "
            "ORDER BY state = 'failed', verified_at DESC, rowid DESC",
            (session_id,),
        ).fetchall()

    def close(self) -> None:
        self.conn.close()


# --- Upload ----------------------------------------------------------------


def _store_and_check(
    store: Store,
    name: str,
    write_plain: Callable[[BinaryIO], None],
    recipient: str,
    expected: Callable[[], dict[str, tuple]],
) -> tuple[str, int]:
    """Upload one object, download it, decrypt it and compare every file."""

    one_time = OneTimeKey.like(recipient)
    with contextlib.closing(
        _Sealed(write_plain, [recipient, one_time.recipient])
    ) as sealed:
        store.put(name, sealed)
        sha256, size = sealed.sha256(), sealed.size
    with _opened(store.get(name), one_time.identity) as (plain, _, finish):
        seen = _read_members(plain)
        found = finish()
    if found != (sha256, size) or seen != expected():
        raise IntegrityError("The stored object differs from what was uploaded.")
    return sha256, size


def scan_members(
    selection: Selection, members: list[Member]
) -> tuple[str, dict[str, str]]:
    """Judge the session by its own text, before anything is sent; hash it too."""

    verdict, hashes = ALLOW, {}
    for member in members:
        with _open_source(member) as handle:
            reader = _HashingReader(handle)
            found = scan(selection.rules, selection.excluded_ids, file_chunks(reader))
            while reader.read(_CHUNK):
                pass
        hashes[member.name] = reader.digest.hexdigest()
        if found == EXCLUDED:
            return EXCLUDED, hashes
        verdict = found if found != ALLOW else verdict
    return verdict, hashes


def _intact(store: Store, name: str, cipher_sha256: str) -> bool:
    """Whether the bucket's object is the one checked before; ``Missing`` if gone."""

    digest = hashlib.sha256()
    for chunk in store.get(name):
        digest.update(chunk)
    return digest.hexdigest() == cipher_sha256


def _as_indexed(sha256: str, indexed: str | None) -> bool:
    """Compare with the index, whose older rows keep only 16 characters."""

    return len(indexed or "") in (16, 64) and sha256.startswith(indexed)


def _covers(row: sqlite3.Row, files: list[dict]) -> bool:
    """Whether an archived version already has every one of these files."""

    have = {r["name"]: r for r in json.loads(row["files"])}
    return all(
        f["name"] in have
        and all(
            f[key] == have[f["name"]][key]
            # Logpile's copy keeps the bytes, not the original's time and mode.
            for key in (
                ("sha256",) if f["from_copy"] else ("sha256", "mtime_ns", "mode")
            )
        )
        for f in files
    )


def _still_archived(store: Store, catalog: Catalog, rows: list[sqlite3.Row]) -> bool:
    """Whether one of these versions is there; look, unless a check passed here."""

    if any(row["state"] == "verified" for row in rows):
        return True
    for row in rows:
        try:
            passed = _intact(store, row["name"], row["cipher_sha256"])
        except Missing:
            passed = False
        catalog.checked(row["name"], passed)
        if passed:
            return True
    return False


def upload_session(
    store: Store,
    catalog: Catalog,
    unit: Unit,
    selection: Selection,
    recipient: str,
    settled_ns: int,
) -> str:
    """Archive one session and return what happened to it, in a few words."""

    members = session_members(unit)
    if max(m.mtime_ns for m in members) > settled_ns:
        return "not settled"
    main = Path(str(unit.main["source_path"]))
    indexed = {
        Path(str(s["source_path"])).relative_to(main.parent).as_posix(): s["file_hash"]
        for s in unit.members
    }
    mark = fingerprint(members, indexed)
    session_id = unit.main.session_id
    if _still_archived(store, catalog, catalog.marked(session_id, mark, recipient)):
        return "already archived"
    verdict = catalog.scanned(mark, selection.rules.digest)
    if verdict in (None, ALLOW):
        verdict, scanned = scan_members(selection, members)
        catalog.record_scan(mark, selection.rules.digest, verdict)
    if verdict != ALLOW:
        return f"left out after its text was checked ({verdict})"
    if any(
        m.from_copy and not _as_indexed(scanned[m.name], indexed.get(m.name))
        for m in members
    ):
        raise SourceChanged("Logpile's copy differs from the indexed original.")
    records = _file_records(members, scanned)
    # Claude Code removes old files and Logpile's copy takes their place.
    same = [
        row
        for row in catalog.find(session_id)
        if row["recipient"] == recipient and _covers(row, records)
    ]
    if _still_archived(store, catalog, same):
        for row in same:
            catalog.same(mark, row["name"])
        return "already archived"

    name = catalog.begin(unit, mark, recipient)
    meta = {
        "format": FORMAT,
        "session_id": session_id,
        "source": unit.main["source"],
        "source_path": str(main),
        "home": str(Path.home()),
        "stem": main.stem,
        "archived_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    hashes: dict[str, str] = {}

    def confirm() -> None:
        # What is sent must be what the text check read.
        if hashes != scanned or session_members(unit) != members:
            raise SourceChanged("A session changed during its upload.")

    def expected() -> dict[str, tuple]:
        want = {m.name: (m.size, hashes[m.name]) for m in members}
        data = _meta_bytes(meta, members, hashes)
        want[main.stem + META_SUFFIX] = (len(data), hashlib.sha256(data).hexdigest())
        return want

    writer = _session_writer(members, meta, hashes, confirm)
    sha256, size = _store_and_check(store, name, writer, recipient, expected)
    catalog.verified(name, sha256, size, records)
    return UPLOADED


def publish_catalog(store: Store, catalog: Catalog, recipient: str) -> int:
    """Store the new catalog rows, encrypted, so a new machine can find them.

    Each segment names the hash of the one before it. The newest hash, printed
    as HEAD, therefore pins every segment and every object's hash.
    """

    total = 0
    _check_parts(store, catalog)
    while segment := catalog.next_segment():
        data = "".join(line + "\n" for line in segment["lines"]).encode()
        member = f"catalog-{segment['number']:06d}.jsonl"
        sha256 = hashlib.sha256(data).hexdigest()
        name = f"{CATALOG_PREFIX}{segment['number']:06d}-{secrets.token_hex(8)}"
        catalog.sending(name, segment, sha256)

        def write(out: BinaryIO, member=member, data=data) -> None:
            with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                info = _tar_info(member, len(data), 0, 0o600)
                tar.addfile(info, io.BytesIO(data))

        want = {member: (len(data), sha256)}
        cipher, _ = _store_and_check(
            store, name, write, recipient, lambda want=want: want
        )
        catalog.listed(segment, name, cipher)
        total += len(segment["names"])
    return total


@dataclass
class PushResult:
    counts: Counter
    stopped: str | None = None
    unlisted: int = 0


@contextlib.contextmanager
def single_run(folder: Path) -> Iterator[None]:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ArchiveError("Another archive run is going.") from None
        yield


def _same_bucket(store: Store, catalog: Catalog) -> None:
    if (catalog.setting("place") or store.place) != store.place:
        raise ArchiveError("This catalog belongs to another bucket.")


def _check_parts(store: Store, catalog: Catalog) -> None:
    listed = {name for name, _ in store.sizes(CATALOG_PREFIX)}
    if listed:
        catalog.set("place", store.place)  # What is remembered is this bucket's.
    catalog.check_chain(listed)


def check_ready(store: Store, catalog: Catalog, recipient: str) -> None:
    """Everything that must hold before anything at all is written."""

    if catalog.setting("checked_recipient") != recipient:
        raise ArchiveError("The owner's key has not been proven here yet.")
    _same_bucket(store, catalog)
    _check_parts(store, catalog)


def push(
    store: Store,
    catalog: Catalog,
    selection: Selection,
    recipient: str,
    *,
    settle_days: float,
    still_allowed: Callable[[], bool],
    limit: int | None = None,
    catalog_every: int = 500,
    say: Callable[[str], None] = lambda _: None,
) -> PushResult:
    """Upload every settled session that is not archived yet.

    Interrupting this at any point is safe: a session counts as archived only
    once it has been downloaded, decrypted and compared, and the next run
    starts an unfinished one again. Nothing in the bucket is replaced or
    deleted, and nothing local is changed.
    """

    check_ready(store, catalog, recipient)
    catalog.set("place", store.place)
    result = PushResult(Counter())
    settled_ns = time.time_ns() - int(settle_days * 86_400 * 1_000_000_000)
    publish_catalog(store, catalog, recipient)
    failures = 0
    for unit in selection.allowed:
        if limit is not None and result.counts[UPLOADED] >= limit:
            result.stopped = "limit reached"
            break
        if not still_allowed():
            result.stopped = "the lists changed"
            break
        try:
            outcome = upload_session(
                store, catalog, unit, selection, recipient, settled_ns
            )
        except SourceChanged:
            outcome = "changed or unreadable"
        except IntegrityError:
            raise
        except sqlite3.Error:
            raise
        except Exception:
            outcome = "failed"
        result.counts[outcome] += 1
        if outcome == UPLOADED:
            failures = 0
            if result.counts[UPLOADED] % catalog_every == 0:
                publish_catalog(store, catalog, recipient)
                say(f"{result.counts[UPLOADED]} sessions uploaded and checked")
        elif outcome == "failed":
            failures += 1
            if failures == 3:
                result.stopped = "three uploads in a row failed"
                break
    try:
        publish_catalog(store, catalog, recipient)
    except IntegrityError:
        raise
    except Exception:
        result.stopped = result.stopped or "the catalog could not be stored"
    result.unlisted = len(catalog.unlisted())
    return result


def verify(
    store: Store, catalog: Catalog, sample: int | None, identity: bytes | None = None
) -> Counter:
    """Compare the bucket with the catalog; download ``sample`` objects (None: all).

    Without a key this proves the stored bytes are still those that were
    decrypted and compared at upload. With the owner's key it also opens each
    downloaded object and compares every file with the catalog. An object that
    fails is sent again by the next push. Until a good version replaces it, every
    later check tries it again and reports it again. The archive's own catalog
    is always checked in full, and what a new machine could not learn from it is
    reported too. Every failure is recorded at once, so a check that is stopped
    keeps what it found.
    """

    _same_bucket(store, catalog)
    if identity and recipient_of(identity) != catalog.setting("checked_recipient"):
        raise ArchiveError("That is not this archive's key.")
    stored = dict(store.sizes(SESSION_PREFIX))
    rows = catalog.conn.execute(
        "SELECT * FROM objects WHERE state != 'uploading'"
    ).fetchall()
    counts: Counter = Counter()
    good, again, bad = [], [], []

    def fail(row: sqlite3.Row, reason: str) -> None:
        catalog.checked(row["name"], False)
        bad.append((row, reason))

    for row in rows:
        size = stored.pop(row["name"], None)
        if size == row["cipher_size"]:
            counts["listed"] += 1
        if size not in (None, row["cipher_size"]):
            fail(row, "wrong size")
        elif size is None or row["state"] == "failed":
            again.append(row)  # Ask for it by name before believing it is gone.
        else:
            good.append(row)
    counts["unfinished leftovers"] = len(stored)
    if sample is not None and sample < len(good):
        good = random.SystemRandom().sample(good, sample)
    for row in [*again, *good]:
        try:
            if identity:
                _open_archived(store, row, identity)
            elif not _intact(store, row["name"], row["cipher_sha256"]):
                raise IntegrityError("The stored object has changed.")
        except Missing:
            fail(row, "missing")
        except IntegrityError:
            fail(row, "downloaded and different")
        else:
            counts["opened and equal" if identity else "downloaded and equal"] += 1
            catalog.checked(row["name"], True)
    for row, reason in bad:
        replaced = any(
            other["state"] == "verified" and _covers(other, json.loads(row["files"]))
            for other in catalog.find(row["session_id"])
        )
        counts["failed earlier, replaced since" if replaced else reason] += 1
    _verify_segments(store, catalog, identity, counts)
    return counts


def _verify_segments(
    store: Store, catalog: Catalog, identity: bytes | None, counts: Counter
) -> None:
    for part in catalog.conn.execute(
        "SELECT * FROM segments WHERE state IN ('stored', 'damaged')"
    ).fetchall():
        try:
            if identity:
                read = _read_segment(store, part["name"], identity)
                same = (read.cipher_sha256, read.number, read.sha256) == (
                    part["cipher_sha256"],
                    part["number"],
                    part["sha256"],
                )
            else:
                same = _intact(store, part["name"], part["cipher_sha256"])
            found = "equal" if same else "damaged"
        except Missing:
            found = "missing"
        except UnreadablePart as exc:
            if exc.cipher == part["cipher_sha256"]:
                raise  # The bytes are right, so this key or version is wrong.
            found = "damaged"
        catalog.part_checked(part["name"], found == "equal")
        counts[f"catalog parts {found}"] += 1
    if listed := {name for name, _ in store.sizes(CATALOG_PREFIX)}:
        catalog.set("place", store.place)
        catalog.notice(listed)
    counts["catalog parts unknown here"] = len(catalog.segment_names("unread"))
    counts["catalog gaps"] = int(catalog.has_gaps())
    counts["not in the stored catalog yet"] = len(catalog.unlisted())


# --- Recovery --------------------------------------------------------------


def _open_archived(
    store: Store,
    row: sqlite3.Row,
    identity: bytes,
    keep: Callable | None = None,
) -> None:
    """Open one object and compare it with its catalog row.

    ``IntegrityError`` means the bucket's bytes are not the ones archived. Any
    other ``ArchiveError`` means they are, but this key does not open them.
    """

    stem = PurePosixPath(row["source_path"]).stem
    kept = _Kept()

    def sink(name: str) -> BinaryIO | None:
        if name == stem + META_SUFFIX:
            return kept
        return keep(name) if keep else None

    with _opened(store.get(row["name"]), identity) as (plain, received, finish):
        try:
            seen = _read_members(plain, sink)
            finish()
        except ArchiveError:
            if received()[0] == row["cipher_sha256"]:
                raise
            seen = {}
        sha256, _ = received()
    if sha256 != row["cipher_sha256"] or not seen.pop(stem + META_SUFFIX, None):
        raise IntegrityError("The stored object is not the one that was archived.")
    want = {r["name"]: (r["size"], r["sha256"]) for r in json.loads(row["files"])}
    meta = json.loads(kept.getvalue())
    if seen != want or meta["session_id"] != row["session_id"]:
        raise IntegrityError("The stored files differ from the catalog.")


class _Kept(io.BytesIO):
    def close(self) -> None:
        """Stay readable after the reader is done with it."""


@dataclass(frozen=True)
class Rebuilt:
    sessions: int
    head: str
    set_aside: int  # Parts this key does not open, or that are not catalog parts.
    broken: bool  # Parts are missing, damaged or contradict each other.
    other_version: int = 0  # Those set aside that another Logpile wrote.
    missing: int = 0  # Known objects that the bucket does not list.
    unnamed: int = 0  # Objects that no part names: cut-off uploads, or a lost part.


@dataclass(frozen=True)
class Segment:
    name: str
    number: int
    previous: str
    sha256: str
    cipher_sha256: str
    rows: list[dict]


def _read_segment(store: Store, name: str, identity: bytes) -> Segment:
    """Read one part, or say what came instead. Downloads it once."""

    kept = _Kept()
    with _opened(store.get(name), identity) as (plain, received, finish):
        try:
            seen = _read_members(plain, lambda _name: kept)
            finish()
        except TransferError:
            raise
        except ArchiveError:
            seen = {}
        cipher, _ = received()
    try:
        ((_, sha256),) = seen.values()
        first, *rows = [json.loads(line) for line in kept.getvalue().splitlines()]
        other_version = first["format"] != FORMAT
        number, previous = int(first["segment"]), str(first["previous"])
        # A part under another part's name is not the one that belongs there.
        fits = (
            number == _part_number(name)
            and first["rows"] == len(rows)
            and all(set(row) == set(_ROW) for row in rows)
        )
    except (ValueError, KeyError, TypeError):
        raise UnreadablePart("That is not a catalog part.", cipher) from None
    if other_version:
        raise UnreadablePart(
            "Another version of Logpile wrote that catalog part.", cipher, True
        )
    if not fits:
        raise UnreadablePart("That is not a catalog part.", cipher)
    return Segment(name, number, previous, sha256, cipher, rows)


def rebuild_catalog(
    store: Store, catalog: Catalog, identity: bytes, head: str | None = None
) -> Rebuilt:
    """Learn what the archive holds from its encrypted catalog segments.

    Everything readable is loaded, so one damaged or foreign object never
    stands between the owner and the rest. Gaps are reported, and stop later
    uploads but not restores. What is read is added to what this machine knew.
    A request that fails stops the rebuild and changes nothing. A rebuild that
    is refused still records which known parts came back changed.
    """

    _same_bucket(store, catalog)
    loaded: list[Segment] = []
    aside: dict[str, UnreadablePart] = {}
    listed = [name for name, _ in store.sizes(CATALOG_PREFIX)]
    for name in listed:
        try:
            loaded.append(_read_segment(store, name, identity))
        except UnreadablePart as exc:
            aside[name] = exc
    catalog.parts_came(
        {part.name: part.cipher_sha256 for part in loaded}
        | {name: exc.cipher for name, exc in aside.items()}
    )
    other_version = sum(exc.other_version for exc in aside.values())
    if other_version and not loaded:
        raise ArchiveError("Another version of Logpile wrote the archive's catalog.")
    if aside and not loaded:
        raise ArchiveError(
            "Nothing in the archive's catalog could be read with this key."
        )
    if head is not None:
        number, _, start = head.strip().removeprefix("HEAD ").partition(" ")
        if not number.isdigit() or len(start) < 16:
            raise ArchiveError("--head is a number and at least 16 characters.")
        if not any(
            part.number == int(number) and part.sha256.startswith(start)
            for part in loaded
        ):
            raise IntegrityError("The archive lacks the catalog part you noted.")
    there = dict(store.sizes(SESSION_PREFIX))
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        catalog.learn(loaded, list(aside))
        sizes = catalog.object_sizes()
        missing = [name for name, size in sizes.items() if there.get(name) != size]
        # Look again before calling these archived, whatever was seen earlier.
        catalog.conn.executemany(
            "UPDATE objects SET state = 'unchecked' "
            "WHERE name = ? AND state = 'verified'",
            [(name,) for name in missing],
        )
        catalog.set("place", store.place)
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise
    damaged = catalog.segment_names("damaged")
    unseen = catalog.segment_names("stored") - set(listed)
    return Rebuilt(
        sessions=len(sizes),
        head="{} {}".format(*catalog.chain()),
        set_aside=len(aside),
        broken=bool(
            damaged or unseen or catalog.segment_names("unread") or catalog.has_gaps()
        ),
        other_version=other_version,
        missing=len(missing),
        unnamed=len(there.keys() - sizes.keys()),
    )


def _part_number(name: str) -> int:
    """The place in the chain that a catalog part's name claims, or 0."""

    found = re.fullmatch(r"([0-9]{6,})-[0-9a-f]{16}", name.removeprefix(CATALOG_PREFIX))
    return int(found[1]) if found else 0


def restore_session(
    store: Store,
    catalog: Catalog,
    session_id: str,
    identity: bytes,
    *,
    dest: Path | None = None,
    version: int = 1,
) -> Path:
    """Bring one session back exactly. Never replaces an existing file.

    ``version`` 1 is the newest. An older one can hold files that were already
    gone from this machine when the newest was stored.
    """

    rows = catalog.find(session_id)
    if not rows:
        raise ArchiveError("That session is not in the archive's catalog.")
    if not 1 <= version <= len(rows):
        raise ArchiveError(f"That session has {len(rows)} archived version(s).")
    row = rows[version - 1]
    original = PurePosixPath(row["source_path"])
    records = {_safe_name(r["name"]): r for r in json.loads(row["files"])}
    if dest is not None:
        # The owner chose this folder, so a link in its own path is followed
        # (a Mac's /tmp is one). Below it, no link is.
        dest = dest.resolve()
        dest.mkdir(parents=True, exist_ok=True)
        anchor = base = folder = dest
    elif row["home"] and original.is_relative_to(row["home"]):
        anchor = Path.home()
        inside = original.parent.relative_to(row["home"])
        base = anchor / inside
        folder = _existing_parent(anchor.joinpath(*inside.parts[:1]))
    else:
        raise ArchiveError("That session lay outside the home folder; use --to.")
    _folders(anchor, [base / name for name in records], create=False)
    scratch = Path(tempfile.mkdtemp(prefix=".logpile-restore-", dir=folder))
    try:

        def keep(name: str) -> BinaryIO:
            path = scratch / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            return os.fdopen(os.open(path, flags, 0o600), "wb")

        _open_archived(store, row, identity, keep)
        for name, record in records.items():
            path = scratch / name
            os.chmod(path, record["mode"] & 0o777)
            os.utime(path, ns=(record["mtime_ns"], record["mtime_ns"]))
        _place(scratch, records, original.name, anchor, base)
        return base / original.name
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _existing_parent(folder: Path) -> Path:
    while not folder.is_dir():
        folder = folder.parent
    return folder


def _folders(anchor: Path, files: Iterable[Path], *, create: bool) -> None:
    """Check, or make, every folder between ``anchor`` and these files."""

    for folder in sorted({path.parent for path in files}):
        step = anchor
        for part in folder.relative_to(anchor).parts:
            step /= part
            if part == ".." or step.is_symlink():
                raise ArchiveError("A folder on the way is a link; use --to.")
            if create:
                step.mkdir(exist_ok=True)


def _holds(path: Path, record: dict) -> bool:
    """Whether ``path`` already is this archived file, from an earlier try."""

    if path.is_symlink() or not path.is_file():
        return False
    info = path.stat()
    if (info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode)) != (
        record["size"],
        record["mtime_ns"],
        record["mode"] & 0o777,
    ):
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == record["sha256"]


def _place(
    scratch: Path, records: dict, transcript: str, anchor: Path, base: Path
) -> None:
    """Hard-link verified files into place; undo everything on a clash."""

    if os.path.lexists(base / transcript):
        raise ArchiveError("That session is already there; left alone.")
    # A restore that was cut off left some of the same files behind.
    todo = [name for name, r in records.items() if not _holds(base / name, r)]
    if any(os.path.lexists(base / name) for name in todo):
        raise ArchiveError("A different file already exists there; left alone.")
    placed: list[Path] = []
    try:
        # The transcript goes last, so a session never appears half restored.
        for name in sorted(todo, key=lambda item: (item == transcript, item)):
            path = base / name
            _folders(anchor, [path], create=True)
            os.link(scratch / name, path)
            placed.append(path)
    except (OSError, ArchiveError):
        for path in placed:
            path.unlink(missing_ok=True)
        raise ArchiveError("The session could not be put back; nothing kept.") from None
