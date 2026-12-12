#!/usr/bin/env python3
"""Revive one agent's launchd bot service when it has no PID. Kickstarts only; never kills anything."""

from __future__ import annotations

import argparse
import datetime
import errno
import fcntl
import json
import logging
import logging.handlers
import os
import pwd
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

AGENT_RE = re.compile(r"[a-z][a-z0-9-]*")
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
DOMAIN_RE = re.compile(r"system|gui/[0-9]+|user/[0-9]+")
PID_RE = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)
LAUNCHCTL = "/bin/launchctl"
SERVICE_NOT_FOUND = 113
LAUNCHCTL_TIMEOUT = 10
ALERT_TIMEOUT = 45
UNKNOWN_TICKS_BEFORE_ALERT = 3
LOG_MAX_BYTES = 256 * 1024

RUNNING = "running"
DOWN = "down"
UNLOADED = "unloaded"
UNKNOWN = "unknown"

logger = logging.getLogger("bot-watchdog")


class TickTimeout(Exception):
    pass


@dataclass
class Config:
    agent: str
    label: str
    domain: str
    state_dir: Path
    log_dir: Path
    alert_command: List[str]
    agent_home: Path
    root: Path
    agent_uid: Optional[int] = None
    agent_gid: Optional[int] = None
    max_kickstarts: int = 6
    alert_cooldown: int = 3600
    recheck_seconds: int = 20
    tick_ceiling: int = 150
    dry_run: bool = False

    @property
    def target(self) -> str:
        return f"{self.domain}/{self.label}"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "tick.lock"

    @property
    def escalation_file(self) -> Path:
        return self.log_dir / f"bot-watchdog.{self.agent}.escalation.log"


@dataclass
class Deps:
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    euid: Callable[[], int] = os.geteuid
    escalate: Optional[Callable[[str], None]] = None


def fresh_state(day: str) -> dict:
    return {"day": day, "kickstarts": 0, "incident": None, "last_alert_at": 0, "unknown_ticks": 0}


def local_day(now: float) -> str:
    return datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def load_state(path: Path, day: str) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh_state(day)
    except (OSError, ValueError) as exc:
        logger.warning("state file unreadable (%s); starting fresh", type(exc).__name__)
        return fresh_state(day)
    if not isinstance(state, dict):
        logger.warning("state file is not an object; starting fresh")
        return fresh_state(day)
    clean = fresh_state(day)
    if state.get("day") == day and isinstance(state.get("kickstarts"), int) and state["kickstarts"] >= 0:
        clean["kickstarts"] = state["kickstarts"]
    incident = state.get("incident")
    if isinstance(incident, dict) and isinstance(incident.get("since"), (int, float)):
        clean["incident"] = {"since": incident["since"], "alerted": bool(incident.get("alerted"))}
    if isinstance(state.get("last_alert_at"), (int, float)):
        clean["last_alert_at"] = state["last_alert_at"]
    if isinstance(state.get("unknown_ticks"), int) and state["unknown_ticks"] >= 0:
        clean["unknown_ticks"] = state["unknown_ticks"]
    return clean


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def probe(cfg: Config, deps: Deps) -> Tuple[str, Optional[int]]:
    """Return (status, pid) for the service from `launchctl print`."""
    try:
        result = deps.run(
            [LAUNCHCTL, "print", cfg.target],
            capture_output=True, text=True, timeout=LAUNCHCTL_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("launchctl print %s timed out after %ss", cfg.target, LAUNCHCTL_TIMEOUT)
        return UNKNOWN, None
    except OSError as exc:
        logger.warning("launchctl print %s could not run (%s)", cfg.target, type(exc).__name__)
        return UNKNOWN, None
    if result.returncode == SERVICE_NOT_FOUND:
        return UNLOADED, None
    if result.returncode != 0:
        logger.warning("launchctl print %s exited %s", cfg.target, result.returncode)
        return UNKNOWN, None
    match = PID_RE.search(result.stdout or "")
    if match:
        return RUNNING, int(match.group(1))
    return DOWN, None


def kickstart(cfg: Config, deps: Deps) -> bool:
    # No -k: a kickstart only starts a stopped service and never signals a running one.
    try:
        result = deps.run(
            [LAUNCHCTL, "kickstart", cfg.target],
            capture_output=True, text=True, timeout=LAUNCHCTL_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("launchctl kickstart %s timed out after %ss", cfg.target, LAUNCHCTL_TIMEOUT)
        return False
    except OSError as exc:
        logger.warning("launchctl kickstart %s could not run (%s)", cfg.target, type(exc).__name__)
        return False
    if result.returncode != 0:
        logger.warning("launchctl kickstart %s exited %s", cfg.target, result.returncode)
        return False
    return True


def send_alert(cfg: Config, deps: Deps) -> bool:
    """Run the privacy-safe status command as the agent; True only when it reports delivery."""
    kwargs = {}
    if deps.euid() == 0:
        if cfg.agent_uid is None or cfg.agent_gid is None:
            logger.warning("refusing to run the alert as root without the agent's uid and gid")
            return False
        kwargs = {"user": cfg.agent_uid, "group": cfg.agent_gid, "extra_groups": []}
    elif cfg.agent_uid is not None and deps.euid() != cfg.agent_uid:
        logger.warning("alert must run as root or as %s", cfg.agent)
        return False
    env = {
        "HOME": str(cfg.agent_home),
        "USER": cfg.agent,
        "LOGNAME": cfg.agent,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "CARGO_CHIEF_ROOT": str(cfg.root),
    }
    try:
        result = deps.run(
            # cwd is the passwd home: chdir happens before the uid drop, so it must not be agent-chosen.
            cfg.alert_command, cwd=str(cfg.agent_home), env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=ALERT_TIMEOUT, check=False, **kwargs,
        )
    except subprocess.TimeoutExpired:
        logger.warning("alert command timed out after %ss", ALERT_TIMEOUT)
        return False
    except OSError as exc:
        # Includes a missing venv or bot.py: the path is resolved only after the uid drop.
        logger.warning("alert command could not run (%s)", type(exc).__name__)
        return False
    # Output is not logged: the command's errors may quote configuration.
    if result.returncode != 0:
        logger.warning("alert command exited %s", result.returncode)
        return False
    return True


def write_escalation(cfg: Config, line: str) -> None:
    cfg.escalation_file.parent.mkdir(parents=True, exist_ok=True)
    if cfg.escalation_file.exists() and cfg.escalation_file.stat().st_size > LOG_MAX_BYTES:
        os.replace(cfg.escalation_file, cfg.escalation_file.with_name(cfg.escalation_file.name + ".1"))
    with open(cfg.escalation_file, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def maybe_alert(cfg: Config, deps: Deps, state: dict, reason: str, now: float) -> str:
    incident = state["incident"]
    if incident["alerted"]:
        return "already_alerted"
    if now - state["last_alert_at"] < cfg.alert_cooldown:
        logger.info("alert for %s (%s) held by cooldown", cfg.target, reason)
        return "cooldown"
    if cfg.dry_run:
        logger.info("dry run: would alert for %s (%s)", cfg.target, reason)
        return "dry_run"
    delivered = send_alert(cfg, deps)
    incident["alerted"] = True
    state["last_alert_at"] = now
    stamp = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
    outcome = "status posted" if delivered else "STATUS NOT POSTED; operator must check this file"
    line = f"{stamp} {cfg.target}: {reason}; {outcome}"
    try:
        (deps.escalate or (lambda text: write_escalation(cfg, text)))(line)
    except OSError as exc:
        logger.error("escalation file write failed (%s)", type(exc).__name__)
    logger.warning("ALERT %s: %s (%s)", cfg.target, reason, outcome)
    return "alerted" if delivered else "escalated"


def wait_for_pid(cfg: Config, deps: Deps) -> Tuple[str, Optional[int]]:
    status, pid = UNKNOWN, None
    deadline = deps.monotonic() + cfg.recheck_seconds
    for _ in range(max(1, cfg.recheck_seconds // 2)):
        deps.sleep(2)
        status, pid = probe(cfg, deps)
        if status == RUNNING or deps.monotonic() >= deadline:
            break
    return status, pid


def tick(cfg: Config, deps: Deps, state: dict) -> str:
    """One check; mutates state and returns what happened."""
    now = deps.now()
    day = local_day(now)
    if state["day"] != day:
        state["day"] = day
        state["kickstarts"] = 0
    status, pid = probe(cfg, deps)
    if status != UNKNOWN:
        state["unknown_ticks"] = 0
    if status == RUNNING:
        if state["incident"] is not None:
            logger.info("%s is running again (pid %s); incident closed", cfg.target, pid)
            state["incident"] = None
        return "running"
    if status == UNKNOWN:
        state["unknown_ticks"] += 1
        if state["unknown_ticks"] < UNKNOWN_TICKS_BEFORE_ALERT:
            return "unknown"
        if state["incident"] is None:
            state["incident"] = {"since": now, "alerted": False}
        return maybe_alert(cfg, deps, state, f"launchctl could not report the service for {state['unknown_ticks']} ticks", now)
    if state["incident"] is None:
        state["incident"] = {"since": now, "alerted": False}
    if status == UNLOADED:
        logger.warning("%s is not loaded in launchd; a kickstart cannot start it", cfg.target)
        return maybe_alert(cfg, deps, state, "service is not loaded in launchd", now)
    logger.warning("%s has no PID", cfg.target)
    if state["kickstarts"] >= cfg.max_kickstarts:
        logger.warning("daily kickstart cap (%s) reached for %s", cfg.max_kickstarts, cfg.target)
        return maybe_alert(cfg, deps, state, f"down and the daily kickstart cap of {cfg.max_kickstarts} is reached", now)
    if cfg.dry_run:
        logger.info("dry run: would kickstart %s", cfg.target)
        return "dry_run"
    state["kickstarts"] += 1
    # Counted before the kickstart, so a tick that dies mid-revive still uses up its attempt.
    save_state(cfg.state_file, state)
    logger.info("kickstarting %s (attempt %s of %s today)", cfg.target, state["kickstarts"], cfg.max_kickstarts)
    kickstart(cfg, deps)
    status, pid = wait_for_pid(cfg, deps)
    if status == RUNNING:
        logger.info("%s revived (pid %s)", cfg.target, pid)
        state["incident"] = None
        return "revived"
    if status == UNKNOWN:
        logger.warning("could not re-check %s after the kickstart", cfg.target)
        return "unknown"
    logger.warning("%s still has no PID after kickstart", cfg.target)
    return maybe_alert(cfg, deps, state, "kickstart did not bring the service back", now)


def acquire_lock(path: Path):
    """Return an open, flocked file, or None when another tick holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return handle


def run_once(cfg: Config, deps: Deps) -> int:
    lock = acquire_lock(cfg.lock_file)
    if lock is None:
        logger.info("previous tick still running; skipping")
        return 0

    def on_alarm(_signum, _frame):
        raise TickTimeout()

    previous = signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(cfg.tick_ceiling)
    try:
        state = load_state(cfg.state_file, local_day(deps.now()))
        outcome = tick(cfg, deps, state)
        if cfg.dry_run:
            logger.info("dry run outcome for %s: %s", cfg.target, outcome)
        else:
            save_state(cfg.state_file, state)
        return 0
    except TickTimeout:
        logger.error("tick exceeded its %ss ceiling; abandoned", cfg.tick_ceiling)
        stamp = datetime.datetime.fromtimestamp(deps.now()).strftime("%Y-%m-%d %H:%M:%S")
        try:
            (deps.escalate or (lambda text: write_escalation(cfg, text)))(
                f"{stamp} {cfg.target}: watchdog tick abandoned after {cfg.tick_ceiling}s; operator must check the service")
        except OSError as exc:
            logger.error("escalation file write failed (%s)", type(exc).__name__)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        lock.close()


def configure_logging(cfg: Config) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        cfg.log_dir / f"bot-watchdog.{cfg.agent}.log", maxBytes=LOG_MAX_BYTES, backupCount=1,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def build_config(argv: List[str]) -> Config:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True, help="the agent's Unix account, e.g. ned")
    parser.add_argument("--label", required=True, help="the bot's launchd label, e.g. com.cargochief.ned")
    parser.add_argument("--domain", default="system", help="launchd domain holding the label (default: system)")
    parser.add_argument("--root", help="the agent's CARGO_CHIEF_ROOT (default: ~agent/Code/cargo_chief)")
    parser.add_argument("--state-dir", help="default: /var/db/cargo-chief/bot-watchdog/<agent>")
    parser.add_argument("--log-dir", default="/var/log/cargo-chief")
    parser.add_argument("--max-kickstarts", type=positive, default=6, help="per local day (default 6)")
    parser.add_argument("--alert-cooldown", type=positive, default=3600, help="seconds between alerts")
    parser.add_argument("--recheck-seconds", type=positive, default=20)
    parser.add_argument("--tick-ceiling", type=positive, default=150)
    parser.add_argument("--dry-run", action="store_true", help="probe and log only; no kickstart, alert or state.json write")
    args = parser.parse_args(argv)
    if not AGENT_RE.fullmatch(args.agent):
        parser.error("--agent must be a lowercase account name")
    if not LABEL_RE.fullmatch(args.label):
        parser.error("--label has unexpected characters")
    if not DOMAIN_RE.fullmatch(args.domain):
        parser.error("--domain must be system, gui/<uid> or user/<uid>")
    # Worst case: probe, kickstart, the recheck window plus one overrunning probe, then the alert.
    if args.recheck_seconds + 3 * LAUNCHCTL_TIMEOUT + ALERT_TIMEOUT >= args.tick_ceiling:
        parser.error("--tick-ceiling must exceed the recheck window plus every subprocess timeout")
    try:
        account = pwd.getpwnam(args.agent)
    except KeyError:
        parser.error(f"no such account: {args.agent}")
    home = Path(account.pw_dir)
    root = Path(args.root) if args.root else home / "Code/cargo_chief"
    return Config(
        agent=args.agent,
        label=args.label,
        domain=args.domain,
        state_dir=Path(args.state_dir) if args.state_dir else Path("/var/db/cargo-chief/bot-watchdog") / args.agent,
        log_dir=Path(args.log_dir),
        alert_command=[
            str(home / ".local/share/cargo-chief/home-base-venv/bin/python"),
            str(root / "claude-home-base/bot.py"),
            "--request-reboot-status",
        ],
        agent_home=home,
        root=root,
        agent_uid=account.pw_uid,
        agent_gid=account.pw_gid,
        max_kickstarts=args.max_kickstarts,
        alert_cooldown=args.alert_cooldown,
        recheck_seconds=args.recheck_seconds,
        tick_ceiling=args.tick_ceiling,
        dry_run=args.dry_run,
    )


def main(argv: Optional[List[str]] = None) -> int:
    os.umask(0o077)
    cfg = build_config(sys.argv[1:] if argv is None else argv)
    configure_logging(cfg)
    if cfg.dry_run:
        logger.addHandler(logging.StreamHandler(sys.stdout))
    return run_once(cfg, Deps())


if __name__ == "__main__":
    sys.exit(main())
