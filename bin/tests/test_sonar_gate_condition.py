"""Hermetic tests for bin/ci/sonar_gate_condition.py.

Background (2026-12-14): the new_coverage quality-gate alignment was inline
bash in .github/workflows/vanadium-sonar.yml and needed four repairs in one
day. Its parsing broke on every SonarQube response shape it met:

  - 9.9 conditions: {id, metric, op, error}
  - 10.x conditions: {id, metricKey, op, errorThreshold}
  - measures: {value}, {period: {value}}, {periods: [{value}]}

The script owns that parsing now. These tests pin it without a network:

- gate lookup: id extracted; absent/odd payloads raise ValueError
- measure extraction: all three shapes; absent metric -> ""
- threshold: floor(value), capped at 80; non-numeric/NaN/inf raise
- condition lookup: 9.9 and 10.x shapes; missing conditions -> None
- plan: absent -> create; equal -> noop; different -> update; no id -> skip
- run: create/update POST bodies carry gateId or id plus metric, op and error;
  noop and dry-run send no POST; lookup/measure/show/HTTP failures warn and
  never raise or fail the build
- HTTP contract: basic auth header and form-encoded body reach a local server
- CLI: env fallbacks, missing host/token -> exit 1, ::warning:: on stdout
- wiring: the workflow calls the script and keeps the push/dispatch-only gate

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
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO_ROOT, "bin", "ci", "sonar_gate_condition.py")
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "vanadium-sonar.yml")
MAKEFILE = os.path.join(REPO_ROOT, "Makefile")
HOST = "http://vanadium:9000"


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


def measures_99(value="75.7"):
    return {"component": {"key": "nexus", "measures": [{"metric": "new_coverage", "value": value}]}}


def measures_period(value="75.7"):
    return {"component": {"measures": [{"metric": "new_coverage", "period": {"value": value}}]}}


def measures_periods(value="75.7"):
    return {"component": {"measures": [{"metric": "new_coverage", "periods": [{"value": value}]}]}}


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


class FakeSonar:
    """Serve canned GET responses and record every call."""

    def __init__(self, lookup=None, measures=None, show=None, post=(200, "{}")):
        self.get_routes = {
            sgc.LOOKUP_PATH: lookup if lookup is not None else json.dumps(lookup_payload()),
            sgc.MEASURES_PATH: measures if measures is not None else json.dumps(measures_99()),
            sgc.SHOW_PATH: show if show is not None else json.dumps(show_99()),
        }
        self.post_response = post
        self.calls = []

    def __call__(self, method, url, token, data=None, timeout=sgc.REQUEST_TIMEOUT):
        self.calls.append({"method": method, "url": url, "token": token, "data": data})
        if method != "GET":
            return self.post_response
        for path, payload in self.get_routes.items():
            if path in url:
                return 200, payload if isinstance(payload, str) else json.dumps(payload)
        raise AssertionError(f"unexpected GET {url}")

    def posts(self):
        return [call for call in self.calls if call["method"] == "POST"]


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


class MeasureShapeTest(unittest.TestCase):
    def test_99_value_shape(self):
        self.assertEqual(sgc.parse_new_coverage(measures_99("75.7")), "75.7")

    def test_numeric_value(self):
        payload = {"component": {"measures": [{"metric": "new_coverage", "value": 75}]}}
        self.assertEqual(sgc.parse_new_coverage(payload), "75")

    def test_period_shape(self):
        self.assertEqual(sgc.parse_new_coverage(measures_period("75.7")), "75.7")

    def test_periods_shape(self):
        self.assertEqual(sgc.parse_new_coverage(measures_periods("75.7")), "75.7")

    def test_other_metric_ignored(self):
        payload = {
            "component": {
                "measures": [
                    {"metric": "coverage", "value": "8.1"},
                    {"metric": "new_coverage", "value": "75.7"},
                ]
            }
        }
        self.assertEqual(sgc.parse_new_coverage(payload), "75.7")

    def test_absent_metric_is_empty(self):
        payload = {"component": {"measures": [{"metric": "coverage", "value": "8.1"}]}}
        self.assertEqual(sgc.parse_new_coverage(payload), "")

    def test_shape_misses_are_empty(self):
        for payload in (None, {}, [], {"component": None}, {"errors": []}):
            self.assertEqual(sgc.parse_new_coverage(payload), "")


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
        sonar = FakeSonar(**kwargs)
        patcher = mock.patch.object(sgc, "_request", sonar)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sonar

    def test_update_posts_full_condition(self):
        sonar = self.use(show=json.dumps(show_99(error="80")))
        out = io.StringIO()
        code = sgc.run(HOST, "tok", out=out.write)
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
        self.assertIn("updated new_coverage < 75", out.getvalue())

    def test_create_posts_gate_id(self):
        sonar = self.use(show=json.dumps({"conditions": []}))
        out = io.StringIO()
        sgc.run(HOST, "tok", out=out.write)
        data = sonar.posts()[0]["data"]
        self.assertEqual(data["gateId"], "AaBGMA1IkXJj3H-5iteA")
        self.assertEqual(data["metric"], "new_coverage")
        self.assertEqual(data["op"], "LT")
        self.assertEqual(data["error"], "75")
        self.assertIn("created new_coverage < 75", out.getvalue())

    def test_noop_sends_no_post(self):
        sonar = self.use()
        out = io.StringIO()
        sgc.run(HOST, "tok", out=out.write)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("already set: no change", out.getvalue())

    def test_dry_run_sends_no_post(self):
        sonar = self.use(show=json.dumps(show_99(error="80")))
        out = io.StringIO()
        sgc.run(HOST, "tok", dry_run=True, out=out.write)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("dry-run: would update", out.getvalue())

    def test_missing_measure_warns_and_leaves_gate(self):
        sonar = self.use(measures=json.dumps({"component": {"measures": []}}))
        out = io.StringIO()
        self.assertEqual(sgc.run(HOST, "tok", out=out.write), 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("::warning::new_coverage measure is absent", out.getvalue())

    def test_lookup_failure_warns_and_leaves_gate(self):
        sonar = self.use(lookup="not json")
        out = io.StringIO()
        self.assertEqual(sgc.run(HOST, "tok", out=out.write), 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("::warning::quality gate lookup failed", out.getvalue())

    def test_show_failure_warns_and_leaves_gate(self):
        sonar = self.use(show="")
        out = io.StringIO()
        self.assertEqual(sgc.run(HOST, "tok", out=out.write), 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("::warning::quality gate show failed", out.getvalue())

    def test_failed_update_warns_not_raises(self):
        sonar = self.use(
            show=json.dumps(show_99(error="80")),
            post=(403, '{"errors":[{"msg":"Insufficient privileges"}]}'),
        )
        out = io.StringIO()
        self.assertEqual(sgc.run(HOST, "tok", out=out.write), 0)
        text = out.getvalue()
        self.assertIn("::warning::could not update", text)
        self.assertIn("403", text)

    def test_failed_create_warns_not_raises(self):
        sonar = self.use(show=json.dumps({"conditions": []}), post=(400, '{"errors":[]}'))
        out = io.StringIO()
        self.assertEqual(sgc.run(HOST, "tok", out=out.write), 0)
        self.assertIn("::warning::could not create", out.getvalue())

    def test_project_key_is_used_in_queries(self):
        sonar = self.use()
        sgc.run(HOST, "tok", project="other", out=io.StringIO().write)
        get_urls = [call["url"] for call in sonar.calls if call["method"] == "GET"]
        self.assertTrue(any("component=other" in url for url in get_urls))
        self.assertTrue(any("project=other" in url for url in get_urls))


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
            [],
            env={"SONAR_HOST_URL": HOST, "SONAR_GATE_ADMIN_TOKEN": "admin"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.calls[0]["token"], "admin")
        self.assertIn("already set", out)

    def test_sonar_token_is_the_last_fallback(self):
        sonar = FakeSonar()
        code, _, _ = _run_cli(sonar, [], env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"})
        self.assertEqual(code, 0)
        self.assertEqual(sonar.calls[0]["token"], "ci")

    def test_missing_host_is_usage_error(self):
        code, _, err = _run_cli(FakeSonar(), [], env={"SONAR_TOKEN": "ci"})
        self.assertEqual(code, sgc.EXIT_USAGE)
        self.assertIn("SONAR_HOST_URL", err)

    def test_missing_token_is_usage_error(self):
        code, _, err = _run_cli(FakeSonar(), [], env={"SONAR_HOST_URL": HOST})
        self.assertEqual(code, sgc.EXIT_USAGE)
        self.assertIn("token", err)

    def test_host_flag_overrides_env(self):
        sonar = FakeSonar()
        code, _, _ = _run_cli(
            sonar,
            ["--host-url", HOST],
            env={"SONAR_HOST_URL": "http://elsewhere:9000", "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertTrue(sonar.calls[0]["url"].startswith(HOST))

    def test_dry_run_flag(self):
        sonar = FakeSonar(show=json.dumps(show_99(error="80")))
        code, out, _ = _run_cli(
            sonar,
            ["--dry-run"],
            env={"SONAR_HOST_URL": HOST, "SONAR_TOKEN": "ci"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(sonar.posts(), [])
        self.assertIn("dry-run", out)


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

    def test_makefile_runs_these_tests(self):
        self.assertIn("bin/tests/test_sonar_gate_condition.py", self.makefile)


if __name__ == "__main__":
    unittest.main()
