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
    if path.name == "journal.jsonl":  # It holds results, and names no folder.
        record = {"type": "result", "result": text}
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


TROUBLES = ("rules", "setting", "list", "list gone", "index")


def break_it(world, trouble) -> None:
    if trouble == "rules":
        use_rules(world, "def closed(paths): raise ValueError(paths)")
    elif trouble == "setting":
        (world.home / ".logpile-rules").unlink()
    elif trouble == "list":
        Path(f"{world.db}.hidden").write_text("not a hash\n")
    elif trouble == "list gone":
        Path(f"{world.db}.hidden").unlink()
    else:
        world.db.write_bytes(b"not an index" * 1000)


@pytest.mark.parametrize("trouble", ["rules", "list", "index"])
def test_any_doubt_about_the_rules_sends_nothing(world, trouble):
    use_rules(world)
    add(world)
    break_it(world, trouble)
    with pytest.raises((policy.PolicyError, sqlite3.Error)) as stop:
        world.push()
    assert str(world.home) not in str(stop.value).replace(str(world.db), "")
    assert not world.session_objects()


def after_the_first(world, monkeypatch, change) -> None:
    """Make this change once a push has sent its first session."""
    real, sent = archive.upload_session, []

    def upload(*args):
        outcome = real(*args)
        if outcome == UP and not sent:
            sent.append(change())
        return outcome

    monkeypatch.setattr(archive, "upload_session", upload)


@pytest.mark.parametrize("trouble", TROUBLES)
def test_doubt_in_the_middle_of_a_push_stops_it(world, monkeypatch, trouble):
    """No sync has noted that there are rules, so only the push itself knows."""
    use_rules(world)
    hide(world, "nobody")
    for _ in range(3):
        add(world)
    with monkeypatch.context() as patch:
        after_the_first(world, patch, lambda: break_it(world, trouble))
        broken = world.db.read_bytes()
        with pytest.raises(policy.PolicyError):
            world.push()
    assert len(world.session_objects()) == 1
    if trouble == "index":
        world.db.write_bytes(broken)
    use_rules(world)
    hide(world, "nobody")
    assert world.push().counts == {UP: 2, "already archived": 1}


def update(world, session_id, **columns) -> None:
    with contextlib.closing(sqlite3.connect(world.db)) as conn, conn:
        for name, value in columns.items():
            conn.execute(
                f"UPDATE sessions SET {name} = ? WHERE session_id = ?",
                (value, session_id),
            )


@pytest.mark.parametrize(
    "change", ["parent", "folder of a copy", "rules", "worktree", "private"]
)
def test_a_change_in_the_middle_of_a_push_counts(world, monkeypatch, change):
    use_rules(world)
    # The same number of sessions may go in each case: this one, and then none.
    parent, _ = world.add(thread_id="t", source="codex")
    fork, path = world.add(parent_thread_id="t", source="codex", session_id="fork")
    copy = world.home / "copy.jsonl"
    flow = world.add(path=path.parent / "wf_1" / "lone.jsonl", shared_path=str(copy))
    flow[1].rename(copy)
    tool = add(world, FILES[3], "answer")
    everyone = [u.main.session_id for u in world.choose().allowed]
    assert len(everyone) == 4
    target = {
        "parent": {parent, fork},
        "folder of a copy": {flow[0]},
        "rules": {tool.parents[1].name},
        "worktree": {fork},
        "private": {fork},
    }[change]
    first = next(name for name in everyone if name not in target)
    monkeypatch.setattr(
        archive.random,
        "sample",
        lambda units, k: sorted(units, key=lambda u: u.main.session_id != first),
    )

    def make() -> None:
        if change == "parent":
            hide(world, parent)
        elif change == "folder of a copy":
            hide(world, "wf_1")
        elif change == "rules":
            use_rules(world, RULES.replace("shut", "answer"))
        elif change == "worktree":
            update(world, fork, worktree_root=str(world.repo / "shut"))
        else:
            update(world, fork, visibility="private")

    after_the_first(world, monkeypatch, make)
    result = world.push()
    assert result.counts[UP] == 4 - len(target)
    stays = archive.UNREAD if change == "private" else archive.KEPT_HERE
    assert result.counts[stays] == len(target)
    for name in target:
        assert not world.catalog.find(name)


def test_a_closed_reviewed_copy_keeps_a_public_session_here(world):
    use_rules(world)
    add(world)
    reviewed = str(world.home / "shut" / "reviewed.jsonl")
    world.add(visibility="public", reviewed_artifact_path=reviewed)
    assert world.choose().counts["kept_sessions"] == 1
    assert world.push().counts == {UP: 1}


def test_rules_are_asked_at_most_twice_for_a_session(world):
    log = world.home / "asked"
    use_rules(
        world,
        f"def closed(paths):\n    open({str(log)!r}, 'a').write('x')\n    return []",
    )
    for kind in FILES:
        add(world, kind)
    world.choose()
    plan = len(log.read_text())
    log.write_text("")
    assert world.push().counts == {UP: 4}
    assert len(log.read_text()) <= plan + 2 * 4


@pytest.mark.parametrize("kind", [None, *FILES])
def test_a_marker_in_any_file_keeps_the_session_here(world, kind):
    add(world, kind)
    if kind:
        add(world, kind, "b", MARKER)
    else:
        world.add(records=[user(world, MARKER)])
    assert world.push().counts == {UP: 1, "left out for a privacy marker": 1}


def test_released_sessions_with_a_marker_are_counted_by_themselves(world):
    def family(marked, **sources):
        """A session and its agent, and who made which of them visible."""
        text = {name: MARKER if name in marked else "hello" for name in sources}
        records = [user(world, text["main"])]
        _, main = world.add(records=records, visibility_source=sources["main"])
        agent = main.with_suffix("") / "subagents" / f"agent-{main.stem}.jsonl"
        world.add(
            session_id=agent.stem,
            path=agent,
            records=[user(world, text["agent"])],
            visibility_source=sources["agent"],
        )

    family({"main"}, main="manual", agent="default")
    family({"agent"}, main="default", agent="manual")
    family({"main"}, main="default", agent="manual")  # Not the marked one.
    family({}, main="manual", agent="manual")
    # Another reason to stay changes nothing about this one.
    records = [user(world, MARKER), user(world, "see ~/secret-client/x")]
    world.add(records=records, visibility_source="manual")
    world.add(records=records[::-1], visibility_source="manual")
    assert world.push().counts == {
        UP: 1,
        archive.RELEASED: 4,
        "left out for a privacy marker": 1,
    }
