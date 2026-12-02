import ast
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import cargo_chief_safety as safety
from cargo_chief_safety import (
	QUICK_DENY_RULES,
	QUICK_HANDOFF_MARKER,
	QuickLaneConfig,
	SafetyError,
	build_quick_command,
	jira_wrapper_read_only,
	parse_quick_result,
	quick_lane_config,
	quick_turn_allow_rules,
	quick_turn_commands,
	quick_turn_env,
	redact_secret_values,
)

BOT = Path(__file__).parents[1] / "bot.py"
LANE = QuickLaneConfig(model="claude-opus-5-5", effort="medium")


def result(text, **extra):
	return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, **extra})


class QuickLaneConfigTest(unittest.TestCase):
	def test_absent_block_keeps_the_lane_off(self):
		self.assertIsNone(quick_lane_config({}))
		self.assertIsNone(quick_lane_config(None))

	def test_a_valid_block_parses_with_a_default_timeout(self):
		lane = quick_lane_config({"quick_lane": {"model": "claude-opus-5-5", "effort": "medium"}})
		self.assertEqual(QuickLaneConfig("claude-opus-5-5", "medium", safety.QUICK_LANE_DEFAULT_TIMEOUT), lane)

	def test_an_invalid_block_is_refused(self):
		for block in (
			"on", {"model": "gpt-6-sol", "effort": "medium"}, {"model": "claude-opus-5-5", "effort": "fast"},
			{"model": "claude-opus-5-5", "effort": "medium", "timeout": 5},
			{"model": "claude-opus-5-5", "effort": "medium", "timeout": True},
		):
			with self.subTest(block), self.assertRaises(SafetyError):
				quick_lane_config({"quick_lane": block})


class QuickCommandTest(unittest.TestCase):
	def test_commands_add_github_and_jira_only_when_their_wrappers_are_safe(self):
		bare = quick_turn_commands("/w", github=False, jira=False)
		self.assertFalse(any("gh " in c or "jira_service" in c for c in bare))
		full = quick_turn_commands("/w", github=True, jira=True)
		self.assertIn("python3 /w/docs/scripts/ops/with_github_app_token.py -- gh pr view", full)
		self.assertIn("python3 /w/docs/scripts/ops/jira_service.py get", full)
		self.assertFalse(any(word in " ".join(full) for word in ("comment ", "transition ", "pr merge", "push")))

	def test_allow_rules_are_prefixes_of_the_listed_commands(self):
		rules = quick_turn_allow_rules(["git -C <path> status", "bash /w/search.sh search"])
		self.assertEqual(["Bash(git -C * status*)", "Bash(bash /w/search.sh search*)"], rules)

	def test_the_command_is_restricted_one_shot_and_allowlisted(self):
		cmd = build_quick_command(LANE, commands=["git -C <path> status"], identity_prompt="I am Ned.")
		for flag, value in (("--permission-mode", "dontAsk"), ("--tools", "Read,Grep,Glob,Bash"),
		                    ("--model", "claude-opus-5-5"), ("--effort", "medium"), ("--output-format", "json")):
			self.assertEqual(value, cmd[cmd.index(flag) + 1])
		self.assertIn("--restricted", cmd)
		self.assertIn("--strict-mcp-config", cmd)
		self.assertNotIn("--resume", cmd)
		self.assertNotIn("--agents", cmd)
		allow = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
		self.assertEqual(["Bash(git -C * status*)"], allow)
		self.assertEqual(list(QUICK_DENY_RULES), cmd[cmd.index("--disallowedTools") + 1:cmd.index("--strict-mcp-config")])
		prompt = cmd[cmd.index("--append-system-prompt") + 1]
		self.assertIn(QUICK_HANDOFF_MARKER, prompt)
		self.assertIn("git -C <path> status", prompt)
		self.assertIn("I am Ned.", prompt)

	def test_credential_files_are_denied(self):
		for rule in ("Read(**/.envrc)", "Read(**/.env)", "Read(**/*.pem)", "Bash(*.env*)", "Bash(env*)"):
			self.assertIn(rule, QUICK_DENY_RULES)

	def test_jira_wrapper_check_needs_the_read_only_code(self):
		with tempfile.TemporaryDirectory() as root:
			script = Path(root) / "docs" / "scripts" / "ops" / "jira_service.py"
			self.assertFalse(jira_wrapper_read_only(Path(root)))
			script.parent.mkdir(parents=True)
			script.write_text("# CARGO_CHIEF_JIRA_READ_ONLY def read_only( READ_ONLY_COMMANDS\n")
			self.assertFalse(jira_wrapper_read_only(Path(root)), "a comment is not the code")
			script.write_text('E = "CARGO_CHIEF_JIRA_READ_ONLY"\nREAD_ONLY_COMMANDS = 1\ndef read_only():\n\tpass\n')
			self.assertTrue(jira_wrapper_read_only(Path(root)))


class QuickEnvTest(unittest.TestCase):
	def test_env_drops_aws_and_service_secrets_and_reads_only(self):
		base = {
			"PATH": "/bin", "AWS_PROFILE": "ned-agent", "CC_AWS_PROFILE": "x", "SLACK_BOT_TOKEN": "xoxb-1",
			"OPENAI_API_KEY": "sk-1", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-1",
			"CARGO_CHIEF_ESCALATION_CHANNEL": "C1", "CARGO_CHIEF_THREAD_BUNDLE_DIR": "/b",
		}
		env = quick_turn_env(base, root=Path("/w"), user="UKIRK", channel="C2", thread="1.0")
		for key in ("AWS_PROFILE", "CC_AWS_PROFILE", "SLACK_BOT_TOKEN", "OPENAI_API_KEY",
		            "CARGO_CHIEF_ESCALATION_CHANNEL", "CARGO_CHIEF_THREAD_BUNDLE_DIR"):
			self.assertNotIn(key, env)
		self.assertEqual("oauth-1", env["CLAUDE_CODE_OAUTH_TOKEN"])
		self.assertEqual({"contents": "read", "pull_requests": "read"},
		                 json.loads(env[safety.TOKEN_PERMISSIONS_ENV]))
		self.assertEqual("1", env[safety.JIRA_READ_ONLY_ENV])
		self.assertEqual(("/w", "UKIRK", "C2", "1.0"), (env["CARGO_CHIEF_ROOT"], env["CARGO_CHIEF_CURRENT_USER"],
		                                                env["CLAUDE_CHANNEL_ID"], env["CLAUDE_THREAD_TS"]))

	def test_secret_values_in_a_reply_are_redacted_and_reported(self):
		env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-abcdef", "GH_TOKEN": "ghs_12345678", "PATH": "/usr/local/bin"}
		text, leaked = redact_secret_values("token sk-ant-oat01-abcdef and ghs_12345678 in /usr/local/bin", env)
		self.assertTrue(leaked)
		self.assertEqual("token [redacted] and [redacted] in /usr/local/bin", text)
		self.assertEqual(("fine", False), redact_secret_values("fine", env))


class ParseQuickResultTest(unittest.TestCase):
	def test_outcomes(self):
		self.assertEqual(("answered", "It is on dev."), parse_quick_result(result("It is on dev.\n")))
		self.assertEqual(("skipped", ""), parse_quick_result(result(" SKIP ")))
		self.assertEqual(("handoff", "Picking this up."),
		                 parse_quick_result(result(f"Picking this up.\n{QUICK_HANDOFF_MARKER}")))
		self.assertEqual(("handoff", ""), parse_quick_result(result(QUICK_HANDOFF_MARKER)))

	def test_anything_unexpected_hands_off(self):
		for stdout in ("", "not json", "[]", result(""), result("x", is_error=True), result("x", subtype="error_max_turns"),
		               json.dumps({"subtype": "success", "result": 3})):
			with self.subTest(stdout):
				self.assertEqual("handoff", parse_quick_result(stdout)[0])


FUNCTIONS = ("_quick_lane", "_quick_lane_eligible", "_run_quick_turn")


def load_functions(**namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
	ns = {"os": os, "signal": signal, "subprocess": subprocess, "threading": threading, "SafetyError": SafetyError,
	      "logger": mock.MagicMock(), "audit_logger": mock.MagicMock(), "QUICK_LANE_QUEUE_WAIT": 0}
	ns.update(namespace)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
	return ns


class FakeLive:
	def __init__(self, channel="C1", busy=False, review=False, alive=True):
		self.channel, self.review = channel, review
		self.proc = mock.MagicMock(**{"poll.return_value": None if alive else 0})
		self.turn_lock = threading.Lock()
		if busy:
			self.turn_lock.acquire()


class EligibilityTest(unittest.TestCase):
	def setUp(self):
		self.live = {}
		self.paused = False
		self.config = {"quick_lane": {"model": "claude-opus-5-5", "effort": "medium"}}
		self.ns = load_functions(
			quick_lane_config=quick_lane_config, _load_model_config=lambda: self.config,
			_limit_paused=lambda: self.paused, _live_sessions=self.live, _live_sessions_lock=threading.Lock(),
		)

	def eligible(self, event=None, **flags):
		kwargs = {"harness_turn": False, "use_openai": False, "review_only": False, **flags}
		return self.ns["_quick_lane_eligible"](event or {"text": "status?"}, "1.0", "C1", **kwargs)

	def test_a_new_or_closed_thread_goes_to_the_quick_lane(self):
		self.assertTrue(self.eligible())
		self.live["1.0"] = FakeLive(alive=False)
		self.assertTrue(self.eligible())

	def test_a_thread_whose_session_is_mid_turn_goes_to_the_quick_lane(self):
		self.live["1.0"] = FakeLive(busy=True)
		self.assertTrue(self.eligible())

	def test_an_idle_session_takes_its_own_thread(self):
		self.live["1.0"] = FakeLive()
		self.assertFalse(self.eligible())

	def test_harness_turns_files_buttons_codex_reviews_limits_and_no_config_never_do(self):
		for kwargs in ({"harness_turn": True}, {"use_openai": True}, {"review_only": True}):
			self.assertFalse(self.eligible(**kwargs))
		self.assertFalse(self.eligible({"text": "x", "files": [{"id": "F1"}]}))
		self.assertFalse(self.eligible({"text": "x", "harness_action": True}))
		self.paused = True
		self.assertFalse(self.eligible())
		self.paused = False
		self.config = {}
		self.assertFalse(self.eligible())
		self.config = {"quick_lane": "on"}
		self.assertFalse(self.eligible(), "an invalid block turns the lane off")


class FakeProc:
	def __init__(self, stdout="", hang=False):
		self.stdout, self.hang, self.pid, self.calls = stdout, hang, 4321, 0

	def communicate(self, prompt=None, timeout=None):
		self.calls += 1
		if self.hang and self.calls == 1:
			raise subprocess.TimeoutExpired("claude", timeout)
		return self.stdout, ""


class RunQuickTurnTest(unittest.TestCase):
	def setUp(self):
		self.temp = tempfile.TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.root = Path(self.temp.name)
		self.posts, self.spawned, self.prepared = [], [], []
		self.proc = FakeProc(result("It is on dev."))
		self.existing = False
		self.slots = threading.BoundedSemaphore(2)

		def popen(cmd, **kwargs):
			self.spawned.append((cmd, kwargs))
			return self.proc

		def validate(root, channel, thread):
			if not self.existing:
				raise SafetyError("missing")

		self.ns = load_functions(
			quick_lane_config=quick_lane_config,
			_load_model_config=lambda: {"quick_lane": {"model": "claude-opus-5-5", "effort": "medium"}},
			_quick_slots=self.slots, validate_existing_thread_workspace=validate,
			prepare_thread_workspace=lambda root, channel, thread: self.prepared.append(thread),
			quick_turn_commands=quick_turn_commands, github_wrapper_downscopes=lambda root: True,
			jira_wrapper_read_only=lambda root: True, build_quick_command=build_quick_command,
			_identity_prompt=lambda: "", quick_turn_env=quick_turn_env, parse_quick_result=parse_quick_result,
			redact_secret_values=redact_secret_values,
			post_response=lambda channel, text, thread_ts=None: self.posts.append(text),
		)
		self.ns["subprocess"] = mock.MagicMock(Popen=popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
		                                       TimeoutExpired=subprocess.TimeoutExpired)

	def run_turn(self, env=None):
		policy = mock.MagicMock(root=self.root)
		with mock.patch.dict(os.environ, env or {"PATH": "/bin"}, clear=True):
			return self.ns["_run_quick_turn"](channel="C1", thread_ts="1.0", user_id="UKIRK",
			                                  room_policy=policy, prompt="envelope")

	def test_an_answer_posts_and_ends_the_message(self):
		self.assertEqual("answered", self.run_turn())
		self.assertEqual(["It is on dev."], self.posts)
		cmd, kwargs = self.spawned[0]
		self.assertIn("--restricted", cmd)
		self.assertEqual(self.root, kwargs["cwd"])
		self.assertTrue(kwargs["start_new_session"])
		self.assertEqual("1", kwargs["env"][safety.JIRA_READ_ONLY_ENV])

	def test_a_new_thread_gets_a_workspace_and_an_existing_one_is_left_alone(self):
		self.run_turn()
		self.assertEqual(["1.0"], self.prepared)
		self.existing = True
		self.run_turn()
		self.assertEqual(["1.0"], self.prepared, "an existing workspace keeps its saved session")

	def test_a_hand_off_posts_its_note_and_hands_off(self):
		self.proc = FakeProc(result(f"Picking this up.\n{QUICK_HANDOFF_MARKER}"))
		self.assertEqual("handoff", self.run_turn())
		self.assertEqual(["Picking this up."], self.posts)

	def test_a_skip_posts_nothing(self):
		self.proc = FakeProc(result("SKIP"))
		self.assertEqual("skipped", self.run_turn())
		self.assertEqual([], self.posts)

	def test_a_timeout_kills_the_group_and_hands_off(self):
		self.proc = FakeProc(hang=True)
		killed = []
		with mock.patch.object(os, "killpg", lambda pid, sig: killed.append((pid, sig))):
			self.assertEqual("handoff", self.run_turn())
		self.assertEqual([(4321, signal.SIGKILL)], killed)
		self.assertEqual([], self.posts)

	def test_a_reply_carrying_a_secret_is_never_posted(self):
		self.proc = FakeProc(result("the token is oauth-secret-value"))
		self.assertEqual("handoff", self.run_turn({"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret-value"}))
		self.assertEqual([], self.posts)

	def test_a_failure_hands_off_and_frees_the_slot(self):
		self.proc = FakeProc("not json")
		self.assertEqual("handoff", self.run_turn())
		self.ns["build_quick_command"] = mock.MagicMock(side_effect=RuntimeError("boom"))
		self.assertEqual("handoff", self.run_turn())
		for _ in range(2):
			self.assertTrue(self.slots.acquire(blocking=False), "every slot came back")

	def test_full_slots_hand_off_without_running(self):
		self.slots.acquire()
		self.slots.acquire()
		self.assertEqual("handoff", self.run_turn())
		self.assertEqual([], self.spawned)


if __name__ == "__main__":
	unittest.main()
