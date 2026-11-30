import os

import pytest

# Sync defaults to a wall-clock budget and a free-space guard (40 GiB, or
# 60 GiB beside a Time Machine snapshot). Test machines and CI runners rarely
# have that much free space, and a budget would make results timing-
# dependent, so the suite opts out; tests of those limits pass SyncLimits
# explicitly.
os.environ.setdefault("LOGPILE_SYNC_DISK_GUARD", "0")
os.environ.setdefault("LOGPILE_SYNC_BUDGET_SECONDS", "0")


@pytest.fixture(autouse=True)
def _isolate_subfleet_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a caller's Subfleet state root out of temporary test homes.

    Discovery honors ``SUBFLEET_HOME`` for the current user's home, and some
    tests patch ``Path.home`` to a temporary directory. A value inherited from
    a Subfleet-launched shell would otherwise point those tests at real lanes.
    """

    monkeypatch.delenv("SUBFLEET_HOME", raising=False)
