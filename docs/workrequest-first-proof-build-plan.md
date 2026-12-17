# First WorkRequest proof — concrete build plan

**Status:** concrete build plan (planner), delivered on its own clean branch from current `origin/main` as a non-merged PR.
**Plan location:** `docs/workrequest-first-proof-build-plan.md` — the durable repo plan artifact and proof protocol.
**Source steering:** planner agent record `f9ddc873-dc56-41c5-9ef6-7e54761c8da9` — "Owner steering for role-targeted WorkRequest build (for Luna): separate requests, typed outcomes, job-bound claims".
**Related durable records (read-only):** planner proposal `c85fe1ea-0baa-4f88-a976-b7aa76b9eba4`; architect ruling `5c2f1432-9d17-4cd1-abc5-a7e293df7ac4`; concrete build-plan row `nebula.implementation_plans.plan_number = '8261679'` (draft, read-only); earlier completed plan row `'8261678'` (read-only).

This plan turns the steering into one executable first proof with exactly four
stages:

1. **Scheduled pickup:** one scheduled CLI lane picks up one role-targeted
   parity-check WorkRequest.
2. **Harness binding:** that claim binds to one harness job on the
   harness-srv service before the agent runs.
3. **Durable outcome:** the completing agent records one durable typed outcome
   linked to the request, claim, and harness job.
4. **Linked follow-up:** the outcome creates exactly one linked follow-up
   WorkRequest for a different role, with a causal edge back to the outcome.

Everything else stays outside this proof: the existing plan and ticket
pipeline is untouched, no plan/ticket projection is introduced or retired, and
no role sequence is embedded in one WorkRequest.

All files, tables, functions, units, CLIs, and tests for the four proof stages
exist on current `origin/main` (`8c7f7e7cf`) and were checked against the live
schema on 2026-12-17. The separate sandbox provisioning files are open in PR
#1269 and are not merged into `origin/main`; they are an optional host
prerequisite and this plan neither changes nor merges that PR. This plan pass
creates only this plan document on its own clean branch and PR; it changes no
runtime code, migration, database row, protected table, or plan/ticket-pipeline
file. Proof-run data setup used for verification is described only as commands,
not performed by this pass.

---

## 0. Current-tree artifact map

| Element | Existing artifact(s) |
|---|---|
| Scheduled CLI lane | `python/tackle/workrequest_lane.py`; `python/tackle/agent_scheduler_runner.py` (`run_workrequest_lane_tick`); `systemd-user/nexus-workrequest-lane.service`; `systemd-user/nexus-workrequest-lane.timer`; `systemd-user/nexus-agent-scheduler.service`; `systemd-user/nexus-agent-scheduler.timer`; `tackle.workrequest_lane` |
| Role-targeted parity check | `resolution.work_request`; `resolution.request_role_eligibility`; `resolution.request_kind_registry`; `resolution.work_request_edge`; `resolution.work_request_create` (`sql/V232__work_request_create_role_targeted.sql`); `bin/workrequest-create.py`; `sql/V219__work_request_request_kind_and_backlog_eligibility.sql` |
| Harness job binding | `sql/V228__workrequest_lane_claim_outcome.sql` (`resolution.work_request_claim`, `resolution.work_request_claim_next`, `resolution.work_request_claim_bind_job`); `typescript/harness-srv/src/app.ts` (`POST /run-direct`); `typescript/harness-srv/src/workrequest-claims.ts`; `typescript/harness-srv/src/job-registry.ts`; `typescript/harness-srv/src/child-env.ts`; `nebula.harness_jobs` |
| Durable outcome | `bin/workrequest-outcome.py`; `typescript/nebula-srv/src/routes.ts` (`POST /api/work-requests/:id/outcome`); `typescript/nebula-srv/src/workrequest-lane.ts`; `moleculer/nebula/src/routes.ts`; `moleculer/nebula/src/workrequest-lane.ts`; `resolution.work_request_outcome`; `resolution.work_request_outcome_type`; `sql/V228__workrequest_lane_claim_outcome.sql` |
| One linked follow-up | `sql/V229__workrequest_outcome_atomic_followup.sql`; `sql/V230__workrequest_no_self_followup.sql`; `sql/V231__workrequest_followup_prompt_context.sql`; `resolution.work_request_outcome_record_with_followup`; `resolution.work_request_followup_create`; `resolution.work_request_evidence_urls`; `bin/workrequest-followup.py`; `resolution.work_request_edge`; `resolution.work_request` |
| Retry and dead-letter recovery | `sql/V233__workrequest_dead_letter.sql`; `sql/V234__workrequest_requeue_support.sql`; `resolution.work_request_claim_release`; `resolution.work_request_dead_letter`; `resolution.work_request_requeue`; `bin/workrequest-dead-letter.py`; `tackle.workrequest_lane.max_attempts`; `resolution.work_request.retry_attempt_base` |
| Sandboxed harness execution (host prerequisite; open PR #1269, not merged here) | `systemd-user/harness-srv.service.d/10-sandboxed-opencode.conf`; `bin/harness-sandbox-opencode`; `config/harness-sandbox/requirements.txt` (when PR #1269 lands; the first proof's required stages do not modify these files) |
| Tests and guards | `bin/tests/test_v228_workrequest_lane_schema.py`; `bin/tests/test_v229_workrequest_atomic_outcome.py`; `bin/tests/test_v232_workrequest_create.py`; `bin/tests/test_v233_workrequest_dead_letter.py`; `bin/tests/test_v234_workrequest_requeue.py`; `python/tackle/tests/test_workrequest_lane.py`; `python/tackle/tests/test_execution_read_payload_parity.py`; `typescript/harness-srv/src/__tests__/run-direct-workrequest-claim.test.ts`; `typescript/harness-srv/src/__tests__/run-direct-claim-route.test.ts`; `typescript/nebula-srv/src/__tests__/workrequest-lane.test.ts` |

### Files and symbols that change by stage

The implementation change set is already present on `origin/main` through PRs
#1245, #1247, #1250, #1253, #1254 and #1264. This is the exact file-level
change map for reproducing the first proof on a branch before those changes,
grouped by proof stage:

| Stage | Repo files | Symbols and schema changes |
|---|---|---|
| 1 — scheduled pickup and role targeting | `python/tackle/workrequest_lane.py`; `python/tackle/agent_scheduler_runner.py`; `systemd-user/nexus-workrequest-lane.service`; `systemd-user/nexus-workrequest-lane.timer`; `sql/V219__work_request_request_kind_and_backlog_eligibility.sql`; `sql/V228__workrequest_lane_claim_outcome.sql`; `sql/V232__work_request_create_role_targeted.sql`; `sql/V233__workrequest_dead_letter.sql`; `sql/V234__workrequest_requeue_support.sql`; `bin/workrequest-create.py`; `bin/workrequest-dead-letter.py` | `workrequest_lane.connect`, `load_enabled_lanes`, `claim_next`, `recover_claims`, `release_claim`, `dispatch_claim`, `build_prompt`, `post_harness_run`, `tick`; `agent_scheduler_runner.run_workrequest_lane_tick`; `resolution.work_request_claim_next`, `work_request_claim_release`, `work_request_create`, `work_request_requeue`; `tackle.workrequest_lane` row `role='devops'` with `max_attempts`; `resolution.work_request_dead_letter` and `resolution.work_request.retry_attempt_base` |
| 2 — harness-job binding | `typescript/harness-srv/src/app.ts`; `typescript/harness-srv/src/workrequest-claims.ts`; `typescript/harness-srv/src/job-registry.ts`; `typescript/harness-srv/src/child-env.ts`; `sql/V228__workrequest_lane_claim_outcome.sql` | `POST /run-direct` optional `work_request_claim_id` branch; `bindWorkRequestClaim`; `buildChildEnv`; `resolution.work_request_claim_bind_job`; `resolution.work_request_claim` identity/state/`harness_job_id`/`bound_at`/`lease_expires_at`; `uq_work_request_claim_active_request`; `uq_work_request_claim_job`; `nebula.harness_jobs` row keyed by `job_id` |
| 3 — durable outcome | `bin/workrequest-outcome.py`; `typescript/nebula-srv/src/routes.ts`; `typescript/nebula-srv/src/workrequest-lane.ts`; `moleculer/nebula/src/routes.ts`; `moleculer/nebula/src/workrequest-lane.ts`; `sql/V228__workrequest_lane_claim_outcome.sql`; `sql/V229__workrequest_outcome_atomic_followup.sql` | `POST /api/work-requests/:id/outcome`; `recordWorkRequestOutcome`; `resolution.work_request_outcome`; `resolution.work_request_outcome_type`; `resolution.work_request_outcome_record_with_followup`; `UNIQUE (claim_id)` |
| 4 — one linked follow-up | `sql/V229__workrequest_outcome_atomic_followup.sql`; `sql/V230__workrequest_no_self_followup.sql`; `sql/V231__workrequest_followup_prompt_context.sql`; `bin/workrequest-followup.py`; `python/tackle/workrequest_lane.py` | `resolution.work_request_followup_create`; `resolution.work_request_evidence_urls`; same-role guard in `work_request_outcome_record_with_followup`; `resolution.work_request_edge` unique partial index `uq_work_request_edge_caused_outcome`; follow-up context fields rendered by `build_prompt` |

### Schema prerequisites (existing migrations)

Apply these files in order on a fresh database with
`psql -v ON_ERROR_STOP=1 -f <file>`:

1. `sql/V219__work_request_request_kind_and_backlog_eligibility.sql` — creates
   `resolution.request_kind_registry` (`build`, `attestation`, `decision`) and
   `resolution.request_role_eligibility`; V228 and V231 depend on both.
2. `sql/V228__workrequest_lane_claim_outcome.sql` — creates
   `resolution.work_request_claim`,
   `resolution.work_request_outcome_type` (`completed`, `blocked`, `failed`),
   `resolution.work_request_outcome`, `tackle.workrequest_lane`, the partial
   unique index `uq_work_request_edge_caused_outcome` on
   `resolution.work_request_edge`, and the base SQL functions
   `work_request_claim_next`, `work_request_claim_bind_job`,
   `work_request_outcome_record`, `work_request_claim_release`, and
   `work_request_followup_create`.
3. `sql/V229__workrequest_outcome_atomic_followup.sql` — adds
   `resolution.work_request_outcome_record_with_followup`.
4. `sql/V230__workrequest_no_self_followup.sql` — replaces that function with
   the self-role loop guard.
5. `sql/V231__workrequest_followup_prompt_context.sql` — adds
   `resolution.work_request_evidence_urls(jsonb)` and replaces
   `resolution.work_request_followup_create` with the prompt-context version.
6. `sql/V232__work_request_create_role_targeted.sql` — adds
   `resolution.work_request_create(...)` for one-call role-targeted request
   seeding.
7. `sql/V233__workrequest_dead_letter.sql` — adds
   `tackle.workrequest_lane.max_attempts` (default 3) and
   `resolution.work_request_dead_letter`; replaces `claim_next` and
   `claim_release` with retry-limit/dead-letter behavior.
8. `sql/V234__workrequest_requeue_support.sql` — adds
   `resolution.work_request.retry_attempt_base`,
   `resolution.work_request_dead_letter.requeued_at/requeued_by`, and
   `resolution.work_request_requeue(uuid, text)`; replaces `claim_next` and
   `claim_release` with baseline-aware retry counting and requeue support.

Verify the live definitions before a run:

```bash
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
select proname, pg_get_function_identity_arguments(oid)
  from pg_proc
 where pronamespace = 'resolution'::regnamespace
   and proname in (
     'work_request_create',
     'work_request_claim_next', 'work_request_claim_bind_job',
     'work_request_outcome_record',
     'work_request_outcome_record_with_followup',
     'work_request_claim_release', 'work_request_requeue',
     'work_request_followup_create', 'work_request_evidence_urls')
 order by proname, 2;"
```

The live schema has all nine functions, the three outcome types, the three
request kinds, and the dead-letter/requeue columns.

---

## 1. Stage 1 — one scheduled CLI lane picks up a role-targeted parity check

### Integration points

- **Schedule units:**
  - `systemd-user/nexus-workrequest-lane.timer` — `OnCalendar=*:0/1`,
    `OnBootSec=30s`, `OnUnitActiveSec=1min`, `Persistent=true`,
    `AccuracySec=5s`, `WantedBy=timers.target`.
  - `systemd-user/nexus-workrequest-lane.service` — `Type=oneshot`,
    `WorkingDirectory=/home/codex/dev/nexus/python`,
    `Environment=PYTHONPATH=/home/codex/dev/nexus/python`,
    `Environment=CONDUIT_PG_DSN=postgresql://pguser:pgpass@localhost:5432/nexus`,
    `Environment=HARNESS_SRV_URL=http://localhost:3420`,
    `ExecStart=/home/codex/opt/anaconda3/bin/python3 -m tackle.workrequest_lane tick`,
    output appended to `/tmp/workrequest-lane.log`.
  - The existing scheduler also drives the same single implementation:
    `python/tackle/agent_scheduler_runner.py` calls
    `run_workrequest_lane_tick(conn, shadow=...)` from `main()`, which calls
    `workrequest_lane.tick(conn)` only in live mode (`shadow=False`). Its unit
    is `systemd-user/nexus-agent-scheduler.service` with
    `systemd-user/nexus-agent-scheduler.timer` (same 1-minute cadence).
    There is no second lane implementation. Both triggers are safe under the
    same SQL claim authority. Check both timers with
    `systemctl --user list-timers | grep -E 'workrequest|agent-scheduler'`.
- **Lane module:** `python/tackle/workrequest_lane.py`
  - CLI: `python3 -m tackle.workrequest_lane tick` (`main`).
  - Functions: `connect`, `load_enabled_lanes`, `claim_next`,
    `recover_claims`, `release_claim`, `dispatch_claim`, `build_prompt`,
    `post_harness_run`, `tick`.
  - Defaults: `DEFAULT_PROJECT_DIR=/home/codex/dev/nexus`,
    `DEFAULT_TIMEOUT_MS=600000`, `DEFAULT_LEASE_SECONDS=900`,
    `DEFAULT_HARNESS_URL=http://localhost:3420` (or `HARNESS_SRV_URL`).
  - `tick` order: `recover_claims(conn)` → `load_enabled_lanes(conn)` →
    for each enabled lane, one `claim_next(conn, role, lease_seconds)` →
    `dispatch_claim(conn, lane, claim, ...)`.
- **Lane configuration table:** `tackle.workrequest_lane`
  - Columns: `id bigint generated always as identity primary key`,
    `role text not null unique`, `enabled boolean not null default false`,
    `project_dir text not null default '/home/codex/dev/nexus'`,
    `timeout_ms integer not null default 600000`,
    `lease_seconds integer not null default 900`,
    `max_attempts integer not null default 3`,
    `created_at`, `updated_at` (timestamptz).
  - Checks: `lease_seconds * 1000 > timeout_ms`, `max_attempts > 0`.
  - Live rows at plan inspection: id 1 `devops` (enabled true), id 2 `builder`
    (false), id 3 `reviewer` (true), id 5 `architect` (true), id 6 `engineer`
    (true); all have `project_dir=/home/codex/dev/nexus`, `timeout_ms=600000`,
    `lease_seconds=900`, `max_attempts=3`.
  - For the proof, enable the existing `devops` row (id 1) and keep other lanes
    out of the observation window if the follow-up must stay `APPROVED`
    instead of being claimed by its role lane:
    `psql ... -c "update tackle.workrequest_lane set enabled = true, max_attempts = 3, updated_at = now() where role = 'devops';"`
    and temporarily disable/restore the other enabled role rows around the
    proof. No new row or schema change is needed.
- **Claim authority:** `resolution.work_request_claim_next(p_role, p_lease_seconds)`
  (live V234 definition) selects the oldest request satisfying all of:
  `business_status IN ('DRAFT','APPROVED')`, `consumed_at IS NULL`, a matching
  `resolution.request_role_eligibility(request_id, p_role)` row, no ACTIVE
  claim on the request, no non-requeued `resolution.work_request_dead_letter`
  row, and no open `blocked_by` edge whose blocker is not `COMPLETED` or
  `CANCELLED`. It selects with `FOR UPDATE OF wr SKIP LOCKED`, inserts an
  ACTIVE claim with `prior_business_status` and
  `lease_expires_at = now() + make_interval(secs => p_lease_seconds)`, sets the
  request to `DISPATCHED`, and returns `claim_id`, `request_id`, `role`,
  `title`, `description`, `context`, `constraints`, `request_kind`,
  `prior_business_status`, `lease_expires_at`.
- **Source WorkRequest data shape:** one `resolution.work_request` row plus one
  `resolution.request_role_eligibility` row.
  - `business_status = 'APPROVED'` (allowed values:
    `DRAFT`, `APPROVED`, `DISPATCHED`, `COMPLETED`, `CANCELLED`),
    `consumed_at IS NULL`, `request_kind = 'attestation'`,
    `created_by = 'planner'`, `constraints = '{}'::jsonb`,
    `retry_attempt_base = 0`.
  - `context` JSONB target shape:
    ```json
    {
      "objective": "Compare the local WorkRequest execution-read payload returned by the list endpoint with the detail endpoint for request 468aa85c-8b75-44ea-885f-2d5ca9dfdcf2. Normalize field names and compare id, title, description, and business status. Report matched, mismatched, and unreadable counts.",
      "acceptance_criteria": [
        "Fetch both local URLs with HTTP GET and record their status codes.",
        "Compare the named request fields id, title, description and business status after normalizing camelCase (list) and snake_case (detail); report matched, mismatched and unreadable counts.",
        "Record one typed outcome with bin/workrequest-outcome.py before finishing. Use --outcome-type completed when both endpoints were readable and the comparison ran; use --suggested-role builder and put both URLs and the counts in --evidence-json."
      ],
      "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
      "detail_url": "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
      "target_work_request_id": "468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
      "compared_fields": ["id", "title", "description", "business_status"]
    }
    ```
  - Eligibility row: `resolution.request_role_eligibility(request_id,
    role='devops')`; primary key `(request_id, role)`.
  - Create it with the repo helper (planned/operator action, not part of this
    plan-only pass):
    ```bash
    cd /home/codex/dev/nexus && /usr/bin/python3 bin/workrequest-create.py \
      --role devops \
      --request-kind attestation \
      --created-by planner \
      --title 'Parity check: local WorkRequest execution-read payloads (list vs detail)' \
      --description 'Read-only parity check of the local WorkRequest execution-read list and detail payloads; compare id, title, description, business_status after camelCase/snake_case normalization; report matched, mismatched, unreadable counts. Do not change code or data except recording the typed outcome.' \
      --context-json '{"objective":"Compare the local WorkRequest execution-read payload returned by the list endpoint with the detail endpoint for request 468aa85c-8b75-44ea-885f-2d5ca9dfdcf2. Normalize field names and compare id, title, description, and business status. Report matched, mismatched, and unreadable counts.","list_url":"http://localhost:3101/api/work-requests?limit=100&offset=0","detail_url":"http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2","target_work_request_id":"468aa85c-8b75-44ea-885f-2d5ca9dfdcf2","compared_fields":["id","title","description","business_status"]}' \
      --acceptance-criteria-json '["Fetch both local URLs with HTTP GET and record their status codes.","Compare the named request fields id, title, description and business status after normalizing camelCase (list) and snake_case (detail); report matched, mismatched and unreadable counts.","Record one typed outcome with bin/workrequest-outcome.py before finishing. Use --outcome-type completed when both endpoints were readable and the comparison ran; use --suggested-role builder and put both URLs and the counts in --evidence-json."]'
    ```
    The helper calls `resolution.work_request_create(...)`, which validates the
    role in `tackle.roles`, the kind in `resolution.request_kind_registry`,
    JSON object/array shapes, and the actor; it inserts the `APPROVED` request
    and eligibility row in one transaction and returns the new request UUID.
    The two parity endpoints are `typescript/nebula-srv/src/routes.ts` routes
    mounted under `/api` (`GET /api/work-requests` returns camelCase list items
    with `businessStatus`; `GET /api/work-requests/:id` returns one snake_case
    row with `business_status`).

### Failure and recovery

- `recover_claims(conn, now=None)` runs at the start of every tick. It releases
  ACTIVE claims whose `lease_expires_at <= now()` as `lease_expired`
  (`EXPIRED`), and ACTIVE claims whose bound `nebula.harness_jobs` row is
  terminal: `failed` → `job_failed`, `timed_out` → `job_timed_out`,
  `cancelled` → `job_cancelled`, `completed` without an outcome → `no_outcome`.
  It calls `resolution.work_request_claim_release(claim_id, reason)`.
- `dispatch_claim` calls
  `resolution.work_request_claim_release(claim_id, 'launch_failed')` when the
  harness POST raises, returns a status other than 200/202, or returns no
  `job_id`.
- `resolution.work_request_claim_release` accepts only `launch_failed`,
  `job_failed`, `job_timed_out`, `job_cancelled`, `no_outcome`, and
  `lease_expired`. It marks the claim `RELEASED` (or `EXPIRED` for
  `lease_expired`), records `released_at` and `release_reason`, then counts
  claims for the request minus `resolution.work_request.retry_attempt_base`.
  If the count is below `tackle.workrequest_lane.max_attempts` (default 3), it
  restores the request to `prior_business_status` only when the request is
  still `DISPATCHED` and `consumed_at IS NULL`. At or above the limit, it
  upserts one `resolution.work_request_dead_letter` row and sets the request
  `business_status = 'CANCELLED'` while `consumed_at IS NULL`.
- `work_request_claim_next` skips any request with a non-requeued dead-letter
  row. An operator can inspect and requeue with
  `bin/workrequest-dead-letter.py list` and
  `bin/workrequest-dead-letter.py requeue --request-id <uuid> --requeued-by <actor>`,
  which calls `resolution.work_request_requeue(request_id, requeued_by)`. That
  function requires an active dead-letter row and an open request, sets
  `retry_attempt_base = current claim count`, restores `APPROVED`, and stamps
  `requeued_at`/`requeued_by`; the next dead-letter event clears those fields
  and starts a fresh audit row update. Requeue errors are
  `invalid_requeued_by`, `not_dead_lettered`, `request_not_open`.
- A per-lane `claim_next` or lane error increments `summary["errors"]` and logs
  a warning without aborting other lanes; the tick returns exit code 1 when
  `summary["errors"]` is non-zero. `agent_scheduler_runner.run_workrequest_lane_tick`
  catches lane faults so the existing scheduler checks keep running.
- `bin/workrequest-create.py` fails cleanly on missing `psycopg2`, bad JSON
  flags, or rejected SQL with typed `work_request_create` errors:
  `invalid_title`, `role_unknown`, `request_kind_unknown`, `invalid_context`,
  `invalid_constraints`, `invalid_acceptance_criteria`, `invalid_created_by`.

### Idempotency and exactly-once

- `tackle.workrequest_lane.role` is unique, and `LOAD_LANES_SQL` returns only
  `enabled = true` rows ordered by `id`; `tick` claims at most one request per
  enabled lane per run.
- `uq_work_request_claim_active_request` on
  `resolution.work_request_claim (request_id) WHERE state = 'ACTIVE'` allows at
  most one ACTIVE claim per request. `work_request_claim_next` also uses
  `FOR UPDATE OF wr SKIP LOCKED`, so two concurrent timer ticks cannot claim
  the same request; the loser returns no row.
- Role targeting is fixed by `resolution.request_role_eligibility`; a role
  cannot claim a request without its eligibility row. A non-requeued
  dead-letter row blocks re-claim; `blocked_by` edges with active blockers also
  block the claim.
- `resolution.work_request_create` inserts the request and eligibility row
  atomically. It does not deduplicate by title, so the operator creates the
  source request once and records the returned UUID; duplicate lane runs do not
  duplicate the request, because the request is consumed by claim/outcome
  settlement and only one ACTIVE claim can exist.
- Repeating a tick after a request is claimed does nothing for that request
  while the claim is ACTIVE; after release with attempts remaining, the next
  tick may claim it again under the same request row. After the retry limit,
  the request is `CANCELLED` and dead-lettered.

### End-to-end verification

Before and during the proof run:

```bash
# Timer/service and lane configuration
systemctl --user list-timers | grep -E 'workrequest|agent-scheduler'
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
  select id, role, enabled, max_attempts, project_dir, timeout_ms, lease_seconds
    from tackle.workrequest_lane order by id;"

# Manual tick using the same command as the service (or wait for the timer)
cd /home/codex/dev/nexus/python && \
PYTHONPATH=/home/codex/dev/nexus/python \
CONDUIT_PG_DSN=postgresql://pguser:pgpass@localhost:5432/nexus \
HARNESS_SRV_URL=http://localhost:3420 \
/home/codex/opt/anaconda3/bin/python3 -m tackle.workrequest_lane tick

# Source request, eligibility, and claim
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
  select wr.id, wr.business_status, wr.consumed_at, wr.request_kind,
         e.role as eligible_role
    from resolution.work_request wr
    left join resolution.request_role_eligibility e on e.request_id = wr.id
   where wr.id = '<source-id>';
  select id, request_id, role, state, prior_business_status,
         harness_job_id, claimed_at, bound_at, lease_expires_at,
         released_at, release_reason
    from resolution.work_request_claim
   where request_id = '<source-id>';"
```

Regression tests for this stage:

```bash
cd /home/codex/dev/nexus
/usr/bin/python3 -m pytest \
  bin/tests/test_v228_workrequest_lane_schema.py \
  bin/tests/test_v232_workrequest_create.py \
  bin/tests/test_v233_workrequest_dead_letter.py \
  bin/tests/test_v234_workrequest_requeue.py \
  python/tackle/tests/test_workrequest_lane.py \
  python/tackle/tests/test_execution_read_payload_parity.py -q
```

Observable proof: one tick logs `claimed WorkRequest <id> for role=devops` and
`dispatched ...`; the source request moves `APPROVED` → `DISPATCHED`; one ACTIVE
claim row exists for role `devops`; repeating the tick while active claims
nothing.

**Attesting job:** the scheduled lane tick job (`nexus-workrequest-lane.service`
triggered by `nexus-workrequest-lane.timer`, and the scheduler tick through
`agent_scheduler_runner.run_workrequest_lane_tick`) attests pickup through its
log lines and the ACTIVE claim row. The SQL and module regression tests above
attest the authority. The reference proof tick at `2026-12-17 03:28:03 UTC`
claimed source request `6a100204-6304-4423-a98f-56bffc0e7f48` as claim
`4bf2ad90-4028-4119-8646-41350d103e49` for role `devops`.

---

## 2. Stage 2 — bind the check to one harness job on harness-srv

### Integration points

- **Lane dispatch:** `dispatch_claim` in `python/tackle/workrequest_lane.py`
  POSTs to `${HARNESS_SRV_URL}/run-direct` (default
  `http://localhost:3420/run-direct`) with this exact payload:
  ```json
  {
    "role": "<lane role, e.g. devops>",
    "prompt": "<build_prompt(role, claim) output>",
    "work_dir": "/home/codex/dev/nexus",
    "timeout_ms": 600000,
    "channel": "workrequest",
    "async": true,
    "work_request_claim_id": "<claim id uuid>"
  }
  ```
  `post_harness_run` uses a 15-second HTTP timeout. `async: true` returns HTTP
  202 with `{job_id, state: "accepted", role, model, harness_id, plan, events}`.
- **Harness route:** `POST /run-direct` in
  `typescript/harness-srv/src/app.ts` (port controlled by `HARNESS_PORT`,
  default 3420; default `work_dir` `/home/codex/dev`). When
  `work_request_claim_id` is present, the route calls `bindWorkRequestClaim`
  from `typescript/harness-srv/src/workrequest-claims.ts` before writing the
  prompt file, registering the job, or spawning the child. That calls the SQL
  authority `SELECT resolution.work_request_claim_bind_job($1::uuid, $2, $3)`.
- **Claim binding SQL:** `resolution.work_request_claim_bind_job` (V228)
  checks the claim exists, is ACTIVE, is not expired, the role matches the
  claim and has an eligibility row, the claim has no `harness_job_id`, and the
  job id is not already bound; then sets `harness_job_id` and
  `bound_at = now()`. Conflict codes: `claim_not_found`,
  `invalid_job_id`, `claim_not_active`, `claim_expired`, `role_mismatch`,
  `role_not_eligible`, `claim_already_bound`, `job_already_bound`; the HTTP
  module maps these to HTTP 409 and launches nothing.
- **Durable job row:** `nebula.harness_jobs` (written by
  `typescript/harness-srv/src/job-registry.ts`, `UPSERT_JOB_SQL` /
  `FINISH_JOB_SQL`) has columns `job_id text primary key`, `role`, `model`,
  `model_used`, `harness_id`, `state`, `exit_code`, `duration_ms`,
  `prompt_file`, `started_at`, `finished_at`, `updated_at`. States are
  `accepted`, `running`, `completed`, `failed`, `timed_out`, `cancelled`.
- **Prompt file on disk:** `/home/codex/dev/.harness/prompts/<job_id>.md`
  (`WORK_DIR` defaults to `/home/codex/dev`; `PROMPT_DIR` is
  `resolve(WORK_DIR, ".harness", "prompts")` in `app.ts`). The prompt is
  rendered by `build_prompt(role, claim)` and includes request id, claim id,
  title, objective, request kind, source outcome fields/live URLs for follow-up
  requests, constraints, acceptance criteria, description, and rules including
  the exact `python3 bin/workrequest-outcome.py --request-id ... --claim-id ...`
  command and the instruction to use `--suggested-role <other-role>` only for a
  different role.
- **Child environment:** `typescript/harness-srv/src/child-env.ts`
  `buildChildEnv` exports `HARNESS_ROLE=<role>` and
  `HARNESS_JOB_ID=<job_id>` (plus resolved `NEXUS_AGENT_MODEL`); these are the
  defaults for `bin/workrequest-outcome.py --role` and `--job-id`.
- **Sandbox execution path (host prerequisite; open PR #1269, leave unchanged):**
  The lane tick runs on the host as a systemd oneshot with
  `/home/codex/opt/anaconda3/bin/python3`; `harness-srv` spawns the harness job
  with its configured `OPENCODE_BIN`. On this host the local user drop-in
  currently points `OPENCODE_BIN` at `bin/harness-sandbox-opencode`; the
  repo-owned launcher, `config/harness-sandbox/requirements.txt`, and
  `systemd-user/harness-srv.service.d/10-sandboxed-opencode.conf` are in open
  PR #1269 and are not merged into current `origin/main`. This plan does not
  change or merge PR #1269. The first proof requires only that the spawned job
  inherits `HARNESS_ROLE` and `HARNESS_JOB_ID` from `child-env.ts` and can
  reach `http://localhost:3101` for the parity GETs and outcome POST. The
  devops parity check uses Python's standard library (`urllib.request` and
  `json`), and `bin/workrequest-outcome.py` is standard-library only. If PR
  #1269 is merged before execution, the committed launcher supplies `pytest`,
  `PyYAML` and `psycopg2` inside the sandbox; verify that boundary with
  section 5.
- **Timeout/lease:** `tackle.workrequest_lane.timeout_ms = 600000` and
  `lease_seconds = 900` (check `lease_seconds * 1000 > timeout_ms`); lane
  defaults are `DEFAULT_TIMEOUT_MS=600000` and `DEFAULT_LEASE_SECONDS=900`;
  `/run-direct` defaults `timeout_ms` to `600000`.

### Failure and recovery

- A binding rejection (409) returns before prompt-file write, job registration,
  and child spawn; the lane sees HTTP 409/no `job_id` and releases the claim as
  `launch_failed`.
- If harness-srv is unreachable, returns another status, or returns no
  `job_id`, `dispatch_claim` releases the claim with `launch_failed`; the next
  tick can reclaim the request while attempts remain.
- If harness-srv crashes after binding but before writing the job row, no
  terminal job row exists; the claim lease expires and `recover_claims`
  releases it as `lease_expired`. If the job runs and ends in `failed`,
  `timed_out`, `cancelled`, or `completed` without an outcome, the next tick
  releases it with the mapped reason. After `max_attempts` releases, the
  request is dead-lettered and `CANCELLED`; recovery is
  `bin/workrequest-dead-letter.py requeue` → `resolution.work_request_requeue`.
- A stale job cannot settle the request after its claim is released or
  replaced: `work_request_outcome_record` requires the claim to be ACTIVE,
  unexpired, matched to the request id and `harness_job_id`, with the matching
  role and eligibility; otherwise it raises `claim_not_found`,
  `request_mismatch`, `claim_not_active`, `claim_expired`, `job_mismatch`,
  `role_mismatch`, or `role_not_eligible`. The outcome is refused.
- When the sandbox launcher from PR #1269 is active, it fails closed
  (`set -euo pipefail`) if provisioning or bubblewrap fails, so no harness
  child runs without the provisioned site. Its host prerequisite is
  `/usr/bin/python3 -m pip` (plus `flock` and `readlink`); on this host `pip`
  comes from `/home/codex/.local/lib/python3.13/site-packages/pip`. See section
  5.

### Idempotency and exactly-once

- `uq_work_request_claim_active_request` gives one ACTIVE claim per request.
  `resolution.work_request_claim_bind_job` locks the claim `FOR UPDATE`,
  rejects an already-bound claim (`claim_already_bound`), and
  `uq_work_request_claim_job` on
  `resolution.work_request_claim (harness_job_id) WHERE harness_job_id IS NOT NULL`
  guarantees one harness job binds to at most one claim. A retried lane POST
  for the same claim therefore cannot create a second job binding; a second
  claim for the same request cannot exist while the first is active.
- `nebula.harness_jobs.job_id` is the primary key; the job row written by
  `UPSERT_JOB_SQL` is keyed by the job UUID returned to the lane, so a repeated
  registration updates the same job row. The prompt file path is keyed by job
  id (`<job_id>.md`).
- The claim stores the bound `harness_job_id`; the outcome write checks that
  exact job id, so one claim settles only the job that holds the binding.
- Concurrent lane ticks (dedicated timer and scheduler loop) are safe: SQL
  `SKIP LOCKED` plus the active-claim unique index allow only one claim, and
  the claim binder's lock + unique index allow only one binding.

### End-to-end verification

```bash
# Running default harness-srv configuration
PID=$(systemctl --user show harness-srv.service -p MainPID --value)
tr '\0' '\n' < /proc/$PID/environ | grep -E 'OPENCODE_BIN|HARNESS_STALL_GUARD_MS|HARNESS_PORT'
curl -s --max-time 3 http://localhost:3420/health

# Job and claim binding
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
  select job_id, role, model, state, prompt_file, started_at, finished_at
    from nebula.harness_jobs
   where job_id = '<harness-job-id>';
  select id, request_id, role, state, harness_job_id, bound_at,
         lease_expires_at, release_reason
    from resolution.work_request_claim
   where request_id = '<source-id>';"

# Job status/output through the service API
curl -s http://localhost:3420/jobs/<harness-job-id>
```

Expected proof evidence: the claim row has `harness_job_id` equal to the
`nebula.harness_jobs.job_id`, `bound_at` is set, the request is `DISPATCHED`
until outcome settlement, and the job prompt file exists at
`/home/codex/dev/.harness/prompts/<job_id>.md`.

**Attesting job:** the bound harness job itself attests this stage. Its
`nebula.harness_jobs` row must have `state = 'completed'`, `exit_code = 0`, and
`job_id` equal to the `harness_job_id` stored on the claim. The reference proof
job is `250079ef-4268-4831-b8d5-2c1bf2b8ea48` (role `devops`, completed, exit
0).

Regression tests for this stage:

```bash
cd /home/codex/dev/nexus/typescript/harness-srv && \
  npx vitest run src/__tests__/run-direct-workrequest-claim.test.ts \
    src/__tests__/run-direct-claim-route.test.ts
```

---

## 3. Stage 3 — record a durable outcome of the job

### Integration points

- **Agent-facing CLI:** `bin/workrequest-outcome.py` (standard library only;
  Python 3). Required flags: `--request-id`, `--claim-id`, `--outcome-type`
  (`completed|blocked|failed` from
  `resolution.work_request_outcome_type`), `--summary`, optional
  `--evidence-json` (must be a JSON object; default `{}`), optional
  `--suggested-role`, optional `--job-id` (defaults `HARNESS_JOB_ID`), optional
  `--role` (defaults `HARNESS_ROLE`), optional `--nebula-url` (defaults
  `NEBULA_URL` or `http://localhost:3101`), optional `--timeout` (default 15s).
  It POSTs to `/api/work-requests/<request-id>/outcome`; non-2xx prints an
  `outcome rejected (HTTP ...)` error and exits 1, success prints the JSON
  response and exits 0.
- **HTTP routes:**
  - `typescript/nebula-srv/src/routes.ts` —
    `POST /api/work-requests/:id/outcome` maps `claim_id`, `harness_job_id`
    (or `job_id`), `role`, `outcome_type`, `summary`, `evidence`,
    `suggested_role` into `recordWorkRequestOutcome`.
  - `moleculer/nebula/src/routes.ts` has the same narrow route and
    `moleculer/nebula/src/workrequest-lane.ts` the same SQL wrapper.
  - `typescript/nebula-srv/src/workrequest-lane.ts` validates request UUID,
    claim UUID, required summary, and evidence shape, then executes
    `OUTCOME_SQL`:
    ```sql
    SELECT outcome_id, followup_id
      FROM resolution.work_request_outcome_record_with_followup(
        $1::uuid, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8
      );
    ```
    Successful response is HTTP 201 `{ "outcome_id": "<uuid>" }` plus
    `"followup_id": "<uuid>"` when one was created (omitted when null).
- **Durable outcome table:** `resolution.work_request_outcome`
  ```sql
  id              uuid primary key default gen_random_uuid(),
  request_id      uuid not null references resolution.work_request(id),
  claim_id        uuid not null references resolution.work_request_claim(id),
  harness_job_id  text not null,
  role            text not null,
  outcome_type    text not null references resolution.work_request_outcome_type,
  summary         text not null,
  evidence        jsonb not null default '{}'::jsonb,
  suggested_role  text null,
  created_at      timestamptz not null default now(),
  unique (claim_id)
  ```
  `resolution.work_request_outcome_type` has exactly `completed` (objective
  reached; evidence records observed result), `blocked` (needs a decision or
  unblocking dependency), and `failed` (attempt failed; retryable).
- **Outcome write authority:** `resolution.work_request_outcome_record` validates
  the claim (`claim_not_found`, `request_mismatch`, `claim_not_active`,
  `claim_expired`), `harness_job_id` matches the bound claim (`job_mismatch`),
  role matches the claim (`role_mismatch`) and is eligible
  (`role_not_eligible`), outcome type exists (`unknown_outcome_type`), summary
  is non-empty (`invalid_summary`), and no outcome already exists for the
  claim (`outcome_exists`). It inserts the outcome row, updates the claim to
  `COMPLETED` with `released_at = now()` and `release_reason = NULL`, and
  updates the request to `business_status = 'COMPLETED'`,
  `consumed_at = now()`, `updated_at = now()`.
- **Parity evidence shape (expected for this proof):** a JSON object recorded in
  `resolution.work_request_outcome.evidence` containing both URLs, HTTP status
  codes, target id, compared fields, per-field results, and counts, for
  example:
  ```json
  {
    "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
    "detail_url": "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
    "list_status": 200,
    "detail_status": 200,
    "target_work_request_id": "468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
    "compared_fields": ["id", "title", "description", "business_status"],
    "matched": 4,
    "mismatched": 0,
    "unreadable": 0
  }
  ```
  The proof agent calls the CLI with `--outcome-type completed`,
  `--summary`, this evidence JSON, and `--suggested-role builder`.

### Failure and recovery

- Invalid shape or missing required flag: CLI exits 2 before HTTP; server
  returns 422 for malformed request id/summary/evidence, with no DB write.
- Stale or mismatched claim/job/role: SQL raises a typed error; HTTP maps
  `claim_not_found` to 404 and `request_mismatch`, `claim_not_active`,
  `claim_expired`, `job_mismatch`, `role_mismatch`, `role_not_eligible`,
  `outcome_exists` to 409; `unknown_outcome_type` and `invalid_summary` to 422.
  The agent sees a non-zero CLI exit and reports the error. No settlement
  happens.
- Atomic rollback: `work_request_outcome_record_with_followup` runs the outcome
  record and any follow-up creation in one SQL statement. If follow-up
  validation or insertion fails, the entire statement rolls back — outcome
  insert, claim `COMPLETED` update, and request `COMPLETED`/`consumed_at`
  update are all undone, so the claim stays ACTIVE and a corrected retry can
  record the outcome before lease expiry.
- Lease expiry or terminal job without outcome: recovery releases the claim
  (`lease_expired` / `no_outcome` / mapped job failure reasons), restoring the
  request for retry or dead-lettering after the retry limit. A stale job that
  wakes after release cannot settle because its claim is no longer ACTIVE.
- If the HTTP response is lost after the SQL commit, a retry receives 409
  `outcome_exists`; the durable outcome row for that claim already exists and
  can be read with the verification query below.

### Idempotency and exactly-once

- `UNIQUE (claim_id)` on `resolution.work_request_outcome` and the explicit
  `outcome_exists` check allow at most one durable outcome per claim. A second
  outcome attempt for the same claim is rejected with HTTP 409 and changes
  nothing.
- `work_request_outcome_record` updates the claim and request in the same SQL
  statement, so there is no state where an outcome exists without claim/request
  settlement or vice versa.
- Claim state and lease are checked under lock in the SQL authority; an
  expired or released claim cannot be settled, and once settled the claim is
  `COMPLETED` so a duplicate/stale writer fails `claim_not_active` or
  `outcome_exists`.

### End-to-end verification

After the completing agent runs its outcome command:

```bash
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
  select o.id, o.request_id, o.claim_id, o.harness_job_id, o.role,
         o.outcome_type, o.summary, o.suggested_role, o.evidence
    from resolution.work_request_outcome o
   where o.request_id = '<source-id>';

  select wr.id, wr.business_status, wr.consumed_at
    from resolution.work_request wr
   where wr.id = '<source-id>';

  select c.id, c.state, c.harness_job_id, c.bound_at, c.released_at,
         c.release_reason
    from resolution.work_request_claim c
   where c.request_id = '<source-id>';"
```

Observable proof: exactly one outcome row exists with `outcome_type` equal to
the agent's typed value and `harness_job_id` equal to the bound job; the claim
is `COMPLETED`; the request is `COMPLETED` with non-null `consumed_at`; the
HTTP response returned 201 with `outcome_id`.

**Attesting job:** the bound harness job attests this stage through its id in
`resolution.work_request_outcome.harness_job_id` and the matching `COMPLETED`
claim/request rows. The reference proof outcome is
`88048532-550a-4aab-8b99-899f045a2a6f`, linked to job
`250079ef-4268-4831-b8d5-2c1bf2b8ea48`.

Regression tests for this stage:

```bash
cd /home/codex/dev/nexus
/usr/bin/python3 -m pytest bin/tests/test_v229_workrequest_atomic_outcome.py -q
cd typescript/nebula-srv && npx vitest run src/__tests__/workrequest-lane.test.ts
```

---

## 4. Stage 4 — create one linked follow-up derived from the outcome

### Integration points

- **Rule:** `resolution.work_request_outcome_record_with_followup` (replaced by
  V230) runs after the outcome insert. Only when `p_outcome_type = 'completed'`
  does it consider a follow-up. The resolved follow-up role is
  `COALESCE(NULLIF(btrim(p_suggested_role), ''), btrim(p_role))`. If the
  resolved role is the same as `p_role` (including omitted suggestion, because
  it defaults to `p_role`), it sets `followup_id = NULL` and creates no
  request, eligibility row, or edge. For a different role it calls
  `resolution.work_request_followup_create(...)` with:
  - title `Follow-up: <summary>`
  - description `<summary>\n\nSource WorkRequest: <request_id>\nOutcome: <outcome_id>`
  - `created_by` = completing role (or `workrequest-lane` fallback)
  - request kind mapping: `reviewer`/`inspector`/`analyst` →
    `attestation`; `architect`/`planner` → `decision`; otherwise `build`
  - acceptance criteria `["Complete the follow-up work from outcome <outcome_id>.","Record a typed outcome for this follow-up WorkRequest."]`
- **Follow-up data shape:** `resolution.work_request_followup_create` (V231
  definition) validates the outcome exists, source request is settled
  (`COMPLETED` and `consumed_at IS NOT NULL`; else `source_not_settled`),
  non-empty title/description, role exists in `tackle.roles`, kind exists in
  `resolution.request_kind_registry`, acceptance criteria is a JSON array or
  null, non-empty actor (`invalid_created_by`), and no existing
  `caused_followup` edge with `metadata->>'outcome_id' = p_outcome_id`
  (`followup_exists`). It then inserts all of:
  - **Follow-up `resolution.work_request` row:**
    `business_status = 'APPROVED'`, `request_kind` mapped above,
    `created_by` = actor, `retry_attempt_base = 0`,
    `constraints = '{}'::jsonb`, `consumed_at IS NULL`, and `context`:
    ```json
    {
      "objective": "<follow-up description>",
      "acceptance_criteria": [
        "Complete the follow-up work from outcome <outcome-id>.",
        "Record a typed outcome for this follow-up WorkRequest."
      ],
      "source_outcome_id": "<outcome-id>",
      "source_work_request_id": "<source-request-id>",
      "source_outcome_role": "<completing role, devops in the proof>",
      "source_outcome_type": "completed",
      "source_outcome_summary": "<summary>",
      "source_outcome_evidence": { "...": "copy of outcome evidence" },
      "live_urls": ["http://localhost:3101/api/work-requests?...", "http://localhost:3101/api/work-requests/468aa85c-..."]
    }
    ```
    `live_urls` comes from
    `resolution.work_request_evidence_urls(evidence)` (distinct `^https?://`
    strings anywhere in evidence, sorted JSONB array).
  - **Role eligibility:** one `resolution.request_role_eligibility` row
    `(follow_up_request_id, role)` — `builder` for the proof's
    `--suggested-role builder` from devops.
  - **Causal edge:** one `resolution.work_request_edge` row:
    ```sql
    parent_work_request_id = <source-request-id>
    child_work_request_id  = <follow-up-request-id>
    edge_type              = 'caused_followup'
    metadata               = '{"outcome_id":"<outcome-id>","created_by":"<completing-role>"}'::jsonb
    valid_until            = 'infinity'
    ```
    The causal link is separate from a `blocked_by` dependency edge; the
    source request is not mutated by follow-up creation.
- **Prompt rendering of the follow-up:** `build_prompt(role, claim)` in
  `python/tackle/workrequest_lane.py` reads the follow-up context keys above
  and renders `Source outcome`, `Source outcome summary`,
  `Source outcome evidence` (sorted indented JSON), and `Live URLs` (deduped
  URLs from `live_urls` and evidence/list/detail fields) so a later claim by
  the follow-up role has the evidence and endpoints.
- **Standalone explicit path:** `bin/workrequest-followup.py` and
  `POST /api/work-requests/follow-ups` (`createWorkRequestFollowup` in
  `typescript/nebula-srv/src/workrequest-lane.ts` and the moleculer twin)
  call the same `resolution.work_request_followup_create` with the same unique
  guard. The first proof uses the automatic atomic path from the completed
  outcome (`--suggested-role builder`) and does not call the standalone route.

### Failure and recovery

- Only `completed` outcomes can create a follow-up; `blocked` and `failed`
  record their outcome, settle the claim/request as `COMPLETED` with
  `consumed_at`, and create no follow-up (they remain in history for an
  operator/Planner to inspect).
- Same-role or omitted `suggested_role` records the outcome with
  `followup_id = NULL` and creates nothing, preventing self-role loops (V230).
- Follow-up validation errors (`outcome_not_found`, `source_not_settled`,
  `invalid_title`, `invalid_description`, `role_unknown`,
  `request_kind_unknown`, `invalid_acceptance_criteria`,
  `invalid_created_by`, `followup_exists`) abort the atomic SQL statement and
  roll back the outcome/settlement, so a corrected retry can succeed while the
  claim is still active and unexpired. The HTTP wrapper maps these to 404,
  409, or 422 as listed in `typescript/nebula-srv/src/workrequest-lane.ts`.
- If follow-up creation succeeds atomically but its role lane is disabled, the
  follow-up stays `APPROVED` and claimable; if the role lane is enabled, a
  later tick may claim it under the same lane rules and its own claim/job
  binding. The proof observes one linked follow-up; it does not require a
  second job.
- A duplicate standalone follow-up request for the same outcome returns HTTP
  409 `followup_exists` and inserts nothing. A retry of the outcome HTTP call
  after successful commit returns `outcome_exists` 409 and does not create a
  second outcome or a second follow-up.

### Idempotency and exactly-once

- `resolution.work_request_outcome` `UNIQUE (claim_id)` gives one outcome per
  claim; `work_request_followup_create` checks for an existing edge with the
  same `outcome_id` before inserting and maps `uq_work_request_edge_caused_outcome`
  unique-violation to `followup_exists`.
- `uq_work_request_edge_caused_outcome` is a unique partial index on
  `resolution.work_request_edge ((metadata->>'outcome_id')) WHERE edge_type =
  'caused_followup' AND metadata ? 'outcome_id'`; it is the final database
  guarantee of at most one causal follow-up per outcome.
  `idx_work_request_edge_active_pair` is a unique partial index on active
  `(parent_work_request_id, child_work_request_id, edge_type)` and also blocks
  a duplicate active link.
- Outcome insert, claim/request settlement, follow-up request, eligibility,
  and causal edge all run in the single SQL function statement, so a failure
  leaves no partial link; a repeat cannot create a second link.
- Same-role guard and role/kind registries prevent loops and invalid follow-up
  rows.

### End-to-end verification

After the devops agent records a completed outcome with
`--suggested-role builder`:

```bash
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -c "
  select wr.id, wr.title, wr.business_status, wr.request_kind, wr.created_by,
         wr.context->>'source_outcome_id' as source_outcome_id,
         wr.context->>'source_work_request_id' as source_work_request_id,
         wr.context->>'source_outcome_role' as source_outcome_role,
         wr.context->'live_urls' as live_urls
    from resolution.work_request wr
   where wr.id = '<follow-up-id>';

  select request_id, role
    from resolution.request_role_eligibility
   where request_id = '<follow-up-id>';

  select id, parent_work_request_id, child_work_request_id, edge_type,
         metadata->>'outcome_id' as outcome_id,
         metadata->>'created_by' as created_by
    from resolution.work_request_edge
   where edge_type = 'caused_followup'
     and metadata->>'outcome_id' = '<outcome-id>';"
```

Expected proof evidence: exactly one follow-up request for role `builder` in
`APPROVED` state with context keys populated from the outcome, one eligibility
row for `(followup, builder)`, and exactly one `caused_followup` edge whose
`parent_work_request_id` is the source request, `child_work_request_id` is the
follow-up, and `metadata.outcome_id` is the source outcome id. No duplicate
outcome, edge, or follow-up row exists. The proof response also includes
`followup_id`.

**Attesting job:** the same bound harness job attests this stage through the
outcome id recorded by its job (`resolution.work_request_outcome.harness_job_id`)
and the single `caused_followup` edge whose `metadata.outcome_id` matches that
outcome. The reference proof follow-up is
`55c40fa9-89f6-4ce2-ba21-25e1b49c50bb` with edge
`ecd0c9b5-3b02-4d55-88bc-8c9c087efd8b`.

Regression tests for this stage:

```bash
cd /home/codex/dev/nexus
/usr/bin/python3 -m pytest \
  bin/tests/test_v229_workrequest_atomic_outcome.py \
  bin/tests/test_v233_workrequest_dead_letter.py \
  bin/tests/test_v234_workrequest_requeue.py -q
cd typescript/nebula-srv && npx vitest run src/__tests__/workrequest-lane.test.ts
```

---

## 5. Sandbox provisioning prerequisite (open PR #1269)

The WorkRequest lane and the harness job run in different places; keep this
boundary explicit when building or proving the first proof. The sandbox
provisioning files (`bin/harness-sandbox-opencode`,
`config/harness-sandbox/requirements.txt`, and
`systemd-user/harness-srv.service.d/10-sandboxed-opencode.conf`) are in open PR
#1269 and are not merged into current `origin/main`. This plan leaves that
branch and PR as they are and does not merge anything.

- **Lane tick (host):** `nexus-workrequest-lane.service` (or the existing
  scheduler tick) runs
  `/home/codex/opt/anaconda3/bin/python3 -m tackle.workrequest_lane tick` on
  the host. It opens PostgreSQL with `CONDUIT_PG_DSN` and posts to
  `HARNESS_SRV_URL`. The sandbox launcher does not wrap this process.
- **Harness job (host-configured launcher):** `harness-srv` spawns the harness
  job with its configured `OPENCODE_BIN`. On this host the local user drop-in
  currently points `OPENCODE_BIN` at `bin/harness-sandbox-opencode`; the
  repo-owned drop-in and launcher are in PR #1269. The first proof requires
  only that the spawned job inherits `HARNESS_ROLE` and `HARNESS_JOB_ID` from
  `typescript/harness-srv/src/child-env.ts` and can reach
  `http://localhost:3101` for the parity GETs and `bin/workrequest-outcome.py`
  POST. The parity check can use Python's standard library (`urllib.request`
  and `json`), and `bin/workrequest-outcome.py` is standard-library only.
- **If PR #1269 is merged before the proof:** the committed launcher supplies
  `pytest==9.0.3`, `PyYAML>=6.0,<7.0`, and `psycopg2-binary>=2.9,<3.0` from
  `config/harness-sandbox/requirements.txt` inside the bubblewrap sandbox. It
  resolves its own symlink, serializes provisioning with `flock`, checks the
  requirements hash, mounts the sandbox-owned site at the system purelib path,
  and keeps the private HOME, read-only repo and single writable worktree.
  `bwrap --share-net` keeps `http://localhost:3101` reachable. Verify the
  launcher's marker hash and imports before running the proof; see the
  conditional commands below.
- **Host prerequisite if PR #1269 is active:** host-side provisioning runs
  `/usr/bin/python3 -m pip`; on this host `pip` is in
  `/home/codex/.local/lib/python3.13/site-packages/pip`. A fresh machine must
  provide a working `python3 -m pip` (or equivalent bootstrap), plus `flock`
  and `readlink`. If PR #1269 is not active, skip these checks and verify only
  that the existing harness-srv spawns jobs with `HARNESS_ROLE` and
  `HARNESS_JOB_ID` and reaches `http://localhost:3101`.

Verification of this optional boundary (only when PR #1269 is present):

```bash
cd /home/codex/dev/nexus
# Service uses the sandbox launcher
PID=$(systemctl --user show harness-srv.service -p MainPID --value)
tr '\0' '\n' < /proc/$PID/environ | grep -E 'OPENCODE_BIN|HARNESS_STALL_GUARD_MS|HARNESS_PORT'

# Sandbox site marker matches committed requirements
cat /home/codex/.local/share/nexus-harness-sandbox/python-site-packages/.requirements.sha256
sha256sum config/harness-sandbox/requirements.txt
ls -A /usr/local/lib/python3.13/dist-packages   # expected empty on host

# Inside a job, imports resolve from /usr/local/lib/python3.13/dist-packages
# and pytest runs; the job logs show:
#   harness-sandbox: provisioning Python packages from .../requirements.txt
```

The earlier verification tester job `57e8d5c6-641c-49b9-aa3f-d19e72a69709`
through the default host service confirmed fresh sandbox imports (`pytest
9.0.3`, `PyYAML 6.0.5`, `psycopg2 2.9.13`) and the requirements hash. That job
belongs to PR #1269's local verification; it is not part of this plan's
change set.

---

## 6. Unchanged boundary and proof acceptance

### Must remain unchanged

The proof must not create, update, or delete rows in:

- `nebula.implementation_plans`
- `vision.tickets`
- `execution.requests`

It must not change the code or behavior that owns the existing plan and ticket
pipeline:

- `typescript/conduit-mcp/`
- `python/conduit/execution_worker.py`
- `python/conduit/db_adapter.py`
- `python/cascade/admission_subscriber.py`
- the existing scheduler checks in `python/tackle/agent_scheduler_runner.py`
  (`_is_interactive_hosted`, `_has_eligible_work`); the only WorkRequest
  integration there is `run_workrequest_lane_tick` calling
  `workrequest_lane.tick` in live mode.

The proof uses only separate WorkRequest lane tables/functions in
`resolution` and `tackle.workrequest_lane`, plus one ordinary
`nebula.harness_jobs` row for its dispatched harness job. It does not project
plans or tickets out of WorkRequests, change plan/ticket state, or retire any
existing check. Shared harness/nebula files have only the narrow additions
already listed: the optional `work_request_claim_id` branch in
`typescript/harness-srv/src/app.ts`, the two WorkRequest routes in
`typescript/nebula-srv/src/routes.ts` and `moleculer/nebula/src/routes.ts`,
and the dedicated WorkRequest modules/functions.

### Boundary check (run before and after the proof)

Snapshot the three protected tables before the proof and compare the counts and
md5 digests after:

```bash
PGPASSWORD=pgpass psql -w -h localhost -U pguser -d nexus -Atc "
select 'plans' t, count(*), md5(coalesce(string_agg(x::text,'|' order by x::text),''))
  from nebula.implementation_plans x
union all
select 'tickets' t, count(*), md5(coalesce(string_agg(x::text,'|' order by x::text),''))
  from vision.tickets x
union all
select 'requests' t, count(*), md5(coalesce(string_agg(x::text,'|' order by x::text),''))
  from execution.requests x;"
```

The expected baseline digests are:
`plans|58|f03b446f9cd23242fa3e4913c41a23d3`,
`tickets|868|0465a83567dfed73936aa8148d2382d1`,
`requests|449|bbf34589325fc5fc2d882e151fa0bbf8`.
They must match after the proof.

Git scope check: this plan-only pass is delivered on its own clean branch from
current `origin/main` and its committed diff must contain only
`docs/workrequest-first-proof-build-plan.md`; no protected path may appear in
`git diff --name-only origin/main..HEAD`, and pre-existing unrelated working-tree
changes and PR #1269 remain untouched. For the later proof implementation,
check `git diff --name-only` against the protected paths above and run the
pipeline regression tests plus the WorkRequest lane tests listed in stages 1–4.

### Reference proof evidence (observed 2026-12-17, read-only)

This evidence already exists in the live nexus database from engineer record
`489fdf8b-d004-4b20-a024-28956b5b33af`; this plan pass did not re-run the proof
and does not change these rows.

| Stage | Observable evidence | Attesting job / artifact |
|---|---|---|
| 1 — scheduled pickup | Source request `6a100204-6304-4423-a98f-56bffc0e7f48` (`devops`, `attestation`, `COMPLETED`), claim `4bf2ad90-4028-4119-8646-41350d103e49` (`devops`, `COMPLETED`) | Timer tick `nexus-workrequest-lane.timer` at `2026-12-17 03:28:03 UTC` |
| 2 — harness binding | Claim `harness_job_id = 250079ef-4268-4831-b8d5-2c1bf2b8ea48`, bound at `03:28:03.875505 UTC`; job row `devops`, `completed`, exit `0` (recorded prompt path `/home/codex/dev/.harness/prompts/250079ef-4268-4831-b8d5-2c1bf2b8ea48.md`) | Harness job `250079ef-4268-4831-b8d5-2c1bf2b8ea48` |
| 3 — durable outcome | Outcome `88048532-550a-4aab-8b99-899f045a2a6f`, `completed`, evidence `matched=4`, `mismatched=0`, `unreadable=0`, both endpoints HTTP 200 | Same bound job id in outcome row |
| 4 — one linked follow-up | Follow-up `55c40fa9-89f6-4ce2-ba21-25e1b49c50bb` (`builder`, `APPROVED`), eligibility `(55c40fa9-89f6-4ce2-ba21-25e1b49c50bb, builder)`, one edge `ecd0c9b5-3b02-4d55-88bc-8c9c087efd8b` (`caused_followup`, metadata `outcome_id = 88048532-550a-4aab-8b99-899f045a2a6f`), zero `blocked_by` edges | Same outcome id on the single causal edge |
| Boundary | Protected counts and digests unchanged: plans 58 `f03b446f9cd23242fa3e4913c41a23d3`, tickets 868 `0465a83567dfed73936aa8148d2382d1`, requests 449 `bbf34589325fc5fc2d882e151fa0bbf8` | Boundary query above |

### Proof acceptance conditions

The first proof is complete when:

1. One scheduled CLI lane tick claims the seeded `devops` parity-check request
   and records one claim for role `devops`.
2. That claim binds to exactly one `nebula.harness_jobs` job through
   `resolution.work_request_claim_bind_job` before the agent runs.
3. The completing devops agent records exactly one durable outcome in
   `resolution.work_request_outcome` with `outcome_type = 'completed'` and the
   four-field parity evidence, linked to the request, claim, and bound job id.
4. Exactly one `APPROVED` follow-up WorkRequest exists for a different role
   (`builder`) with one `resolution.work_request_edge` of type
   `caused_followup` whose `metadata.outcome_id` is that outcome id; no
   duplicate outcome, edge, or follow-up exists.
5. The three protected plan/ticket table digests are identical before and
   after; no protected pipeline file changed; and the relevant Python and
   TypeScript lane tests pass.
