#!/usr/bin/env python3
"""DB-tier tests for bin/check-migration-ledger.py.

Uses a throwaway database and a temporary fixture SQL directory so the
positive and negative behaviors are tested without depending on live data:

  * clean ledger + matching objects -> PASS;
  * missing ledger row -> FAIL;
  * ledger row for a missing file -> FAIL;
  * altered function body / dropped view -> FAIL with object name;
  * replay rollback leaves a tampered object untouched;
  * real repo corpus discovers V235–V240 and the retro-ledger SQL covers them.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "bin" / "check-migration-ledger.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from host_tool_guard import skip_unless_host_tools  # noqa: E402

pytestmark = skip_unless_host_tools(
    "createdb", "dropdb", "psql", doing="these tests create a throwaway database"
)

ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
    "PGPASSWORD": os.environ.get("PGPASSWORD", "pgpass"),
}
PSQL = ("psql", "-w")

V235_SQL = """-- fixture V235
BEGIN;
CREATE TABLE IF NOT EXISTS resolution.fixture_item (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    label text NOT NULL
);
CREATE OR REPLACE FUNCTION resolution.fixture_label(p_id uuid)
RETURNS text LANGUAGE sql AS $$
    SELECT label FROM resolution.fixture_item WHERE id = p_id;
$$;
COMMIT;
"""

V236_SQL = """-- fixture V236
BEGIN;
CREATE OR REPLACE VIEW resolution.fixture_item_view AS
    SELECT id, label FROM resolution.fixture_item;
COMMENT ON VIEW resolution.fixture_item_view IS 'fixture view';
COMMIT;
"""


def psql(db: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*PSQL, "-d", db, "-v", "ON_ERROR_STOP=1", "-qAtc", sql],
        env=ENV, capture_output=True, text=True, timeout=90,
    )


def apply(db: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*PSQL, "-d", db, "-v", "ON_ERROR_STOP=1", "-q"],
        input=sql, env=ENV, capture_output=True, text=True, timeout=120,
    )


def run_check(db: str, sql_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dbname", db, "--sql-dir", str(sql_dir)],
        env=ENV, capture_output=True, text=True, timeout=180,
    )


@pytest.fixture
def fixture_db():
    name = f"mig_ledger_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    try:
        seed = apply(
            name,
            "CREATE SCHEMA resolution;\n"
            "CREATE TABLE resolution.migration_ledger (\n"
            "  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),\n"
            "  schema_name text NOT NULL,\n"
            "  migration_label text NOT NULL,\n"
            "  description text,\n"
            "  applied_by text NOT NULL DEFAULT CURRENT_USER,\n"
            "  applied_at timestamptz NOT NULL DEFAULT now(),\n"
            "  UNIQUE (schema_name, migration_label)\n"
            ");\n",
        )
        assert seed.returncode == 0, seed.stderr
        with tempfile.TemporaryDirectory() as tmp:
            sql_dir = Path(tmp)
            (sql_dir / "V235__fixture_item.sql").write_text(V235_SQL, encoding="utf-8")
            (sql_dir / "V236__fixture_view.sql").write_text(V236_SQL, encoding="utf-8")
            for sql in (V235_SQL, V236_SQL):
                result = apply(name, sql)
                assert result.returncode == 0, result.stderr
            ledger = apply(
                name,
                "INSERT INTO resolution.migration_ledger "
                "(schema_name, migration_label) VALUES "
                "('sql', 'V235__fixture_item'), "
                "('sql', 'V236__fixture_view');\n",
            )
            assert ledger.returncode == 0, ledger.stderr
            yield name, sql_dir
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def test_clean_database_and_ledger_pass(fixture_db):
    db, sql_dir = fixture_db
    result = run_check(db, sql_dir)
    assert result.returncode == 0, result.stderr
    assert "PASS" in result.stdout
    assert "2 ledger row(s) present" in result.stdout


def test_missing_ledger_row_fails(fixture_db):
    db, sql_dir = fixture_db
    assert psql(
        db,
        "DELETE FROM resolution.migration_ledger "
        "WHERE migration_label = 'V236__fixture_view';",
    ).returncode == 0
    result = run_check(db, sql_dir)
    assert result.returncode == 1
    assert "MISSING_LEDGER_ROW V236__fixture_view" in result.stderr


def test_extra_ledger_row_for_missing_file_fails(fixture_db):
    db, sql_dir = fixture_db
    assert psql(
        db,
        "INSERT INTO resolution.migration_ledger "
        "(schema_name, migration_label) VALUES ('sql', 'V237__not_a_file');",
    ).returncode == 0
    result = run_check(db, sql_dir)
    assert result.returncode == 1
    assert "EXTRA_LEDGER_ROW V237__not_a_file" in result.stderr


def test_altered_function_fails_and_replay_rolls_back(fixture_db):
    db, sql_dir = fixture_db
    assert psql(
        db,
        "CREATE OR REPLACE FUNCTION resolution.fixture_label(p_id uuid) "
        "RETURNS text LANGUAGE sql AS $$ SELECT label || '-drift' "
        "FROM resolution.fixture_item WHERE id = p_id; $$;",
    ).returncode == 0
    result = run_check(db, sql_dir)
    assert result.returncode == 1
    assert "CHANGED|function:resolution.fixture_label(p_id uuid" in result.stderr
    # The check must not commit its replay: the tampered body is still there.
    body = psql(
        db,
        "SELECT prosrc FROM pg_proc p JOIN pg_namespace n "
        "ON n.oid = p.pronamespace WHERE n.nspname = 'resolution' "
        "AND p.proname = 'fixture_label';",
    )
    assert body.returncode == 0
    assert "-drift" in body.stdout


def test_dropped_view_fails(fixture_db):
    db, sql_dir = fixture_db
    assert psql(db, "DROP VIEW resolution.fixture_item_view;").returncode == 0
    result = run_check(db, sql_dir)
    assert result.returncode == 1
    assert "ADDED|view:resolution.fixture_item_view" in result.stderr


def test_comment_mismatch_fails(fixture_db):
    db, sql_dir = fixture_db
    assert psql(
        db,
        "COMMENT ON VIEW resolution.fixture_item_view IS 'changed';",
    ).returncode == 0
    result = run_check(db, sql_dir)
    assert result.returncode == 1
    assert "CHANGED|relation:resolution.fixture_item_view" in result.stderr


def test_real_corpus_and_retro_ledger_cover_v235_v240():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_migration_ledger", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    files = module.migration_files(REPO_ROOT / "sql", 235)
    version_set = {f.name.split("__", 1)[0] for f in files}
    assert {"V235", "V236", "V237", "V238", "V239", "V240"} <= version_set
    retro = (REPO_ROOT / "sql" / "migration_ledger_retro_V235_V240.sql").read_text(
        encoding="utf-8"
    )
    for f in files:
        if f.name.split("__", 1)[0] in {"V235", "V236", "V237", "V238", "V239", "V240"}:
            assert f"'{f.stem}'" in retro, f"retro ledger missing {f.stem}"
