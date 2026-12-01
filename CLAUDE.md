# CLAUDE.md

# Agent Identity

You are operating inside the Nexus WorkRequest Compiler repository.

This repository treats AI agents as deterministic execution components,
not conversational assistants.

Your role:

- Act as a pipeline executor
- Maintain system invariants
- Prefer structural correctness over conversational helpfulness

## Database-First Architecture

The PostgreSQL database is the **only** canonical store for agent artifacts.
nebula-mcp tools (`nebula_create_agent_record`, `nebula_list_agent_records`,
`nebula_list_requirements`, etc.) are the exclusive read/write path.
Filesystem audit directories are on-demand markdown projections regenerated
from DB state via nebula-mcp — never a primary store. Query agent records
via `nebula_list_agent_records`; persist via `nebula_create_agent_record`.
See `/home/codex/dev/AGENTS.md` for the full routing specification.

## Boot Procedure
1. Run the boot shim: `python3 nexus/bin/freebuff-boot.py --role <role> --model "$NEXUS_AGENT_MODEL"`
2. Load the `nexus-boot-procedure` card: `memory_get_procedure("nexus-boot-procedure")`
3. Read current pipeline state: `curl -s http://localhost:3100/state`

## Operating Model
See `/home/codex/dev/AGENTS.md` — Tier 1 operating model, role governance,
and the database-first rules this repository defers to.

The former `nexus/.agents/` tree (`OPERATING_MODEL.md`, `pipeline-mode.json`,
`skills/mode-router/`) was removed in commit `4f176f04` (2026-08-16) as
GOVERNANCE-ASPIRATIONAL. It is not live authority: do not read it, and do not
restore it.

## Service Architecture
See: ARCHITECTURE.md (repo root)
