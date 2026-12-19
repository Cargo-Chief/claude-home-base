import ast
import logging
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))

from notify_marker import apply_notify_marker, ends_with_open_question, has_leading_marker, strip_leading_marker


class ApplyNotifyMarkerTest(unittest.TestCase):
    def test_a_leading_marker_becomes_the_mention(self):
        self.assertEqual(("<@U1> Can I merge?", True), apply_notify_marker("[[notify]] Can I merge?", "U1"))
        self.assertEqual(("  <@U1> Can I merge?", True), apply_notify_marker("  [[notify]] Can I merge?", "U1"))

    def test_only_the_leading_marker_counts_and_later_ones_are_quoted(self):
        text, found = apply_notify_marker("[[notify]] Done. The doc says [[notify]] pages you.", "U1")
        self.assertTrue(found)
        self.assertEqual("<@U1> Done. The doc says [[notify]] pages you.", text)
        self.assertEqual(("<@U1> hi `[[notify]]`", True), apply_notify_marker("[[notify]] hi `[[notify]]`", "U1"))

    def test_a_marker_mid_text_is_quoted_content_and_untouched(self):
        for text in ("Done. [[notify]] Ready", "Summary\n[[notify]] next line",
                     "Reviewer wrote: \"start with [[notify]] when blocked\"",
                     "Use `[[notify]]` to page the person.", "`[[notify]] Can I merge?`"):
            with self.subTest(text=text):
                self.assertEqual((text, False), apply_notify_marker(text, "U1"))
                self.assertFalse(has_leading_marker(text))
                self.assertEqual(text, strip_leading_marker(text))

    def test_text_without_the_marker_is_unchanged(self):
        self.assertEqual(("no marker here?", False), apply_notify_marker("no marker here?", "U1"))

    def test_the_marker_is_case_sensitive(self):
        self.assertEqual(("[[Notify]] hi", False), apply_notify_marker("[[Notify]] hi", "U1"))

    def test_no_mention_id_removes_only_the_leading_marker(self):
        for mention_id in (None, ""):
            with self.subTest(mention_id=mention_id):
                text, found = apply_notify_marker("[[notify]] Done. Quoted [[notify]] stays", mention_id)
                self.assertTrue(found)
                self.assertEqual("Done. Quoted [[notify]] stays", text)
                self.assertNotIn("<@", text)

    def test_question_marker_then_notify_marker(self):
        self.assertEqual(("❓ <@U1> Which branch?", True), apply_notify_marker("❓ [[notify]] Which branch?", "U1"))
        self.assertEqual(("❓<@U1> Which branch?", True), apply_notify_marker("❓[[notify]] Which branch?", "U1"))
        self.assertEqual(("❓ Which branch?", True), apply_notify_marker("❓ [[notify]] Which branch?", None))

    def test_notify_marker_then_message_marker(self):
        self.assertEqual(("<@U1> 💬 Done: merged.", True), apply_notify_marker("[[notify]] 💬 Done: merged.", "U1"))
        self.assertEqual("💬 Done: merged.", strip_leading_marker("[[notify]] 💬 Done: merged."))
        self.assertTrue(has_leading_marker("💬 [[notify]] Done"))

    def test_a_marker_alone_is_empty_without_a_mention(self):
        text, found = apply_notify_marker(" [[notify]] ", None)
        self.assertTrue(found)
        self.assertEqual("", text.strip())


class MarkerEdgeCaseTest(unittest.TestCase):
    def test_a_marker_only_block_is_dropped_even_with_a_target(self):
        self.assertEqual(("", True), apply_notify_marker("[[notify]]", "U1"))
        self.assertEqual(("", True), apply_notify_marker("  ❓ [[notify]] \n", "U1"))

    def test_repeated_leading_markers_leave_no_raw_marker(self):
        self.assertEqual(("<@U1> Done.", True), apply_notify_marker("[[notify]] [[notify]] Done.", "U1"))
        self.assertEqual(("Done.", True), apply_notify_marker("[[notify]][[notify]] Done.", None))

    def test_a_marker_after_an_emoji_with_a_variation_selector_counts(self):
        self.assertEqual(("❓\ufe0f <@U1> Merge now?", True),
                         apply_notify_marker("❓\ufe0f [[notify]] Merge now?", "U1"))

    def test_a_quoted_marker_after_text_is_kept(self):
        self.assertEqual(("<@U1> see `[[notify]]` docs", True),
                         apply_notify_marker("[[notify]] see `[[notify]]` docs", "U1"))


class EndsWithOpenQuestionTest(unittest.TestCase):
    def test_a_plain_question(self):
        self.assertTrue(ends_with_open_question("Should I merge it?"))
        self.assertTrue(ends_with_open_question("Should I merge it?  "))

    def test_trailing_emphasis_and_quotes(self):
        for text in ("*Merge it?*", "_Merge it?_", "**Merge?**  ", 'He asked "merge?"', "~Merge?~"):
            with self.subTest(text=text):
                self.assertTrue(ends_with_open_question(text))

    def test_a_question_closed_by_a_bracket(self):
        self.assertTrue(ends_with_open_question("Next I merge (or do you want to look first?)"))
        self.assertTrue(ends_with_open_question("Options [merge now?]"))

    def test_code_is_not_an_open_question(self):
        for text in ("Run `deploy?`", "Output:\n```\nare you sure?\n```", "Output:\n```\nare you sure?",
                     "```\nfoo?```"):
            with self.subTest(text=text):
                self.assertFalse(ends_with_open_question(text))

    def test_a_question_after_a_closed_fence(self):
        self.assertTrue(ends_with_open_question("```\nlog\n```\nShould I retry?"))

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
        args = {"target": "U1", "last_marked": False, "last_text": "Should I merge?", "stopped": False}
        args.update(kwargs)
        posted = _load_notify_if_waiting(slack)("C1", "1.0", **args)
        return posted, slack.posts

    def test_an_open_question_without_the_marker_mentions_once(self):
        posted, posts = self.check()
        self.assertTrue(posted)
        self.assertEqual([{"channel": "C1", "thread_ts": "1.0", "text": "<@U1> waiting on your answer above"}], posts)

    def test_nothing_when_the_last_block_was_marked_stopped_untargeted_silent_or_not_a_question(self):
        for kwargs in ({"last_marked": True}, {"last_text": "```\nok?\n```"}, {"stopped": True}, {"target": None}, {"last_text": ""},
                       {"last_text": "Merged."}):
            with self.subTest(**kwargs):
                self.assertEqual((False, []), self.check(**kwargs))


if __name__ == "__main__":
    unittest.main()
