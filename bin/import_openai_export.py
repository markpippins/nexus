#!/usr/bin/env python3
"""Import a sharded official ChatGPT export into Assembly's Transcripts forum.

The official ChatGPT data export now stores conversations in sharded JSON
arrays under ``Conversations/conversations-NNN.json`` (listed by
``export_manifest.json``).  Each conversation is a mapping tree rooted at
``current_node``.  That is different from the old single-conversation JSON
shape accepted by ``legacy/bin/chatgpt_json_parser.py`` and from the
third-party ``chat-export`` markdown pull that populated the forum previously.

This utility:

* reads the export manifest and all conversation shards;
* follows each conversation's active ``current_node`` -> parent chain;
* keeps user/assistant text and multimodal text; it skips hidden/internal
  thoughts and reasoning recaps;
* deduplicates against existing Nebula harvests by
  ``metadata.conversation_id`` and against existing Transcripts forum threads
  by title, so overlapping content is not imported twice;
* writes an absorb-compatible harvest (with the same docklang shape) and one
  Transcripts forum thread with one comment per turn.

Dry-run is the default.  Use ``--apply`` to write.

Usage:
  python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export
  python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export --apply --limit 1
  python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export --apply

Environment:
  NEBULA_API    default http://localhost:3101/api
  ASSEMBLY_API  default http://localhost:3107/api
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_ABSORB_ROOT = REPO_ROOT / "python" / "absorb"
if str(_ABSORB_ROOT) not in sys.path:
    sys.path.insert(0, str(_ABSORB_ROOT))

from absorb.docklang import compile_docklang  # noqa: E402
from absorb.segmenter import annotate_title_pivots, segment  # noqa: E402

DEFAULT_NEBULA_API = os.environ.get("NEBULA_API", "http://localhost:3101/api")
DEFAULT_ASSEMBLY_API = os.environ.get("ASSEMBLY_API", "http://localhost:3107/api")
DEFAULT_FORUM = "transcripts"
DEFAULT_AUTHOR = "engineer-ii"
DEFAULT_PROFILE_ID = "openai-export-json"
DEFAULT_PROFILE_VERSION = 1
MAX_COMMENT_BODY = 100_000
MAX_TITLE = 500
PAGE_SIZE = 100


class ExportImportError(RuntimeError):
    """Fatal or per-conversation import error."""


# ── HTTP helpers ─────────────────────────────────────────────────────


def _request_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    timeout: int = 60,
) -> dict | list:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace") or "{}"
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise ExportImportError(f"{method} {url} -> HTTP {exc.code}: {body[:400]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise ExportImportError(f"{method} {url} failed: {exc}") from exc


def _get_json(url: str, timeout: int = 60) -> dict | list:
    return _request_json(url, timeout=timeout)


def _post_json(url: str, payload: dict, timeout: int = 60) -> dict:
    result = _request_json(url, method="POST", payload=payload, timeout=timeout)
    return result if isinstance(result, dict) else {"items": result}


def _delete_url(url: str, timeout: int = 30) -> bool:
    try:
        req = urllib.request.Request(url, method="DELETE")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status < 300
    except Exception:
        return False


def _extract_id(data: dict) -> str:
    for key in ("id", "threadId", "harvestId"):
        if data.get(key):
            return str(data[key])
    for nested in ("thread", "harvest"):
        item = data.get(nested)
        if isinstance(item, dict) and item.get("id"):
            return str(item["id"])
    return ""


# ── Export parsing ───────────────────────────────────────────────────


def find_conversations_dir(export_path: str) -> Path:
    """Return the directory containing export_manifest.json."""
    root = Path(export_path).expanduser().resolve()
    candidates = [root / "Conversations", root]
    for candidate in candidates:
        if (candidate / "export_manifest.json").is_file():
            return candidate
    raise ExportImportError(
        f"{root}: no Conversations/export_manifest.json (or export_manifest.json) found"
    )


def _conversation_shards(conv_dir: Path) -> list[Path]:
    manifest_path = conv_dir / "export_manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExportImportError(f"cannot read {manifest_path}: {exc}") from exc

    logical = manifest.get("logical_files") or {}
    conv_entry = logical.get("conversations.json")
    names: list[str] = []
    if isinstance(conv_entry, dict):
        files = conv_entry.get("files")
        if isinstance(files, list):
            names = [str(name) for name in files if name]
    if not names:
        names = sorted(p.name for p in conv_dir.glob("conversations-*.json"))

    if not names:
        raise ExportImportError(f"{conv_dir}: manifest lists no conversation shards")

    shards: list[Path] = []
    for name in names:
        path = conv_dir / name
        if not path.is_file():
            raise ExportImportError(f"manifest shard missing: {path}")
        shards.append(path)
    return shards


def iter_conversations(export_path: str):
    """Yield ``(shard_name, conversation)`` for every conversation in the export."""
    conv_dir = find_conversations_dir(export_path)
    for shard in _conversation_shards(conv_dir):
        try:
            data = json.loads(shard.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExportImportError(f"cannot read shard {shard}: {exc}") from exc
        if not isinstance(data, list):
            raise ExportImportError(
                f"{shard}: expected a JSON array of conversations, got {type(data).__name__}"
            )
        for conv in data:
            if isinstance(conv, dict):
                yield shard.name, conv


def _ts_to_iso(value) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace(
            "+00:00", "Z"
        )
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def extract_text(content: dict | None) -> str:
    """Extract human-readable text from one ChatGPT message content object."""
    content = content or {}
    content_type = content.get("content_type", "")
    if content_type not in ("text", "multimodal_text"):
        # thoughts / reasoning_recap / code / execution_output are internal.
        return ""
    parts = content.get("parts") or []
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict):
            pct = part.get("content_type", "")
            if pct == "audio_transcription":
                text = part.get("text") or ""
                if text:
                    out.append(text)
            elif pct == "image_asset_pointer":
                out.append(f"[Image: {part.get('asset_pointer') or '?'}]")
            elif pct == "real_time_user_audio_video_asset_pointer":
                out.append("[Video]")
            elif pct in ("text", "input_text", "output_text") and part.get("text"):
                out.append(str(part["text"]))
    return "\n".join(x for x in out if x)


def parse_conversation(conv: dict, shard_name: str = "") -> dict:
    """Convert one exported conversation into an absorb-style document."""
    mapping = conv.get("mapping") or {}
    current = conv.get("current_node")
    node = mapping.get(current) if isinstance(mapping, dict) else None
    path: list[dict] = []
    seen: set[str] = set()
    while isinstance(node, dict):
        node_id = node.get("id") or ""
        if node_id and node_id in seen:
            break
        if node_id:
            seen.add(node_id)
        path.append(node)
        parent_id = node.get("parent")
        node = mapping.get(parent_id) if parent_id else None
    path.reverse()

    turns: list[dict] = []
    for node in path:
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        role = (message.get("author") or {}).get("role")
        if role not in ("user", "assistant"):
            continue
        text = extract_text(message.get("content")).strip()
        if not text:
            continue
        turns.append(
            {
                "index": len(turns),
                "role": role,
                "content_md": text,
                "ts": _ts_to_iso(message.get("create_time")),
            }
        )

    conversation_id = conv.get("conversation_id") or conv.get("id") or ""
    title = (conv.get("title") or "").strip() or "Untitled Conversation"
    created_at = _ts_to_iso(conv.get("create_time"))
    updated_at = _ts_to_iso(conv.get("update_time"))
    return {
        "title": title,
        "metadata": {
            "conversation_id": conversation_id,
            "created_at": created_at,
            "updated_at": updated_at,
            "default_model_slug": conv.get("default_model_slug"),
            "source_shard": shard_name,
            "source_date": (created_at[:10] if created_at else None),
        },
        "turns": turns,
    }


def render_markdown(doc: dict) -> str:
    """Render an absorb-compatible markdown view of a parsed conversation."""
    meta = doc.get("metadata") or {}
    title = doc.get("title") or "Untitled Conversation"
    created = meta.get("created_at") or ""
    updated = meta.get("updated_at") or ""
    lines = [
        "---",
        f'title: "{title.replace(chr(34), chr(39))}"',
        f"id: {meta.get('conversation_id') or ''}",
        f"create_time: {created}",
        f"update_time: {updated}",
        "---",
        "",
        f"# {title}",
        "",
    ]
    for turn in doc.get("turns") or []:
        label = "User" if turn.get("role") == "user" else "Assistant"
        lines.extend([f"## {label}", "", turn.get("content_md") or "", ""])
    return "\n".join(lines)


def build_harvest_payload(
    doc: dict,
    shard_name: str,
    conv_dir: Path,
    profile_id: str = DEFAULT_PROFILE_ID,
    profile_version: int = DEFAULT_PROFILE_VERSION,
) -> tuple[dict, dict]:
    """Build (nebula harvest payload, docklang) for one conversation."""
    turns = doc.get("turns") or []
    segs = annotate_title_pivots(
        doc.get("title") or "", turns, segment(turns, drift_threshold=0.08)
    )
    source_text = render_markdown(doc)
    content_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    conversation_id = (doc.get("metadata") or {}).get("conversation_id") or ""
    source_path = f"{conv_dir / shard_name}#{conversation_id}"

    extra_meta = {
        "absorb_profile_id": profile_id,
        "absorb_profile_version": profile_version,
        "conversation_id": conversation_id,
        "source_date": (doc.get("metadata") or {}).get("source_date"),
        "content_hash": content_hash,
    }
    dock = compile_docklang(doc, segs, extra_meta=extra_meta)
    payload = {
        "sourcePath": source_path,
        "sourceFilename": doc.get("title") or "Untitled Conversation",
        "model": f"absorb/{profile_id}",
        "sourceText": source_text,
        "docklang": dock,
        "tags": ["absorb", profile_id],
        "metadata": {
            "absorb_profile_id": profile_id,
            "absorb_profile_version": profile_version,
            "conversation_id": conversation_id,
            "source_date": (doc.get("metadata") or {}).get("source_date"),
            "content_hash": content_hash,
            "segments": len(segs),
        },
        "sourceHash": content_hash,
        "fileSize": len(source_text),
    }
    return payload, dock


def _persist_absorb(
    doc: dict, payload: dict, dock: dict, pg_dsn: str,
) -> str:
    """Idempotently upsert one import into the existing absorb schema."""
    try:
        import psycopg
        connect = psycopg.connect
    except ImportError:
        try:
            import psycopg2
            connect = psycopg2.connect
        except ImportError as exc:
            raise ExportImportError("--persist-absorb requires psycopg or psycopg2") from exc

    meta = doc.get("metadata") or {}
    with connect(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO absorb.documents
                   (profile_id, profile_version, source_path, content_hash,
                    conversation_id, title, metadata, source_date)
                   VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                   ON CONFLICT (profile_id, content_hash) DO UPDATE SET
                     profile_version=EXCLUDED.profile_version,
                     source_path=EXCLUDED.source_path,
                     conversation_id=EXCLUDED.conversation_id,
                     title=EXCLUDED.title, metadata=EXCLUDED.metadata,
                     source_date=EXCLUDED.source_date
                   RETURNING id""",
                (payload["model"].removeprefix("absorb/"),
                 dock["metadata"].get("absorb_profile_version", DEFAULT_PROFILE_VERSION),
                 payload["sourcePath"], payload["sourceHash"],
                 meta.get("conversation_id"), doc.get("title") or "Untitled Conversation",
                 json.dumps(meta), meta.get("source_date")),
            )
            document_id = str(cur.fetchone()[0])
            for turn in doc.get("turns") or []:
                cur.execute(
                    """INSERT INTO absorb.turns
                       (document_id, turn_index, role, content_md, ts)
                       VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (document_id, turn_index) DO UPDATE SET
                         role=EXCLUDED.role, content_md=EXCLUDED.content_md, ts=EXCLUDED.ts""",
                    (document_id, turn["index"], turn["role"], turn["content_md"],
                     turn.get("ts") or meta.get("created_at")),
                )
            for segment_row in dock.get("discourse_units") or []:
                provenance = segment_row["provenance"]
                cur.execute(
                    """INSERT INTO absorb.segments
                       (document_id, seg_index, start_turn, end_turn, arc_type,
                        boundary_reason, heading, is_filler)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (document_id, seg_index) DO UPDATE SET
                         start_turn=EXCLUDED.start_turn, end_turn=EXCLUDED.end_turn,
                         boundary_reason=EXCLUDED.boundary_reason,
                         heading=EXCLUDED.heading, is_filler=EXCLUDED.is_filler""",
                    (document_id, provenance["segment_index"], provenance["start_turn"],
                     provenance["end_turn"], "discourse-arc", provenance.get("boundary_reason"),
                     segment_row.get("heading"), provenance.get("is_filler", [])),
                )
    return document_id


def _segment_set_payload(
    doc: dict, payload: dict, segment_row: dict, harvest_id: str,
) -> dict:
    provenance = segment_row["provenance"]
    conversation_id = (doc.get("metadata") or {}).get("conversation_id") or ""
    metadata = {
        "conversation_id": conversation_id,
        "harvest_id": harvest_id,
        "pivot_from_title": provenance.get("pivot_from_title", False),
        "title_overlap": provenance.get("title_overlap", 0.0),
        "turn_range": provenance.get(
            "turn_range", [provenance["start_turn"], provenance["end_turn"]]
        ),
    }
    return {
        "name": segment_row.get("heading") or f"Segment {provenance['segment_index']}",
        "description": segment_row.get("body") or "",
        "metadata": metadata,
        "members": [],
    }


def _write_segment_set(substance_api: str, segment_set: dict) -> dict:
    return _post_json(f"{substance_api.rstrip('/')}/segment-sets", segment_set)


def build_thread_body(doc: dict, dock: dict, source_path: str, profile_id: str) -> str:
    meta = doc.get("metadata") or {}
    return (
        f"Ingested by **absorb** · profile `{profile_id}` "
        f"v{DEFAULT_PROFILE_VERSION} · {dock.get('turn_count', 0)} turns / "
        f"{dock.get('segment_count', 0)} segments\n\n"
        f"Conversation ID: `{meta.get('conversation_id') or ''}`\n\n"
        f"Source: `{source_path}`"
    )


def turn_comment_body(role: str, content: str) -> str:
    label = "User" if role == "user" else "Assistant"
    body = f"**[{label}]**\n\n{content}"
    if len(body) > MAX_COMMENT_BODY:
        body = body[:MAX_COMMENT_BODY] + "\n\n…(truncated)"
    return body


# ── Existing-state lookups ──────────────────────────────────────────


def fetch_harvests(nebula_api: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        data = _get_json(f"{nebula_api}/harvests?page={page}&pageSize={PAGE_SIZE}")
        batch = data.get("items") if isinstance(data, dict) else data
        if not batch:
            break
        batch = batch if isinstance(batch, list) else []
        items.extend(batch)
        total = data.get("total") if isinstance(data, dict) else None
        if total is not None and len(items) >= int(total):
            break
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return items


def existing_conversation_ids(harvests: list[dict]) -> set[str]:
    ids: set[str] = set()
    for harvest in harvests:
        meta = harvest.get("metadata") or {}
        if isinstance(meta, dict):
            cid = meta.get("conversation_id")
            if cid:
                ids.add(str(cid))
        cid = harvest.get("conversationId")
        if cid:
            ids.add(str(cid))
    return ids


def fetch_forum_threads(assembly_api: str, slug: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    quoted = urllib.parse.quote(slug, safe="")
    while True:
        data = _get_json(
            f"{assembly_api}/forums/{quoted}/threads?page={page}&pageSize={PAGE_SIZE}"
        )
        batch = data.get("items") if isinstance(data, dict) else data
        if not batch:
            break
        batch = batch if isinstance(batch, list) else []
        items.extend(batch)
        total = data.get("total") if isinstance(data, dict) else None
        if total is not None and len(items) >= int(total):
            break
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return items


def resolve_assembly_user(assembly_api: str, alias: str) -> str:
    users = _get_json(f"{assembly_api}/users")
    items = users if isinstance(users, list) else (users.get("items") or [])
    for user in items:
        if (user.get("alias") or user.get("name")) == alias:
            return str(user.get("id") or "")
    raise ExportImportError(f"Assembly user {alias!r} not found")


def verify_forum(assembly_api: str, slug: str) -> str:
    quoted = urllib.parse.quote(slug, safe="")
    forum = _get_json(f"{assembly_api}/forums/by-slug/{quoted}")
    if not isinstance(forum, dict) or not forum.get("id"):
        raise ExportImportError(f"Assembly forum {slug!r} not found")
    return str(forum["id"])


# ── Import ──────────────────────────────────────────────────────────


def _create_thread(
    assembly_api: str,
    slug: str,
    title: str,
    body: str,
    user_id: str,
    alias: str,
) -> str:
    quoted = urllib.parse.quote(slug, safe="")
    response = _post_json(
        f"{assembly_api}/forums/{quoted}/threads",
        {
            "title": title[:MAX_TITLE],
            "body": body,
            "postedById": user_id,
            "role": alias,
            "model": "absorb",
        },
    )
    thread_id = _extract_id(response)
    if not thread_id:
        raise ExportImportError(f"thread creation returned no id: {response}")
    return thread_id


def _post_comments(
    assembly_api: str,
    thread_id: str,
    turns: list[dict],
    user_id: str,
    alias: str,
) -> int:
    posted = 0
    for turn in turns:
        _post_json(
            f"{assembly_api}/forums/threads/{thread_id}/comments",
            {
                "body": turn_comment_body(turn.get("role", ""), turn.get("content_md", "")),
                "postedById": user_id,
                "role": alias,
                "model": "absorb",
            },
        )
        posted += 1
        time.sleep(0.01)
    return posted


def _create_harvest(nebula_api: str, payload: dict) -> str:
    response = _post_json(f"{nebula_api}/harvests", payload)
    harvest_id = _extract_id(response)
    if not harvest_id:
        raise ExportImportError(f"harvest creation returned no id: {response}")
    return harvest_id


def import_openai_export(
    export_path: str,
    *,
    apply: bool = False,
    limit: int = 0,
    conversation_ids: set[str] | None = None,
    nebula_api: str = DEFAULT_NEBULA_API,
    assembly_api: str = DEFAULT_ASSEMBLY_API,
    forum_slug: str = DEFAULT_FORUM,
    author: str = DEFAULT_AUTHOR,
    profile_id: str = DEFAULT_PROFILE_ID,
    verbose: bool = False,
    persist_absorb: bool = False,
    pg_dsn: str | None = None,
    substance_api: str | None = None,
    absorb_writer=None,
    segment_set_writer=None,
) -> dict:
    """Import missing conversations from ``export_path``.

    Returns a summary dict; raises ExportImportError on fatal setup errors.
    Per-conversation write failures are counted in ``errors``.
    """
    conv_dir = find_conversations_dir(export_path)
    shards = _conversation_shards(conv_dir)
    verify_forum(assembly_api, forum_slug)
    user_id = resolve_assembly_user(assembly_api, author)

    harvests = fetch_harvests(nebula_api)
    existing_ids = existing_conversation_ids(harvests)
    existing_titles = {
        str(t.get("title") or "") for t in fetch_forum_threads(assembly_api, forum_slug)
    }

    summary = {
        "export": str(conv_dir.parent),
        "shards": len(shards),
        "total": 0,
        "already_ingested": 0,
        "existing_thread_title": 0,
        "duplicate_id_in_export": 0,
        "no_turns": 0,
        "candidates": 0,
        "would_import": 0,
        "imported": 0,
        "deferred_by_limit": 0,
        "errors": 0,
        "turns": 0,
        "comments": 0,
        "segment_sets": 0,
        "results": [],
    }

    seen_ids: set[str] = set()
    selected = 0
    for shard_name, conv in iter_conversations(str(conv_dir)):
        summary["total"] += 1
        cid = str(conv.get("conversation_id") or conv.get("id") or "")
        if not cid:
            summary["no_turns"] += 1
            continue
        if cid in seen_ids:
            summary["duplicate_id_in_export"] += 1
            continue
        seen_ids.add(cid)

        if conversation_ids and cid not in conversation_ids:
            continue

        # Fast path for the expected overlap: skip before parsing the branch.
        if cid in existing_ids:
            summary["already_ingested"] += 1
            continue

        doc = parse_conversation(conv, shard_name)
        turns = doc.get("turns") or []
        if not turns:
            summary["no_turns"] += 1
            continue
        title = doc["title"]
        if title in existing_titles:
            summary["existing_thread_title"] += 1
            if verbose:
                print(f"  [skip:title] {title[:70]} ({cid})")
            continue

        summary["candidates"] += 1
        if limit > 0 and selected >= limit:
            summary["deferred_by_limit"] += 1
            continue
        selected += 1
        summary["would_import"] += 1

        payload, dock = build_harvest_payload(
            doc, shard_name, conv_dir, profile_id=profile_id
        )
        source_path = payload["sourcePath"]

        if not apply:
            summary["turns"] += len(turns)
            if verbose:
                print(
                    f"  [dry] {title[:70]} — {len(turns)} turns, "
                    f"{dock.get('segment_count', 0)} segments"
                )
            continue

        thread_id = ""
        harvest_id = ""
        try:
            thread_id = _create_thread(
                assembly_api,
                forum_slug,
                title,
                build_thread_body(doc, dock, source_path, profile_id),
                user_id,
                author,
            )
            comment_count = _post_comments(
                assembly_api, thread_id, turns, user_id, author
            )
            harvest_id = _create_harvest(nebula_api, payload)
            if absorb_writer or persist_absorb:
                if absorb_writer:
                    absorb_writer(doc, payload, dock)
                elif not pg_dsn:
                    raise ExportImportError(
                        "--persist-absorb requires --pg-dsn (or an absorb_writer callback)"
                    )
                else:
                    _persist_absorb(doc, payload, dock, pg_dsn)
            if segment_set_writer or substance_api:
                writer = segment_set_writer
                for unit in dock.get("discourse_units") or []:
                    segment_set = _segment_set_payload(doc, payload, unit, harvest_id)
                    if writer:
                        writer(segment_set)
                    else:
                        _write_segment_set(substance_api, segment_set)
                    summary["segment_sets"] += 1
        except Exception as exc:  # noqa: BLE001
            if harvest_id:
                _delete_url(f"{nebula_api}/harvests/{harvest_id}")
            if thread_id:
                _delete_url(f"{assembly_api}/forums/threads/{thread_id}")
            summary["errors"] += 1
            summary["results"].append(
                {"conversation_id": cid, "title": title, "status": "error", "error": str(exc)}
            )
            print(f"  [ERR] {title[:70]}: {exc}", file=sys.stderr)
            continue

        existing_ids.add(cid)
        existing_titles.add(title)
        summary["imported"] += 1
        summary["turns"] += len(turns)
        summary["comments"] += comment_count
        summary["results"].append(
            {
                "conversation_id": cid,
                "title": title,
                "status": "imported",
                "thread_id": thread_id,
                "harvest_id": harvest_id,
                "turns": len(turns),
                "segments": dock.get("segment_count", 0),
            }
        )
        print(
            f"  [imported] {title[:60]} — {len(turns)} turns, "
            f"{dock.get('segment_count', 0)} segments | "
            f"thread={thread_id} harvest={harvest_id}"
        )

    return summary


def print_summary(summary: dict, *, apply: bool) -> None:
    print(f"Export: {summary['export']} ({summary['shards']} shard(s))")
    print(f"Conversations in export: {summary['total']}")
    print(f"Already ingested by conversation_id: {summary['already_ingested']}")
    print(f"Already present by forum title: {summary['existing_thread_title']}")
    print(f"Duplicate conversation_id inside export: {summary['duplicate_id_in_export']}")
    print(f"Conversations with no turns: {summary['no_turns']}")
    print(f"Candidates not yet ingested: {summary['candidates']}")
    if apply:
        print(f"Imported: {summary['imported']}")
        print(f"Turns imported: {summary['turns']}")
        print(f"Comments posted: {summary['comments']}")
    else:
        print(f"Would import: {summary['would_import']} (turns: {summary['turns']})")
    if summary["deferred_by_limit"]:
        print(f"Deferred by --limit: {summary['deferred_by_limit']}")
    if summary["errors"]:
        print(f"Errors: {summary['errors']}")
    if not apply:
        print("DRY RUN — pass --apply to write to Nebula and Assembly.")


def _parse_id_filter(values: list[str] | None) -> set[str]:
    ids: set[str] = set()
    for value in values or []:
        for part in value.split(","):
            if part.strip():
                ids.add(part.strip())
    return ids


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export_path", help="Path to the exported ChatGPT folder (contains Conversations/)")
    ap.add_argument("--apply", action="store_true", help="Write harvests and Transcripts forum threads")
    ap.add_argument("--limit", type=int, default=0, help="Max new conversations to import (0 = all)")
    ap.add_argument("--conversation-id", action="append", default=None,
                    help="Only these conversation IDs (repeatable or comma-separated)")
    ap.add_argument("--nebula-api", default=DEFAULT_NEBULA_API)
    ap.add_argument("--assembly-api", default=DEFAULT_ASSEMBLY_API)
    ap.add_argument("--forum", default=DEFAULT_FORUM)
    ap.add_argument("--author", default=DEFAULT_AUTHOR)
    ap.add_argument("--profile-id", default=DEFAULT_PROFILE_ID)
    ap.add_argument("--persist-absorb", action="store_true",
                    help="Upsert documents, turns, and segments into absorb")
    ap.add_argument("--pg-dsn", default=os.environ.get("ABSORB_PG_DSN"),
                    help="PostgreSQL DSN used with --persist-absorb")
    ap.add_argument("--substance-api", default=os.environ.get("SUBSTANCE_API"),
                    help="Substance API base URL for pivot segment sets")
    ap.add_argument("--verbose", action="store_true", help="Show candidate and skipped lines")
    args = ap.parse_args(argv)

    try:
        summary = import_openai_export(
            args.export_path,
            apply=args.apply,
            limit=args.limit,
            conversation_ids=_parse_id_filter(args.conversation_id),
            nebula_api=args.nebula_api.rstrip("/"),
            assembly_api=args.assembly_api.rstrip("/"),
            forum_slug=args.forum,
            author=args.author,
            profile_id=args.profile_id,
            verbose=args.verbose,
            persist_absorb=args.persist_absorb,
            pg_dsn=args.pg_dsn,
            substance_api=args.substance_api.rstrip("/") if args.substance_api else None,
        )
    except ExportImportError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print_summary(summary, apply=args.apply)
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
