# Staged write cutover — the path past read-only canaries

> Follow-up 2 from the post-wave-1 list. Companion to `moleculer/README.md`,
> `moleculer/CUTOVER-PRECONDITIONS.md`, and `moleculer/INCUMBENT-RETIREMENT.md`.

Most canary twins compare reads and safe validation negatives only. A twin
cannot receive real writes just because its reads match. This document defines
the staged ladder for write cutover and the tool that supports the middle rung.

## The ladder

| Rung | Traffic | Owner | Evidence required |
|---|---|---|---|
| 0. Read canary | Reads + negatives on both sides | engineer | `moleculer/tools/canary_harness.py` report, exit 0 |
| 1. Write compare (A/B) | Same write against incumbent then twin, same DB, cleanup between | engineer | `moleculer/tools/shadow_write.py` report with `ok: true` for every case |
| 2. Shadow traffic | Twin receives a copy of live writes, not yet authoritative | engineer + operator | shadow report for the agreed window; zero mismatches |
| 3. Targeted cutover | One caller or one route family moved to twin | architect decision | fresh tester attestation, canary re-diff at main, DB promotion gate (Ruling 2), rollback rehearsal |
| 4. Full cutover | All traffic to twin; incumbent idle | architect | zero-traffic window (see `M1-TRAFFIC-CANARY.md` pattern), retirement checklist |

Cutover itself always needs a separate binding architect decision
(`CUTOVER-PRECONDITIONS.md`). This document does not authorize one.

## Tool: `moleculer/tools/shadow_write.py`

A JSON spec describes cases. Each case is a write request plus an optional
cleanup request and optional readback probe.

- **Rung 1 — A/B on a shared database.** For each case the tool cleans up,
  sends the write to the incumbent (A), captures status and normalized body
  (+ readback), cleans up, sends the same write to the twin (B), captures and
  cleans up again, then compares. First mismatch aborts the run; there is no
  retry-until-green. This mirrors the ground rules in
  `moleculer/tools/write_canary_lib.py` (the DB is the arbiter; marked
  synthetic rows only; cleanup through the tested HTTP surface; residue
  reported).
- **Rung 2 — shadow.** Where writes are additive and isolated, point the spec
  at live traffic replay; the same compare and report apply.
- **Safety.** Loopback bases only unless `--allow-nonlocal`; requests are not
  sent without `--confirm`; `--plan` prints the plan only.
- **Normalization.** UUID strings and ISO timestamps become `<uuid>` /
  `<timestamp>`; per-case `ignoreKeys` drops volatile keys.
- **Report.** `--report FILE` writes JSON with per-case pass/fail and the first
  diff. `--json` prints the same object.

Example spec (`cases/peb-decision-negatives.json`-style):

```json
{
  "incumbentBase": "http://localhost:3111",
  "twinBase": "http://localhost:4111",
  "cases": [
    {
      "name": "decision malformed body",
      "method": "POST",
      "path": "/api/peb/decisions",
      "body": {"title": ""},
      "cleanup": null,
      "readback": null,
      "ignoreKeys": ["createdAt", "updatedAt"]
    }
  ]
}
```

Run it:

```bash
python3 moleculer/tools/shadow_write.py --spec cases.json --plan
python3 moleculer/tools/shadow_write.py --spec cases.json --confirm \
  --report /tmp/shadow-write-peb.json
```

## Per-service cases

`write_canary_lib.py` stays the home of service-specific accepted-write
scripts (rollback, state assertions, residue checks). `shadow_write.py` is the
generic rung-1/rung-2 comparator for stateless or cleanup-safe writes. When a
service has an existing `write-canary.py`, keep its bespoke assertions; add a
`shadow_write.py` spec when the cutover case wants a uniform report.

## When a write is not safe to compare

Do **not** put a write in a shadow spec if it has non-compensable effects:
outbound messages, payments, spawning processes, migrations, or cache
invalidation that cannot be reversed. Those need a dedicated design decision
and an isolated test environment instead.
