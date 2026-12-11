# Proposed v3 amendment to the WorkRequest disposition ledger — 3 rows added, 30 statuses re-read, 1 verdict corrected

**Status: PROPOSED — NOT RATIFIED, NOT APPLIED.** This is a proposal for the
Planner. `docs/workrequest-disposition-amendment-v3.json` carries no
`ratified_by` record, and this file changes no `resolution.work_request` row.
`bin/verify-workrequest-disposition.py` still reads
`docs/workrequest-disposition-amendment.json` (v2, ratified 2026-11-12), so it
stays red on the drift described below until the Planner ratifies.

Revised 2026-12-11. The 2026-11-18 version of this file proposed one row
(`66b9d2e0`, PROMOTE) and was drafted before the 2026-12-10 cancellation batch.
That batch cancelled `66b9d2e0` itself, so the one-row proposal is out of date;
this revision replaces it.

## Why the verifier is red

Every remaining failure has one cause: v2 is a snapshot taken 2026-11-12, and
two recorded acts moved the live table afterwards.

| Red | Count | Cause |
|---|---:|---|
| `business_status` is `CANCELLED`, artifact recorded `DRAFT` | 30 | Planner cancellation batch 2026-12-10T05:41:48Z, record `92c746e6`; each row carries `context.cancellation` (`by: planner/freebuff`, class `obsolete` / `test_debris` / `superseded`, with its reason) |
| row `6217db7f` (plan 8261650) projects `completed`, artifact recorded `pending` | 1 | plan 8261650 closed through the receipt stream (review_pass); `v_plan_status_drift` is 0 |
| live count is 44 `CANCELLED` / 30 `DRAFT`, artifact-derived | — | the same 30 rows |
| plan-status distribution records 1 `pending`, live has 0 | — | 8261650 completed; plan 8261668 also completed, so the recorded gap is closed |
| rows `83fa8294`, `d0b90731` not classified | 2 | both created after the v2 snapshot (2026-11-21, 2026-12-05) and cancelled in the same 2026-12-10 batch as stale drafts of plan 8261676 (`superseded by merged PR #1148`) |

The 30 status changes and the 2 new rows are the same act. No other live row
moved: 46 ledger rows still exist, 52 live rows in total, and the three
`#8261674`/`#8261675` rows remain dispositioned out of window exactly as PR
#1199 asserts.

## Proposed amendment

`docs/workrequest-disposition-amendment-v3.json` is the machine-readable draft:
v2's 46 rows with their live `business_status`/`plan_status`, plus the three
out-of-window rows.

| Counter | v2 (ratified) | v3 (proposed) |
|---|---:|---:|
| total rows | 46 | **49** |
| RETIRE | 23 | **27** |
| PROMOTE | 12 | **11** |
| COMPILE / KEEP-COMPLETED / MERGE | 1 / 2 / 8 | unchanged |
| `business_status` DRAFT | 30 | **0** |
| `business_status` CANCELLED | 14 | **47** |
| `business_status` COMPLETED | 2 | unchanged |
| plan_status completed / archived / `""` | 30 / 4 / 11 | **34 / 4 / 11** |

The three added rows are all `RETIRE`. That is the verdict v2 gives every one of
its 14 `CANCELLED` rows, and all three were cancelled by the Planner as stale
drafts with no undelivered scope. `d0b90731` is not a `MERGE` of `83fa8294`:
a MERGE target must be a `PROMOTE` row, and `83fa8294` is itself a cancelled
draft.

## Is a CANCELLED row with an old MERGE/PROMOTE/COMPILE verdict coherent?

Mostly yes, and exactly one case is not.

The verdict and `business_status` answer different questions. v2 ratified the
verdicts as "the historical disposition of the table": where the row's intent
went. `business_status` is the row's lifecycle. The 2026-12-10 batch closed 30
rows; it did not change where their intent went, so a cancelled row may keep a
`MERGE`, `PROMOTE` or `COMPILE` verdict. Checked against the payloads and the
batch's own reason text:

- The 8 `MERGE` rows are their target's payload apart from per-row identity,
  `metadata`, `execution_state` and (for three of them) `path`/`artifacts`.
  The batch reason names the same duplicates.
- The 12 `PROMOTE` rows and the `COMPILE` row name plan numbers the batch
  reason itself calls `completed` (or `archived` for 8261639), so the intent
  really was carried by a delivered plan.
- The 8 further rows that moved in the same batch were already `RETIRE`
  (probe debris), and stay `RETIRE`.

The exception is `e16cec45`. It held the only `PROMOTE` for `I8` while the
batch closed it as `test_debris`, "no plan, no delivered scope" — the class
that `RETIRE`s its eight sibling `I8` probes. A `PROMOTE` there claims a closed
probe is the live carrier of an item, which the later Planner act contradicts.
**Proposed: `e16cec45` becomes `RETIRE`**, with `intent: I8` kept and the
rationale recording that the reusable harness need was delivered as I8. That
keeps the provenance and drops the claim that the row still carries it. The
other 20 rows keep their verdicts; they are historical statements the
cancellation did not retract.

This is a judgement about which act governs a row's disposition: the ratified
history or the later live cancellation. v3 takes the later act for
`e16cec45` only, because it is the one row where the two cannot both be true.
The Planner confirms or rejects that reading when it ratifies.

`66b9d2e0` is the one case the earlier proposal got wrong: it is now
`CANCELLED` (`obsolete`, plan 8261673 completed), so `RETIRE` replaces the
proposed `PROMOTE`.

## What the ratification act must contain

One Planner record (`recordType: decision`, tagged `to:engineer`,
`type:decision`) stating that v3 is ratified with 49 rows and the three `RETIRE`
verdicts as written. That record's id becomes `ratified_by.planner.record_id`
and its date `ratified_at`; the Architect approval `64e1aa2b` covers the
disposition surface and the verifier contract, neither of which changes, so the
draft keeps it as `ratified_by.architect`. No agent may pre-fill either field.

The guard no longer holds any expected count. This branch makes
`bin/verify-workrequest-disposition.py` derive the verdict, `business_status`
and plan-status distributions from the artifact's rows (`expected_counts`), and
check any summary block the artifact declares against those rows. `EXPECTED_*`
and `derive_plan_status_counts` are gone, so v3 needs no count edit in code and
a later amendment needs none either. The artifact now declares `total`,
`counts`, `business_status_counts` and `plan_status_counts` so the summary is
checked, not trusted. The single-status constant `LIVE_QUEUE_EXPECTED_STATUS`
is gone too: row `6217db7f`'s plan status is read from its artifact row, and
only the row's identity stays in code.

Then one applying change when the Planner ratifies:

1. `VERSION` → 3; `SUPERSEDES` → the `supersedes` object in the v3 file.
2. No status edit: v3 records `6217db7f` at `completed` (plan 8261650 is
   closed), and the guard now takes that value from the artifact.
3. Replace the "no pending plan without a WorkRequest" **error** with a warning:
   the recorded 8261668 gap is closed and no plan is pending, so an empty gap
   list is now the expected state. (The per-row plan-status check already fails
   if a plan regresses.)
4. Remove `66b9d2e0` from `PINNED_OUT_OF_WINDOW_ROWS` / `PINNED_ROW_REASONS` and
   its pin tests: a pin must not outlive the verdict it stood in for.

Checked against live data with those constants and ratification fields filled
locally: `validate_artifact` returns no errors and `validate_live` returns no
errors after step 3 (only the dispositioned-row warning and the `plan_id`
warning). The `plan_id` warning now reads `0/49` from the artifact. That is a
harness run, not the guard: the guard stays red until step 1 follows a real
Planner record.

## What ratification does not authorize

- No `business_status` mutation and no `plan_id` backfill — v2 keeps
  `live_schema_data_application: admin_gated_separate_step`, and the 2026-12-10
  cancellations are already applied.
- No change to any plan status; `v_plan_status_drift` stays 0 and the receipt
  stream stays the source.
- No re-opening of the AC13 window: no new disposition comments, no third
  close-out receipt, no plan-text edit.
- No removal of the three dispositioned out-of-window rows added in PR #1199;
  they are asserted state, not ledger rows.

## Confirm the rows have not moved before ratifying

```bash
python3 - <<'PY'
import json
import psycopg2
doc = json.load(open("docs/workrequest-disposition-amendment-v3.json"))
conn = psycopg2.connect("postgres://pguser:pgpass@172.17.0.1:5432/nexus")
conn.set_session(readonly=True)
cur = conn.cursor()
cur.execute("""select w.id::text, w.business_status, coalesce(p.status,'')
                 from resolution.work_request w
                 left join nebula.implementation_plans p
                   on p.plan_number = substring(w.legacy_id from 'wr-([0-9]+)')""")
live = {r[0]: r for r in cur.fetchall()}
bad = [r["row_id"][:8] for r in doc["rows"]
       if live.get(r["row_id"], (None, None, None))[1:] != (r["business_status"], r["plan_status"] or "")]
print("moved rows:", bad or "none")
PY
```
