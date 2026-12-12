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
    GIT_SAFE_OPTIONS,
    SafetyError,
    TOKEN_PERMISSIONS_ENV,
    _check_shared_clone,
    configured_roots,
    docs_fetch_command,
    docs_fetch_env,
    fast_forward_shared_clone,
    git_safe_env,
    refresh_docs_clone,
)

TOKEN_SHAPED = ("TOKEN", "SECRET", "KEY", "PASSWORD", "AWS_", "SLACK", "ANTHROPIC", "OPENAI", "CREDENTIAL")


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


    def test_planted_hooks_never_run(self):
        self.push_upstream(1)
        marker = Path(self.temp.name) / "hook-ran"
        hook = f"#!/bin/sh\ntouch {marker}\n"
        hooks = self.clone / ".git" / "hooks"
        custom = Path(self.temp.name) / "custom-hooks"
        custom.mkdir()
        for directory in (hooks, custom):
            for name in ("post-merge", "reference-transaction", "post-checkout"):
                (directory / name).write_text(hook)
                (directory / name).chmod(0o755)
        git(self.clone, "config", "core.hooksPath", str(custom))
        git(self.clone, "config", "core.fsmonitor", f"touch {marker}; true")
        moved, _ = fast_forward_shared_clone(self.clone)
        self.assertEqual(1, moved)
        self.assertEqual(self.origin(), self.head())
        self.assertFalse(marker.exists())

    def test_git_gets_no_token_bearing_environment(self):
        self.push_upstream(1)
        seen = []
        real_popen = subprocess.Popen

        def recording_popen(command, **kwargs):
            seen.append((command, kwargs.get("env")))
            return real_popen(command, **kwargs)

        secrets = {"SLACK_BOT_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x", "ANTHROPIC_API_KEY": "x",
                   "GH_TOKEN": "x", "OPENAI_API_KEY": "x", "DB_PASSWORD": "x"}
        with mock.patch.dict(os.environ, secrets), \
                mock.patch.object(cargo_chief_safety.subprocess, "Popen", side_effect=recording_popen):
            _check_shared_clone(self.clone, "docs", fast_forward=True)
        self.assertEqual(self.origin(), self.head())
        self.assertTrue(any("merge" in command for command, _ in seen))
        for command, env in seen:
            self.assertEqual(list(GIT_SAFE_OPTIONS), command[1:5])
            self.assertIsNotNone(env)
            self.assertLessEqual(set(env), {"PATH", "HOME", "LANG", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"})
            for key in env:
                self.assertFalse(any(part in key for part in TOKEN_SHAPED), key)

    def test_symlinked_lock_is_refused(self):
        self.push_upstream(1)
        before = self.head()
        target = Path(self.temp.name) / "elsewhere"
        (self.clone / ".git" / DOCS_FF_LOCK_NAME).symlink_to(target)
        with self.assertRaisesRegex(SafetyError, "cannot open the fast-forward lock"):
            fast_forward_shared_clone(self.clone)
        self.assertFalse(target.exists())
        self.assertEqual(before, self.head())


class DocsFetchTest(DocsCloneFixture):
    def setUp(self):
        super().setUp()
        self.root = self.clone.parent
        downscopes = mock.patch.object(cargo_chief_safety, "github_wrapper_downscopes", return_value=True)
        self.downscopes = downscopes.start()
        self.addCleanup(downscopes.stop)

    def test_command_runs_git_fetch_through_the_app_wrapper(self):
        command = docs_fetch_command(self.root, "/py")
        self.assertEqual(
            ["/py", str(self.root / "docs" / "scripts" / "ops" / "with_github_app_token.py"), "--", "git"],
            command[:4],
        )
        self.assertEqual(["-C", str(self.root / "docs"), "fetch", "--quiet", "origin", "master"], command[-6:])
        options = command[4:-6]
        self.assertEqual(list(GIT_SAFE_OPTIONS), options[:4])
        for setting in ("url.https://github.com/.insteadOf=git@github.com:", "protocol.ssh.allow=never",
                        "http.lowSpeedTime=60"):
            self.assertIn(setting, options)

    def test_env_is_minimal_with_a_read_only_token_request(self):
        env = docs_fetch_env({
            "HOME": "/home/agent", "PATH": "/bin", "LANG": "C", "AWS_PROFILE": "prod", "SLACK_BOT_TOKEN": "x",
            "SSH_AUTH_SOCK": "/s", "CARGO_CHIEF_DELEGATION_REQUEST_FILE": "/f", "GH_TOKEN": "x",
        })
        self.assertEqual({"contents": "read"}, json.loads(env.pop(TOKEN_PERMISSIONS_ENV)))
        self.assertEqual(git_safe_env({"HOME": "/home/agent", "PATH": "/bin", "LANG": "C"}), env)
        self.assertEqual({"HOME", "PATH", "LANG", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"}, set(env))

    def test_fetch_is_skipped_when_the_wrapper_does_not_downscope(self):
        self.downscopes.return_value = False
        runner = mock.Mock()
        with self.assertLogs("bot.safety", "WARNING") as logs:
            self.assertFalse(refresh_docs_clone(self.root, {}, python="/py", runner=runner))
        runner.assert_not_called()
        self.downscopes.assert_called_with(self.root)
        self.assertIn("does not downscope", logs.output[0])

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
        self.assertIn("exited 1 (GitHub App authentication failed)", logs.output[0])
        runner.return_value = subprocess.CompletedProcess([], 128, "", "fatal: https://example/secret-path")
        with self.assertLogs("bot.safety", "WARNING") as logs:
            refresh_docs_clone(self.root, {}, python="/py", runner=runner)
        self.assertIn("exited 128", logs.output[0])
        self.assertNotIn("secret-path", logs.output[0])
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

    def test_configured_roots_are_distinct_and_only_from_valid_entries(self):
        def room(root, **extra):
            return {
                "root": root, "permission_mode": "auto", "autonomous_overlay": "agent-kit/modes/autonomous.md",
                "private_escalation_channel": "D1", "backend": "claude", "model": "claude-opus-5-5",
                "effort": "high", "fallback": {"backend": "codex", "model": "gpt-6-sol", "effort": "high"},
                **extra,
            }

        config = {
            "models": ["claude-opus-5-5"],
            "channels": {"C1": room("/a"), "C2": room("/a"), "C3": {"root": "/half-configured"}},
            "dm_users": {"U1": room("/b")},
            "default_channel": room("/c"),
        }
        self.assertEqual([Path("/a").resolve(), Path("/b").resolve(), Path("/c").resolve()],
                         configured_roots(config))
        config["default_channel"] = room("/ignored", review_only=True)
        self.assertNotIn(Path("/ignored").resolve(), configured_roots(config))
        self.assertEqual([], configured_roots(None))

if __name__ == "__main__":
    unittest.main()
