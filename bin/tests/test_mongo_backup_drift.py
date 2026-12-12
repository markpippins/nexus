#!/usr/bin/env python3
"""Hermetic tests for bin/mongo-backup-drift.py and its timer units.

The check answers one question: are the four files under the install dirs the
same bytes as a git ref? Production runs that installed copy, not the checkout,
so a merge alone leaves old logic live. Measured 2026-12-12: the copy was from
2026-11-11 and still had the fail-open coverage gate after the fail-closed fix
had merged.

Each test builds a throwaway git repo (the "ref"), a throwaway install dir and
a throwaway unit dir, so nothing reads the real checkout or ~/.local or
~/.config. The incident post is checked against a local HTTP server.

Run:
  python3 -m pytest bin/tests/test_mongo_backup_drift.py -q
"""

from __future__ import annotations

import datetime
import http.server
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

_GUARD_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_GUARD_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_GUARD_REPO_ROOT))

from host_tool_guard import skip_unless_host_tools  # noqa: E402

pytestmark = skip_unless_host_tools(
    "git", doing="these tests build a throwaway repository for the check to read"
)

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "bin" / "mongo-backup-drift.py"
SERVICE_UNIT = REPO / "config" / "systemd" / "mongo-backup-drift.service"
TIMER_UNIT = REPO / "config" / "systemd" / "mongo-backup-drift.timer"
MISSING_UNIT = REPO / "config" / "systemd" / "mongo-backup-drift-missing.service"
WATCHDOG_SERVICE = REPO / "config" / "systemd" / "mongo-backup-drift-watchdog.service"
WATCHDOG_TIMER = REPO / "config" / "systemd" / "mongo-backup-drift-watchdog.timer"

SCRIPT_BODY = "#!/usr/bin/env bash\nlog() { echo \"$*\"; }\n"
CHECKER_BODY = "#!/usr/bin/env python3\nprint('checker')\n"
GUARD_BODY = "#!/usr/bin/env bash\ndrive_guard_require_dir() { :; }\n"
SERVICE_BODY = "[Service]\nExecStart=%h/.local/lib/nexus/mongo-backup/mongo-backup.sh\n"
TIMER_BODY = "[Timer]\nOnCalendar=*-*-* 04:05:00\n"


class Collector(http.server.BaseHTTPRequestHandler):
    """Records incident posts; answers 201 so the script treats them as sent."""

    posts: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        Collector.posts.append(json.loads(self.rfile.read(length) or b"{}"))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(b'{"id":"00000000-0000-0000-0000-000000000000"}')

    def log_message(self, *args):  # keep the test output clean
        pass


class Drift(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mongodrift-")
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "bin" / "lib").mkdir(parents=True)
        (self.repo / "config" / "systemd").mkdir(parents=True)
        (self.repo / "bin" / "mongo-backup.sh").write_text(SCRIPT_BODY)
        (self.repo / "bin" / "lib" / "drive-guard.sh").write_text(GUARD_BODY)
        (self.repo / "bin" / "mongo-backup-drift.py").write_text(CHECKER_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup.service").write_text(SERVICE_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup.timer").write_text(TIMER_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup-drift.service").write_text(SERVICE_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup-drift.timer").write_text(TIMER_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup-drift-missing.service").write_text(SERVICE_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup-drift-watchdog.service").write_text(SERVICE_BODY)
        (self.repo / "config" / "systemd" / "mongo-backup-drift-watchdog.timer").write_text(TIMER_BODY)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-q", "-m", "fixture")

        # A second commit so HEAD is distinct from the branch point.
        (self.repo / "README").write_text("later\n")
        self.git("add", "-A")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-q", "-m", "later")
        self.head = self.git("rev-parse", "HEAD").strip()

        self.libdir = self.root / "installed"
        self.unitdir = self.root / "units"
        self.statedir = self.root / "state"
        (self.libdir / "lib").mkdir(parents=True)
        self.unitdir.mkdir(parents=True)
        self.install()

        Collector.posts = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.nebula = f"http://127.0.0.1:{self.server.server_port}/api/agent-records"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def git(self, *args):
        out = subprocess.run(["git", "-C", str(self.repo), *args],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def install(self, script=SCRIPT_BODY, guard=GUARD_BODY,
                service=SERVICE_BODY, timer=TIMER_BODY,
                checker=CHECKER_BODY, drift_service=SERVICE_BODY,
                drift_timer=TIMER_BODY, missing=SERVICE_BODY,
                watchdog_service=SERVICE_BODY, watchdog_timer=TIMER_BODY):
        (self.libdir / "mongo-backup.sh").write_text(script)
        (self.libdir / "lib" / "drive-guard.sh").write_text(guard)
        (self.libdir / "mongo-backup-drift.py").write_text(checker)
        (self.unitdir / "mongo-backup.service").write_text(service)
        (self.unitdir / "mongo-backup.timer").write_text(timer)
        (self.unitdir / "mongo-backup-drift.service").write_text(drift_service)
        (self.unitdir / "mongo-backup-drift.timer").write_text(drift_timer)
        (self.unitdir / "mongo-backup-drift-missing.service").write_text(missing)
        (self.unitdir / "mongo-backup-drift-watchdog.service").write_text(watchdog_service)
        (self.unitdir / "mongo-backup-drift-watchdog.timer").write_text(watchdog_timer)

    def run_check(self, *extra, ref="HEAD", env=None):
        args = [sys.executable, str(SCRIPT), "--repo", str(self.repo),
                "--libdir", str(self.libdir), "--unitdir", str(self.unitdir),
                "--state-dir", str(self.statedir), "--ref", ref, *extra]
        full_env = {**__import__("os").environ, "NEBULA_URL": self.nebula}
        full_env.update(env or {})
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=60, env=full_env)

    # -- agreement ---------------------------------------------------------
    def test_matching_copies_report_no_drift(self):
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no drift", r.stdout)
        self.assertIn("current  mongo-backup.sh", r.stdout)
        self.assertIn("current  mongo-backup.service", r.stdout)

    def test_all_ten_installed_files_are_checked(self):
        r = self.run_check("--json")
        files = [f["file"] for f in json.loads(r.stdout)["files"]]
        self.assertEqual(files, ["mongo-backup.sh", "lib/drive-guard.sh",
                                 "mongo-backup-drift.py",
                                 "mongo-backup.service", "mongo-backup.timer",
                                 "mongo-backup-drift.service", "mongo-backup-drift.timer",
                                 "mongo-backup-drift-missing.service",
                                 "mongo-backup-drift-watchdog.service",
                                 "mongo-backup-drift-watchdog.timer"],
                         "the installer writes ten files; all must be compared")

    def test_stale_installed_checker_is_reported(self):
        # The hole this closes: a merged change to the checker that was never
        # reinstalled used to be invisible to the checker itself.
        self.install(checker=CHECKER_BODY + "print('old')\n")
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        statuses = {f["file"]: f["status"] for f in json.loads(r.stdout)["files"]}
        self.assertEqual(statuses["mongo-backup-drift.py"], "drift")

    def test_installed_file_absent_from_the_ref_is_ahead_not_ignored(self):
        # Pre-merge install: the file exists here and not in origin/main.
        (self.libdir / "mongo-backup-drift.py").unlink()
        (self.repo / "bin" / "mongo-backup-drift.py").unlink()
        self.git("add", "-A")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-q", "-m", "drop checker from ref")
        (self.libdir / "mongo-backup-drift.py").write_text(CHECKER_BODY)
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0)
        entry = {f["file"]: f for f in json.loads(r.stdout)["files"]}["mongo-backup-drift.py"]
        self.assertEqual(entry["status"], "unlanded")
        self.assertIsNone(entry["expected_bytes"])

    def test_report_shows_both_install_dirs(self):
        r = self.run_check()
        self.assertIn(f"scripts: {self.libdir}", r.stdout)
        self.assertIn(f"units:   {self.unitdir}", r.stdout)

    # -- drift in each kind of file ---------------------------------------
    def test_changed_installed_script_is_reported(self):
        self.install(script=SCRIPT_BODY + "WARNING=skipped\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DRIFT", r.stdout)
        self.assertIn("mongo-backup.sh", r.stdout)
        self.assertIn("bin/install-mongo-backup.sh", r.stdout,
                      "the report must name the fix")
        # The count has to match what is actually compared: it said "four"
        # after the checker and its units were added to the set.
        self.assertIn("copies all 10 files", r.stdout)

    def test_changed_installed_lib_is_reported(self):
        self.install(guard=GUARD_BODY + "extra() { :; }\n")
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0)
        by_file = {f["file"]: f["status"] for f in json.loads(r.stdout)["files"]}
        self.assertEqual(by_file["lib/drive-guard.sh"], "drift")
        self.assertEqual(by_file["mongo-backup.sh"], "current")

    def test_changed_missing_report_unit_is_reported(self):
        self.install(missing="[Service]\nExecStart=/bin/true\n")
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        statuses = {f["file"]: f["status"] for f in json.loads(r.stdout)["files"]}
        self.assertEqual(statuses["mongo-backup-drift-missing.service"], "drift")

    def test_changed_installed_service_unit_is_reported(self):
        # A merge can change how the job runs (argv, env, timeout) without
        # touching the script. The old unit stays live until it is reinstalled.
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        statuses = {f["file"]: f["status"] for f in data["files"]}
        self.assertEqual(statuses["mongo-backup.service"], "drift")
        self.assertEqual(data["status"], "drift")

    def test_changed_installed_timer_unit_is_reported(self):
        self.install(timer="[Timer]\nOnCalendar=*-*-* 01:00:00\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mongo-backup.timer", r.stdout)
        self.assertIn("DRIFT", r.stdout)

    def test_first_differing_line_is_reported(self):
        self.install(script=SCRIPT_BODY.replace("log()", "log2()"))
        entry = json.loads(self.run_check("--json").stdout)["files"][0]
        self.assertEqual(entry["first_diff_line"], 2)

    def test_extra_trailing_line_counts_as_drift(self):
        # A stale copy that is otherwise identical must not pass: the old
        # fail-open gate was exactly one such block.
        self.install(script=SCRIPT_BODY + "old_gate\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0)
        self.assertIn("DRIFT", r.stdout)

    # -- missing installs --------------------------------------------------
    def test_missing_installed_script_is_reported(self):
        (self.libdir / "mongo-backup.sh").unlink()
        r = self.run_check()
        self.assertEqual(r.returncode, 0)
        self.assertIn("MISSING", r.stdout)
        self.assertIn("not installed", r.stdout)

    def test_missing_installed_unit_is_reported(self):
        (self.unitdir / "mongo-backup.service").unlink()
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        entry = {f["file"]: f for f in json.loads(r.stdout)["files"]}["mongo-backup.service"]
        self.assertEqual(entry["status"], "missing")
        self.assertIsNone(entry["installed_bytes"])

    def test_missing_unit_dir_reports_both_units(self):
        r = self.run_check("--json", )
        self.assertEqual(r.returncode, 0)  # sanity: present units pass
        args = [sys.executable, str(SCRIPT), "--repo", str(self.repo),
                "--libdir", str(self.libdir), "--unitdir", str(self.root / "absent"),
                "--state-dir", str(self.statedir), "--ref", "HEAD", "--json"]
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        statuses = [f["status"] for f in json.loads(r.stdout)["files"]]
        self.assertEqual(statuses, ["current", "current", "current"] + ["missing"] * 7)

    def test_drift_never_reads_as_a_unit_failure(self):
        """The routing guard for THIS unit: it carries
        OnFailure=mongo-backup-drift-missing.service, so any non-zero exit on a
        normal verdict fires the "checker is missing" reporter. Every handled
        drift and every missing installed file must exit 0."""
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        cases = (("--json",), ("--notify",), ("--notify", "--scheduled"),
                 ("--notify", "--scheduled", "--dry-run"))
        for extra in cases:
            r = self.run_check(*extra)
            self.assertEqual(r.returncode, 0, f"{extra}: {r.stdout}{r.stderr}")
        (self.libdir / "mongo-backup.sh").unlink()
        r = self.run_check()
        self.assertEqual(r.returncode, 0, "a missing installed file is still a finding")
        self.assertIn("MISSING", r.stdout)

    # -- tooling failure ---------------------------------------------------
    def test_unknown_ref_is_a_tooling_failure_not_drift(self):
        r = self.run_check(ref="no-such-ref")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("FAIL", r.stderr)

    def test_json_carries_the_compared_commit(self):
        data = json.loads(self.run_check("--json").stdout)
        self.assertEqual(data["status"], "current")
        self.assertEqual(data["commit"], self.head)
        self.assertIn("commit_date", data)

    # -- notification (what the timer uses) --------------------------------
    def test_notify_posts_one_incident_for_new_drift(self):
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        r = self.run_check("--notify", "--scheduled")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(Collector.posts), 1, "one incident per drift episode")
        post = Collector.posts[0]
        self.assertIn("source:mongo-backup-drift", post["tags"])
        self.assertIn("to:sysadmin", post["tags"])
        self.assertIn("mongo-backup.service", post["content"])

    def test_notify_does_not_repeat_the_same_incident(self):
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        self.run_check("--notify", "--scheduled")
        r = self.run_check("--notify", "--scheduled")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(Collector.posts), 1,
                         "a timer every hour must not file the same incident hourly")
        self.assertIn("already reported", r.stdout)

    def test_episode_clears_so_a_later_drift_is_reported_again(self):
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        self.run_check("--notify", "--scheduled")
        self.install()  # fixed
        self.assertEqual(self.run_check("--notify", "--scheduled").returncode, 0)
        self.install(timer="[Timer]\nOnCalendar=*-*-* 09:00:00\n")  # new drift
        self.assertEqual(self.run_check("--notify", "--scheduled").returncode, 0)
        self.assertEqual(len(Collector.posts), 2, "a new episode is a new incident")

    def test_notify_is_silent_when_everything_matches(self):
        self.assertEqual(self.run_check("--notify", "--scheduled").returncode, 0)
        self.assertEqual(Collector.posts, [])

    def test_manual_notify_run_does_not_file_an_incident(self):
        # --notify alone is not permission: a hand run or a drill reports to
        # stdout and the exit code only.
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        r = self.run_check("--notify")
        self.assertEqual(r.returncode, 0, "a handled drift is not a unit failure")
        self.assertEqual(Collector.posts, [], "a manual run must not post")
        self.assertIn("--scheduled is required", r.stderr)
        self.assertFalse((self.statedir / "last-report.json").exists(),
                         "a manual run must not consume the episode state")

    def test_dry_run_posts_nothing_and_writes_no_state(self):
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        r = self.run_check("--notify", "--scheduled", "--dry-run")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(Collector.posts, [])
        self.assertIn("dry run", r.stderr)
        self.assertFalse((self.statedir / "last-report.json").exists())

    def test_dry_run_leaves_an_existing_episode_alone(self):
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        self.run_check("--notify", "--scheduled")
        self.install()  # fixed, but the drill does not clear the state
        self.run_check("--notify", "--scheduled", "--dry-run")
        self.assertTrue((self.statedir / "last-report.json").exists(),
                        "--dry-run must write nothing, including no clear")

    def test_post_failure_fails_the_unit(self):
        # A drift we could not announce is the only drift failure worth a red
        # unit. The verdict (status) is unchanged; the exit code is the signal.
        self.install(service="[Service]\nExecStart=/old/path/mongo-backup.sh\n")
        r = self.run_check("--notify", "--scheduled",
                           env={"NEBULA_URL": "http://127.0.0.1:9/x"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("WARNING", r.stderr)


class Watchdog(unittest.TestCase):
    """A timer that stops firing must report itself, not go quiet."""

    def setUp(self):
        # Reuse the Drift fixture (repo, install dirs, HTTP collector) without
        # inheriting its test methods and running them twice.
        self.case = Drift()
        self.case.setUp()
        self.statedir = self.case.statedir

    def tearDown(self):
        self.case.tearDown()

    def run_check(self, *args, **kwargs):
        return self.case.run_check(*args, **kwargs)

    def heartbeat(self, hours_ago: float):
        self.statedir.mkdir(parents=True, exist_ok=True)
        at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
        (self.statedir / "heartbeat.json").write_text(
            json.dumps({"at": at.isoformat(timespec="seconds"), "status": "drifted"}))

    def run_watchdog(self, *extra, **kwargs):
        return self.run_check("--watchdog", *extra, **kwargs)

    def test_recent_heartbeat_is_healthy(self):
        self.heartbeat(0.5)
        r = self.run_watchdog()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("watchdog: OK", r.stdout)
        self.assertEqual(Collector.posts, [])

    def test_stale_heartbeat_is_reported(self):
        self.heartbeat(5)
        r = self.run_watchdog("--notify", "--scheduled")
        # Exit 0 is the contract: systemd treats non-zero as a unit failure and
        # fires OnFailure=mongo-backup-drift-missing.service, which posts "the
        # checker is missing". A handled stall is an answer, not a crash.
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("stopped firing", r.stdout)
        self.assertEqual(len(Collector.posts), 1)
        self.assertIn("stopped firing", Collector.posts[0]["title"])

    def test_stall_never_reads_as_a_unit_failure(self):
        """The routing guard: only a missing checker may reach the missing
        unit, so a stall must exit 0 in every mode."""
        self.heartbeat(5)
        for extra in (("--notify", "--scheduled", "--dry-run"),
                      ("--notify",),
                      ("--json",),
                      ()):
            r = self.run_watchdog(*extra)
            self.assertEqual(r.returncode, 0, f"{extra}: {r.stdout}{r.stderr}")
        self.assertFalse((self.statedir / "watchdog.json").exists(),
                         "a dry run must leave no marker behind")
        r = self.run_watchdog("--notify", "--scheduled")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(Collector.posts), 1, "the timer run still reports it once")

    def test_failed_post_fails_the_unit(self):
        """Exit 1 is kept for the failure that deserves one: an incident was
        due and could not be posted. A dead nebula is the near case."""
        self.heartbeat(5)
        r = self.run_watchdog("--notify", "--scheduled",
                              env={"NEBULA_URL": "http://127.0.0.1:1/api/agent-records"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("stopped firing", r.stdout)
        self.assertFalse((self.statedir / "watchdog.json").exists(),
                         "a failed post must not be recorded as reported")

    def test_stall_is_reported_once(self):
        self.heartbeat(5)
        self.run_watchdog("--notify", "--scheduled")
        r = self.run_watchdog("--notify", "--scheduled")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(Collector.posts), 1, "a stall must not page every half hour")
        self.assertIn("already reported", r.stdout)

    def test_missing_heartbeat_counts_as_a_stall(self):
        r = self.run_watchdog("--notify", "--scheduled")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("never completed a run", r.stdout)
        self.assertEqual(len(Collector.posts), 1)

    def test_recovery_clears_the_stall_and_a_new_one_reports_again(self):
        self.heartbeat(5)
        self.run_watchdog("--notify", "--scheduled")
        self.heartbeat(0.1)
        self.assertEqual(self.run_watchdog().returncode, 0)
        self.heartbeat(6)
        self.assertEqual(self.run_watchdog("--notify", "--scheduled").returncode, 0)
        self.assertEqual(len(Collector.posts), 2, "a new stall is a new incident")

    def test_manual_watchdog_run_cannot_post(self):
        self.heartbeat(5)
        r = self.run_watchdog("--notify")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(Collector.posts, [])
        self.assertIn("--scheduled is required", r.stderr)

    def test_watchdog_dry_run_posts_nothing_and_writes_nothing(self):
        self.heartbeat(5)
        r = self.run_watchdog("--notify", "--scheduled", "--dry-run")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(Collector.posts, [])
        self.assertFalse((self.statedir / "watchdog.json").exists())

    def test_heartbeat_is_limited_by_max_age(self):
        self.heartbeat(2)
        self.assertEqual(self.run_watchdog("--max-age", "900").returncode, 0,
                         "a stall still exits 0; --json/stdout carries the verdict")
        self.assertEqual(self.run_watchdog("--max-age", "10800").returncode, 0)

    def test_a_normal_check_writes_the_heartbeat(self):
        self.assertFalse((self.statedir / "heartbeat.json").exists())
        self.assertEqual(self.run_check().returncode, 0)
        data = json.loads((self.statedir / "heartbeat.json").read_text())
        self.assertEqual(data["status"], "current")
        self.assertIn("at", data)
        self.assertEqual(self.run_watchdog().returncode, 0,
                         "a run just completed; the watchdog must see it")

    def test_dry_run_does_not_refresh_the_heartbeat(self):
        self.heartbeat(5)
        before = (self.statedir / "heartbeat.json").read_text()
        self.run_check("--dry-run")
        self.assertEqual((self.statedir / "heartbeat.json").read_text(), before,
                         "a drill must not make a stalled timer look alive")


class TimerUnits(unittest.TestCase):
    """The timer is how drift gets reported without anyone remembering to look."""

    def test_service_runs_the_check_with_notify_and_fetch(self):
        body = SERVICE_UNIT.read_text()
        self.assertIn("mongo-backup-drift.py", body)
        self.assertIn("--notify", body)
        self.assertIn("--fetch", body)
        self.assertIn("--scheduled", body,
                      "the timer must mark its run, or nothing can post")
        self.assertIn("Type=oneshot", body)

    def test_drift_unit_keeps_onfailure_for_a_missing_checker_only(self):
        """The route is kept for a start failure (203/EXEC). It stays safe only
        because a drift exits 0, so the unit comment must say so — otherwise the
        next editor restores `exit 1` for drift and re-arms #1208's trap."""
        body = SERVICE_UNIT.read_text()
        self.assertIn("OnFailure=mongo-backup-drift-missing.service", body)
        self.assertIn("Do not reintroduce it", body)
        self.assertIn("203/EXEC", body)

    def test_service_runs_an_installed_copy_not_a_checkout_path(self):
        # A checkout path is absent whenever that checkout sits on another
        # branch or the worktree is removed — the timer then skips or fails
        # exactly when it is needed. The unit must exec the installed copy and
        # name the checkout only as --repo for the git ref.
        execstart = [l for l in SERVICE_UNIT.read_text().splitlines()
                     if l.startswith("ExecStart=")]
        self.assertEqual(len(execstart), 1)
        line = execstart[0]
        self.assertIn("%h/.local/lib/nexus/mongo-backup/mongo-backup-drift.py", line)
        self.assertIn("--repo %h/dev/nexus", line)
        self.assertNotIn("%h/dev/nexus/bin/mongo-backup-drift.py", line)

    def test_service_has_no_existence_condition(self):
        # A ConditionPathExists on the checker made a deleted checker a silent
        # skip: the timer stayed healthy while comparing nothing. Absence must
        # fail the run so OnFailure can report it.
        body = SERVICE_UNIT.read_text()
        directives = [l for l in body.splitlines() if l.startswith("ConditionPathExists=")]
        self.assertEqual(directives, [], "a condition here turns a missing checker into a silent skip")
        self.assertIn("OnFailure=mongo-backup-drift-missing.service", body)

    def test_clean_run_clears_the_missing_marker(self):
        body = SERVICE_UNIT.read_text()
        self.assertIn("ExecStartPost=/bin/rm -f %t/mongo-backup-drift-missing.reported", body,
                      "a restored checker must be able to report again after a reboot-free fix")

    def test_missing_checker_unit_only_fires_when_the_file_is_gone(self):
        body = MISSING_UNIT.read_text()
        self.assertIn("ConditionPathExists=!%h/.local/lib/nexus/mongo-backup/mongo-backup-drift.py", body,
                      "an ordinary drift (rc 1) must not be misreported as a missing checker")

    def test_missing_checker_unit_posts_one_incident_per_boot(self):
        body = MISSING_UNIT.read_text()
        self.assertIn("ConditionPathExists=!%t/mongo-backup-drift-missing.reported", body)
        self.assertIn("ExecStartPost=/usr/bin/touch %t/mongo-backup-drift-missing.reported", body)

    def test_missing_checker_unit_posts_without_any_installed_script(self):
        body = MISSING_UNIT.read_text()
        self.assertIn("ExecStart=/usr/bin/curl ", body)
        self.assertIn("source:mongo-backup-drift", body)
        self.assertIn("to:sysadmin", body)
        execstart = [l for l in body.splitlines() if l.startswith("ExecStart=")]
        self.assertEqual(len(execstart), 1)
        self.assertTrue(execstart[0].startswith("ExecStart=/usr/bin/curl "),
                        "the report must be curl itself, not a script that may be missing")

    def test_timer_is_enabled_and_persistent(self):
        body = TIMER_UNIT.read_text()
        self.assertIn("WantedBy=timers.target", body)
        self.assertIn("Persistent=true", body)
        self.assertIn("OnCalendar=", body)

    def test_watchdog_runs_its_own_schedule(self):
        # A watchdog on the drift timer's own schedule would stop with it.
        body = WATCHDOG_TIMER.read_text()
        self.assertIn("OnCalendar=*-*-* *:47:00", body)
        self.assertIn("Persistent=true", body)
        drift = TIMER_UNIT.read_text()
        self.assertIn("*:17:00", drift)

    def test_watchdog_unit_routes_onfailure_to_the_missing_checker(self):
        """OnFailure is kept for the one case it is for: ExecStart cannot start
        because the checker file is gone. A stall must not reach it, which is
        enforced by the exit code, and said here so nobody adds an `exit 1`
        back for a stall and quietly re-arms the false report."""
        body = WATCHDOG_SERVICE.read_text()
        self.assertIn("OnFailure=mongo-backup-drift-missing.service", body)
        self.assertIn("203/EXEC", body)
        self.assertIn("NOT a failure", body)

    def test_watchdog_service_asks_for_the_check_and_may_post(self):
        body = WATCHDOG_SERVICE.read_text()
        self.assertIn("--watchdog", body)
        self.assertIn("--max-age 10800", body)
        self.assertIn("--notify --scheduled", body)
        self.assertIn("%h/.local/lib/nexus/mongo-backup/mongo-backup-drift.py", body)


if __name__ == "__main__":
    unittest.main()
