"""Hermetic pre-flight gate tests for bin/ci/sonar_preflight.py.

Background (DBA record f8b7f689): the vanadium-sonar workflow runs on label
[self-hosted, Linux]; when the vanadium runner is offline, the titanium
runner picks the job up and sonar-scanner then fails against the unreachable
SonarQube server — a network condition masquerading as a code failure, red
on every PR and on main while off the home network. The pre-flight script
probes DNS/TCP/HTTP and lets the workflow skip-with-warning instead.

Pinned behaviors (hermetic — no network, no real hostnames):
- URL parsing: scheme/host extraction, implicit ports (80/443), explicit
  ports, rejects non-http(s) schemes and hostless URLs
- DNS layer: gaierror -> green skip (server/network unreachability), reason
  names the host
- TCP layer: refusal and timeout -> green skip, reason names host:port
- HTTP layer: 200 + "status":"UP" -> READY; 5xx HTTPError -> green skip
  (server unavailable); 4xx -> hard failure; URLError/timeout -> green skip
- HTTP readiness: a 200 is not enough. 200 + any other status (STARTING,
  DOWN, ...) -> green skip with the reported status in the reason; 200 with
  an empty, non-JSON, status-less, or unreadable body -> green skip. This is
  the post-reboot race: the runner starts before SonarQube finishes booting
  and answers 200 while still STARTING
- Settings endpoint auth: missing/blank SONAR_TOKEN and HTTP 401/403 ->
  OUTCOME_FAIL (hard configuration/auth failure, never a green skip)
- Settings endpoint server failures: HTTP 5xx, timeout, empty or unreadable
  body -> OUTCOME_SKIP (green skip); HTTP 4xx (other than 401/403) -> fail
- Invalid SONAR_HOST_URL and unexpected exceptions -> OUTCOME_FAIL (hard
  failure, never raised, never a green skip)
- CLI contract: --host-url overrides env; missing both -> exit 1 (usage,
  stderr message); server/network unreachable -> exit 2 with ::warning:: on
  stdout; missing/rejected token or config failure -> exit 3 with ::error::
  on stdout and no skip warning; ready -> exit 0, no annotation
- Workflow contract: only exit 2 sets ready=false (green skip); exit 3 and
  other non-zero exits fail the job
- Probe is read-only: no writes, no side effects

Run:
  python3 -m pytest bin/tests/test_sonar_preflight.py -v
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import os
import socket
import subprocess
import sys
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO_ROOT, "bin", "ci", "sonar_preflight.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("sonar_preflight", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pf = _load_module()


class UrlParsingTest(unittest.TestCase):
    def test_implicit_http_port(self):
        self.assertEqual(pf._split_host_port("http://sonar.lab"), ("sonar.lab", 80))

    def test_implicit_https_port(self):
        self.assertEqual(
            pf._split_host_port("https://sonar.lab"), ("sonar.lab", 443)
        )

    def test_explicit_port(self):
        self.assertEqual(
            pf._split_host_port("http://sonar.lab:9000"), ("sonar.lab", 9000)
        )

    def test_trailing_path_ignored_for_host_port(self):
        self.assertEqual(
            pf._split_host_port("http://sonar.lab:9000/"), ("sonar.lab", 9000)
        )

    def test_rejects_non_http_scheme(self):
        with self.assertRaises(ValueError):
            pf._split_host_port("ftp://sonar.lab")

    def test_rejects_hostless(self):
        with self.assertRaises(ValueError):
            pf._split_host_port("http:///path")


class ProbeDnsLayerTest(unittest.TestCase):
    TOKEN = "test-sonar-token"

    def test_dns_failure_not_ready(self):
        with mock.patch.object(
            pf.socket, "getaddrinfo", side_effect=socket.gaierror("name unknown")
        ):
            result = pf.probe_sonar("http://vanadium-nope:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("vanadium-nope", result.reason)
        self.assertIn("DNS", result.reason)

    def test_dns_oserror_not_ready(self):
        with mock.patch.object(
            pf.socket, "getaddrinfo", side_effect=OSError("no route")
        ):
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("DNS", result.reason)


class ProbeTcpLayerTest(unittest.TestCase):
    TOKEN = "test-sonar-token"

    def test_connection_refused_not_ready(self):
        with mock.patch.object(pf.socket, "getaddrinfo"), mock.patch.object(
            pf.socket, "create_connection", side_effect=ConnectionRefusedError()
        ):
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("vanadium:9000", result.reason)
        self.assertIn("TCP", result.reason)

    def test_tcp_timeout_not_ready(self):
        with mock.patch.object(pf.socket, "getaddrinfo"), mock.patch.object(
            pf.socket, "create_connection", side_effect=TimeoutError()
        ):
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("TCP", result.reason)


class ProbeHttpLayerTest(unittest.TestCase):
    TOKEN = "test-sonar-token"
    SETTINGS_BODY = b"sonar.forceAuthentication=true\n"

    def _make_response(self, status=200, body=b'{"status":"UP"}', read_exc=None):
        resp = mock.Mock()
        resp.status = status
        resp.read = (
            mock.Mock(return_value=body)
            if read_exc is None
            else mock.Mock(side_effect=read_exc)
        )
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)
        return resp

    def _http_ctx(
        self,
        status=200,
        exc=None,
        body=b'{"status":"UP"}',
        read_exc=None,
        settings_status=200,
        settings_exc=None,
        settings_body=SETTINGS_BODY,
        settings_read_exc=None,
        captured=None,
    ):
        """Patch create_connection to succeed and urlopen to serve status/settings."""

        def _urlopen(req, timeout=None):
            url = getattr(req, "full_url", str(req))
            if captured is not None:
                captured.append(req)
            if url.endswith(pf.SETTINGS_PATH):
                if settings_exc is not None:
                    raise settings_exc
                return self._make_response(
                    status=settings_status,
                    body=settings_body,
                    read_exc=settings_read_exc,
                )
            if exc is not None:
                raise exc
            return self._make_response(status=status, body=body, read_exc=read_exc)

        opener = mock.Mock(side_effect=_urlopen)
        ctx = mock.patch.object(pf.socket, "getaddrinfo"), mock.patch.object(
            pf.socket, "create_connection"
        ), mock.patch.object(pf.urllib.request, "urlopen", opener)
        return ctx

    def _probe(self, token=TOKEN, **kwargs):
        with contextlib.ExitStack() as stack:
            for cm in self._http_ctx(**kwargs):
                stack.enter_context(cm)
            return pf.probe_sonar("http://vanadium:9000", token)

    def test_status_200_ready(self):
        ready, reason = self._probe()
        self.assertTrue(ready)
        self.assertIn("reachable", reason)
        # readiness is named in the reason, not just the HTTP code
        self.assertTrue(reason.startswith("SonarQube"))
        self.assertIn("status UP", reason)
        self.assertIn("settings endpoint OK", reason)

    def test_settings_request_uses_basic_auth_and_never_leaks_token(self):
        captured = []
        ready, reason = self._probe(captured=captured)
        self.assertTrue(ready)
        self.assertNotIn(self.TOKEN, reason)
        settings_reqs = [
            req for req in captured if req.full_url.endswith(pf.SETTINGS_PATH)
        ]
        self.assertEqual(len(settings_reqs), 1)
        self.assertEqual(
            settings_reqs[0].get_header("Authorization"),
            pf._basic_auth_header(self.TOKEN),
        )

    def test_basic_auth_header_encodes_token_as_username(self):
        header = pf._basic_auth_header("abc:123")
        self.assertTrue(header.startswith("Basic "))
        decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
        self.assertEqual(decoded, "abc:123:")

    def test_settings_500_not_ready(self):
        err = urllib.error.HTTPError(
            "http://vanadium:9000" + pf.SETTINGS_PATH,
            500,
            "internal server error",
            {},
            io.BytesIO(b""),
        )
        result = self._probe(settings_exc=err)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("500", result.reason)

    def test_settings_401_is_auth_failure(self):
        err = urllib.error.HTTPError(
            "http://vanadium:9000" + pf.SETTINGS_PATH,
            401,
            "unauthorized",
            {},
            io.BytesIO(b""),
        )
        result = self._probe(settings_exc=err)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("401", result.reason)
        self.assertIn("configuration/auth problem", result.reason)
        self.assertIn("SONAR_TOKEN", result.reason)
        self.assertNotIn(self.TOKEN, result.reason)

    def test_settings_403_is_auth_failure(self):
        err = urllib.error.HTTPError(
            "http://vanadium:9000" + pf.SETTINGS_PATH,
            403,
            "forbidden",
            {},
            io.BytesIO(b""),
        )
        result = self._probe(settings_exc=err)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("403", result.reason)
        self.assertIn("configuration/auth problem", result.reason)

    def test_settings_missing_token_is_auth_failure(self):
        result = self._probe(token=None)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("SONAR_TOKEN", result.reason)
        self.assertIn("configuration/auth problem", result.reason)

    def test_settings_blank_token_is_auth_failure(self):
        result = self._probe(token="   ")
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn("SONAR_TOKEN", result.reason)
        self.assertIn("configuration/auth problem", result.reason)

    def test_settings_timeout_not_ready(self):
        result = self._probe(settings_exc=TimeoutError("timed out"))
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("HTTP settings check failed", result.reason)

    def test_settings_empty_body_not_ready(self):
        result = self._probe(settings_body=b"")
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("empty body", result.reason)

    def test_settings_unreadable_body_not_ready(self):
        result = self._probe(settings_read_exc=OSError("connection reset"))
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("could not be read", result.reason)

    def test_settings_non_200_response_not_ready(self):
        result = self._probe(settings_status=502)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("502", result.reason)

    def test_settings_404_is_config_failure(self):
        result = self._probe(settings_status=404)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn(pf.SETTINGS_PATH, result.reason)
        self.assertIn("404", result.reason)

    def test_status_200_but_starting_is_not_ready(self):
        """The measured post-reboot body: 200, still booting."""
        result = self._probe(
            body=b'{"version":"9.9.8.100196","status":"STARTING"}'
        )
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("STARTING", result.reason)
        self.assertIn("not UP", result.reason)

    def test_status_200_but_down_is_not_ready(self):
        result = self._probe(body=b'{"status":"DOWN"}')
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("DOWN", result.reason)

    def test_status_up_is_matched_case_insensitively(self):
        ready, _ = self._probe(body=b'{"status":"up"}')
        self.assertTrue(ready)

    def test_empty_body_is_not_ready(self):
        ready, reason = self._probe(body=b"")
        self.assertFalse(ready)
        self.assertIn("empty body", reason)

    def test_non_json_body_is_not_ready(self):
        ready, reason = self._probe(body=b"<html>proxy</html>")
        self.assertFalse(ready)
        self.assertIn("not JSON", reason)

    def test_body_without_status_field_is_not_ready(self):
        ready, reason = self._probe(body=b'{"id":"abc","version":"9.9"}')
        self.assertFalse(ready)
        self.assertIn("no 'status' field", reason)

    def test_non_object_body_is_not_ready(self):
        ready, reason = self._probe(body=b'["UP"]')
        self.assertFalse(ready)
        self.assertIn("not a JSON object", reason)

    def test_unreadable_body_is_not_ready(self):
        ready, reason = self._probe(read_exc=OSError("connection reset"))
        self.assertFalse(ready)
        self.assertIn("could not be read", reason)

    def test_status_503_answered_not_ready(self):
        with contextlib.ExitStack() as stack:
            for cm in self._http_ctx(
                exc=urllib.error.HTTPError(
                    "http://vanadium:9000/api/system/status", 503, "unavailable", {}, io.BytesIO(b"")
                )
            ):
                stack.enter_context(cm)
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        # The server answered — the reason must say HTTP, not "unreachable"
        self.assertIn("503", result.reason)

    def test_status_404_is_config_failure(self):
        err = urllib.error.HTTPError(
            "http://vanadium:9000/api/system/status",
            404,
            "not found",
            {},
            io.BytesIO(b""),
        )
        with contextlib.ExitStack() as stack:
            for cm in self._http_ctx(exc=err):
                stack.enter_context(cm)
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn("404", result.reason)

    def test_urlerror_not_ready(self):
        with contextlib.ExitStack() as stack:
            for cm in self._http_ctx(
                exc=urllib.error.URLError("connection timed out")
            ):
                stack.enter_context(cm)
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_SKIP)
        self.assertIn("HTTP status check failed", result.reason)

    def test_unexpected_exception_failsafe_not_ready(self):
        with contextlib.ExitStack() as stack:
            for cm in self._http_ctx(exc=RuntimeError("boom")):
                stack.enter_context(cm)
            result = pf.probe_sonar("http://vanadium:9000", self.TOKEN)
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn("unexpected", result.reason)

    def test_invalid_url_not_ready_never_raises(self):
        result = pf.probe_sonar("gopher://weird")
        self.assertFalse(result.ready)
        self.assertEqual(result.outcome, pf.OUTCOME_FAIL)
        self.assertIn("invalid SONAR_HOST_URL", result.reason)


class CliContractTest(unittest.TestCase):
    def _run_cli(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = pf.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_missing_url_is_usage_error_exit_1(self):
        code, _, err = self._run_cli([])
        self.assertEqual(code, pf.EXIT_USAGE)
        self.assertIn("SONAR_HOST_URL", err)

    def test_env_fallback(self):
        with mock.patch.object(
            pf,
            "probe_sonar",
            return_value=pf.ProbeResult(pf.OUTCOME_READY, "ok (probe stub)"),
        ) as probe:
            code, out, _ = self._run_cli([], env={"SONAR_HOST_URL": "http://env-host:9000"})
        self.assertEqual(code, pf.EXIT_READY)
        self.assertEqual(probe.call_args[0][0], "http://env-host:9000")
        self.assertNotIn("::warning::", out)

    def test_env_token_passed_to_probe_and_not_printed(self):
        token = "super-secret-sonar-token"
        with mock.patch.object(
            pf,
            "probe_sonar",
            return_value=pf.ProbeResult(pf.OUTCOME_READY, "ok (probe stub)"),
        ) as probe:
            code, out, _ = self._run_cli(
                [],
                env={
                    "SONAR_HOST_URL": "http://env-host:9000",
                    "SONAR_TOKEN": token,
                },
            )
        self.assertEqual(code, pf.EXIT_READY)
        self.assertEqual(probe.call_args[0][1], token)
        self.assertNotIn(token, out)

    def test_cli_missing_token_fails_exit_3_with_error_annotation(self):
        code, out, _ = self._run_cli(
            ["--host-url", "http://vanadium:9000"], env={}
        )
        self.assertEqual(code, pf.EXIT_CONFIG_ERROR)
        self.assertIn("::error::sonar pre-flight failed", out)
        self.assertNotIn("::warning::sonar skipped", out)
        self.assertIn(pf.SETTINGS_PATH, out)
        self.assertIn("SONAR_TOKEN", out)

    def test_cli_blank_token_fails_exit_3(self):
        code, out, _ = self._run_cli(
            ["--host-url", "http://vanadium:9000"], env={"SONAR_TOKEN": "   "}
        )
        self.assertEqual(code, pf.EXIT_CONFIG_ERROR)
        self.assertIn("::error::sonar pre-flight failed", out)
        self.assertNotIn("::warning::sonar skipped", out)

    def test_cli_rejected_token_fails_exit_3_without_leaking_token(self):
        token = ProbeHttpLayerTest.TOKEN
        err = urllib.error.HTTPError(
            "http://vanadium:9000" + pf.SETTINGS_PATH,
            401,
            "unauthorized",
            {},
            io.BytesIO(b""),
        )
        ctx = ProbeHttpLayerTest()._http_ctx(settings_exc=err)
        with contextlib.ExitStack() as stack:
            for cm in ctx:
                stack.enter_context(cm)
            code, out, _ = self._run_cli(
                ["--host-url", "http://vanadium:9000"],
                env={"SONAR_TOKEN": token},
            )
        self.assertEqual(code, pf.EXIT_CONFIG_ERROR)
        self.assertIn("::error::sonar pre-flight failed", out)
        self.assertIn("401", out)
        self.assertIn("SONAR_TOKEN", out)
        self.assertNotIn("::warning::sonar skipped", out)
        self.assertNotIn(token, out)

    def test_cli_flag_overrides_env(self):
        with mock.patch.object(
            pf,
            "probe_sonar",
            return_value=pf.ProbeResult(pf.OUTCOME_READY, "ok (probe stub)"),
        ) as probe:
            self._run_cli(
                ["--host-url", "http://flag-host:9000"],
                env={"SONAR_HOST_URL": "http://env-host:9000"},
            )
        self.assertEqual(probe.call_args[0][0], "http://flag-host:9000")

    def test_not_ready_exit_2_with_warning_annotation(self):
        with mock.patch.object(
            pf,
            "probe_sonar",
            return_value=pf.ProbeResult(
                pf.OUTCOME_SKIP, "DNS resolution failed for vanadium: oh no"
            ),
        ):
            code, out, _ = self._run_cli(["--host-url", "http://vanadium:9000"])
        self.assertEqual(code, pf.EXIT_NOT_READY)
        self.assertIn("::warning::sonar skipped", out)
        self.assertIn("DNS resolution failed for vanadium", out)
        self.assertNotIn("::error::", out)

    def test_starting_exits_2_with_the_reported_status_in_the_annotation(self):
        ctx = ProbeHttpLayerTest()._http_ctx(
            body=b'{"version":"9.9.8.100196","status":"STARTING"}'
        )
        with contextlib.ExitStack() as stack:
            for cm in ctx:
                stack.enter_context(cm)
            code, out, _ = self._run_cli(
                ["--host-url", "http://vanadium:9000"],
                env={"SONAR_TOKEN": ProbeHttpLayerTest.TOKEN},
            )
        self.assertEqual(code, pf.EXIT_NOT_READY)
        self.assertIn("::warning::sonar skipped", out)
        self.assertIn("STARTING", out)
        self.assertNotIn("::error::", out)

    def test_ready_exit_0_no_warning(self):
        with mock.patch.object(
            pf,
            "probe_sonar",
            return_value=pf.ProbeResult(
                pf.OUTCOME_READY, "SonarQube reachable at X (status 200)"
            ),
        ):
            code, out, _ = self._run_cli(["--host-url", "http://vanadium:9000"])
        self.assertEqual(code, pf.EXIT_READY)
        self.assertIn("sonar-preflight:", out)
        self.assertNotIn("::warning::", out)
        self.assertNotIn("::error::", out)


class WorkflowWiringTest(unittest.TestCase):
    """The workflow must actually honor the gate — pin the contract."""

    def test_workflow_has_preflight_step_and_gate(self):
        wf_path = os.path.join(REPO_ROOT, ".github", "workflows", "vanadium-sonar.yml")
        with open(wf_path, "r", encoding="utf-8") as fh:
            wf = fh.read()
        # pre-flight step exists, runs before the scan and receives the same
        # secret-backed host URL required by the CLI contract.
        self.assertIn("bin/ci/sonar_preflight.py", wf)
        self.assertIn(
            "id: sonar-preflight\n"
            "        env:\n"
            "          SONAR_HOST_URL: ${{ secrets.SONAR_HOST_URL }}\n"
            "          SONAR_TOKEN: ${{ secrets.SONAR_TOKEN }}",
            wf,
        )
        # The scan must NOT set sonar.projectVersion. Setting it makes the
        # live 9.9.8 instance assign no leak period, which empties every
        # new_* metric and turns the gate into a vacuous pass (#1000/#1001,
        # reproduced on a clean scratch project). Without it the server
        # computes a period and the gate measures real code.
        self.assertNotIn("-Dsonar.projectVersion", wf)
        self.assertNotIn("SONAR_NEW_CODE_VERSION", wf)
        # scan + scanner-install steps are gated on the probe result
        self.assertIn("steps.sonar-preflight.outputs.ready", wf)
        # Only exit 2 (server/network unreachability) sets ready=false and
        # produces a green skip. Exit 3 (missing/rejected token or config
        # failure) and every other non-zero exit fail the step/job.
        self.assertIn("::warning::", wf)
        self.assertIn("status=0", wf)
        self.assertIn("python3 bin/ci/sonar_preflight.py || status=$?", wf)
        self.assertIn(
            'elif [ "$status" -eq 2 ]; then\n'
            '            echo "ready=false" >> "$GITHUB_OUTPUT"\n'
            '          else\n'
            '            echo "::error::sonar pre-flight failed (exit $status) — not a reachability skip"\n'
            '            exit "$status"\n'
            '          fi',
            wf,
        )
        self.assertNotIn("if python3 bin/ci/sonar_preflight.py; then", wf)
        # probe failure cannot silently pass the gate: continuation is NOT set
        self.assertNotIn("continue-on-error: true", wf)

    def test_job_takes_any_self_hosted_linux_runner(self):
        """The `sonar` check must never queue forever on one offline box.

        Pinning the `vanadium` label meant no runner could take the job while
        that box was down (PR #1193, 2026-12-10: queued 35+ minutes, runner
        offline, no verdict either way). The label is now the generic
        [self-hosted, Linux], which both runners carry; the pre-flight above
        keeps the fallback run honest by skipping the scan with a warning.
        """
        wf_path = os.path.join(REPO_ROOT, ".github", "workflows", "vanadium-sonar.yml")
        with open(wf_path, "r", encoding="utf-8") as fh:
            wf = fh.read()
        self.assertIn("runs-on: [self-hosted, Linux]", wf)
        self.assertNotIn("runs-on: [self-hosted, vanadium]", wf)


class ScriptExecutesTest(unittest.TestCase):
    """End-to-end subprocess run: real interpreter, mocked nothing."""

    def test_subprocess_missing_env_exit_1(self):
        env = {k: v for k, v in os.environ.items() if k != "SONAR_HOST_URL"}
        r = subprocess.run(
            [sys.executable, SCRIPT],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("SONAR_HOST_URL", r.stderr)

    def test_subprocess_unreachable_host_exit_2(self):
        # reserved documentation host is guaranteed non-routable and, more
        # importantly, not resolvable in the CI sandbox; the probe must come
        # back not-ready (exit 2), not crash. A token is present so this
        # tests network unreachability, not missing-token config failure.
        env = dict(os.environ)
        env.pop("SONAR_HOST_URL", None)
        env["SONAR_TOKEN"] = "test-sonar-token"
        r = subprocess.run(
            [sys.executable, SCRIPT, "--host-url", "http://sonar-preflight-invalid.invalid:9000"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("::warning::", r.stdout)

    def test_subprocess_missing_token_exit_3_with_error_annotation(self):
        # Missing token is checked before any network call, so this is
        # deterministic and never touches DNS/TCP/HTTP.
        env = {k: v for k, v in os.environ.items() if k not in ("SONAR_HOST_URL", "SONAR_TOKEN")}
        r = subprocess.run(
            [sys.executable, SCRIPT, "--host-url", "http://vanadium:9000"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(r.returncode, 3)
        self.assertIn("::error::sonar pre-flight failed", r.stdout)
        self.assertNotIn("::warning::sonar skipped", r.stdout)


if __name__ == "__main__":
    unittest.main()
