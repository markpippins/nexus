#!/usr/bin/env python3
"""Boot-shim tests for Track 2 — Multi-Planner Scoped Leases, Inbox, Blackboard & Timeclock.

Pins V247 multi-session isolation invariants:
  - --scope defaults to 'default' (or NEXUS_ROLE_SCOPE env)
  - --session-id defaults to FREEBUFF_SESSION_ID or auto-generates
    '<role>:<scope>:<pid>' when scope != 'default' (stays None when scope == 'default')
  - Two concurrent planners (--scope gestalt, --scope rust) never renew each
    other's lease, issue with their own scope + holder_session_id, send distinct
    session_ids to Timeclock POST /clock-in, pass scope to inbox MCP tools, and
    pass scope to blackboard render/advance
  - Backwards-compat: when scope == 'default', MCP/blackboard calls omit `scope`
    so legacy servers and mocked tests keep working unchanged
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import types
import unittest
from unittest import mock

_SELF_DIR = os.path.dirname(os.path.abspath(__file__))

_spec = importlib.util.spec_from_file_location(
    "freebuff_boot", os.path.join(_SELF_DIR, "..", "freebuff-boot.py"))
freebuff_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(freebuff_boot)

Boot = freebuff_boot.Boot


def _mcp_result(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class _RecordingClient:
    calls: list = []

    def __init__(self, *a, **kw):
        pass

    def call(self, tool, args=None):
        type(self).calls.append((tool, args))
        handler = getattr(type(self), "on_" + tool, None)
        if handler:
            return handler(args)
        raise AssertionError(f"unexpected tool call: {tool}")


def _install(**handlers):
    cls = type("PatchedMcpClient", (_RecordingClient,), dict(handlers))
    cls.calls = []
    return cls


def _boot(**kw):
    defaults = dict(
        role="planner",
        model="freebuff/buffy",
        channel="interactive",
        ttl=14400,
        budget=10,
        lease_policy="auto",
        update_pointer=True,
        limit=20,
        dry_run=False,
        strict=False,
    )
    defaults.update(kw)
    return Boot(**defaults)


class TestScopedMultiPlannerBoot(unittest.TestCase):
    def test_default_scope_and_session_id_backwards_compat(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FREEBUFF_SESSION_ID", None)
            os.environ.pop("NEXUS_ROLE_SCOPE", None)
            b = _boot()
            self.assertEqual(b.scope, "default")
            self.assertIsNone(b.session_id)

    def test_non_default_scope_auto_generates_session_id(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FREEBUFF_SESSION_ID", None)
            b = _boot(scope="gestalt")
            self.assertEqual(b.scope, "gestalt")
            self.assertEqual(b.session_id, f"planner:gestalt:{os.getpid()}")

    def test_explicit_session_id_overrides_auto_generation(self):
        b = _boot(scope="rust", session_id="custom-rust-sid-42")
        self.assertEqual(b.scope, "rust")
        self.assertEqual(b.session_id, "custom-rust-sid-42")

    def test_scoped_planners_do_not_renew_each_others_lease(self):
        # Active lease exists for planner@interactive in scope 'gestalt'.
        # A planner booting with --scope rust MUST issue a fresh lease for 'rust',
        # never renew 'gestalt'.
        gestalt_lease = {
            "id": "lease-gestalt-1",
            "role": "planner",
            "channel": "interactive",
            "scope": "gestalt",
            "status": "ACTIVE",
        }
        fake = _install(
            on_role_lease_status=lambda a: _mcp_result({"items": [gestalt_lease]}),
            on_role_lease_issue=lambda a: _mcp_result({"id": "lease-rust-2", **a}),
        )
        with mock.patch.object(freebuff_boot, "McpClient", fake):
            b = _boot(scope="rust", session_id="sid-rust")
            with contextlib.redirect_stdout(io.StringIO()):
                b.lease()

        self.assertEqual(b.lease_id, "lease-rust-2")
        tools = [t for t, _ in fake.calls]
        self.assertEqual(tools, ["role_lease_status", "role_lease_issue"])
        self.assertEqual(fake.calls[0][1]["scope"], "rust")
        self.assertEqual(fake.calls[1][1]["scope"], "rust")
        self.assertEqual(fake.calls[1][1]["holder_session_id"], "sid-rust")

    def test_scoped_planner_renews_own_scope_lease(self):
        gestalt_lease = {
            "id": "lease-gestalt-1",
            "role": "planner",
            "channel": "interactive",
            "scope": "gestalt",
            "status": "ACTIVE",
        }
        fake = _install(
            on_role_lease_status=lambda a: _mcp_result({"items": [gestalt_lease]}),
            on_role_lease_renew=lambda a: _mcp_result({"id": "lease-gestalt-1"}),
        )
        with mock.patch.object(freebuff_boot, "McpClient", fake):
            b = _boot(scope="gestalt", session_id="sid-gestalt")
            with contextlib.redirect_stdout(io.StringIO()):
                b.lease()

        self.assertEqual(b.lease_id, "lease-gestalt-1")
        tools = [t for t, _ in fake.calls]
        self.assertEqual(tools, ["role_lease_status", "role_lease_renew"])

    def test_scoped_lease_precheck_degrades_when_only_other_scope_active(self):
        gestalt_lease = {
            "id": "lease-gestalt-1",
            "role": "planner",
            "channel": "interactive",
            "scope": "gestalt",
            "status": "ACTIVE",
        }
        fake = _install(
            on_role_lease_status=lambda a: _mcp_result({"items": [gestalt_lease]}),
        )
        with mock.patch.object(freebuff_boot, "McpClient", fake):
            b = _boot(scope="rust")
            with contextlib.redirect_stdout(io.StringIO()):
                b.lease_precheck()
        step = next(s for s in b.steps if s["step"] == "lease-precheck")
        self.assertEqual(step["status"], "degraded")
        self.assertIn("planner@interactive[rust]", step["detail"])
        self.assertIn("--scope rust", step["detail"])

    def test_clock_in_sends_session_id_for_scoped_sessions(self):
        posted = []

        def fake_http(url, method="GET", body=None, timeout=5.0):
            posted.append((url, method, body))
            return 200, {"success": True, "record": {"id": "shift-1"}}

        with mock.patch.object(freebuff_boot, "http_json", side_effect=fake_http):
            b1 = _boot(scope="gestalt", session_id="sid-gestalt")
            b2 = _boot(scope="rust", session_id="sid-rust")
            with contextlib.redirect_stdout(io.StringIO()):
                b1.clock_in()
                b2.clock_in()

        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0][2]["session_id"], "sid-gestalt")
        self.assertEqual(posted[1][2]["session_id"], "sid-rust")

    def test_clock_in_omits_session_id_when_default_and_unset(self):
        posted = []

        def fake_http(url, method="GET", body=None, timeout=5.0):
            posted.append(body)
            return 200, {"success": True, "record": {"id": "shift-0"}}

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FREEBUFF_SESSION_ID", None)
            with mock.patch.object(freebuff_boot, "http_json", side_effect=fake_http):
                b = _boot()
                with contextlib.redirect_stdout(io.StringIO()):
                    b.clock_in()

        self.assertNotIn("session_id", posted[0])

    def test_inbox_passes_scope_when_non_default_and_omits_when_default(self):
        fake = _install(
            on_nebula_get_inbox=lambda a: _mcp_result({
                "pointer": "2026-12-01T00:00:00.000Z",
                "items": [{"createdAt": 1796083200000, "recordType": "report", "title": "hi"}],
            }),
            on_nebula_set_inbox_pointer=lambda a: _mcp_result({"ok": True}),
        )
        with mock.patch.object(freebuff_boot, "McpClient", fake):
            b_scoped = _boot(scope="gestalt", update_pointer=True)
            b_default = _boot(scope="default", update_pointer=True)
            with contextlib.redirect_stdout(io.StringIO()):
                b_scoped.inbox()
                b_default.inbox()

        self.assertEqual(fake.calls[0], ("nebula_get_inbox", {"role": "planner", "limit": 20, "scope": "gestalt"}))
        self.assertEqual(fake.calls[1][0], "nebula_set_inbox_pointer")
        self.assertEqual(fake.calls[1][1]["scope"], "gestalt")
        self.assertEqual(fake.calls[2], ("nebula_get_inbox", {"role": "planner", "limit": 20}))
        self.assertNotIn("scope", fake.calls[3][1])

    def test_blackboard_passes_scope_when_non_default(self):
        captured = {}
        pkg = types.ModuleType("continuity")
        pkg.__path__ = []
        mod = types.ModuleType("continuity.blackboard")

        class _FakeCache:
            def __init__(self, **kw):
                pass

        def _render(role, dsn, cache=None, advance=False, model=None, scope="default"):
            captured["render_scope"] = scope
            return {
                "status": "ok",
                "cache": "miss",
                "format": f"blackboard [{role}:{scope}]: ...",
                "digest": {"role": role, "scope": scope},
            }

        def _advance(role, dsn, model=None, conn_factory=None, kinds=("inbox", "todo"), scope="default"):
            captured["advance_scope"] = scope
            return {"status": "ok", "advanced": 2, "scope": scope}

        mod.RedisCache = _FakeCache
        mod.render_role_digest = _render
        mod.advance_role_checkpoints = _advance

        with mock.patch.dict(sys.modules, {"continuity": pkg, "continuity.blackboard": mod}):
            b = _boot(scope="gestalt")
            with contextlib.redirect_stdout(io.StringIO()):
                b.blackboard_step()
                b.blackboard_advance_step()

        self.assertEqual(captured["render_scope"], "gestalt")
        self.assertEqual(captured["advance_scope"], "gestalt")

    def test_cli_parses_scope_and_session_id_flags(self):
        with mock.patch.dict(os.environ, {"NEXUS_ROLE_SCOPE": "env-scope"}, clear=False):
            with mock.patch.object(freebuff_boot.Boot, "run", return_value=0) as m_run:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = freebuff_boot.main([
                        "--role", "planner",
                        "--scope", "gestalt",
                        "--session-id", "cli-sid-1",
                        "--dry-run",
                        "--json",
                    ])
                self.assertEqual(rc, 0)
                self.assertTrue(m_run.called)
                parsed = json.loads(out.getvalue())
                self.assertEqual(parsed["scope"], "gestalt")
                self.assertEqual(parsed["session_id"], "cli-sid-1")


if __name__ == "__main__":
    unittest.main()
