import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cargo_chief_safety  # noqa: E402
import daily_status  # noqa: E402
from daily_status import (  # noqa: E402
    BACKSTOP_BLOCKED_TEXT,
    LIMIT_TEXT,
    NO_THREAD_NOTE,
    UNAVAILABLE_TEXT,
    WITHHELD_TEXT,
    StatusError,
    build_post,
    configured_team_status,
    post_request_is_exact,
    plan_paused,
    thread_index,
    thread_permalink,
    thread_roots,
    validate_run_dir,
)


def _draft(**sections):
    base = {key: [] for key in ("yesterday", "finished", "working_on", "idle", "epics", "blocked", "waiting_on_operator")}
    base.update(sections)
    return {"schema": "daily-status/v3", "date": "2026-11-26", "covers": "Wed Nov 25", "sections": base}


def _thread(root, channel, thread, *, updated_at=1, bundle=None, task=None, name=None, **extra):
    """A thread workspace under <root>/work/home-base, named by its thread key unless `name` is given."""
    path = root / "work" / "home-base" / (name or cargo_chief_safety.thread_workspace_key(channel, thread))
    path.mkdir(parents=True)
    state = {"channel": channel, "thread": thread, **extra}
    if updated_at is not None:
        state["updated_at"] = updated_at
    if bundle is not None:
        state["bundle"] = bundle
    (path / "state.json").write_text(json.dumps(state))
    if task is not None:
        (path / "TASK.md").write_text(task)
    return path


class _RunDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.run = self.root / "work" / "daily-status" / "2026-11-26"
        self.run.mkdir(parents=True)
        # Never read a real model-config.json beside daily_status.py.
        patcher = mock.patch.object(daily_status, "MODEL_CONFIG_FILE", self.root / "no-model-config.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, draft, verdict="clear", sha=None):
        raw = json.dumps(draft).encode()
        (self.run / "draft.json").write_bytes(raw)
        review = {
            "schema": "daily-status-review/v1",
            "draft_sha256": sha or hashlib.sha256(raw).hexdigest(),
            "verdict": verdict,
        }
        (self.run / "review.json").write_text(json.dumps(review))


class DailyStatusTest(_RunDirCase):
    def test_cleared_draft_renders_with_mention_and_labelled_links(self):
        self._write(_draft(
            finished=[{"text": "Lambda images readable <!channel>", "links": [
                "https://github.com/Cargo-Chief/mercury/pull/1240",
                "https://cargochief.atlassian.net/browse/CN-9745",
            ]}],
            waiting_on_operator=[{"text": "Kit PR needs approval", "links": [
                "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000000123456",
            ]}],
        ))
        outcome, text = build_post(self.run, "U8PP6NP8D")
        self.assertEqual(outcome, "posted")
        self.assertIn("<https://github.com/Cargo-Chief/mercury/pull/1240|mercury#1240>", text)
        self.assertIn("<https://cargochief.atlassian.net/browse/CN-9745|CN-9745>", text)
        self.assertIn("*Waiting on <@U8PP6NP8D>*", text)
        self.assertIn("&lt;!channel&gt;", text, "model text cannot broadcast")
        self.assertIn("*Blocked*\n• nothing", text)

    def test_epic_status_renders_only_when_present(self):
        self._write(_draft())
        _, text = build_post(self.run, "")
        self.assertNotIn("Epic status", text)
        self._write(_draft(epics=[{"text": "Workflow exclusions: 7 tickets, 1 Released, 5 Testing, 1 In Progress", "links": [
            "https://cargochief.atlassian.net/browse/CN-9634",
        ]}]))
        outcome, text = build_post(self.run, "")
        self.assertEqual(outcome, "posted")
        self.assertIn("*Epic status*\n• Workflow exclusions: 7 tickets", text)
        self.assertIn("<https://cargochief.atlassian.net/browse/CN-9634|CN-9634>", text)
        self.assertLess(text.index("*Open, idle*"), text.index("*Epic status*"))
        self.assertLess(text.index("*Epic status*"), text.index("*Blocked*"))

    def test_previous_schema_or_missing_epics_withholds(self):
        draft = _draft()
        self._write({**draft, "schema": "daily-status/v2"})
        self.assertEqual(build_post(self.run, "")[0], "withheld")
        del draft["sections"]["epics"]
        self._write(draft)
        self.assertEqual(build_post(self.run, "")[0], "withheld")

    def test_no_mention_when_nothing_waits(self):
        self._write(_draft())
        outcome, text = build_post(self.run, "U8PP6NP8D")
        self.assertEqual(outcome, "posted")
        self.assertNotIn("<@", text)

    def test_missing_draft_is_unavailable(self):
        self.assertEqual(build_post(self.run, ""), ("unavailable", UNAVAILABLE_TEXT))

    def test_usage_limit_is_named(self):
        limit = "You've hit your weekly limit · resets Nov 28 at 2am (America/Los_Angeles)\n"
        (self.run / "author.out").write_text(limit)
        self.assertEqual(build_post(self.run, ""), ("unavailable", LIMIT_TEXT))
        (self.run / "author.out").write_text("some other failure\n")
        self.assertEqual(build_post(self.run, ""), ("unavailable", UNAVAILABLE_TEXT))
        self._write(_draft())
        (self.run / "review.json").unlink()
        (self.run / "review.out").write_text(limit)
        self.assertEqual(build_post(self.run, ""), ("unavailable", LIMIT_TEXT))
        (self.run / "review.out").unlink()
        (self.run / "review-2.out").write_text(limit)
        self.assertEqual(build_post(self.run, ""), ("unavailable", LIMIT_TEXT))

    def test_withheld_verdict_missing_review_or_edited_draft_withhold(self):
        self._write(_draft(), verdict="withhold")
        self.assertEqual(build_post(self.run, ""), ("withheld", WITHHELD_TEXT))
        self._write(_draft(), sha="0" * 64)
        self.assertEqual(build_post(self.run, "")[0], "withheld")
        self._write(_draft())
        (self.run / "review.json").unlink()
        self.assertEqual(build_post(self.run, "")[0], "withheld")

    def test_invalid_drafts_withhold(self):
        bad = [
            _draft(finished=[{"text": "x", "links": ["https://evil.example/x"]}]),
            _draft(finished=[{"text": "two\nlines", "links": []}]),
            _draft(finished=[{"text": "see https://evil.example/x", "links": []}]),
            _draft(finished=[{"text": "see www.evil.example", "links": []}]),
            _draft(finished=[{"text": "x" * 241, "links": []}]),
            _draft(finished=[{"text": "x", "links": [], "extra": 1}]),
            _draft(finished=[{"text": "x"}] * 11),
            {**_draft(), "date": "2026-11-25"},
            {**_draft(), "sections": {"yesterday": []}},
            {**_draft(), "schema": "daily-status/v1"},
        ]
        for draft in bad:
            with self.subTest(draft=draft):
                self._write(draft)
                self.assertEqual(build_post(self.run, "")[0], "withheld")

    def test_run_dir_must_be_dated_dir_under_work(self):
        self.assertEqual(validate_run_dir(str(self.run), self.root), self.run)
        for raw in ("work/daily-status/2026-11-26", str(self.root / "work"), str(self.root / "work" / "daily-status" / "x")):
            with self.subTest(raw=raw), self.assertRaises(StatusError):
                validate_run_dir(raw, self.root)
        link = self.root / "work" / "daily-status" / "2026-11-27"
        link.symlink_to(self.run)
        with self.assertRaises(StatusError):
            validate_run_dir(str(link), self.root)

    def test_config_and_exact_args(self):
        self.assertEqual(configured_team_status({"TEAM_STATUS_CHANNEL_ID": "C8T4GCLMV"}).channel, "C8T4GCLMV")
        for env in ({}, {"TEAM_STATUS_CHANNEL_ID": "#team_status"},
                    {"TEAM_STATUS_CHANNEL_ID": "C1", "TEAM_STATUS_MENTION_USER_ID": "@kirk"}):
            with self.subTest(env=env), self.assertRaises(StatusError):
                configured_team_status(env)
        self.assertTrue(post_request_is_exact(["--post-daily-status", "/x"]))
        self.assertFalse(post_request_is_exact(["--post-daily-status", "/x", "--channel"]))
        self.assertFalse(post_request_is_exact(["--channel", "C1", "--post-daily-status", "/x"]))

    def test_blocked_and_waiting_items_without_a_thread_link_are_marked(self):
        thread = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000000123456"
        self._write(_draft(
            blocked=[{"text": "has thread", "links": [thread]}, {"text": "no thread", "links": []}],
            waiting_on_operator=[{"text": "pr only", "links": ["https://github.com/Cargo-Chief/c4/pull/1"]}],
            finished=[{"text": "finished item", "links": []}],
        ))
        _, text = build_post(self.run, "U8PP6NP8D")
        self.assertIn("has thread (<" + thread + "|thread>)\n", text)
        self.assertIn("• no thread (no thread link)", text)
        self.assertIn("pr only (<https://github.com/Cargo-Chief/c4/pull/1|c4#1>) (no thread link)", text)
        self.assertIn("• finished item\n", text)

    def test_thread_index_lists_live_threads_with_permalinks(self):
        bundle = self.root / "worktrees" / "CN-1-x"
        bundle.mkdir(parents=True)
        (bundle / "TASK.md").write_text("# CN-1\n\nStatus: blocked\nDisposition: parked\n")
        _thread(self.root, "C0BTN8L6G7P", "1764000000.123456", updated_at=2, bundle="CN-1-x")
        _thread(self.root, "D0BTVV3EKFW", "1764000001.000001", updated_at=1)
        _thread(self.root, "#bad", "1764000002.000002")
        (self.root / "work" / "home-base" / "d").mkdir()
        (self.root / "work" / "home-base" / "d" / "state.json").write_text("not json")
        threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual([t["permalink"] for t in threads], [
            "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000000123456",
            "https://cargochief.slack.com/archives/D0BTVV3EKFW/p1764000001000001",
        ])
        self.assertEqual(threads[0]["bundle"], "CN-1-x")
        self.assertEqual(threads[0]["task_status"], "Status: blocked")
        self.assertEqual([t["blocked"] for t in threads], [True, False])
        expected = "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(bundle.resolve()))
        self.assertEqual(threads[0]["transcript_dirs"][0], expected)
        self.assertIsNone(thread_permalink("C1", "not-a-ts"))
        self.assertEqual([t["active"] for t in threads], [False, False], "no audit turns, no activity")
        self.assertEqual(thread_index(self.root / "missing", audit_log=self.root / "no-audit.log"), [])

    def test_thread_index_falls_back_to_the_thread_workspace_for_a_bad_bundle(self):
        (self.root / "worktrees" / "CN-2-nontask").mkdir(parents=True)
        outside = self.root / "elsewhere" / "CN-3-y"
        outside.mkdir(parents=True)
        (outside / "TASK.md").write_text("Status: blocked\n")
        cases = {
            "a": "CN-9-missing",
            "b": "CN-2-nontask",
            "c": str(outside),
            "d": None,
            "e": 7,
        }
        dirs = {}
        for n, (name, bundle) in enumerate(cases.items()):
            dirs[name] = _thread(
                self.root, "C0BTN8L6G7P", f"176400000{n}.000001", updated_at=10 - n, bundle=bundle,
                task=f"Status: thread {name}\n",
            )
        threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual(len(threads), 5)
        for name, thread in zip(cases, threads):
            self.assertEqual(thread["bundle"], "", name)
            self.assertEqual(thread["task_status"], f"Status: thread {name}", name)
            self.assertFalse(thread["blocked"], name)
            expected = "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(dirs[name]))
            # A well-formed bundle name is listed for its transcripts even when the bundle is unusable.
            named = [str(self.root / "worktrees" / cases[name])] if name in ("a", "b") else []
            self.assertEqual(thread["transcript_dirs"], [expected] + [
                "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", path) for path in named
            ], name)

    def test_task_status_finds_bold_spellings_within_200_lines(self):
        _thread(self.root, "C0BTN8L6G7P", "1764000000.000001", task="# T\n" + "x\n" * 150 + "**Status**: blocked here\n")
        [thread] = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual(thread["task_status"], "**Status**: blocked here")

    def test_thread_index_skips_mismatched_and_undecodable_state(self):
        _thread(self.root, "C0BTN8L6G7P", "1764000000.000001", name="not-the-key")
        bad = _thread(self.root, "C0BTN8L6G7P", "1764000001.000001")
        (bad / "state.json").write_bytes(b'{"channel": "C0BTN8L6G7P", "thread": "1764000001.000001", "x": "\xff\xfe"}')
        _thread(self.root, "C0BTN8L6G7P", "1764000002.000001")
        threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual([t["permalink"] for t in threads], [thread_permalink("C0BTN8L6G7P", "1764000002.000001")])

    def test_thread_index_skips_state_owned_by_another_principal(self):
        theirs = _thread(self.root, "C0BTN8L6G7P", "1764000000.000001")
        _thread(self.root, "C0BTN8L6G7P", "1764000001.000001")
        real = cargo_chief_safety._owned_by_this_agent
        with mock.patch.object(
            cargo_chief_safety, "_owned_by_this_agent",
            side_effect=lambda path: path.parent.name != theirs.name and real(path),
        ):
            threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual([t["permalink"] for t in threads], [thread_permalink("C0BTN8L6G7P", "1764000001.000001")])

    def test_bundle_resolution_errors_never_stop_the_scan(self):
        for name in ("CN-1-denied", "CN-2-ok"):
            (self.root / "worktrees" / name).mkdir(parents=True)
            (self.root / "worktrees" / name / "TASK.md").write_text("Status: blocked\n")
        _thread(self.root, "C0BTN8L6G7P", "1764000000.000001", updated_at=2, bundle="CN-1-denied", task="Status: mine\n")
        _thread(self.root, "C0BTN8L6G7P", "1764000001.000001", updated_at=1, bundle="CN-2-ok")
        real = cargo_chief_safety._validated_bundle_path

        def resolve(root, bundle):
            if bundle == "CN-1-denied":
                raise PermissionError("denied")
            return real(root, bundle)

        with mock.patch.object(cargo_chief_safety, "_validated_bundle_path", side_effect=resolve):
            threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual([(t["bundle"], t["task_status"]) for t in threads], [
            ("", "Status: mine"), ("CN-2-ok", "Status: blocked"),
        ])

    def test_missing_updated_at_falls_back_to_the_state_file_time(self):
        path = _thread(self.root, "C0BTN8L6G7P", "1764000000.000001", updated_at=None)
        os.utime(path / "state.json", (1764000000, 1764000000))
        [thread] = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual(thread["updated"], time.strftime("%Y-%m-%d %H:%M", time.localtime(1764000000)))


class WorkingOnActivityTest(_RunDirCase):
    """Only work whose thread ran a turn, per the audit log, in the last 24 hours is "Working on now"."""

    NOW = time.mktime(time.strptime("2026-11-30 06:00:00", "%Y-%m-%d %H:%M:%S"))
    ACTIVE = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764590000000001"
    STALE = "https://cargochief.slack.com/archives/D0CCG463AJD/p1764300000000002"
    BUMPED = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764400000000003"
    PRUNED = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1763000000000004"
    TICKET = "https://cargochief.atlassian.net/browse/CN-9730"

    def setUp(self):
        super().setUp()
        self.dirs = {}
        for name, channel, ts in (
            ("a", "C0BTN8L6G7P", "1764590000.000001"),
            ("b", "D0CCG463AJD", "1764300000.000002"),
            ("c", "C0BTN8L6G7P", "1764400000.000003"),
        ):
            # updated_at is recent for all three: bundle bookkeeping bumps it without a turn.
            self.dirs[name] = _thread(self.root, channel, ts, updated_at=self.NOW - 60)
        self.audit = self.root / "logs" / "audit.log"
        self.audit.parent.mkdir()
        self.audit.write_text(
            "2026-11-29 22:00:00 | INTERACTION | USER:U1 | CHANNEL:C0BTN8L6G7P | THREAD:1764590000.000001 | MSG_LEN:5\n"
            "2026-11-26 10:00:00 | PROACTIVE_CHANNEL | CHANNEL:C0BTN8L6G7P | THREAD:1764400000.000003 | MSG_LEN:5\n"
        )
        (self.root / "logs" / "audit.log.1").write_text(
            "2026-11-27 16:32:00 | FALLBACK_INTERACTION | PROVIDER:openai | MODEL:m | EFFORT:e | USER:U1 "
            "| CHANNEL:D0CCG463AJD | THREAD:1764300000.000002 | SESSION:s | RESP_BLOCKS:1 | DURATION:1.0s\n"
        )

    def _post(self):
        return build_post(self.run, "", audit_log=self.audit, now=self.NOW)

    def _sections(self, text):
        return text.split("*Open, idle*")

    def test_only_items_with_a_recent_turn_stay_working(self):
        self._write(_draft(working_on=[
            {"text": "active work", "links": [self.ACTIVE, self.TICKET]},
            {"text": "stale work", "links": [self.STALE, self.TICKET]},
            {"text": "bumped only", "links": [self.BUMPED]},
            {"text": "ticket only", "links": [self.TICKET]},
        ]))
        outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        working, idle = self._sections(text)
        self.assertIn("active work", working)
        for demoted in ("stale work", "bumped only", "ticket only"):
            self.assertNotIn(demoted, working)
        self.assertIn("stale work", idle)
        self.assertIn("(last worked 2026-11-27)", idle, "rotated audit copies count")
        self.assertIn("bumped only (<" + self.BUMPED + "|thread>) (no recent turn)", idle)
        self.assertIn("ticket only (<" + self.TICKET + "|CN-9730>) (no thread linked)", idle)

    def test_pruned_thread_is_no_recent_turn(self):
        self._write(_draft(idle=[{"text": "old work", "links": [self.PRUNED]}]))
        _, text = self._post()
        self.assertIn("old work (<" + self.PRUNED + "|thread>) (no recent turn)", text)

    def test_drafted_idle_items_are_kept_and_nothing_is_dropped(self):
        stale = [{"text": f"stale {i}", "links": [self.STALE]} for i in range(10)]
        self._write(_draft(working_on=stale, idle=stale))
        _, text = self._post()
        working, idle = self._sections(text)
        self.assertIn("*Working on now*\n• nothing", working)
        self.assertEqual(idle.count("• stale"), 20)

    def test_threads_json_and_state_json_cannot_claim_activity(self):
        (self.run / "threads.json").write_text(json.dumps([{"permalink": self.STALE, "active": True}]))
        self._write(_draft(working_on=[{"text": "stale work", "links": [self.STALE]}]))
        _, text = self._post()
        self.assertIn("stale work", self._sections(text)[1])

    def test_bad_thread_state_never_stops_the_post(self):
        base = self.root / "work" / "home-base"
        for name, raw in (("x", "null"), ("y", "[]")):
            (base / name).mkdir()
            (base / name / "state.json").write_text(raw)
        for thread, updated in (("1764000000.000001", "1e300"), ("1764000000.000002", '"nan"')):
            path = base / cargo_chief_safety.thread_workspace_key("C1", thread)
            path.mkdir()
            (path / "state.json").write_text(f'{{"channel": "C1", "thread": "{thread}", "updated_at": {updated}}}')
        self._write(_draft(working_on=[{"text": "active work", "links": [self.ACTIVE]}]))
        outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        self.assertIn("active work", self._sections(text)[0])

    # A thread whose task notes say blocked or parked always reaches the Blocked section.
    BACKSTOP = BACKSTOP_BLOCKED_TEXT

    def _status(self, name, line):
        (self.dirs[name] / "TASK.md").write_text(f"# Task\n\n{line}\n")

    def _blocked(self, text):
        return text.split("*Blocked*")[1].split("*Waiting on")[0]

    def test_blocked_and_parked_threads_left_out_of_the_draft_are_listed(self):
        self._status("a", "Status: blocked on review")
        self._status("c", "**Status:** parked")
        self._write(_draft(working_on=[{"text": "active work", "links": [self.ACTIVE]}]))
        outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        blocked = self._blocked(text)
        self.assertNotIn("• nothing", blocked)
        self.assertIn(f"• {self.BACKSTOP} (<{self.ACTIVE}|thread>)", blocked)
        self.assertIn(f"• {self.BACKSTOP} (<{self.BUMPED}|thread>)", blocked)
        self.assertNotIn("on review", text, "task notes never reach the post")

    def test_covered_or_unblocked_threads_are_not_added(self):
        self._status("a", "Status: blocked")
        self._status("b", "Status: blocked")
        self._status("c", "Status: in progress")
        self._write(_draft(
            working_on=[{"text": "bumped work", "links": [self.BUMPED]}],
            blocked=[{"text": "drafted block", "links": [self.ACTIVE]}],
            waiting_on_operator=[{"text": "needs you", "links": [self.STALE]}],
        ))
        _, text = self._post()
        self.assertNotIn(self.BACKSTOP, text)
        self.assertIn("drafted block", self._blocked(text))

    def test_an_idle_item_does_not_cover_a_blocked_thread(self):
        self._status("c", "Status: Blocked")
        self._write(_draft(
            blocked=[{"text": "drafted block", "links": [self.TICKET]}],
            idle=[{"text": "idle work", "links": [self.BUMPED]}],
        ))
        _, text = self._post()
        blocked = self._blocked(text)
        self.assertLess(blocked.index("drafted block"), blocked.index(self.BACKSTOP))
        self.assertIn(f"• {self.BACKSTOP} (<{self.BUMPED}|thread>)", blocked)

    def test_a_blocked_dm_thread_is_listed_without_its_link(self):
        self._status("b", "Status: blocked")
        self._write(_draft(idle=[{"text": "idle work", "links": [self.TICKET]}]))
        _, text = self._post()
        self.assertIn(f"• {self.BACKSTOP} {NO_THREAD_NOTE}", self._blocked(text))
        self.assertNotIn(self.STALE, text)
        self.assertNotIn("D0CCG463AJD", text)

    def test_the_backstop_survives_a_sort_failure(self):
        self._status("a", "Status: blocked")
        self._write(_draft(working_on=[{"text": "active work", "links": [self.ACTIVE]}]))
        err = io.StringIO()
        with mock.patch.object(daily_status, "sort_by_activity", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(err):
            outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        self.assertIn(f"• {self.BACKSTOP} (<{self.ACTIVE}|thread>)", self._blocked(text))
        self.assertIn("activity check skipped: RuntimeError", err.getvalue())

    def test_a_backstop_failure_still_posts_the_sorted_draft(self):
        self._write(_draft(working_on=[{"text": "stale work", "links": [self.STALE]}]))
        err = io.StringIO()
        with mock.patch.object(daily_status, "ensure_blocked_threads", side_effect=KeyError("x")), \
                contextlib.redirect_stderr(err):
            outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        self.assertIn("stale work", self._sections(text)[1])
        self.assertIn("daily status: blocked check skipped: KeyError", err.getvalue())


class BlockedBackstopTest(_RunDirCase):
    """Blocked means any Status: blocked/parked or Disposition: parked line in the thread's TASK.md."""

    def _post(self):
        return build_post(self.run, "", audit_log=self.root / "no-audit.log", now=0)

    def _blocked(self, text):
        return text.split("*Blocked*")[1].split("*Waiting on")[0]

    def test_template_status_line_then_parking_record_in_the_bundle(self):
        bundle = self.root / "worktrees" / "CN-5-parked"
        bundle.mkdir(parents=True)
        filler = "".join(f"- note {n}\n" for n in range(100))
        (bundle / "TASK.md").write_text(
            "# CN-5\n\n- **Status:** in progress\n\n" + filler + "Status: blocked\nDisposition: parked\n"
        )
        _thread(self.root, "C0BTN8L6G7P", "1764000000.000001", bundle="CN-5-parked")
        self._write(_draft())
        _, text = self._post()
        link = thread_permalink("C0BTN8L6G7P", "1764000000.000001")
        self.assertIn(f"• {BACKSTOP_BLOCKED_TEXT} (<{link}|thread>)", self._blocked(text))

    def test_parking_record_in_the_thread_workspace_of_a_bundle_thread(self):
        bundle = self.root / "worktrees" / "CN-6-split"
        bundle.mkdir(parents=True)
        (bundle / "TASK.md").write_text("# CN-6\n\n- **Status:** in progress\n")
        _thread(
            self.root, "C0BTN8L6G7P", "1764000000.000001", bundle="CN-6-split",
            task="Status: blocked\nDisposition: parked\n",
        )
        [thread] = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual((thread["bundle"], thread["task_status"]), ("CN-6-split", "- **Status:** in progress"))
        self._write(_draft())
        _, text = self._post()
        link = thread_permalink("C0BTN8L6G7P", "1764000000.000001")
        self.assertIn(f"• {BACKSTOP_BLOCKED_TEXT} (<{link}|thread>)", self._blocked(text))

    def test_status_spellings(self):
        cases = {
            "1764000000.000001": ("**Status**: blocked", True),
            "1764000001.000001": ("Disposition: parked", True),
            "1764000002.000001": ("## Status: parked", True),
            "1764000003.000001": ("> - Status: BLOCKED on a person", True),
            "1764000004.000001": ("Status: in progress", False),
            "1764000005.000001": ("Status: unblocked", False),
        }
        for ts, (line, _) in cases.items():
            _thread(self.root, "C0BTN8L6G7P", ts, task=f"# T\n\n{line}\n")
        self._write(_draft())
        _, text = self._post()
        blocked = self._blocked(text)
        for ts, (line, listed) in cases.items():
            with self.subTest(line=line):
                link = thread_permalink("C0BTN8L6G7P", ts)
                (self.assertIn if listed else self.assertNotIn)(link, blocked)

    def test_unreadable_task_notes_are_not_blocked(self):
        path = _thread(self.root, "C0BTN8L6G7P", "1764000000.000001")
        (path / "TASK.md").write_bytes(b"Status: blocked\n\xff\n")
        other = _thread(self.root, "C0BTN8L6G7P", "1764000001.000001")
        (other / "real.md").write_text("Status: blocked\n")
        (other / "TASK.md").symlink_to(other / "real.md")
        self._write(_draft())
        _, text = self._post()
        self.assertNotIn(BACKSTOP_BLOCKED_TEXT, text)

    def test_backstop_is_capped_with_a_count_line(self):
        for n in range(12):
            _thread(self.root, "C0BTN8L6G7P", f"17640000{n:02d}.000001", updated_at=100 - n, task="Status: blocked\n")
        self._write(_draft(blocked=[{"text": "drafted block", "links": []}]))
        outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        blocked = self._blocked(text)
        self.assertEqual(blocked.count(f"• {BACKSTOP_BLOCKED_TEXT} ("), 10)
        self.assertIn(f"• 2 more blocked threads not listed {NO_THREAD_NOTE}", blocked)
        self.assertLess(blocked.index("drafted block"), blocked.index(BACKSTOP_BLOCKED_TEXT))
        self.assertLess(blocked.index(BACKSTOP_BLOCKED_TEXT), blocked.index("2 more blocked"))
        for n in (10, 11):
            self.assertNotIn(thread_permalink("C0BTN8L6G7P", f"17640000{n:02d}.000001"), text, "least recent left out")


def _mangled(path):
    return "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(path))


def _room(root):
    return {
        "root": str(root), "permission_mode": "auto", "autonomous_overlay": "agent-kit/modes/autonomous.md",
        "private_escalation_channel": "D1", "backend": "claude", "model": "claude-opus-5-6",
        "effort": "high", "fallback": {"backend": "codex", "model": "gpt-6-sol", "effort": "high"},
    }


class ParkedThreadCoverageTest(_RunDirCase):
    """Parking records the status job must still see: large TASK.md, bundle history, docs plans, other roots."""

    TS = "1764000000.000001"

    def _bundle(self, name, task="# T\n\nStatus: in progress\n"):
        path = self.root / "worktrees" / name
        path.mkdir(parents=True)
        (path / "TASK.md").write_text(task)
        return path

    def _index(self, **kwargs):
        return thread_index(self.root, audit_log=self.root / "no-audit.log", **kwargs)

    def _plan(self, base, name="2026-12-01-CN-1-x-plan.md", readiness="paused"):
        plans = base / "docs" / "plans"
        plans.mkdir(parents=True, exist_ok=True)
        (plans / name).write_text(f"---\nstatus: draft\nreadiness: {readiness}\n---\n# Plan\n")
        return plans / name

    def test_parking_line_past_64_kib_is_found(self):
        filler = "x" * 100 + "\n"
        _thread(self.root, "C0BTN8L6G7P", self.TS, task="# T\n" + filler * 700 + "Status: blocked\n")
        [thread] = self._index()
        self.assertTrue(thread["blocked"])

    def test_released_bundle_is_still_read_from_history(self):
        old = self._bundle("CN-7-old", "Status: blocked\nDisposition: parked\n")
        workspace = _thread(self.root, "C0BTN8L6G7P", self.TS, bundles=["CN-7-old"])
        [thread] = self._index()
        self.assertTrue(thread["blocked"])
        self.assertEqual(thread["bundle"], "")
        self.assertEqual(thread["transcript_dirs"], [_mangled(workspace), _mangled(old)])

    def test_torn_down_bundle_is_skipped_but_its_transcripts_are_listed(self):
        current = self._bundle("CN-8-now")
        workspace = _thread(self.root, "C0BTN8L6G7P", self.TS, bundle="CN-8-now",
                            bundles=["CN-8-gone", "#bad", 7, "CN-8-now"])
        [thread] = self._index()
        self.assertFalse(thread["blocked"])
        self.assertEqual(thread["transcript_dirs"], [
            _mangled(current), _mangled(workspace), _mangled(self.root / "worktrees" / "CN-8-gone"),
        ])

    def test_bundle_another_thread_now_holds_is_not_shown_under_this_one(self):
        moved = self._bundle("CN-9-moved", "Status: blocked\n")
        _thread(self.root, "C0BTN8L6G7P", self.TS, updated_at=2, bundles=["CN-9-moved"])
        _thread(self.root, "C0BTN8L6G7P", "1764000001.000001", updated_at=1, bundle="CN-9-moved")
        source, target = self._index()
        self.assertFalse(source["blocked"])
        self.assertNotIn(_mangled(moved), source["transcript_dirs"])
        self.assertTrue(target["blocked"])

    def test_bad_history_value_never_raises(self):
        for n, value in enumerate(("CN-1-x", {"a": 1}, None, ["../../etc"], [["CN-1-x"]])):
            _thread(self.root, "C0BTN8L6G7P", f"176400000{n}.000001", bundles=value, parked_plan=value)
        self.assertEqual(len(self._index()), 5)

    def test_paused_docs_plan_in_the_worktree_blocks(self):
        self._plan(self.root / "worktrees" / "CN-1-docs")
        _thread(self.root, "C0BTN8L6G7P", self.TS,
                parked_plan="worktrees/CN-1-docs/docs/plans/2026-12-01-CN-1-x-plan.md")
        [thread] = self._index()
        self.assertTrue(thread["blocked"])

    def test_shared_docs_copy_is_read_once_the_worktree_is_gone(self):
        self._plan(self.root)
        relative = "worktrees/CN-1-docs/docs/plans/2026-12-01-CN-1-x-plan.md"
        self.assertTrue(plan_paused(self.root, relative))
        self._plan(self.root, readiness="shipped")
        self.assertFalse(plan_paused(self.root, relative))

    def test_worktree_copy_wins_over_the_shared_copy(self):
        self._plan(self.root, readiness="paused")
        self._plan(self.root / "worktrees" / "CN-1-docs", readiness="in-progress")
        self.assertFalse(plan_paused(self.root, "worktrees/CN-1-docs/docs/plans/2026-12-01-CN-1-x-plan.md"))

    def test_unpaused_missing_or_unsafe_plans_do_not_block(self):
        self._plan(self.root / "worktrees" / "CN-1-docs", readiness="in-progress")
        self._plan(self.root / "worktrees" / "CN-2-docs", name="paused.md")
        outside = self._plan(self.root / "elsewhere", name="link.md")
        linked = self.root / "worktrees" / "CN-3-docs" / "docs" / "plans"
        linked.mkdir(parents=True)
        (linked / "link.md").symlink_to(outside)
        big = self.root / "worktrees" / "CN-4-docs" / "docs" / "plans"
        big.mkdir(parents=True)
        (big / "big.md").write_text("---\nreadiness: paused\n---\n" + "x" * (1024 * 1024))
        for relative in (
            "worktrees/CN-1-docs/docs/plans/2026-12-01-CN-1-x-plan.md",
            "worktrees/CN-9-docs/docs/plans/missing.md",
            "worktrees/CN-2-docs/docs/plans/../plans/paused.md",
            "worktrees/../worktrees/CN-2-docs/docs/plans/paused.md",
            str(self.root / "worktrees" / "CN-2-docs" / "docs" / "plans" / "paused.md"),
            "worktrees/CN-2-docs/docs/plans/sub/paused.md",
            "worktrees/CN-2-docs/docs/plans/paused.txt",
            "worktrees/CN-3-docs/docs/plans/link.md",
            "worktrees/CN-4-docs/docs/plans/big.md",
            "",
            None,
            7,
        ):
            with self.subTest(relative=relative):
                self.assertFalse(plan_paused(self.root, relative))
        self.assertTrue(plan_paused(self.root, "worktrees/CN-2-docs/docs/plans/paused.md"))

    def _index_in_thread(self, fifo=None):
        result = []
        worker = threading.Thread(target=lambda: result.append(self._index()), daemon=True)
        worker.start()
        worker.join(10)
        hung = worker.is_alive()
        if hung and fifo is not None:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))  # release the blocked reader
            worker.join(5)
        return hung, result

    def test_a_fifo_state_under_a_root_does_not_hang_the_index(self):
        self._bundle("CN-1-mine")
        _thread(self.root, "C0BTN8L6G7P", self.TS, bundle="CN-1-mine")
        fifo = self.root / "work" / "home-base" / "fifo" / "state.json"
        fifo.parent.mkdir()
        os.mkfifo(fifo)
        hung, result = self._index_in_thread(fifo)
        self.assertFalse(hung, "the index hung on a FIFO state.json")
        self.assertEqual(["CN-1-mine"], [entry["bundle"] for entry in result[0]])

    def test_a_state_symlinked_outside_the_root_is_not_read(self):
        self._bundle("CN-1-shared")
        _thread(self.root, "C0BTN8L6G7P", self.TS, bundles=["CN-1-shared"])
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside = Path(outside_dir.name) / "state.json"
        outside.write_text(json.dumps({"channel": "C9", "thread": "1.2", "bundle": "CN-1-shared"}))
        link = self.root / "work" / "home-base" / "link" / "state.json"
        link.parent.mkdir()
        link.symlink_to(outside)
        hung, result = self._index_in_thread()
        self.assertFalse(hung)
        [entry] = result[0]
        # Read through the link, the outside state would claim the bundle and drop it from this thread.
        self.assertIn(daily_status._transcript_dir(self.root / "worktrees" / "CN-1-shared"), entry["transcript_dirs"])

    def test_second_configured_root_threads_are_listed(self):
        other = self.root / "other-root"
        _thread(self.root, "C0BTN8L6G7P", self.TS, updated_at=1)
        _thread(other, "C0BTN8L6G7P", "1764000001.000001", updated_at=2, task="Status: blocked\n")
        # The same thread under both roots is listed once, from its newest state.
        _thread(other, "C0BTN8L6G7P", self.TS, updated_at=5)
        config = self.root / "model-config.json"
        config.write_text(json.dumps({
            "models": ["claude-opus-5-6"],
            "channels": {"C1": _room(other), "C2": _room(self.root)},
        }))
        self.assertEqual(thread_roots(self.root, config_file=config), [self.root, other])
        with mock.patch.object(daily_status, "MODEL_CONFIG_FILE", config):
            threads = self._index()
        self.assertEqual([(t["permalink"], t["blocked"]) for t in threads], [
            (thread_permalink("C0BTN8L6G7P", self.TS), False),
            (thread_permalink("C0BTN8L6G7P", "1764000001.000001"), True),
        ])
        key = cargo_chief_safety.thread_workspace_key("C0BTN8L6G7P", self.TS)
        self.assertEqual(threads[0]["transcript_dirs"], [
            _mangled(other.resolve() / "work" / "home-base" / key), _mangled(self.root / "work" / "home-base" / key),
        ])

    def test_a_thread_under_several_roots_is_merged(self):
        other = self.root / "other-root"
        old = self._bundle("CN-5-old", "Status: blocked\n")
        key = cargo_chief_safety.thread_workspace_key("C0BTN8L6G7P", self.TS)
        # The older copy is blocked through its history; the newer one, in another root, is not.
        _thread(self.root, "C0BTN8L6G7P", self.TS, updated_at=1, bundles=["CN-5-old"])
        _thread(other, "C0BTN8L6G7P", self.TS, updated_at=5, task="Status: in progress\n")
        _thread(other, "C0BTN8L6G7P", "1764000001.000001", updated_at=3)
        [newest, _] = self._index(roots=[self.root, other])
        self.assertTrue(newest["blocked"])
        self.assertEqual(newest["task_status"], "Status: in progress")
        self.assertEqual(newest["updated"], time.strftime("%Y-%m-%d %H:%M", time.localtime(5)))
        self.assertEqual(newest["transcript_dirs"], [
            _mangled(other.resolve() / "work" / "home-base" / key),
            _mangled(self.root / "work" / "home-base" / key), _mangled(old),
        ])
        [again, _] = self._index(roots=[other, self.root])
        self.assertEqual(again, newest, "root order does not change the merge")

    def test_history_bundle_bound_by_another_principal_is_skipped(self):
        self._bundle("CN-6-shared", "Status: blocked\nDisposition: parked\n")
        ours = _thread(self.root, "C0BTN8L6G7P", self.TS, updated_at=2, bundles=["CN-6-shared"])
        theirs = _thread(self.root, "C0FOREIGN1", self.TS, updated_at=1, bundle="CN-6-shared")
        real = cargo_chief_safety._owned_by_this_agent
        with mock.patch.object(cargo_chief_safety, "_owned_by_this_agent",
                               side_effect=lambda path: path.parent.name != theirs.name and real(path)):
            [thread] = self._index()
        self.assertTrue(thread["permalink"].endswith("/C0BTN8L6G7P/p1764000000000001"))
        self.assertFalse(thread["blocked"])
        self.assertEqual(thread["transcript_dirs"], [_mangled(ours)])

    def test_current_bundle_stays_ours_even_when_named_in_history(self):
        self._bundle("CN-6-mine", "Status: blocked\n")
        _thread(self.root, "C0BTN8L6G7P", self.TS, bundle="CN-6-mine", bundles=["CN-6-mine"])
        [thread] = self._index()
        self.assertTrue(thread["blocked"])
        self.assertEqual(thread["bundle"], "CN-6-mine")

    def test_each_bundle_is_validated_once(self):
        self._bundle("CN-1-now")
        self._bundle("CN-2-was")
        _thread(self.root, "C0BTN8L6G7P", self.TS, bundle="CN-1-now", bundles=["CN-2-was", "CN-1-now"])
        # The holder scan validates bound bundles on its own; count only the thread's reads.
        with mock.patch.object(cargo_chief_safety, "_bound_bundles", return_value={}), \
                mock.patch.object(cargo_chief_safety, "_validated_bundle_path",
                                  wraps=cargo_chief_safety._validated_bundle_path) as validated:
            self._index()
        names = [call.args[1] for call in validated.call_args_list]
        self.assertEqual(sorted(names), ["CN-1-now", "CN-2-was"])

    def test_plan_path_rule_matches_the_parking_validator(self):
        base = self.root / "worktrees" / "any slug" / "docs" / "plans"
        (base / "2026" / "q4").mkdir(parents=True)
        paused = "---\nreadiness: paused\n---\n"
        (base / "2026" / "q4" / "_nested plan.md").write_text(paused)
        (base / "_x.md").write_text(paused)
        for relative in ("worktrees/any slug/docs/plans/2026/q4/_nested plan.md", "worktrees/any slug/docs/plans/_x.md"):
            with self.subTest(relative=relative):
                self.assertTrue(cargo_chief_safety.docs_plan_parts_ok(relative.split("/")[1:]))
                self.assertTrue(plan_paused(self.root, relative))
        for relative in (
            "worktrees/any slug/docs/plans/./_x.md",
            "worktrees/any slug/docs/plans//_x.md",
            "worktrees/any slug/docs/plans/2026/../_x.md",
            "worktrees/any slug/docs/plans/_x.md\0",
            "worktrees/any slug/docs/plans/.md",
            "worktrees/any slug/docs/_x.md",
            "worktrees//docs/plans/_x.md",
            "worktrees/any slug/docs/plans/" + "a/" * 300 + "_x.md",
        ):
            with self.subTest(relative=relative):
                self.assertFalse(plan_paused(self.root, relative))
        # The shared docs clone's fallback keeps the same tail.
        shared = self.root / "docs" / "plans" / "2026" / "q4"
        shared.mkdir(parents=True)
        (shared / "gone.md").write_text(paused)
        self.assertTrue(plan_paused(self.root, "worktrees/CN-9-gone/docs/plans/2026/q4/gone.md"))

    def test_frontmatter_fences_are_whole_lines(self):
        paused = cargo_chief_safety.plan_frontmatter_paused
        self.assertTrue(paused("---\ntitle: a---b\nreadiness: paused\n---\nbody\n"))
        self.assertTrue(paused("---\r\nreadiness: paused\r\n---\r\nbody\r\n"))
        self.assertFalse(paused("---\nreadiness: draft\n---\nreadiness: paused\n"))
        self.assertFalse(paused("----\nreadiness: paused\n---\n"))
        self.assertFalse(paused("---\nreadiness: paused\n"))
        self.assertFalse(paused("---\nreadiness: paused\n--- \n"))
        self.assertFalse(paused("# no frontmatter\nreadiness: paused\n"))
        self.assertFalse(paused(""))

    def test_symlinked_ancestor_of_a_plan_is_refused(self):
        real = self._plan(self.root / "elsewhere")
        docs = self.root / "worktrees" / "CN-1-docs" / "docs"
        docs.mkdir(parents=True)
        (docs / "plans").symlink_to(real.parent)
        self.assertFalse(plan_paused(self.root, f"worktrees/CN-1-docs/docs/plans/{real.name}"))

    def test_symlinked_worktrees_directory_is_followed(self):
        real = self.root / "real-worktrees"
        self._plan(real / "CN-1-docs")
        (self.root / "worktrees").symlink_to(real)
        self.assertTrue(plan_paused(self.root, "worktrees/CN-1-docs/docs/plans/2026-12-01-CN-1-x-plan.md"))

    def _returns_promptly(self, call):
        result = []
        worker = threading.Thread(target=lambda: result.append(call()), daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "read blocked on a FIFO")
        return result[0]

    def test_fifo_plan_and_task_never_hang(self):
        plans = self.root / "worktrees" / "CN-1-docs" / "docs" / "plans"
        plans.mkdir(parents=True)
        os.mkfifo(plans / "fifo.md")
        self.assertFalse(self._returns_promptly(
            lambda: plan_paused(self.root, "worktrees/CN-1-docs/docs/plans/fifo.md")))
        workspace = _thread(self.root, "C0BTN8L6G7P", self.TS)
        os.mkfifo(workspace / "TASK.md")
        self.assertEqual(self._returns_promptly(lambda: daily_status._task_lines(workspace)), [])
        [thread] = self._returns_promptly(self._index)
        self.assertFalse(thread["blocked"])

    def test_bad_model_config_scans_only_the_workspace_root(self):
        config = self.root / "model-config.json"
        for raw in ("not json", "[]", json.dumps({"channels": {"C1": {"root": "/x"}}})):
            config.write_text(raw)
            self.assertEqual(thread_roots(self.root, config_file=config), [self.root])
        self.assertEqual(thread_roots(self.root, config_file=self.root / "missing.json"), [self.root])
        with mock.patch.object(cargo_chief_safety, "configured_roots", side_effect=RuntimeError("boom")):
            self.assertEqual(thread_roots(self.root, config_file=config), [self.root])


if __name__ == "__main__":
    unittest.main()
