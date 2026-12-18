"""The daily team-status post: draft validation, review binding and rendering.

The model writes a structured draft and a separate review pass writes a verdict bound to that
draft's hash. Only the harness renders and posts, so mentions and links are never model text.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from cargo_chief_safety import (
    PARKING_DISPOSITION_LINE,
    PARKING_STATUS_LINE,
    PARKING_TARGET_MAX_BYTES,
    BUNDLE_NAME,
    SafetyError,
    _owned_by_this_agent,
    _validated_bundle_path,
    thread_workspace_key,
)
from openai_fallback import is_claude_limit_notice
from thread_handoff import slack_escape


DRAFT_SCHEMA = "daily-status/v3"
REVIEW_SCHEMA = "daily-status-review/v1"
SECTIONS = (
    ("yesterday", "What I did"),
    ("finished", "Finished"),
    ("working_on", "Working on now"),
    ("idle", "Open, idle"),
    ("epics", "Epic status"),
    ("blocked", "Blocked"),
    ("waiting_on_operator", "Waiting on"),
)
MAX_ITEMS = 10
MAX_TEXT = 240
MAX_LINKS = 3
MAX_FILE_BYTES = 64 * 1024
CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]+")
CHANNEL_OR_DM_RE = re.compile(r"[CGD][A-Z0-9]{2,20}")  # the bound cargo_chief_safety uses for permalinks
USER_ID_RE = re.compile(r"[UW][A-Z0-9]+")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Slack auto-links a URL in plain text, so item text carries none; links go in the links list.
TEXT_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|mailto|slack):|\bwww\.")
LINK_RULES = (
    (re.compile(r"https://github\.com/Cargo-Chief/([A-Za-z0-9._-]+)/pull/(\d+)"), lambda m: f"{m[1]}#{m[2]}"),
    (re.compile(r"https://cargochief\.atlassian\.net/browse/(CN-\d+)"), lambda m: m[1]),
    (re.compile(r"https://cargochief\.slack\.com/archives/[CGD][A-Z0-9]+/p\d{16}"), lambda m: "thread"),
)
UNAVAILABLE_TEXT = "Daily status unavailable today: the status job did not produce a draft."
THREAD_LINK_SECTIONS = ("blocked", "waiting_on_operator")
# Rendered only when it has items: most days no worked ticket sits under an epic.
OPTIONAL_SECTIONS = ("epics",)
NO_THREAD_NOTE = "(no thread link)"
SLACK_WORKSPACE_URL = "https://cargochief.slack.com"
THREAD_WORK_DIR = ("work", "home-base")
THREAD_TS_RE = re.compile(r"(\d{10})\.(\d{6})")
THREAD_URL_RE = re.compile(r"https://cargochief\.slack\.com/archives/")
# "Working on now" means a thread ran a turn this recently; anything older posts as idle.
ACTIVE_WINDOW_SECONDS = 24 * 3600
# One line per turn, Claude or Codex; bundle and stop bookkeeping never writes these.
TURN_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (?:FALLBACK_)?INTERACTION \|.*?\| CHANNEL:([^ |]+) \| THREAD:([^ |]+) \|"
)
DEFAULT_AUDIT_LOG = Path.home() / ".local" / "state" / "cargo-chief" / "home-base" / "logs" / "audit.log"
AUDIT_BACKUPS = 3  # bot.py rotates audit.log with backupCount=3
WITHHELD_TEXT = "Daily status withheld today: its privacy check did not clear the draft."
LIMIT_TEXT = "Daily status unavailable today: Claude usage limit reached."
MODEL_OUTPUTS = ("author.out", "review.out", "revise.out", "review-2.out")  # each pass's CLI stdout, written by the status job
PARKED_TEXT = "Parked; its thread says what it waits on"
PARKED_MORE_TEXT = "{} more parked threads, oldest updates, not listed"
PARKED_STATUS_TEXT = "Status: blocked; Disposition: parked"
# Planted state files must not be able to flood the post.
MAX_PARKED_ADDED = MAX_ITEMS


class StatusError(ValueError):
    """A draft, review or configuration that must not be posted."""


@dataclass(frozen=True)
class StatusConfig:
    channel: str
    mention_user: str


def configured_team_status(env: Mapping[str, str] | None = None) -> StatusConfig:
    values = os.environ if env is None else env
    channel = values.get("TEAM_STATUS_CHANNEL_ID", "").strip()
    mention = values.get("TEAM_STATUS_MENTION_USER_ID", "").strip()
    if not CHANNEL_ID_RE.fullmatch(channel):
        raise StatusError("TEAM_STATUS_CHANNEL_ID must be a Slack channel ID beginning with C or G")
    if mention and not USER_ID_RE.fullmatch(mention):
        raise StatusError("TEAM_STATUS_MENTION_USER_ID must be a Slack user ID beginning with U or W")
    return StatusConfig(channel, mention)


def post_request_is_exact(argv: list[str]) -> bool:
    """The post capability is exactly one flag and one run directory."""
    return len(argv) == 2 and argv[0] == "--post-daily-status" and not argv[1].startswith("-")


def validate_run_dir(raw: str, workspace_root: Path) -> Path:
    """A run directory is work/daily-status/<date> under the workspace root, never a symlink."""
    base = (workspace_root / "work" / "daily-status").resolve()
    path = Path(raw)
    if not path.is_absolute() or path.is_symlink():
        raise StatusError("run directory must be an absolute, non-symlink path")
    resolved = path.resolve()
    if resolved.parent != base or not DATE_RE.fullmatch(resolved.name) or not resolved.is_dir():
        raise StatusError("run directory must be work/daily-status/<YYYY-MM-DD>")
    return resolved


def _read_json(path: Path) -> tuple[dict, bytes]:
    if path.is_symlink() or not path.is_file():
        raise StatusError(f"{path.name} is missing or not a regular file")
    raw = path.read_bytes()
    if len(raw) > MAX_FILE_BYTES:
        raise StatusError(f"{path.name} is too large")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StatusError(f"{path.name} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise StatusError(f"{path.name} must be a JSON object")
    return data, raw


def _link_label(url: str) -> str:
    for pattern, label in LINK_RULES:
        match = pattern.fullmatch(url)
        if match:
            return label(match)
    raise StatusError("a link is not a Cargo-Chief PR, CN ticket or Slack thread URL")


def validate_draft(data: dict, *, date: str) -> dict[str, list[dict]]:
    if data.get("schema") != DRAFT_SCHEMA:
        raise StatusError(f"draft schema is not {DRAFT_SCHEMA}")
    if data.get("date") != date:
        raise StatusError("draft date does not match the run")
    covers = data.get("covers")
    if not isinstance(covers, str) or not covers.strip() or len(covers) > 60 or "\n" in covers:
        raise StatusError("draft covers must be a short single line")
    sections = data.get("sections")
    if not isinstance(sections, dict) or set(sections) != {key for key, _ in SECTIONS}:
        raise StatusError(f"draft sections must be exactly the {len(SECTIONS)} status sections")
    clean: dict[str, list[dict]] = {}
    for key, _ in SECTIONS:
        items = sections[key]
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise StatusError(f"section {key} must be a list of at most {MAX_ITEMS} items")
        clean[key] = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {"text", "links"}:
                raise StatusError(f"section {key} has an item that is not {{text, links}}")
            text = item.get("text")
            links = item.get("links", [])
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT or "\n" in text:
                raise StatusError(f"section {key} has an empty, multi-line or overlong item")
            if TEXT_URL_RE.search(text):
                raise StatusError(f"section {key} has a URL in its text")
            if not isinstance(links, list) or len(links) > MAX_LINKS or not all(isinstance(u, str) for u in links):
                raise StatusError(f"section {key} has more than {MAX_LINKS} links or a non-string link")
            for url in links:
                _link_label(url)
            clean[key].append({"text": text.strip(), "links": links})
    return clean


def validate_review(data: dict, draft_raw: bytes) -> bool:
    """True when the review clears this exact draft; False when it withholds it."""
    if data.get("schema") != REVIEW_SCHEMA:
        raise StatusError("review schema is not daily-status-review/v1")
    if data.get("draft_sha256") != hashlib.sha256(draft_raw).hexdigest():
        raise StatusError("review is not bound to this draft")
    verdict = data.get("verdict")
    if verdict not in ("clear", "withhold"):
        raise StatusError("review verdict must be clear or withhold")
    return verdict == "clear"


def sort_by_activity(sections: dict[str, list[dict]], threads: list[dict]) -> dict[str, list[dict]]:
    """Keep in "Working on now" only items linking a thread active in the window; idle the rest.

    The harness decides this from thread state, not the model, so open-but-untouched work cannot
    read as in progress. Idle items get the date their linked thread last ran a turn.
    """
    by_link = {t["permalink"]: t for t in threads}
    out = {key: list(items) for key, items in sections.items()}
    working, idle = [], []
    for item in sections["working_on"]:
        linked = [by_link[u] for u in item["links"] if u in by_link]
        (working if any(t.get("active") for t in linked) else idle).append(item)
    out["working_on"] = working
    out["idle"] = []
    for item in idle + sections["idle"]:
        turns = [by_link[u]["last_turn"] for u in item["links"] if u in by_link and by_link[u]["last_turn"]]
        if turns:
            note = f"last worked {max(turns)[:10]}"
        elif any(THREAD_URL_RE.match(u) for u in item["links"]):
            note = "no recent turn"
        else:
            note = "no thread linked"
        out["idle"].append({**item, "note": note})
    return out


def add_parked(sections: dict[str, list[dict]], threads: list[dict]) -> dict[str, list[dict]]:
    """List under "Blocked" every parked thread the draft linked from neither Blocked nor Waiting on.

    The parking record decides, not the model: a thread whose TASK.md, or its bundle's, records
    parked work is listed whatever the draft says. Added items carry fixed text and the thread link.
    """
    linked = {url for key in THREAD_LINK_SECTIONS for item in sections[key] for url in item["links"]}
    missing = []
    for thread in threads:
        if thread.get("parked") and thread["permalink"] not in linked:
            linked.add(thread["permalink"])
            missing.append(thread)
    if not missing:
        return sections
    added = [{"text": PARKED_TEXT, "links": [t["permalink"]]} for t in missing[:MAX_PARKED_ADDED]]
    if len(missing) > MAX_PARKED_ADDED:
        added.append({"text": PARKED_MORE_TEXT.format(len(missing) - MAX_PARKED_ADDED), "links": [], "count_only": True})
    return {**sections, "blocked": sections["blocked"] + added}


def render(covers: str, sections: dict[str, list[dict]], mention_user: str) -> str:
    lines = [f"*Daily status* (covers {slack_escape(covers.strip())})"]
    for key, title in SECTIONS:
        if key == "waiting_on_operator":
            title = f"Waiting on <@{mention_user}>" if mention_user and sections[key] else "Waiting on you"
        if key in OPTIONAL_SECTIONS and not sections[key]:
            continue
        lines.append("")
        lines.append(f"*{title}*")
        if not sections[key]:
            lines.append("• nothing")
        for item in sections[key]:
            links = " ".join(f"<{url}|{_link_label(url)}>" for url in item["links"])
            line = f"• {slack_escape(item['text'])}" + (f" ({links})" if links else "")
            if item.get("note"):
                line += f" ({item['note']})"
            if key in THREAD_LINK_SECTIONS and not item.get("count_only") and not any(
                    THREAD_URL_RE.match(url) for url in item["links"]):
                line += f" {NO_THREAD_NOTE}"
            lines.append(line)
    return "\n".join(lines)


def _hit_usage_limit(run_dir: Path) -> bool:
    """Whether a model pass stopped on a Claude usage-limit notice."""
    for name in MODEL_OUTPUTS:
        path = run_dir / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - MAX_FILE_BYTES))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        if is_claude_limit_notice(text):
            return True
    return False


def build_post(
    run_dir: Path, mention_user: str, *, audit_log: Path | None = None, now: float | None = None,
) -> tuple[str, str]:
    """Return (outcome, text) for a run directory: posted, withheld or unavailable.

    Activity comes from the harness audit log, outside the workspace, never from threads.json.
    """
    draft_path = run_dir / "draft.json"
    if not draft_path.exists():
        return "unavailable", LIMIT_TEXT if _hit_usage_limit(run_dir) else UNAVAILABLE_TEXT
    try:
        draft, draft_raw = _read_json(draft_path)
        sections = validate_draft(draft, date=run_dir.name)
        if not (run_dir / "review.json").exists() and _hit_usage_limit(run_dir):
            return "unavailable", LIMIT_TEXT
        review, _ = _read_json(run_dir / "review.json")
        cleared = validate_review(review, draft_raw)
    except StatusError:
        return "withheld", WITHHELD_TEXT
    if not cleared:
        return "withheld", WITHHELD_TEXT
    workspace_root = run_dir.parent.parent.parent  # run_dir is <root>/work/daily-status/<date>
    try:
        threads = thread_index(workspace_root, audit_log=audit_log, now=now)
    except Exception as exc:  # the post must still go out; it then shows the draft's own sorting
        print(f"daily status: thread index skipped: {type(exc).__name__}", file=sys.stderr)
        return "posted", render(draft["covers"], sections, mention_user)
    try:
        sections = sort_by_activity(sections, threads)
    except Exception as exc:
        print(f"daily status: activity check skipped: {type(exc).__name__}", file=sys.stderr)
    try:
        sections = add_parked(sections, threads)
    except Exception as exc:
        print(f"daily status: parked check skipped: {type(exc).__name__}", file=sys.stderr)
    return "posted", render(draft["covers"], sections, mention_user)


def thread_permalink(channel: str, thread: str) -> str | None:
    match = THREAD_TS_RE.fullmatch(thread or "")
    if not CHANNEL_OR_DM_RE.fullmatch(channel or "") or not match:
        return None
    return f"{SLACK_WORKSPACE_URL}/archives/{channel}/p{match[1]}{match[2]}"


def _task_record(directory: Path | None) -> tuple[str, bool]:
    """A TASK.md's first status line, and whether it is a parking record."""
    if directory is None:
        return "", False
    task = directory / "TASK.md"
    try:
        # The harness's parking check reads the whole file up to this size and refuses larger ones.
        if task.is_symlink() or not task.is_file() or task.stat().st_size > PARKING_TARGET_MAX_BYTES:
            return "", False
        raw = task.read_bytes()
    except OSError:
        return "", False
    try:
        strict = raw.decode("utf-8")  # the harness reads a parking record as strict UTF-8
    except UnicodeDecodeError:
        strict = ""
    if PARKING_STATUS_LINE.search(strict) and PARKING_DISPOSITION_LINE.search(strict):
        return PARKED_STATUS_TEXT, True
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines()[:80]:
        if line.lower().lstrip("*# -").startswith("status:"):
            return line.strip()[:160], False
    return "", False


def _bundle_dirs(workspace_root: Path, bundle: object) -> tuple[Path | None, Path | None]:
    """(where the bundle's sessions ran, the live bundle if it still exists and is safe).

    `state.json` stores the bare bundle name. A torn-down bundle keeps its path for transcripts only.
    """
    try:
        live = _validated_bundle_path(workspace_root, bundle)
    except (SafetyError, OSError):
        live = None
    if live:
        return live, live
    if isinstance(bundle, str) and BUNDLE_NAME.fullmatch(bundle):
        return workspace_root / "worktrees" / bundle, None
    return None, None


def _thread_task(thread_dir: Path, bundle_dir: Path | None) -> tuple[str, bool]:
    """The thread's status and whether it is parked: a thread may park in its own TASK.md or its bundle's.

    Otherwise a live bundle's status line comes first; it is the record a bound thread maintains.
    """
    own, own_parked = _task_record(thread_dir)
    bundled, bundle_parked = _task_record(bundle_dir)
    if own_parked or bundle_parked:
        return PARKED_STATUS_TEXT, True
    return bundled or own, False


def last_turns(audit_log: Path) -> dict[str, float]:
    """Thread permalink -> time of its latest turn, from the audit log and its rotated copies."""
    turns: dict[str, float] = {}
    for path in [audit_log] + [audit_log.with_name(f"{audit_log.name}.{n}") for n in range(1, AUDIT_BACKUPS + 1)]:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            match = TURN_LINE_RE.match(line)
            if not match:
                continue
            permalink = thread_permalink(match[2], match[3])
            try:
                at = time.mktime(time.strptime(match[1], "%Y-%m-%d %H:%M:%S"))
            except (ValueError, OverflowError):
                continue
            if permalink and at > turns.get(permalink, 0.0):
                turns[permalink] = at
    return turns


def thread_index(
    workspace_root: Path, *, audit_log: Path | None = None, now: float | None = None,
) -> list[dict]:
    """Every live Slack thread workspace of this principal, newest first, with its permalink.

    The status job hands this to the author pass so items can link the thread they live in;
    transcripts alone carry no thread id. `active` means the audit log shows a turn in that
    thread within ACTIVE_WINDOW_SECONDS of `now`.
    """
    now = time.time() if now is None else now
    workspace_root = workspace_root.resolve()  # sessions start in resolved paths, and transcripts are named by them
    turns = last_turns(audit_log or DEFAULT_AUDIT_LOG)
    base = workspace_root.joinpath(*THREAD_WORK_DIR)
    threads = []
    if not base.is_dir():
        return threads
    for state_file in base.glob("*/state.json"):
        try:
            if state_file.is_symlink() or state_file.parent.is_symlink() or not _owned_by_this_agent(state_file):
                continue
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):  # one bad file costs one thread, not the index
            continue
        if not isinstance(state, dict):
            continue
        channel, thread = str(state.get("channel", "")), str(state.get("thread", ""))
        permalink = thread_permalink(channel, thread)
        # The harness names each workspace by its key; any other directory is not a thread it made.
        if not permalink or state_file.parent.name != thread_workspace_key(channel, thread):
            continue
        bundle_path, live_bundle = _bundle_dirs(workspace_root, state.get("bundle"))
        # A session runs in the bundle bound when it started, else in the thread workspace; it keeps that
        # directory, so one thread's transcripts can sit under either.
        cwds = [d for d in (bundle_path, state_file.parent) if d]
        task_status, parked = _thread_task(state_file.parent, live_bundle)
        try:
            updated = min(float(state.get("updated_at") or state_file.stat().st_mtime), now)
            updated_text = time.strftime("%Y-%m-%d %H:%M", time.localtime(updated))
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if not math.isfinite(updated):
            continue
        turn = turns.get(permalink)
        threads.append((updated, {
            "permalink": permalink,
            "updated": updated_text,
            "last_turn": time.strftime("%Y-%m-%d %H:%M", time.localtime(turn)) if turn else "",
            "active": turn is not None and now - turn <= ACTIVE_WINDOW_SECONDS,
            "bundle": bundle_path.name if bundle_path else "",
            "task_status": task_status,
            "parked": parked,
            "transcript_dirs": ["~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(d)) for d in cwds],
        }))
    threads.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in threads]


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "threads":
        print("usage: daily_status.py threads <workspace root> <output json>", file=sys.stderr)
        return 2
    out = Path(argv[2])
    out.write_text(json.dumps(thread_index(Path(argv[1])), indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
