# Cutover preconditions — per-twin checklist

> Follow-up 6 from the post-wave-1 list. Data lives in
> `moleculer/cutover-preconditions.yaml`; this file explains it.

Every canary twin is in state `canary-only` today: merged code, canary
evidence, **no production traffic**. A cutover is never implied by parity. It
needs a separate binding architect decision, following the Decision 25 §3
pattern (fresh tester attestation at the then-current head, canary re-diff at
then-current main, Ruling 2 titanium-PG promotion gate, and a rollback path).

## Standard preconditions (every twin)

1. **Binding cutover decision** — architect owns it; names the twin, the
   traffic slice, and the rollback window.
2. **Fresh tester attestation** — independent tester at the head being cut
   over, with a citable harness job id.
3. **Canary re-diff at main** — run `moleculer/tools/canary_harness.py` (or the
   app's own script) against current main and store the report.
4. **DB promotion gate** — Ruling 2 gate; twins that omit migrations or schema
   changes keep those incumbent-owned until the gate is satisfied.
5. **Rollback rehearsal** — rehearse reverting traffic and unit/port to the
   incumbent; record the time and steps.
6. **Background-subsystem owner** — each deliberately excluded piece
   (heartbeat, scheduler, listener, migration) must have an owner and a live
   plan at cutover. The per-twin exclusions are in the YAML.

## Why the exclusions matter

A twin deliberately leaves out process-level subsystems so a canary cannot
double-heartbeat the registry, double-poll a queue, double-publish events, or
mutate the schema. Those are safe to omit while the twin receives no
production traffic. They stop being safe the moment it does. That is why the
YAML lists them explicitly, each with an owner, instead of leaving "not
ported" implicit in a README.

## Using the file

- Read `moleculer/cutover-preconditions.yaml` for the twin's `excluded` list
  and `notes`.
- A guard (`bin/tests/test_moleculer_followup_guards.py`) fails when a canary
  row in `moleculer/ports.yaml` has no entry, when an exclusion lacks an
  owner, or when the standard precondition ids drift.
- When a twin moves past `canary-only`, update its `state` and add the
  decision/attestation references in the same PR as the cutover.
