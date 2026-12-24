"""The encrypted archive, on made-up sessions with throwaway keys."""

import contextlib
import hashlib
import io
import itertools
import json
import os
import random
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner
from hypothesis import event, given, settings
from hypothesis import strategies as st

from logpile import archive, archive_cli
from logpile import archive_policy as policy
from logpile.archive import ArchiveError, Catalog, IntegrityError, OneTimeKey
from logpile.db import init_db

if not all(shutil.which(tool) for tool in ("age", "age-keygen", "zstd")):
    if os.environ.get("CI"):
        raise RuntimeError("CI must install age and zstd for these tests")
    pytest.skip("needs age and zstd", allow_module_level=True)

CLASSIC = "age1" + "q" * 58  # Selects the key kind that every age version has.
OLD_NS = time.time_ns() - 40 * 86_400 * 10**9 + 123_456_789


class MemoryStore:
    """Reads bodies the way boto3 does: one read per part, short read = end."""

    part = 256 * 1024
    place = "memory"

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.on_get = lambda name, data: data

    def put(self, name, body):
        parts = []
        while data := body.read(self.part):
            parts.append(data)
            if len(data) < self.part:
                break
        self.objects[name] = b"".join(parts)

    def get(self, name):
        if name not in self.objects:
            raise archive.Missing("gone")
        data = self.on_get(name, self.objects[name])
        yield from (data[i : i + 70_000] for i in range(0, len(data), 70_000))

    def sizes(self, prefix):
        found = [n for n in self.objects if n.startswith(prefix)]
        yield from ((name, len(self.objects[name])) for name in sorted(found))


class World:
    """A home folder, an index, the lists and an empty archive."""

    def __init__(self, tmp_path, monkeypatch):
        self.home = tmp_path / "home"
        self.repo = self.home / "code" / "open-repo"
        self.repo.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(self.home))
        agent = {"type": "user", "cwd": str(self.repo)}
        self.side = [
            ("subagents/agent-a.jsonl", json.dumps(agent).encode() + b"\n"),
            ("tool-results/out.txt", "".join(map(chr, range(1, 0x800))).encode()),
            ("empty.txt", b""),
        ]
        self.db = tmp_path / "logpile.db"
        init_db(self.db)
        self.lists = tmp_path / "lists"
        self.lists.mkdir()
        self.policy = self.lists / "policy.json"
        self.write_lists(["prefix ~/secret-client"])
        self.key = OneTimeKey.like(CLASSIC)
        self.store = MemoryStore()
        self.catalog = Catalog(tmp_path / "state" / "catalog.db")
        self.catalog.set("checked_recipient", self.key.recipient)

    def write_lists(self, exclude, allow=None, ids=None, neutral=None, words=None):
        config = {}
        for name, lines in (
            ("allow", allow or [str(self.repo)]),
            ("exclude", exclude),
            ("exclude_ids", ids),
            ("neutral", neutral),
            ("unsure_words", words),
        ):
            if lines is not None:
                (self.lists / name).write_text("# list\n" + "\n".join(lines) + "\n")
                config[name] = [str(self.lists / name)]
        self.policy.write_text(json.dumps(config))

    def add(
        self,
        *,
        repo=None,
        text="hello",
        side=(),
        touched=(),
        tools=(),
        records=None,
        **over,
    ):
        """One made-up Claude session with optional side files."""

        session_id = over.pop("session_id", str(uuid.uuid4()))
        repo = repo or self.repo
        (dashed,) = policy.dashed_names(str(repo))
        folder = self.home / ".claude" / "projects" / dashed
        path = over.pop("path", folder / f"{session_id}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        records = records or [
            {"type": "user", "sessionId": session_id, "cwd": str(repo), "text": text}
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        for name, data in side:
            target = path.with_suffix("") / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        for file in [path, *path.with_suffix("").rglob("*")]:
            if file.is_file():
                os.utime(file, ns=(OLD_NS, OLD_NS))
        row = {
            "session_id": session_id,
            "source": "claudecode",
            "username": "someone",
            "source_path": str(path),
            "shared_path": "",
            "repo_root": str(repo),
            "workspace_root": str(repo),
            "visibility": "unlisted",
            "file_size": path.stat().st_size,
            "file_hash": hashlib.sha256(path.read_bytes()).hexdigest(),
            **over,
        }
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                f"INSERT INTO sessions ({', '.join(row)}) "
                f"VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
            conn.executemany(
                "INSERT INTO session_paths (session_id, raw_path, normalized_path, "
                "display_path, operation, source) VALUES (?, ?, ?, ?, 'read', 'tool')",
                [(session_id, p, p, p) for p in touched],
            )
            conn.executemany(
                "INSERT INTO tool_calls (session_id, tool_name) VALUES (?, ?)",
                [(session_id, name) for name in tools],
            )
        return session_id, path

    def choose(self):
        conn = policy.open_index(self.db)
        try:
            return policy.select(conn, policy.load_rules(self.policy))
        finally:
            conn.close()

    def allowed(self):
        return {unit.main.session_id for unit in self.choose().allowed}

    def push(self, **over):
        options = {"settle_days": 14, "still_allowed": lambda: True, **over}
        return archive.push(
            self.store, self.catalog, self.choose(), self.key.recipient, **options
        )

    def restore(self, session_id, **over):
        return archive.restore_session(
            self.store, self.catalog, session_id, self.key.identity, **over
        )

    def session_objects(self):
        return [n for n in self.store.objects if n.startswith(archive.SESSION_PREFIX)]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# --- Upload, download, decrypt, compare, restore ---------------------------


def snapshot(folder):
    return {
        str(p.relative_to(folder)): (
            p.read_bytes(),
            p.stat().st_mtime_ns,
            p.stat().st_mode,
        )
        for p in folder.rglob("*")
        if p.is_file()
    }


def test_round_trip_restores_every_byte_time_and_mode(world):
    big = bytes(random.Random(1).choices(range(33, 126), k=3_000_000))
    session_id, path = world.add(side=[*world.side, ("tool-results/big.txt", big)])
    path.chmod(0o640)
    before = snapshot(world.home)

    result = world.push()

    assert result.counts == {"uploaded": 1} and result.unlisted == 0
    assert snapshot(world.home) == before  # Local files are left alone.
    stored = b"".join(world.store.objects.values())
    assert session_id.encode() not in stored and b"hello" not in stored
    assert session_id not in "".join(world.store.objects)

    shutil.rmtree(world.home / ".claude")
    restored = archive.restore_session(
        world.store, world.catalog, session_id, world.key.identity
    )
    assert restored == path
    assert snapshot(world.home) == before


def test_second_push_uploads_nothing(world):
    world.add()
    world.push()
    names = set(world.store.objects)
    assert world.push().counts == {"already archived": 1}
    assert set(world.store.objects) == names


def test_plain_tools_open_an_object(world, tmp_path):
    session_id, path = world.add(side=world.side)
    world.push()
    (tmp_path / "key.txt").write_bytes(world.key.identity)
    (tmp_path / "object").write_bytes(world.store.objects[world.session_objects()[0]])
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(
        f"age -d -i '{tmp_path}/key.txt' '{tmp_path}/object' | zstd -d -q "
        f"| tar -xpf - -C '{out}'",
        shell=True,
        check=True,
    )
    assert (out / path.name).read_bytes() == path.read_bytes()
    for name, data in world.side:
        assert (out / session_id / name).read_bytes() == data


def test_wrong_key_opens_nothing(world):
    session_id, _ = world.add()
    world.push()
    other = OneTimeKey.like(CLASSIC)
    with pytest.raises(ArchiveError):
        archive.check_owner_key(world.key.recipient, other.identity)
    with pytest.raises(ArchiveError):
        archive.restore_session(
            world.store,
            world.catalog,
            session_id,
            other.identity,
            dest=world.repo / "x",
        )
    assert not any(p.is_file() for p in (world.repo / "x").rglob("*"))


def test_post_quantum_keys_work():
    if subprocess.run(
        ["age-keygen", "-pq"], capture_output=True, check=False
    ).returncode:
        pytest.skip("needs age 1.3")
    key = OneTimeKey.like("age1pq1" + "q" * 1950)
    assert key.recipient.startswith("age1pq1")
    assert archive.recipient_of(key.identity) == key.recipient
    archive.check_owner_key(key.recipient, key.identity)


def test_push_needs_a_proven_key(world):
    world.add()
    world.catalog.set("checked_recipient", OneTimeKey.like(CLASSIC).recipient)
    with pytest.raises(ArchiveError):
        world.push()
    assert not world.store.objects


# --- Nothing false is ever recorded ----------------------------------------


@pytest.mark.parametrize("stage", ["_zstd", "_age"])
def test_a_killed_stage_stores_nothing(world, stage):
    def write(out):
        out.write(os.urandom(200_000))
        getattr(sealed, stage).kill()
        out.write(os.urandom(200_000))

    sealed = archive._Sealed(write, [world.key.recipient])
    with pytest.raises((ArchiveError, BrokenPipeError)):
        world.store.put("x", sealed)
    sealed.close()
    assert not world.store.objects


def test_a_failure_in_the_last_short_read_is_noticed(world):
    def write(out):
        out.write(b"small")
        raise archive.SourceChanged("changed")

    with pytest.raises(archive.SourceChanged):
        world.store.put("x", archive._Sealed(write, [world.key.recipient]))
    assert not world.store.objects


@pytest.mark.parametrize("damage", ["flip", "cut", "swap"])
def test_a_damaged_object_is_never_recorded(world, damage):
    world.add()

    def spoil(name, data):
        if damage == "flip":
            return data[:-9] + bytes([data[-9] ^ 1]) + data[-8:]
        if damage == "cut":
            return data[: len(data) // 2]
        return next(iter(world.store.objects.values()))[::-1]

    world.store.on_get = spoil
    assert world.push().counts == {"failed": 1}
    assert not world.catalog.unlisted()


def test_an_object_swapped_later_is_refused_and_found_by_verify(world):
    first, _ = world.add(text="one")
    world.add(text="two")
    world.push()
    names = world.session_objects()
    a, b = (world.store.objects[name] for name in names)
    world.store.objects[names[0]], world.store.objects[names[1]] = b, a
    with pytest.raises(IntegrityError):
        archive.restore_session(
            world.store, world.catalog, first, world.key.identity, dest=world.repo / "r"
        )
    counts = archive.verify(world.store, world.catalog, None)
    assert counts["downloaded and different"] + counts["wrong size"] == 2


def test_a_file_that_changes_while_read_is_not_recorded(world, monkeypatch):
    _, path = world.add(text="x" * 50_000)
    real = archive.scan_members

    def grow(*args):
        verdict = real(*args)
        with path.open("a") as handle:
            handle.write("{}\n")
        return verdict

    monkeypatch.setattr(archive, "scan_members", grow)
    assert world.push().counts == {"changed or unreadable": 1}
    assert not world.session_objects()


def test_recent_sessions_wait(world):
    _, path = world.add()
    os.utime(path)
    assert world.push().counts == {"not settled": 1}


@pytest.mark.parametrize("moment", ["put", "get"])
def test_a_stop_halfway_is_finished_by_the_next_run(world, moment):
    for index in range(3):
        world.add(text=str(index))
    real, calls = getattr(world.store, moment), []

    def stop(*args):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    setattr(world.store, moment, stop)
    with pytest.raises(KeyboardInterrupt):
        world.push()
    setattr(world.store, moment, real)
    result = world.push()
    assert result.counts == {"uploaded": 2, "already archived": 1}
    counts = archive.verify(world.store, world.catalog, None)
    assert counts["downloaded and equal"] == 3
    assert counts["unfinished leftovers"] == (1 if moment == "get" else 0)


def test_a_thinner_copy_adds_nothing_but_new_text_is_kept(world):
    session_id, path = world.add(side=world.side)
    world.push()
    (path.with_suffix("") / "tool-results" / "out.txt").unlink()
    for _ in range(2):
        assert world.push().counts == {"already archived": 1}
    assert len(world.catalog.find(session_id)) == 1

    with path.open("a") as handle:
        handle.write("{}\n")
    os.utime(path, ns=(OLD_NS, OLD_NS))
    assert world.push().counts == {"uploaded": 1}
    for version, has_output in ((1, False), (2, True)):
        out = world.home / f"v{version}"
        archive.restore_session(
            world.store,
            world.catalog,
            session_id,
            world.key.identity,
            dest=out,
            version=version,
        )
        assert (out / session_id / "tool-results" / "out.txt").exists() is has_output


@pytest.mark.parametrize("damage", ["gone", "changed"])
def test_a_lost_object_is_sent_again(world, damage):
    world.add()
    world.push()
    name = world.session_objects()[0]
    if damage == "gone":
        del world.store.objects[name]
    else:
        world.store.objects[name] = world.store.objects[name][::-1]
    counts = archive.verify(world.store, world.catalog, None)
    assert counts["missing"] + counts["downloaded and different"] == 1
    assert world.push().counts == {"uploaded": 1}
    counts = archive.verify(world.store, world.catalog, None, world.key.identity)
    assert counts["opened and equal"] == 1 and not counts["missing"]


def test_a_catalog_is_never_used_with_another_bucket(world):
    world.add()
    world.push()
    world.store.place = "elsewhere"
    with pytest.raises(ArchiveError, match="another bucket"):
        world.push()
    with pytest.raises(ArchiveError, match="another bucket"):
        archive.verify(world.store, world.catalog, None)


def test_an_older_catalog_never_starts_a_second_chain(world, tmp_path):
    world.add(text="one")
    world.push()
    shutil.copy(tmp_path / "state" / "catalog.db", tmp_path / "old.db")
    world.add(text="two")
    world.push()
    world.catalog = Catalog(tmp_path / "old.db")
    before = dict(world.store.objects)
    with pytest.raises(ArchiveError, match="rebuild"):
        world.push()
    assert world.store.objects == before
    archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    assert world.push().counts == {"already archived": 2}


def test_a_file_replaced_without_a_trace_is_stored_again(world):
    session_id, path = world.add(text="hello")
    world.push()
    path.write_text(path.read_text().replace("hello", "world"))
    os.utime(path, ns=(OLD_NS, OLD_NS))  # Same size, same time.
    assert world.push().counts == {"uploaded": 1}
    path.chmod(0o640)
    assert world.push().counts == {"uploaded": 1}  # An exact copy needs the mode.
    path.unlink()
    world.restore(session_id)
    assert "world" in path.read_text() and path.stat().st_mode & 0o777 == 0o640


def test_an_object_missing_only_from_a_listing_is_not_given_up(world):
    world.add()
    world.push()
    real = world.store.sizes
    world.store.sizes = lambda prefix: iter(())
    counts = archive.verify(world.store, world.catalog, 0)
    assert counts["downloaded and equal"] == 1 and not counts["missing"]
    world.store.sizes = real
    assert world.push().counts == {"already archived": 1}


def test_a_failed_object_is_reported_until_it_is_good_or_replaced(world):
    world.add()
    world.push()
    name = world.session_objects()[0]
    whole = world.store.objects.pop(name)
    for _ in range(2):
        assert archive.verify(world.store, world.catalog, 0)["missing"] == 1
    world.store.objects[name] = whole
    assert archive.verify(world.store, world.catalog, 0)["missing"] == 0
    assert world.push().counts == {"already archived": 1}

    del world.store.objects[name]
    archive.verify(world.store, world.catalog, 0)
    assert world.push().counts == {"uploaded": 1}
    counts = archive.verify(world.store, world.catalog, None)
    assert counts["failed earlier, replaced since"] == 1 and not counts["missing"]


@pytest.mark.parametrize("with_key", [False, True])
def test_damage_is_told_apart_from_a_wrong_key(world, with_key):
    world.add(text="x" * 5_000)
    world.push()
    name = world.session_objects()[0]
    good = world.store.objects[name]
    middle = len(good) // 2
    world.store.objects[name] = good[:middle] + b"!" + good[middle + 1 :]
    key = world.key.identity if with_key else None
    counts = archive.verify(world.store, world.catalog, None, key)
    assert counts["downloaded and different"] == 1
    assert world.push().counts == {"uploaded": 1}
    with pytest.raises(ArchiveError, match="not this archive's key"):
        archive.verify(
            world.store, world.catalog, None, OneTimeKey.like(CLASSIC).identity
        )


@pytest.mark.parametrize("damage", ["gone", "changed", None])
def test_rebuilt_rows_count_only_once_their_objects_were_seen(world, tmp_path, damage):
    world.add()
    world.push()
    name = world.session_objects()[0]
    if damage == "gone":
        del world.store.objects[name]
    elif damage:
        world.store.objects[name] = world.store.objects[name][::-1]
    world.catalog = Catalog(tmp_path / "new.db")
    found = archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    assert found.missing == (1 if damage == "gone" else 0)
    world.catalog.set("checked_recipient", world.key.recipient)
    outcome = "uploaded" if damage else "already archived"
    assert world.push().counts == {outcome: 1}


@pytest.mark.parametrize("sample", [0, None])
@pytest.mark.parametrize("damage", ["gone", "changed"])
def test_a_damaged_catalog_part_fails_every_check(world, sample, damage):
    world.add()
    world.push()
    (name,) = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    if damage == "gone":
        del world.store.objects[name]
    else:
        world.store.objects[name] = world.store.objects[name][:-1] + b"!"
    counts = archive.verify(world.store, world.catalog, sample, world.key.identity)
    reason = "missing" if damage == "gone" else "damaged"
    assert counts[f"catalog parts {reason}"] == 1


def test_nothing_is_added_over_a_gap_or_a_contradiction(world):
    world.add(text="one")
    world.push()
    world.add(text="two")
    (name,) = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    part = world.store.objects.pop(name)
    before = dict(world.store.objects)
    with pytest.raises(ArchiveError, match="lacks catalog parts"):
        world.push()
    world.store.objects[name] = part
    for column, wrong in (("number", 0), ("number", 2), ("previous", "f" * 64)):
        with world.catalog.conn as conn:
            (right,) = conn.execute(f"SELECT {column} FROM segments").fetchone()
            conn.execute(f"UPDATE segments SET {column} = ?", (wrong,))
        with pytest.raises(ArchiveError, match="gaps"):
            world.push()
        world.catalog.conn.execute(f"UPDATE segments SET {column} = ?", (right,))
    assert world.store.objects == {**before, name: part}
    assert world.push().counts == {"already archived": 1, "uploaded": 1}


def test_a_failed_download_stops_a_rebuild_and_changes_nothing(world, tmp_path):
    for index in range(2):
        world.add(text=str(index))
    world.push(catalog_every=1)
    names = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    fresh = Catalog(tmp_path / "new.db")

    def fail(name, data):
        if name == names[1]:
            raise OSError("reset")
        return data

    world.store.on_get = fail
    with pytest.raises(archive.TransferError):
        archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert not fresh.archived() and fresh.chain()[0] == 0
    world.store.on_get = lambda name, data: data

    # What this machine already knows is never forgotten.
    known = world.catalog.chain()
    world.store.sizes, real = (lambda prefix: iter(())), world.store.sizes
    assert archive.rebuild_catalog(
        world.store, world.catalog, world.key.identity
    ).broken
    assert world.catalog.chain() == known
    world.store.sizes = real

    # An unreadable newest part may be the rest of the chain.
    good = world.store.objects[names[1]]
    world.store.objects[names[1]] = b"unreadable"
    found = archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert (found.set_aside, found.broken) == (1, True)
    assert archive.verify(world.store, fresh, None)["catalog gaps"] == 1

    # A listing that leaves that part out does not make the gap go away.
    world.store.sizes = lambda prefix: (n for n in real(prefix) if n[0] != names[1])
    assert archive.rebuild_catalog(world.store, fresh, world.key.identity).broken
    world.store.sizes = real
    fresh.set("checked_recipient", world.key.recipient)
    world.catalog = fresh
    with pytest.raises(ArchiveError, match="gaps"):
        world.push()
    world.store.objects[names[1]] = good
    assert not archive.rebuild_catalog(world.store, fresh, world.key.identity).broken
    assert world.push().counts == {"already archived": 2}


def test_a_rebuild_that_fails_at_its_last_request_changes_nothing(world, tmp_path):
    world.add()
    world.push()
    fresh, real = Catalog(tmp_path / "new.db"), world.store.sizes

    def fail(prefix):
        if prefix == archive.SESSION_PREFIX:
            raise archive.TransferError("no reply")
        return real(prefix)

    world.store.sizes = fail
    with pytest.raises(archive.TransferError):
        archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert fresh.chain()[0] == 0 and not fresh.segment_names()


@pytest.mark.parametrize("damage", [b"unreadable", None])
def test_known_catalog_damage_is_kept_and_stops_uploads(world, damage):
    for index in range(2):
        world.add(text=str(index))
    world.push(catalog_every=1)
    known = world.catalog.chain()
    names = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    good = world.store.objects[names[0]]
    # Unreadable, or replaced by a different part that this key opens too.
    world.store.objects[names[0]] = damage or world.store.objects[names[1]]
    world.add(text="new")
    for look in (
        lambda: archive.verify(world.store, world.catalog, None),
        lambda: archive.rebuild_catalog(world.store, world.catalog, world.key.identity),
    ):
        look()
        assert world.catalog.chain() == known
        with pytest.raises(ArchiveError, match="failed its last check"):
            world.push()
        counts = archive.verify(world.store, world.catalog, None, world.key.identity)
        assert counts["catalog parts damaged"] == 1
    world.store.objects[names[0]] = good
    assert archive.verify(world.store, world.catalog, None)["catalog parts equal"] == 2
    assert world.push().counts == {"already archived": 2, "uploaded": 1}


def test_a_check_that_is_cut_off_keeps_what_it_found(world):
    for index in range(2):
        world.add(text=str(index))
    world.push()
    first, second = (
        row["name"]
        for row in world.catalog.conn.execute("SELECT name FROM objects ORDER BY rowid")
    )
    world.store.objects[first] = world.store.objects[first][:-5]

    def fail(name, data):
        if name == second:
            raise OSError("reset")
        return data

    world.store.on_get = fail
    with pytest.raises(OSError):
        archive.verify(world.store, world.catalog, None)
    world.store.on_get = lambda name, data: data
    assert world.push().counts == {"already archived": 1, "uploaded": 1}


def test_verify_never_passes_without_the_archives_whole_catalog(world, owner, tmp_path):
    world.add()
    owner("push")
    assert owner("verify", "--all").exit_code == 0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive_cli, "STATE", tmp_path / "empty")
        result = owner("verify", "--all")
        assert result.exit_code == 1 and "archive rebuild" in result.output


def test_a_link_in_the_chosen_folders_own_path_is_followed(world, tmp_path):
    session_id, _ = world.add()
    world.push()
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    path = world.restore(session_id, dest=tmp_path / "link" / "new")
    assert path.parent == (tmp_path / "real" / "new").resolve()


@pytest.mark.parametrize("length", [64, 16, 8, 0])
def test_a_copy_must_match_the_indexs_hash_long_or_short(world, tmp_path, length):
    copy = tmp_path / "copy.jsonl"
    _, path = world.add(shared_path=str(copy))
    path.rename(copy)
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute(
            "UPDATE sessions SET file_hash = substr(file_hash, 1, ?)", (length,)
        )
    outcome = "uploaded" if length >= 16 else "changed or unreadable"
    assert world.push().counts == {outcome: 1}


def test_a_stale_copy_never_stands_in_for_the_original(world, tmp_path):
    copy = tmp_path / "copy.jsonl"
    _, path = world.add(shared_path=str(copy))
    world.push()
    path.rename(copy)
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE sessions SET file_hash = ?", ("0" * 64,))
    for _ in range(2):
        assert world.push().counts == {"changed or unreadable": 1}
        os.utime(copy, ns=(OLD_NS + 5, OLD_NS + 5))


def test_a_segment_whose_reply_was_lost_is_sent_again_unchanged(world, tmp_path):
    world.add(text="one")
    real = world.store.put

    def lose_reply(name, body):
        real(name, body)
        if name.startswith(archive.CATALOG_PREFIX):
            raise OSError("no reply")

    world.store.put = lose_reply
    result = world.push()
    assert result.stopped and result.unlisted == 1
    world.store.put = real
    world.add(text="two")
    assert world.push().unlisted == 0
    fresh = Catalog(tmp_path / "new.db")
    found = archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert (found.sessions, found.broken, found.set_aside) == (2, False, 0)


def test_another_versions_catalog_is_refused_by_name(world, tmp_path, monkeypatch):
    world.add()
    monkeypatch.setattr(archive, "FORMAT", 0)
    world.catalog = Catalog(tmp_path / "old.db")
    world.catalog.set("checked_recipient", world.key.recipient)
    world.push()
    world.catalog.close()
    monkeypatch.undo()
    with pytest.raises(ArchiveError, match="another version"):
        Catalog(tmp_path / "old.db")
    fresh = Catalog(tmp_path / "new.db")
    with pytest.raises(ArchiveError, match="Another version"):
        archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert not fresh.segment_names()
    # Another version's part after ours may continue the chain, so uploads stop.
    ours = MemoryStore()
    world.store, theirs = ours, world.store
    world.catalog = fresh
    monkeypatch.setenv("HOME", str(world.home))
    fresh.set("checked_recipient", world.key.recipient)
    world.push()
    (part,) = [n for n, _ in theirs.sizes(archive.CATALOG_PREFIX)]
    ours.objects[part.replace("000001", "000002")] = theirs.objects[part]
    found = archive.rebuild_catalog(ours, fresh, world.key.identity)
    assert found.broken and found.set_aside == 1 and found.sessions == 1
    assert found.other_version == 1


def _two_parts(world):
    """Two sessions, each in a catalog part of its own."""
    for text in ("one", "two"):
        world.add(text=text)
    world.push(catalog_every=1)
    return [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]


def test_a_part_under_another_parts_name_is_not_believed(world, tmp_path):
    first, second = _two_parts(world)
    whole = world.store.objects[second]
    world.store.objects[second] = world.store.objects[first]
    world.catalog = Catalog(tmp_path / "new.db")
    world.catalog.set("checked_recipient", world.key.recipient)
    found = archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    assert found.broken and found.set_aside == 1
    world.store.objects[second] = whole
    world.add(text="three")
    with pytest.raises(ArchiveError, match="gaps"):
        world.push()
    found = archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    assert not found.broken and world.push().counts["uploaded"] == 1


@pytest.mark.parametrize("notices", ["verify", "push"])
def test_a_part_seen_once_is_never_forgotten(world, tmp_path, notices):
    behind = Catalog(tmp_path / "behind.db")
    behind.set("checked_recipient", world.key.recipient)
    world.add(text="one")
    world.push()
    archive.rebuild_catalog(world.store, behind, world.key.identity)
    world.add(text="two")
    world.push()
    world.catalog = behind
    if notices == "verify":
        counts = archive.verify(world.store, behind, None)
        assert counts["catalog parts unknown here"] == 1
    else:
        with pytest.raises(ArchiveError, match="this machine lacks"):
            world.push()
    second = max(n for n, _ in world.store.sizes(archive.CATALOG_PREFIX))
    whole = world.store.objects.pop(second)
    with pytest.raises(ArchiveError, match="this machine lacks"):
        world.push()
    assert archive.verify(world.store, behind, None)["catalog parts unknown here"] == 1
    found = archive.rebuild_catalog(world.store, behind, world.key.identity)
    assert found.broken
    world.store.objects[second] = whole
    found = archive.rebuild_catalog(world.store, behind, world.key.identity)
    assert not found.broken and found.sessions == 2


def test_harm_between_two_downloads_of_a_part_is_recorded(world):
    _, second = _two_parts(world)
    asked = Counter()

    def spoil(name, data):
        asked[name] += 1
        return data if asked[name] == 1 else data[:-1] + b"?"

    world.store.on_get = spoil
    counts = archive.verify(world.store, world.catalog, None, world.key.identity)
    assert counts["catalog parts equal"] == 2 and asked[second] == 1
    counts = archive.verify(world.store, world.catalog, None, world.key.identity)
    assert counts["catalog parts damaged"] == 2
    assert world.catalog.segment_names("damaged")
    with pytest.raises(ArchiveError, match="failed its last check"):
        world.push()


def test_a_refused_rebuild_still_records_changed_parts(world):
    world.add()
    world.push()
    (part,) = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    whole = world.store.objects[part]
    other = OneTimeKey.like(world.key.recipient)
    with pytest.raises(ArchiveError, match="with this key"):
        archive.rebuild_catalog(world.store, world.catalog, other.identity)
    assert not world.catalog.segment_names("damaged")  # The bytes were right.
    world.store.objects[part] = whole[:-1] + bytes([whole[-1] ^ 1])
    with pytest.raises(ArchiveError, match="with this key"):
        archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    world.add(text="two")
    with pytest.raises(ArchiveError, match="failed its last check"):
        world.push()


def test_a_segment_sent_again_stays_the_same_when_a_session_failed_since(world):
    for text in ("one", "two"):
        world.add(text=text)
    real = world.store.put

    def lose_reply(name, body):
        real(name, body)
        if name.startswith(archive.CATALOG_PREFIX):
            raise OSError("no reply")

    world.store.put = lose_reply
    assert world.push().unlisted == 2
    world.store.put = real
    del world.store.objects[world.session_objects()[0]]
    assert archive.verify(world.store, world.catalog, None)["missing"] == 1
    assert world.push().counts == {"already archived": 1, "uploaded": 1}
    found = archive.rebuild_catalog(world.store, world.catalog, world.key.identity)
    assert (found.sessions, found.broken) == (3, False)


def test_a_damaged_local_catalog_stops_everything(tmp_path):
    (tmp_path / "catalog.db").write_bytes(b"not a database" * 100)
    with pytest.raises(ArchiveError, match="damaged"):
        Catalog(tmp_path / "catalog.db")


def test_each_key_file_is_stored_under_its_own_name(world):
    sealed = b"-----BEGIN AGE ENCRYPTED FILE-----\n"
    other = OneTimeKey.like(CLASSIC).recipient
    archive.store_recovery(world.store, other, sealed + b"old", b"note")
    archive.store_recovery(world.store, world.key.recipient, sealed + b"new", b"note")
    keys = [data for name, data in world.store.objects.items() if name.endswith(".age")]
    assert sorted(keys) == [sealed + b"new", sealed + b"old"]
    with pytest.raises(IntegrityError):
        archive.store_recovery(world.store, other, sealed + b"another", b"note")
    with pytest.raises(ArchiveError, match="passphrase"):
        archive.store_recovery(world.store, other, world.key.identity, b"note")


def test_a_key_file_without_a_passphrase_is_refused(world, tmp_path):
    (tmp_path / "key").write_bytes(world.key.identity)
    with pytest.raises(ArchiveError, match="no passphrase"):
        archive.load_identity(tmp_path / "key")


def test_run_stops_when_the_lists_change(world):
    world.add()
    result = world.push(still_allowed=lambda: False)
    assert result.stopped == "the lists changed" and not world.session_objects()


# --- Restore is careful ----------------------------------------------------


def test_restore_never_replaces_a_file(world):
    session_id, path = world.add(side=world.side)
    world.push()
    path.unlink()
    before = snapshot(world.home)
    altered = path.with_suffix("") / "empty.txt"
    altered.write_text("mine")
    with pytest.raises(ArchiveError, match="already exists"):
        archive.restore_session(
            world.store, world.catalog, session_id, world.key.identity
        )
    assert altered.read_text() == "mine" and not path.exists()

    # Files that are already exactly right do not stand in the way.
    altered.write_text("")
    with pytest.raises(ArchiveError, match="already exists"):
        world.restore(session_id)  # The right bytes with the wrong time.
    os.utime(altered, ns=(OLD_NS, OLD_NS))
    archive.restore_session(world.store, world.catalog, session_id, world.key.identity)
    del (after := snapshot(world.home))[str(path.relative_to(world.home))]
    assert after == before
    with pytest.raises(ArchiveError, match="already there"):
        archive.restore_session(
            world.store, world.catalog, session_id, world.key.identity
        )


@pytest.mark.parametrize("link", [".claude", "session", "to"])
def test_restore_never_follows_a_link(world, tmp_path, link):
    session_id, path = world.add(side=world.side)
    world.push()
    away = tmp_path / "away"
    shutil.move(world.home / ".claude", away)
    into = world.home / "chosen"
    into.mkdir()
    if link == ".claude":
        (world.home / ".claude").symlink_to(away)
        shutil.rmtree(away / "projects")
        over = {}
    elif link == "session":
        side = path.with_suffix("")
        side.parent.mkdir(parents=True)
        side.symlink_to(tmp_path / "outside")
        (tmp_path / "outside").mkdir()
        over = {}
    else:
        (tmp_path / "outside").mkdir()
        (into / session_id).symlink_to(tmp_path / "outside")
        over = {"dest": into}
    before = snapshot(tmp_path)
    with pytest.raises(ArchiveError, match="is a link"):
        world.restore(session_id, **over)
    assert snapshot(tmp_path) == before
    assert not list(tmp_path.glob("outside/*"))


@pytest.mark.parametrize("name", ["../x", "/tmp/x", "a/../../x", "a//b", "./x", ""])
def test_unsafe_names_are_refused(name):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(tarfile.TarInfo(name or "a\\b"))
    buffer.seek(0)
    with pytest.raises(ArchiveError):
        archive._read_members(buffer)


def test_links_are_refused():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("a")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/hosts"
        tar.addfile(info)
    buffer.seek(0)
    with pytest.raises(ArchiveError):
        archive._read_members(buffer)


# --- A new machine ---------------------------------------------------------


def test_a_new_machine_learns_everything_from_the_archive(world, tmp_path):
    ids = [world.add(text=str(index))[0] for index in range(3)]
    world.push(catalog_every=1)
    fresh = Catalog(tmp_path / "new" / "catalog.db")
    head = "{} {}".format(*world.catalog.chain())
    found = archive.rebuild_catalog(
        world.store, fresh, world.key.identity, "HEAD " + head[:18]
    )
    assert found == archive.Rebuilt(3, head, 0, False)
    for session_id in ids:
        archive.restore_session(
            world.store, fresh, session_id, world.key.identity, dest=tmp_path / "out"
        )


@pytest.mark.parametrize("attack", ["gap", "tail", "fork"])
def test_a_tampered_catalog_is_noticed(world, tmp_path, monkeypatch, attack):
    for index in range(3):
        world.add(text=str(index))
    world.push(catalog_every=1)
    head = "{} {}".format(*world.catalog.chain())
    names = [n for n, _ in world.store.sizes(archive.CATALOG_PREFIX)]
    if attack == "gap":
        del world.store.objects[names[1]]
    elif attack == "tail":
        del world.store.objects[names[-1]]
    else:
        # Anyone who knows the public key can write a segment of their own.
        rogue = Catalog(tmp_path / "rogue" / "catalog.db")
        monkeypatch.setattr(rogue, "check_chain", lambda names: None)
        rogue.conn.execute(
            "INSERT INTO objects (name, session_id, source_path, fingerprint, "
            "recipient, state, files) VALUES ('n', 's', '/p', 'f', 'r', 'verified', '[]')"
        )
        archive.publish_catalog(world.store, rogue, world.key.recipient)
    fresh = Catalog(tmp_path / "new.db")
    if attack == "tail":
        with pytest.raises(IntegrityError):
            archive.rebuild_catalog(world.store, fresh, world.key.identity, head)
        found = archive.rebuild_catalog(world.store, fresh, world.key.identity)
        assert (found.broken, found.unnamed) == (False, 1)
        return
    assert archive.rebuild_catalog(world.store, fresh, world.key.identity).broken
    states = fresh.conn.execute("SELECT DISTINCT state FROM objects").fetchall()
    assert [tuple(row) for row in states] == [("unchecked",)]  # Still restorable.
    world.catalog = fresh
    fresh.set("checked_recipient", world.key.recipient)
    with pytest.raises(ArchiveError, match="gaps"):
        world.push()


class Stopped(BaseException):
    """The process was killed at this point."""


class ShakyStore(MemoryStore):
    """Fails on demand, and can lose, damage and give back what it holds."""

    def __init__(self):
        super().__init__()
        self.countdown = None  # Requests left before one is cut off.
        self.failure: type[BaseException] = Stopped
        self.hidden: str | None = None  # Left out of the next listing.
        self.originals: dict[str, bytes] = {}  # What was harmed, as it was.
        self.noticed: set[str] = set()  # Harm the current machine has met.
        self.seen: set[str] = set()  # Names the current machine was shown.

    def _request(self, then=lambda: None):
        if self.countdown is not None:
            self.countdown -= 1
            if self.countdown < 0:
                self.countdown = None
                then()
                raise self.failure("cut off")
        then()

    def put(self, name, body):
        data = body.read()
        # Half of the cut-off uploads arrive although no answer comes back.
        arrives = len(data) % 2 or self.countdown != 0
        self._request(lambda: self.objects.update({name: data} if arrives else {}))

    def get(self, name):
        self._request()
        if name in self.originals:
            self.noticed.add(name)
        yield from super().get(name)

    def sizes(self, prefix):
        self._request()
        hidden, self.hidden = self.hidden, None
        shown = [item for item in super().sizes(prefix) if item[0] != hidden]
        self.seen |= {name for name, _ in shown}
        yield from shown

    def swap(self, prefix, number):
        """Put another object's bytes under a name, as a mixed-up copy would."""
        names = sorted(n for n in self.objects if n.startswith(prefix))
        if len(names) > 1:
            name, other = names[-1 - number % len(names)], names[number % len(names)]
            if self.objects[name] != self.objects[other]:
                self.originals.setdefault(name, self.objects[name])
                self.objects[name] = self.originals.get(other, self.objects[other])

    def harm(self, prefix, number, gone):
        names = sorted(n for n in self.objects if n.startswith(prefix))
        if names:
            name = names[-1 - number % len(names)]
            whole = self.originals.setdefault(name, self.objects.pop(name))
            if not gone:
                self.objects[name] = whole[:-1] + bytes([whole[-1] ^ 1])

    def heal(self):
        self.objects.update(self.originals)
        self.originals.clear()
        self.noticed.clear()

    def as_if_healed(self, but=()):
        """A steady copy in which only the harm in ``but`` is left."""
        copy = MemoryStore()
        kept = {n: data for n, data in self.originals.items() if n not in but}
        copy.objects = {**self.objects, **kept}
        return copy


def without_encryption(patch):
    """Swap age and zstd for a checksum, so thousands of runs take seconds."""

    class Sealed(io.BytesIO):
        def __init__(self, write_plain, recipients):
            plain = archive._Kept()
            write_plain(plain)
            data = hashlib.sha256(plain.getvalue()).digest() + plain.getvalue()
            super().__init__(data)
            self.size, self.digest = len(data), hashlib.sha256(data).hexdigest()

        def sha256(self):
            return self.digest

    @contextlib.contextmanager
    def opened(chunks, identity):
        data = b"".join(chunks)
        good = hashlib.sha256(data[32:]).digest() == data[:32]

        def received():
            return hashlib.sha256(data).hexdigest(), len(data)

        def finish():
            if not good:
                raise ArchiveError("cannot be opened")
            return received()

        yield io.BytesIO(data[32:] if good else b""), received, finish

    patch.setattr(archive, "_Sealed", Sealed)
    patch.setattr(archive, "_opened", opened)
    key = OneTimeKey("made-up", b"made-up")
    patch.setattr(OneTimeKey, "like", classmethod(lambda cls, recipient: key))
    patch.setattr(archive, "recipient_of", lambda identity: "made-up")


TROUBLE = st.lists(
    st.tuples(
        st.sampled_from(
            [
                *("add and push", "add and push", "add and push", "push", "verify"),
                *("rebuild", "new machine", "other machine", "hide"),
                *("cut off", "no answer", "no answer"),
                *("harm a session", "harm the catalog", "harm the catalog", "heal"),
                "swap the catalog",
            ]
        ),
        st.integers(0, 11),
    ),
    max_size=30,
)


@settings(max_examples=int(os.environ.get("TROUBLE_RUNS", "500")), deadline=None)
@given(steps=TROUBLE)
def test_no_order_of_trouble_makes_the_archive_claim_what_it_lacks(steps):
    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as td:
        without_encryption(patch)
        _live_through(Path(td), steps)


def _live_through(root, steps):
    """Take each step, and hold what the archive says against what is there."""

    store, machines, units = ShakyStore(), [], []
    rules = policy.Rules(("/made-up",), digest="made up")

    def open_catalog(name):
        found = Catalog(root / name)
        found.conn.execute("PRAGMA synchronous = OFF")
        found.conn.execute("PRAGMA journal_mode = MEMORY")
        return found

    def machine():
        found = open_catalog(f"machine-{len(machines)}.db")
        found.set("checked_recipient", "made-up")
        # What each machine has met of the harm that is not healed yet, and
        # which names the bucket has shown it.
        machines.append((found, set(), set()))
        return machines[-1]

    def add(text):
        session_id = f"made-up-{len(units)}"
        path = root / f"{session_id}.jsonl"
        path.write_text(json.dumps({"cwd": "/made-up", "text": f"{session_id} {text}"}))
        os.utime(path, ns=(OLD_NS, OLD_NS))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        facts = {"source": "claudecode", "source_path": str(path), "file_hash": digest}
        units.append(policy.Unit(policy.IndexedSession(session_id, facts)))

    def push(every):
        result = archive.push(
            store,
            catalog,
            policy.Selection(list(units), Counter(), rules, frozenset()),
            "made-up",
            settle_days=14,
            still_allowed=lambda: True,
            catalog_every=every,
        )
        return (
            not result.stopped
            and not result.unlisted
            and set(result.counts) <= {"uploaded", "already archived"}
        )

    def verify(key):
        counts = archive.verify(store, catalog, None, key)
        return not any(counts[reason] for reason in archive_cli.BAD)

    def restorable(bucket):
        """What a new machine finds and brings back from this bucket."""
        fresh, whole = open_catalog("fresh.db"), set()
        found = archive.rebuild_catalog(bucket, fresh, b"made-up")
        assert not found.broken
        for (session_id,) in fresh.conn.execute("SELECT session_id FROM objects"):
            for version in range(1, len(fresh.find(session_id)) + 1):
                target = root / "restored"
                with contextlib.suppress(ArchiveError):
                    archive.restore_session(
                        bucket,
                        fresh,
                        session_id,
                        b"made-up",
                        dest=target,
                        version=version,
                    )
                    whole.add(session_id)
                shutil.rmtree(target, ignore_errors=True)
        fresh.close()
        (root / "fresh.db").unlink()
        return whole

    catalog, store.noticed, store.seen = machine()
    # Once all harm is healed, one rebuild must be enough to go on.
    ending = [("heal", 0), ("rebuild", 0), ("push", 0), ("verify", 1)]
    for turn, (step, number) in enumerate([*steps, *ending]):
        clean = False
        steady = store.countdown is None and store.hidden is None
        try:
            if step == "add and push":
                add(number)
            if step.endswith("push"):
                # Nothing can show a push that the bucket hides or has lost a
                # last part this machine never knew. The HEAD line is for that.
                shown = store.objects.keys() - {store.hidden}
                last = max(map(archive._part_number, shown), default=0)
                clean = not any(
                    archive._part_number(name) > last
                    for name in store.originals.keys() | store.objects.keys()
                    if name not in shown | store.seen
                ) and push(1 + number % 3)
            elif step == "verify":
                clean = verify(b"made-up" if number % 2 else None)
            elif step in ("rebuild", "new machine"):
                if step == "new machine":
                    catalog, store.noticed, store.seen = machine()
                # A rebuild that stops changes nothing, so it notices nothing.
                noticed, store.noticed = store.noticed, set()
                seen, store.seen = store.seen, set()
                try:
                    archive.rebuild_catalog(store, catalog, b"made-up")
                    seen |= store.seen
                    gone = store.originals.keys() - store.objects.keys()
                    noticed |= gone & catalog.object_sizes().keys() | store.noticed
                finally:
                    store.noticed, store.seen = noticed, seen
            elif step == "other machine":
                catalog, store.noticed, store.seen = machines[number % len(machines)]
            elif step in ("cut off", "no answer"):
                store.countdown = number
                store.failure = Stopped if step == "cut off" else archive.TransferError
            elif step == "hide":
                names = sorted(n for n in store.objects if "/catalog/" in n)
                store.hidden = names[number % len(names)] if names else None
            elif step == "harm a session":
                store.harm(archive.SESSION_PREFIX, number // 4, gone=bool(number % 2))
            elif step == "harm the catalog":
                store.harm(archive.CATALOG_PREFIX, number // 4, gone=bool(number % 2))
            elif step == "swap the catalog":
                store.swap(archive.CATALOG_PREFIX, number)
            elif step == "heal":
                for _, noticed, _ in machines:
                    noticed.clear()
                store.heal()
                store.countdown = store.hidden = None
        except (ArchiveError, Stopped):
            assert turn < len(steps), f"{step} still refused once all was healed"
        if step not in ("cut off", "no answer"):
            store.countdown = None

        # Nothing ever starts a second chain beside the first.
        healed, parts = store.as_if_healed(), {}
        for name, data in healed.objects.items():
            if name.startswith(archive.CATALOG_PREFIX):
                parts.setdefault(archive._part_number(name), set()).add(data[32:])
        assert all(len(contents) == 1 for contents in parts.values())
        if turn >= len(steps) and step != "heal" and step != "rebuild":
            assert clean, f"{step} still complains once all was healed"
        if clean and steady:
            # A check answers for the bucket as it is. A push answers for all
            # but the harm that this machine has never met.
            as_is = step == "verify"
            left = store.originals if as_is else store.noticed
            claimed = catalog.conn.execute(
                "SELECT session_id FROM objects WHERE state = 'verified'"
            )
            claimed = {session_id for (session_id,) in claimed}
            assert claimed <= restorable(store.as_if_healed(but=left))
            assert as_is or claimed == {unit.main.session_id for unit in units}
            event(f"{step} was clean with{'' if left else 'out'} harm left")


def test_junk_in_the_catalog_does_not_block_recovery(world, tmp_path):
    session_id, _ = world.add()
    world.push()
    world.store.objects[archive.CATALOG_PREFIX + "000002-junk"] = b"junk"
    fresh = Catalog(tmp_path / "new.db")
    found = archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert (found.sessions, found.set_aside, found.broken) == (1, 1, False)
    archive.restore_session(
        world.store, fresh, session_id, world.key.identity, dest=tmp_path / "out"
    )


@pytest.mark.parametrize("head", ["", "1", "1 ab", "HEAD 1 "])
def test_a_short_head_proves_nothing(world, tmp_path, head):
    world.add()
    world.push()
    with pytest.raises(ArchiveError, match="16"):
        archive.rebuild_catalog(
            world.store, Catalog(tmp_path / "new.db"), world.key.identity, head
        )


# --- What never goes up ----------------------------------------------------


def test_only_the_allowed_repository_goes_up(world):
    good, _ = world.add()
    worktree, _ = world.add(repo=world.repo / ".claude" / "worktrees" / "w")
    world.add(repo=world.home / "secret-client")
    world.add(repo=world.home / "elsewhere")
    world.add(repo=world.home)
    world.add(repo=world.repo / "nested-private-repo")
    world.add(visibility="private")
    world.add(repo_root=None, workspace_root=str(world.repo / "sub"))
    world.add(repo_root=None, workspace_root=str(world.home))
    world.add(parent_thread_id="unknown-parent")
    world.add(touched=[str(world.home / "secret-client" / "a.txt")])
    world.add(touched=[str(world.home / "elsewhere" / "a.txt")])
    world.add(touched=["../../elsewhere/a.txt"])
    world.add(tools=["Read", "mcp__mail__search"])
    world.add(tools=["_search_emails"])
    lone = world.home / ".claude" / "projects" / "-p" / "gone" / "subagents" / "a.jsonl"
    world.add(path=lone)
    twice, _ = world.add()
    world.add(path=world.home / "twice.jsonl")
    world.add(path=world.home / "twice.jsonl")
    removed = world.repo / ".claude" / "worktrees" / "gone"
    gone, _ = world.add(repo_root=None, workspace_root=str(removed))
    assert world.allowed() == {good, worktree, gone, twice}


@pytest.mark.parametrize(
    ("rule", "over"),
    [
        ("path-contains hush", {"git_branch": "x-HUSH-y"}),
        ("component-contains quarantine", {"worktree_root": "/a/My-Quarantine/b"}),
        ("name-contains odd", {"workspace_root": "/a/very-odd-one"}),
        ("prefix ~/code/open-repo/part", {"workspace_root": "~/code/Open-Repo/part-2"}),
    ],
)
def test_each_directive_excludes(world, rule, over):
    world.add(**over)
    world.write_lists([rule])
    assert world.choose().counts["excluded_sessions"] == 1


def test_id_and_ending_files_exclude(world, tmp_path):
    named, _ = world.add()
    world.add(worktree_root=str(world.repo / "job-name.tar"))
    kept, _ = world.add()
    (tmp_path / "ids").write_text(f"{named}\n")
    (tmp_path / "ends").write_text("-name.tar\n")
    world.write_lists([f"ids-file {tmp_path}/ids", f"endings-file {tmp_path}/ends"])
    assert world.allowed() == {kept}
    world.write_lists(["prefix /nowhere"], ids=[kept, named])
    assert world.choose().counts["excluded_sessions"] == 2

    pin = hashlib.sha256((tmp_path / "ids").read_bytes()).hexdigest()
    world.write_lists([f"ids-file {tmp_path}/ids@{pin}"])
    assert named not in world.allowed()
    (tmp_path / "ids").write_text("something-else\n")
    with pytest.raises(policy.PolicyError, match="changed"):
        world.choose()


@pytest.mark.parametrize("main_first", [True, False])
def test_the_worst_member_decides_in_any_order(world, main_first):
    unsure = [str(world.home / "elsewhere" / "a")]
    excluded = [str(world.home / "secret-client" / "a")]
    first, last = (unsure, excluded) if main_first else (excluded, unsure)
    main, _ = world.add(touched=first)
    child, _ = world.add(touched=last, parent_session_id=main)
    chosen = world.choose()
    assert chosen.counts["excluded_sessions"] == 2
    assert chosen.excluded_ids == {main, child}


def test_an_unsure_session_that_touched_an_excluded_folder_is_excluded(world):
    session_id, _ = world.add(
        workspace_root=None, touched=[str(world.home / "secret-client" / "a")]
    )
    assert world.choose().excluded_ids == {session_id}


@settings(max_examples=30, deadline=None)
@given(
    parents=st.lists(st.integers(0, 7), min_size=8, max_size=8),
    bad=st.sets(st.integers(0, 7), min_size=1, max_size=3),
)
def test_one_excluded_session_keeps_its_whole_family_home(parents, bad):
    rows = [
        policy.IndexedSession(
            f"s{i}",
            {
                "session_id": f"s{i}",
                "parent_session_id": f"s{p}" if p != i else None,
                "source_path": f"/p/{i}.jsonl",
                "repo_root": "/r",
                "workspace_root": "/r",
                "file_size": 1,
                "git_branch": "stop" if i in bad else None,
                "visibility": "unlisted",
            },
        )
        for i, p in enumerate(parents)
    ]
    linked = {i: {i} for i in range(8)}
    for _ in range(8):
        for i, p in enumerate(parents):
            joined = linked[i] | linked[p]
            for j in joined:
                linked[j] = joined
    expected = {f"s{i}" for i in range(8) if not linked[i] & bad}
    rules = policy.Rules(allow=("/r",), contains=("stop",))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(policy, "load_sessions", lambda conn: rows)
        patch.setattr(policy, "touched_paths", lambda conn, session_id: [])
        patch.setattr(policy, "used_tools", lambda conn, session_id: set())
        chosen = policy.select(None, rules)
    assert {unit.main.session_id for unit in chosen.allowed} == expected


def test_excluded_and_unsure_transcripts_are_never_opened(world, monkeypatch):
    _, good = world.add()
    _, secret = world.add(repo=world.home / "secret-client")
    _, unsure = world.add(repo=world.home / "elsewhere")
    opened, real = [], os.open

    def spy(path, *args, **kwargs):
        opened.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    world.push()
    assert str(good) in opened
    assert str(secret) not in opened and str(unsure) not in opened


def _scan(rules, text, name="a/notes.txt", cuts=()):
    """Judge a text whose file hands it over in these pieces."""

    edges = [0, *sorted(cuts), len(text)]
    pieces = [text[a:b] for a, b in itertools.pairwise(edges) if a < b]
    handle = mock.Mock(read=lambda size: pieces.pop(0) if pieces else b"")
    return policy.scan(rules, frozenset(), name, handle)


def test_a_later_folder_or_an_excluded_id_in_the_text_is_noticed(world):
    secret, _ = world.add(repo=world.home / "secret-client")
    world.add(records=[{"cwd": str(world.repo)}, {"cwd": str(world.home / "other")}])
    world.add(records=[{"cwd": str(world.repo)}, {"forkedFrom": {"sessionId": secret}}])
    world.add(records=[{"cwd": str(world.repo)}, {"t": "see ~/Secret-Client/x"}])
    result = world.push()
    assert result.counts == {
        "left out after its text was checked (unsure)": 1,
        "left out after its text was checked (excluded)": 2,
    }
    assert not world.store.objects


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("cat {home}/elsewhere/notes.txt", policy.UNSURE),
        ("cat ~/elsewhere/notes.txt", policy.UNSURE),
        ("see {home}/code/open-repo/a.py.", policy.ALLOW),
        ("~/code/open-repo and a~/b and x/~/y", policy.ALLOW),
        ("ls {home}", policy.ALLOW),
        ("binary \0 data", policy.UNSURE),
        ("the hush project \0", policy.EXCLUDED),
        ('{{"source": {{"type": "base64", "data": "iVBO"}}}}', policy.UNSURE),
        ('"image_url":"data:image/png;base64,iVBO"', policy.UNSURE),
        ('{{"type":"tool_use","name":"mcp__mail__search"}}', policy.UNSURE),
        ('{{"input":"await tools.mcp__mail__search()"}}', policy.UNSURE),
        ('{{"text": "the \\"name\\": \\"mcp__mail\\" setting"}}', policy.ALLOW),
        ("then run mailtool list", policy.UNSURE),
        ("then run mcp__mailtool__list", policy.UNSURE),
        ("mailtools are nice", policy.ALLOW),
        ("the hush project", policy.EXCLUDED),
        ("aGhushA0", policy.ALLOW),
        ("open {home}/code/open-repo/ahushb/x", policy.EXCLUDED),
        ("a\\u002fquiet-place\\/b", policy.EXCLUDED),
        ('{{"workdir": "/srv/data"}}', policy.UNSURE),
        ("caf\\u00e9-client", policy.EXCLUDED),
        ("CAF\\u00C9-client and CAFÉ-CLIENT", policy.EXCLUDED),
        ("cafe\u0301-client", policy.EXCLUDED),
        ("cafe\\u0301-client", policy.EXCLUDED),
        ("cat ~/code/open-repo/..", policy.UNSURE),
        ("cat {home}/code/open-repo/../", policy.UNSURE),
        ("see ~/code/open-repo/... or ~/code/open-repo.", policy.ALLOW),
        ("cp ~/code/open-repo/ahidden-nameb/. to out", policy.EXCLUDED),
        ("cp {home}/code/open-repo/ahidden-nameb/.. to out", policy.EXCLUDED),
        ("cp ~/code/open-repo/ahidden-nameb/... to out", policy.EXCLUDED),
        ("cp /srv/\\ud83d\\ude00proj/a and \\ud83d", policy.EXCLUDED),
        ("cp /srv/\U0001f600proj/a", policy.EXCLUDED),
        # The folder's name in Claude Code's form, whichever way é is stored.
        ("in /tmp/-Users-x-caf--client/a", policy.EXCLUDED),
        ("in /tmp/-Users-x-cafe--client/a", policy.EXCLUDED),
        ('{{"cwd":"~\\u0000"}}', policy.UNSURE),
        ('{{"cwd":"~\\ud800/x"}}', policy.UNSURE),
        ('"cwd":"/ho\n"cwd":"/srv/xquiet-placex"', policy.EXCLUDED),
    ],
)
def test_what_the_text_check_notices(world, text, verdict):
    world.write_lists(
        [
            "path-contains hush",
            "component-contains quiet-place",
            "name-contains café-client",
            "name-contains hidden-name",
            "component-contains \U0001f600proj",
        ],
        words=["mailtool"],
    )
    rules = policy.load_rules(world.policy)
    assert _scan(rules, text.format(home=world.home).encode()) == verdict


def test_how_a_file_is_read_changes_no_verdict(world):
    world.write_lists(["path-contains hush"], words=["mailtool"])
    rules = policy.load_rules(world.policy)
    dice = random.Random(7)
    pieces = [
        "mailtools",
        "hushed",
        f"{world.home}/code/open-repo/a/b.py",
        "x" * 40,
        '"cwd":"' + f"{world.home}/code/open-repo" + '"',
        "/usr/bin/env",
    ]
    telling = ["mailtool", "hush", f"{world.home}/elsewhere/x", "~/elsewhere"]
    seen = Counter()
    for _ in range(400):
        words = dice.choices(pieces, k=dice.randint(1, 60))
        if dice.random() < 0.5:
            words.insert(dice.randint(0, len(words)), dice.choice(telling))
        text = "".join(word + dice.choice(' "\n') for word in words).encode()
        cuts = [dice.randint(0, len(text)) for _ in range(dice.randint(1, 5))]
        whole = _scan(rules, text)
        assert _scan(rules, text, cuts=cuts) == whole
        seen[whole] += 1
    assert min(seen[v] for v in (policy.ALLOW, policy.UNSURE, policy.EXCLUDED)) > 20


READ = 4 * 1024 * 1024


@pytest.mark.parametrize("length", [2, 16_383, 16_384, 16_385, READ + 1, 2 * READ + 9])
@pytest.mark.parametrize("before", [0, 1, 9, 5_000, 16_384])
def test_a_folder_is_read_whole_wherever_it_lies(world, length, before):
    rules = policy.load_rules(world.policy)
    for folder, verdict in (("/srv", policy.UNSURE), (world.repo, policy.ALLOW)):
        record = json.dumps({"cwd": f"{folder}/{'x' * length}"}).encode()
        text = b" " * (READ - before) + record + b"\n"
        found = policy.scan(rules, frozenset(), "a.jsonl", io.BytesIO(text))
        assert found == verdict


def test_a_cut_at_any_point_of_a_record_changes_no_verdict(world):
    rules = policy.load_rules(world.policy)
    for folder, verdict in (
        ("/srv/data", policy.UNSURE),
        (world.repo, policy.ALLOW),
        (world.home / "secret-client", policy.EXCLUDED),
    ):
        text = json.dumps({"n": 1, "cwd": str(folder), "m": 2}).encode() + b"\n"
        for cut in range(len(text)):
            for width in (1, 5, 40):
                assert _scan(rules, text, "a.jsonl", (cut, cut + width)) == verdict


def test_a_transcript_broken_off_at_any_point_is_unsure(world):
    rules = policy.load_rules(world.policy)
    first = json.dumps({"cwd": str(world.repo)}).encode() + b"\n"
    text = first + json.dumps({"t": "é", "cwd": str(world.repo)}, indent=None).encode()
    for end in range(len(text)):
        whole = end in (len(first) - 1, len(first))
        expected = policy.ALLOW if whole else policy.UNSURE
        assert _scan(rules, text[:end], "a.jsonl") == expected, end
    assert _scan(rules, text, "a.jsonl") == policy.ALLOW


@pytest.mark.parametrize(
    ("name", "text", "verdict"),
    [
        ("a.jsonl", '{{"cwd":{repo}}}', policy.ALLOW),
        ("a.jsonl", '{{"cwd":{repo}}}\n\n{{"cwd":null}}\n', policy.ALLOW),
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"workdir" : {repo}}}', policy.ALLOW),
        # A missing folder.
        ("a.jsonl", "", policy.UNSURE),
        ("a.jsonl", '{{"n":1}}', policy.UNSURE),
        ("a.jsonl", '{{"cwd":null}}', policy.UNSURE),
        ("a/subagents/b.jsonl", '{{"n":1}}', policy.UNSURE),
        ("a/workflows/journal.jsonl", '{{"n":1}}', policy.ALLOW),
        ("a/notes.txt", "nothing about a folder", policy.ALLOW),
        # Codex once gave the folder in a message; a call's folder isn't it.
        (
            "a.jsonl",
            '{{"t":"<cwd>/a</cwd>","arguments":"{{\\"workdir\\":\\"/usr\\"}}"}}',
            policy.UNSURE,
        ),
        # A folder that is no whole string.
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"cwd":""}}', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"cwd":7}}', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"cwd":[{repo}]}}', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"workdir":{{"a":{repo}}}}}', policy.UNSURE),
        ("a/notes.txt", '"cwd": {repo}', policy.ALLOW),
        ("a/notes.txt", '"cwd": "/usr/bin', policy.UNSURE),
        ("a/notes.txt", '"cwd":', policy.UNSURE),
        ("a/notes.txt", '"cwd"', policy.UNSURE),
        ("a/notes.txt", '"cwd": nullable', policy.UNSURE),
        # A record that does not parse.
        ("a.jsonl", '{{"cwd":{repo}}}\n{{"n":', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}} {{"n":1}}', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}}\n5', policy.UNSURE),
        ("a.jsonl", '{{"cwd":{repo}}}\n["a"]', policy.UNSURE),
        ("a/workflows/journal.jsonl", '{{"n":', policy.UNSURE),
        pytest.param(
            "a.jsonl",
            '{{"cwd":{repo}}}\n' + "[" * 200_000,
            policy.UNSURE,
            id="nested too deep",
        ),
    ],
)
def test_what_cannot_be_read_whole_is_unsure(world, name, text, verdict):
    rules = policy.load_rules(world.policy)
    text = text.format(repo=json.dumps(str(world.repo))).encode()
    assert _scan(rules, text, name) == verdict
    if verdict == policy.ALLOW:
        assert _scan(rules, text + b"\xff", name) == policy.UNSURE  # Not UTF-8.


@pytest.mark.parametrize(
    ("arguments", "verdict"),
    [
        ({"cmd": "ls"}, policy.ALLOW),
        ({"cmd": "ls", "workdir": None}, policy.ALLOW),
        ({"cmd": "ls", "workdir": "{repo}/a"}, policy.ALLOW),
        ({"cmd": "ls", "workdir": "/srv/data"}, policy.UNSURE),
        ({"cmd": "ls", "workdir": "../other-repo"}, policy.UNSURE),
        ({"cmd": "ls", "workdir": 7}, policy.UNSURE),
        ({"cmd": "ls", "workdir": ""}, policy.UNSURE),
        ({"cmd": "ls", "workdir": "/srv/xquietx"}, policy.EXCLUDED),
        ({"calls": [{"cwd": "/srv/data"}]}, policy.UNSURE),
        ({"arguments": json.dumps({"cwd": "/srv/data"})}, policy.UNSURE),
        ("not JSON", policy.UNSURE),
        ('{"workdir": "/srv', policy.UNSURE),
    ],
)
def test_a_folder_inside_a_calls_arguments_is_read(world, arguments, verdict):
    world.write_lists(["component-contains quiet"])
    rules = policy.load_rules(world.policy)
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments).replace("{repo}", str(world.repo))
    call = {"type": "function_call", "name": "exec_command", "arguments": arguments}
    text = json.dumps({"cwd": str(world.repo)}) + "\n" + json.dumps(call)
    assert _scan(rules, text.encode(), "a.jsonl") == verdict
    # What a tool printed is no call of this session.
    text = json.dumps({"cwd": str(world.repo)}) + "\n" + json.dumps({"output": text})
    expected = policy.EXCLUDED if verdict == policy.EXCLUDED else policy.ALLOW
    if "quiet" not in arguments:
        assert _scan(rules, text.encode(), "a.jsonl") == expected


@pytest.mark.parametrize(
    ("code", "verdict"),
    [
        ('await tools.exec_command({cmd: "ls"})', policy.ALLOW),
        ('await tools.exec_command({cmd: "ls", workdir: "/srv"})', policy.UNSURE),
        ('await tools.exec_command({"workdir": "/srv"})', policy.UNSURE),
    ],
)
def test_a_folder_inside_a_calls_code_cannot_be_read(world, code, verdict):
    rules = policy.load_rules(world.policy)
    call = {"type": "custom_tool_call", "name": "exec", "input": code}
    text = json.dumps({"cwd": str(world.repo)}) + "\n" + json.dumps(call)
    assert _scan(rules, text.encode(), "a.jsonl") == verdict


def test_a_file_too_long_to_read_whole_is_unsure(world, monkeypatch):
    rules = policy.load_rules(world.policy)
    text = json.dumps({"cwd": str(world.repo)}).encode()
    monkeypatch.setattr(policy, "_SCAN_LIMIT", len(text))
    assert _scan(rules, text, "a.jsonl") == policy.ALLOW
    assert _scan(rules, text + b"\n", "a.jsonl", (3, 20)) == policy.UNSURE


@pytest.mark.parametrize(
    "gap",
    [
        {"visibility": "odd"},
        {"touched": [""]},
        {"touched": [" "]},
        {"touched": ["~\0"]},
        {"tools": [""]},
        {"tools": [" "]},
        {"tools": ["unknown"]},  # How Logpile records a call without a name.
    ],
)
def test_a_gap_in_what_the_index_says_is_unsure(world, gap):
    world.add(**gap)
    chosen = world.choose()
    assert not chosen.allowed and chosen.counts["unsure_sessions"] == 1


def test_an_index_without_every_column_is_not_judged(world):
    world.add()
    for name in policy._SESSION_COLUMNS:
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            columns = ", ".join(c for c in policy._SESSION_COLUMNS if c != name)
            conn.execute(f"CREATE TABLE sessions ({columns})")
            with pytest.raises(policy.PolicyError, match="columns"):
                policy.load_sessions(conn)


def test_a_session_without_an_id_is_unsure(world):
    rules = policy.load_rules(world.policy)
    facts = dict.fromkeys(policy._SESSION_COLUMNS)
    facts |= {"source_path": "/a.jsonl", "file_size": 1, "visibility": "public"}
    facts |= {"workspace_root": str(world.repo)}
    for session_id, verdict in (("a", policy.ALLOW), ("", policy.UNSURE)):
        facts["session_id"] = session_id
        session = policy.IndexedSession(session_id, facts)
        assert policy._judge_facts(rules, session) == verdict


def test_names_with_accents_match_in_either_form(world):
    world.write_lists(["component-contains café-client"])
    for name in ("cafe\u0301-client", "CAF\u00c9-Client"):
        world.add(touched=[f"{world.repo}/{name}/a"])
    chosen = world.choose()
    assert chosen.counts["excluded_sessions"] == 2 and not chosen.allowed


def test_new_rules_do_not_reuse_an_older_answer(world, monkeypatch):
    before = policy.load_rules(world.policy).digest
    monkeypatch.setattr(policy, "_RULES_VERSION", b"another")
    assert policy.load_rules(world.policy).digest != before


_SHORT = st.text("/ab-", max_size=9)


@settings(max_examples=2_000, deadline=None)
@given(value=_SHORT, roots=st.lists(_SHORT, max_size=6), ids=st.lists(_SHORT))
def test_the_quick_lookups_answer_like_plain_loops(value, roots, ids):
    longest = max(
        (len(r) for r in roots if value == r or value.startswith(r + "/")), default=0
    )
    assert policy._deepest(value, frozenset(roots)) == longest
    rules = policy.Rules(allow=(), ids=tuple(ids))
    assert rules._holds_id(value) == any(item in value for item in ids)


@pytest.mark.parametrize(
    "spoil",
    [
        lambda w: (w.lists / "exclude").unlink(),
        lambda w: (w.lists / "exclude").write_text("# only a comment\n"),
        lambda w: (w.lists / "exclude").write_text("hide /a\n"),
        lambda w: (w.lists / "exclude").write_text("prefix\n"),
        lambda w: (w.lists / "exclude").write_text("ids-file /not/there\n"),
        lambda w: (w.lists / "exclude").write_bytes(b"\xff\xfe"),
        lambda w: (w.lists / "allow").write_text(str(w.home) + "\n"),
        lambda w: (w.lists / "allow").write_text("/\n"),
        lambda w: w.policy.write_text("{}"),
        lambda w: w.policy.write_text('{"alow": []}'),
        lambda w: w.policy.unlink(),
    ],
)
def test_a_doubtful_list_stops_everything(world, spoil):
    world.add()
    spoil(world)
    with pytest.raises(policy.PolicyError):
        world.choose()


# --- Commands --------------------------------------------------------------


def test_plan_prints_counts_and_no_names(world):
    session_id, path = world.add()
    world.add(repo=world.home / "secret-client")
    result = CliRunner().invoke(
        archive_cli.archive_group,
        ["plan", "--policy", str(world.policy), "--db", str(world.db)],
    )
    assert result.exit_code == 0, result.output
    assert "may go up: 1 sessions" in result.output
    for secret in (session_id, path.name, "secret-client", str(world.home)):
        assert secret not in result.output


@pytest.mark.parametrize("command", [["init"], ["restore", "x"], ["rebuild"]])
def test_agents_cannot_run_the_key_commands(command, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    result = CliRunner().invoke(archive_cli.archive_group, command)
    assert result.exit_code == 1 and "only the owner" in result.output


@pytest.fixture
def owner(world, tmp_path, monkeypatch):
    """The commands, with a made-up bucket, state folder and owner's key."""

    state = tmp_path / "state"
    own = state / archive.key_file_name(world.key.recipient)
    own.write_text("-----BEGIN AGE ENCRYPTED FILE-----\nmade up\n")
    monkeypatch.setattr(archive_cli, "STATE", state)
    monkeypatch.setattr(archive_cli, "TRIAL", 2)
    monkeypatch.setattr(archive_cli, "_store", lambda: world.store)
    monkeypatch.setattr(archive_cli, "_owner_only", lambda: None)
    monkeypatch.setattr(archive, "load_identity", lambda path: world.key.identity)

    def run(*args):
        if args[0] == "push":
            args += ("--policy", str(world.policy), "--db", str(world.db))
        return CliRunner().invoke(archive_cli.archive_group, list(args))

    return run


def test_push_stops_after_the_trial_until_the_owner_opened_an_object(world, owner):
    secrets = [str(world.home)]
    for index in range(5):
        session_id, path = world.add(text=str(index))
        secrets += [session_id, path.name]
    first = owner("push")
    assert first.exit_code == 0 and "uploaded: 2" in first.output, first.output
    again = owner("push")
    assert again.exit_code == 1 and "verify --open" in again.output
    assert owner("verify").exit_code == 0
    assert owner("push").exit_code == 1  # A check without the key is not enough.
    opened = owner("verify", "--open")
    assert opened.exit_code == 0 and "opened and equal: 2" in opened.output
    rest = owner("push")
    assert rest.exit_code == 0 and "uploaded: 3" in rest.output, rest.output
    for text in secrets:
        assert text not in first.output + again.output + opened.output + rest.output


def test_the_trial_limit_never_leaves_checked_sessions_unlisted(
    world, owner, tmp_path, monkeypatch
):
    for index in range(3):
        world.add(text=str(index))
    real = archive.publish_catalog
    calls = []

    def stop(*args):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(archive, "publish_catalog", stop)
    assert owner("push").exit_code == 1
    monkeypatch.setattr(archive, "publish_catalog", real)
    result = owner("verify")
    assert result.exit_code == 1 and "not in the stored catalog yet: 2" in result.output
    assert "verify --open" in owner("push").output
    assert owner("verify").exit_code == 0
    fresh = Catalog(tmp_path / "new.db")
    found = archive.rebuild_catalog(world.store, fresh, world.key.identity)
    assert found.sessions == 2


def test_only_a_clean_check_with_the_key_ends_the_trial(world, owner, monkeypatch):
    for index in range(3):
        world.add(text=str(index))
    real, calls = archive.publish_catalog, []

    def stop(*args):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(archive, "publish_catalog", stop)
    assert owner("push").exit_code == 1
    monkeypatch.setattr(archive, "publish_catalog", real)
    assert owner("verify", "--open").exit_code == 1  # Two are not listed yet.
    assert "verify --open" in owner("push").output
    assert len(world.session_objects()) == 2
    assert owner("verify", "--open", "--sample", "1").exit_code == 0
    assert "verify --open" in owner("push").output  # One of two is not enough.
    assert owner("verify", "--open").exit_code == 0
    assert "uploaded: 1" in owner("push").output


def test_a_rebuild_does_not_start_the_trial_again(world, owner, tmp_path, monkeypatch):
    for index in range(3):
        world.add(text=str(index))
    assert "uploaded: 2" in owner("push").output
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    assert owner("rebuild").exit_code == 0
    assert "verify --open" in owner("push").output
    assert len(world.session_objects()) == 2


def test_a_session_damaged_during_the_trial_can_be_sent_again(world, owner):
    for index in range(3):
        world.add(text=str(index))
    owner("push")
    name = world.session_objects()[0]
    world.store.objects[name] = world.store.objects[name][:-1] + b"?"
    assert owner("verify", "--open").exit_code == 1
    assert "uploaded: 1" in owner("push").output
    assert owner("verify", "--open").exit_code == 0
    assert owner("push").exit_code == 0


def test_push_reports_a_session_it_could_not_read(world, owner, monkeypatch):
    world.add()

    def gone(unit):
        raise archive.SourceChanged("gone")

    monkeypatch.setattr(archive, "session_members", gone)
    result = owner("push")
    assert result.exit_code == 1 and "changed or unreadable: 1" in result.output


def test_rebuild_and_restore_commands_on_a_new_machine(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add(side=world.side)
    owner("push")
    before = snapshot(world.home)
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    rebuilt = owner("rebuild")
    assert rebuilt.exit_code == 0 and "1 archived objects" in rebuilt.output
    restored = owner("restore", session_id)
    assert restored.exit_code == 0, restored.output
    assert snapshot(world.home) == before
    assert owner("push").exit_code == 0


def test_a_key_file_always_belongs_to_the_archives_key(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add()
    owner("push")
    shutil.rmtree(world.home / ".claude")
    armor = "-----BEGIN AGE ENCRYPTED FILE-----\n"
    right = tmp_path / "right.age"
    right.write_text(armor + "right\n")
    state = tmp_path / "other-mac"
    state.mkdir()
    other = OneTimeKey.like(CLASSIC)
    stale = state / archive.key_file_name(other.recipient)
    stale.write_text(armor + "stale\n")
    keys = {right.read_bytes(): world.key, stale.read_bytes(): other}
    monkeypatch.setattr(archive_cli, "STATE", state)
    monkeypatch.setattr(
        archive, "load_identity", lambda path: keys[path.read_bytes()].identity
    )
    assert owner("rebuild", "--key", str(right)).exit_code == 0
    own = state / archive.key_file_name(world.key.recipient)
    assert own.read_bytes() == right.read_bytes() and stale.exists()
    assert owner("restore", session_id).exit_code == 0
    assert owner("verify", "--open").exit_code == 0


def test_nothing_is_written_to_the_wrong_bucket(world, owner):
    world.add()
    owner("push")
    other = MemoryStore()
    other.place = "elsewhere"
    world.store = other
    result = owner("push")
    assert result.exit_code == 1 and "another bucket" in result.output
    assert not other.objects


def test_init_can_be_repeated_until_both_copies_work(
    world, owner, tmp_path, monkeypatch
):
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "fresh")
    made = []

    def make(path):
        assert not path.exists()
        path.write_text("sealed")
        made.append(path)
        return world.key.recipient

    def wrong(path):
        raise ArchiveError("The key file could not be opened.")

    monkeypatch.setattr(archive, "make_owner_key", make)
    monkeypatch.setattr(archive, "load_identity", wrong)
    assert owner("init").exit_code == 1
    monkeypatch.setattr(archive, "load_identity", lambda path: world.key.identity)
    runner = CliRunner()
    assert (
        runner.invoke(archive_cli.archive_group, ["init"], input="y\n").exit_code == 0
    )
    again = runner.invoke(archive_cli.archive_group, ["init"], input="y\n")
    assert again.exit_code == 1 and "already has its key" in again.output
    assert (tmp_path / "fresh" / archive.key_file_name(world.key.recipient)).exists()
    assert len(made) == 2
