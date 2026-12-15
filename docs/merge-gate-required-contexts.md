# Merge Gate: Required Contexts and How Merges Actually Refuse

**Snapshot:** `main` at `b7c11b70`, 2026-12-05. Re-derive the list before
trusting it — branch protection changes without this file.

This page exists because the two ways a merge refuses are not obvious from the
checks page, and one of them reports a message that names nothing actionable.
`gh pr merge` is also not the merge path: `bin/merge_pr.py` is.

## 1. The required contexts

Read them from the API, never from memory:

```bash
gh api repos/markpippins/nexus/branches/main/protection \
  --jq '.required_status_checks.contexts'
```

At the snapshot above: `strict: false`, `required_approving_review_count: 0`,
and eight required contexts:

| Required context | Provided by | Job |
| --- | --- | --- |
| `build` | `.github/workflows/ci.yml` | `build` |
| `conformance-verifier` | `.github/workflows/ci.yml` | `conformance-verifier` |
| `sonar` | `.github/workflows/vanadium-sonar.yml` | `sonar` |
| `mesh-register probe tests (Python 3.11)` | `.github/workflows/mesh-pytest.yml` | matrix leg 3.11 |
| `mesh-register probe tests (Python 3.13)` | `.github/workflows/mesh-pytest.yml` | matrix leg 3.13 |
| `wr-conf-006 full suite: seed vs bootstrapped schema + manifest` | `.github/workflows/seed-guard.yml` | `wr-conf-006 ...` |
| `python contracts reconcile (routes/tools <-> TypeSpec)` | `.github/workflows/contract-reconcile-python.yml` | `reconcile` |
| `python TypeSpec contracts compile` | `.github/workflows/contract-reconcile-python.yml` | `typespec-compile` |

`strict: false` means a PR head is not *required* to be rebased on current
`main`; the contexts are evaluated against the head as pushed. That is what
makes failure mode A below possible.

## 2. Failure mode A — a required context the head predates

GitHub evaluates required contexts against the PR's head commit. A context that
comes from a workflow landing on `main` *after* the branch was cut can never
report on that head, so the PR sits at "Expected — Waiting for status to be
reported" forever, and `gh pr merge` answers:

```
is not mergeable: the base branch policy prohibits the merge
```

The message names no check. Observed 2026-12-05 on PR #1102
(`projection-drift-gate`): 74 checks, all successful, `mergeStateStatus: CLEAN`,
and still unmergeable because the two `contract-reconcile-python.yml` contexts
had not existed when the branch was created.

**Remedy:** rebase onto current `main` and force-push, so the new workflow runs
on the new head. Do **not** merge with `--admin`: the missing check is a real
requirement, just one this head cannot satisfy.

```bash
git -C /home/codex/dev/nexus-worktrees/<topic> fetch origin main
git -C /home/codex/dev/nexus-worktrees/<topic> rebase origin/main
git -C /home/codex/dev/nexus-worktrees/<topic> push --force-with-lease
```

A rebase rewrites the head, which invalidates any attestation bound to the old
sha — re-attest (failure mode B's rule applies to your own rebase too).

## 3. Failure mode B — the attestation is bound to the head

`bin/merge_pr.py` gate 3 requires a `tester` attestation that

- postdates the head commit,
- cites CI run IDs that verify as `success` **at that head**,
- states the rollup size it read, matching the live rollup
  (`Rollup at <head8>: <N> checks, all success`),
- carries `policy:attestation/v2` + `verdict:approved` + `status:done` +
  `head:<sha>`.

Any push after attestation invalidates it, including a rebase you did yourself.
`gh pr merge` performs none of these checks; use the wrapper:

```bash
python3 bin/merge_pr.py <PR> --merge
```

## 4. Why one advisory becomes several PRs

`.github/dependabot.yml` is security-only (`open-pull-requests-limit: 0`) and
groups security updates **per manifest directory**. Dependency updates are
per-directory by construction, so a single advisory affecting a package vendored
by several workspaces produces one PR per workspace, each needing its own
verification, attestation and merge. There is no umbrella PR to merge.

Observed 2026-12-05, `minimatch` 11.0.9 → 11.0.10:

| PR | Workspace | Files | Merged as |
| --- | --- | --- | --- |
| #1137 | `adonisjs/nexus-control-edge` | `package-lock.json` only | `c8772f2d` |
| #1138 | `moleculer/nexus-broker` | `package-lock.json` only | `b7c11b70` |

A green `main` after the first merge does not mean the advisory is closed —
check `gh pr list --state open` again, and expect the same advisory to reappear
as a new PR for the next workspace. Counts in that file are additive by design;
an advisory spanning N workspaces is N merges.

## Related

- `bin/merge_pr.py` — the gate (open/ready → all checks green → attestation)
- `docs/attestation-request-prompt.md` — the attestation request template
- `docs/sonar-new-code-hotspot-review.md` — what to do when `sonar` is the red one
