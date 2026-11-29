#!/usr/bin/env python3
"""Run every guard in bin/tests/ that is not explicitly excluded.

Why this exists: as of 2026-09-28, 38 of the 76 guards in bin/tests/ were
referenced by no workflow and no Makefile target. The Makefile enumerated tests
one per line, so a new guard was ungated by default and silent about it. Under
R8 ("the code has tests and the tests are passing") that made the merge
condition author-asserted for half the suite -- and it hid a real defect:
two migrations both claiming version V194 on origin/main.

The fix is the Tier-1 extraction ruled in 7d6eee39: **discover the guards, do
not enumerate them.** This runner walks bin/tests/test_*.py. Anything it skips
must be named in bin/tests-ci-manifest.json with a reason, an owner, and the
thing tracking the debt. There is no third option -- a guard cannot be silently
ungated, and an exclusion cannot outlive the failure that justified it.

Tiers: a guard that needs a dependency the bare job does not have (a database)
is listed in the manifest's `tiers.db` instead of `excluded`, and runs in the
job that provides that dependency (`python3 bin/run_bin_tests.py --tier db`).
Tiered means it RUNS -- there, and only there. See
bin/tests/test_bin_tier_declaration.py, which fails if a workflow names a tier
the manifest does not declare.

Mixed guards take `also_in_tiers` instead. `tiers` is EXCLUSIVE membership: it
is right for a guard whose every test needs the dependency, and wrong for one
that is mostly hermetic with a single database case. Making those exclusive
would delete their structural checks from the bare job, which is where a
parser or contract regression should fail first; leaving them hermetic-only
leaves the database case skipped everywhere, so nobody runs it at all. A guard
listed in `also_in_tiers.db` therefore runs in the DEFAULT tier and in the db
tier: the bare job keeps its hermetic checks, the db job executes the case
that needs a database.

A tier boundary is an ENVIRONMENT, not just a file list. Several guards decide
at import time whether to touch a database by reading CONDUIT_PG_DSN /
NEXUS_PG_DSN, so whatever the developer's shell had exported silently changed
what the hermetic tier WAS: after `eval "$(bin/ci/local-pg-env.sh)"` the same
commit ran their DB cases against a scratch database that lacks the relations
they pin, and turned red with no code change at all. An environment variable
must not be able to do that. The default tier therefore runs with every
database-target variable stripped -- DB_TIER_ENV_VARS below -- and only
`--tier db` sees them. bin/tests/test_hermetic_dsn_isolation.py proves both
halves: a leaked DSN changes nothing in the hermetic tier, and the db tier
still receives it.

Exit codes:
  0  every discovered guard ran and passed
  1  at least one guard failed
  2  the manifest is itself invalid (stale/undocumented exclusion, unknown/
     empty tier, tier member that is not a file)

Guards are executed with `python3 -m pytest`, never as bare scripts, and a
guard pytest collects 0 tests from is reported EMPTY (a failure). A guard that
runs zero tests must never be counted as a pass -- see Decision 4.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
TESTS = REPO / "bin" / "tests"
MANIFEST = REPO / "bin" / "tests-ci-manifest.json"
PER_GUARD_TIMEOUT = int(os.environ.get("BIN_TEST_TIMEOUT", "180"))

# Everything that names a database, or the credentials to reach one. The
# hermetic tier is defined as a run with NO database target, so these are
# removed from its guard environment rather than trusted to be unset. The db
# tier is the one job that is supposed to see them, and it keeps them.
#
# This is a boundary, not a convenience: a guard that silently borrows the
# developer's database is not hermetic, and its verdict then depends on state
# no commit records. Stripping is observable -- main() says which variables it
# removed -- so a DB case that stops running is visible instead of mysterious.
DB_TIER_ENV_VARS = (
    "CONDUIT_PG_DSN",
    "NEXUS_PG_DSN",
    "PGHOST",
    "PGPORT",
    "PGUSER",
    "PGPASSWORD",
    "PGDATABASE",
    "PGCONNECT_TIMEOUT",
    "GUARD_PGDATABASE",
)


def guard_env(tier: str | None,
              base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment one guard (and its collection pass) runs with.

    A CI runner has no ambient PYTHONPATH. Guards that pass only because
    something exported one are not passing; scrub it so that is visible.

    `tier` is the tier being run, or None for the default (hermetic) tier. Only
    the db tier is allowed to inherit a database target.
    """
    env = dict(os.environ if base is None else base)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if tier is None:
        for name in DB_TIER_ENV_VARS:
            env.pop(name, None)
    return env


def discovered() -> list[pathlib.Path]:
    return sorted(TESTS.glob("test_*.py"))


def load_manifest() -> dict:
    if not MANIFEST.is_file():
        sys.exit(f"manifest missing: {MANIFEST}")
    return json.loads(MANIFEST.read_text())


def run_one(guard: pathlib.Path, tier: str | None) -> tuple[int, str, float]:
    env = guard_env(tier)
    t0 = time.time()
    try:
        # Run through pytest, NOT as a bare script. A pytest-style guard has no
        # __main__ block, so `python3 guard.py` defines the test functions,
        # executes nothing, and exits 0 -- a vacuous pass. That is how 25 of 79
        # guards were reported PASS while running zero tests, and it is the
        # failure mode Decision 4 names: a check that does not check the thing
        # is worse than no check, because it is counted as evidence.
        r = subprocess.run(
            [sys.executable, "-m", "pytest", str(guard), "-q",
             "-p", "no:cacheprovider", "-x"],
            capture_output=True, text=True, timeout=PER_GUARD_TIMEOUT,
            cwd=REPO, env=env,
        )
        return r.returncode, (r.stdout + r.stderr), time.time() - t0
    except subprocess.TimeoutExpired:
        return -9, f"TIMEOUT >{PER_GUARD_TIMEOUT}s", time.time() - t0


def collected(guard: pathlib.Path, tier: str | None) -> int:
    """How many tests pytest actually finds in a guard. 0 == it would run nothing."""
    # Same environment as the run itself: collection is where a guard decides
    # whether its DB case is collected at all, so the two must agree.
    env = guard_env(tier)
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pytest", str(guard), "--collect-only", "-q",
             "-p", "no:cacheprovider"],
            capture_output=True, text=True, timeout=PER_GUARD_TIMEOUT,
            cwd=REPO, env=env,
        )
    except subprocess.TimeoutExpired:
        return -1
    for line in reversed(r.stdout.splitlines()):
        parts = line.split()
        if parts and parts[0].isdigit() and ("test" in line or "error" in line):
            return int(parts[0])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the bin/tests guards.")
    ap.add_argument(
        "--tier",
        default=None,
        help="Run ONLY the guards in this manifest tier (e.g. `db`). Omit to run the "
             "default tier, which is every guard NOT assigned to any tier.",
    )
    args = ap.parse_args()

    guards = discovered()
    if not guards:
        sys.exit("no guards discovered -- the walk is broken, not the suite")

    manifest = load_manifest()
    excluded = manifest.get("excluded", {})
    tiers = manifest.get("tiers", {})

    # A stale exclusion is a lie: it claims a debt that no longer exists, and it
    # would keep a now-passing guard out of CI forever.
    stale = [n for n in excluded if not (TESTS / n).is_file()]
    if stale:
        print("MANIFEST INVALID — exclusions for guards that no longer exist:",
              file=sys.stderr)
        for n in stale:
            print(f"  {n}", file=sys.stderr)
        print("  remove these entries; the suite shrank, the debt did not.",
              file=sys.stderr)
        return 2

    # ── Tier membership ──────────────────────────────────────────────────────
    # A tiered guard is run by exactly ONE job: the one that provides its
    # dependency. The default job therefore excludes every tiered guard, not just
    # the `excluded` ones -- otherwise a DB guard would run a second time in the
    # no-DB job and fail closed there for the wrong reason.
    #
    # This block was LOST in the merge of df6eff7db: .github/workflows/bin-tests.yml
    # kept its `guards-db` job (and its seed steps), while the runner here lost
    # `--tier` and the manifest lost `tiers`. argparse never saw the flag, main()
    # ignored argv entirely, so `run_bin_tests.py --tier db` re-ran the whole
    # default suite against the seeded database and reported success -- a job that
    # provided a DB to guards that never received it. bin/tests/test_bin_tier_declaration.py
    # now fails if a workflow names a tier this manifest does not declare.
    # Only LIST values are tiers: the manifest also carries `_why` prose, and
    # iterating a string yields its CHARACTERS, which silently registered 42
    # one-character "tier members" (df6eff7db's own bug).
    tiered = {name
              for tier, members in tiers.items()
              if not tier.startswith("_") and isinstance(members, list)
              for name in members}

    # Shared membership: runs in the default tier AND in the named tier. See
    # the module docstring. Unlike `tiers`, this does not remove anything from
    # the default run.
    also_in_tiers = manifest.get("also_in_tiers", {})
    if not isinstance(also_in_tiers, dict):
        print("MANIFEST INVALID -- `also_in_tiers` must be an object of "
              "tier -> [guard]", file=sys.stderr)
        return 2
    shared: set[str] = set()
    for tier_name, members in also_in_tiers.items():
        if tier_name.startswith("_"):
            continue
        declared = [t for t in tiers if not t.startswith("_")]
        if tier_name not in declared:
            print(f"MANIFEST INVALID -- `also_in_tiers` names tier {tier_name!r}, "
                  f"which `tiers` does not declare; declared: {sorted(declared)}",
                  file=sys.stderr)
            return 2
        if not isinstance(members, list):
            print(f"MANIFEST INVALID -- `also_in_tiers.{tier_name}` must be a list",
                  file=sys.stderr)
            return 2
        for name in members:
            if not (TESTS / name).is_file():
                print(f"MANIFEST INVALID -- `also_in_tiers.{tier_name}` lists "
                      f"{name}, which is not a guard in bin/tests/", file=sys.stderr)
                return 2
            if name in excluded:
                print(f"MANIFEST INVALID -- {name} is excluded AND listed in "
                      f"`also_in_tiers.{tier_name}`; excluded means it runs "
                      f"nowhere", file=sys.stderr)
                return 2
            if name in tiered:
                print(f"MANIFEST INVALID -- {name} is in an exclusive tier AND in "
                      f"`also_in_tiers.{tier_name}`; exclusive membership already "
                      f"runs it there, and the two claims contradict",
                      file=sys.stderr)
                return 2
        shared |= set(members)

    if args.tier is not None:
        if args.tier not in tiers:
            print(f"MANIFEST INVALID -- unknown tier {args.tier!r}; "
                  f"declared tiers: {sorted(t for t in tiers if not t.startswith('_')) or 'none'}",
                  file=sys.stderr)
            return 2
        if not isinstance(tiers[args.tier], list):
            print(f"MANIFEST INVALID -- tier {args.tier!r} is not a list",
                  file=sys.stderr)
            return 2
        members = set(tiers[args.tier]) | set(also_in_tiers.get(args.tier, []))
        missing = sorted(n for n in members if not (TESTS / n).is_file())
        if missing:
            print(f"MANIFEST INVALID -- tier {args.tier!r} lists guards that do "
                  f"not exist:", file=sys.stderr)
            for n in missing:
                print(f"  {n}", file=sys.stderr)
            return 2
        if not members:
            print(f"MANIFEST INVALID -- tier {args.tier!r} is empty; an empty tier "
                  "is a silently vacuous CI job", file=sys.stderr)
            return 2
        run_set = [g for g in guards if g.name in members]
        n_shared = len(set(also_in_tiers.get(args.tier, [])))
        print(f"bin/tests: tier {args.tier!r} -- {len(run_set)} of {len(guards)} "
              f"guards selected ({len(members) - n_shared} exclusive, "
              f"{n_shared} shared)\n")
    else:
        run_set = [g for g in guards
                   if g.name not in excluded and g.name not in tiered]
        print(f"bin/tests: {len(guards)} discovered, {len(run_set)} running, "
              f"{len(excluded)} excluded, {len(tiered)} tiered, "
              f"{len(shared)} shared-tier\n")
        # Say it out loud when it matters: a DB case that silently stops running
        # looks like coverage, and the reason it stopped is not in the output.
        leaked = [n for n in DB_TIER_ENV_VARS if n in os.environ]
        if leaked:
            print(f"bin/tests: hermetic tier -- unsetting {', '.join(leaked)} "
                  f"so a leaked database target cannot change this run\n")

    failures, total, ran = [], 0.0, 0
    for g in run_set:
        n = collected(g, args.tier)
        rc, out, dt = run_one(g, args.tier)
        total += dt
        ran += max(n, 0)
        if rc == 0 and n <= 0:
            # pytest exit 5 means "collected nothing". Without this branch a
            # guard that pytest cannot see would be reported PASS forever.
            print(f"  EMPTY {g.name:52} {dt:6.1f}s  (collected 0 tests)")
            failures.append((g.name, 5,
                             "pytest collected 0 tests from this file. It is "
                             "named test_*.py but exposes nothing runnable, so "
                             "the gate would be counting it as evidence while "
                             "checking nothing. Either it is a real guard that "
                             "needs a __main__/import fix, or it does not "
                             "belong in bin/tests/."))
        elif rc == 0:
            print(f"  PASS  {g.name:52} {dt:6.1f}s  ({n} tests)")
        else:
            print(f"  FAIL  {g.name:52} {dt:6.1f}s  (rc={rc}, {n} tests)")
            failures.append((g.name, rc, out))

    # Only meaningful for the default run. In a tier run these guards are not
    # this job's business, and printing them reads like the tier skipped them.
    if excluded and args.tier is None:
        print(f"\nexcluded ({len(excluded)}) — each is a tracked debt item:")
        for name, why in sorted(excluded.items()):
            print(f"  - {name:52} {why.get('reason', '<no reason>')}")
            print(f"      owner={why.get('owner', '?')} tracked={why.get('tracked', '?')}")

    print(f"\nran {len(run_set)} guards / {ran} tests in {total:.1f}s; "
          f"{len(failures)} failed")
    if failures:
        for name, rc, out in failures:
            tail = [l for l in out.splitlines() if l.strip()][-6:]
            print(f"\n=== {name} (rc={rc}) ===\n" + "\n".join(tail), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
