"""The agent's notify marker: the harness turns it into a Slack mention of the person it works for.

Only a marker that leads its block counts: after leading whitespace, optionally after ❓ or 💬.
A marker anywhere else is quoted content (a PR comment, a code span, docs) and is left alone.
"""

from __future__ import annotations

import re

NOTIFY_MARKER = "[[notify]]"

# The block's leading marker, optionally after the question or message marker.
_LEADING = re.compile(r"\s*(?:(?:❓|💬)\ufe0f?\s*)?" + re.escape(NOTIFY_MARKER))
# Further markers straight after the leading one are the same marker repeated.
_REPEATS = re.compile(r"(?:[ \t]*" + re.escape(NOTIFY_MARKER) + r")+")
# Trailing characters that can follow a question mark without ending the question.
_TRAILING = " \t*_~\"'”’»"
_QUESTION_ENDINGS = ("?", "?)", "?]")
_FENCE = "```"


def _leading_span(text: str) -> tuple[int, int] | None:
    match = _LEADING.match(text)
    if match is None:
        return None
    return match.end() - len(NOTIFY_MARKER), match.end()


def has_leading_marker(text: str) -> bool:
    """True when the block starts with the marker, optionally after ❓ or 💬."""
    return _leading_span(text) is not None


def apply_notify_marker(text: str, mention_id: str | None) -> tuple[str, bool]:
    """Replace the leading marker with a mention of ``mention_id``, or drop it; (text, found)."""
    span = _leading_span(text)
    if span is None:
        return text, False
    start, end = span
    before, after = text[:start], text[end:]
    repeats = _REPEATS.match(after)
    if repeats:
        after = after[repeats.end():]
    if not (before + after).strip(" \t\n❓💬\ufe0f"):
        # A block that is only the marker carries nothing to read; it is dropped, never a bare ping.
        return "", True
    if not mention_id:
        return before + after.lstrip(" \t"), True
    mention = f"<@{mention_id}>"
    if after and not after[0].isspace():
        mention += " "
    return before + mention + after, True


def strip_leading_marker(text: str) -> str:
    """The block without its leading marker; a quoted marker elsewhere stays."""
    return apply_notify_marker(text, None)[0]


def _ends_in_code(text: str) -> bool:
    """The last non-empty line is a fence, or sits inside a fenced block."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    if lines[-1].lstrip().startswith(_FENCE):
        return True
    fences = sum(1 for line in lines if line.lstrip().startswith(_FENCE))
    return fences % 2 == 1


def ends_with_open_question(text: str) -> bool:
    """True when the text ends with a question, past trailing emphasis and quotes, outside code."""
    if _ends_in_code(text):
        return False
    return text.rstrip().rstrip(_TRAILING).endswith(_QUESTION_ENDINGS)
