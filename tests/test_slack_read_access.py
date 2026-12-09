import ast
import builtins
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import cargo_chief_safety as safety
from cargo_chief_safety import (
	QUICK_HARNESS_PROMPT,
	newest_within,
	parse_slack_permalink,
	quick_context,
	record_task_thread,
	slack_permalinks,
)

BOT = Path(__file__).parents[1] / "bot.py"
LINK = "https://cargochief.slack.com/archives/C0PUBLIC1/p1765200000123456"
READ_FUNCTIONS = ("SlackReadRefused", "_slack_conversation", "slack_read_allowed", "fetch_channel_history", "_thread_root",
                  "read_slack_link", "_quick_linked_threads")
SESSION_FUNCTIONS = ("_quick_live_sessions",)
BUNDLE_FUNCTIONS = ("_record_bundle_thread",)


def load(names, **namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
	ns = {"time": time, "threading": threading, "logger": mock.MagicMock(), "SLACK_READ_CACHE_SECONDS": 60.0,
	      "_slack_read_cache": {}, "_slack_read_cache_lock": threading.Lock(), "Path": Path}
	ns.update(namespace)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
	return ns


ROOMS = {
	"C0PUBLIC1": {"is_channel": True, "is_private": False, "is_member": True},
	"C0OUTSIDE": {"is_channel": True, "is_private": False, "is_member": False},
	"C0PRIVATE": {"is_channel": True, "is_private": True, "is_member": True},
	"G0LEGACY1": {"is_group": True, "is_private": True},
	"G0GROUPDM": {"is_mpim": True, "is_private": True},
	"D0KIRKDM1": {"is_im": True, "user": "UKIRK"},
	"D0LISADM1": {"is_im": True, "user": "UOTHER"},
}


class FakeSlack:
	def __init__(self):
		self.info_calls, self.reads = [], []

	def conversations_info(self, channel):
		self.info_calls.append(channel)
		if channel not in ROOMS:
			raise RuntimeError("channel_not_found")
		return {"channel": dict(ROOMS[channel], id=channel)}

	def conversations_replies(self, channel, ts, limit):
		self.reads.append(("replies", channel, ts))
		if ts == "1765200000.999999":
			return {"messages": [{"ts": ts, "thread_ts": "1765200000.123456", "user": "UKIRK", "text": "a reply"}]}
		return {"messages": [{"ts": ts, "user": "UKIRK", "text": f"root {channel}"},
		                     {"ts": "1765200001.000000", "user": "UNED", "text": "on dev"}]}

	def conversations_history(self, channel, limit):
		self.reads.append(("history", channel, None))
		return {"messages": [{"ts": "1.0", "user": "UKIRK", "text": "hello"}]}


def read_namespace(slack):
	ns = load(READ_FUNCTIONS, slack_client=slack, _get_user_name=lambda user: f"name-{user}",
	          parse_slack_permalink=parse_slack_permalink, slack_permalinks=slack_permalinks,
	          newest_within=newest_within, QUICK_LINKED_THREAD_BYTES=safety.QUICK_LINKED_THREAD_BYTES)
	return ns


class ReadGateTest(unittest.TestCase):
	def setUp(self):
		self.slack = FakeSlack()
		self.ns = read_namespace(self.slack)

	def allowed(self, channel):
		return self.ns["slack_read_allowed"](channel)

	def test_a_public_channel_this_agent_is_in_is_readable(self):
		self.assertTrue(self.allowed("C0PUBLIC1")[0])

	def test_a_public_channel_it_is_not_in_is_refused(self):
		ok, reason = self.allowed("C0OUTSIDE")
		self.assertFalse(ok)
		self.assertIn("not a member", reason)

	def test_private_channels_are_refused(self):
		for channel in ("C0PRIVATE", "G0LEGACY1"):
			with self.subTest(channel):
				ok, reason = self.allowed(channel)
				self.assertFalse(ok)
				self.assertIn("private", reason)

	def test_a_group_dm_is_refused(self):
		ok, reason = self.allowed("G0GROUPDM")
		self.assertFalse(ok)
		self.assertIn("group DM", reason)

	def test_its_own_dm_is_readable(self):
		self.assertTrue(self.allowed("D0KIRKDM1")[0])

	def test_a_conversation_slack_cannot_describe_is_refused(self):
		ok, reason = self.allowed("C0MISSING")
		self.assertFalse(ok)
		self.assertIn("could not check", reason)

	def test_the_answer_is_cached_briefly(self):
		self.allowed("C0PUBLIC1")
		self.allowed("C0PUBLIC1")
		self.assertEqual(["C0PUBLIC1"], self.slack.info_calls)

	def test_history_reads_nothing_from_a_refused_channel(self):
		with self.assertRaisesRegex(self.ns["SlackReadRefused"], "not a member"):
			self.ns["fetch_channel_history"]("C0OUTSIDE")
		self.assertEqual([], self.slack.reads)
		self.assertIn("hello", self.ns["fetch_channel_history"]("C0PUBLIC1"))


class PermalinkParseTest(unittest.TestCase):
	def test_a_top_level_link(self):
		link = parse_slack_permalink(LINK)
		self.assertEqual(("C0PUBLIC1", "1765200000.123456", None), (link.channel, link.ts, link.thread_ts))

	def test_a_reply_link_names_its_thread(self):
		for url in (f"{LINK}?thread_ts=1765199999.000100&cid=C0PUBLIC1",
		            f"{LINK}?thread_ts=1765199999.000100&amp;cid=C0PUBLIC1"):
			with self.subTest(url):
				link = parse_slack_permalink(url)
				self.assertEqual("1765199999.000100", link.thread_ts)
				self.assertEqual("1765200000.123456", link.ts)

	def test_malformed_links_are_refused(self):
		for url in (
			"https://cargochief.slack.com/archives/C0PUBLIC1/p123",
			"https://evil.example.com/archives/C0PUBLIC1/p1765200000123456",
			"http://cargochief.slack.com/archives/C0PUBLIC1/p1765200000123456",
			"https://cargochief.slack.com/archives/c0public1/p1765200000123456",
			"https://cargochief.slack.com/archives/C0PUBLIC1/p1765200000123456x",
			f"{LINK}?thread_ts=nope",
			f"{LINK}?thread_ts=1.000001&thread_ts=2.000002",
			f"{LINK}?cid=C0OTHER11",
			f"{LINK} trailing",
			"",
			None,
		):
			with self.subTest(url):
				self.assertIsNone(parse_slack_permalink(url))

	def test_a_message_yields_at_most_two_distinct_links(self):
		text = (f"see <{LINK}|this> and <{LINK}> and "
		        "https://cargochief.slack.com/archives/C0OUTSIDE/p1765200000000001 and "
		        "https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000002")
		links = slack_permalinks(text)
		self.assertEqual(["C0PUBLIC1", "C0OUTSIDE"], [link.channel for link in links])
		self.assertEqual([], slack_permalinks("no links, just CN-1 and https://github.com/x"))


class ReadLinkTest(unittest.TestCase):
	def setUp(self):
		self.slack = FakeSlack()
		self.ns = read_namespace(self.slack)

	def test_a_link_into_a_channel_this_agent_is_not_in_is_refused_unread(self):
		with self.assertRaisesRegex(self.ns["SlackReadRefused"], "not a member"):
			self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0OUTSIDE/p1765200000123456")
		self.assertEqual([], self.slack.reads)

	def test_a_link_that_is_not_a_permalink_is_refused(self):
		with self.assertRaisesRegex(self.ns["SlackReadRefused"], "not a Slack message link"):
			self.ns["read_slack_link"]("https://example.com")

	def test_a_reply_link_prints_its_whole_thread(self):
		text = self.ns["read_slack_link"](f"{LINK}?thread_ts=1765199999.000100&cid=C0PUBLIC1")
		self.assertEqual([("replies", "C0PUBLIC1", "1765199999.000100")], self.slack.reads)
		self.assertIn("name-UNED (UNED): on dev", text)

	def test_a_reply_link_without_thread_ts_resolves_its_root(self):
		self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0PUBLIC1/p1765200000999999")
		self.assertEqual(("replies", "C0PUBLIC1", "1765200000.123456"), self.slack.reads[-1])


class QuickLinkedThreadsTest(unittest.TestCase):
	def setUp(self):
		self.slack = FakeSlack()
		self.ns = read_namespace(self.slack)

	def linked(self, text, user="UKIRK"):
		return self.ns["_quick_linked_threads"](text, user, threading.Event())

	def test_a_permitted_thread_is_read_and_a_refused_one_is_listed_with_its_reason(self):
		found = self.linked(f"is <{LINK}> done? and https://cargochief.slack.com/archives/C0PRIVATE/p1765200000000001")
		self.assertEqual(2, len(found))
		self.assertIn("on dev", found[0]["messages"])
		self.assertFalse(found[0]["older_messages_cut"])
		self.assertEqual("1765200000.123456", found[0]["thread_ts"])
		self.assertIn("private", found[1]["not_read"])
		self.assertNotIn("messages", found[1])
		self.assertNotIn(("replies", "C0PRIVATE", "1765200000.000001"), self.slack.reads)

	def test_only_the_askers_own_dm_is_read(self):
		mine = "https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000001"
		theirs = "https://cargochief.slack.com/archives/D0LISADM1/p1765200000000001"
		found = self.linked(f"{mine} {theirs}")
		self.assertIn("messages", found[0])
		self.assertIn("someone else", found[1]["not_read"])
		self.assertEqual({"D0KIRKDM1"}, {channel for _, channel, _ in self.slack.reads})

	def test_a_linked_thread_keeps_its_newest_messages_within_the_cap(self):
		self.ns["QUICK_LINKED_THREAD_BYTES"] = 30
		found = self.linked(LINK)
		self.assertTrue(found[0]["older_messages_cut"])
		self.assertIn("on dev", found[0]["messages"])
		self.assertNotIn("root", found[0]["messages"])

	def test_the_context_carries_linked_threads_as_data(self):
		payload = json.loads(quick_context({}, {}, linked_threads=self.linked(LINK)).split("\n", 1)[1])
		self.assertIn("on dev", payload["linked_slack_threads"][0]["messages"])
		self.assertNotIn("linked_slack_threads", json.loads(quick_context({}, {}).split("\n", 1)[1]))

	def test_newest_within_cuts_at_a_line_start(self):
		self.assertEqual(("a\nb", False), newest_within("a\nb", 10))
		self.assertEqual(("ccc", True), newest_within("aaaa\nbbbb\nccc", 6))


class FakeReporter:
	def __init__(self, step):
		self.step, self.active = step, True


class FakeLive:
	def __init__(self, channel, busy=False, review=False, step="", idle=0):
		self.channel, self.review = channel, review
		self.proc = mock.MagicMock(**{"poll.return_value": None})
		self.turn_lock = threading.Lock()
		if busy:
			self.turn_lock.acquire()
		self.reporter = FakeReporter(step)
		self.last_activity = time.time() - idle


class QuickLiveSessionsTest(unittest.TestCase):
	def setUp(self):
		self.live = {
			"1.0": FakeLive("C0PUBLIC1", busy=True, step="running the test suite", idle=30),
			"2.0": FakeLive("D0KIRKDM1", step="stale", idle=600),
			"3.0": FakeLive("C0PUBLIC1", review=True),
		}
		self.links = []
		self.ns = load(SESSION_FUNCTIONS, _live_sessions=self.live, _live_sessions_lock=threading.Lock(),
		               _quick_session_meta={}, _is_channel_private=lambda channel: False,
		               _thread_link=lambda channel, ts, fallback: self.links.append(ts) or f"https://x.slack.com/{channel}/{ts}",
		               _thread_ticket_keys=lambda channel, ts: frozenset({"CN-7"}) if ts == "1.0" else frozenset())

	def test_each_work_session_carries_its_link_state_tickets_and_progress(self):
		listed = {entry["thread_link"]: entry for entry in self.ns["_quick_live_sessions"]("C0PUBLIC1", "1.0")}
		self.assertEqual(2, len(listed), "a review session is not work")
		here = listed["https://x.slack.com/C0PUBLIC1/1.0"]
		self.assertEqual((True, "working", ["CN-7"], "running the test suite", "channel"),
		                 (here["this_thread"], here["state"], here["tickets"], here["progress"], here["room"]))
		self.assertGreaterEqual(here["seconds_since_activity"], 30)
		dm = listed["https://x.slack.com/D0KIRKDM1/2.0"]
		self.assertEqual((False, "idle", None, "dm"), (dm["this_thread"], dm["state"], dm["progress"], dm["room"]))

	def test_permalinks_are_looked_up_once_per_thread(self):
		self.ns["_quick_live_sessions"]("C0PUBLIC1", "1.0")
		self.ns["_quick_live_sessions"]("C0PUBLIC1", "1.0")
		self.assertEqual(["1.0", "2.0"], sorted(self.links))

	def test_the_context_carries_them(self):
		payload = json.loads(quick_context({}, {}, live_sessions=[{"thread_link": "L"}]).split("\n", 1)[1])
		self.assertEqual([{"thread_link": "L"}], payload["your_live_sessions"])


class TaskThreadLineTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.bundle = Path(self.tmp.name) / "CN-1-thing"
		self.bundle.mkdir()
		self.task = self.bundle / "TASK.md"

	def test_the_line_is_added_once_and_updated_in_place(self):
		self.task.write_text("# CN-1-thing\n\n- **Ticket:** CN-1\n- **Status:** in progress\n\n## Notes\nThread: prose\n")
		self.assertTrue(record_task_thread(self.bundle, LINK))
		first = self.task.read_text()
		self.assertEqual(f"# CN-1-thing\n\n- **Thread:** {LINK}\n- **Ticket:** CN-1\n- **Status:** in progress\n\n"
		                 "## Notes\nThread: prose\n", first, "only the marked line is the harness's")
		self.assertFalse(record_task_thread(self.bundle, LINK), "the same thread writes nothing")
		self.assertEqual(first, self.task.read_text())
		other = "https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000001"
		self.assertTrue(record_task_thread(self.bundle, other))
		self.assertEqual(first.replace(LINK, other), self.task.read_text())

	def test_a_heading_only_file_gets_the_line_under_its_heading(self):
		self.task.write_text("# CN-1\nnotes\n")
		record_task_thread(self.bundle, LINK)
		self.assertEqual(f"# CN-1\n\n- **Thread:** {LINK}\nnotes\n", self.task.read_text())

	def test_an_unusable_link_or_task_writes_nothing(self):
		self.task.write_text("x\n")
		self.assertFalse(record_task_thread(self.bundle, "C1/1.0"))
		self.assertEqual("x\n", self.task.read_text())
		self.task.unlink()
		target = Path(self.tmp.name) / "elsewhere.md"
		target.write_text("y\n")
		self.task.symlink_to(target)
		self.assertFalse(record_task_thread(self.bundle, LINK))
		self.assertEqual("y\n", target.read_text())

	def test_the_harness_records_the_owning_threads_permalink(self):
		self.task.write_text("x\n")
		ns = load(BUNDLE_FUNCTIONS, record_task_thread=record_task_thread,
		          _thread_link=lambda channel, ts, fallback: LINK if ts == "1765200000.123456" else fallback)
		ns["_record_bundle_thread"](self.bundle, "C0PUBLIC1", "1765200000.123456")
		self.assertIn(f"- **Thread:** {LINK}", self.task.read_text())
		ns["_record_bundle_thread"](self.bundle, "C0PUBLIC1", "9.0")
		self.assertIn(LINK, self.task.read_text(), "a failed permalink leaves the line alone")


class PromptTest(unittest.TestCase):
	def test_the_quick_prompt_names_linked_threads_and_keeps_its_slack_limit(self):
		for text in ("Slack threads the message links", "Slack beyond what the harness passed in", "this_thread",
		             "Shared-room status rule"):
			self.assertIn(text, QUICK_HARNESS_PROMPT)


class NamesResolveTest(unittest.TestCase):
	"""Every global the new read and session functions use exists in bot.py."""

	def test_the_functions_use_only_defined_or_imported_names(self):
		tree = ast.parse(BOT.read_text(encoding="utf-8"))
		defined = set(dir(builtins))
		for node in tree.body:
			if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
				defined.add(node.name)
			elif isinstance(node, (ast.Assign, ast.AnnAssign)):
				targets = node.targets if isinstance(node, ast.Assign) else [node.target]
				defined.update(t.id for t in targets if isinstance(t, ast.Name))
			elif isinstance(node, (ast.Import, ast.ImportFrom)):
				defined.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
		names = READ_FUNCTIONS + SESSION_FUNCTIONS + BUNDLE_FUNCTIONS
		functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names]
		self.assertEqual(len(names), len(functions))
		for function in functions:
			local = {a.arg for a in ast.walk(function) if isinstance(a, ast.arg)}
			local |= {n.id for n in ast.walk(function) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
			local |= {h.name for h in ast.walk(function) if isinstance(h, ast.ExceptHandler) and h.name}
			missing = {n.id for n in ast.walk(function)
			           if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in local | defined}
			self.assertEqual(set(), missing, function.name)


if __name__ == "__main__":
	unittest.main()
