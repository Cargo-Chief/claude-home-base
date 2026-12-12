import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from session_lifecycle import (
    BackgroundAgents,
    MAX_LIMIT_RESUMES,
    PROGRESS_INCOMPLETE,
    BackgroundFingerprint,
    PendingTools,
    ReviewSlots,
    TurnAdmission,
    bundle_fingerprint,
    bundle_progressed,
    continues_after_limit,
    hold_thread_turn,
    is_unanswered_result,
    needs_eviction,
    oldest_evictable_session,
    owner_stream_event_is_activity,
    stop_timed_out_session,
    wait_for_turn_completion,
)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeDoneEvent:
    def __init__(
        self, clock, *, complete_on_wait=None, set_on_wait=None, after_wait=None,
    ):
        self.clock = clock
        self.complete_on_wait = complete_on_wait
        self.set_on_wait = set_on_wait
        self.after_wait = after_wait
        self.waits = 0

    def wait(self, timeout):
        self.clock.now += timeout
        self.waits += 1
        if self.after_wait:
            self.after_wait(self.waits)
        return self.waits == self.complete_on_wait

    def is_set(self):
        return (
            self.waits == self.complete_on_wait
            or (self.set_on_wait is not None and self.waits >= self.set_on_wait)
        )


class FakeSession:
    def __init__(self, last_activity, *, active=False, review=False):
        self.last_activity = last_activity
        self.review = review
        self.turn_lock = threading.Lock()
        if active:
            self.turn_lock.acquire()
        self._on_text = lambda _text: None
        self.pre_tool_text = ["late progress"]


class SessionLifecycleTests(unittest.TestCase):
    def test_turn_admission_queues_until_capacity_is_released(self):
        admission = TurnAdmission(1)
        self.assertFalse(admission.acquire())
        queued = threading.Event()
        admitted = threading.Event()
        waited = []

        def wait_for_turn():
            waited.append(admission.acquire(queued.set))
            admitted.set()
            admission.release()

        waiter = threading.Thread(target=wait_for_turn)
        waiter.start()
        self.assertTrue(queued.wait(timeout=1))
        self.assertFalse(admitted.is_set())
        admission.release()
        self.assertTrue(admitted.wait(timeout=1))
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual([True], waited)

    def test_hold_thread_turn_runs_at_once_without_notice_when_free(self):
        lock = threading.Lock()
        notices = []
        with hold_thread_turn(lock, lambda: notices.append(1)) as queued:
            self.assertFalse(queued)
            self.assertTrue(lock.locked())
        self.assertEqual([], notices)
        self.assertFalse(lock.locked())

    def test_hold_thread_turn_notices_once_and_waits_behind_a_running_turn(self):
        lock = threading.Lock()
        lock.acquire()
        noticed = threading.Event()
        entered = threading.Event()
        results = []

        def second_message():
            with hold_thread_turn(lock, noticed.set) as queued:
                results.append(queued)
                entered.set()

        waiter = threading.Thread(target=second_message)
        waiter.start()
        self.assertTrue(noticed.wait(timeout=1))
        self.assertFalse(entered.is_set())
        lock.release()
        self.assertTrue(entered.wait(timeout=1))
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual([True], results)
        self.assertFalse(lock.locked())

    def test_hold_thread_turn_releases_when_the_turn_raises(self):
        lock = threading.Lock()
        with self.assertRaises(RuntimeError):
            with hold_thread_turn(lock):
                raise RuntimeError("turn failed")
        self.assertFalse(lock.locked())

    def test_turn_admission_rejects_non_positive_limit(self):
        with self.assertRaisesRegex(ValueError, "positive"):
            TurnAdmission(0)

    def test_turn_admission_uses_all_configured_slots_before_queueing(self):
        admission = TurnAdmission(2)
        self.assertFalse(admission.acquire())
        self.assertFalse(admission.acquire())
        queued = threading.Event()
        admitted = threading.Event()

        def wait_for_turn():
            admission.acquire(queued.set)
            admitted.set()
            admission.release()

        waiter = threading.Thread(target=wait_for_turn)
        waiter.start()
        self.assertTrue(queued.wait(timeout=1))
        self.assertFalse(admitted.is_set())
        admission.release()
        self.assertTrue(admitted.wait(timeout=1))
        admission.release()
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())

    def test_selects_oldest_unlocked_session(self):
        sessions = {
            "new-idle": FakeSession(30),
            "old-active": FakeSession(10, active=True),
            "old-idle": FakeSession(20),
        }
        self.assertEqual("old-idle", oldest_evictable_session(sessions))

    def test_a_review_never_evicts(self):
        waiting = {"work-a": FakeSession(10), "work-b": FakeSession(20)}
        self.assertFalse(needs_eviction(waiting, max_work_sessions=2, new_is_review=True))

    def test_a_work_session_at_the_cap_evicts(self):
        sessions = {"work-a": FakeSession(10), "work-b": FakeSession(20)}
        self.assertTrue(needs_eviction(sessions, max_work_sessions=2, new_is_review=False))

    def test_a_free_review_slot_is_taken_at_once(self):
        slots = ReviewSlots(1, max_waiting=1)
        self.assertEqual("free", slots.acquire(0.01))

    def test_a_review_waits_for_the_slot_and_gets_it_when_freed(self):
        slots = ReviewSlots(1, max_waiting=1)
        slots.acquire(0.01)
        queued = []
        threading.Timer(0.05, slots.release).start()
        self.assertEqual("queued", slots.acquire(2, lambda: queued.append(True)))
        self.assertEqual([True], queued)

    def test_a_full_queue_refuses_without_waiting(self):
        slots = ReviewSlots(1, max_waiting=1)
        slots.acquire(0.01)
        waiter = threading.Thread(target=slots.acquire, args=(0.5,))
        waiter.start()
        time.sleep(0.05)
        self.assertEqual("full", slots.acquire(5))
        waiter.join()

    def test_a_wait_that_runs_out_takes_no_slot(self):
        slots = ReviewSlots(1, max_waiting=1)
        slots.acquire(0.01)
        self.assertEqual("timeout", slots.acquire(0.05))
        slots.release()
        self.assertEqual("free", slots.acquire(0.01))

    def test_a_failing_queue_note_frees_its_place_in_the_queue(self):
        slots = ReviewSlots(1, max_waiting=1)
        slots.acquire(0.01)

        def boom():
            raise RuntimeError("slack down")

        with self.assertRaises(RuntimeError):
            slots.acquire(0.05, boom)
        self.assertEqual("timeout", slots.acquire(0.01), "the failed waiter no longer fills the queue")

    def test_below_the_cap_nothing_is_evicted(self):
        self.assertFalse(needs_eviction({"work-a": FakeSession(10)}, max_work_sessions=2, new_is_review=False))

    def test_a_thread_waiting_on_a_review_is_evicted_last(self):
        sessions = {"waiting": FakeSession(10), "other": FakeSession(20)}
        self.assertEqual("other", oldest_evictable_session(sessions, protected={"waiting"}))

    def test_when_every_idle_thread_is_waiting_the_oldest_still_goes(self):
        sessions = {"waiting-a": FakeSession(10), "waiting-b": FakeSession(20), "busy": FakeSession(5, active=True)}
        self.assertEqual("waiting-a", oldest_evictable_session(sessions, protected={"waiting-a", "waiting-b"}))

    def test_refuses_to_select_when_every_session_is_active(self):
        sessions = {
            "one": FakeSession(10, active=True),
            "two": FakeSession(20, active=True),
        }
        self.assertIsNone(oldest_evictable_session(sessions))

    def test_timeout_silences_late_output_before_interrupt(self):
        session = FakeSession(10, active=True)
        observed = []

        def interrupt(value):
            observed.append((value._on_text, list(value.pre_tool_text)))
            return True

        self.assertTrue(stop_timed_out_session(session, interrupt))
        self.assertEqual([(None, [])], observed)

    def test_turn_times_out_after_configured_inactivity(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock)

        self.assertFalse(wait_for_turn_completion(
            done,
            inactivity_timeout=3,
            activity_at=lambda: 0,
            delegate_active=lambda: False,
            clock=clock,
            poll_interval=1,
        ))
        self.assertEqual(3, done.waits)

    def test_owner_output_resets_turn_inactivity_deadline(self):
        clock = FakeClock()
        activity = [0.0]

        def record_activity(wait_number):
            if wait_number == 2:
                activity[0] = clock.now

        done = FakeDoneEvent(
            clock, complete_on_wait=4, after_wait=record_activity,
        )

        self.assertTrue(wait_for_turn_completion(
            done,
            inactivity_timeout=3,
            activity_at=lambda: activity[0],
            delegate_active=lambda: False,
            clock=clock,
            poll_interval=1,
        ))

    def test_pending_tools_track_calls_until_their_results(self):
        tools = PendingTools()
        tools.observe({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "running the suite"},
            {"type": "tool_use", "id": "t1", "name": "Bash"},
            {"type": "tool_use", "id": "t2", "name": "Read"},
        ]}})
        tools.observe({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "ok"},
        ]}})
        self.assertTrue(tools.active())
        tools.observe({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        ]}})
        self.assertFalse(tools.active())

    def test_pending_tools_ignore_echoes_subagent_calls_and_clear_per_turn(self):
        tools = PendingTools()
        tools.observe({"type": "user", "message": {"content": "plain inbound text"}})
        tools.observe({"type": "system", "subtype": "init"})
        tools.observe({"type": "assistant", "parent_tool_use_id": "agent-1",
                       "message": {"content": [{"type": "tool_use", "id": "inner"}]}})
        self.assertFalse(tools.active())
        tools.observe({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3"}]}})
        self.assertTrue(tools.active())
        tools.clear()
        self.assertFalse(tools.active())

    def test_a_call_stops_counting_after_its_max_age(self):
        clock = FakeClock()
        tools = PendingTools(max_age=30, clock=clock)
        tools.observe({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "hung"}]}})
        clock.now = 29
        self.assertTrue(tools.active())
        clock.now = 30
        self.assertFalse(tools.active(), "a hung or orphaned call must not hold the limit off for the whole turn")

    def test_a_quiet_tool_call_outlasts_the_inactivity_limit(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock, complete_on_wait=12)
        tools = PendingTools()
        tools.observe({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1"}]}})

        self.assertTrue(wait_for_turn_completion(
            done,
            inactivity_timeout=3,
            activity_at=lambda: 0,
            delegate_active=tools.active,
            clock=clock,
            poll_interval=1,
            max_duration=60,
        ))

    def test_live_delegate_suspends_owner_inactivity_timeout(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock, complete_on_wait=5)

        self.assertTrue(wait_for_turn_completion(
            done,
            inactivity_timeout=2,
            activity_at=lambda: 0,
            delegate_active=lambda: clock.now < 4,
            clock=clock,
            poll_interval=1,
        ))

    def test_delegate_completion_starts_a_fresh_owner_inactivity_window(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock)

        self.assertFalse(wait_for_turn_completion(
            done,
            inactivity_timeout=2,
            activity_at=lambda: 0,
            delegate_active=lambda: clock.now < 3,
            clock=clock,
            poll_interval=1,
        ))
        self.assertEqual(5, done.waits)

    def test_hard_limit_stops_continuously_active_turn(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock)

        self.assertFalse(wait_for_turn_completion(
            done,
            inactivity_timeout=2,
            activity_at=lambda: clock.now,
            delegate_active=lambda: True,
            clock=clock,
            poll_interval=1,
            max_duration=5,
        ))
        self.assertEqual(5, done.waits)

    def test_completion_at_deadline_wins_boundary_race(self):
        clock = FakeClock()
        done = FakeDoneEvent(clock, set_on_wait=3)

        self.assertTrue(wait_for_turn_completion(
            done,
            inactivity_timeout=3,
            activity_at=lambda: 0,
            delegate_active=lambda: False,
            clock=clock,
            poll_interval=1,
        ))

    def test_inbound_user_text_is_not_owner_activity(self):
        self.assertFalse(owner_stream_event_is_activity({
            "type": "user", "message": {"content": "steer"},
        }))

    def test_tool_result_and_assistant_output_are_owner_activity(self):
        self.assertTrue(owner_stream_event_is_activity({
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "done"}]},
        }))
        self.assertTrue(owner_stream_event_is_activity({"type": "assistant"}))


def started(task_id, **extra):
    return {"type": "system", "subtype": "task_started", "task_id": task_id, "task_type": "local_agent", **extra}


def notified(task_id):
    return {"type": "system", "subtype": "task_notification", "task_id": task_id, "status": "completed"}


class BackgroundAgentsTest(unittest.TestCase):
    def test_a_background_agent_runs_until_its_notification(self):
        agents = BackgroundAgents()
        agents.observe(started("a"))
        agents.observe(started("b"))
        agents.observe({"type": "result"})
        self.assertTrue(agents.running())
        agents.observe(notified("a"))
        self.assertTrue(agents.running())
        agents.observe(notified("b"))
        self.assertTrue(agents.running(), "the owner wakes after the turn to act on the result")
        agents.observe({"type": "result"})
        self.assertFalse(agents.running())

    def test_a_notification_for_an_unknown_task_starts_no_wake(self):
        agents = BackgroundAgents()
        agents.observe(notified("never-started"))
        self.assertFalse(agents.running())

    def test_shell_awaited_subagent_owned_and_ambient_tasks_are_ignored(self):
        agents = BackgroundAgents()
        agents.observe({"type": "system", "subtype": "task_started", "task_id": "s", "task_type": "local_bash"})
        agents.observe(started("w", awaited=True))
        agents.observe(started("o", owned_by_subagent=True))
        agents.observe(started("m", ambient=True))
        self.assertFalse(agents.running())

    def test_malformed_events_change_nothing(self):
        agents = BackgroundAgents()
        agents.observe({"type": "system", "subtype": "task_started", "task_type": "local_agent"})
        agents.observe(started(7))
        agents.observe(notified("ghost"))
        self.assertFalse(agents.running())


class BackgroundAgentsAgeTest(unittest.TestCase):
    def test_an_agent_whose_notification_never_comes_stops_counting(self):
        clock = FakeClock()
        agents = BackgroundAgents(max_age=60, clock=clock)
        agents.observe(started("a"))
        clock.now = 59
        self.assertTrue(agents.running())
        clock.now = 60
        self.assertFalse(agents.running())

    def test_a_wake_whose_result_never_comes_stops_counting(self):
        clock = FakeClock()
        agents = BackgroundAgents(max_age=60, clock=clock)
        agents.observe(started("a"))
        clock.now = 10
        agents.observe(notified("a"))
        clock.now = 69
        self.assertTrue(agents.running())
        clock.now = 70
        self.assertFalse(agents.running())

class UnansweredResultTest(unittest.TestCase):
    # The shape a resumed CLI emits before its first reply when its session ended with a background task running.
    STARTUP = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "result": ""}

    def test_a_result_with_no_model_turn_and_nothing_streamed_answers_no_message(self):
        self.assertTrue(is_unanswered_result(self.STARTUP, output_seen=False, interrupting=False))

    def test_any_sign_of_a_real_turn_keeps_the_result(self):
        self.assertFalse(is_unanswered_result({**self.STARTUP, "num_turns": 1}, output_seen=False, interrupting=False))
        self.assertFalse(is_unanswered_result({**self.STARTUP, "result": "4"}, output_seen=False, interrupting=False))
        self.assertFalse(is_unanswered_result({**self.STARTUP, "is_error": True}, output_seen=False, interrupting=False))
        self.assertFalse(is_unanswered_result(self.STARTUP, output_seen=True, interrupting=False))

    def test_an_interrupted_turn_always_ends_on_its_result(self):
        self.assertFalse(is_unanswered_result(self.STARTUP, output_seen=False, interrupting=True))

    def test_a_cli_that_reports_no_turn_count_keeps_every_result(self):
        legacy = {key: value for key, value in self.STARTUP.items() if key != "num_turns"}
        self.assertFalse(is_unanswered_result(legacy, output_seen=False, interrupting=False))


class ContinuesAfterLimitTest(unittest.TestCase):
    def check(self, progressed=True, **overrides):
        reads = []

        def progress():
            reads.append(1)
            return progressed

        args = {"limit": "hard", "review": False, "home_base_turn": False, "stop_outcome": "interrupted",
                "resumes": 0, "progressed": progress}
        args.update(overrides)
        return continues_after_limit(**args), len(reads)

    def test_a_turn_that_made_progress_continues_up_to_three_times_in_a_row(self):
        for resumes in range(MAX_LIMIT_RESUMES):
            self.assertEqual(("continue", 1), self.check(resumes=resumes))
        self.assertEqual(3, MAX_LIMIT_RESUMES)
        self.assertEqual("continue", self.check(stop_outcome="killed")[0])

    def test_a_turn_with_no_progress_needs_a_person(self):
        self.assertEqual(("no_progress", 1), self.check(progressed=False))
        self.assertEqual("no_progress", self.check(progressed=False, resumes=2)[0])

    def test_after_the_third_continuation_hits_the_limit_a_person_is_needed_without_reading_progress(self):
        self.assertEqual(("exhausted", 0), self.check(resumes=MAX_LIMIT_RESUMES))

    def test_reviews_home_base_turns_live_processes_and_inactivity_stops_never_continue(self):
        self.assertEqual((None, 0), self.check(review=True))
        self.assertEqual((None, 0), self.check(home_base_turn=True))
        self.assertEqual((None, 0), self.check(stop_outcome="still running"))
        self.assertEqual((None, 0), self.check(limit="inactivity"))


class BundleProgressTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.repos = self.root / "repos"
        self.canonical = self.repos / "svc"
        self.canonical.mkdir(parents=True)
        self.bundle = self.root / "worktrees" / "CN-1-x"
        self.bundle.mkdir(parents=True)
        (self.bundle / "TASK.md").write_text("task\n")
        self.git(self.canonical, "init", "-q")
        (self.canonical / "a.txt").write_text("one\n")
        self.git(self.canonical, "add", "a.txt")
        self.commit("first")
        self.repo = self.bundle / "svc"
        self.git(self.canonical, "worktree", "add", "-q", "-b", "work", str(self.repo))
        self.since = time.time_ns()

    def tearDown(self):
        self.dir.cleanup()

    def git(self, repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})

    def commit(self, message, repo=None):
        self.git(repo or self.canonical, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                 "--allow-empty", "-m", message)

    def fingerprint(self, bundles=None, **kwargs):
        return bundle_fingerprint([self.bundle] if bundles is None else bundles, root=self.root, **kwargs)

    def progressed(self, change):
        before = self.fingerprint()
        change()
        return bundle_progressed(before, self.fingerprint(), since_ns=self.since)

    def test_nothing_changed_is_no_progress(self):
        self.assertEqual([str(self.repo)], list(self.fingerprint()))
        self.assertFalse(self.progressed(lambda: None))

    def test_a_commit_moves_head(self):
        self.assertTrue(self.progressed(lambda: self.commit("second", self.repo)))

    def test_an_edit_to_a_tracked_file_counts(self):
        # A different size too, so a coarse-mtime filesystem still shows the edit.
        self.assertTrue(self.progressed(lambda: (self.repo / "a.txt").write_text("a second line\n")))

    def test_a_new_file_counts(self):
        self.assertTrue(self.progressed(lambda: (self.repo / "b.txt").write_text("new\n")))

    def test_dependency_and_build_output_is_not_walked(self):
        (self.repo / "node_modules").mkdir()
        self.assertFalse(self.progressed(lambda: (self.repo / "node_modules" / "x.js").write_text("x\n")))

    def test_a_worktree_the_turn_created_counts_and_an_existing_one_it_only_claimed_does_not(self):
        # setUp created the worktree before self.since: created after a turn began it counts, before it not.
        created = self.fingerprint()
        self.assertTrue(bundle_progressed({}, created, since_ns=self.since - 10**10))
        self.assertFalse(bundle_progressed({}, created, since_ns=self.since))

    def test_repo_config_never_runs_because_no_git_runs(self):
        marker = self.root / "ran"
        with open(self.canonical / ".git" / "config", "a") as config:
            config.write(f"[core]\n\tfsmonitor = touch {marker}\n")
        (self.repo / ".gitattributes").write_text("* filter=x\n")
        with mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen:
            self.progressed(lambda: (self.repo / "a.txt").write_text("a second line\n"))
        run.assert_not_called()
        popen.assert_not_called()
        self.assertFalse(marker.exists())

    def test_only_a_worktree_of_a_canonical_clone_is_read(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        self.git(outside, "init", "-q")
        (self.bundle / "plain").mkdir()
        self.git(self.bundle / "plain", "init", "-q")
        (self.bundle / "linked").symlink_to(self.repo, target_is_directory=True)
        (self.bundle / "pointed").mkdir()
        (self.bundle / "pointed" / ".git").write_text(f"gitdir: {outside / '.git'}\n")
        self.assertEqual([str(self.repo)], list(self.fingerprint()))

    def test_a_listing_past_its_budget_is_never_progress(self):
        with mock.patch("session_lifecycle.PROGRESS_MAX_ENTRIES", 1):
            cut = self.fingerprint()
        self.assertEqual({PROGRESS_INCOMPLETE: ()}, cut)
        self.assertFalse(bundle_progressed(cut, self.fingerprint(), since_ns=0))
        self.assertFalse(bundle_progressed(self.fingerprint(), cut, since_ns=0))
        with mock.patch("session_lifecycle.PROGRESS_MAX_REPOS", 0):
            self.assertEqual({PROGRESS_INCOMPLETE: ()}, self.fingerprint())

    def test_a_walk_past_its_deadline_reads_as_no_file_evidence(self):
        ticks = iter(range(10**6))
        walked = self.fingerprint(deadline=3, clock=lambda: next(ticks))
        self.assertIsNone(walked[str(self.repo)][3])
        self.assertEqual(self.fingerprint()[str(self.repo)][:3], walked[str(self.repo)][:3])

    def test_a_claimed_bundle_committed_to_during_the_turn_counts(self):
        before = self.fingerprint([])
        self.commit("in the claimed bundle", self.repo)
        self.assertTrue(bundle_progressed(before, self.fingerprint(), since_ns=self.since))

    def test_a_worktree_of_a_clone_at_the_root_is_read(self):
        docs = self.root / "docs"
        docs.mkdir()
        self.git(docs, "init", "-q")
        self.commit("first", docs)
        self.git(docs, "worktree", "add", "-q", "-b", "work", str(self.bundle / "docs"))
        self.assertEqual([str(self.bundle / "docs"), str(self.repo)], sorted(self.fingerprint()))

    def test_a_cut_short_walk_still_counts_a_commit_but_never_its_files(self):
        with mock.patch("session_lifecycle._walk_digest", return_value=None):
            self.assertFalse(self.progressed(lambda: (self.repo / "b.txt").write_text("new\n")))
            self.assertTrue(self.progressed(lambda: self.commit("second", self.repo)))

    def test_an_unreadable_directory_is_no_evidence(self):
        (self.repo / "sub").mkdir()
        before = self.fingerprint()
        (self.repo / "sub").chmod(0)
        try:
            self.assertIsNone(self.fingerprint()[str(self.repo)][3])
            self.assertFalse(bundle_progressed(before, self.fingerprint(), since_ns=self.since))
        finally:
            (self.repo / "sub").chmod(0o755)

    def test_fifos_symlinked_refs_and_bad_gitdir_files_neither_hang_nor_leave_the_workspace(self):
        os.mkfifo(self.repo / "pipe")
        (self.bundle / "fifo").mkdir()
        os.mkfifo(self.bundle / "fifo" / ".git")
        (self.bundle / "nul").mkdir()
        (self.bundle / "nul" / ".git").write_text("gitdir: /x\0y\n")
        gitdir = Path((self.repo / ".git").read_text().split(": ", 1)[1].strip())
        outside = self.root / "secret"
        outside.mkdir()
        (outside / "file").write_text("not for home-base\n")
        (self.canonical / ".git" / "refs" / "heads" / "x").symlink_to(outside, target_is_directory=True)
        (gitdir / "HEAD").write_text("ref: refs/heads/x/file\n")
        result = BackgroundFingerprint([self.bundle], root=self.root).result(timeout=5)
        self.assertEqual([str(self.repo)], list(result))
        self.assertNotIn("not for home-base", repr(result))

    def test_no_bundle_reads_nothing(self):
        self.assertEqual({}, self.fingerprint([]))
        self.assertEqual({}, self.fingerprint([self.root / "missing"]))

    def test_the_baseline_runs_in_the_background_and_a_late_one_is_incomplete(self):
        self.assertEqual(self.fingerprint(), BackgroundFingerprint([self.bundle], root=self.root).result())
        self.assertEqual({}, BackgroundFingerprint([], root=self.root).result())
        gate = threading.Event()
        with mock.patch("session_lifecycle.bundle_fingerprint", side_effect=lambda *a, **k: gate.wait() and {}):
            late = BackgroundFingerprint([self.bundle], root=self.root)
            self.assertEqual({PROGRESS_INCOMPLETE: ()}, late.result(timeout=0.01))
            gate.set()


if __name__ == "__main__":
    unittest.main()
