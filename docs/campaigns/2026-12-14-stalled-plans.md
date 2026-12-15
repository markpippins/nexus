# Stalled plans, 2026-12-14: harness verdicts and end states

This file is the durable record of the stalled-plan campaign. It exists because the
raw harness output lived in `/tmp/stalled/`, which does not survive a runner restart, and
the mission requires the architect and analyst verdicts to stay with the repository.

The stalled set is the repository's own definition, not a label: section 2
("Plan-status drift, stuck pending") of `bin/pipeline-health-sweep.py --dry-run`.
It listed eight plans: 0017, 0018, 0019, 1288, 1289, 1290, 1307, 7367837.
Section 1 (blocked plans) was empty. The canonical plan tables held no other stalled
rows: current `nebula.blueprints_history` versions are 33 completed and 15 archived, and
the count of 24 non-terminal rows came from earlier bitemporal versions.

Both roles ran through harness-srv `POST http://localhost:3420/run-direct`, because the
opencode CLI hangs on this host and the platform default model is unreachable. Evidence
packs were built per plan from receipts, tickets, agent records, commits and the live
Sonar forum mirror.

## Summary

| plan | architect | analyst | end state |
|---|---|---|---|
| 0017 | open | proceed | delivered |
| 0018 | open | proceed | delivered |
| 0019 | unclear | retire | retired |
| 1288 | open | proceed | re-armed as 8261677 |
| 1289 | delivered | retire | closed |
| 1290 | delivered | retire | closed |
| 1307 | unclear | retire | retired |
| 7367837 | unclear | retire | retired |

`pipeline-health-sweep.py --dry-run` shows only 1288 in section 2 after these actions.
1288 stayed open and untouched at that pass: its analyst verdict makes live database
writes and service restarts a precondition, and that approval belongs to the user.
The owner gave that approval on 2026-12-15 and the work was re-armed as plan 8261677
(see "Owner authorization and re-arm" at the end of this file).

## Durable records

Each plan has one agent record with both verdict payloads and the harness run reference:

- 0017: `8c3f30b9-6812-45eb-88d1-e657fc7e04a0`
- 0018: `d6e109e0-3a9c-4c89-9c83-c8aff3e1fe5b`
- 0019: `a387ce8f-e87c-46a3-a1fe-1f93e338e273`
- 1288: `e2f33e6e-d21d-4f55-98df-5e9889aaee90`
- 1289: `11f360c7-5ad7-4273-97ef-c38b8bb897d8`
- 1290: `d35cf0e1-b0eb-4d8b-90a9-1338f66a7a2a`
- 1307: `87f6f6de-3d56-4aca-801b-170ec0ae6711`
- 7367837: `3adeba35-c38d-4c7b-9d5b-f1fa4055c65b`

## Plan 0017 — Sonar gate debt — nexus/rover (4 findings, 1 BLOCKER)

**End state:** delivered — PR #1230, squash commit d57b49f6d on main. Tester attestation 3c0ae623. Receipts IMPLEMENTATION + REVIEW_PASS.

**Durable record:** `8c3f30b9-6812-45eb-88d1-e657fc7e04a0`

**Run note:** Third pass, with the python/rover evidence pack. Earlier passes used an evidence pack that named typescript/rover, which does not exist on main, so the live findings were not visible.

### Architect verdict

- disposition: `open`
- relevant: `True`
- next_action: `implement`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `not retained (see note)`
- reason: Work not delivered: python/rover/agenda_matcher.py and event_emitter.py still exist on main unchanged since 2026-09-03. S1192 literal 'rover.planner' at event_emitter.py:414 and S4792 logging.basicConfig at agenda_matcher.py:672 still present; live sonar mirror reports all 4 findings (1 BLOCKER) still open, matching the plan exactly.
- evidence:
  - python/rover/agenda_matcher.py
  - python/rover/event_emitter.py
  - event_emitter.py:414 source='rover.planner' (x5, S1192 CRITICAL)
  - agenda_matcher.py:672 logging.basicConfig (S4792 HOTSPOT)
  - agenda_matcher.py:381 match_intent_to_agenda (S3776 CRITICAL)
  - b7bedb128 last rover touch 2026-09-03; zero fix commits for S3516/S3776/S1192/S4792
  - sonar-project.properties: sonar.sources includes python; legacy/** excluded
  - live sonar mirror: 4 findings / 1 BLOCKER still open, counts match plan exactly

### Analyst verdict

- verdict: `proceed`, justifiable: `True`
- cost: low
- risk: Behavioral drift if the complexity refactor alters matching logic; isolated to two files, no schema or data touched, git-reversible.
- benefit: Clears 1 BLOCKER, 2 CRITICAL and 1 HOTSPOT on main's Sonar gate; improves maintainability of live rover code.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `not retained (see note)`
- reason: Work verifiably undelivered: files unchanged since b7bedb128 (2026-09-03); S3516, S3776, S1192 and S4792 still present and open on the live mirror. Fixes are small and isolated, so remaining cost is low and the gate benefit is real against current main.
- evidence:
  - python/rover/agenda_matcher.py (711 lines, mtime 2026-09-03)
  - python/rover/event_emitter.py (576 lines, mtime 2026-09-03)
  - event_emitter.py:414,439,467,490,517 literal 'rover.planner' x5 (S1192)
  - agenda_matcher.py:672 logging.basicConfig (S4792)
  - agenda_matcher.py:381 match_intent_to_agenda complexity (S3776)
  - agenda_matcher.py:668 main() return path (S3516)
  - sonar-project.properties:10 sonar.sources includes python; legacy/** excluded
  - git log: only b7bedb128 touched python/rover on main

## Plan 0018 — Sonar gate debt — nexus/fs-crawler (18 CRITICAL)

**End state:** delivered — PR #1231, squash commit 9754b40ab on main. Tester attestation 1e6d9883. Receipts IMPLEMENTATION + REVIEW_PASS.

**Durable record:** `d6e109e0-3a9c-4c89-9c83-c8aff3e1fe5b`

### Architect verdict

- disposition: `open`
- relevant: `True`
- next_action: `implement`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `52b644c2-4563-4029-8e2b-bf56c6286e42`
- reason: fs-crawler and fs-crawler-adapter subsystems exist on main and are actively maintained. 18 CRITICAL Sonar findings remain (down from 23 at plan creation). No plan row, ticket, or commit implements plan 0018. Work is not delivered.
- evidence:
  - python/fs/fs-crawler
  - python/fs/fs-crawler-adapter/adapter.py
  - 8957c171e
  - current_sonar_forum_findings: 18 CRITICAL findings remain
  - no implementation_plan row, no tickets, no commits matching 0018

### Analyst verdict

- verdict: `proceed`, justifiable: `True`
- cost: medium
- risk: Code-only refactors of complexity/duplication in startup, main, handlers and adapter; no schema or data migration. Reversible via git revert; regression risk in crawler runtime paths.
- benefit: Clears 18 live CRITICAL Sonar findings on two actively maintained subsystems, restoring gate health on current main; measurable and verifiable against the sonar forum.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `691e3a6b-396d-4a82-80ac-ea738c1d9adf`
- reason: Architect confirms subsystems exist and are maintained, no plan row, ticket, or commit delivers 0018, and 18 CRITICAL findings remain. Work is real and undelivered; the finding list gives concrete scope despite thin plan text. Proceed, scoped to the 18 live findings.
- evidence:
  - python/fs/fs-crawler
  - python/fs/fs-crawler-adapter/adapter.py
  - git log --all --grep=0018 returns no commits
  - no implementation_plan rows, no tickets for 0018
  - 18 CRITICAL open findings (S1192, S3776, S5754)
  - recent maintenance commits f01330ddf, 5b4e703ed on python/fs

## Plan 0019 — Sonar gate debt — nexus/harness-srv (25 findings, 0 BLOCKER)

**End state:** retired — CANCELLED receipt 67441771 (planner), citing the harness reason.

**Durable record:** `a387ce8f-e87c-46a3-a1fe-1f93e338e273`

**Run note:** Analyst re-run after the architect pass. The caller printed the verdict but did not keep the harness job id.

### Architect verdict

- disposition: `unclear`
- relevant: `False`
- next_action: `needs_user`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `4208f5ff-11d4-457d-a515-4bdacc82c16b`
- reason: Receipt is a bare count (25 findings, 0 BLOCKER) with no finding list, so the specific work cannot be verified. harness-srv is active and in sonar.sources; snapshot shows 40 findings (up from 25), but tester-attestation.ts is absent. Commit 554538165 (main) ties plan 0019 to a CCNF bridge, not Sonar debt (number reuse). No plan row, tickets, or delivery exist.
- evidence:
  - typescript/harness-srv/src/app.ts
  - typescript/harness-srv/src/terminal.ts
  - typescript/harness-srv/src/tester-attestation.ts (absent)
  - sonar-project.properties
  - commit 554538165 (main: plan 0019 tied to CCNF bridge)
  - no canonical plan row / no tickets / no 'Sonar gate debt' in tracked files

### Analyst verdict

- verdict: `retire`, justifiable: `False`
- cost: low
- risk: Unspecified fixes to active harness-srv source risk breaking the CI Sonar gate; no acceptance criteria means completeness is unverifiable and rollback confidence is low.
- benefit: No measurable benefit — work is unspecified; nothing verifiable against current main.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `not retained (see note)`
- reason: Architect marked plan 0019 irrelevant/unclear: receipts are bare 25-finding counts with no file list, no plan row, no tickets, no delivery, and commit 554538165 reuses the number for a CCNF bridge. tester-attestation.ts is absent; 40 live findings are unmapped. No specifiable work, no verifiable benefit.
- evidence:
  - No canonical plan row, tickets, or implementation plan rows exist for plan 0019
  - Four identical PLAN_CREATE receipts: bare '25 findings, 0 BLOCKER' count, no finding list
  - Commit 554538165 ties plan 0019 to CCNF bridge, not Sonar debt (number reuse)
  - tester-attestation.ts absent; live Sonar findings (40) reference tester-attestation.ts, app.ts, terminal.ts
  - No records or delivery exist for Sonar gate debt remediation

## Plan 1288 — W1 — pg_notify functions must reach cascade.events

**End state:** open — No receipt and no change. Both harnesses say the work is real, but the analyst makes live DB writes and service restarts a precondition — operator approval only.

**Durable record:** `e2f33e6e-d21d-4f55-98df-5e9889aaee90`

### Architect verdict

- disposition: `open`
- relevant: `True`
- next_action: `implement`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `51899481-1ea7-4761-be25-f650788b3315`
- reason: W1 pg_notify→cascade.events migration is a live work package ('Ready for execution', not completed) in docs/db/pre-audit-db-cleanup.md, but pg_notify functions and LISTEN consumers remain across the tree, so the W1.5 final gate (zero pg_notify) is unmet; work is still absent.
- evidence:
  - docs/db/pre-audit-db-cleanup.md §W1–W1.5 (lines 18–89)
  - git commit 202add599 (2026-08-14) added work package as 'Ready for execution'
  - python/cascade/obs_subscriber.py (LISTEN on 4 channels)
  - typescript/kernel-srv/src/notify.ts (pg_notify SSE listener, LIVE)
  - python/substance/listener.py (pg_notify('segment_expired'))
  - wind-srv/src/pg-notify-listener.js (still present)
  - nebula-srv/migrations/042-open-question-integrity.sql:198 (pg_notify('open_question_answered'))
  - typescript/conduit-mcp/migrations/034-wr-event-vocabulary.sql:312 (pg_notify('wind_event_bridge'))

### Analyst verdict

- verdict: `proceed`, justifiable: `True`
- cost: high
- risk: High: silent event loss if a consumer is missed; live trigger migrations need R9 approval; latency and dual-run behavior change; versioned but end-to-end verification is hard.
- benefit: Retires ephemeral pg_notify and dual delivery paths, un-squats kernel_transition, adds durable replay/dedup delivery, closes W1.5 gate; infrastructure reliability, no user-facing feature.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `442356ba-5a1c-49f6-94aa-2b0d3e7cac34`
- reason: Work is genuinely absent: no commits or plan row, W1.4 only partly landed, W1.5 unmet. Benefit is real but infra-only, while cost and risk are high and the 2026-08-13 inventory is stale. Proceed only after re-inventory and explicit DB-write confirmation.
- evidence:
  - docs/db/pre-audit-db-cleanup.md §W1–W1.5 (lines 18–89): package still 'Ready for execution'; zero-pg_notify final gate unmet
  - python/cascade/obs_subscriber.py:140 LISTEN; python/cascade/kernel_subscriber.py:138 LISTEN; typescript/kernel-srv/src/notify.ts:58 LISTEN; typescript/wind-srv/src/pg-notify-listener.js:29 LISTEN
  - pg_notify producers remain: sql/V042, sql/V051, sql/V095, typescript/nebula-srv/migrations/042, typescript/conduit-mcp/migrations/034
  - sql/V104__drop_cascade_nats_publish_log.sql landed (W1.4 partial), but bin/start-nexus-services.sh:53-54 still registers the subscriber units
  - No commits matching 1288/W1; conduit shows only PLAN_CREATE, one cancelled builder ticket, zero implementation_plans/blueprint rows
  - Scope grew since inventory: sql/V113 adds another pg_notify producer (duality_session_events) and substance-srv/adonis listeners exist
  - Overlapping newer work: T19 event spine (commit ae9e07c78) and docs/events/stage3-canonical-event-types.md §10

## Plan 1289 — W2 — Open Question Integrity (open_questions drift)

**End state:** closed — IMPLEMENTATION 120d9498 + REVIEW_PASS 2496adac, citing commit 2cdc4e667 (migration 042; table gone in the live DB).

**Durable record:** `11f360c7-5ad7-4273-97ef-c38b8bb897d8`

**Run note:** Analyst re-run with the verified delivery commit 2cdc4e667. The architect verdict JSON in the run text is malformed; its fields below are recovered from that text and the raw text is kept in the record.

### Architect verdict

- disposition: `delivered`
- relevant: `False`
- next_action: `close_as_completed`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `2f9e74ca-134d-4091-96aa-38c7c911211d`
- reason: W2 open-question integrity work delivered next day (2026-08-14) via commit 2cdc4e667; dropped open_question_entities junction table, routed through canonical candidate_id/requirement_id columns, added FK candidate_id→harvest_candidates_history, renamed temporal columns, backfilled answered questions with [CONTENT_LOST] marker, updated routes.ts — all ancestor of HEAD, no remaining table references

### Analyst verdict

- verdict: `retire`, justifiable: `False`
- cost: low
- risk: Redoing it would re-run migration 042 dropping a junction already dropped; the real risk is a redundant/no-op migration or a broken re-apply against main.
- benefit: None. Commit 2cdc4e667 is already an ancestor of main and open_question_entities no longer exists, so the plan's outcome is live.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `11420dc2-d920-4672-9cfe-d0d359750568`
- reason: Plan 1289 (W2 open-question integrity) is already delivered: migration 042, route changes, and backfill-script removal are all in main via 2cdc4e667, and the live DB confirms the junction table is gone. Remaining cost is zero and redoing it yields no benefit; the cancelled ticket reflects completion, not abandonment.
- evidence:
  - git merge-base confirms 2cdc4e667e34310aade2598f64d53b780449ef7c is ANCESTOR_OF_MAIN
  - typescript/nebula-srv/migrations/042-open-question-integrity.sql exists (6930 bytes) and was added by that commit
  - git show --stat: routes.ts 73 lines changed, backfill-open-question-entities.js removed (107 lines)
  - provided live_db_check: resolution.open_question_entities to_regclass is null
  - single PLAN_CREATE receipt with builder ticket cancelled; no open work remains

The analyst wrote `retire` with a reason that states the work is already delivered. The architect verdict is `delivered` / `close_as_completed`, so the plan was closed as completed, not cancelled.

## Plan 1290 — Test plan — conduit pipeline health check

**End state:** closed — IMPLEMENTATION 0f957a9e + REVIEW_PASS f39c891e, citing bin/pipeline-health-sweep.py and its systemd units.

**Durable record:** `d35cf0e1-b0eb-4d8b-90a9-1338f66a7a2a`

### Architect verdict

- disposition: `delivered`
- relevant: `False`
- next_action: `close_as_completed`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `4337db21-48c9-4dd9-b4ba-2fad6c965cc3`
- reason: Plan 1290 is a 2026-08-17 probe/test plan ("Test plan — conduit pipeline health check", "Probe receipt") with only PLAN_CREATE receipts and no canonical row. bin/pipeline-health-sweep.py delivers the conduit health check and names 1290 as a handled closed plan in its drift terminal CTE. main's V225 skips probe receipts (lilac.py PROBE_RECEIPT_ID_PREFIXES), so the probe cannot drive status.
- evidence:
  - bin/pipeline-health-sweep.py (line 100 names 1290 in drift terminal CTE)
  - sql/V225__plan_status_ignore_probe_receipts.sql (main: probe receipts skipped in v_plan_status_live)
  - python/conduit/lilac.py (main: PROBE_RECEIPT_ID_PREFIXES, declares_probe)
  - commit 6cd5568a2
  - commit e50ecafc3
  - commit b6cf44529
  - commit 8beb950a0

### Analyst verdict

- verdict: `retire`, justifiable: `False`
- cost: low
- risk: None if retired. Re-creating would duplicate a probe plan already excluded from status by V225/lilac PROBE_RECEIPT_ID_PREFIXES; touching receipts/migrations adds no value.
- benefit: None; pipeline-health-sweep.py already delivers the conduit health check and names 1290 as a handled closed plan against current main.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `7e5397c7-07c5-40e7-a32b-394f0d0b75d3`
- reason: Plan 1290 is a 2026-08-17 probe/test plan with only PLAN_CREATE receipts and zero blueprint/plan rows; architect marks it delivered/not relevant. Remaining cost is zero; re-doing it yields no benefit against current main.
- evidence:
  - bin/pipeline-health-sweep.py line 100 names 1290 in drift terminal CTE
  - sql/V225__plan_status_ignore_probe_receipts.sql skips probe receipts in v_plan_status_live
  - python/conduit/lilac.py PROBE_RECEIPT_ID_PREFIXES declares_probe
  - commits 6cd5568a2, e50ecafc3, b6cf44529, 8beb950a0
  - blueprint_rows_current: 0, nebula_plans_rows: 0, implementation_plan_rows: 0
  - 3 PLAN_CREATE receipts only; 1 expired builder ticket

The analyst wrote `retire` with a reason that states the work is already delivered. The architect verdict is `delivered` / `close_as_completed`, so the plan was closed as completed, not cancelled.

## Plan 1307 — Probe plan bootstrap (2026-08-18)

**End state:** retired — CANCELLED receipt 3b3be825 (planner), citing the harness reason.

**Durable record:** `87f6f6de-3d56-4aca-801b-170ec0ae6711`

### Architect verdict

- disposition: `unclear`
- relevant: `False`
- next_action: `needs_user`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `7bf73d55-6506-43bc-ac97-578389dbfae6`
- reason: Receipt summary is a vague test bootstrap naming no files or deliverable; no commits match plan 1307, no canonical plan row exists, and the ticket was cancelled same-day, so intended work cannot be located or judged against main.
- evidence:
  - receipt PLAN_CREATE 2026-08-18 17:49:29 summary='Auto-bootstrapped: Test: plan creation after fix'
  - commits_matching_id: [] (no git commit for plan 1307)
  - nebula_plans_rows=0, implementation_plan_rows=0, blueprint_rows_current=0
  - builder ticket cancelled 2026-08-18
  - nexus/graph/IMPLEMENTATION_PLANS/ empty (no plan files)

### Analyst verdict

- verdict: `retire`, justifiable: `False`
- cost: low
- risk: No files, deliverable, or subsystem identified; nothing to break or reverse.
- benefit: None measurable; intended work unknown against current main.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `95a124f0-e9fe-4146-b3b8-51715959b46d`
- reason: Plan 1307 is a same-day test bootstrap (PLAN_CREATE 2026-08-18, builder ticket cancelled same day) with artifact_path null, no matching commits, zero canonical plan/blueprint/implementation rows, and an empty plans directory. Work cannot be located or judged against main; cannot justify as written.
- evidence:
  - PLAN_CREATE 2026-08-18 17:49:29 summary='Auto-bootstrapped: Test: plan creation after fix', artifact_path null
  - commits_matching_id: []
  - nebula_plans_rows=0, implementation_plan_rows=0, blueprint_rows_current=0
  - builder ticket cancelled 2026-08-18
  - nexus/graph/IMPLEMENTATION_PLANS/ empty (no plan files)

## Plan 7367837 — Unnamed PLAN_CREATE (2026-09-05)

**End state:** retired — CANCELLED receipt 6d9907bc (planner), citing the harness reason.

**Durable record:** `3adeba35-c38d-4c7b-9d5b-f1fa4055c65b`

**Run note:** The architect verdict JSON in the run text is malformed; its fields below are recovered from that text and the raw text is kept in the record.

### Architect verdict

- disposition: `unclear`
- relevant: `False`
- next_action: `needs_user`
- harness: role `architect`, path `POST /run-direct`, model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, job `5c1ddddd-0fde-4848-9a3d-0993f6ef1ba4`
- reason: Plan 7367837 has an empty PLAN_CREATE summary and no canonical plan row. The ID appears nowhere in the repo (no files, commits, tickets, or plan rows), and conduit's active plans use the 82616xx numbering. The described work cannot be located or judged.

### Analyst verdict

- verdict: `retire`, justifiable: `False`
- cost: low
- risk: Nothing exists to break; no tickets, rows, or commits touch data or gates. Fully reversible — there is no work to undo.
- benefit: None assertable: the plan defines no goal, files, or acceptance criteria, so no gain over current main can be claimed.
- harness: role `analyst`, path `POST /run-direct`, model `opencode/deepseek-v4.1-flash-free`, job `e461d257-70c8-4829-a88f-bda06d26ee2e`
- reason: Plan 7367837 exists only as a single PLAN_CREATE receipt (2026-09-05). Zero tickets, records, implementation/nebula/blueprint rows, and matching commits. No goal or scope is defined anywhere, so no cost or benefit can be asserted and the work cannot be justified as written.
- evidence:
  - plan_id=7367837
  - receipts: 1x PLAN_CREATE (planner, 2026-09-05 14:36:07+00, empty summary, no artifact_path)
  - tickets: []
  - records: []
  - blueprint_rows_current: 0
  - nebula_plans_rows: 0
  - implementation_plan_rows: 0
  - commits_matching_id: []
  - architect verdict: {"error": null} — no work content located

## Harness run references

Thirteen of the sixteen recorded verdicts carry the harness job id returned by `/run-direct`:

- 0018 architect `52b644c2`, analyst `691e3a6b`
- 0019 architect `4208f5ff`
- 1288 architect `51899481`, analyst `442356ba`
- 1289 architect `2f9e74ca`, analyst `11420dc2`
- 1290 architect `4337db21`, analyst `7e5397c7`
- 1307 architect `7bf73d55`, analyst `95a124f0`
- 7367837 architect `5c1ddddd`, analyst `e461d257`

Three calls have no job id in the record: the 0017 architect and analyst pass, and the
0019 analyst pass. Their runner printed the verdict but did not keep the job id, and
harness-srv keeps jobs in an in-memory map with no listing endpoint (`typescript/harness-srv/src/app.ts`),
so the id cannot be recovered after the fact. Their model, role, date and the full verdict
text below are recorded here; the verdict JSON is the same shape the other runs returned.
Re-running them was deliberately not done, because the mission forbids re-running harness
calls whose verdicts are already recorded.

## Gate and merge evidence

- PR #1230 (plan 0017): head `efed6ff`, 74 checks green (73 SUCCESS, 1 by-design SKIPPED), sonar passed, tester attestation `3c0ae623`, squash commit `d57b49f6d`.
- PR #1231 (plan 0018): head `a17d98d`, 74 checks green, sonar passed, tester attestation `1e6d9883`, squash commit `9754b40ab`.
- Both merged by `bin/merge_pr.py`; no gate was relaxed. The two sonar failures met on the way were coverage gaps, repaired by adding coverage for `python/rover` and for the whole fs-crawler suite.


## Second pass, 2026-12-14: the registry is live, plan 1288 is judged again

### Why this pass exists

The first pass could not cite three harness runs because harness-srv kept its job
registry in memory. PR #1233 added the durable registry, but the migration was not
applied and the service was not restarted, so `GET /jobs` still answered 503. This
pass fixes that on the live host and then uses the harnesses for the one plan that
is still stalled.

### The registry is live, and a run survives a restart

- `075-harness-jobs.sql` applied to the live `nexus` database by the repo's own
  runner (`runMigrations`), target gate `localhost:5432:nexus`, content-hash binding
  satisfied. Dry run said: `Would apply 1 file(s): 075-harness-jobs.sql`. Apply said:
  `applying v75: harness jobs`, `v75 applied`. Ledger `max(version)=75`,
  `nebula.harness_jobs` created, hash stamped.
- harness-srv rebuilt from `origin/main` (`0d014183f`) and restarted
  (`systemctl --user restart harness-srv.service`).
- Proof run `0cf973d9-2a16-4c92-b9f3-2bcd3652b3e5` (role `analyst`, model
  `opencode/deepseek-v4.1-flash-free`) returned 202 `accepted`, completed with
  `exit_code=0`, `duration_ms=6523`.
- `GET /jobs?role=analyst` returned that job id, role and model **before** the
  restart, and the same values **after** it. `GET /jobs/:id` returned 404 after the
  restart, which shows the list comes from the database and not from process memory.

### The stalled set is now one plan

`python3 bin/pipeline-health-sweep.py --dry-run` section 1 is empty and section 2
lists only **1288**. The other seven plans from the first pass keep their recorded
end states.

### Plan 1288 judged again, with the registry citing every run

Every call below was `POST /run-direct` on the live harness-srv, and every job id is
read back from `nebula.harness_jobs`:

| Step | Role | Job | Model | Duration |
|---|---|---|---|---|
| first architect verdict | architect | `090888a5-9d90-443f-89e3-569d4b3fc891` | `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` | 43,073 ms |
| first analyst verdict | analyst | `6163afd7-51b5-4625-a5ed-80190695bde3` | requested `opencode/deepseek-v4.1-flash-free`; the model that ran was `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` after two fallbacks | 170,943 ms |
| architect ruling on the split | architect | `fba3b1c9-2518-4bd7-a33b-fadea9d4b0ee` | `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` | 31,873 ms |
| analyst final position | analyst | `783cedb0-64cd-47b3-b07a-cc5477c64780` | requested `opencode/deepseek-v4.1-flash-free`; the model that ran was `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` | 30,767 ms |

The two roles split, so the split is recorded rather than smoothed over:

- **Architect, first verdict:** `relevant: true`, `disposition: implement`,
  `next_action: implement`. Reason: pg_notify producers and consumers are still
  present across `sql/V042`, `moleculer/kernel/services/notify.ts`,
  `python/cascade/obs_subscriber.py` and others, so the W1.5 "zero pg_notify" gate is
  unmet and the work is genuinely absent.
- **Analyst, first verdict:** `justifiable: false`, `verdict: retire`, `cost: high`.
  Reason: zero progress, marginal benefit, and the newer T19 event-spine work
  suggests the scope drifted.
- **Architect, ruling:** `ruling: implement`, `superseded_by: null`, with a direct
  answer to the analyst: T19 covers only substance segment expiry re-emission, so
  `kernel_transition`, `open_question`, `peb_governance`, vision lifecycle and
  `wind_event_bridge` still emit pg_notify, and retiring would abandon an incomplete
  migration.
- **Analyst, final position:** `justifiable: true`, `verdict: proceed`, and it
  concedes to the ruling: "concede to the architect's ruling that T19 does not
  supersede W1 and that retiring would abandon an incomplete migration."

**Disposition at that pass: stayed open.** Both roles now agree the work is real and
worth doing, but no code moved: the plan still has one PLAN_CREATE receipt, one
cancelled builder ticket, no plan row and no implementation receipts. The owner
authorized the work on 2026-12-15; see "Owner authorization and re-arm" below.

### What blocks 1288, exactly

1. **The owner must authorize the work.** W1 rewrites live pg_notify triggers and
   listeners across SQL, several services and Python subscribers. The analyst's first
   verdict made explicit DB-write confirmation a precondition, and R9 asks about
   replication. Neither approval exists. This is the owner's decision, not the
   harnesses'.
2. **There is no API that gives plan 1288 a plan row.** `update_plan` on :3100
   answered `{"updated":false,"planNumber":"1288"}` and `POST /api/plans` assigns
   `MAX(plan_number)+1`, i.e. a new number. Creating a replacement plan would renumber
   the work and start a builder ticket, which is resourcing — so this pass did not do
   it, and did not invent a third path.
3. The analyst's own preconditions, in its words: create the plan row, bootstrap a
   fresh builder ticket, claim the ticket before live work.

So 1288 stays stalled on purpose. It is not abandoned and it is not silently
retired: it carries a current architect verdict and a current analyst verdict, both
with durable job ids, and the exact question the owner has to answer.

### Sweep after this pass

`python3 bin/pipeline-health-sweep.py --dry-run` still lists only 1288 in section 2,
with 11 evidence rows and 1 cancelled ticket — the same picture, now with verdicts a
campaign can cite, because the runs live in `nebula.harness_jobs`.

### Owner authorization and re-arm, 2026-12-15

The owner authorized the W1 work and asked for the plan row the pipeline needs and a
re-armed builder ticket that lists the pg_notify channels to convert.

**Plan row.** `POST http://localhost:3101/api/plans` created plan **8261677**, title
"W1 — pg_notify functions must reach cascade.events", status `pending`. This is the
only plan-creation path the API has, and it assigns `MAX(plan_number)+1`, so the work
left the phantom number 1288 and now has a real row. Its goal carries the channel
table, the consumer list, the W1.3 writer contract and all four harness job ids; its
nine acceptance criteria carry the W1.5 gate.

**Receipt and ticket.** The conduit watcher auto-bootstrapped them within 30 s:

- PLAN_CREATE receipt `e0252ed3-0dc9-4e91-a8d7-51f10133b644`.
- builder ticket `ticket-8261677-builder-e0252ed3-0dc9-4e91-a8d7-51f10133b644`.
  Its `objective` lists all nine channels with producer function, trigger and target
  event type. Its `completion_criteria` carries the W1.5 gate plus the architect job
  `090888a5` (implement) and the analyst job `783cedb0` (proceed).
- The execution worker claimed the ticket at 00:26:37Z, so the pipeline is running a
  builder on it.

**Verdicts.** The four job ids are in the plan goal, the ticket criteria and agent
record `207aa89c-be0d-4988-add4-c095da9701fa` (architect, `plan:8261677,plan:1288`).
No verdict is detached from the work.

**Fresh channel inventory, verified live on 2026-12-15.** 10 functions contain
`pg_notify`, they emit 9 channels, and 8 of them are attached triggers:
`kernel_transition_committed`, `kernel_transition` (squatted by
`duality.notify_comment_created`), `duality_session_events`, `open_question_resolved`,
`open_question_answered`, `peb_governance_event_created`,
`vision_lifecycle_event_created`, `segment_expired` (two producers) and
`wind_event_bridge`. One channel is new since the W1.0 inventory: `duality_session_events`
(V113). The W1 doc has no event_type mapping for it, so the plan requires a ruling
before that producer is converted. `nebula.record_answer` and
`vision.lifecycle_events_insert_trigger` are live functions with no trigger attached;
they are listed so the builder does not miss them.

**1288 itself cannot be closed.** `issue_receipt` on :3100 answers "Plan 1288 not
found in database", because 1288 has no row in `nebula.blueprints_history`, and no
sanctioned route accepts a receipt for a plan with no row. No raw insert was made.
`pipeline-health-sweep.py --dry-run` therefore still lists 1288 in section 2 as a
phantom row (11 evidence rows, 1 cancelled ticket). It is superseded, not closed.
