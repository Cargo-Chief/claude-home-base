"""A durable record of person turns in flight, so a restart resumes them instead of dropping them.

Every person turn (and every message waiting for one) is written here when it arrives and removed
when ``process_message_async`` returns. A restart kills the process without running that cleanup,
so whatever is left at startup is work the restart interrupted. ``plan_recovery`` turns those leftovers
into one action per thread: resume the running turn, re-deliver messages that never ran, or park.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

# The event keys kept for a re-delivery; nothing else from Slack's payload is stored.
EVENT_KEYS = ("type", "user", "channel", "channel_type", "thread_ts", "ts", "text", "files")
# A message that never ran is re-delivered at most this many times across restarts.
MAX_REDELIVERIES = 2


class TurnJournal:
    """Thread-safe, file-backed journal of person turns; every change is written atomically."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}

    def start(self) -> list[dict]:
        """What the previous run left behind. Each stays recorded until the turn that replaces it starts
        (``add(..., replaces=)``) or it is removed, so a second restart before then finds it again."""
        with self._lock:
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                previous = [entry for entry in data.get("entries", []) if _valid(entry)]
            except (FileNotFoundError, json.JSONDecodeError, AttributeError, TypeError):
                previous = []
            self._entries = {entry["id"]: entry for entry in previous}
            self._write()
            return [json.loads(json.dumps(entry)) for entry in previous]

    def add(self, event: dict, *, handoff_from: str | None = None, attempt: int = 0,
            replaces: str | None = None) -> str:
        entry_id = uuid.uuid4().hex
        entry = {
            "id": entry_id,
            "event": {key: event[key] for key in EVENT_KEYS if key in event},
            "channel": event.get("channel", ""),
            "thread_ts": event.get("thread_ts") or event.get("ts") or "",
            "handoff_from": handoff_from,
            "attempt": attempt,
            "state": "waiting",
            "status_ts": None,
            "added_at": time.time(),
        }
        with self._lock:
            self._entries[entry_id] = entry
            self._entries.pop(replaces or "", None)
            self._write()
        return entry_id

    def mark_running(self, entry_id: str | None) -> None:
        with self._lock:
            entry = self._entries.get(entry_id or "")
            if entry is not None and entry["state"] != "running":
                entry["state"] = "running"
                self._write()

    def set_status(self, channel: str, thread_ts: str, status_ts: str | None) -> None:
        """Remember the live status line of the turn running in that thread, to mark it after a restart."""
        if not status_ts:
            return
        with self._lock:
            for entry in self._entries.values():
                if entry["state"] == "running" and entry["channel"] == channel and entry["thread_ts"] == thread_ts:
                    entry["status_ts"] = status_ts
                    self._write()
                    return

    def remove(self, entry_id: str | None) -> None:
        with self._lock:
            if self._entries.pop(entry_id or "", None) is not None:
                self._write()

    def _write(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.writing")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "entries": list(self._entries.values())}, handle)
        os.replace(tmp, self._path)


def _valid(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str) and bool(entry["id"])
        and isinstance(entry.get("event"), dict)
        and isinstance(entry.get("channel"), str) and bool(entry["channel"])
        and isinstance(entry.get("thread_ts"), str) and bool(entry["thread_ts"])
        and isinstance(entry.get("attempt"), int)
        and entry.get("state") in ("waiting", "running")
    )


def plan_recovery(entries: list[dict], has_session) -> list[dict]:
    """One plan per thread, in arrival order.

    A plan has the thread's stale status lines, then exactly one of: ``park`` (its running turn was
    already a recovery, so a person decides), or an optional ``resume`` entry (a running turn whose
    session is saved) followed by ``redeliver`` entries (messages that never ran, or a running turn
    with no saved session to resume, re-delivered as sent). ``dropped`` counts messages over the
    re-delivery cap. ``entries`` is everything the thread left, for removing what nothing replaces.
    """
    threads: dict[tuple[str, str], list[dict]] = {}
    for entry in sorted(entries, key=lambda item: (_ts(item), item.get("added_at", 0))):
        threads.setdefault((entry["channel"], entry["thread_ts"]), []).append(entry)
    plans = []
    for (channel, thread_ts), group in threads.items():
        plan = {
            "channel": channel, "thread_ts": thread_ts,
            "status": [entry["status_ts"] for entry in group if entry.get("status_ts")],
            "park": False, "resume": None, "redeliver": [], "dropped": 0, "entries": group,
        }
        running = [entry for entry in group if entry["state"] == "running"]
        waiting = [entry for entry in group if entry["state"] == "waiting"]
        if any(entry["attempt"] > 0 for entry in running):
            plan["park"] = True
            plans.append(plan)
            continue
        if running:
            if has_session(thread_ts):
                plan["resume"] = running[-1]
            else:
                waiting = running + waiting
        for entry in waiting:
            if entry["attempt"] >= MAX_REDELIVERIES:
                plan["dropped"] += 1
            else:
                plan["redeliver"].append(entry)
        plans.append(plan)
    return plans


def _ts(entry: dict) -> float:
    try:
        return float(entry["event"].get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0
