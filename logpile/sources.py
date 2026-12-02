"""Session sources and the transcript format each one is stored in.

A session's ``source`` names the agent that produced it. Most sources keep
their own transcript format; Antigravity conversations are exported to Codex
rollout records (see ``logpile.antigravity``), so they parse, index and render
with the Codex code paths.
"""

from __future__ import annotations

SESSION_SOURCES = ("claudecode", "codex", "antigravity")

_TRANSCRIPT_FORMATS = {"antigravity": "codex"}


def transcript_format(source: str) -> str:
    """The transcript format (``claudecode`` or ``codex``) of a source."""
    return _TRANSCRIPT_FORMATS.get(source, source)
