"""Behavioural tests of the hard-limit stop in process_message_async: when home-base continues a turn itself.

bot.py is compiled against stub globals, as in test_review_turn.py, whose loader and room this reuses.
"""

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parents[1]))

from session_lifecycle import (
    MAX_LIMIT_RESUMES, PROGRESS_INCOMPLETE, BackgroundFingerprint, bundle_fingerprint, bundle_progressed,
    continues_after_limit,
)
from test_review_turn import BOT, ENV, FakeSession, Room, load
from turn_reporter import format_elapsed

class SettledBaseline(BackgroundFingerprint):
    """The baseline finished before the turn is sent, so an edit the stub agent makes is never raced."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.result()


GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


class HardLimitStopTest(unittest.TestCase):
    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.bundle_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.bundle_dir.cleanup)
        self.root = Path(self.bundle_dir.name)
        self.bundle = self.root / "worktrees" / "CN-1-x"
        self.bundle.mkdir(parents=True)
        self.repo = self.root / "repos" / "svc"
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        self.commit("first")
        self.git("worktree", "add", "-q", "-b", "work", str(self.bundle / "svc"))
        self.repo = self.bundle / "svc"
        self.posts = []
        self.started = []
        self.audits = []
        self.order = []
        self.session = FakeSession()
        self.session.user_id = "UKIRK"
        self.session.bundle_moved = False
        self.agent = lambda session: None
        self.slack = mock.MagicMock()

        def post(**kwargs):
            self.order.append("note")
            self.posts.append(kwargs["text"])

        def progressed(before, after, *, since_ns):
            self.order.append("progress")
            return bundle_progressed(before, after, since_ns=since_ns)

        def send(session, text):
            self.agent(session)

        self.slack.chat_postMessage.side_effect = post
        self.audit = mock.MagicMock()
        self.audit.info.side_effect = lambda *args: self.audits.append(args)
        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=send,
            wait_for_turn_completion=lambda *args, **kwargs: False,
            stop_timed_out_session=lambda session, interrupt: "interrupted",
            slack_client=self.slack,
            audit_logger=self.audit,
            MAX_TURN_RUNTIME=0,
            MAX_LIMIT_RESUMES=MAX_LIMIT_RESUMES,
            continues_after_limit=continues_after_limit,
            bundle_fingerprint=bundle_fingerprint,
            bundle_progressed=progressed,
            BackgroundFingerprint=SettledBaseline,
            PROGRESS_INCOMPLETE=PROGRESS_INCOMPLETE,
            format_elapsed=format_elapsed,
            _progress_bundles=lambda workspace: [self.bundle],
            _progress_root=lambda workspace: self.root,
            PROGRESS_DEADLINE=10.0,
            _limit_resume_ready=lambda event, session: True,
            _limit_resume_dropped=lambda restart_resume, event, starting=False: None,
            _start_limit_resume=lambda event, continuation, handoff_from: self.started.append(continuation),
            _register_quick_cancel=lambda *args, **kwargs: None,
            _journal_turn=threading.local(),
            _thread_work_at={},
            _limit_resumes={},
            _handoff_stops=set(),
            _take_handoff=lambda *args, **kwargs: None,
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session
        # The real progress reader, run against this namespace's stubs.
        node = next(node for node in ast.parse(BOT.read_text(encoding="utf-8")).body
                    if isinstance(node, ast.FunctionDef) and node.name == "_bundles_progressed")
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(BOT), "exec"), self.ns)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=GIT_ENV)

    def commit(self, message):
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", message)

    def person_turn(self):
        event = {"type": "message", "user": "UKIRK", "channel": "DKIRK", "channel_type": "im", "ts": "5.1",
                 "text": "build it"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)

    def continuation_turn(self, count):
        event = {"type": "message", "user": "UKIRK", "channel": "DKIRK", "channel_type": "im", "ts": "5.1",
                 "thread_ts": "5.1", "text": "pick it back up"}
        pending = {"cancel": threading.Event(), "since": time.monotonic(), "entry": None, "count": count}
        restart = {"at": "10:00", "attempt": 0, "replaces": None, "note": True, "turn_limit": True,
                   "pending": pending, "limit_resumes": count}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event, restart_resume=restart)

    def outcomes(self):
        return [args[-1] if "needs_person" in args[0] else "scheduled" for args in self.audits
                if args and "TURN_LIMIT_RESUME" in str(args[0])]

    def test_a_turn_that_posted_a_reply_continues_as_the_first_of_three(self):
        self.agent = lambda session: session._on_text("halfway there")
        self.person_turn()
        self.assertEqual([1], [continuation["count"] for continuation in self.started])
        self.assertIn("continuing automatically in a new turn (1 of 3)", self.posts[-1])

    def test_a_commit_in_the_bound_bundle_is_progress(self):
        self.agent = lambda session: self.commit("work")
        self.person_turn()
        self.assertEqual([1], [continuation["count"] for continuation in self.started])

    def test_an_uncommitted_change_in_the_bundle_is_progress(self):
        self.agent = lambda session: (self.repo / "a.txt").write_text("edit\n")
        self.person_turn()
        self.assertEqual(1, len(self.started))

    def test_a_turn_with_no_visible_progress_stops_and_says_it_needs_a_person(self):
        self.person_turn()
        self.assertEqual([], self.started)
        self.assertIn("made no visible progress", self.posts[-1])
        self.assertIn("needs a person", self.posts[-1])
        self.assertEqual(["no_progress"], self.outcomes())

    def test_progress_is_read_before_the_stop_note_so_the_note_never_counts(self):
        self.person_turn()
        self.assertEqual(["progress", "note"], self.order)
        # The next turn starts from the previous stop note already posted, and still shows no progress.
        self.posts.clear()
        self.continuation_turn(1)
        self.assertEqual([], self.started)
        self.assertIn("made no visible progress", self.posts[-1])

    def test_continuations_count_up_while_each_makes_progress(self):
        self.agent = lambda session: session._on_text("more")
        for count in (1, 2):
            self.continuation_turn(count)
        self.assertEqual([2, 3], [continuation["count"] for continuation in self.started])
        self.assertIn("(3 of 3)", self.posts[-1])

    def test_after_the_third_continuation_hits_the_limit_it_needs_a_person_even_with_progress(self):
        self.agent = lambda session: session._on_text("more")
        self.continuation_turn(MAX_LIMIT_RESUMES)
        self.assertEqual([], self.started)
        self.assertIn(f"continued this work {MAX_LIMIT_RESUMES} times in a row", self.posts[-1])
        self.assertIn("needs a person", self.posts[-1])
        self.assertEqual(["exhausted"], self.outcomes())

    def test_a_persons_message_during_the_turn_resets_the_count(self):
        def agent(session):
            # A person's message steered into the running continuation notes newer thread work.
            self.ns["_thread_work_at"]["5.1"] = time.monotonic()
            session._on_text("more")

        self.agent = agent
        self.continuation_turn(MAX_LIMIT_RESUMES)
        self.assertEqual([1], [continuation["count"] for continuation in self.started])

    def test_the_continuation_itself_does_not_reset_the_count(self):
        self.agent = lambda session: session._on_text("more")
        self.continuation_turn(2)
        self.assertEqual({}, self.ns["_thread_work_at"], "a continuation never notes thread work")
        self.assertEqual([3], [continuation["count"] for continuation in self.started])


if __name__ == "__main__":
    unittest.main()
