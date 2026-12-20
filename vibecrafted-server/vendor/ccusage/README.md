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
