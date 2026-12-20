#!/usr/bin/env python3
"""Stage 1 — hourly shortlist (plan 0005 / D-2026-08-23-D).

Query: compilation_readiness >= 0.7, hierarchy-mapped, not promoted/discarded.
Cap 20/batch. Posts proposal thread to planning forum + agent record +
inbox pings to:architect and to:planner. No requirements are written here.

Usage: stage1_shortlist.py [--dry-run] [--cap N]
"""
import argparse
import sys
import uuid

from promotion_cards import LEGEND, render_decision_cards

from promotion_common import (
    NEBULA, agent_record, candidate_set_identity, forum_post, get,
    inbox_ping, log, now_iso, open_batch_covering_set, save_manifest,
)

EXCLUDED_STATUS = {"promoted", "discarded", "rejected"}


def fetch_ready(cap):
    st, data = get(f"{NEBULA}/api/cpf?all=true")
    if st != 200 or not data:
        log(f"cpf query failed: {st}")
        return []
    rows = data.get("data") or []
    ready = [
        r for r in rows
        if isinstance(r.get("compilation_readiness"), (int, float))
        and r["compilation_readiness"] >= 0.7
        and (r.get("status") or "pending").lower() not in EXCLUDED_STATUS
    ]
    ready.sort(key=lambda r: -r["compilation_readiness"])
    return ready[:cap]


def attach_discovery_proposals(candidates):
    """Best-effort: annotate unmapped items with a proposed target so the
    operator can confirm with one MAP command. Never writes hierarchy ids."""
    from promotion_common import ollama_available, post

    # Gap C: identity frame (id-authoritative)
    unmapped = [c for c in candidates
                if not (c.get("system_id") or c.get("systemId"))]
    if not unmapped:
        return
    if not ollama_available():
        log(f"ollama offline — {len(unmapped)} unmapped items proposed WITHOUT discovery suggestions")
        return
    st, disc = post(
        f"{NEBULA}/api/harvest-candidates/discover",
        {"candidateIds": [c["id"] for c in unmapped], "threshold": 0.75},
        timeout=120,
    )
    if st != 200 or not disc:
        log(f"discovery unavailable ({st}) — proceeding without suggestions")
        return
    top_by_id = {
        m["id"]: ((m.get("matches") or [None])[0] or {})
        for m in (disc.get("matches") or [])
    }
    for c in unmapped:
        top = top_by_id.get(c["id"])
        if top:
            c["proposed_target"] = (
                f"{top.get('name')} (sim {float(top.get('similarity') or 0):.2f})"
            )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--cap", type=int, default=20)
    args = ap.parse_args()

    candidates = fetch_ready(args.cap)
    if not candidates:
        log("shortlist empty (no non-promoted candidates >= 0.7) — nothing to propose")
        return 0
    attach_discovery_proposals(candidates)

    # ── ST.01 duplicate-emission guard ──────────────────────────────────
    # Prevent stage 1 from re-emitting an already-open candidate set. The set
    # identity is deterministic (sha256 over sorted candidate UUIDs); if an
    # open batch already covers the same set, the hourly retry is IDEMPOTENT
    # (no new batch). A materially changed set or a lifecycle transition (the
    # covering batch became executed) yields a different identity / no open
    # match and MAY emit. Historical manifests are never deleted or rewritten.
    set_identity = candidate_set_identity(candidates)
    existing = open_batch_covering_set(set_identity)
    if existing:
        existing_bid = existing.get("batch_id")
        log(
            f"ST.01 guard: candidate-set {set_identity[:12]} already open as "
            f"batch {existing_bid} (thread {existing.get('thread_id')}) — "
            f"skipping duplicate emission (idempotent, no new batch)"
        )
        if not args.dry_run:
            agent_record(
                f"promotion-flow ST.01 guard: set {set_identity[:12]} already open as batch {existing_bid}",
                (
                    f"Duplicate-emission guard blocked a new batch for candidate-set "
                    f"`{set_identity}`.\n"
                    f"- covering open batch: {existing_bid} (thread {existing.get('thread_id')})\n"
                    f"- candidates in set: {len(candidates)}\n"
                    f"- action: skipped (idempotent no-op) — no new batch created\n"
                    f"- ST.01 (wave 6): deterministic guard against re-emitting an open set"
                ),
                ["spec:promotion-flow", "ST.01", "type:guard", "status:resolved",
                 f"batch:{existing_bid}", "idempotent-skip"],
            )
        return 0

    batch_id = uuid.uuid4().hex[:8]

    cards = render_decision_cards(candidates)
    body = (
        f"**Promotion batch `{batch_id}`** — {len(candidates)} candidate(s) at readiness >= 0.7. "
        f"Per D-2026-08-23-D + amendment e4e9082e this thread is the operator gate, "
        f"rendered as per-item DECISION CARDS. One click per card; no prose required.\n\n"
        f"{cards}\n"
        f"{LEGEND}\n\nCandidate set `{set_identity}`"
    )

    manifest = {
        "batch_id": batch_id,
        "created_at": now_iso(),
        "thread_title": f"[promotion-batch {batch_id}] {len(candidates)} candidates ready for gate",
        "forum": "planning",
        "card_format": True,
        "set_identity": set_identity,
        "candidates": [
            {
                "id": c["id"],
                "title": c.get("title"),
                "readiness": c["compilation_readiness"],
                "system_name": c.get("system_name"),
                "subsystem_name": c.get("subsystem_name"),
                "systemId": c.get("system_id") or c.get("systemId"),
                "subsystemId": c.get("subsystem_id") or c.get("subsystemId"),
                "mapped_confirmed": bool(c.get("system_id") or c.get("systemId")),
                "struck": False,
                "promoted": False,
            }
            for c in candidates
        ],
        "verdicts_seen": [],
    }

    if args.dry_run:
        log(f"DRY RUN: would open batch {batch_id} with {len(candidates)} items")
        print(body)
        return 0

    st, thread = forum_post("planning", manifest["thread_title"], body)
    if st != 201:
        log(f"failed to post batch thread: {st} {thread}")
        return 1
    manifest["thread_id"] = thread["id"]
    save_manifest(batch_id, manifest)

    audit = (
        f"# Stage-1 shortlist batch {batch_id}\n\n"
        f"- proposed: {len(candidates)} (cap {args.cap})\n"
        f"- thread: planning forum {manifest['thread_id']}\n"
        f"- gate: operator approval required per item set\n"
    )
    agent_record(
        f"promotion-batch {batch_id}: shortlist proposed ({len(candidates)} items)",
        audit,
        ["spec:promotion-flow", "planRef:0005", f"batch:{batch_id}",
         "type:approval-request", "status:open", "to:architect", "to:planner"],
    )
    for role in ("architect", "planner"):
        inbox_ping(
            role,
            f"operator gate needed: promotion-batch {batch_id} ({len(candidates)} items) awaiting individual card selections",
            ["spec:promotion-flow", "planRef:0005", f"batch:{batch_id}", "type:approval-request"],
        )
    log(f"batch {batch_id} posted with {len(candidates)} items -> thread {manifest['thread_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
