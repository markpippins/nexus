"""Hermetic tests for the losm write/read repository and canonical bridge.

The package's other suites run against live PostgreSQL by house convention, so
none of them can run in the Sonar coverage job. These tests instead drive the
repository and the bridge with an in-memory fake Session: they pin the new
V187 cutover behaviour (canonical fallback reads, canonical-only writes when
``vision.work_requests_history`` is archived) without a database or network.

The fake implements only the SQLAlchemy surface the two modules touch:
``query(...).filter(...).first()/all()``, ``execute(text(...))`` with
``mappings()``/``scalar()``/``rowcount``, plus ``connection()``/``get_bind()``.
Statements are recorded so the tests can assert which write path ran.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

# losm_store/__init__ builds the module-level engine from LOSM_DATABASE_URL at
# import time. Point it at in-memory SQLite (no driver, no connection) so the
# suite stays hermetic on a box with no PostgreSQL client installed.
os.environ.setdefault("LOSM_DATABASE_URL", "sqlite://")

import pytest
from sqlalchemy.exc import NoResultFound

from losm_store import canonical_bridge
from losm_store import repository as repository_mod
from losm_store.canonical_bridge import (
    canonical_disposition_for_delete,
    canonical_insert_for_create,
    canonical_update_for_status,
    dual_write_enabled,
    legacy_history_available,
    map_status,
    mirror_close_work_request,
    mirror_insert_governance_event,
    mirror_insert_ingest_record,
    mirror_insert_lifecycle_event,
    mirror_insert_work_request,
    mirror_tombstone_work_request,
    mirror_update_work_request,
)
from losm_store.models import PlanningTask, WorkStatus
from losm_store.repository import (
    _canonical_task_from_row,
    _stamp_provenance_into_context,
    create_branch,
    create_branch_artifact,
    create_edge,
    create_work_request,
    delete_edge,
    delete_work_request,
    get_artifact_lineage,
    get_artifacts_by_wr,
    get_branch,
    get_branch_artifacts,
    get_branches_by_wr_id,
    get_edges_by_child,
    get_edges_by_parent,
    get_work_request,
    get_work_request_by_wr_id,
    list_all_artifacts,
    list_all_branches,
    list_work_requests,
    merge_branch,
    update_branch_score,
    update_work_request,
)
from losm_store.models import Artifact, Branch, BranchArtifact, WorkRequestEdge


# ── Fake Session ────────────────────────────────────────────────────


class _Result:
    def __init__(self, rows=None, scalar=None, rowcount=0):
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def scalar(self):
        return self._scalar


class _Query:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _Dialect:
    def __init__(self, name):
        self.name = name


class _Bind:
    def __init__(self, name):
        self.dialect = _Dialect(name)


class _Connection:
    def __init__(self, session):
        self.session = session

    def execute(self, statement, params=None):
        sql = str(statement)
        self.session.connection_statements.append((sql, params))
        if "to_regclass" in sql:
            return _Result(scalar=self.session.to_regclass)
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        if "COALESCE(MAX(id)" in sql:
            return _Result(rows=[{"nid": self.session.next_history_id}])
        if "SELECT intent, constraints, priority" in sql:
            row = self.session.last_history_row
            return _Result(rows=[row] if row else [])
        return _Result(rowcount=self.session.rowcount)


class FakeSession:
    """Minimal Session double: recorded statements + scripted query results."""

    def __init__(
        self,
        *,
        query_batches=None,
        canonical_rows=None,
        dialect="sqlite",
        to_regclass="vision.work_requests_history",
        rowcount=1,
        next_history_id=7,
        last_history_row=None,
    ):
        self.query_batches = [list(batch) for batch in (query_batches or [[]])]
        self.canonical_rows = list(canonical_rows or [])
        self.dialect = dialect
        self.to_regclass = to_regclass
        self.rowcount = rowcount
        self.next_history_id = next_history_id
        self.last_history_row = last_history_row
        self.connection_statements = []
        self.statements = []
        self.committed = 0
        self.expired = 0
        self.expunged = []

    # SQLAlchemy surface used by repository.py / canonical_bridge.py
    def query(self, model):
        batch = self.query_batches.pop(0) if self.query_batches else []
        return _Query(batch)

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        return _Result(rows=self.canonical_rows)

    def get_bind(self):
        return _Bind(self.dialect) if self.dialect else None

    def connection(self):
        return _Connection(self)

    def commit(self):
        self.committed += 1

    def expire_all(self):
        self.expired += 1

    def expunge(self, obj):
        self.expunged.append(obj)

    def add(self, obj):
        self.added = getattr(self, "added", [])
        self.added.append(obj)

    def refresh(self, obj):
        pass

    def delete(self, obj):
        self.deleted = getattr(self, "deleted", [])
        self.deleted.append(obj)

    def __contains__(self, obj):
        return True


def _orm_task(wr_id=None, status=WorkStatus.NEW):
    return PlanningTask(
        wr_id=wr_id or str(uuid.uuid4()),
        intent="do the thing",
        status=status,
        priority=5,
    )


def _canonical_row(**over):
    row = {
        "id": str(uuid.uuid4()),
        "intent": "projected intent",
        "title": "title",
        "constraints": {"k": "v"},
        "context": {},
        "business_status": "DRAFT",
        "created_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
        "recorded_on_dt": datetime(2026, 11, 1, tzinfo=timezone.utc),
        "recorded_until_dt": datetime(9999, 12, 31, tzinfo=timezone.utc),
    }
    row.update(over)
    return row


def _sql(session):
    # The to_regclass probe is a capability check, not a write.
    return " ".join(
        sql for sql, _params in session.connection_statements if "to_regclass" not in sql
    )


# ── Canonical projection (post-V187 read contract) ──────────────────


def test_canonical_projection_uses_context_status_priority_and_parent():
    row = _canonical_row(
        context={"losm_status": "EXECUTION", "losm_priority": 2, "parent_request_id": "p-1"}
    )
    task = _canonical_task_from_row(row)
    assert task.status is WorkStatus.EXECUTION
    assert task.priority == 2
    assert task.parent_request_id == "p-1"
    assert task.intent == "projected intent"
    assert task.wr_id == row["id"]
    # Stable integer identity derived from the uuid, not the canonical row id.
    assert task.id == (uuid.UUID(row["id"]).int % 2_147_483_647) + 1


def test_canonical_projection_maps_business_status_when_context_has_none():
    assert _canonical_task_from_row(_canonical_row(business_status="DRAFT")).status is WorkStatus.NEW
    completed = _canonical_task_from_row(_canonical_row(business_status="COMPLETED"))
    assert completed.status is WorkStatus.COMPLETION


def test_canonical_projection_unknown_losm_status_falls_back_to_new():
    task = _canonical_task_from_row(_canonical_row(context={"losm_status": "NOT_A_STATE"}))
    assert task.status is WorkStatus.NEW


def test_canonical_projection_falls_back_to_title_then_empty_intent():
    assert _canonical_task_from_row(_canonical_row(intent=None, title="from title")).intent == "from title"
    assert _canonical_task_from_row(_canonical_row(intent=None, title=None)).intent == ""


# ── Read fallback: legacy view first, canonical second ──────────────


def test_get_by_wr_id_returns_legacy_view_row_without_canonical_read():
    task = _orm_task()
    db = FakeSession(query_batches=[[task]])
    assert get_work_request_by_wr_id(db, task.wr_id) is task
    assert db.statements == []


def test_get_by_wr_id_falls_back_to_canonical_projection():
    wr_id = str(uuid.uuid4())
    db = FakeSession(canonical_rows=[_canonical_row(id=wr_id)])
    task = get_work_request_by_wr_id(db, wr_id)
    assert task is not None
    assert task.wr_id == wr_id
    assert db.statements, "canonical read must be issued after the view misses"


def test_get_by_wr_id_non_uuid_skips_the_canonical_read():
    db = FakeSession()
    assert get_work_request_by_wr_id(db, "not-a-uuid") is None
    assert db.statements == []


def test_get_work_request_raises_when_neither_source_has_the_row():
    with pytest.raises(NoResultFound):
        get_work_request(FakeSession(), "not-a-uuid")


def test_list_work_requests_appends_canonical_rows_and_skips_duplicates():
    legacy = _orm_task()
    other = str(uuid.uuid4())
    db = FakeSession(
        query_batches=[[legacy]],
        canonical_rows=[_canonical_row(id=legacy.wr_id), _canonical_row(id=other)],
    )
    rows = list_work_requests(db)
    assert [row.wr_id for row in rows] == [legacy.wr_id, other]

    paged = list_work_requests(
        FakeSession(
            query_batches=[[legacy]],
            canonical_rows=[_canonical_row(id=other)],
        ),
        skip=1,
        limit=1,
    )
    assert [row.wr_id for row in paged] == [other]


# ── Writes after V187 demotes the legacy history base ───────────────


def test_create_after_demotion_is_canonical_only(monkeypatch):
    monkeypatch.delenv("LOSM_W2_DUAL_WRITE", raising=False)
    task = _orm_task()
    db = FakeSession(query_batches=[[task]], dialect="postgresql", to_regclass=None)
    assert create_work_request(db, "new intent", priority=2) is task
    sql = _sql(db)
    assert "INSERT INTO resolution.work_request" in sql
    assert "INSERT INTO vision.work_requests_history" not in sql
    assert db.committed == 1


def test_update_after_demotion_is_canonical_only():
    task = _orm_task(status=WorkStatus.NEW)
    db = FakeSession(
        query_batches=[[task], [task]],
        dialect="postgresql",
        to_regclass=None,
    )
    updated = update_work_request(db, task.wr_id, intent="changed", status="EXECUTION")
    assert updated is task
    sql = _sql(db)
    assert "UPDATE resolution.work_request" in sql
    assert "vision.work_requests_history" not in sql
    assert db.expired == 1


def test_delete_after_demotion_expunges_and_cancels_canonically():
    task = _orm_task()
    db = FakeSession(query_batches=[[task]], dialect="postgresql", to_regclass=None)
    assert delete_work_request(db, task.wr_id) is True
    assert db.expunged == [task]
    assert "UPDATE resolution.work_request" in _sql(db)


def test_dual_write_off_with_history_present_skips_canonical_writes(monkeypatch):
    monkeypatch.setenv("LOSM_W2_DUAL_WRITE", "0")
    task = _orm_task()
    db = FakeSession(query_batches=[[task]], dialect="sqlite")
    assert create_work_request(db, "legacy only") is task
    sql = _sql(db)
    assert "INSERT INTO resolution.work_request" not in sql
    assert "INSERT INTO vision.work_requests_history" in sql


def test_create_with_history_present_writes_canonical_then_mirror(monkeypatch):
    monkeypatch.delenv("LOSM_W2_DUAL_WRITE", raising=False)
    task = _orm_task()
    db = FakeSession(query_batches=[[task]], dialect="sqlite")
    create_work_request(db, "both stores", constraints={"a": 1}, context_data={"producer_id": "p"})
    sql = _sql(db)
    assert "INSERT INTO resolution.work_request" in sql
    assert "INSERT INTO vision.work_requests_history" in sql
    assert "pg_advisory_xact_lock" in sql


def test_update_with_history_present_closes_and_reinserts_the_mirror():
    task = _orm_task(status=WorkStatus.NEW)
    db = FakeSession(
        query_batches=[[task], [task]],
        dialect="sqlite",
        last_history_row={"intent": "old", "constraints": {}, "priority": 4, "context": {}},
    )
    update_work_request(db, task.wr_id, status=WorkStatus.COMPLETION)
    sql = _sql(db)
    assert "UPDATE vision.work_requests_history" in sql
    assert "INSERT INTO vision.work_requests_history" in sql


def test_delete_with_history_present_tombstones_the_mirror():
    task = _orm_task()
    db = FakeSession(query_batches=[[task]], dialect="sqlite")
    assert delete_work_request(db, task.wr_id) is True
    sql = _sql(db)
    assert "UPDATE resolution.work_request" in sql
    assert "UPDATE vision.work_requests_history" in sql


def test_update_missing_row_returns_none():
    db = FakeSession(dialect="postgresql", to_regclass=None)
    assert update_work_request(db, "not-a-uuid", intent="x") is None
    assert db.committed == 0


def test_delete_missing_row_returns_false():
    db = FakeSession(dialect="postgresql", to_regclass=None)
    assert delete_work_request(db, "not-a-uuid") is False
    assert db.committed == 0


def test_provenance_stamp_defaults_and_caller_values():
    defaulted = _stamp_provenance_into_context()["provenance"]
    assert defaulted["producer_id"] == "nexus-losm-python"
    assert defaulted["source_channel"] == "losm-python"
    assert defaulted["invocation_id"] == repository_mod._INVOCATION_ID

    explicit = _stamp_provenance_into_context({"producer_id": "tester", "invocation_id": "inv-1"})[
        "provenance"
    ]
    assert explicit["producer_id"] == "tester"
    assert explicit["invocation_id"] == "inv-1"


# ── Bridge helpers: history detection and guards ────────────────────


def test_dual_write_flag_reads_env_values(monkeypatch):
    monkeypatch.delenv("LOSM_W2_DUAL_WRITE", raising=False)
    assert dual_write_enabled() is True
    for off in ("0", "off", "false", "no"):
        monkeypatch.setenv("LOSM_W2_DUAL_WRITE", off)
        assert dual_write_enabled() is False
    monkeypatch.setenv("LOSM_W2_DUAL_WRITE", "1")
    assert dual_write_enabled() is True


def test_legacy_history_available_short_circuits_on_non_postgres():
    db = FakeSession(dialect="sqlite")
    assert legacy_history_available(db) is True
    assert db.connection_statements == []


def test_legacy_history_available_checks_to_regclass_on_postgres():
    assert legacy_history_available(FakeSession(dialect="postgresql", to_regclass=None)) is False
    assert (
        legacy_history_available(
            FakeSession(dialect="postgresql", to_regclass="vision.work_requests_history")
        )
        is True
    )


def test_legacy_history_available_without_a_bind_still_queries():
    assert legacy_history_available(FakeSession(dialect=None, to_regclass=None)) is False


def test_mirror_primitives_noop_when_history_is_archived():
    db = FakeSession(dialect="postgresql", to_regclass=None)
    mirror_insert_work_request(
        db, wr_id="wr-1", intent="i", status="NEW", constraints=None, priority=5, context_data=None
    )
    assert mirror_close_work_request(db, wr_id="wr-1") == 0
    mirror_update_work_request(
        db,
        wr_id="wr-1",
        intent=None,
        constraints=None,
        priority=None,
        context_data=None,
        status="NEW",
    )
    # update() checks availability itself before calling close()
    assert not any("INSERT INTO vision" in sql for sql, _ in db.connection_statements)


def test_mirror_insert_allocates_id_under_advisory_lock():
    db = FakeSession(dialect="sqlite", next_history_id=42)
    mirror_insert_work_request(
        db,
        wr_id="wr-1",
        intent="i",
        status="NEW",
        constraints={"a": 1},
        priority=3,
        context_data={"c": 2},
    )
    sql = _sql(db)
    assert "pg_advisory_xact_lock" in sql
    insert = [params for sql, params in db.connection_statements if "INSERT INTO vision.work_requests_history" in sql][0]
    assert insert["id"] == 42
    assert insert["status"] == "NEW"
    assert insert["priority"] == 3


def test_mirror_close_returns_closed_version_count():
    assert mirror_close_work_request(FakeSession(dialect="sqlite", rowcount=3), wr_id="wr-1") == 3
    assert mirror_close_work_request(FakeSession(dialect="sqlite", rowcount=0), wr_id="wr-1") == 0


def test_mirror_update_inherits_unset_fields_from_the_latest_version():
    db = FakeSession(
        dialect="sqlite",
        last_history_row={"intent": "old", "constraints": {"c": 1}, "priority": 9, "context": {"x": 1}},
    )
    mirror_update_work_request(
        db,
        wr_id="wr-1",
        intent=None,
        constraints=None,
        priority=None,
        context_data=None,
        status="EXECUTION",
    )
    insert = [params for sql, params in db.connection_statements if "INSERT INTO vision.work_requests_history" in sql][0]
    assert insert["intent"] == "old"
    assert insert["priority"] == 9


def test_mirror_update_with_no_prior_version_uses_defaults():
    db = FakeSession(dialect="sqlite", last_history_row=None)
    mirror_update_work_request(
        db,
        wr_id="wr-1",
        intent=None,
        constraints=None,
        priority=None,
        context_data=None,
        status="NEW",
    )
    insert = [params for sql, params in db.connection_statements if "INSERT INTO vision.work_requests_history" in sql][0]
    assert insert["intent"] == ""
    assert insert["priority"] == 5


def test_mirror_tombstone_delegates_to_close():
    db = FakeSession(dialect="sqlite", rowcount=2)
    assert mirror_tombstone_work_request(db, wr_id="wr-1") == 2


def test_mirror_history_rows_for_ingest_lifecycle_and_governance():
    db = FakeSession(dialect="sqlite", next_history_id=11)
    mirror_insert_ingest_record(
        db,
        receipt_id="r",
        work_request_id="wr-1",
        executor_id="e",
        receipt_hash="h",
        result="ok",
        lineage_parent="p",
        payload={"k": 1},
    )
    mirror_insert_lifecycle_event(
        db, event_id="e1", wr_id="wr-1", from_state=None, to_state="EXECUTION", actor="tester", reason=None
    )
    mirror_insert_governance_event(
        db, event_id="g1", event_type="decision", work_request_id="wr-1", lineage_parent=None, payload={}
    )
    sql = _sql(db)
    assert "receipt_ingest_records_history" in sql
    assert "lifecycle_events_history" in sql
    assert "governance_events_history" in sql


def test_map_status_rejects_unknown_and_out_of_vocabulary_states(monkeypatch):
    with pytest.raises(ValueError):
        map_status("NOT_A_LOSM_STATE")
    monkeypatch.setitem(canonical_bridge.STATUS_MAP, "NEW", "SOMETHING_ELSE")
    with pytest.raises(ValueError):
        map_status("NEW")


def test_canonical_insert_truncates_the_title_projection():
    db = FakeSession()
    canonical_insert_for_create(
        db, wr_id="wr-1", intent="x" * 250, constraints=None, priority=5, context_data=None
    )
    sql, params = db.connection_statements[-1]
    assert "INSERT INTO resolution.work_request" in sql
    assert len(params["title"]) == 200
    assert params["business_status"] == "DRAFT"


def test_canonical_update_adds_optional_scalar_clauses():
    db = FakeSession()
    canonical_update_for_status(
        db,
        wr_id="wr-1",
        new_status_value="EXECUTION",
        intent="new intent",
        constraints={"a": 1},
        priority=2,
    )
    sql, params = db.connection_statements[-1]
    assert "intent = :intent" in sql
    assert "constraints = CAST(:constraints AS jsonb)" in sql
    assert params["business_status"] == "DISPATCHED"
    assert params["title"] == "new intent"

    plain = FakeSession()
    canonical_update_for_status(plain, wr_id="wr-1", new_status_value="NEW")
    assert "intent = :intent" not in plain.connection_statements[-1][0]


def test_canonical_delete_records_disposition_without_regressing_completion():
    db = FakeSession()
    canonical_disposition_for_delete(db, wr_id="wr-1")
    sql, params = db.connection_statements[-1]
    assert "business_status = CASE WHEN business_status = 'COMPLETED'" in sql
    assert "losm_disposition" in params["context_merge"]


# ── Artifact / branch / edge CRUD ───────────────────────────────────


def test_artifact_listing_accepts_an_optional_wr_filter():
    artifact = Artifact(artifact_id="a1")
    assert list_all_artifacts(FakeSession(query_batches=[[artifact]])) == [artifact]
    assert list_all_artifacts(FakeSession(query_batches=[[artifact]]), wr_id="wr-1") == [artifact]
    assert get_artifacts_by_wr(FakeSession(query_batches=[[artifact]]), "wr-1") == [artifact]


def test_artifact_lineage_walks_parent_links_until_missing():
    child = Artifact(artifact_id="a2", parent_artifact_id="a1")
    parent = Artifact(artifact_id="a1", parent_artifact_id=None)
    db = FakeSession(query_batches=[[child], [parent], []])
    assert [a.artifact_id for a in get_artifact_lineage(db, "a2")] == ["a2", "a1"]


def test_branch_crud_scoring_and_lifecycle():
    branch = Branch(wr_id="wr-1", label="candidate")
    db = FakeSession(query_batches=[[branch]])
    listed = list_all_branches(db)
    assert listed == [branch]
    assert list_all_branches(FakeSession(query_batches=[[branch]]), wr_id="wr-1") == [branch]
    assert get_branch(FakeSession(query_batches=[[branch]]), "b-1") is branch
    assert get_branches_by_wr_id(FakeSession(query_batches=[[branch]]), "wr-1") == [branch]

    created = create_branch(db, "wr-1", label="candidate", fork_point="step-2")
    assert created.wr_id == "wr-1"

    assert update_branch_score(FakeSession(query_batches=[[branch]]), "b-1", 0.9) is branch
    assert update_branch_score(FakeSession(query_batches=[[]]), "b-1", 0.9) is None
    assert merge_branch(FakeSession(query_batches=[[branch]]), "b-1") is branch
    assert merge_branch(FakeSession(query_batches=[[]]), "b-1") is None


def test_branch_artifacts_are_created_and_listed():
    artifact = BranchArtifact(branch_id="b-1", wr_id="wr-1", artifact_type="PLAN", content="x")
    db = FakeSession(query_batches=[[artifact]])
    assert create_branch_artifact(db, "b-1", "wr-1", "PLAN", "x").branch_id == "b-1"
    assert get_branch_artifacts(db, "b-1") == [artifact]


def test_work_request_edges_are_created_listed_and_deleted():
    edge = WorkRequestEdge(parent_wr_id="wr-1", child_wr_id="wr-2")
    db = FakeSession(query_batches=[[edge], [edge], [edge]])
    assert create_edge(db, "wr-1", "wr-2").parent_wr_id == "wr-1"
    assert get_edges_by_parent(db, "wr-1") == [edge]
    assert get_edges_by_child(db, "wr-2") == [edge]

    assert delete_edge(FakeSession(query_batches=[[edge]]), "e-1") is True
    assert delete_edge(FakeSession(query_batches=[[]]), "e-1") is False