"""Admission counts stale observations until the exact job exit is confirmed."""
from test_v240_workrequest_recovery_observability import (
    REPO_ROOT, apply_script, bind, claim, insert_job, insert_request, migrated,
    psql, pytestmark,
)


def test_reconciliation(migrated):
    db = migrated
    for _ in range(2):
        applied = apply_script(db, (REPO_ROOT / "sql/V242__workrequest_capacity_reconciliation.sql").read_text())
        assert applied.returncode == 0, applied.stderr
    insert_request(db)
    cid, _ = claim(db)
    bind(db, cid, "bound")
    for job in ("bound", "old", "live"):
        insert_job(db, job, updated_offset="now()-interval '2 days'")
    count = "select count(*) from resolution.work_request_admission_active()"
    assert psql(db, count) == "3"
    psql(db, """
        insert into resolution.work_request_recovery_event
            (sweep_id, action, kind, harness_job_id, role, details, actor)
        select gen_random_uuid(), 'release', 'confirmed_job_exit', job_id, role,
               jsonb_build_object('updated_epoch',extract(epoch from updated_at),
                                  'state',state,'evidence','verified shutdown'), 'tester'
        from nebula.harness_jobs where job_id in ('old','bound')
    """)
    assert psql(db, count) == "2"  # the bound claim still consumes capacity
    assert psql(db, "select count(*) from nebula.harness_jobs where state='running'") == "3"
    psql(db, "update nebula.harness_jobs set updated_at=now() where job_id='old'")
    assert psql(db, count) == "3"
