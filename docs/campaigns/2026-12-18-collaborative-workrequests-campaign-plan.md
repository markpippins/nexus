# Collaborative WorkRequests — campaign plan, 2026-12-18

This plan turns Astra's architectural assessment into seven bounded campaign WorkRequests to be refined, implemented, attested, and merged one campaign at a time. It does not start any campaign.

## Source and role review

- Source: `/home/codex/dev/astra-comments-01.md`, lines 7624–8085, beginning at "Architectural assessment — collaborative WorkRequests" (Astra reviewed the live database, Tackle registry, procedure cards, harness, scheduler, Planner records, and WorkRequest migrations through V234; made no changes).
- Analyst and architect both read the same source portion through harness-srv `POST /run-direct` (channel `campaign`, work_dir `/home/codex/dev`, read-only prompts). Both completed with exit 0.
  - Analyst job `c0221c23-730c-4e20-a9c1-4585eb31cda0` (256990 ms). The requested primary model failed and the job completed on fallback model `nvidia/nvidia/nemotron-3.5-lightning-30b-a3b`; record `c11768ba-15cd-4486-8a20-f740583f240b`.
  - Architect job `925d3690-1168-4121-88c6-95b180971cd4` (118447 ms), model `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`; record `c6fd3645-f575-4693-a370-734bcc8c7a50`.
- The synthetic plan below resolves disagreements between the two reports and corrects schema references made by both: the canonical tables are `resolution.ticket`, `resolution.ticket_transition`, `resolution.receipt`, `resolution.execution_claim`, and `resolution.work_request_*`, not `vision.tickets` or `execution.receipts`. No legacy table is used as a new canonical store.

### Verified live facts (read-only checks, 2026-12-18)

- `resolution.work_request_outcome_type` has three values: `blocked`, `completed`, `failed`.
- `resolution.work_request_outcome_record` currently sets the claim to `COMPLETED` and the WorkRequest to `business_status = 'COMPLETED'`, `consumed_at = now()` for **every** outcome type, including `blocked` and `failed`. A blocked request therefore cannot be claimed again.
- `resolution.work_request_claim_next` already excludes a request while it has an active `blocked_by` edge whose child blocker is not `COMPLETED` or `CANCELLED`. The edge orientation is `parent_work_request_id = blocked request`, `child_work_request_id = blocker`. Live edges are 11 `caused_followup` and 0 `blocked_by`; 0 claims are active.
- `resolution.work_request` has no ticket or revision foreign key. Ticket/receipt/claim mechanisms live in the `resolution` schema and are not linked to WorkRequests today.
- `resolution.receipt` is the live canonical receipt stream (13 kinds; e.g. `plan_create`, `block`, `review_pass`, `implementation`). `resolution.ticket` currently has no rows; Conduit's legacy ticket json is not the same table.
- Complete provenance is enforced for `resolution.ticket` and `resolution.ticket_transition` when `lilac.provenance_mode = enforce`; all new writes must carry `source_implementation`, `runtime_route`, `source_identity`, and `idempotency_key`.

## Boundary and invariants

| | Conduit | Collaborative WorkRequests |
|---|---|---|
| Starting material | Executable specification | Objective with unresolved questions |
| Decomposition | Established before execution | Can emerge during execution |
| Role participation | Predetermined | Selected as circumstances warrant |
| Ambiguity | Grounds for blocking | Grounds for requesting assistance |
| Acceptance criteria | Established upfront | May undergo authorized refinement |
| Coordination | Workflow tickets and receipts | Relationships between requests |

Conduit remains the right facility wherever uncertainty is sufficiently reduced. A collaborative effort can submit resolved work to Conduit, and a Conduit execution that meets an architectural uncertainty can issue a collaborative WorkRequest. No project or layer gets a permanent category.

Standing invariants:

1. **No layer dominates.** The owning role emits the binding record: Architect for architecture decisions, Tester for verification attestation, Builder/Engineer for implementation, Reviewer for review judgement, Planner for prioritisation/decomposition. Other roles may raise findings, warnings, and questions.
2. **Divergence is preserved.** Conflicts end in an explicit decision by the owning role; they are not silently collapsed.
3. **Durable intent outlives the harness.** Waiting for an answer must not hold a harness slot, lease, or inference budget. Resumption uses a fresh harness and durable records.
4. **Planner participation is not mandatory in every interaction.** Planner keeps prioritisation, campaign formation, and reconciliation of competing demands.
5. **Protected paths stay unchanged unless a campaign explicitly takes them on:** `typescript/conduit-mcp`, `python/conduit/execution_worker.py`, `python/conduit/db_adapter.py`, `python/cascade/admission_subscriber.py`, scheduler behaviour, and the existing plan/ticket pipeline. Migrations go through the existing `sql/V###__*.sql` sequence.

## Decision and authority record outside Conduit

A blocked WorkRequest needs an auditable decision when an architect resolves a blocker, even when that decision does **not** by itself complete the WorkRequest. The decision must be distinct from execution authority:

- **Decision authority** belongs to the architect role. It is recorded on a ticket and immutable receipt in the `resolution` schema outside Conduit's plan pipeline, with the authority basis (role lease, persona version, model, harness job), rationale, evidence, verdict, and subject revision.
- **Execution claim authority** remains `resolution.work_request_claim` for the interpretive execution lease on the WorkRequest. The architect does not take that claim to record a decision. `resolution.execution_claim` remains the separate WRP/PEB execution-evidence mechanism and is not reused as a decision-authority record.
- **The ticket belongs to the subject WorkRequest.** Its `workflow_ref` is `work_request:<subject-work-request-uuid>`. When the decision is requested through a separate decision WorkRequest, the receipt also references that decision WorkRequest and the requesting/blocked WorkRequest.
- **A ticket is not a WorkRequest.** It has no harness claim, execution budget, or retry lifecycle. It is an audit and eligibility artifact linked to the subject WorkRequest.

### Proposed model (ratify before Campaign 3)

1. **Decision ticket.** Reuse `resolution.ticket` with a `work_request:<uuid>` `workflow_ref`, `role = 'architect'`, `position`/`generation` in the existing ticket namespace, and `objective` naming the blocked question. Keep the existing ticket status vocabulary (`open -> claimed -> closed` or `open -> closed`); an `approved`/`rejected`/`deferred` verdict is transition/receipt payload, not a new ticket status. If design review finds this namespace cannot carry decision tickets without entangling Conduit workflow assumptions, use a dedicated `resolution.work_request_decision_ticket` table that writes the same canonical receipt kind. Do not reuse `resolution.execution_claim` for this purpose.
2. **Decision receipt.** Add a `work_request_decision` receipt kind in the existing `resolution.receipt` stream (new kind-scoped producer grant and producer registry entry, with `contract_version`). Payload fields: `decision_id`, `ticket_id`, `subject_work_request_id`, `subject_revision_id`, `decision_work_request_id` (nullable), `decision` (`approved|rejected|deferred`), `rationale`, `evidence_refs`, `authority_basis` (`role`, `role_lease_id`, `persona_version`, `model`, `harness_job_id`, `decided_at`), `authority_scope`, `refinement_revision_id` (nullable), `supersedes_receipt_id` (nullable), and `decision_idempotency_key`. `refs` jsonb carries the indexed IDs for lookup. Payload is fingerprinted; a repeated receipt ID with the same fingerprint is duplicate-equivalent, and a different fingerprint is refused as a conflict.
3. **Transition.** Record the ticket state change in `resolution.ticket_transition` with `input_receipt_id` set to the decision receipt, `outcome_class = 'accepted'`, and a replay-safe payload. The original receipt and transition rows are append-only; a revised decision creates a new receipt with `supersedes_receipt_id`, never an update or delete.
4. **WorkRequest linkage.** Record the relationship in `resolution.work_request_edge`: the blocked WorkRequest has a `blocked_by` dependency on the decision WorkRequest/blocker, and the decision receipt references the subject WorkRequest and its target revision. When the architect decision satisfies the blocker, the blocked WorkRequest becomes eligible again; the fresh harness resumes from the revised specification. If the decision only answers one question, the WorkRequest stays linked and blocked until remaining blockers resolve. Its original specification is never mutated.
5. **Audit mirror.** Write a discoverable `nebula.agent_records` row with `record_type = 'decision'`, `level = 3`, tags such as `to:engineer`, `to:planner`, `work_request:<uuid>`, `decision:<verdict>`, and reference the ticket and receipt IDs. The immutable receipt/transition in `resolution` is the authoritative audit evidence; the agent record is the discoverability index.
6. **Idempotent close.** Duplicate delivery of the same decision receipt must not produce a second refinement or release a claim twice. Attempts to update/delete a receipt or transition must be rejected by the existing database discipline.

This model is the campaign-level refinement of the user's example: a WorkRequest that cannot be completed by an architect decision alone still has a ticket bearing the decision and the architect's authority for audit, while the resumed role owns execution under its own claim.

## Seven campaign WorkRequests

Each campaign starts as its own scoped WorkRequest/plan, follows the execution protocol below, and does not absorb the scope of the others.

### Campaign 1 — Tackle-bound WorkRequest execution

**Gap addressed:** `/run-direct` bypasses Tackle task resolution; `decide-architecture` still references persona v1 while the active Architect persona is v4. A WorkRequest cannot name the registered task that supplies its instructions and outcome contract.

**Scope:** Let a WorkRequest optionally name a Tackle task; resolve that task in WorkRequest execution, bind the WorkRequest claim to the harness job, and use the task's instructions, procedures, and acceptance criteria. Align `decide-architecture` to Architect persona v4 (current placeholder is 132 characters).

**Acceptance criteria:**
- A WorkRequest can carry `role: architect, task: decide-architecture`; claim and harness binding resolve the registered task and the current persona version.
- The task's procedures and outcome criteria (Approved/Rejected/Deferred plus rationale, trade-offs, and analysis requests) are exercised end to end.
- A test proves task-to-lane mapping and prompt resolution order when a task is present, and unchanged behavior when it is absent.

**Out of scope / protected:** No rewrite of Tackle task resolution, no mandatory Planner step, no change to Conduit plan state, and no change to protected Conduit paths.

**Verification and attestation evidence:** Unit test for task-to-lane mapping and persona resolution; an executed decision WorkRequest using `decide-architecture` with typed outcome and bound job; tester attestation at PR head.

**Depends on:** none. **Size:** 1–3 engineering days.

### Campaign 2 — Durable blocking and resumption

**Gap addressed:** `blocked` and `failed` outcomes currently complete and consume the WorkRequest; blocking has no durable wait-and-resume lifecycle.

**Scope:** Define the blocked outcome as non-terminal and unconsumed. Support directed `blocked_by` edges (keeping the existing claim-selection direction and active-edge semantics), make a blocked WorkRequest ineligible while blockers are unresolved, and make it eligible again when blockers reach a resolved state. A fresh harness of the originating role resumes from durable state. Preserve existing `completed` behavior with different-role automatic follow-ups and the V229/V230 self-follow-up guard.

**Acceptance criteria:**
- A `blocked` or `failed` outcome leaves the claim in a defined non-active state and leaves the WorkRequest unconsumed and resumable; it does not set `business_status = 'COMPLETED'`.
- A `completed` outcome with a different suggested role still creates its follow-up atomically; same-role suppression remains.
- `blocked_by` edges are honoured by claim selection, including multiple blockers, missing cycles, and duplicate-edge protection.
- Resumption produces no duplicate decision or follow-up after mid-process harness termination; an expired claim can be reclaimed without losing the blocker link.

**Out of scope / protected:** No automatic follow-up for blocked outcomes; no change to retry/dead-letter semantics beyond what blocking requires; no change to Conduit plan/ticket state.

**Verification and attestation evidence:** SQL/function tests for blocked outcome settlement and eligibility; integration scenario mirroring Astra's WR-100 → WR-101/WR-102/WR-103 graph; mid-harness termination recovery test; tester attestation.

**Depends on:** existing claim infrastructure only; can run in parallel with Campaign 1. **Size:** 3–5 engineering days.

### Campaign 3 — Non-Conduit decision ticket, receipt, and authority record

**Gap addressed:** Astra did not cover how Conduit's ticket/receipt/claim mechanisms work outside Conduit. Architect decisions that resolve or partially resolve a WorkRequest currently have no auditable ticket, receipt, or authority record.

**Scope:** Ratify and implement the decision/authority model above using `resolution.ticket`, `resolution.ticket_transition`, `resolution.receipt`, and WorkRequest edges, plus the decision agent-record mirror. The architect records a decision on a ticket attached to the subject WorkRequest; the receipt carries authority basis, rationale, evidence, verdict, and revision reference.

**Acceptance criteria:**
- A decision ticket can be opened for a subject WorkRequest, transitioned to closed with a decision receipt, and read back with full authority metadata and evidence references.
- The receipt is immutable and idempotent under replay; conflicting reuse of a source receipt ID is refused and leaves both fingerprints in the refusal evidence.
- `refs` allow lookup by subject WorkRequest, decision WorkRequest, ticket, and revision.
- Authority-to-decide is separate from `work_request_claim` and `execution_claim`: the architect writes no execution claim on the WorkRequest, and an execution claim does not grant decision authority.
- A blocked WorkRequest that is only partly answered by the decision retains its ticket linkage and resumes only when remaining blockers resolve; a WorkRequest fully resolved by the decision completes under its owning role's outcome.

**Out of scope / protected:** Do not modify Conduit plan state, `resolution.execution_claim` semantics, or the protected Conduit paths. Do not treat the decision ticket as a WorkRequest or as a second retry queue.

**Verification and attestation evidence:** Migration/function tests for ticket/receipt/transition creation, idempotency, conflict refusal, immutability, and authority-vs-claim separation; end-to-end audit trace decision → ticket → receipt → refinement revision → agent record; live read-only check of lookup; owner ratification of the model before implementation; tester attestation.

**Depends on:** Campaign 1 for the `decide-architecture` task binding; can be specified while Campaigns 1–2 run. **Size:** 3–5 engineering days. **Database change:** yes — confirm vanadium replication before merge.

### Campaign 4 — Authorized revision-aware refinement

**Gap addressed:** A resumed agent cannot tell what changed while it was away; the edge vocabulary is mostly unused and there is no immutable refinement revision.

**Scope:** Implement the five directed relationship semantics: `caused_followup`, `blocked_by`, `refines`, `verifies`, and `supersedes`. A decision refinement references a specific WorkRequest revision, the decision receipt, authority, rationale, and evidence. Preserve the original specification as an immutable version and expose an exact delta to the fresh harness.

**Acceptance criteria:**
- Every refinement has an immutable revision record linked to a decision receipt and a `refines` edge; the original WorkRequest specification is preserved and is not edited in place.
- `verifies` records tester evidence for a revision; `supersedes` retires the prior revision and prevents new claims against it; active edge uniqueness and self-edge checks hold.
- A resumed harness receives the latest authorized revision and a machine-readable diff against the revision it last acted on. Concurrent Analyst/DBA evidence does not overwrite another contribution.
- Missing authority, rationale, or evidence fails refinement validation.

**Out of scope / protected:** No predetermining the participant graph; no changes to Conduit plans. No mutation of historical outcomes, receipts, or revisions.

**Verification and attestation evidence:** Graph/constraint tests for all five edges; revision-diff test for a resumed harness; concurrent-evidence test; immutability/authority failure tests; tester attestation.

**Depends on:** Campaigns 2 and 3. **Size:** 3–5 engineering days. **Database change:** likely — confirm vanadium replication.

### Campaign 5 — Shared concurrency admission governor

**Gap addressed:** Concurrency controls are fragmented; role limits exist per route but there is no shared multidimensional admission control. Two active timers invoke the WorkRequest tick each minute.

**Scope:** Replace fragmented per-path controls with one shared admission decision covering global, provider/model, role, campaign/project, resource, lineage, time, and priority dimensions. Limits are configuration, using Astra's proposals as initial values only (for example max 6 simultaneous harnesses, 2 reserved, role caps, 3 descendants per campaign, 1 writer). Deduplicate or coordinate the two tick timers so a claim is admitted once. Capacity rejection must leave the request queued and must not consume an attempt or dead-letter it.

**Acceptance criteria:**
- Configurable per-dimension limits are enforced at admission across claim/harness paths; no single global limit is the sole control.
- A capacity rejection returns a queue outcome distinct from a failed attempt; the request stays eligible without retry/dead-letter consumption.
- Repeated tick invocation cannot create duplicate claims; metrics expose queue latency, completion rate, provider refusals, cost, retries, and dependency wait time.
- Limits can be changed without restarting services.

**Out of scope / protected:** No hard-coded production limits; no change to existing retry/dead-letter tables; no eviction of in-flight work when limits tighten.

**Verification and attestation evidence:** Saturation/load test showing queued-not-dead-lettered behavior; per-dimension limit tests; duplicate-tick race test; metric readouts; tester attestation.

**Depends on:** none (can run after Campaign 2 to measure real blocked queue behaviour). **Size:** 3–5 engineering days.

### Campaign 6 — Recursive execution budgets and cycle protection

**Gap addressed:** V230 suppresses only one same-role loop. Deeper loops and Planner-to-many-Engineer fan-out can amplify requests (3 children per level, depth 4 reaches 121 requests). There is no inherited budget for an originating effort.

**Scope:** Give each originating WorkRequest/effort an inherited execution budget consumed by all descendants: harness executions, generated requests, inference spend, campaign lifetime, repeated examination of the same question, and simultaneous descendants. Add cycle detection and depth/request bounds. Exhaustion produces a visible, resumable condition with an authorized-extension path; it never silently discards work or auto-cancels healthy requests.

**Acceptance criteria:**
- Descendants inherit and decrement the originating budget; a bounded fan-out test cannot exceed the configured caps.
- Same-role and cross-role cycle patterns are detected and blocked with an explicit reason; unrelated simultaneous questions are not conflated.
- Budget exhaustion leaves the request visible and resumable; an authorised extension restores capacity and records who authorized it.
- Budget counters and refusal reasons are queryable.

**Out of scope / protected:** No blanket ban on productive recursion; no change to V230's narrow same-role guard, which remains in place.

**Verification and attestation evidence:** Fan-out bound test (for example 3×4 tree capped as designed); cycle tests; exhaustion and authorised-extension test; budget visibility check; tester attestation.

**Depends on:** Campaigns 4 and 5 (metrics and durable state). **Size:** 3–5 engineering days. **Database change:** likely — confirm vanadium replication.

### Campaign 7 — Recovery, observability, adversarial hardening, and collaborative proof

**Gap addressed:** Unfinished work can be lost when a harness dies or the registry goes stale (Astra found five stale Tester entries hours old); there is no observability of in-flight campaigns or adversarial test coverage for the collaborative path.

**Scope:** Reconcile unfinished harness/registry entries with durable WorkRequest/claim state; expose observability of in-flight and blocked campaigns; exercise adversarial scenarios across all earlier campaigns; run and record one complete collaborative proof.

**Acceptance criteria:**
- A harness killed mid-execution leaves durable records from which a fresh harness resumes with no duplicate decision, claim, ticket, or outcome; stale registry entries are reconciled or visibly flagged.
- Observability shows queue, claim, blocker, decision-ticket, refinement, and budget state for in-flight work.
- Adversarial tests cover at least: duplicate decision receipt delivery, forged authority basis, blocker cycle, ticket/receipt conflict, capacity refusal during saturation, orphaned claim, and a decision that only partially resolves a blocked WorkRequest.
- The end-to-end proof runs: Engineer WorkRequest blocked on an Architect question → decision WorkRequest via `decide-architecture` → decision ticket + receipt + authority record → refined revision → Engineer resumes in a fresh harness → Tester attests evidence → PR merged through the standing gate. The proof record references all job, ticket, receipt, WorkRequest, and agent-record IDs.

**Out of scope / protected:** No new platform features beyond hardening and proof; no Conduit plan-state changes.

**Verification and attestation evidence:** Recovery test with a killed harness; stale-entry reconciliation test; adversarial suite green; recorded end-to-end proof with tester attestation; post-merge verification record.

**Depends on:** Campaigns 1–6. **Size:** 4–7 engineering days.

## Proposed defaults for owner ratification

These resolve the analyst's open questions so campaign specs can be written without blocking on each one:

1. **Resumption context:** preserve the immutable WorkRequest specification, outcome evidence, blocker/decision receipt references, revision, and budget; do not promise a full harness transcript. A fresh harness reconstructs from durable records.
2. **Edge direction:** directed edges, never symmetric. `blocked_by` keeps the verified orientation (parent is blocked by child blocker). `caused_followup` keeps existing orientation. `refines`, `verifies`, and `supersedes` are explicit subject→artifact edges with revision metadata and active-edge uniqueness.
3. **Revision application:** an authorised binding decision produces the next revision for the resumed harness; original revisions remain audit history. Comments not recorded as an authorised decision do not silently amend the specification.
4. **Admission enforcement:** check admission at claim/launch; do not kill in-flight work when limits tighten; capacity rejection stays queued and does not consume an attempt. Monitor through metrics rather than mid-run eviction.
5. **Budget exhaustion:** keep the work visible and resumable; extension requires authorised approval (architect or owner per scope) and is recorded. Never auto-cancel or silently drop.
6. **Database replication:** confirm whether migrations from Campaigns 3, 4, and 6 replicate to **vanadium** for their attestation and merge gates.

Owner decisions needed before dependent gates: ratify the Conduit/collaborative boundary, the non-Conduit decision-ticket/receipt authority model, the concurrency/budget exhaustion policy, and vanadium replication. The Tester-attestation merge gate, worktree discipline, and protected-path boundary remain in force.

## Execution protocol through attestation and merge

Every campaign runs the same gated lifecycle. A campaign is not merged on an author's claim.

1. **Specify.** Write the campaign scope, acceptance criteria, protected paths, and evidence contract as a scoped WorkRequest/plan linked to this document. Update the plan if scope changes.
2. **Branch.** Use an isolated git worktree under `/home/codex/dev/nexus-worktrees/<campaign-slug>`, branched from current `origin/main`; never work inside the main checkout or leave unrelated changes in the PR.
3. **Implement and test.** Add focused unit, SQL/function, integration, and adversarial tests as appropriate. Do not alter protected paths or Conduit plan state unless the campaign scope explicitly names the change.
4. **Open PR.** Push the branch, open a PR against `main`, wait for the CI rollup at the PR head. If tests are missing or failing, mark the PR draft and do not merge.
5. **Attest.** At the same head commit, run the Tester role through harness-srv using the live verification contract (for this project, the Tester attestation must postdate the PR head and cover the campaign's acceptance evidence). Attach job ID, model, commands/checks, and evidence to a Tester record. Author self-attestation is not acceptance.
6. **Merge gate.** Run `python3 bin/merge_pr.py <PR>` as a precheck. Merge with `--merge` only when the PR is ready, CI is green at head, and a valid Tester attestation postdates head. Record the merge commit and confirm the PR reached `MERGED`.
7. **Record.** Post R1 (start) and R2 (completion) engineer records and a change-log entry containing what changed, why, migration/replication notes, PR/commit, Tester attestation ID, and campaign WorkRequest IDs. Update this campaign index with the result and link the next campaign WorkRequest.

Each campaign's acceptance gate is its Tester-attested evidence, not the existence of code. A campaign that fails its gate stays open, gets a corrective record, and does not silently absorb the next campaign's scope.

## Toward self-refining, self-running WorkRequests

The seven campaigns are the hand-specified ladder; the end state is the system forming and running this ladder itself:

- **Campaigns 1–2** make the WorkRequest durable and resumable and connect registered role tasks, so an unfinished request can leave and return to work.
- **Campaign 3** makes an architect decision, its authority, and its ticket auditable outside Conduit, so the system can record *why* work changed without inventing a parallel workflow engine.
- **Campaign 4** makes refinement revision-aware, so a resumed harness can act on a decision and an auditor can reconstruct the change.
- **Campaigns 5–6** bound concurrency and recursive delegation before the system originates its own WorkRequests at scale.
- **Campaign 7** proves the complete loop survives harness death and adverse inputs, and produces the evidence contract the Planner consumes.

After Campaign 7, the Planner should be able to originate the next batch of campaign WorkRequests from outcomes, decision tickets, refinement deltas, and budget state; owning roles retain binding decisions; humans/owners ratify only authority-policy changes. The proof of that transition is a pilot in which the system itself drafts the next bounded WorkRequest batch from the Campaign 7 evidence, a Tester attests its acceptance criteria, and it merges through this same gate without a human re-synthesising the plan.

## Campaign summary

| # | Campaign | Astra gap / source | Primary gate | Est. |
|---|---|---|---|---|
| 1 | Tackle-bound WorkRequest execution | Tackle binding / persona v1→v4 | Task-bound `decide-architecture` proof | 1–3 d |
| 2 | Durable blocking and resumption | blocked/failed consumed; no resume | SQL + WR-100→103 integration recovery | 3–5 d |
| 3 | Decision ticket, receipt, authority outside Conduit | Ticket/receipt/claim audit gap | Immutable, idempotent audit trace + authority/claim separation | 3–5 d |
| 4 | Authorized revision-aware refinement | No revision-aware refinement; unused edges | Five-edge graph + resumed delta proof | 3–5 d |
| 5 | Shared concurrency admission governor | Fragmented controls; duplicate timers | Saturation queue test + per-dimension limits | 3–5 d |
| 6 | Recursive budgets and cycle protection | Unbounded amplification | Bounded fan-out + resumable exhaustion proof | 3–5 d |
| 7 | Recovery, observability, adversarial hardening, proof | Stale registry; no recovery/proof | Killed-harness recovery + full collaborative proof | 4–7 d |

## Execution status (2026-12-18)

- Campaigns 1–6 are implemented and merged (V235 durable blocking, V236 decision ticket, V237 revision refinement, V238 admission governor, V239 recursive budgets; PRs #1278, #1279, #1280, #1283, #1284).
- Campaign 7: V240 recovery sweep, observability views/CLI, claimant fencing, adversarial tests, and verifier merged in PR #1285 (link: https://github.com/markpippins/nexus/pull/1285; merge commit `dc05e180a2c9a3ae383ded0c98fbbe8e361153c9`; branch head `c5c213071931c5d5842b97b89abf6effbadb7b8d`). Tester attestation `cf663a17-1560-484b-a6a9-fa52bbcce730` approved at head after 76 CI checks passed. Scoped WorkRequest `e7dee233-bee1-4242-afca-0163a08f1b1f`; ratified model with owner amendment `b96ed196-395d-4750-94e2-9c469a60b78f`; R2 completion record `958444f7-f617-4b5c-8549-1d05f8cdf509`.
- Campaign 7 live local collaborative proof passed its verifier (`passed=true`); proof record `f7e217a4-7718-435e-888b-9e1ca4a73844`. Source Engineer WorkRequest `a4097d8b-50aa-4447-9ae3-0c655b6ca9e2`, decision WorkRequest `65b6161e-6eef-4dd0-acc5-f25f528feb3c`, decision ticket `673f5c51-1713-4839-b2e7-092d2b760a91`, decision receipt `f08d5eef-634e-4071-bf38-8b877b479345`, refinement revision `e6734560-9b55-48a4-a971-7f3ba469e8e5`, recovery sweep `048bbdbc-06cc-4df8-ae74-d2a7e83aa8c2`, Tester attestation WorkRequest `f437b73c-355e-41c0-95b2-f2faf475f9e6`.
- V240 is applied locally and, after R9 approval, replicated and verified on vanadium (`resolution.work_request_recovery_event`, `resolution.work_request_recovery_sweep`, fencing replacements, and both observability views; function/view definitions match local). R1 replication record `8b87ea19-eb9d-480e-925d-a43828d4e1b9`; R2 replication record `c5ffa59d-39b9-44ef-923f-7a83241e12ea`; change-log thread `52c3e1f1-cf76-47b3-8005-767b6074bf94`.
