"""Nothing uploads readable transcripts, or reads them all, by mistake."""

import contextlib
import os
import pwd
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

from logpile import agents, archive_cli, backup, sync
from logpile.cli import DEFAULT_DB, DEFAULT_ROOT, DEFAULT_SHARED, cli
from logpile.db import init_db, set_meta

COMMANDS = {
    "local": ["sync"],
    "push": ["backup", "push"],
    "cloud": ["sync", "--backend", "cloud"],
    "both": ["sync", "--backend", "both"],
}


class Machine:
    """Has every setting that an upload needs, and nothing real behind it."""

    def __init__(self, tmp_path, monkeypatch):
        for name in ("BUCKET", "ACCOUNT_ID", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
            monkeypatch.setenv(f"LOGPILE_R2_{name}", "made-up")
        monkeypatch.setenv("LOGPILE_SUPABASE_DB_URL", "postgresql://made-up")
        monkeypatch.setenv("LOGPILE_BACKEND", "cloud")
        monkeypatch.setenv("HOME", str(tmp_path))
        self.store = mock.Mock(side_effect=RuntimeError("the store was asked for"))
        self.local = mock.Mock(side_effect=sync.SyncLockError("the local sync began"))
        monkeypatch.setattr(backup, "S3ObjectStore", self.store)
        monkeypatch.setattr(sync, "sync_sessions", self.local)
        self.db = tmp_path / "x.db"
        self.places = ["--db", str(self.db)]
        self.places += ["--shared", str(tmp_path / "shared")]

    def run(self, command, *more):
        return CliRunner().invoke(cli, [*command, *self.places, *more])

    def untouched(self):
        return not self.store.called and not self.local.called


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return Machine(tmp_path, monkeypatch)


@pytest.mark.parametrize("name", ["push", "cloud", "both"])
def test_an_upload_of_readable_text_must_be_asked_for(machine, name):
    result = machine.run(COMMANDS[name])
    assert result.exit_code == 1 and machine.untouched()  # Not even half of it.
    assert "readable text" in result.output and "archive push" in result.output


@pytest.mark.parametrize("agent", agents.SIGNS)
@pytest.mark.parametrize("name", ["push", "cloud", "both"])
def test_no_agent_uploads_readable_text(machine, monkeypatch, name, agent):
    monkeypatch.setenv(agent, "1")
    for more in ((), ("--readable",)):  # Nor is it told about that word.
        result = machine.run(COMMANDS[name], *more)
        assert result.exit_code == 1 and machine.untouched()
        assert "only the owner" in result.output and "--readable" not in result.output


@pytest.mark.parametrize("name", ["push", "cloud"])
def test_the_owner_can_still_upload_readable_text(machine, name):
    assert (
        machine.run(COMMANDS[name], "--readable").exit_code == 1
    )  # The made-up store fails.
    assert machine.store.called


PLANS = {"plan": ["backup", "plan"], "dry run": ["backup", "push", "--dry-run"]}
CLOSED = """
def closed(paths):
    return paths
"""


@pytest.fixture
def transcript(machine, tmp_path):
    path = tmp_path / ".claude" / "projects" / "made-up" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"type": "user", "text": "made up"}\n')
    return path


def read_nothing(monkeypatch):
    opened = mock.Mock(side_effect=AssertionError("a transcript was read"))
    monkeypatch.setattr(backup, "sha256_file", opened)
    monkeypatch.setattr(backup, "discover_transcripts", opened)


@pytest.mark.parametrize("command", PLANS.values(), ids=PLANS)
def test_counting_needs_no_word(machine, transcript, command):
    result = machine.run(command)
    assert result.exit_code == 0 and "1 file(s)" in result.output
    assert machine.untouched()


@pytest.mark.parametrize("command", PLANS.values(), ids=PLANS)
def test_no_agent_reads_every_transcript(machine, transcript, monkeypatch, command):
    read_nothing(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    result = machine.run(command)
    assert result.exit_code == 1 and "only the owner runs it" in result.output


@pytest.mark.parametrize("command", [*PLANS.values(), *COMMANDS.values()])
@pytest.mark.parametrize("state", ["in use", "broken", "lost"])
def test_nothing_is_read_where_there_are_rules(
    machine, transcript, tmp_path, monkeypatch, command, state
):
    if command == COMMANDS["local"]:
        return  # A local sync asks the rules about each file.
    read_nothing(monkeypatch)
    rules = tmp_path / "rules.py"
    rules.write_text(CLOSED if state == "in use" else "nonsense(")
    if state == "lost":  # They were in use, and then the setting went missing.
        _note_rules(machine.db)
    else:
        (tmp_path / ".logpile-rules").write_text(str(rules))
    more = ["--readable"] if command in COMMANDS.values() else []
    result = machine.run(command, *more)
    assert result.exit_code == 1 and "rules" in result.output
    assert not isinstance(result.exception, AssertionError) and machine.untouched()


def _note_rules(index):
    index.parent.mkdir(parents=True, exist_ok=True)
    init_db(index)
    with contextlib.closing(sqlite3.connect(index)) as conn, conn:
        set_meta(conn, "local_rules_in_use", "1")


@pytest.mark.parametrize("command", [*PLANS.values(), COMMANDS["push"]])
@pytest.mark.parametrize("state", ["in use", "lost"])
def test_another_homes_rules_count_too(
    machine, transcript, tmp_path, monkeypatch, command, state
):
    read_nothing(monkeypatch)
    other = tmp_path / "other-home"
    other.mkdir()
    if state == "in use":
        rules = tmp_path / "rules.py"
        rules.write_text(CLOSED)
        (other / ".logpile-rules").write_text(str(rules))
    else:
        _note_rules(other / "logpile" / "logpile.db")
    more = ["--readable"] if command == COMMANDS["push"] else []
    result = machine.run(command, "--home", str(other), *more)
    assert result.exit_code == 1 and "rules" in result.output
    assert not isinstance(result.exception, AssertionError) and machine.untouched()


@pytest.mark.parametrize("command", [*PLANS.values(), COMMANDS["push"]])
def test_another_homes_rules_are_not_run(machine, transcript, tmp_path, command):
    """They are a Python file, and that folder can be somebody else's."""

    other, ran = tmp_path / "other-home", tmp_path / "ran"
    other.mkdir()
    rules = other / "rules.py"
    rules.write_text(f"open({str(ran)!r}, 'w')\n{CLOSED}")
    (other / ".logpile-rules").write_text(str(rules))
    more = ["--readable"] if command == COMMANDS["push"] else []
    result = machine.run(command, "--home", str(other), *more)
    assert result.exit_code == 1 and str(other / ".logpile-rules") in result.output
    assert not ran.exists()


def test_a_setting_that_cannot_be_read_counts_as_rules(
    machine, transcript, tmp_path, monkeypatch
):
    read_nothing(monkeypatch)
    (tmp_path / ".logpile-rules").mkdir()
    result = machine.run(PLANS["plan"])
    assert result.exit_code == 1 and "rules" in result.output


@pytest.mark.parametrize("where", ["the usual index", "a short path"])
def test_lost_rules_are_noticed_with_any_index(
    machine, transcript, tmp_path, monkeypatch, where
):
    read_nothing(monkeypatch)
    if where == "the usual index":  # And --db names another one.
        _note_rules(tmp_path / "logpile" / "logpile.db")
        result = machine.run(PLANS["plan"])
    else:
        _note_rules(tmp_path / "elsewhere.db")
        result = machine.run(PLANS["plan"], "--db", "~/elsewhere.db")
    assert result.exit_code == 1 and "rules" in result.output


def test_an_index_that_cannot_be_looked_at_stops_a_plan(
    machine, transcript, tmp_path, monkeypatch
):
    read_nothing(monkeypatch)
    real = os.stat

    def stat(path, **options):
        if str(path) == str(machine.db):
            raise PermissionError(13, "Permission denied")
        return real(path, **options)

    monkeypatch.setattr(backup.os, "stat", stat)
    result = machine.run(PLANS["plan"])
    assert result.exit_code == 1 and "Could not read" in result.output


def test_the_word_none_means_that_there_are_no_rules(machine, transcript, tmp_path):
    (tmp_path / ".logpile-rules").write_text("none")
    assert machine.run(PLANS["plan"]).exit_code == 0


def test_a_test_run_starts_as_nobodys_agent():
    """Even if an agent starts it; conftest.py has the same names."""

    assert not agents.agent_session()
    source = (Path(__file__).parent / "conftest.py").read_text()
    assert all(f'"{name}"' in source for name in agents.SIGNS)


def test_no_test_can_see_the_real_home():
    """Some commands read every transcript in it, and defaults may be set early."""

    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert Path.home() != real
    for place in (DEFAULT_ROOT, DEFAULT_SHARED, DEFAULT_DB, archive_cli.STATE):
        assert not Path(place).is_relative_to(real / "logpile")
        assert Path(place).is_relative_to(os.environ["HOME"])


def test_the_suite_stops_if_it_sees_the_real_home():
    """Here logpile is imported first, so it knows the real home folder."""

    real = pwd.getpwuid(os.getuid()).pw_dir
    root = Path(__file__).parents[1]
    code = (
        "import sys, logpile.cli, pytest; "
        "sys.exit(pytest.main(['--collect-only', 'tests/test_readable_upload.py']))"
    )
    env = {
        **os.environ,
        "HOME": real,
        "PYTHONPATH": os.pathsep.join([str(root), *sys.path]),
    }
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 3, done.stdout + done.stderr
    assert "can see the real home folder" in done.stdout + done.stderr


def test_a_local_sync_needs_no_word(machine):
    machine.run(COMMANDS["local"])
    assert machine.local.called and not machine.store.called


def test_the_function_itself_refuses_too():
    config = backup.R2Config(bucket="x", endpoint_url="https://example.invalid")
    with (
        mock.patch.object(backup, "S3ObjectStore") as store,
        pytest.raises(ValueError, match="readable text"),
    ):
        backup.push_backup(
            home=Path("/nowhere"), db_url="made-up", storage_config=config
        )
    assert not store.called
