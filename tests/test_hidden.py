"""Hidden sessions stay in the index, and no command or page shows them."""

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from logpile.backup import discover_raw_paths
from logpile.cli import cli
from logpile.hidden import HiddenListError, hide, matcher, read_list
from logpile.sync import SyncLimits, sync_sessions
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


def commands(db):
    """Every command that shows sessions, asked for the hidden text or a hidden id."""

    at = ("--db", db)
    shared = ("--shared", db.parent / "shared")
    yield ("search", SECRET, "--backend", "local", *at)
    yield ("search", SECRET, "--backend", "local", "--json", *at)
    yield ("search", SECRET, "--raw", "--backend", "local", "--json", *at)
    yield ("publish", "queue", "--visibility", "all", "--json", *at)
    for name in sorted(HIDDEN):
        yield ("show", name, "--backend", "local", *at)
        yield ("show", name[:-4], "--backend", "local", "--json", *at)
        yield ("publish", "review", name, *at)
        yield ("publish", "review", name, "--json", *at)
        yield ("publish", "approve", name, "--force", *at, *shared)
        yield ("rules", "test", name[:-4], *at)


def leaks(text, asked=""):
    return SECRET in text or any(n in text for n in HIDDEN if n not in asked)


def test_the_text_is_shown_without_a_list(place):
    """Otherwise the tests below would prove nothing."""

    found = [leaks(run(*c).output, "".join(map(str, c[1:3]))) for c in commands(place)]
    assert all(found[:4])
    assert sum(found) >= len(HIDDEN) + 4


def test_no_command_shows_a_hidden_session(place):
    close(place)
    for command in commands(place):
        result = run(*command)
        # An answer may repeat the id or the word that was asked for, no more.
        output = result.output.replace(str(command[1]), "").replace(str(command[2]), "")
        assert not leaks(output), command
        if command[0] == "show" or command[1] in {"review", "approve", "test"}:
            assert result.exit_code != 0, command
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
        rules = client.application.url_map.iter_rules()
        for rule in rules:
            if "GET" not in rule.methods or rule.endpoint == "static":
                continue
            for name in sorted(HIDDEN) if "session_id" in rule.arguments else [""]:
                url = str(rule).replace("<session_id>", name)
                url = url.replace("<username>", "trial")
                for query in ("", f"?q={SECRET}"):
                    answer = client.get(url + query)
                    text = answer.get_data(as_text=True)
                    text = text.replace(f'value="{SECRET}"', "")
                    yield url + query, answer.status_code, leaks(text, name)

    assert sum(leak for _, _, leak in pages()) >= len(HIDDEN)
    close(place)
    seen = list(pages())
    assert [url for url, _, leak in seen if leak] == []
    assert any(code == 200 for _, code, _ in seen)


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
    assert kept == HIDDEN | SHOWN | {"agent-a6"}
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


def test_a_connection_that_shows_sessions_cannot_change_them(place):
    close(place)
    with contextlib.closing(sqlite3.connect(place)) as conn:
        hide(conn, place)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE sessions SET project = 'x'")


CASES = [
    (CLOSED,),
    (CLOSED.upper(),),
    (f"/h/.claude/projects/p/{CLOSED}.jsonl",),
    (f"/h/{CLOSED}/subagents/x.jsonl",),
    (f"rollout-2026-12-01T10-00-00-{CLOSED}",),
    (None, None, CLOSED),
    (f"/h/{RUN}/journal.jsonl",),
    (f"/h/x{RUN}/a.jsonl",),
    (CODEX[0],),
    (f"/h/{CODEX[0]}.jsonl",),
    (CODEX[0][-36:],),
    (f"{CLOSED[:-1]}3",),
    (OPEN, None, "", f"/h/{OPEN}.jsonl"),
    ("/h/ünï/a b.jsonl",),
]
WANTED = [1, 1, 1, 1, 1, 1, 1, 0, 1, 1, 0, 0, 0, 0]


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


def test_uploads_and_cloud_searches_do_not_run_beside_a_list(place, monkeypatch):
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
const { lib, ids, secret, cases, hashes } = JSON.parse(process.env.ASKED);
const { hiddenMatcher } = await import(lib + "/hidden.ts");
const page = await import(lib + "/db.ts");
const hidden = hiddenMatcher(new Set(hashes));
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
console.log(JSON.stringify({ cases: cases.map((c) => hidden(...c)), answers, failed }));
"""


def test_the_web_page_hides_the_same_sessions(place):
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    lib = Path(__file__).parent.parent / "web" / "src" / "lib"
    asked = {
        "lib": lib.as_uri(),
        "ids": sorted(HIDDEN),
        "secret": SECRET,
        "cases": CASES,
        "hashes": [digest(name) for name in LISTED],
    }

    def ask():
        return subprocess.run(
            [node, "--experimental-strip-types", "--input-type=module", "-e", PAGE],
            env={
                **os.environ,
                "ASKED": json.dumps(asked),
                "LOGPILE_DB_PATH": str(place),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def leaking(result):
        assert result.returncode == 0, result.stderr
        answers = json.loads(result.stdout)["answers"]
        return {name for name, answer in answers.items() if leaks(json.dumps(answer))}

    open_page = ask()
    if any(
        w in open_page.stderr for w in ("bad option", "registerHooks", "node:sqlite")
    ):
        pytest.skip("this Node is too old")
    # Sessions, tool calls, commands and the publish queue: without a list all leak.
    assert len(leaking(open_page)) >= 6, open_page.stdout
    close(place)
    closed_page = ask()
    assert leaking(closed_page) == set()
    assert json.loads(closed_page.stdout)["cases"] == WANTED
    assert OPEN in closed_page.stdout
    Path(f"{place}.hidden").write_text("not a hash\n")
    assert ask().returncode != 0
