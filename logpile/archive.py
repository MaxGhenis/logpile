"""Encrypted, resumable archive of whole agent sessions in private object storage.

A stored version of a session is two objects, each written once::

    sessions/ID/data            a tar of the transcript and its side folder
    sessions/ID/record-SHA256   what that is, named by its own encrypted bytes

Both are compressed with zstd and encrypted with age before a byte leaves the
machine. Someone with the owner's key needs no Logpile to open one::

    age -d -i key.age OBJECT | zstd -d | tar -xpf -

What the bucket holds is what one complete listing shows. No object has an
order, a number or a link to another session, so a stop, a lost object or a
second machine can never break more than the one version it touches. The data
ends with what its record says, so a lost record can be made again.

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

from .archive_policy import (
    ALLOW,
    MARKED,
    PolicyError,
    Selection,
    Unit,
    is_transcript,
    scan,
    worst,
)

PREFIX = "archive/v1/"
SESSION_PREFIX = f"{PREFIX}sessions/"
RECOVERY_PREFIX = f"{PREFIX}recovery/"
META_SUFFIX = ".logpile-archive.json"
RECORD = "record.json"
FORMAT = 3  # Drafts wrote 1 and 2; no archive of those formats exists.
TRIAL = 25
UPLOADED = "uploaded"
UNREAD = "gone, changing or unreadable here"
RESTORED = "restored"
PRESENT = "already there"
OLDER = "restored in an older version, because the newer one is damaged or gone"
# What makes a check fail.
DAMAGED = "damaged or gone"
UNKNOWN = "unknown here"
SILENT = "no answer"
UNSAVED = "recovery files without an equal copy in the bucket"
MISTAKEN = "known wrongly here"
UNLEARNED = "rebuilds that didn't read everything"
BAD = (DAMAGED, UNKNOWN, SILENT, UNSAVED, MISTAKEN)
NOTHING = (
    "This machine knows no stored session, so there is nothing to do. "
    "If there are some, run 'archive rebuild'."
)
# How the last rebuild here ended; nothing goes up after an unfinished one.
UNFINISHED = "unfinished"
INCOMPLETE = "something gave no answer"
_CHUNK = 1024 * 1024
_CLASSIC = re.compile(r"age1[02-9ac-hj-np-z]{58}")
_POST_QUANTUM = re.compile(r"age1pq1[02-9ac-hj-np-z]{1900,2000}")
_SECRET = re.compile(rb"^AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]+$", re.MULTILINE)
_AGE_HEADER = b"age-encryption.org/v1\n"
_ARMOR = b"-----BEGIN AGE ENCRYPTED FILE-----"
_STORED = re.compile(r"(?P<id>[0-9a-f]{32})/(?:data|record-(?P<sha256>[0-9a-f]{64}))")
_FILE_FACTS = {"name", "size", "mtime_ns", "mode", "sha256", "from_copy"}
_FACTS = {
    *("format", "id", "session_id", "source", "source_path", "home", "stem"),
    *("archived_at", "files", "sha256", "size"),
}


class ArchiveError(RuntimeError):
    """An archive step failed. Messages never include paths or session names."""


class IntegrityError(ArchiveError):
    """What came back is not what was sent. The run must stop."""


class TransferError(ArchiveError):
    """The bucket did not answer in full. That says nothing about what it holds."""


class Silence(TransferError):
    """The whole bucket gives no answer, so nothing more is worth asking for."""


class Missing(TransferError):
    """The bucket says it holds no such object."""


class Unreadable(ArchiveError):
    """What came back is whole, but this archive's key can't make sense of it."""


class Contradiction(ArchiveError):
    """The stored bytes are the right ones, and say something else than the catalog."""

    def __init__(self) -> None:
        super().__init__(
            "What this machine noted about a stored session isn't what the session "
            "itself says. Run 'archive rebuild', which asks the session. If that can't "
            "open it, this version is lost."
        )


class AlreadyThere(ArchiveError):
    """Exactly what was to be restored is in its place."""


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


def recovery_files(recipient: str, sealed_key: bytes, note: bytes) -> dict[str, bytes]:
    """What must lie beside the archive, by name, to open it elsewhere."""

    if _SECRET.search(sealed_key) or not sealed_key.startswith(_ARMOR):
        raise ArchiveError("The key file has no passphrase; not sent.")
    readme = f"README-{hashlib.sha256(note).hexdigest()[:8]}.txt"
    return {readme: note, key_file_name(recipient): sealed_key}


def lost_recovery(
    store: Store, files: dict[str, bytes], patience: Patience
) -> list[str]:
    """The files without an equal copy in the bucket."""

    listed = sorted(name for name, _ in store.sizes(RECOVERY_PREFIX))
    lost = []
    for name, data in files.items():
        stem = RECOVERY_PREFIX + name.rpartition(".")[0]
        for copy in listed:
            if copy.startswith(stem):
                with patience.asking(), contextlib.suppress(Missing):
                    if b"".join(store.get(copy)) == data:
                        break
        else:
            lost.append(name)
    return lost


def store_recovery(store: Store, files: dict[str, bytes], patience: Patience) -> None:
    """Keep the passphrase-sealed key and the instructions beside the archive.

    Each copy gets a random ending, so none can replace one that the bucket
    didn't show.
    """

    for name in lost_recovery(store, files, patience):
        stem, _, kind = name.rpartition(".")
        free = f"{RECOVERY_PREFIX}{stem}-{secrets.token_hex(4)}.{kind}"
        store.put(free, io.BytesIO(files[name]))
        if b"".join(store.get(free)) != files[name]:
            raise IntegrityError("The bucket did not keep a recovery file as sent.")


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
            raise ArchiveError(
                "The key file could not be opened. Either the ten words were wrong, or "
                "this copy of the file is damaged or another key's."
            )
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


# --- What the bucket shows -------------------------------------------------


@dataclass
class Listing:
    """What one complete listing showed.

    It is believed about what it shows, never about what it leaves out: before
    anything counts as gone, the bucket is asked for that object by name.
    """

    data: dict[str, int]  # The size of each version's data, by ID.
    records: dict[str, set[str]]  # The names of each version's records, by ID.
    strange: int  # Names of no kind that this archive uses.

    def ids(self) -> set[str]:
        return self.data.keys() | self.records.keys()


def read_listing(store: Store) -> Listing:
    """List every stored version, or raise: a listing cut short is no answer."""

    listing = Listing({}, {}, 0)
    for name, size in store.sizes(SESSION_PREFIX):
        found = _STORED.fullmatch(name.removeprefix(SESSION_PREFIX))
        if found is None:
            listing.strange += 1
        elif found["sha256"]:
            listing.records.setdefault(found["id"], set()).add(name)
        else:
            listing.data[found["id"]] = size
    return listing


def _data_name(version_id: str) -> str:
    return f"{SESSION_PREFIX}{version_id}/data"


# --- The local catalog -----------------------------------------------------

_CATALOG_SQL = """
CREATE TABLE versions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    facts TEXT NOT NULL,  -- What the version is, as its record says.
    record TEXT,          -- The record sent for it. NULL: send one.
    read_back TEXT        -- When its data last came back equal. NULL: look first.
);
CREATE INDEX versions_session ON versions(session_id);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass(frozen=True)
class Version:
    """One stored version of a session."""

    facts: dict
    record: str | None
    read_back: str | None

    @property
    def id(self) -> str:
        return self.facts["id"]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class Catalog:
    """What this machine knows of the archive. ``rebuild`` can make it again."""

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

    def set(self, **values: str) -> None:
        """Save these settings, all of them or none."""

        self.conn.execute(
            f"INSERT INTO settings VALUES {', '.join(['(?, ?)'] * len(values))} "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [text for pair in values.items() for text in pair],
        )

    def add(
        self, facts: dict, *, record: str | None = None, read_back: str | None = None
    ) -> None:
        about = facts["id"], facts["session_id"], _canonical(facts).decode()
        self.conn.execute(
            "INSERT INTO versions VALUES (?, ?, ?, ?, ?)", (*about, record, read_back)
        )

    def looked(self, version_id: str, equal: bool) -> None:
        """Keep what a download of the data showed. Nothing else may change it."""

        self.conn.execute(
            "UPDATE versions SET read_back = ? WHERE id = ?",
            (_now() if equal else None, version_id),
        )

    def set_record(self, version_id: str, name: str | None) -> None:
        self.conn.execute(
            "UPDATE versions SET record = ? WHERE id = ?", (name, version_id)
        )

    def ids(self) -> list[str]:
        return [row["id"] for row in self.conn.execute("SELECT id FROM versions")]

    def sessions(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT session_id FROM versions")
        return sorted(row["session_id"] for row in rows)

    def get(self, version_id: str) -> Version:
        return self._versions("id = ?", version_id)[0]

    def find(self, session_id: str) -> list[Version]:
        """A session's versions, newest first, whatever was found out about them."""

        return sorted(
            self._versions("session_id = ?", session_id),
            key=lambda version: (version.facts["archived_at"], version.id),
            reverse=True,
        )

    def _versions(self, where: str, value: str) -> list[Version]:
        rows = self.conn.execute(f"SELECT * FROM versions WHERE {where}", (value,))
        return [
            Version(json.loads(row["facts"]), row["record"], row["read_back"])
            for row in rows
        ]

    def held(self) -> tuple[int, int]:
        """How many sessions and versions this machine knows of."""

        return tuple(
            self.conn.execute(
                "SELECT COUNT(DISTINCT session_id), COUNT(*) FROM versions"
            ).fetchone()
        )

    # A row changes only to what the version's own data says. One that turned out
    # wrong is listed here, and counts for nothing until its data has told a rebuild
    # what it is.

    def mistaken(self) -> list[str]:
        """The versions of which this machine noted what they themselves deny."""

        return json.loads(self.setting("mistaken") or "[]")

    def set_mistaken(self, version_id: str, wrong: bool = True) -> None:
        if wrong:
            self.looked(version_id, False)
        others = set(self.mistaken()) - {version_id}
        self.set(
            mistaken=json.dumps(sorted(others | ({version_id} if wrong else set())))
        )

    def correct(self, facts: dict, record: str | None) -> None:
        """Note what a version's data, just read, says that it is."""

        self.conn.execute(
            "UPDATE versions SET session_id = ?, facts = ?, record = ?, read_back = ? "
            "WHERE id = ?",
            (
                *(facts["session_id"], _canonical(facts).decode()),
                *(record, _now(), facts["id"]),
            ),
        )

    # The trial: a fixed list of sessions. Until the owner's key has opened all
    # of them, no other session goes up. One row, so it changes as a whole.

    def trial(self) -> list[str] | None:
        """The sessions on trial; empty once it is passed, None before it began."""

        found = self.setting("trial")
        return None if found is None else json.loads(found)

    def start_trial(self, sessions: list[str]) -> None:
        if not sessions:
            raise ArchiveError("No session is ready to go up.")
        self.set(trial=json.dumps(sessions))

    def pass_trial(self) -> None:
        self.set(trial="[]")

    def close(self) -> None:
        self.conn.close()


# --- Records ---------------------------------------------------------------


def _canonical(facts: dict) -> bytes:
    return json.dumps(facts, sort_keys=True).encode()


def _sound_facts(data: bytes, version_id: str) -> dict:
    """Read what a record says, if it is one of this format and for this ID."""

    try:
        facts = json.loads(data)
        sound = (
            facts["format"] == FORMAT
            and facts["id"] == version_id
            and facts.keys() == _FACTS
            and all(record.keys() == _FILE_FACTS for record in facts["files"])
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        sound = False
    if not sound:
        raise Unreadable("That is not a record of this archive.")
    return facts


def _read_record(store: Store, name: str, identity: bytes) -> dict:
    """Open one record. Its name holds its hash, so a mixed-up copy is noticed."""

    kept = _Kept()
    with _opened(store.get(name), identity) as (plain, received, finish):
        try:
            seen = _read_members(plain, lambda _name: kept)
            finish()
        except TransferError:
            raise
        except ArchiveError:
            seen = {}
        sha256, _ = received()
    named = _STORED.fullmatch(name.removeprefix(SESSION_PREFIX))
    if sha256 != named["sha256"] or seen.keys() != {RECORD}:
        raise Unreadable("That is not a record this key opens.")
    return _sound_facts(kept.getvalue(), named["id"])


def _send_record(
    store: Store, catalog: Catalog, facts: dict, recipient: str, listing: Listing
) -> None:
    """Store what a version is, beside its data, and read it back."""

    data = _canonical(facts)

    def write(out: BinaryIO) -> None:
        with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(_tar_info(RECORD, len(data), 0, 0o600), io.BytesIO(data))

    one_time = OneTimeKey.like(recipient)
    with contextlib.closing(_Sealed(write, [recipient, one_time.recipient])) as sealed:
        cipher = sealed.read()
        name = f"{SESSION_PREFIX}{facts['id']}/record-{sealed.sha256()}"
    # Noted first. If this stops here, the next run finds the record or sends one.
    catalog.set_record(facts["id"], name)
    store.put(name, io.BytesIO(cipher))
    try:
        came = _read_record(store, name, one_time.identity)
    except Unreadable:
        came = None
    if came != facts:
        catalog.set_record(facts["id"], None)
        raise IntegrityError("The stored record differs from what was uploaded.")
    listing.records.setdefault(facts["id"], set()).add(name)


def _record_there(store: Store, version: Version, listing: Listing) -> bool:
    """Whether the version's record is stored; ask for one that isn't listed."""

    if version.record is None:
        return False
    if version.record in listing.records.get(version.id, ()):
        return True
    return _intact(store, version.record, version.record.rpartition("-")[2])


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
    with _opened(store.get(name), one_time.identity) as (plain, received, finish):
        try:
            seen = _read_members(plain)
            finish()
        except ArchiveError:
            if received() == (sha256, size):
                raise
            seen = {}  # Other bytes came back, so it's no wonder.
        found = received()
    if found != (sha256, size) or seen != expected():
        raise IntegrityError("The stored object differs from what was uploaded.")
    return sha256, size


def hash_members(members: list[Member]) -> dict[str, str]:
    """Read a session's files, on this machine only, to know them by content."""

    hashes = {}
    for member in members:
        with _open_source(member) as handle:
            hashes[member.name] = hashlib.file_digest(handle, "sha256").hexdigest()
    return hashes


def scan_members(
    selection: Selection, members: list[Member]
) -> tuple[str, dict[str, str], list[Member]]:
    """Judge the session by its own text, before anything is sent; hash it too.

    Returns also the files with a privacy marker. So each file is read, even if
    an earlier one keeps the session here.
    """

    verdict, hashes, marked = ALLOW, {}, []
    for member in members:
        with _open_source(member) as handle:
            reader = _HashingReader(handle)
            found = scan(selection.rules, selection.excluded_ids, member.name, reader)
            while reader.read(_CHUNK):
                pass
        hashes[member.name] = reader.digest.hexdigest()
        if found == MARKED:
            marked.append(member)
        verdict = worst(verdict, found)
    return verdict, hashes, marked


def _asked(question: Callable[..., bool], *about) -> bool:
    """Ask this machine's rules about a session's files as they are now."""

    try:
        return question(*about)
    except OSError:
        raise SourceChanged("A session changed after it was chosen.") from None


def _came(store: Store, name: str) -> tuple[str, int]:
    """The SHA-256 and size of an object, by a download."""

    digest, size = hashlib.sha256(), 0
    for chunk in store.get(name):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _intact(store: Store, name: str, sha256: str) -> bool:
    """Download an object and compare it. A download that fails is no answer."""

    try:
        return _came(store, name)[0] == sha256
    except Missing:
        return False


def _as_indexed(sha256: str, indexed: str | None) -> bool:
    """Compare with the index, whose older rows keep only 16 characters."""

    return len(indexed or "") in (16, 64) and sha256.startswith(indexed)


def _check_copies(unit: Unit, members: list[Member], hashes: dict[str, str]) -> None:
    """Refuse a copy of Logpile's that isn't what the index says of the original."""

    folder = Path(str(unit.main["source_path"])).parent
    indexed = {
        Path(str(s["source_path"])).relative_to(folder).as_posix(): s["file_hash"]
        for s in unit.members
    }
    if any(
        m.from_copy and not _as_indexed(hashes[m.name], indexed.get(m.name))
        for m in members
    ):
        raise SourceChanged("Logpile's copy differs from the indexed original.")


def _covers(version: Version, files: list[dict]) -> bool:
    """Whether a stored version already has every one of these files."""

    have = {r["name"]: r for r in version.facts["files"]}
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


def _settled(catalog: Catalog, version: Version) -> bool:
    """Whether a good version has the names and bytes of one that isn't good."""

    want = {(r["name"], r["sha256"]) for r in version.facts["files"]}
    return any(
        other.read_back
        and want <= {(r["name"], r["sha256"]) for r in other.facts["files"]}
        for other in catalog.find(version.facts["session_id"])
    )


def _look(
    store: Store,
    catalog: Catalog,
    version: Version,
    identity: bytes | None = None,
    keep: Callable | None = None,
) -> bool:
    """Download a known version's data, compare it, and save the answer at once.

    Every such download goes through here. With the key, the data is opened too,
    and ``keep`` may copy its files. Right bytes that this key doesn't open say
    nothing about the version. Nor do they, without the key, about one that was
    noted wrongly.
    """

    if identity is None and version.id in catalog.mistaken():
        return False
    try:
        if identity is None:
            sha256, size = _came(store, _data_name(version.id))
            equal = sha256 == version.facts["sha256"]
            if equal and size != version.facts["size"]:
                raise Contradiction
        else:
            _open_archived(store, version.facts, identity, keep)
            equal = True
    except (Missing, IntegrityError):
        equal = False
    except TransferError:
        catalog.looked(version.id, False)
        raise
    except Contradiction:
        catalog.set_mistaken(version.id)
        raise
    catalog.looked(version.id, equal)
    return equal


def _seems_there(version: Version, listing: Listing) -> bool:
    """Whether a version was good at the last look and is listed as it was."""

    return bool(
        version.read_back and listing.data.get(version.id) == version.facts["size"]
    )


def _still_there(
    store: Store,
    catalog: Catalog,
    versions: list[Version],
    listing: Listing,
    patience: Patience,
) -> bool:
    """Whether one of these versions is good; look where that isn't known."""

    if any(_seems_there(version, listing) for version in versions):
        return True
    for version in versions:
        with patience.asking(), contextlib.suppress(Contradiction):
            if _look(store, catalog, version):
                return True
    return False


def upload_session(
    store: Store,
    catalog: Catalog,
    unit: Unit,
    selection: Selection,
    recipient: str,
    settled_ns: int,
    listing: Listing,
    patience: Patience,
) -> str:
    """Archive one session and return what happened to it, in a few words."""

    members = session_members(unit)
    if max(m.mtime_ns for m in members) > settled_ns:
        return "not settled"
    if not _asked(selection.keeper.may_read, unit, members):
        return KEPT_HERE
    hashes = hash_members(members)
    main = Path(str(unit.main["source_path"]))
    _check_copies(unit, members, hashes)
    files = _file_records(members, hashes)
    # Claude Code removes old files and Logpile's copy takes their place, so a
    # stored version may hold more than what is left here.
    known = catalog.find(unit.main.session_id)
    same = [version for version in known if _covers(version, files)]
    if _still_there(store, catalog, same, listing, patience):
        return "already archived"
    verdict, scanned, marked = scan_members(selection, members)
    if verdict == MARKED:
        by_hand = any(_released(unit, member) for member in marked)
        return RELEASED if by_hand else "left out for a privacy marker"
    if verdict != ALLOW:
        return f"left out after its text was checked ({verdict})"
    if scanned != hashes:
        raise SourceChanged("A session file is still changing.")
    if not _asked(selection.keeper.may_send, unit, members, hashes):
        return KEPT_HERE

    meta = {
        "format": FORMAT,
        "id": secrets.token_hex(16),
        "session_id": unit.main.session_id,
        "source": unit.main["source"],
        "source_path": str(main),
        "home": str(Path.home()),
        "stem": main.stem,
        "archived_at": _now(),
    }
    sent: dict[str, str] = {}

    def confirm() -> None:
        # What is sent must be what the text check read.
        if sent != scanned or session_members(unit) != members:
            raise SourceChanged("A session changed during its upload.")

    def expected() -> dict[str, tuple]:
        want = {m.name: (m.size, sent[m.name]) for m in members}
        data = _meta_bytes(meta, members, sent)
        want[main.stem + META_SUFFIX] = (len(data), hashlib.sha256(data).hexdigest())
        return want

    writer = _session_writer(members, meta, sent, confirm)
    sha256, size = _store_and_check(
        store, _data_name(meta["id"]), writer, recipient, expected
    )
    facts = {
        **meta,
        "files": _file_records(members, sent),
        "sha256": sha256,
        "size": size,
    }
    catalog.add(facts, read_back=_now())
    listing.data[meta["id"]] = size
    _send_record(store, catalog, facts, recipient, listing)
    return UPLOADED


def _released(unit: Unit, member: Member) -> bool:
    """Whether its owner made the session that this file belongs to visible.

    Nobody did that for a transcript that the index doesn't know. Any other file
    is a part of the main session.
    """

    owner = unit.session_of(member.path, member.from_copy)
    if owner is None and not is_transcript(member.name):
        owner = unit.main
    return owner is not None and owner["visibility_source"] == "manual"


KEPT_HERE = "left out by this machine's own rules"
RELEASED = "left out for a privacy marker, though its owner made it visible"
TIRED = "three uploads in a row failed"


@dataclass
class PushResult:
    counts: Counter
    stopped: str | None = None
    trial: int = 0  # Sessions on trial.
    good: int = 0  # Those with a good version.
    stuck: int = 0  # Those whose versions are all damaged or gone.

    @property
    def clean(self) -> bool:
        return not (
            self.stopped
            or any(self.counts[bad] for bad in ("failed", UNREAD, SILENT))
            or (self.trial and (self.stuck or not self.good))
        )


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


def _key_known(store: Store, recipient: str) -> bool:
    """Whether the bucket names this key; refuse one that it doesn't know."""

    keys = recovery_keys(store).keys()
    known = Path(key_file_name(recipient)).stem in keys
    if keys and not known:
        raise ArchiveError("The archive has another key than this one.")
    return known


def recovery_keys(store: Store) -> dict[str, list[str]]:
    """The bucket's key files, by the key they are named after."""

    keys: dict[str, list[str]] = {}
    for name, _ in sorted(store.sizes(RECOVERY_PREFIX)):
        if name.endswith(".age"):
            keys.setdefault(Path(name).stem.partition("-")[0], []).append(name)
    return keys


def check_ready(store: Store, catalog: Catalog, recipient: str) -> Listing:
    """Everything that must hold before anything is written to the bucket."""

    if catalog.setting("rebuild") == UNFINISHED:
        raise ArchiveError("A rebuild has not finished here. Run 'archive rebuild'.")
    if catalog.setting("checked_recipient") != recipient:
        raise ArchiveError("The owner's key has not been proven here yet.")
    _same_bucket(store, catalog)
    _key_known(store, recipient)
    listing = read_listing(store)
    if catalog.setting("place") is None and listing.ids():
        raise ArchiveError(
            "The bucket holds an archive that this machine doesn't know. "
            "Run 'archive rebuild'."
        )
    catalog.set(place=store.place)
    return listing


def choose_trial(
    store: Store,
    catalog: Catalog,
    selection: Selection,
    settled_ns: int,
    listing: Listing,
    patience: Patience,
) -> list[str]:
    """The next sessions that could go up now. Sends nothing.

    The first trial begins at the start of the plan, and each new one goes on
    after the last one's sessions, so every session has its turn. One of the last
    trial without a good version waits, whatever the reason, so it can't hold up
    this one as well. Such sessions are chosen only if there are no others.
    """

    before = set(catalog.trial() or ())
    places = [
        place
        for place, unit in enumerate(selection.allowed, 1)
        if unit.main.session_id in before
    ]
    start = max(places, default=0)
    chosen: list[str] = []
    waiting: list[str] = []
    for unit in [*selection.allowed[start:], *selection.allowed[:start]]:
        if len(chosen) == TRIAL:
            break
        session_id = unit.main.session_id
        try:
            members = session_members(unit)
            if max(m.mtime_ns for m in members) > settled_ns:
                continue
            if not selection.keeper.may_read(unit, members):
                continue
            verdict, hashes, _ = scan_members(selection, members)
            if verdict != ALLOW:
                continue
            if not selection.keeper.may_send(unit, members, hashes):
                continue
            _check_copies(unit, members, hashes)
        except (SourceChanged, OSError):
            continue
        waits = session_id in before and not _still_there(
            store, catalog, catalog.find(session_id), listing, patience
        )
        (waiting if waits else chosen).append(session_id)
    return chosen or waiting


def push(
    store: Store,
    catalog: Catalog,
    selection: Selection,
    recipient: str,
    listing: Listing,
    *,
    settle_days: float,
    still_allowed: Callable[[], bool],
    new_trial: bool = False,
    say: Callable[[str], None] = lambda _: None,
    patience: Patience | None = None,
) -> PushResult:
    """Upload every settled session that is not archived yet.

    Interrupting this at any point is safe: a session counts as archived only
    once it has been downloaded, decrypted and compared, and the next run
    starts an unfinished one again. Nothing in the bucket is replaced or
    deleted, and nothing local is changed. ``listing`` is from ``check_ready``,
    and ``patience`` has counted what gave no answer before.
    """

    result, patience = PushResult(Counter()), patience or Patience(store)
    settled_ns = time.time_ns() - int(settle_days * 86_400 * 1_000_000_000)
    if new_trial or catalog.trial() is None:
        chosen = choose_trial(store, catalog, selection, settled_ns, listing, patience)
        if not chosen:
            result.stopped = "no session is ready to go up"
            if patience.missed:
                result.counts[SILENT] = patience.missed
            return result
        catalog.start_trial(chosen)
    trial = set(catalog.trial())
    failures = 0
    # In a new order each time, so that three sessions that always fail can't
    # stop every run at the same place.
    units = random.sample(selection.allowed, len(selection.allowed))
    for unit in units:
        if trial and unit.main.session_id not in trial:
            continue
        if not still_allowed():
            result.stopped = "the lists changed"
            break
        try:
            outcome = upload_session(
                *(store, catalog, unit, selection, recipient, settled_ns, listing),
                patience,
            )
        except SourceChanged:
            outcome = UNREAD
        except (IntegrityError, Silence, PolicyError, sqlite3.Error):
            raise
        except Exception:
            outcome = "failed"
        result.counts[outcome] += 1
        if outcome == UPLOADED:
            failures = 0
            if result.counts[UPLOADED] % 500 == 0:
                say(f"{result.counts[UPLOADED]} sessions uploaded and checked")
        elif outcome == "failed":
            failures += 1
            if failures == 3:
                result.stopped = TIRED
                break
    if result.stopped != TIRED:
        for version_id in catalog.ids():
            version = catalog.get(version_id)
            try:
                with patience.asking():
                    if version.read_back and not _record_there(store, version, listing):
                        _send_record(store, catalog, version.facts, recipient, listing)
            except Missing:
                result.counts["failed"] += 1  # Said to be stored, and wasn't.
    for session_id in trial:
        versions = catalog.find(session_id)
        good = any(_seems_there(version, listing) for version in versions)
        if not good and result.stopped != TIRED:
            good = _still_there(store, catalog, versions, listing, patience)
        result.trial += 1
        result.good += good
        result.stuck += bool(versions) and not good
    if patience.missed:
        result.counts[SILENT] = patience.missed
    return result


class Patience:
    """Go on after an object without an answer, as long as the bucket answers."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.missed = 0
        self.in_a_row = 0

    @contextlib.contextmanager
    def asking(self) -> Iterator[None]:
        try:
            yield
        except (Missing, Unreadable):
            self.in_a_row = 0
            raise
        except TransferError:
            self.missed += 1
            self.in_a_row += 1
            if self.in_a_row == 3:
                self.in_a_row = 0
                try:
                    for _ in self.store.sizes(RECOVERY_PREFIX):
                        pass
                except TransferError:
                    raise Silence("The bucket gives no answer any more.") from None
        else:
            self.in_a_row = 0


def nothing_wrong(counts: Counter) -> bool:
    """Whether a check found nothing that needs doing."""

    return not any(counts[reason] for reason in BAD)


def verify(
    store: Store,
    catalog: Catalog,
    sample: int | None,
    identity: bytes | None = None,
    recovery: dict[str, bytes] | None = None,
) -> Counter:
    """Compare the bucket with the catalog; download ``sample`` objects (None: all).

    Without a key this proves the stored bytes are still those that were
    decrypted and compared at upload. With the owner's key it also opens each
    downloaded object and compares every file with the catalog, and it ends the
    trial once every stored session on trial was opened here. Versions in doubt
    are always downloaded, and reported by every check until they are good or a
    good version has the same bytes. Every answer is recorded at once, so a
    check that is stopped keeps what it found. ``recovery`` is what
    ``recovery_files`` gives; the bucket must have an equal copy of each.
    """

    _same_bucket(store, catalog)
    if identity and recipient_of(identity) != catalog.setting("checked_recipient"):
        raise ArchiveError("That is not this archive's key.")
    known = set(catalog.ids())
    if not known:
        raise ArchiveError(NOTHING)
    patience = Patience(store)
    lost = lost_recovery(store, recovery or {}, patience)
    counts: Counter = Counter({UNSAVED: len(lost)})
    listing = read_listing(store)
    trial = set(catalog.trial() or ()) if identity else set()
    must, may, bad = [], [], []
    for version_id in known.difference(catalog.mistaken()):
        version = catalog.get(version_id)
        listed = listing.data.get(version_id) == version.facts["size"]
        on_trial = version.facts["session_id"] in trial
        if not version.read_back and _settled(catalog, version):
            bad.append(version_id)  # Known, and not worth another look.
        elif on_trial or not (listed and version.read_back):
            must.append(version_id)
        else:
            may.append(version_id)
    if sample is not None and sample < len(may):
        may = random.SystemRandom().sample(may, sample)
    opened = set()
    for version_id in [*must, *may]:
        version = catalog.get(version_id)
        with patience.asking(), contextlib.suppress(Contradiction):
            if _look(store, catalog, version, identity):
                counts["opened and equal" if identity else "downloaded and equal"] += 1
                opened.add(version.facts["session_id"])
            else:
                bad.append(version_id)
            if not _record_equal(store, version, identity):
                catalog.set_record(version_id, None)
    for version_id in listing.records.keys() - known:
        with patience.asking():
            sound = any(
                _intact(store, name, name.rpartition("-")[2])
                for name in sorted(listing.records[version_id])
            )
            counts[UNKNOWN if sound else "unreadable, and unknown here"] += 1
    for version_id in bad:
        settled = _settled(catalog, catalog.get(version_id))
        counts["replaced by a good version" if settled else DAMAGED] += 1
    records = {version_id: catalog.get(version_id).record for version_id in known}
    counts[SILENT] = patience.missed
    counts[MISTAKEN] = len(catalog.mistaken())
    counts["without a record"] = sum(name is None for name in records.values())
    counts["spare records"] = sum(
        len(names - {records[version_id]})
        for version_id, names in listing.records.items()
        if version_id in known
    )
    counts["unfinished leftovers"] = len(
        listing.data.keys() - known - listing.records.keys()
    )
    counts["names of another kind"] = listing.strange
    if trial & opened and all(s in opened or not catalog.find(s) for s in trial):
        catalog.pass_trial()
    return counts


def _record_equal(store: Store, version: Version, identity: bytes | None) -> bool:
    """Download a version's record and compare it; with the key, open it too."""

    if version.record is None:
        return False
    if identity is None:
        return _intact(store, version.record, version.record.rpartition("-")[2])
    try:
        return _read_record(store, version.record, identity) == version.facts
    except (Missing, Unreadable):
        return False


# --- Recovery --------------------------------------------------------------


def _open_archived(
    store: Store,
    facts: dict,
    identity: bytes,
    keep: Callable | None = None,
) -> None:
    """Open one version's data and compare it with what is known of it.

    ``IntegrityError`` means the bucket's bytes are not the ones archived.
    ``Contradiction`` means they are, but the facts given are wrong. Any other
    ``ArchiveError`` means they are, but this key does not open them.
    """

    tail = facts["stem"] + META_SUFFIX
    kept = _Kept()

    def sink(name: str) -> BinaryIO | None:
        if name == tail:
            return kept
        return keep(name) if keep else None

    with _opened(store.get(_data_name(facts["id"])), identity) as opened:
        plain, received, finish = opened
        try:
            seen = _read_members(plain, sink)
            finish()
        except ArchiveError:
            if received()[0] == facts["sha256"]:
                raise
            seen = {}
        sha256, size = received()
    if sha256 != facts["sha256"]:
        raise IntegrityError("The stored object is not the one that was archived.")
    if size != facts["size"] or not seen.pop(tail, None):
        raise Contradiction
    want = {r["name"]: (r["size"], r["sha256"]) for r in facts["files"]}
    known = {key: facts[key] for key in facts.keys() - {"sha256", "size"}}
    if seen != want or json.loads(kept.getvalue()) != known:
        raise Contradiction


class _Kept(io.BytesIO):
    def close(self) -> None:
        """Stay readable after the reader is done with it."""


def _facts_from_data(store: Store, version_id: str, identity: bytes) -> dict:
    """Make a version's record again from the session itself."""

    kept: dict[str, _Kept] = {}

    def sink(name: str) -> BinaryIO | None:
        if "/" in name or not name.endswith(META_SUFFIX):
            return None
        return kept.setdefault(name, _Kept())

    with _opened(store.get(_data_name(version_id)), identity) as opened:
        plain, _, finish = opened
        try:
            seen = _read_members(plain, sink)
            sha256, size = finish()
        except TransferError:
            raise
        except ArchiveError:
            raise Unreadable("That is not a session this key opens.") from None
    try:
        ((tail, meta),) = kept.items()
        facts = {**json.loads(meta.getvalue()), "sha256": sha256, "size": size}
    except (ValueError, TypeError):
        raise Unreadable("That is not a session of this archive.") from None
    facts = _sound_facts(_canonical(facts), version_id)
    del seen[tail]
    want = {r["name"]: (r["size"], r["sha256"]) for r in facts["files"]}
    if seen != want or tail != facts["stem"] + META_SUFFIX:
        raise Unreadable("That is not a session of this archive.")
    return facts


@dataclass(frozen=True)
class Learned:
    facts: dict | None  # What the version is, if anything told.
    record: str | None  # The record that says so.
    asked: bool = False  # Whether its data was asked for,
    sound: bool = False  # and could be read,
    lost: bool = False  # or is damaged or gone. Neither: it gave no answer.


def _learn(
    store: Store,
    catalog: Catalog,
    version_id: str,
    listing: Listing,
    identity: bytes,
    patience: Patience,
    known: Version | None = None,
    wrong: bool = False,
) -> Learned:
    """What a version is, by its record, or else by its data.

    What this machine knows of it already counts as one more record. A new one's
    records are believed only if all of them can be read and say the same. If
    they don't, the data decides. If the data can't, the first record stands
    until it can, so that the loss of the version is known and can be made good.
    ``wrong``: its data is known to deny what this machine knows.
    """

    found: dict[bytes, tuple[dict, str | None]] = {}
    if known:
        found[_canonical(known.facts)] = known.facts, known.record
    read, names = 0, sorted(listing.records.get(version_id, ()))
    for name in names:
        with patience.asking(), contextlib.suppress(Missing, Unreadable):
            facts = _read_record(store, name, identity)
            read += 1
            if found.get(_canonical(facts), (facts, None))[1] is None:
                found[_canonical(facts)] = facts, name
    good = known and known.read_back
    claims = [Version(facts, None, None) for facts, _ in found.values()]
    if not wrong and (
        (len(found) == 1 and (good or read == len(names)))
        # Whichever is right, nothing is lost, and the data couldn't tell before.
        or (
            (known and not good and read == len(names))
            and all(_settled(catalog, claim) for claim in claims)
        )
    ):
        return Learned(*next(iter(found.values())))
    lost = False
    with patience.asking():
        try:
            facts = _facts_from_data(store, version_id, identity)
            facts, record = found.get(_canonical(facts), (facts, None))
            return Learned(facts, record, asked=True, sound=True)
        except (Missing, Unreadable):
            lost = True
    return Learned(*next(iter(found.values()), (None, None)), asked=True, lost=lost)


@dataclass(frozen=True)
class Rebuilt:
    sessions: int
    versions: int
    added: int
    unreadable: int  # Damaged, or not written with this key and format.
    silent: int = 0  # Gave no answer; the next one asks again.

    @property
    def clean(self) -> bool:
        return not (self.unreadable or self.silent)


def rebuild_catalog(
    store: Store,
    catalog: Catalog,
    identity: bytes,
    keep_key: Callable[[str], str] = lambda recipient: "",
    patience: Patience | None = None,
) -> Rebuilt:
    """Learn the versions that this machine doesn't know, from the bucket.

    Each one is saved as soon as it is read, so a rebuild that stops only knows
    fewer of them, and the next one goes on from there. Nothing goes up from
    here before one has reached the end. What is new counts as archived only once
    its data was downloaded here. A known version is looked at if there is a
    record that this machine hasn't seen, or if it was noted wrongly, and is
    changed only to what its own data says. ``keep_key`` puts the key file in its
    place and returns its hash. ``patience`` has counted what gave no answer before.
    """

    recipient = recipient_of(identity)
    _same_bucket(store, catalog)
    named = _key_known(store, recipient)
    known = set(catalog.ids())
    if known and catalog.setting("checked_recipient") != recipient:
        raise ArchiveError(
            "This machine's sessions were stored with another key. To learn this "
            "archive, first move catalog.db out of the .logpile-archive folder."
        )
    catalog.set(
        rebuild=UNFINISHED,
        checked_recipient=recipient,
        sealed_key=keep_key(recipient),
        place=store.place,
    )
    listing = read_listing(store)
    patience = patience or Patience(store)
    added = unreadable = 0
    silent = patience.missed
    mistaken = set(catalog.mistaken())
    for version_id in sorted(listing.ids() | mistaken):
        row = catalog.get(version_id) if version_id in known else None
        wrong = version_id in mistaken
        unseen = listing.records.get(version_id, set()) - {row and row.record}
        if row and not (wrong or unseen):
            continue
        before = patience.missed
        learned = _learn(
            *(store, catalog, version_id, listing, identity, patience),
            row,
            wrong,
        )
        # One with a silent record isn't lost yet.
        unreadable += learned.lost and patience.missed == before
        silent += patience.missed > before
        if row is None and learned.facts:
            catalog.add(learned.facts, record=learned.record)
            added += 1
        elif row and learned.sound:
            catalog.correct(learned.facts, learned.record)
        elif row:
            catalog.set_record(version_id, learned.record)
            if learned.asked:
                catalog.looked(version_id, False)
        if wrong and learned.sound:
            catalog.set_mistaken(version_id, False)
    if unreadable and not (added or named or known):
        raise ArchiveError(
            "Nothing in the archive could be opened with this key. Use --key with "
            "the right one."
        )
    catalog.set(rebuild=INCOMPLETE if silent else "")
    return Rebuilt(*catalog.held(), added, unreadable, silent)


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

    _same_bucket(store, catalog)
    versions = catalog.find(session_id)
    if not versions:
        raise ArchiveError("That session is not in the archive's catalog.")
    if not 1 <= version <= len(versions):
        raise ArchiveError(f"That session has {len(versions)} archived version(s).")
    facts = versions[version - 1].facts
    original = PurePosixPath(facts["source_path"])
    records = {_safe_name(r["name"]): r for r in facts["files"]}
    if dest is not None:
        # The owner chose this folder, so a link in its own path is followed
        # (a Mac's /tmp is one). Below it, no link is.
        dest = dest.resolve()
        dest.mkdir(parents=True, exist_ok=True)
        anchor = base = folder = dest
    elif facts["home"] and original.is_relative_to(facts["home"]):
        anchor = Path.home()
        inside = original.parent.relative_to(facts["home"])
        base = anchor / inside
        folder = _existing_parent(anchor.joinpath(*inside.parts[:1]))
    else:
        raise ArchiveError("That session lay outside the home folder; use --to.")
    _folders(anchor, [base / name for name in records], create=False)
    if all(_holds(base / name, record) for name, record in records.items()):
        raise AlreadyThere("That session is already there; left alone.")
    scratch = Path(tempfile.mkdtemp(prefix=".logpile-restore-", dir=folder))
    try:

        def keep(name: str) -> BinaryIO:
            path = scratch / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            return os.fdopen(os.open(path, flags, 0o600), "wb")

        if not _look(store, catalog, versions[version - 1], identity, keep):
            more = f" Try --version {version + 1}." if version < len(versions) else ""
            raise IntegrityError(
                f"The stored version {version} is damaged or gone.{more}"
            )
        for name, record in records.items():
            path = scratch / name
            os.chmod(path, record["mode"] & 0o777)
            os.utime(path, ns=(record["mtime_ns"], record["mtime_ns"]))
        _place(scratch, records, original.name, anchor, base)
        return base / original.name
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def restore_all(
    store: Store,
    catalog: Catalog,
    identity: bytes,
    *,
    dest: Path | None = None,
    say: Callable[[str], None] = lambda _: None,
) -> Counter:
    """Bring every session back, each in its newest version that is whole.

    One that can't be restored holds up no other. Run again, it goes on with
    what isn't there yet. What the bucket lists and this machine doesn't know is
    counted too, so that nothing is left out in silence.
    """

    _same_bucket(store, catalog)
    if recipient_of(identity) != catalog.setting("checked_recipient"):
        raise ArchiveError("That is not this archive's key.")
    counts: Counter = Counter()
    if unknown := len(read_listing(store).ids().difference(catalog.ids())):
        counts[UNKNOWN] = unknown
    elif not catalog.sessions():
        raise ArchiveError(NOTHING)
    if mistaken := len(catalog.mistaken()):
        counts[MISTAKEN] = mistaken
    if catalog.setting("rebuild"):
        counts[UNLEARNED] += 1
    patience = Patience(store)
    for session_id in catalog.sessions():
        outcome = SILENT
        with patience.asking():
            for version in range(1, len(catalog.find(session_id)) + 1):
                try:
                    restore_session(
                        *(store, catalog, session_id, identity),
                        dest=dest,
                        version=version,
                    )
                    outcome = RESTORED if version == 1 else OLDER
                except AlreadyThere:
                    outcome = PRESENT if version == 1 else OLDER
                except IntegrityError:
                    outcome = DAMAGED
                    continue
                except TransferError:
                    raise
                except (ArchiveError, OSError) as exc:
                    outcome = "not restored"
                    say(f"{session_id}: {exc}")
                break
        counts[outcome] += 1
        if outcome in (SILENT, DAMAGED, OLDER):
            say(f"{session_id}: {outcome}")
    return counts


def all_restored(counts: Counter) -> bool:
    """Whether every session in the bucket is there, in its newest version."""

    return bool(counts) and counts.keys() <= {RESTORED, PRESENT}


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
        raise ArchiveError(
            "That session is already there, but not all of it is as archived; left "
            "alone. Use --to with another folder for the archived one."
        )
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
