import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import cargo_chief_safety
from cargo_chief_safety import (
    DOCS_FF_LOCK_NAME,
    SafetyError,
    TOKEN_PERMISSIONS_ENV,
    _check_shared_clone,
    configured_roots,
    docs_fetch_command,
    docs_fetch_env,
    fast_forward_shared_clone,
    refresh_docs_clone,
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


class DocsCloneFixture(unittest.TestCase):
    """A bare remote, a shared clone of it, and a second clone that pushes new commits."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.remote = base / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "master", str(self.remote)], check=True, capture_output=True)
        self.writer = base / "writer"
        self.clone = base / "root" / "docs"
        self.clone.parent.mkdir()
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.writer)], check=True, capture_output=True)
        self._identify(self.writer)
        self._commit(self.writer, "README.md", "first\n")
        git(self.writer, "push", "-q", "origin", "master")
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.clone)], check=True, capture_output=True)
        self._identify(self.clone)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _identify(repo: Path) -> None:
        git(repo, "config", "user.email", "test@example.com")
        git(repo, "config", "user.name", "Test")

    @staticmethod
    def _commit(repo: Path, name: str, text: str) -> None:
        (repo / name).write_text(text)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", f"change {name}")

    def push_upstream(self, count: int) -> None:
        for index in range(count):
            self._commit(self.writer, f"upstream-{index}.md", f"{index}\n")
        git(self.writer, "push", "-q", "origin", "master")
        git(self.clone, "fetch", "-q", "origin")

    def head(self) -> str:
        return git(self.clone, "rev-parse", "HEAD")

    def origin(self) -> str:
        return git(self.clone, "rev-parse", "origin/master")


class FastForwardTest(DocsCloneFixture):
    def test_fast_forwards_when_behind_and_clean(self):
        self.push_upstream(3)
        with self.assertLogs("bot.safety", "INFO") as logs:
            warnings = _check_shared_clone(self.clone, "docs", fast_forward=True)
        self.assertEqual([], warnings)
        self.assertEqual(self.origin(), self.head())
        self.assertIn(f"docs fast-forwarded 3 commit(s) to {self.origin()[:8]}", logs.output[0])

    def test_no_op_when_up_to_date(self):
        before = self.head()
        with mock.patch.object(cargo_chief_safety, "fast_forward_shared_clone") as forward:
            self.assertEqual([], _check_shared_clone(self.clone, "docs", fast_forward=True))
        forward.assert_not_called()
        self.assertEqual(before, self.head())
        self.assertEqual((0, before), fast_forward_shared_clone(self.clone))

    def test_dirty_clone_is_refused_and_not_touched(self):
        self.push_upstream(1)
        before = self.head()
        (self.clone / "scratch.md").write_text("dirty\n")
        with self.assertRaisesRegex(SafetyError, "docs clone is not clean"):
            _check_shared_clone(self.clone, "docs", fast_forward=True)
        with self.assertRaisesRegex(SafetyError, "not clean"):
            fast_forward_shared_clone(self.clone)
        self.assertEqual(before, self.head())
        self.assertTrue((self.clone / "scratch.md").exists())

    def test_off_master_clone_is_refused_and_not_touched(self):
        self.push_upstream(1)
        git(self.clone, "switch", "-q", "-c", "feature")
        before = self.head()
        with self.assertRaisesRegex(SafetyError, "expected master"):
            _check_shared_clone(self.clone, "docs", fast_forward=True)
        with self.assertRaisesRegex(SafetyError, "not on master"):
            fast_forward_shared_clone(self.clone)
        self.assertEqual(before, self.head())

    def test_diverged_clone_warns_and_keeps_its_commit(self):
        self._commit(self.clone, "local.md", "local\n")
        local = self.head()
        self.push_upstream(2)
        with self.assertLogs("bot.safety", "WARNING") as logs:
            warnings = _check_shared_clone(self.clone, "docs", fast_forward=True)
        self.assertEqual(["docs is 2 commit(s) behind local origin/master"], warnings)
        self.assertIn("not an ancestor", logs.output[0])
        self.assertEqual(local, self.head())

    def test_ahead_clone_is_not_attempted(self):
        self._commit(self.clone, "local.md", "local\n")
        local = self.head()
        with mock.patch.object(cargo_chief_safety, "fast_forward_shared_clone") as forward:
            self.assertEqual([], _check_shared_clone(self.clone, "docs", fast_forward=True))
        forward.assert_not_called()
        self.assertEqual(local, self.head())

    def test_agent_kit_is_never_fast_forwarded(self):
        self.push_upstream(2)
        before = self.head()
        with mock.patch.object(cargo_chief_safety, "fast_forward_shared_clone") as forward:
            warnings = _check_shared_clone(self.clone, "agent-kit")
        forward.assert_not_called()
        self.assertEqual(["agent-kit is 2 commit(s) behind local origin/master"], warnings)
        self.assertEqual(before, self.head())

    def test_preflight_fast_forwards_docs_only(self):
        calls = []

        def record(repo, name, *, fast_forward=False):
            calls.append((repo.name, name, fast_forward))
            if name == "docs":
                raise SafetyError("stop after the clone checks")
            return []

        policy = mock.Mock(root=self.clone.parent)
        with mock.patch.object(cargo_chief_safety, "_check_shared_clone", side_effect=record):
            with self.assertRaisesRegex(SafetyError, "stop after"):
                cargo_chief_safety.preflight_room(policy)
        self.assertEqual([("agent-kit", "agent-kit", False), ("docs", "docs", True)], calls)

    def test_merge_failure_warns_and_does_not_raise(self):
        self.push_upstream(1)
        before = self.head()
        real_git = cargo_chief_safety._git

        def failing_merge(repo, *args, timeout=None):
            if args[:1] == ("merge",):
                raise SafetyError("cannot inspect git checkout")
            return real_git(repo, *args, timeout=timeout)

        with mock.patch.object(cargo_chief_safety, "_git", side_effect=failing_merge), \
                self.assertLogs("bot.safety", "WARNING"):
            warnings = _check_shared_clone(self.clone, "docs", fast_forward=True)
        self.assertEqual(["docs is 1 commit(s) behind local origin/master"], warnings)
        self.assertEqual(before, self.head())

    def test_lock_timeout_warns_and_does_not_raise(self):
        self.push_upstream(1)
        before = self.head()
        lock = Path(git(self.clone, "rev-parse", "--absolute-git-dir")) / DOCS_FF_LOCK_NAME
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(SafetyError, "timed out"):
                fast_forward_shared_clone(self.clone, lock_timeout=0.2)
            with self.assertLogs("bot.safety", "WARNING"), \
                    mock.patch.object(cargo_chief_safety, "DOCS_FF_LOCK_TIMEOUT", 0.2):
                warnings = _check_shared_clone(self.clone, "docs", fast_forward=True)
            self.assertEqual(["docs is 1 commit(s) behind local origin/master"], warnings)
        finally:
            os.close(fd)
        self.assertEqual(before, self.head())

    def test_lock_lives_in_the_git_dir_not_the_tree(self):
        self.push_upstream(1)
        fast_forward_shared_clone(self.clone)
        self.assertEqual("", git(self.clone, "status", "--porcelain", "--ignored"))
        self.assertTrue((self.clone / ".git" / DOCS_FF_LOCK_NAME).exists())

    def test_lock_serializes_concurrent_callers(self):
        self.push_upstream(2)
        lock = self.clone / ".git" / DOCS_FF_LOCK_NAME
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        results, errors = [], []

        def run():
            try:
                results.append(fast_forward_shared_clone(self.clone)[0])
            except Exception as exc:  # pragma: no cover - surfaced by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        self.assertEqual([], results)  # both wait while the lock is held
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        for thread in threads:
            thread.join(10)
        self.assertEqual([], errors)
        self.assertEqual([0, 2], sorted(results))
        self.assertEqual(self.origin(), self.head())


class DocsFetchTest(DocsCloneFixture):
    def setUp(self):
        super().setUp()
        self.root = self.clone.parent

    def test_command_runs_git_fetch_through_the_app_wrapper(self):
        self.assertEqual(
            [
                "/py", str(self.root / "docs" / "scripts" / "ops" / "with_github_app_token.py"), "--",
                "git", "-C", str(self.root / "docs"), "fetch", "--quiet", "origin", "master",
            ],
            docs_fetch_command(self.root, "/py"),
        )

    def test_env_requests_read_only_token_and_drops_secrets(self):
        env = docs_fetch_env({
            "HOME": "/home/agent", "PATH": "/bin", "AWS_PROFILE": "prod", "SLACK_BOT_TOKEN": "x",
            "CARGO_CHIEF_DELEGATION_REQUEST_FILE": "/f", "CARGO_CHIEF_ROOT": "/elsewhere",
        }, root=self.root)
        self.assertEqual("/home/agent", env["HOME"])
        self.assertEqual("/bin", env["PATH"])
        self.assertEqual({"contents": "read"}, json.loads(env[TOKEN_PERMISSIONS_ENV]))
        self.assertEqual(str(self.root), env["CARGO_CHIEF_ROOT"])
        for key in ("AWS_PROFILE", "SLACK_BOT_TOKEN", "CARGO_CHIEF_DELEGATION_REQUEST_FILE"):
            self.assertNotIn(key, env)

    def test_successful_fetch_then_fast_forwards(self):
        self._commit(self.writer, "new.md", "new\n")
        git(self.writer, "push", "-q", "origin", "master")
        calls = []

        def fake_wrapper(command, **kwargs):
            calls.append((command, kwargs))
            subprocess.run(command[3:], check=True, capture_output=True)  # the git half, without the wrapper
            return subprocess.CompletedProcess(command, 0, "", "")

        with self.assertLogs("bot.safety", "INFO"):
            self.assertTrue(refresh_docs_clone(self.root, {"PATH": os.environ["PATH"]}, python="/py",
                                               runner=fake_wrapper))
        command, kwargs = calls[0]
        self.assertEqual(docs_fetch_command(self.root, "/py"), command)
        self.assertFalse(kwargs["check"])
        self.assertEqual(str(self.root), kwargs["cwd"])
        self.assertEqual(git(self.writer, "rev-parse", "HEAD"), self.head())

    def test_failed_fetch_warns_and_does_not_raise_or_merge(self):
        self.push_upstream(1)  # origin/master is already ahead locally; a failed fetch must not merge it
        before = self.head()
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "GitHub App authentication failed"))
        with self.assertLogs("bot.safety", "WARNING") as logs:
            self.assertFalse(refresh_docs_clone(self.root, {}, python="/py", runner=runner))
        self.assertIn("exited 1", logs.output[0])
        self.assertNotIn("authentication", logs.output[0])
        self.assertEqual(before, self.head())

    def test_fetch_exception_warns_and_does_not_raise(self):
        for exc in (OSError("boom"), subprocess.TimeoutExpired(["git"], 120)):
            runner = mock.Mock(side_effect=exc)
            with self.assertLogs("bot.safety", "WARNING"):
                self.assertFalse(refresh_docs_clone(self.root, {}, python="/py", runner=runner))

    def test_fast_forward_failure_after_fetch_warns_and_does_not_raise(self):
        (self.clone / "scratch.md").write_text("dirty\n")
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        with self.assertLogs("bot.safety", "WARNING") as logs:
            self.assertFalse(refresh_docs_clone(self.root, {}, python="/py", runner=runner))
        self.assertIn("not clean", logs.output[0])

    def test_configured_roots_are_distinct_and_cover_every_section(self):
        config = {
            "channels": {"C1": {"root": "/a"}, "C2": {"root": "/a"}, "C3": {"name": "no root"}},
            "dm_users": {"U1": {"root": "/b"}},
            "default_channel": {"root": "/c"},
        }
        self.assertEqual([Path("/a").resolve(), Path("/b").resolve(), Path("/c").resolve()],
                         configured_roots(config))
        self.assertEqual([], configured_roots(None))


if __name__ == "__main__":
    unittest.main()
