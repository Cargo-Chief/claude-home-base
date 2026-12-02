import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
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
	reply_leaks_secret,
	work_snapshot,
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

	def test_an_invalid_block_is_refused_as_a_safety_error(self):
		for block in (
			"on", {"model": "gpt-6-sol", "effort": "medium"}, {"model": "claude-opus-5-5", "effort": "fast"},
			{"model": "claude-opus-5-5", "effort": ["medium"]}, {"model": "claude-opus-5-5", "effort": {"a": 1}},
			{"model": "claude-opus-5-5", "effort": "medium", "timeout": 5},
			{"model": "claude-opus-5-5", "effort": "medium", "timeout": True},
		):
			with self.subTest(block), self.assertRaises(SafetyError):
				quick_lane_config({"quick_lane": block})


class QuickCommandTest(unittest.TestCase):
	def test_the_command_list_is_exact_and_has_no_git(self):
		self.assertEqual(["bash /w/claude-home-base/search/cargo_chief_search.sh search"],
		                 quick_turn_commands("/w", github=False, jira=False))
		full = quick_turn_commands("/w", github=True, jira=True)
		wrapper = "python3 /w/docs/scripts/ops/with_github_app_token.py -- gh"
		self.assertEqual([
			"bash /w/claude-home-base/search/cargo_chief_search.sh search",
			f"{wrapper} pr view", f"{wrapper} pr list", f"{wrapper} pr diff",
			"python3 /w/docs/scripts/ops/jira_service.py get", "python3 /w/docs/scripts/ops/jira_service.py search",
			"python3 /w/docs/scripts/ops/jira_service.py comments",
			"python3 /w/docs/scripts/ops/jira_service.py transitions",
		], full)
		self.assertFalse(any(command.split()[0] == "git" or " git " in command for command in full))

	def test_allow_rules_take_the_bare_command_or_the_command_and_arguments(self):
		self.assertEqual(["Bash(bash /w/s.sh search)", "Bash(bash /w/s.sh search *)"],
		                 quick_turn_allow_rules(["bash /w/s.sh search"]))

	def test_the_command_is_restricted_one_shot_and_allowlisted(self):
		cmd = build_quick_command(LANE, commands=["bash /w/s.sh search"], identity_prompt="I am Ned.")
		for flag, value in (("--permission-mode", "dontAsk"), ("--tools", "Read,Grep,Glob,Bash"),
		                    ("--model", "claude-opus-5-5"), ("--effort", "medium"), ("--output-format", "json")):
			self.assertEqual(value, cmd[cmd.index(flag) + 1])
		self.assertIn("--restricted", cmd)
		self.assertIn("--strict-mcp-config", cmd)
		self.assertNotIn("--resume", cmd)
		self.assertNotIn("--agents", cmd)
		allow = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
		self.assertEqual(["Bash(bash /w/s.sh search)", "Bash(bash /w/s.sh search *)"], allow)
		self.assertEqual(list(QUICK_DENY_RULES), cmd[cmd.index("--disallowedTools") + 1:cmd.index("--strict-mcp-config")])
		prompt = cmd[cmd.index("--append-system-prompt") + 1]
		self.assertIn(QUICK_HANDOFF_MARKER, prompt)
		self.assertIn("bash /w/s.sh search ...", prompt)
		self.assertIn("customer data", prompt)
		self.assertIn("I am Ned.", prompt)

	def test_the_jira_search_comparison_survives_the_redirect_denies(self):
		# The CLI matches deny globs against the command; a >= comparison must not look like a redirect.
		jql = 'python3 /w/docs/scripts/ops/jira_service.py search "project = CN AND updated >= -7d"'
		redirects = [rule[5:-1] for rule in QUICK_DENY_RULES if rule.startswith("Bash(") and ">" in rule]
		import fnmatch
		self.assertFalse([rule for rule in redirects if fnmatch.fnmatchcase(jql, rule)])
		self.assertTrue([rule for rule in redirects if fnmatch.fnmatchcase("gh pr view 1 > out.txt", rule)])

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
	def test_env_drops_aws_service_secrets_and_launcher_state(self):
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

	def test_a_secret_whole_reversed_or_sliced_is_caught(self):
		secret = "sk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123456789"
		env = {"CLAUDE_CODE_OAUTH_TOKEN": secret, "PATH": "/usr/local/bin/and/more/than/sixteen"}
		for text in (f"token {secret}", secret[::-1], f"part one: {secret[:20]}", f"tail {secret[-17:]}"):
			with self.subTest(text):
				self.assertTrue(reply_leaks_secret(text, env))
		self.assertFalse(reply_leaks_secret("all fine, see /usr/local/bin/and/more/than/sixteen", env),
		                 "values under non-secret keys are not secrets")
		self.assertFalse(reply_leaks_secret(f"short piece {secret[:15]}", env))


class WorkSnapshotTest(unittest.TestCase):
	def test_it_lists_sessions_and_bundles_with_task_notes(self):
		with tempfile.TemporaryDirectory() as root:
			repo = Path(root) / "worktrees" / "CN-1-thing" / "c4"
			repo.mkdir(parents=True)
			subprocess.run(["git", "init", "-q", "-b", "CN-1-thing", str(repo)], check=True)
			subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
			                "commit", "-q", "--allow-empty", "-m", "first change"], check=True)
			(repo / "new.txt").write_text("x")
			(repo.parent / "TASK.md").write_text("# CN-1\nShip the thing\n" + "line\n" * 40)
			text = work_snapshot(Path(root), [("1.0", "C1", True), ("2.0", "D2", False)])
		self.assertIn("- thread 1.0 in C1: working", text)
		self.assertIn("- thread 2.0 in D2: idle", text)
		self.assertIn("- CN-1-thing", text)
		self.assertIn("c4: branch CN-1-thing, 1 uncommitted, last commit: first change", text)
		self.assertIn("    | Ship the thing", text)
		self.assertEqual(safety.QUICK_TASK_LINES, text.count("    | "))

	def test_an_empty_workspace_says_so_and_a_huge_one_is_capped(self):
		with tempfile.TemporaryDirectory() as root:
			self.assertIn("Live sessions:\n- none\nWorktree bundles (newest first):\n- none", work_snapshot(Path(root), []))
			for index in range(15):
				bundle = Path(root) / "worktrees" / f"CN-{index}"
				bundle.mkdir(parents=True)
				(bundle / "TASK.md").write_text("x" * 2000 + "\n" + "y\n" * 30)
			text = work_snapshot(Path(root), [])
		self.assertLessEqual(len(text), safety.QUICK_SNAPSHOT_LIMIT + 40)
		self.assertTrue(text.endswith("[snapshot truncated]"))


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


FUNCTIONS = ("_quick_lane", "_quick_lane_for", "_run_quick_turn", "_wait_in_work_queue", "_queued_work_still_admitted")


def load_functions(**namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
	ns = {"os": os, "subprocess": subprocess, "threading": threading, "time": time, "SafetyError": SafetyError,
	      "logger": mock.MagicMock(), "audit_logger": mock.MagicMock(), "QUICK_LANE_QUEUE_WAIT": 0,
	      "QUICK_LANE_POLL": 0.01}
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


class LaneForTest(unittest.TestCase):
	def setUp(self):
		self.live = {}
		self.paused = False
		self.config = {"quick_lane": {"model": "claude-opus-5-5", "effort": "medium"}}
		self.ns = load_functions(
			quick_lane_config=quick_lane_config, _load_model_config=lambda: self.config,
			_limit_paused=lambda: self.paused, _live_sessions=self.live, _live_sessions_lock=threading.Lock(),
		)

	def lane(self, event=None, **flags):
		kwargs = {"harness_turn": False, "use_openai": False, "review_only": False, **flags}
		return self.ns["_quick_lane_for"](event or {"text": "status?"}, "1.0", "C1", **kwargs)

	def test_a_new_or_closed_thread_goes_to_the_quick_lane(self):
		self.assertEqual(LANE, self.lane())
		self.live["1.0"] = FakeLive(alive=False)
		self.assertEqual(LANE, self.lane())

	def test_a_thread_whose_session_is_mid_turn_goes_to_the_quick_lane(self):
		self.live["1.0"] = FakeLive(busy=True)
		self.assertEqual(LANE, self.lane())

	def test_an_idle_session_takes_its_own_thread(self):
		self.live["1.0"] = FakeLive()
		self.assertIsNone(self.lane())

	def test_harness_turns_files_buttons_codex_reviews_limits_and_bad_config_never_do(self):
		for kwargs in ({"harness_turn": True}, {"use_openai": True}, {"review_only": True}):
			self.assertIsNone(self.lane(**kwargs))
		self.assertIsNone(self.lane({"text": "x", "files": [{"id": "F1"}]}))
		self.assertIsNone(self.lane({"text": "x", "harness_action": True}))
		self.paused = True
		self.assertIsNone(self.lane())
		self.paused = False
		for config in ({}, {"quick_lane": "on"}, {"quick_lane": {"model": "claude-opus-5-5", "effort": ["medium"]}}):
			self.config = config
			self.assertIsNone(self.lane(), "an absent or invalid block turns the lane off")


class FakeProc:
	"""communicate() hangs for ``hang`` polls (or forever), then returns stdout."""

	def __init__(self, stdout="", hang=0):
		self.stdout_text, self.hang, self.pid, self.calls, self.prompts = stdout, hang, 4321, 0, []
		self.stdout, self.stdin = mock.MagicMock(), mock.MagicMock()

	def communicate(self, prompt=None, timeout=None):
		self.calls += 1
		self.prompts.append(prompt)
		if self.hang is None or self.calls <= self.hang:
			raise subprocess.TimeoutExpired("claude", timeout)
		return self.stdout_text, ""


class RunQuickTurnTest(unittest.TestCase):
	def setUp(self):
		self.temp = tempfile.TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.root = Path(self.temp.name)
		self.posts, self.spawned, self.prepared, self.stopped = [], [], [], []
		self.proc = FakeProc(result("It is on dev."))
		self.existing = False
		self.slots = threading.BoundedSemaphore(2)
		self.cancel = threading.Event()

		def popen(cmd, **kwargs):
			self.spawned.append((cmd, kwargs))
			return self.proc

		def validate(root, channel, thread):
			if not self.existing:
				raise SafetyError("missing")

		self.ns = load_functions(
			_quick_slots=self.slots, validate_existing_thread_workspace=validate,
			prepare_thread_workspace=lambda root, channel, thread: self.prepared.append(thread),
			quick_turn_commands=quick_turn_commands, github_wrapper_downscopes=lambda root: True,
			jira_wrapper_read_only=lambda root: True, build_quick_command=build_quick_command,
			_identity_prompt=lambda: "", quick_turn_env=quick_turn_env, parse_quick_result=parse_quick_result,
			reply_leaks_secret=reply_leaks_secret, _quick_snapshot=lambda root: "SNAPSHOT",
			stop_process_tree=lambda proc: self.stopped.append(proc.pid),
			post_response=self.post,
		)
		self.ns["subprocess"] = mock.MagicMock(Popen=popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
		                                       TimeoutExpired=subprocess.TimeoutExpired)

	def post(self, channel, text, thread_ts=None):
		self.posts.append(text)

	def run_turn(self, env=None, timeout=240):
		policy = mock.MagicMock(root=self.root)
		with mock.patch.dict(os.environ, env or {"PATH": "/bin"}, clear=True):
			return self.ns["_run_quick_turn"](
				lane=QuickLaneConfig("claude-opus-5-5", "medium", timeout), channel="C1", thread_ts="1.0",
				user_id="UKIRK", room_policy=policy, prompt="envelope", cancelled=self.cancel)

	def test_an_answer_posts_and_ends_the_message(self):
		self.assertEqual("answered", self.run_turn())
		self.assertEqual(["It is on dev."], self.posts)
		cmd, kwargs = self.spawned[0]
		self.assertIn("--restricted", cmd)
		self.assertEqual(self.root / "docs", kwargs["cwd"], "the turn runs in the docs repo, not the root")
		self.assertTrue(kwargs["start_new_session"])
		self.assertEqual("1", kwargs["env"][safety.JIRA_READ_ONLY_ENV])
		self.assertEqual("SNAPSHOT\n\nenvelope", self.proc.prompts[0])

	def test_the_prompt_is_sent_once_across_polls(self):
		self.proc = FakeProc(result("ok"), hang=2)
		self.assertEqual("answered", self.run_turn())
		self.assertEqual(["SNAPSHOT\n\nenvelope", None, None], self.proc.prompts)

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

	def test_a_timeout_stops_the_tree_without_waiting_on_the_pipes_and_hands_off(self):
		self.proc = FakeProc(hang=None)
		with mock.patch.object(time, "monotonic", side_effect=[0, 0, 1000, 1000, 1000]):
			self.assertEqual("handoff", self.run_turn(timeout=30))
		self.assertEqual([4321], self.stopped)
		self.proc.stdout.close.assert_called_once()
		self.assertEqual([], self.posts)

	def test_stop_ends_a_running_quick_turn(self):
		self.proc = FakeProc(hang=None)
		self.cancel.set()
		self.assertEqual("stopped", self.run_turn())
		self.assertEqual([4321], self.stopped)
		self.assertEqual([], self.posts)

	def test_a_reply_carrying_a_secret_is_never_posted(self):
		secret = "oauth-secret-value-0123456789"
		self.proc = FakeProc(result(f"the token starts {secret[:18]}"))
		self.assertEqual("handoff", self.run_turn({"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": secret}))
		self.assertEqual([], self.posts)

	def test_a_failure_hands_off_but_a_failure_after_posting_counts_as_answered(self):
		self.proc = FakeProc("not json")
		self.assertEqual("handoff", self.run_turn())
		self.ns["build_quick_command"] = mock.MagicMock(side_effect=RuntimeError("boom"))
		self.assertEqual("handoff", self.run_turn())
		self.ns["build_quick_command"] = build_quick_command

		def half_posted(channel, text, thread_ts=None):
			self.posts.append(text[:5])
			raise RuntimeError("slack 500")

		self.ns["post_response"] = half_posted
		self.proc = FakeProc(result("A long answer"))
		self.assertEqual("answered", self.run_turn(), "the normal path must not answer again")
		for _ in range(2):
			self.assertTrue(self.slots.acquire(blocking=False), "every slot came back")

	def test_full_slots_hand_off_without_running(self):
		self.slots.acquire()
		self.slots.acquire()
		self.assertEqual("handoff", self.run_turn())
		self.assertEqual([], self.spawned)


class WorkQueueTest(unittest.TestCase):
	def setUp(self):
		self.queue = []
		self.open = True
		self.ns = load_functions(
			_work_queue=self.queue, _work_queue_lock=threading.Lock(), QUEUED_WORK_MAX=2, QUEUED_WORK_POLL=0.01,
			_work_slot_open=lambda thread: self.open,
		)

	def wait(self, cancel=None, front=False, deadline=None):
		return self.ns["_wait_in_work_queue"]("1.0", deadline or time.monotonic() + 5, cancel or threading.Event(),
		                                      front=front, sleep=lambda seconds: time.sleep(0.005))

	def test_the_first_waiter_takes_an_open_slot_and_leaves_the_queue(self):
		self.assertEqual("ready", self.wait())
		self.assertEqual([], self.queue)

	def test_a_waiter_behind_another_waits_its_turn(self):
		head = object()
		self.queue.append(head)
		results = []
		worker = threading.Thread(target=lambda: results.append(self.wait()))
		worker.start()
		time.sleep(0.05)
		self.assertEqual([], results, "the slot is open but someone is ahead")
		self.queue.remove(head)
		worker.join(2)
		self.assertEqual(["ready"], results)

	def test_a_retry_goes_back_in_at_the_front(self):
		self.queue.append(object())
		self.assertEqual("ready", self.wait(front=True))

	def test_the_queue_has_a_cap_cancel_and_deadline(self):
		self.queue.extend([object(), object()])
		self.assertEqual("full", self.wait())
		self.queue.clear()
		self.open = False
		cancel = threading.Event()
		cancel.set()
		self.assertEqual("cancelled", self.wait(cancel=cancel))
		self.assertEqual("expired", self.wait(deadline=time.monotonic() + 0.03))
		self.assertEqual([], self.queue)

	def test_queued_work_is_readmitted_only_under_the_same_room_policy(self):
		policy = object()
		state = {"authorized": True, "policy": policy}
		ns = load_functions(is_authorized=lambda user: state["authorized"], _load_model_config=lambda: {},
		                    resolve_room_policy=lambda config, channel, user: state["policy"])
		admitted = ns["_queued_work_still_admitted"]
		self.assertTrue(admitted("UKIRK", "C1", policy))
		state["policy"] = object()
		self.assertFalse(admitted("UKIRK", "C1", policy))
		state["policy"], state["authorized"] = policy, False
		self.assertFalse(admitted("UKIRK", "C1", policy))


if __name__ == "__main__":
	unittest.main()
