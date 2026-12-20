"""One root, real claims and outcomes, no scheduler or network required."""
import json
import sys

import pytest

from test_v237_workrequest_revision_refinement import edge_record, refine, revision_open
from test_v240_workrequest_recovery_observability import (
    REPO_ROOT, apply_script, bind, claim, insert_request, migrated, open_ticket,
    psql, pytestmark, q, record_decision,
)

sys.path.insert(0, str(REPO_ROOT / "python"))
from tackle.workrequest_lane import build_prompt, task_slug_of  # noqa: E402


@pytest.fixture
def db(migrated):
    for _ in range(2):
        result = apply_script(migrated, (REPO_ROOT / "sql/V243__workrequest_assistance_resume.sql").read_text())
        assert result.returncode == 0, result.stderr
    psql(migrated, "insert into tackle.roles(name) values ('reviewer')")
    return migrated


def take(db, role):
    row = psql(db, f"select row_to_json(c) from resolution.work_request_claim_next('{role}') c")
    item = json.loads(row)
    bind(db, item["claim_id"], item["claim_id"], role)
    return item


def finish(db, item, evidence, target=None):
    status = "blocked" if target else "completed"
    return psql(db, f"""
        select followup_id from resolution.work_request_outcome_record_with_followup(
            '{item["request_id"]}', '{item["claim_id"]}', '{item["claim_id"]}',
            '{item["role"]}', '{status}', 'consultation', {q(json.dumps(evidence))},
            {q(target) if target else "null"})
    """)


def ask(db, target="reviewer"):
    return finish(db, take(db, "devops"), {"question": "Is release safe?"}, target)


def test_review_and_resume(db):
    root = insert_request(db, context={"assistance_roles": ["reviewer"], "campaign": "test"})
    child = ask(db)
    assert child and claim(db) is None
    review = take(db, "reviewer")
    assert review["request_id"] == child
    assert review["context"]["lineage"] == root
    assert review["context"]["campaign"] == "test"
    assert "Is release safe?" in build_prompt("reviewer", review)
    finish(db, review, {"disposition": "resolved", "result": "verified the exit"})
    resumed = take(db, "devops")
    assert resumed["request_id"] == root
    assert "verified the exit" in build_prompt("devops", resumed)
    assert psql(db, f"select count(*) from resolution.work_request_lineage where root_request_id='{root}'") == "2"


def test_no_opt_in_and_negative_answer(db):
    root = insert_request(db)
    assert not ask(db)
    psql(db, f"""update resolution.work_request set context='{{"assistance_roles":["reviewer"]}}'
                 where id='{root}'""")
    assert not ask(db, "architect")
    assert ask(db)
    finish(db, take(db, "reviewer"), {"disposition": "unresolved"})
    assert claim(db) is None


def test_budget_hold_and_release(db):
    root = insert_request(db, context={"assistance_roles": ["reviewer"]})
    limit = "update resolution.work_request_budget_limit set max_value={} where dimension='max_children_per_request'"
    psql(db, limit.format(0))
    assert not ask(db)
    assert claim(db) is None and claim(db, "reviewer") is None
    psql(db, limit.format(1))
    assert psql(db, f"select released from resolution.work_request_budget_release_holds('{root}')") == "t"
    assert claim(db) is None
    assert claim(db, "reviewer")


def test_decision_requires_matching_refinement(db, monkeypatch):
    monkeypatch.setattr("test_v237_workrequest_revision_refinement.psql", psql)
    root = insert_request(db, context={"assistance_roles": ["architect"], "objective": "block again"})
    old = revision_open(db, root)
    child = ask(db, "architect")
    decision = take(db, "architect")
    assert task_slug_of(decision) == "decide-architecture"
    finish(db, decision, {"decision": "approved"})
    assert claim(db) is None
    receipt = record_decision(db, open_ticket(db, root), commissioning=child, revision=old).split("|")[0]
    assert claim(db) is None
    metadata = {"subject_revision_id": old, "result_revision_id": "pending", "decision_receipt_id": receipt}
    edge_record(db, child, root, "refines", q(json.dumps(metadata)))
    current = refine(db, root, old, receipt, child,
                     snapshot=q(json.dumps({"scope": "flag stale entries", "objective": "block again"}))).split("|")[0]
    resumed = take(db, "devops")
    prompt = build_prompt("devops", resumed)
    assert current in prompt and old in prompt and "flag stale entries" in prompt
    assert "Objective: block again" not in prompt
    assert resumed["context"]["resume_revision"]["delta"]


def test_nested_consultation_and_cancellation(db):
    root = insert_request(db, context={"assistance_roles": ["architect", "reviewer"]})
    child = ask(db)
    review = take(db, "reviewer")
    grandchild = finish(db, review, {"question": "Which policy governs?"}, "architect")
    assert child and grandchild and claim(db) is None and claim(db, "reviewer") is None
    assert psql(db, f"""select depth from resolution.work_request_lineage
                        where request_id='{grandchild}' and root_request_id='{root}'""") == "2"
    psql(db, f"update resolution.work_request set business_status='CANCELLED' where id='{grandchild}'")
    assert claim(db, "reviewer") is None
    assert claim(db) is None
