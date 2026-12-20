"""Hermetic tests for bin/ci/sonar_gate_condition.py.

Background (2026-12-14): the new_coverage quality-gate alignment was inline
bash in .github/workflows/vanadium-sonar.yml and needed four repairs in one
day. Its parsing broke on every SonarQube response shape it met:

  - 9.9 conditions: {id, metric, op, error}
  - 10.x conditions: {id, metricKey, op, errorThreshold}
  - measures/project status values: {actualValue}, {value}, {periods:[{value}]}

Background (2026-12-19): alignment used to run before the scan and read
project-wide /api/measures/component, which returns whichever branch scanned
last. The script now binds alignment to THIS scan: report-task.txt ceTaskId ->
CE task analysisId -> project_status?analysisId actualValue. These tests pin
that path without a network:

- gate lookup: id extracted; absent/odd payloads raise ValueError
- report-task parsing and project match; missing ceTaskId raises
- CE task resolution: success, pending-then-success, failed, timeout
- new_coverage extraction from project_status actualValue; absent -> ""
- threshold: floor(value), capped at 80; non-numeric/NaN/inf raise
- condition lookup: 9.9 and 10.x shapes; missing conditions -> None
- plan: absent -> create; equal -> noop; different -> update; no id -> skip
- run: create/update POST bodies carry gateId or id plus metric, op and error;
  queries carry this analysisId and never /api/measures/component; noop and
  dry-run send no POST; lookup/measure/show/HTTP failures warn and never raise
  or fail the build; absent condition bootstraps at cap then aligns
- check-gate: exits 0 only for OK, 2 for ERROR or unresolved analysis; a
  condition changed after the analysis (post-scan alignment) is re-evaluated
  for this analysis with the current gate definition, and can still fail
- HTTP contract: basic auth header and form-encoded body reach a local server
- CLI: env fallbacks, missing host/token/analysis -> exit 1, ::warning:: stdout
- wiring: alignment runs after the scan, passes report-task, check-gate step
  exists, scanner workspace is reset, and push/dispatch-only gate is kept

Run:
  python3 -m pytest bin/tests/test_sonar_gate_condition.py -v
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO_ROOT, "bin", "ci", "sonar_gate_condition.py")
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "vanadium-sonar.yml")
MAKEFILE = os.path.join(REPO_ROOT, "Makefile")
HOST = "http://vanadium:9000"
ANALYSIS_ID = "AN-current"
OTHER_ANALYSIS_ID = "AN-other"
CE_TASK_ID = "CE1"


def _load_module():
    spec = importlib.util.spec_from_file_location("sonar_gate_condition", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through sys.modules, so register the
    # module under its spec name before executing it.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sgc = _load_module()


def lookup_payload(gate_id="AaBGMA1IkXJj3H-5iteA"):
    return {"qualityGate": {"id": gate_id, "name": "Nexus way (no coverage import)"}}


def project_status_payload(
    value="75.7", status="OK", threshold="75", include_condition=True
):
    conditions = []
    if include_condition:
        conditions.append(
            {
                "status": status,
                "metricKey": "new_coverage",
                "comparator": "LT",
                "actualValue": value,
                "errorThreshold": threshold,
            }
        )
    return {"projectStatus": {"status": status, "conditions": conditions}}


def ce_task_payload(status="SUCCESS", analysis_id=ANALYSIS_ID):
    task = {"id": CE_TASK_ID, "type": "REPORT", "status": status}
    if analysis_id is not None:
        task["analysisId"] = analysis_id
    return {"task": task}


def show_99(error="75", cond_id="AaJxm9xYWhGKJUh36akL"):
    return {
        "id": "AaBGMA1IkXJj3H-5iteA",
        "name": "Nexus way (no coverage import)",
        "conditions": [
            {"id": cond_id, "metric": "new_coverage", "op": "LT", "error": error},
        ],
    }


def show_10x(error_threshold="75", cond_id="cond-1"):
    return {
        "id": "AaBGMA1IkXJj3H-5iteA",
        "conditions": [
            {
                "id": cond_id,
                "metricKey": "new_coverage",
                "op": "LT",
                "errorThreshold": error_threshold,
            },
        ],
    }


def _encode(payload):
    return payload if isinstance(payload, str) else json.dumps(payload)


class FakeSonar:
    """Serve canned GET responses and record every call."""

    def __init__(
        self,
        lookup=None,
        show=None,
        post=(200, "{}"),
        ce_sequence=None,
        project_status=None,
        project_status_sequence=None,
        show_sequence=None,
    ):
        self.get_routes = {
            sgc.LOOKUP_PATH: lookup if lookup is not None else lookup_payload(),
            sgc.SHOW_PATH: show if show is not None else show_99(),
        }
        self.ce_sequence = list(ce_sequence) if ce_sequence is not None else None
        self.project_status = project_status
        self.project_status_sequence = (
            list(project_status_sequence)
            if project_status_sequence is not None
            else None
        )
        self.show_sequence = list(show_sequence) if show_sequence is not None else None
        self.post_response = post
        self.calls = []

    def __call__(self, method, url, token, data=None, timeout=sgc.REQUEST_TIMEOUT):
        self.calls.append({"method": method, "url": url, "token": token, "data": data})
        if method != "GET":
            return self.post_response
        if sgc.PROJECT_STATUS_PATH in url:
            if self.project_status_sequence:
                payload = self.project_status_sequence.pop(0)
            elif callable(self.project_status):
                payload = self.project_status(url)
            elif self.project_status is not None:
                payload = self.project_status
            else:
                payload = project_status_payload()
            return 200, _encode(payload)
        if sgc.CE_TASK_PATH in url:
            if self.ce_sequence:
                payload = self.ce_sequence.pop(0)
            else:
                payload = ce_task_payload()
            return 200, _encode(payload)
        if sgc.SHOW_PATH in url and self.show_sequence:
            return 200, _encode(self.show_sequence.pop(0))
        for path, payload in self.get_routes.items():
            if path in url:
                return 200, _encode(payload)
        raise AssertionError(f"unexpected GET {url}")

    def posts(self):
        return [call for call in self.calls if call["method"] == "POST"]

    def get_urls(self):
        return [call["url"] for call in self.calls if call["method"] == "GET"]


def _report_task_file(project="nexus", ce_task_id=CE_TASK_ID):
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix="-report-task.txt", delete=False
    )
    handle.write(
        f"projectKey={project}\n"
        "serverUrl=http://vanadium:9000\n"
        "serverVersion=9.9.8.100196\n"
        "dashboardUrl=http://vanadium:9000/dashboard?id=nexus\n"
        f"ceTaskId={ce_task_id}\n"
        f"ceTaskUrl=http://vanadium:9000/api/ce/task?id={ce_task_id}\n"
    )
    handle.close()
    return handle.name


def _use_fake(test, **kwargs):
    sonar = FakeSonar(**kwargs)
    patcher = mock.patch.object(sgc, "_request", sonar)
    patcher.start()
    test.addCleanup(patcher.stop)
    return sonar


def _run_cli(sonar, argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SONAR_HOST_URL", "SONAR_GATE_ADMIN_TOKEN", "SONAR_TOKEN")
    }
    clean_env.update(env or {})
    with mock.patch.object(sgc, "_request", sonar), mock.patch.dict(
        os.environ, clean_env, clear=True
    ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sgc.main(argv)
    return code, out.getvalue(), err.getvalue()


class GateLookupTest(unittest.TestCase):
    def test_reads_gate_id(self):
        self.assertEqual(sgc.parse_gate_id(lookup_payload()), "AaBGMA1IkXJj3H-5iteA")

    def test_missing_gate_raises(self):
        with self.assertRaises(ValueError):
            sgc.parse_gate_id({"qualityGate": {}})

    def test_non_dict_raises(self):
        for payload in (None, [], "text", 7):
            with self.assertRaises(ValueError):
                sgc.parse_gate_id(payload)

    def test_blank_gate_id_raises(self):
        with self.assertRaises(ValueError):
            sgc.parse_gate_id({"qualityGate": {"id": "   "}})


class ReportTaskTest(unittest.TestCase):
    def test_parse_reads_ce_task_id(self):
        fields = sgc.parse_report_task(
            "projectKey=nexus\nserverUrl=http://vanadium:9000\nceTaskId=CE9\n"
        )
        self.assertEqual(fields["projectKey"], "nexus")
        self.assertEqual(fields["ceTaskId"], "CE9")

    def test_missing_ce_task_id_raises(self):
        for text in ("projectKey=nexus\n", "", "junk"):
            with self.assertRaises(ValueError):
                sgc.parse_report_task(text)

    def test_resolve_reads_report_task_and_ce_analysis(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        sonar = _use_fake(self)
        resolved = sgc.resolve_analysis_id(
            HOST, "tok", report_task_path=path, sleep=lambda _s: None
        )
        self.assertEqual(resolved, ANALYSIS_ID)
        self.assertTrue(any(f"{sgc.CE_TASK_PATH}?id={CE_TASK_ID}" in url for url in sonar.get_urls()))
        self.assertFalse(any(sgc.PROJECT_STATUS_PATH in url for url in sonar.get_urls()))

    def test_resolve_rejects_other_project_report_task(self):
        path = _report_task_file(project="another-project")
        self.addCleanup(os.unlink, path)
        _use_fake(self)
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(HOST, "tok", project="nexus", report_task_path=path)
        self.assertIn("stale report-task", str(ctx.exception))

    def test_resolve_missing_report_file_raises(self):
        _use_fake(self)
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(HOST, "tok", report_task_path="/no/such/report-task.txt")
        self.assertIn("cannot read report-task", str(ctx.exception))

    def test_resolve_failed_ce_task_raises(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        _use_fake(self, ce_sequence=[ce_task_payload(status="FAILED", analysis_id=None)])
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(HOST, "tok", report_task_path=path)
        self.assertIn("FAILED", str(ctx.exception))

    def test_resolve_success_without_analysis_id_raises(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        _use_fake(self, ce_sequence=[ce_task_payload(analysis_id=None)])
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(HOST, "tok", report_task_path=path)
        self.assertIn("without an analysisId", str(ctx.exception))

    def test_resolve_polls_pending_then_success(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        _use_fake(
            self,
            ce_sequence=[
                ce_task_payload(status="PENDING", analysis_id=None),
                ce_task_payload(status="IN_PROGRESS", analysis_id=None),
                ce_task_payload(status="SUCCESS", analysis_id=ANALYSIS_ID),
            ],
        )
        slept = []
        resolved = sgc.resolve_analysis_id(
            HOST,
            "tok",
            report_task_path=path,
            wait_timeout=10,
            poll_interval=2,
            sleep=slept.append,
            monotonic=lambda: 0.0,
        )
        self.assertEqual(resolved, ANALYSIS_ID)
        self.assertEqual(slept, [2, 2])

    def test_resolve_times_out_pending_task(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        _use_fake(
            self,
            ce_sequence=[ce_task_payload(status="PENDING", analysis_id=None)],
        )
        ticks = iter([0.0, 100.0])
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(
                HOST,
                "tok",
                report_task_path=path,
                wait_timeout=10,
                sleep=lambda _s: None,
                monotonic=lambda: next(ticks),
            )
        self.assertIn("still PENDING", str(ctx.exception))

    def test_missing_report_and_analysis_raises(self):
        _use_fake(self)
        with self.assertRaises(sgc.AnalysisResolutionError) as ctx:
            sgc.resolve_analysis_id(HOST, "tok")
        self.assertIn("refusing to use the project-wide latest analysis", str(ctx.exception))


class ProjectStatusShapeTest(unittest.TestCase):
    def test_reads_actual_value(self):
        self.assertEqual(
            sgc.parse_status_new_coverage(project_status_payload("75.7")), "75.7"
        )

    def test_numeric_actual_value(self):
        payload = {
            "projectStatus": {
                "status": "OK",
                "conditions": [
                    {"metricKey": "new_coverage", "actualValue": 75},
                ],
            }
        }
        self.assertEqual(sgc.parse_status_new_coverage(payload), "75")

    def test_metric_fallback_key(self):
        payload = {
            "projectStatus": {
                "conditions": [
                    {"metric": "new_coverage", "actualValue": "71.9"},
                ]
            }
        }
        self.assertEqual(sgc.parse_status_new_coverage(payload), "71.9")

    def test_other_metric_ignored(self):
        payload = {
            "projectStatus": {
                "conditions": [
                    {"metricKey": "coverage", "actualValue": "8.1"},
                    {"metricKey": "new_coverage", "actualValue": "75.7"},
                ]
            }
        }
        self.assertEqual(sgc.parse_status_new_coverage(payload), "75.7")

    def test_absent_condition_is_empty(self):
        payload = project_status_payload(include_condition=False)
        self.assertEqual(sgc.parse_status_new_coverage(payload), "")

    def test_shape_misses_are_empty(self):
        for payload in (None, {}, [], {"projectStatus": None}, {"errors": []}):
            self.assertEqual(sgc.parse_status_new_coverage(payload), "")

    def test_gate_status(self):
        self.assertEqual(sgc.parse_gate_status(project_status_payload()), "OK")
        self.assertEqual(
            sgc.parse_gate_status(project_status_payload(status="ERROR")), "ERROR"
        )
        self.assertEqual(sgc.parse_gate_status(None), "")


class ThresholdTest(unittest.TestCase):
    def test_floor_of_measured(self):
        self.assertEqual(sgc.derive_threshold("75.7"), 75)
        self.assertEqual(sgc.derive_threshold("75.0"), 75)
        self.assertEqual(sgc.derive_threshold("0.4"), 0)

    def test_capped_at_eighty(self):
        self.assertEqual(sgc.derive_threshold("80.9"), 80)
        self.assertEqual(sgc.derive_threshold("99"), 80)

    def test_unusable_values_raise(self):
        for value in ("", "abc", None, "NaN", "inf"):
            with self.assertRaises(ValueError):
                sgc.derive_threshold(value)


class ConditionShapeTest(unittest.TestCase):
    def test_99_shape(self):
        condition = sgc.find_condition(show_99(error="75"))
        self.assertEqual(sgc.condition_id(condition), "AaJxm9xYWhGKJUh36akL")
        self.assertEqual(sgc.condition_threshold(condition), "75")

    def test_10x_shape(self):
        condition = sgc.find_condition(show_10x(error_threshold="76"))
        self.assertEqual(sgc.condition_threshold(condition), "76")

    def test_absent_condition(self):
        for show in (
            {},
            {"conditions": None},
            {"conditions": []},
            {"conditions": [{"metricKey": "coverage", "errorThreshold": "80"}]},
        ):
            self.assertIsNone(sgc.find_condition(show), show)

    def test_non_dict_condition_entries_skipped(self):
        show = {"conditions": ["junk", {"metric": "new_coverage", "id": "c", "error": "75"}]}
        self.assertEqual(sgc.condition_id(sgc.find_condition(show)), "c")

    def test_numeric_threshold(self):
        condition = {"id": "c", "metric": "new_coverage", "error": 75}
        self.assertEqual(sgc.condition_threshold(condition), "75")


class EffectiveConditionTest(unittest.TestCase):
    def test_lt_satisfied_at_floor_threshold(self):
        self.assertEqual(sgc.evaluate_condition("75.4", "LT", "75"), "OK")
        self.assertEqual(sgc.evaluate_condition("75.4", "LT", "76"), "ERROR")
        self.assertEqual(sgc.evaluate_condition("75.0", "LT", "75"), "OK")

    def test_gt_and_missing_values(self):
        self.assertEqual(sgc.evaluate_condition("1", "GT", "1"), "OK")
        self.assertEqual(sgc.evaluate_condition("2", "GT", "1"), "ERROR")
        self.assertEqual(sgc.evaluate_condition("NO_VALUE", "LT", "75"), "")
        self.assertEqual(sgc.evaluate_condition("75.4", "XX", "75"), "")

    def test_changed_threshold_is_re_evaluated_bound_to_analysis_value(self):
        payload = project_status_payload("75.4", status="ERROR", threshold="76")
        rows = sgc.effective_conditions(payload, show_99(error="75"))
        self.assertEqual(rows, [("new_coverage", "75.4", "75", "OK")])

    def test_unchanged_threshold_keeps_stored_verdict(self):
        payload = project_status_payload("75.4", status="ERROR", threshold="76")
        rows = sgc.effective_conditions(payload, show_99(error="76"))
        self.assertEqual(rows, [("new_coverage", "75.4", "76", "ERROR")])

    def test_other_changed_condition_is_re_evaluated(self):
        payload = {
            "projectStatus": {
                "status": "ERROR",
                "conditions": [
                    {
                        "status": "ERROR",
                        "metricKey": "new_duplicated_lines_density",
                        "comparator": "GT",
                        "actualValue": "1.87572",
                        "errorThreshold": "1",
                    }
                ],
            }
        }
        show = {
            "conditions": [
                {
                    "metric": "new_duplicated_lines_density",
                    "op": "GT",
                    "error": "3",
                }
            ]
        }
        rows = sgc.effective_conditions(payload, show)
        self.assertEqual(
            rows, [("new_duplicated_lines_density", "1.87572", "3", "OK")]
        )

    def test_absent_gate_definition_keeps_stored_rows(self):
        payload = project_status_payload("75.4", status="ERROR", threshold="76")
        rows = sgc.effective_conditions(payload, None)
        self.assertEqual(rows, [("new_coverage", "75.4", "76", "ERROR")])


class PlanTest(unittest.TestCase):
    def test_absent_condition_creates(self):
        decision = sgc.plan({"conditions": []}, 75)
        self.assertEqual(decision.action, sgc.ACTION_CREATE)
        self.assertEqual(decision.threshold, 75)

    def test_same_threshold_is_noop(self):
        decision = sgc.plan(show_99(error="75"), 75)
        self.assertEqual(decision.action, sgc.ACTION_NOOP)
        self.assertEqual(decision.condition_id, "AaJxm9xYWhGKJUh36akL")

    def test_numeric_equality_is_noop(self):
        decision = sgc.plan(show_10x(error_threshold=75), 75)
        self.assertEqual(decision.action, sgc.ACTION_NOOP)

    def test_different_threshold_updates(self):
        decision = sgc.plan(show_99(error="80"), 75)
        self.assertEqual(decision.action, sgc.ACTION_UPDATE)
        self.assertEqual(decision.current, "80")
        self.assertEqual(decision.condition_id, "AaJxm9xYWhGKJUh36akL")

    def test_condition_without_id_is_skipped(self):
        decision = sgc.plan(show_99(cond_id=""), 75)
        self.assertEqual(decision.action, sgc.ACTION_SKIP)
        self.assertIn("no id", decision.reason)


class RunTest(unittest.TestCase):
    """run() with a canned Sonar at the _request boundary."""

    def use(self, **kwargs):
        return _use_fake(self, **kwargs)

    def call_run(self, **kwargs):
        out = io.StringIO()
        kwargs.setdefault("analysis_id", ANALYSIS_ID)
        code = sgc.run(HOST, "tok", out=out.write, **kwargs)
        return code, out.getvalue()

    def test_update_posts_full_condition_bound_to_this_analysis(self):
        sonar = self.use(show=show_99(error="80"))
        code, text = self.call_run()
        self.assertEqual(code, 0)
        posts = sonar.posts()
        self.assertEqual(len(posts), 1)
        self.assertIn(sgc.UPDATE_PATH, posts[0]["url"])
        self.assertEqual(
            posts[0]["data"],
            {
                "id": "AaJxm9xYWhGKJUh36akL",
                "metric": "new_coverage",
                "op": "LT",
                "error": "75",
            },
        )
        self.assertIn("updated new_coverage < 75", text)
        self.assertIn(f"analysisId={ANALYSIS_ID}", " ".join(sonar.get_urls()))
        self.assertFalse(any("/api/measures/component" in url for url in sonar.get_urls()))
        self.assertFalse(any(OTHER_ANALYSIS_ID in url for url in sonar.get_urls()))

    def test_uses_current_analysis_not_project_latest(self):
        def project_status(url):
            if f"analysisId={ANALYSIS_ID}" in url:
                return project_status_payload("71.9", threshold="80")
            return project_status_payload("90.0", threshold="80")

        sonar = self.use(show=show_99(error="80"), project_status=project_status)
        code, text = self.call_run()
        self.assertEqual(code, 0)
        posts = sonar.posts()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["data"]["error"], "71")
        self.assertIn("new_coverage=71.9", text)
        status_urls = [u for u in sonar.get_urls() if sgc.PROJECT_STATUS_PATH in u]
        self.assertEqual(len(status_urls), 1)
        self.assertIn(f"analysisId={ANALYSIS_ID}", status_urls[0])

    def test_report_task_binds_alignment_to_ce_analysis(self):
        path = _report_task_file()
        self.addCleanup(os.unlink, path)
        sonar = self.use(show=show_99(error="80"))
        out = io.StringIO()
        code = sgc.run(
            HOST, "tok", report_task_path=path, poll_interval=0, out=out.write
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts()[0]["data"]["error"], "75")
        self.assertIn(f"{sgc.CE_TASK_PATH}?id={CE_TASK_ID}", " ".join(sonar.get_urls()))
        self.assertIn(f"analysisId={ANALYSIS_ID}", " ".join(sonar.get_urls()))

    def test_no_analysis_warns_and_leaves_gate(self):
        sonar = self.use(show=show_99(error="80"))
        out = io.StringIO()
        code = sgc.run(HOST, "tok", out=out.write)
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertEqual(sonar.calls, [])
        self.assertIn("refusing to use the project-wide latest analysis", out.getvalue())

    def test_create_posts_gate_id(self):
        sonar = self.use(show={"conditions": []})
        code, text = self.call_run()
        self.assertEqual(code, 0)
        data = sonar.posts()[0]["data"]
        self.assertEqual(data["gateId"], "AaBGMA1IkXJj3H-5iteA")
        self.assertEqual(data["metric"], "new_coverage")
        self.assertEqual(data["op"], "LT")
        self.assertEqual(data["error"], "75")
        self.assertIn("created new_coverage < 75", text)

    def test_absent_condition_bootstraps_then_aligns(self):
        sonar = self.use(
            show_sequence=[
                {"conditions": []},
                show_99(error="80", cond_id="cond-new"),
            ],
            project_status_sequence=[
                project_status_payload(include_condition=False),
                project_status_payload("75.7"),
            ],
        )
        code, text = self.call_run()
        self.assertEqual(code, 0)
        posts = sonar.posts()
        self.assertEqual(len(posts), 2)
        self.assertIn(sgc.CREATE_PATH, posts[0]["url"])
        self.assertEqual(posts[0]["data"]["error"], "80")
        self.assertIn(sgc.UPDATE_PATH, posts[1]["url"])
        self.assertEqual(posts[1]["data"]["id"], "cond-new")
        self.assertEqual(posts[1]["data"]["error"], "75")
        self.assertIn("created new_coverage < 75", text)

    def test_noop_sends_no_post(self):
        sonar = self.use()
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("already set: no change", text)

    def test_dry_run_sends_no_post(self):
        sonar = self.use(show=show_99(error="80"))
        code, text = self.call_run(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("dry-run: would update", text)

    def test_missing_actual_value_warns_and_leaves_gate(self):
        sonar = self.use(
            show=show_99(),
            project_status=project_status_payload(include_condition=False),
        )
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("actualValue is absent", text)

    def test_lookup_failure_warns_and_leaves_gate(self):
        sonar = self.use(lookup="not json")
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("::warning::quality gate lookup failed", text)

    def test_show_failure_warns_and_leaves_gate(self):
        sonar = self.use(show="")
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("::warning::quality gate show failed", text)

    def test_status_failure_warns_and_leaves_gate(self):
        sonar = self.use(project_status="not json")
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("quality gate status for analysis", text)

    def test_failed_update_warns_not_raises(self):
        sonar = self.use(
            show=show_99(error="80"),
            post=(403, '{"errors":[{"msg":"Insufficient privileges"}]}'),
        )
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertIn("::warning::could not update", text)
        self.assertIn("403", text)

    def test_failed_create_warns_not_raises(self):
        sonar = self.use(show={"conditions": []}, post=(400, '{"errors":[]}'))
        code, text = self.call_run()
        self.assertEqual(code, 0)
        self.assertIn("::warning::could not create", text)

    def test_project_key_is_used_in_queries(self):
        sonar = self.use()
        self.call_run(project="other")
        get_urls = sonar.get_urls()
        self.assertTrue(any("project=other" in url for url in get_urls))


class CheckGateTest(unittest.TestCase):
    def call_check(self, **kwargs):
        out = io.StringIO()
        kwargs.setdefault("analysis_id", ANALYSIS_ID)
        code = sgc.check_gate(HOST, "tok", out=out.write, **kwargs)
        return code, out.getvalue()

    def test_ok_returns_zero_and_prints_conditions(self):
        sonar = _use_fake(self, project_status=project_status_payload("76.1", threshold="76"))
        code, text = self.call_check()
        self.assertEqual(code, 0)
        self.assertIn(f"analysis {ANALYSIS_ID}", text)
        self.assertIn("status for analysis", text)
        self.assertIn("OK", text)
        self.assertIn("new_coverage=76.1", text)
        self.assertIn(f"analysisId={ANALYSIS_ID}", " ".join(sonar.get_urls()))

    def test_error_returns_gate_failed(self):
        _use_fake(
            self,
            project_status=project_status_payload("71.9", status="ERROR", threshold="76"),
            show=show_99(error="76"),
        )
        code, text = self.call_check()
        self.assertEqual(code, sgc.EXIT_GATE_FAILED)
        self.assertIn("ERROR", text)

    def test_aligned_threshold_does_not_fail_stale_gate_status(self):
        # The first main run after alignment: CE stored ERROR at threshold 76
        # before alignment set the current condition to 75. The check must use
        # this analysis's actualValue 75.4 against the current 75 threshold.
        sonar = _use_fake(
            self,
            project_status=project_status_payload("75.4", status="ERROR", threshold="76"),
            show=show_99(error="75"),
        )
        code, text = self.call_check()
        self.assertEqual(code, 0)
        self.assertIn("status for analysis", text)
        self.assertIn("OK", text)
        self.assertIn("threshold 75", text)
        self.assertIn("re-evaluated changed conditions", text)
        self.assertIn(f"analysisId={ANALYSIS_ID}", " ".join(sonar.get_urls()))

    def test_aligned_threshold_keeps_other_failures(self):
        payload = project_status_payload("75.4", status="OK", threshold="76")
        payload["projectStatus"]["conditions"].append(
            {
                "status": "ERROR",
                "metricKey": "new_reliability_rating",
                "comparator": "GT",
                "actualValue": "2",
                "errorThreshold": "1",
            }
        )
        _use_fake(
            self,
            project_status=payload,
            show={
                "conditions": [
                    {"metric": "new_coverage", "op": "LT", "error": "75"},
                    {"metric": "new_reliability_rating", "op": "GT", "error": "1"},
                ]
            },
        )
        code, text = self.call_check()
        self.assertEqual(code, sgc.EXIT_GATE_FAILED)
        self.assertIn("ERROR", text)
        self.assertIn("new_reliability_rating=2", text)

    def test_unreadable_gate_definition_falls_back_to_stored_status(self):
        _use_fake(
            self,
            project_status=project_status_payload("75.4", status="ERROR", threshold="76"),
            show="not json",
        )
        code, text = self.call_check()
        self.assertEqual(code, sgc.EXIT_GATE_FAILED)
        self.assertIn("using stored gate status", text)

    def test_unresolved_analysis_returns_gate_failed(self):
        _use_fake(self)
        code, text = self.call_check(analysis_id=None, report_task_path=None)
        self.assertEqual(code, sgc.EXIT_GATE_FAILED)
        self.assertIn("::error::cannot verify quality gate", text)

    def test_status_failure_returns_gate_failed(self):
        _use_fake(self, project_status="not json")
        code, text = self.call_check()
        self.assertEqual(code, sgc.EXIT_GATE_FAILED)
        self.assertIn("::error::quality gate status", text)


class HttpContractTest(unittest.TestCase):
    """A local server pins the header and body the script really sends."""

    def test_basic_auth_and_form_body(self):
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - stdlib contract
                length = int(self.headers.get("Content-Length", "0"))
                seen["path"] = self.path
                seen["auth"] = self.headers.get("Authorization")
                seen["type"] = self.headers.get("Content-Type")
                seen["body"] = self.rfile.read(length).decode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}{sgc.UPDATE_PATH}"
            status, _ = sgc._request(
                "POST",
                url,
                "tok",
                data={"id": "c1", "metric": "new_coverage", "op": "LT", "error": "75"},
            )
        finally:
            server.server_close()
        self.assertEqual(status, 200)
        self.assertEqual(seen["path"], sgc.UPDATE_PATH)
        self.assertTrue(seen["auth"].startswith("Basic "))
        self.assertIn("application/x-www-form-urlencoded", seen["type"])
        self.assertIn("id=c1", seen["body"])
        self.assertIn("error=75", seen["body"])


class CliTest(unittest.TestCase):
    def test_env_fallbacks_ok(self):
        sonar = FakeSonar()
        code, out, _ = _run_cli(
            sonar,
            ["--analysis-id", ANALYSIS_ID],
            env={"SONAR_HOST_URL": HOST, "SONAR_GATE_ADMIN_TOKEN": "admin"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.calls[0]["token"], "admin")
        self.assertIn("already set", out)

    def test_sonar_token_is_the_last_fallback(self):
        sonar = FakeSonar()
        code, _, _ = _run_cli(
            sonar,
            ["--analysis-id", ANALYSIS_ID],
            env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.calls[0]["token"], "ci")

    def test_missing_host_is_usage_error(self):
        code, _, err = _run_cli(
            FakeSonar(),
            ["--analysis-id", ANALYSIS_ID],
            env={"SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, sgc.EXIT_USAGE)
        self.assertIn("SONAR_HOST_URL", err)

    def test_missing_token_is_usage_error(self):
        code, _, err = _run_cli(
            FakeSonar(),
            ["--analysis-id", ANALYSIS_ID],
            env={"SONAR_HOST_URL": HOST},
        )
        self.assertEqual(code, sgc.EXIT_USAGE)
        self.assertIn("token", err)

    def test_missing_report_and_analysis_is_usage_error(self):
        code, _, err = _run_cli(
            FakeSonar(),
            [],
            env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, sgc.EXIT_USAGE)
        self.assertIn("--report-task or --analysis-id", err)

    def test_host_flag_overrides_env(self):
        sonar = FakeSonar()
        code, _, _ = _run_cli(
            sonar,
            ["--analysis-id", ANALYSIS_ID, "--host-url", HOST],
            env={"SONAR_HOST_URL": "http://elsewhere:9000", "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertTrue(sonar.calls[0]["url"].startswith(HOST))

    def test_dry_run_flag(self):
        sonar = FakeSonar(show=show_99(error="80"))
        code, out, _ = _run_cli(
            sonar,
            ["--analysis-id", ANALYSIS_ID, "--dry-run"],
            env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("dry-run", out)

    def test_check_gate_flag(self):
        sonar = FakeSonar()
        code, out, _ = _run_cli(
            sonar,
            ["--analysis-id", ANALYSIS_ID, "--check-gate"],
            env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertIn("quality gate status", out)
        self.assertEqual(sonar.posts(), [])


class WiringTest(unittest.TestCase):
    """The workflow must call this script, not carry the parsing itself."""

    @classmethod
    def setUpClass(cls):
        with open(WORKFLOW, "r", encoding="utf-8") as handle:
            cls.workflow = handle.read()
        with open(MAKEFILE, "r", encoding="utf-8") as handle:
            cls.makefile = handle.read()

    def test_workflow_calls_the_script(self):
        self.assertIn("python3 bin/ci/sonar_gate_condition.py", self.workflow)

    def test_inline_gate_curl_is_gone(self):
        self.assertNotIn("/api/qualitygates/update_condition", self.workflow)
        self.assertNotIn("/api/qualitygates/create_condition", self.workflow)
        self.assertNotIn("/tmp/qg-", self.workflow)

    def test_gate_step_still_requires_push_or_dispatch(self):
        self.assertIn(
            "if: steps.sonar-preflight.outputs.ready == 'true' && "
            "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')",
            self.workflow,
        )

    def test_workflow_passes_the_admin_token_env(self):
        self.assertIn(
            "SONAR_GATE_ADMIN_TOKEN: ${{ secrets.SONAR_GATE_ADMIN_TOKEN }}",
            self.workflow,
        )

    def test_alignment_runs_after_scan_with_report_task(self):
        scan_at = self.workflow.index("- name: SonarQube scan (vanadium CI)")
        align_at = self.workflow.index(
            "- name: Align new_coverage quality-gate condition with this scan's analysis"
        )
        self.assertLess(scan_at, align_at)
        self.assertIn(
            '--report-task "$GITHUB_WORKSPACE/.scannerwork/report-task.txt"',
            self.workflow,
        )

    def test_scanner_does_not_wait_before_alignment(self):
        self.assertNotIn("sonar.qualitygate.wait=true", self.workflow)
        self.assertNotIn("-Dsonar.qualitygate.timeout", self.workflow)

    def test_check_gate_runs_after_alignment(self):
        align_at = self.workflow.index(
            "- name: Align new_coverage quality-gate condition with this scan's analysis"
        )
        check_at = self.workflow.index(
            "- name: Verify quality gate for this scan's analysis (nexus)"
        )
        self.assertLess(align_at, check_at)
        self.assertIn("--check-gate", self.workflow)

    def test_workflow_resets_scanner_workspace(self):
        self.assertIn("rm -rf coverage .scannerwork", self.workflow)

    def test_makefile_runs_these_tests(self):
        self.assertIn("bin/tests/test_sonar_gate_condition.py", self.makefile)


if __name__ == "__main__":
    unittest.main()
