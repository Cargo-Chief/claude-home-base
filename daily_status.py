"""The daily team-status post: draft validation, review binding and rendering.

The model writes a structured draft and a separate review pass writes a verdict bound to that
draft's hash. Only the harness renders and posts, so mentions and links are never model text.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import cargo_chief_safety
from cargo_chief_safety import SafetyError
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
# The harness accepts a parking record anywhere in a 1 MiB TASK.md, so read all of it.
TASK_MAX_BYTES = 1024 * 1024
PLAN_MAX_BYTES = 1024 * 1024
PLAN_PATH_MAX = 512
MODEL_CONFIG_FILE = Path(__file__).resolve().parent / "model-config.json"
CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]+")
CHANNEL_OR_DM_RE = re.compile(r"[CGD][A-Z0-9]+")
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
# Matched against normalised TASK.md lines; the parking contract writes Status: blocked and Disposition: parked.
BLOCKED_LINE_RE = re.compile(r"^(?:status:\s*(?:blocked|parked)|disposition:\s*parked)\b")
TASK_STATUS_LINES = 200
BACKSTOP_BLOCKED_TEXT = "Marked blocked in its task notes; not in today's summary"
DM_THREAD_URL_RE = re.compile(r"https://cargochief\.slack\.com/archives/D")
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


def ensure_blocked_threads(sections: dict[str, list[dict]], threads: list[dict]) -> dict[str, list[dict]]:
    """Add a fixed Blocked item for each blocked or parked thread the draft left out of Blocked and Waiting on.

    At most MAX_ITEMS are added, then one count line. A DM thread is never linked in the public post.
    """
    covered = {url for key in THREAD_LINK_SECTIONS for item in sections[key] for url in item["links"]}
    missing = []
    for thread in threads:
        permalink = thread["permalink"]
        if permalink in covered or not thread.get("blocked"):
            continue
        covered.add(permalink)
        missing.append(permalink)
    if not missing:
        return sections
    added = [
        {"text": BACKSTOP_BLOCKED_TEXT, "links": [] if DM_THREAD_URL_RE.match(url) else [url]}
        for url in missing[:MAX_ITEMS]
    ]
    if len(missing) > MAX_ITEMS:
        added.append({"text": f"{len(missing) - MAX_ITEMS} more blocked threads not listed", "links": []})
    return {**sections, "blocked": list(sections["blocked"]) + added}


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
            if key in THREAD_LINK_SECTIONS and not any(THREAD_URL_RE.match(url) for url in item["links"]):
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
    threads = None
    try:
        threads = thread_index(workspace_root, audit_log=audit_log, now=now)
        sections = sort_by_activity(sections, threads)
    except Exception as exc:  # the post must still go out; it then shows the draft's own sorting
        print(f"daily status: activity check skipped: {type(exc).__name__}", file=sys.stderr)
    if threads is not None:
        try:
            sections = ensure_blocked_threads(sections, threads)
        except Exception as exc:  # a failed backstop still posts the draft
            print(f"daily status: blocked check skipped: {type(exc).__name__}", file=sys.stderr)
    return "posted", render(draft["covers"], sections, mention_user)


def thread_permalink(channel: str, thread: str) -> str | None:
    match = THREAD_TS_RE.fullmatch(thread or "")
    if not CHANNEL_OR_DM_RE.fullmatch(channel or "") or not match:
        return None
    return f"{SLACK_WORKSPACE_URL}/archives/{channel}/p{match[1]}{match[2]}"


def _normalise_task_line(line: str) -> str:
    """A TASK.md line without list, heading, quote or bold markup, lowercased."""
    return line.strip().lstrip("-*#> ").replace("**", "").lower()


def _read_fd(fd: int, limit: int) -> bytes:
    """Up to limit + 1 bytes from a regular file's descriptor, so a caller can tell it was cut."""
    chunks, size = [], 0
    while size <= limit:
        chunk = os.read(fd, limit + 1 - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _task_lines(directory: Path) -> list[str]:
    """The lines of a directory's TASK.md (first TASK_MAX_BYTES), or [] when unreadable or not a regular file."""
    try:
        fd = os.open(directory / "TASK.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return []
        raw = _read_fd(fd, TASK_MAX_BYTES)
        whole = len(raw) <= TASK_MAX_BYTES
        return codecs.getincrementaldecoder("utf-8")().decode(raw[:TASK_MAX_BYTES], final=whole).splitlines()
    except (OSError, ValueError):
        return []
    finally:
        os.close(fd)


def _task_status(lines: list[str]) -> str:
    for line in lines[:TASK_STATUS_LINES]:
        if _normalise_task_line(line).startswith("status:"):
            return line.strip()[:160]
    return ""


def _task_blocked(lines: list[str]) -> bool:
    return any(BLOCKED_LINE_RE.match(_normalise_task_line(line)) for line in lines)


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


def thread_roots(workspace_root: Path, *, config_file: Path | None = None) -> list[Path]:
    """Every root model-config.json configures plus the job's workspace root, deduped by resolved path."""
    try:
        config = json.loads((config_file or MODEL_CONFIG_FILE).read_text(encoding="utf-8"))
        return cargo_chief_safety.agent_thread_roots(config, [Path(workspace_root)])
    except Exception:  # an unreadable config still scans the job's own root
        return [Path(workspace_root)]


def _read_plan(base: Path, parts: list[str]) -> str | None:
    """A plan's text, opening each part below base without following a symlink; None when unsafe or unreadable."""
    fds = []
    try:
        fds.append(os.open(base, os.O_RDONLY | os.O_DIRECTORY))
        for part in parts[:-1]:
            fds.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
        fds.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[-1]))
        info = os.fstat(fds[-1])
        if not stat.S_ISREG(info.st_mode) or info.st_size > PLAN_MAX_BYTES:
            return None
        raw = _read_fd(fds[-1], PLAN_MAX_BYTES)
        if len(raw) > PLAN_MAX_BYTES:
            return None
        return raw.decode("utf-8")
    except (OSError, ValueError):
        return None
    finally:
        for fd in fds:
            os.close(fd)


def plan_paused(root: Path, relative: object) -> bool:
    """Whether a thread's recorded docs-plan parking record still has readiness: paused.

    `relative` comes from state.json, which work sessions can write. It must follow the parking
    validator's rule, worktrees/<slug>/docs/plans/<one or more parts>.md, with no empty, "." or ".."
    part. The worktree copy is read when it is a regular file, else <root>/docs/plans/<same tail>.
    """
    if (not isinstance(relative, str) or not relative or len(relative) > PLAN_PATH_MAX
            or "\\" in relative or "\0" in relative or relative.startswith("/")):
        return False
    parts = relative.split("/")
    if parts[0] != "worktrees" or any(part in ("", ".", "..") for part in parts):
        return False
    if not cargo_chief_safety.docs_plan_parts_ok(parts[1:]):
        return False
    root = Path(root)
    # The validator resolves worktrees/ itself, so a symlinked worktrees directory is followed; nothing below it is.
    text = _read_plan(root / "worktrees", parts[1:])
    if text is None:
        text = _read_plan(root, ["docs", "plans", *parts[4:]])
    return text is not None and cargo_chief_safety.plan_frontmatter_paused(text)


def _transcript_dir(path: Path) -> str:
    return "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(path))


def _thread_entry(record, bound: dict[str, str], turns: dict[str, float], now: float):
    """(updated, entry) for one thread record, or None when it cannot be listed.

    `bound` maps every thread workspace key under the record's root, any principal's, to its bound bundle.
    """
    permalink = thread_permalink(record.channel, record.thread)
    if not permalink:
        return None
    workspace = record.state_file.parent
    try:
        updated = float(record.updated_at or record.state_file.stat().st_mtime)
        updated_text = time.strftime("%Y-%m-%d %H:%M", time.localtime(updated))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not math.isfinite(updated):
        return None

    def validated(name):
        try:
            return cargo_chief_safety._validated_bundle_path(record.root, name)
        except (SafetyError, OSError, RuntimeError, ValueError):
            return None

    # Current bundle first, then history newest first; a history bundle another thread now binds is its, not ours.
    current = record.bundle if isinstance(record.bundle, str) else None
    others = {name for key, name in bound.items() if key != workspace.name}
    names = []
    for name in ([current] if current else []) + list(reversed(record.bundles)):
        if not cargo_chief_safety.BUNDLE_NAME.fullmatch(name) or name in names:
            continue
        if name != current and name in others:
            continue
        names.append(name)
    bundle_path = validated(current) if current in names else None
    cwd = bundle_path or workspace
    # TASK.md directories in order: current bundle, live history bundles, then the thread workspace.
    task_dirs = [bundle_path] if bundle_path else []
    for name in names:
        path = bundle_path if name == current else validated(name)
        if path and path not in task_dirs:
            task_dirs.append(path)
    task_dirs.append(workspace)
    lines = _task_lines(cwd)
    blocked = (any(_task_blocked(lines if path == cwd else _task_lines(path)) for path in task_dirs)
               or plan_paused(record.root, record.parked_plan))
    transcripts = []
    for path in [cwd, workspace] + [record.root / "worktrees" / name for name in names]:
        directory = _transcript_dir(path)
        if directory not in transcripts:
            transcripts.append(directory)
    turn = turns.get(permalink)
    return updated, {
        "permalink": permalink,
        "updated": updated_text,
        "last_turn": time.strftime("%Y-%m-%d %H:%M", time.localtime(turn)) if turn else "",
        "active": turn is not None and now - turn <= ACTIVE_WINDOW_SECONDS,
        "bundle": bundle_path.name if bundle_path else "",
        "task_status": _task_status(lines),
        "blocked": blocked,
        "transcript_dirs": transcripts,
    }


def _merge_entries(newer: dict, older: dict) -> dict:
    """One thread listed under several roots: the newest entry's fields, blocked if either is, every transcript dir."""
    transcripts = list(newer["transcript_dirs"])
    transcripts += [path for path in older["transcript_dirs"] if path not in transcripts]
    return {**newer, "blocked": newer["blocked"] or older["blocked"], "transcript_dirs": transcripts}


def _bound_bundles(root: Path) -> dict[str, str]:
    try:
        return cargo_chief_safety._bound_bundles(root)
    except (OSError, ValueError):
        return {}


def thread_index(
    workspace_root: Path, *, audit_log: Path | None = None, now: float | None = None,
    roots: list[Path] | None = None,
) -> list[dict]:
    """Every live Slack thread workspace of this principal, newest first, with its permalink.

    Threads come from every root in `roots` (default `thread_roots(workspace_root)`); a thread found
    under several roots is listed once (`_merge_entries`). The status job hands this to the author
    pass so items can link the thread they live in; transcripts alone carry no thread id. `active`
    means the audit log shows a turn in that thread within ACTIVE_WINDOW_SECONDS of `now`.
    """
    now = time.time() if now is None else now
    turns = last_turns(audit_log or DEFAULT_AUDIT_LOG)
    records = cargo_chief_safety.agent_thread_records(thread_roots(workspace_root) if roots is None else roots)
    bound: dict[Path, dict[str, str]] = {}
    threads: dict[str, tuple[float, dict]] = {}
    for record in records:
        if record.root not in bound:
            bound[record.root] = _bound_bundles(record.root)
        try:
            listed = _thread_entry(record, bound[record.root], turns, now)
        except Exception as exc:  # one bad thread state never hides the rest
            print(f"daily status: thread skipped: {type(exc).__name__}", file=sys.stderr)
            continue
        if listed is None:
            continue
        permalink = listed[1]["permalink"]
        if permalink in threads:
            (old_at, old), (new_at, new) = threads[permalink], listed
            if new_at > old_at:
                listed = (new_at, _merge_entries(new, old))
            else:
                listed = (old_at, _merge_entries(old, new))
        threads[permalink] = listed
    ordered = sorted(threads.values(), key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in ordered]


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "threads":
        print("usage: daily_status.py threads <workspace root> <output json>", file=sys.stderr)
        return 2
    out = Path(argv[2])
    out.write_text(json.dumps(thread_index(Path(argv[1])), indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
