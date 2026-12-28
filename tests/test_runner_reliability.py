"""The ways the scheduled jobs have died without anyone hearing about it.

Shell scripts are run for real in throwaway repos with a stubbed `claude`, so nothing
here touches the network, Slack or the real picks.
"""
import datetime as dt
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
import check_heartbeat as hb  # noqa: E402

UNAME = subprocess.run(["uname", "-s"], capture_output=True, text=True).stdout.strip()


def _exe(path, body):
    path.write_text(body)
    path.chmod(0o755)


class Sandbox(unittest.TestCase):
    """origin.git plus a checkout `a` holding the real scripts and a stub tracker."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.env = dict(
            os.environ, HOME=str(self.tmp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.com", PATH=f"{self.bin}:{os.environ['PATH']}")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.git(self.tmp, "clone", "-q", "origin.git", "a")
        self.a = self.tmp / "a"
        self.git(self.a, "checkout", "-q", "-B", "main")
        (self.a / "scripts").mkdir()
        for name in ("run-daily-picks.sh", "session-pull.sh", "session-health-check.sh",
                     "capture-closes.sh", "check_heartbeat.py"):
            shutil.copy(SCRIPTS / name, self.a / "scripts" / name)
        (self.a / "scripts" / "runner-host").write_text(f"# comment\n{UNAME}\n")
        shutil.copy(REPO / ".gitignore", self.a / ".gitignore")
        bt = self.a / ".agents" / "skills" / "bet-tracker"
        bt.mkdir(parents=True)
        for name in ("bettingpros.py", "tracker.py", "v3_scan.py"):
            (bt / name).write_text("print('stub')\n")
        (bt / "picks.json").write_text("[]\n")
        self.git(self.a, "add", "-A")
        self.git(self.a, "commit", "-q", "-m", "base")
        self.git(self.a, "push", "-q", "-u", "origin", "main")
        # No real notifications from tests; record them instead.
        _exe(self.bin / "osascript", f'#!/bin/bash\necho "$@" >> {self.tmp}/notified\n')
        _exe(self.bin / "claude", f'#!/bin/bash\necho "key=${{ANTHROPIC_API_KEY:-none}}" >> {self.tmp}/claude-ran\n')

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_script(self, name, *args, **env):
        return subprocess.run(["bash", str(self.a / "scripts" / name), *args], cwd=self.a,
                              env=dict(self.env, **env), capture_output=True, text=True, timeout=60)

    @property
    def claude_ran(self):
        return (self.tmp / "claude-ran").exists()


class TestDailyRun(Sandbox):
    def daily(self, **env):
        return self.run_script("run-daily-picks.sh", FORCE_RUN="1", **env)

    def test_a_finished_run_pushes_its_heartbeat_and_later_starts_skip(self):
        r = self.daily(ANTHROPIC_API_KEY="sk-stale")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.tmp / "claude-ran").read_text(), "key=none\n",
                         "the run must use the stored login, never an API key")
        pushed = self.git(self.tmp / "origin.git", "show", "main:scripts/.last-run-status.json")
        self.assertEqual(json.loads(pushed)["date"], dt.datetime.now(hb.AZ).date().isoformat())
        again = self.daily()
        self.assertIn("Already ran", again.stdout)
        self.assertEqual((self.tmp / "claude-ran").read_text().count("key="), 1)

    def test_heartbeat_still_lands_when_github_moved_during_the_run(self):
        _exe(self.bin / "claude",
             f"#!/bin/bash\ncd {self.tmp} && git clone -q origin.git b && cd b && echo x > x "
             "&& git add x && git commit -q -m other && git push -q origin main\n")
        r = self.daily()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("heartbeat", self.git(self.tmp / "origin.git", "log", "-1", "--format=%s", "main"))
        self.assertFalse((self.a / "scripts" / ".LAST-RUN-FAILED").exists())

    def test_a_failed_run_alerts_and_is_retried_not_marked_done(self):
        _exe(self.bin / "claude", "#!/bin/bash\necho 'Credit balance is too low'; exit 1\n")
        r = self.daily()
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue((self.a / "scripts" / ".LAST-RUN-FAILED").exists())
        self.assertFalse((self.a / "scripts" / ".last-run-date").exists())
        if UNAME == "Darwin":
            self.assertIn("FAILED", (self.tmp / "notified").read_text())

    def feed_that_fails(self, times):
        (self.a / ".agents/skills/bet-tracker/bettingpros.py").write_text(
            "import pathlib, sys\n"
            f"log = pathlib.Path({str(self.tmp / 'asked')!r})\n"
            "n = len(log.read_text()) if log.exists() else 0\n"
            "log.write_text('x' * (n + 1))\n"
            f"if n < {times}: sys.exit('no route to host')\n")

    def test_a_feed_that_answers_late_does_not_cost_the_day(self):
        self.feed_that_fails(4)
        r = self.daily(FEED_RETRY_SEC="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.claude_ran)

    def test_a_dead_feed_still_fails_and_the_log_says_why(self):
        self.feed_that_fails(999)
        r = self.daily(FEED_RETRY_SEC="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.claude_ran)
        self.assertIn("no route to host", (self.a / "scripts/.run-daily-picks.log").read_text())

    def test_another_machine_stands_down(self):
        (self.a / "scripts" / "runner-host").write_text("SomeOtherOS\n")
        for script in ("run-daily-picks.sh", "capture-closes.sh"):
            with self.subTest(script=script):
                r = self.run_script(script, FORCE_RUN="1")
                self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.claude_ran)

    def test_the_job_moving_away_in_the_morning_pull_stops_the_run(self):
        self.git(self.tmp, "clone", "-q", "origin.git", "b")
        (self.tmp / "b" / "scripts" / "runner-host").write_text("SomeOtherOS\n")
        self.git(self.tmp / "b", "commit", "-qam", "move")
        self.git(self.tmp / "b", "push", "-q", "origin", "main")
        self.assertEqual(self.daily().returncode, 0)
        self.assertFalse(self.claude_ran)

    def test_a_checkout_left_on_a_feature_branch_goes_back_to_main(self):
        self.git(self.a, "checkout", "-q", "-b", "feat/x")
        r = self.daily()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git(self.a, "symbolic-ref", "--short", "HEAD"), "main")

    def test_a_late_night_wake_does_not_start_a_run(self):
        real = shutil.which("date")
        _exe(self.bin / "date", f'#!/bin/bash\nif [ "$1" = "+%H" ]; then echo 23; else {real} "$@"; fi\n')
        r = self.run_script("run-daily-picks.sh")
        self.assertIn("Outside", r.stdout)
        self.assertFalse(self.claude_ran)

    def test_run_with_timeout_kills_a_hung_command(self):
        text = (SCRIPTS / "run-daily-picks.sh").read_text()
        start = text.index("run_with_timeout() {")
        fn = text[start:text.index("\n}\n", start) + 3]
        r = subprocess.run(["bash", "-c", fn + "run_with_timeout 1 sleep 30"],
                           capture_output=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('run_with_timeout 5400 claude -p "$PROMPT"', text)


class TestSessionStart(Sandbox):
    def _advance_origin(self):
        self.git(self.tmp, "clone", "-q", "origin.git", "b")
        (self.tmp / "b" / "new.txt").write_text("x")
        self.git(self.tmp / "b", "add", "-A")
        self.git(self.tmp / "b", "commit", "-q", "-m", "new")
        self.git(self.tmp / "b", "push", "-q", "origin", "main")

    def test_pull_works_with_a_crowded_fetch_head_and_dirty_tree(self):
        # Two sessions fetching at once leave two merge lines in FETCH_HEAD, which is what
        # `git pull --rebase` died on: "Cannot rebase onto multiple branches".
        self._advance_origin()
        sha = self.git(self.a, "rev-parse", "HEAD")
        (self.a / ".git" / "FETCH_HEAD").write_text(f"{sha}\t\tbranch 'main' of x\n" * 2)
        picks = self.a / ".agents/skills/bet-tracker/picks.json"
        picks.write_text("[ ]\n")
        r = self.run_script("session-pull.sh")
        self.assertIn("updated: 1", r.stdout)
        self.assertTrue((self.a / "new.txt").exists())
        self.assertEqual(picks.read_text(), "[ ]\n")

    def test_a_conflict_is_reported_and_leaves_no_rebase_behind(self):
        self._advance_origin()
        (self.a / "new.txt").write_text("mine")
        self.git(self.a, "add", "-A")
        self.git(self.a, "commit", "-q", "-m", "mine")
        self.assertIn("FAILED", self.run_script("session-pull.sh").stdout)
        self.assertEqual(self.git(self.a, "symbolic-ref", "--short", "HEAD"), "main")

    def test_health_check_reads_the_date_not_the_file_time(self):
        # A freshly pulled file with an old date inside: the Dec 20-27 outage.
        (self.a / "scripts" / ".last-run-status.json").write_text('{"date":"2026-01-01"}')
        self.assertIn("last finished", self.run_script("session-health-check.sh").stdout)
        today = dt.datetime.now(hb.AZ).date().isoformat()
        (self.a / "scripts" / ".last-run-status.json").write_text(json.dumps({"date": today}))
        self.assertNotIn("last finished", self.run_script("session-health-check.sh").stdout)


class TestHeartbeat(unittest.TestCase):
    def test_alarm_fires_on_day_two_then_weekly(self):
        self.assertEqual([d for d in range(20) if hb.alarm_due(d)], [2, 9, 16])
        self.assertTrue(hb.alarm_due(None))

    def test_unreadable_status_is_an_outage(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "s.json"
            for body in (None, "", "{}", "[]", '{"date":"nope"}'):
                if body is not None:
                    p.write_text(body)
                with self.subTest(body=body):
                    self.assertIsNone(hb.age_days(p, dt.date(2026, 12, 27)))


    def test_closes_that_stop_arriving_raise_the_alarm(self):
        today = dt.date(2026, 12, 14)                                   # a Monday
        def rows(n, closed, date="2026-12-10"):
            return {"observations": [{"scan_date": date, "close": {"x": 1} if i < closed else None}
                                     for i in range(n)]}
        with tempfile.TemporaryDirectory() as t:
            obs, status = Path(t) / "o.json", Path(t) / "s.json"
            def missing(data):
                obs.write_text(json.dumps(data))
                return hb.closes_missing(obs, today)
            self.assertEqual(missing(rows(20, 1)), (1, 20))
            self.assertIsNone(missing(rows(20, 15)))
            self.assertIsNone(missing(rows(4, 0)))                      # too few to judge
            self.assertIsNone(missing(rows(20, 0, date="2026-12-13")))  # not filled in yet
            self.assertIsNone(hb.closes_missing(Path(t) / "absent.json", today))
            obs.write_text(json.dumps(rows(20, 1)))
            for day, code in ((14, 1), (15, 0)):                        # Monday, then Tuesday
                status.write_text(json.dumps({"date": f"2026-12-{day}"}))
                self.assertEqual(hb.main(["--alarm", "--status", str(status), "--observations",
                                          str(obs), "--today", f"2026-12-{day}"]), code)


class TestInstalledFiles(unittest.TestCase):
    def test_launchd_jobs_keep_the_mac_awake_and_run_existing_scripts(self):
        plists = sorted((SCRIPTS / "launchd").glob("*.plist"))
        self.assertEqual(len(plists), 2)
        for p in plists:
            d = plistlib.loads(p.read_bytes())
            with self.subTest(p=p.name):
                self.assertEqual(d["Label"], p.stem)
                self.assertEqual(d["ProgramArguments"][0], "/usr/bin/caffeinate")
                self.assertTrue((SCRIPTS / Path(d["ProgramArguments"][-1]).name).exists())
                self.assertIn(".npm-global/bin", d["EnvironmentVariables"]["PATH"])

    def test_heartbeat_file_is_not_ignored(self):
        r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "--no-index",
                            "scripts/.last-run-status.json"])
        self.assertEqual(r.returncode, 1)

    def test_scripts_do_not_use_commands_macos_lacks(self):
        for p in SCRIPTS.glob("*.sh"):
            code = "\n".join(l for l in p.read_text().splitlines() if not l.lstrip().startswith("#"))
            with self.subTest(p=p.name):
                self.assertNotRegex(code, r"(^|[\s(;&|])(flock|timeout|gtimeout) ")


if __name__ == "__main__":
    unittest.main()
