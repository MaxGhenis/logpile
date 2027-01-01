"""An upload asks this machine's own rules about every file of a session."""

import contextlib
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest
from test_archive import OLD_NS, World

from logpile import archive
from logpile import archive_policy as policy

RULES = """
def closed(paths):
    return [path for path in paths if "shut" in path]
"""
MARKER = "# logpile:private"
# What a session's folder can hold beside its own transcript.
FILES = (
    "subagents/agent-{}.jsonl",
    "subagents/workflows/wf_{}/journal.jsonl",
    "subagents/workflows/wf_1/agent-{}.jsonl",
    "tool-results/{}.txt",
)
UP = archive.UPLOADED


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = World(tmp_path, monkeypatch)
    yield made
    made.catalog.close()


def use_rules(world, text=RULES) -> None:
    (world.home / "rules.py").write_text(text)
    (world.home / ".logpile-rules").write_text(str(world.home / "rules.py"))


def hide(world, *names) -> None:
    hashes = [hashlib.sha256(name.encode()).hexdigest() for name in names]
    Path(f"{world.db}.hidden").write_text("".join(f"{h}\n" for h in hashes))


def user(world, text="hello", **over) -> dict:
    message = {"role": "user", "content": text}
    return {"type": "user", "cwd": str(world.repo), "message": message, **over}


def add(world, kind=None, name="a", text="hello", indexed=False, **over):
    """A session, with a file of this kind and name in its folder."""
    _, main = world.add(records=[user(world)])
    if kind is None:
        return main
    path = main.with_suffix("") / kind.format(name)
    if indexed:
        world.add(session_id=path.stem, path=path, records=[user(world, text, **over)])
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    record = user(world, text, **over)
    if path.name == "journal.jsonl":
        del record["cwd"]  # A workflow's journal names no folder.
    path.write_text(text if path.suffix == ".txt" else json.dumps(record) + "\n")
    os.utime(path, ns=(OLD_NS, OLD_NS))
    return path


@pytest.fixture
def opened(monkeypatch):
    paths, real = set(), os.open

    def spy(path, *args, **kwargs):
        paths.add(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    return paths


@pytest.mark.parametrize("way", ["rules", "hidden"])
@pytest.mark.parametrize("kind", FILES)
def test_one_closed_file_keeps_the_whole_session_here(world, opened, kind, way):
    use_rules(world, RULES if way == "rules" else "def closed(paths): return []")
    if way == "hidden":
        names = {"wf_shut"} if "wf_{}" in kind else {"agent-shut", "shut"}
        hide(world, *names)
    add(world, kind)
    closed = add(world, kind, "shut")
    assert world.push().counts == {UP: 1, archive.KEPT_HERE: 1}
    assert str(closed) not in opened


@pytest.mark.parametrize("way", ["rules", "hidden"])
def test_what_the_index_knows_is_left_out_of_the_plan(world, opened, way):
    use_rules(world, RULES if way == "rules" else "def closed(paths): return []")
    if way == "hidden":
        hide(world, "agent-shut")
    add(world)
    closed = add(world, FILES[0], "shut", indexed=True)
    chosen = world.choose()
    assert len(chosen.allowed) == 1
    assert (chosen.counts["allow_sessions"], chosen.counts["kept_sessions"]) == (1, 2)
    assert world.push().counts == {UP: 1}
    assert str(closed) not in opened


def test_a_session_and_its_forks_stay_together(world):
    use_rules(world)
    first, _ = world.add(thread_id="t", worktree_root=str(world.repo / "shut"))
    world.add(parent_session_id=first)
    world.add(parent_thread_id="t")
    add(world)
    # Nothing says that they are excluded, so a text may name them.
    world.add(records=[user(world, f"see {first}")])
    chosen = world.choose()
    assert (chosen.counts["allow_sessions"], chosen.counts["kept_sessions"]) == (2, 3)
    assert not chosen.excluded_ids
    assert world.push().counts == {UP: 2}


def test_a_closed_folder_that_only_a_file_names_keeps_the_session_here(world):
    (world.repo / "shut").mkdir()
    use_rules(world)
    add(world)
    add(world, FILES[0], cwd=str(world.repo / "shut"))
    assert world.push().counts == {UP: 1, archive.KEPT_HERE: 1}


def test_rules_are_asked_anew_for_each_session(world, monkeypatch):
    use_rules(world, "def closed(paths): return []")
    add(world, FILES[3], "shut")
    chosen = world.choose()
    assert len(chosen.allowed) == 1
    monkeypatch.setattr(world, "choose", lambda: chosen)
    use_rules(world)
    assert world.push().counts == {archive.KEPT_HERE: 1}


@pytest.mark.parametrize("moment", ["before", "during"])
@pytest.mark.parametrize("trouble", ["rules", "setting", "list", "index"])
def test_any_doubt_about_the_rules_stops_the_upload(
    world, monkeypatch, trouble, moment
):
    use_rules(world)
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        conn.execute("INSERT INTO logpile_meta VALUES ('local_rules_in_use', '1')")
    add(world)
    add(world)

    def break_it():
        if trouble == "rules":
            use_rules(world, "def closed(paths): raise ValueError(paths)")
        elif trouble == "setting":
            (world.home / ".logpile-rules").unlink()
        elif trouble == "list":
            Path(f"{world.db}.hidden").write_text("not a hash\n")
        else:
            world.db.write_bytes(b"not an index" * 1000)

    if moment == "during":
        chosen = world.choose()
        monkeypatch.setattr(world, "choose", lambda: chosen)
    break_it()
    with pytest.raises((policy.PolicyError, sqlite3.Error)) as stop:
        world.push()
    assert str(world.home) not in str(stop.value).replace(str(world.db), "")
    assert not world.session_objects()


@pytest.mark.parametrize("kind", [None, *FILES])
def test_a_marker_in_any_file_keeps_the_session_here(world, kind):
    add(world, kind)
    if kind:
        add(world, kind, "b", MARKER)
    else:
        world.add(records=[user(world, MARKER)])
    assert world.push().counts == {UP: 1, "left out for a privacy marker": 1}


def test_released_sessions_with_a_marker_are_counted_by_themselves(world):
    world.add(records=[user(world, MARKER)], visibility_source="manual")
    world.add(records=[user(world, MARKER)], visibility_source="default")
    world.add(records=[user(world)], visibility_source="manual")
    assert world.push().counts == {
        UP: 1,
        archive.RELEASED: 1,
        "left out for a privacy marker": 1,
    }
