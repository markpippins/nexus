#!/usr/bin/env python3
"""Guard: a leaked database target cannot change what the hermetic tier proves.

Why this exists
---------------
Several guards in bin/tests/ decide at import or run time whether to touch a
database by reading CONDUIT_PG_DSN / NEXUS_PG_DSN from the ambient
environment. In CI that is stable: the bare `guards` job exports no DSN, so
their DB cases skip. On a developer machine it is not. `eval
"$(bin/ci/local-pg-env.sh)"` exports CONDUIT_PG_DSN and NEXUS_PG_DSN pointing
at the scratch database, and then the SAME COMMIT reruns the hermetic tier as a
half-DB run: test_on_conflict_arbiter's `NoNewBrokenClauses` connects, finds
none of the relations its KNOWN_BROKEN set pins (the scratch database is seeded
from ci-bootstrap, not the live cluster), reports every pin as stale, and goes
red. Nothing in the diff explains it, and `--tier db` is not even the tier
being run.

That is the defect this guard closes: the hermetic tier's verdict must be a
function of the tree, not of the shell that invoked it. bin/run_bin_tests.py
now strips DB_TIER_ENV_VARS for every tier except `db`; this guard proves the
behaviour end-to-end rather than restating the implementation:

1. **Leaked DSN changes nothing.** A probe guard that fails if any database
   variable is visible is run through a real copy of `bin/run_bin_tests.py`
   with hostile DSNs exported. The runner must pass it, and must SAY it
   unset them.
2. **That probe is not vacuous.** The same probe, run directly under the same
   hostile environment, must FAIL. Without this, a probe that forgot to check
   anything would also "prove" isolation.
3. **The db tier still gets its database.** `--tier db` must hand the probe
   the exact DSN the environment carried, or the tier that exists to run DB
   guards would stop being able to.
4. **The strip list covers what guards actually read.** Every database
   variable name a guard reads from os.environ must be in DB_TIER_ENV_VARS, so
   a guard added later cannot quietly reintroduce the leak.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import textwrap

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
RUNNER = REPO / "bin" / "run_bin_tests.py"
GUARDS = REPO / "bin" / "tests"

# The names a guard would use to reach a database. `PGIE_TEST_*` is deliberately
# not here: those are a guard's own fixture knobs, not a target it inherits.
_DB_NAME = re.compile(
    r"os\.environ(?:\.get\(|\[)\s*[\"']"
    r"(CONDUIT_PG_DSN|NEXUS_PG_DSN|PGHOST|PGPORT|PGUSER|PGPASSWORD|"
    r"PGDATABASE|PGCONNECT_TIMEOUT|GUARD_PGDATABASE)[\"']"
)

HOSTILE = {
    "CONDUIT_PG_DSN": "postgresql://pguser:pgpass@127.0.0.1:5432/nexus_guards",
    "NEXUS_PG_DSN": "postgresql://pguser:pgpass@127.0.0.1:5432/nexus_guards",
    "PGHOST": "127.0.0.1",
    "PGPORT": "5432",
    "PGUSER": "pguser",
    "PGPASSWORD": "pgpass",
    "PGDATABASE": "nexus_guards",
    "PGCONNECT_TIMEOUT": "3",
    "GUARD_PGDATABASE": "nexus_guards",
}


def _runner_module():
    spec = importlib.util.spec_from_file_location("_run_bin_tests_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _sandbox(tmp_path: pathlib.Path, *, strip_names: list[str]) -> pathlib.Path:
    """A miniature repo: the real runner, a manifest, and two probe guards."""
    root = tmp_path / "sandbox"
    (root / "bin" / "tests").mkdir(parents=True)
    shutil.copy2(RUNNER, root / "bin" / "run_bin_tests.py")
    (root / "bin" / "tests-ci-manifest.json").write_text(json.dumps({
        "excluded": {},
        "tiers": {"db": ["test_probe_db_tier.py"],
                  "_why": "sandbox: one probe proves the db tier keeps its DSN"},
    }))

    names = json.dumps(strip_names)
    (root / "bin" / "tests" / "test_probe_hermetic.py").write_text(textwrap.dedent(f"""
        import os
        NAMES = {names}

        def test_no_database_target_is_visible():
            visible = [n for n in NAMES if n in os.environ]
            assert visible == [], f"hermetic tier leaked {{visible}}"
    """))
    (root / "bin" / "tests" / "test_probe_db_tier.py").write_text(textwrap.dedent(f"""
        import os

        def test_the_db_tier_receives_the_dsn():
            assert os.environ.get("CONDUIT_PG_DSN") == {HOSTILE["CONDUIT_PG_DSN"]!r}
            assert os.environ.get("NEXUS_PG_DSN") == {HOSTILE["NEXUS_PG_DSN"]!r}
            assert "PGPASSWORD" in os.environ
    """))
    return root


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOSTILE}
    env.pop("PYTHONPATH", None)
    env.update(HOSTILE)
    return env


def _run(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(root / "bin" / "run_bin_tests.py"), *args],
        capture_output=True, text=True, cwd=root, env=_env(), timeout=180,
    )


def test_a_leaked_dsn_cannot_change_the_hermetic_tier(tmp_path):
    mod = _runner_module()
    root = _sandbox(tmp_path, strip_names=list(mod.DB_TIER_ENV_VARS))

    r = _run(root)
    assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}"
    assert "ran 1 guards / 1 tests" in r.stdout, r.stdout
    assert "0 failed" in r.stdout, r.stdout
    # The removal must be observable: a DB case that stopped running should not
    # look like silent coverage.
    assert "unsetting CONDUIT_PG_DSN" in r.stdout, r.stdout


def test_the_probe_actually_detects_a_leaked_dsn(tmp_path):
    """Negative control: without the runner, the hostile environment is visible."""
    mod = _runner_module()
    root = _sandbox(tmp_path, strip_names=list(mod.DB_TIER_ENV_VARS))
    probe = root / "bin" / "tests" / "test_probe_hermetic.py"

    r = subprocess.run(
        [sys.executable, "-m", "pytest", str(probe), "-q",
         "-p", "no:cacheprovider"],
        capture_output=True, text=True, cwd=root, env=_env(), timeout=120,
    )
    assert r.returncode != 0, (
        "the probe passed while every hostile variable was exported, so test 1 "
        f"proves nothing. stdout={r.stdout}")
    assert "hermetic tier leaked" in (r.stdout + r.stderr)


def test_the_db_tier_still_receives_its_database(tmp_path):
    mod = _runner_module()
    root = _sandbox(tmp_path, strip_names=list(mod.DB_TIER_ENV_VARS))

    r = _run(root, "--tier", "db")
    assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}"
    assert "ran 1 guards / 1 tests" in r.stdout, r.stdout
    # Stripping is a hermetic-tier boundary, not a global scrubbing of CI.
    assert "unsetting" not in r.stdout, r.stdout


def test_every_database_variable_a_guard_reads_is_stripped():
    mod = _runner_module()
    declared = set(mod.DB_TIER_ENV_VARS)
    # The DSNs the observed failure came through. If the constant ever loses
    # these, the hermetic tier is leaky again regardless of the probes above.
    assert {"CONDUIT_PG_DSN", "NEXUS_PG_DSN"} <= declared, declared

    read: dict[str, list[str]] = {}
    for guard in sorted(GUARDS.glob("test_*.py")):
        for name in _DB_NAME.findall(guard.read_text(errors="ignore")):
            read.setdefault(name, []).append(guard.name)

    unguarded = sorted(f"{name} ({', '.join(sorted(set(files)))})"
                       for name, files in read.items() if name not in declared)
    assert unguarded == [], (
        "these guards read a database variable the hermetic tier does not "
        "strip, so exporting it changes their verdict:\n  " + "\n  ".join(unguarded))
