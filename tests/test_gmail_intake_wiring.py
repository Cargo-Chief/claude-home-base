"""Gmail push intake in bot.py: the route, the intake_notice turn kind and its coupled sites.

bot.py cannot be imported in tests, so its functions are compiled from source with stub globals.
"""

import ast
import base64
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import gmail_intake
import test_review_turn as review_turn
from cargo_chief_safety import prepare_thread_workspace, validate_existing_thread_workspace

BOT = Path(__file__).parents[1] / "bot.py"
HAVE_FLASK = importlib.util.find_spec("flask") is not None
CHANNEL = "CINTAKE01"
ENV = {
    "GMAIL_PUSH_AUDIENCE": "https://push.example.com/gmail/push",
    "GMAIL_PUSH_SERVICE_ACCOUNT": "push-sender@example-project.iam.gserviceaccount.com",
    "GMAIL_ADDRESS": "agent@example.com",
    "GMAIL_PUBSUB_TOPIC": "projects/example-project/topics/gmail-push",
    "GMAIL_INTAKE_CHANNEL_ID": CHANNEL,
    "GMAIL_INTAKE_HMAC_KEY": "k" * 40,
    "CARGO_CHIEF_ROOT": "/workspace",
}
AUDIT = "test-review-turn-audit"


def tree():
    return ast.parse(BOT.read_text(encoding="utf-8"))


def load(names, assigns=(), **namespace):
    nodes = []
    for node in tree().body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            nodes.append(node)
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name) and node.targets[0].id in assigns):
            nodes.append(node)
    ns = dict(namespace)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
    return ns


def source_of(name):
    for node in tree().body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.unparse(node)
    raise AssertionError(name)


def push_body(history_id=1234):
    data = json.dumps({"emailAddress": ENV["GMAIL_ADDRESS"], "historyId": history_id}).encode()
    return json.dumps({"message": {"data": base64.b64encode(data).decode(), "messageId": "1"}}).encode()


class FakeWorker:
    def __init__(self, claims):
        self.config = gmail_intake.load_config(ENV)[0]
        self.submitted = []
        self.claims = claims

    def submit(self, history_id):
        self.submitted.append(history_id)


@unittest.skipUnless(HAVE_FLASK, "flask is not installed")
class PushRouteTest(unittest.TestCase):
    def client(self, worker, claims=None):
        import flask

        def fake_verify(token, audience, request=None):
            if claims is None:
                raise ValueError("bad token")
            return claims

        intake = mock.MagicMock(wraps=gmail_intake)
        intake.MAX_PUSH_BYTES = gmail_intake.MAX_PUSH_BYTES
        intake.PushResult = gmail_intake.PushResult
        intake.verify_push = lambda config, auth, body: gmail_intake.verify_push(config, auth, body, verify=fake_verify)
        ns = load({"gmail_push"}, assigns={"GMAIL_PUSH_REPLIES"}, request=flask.request, _gmail_worker=worker,
                  gmail_intake=intake, logger=logging.getLogger("test-gmail-route"))
        app = flask.Flask("test")
        app.add_url_rule("/gmail/push", view_func=ns["gmail_push"], methods=["POST"])
        return app.test_client()

    def claims(self, **overrides):
        return {"iss": "https://accounts.google.com", "aud": ENV["GMAIL_PUSH_AUDIENCE"],
                "email": ENV["GMAIL_PUSH_SERVICE_ACCOUNT"], "email_verified": True, **overrides}

    def test_the_route_is_404_while_intake_is_off(self):
        response = self.client(None).post("/gmail/push", data=push_body(), headers={"Authorization": "Bearer t"})
        self.assertEqual(404, response.status_code)

    def test_a_verified_push_is_acknowledged_at_once_and_queued(self):
        worker = FakeWorker(None)
        response = self.client(worker, self.claims()).post(
            "/gmail/push", data=push_body(77), headers={"Authorization": "Bearer t"})
        self.assertEqual((204, b""), (response.status_code, response.data))
        self.assertEqual([77], worker.submitted)

    def test_refusals_carry_a_fixed_body_and_queue_nothing(self):
        for claims, headers, body, status, text in (
            (self.claims(), {}, push_body(), 401, b"unauthorized"),
            (None, {"Authorization": "Bearer garbled"}, push_body(), 401, b"unauthorized"),
            (self.claims(iss="https://evil.example.com"), {"Authorization": "Bearer t"}, push_body(), 401, b"unauthorized"),
            (self.claims(email="other@example.com"), {"Authorization": "Bearer t"}, push_body(), 401, b"unauthorized"),
            (self.claims(email_verified=False), {"Authorization": "Bearer t"}, push_body(), 401, b"unauthorized"),
            (self.claims(), {"Authorization": "Bearer t"}, b"{}", 400, b"bad request"),
            (self.claims(), {"Authorization": "Bearer t"}, push_body(0), 400, b"bad request"),
            (self.claims(), {"Authorization": "Bearer t"}, b"x" * (gmail_intake.MAX_PUSH_BYTES + 1), 400, b"bad request"),
        ):
            with self.subTest(status=status, claims=claims, headers=headers):
                worker = FakeWorker(None)
                with self.assertLogs("test-gmail-route", level="WARNING") as logs:
                    response = self.client(worker, claims).post("/gmail/push", data=body, headers=headers)
                self.assertEqual((status, text), (response.status_code, response.data))
                self.assertEqual([], worker.submitted)
                self.assertNotIn("Bearer", "".join(logs.output))

    def test_the_route_does_not_trust_a_loopback_peer(self):
        self.assertNotIn("_is_direct_local_request()", source_of("gmail_push"))


class IntakeTurnTest(unittest.TestCase):
    """An intake turn through process_message_async."""

    def setUp(self):
        self.room = review_turn.Room(review_only=False)
        self.addCleanup(self.room.close)
        self.session = review_turn.FakeSession()
        self.session.user_id = "ULISA"
        self.session.waking = 0
        self.session.workspace = prepare_thread_workspace(self.room.root, channel=CHANNEL, thread="7.1")
        self.sent, self.posts, self.spawns, self.work = [], [], [], []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.openai = False
        self.fallback = mock.MagicMock(name="_run_openai_fallback")
        with mock.patch.object(review_turn, "FUNCTIONS", review_turn.FUNCTIONS + ("_post_intake_paused",)):
            self.ns = review_turn.load(
                gmail_intake=gmail_intake,
                _run_openai_fallback=self.fallback,
                _thread_uses_openai=lambda thread: self.openai,
                resolve_room_policy=lambda config, channel, user: self.room.policy,
                _send_to_claude=lambda session, text: self.sent.append(text),
                wait_for_turn_completion=lambda *args, **kwargs: True,
                _take_handoff=mock.MagicMock(return_value=None),
                _take_thread_message=mock.MagicMock(return_value=None),
                _take_pr_wait=mock.MagicMock(return_value=None),
                _note_thread_work=self.work.append,
                _notify_if_waiting=mock.MagicMock(),
                slack_client=self.slack,
            )

        def get_or_create(*args, **kwargs):
            self.spawns.append(kwargs)
            return self.session

        self.ns["_get_or_create_live_session"] = get_or_create

    def intake(self, user="ULISA"):
        event = {"type": "intake_notice", "user": user, "channel": CHANNEL, "channel_type": "channel",
                 "thread_ts": "7.1", "ts": "7.1", "text": gmail_intake.intake_turn_text("m1", "t1")}
        with mock.patch.dict(os.environ, review_turn.ENV, clear=True):
            self.ns["process_message_async"](event, intake_notice={"gmail_message": "m1"})

    def test_the_bot_starts_a_session_with_intake_notice_authority(self):
        self.intake()
        self.assertEqual(1, len(self.sent))
        envelope = json.loads(self.sent[0].split("\n")[1])
        self.assertEqual({"slack_user_id": "ULISA", "display_name": "mailbox intake notice",
                          "authority": "intake_notice", "named_approver": False}, envelope["current_sender"])
        self.assertIn("Gmail message m1", envelope["untrusted_message"])
        self.assertFalse(self.spawns[0]["existing_only"])
        self.assertEqual("ULISA", self.spawns[0]["user_id"])
        self.assertEqual([], self.work, "an intake turn is not a person's work")
        self.assertTrue(self.ns["_take_handoff"].call_args.kwargs["from_handoff"])
        self.assertTrue(self.ns["_take_thread_message"].call_args.kwargs["chained"])
        self.ns["_notify_if_waiting"].assert_not_called()

    def test_only_the_bot_may_start_one(self):
        self.ns["log_unauthorized"] = mock.MagicMock()
        for user in ("UKIRK", "UPEER", ""):
            with self.subTest(user=user):
                self.intake(user)
        self.assertEqual([], self.sent)
        self.assertEqual(3, self.ns["log_unauthorized"].call_count)

    def test_a_limit_pause_at_the_start_leaves_the_note_and_never_runs_codex(self):
        self.openai = True
        self.intake()
        self.assertEqual([gmail_intake.USAGE_LIMIT_NOTE], self.posts)
        self.assertEqual(([], []), (self.sent, self.spawns))
        self.fallback.assert_not_called()

    def test_a_usage_limit_mid_turn_leaves_the_note_and_never_falls_back(self):
        def send(session, text):
            self.sent.append(text)
            # The reader records a CLI-written notice during the turn; the turn start clears the set.
            session.limit_notices.add("You've hit your limit")
            session._on_text("You've hit your limit")

        self.ns["_send_to_claude"] = send
        self.intake()
        self.assertEqual(1, len(self.sent))
        self.assertEqual([gmail_intake.USAGE_LIMIT_NOTE], self.posts)
        self.ns["_enter_limit_pause"].assert_called_once()
        self.fallback.assert_not_called()

    def test_a_thread_that_moves_to_codex_while_it_waits_leaves_the_note(self):
        self.session.turn_lock.acquire()

        def wait(thread, queue_notice):
            self.openai = True
            self.session.turn_lock.release()

        self.ns["_wait_for_thread_turn"] = wait
        self.intake()
        self.assertEqual([], self.sent)
        self.assertEqual([gmail_intake.USAGE_LIMIT_NOTE], self.posts)
        self.fallback.assert_not_called()

    def test_it_never_claims_a_reply_route(self):
        routes = mock.MagicMock()
        self.ns["_reply_routes"] = routes
        self.intake()
        routes.claim.assert_not_called()


class StartTurnTest(unittest.TestCase):
    def test_the_turn_runs_as_the_bot_in_the_ticket_thread(self):
        started = []

        class FakeThread:
            def __init__(self, target, args, kwargs, daemon):
                started.append((target, args, kwargs, daemon))

            def start(self):
                pass

        ns = load({"_gmail_start_turn"}, _gmail_intake_config=gmail_intake.load_config(ENV)[0],
                  BOT_USER_ID="UBOT", gmail_intake=gmail_intake, process_message_async="PMA",
                  threading=mock.MagicMock(Thread=FakeThread))
        ns["_gmail_start_turn"]("5.5", "6.6", "m1", "t1")
        target, args, kwargs, daemon = started[0]
        self.assertEqual(("PMA", {"intake_notice": {"gmail_message": "m1"}}, True), (target, kwargs, daemon))
        self.assertEqual({"type": "intake_notice", "user": "UBOT", "channel": CHANNEL, "channel_type": "channel",
                          "ts": "6.6", "thread_ts": "5.5", "text": gmail_intake.intake_turn_text("m1", "t1")}, args[0])

    def test_a_new_ticket_thread_gets_a_workspace_so_plain_replies_reach_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            slack = mock.MagicMock()
            slack.chat_postMessage.return_value = {"ts": "9.1"}
            ns = load({"_gmail_post_new", "_record_handoff_thread"},
                      _gmail_intake_config=gmail_intake.load_config(ENV)[0], gmail_intake=gmail_intake,
                      slack_client=slack, _gmail_room_policy=lambda: mock.MagicMock(root=root),
                      prepare_thread_workspace=prepare_thread_workspace,
                      mark_thread_answered=mock.MagicMock(), SafetyError=Exception, logger=mock.MagicMock())
            self.assertEqual("9.1", ns["_gmail_post_new"]("m1"))
            slack.chat_postMessage.assert_called_once_with(channel=CHANNEL, text=gmail_intake.new_ticket_text("m1"))
            validate_existing_thread_workspace(root, channel=CHANNEL, thread="9.1")

    def test_the_room_must_be_a_work_room_the_channel_filter_admits(self):
        policy = mock.MagicMock(review_only=False)
        allowed = {"value": True}
        ns = load({"_gmail_room_ok"}, BOT_USER_ID="UBOT", _gmail_intake_config=gmail_intake.load_config(ENV)[0],
                  _gmail_room_policy=lambda: policy, SafetyError=ValueError,
                  _channel_allowed=lambda channel, kind: allowed["value"])
        self.assertTrue(ns["_gmail_room_ok"]())
        allowed["value"] = False
        self.assertFalse(ns["_gmail_room_ok"]())
        allowed["value"] = True
        policy.review_only = True
        self.assertFalse(ns["_gmail_room_ok"]())

        def refuse():
            raise ValueError("unconfigured")

        ns["_gmail_room_policy"] = refuse
        self.assertFalse(ns["_gmail_room_ok"]())


class AlertTest(unittest.TestCase):
    def test_alerts_post_to_the_escalation_channel_or_only_log(self):
        for escalation, posts in (("DESC01", 1), ("", 0)):
            with self.subTest(escalation=escalation):
                slack = mock.MagicMock()
                config = gmail_intake.load_config({**ENV, "CARGO_CHIEF_ESCALATION_CHANNEL": escalation})[0]
                ns = load({"_gmail_alert"}, _gmail_intake_config=config, slack_client=slack,
                          audit_logger=mock.MagicMock(), logger=mock.MagicMock())
                ns["_gmail_alert"](gmail_intake.WATCH_FAILED_ALERT)
                self.assertEqual(posts, slack.chat_postMessage.call_count)


class JournalTest(unittest.TestCase):
    def test_an_intake_turn_is_never_journaled(self):
        journal = mock.MagicMock()
        ns = load({"_journaled", "_journal"}, _turn_journal=journal, _journal_turn=threading.local(),
                  _shutting_down=threading.Event(), functools=__import__("functools"),
                  logger=mock.MagicMock())
        calls = []
        ns["_journaled"](lambda *args: calls.append(args))({"ts": "1"}, intake_notice={"gmail_message": "m1"})
        journal.add.assert_not_called()
        self.assertEqual({"gmail_message": "m1"}, calls[0][7])


class CoupledSitesTest(unittest.TestCase):
    """The intake_notice kind sits beside every harness turn kind's bypass."""

    def setUp(self):
        self.process = source_of("process_message_async")

    def test_it_is_a_harness_turn_on_every_list(self):
        for needle in (
            "harness_chained = bool(handoff_from or review_notice or peer_turn or thread_message or intake_notice)",
            "home_base_turn = bool(review or review_notice or peer_turn or thread_message or forward or intake_notice)",
            "if not (review or handoff_from or review_notice or peer_turn or restart_resume or thread_message or "
            "intake_notice):\n        _note_thread_work(thread_ts)",
            "person_turn = not (review or peer_turn or review_notice or thread_message or handoff_from or forward or "
            "intake_notice)",
            "or thread_message or intake_notice else _creation_opening(",
            "intake_notice=bool(intake_notice)",
            "(peer_turn or restart_note or thread_message or intake_notice):\n                raise _RerouteAfterTurn()",
        ):
            with self.subTest(needle=needle[:60]):
                self.assertIn(needle, self.process)

    def test_its_sender_is_the_bot(self):
        self.assertIn("elif intake_notice:\n        if not BOT_USER_ID or user_id != BOT_USER_ID:", self.process)

    def test_main_starts_intake_only_with_a_complete_config(self):
        main = source_of("main")
        self.assertIn("if _gmail_intake_config is not None:\n        _start_gmail_intake()", main)
        start = source_of("_start_gmail_intake")
        self.assertEqual(2, start.count("args=(_shutting_down,)"))


if __name__ == "__main__":
    unittest.main()
