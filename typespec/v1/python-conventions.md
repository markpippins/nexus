# Python → TypeSpec Conventions

Conventions for reverse-engineering `python/` services into TypeSpec
contracts (parallel to `typescript-conventions.md`). These are the rules the
`scripts/reconcile-python.py` reconciler enforces.

## Goal

For every Python service under `python/`, produce a TypeSpec contract that
covers its full HTTP route surface (REST services) or MCP tool catalog
(MCP servers). The reconciler mechanically diffs the two and exits 0 only
when coverage is complete — either modeled, or recorded as an explicit
unmodeled-by-design exception (see [Unmodeled by design](#unmodeled-by-design)).

## Directory layout

```
typespec/v1/<service>/python/
  operations.tsp    # route/tool operations (scanned by the reconciler)
  models.tsp        # request/response models (must contain no route/verb decorators)
  main.tsp          # imports models + operations, declares the @service
```

`<service>` is a directory-derived name under `python/`, e.g. `conduit-kernel`
(`python/conduit/app`), `fs-crawler` (`python/fs/fs-crawler`), `losm-host`
(`python/vision/losm-host`), `tackle-mcp` (`python/tackle`). Nested source trees collapse to a single hyphenated service
name; see `python-services.md` for the authoritative mapping.

## REST services

- **One op per route.** Every declared route gets a single operation.
- **Flat full-path `@route` decorators.** Put the complete path in one
  `@route("<path>")`; do NOT nest an interface-level route plus a relative
  operation route.
- **Verb decorator** (`@get` / `@post` / `@put` / `@patch` / `@delete` /
  `@head` / `@options`) on the line immediately after (or same line as) the
  `@route`.
- **Path params:** FastAPI `{id}` maps to TypeSpec `{id}` with `@path id: string`.
- **Query params:** `@query sender?: string` for optional `?sender=`.
- **Body:** `@body` on the request parameter.

Example:

```typespec
@route("/api/work-requests/{wr_id}")
@get
op getWorkRequest(@path wr_id: string): WorkRequestResponse | ErrorResponse;
```

### Framework-specific extraction

- **`framework: "fastapi"`** (default) — routes are read from
  `@app.<verb>("...")` and `@router.<verb>("...")` decorators. `APIRouter(prefix=...)`
  and `app.include_router(router, prefix=...)` are resolved so the full path is
  recovered (router prefix + include prefix + route path).
- **`framework: "httpserver"`** — routes are read from `http.server`
  (`BaseHTTPRequestHandler`) dispatch: `parsed.path == "/x"` and
  `parsed.path.startswith("/x/")` guards inside `do_GET` / `do_POST`. A
  `startswith("/x/")` guard maps to `/x/{param}`. The handler method
  (`do_GET` / `do_POST`) determines the verb.
- **`framework: "mcp"`** — MCP tools (`@mcp.tool()` + the decorated `def`)
  become operations under `/tools/<tool-name>`.

## MCP servers

Each MCP tool becomes an operation:

```typespec
@route("/tools/<tool-name>")
@post
op <tool-name>(...): ...;
```

`<tool-name>` is the decorated function name following `@mcp.tool()` in the
source (the FastMCP default — the tool name is the function name).

## The manifest is authoritative

`scripts/reconcile-python.py` contains the `MANIFEST` list of services
(`rest` or `mcp`). A service in the manifest with no
`typespec/v1/<service>/python/` directory is reported as `UNMODELED` (not an
error) until its contract exists.

## Unmodeled by design

Some services serve routes their contract deliberately does not model: a
legacy alias that a later router shadows, or a surface behind a feature flag
that is off in production. Writing operations for those would enshrine
surface nobody publishes, and a reconciler that only passes once they are
written is a gate people switch off.

Those routes go in `UNMODELED_BY_DESIGN` in `scripts/reconcile-python.py`,
keyed by service and then by canonical `METHOD /path` (path params collapsed
to `{}`), with a **per-route reason**. Allowlisted routes are counted as
covered and listed in the report's `ALLOW` column.

The list is exact-match and self-policing: an entry that no longer matches a
real gap is reported as `STALE-ALLOW` and fails the run. So an exemption
cannot outlive the surface it describes, and a route cannot be exempted by a
near-miss key. Adding a service to the allowlist to make the gate green
without a reason is a coverage regression, not a fix.

The size of each service's exemption set is also pinned, in `ALLOWLIST_CAP`
in the same script. `STALE-ALLOW` proves every entry describes a real gap; it
cannot notice the set getting larger, so a newly failing route could be
exempted with a plausible reason while the gate stayed green. Any change in
the number of live exemptions — one added, or one whose route stopped being a
gap — is a `CAP-DRIFT` failure until the pin is bumped in the same commit.
Growing the allowlist therefore always shows up as a deliberate diff in two
places. An allowlist key naming no manifest service is an `ORPHAN-ALLOW`
failure, so a typo cannot sit there pretending to be a decision.

## Shared models

`nats-envelope` is a shared model-only contract (`models.tsp` only, no
`operations.tsp`): the `CanonicalEnvelope` + `Classification` used by the
NATS-backed daemons (`cascade`, `voyager`, `voyager-adapter`). It has no HTTP
surface, so it is NOT in the reconciler manifest; it is imported by name from
other contracts as needed.

## Verification

```bash
# single service (nonzero exit on gaps — gates CI)
python3 typespec/v1/scripts/reconcile-python.py --service timeclock

# full report
python3 typespec/v1/scripts/reconcile-python.py
```

Exit 0 with `COVERAGE COMPLETE` means every declared route/tool has a matching
contract operation, or a recorded unmodeled-by-design exception. Exit 1 means
MISSING, EXTRA, `STALE-ALLOW` (an exemption matching nothing), or NO-SOURCE.

Both run in CI as `contract-reconcile-python.yml`: the reconciler (plus its own
unit tests) on every change to `python/**` or `typespec/v1/**`, and a
`tsp compile --no-emit` of the python contracts beside it. The compile half
exists because the reconciler reads contracts as TEXT — a contract that does
not parse is still "covered", which is how `peb-kernel/python/models.tsp`
carried an invalid `Record<string, string>` unnoticed.

Contracts a service does not generate an SDK from need their own entrypoint to
be type-checked. `peb-kernel/python/mirror.tsp` is that entrypoint: it imports
the mirror's `models.tsp` + `operations.tsp` only. Do NOT make
`python/main.tsp` import them — `main.tsp` generates the shared SDK from
`../spring/main.tsp`, and importing the mirror makes the emitter produce a
second client (`org/nexus/pebkernel/`) and perturb the shared one.

## Naming

Each contract uses namespace `org.nexus.<service>` (dashes removed), e.g.
`org.nexus.conduitkernel`. Models carry `@doc` summaries; `@format("uuid")`,
`utcDateTime`, and `unknown` are used where the source types warrant.
