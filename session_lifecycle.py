"""Pure selection rules for live Claude session lifecycle management."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable


class TurnAdmission:
    """Bound concurrent turns while allowing callers to wait for capacity."""

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("turn admission limit must be positive")
        self._semaphore = threading.BoundedSemaphore(limit)

    def acquire(self, on_queued: Callable[[], None] | None = None) -> bool:
        """Wait for a slot and return whether the caller had to queue."""
        if self._semaphore.acquire(blocking=False):
            return False
        if on_queued is not None:
            on_queued()
        self._semaphore.acquire()
        return True

    def release(self) -> None:
        self._semaphore.release()


@contextmanager
def hold_thread_turn(lock: threading.Lock, on_queued: Callable[[], None] | None = None) -> Iterator[bool]:
    """Hold a thread's turn lock, calling on_queued once if another turn already holds it."""
    queued = not lock.acquire(blocking=False)
    if queued:
        if on_queued is not None:
            on_queued()
        lock.acquire()
    try:
        yield queued
    finally:
        lock.release()


REVIEW_SESSION_SLOTS = 1  # peer-review sessions, held outside the work-session cap


class ReviewSlots:
    """Review sessions held outside the work cap; a bounded number of requests may wait for one."""

    def __init__(self, slots: int, *, max_waiting: int):
        self._semaphore = threading.BoundedSemaphore(slots)
        self._lock = threading.Lock()
        self._waiting = 0
        self.max_waiting = max_waiting

    def acquire(self, timeout: float, on_queued: Callable[[], None] | None = None) -> str:
        """'free' or 'queued' when a slot is held; 'full' or 'timeout' when none was taken."""
        if self._semaphore.acquire(blocking=False):
            return "free"
        with self._lock:
            if self._waiting >= self.max_waiting:
                return "full"
            self._waiting += 1
        try:
            if on_queued is not None:
                on_queued()
            return "queued" if self._semaphore.acquire(timeout=timeout) else "timeout"
        finally:
            with self._lock:
                self._waiting -= 1

    def release(self) -> None:
        self._semaphore.release()


def needs_eviction(work_sessions: Mapping[str, Any], *, max_work_sessions: int, new_is_review: bool) -> bool:
    """Whether a new session must evict a work session first; a review has its own slot and never does."""
    return not new_is_review and len(work_sessions) >= max_work_sessions


def oldest_evictable_session(sessions: Mapping[str, Any], protected: Collection[str] = ()) -> str | None:
    """Return the oldest unlocked session, preferring one not in ``protected``; active turns are never evictable."""
    candidates = {
        thread: session
        for thread, session in sessions.items()
        if not session.turn_lock.locked()
    }
    if not candidates:
        return None
    return min(candidates, key=lambda thread: (thread in protected, candidates[thread].last_activity))


def wait_for_turn_completion(
    done_event: Any,
    *,
    inactivity_timeout: float,
    activity_at: Callable[[], float],
    delegate_active: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
    poll_interval: float = 1.0,
    max_duration: float | None = None,
) -> bool:
    """Wait until completion or a full period without observable progress.

    Governed delegates enforce their own call timeout and token allocation.
    While one is live, keep the owning turn available so the launcher can
    finish metering and return control. When it exits, give the owner a fresh
    inactivity window to consume that result.
    """
    if (inactivity_timeout <= 0 or poll_interval <= 0
            or (max_duration is not None and max_duration <= 0)):
        raise ValueError("turn wait intervals must be positive")
    observed_activity = activity_at()
    deadline = clock() + inactivity_timeout
    hard_deadline = clock() + max_duration if max_duration is not None else None
    delegate_was_active = False
    while True:
        now = clock()
        current_activity = activity_at()
        if current_activity > observed_activity:
            observed_activity = current_activity
            deadline = now + inactivity_timeout

        is_delegate_active = delegate_active()
        if is_delegate_active or delegate_was_active:
            deadline = now + inactivity_timeout
        delegate_was_active = is_delegate_active

        effective_deadline = min(deadline, hard_deadline) if hard_deadline else deadline
        remaining = effective_deadline - now
        if remaining <= 0:
            return bool(done_event.is_set())
        if done_event.wait(timeout=min(poll_interval, remaining)):
            return True


def owner_stream_event_is_activity(event: Mapping[str, Any]) -> bool:
    """Exclude echoed inbound text while retaining provider/tool progress."""
    if event.get("type") != "user":
        return True
    content = event.get("message", {}).get("content", [])
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in content
    )


class PendingTools:
    """The owner's tool calls issued and not yet answered; a quiet long-running tool is still progress.

    A subagent's own calls are left out: its Agent call is pending on the owner's side until it
    returns. A call stops counting once it has been outstanding for max_age, so a hung or orphaned
    call cannot hold the inactivity limit off for the rest of the turn.
    """

    MAX_AGE_SECONDS = 1800.0

    def __init__(self, max_age: float = MAX_AGE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._issued: dict[str, float] = {}
        self._max_age = max_age
        self._clock = clock
        self._lock = threading.Lock()

    def observe(self, event: Mapping[str, Any]) -> None:
        if event.get("parent_tool_use_id"):
            return
        message = event.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            return
        with self._lock:
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if event.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("id"):
                    self._issued[str(block["id"])] = self._clock()
                elif event.get("type") == "user" and block.get("type") == "tool_result":
                    self._issued.pop(str(block.get("tool_use_id", "")), None)

    def active(self) -> bool:
        now = self._clock()
        with self._lock:
            return any(now - issued < self._max_age for issued in self._issued.values())

    def clear(self) -> None:
        """A finished or interrupted turn leaves no call outstanding."""
        with self._lock:
            self._issued.clear()


class BackgroundAgents:
    """Background subagents the owner started and has not yet been notified about.

    Only agent tasks count; a background shell or Monitor timer dies with the process rather than
    holding it open. Tasks the turn awaits, and tasks owned by a subagent, finish inside a turn. A
    finished agent still counts until the owner's next ``result``, since the owner wakes after the turn
    to act on it. An agent stops counting after max_age, so a lost notification cannot hold the turn open.
    """

    MAX_AGE_SECONDS = 1800.0

    def __init__(self, max_age: float = MAX_AGE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._running: dict[str, float] = {}
        self._finishing: float | None = None
        self._max_age = max_age
        self._clock = clock
        self._lock = threading.Lock()

    def observe(self, event: Mapping[str, Any]) -> None:
        if event.get("type") == "result":
            with self._lock:
                self._finishing = None
            return
        if event.get("type") != "system":
            return
        task_id = event.get("task_id")
        if not isinstance(task_id, str):
            return
        with self._lock:
            if event.get("subtype") == "task_started":
                if (event.get("task_type") == "local_agent"
                        and not (event.get("awaited") or event.get("owned_by_subagent") or event.get("ambient"))):
                    self._running[task_id] = self._clock()
            elif event.get("subtype") == "task_notification":
                if self._running.pop(task_id, None) is not None:
                    self._finishing = self._clock()

    def running(self) -> bool:
        now = self._clock()
        with self._lock:
            if self._finishing is not None and now - self._finishing < self._max_age:
                return True
            return any(now - started < self._max_age for started in self._running.values())


def is_unanswered_result(data: Mapping[str, Any], *, output_seen: bool, interrupting: bool) -> bool:
    """A `result` that answers no message: zero model turns, no text, nothing streamed, no interrupt sent.

    A resumed CLI emits one at startup when its session ended with a background task still running.
    """
    return (
        data.get("num_turns") == 0
        and not data.get("is_error")
        and not data.get("result")
        and not output_seen
        and not interrupting
    )


# Continuations home-base starts in a row after hard-limit stops before it asks a person.
MAX_LIMIT_RESUMES = 3
# Each git read of a bundle repository gives up after this many seconds; a failed read shows no progress.
PROGRESS_GIT_TIMEOUT = 20


def continues_after_limit(
    *, limit: str, review: bool, home_base_turn: bool, stop_outcome: str, resumes: int,
    progressed: Callable[[], bool],
) -> str | None:
    """What home-base does itself after a turn's stop: "continue", "no_progress", "exhausted", or None.

    A person's work turn stopped at the hard limit continues while it made visible progress, up to
    MAX_LIMIT_RESUMES continuations in a row (``resumes`` already ran); otherwise a person is needed.
    None means the turn never continues on its own (a review, a notice, peer, thread-message or forwarded
    turn, an inactivity stop, a process that may still be running).
    """
    if limit != "hard" or review or home_base_turn or stop_outcome == "still running":
        return None
    if resumes >= MAX_LIMIT_RESUMES:
        return "exhausted"
    return "continue" if progressed() else "no_progress"


def bundle_fingerprint(bundles: Iterable[Path], *, run=subprocess.run) -> dict[str, tuple]:
    """Each bundle repository's HEAD and a digest of its uncommitted changes, keyed by its path.

    A repository is the bundle itself or a direct child holding a ``.git``; one that git cannot read is
    recorded as unreadable, which never counts as progress.
    """
    found: dict[str, tuple] = {}
    for bundle in bundles:
        try:
            children = sorted(child for child in Path(bundle).iterdir() if child.is_dir())
        except OSError:
            continue
        for repo in [Path(bundle), *children]:
            if (repo / ".git").exists():
                found[str(repo)] = _repo_state(repo, run)
    return found


def _repo_state(repo: Path, run) -> tuple:
    def git(*args: str) -> bytes:
        return run(["git", "-C", str(repo), *args], capture_output=True, check=True,
                   timeout=PROGRESS_GIT_TIMEOUT).stdout

    try:
        head = git("rev-parse", "HEAD").strip()
        digest = hashlib.sha256(git("diff", "HEAD", "--no-ext-diff", "--no-textconv", "--binary"))
        for name in sorted(filter(None, git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0"))):
            try:
                stat = os.stat(repo / os.fsdecode(name))
                digest.update(b"\0" + name + f":{stat.st_size}:{stat.st_mtime_ns}".encode())
            except OSError:
                digest.update(b"\0" + name)
    except (OSError, subprocess.SubprocessError):
        return ("unreadable",)
    return (head, digest.hexdigest())


def bundle_progressed(before: Mapping[str, tuple], after: Mapping[str, tuple]) -> bool:
    """HEAD moved or the uncommitted changes changed in a repository read both times, or one appeared.

    A repository that appeared is a bundle the turn created or claimed; one unreadable either time is no
    evidence either way.
    """
    for repo, state in after.items():
        if state == ("unreadable",):
            continue
        if repo not in before:
            return True
        if before[repo] != ("unreadable",) and before[repo] != state:
            return True
    return False


def stop_timed_out_session(session: Any, interrupt) -> str:
    """Silence a timed-out turn before interrupting it.

    The Slack request handler may stop waiting before the long-lived provider
    process exits. Clearing the callback first prevents that orphaned turn from
    posting late output after the timeout has been reported.
    """
    session._on_text = None
    session.pre_tool_text.clear()
    return interrupt(session)
