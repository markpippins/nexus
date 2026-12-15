"""Tests for the scheduler's SonarQube work-source probe and task binding.

Companion to ``test_scheduler_runner.py``, which pins the evaluator, cron
matcher, launch construction and the shadow/real agreement. This file covers
the READ-ONLY probe paths the tick consults before launching a Planner:

- ``_dotenv_values`` — the minimal KEY=VALUE reader the systemd unit relies on
  so the token does not have to live in the unit file;
- ``sonar_settings`` — env wins over the checkout-local files, and there is no
  built-in host default (an unconfigured install must refuse, not guess);
- ``probe_sonar_findings`` — every not-ready branch (unreachable, non-200,
  missing token, bad payload) and the ready path.

The probe is a refusal gate: a branch that silently reports "ready" launches a
Planner with no work source behind it. Each test therefore pins the exact
reason string, not just ``ready is False``.

Also covered here: the two refusal paths of ``_resolve_task_binding`` that the
main suite does not reach — a bound entry with no connection, and a lookup that
raises — plus ``launch_agent``'s construction-failure result. Those are the
same "must not launch" guarantee, one layer down.

No network: ``urlopen`` is monkeypatched with an in-memory response.
"""

import json
import os
import urllib.error
from pathlib import Path

import pytest

from tackle import agent_scheduler_runner as asr
from tackle.agent_scheduler_runner import (
    Runner,
    SonarProbe,
    _dotenv_values,
    probe_sonar_findings,
    sonar_settings,
)


# ── _dotenv_values ──────────────────────────────────────────────────────


class TestDotenvValues:
    def test_reads_assignments_and_strips_quotes(self, tmp_path):
        env = tmp_path / "sonar.env"
        env.write_text(
            "# comment line\n"
            "\n"
            "SONAR_HOST_URL=https://vanadium:9000\n"
            "SONAR_TOKEN='se cret'\n"
            'SONAR_LOGIN="user"\n'
            "TRAILING=  spaced value  \n",
            encoding="utf-8",
        )
        assert _dotenv_values(env) == {
            "SONAR_HOST_URL": "https://vanadium:9000",
            "SONAR_TOKEN": "se cret",
            "SONAR_LOGIN": "user",
            "TRAILING": "spaced value",
        }

    def test_keeps_equals_signs_inside_a_value(self, tmp_path):
        env = tmp_path / "sonar.env"
        env.write_text("TOKEN=a=b=c\n", encoding="utf-8")
        assert _dotenv_values(env) == {"TOKEN": "a=b=c"}

    def test_ignores_lines_without_an_assignment(self, tmp_path):
        env = tmp_path / "sonar.env"
        env.write_text("NO_EQUALS_HERE\n  # indented comment\nKEY=value\n", encoding="utf-8")
        assert _dotenv_values(env) == {"KEY": "value"}

    def test_missing_file_is_an_empty_mapping_not_an_error(self, tmp_path):
        assert _dotenv_values(tmp_path / "absent.env") == {}

    def test_directory_path_is_survivable(self, tmp_path):
        # OSError covers IsADirectoryError too; a bad NEXUS_SONAR_ENV_FILE must
        # not take the tick down.
        assert _dotenv_values(tmp_path) == {}


# ── sonar_settings ─────────────────────────────────────────────────────


class TestSonarSettings:
    @pytest.fixture(autouse=True)
    def _no_real_dotenv(self, monkeypatch):
        # Keep the suite hermetic: the checkout this runs in has a populated
        # typescript/sonar-mcp/.env, and reading it would make the precedence
        # assertions depend on the developer's machine.
        monkeypatch.setattr(asr, "_DOTENV_CANDIDATES", ())

    def test_environment_wins_over_the_file(self, monkeypatch, tmp_path):
        env = tmp_path / "sonar.env"
        env.write_text("SONAR_HOST_URL=https://from-file\nSONAR_TOKEN=file-token\n", encoding="utf-8")
        monkeypatch.setenv("NEXUS_SONAR_ENV_FILE", str(env))
        monkeypatch.setenv("SONAR_HOST_URL", "https://from-env/")
        monkeypatch.setenv("SONAR_TOKEN", "env-token")
        assert sonar_settings() == ("https://from-env", "env-token")

    def test_file_fills_only_what_the_environment_leaves_empty(self, monkeypatch, tmp_path):
        env = tmp_path / "sonar.env"
        env.write_text("SONAR_HOST_URL=https://from-file/\nSONAR_TOKEN=file-token\n", encoding="utf-8")
        monkeypatch.setenv("NEXUS_SONAR_ENV_FILE", str(env))
        monkeypatch.setenv("SONAR_HOST_URL", "https://from-env")
        monkeypatch.delenv("SONAR_TOKEN", raising=False)
        monkeypatch.delenv("SONAR_LOGIN", raising=False)
        assert sonar_settings() == ("https://from-env", "file-token")

    def test_login_alias_is_accepted(self, monkeypatch):
        monkeypatch.delenv("SONAR_HOST_URL", raising=False)
        monkeypatch.delenv("SONAR_BASE_URL", raising=False)
        monkeypatch.delenv("SONAR_TOKEN", raising=False)
        monkeypatch.setenv("SONAR_BASE_URL", "https://base")
        monkeypatch.setenv("SONAR_LOGIN", "login-token")
        assert sonar_settings() == ("https://base", "login-token")

    def test_no_configured_host_yields_empty_url_and_no_token(self, monkeypatch):
        for name in (
            "SONAR_HOST_URL",
            "SONAR_BASE_URL",
            "SONAR_TOKEN",
            "SONAR_LOGIN",
            "NEXUS_SONAR_ENV_FILE",
        ):
            monkeypatch.delenv(name, raising=False)
        assert sonar_settings() == ("", None)


# ── probe_sonar_findings ───────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return self._body


def _patch_urlopen(monkeypatch, handler):
    """Route the probe's urlopen calls through ``handler(url)``.

    The module imports ``urllib.request`` (not the symbol), so patching the
    attribute on the module object is what the probe sees. monkeypatch puts it
    back afterwards.
    """
    calls = []

    def fake_urlopen(request, timeout=None):
        url = getattr(request, "full_url", str(request))
        calls.append(url)
        return handler(url, timeout)

    monkeypatch.setattr(asr.urllib.request, "urlopen", fake_urlopen)
    return calls


class TestProbeSonarFindings:
    def test_unconfigured_host_refuses_before_any_request(self, monkeypatch):
        calls = _patch_urlopen(monkeypatch, lambda url, timeout: _FakeResponse())
        probe = probe_sonar_findings(base_url="", token="t")
        assert probe == SonarProbe(False, None, "no Sonar host configured (SONAR_HOST_URL)")
        assert calls == []

    def test_non_200_status_endpoint_is_not_ready(self, monkeypatch):
        _patch_urlopen(monkeypatch, lambda url, timeout: _FakeResponse(status=503))
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe == SonarProbe(False, None, "status endpoint HTTP 503")

    def test_status_http_error_is_reported_with_its_code(self, monkeypatch):
        def handler(url, timeout):
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe.ready is False
        assert probe.reason == "status endpoint answered HTTP 403"

    def test_unreachable_server_is_reported_as_such(self, monkeypatch):
        def handler(url, timeout):
            raise urllib.error.URLError("connection refused")

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe.ready is False
        assert probe.reason.startswith("SonarQube unreachable at https://sonar:")

    def test_missing_token_is_not_ready_after_liveness_passes(self, monkeypatch):
        calls = _patch_urlopen(monkeypatch, lambda url, timeout: _FakeResponse())
        probe = probe_sonar_findings(base_url="https://sonar", token=None, timeout=1)
        assert probe == SonarProbe(False, None, "no Sonar token configured (SONAR_TOKEN/SONAR_LOGIN)")
        assert len(calls) == 1  # only the status endpoint was called

    def test_issue_search_http_error_is_not_ready(self, monkeypatch):
        def handler(url, timeout):
            if url.endswith(asr.SONAR_STATUS_PATH):
                return _FakeResponse()
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe == SonarProbe(False, None, "issue search answered HTTP 401")

    def test_malformed_issue_payload_is_not_ready(self, monkeypatch):
        def handler(url, timeout):
            if url.endswith(asr.SONAR_STATUS_PATH):
                return _FakeResponse()
            return _FakeResponse(body=b"<html>proxy error</html>")

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe.ready is False
        assert probe.reason.startswith("issue search failed:")

    def test_issue_payload_without_an_integer_total_is_not_ready(self, monkeypatch):
        def handler(url, timeout):
            if url.endswith(asr.SONAR_STATUS_PATH):
                return _FakeResponse()
            return _FakeResponse(body=b'{"total": "3"}')

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar", token="t")
        assert probe == SonarProbe(False, None, "issue search returned no total")

    def test_ready_probe_reports_the_open_finding_count(self, monkeypatch):
        seen = []

        def handler(url, timeout):
            seen.append(url)
            if url.endswith(asr.SONAR_STATUS_PATH):
                return _FakeResponse()
            return _FakeResponse(body=json.dumps({"total": 7}).encode())

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://sonar/", token="t", project_key="nexus")
        assert probe == SonarProbe(True, 7, "7 open finding(s) for project nexus")
        # The probe must ask only for UNRESOLVED findings of this project.
        issues_url = seen[1]
        assert "/api/issues/search" in issues_url
        assert "resolved=false" in issues_url
        assert "projectKeys=nexus" in issues_url

    def test_unresolved_url_is_never_built_from_the_environment_when_parallel(
        self, monkeypatch
    ):
        # Guards the argument-passing contract: explicit base_url/token must not
        # be overwritten by whatever sonar_settings() would return.
        monkeypatch.setattr(asr, "sonar_settings", lambda: ("https://wrong", "wrong"))
        seen = []

        def handler(url, timeout):
            seen.append(url)
            return _FakeResponse(body=b'{"total": 0}')

        _patch_urlopen(monkeypatch, handler)
        probe = probe_sonar_findings(base_url="https://right", token="t")
        assert probe.ready is True
        assert all(url.startswith("https://right") for url in seen)


# ── bound-task refusal paths + launch construction ─────────────────────


class _BrokenConn:
    """A connection whose cursor cannot be obtained (server gone away)."""

    def cursor(self):
        raise RuntimeError("connection lost")


class TestBindingRefusals:
    def test_bound_entry_without_a_connection_refuses(self):
        task, problem = Runner()._resolve_task_binding(
            {"role": "planner", "task_slug": "nightshift"}
        )
        assert task is None
        assert "no database connection" in problem

    def test_lookup_failure_refuses_instead_of_falling_back_to_the_title(self):
        runner = Runner()
        runner._conn = _BrokenConn()
        task, problem = runner._resolve_task_binding(
            {"role": "planner", "task_slug": "nightshift"}
        )
        assert task is None
        assert "lookup failed: connection lost" in problem

    def test_launch_agent_returns_an_error_result_when_construction_fails(self, monkeypatch):
        runner = Runner()

        def boom(entry, task=None):
            raise ValueError("no body_md")

        monkeypatch.setattr(runner, "_launch_command", boom)
        result = runner.launch_agent({"id": 12, "role": "planner"})
        assert result == {"status": "error", "error": "no body_md"}

    def test_launch_agent_reports_a_launched_pid(self, monkeypatch, tmp_path):
        runner = Runner()
        # Keep the fake pid out of the real transcript/run directories.
        monkeypatch.setattr(asr, "AGENT_LOG_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(asr, "AGENT_RUN_DIR", str(tmp_path / "logs" / "runs"))
        monkeypatch.setattr(
            runner, "_launch_command", lambda entry, task=None: (["/bin/true"], "/work/agent")
        )

        class _Proc:
            pid = 4242

        monkeypatch.setattr(asr.subprocess, "Popen", lambda *a, **kw: _Proc())
        result = runner.launch_agent({"id": 13, "role": "planner"})
        assert result["status"] == "launched"
        assert result["pid"] == 4242
        # The launch now keeps a PTY transcript; the path travels with the result
        # so an operator can find the agent's output after the oneshot tick.
        assert result["log"].startswith(asr.AGENT_LOG_DIR)
        assert "planner" in os.path.basename(result["log"])
