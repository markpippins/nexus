# Importing the new ChatGPT export into Assembly Transcripts

## Investigation

The export at `/home/codex/dev/OpenAI-export` is the official ChatGPT data
export in its sharded JSON form. It is not the old single-conversation JSON
or markdown shape that `chat-export` and the legacy parser used.

- `Conversations/export_manifest.json` (`version: 1`) lists logical
  `conversations.json` as 16 shards: `conversations-000.json` through
  `conversations-015.json`.
- Each shard is a JSON array, not one conversation object. The export has
  1,509 conversations total.
- Each conversation has `conversation_id`, `title`, `create_time`,
  `update_time`, `current_node`, and a `mapping` tree of nodes with
  `id`, `parent`, and `message`.
- The active transcript is the path from `current_node` back through
  `parent` to the root. Other branches are orphaned.
- Messages use `author.role` (`user` or `assistant`) and
  `content.content_type`. Text turns are `text` or `multimodal_text`.
  `thoughts` and `reasoning_recap` are internal and are skipped.
  `multimodal_text` can contain `audio_transcription`,
  `image_asset_pointer`, or `real_time_user_audio_video_asset_pointer`;
  these become text or `[Image: ...]` / `[Video]` placeholders.
- The legacy parser did not handle a top-level JSON array of conversations,
  and the old `chat-export` puller relied on ChatGPT backend API endpoints
  that have changed. The new export does not need an API token.

## Overlap with existing Assembly content

Assembly's `transcripts` forum already has 1,370 threads, mostly from the
old `chat-export` markdown profile. Existing harvests carry
`metadata.conversation_id`, which matches the IDs in the official export.

At investigation time:

- 1,351 conversation IDs in the new export already exist in Nebula harvests.
- 158 conversations are missing from Nebula (39 old `chat-export` markdown
  files that were never harvested, plus 119 net-new conversations).
- None of the 158 missing titles collide with the 1,370 existing Transcripts
  thread titles.

The importer deduplicates by `metadata.conversation_id` and also skips a
title if it is already an existing Transcripts thread. It does not update or
delete existing overlapping records.

## Utility

`bin/import_openai_export.py`:

- reads `export_manifest.json` and its shards;
- extracts active-branch user/assistant turns;
- emits an absorb-compatible harvest (`absorb/openai-export-json` profile,
  `docklang` with discourse units) through Nebula;
- creates one plain-titled thread in the `transcripts` forum with one
  `**[User]**` / `**[Assistant]**` comment per turn, matching the existing
  chat-export threads;
- writes a canonical markdown view in the harvest `sourceText` and uses its
  SHA-256 as `content_hash` / `sourceHash`;
- is dry-run by default, supports `--limit` and `--conversation-id`, and
  writes only with `--apply`;
- rolls back a thread/harvest pair if a write fails.

### Usage

```bash
# Preview counts and overlap (no writes)
python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export

# Import one conversation first
python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export --apply --limit 1

# Import all missing conversations (overlap is skipped)
python3 bin/import_openai_export.py /home/codex/dev/OpenAI-export --apply
```

Environment overrides: `NEBULA_API` (default `http://localhost:3101/api`)
and `ASSEMBLY_API` (default `http://localhost:3107/api`).
