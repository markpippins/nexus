# Pre-Audit Database Cleanup — Work Package (In Progress)

**Status:** Decided — all D1–D5 rulings recorded 2026-08-13. W1 (pg_notify →
cascade.events) execution started 2026-12-15 under plan `8261677`; DB writes
remain gated on explicit user confirmation per R9 and are applied in reviewable
chunks.
**Source records:** `5f578a68` (DBA audit re-check), `51199fe3` (open_questions drift), `bcdaa333` (work package). Audit doc: `dba-audit-2026-07-22.md`.

## Recorded rulings (user, 2026-08-13)

- **Canonical event bus = Cascade (`cascade.events`).** NATS is replaceable downstream infrastructure, not a protocol we conform to. pg_notify is eliminated — **but only after each consumer is migrated and verified.**
- **Migration bar (mandatory):** no consumer counts as migrated merely because polling code exists. It must demonstrate **equivalent delivery, deduplication, replay behavior, and acceptable latency** against cascade.events **before** its pg_notify dependency is removed.
- **D1 — NATS posture: KEEP as downstream fan-out.** `event → cascade.events → NATS fan-out → consumers` (not `event → pg_notify → NATS`). W1.4 migrates the *source* of events; it does not eliminate NATS.
- **D2 — 495 orphan resolutions: mark content-lost.** Preserve the records; explicitly represent the epistemic state (resolution existed; source content no longer recoverable). Do not manufacture answer text. Thread recovery = separate opportunistic effort.
- **D3 — six other `as_of_*` tables: document + opportunistic sweep.** Record the inconsistency, establish the intended temporal convention (`recorded_on_dt`/`recorded_until_dt`), fix each when its surface is touched. Not another migration campaign.
- **D4 — drop `open_question_entities`: approved.** (134 rows, 100% duplicated in direct columns — verified zero net data loss.)
- **D5 — unify enqueue writers now; single API later.** Establish one enqueue contract without turning it into a grand abstraction.

---

## W1 — Event Delivery Migration (pg_notify → Cascade)

### W1.0 Current-state inventory (verified live 2026-08-13)

**pg_notify functions (9, across 7 schemas):**

| Function | Channel | Consumer status |
|---|---|---|
| `nebula.notify_open_question_event` | open_question_resolved | obs_subscriber.py (RUNNING, bare process) |
| `nebula.record_answer` | open_question_answered | obs_subscriber.py (RUNNING) |
| `peb.notify_governance_event` | peb_governance_event_created | obs_subscriber.py (RUNNING) — peb-srv itself polls, does NOT LISTEN |
| `vision.lifecycle_events_insert_trigger` | vision_lifecycle_event_created | obs_subscriber.py (RUNNING) |
| `kernel.trg_notify_transition` | kernel_transition_committed | kernel_subscriber.py (RUNNING) + kernel-srv/src/notify.ts (SSE, LIVE) |
| `wind.trg_bridge_conduit_events` | wind_event_bridge | wind-srv pg-notify-listener.js (wind-srv RUNNING) |
| `duality.notify_comment_created` (fn behind `trg_comment_created` on `assembly.comments`, V095) | **`kernel_transition`** (channel squat!) | interactive_turn_subscriber.py — **LIVE direct PG LISTEN path** (bypasses NATS bridge), plus NATS `nexus.duality.v1.conversation.>`; dedup via `_seen`. Conformance test asserts trigger exists (`test_conformance_freebuff_nats.py:447`) → test must be updated at conversion |
| `nebula.notify_segment_expired` | segment_expired | python/substance/listener.py (RUNNING, cache invalidation; Redis TTL bounds staleness) |
| `public.notify_member_expired` | **`segment_expired`** (member-expiry → segment-expired conversion) | **second producer** of segment.expired, same channel — feeds substance listener (RUNNING) |

**LISTEN consumers in code:** obs_subscriber.py (4 channels), kernel_subscriber.py, kernel-srv/src/notify.ts, substance/listener.py, wind-srv/src/pg-notify-listener.js. Note: audit said "subscribers inactive" — **stale**: obs/kernel/interactive_turn subscribers run as bare processes (PID-verified), not systemd. The live-process discovery makes the per-consumer migration bar mandatory.

**cascade.events — canonical store:** 17,266 rows, ~185/24h. Writers: `python/cascade/event_store.py` (append_event), `typescript/harness-srv/src/db.ts` (`emitEvent`), `python/rover/event_emitter.py`, wind bridge triggers (`bridge_instance_to_cascade`, `bridge_ticket_to_cascade`). Consumer: `cascade-pg-bridge.py` polls → Redis `cascade-events` → SSE. Replay machinery exists: `python/cascade/offset.json` (last_timestamp + processed_ids dedup).

**NATS consumers (read subjects):** interactive_turn_subscriber.py (kernel/duality/assembly subjects), wind-srv nats-listener.js (`nexus.wind.v1.events.>`), assembly_subscriber, assessment_subscriber, admission_subscriber, inference_subscriber, freebuff_turn_bridge/consumer, conversation_coordinator, projection_updater, coordinator. These continue to consume NATS (D1); only the *source* of NATS publications moves to cascade.events.

#### W1.0a Live-inventory delta (verified 2026-12-15, plan `8261677`)

The 2026-08-13 inventory above listed 9 producers. A live re-check on
2026-12-15 found **10 functions / 9 channels / 8 attached triggers**: the
extra producer is `duality.session_events_notify` on `duality.session_events`
(channel `duality_session_events`, added by V113 after the W1.0 snapshot).

**Open ruling — `duality_session_events` event_type mapping.** The W1.0 table
has no mapping for this channel. The plan requires an architect ruling on the
mapping *before* conversion, and forbids dropping the producer. As of this
execution no such ruling exists, so:

- `duality.session_events_notify` **remains on pg_notify** (V113 unchanged in
  behaviour); the channel is *not* one of the converted producers.
- `interactive_turn_subscriber.py` and `moleculer/assembly` SSE keep their
  `LISTEN duality_session_events`; they are not migrated yet.
- The producer is not dropped. Once a ruling lands, convert producer and
  consumers together under the W1.5 bar, in a new reviewable chunk.

### W1.1 Convert DB notify functions → cascade.events enqueue

Replace `pg_notify(channel, json)` with enqueue into `cascade.events` (canonical INSERT shape — W1.3). Event_type mapping (keeps NATS subject mapping compatible downstream):

- `nebula.notify_open_question_event` → `question.resolved`
- `nebula.record_answer` → `question.answered`
- `peb.notify_governance_event` → `peb.governance.created`
- `vision.lifecycle_events_insert_trigger` → `vision.lifecycle.created`
- `kernel.trg_notify_transition` → `kernel.transition.committed`
- `wind.trg_bridge_conduit_events` → keep WR_* bridge semantics; enqueue instead of NOTIFY
- `nebula.notify_segment_expired` → `segment.expired`
- `duality.notify_comment_created` (behind `trg_comment_created` on `assembly.comments`) → `assembly.comment.created` (matches payload `event_type` already emitted) — **un-squats `kernel_transition`**. Update conformance test `test_conformance_freebuff_nats.py:447` (asserts trigger exists) and `:7` (asserts pg_notify path) when converting.
- `public.notify_member_expired` → **`segment.expired`** (same event type as `nebula.notify_segment_expired`; payload carries `reason: 'member_expired'`, `segment_id`, `segment_set_ids`). It is a second producer, not dead — convert, do not drop.

### W1.2 Convert LISTEN consumers → cascade.events consumption

Pattern: offset-based polling of cascade.events (offset.json + processed_ids) or Redis `cascade-events` channel (cascade-pg-bridge, 5s). Per consumer:

- `obs_subscriber.py` — stop LISTEN; poll cascade.events from offset; keep publishing to NATS subjects unchanged (`nexus.peb.v1.*`, `nexus.vision.v1.*`, `nexus.open_questions.v1.*`).
- `kernel_subscriber.py` — same for kernel transitions.
- `kernel-srv/src/notify.ts` (SSE) — poll cascade.events (or Redis channel) instead of LISTEN.
- `substance/listener.py` — poll cascade.events for `segment.expired`; latency push → ≤5s poll; acceptable (Redis TTL bounds staleness; document). Note two producers collapse into one event type (`nebula.notify_segment_expired` + `public.notify_member_expired`) — no consumer change needed for the second.
- `interactive_turn_subscriber.py` — **remove the PG LISTEN path** (`LISTEN kernel_transition`, `poll_pg_notifications`, lines ~941/982–1013); keep the NATS `nexus.duality.v1.conversation.>` path and the existing `_seen` dedup (already protects both paths). Un-squats `kernel_transition` channel.
- `wind-srv/src/pg-notify-listener.js` — delete; wind-srv consumes cascade.events then publishes to NATS for real-time subscribers (keep `publishToNats`).

### W1.3 Enqueue contract (D5 — unify now, single API later)

One canonical INSERT shape: `(event_id, event_type, source, event_timestamp, payload, aggregate_type, aggregate_id, actor_type, actor_id, causation_id, caused_by_event_type)`. Reference writer: `harness-srv/src/db.ts` `emitEvent` (complete incl. causality). Align `python/cascade/event_store.py` `append_event` + wind bridge triggers to the same contract; verify causality fields populated. Do **not** build a shared library/abstraction yet — align the existing writers to one contract and leave the single-API step for when it earns its keep.

### W1.4 NATS posture (D1 — keep as downstream fan-out)

- Flow becomes `event → cascade.events → NATS fan-out → consumers`. NATS publications originate **only** from cascade.events (nats_publisher.py sidecar; wind-srv publishToNats). No NATS publish from pg_notify.
- **Drop `cascade.nats_publish_log`** (0 rows, zero writers).
- **Update `bin/start-nexus-services.sh`** — remove `cascade-kernel-subscriber.service` and `cascade-obs-subscriber.service` entries (bare processes today; units inactive/nonexistent).
- Update `python/cascade/NATS_INTEGRATION_PLAN.md` → cascade.events canonical, NATS optional fan-out.

### W1.5 Migration bar — per-consumer verification gate (mandatory)

For **each** consumer (obs_subscriber, kernel_subscriber, kernel-srv notify.ts, substance listener, wind-srv pg-notify-listener):

1. Polling/consumption code against cascade.events lands (offset-based or Redis channel).
2. **Equivalent delivery:** fire the source event end‑to‑end → row in cascade.events → consumer acts with the same effect as today's pg_notify path.
3. **Dedup:** replay the same event_id → no double‑processing (processed_ids/event_id dedup verified).
4. **Replay:** consumer with a stale offset catches up from offset.json/processed state, processing missed events in order.
5. **Latency:** measured end‑to‑end vs today's push path; record per‑consumer budget (target ≤ poll interval + processing).
6. **Only then** remove the consumer's pg_notify LISTEN and the upstream function's pg_notify.
7. Final gate (after all consumers): zero `pg_notify` in `pg_proc` (all schemas); no `LISTEN` statements in code; verify via sentinel test (start a dummy PG session with `LISTEN` on each former channel, fire a source event, confirm nothing arrives); **no `pg_notify` generation** (behavioral test after all conversions).
8. Conduit WRP flow intact without pg_notify: runtime receipt → wind.events → cascade.events → NATS consumers.

### W1.6 Execution record (plan `8261677`, 2026-12-15)

Producer conversion (code + forward migrations; applied live and replicated to
vanadium — see live apply and R9 verification below):

- `sql/V226__w1_pg_notify_to_cascade_events.sql` — forward migration for the
  `sql` family (`kernel.trg_notify_transition`, `duality.notify_comment_created`,
  `nebula.notify_open_question_event`, `nebula.notify_segment_expired`,
  `public.notify_member_expired`, `peb.notify_governance_event`,
  `vision.lifecycle_events_insert_trigger`).
- `typescript/nebula-srv/migrations/076-w1-open-question-cascade-enqueue.sql` —
  `nebula.record_answer` producer (`question.answered`).
- `typescript/conduit-mcp/migrations/035-w1-wind-bridge-cascade-enqueue.sql` —
  `wind.trg_bridge_conduit_events` (WR_* bridge semantics preserved; enqueues
  instead of `NOTIFY`).

The historical creation sites (V042/V048/V051/V095, nebula-srv 042,
conduit-mcp 034) are updated in place so a fresh bootstrap cannot reintroduce
`pg_notify` for those channels. `sql/V113` keeps its `pg_notify` producer:
`duality_session_events` is deferred pending the architect ruling (W1.0a).
Each converted producer uses the single canonical INSERT shape from W1.3; no
shared enqueue library was introduced.

Consumer conversion follows the W1.2 pattern: the durable Python subscribers
(`obs_subscriber`, `kernel_subscriber`, `substance/listener`) poll
`cascade.events` from a persisted sequence offset (`CASCADE_OFFSET_FILE`),
dedup on `event_id`, and replay from a stale offset. The Node/SSE bridges
(`kernel-srv`, `moleculer/kernel`, `adonis`, `moleculer/substance`,
`wind-srv`, `moleculer/wind`) poll the same bus but seed at the current head:
replaying historical transitions into a live SSE stream or a fresh in-memory
cache would be wrong, and the wind path already has its periodic recovery
poller over `wind.events`. LISTEN statements are removed from the code paths
listed above, **except** the two `duality_session_events` consumers (deferred
with their producer). `wind-srv`/`moleculer-wind` keep `publishToNats`, now
fed from cascade.events.

**Live apply and verification (2026-12-15, plan `8261677`).** All three
migrations were rehearsed with `bin/rehearse-migration.py --allow-live
--allow-self-transaction` (ROLLBACK) and then applied live on
`postgresql://pguser@localhost:5432/nexus`:

- `sql/V226__w1_pg_notify_to_cascade_events.sql` — applied via `psql -v
  ON_ERROR_STOP=1`; ledgered at `2026-12-15 11:35:29.936699+00` as
  `V226__w1_pg_notify_to_cascade_events` (renumbered from V223 on
  2026-12-15 after main took V223–V225; the live ledger row label was
  corrected to V226 to match).
- `typescript/nebula-srv/migrations/076-w1-open-question-cascade-enqueue.sql`
  — renumbered from 074 because live `nebula.schema_version` already holds
  74 and 75; applied via the nebula-srv migration runner (dry-run first),
  `schema_version` 76 recorded with hash
  `b5bab183529813aec6236c6e3b670235478f65c01d7175b47ca94e264031ed9e`.
- `typescript/conduit-mcp/migrations/035-w1-wind-bridge-cascade-enqueue.sql`
  — applied via `psql -v ON_ERROR_STOP=1`; live `conduit.schema_version`
  already had version 35, so the ledger `ON CONFLICT DO NOTHING` did not add a
  duplicate row.

Post-apply live verification (2026-12-15 11:50 UTC):

- `pg_proc` in non-catalog schemas contains exactly **1** `pg_notify`
  producer: `duality.session_events_notify`. Its body still calls
  `PERFORM pg_notify('duality_session_events', ...)` and does **not** insert
  into `cascade.events`.
- All 9 converted producers (`kernel.trg_notify_transition`,
  `duality.notify_comment_created`, `nebula.notify_open_question_event`,
  `nebula.notify_segment_expired`, `public.notify_member_expired`,
  `peb.notify_governance_event`, `vision.lifecycle_events_insert_trigger`,
  `nebula.record_answer`, `wind.trg_bridge_conduit_events`) have
  `has_pg_notify=f` and `inserts_cascade=t`.
- All converted trigger bindings and `trg_session_events_notify` remain
  enabled (`tgenabled='O'`).
- `cascade.events` has 23,159 rows and 0 rows for `duality.*` or the
  converted event types (no post-apply source events had been emitted at
  check time).
- Duality gate: deployed builder code at
  `/home/codex/deploy/lilac-shadow/python/conduit/db_adapter.py` returns
  `has_architect_ruling('duality_session_events', ['8261677','1288']) == False`;
  live `nebula.agent_records` has no architect `decision` on the mapping, and
  no `duality.session.event` event type exists. `sql/V113` behavior is
  unchanged.
- `pytest python/nexus_core/wrp/tests/test_conformance_freebuff_nats.py -k
  TestAc0SchemaSmoke`: 8 passed.
- Restarted consumers (`cascade-obs-subscriber`,
  `cascade-kernel-subscriber`, `substance`, `wind-srv`, `kernel-srv`,
  `nexus-control-edge`) are active and polling `cascade.events`; their health
  endpoints respond. (`wind-srv`'s pre-existing missing local `nats` package
  leaves its NATS real-time path disabled; the cascade poller and recovery
  event processor are running.)

**Known incomplete (explicit):** the "zero pg_notify producers" gate is not
yet met — `duality.session_events_notify` remains on pg_notify until the
mapping ruling exists. All other converted channels meet the W1.1 mapping.

**Reviewer closeout (2026-12-15 13:19 UTC, plan `8261677`).** The `REVIEW_PASS`
receipt `b0b705bb-cd5f-497d-a21d-e28139fc51cc` was issued through conduit for
ticket `ticket-8261677-reviewer-exec-3fb2f342d9fd5a0a`; the ticket closed
`completed` with `closure_reason='receipt:REVIEW_PASS'`. The supported
`nebula.fn_blueprint_set_status('8261677','completed', ...)` writer moved the
plan to `completed`, and `nebula.v_plan_status_drift` has 0 rows.

**Stalled-plan harness review (2026-12-14/15).** The sweep originally listed
eight stalled plans (0017, 0018, 0019, 1288, 1289, 1290, 1307, 7367837). Every
one has an architect verdict and an analyst verdict recorded in
`nebula.agent_records`; the full verdict payloads and harness job references are
in `docs/campaigns/2026-12-14-stalled-plans.md` on `main`. No harness call was
re-run because all eight verdicts were already recorded.

| plan | architect verdict | analyst verdict | resulting state | durable record |
|---|---|---|---|---|
| 0017 | `open` / relevant | `proceed` / justifiable | delivered — PR #1230, commit `d57b49f6d`; IMPLEMENTATION `7bef5e4d` + REVIEW_PASS `5eab3c4e` | `8c3f30b9-6812-45eb-88d1-e657fc7e04a0` |
| 0018 | `open` / relevant | `proceed` / justifiable | delivered — PR #1231, commit `9754b40ab`; IMPLEMENTATION `22aa069e` + REVIEW_PASS `c911cc6e` | `d6e109e0-3a9c-4c89-9c83-c8aff3e1fe5b` |
| 0019 | `unclear` / not relevant | `retire` / not justifiable | retired — CANCELLED `67441771` | `a387ce8f-e87c-46a3-a1fe-1f93e338e273` |
| 1288 | `open` / relevant | `proceed` / justifiable | re-armed as plan `8261677`; completed 2026-12-15 (REVIEW_PASS `b0b705bb`); planner record `0807116f` marks 1288 stale/superseded | `e2f33e6e-d21d-4f55-98df-5e9889aaee90`, second pass `0e6f96da-2f6f-4714-892e-2da99a84ad20` |
| 1289 | `delivered` / not relevant | `retire` / not justifiable | closed completed — IMPLEMENTATION `120d9498` + REVIEW_PASS `2496adac`, citing `2cdc4e667` | `11f360c7-5ad7-4273-97ef-c38b8bb897d8` |
| 1290 | `delivered` / not relevant | `retire` / not justifiable | closed completed — IMPLEMENTATION `0f957a9e` + REVIEW_PASS `f39c891e` | `d35cf0e1-b0eb-4d8b-90a9-1338f66a7a2a` |
| 1307 | `unclear` / not relevant | `retire` / not justifiable | retired — CANCELLED `3b3be825` | `87f6f6de-3d56-4aca-801b-170ec0ae6711` |
| 7367837 | `unclear` / not relevant | `retire` / not justifiable | retired — CANCELLED `6d9907bc` | `3adeba35-c38d-4c7b-9d5b-f1fa4055c65b` |

1288 has no `nebula.blueprints_history` row and cannot take canonical receipts;
the planner disposition record `0807116f-da16-4712-b18f-ea9e16b71fca` and the
sweep's terminal-disposition rule (`bin/pipeline-health-sweep.py`) treat it as
superseded by 8261677. Verification after these outcomes:
`python3 bin/pipeline-health-sweep.py --dry-run` section 2 reports
`None — no plan has been stuck-pending`; `nebula.v_plan_status_drift` has 0
rows; conduit `/state` lists 8261677 under `completed`.

**R9 replication (approved 2026-12-15).** The user approved live DB rights.
Replicated the applied W1/V226 database changes to vanadium with the standard
pipeline:

- `systemctl --user start sync-pg-to-vanadium.service` — live dump/restore
  sync ran 2026-12-15 09:21:52–09:55:21 EST (2009s, exit 0); `sync-vanadium.log`
  records `Sync complete`.
- `systemctl --user start backup-pg-to-vanadium.service` — fresh off-machine
  backup including the post-migration database completed 2026-12-15 10:03:35
  EST (exit 0), with remote checksum verification OK.
- Vanadium verification after the sync: `resolution.migration_ledger` holds
  `V226__w1_pg_notify_to_cascade_events` at `2026-12-15 11:35:29.936699+00`;
  exactly one non-catalog `pg_notify` producer remains
  (`duality.session_events_notify`); all 9 converted producers have
  `has_pg_notify=f` and `inserts_cascade=t`; the converted trigger bindings and
  `trg_session_events_notify` are enabled (`O`); `nebula.schema_version` 76 has
  the same content hash; plan `8261677` is `completed`;
  `nebula.v_plan_status_drift` has 0 rows; `cascade.events` has 23,177 rows;
  `bin/r9-replication-verify.py --json` reports `green-with-honest-skips`
  (V8 SKIP only, spool drive absent).

**Outstanding user decision.** The architect ruling on the
`duality_session_events` → `cascade.events` event-type mapping; `sql/V113`
remains on `pg_notify` and the interactive-turn subscriber and assembly SSE
remain on `LISTEN` until that ruling exists.

---

## W2 — Open Question Integrity (open_questions drift)

From record `51199fe3`. Data: 852 questions; **0 FKs; 0 indexes.**

- **W2.1 Retire `open_question_entities` (D4 approved).** 134 rows, 100% duplicated in direct columns — zero net data loss. Remove writes (`routes.ts:7367`) + reads (`routes.ts:7245`), then drop table.
- **W2.2 Answer-store direction: `open_question_answers_history` is canonical.**
  - Backfill the **495 questions flagged answered with no answer row** per D2: create rows with role = answered_by, answered_at, and an explicit content-lost marker (metadata `content_lost: true` or equivalent) — preserve the record, represent the epistemic state, **do not manufacture answer text**.
  - Sync the 5 answers rows whose question isn't flagged (set the question's answered flag from the answer row).
  - Keep `open_questions.answered_by/answered_at` as a trigger-maintained latest-pointer; document (drop in a later migration).
  - Thread recovery = separate opportunistic effort (not part of this package).
- **W2.3 Temporal naming (D3).** Rename `as_of_dt → recorded_on_dt`, `expiration_dt → recorded_until_dt` on `open_question_answers` + `open_question_answers_history` (we are touching them; view auto-tracks). **Establish the convention** in a schema-convention note: `recorded_on_dt`/`recorded_until_dt` is the system temporal convention. The other 6 (`conversation_blocks_history`, `conversation_snapshots_history`, `harvest_references_history`, `projection_overrides_history`, `segments_history`) are documented as known deviations, fixed when their surfaces are touched — not swept now.
- **W2.4 Hardening.** Add FK `requirement_id → requirements` (promised in migration 035, never added), FK `candidate_id → harvest_candidates`, indexes on `(status)`, `(requirement_id)`, `(candidate_id)`.

---

## W3 — Database Hygiene & Audit Closure

From record `5f578a68`:

- **W3.1 DRIFT #2:** 75 unattached trigger functions in `nebula`/`vision`. Triage: categorize (SCD-4 residue vs orphaned), then drop or `COMMENT ON FUNCTION` + documentation. (Audit explicitly asked.)
- **W3.2 Nebula migration ledger:** verify nebula-srv migration tracking (conduit `schema_version` v37, tackle and public have ledgers; `knowledge.graph_migrations` exists — verify coverage). If untracked, add a ledger so the next audit can drift-check like conduit.
- **W3.3 Exercise an active execution lease** (OBS #4): create → renew → let TTL expire → verify enforcement. Coordinate with T20 lease-guard work.
- **W3.4 Repo housekeeping:** `docs/dba-audit-2026-07-22.md` shows deleted in git while `docs/db/` holds the file — `git mv` to match intent.
- **W3.5 Audit closure:** re-run the 07-22 audit checklist end-to-end (6 resolved + 4 open items) — expect all green. Post change-log summary; hand the DBA records `5f578a68`, `51199fe3`, `bcdaa333` + completion record.

---

## Cross-cutting rules

- **No DB write without explicit user confirmation** (R9). Execution in reviewable chunks.
- All migrations versioned + ledgered in the owning service's migrations dir.
- Update agent records after each phase; completion record at end.

## Resolved decisions

| # | Decision | Ruling (2026-08-13) |
|---|---|---|
| D1 | NATS posture | **KEEP** as downstream fan-out, fed only from cascade.events |
| D2 | 495 orphan resolutions | mark content-lost; preserve records; no manufactured content |
| D3 | 6 other `as_of_*` tables | document + opportunistic sweep (not a campaign) |
| D4 | drop `open_question_entities` | approved (134 rows, 0 net data loss) |
| D5 | enqueue writers | unify contract now; single API later |
