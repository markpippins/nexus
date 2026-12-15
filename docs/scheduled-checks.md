# Scheduled checks — registry

Every standing check this repository runs on a timer, in one place: what it is,
where it lives, how often it runs, who owns it, and **what goes unseen if it
dies**.

This file is not documentation of intent. `bin/tests/test_scheduled_checks_registry.py`
parses the table below and fails when it disagrees with the tree: a newly
scheduled workflow or a new `bin/*.timer` that is missing here, a row whose
`home` does not exist, a cron or `OnCalendar` value that drifted from the file
it describes, or a row with no stated failure meaning. A table that can rot is
worse than no table, so the two are updated in the same PR.

Two homes, chosen by what the check needs:

* **`bin/*.timer` + `bin/*.service`** — needs the host: PostgreSQL, the deploy
  checkout, the local NATS bus, or a path that only exists here. The repo copy
  is the source of truth; `~/.config/systemd/user/` holds the installed copy,
  and the header of each unit says how to install it.
* **`.github/workflows/*.yml` with `schedule:`** — needs a clean checkout and a
  toolchain, not the host. Runs on GitHub's runners.

## The promotion rule

A check is promoted to a schedule only when all four hold:

1. **Deterministic and cheap.** No model calls, no judgement in the loop,
   bounded runtime.
2. **One clean pass or fail.** An exit code, and a message that names the thing
   that is wrong. "It looked odd" is not a result.
3. **A named owner** for the false alarm, in the row below.
4. **Read and report only.** No scheduled check merges, deploys, or writes
   production data. It reports; a human or an agent takes the action. The one
   exception is `attestation-janitor`, which predates this rule and may merge
   only through `bin/merge_pr.py`, only attested work, and only under its cap —
   it is listed with that caveat rather than removed, because pretending it is
   not a merger would be the kind of silent exception this registry exists to
   prevent. `prune-merged-worktrees` is not that exception: its timer runs
   report-only and deletes nothing. The script keeps an opt-in `--apply` path
   for a supervised manual run; it never merges or deploys, it deletes only
   clean local worktrees and local branches whose work is provably on
   `origin/main`, and it refuses when a branch moved after the plan was built
   (regression test `test_commit_after_plan_keeps_worktree_and_branch`) or when
   that proof cannot be read.

A check that needs a decision stays manual. So does a check whose *answer* is a
human action.

## Manual-only by design

| Check | Home | Why it is not scheduled |
| --- | --- | --- |
| `vanadium-diagnostic.yml` | `.github/workflows/vanadium-diagnostic.yml` | It probes a runner that may be wedged. A scheduled probe would sit queued on the same single-slot runner as the scans it competes with, and a queued job is already the answer. Its real remedy (power-cycle a Pi 5) needs physical hands — runbook §3 — so a timer would add noise, not coverage. `workflow_dispatch` only, deliberately. |

Pull-request and push gates are not standing checks: they run when code
changes, and their home is the workflow that defines them.

## Registry

<!-- registry-table:start -->
| Check | Home | Cadence | Owner | If this job dies |
| --- | --- | --- | --- | --- |
| Attestation preflight self-check — runs `attestation_preflight.py --selftest` against the gate-3 fixture matrix, so a gate-side parser change cannot silently make "the preflight said PASS" mean the old gate | `bin/attestation-preflight.timer` | daily 07:05 UTC (`*-*-* 07:05:00 UTC`) | engineer | A gate-3 vocabulary or parser change goes unnoticed. Every later "preflight said PASS" is a claim about a gate that no longer exists, and the first evidence is a refusal after a row that cannot be edited (Decision 24). |
| Advisory scan — queries OSV for every Maven dependency with a literal version **and every package pinned by the 38 tracked npm lockfiles** (tree-wide, dev included; `--no-npm` for a Maven-only run), then applies `docs/security/advisory-allowlist.json` (decisions) and `docs/security/advisory-baseline-npm.json` (dated npm deferrals, version-exact), failing on a new, expired or stale entry | `.github/workflows/advisory-scan.yml` | daily 06:45 UTC (`45 6 * * *`) | engineer | A new advisory against a shipped dependency — Maven or npm — is found by whoever happens to run a build next, or by nobody. The jasypt closure stops being re-checked on its date, and a deferral added to the npm baseline stops being re-examined on its `review_by` date, so it quietly becomes permanent. The baseline is empty today because the mongodb driver bump removed both deferred ids; that is a goal state, not a reason to skip the scan. An empty or truncated lockfile inventory is an exit-2 error, never a green run. |
| Angular production builds + tar floor — builds `cascade-ui`, `conduit-ui-legacy` and `nexus-console` on Node 24, and fails when the resolved `tar` is below 8.0.2 or the `overrides` pin is not in effect | `.github/workflows/angular-builds.yml` | weekly, Monday 05:37 UTC (`37 5 * * 1`) | engineer | A UI returns to the vulnerable `tar` 7.x line through a parent bump or a dropped `overrides` entry, and the build stays green: nothing imports tar, so there is no type error, no test and no warning. The 66 retired `tar` pairs come back with no signal until someone reads the installed tree by hand. |
| Attestation auto-merge janitor — discovers attested PRs and merges them through `bin/merge_pr.py`, capped at 3 per tick | `bin/attestation-janitor.timer` | every 15 min (`*-*-* *:00/15:00 UTC`) | engineer | Attested work stops landing. Its predecessor's failure mode is the cautionary one: it ran a stale revision for three days and posted 329 duplicate threads, which is why the unit asserts deployed == origin/main before every tick. |
| Deploy pin drift alarm — checks that the deploy checkouts track HEAD and that their `python/` digests match | `bin/deploy-pin-drift-alarm.timer` | every 15 min (`*:0/15`) | operator (deploy checkout) | A deploy checkout drifts from HEAD and keeps serving old code with no signal. |
| Deploy pin drift watchdog — hours-of-heartbeat check for the alarm above | `bin/deploy-pin-drift-alarm-watchdog.timer` | every 15 min, 7 min offset (`*:7/15`) | operator (deploy checkout) | The alarm dies quietly (disabled timer, broken checkout) and the drift it exists to report is now invisible too. This unit exists precisely because that is the alarm's own failure shape. |
| Inbox pointer watchdog — fails when a role's inbox pointer is older than 7 days | `bin/inbox-pointer-watchdog.timer` | hourly at :07 (`*-*-* *:07:00 UTC`) | engineer | A role stops reading its inbox (R17) and messages accumulate unseen. The script shipped before any timer existed; the timer is the part that made it a check. |
| JetStream unconsumed-stream monitor — alerts when a stream holds messages no consumer will receive | `bin/jetstream-unconsumed-monitor.timer` | every 10 min (`*:0/10`) | engineer | A stream fills with messages nothing drains, as `WRITE_QUEUE` did for 24 days. It only alerts on a transition, so a fast cadence cannot page twice for one outage. |
| Landed-tool parity guard — every pin in `bin/landed-tool-pins.json` must still hold on `origin/main` | `bin/landed-digest-guard.timer` | hourly (`hourly`) | operator (deploy checkout) | A squash-time mutation of a landed tool goes unseen: no CI job checks the post-squash state, and this guard is the only thing that does. |
| Memory cache refresh — re-syncs procedure and prompt cards from PostgreSQL into Redis | `bin/memory-cache-refresh.timer` | every 30 min (`*:0/30`) | engineer | Procedure cards go stale for every role. The cadence must stay below `role-memory-srv`'s 1 h staleness threshold, and `bin/tests/test_memory_cache_refresh.py` fails if it drifts above it. |
| Metadata namespace tripwire — reports legacy metadata keys that the API guard would refuse | `bin/metadata-namespace-tripwire.timer` | hourly at :23 (`*:23`) | engineer | Legacy metadata keys accumulate until a write is refused by the API guard, at the moment somebody is trying to save work. |
| To-do lifecycle sweep — advances To Do threads that aged past their state | `bin/nexus-todo-lifecycle.timer` | daily 07:15 UTC (`*-*-* 07:15:00 UTC`) | engineer | To Do threads sit in stale states and the forum stops reflecting real work. |
| Nightly pg-logging integrity — yesterday's pglogs file exists with attributed DDL on both R9 legs (local and vanadium over ssh) | `bin/pg-logging-check.timer` | daily 06:40 UTC (`*-*-* 06:40:00 UTC`) | operator | Database change history stops being durable and nothing else notices: the backup job can be green while the logging leg is dead. |
| pg_wal archive push — ships completed WAL segments to the archive target | `bin/pg-wal-archive-push.timer` | every 15 min, 5 min offset (`*:5/15`) | operator | WAL segments pile up locally and the archive falls behind, which is the growth pattern `pg_wal_guard` measures. |
| pg_wal / archiver guard — fails when `pg_wal` grows past its threshold or the archiver stalls | `bin/pg-wal-guard.timer` | every 15 min (`*:0/15`) | operator | `pg_wal` grows at roughly 3 GB per 32 h (incident `e7a15424`) until the disk fills. At this cadence the blind window is tens of megabytes; without it, the first signal is a full disk. |
| Escape Hatch backup suite — daily exercise of the backup/restore path and its toolchain | `.github/workflows/pg-escape-hatch.yml` | daily 05:30 UTC (`30 5 * * *`) | operator | The failure mode is a silently skipped nightly backup: a runner or toolchain change disables the path while every visible job stays green. |
| Blueprint status reconcile — applies pending status transitions | `bin/reconcile-blueprint-status.timer` | every 15 min, 2 min offset (`*-*-* *:02/15:00 UTC`) | engineer | Status transitions stay pending and the blueprint surface diverges from the work it describes. |
| Record durability sweep — re-reads recent records and verifies they are still readable and complete | `bin/record-durability.timer` | daily 06:30 UTC (`*-*-* 06:30:00 UTC`) | engineer | Silent corruption or loss in the canonical store goes unseen until something reads the affected record for a different reason. |
| Record hygiene sweep — classifies and reports record-shape violations | `bin/record-hygiene-sweep.timer` | weekly, Monday 04:20 UTC (`Mon *-*-* 04:20:00 UTC`) | engineer | Records drift into shapes the readers do not expect, and the next consumer of that record is the one who finds out. |
| Role-surface conformance — `roles.json` against the live surface, plus the role-vocab drift check | `bin/role-surface-verify.timer` | daily 06:40 UTC (`*-*-* 06:40:00 UTC`) | engineer | `roles.json` and the live service diverge in the direction nobody is looking at; the authority direction is file → live, so a pull from live would invert it silently. |
| SDK drift stamp — compares the generated SDK tree with the emitter's output and stamps the result | `bin/sdk-drift-stamp.timer` | daily 06:10 UTC (`*-*-* 06:10:00 UTC`) | engineer | A hand edit to the generated tree lands and survives: the pin is only re-proved when something runs the emitter. |
| Transition-event attestation — verifies transition events carry their ADR-016 attestation | `bin/transition-attestation.timer` | daily 06:50 UTC (`*-*-* 06:50:00 UTC`) | engineer | Transitions proceed without the attestation the ADR requires, and the gap is discovered at review time or never. |
| Users bcrypt drift — fails when a user row is not on the enforced hash | `bin/users-bcrypt-drift.timer` | daily 06:20 UTC (`*-*-* 06:20:00 UTC`) | engineer | A user written by an old code path keeps a weak hash, and no other check looks at the users table. |
| Vanadium CI runner watchdog — probes the runner every 2 minutes and posts on a transition | `bin/vanadium-runner-watchdog.timer` | every 2 min (`OnUnitActiveSec=2min`) | operator | The runner wedges and the outage is found hours later from a queued check. Vanadium is the machine that wedges, so titanium watches it; no `Persistent=true`, because a catch-up probe of "is it online now" carries no information. |
| Write-queue buffer drainer — replays buffered `buffered_local` JSONL intents onto the `WRITE_QUEUE` stream | `bin/write-queue-buffer-drain.timer` | every 15 min (`*:0/15`) | engineer | Buffered writes stop reaching the stream, and the local buffer grows until something notices by its size instead of by its liveness. |
| Role vocab parity suite — vacuous-pass guard for the vocabulary battery | `.github/workflows/role-vocab-parity.yml` | weekly, Monday 04:40 UTC (`40 4 * * 1`) | engineer | A battery that silently stops collecting tests still reports green. Weekly, so drift is caught between role-file changes, not only when somebody edits a role. |
| SDK drift guard — re-proves the generated SDK against the emitter on a clean checkout | `.github/workflows/sdk-drift-guard.yml` | daily 06:30 UTC (`30 6 * * *`) | engineer | A generated-tree edit that was never committed, or an emitter registry change, goes unseen until the next build. |
| Seed drift guard — compares the seed and its manifest with what the seed produces | `.github/workflows/seed-guard.yml` | daily 06:00 UTC (`0 6 * * *`) | engineer | A manual database edit that was never regenerated into the seed and manifest survives, and the next environment built from the seed is wrong in a way nobody can reproduce. |
| Shrapnel catalog replay — applies the compiled catalog twice to a disposable postgres and fails if the second application mints a revision | `.github/workflows/shrapnel-catalog-replay.yml` | weekly, Monday 05:25 UTC (`25 5 * * 1`) | engineer | The standing evidence that the compiled catalog is replay-safe goes stale, and a non-idempotent emitter change waits for the next catalog change to be discovered. |
| Governed doc projection drift — governed docs match their rendered baseline (with a live-database variant where the runner has one) | `.github/workflows/projection-drift.yml` | daily 08:17 UTC (`17 8 * * *`) | engineer | A hand edit to a rendered projection, or a renderer change, diverges from the database until somebody regenerates and gets a surprise diff. |
| Workflow lint family — PG pins, dead Docker bases, EOL runtimes, floating action refs, job hardening, `npm install` vs lockfiles | `.github/workflows/wf-lint.yml` | weekly, Monday 04:23 UTC (`23 4 * * 1`) | engineer | EOL runtime rollovers and standard drift accumulate. Weekly because a daily gate on its own rules would be churn; per-line `# wf-lint-allow` markers are the escape, so a real violation has nowhere to hide. |
| Merged-worktree prune — lists linked worktrees and local branches that are clean and provably finished (tip on `origin/main`, or the head of a MERGED PR); the timer runs report-only and changes nothing (deletion needs `--apply`, a supervised manual run); never forces, exits 3 and reports nothing removable when `git fetch`, `gh`, or `origin/main` cannot be read | `bin/prune-merged-worktrees.timer` | weekly, Sunday 05:55 UTC (`Sun *-*-* 05:55:00 UTC`) | engineer | Finished worktrees and merged branches pile up again. On 2026-12-09 the canonical root held 63 worktrees and 24 GB on a disk at 89%, while the queue was blocked; nothing else removes them, and the growth stays invisible until something needs the space. |
<!-- registry-table:end -->

## Reading a row

* **Cadence** is the value the file actually contains, in backticks, plus a
  plain reading. The registry test compares it to the file, so a changed cron
  cannot leave this table describing the old schedule.
* **Owner** names who acts on a red run, not who wrote the check. `operator`
  means the action lands on the host (install, deploy, DBA, physical), which is
  the user, not an agent.
* **If this job dies** is the point of the column. A check that cannot say what
  goes unseen without it is not ready to be scheduled.
