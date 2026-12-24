"""Nothing uploads readable transcripts unless the owner says so in that command."""

import os
import pwd
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

from logpile import archive_cli, backup, sync
from logpile.cli import DEFAULT_DB, DEFAULT_ROOT, DEFAULT_SHARED, cli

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
        for name in ("CLAUDECODE", "CODEX_SANDBOX"):
            monkeypatch.delenv(name, raising=False)
        self.store = mock.Mock(side_effect=RuntimeError("the store was asked for"))
        self.local = mock.Mock(side_effect=sync.SyncLockError("the local sync began"))
        monkeypatch.setattr(backup, "S3ObjectStore", self.store)
        monkeypatch.setattr(sync, "sync_sessions", self.local)
        self.places = ["--db", str(tmp_path / "x.db")]
        self.places += ["--shared", str(tmp_path / "shared")]

    def run(self, name, *more):
        return CliRunner().invoke(cli, [*COMMANDS[name], *self.places, *more])

    def untouched(self):
        return not self.store.called and not self.local.called


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return Machine(tmp_path, monkeypatch)


@pytest.mark.parametrize("name", ["push", "cloud", "both"])
def test_an_upload_of_readable_text_must_be_asked_for(machine, name):
    result = machine.run(name)
    assert result.exit_code == 1 and machine.untouched()  # Not even half of it.
    assert "readable text" in result.output and "archive push" in result.output


@pytest.mark.parametrize("agent", ["CLAUDECODE", "CODEX_SANDBOX"])
@pytest.mark.parametrize("name", ["push", "cloud", "both"])
def test_no_agent_uploads_readable_text(machine, monkeypatch, name, agent):
    monkeypatch.setenv(agent, "1")
    result = machine.run(name, "--readable")
    assert result.exit_code == 1 and machine.untouched()
    assert "Only the owner" in result.output


@pytest.mark.parametrize("name", ["push", "cloud"])
def test_the_owner_can_still_upload_readable_text(machine, name):
    assert machine.run(name, "--readable").exit_code == 1  # The made-up store fails.
    assert machine.store.called


def test_counting_needs_no_word(machine):
    assert machine.run("push", "--dry-run").exit_code == 0
    assert machine.untouched()


def test_no_test_can_see_the_real_home():
    """Some commands read every transcript in it, and defaults may be set early."""

    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert Path.home() != real
    for place in (DEFAULT_ROOT, DEFAULT_SHARED, DEFAULT_DB, archive_cli.STATE):
        assert not Path(place).is_relative_to(real / "logpile")
        assert Path(place).is_relative_to(os.environ["HOME"])


def test_a_local_sync_needs_no_word(machine):
    machine.run("local")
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
