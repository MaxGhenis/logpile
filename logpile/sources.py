"""Session sources and the transcript format each one is stored in.

A session's ``source`` names the agent that produced it. Most sources keep
their own transcript format; Antigravity conversations are exported to Codex
rollout records (see ``logpile.antigravity``), so they parse, index and render
with the Codex code paths.
"""

from __future__ import annotations

SESSION_SOURCES = ("claudecode", "codex", "antigravity")

_TRANSCRIPT_FORMATS = {"antigravity": "codex"}


_SHORT_LABELS = {"claudecode": "CC", "codex": "Codex", "antigravity": "Antigravity"}
_LONG_LABELS = {
    "claudecode": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity",
}
SOURCE_COLORS = {"claudecode": "#f4a261", "codex": "#4f86f7", "antigravity": "#a78bfa"}
OTHER_SOURCE_COLOR = "#aaaaaa"


def transcript_format(source: str) -> str:
    """The transcript format (``claudecode`` or ``codex``) of a source."""
    return _TRANSCRIPT_FORMATS.get(source, source)


def source_label(source: str, *, long: bool = False) -> str:
    """A source's display name: short (``CC``) or long (``Claude Code``)."""
    labels = _LONG_LABELS if long else _SHORT_LABELS
    return labels.get(source, source)


def source_color(source: str) -> str:
    return SOURCE_COLORS.get(source, OTHER_SOURCE_COLOR)
