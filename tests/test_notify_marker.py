import ast
import logging
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))

from notify_marker import NOTIFY_MARKER, apply_notify_marker, ends_with_open_question


class ApplyNotifyMarkerTest(unittest.TestCase):
    def test_a_leading_marker_becomes_the_mention(self):
        self.assertEqual(("<@U1> Can I merge?", True), apply_notify_marker("[[notify]] Can I merge?", "U1"))

    def test_only_the_first_of_several_markers_mentions(self):
        text, found = apply_notify_marker("[[notify]] Done. [[notify]] Ready for review [[notify]]", "U1")
        self.assertTrue(found)
        self.assertEqual("<@U1> Done. Ready for review", text)

    def test_adjacent_markers_leave_one_mention(self):
        self.assertEqual(("<@U1> hi", True), apply_notify_marker("[[notify]][[notify]] hi", "U1"))

    def test_text_without_the_marker_is_unchanged(self):
        self.assertEqual(("no marker here?", False), apply_notify_marker("no marker here?", "U1"))

    def test_the_marker_is_case_sensitive(self):
        self.assertEqual(("[[Notify]] hi", False), apply_notify_marker("[[Notify]] hi", "U1"))

    def test_no_mention_id_removes_every_marker(self):
        for mention_id in (None, ""):
            with self.subTest(mention_id=mention_id):
                text, found = apply_notify_marker("[[notify]] Done. [[notify]] Over to you", mention_id)
                self.assertTrue(found)
                self.assertEqual("Done. Over to you", text)
                self.assertNotIn(NOTIFY_MARKER, text)
                self.assertNotIn("<@", text)

    def test_a_marker_mid_text_keeps_the_spacing(self):
        self.assertEqual(("❓ <@U1> Which branch?", True), apply_notify_marker("❓ [[notify]] Which branch?", "U1"))
        self.assertEqual(("Done. Ready", True), apply_notify_marker("Done. [[notify]] Ready", None))

    def test_a_marker_on_its_own_line_leaves_no_blank_space(self):
        self.assertEqual(("Summary\nnext line", True), apply_notify_marker("Summary\n[[notify]] next line", None))
        self.assertEqual(("Summary\n<@U1> next", True), apply_notify_marker("Summary\n[[notify]] next", "U1"))

    def test_a_marker_alone_is_empty_without_a_mention(self):
        self.assertEqual(("", True), apply_notify_marker(" [[notify]] ", None))


class EndsWithOpenQuestionTest(unittest.TestCase):
    def test_a_plain_question(self):
        self.assertTrue(ends_with_open_question("Should I merge it?"))
        self.assertTrue(ends_with_open_question("Should I merge it?  \n"))

    def test_trailing_emphasis_backticks_and_quotes(self):
        for text in ("*Merge it?*", "_Merge it?_", "Run `deploy?`", "**Merge?**  ", 'He asked "merge?"'):
            with self.subTest(text=text):
                self.assertTrue(ends_with_open_question(text))

    def test_a_statement_is_not_a_question(self):
        self.assertFalse(ends_with_open_question("Merged and deployed to dev."))
        self.assertFalse(ends_with_open_question(""))

    def test_an_earlier_question_then_a_statement(self):
        self.assertFalse(ends_with_open_question("Should I merge? I merged it anyway."))


def _load_notify_if_waiting(slack):
    bot = Path(__file__).parents[1] / "bot.py"
    tree = ast.parse(bot.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body
             if (isinstance(node, ast.FunctionDef) and node.name == "_notify_if_waiting")
             or (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "NOTIFY_WAITING_TEXT")]
    namespace = {"slack_client": slack, "logger": logging.getLogger("test-notify"),
                 "ends_with_open_question": ends_with_open_question}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(bot), "exec"), namespace)
    return namespace["_notify_if_waiting"]


class FakeSlack:
    def __init__(self):
        self.posts = []

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)


class NotifyIfWaitingTest(unittest.TestCase):
    def check(self, **kwargs):
        slack = FakeSlack()
        args = {"target": "U1", "marker_seen": False, "last_text": "Should I merge?", "stopped": False}
        args.update(kwargs)
        posted = _load_notify_if_waiting(slack)("C1", "1.0", **args)
        return posted, slack.posts

    def test_an_open_question_without_the_marker_mentions_once(self):
        posted, posts = self.check()
        self.assertTrue(posted)
        self.assertEqual([{"channel": "C1", "thread_ts": "1.0", "text": "<@U1> waiting on your answer above"}], posts)

    def test_nothing_when_marked_stopped_untargeted_silent_or_not_a_question(self):
        for kwargs in ({"marker_seen": True}, {"stopped": True}, {"target": None}, {"last_text": ""},
                       {"last_text": "Merged."}):
            with self.subTest(**kwargs):
                self.assertEqual((False, []), self.check(**kwargs))


if __name__ == "__main__":
    unittest.main()
