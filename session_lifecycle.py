"""Pure selection rules for live Claude session lifecycle management."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

# The same bounded, no-symlink read the quick lane uses on worktree files.
from cargo_chief_safety import _read_head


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
# One fingerprint pass over every bundle stops at whichever limit comes first; a pass cut short is no evidence.
PROGRESS_DEADLINE = 10.0
PROGRESS_MAX_REPOS = 16
PROGRESS_MAX_ENTRIES = 100_000
# What a pass that ran out of budget returns in place of its repositories; it is never progress.
PROGRESS_INCOMPLETE = "\0incomplete"
# Directories a progress walk never enters: git's own data, and dependency and build output.
PROGRESS_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".gradle", "build", "target", "dist", "out", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".tox", ".next", ".idea", ".cache", ".direnv", ".terraform", ".angular",
    ".nx", ".turbo", ".parcel-cache", "coverage", "htmlcov", ".ruff_cache", ".aws-sam", "cdk.out", ".serverless",
})
_SMALL_FILE_BYTES = 512
_PACKED_REFS_BYTES = 8 << 20
_HEAD_REF = re.compile(r"ref: (refs/heads/[A-Za-z0-9._/@+-]+)")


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


class _OutOfBudget(Exception):
    pass


def bundle_fingerprint(bundles: Iterable[Path], *, root: Path, deadline: float = PROGRESS_DEADLINE,
                       clock: Callable[[], float] = time.monotonic) -> dict[str, tuple]:
    """Each bundle worktree's HEAD, branch ref, reflog and a stat walk of its files, keyed by path. Runs no git.

    The agent controls a worktree's config and attributes, so git there could run its programs
    (fsmonitor, filters, diff drivers) inside home-base: this only reads files, never through a symlink
    or a FIFO. A repository is a real (not symlinked) direct child of a bundle whose ``.git`` file names
    a worktree of a canonical clone in the workspace ``root`` or its ``repos/``; anything else is skipped. Listing past
    ``deadline`` seconds, PROGRESS_MAX_REPOS repositories or PROGRESS_MAX_ENTRIES entries returns
    {PROGRESS_INCOMPLETE: ()}; a walk cut short or unreadable records its digest as None (no evidence),
    keeping the HEAD, ref and reflog it read.
    """
    stop = clock() + deadline
    budget = [PROGRESS_MAX_ENTRIES]
    found: dict[str, tuple] = {}
    try:
        worktrees = []
        for bundle in bundles:
            worktrees.extend(_bundle_worktrees(Path(bundle), Path(root), stop, budget, clock))
            if len(worktrees) > PROGRESS_MAX_REPOS:
                raise _OutOfBudget
    except _OutOfBudget:
        return {PROGRESS_INCOMPLETE: ()}
    for repo, gitdir in worktrees:
        found[str(repo)] = (*_worktree_refs(repo, gitdir), _walk_digest(repo, stop, budget, clock),
                            _touched_ns(repo, gitdir))
    return found


def _charge(stop: float, budget: list[int], clock) -> None:
    budget[0] -= 1
    if budget[0] < 0 or clock() > stop:
        raise _OutOfBudget


def _bundle_worktrees(bundle: Path, root: Path, stop: float, budget: list[int],
                      clock) -> list[tuple[Path, Path]]:
    try:
        if bundle.is_symlink() or not bundle.is_dir():
            return []
        resolved_root = Path(os.path.realpath(root))
        canonical = {resolved_root, resolved_root / "repos"}
        with os.scandir(bundle) as entries:
            children = []
            for entry in entries:
                _charge(stop, budget, clock)
                if entry.is_dir(follow_symlinks=False):
                    children.append(Path(entry.path))
    except (OSError, ValueError):
        return []
    worktrees = []
    for child in sorted(children):
        gitfile = _read_head(child / ".git", _SMALL_FILE_BYTES).strip()
        if not gitfile.startswith("gitdir: "):
            continue
        try:
            gitdir = Path(gitfile[len("gitdir: "):].strip())
            gitdir = Path(os.path.realpath(gitdir if gitdir.is_absolute() else child / gitdir))
            # <root>[/repos]/<repo>/.git/worktrees/<name>: a worktree of a canonical clone, nothing else.
            if (gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git"
                    and gitdir.parent.parent.parent.parent in canonical and gitdir.is_dir()):
                worktrees.append((child, gitdir))
        except (OSError, ValueError):
            continue
    return worktrees


def _worktree_refs(repo: Path, gitdir: Path) -> tuple[str, str, str]:
    """The worktree's HEAD, the commit its branch names, and its reflog's size and mtime."""
    head = _read_head(gitdir / "HEAD", _SMALL_FILE_BYTES).strip()
    target = head
    match = _HEAD_REF.fullmatch(head)
    if match and ".." not in match.group(1).split("/"):
        common = gitdir.parent.parent
        ref = common / match.group(1)
        try:
            # A symlink anywhere under the clone's .git would lead the read outside it.
            inside = os.path.realpath(ref) == os.path.join(str(common), *match.group(1).split("/"))
        except (OSError, ValueError):
            inside = False
        target = (_read_head(ref, _SMALL_FILE_BYTES).strip() if inside else "") or _packed_ref(common, match.group(1))
    try:
        log = os.lstat(gitdir / "logs" / "HEAD")
        reflog = f"{log.st_size}:{log.st_mtime_ns}"
    except (OSError, ValueError):
        reflog = ""
    return head, target, reflog


def _packed_ref(common: Path, ref: str) -> str:
    for line in _read_head(common / "packed-refs", _PACKED_REFS_BYTES).splitlines():
        if line.endswith(" " + ref):
            return line.split(" ", 1)[0]
    return ""


def _touched_ns(repo: Path, gitdir: Path) -> int:
    """When the worktree was created or last moved HEAD: its ``.git`` file's or its reflog's mtime."""
    latest = 0
    for path in (repo / ".git", gitdir / "logs" / "HEAD"):
        try:
            latest = max(latest, os.lstat(path).st_mtime_ns)
        except (OSError, ValueError):
            pass
    return latest


def _walk_digest(repo: Path, stop: float, budget: list[int], clock) -> str | None:
    """An order-independent digest of every file's path, size and mtime under ``repo``, or None.

    Each directory is opened without following a symlink and checked against the inode it was listed
    with, so a directory swapped for a symlink mid-walk ends the walk instead of leaving the worktree.
    Running out of budget or any read error gives None: no evidence either way.
    """
    try:
        top = os.lstat(repo)
    except (OSError, ValueError):
        return None
    total = 0
    pending = [("", str(repo), top.st_dev, top.st_ino)]
    try:
        while pending:
            prefix, path, device, inode = pending.pop()
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (device, inode):
                    return None
                with os.scandir(fd) as entries:
                    for entry in entries:
                        _charge(stop, budget, clock)
                        info = entry.stat(follow_symlinks=False)
                        name = prefix + entry.name
                        if stat.S_ISDIR(info.st_mode):
                            if entry.name not in PROGRESS_SKIP_DIRS:
                                pending.append((name + "/", os.path.join(path, entry.name), info.st_dev, info.st_ino))
                            continue
                        record = f"{name}\0{info.st_size}:{info.st_mtime_ns}".encode("utf-8", "surrogateescape")
                        total = (total + int.from_bytes(hashlib.sha256(record).digest()[:16], "big")) % (1 << 128)
            finally:
                os.close(fd)
    except (_OutOfBudget, OSError, ValueError):
        return None
    return f"{total:032x}"


def bundle_progressed(before: Mapping[str, tuple], after: Mapping[str, tuple], *, since_ns: int) -> bool:
    """A worktree read both times changed, or one with no baseline was touched at or after ``since_ns``.

    HEAD, the branch's commit or the reflog moving is progress on its own; the file walk counts only
    when both walks finished. A worktree with no baseline (a bundle the turn created or claimed) counts
    when it was created or committed to during the turn; merely claiming an existing bundle does not.
    A listing that ran out of budget is no evidence.
    """
    if PROGRESS_INCOMPLETE in before or PROGRESS_INCOMPLETE in after:
        return False
    for repo, state in after.items():
        previous = before.get(repo)
        if previous is None:
            if state[-1] >= since_ns:
                return True
        elif previous[:3] != state[:3]:
            return True
        elif None not in (previous[3], state[3]) and previous[3] != state[3]:
            return True
    return False


class BackgroundFingerprint:
    """A bundle_fingerprint pass on a daemon thread, so neither a turn start nor a stop waits past a deadline."""

    def __init__(self, bundles: Iterable[Path], **kwargs):
        self._bundles = list(bundles)
        self._result: dict[str, tuple] | None = {} if not self._bundles else None
        self._thread = None
        if self._bundles:
            self._thread = threading.Thread(target=self._run, args=(kwargs,), daemon=True,
                                            name="progress-fingerprint")
            self._thread.start()

    def _run(self, kwargs) -> None:
        try:
            self._result = bundle_fingerprint(self._bundles, **kwargs)
        except Exception:
            self._result = {PROGRESS_INCOMPLETE: ()}

    def result(self, timeout: float = PROGRESS_DEADLINE) -> dict[str, tuple]:
        """The pass, or an incomplete one if it is not ready within ``timeout`` seconds."""
        if self._thread is not None:
            self._thread.join(max(0.0, timeout))
        return self._result if self._result is not None else {PROGRESS_INCOMPLETE: ()}


def stop_timed_out_session(session: Any, interrupt) -> str:
    """Silence a timed-out turn before interrupting it.

    The Slack request handler may stop waiting before the long-lived provider
    process exits. Clearing the callback first prevents that orphaned turn from
    posting late output after the timeout has been reported.
    """
    session._on_text = None
    session.pre_tool_text.clear()
    return interrupt(session)
