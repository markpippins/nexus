# Which surface wins for a plan's status — and why `blueprint_status` goes stale

**Written:** 2026-11-21 · **Updated:** 2026-12-06 · **Status:** shipped in V223
(`sql/V223__plan_status_live_and_setter.sql`) plus `bin/reconcile-blueprint-status.py` and its
timer. The analysis is kept as the design record; §5 now describes what actually landed, not a
proposal.

## 1. The question

Plan `8261668` was `pending` in every plan surface while the ticket layer showed it finished. Which
surface is authoritative, and why do the others drift?

## 2. What the surfaces actually are (measured, live)

| Surface | Kind | Where its status comes from |
|---|---|---|
| `resolution.receipt` | table | The **event stream**: one row per lifecycle fact (`plan_create`, `implementation`, `review_pass`, `block`, `review_reject`, …), keyed in `refs->>'plan_id'` |
| `nebula.receipts_unified` | **view** | Projects `resolution.receipt`-family rows; column `plan_id` |
| `nebula.plan_status` | **view** | `derived_status` = latest receipt of the plan (with `HOLD`/`CANCELLED` precedence) |
| `nebula.blueprints_history` | **table** (canonical row store, V171 / ruling `5e6d4b02`) | `blueprint_status` — a **denormalized copy** written at row-creation time |
| `nebula.v_blueprints` | view | `blueprint_status` of bitemporally-current rows |
| `nebula.implementation_plans` | view | `blueprint_status AS status`, folded over `payload` |

So `implementation_plans` is **not** a table and not authoritative: it is a compatibility fold over
`blueprints_history`. Writing to it writes through to the canonical table (it is auto-updatable), which is
why the `8261668` correction propagated to all three views at once.

## 3. The answer

**The receipt stream is the truth for status.** `blueprint_status` is a cache. `plan_status.derived_status`
is the intended derivation of the receipt stream and is the surface conduit reads.

Receipt stream for the five open plans (latest receipt per plan, `resolution.receipt`):

| Plan | Latest receipt | Meaning |
|---|---|---|
| `8261650` | `block` (2026-11-17) | not complete |
| `8261668` | `review_pass` (2026-11-16) | **complete** |
| `8261673` | `review_pass` (2026-11-16) | **complete** |
| `8261674` | `implementation` (2026-11-17) | review outstanding |
| `8261675` | `implementation` (2026-11-19) | review outstanding (ticket expired 11-20) |

**Correction to the previous report.** I reported `8261673` as unsupported because I searched
`kernel.receipt` and `kernel.transition_event`. Those are the **ticket** layer. The plan's lifecycle lives
in `resolution.receipt`, which has both `implementation` and `review_pass` for `8261673` on 2026-11-16.
The source claim was right; my evidence path was wrong. The row is synced accordingly in this change.

## 4. Why the cache goes stale — the actual mechanism

Two independent defects, and **neither is a live mirror trigger**:

1. **No writer on status change.** The only thing that ever wrote `blueprint_status` was the V171
   write-through mirror, an `AFTER INSERT` trigger on the *frozen legacy* table
   `nebula.implementation_plans_history`. It is not attached in the live database at all (the only trigger
   on `blueprints_history` is `trg_blueprints_audit`). Even where staged, `ON CONFLICT (id) DO NOTHING`
   means an `UPDATE` — which is what a status change is — can never propagate. V176 retires it outright
   once writers are cut over.
2. **The receipt→plan join is broken by identifier type.** `nebula.receipts_unified.plan_id` mixes key
   spaces: **171** rows carry a 7-digit plan number (`8261668`), **196** carry a UUID, **1934** carry
   something else. `nebula.plan_status` joins `r.plan_id = p.id` where `p.id` is a **uuid**. Every receipt
   keyed by plan number therefore fails to attach, `derived_status` comes back `NULL`, and every
   downstream view falls back to the stale `blueprint_status`. That is why the plan reads `pending` even
   when a `review_pass` receipt exists.

Defect 2 is the one to fix first: it makes the derived surface *wrong even when the cache is right*.

## 5. What shipped (V223, 2026-12-06)

Plan `8261676`. The migration lands flat at `sql/V223__plan_status_live_and_setter.sql` — the plan
named `sql/migrations/V223__…`, but the V-series lives flat in `nexus/sql/` (the V205 precedent,
recorded in `sql/migrations/README.md`).

### 5.1 `nebula.v_plan_status_live` — the identifier split, resolved on read

One row per bitemporally-current blueprint, with its latest **plan** receipt matched on both key
shapes:

```sql
r.refs->>'plan_id' IN (b.plan_number, b.id::text)
  AND lower(r.kind) <> 'planning'
ORDER BY r.created_at DESC, r.id DESC
```

It reads `resolution.receipt` directly, **not** `nebula.receipts_unified`. The unified view also
projects ticket-layer rows (execution/vision), and ticket events are not plan lifecycle facts:
`8261650` has a later ticket-level `review_pass` while its plan stream's latest fact is `block`.
Deriving plan status from the ticket layer would mark unfinished plans complete — the exact failure
this plan removes.

`receipt_status` is the mapped blueprint vocabulary, via the one mapping function
`nebula.fn_receipt_kind_to_blueprint_status(text)`:

| `resolution.receipt.kind` | `blueprint_status` |
|---|---|
| `plan_create`, `requeued`, `hold` | `pending` |
| `implementation`, `review_reject` | `work_requested` |
| `review_pass` | `completed` |
| `block`, `plan_block` | `blocked` |
| `cancelled`, `abandoned` | `archived` |
| anything else (incl. `api_limit`) | `NULL` — an unrecognised kind must not invent a status |

`blocked` is new to the status CHECK. The previous six values could not name a block; mapping it to
`pending` is what created the phantom backlog.

Drift is a surface, not a suspicion: `nebula.v_plan_status_drift` selects rows where `receipt_status`
is non-NULL, differs from `cached_status`, and the receipt is **newer** than the status version
(V224; see §5.4).

### 5.2 `nebula.fn_blueprint_set_status(plan_number, status, reason)` — the only writer

`blueprints_history` is bitemporal, so a status change is **close + insert**, never an in-place
`UPDATE`. The function:

1. takes a per-plan advisory lock (`pg_advisory_xact_lock`) so concurrent setters cannot both close
the same row;
2. selects the open row `FOR UPDATE`;
3. returns the current id unchanged when the status already matches — idempotent, no write;
4. sets `valid_until` and `recorded_until_dt = now()` on the old row;
5. inserts a new row with a new id, `valid_from`/`recorded_on_dt = now()`, infinity sentinels, the
same `asset_id`, the original `created_at`, and `payload || {'status_reason': reason}`.

The superseded row stays queryable; the open row carries the new status. The function body contains
no `SET blueprint_status`.

The in-place writers were migrated with it: `typescript/conduit-mcp/src/db.ts` (`softDeletePlan`,
`undeletePlan`, and `upsertPlan`'s archive branch) now call the setter instead of updating the
column. Remaining `blueprint_status` writes are INSERTs at row creation, which are not status
changes.

### 5.3 The reconciliation job (option A, shipped)

`bin/reconcile-blueprint-status.py` reads `v_plan_status_drift` and, with `--apply`, calls the setter
once per drifted plan. `--dry-run` writes nothing. A second `--apply` reports 0 drift. The
service/timer pair (`bin/reconcile-blueprint-status.{service,timer}`, every 15 minutes) carries it;
the drift window is therefore at most one timer period.

Option B (event-driven writer in the receipt-issuing path) remains the follow-on increment, as
before. The INSERT-only mirror stays retired (V176) and must not be repaired.

### 5.4 V224 — a status version newer than the last receipt wins (`sql/V224__plan_status_drift_newer_fact.sql`)

V223's drift predicate had no time bound, so it also flagged the opposite case: a cache changed
deliberately *after* the last receipt. The first live reconciliation showed how common that is — 7 of
11 rows were terminal states reached by recorded decisions the receipt stream never learned about:

| plans | terminal state | why the receipts stop earlier |
|---|---|---|
| `8261646`, `8261660`, `8261662`, `8261664` | `completed` | closed `already-delivered` with merged PRs (#366; #624/#632/#645; #826; #824) and no `REVIEW_PASS` receipt |
| `8261639`, `8261652` | `archived` | umbrella archived at decomposition into children (records `3301fe48`, `51760ccf`) |
| `8261655` | `archived` | W-C duplicate retired in favour of delivered `8261665` (records `430f8fb1`, `b0afcb94`) |

A bitemporal status version is itself a recorded lifecycle fact, so the reconciler must not replace a
newer fact with an older one. V224 adds `status_version_from` (the open version's `valid_from`, which
`fn_blueprint_set_status` sets on every write) to `v_plan_status_live`, and requires
`receipt_at > status_version_from` for drift. Consequences:

- a terminal state restored through the setter carries `valid_from = now()`, so it stops drifting
  immediately instead of being reverted on the next tick;
- a genuinely stale cache (receipt newer than the cache — the `8261676` case) still reconciles;
- equal timestamps are agreement, because the comparison is strict.

This does not weaken the receipt stream's authority; it orders the two recorded fact sources by time.

## 6. Do not do this

- Do not `UPDATE nebula.blueprints_history SET blueprint_status = …` in place as a routine repair. It
  destroys the bitemporal record of the prior state; the 2026-11-21 correction was a one-off
  reconciliation with an explicit evidence citation, not a pattern to copy. Since V223 the supported
  path is `fn_blueprint_set_status` (close + insert).
- Do not derive status from `kernel.transition_event`. That is the ticket lifecycle; a plan can have
  `review_pass` receipts and no kernel ticket events at all (`8261673` is exactly that case).
- Do not treat `nebula.implementation_plans` as a table to be corrected. It is a view over
  `blueprints_history`; correcting it *is* correcting the canonical table.
