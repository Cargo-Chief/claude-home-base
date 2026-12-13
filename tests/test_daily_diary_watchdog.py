"""Runs daily-diary.sh against stubbed tools to check the timeout watchdog escalates and logs truthfully."""

import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "jobs/daily-diary/daily-diary.sh"

CLAUDE_STUBS = {
    # A hung run that ignores TERM; its child sleep inherits the ignore too.
    "ignores_term": "#!/bin/bash\ntrap '' TERM\nsleep 600\n",
    "exits_on_term": "#!/bin/bash\nexec sleep 600\n",
    "finishes": "#!/bin/bash\nexit 0\n",
    # A grandchild that also ignores TERM: only a process-group KILL reaches it.
    "grandchild_ignores_term": "#!/bin/bash\ntrap '' TERM\n/bin/bash -c 'sleep 611'\n",
    # Exits on TERM but leaves a TERM-ignoring child behind.
    "leaves_child_behind": "#!/bin/bash\n(trap '' TERM; exec sleep 612) &\nexec sleep 600\n",
}


def leftover(pattern: str) -> str:
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.strip()


def _write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


@unittest.skipIf(shutil.which("pkill") is None, "pkill is required")
class DiaryWatchdogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="diary-watchdog-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.root = self.tmp / "root"
        self.home_base = self.root / "claude-home-base"
        scripts = self.home / "scripts"
        rendered = SCRIPT.read_text(encoding="utf-8").replace("/Users/YOUR_USERNAME", str(self.home))
        self.script = scripts / "daily-diary.sh"
        _write(self.script, rendered, executable=True)
        _write(scripts / "diary-prompt.md", "author DATE_PLACEHOLDER\n")
        _write(scripts / "diary-review-prompt.md", "review DATE_PLACEHOLDER\n")
        _write(self.home_base / "diary_pipeline.py", "import sys\nif sys.argv[1] == 'prepare':\n    print('/nonexistent-stage')\n")
        _write(self.home_base / "agent_identity.py", "")
        _write(self.home_base / "with_harness_credential.py", "")
        _write(self.home_base / "search/agent_identity_search.sh", "#!/bin/bash\nexit 0\n", executable=True)
        # Stands in for the venv python running with_harness_credential.py: --check passes, else exec the command.
        _write(
            self.home / ".local/share/cargo-chief/home-base-venv/bin/python",
            '#!/bin/bash\n[ "$2" = "--check" ] && exit 0\nshift 2\nexec "$@"\n',
            executable=True,
        )
        (self.home / ".local/share/cargo-chief/identity").mkdir(parents=True)
        self.log = scripts / "diary-cron.log"

    def run_diary(self, claude_mode: str, timeout: int, grace: int, sample: int = 0) -> tuple[int, str, float]:
        _write(self.home / ".local/bin/claude", CLAUDE_STUBS[claude_mode], executable=True)
        env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CARGO_CHIEF_ROOT": str(self.root),
            "CARGO_CHIEF_HOME_BASE_DIR": str(self.home_base),
            "DIARY_TIMEOUT_SECONDS": str(timeout),
            "DIARY_KILL_GRACE_SECONDS": str(grace),
            "DIARY_SAMPLE_SECONDS": str(sample),
        }
        started = time.monotonic()
        result = subprocess.run(
            ["/bin/bash", str(self.script)], env=env, cwd=self.tmp,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60,
        )
        elapsed = time.monotonic() - started
        return result.returncode, self.log.read_text(encoding="utf-8"), elapsed

    def test_process_ignoring_term_is_killed_and_logged_as_killed(self):
        status, log, _ = self.run_diary("ignores_term", timeout=1, grace=2)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: diary author sent TERM after 1s", log)
        self.assertIn("TIMEOUT: diary author killed with KILL after ignoring TERM for 2s", log)
        self.assertNotIn("exited after TERM", log)
        self.assertNotIn("still alive", log)
        self.assertIn("ERROR: diary author exited with status 137", log)
        self.assertNotIn("diary reviewer", log)

    def test_process_exiting_on_term_is_logged_as_exited(self):
        status, log, elapsed = self.run_diary("exits_on_term", timeout=1, grace=5)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: diary author sent TERM after 1s", log)
        self.assertIn("TIMEOUT: diary author exited after TERM", log)
        self.assertNotIn("KILL", log)
        self.assertIn("ERROR: diary author exited with status 143", log)
        self.assertLess(elapsed, 5)

    def test_normal_exit_cancels_the_watchdog(self):
        status, log, elapsed = self.run_diary("finishes", timeout=987, grace=2)
        self.assertEqual(0, status)
        self.assertNotIn("TIMEOUT", log)
        self.assertIn("Diary generation complete.", log)
        self.assertLess(elapsed, 10)
        self.assertEqual("", leftover("^sleep 987$"))

    def test_grandchildren_are_killed_with_the_run(self):
        status, log, _ = self.run_diary("grandchild_ignores_term", timeout=1, grace=2)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: diary author killed with KILL after ignoring TERM for 2s", log)
        self.assertNotIn("left processes", log)
        self.assertEqual("", leftover("^sleep 611$"))

    def test_leftover_children_are_swept_and_logged(self):
        status, log, _ = self.run_diary("leaves_child_behind", timeout=1, grace=3)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: diary author exited after TERM", log)
        self.assertIn("TIMEOUT: diary author left processes behind; killed them with KILL", log)
        self.assertEqual("", leftover("^sleep 612$"))

    def test_hung_index_step_is_killed_and_fails_the_run(self):
        # The indexer can finish its work and then never exit; the job must not wait on it forever.
        _write(self.home_base / "search/agent_identity_search.sh", "#!/bin/bash\nexec sleep 613\n", executable=True)
        status, log, elapsed = self.run_diary("finishes", timeout=1, grace=2)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: private identity index sent TERM after 1s", log)
        self.assertIn("ERROR: private identity indexing failed", log)
        self.assertNotIn("Diary generation complete.", log)
        self.assertLess(elapsed, 15)
        self.assertEqual("", leftover("^sleep 613$"))

    @unittest.skipIf(shutil.which("sample") is None, "macOS sample is required")
    def test_timeout_records_a_stack_sample_before_killing(self):
        status, log, _ = self.run_diary("exits_on_term", timeout=1, grace=2, sample=1)
        self.assertEqual(1, status)
        self.assertIn("TIMEOUT: diary author stack samples of", log)
        self.assertLess(log.index("stack samples of"), log.index("sent TERM"))
        stacks = list((self.home / "scripts").glob("diary-stacks-*-diary-author.txt"))
        self.assertEqual(1, len(stacks))
        self.assertIn("=== pid", stacks[0].read_text(encoding="utf-8"))
        self.assertEqual([], list((self.home / "scripts").glob("diary-stacks-*.txt.*")))

    def test_rejects_out_of_range_sample_seconds(self):
        for value in ("-1", "08", "31", "soon"):
            env = {
                "PATH": "/usr/bin:/bin", "CARGO_CHIEF_ROOT": str(self.root),
                "CARGO_CHIEF_HOME_BASE_DIR": str(self.home_base), "DIARY_SAMPLE_SECONDS": value,
            }
            result = subprocess.run(
                ["/bin/bash", str(self.script)], env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(2, result.returncode, value)
            self.assertIn("from 0 to 30", result.stderr, value)

    def test_rejects_non_numeric_timeouts(self):
        _write(self.home / ".local/bin/claude", CLAUDE_STUBS["finishes"], executable=True)
        env = {
            "PATH": "/usr/bin:/bin", "CARGO_CHIEF_ROOT": str(self.root),
            "CARGO_CHIEF_HOME_BASE_DIR": str(self.home_base), "DIARY_KILL_GRACE_SECONDS": "soon",
        }
        result = subprocess.run(
            ["/bin/bash", str(self.script)], env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("positive integers", result.stderr)


if __name__ == "__main__":
    unittest.main()
