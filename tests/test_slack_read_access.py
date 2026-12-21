import ast
import builtins
import contextlib
import io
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
                  "read_slack_link", "_quick_linked_threads", "_slack_error_label", "_print_slack_read",
                  "_channel_read_rule", "_slack_identity", "_own_bot_user_id", "_bot_posted_in_thread", "_was_in_thread",
                  "_permitted_link_root", "_slack_read_cache_put", "_is_own_post", "_cli_room_refusal")
SESSION_FUNCTIONS = ("_quick_session_room", "_quick_live_sessions", "_session_opening", "_room_kind")
BUNDLE_FUNCTIONS = ("_record_bundle_thread",)
THREAD_FUNCTIONS = ("_agent_thread_roots", "_thread_room", "_quick_thread_link", "_quick_recent_threads",
                    "_fetch_thread_facts", "_backfill_record", "_my_threads_text", "_backfill_thread_openings",
                    "_note_answered", "_creation_opening", "_record_handoff_thread")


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
	"G0CONTRA1": {"is_mpim": True, "is_im": True},
	"C0SHARED1": {"is_channel": True, "is_private": False, "is_member": True, "is_ext_shared": True},
	"C0ORGSHRD": {"is_channel": True, "is_private": False, "is_member": True, "is_org_shared": True},
}


class FakeSlackClientError(Exception):
	pass


class FakeSlackApiError(FakeSlackClientError):
	def __init__(self, code):
		super().__init__(f"The request to the Slack API failed. secret body {code}")
		self.response = {"ok": False, "error": code}


class FakeSlack:
	def __init__(self):
		self.info_calls, self.reads = [], []
		self.bot_threads, self.pages, self.refused = set(), {}, {}
		self.auth_calls = 0

	def auth_test(self):
		self.auth_calls += 1
		return {"user_id": "UBOT", "bot_id": "BBOT", "url": "https://cargochief.slack.com/"}

	def conversations_info(self, channel):
		self.info_calls.append(channel)
		if channel not in ROOMS:
			raise RuntimeError("channel_not_found")
		return {"channel": dict(ROOMS[channel], id=channel)}

	def conversations_replies(self, channel, ts, limit, cursor=None):
		self.reads.append(("replies", channel, ts))
		if channel in self.refused:
			raise FakeSlackApiError(self.refused[channel])
		if ts == "1765200000.999999":
			return {"messages": [{"ts": ts, "thread_ts": "1765200000.123456", "user": "UKIRK", "text": "a reply"}]}
		if (channel, ts) in self.pages:
			return self.pages[(channel, ts)][cursor or ""]
		messages = [{"ts": ts, "user": "UKIRK", "text": f"root {channel}"},
		            {"ts": "1765200001.000000", "user": "UNED", "text": "on dev"}]
		if (channel, ts) in self.bot_threads:
			messages.append({"ts": "1765200002.000000", "user": "UBOT", "text": "I posted here"})
		return {"messages": messages}

	def conversations_history(self, channel, limit):
		self.reads.append(("history", channel, None))
		return {"messages": [{"ts": "1.0", "user": "UKIRK", "text": "hello"}]}


def read_namespace(slack):
	ns = load(READ_FUNCTIONS, slack_client=slack, _get_user_name=lambda user: f"name-{user}",
	          parse_slack_permalink=parse_slack_permalink, slack_permalinks=slack_permalinks,
	          newest_within=newest_within, QUICK_LINKED_THREAD_BYTES=safety.QUICK_LINKED_THREAD_BYTES,
	          SlackClientError=FakeSlackClientError, sys=sys, BOT_USER_ID="UBOT", _slack_identity_cache={},
	          SLACK_THREAD_SCAN_LIMIT=2000, SLACK_READ_CACHE_MAX=2000, os=os)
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

	def test_a_conversation_that_claims_both_dm_and_group_dm_is_refused(self):
		ok, reason = self.allowed("G0CONTRA1")
		self.assertFalse(ok)
		self.assertIn("group DM", reason)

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


class ThreadParticipationTest(unittest.TestCase):
	"""A thread this agent was in is readable wherever it is, as long as Slack shows it to the bot."""

	THREAD = "1765200000.123456"

	def setUp(self):
		self.slack = FakeSlack()
		self.ns = read_namespace(self.slack)

	def allowed(self, channel, thread=THREAD):
		return self.ns["slack_read_allowed"](channel, thread)

	def test_local_state_never_counts_only_slack_does(self):
		self.assertNotIn("_thread_workspace_exists", BOT.read_text(encoding="utf-8"))
		ok, reason = self.allowed("C0PRIVATE")
		self.assertFalse(ok)
		self.assertIn("was not in that thread", reason)

	def test_a_post_by_this_bots_bot_id_counts(self):
		self.slack.pages[("C0PRIVATE", self.THREAD)] = {
			"": {"messages": [{"ts": "1.0", "user": "UKIRK"}, {"ts": "2.0", "bot_id": "BBOT"}]}}
		self.assertTrue(self.allowed("C0PRIVATE")[0])
		self.slack.pages[("G0GROUPDM", self.THREAD)] = {
			"": {"messages": [{"ts": "1.0", "bot_id": "BOTHER"}]}}
		self.assertFalse(self.allowed("G0GROUPDM")[0], "another bot's post does not count")

	def test_a_negative_answer_is_cached_too(self):
		self.allowed("C0PRIVATE")
		self.allowed("C0PRIVATE")
		self.assertEqual(1, len(self.slack.reads))

	def test_thread_answers_are_dropped_when_the_cache_is_full(self):
		self.ns["SLACK_READ_CACHE_MAX"] = 3
		cache = self.ns["_slack_read_cache"]
		cache.update({"thread:C:1": (time.monotonic(), {}), "thread:C:2": (time.monotonic(), {}),
		              "C0KEEP": (time.monotonic(), {})})
		self.ns["_slack_read_cache_put"]("thread:C:3", (time.monotonic(), {}))
		self.assertEqual({"C0KEEP", "thread:C:3"}, set(cache))

	def test_a_thread_this_bot_posted_in_is_readable(self):
		for channel in ("C0PRIVATE", "G0GROUPDM"):
			with self.subTest(channel):
				self.slack.bot_threads.add((channel, self.THREAD))
				self.assertEqual((True, "a thread this agent was in"), self.allowed(channel))

	def test_a_thread_this_agent_was_never_in_is_refused(self):
		for channel, kind in (("C0PRIVATE", "private"), ("G0GROUPDM", "group DM")):
			with self.subTest(channel):
				ok, reason = self.allowed(channel)
				self.assertFalse(ok)
				self.assertIn(kind, reason)
				self.assertIn("was not in that thread", reason)

	def test_whole_channel_reads_keep_the_old_rule(self):
		self.slack.bot_threads.add(("C0PRIVATE", self.THREAD))
		self.slack.bot_threads.add(("G0GROUPDM", self.THREAD))
		for channel in ("C0PRIVATE", "G0GROUPDM"):
			with self.subTest(channel):
				self.assertFalse(self.ns["slack_read_allowed"](channel)[0])
		with self.assertRaises(self.ns["SlackReadRefused"]):
			self.ns["fetch_channel_history"]("C0PRIVATE")

	def test_a_slack_failure_refuses(self):
		self.slack.refused["C0PRIVATE"] = "not_in_channel"
		ok, reason = self.allowed("C0PRIVATE")
		self.assertFalse(ok)
		self.assertIn("not_in_channel", reason)
		self.assertFalse(self.allowed("C0MISSING")[0], "a conversation Slack cannot describe is refused")

	def test_a_bot_post_past_the_first_page_counts(self):
		self.slack.pages[("C0PRIVATE", self.THREAD)] = {
			"": {"messages": [{"ts": "1.0", "user": "UKIRK"}], "has_more": True,
			     "response_metadata": {"next_cursor": "next"}},
			"next": {"messages": [{"ts": "2.0", "user": "UBOT"}], "has_more": False},
		}
		self.assertTrue(self.allowed("C0PRIVATE")[0])

	def test_the_scan_stops_at_its_cap(self):
		self.ns["SLACK_THREAD_SCAN_LIMIT"] = 1
		self.slack.pages[("C0PRIVATE", self.THREAD)] = {
			"": {"messages": [{"ts": "1.0", "user": "UKIRK"}], "has_more": True,
			     "response_metadata": {"next_cursor": "next"}},
			"next": {"messages": [{"ts": "2.0", "user": "UBOT"}], "has_more": False},
		}
		self.assertFalse(self.allowed("C0PRIVATE")[0])

	def test_a_positive_answer_is_cached(self):
		self.slack.bot_threads.add(("C0PRIVATE", self.THREAD))
		self.allowed("C0PRIVATE")
		self.allowed("C0PRIVATE")
		self.assertEqual(1, len(self.slack.reads))

	def test_history_of_a_private_thread_it_was_in(self):
		self.slack.bot_threads.add(("C0PRIVATE", self.THREAD))
		text = self.ns["fetch_channel_history"]("C0PRIVATE", thread_ts=self.THREAD)
		self.assertIn("on dev", text)

	def test_without_bot_user_id_the_bot_is_resolved_once(self):
		self.ns["BOT_USER_ID"] = ""
		self.slack.bot_threads.add(("C0PRIVATE", self.THREAD))
		self.assertTrue(self.allowed("C0PRIVATE")[0])
		self.assertTrue(self.allowed("G0GROUPDM")[0] is False)
		self.assertEqual(1, self.slack.auth_calls)

	def test_a_bot_that_cannot_identify_itself_finds_no_posts(self):
		self.ns["BOT_USER_ID"] = ""
		self.slack.auth_test = mock.MagicMock(side_effect=RuntimeError("down"))
		self.slack.bot_threads.add(("C0PRIVATE", self.THREAD))
		self.assertFalse(self.allowed("C0PRIVATE")[0])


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
		self.assertNotIn("history", [kind for kind, _, _ in self.slack.reads])

	def test_a_link_into_a_private_thread_it_was_in_is_read(self):
		self.slack.bot_threads.add(("C0PRIVATE", "1765200000.123456"))
		text = self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0PRIVATE/p1765200000123456")
		self.assertIn("I posted here", text)

	def test_a_reply_link_into_a_private_thread_gates_on_its_root(self):
		self.slack.bot_threads.add(("C0PRIVATE", "1765200000.123456"))
		text = self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0PRIVATE/p1765200000999999")
		self.assertIn("on dev", text)
		self.assertEqual(("replies", "C0PRIVATE", "1765200000.123456"), self.slack.reads[-1])

	def test_a_link_into_a_private_thread_it_was_never_in_is_refused(self):
		with self.assertRaisesRegex(self.ns["SlackReadRefused"], "was not in that thread"):
			self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0PRIVATE/p1765200000123456")

	def test_a_root_lookup_slack_refuses_is_a_refusal(self):
		self.slack.refused["C0PRIVATE"] = "not_in_channel"
		with self.assertRaisesRegex(self.ns["SlackReadRefused"], "not_in_channel"):
			self.ns["read_slack_link"]("https://cargochief.slack.com/archives/C0PRIVATE/p1765200000123456")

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

	def linked(self, text, channel="C0PUBLIC1"):
		return self.ns["_quick_linked_threads"](text, channel, threading.Event())

	def test_a_permitted_thread_is_read_and_a_refused_one_is_listed_with_its_reason(self):
		found = self.linked(f"is <{LINK}> done? and https://cargochief.slack.com/archives/C0PRIVATE/p1765200000000001")
		self.assertEqual(2, len(found))
		self.assertIn("on dev", found[0]["messages"])
		self.assertFalse(found[0]["older_messages_cut"])
		self.assertEqual("1765200000.123456", found[0]["thread_ts"])
		self.assertIn("private", found[1]["not_read"])
		self.assertIn("was not in that thread", found[1]["not_read"])
		self.assertNotIn("messages", found[1])

	def test_a_private_thread_this_agent_was_in_is_read(self):
		self.slack.bot_threads.add(("C0PRIVATE", "1765200000.000001"))
		found = self.linked("https://cargochief.slack.com/archives/C0PRIVATE/p1765200000000001")
		self.assertIn("I posted here", found[0]["messages"])

	def test_a_dm_link_is_read_from_another_room(self):
		found = self.linked("https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000001")
		self.assertIn("on dev", found[0]["messages"])
		found = self.linked("https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000001", channel="D0LISADM1")
		self.assertIn("messages", found[0])

	def test_nothing_is_read_into_a_room_shared_outside_the_workspace(self):
		for room in ("C0SHARED1", "C0ORGSHRD"):
			with self.subTest(room):
				found = self.linked(f"{LINK} https://cargochief.slack.com/archives/C0PRIVATE/p1765200000000001", room)
				self.assertEqual(["this room is shared outside the workspace"] * 2, [f["not_read"] for f in found])
		self.assertEqual([], self.slack.reads)

	def test_nothing_is_read_into_a_room_slack_cannot_describe(self):
		found = self.linked(LINK, channel="C0MISSING")
		self.assertEqual("could not check this room", found[0]["not_read"])
		self.assertEqual([], self.slack.reads)

	def test_a_message_without_links_checks_nothing(self):
		self.assertEqual([], self.linked("no links here", channel="C0MISSING"))
		self.assertEqual([], self.slack.info_calls)

	def test_a_linked_thread_keeps_its_newest_messages_within_the_cap(self):
		self.ns["QUICK_LINKED_THREAD_BYTES"] = 60
		found = self.linked(LINK)
		self.assertTrue(found[0]["older_messages_cut"])
		self.assertEqual("[1765200001.000000] name-UNED (UNED): on dev", found[0]["messages"])

	def test_the_context_carries_linked_threads_as_data(self):
		payload = json.loads(quick_context({}, {}, linked_threads=self.linked(LINK)).split("\n", 1)[1])
		self.assertIn("on dev", payload["linked_slack_threads"][0]["messages"])
		self.assertNotIn("linked_slack_threads", json.loads(quick_context({}, {}).split("\n", 1)[1]))

	def test_newest_within_starts_at_a_message_header(self):
		self.assertEqual(("a\nb", False), newest_within("a\nb", 10))
		text = "[1.1] a: one\n[2.2] b: two\nwrapped line\n[3.3] c: three"
		self.assertEqual(("[3.3] c: three", True), newest_within(text, len("wrapped line\n[3.3] c: three")))
		self.assertEqual(("[2.2] b: two\nwrapped line\n[3.3] c: three", True),
		                 newest_within(text, len("[2.2] b: two\nwrapped line\n[3.3] c: three")))

	def test_newest_within_without_a_header_returns_the_tail(self):
		self.assertEqual(("bb\nccc", True), newest_within("aaaa\nbbbb\nccc", 6))

	def test_newest_within_never_splits_a_character(self):
		tail, cut = newest_within("[1.1] a: " + "\u00e9" * 10, 5)
		self.assertTrue(cut)
		self.assertEqual("\u00e9\u00e9", tail)
		self.assertLessEqual(len(tail.encode("utf-8")), 5)


class ReadCliTest(unittest.TestCase):
	def setUp(self):
		self.slack = FakeSlack()
		self.ns = read_namespace(self.slack)

	def run_read(self, **kwargs):
		args = {"history": None, "read_link": None, "thread": None, "limit": 50}
		args.update(kwargs)
		out, err = io.StringIO(), io.StringIO()
		with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
			try:
				self.ns["_print_slack_read"](**args)
				code = 0
			except SystemExit as exc:
				code = exc.code
		return code, out.getvalue(), err.getvalue()

	def test_a_slack_api_error_is_one_line_with_its_code(self):
		def fail(**kwargs):
			raise FakeSlackApiError("ratelimited")

		self.slack.conversations_history = fail
		code, out, err = self.run_read(history="C0PUBLIC1")
		self.assertEqual((1, "", "error: ratelimited\n"), (code, out, err))

	def test_another_client_failure_names_its_class(self):
		def fail(**kwargs):
			raise TimeoutError("socket timed out")

		self.slack.conversations_replies = fail
		code, _, err = self.run_read(read_link=LINK)
		self.assertEqual((1, "error: TimeoutError\n"), (code, err))

	def test_a_refusal_and_a_success(self):
		self.assertEqual("refused: this agent is not a member of that public channel",
		                 self.run_read(history="C0OUTSIDE")[0])
		code, out, _ = self.run_read(history="C0PUBLIC1")
		self.assertEqual(0, code)
		self.assertIn("hello", out)

	def test_a_shared_or_unknown_room_reads_only_itself(self):
		for room, word in (("C0SHARED1", "shared outside"), ("C0MISSING", "could not check")):
			with self.subTest(room), mock.patch.dict(os.environ, {"CLAUDE_CHANNEL_ID": room}):
				code, out, _ = self.run_read(history="C0PUBLIC1")
				self.assertIn(word, code)
				self.assertEqual("", out)
				code, _, _ = self.run_read(read_link=LINK)
				self.assertIn(word, code)
		with mock.patch.dict(os.environ, {"CLAUDE_CHANNEL_ID": "C0SHARED1"}):
			self.assertEqual(0, self.run_read(history="C0SHARED1")[0], "its own room is still readable")
		with mock.patch.dict(os.environ, {"CLAUDE_CHANNEL_ID": "C0PUBLIC1"}):
			self.assertEqual(0, self.run_read(read_link=LINK)[0])

	def test_my_threads_refuses_in_a_shared_room(self):
		source = BOT.read_text(encoding="utf-8")
		self.assertIn("    if args.my_threads is not None:\n        blocked = _cli_room_refusal()\n        if blocked:\n"
		              "            raise SystemExit(f\"refused: {blocked}\")", source)

	def test_history_and_read_link_are_exclusive_and_read_link_takes_no_thread(self):
		source = BOT.read_text(encoding="utf-8")
		self.assertIn('read_mode = parser.add_mutually_exclusive_group()', source)
		self.assertIn('read_mode.add_argument(\n        "--history"', source)
		self.assertIn('read_mode.add_argument(\n        "--read-link"', source)
		self.assertIn("if args.read_link and args.thread:\n        parser.error(", source)


class FakeReporter:
	def __init__(self, step):
		self.step, self.active = step, True


class FakeWorkspace:
	def __init__(self, opening):
		self.state_file = mock.MagicMock(**{"read_text.return_value": json.dumps({"opening": opening} if opening else {})})


class FakeLive:
	def __init__(self, channel, busy=False, review=False, step="", idle=0, opening=None):
		self.channel, self.review = channel, review
		self.workspace = FakeWorkspace(opening)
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
			"2.0": FakeLive("D0KIRKDM1", busy=True, step="secret DM step", idle=600, opening="Lori at Buchanan"),
			"3.0": FakeLive("C0PUBLIC1", review=True),
			"4.0": FakeLive("C0PRIVATE", busy=True, step="private step"),
			"5.0": FakeLive("C0MISSING", step="unknown room step"),
			"6.0": FakeLive("G0GROUPDM"),
		}
		self.links, self.tickets = [], {"1.0": {"CN-7"}, "2.0": {"CN-8"}}
		self.slack = FakeSlack()
		self.ns = load(SESSION_FUNCTIONS + ("_slack_conversation", "_slack_read_cache_put"), _live_sessions=self.live,
		               json=json, SLACK_READ_CACHE_MAX=2000,
		               MY_THREADS_OPENING_CHARS=safety.MY_THREADS_OPENING_CHARS,
		               _live_sessions_lock=threading.Lock(), _quick_session_meta={},
		               _quick_session_meta_lock=threading.Lock(), QUICK_SESSION_META_SECONDS=600.0,
		               slack_client=self.slack,
		               _thread_link=lambda channel, ts, fallback: self.links.append(ts) or f"https://x.slack.com/{channel}/{ts}",
		               _thread_ticket_keys=lambda channel, ts: frozenset(self.tickets.get(ts, ())))

	def sessions(self, channel="C0PUBLIC1", thread="1.0", cancelled=None):
		return self.ns["_quick_live_sessions"](channel, thread, cancelled)

	def test_a_public_session_carries_its_link_state_tickets_and_progress(self):
		listed = self.sessions()
		self.assertEqual(5, len(listed), "a review session is not work")
		here = listed[0]
		self.assertEqual(("https://x.slack.com/C0PUBLIC1/1.0", "C0PUBLIC1", True, "working", ["CN-7"],
		                  "running the test suite", "channel"),
		                 (here["thread_link"], here["channel"], here["this_thread"], here["state"], here["tickets"],
		                  here["progress"], here["room"]))
		self.assertGreaterEqual(here["seconds_since_activity"], 30)

	def test_dm_and_private_sessions_elsewhere_carry_their_link_and_opening(self):
		listed = self.sessions()[1:]
		self.assertEqual(["dm", "private", "unknown", "group-dm"], [entry["room"] for entry in listed])
		dm = listed[0]
		self.assertEqual(("https://x.slack.com/D0KIRKDM1/2.0", "working", ["CN-8"], "Lori at Buchanan", "secret DM step"),
		                 (dm["thread_link"], dm["state"], dm["tickets"], dm["opening"], dm["progress"]))
		self.assertGreaterEqual(dm["seconds_since_activity"], 600)
		for entry in listed:
			with self.subTest(entry["room"]):
				self.assertFalse(entry["this_thread"])
				self.assertTrue(entry["thread_link"])
		self.assertIsNone(listed[1]["opening"], "a session whose workspace has no opening lists none")

	def test_a_dm_session_keeps_every_field_inside_its_own_dm(self):
		dm = next(entry for entry in self.sessions("D0KIRKDM1", "9.0") if entry["room"] == "dm")
		self.assertEqual(("https://x.slack.com/D0KIRKDM1/2.0", "secret DM step", False),
		                 (dm["thread_link"], dm["progress"], dm["this_thread"]))

	def test_nothing_is_listed_into_a_shared_or_unknown_room(self):
		for room in ("C0SHARED1", "C0ORGSHRD", "C0MISSING"):
			with self.subTest(room):
				self.assertEqual([], self.sessions(room, "9.0"))

	def test_meta_is_cached_but_expires(self):
		self.tickets = {}
		self.sessions()
		self.sessions()
		self.assertEqual(["1.0", "2.0", "4.0", "5.0", "6.0"], sorted(self.links), "one permalink lookup per thread")
		self.tickets = {"1.0": {"CN-7"}}
		self.assertEqual([], self.sessions()[0]["tickets"], "still cached")
		meta = self.ns["_quick_session_meta"]
		for key, value in list(meta.items()):
			meta[key] = (value[0] - 601.0,) + value[1:]
		self.assertEqual(["CN-7"], self.sessions()[0]["tickets"], "an expired entry is looked up again")

	def test_the_cache_stays_bounded(self):
		meta = self.ns["_quick_session_meta"]
		meta.update({("C", str(i)): (time.monotonic(), "L", []) for i in range(500)})
		self.sessions()
		self.assertLessEqual(len(meta), 500)

	def test_a_cancelled_turn_stops_listing(self):
		cancelled = threading.Event()
		cancelled.set()
		self.assertEqual([], self.sessions(cancelled=cancelled))
		self.assertEqual([], self.links)

	def test_the_context_carries_them(self):
		payload = json.loads(quick_context({}, {}, live_sessions=[{"thread_link": "L"}]).split("\n", 1)[1])
		self.assertEqual([{"thread_link": "L"}], payload["your_live_sessions"])


class MyThreadsTest(unittest.TestCase):
	"""--my-threads, the quick lane's your_recent_threads and the startup backfill, over real thread workspaces."""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.root = Path(self.tmp.name) / "a"
		self.other = Path(self.tmp.name) / "b"
		self.slack = FakeSlack()
		self.links, self.sleeps = [], []
		self.ns = load(THREAD_FUNCTIONS + ("_slack_conversation", "_slack_identity", "_room_kind", "_is_own_post",
		                                   "_own_bot_user_id", "_slack_read_cache_put"),
		               slack_client=self.slack, os=os, re=__import__("re"), BOT_USER_ID="UBOT",
		               _slack_identity_cache={}, SLACK_READ_CACHE_MAX=2000,
		               configured_roots=lambda config: [self.root, self.other], _load_model_config=lambda: {},
		               agent_thread_records=safety.agent_thread_records, thread_entry=safety.thread_entry,
		               thread_matches=safety.thread_matches, format_my_threads=safety.format_my_threads,
		               record_thread_facts=safety.record_thread_facts, mark_thread_answered=safety.mark_thread_answered,
		               thread_opening_text=safety.thread_opening_text, dataclass_replace=__import__("dataclasses").replace,
		               QUICK_RECENT_THREADS=25, QUICK_RECENT_BUDGET=2.0, QUICK_RECENT_BACKFILLS=3,
		               MY_THREADS_BACKFILLS=60, MY_THREADS_BACKFILL_PACE=0, _user_name_cache={},
		               _get_user_name=lambda user: f"name-{user}", _answered_threads=set(),
		               _shutting_down=threading.Event(), OPENING_BACKFILL_INTERVAL=0,
		               _thread_link=lambda channel, ts, fallback: self.links.append(ts) or f"https://link/{channel}/{ts}")
		self.ns["time"] = mock.MagicMock(wraps=time, sleep=lambda seconds: self.sleeps.append(seconds))
		self.ns["agent_thread_roots"] = self._agent_thread_roots

	def _agent_thread_roots(self, config, extra_roots=()):
		"""The real shared helper, over whatever configured_roots this test installs."""
		with mock.patch.object(safety, "configured_roots", lambda value: self.ns["configured_roots"](value)):
			return safety.agent_thread_roots(config, extra_roots)

	def thread(self, channel, ts, now, opening=None, answered=True, root=None):
		workspace = safety.prepare_thread_workspace(root or self.root, channel=channel, thread=ts, now=now,
		                                            opening=opening)
		if answered:
			safety.mark_thread_answered(root or self.root, channel=channel, thread=ts, now=now)
			self.slack.bot_threads.add((channel, ts))
		return workspace

	def state(self, workspace):
		return json.loads(workspace.state_file.read_text())

	def my_threads(self, query="", limit=50):
		with mock.patch.dict(os.environ, {}, clear=True):
			return self.ns["_my_threads_text"](query, limit)

	def test_threads_are_listed_newest_first_with_room_tickets_and_opening(self):
		self.thread("D0KIRKDM1", "1765200000.000001", 100.0, "<@UBOT> Lori at Buchanan asked about CN-9891")
		self.thread("C0PRIVATE", "1765200000.000002", 200.0, "deploy check", root=self.other)
		lines = self.my_threads().splitlines()
		self.assertIn("2 threads you were in", lines[0])
		self.assertIn("private", lines[1])
		self.assertIn("deploy check", lines[1])
		self.assertIn("dm name-UKIRK | https://cargochief.slack.com/archives/D0KIRKDM1/p1765200000000001 | CN-9891 | "
		              "Lori at Buchanan", lines[2])
		self.assertTrue(lines[2].startswith("- 1970-01-01T00:01Z | "))
		self.assertEqual([], self.links, "links are built from the workspace url, not looked up per thread")

	def test_a_permalink_is_looked_up_only_without_the_workspace_url(self):
		self.thread("C0PUBLIC1", "1765200000.000001", 100.0, "x")
		self.slack.auth_test = mock.MagicMock(side_effect=RuntimeError("down"))
		self.assertIn("https://link/C0PUBLIC1/1765200000.000001", self.my_threads())

	def test_unanswered_threads_are_not_listed(self):
		self.thread("C0PUBLIC1", "1765200000.000001", 100.0, "someone else's chat", answered=False)
		self.assertIn("0 threads", self.my_threads())

	def test_a_filter_matches_the_whole_stored_opening_or_ticket(self):
		self.thread("D0KIRKDM1", "1765200000.000001", 100.0, "x" * 250 + " Lori at Buchanan CN-9891")
		self.thread("C0PUBLIC1", "1765200000.000002", 200.0, "deploy check")
		for query in ("lori at", "cn-9891"):
			with self.subTest(query):
				text = self.my_threads(query)
				self.assertIn("1 thread you were in", text)
				self.assertNotIn("deploy check", text)

	def test_a_missing_opening_is_fetched_once_and_stored(self):
		record = self.thread("C0PUBLIC1", "1765200000.000003", 100.0)
		self.assertIn("root C0PUBLIC1", self.my_threads("root C0PUBLIC1"))
		self.assertEqual("root C0PUBLIC1", self.state(record)["opening"])
		reads = len(self.slack.reads)
		self.my_threads()
		self.assertEqual(reads, len(self.slack.reads), "a stored opening is not fetched again")

	def test_an_opening_is_never_taken_from_a_thread_the_bot_did_not_post_in(self):
		forged = self.thread("C0PRIVATE", "1765200000.000005", 100.0)
		self.slack.bot_threads.discard(("C0PRIVATE", "1765200000.000005"))
		self.assertNotIn("root C0PRIVATE", self.my_threads())
		self.assertNotIn("opening", self.state(forged))
		self.assertIsNone(self.state(forged)["answered_at"], "an answered mark Slack does not back is cleared")
		reads = len(self.slack.reads)
		self.my_threads("anything")
		self.backfill()
		self.assertEqual(reads, len(self.slack.reads), "a cleared thread is not read again")

	def test_a_failed_fetch_is_listed_and_reported(self):
		self.thread("C0PRIVATE", "1765200000.000004", 100.0)
		self.slack.refused["C0PRIVATE"] = "ratelimited"
		self.assertIn("(opening message unavailable)", self.my_threads())
		text = self.my_threads("anything")
		self.assertIn("1 thread still has no stored opening and was matched on tickets/channel only; run again "
		              "shortly.", text)

	def test_backfills_are_capped_and_paced(self):
		self.ns["MY_THREADS_BACKFILLS"] = 2
		self.ns["MY_THREADS_BACKFILL_PACE"] = 0.2
		for i in range(4):
			self.thread("C0PUBLIC1", f"1765200000.00001{i}", float(i + 1))
		text = self.my_threads("nothing matches")
		self.assertEqual(2, len(self.slack.reads))
		self.assertEqual([0.2], self.sleeps)
		self.assertIn("2 threads still have no stored opening", text)

	def test_without_a_query_only_the_limit_is_fetched(self):
		for i in range(3):
			self.thread("C0PUBLIC1", f"1765200000.00001{i}", float(i + 1))
		text = self.my_threads(None, 1)
		self.assertEqual(1, len(self.slack.reads))
		self.assertEqual(2, len(text.splitlines()))
		self.assertIn("3 threads you were in (showing 1)", text)

	def test_the_env_root_is_searched_too_and_counted_once(self):
		self.ns["configured_roots"] = lambda config: [self.root]
		with mock.patch.dict(os.environ, {"CARGO_CHIEF_ROOT": str(self.root)}, clear=True):
			self.assertEqual(1, len(self.ns["_agent_thread_roots"]()))
		with mock.patch.dict(os.environ, {"CARGO_CHIEF_ROOT": str(self.other)}, clear=True):
			self.assertEqual(2, len(self.ns["_agent_thread_roots"]()))

	def recent(self, channel="C0PUBLIC1", thread="1765200000.000002"):
		with mock.patch.dict(os.environ, {}, clear=True):
			return self.ns["_quick_recent_threads"](channel, thread)

	def test_recent_threads_span_every_root_newest_first(self):
		self.thread("D0KIRKDM1", "1765200000.000001", 100.0, "Lori at Buchanan", root=self.other)
		self.thread("C0PUBLIC1", "1765200000.000002", 200.0, "here")
		self.thread("C0PUBLIC1", "1765200000.000003", 300.0, "skipped", answered=False)
		listed = self.recent()
		self.assertEqual(["here", "Lori at Buchanan"], [entry["opening"] for entry in listed])
		self.assertEqual(("https://cargochief.slack.com/archives/C0PUBLIC1/p1765200000000002", True),
		                 (listed[0]["thread_link"], listed[0]["this_thread"]))
		self.assertEqual(("dm", "name-UKIRK", False), (listed[1]["room"], listed[1]["channel_name"], listed[1]["this_thread"]))
		self.assertEqual([], self.links)

	def test_recent_threads_backfill_at_most_three_openings(self):
		for i in range(5):
			self.thread("C0PUBLIC1", f"1765200000.00002{i}", float(i + 1))
		listed = self.recent()
		self.assertEqual(3, len(self.slack.reads))
		self.assertEqual(3, sum(1 for entry in listed if entry["opening"]))

	def test_past_the_budget_only_cached_room_info_is_used(self):
		self.thread("C0PRIVATE", "1765200000.000001", 100.0, "x")
		self.ns["QUICK_RECENT_BUDGET"] = -1
		self.recent()
		self.assertEqual(["C0PUBLIC1"], self.slack.info_calls, "only the destination room is looked up")
		self.assertEqual("unknown", self.recent()[0]["room"])

	def test_recent_threads_are_withheld_from_a_shared_or_unknown_room(self):
		self.thread("D0KIRKDM1", "1765200000.000001", 100.0, "Lori at Buchanan")
		for room in ("C0SHARED1", "C0ORGSHRD", "C0MISSING"):
			with self.subTest(room):
				self.assertIsNone(self.recent(room, "9.0"))

	def test_recent_threads_are_capped(self):
		self.ns["QUICK_RECENT_THREADS"] = 2
		for i in range(3):
			self.thread("C0PUBLIC1", f"1765200000.00002{i}", float(i + 1), "x")
		self.assertEqual(2, len(self.recent()))

	def backfill(self):
		with mock.patch.dict(os.environ, {}, clear=True):
			self.ns["_backfill_thread_openings"]()

	def test_startup_backfill_fills_missing_openings_and_keeps_set_ones(self):
		missing = self.thread("C0PUBLIC1", "1765200000.000031", 1.0)
		kept = self.thread("C0PRIVATE", "1765200000.000032", 2.0, "already here", root=self.other)
		self.backfill()
		self.assertEqual("root C0PUBLIC1", self.state(missing)["opening"])
		self.assertEqual("already here", self.state(kept)["opening"])
		self.assertEqual([("replies", "C0PUBLIC1", "1765200000.000031")], self.slack.reads, "every root is covered")

	def test_startup_backfill_decides_legacy_threads_from_slack(self):
		posted = self.thread("C0PRIVATE", "1765200000.000041", 1.0, answered=False)
		quiet = self.thread("C0PUBLIC1", "1765200000.000042", 2.0, answered=False)
		self.slack.bot_threads.add(("C0PRIVATE", "1765200000.000041"))
		self.backfill()
		self.assertTrue(self.state(posted)["answered_at"])
		self.assertEqual("root C0PRIVATE", self.state(posted)["opening"])
		self.assertIsNone(self.state(quiet)["answered_at"], "checked and not answered")
		reads = len(self.slack.reads)
		self.backfill()
		self.assertEqual(reads, len(self.slack.reads), "a checked thread is not read again")
		self.assertIn("1 thread you were in", self.my_threads())

	def test_startup_backfill_survives_a_slack_failure(self):
		failed = self.thread("C0PRIVATE", "1765200000.000033", 2.0)
		filled = self.thread("C0PUBLIC1", "1765200000.000034", 1.0)
		self.slack.refused["C0PRIVATE"] = "not_in_channel"
		self.backfill()
		self.assertNotIn("opening", self.state(failed))
		self.assertEqual("root C0PUBLIC1", self.state(filled)["opening"])

	def test_startup_backfill_never_raises_and_stops_on_shutdown(self):
		self.thread("C0PUBLIC1", "1765200000.000035", 1.0)
		self.ns["configured_roots"] = mock.MagicMock(side_effect=RuntimeError("bad config"))
		self.backfill()
		self.ns["configured_roots"] = lambda config: [self.root]
		self.ns["_shutting_down"].set()
		self.backfill()
		self.assertEqual([], self.slack.reads)

	def test_the_server_starts_the_backfill(self):
		main = BOT.read_text(encoding="utf-8")
		self.assertIn("threading.Thread(target=_backfill_thread_openings, daemon=True).start()", main)

	def test_a_posted_answer_marks_the_thread_once(self):
		workspace = self.thread("C0PUBLIC1", "1765200000.000051", 1.0, "x", answered=False)
		with mock.patch.dict(os.environ, {}, clear=True):
			self.ns["_note_answered"]("C0PUBLIC1", "1765200000.000051")
			first = self.state(workspace)["answered_at"]
			self.ns["_note_answered"]("C0PUBLIC1", "1765200000.000051")
			self.ns["_note_answered"]("C0PUBLIC1", "9.9")
		self.assertTrue(first)
		self.assertEqual(first, self.state(workspace)["answered_at"])
		self.assertEqual({("C0PUBLIC1", "1765200000.000051")}, self.ns["_answered_threads"])

	def test_a_failed_answer_mark_never_raises(self):
		self.ns["mark_thread_answered"] = mock.MagicMock(side_effect=RuntimeError("disk"))
		with mock.patch.dict(os.environ, {}, clear=True):
			self.ns["_note_answered"]("C0PUBLIC1", "1.0")

	def test_the_context_carries_recent_threads(self):
		payload = json.loads(quick_context({}, {}, recent_threads=[{"opening": "Lori"}]).split("\n", 1)[1])
		self.assertEqual([{"opening": "Lori"}], payload["your_recent_threads"])
		self.assertNotIn("your_recent_threads", json.loads(quick_context({}, {}).split("\n", 1)[1]))


class CreationOpeningTest(unittest.TestCase):
	"""A new thread workspace records the thread's root message, never a reply's text."""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.root = Path(self.tmp.name)
		self.slack = FakeSlack()
		self.ns = load(("_creation_opening", "_record_handoff_thread"), slack_client=self.slack,
		               own_thread_workspace=safety.own_thread_workspace,
		               prepare_thread_workspace=safety.prepare_thread_workspace,
		               mark_thread_answered=safety.mark_thread_answered, SafetyError=safety.SafetyError)

	def opening(self, thread_ts, msg_ts, text="the message"):
		return self.ns["_creation_opening"](self.root, "C0PUBLIC1", thread_ts, msg_ts, text)

	def test_a_root_message_is_its_own_opening(self):
		self.assertEqual("the message", self.opening("1765200000.000001", "1765200000.000001"))
		self.assertEqual("the message", self.opening("", "1765200000.000001"))
		self.assertEqual([], self.slack.reads)

	def test_a_reply_into_a_new_thread_reads_the_root(self):
		self.assertEqual("root C0PUBLIC1", self.opening("1765200000.000001", "1765200000.000009"))
		self.assertEqual([("replies", "C0PUBLIC1", "1765200000.000001")], self.slack.reads)

	def test_a_reply_into_a_known_thread_reads_nothing(self):
		safety.prepare_thread_workspace(self.root, channel="C0PUBLIC1", thread="1765200000.000001")
		self.assertIsNone(self.opening("1765200000.000001", "1765200000.000009"))
		self.assertEqual([], self.slack.reads)

	def test_a_failed_root_read_leaves_it_for_the_backfill(self):
		self.slack.refused["C0PUBLIC1"] = "ratelimited"
		self.assertIsNone(self.opening("1765200000.000001", "1765200000.000009"))

	def test_the_harness_wires_it_in(self):
		tree = ast.parse(BOT.read_text(encoding="utf-8"))
		process = ast.unparse(next(n for n in tree.body if isinstance(n, ast.FunctionDef)
		                           and n.name == "process_message_async"))
		self.assertIn("_creation_opening(room_policy.root, channel, thread_ts, msg_ts, event.get('text', ''))", process)
		self.assertIn("lookups=not quick_prefix, opening=opening)", process)
		self.assertIn("post_response(channel, text_block, thread_ts=thread_ts)\n        texts_posted += 1\n        if not review:\n"
		              "            _note_answered(channel, thread_ts)", process, "a work turn's post marks the thread answered")
		quick = ast.unparse(next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_quick_turn"))
		self.assertIn("prepare_thread_workspace(root, channel=channel, thread=thread_ts, opening=opening)", quick)
		self.assertNotIn("opening=message", quick)

	def test_a_handoff_thread_gets_its_posted_opening_and_counts_as_answered(self):
		self.ns["_record_handoff_thread"](self.root, "C0PUBLIC1", "1765200000.000002", "Picking up CN-7 here")
		record = safety.agent_thread_records([self.root], answered_only=True)[0]
		self.assertEqual(("Picking up CN-7 here", ["CN-7"]), (record.opening, record.tickets))
		start = ast.unparse(next(n for n in ast.parse(BOT.read_text(encoding="utf-8")).body
		                         if isinstance(n, ast.FunctionDef) and n.name == "_start_handoff"))
		self.assertIn("_record_handoff_thread(source_workspace.root, target, new_ts, opening_text)", start)

	def test_a_failed_handoff_record_never_raises(self):
		self.ns["prepare_thread_workspace"] = mock.MagicMock(side_effect=OSError("disk"))
		self.ns["logger"] = mock.MagicMock()
		self.ns["_record_handoff_thread"](self.root, "C0PUBLIC1", "1.0", "x")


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

	def test_crlf_is_preserved_and_the_new_line_uses_it(self):
		self.task.write_bytes(b"# CN-1\r\n\r\n- **Ticket:** CN-1\r\nnotes\r\n")
		self.assertTrue(record_task_thread(self.bundle, LINK))
		self.assertEqual(f"# CN-1\r\n\r\n- **Thread:** {LINK}\r\n- **Ticket:** CN-1\r\nnotes\r\n".encode(),
		                 self.task.read_bytes())

	def test_a_thread_line_deep_in_the_file_is_updated_in_place(self):
		body = "# CN-1\n" + "".join(f"line {i}\n" for i in range(60))
		self.task.write_text(body + "- **Thread:** https://cargochief.slack.com/archives/C0OLD0001/p1765200000000009\n"
		                     "- **Thread:** second\n")
		self.assertTrue(record_task_thread(self.bundle, LINK))
		self.assertEqual(body + f"- **Thread:** {LINK}\n- **Thread:** second\n", self.task.read_text())

	def test_mode_is_kept_and_no_temp_is_left(self):
		self.task.write_text("x\n")
		self.task.chmod(0o640)
		self.assertTrue(record_task_thread(self.bundle, LINK))
		self.assertEqual(0o640, self.task.stat().st_mode & 0o777)
		self.assertEqual(["TASK.md"], os.listdir(self.bundle))

	def test_a_file_changed_during_the_rewrite_is_left_alone(self):
		self.task.write_text("x\n")
		real = tempfile.mkstemp

		def racing(**kwargs):
			result = real(**kwargs)
			self.task.write_text("someone else's edit\n")
			return result

		with mock.patch.object(safety.tempfile, "mkstemp", side_effect=racing):
			self.assertFalse(record_task_thread(self.bundle, LINK))
		self.assertEqual("someone else's edit\n", self.task.read_text())
		self.assertEqual(["TASK.md"], os.listdir(self.bundle))

	def test_a_task_swapped_for_a_symlink_during_the_rewrite_is_left_alone(self):
		self.task.write_text("x\n")
		target = Path(self.tmp.name) / "elsewhere.md"
		target.write_text("x\n")
		real = tempfile.mkstemp

		def swap(**kwargs):
			result = real(**kwargs)
			self.task.unlink()
			self.task.symlink_to(target)
			return result

		with mock.patch.object(safety.tempfile, "mkstemp", side_effect=swap):
			self.assertFalse(record_task_thread(self.bundle, LINK))
		self.assertTrue(self.task.is_symlink())
		self.assertEqual("x\n", target.read_text())

	def test_a_failed_write_removes_its_temp(self):
		self.task.write_text("x\n")
		with mock.patch.object(safety.os, "fchmod", side_effect=OSError("boom")):
			with self.assertRaises(OSError):
				record_task_thread(self.bundle, LINK)
		self.assertEqual(["TASK.md"], os.listdir(self.bundle))
		self.assertEqual("x\n", self.task.read_text())

	def test_an_oversize_or_non_regular_task_writes_nothing(self):
		self.task.write_text("x" * (safety.TASK_THREAD_MAX_BYTES + 1))
		self.assertFalse(record_task_thread(self.bundle, LINK))
		self.task.unlink()
		self.task.mkdir()
		self.assertFalse(record_task_thread(self.bundle, LINK))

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
		             "Shared-room status rule", "your_recent_threads", "any thread you were in",
		             "Never say you cannot see a thread you were in", "your 25 most recently active threads",
		             "never say it does not exist"):
			self.assertIn(text, QUICK_HARNESS_PROMPT)
		self.assertNotIn("your own DM with the person asking", QUICK_HARNESS_PROMPT)
		self.assertNotIn("two weeks", QUICK_HARNESS_PROMPT)

	def test_the_work_prompt_names_my_threads(self):
		self.assertIn("--my-threads", BOT.with_name("cargo_chief_safety.py").read_text(encoding="utf-8"))
		source = BOT.read_text(encoding="utf-8")
		self.assertIn('read_mode.add_argument(\n        "--my-threads"', source)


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
		names = READ_FUNCTIONS + SESSION_FUNCTIONS + BUNDLE_FUNCTIONS + THREAD_FUNCTIONS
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
