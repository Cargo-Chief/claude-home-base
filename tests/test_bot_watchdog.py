import importlib.util
import json
import logging
import pwd
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path


ROOT = Path(__file__).parents[1]
JOB = ROOT / "jobs/bot-watchdog"
_spec = importlib.util.spec_from_file_location("bot_watchdog", JOB / "bot_watchdog.py")
bw = importlib.util.module_from_spec(_spec)
sys.modules["bot_watchdog"] = bw
_spec.loader.exec_module(bw)
bw.logger.addHandler(logging.NullHandler())
bw.logger.propagate = False

NOW = 1_800_000_000.0
RUNNING_OUTPUT = "system/com.cargochief.ned = {\n\tactive count = 1\n\tstate = running\n\tpid = 4242\n}\n"
DOWN_OUTPUT = "system/com.cargochief.ned = {\n\tactive count = 0\n\tstate = not running\n}\n"


class FakeLaunchd:
    """Stands in for subprocess.run: replays scripted `launchctl print` results and records calls."""

    def __init__(self, prints, kickstart_rc=0, alert_rc=0):
        self.prints = list(prints)
        self.kickstart_rc = kickstart_rc
        self.alert_rc = alert_rc
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        if args[:2] == [bw.LAUNCHCTL, "print"]:
            rc, out = self.prints.pop(0) if len(self.prints) > 1 else self.prints[0]
            return subprocess.CompletedProcess(args, rc, out, "")
        if args[:2] == [bw.LAUNCHCTL, "kickstart"]:
            return subprocess.CompletedProcess(args, self.kickstart_rc, "", "")
        return subprocess.CompletedProcess(args, self.alert_rc, "", "")

    def commands(self, verb):
        return [args for args, _ in self.calls if args[:2] == [bw.LAUNCHCTL, verb]]

    def alerts(self):
        return [(args, kw) for args, kw in self.calls if args[0] != bw.LAUNCHCTL]


RUNNING = (0, RUNNING_OUTPUT)
DOWN = (0, DOWN_OUTPUT)
UNLOADED = (bw.SERVICE_NOT_FOUND, "")


class BotWatchdogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        alert_python = self.tmp / "venv-python"
        bot = self.tmp / "bot.py"
        alert_python.write_text("")
        bot.write_text("")
        self.cfg = bw.Config(
            agent="ned", label="com.cargochief.ned", domain="system",
            state_dir=self.tmp / "state", log_dir=self.tmp / "logs",
            alert_command=[str(alert_python), str(bot), "--request-reboot-status"],
            agent_home=self.tmp, root=self.tmp, agent_uid=501, agent_gid=20,
            max_kickstarts=6, alert_cooldown=3600, recheck_seconds=4, tick_ceiling=150,
        )
        self.escalations = []
        self.clock = [NOW]

    def deps(self, fake, euid=0):
        return bw.Deps(
            run=fake, sleep=lambda _s: None, now=lambda: self.clock[0],
            euid=lambda: euid, escalate=self.escalations.append,
        )

    def state(self, **changes):
        state = bw.fresh_state(bw.local_day(NOW))
        state.update(changes)
        return state

    def test_running_service_is_left_alone(self):
        fake = FakeLaunchd([RUNNING])
        state = self.state()
        self.assertEqual("running", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual([], fake.commands("kickstart"))
        self.assertEqual([], fake.alerts())
        self.assertEqual(0, state["kickstarts"])
        self.assertEqual(["/bin/launchctl", "print", "system/com.cargochief.ned"], fake.commands("print")[0])

    def test_running_service_closes_an_open_incident(self):
        fake = FakeLaunchd([RUNNING])
        state = self.state(incident={"since": NOW - 600, "alerted": True})
        bw.tick(self.cfg, self.deps(fake), state)
        self.assertIsNone(state["incident"])

    def test_missing_pid_is_kickstarted_without_k(self):
        fake = FakeLaunchd([DOWN, DOWN, RUNNING])
        state = self.state()
        self.assertEqual("revived", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual([["/bin/launchctl", "kickstart", "system/com.cargochief.ned"]], fake.commands("kickstart"))
        self.assertEqual(1, state["kickstarts"])
        self.assertIsNone(state["incident"])
        self.assertEqual([], fake.alerts())

    def test_kickstart_counts_before_it_runs(self):
        fake = FakeLaunchd([DOWN, RUNNING])
        bw.tick(self.cfg, self.deps(fake), self.state(kickstarts=2))
        saved = json.loads(self.cfg.state_file.read_text())
        self.assertEqual(3, saved["kickstarts"])

    def test_failed_revive_alerts_once_as_the_agent(self):
        fake = FakeLaunchd([DOWN])
        state = self.state()
        self.assertEqual("alerted", bw.tick(self.cfg, self.deps(fake), state))
        alerts = fake.alerts()
        self.assertEqual(1, len(alerts))
        args, kwargs = alerts[0]
        self.assertEqual("--request-reboot-status", args[-1])
        self.assertEqual((501, 20, []), (kwargs["user"], kwargs["group"], kwargs["extra_groups"]))
        self.assertEqual(str(self.tmp), kwargs["env"]["HOME"])
        self.assertIn("timeout", kwargs)
        self.assertIn("kickstart did not bring the service back; status posted", self.escalations[0])
        self.assertTrue(state["incident"]["alerted"])
        # The same incident on the next tick does not alert again.
        self.clock[0] += 7200
        bw.tick(self.cfg, self.deps(fake), state)
        self.assertEqual(1, len(fake.alerts()))

    def test_cap_reached_alerts_without_kickstart(self):
        fake = FakeLaunchd([DOWN])
        state = self.state(kickstarts=6)
        self.assertEqual("alerted", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual([], fake.commands("kickstart"))
        self.assertEqual(1, len(fake.alerts()))
        self.assertIn("daily kickstart cap of 6", self.escalations[0])

    def test_cap_resets_on_a_new_day(self):
        fake = FakeLaunchd([DOWN, RUNNING])
        state = self.state(day="2000-01-01", kickstarts=6)
        self.assertEqual("revived", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual(1, state["kickstarts"])

    def test_cooldown_holds_a_new_incidents_alert(self):
        fake = FakeLaunchd([DOWN])
        state = self.state(kickstarts=6, last_alert_at=NOW - 60)
        self.assertEqual("cooldown", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual([], fake.alerts())
        self.assertFalse(state["incident"]["alerted"])
        # Once the cooldown passes, the still-open incident alerts.
        self.clock[0] = NOW + 3600
        self.assertEqual("alerted", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual(1, len(fake.alerts()))

    def test_failed_delivery_is_escalated_to_the_file(self):
        fake = FakeLaunchd([DOWN], alert_rc=1)
        state = self.state(kickstarts=6)
        self.assertEqual("escalated", bw.tick(self.cfg, self.deps(fake), state))
        self.assertIn("STATUS NOT POSTED", self.escalations[0])
        self.assertTrue(state["incident"]["alerted"])

    def test_missing_alert_command_is_escalated(self):
        fake = FakeLaunchd([DOWN])

        def run(args, **kwargs):
            if args[0] != bw.LAUNCHCTL:
                raise FileNotFoundError(args[0])
            return fake(args, **kwargs)

        self.assertEqual("escalated", bw.tick(self.cfg, self.deps(run), self.state(kickstarts=6)))
        self.assertIn("STATUS NOT POSTED", self.escalations[0])

    def test_alert_never_chdirs_into_the_agent_controlled_root(self):
        self.cfg.root = self.tmp / "agent-chosen-root"
        fake = FakeLaunchd([DOWN])
        bw.tick(self.cfg, self.deps(fake), self.state(kickstarts=6))
        _, kwargs = fake.alerts()[0]
        self.assertEqual(str(self.cfg.agent_home), kwargs["cwd"])

    def test_alert_from_another_non_root_user_is_refused(self):
        fake = FakeLaunchd([DOWN])
        bw.tick(self.cfg, self.deps(fake, euid=777), self.state(kickstarts=6))
        self.assertEqual([], fake.alerts())
        self.assertIn("STATUS NOT POSTED", self.escalations[0])

    def test_unloaded_service_alerts_without_kickstart(self):
        fake = FakeLaunchd([UNLOADED])
        self.assertEqual("alerted", bw.tick(self.cfg, self.deps(fake), self.state()))
        self.assertEqual([], fake.commands("kickstart"))
        self.assertIn("not loaded", self.escalations[0])

    def test_launchctl_failure_does_nothing(self):
        fake = FakeLaunchd([(5, "")])
        state = self.state()
        self.assertEqual("unknown", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual([], fake.commands("kickstart"))
        self.assertIsNone(state["incident"])
        self.assertEqual(1, state["unknown_ticks"])

    def test_persistent_launchctl_failure_alerts_once(self):
        fake = FakeLaunchd([(5, "")])
        state = self.state()
        outcomes = [bw.tick(self.cfg, self.deps(fake), state) for _ in range(4)]
        self.assertEqual(["unknown", "unknown", "alerted", "already_alerted"], outcomes)
        self.assertEqual([], fake.commands("kickstart"))
        self.assertIn("launchctl could not report the service for 3 ticks", self.escalations[0])
        # A known status resets the streak.
        fake.prints = [RUNNING]
        bw.tick(self.cfg, self.deps(fake), state)
        self.assertEqual(0, state["unknown_ticks"])
        self.assertIsNone(state["incident"])

    def test_unknown_recheck_after_kickstart_is_not_a_failed_revive(self):
        fake = FakeLaunchd([DOWN, (5, "")])
        state = self.state()
        self.assertEqual("unknown", bw.tick(self.cfg, self.deps(fake), state))
        self.assertEqual(1, len(fake.commands("kickstart")))
        self.assertEqual([], fake.alerts())
        self.assertEqual([], self.escalations)

    def test_recheck_window_is_bounded_by_wall_clock(self):
        clock = [0.0]
        fake = FakeLaunchd([DOWN])

        def slow_run(args, **kwargs):
            clock[0] += 10
            return fake(args, **kwargs)

        deps = self.deps(slow_run)
        deps.monotonic = lambda: clock[0]
        self.cfg.recheck_seconds = 20
        bw.tick(self.cfg, deps, self.state())
        # Probe, kickstart, then rechecks only until the 20 s window is spent.
        self.assertLessEqual(len(fake.commands("print")), 3)

    def test_launchctl_timeout_does_nothing(self):
        def hangs(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        state = self.state()
        self.assertEqual("unknown", bw.tick(self.cfg, self.deps(hangs), state))

    def test_dry_run_neither_kickstarts_nor_alerts(self):
        self.cfg.dry_run = True
        fake = FakeLaunchd([DOWN])
        self.assertEqual("dry_run", bw.tick(self.cfg, self.deps(fake), self.state()))
        self.assertEqual([], fake.commands("kickstart"))
        self.assertEqual([], fake.alerts())

    def test_missing_state_file_starts_fresh(self):
        state = bw.load_state(self.tmp / "absent.json", "2027-01-01")
        self.assertEqual(bw.fresh_state("2027-01-01"), state)

    def test_corrupt_state_file_starts_fresh(self):
        path = self.tmp / "state.json"
        for body in ("{not json", "[1, 2]", '{"day": "2027-01-01", "kickstarts": "lots", "incident": 7}'):
            with self.subTest(body=body):
                path.write_text(body)
                self.assertEqual(bw.fresh_state("2027-01-01"), bw.load_state(path, "2027-01-01"))

    def test_state_round_trips_atomically(self):
        path = self.cfg.state_file
        state = self.state(kickstarts=3, incident={"since": NOW, "alerted": True}, last_alert_at=NOW)
        bw.save_state(path, state)
        self.assertEqual(state, bw.load_state(path, bw.local_day(NOW)))
        self.assertEqual(["state.json"], sorted(p.name for p in path.parent.iterdir()))

    def test_held_lock_skips_the_tick(self):
        held = bw.acquire_lock(self.cfg.lock_file)
        self.addCleanup(held.close)
        fake = FakeLaunchd([DOWN])
        self.assertEqual(0, bw.run_once(self.cfg, self.deps(fake)))
        self.assertEqual([], fake.calls)

    def test_run_once_saves_state(self):
        fake = FakeLaunchd([DOWN, RUNNING])
        self.assertEqual(0, bw.run_once(self.cfg, self.deps(fake)))
        self.assertEqual(1, json.loads(self.cfg.state_file.read_text())["kickstarts"])
        released = bw.acquire_lock(self.cfg.lock_file)
        self.assertIsNotNone(released)
        released.close()

    def test_tick_ceiling_abandons_a_stuck_tick(self):
        self.cfg.tick_ceiling = 1

        def stuck(args, **kwargs):
            time.sleep(5)
            return subprocess.CompletedProcess(args, 0, RUNNING_OUTPUT, "")

        started = time.monotonic()
        self.assertEqual(1, bw.run_once(self.cfg, self.deps(stuck)))
        self.assertLess(time.monotonic() - started, 4)
        self.assertIn("tick abandoned after 1s", self.escalations[0])

    def test_plist_runs_the_root_owned_copy_every_five_minutes(self):
        job = plistlib.loads((JOB / "com.cargo-chief.bot-watchdog.daemon.plist").read_bytes())
        self.assertEqual(300, job["StartInterval"])
        self.assertNotIn("UserName", job)
        self.assertNotIn("KeepAlive", job)
        self.assertEqual(["/usr/bin/python3", "-I", "/usr/local/libexec/cargo-chief/bot_watchdog.py"], job["ProgramArguments"][:3])
        self.assertIn("BOT_LABEL_PLACEHOLDER", job["ProgramArguments"])

    def test_config_derives_paths_from_the_agent_account(self):
        me = pwd.getpwuid(os.getuid())
        cfg = bw.build_config(["--agent", me.pw_name, "--label", f"com.cargochief.{me.pw_name}"])
        self.assertEqual(f"system/com.cargochief.{me.pw_name}", cfg.target)
        self.assertEqual(Path(me.pw_dir) / "Code/cargo_chief", cfg.root)
        self.assertEqual(
            [str(Path(me.pw_dir) / ".local/share/cargo-chief/home-base-venv/bin/python"),
             str(Path(me.pw_dir) / "Code/cargo_chief/claude-home-base/bot.py"), "--request-reboot-status"],
            cfg.alert_command,
        )
        self.assertEqual((me.pw_uid, me.pw_gid), (cfg.agent_uid, cfg.agent_gid))
        self.assertEqual(6, cfg.max_kickstarts)

    def test_config_rejects_unsafe_arguments(self):
        me = pwd.getpwuid(os.getuid()).pw_name
        for argv in (
            ["--agent", me, "--label", "com.x;rm"],
            ["--agent", me, "--label", "com.x", "--domain", "pid/1"],
            ["--agent", me, "--label", "com.x", "--max-kickstarts", "0"],
            ["--agent", me, "--label", "com.x", "--tick-ceiling", "30"],
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                with open(os.devnull, "w") as devnull, unittest.mock.patch("sys.stderr", devnull):
                    bw.build_config(argv)

    def test_script_never_kills(self):
        source = (JOB / "bot_watchdog.py").read_text(encoding="utf-8")
        self.assertNotIn("os.kill", source)
        self.assertNotIn('"-k"', source)
        self.assertNotIn("bootout", source)


if __name__ == "__main__":
    unittest.main()
