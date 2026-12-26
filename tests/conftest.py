import os
import pwd
import tempfile
from pathlib import Path

import pytest

# Under pytest no test may see the real home folder: some commands read every transcript in it,
# and some defaults are set when logpile is imported, before a fixture can act.
_HOME = tempfile.TemporaryDirectory(prefix="logpile-tests-home-")
os.environ["HOME"] = _HOME.name
# What an agent's session may not do is tested by setting these.
for _name in ("CLAUDECODE", "CODEX_SANDBOX", "CODEX_THREAD_ID", "GEMINI_CLI"):
    os.environ.pop(_name, None)

# Sync defaults to a wall-clock budget and a free-space guard (40 GiB, or
# 60 GiB beside a Time Machine snapshot). Test machines and CI runners rarely
# have that much free space, and a budget would make results timing-
# dependent, so the suite opts out; tests of those limits pass SyncLimits
# explicitly.
os.environ.setdefault("LOGPILE_SYNC_DISK_GUARD", "0")
os.environ.setdefault("LOGPILE_SYNC_BUDGET_SECONDS", "0")


def pytest_sessionstart(session):
    """Stop before any test if logpile knows the real home folder after all."""

    from logpile import archive_cli, cli

    real = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    known = (Path.home(), cli.DEFAULT_ROOT.parent, archive_cli.STATE.parent)
    if real in {place.resolve() for place in known}:
        pytest.exit("The tests can see the real home folder.", returncode=3)
