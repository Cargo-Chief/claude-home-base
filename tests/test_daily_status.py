import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cargo_chief_safety import thread_workspace_key  # noqa: E402
from daily_status import (  # noqa: E402
    LIMIT_TEXT,
    UNAVAILABLE_TEXT,
    WITHHELD_TEXT,
    StatusError,
    build_post,
    configured_team_status,
    post_request_is_exact,
    thread_index,
    thread_permalink,
    validate_run_dir,
)


def _draft(**sections):
    base = {key: [] for key in ("yesterday", "finished", "working_on", "idle", "epics", "blocked", "waiting_on_operator")}
    base.update(sections)
    return {"schema": "daily-status/v3", "date": "2026-11-26", "covers": "Wed Nov 25", "sections": base}


class _RunDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.run = self.root / "work" / "daily-status" / "2026-11-26"
        self.run.mkdir(parents=True)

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
        base = self.root / "work" / "home-base"
        bundle = self.root / "worktrees" / "CN-1-x"
        bundle.mkdir(parents=True)
        (bundle / "TASK.md").write_text("# CN-1\n\nStatus: blocked\nDisposition: parked\n")
        entries = {
            # bot.py stores the bare bundle name, never a path.
            "a": {"channel": "C0BTN8L6G7P", "thread": "1764000000.123456", "bundle": "CN-1-x", "updated_at": 2},
            "b": {"channel": "D0BTVV3EKFW", "thread": "1764000001.000001", "updated_at": 1},
            "c": {"channel": "#bad", "thread": "1764000002.000002"},
            "d": "not json",
        }
        for name, state in entries.items():
            if isinstance(state, dict) and name in ("a", "b"):
                name = thread_workspace_key(state["channel"], state["thread"])  # as the harness names them
            (base / name).mkdir(parents=True)
            (base / name / "state.json").write_text(state if isinstance(state, str) else json.dumps(state))
        threads = thread_index(self.root, audit_log=self.root / "no-audit.log")
        self.assertEqual([t["permalink"] for t in threads], [
            "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000000123456",
            "https://cargochief.slack.com/archives/D0BTVV3EKFW/p1764000001000001",
        ])
        self.assertEqual(threads[0]["bundle"], "CN-1-x")
        self.assertEqual(threads[0]["task_status"], "Status: blocked; Disposition: parked")
        self.assertTrue(threads[0]["parked"])
        self.assertFalse(threads[1]["parked"])
        self.assertEqual(threads[0]["transcript_dirs"], [
            "~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", str(path))
            for path in (bundle, base / thread_workspace_key("C0BTN8L6G7P", "1764000000.123456"))])
        self.assertEqual(len(threads[1]["transcript_dirs"]), 1, "no bundle, workspace only")
        self.assertIsNone(thread_permalink("C1", "not-a-ts"))
        self.assertEqual([t["active"] for t in threads], [False, False], "no audit turns, no activity")
        self.assertEqual(thread_index(self.root / "missing", audit_log=self.root / "no-audit.log"), [])


class ParkedThreadTest(_RunDirCase):
    """A parked thread is read from its own TASK.md or its bundle's, and always posts under Blocked."""

    THREAD = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000000123456"
    OTHER = "https://cargochief.slack.com/archives/C0BTN8L6G7P/p1764000001000001"

    def _thread(self, name, ts, task=None, bundle=None, bundle_task=None, updated_at=2):
        directory = self.root / "work" / "home-base" / thread_workspace_key("C0BTN8L6G7P", ts)
        directory.mkdir(parents=True)
        state = {"channel": "C0BTN8L6G7P", "thread": ts, "updated_at": updated_at}
        if bundle:
            state["bundle"] = bundle
        (directory / "state.json").write_text(json.dumps(state))
        if task is not None:
            (directory / "TASK.md").write_text(task)
        if bundle_task is not None:
            (self.root / "worktrees" / bundle).mkdir(parents=True)
            (self.root / "worktrees" / bundle / "TASK.md").write_text(bundle_task)
        return directory

    def _index(self):
        return {t["permalink"]: t for t in thread_index(self.root, audit_log=self.root / "no-audit.log")}

    def test_thread_parking_record_wins_over_bundle_status(self):
        self._thread("a", "1764000000.123456", task="# Epic\n\nStatus: blocked\nDisposition: parked\n",
                     bundle="CN-9-epic", bundle_task="# CN-9\n- **Status:** in progress\n")
        entry = self._index()[self.THREAD]
        self.assertTrue(entry["parked"])
        self.assertEqual(entry["task_status"], "Status: blocked; Disposition: parked")
        self.assertEqual(entry["bundle"], "CN-9-epic")
        self.assertTrue(entry["transcript_dirs"][0].endswith("-worktrees-CN-9-epic"))

    def test_bundle_status_used_when_thread_has_none(self):
        self._thread("a", "1764000000.123456", bundle="CN-9-epic", bundle_task="# CN-9\n- **Status:** in progress\n")
        entry = self._index()[self.THREAD]
        self.assertFalse(entry["parked"])
        self.assertEqual(entry["task_status"], "- **Status:** in progress")

    def test_torn_down_bundle_falls_back_to_thread_workspace(self):
        directory = self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n",
                                 bundle="CN-9-gone")
        entry = self._index()[self.THREAD]
        self.assertTrue(entry["parked"])
        self.assertEqual(entry["bundle"], "CN-9-gone")
        # Its earlier transcripts stay under the bundle's path; later sessions run in the workspace.
        self.assertTrue(entry["transcript_dirs"][0].endswith("-worktrees-CN-9-gone"))
        self.assertTrue(entry["transcript_dirs"][1].endswith("-work-home-base-" + directory.name))

    def test_unsafe_bundle_name_is_ignored(self):
        self._thread("a", "1764000000.123456", bundle="../outside")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "TASK.md").write_text("Status: blocked\nDisposition: parked\n")
        entry = self._index()[self.THREAD]
        self.assertEqual(entry["bundle"], "")
        self.assertFalse(entry["parked"])

    def test_blocked_without_parked_disposition_is_not_parked(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: waiting on CI\n")
        self.assertFalse(self._index()[self.THREAD]["parked"])

    def test_parked_thread_missing_from_draft_is_added_once(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n")
        self._thread("b", "1764000001.000001", bundle="CN-9-epic",
                     bundle_task="# CN-9\n\nStatus: blocked\nDisposition: parked\n")
        self._thread("c", "1764000002.000002", task="Status: in progress\n")
        self._write(_draft(blocked=[{"text": "waits on a review", "links": [self.OTHER]}]))
        outcome, text = build_post(self.run, "", audit_log=self.root / "no-audit.log")
        self.assertEqual(outcome, "posted")
        blocked = text.split("*Blocked*")[1].split("*Waiting on")[0]
        self.assertIn("waits on a review", blocked)
        self.assertEqual(blocked.count(self.OTHER), 1, "already listed, not added again")
        self.assertIn("• Parked; its thread says what it waits on (<" + self.THREAD + "|thread>)", blocked)
        self.assertNotIn("p1764000002000002", text)

    def test_parking_record_anywhere_up_to_the_harness_limit(self):
        filler = "- log line\n" * 7000  # ~77 KB before the record
        self._thread("a", "1764000000.123456", task="- **Status:** in progress\n" + filler + "Status: blocked\nDisposition: parked\n")
        entry = self._index()[self.THREAD]
        self.assertTrue(entry["parked"], "a record past 64 KB still counts")
        self.assertEqual(entry["task_status"], "Status: blocked; Disposition: parked", "never the stale top line")
        oversized = "Status: blocked\nDisposition: parked\n" + "x" * (1024 * 1024)
        self._thread("b", "1764000001.000001", task=oversized)
        self.assertFalse(self._index()[self.OTHER]["parked"], "the harness refuses records over 1 MiB")

    def test_symlinked_bundle_is_not_read(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "TASK.md").write_text("Status: blocked\nDisposition: parked\n")
        (self.root / "worktrees").mkdir()
        (self.root / "worktrees" / "CN-9-epic").symlink_to(outside)
        self._thread("a", "1764000000.123456", bundle="CN-9-epic")
        self.assertFalse(self._index()[self.THREAD]["parked"])

    def _planted(self, dirname, state, task="Status: blocked\nDisposition: parked\n"):
        directory = self.root / "work" / "home-base" / dirname
        directory.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps(state) if isinstance(state, dict) else state)
        (directory / "TASK.md").write_text(task)

    def test_overlong_channel_id_is_not_a_thread(self):
        channel, ts = "C" + "A" * 500, "1764000000.123456"
        self._planted(thread_workspace_key(channel, ts), {"channel": channel, "thread": ts})
        self.assertEqual(self._index(), {})

    def test_directory_not_named_by_its_key_is_skipped(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n")
        self._planted("copy", {"channel": "C0BTN8L6G7P", "thread": "1764000000.123456"})
        self._planted("forged", {"channel": "D0BTVV3EKFW", "thread": "1764000009.000009"})
        self._write(_draft())
        _, text = build_post(self.run, "", audit_log=self.root / "no-audit.log")
        self.assertEqual(text.count(self.THREAD), 1, "a copied state file does not post twice")
        self.assertNotIn("D0BTVV3EKFW", text)

    def test_state_files_of_another_principal_are_skipped(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n")
        with mock.patch("cargo_chief_safety.os.getuid", return_value=os.getuid() + 1):
            self.assertEqual(self._index(), {})

    def test_one_undecodable_state_file_costs_only_its_thread(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n")
        ts = "1764000009.000009"
        directory = self.root / "work" / "home-base" / thread_workspace_key("C0BTN8L6G7P", ts)
        directory.mkdir(parents=True)
        (directory / "state.json").write_bytes(b'{"channel": "C0BTN8L6G7P", "thread": "' + ts.encode() + b'", "x": "\xff"}')
        (self.root / "work" / "home-base" / "deep").mkdir()
        (self.root / "work" / "home-base" / "deep" / "state.json").write_text("[" * 100000 + "]" * 100000)
        self.assertTrue(self._index()[self.THREAD]["parked"])

    def test_parking_record_must_decode_as_the_harness_reads_it(self):
        self._thread("a", "1764000000.123456")
        task = self.root / "work" / "home-base" / thread_workspace_key("C0BTN8L6G7P", "1764000000.123456") / "TASK.md"
        task.write_bytes(b"Status: blocked\nDisposition: parked\nlog: \xff\n")
        self.assertFalse(self._index()[self.THREAD]["parked"])

    def test_live_bundle_status_line_comes_first(self):
        self._thread("a", "1764000000.123456", task="Status: in progress\n",
                     bundle="CN-9-epic", bundle_task="# CN-9\nStatus: blocked on CI\n")
        self.assertEqual(self._index()[self.THREAD]["task_status"], "Status: blocked on CI")

    def test_future_updated_at_is_clamped_to_now(self):
        self._thread("a", "1764000000.123456", updated_at=1e12)
        now = 1764000000.0
        entry = thread_index(self.root, audit_log=self.root / "no-audit.log", now=now)[0]
        self.assertEqual(entry["updated"], time.strftime("%Y-%m-%d %H:%M", time.localtime(now)))

    def test_parked_thread_listed_only_under_waiting_is_not_added(self):
        self._thread("a", "1764000000.123456", task="Status: blocked\nDisposition: parked\n")
        self._write(_draft(waiting_on_operator=[{"text": "needs a decision", "links": [self.THREAD]}]))
        _, text = build_post(self.run, "", audit_log=self.root / "no-audit.log")
        self.assertNotIn("Parked; its thread says what it waits on", text)
        self.assertEqual(text.count(self.THREAD), 1)

    def test_added_parked_items_are_capped_with_a_count(self):
        for i in range(15):
            self._thread(f"t{i}", f"17640000{i:02d}.000001", task="Status: blocked\nDisposition: parked\n", updated_at=i + 1)
        self._write(_draft())
        _, text = build_post(self.run, "", audit_log=self.root / "no-audit.log")
        self.assertEqual(text.count("Parked; its thread says what it waits on"), 10)
        self.assertIn("• 5 more parked threads, oldest updates, not listed\n", text + "\n")
        self.assertIn("p1764000014000001", text, "the most recently updated are kept")
        self.assertNotIn("p1764000000000001", text)

    def test_nothing_parked_leaves_blocked_empty(self):
        self._thread("c", "1764000002.000002", task="Status: in progress\n")
        self._write(_draft())
        _, text = build_post(self.run, "", audit_log=self.root / "no-audit.log")
        self.assertIn("*Blocked*\n• nothing", text)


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
        base = self.root / "work" / "home-base"
        for channel, ts in (
            ("C0BTN8L6G7P", "1764590000.000001"),
            ("D0CCG463AJD", "1764300000.000002"),
            ("C0BTN8L6G7P", "1764400000.000003"),
        ):
            name = thread_workspace_key(channel, ts)
            (base / name).mkdir(parents=True)
            # updated_at is recent for all three: bundle bookkeeping bumps it without a turn.
            (base / name / "state.json").write_text(json.dumps(
                {"channel": channel, "thread": ts, "updated_at": self.NOW - 60}))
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
        for name, raw in (("x", "null"), ("y", "[]"), ("z", '{"channel": "C1", "thread": "1764000000.000001", "updated_at": 1e300}'),
                          ("w", '{"channel": "C1", "thread": "1764000000.000002", "updated_at": "nan"}')):
            (base / name).mkdir()
            (base / name / "state.json").write_text(raw)
        self._write(_draft(working_on=[{"text": "active work", "links": [self.ACTIVE]}]))
        outcome, text = self._post()
        self.assertEqual(outcome, "posted")
        self.assertIn("active work", self._sections(text)[0])


if __name__ == "__main__":
    unittest.main()
