# implementation_plan backfill

`resolution.implementation_plan` was empty until 2026-12-11. Two rows (plans
8261674, 8261675) were inserted by hand to satisfy
`resolution.work_request.plan_id`'s foreign key during the W-B2/W-B3 close-out.
The row note said so: "Parent row for the work_request.plan_id link. The table
was empty, so the foreign key could not be satisfied."

That is a workaround, not a projection. This directory makes the table a copy of
the authoritative blueprint rows instead.

## What `backfill_implementation_plan.sql` does

- Guards that `nebula.implementation_plans` holds 55 plans, that no plan misses
  a `plan_number` or title, that every status passes the target check, and that
  the target holds no row the source cannot explain.
- Upserts all 55 plans, keyed on `plan_number`. The two hand-inserted rows keep
  their ids (the `work_request` FK keeps holding) and take the source values.
- Leaves `requirement_id` NULL for the four plans whose requirement id is not in
  `resolution.requirement` (8261641-8261644), and keeps the dropped id in
  `metadata.dropped_requirement_id`.
- Marks every row with `metadata.backfill_source` and `metadata.backfilled_on`.
- Checks the post-state: 55 rows, no row differs from its source on
  title/goal/status/updated_at, every row marked, 4 dropped requirement ids, no
  `work_request` row without its plan parent, `nebula.v_plan_status_drift` = 0.

The whole script runs in one transaction. It is idempotent: a second run leaves
the rows as they are.

## Run

```bash
psql "$DSN" -X -v ON_ERROR_STOP=1 \
  -f docs/lilac/implementation-plan-backfill/backfill_implementation_plan.sql
```

`DSN` for the local stack: `postgres://pguser:pgpass@172.17.0.1:5432/nexus`.

## Why not a migration

The table is a projection of `nebula.blueprints_history` through
`nebula.implementation_plans`; there is no schema change. The reconciler and the
receipt stream stay the owners of blueprint status. This is a one-time copy plus
its checks, kept as a document so the state is reproducible.
