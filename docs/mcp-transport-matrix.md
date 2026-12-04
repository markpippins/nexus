# MCP Transport Matrix

Canonical reference for how each MCP server in the Nexus platform is
reached over the wire. Source of truth for Gap 2 of to-do `8e09a57f`
("MCP layer gaps") — agents should consult this instead of probing.

## Rules of thumb

1. **`POST /` is the universal JSON-RPC endpoint.** All HTTP MCP servers
   accept JSON-RPC at `POST http://localhost:<port>/`. A **REST-shaped
   `POST /tools/call`** route exists on only two of them — conduit-mcp
   (`:3100`) and the tools-aggregator (`:3210`, see its row below); on every
   other server that path 404s. Probe with an unknown tool name to tell them
   apart: the REST routes answer with a structured `TOOL_NOT_FOUND` naming the
   tool (`:3100` → 400, `:3210` → 404), while an MCP server answers Express's
   bare `Cannot POST /tools/call` (`:3113`, `:3161`, `:3400`) or a route menu
   (`:3102`, `:3137` — "Available: GET /sse, POST /messages, POST /").
2. **Two transport behaviors exist:**
   - **Stateless** — `tools/list` and `tools/call` work immediately with
     no handshake. `Content-Type: application/json` only.
   - **Sessionful (streamable HTTP)** — you must first
     `initialize`, read the `mcp-session-id` response header, then send
     all subsequent requests with `mcp-session-id` + `mcp-protocol-version: 2025-03-26`.
3. **`tools/list` is authoritative.** Each server's catalog is stable and
   registered in `mcp.command_registry` (seeded from the tools-aggregator
   at `:3210/tools`, which discovers every server via `tools/list`).
4. Tool names in `mcp.command_registry` use the service prefix without
   `-mcp` (e.g. `nebula_get_inbox` under service `nebula`).

## Matrix (verified 2026-12-01)

Counts are live `tools/list`. conduit-mcp, nebula-mcp, assembly-mcp, semantics-mcp
and tackle-mcp were re-counted on 2026-12-01; `address-tts-mcp` was still down at
that check (connection refused on :3105), so its count is still the 2026-08-09 one.

| Server | Port | Transport | Handshake required | Tools | Endpoint |
|---|---|---|---|---|---|
| conduit-mcp | 3100 | streamable HTTP (stateless POST /) | ❌ none | 34 | `POST /` |
| nebula-mcp | 3102 | streamable HTTP (sessionful) | ✅ initialize → `mcp-session-id` header | 110 | `POST /` (also legacy `GET /sse` + `POST /messages?sessionId=` on the same port) |
| address-tts-mcp | 3105 | streamable HTTP (stateless POST /) | ❌ none | 3 (2026-08-09; still down at the 2026-12-01 check) | `POST /` |
| semantics-mcp | 3161 | streamable HTTP (stateless POST /) | ❌ none | 82 | `POST /` |
| assembly-mcp | 3113 | streamable HTTP (stateless POST /) | ❌ none | 26 | `POST /` |
| command-router (in tools-aggregator) | 3210 | native in-process (REST `/tools/call` + `/commands/*`) | ❌ none | 39 aggregated — service-broker 4, assembly 26, ui-tools 6, command-router 3 | `POST /tools/call` — `command_lookup` / `command_execute` / `command_completions` folded in from slash-command-mcp (D-2026-08-16-002; :3220 retired) |
| tackle-mcp | 3400 | streamable HTTP (stateless POST /) | ❌ none | 42 | `POST /` |
| sonar-mcp | 3137 (via mcp-bridge) | stdio child → SSE bridge (aggregator-discovered, like terrain-mcp) | bridge-managed | 6 | via bridge; direct: spawn `node dist/index.js` (stdio) |

`:3210` is an aggregator, not a server: `GET /tools` answers `{"total":39}` — the
union of service-broker-mcp (4), assembly-mcp (26), ui-tools-mcp (6) and its own
command-router tools (3, reachable over `POST /tools/call`). Only the three
`command_*` tools are native to it; the rest are discovered via each service's
`tools/list`.

Live and registry disagree for two services: `mcp.command_registry` holds 102
semantics commands against 82 served, and 31 conduit commands against 34 served.
The live `tools/list` figures in the matrix are authoritative; the registry table
below is registry-only and was not reconciled against a live catalog.

### Deprecated tools still in a catalog

`create_plan` is retired but still advertised: conduit-mcp lists it in
`tools/list` (included in the 34 above) with the description prefixed
`[DEPRECATED — use nebula_create_plan instead]`, and the handler throws
`TOOL_NOT_FOUND` (`typescript/conduit-mcp/src/tools.ts:235`, `:948`). A caller
therefore gets a bare JSON-RPC `-32603 Internal error` with no hint — call
`nebula_create_plan` on nebula-mcp instead. Treat a tool as real only if
`tools/call` answers for it; `tools/list` is authoritative about names, not
about availability.

### Other registered services (in `mcp.command_registry`, ports per config)

| Service | Registered tools | Notes |
|---|---|---|
| knowledge | 16 | knowledge-mcp — 8 read + 8 write (`upsert_*`, `delete_*`, `purge_section`) |
| peb | 16 | peb-mcp |
| terrain | 13 | terrain-mcp (also serves the terrain registry API) |
| vision | 10 | vision-mcp |
| ui-tools | 6 | UI tool bridge |
| service-broker | 4 | — |

## Canonical client call (sessionful — nebula-mcp)

```python
import json, http.client

def rpc(method, params, sid=None):
    conn = http.client.HTTPConnection("localhost", 3102)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        headers["mcp-session-id"] = sid
        headers["mcp-protocol-version"] = "2025-03-26"
    conn.request("POST", "/", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(), headers)
    resp = conn.getresponse()
    sid_out = resp.getheader("mcp-session-id")
    body = resp.read().decode()
    conn.close()
    return sid_out, json.loads(body)

sid, _ = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}})
rpc("notifications/initialized", {}, sid)
_, result = rpc("tools/call", {"name": "nebula_get_inbox", "arguments": {"role": "engineer"}}, sid)
```

## Canonical client call (stateless — most servers)

```bash
curl -s -X POST http://localhost:3400/ -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Why nebula-mcp requires the handshake (and others don't)

nebula-mcp (`src/sse.ts`) implements the MCP Streamable HTTP spec
faithfully — requests without an initialized session return
`-32000 Bad Request: Server not initialized`. The other servers
(deployed via the `@modelcontextprotocol/sdk` stateless pattern or a
custom router) answer `tools/list` without a session. This asymmetry is
intentional (sessionful enables per-connection state); the matrix above
is the canonical record of which is which.
