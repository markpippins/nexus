"""Runnable CLI entrypoint for python/keychains (Slice 1 + D6 Rewind).

Supports hermetic ``--dry-run`` projection over an exported JSON list of
``nebula.agent_records`` rows, optional ``--rewind <version>``, and optional
``--mongo-uri`` for live MongoDB 8.0 projection via ``MongoKeychainStore``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence

from .api import agent_records_rewind, agent_records_snapshot, agent_records_status
from .models import AgentRecord
from .store import KeychainStore, MemoryKeychainStore, MongoKeychainStore


def _build_store(mongo_uri: str | None) -> KeychainStore:
    if not mongo_uri:
        return MemoryKeychainStore()
    import pymongo  # imported lazily only for live Mongo mode

    return MongoKeychainStore(pymongo.MongoClient(mongo_uri))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Project nebula.agent_records into the Keychains contextual layer.")
    parser.add_argument("--input", required=True, help="Path to JSON file containing agent_records rows (list or {items: [...]})")
    parser.add_argument("--dry-run", action="store_true", help="Use in-memory store (zero external writes)")
    parser.add_argument("--mongo-uri", default=None, help="Optional MongoDB URI (ignored when --dry-run is set)")
    parser.add_argument("--label", default="cli-projection", help="Optional checkpoint label")
    parser.add_argument("--base-interval", type=int, default=None, help="Override D6 base checkpoint interval")
    parser.add_argument("--rewind", type=int, default=None, help="Optionally rewind to a committed checkpoint version")
    args = parser.parse_args(argv)

    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    rows = raw["items"] if isinstance(raw, dict) and "items" in raw else raw
    records = [AgentRecord.from_row(row) for row in rows]
    store = _build_store(None if args.dry_run else args.mongo_uri)

    snapshot = agent_records_snapshot(
        records,
        store,
        label=args.label,
        base_interval=args.base_interval,
    )
    out: dict[str, Any] = {
        "dryRun": bool(args.dry_run or not args.mongo_uri),
        "snapshot": snapshot,
        "status": agent_records_status(store),
    }
    if args.rewind is not None:
        out["rewind"] = agent_records_rewind(store, version=args.rewind)

    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
