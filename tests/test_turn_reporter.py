from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))

from turn_reporter import (
    NO_REPLY_NOTICE,
    PROGRESS_POST_INTERVAL,
    STATUS_FIRST_AFTER,
    STATUS_RETRY_AFTER,
    TurnReporter,
    format_elapsed,
    is_for_human,
    mentions_someone,
    plain,
    step_line,
    tick_all,
)


class FakeSlack:
    def __init__(self):
        self.posts = []
        self.notices = []
        self.status_posts = []
        self.updates = []

    def post(self, text):
        self.posts.append(text)

    def notice(self, text):
        self.notices.append(text)

    def post_status(self, text):
        self.status_posts.append(text)
        return "status-ts"

    def update_status(self, ts, text):
        self.updates.append((ts, text))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def reporter():
    slack, clock = FakeSlack(), Clock()
    turn = TurnReporter(
        slack.post, slack.notice, slack.post_status, slack.update_status, clock=clock
    )
    turn.begin()
    return turn, slack, clock


class TurnReporterTest(unittest.TestCase):
    def test_narration_updates_status_and_never_posts(self):
        turn, slack, clock = reporter()
        turn.text("Stage 0: staging the diff")
        turn.tool_used()
        clock.now += 10
        turn.text("Dispatching the full roster")
        turn.tool_used()

        self.assertEqual([], slack.posts)
        self.assertEqual(1, len(slack.status_posts))
        self.assertIn("Stage 0: staging the diff", slack.status_posts[0])
        self.assertIn("Dispatching the full roster", slack.updates[-1][1])

    def test_text_after_the_last_tool_call_is_the_reply(self):
        turn, slack, _ = reporter()
        turn.text("Running the build")
        turn.tool_used()
        turn.text("Green with the fix, red without it.")
        turn.text("Draft PR is up.")
        turn.finish()

        self.assertEqual(["Green with the fix, red without it.", "Draft PR is up."], slack.posts)
        self.assertIn("done", slack.updates[-1][1])

    def test_marked_messages_post_immediately_and_are_not_repeated(self):
        turn, slack, _ = reporter()
        turn.text("❓ Merge now or wait for your review? I recommend waiting.")
        turn.text("💬 Answering your question: the build is at test-compile.")
        turn.finish()

        self.assertEqual(2, len(slack.posts))
        self.assertTrue(slack.posts[0].startswith("❓"))
        self.assertEqual([], slack.status_posts)

    def test_narration_that_mentions_someone_is_posted_at_the_next_tool_call(self):
        turn, slack, _ = reporter()
        turn.text("Recording state. <@U0BPEER01> is carrier-hub dev in use before I deploy?")
        self.assertEqual([], slack.posts, "not yet: it may still turn out to be the reply")
        turn.tool_used()
        self.assertEqual(["Recording state. <@U0BPEER01> is carrier-hub dev in use before I deploy?"], slack.posts)
        turn.text("Waiting on CI")
        turn.tool_used()
        turn.finish()
        self.assertEqual(1, len(slack.posts))

    def test_a_final_reply_that_mentions_someone_is_the_reply_in_order(self):
        turn, slack, _ = reporter()
        turn.text("Working")
        turn.tool_used()
        turn.text("Deployed to dev.")
        turn.text("<@U0KIRK> please verify.")
        turn.finish()
        self.assertEqual(["Deployed to dev.", "<@U0KIRK> please verify."], slack.posts)
        self.assertEqual([], slack.notices, "a reply with a mention is still a reply")

    def test_narration_with_the_notify_marker_is_posted_at_the_next_tool_call(self):
        turn, slack, _ = reporter()
        turn.text("[[notify]] blocked: dev deploy needs your approval.")
        turn.tool_used()
        self.assertEqual(["[[notify]] blocked: dev deploy needs your approval."], slack.posts)
        turn.text("Waiting")
        turn.tool_used()
        turn.text("[[notify]] Done: PR merged and verified on dev.")
        turn.finish()
        self.assertEqual("[[notify]] Done: PR merged and verified on dev.", slack.posts[-1])
        self.assertEqual([], slack.notices, "a marked final reply is still the reply")

    def test_a_leading_marker_with_a_question_posts_at_once_and_answers(self):
        for text in ("[[notify]] ❓ Merge now or wait?", "❓ [[notify]] Merge now or wait?"):
            with self.subTest(text=text):
                turn, slack, _ = reporter()
                self.assertTrue(is_for_human(text))
                turn.text(text)
                self.assertEqual([text], slack.posts, "posted at once, not held for the next tool call")
                turn.tool_used()
                turn.finish()
                self.assertTrue(turn.answered)
                self.assertEqual([], slack.notices)
        self.assertTrue(is_for_human("[[notify]] 💬 Done: merged."))

    def test_the_marker_never_reaches_the_status_line_or_progress_notice(self):
        turn, slack, clock = reporter()
        turn.text("[[notify]] Waiting on the c4 build")
        clock.now += 10
        turn.tick()
        clock.now += PROGRESS_POST_INTERVAL
        turn.tick()
        lines = slack.status_posts + [line for _, line in slack.updates] + slack.notices
        self.assertTrue(lines)
        self.assertTrue(any("Waiting on the c4 build" in line for line in lines))
        self.assertFalse(any("[[notify]]" in line or "notify" in line for line in lines))
        self.assertEqual("Done", step_line("[[notify]]\nDone"))

    def test_a_quoted_marker_mid_text_is_not_a_mention(self):
        quoted = "The reviewer asked why replies start with [[notify]] here."
        self.assertFalse(mentions_someone(quoted))
        self.assertFalse(mentions_someone("Docs: use `[[notify]]` to page the person."))
        turn, slack, _ = reporter()
        turn.text(quoted)
        turn.tool_used()
        self.assertEqual([], slack.posts, "quoted narration folds into the status line")

    def test_only_a_person_mention_counts(self):
        self.assertTrue(mentions_someone("<@W0ENTERPRISE> heads up"))
        self.assertFalse(mentions_someone("asked Lisa about dev, &lt;@U0BPEER01&gt; quoted"))
        self.assertFalse(mentions_someone("the ticket says ping <!subteam^S0ALL|eng>"))
        self.assertFalse(mentions_someone("email me at a@b.com"))

    def test_no_reply_when_the_turn_ended_on_a_tool_call(self):
        turn, slack, _ = reporter()
        turn.text("Waiting on CodeRabbit")
        turn.tool_used()
        turn.finish()

        self.assertEqual([], slack.posts)
        self.assertEqual([NO_REPLY_NOTICE], slack.notices)
        self.assertTrue(turn.noticed_no_reply)

    def test_no_notice_when_the_turn_asked_a_question_or_the_harness_posted(self):
        turn, slack, _ = reporter()
        turn.text("❓ Merge now or wait for your review?")
        turn.tool_used()
        turn.finish()
        self.assertEqual([], slack.notices)

        turn.begin()
        turn.delivered()
        turn.finish()
        self.assertEqual([], slack.notices)

    def test_a_later_comment_does_not_cancel_an_earlier_question(self):
        turn, slack, _ = reporter()
        turn.text("❓ Merge now or wait for your review?")
        turn.text("💬 Meanwhile checking CI")
        turn.tool_used()
        turn.finish()
        self.assertEqual([], slack.notices)
        self.assertFalse(turn.noticed_no_reply)

    def test_a_comment_alone_is_not_a_reply(self):
        turn, slack, _ = reporter()
        turn.text("💬 Switching to CN-1234 while CI runs")
        turn.tool_used()
        turn.finish()
        self.assertEqual([NO_REPLY_NOTICE], slack.notices)

    def test_no_notice_when_stopped_or_escalated(self):
        turn, slack, _ = reporter()
        turn.finish(state="stopped")
        turn.begin()
        turn.finish(post_reply=False)
        turn.begin()
        turn.mark_stopped()
        turn.finish()
        self.assertEqual([], slack.notices)

    def test_finish_without_reply_for_escalation_or_stop(self):
        turn, slack, _ = reporter()
        turn.text("Sensitive detail that must not reach the thread")
        turn.finish(post_reply=False, state="stopped")

        self.assertEqual([], slack.posts)
        self.assertIn("stopped", slack.updates[-1][1])

    def test_status_edits_are_throttled(self):
        turn, slack, clock = reporter()
        turn.text("one")
        clock.now += 1
        turn.text("two")
        clock.now += 1
        turn.text("three")

        self.assertEqual([], slack.updates)
        clock.now += 10
        turn.text("four")
        self.assertIn("four", slack.updates[-1][1])

    def test_heartbeat_creates_status_on_quiet_tool_only_turns(self):
        turn, slack, clock = reporter()
        turn.tool_used()
        turn.tick()
        self.assertEqual([], slack.status_posts)

        clock.now += STATUS_FIRST_AFTER + 1
        turn.tick()
        self.assertEqual(1, len(slack.status_posts))
        self.assertIn("working · 1m", slack.status_posts[0])

    def test_heartbeat_shows_quiet_time_and_posts_progress_on_long_turns(self):
        turn, slack, clock = reporter()
        turn.text("Waiting on the c4 build")
        clock.now += 90
        turn.tick()
        self.assertIn("last activity 1m ago", slack.updates[-1][1])
        self.assertEqual([], slack.posts)

        clock.now += PROGRESS_POST_INTERVAL
        turn.tick()
        self.assertEqual([], slack.posts)
        self.assertEqual(["still working (21m): Waiting on the c4 build"], slack.notices)

        clock.now += 60
        turn.tick()
        self.assertEqual(1, len(slack.notices))

    def test_marked_message_resets_the_progress_timer(self):
        turn, slack, clock = reporter()
        clock.now += PROGRESS_POST_INTERVAL - 10
        turn.text("💬 Still on the review gate.")
        clock.now += 20
        turn.tick()
        self.assertEqual(1, len(slack.posts))
        self.assertEqual([], slack.notices)

    def test_notes_join_the_status_line(self):
        turn, slack, clock = reporter()
        turn.text("Reviewing")
        clock.now += 10
        turn.set_note("skill: cc-code-review")
        self.assertIn("skill: cc-code-review", slack.updates[-1][1])

    def test_inactive_reporter_ignores_everything(self):
        turn, slack, _ = reporter()
        turn.finish()
        turn.text("late narration")
        turn.tick()
        turn.finish()
        self.assertEqual([], slack.posts)
        self.assertEqual([], slack.status_posts)

    def test_slack_failures_do_not_raise(self):
        def boom(*_):
            raise RuntimeError("slack down")

        turn = TurnReporter(boom, boom, boom, boom, clock=Clock())
        turn.begin()
        turn.text("narration")
        turn.text("❓ question")
        turn.finish()

    def test_quiet_turn_without_work_never_shows_a_status(self):
        turn, slack, clock = reporter()
        clock.now += STATUS_FIRST_AFTER * 3
        turn.tick()
        self.assertEqual([], slack.status_posts)

    def test_stop_posts_no_reply_and_reads_stopped(self):
        turn, slack, _ = reporter()
        turn.text("Narration right before the stop")
        turn.mark_stopped()
        turn.finish()
        self.assertEqual([], slack.posts)
        self.assertIn("stopped", slack.updates[-1][1])

    def test_failed_status_post_backs_off(self):
        slack, clock = FakeSlack(), Clock()
        attempts = []

        def failing_status(text):
            attempts.append(text)
            raise RuntimeError("ratelimited")

        turn = TurnReporter(slack.post, slack.notice, failing_status, slack.update_status, clock=clock)
        turn.begin()
        turn.text("one")
        turn.text("two")
        clock.now += 10
        turn.text("three")
        self.assertEqual(1, len(attempts))
        clock.now += STATUS_RETRY_AFTER
        turn.text("four")
        self.assertEqual(2, len(attempts))

    def test_slack_calls_run_outside_the_lock(self):
        slack, clock = FakeSlack(), Clock()
        held = []

        def post_status(text):
            held.append(turn._lock.locked())
            return "status-ts"

        turn = TurnReporter(slack.post, slack.notice, post_status, slack.update_status, clock=clock)
        turn.begin()
        turn.text("narration")
        self.assertEqual([False], held)

    def test_status_text_is_escaped(self):
        turn, slack, _ = reporter()
        turn.text("Reading <!here> my_file_name *now* `x` & more")
        status = slack.status_posts[0]
        self.assertNotIn("<!here>", status)
        self.assertIn("&lt;!here&gt;", status)
        self.assertIn("myfilename now x &amp; more", status)

    def test_heartbeat_pass_survives_a_failing_reporter_and_finishes_ended_turns(self):
        class Broken:
            active = True

            def tick(self):
                raise RuntimeError("slack down")

        ended, ended_slack, _ = reporter()
        ended.text("final words")
        tick_all([(Broken(), True), (ended, False)])
        self.assertFalse(ended.active)
        self.assertEqual(["final words"], ended_slack.posts)

    def test_helpers(self):
        self.assertTrue(is_for_human("  ❓ question"))
        self.assertFalse(is_for_human("plain narration"))
        self.assertEqual("Stage 0:", step_line("\n**Stage 0:**\nmore"))
        self.assertEqual("a &lt;b&gt;", plain("a <b>"))
        self.assertEqual(200, len(step_line("x" * 500)))
        self.assertEqual("45s", format_elapsed(45))
        self.assertEqual("1h05m", format_elapsed(3900))


if __name__ == "__main__":
    unittest.main()
