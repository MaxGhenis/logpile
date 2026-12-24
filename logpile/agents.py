"""Whether an AI agent runs this command, going by what its tool sets."""

import os

SIGNS = (
    "CLAUDECODE",
    "CODEX_SANDBOX",  # Only inside Codex's sandbox.
    "CODEX_THREAD_ID",
    "GEMINI_CLI",
)


def agent_session() -> bool:
    return any(os.environ.get(name) for name in SIGNS)
