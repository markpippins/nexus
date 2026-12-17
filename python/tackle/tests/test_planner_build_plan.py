"""Focused tests for the planner-side structured build-plan emitter.

The tests pin three things:

1. the committed JSON artifact is reproducible from its embedded steering text
   by the planner code path (not hand-written prose);
2. the emitted plan covers all four proof stages, with exactly one scheduled
   CLI lane and the role-targeted parity check as that lane's input;
3. the existing plan/ticket pipeline and planner grooming path stay untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tackle import planner_build_plan as bpm

REPO = Path(__file__).resolve().parents[3]
ARTIFACT = REPO / "docs" / "workrequest-first-proof-build-plan.json"
STEERING_ID = "f9ddc873-dc56-41c5-9ef6-7e54761c8da9"
STAGE_IDS = [
    "scheduled_lane_pickup",
    "harness_job_binding",
    "durable_outcome",
    "linked_followup",
]

SYNTHETIC_STEERING = (
    "Owner steering for a first proof. One scheduled CLI lane picks up one "
    "role-targeted parity check, binds it to a harness job, and records a "
    "durable outcome. Then the Planner uses that outcome to create one linked "
    "follow-up. Example (REST parity): a Tester check request runs against one "
    "surface and can lead to a Reviewer request. The plan and ticket pipeline "
    "keeps running under the existing ruling."
)


def _artifact() -> dict:
    return json.loads(ARTIFACT.read_text(encoding="utf-8"))


def test_committed_artifact_is_reproducible_from_steering_by_planner_code():
    artifact = _artifact()
    assert artifact["schema"] == bpm.SCHEMA
    assert artifact["artifact_type"] == "planner_build_plan"
    assert artifact["artifact_path"] == bpm.PLAN_ARTIFACT_PATH
    assert artifact["generated_by"]["planner_code"] == bpm.PLANNER_CODE

    source = artifact["source_steering"]
    assert source["record_id"] == STEERING_ID
    assert "First proof requested:" in source["content"]
    assert source["content_sha256"] == hashlib.sha256(
        source["content"].encode("utf-8")
    ).hexdigest()
    assert source["content_chars"] == len(source["content"])

    rebuilt = bpm.compile_build_plan(source)
    assert rebuilt == artifact


def test_plan_contract_covers_all_four_stages_and_exactly_one_lane():
    artifact = _artifact()
    assert artifact["proof_contract"] == {
        "scheduled_cli_lanes": 1,
        "lane_inputs": ["role_targeted_parity_check"],
        "parity_check_inputs": 1,
        "harness_job_bindings": 1,
        "durable_outcomes": 1,
        "linked_followups": 1,
        "max_followups_per_outcome": 1,
        "target_role": "devops",
        "follow_up_role": "builder",
    }
    stages = artifact["stages"]
    assert [stage["id"] for stage in stages] == STAGE_IDS
    assert [stage["ordinal"] for stage in stages] == [1, 2, 3, 4]
    assert stages[0]["depends_on"] == []
    assert stages[1]["depends_on"] == ["scheduled_lane_pickup"]
    assert stages[2]["depends_on"] == ["harness_job_binding"]
    assert stages[3]["depends_on"] == ["durable_outcome"]

    parity = stages[0]["inputs"][0]
    assert parity["kind"] == "role_targeted_parity_check"
    assert parity["target_role"] == "devops"
    assert parity["request_kind"] == "attestation"
    assert parity["compared_fields"] == [
        "id",
        "title",
        "description",
        "business_status",
    ]
    assert "work-requests" in parity["list_url"]
    assert "work-requests" in parity["detail_url"]
    assert parity["mode"] == "read-only"

    for stage in stages:
        assert stage["integration_points"]
        assert stage["repository_paths"]
        assert stage["failure_recovery"]
        assert stage["idempotency"]
        assert stage["verification"]


def test_plan_names_repo_artifacts_and_one_linked_followup():
    artifact = _artifact()
    stage_paths = {
        stage["id"]: set(stage["repository_paths"]) for stage in artifact["stages"]
    }
    assert "python/tackle/workrequest_lane.py" in stage_paths["scheduled_lane_pickup"]
    assert "systemd-user/nexus-workrequest-lane.timer" in stage_paths[
        "scheduled_lane_pickup"
    ]
    assert "typescript/harness-srv/src/workrequest-claims.ts" in stage_paths[
        "harness_job_binding"
    ]
    assert "bin/workrequest-outcome.py" in stage_paths["durable_outcome"]
    assert (
        "sql/V229__workrequest_outcome_atomic_followup.sql"
        in stage_paths["linked_followup"]
    )

    followup = artifact["stages"][3]["data_shapes"]["resolution.work_request_edge"]
    assert followup["edge_type"] == "caused_followup"
    assert followup["max_per_outcome"] == 1
    assert followup["unique_index"] == "uq_work_request_edge_caused_outcome"
    assert followup["metadata"]["created_by"] == "devops"
    assert "outcome_id" in followup["metadata"]
    assert artifact["stages"][3]["data_shapes"]["resolution.work_request"]["count"] == 1


def test_plan_is_derived_from_steering_not_a_fixed_blob():
    artifact = _artifact()
    changed = bpm.compile_build_plan(SYNTHETIC_STEERING)
    assert changed["proof_contract"]["target_role"] == "tester"
    assert changed["proof_contract"]["follow_up_role"] == "reviewer"
    assert "tester" in changed["title"]
    assert "reviewer" in changed["title"]
    assert changed["stages"][0]["inputs"][0]["target_role"] == "tester"
    assert changed["stages"][3]["data_shapes"]["resolution.work_request"]["role"] == (
        "reviewer"
    )
    assert changed["source_steering"]["content_sha256"] != (
        artifact["source_steering"]["content_sha256"]
    )


def test_incomplete_steering_is_rejected():
    incomplete = (
        "One scheduled CLI lane picks up a role-targeted parity check and binds "
        "it to a harness job. The plan and ticket pipeline keeps running under "
        "the existing ruling. A DevOps request leads to a Builder request."
    )
    with pytest.raises(ValueError, match="durable_outcome"):
        bpm.compile_build_plan(incomplete)

    same_role = (
        SYNTHETIC_STEERING.replace("Tester check request", "DevOps request")
        .replace("Reviewer request", "DevOps request")
    )
    with pytest.raises(ValueError, match="differ"):
        bpm.compile_build_plan(same_role)


def test_all_referenced_repo_paths_exist_and_pipeline_is_untouched():
    artifact = _artifact()
    boundary = artifact["pipeline_boundary"]
    assert boundary["existing_pipeline_changed"] is False
    assert boundary["protected_paths"] == list(bpm.PROTECTED_PIPELINE_PATHS)
    assert boundary["protected_tables"] == list(bpm.PROTECTED_PIPELINE_TABLES)
    assert boundary["protected_scheduler_symbols"] == list(
        bpm.PROTECTED_SCHEDULER_SYMBOLS
    )
    assert boundary["baseline_digests"] == [
        dict(item) for item in bpm.PIPELINE_BASELINE_DIGESTS
    ]

    protected_paths = set(bpm.PROTECTED_PIPELINE_PATHS)
    protected_tables = set(bpm.PROTECTED_PIPELINE_TABLES)
    for stage in artifact["stages"]:
        for rel_path in stage["repository_paths"]:
            assert (REPO / rel_path).exists(), rel_path
        assert not protected_paths.intersection(stage["repository_paths"])
        assert not protected_tables.intersection(stage["database_objects"])


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.row = conn.row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        self.conn.calls.append((sql, params))

    def fetchone(self):
        return self.row


class _FakeConn:
    def __init__(self, row):
        self.row = row
        self.calls = []
        self.readonly = None
        self.autocommit = None
        self.closed = False

    def set_session(self, readonly=None, autocommit=None):
        self.readonly = readonly
        self.autocommit = autocommit

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


def test_steering_record_load_is_read_only_and_never_touches_pipeline_tables(
    monkeypatch,
):
    import psycopg2

    conn = _FakeConn(("id-1", "planner", "Owner steering", "steering body"))
    seen_dsn = []
    monkeypatch.delenv("PLANNER_PG_DSN", raising=False)
    monkeypatch.setattr(
        psycopg2,
        "connect",
        lambda dsn: seen_dsn.append(dsn) or conn,
    )
    record = bpm.load_steering_record("id-1")
    assert record == {
        "record_id": "id-1",
        "role": "planner",
        "title": "Owner steering",
        "content": "steering body",
    }
    assert seen_dsn == [bpm.DEFAULT_DSN]
    assert conn.readonly is True
    assert conn.autocommit is True
    assert conn.closed is True
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert sql == bpm.STEERING_SELECT_SQL
    assert params == ("id-1",)
    for table in bpm.PROTECTED_PIPELINE_TABLES:
        assert table not in sql
    for keyword in ("INSERT", "UPDATE", "DELETE", "DROP", "TRUNCATE", "ALTER"):
        assert keyword not in sql.upper()


def _import_planner_module():
    tackle_dir = str(REPO / "python" / "tackle")
    if tackle_dir not in sys.path:
        sys.path.insert(0, tackle_dir)
    import planner  # type: ignore

    return planner


def test_planner_emit_mode_bypasses_grooming_and_grooming_mode_is_unchanged(
    monkeypatch, capsys
):
    planner = _import_planner_module()
    calls = []
    monkeypatch.setattr(planner, "run_grooming_cycle", calls.append)

    monkeypatch.setattr(
        sys,
        "argv",
        ["planner.py", "--dry-run", "--limit", "3", "--candidate", "abc"],
    )
    assert planner.main() == 0
    assert len(calls) == 1
    assert calls[0].dry_run is True
    assert calls[0].limit == 3
    assert calls[0].candidate == "abc"

    monkeypatch.setattr(
        planner,
        "run_grooming_cycle",
        lambda _args: (_ for _ in ()).throw(AssertionError("grooming ran")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "planner.py",
            "--emit-build-plan",
            "--steering-text",
            SYNTHETIC_STEERING,
        ],
    )
    assert planner.main() == 0
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["schema"] == bpm.SCHEMA
    assert emitted["proof_contract"]["target_role"] == "tester"


def test_planner_entrypoint_cli_emits_json_file(tmp_path):
    steering_file = tmp_path / "steering.json"
    steering_file.write_text(
        json.dumps(
            {
                "record_id": "test-steering-id",
                "role": "planner",
                "title": "Synthetic steering",
                "content": SYNTHETIC_STEERING,
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "build-plan.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "python")
    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "python" / "tackle" / "planner.py"),
            "--emit-build-plan",
            "--steering-file",
            str(steering_file),
            "--build-plan-output",
            str(output),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    plan = json.loads(output.read_text(encoding="utf-8"))
    assert plan["source_steering"]["record_id"] == "test-steering-id"
    assert plan["proof_contract"]["target_role"] == "tester"
    assert plan["proof_contract"]["follow_up_role"] == "reviewer"
