import ast
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

import thread_handoff
import cargo_chief_safety
from cargo_chief_safety import (
    HANDOFF_CLAIM_NAME,
    check_bundle_handoff,
    consume_bundle_claim,
    resolve_thread_bundle,
    ticket_keys,
    transfer_bundle,
    AuthorityPolicy,
    SafetyError,
    ThreadWorkspace,
    build_authority_envelope,
    handoff_prompt,
    prepare_thread_workspace,
)
from governed_delegation import BUDGET_UNIT, DelegationError, budget_status, delegation_verification_status
from thread_handoff import (
    HandoffRequest,
    consume_handoff_claim,
    discard_handoff_claim,
    handoff_refusal,
    handoff_room_refusal,
    new_thread_text,
    read_handoff_claim,
    source_thread_text,
)

BOT = Path(__file__).parents[1] / "bot.py"


def _bot_function(name):
    tree = ast.parse(BOT.read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)


def _compile(names, namespace):
    functions = [_bot_function(name) for name in names]
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(BOT), "exec"), namespace)
    return namespace


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.claim = Path(self.tmp.name) / HANDOFF_CLAIM_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, data):
        self.claim.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")

    def test_a_claim_may_name_a_well_formed_bundle(self):
        self.write({"title": "CN-9546 rotate", "brief": "b", "bundle": "CN-9546-rotate-key"})
        self.assertEqual(HandoffRequest("CN-9546 rotate", "b", "CN-9546-rotate-key"), consume_handoff_claim(self.claim))
        for bundle in ("../escape", "CN-9546", 7, "cn-1-x"):
            self.write({"title": "t", "brief": "b", "bundle": bundle})
            with self.assertRaisesRegex(SafetyError, "handoff bundle"):
                read_handoff_claim(self.claim)
        self.write({"title": "t", "brief": "b", "extra": "x"})
        with self.assertRaisesRegex(SafetyError, "optional"):
            read_handoff_claim(self.claim)

    def test_a_claim_may_name_a_room_by_id(self):
        self.write({"title": "CN-1 x", "brief": "b", "channel": "C0WORK1"})
        self.assertEqual(HandoffRequest("CN-1 x", "b", channel="C0WORK1"), read_handoff_claim(self.claim))
        self.write({"title": "CN-1 x", "brief": "b", "bundle": "CN-1-x", "channel": "G0PRIV"})
        self.assertEqual(HandoffRequest("CN-1 x", "b", "CN-1-x", "G0PRIV"), read_handoff_claim(self.claim))
        for channel in ("D0DM", "#eng-work", "eng-work", "c0lower", "", 7):
            with self.subTest(channel=channel):
                self.write({"title": "t", "brief": "b", "channel": channel})
                with self.assertRaisesRegex(SafetyError, "handoff channel"):
                    read_handoff_claim(self.claim)

    def test_a_valid_claim_is_read_trimmed_and_consumed(self):
        self.write({"title": "  CN-1234 rotate keys ", "brief": " do the thing \n"})
        self.assertEqual(HandoffRequest("CN-1234 rotate keys", "do the thing"), consume_handoff_claim(self.claim))
        self.assertFalse(self.claim.exists())

    def test_no_claim_is_none(self):
        self.assertIsNone(consume_handoff_claim(self.claim))

    def test_an_invalid_claim_is_refused_and_still_consumed(self):
        for bad in (
            "not json",
            [],
            {"title": "CN-1"},
            {"title": "CN-1", "brief": "b", "user": "U1"},
            {"title": "two\nlines", "brief": "b"},
            {"title": "two\rlines", "brief": "b"},
            {"title": "two lines", "brief": "b"},
            {"title": "x" * 121, "brief": "b"},
            {"title": "CN-1", "brief": " "},
            {"title": "CN-1", "brief": "b" * 6001},
            {"title": 1, "brief": "b"},
            json.dumps({"title": "CN-1", "brief": "b" * 17000}),
        ):
            with self.subTest(bad=str(bad)[:40]):
                self.write(bad)
                with self.assertRaises(SafetyError):
                    consume_handoff_claim(self.claim)
                self.assertFalse(self.claim.exists())

    def test_a_symlinked_claim_is_refused_and_its_target_left_alone(self):
        target = Path(self.tmp.name) / "elsewhere.json"
        target.write_text(json.dumps({"title": "CN-1", "brief": "b"}), encoding="utf-8")
        os.symlink(target, self.claim)
        with self.assertRaises(SafetyError):
            read_handoff_claim(self.claim)
        with self.assertRaises(SafetyError):
            consume_handoff_claim(self.claim)
        self.assertFalse(self.claim.is_symlink())
        self.assertTrue(target.exists())

    def test_a_directory_at_the_claim_path_is_refused_and_removed_without_raising_os_errors(self):
        self.claim.mkdir()
        with self.assertRaises(SafetyError):
            consume_handoff_claim(self.claim)
        self.assertFalse(self.claim.exists())
        self.claim.mkdir()
        (self.claim / "inside").write_text("x", encoding="utf-8")
        self.assertFalse(discard_handoff_claim(self.claim))

    def test_discard_reports_whether_a_claim_was_left(self):
        self.assertFalse(discard_handoff_claim(self.claim))
        self.write({"title": "CN-1", "brief": "b"})
        self.assertTrue(discard_handoff_claim(self.claim))

    def test_the_workspace_names_the_claim(self):
        workspace = prepare_thread_workspace(Path(self.tmp.name), channel="C1", thread="1.0")
        self.assertEqual(HANDOFF_CLAIM_NAME, workspace.handoff_claim_file.name)
        self.assertEqual(workspace.path, workspace.handoff_claim_file.parent)


class RefusalAndTextTest(unittest.TestCase):
    def test_each_condition_refuses(self):
        self.assertIsNone(handoff_refusal(review=False, from_handoff=False))
        for condition in ("forwarded", "stopped", "delegation_blocked"):
            with self.subTest(condition=condition):
                self.assertIsNotNone(handoff_refusal(review=False, from_handoff=False, **{condition: True}))
        self.assertIn("review", handoff_refusal(review=True, from_handoff=False))
        self.assertIn("handoff", handoff_refusal(review=False, from_handoff=True))
        self.assertIn("more than one person", handoff_refusal(review=False, from_handoff=False, senders=2))

    def test_posted_text_cannot_mention_link_or_broadcast(self):
        request = HandoffRequest("CN-1 <!here>", "ping <!channel> and <@U123> & <https://x|y>")
        posted = new_thread_text(request, source_link="https://slack/src")
        for raw in ("<!here>", "<!channel>", "<@U123>", "<https://x|y>"):
            self.assertNotIn(raw, posted)
        self.assertIn("&lt;!channel&gt;", posted)
        self.assertIn("&amp;", posted)
        self.assertNotIn("<!here>", source_thread_text(request, new_link="https://slack/new"))

    def test_the_turn_message_says_the_brief_is_the_agents_own(self):
        message = thread_handoff.handoff_turn_message(HandoffRequest("CN-1", "brief"))
        self.assertIn("not the requester's words", message)


class AuthorityTest(unittest.TestCase):
    def setUp(self):
        self.authority = AuthorityPolicy(authorized_users=frozenset({"U1"}), approvers=frozenset({"U1"}))

    def envelope(self, **kwargs):
        text = build_authority_envelope(
            self.authority, sender_id="U1", sender_name="Kirk", channel_id="C1",
            permission_mode="auto", message="brief", **kwargs,
        )
        return json.loads(text.splitlines()[1])

    def test_a_handoff_turn_is_never_an_approver(self):
        payload = self.envelope(handoff_from="1.0")
        self.assertFalse(payload["current_sender"]["named_approver"])
        self.assertEqual("authorized_operator", payload["current_sender"]["authority"])
        self.assertEqual("1.0", payload["handoff_from_thread"])

    def test_an_ordinary_turn_is_unchanged(self):
        payload = self.envelope()
        self.assertTrue(payload["current_sender"]["named_approver"])
        self.assertNotIn("handoff_from_thread", payload)

    def test_a_handoff_still_needs_an_authorized_requester(self):
        with self.assertRaises(SafetyError):
            build_authority_envelope(
                self.authority, sender_id="U2", sender_name="X", channel_id="C1",
                permission_mode="auto", message="brief", handoff_from="1.0",
            )

    def test_the_prompt_names_the_claim_the_audience_and_the_limits(self):
        prompt = handoff_prompt(Path("/w/handoff-claim.json"))
        self.assertIn("/w/handoff-claim.json", prompt)
        self.assertIn("visible to everyone in the room it opens in", prompt)
        self.assertIn('"channel"', prompt)
        self.assertIn("never satisfies an", prompt)
        self.assertIn("cannot hand off again", prompt)


class FakeSlack:
    def __init__(self, fail=()):
        self.posts = []
        self.channels = []
        self.fail = set(fail)

    def chat_getPermalink(self, channel, message_ts):
        return {"permalink": f"https://slack/{channel}/{message_ts}"}

    def chat_postMessage(self, channel, text, thread_ts=None):
        kind = "reply" if thread_ts else "top"
        if kind in self.fail:
            raise ConnectionError("slack refused")
        self.posts.append((thread_ts, text))
        self.channels.append(channel)
        return {"ts": "9.0"}


class RecordingLog(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class TakeHandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = prepare_thread_workspace(Path(self.tmp.name), channel="C1", thread="1.0")
        self.slack = FakeSlack()
        self.audit = RecordingLog()
        audit_logger = logging.getLogger("test-take-handoff")
        audit_logger.addHandler(self.audit)
        audit_logger.propagate = False
        audit_logger.setLevel(logging.INFO)
        namespace = _compile(("_delegation_blocked", "_take_handoff"), {
            "ThreadWorkspace": ThreadWorkspace,
            "HandoffRequest": HandoffRequest,
            "SafetyError": SafetyError,
            "DelegationError": DelegationError,
            "budget_status": budget_status,
            "delegation_verification_status": delegation_verification_status,
            "consume_handoff_claim": consume_handoff_claim,
            "handoff_refusal": handoff_refusal,
            "audit_logger": audit_logger,
            "logger": logging.getLogger("test-take-handoff-log"),
            "slack_client": self.slack,
        })
        self.take = namespace["_take_handoff"]

    def tearDown(self):
        self.tmp.cleanup()

    def claim(self):
        self.workspace.handoff_claim_file.write_text(json.dumps({"title": "CN-2 next", "brief": "b"}), encoding="utf-8")

    def run_take(self, **conditions):
        args = {"review": False, "from_handoff": False, **conditions}
        return self.take(self.workspace, user_id="U1", channel="C1", thread_ts="1.0", **args)

    def test_no_claim_is_none_and_silent(self):
        self.assertIsNone(self.run_take())
        self.assertEqual([], self.slack.posts)

    def test_a_clean_turn_returns_the_request(self):
        self.claim()
        self.assertEqual(HandoffRequest("CN-2 next", "b"), self.run_take(senders=1))
        self.assertFalse(self.workspace.handoff_claim_file.exists())

    def test_each_refusal_posts_audits_and_consumes(self):
        for conditions in ({"stopped": True}, {"forwarded": True}, {"senders": 2}, {"from_handoff": True}, {"review": True}):
            with self.subTest(conditions=conditions):
                self.slack.posts.clear()
                self.audit.lines.clear()
                self.claim()
                self.assertIsNone(self.run_take(**conditions))
                ((thread, text),) = self.slack.posts
                self.assertEqual("1.0", thread)
                self.assertTrue(text.startswith("Handoff refused:"))
                self.assertTrue(self.audit.lines[0].startswith("HANDOFF_REFUSED"))
                self.assertFalse(self.workspace.handoff_claim_file.exists())

    def test_an_exhausted_delegation_budget_refuses(self):
        self.workspace.delegation_budget_file.write_text(
            json.dumps({"limit": 1000, "used": 1000, "unit": BUDGET_UNIT}), encoding="utf-8"
        )
        self.claim()
        self.assertIsNone(self.run_take())
        self.assertIn("delegation budget", self.slack.posts[0][1])

    def test_a_directory_claim_is_refused_not_raised(self):
        self.workspace.handoff_claim_file.mkdir()
        self.assertIsNone(self.run_take())
        self.assertTrue(self.slack.posts[0][1].startswith("Handoff refused:"))

    def test_a_refusal_post_failure_does_not_raise(self):
        self.slack.fail.add("reply")
        self.claim()
        self.assertIsNone(self.run_take(stopped=True))


class HandoffRoomRefusalTest(unittest.TestCase):
    def refusal(self, **overrides):
        args = {
            "target_channel": "C2", "room_policy_error": None, "review_only": False, "default_served": False,
            "escalation_room": False, "bundle": None,
            "source_root": Path("/r"), "target_root": Path("/r"),
        }
        return handoff_room_refusal(**{**args, **overrides})

    def test_a_configured_room_is_allowed(self):
        self.assertIsNone(self.refusal())
        self.assertIsNone(self.refusal(bundle="CN-1-x"))
        self.assertIsNone(self.refusal(target_root=Path("/other")))

    def test_each_unsafe_room_is_refused(self):
        for overrides, reason in (
            ({"room_policy_error": "missing: root"}, "not set up"),
            ({"default_served": True}, "no room entry"),
            ({"review_only": True}, "review-only"),
            ({"escalation_room": True}, "escalation"),
            ({"bundle": "CN-1-x", "target_root": Path("/other")}, "different root"),
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, self.refusal(**overrides))

    def test_escalation_rooms_come_from_every_entry(self):
        config = {
            "default_channel": {"private_escalation_channel": "G1"},
            "channels": {"C1": {"private_escalation_channel": "G2"}, "C2": {}, "C3": "junk"},
            "dm_users": {"U1": {"private_escalation_channel": "D3"}},
        }
        self.assertEqual(frozenset({"G1", "G2", "D3"}), thread_handoff.escalation_rooms(config))
        self.assertEqual(frozenset(), thread_handoff.escalation_rooms(None))

    def test_slack_view_refuses_dms_non_members_and_filtered_rooms(self):
        member = {"is_member": True}
        refuse = thread_handoff.slack_room_refusal
        self.assertIsNone(refuse(target_channel="C2", info=member, requester_member=True, channel_allowed=True))
        for kwargs, reason in (
            ({"info": None}, "could not confirm"),
            ({"info": {"is_member": True, "is_mpim": True}}, "DM"),
            ({"info": {"is_member": False}}, "not a member of room"),
            ({"requester_member": None}, "could not confirm the requester"),
            ({"requester_member": False}, "requester is not a member"),
            ({"channel_allowed": False}, "does not answer"),
        ):
            with self.subTest(reason=reason):
                args = {"target_channel": "C2", "info": member, "requester_member": True, "channel_allowed": True}
                self.assertIn(reason, refuse(**{**args, **kwargs}))


class RoomSlack(FakeSlack):
    def __init__(self):
        super().__init__()
        self.rooms = {}
        self.members = {}
        self.calls = []

    def conversations_info(self, channel):
        self.calls.append(("info", channel))
        if channel not in self.rooms:
            raise ConnectionError("channel_not_found")
        return {"channel": self.rooms[channel]}

    def conversations_members(self, channel, limit, cursor=None):
        self.calls.append(("members", channel, cursor))
        pages = self.members[channel]
        index = int(cursor or 0)
        following = str(index + 1) if index + 1 < len(pages) else ""
        return {"members": pages[index], "response_metadata": {"next_cursor": following}}


class TakeHandoffRoomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.workspace = prepare_thread_workspace(self.root, channel="C1", thread="1.0")
        self.slack = RoomSlack()
        self.allowed = set()
        self.config = {"channels": {"C1": {}, "C2": {}, "C3": {}}, "default_channel": {"private_escalation_channel": "C4"}}
        self.policies = {"C1": self.room(), "C2": self.room(), "C3": self.room(review_only=True), "C4": self.room()}

        def resolve(config, channel, user):
            if channel not in self.policies:
                raise SafetyError(f"room {channel!r} is not Cargo Chief configured")
            policy = self.policies[channel]
            if isinstance(policy, Exception):
                raise policy
            return policy

        self.take = _compile(("_delegation_blocked", "_take_handoff", "_requester_in_room", "_handoff_room_refusal"), {
            "ThreadWorkspace": ThreadWorkspace,
            "HandoffRequest": HandoffRequest,
            "SafetyError": SafetyError,
            "DelegationError": DelegationError,
            "budget_status": budget_status,
            "delegation_verification_status": delegation_verification_status,
            "consume_handoff_claim": consume_handoff_claim,
            "handoff_refusal": handoff_refusal,
            "handoff_room_refusal": handoff_room_refusal,
            "slack_room_refusal": thread_handoff.slack_room_refusal,
            "escalation_rooms": thread_handoff.escalation_rooms,
            "is_default_room": lambda config, channel: channel not in config["channels"],
            "resolve_room_policy": resolve,
            "_load_model_config": lambda: self.config,
            "_channel_allowed": lambda channel, channel_type: channel in self.allowed,
            "MAX_MEMBER_PAGES": 3,
            "audit_logger": logging.getLogger("test-take-handoff-room"),
            "logger": logging.getLogger("test-take-handoff-room-log"),
            "slack_client": self.slack,
        })["_take_handoff"]

    def tearDown(self):
        self.tmp.cleanup()

    def room(self, review_only=False, role="eng", root=None):
        return type("Policy", (), {"review_only": review_only, "role": role, "root": root or Path("/r")})

    def serve(self, channel, members=(("U1",),), **info):
        self.slack.rooms[channel] = {"is_member": True, **info}
        self.slack.members[channel] = [list(page) for page in members]
        self.allowed.add(channel)

    def take_to(self, channel):
        self.slack.posts.clear()
        self.workspace.handoff_claim_file.write_text(
            json.dumps({"title": "CN-2 next", "brief": "b", "channel": channel}), encoding="utf-8",
        )
        return self.take(self.workspace, user_id="U1", channel="C1", thread_ts="1.0", review=False, from_handoff=False)

    def refused(self, channel, reason):
        self.assertIsNone(self.take_to(channel))
        ((thread, text),) = self.slack.posts
        self.assertEqual("1.0", thread)
        self.assertTrue(text.startswith("Handoff refused:"))
        self.assertIn(reason, text)
        self.assertEqual(["C1"], self.slack.channels[-1:])

    def test_a_served_room_with_both_members_is_taken(self):
        self.serve("C2", members=(("U9",), ("U1",)))
        self.assertEqual("C2", self.take_to("C2").channel)
        self.assertEqual([], self.slack.posts)

    def test_the_source_room_needs_no_checks(self):
        self.assertEqual("C1", self.take_to("C1").channel)
        self.assertEqual([], self.slack.calls)

    def test_config_refusals_cost_no_slack_call(self):
        self.policies["C6"] = self.room()
        for channel, reason in (
            ("C9", "not set up"), ("C3", "review-only"), ("C4", "no room entry"), ("C6", "no room entry"),
        ):
            with self.subTest(channel=channel):
                self.refused(channel, reason)
        self.config["channels"]["C4"] = {}
        self.refused("C4", "escalation")
        self.assertEqual([], self.slack.calls)

    def test_a_support_room_can_hand_off_to_an_eng_room(self):
        self.policies["C1"] = self.room(role="support", root=Path("/support"))
        self.serve("C2")
        self.assertEqual("C2", self.take_to("C2").channel)

    def test_a_member_past_the_page_cap_is_refused_as_unconfirmed(self):
        self.serve("C2", members=(("U7",), ("U8",), ("U9",), ("U1",)))
        self.refused("C2", "more members than I page through")

    def test_a_malformed_room_entry_is_refused_not_raised(self):
        self.policies["C2"] = TypeError("expected str")
        self.refused("C2", "malformed")

    def test_slack_refusals(self):
        self.refused("C2", "could not confirm")
        self.slack.rooms["C2"] = {"is_member": False}
        self.refused("C2", "not a member of room")
        self.serve("C2", is_mpim=True)
        self.refused("C2", "DM")
        self.serve("C2", members=(("U9",),))
        self.refused("C2", "requester is not a member")
        self.serve("C2")
        self.allowed.discard("C2")
        self.refused("C2", "does not answer")

    def test_the_channel_filter_never_runs_before_membership_is_confirmed(self):
        probed = []
        self.take.__globals__["_channel_allowed"] = lambda channel, channel_type: probed.append(channel) or True
        self.refused("C2", "could not confirm")
        self.slack.rooms["C2"] = {"is_member": False}
        self.refused("C2", "not a member of room")
        self.assertEqual([], probed)


class FakeThread:
    started = []

    def __init__(self, target, args, kwargs, daemon):
        self.call = (target, args, kwargs)

    def start(self):
        FakeThread.started.append(self.call)


class StartHandoffTest(unittest.TestCase):
    def setUp(self):
        FakeThread.started = []
        self.slack = FakeSlack()
        self.audit = RecordingLog()
        audit_logger = logging.getLogger("test-start-handoff")
        audit_logger.addHandler(self.audit)
        audit_logger.propagate = False
        audit_logger.setLevel(logging.INFO)
        self.namespace = namespace = _compile(("_thread_link", "_start_handoff"), {
            "HandoffRequest": HandoffRequest,
            "audit_logger": audit_logger,
            "logger": logging.getLogger("test-start-handoff-log"),
            "slack_client": self.slack,
            "threading": type("threading", (), {"Thread": FakeThread}),
            "process_message_async": "process_message_async",
            "new_thread_text": new_thread_text,
            "source_thread_text": source_thread_text,
            "handoff_turn_message": thread_handoff.handoff_turn_message,
        })
        self.start = lambda: namespace["_start_handoff"](
            HandoffRequest("CN-2 next", "the brief"), user_id="U1", channel="C1", channel_type="channel",
            source_thread="1.0",
        )

    def test_opens_starts_then_links(self):
        self.start()
        (new_parent, new_text), (source_thread, source_text) = self.slack.posts
        self.assertIsNone(new_parent)
        self.assertIn("https://slack/C1/1.0", new_text)
        self.assertEqual("1.0", source_thread)
        self.assertIn("https://slack/C1/9.0", source_text)
        ((target, (event,), kwargs),) = FakeThread.started
        self.assertEqual({"handoff_from": "1.0"}, kwargs)
        self.assertEqual(("U1", "C1", "9.0", "channel"), (event["user"], event["channel"], event["ts"], event["channel_type"]))
        self.assertTrue(self.audit.lines[0].startswith("THREAD_HANDOFF"))

    def test_a_refused_new_thread_is_audited_and_reported(self):
        self.slack.fail.add("top")
        self.start()
        self.assertEqual([], FakeThread.started)
        self.assertTrue(self.audit.lines[0].startswith("HANDOFF_FAILED"))
        ((thread, text),) = self.slack.posts
        self.assertEqual("1.0", thread)
        self.assertTrue(text.startswith("Handoff failed"))

    def test_a_failed_link_still_starts_the_new_turn(self):
        self.slack.fail.add("reply")
        self.start()
        self.assertEqual(1, len(FakeThread.started))
        self.assertTrue(self.audit.lines[0].startswith("THREAD_HANDOFF"))

    def start_elsewhere(self, channel_type="channel"):
        self.namespace["_start_handoff"](
            HandoffRequest("CN-2 next", "the brief", channel="C2"), user_id="U1", channel="C1",
            channel_type=channel_type, source_thread="1.0",
        )

    def test_a_named_room_gets_the_thread_and_the_source_gets_the_link(self):
        self.start_elsewhere(channel_type="im")
        self.assertEqual(["C2", "C1"], self.slack.channels)
        (new_parent, new_text), (source_thread, source_text) = self.slack.posts
        self.assertIsNone(new_parent)
        self.assertIn("another room", new_text)
        self.assertNotIn("https://slack/C1", new_text)
        self.assertEqual("1.0", source_thread)
        self.assertIn("https://slack/C2/9.0", source_text)
        ((_, (event,), kwargs),) = FakeThread.started
        self.assertEqual({"handoff_from": "1.0"}, kwargs)
        self.assertEqual(("C2", "9.0", "channel"), (event["channel"], event["ts"], event["channel_type"]))
        self.assertIn("TO_CHANNEL:C2", self.audit.lines[0])

    def test_naming_the_source_room_is_the_same_as_naming_none(self):
        self.namespace["_start_handoff"](
            HandoffRequest("CN-2 next", "the brief", channel="C1"), user_id="U1", channel="C1",
            channel_type="channel", source_thread="1.0",
        )
        self.assertEqual(["C1", "C1"], self.slack.channels)
        self.assertIn("https://slack/C1/1.0", self.slack.posts[0][1])

    def test_a_room_slack_refuses_is_reported_in_the_source_and_starts_nothing(self):
        self.slack.fail.add("top")
        self.start_elsewhere()
        self.assertEqual([], FakeThread.started)
        self.assertEqual(["C1"], self.slack.channels)
        self.assertIn("<#C2>", self.slack.posts[0][1])
        self.assertIn("TO_CHANNEL:C2", self.audit.lines[0])


class FakeReplies:
    def __init__(self, text=None, fail=False):
        self.text, self.fail = text, fail

    def conversations_replies(self, channel, ts, limit):
        if self.fail:
            raise ConnectionError("slack refused")
        return {"messages": [] if self.text is None else [{"text": self.text}]}


class ThreadTicketKeysTest(unittest.TestCase):
    def keys(self, slack):
        namespace = _compile(("_thread_ticket_keys",), {
            "slack_client": slack, "ticket_keys": ticket_keys,
            "logger": logging.getLogger("test-ticket-keys"),
        })
        return namespace["_thread_ticket_keys"]("C1", "1.0")

    def test_reads_the_opening_message_and_fails_open(self):
        self.assertEqual(frozenset({"CN-9532"}), self.keys(FakeReplies("*CN-9532 — confirm endpoint*")))
        self.assertEqual(frozenset(), self.keys(FakeReplies(None)))
        self.assertEqual(frozenset(), self.keys(FakeReplies(fail=True)))


class HandoffBundleTest(unittest.TestCase):
    def setUp(self):
        FakeThread.started = []
        self.retired = []
        self.recorded = []
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        bundle = self.root / "worktrees" / "CN-2-next"
        bundle.mkdir(parents=True)
        (bundle / "TASK.md").write_text("task\n")
        self.source = prepare_thread_workspace(self.root, channel="C1", thread="1.0")
        self.source.bundle_claim_file.write_text("CN-2-next")
        consume_bundle_claim(self.source, max_live_bundles=3)
        self.slack = FakeSlack()
        self.audit = RecordingLog()
        audit_logger = logging.getLogger("test-handoff-bundle")
        audit_logger.addHandler(self.audit)
        audit_logger.propagate = False
        audit_logger.setLevel(logging.INFO)
        self.namespace = _compile(("_delegation_blocked", "_take_handoff", "_thread_link", "_move_handoff_bundle", "_start_handoff",
                                   "_record_handoff_thread"), {
            "mark_thread_answered": cargo_chief_safety.mark_thread_answered,
            "ThreadWorkspace": ThreadWorkspace,
            "HandoffRequest": HandoffRequest,
            "SafetyError": SafetyError,
            "DelegationError": DelegationError,
            "budget_status": budget_status,
            "delegation_verification_status": delegation_verification_status,
            "consume_handoff_claim": consume_handoff_claim,
            "handoff_refusal": handoff_refusal,
            "check_bundle_handoff": check_bundle_handoff,
            "_retire_source_session": lambda thread_ts: self.retired.append(thread_ts),
            "_record_bundle_thread": lambda bundle, channel, ts: self.recorded.append((bundle.name, channel, ts)),
            "slack_escape": thread_handoff.slack_escape,
            "transfer_bundle": transfer_bundle,
            "prepare_thread_workspace": prepare_thread_workspace,
            "resolve_thread_bundle": resolve_thread_bundle,
            "RUNTIME_POLICY": type("RuntimePolicy", (), {"max_live_bundles": 3}),
            "audit_logger": audit_logger,
            "logger": logging.getLogger("test-handoff-bundle-log"),
            "slack_client": self.slack,
            "threading": type("threading", (), {"Thread": FakeThread}),
            "process_message_async": "process_message_async",
            "new_thread_text": new_thread_text,
            "source_thread_text": source_thread_text,
            "handoff_turn_message": thread_handoff.handoff_turn_message,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_bundle_moves_to_the_new_thread_before_its_session_starts(self):
        request = HandoffRequest("CN-2 next", "b", "CN-2-next")
        bound_at_start = []
        original_start = FakeThread.start
        FakeThread.start = lambda thread: bound_at_start.append(
            resolve_thread_bundle(prepare_thread_workspace(self.root, channel="C1", thread="9.0"))
        )
        try:
            self.namespace["_start_handoff"](
                request, user_id="U1", channel="C1", channel_type="im", source_thread="1.0",
                source_workspace=self.source,
            )
        finally:
            FakeThread.start = original_start
        self.assertEqual([(self.root / "worktrees" / "CN-2-next").resolve()], bound_at_start)
        self.assertIsNone(resolve_thread_bundle(self.source))
        self.assertTrue(any(line.startswith("BUNDLE_BOUND") and "VIA:handoff" in line for line in self.audit.lines))
        self.assertEqual(["1.0"], self.retired)
        self.assertEqual([("CN-2-next", "C1", "9.0")], self.recorded, "TASK.md names the thread that now owns it")

    def test_a_move_of_a_bundle_the_source_never_held_leaves_its_session_alone(self):
        fresh = self.root / "worktrees" / "CN-3-fresh"
        fresh.mkdir()
        (fresh / "TASK.md").write_text("task\n")
        self.namespace["_start_handoff"](
            HandoffRequest("CN-3 fresh", "b", "CN-3-fresh"), user_id="U1", channel="C1", channel_type="im",
            source_thread="1.0", source_workspace=self.source,
        )
        self.assertEqual([], self.retired)
        self.assertEqual((self.root / "worktrees" / "CN-2-next").resolve(), resolve_thread_bundle(self.source))

    def test_a_failed_move_is_reported_in_the_new_thread_and_its_first_turn(self):
        other = prepare_thread_workspace(self.root, channel="C1", thread="2.0")
        self.namespace["_start_handoff"](
            HandoffRequest("CN-2 next", "b", "CN-2-next"), user_id="U1", channel="C1", channel_type="im",
            source_thread="2.0", source_workspace=other,
        )
        notes = [text for thread, text in self.slack.posts if thread == "9.0"]
        self.assertEqual(1, len(notes))
        self.assertIn("stayed with the earlier thread: claimed worktree bundle is already bound", notes[0])
        ((_, (event,), _),) = FakeThread.started
        self.assertIn("Harness note: The bundle CN-2-next stayed with the earlier thread", event["text"])
        self.assertEqual([], self.retired)
        self.assertTrue(any(line.startswith("BUNDLE_REFUSED") for line in self.audit.lines))

    def test_a_claim_naming_a_bundle_bound_elsewhere_is_refused_before_anything_posts(self):
        other = prepare_thread_workspace(self.root, channel="C1", thread="2.0")
        other.handoff_claim_file.write_text(json.dumps({"title": "CN-2 next", "brief": "b", "bundle": "CN-2-next"}))
        taken = self.namespace["_take_handoff"](
            other, user_id="U1", channel="C1", thread_ts="2.0", review=False, from_handoff=False,
        )
        self.assertIsNone(taken)
        ((thread, text),) = self.slack.posts
        self.assertEqual("2.0", thread)
        self.assertIn("already bound to another thread", text)


class NewThreadRefusalTest(unittest.TestCase):
    def refusal(self, env=None, **flags):
        args = {"send": False, "send_result": False, "channel": False, "thread": None, "forward_to": None, **flags}
        session = {"CARGO_CHIEF_THREAD_WORK_DIR": "/w", "CLAUDE_THREAD_TS": "1.0"} if env is None else env
        return thread_handoff.new_thread_refusal(env=session, **args)

    def test_a_thread_session_cannot_open_a_new_thread(self):
        for flags in (
            {"send": True}, {"send_result": True}, {"channel": True},
            {"send": True, "forward_to": "7.0"}, {"send": True, "forward_to": "1.0", "with_votes": True},
        ):
            self.assertIn("handoff claim", self.refusal(**flags), flags)

    def test_replies_forwarded_dms_and_non_thread_callers_stay_allowed(self):
        self.assertIsNone(self.refusal(send=True, thread="1.0"))
        self.assertIsNone(self.refusal(channel=True, thread="1.0"))
        self.assertIsNone(self.refusal(send=True, forward_to="1.0"))
        self.assertIsNone(self.refusal(send=True, env={}))
        self.assertIsNone(self.refusal())


class RetireSourceTest(unittest.TestCase):
    def setUp(self):
        import threading as real_threading
        self.closed = []
        self.sessions = {}
        namespace = _compile(("_retire_source_session",), {
            "_live_sessions_lock": real_threading.Lock(),
            "_live_sessions": self.sessions,
            "close_process_tree": lambda proc, close, wait: self.closed.append(proc),
            "logger": logging.getLogger("test-retire"),
        })
        self.retire = namespace["_retire_source_session"]
        self.lock = real_threading.Lock

    def session(self):
        proc = type("Proc", (), {"pid": 1, "stdin": type("In", (), {"close": lambda self: None})()})()
        return type("Session", (), {"proc": proc, "turn_lock": self.lock(), "bundle_moved": False})()

    def test_an_idle_source_is_closed_and_a_busy_one_is_marked(self):
        idle = self.session()
        self.sessions["1.0"] = idle
        self.retire("1.0")
        self.assertEqual([idle.proc], self.closed)
        self.assertNotIn("1.0", self.sessions)
        busy = self.session()
        busy.turn_lock.acquire()
        self.sessions["2.0"] = busy
        self.retire("2.0")
        self.assertTrue(busy.bundle_moved)
        self.assertIs(busy, self.sessions["2.0"])

    def test_a_marked_session_is_replaced_on_its_next_turn(self):
        create = ast.unparse(_bot_function("_get_or_create_live_session"))
        self.assertIn("moved.bundle_moved and (not moved.turn_lock.locked())", create)
        self.assertLess(create.index("moved.bundle_moved"), create.index("session.proc.poll() is None"))


class WiringTest(unittest.TestCase):
    def test_both_bundle_claim_sites_pass_the_thread_ticket_lookup(self):
        source = BOT.read_text(encoding="utf-8")
        self.assertEqual(2, source.count("consume_bundle_claim("))
        self.assertEqual(2, source.count("thread_tickets=lambda: _thread_ticket_keys("))

    def test_the_cli_checks_new_thread_refusal_before_sending(self):
        main = ast.unparse(_bot_function("main"))
        self.assertLess(main.index("new_thread_refusal("), main.index("if args.send:"))
        self.assertLess(main.index("new_thread_refusal("), main.index("if args.channel:"))

    def test_a_handoff_turn_skips_reply_routes_and_the_relevance_filter_and_marks_its_envelope(self):
        process = ast.unparse(_bot_function("process_message_async"))
        self.assertIn("if not review and (not handoff_from) and (not review_notice) and (not peer_turn) and (not restart_resume) and (not thread_message) and (not intake_notice):", process)
        self.assertIn("if not review and (not handoff_from) and (not review_notice) and (not peer_turn) and (not restart_note) and (not thread_message) and (not intake_notice) and needs_relevance_prefix(", process)
        self.assertIn("handoff_from=handoff_from", process)

    def test_the_claim_is_taken_inside_the_turn_and_acted_on_after_it(self):
        process = ast.unparse(_bot_function("process_message_async"))
        taken = [index for index in range(len(process)) if process.startswith("_take_handoff(", index)]
        self.assertEqual(2, len(taken))
        self.assertTrue(all(index < process.index("except _ReviewBusy:") for index in taken))
        self.assertLess(process.index("def start_claims():"), process.index("_start_handoff("))
        self.assertLess(process.index("audit_interaction(event, full_response"), process.rindex("start_claims()"))

    def test_steering_records_the_sender_and_never_steers_a_handoff(self):
        process = ast.unparse(_bot_function("process_message_async"))
        steer = process.index("if session and session.turn_lock.locked():\n                if handoff_from:")
        self.assertLess(steer, process.index("session.turn_senders.add(user_id)"))
        self.assertIn("session.turn_senders = {user_id}", process)

    def test_stop_marks_the_thread_and_codex_drops_an_unclean_turns_claim(self):
        stop = ast.unparse(_bot_function("_maybe_stop_from_message"))
        self.assertIn("_handoff_stops.add(thread_ts)", stop)
        fallback = ast.unparse(_bot_function("_run_openai_fallback"))
        self.assertIn("if stopped or result.error or attempted or (verification_status is not None):", fallback)
        self.assertEqual(2, fallback.count("discard_handoff_claim(workspace.handoff_claim_file)"))




class BundleReleaseTest(unittest.TestCase):
    def setUp(self):
        from cargo_chief_safety import bundle_release_file, consume_bundle_release
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("CN-1-waiting", "CN-2-mine"):
            (self.root / "worktrees" / name).mkdir(parents=True)
            (self.root / "worktrees" / name / "TASK.md").write_text("task\n")
        self.holder = prepare_thread_workspace(self.root, channel="C1", thread="1.0")
        self.holder.bundle_claim_file.write_text("CN-1-waiting")
        consume_bundle_claim(self.holder, max_live_bundles=3)
        self.asker = prepare_thread_workspace(self.root, channel="C2", thread="2.0")
        self.release_file = bundle_release_file(self.asker.bundle_claim_file)
        self.retired = []
        self.busy = set()
        self.slack = FakeSlack()
        self.audit = RecordingLog()
        audit_logger = logging.getLogger("test-bundle-release")
        audit_logger.addHandler(self.audit)
        audit_logger.propagate = False
        audit_logger.setLevel(logging.INFO)
        self.apply = _compile(("_thread_link", "_apply_bundle_release"), {
            "ThreadWorkspace": ThreadWorkspace,
            "SafetyError": SafetyError,
            "consume_bundle_release": consume_bundle_release,
            "_thread_busy": lambda channel, thread: thread in self.busy,
            "_retire_source_session": lambda thread_ts: self.retired.append(thread_ts),
            "audit_logger": audit_logger,
            "logger": logging.getLogger("test-bundle-release-log"),
            "slack_client": self.slack,
        })["_apply_bundle_release"]

    def run_release(self, workspace=None, thread="2.0", channel="C2"):
        return self.apply(workspace or self.asker, user_id="U1", channel=channel, thread_ts=thread)

    def test_without_a_claim_nothing_happens(self):
        self.assertIsNone(self.run_release())
        self.assertEqual(([], []), (self.slack.posts, self.retired))

    def test_another_threads_idle_bundle_is_released_with_a_note_there(self):
        self.release_file.write_text("CN-1-waiting")
        self.assertIn("Released worktree bundle CN-1-waiting", self.run_release())
        self.assertIsNone(resolve_thread_bundle(self.holder))
        self.assertEqual(["1.0"], self.retired)
        [(thread, text)] = self.slack.posts
        self.assertEqual("1.0", thread)
        self.assertIn("claim the bundle again", text)
        self.assertNotIn("https://slack", text, "a link to another channel's thread would leak it")
        self.assertTrue(any(line.startswith("BUNDLE_RELEASED") and "FROM_THREAD:1.0" in line for line in self.audit.lines))

    def test_a_busy_holder_keeps_its_bundle(self):
        self.busy.add("1.0")
        self.release_file.write_text("CN-1-waiting")
        self.assertIn("refused", self.run_release())
        self.assertEqual("CN-1-waiting", resolve_thread_bundle(self.holder).name)
        self.assertEqual(([], []), (self.slack.posts, self.retired))
        self.assertTrue(any(line.startswith("BUNDLE_RELEASE_REFUSED") for line in self.audit.lines))

    def test_releasing_this_threads_own_bundle_posts_no_note(self):
        from cargo_chief_safety import bundle_release_file
        bundle_release_file(self.holder.bundle_claim_file).write_text("CN-1-waiting")
        self.busy.add("1.0")
        self.assertIn("Released", self.run_release(self.holder, thread="1.0", channel="C1"))
        self.assertEqual(["1.0"], self.retired)
        self.assertEqual([], self.slack.posts)

    def test_a_holder_in_the_same_channel_gets_the_requesters_link(self):
        from cargo_chief_safety import bundle_release_file
        asker = prepare_thread_workspace(self.root, channel="C1", thread="3.0")
        bundle_release_file(asker.bundle_claim_file).write_text("CN-1-waiting")
        self.run_release(asker, thread="3.0", channel="C1")
        [(_, text)] = self.slack.posts
        self.assertIn("https://slack/C1/3.0", text)


class ListBundlesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        bundle = self.root / "worktrees" / "CN-1-waiting"
        bundle.mkdir(parents=True)
        (bundle / "TASK.md").write_text("# CN-1\n\n**Status:** waiting on CI\n")
        self.holder = prepare_thread_workspace(self.root, channel="C1", thread="1.0")
        self.holder.bundle_claim_file.write_text("CN-1-waiting")
        consume_bundle_claim(self.holder, max_live_bundles=3)
        from cargo_chief_safety import live_bundle_holders
        self.listing = _compile(("_thread_link", "_list_bundles_text"), {
            "Path": Path,
            "live_bundle_holders": live_bundle_holders,
            "slack_client": FakeSlack(),
            "RUNTIME_POLICY": type("RuntimePolicy", (), {"max_live_bundles": 3}),
        })["_list_bundles_text"]

    def env(self, **extra):
        return {
            "CARGO_CHIEF_ROOT": str(self.root),
            "CARGO_CHIEF_BUNDLE_CLAIM_FILE": str(self.holder.bundle_claim_file),
            "CARGO_CHIEF_THREAD_WORK_DIR": str(self.holder.path),
            **extra,
        }

    def test_lists_each_holder_with_idle_time_link_and_untrusted_status(self):
        updated = json.loads(self.holder.state_file.read_text())["updated_at"]
        text = self.listing(self.env(), updated + 3 * 3600 + 5 * 60)
        self.assertIn("1 of 3 live bundle slots in use", text)
        self.assertIn("- CN-1-waiting (this thread): idle 3h05m, thread https://slack/C1/1.0", text)
        self.assertIn("untrusted TASK.md status: waiting on CI", text)

    def test_a_review_turn_without_a_claim_route_may_not_list(self):
        env = self.env()
        del env["CARGO_CHIEF_BUNDLE_CLAIM_FILE"]
        with self.assertRaisesRegex(SystemExit, "unavailable"):
            self.listing(env, 0)


if __name__ == "__main__":
    unittest.main()
