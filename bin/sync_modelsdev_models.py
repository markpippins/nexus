#!/usr/bin/env python3
"""
sync_modelsdev_models.py — reconcile tackle.models against the models.dev
registry (v2 snapshot.txt or v1 models.json) that opencode consumes.

Supports both:
  - models.dev v2 (`snapshot.txt`): `cost.text.{input,output}.price`, `type`,
    `status`, `capabilities`, `limit`, `modalities`, `family`, `release_date`,
    `recommended_api`.
  - models.dev v1 (`models.json`): flat `cost.{input,output}`, top-level
    capability booleans.

Scope covers all 9 configured Tackle cloud providers:
  nvidia, openrouter, mistral, opencode, opencode-go, anthropic, openai,
  google, deepseek.

All listed models (paid + free, all model_types, active + deprecated) are
imported for those 9 providers under strict ownership rules:
  - Only rows with `provider_id IN scope AND harness_id = 'harn-opencode'`
    are touched or marked `catalog_source = 'models.dev'`. Rows belonging to
    other harnesses (e.g. `harn-agy-cli` on `prov-google`, `harn-codex-cli`,
    `harn-ollama`, `harn-freebuff`) or out-of-scope providers (`prov-ollama`,
    `prov-codex`) are NEVER modified.
  - Existing rows NEVER have `verified` overwritten.
  - Rows absent from the snapshot are NEVER auto-deprecated (protects live
    provider-specific rows such as NVIDIA NIM models) — instead they are
    reported in `[missing-from-snapshot]`.
  - Upstream `status == 'deprecated'` marks the row `lifecycle_status =
    'deprecated'`, `deprecated_at = COALESCE(deprecated_at, NOW())`,
    `deprecated_reason = 'upstream_deprecated'`, `deprecated_source =
    'catalog_sync'` (preserving manual/probe_404/migration metadata if
    already deprecated). Active non-INTERACTIVE bundles affected by a
    deprecation transition are reported in `[affected-active-bundles]` and
    retired atomically by `trg_models_deprecation_cascade`.
  - Auto-resurrection (`deprecated -> active`) happens ONLY when
    `deprecated_source = 'catalog_sync'` and upstream is now active/beta/alpha.
    Manual/probe_404/migration deprecations are NEVER overridden.

Usage:
    python3 bin/sync_modelsdev_models.py [--source /path/to/snapshot.txt] [--dry-run]
"""

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

DSN = os.environ.get("CONDUIT_PG_DSN", "postgresql://pguser:pgpass@localhost:5432/nexus")

DEFAULT_V2_SNAPSHOT = "/home/codex/dev/github/opencode/packages/core/src/models-dev/snapshot.txt"
DEFAULT_V1_CACHE = os.path.expanduser("~/.cache/opencode/models.json")


def resolve_default_source(
    snapshot_path: str = DEFAULT_V2_SNAPSHOT,
    cache_path: str = DEFAULT_V1_CACHE,
) -> str:
    """Prefer models.dev v2 snapshot.txt when present, else v1 opencode cache."""
    if os.path.exists(snapshot_path):
        return snapshot_path
    return cache_path


DEFAULT_SOURCE = resolve_default_source()

# models.dev provider key -> tackle provider row (id + opencode key)
# All 9 configured Tackle cloud providers.
PROVIDER_SCOPE: Dict[str, Tuple[str, str]] = {
    "nvidia": ("prov-1783906359513", "nvidia"),
    "openrouter": ("prov-1782144397043", "openrouter"),
    "mistral": ("prov-mistral", "mistral"),
    "opencode": ("prov-opencode", "opencode"),
    "opencode-go": ("prov-opencode-go", "opencode-go"),
    "anthropic": ("prov-anthropic", "anthropic"),
    "openai": ("prov-openai", "openai"),
    "google": ("prov-google", "google"),
    "deepseek": ("prov-deepseek", "deepseek"),
}

# Also pin the opencode key on every existing tackle provider so
# openCodeModelArg can resolve it without clobbering other config_json keys.
ALL_PROVIDER_KEYS: Dict[str, str] = {
    "prov-1783906359513": "nvidia",
    "prov-1782144397043": "openrouter",
    "prov-mistral": "mistral",
    "prov-anthropic": "anthropic",
    "prov-codex": "codex",
    "prov-deepseek": "deepseek",
    "prov-google": "google",
    "prov-ollama": "ollama",
    "prov-openai": "openai",
    "prov-opencode": "opencode",
    "prov-opencode-go": "opencode-go",
}

HARNESS_OPENCODE = "harn-opencode"
CATALOG_SOURCE_MODELSDEV = "models.dev"
DEPRECATED_REASON_UPSTREAM = "upstream_deprecated"
DEPRECATED_SOURCE_CATALOG_SYNC = "catalog_sync"


def slugify(provider_key: str, modelsdev_id: str) -> str:
    """Build a stable tackle model id from a models.dev model id."""
    raw = f"{provider_key}-{modelsdev_id}"
    s = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower()
    return f"mod-{s}"


def human_name(modelsdev_id: str, meta: Dict[str, Any]) -> str:
    name = (meta.get("name") or "").strip()
    return name or modelsdev_id


def extract_model_type(meta: Dict[str, Any]) -> str:
    """Extract normalized model_type (v2 `type`, defaulting to 'chat')."""
    raw = (meta.get("type") or "").strip().lower()
    return raw or "chat"


def extract_upstream_status(meta: Dict[str, Any]) -> str:
    """Extract normalized upstream status ('active', 'beta', 'alpha', 'deprecated')."""
    raw = (meta.get("status") or "").strip().lower()
    return raw or "active"


def extract_cost(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize both v2 (`cost.text.{input,output}.price`) and v1 (`cost.{input,output}`)."""
    cost = meta.get("cost")
    if not isinstance(cost, dict) or not cost:
        return {}

    # v2 shape: modality-keyed dicts (text/audio/image/video)
    if any(isinstance(cost.get(k), dict) for k in ("text", "audio", "image", "video")):
        out: Dict[str, Any] = {}
        text = cost.get("text")
        if isinstance(text, dict):
            inp = text.get("input")
            outp = text.get("output")
            if isinstance(inp, dict) and inp.get("price") is not None:
                out["input"] = inp["price"]
                cache = inp.get("cache")
                if isinstance(cache, dict):
                    if cache.get("read") is not None:
                        out["cache_read"] = cache["read"]
                    if cache.get("write") is not None:
                        out["cache_write"] = cache["write"]
            if isinstance(outp, dict) and outp.get("price") is not None:
                out["output"] = outp["price"]
        for mod in ("audio", "image", "video"):
            mval = cost.get(mod)
            if isinstance(mval, dict):
                mod_out: Dict[str, Any] = {}
                for direction in ("input", "output"):
                    dval = mval.get(direction)
                    if isinstance(dval, dict) and dval.get("price") is not None:
                        mod_out[direction] = dval["price"]
                if mod_out:
                    out[mod] = mod_out
        return out

    # v1 shape: flat cost.{input,output,cache_read,cache_write}
    out = {}
    for k in ("input", "output", "cache_read", "cache_write"):
        if cost.get(k) is not None:
            out[k] = cost[k]
    return out


def is_free(meta: Dict[str, Any]) -> bool:
    """Determine whether a model has zero price across all reported cost modalities."""
    normalized = extract_cost(meta)
    if not normalized:
        return False

    prices: List[float] = []
    for k in ("input", "output"):
        if k in normalized and isinstance(normalized[k], (int, float)):
            prices.append(float(normalized[k]))
    for mod in ("audio", "image", "video"):
        mval = normalized.get(mod)
        if isinstance(mval, dict):
            for direction in ("input", "output"):
                if direction in mval and isinstance(mval[direction], (int, float)):
                    prices.append(float(mval[direction]))

    if not prices:
        return False
    return all(p == 0 for p in prices)


def extract_capabilities(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Return v2 capabilities dict or synthesize one from v1 boolean fields."""
    caps = meta.get("capabilities")
    if isinstance(caps, dict):
        return caps

    synthesized: Dict[str, Any] = {}
    if "tool_call" in meta:
        synthesized["tools"] = {"supported": bool(meta.get("tool_call"))}
    if "reasoning" in meta:
        synthesized["reasoning"] = {"supported": bool(meta.get("reasoning"))}
    for flag in ("structured_output", "temperature", "attachment"):
        if flag in meta:
            synthesized[flag] = bool(meta.get(flag))
    return synthesized


def build_metadata_json(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Build normalized metadata_json payload from v2 or v1 model entry."""
    return {
        "family": meta.get("family"),
        "release_date": meta.get("release_date"),
        "upstream_status": extract_upstream_status(meta),
        "is_free": is_free(meta),
        "limit": meta.get("limit") if isinstance(meta.get("limit"), dict) else None,
        "cost": extract_cost(meta),
        "modalities": meta.get("modalities") if isinstance(meta.get("modalities"), dict) else None,
        "capabilities": extract_capabilities(meta),
        "recommended_api": meta.get("recommended_api"),
    }


def decide_lifecycle_transition(
    existing_lifecycle: Optional[str],
    existing_deprecated_source: Optional[str],
    upstream_status: str,
) -> str:
    """Decide lifecycle action for a model row.

    Returns one of:
      - 'insert_active'
      - 'insert_deprecated'
      - 'deprecate'          (active -> deprecated via catalog_sync)
      - 'resurrect'          (deprecated[catalog_sync] -> active)
      - 'keep_deprecated'    (already deprecated; preserves manual/probe_404/migration)
      - 'keep_active'        (already active and upstream is active/beta/alpha)
    """
    is_upstream_deprecated = upstream_status == "deprecated"
    if existing_lifecycle is None:
        return "insert_deprecated" if is_upstream_deprecated else "insert_active"

    if is_upstream_deprecated:
        if existing_lifecycle == "active":
            return "deprecate"
        return "keep_deprecated"

    # Upstream is active / beta / alpha
    if existing_lifecycle == "deprecated":
        if existing_deprecated_source == DEPRECATED_SOURCE_CATALOG_SYNC:
            return "resurrect"
        return "keep_deprecated"
    return "keep_active"


def db():
    import psycopg2
    return psycopg2.connect(DSN)


def ensure_mistral_provider(conn, cur):
    """Create the mistral provider row if missing (idempotent)."""
    cur.execute("SELECT 1 FROM tackle.providers WHERE id = 'prov-mistral'")
    if cur.fetchone() is None:
        cur.execute(
            "INSERT INTO tackle.providers (id, name, type, config_json, created_at, updated_at)"
            " VALUES ('prov-mistral', 'Mistral', 'openai', '{}', NOW(), NOW())"
        )
        print("[provider] created prov-mistral (Mistral, type=openai)")
    else:
        print("[provider] prov-mistral exists")


def pin_provider_keys(conn, cur):
    """Store opencodeProvider on every tackle provider row without clobbering other keys."""
    for pid, key in ALL_PROVIDER_KEYS.items():
        cur.execute(
            "UPDATE tackle.providers"
            "   SET config_json = ("
            "         COALESCE(NULLIF(config_json, '')::jsonb, '{}'::jsonb)"
            "         || jsonb_build_object('opencodeProvider', %s)"
            "       )::text,"
            "       updated_at = NOW()"
            " WHERE id = %s"
            "   AND (COALESCE(NULLIF(config_json, '')::jsonb, '{}'::jsonb)->>'opencodeProvider')"
            "       IS DISTINCT FROM %s",
            (key, pid, key),
        )
        if cur.rowcount:
            print(f"[provider] pinned opencodeProvider={key} on {pid}")


def collect_missing_from_snapshot(
    cur,
    scope: Dict[str, Tuple[str, str]],
    seen_identifiers_by_pid: Dict[str, set],
) -> List[Dict[str, Any]]:
    """Find active harn-opencode rows in scoped providers absent from the snapshot."""
    scope_pids = [pid for pid, _ in scope.values()]
    pid_to_key = {pid: key for key, (pid, _) in scope.items()}
    cur.execute(
        "SELECT id, provider_id, model_identifier, name, verified"
        "  FROM tackle.models"
        " WHERE provider_id = ANY(%s)"
        "   AND harness_id = %s"
        "   AND lifecycle_status = 'active'"
        " ORDER BY provider_id, model_identifier",
        (scope_pids, HARNESS_OPENCODE),
    )
    missing: List[Dict[str, Any]] = []
    for row_id, pid, identifier, name, verified in cur.fetchall():
        seen = seen_identifiers_by_pid.get(pid, set())
        if identifier not in seen:
            missing.append({
                "id": row_id,
                "provider_key": pid_to_key.get(pid, pid),
                "provider_id": pid,
                "model_identifier": identifier,
                "name": name,
                "verified": bool(verified),
            })
    return missing


def upsert_models(
    conn,
    cur,
    registry: Dict[str, Any],
    scope: Dict[str, Tuple[str, str]],
    dry_run: bool = False,
) -> Tuple[Dict[str, int], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Upsert all scoped models under strict harn-opencode ownership."""
    stats = {
        "new": 0,
        "new_deprecated": 0,
        "updated": 0,
        "reconciled": 0,
        "deprecated": 0,
        "resurrected": 0,
        "kept_manual_deprecated": 0,
        "dup_cleaned": 0,
    }
    affected_bundles: List[Dict[str, Any]] = []
    seen_identifiers_by_pid: Dict[str, set] = {}

    for mkey, (tackle_pid, _) in scope.items():
        provider = registry.get(mkey)
        if not provider:
            print(f"[warn] models.dev provider {mkey!r} not in registry")
            seen_identifiers_by_pid[tackle_pid] = set()
            continue

        provider_models = provider.get("models") or {}
        seen_identifiers = set(provider_models.keys())
        seen_identifiers_by_pid[tackle_pid] = seen_identifiers
        claimed_ids: set = set()

        for mid, meta in sorted(provider_models.items()):
            if not isinstance(meta, dict):
                continue

            name = human_name(mid, meta)
            new_id = slugify(mkey, mid)
            model_type = extract_model_type(meta)
            upstream_status = extract_upstream_status(meta)
            metadata_json = json.dumps(build_metadata_json(meta), sort_keys=True)

            # Strictly scope reconciliation to harness_id = harn-opencode so we
            # NEVER touch harn-agy-cli, harn-codex-cli, harn-ollama, harn-freebuff, etc.
            cur.execute(
                "SELECT id, model_identifier, lifecycle_status, deprecated_source"
                "  FROM tackle.models"
                " WHERE provider_id = %s"
                "   AND harness_id = %s"
                "   AND model_identifier = %s"
                " LIMIT 1",
                (tackle_pid, HARNESS_OPENCODE, mid),
            )
            existing = cur.fetchone()

            if existing is None:
                # Fallback match by display name ONLY for legacy rows whose
                # identifier is not itself another canonical id in this snapshot
                # and not already claimed in this pass.
                cur.execute(
                    "SELECT id, model_identifier, lifecycle_status, deprecated_source"
                    "  FROM tackle.models"
                    " WHERE provider_id = %s"
                    "   AND harness_id = %s"
                    "   AND LOWER(name) = LOWER(%s)"
                    " ORDER BY verified DESC, created_at ASC",
                    (tackle_pid, HARNESS_OPENCODE, name),
                )
                for cand in cur.fetchall():
                    cand_id, cand_ident = cand[0], cand[1]
                    if cand_id in claimed_ids:
                        continue
                    if cand_ident in seen_identifiers:
                        continue
                    existing = cand
                    break

            if existing:
                row_id, old_identifier, existing_lifecycle, existing_dep_source = existing
                claimed_ids.add(row_id)
                action = decide_lifecycle_transition(
                    existing_lifecycle, existing_dep_source, upstream_status
                )

                if action == "deprecate":
                    # Capture active non-INTERACTIVE bundles BEFORE the UPDATE fires
                    # trg_models_deprecation_cascade, so both --dry-run and live runs
                    # report the exact affected bundles.
                    cur.execute(
                        "SELECT id, role, priority, invocation_mode"
                        "  FROM tackle.config_bundle"
                        " WHERE model_id = %s"
                        "   AND is_active = 1"
                        "   AND invocation_mode <> 'INTERACTIVE'"
                        " ORDER BY role, priority",
                        (row_id,),
                    )
                    for b_id, b_role, b_prio, b_mode in cur.fetchall():
                        affected_bundles.append({
                            "bundle_id": b_id,
                            "role": b_role,
                            "priority": b_prio,
                            "invocation_mode": b_mode,
                            "model_id": row_id,
                            "provider_key": mkey,
                            "model_identifier": mid,
                        })

                    cur.execute(
                        "UPDATE tackle.models"
                        "   SET model_identifier = %s,"
                        "       name = %s,"
                        "       model_type = %s,"
                        "       catalog_source = %s,"
                        "       metadata_json = %s::jsonb,"
                        "       lifecycle_status = 'deprecated',"
                        "       deprecated_at = COALESCE(deprecated_at, NOW()),"
                        "       deprecated_reason = %s,"
                        "       deprecated_source = %s,"
                        "       updated_at = NOW()"
                        " WHERE id = %s"
                        "   AND harness_id = %s",
                        (
                            mid, name, model_type, CATALOG_SOURCE_MODELSDEV, metadata_json,
                            DEPRECATED_REASON_UPSTREAM, DEPRECATED_SOURCE_CATALOG_SYNC,
                            row_id, HARNESS_OPENCODE,
                        ),
                    )
                    stats["deprecated"] += 1

                elif action == "resurrect":
                    cur.execute(
                        "UPDATE tackle.models"
                        "   SET model_identifier = %s,"
                        "       name = %s,"
                        "       model_type = %s,"
                        "       catalog_source = %s,"
                        "       metadata_json = %s::jsonb,"
                        "       lifecycle_status = 'active',"
                        "       deprecated_at = NULL,"
                        "       deprecated_reason = NULL,"
                        "       deprecated_source = NULL,"
                        "       updated_at = NOW()"
                        " WHERE id = %s"
                        "   AND harness_id = %s",
                        (
                            mid, name, model_type, CATALOG_SOURCE_MODELSDEV, metadata_json,
                            row_id, HARNESS_OPENCODE,
                        ),
                    )
                    stats["resurrected"] += 1

                else:
                    # 'keep_active' or 'keep_deprecated': update metadata without
                    # touching verified or manual/probe_404/migration deprecation state.
                    cur.execute(
                        "UPDATE tackle.models"
                        "   SET model_identifier = %s,"
                        "       name = %s,"
                        "       model_type = %s,"
                        "       catalog_source = %s,"
                        "       metadata_json = %s::jsonb,"
                        "       updated_at = NOW()"
                        " WHERE id = %s"
                        "   AND harness_id = %s",
                        (
                            mid, name, model_type, CATALOG_SOURCE_MODELSDEV, metadata_json,
                            row_id, HARNESS_OPENCODE,
                        ),
                    )
                    if action == "keep_deprecated" and upstream_status != "deprecated":
                        stats["kept_manual_deprecated"] += 1

                # Guard duplicate-ID cleanup so referenced rows are NEVER deleted.
                if row_id != new_id:
                    cur.execute(
                        "DELETE FROM tackle.models"
                        " WHERE id = %s"
                        "   AND harness_id = %s"
                        "   AND NOT EXISTS (SELECT 1 FROM tackle.config_bundle WHERE model_id = %s)"
                        "   AND NOT EXISTS (SELECT 1 FROM tackle.agent_scheduler WHERE model_id = %s)",
                        (new_id, HARNESS_OPENCODE, new_id, new_id),
                    )
                    if cur.rowcount:
                        stats["dup_cleaned"] += cur.rowcount

                if old_identifier != mid:
                    stats["reconciled"] += 1
                else:
                    stats["updated"] += 1

            else:
                action = decide_lifecycle_transition(None, None, upstream_status)
                if action == "insert_deprecated":
                    cur.execute(
                        "INSERT INTO tackle.models"
                        " (id, name, harness_id, provider_id, model_identifier,"
                        "  model_type, catalog_source, metadata_json,"
                        "  lifecycle_status, deprecated_at, deprecated_reason, deprecated_source,"
                        "  created_at, updated_at)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb,"
                        "         'deprecated', NOW(), %s, %s, NOW(), NOW())"
                        " ON CONFLICT (id) DO UPDATE SET"
                        "  name = EXCLUDED.name,"
                        "  provider_id = EXCLUDED.provider_id,"
                        "  model_identifier = EXCLUDED.model_identifier,"
                        "  model_type = EXCLUDED.model_type,"
                        "  catalog_source = EXCLUDED.catalog_source,"
                        "  metadata_json = EXCLUDED.metadata_json,"
                        "  lifecycle_status = 'deprecated',"
                        "  deprecated_at = COALESCE(tackle.models.deprecated_at, NOW()),"
                        "  deprecated_reason = COALESCE(tackle.models.deprecated_reason, EXCLUDED.deprecated_reason),"
                        "  deprecated_source = COALESCE(tackle.models.deprecated_source, EXCLUDED.deprecated_source),"
                        "  updated_at = NOW()"
                        " WHERE tackle.models.harness_id = EXCLUDED.harness_id",
                        (
                            new_id, name, HARNESS_OPENCODE, tackle_pid, mid,
                            model_type, CATALOG_SOURCE_MODELSDEV, metadata_json,
                            DEPRECATED_REASON_UPSTREAM, DEPRECATED_SOURCE_CATALOG_SYNC,
                        ),
                    )
                    stats["new_deprecated"] += 1
                else:
                    cur.execute(
                        "INSERT INTO tackle.models"
                        " (id, name, harness_id, provider_id, model_identifier,"
                        "  model_type, catalog_source, metadata_json,"
                        "  lifecycle_status, deprecated_at, deprecated_reason, deprecated_source,"
                        "  created_at, updated_at)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb,"
                        "         'active', NULL, NULL, NULL, NOW(), NOW())"
                        " ON CONFLICT (id) DO UPDATE SET"
                        "  name = EXCLUDED.name,"
                        "  provider_id = EXCLUDED.provider_id,"
                        "  model_identifier = EXCLUDED.model_identifier,"
                        "  model_type = EXCLUDED.model_type,"
                        "  catalog_source = EXCLUDED.catalog_source,"
                        "  metadata_json = EXCLUDED.metadata_json,"
                        "  updated_at = NOW()"
                        " WHERE tackle.models.harness_id = EXCLUDED.harness_id",
                        (
                            new_id, name, HARNESS_OPENCODE, tackle_pid, mid,
                            model_type, CATALOG_SOURCE_MODELSDEV, metadata_json,
                        ),
                    )
                    stats["new"] += 1
                claimed_ids.add(new_id)

    missing_from_snapshot = collect_missing_from_snapshot(cur, scope, seen_identifiers_by_pid)
    return stats, affected_bundles, missing_from_snapshot


def print_reports(
    affected_bundles: List[Dict[str, Any]],
    missing_from_snapshot: List[Dict[str, Any]],
    dry_run: bool = False,
) -> None:
    """Print structured [affected-active-bundles] and [missing-from-snapshot] reports."""
    mode = "would-retire" if dry_run else "retired"
    print(f"[affected-active-bundles] count={len(affected_bundles)} ({mode})")
    for b in affected_bundles:
        print(
            f"  - bundle={b['bundle_id']} role={b['role']} priority={b['priority']}"
            f" model_id={b['model_id']} ({b['provider_key']}/{b['model_identifier']})"
        )

    verified_missing = [m for m in missing_from_snapshot if m["verified"]]
    print(
        f"[missing-from-snapshot] count={len(missing_from_snapshot)}"
        f" verified={len(verified_missing)} (preserved active; never auto-deprecated)"
    )
    for m in missing_from_snapshot:
        vflag = "verified" if m["verified"] else "unverified"
        print(
            f"  - id={m['id']} provider={m['provider_key']}"
            f" identifier={m['model_identifier']} ({vflag})"
        )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--source",
        default=resolve_default_source(),
        help="models.dev v2 snapshot.txt or v1 models.json",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="run inside a rolled-back transaction and print the plan without committing",
    )
    args = ap.parse_args(argv)

    if not os.path.exists(args.source):
        print(f"source not found: {args.source}", file=sys.stderr)
        return 1
    with open(args.source, "r", encoding="utf-8") as fh:
        registry = json.load(fh)

    print(f"[source] {args.source} (providers_in_file={len(registry)})")

    conn = db()
    try:
        cur = conn.cursor()
        ensure_mistral_provider(conn, cur)
        pin_provider_keys(conn, cur)
        stats, affected_bundles, missing_from_snapshot = upsert_models(
            conn, cur, registry, PROVIDER_SCOPE, args.dry_run
        )
        print_reports(affected_bundles, missing_from_snapshot, dry_run=args.dry_run)

        if args.dry_run:
            # Inspect post-transaction counts before rollback so dry-run shows planned totals
            planned_counts = []
            for key, (pid, _) in PROVIDER_SCOPE.items():
                cur.execute(
                    "SELECT count(*) FILTER (WHERE lifecycle_status = 'active'),"
                    "       count(*) FILTER (WHERE lifecycle_status = 'deprecated')"
                    "  FROM tackle.models"
                    " WHERE provider_id = %s AND harness_id = %s",
                    (pid, HARNESS_OPENCODE),
                )
                act, dep = cur.fetchone()
                planned_counts.append((key, act, dep))
            conn.rollback()
            print("[dry-run] rolled back — nothing written")
            print(f"[summary] {stats}")
            for key, act, dep in planned_counts:
                print(f"[planned-counts] {key}: active={act} deprecated={dep} total={act + dep}")
        else:
            conn.commit()
            print(f"[summary] {stats}")
            for key, (pid, _) in PROVIDER_SCOPE.items():
                cur.execute(
                    "SELECT count(*) FILTER (WHERE lifecycle_status = 'active'),"
                    "       count(*) FILTER (WHERE lifecycle_status = 'deprecated')"
                    "  FROM tackle.models"
                    " WHERE provider_id = %s AND harness_id = %s",
                    (pid, HARNESS_OPENCODE),
                )
                act, dep = cur.fetchone()
                print(f"[counts] {key}: active={act} deprecated={dep} total={act + dep}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
