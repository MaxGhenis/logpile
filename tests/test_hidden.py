"""Hidden sessions stay in the index, and no command or page shows them."""

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from logpile import apfs, sync
from logpile.backup import discover_raw_paths
from logpile.cli import cli
from logpile.db import get_db, init_db, set_session_visibility
from logpile.hidden import HiddenListError, hide, matcher, read_list
from logpile.search import backfill_search_index
from logpile.sync import SyncLimits, reconcile_session_storage, sync_sessions
from logpile.web.app import create_app

SECRET = "tamarillo"  # In every session that must not be shown.
OPEN = "aaaaaaaa-0000-4000-8000-000000000001"
CLOSED = "bbbbbbbb-0000-4000-8000-000000000002"
BELOW = "agent-a1111111111111111"
DEEP = "agent-a2222222222222222"
ALONE = "agent-a3333333333333333"
SISTER = "agent-a4444444444444444"
IN_RUN = "agent-a5555555555555555"
RUN = "wf_12345678-abc"
# Codex: a listed session, its sub-agent, that one's sub-agent, a fork of that.
CODEX = [
    f"rollout-2026-12-01T10-00-0{i}-0198c0de-0000-7000-8000-00000000000{i}"
    for i in range(1, 6)
]
HIDDEN = {CLOSED, BELOW, DEEP, ALONE, IN_RUN, *CODEX[:4]}
SHOWN = {OPEN, SISTER, CODEX[4]}
LISTED = (CLOSED, ALONE, RUN, CODEX[0])


def digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


def transcript(name, text):
    base = {"sessionId": name, "timestamp": "2026-12-01T10:00:00Z", "cwd": "/made/up"}
    says = {"type": "text", "text": f"answer {text}"}
    runs = {
        "type": "tool_use",
        "id": "t1",
        "name": "Bash",
        "input": {"command": f"echo {text}"},
    }
    reads = {
        "type": "tool_use",
        "id": "t2",
        "name": "Read",
        "input": {"file_path": f"/made/up/{text}.txt"},
    }
    answer = {
        "role": "assistant",
        "id": f"m-{name}",
        "model": "made-up",
        "content": [says, runs, reads],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    lines = [
        {
            **base,
            "type": "user",
            "uuid": f"u-{name}",
            "message": {"role": "user", "content": f"question {text}"},
        },
        {**base, "type": "assistant", "uuid": f"a-{name}", "message": answer},
    ]
    return "".join(json.dumps(line) + "\n" for line in lines)


def rollout(name, text, above=None, fork=None):
    at = {"timestamp": "2026-12-01T10:00:00Z"}
    meta = {**at, "id": name[-36:], "cwd": "/made/up"}
    if above:
        spawn = {"parent_thread_id": above[-36:], "depth": 1}
        meta["source"] = {"subagent": {"thread_spawn": spawn}}
    if fork:
        meta["forked_from_id"] = fork[-36:]
    says = [{"type": "input_text", "text": f"question {text}"}]
    asks = {"type": "message", "role": "user", "content": says}
    lines = [
        {**at, "type": "session_meta", "payload": meta},
        {**at, "type": "response_item", "payload": asks},
    ]
    return "".join(json.dumps(line) + "\n" for line in lines)


def build(tmp_path):
    home = tmp_path / "home"
    project = home / ".claude" / "projects" / "-made-up"
    files = {
        project / f"{OPEN}.jsonl": f"{OPEN} papaya",
        project / f"{CLOSED}.jsonl": SECRET,
        project / CLOSED / "subagents" / f"{BELOW}.jsonl": SECRET,
        project / CLOSED / "subagents" / "workflows" / "wf_x" / f"{DEEP}.jsonl": SECRET,
        project / OPEN / "subagents" / f"{ALONE}.jsonl": SECRET,
        project / OPEN / "subagents" / f"{SISTER}.jsonl": "papaya",
        project / OPEN / "subagents" / "workflows" / RUN / f"{IN_RUN}.jsonl": SECRET,
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript(path.stem, text))
    day = home / ".codex" / "sessions" / "2026" / "12" / "01"
    day.mkdir(parents=True)
    first, below, deeper, fork, other = CODEX
    for name, text in (
        (first, rollout(first, SECRET)),
        (below, rollout(below, SECRET, above=first)),
        (deeper, rollout(deeper, SECRET, above=below)),
        (fork, rollout(fork, SECRET, fork=deeper)),
        (other, rollout(other, "papaya")),
    ):
        (day / f"{name}.jsonl").write_text(text)
    db = tmp_path / "logpile" / "logpile.db"
    sync_sessions(
        shared_dir=db.parent / "shared",
        db_path=db,
        username="trial",
        machine="x",
        home=home,
        limits=SyncLimits.unlimited(),
    )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert {i for (i,) in conn.execute("SELECT session_id FROM sessions")} == (
            HIDDEN | SHOWN
        )
    return db


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """One index for all tests that only read it: building one writes megabytes."""

    return build(tmp_path_factory.mktemp("built"))


@pytest.fixture
def place(built):
    yield built
    Path(f"{built}.hidden").unlink(missing_ok=True)


def close(db):
    lines = "".join(f"{digest(name)}\n" for name in LISTED)
    Path(f"{db}.hidden").write_text(f"# closed\n\n{lines}")


def run(*args):
    return CliRunner().invoke(cli, [str(a) for a in args])


# Stands in every session's first message, so asking for it asks for them all.
ASKED = "question"


def commands(db):
    """Every command that shows sessions, asked for all of them or for a hidden id."""

    at = ("--db", db)
    shared = ("--shared", db.parent / "shared")
    yield ("search", ASKED, "--backend", "local", *at)
    yield ("search", ASKED, "--backend", "local", "--json", *at)
    yield ("search", ASKED, "--raw", "--backend", "local", "--json", *at)
    yield ("publish", "queue", "--visibility", "all", "--json", *at)
    for name in sorted(HIDDEN):
        yield ("show", name, "--backend", "local", *at)
        yield ("show", name[:-4], "--backend", "local", "--json", *at)
        yield ("publish", "review", name, *at)
        yield ("publish", "review", name, "--json", *at)
        yield ("rules", "test", name[:-4], *at)
        yield ("publish", "approve", name, "--force", *at, *shared)


def leaks(text, asked=""):
    return SECRET in text or any(n in text for n in HIDDEN if n not in asked)


def lists_all(command):
    return command[0] == "search" or command[1] == "queue"


def test_every_command_shows_them_without_a_list(place):
    """Otherwise the next test would prove nothing."""

    for command in commands(place):
        result = run(*command)
        assert result.exit_code == 0, command
        if command[1] == "approve":
            assert result.output.startswith("Updated 1 session")
        elif command[1] == "review":  # Names the session, and no more of its text.
            assert command[2] in result.output
        else:
            assert leaks(result.output), command


def test_no_command_shows_a_hidden_session(place):
    close(place)
    for command in commands(place):
        result = run(*command)
        if lists_all(command):
            assert result.exit_code == 0, command
            assert all(name in result.output for name in SHOWN), command
            assert not leaks(result.output), command
        else:
            # Exactly as for an id that doesn't exist.
            assert result.exit_code == 1, command
            other = [
                str(arg).replace(command[1 + (command[0] != "show")], "no-such")
                for arg in command
            ]
            answer = run(*other).output
            asked = str(command[1 + (command[0] != "show")])
            assert result.output.replace(asked, "no-such") == answer, command
    with contextlib.closing(sqlite3.connect(place)) as conn:
        assert conn.execute("SELECT DISTINCT visibility FROM sessions").fetchall() == [
            ("unlisted",)
        ]


def test_the_other_sessions_are_still_shown(place):
    close(place)
    at = ("--backend", "local", "--db", place)
    rows = json.loads(run("search", "papaya", "--json", *at).output)["results"]
    assert {row["session_id"] for row in rows} == SHOWN
    raw = json.loads(run("search", "papaya", "--raw", "--json", *at).output)
    assert {row["session_id"] for row in raw["results"]} == SHOWN
    assert "papaya" in run("show", OPEN, *at).output
    status = json.loads(run("status", "--json", *at).output)
    assert status["sessions"]["count"] == len(SHOWN)
    queue = run("publish", "queue", "--visibility", "all", "--json", "--db", place)
    assert json.loads(queue.output)["total"] == len(SHOWN)
    assert run("publish", "review", OPEN, "--db", place).exit_code == 0


def test_no_page_shows_a_hidden_session(place):
    def pages():
        client = create_app(place, shared_dir=place.parent / "shared").test_client()
        seen = {}
        for rule in client.application.url_map.iter_rules():
            if "GET" not in rule.methods or rule.endpoint == "static":
                continue
            names = [*HIDDEN, *SHOWN] if "session_id" in rule.arguments else [""]
            for name in sorted(names):
                url = str(rule).replace("<session_id>", name)
                url = url.replace("<username>", "trial")
                for query in ("", f"?q={ASKED}"):
                    answer = client.get(url + query)
                    leak = leaks(answer.get_data(as_text=True), name)
                    seen[url + query] = (answer.status_code, leak, name in HIDDEN)
        return seen

    before = pages()
    assert sum(leak for _, leak, _ in before.values()) >= len(HIDDEN)
    assert {code for code, _, _ in before.values()} == {200}
    close(place)
    after = pages()
    assert [url for url, (_, leak, _) in after.items() if leak] == []
    assert after.keys() == before.keys()
    for url, (code, _, hidden) in after.items():
        assert code == (404 if hidden else 200), url


@contextlib.contextmanager
def unopened(paths, monkeypatch):
    watched = {str(path) for path in paths}
    opened = []
    clone = apfs.clonefile

    def audit(event, args):
        if watched and event == "open" and args[0] in watched:
            opened.append(args[0])

    def cloning(src, dst):
        if str(src) in watched:
            opened.append(str(src))
        return clone(src, dst)

    sys.addaudithook(audit)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(apfs, "clonefile", cloning)
            yield
    finally:
        watched.clear()
    assert not opened


def test_hidden_paths_and_descendants_stay_unopened(tmp_path, monkeypatch):
    db = build(tmp_path)
    close(db)
    home = tmp_path / "home"
    late = home / ".claude/projects/-made-up" / CLOSED / "subagents/agent-a6.jsonl"
    late.write_text(transcript("agent-a6", SECRET))
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        pairs = conn.execute(
            "SELECT session_id, source_path, shared_path FROM sessions"
        )
        watched = [p for key, *paths in pairs if key in HIDDEN for p in paths]
        conn.execute("UPDATE sessions SET token_version = 0")
        conn.execute("UPDATE session_search_state SET last_error = 'retry'")
        conn.execute("INSERT INTO native_refresh_queue VALUES (?)", (CODEX[3],))
    # This descendant is known only by ancestry. Its copy needs both backfills.
    next(home.rglob(f"{CODEX[3]}.jsonl")).unlink()
    with unopened([*watched, late], monkeypatch):
        sync_sessions(
            shared_dir=db.parent / "shared",
            db_path=db,
            username="trial",
            machine="x",
            home=home,
            limits=SyncLimits.unlimited(),
        )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert {
            i for (i,) in conn.execute("SELECT session_id FROM sessions")
        } == HIDDEN | SHOWN
        assert conn.execute(
            "SELECT session_id FROM native_refresh_queue"
        ).fetchall() == [(CODEX[3],)]
        assert conn.execute(
            "SELECT last_error FROM session_search_state WHERE session_id = ?",
            (CODEX[3],),
        ).fetchone() == ("retry",)


def test_new_descendants_are_skipped_by_path_or_filtered_by_row(tmp_path, monkeypatch):
    db = build(tmp_path)
    close(db)
    home = tmp_path / "home"
    shared = db.parent / "shared"
    late = home / ".claude/projects/demo" / BELOW / "subagents/agent-late.jsonl"
    late.parent.mkdir(parents=True)
    late.write_text(transcript("agent-late", SECRET))
    day = home / ".codex/sessions"
    child = day / "rollout-late.jsonl"
    child.write_text(rollout(child.stem, SECRET, above=CODEX[1]))
    fork = day / "rollout-later.jsonl"
    fork.write_text(rollout(fork.stem, SECRET, fork=child.stem))
    with unopened([late], monkeypatch):
        sync_sessions(
            shared_dir=shared, db_path=db, username="trial", machine="x", home=home
        )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert {
            r[0] for r in conn.execute("SELECT session_id FROM sessions")
        } == HIDDEN | SHOWN | {child.stem, fork.stem}
        hide(conn, db)
        assert {r[0] for r in conn.execute("SELECT session_id FROM sessions")} == SHOWN
    assert not list(shared.rglob(late.name))
    with unopened([late, child, fork], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)


def test_listed_codex_stem_links_the_whole_family_without_reading_it(
    tmp_path, monkeypatch
):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    day = home / ".codex/sessions"
    day.mkdir(parents=True)
    parent, child, grandchild = [day / f"{name}.jsonl" for name in CODEX[:3]]
    parent.write_text(rollout(parent.stem, SECRET))
    child.write_text(rollout(child.stem, SECRET, fork=parent.stem))
    grandchild.write_text(rollout(grandchild.stem, SECRET, above=child.stem))
    listing = Path(f"{db}.hidden")
    listing.write_text(digest(parent.stem))
    with unopened([parent], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)
        with get_db(db) as conn:
            assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 3
            hide(conn, db)
            assert not conn.execute("SELECT session_id FROM sessions").fetchall()
        with unopened([child, grandchild, *shared.rglob("*.jsonl")], monkeypatch):
            assert tuple(sync_sessions(shared, db, "trial", "x", home)) == (0, 0, 3)
        with get_db(db) as conn:
            backfill_search_index(conn, shared_dir=shared)
            assert (
                reconcile_session_storage(
                    conn, shared_dir=shared, session_id=parent.stem
                )
                == 0
            )
        allow, exclude, policy = [
            tmp_path / name for name in ("allow", "exclude", "policy")
        ]
        allow.write_text("/made/up")
        exclude.write_text("prefix /elsewhere")
        policy.write_text(
            json.dumps({"allow": [str(allow)], "exclude": [str(exclude)]})
        )
        for args in (
            ("rules", "apply", "--shared", shared),
            ("reclone-shared", "--shared", shared),
            ("stats",),
            ("status", "--backend", "local"),
            ("archive", "plan", "--policy", policy),
        ):
            result = run(*args, "--db", db)
            assert result.exit_code == 0, (args, result.output, result.exception)
        assert "0 archive objects" in result.output
        with get_db(db) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (parent.stem,)
            ).fetchone()
            assert (
                row["username"],
                row["source"],
                row["source_path"],
                row["thread_id"],
            ) == ("trial", "codex", str(parent), parent.stem[-36:])
            assert (row["visibility"], row["is_private"], row["shared_path"]) == (
                "private",
                1,
                "",
            )
            assert (
                row["file_hash"]
                is row["first_user_message"]
                is row["synced_at"]
                is None
            )
            for table in (
                "session_search_documents",
                "session_search_state",
                "message_claims",
                "native_refresh_queue",
            ):
                assert not conn.execute(
                    f"SELECT 1 FROM {table} WHERE session_id = ?", (parent.stem,)
                ).fetchone()
    assert {p.stem for p in shared.rglob("*.jsonl")} == {child.stem, grandchild.stem}
    listing.unlink()
    assert sync_sessions(shared, db, "trial", "x", home).new == 1
    with get_db(db) as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (parent.stem,)
        ).fetchone()
        assert row["visibility"] == "unlisted"
        assert Path(row["shared_path"]).read_bytes() == parent.read_bytes()
        assert SECRET in row["first_user_message"]


def test_listed_codex_rows_follow_moves_users_and_the_list(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    live, archive = home / ".codex/sessions", home / ".codex/archived_sessions"
    live.mkdir(parents=True)
    archive.mkdir()
    parent, child = [live / f"{name}.jsonl" for name in CODEX[:2]]
    marked = live / f"{CODEX[4]}.jsonl"
    parent.write_text(rollout(parent.stem, "parent"))
    child.write_text(rollout(child.stem, SECRET, fork=parent.stem))
    listing = Path(f"{db}.hidden")

    def shown():
        with get_db(db) as conn:
            hide(conn, db)
            return {row[0] for row in conn.execute("SELECT session_id FROM sessions")}

    sync_sessions(shared, db, "trial", "x", home)
    assert shown() == {parent.stem, child.stem}

    # The listed name is that of the folder the parent moves to.
    listing.write_text(digest(archive.name))
    moved = parent.rename(archive / parent.name)
    with unopened([moved], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)
        assert shown() == set()

    # Another user name, a new fork and a parent that was never read.
    fork = live / f"{CODEX[2]}.jsonl"
    listing.write_text(digest(parent.stem) + "\n" + digest(marked.stem))
    marked.write_text(rollout(marked.stem, "logpile:private " + SECRET))
    fork.write_text(rollout(fork.stem, SECRET, fork=parent.stem))
    with unopened([moved, marked], monkeypatch):
        sync_sessions(shared, db, "another", "x", home)
        assert shown() == set()
        # A listed file that is gone still hides what came from it.
        marked.rename(tmp_path / "away")
        sync_sessions(shared, db, "another", "x", home)
        with get_db(db) as conn:
            ids = {row[0] for row in conn.execute("SELECT session_id FROM sessions")}
        assert marked.stem in ids

    # Off the list, a session that a sync wouldn't take leaves no row behind.
    (tmp_path / "away").rename(marked)
    listing.unlink()
    sync_sessions(shared, db, "another", "x", home)
    assert shown() == {parent.stem, child.stem, fork.stem}


def test_private_need_not_wait_for_the_scan_beside_a_list(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    day = home / ".codex/sessions"
    day.mkdir(parents=True)
    parent, other = [day / f"{name}.jsonl" for name in (CODEX[0], CODEX[4])]
    for path in (parent, other):
        path.write_text(rollout(path.stem, "text"))
    sync_sessions(shared, db, "trial", "x", home)
    Path(f"{db}.hidden").write_text(digest(parent.stem))
    find = sync.hidden.hidden_sessions

    def meanwhile(conn, listed):
        assert not conn.in_transaction
        with get_db(db) as second, pytest.warns(RuntimeWarning, match="again"):
            set_session_visibility(second, other.stem, "private", shared_dir=shared)
        return find(conn, listed)

    monkeypatch.setattr(sync.hidden, "hidden_sessions", meanwhile)
    sync_sessions(shared, db, "trial", "x", home)
    with get_db(db) as conn:
        query = "SELECT visibility FROM sessions WHERE session_id = ?"
        assert conn.execute(query, (other.stem,)).fetchone()[0] == "private"


def test_fork_indexed_before_listed_parent_is_filtered_as_soon_as_it_arrives(
    tmp_path, monkeypatch
):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    day = home / ".codex/sessions"
    day.mkdir(parents=True)
    parent, child = [day / f"{name}.jsonl" for name in CODEX[:2]]
    child.write_text(rollout(child.stem, SECRET, fork=parent.stem))
    sync_sessions(shared, db, "trial", "x", home)
    Path(f"{db}.hidden").write_text(digest(parent.stem))
    parent.write_text(rollout(parent.stem, SECRET))
    child.write_text(child.read_text() + "\n")
    with unopened([parent, child, *shared.rglob("*.jsonl")], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)
        with get_db(db) as conn:
            hide(conn, db)
            assert not conn.execute("SELECT session_id FROM sessions").fetchall()
            assert conn.execute(
                "SELECT 1 FROM session_search_documents WHERE session_id = ?",
                (child.stem,),
            ).fetchone()


def test_new_codex_forks_before_hidden_parents_survive_interruption(
    tmp_path, monkeypatch
):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    day = home / ".codex/sessions"
    root, child, deeper, fork, orphan = CODEX
    day.mkdir(parents=True)
    (day / f"{root}.jsonl").write_text(rollout(root, SECRET))

    def sync():
        return sync_sessions(shared, db, "trial", "x", home)

    sync()
    Path(f"{db}.hidden").write_text(digest(root))
    for folder, name, above in (
        ("a", fork, deeper),
        ("b", deeper, child),
        ("c", orphan, "unknown"),
        ("z", child, root),
    ):
        path = day / folder / f"{name}.jsonl"
        path.parent.mkdir()
        path.write_text(rollout(name, SECRET, fork=above))

    from logpile import sync as module

    # Stop after the first three files, before their ancestry is settled.
    with monkeypatch.context() as patch:
        original = module._parse_for_sync

        def stop_after_orphan(*args):
            parsed = original(*args)
            if args[1].stem == orphan:
                module._CONTROL.get().signal_name = "SIGTERM"
            return parsed

        patch.setattr(module, "_parse_for_sync", stop_after_orphan)
        assert sync().new == 3
    assert sync().new == 1
    sync()
    with contextlib.closing(sqlite3.connect(db)) as conn:
        hide(conn, db)
        assert conn.execute("SELECT session_id FROM sessions").fetchall() == [(orphan,)]
    assert {p.stem for p in shared.rglob("*.jsonl")} == set(CODEX)


def test_closed_destination_and_link_target_stay_unopened(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    project = home / ".claude/projects/-made-up"
    project.mkdir(parents=True)
    source = project / "fresh.jsonl"
    source.write_text(transcript("fresh", "first"))
    target = project / "closed.jsonl"
    target.write_text(transcript("closed", SECRET))
    alias = project / "alias.jsonl"
    alias.symlink_to(target)
    from logpile.sync import project_from_claude_path

    stored = (
        shared / "trial/claudecode" / project_from_claude_path(source) / source.name
    )
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"previous")
    rules = tmp_path / "rules.py"
    closed = {str(stored), str(target)}
    rules.write_text(f"def closed(paths):\n    return set(paths) & {closed!r}\n")
    (home / ".logpile-rules").write_text(str(rules))
    with unopened([target, alias, stored], monkeypatch):
        sync_sessions(
            shared_dir=shared, db_path=db, username="trial", machine="x", home=home
        )
    assert stored.read_bytes() == b"previous"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert not conn.execute("SELECT session_id FROM sessions").fetchall()


def test_hidden_storage_folder_keeps_destination_unopened(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "vault", tmp_path / "test.db"
    source = home / ".claude/projects/demo/fresh.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(transcript("fresh", "first"))
    copy = shared / "trial/claudecode/demo/fresh.jsonl"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"previous")
    Path(f"{db}.hidden").write_text(digest(shared.name))
    with unopened([copy], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)
    assert copy.read_bytes() == b"previous"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert not conn.execute("SELECT 1 FROM sessions").fetchone()


@pytest.mark.parametrize("filtering", ["rules", "hidden"])
def test_neither_backfill_follows_stored_links(tmp_path, monkeypatch, filtering):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    project = home / ".claude/projects/demo"
    project.mkdir(parents=True)
    for key in ("token", "search"):
        (project / f"{key}.jsonl").write_text(transcript(key, "first"))
    sync_sessions(shared, db, "trial", "x", home)
    target = tmp_path / "closed.jsonl"
    target.write_text(transcript("closed", SECRET))
    if filtering == "rules":
        rules = tmp_path / "rules.py"
        rules.write_text(
            f"def closed(paths):\n    return set(paths) & {{{str(target)!r}}}\n"
        )
        (home / ".logpile-rules").write_text(str(rules))
    else:
        Path(f"{db}.hidden").write_text(digest(target.stem))
    copies = list(shared.rglob("*.jsonl"))
    assert len(copies) == 2
    for copy in copies:
        (project / copy.name).unlink()
        copy.unlink()
        copy.symlink_to(target)
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE sessions SET token_version = 0 WHERE session_id = 'token'")
        conn.execute(
            "UPDATE session_search_state SET last_error = 'retry' WHERE session_id = 'search'"
        )
    with unopened([target, *copies], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)


def test_hidden_agent_alias_is_only_its_exact_path(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"

    def agent(key):
        path = home / ".claude/projects" / key / "root/subagents/name.jsonl"
        path.parent.mkdir(parents=True)
        record = json.loads(transcript("root", key).splitlines()[0])
        path.write_text(json.dumps({**record, "agentId": key}) + "\n")
        return path

    closed = agent("first")
    sync_sessions(shared, db, "trial", "x", home)
    Path(f"{db}.hidden").write_text(digest("agent-first"))
    agent("second")
    with unopened([closed], monkeypatch):
        sync_sessions(shared, db, "trial", "x", home)
        sync_sessions(shared, db, "trial", "x", home)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        hide(conn, db)
        assert conn.execute("SELECT session_id FROM sessions").fetchall() == [
            ("agent-second",)
        ]


def test_agent_path_obeys_rules_on_its_stored_copy(tmp_path, monkeypatch):
    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    source = home / ".claude/projects/demo/root/subagents/review.jsonl"
    source.parent.mkdir(parents=True)
    record = json.loads(transcript("root", "first").splitlines()[0])
    source.write_text(json.dumps({**record, "agentId": "a"}) + "\n")
    sync_sessions(
        shared_dir=shared, db_path=db, username="trial", machine="x", home=home
    )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        key, copy = conn.execute(
            "SELECT session_id, shared_path FROM sessions"
        ).fetchone()
    assert key == "agent-a"
    rules = tmp_path / "rules.py"
    rules.write_text(f"def closed(paths):\n    return set(paths) & {{{copy!r}}}\n")
    (home / ".logpile-rules").write_text(str(rules))
    source.write_text(source.read_text() * 2)
    with unopened([source, copy], monkeypatch):
        sync_sessions(
            shared_dir=shared, db_path=db, username="trial", machine="x", home=home
        )


def test_unreadable_list_stops_sync_before_any_transcript(tmp_path, monkeypatch):
    home = tmp_path / "home"
    path = home / ".claude/projects/demo/trial.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(transcript("trial", "question"))
    db = tmp_path / "trial.db"
    Path(f"{db}.hidden").mkdir()
    with unopened([path], monkeypatch), pytest.raises(HiddenListError):
        sync_sessions(
            shared_dir=tmp_path / "shared",
            db_path=db,
            username="trial",
            machine="x",
            home=home,
            limits=SyncLimits.unlimited(),
        )
    assert not db.exists()
    assert not Path(f"{db}.sync.lock").exists()


def test_local_rules_precede_even_permission_repairs(tmp_path, monkeypatch):
    from logpile.db import get_db, set_session_visibility

    home, shared, db = tmp_path / "home", tmp_path / "shared", tmp_path / "test.db"
    path = home / ".claude/projects/demo/trial.jsonl"
    other = home / ".codex/sessions" / f"{CODEX[0]}.jsonl"
    path.parent.mkdir(parents=True)
    other.parent.mkdir(parents=True)
    path.write_text(transcript("trial", "question"))
    other.write_text(rollout(CODEX[0], "question"))

    def sync():
        sync_sessions(
            shared_dir=shared,
            db_path=db,
            username="trial",
            machine="x",
            home=home,
            limits=SyncLimits.unlimited(),
        )

    sync()
    with get_db(db) as conn:
        set_session_visibility(conn, "trial", "private", shared_dir=shared)
        copies = [p for (p,) in conn.execute("SELECT shared_path FROM sessions")]
    assert len(copies) == 2
    rules = tmp_path / "rules.py"
    rules.write_text(f"def closed(paths):\n    return set(paths) & {set(copies)!r}\n")
    (home / ".logpile-rules").write_text(str(rules))
    for copy in copies:
        Path(copy).chmod(0o644)
    with unopened([path, other, *copies], monkeypatch):
        sync()
    assert all(Path(p).stat().st_mode & 0o777 == 0o644 for p in copies)


def test_nothing_is_deleted_and_a_sync_goes_on(tmp_path):
    place = build(tmp_path)
    close(place)
    home = place.parent.parent / "home"
    late = home / ".claude/projects/-made-up" / CLOSED / "subagents/agent-a6.jsonl"
    late.write_text(transcript("agent-a6", SECRET))
    sync_sessions(
        shared_dir=place.parent / "shared",
        db_path=place,
        username="trial",
        machine="x",
        home=home,
        limits=SyncLimits.unlimited(),
    )
    with contextlib.closing(sqlite3.connect(place)) as conn:
        kept = {i for (i,) in conn.execute("SELECT session_id FROM sessions")}
        text = conn.execute(
            "SELECT transcript_text FROM session_search_documents "
            "WHERE session_id = 'agent-a6' AND field_label = 'transcript_user'"
        ).fetchall()
    assert kept == HIDDEN | SHOWN  # The new one below a hidden session stays shut.
    assert text == []
    found = run("search", SECRET, "--json", "--backend", "local", "--db", place)
    assert json.loads(found.output)["results"] == []


@pytest.mark.parametrize(
    "bad", ["not a hash\n", f"{digest('x')} more\n", "\xff", "", "# empty\n", None]
)
def test_a_broken_list_shows_nothing_and_says_why(place, bad):
    path = Path(f"{place}.hidden")
    if bad is None:
        path.symlink_to("gone")
    else:
        path.write_bytes(bad.encode("latin-1"))
    with pytest.raises(HiddenListError):
        read_list(place)
    for command in commands(place):
        result = run(*command)
        assert result.exit_code == 1, command
        assert result.output.startswith("Error: Nothing is shown, because the list")
        assert str(path) in result.output
        assert SECRET not in result.output.replace(str(command[1]), "")
    client = create_app(place, shared_dir=place.parent / "shared").test_client()
    page = client.get(f"/sessions/{OPEN}")
    assert (page.status_code, page.text[:18]) == (500, "Nothing is shown, ")


def test_the_list_may_look_as_shasum_prints_it(place):
    Path(f"{place}.hidden").write_text(f"{digest('x').upper()}  -\r\n")
    assert read_list(place) == {digest("x")}


def test_the_list_is_found_beside_a_link_and_beside_the_real_file(place, tmp_path):
    close(place)
    link = tmp_path / "elsewhere.db"
    link.symlink_to(place)
    assert read_list(link) == {digest(name) for name in LISTED}
    Path(f"{link}.hidden").write_text(f"{digest('x')}\n")
    assert read_list(link) == {digest(name) for name in (*LISTED, "x")}


@pytest.mark.parametrize("link", ["parent_session_id", "thread_id"])
def test_each_link_to_the_session_above_is_enough(tmp_path, link):
    """Usually the index has both, but a sync can stop before it has set them."""

    db = tmp_path / "made-up.db"
    init_db(db)
    rows = [(CODEX[0], "t1", None, None), ("kid", "t2", None, None)]
    rows += [("agent-kid", None, None, "kid"), ("other", "t4", None, None)]
    if link == "parent_session_id":
        rows[1] = ("kid", "t2", CODEX[0], None)
    else:
        rows[1] = ("kid", "t2", None, "t1")
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO sessions (session_id, thread_id, parent_session_id, "
            "parent_thread_id, source, username, source_path, shared_path) "
            "VALUES (?, ?, ?, ?, 'codex', 'trial', '/h/x.jsonl', '')",
            rows,
        )
    close(db)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        hide(conn, db)
        for view in ("sessions", "session_catalog"):
            shown = conn.execute(f"SELECT session_id FROM {view}").fetchall()
            assert shown == [("other",)]


def test_the_page_gets_the_database_by_the_name_it_was_given(
    place, tmp_path, monkeypatch
):
    """Otherwise a list beside a link would hide sessions in searches only."""

    seen = []

    def start(command, **options):
        if "build" in command or "start" in command:
            seen.append(options["env"]["LOGPILE_DB_PATH"])
        if "start" in command:
            raise SystemExit(0)

    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr("subprocess.run", start)
    monkeypatch.setattr("subprocess.Popen", start)
    link = tmp_path / "link.db"
    link.symlink_to(place)
    close(link)
    assert run("serve", "--db", link).exit_code == 0
    assert seen == [str(link)] * 2
    Path(f"{link}.hidden").write_text("not a hash\n")
    assert "Nothing is shown, because the list" in run("serve", "--db", link).output
    assert len(seen) == 2


def test_an_older_index_shows_nothing_beside_a_list(tmp_path):
    db = tmp_path / "old.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE sessions (session_id TEXT, source_path TEXT)")
    close(db)
    result = run("status", "--backend", "local", "--db", db)
    assert result.exit_code == 1
    assert "too old for its list" in result.output


def test_a_connection_that_shows_sessions_cannot_change_them(place):
    close(place)
    with contextlib.closing(sqlite3.connect(place)) as conn:
        hide(conn, place)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE sessions SET project = 'x'")


MATCHED = {
    (CLOSED,): 1,
    (CLOSED.upper(),): 1,
    (f"/h/.claude/projects/p/{CLOSED}.jsonl",): 1,
    (f"/h/{CLOSED}/subagents/x.jsonl",): 1,
    (f"rollout-2026-12-01T10-00-00-{CLOSED}",): 1,
    (None, None, CLOSED): 1,
    (f"/h/{RUN}/journal.jsonl",): 1,
    (f"/h/{ALONE}.jsonl",): 1,
    (CODEX[0],): 1,
    (f"/h/{CODEX[0]}.jsonl",): 1,
    (f"/h/x{RUN}/a.jsonl",): 0,
    (f"/h/{RUN}.other/a.jsonl",): 0,
    (f"/h/{ALONE}.other.jsonl",): 0,
    (CODEX[4],): 0,
    (f"{CLOSED[:-1]}3",): 0,
    (OPEN, None, "", f"/h/{OPEN}.jsonl"): 0,
    ("/h/ünï/a b.jsonl",): 0,
}
CASES, WANTED = list(MATCHED), list(MATCHED.values())


def test_names_are_matched_whole():
    is_hidden = matcher(frozenset(digest(name) for name in LISTED))
    assert [is_hidden(*case) for case in CASES] == WANTED


def test_a_copy_of_the_database_takes_the_list_along(place, tmp_path):
    close(place)
    copy = tmp_path / "new" / "copy.db"
    assert run("db-backup", copy, "--db", place).exit_code == 0
    assert read_list(copy) == {digest(name) for name in LISTED}
    assert Path(f"{copy}.hidden").stat().st_mode & 0o777 == 0o600
    found = run("search", SECRET, "--json", "--backend", "local", "--db", copy)
    assert json.loads(found.output)["results"] == []
    assert [path.name for path in copy.parent.iterdir() if ".tmp" in path.name] == []


def test_no_copy_is_made_with_a_broken_list(place, tmp_path):
    Path(f"{place}.hidden").write_text("not a hash\n")
    assert run("db-backup", tmp_path / "copy.db", "--db", place).exit_code != 0
    assert list(tmp_path.iterdir()) == []


def test_a_copy_onto_itself_leaves_the_list_alone(place):
    close(place)
    before = Path(f"{place}.hidden").read_text()
    assert run("db-backup", place, "--db", place).exit_code != 0
    assert Path(f"{place}.hidden").read_text() == before


def test_uploads_and_cloud_searches_do_not_run_beside_a_list(
    place, tmp_path, monkeypatch
):
    class Cloud:
        def __init__(self, url):
            pass

        def search(self, query, limit):
            return [{"session_id": BELOW, "excerpt": SECRET}]

        def session_chunks(self, session_id, limit):
            return [{"session_id": BELOW, "content": SECRET}]

    monkeypatch.setattr("logpile.backup.SupabaseArchive", Cloud)
    monkeypatch.setattr("logpile.cli.DEFAULT_DB", place)
    home, url = place.parent.parent / "home", ("--db-url", "made-up")
    at = ("--home", home, "--db", place, "--shared", place.parent / "shared")
    commands = [
        ("search", "x", "--raw", "--backend", "cloud", "--db", place, *url),
        ("show", BELOW, "--backend", "cloud", "--db", place, *url),
        ("backup", "search", "x", *url),
        ("backup", "plan", *at),
        ("backup", "push", "--dry-run", *at),
    ]
    assert [run(*command).exit_code for command in commands] == [0] * 5
    close(place)
    elsewhere = tmp_path / "other.db"
    commands += [
        ("sync", "--backend", "cloud", "--db", place, *url),
        ("sync", "--backend", "cloud", "--db", elsewhere, *url),
        ("backup", "plan", "--db", elsewhere),
        ("search", "x", "--raw", "--backend", "cloud", "--db", elsewhere, *url),
        ("show", BELOW, "--backend", "cloud", "--db", elsewhere, *url),
        ("backup", "push", "--db", elsewhere, *url),
    ]
    for command in commands:
        result = run(*command)
        assert result.exit_code == 1, command
        assert result.output.startswith("Error: This doesn't run while there is a list")
    with pytest.raises(HiddenListError):
        list(discover_raw_paths(home, db_path=place))


# Runs the page's own queries on Node's SQLite, since better-sqlite3 isn't here.
PAGE = """
import { registerHooks } from "node:module";
const shim = `import { DatabaseSync } from "node:sqlite";
export default class extends DatabaseSync {
  constructor(path) { super(path, { readOnly: true }); }
  pragma() {}
}`;
registerHooks({
  resolve(name, context, next) {
    if (name === "better-sqlite3")
      return { url: "data:text/javascript," + encodeURIComponent(shim), shortCircuit: true };
    return next(/^\\.\\/[\\w-]+$/.test(name) ? name + ".ts" : name, context);
  },
});
const { lib, ids, secret, cases, hashes, lists } = JSON.parse(process.env.ASKED);
const { hiddenMatcher, readHiddenList } = await import(lib + "/hidden.ts");
if (lists) {
  const read = (path) => {
    try { return [...readHiddenList(path)].sort(); } catch { return "refused"; }
  };
  console.log(JSON.stringify(lists.map(read)));
  process.exit();
}
const page = await import(lib + "/db.ts");
const hidden = hiddenMatcher(new Set(hashes));
try { page.getDashboardStats(); } catch { page.getDashboardStats(); }
const asked = [[], ["trial"], [{}], [{ q: secret, query: secret, limit: 50 }]];
const answers = {};
let failed = 0;
for (const [name, ask] of Object.entries(page)) {
  if (!name.startsWith("get") || name === "getDb") continue;
  for (const args of [...asked, ...ids.map((id) => [id])]) {
    try {
      (answers[name] ??= []).push(ask(...args));
    } catch (error) {
      if (/hidden|no such/.test(error.message)) throw error;
      failed += 1; // This function takes other arguments.
    }
  }
}
console.log(JSON.stringify({
  cases: cases.map((c) => hidden(...c)), answers, failed,
  asked: Object.fromEntries(Object.entries(answers).map(([k, v]) => [k, v.length])),
}));
"""


def ask_page(place, **asked):
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    lib = Path(__file__).parent.parent / "web" / "src" / "lib"
    asked = json.dumps({"lib": lib.as_uri(), **asked})
    result = subprocess.run(
        [node, "--experimental-strip-types", "--input-type=module", "-e", PAGE],
        env={**os.environ, "ASKED": asked, "LOGPILE_DB_PATH": str(place)},
        capture_output=True,
        text=True,
        check=False,
    )
    if any(w in result.stderr for w in ("bad option", "registerHooks", "node:sqlite")):
        pytest.skip("this Node is too old")
    return result


def test_the_web_page_reads_every_list_as_the_commands_do(tmp_path):
    one, two = digest("one"), digest("two")
    contents = [
        f"{one}\n{two}\n",
        f"# note\r{one}\r\n  {two.upper()}  -\n\n",
        f"{one}\n{two[:40]}",
        f"{one} {two}\n",
        "",
        "# note\n",
    ]
    places = []
    for number, content in enumerate(contents):
        places.append(tmp_path / f"{number}.db")
        Path(f"{places[-1]}.hidden").write_bytes(content.encode())
    none, dangling, link = (tmp_path / f"{n}.db" for n in ("none", "gone", "link"))
    Path(f"{dangling}.hidden").symlink_to("nowhere")
    link.symlink_to(places[0])
    places += [none, dangling, link]
    for place in places:
        place.touch()

    def read(place):
        try:
            return sorted(read_list(place))
        except HiddenListError:
            return "refused"

    both = sorted([one, two])
    wanted = [both, both, *["refused"] * 4, [], "refused", both]
    assert [read(place) for place in places] == wanted
    result = ask_page(tmp_path, lists=[str(place) for place in places])
    assert json.loads(result.stdout) == wanted, result.stderr


def test_the_web_page_hides_the_same_sessions(place):
    def ask():
        return ask_page(
            place,
            ids=sorted(HIDDEN),
            secret=SECRET,
            cases=CASES,
            hashes=[digest(name) for name in LISTED],
        )

    def leaking(result):
        assert result.returncode == 0, result.stderr
        answers = json.loads(result.stdout)["answers"]
        return {name for name, answer in answers.items() if leaks(json.dumps(answer))}

    open_page = ask()
    # Sessions, tool calls, commands and the publish queue: without a list all leak.
    assert len(leaking(open_page)) >= 6, open_page.stdout
    close(place)
    closed_page = ask()
    assert leaking(closed_page) == set()
    assert json.loads(closed_page.stdout)["cases"] == WANTED
    assert OPEN in closed_page.stdout
    for part in ("failed", "asked"):  # The same functions answered both times.
        assert (
            json.loads(closed_page.stdout)[part] == json.loads(open_page.stdout)[part]
        )
    Path(f"{place}.hidden").write_text("not a hash\n")
    assert ask().returncode != 0
