"""The encrypted archive, on made-up sessions with throwaway keys."""

import contextlib
import hashlib
import io
import itertools
import json
import os
import random
import secrets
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

from logpile import agents, archive, archive_cli
from logpile import archive_policy as policy
from logpile.archive import ArchiveError, Catalog, IntegrityError, OneTimeKey
from logpile.archive_gate import Keeper
from logpile.backup import discover_raw_paths
from logpile.db import init_db

if not all(shutil.which(tool) for tool in ("age", "age-keygen", "zstd")):
    if os.environ.get("CI"):
        raise RuntimeError("CI must install age and zstd for these tests")
    pytest.skip("needs age and zstd", allow_module_level=True)

CLASSIC = "age1" + "q" * 58  # Selects the key kind that every age version has.
ARMOR = b"-----BEGIN AGE ENCRYPTED FILE-----\n"
OLD_NS = time.time_ns() - 40 * 86_400 * 10**9 + 123_456_789


# Nothing is closed or hidden on this machine.
OPEN = mock.Mock(**{"kept.return_value": set()})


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
        self.state = tmp_path / "state"
        self.catalog = Catalog(self.state / "catalog.db")
        self.catalog.set(checked_recipient=self.key.recipient)
        self.catalog.pass_trial()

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
            rules = policy.load_rules(self.policy)
            return policy.select(conn, rules, Keeper(self.db, self.home))
        finally:
            conn.close()

    def allowed(self):
        return {unit.main.session_id for unit in self.choose().allowed}

    def push(self, **over):
        options = {"settle_days": 14, "still_allowed": lambda: True, **over}
        us = self.store, self.catalog
        listing = archive.check_ready(*us, self.key.recipient)
        return archive.push(*us, self.choose(), self.key.recipient, listing, **options)

    def verify(self, sample=None, *, key=False, recovery=None):
        return archive.verify(
            self.store,
            self.catalog,
            sample,
            self.key.identity if key else None,
            recovery,
        )

    def catalog_now(self):
        """The catalog that the commands use."""

        return Catalog(archive_cli.STATE / "catalog.db")

    def rebuild(self, name="catalog.db"):
        """Rebuild this local catalog, or start one on a new machine."""

        self.catalog.close()
        self.catalog = Catalog(self.state / name)
        found = archive.rebuild_catalog(self.store, self.catalog, self.key.identity)
        if self.catalog.trial() is None:
            self.catalog.pass_trial()
        return found

    def keep_recovery(self, key=None, sealed=b"sealed"):
        """Store the key file and the note, and return both by name."""

        files = archive.recovery_files(
            (key or self.key).recipient, ARMOR + sealed, b"note"
        )
        archive.store_recovery(self.store, files, archive.Patience(self.store))
        return files

    def restore(self, session_id, **over):
        return archive.restore_session(
            self.store, self.catalog, session_id, self.key.identity, **over
        )

    def session_objects(self):
        return [n for n in self.store.objects if n.endswith("/data")]

    def record_objects(self):
        return [n for n in self.store.objects if "/record-" in n]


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

    assert result.counts == {"uploaded": 1} and not result.stopped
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
    world.catalog.set(checked_recipient=OneTimeKey.like(CLASSIC).recipient)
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
    with pytest.raises(IntegrityError, match="differs"):
        world.push()
    assert not world.catalog.ids()


def test_an_object_that_lacks_a_file_is_never_recorded(world, monkeypatch):
    world.add(side=world.side)
    real = archive._read_members

    def lose_one(*args):
        seen = real(*args)
        seen.popitem()
        return seen

    monkeypatch.setattr(archive, "_read_members", lose_one)
    with pytest.raises(IntegrityError):
        world.push()
    assert not world.catalog.ids()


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
    assert world.verify()[archive.DAMAGED] == 2


def test_a_file_that_changes_while_read_is_not_recorded(world, monkeypatch):
    _, path = world.add(text="x" * 50_000)
    real = archive.scan_members

    def grow(*args):
        verdict = real(*args)
        with path.open("a") as handle:
            handle.write("{}\n")
        return verdict

    monkeypatch.setattr(archive, "scan_members", grow)
    assert world.push().counts == {archive.UNREAD: 1}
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
        if len(calls) == 3:  # The second session's data; each has a record too.
            raise KeyboardInterrupt
        return real(*args)

    setattr(world.store, moment, stop)
    with pytest.raises(KeyboardInterrupt):
        world.push()
    setattr(world.store, moment, real)
    result = world.push()
    assert result.counts == {"uploaded": 2, "already archived": 1}
    counts = world.verify()
    assert counts["downloaded and equal"] == 3 and not _bad(counts)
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
    assert world.verify()[archive.DAMAGED] == 1
    assert world.push().counts == {"uploaded": 1}
    counts = world.verify(key=True)
    assert counts["opened and equal"] == 1 and not _bad(counts)


def _bad(counts):
    return {reason for reason in archive.BAD if counts[reason]}


@pytest.mark.parametrize("found", ["gone", "changed", "silent"])
def test_what_a_restore_finds_out_is_kept(world, tmp_path, found):
    session_id, _ = world.add()
    world.push()
    name = world.session_objects()[0]
    whole = world.store.objects[name]
    with pytest.MonkeyPatch.context() as patch:
        if found == "gone":
            del world.store.objects[name]
        elif found == "changed":
            world.store.objects[name] = whole[:-1] + bytes([whole[-1] ^ 1])
        else:
            _silent(world, patch, {name})
        with pytest.raises(ArchiveError):
            world.restore(session_id, dest=tmp_path / "out")
        assert world.catalog.find(session_id)[0].read_back is None
        if found != "silent":
            assert world.push().counts == {"uploaded": 1}
            return
    world.restore(session_id, dest=tmp_path / "out")
    assert world.catalog.find(session_id)[0].read_back
    # A key that doesn't open the right bytes says nothing about them.
    world.key = OneTimeKey.like(CLASSIC)
    with pytest.raises(ArchiveError) as refused:
        world.restore(session_id, dest=tmp_path / "other")
    assert refused.type is ArchiveError
    assert world.catalog.find(session_id)[0].read_back


def test_other_bytes_right_after_an_upload_stop_a_push(world):
    for index in range(2):
        world.add(text=str(index))
    for cut in (lambda data: data[:20], lambda data: b"", lambda data: data + b"x"):
        world.store.on_get = lambda name, data, cut=cut: (
            cut(data) if name.endswith("/data") else data
        )
        before = len(world.session_objects())
        with pytest.raises(IntegrityError, match="differs"):
            world.push()
        assert len(world.session_objects()) == before + 1
    assert not world.catalog.ids()


def _plant(world, version, **wrong):
    """Store a second sound record for a version, which says something else."""

    archive._send_record(
        *(world.store, mock.Mock(), {**version.facts, **wrong}),
        *(world.key.recipient, archive.read_listing(world.store)),
    )


@pytest.mark.parametrize("wrong", [{"source": "x"}, {"sha256": "0" * 64}])
@pytest.mark.parametrize("told_by", ["rebuild", "restore", "verify"])
def test_what_was_noted_wrongly_is_found_out_and_said(world, tmp_path, told_by, wrong):
    session_id, _ = world.add()
    world.push()
    version = world.catalog.find(session_id)[0]
    _plant(world, version, **wrong)
    real = world.store.sizes
    with pytest.MonkeyPatch.context() as patch:
        # The first listing leaves the right record out.
        patch.setattr(
            world.store,
            "sizes",
            lambda prefix: ((n, s) for n, s in real(prefix) if n != version.record),
        )
        assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 0)
    noted = world.catalog.find(session_id)[0].facts
    assert noted != version.facts
    if told_by == "restore":  # A wrong hash is taken for damage.
        with pytest.raises(
            IntegrityError if "sha256" in wrong else archive.Contradiction
        ):
            world.restore(session_id, dest=tmp_path / "out")
    elif told_by == "verify":
        reason = archive.DAMAGED if "sha256" in wrong else archive.MISTAKEN
        assert _bad(world.verify(key=True)) == {reason}
    if told_by != "rebuild" and "sha256" not in wrong:
        # It is kept, every check says so from now on, and what was noted stays.
        for _ in range(2):
            assert _bad(world.verify()) == {archive.MISTAKEN}
        assert world.catalog.find(session_id)[0].facts == noted
        assert not world.catalog.get(version.id).read_back
        # As long as it isn't cleared up, it doesn't count, so the session goes up.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(archive, "upload_session", mock.Mock(return_value="sent"))
            assert world.push().counts == {"sent": 1}
    # A rebuild asks the session itself, and that counts.
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 0, 0)
    assert not world.catalog.mistaken()
    assert world.catalog.find(session_id)[0].facts == version.facts
    world.restore(session_id, dest=tmp_path / "out")
    assert not _bad(world.verify(key=True))
    assert world.push().counts == {"already archived": 1}


def test_a_known_version_outlives_a_record_that_contradicts_it(world):
    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    _plant(world, version, source="x")
    for harm in (None, "record", "data"):
        # Whether its own record or its data can be read or not.
        if harm:
            name = f"{archive.SESSION_PREFIX}{version.id}/data"
            name = name if harm == "data" else version.record
            world.store.objects[name] = world.store.objects[name][:-1]
        lost = harm == "data"
        assert world.rebuild("catalog.db") == archive.Rebuilt(1, 1, 0, lost)
        assert not world.catalog.mistaken()
        assert world.catalog.get(version.id).facts == version.facts


def test_a_new_record_is_believed_only_if_the_others_can_be_read(world):
    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    _plant(world, version, source="x")
    world.store.objects[version.record] = b"damaged"
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 0)
    assert world.catalog.get(version.id).facts == version.facts


@pytest.mark.parametrize("fate", ["damaged", "gone", "silent", "silent once"])
def test_a_new_machine_makes_good_what_no_record_agrees_on(world, fate):
    """Its records contradict each other, and the data can't tell who is right."""

    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    _plant(world, version, source="x")
    data = archive._data_name(version.id)
    whole = world.store.objects[data]
    with pytest.MonkeyPatch.context() as patch:
        if fate == "damaged":
            world.store.objects[data] = whole[:-1]
        elif fate == "gone":
            del world.store.objects[data]
        else:
            _silent(world, patch, {data})
        found = world.rebuild("new.db")
        assert (found.added, found.unreadable, found.silent) == (
            (1, 0, 1) if "silent" in fate else (1, 1, 0)
        )
        if fate != "silent once":
            # It goes up again, and then nothing asks for a rebuild any more.
            assert world.push().counts["uploaded"] == 1
            for _ in range(2):
                counts = world.verify(key=True)
                assert not _bad(counts) and counts["replaced by a good version"] == 1
                assert world.rebuild("new.db").clean
                assert world.push().clean
            return
    # Now it answers, and tells what it is.
    assert world.rebuild("new.db").clean
    assert world.catalog.get(version.id).facts == version.facts
    assert world.push().counts == {"already archived": 1}
    assert not _bad(world.verify(key=True))


@pytest.mark.parametrize("again", ["answers", "is damaged", "is whole again"])
def test_a_session_is_never_hidden_by_a_wrong_record(world, tmp_path, again):
    """It names the files of another session, which are stored here as well."""

    here, _ = world.add(text="here")
    away, path = world.add(text="away")
    world.push()
    ours, version = (world.catalog.find(i)[0] for i in (here, away))
    names = ("session_id", "files", "stem", "source_path")
    while True:  # Until the wrong one comes first.
        _plant(world, version, **{key: ours.facts[key] for key in names})
        records = sorted(n for n in world.record_objects() if version.id in n)
        if records[0] != version.record:
            break
        wrong = next(n for n in records if n != version.record)
        del world.store.objects[wrong]
    path.unlink()
    for name in list(world.store.objects):  # The one that is here must go up again.
        if ours.id in name:
            del world.store.objects[name]
    data = archive._data_name(version.id)
    whole = world.store.objects[data]
    with pytest.MonkeyPatch.context() as patch:
        if again == "answers":
            _silent(world, patch, {data})
        else:
            world.store.objects[data] = whole[:-1]
        assert not world.rebuild("new.db").clean
        world.push()
    if again == "is damaged":
        # What was lost can't be told, so each rebuild says that something was.
        for _ in range(2):
            assert world.rebuild("new.db").unreadable == 1
        return
    world.store.objects[data] = whole
    assert world.rebuild("new.db").clean
    world.restore(away, dest=tmp_path / "out")
    assert not _bad(world.verify(key=True))


@pytest.mark.parametrize("wrong", ["source", "size"])
def test_a_wrong_record_that_is_left_alone_leads_nobody_in_a_circle(world, wrong):
    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    _plant(
        world,
        version,
        **{wrong: "x" if wrong == "source" else version.facts[wrong] + 1},
    )
    del world.store.objects[version.record]
    assert world.rebuild("new.db").clean
    assert _bad(world.verify(key=True)) == {archive.MISTAKEN}
    assert world.rebuild("new.db").clean
    assert world.catalog.get(version.id).facts == version.facts
    world.add(text="new")
    assert world.push().counts == {"already archived": 1, "uploaded": 1}
    assert not _bad(world.verify(key=True))
    # A right record is there now, so a new machine learns it at once.
    assert world.rebuild("newer.db").clean and not _bad(world.verify(key=True))


def test_a_loss_that_no_record_explains_stays_reported(world):
    """Known and accepted: a wrong record names other files, and the data is lost."""

    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    files = [{**version.facts["files"][0], "sha256": "0" * 64}]
    _plant(world, version, files=files)
    del world.store.objects[archive._data_name(version.id)]
    assert not world.rebuild("new.db").clean
    assert world.push().counts == {"uploaded": 1}
    believed = world.catalog.get(version.id).facts == version.facts
    assert _bad(world.verify(key=True)) == (set() if believed else {archive.DAMAGED})


@pytest.mark.parametrize("with_key", [False, True])
def test_a_wrong_size_in_a_record_is_a_contradiction(world, tmp_path, with_key):
    session_id, _ = world.add()
    world.push()
    version = world.catalog.find(session_id)[0]
    _plant(world, version, size=version.facts["size"] + 1)
    real = world.store.sizes
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            world.store,
            "sizes",
            lambda prefix: ((n, s) for n, s in real(prefix) if n != version.record),
        )
        world.rebuild("new.db")
    assert _bad(world.verify(key=with_key)) == {archive.MISTAKEN}
    with pytest.raises(archive.Contradiction):
        world.restore(session_id, dest=tmp_path / "out")


@pytest.mark.parametrize("answer", ["none", "damaged", "gone"])
def test_a_wrong_note_stays_marked_until_the_session_has_answered(world, owner, answer):
    """Its session is no longer here, and a session that is here has its files."""

    away, path = world.add(text="away")
    here, _ = world.add(text="here")
    world.push()
    version, ours = (world.catalog.find(i)[0] for i in (away, here))
    names = ("session_id", "files", "stem", "source_path")
    _plant(world, version, **{key: ours.facts[key] for key in names})
    del world.store.objects[version.record]
    path.unlink()
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (away,))
    world.catalog.conn.execute("DELETE FROM versions")  # As on a new machine.
    assert owner("rebuild").exit_code == 0
    assert archive.MISTAKEN in owner("verify", "--open", "--all").output
    data = archive._data_name(version.id)
    whole = world.store.objects[data]
    for _ in range(2):
        with pytest.MonkeyPatch.context() as patch:
            if answer == "none":
                _silent(world, patch, {data})
            elif answer == "damaged":
                world.store.objects[data] = whole[:-1]
            else:
                world.store.objects.pop(data, None)
            assert owner("rebuild").exit_code == 1
            # What is here goes up all the same, and the note is not forgotten.
            result = owner("push")
            assert result.exit_code == 0, result.output
            assert "Run 'archive rebuild'" in result.output
            result = owner("verify", "--all")
            assert result.exit_code == 1 and archive.MISTAKEN in result.output
    world.store.objects[data] = whole
    result = owner("verify", "--all")  # Without the key it can't be cleared up.
    assert result.exit_code == 1 and archive.MISTAKEN in result.output
    assert owner("rebuild").exit_code == 0
    assert world.catalog.get(version.id).facts == version.facts
    assert owner("push").exit_code == 0 == owner("verify", "--open", "--all").exit_code


def test_an_unreadable_record_leaves_the_question_to_the_session(world):
    """One record is damaged, and the other one, which is wrong, was believed."""

    session_id, _ = world.add()
    world.push()
    version = world.catalog.find(session_id)[0]
    _plant(world, version, source="x")
    world.store.objects[version.record] = b"damaged"
    data = archive._data_name(version.id)
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, {data})
        assert not world.rebuild("new.db").clean
    assert world.catalog.get(version.id).facts["source"] == "x"
    assert world.rebuild("new.db").clean
    assert world.catalog.get(version.id).facts == version.facts


def test_a_push_goes_on_past_a_contradiction(world):
    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    wrong = {**version.facts, "size": version.facts["size"] + 1}
    world.catalog.conn.execute(
        "UPDATE versions SET facts = ?", (archive._canonical(wrong).decode(),)
    )
    world.catalog.looked(version.id, False)
    assert world.push().counts == {"uploaded": 1}
    assert world.catalog.mistaken() == [version.id]
    assert world.push().counts == {"already archived": 1}


def test_a_rebuild_says_what_it_finds_out_about_known_data(world):
    world.add()
    world.push()
    (version,) = map(world.catalog.get, world.catalog.ids())
    _plant(world, version, source="x")
    data = archive._data_name(version.id)
    whole = world.store.objects[data]
    world.store.objects[data] = whole[:-1] + bytes([whole[-1] ^ 1])
    assert world.rebuild("catalog.db") == archive.Rebuilt(1, 1, 0, 1)
    assert not world.catalog.get(version.id).read_back
    world.store.objects[data] = whole
    assert world.rebuild("catalog.db") == archive.Rebuilt(1, 1, 0, 0)
    assert world.catalog.get(version.id).read_back


def test_a_push_stops_once_the_whole_bucket_is_silent(world):
    _, path = world.add()
    for mode in (0o600, 0o640, 0o644):  # Three versions of the same bytes.
        path.chmod(mode)
        world.push()
    path.chmod(0o600)
    world.catalog.conn.execute("UPDATE versions SET read_back = NULL")
    copies = [world.catalog.get(key).facts for key in world.catalog.ids()]
    for facts in copies:  # All of them cover the file, so all are asked for.
        facts["files"][0]["mode"] = 0o600
        world.catalog.conn.execute(
            "UPDATE versions SET facts = ? WHERE id = ?",
            (archive._canonical(facts).decode(), facts["id"]),
        )
    world.add(text="new")
    listing = archive.check_ready(world.store, world.catalog, world.key.recipient)
    before = dict(world.store.objects)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            archive.random,
            "sample",
            lambda units, count: sorted(
                units, key=lambda u: u.main.session_id != path.stem
            ),
        )
        _silent(world, patch, set(before))

        def sizes(prefix):
            raise archive.TransferError("no reply")

        patch.setattr(world.store, "sizes", sizes)
        with pytest.raises(archive.Silence):
            archive.push(
                *(world.store, world.catalog, world.choose(), world.key.recipient),
                listing,
                settle_days=14,
                still_allowed=lambda: True,
            )
    assert world.store.objects == before


def test_a_silent_record_is_not_forgotten_by_a_rebuild(world):
    world.add()
    world.push()
    (record,), (data,) = world.record_objects(), world.session_objects()
    whole = world.store.objects[data]
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, {record})
        assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 0, silent=1)
        assert world.catalog.setting("rebuild") == archive.INCOMPLETE
        # It may still say what the damaged data can't.
        world.store.objects[data] = whole[:-1]
        assert world.rebuild("newer.db") == archive.Rebuilt(0, 0, 0, 0, silent=1)
        assert world.catalog.setting("rebuild") == archive.INCOMPLETE
    assert world.rebuild("newer.db") == archive.Rebuilt(1, 1, 1, 0)
    assert not world.catalog.setting("rebuild")
    # One made from the data takes the record's name once it answers.
    assert world.catalog.get(world.catalog.ids()[0]).record == record


def test_a_catalog_is_never_used_with_another_bucket(world, tmp_path):
    session_id, _ = world.add()
    world.push()
    world.store.place = "elsewhere"
    with pytest.raises(ArchiveError, match="another bucket"):
        world.restore(session_id, dest=tmp_path / "out")
    assert world.catalog.find(session_id)[0].read_back
    with pytest.raises(ArchiveError, match="another bucket"):
        world.push()
    with pytest.raises(ArchiveError, match="another bucket"):
        world.verify()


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
    before = dict(world.store.objects)
    real = world.store.sizes
    world.store.sizes = lambda prefix: iter(())
    counts = world.verify(0)
    assert counts["downloaded and equal"] == 1 and not _bad(counts)
    assert world.push().counts == {"already archived": 1}
    world.store.sizes = real
    assert world.push().counts == {"already archived": 1}
    assert world.store.objects == before


@pytest.mark.parametrize("listing", ["empty", "as before"])
def test_a_push_asks_for_what_a_listing_may_get_wrong(world, listing):
    """No check came first, so only the push itself can notice the loss."""

    world.add()
    world.push()
    shown = {name: len(data) for name, data in world.store.objects.items()}
    before = set(world.store.objects)
    for name in before:
        del world.store.objects[name]
    if listing == "empty":
        world.store.sizes = lambda prefix: iter(())
        assert world.push().counts == {"uploaded": 1}
        return
    # A listing that still shows what is gone is found out by the next check.
    world.store.sizes = lambda prefix: iter(
        (name, size) for name, size in shown.items() if name.startswith(prefix)
    )
    assert world.push().counts == {"already archived": 1}
    assert world.verify()[archive.DAMAGED] == 1
    assert world.push().counts == {"uploaded": 1}


def test_a_failed_object_is_reported_until_it_is_good_or_replaced(world):
    world.add()
    world.push()
    name = world.session_objects()[0]
    whole = world.store.objects.pop(name)
    for _ in range(2):
        assert world.verify(0)[archive.DAMAGED] == 1
    world.store.objects[name] = whole
    assert not _bad(world.verify(0))
    assert world.push().counts == {"already archived": 1}

    del world.store.objects[name]
    world.verify(0)
    assert world.push().counts == {"uploaded": 1}
    counts = world.verify()
    assert counts["replaced by a good version"] == 1 and not _bad(counts)

    for stored in world.session_objects():  # Now the good one is lost as well.
        del world.store.objects[stored]
    assert world.verify()[archive.DAMAGED] == 2


@pytest.mark.parametrize("with_key", [False, True])
def test_damage_is_told_apart_from_a_wrong_key(world, with_key):
    world.add(text="x" * 5_000)
    world.push()
    name = world.session_objects()[0]
    good = world.store.objects[name]
    middle = len(good) // 2
    world.store.objects[name] = good[:middle] + b"!" + good[middle + 1 :]
    assert world.verify(key=with_key)[archive.DAMAGED] == 1
    assert world.push().counts == {"uploaded": 1}
    with pytest.raises(ArchiveError, match="not this archive's key"):
        archive.verify(
            world.store, world.catalog, None, OneTimeKey.like(CLASSIC).identity
        )


def test_a_check_keeps_what_it_found_whatever_else_fails(world):
    for index in range(2):
        world.add(text=str(index))
    world.push()
    first, second = sorted(world.session_objects())
    world.store.objects[first] = world.store.objects[first][:-5]

    def fail(name, data):
        if name == second:
            raise OSError("reset")
        return data

    world.store.on_get = fail
    assert _bad(world.verify(key=True)) == {archive.SILENT, archive.DAMAGED}
    world.store.on_get = lambda name, data: data
    assert world.push().counts == {"already archived": 1, "uploaded": 1}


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
    outcome = "uploaded" if length >= 16 else archive.UNREAD
    assert world.push().counts == {outcome: 1}


def test_a_stale_copy_never_stands_in_for_the_original(world, tmp_path):
    copy = tmp_path / "copy.jsonl"
    _, path = world.add(shared_path=str(copy))
    world.push()
    path.rename(copy)
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("UPDATE sessions SET file_hash = ?", ("0" * 64,))
    for _ in range(2):
        assert world.push().counts == {archive.UNREAD: 1}
        os.utime(copy, ns=(OLD_NS + 5, OLD_NS + 5))


def test_an_upload_takes_only_the_copies_that_the_index_names(world, monkeypatch):
    shared = world.home / "logpile" / "shared" / "someone" / "claudecode"
    folder = shared / "open-repo"
    folder.mkdir(parents=True)
    _, here = world.add(side=world.side)
    lone, gone = world.add(shared_path=str(folder / "in-the-index.jsonl"))
    copy = gone.rename(folder / "in-the-index.jsonl")
    # Copies that a stopped or failed change left behind, whatever their names.
    for left in (
        folder / here.name,
        folder / gone.name,
        shared / "other-repo" / copy.name,
        folder / "agent-a.jsonl",
    ):
        left.parent.mkdir(exist_ok=True)
        left.write_bytes(here.read_bytes() + b'{"text": "left behind"}\n')
        os.utime(left, ns=(OLD_NS, OLD_NS))

    opened, real = set(), os.open

    def spy(path, *args, **kwargs):
        opened.add(Path(os.fspath(path)))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    assert world.push().counts == {"uploaded": 2}
    assert {path for path in opened if path.is_relative_to(shared)} == {copy}
    [version] = world.catalog.find(lone)
    assert [file["sha256"] for file in version.facts["files"]] == [
        hashlib.sha256(copy.read_bytes()).hexdigest()
    ]
    found = discover_raw_paths(
        world.home, db_path=world.db, shared_dir=shared.parents[1]
    )
    assert {path for path in found if path.is_relative_to(shared)} == {copy}


@pytest.mark.parametrize("place", ["main", "agent in the index", "agent"])
def test_a_marker_newer_than_the_last_sync_keeps_a_session_here(world, place):
    def record(text):
        message = {"role": "user", "content": text}
        return {"type": "user", "cwd": str(world.repo), "message": message}

    plain = [record("logpile, private")]
    other, _ = world.add(records=plain)
    marked, path = world.add(records=plain)
    if place != "main":
        path = path.with_suffix("") / "subagents" / "agent-a.jsonl"
        if place == "agent":
            path.parent.mkdir(parents=True)
        else:
            world.add(session_id="agent-a", path=path, records=plain)
    # The index knows nothing of this line.
    with path.open("a") as transcript:
        transcript.write(json.dumps(record("# logpile:private")) + "\n")
    os.utime(path, ns=(OLD_NS, OLD_NS))
    assert world.push().counts == {
        "uploaded": 1,
        "left out for a privacy marker": 1,
    }
    assert world.catalog.find(other) and not world.catalog.find(marked)


@pytest.mark.parametrize("field", ["message", "payload"])
def test_a_record_of_an_unknown_shape_is_judged_by_its_text(world, field):
    for text in ("private files", ["private"], "logpile, private"):
        world.add(records=[{"cwd": str(world.repo), field: text}])
    world.add(records=[{"cwd": str(world.repo), field: ["# logpile:private"]}])
    assert world.push().counts == {
        "uploaded": 3,
        "left out for a privacy marker": 1,
    }


def test_a_damaged_local_catalog_stops_everything(tmp_path):
    (tmp_path / "catalog.db").write_bytes(b"not a database" * 100)
    with pytest.raises(ArchiveError, match="damaged"):
        Catalog(tmp_path / "catalog.db")


def test_one_archive_has_one_key(world):
    with pytest.raises(ArchiveError, match="passphrase"):
        archive.recovery_files(world.key.recipient, world.key.identity, b"note")
    world.keep_recovery()
    world.add()
    assert world.push().counts == {"uploaded": 1}
    other = OneTimeKey.like(CLASSIC)
    for look in (
        lambda: archive.rebuild_catalog(world.store, world.catalog, other.identity),
        lambda: world.verify(key=True),
        world.push,
    ):
        world.key, right = other, world.key
        with pytest.raises(ArchiveError):
            look()
        world.key = right
    # Two machines that started at once each go on with their own.
    world.keep_recovery(other)
    assert world.push().counts == {"already archived": 1}


def test_a_recovery_file_is_stored_again_until_an_equal_copy_is_there(world):
    files = world.keep_recovery()
    names = set(world.store.objects)
    assert len(names) == len(files) == 2
    world.keep_recovery()
    assert world.store.objects.keys() == names
    world.add()
    world.push()
    for name in names:
        whole = world.store.objects[name]
        world.store.objects[name] = whole[:-1]
        assert world.verify(recovery=files)[archive.UNSAVED] == 1
        world.keep_recovery()
        assert not _bad(world.verify(recovery=files))
        assert world.store.objects[name] == whole[:-1]  # Nothing is replaced.
        world.keep_recovery()
    assert len(list(world.store.sizes(archive.RECOVERY_PREFIX))) == 4
    for name in names:
        del world.store.objects[name]
    assert world.push().counts == {"already archived": 1}
    assert not _bad(world.verify(recovery=files))


def test_two_wrong_answers_never_replace_a_recovery_file(world):
    files = world.keep_recovery()
    before = dict(world.store.objects)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(world.store, "sizes", lambda prefix: iter(()))
        patch.setattr(world.store, "get", _not_there_before(world, before))
        world.keep_recovery()
    assert before.items() < world.store.objects.items()
    assert len(world.store.objects) == 4
    assert archive.recovery_keys(world.store).keys() == {
        Path(archive.key_file_name(world.key.recipient)).stem
    }
    assert not archive.lost_recovery(world.store, files, archive.Patience(world.store))


def _not_there_before(world, before):
    """The bucket says of all that was there before that it isn't."""

    real = world.store.get

    def get(name):
        if name in before:
            raise archive.Missing("gone")
        yield from real(name)

    return get


def test_a_recovery_file_that_does_not_come_back_equal_stops(world):
    world.store.on_get = lambda name, data: data[:-1]
    with pytest.raises(IntegrityError):
        world.keep_recovery()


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


def test_a_backslash_in_a_name_comes_back(world, tmp_path):
    session_id, path = world.add(side=[("tool-results/a\\b.txt", b"x")])
    assert world.push().counts == {"uploaded": 1}
    before = snapshot(path.with_suffix(""))
    world.restore(session_id, dest=tmp_path / "out")
    assert snapshot(tmp_path / "out" / session_id) == before


@pytest.mark.parametrize("name", ["../x", "/tmp/x", "a/../../x", "a//b", "./x"])
def test_unsafe_names_are_refused(name):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(tarfile.TarInfo(name))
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
    world.push()
    assert world.rebuild("new.db") == archive.Rebuilt(3, 3, 3, 0)
    for session_id in ids:
        world.restore(session_id, dest=tmp_path / "out")
    assert world.rebuild("new.db") == archive.Rebuilt(3, 3, 0, 0)


@pytest.mark.parametrize("damage", ["gone", "changed", None])
def test_learned_versions_count_only_once_their_data_was_seen(world, damage):
    world.add()
    world.push()
    name = world.session_objects()[0]
    if damage == "gone":
        del world.store.objects[name]
    elif damage:
        world.store.objects[name] = world.store.objects[name][::-1]
    world.rebuild("new.db")
    outcome = "uploaded" if damage else "already archived"
    assert world.push().counts == {outcome: 1}


@pytest.mark.parametrize(
    "damage", ["gone", "changed", "another's", "contradicted", "mislabelled"]
)
def test_a_record_can_be_made_again_from_its_data(world, tmp_path, monkeypatch, damage):
    ids = [world.add(text=text)[0] for text in ("one", "two")]
    world.push()
    name, other = world.record_objects()
    whole, before = world.store.objects[name], set(world.store.objects)
    if damage in ("contradicted", "mislabelled"):
        (facts,) = (v.facts for v in world.catalog.find(ids[0]))
        archive._send_record(
            world.store,
            world.catalog,
            {**facts, "source": "x"},
            world.key.recipient,
            archive.read_listing(world.store),
        )
        world.catalog.set_record(facts["id"], name)
        (extra,) = world.store.objects.keys() - before
        if damage == "mislabelled":
            world.store.objects[name] = world.store.objects.pop(extra)
        # Whichever name comes first, it decides nothing: the wrong one does.
        monkeypatch.setattr(
            archive,
            "sorted",
            lambda names, **by: sorted(
                names, **{"key": lambda n: (n != extra, n), **by}
            ),
            raising=False,
        )
    elif damage == "gone":
        del world.store.objects[name]
    else:
        wrong = world.store.objects[other] if damage != "changed" else whole[::-1]
        world.store.objects[name] = wrong
    assert world.rebuild("new.db") == archive.Rebuilt(2, 2, 2, 0)
    assert not world.catalog.find(ids[0])[0].read_back
    world.restore(ids[0], dest=tmp_path / "out")
    assert world.catalog.find(ids[0])[0].facts["source"] == "claudecode"

    counts = world.verify(key=True)
    assert not _bad(counts)
    lost = damage != "contradicted"
    assert counts["without a record"] == lost
    assert world.push().counts == {"already archived": 2}
    assert not world.verify()["without a record"]
    assert len(world.record_objects()) == (2 if damage == "gone" else 3)


def test_data_left_by_a_cut_off_upload_is_found_by_a_new_machine(world, tmp_path):
    session_id, _ = world.add()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Catalog, "add", mock.Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            world.push()
    assert world.session_objects() and not world.record_objects()
    other, _ = world.add(text="another")
    world.catalog.start_trial([other])
    world.push()
    assert world.verify()["unfinished leftovers"] == 1
    assert world.rebuild("new.db") == archive.Rebuilt(2, 2, 2, 0)
    world.restore(session_id, dest=tmp_path / "out")


def test_an_objects_bytes_under_another_name_are_never_learned(world):
    for text in ("one", "two"):
        world.add(text=text)
    world.push()
    first, second = world.session_objects()
    world.store.objects[second] = world.store.objects[first]
    for name in world.record_objects():
        del world.store.objects[name]
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 1)


def test_what_this_key_does_not_open_is_counted_and_left_alone(world, tmp_path):
    session_id, _ = world.add()
    world.push()
    ours = dict(world.store.objects)
    sha256 = hashlib.sha256(b"junk").hexdigest()
    world.store.objects[f"{archive.SESSION_PREFIX}{'0' * 32}/record-{sha256}"] = b"junk"
    world.store.objects[archive.SESSION_PREFIX + "readme"] = b"junk"
    before = dict(world.store.objects)
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 1)
    world.restore(session_id, dest=tmp_path / "out")
    counts = world.verify()
    assert _bad(counts) == {archive.UNKNOWN} and counts["names of another kind"] == 1
    assert world.store.objects == before

    # Only a key that the bucket doesn't name can be the wrong one.
    for name in ours:
        del world.store.objects[name]
    with pytest.raises(ArchiveError, match="with this key"):
        world.rebuild("newer.db")
    world.keep_recovery()
    assert world.rebuild("newer.db") == archive.Rebuilt(0, 0, 0, 1)
    assert world.push().counts == {"uploaded": 1}


def _silent(world, patch, names):
    """No answer comes for any of these objects."""

    real = world.store.get

    def get(name):
        if name in names:
            raise archive.TransferError("no reply")
        yield from real(name)

    patch.setattr(world.store, "get", get)


def test_one_object_without_an_answer_holds_nothing_up(world, monkeypatch):
    ids = [world.add(text=str(index))[0] for index in range(3)]
    world.push()
    lost = world.session_objects()[0].removesuffix("/data")
    names = {name for name in world.store.objects if name.startswith(lost)}
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, names)
        assert world.rebuild("new.db") == archive.Rebuilt(2, 2, 2, 0, silent=1)
        assert world.verify()[archive.UNKNOWN] == 0
        assert _bad(world.verify()) == {archive.SILENT}
    assert world.rebuild("new.db") == archive.Rebuilt(3, 3, 1, 0)
    assert not _bad(world.verify())

    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, names)
        for _ in range(2):
            assert _bad(world.verify()) == {archive.SILENT}
        good = [world.catalog.find(session_id)[0].read_back for session_id in ids]
        assert good.count(None) == 1  # In doubt, so it goes up once more.
        assert world.push().counts == {
            "already archived": 2,
            "uploaded": 1,
            archive.SILENT: 1,
        }
        counts = world.verify()
        assert not _bad(counts) and counts["replaced by a good version"] == 1


@pytest.mark.parametrize("answers", ["records", "nothing"])
def test_a_push_after_a_rebuild_goes_on_past_an_object_without_an_answer(
    world, answers
):
    ids = [world.add(text=str(index))[0] for index in range(4)]
    world.push()
    data = world.session_objects()[0]
    lost = data.removesuffix("/data")
    names = {name for name in world.store.objects if name.startswith(lost)}
    before = dict(world.store.objects)
    with pytest.MonkeyPatch.context() as patch:
        # The rebuild may know the session by its record, or not at all.
        _silent(world, patch, {data} if answers == "records" else names)
        known, silent = (4, 0) if answers == "records" else (3, 1)
        assert world.rebuild("new.db") == archive.Rebuilt(
            known, known, known, 0, silent=silent
        )
        # What a rebuild adds isn't archived before its data was downloaded.
        versions = [world.catalog.get(v) for v in world.catalog.ids()]
        assert [version.read_back for version in versions] == [None] * known
        first = {"already archived": 3, "uploaded": 1}
        if answers == "records":  # Only then did the push ask for the silent one.
            first[archive.SILENT] = 1
        assert world.push().counts == first
        assert world.push().counts == {"already archived": 4}
        for session_id in ids:
            assert any(v.read_back for v in world.catalog.find(session_id))
    # Nothing stored before was changed, and only the one session went up again.
    assert before.items() <= world.store.objects.items()
    assert len(world.session_objects()) == 5
    assert world.rebuild("newer.db") == archive.Rebuilt(4, 5, 5, 0)
    assert world.push().counts == {"already archived": 4}


def test_many_objects_without_an_answer_do_not_hide_the_others(world):
    for index in range(8):
        world.add(text=str(index))
    world.push()
    names = {n for n in world.store.objects if n < sorted(world.session_objects())[6]}
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, names)
        counts = world.verify()
        assert counts[archive.SILENT] == 6 and counts["downloaded and equal"] == 2
        assert world.rebuild("new.db") == archive.Rebuilt(2, 2, 2, 0, silent=6)


def test_a_silent_bucket_stops_every_command(world):
    for index in range(4):
        world.add(text=str(index))
    world.push()
    real, gone = world.store.sizes, itertools.count()

    def sizes(prefix):
        # The list of recovery files is what tells one object from the bucket.
        if prefix == archive.RECOVERY_PREFIX and next(gone):
            raise archive.TransferError("no reply")
        yield from real(prefix)

    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, set(world.store.objects))
        patch.setattr(world.store, "sizes", sizes)
        for look in (world.verify, lambda: world.rebuild("new.db")):
            gone = itertools.count()
            with pytest.raises(archive.TransferError):
                look()
        assert world.catalog.setting("rebuild") == archive.UNFINISHED
        with pytest.raises(ArchiveError, match="has not finished"):
            world.push()
    # What could not be asked for is only in doubt, and one look settles that.
    world.catalog = Catalog(world.state / "catalog.db")
    versions = [world.catalog.get(version_id) for version_id in world.catalog.ids()]
    assert sum(version.read_back is None for version in versions) == 3
    assert not _bad(world.verify())


def test_a_rebuild_that_stops_goes_on_from_there(world):
    for index in range(3):
        world.add(text=str(index))
    world.push()
    real, asked = archive._learn, itertools.count()

    def stop(*args):
        if next(asked) == 2:
            raise KeyboardInterrupt
        return real(*args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "_learn", stop)
        with pytest.raises(KeyboardInterrupt):
            world.rebuild("new.db")
    assert len(world.catalog.ids()) == 2
    with pytest.raises(ArchiveError, match="has not finished"):
        world.push()  # Until a rebuild has reached the end.
    assert world.rebuild("new.db") == archive.Rebuilt(3, 3, 1, 0)
    assert world.push().counts == {"already archived": 3}


def test_a_key_made_by_mistake_gives_way_to_the_archives(world):
    world.add()
    world.push()
    world.keep_recovery()
    other = OneTimeKey.like(CLASSIC)
    world.catalog.close()
    world.catalog = Catalog(world.state / "new.db")
    world.catalog.set(checked_recipient=other.recipient)
    with pytest.raises(ArchiveError, match="another key"):
        archive.check_ready(world.store, world.catalog, other.recipient)
    with pytest.raises(ArchiveError, match="another key"):
        archive.rebuild_catalog(world.store, world.catalog, other.identity)
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 1, 0)
    assert world.push().counts == {"already archived": 1}
    # Once sessions are known, no other key may take the archive's place.
    world.keep_recovery(other)
    with pytest.raises(ArchiveError, match="move catalog.db"):
        archive.rebuild_catalog(world.store, world.catalog, other.identity)
    assert world.push().counts == {"already archived": 1}


def test_an_empty_archive_whose_key_is_known_can_be_rebuilt(world):
    world.keep_recovery()
    assert world.rebuild("new.db") == archive.Rebuilt(0, 0, 0, 0)
    world.add()
    assert world.push().counts == {"uploaded": 1}
    # The bucket lost its key file: a rebuild here still ends, and push may go on.
    for name in [n for n in world.store.objects if n.startswith("archive/v1/rec")]:
        del world.store.objects[name]
    assert world.rebuild("new.db") == archive.Rebuilt(1, 1, 0, 0)
    assert world.push().counts == {"already archived": 1}


def test_a_listing_cut_short_is_no_answer(world):
    for index in range(3):
        world.add(text=str(index))
    world.push()
    real = world.store.sizes

    def cut(prefix):
        yield from itertools.islice(real(prefix), 3)
        if prefix == archive.SESSION_PREFIX:
            raise archive.TransferError("no reply")

    before, rows = (
        dict(world.store.objects),
        list(map(world.catalog.get, world.catalog.ids())),
    )
    world.store.sizes = cut
    for look in (world.push, world.verify, world.rebuild):
        with pytest.raises(archive.TransferError):
            look()
    assert world.store.objects == before
    assert list(map(world.catalog.get, world.catalog.ids())) == rows


def test_an_older_local_catalog_costs_at_most_a_second_copy(world, tmp_path):
    world.add(text="one")
    world.push()
    shutil.copy(world.state / "catalog.db", world.state / "old.db")
    world.add(text="two")
    world.push()
    world.catalog.close()
    world.catalog = Catalog(world.state / "old.db")
    assert world.verify()[archive.UNKNOWN] == 1
    assert world.rebuild("old.db") == archive.Rebuilt(2, 2, 1, 0)
    assert world.push().counts == {"already archived": 2}


def test_a_machine_that_knows_nothing_of_the_archive_rebuilds_first(world):
    world.add()
    world.push()
    world.catalog.close()
    world.catalog = Catalog(world.state / "new.db")
    world.catalog.set(checked_recipient=world.key.recipient)
    before = dict(world.store.objects)
    with pytest.raises(ArchiveError, match="archive rebuild"):
        world.push()
    assert world.store.objects == before


def test_another_versions_catalog_is_refused(world, monkeypatch):
    world.add()
    monkeypatch.setattr(archive, "FORMAT", 0)
    world.catalog.close()
    world.catalog = Catalog(world.state / "old.db")
    world.catalog.set(checked_recipient=world.key.recipient)
    world.catalog.pass_trial()
    world.push()
    world.catalog.close()
    monkeypatch.undo()
    with pytest.raises(ArchiveError, match="another version"):
        Catalog(world.state / "old.db")
    world.keep_recovery()
    assert world.rebuild("new.db") == archive.Rebuilt(0, 0, 0, 1)


@pytest.mark.parametrize("damage", [False, True])
def test_the_newest_version_is_the_latest_stored_not_the_latest_seen(
    world, tmp_path, damage
):
    session_id, path = world.add(text="January")
    world.push()
    path.write_text(path.read_text().replace("January", "March"))
    os.utime(path, ns=(OLD_NS, OLD_NS))
    world.push()
    world.rebuild("new.db")
    newest, oldest = world.catalog.find(session_id)
    world.catalog.looked(newest.id, True)
    world.catalog.looked(oldest.id, True)
    if damage:
        del world.store.objects[archive._data_name(newest.id)]
        world.catalog.looked(newest.id, False)
        with pytest.raises(IntegrityError, match="--version 2"):
            world.restore(session_id, dest=tmp_path / "out")
    else:
        found = world.restore(session_id, dest=tmp_path / "out")
        assert "March" in found.read_text()


# --- Wrong answers ---------------------------------------------------------


def test_a_store_that_only_says_stored_is_not_believed(world):
    world.add()
    real = world.store.put
    for kind in ("/data", "/record-"):
        world.store.put = lambda name, body, kind=kind: (
            body.read() if kind in name else real(name, body)
        )
        # A record is tried again at the end of the same run.
        assert world.push().counts == {"failed": 1 if kind == "/data" else 2}
    world.store.put = real
    counts = world.verify()
    assert counts["without a record"] == 1 and not _bad(counts)
    assert world.push().counts == {"already archived": 1}
    assert len(world.record_objects()) == len(world.session_objects()) == 1


def test_a_record_that_was_stored_wrong_is_sent_again(world):
    world.add()
    real = world.store.put
    world.store.put = lambda name, body: real(
        name, io.BytesIO(body.read()[:-1]) if "/record-" in name else body
    )
    with pytest.raises(IntegrityError):
        world.push()
    world.store.put = real
    assert world.push().counts == {"already archived": 1}
    counts = world.verify(key=True)
    assert not _bad(counts) and not counts["without a record"]
    assert counts["spare records"] == 1


def test_no_such_object_said_once_costs_at_most_a_second_copy(world):
    world.add()
    world.push()
    for name in list(world.store.objects):
        whole = world.store.objects.pop(name)
        world.verify()
        world.store.objects[name] = whole
        world.push()
        assert not _bad(world.verify())
    assert world.push().counts == {"already archived": 1}
    counts = world.verify(key=True)
    assert not _bad(counts) and counts["spare records"]


def test_a_check_is_not_red_for_good_when_nothing_is_lost(world, tmp_path):
    copy = tmp_path / "copy.jsonl"
    _, path = world.add(shared_path=str(copy))
    world.push()
    for name in list(world.store.objects):
        del world.store.objects[name]
    assert _bad(world.verify()) == {archive.DAMAGED}
    # Claude Code removed the original; the copy has its bytes, not its time.
    path.rename(copy)
    copy.chmod(0o600)
    os.utime(copy, ns=(OLD_NS + 5, OLD_NS + 5))
    assert world.push().counts == {"uploaded": 1}
    counts = world.verify()
    assert not _bad(counts) and counts["replaced by a good version"] == 1

    # What rebuild can't read is no reason to ask for a rebuild for ever.
    world.store.objects[f"{archive.SESSION_PREFIX}{'0' * 32}/data"] = b"cut"
    world.store.objects[f"{archive.SESSION_PREFIX}{'0' * 32}/record-{'0' * 64}"] = b"?"
    assert world.rebuild() == archive.Rebuilt(1, 2, 0, 1)
    counts = world.verify()
    assert not _bad(counts) and counts["unreadable, and unknown here"] == 1


def test_a_check_with_nothing_to_check_says_so(world):
    with pytest.raises(ArchiveError, match="knows no stored session"):
        world.verify()


# --- Any order of trouble --------------------------------------------------


class Stopped(BaseException):
    """The process was killed at this point."""


def _id(name):
    return name.removeprefix(archive.SESSION_PREFIX).partition("/")[0]


class ShakyStore(MemoryStore):
    """Fails or lies on demand, and can lose, damage and give back objects."""

    def __init__(self):
        super().__init__()
        self.countdown = None  # Requests left before one is cut off.
        self.failure: type[BaseException] = Stopped
        self.lie: str | None = None  # What the next fitting answer gets wrong.
        self.number = 0
        self.originals: dict[str, bytes] = {}  # What was harmed, as it was.
        self.noticed: set[str] = set()  # Harm the current machine has met.
        self.unanswered = 0

    def _request(self, then=lambda: None):
        if self.countdown is not None:
            self.countdown -= 1
            if self.countdown < 0:
                self.countdown = None
                self.unanswered += 1
                then()
                raise self.failure("cut off")
        then()

    def _lies(self, about):
        told = self.lie == about
        if told:
            self.lie = None
        return told

    def put(self, name, body):
        data = body.read()
        assert name not in self.objects and name not in self.originals
        if self._lies("stored"):
            return
        # Half of the cut-off uploads arrive although no answer comes back.
        arrives = len(data) % 2 or self.countdown != 0
        self._request(lambda: self.objects.update({name: data} if arrives else {}))

    def get(self, name):
        self._request()
        if name in self.originals:
            self.noticed.add(name)
        if self._lies("gone"):
            raise archive.Missing("gone")
        if self._lies("bytes"):
            others = sorted(self.objects.values())
            yield others[self.number % len(others)] if others else b""
            return
        yield from super().get(name)

    def sizes(self, prefix):
        self._request()
        shown = dict(super().sizes(prefix))
        if shown and self._lies("listing"):
            name = sorted(shown)[self.number % len(shown)]
            if self.number % 3:
                del shown[name]
            else:
                shown[name] += 1
        # A size that changed is harm that a listing shows.
        self.noticed |= {
            name
            for name, whole in self.originals.items()
            if name.startswith(prefix) and shown.get(name) != len(whole)
        }
        yield from shown.items()

    def swap(self, number):
        """Put another object's bytes under a name, as a mixed-up copy would."""

        names = sorted(self.objects)
        if len(names) > 1:
            name, other = names[-1 - number % len(names)], names[number % len(names)]
            if self.objects[name] != self.objects[other]:
                self.originals.setdefault(name, self.objects[name])
                self.objects[name] = self.originals.get(other, self.objects[other])

    def harm(self, kind, number, gone, contradicted=()):
        # A wrong record that is left alone with the data can't be told from a
        # right one before somebody opens the data.
        names = sorted(
            n
            for n in self.objects
            if kind in n and not (gone and "record" in n and _id(n) in contradicted)
        )
        if names:
            name = names[-1 - number % len(names)]
            whole = self.originals.setdefault(name, self.objects.pop(name))
            if not gone:
                self.objects[name] = whole[:-1] + bytes([whole[-1] ^ 1])

    def heal(self):
        self.objects.update(self.originals)
        self.originals.clear()
        self.countdown = self.lie = None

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
            # As with age, no two sealed copies of one text are the same.
            body = secrets.token_bytes(8) + plain.getvalue()
            data = hashlib.sha256(body).digest() + body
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

        yield io.BytesIO(data[40:] if good else b""), received, finish

    patch.setattr(archive, "_Sealed", Sealed)
    patch.setattr(archive, "_opened", opened)
    key = OneTimeKey("made-up", b"made-up")
    patch.setattr(OneTimeKey, "like", classmethod(lambda cls, recipient: key))
    patch.setattr(archive, "recipient_of", lambda identity: "made-up")


@contextlib.contextmanager
def catalogs_in_memory(patch):
    """Keep each catalog in memory, so thousands of runs write next to nothing."""

    real, kept = sqlite3.connect, {}

    def connect(path, **options):
        name = f"file:{path}?mode=memory&cache=shared"
        if name not in kept:
            kept[name] = real(name, uri=True)
        return real(name, uri=True, **options)

    patch.setattr(sqlite3, "connect", connect)
    yield
    for conn in kept.values():
        conn.close()


TROUBLE = st.lists(
    st.tuples(
        st.sampled_from(
            [
                *("add and push", "add and push", "add and push", "push", "verify"),
                *("change and push", "verify", "new trial"),
                *("rebuild", "new machine", "other machine"),
                *("cut off", "no answer", "no answer"),
                *("lie: listing", "lie: gone", "lie: bytes", "lie: stored"),
                *("restore", "restore", "contradict"),
                *("harm: /data", "harm: /record", "harm: recovery/", "swap", "heal"),
            ]
        ),
        st.integers(0, 11),
    ),
    max_size=30,
)


@settings(max_examples=int(os.environ.get("TROUBLE_RUNS", "500")), deadline=None)
@given(steps=TROUBLE, ending=st.sampled_from(["heal", "repair", "repair anew"]))
def test_no_order_of_trouble_makes_the_archive_claim_what_it_lacks(steps, ending):
    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as td:
        without_encryption(patch)
        patch.setattr(archive, "TRIAL", 2)
        with catalogs_in_memory(patch):
            _live_through(Path(td), steps, ending)


class Machine:
    """One Mac's catalog, and the harm in the bucket that it has met."""

    def __init__(self, path):
        self.path, self.noticed = path, set()
        with self.opened() as catalog:
            catalog.set(checked_recipient="made-up")

    @contextlib.contextmanager
    def opened(self):
        catalog = Catalog(self.path)
        try:
            yield catalog
        finally:
            catalog.close()

    def knows(self):
        with self.opened() as catalog:
            versions = [catalog.get(version_id) for version_id in catalog.ids()]
            return {version.id: version for version in versions}, catalog.trial()


def _live_through(root, steps, ending):
    """Take each step, and hold what the archive says against what is there.

    At the end either all harm is healed, or a machine must repair it with what
    is left here.
    """

    store, machines, units = ShakyStore(), [], []
    truth: dict[str, dict] = {}  # What each version is, by who stored it.
    contradicted: set[str] = set()
    complaints: list[str] = []  # Of the last check.
    recovery = archive.recovery_files("made-up", ARMOR, b"note")
    rules = policy.Rules(("/made-up",), digest="made up")

    def write(number, text):
        path = root / f"made-up-{number}.jsonl"
        path.write_text(json.dumps({"cwd": "/made-up", "text": f"{number} {text}"}))
        os.utime(path, ns=(OLD_NS, OLD_NS))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        facts = {"source": "claudecode", "source_path": str(path), "file_hash": digest}
        units[number:] = [
            policy.Unit(policy.IndexedSession(path.stem, facts)),
            *units[number + 1 :],
        ]

    def machine():
        machines.append(Machine(root / f"machine-{len(machines)}.db"))
        return machines[-1]

    def push(new_trial):
        chosen = policy.Selection(list(units), Counter(), rules, frozenset(), OPEN)
        with mac.opened() as catalog:
            listing = archive.check_ready(store, catalog, "made-up")
            patience = archive.Patience(store)
            archive.store_recovery(store, recovery, patience)
            result = archive.push(
                *(store, catalog, chosen, "made-up", listing),
                settle_days=14,
                still_allowed=lambda: True,
                new_trial=new_trial,
                patience=patience,
            )
        return result.clean

    def verify(key):
        with mac.opened() as catalog:
            counts = archive.verify(store, catalog, None, key, recovery)
            complaints[:] = _bad(counts)
            return archive.nothing_wrong(counts)

    def restorable(bucket):
        """The transcripts that a new machine brings back from this bucket."""

        fresh, whole = Machine(root / f"fresh-{secrets.token_hex(8)}.db"), set()
        with fresh.opened() as catalog:
            with contextlib.suppress(ArchiveError):
                archive.rebuild_catalog(bucket, catalog, b"made-up")
            for version_id in catalog.ids():
                facts = catalog.get(version_id).facts
                right = truth.get(version_id, facts)
                data = bucket.objects.get(archive._data_name(version_id), b"")
                if hashlib.sha256(data).hexdigest() == right["sha256"]:
                    assert facts == right  # The data was there to tell.
                with contextlib.suppress(ArchiveError):
                    archive._open_archived(bucket, facts, b"made-up")
                    whole.add(facts["files"][0]["sha256"])
        return whole

    def contradict(number):
        """Add a sound record that says something else, beside a right one."""

        there = {_id(name) for name in store.objects if "/record-" in name}
        if beside := sorted(truth.keys() & there):
            version_id = beside[number % len(beside)]
            right = truth[version_id]
            other = truth[beside[(number + 1) % len(beside)]]
            names = ("session_id", "files", "stem", "source_path")
            wrong = (
                {"source": "x"},
                {"sha256": "0" * 64},
                {"size": right["size"] + 1},
                {key: other[key] for key in names},
            )[number // 2 % 4]
            if {**right, **wrong} == right:
                return
            contradicted.add(version_id)
            archive._send_record(
                *(store, mock.Mock(), {**right, **wrong}, "made-up"),
                archive.Listing({}, {}, 0),
            )

    def restore(number):
        """Bring a version back, which must then be the right one."""

        with mac.opened() as catalog:
            if not (ids := sorted(catalog.ids())):
                return
            version = catalog.get(ids[number % len(ids)])
            session_id = version.facts["session_id"]
            place = [v.id for v in catalog.find(session_id)].index(version.id)
            into, wrong = root / f"back-{secrets.token_hex(8)}", catalog.mistaken()
            try:
                path = archive.restore_session(
                    *(store, catalog, session_id, b"made-up"),
                    dest=into,
                    version=place + 1,
                )
            except ArchiveError as exc:
                # What it found out is kept, one way or the other.
                if isinstance(exc, archive.Contradiction):
                    assert version.id in catalog.mistaken()
                else:
                    assert not catalog.get(version.id).read_back
                raise
            assert catalog.get(version.id).read_back and catalog.mistaken() == wrong
            came = hashlib.sha256(path.read_bytes()).hexdigest()
            # Of one whose upload was cut off, only the bucket tells.
            right = truth.get(version.id, version.facts)
            assert came == right["files"][0]["sha256"]

    mac = machine()
    # Once all harm is healed, nothing may stand in the way for good. Nor may it
    # where the sessions are still here and only the bucket is harmed.
    after = [("heal" if ending == "heal" else "calm", 0)]
    after += [("new machine" if ending == "repair anew" else "rebuild", 0)]
    # The first check may find harm to a trial session, and the second ends the trial.
    after += [("push", 0), ("verify", 1), ("push", 0), ("verify", 1)]
    after += [("push", 0), ("verify", 0)]
    for turn, (step, number) in enumerate([*steps, *after]):
        clean, steady = False, store.countdown is None and store.lie is None
        store.unanswered = 0
        store.noticed, sent = mac.noticed, store.objects.keys() | store.originals.keys()
        knew, trial = mac.knows()
        try:
            if step == "add and push":
                write(len(units), number)
            elif step == "change and push" and units:
                write(number % len(units), f"{number} and {turn}")
            if step.endswith("push") or step == "new trial":
                clean = push(new_trial=step == "new trial")
            elif step == "verify":
                clean = verify(b"made-up" if number % 2 else None)
            elif step == "restore":
                restore(number)
            elif step == "contradict":
                contradict(number)
            elif step in ("rebuild", "new machine"):
                if step == "new machine":
                    mac = machine()
                    (knew, trial), store.noticed = mac.knows(), mac.noticed
                with mac.opened() as catalog:
                    found = archive.rebuild_catalog(store, catalog, b"made-up")
                    # What was noted wrongly is right now, or complained about.
                    assert not (found.clean and catalog.mistaken())
                clean = found.clean
                if clean:
                    now, _ = mac.knows()
                    kept = [key for key in knew if knew[key].read_back]
                    assert all(now[key].read_back for key in kept)
            elif step == "other machine":
                mac = machines[number % len(machines)]
                (knew, trial), store.noticed = mac.knows(), mac.noticed
            elif step in ("cut off", "no answer"):
                store.countdown = number
                store.failure = Stopped if step == "cut off" else archive.TransferError
            elif step.startswith("lie: "):
                store.lie, store.number = step.removeprefix("lie: "), number
            elif step.startswith("harm: "):
                store.harm(
                    *(step.removeprefix("harm: "), number // 2, bool(number % 2)),
                    contradicted,
                )
            elif step == "swap":
                store.swap(number)
            elif step == "heal":
                store.heal()
                for other in machines:
                    other.noticed.clear()
        except (ArchiveError, Stopped) as exc:
            if "Nothing in the archive could be opened" in str(exc):
                assert ending != "heal" or turn < len(steps)
                return  # As with a wrong key: a new bucket is the way out.
            healed = turn >= len(steps) and units
            assert not healed, f"{step} still refused once all was healed"
        assert not (clean and store.unanswered), f"{step} kept a silence to itself"
        if step not in ("cut off", "no answer"):
            store.countdown = None
        if not step.startswith("lie: "):
            store.lie = None

        # What a machine knew of a version never goes away, and changes only when a
        # rebuild asked the version itself.
        knows, trial_now = mac.knows()
        if step.endswith("push") or step == "new trial":
            truth.update((key, knows[key].facts) for key in knows.keys() - knew.keys())
        for key in knew:
            if knows[key].facts != knew[key].facts:
                assert step == "rebuild"
                assert knows[key].facts == truth.get(key, knows[key].facts)
        # Until the trial is passed, only its own sessions are sent.
        new = {knows[key].facts["session_id"] for key in knows.keys() - knew.keys()}
        if trial_now and step not in ("rebuild", "new machine"):
            assert new <= set(trial_now)
        if trial is not None and trial_now != trial and step != "new trial":
            # Only a check with the key ends it, once it has opened them all.
            assert step == "verify" and number % 2 and trial_now == []
            there = restorable(store.as_if_healed(but=store.originals))
            opened = [v.facts for v in knows.values() if v.read_back]
            stored = {v.facts["session_id"] for v in knows.values()} & set(trial)
            assert stored
            for session_id in stored:
                assert any(
                    f["session_id"] == session_id and f["files"][0]["sha256"] in there
                    for f in opened
                )
        # Nothing stored is ever replaced (``put`` checks that) or deleted.
        assert sent <= store.objects.keys() | store.originals.keys()

        must = ("push", "verify") if ending == "heal" else "push"
        if turn >= len(steps) and step.endswith(must) and units:
            assert clean, f"{step} still complains at the end"
        if turn == len(steps) + len(after) - 1 and units:
            # What was lost for good may be called lost, and nothing else.
            assert set(complaints) <= {archive.DAMAGED, archive.MISTAKEN}
            with mac.opened() as catalog:
                for version_id in catalog.mistaken():
                    data = store.objects.get(archive._data_name(version_id), b"")
                    right = truth.get(version_id, {"sha256": None})["sha256"]
                    assert hashlib.sha256(data).hexdigest() != right
        if turn == len(steps) + len(after) - 2:
            there = restorable(store.as_if_healed(but=store.originals))
            assert {unit.main["file_hash"] for unit in units} <= there
        if not (clean and steady) or not step.endswith(("push", "verify", "trial")):
            continue
        if step == "verify":
            # A check that finds nothing answers for the bucket as it is.
            there = restorable(store.as_if_healed(but=store.originals))
            for version in knows.values():
                assert version.facts["files"][0]["sha256"] in there
        else:
            # A push answers for all but the harm this machine has never met.
            there = restorable(store.as_if_healed(but=mac.noticed))
            for unit in units:
                if not trial_now or unit.main.session_id in trial_now:
                    assert unit.main["file_hash"] in there
        event(f"{step} was clean with{'' if store.originals else 'out'} harm left")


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
        chosen = policy.select(None, rules, OPEN)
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
@pytest.mark.parametrize("sign", agents.SIGNS)
def test_agents_cannot_run_the_key_commands(command, sign, monkeypatch):
    monkeypatch.setenv(sign, "1")
    result = CliRunner().invoke(archive_cli.archive_group, command)
    assert result.exit_code == 1 and "only the owner" in result.output


@pytest.fixture
def owner(world, tmp_path, monkeypatch):
    """The commands, with a made-up bucket, state folder and owner's key."""

    state = tmp_path / "state"
    own = state / archive.key_file_name(world.key.recipient)
    own.write_text("-----BEGIN AGE ENCRYPTED FILE-----\nmade up\n")
    world.catalog.set(sealed_key=hashlib.sha256(own.read_bytes()).hexdigest())
    monkeypatch.setattr(archive_cli, "STATE", state)
    monkeypatch.setattr(archive, "TRIAL", 2)
    world.catalog.conn.execute("DELETE FROM settings WHERE key = 'trial'")
    monkeypatch.setattr(archive_cli, "_store", lambda: world.store)
    monkeypatch.setattr(archive_cli, "_owner_only", lambda: None)
    monkeypatch.setattr(archive, "load_identity", lambda path: world.key.identity)

    def run(*args):
        if args[0] == "push":
            args += ("--policy", str(world.policy), "--db", str(world.db))
        return CliRunner().invoke(archive_cli.archive_group, list(args))

    return run


def test_only_the_trial_goes_up_until_the_owner_opened_all_of_it(world, owner):
    hidden = [str(world.home)]
    for index in range(5):
        session_id, path = world.add(text=str(index))
        hidden += [session_id, path.name]
    first = owner("push")
    assert first.exit_code == 0 and "uploaded: 2" in first.output, first.output
    assert "verify --open" in first.output
    again = owner("push")
    assert again.exit_code == 0 and "already archived: 2" in again.output
    assert "verify --open" in again.output
    assert owner("verify").exit_code == 0
    assert "uploaded" not in owner("push").output  # The key must open them.
    opened = owner("verify", "--open")
    assert opened.exit_code == 0 and "opened and equal: 2" in opened.output
    assert "trial is passed" in opened.output
    rest = owner("push")
    assert rest.exit_code == 0 and "uploaded: 3" in rest.output, rest.output
    for text in hidden:
        assert text not in first.output + again.output + opened.output + rest.output


def test_nobody_takes_a_trial_sessions_place(world, owner, monkeypatch):
    for index in range(4):
        world.add(text=str(index))
    real, calls = archive.upload_session, []

    def stop(*args):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(archive, "upload_session", stop)
    assert owner("push").exit_code == 1
    monkeypatch.setattr(archive, "upload_session", real)
    trial = world.catalog.trial()
    assert len(trial) == 2 and len(world.session_objects()) == 1

    name = world.session_objects()[0]
    world.store.objects[name] = world.store.objects[name][:-1] + b"?"
    assert owner("verify", "--open").exit_code == 1
    # The damaged one goes up once more, and the one that was still to come.
    assert "uploaded: 2" in owner("push").output
    stored = {world.catalog.get(key).facts["session_id"] for key in world.catalog.ids()}
    assert stored == set(trial) and world.catalog.trial() == trial
    assert owner("verify", "--open", "--sample", "0").exit_code == 0
    assert "uploaded: 2" in owner("push").output


def test_a_trial_that_cannot_be_passed_has_one_way_out(world, owner, monkeypatch):
    paths = [world.add(text=str(index))[1] for index in range(4)]
    owner("push")
    first = world.catalog.trial()
    name = world.session_objects()[0]
    whole = world.store.objects.pop(name)
    lost = world.catalog.get(name.split("/")[-2]).facts["source_path"]
    Path(lost).rename(paths[0].with_name("away"))  # Gone from this Mac as well.
    assert owner("verify", "--open").exit_code == 1
    stuck = owner("push")
    assert stuck.exit_code == 1 and "--new-trial" in stuck.output
    assert world.catalog.trial() == first

    monkeypatch.setattr(archive_cli, "_owner_only", lambda: archive_cli._fail("no"))
    assert owner("push", "--new-trial").exit_code == 1  # An agent can't.
    assert world.catalog.trial() == first
    monkeypatch.setattr(archive_cli, "_owner_only", lambda: None)
    owner("push", "--new-trial")
    assert len(world.catalog.trial()) == 2  # The plan goes on after the first ones.
    assert not set(world.catalog.trial()) & set(first)
    checked = owner("verify", "--open")
    assert "trial is passed" in checked.output and checked.exit_code == 1
    assert archive.DAMAGED in checked.output  # Still lost, and still said.
    world.store.objects[name] = whole
    assert owner("verify").exit_code == 0


def test_a_new_machine_proves_the_key_before_anything_goes_up(
    world, owner, tmp_path, monkeypatch
):
    for index in range(3):
        world.add(text=str(index))
    owner("push")
    owner("verify", "--open")
    assert "uploaded: 1" in owner("push").output
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    assert owner("rebuild").exit_code == 0
    for text in ("new", "newer", "newest"):
        world.add(text=text)
    # A new trial, which may well have new sessions on its list, but not all three.
    assert owner("push").exit_code == 0
    assert world.catalog_now().held()[0] < 6
    assert owner("verify", "--open").exit_code == 0
    owner("push")
    assert world.catalog_now().held()[0] == 6


def test_a_trial_session_that_was_never_sent_does_not_block_it(world, owner):
    paths = [world.add(text=str(index))[1] for index in range(3)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "upload_session", mock.Mock(side_effect=OSError))
        assert owner("push").exit_code == 1
    assert owner("verify", "--open").exit_code == 1  # Nothing is stored yet.
    in_use = next(p for p in paths if p.stem == world.catalog.trial()[0])
    os.utime(in_use)
    half = owner("push")
    assert half.exit_code == 0 and "uploaded: 1" in half.output
    assert "trial is passed" in owner("verify", "--open").output
    rest = owner("push").output
    assert "uploaded: 1" in rest and "not settled: 1" in rest


def test_an_empty_trial_is_never_saved(world, owner):
    _, path = world.add()
    os.utime(path)
    result = owner("push")
    assert result.exit_code == 1 and "no session is ready" in result.output
    assert world.catalog.trial() is None
    assert archive.SILENT not in result.output
    os.utime(path, ns=(OLD_NS, OLD_NS))
    assert "uploaded: 1" in owner("push").output


def test_push_reports_a_session_it_could_not_read(world, owner, monkeypatch):
    world.add()
    owner("push")

    def gone(unit):
        raise archive.SourceChanged("gone")

    monkeypatch.setattr(archive, "session_members", gone)
    result = owner("push")
    assert result.exit_code == 1 and f"{archive.UNREAD}: 1" in result.output


def test_rebuild_and_restore_commands_on_a_new_machine(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add(side=world.side)
    owner("push")
    before = snapshot(world.home)
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    for command in (["push"], ["verify"], ["restore", "--all"]):
        refused = owner(*command)  # After a failed rebuild, the only way on.
        assert refused.exit_code == 1 and "rebuild --key FILE" in refused.output
    rebuilt = owner("rebuild")
    assert rebuilt.exit_code == 0 and "1 sessions in 1 versions" in rebuilt.output
    restored = owner("restore", session_id)
    assert restored.exit_code == 0, restored.output
    assert archive_cli.TIDY in restored.output
    assert snapshot(world.home) == before
    # Here, the first push chooses new trial sessions: none that was only lost.
    assert "already archived: 1" in owner("push").output
    assert owner("verify", "--open").exit_code == 0
    world.add(text="new")
    assert "uploaded: 1" in owner("push").output


def test_everything_comes_back_on_a_new_machine(world, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "TRIAL", 25)
    paths = [world.add(text=str(i), side=world.side)[1] for i in range(3)]
    owner("push")
    before = snapshot(world.home)
    paths[0].write_text(paths[0].read_text().replace('"0"', '"changed"'))
    os.utime(paths[0], ns=(OLD_NS, OLD_NS))
    owner("push")  # So there are two versions of the first one.
    newest = world.catalog_now().find(paths[0].stem)[0]
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    assert owner("rebuild").exit_code == 0
    # The bucket lost the newer version, and one session gives no answer.
    whole = world.store.objects.pop(archive._data_name(newest.id))
    silent = world.catalog_now().find(paths[1].stem)[0]
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, {archive._data_name(silent.id)})
        result = owner("restore", "--all")
    assert result.exit_code == 1
    for line in (f"{archive.OLDER}: 1", "no answer: 1", "restored: 1"):
        assert line in result.output.splitlines()
    # The next run brings the rest, and leaves alone what is there.
    result = owner("restore", "--all")
    assert result.exit_code == 1 and "restored: 1" in result.output.splitlines()
    assert "already there: 1" in result.output.splitlines()
    assert archive_cli.TIDY in result.output
    assert snapshot(world.home) == before

    # Into another folder, all in their newest versions, and with a file in the way.
    world.store.objects[archive._data_name(newest.id)] = whole
    out = tmp_path / "out"
    out.mkdir()
    (out / paths[2].name).write_text("mine")
    result = owner("restore", "--all", "--to", str(out))
    assert result.exit_code == 1 and "not restored: 1" in result.output
    assert f"{paths[2].stem}: " in result.output
    assert (out / paths[2].name).read_text() == "mine"
    (out / paths[2].name).unlink()
    result = owner("restore", "--all", "--to", str(out))
    assert result.exit_code == 0, result.output
    assert "already there: 2" in result.output and "restored: 1" in result.output
    assert archive_cli.TIDY not in result.output  # Nothing tidies that folder.
    assert '"changed"' in (out / paths[0].name).read_text()


@pytest.mark.parametrize("why", ["silent", "stopped", "damaged"])
def test_restoring_everything_says_what_is_not_known_here(
    world, owner, tmp_path, monkeypatch, why
):
    monkeypatch.setattr(archive, "TRIAL", 25)
    for index in range(3):
        world.add(text=str(index))
    owner("push")
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    result = owner("restore", "--all")
    assert result.exit_code == 1  # Nothing is known here yet.
    assert owner("rebuild").exit_code == 0
    last = world.catalog_now().get(world.catalog_now().ids()[-1])
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "newer-mac")
    both = {last.record, archive._data_name(last.id)}
    with pytest.MonkeyPatch.context() as patch:
        if why == "silent":
            _silent(world, patch, both)
        elif why == "damaged":
            world.store.objects.update(dict.fromkeys(both, b"damaged"))
        else:
            real, left = archive.Catalog.add, iter([None, None])

            def add(*args, **options):
                next(left)
                return real(*args, **options)

            patch.setattr(archive.Catalog, "add", add)
        assert owner("rebuild").exit_code != 0
    for _ in range(2):
        result = owner("restore", "--all")
        assert result.exit_code == 1 and f"{archive.UNKNOWN}: 1" in result.output
        assert "Run 'archive rebuild'" in result.output
    assert len(list(world.home.rglob("*.jsonl"))) == 2


@pytest.mark.parametrize("known", ["in doubt", "wrong"])
def test_restoring_everything_never_hides_a_session_behind_another(
    world, owner, tmp_path, monkeypatch, known
):
    """A wrong record names a session that has a good, newer version."""

    away, _ = world.add(text="away")
    here, _ = world.add(text="here")
    assert owner("push").exit_code == 0
    version, ours = (world.catalog.find(i)[0] for i in (away, here))
    _plant(
        world,
        version,
        **{key: ours.facts[key] for key in ("session_id", "files", "stem")},
        source_path=ours.facts["source_path"],
        archived_at="2020-01-01T00:00:00.000000+00:00",
    )
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    with pytest.MonkeyPatch.context() as patch:
        if known == "in doubt":
            _silent(world, patch, {version.record, archive._data_name(version.id)})
            assert owner("rebuild").exit_code == 1
        else:
            right = world.store.objects.pop(version.record)
            assert owner("rebuild").exit_code == 0
            assert archive.MISTAKEN in owner("verify", "--open", "--all").output
            world.store.objects[version.record] = right
    for _ in range(2):
        result = owner("restore", "--all")
        assert result.exit_code == 1 and "Run 'archive rebuild'" in result.output
    assert owner("rebuild").exit_code == 0
    assert owner("restore", "--all").exit_code == 0
    assert len(list(world.home.rglob("*.jsonl"))) == 2


def test_restoring_everything_goes_on_past_a_folder_that_refuses(world, owner):
    paths = [world.add(text=str(index))[1] for index in range(2)]
    world.push()
    for path in paths:
        path.unlink()
    real, first = tempfile.mkdtemp, iter([True])

    def mkdtemp(*args, **options):
        if options.get("prefix", "").startswith(".logpile") and next(first, False):
            raise PermissionError(13, "Permission denied")
        return real(*args, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tempfile, "mkdtemp", mkdtemp)
        result = owner("restore", "--all")
    assert result.exit_code == 1
    assert "not restored: 1" in result.output and "restored: 1" in result.output
    assert "Permission denied" in result.output
    result = owner("restore", "--all")
    assert result.exit_code == 0 and "already there: 1" in result.output


def test_a_new_computer_is_told_what_it_lacks(world, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    result = owner("push")
    assert result.exit_code == 1 and "run 'archive rebuild'" in result.output
    away = world.db.rename(world.db.with_name("away.db"))
    result = owner("push")
    assert result.exit_code == 1 and "Run 'logpile sync' first" in result.output
    away.rename(world.db)
    world.policy.unlink()
    result = owner("push")
    assert result.exit_code == 1 and "There is no policy.json" in result.output


def test_a_silent_key_copy_is_not_called_damaged(world, owner, tmp_path, monkeypatch):
    world.add()
    owner("push")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    copies = {name for name in world.store.objects if name.endswith(".age")}
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, copies)
        result = owner("rebuild")
    assert copies and result.exit_code == 1
    assert "gave no key file. Run this again." in result.output
    assert "the words" not in result.output
    assert owner("rebuild").exit_code == 0


def test_a_session_that_is_there_already_is_no_failure(world, owner):
    session_id, path = world.add(side=world.side)
    owner("push")
    for args in ((session_id,), ("--all",)):
        result = owner("restore", *args)
        assert result.exit_code == 0 and "already there" in result.output
        assert "What came back" not in result.output
    path.write_text("mine")
    for args in ((session_id,), ("--all",)):
        result = owner("restore", *args)
        assert result.exit_code == 1 and "not all of it is as archived" in result.output
    assert path.read_text() == "mine"


def test_restore_wants_one_session_or_all(world, owner):
    for args in ((), ("x", "--all"), ("--all", "--version", "2")):
        assert owner("restore", *args).exit_code == 2
    result = owner("restore", "--all")
    assert result.exit_code == 1 and "knows no stored session" in result.output
    world.add()
    owner("push")
    with pytest.raises(ArchiveError, match="not this archive's key"):
        archive.restore_all(
            world.store, world.catalog, OneTimeKey.like(CLASSIC).identity
        )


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
    # This file is sealed anew, so the bucket has no equal copy before a push.
    assert archive.UNSAVED in owner("verify").output
    owner("push")
    assert owner("verify", "--open").exit_code == 0


def test_a_rebuild_tries_every_copy_of_the_key_file(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add()
    owner("push")
    (key_file,) = (n for n in world.store.objects if n.endswith(".age"))
    whole = world.store.objects[key_file]
    world.store.objects[key_file] = ARMOR + b"damaged"
    assert owner("verify").exit_code == 1
    assert owner("push").exit_code == 0 and owner("verify").exit_code == 0
    shutil.rmtree(world.home / ".claude")

    def load(path):
        if path.read_bytes() != whole:
            raise ArchiveError("The key file could not be opened.")
        return world.key.identity

    monkeypatch.setattr(archive, "load_identity", load)
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    found = owner("rebuild")
    assert found.exit_code == 0, found.output
    assert owner("restore", session_id).exit_code == 0


def test_a_rebuild_that_missed_something_is_mentioned_by_restore(
    world, owner, tmp_path, monkeypatch
):
    ids = [world.add(text=str(index))[0] for index in range(2)]
    owner("push")
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    lost = world.session_objects()[0].removesuffix("/data")
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, {n for n in world.store.objects if n.startswith(lost)})
        first = owner("rebuild")
        assert first.exit_code == 1 and "1 gave no answer" in first.output
    results = [owner("restore", session_id) for session_id in ids]
    assert sorted(result.exit_code for result in results) == [0, 1]
    assert all("Run 'archive rebuild'" in result.output for result in results)
    assert owner("rebuild").exit_code == 0
    (missing,) = (i for i, result in zip(ids, results) if result.exit_code)
    last = owner("restore", missing)
    assert last.exit_code == 0 and "Run 'archive rebuild'" not in last.output


def test_a_new_trial_leaves_out_what_the_last_one_lost(world, owner):
    for index in range(4):
        world.add(text=str(index))
    owner("push")
    first = world.catalog.trial()
    name = world.session_objects()[0]
    world.store.objects[name] = b"broken"
    assert owner("verify", "--open").exit_code == 1
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "upload_session", mock.Mock(side_effect=OSError))
        stuck = owner("push")
        assert stuck.exit_code == 1 and "--new-trial" in stuck.output
    lost = world.catalog.get(name.split("/")[-2]).facts["session_id"]
    owner("push", "--new-trial")
    second = world.catalog.trial()
    assert lost in first and lost not in second and len(second) == 2
    assert owner("verify", "--open").exit_code == 1  # The lost one is reported,
    assert world.catalog.trial() == []  # but the new trial is passed.
    assert "uploaded: 1" in owner("push").output
    assert owner("verify", "--open").exit_code == 0


def test_only_the_key_file_that_the_words_opened_is_used(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add()
    (own,) = (tmp_path / "state").glob("*.age")
    whole = own.read_bytes()

    def load(path):
        if path.read_bytes() != whole:
            raise ArchiveError("The key file could not be opened.")
        return world.key.identity

    monkeypatch.setattr(archive, "load_identity", load)
    own.write_bytes(whole[:-3])
    result = owner("push")
    assert result.exit_code == 1 and "ten words opened" in result.output
    assert not world.store.objects
    # Nothing is stored yet, so the way out is to start over.
    (tmp_path / "state" / "catalog.db").rename(tmp_path / "away.db")

    def make(path):
        path.write_bytes(whole)
        return world.key.recipient

    monkeypatch.setattr(archive, "make_owner_key", make)
    made = CliRunner().invoke(archive_cli.archive_group, ["init"], input="y\n")
    assert made.exit_code == 0, made.output
    assert owner("push").exit_code == 0

    # Once the bucket has it, that copy is the way out.
    own.write_bytes(whole[:-3])
    for command in (("push",), ("verify", "--all"), ("restore", session_id)):
        result = owner(*command)
        assert result.exit_code == 1 and "ten words opened" in result.output
    rebuilt = owner("rebuild")
    assert rebuilt.exit_code == 0, rebuilt.output
    assert own.read_bytes() == whole
    assert owner("push").exit_code == 0 and owner("verify", "--open").exit_code == 0


def test_a_key_copy_that_gave_no_answer_is_not_forgotten(
    world, owner, tmp_path, monkeypatch
):
    session_id, _ = world.add()
    owner("push")
    world.keep_recovery(sealed=b"another")
    keys = sorted(n for n in world.store.objects if n.endswith(".age"))
    assert len(keys) == 2
    shutil.rmtree(world.home / ".claude")
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, {keys[0]})
        result = owner("rebuild")
        assert result.exit_code == 1 and "1 gave no answer" in result.output
    assert "Run 'archive rebuild'" in owner("restore", session_id).output
    assert owner("rebuild").exit_code == 0
    last = owner("restore", session_id, "--to", str(tmp_path / "out"))
    assert last.exit_code == 0 and "Run 'archive rebuild'" not in last.output


def test_stale_copies_never_fill_a_trial(world, owner, tmp_path):
    for index in range(3):
        copy = tmp_path / f"copy-{index}.jsonl"
        _, path = world.add(text=str(index), shared_path=str(copy))
        if index < 2:  # The copy is of another moment than the index.
            path.write_text(path.read_text() + "\n")
        os.utime(path, ns=(OLD_NS, OLD_NS))
        path.rename(copy)
    result = owner("push")
    assert result.exit_code == 0 and "uploaded: 1" in result.output
    assert "trial is passed" in owner("verify", "--open").output


def test_a_file_that_cannot_be_read_keeps_no_other_session_here(
    world, owner, monkeypatch
):
    for index in range(3):
        world.add(text=str(index))
    ids = [unit.main.session_id for unit in world.choose().allowed]
    real = archive.scan

    def scan(rules, excluded, name, reader):
        if name == f"{ids[0]}.jsonl":
            raise OSError("input/output error")
        return real(rules, excluded, name, reader)

    monkeypatch.setattr(archive, "scan", scan)
    result = owner("push")
    assert result.exit_code == 0 and "uploaded: 2" in result.output, result.output
    assert set(world.catalog.trial()) == set(ids[1:])


def test_every_session_has_its_turn_in_a_trial(world, owner, monkeypatch):
    """Two trials' worth never goes up, one was damaged, and one is good."""

    ids = [world.add(text=str(index))[0] for index in range(6)]
    order = [unit.main.session_id for unit in world.choose().allowed]
    world.catalog.start_trial([order[4]])
    owner("push")
    name = world.session_objects()[0]
    world.store.objects[name] = b"damaged"
    world.catalog.conn.execute("DELETE FROM settings WHERE key = 'trial'")
    real = archive.upload_session

    def upload(store, catalog, unit, *rest):
        if unit.main.session_id in order[:4]:
            raise OSError("never works")
        return real(store, catalog, unit, *rest)

    monkeypatch.setattr(archive, "upload_session", upload)
    assert sorted(ids) == sorted(order)
    assert owner("push").exit_code == 1
    for turn in (order[2:4], order[4:6]):
        result = owner("push", "--new-trial")
        assert world.catalog.trial() == turn
    assert result.exit_code == 0 and "uploaded: 2" in result.output
    assert "trial is passed" in owner("verify", "--open").output


def test_a_session_that_blocked_a_trial_does_not_block_the_next(
    world, owner, monkeypatch
):
    """It is damaged in the bucket, never goes up again, and few others are left."""

    for index in range(3):
        world.add(text=str(index))
    owner("push")
    first = world.catalog.trial()
    name = archive._data_name(world.catalog.find(first[0])[0].id)
    world.store.objects[name] = b"damaged"
    lost = world.catalog.get(name.split("/")[-2]).facts["session_id"]
    real = archive.upload_session

    def upload(store, catalog, unit, *rest):
        if unit.main.session_id == lost:
            raise OSError("never works")
        return real(store, catalog, unit, *rest)

    monkeypatch.setattr(archive, "upload_session", upload)
    assert lost in first and owner("verify", "--open").exit_code == 1
    assert owner("push", "--new-trial").exit_code == 0
    assert lost not in world.catalog.trial()
    assert "trial is passed" in owner("verify", "--open").output


def test_sessions_that_never_go_up_do_not_fill_the_next_trial(
    world, owner, monkeypatch
):
    ids = [world.add(text=str(index))[0] for index in range(4)]
    real = archive.upload_session
    stuck: list[str] = []

    def upload(store, catalog, unit, *rest):
        if unit.main.session_id in (stuck or catalog.trial()):
            raise OSError("too long, whatever")
        return real(store, catalog, unit, *rest)

    monkeypatch.setattr(archive, "upload_session", upload)
    assert owner("push").exit_code == 1
    stuck += world.catalog.trial()
    assert len(stuck) == 2
    result = owner("push", "--new-trial")
    assert result.exit_code == 0 and "uploaded: 2" in result.output
    assert set(world.catalog.trial()) == set(ids) - set(stuck)


def test_push_says_what_is_noted_and_what_the_bucket_lists(world, owner):
    _, path = world.add()
    result = owner("push")
    assert "1 sessions in 1 versions. The bucket lists 1 of these" in result.output
    owner("verify", "--open")
    del world.store.objects[world.session_objects()[0]]
    os.utime(path)  # Too new to go up again, so push doesn't ask for it.
    result = owner("push")
    assert "1 sessions in 1 versions. The bucket lists 0 of these" in result.output


@pytest.mark.parametrize("option", [(), ("--new-trial",)])
def test_a_new_machine_repairs_its_only_session(
    world, owner, tmp_path, monkeypatch, option
):
    world.add()
    owner("push")
    name = world.session_objects()[0]
    world.store.objects[name] = world.store.objects[name][:-1]
    monkeypatch.setattr(archive_cli, "STATE", tmp_path / "new-mac")
    assert owner("rebuild").exit_code == 0
    result = owner("push", *option)
    assert result.exit_code == 0 and "uploaded: 1" in result.output
    assert "trial is passed" in owner("verify", "--open").output
    assert owner("verify").exit_code == 0


def test_a_new_trial_takes_lost_sessions_if_there_are_no_others(world, owner):
    world.add()
    owner("push")
    name = world.session_objects()[0]
    world.store.objects[name] = b"broken"
    assert owner("verify", "--open").exit_code == 1
    result = owner("push", "--new-trial")
    assert result.exit_code == 0 and "uploaded: 1" in result.output


def test_a_push_says_that_something_gave_no_answer(world, owner):
    world.add()
    owner("push")
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, set(world.session_objects()))
        assert owner("verify").exit_code == 1
        result = owner("push")
        assert "uploaded: 1" in result.output and "no answer: 1" in result.output
        assert result.exit_code == 1
        assert owner("push").exit_code == 0
    # The same for a recovery file, which gets another copy.
    first = {n for n in world.store.objects if n.startswith(archive.RECOVERY_PREFIX)}
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, first)
        result = owner("push")
        assert result.exit_code == 1 and "no answer: 2" in result.output
    assert owner("push").exit_code == 0


def test_a_silent_bucket_is_noticed_while_a_trial_is_chosen(world):
    for index in range(4):
        world.add(text=str(index))
    world.push()
    for version_id in world.catalog.ids():
        world.catalog.looked(version_id, False)
    with pytest.MonkeyPatch.context() as patch:
        _silent(world, patch, set(world.store.objects))
        asked = mock.Mock(side_effect=world.store.sizes)
        patch.setattr(world.store, "sizes", asked)
        world.push(new_trial=True)
        # check_ready asks once and lists once; then three silences ask again.
        assert asked.mock_calls.count(mock.call(archive.RECOVERY_PREFIX)) > 1


def test_a_trial_session_seen_to_be_gone_does_not_count_as_stored(world, owner):
    _, path = world.add()
    assert "1 of the 1 trial sessions are stored" in owner("push").output
    (name,) = world.session_objects()
    whole = world.store.objects.pop(name)
    os.utime(path)  # Too new to go up again now.
    result = owner("push")
    assert result.exit_code == 1 and "not settled: 1" in result.output
    assert "1 of the 1 trial sessions are damaged or not stored" in result.output
    world.store.objects[name] = whole
    assert "1 of the 1 trial sessions are stored" in owner("push").output


def test_a_wrong_note_is_said_by_every_command(world, owner, tmp_path):
    ids = [world.add(text=str(index))[0] for index in range(2)]
    owner("push")
    world.catalog.set_mistaken(world.catalog.find(ids[0])[0].id)
    for command, exit_code in (("push", 0), ("verify", 1)):
        result = owner(command)
        assert result.exit_code == exit_code
        assert "Run 'archive rebuild'" in result.output
        if command == "push":  # It counts for nothing, so its session goes up again.
            assert "uploaded: 1" in result.output.splitlines()
    result = owner("restore", ids[1], "--to", str(tmp_path / "out"))
    assert result.exit_code == 0 and "Run 'archive rebuild'" in result.output
    for command in ("rebuild", "push", "verify"):
        result = owner(command)
        assert result.exit_code == 0 and "itself says" not in result.output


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
