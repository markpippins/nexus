#!/bin/bash
# bin/tackle-projector.sh — CLI for tackle-srv ACP projection engine
#
# Usage:
#   tackle-projector.sh render <name|all> [--force] [--worktree <dir>] [--repo-root <dir>]
#   tackle-projector.sh status
#   tackle-projector.sh drift [--worktree <dir>] [--repo-root <dir>]
#   tackle-projector.sh drift --manifest <file> [--worktree <dir>] [--repo-root <dir>]
#   tackle-projector.sh drift --write-manifest <file> [--repo-root <dir>]
#
# `drift` exits 1 when any target is DRIFTED or MISSING, so it can be a CI
# gate. UNRENDERED is reported but does not fail: a target with no stored sha
# has no baseline to have drifted from.
#
# --manifest checks a committed baseline (docs/projection-baselines.json)
# instead of the live server, so CI needs neither tackle-srv nor PostgreSQL.
# --write-manifest regenerates that baseline from the live server and refuses
# to record any target whose on-disk sha differs from its stored render sha
# (baselining a drifted tree would launder the drift into a passing gate).
#
# Requires tackle-srv to be running on port 3410 (or TACKLE_SRV_URL), except
# for the --manifest check.
# When --worktree <dir> is supplied, or when tackle-srv runs under systemd
# ProtectHome=read-only (returning EROFS on server-side writes), the CLI
# evaluates source_query via TACKLE_PG_DSN / CONDUIT_PG_DSN (or JSON rows
# supplied via TACKLE_SOURCE_ROWS_JSON for hermetic tests) and writes the
# rendered projection locally with identical header, clobber-guard, and
# SHA-256 semantics.

set -euo pipefail

TACKLE_SRV="${TACKLE_SRV_URL:-http://localhost:3410}"
REPO_ROOT_DEFAULT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

_curl() {
    local result
    result=$(curl -s --max-time 10 "$@" 2>&1) || {
        echo "Error: tackle-srv unreachable at ${TACKLE_SRV}" >&2
        exit 1
    }
    if [[ -z "$result" ]]; then
        echo "Error: tackle-srv returned empty response at ${TACKLE_SRV}" >&2
        exit 1
    fi
    echo "$result"
}

show_help() {
    cat <<EOF
Usage: tackle-projector.sh {render|status|drift} [args]

Commands:
  render <name|all> [--force] [--worktree <dir>] [--repo-root <dir>]
                        Render named projection or all enabled projections
  status                List all projection configs
  drift [--worktree <dir>] [--repo-root <dir>]
                        Report each target as drifted / unrendered / missing /
                        clean. Never-rendered targets (no stored sha) are NOT
                        drift: there is no baseline to have drifted from.
                        Exits 1 if anything is DRIFTED or MISSING.
  drift --manifest <file> [--worktree <dir>]
                        Check a committed sha256 baseline instead of the live
                        server; needs no tackle-srv and no database. Used by
                        .github/workflows/projection-drift.yml.
  drift --write-manifest <file>
                        Regenerate that baseline from the live server. Refuses
                        (exit 2) if any target on disk differs from its stored
                        render sha.

Environment:
  TACKLE_SRV_URL   tackle-srv base URL (default: http://localhost:3410)
  TACKLE_PG_DSN    PostgreSQL DSN for client-side / worktree source_query execution
EOF
}

cmd_status() {
    _curl "${TACKLE_SRV}/projections" | python3 -c '
import json, sys
data = json.load(sys.stdin)
projs = data.get("projections", [])
print(f"{len(projs)} projections")
col_name, col_en, col_type, col_target = "NAME", "EN", "TYPE", "TARGET"
print(f"{col_name:<30} {col_en:<4} {col_type:<14} {col_target:<50}")
print("-" * 100)
for p in projs:
    en = "✓" if p.get("enabled") else "✗"
    name = p.get("name", "")
    ptype = p.get("type", "")
    target = p.get("target_path", "")
    print(f"{name:<30} {en:<4} {ptype:<14} {target:<50}")
'
}

cmd_render() {
    local target="${1:-all}"
    shift || true
    local force="0"
    local worktree=""
    local repo_root="${REPO_ROOT_DEFAULT}"

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --force)
                force="1"
                shift
                ;;
            --worktree)
                worktree="${2:-}"
                shift 2
                ;;
            --repo-root)
                repo_root="${2:-}"
                shift 2
                ;;
            *)
                echo "Unknown render option: $1" >&2
                exit 1
                ;;
        esac
    done

    if [[ -z "$worktree" && "$force" == "0" ]]; then
        # Attempt server-side render first; fall back to client-side if server is EROFS-sandboxed
        if [[ "$target" == "all" ]]; then
            local srv_res
            srv_res=$(curl -s --max-time 10 -X POST "${TACKLE_SRV}/projections/render-all" || true)
            if [[ -n "$srv_res" ]] && echo "$srv_res" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("rendered") else 1)' 2>/dev/null; then
                echo "Rendering all enabled projections..."
                echo "$srv_res" | python3 -c '
import json, sys
data = json.load(sys.stdin)
total = data.get("total", 0)
written = data.get("written", 0)
skipped = data.get("skipped", 0)
backed_up = data.get("backedUp", 0)
print(f"Total: {total}  Written: {written}  Skipped: {skipped}  Backed up: {backed_up}")
for e in data.get("entries", []):
    flag = " [unchanged]"
    if e.get("backedUp"):
        flag = " [BACKED UP]"
    elif e.get("written"):
        flag = " [WRITTEN]"
    elif e.get("skipped"):
        reason = e.get("reason", "clobber-guard")
        flag = f" [SKIPPED: {reason}]"
    tpath = e.get("target_path", "")
    print(f"  {tpath}{flag}")
'
                return 0
            fi
        else
            local proj_id
            proj_id=$(_curl "${TACKLE_SRV}/projections" | TACKLE_TARGET="$target" python3 -c '
import json, os, sys
target = os.environ["TACKLE_TARGET"]
data = json.load(sys.stdin)
for p in data.get("projections", []):
    if p.get("name") == target:
        print(p["id"])
        break
')
            if [[ -z "$proj_id" ]]; then
                echo "Error: projection '$target' not found" >&2
                return 1
            fi
            local srv_res
            srv_res=$(curl -s --max-time 10 -X POST "${TACKLE_SRV}/projections/${proj_id}/render" || true)
            if [[ -n "$srv_res" ]] && echo "$srv_res" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("rendered") else 1)' 2>/dev/null; then
                echo "Rendering projection '$target' (id: $proj_id)..."
                echo "$srv_res" | python3 -c '
import json, sys
data = json.load(sys.stdin)
for e in data.get("entries", []):
    flag = " [unchanged]"
    if e.get("backedUp"):
        flag = " [BACKED UP]"
    elif e.get("written"):
        flag = " [WRITTEN]"
    elif e.get("skipped"):
        reason = e.get("reason", "clobber-guard")
        flag = f" [SKIPPED: {reason}]"
    tpath = e.get("target_path", "")
    print(f"  {tpath}{flag}")
'
                return 0
            fi
        fi
    fi

    # Client-side / worktree render path (honors ProtectHome=read-only on tackle-srv.service and R8 sibling worktrees)
    TACKLE_SRV_ENV="$TACKLE_SRV" \
    TACKLE_TARGET="$target" \
    TACKLE_FORCE="$force" \
    TACKLE_WORKTREE="$worktree" \
    TACKLE_REPO_ROOT="$repo_root" \
    python3 - <<'PY'
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request

srv = os.environ["TACKLE_SRV_ENV"]
target = os.environ["TACKLE_TARGET"]
force = os.environ["TACKLE_FORCE"] == "1"
worktree = os.environ.get("TACKLE_WORKTREE", "").strip()
repo_root = os.environ.get("TACKLE_REPO_ROOT", "/home/codex/dev/nexus").rstrip("/")

with urllib.request.urlopen(f"{srv}/projections", timeout=10) as r:
    all_projs = json.loads(r.read().decode()).get("projections", [])

if target == "all":
    selected = [p for p in all_projs if p.get("enabled") and p.get("template") and p.get("target_path")]
else:
    selected = [p for p in all_projs if p.get("name") == target]
    if not selected:
        print(f"Error: projection '{target}' not found", file=sys.stderr)
        sys.exit(1)

dsn = (
    os.environ.get("TACKLE_PG_DSN")
    or os.environ.get("CONDUIT_PG_DSN")
    or "postgresql://pguser:pgpass@localhost:5432/nexus"
)

def query_rows(sql: str):
    if not sql or not sql.strip():
        return [{}]
    override = os.environ.get("TACKLE_SOURCE_ROWS_JSON")
    if override:
        rows = json.loads(override)
        return rows if rows else [{}]
    wrapped = f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({sql.rstrip().rstrip(';')}) t"
    out = subprocess.check_output(["psql", dsn, "-t", "-A", "-c", wrapped], text=True).strip()
    rows = json.loads(out) if out else []
    return rows if rows else [{}]

def render_filename(val: str) -> str:
    mapping = {"big-pickle": "BP", "Big Pickle": "BP", "big_pickle": "BP", "dba": "dba", "DBA": "dba"}
    return mapping.get(val) or mapping.get(val.lower()) or re.sub(r"\s+", "-", val.lower())

def render_template(tmpl: str, ctx: dict) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: ctx[m.group(1)] if m.group(1) in ctx else m.group(0), tmpl)

def sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

for proj in selected:
    pname = proj["name"]
    pid = proj["id"]
    print(f"Rendering projection '{pname}' (id: {pid})...")
    rows = query_rows(proj.get("source_query", ""))
    last_sha = proj.get("last_sha256")

    for row in rows:
        ctx = {k: str(v) for k, v in row.items() if v is not None}
        body = render_template(proj["template"], ctx)
        content = f"<!-- GENERATED by tackle-projector; source: projection:{pname}; do not edit -->\n{body}"
        new_sha = sha256_str(content)

        tpath = proj["target_path"]
        for k, v in ctx.items():
            tpath = tpath.replace("{{" + k + "}}", render_filename(v))

        if worktree:
            wt = worktree.rstrip("/")
            if tpath == repo_root or tpath.startswith(repo_root + "/"):
                tpath = wt + tpath[len(repo_root):]
            elif not os.path.isabs(tpath):
                tpath = os.path.join(wt, tpath)

        os.makedirs(os.path.dirname(os.path.abspath(tpath)), exist_ok=True)

        if os.path.exists(tpath):
            existing = open(tpath, "r", encoding="utf-8").read()
            existing_sha = sha256_str(existing)
            if existing_sha == new_sha:
                print(f"  {tpath} [unchanged]")
                continue
            if not last_sha and not force:
                print(f"  {tpath} [SKIPPED: first-render clobber guard (pass --force to adopt)]")
                continue
            if (last_sha and last_sha != existing_sha) or (not last_sha and force and os.environ.get("TACKLE_BACKUP_ON_FORCE") == "1"):
                ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
                shutil.copy2(tpath, f"{tpath}.bak-{ts}")
                open(tpath, "w", encoding="utf-8").write(content)
                print(f"  {tpath} [BACKED UP]")
            else:
                open(tpath, "w", encoding="utf-8").write(content)
                print(f"  {tpath} [WRITTEN]")
        else:
            open(tpath, "w", encoding="utf-8").write(content)
            print(f"  {tpath} [WRITTEN]")

        if os.environ.get("TACKLE_SKIP_DB_STAMP") != "1" and not os.environ.get("TACKLE_SOURCE_ROWS_JSON"):
            subprocess.run(
                [
                    "psql",
                    dsn,
                    "-q",
                    "-c",
                    f"UPDATE tackle.projection_configs SET last_rendered_at = NOW(), last_sha256 = '{new_sha}', updated_at = NOW() WHERE id = '{pid}'::uuid",
                ],
                check=False,
            )
PY
}

cmd_drift() {
    local worktree=""
    local repo_root="${REPO_ROOT_DEFAULT}"
    local manifest=""
    local write_manifest=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --worktree)
                worktree="${2:-}"
                shift 2
                ;;
            --repo-root)
                repo_root="${2:-}"
                shift 2
                ;;
            --manifest)
                manifest="${2:-}"
                shift 2
                ;;
            --write-manifest)
                write_manifest="${2:-}"
                shift 2
                ;;
            *)
                echo "Unknown drift option: $1" >&2
                exit 1
                ;;
        esac
    done

    if [[ -n "$write_manifest" ]]; then
        TACKLE_SRV_ENV="$TACKLE_SRV" \
        TACKLE_MANIFEST="$write_manifest" \
        TACKLE_REPO_ROOT="$repo_root" \
        python3 - <<'PY'
import datetime
import hashlib
import json
import os
import sys
import urllib.request

srv = os.environ["TACKLE_SRV_ENV"]
dest = os.environ["TACKLE_MANIFEST"]
root = os.environ["TACKLE_REPO_ROOT"].rstrip("/")

with urllib.request.urlopen(f"{srv}/projections", timeout=10) as r:
    projs = json.loads(r.read().decode()).get("projections", [])

entries: list[dict] = []
refused: list[tuple[str, str, str]] = []
for p in projs:
    if not p.get("enabled"):
        continue
    tpath = p.get("target_path") or ""
    if not tpath or "{{" in tpath:
        continue
    if not tpath.startswith(root + "/"):
        refused.append((p.get("name", "?"), tpath, "target outside repo root"))
        continue
    rel = tpath[len(root) + 1:]
    on_disk = os.path.join(root, rel)
    if not os.path.exists(on_disk):
        refused.append((p.get("name", "?"), tpath, "target file missing"))
        continue
    disk = hashlib.sha256(open(on_disk, "rb").read()).hexdigest()
    stored = p.get("last_sha256") or ""
    if disk != stored:
        refused.append(
            (
                p.get("name", "?"),
                tpath,
                f"disk sha {disk[:12]} != stored render sha {(stored or 'none')[:12]}",
            )
        )
        continue
    entries.append({"name": p["name"], "path": rel, "sha256": disk})

if refused:
    for name, tpath, why in refused:
        print(f"REFUSED {name} ({tpath}): {why}", file=sys.stderr)
    print(
        "Refusing to write a baseline from unverified files: a baseline taken "
        "from a drifted tree would pin the wrong bytes as canonical. Render or "
        "repair the targets above first.",
        file=sys.stderr,
    )
    sys.exit(2)

payload = {
    "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "source": "tackle.projection_configs where enabled=1; sha256 of each rendered target",
    "note": "Regenerate with: bin/tackle-projector.sh drift --write-manifest docs/projection-baselines.json",
    "projections": entries,
}
open(dest, "w", encoding="utf-8").write(json.dumps(payload, indent=2) + "\n")
print(f"Wrote {len(entries)} projection baseline(s) to {dest}")
for e in entries:
    print(f"  {e['path']}  {e['sha256'][:12]}")
PY
        return
    fi

    if [[ -n "$manifest" ]]; then
        TACKLE_MANIFEST="$manifest" \
        TACKLE_REPO_ROOT="$repo_root" \
        TACKLE_WORKTREE="$worktree" \
        python3 - <<'PY'
import hashlib
import json
import os
import sys

path = os.environ["TACKLE_MANIFEST"]
root = (os.environ.get("TACKLE_WORKTREE") or os.environ["TACKLE_REPO_ROOT"]).rstrip("/")

try:
    data = json.loads(open(path, encoding="utf-8").read())
except OSError as exc:
    print(f"Error: cannot read projection baseline {path}: {exc}", file=sys.stderr)
    sys.exit(2)
except json.JSONDecodeError as exc:
    print(f"Error: projection baseline {path} is not valid JSON: {exc}", file=sys.stderr)
    sys.exit(2)

rows_in = data.get("projections") or []
if not rows_in:
    print(f"Error: projection baseline {path} lists no projections", file=sys.stderr)
    sys.exit(2)

rows: list[tuple[str, str]] = []
for entry in rows_in:
    rel = entry.get("path") or ""
    tpath = os.path.join(root, rel) if rel else root
    if not rel or not os.path.exists(tpath):
        rows.append((tpath, "MISSING"))
    elif hashlib.sha256(open(tpath, "rb").read()).hexdigest() != entry.get("sha256"):
        rows.append((tpath, "DRIFTED"))
    else:
        rows.append((tpath, ""))

tally = {"DRIFTED": 0, "MISSING": 0, "": 0}
for _, kind in rows:
    tally[kind] += 1
print(f"Manifest: {path}")
print(
    f"Total: {len(rows)}  Drifted: {tally['DRIFTED']}  Unrendered: 0  "
    f"Missing: {tally['MISSING']}  Clean: {tally['']}"
)
for tpath, kind in rows:
    if kind:
        print(f"  {tpath} [{kind}]")
sys.exit(1 if (tally["DRIFTED"] or tally["MISSING"]) else 0)
PY
        return
    fi

    echo "Checking projection drift..."
    if [[ -z "$worktree" ]]; then
        _curl "${TACKLE_SRV}/projections/drift" | python3 -c '
import json, sys
data = json.load(sys.stdin)
entries = data.get("entries", [])

def kind(e):
    if e.get("missing"):
        return "MISSING"
    # `untracked` is the pre-classification field: an older tackle-srv build
    # reports a never-rendered target as drifted and only flags it there.
    if e.get("unrendered") or e.get("untracked"):
        return "UNRENDERED"
    if e.get("drift"):
        return "DRIFTED"
    return ""

counts = {"DRIFTED": 0, "UNRENDERED": 0, "MISSING": 0, "": 0}
for e in entries:
    counts[kind(e)] += 1
total = data.get("total", len(entries))
drifted = data.get("drifted", counts["DRIFTED"])
unrendered = data.get("unrendered", counts["UNRENDERED"])
missing = data.get("missing", counts["MISSING"])
clean = data.get("clean", counts[""])
print(f"Total: {total}  Drifted: {drifted}  Unrendered: {unrendered}  Missing: {missing}  Clean: {clean}")
for e in entries:
    k = kind(e)
    if k:
        tp = e.get("target_path", "")
        print(f"  {tp} [{k}]")
# drift is a gate: stale or vanished targets must be able to fail a CI run.
# UNRENDERED deliberately does not fail - there is no baseline to be stale from.
sys.exit(1 if (drifted or missing) else 0)
'
    else
        TACKLE_SRV_ENV="$TACKLE_SRV" \
        TACKLE_WORKTREE="$worktree" \
        TACKLE_REPO_ROOT="$repo_root" \
        python3 - <<'PY'
import hashlib, json, os, sys, urllib.request

srv = os.environ["TACKLE_SRV_ENV"]
wt = os.environ["TACKLE_WORKTREE"].rstrip("/")
repo_root = os.environ["TACKLE_REPO_ROOT"].rstrip("/")

with urllib.request.urlopen(f"{srv}/projections", timeout=10) as r:
    projs = json.loads(r.read().decode()).get("projections", [])

entries = []
for p in projs:
    tpath = p.get("target_path", "")
    if not tpath or "{{" in tpath:
        continue
    if tpath.startswith(repo_root + "/"):
        mapped = wt + tpath[len(repo_root):]
    else:
        continue
    stored = p.get("last_sha256")
    if not os.path.exists(mapped):
        entries.append((mapped, "MISSING"))
    elif not stored:
        # Never rendered: no baseline, so this is not drift. The render path
        # still refuses to clobber the file without --force.
        entries.append((mapped, "UNRENDERED"))
    else:
        disk_sha = hashlib.sha256(open(mapped, "rb").read()).hexdigest()
        entries.append((mapped, "DRIFTED" if disk_sha != stored else ""))

tally = {"DRIFTED": 0, "UNRENDERED": 0, "MISSING": 0, "": 0}
for _, k in entries:
    tally[k] += 1
print(f"Total: {len(entries)}  Drifted: {tally['DRIFTED']}  Unrendered: {tally['UNRENDERED']}  Missing: {tally['MISSING']}  Clean: {tally['']}")
for path, k in entries:
    if k:
        print(f"  {path} [{k}]")
sys.exit(1 if (tally["DRIFTED"] or tally["MISSING"]) else 0)
PY
    fi
}

case "${1:-help}" in
    render)  shift; cmd_render "$@" ;;
    status)  cmd_status ;;
    drift)   shift; cmd_drift "$@" ;;
    help|-h|--help) show_help ;;
    *)
        echo "Unknown command: ${1:-}" >&2
        show_help
        exit 1
        ;;
esac
