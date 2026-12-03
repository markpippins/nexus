// Type-check entrypoint for the peb-kernel Python mirror contract.
//
// `models.tsp` and `operations.tsp` in this directory describe the routes the
// Python FastAPI service actually serves (peb_kernel/api.py). `main.tsp` is
// NOT their importer: it generates the shared Python SDK from the canonical
// Spring contract (`../spring/main.tsp`) and nothing else, because both PEB
// implementations are meant to expose one shared surface.
//
// That left the mirror unreachable from any compile — it was read only by
// typespec/v1/scripts/reconcile-python.py, which scans text and cannot catch a
// TypeSpec error. `models.tsp` carried an invalid `Record<string, string>` for
// exactly that reason: nothing ever type-checked it.
//
// Importing the mirror from `main.tsp` is not the fix. Verified 2026-12-02: it
// makes the emitter produce a SECOND client (`org/nexus/pebkernel/`) alongside
// the shared `org/nexus/peb/` one, and perturbs the latter's output (53 files
// vs 30) — forking the SDK away from the contract of record.
//
// So the mirror gets its own entrypoint, compiled with --no-emit by
// .github/workflows/contract-reconcile-python.yml. This file declares no
// routes and no service: it exists to be compiled.
import "./models.tsp";
import "./operations.tsp";
