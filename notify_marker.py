"""The agent's notify marker: the harness turns it into a Slack mention of the person it works for."""

from __future__ import annotations

import re

NOTIFY_MARKER = "[[notify]]"

# A run of markers with the spaces or tabs around it; newlines are left alone.
_MARKER_RUN = re.compile(r"[ \t]*(?:" + re.escape(NOTIFY_MARKER) + r"[ \t]*)+")
# Stands in for the mention while the other markers are removed; never in Slack text.
_PLACEHOLDER = "\x00"
# Trailing characters that can follow a question mark without ending the question.
_TRAILING = " \t\r\n*_`~\"'”’»"


def _remove_markers(text: str) -> str:
    """Drop every marker; a marker between two words leaves one space, one at a line edge leaves none."""

    def replace(match: re.Match) -> str:
        before = text[match.start() - 1] if match.start() > 0 else ""
        after = text[match.end()] if match.end() < len(text) else ""
        return " " if before and after and not before.isspace() and not after.isspace() else ""

    return _MARKER_RUN.sub(replace, text)


def apply_notify_marker(text: str, mention_id: str | None) -> tuple[str, bool]:
    """Replace the first marker with a mention of ``mention_id`` and drop the rest; (text, found)."""
    index = text.find(NOTIFY_MARKER)
    if index < 0:
        return text, False
    if not mention_id:
        return _remove_markers(text), True
    marked = text[:index] + _PLACEHOLDER + text[index + len(NOTIFY_MARKER):]
    return _remove_markers(marked).replace(_PLACEHOLDER, f"<@{mention_id}>", 1), True


def ends_with_open_question(text: str) -> bool:
    """True when the text ends with a question mark, past trailing emphasis, backticks and quotes."""
    return text.rstrip(_TRAILING).endswith("?")
