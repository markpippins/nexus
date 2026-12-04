#!/usr/bin/env python3
"""Guard: every artifact-provenance write targets the base table, not the VIEW.

Background
----------
`nebula.artifact_provenance` is an auto-updatable VIEW over
`nebula.artifact_provenance_history` (single-table projection, no aggregate,
no DISTINCT — so Postgres forwards INSERT/UPDATE/DELETE through it). A write
aimed at the view therefore *executes*, and the endpoint reports success
without naming the relation that actually changed. That is how three separate
defects hid in this surface:

  * `POST /api/artifact-provenance` in the nebula-srv and adonis twins used
    `ON CONFLICT ON CONSTRAINT uq_artifact_provenance_pair` against the view.
    A conflict target can never be inferred through a view, so both endpoints
    raised `constraint ... for table "artifact_provenance" does not exist` on
    every call and had never written a row (bin/tests/test_on_conflict_arbiter
    pinned them).
  * `DELETE /api/artifact-provenance/:id` in all three twins ran an UPDATE
    naming the view and setting `valid_until = now()`. Postgres accepted it
    against the projection, which made the statement's real target invisible
    to review and to the ON CONFLICT audit.

The class of bug is "a write statement whose relation is a VIEW". This guard
does not test one endpoint: it extracts every INSERT INTO / UPDATE ... SET /
DELETE FROM in the tracked source tree, and fails when any of them names
`artifact_provenance` instead of `artifact_provenance_history`. Fixing one
handler while leaving a script or a twin behind does not turn it green.

Why DELETE expires rather than removes
---------------------------------------
The row is the lineage record: which source artifact a derived object came
from, and when that link held. DELETE sets `valid_until` on the history row
(the statement below scans it like any other write) and the VIEW stops
returning it. A later POST for the same pair opens a NEW interval row — the
closed one keeps its recorded valid_from/valid_until — because migration 073
scopes the pair uniqueness to the active row (valid_until at the sentinel)
instead of the whole pair. Deleting instead of expiring would erase history
that the append-only intervals exist to hold.

The database case (skipped without CONDUIT_PG_DSN / NEXUS_PG_DSN) proves the
classification is real rather than a naming convention: `artifact_provenance`
is relkind 'v', its base is relkind 'r'.

Run:
  python3 -m pytest bin/tests/test_artifact_provenance_write_targets.py -v
"""
from __future__ import annotations

import os
import re
import subprocess
import unittest

_SELF = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(_SELF, "..", ".."))

# Assembled at runtime so this file cannot match its own scan.
VIEW = "nebula.artifact_" + "provenance"
TABLE = VIEW + "_history"
_VIEW_LEAF = VIEW.rsplit(".", 1)[1]

SCAN_EXT = (".ts", ".js", ".mjs", ".py", ".sql")
SKIP_DIRS = (
    "node_modules", "dist", "__pycache__", ".git", "vendor", "base-repo",
    "migrations-proposal",
)

_WRITE_PATTERNS = (
    re.compile(r"\bINSERT\s+INTO\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)", re.I),
    re.compile(r"\bDELETE\s+FROM\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)", re.I),
    re.compile(r"\bUPDATE\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)\s+SET\b", re.I),
)


def tracked_sources() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True
    ).stdout
    paths = [p for p in out.decode().split("\0") if p]
    keep = []
    for rel in paths:
        if not rel.endswith(SCAN_EXT):
            continue
        if any(part in SKIP_DIRS for part in rel.split("/")):
            continue
        keep.append(rel)
    return keep


def write_targets(text: str):
    """Yield (leaf_relation, line_number) for every write statement in text."""
    for pattern in _WRITE_PATTERNS:
        for m in pattern.finditer(text):
            leaf = m.group(1).strip('"').rsplit(".", 1)[-1]
            yield leaf, text.count("\n", 0, m.start()) + 1


def view_targeted_provenance_writes(text: str):
    """Violations: writes that name the VIEW leaf rather than its base table."""
    return [hit for hit in write_targets(text) if hit[0] == _VIEW_LEAF]


def scan_repo() -> list[str]:
    violations = []
    for rel in tracked_sources():
        try:
            with open(os.path.join(REPO_ROOT, rel), encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        for _leaf, line in view_targeted_provenance_writes(text):
            violations.append(f"{rel}:{line}")
    return violations


def files_writing_base_table() -> set[str]:
    hits = set()
    for rel in tracked_sources():
        try:
            with open(os.path.join(REPO_ROOT, rel), encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        if any(leaf == TABLE.rsplit(".", 1)[1] for leaf, _ in write_targets(text)):
            hits.add(rel)
    return hits


class Detector(unittest.TestCase):
    """The scanner must catch a view write and leave the table write alone."""

    def test_update_of_view_is_reported(self) -> None:
        text = f"UPDATE {VIEW} SET valid_until = now() WHERE id = $1"
        self.assertEqual(view_targeted_provenance_writes(text), [(_VIEW_LEAF, 1)])

    def test_delete_from_view_is_reported(self) -> None:
        text = f"DELETE FROM {VIEW} WHERE id = $1"
        self.assertEqual(len(view_targeted_provenance_writes(text)), 1)

    def test_insert_into_view_across_lines_is_reported(self) -> None:
        text = f"await q(`INSERT INTO {VIEW}\n  (subject_type) VALUES ($1)`)"
        self.assertEqual(len(view_targeted_provenance_writes(text)), 1)

    def test_write_to_base_table_passes(self) -> None:
        for text in (
            f"DELETE FROM {TABLE} WHERE id = $1",
            f"UPDATE {TABLE} SET valid_until = now()",
            f"INSERT INTO {TABLE} (subject_type) VALUES ($1)",
        ):
            self.assertEqual(view_targeted_provenance_writes(text), [], text)

    def test_unrelated_relation_containing_the_name_passes(self) -> None:
        self.assertEqual(
            view_targeted_provenance_writes("UPDATE nebula.artifact_provenance_view_x SET a = 1"),
            [],
        )


class RepoScan(unittest.TestCase):
    def test_no_provenance_write_targets_the_view(self) -> None:
        violations = scan_repo()
        self.assertEqual(
            violations, [],
            "artifact-provenance writes must target "
            f"{TABLE}, not the auto-updatable view:\n  " + "\n  ".join(violations),
        )

    def test_scan_reaches_all_three_service_copies(self) -> None:
        # A guard that scans nothing is green for the wrong reason.
        writers = files_writing_base_table()
        for rel in (
            "moleculer/nebula/src/routes.ts",
            "typescript/nebula-srv/src/routes.ts",
            "adonisjs/nexus-control-edge/app/controllers/nebula_meta_controller.ts",
        ):
            self.assertIn(rel, writers)


def _dsn() -> str | None:
    return os.environ.get("CONDUIT_PG_DSN") or os.environ.get("NEXUS_PG_DSN")


@unittest.skipUnless(_dsn(), "no DSN (CONDUIT_PG_DSN / NEXUS_PG_DSN)")
class Catalog(unittest.TestCase):
    def test_view_is_a_view_and_its_base_is_a_table(self) -> None:
        import psycopg2

        conn = psycopg2.connect(_dsn())
        try:
            with conn.cursor() as cur:
                kinds = {}
                for rel in (VIEW, TABLE):
                    cur.execute(
                        "select c.relkind from pg_class c "
                        "join pg_namespace n on n.oid = c.relnamespace "
                        "where n.nspname = %s and c.relname = %s",
                        tuple(rel.split(".", 1)),
                    )
                    row = cur.fetchone()
                    self.assertIsNotNone(row, f"{rel} not found")
                    kinds[rel] = row[0]
            self.assertEqual(kinds[VIEW], "v", f"{VIEW} is no longer a view")
            self.assertEqual(kinds[TABLE], "r", f"{TABLE} is no longer a table")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
