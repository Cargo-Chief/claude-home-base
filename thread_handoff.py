"""One Slack thread per ticket: the agent's one-shot request to move new work to a fresh thread."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, TypeVar

from cargo_chief_safety import BUNDLE_NAME, SafetyError

MAX_CLAIM_BYTES = 16384
MAX_TITLE_CHARS = 120
MAX_BRIEF_CHARS = 6000
CLAIM_KEYS = {"title", "brief"}
OPTIONAL_CLAIM_KEYS = {"bundle", "channel"}
T = TypeVar("T")
# A destination room is a channel or private channel; a handoff never opens a DM thread.
ROOM_ID = re.compile(r"[CG][A-Z0-9]+")


@dataclass(frozen=True)
class HandoffRequest:
    title: str
    brief: str
    bundle: str | None = None
    channel: str | None = None


def read_claim_bytes(claim: Path, *, max_bytes: int, label: str) -> bytes:
    """Read a one-shot claim through one descriptor that refuses symlinks, non-files and oversize content."""
    try:
        fd = os.open(claim, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise SafetyError(f"{label} file is unsafe") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SafetyError(f"{label} file is unsafe")
        data = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise SafetyError(f"{label} file is unsafe")
    return data


def read_claim_json(claim: Path, *, max_bytes: int, label: str) -> object:
    """The claim's decoded JSON; any decode failure (bad UTF-8, bad JSON, deep nesting) is a SafetyError."""
    data = read_claim_bytes(claim, max_bytes=max_bytes, label=label)
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SafetyError(f"{label} must be a JSON object") from exc


def consume_claim(claim: Path, read: Callable[[Path], T]) -> T | None:
    """Validate a one-shot claim with ``read`` and delete it either way; None when there is no claim."""
    if not os.path.lexists(claim):
        return None
    try:
        return read(claim)
    finally:
        discard_handoff_claim(claim)


def read_handoff_claim(claim: Path) -> HandoffRequest:
    """Validate the claim's JSON: a one-line title, a non-empty brief, an optional bundle and room."""
    data = read_claim_json(claim, max_bytes=MAX_CLAIM_BYTES, label="handoff claim")
    if not isinstance(data, dict) or not CLAIM_KEYS <= set(data) <= CLAIM_KEYS | OPTIONAL_CLAIM_KEYS:
        raise SafetyError(
            'handoff claim must be {"title": ..., "brief": ...} with an optional "bundle" and "channel"'
        )
    title, brief = data["title"], data["brief"]
    if not isinstance(title, str) or not isinstance(brief, str):
        raise SafetyError("handoff title and brief must be strings")
    title, brief = title.strip(), brief.strip()
    one_line = not any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in title)
    if not title or not one_line or len(title) > MAX_TITLE_CHARS:
        raise SafetyError(f"handoff title must be one line of 1-{MAX_TITLE_CHARS} characters")
    if not brief or len(brief) > MAX_BRIEF_CHARS:
        raise SafetyError(f"handoff brief must be 1-{MAX_BRIEF_CHARS} characters")
    bundle = data.get("bundle")
    if bundle is not None and (not isinstance(bundle, str) or not BUNDLE_NAME.fullmatch(bundle)):
        raise SafetyError("handoff bundle must be a CN-####-lowercase-slug worktree bundle name")
    channel = data.get("channel")
    if channel is not None and (not isinstance(channel, str) or not ROOM_ID.fullmatch(channel)):
        raise SafetyError("handoff channel must be a Slack channel id (C... or G...), not a name or a DM")
    return HandoffRequest(title=title, brief=brief, bundle=bundle, channel=channel)


def consume_handoff_claim(claim: Path) -> HandoffRequest | None:
    """Validate and delete the one-shot claim; None when the turn wrote none."""
    return consume_claim(claim, read_handoff_claim)


def discard_handoff_claim(claim: Path) -> bool:
    """Delete a claim, including an empty directory left at its path. Never raises."""
    try:
        claim.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        try:
            claim.rmdir()
        except OSError:
            return False
    return True


def handoff_refusal(
    *,
    review: bool,
    from_handoff: bool,
    forwarded: bool = False,
    stopped: bool = False,
    senders: int = 1,
    delegation_blocked: bool = False,
) -> str | None:
    """Why this turn may not open a thread, or None when it may."""
    if review:
        return "a review turn cannot hand off"
    if from_handoff:
        return "a turn started by a handoff cannot hand off again; a person's message must start the next one"
    if stopped:
        return "the turn was stopped"
    if forwarded:
        return "a forwarded reply cannot hand off; ask in the thread"
    if senders > 1:
        return "more than one person wrote into this turn; ask for the handoff in a new message"
    if delegation_blocked:
        return "this thread's delegation budget is exhausted or awaiting verification; a named approver must reset it first"
    return None


def new_thread_refusal(
    *, send: bool, send_result: bool, channel: bool, thread: str | None, forward_to: str | None,
    with_votes: bool = False, env: Mapping[str, str],
) -> str | None:
    """Why a thread session may not open a new Slack thread from the CLI, or None when it may.

    A reply in an existing thread, and a DM whose reply is forwarded back to this session's own
    thread, stay allowed.
    """
    if not env.get("CARGO_CHIEF_THREAD_WORK_DIR") or thread:
        return None
    forwarded_home = bool(forward_to) and forward_to == env.get("CLAUDE_THREAD_TS") and not with_votes
    if channel or send_result or (send and not forwarded_home):
        return (
            "a thread session opens new work only through its handoff claim, which starts the new "
            "thread's session and moves its bundle"
        )
    return None


def slack_escape(text: str) -> str:
    """Escape Slack control characters so posted text cannot mention, link or broadcast."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escalation_rooms(config: object) -> frozenset[str]:
    """Every room some room or DM entry names as its private escalation channel."""
    if not isinstance(config, Mapping):
        return frozenset()
    entries = [config.get("default_channel")]
    for group in ("channels", "dm_users"):
        values = config.get(group)
        if isinstance(values, Mapping):
            entries.extend(values.values())
    return frozenset(
        str(entry["private_escalation_channel"]) for entry in entries
        if isinstance(entry, Mapping) and entry.get("private_escalation_channel")
    )


def handoff_room_refusal(
    *, target_channel: str, room_policy_error: str | None, review_only: bool, default_served: bool,
    escalation_room: bool, bundle: str | None,
    source_root: Path, target_root: Path | None,
) -> str | None:
    """Why the config forbids opening the thread in another room, or None when it allows it."""
    if room_policy_error is not None:
        return f"home-base is not set up for room {target_channel}: {room_policy_error}"
    if default_served:
        return f"room {target_channel} has no room entry of its own; only a configured room takes handoffs"
    if review_only:
        return f"room {target_channel} is review-only; work cannot be handed off there"
    if escalation_room:
        return f"room {target_channel} is a private escalation room; work cannot be handed off there"
    if bundle and target_root != source_root:
        return f"room {target_channel} works in a different root, so the bundle {bundle} cannot move there"
    return None


def slack_room_refusal(
    *, target_channel: str, info: Mapping | None, requester_member: bool | None, channel_allowed: bool,
) -> str | None:
    """Why Slack's view of the room forbids the handoff, or None. ``info`` is conversations.info's channel."""
    if info is None:
        return f"Slack could not confirm room {target_channel}; check that I am a member of it"
    if info.get("is_im") or info.get("is_mpim"):
        return f"{target_channel} is a DM; a handoff opens only in a channel"
    if not info.get("is_member"):
        return f"I am not a member of room {target_channel}; invite me first"
    if requester_member is None:
        return f"Slack could not confirm the requester is a member of room {target_channel} (a lookup error, or more members than I page through)"
    if not requester_member:
        return f"the requester is not a member of room {target_channel}"
    if not channel_allowed:
        return f"home-base does not answer in room {target_channel}"
    return None


def new_thread_text(request: HandoffRequest, *, source_link: str) -> str:
    return f"*{slack_escape(request.title)}*\n_Handed off from {source_link}_\n\n{slack_escape(request.brief)}"


def source_thread_text(request: HandoffRequest, *, new_link: str) -> str:
    return f"Moved *{slack_escape(request.title)}* to its own thread: {new_link}"


def handoff_turn_message(request: HandoffRequest) -> str:
    return f"Handoff brief you wrote (not the requester's words): {request.title}\n\n{request.brief}"
