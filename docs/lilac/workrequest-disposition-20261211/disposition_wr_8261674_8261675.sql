-- disposition_wr_8261674_8261675.sql — finish the three loose work-request rows
-- left by the 2026-12-11 close-out, now that plans 8261674 and 8261675 are
-- completed and their resolution.implementation_plan parents exist.
--
--   6bfebc75  APPROVED  plan_id NULL -> 8261674. The row already named the plan
--             in context.intent.inputs.plan_id; only the column was empty.
--             Status stays APPROVED.
--   51d3e506  DRAFT     -> CANCELLED, class superseded: the same plan's approved
--             row 6bfebc75 is the live one.
--   5a022778  DRAFT     -> CANCELLED, class superseded: plan 8261675's build is
--             merged (PR #1029/#1030) and the plan row is the delivery record.
--
-- Guards the pre-change state, then asserts the post-state (one linked row, two
-- superseded rows, no DRAFT left, every plan_id has its parent). One transaction.
--
-- Run:
--   psql "$DSN" -X -v ON_ERROR_STOP=1 \
--     -f docs/lilac/workrequest-disposition-20261211/disposition_wr_8261674_8261675.sql
--
\set ON_ERROR_STOP on
begin;

-- Guards: the three rows are still in the pre-change state, and the plans they
-- point at are completed with their implementation_plan parents present.
do $$
declare n int;
begin
  select count(*) into n from resolution.work_request
  where (id, business_status, plan_id) is not distinct from
        ('6bfebc75-f9e2-4118-a86e-dae9c3ff5a32'::uuid, 'APPROVED', null)
     or (id, business_status, plan_id) in (
        ('51d3e506-1bd8-40b5-b77f-4dca2df4dc7f'::uuid, 'DRAFT', '8261674'),
        ('5a022778-0ef6-4ada-9f7a-bfd7797b6659'::uuid, 'DRAFT', '8261675'));
  if n <> 3 then
    raise exception 'guard: expected 3 rows in the pre-change state, found %', n;
  end if;

  select count(*) into n
  from nebula.implementation_plans p
  join resolution.implementation_plan t on t.plan_number = p.plan_number
  where p.plan_number in ('8261674', '8261675')
    and p.status = 'completed' and t.status = 'completed';
  if n <> 2 then
    raise exception 'guard: both plans must be completed in nebula and resolution, found %', n;
  end if;

  select count(*) into n from resolution.work_request
  where id = '6bfebc75-f9e2-4118-a86e-dae9c3ff5a32'
    and (context->'intent'->'inputs'->>'plan_id') = '8261674'
    and legacy_id = 'vision.work_requests:wr-8261674-1794937465-wb2ticketclass';
  if n <> 1 then
    raise exception 'guard: approved row does not name plan 8261674 in its intent or lost its legacy id';
  end if;

  select count(*) into n from resolution.work_request
  where context ? 'cancellation'
    and id in ('51d3e506-1bd8-40b5-b77f-4dca2df4dc7f', '5a022778-0ef6-4ada-9f7a-bfd7797b6659');
  if n <> 0 then
    raise exception 'guard: a draft row already carries a cancellation block';
  end if;
end $$;

-- 1. Link the approved W-B2 row to its plan. Status stays APPROVED: the plan
--    being completed is the plan's fact, not a work-request transition.
update resolution.work_request
set plan_id = '8261674',
    updated_at = now(),
    context = jsonb_set(
      context,
      '{reconciliation,plan_link}',
      jsonb_build_object(
        'at', now(),
        'by', 'engineer/freebuff',
        'plan_id', '8261674',
        'plan_status', 'completed',
        'why', 'Plan 8261674 is completed (PR #1026, #1022) and its resolution.implementation_plan parent now exists. The row already named the plan in context.intent.inputs.plan_id; only the plan_id column was empty.'),
      true)
where id = '6bfebc75-f9e2-4118-a86e-dae9c3ff5a32'
  and business_status = 'APPROVED'
  and plan_id is null;

-- 2. Close the two drafts as superseded, using the house cancellation shape.
update resolution.work_request
set business_status = 'CANCELLED',
    updated_at = now(),
    context = context || jsonb_build_object('cancellation', jsonb_build_object(
      'at', now(),
      'by', 'engineer/freebuff',
      'class', 'superseded',
      'reason', 'Stale DRAFT. Superseded by approved row 6bfebc75 for the same plan 8261674, whose build is merged (PR #1026, #1022). No unique undelivered scope; no requirement or artifact links.'))
where id = '51d3e506-1bd8-40b5-b77f-4dca2df4dc7f'
  and business_status = 'DRAFT'
  and plan_id = '8261674';

update resolution.work_request
set business_status = 'CANCELLED',
    updated_at = now(),
    context = context || jsonb_build_object('cancellation', jsonb_build_object(
      'at', now(),
      'by', 'engineer/freebuff',
      'class', 'superseded',
      'reason', 'Stale DRAFT. plan 8261675 build delivered by merged PR #1029 and #1030; the plan row is the delivery record. No unique undelivered scope; no requirement or artifact links.'))
where id = '5a022778-0ef6-4ada-9f7a-bfd7797b6659'
  and business_status = 'DRAFT'
  and plan_id = '8261675';

-- Post-state: one linked row, two superseded rows, no DRAFT left.
do $$
declare n int;
begin
  select count(*) into n from resolution.work_request
  where id = '6bfebc75-f9e2-4118-a86e-dae9c3ff5a32'
    and business_status = 'APPROVED' and plan_id = '8261674'
    and context->'reconciliation'->'plan_link'->>'plan_id' = '8261674';
  if n <> 1 then
    raise exception 'post: the approved row is not linked as intended';
  end if;

  select count(*) into n from resolution.work_request
  where id in ('51d3e506-1bd8-40b5-b77f-4dca2df4dc7f', '5a022778-0ef6-4ada-9f7a-bfd7797b6659')
    and business_status = 'CANCELLED'
    and context->'cancellation'->>'class' = 'superseded';
  if n <> 2 then
    raise exception 'post: expected 2 superseded draft rows, found %', n;
  end if;

  select count(*) into n from resolution.work_request where business_status = 'DRAFT';
  if n <> 0 then
    raise exception 'post: % DRAFT row(s) remain', n;
  end if;

  select count(*) into n
  from resolution.work_request w
  where w.plan_id is not null
    and not exists (select 1 from resolution.implementation_plan t
                    where t.plan_number = w.plan_id);
  if n <> 0 then
    raise exception 'post: % linked row(s) have no implementation_plan parent', n;
  end if;
end $$;

commit;
