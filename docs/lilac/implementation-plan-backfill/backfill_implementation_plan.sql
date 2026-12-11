-- backfill_implementation_plan.sql — make resolution.implementation_plan a real
-- projection of nebula.implementation_plans (the authoritative blueprint rows).
--
-- Why: the table held only two hand-inserted parent rows (plans 8261674 and
-- 8261675), added on 2026-12-11 so resolution.work_request.plan_id could satisfy
-- its foreign key. That is enough for the FK but not a projection: every other
-- plan number was absent, and the two rows carried a "table was empty" note that
-- stopped being true the moment they landed.
--
-- What: one upsert of all 55 blueprint plans. The upsert keys on plan_number, so
-- the two existing rows keep their ids (the work_request FK holds) and take the
-- source values. Four source rows name a requirement_id that resolution.requirement
-- does not hold; the column is left NULL and the dropped id is kept in metadata.
--
-- Idempotent: re-running changes nothing once the rows match the source.
--
-- Run:
--   psql "$DSN" -X -v ON_ERROR_STOP=1 -f docs/lilac/implementation-plan-backfill/backfill_implementation_plan.sql

\set ON_ERROR_STOP on
begin;

-- Guards: the source is what it looks like, and the target holds nothing that
-- the source cannot explain. Refuse rather than guess.
do $$
declare n int;
begin
  select count(*) into n from nebula.implementation_plans;
  if n <> 55 then
    raise exception 'guard: expected 55 source plans, found %', n;
  end if;

  select count(*) into n from nebula.implementation_plans
  where plan_number is null or title is null;
  if n <> 0 then
    raise exception 'guard: % source plans have a null plan_number or title', n;
  end if;

  select count(*) into n from nebula.implementation_plans
  where status not in ('draft','pending','approved','work_requested','completed','archived');
  if n <> 0 then
    raise exception 'guard: % source plans carry a status the target check rejects', n;
  end if;

  select count(*) into n
  from resolution.implementation_plan t
  where not exists (select 1 from nebula.implementation_plans p
                    where p.plan_number = t.plan_number);
  if n <> 0 then
    raise exception 'guard: % target rows have no source plan', n;
  end if;
end $$;

insert into resolution.implementation_plan (
  asset_id, plan_number, specification_id, requirement_id, title, goal, content,
  files_affected, acceptance_criteria, dependencies, status, tags, metadata,
  created_at, updated_at, valid_from, valid_until, recorded_on_dt, recorded_until_dt)
select
  p.asset_id,
  p.plan_number,
  p.spec_id,
  case when exists (select 1 from resolution.requirement r where r.id = p.requirement_id)
       then p.requirement_id end,
  p.title,
  p.goal,
  p.content,
  p.files_affected,
  p.acceptance_criteria,
  p.dependencies,
  p.status,
  p.tags,
  coalesce(p.metadata, '{}'::jsonb) || jsonb_strip_nulls(jsonb_build_object(
    'backfill_source', 'nebula.implementation_plans',
    'backfilled_on', '2026-12-11',
    'dropped_requirement_id',
      case when exists (select 1 from resolution.requirement r where r.id = p.requirement_id)
           then null else p.requirement_id::text end)),
  p.created_at,
  p.updated_at,
  p.valid_from,
  p.valid_until,
  p.recorded_on_dt,
  p.recorded_until_dt
from nebula.implementation_plans p
on conflict (plan_number) do update set
  asset_id            = excluded.asset_id,
  specification_id    = excluded.specification_id,
  requirement_id      = excluded.requirement_id,
  title               = excluded.title,
  goal                = excluded.goal,
  content             = excluded.content,
  files_affected      = excluded.files_affected,
  acceptance_criteria = excluded.acceptance_criteria,
  dependencies        = excluded.dependencies,
  status              = excluded.status,
  tags                = excluded.tags,
  metadata            = excluded.metadata,
  updated_at          = excluded.updated_at,
  valid_until         = excluded.valid_until,
  recorded_until_dt   = excluded.recorded_until_dt;

-- Post-state: a projection that disagrees with its source is not done.
do $$
declare n int;
begin
  select count(*) into n from resolution.implementation_plan;
  if n <> 55 then
    raise exception 'post: expected 55 target plans, found %', n;
  end if;

  select count(*) into n
  from nebula.implementation_plans p
  join resolution.implementation_plan t on t.plan_number = p.plan_number
  where p.title is distinct from t.title
     or p.goal is distinct from t.goal
     or p.status is distinct from t.status
     or p.updated_at is distinct from t.updated_at;
  if n <> 0 then
    raise exception 'post: % target rows differ from their source plan', n;
  end if;

  select count(*) into n
  from resolution.implementation_plan t
  where t.metadata->>'backfill_source' is distinct from 'nebula.implementation_plans';
  if n <> 0 then
    raise exception 'post: % target rows are not marked as backfilled', n;
  end if;

  select count(*) into n
  from resolution.implementation_plan
  where metadata ? 'dropped_requirement_id';
  if n <> 4 then
    raise exception 'post: expected 4 rows with a dropped requirement id, found %', n;
  end if;

  select count(*) into n
  from resolution.work_request w
  where w.plan_id is not null
    and not exists (select 1 from resolution.implementation_plan t
                    where t.plan_number = w.plan_id);
  if n <> 0 then
    raise exception 'post: % work_request rows lost their plan parent', n;
  end if;

  select count(*) into n from nebula.v_plan_status_drift;
  if n <> 0 then
    raise exception 'post: v_plan_status_drift reports % rows', n;
  end if;
end $$;

commit;
