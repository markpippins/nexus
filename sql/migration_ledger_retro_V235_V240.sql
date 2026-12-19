-- Retro-ledger entries for V235–V240.
--
-- WHY: The V235–V240 migrations were applied during the collaborative
-- WorkRequests campaign (PRs #1278, #1279, #1280, #1283, #1284, #1285) via
-- manual psql apply. Their schema objects exist on local nexus and vanadium,
-- but resolution.migration_ledger had no rows for them (it stopped at V234).
-- This companion records the entries without changing any schema object.
--
-- Applied_by='engineer'. applied_at is the ledger-entry time, not the earlier
-- apply time; each description states that the apply predates this entry.
-- Idempotent: re-running inserts nothing.

BEGIN;

INSERT INTO resolution.migration_ledger
    (schema_name, migration_label, description, applied_by)
VALUES
    ('sql', 'V235__workrequest_durable_blocking',
     'Durable blocked/failed WorkRequest outcomes and blocked_by edge creation. Applied during Campaign 2 (PR #1278, merge 2632fe5f8). Retro-ledgered after object verification; apply predates this entry.',
     'engineer'),
    ('sql', 'V236__workrequest_decision_ticket',
     'Non-Conduit decision ticket, receipt, authority record, and lookup functions. Applied during Campaign 3 (PR #1279, merge 2a7b551c8). Retro-ledgered after object verification; apply predates this entry.',
     'engineer'),
    ('sql', 'V237__workrequest_revision_refinement',
     'Authorized revision-aware refinement: revision/evidence tables, edge vocabulary, and grooming functions. Applied during Campaign 4 (PR #1280, merge 9cdf2d3d1). Retro-ledgered after object verification; apply predates this entry.',
     'engineer'),
    ('sql', 'V238__workrequest_admission_governor',
     'Shared concurrency admission governor: admission limits/events, active/check helpers, and metrics view. Applied during Campaign 5 (PR #1283, merge b89945254). Retro-ledgered after object verification; apply predates this entry.',
     'engineer'),
    ('sql', 'V239__workrequest_recursive_budgets',
     'Recursive execution budgets: lineage, limits, ledger, holds, extension, and debit functions. Applied during Campaign 6 (PR #1284, merge 39f6ea504). Retro-ledgered after object verification; apply predates this entry.',
     'engineer'),
    ('sql', 'V240__workrequest_recovery_observability',
     'Recovery event table, recovery sweep, claimant fencing, and read-only inflight/registry health views. Applied during Campaign 7 (PR #1285, merge dc05e180a) and replicated to vanadium. Retro-ledgered after object verification; apply predates this entry.',
     'engineer')
ON CONFLICT (schema_name, migration_label) DO NOTHING;

COMMIT;
