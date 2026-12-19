# Incumbent retirement path (after a twin cutover)

> Follow-up 10 from the post-wave-1 list. Today no twin is cut over, so nothing
> here is active. This is the checklist to run once an architect decision
> moves traffic to a twin.

The point of porting is not only a second implementation. It is the option to
retire the incumbent and reduce host load. Without a defined retirement path,
old services stay running and the host stays loaded.

## Preconditions before retirement starts

- Binding cutover decision is recorded and the cutover is complete.
- Traffic observation shows a zero-traffic window on the incumbent (same idea
  as `M1-TRAFFIC-CANARY.md`: counts on the incumbent stop increasing while the
  twin's counts increase).
- Rollback window agreed in the cutover decision has passed without rollback.
- All excluded background subsystems (see `CUTOVER-PRECONDITIONS.md`) are
  owned and running on the twin side, or explicitly dropped by decision.

## Retirement steps

1. **Record the retirement decision** — architect record (`type:decision`) with
   the evidence links (cutover decision, zero-traffic window, twin attestation).
2. **Freeze the contract of record** — the OpenAPI/TypeSpec contract stays the
   authority. Note in the change-log post that the twin is now the runtime of
   record and the incumbent is the historical reference.
3. **Move the incumbent code to `legacy/`** — per host doctrine, `legacy/` is
   the sole path to retired status. Keep the tree usable as the wire-compat
   reference until the next cleanup review.
4. **Stop and disable the incumbent unit** — `systemctl --user disable --now
   <incumbent>.service`; verify its port is no longer bound with `ss -ltn`.
5. **Update `moleculer/ports.yaml` row** — state moves to cut over/retired as
   the registry schema allows; regenerate `PORT-MAP.md` / `README.md` with
   `python3 tools/api-docs/gen_port_registry.py` (never hand-edit generated
   regions).
6. **Update gates and workflows** — remove the incumbent's CI jobs, drift-gate
   mirrors, and service-test-gate entries; keep the twin's test job. If the
   incident/observability dashboards point at the incumbent, repoint them.
7. **Close copied-debt entries** — any `tools/security/backfill-ledger.yaml`
   or `moleculer/codeql-backfill-ledger.yaml` entry for that pair is updated
   (backfilled or refuted with evidence). Do not leave open copied debt on a
   retired service.
8. **Clean up shared credentials/config** — retire env keys used only by the
   incumbent (after checking the twin does not read them).
9. **Post to change-log (R14)** — what retired, what replaced it, how to roll
   back if needed.

## What retirement does not do

- It does not delete the twin or remove its canary tooling; the twin is now the
  service under test.
- It does not remove the contract (TypeSpec/OpenAPI remains canonical).
- It does not merge the incumbent's tests away without checking the twin's
  suite has the same coverage; file any gaps before deleting CI entries.
