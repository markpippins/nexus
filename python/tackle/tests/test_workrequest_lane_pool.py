"""Hermetic unittest suite for Pez Dispenser pool extensions in tackle.workrequest_lane.

Covers:
  - Per-claim R8.0 git worktree allocation (sibling `<repo>-worktrees/wr-<prefix>`,
    NEVER inside `repo_dir`, branch `wr/<prefix>`, safe non-git fallback).
  - Cleanup of clean no-diff worktrees vs preservation of dirty or committed
    branches for PR handoff.
  - Multi-claim admission-capacity drain loop stopping cleanly on empty queue,
    per-role cap, global cap, V238 headroom, or HTTP 429 capacity_denied.
  - Optional fail-closed `tackle.role_leases` budget consumption hook.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from tackle import workrequest_lane as lane


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows: list[tuple] = []

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, params))
        rows, names = self.conn.handler(sql, params)
        self._rows = rows
        self.description = [SimpleNamespace(name=n) for n in names] if names else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, handler):
        self.handler = handler
        self.executed: list[tuple[str, tuple]] = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


CLAIM_COLUMNS = [
    "claim_id", "request_id", "role", "title", "description", "context",
    "constraints", "request_kind", "prior_business_status", "lease_expires_at",
]


def make_claim(idx: int, role: str = "engineer") -> dict:
    return {
        "claim_id": f"{idx:08x}-1111-4111-8111-111111111111",
        "request_id": f"{idx:08x}-2222-4222-8222-222222222222",
        "role": role,
        "title": f"Work item #{idx}",
        "description": f"Execute work item #{idx}",
        "context": json.dumps({"objective": f"Complete #{idx}"}),
        "constraints": {},
        "request_kind": "build",
        "prior_business_status": "APPROVED",
        "lease_expires_at": "2026-12-29T22:00:00+00:00",
    }


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test Bot"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.invalid"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)


class TestClaimWorktreeIsolation(unittest.TestCase):
    def test_allocate_creates_sibling_worktree_never_inside_repo(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "nexus"
            _init_git_repo(repo)
            claim_id = "abcdef12-3456-4789-8abc-def012345678"

            alloc = lane.allocate_claim_worktree(repo, claim_id, base_ref="main")

            self.assertTrue(alloc["isolated"])
            wt_path = Path(alloc["work_dir"]).resolve()
            self.assertEqual(wt_path, (base / "nexus-worktrees" / "wr-abcdef12-345").resolve())
            self.assertNotIn(repo.resolve(), wt_path.parents)
            self.assertNotEqual(wt_path, repo.resolve())
            self.assertEqual(alloc["branch"], "wr/abcdef12-345")
            self.assertTrue((wt_path / "README.md").is_file())

    def test_worktree_root_inside_repo_raises_r80_value_error(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nexus"
            _init_git_repo(repo)
            with self.assertRaises(ValueError):
                lane.worktree_root_for(repo, worktree_root=repo / "worktrees")
            with self.assertRaises(ValueError):
                lane.allocate_claim_worktree(repo, "11111111-2222-3333-4444-555555555555", worktree_root=repo)

    def test_non_git_dir_falls_back_safely(self):
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "plain-dir"
            plain.mkdir()
            alloc = lane.allocate_claim_worktree(plain, "11111111-2222-3333-4444-555555555555")
            self.assertFalse(alloc["isolated"])
            self.assertEqual(alloc["work_dir"], str(plain))
            self.assertEqual(alloc["reason"], "not_a_git_repo")

    def test_cleanup_removes_clean_no_diff_worktree_and_empty_branch(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nexus"
            _init_git_repo(repo)
            alloc = lane.allocate_claim_worktree(repo, "aaaa1111-2222-4333-8444-555555555555", base_ref="main")
            wt_path = Path(alloc["work_dir"])
            self.assertTrue(wt_path.exists())

            outcome = lane.cleanup_claim_worktree(repo, wt_path, branch=alloc["branch"], base_ref="main")
            self.assertTrue(outcome["removed"])
            self.assertFalse(outcome["preserved"])
            self.assertEqual(outcome["reason"], "clean_no_diff")
            self.assertFalse(wt_path.exists())
            ref_check = subprocess.run(
                ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{alloc['branch']}"],
                check=False,
            )
            self.assertNotEqual(ref_check.returncode, 0)

    def test_cleanup_preserves_dirty_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nexus"
            _init_git_repo(repo)
            alloc = lane.allocate_claim_worktree(repo, "bbbb1111-2222-4333-8444-555555555555", base_ref="main")
            wt_path = Path(alloc["work_dir"])
            (wt_path / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")

            outcome = lane.cleanup_claim_worktree(repo, wt_path, branch=alloc["branch"], base_ref="main")
            self.assertFalse(outcome["removed"])
            self.assertTrue(outcome["preserved"])
            self.assertEqual(outcome["reason"], "dirty_worktree")
            self.assertTrue(wt_path.exists())

    def test_cleanup_preserves_committed_branch_for_pr_handoff(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nexus"
            _init_git_repo(repo)
            alloc = lane.allocate_claim_worktree(repo, "cccc1111-2222-4333-8444-555555555555", base_ref="main")
            wt_path = Path(alloc["work_dir"])
            (wt_path / "feature.py").write_text("print('hi')\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_path), "add", "feature.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt_path), "commit", "-m", "feat: add work"], check=True, capture_output=True)

            outcome = lane.cleanup_claim_worktree(repo, wt_path, branch=alloc["branch"], base_ref="main")
            self.assertFalse(outcome["removed"])
            self.assertTrue(outcome["preserved"])
            self.assertEqual(outcome["reason"], "has_commits")
            self.assertEqual(outcome["commits_ahead"], 1)
            self.assertTrue(wt_path.exists())

    def test_dispatch_claim_isolates_code_roles_and_cleans_up_on_capacity_denied(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nexus"
            _init_git_repo(repo)
            conn = FakeConn(lambda _sql, _params: ([], []))
            sent_payloads: list[dict] = []

            def ok_post(_url, payload):
                sent_payloads.append(payload)
                return 202, {"job_id": "job-wt-1"}

            res = lane.dispatch_claim(
                conn,
                {"role": "engineer", "project_dir": str(repo)},
                make_claim(1, role="engineer"),
                http_post=ok_post,
                isolate_worktree=True,
                base_ref="main",
            )
            self.assertEqual(res["status"], "dispatched")
            self.assertTrue(res["work_dir"].endswith("nexus-worktrees/wr-00000001-111"))
            self.assertEqual(sent_payloads[0]["work_dir"], res["work_dir"])
            self.assertTrue(Path(res["work_dir"]).exists())

            # A 429 capacity_denied cleans up the newly allocated clean worktree.
            res_denied = lane.dispatch_claim(
                conn,
                {"role": "builder", "project_dir": str(repo)},
                make_claim(2, role="builder"),
                http_post=lambda *_: (429, {"error": "capacity_denied"}),
                isolate_worktree=True,
                base_ref="main",
            )
            self.assertEqual(res_denied["status"], "queued")
            self.assertFalse((Path(td) / "nexus-worktrees" / "wr-00000002-111").exists())

            # Non-code-writing role does not allocate a worktree.
            analyst_payloads: list[dict] = []
            res_analyst = lane.dispatch_claim(
                conn,
                {"role": "analyst", "project_dir": str(repo)},
                make_claim(3, role="analyst"),
                http_post=lambda _u, p: analyst_payloads.append(p) or (202, {"job_id": "job-a"}),
                isolate_worktree=True,
                base_ref="main",
            )
            self.assertEqual(res_analyst["status"], "dispatched")
            self.assertEqual(analyst_payloads[0]["work_dir"], str(repo))


class TestCapacityDrainLoop(unittest.TestCase):
    def test_drains_multiple_claims_until_queue_empty(self):
        queues = {"engineer": [make_claim(1), make_claim(2), make_claim(3)]}

        def handler(sql, params):
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        dispatched_claims: list[str] = []

        def fake_post(_url, payload):
            dispatched_claims.append(payload["work_request_claim_id"])
            return 202, {"job_id": f"job-{len(dispatched_claims)}"}

        summary = lane.tick(
            conn,
            lanes=[{"role": "engineer", "enabled": True}],
            http_post=fake_post,
            max_claims_per_role=4,
            max_claims_per_tick=6,
        )
        self.assertEqual(summary["claimed"], 3)
        self.assertEqual(summary["dispatched"], 3)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(len(dispatched_claims), 3)

    def test_respects_per_role_and_global_caps_across_lanes(self):
        queues = {
            "engineer": [make_claim(i, "engineer") for i in range(1, 7)],
            "reviewer": [make_claim(i, "reviewer") for i in range(10, 16)],
        }

        def handler(sql, params):
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        counter = [0]

        def fake_post(_url, _payload):
            counter[0] += 1
            return 202, {"job_id": f"job-{counter[0]}"}

        summary = lane.tick(
            conn,
            lanes=[
                {"role": "engineer", "enabled": True},
                {"role": "reviewer", "enabled": True},
            ],
            http_post=fake_post,
            max_claims_per_role=4,
            max_claims_per_tick=6,
        )
        self.assertEqual(summary["dispatched"], 6)
        eng_items = [i for i in summary["items"] if i.get("role") == "engineer" and i.get("action") == "dispatched"]
        rev_items = [i for i in summary["items"] if i.get("role") == "reviewer" and i.get("action") == "dispatched"]
        self.assertEqual(len(eng_items), 4)
        self.assertEqual(len(rev_items), 2)

    def test_stops_immediately_on_v238_admission_denial(self):
        queues = {"engineer": [make_claim(1), make_claim(2), make_claim(3)]}

        def handler(sql, params):
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        calls = [0]

        def fake_post(_url, _payload):
            calls[0] += 1
            if calls[0] == 2:
                return 429, {"error": "capacity_denied", "admission": {"dimension": "global"}}
            return 202, {"job_id": f"job-{calls[0]}"}

        summary = lane.tick(
            conn,
            lanes=[{"role": "engineer", "enabled": True}],
            http_post=fake_post,
            max_claims_per_role=4,
            max_claims_per_tick=6,
        )
        self.assertEqual(summary["claimed"], 2)
        self.assertEqual(summary["dispatched"], 1)
        self.assertEqual(summary["queued"], 1)
        # 3rd queued item must remain untouched after admission denial
        self.assertEqual(len(queues["engineer"]), 1)

    def test_honors_v238_admission_headroom_before_claiming(self):
        queues = {"engineer": [make_claim(1), make_claim(2), make_claim(3)]}

        def handler(sql, params):
            if "FROM resolution.admission_limit" in sql:
                return [
                    ("global", "*", 6, 2, True),  # effective cap = 4
                    ("role", "*", 4, 0, True),    # effective cap = 4
                ], ["dimension", "dimension_key", "max_active", "reserved", "enabled"]
            if "work_request_admission_active" in sql:
                return [(2, 2)], ["global_active", "role_active"]  # 2 remaining
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        n = [0]
        summary = lane.tick(
            conn,
            lanes=[{"role": "engineer", "enabled": True}],
            http_post=lambda *_: (202, {"job_id": f"j-{n.__setitem__(0, n[0] + 1) or n[0]}"}),
            max_claims_per_role=4,
            max_claims_per_tick=6,
        )
        self.assertEqual(summary["dispatched"], 2)
        self.assertEqual(len(queues["engineer"]), 1)


class TestRoleLeaseBudgetHook(unittest.TestCase):
    def test_fails_closed_when_role_lease_missing(self):
        queues = {"engineer": [make_claim(1)]}

        def handler(sql, params):
            if "FROM tackle.role_leases" in sql:
                return [], ["id", "role", "channel", "model", "budget_units", "consumed_units", "window_end", "expires_at"]
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        summary = lane.tick(
            conn,
            lanes=[{"role": "engineer", "enabled": True}],
            http_post=lambda *_: (202, {"job_id": "unused"}),
            consume_role_lease_budget=True,
        )
        self.assertEqual(summary["claimed"], 0)
        self.assertEqual(summary["dispatched"], 0)
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["items"][0]["reason"], "LEASE_REQUIRED")
        self.assertEqual(len(queues["engineer"]), 1)

    def test_consumes_role_lease_units_and_stops_when_exhausted(self):
        lease_state = {
            "id": "99999999-9999-4999-8999-999999999999",
            "role": "engineer",
            "channel": "opencode",
            "model": "test-model",
            "budget_units": 2,
            "consumed_units": 0,
            "window_end": "2026-12-30T00:00:00+00:00",
            "expires_at": "2026-12-30T00:00:00+00:00",
            "status": "ACTIVE",
        }
        queues = {"engineer": [make_claim(1), make_claim(2), make_claim(3)]}

        def handler(sql, params):
            if "FROM tackle.role_leases" in sql:
                if lease_state["status"] != "ACTIVE":
                    return [], ["id", "role", "channel", "model", "budget_units", "consumed_units", "window_end", "expires_at"]
                return [
                    (
                        lease_state["id"],
                        lease_state["role"],
                        lease_state["channel"],
                        lease_state["model"],
                        lease_state["budget_units"],
                        lease_state["consumed_units"],
                        lease_state["window_end"],
                        lease_state["expires_at"],
                    )
                ], ["id", "role", "channel", "model", "budget_units", "consumed_units", "window_end", "expires_at"]
            if "UPDATE tackle.role_leases" in sql and "consumed_units = consumed_units + 1" in sql:
                if lease_state["status"] != "ACTIVE" or lease_state["consumed_units"] >= lease_state["budget_units"]:
                    return [], ["id", "role", "channel", "model", "consumed_units", "budget_units", "window_end"]
                lease_state["consumed_units"] += 1
                return [
                    (
                        lease_state["id"],
                        lease_state["role"],
                        lease_state["channel"],
                        lease_state["model"],
                        lease_state["consumed_units"],
                        lease_state["budget_units"],
                        lease_state["window_end"],
                    )
                ], ["id", "role", "channel", "model", "consumed_units", "budget_units", "window_end"]
            if "UPDATE tackle.role_leases" in sql and "release_reason = 'exhausted'" in sql:
                lease_state["status"] = "RELEASED"
                return [(lease_state["id"],)], ["id"]
            if "work_request_claim_next" in sql:
                q = queues.get(params[0], [])
                if q:
                    return [tuple(q.pop(0).values())], CLAIM_COLUMNS
                return [], CLAIM_COLUMNS
            return [], []

        conn = FakeConn(handler)
        prev = os.environ.get("WORKREQUEST_LANE_CONSUME_ROLE_LEASE")
        os.environ["WORKREQUEST_LANE_CONSUME_ROLE_LEASE"] = "1"
        try:
            job_num = [0]
            summary = lane.tick(
                conn,
                lanes=[{"role": "engineer", "enabled": True}],
                http_post=lambda *_: (202, {"job_id": f"j-{job_num.__setitem__(0, job_num[0] + 1) or job_num[0]}"}),
                max_claims_per_role=4,
                max_claims_per_tick=6,
            )
        finally:
            if prev is None:
                os.environ.pop("WORKREQUEST_LANE_CONSUME_ROLE_LEASE", None)
            else:
                os.environ["WORKREQUEST_LANE_CONSUME_ROLE_LEASE"] = prev

        self.assertEqual(summary["dispatched"], 2)
        self.assertEqual(lease_state["consumed_units"], 2)
        self.assertEqual(lease_state["status"], "RELEASED")
        self.assertEqual(len(queues["engineer"]), 1)
        self.assertEqual(summary["queued"], 1)


if __name__ == "__main__":
    unittest.main()
