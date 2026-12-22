"""Thread messages (ADR-0014 phase 2): the claim, its refusal rules, and the bot wiring at both ends.

bot.py cannot be imported in tests, so its functions are compiled from source with stub globals,
through test_review_turn's loader.
"""

import ast
import functools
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

import cargo_chief_safety
import test_review_turn as review_turn
import thread_handoff as thread_handoff_module
import thread_message
from cargo_chief_safety import (
    THREAD_MESSAGE_CLAIM_NAME,
    AuthorityPolicy,
    SafetyError,
    build_authority_envelope,
    prepare_thread_workspace,
    thread_message_prompt,
)
from thread_handoff import slack_escape
from thread_message import (
    MAX_TEXT_CHARS,
    TARGET_REFUSALS,
    ThreadMessageRequest,
    consume_thread_message_claim,
    discard_thread_message_claim,
    read_thread_message_claim,
    source_refusal,
    target_refusal,
    target_thread_text,
    thread_message_turn_text,
)

ENV = review_turn.ENV
PR = review_turn.PR
AUDIT = "test-review-turn-audit"
EXTRA = ("_take_thread_message", "_start_thread_message", "_run_thread_message",
         "_thread_message_still_admitted", "_journaled", "_thread_message_room", "_dm_counterpart",
         "_thread_record_names", "_register_quick_cancel")
IDLE = "I could not pick up the message above from another thread. Tell me to continue when ready."


def load(**overrides):
    """bot.py's turn functions plus the thread-message ones, with the real claim helpers."""
    real = {
        "consume_thread_message_claim": consume_thread_message_claim,
        "discard_thread_message_claim": discard_thread_message_claim,
        "thread_message_source_refusal": source_refusal,
        "thread_message_target_refusal": target_refusal,
        "TARGET_REFUSALS": TARGET_REFUSALS,
        "target_thread_text": target_thread_text,
        "thread_message_turn_text": thread_message_turn_text,
        "THREAD_MESSAGE_IDLE": IDLE,
        "THREAD_MESSAGE_LIMIT": "limit",
        "REVIEW_NOTICE_IDLE": "ended {pr}",
        "SESSIONS_FULL_REPLY": "busy",
        "_dm_counterpart_cache": {},
        "_quick_cancels": {},
    }
    with mock.patch.object(review_turn, "FUNCTIONS", review_turn.FUNCTIONS + EXTRA):
        return review_turn.load(**{**real, **overrides})


def write_claim(path, value):
    Path(path).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


class ClaimParserTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.claim = Path(self.temp.name) / THREAD_MESSAGE_CLAIM_NAME

    def test_a_valid_claim_is_read_stripped_and_deleted(self):
        write_claim(self.claim, {"thread": "1700000000.123456", "text": "  PR 12 merged; go ahead.\n"})
        self.assertEqual(ThreadMessageRequest("1700000000.123456", "PR 12 merged; go ahead."),
                         consume_thread_message_claim(self.claim))
        self.assertFalse(os.path.lexists(self.claim))

    def test_no_claim_is_none(self):
        self.assertIsNone(consume_thread_message_claim(self.claim))

    def test_text_at_the_limit_passes_and_one_more_is_refused(self):
        write_claim(self.claim, {"thread": "1.2", "text": "x" * MAX_TEXT_CHARS})
        self.assertEqual(MAX_TEXT_CHARS, len(read_thread_message_claim(self.claim).text))
        write_claim(self.claim, {"thread": "1.2", "text": "x" * (MAX_TEXT_CHARS + 1)})
        with self.assertRaisesRegex(SafetyError, "1-4000"):
            read_thread_message_claim(self.claim)

    def test_an_oversize_file_is_refused_and_still_deleted(self):
        write_claim(self.claim, " " * (thread_message.MAX_CLAIM_BYTES + 1))
        with self.assertRaisesRegex(SafetyError, "unsafe"):
            consume_thread_message_claim(self.claim)
        self.assertFalse(os.path.lexists(self.claim))

    def test_empty_or_blank_text_is_refused(self):
        for text in ("", "   \n"):
            with self.subTest(text=text):
                write_claim(self.claim, {"thread": "1.2", "text": text})
                with self.assertRaises(SafetyError):
                    consume_thread_message_claim(self.claim)
                self.assertFalse(os.path.lexists(self.claim))

    def test_missing_extra_or_mistyped_keys_are_refused(self):
        for value in ({"thread": "1.2"}, {"text": "hi"}, {"thread": "1.2", "text": "hi", "channel": "C1"},
                      {"thread": 1.2, "text": "hi"}, {"thread": "1.2", "text": ["hi"]},
                      {"thread": "C123/1.2", "text": "hi"}, {"thread": "", "text": "hi"}, ["1.2", "hi"]):
            with self.subTest(value=value):
                write_claim(self.claim, value)
                with self.assertRaises(SafetyError):
                    consume_thread_message_claim(self.claim)

    def test_malformed_json_is_refused(self):
        write_claim(self.claim, '{"thread": "1.2", ')
        with self.assertRaisesRegex(SafetyError, "JSON object"):
            consume_thread_message_claim(self.claim)

    def test_a_symlink_is_refused_and_removed_without_touching_its_target(self):
        target = Path(self.temp.name) / "elsewhere.json"
        write_claim(target, {"thread": "1.2", "text": "hi"})
        self.claim.symlink_to(target)
        with self.assertRaisesRegex(SafetyError, "unsafe"):
            consume_thread_message_claim(self.claim)
        self.assertFalse(os.path.lexists(self.claim))
        self.assertTrue(target.exists())

    def test_a_directory_is_refused_and_removed(self):
        self.claim.mkdir()
        with self.assertRaisesRegex(SafetyError, "unsafe"):
            consume_thread_message_claim(self.claim)
        self.assertFalse(os.path.lexists(self.claim))

    def test_the_workspace_names_the_claim_file(self):
        workspace = prepare_thread_workspace(Path(self.temp.name), channel="C1", thread="1.2")
        self.assertEqual(workspace.path / "thread-message.json", workspace.thread_message_claim_file)


class RefusalRulesTest(unittest.TestCase):
    def test_only_a_plain_single_person_turn_may_send(self):
        self.assertIsNone(source_refusal(review=False, chained=False))
        for conditions in ({"review": True}, {"chained": True}, {"stopped": True}, {"forwarded": True},
                           {"senders": 2}):
            with self.subTest(conditions=conditions):
                self.assertIsNotNone(source_refusal(**{"review": False, "chained": False, **conditions}))

    def target(self, **changes):
        args = {"source_thread": "1.1", "target_thread": "2.2", "channel": "C1", "work_room": True,
                "record": {"session_id": "s", "channel": "C1", "user": "UKIRK"}, "person": "UKIRK",
                "person_allowed": True, **changes}
        return target_refusal(**args)

    def test_target_rules(self):
        self.assertIsNone(self.target())
        cases = {
            "same_thread": {"target_thread": "1.1"},
            "room": {"work_room": False},
            "no_record": {"record": {}},
            "other_channel": {"record": {"session_id": "s", "channel": "C2", "user": "UKIRK"}},
            "other_person": {"person": "UOTHER"},
            "not_allowed": {"person_allowed": False},
        }
        for code, change in cases.items():
            with self.subTest(code=code):
                self.assertEqual(code, self.target(**change))
        for record in (None, {"session_id": "s", "channel": "C1", "user": ""}, {"session_id": "s", "channel": "C1"}):
            with self.subTest(record=record):
                self.assertEqual("no_record", self.target(record=record))

    def test_posted_text_is_escaped_and_linked(self):
        request = ThreadMessageRequest("2.2", "ping <!channel> & <@U1>")
        self.assertEqual("Message from LINK: " + slack_escape("ping <!channel> & <@U1>"),
                         target_thread_text(request, source_link="LINK"))


class EnvelopeAndPromptTest(unittest.TestCase):
    def test_a_thread_message_turn_is_an_operator_and_never_an_approver(self):
        authority = AuthorityPolicy(authorized_users=frozenset({"UKIRK"}), approvers=frozenset({"UKIRK"}))
        envelope = build_authority_envelope(
            authority, sender_id="UKIRK", sender_name="Kirk", channel_id="C1", permission_mode="auto",
            message="m", thread_message_from="1.1",
        )
        payload = json.loads(envelope.splitlines()[1])
        self.assertEqual("authorized_operator", payload["current_sender"]["authority"])
        self.assertFalse(payload["current_sender"]["named_approver"])
        self.assertEqual("1.1", payload["thread_message_from_thread"])
        with self.assertRaises(SafetyError):
            build_authority_envelope(
                authority, sender_id="USTRANGER", sender_name="x", channel_id="C1", permission_mode="auto",
                message="m", thread_message_from="1.1",
            )

    def test_the_prompt_names_the_file_and_its_limits(self):
        text = thread_message_prompt(Path("/w/thread-message.json"))
        for needle in ("/w/thread-message.json", "1-4000 characters", "One message per turn", "no chains",
                       "same room", '"thread"', '"text"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_the_harness_prompt_explains_the_turn_and_offers_the_route_only_with_a_claim_file(self):
        room = review_turn.Room(review_only=False)
        self.addCleanup(room.close)
        kwargs = {
            "transport_python": Path("/py"), "transport_script": Path("/bot.py"),
            "escalation_message_file": Path("/e"), "bundle_claim_file": Path("/b"),
            "parking_claim_file": Path("/p"), "delegation": "",
        }
        without = cargo_chief_safety._build_harness_prompt(room.policy, **kwargs)
        with_route = cargo_chief_safety._build_harness_prompt(
            room.policy, thread_message_claim_file=Path("/w/thread-message.json"), **kwargs)
        self.assertIn("thread_message_from_thread", without)
        self.assertNotIn("/w/thread-message.json", without)
        self.assertIn("/w/thread-message.json", with_route)

    def test_review_turns_never_get_the_route(self):
        source = Path(review_turn.BOT).read_text(encoding="utf-8")
        self.assertIn(
            "thread_message_claim_file=None if policy.review_only else workspace.thread_message_claim_file", source)
        self.assertEqual(2, source.count('"CARGO_CHIEF_THREAD_MESSAGE_FILE"'))


class StartThreadMessageTest(unittest.TestCase):
    """The harness checks the target, posts the message there and starts the turn as the same person."""

    def setUp(self):
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.return_value = {"ts": "9.9"}
        self.turns = []
        self.live = None
        self.on_codex = False
        self.work_room = True
        self.claude_record = {"session_id": "claude-2", "channel": "C1", "user": "UKIRK", "saved_at": 1.0}
        self.codex_record = {"session_id": "codex-2", "channel": "C1", "user": "UKIRK", "saved_at": 1.0}
        self.ns = load(
            slack_client=self.slack,
            _thread_link=lambda channel, ts, fallback: "LINK",
            _notice_room=lambda channel, thread: self.work_room,
            _live_session_for=lambda thread, channel: self.live,
            use_openai_provider=lambda *args, **kwargs: self.on_codex,
            _get_openai_session=lambda thread: "codex-2" if self.on_codex else None,
        )
        # Compiled from bot.py by load(), so replaced afterwards.
        self.ns["_get_session_record"] = lambda thread: self.claude_record
        self.ns["_get_openai_session_record"] = lambda thread: self.codex_record

        def turn(event, **kwargs):
            self.turns.append((event, kwargs, self.live.waking if self.live is not None else None))

        self.ns["process_message_async"] = turn

        class InlineThread:
            def __init__(self, target, args=(), kwargs=None, daemon=None):
                self.run = lambda: target(*args, **(kwargs or {}))

            def start(self):
                self.run()

        self.ns["threading"] = mock.MagicMock(Thread=InlineThread)

    def send(self, thread="7.1", text="PR 12 merged; go ahead", env=ENV):
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertLogs(AUDIT, level="INFO") as logs:
                self.ns["_start_thread_message"](
                    ThreadMessageRequest(thread, text), user_id="UKIRK", channel="C1", channel_type="channel",
                    source_thread="5.1",
                )
        return logs.output

    def posts(self):
        return [(call.kwargs.get("thread_ts"), call.kwargs["text"]) for call in self.slack.chat_postMessage.call_args_list]

    def test_a_quiet_claude_thread_gets_the_post_and_a_resumed_turn_as_the_person(self):
        logs = self.send()
        self.assertEqual([("7.1", "Message from LINK: PR 12 merged; go ahead")], self.posts())
        self.assertIn("OUTCOME:sent_resumed", logs[-1])
        event, kwargs, _ = self.turns[0]
        self.assertEqual(("thread_message", "UKIRK", "C1", "7.1", "9.9"),
                         (event["type"], event["user"], event["channel"], event["thread_ts"], event["ts"]))
        self.assertIn("PR 12 merged; go ahead", event["text"])
        self.assertEqual({"message_from": "5.1", "room_user": "UKIRK", "resume_claude": "claude-2"},
                         kwargs["thread_message"])

    def test_a_live_session_is_woken_and_unpinned_after_its_turn(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=False)
        logs = self.send()
        self.assertIn("OUTCOME:sent_live", logs[-1])
        self.assertEqual({"message_from": "5.1", "room_user": "UKIRK"}, self.turns[0][1]["thread_message"])
        self.assertTrue(self.turns[0][2], "waking while its turn runs")
        self.assertFalse(self.live.waking)

    def test_a_codex_thread_resumes_its_recorded_codex_session(self):
        self.on_codex = True
        self.claude_record = {}
        logs = self.send()
        self.assertIn("OUTCOME:sent_codex", logs[-1])
        self.assertEqual({"message_from": "5.1", "room_user": "UKIRK"}, self.turns[0][1]["thread_message"])

    def assert_refused(self, code, **send):
        logs = self.send(**send)
        self.assertEqual([], self.turns)
        self.assertEqual([("5.1", f"Thread message not sent: {TARGET_REFUSALS[code]}.")], self.posts())
        self.assertIn(f"OUTCOME:refused_{code}", logs[-1])

    def test_the_same_thread_is_refused(self):
        self.assert_refused("same_thread", thread="5.1")

    def test_a_thread_in_another_channel_is_refused(self):
        self.claude_record = {**self.claude_record, "channel": "C2"}
        self.assert_refused("other_channel")

    def test_a_review_only_or_unserved_room_is_refused(self):
        self.work_room = False
        self.assert_refused("room")

    def test_a_thread_with_no_record_is_refused(self):
        self.claude_record = {}
        self.assert_refused("no_record")

    def test_an_old_bare_id_record_is_refused(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = review_turn._session_store(Path(temp.name) / "sessions.json")
        (Path(temp.name) / "sessions.json").write_text('{"7.1": "legacy-id"}')
        self.ns["_get_session_record"] = store["_get_session_record"]
        self.assert_refused("no_record")

    def test_a_cli_registration_naming_no_one_is_refused(self):
        self.claude_record = {**self.claude_record, "user": ""}
        self.assert_refused("no_record")

    def test_another_persons_thread_is_refused(self):
        self.claude_record = {**self.claude_record, "user": "UOTHER"}
        self.assert_refused("other_person")

    def test_another_persons_live_process_is_refused(self):
        self.live = mock.MagicMock(user_id="UOTHER", waking=False)
        self.assert_refused("other_person")
        self.assertFalse(self.live.waking)

    def test_a_person_no_longer_allowed_is_refused(self):
        self.assert_refused("not_allowed", env={"AUTHORIZED_USERS": "UOTHER", "CARGO_CHIEF_APPROVERS": "UOTHER"})

    def test_unconfigured_authority_is_refused(self):
        self.assert_refused("not_allowed", env={})

    def test_a_failed_post_starts_nothing_and_says_so_in_the_source(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=False)
        self.slack.chat_postMessage.side_effect = [RuntimeError("slack down"), {"ts": "1"}]
        logs = self.send()
        self.assertEqual([], self.turns)
        self.assertIn("OUTCOME:failed_RuntimeError", logs[-1])
        self.assertEqual("5.1", self.posts()[-1][0])
        self.assertFalse(self.live.waking)


class SourceTurnTest(unittest.TestCase):
    """Both turn-end sites take the claim; only a plain person turn's claim is acted on."""

    def setUp(self):
        self.room = review_turn.Room(review_only=False)
        self.addCleanup(self.room.close)
        self.workspace = prepare_thread_workspace(self.room.root, channel="D1", thread="5.1")
        self.session = review_turn.FakeSession()
        self.session.user_id = "UKIRK"
        self.session.workspace = self.workspace
        self.session.waking = False
        self.slack = mock.MagicMock()
        self.started = []
        self.during_turn = lambda session: None
        self.claim = {"thread": "7.1", "text": "go"}
        self.stops = set()
        self.codex = False

        def send(session, text):
            if self.claim is not None:
                write_claim(self.workspace.thread_message_claim_file, self.claim)
            self.during_turn(session)

        def run_codex(**kwargs):
            write_claim(self.workspace.thread_message_claim_file, self.claim)
            return "codex-1", self.workspace

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"})),
            _send_to_claude=send,
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _handoff_stops=self.stops,
            _thread_uses_openai=lambda thread: self.codex,
            _get_openai_session=lambda thread: "codex-1" if self.codex else None,
            _run_openai_fallback=run_codex,
            slack_client=self.slack,
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session
        self.ns["_live_sessions"]["5.1"] = self.session
        # A thread-message turn re-checks that its thread's record still names its person.
        self.ns["_get_session_record"] = lambda thread: {"session_id": "claude-1", "channel": "D1", "user": "UKIRK"}
        self.ns["_get_openai_session_record"] = lambda thread: {"session_id": "codex-1", "channel": "D1", "user": "UKIRK"}
        self.ns["_start_thread_message"] = lambda request, **kwargs: self.started.append((request, kwargs))

    def turn(self, user="UKIRK", **kind):
        event = {"type": "message", "user": user, "channel": "D1", "channel_type": "im", "thread_ts": "5.1",
                 "ts": "6.1", "text": "carry on"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertLogs(AUDIT, level="DEBUG") as logs:
                logging.getLogger(AUDIT).debug("turn")
                self.ns["process_message_async"](event, **kind)
        return logs.output

    def refusals(self):
        return [call.kwargs["text"] for call in self.slack.chat_postMessage.call_args_list
                if call.kwargs["text"].startswith("Thread message not sent")]

    def test_a_plain_claude_turn_sends_its_message(self):
        self.turn()
        self.assertEqual([(ThreadMessageRequest("7.1", "go"),
                           {"user_id": "UKIRK", "channel": "D1", "channel_type": "im", "source_thread": "5.1"})],
                         self.started)
        self.assertFalse(os.path.lexists(self.workspace.thread_message_claim_file))

    def test_a_plain_codex_turn_sends_its_message(self):
        self.codex = True
        self.turn()
        self.assertEqual("7.1", self.started[0][0].thread)
        self.assertEqual("UKIRK", self.started[0][1]["user_id"])
        self.assertFalse(os.path.lexists(self.workspace.thread_message_claim_file))

    def test_a_stopped_turn_discards_it(self):
        self.during_turn = lambda session: self.stops.add("5.1")
        logs = self.turn()
        self.assertEqual([], self.started)
        self.assertEqual(["Thread message not sent: the turn was stopped"], self.refusals())
        self.assertIn("OUTCOME:refused_source", logs[-1])
        self.assertFalse(os.path.lexists(self.workspace.thread_message_claim_file))

    def test_a_turn_two_people_wrote_into_cannot_send(self):
        self.during_turn = lambda session: session.turn_senders.add("UOTHER")
        self.turn()
        self.assertEqual([], self.started)
        self.assertEqual(1, len(self.refusals()))

    def test_a_failed_turn_never_sends_and_the_next_turn_discards_the_claim(self):
        self.session.proc.poll.return_value = 0
        self.ns["TurnReporter"] = lambda **kwargs: mock.MagicMock(noticed_no_reply=False, active=False)
        self.turn()
        self.assertEqual([], self.started)
        self.assertTrue(os.path.lexists(self.workspace.thread_message_claim_file))
        self.session.proc.poll.return_value = None
        self.claim = None
        self.turn()
        self.assertEqual([], self.started)
        self.assertFalse(os.path.lexists(self.workspace.thread_message_claim_file))

    def test_no_chains_from_any_harness_started_turn(self):
        kinds = {
            "thread_message": ("UKIRK", {"thread_message": {"message_from": "3.1", "room_user": "UKIRK"}}),
            "review_notice": ("UPEER", {"review_notice": {"pr": PR, "refused": "", "room_user": "UKIRK"}}),
            "peer_turn": ("UPEER", {"peer_turn": {"room_user": "UKIRK"}}),
            "handoff_from": ("UKIRK", {"handoff_from": "3.1"}),
            "restart_note": ("UKIRK", {"restart_resume": {"at": "now", "note": True}}),
            "restart_resume": ("UKIRK", {"restart_resume": {"at": "now"}}),
        }
        for name, (user, kind) in kinds.items():
            for codex in (False, True):
                if codex and name == "peer_turn":
                    continue  # a peer never reaches a Codex thread at all
                with self.subTest(kind=name, codex=codex):
                    self.codex = codex
                    self.slack.chat_postMessage.reset_mock()
                    self.turn(user=user, **kind)
                    self.assertEqual([], self.started)
                    self.assertEqual(1, len(self.refusals()))
                    self.assertIn("only a turn a person started", self.refusals()[0])

    def test_the_codex_runner_discards_the_claim_on_a_stopped_failed_or_withheld_turn(self):
        tree = ast.parse(Path(review_turn.BOT).read_text(encoding="utf-8"))
        runner = next(node for node in tree.body
                      if isinstance(node, ast.FunctionDef) and node.name == "_run_openai_fallback")
        source = ast.unparse(runner)
        self.assertEqual(2, source.count("discard_thread_message_claim(workspace.thread_message_claim_file)"))
        guarded = source.index("if stopped or result.error or attempted or (verification_status is not None):")
        self.assertLess(guarded, source.rindex("discard_thread_message_claim(workspace.thread_message_claim_file)"))

    def test_stop_and_turn_start_discard_the_claim(self):
        source = Path(review_turn.BOT).read_text(encoding="utf-8")
        self.assertIn("discard_thread_message_claim(session.workspace.thread_message_claim_file)", source)
        stop = source[source.index("def _maybe_stop_from_message"):]
        self.assertIn("discard_thread_message_claim(workspace.thread_message_claim_file)", stop)


class TargetTurnTest(unittest.TestCase):
    """The messaged thread's turn: its recorded person, restricted authority, and the notice wake rules."""

    def setUp(self):
        self.room = review_turn.Room(review_only=False)
        self.addCleanup(self.room.close)
        self.session = review_turn.FakeSession()
        self.session.user_id = "UKIRK"
        self.session.waking = False
        self.session.workspace = prepare_thread_workspace(self.room.root, channel="D1", thread="7.1")
        self.sent = []
        self.posts = []
        self.created = []
        self.handoffs = []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])

        def create(thread_ts, channel, **kwargs):
            self.created.append(kwargs)
            return self.session

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=lambda session, text: self.sent.append(text),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: self.handoffs.append(kwargs),
            _notice_room=lambda channel, thread: True,
            slack_client=self.slack,
        )
        self.ns["_get_or_create_live_session"] = create
        self.record = {"session_id": "claude-2", "channel": "D1", "user": "UKIRK"}
        self.codex_record = {"session_id": "codex-2", "channel": "D1", "user": "UKIRK"}
        self.ns["_get_session_record"] = lambda thread: self.record
        self.ns["_get_openai_session_record"] = lambda thread: self.codex_record

    def deliver(self, resume=True, env=ENV):
        event = {"type": "thread_message", "user": "UKIRK", "channel": "D1", "channel_type": "im",
                 "thread_ts": "7.1", "ts": "9.9", "text": "Message your own session sent: go"}
        message = {"message_from": "5.1", "room_user": "UKIRK"}
        if resume:
            message["resume_claude"] = "claude-2"
        with mock.patch.dict(os.environ, env, clear=True):
            self.ns["process_message_async"](event, thread_message=message)

    def payload(self):
        return json.loads(self.sent[-1].split("\n\n", 1)[-1].splitlines()[1])

    def test_a_quiet_thread_resumes_its_recorded_session_as_an_operator_never_an_approver(self):
        self.deliver()
        self.assertEqual(1, len(self.created))
        self.assertEqual(("UKIRK", False, "claude-2"),
                         (self.created[0]["user_id"], self.created[0]["existing_only"],
                          self.created[0]["resume_session"]))
        payload = self.payload()
        self.assertEqual("authorized_operator", payload["current_sender"]["authority"])
        self.assertFalse(payload["current_sender"]["named_approver"], "UKIRK is an approver, but not here")
        self.assertEqual("5.1", payload["thread_message_from_thread"])
        self.ns["_reply_routes"].claim.assert_not_called()
        self.assertTrue(self.handoffs[0]["from_handoff"], "a messaged turn cannot hand off")
        self.assertEqual([], self.posts)

    def test_a_live_idle_session_takes_it_without_a_spawn(self):
        self.ns["_live_sessions"]["7.1"] = self.session
        self.deliver(resume=False)
        self.assertTrue(self.created[0]["existing_only"])
        self.assertEqual(1, len(self.sent))

    def test_without_a_live_session_or_a_resume_it_leaves_the_idle_note(self):
        self.deliver(resume=False)
        self.assertEqual([], self.created)
        self.assertEqual([IDLE], self.posts)

    def test_a_running_turn_is_waited_for_never_steered(self):
        self.session.turn_lock.acquire()
        self.ns["_live_sessions"]["7.1"] = self.session
        waits = []

        def wait(thread, notice):
            waits.append(thread)
            self.assertEqual([], self.sent, "nothing is written into the running turn")
            self.session.turn_lock.release()

        self.ns["_wait_for_thread_turn"] = wait
        self.deliver(resume=False)
        self.assertEqual(["7.1"], waits)
        self.assertEqual(1, len(self.sent))
        self.assertNotIn("(steered into running turn)", str(self.ns["audit_interaction"].call_args_list))

    def test_another_persons_live_process_leaves_the_note(self):
        self.session.user_id = "UOTHER"
        self.ns["_live_sessions"]["7.1"] = self.session
        self.deliver(resume=False)
        self.assertEqual([], self.sent)
        self.assertEqual([IDLE], self.posts)

    def test_a_person_no_longer_allowed_runs_nothing(self):
        self.deliver(env={"AUTHORIZED_USERS": "UOTHER", "CARGO_CHIEF_APPROVERS": "UOTHER"})
        self.assertEqual(([], []), (self.created, self.sent))

    def test_sessions_full_waits_then_rechecks_the_person(self):
        attempts = []

        def full_once(thread_ts, channel, **kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise self.ns["_SessionsFull"]()
            return self.session

        self.ns["_get_or_create_live_session"] = full_once
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: True
        self.deliver()
        self.assertEqual(2, len(attempts))
        self.assertEqual(1, len(self.sent))

        attempts.clear()
        self.sent.clear()

        def revoke(thread, deadline):
            os.environ["AUTHORIZED_USERS"] = os.environ["CARGO_CHIEF_APPROVERS"] = "UOTHER"
            return True

        self.ns["_wait_for_work_slot"] = revoke
        with self.assertLogs(AUDIT, level="INFO") as logs:
            self.deliver()
        self.assertEqual([], self.sent)
        self.assertEqual([IDLE], self.posts)
        self.assertIn("THREAD_MESSAGE | CHANNEL:D1 | FROM:5.1 | TO:7.1 | OUTCOME:idle_config_changed", logs.output[-1])

    def test_a_thread_now_on_codex_is_not_resumed_there(self):
        self.ns["_thread_uses_openai"] = lambda thread: True
        runs = []
        self.ns["_run_openai_fallback"] = lambda **kwargs: runs.append(kwargs)
        with self.assertLogs(AUDIT, level="INFO") as logs:
            self.deliver()
        self.assertEqual(([], []), (runs, self.created))
        self.assertEqual([IDLE], self.posts)
        self.assertIn("OUTCOME:idle_moved_to_codex", logs.output[-1])

    def test_a_codex_thread_resumes_only_its_recorded_codex_session(self):
        self.ns["_thread_uses_openai"] = lambda thread: True
        self.ns["_get_openai_session"] = lambda thread: "codex-2"
        runs = []
        self.ns["_run_openai_fallback"] = lambda **kwargs: runs.append(kwargs) or ("codex-2", self.session.workspace)
        self.deliver(resume=False)
        self.assertEqual(1, len(runs))
        self.assertTrue(self.handoffs[0]["from_handoff"])
        self.assertNotIn("Something went wrong", " ".join(self.posts))
        self.assertTrue(runs[0]["resume_only"])
        self.assertEqual("UKIRK", runs[0]["user_id"])

    def test_a_thread_message_turn_is_never_journaled(self):
        journal = mock.MagicMock()
        self.ns["_journal"] = journal
        self.ns["_journal_turn"] = threading.local()
        self.ns["functools"] = functools
        calls = []
        self.ns["_journaled"](lambda *args: calls.append(args))({"ts": "1"}, thread_message={"message_from": "5.1"})
        self.assertEqual(1, len(calls))
        self.assertNotIn("add", [call.args[0] for call in journal.call_args_list])

    def test_the_idle_text_and_audit_name_the_message(self):
        self.assertEqual(IDLE, self.ns["_notice_idle_text"]({"message_from": "5.1"}))
        with self.assertLogs(AUDIT, level="INFO") as logs:
            self.ns["_post_notice_idle"]("C1", "7.1", {"message_from": "5.1"}, "idle_full")
        self.assertIn("THREAD_MESSAGE | CHANNEL:C1 | FROM:5.1 | TO:7.1 | OUTCOME:idle_full", logs.output[0])


class DirectMessageTest(unittest.TestCase):
    """Within one 1:1 DM, a thread may message another thread of the same person; nowhere else in DMs."""

    DM_CONFIG = {"dm_users": {"UKIRK": {"root": "/r"}}}

    def setUp(self):
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.return_value = {"ts": "9.9"}
        self.slack.conversations_info.return_value = {"channel": {"id": "D1", "is_im": True, "user": "UKIRK"}}
        self.turns = []
        self.live = None
        self.on_codex = False
        self.claude_record = {"session_id": "claude-2", "channel": "D1", "user": "UKIRK", "saved_at": 1.0}
        self.codex_record = {"session_id": "codex-2", "channel": "D1", "user": "UKIRK", "saved_at": 1.0}
        self.ns = load(
            slack_client=self.slack,
            _thread_link=lambda channel, ts, fallback: "LINK",
            _live_session_for=lambda thread, channel: self.live,
            use_openai_provider=lambda *args, **kwargs: self.on_codex,
            _get_openai_session=lambda thread: "codex-2" if self.on_codex else None,
            _load_model_config=lambda: self.DM_CONFIG,
            is_default_room=cargo_chief_safety.is_default_room,
        )
        # The real review-notice room rule, compiled so the DM rule is shown not to widen it.
        tree = ast.parse(Path(review_turn.BOT).read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in ("_notice_room", "_known_default_thread")]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(review_turn.BOT), "exec"), self.ns)
        self.ns["_get_session_record"] = lambda thread: self.claude_record
        self.ns["_get_openai_session_record"] = lambda thread: self.codex_record
        self.ns["process_message_async"] = lambda event, **kwargs: self.turns.append((event, kwargs))

        class InlineThread:
            def __init__(self, target, args=(), kwargs=None, daemon=None):
                self.run = lambda: target(*args, **(kwargs or {}))

            def start(self):
                self.run()

        self.ns["threading"] = mock.MagicMock(Thread=InlineThread)

    def send(self, channel="D1", channel_type="im"):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertLogs(AUDIT, level="INFO") as logs:
                self.ns["_start_thread_message"](
                    ThreadMessageRequest("7.1", "go"), user_id="UKIRK", channel=channel, channel_type=channel_type,
                    source_thread="5.1",
                )
        return logs.output[-1]

    def target_posts(self):
        return [call.kwargs["text"] for call in self.slack.chat_postMessage.call_args_list
                if call.kwargs.get("thread_ts") == "7.1"]

    def test_a_quiet_claude_thread_in_the_same_dm_is_resumed(self):
        self.assertIn("OUTCOME:sent_resumed", self.send())
        self.assertEqual(["Message from LINK: go"], self.target_posts())
        event, kwargs = self.turns[0]
        self.assertEqual(("D1", "im", "UKIRK"), (event["channel"], event["channel_type"], event["user"]))
        self.assertEqual("claude-2", kwargs["thread_message"]["resume_claude"])

    def test_a_live_session_in_the_same_dm_takes_it(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=False)
        self.assertIn("OUTCOME:sent_live", self.send())
        self.assertEqual(1, len(self.turns))

    def test_a_codex_thread_in_the_same_dm_resumes_its_codex_session(self):
        self.on_codex = True
        self.assertIn("OUTCOME:sent_codex", self.send())
        self.assertNotIn("resume_claude", self.turns[0][1]["thread_message"])

    def test_the_counterpart_is_cached_after_one_confirmed_lookup(self):
        self.send()
        self.send()
        self.assertEqual(1, self.slack.conversations_info.call_count)

    def test_a_record_naming_another_person_is_refused(self):
        self.claude_record = {**self.claude_record, "user": "UOTHER"}
        self.assertIn("OUTCOME:refused_other_person", self.send())
        self.assertEqual(([], []), (self.turns, self.target_posts()))

    def test_a_dm_whose_counterpart_is_someone_else_is_refused(self):
        self.slack.conversations_info.return_value = {"channel": {"id": "D1", "is_im": True, "user": "UOTHER"}}
        self.assertIn("OUTCOME:refused_room", self.send())
        self.assertEqual([], self.turns)

    def test_a_group_dm_is_refused(self):
        self.slack.conversations_info.return_value = {"channel": {"id": "G1", "is_mpim": True, "is_im": False}}
        for channel, channel_type in (("G1", "mpim"), ("D1", "mpim")):
            with self.subTest(channel=channel, channel_type=channel_type):
                self.claude_record = {**self.claude_record, "channel": channel}
                self.assertIn("OUTCOME:refused_room", self.send(channel=channel, channel_type=channel_type))
        self.assertEqual([], self.turns)

    def test_a_failed_counterpart_lookup_is_refused_and_not_cached(self):
        self.slack.conversations_info.side_effect = RuntimeError("slack down")
        self.assertIn("OUTCOME:refused_room", self.send())
        self.assertEqual({}, self.ns["_dm_counterpart_cache"])
        self.slack.conversations_info.side_effect = None
        self.slack.conversations_info.return_value = {"channel": {"id": "D1", "is_im": True}}
        self.assertIn("OUTCOME:refused_room", self.send(), "an im Slack reports without its person")
        self.assertEqual([], self.turns)

    def test_a_dm_listed_as_a_configured_room_follows_its_entry(self):
        self.DM_CONFIG = {"channels": {"D1": {"review_only": True}}, "dm_users": {"UKIRK": {}}}
        self.assertIn("OUTCOME:refused_room", self.send())
        self.slack.conversations_info.assert_not_called()

    def test_the_re_check_after_a_slot_wait_applies_the_dm_rule(self):
        policy = object()
        self.ns["resolve_room_policy"] = lambda config, channel, user: policy
        admitted = self.ns["_thread_message_still_admitted"]
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertTrue(admitted("UKIRK", "D1", "7.1", "im", policy))
            self.ns["_dm_counterpart_cache"].clear()
            self.slack.conversations_info.side_effect = RuntimeError("slack down")
            self.assertFalse(admitted("UKIRK", "D1", "7.1", "im", policy))

    def test_a_review_notice_in_a_dm_is_still_never_resumed(self):
        self.assertFalse(self.ns["_notice_room"]("D1", "7.1"))
        ns = review_turn.load(
            slack_client=self.slack, _review_notices=mock.MagicMock(),
            _notice_room=self.ns["_notice_room"], _live_session_for=lambda thread, channel: None,
            REVIEW_NOTICE_IDLE="ended {pr}", REVIEW_NOTICE_MESSAGE="read {pr}",
        )
        turns = []
        ns["process_message_async"] = lambda event, **kwargs: turns.append(kwargs)
        ns["_claude_notice_user"] = lambda *args: ("UKIRK", "claude-1")
        ns["_codex_notice_user"] = lambda *args: "UKIRK"
        with self.assertLogs(AUDIT, level="INFO") as logs:
            ns["_start_review_notice"]({"pr": "P", "channel": "D1", "thread": "7.1", "at": 1.0, "user": "UKIRK"},
                                       {"user": "UPEER", "thread_ts": "7.2"})
        self.assertEqual([], turns)
        self.assertIn("OUTCOME:idle", logs.output[-1])
        source = Path(review_turn.BOT).read_text(encoding="utf-8")
        self.assertEqual(4, source.count("_thread_message_room("),
                         "definition, start, re-check and the PR wait room check (_pr_wait_room_ok) only")


class ReviewFixTurnTest(unittest.TestCase):
    """Fixes from the local review, exercised on the messaged thread's turn."""

    def setUp(self):
        self.room = review_turn.Room(review_only=False)
        self.addCleanup(self.room.close)
        self.session = review_turn.FakeSession()
        self.session.user_id = "UKIRK"
        self.session.waking = 0
        self.session.workspace = prepare_thread_workspace(self.room.root, channel="D1", thread="7.1")
        self.sent, self.posts = [], []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.peers = frozenset({"UPEER"})
        self.openai = False
        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=self.peers),
            _send_to_claude=lambda session, text: self.sent.append(text),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _notice_room=lambda channel, thread: True,
            _thread_uses_openai=lambda thread: self.openai,
            slack_client=self.slack,
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session
        self.record = {"session_id": "claude-2", "channel": "D1", "user": "UKIRK"}
        self.ns["_get_session_record"] = lambda thread: self.record
        self.ns["_get_openai_session_record"] = lambda thread: {}
        self.ns["_live_sessions"]["7.1"] = self.session

    def message(self, env=ENV):
        event = {"type": "thread_message", "user": "UKIRK", "channel": "D1", "channel_type": "im",
                 "thread_ts": "7.1", "ts": "9.9", "text": "go"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertLogs(AUDIT, level="DEBUG") as logs:
                logging.getLogger(AUDIT).debug("turn")
                self.ns["process_message_async"](event, thread_message={"message_from": "5.1", "room_user": "UKIRK"})
        return logs.output

    def review_notice(self):
        event = {"type": "review_notice", "user": "UPEER", "channel": "D1", "channel_type": "im",
                 "thread_ts": "7.1", "ts": "9.9", "text": f"read {PR}"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertLogs(AUDIT, level="DEBUG") as logs:
                logging.getLogger(AUDIT).debug("turn")
                self.ns["process_message_async"](event, review_notice={"pr": PR, "refused": "", "room_user": "UKIRK"})
        return logs.output

    def busy_then(self, during_wait):
        """The session is mid-turn; ``during_wait`` runs while the message waits, then the turn ends."""
        self.session.turn_lock.acquire()

        def wait(thread, queue_notice):
            during_wait()
            self.session.turn_lock.release()

        self.ns["_wait_for_thread_turn"] = wait

    # 1: re-admission after the reroute wait
    def test_a_person_revoked_while_waiting_behind_a_turn_leaves_the_note(self):
        self.busy_then(lambda: os.environ.update(AUTHORIZED_USERS="UOTHER", CARGO_CHIEF_APPROVERS="UOTHER"))
        logs = self.message()
        self.assertEqual([], self.sent)
        self.assertEqual([IDLE], self.posts)
        self.assertIn("THREAD_MESSAGE | CHANNEL:D1 | FROM:5.1 | TO:7.1 | OUTCOME:idle_config_changed", logs[-1])

    def test_a_peer_removed_while_a_review_notice_waits_behind_a_turn_leaves_the_note(self):
        def remove_peer():
            self.peers = frozenset()

        self.busy_then(remove_peer)
        # A review notice steers into a running turn, so make the wait a Codex turn holding the thread.
        self.session.turn_lock.release()
        running = {"codex": True}
        self.ns["_thread_turn_running"] = lambda thread: running["codex"]

        def wait(thread, queue_notice):
            remove_peer()
            running["codex"] = False

        self.ns["_wait_for_thread_turn"] = wait
        logs = self.review_notice()
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn(f"REVIEW_NOTICE | CHANNEL:D1 | THREAD:7.1 | PR:{PR} | OUTCOME:idle_config_changed", logs[-1])

    # 2: the record must still name the person on the live path, and after a wait
    def test_a_live_session_whose_record_changed_is_not_messaged(self):
        self.record = {**self.record, "user": "UOTHER"}
        logs = self.message()
        self.assertEqual([], self.sent)
        self.assertEqual([IDLE], self.posts)
        self.assertIn("OUTCOME:idle_record_changed", logs[-1])

    def test_the_post_wait_recheck_requires_the_record_to_name_the_person(self):
        policy = self.room.policy
        admitted = self.ns["_thread_message_still_admitted"]
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertTrue(admitted("UKIRK", "D1", "7.1", "im", policy))
            self.record = {**self.record, "user": "UOTHER"}
            self.assertFalse(admitted("UKIRK", "D1", "7.1", "im", policy))
            self.record = {**self.record, "user": "UKIRK", "channel": "D2"}
            self.assertFalse(admitted("UKIRK", "D1", "7.1", "im", policy))

    # 4: every idle exit is audited, and review notices keep their audit text
    def test_every_idle_exit_of_a_thread_message_is_audited(self):
        del self.ns["_live_sessions"]["7.1"]
        logs = self.message()
        self.assertIn("THREAD_MESSAGE | CHANNEL:D1 | FROM:5.1 | TO:7.1 | OUTCOME:idle_no_session", logs[-1])

        self.ns["_live_sessions"]["7.1"] = self.session
        self.busy_then(lambda: setattr(self, "openai", True))
        logs = self.message()
        self.assertIn("OUTCOME:idle_provider_changed", logs[-1])

        self.openai = False
        self.session.user_id = "UOTHER"
        logs = self.message()
        self.assertIn("OUTCOME:idle_other_user", logs[-1])
        self.assertEqual([IDLE] * 3, self.posts)

    def test_a_thread_message_on_a_thread_with_no_codex_session_is_audited(self):
        self.openai = True
        self.ns["_get_openai_session"] = lambda thread: None
        logs = self.message()
        self.assertIn("OUTCOME:idle_no_session", logs[-1])
        self.assertEqual([IDLE], self.posts)

    def test_a_review_notice_idle_keeps_its_audit_text(self):
        del self.ns["_live_sessions"]["7.1"]
        logs = self.review_notice()
        self.assertIn(f"REVIEW_NOTICE | CHANNEL:D1 | THREAD:7.1 | PR:{PR} | OUTCOME:idle_no_session", logs[-1])
        self.assertEqual([f"ended {PR}"], self.posts)

    # 7: stop cancels a waiting thread message
    def stop_during(self):
        for event in list(self.ns["_quick_cancels"].get("7.1", ())):
            event.set()

    def test_stop_while_waiting_behind_a_turn_drops_the_message(self):
        self.busy_then(self.stop_during)
        logs = self.message()
        self.assertEqual(([], []), (self.sent, self.posts))
        self.assertIn("THREAD_MESSAGE | CHANNEL:D1 | FROM:5.1 | TO:7.1 | OUTCOME:stopped", logs[-1])
        self.assertEqual({}, self.ns["_quick_cancels"], "the cancel is unregistered after the wait")

    def test_stop_while_waiting_for_a_work_slot_drops_the_message(self):
        attempts = []

        def full(*args, **kwargs):
            attempts.append(kwargs)
            raise self.ns["_SessionsFull"]()

        del self.ns["_live_sessions"]["7.1"]
        self.ns["_get_or_create_live_session"] = full
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: self.stop_during() or True
        event = {"type": "thread_message", "user": "UKIRK", "channel": "D1", "channel_type": "im",
                 "thread_ts": "7.1", "ts": "9.9", "text": "go"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertLogs(AUDIT, level="INFO") as logs:
                self.ns["process_message_async"](event, thread_message={
                    "message_from": "5.1", "room_user": "UKIRK", "resume_claude": "claude-2"})
        self.assertEqual(1, len(attempts))
        self.assertEqual(([], []), (self.sent, self.posts))
        self.assertIn("OUTCOME:stopped", logs.output[-1])

    def test_a_review_notice_wait_is_not_cancellable_by_the_thread_message_rule(self):
        source = ast.unparse(next(node for node in ast.parse(Path(review_turn.BOT).read_text()).body
                                  if isinstance(node, ast.FunctionDef) and node.name == "process_message_async"))
        self.assertIn("if not thread_message:\n            wait()\n            return False", source)


class ReviewFixSourceTest(unittest.TestCase):
    """A SKIP reply still acts on the turn's claims (fix 3)."""

    def setUp(self):
        self.room = review_turn.Room(review_only=False)
        self.addCleanup(self.room.close)
        self.workspace = prepare_thread_workspace(self.room.root, channel="D1", thread="5.1")
        self.session = review_turn.FakeSession()
        self.session.user_id = "UKIRK"
        self.session.workspace = self.workspace
        self.started, self.handoffs = [], []

        def send(session, text):
            write_claim(self.workspace.thread_message_claim_file, {"thread": "7.1", "text": "go"})
            session._on_text("SKIP")

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=send,
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: "HANDOFF",
            _handoff_stops=set(),
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session
        self.ns["_start_thread_message"] = lambda request, **kwargs: self.started.append(request)
        self.ns["_start_handoff"] = lambda request, **kwargs: self.handoffs.append(request)

    def test_a_skipped_reply_still_sends_the_message_and_the_handoff(self):
        event = {"type": "message", "user": "UKIRK", "channel": "D1", "channel_type": "channel", "thread_ts": "5.1",
                 "ts": "6.1", "text": "fyi"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)
        self.assertEqual(["HANDOFF"], self.handoffs)
        self.assertEqual([ThreadMessageRequest("7.1", "go")], self.started)
        self.ns["audit_interaction"].assert_not_called()


class ReviewFixStartTest(unittest.TestCase):
    """Start-side fixes: the limit-pause refusal, pins as a count, the runner's failure path."""

    def setUp(self):
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.return_value = {"ts": "9.9"}
        self.live = None
        self.paused = False
        self.on_codex = False
        self.codex_record = {}
        self.ns = load(
            slack_client=self.slack,
            _thread_link=lambda channel, ts, fallback: "LINK",
            _notice_room=lambda channel, thread: True,
            _live_session_for=lambda thread, channel: self.live,
            use_openai_provider=lambda *args, **kwargs: self.on_codex,
            _limit_paused=lambda: self.paused,
            _get_openai_session=lambda thread: None,
        )
        self.ns["_get_session_record"] = lambda thread: {"session_id": "c", "channel": "C1", "user": "UKIRK"}
        self.ns["_get_openai_session_record"] = lambda thread: self.codex_record
        self.turns = []

        class InlineThread:
            def __init__(self, target, args=(), kwargs=None, daemon=None):
                self.run = lambda: target(*args, **(kwargs or {}))

            def start(self):
                self.run()

        self.ns["threading"] = mock.MagicMock(Thread=InlineThread, Lock=threading.Lock)

    def send(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertLogs(AUDIT, level="INFO") as logs:
                self.ns["_start_thread_message"](
                    ThreadMessageRequest("7.1", "go"), user_id="UKIRK", channel="C1", channel_type="channel",
                    source_thread="5.1",
                )
        return logs.output

    # 6
    def test_a_limit_pause_with_no_codex_session_says_so(self):
        self.on_codex = self.paused = True
        logs = self.send()
        self.assertIn("OUTCOME:refused_limit_paused", logs[-1])
        self.assertEqual(f"Thread message not sent: {TARGET_REFUSALS['limit_paused']}.",
                         self.slack.chat_postMessage.call_args.kwargs["text"])

    def test_a_codex_thread_without_a_record_outside_a_pause_is_no_record(self):
        self.on_codex = True
        self.assertIn("OUTCOME:refused_no_record", self.send()[-1])

    def test_the_limit_pause_code_is_only_for_a_missing_codex_record(self):
        args = {"source_thread": "1.1", "target_thread": "2.2", "channel": "C1", "work_room": True,
                "person": "UKIRK", "person_allowed": True, "limit_paused": True}
        self.assertEqual("limit_paused", target_refusal(record={}, **args))
        self.assertIsNone(target_refusal(record={"session_id": "s", "channel": "C1", "user": "UKIRK"}, **args))

    # 8
    def test_two_wakes_pin_twice_and_each_runner_releases_one(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=1)  # a review notice already holds one pin
        seen = []
        self.ns["process_message_async"] = lambda event, **kwargs: seen.append(self.live.waking)
        self.send()
        self.assertEqual([2], seen)
        self.assertEqual(1, self.live.waking, "the review notice's pin is still held")
        self.ns["_unpin_waking"](self.live)
        self.ns["_unpin_waking"](self.live)
        self.assertEqual(0, self.live.waking, "never below zero")

    def test_eviction_skips_any_pinned_session(self):
        def session(pins):
            return mock.MagicMock(waking=pins, **{"background_agents.running.return_value": False})

        self.ns["_waiting_threads"] = lambda: set()
        self.ns["_unresumable_waiters"] = lambda work: set()
        candidates, _ = self.ns["_eviction_candidates"]({"a": session(0), "b": session(1), "c": session(2)})
        self.assertEqual(["a"], sorted(candidates))

    def test_the_review_notice_runner_releases_only_its_own_pin(self):
        live = mock.MagicMock(user_id="UKIRK", waking=1)  # a thread message's pin
        ns = review_turn.load(
            slack_client=self.slack, _review_notices=mock.MagicMock(), _notice_room=lambda channel, thread: True,
            _live_session_for=lambda thread, channel: live,
            REVIEW_NOTICE_IDLE="ended {pr}", REVIEW_NOTICE_MESSAGE="read {pr}",
        )
        seen = []
        ns["process_message_async"] = lambda event, **kwargs: seen.append(live.waking)
        ns["_start_review_notice"]({"pr": "P", "channel": "C1", "thread": "7.1", "at": 1.0, "user": "UKIRK"},
                                   {"user": "UPEER", "thread_ts": "7.2"})
        self.assertEqual([2], seen)
        self.assertEqual(1, live.waking)

    # 9
    def test_a_runner_that_raises_is_audited_noted_and_unpinned(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=0)

        def boom(event, **kwargs):
            raise RuntimeError("x")

        self.ns["process_message_async"] = boom
        logs = self.send()
        self.assertIn("THREAD_MESSAGE | CHANNEL:C1 | FROM:5.1 | TO:7.1 | OUTCOME:error_RuntimeError", logs[-1])
        self.assertEqual(("7.1", IDLE), (self.slack.chat_postMessage.call_args.kwargs["thread_ts"],
                                        self.slack.chat_postMessage.call_args.kwargs["text"]))
        self.assertEqual(0, self.live.waking)

    # 10
    def test_a_failed_failure_note_is_logged_by_type(self):
        self.slack.chat_postMessage.side_effect = RuntimeError("slack down")
        with self.assertLogs("test-review-turn", level="WARNING") as logs:
            self.send()
        self.assertIn("Could not post the thread message failure in 5.1: RuntimeError", logs.output[-1])


class ReviewFixClaimTest(unittest.TestCase):
    """Fixes 5 and 12: one shared reader, and every decode failure is a SafetyError."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.claim = Path(self.temp.name) / "claim.json"

    def test_decode_failures_are_safety_errors_for_both_claims(self):
        bad = {
            "bad utf-8": b'{"thread": "1.2", "text": "\xff"}',
            "deep nesting": b"[" * 5000 + b"]" * 5000,
            "oversized integer": b'{"thread": 1' + b"1" * 5000 + b', "text": "x"}',
        }
        for reader in (consume_thread_message_claim, thread_handoff_module.consume_handoff_claim):
            for name, data in bad.items():
                with self.subTest(reader=reader.__name__, case=name):
                    self.claim.write_bytes(data)
                    with self.assertRaises(SafetyError):
                        reader(self.claim)
                    self.assertFalse(os.path.lexists(self.claim))

    def test_the_reader_is_shared(self):
        self.assertIs(thread_handoff_module.consume_claim, thread_message.consume_claim)
        self.assertIs(thread_handoff_module.read_claim_json, thread_message.read_claim_json)


class ReviewFixWiringTest(unittest.TestCase):
    """Fixes 11, 13 and 14 in the source."""

    def setUp(self):
        self.source = Path(review_turn.BOT).read_text(encoding="utf-8")
        tree = ast.parse(self.source)
        self.functions = {node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)}

    def test_one_chained_predicate_feeds_all_four_sites(self):
        process = self.functions["process_message_async"]
        self.assertIn("harness_chained = bool(handoff_from or review_notice or peer_turn or thread_message or intake_notice)", process)
        self.assertEqual(2, process.count("from_handoff=harness_chained or restart_note"))
        # Two thread-message takes and two PR-wait takes.
        self.assertEqual(4, process.count("chained=harness_chained or bool(restart_resume)"))

    def test_log_text_shared_with_thread_messages_is_kind_neutral(self):
        self.assertNotIn("Review hand-back for thread", self.source)
        self.assertNotIn("Could not post the review notice note", self.source)

    def test_one_resume_target_lookup(self):
        for name in ("_start_thread_message", "_codex_notice_user", "_claude_notice_user",
                     "_thread_message_still_admitted"):
            with self.subTest(name=name):
                self.assertIn("_thread_resume_target(", self.functions[name])
        self.assertNotIn("saved_at", self.functions["_thread_resume_target"])
        self.assertIn("saved_at", self.functions["_notice_record_user"])


if __name__ == "__main__":
    unittest.main()
