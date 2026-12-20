"""A settled claim's still-running process must continue occupying its own slots."""
import json

from test_v240_workrequest_recovery_observability import (
    REPO_ROOT, apply_script, bind, claim, insert_job, insert_request, migrated,
    psql, pytestmark,
)
from test_v243_workrequest_assistance_resume import ask, finish, take


def apply_version(db, version):
    sql = next((REPO_ROOT / "sql").glob(f"V{version}__workrequest_*.sql"))
    result = apply_script(db, sql.read_text())
    assert result.returncode == 0, result.stderr


def active(db, job_id):
    return json.loads(psql(db, f"""
        select coalesce(json_agg(a), '[]') from resolution.work_request_admission_active() a
        where job_id = '{job_id}'
    """))


def settle(db, request, cid):
    psql(db, f"""
        select resolution.work_request_outcome_record(
            '{request}', '{cid}', 'bound', 'devops', 'completed', 'done', '{{}}', null)
    """)


def test_upgrade_preserves_existing_trailing_job_and_releases_only_on_exit(migrated):
    db = migrated
    apply_version(db, 242)
    apply_version(db, 243)
    context = dict(campaign="rollout", resource="checkout", lineage="root", priority="urgent",
                   writer="exclusive", time_window="shift", provider_model="scheduled")
    request = insert_request(db, context=context)
    cid, _ = claim(db)
    bind(db, cid, "bound")
    insert_job(db, "bound")
    psql(db, """
        create table if not exists resolution.migration_ledger (
            schema_name text, migration_label text, description text, applied_by text,
            primary key(schema_name, migration_label))
    """)
    original, = active(db, "bound")
    settle(db, request, cid)
    # Reproduce the V242 gap before applying the replacement twice.
    assert active(db, "bound")[0]["writer"] is None
    for _ in range(2):
        apply_version(db, 244)
        assert active(db, "bound") == [dict(original, claim_id=None)]
    assert psql(db, """select count(*) from resolution.migration_ledger
        where schema_name='sql' and migration_label='V244__workrequest_trailing_capacity'""") == "1"
    denied = psql(db, f"""
        select denied_dimension from resolution.work_request_admission_check(
          'devops', p_writer=>'exclusive', p_claim_id=>'{cid}')
    """)
    assert denied == "writer"
    other = insert_request(db, context={"writer": "exclusive"})
    assert claim(db) is None
    assert psql(db, f"select count(*) from resolution.work_request_claim where request_id='{other}'") == "0"
    psql(db, "update nebula.harness_jobs set state='completed' where job_id='bound'")
    assert not active(db, "bound")
    assert psql(db, """select allowed from resolution.work_request_admission_check(
        'devops', p_writer=>'exclusive')""") == "t"
    assert claim(db)[1] == other


def test_direct_and_bound_jobs_remain_distinct(migrated):
    db = migrated
    apply_version(db, 242)
    apply_version(db, 244)
    insert_job(db, "standalone")
    direct, = active(db, "standalone")
    assert direct["request_id"] is None and direct["claim_id"] is None
    assert direct["campaign"] == "default" and direct["lineage"] == "standalone"
    request = insert_request(db, context={"writer": True})
    cid, _ = claim(db)
    bind(db, cid, "bound")
    insert_job(db, "bound")
    bound, = active(db, "bound")
    assert bound["claim_id"] == cid and bound["writer"] == "writer"
    assert bound["lineage"] == request
    settle(db, request, cid)
    assert active(db, "bound") == [dict(bound, claim_id=None)]
    assert psql(db, """select denied_dimension from resolution.work_request_admission_check(
        'devops', p_writer=>'yes')""") == "writer"
    psql(db, """
        insert into resolution.work_request_recovery_event
            (sweep_id, action, kind, harness_job_id, role, details, actor)
        select gen_random_uuid(), 'release', 'confirmed_job_exit', job_id, role,
               jsonb_build_object('updated_epoch',extract(epoch from updated_at),
                                  'state',state,'evidence','verified exit'), 'tester'
        from nebula.harness_jobs where job_id='bound'
    """)
    assert not active(db, "bound")
    psql(db, "update nebula.harness_jobs set updated_at=now() where job_id='bound'")
    assert active(db, "bound") == [dict(bound, claim_id=None)]
    assert active(db, "standalone") == [direct]


def test_trailing_process_counts_toward_campaign_and_reserved_capacity(migrated):
    db = migrated
    apply_version(db, 242)
    apply_version(db, 244)
    request = insert_request(db, context={"campaign": "proof"})
    cid, _ = claim(db)
    bind(db, cid, "bound")
    insert_job(db, "bound")
    settle(db, request, cid)
    psql(db, "update resolution.admission_limit set max_active=1 where dimension='campaign'")
    assert psql(db, """select denied_dimension from resolution.work_request_admission_check(
        'reviewer', p_campaign=>'proof')""") == "campaign"
    # Simulate a constrained fleet without changing its standing defaults.
    psql(db, "update resolution.admission_limit set max_active=2,reserved=1 where dimension='global'")
    assert psql(db, """select denied_dimension from resolution.work_request_admission_check(
        'engineer', p_campaign=>'other')""") == "global"
    assert psql(db, """select allowed from resolution.work_request_admission_check(
        'reviewer', p_campaign=>'other', p_priority=>'reserved')""") == "t"


def test_reclaim_counts_both_processes_until_the_old_one_exits(migrated):
    db = migrated
    for version in (242, 243, 244):
        apply_version(db, version)
    request = insert_request(db)
    first, _ = claim(db)
    bind(db, first, "old")
    insert_job(db, "old")
    psql(db, f"""select resolution.work_request_outcome_record(
        '{request}', '{first}', 'old', 'devops', 'blocked', 'wait', '{{}}', null)""")
    second, _ = claim(db)
    bind(db, second, "new")
    insert_job(db, "new")
    assert active(db, "old")[0]["claim_id"] is None
    assert active(db, "new")[0]["claim_id"] == second
    count = f"select count(*) from resolution.work_request_admission_active() where request_id='{request}'"
    assert psql(db, count) == "2"
    psql(db, "update nebula.harness_jobs set state='failed' where job_id='old'")
    assert psql(db, count) == "1"


def test_finished_consultation_occupies_descendant_budget_until_exit(migrated):
    db = migrated
    for version in (242, 243, 244):
        apply_version(db, version)
    psql(db, """
        insert into tackle.roles(name) values ('reviewer');
        update resolution.work_request_budget_limit set max_value=1
          where dimension='max_simultaneous_descendants'
    """)
    root = insert_request(db, context={"assistance_roles": ["reviewer"]})
    child = ask(db)
    review = take(db, "reviewer")
    insert_job(db, review["claim_id"], role="reviewer")
    finish(db, review, {"disposition": "resolved"})
    assert active(db, review["claim_id"])[0]["request_id"] == child
    assert claim(db) is None
    psql(db, "update nebula.harness_jobs set state='completed' where role='reviewer'")
    assert claim(db)[1] == root
