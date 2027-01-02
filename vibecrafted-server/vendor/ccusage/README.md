# Vendored `ccusage` crates

Minimal vendored subset of [`ccusage`](https://github.com/ccusage/ccusage) used in-process by `vibecrafted-server/control-core`.

- **Upstream**: `https://github.com/ccusage/ccusage`
- **Pinned revision**: `c4177eeb6f037bcfcdfe948c78699fb437399b41`
- **License**: MIT (see [`LICENSE`](./LICENSE))

## Included crates

- `crates/ccusage-cli`
- `crates/ccusage-terminal`
- `crates/ccusage-core`
- `adapters/common`
- `adapters/antigravity`
- `adapters/claude`
- `adapters/codex`
- `adapters/copilot`
- `adapters/grok`
- `adapters/kimi`

All manifests were de-workspaced (explicit versions/features matching `vibecrafted-server/Cargo.lock`, local relative `path` links, no dev-dependencies or unused workspace crates).

## Local modifications

1. **Per-file cache API** across all 6 adapters (`discover_*_files` / `discover_db_paths`, `parse_*_file` / `parse_db_file`, `finalize_*_files` / `finalize_events` / `aggregate_cached_files`) with `Clone + Debug + Serialize + Deserialize` cached records, while preserving 100% backward compatibility of `load_entries*` / `load_groups` for bit-for-bit parity tests.
2. **Serializable core value types** (`ccusage-core`: `Serialize`/`Deserialize` on `TimestampMs`, `Serialize` on `UsageEntry`, `UsageMessage`, `TokenUsageRaw`, `CacheCreationRaw`, `Speed`).
3. **Zero-write SQLite open for Antigravity** (`adapters/antigravity`): opens conversation DBs via SQLite URI `file:<encoded-path>?mode=ro&immutable=1` (`OpenFlags::with_uri`) whenever `<path>-wal` does not exist or has length `0`, preventing SQLite from creating/modifying `.db-shm` sidecars; falls back to standard read-only open when `<path>-wal` is non-empty.
4. **Single-pass Codex file parsing + filename-UUID parent lookup** (`adapters/codex`): `parse_codex_file` extracts `session_meta`, rewritten-burst anchor, usage events, and compaction history in a single stream pass; `CodexReplayPlan::for_bounded_files` prefers matching `parent_id` by rollout filename UUID (`rollout-...-<uuid>.jsonl[.zst]`) before falling back to scanning metadata of all files.
5. **Incremental Codex usage** (`adapters/codex`). `discover_codex_files_with_session_ids` returns the ordered paths and source-relative identifiers chosen during discovery. `parse_codex_file_with_session_id` uses that same selection when reading a changed file. `session_dedupe_hash` exposes the session-mode reducer's existing in-process key so files that can share a usage record are processed together.

## Codex cache contract

The server keeps per-file metadata and completed session rows in memory between collections. The compressed shards retain their existing format. A restart builds the in-memory index while streaming the shards. Unchanged files are checked by their stamps, source-relative IDs and discovery order. A pricing policy change or a change in relative source order triggers a full reduction.

During a full session reduction, ordinary usage keys for a session whose raw ID hash and length occur in only one discovered file are deduplicated and released per file. Response IDs and ordinary keys shared by files remain global. Event IDs restored from cache are normalized to the discovered file ID, matching source parsing. Missing file IDs disable the per-file optimization. Other report kinds and the default reducer retain their existing behavior.

After an edit the collector refreshes the affected shards and recomputes sessions connected by the previous or current identifiers and shared response IDs. A child's replay depends on the raw history of its direct parent. Reading a parent as context does not require recomputing its other children. A verified append after every known fork can reuse the children's rows while changes to the common history require replay. Duplicate usage keys preserve discovery order, including the original timestamp spelling.

Recent writes participate in the current result and are checked again on the next pass. If a necessary shard or source stamp is inconsistent, the collector falls back to the full streaming path. A new index is published only after the projection has been saved. The reference collector used by `control-core/tests/usage_ccusage_cache_parity.rs` continues to read the original sources independently.
