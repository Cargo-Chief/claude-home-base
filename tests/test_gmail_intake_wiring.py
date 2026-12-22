"""Gmail push intake in bot.py: the route, the checking turn, posting and alerts.

bot.py cannot be imported in tests, so its functions are compiled from source with stub globals.
"""

import ast
import base64
import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import gmail_intake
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


def b64url(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


TOKEN = b64url({"alg": "RS256", "kid": "k1"}) + "." + b64url({"sub": "1"}) + ".c2ln"
AUTH = {"Authorization": "Bearer " + TOKEN}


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

        self.verified = []

        def fake_verify(token, audience):
            self.verified.append(token)
            if claims is None:
                raise ValueError("bad token")
            return claims

        intake = mock.MagicMock(wraps=gmail_intake)
        intake.MAX_PUSH_BYTES = gmail_intake.MAX_PUSH_BYTES
        intake.PushResult = gmail_intake.PushResult
        intake.read_capped = gmail_intake.read_capped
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
        response = self.client(None).post("/gmail/push", data=push_body(), headers=AUTH)
        self.assertEqual(404, response.status_code)

    def test_a_verified_push_is_acknowledged_at_once_and_queued(self):
        worker = FakeWorker(None)
        response = self.client(worker, self.claims()).post("/gmail/push", data=push_body(77), headers=AUTH)
        self.assertEqual((204, b""), (response.status_code, response.data))
        self.assertEqual([77], worker.submitted)

    def test_refusals_carry_a_fixed_body_and_queue_nothing(self):
        for claims, headers, body, status, text in (
            (self.claims(), {}, push_body(), 401, b"unauthorized"),
            (self.claims(), {"Authorization": "Bearer garbled"}, push_body(), 401, b"unauthorized"),
            (None, AUTH, push_body(), 401, b"unauthorized"),
            (self.claims(iss="https://evil.example.com"), AUTH, push_body(), 401, b"unauthorized"),
            (self.claims(email="other@example.com"), AUTH, push_body(), 401, b"unauthorized"),
            (self.claims(email_verified=False), AUTH, push_body(), 401, b"unauthorized"),
            (self.claims(), AUTH, b"{}", 400, b"bad request"),
            (self.claims(), AUTH, push_body(0), 400, b"bad request"),
        ):
            with self.subTest(status=status, claims=claims, headers=headers):
                worker = FakeWorker(None)
                with self.assertLogs("test-gmail-route", level="WARNING") as logs:
                    response = self.client(worker, claims).post("/gmail/push", data=body, headers=headers)
                self.assertEqual((status, text), (response.status_code, response.data))
                self.assertEqual([], worker.submitted)
                self.assertNotIn(TOKEN, "".join(logs.output))

    def test_an_oversized_body_is_413_before_any_token_work(self):
        worker = FakeWorker(None)
        with self.assertLogs("test-gmail-route", level="WARNING"):
            response = self.client(worker, self.claims()).post(
                "/gmail/push", data=b"x" * (gmail_intake.MAX_PUSH_BYTES + 1), headers=AUTH)
        self.assertEqual((413, b"too large"), (response.status_code, response.data))
        self.assertEqual(([], []), (worker.submitted, self.verified))

    def test_the_body_is_read_capped_from_the_stream(self):
        route = source_of("gmail_push")
        self.assertIn("gmail_intake.read_capped(request.stream, gmail_intake.MAX_PUSH_BYTES)", route)
        self.assertNotIn("get_data", route)
        self.assertNotIn("content_length", route)

    def test_the_route_does_not_trust_a_loopback_peer(self):
        self.assertNotIn("_is_direct_local_request()", source_of("gmail_push"))


class FakePolicy:
    def __init__(self, root, overlay):
        self.root = root
        self.overlay = overlay
        self.model = "claude-opus-5-5"
        self.effort = "high"
        self.escalation_channel = "DESC01"
        self.review_only = False


class FakeProc:
    def __init__(self, stdout="", timeout=False):
        self.stdout_text = stdout
        self.timeout = timeout
        self.stdout = mock.MagicMock()
        self.stdin = mock.MagicMock()
        self.inputs = []

    def communicate(self, text, timeout):
        self.inputs.append((text, timeout))
        if self.timeout:
            raise subprocess.TimeoutExpired("claude", timeout)
        return self.stdout_text, None


def claude_json(text, **overrides):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, **overrides})


class CheckingTurnTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        overlay = root / "overlay.md"
        overlay.write_text("ROLE RULES")
        self.policy = FakePolicy(root, overlay)
        self.paused = False
        self.proc = FakeProc()
        self.popen = mock.MagicMock(side_effect=lambda *args, **kwargs: self.proc)
        self.stopped = []
        import cargo_chief_safety
        from openai_fallback import is_claude_limit_notice
        self.ns = load(
            {"_gmail_check"}, _limit_paused=lambda: self.paused, _gmail_room_policy=lambda: self.policy,
            quick_turn_env=cargo_chief_safety.quick_turn_env, _gmail_intake_config=gmail_intake.load_config(ENV)[0],
            BOT_USER_ID="UBOT", build_intake_check_command=cargo_chief_safety.build_intake_check_command,
            _identity_prompt=lambda: "IDENTITY", gmail_intake=gmail_intake, os=os,
            subprocess=mock.MagicMock(Popen=self.popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
                                      TimeoutExpired=subprocess.TimeoutExpired),
            stop_process_tree=self.stopped.append, is_claude_limit_notice=is_claude_limit_notice,
            reply_leaks_secret=cargo_chief_safety.reply_leaks_secret, logger=mock.MagicMock(),
        )

    def check(self, env=None):
        with mock.patch.dict(os.environ, env or {"HOME": "/h"}, clear=True):
            return self.ns["_gmail_check"]({"gmail_id": "m1", "body": "hello"})

    def test_a_limit_pause_runs_nothing(self):
        self.paused = True
        self.assertEqual(gmail_intake.CHECK_PAUSED, self.check())
        self.popen.assert_not_called()

    def test_a_result_is_parsed_and_the_turn_runs_read_only_in_the_docs_repo(self):
        line = "INTAKE_RESULT " + json.dumps({"action": "draft", "category": "support", "text": "Draft"})
        self.proc = FakeProc(claude_json(line))
        self.assertEqual(gmail_intake.IntakeDecision("draft", "support", "Draft"), self.check())
        cmd = self.popen.call_args.args[0]
        kwargs = self.popen.call_args.kwargs
        self.assertEqual(self.policy.root / "docs", kwargs["cwd"])
        self.assertTrue(kwargs["start_new_session"])
        prompt = cmd[cmd.index("--append-system-prompt") + 1]
        for part in ("ROLE RULES", "IDENTITY", gmail_intake.INTAKE_CHECK_PROMPT):
            self.assertIn(part, prompt)
        self.assertNotIn(gmail_intake.STYLE_LABEL, prompt)
        self.assertEqual("Read,Grep,Glob", cmd[cmd.index("--tools") + 1])
        text, timeout = self.proc.inputs[0]
        self.assertIn("INTAKE_EMAIL_DATA_BEGIN", text)
        self.assertEqual(gmail_intake.CHECK_TIMEOUT, timeout)
        self.assertNotIn("GMAIL_INTAKE_HMAC_KEY", kwargs["env"])

    def test_the_style_file_is_appended_when_set(self):
        style = Path(self.temp.name) / "SKILL.md"
        style.write_text("Plain words.")
        self.proc = FakeProc(claude_json("no result"))
        self.assertIsNone(self.check({"HOME": "/h", "GMAIL_CHECK_STYLE_FILE": str(style)}))
        cmd = self.popen.call_args.args[0]
        self.assertIn(gmail_intake.STYLE_LABEL + "\nPlain words.", cmd[cmd.index("--append-system-prompt") + 1])

    def test_a_timeout_stops_the_turn_and_fails(self):
        self.proc = FakeProc(timeout=True)
        self.assertIsNone(self.check())
        self.assertEqual([self.proc], self.stopped)

    def test_a_limit_notice_mid_turn_is_a_pause_not_a_failure(self):
        self.proc = FakeProc(claude_json("You've hit your limit \u00b7 resets 4pm", is_error=True))
        self.assertEqual(gmail_intake.CHECK_PAUSED, self.check())

    def test_a_result_carrying_a_secret_is_never_posted(self):
        secret = "s" * 12 + "0123456789abcdef"
        line = "INTAKE_RESULT " + json.dumps({"action": "ask", "category": "support", "text": "key " + secret})
        self.proc = FakeProc(claude_json(line))
        self.assertIsNone(self.check({"HOME": "/h", "CLAUDE_CODE_OAUTH_TOKEN": secret}))

    def test_it_never_runs_codex(self):
        source = source_of("_gmail_check")
        for name in ("_run_openai_fallback", "run_codex_turn", "codex"):
            self.assertNotIn(name, source)


class PostTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.slack = mock.MagicMock()
        self.ts = iter(["9.1", "9.2", "9.3", "9.4"])
        self.slack.chat_postMessage.side_effect = lambda **kwargs: {"ts": next(self.ts)}
        self.ns = load({"_gmail_post_ticket", "_gmail_post_dm", "_record_handoff_thread", "chunk_message"},
                       assigns={"MAX_SLACK_MSG_LEN"},
                       _gmail_intake_config=gmail_intake.load_config(ENV)[0], gmail_intake=gmail_intake,
                       slack_client=self.slack, _gmail_room_policy=lambda: FakePolicy(self.root, None),
                       prepare_thread_workspace=prepare_thread_workspace,
                       mark_thread_answered=mock.MagicMock(), SafetyError=Exception, logger=mock.MagicMock())

    def test_a_new_ticket_thread_gets_a_workspace_with_a_fixed_opening(self):
        self.assertEqual("9.1", self.ns["_gmail_post_ticket"]("Draft for a customer", None, "m1"))
        self.slack.chat_postMessage.assert_called_once_with(channel=CHANNEL, text="Draft for a customer")
        workspace = validate_existing_thread_workspace(self.root, channel=CHANNEL, thread="9.1")
        state = json.loads((Path(workspace) / "state.json").read_text())
        self.assertEqual(gmail_intake.ticket_opening("m1"), state.get("opening"))

    def test_an_existing_thread_gets_a_reply_and_long_text_is_chunked(self):
        self.assertEqual("5.5", self.ns["_gmail_post_ticket"]("a" * 5000, "5.5", "m2"))
        calls = self.slack.chat_postMessage.call_args_list
        self.assertEqual(2, len(calls))
        self.assertTrue(all(call.kwargs["thread_ts"] == "5.5" for call in calls))

    def test_a_dm_goes_to_the_room_escalation_channel(self):
        self.ns["_gmail_post_dm"]("private note")
        self.slack.chat_postMessage.assert_called_once_with(channel="DESC01", text="private note")


class RoomTest(unittest.TestCase):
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
    def alert(self, env, policy):
        slack = mock.MagicMock()
        ns = load({"_gmail_alert"}, _gmail_intake_config=gmail_intake.load_config(env)[0], slack_client=slack,
                  _gmail_room_policy=policy, audit_logger=mock.MagicMock(), logger=mock.MagicMock())
        ns["_gmail_alert"](gmail_intake.WATCH_FAILED_ALERT)
        return [call.kwargs["channel"] for call in slack.chat_postMessage.call_args_list]

    def test_alerts_go_to_the_room_escalation_channel_and_the_env_only_overrides(self):
        room = lambda: mock.MagicMock(escalation_channel="DROOM01")
        self.assertEqual(["DROOM01"], self.alert(ENV, room))
        self.assertEqual(["DOVER01"], self.alert({**ENV, "CARGO_CHIEF_ESCALATION_CHANNEL": "DOVER01"}, room))

        def broken():
            raise ValueError("no room")

        self.assertEqual([], self.alert(ENV, broken))


class WiringTest(unittest.TestCase):
    def test_the_intake_notice_turn_kind_is_gone(self):
        for path in (BOT, BOT.parent / "cargo_chief_safety.py", BOT.parent / "gmail_intake.py"):
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                for name in ("intake_notice", "_post_intake_paused", "USAGE_LIMIT_NOTE", "intake_turn_text"):
                    self.assertNotIn(name, text)

    def test_main_starts_intake_only_with_a_complete_config(self):
        main = source_of("main")
        self.assertIn("if _gmail_intake_config is not None:\n        _start_gmail_intake()", main)
        start = source_of("_start_gmail_intake")
        self.assertEqual(2, start.count("args=(_shutting_down,)"))
        for wired in ("check=_gmail_check", "post_ticket=_gmail_post_ticket", "post_dm=_gmail_post_dm",
                      "lookup_sender=_gmail_lookup_sender", "on_no_cursor=renewer.nudge"):
            self.assertIn(wired, start)


if __name__ == "__main__":
    unittest.main()
