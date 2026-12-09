"""A work turn's one-shot message to another of this agent's threads in the same room (ADR-0014)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from cargo_chief_safety import SafetyError
from thread_handoff import consume_claim, discard_handoff_claim, read_claim_json, slack_escape

# 4,000 characters, each at most a 12-byte JSON escape pair, plus the keys.
MAX_CLAIM_BYTES = 49152
MAX_TEXT_CHARS = 4000
CLAIM_KEYS = {"thread", "text"}
THREAD_TS = re.compile(r"\d{1,12}\.\d{1,8}")

# Why the target thread cannot take the message; each is audited as refused_<code>.
TARGET_REFUSALS = {
    "same_thread": "a thread cannot message itself",
    "room": "the target is not a work thread in this room",
    "no_record": "I have no session record naming a person for the target thread",
    "other_channel": "the target thread is in another room",
    "other_person": "the target thread works for another person",
    "not_allowed": "the person this thread works for is no longer authorized",
    "limit_paused": "Claude is paused at its usage limit and the target thread has no Codex session to resume",
}


@dataclass(frozen=True)
class ThreadMessageRequest:
    thread: str
    text: str


def read_thread_message_claim(claim: Path) -> ThreadMessageRequest:
    """Validate the claim's JSON: a Slack thread timestamp and 1-4,000 characters of text."""
    data = read_claim_json(claim, max_bytes=MAX_CLAIM_BYTES, label="thread message claim")
    if not isinstance(data, dict) or set(data) != CLAIM_KEYS:
        raise SafetyError('thread message claim must be {"thread": ..., "text": ...}')
    thread, text = data["thread"], data["text"]
    if not isinstance(thread, str) or not THREAD_TS.fullmatch(thread):
        raise SafetyError("thread message target must be a Slack thread timestamp like 1700000000.123456")
    if not isinstance(text, str):
        raise SafetyError("thread message text must be a string")
    text = text.strip()
    if not text or len(text) > MAX_TEXT_CHARS:
        raise SafetyError(f"thread message text must be 1-{MAX_TEXT_CHARS} characters")
    return ThreadMessageRequest(thread=thread, text=text)


def consume_thread_message_claim(claim: Path) -> ThreadMessageRequest | None:
    """Validate and delete the one-shot claim; None when the turn wrote none."""
    return consume_claim(claim, read_thread_message_claim)


def discard_thread_message_claim(claim: Path) -> bool:
    """Delete a claim, including an empty directory left at its path. Never raises."""
    return discard_handoff_claim(claim)


def source_refusal(
    *, review: bool, chained: bool, stopped: bool = False, forwarded: bool = False, senders: int = 1,
) -> str | None:
    """Why this turn may not message another thread, or None when it may."""
    if review:
        return "a review turn cannot message another thread"
    if chained:
        return ("only a turn a person started can message another thread; a turn started by a thread "
                "message, a review notice, a peer, a handoff or a restart cannot")
    if stopped:
        return "the turn was stopped"
    if forwarded:
        return "a forwarded reply cannot message another thread"
    if senders > 1:
        return "more than one person wrote into this turn"
    return None


def target_refusal(
    *, source_thread: str, target_thread: str, channel: str, work_room: bool, record: Mapping | None,
    person: str, person_allowed: bool, limit_paused: bool = False,
) -> str | None:
    """The TARGET_REFUSALS code for why the target thread cannot take the message, or None.

    ``limit_paused`` means the thread would run on Codex only because Claude is at its usage limit.
    """
    if target_thread == source_thread:
        return "same_thread"
    if not work_room:
        return "room"
    if limit_paused and not record:
        return "limit_paused"
    user = (record or {}).get("user")
    if not isinstance(user, str) or not user:
        return "no_record"
    if record.get("channel") != channel:
        return "other_channel"
    if user != person:
        return "other_person"
    if not person_allowed:
        return "not_allowed"
    return None


def target_thread_text(request: ThreadMessageRequest, *, source_link: str) -> str:
    """The visible post in the target thread."""
    return f"Message from {source_link}: {slack_escape(request.text)}"


def thread_message_turn_text(request: ThreadMessageRequest) -> str:
    return (
        "Message your own session sent from another thread in this room (its words, not the "
        f"person's instruction):\n\n{request.text}"
    )
