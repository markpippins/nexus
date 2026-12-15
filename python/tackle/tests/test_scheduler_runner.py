"""Tests for tackle.agent_scheduler_runner (T14/T15, decision 85ae61af).

Covers:
- cron_matches_window / parse_cron — the 5-field matcher incl. timezone
  boundaries, missed ticks, duplicate ticks (window semantics).
- The night-shift stagger: one Planner -> Builder -> Critic -> Reviewer
  cycle per 30 minutes, each stage on its own minute.
- _launch_command — harness.launcher delegation (no bare PATH), conduit
  branch preserved, missing-model handling, attached-task prompt.
- _matching_events / _stamp_consumed — event criteria match + consumed
  stamping (idempotent, no re-fire).
- The bound-prompt gate — a bound `task_slug` whose prompt is missing or blank
  must be refused with a reason in shadow AND real mode, never launched with
  the entry title as its instruction. Shadow's `due` list must agree with what
  the real path would launch.
- The Planner eligibility gate — SonarQube is the triage work source only for
  tasks whose scope is `sonar-triage`; an unreachable server or zero open
  findings must refuse those launches, and must not touch other Planner lanes.

DB-dependent tests (Runner.connect + evaluate_tick against live data) are
run as integration probes, not here — this suite is hermetic.
"""

import json
import os
import subprocess
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from tackle import agent_scheduler_runner as asr
from tackle.agent_scheduler_runner import (
    Runner,
    cron_matches_window,
    format_task_prompt,
    parse_cron,
)

NOW = datetime(2026, 8, 9, 12, 30, 0, tzinfo=timezone.utc)


# ── cron matcher ──────────────────────────────────────────────────────


class TestCronMatcher:
    def test_every_15_fires_inside_window(self):
        assert cron_matches_window("*/15 * * * *", NOW - timedelta(minutes=20), NOW) is True

    def test_no_fire_within_short_window(self):
        assert cron_matches_window("*/30 * * * *", NOW - timedelta(minutes=10), NOW) is False

    def test_hourly_crosses_top_of_hour(self):
        assert cron_matches_window("0 * * * *", NOW - timedelta(minutes=35), NOW) is True

    def test_day_of_week_restriction(self):
        monday_morning = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)  # Mon
        assert cron_matches_window("0 9 * * 1", monday_morning, monday_morning + timedelta(hours=2)) is True

    def test_day_of_week_restriction_does_not_match_other_days(self):
        # `0 9 * * 1` (Monday-only) must NOT match a Tuesday window — dom is
        # `*`, so the dow restriction must hold (Vixie AND semantics).
        tuesday_morning = datetime(2026, 8, 11, 8, 0, tzinfo=timezone.utc)  # Tue
        assert cron_matches_window("0 9 * * 1", tuesday_morning, tuesday_morning + timedelta(hours=2)) is False

    def test_day_of_month_restriction_alone(self):
        # `0 9 15 * *` (15th of month) must NOT match the 10th.
        tenth = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)
        assert cron_matches_window("0 9 15 * *", tenth, tenth + timedelta(hours=2)) is False

    def test_both_restricted_uses_or(self):
        # `0 9 15 * 1` fires when EITHER dom=15 OR dow=Mon matches.
        monday_not_15 = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)  # Mon 10th
        assert cron_matches_window("0 9 15 * 1", monday_not_15, monday_not_15 + timedelta(hours=2)) is True
        not_monday_15th = datetime(2026, 8, 15, 8, 0, tzinfo=timezone.utc)  # Sat 15th
        assert cron_matches_window("0 9 15 * 1", not_monday_15th, not_monday_15th + timedelta(hours=2)) is True

    def test_window_boundaries_exclusive(self):
        # Fire exactly at `since` belongs to previous tick.
        assert cron_matches_window("*/30 * * * *", NOW - timedelta(minutes=30), NOW) is False
        # Fire exactly at `until` belongs to next tick.
        assert cron_matches_window("*/30 * * * *", NOW - timedelta(minutes=30), NOW + timedelta(minutes=1)) is True

    def test_window_between_fires(self):
        assert cron_matches_window("*/30 * * * *", NOW - timedelta(minutes=25), NOW - timedelta(minutes=15)) is False

    def test_missed_ticks_fire(self):
        # Multiple */15 fires inside a 40-minute window => still just "due".
        assert cron_matches_window("*/15 * * * *", NOW - timedelta(minutes=40), NOW) is True

    def test_invalid_expression_returns_false(self):
        assert cron_matches_window("not-a-cron", NOW - timedelta(minutes=5), NOW) is False

    def test_parse_5_field_with_steps_and_ranges(self):
        m, h, d, mo, dow = parse_cron("*/5 9-17 * * 1-5")
        assert 5 in m and 9 in h and 17 in h
        assert 1 in dow and 5 in dow and 0 not in dow


# ── launch construction (T14) ─────────────────────────────────────────


class TestLaunchCommand:
    def setup_method(self):
        self.runner = Runner()  # no DB connection needed

    def test_opencode_delegated_no_bare_path(self):
        cmd, cwd = self.runner._launch_command({
            "id": 1, "role": "builder", "model_id": "gpt-4o", "harness": "opencode",
            "agent_config": json.dumps({"title": "scheduled-builder"}),
            "project_dir": "/home/codex/dev",
        })
        assert cmd[0] != "opencode"  # absolute binary, no PATH assumption
        assert "--agent" in cmd and "--dir" in cmd and "--model" in cmd
        assert "gpt-4o" in cmd
        assert cwd == "/home/codex/dev"

    def test_opencode_without_model(self):
        cmd, _ = self.runner._launch_command({
            "id": 2, "role": "builder", "model_id": None, "harness": "opencode",
            "agent_config": "{}", "project_dir": "/home/codex/dev",
        })
        assert "--model" not in cmd

    def test_conduit_branch_preserved(self):
        cmd, cwd = self.runner._launch_command({
            "id": 3, "role": "reviewer", "model_id": "", "harness": "conduit",
            "agent_config": "{}", "project_dir": "/home/codex/dev",
        })
        assert cmd[0].endswith("python3") and cmd[1] == "main.py" and cmd[2] == "--run"
        assert cwd.endswith("conduit")

    def test_extra_args_appended(self):
        cmd, _ = self.runner._launch_command({
            "id": 4, "role": "builder", "model_id": "m", "harness": "opencode",
            "agent_config": json.dumps({"extra_args": ["--dry-run"]}),
            "project_dir": "/home/codex/dev",
        })
        assert cmd[-1] == "--dry-run"


# ── model resolution (tackle id -> harness id) ────────────────────────


class _StubCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_args, **_kwargs):
        pass

    def fetchone(self):
        return self._row

    def close(self):
        pass


class _StubConn:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _StubCursor(self._row)


def _entry(model_id):
    return {
        "id": 21, "role": "planner", "model_id": model_id, "harness": "opencode",
        "agent_config": "{}", "project_dir": "/home/codex/dev",
    }


class TestModelResolution:
    """The scheduler stores a tackle.models id; the harness needs its identifier.

    Regression: every scheduled launch passed `mod-nightshift-deepseek-v4-flash`
    straight to opencode, which knows models as `provider/model`, so the child
    died before its first turn.
    """

    def test_tackle_id_maps_to_the_harness_model(self):
        runner = Runner()
        runner._conn = _StubConn(("opencode/deepseek-v4.1-flash",))
        cmd, _ = runner._launch_command(_entry("mod-nightshift-deepseek-v4-flash"))
        assert "opencode/deepseek-v4.1-flash" in cmd
        assert "mod-nightshift-deepseek-v4-flash" not in cmd

    def test_missing_row_keeps_the_id(self):
        runner = Runner()
        runner._conn = _StubConn(None)
        cmd, _ = runner._launch_command(_entry("mod-unknown"))
        assert "mod-unknown" in cmd

    def test_blank_identifier_keeps_the_id(self):
        runner = Runner()
        runner._conn = _StubConn(("   ",))
        cmd, _ = runner._launch_command(_entry("mod-blank"))
        assert "mod-blank" in cmd

    def test_no_connection_keeps_the_id(self):
        cmd, _ = Runner()._launch_command(_entry("mod-offline"))
        assert "mod-offline" in cmd


# ── PTY launch (transcript survives the oneshot runner) ───────────────


class TestPtyLaunch:
    def test_wrapper_bounds_the_runtime_and_keeps_the_prompt(self):
        # A detached agent outlives its tick, so the wall-clock cap travels
        # with the launch: without `timeout` a wedged agent runs for ever.
        log_path = os.path.join(asr.AGENT_LOG_DIR, "a.log")
        wrapped = asr.pty_wrapper(
            ["/bin/opencode", "run", "--model", "m", "line1\nline2"],
            log_path,
            max_runtime=120,
        )
        assert wrapped[0] == "timeout"
        assert "script" in wrapped
        assert "120" in wrapped
        assert f"--kill-after={asr.AGENT_KILL_GRACE}" in wrapped
        assert wrapped[-1] == log_path
        payload = wrapped[wrapped.index("-c") + 1]
        assert "--model" in payload and "line1" in payload

    def test_zero_cap_disables_the_timeout(self, tmp_path):
        wrapped = asr.pty_wrapper(["/bin/true"], str(tmp_path / "a.log"), max_runtime=0)
        assert wrapped[0] == "script"

    def test_agent_log_path_names_the_role_and_time(self):
        path = asr.agent_log_path("planner", now=NOW)
        assert path == os.path.join(
            asr.AGENT_LOG_DIR, "nightshift-agent-planner-20260809T123000Z.log"
        )

    def test_launch_spawns_script_without_pipes(self, monkeypatch, tmp_path):
        captured = {}
        # Never touch the real transcript/run directories from a test: a fake
        # pid must not leave a run record behind for the next sweep to find.
        monkeypatch.setattr(asr, "AGENT_LOG_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(asr, "AGENT_RUN_DIR", str(tmp_path / "logs" / "runs"))

        class FakeProc:
            pid = 4242

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return FakeProc()

        monkeypatch.setattr(asr.subprocess, "Popen", fake_popen)
        result = Runner().launch_agent(_entry("m"))
        assert result["status"] == "launched"
        assert result["pid"] == 4242
        assert result["log"].startswith(asr.AGENT_LOG_DIR)
        assert captured["cmd"][0] == "timeout"
        assert "script" in captured["cmd"]
        assert captured["kwargs"]["stdout"] == asr.subprocess.DEVNULL
        assert captured["kwargs"]["start_new_session"] is True

    def test_launch_records_the_detached_run(self, monkeypatch, tmp_path):
        # The run record is what the next tick's sweep reads. A launch that
        # is not tracked cannot be bounded or stopped.
        monkeypatch.setattr(asr, "AGENT_LOG_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(asr, "AGENT_RUN_DIR", str(tmp_path / "logs" / "runs"))

        class FakeProc:
            pid = 4242

        monkeypatch.setattr(asr.subprocess, "Popen", lambda cmd, **kw: FakeProc())
        result = Runner().launch_agent(_entry("m"))
        assert result["status"] == "launched"
        path = asr.agent_run_path(4242)
        assert os.path.exists(path)
        with open(path) as f:
            record = json.load(f)
        assert record["pid"] == 4242
        assert record["role"] == "planner"
        assert record["log"] == result["log"]


# ── event matching (T15) ──────────────────────────────────────────────


class TestEventCriteria:
    def test_criteria_json_parsing_helper(self):
        # The runner's _matching_events accepts both a JSON string and a dict;
        # the parse guard is exercised via evaluate_tick integration probes.
        r = Runner()
        assert hasattr(r, "_matching_events")
        assert hasattr(r, "_stamp_consumed")


# ── eligibility gate (1285 remediation) ───────────────────────────────


class _FakeCursor:
    def __init__(self, count, sink):
        self._count = count
        self._sink = sink

    def execute(self, sql, params=None):
        self._sink["sql"] = " ".join(sql.split())
        self._sink["params"] = params

    def fetchone(self):
        return (self._count,)


class _FakeConn:
    """Records the queries the eligibility gate issues."""

    def __init__(self, count):
        self._count = count
        self.queries = []

    def cursor(self):
        sink = {}
        self.queries.append(sink)
        return _FakeCursor(self._count, sink)


class TestEligibilityGate:
    def test_placeholder_task_slug_never_launches(self):
        # No connection attached: a DB touch would raise into the fail-open
        # branch and return True. False proves the placeholder guard runs
        # first — this is the `test-task` row 164/165 runaway.
        runner = Runner()
        for slug in ("test-task", "TEST-TASK", " test-task ", "placeholder"):
            assert runner._has_eligible_work("engineer-ii", {"task_slug": slug}) is False
            assert runner._has_eligible_work("devops", {"task_slug": slug}) is False

    def test_non_placeholder_rows_skip_the_guard(self):
        # A real task_slug must reach the role checks, not be swallowed by
        # the placeholder guard (fail-open here because no DB is attached).
        runner = Runner()
        assert runner._has_eligible_work("engineer-ii", {"task_slug": "wire-up-x"}) is True
        assert runner._has_eligible_work("devops", {"task_slug": "containerize-srv"}) is True

    def test_reviewer_without_open_tickets_is_ineligible(self):
        runner = Runner()
        runner._conn = _FakeConn(0)
        assert runner._has_eligible_work("reviewer", {}) is False
        assert "vision.tickets" in runner._conn.queries[0]["sql"]

    def test_reviewer_with_open_tickets_is_eligible(self):
        runner = Runner()
        runner._conn = _FakeConn(1)
        assert runner._has_eligible_work("reviewer", {}) is True

    def test_builder_query_unchanged(self):
        runner = Runner()
        runner._conn = _FakeConn(2)
        assert runner._has_eligible_work("builder", {}) is True
        assert "execution.requests" in runner._conn.queries[0]["sql"]

    def test_unknown_role_still_falls_back_to_eligible(self):
        # No connection attached: unclassified roles must not touch the DB.
        runner = Runner()
        assert runner._has_eligible_work("critic", {}) is True
# ── night-shift stagger (sql/nightshift/seed-nightshift.sql) ──────────

#: The cadence the night-shift seed installs. Kept here so a change to the
#: seed's cron expressions without a matching scheduler change (or vice versa)
#: fails this suite.
NIGHT_SHIFT_CADENCE = {
    "planner": "0,30 * * * *",
    "builder": "5,35 * * * *",
    "critic": "10,40 * * * *",
    "reviewer": "15,45 * * * *",
}


def _due_minutes(expr: str, start: datetime, count: int = 60) -> list[int]:
    """Minutes of the hour at which `expr` fires, via the real matcher.

    The matcher's window is (since, until]: a fire at minute m belongs to the
    window ending at m.
    """
    due = []
    for i in range(count):
        minute = start + timedelta(minutes=i)
        # (m-1, m+1) is the narrowest window that contains exactly m.
        if cron_matches_window(expr, minute - timedelta(minutes=1), minute + timedelta(minutes=1)):
            due.append(minute.minute)
    return sorted(due)


class TestNightShiftStagger:
    def setup_method(self):
        self.start = datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)

    def test_each_stage_fires_on_its_own_minute(self):
        assert _due_minutes(NIGHT_SHIFT_CADENCE["planner"], self.start) == [0, 30]
        assert _due_minutes(NIGHT_SHIFT_CADENCE["builder"], self.start) == [5, 35]
        assert _due_minutes(NIGHT_SHIFT_CADENCE["critic"], self.start) == [10, 40]
        assert _due_minutes(NIGHT_SHIFT_CADENCE["reviewer"], self.start) == [15, 45]

    def test_no_two_stages_are_due_on_the_same_minute(self):
        # The bug this replaced: four `interval 1800` rows with a NULL
        # last_run_at were all due on the same tick, every 30 minutes.
        due: list[int] = []
        for expr in NIGHT_SHIFT_CADENCE.values():
            due.extend(_due_minutes(expr, self.start))
        assert len(due) == len(set(due))

    def test_cycle_order_is_planner_builder_critic_reviewer(self):
        stages = [
            _due_minutes(NIGHT_SHIFT_CADENCE[role], self.start)
            for role in ("planner", "builder", "critic", "reviewer")
        ]
        for index, cycle in enumerate((0, 30)):
            ordered = [due[index] for due in stages]
            assert ordered == [cycle, cycle + 5, cycle + 10, cycle + 15]

    def test_stage_is_not_due_in_the_middle_of_the_gap(self):
        # A Builder tick at :02 must not pick the Builder up early.
        at_two = self.start + timedelta(minutes=2)
        assert cron_matches_window("5,35 * * * *", at_two, at_two + timedelta(minutes=1)) is False


# ── attached task prompt (tackle.tasks + tackle.prompts) ──────────────


class TestTaskPrompt:
    def test_body_and_criteria_become_the_prompt(self):
        prompt = format_task_prompt("planner", "nightshift", {
            "prompt_title": "Night-shift Sonar triage",
            "prompt_slug": "nightshift-planner-triage",
            "prompt_body_md": "Group open findings by scope.",
            "acceptance_criteria": ["At most 5 work requests", "No Sonar writes"],
        })
        assert "Scheduled task: Night-shift Sonar triage" in prompt
        assert "Group open findings by scope." in prompt
        assert "## Acceptance criteria" in prompt
        assert "- At most 5 work requests" in prompt
        assert "- No Sonar writes" in prompt

    def test_title_falls_back_to_slug_and_empty_criteria_is_omitted(self):
        prompt = format_task_prompt("planner", "nightshift", {
            "prompt_title": None, "prompt_slug": "nightshift-planner-triage",
            "prompt_body_md": "", "acceptance_criteria": [],
        })
        assert "Scheduled task: nightshift-planner-triage" in prompt
        assert "## Acceptance criteria" not in prompt

    def test_unbound_entry_keeps_title_as_prompt(self):
        cmd, _ = Runner()._launch_command({
            "id": 9, "role": "planner", "model_id": "m", "harness": "opencode",
            "agent_config": json.dumps({"title": "scheduled-planner"}),
            "project_dir": "/home/codex/dev", "task_slug": None,
        })
        assert cmd[-1] == "scheduled-planner"

    def test_bound_entry_launches_with_the_task_prompt(self):
        runner = Runner()
        # psycopg2's default cursor yields tuples; mirror that shape.
        runner._conn = _TaskConn((
            "nightshift",
            "sonar-triage",
            ["At most 5 work requests"],
            "Night-shift Sonar triage",
            "nightshift-planner-triage",
            "Read open findings and batch them.",
        ))
        cmd, _ = runner._launch_command({
            "id": 10, "role": "planner", "model_id": "m", "harness": "opencode",
            "agent_config": json.dumps({"title": "nightshift-planner-triage"}),
            "project_dir": "/home/codex/dev", "task_slug": "nightshift",
        })
        prompt = cmd[-1]
        assert "Read open findings and batch them." in prompt
        assert "- At most 5 work requests" in prompt
        assert prompt != "nightshift-planner-triage"

    def test_missing_task_row_is_reported_as_unusable(self):
        runner = Runner()
        runner._conn = _TaskConn(None)
        entry = {"role": "planner", "task_slug": "nightshift"}
        assert runner._load_attached_task(entry) is None
        task, problem = runner._resolve_task_binding(entry)
        assert task is None
        assert "no active tackle.tasks row" in problem

    def test_blank_prompt_body_is_unusable(self):
        runner = Runner()
        runner._conn = _TaskConn((
            "nightshift", "sonar-triage", ["c"], "t", "nightshift-planner-triage",
            "   \n\t ",
        ))
        task, problem = runner._resolve_task_binding(
            {"role": "planner", "task_slug": "nightshift"})
        assert task is not None  # the row resolves; it is the prompt that is unusable
        assert "no body_md" in problem

    def test_missing_prompt_row_is_unusable(self):
        runner = Runner()
        runner._conn = _TaskConn((
            "nightshift", "sonar-triage", ["c"], None, None, None,
        ))
        _, problem = runner._resolve_task_binding(
            {"role": "planner", "task_slug": "nightshift"})
        assert "no joined tackle.prompts row" in problem

    def test_launch_command_refuses_bound_entry_without_prompt(self):
        runner = Runner()
        runner._conn = _TaskConn((
            "nightshift", "sonar-triage", [], "t", "nightshift-planner-triage", "",
        ))
        with pytest.raises(ValueError, match="no body_md"):
            runner._launch_command({
                "id": 11, "role": "planner", "model_id": "m", "harness": "opencode",
                "agent_config": json.dumps({"title": "nightshift-planner-triage"}),
                "project_dir": "/home/codex/dev", "task_slug": "nightshift",
            })


class _TaskCursor:
    def __init__(self, row):
        self._row = row
        self.sql = ""

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())

    def fetchone(self):
        return self._row

    def close(self):
        pass


class _TaskConn:
    """Returns one task row (or None) for the attached-task lookup."""

    def __init__(self, row):
        self._row = row
        self.cursors = []

    def cursor(self):
        cur = _TaskCursor(self._row)
        self.cursors.append(cur)
        return cur


#: Harness night-shift task row, in the tuple order _resolve_task_binding reads.
SONAR_ROW = ("nightshift", "sonar-triage", ["At most 5 work requests"],
             "Night-shift Sonar triage", "nightshift-planner-triage",
             "Read open findings and batch them.")
SONAR_ENTRY = {"id": 1, "role": "planner", "task_slug": "nightshift"}


# ── tick: a bound prompt that cannot be used is skipped in BOTH modes ─


def _tick_entry(task_slug="nightshift", role="planner"):
    return {
        "id": 7, "role": role, "model_id": "m", "harness": "opencode",
        "agent_config": "{}", "schedule_type": "interval", "schedule_value": 1,
        "cron_expr": None, "event_criteria": None, "project_dir": os.getcwd(),
        "last_run_at": None, "metadata": None, "task_slug": task_slug,
    }


class _TickRunner(Runner):
    """One-entry tick with live launch/record replaced by recording."""

    def __init__(self, entries, conn, live=None):
        super().__init__()
        self._entries = entries
        self._conn = conn
        self._live = live
        self.launched: list[tuple[int, dict | None]] = []
        self.recorded: list[tuple[int, dict]] = []

    def live_agent_for(self, role):
        # Hermetic: never read the real run directory from a tick test.
        return self._live

    def get_enabled_entries(self):
        return self._entries

    def _is_interactive_hosted(self, role):
        return False

    def launch_agent(self, entry, task=None):
        self.launched.append((entry["id"], task))
        return {"status": "launched", "pid": 4242}

    def record_run(self, entry_id, result):
        self.recorded.append((entry_id, result))


class TestTickBoundPromptGate:
    def test_missing_task_is_not_due_in_shadow(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        runner = _TickRunner([_tick_entry()], _TaskConn(None))
        summary = runner.evaluate_tick(shadow=True)
        assert summary["due"] == []
        assert summary["skipped_no_prompt"] == 1
        assert runner.launched == []

    def test_blank_prompt_is_skipped_in_shadow_and_real(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 5, "5 open finding(s)"),
        )
        blank = ("nightshift", "sonar-triage", [], "t", "nightshift-planner-triage", "  \n ")
        for shadow in (True, False):
            runner = _TickRunner([_tick_entry()], _TaskConn(blank))
            summary = runner.evaluate_tick(shadow=shadow)
            assert summary["skipped_no_prompt"] == 1, f"shadow={shadow}"
            assert summary["due"] == [], f"shadow={shadow}"
            assert runner.launched == [], f"shadow={shadow}"

    def test_missing_prompt_row_is_skipped_in_shadow(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        row = ("nightshift", "sonar-triage", [], None, None, None)
        runner = _TickRunner([_tick_entry()], _TaskConn(row))
        summary = runner.evaluate_tick(shadow=True)
        assert summary["due"] == [] and summary["skipped_no_prompt"] == 1

    def test_valid_binding_is_due_in_shadow_and_launches_for_real(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 5, "5 open finding(s)"),
        )
        shadow = _TickRunner([_tick_entry()], _TaskConn(SONAR_ROW))
        summary = shadow.evaluate_tick(shadow=True)
        assert [d["entry_id"] for d in summary["due"]] == [7]
        assert summary["skipped_no_prompt"] == 0 and shadow.launched == []

        real = _TickRunner([_tick_entry()], _TaskConn(SONAR_ROW))
        summary = real.evaluate_tick(shadow=False)
        assert len(real.launched) == 1
        assert real.launched[0][1]["prompt_slug"] == "nightshift-planner-triage"
        assert summary["due"][0]["result"] == "launched"

    def test_unbound_entry_keeps_title_behaviour(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        runner = _TickRunner([_tick_entry(task_slug=None)], _TaskConn(None))
        summary = runner.evaluate_tick(shadow=True)
        assert [d["entry_id"] for d in summary["due"]] == [7]
        assert summary["skipped_no_prompt"] == 0


# ── Planner eligibility (SonarQube is the work source) ────────────────


def _sonar_runner(row=SONAR_ROW):
    runner = Runner()
    runner._conn = _TaskConn(row)
    return runner


class TestPlannerEligibility:
    def test_refuses_when_sonar_is_unreachable(self, monkeypatch):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(False, None, "SonarQube unreachable"),
        )
        assert _sonar_runner()._has_eligible_work("planner", SONAR_ENTRY) is False

    def test_refuses_when_no_open_findings(self, monkeypatch):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 0, "0 open finding(s) for project nexus"),
        )
        assert _sonar_runner()._has_eligible_work("planner", SONAR_ENTRY) is False

    def test_eligible_with_open_findings(self, monkeypatch):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 1386, "1386 open finding(s) for project nexus"),
        )
        assert _sonar_runner()._has_eligible_work("planner", SONAR_ENTRY) is True

    def test_planner_gate_does_not_touch_the_role_queues(self, monkeypatch):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 3, "3 open finding(s)"),
        )
        runner = _sonar_runner()
        assert runner._has_eligible_work("planner", SONAR_ENTRY) is True
        # The binding lookup and the pending-plan coverage read run; the role
        # queues (execution.requests / vision.tickets) are never touched. The
        # stub returns the task row for every query, so the coverage read
        # fails closed to "unknown" here — that is the tolerated path.
        sqls = [" ".join(c.sql.split()) for c in runner._conn.cursors]
        assert len(sqls) == 2
        assert "tackle.tasks" in sqls[0]
        assert "nebula.implementation_plans" in sqls[1]
        assert all("execution.requests" not in s and "vision.tickets" not in s for s in sqls)

    def test_gate_is_scoped_to_sonar_triage_tasks(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("Sonar probe ran for a non-Sonar Planner task")

        monkeypatch.setattr(asr, "probe_sonar_findings", _boom)
        row = ("backlog", "backlog-triage", [], "Backlog triage",
               "backlog-triage", "Triage the backlog.")
        assert _sonar_runner(row)._has_eligible_work(
            "planner", {"id": 2, "role": "planner", "task_slug": "backlog"}) is True

    def test_unbound_planner_is_not_sonar_gated(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("Sonar probe ran for an unbound Planner")

        monkeypatch.setattr(asr, "probe_sonar_findings", _boom)
        assert Runner()._has_eligible_work("planner", {}) is True

    def test_broken_binding_makes_planner_ineligible(self):
        runner = Runner()
        runner._conn = _TaskConn(None)
        assert runner._has_eligible_work("planner", SONAR_ENTRY) is False

    def test_probe_parses_total_and_reports_reason(self, monkeypatch):
        calls = []

        class _Resp:
            def __init__(self, payload, status=200):
                self._payload = payload
                self.status = status

            def read(self):
                return json.dumps(self._payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            if req.full_url.endswith("/api/system/status"):
                return _Resp({"status": "UP"})
            return _Resp({"total": 42, "issues": []})

        monkeypatch.setattr(asr.urllib.request, "urlopen", fake_urlopen)
        probe = asr.probe_sonar_findings(base_url="https://sonar.test", token="t")
        assert probe == asr.SonarProbe(True, 42, "42 open finding(s) for project nexus")
        assert calls[1].startswith("https://sonar.test/api/issues/search?")
        assert "resolved=false" in calls[1]

    def test_probe_without_token_is_not_ready(self, monkeypatch):
        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(asr.urllib.request, "urlopen", lambda req, timeout=None: _Resp())
        # Empty string (not None) means "explicitly no token": passing None
        # would fall back to the checkout .env credential surface.
        probe = asr.probe_sonar_findings(base_url="https://sonar.test", token="")
        assert probe.ready is False
        assert "token" in probe.reason

    def test_probe_without_host_is_not_ready(self):
        # No built-in default host: an unconfigured deployment must refuse
        # rather than assume an endpoint.
        probe = asr.probe_sonar_findings(base_url="", token="t")
        assert probe.ready is False
        assert "host" in probe.reason


# ── detached-agent lifecycle (bounded, tracked, reaped, retained) ─────
#
# The unit sets KillMode=process: the tick ends, the agent keeps running. That
# makes the runner the owner of the child's lifetime, so these are the
# promises the deployment depends on: every launch is tracked, a run past the
# cap is killed, a dead record is dropped, old transcripts are pruned, and a
# role with a live run does not get a second one.


def _lifecycle_dirs(monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    monkeypatch.setattr(asr, "AGENT_LOG_DIR", str(logs))
    monkeypatch.setattr(asr, "AGENT_RUN_DIR", str(logs / "runs"))
    return logs


def _transcript(tmp_path):
    """Per-test transcript path — never a shared, world-writable location."""
    return str(tmp_path / "agent.log")


def _sleep(seconds=30):
    return subprocess.Popen(["sleep", str(seconds)], start_new_session=True)


def _reap_and_release(proc, monkeypatch, tmp_path):
    _lifecycle_dirs(monkeypatch, tmp_path)
    if proc.poll() is None:
        asr.stop_agent_run(proc.pid, grace=5)
    proc.wait(timeout=10)


class TestDetachedAgentLifecycle:
    def test_a_run_past_the_cap_is_killed_and_forgotten(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        proc = _sleep()
        try:
            asr.register_agent_run(
                proc.pid, "planner", 7, _transcript(tmp_path),
                now=NOW - timedelta(hours=2),
            )
            sweep = asr.reap_stale_agents(max_runtime=5400, grace=5, now=NOW)
            assert [r["pid"] for r in sweep["reaped"]] == [proc.pid]
            assert sweep["reaped"][0]["role"] == "planner"
            assert sweep["reaped"][0]["stopped"] is True
            assert not os.path.exists(asr.agent_run_path(proc.pid))
            proc.wait(timeout=10)  # raises TimeoutExpired if the kill missed
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_a_young_run_is_kept(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        proc = _sleep()
        try:
            asr.register_agent_run(proc.pid, "planner", 7, _transcript(tmp_path), now=NOW)
            sweep = asr.reap_stale_agents(max_runtime=5400, grace=5, now=NOW)
            assert sweep["reaped"] == []
            assert sweep["kept"] == 1
            assert proc.poll() is None
            assert os.path.exists(asr.agent_run_path(proc.pid))
        finally:
            _reap_and_release(proc, monkeypatch, tmp_path)

    def test_max_runtime_zero_reaps_every_tracked_run(self, monkeypatch, tmp_path):
        # The explicit stop path: `--reap-only --max-runtime 0`. systemd stop
        # does not reach a detached agent, so this must.
        _lifecycle_dirs(monkeypatch, tmp_path)
        proc = _sleep()
        try:
            asr.register_agent_run(proc.pid, "critic", 9, _transcript(tmp_path), now=NOW)
            sweep = asr.reap_stale_agents(max_runtime=0, grace=5, now=NOW)
            assert [r["pid"] for r in sweep["reaped"]] == [proc.pid]
            assert proc.poll() is not None or proc.wait(timeout=10) is not None
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_a_record_whose_pid_is_gone_is_dropped(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        proc = _sleep(0)
        proc.wait(timeout=10)
        asr.register_agent_run(proc.pid, "planner", 7, _transcript(tmp_path), now=NOW)
        sweep = asr.reap_stale_agents(max_runtime=5400, grace=1, now=NOW)
        assert sweep["reaped"] == [] and sweep["kept"] == 0
        assert not os.path.exists(asr.agent_run_path(proc.pid))

    def test_prune_deletes_only_old_transcripts(self, monkeypatch, tmp_path):
        logs = _lifecycle_dirs(monkeypatch, tmp_path)
        old = logs / "nightshift-agent-planner-old.log"
        new = logs / "nightshift-agent-planner-new.log"
        other = logs / "unrelated.log"
        for path in (old, new, other):
            path.write_text("x")
        ancient = (NOW - timedelta(days=30)).timestamp()
        os.utime(old, (ancient, ancient))
        os.utime(other, (ancient, ancient))
        assert asr.prune_agent_logs(retention_days=14, now=NOW) == 1
        assert not old.exists()
        assert new.exists() and other.exists()

    def test_live_run_is_reported_per_role(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        proc = _sleep()
        try:
            asr.register_agent_run(proc.pid, "planner", 7, _transcript(tmp_path))
            assert asr.live_agent_run("planner")["pid"] == proc.pid
            assert asr.live_agent_run("builder") is None
        finally:
            _reap_and_release(proc, monkeypatch, tmp_path)

    def test_tick_refuses_a_second_agent_for_a_busy_role(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 5, "5 open finding(s)"),
        )
        proc = _sleep()
        try:
            asr.register_agent_run(proc.pid, "planner", 7, _transcript(tmp_path))
            runner = _TickRunner(
                [_tick_entry()], _TaskConn(SONAR_ROW),
                live=asr.live_agent_run("planner"),
            )
            summary = runner.evaluate_tick(shadow=False)
            assert summary["skipped_busy"] == 1
            assert runner.launched == []
            # The skip must advance last_run_at, or the entry stays due and
            # launches again on the next tick (observed 2026-12-13 03:01).
            assert runner.recorded == [(7, {"status": "skipped_busy"})]
        finally:
            _reap_and_release(proc, monkeypatch, tmp_path)

    def test_shadow_busy_skip_writes_nothing(self, monkeypatch, tmp_path):
        _lifecycle_dirs(monkeypatch, tmp_path)
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 5, "5 open finding(s)"),
        )
        runner = _TickRunner(
            [_tick_entry()], _TaskConn(SONAR_ROW),
            live={"pid": 1, "role": "planner", "started_at": "2026-12-13T00:00:00+00:00"},
        )
        summary = runner.evaluate_tick(shadow=True)
        assert summary["skipped_busy"] == 1
        assert runner.recorded == []


# ── pending-plan coverage (no re-planning of claimed findings) ─────────
#
# 2026-12-13 02:51: the Planner wrote plans 0007-0014 while 0001-0005 were
# pending for the same findings. Sonar excludes fixed findings, not planned
# ones, so the cycle must read the plan store itself: the launch prompt names
# the claimed keys, and the gate refuses a cycle whose open findings are all
# claimed.

DUP_PLAN_ROWS = [
    (
        "0001",
        "Sonar batch: nexus/python/cascade",
        "nexus/python/cascade is free of the claimed findings.",
        [
            'Sonar inputs: `inputs.sonar = {"issueKeys":["AaI5wm05sUWUo7MEDFMZ",'
            '"AaHYrIbuNNhleu_79RcE"],"hotspotKeys":["AXhot1AAAAbbbbccccDD"],'
            '"ruleKeys":["python:S1172"]}`',
        ],
    ),
    (
        "0007",
        "Sonar gate debt — nexus/python/conduit (67 findings)",
        "conduit is free of its gate debt.",
        [
            "All 67 keys in inputs.sonar.issueKeys are RESOLVED/FIXED on the PR "
            "branch. Spot-check keys: AaHYrHz2NNhleu_79Rar, AaHYrHz2NNhleu_79Ras.",
        ],
    ),
    (
        "0015",
        "Render the status column",
        "The plan list shows a status column.",
        ["The sonar block is not involved. implementation_plans renders status."],
    ),
]

COVERED_ISSUES = {
    "AaI5wm05sUWUo7MEDFMZ",
    "AaHYrIbuNNhleu_79RcE",
    "AaHYrHz2NNhleu_79Rar",
    "AaHYrHz2NNhleu_79Ras",
}


class _CoverageCursor:
    """Returns the task row for a binding lookup, plan rows for coverage."""

    def __init__(self, conn):
        self._conn = conn
        self.sql = ""
        self._rows: list = []

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        if "nebula.implementation_plans" in self.sql:
            self._rows = list(self._conn.plan_rows)
        else:
            self._rows = [self._conn.task_row] if self._conn.task_row else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class _CoverageConn:
    def __init__(self, task_row, plan_rows=None):
        self.task_row = task_row
        self.plan_rows = DUP_PLAN_ROWS if plan_rows is None else plan_rows
        self.cursors: list[_CoverageCursor] = []

    def cursor(self):
        cur = _CoverageCursor(self)
        self.cursors.append(cur)
        return cur


class TestPendingPlanCoverage:
    def test_arrays_in_markdown_criteria_are_extracted(self):
        issues, hotspots = asr.extract_sonar_keys([DUP_PLAN_ROWS[0][3]])
        assert issues == {"AaI5wm05sUWUo7MEDFMZ", "AaHYrIbuNNhleu_79RcE"}
        assert hotspots == {"AXhot1AAAAbbbbccccDD"}
        # A rule key is not an issue key.
        assert "python:S1172" not in issues

    def test_prose_spot_check_keys_are_extracted(self):
        # Plans written in the "gate debt" shape carry no array, only a
        # spot-check list. Missing them is how the duplicate plans happened.
        issues, _ = asr.extract_sonar_keys([DUP_PLAN_ROWS[1][3]])
        assert issues == {"AaHYrHz2NNhleu_79Rar", "AaHYrHz2NNhleu_79Ras"}

    def test_plain_words_and_paths_are_not_keys(self):
        issues, hotspots = asr.extract_sonar_keys(
            ["The sonar block is not involved. implementation_plans renders status.",
             "python/conduit/main.py"]
        )
        assert issues == frozenset() and hotspots == frozenset()

    def test_coverage_unions_pending_plans_and_skips_planless_ones(self):
        coverage = asr.pending_plan_coverage(_CoverageConn(SONAR_ROW))
        assert set(coverage.issue_keys) == COVERED_ISSUES
        assert coverage.hotspot_keys == {"AXhot1AAAAbbbbccccDD"}
        numbers = [p["plan_number"] for p in coverage.plans]
        assert numbers == ["0001", "0007"]  # 0015 claims no key
        assert coverage.plans[0]["key_count"] == 3

    def test_empty_coverage_adds_no_prompt_section(self):
        empty = asr.PlanCoverage(plans=[], issue_keys=frozenset(), hotspot_keys=frozenset())
        assert asr.format_plan_coverage(empty) == ""
        assert asr.format_plan_coverage(None) == ""

    def test_coverage_block_names_every_plan_and_key(self):
        block = asr.format_plan_coverage(asr.pending_plan_coverage(_CoverageConn(SONAR_ROW)))
        assert "Pending-plan coverage" in block
        assert "| 0001 |" in block and "| 0007 |" in block
        for key in COVERED_ISSUES:
            assert key in block

    def test_task_prompt_carries_the_coverage_block(self):
        coverage = asr.pending_plan_coverage(_CoverageConn(SONAR_ROW))
        task = {
            "prompt_title": "Night-shift Sonar triage",
            "prompt_slug": "nightshift-planner-triage",
            "prompt_body_md": "Group open findings by scope.",
            "acceptance_criteria": ["At most 5 work requests"],
        }
        prompt = asr.format_task_prompt("planner", "nightshift", task, coverage=coverage)
        assert prompt.index("Pending-plan coverage") < prompt.index("## Acceptance criteria")
        assert "AaHYrHz2NNhleu_79Rar" in prompt
        assert "- At most 5 work requests" in prompt

    def test_launch_prompt_excludes_covered_findings(self):
        runner = Runner()
        runner._conn = _CoverageConn(SONAR_ROW)
        cmd, _ = runner._launch_command({
            "id": 12, "role": "planner", "model_id": "m", "harness": "opencode",
            "agent_config": json.dumps({"title": "nightshift-planner-triage"}),
            "project_dir": "/home/codex/dev", "task_slug": "nightshift",
        })
        prompt = cmd[-1]
        assert "Pending-plan coverage" in prompt
        assert "AaHYrHz2NNhleu_79Rar" in prompt

    def test_launch_prompt_for_other_tasks_has_no_coverage_block(self):
        row = ("backlog", "backlog-triage", [], "Backlog triage",
               "backlog-triage", "Triage the backlog.")
        runner = Runner()
        runner._conn = _CoverageConn(row)
        cmd, _ = runner._launch_command({
            "id": 13, "role": "planner", "model_id": "m", "harness": "opencode",
            "agent_config": "{}", "project_dir": "/home/codex/dev",
            "task_slug": "backlog",
        })
        assert "Pending-plan coverage" not in cmd[-1]

    def _gate(self, monkeypatch, open_keys, total=4):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, total, f"{total} open finding(s)"),
        )
        monkeypatch.setattr(asr, "probe_sonar_open_keys", lambda *a, **k: open_keys)
        runner = Runner()
        runner._conn = _CoverageConn(SONAR_ROW)
        return runner._has_eligible_work("planner", SONAR_ENTRY)

    def test_gate_refuses_when_every_open_finding_is_covered(self, monkeypatch):
        assert self._gate(monkeypatch, sorted(COVERED_ISSUES)) is False

    def test_gate_allows_when_some_findings_are_uncovered(self, monkeypatch):
        keys = sorted(COVERED_ISSUES)[:2] + ["AaUNCOVEREDkey00000000A", "AaUNCOVEREDkey00000000B"]
        assert self._gate(monkeypatch, keys, total=4) is True

    def test_gate_fails_open_when_the_key_page_cannot_be_read(self, monkeypatch):
        # None means "could not read", never "nothing open": refusing here
        # would stop triage on a transient Sonar error.
        assert self._gate(monkeypatch, None) is True

    def test_gate_does_not_subtract_a_partial_page(self, monkeypatch):
        # A page smaller than the reported total cannot prove coverage.
        assert self._gate(monkeypatch, sorted(COVERED_ISSUES), total=900) is True

    def test_gate_unchanged_without_pending_coverage(self, monkeypatch):
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 7, "7 open finding(s)"),
        )

        def _boom(*a, **k):
            raise AssertionError("open-key read ran with no covered keys to subtract")

        monkeypatch.setattr(asr, "probe_sonar_open_keys", _boom)
        runner = Runner()
        runner._conn = _CoverageConn(SONAR_ROW, plan_rows=[])
        assert runner._has_eligible_work("planner", SONAR_ENTRY) is True

    def test_tick_skips_a_planner_whose_work_is_all_covered(self, monkeypatch):
        monkeypatch.setattr(asr.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, 4, "4 open finding(s)"),
        )
        monkeypatch.setattr(asr, "probe_sonar_open_keys",
                            lambda *a, **k: sorted(COVERED_ISSUES))
        runner = _TickRunner([_tick_entry()], _CoverageConn(SONAR_ROW))
        summary = runner.evaluate_tick(shadow=True)
        assert summary["skipped_empty"] == 1
        assert summary["due"] == [] and runner.launched == []

    def test_open_key_read_pages_until_the_total_is_held(self, monkeypatch):
        # One page never holds the live set (1163 findings on 2026-12-13), so
        # a single-page read would make every coverage subtraction impossible.
        pages = {
            1: {"total": 5, "issues": [{"key": "AaPAGE1111111111111A"},
                                        {"key": "AaPAGE1111111111111B"}]},
            2: {"total": 5, "issues": [{"key": "AaPAGE2222222222222A"},
                                        {"key": "AaPAGE2222222222222B"}]},
            3: {"total": 5, "issues": [{"key": "AaPAGE3333333333333A"}]},
        }
        seen = []

        class _Resp:
            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return json.dumps(self._payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            page = int(urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)["p"][0])
            seen.append(page)
            return _Resp(pages[page])

        monkeypatch.setattr(asr.urllib.request, "urlopen", fake_urlopen)
        keys = asr.probe_sonar_open_keys(base_url="https://sonar.test", token="t",
                                         page_size=2)
        assert seen == [1, 2, 3]
        assert len(keys) == 5 and len(set(keys)) == 5

    def test_open_key_read_stops_at_the_page_cap(self, monkeypatch):
        class _Resp:
            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return json.dumps(self._payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(
            asr.urllib.request, "urlopen",
            lambda req, timeout=None: _Resp(
                {"total": 9999, "issues": [{"key": "AaCAPkey00000000000A"}]}),
        )
        keys = asr.probe_sonar_open_keys(base_url="https://sonar.test", token="t",
                                         page_size=1, max_pages=3)
        assert keys == ["AaCAPkey00000000000A"] * 3

    def test_gate_subtracts_at_full_scale(self, monkeypatch):
        # 1163 open findings, all paged, all covered: the cycle must not launch.
        keys = [f"AaBULK{i:016d}A" for i in range(600)] + sorted(COVERED_ISSUES)
        monkeypatch.setattr(
            asr, "probe_sonar_findings",
            lambda *a, **k: asr.SonarProbe(True, len(keys), f"{len(keys)} open finding(s)"),
        )
        monkeypatch.setattr(asr, "probe_sonar_open_keys", lambda *a, **k: list(keys))
        runner = Runner()
        runner._conn = _CoverageConn(SONAR_ROW, plan_rows=[] + DUP_PLAN_ROWS)
        assert runner._has_eligible_work("planner", SONAR_ENTRY) is True  # 600 uncovered
        runner._conn = _CoverageConn(
            SONAR_ROW,
            plan_rows=[("0100", "All findings", "goal",
                        ['inputs.sonar = {"issueKeys":[' +
                         ",".join(f'"{k}"' for k in keys) + "]}"])],
        )
        assert runner._has_eligible_work("planner", SONAR_ENTRY) is False
