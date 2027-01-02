//! In-process provider usage, read by the `ccusage` adapters.
//!
//! Pricing comes only from the deflated snapshots in `pricing/`. This module
//! never reaches the network. Each provider keeps a sharded compressed
//! per-file cache (`ccusage-file-cache.v2/shard-XX.zst`) streamed by shard.
//! Unchanged files are verified by `stat`, and session reduction has no date
//! window truncation. Compact Codex dependencies and completed rows stay in
//! RAM. One adapter failure becomes that provider's `error` row and leaves its
//! previous projection untouched.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::{OnceLock, PoisonError};
use std::time::Instant;

use ccusage_adapter_antigravity::{
    AntigravityDbState, AntigravityProjectedEvent, AntigravityStreamReducer,
};
use ccusage_adapter_claude::{ClaudeCachedFile, ClaudeProjectedEvent, ClaudeStreamReducer};
use ccusage_adapter_codex::{CodexCachedFile, CodexStreamReducer};
use ccusage_core::cli::{AgentReportKind, CodexSpeed, CostMode, PricingOverride, SharedArgs};
use ccusage_core::pricing::{EmbeddedSnapshots, Pricing, PricingMap};
use ccusage_core::{LoadedEntry, TimestampMs};
use chrono::{DateTime, SecondsFormat};
use serde::{Deserialize, Serialize};

use crate::usage_ccusage_cache::{
    CACHE_DIR_NAME, CACHE_PARSER_VERSION, CACHE_SCHEMA_VERSION, CacheEntry, CachedProjection,
    FileCacheStore, FileStamp, HomeCacheState, ProviderCollectStats, RefreshPlan, SourceStamp,
    SqliteStamp, StampIndex, StreamingRefreshConfig, home_cache, load_shard_entries, now_unix_sec,
    path_cache_key, refresh_shards_streaming, refresh_shards_streaming_with_meta, write_atomic,
    write_atomic_if_changed,
};

mod codex_incremental;
pub(crate) use codex_incremental::CodexIncremental;
use codex_incremental::{
    CodexFileMeta, CodexReduction, add_codex_attempt, codex_correct_full_order,
    codex_incremental_snapshot, codex_parent_digest, codex_raw_ids_match,
    codex_relative_order_unchanged, codex_set_session_id, reduce_codex_incremental,
};

pub const PROJECTION_FILE: &str = "ccusage-sessions.json";
const SCHEMA: &str = "vibecrafted.ccusage-sessions.v1";
// CodexGroup has no event count. Readers only check that it is greater
// than zero, so keep one across merges.
const CODEX_EVENTS: u64 = 1;
// Bump Kimi parser version independently so existing Kimi shards written before
// `KimiCachedFile::{Wire, Config}` rebuild cleanly without invalidating other providers.
const KIMI_CACHE_PARSER_VERSION: u32 = 2;
// Invalidate v3 shards written before nullable status tracking added sealed_step_nonnull_count.
const AGY_CACHE_PARSER_VERSION: u32 = 4;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Provider {
    Claude,
    Codex,
    Grok,
    Kimi,
    Copilot,
    Agy,
}

impl Provider {
    pub const ALL: [Self; 6] = [
        Self::Claude,
        Self::Codex,
        Self::Grok,
        Self::Kimi,
        Self::Copilot,
        Self::Agy,
    ];

    #[must_use]
    pub fn agent(self) -> &'static str {
        match self {
            Self::Claude => "claude",
            Self::Codex => "codex",
            Self::Grok => "grok",
            Self::Kimi => "kimi",
            Self::Copilot => "copilot",
            Self::Agy => "agy",
        }
    }

    #[must_use]
    fn cache_parser_version(self) -> u32 {
        match self {
            Self::Kimi => KIMI_CACHE_PARSER_VERSION,
            Self::Agy => AGY_CACHE_PARSER_VERSION,
            Self::Claude | Self::Codex | Self::Grok | Self::Copilot => CACHE_PARSER_VERSION,
        }
    }

    #[must_use]
    pub fn from_agent(agent: &str) -> Option<Self> {
        match agent {
            "claude" => Some(Self::Claude),
            "codex" => Some(Self::Codex),
            "grok" => Some(Self::Grok),
            "kimi" => Some(Self::Kimi),
            "copilot" => Some(Self::Copilot),
            "agy" => Some(Self::Agy),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProviderRow {
    pub agent: &'static str,
    pub status: String,
    pub detail: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct ProjectedSession {
    pub id: String,
    pub model: String,
    pub recorded_at: String,
    pub events: u64,
    pub input: u64,
    pub cache_read: u64,
    pub cache_write: u64,
    pub output: u64,
    pub total: u64,
    pub cost_amount: Option<f64>,
    pub cost_source: String,
    pub unpriced_models: Vec<String>,
}

/// Combined status rows and per-file cache metrics for one collection cycle.
#[derive(Clone, Debug)]
pub struct CollectReport {
    pub rows: Vec<ProviderRow>,
    pub stats: Vec<ProviderCollectStats>,
}

#[derive(Serialize, Deserialize)]
struct ProjectionFile {
    schema: String,
    sessions: Vec<ProjectedSession>,
}

struct CodexSessionRow {
    projected: ProjectedSession,
    model_tokens: BTreeMap<String, u64>,
}

pub(crate) enum LoadedProjection {
    Absent,
    Empty,
    Sessions(Vec<ProjectedSession>),
    Unreadable,
}

pub(crate) fn read_projection(path: &Path) -> LoadedProjection {
    if !crate::usage::regular_file(path) {
        return LoadedProjection::Absent;
    }
    let Ok(bytes) = fs::read(path) else {
        return LoadedProjection::Unreadable;
    };
    let Ok(file) = serde_json::from_slice::<ProjectionFile>(&bytes) else {
        return LoadedProjection::Unreadable;
    };
    if file.schema != SCHEMA {
        return LoadedProjection::Unreadable;
    }
    if file.sessions.is_empty() {
        LoadedProjection::Empty
    } else {
        LoadedProjection::Sessions(file.sessions)
    }
}

/// Base-rate price for one whole-run aggregate. Tier fields are ignored:
/// a summed run says nothing about any single request's context.
pub(crate) fn price_base(
    model: &str,
    input: u64,
    cache_read: u64,
    cache_write: u64,
    output: u64,
) -> Option<f64> {
    pricing_map()
        .find(model)
        .map(|price| priced(input, output, cache_read, cache_write, &price))
}

#[must_use]
pub fn collect(home: &Path) -> Vec<ProviderRow> {
    collect_with_stats(home).rows
}

/// Runs incremental per-file collection for all six providers and returns both
/// status rows and detailed per-provider I/O and cache statistics.
#[must_use]
pub fn collect_with_stats(home: &Path) -> CollectReport {
    if catch_unwind(AssertUnwindSafe(|| {
        install_snapshots();
        let _ = pricing_map();
    }))
    .is_err()
    {
        let rows = Provider::ALL
            .into_iter()
            .map(|provider| ProviderRow {
                agent: provider.agent(),
                status: "error".to_string(),
                detail: "pricing snapshots are unavailable".to_string(),
            })
            .collect();
        let stats = Provider::ALL
            .into_iter()
            .map(|provider| ProviderCollectStats {
                provider: provider.agent().to_string(),
                ..ProviderCollectStats::default()
            })
            .collect();
        return CollectReport { rows, stats };
    }
    let shared = shared_args();
    let pricing = pricing_map();
    let mut rows = Vec::with_capacity(Provider::ALL.len());
    let mut stats = Vec::with_capacity(Provider::ALL.len());
    for provider in Provider::ALL {
        let (row, stat) = collect_provider(home, provider, &shared, pricing);
        rows.push(row);
        stats.push(stat);
    }
    CollectReport { rows, stats }
}

/// Full uncached collection for a single provider using the unmodified upstream
/// `load_entries*` / `load_groups` entrypoints. Intended for parity tests and
/// before/after benchmarks.
pub fn collect_provider_full_uncached(provider: Provider) -> Result<Vec<ProjectedSession>, String> {
    install_snapshots();
    let shared = shared_args();
    let pricing = pricing_map();
    if !store_present(provider) {
        return Ok(Vec::new());
    }
    match provider {
        Provider::Claude => {
            let entries = ccusage_adapter_claude::load_entries(&shared, None)
                .map_err(|error| error.to_string())?;
            Ok(sessions_from_entries("claude", &entries, pricing, false))
        }
        Provider::Codex => {
            let groups = ccusage_adapter_codex::load_groups(&shared, AgentReportKind::Session)
                .map_err(|error| error.to_string())?;
            Ok(project_codex_groups(groups, pricing))
        }
        Provider::Grok => {
            let entries = ccusage_adapter_grok::load_entries(&shared, pricing)
                .map_err(|error| error.to_string())?;
            Ok(sessions_from_entries("grok", &entries, pricing, false))
        }
        Provider::Kimi => {
            let entries = ccusage_adapter_kimi::load_entries(&shared, pricing)
                .map_err(|error| error.to_string())?;
            Ok(sessions_from_entries("kimi", &entries, pricing, false))
        }
        Provider::Copilot => {
            let entries = ccusage_adapter_copilot::load_entries(&shared, pricing)
                .map_err(|error| error.to_string())?;
            Ok(sessions_from_entries("copilot", &entries, pricing, true))
        }
        Provider::Agy => {
            let (entries, _) =
                ccusage_adapter_antigravity::load_entries_with_warnings(&shared, pricing)
                    .map_err(|error| error.to_string())?;
            Ok(sessions_from_entries("agy", &entries, pricing, false))
        }
    }
}

fn collect_provider(
    home: &Path,
    provider: Provider,
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> (ProviderRow, ProviderCollectStats) {
    let started = Instant::now();
    let agent = provider.agent();
    let mut stats = ProviderCollectStats {
        provider: agent.to_string(),
        ..ProviderCollectStats::default()
    };
    if !store_present(provider) {
        stats.wall_ms = elapsed_ms(started);
        return (
            ProviderRow {
                agent,
                status: "unavailable".to_string(),
                detail: format!("no {agent} session store"),
            },
            stats,
        );
    }

    let result = catch_unwind(AssertUnwindSafe(|| {
        collect_provider_incremental(home, provider, shared, pricing, &mut stats)
    }));
    stats.wall_ms = elapsed_ms(started);

    let row = match result {
        Ok(Ok(session_count)) => ProviderRow {
            agent,
            status: "ok".to_string(),
            detail: if session_count == 0 {
                "store has no measured sessions".to_string()
            } else {
                String::new()
            },
        },
        Ok(Err(detail)) => ProviderRow {
            agent,
            status: "error".to_string(),
            detail: detail.to_string(),
        },
        Err(_) => ProviderRow {
            agent,
            status: "error".to_string(),
            detail: "ccusage adapter failed".to_string(),
        },
    };
    (row, stats)
}

fn collect_provider_incremental(
    home: &Path,
    provider: Provider,
    shared: &SharedArgs,
    pricing: &PricingMap,
    stats: &mut ProviderCollectStats,
) -> Result<usize, &'static str> {
    let ctx = ProviderContext {
        home,
        agent: provider.agent(),
        parser_version: provider.cache_parser_version(),
        stats,
    };
    match provider {
        Provider::Claude => run_streaming_claude_provider(ctx, shared, pricing),
        Provider::Codex => run_streaming_codex_provider(ctx, shared, pricing),
        Provider::Grok => run_cached_provider(
            ctx,
            |state| &mut state.grok,
            ccusage_adapter_grok::discover_grok_files,
            ccusage_adapter_grok::parse_grok_file,
            |files| {
                let entries = ccusage_adapter_grok::finalize_grok_files(files, shared, pricing)?;
                Ok(sessions_from_entries("grok", &entries, pricing, false))
            },
        ),
        Provider::Kimi => run_cached_provider(
            ctx,
            |state| &mut state.kimi,
            ccusage_adapter_kimi::discover_kimi_files,
            ccusage_adapter_kimi::parse_kimi_file,
            |files| {
                let entries = ccusage_adapter_kimi::finalize_kimi_files(files, shared, pricing)?;
                Ok(sessions_from_entries("kimi", &entries, pricing, false))
            },
        ),
        Provider::Copilot => run_cached_provider(
            ctx,
            |state| &mut state.copilot,
            ccusage_adapter_copilot::discover_copilot_files,
            ccusage_adapter_copilot::parse_copilot_file,
            |files| {
                let entries =
                    ccusage_adapter_copilot::finalize_copilot_files(files, shared, pricing)?;
                Ok(sessions_from_entries("copilot", &entries, pricing, true))
            },
        ),
        Provider::Agy => run_streaming_agy_provider(ctx, shared, pricing),
    }
}

struct ProviderContext<'a> {
    home: &'a Path,
    agent: &'static str,
    parser_version: u32,
    stats: &'a mut ProviderCollectStats,
}

fn run_cached_provider<S, V, Slot, Disc, Parse, Fin>(
    ctx: ProviderContext<'_>,
    slot_fn: Slot,
    discover: Disc,
    parse: Parse,
    finalize: Fin,
) -> Result<usize, &'static str>
where
    S: SourceStamp,
    V: Serialize + serde::de::DeserializeOwned,
    Slot: Fn(&mut HomeCacheState) -> &mut Option<StampIndex<S>>,
    Disc: FnOnce() -> ccusage_core::Result<Vec<PathBuf>>,
    Parse: FnMut(&Path) -> ccusage_core::Result<V>,
    Fin: FnOnce(&[&V]) -> ccusage_core::Result<Vec<ProjectedSession>>,
{
    let dir = ctx.home.join("telemetry").join(ctx.agent);
    let shard_dir = dir.join(CACHE_DIR_NAME);
    let discover_started = Instant::now();
    let discovered = discover().map_err(|_| "ccusage adapter failed")?;
    ctx.stats.discover_ms = elapsed_ms(discover_started);

    let home_state = home_cache(ctx.home);
    let mut state = home_state.lock().unwrap_or_else(PoisonError::into_inner);

    let projection_generation = state.projections.get(ctx.agent).map(|proj| proj.generation);
    if let Some(index) = slot_fn(&mut state).as_ref()
        && projection_generation == Some(index.generation)
        && index.matches_discovered(&discovered)
    {
        ctx.stats.files_discovered = discovered.len();
        ctx.stats.files_cache_hit = discovered.len();
        return restore_projection(&mut state, ctx, &dir);
    }

    let (mut store, was_corrupt) =
        FileCacheStore::load_from_disk(&shard_dir, CACHE_SCHEMA_VERSION, ctx.parser_version);
    if let Some(prev_index) = slot_fn(&mut state).as_ref() {
        store.set_generation(prev_index.generation.saturating_add(1));
        store.set_projection_includes_volatile(prev_index.projection_includes_volatile);
    }

    // Another process may have updated every shard since our last projection.
    let can_short_circuit = false;

    let plan = store.refresh_in_place(
        &discovered,
        now_unix_sec(),
        can_short_circuit,
        parse,
        ctx.stats,
    );
    let generation = store.generation();

    match plan {
        RefreshPlan::Unchanged => {
            let next_index = StampIndex::from_store(&store);
            drop(store);
            *slot_fn(&mut state) = Some(next_index);
            restore_projection(&mut state, ctx, &dir)
        }
        RefreshPlan::Updated(refreshed) => {
            if store.has_dirty_shards() {
                let save_started = Instant::now();
                let Ok(save_stats) = store.save_dirty_shards(&dir) else {
                    drop(store);
                    return Err("ccusage cache could not be recorded");
                };
                ctx.stats.cache_save_ms = elapsed_ms(save_started);
                ctx.stats.shards_written = save_stats.shards_written;
                ctx.stats.shards_removed = save_stats.shards_removed;
                ctx.stats.cache_bytes_written = save_stats.bytes_written;
                ctx.stats.cache_written =
                    save_stats.shards_written > 0 || save_stats.shards_removed > 0;
            } else if was_corrupt
                && let Ok(meta) = fs::symlink_metadata(&shard_dir)
                && !meta.is_dir()
            {
                let _ = fs::remove_file(&shard_dir);
            }

            let reduce_started = Instant::now();
            let refs = store.resolve_refs(&refreshed);
            let sessions_res = finalize(&refs);
            ctx.stats.reduce_ms = elapsed_ms(reduce_started);
            let next_index = StampIndex::from_store(&store);
            drop(refs);
            drop(refreshed);
            drop(store);
            *slot_fn(&mut state) = Some(next_index);

            let sessions = sessions_res.map_err(|_| "ccusage adapter failed")?;
            save_projection(&mut state, ctx, &dir, generation, sessions)
        }
    }
}

fn save_projection(
    state: &mut HomeCacheState,
    ctx: ProviderContext<'_>,
    dir: &Path,
    generation: u64,
    sessions: Vec<ProjectedSession>,
) -> Result<usize, &'static str> {
    let session_count = sessions.len();
    let projection = ProjectionFile {
        schema: SCHEMA.to_string(),
        sessions,
    };
    let projection_bytes =
        serde_json::to_vec(&projection).map_err(|_| "ccusage projection could not be encoded")?;
    let (written, disk_stamp, sha256) = write_atomic_if_changed(
        dir,
        PROJECTION_FILE,
        &projection_bytes,
        state.projections.get(ctx.agent),
    )
    .map_err(|()| "ccusage projection could not be recorded")?;
    ctx.stats.sessions_written = written;
    if written {
        ctx.stats.projection_bytes_written =
            u64::try_from(projection_bytes.len()).unwrap_or(u64::MAX);
    }
    state.projections.insert(
        ctx.agent,
        CachedProjection {
            generation,
            disk_stamp,
            sha256,
            bytes: projection_bytes,
            session_count,
        },
    );
    Ok(session_count)
}

fn sqlite_stamp_allows_incremental(prev: &SqliteStamp, cur: &SqliteStamp) -> bool {
    #[cfg(unix)]
    if prev.db.dev != cur.db.dev || prev.db.ino != cur.db.ino {
        return false;
    }
    cur.db.len >= prev.db.len
}

fn run_streaming_files(
    ctx: ProviderContext<'_>,
    slot: fn(&mut HomeCacheState) -> &mut Option<StampIndex<FileStamp>>,
    discover: impl FnOnce() -> ccusage_core::Result<Vec<PathBuf>>,
    reduce: impl FnOnce(
        StreamingRefreshConfig<'_>,
        &[PathBuf],
        &mut ProviderCollectStats,
    ) -> Result<(StampIndex<FileStamp>, Vec<ProjectedSession>), &'static str>,
) -> Result<usize, &'static str> {
    let dir = ctx.home.join("telemetry").join(ctx.agent);
    let started = Instant::now();
    let discovered = discover().map_err(|_| "ccusage adapter failed")?;
    ctx.stats.discover_ms = elapsed_ms(started);
    let home_state = home_cache(ctx.home);
    let mut state = home_state.lock().unwrap_or_else(PoisonError::into_inner);
    let generation = state.projections.get(ctx.agent).map(|p| p.generation);
    let previous = slot(&mut state).as_ref();
    if let Some(index) = previous
        && generation == Some(index.generation)
        && index.matches_discovered(&discovered)
    {
        ctx.stats.files_discovered = discovered.len();
        ctx.stats.files_cache_hit = discovered.len();
        return restore_projection(&mut state, ctx, &dir);
    }
    let config = StreamingRefreshConfig {
        parent_dir: &dir,
        schema_version: CACHE_SCHEMA_VERSION,
        parser_version: ctx.parser_version,
        prev_generation: previous.map_or(0, |index| index.generation),
        prev_projection_includes_volatile: previous
            .is_some_and(|index| index.projection_includes_volatile),
    };
    let (index, sessions) = reduce(config, &discovered, ctx.stats)?;
    let count = save_projection(&mut state, ctx, &dir, index.generation, sessions)?;
    *slot(&mut state) = Some(index);
    Ok(count)
}

fn run_streaming_claude_provider(
    ctx: ProviderContext<'_>,
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<usize, &'static str> {
    run_streaming_files(
        ctx,
        |state| &mut state.claude,
        ccusage_adapter_claude::discover_claude_files,
        |config, discovered, stats| {
            let mut reducer = ClaudeStreamReducer::new(shared, pricing);
            let outcome = refresh_shards_streaming::<FileStamp, ClaudeCachedFile, _, _, _>(
                config,
                discovered,
                stats,
                |path, _, _| ccusage_adapter_claude::parse_claude_file(path),
                |order, file| reducer.push_file(order as u32, file),
            )
            .map_err(|_| "ccusage cache could not be recorded")?;
            let started = Instant::now();
            let mut grouped = BTreeMap::<String, ClaudeSessionAccumulator>::new();
            reducer.finish_for_each(|event| {
                grouped
                    .entry(session_key("claude", event.session_id))
                    .or_default()
                    .add(event);
            });
            let sessions = grouped
                .into_iter()
                .map(|(id, session)| session.into_projected(id))
                .collect();
            stats.reduce_ms = stats.reduce_ms.saturating_add(elapsed_ms(started));
            Ok((outcome.stamp_index, sessions))
        },
    )
}

#[derive(Default)]
struct ClaudeSessionAccumulator {
    input: u64,
    cache_read: u64,
    cache_write: u64,
    output: u64,
    events: u64,
    model_tokens: BTreeMap<String, u64>,
    best_ms: i64,
    best_text: String,
    price_missing: bool,
    unpriced: BTreeSet<String>,
    cost: f64,
    stored: Option<f64>,
}

impl ClaudeSessionAccumulator {
    fn add(&mut self, event: ClaudeProjectedEvent<'_>) {
        self.input = self.input.saturating_add(event.input_tokens);
        self.cache_read = self.cache_read.saturating_add(event.cache_read_tokens);
        self.cache_write = self.cache_write.saturating_add(event.cache_creation_tokens);
        self.output = self.output.saturating_add(event.output_tokens);
        if let Some(model) = event.model.filter(|name| !name.is_empty()) {
            let row = event
                .input_tokens
                .saturating_add(event.cache_read_tokens)
                .saturating_add(event.cache_creation_tokens)
                .saturating_add(event.output_tokens);
            *self.model_tokens.entry(model.to_owned()).or_default() += row;
        }
        let ms = event.timestamp.as_millis();
        if self.events == 0 || ms >= self.best_ms {
            self.best_ms = ms;
            event.timestamp_text.clone_into(&mut self.best_text);
        }
        if self.events == 0 {
            // Match the f64 iterator sum identity, including signed zero.
            self.cost = -0.0;
            self.stored = Some(-0.0);
        }
        self.events = self.events.saturating_add(1);
        self.cost += event.cost;
        self.stored = self.stored.zip(event.stored_cost).map(|(a, b)| a + b);
        if let Some(model) = event.missing_pricing_model {
            self.price_missing = true;
            if crate::usage::valid_model_name(model) {
                self.unpriced.insert(model.to_owned());
            }
        }
    }

    fn into_projected(self, id: String) -> ProjectedSession {
        let reported = !self.price_missing && self.stored.is_some();
        ProjectedSession {
            id,
            model: dominant(&self.model_tokens),
            recorded_at: stamp_text(&self.best_text, self.best_ms),
            events: self.events.max(1),
            input: self.input,
            cache_read: self.cache_read,
            cache_write: self.cache_write,
            output: self.output,
            total: self
                .input
                .saturating_add(self.cache_read)
                .saturating_add(self.cache_write)
                .saturating_add(self.output),
            cost_amount: (!self.price_missing).then_some(self.stored.unwrap_or(self.cost)),
            cost_source: if reported {
                "provider_reported"
            } else {
                "estimated:ccusage"
            }
            .to_owned(),
            unpriced_models: self.unpriced.into_iter().collect(),
        }
    }
}

fn resolve_codex_second_pass_file<'a>(
    key: &str,
    overlay: &'a HashMap<String, CodexCachedFile>,
    expected_stamps: &HashMap<String, FileStamp>,
    cached: &'a HashMap<String, CacheEntry<FileStamp, CodexCachedFile>>,
) -> Result<&'a CodexCachedFile, &'static str> {
    if let Some(file) = overlay.get(key) {
        return Ok(file);
    }
    let expected = expected_stamps
        .get(key)
        .ok_or("ccusage cache could not be read")?;
    let entry = cached.get(key).ok_or("ccusage cache could not be read")?;
    if entry.stamp != *expected {
        return Err("ccusage cache could not be read");
    }
    Ok(&entry.value)
}

fn run_streaming_codex_provider(
    ctx: ProviderContext<'_>,
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<usize, &'static str> {
    let dir = ctx.home.join("telemetry").join(ctx.agent);
    let started = Instant::now();
    let found = ccusage_adapter_codex::discover_codex_files_with_session_ids()
        .map_err(|_| "ccusage adapter failed")?;
    let mut raw_ids = HashMap::with_capacity(found.len());
    let mut discovered = Vec::with_capacity(found.len());
    for (path, id) in found {
        raw_ids.insert(path_cache_key(&path), id);
        discovered.push(path);
    }
    ctx.stats.discover_ms = elapsed_ms(started);
    let home_state = home_cache(ctx.home);
    let mut state = home_state.lock().unwrap_or_else(PoisonError::into_inner);
    let order: Vec<_> = discovered.iter().map(|path| path_cache_key(path)).collect();
    let projection_generation = state.projections.get(ctx.agent).map(|p| p.generation);
    let speed = ccusage_adapter_codex::resolve_codex_speed(CodexSpeed::Auto);
    let eligible = state
        .codex
        .as_ref()
        .zip(state.codex_incremental.as_ref())
        .is_some_and(|(index, cached)| {
            cached.generation == index.generation
                && cached.speed == speed
                && projection_generation == Some(index.generation)
                && (cached.order == order || codex_relative_order_unchanged(&cached.order, &order))
        });
    if eligible
        && state
            .codex_incremental
            .as_ref()
            .is_some_and(|cached| codex_raw_ids_match(cached, &raw_ids))
        && state
            .codex
            .as_ref()
            .is_some_and(|index| index.matches_discovered(&discovered))
    {
        ctx.stats.files_discovered = discovered.len();
        ctx.stats.files_cache_hit = discovered.len();
        return restore_projection(&mut state, ctx, &dir);
    }
    let prev_generation = state.codex.as_ref().map_or(0, |index| index.generation);
    let was_volatile = state
        .codex
        .as_ref()
        .is_some_and(|index| index.projection_includes_volatile);
    let mut fallback_attempt = None;
    if eligible {
        let index = state.codex.take().expect("eligible index");
        let cached = state.codex_incremental.take().expect("eligible metadata");
        match reduce_codex_incremental(
            &dir,
            ctx.parser_version,
            &discovered,
            ctx.stats,
            (shared, pricing, speed, &raw_ids),
            &index,
            cached,
        ) {
            Ok((next, sessions, metadata)) => {
                let snapshot =
                    codex_incremental_snapshot(&next, &discovered, metadata, &sessions, speed);
                let count = save_projection(&mut state, ctx, &dir, next.generation, sessions)?;
                state.codex = Some(next);
                state.codex_incremental = snapshot;
                return Ok(count);
            }
            Err(()) => {
                // A partial shard refresh may have completed. Rebuild from disk
                // and never reuse the old RAM index after an interrupted pass.
                let discover_ms = ctx.stats.discover_ms;
                fallback_attempt = Some(std::mem::replace(
                    ctx.stats,
                    ProviderCollectStats {
                        provider: ctx.agent.to_owned(),
                        discover_ms,
                        ..ProviderCollectStats::default()
                    },
                ));
            }
        }
    }
    state.codex = None;
    state.codex_incremental = None;
    let config = StreamingRefreshConfig {
        parent_dir: &dir,
        schema_version: CACHE_SCHEMA_VERSION,
        parser_version: ctx.parser_version,
        prev_generation,
        prev_projection_includes_volatile: was_volatile,
    };
    let result = reduce_codex_full(
        config,
        &discovered,
        ctx.stats,
        shared,
        pricing,
        speed,
        &raw_ids,
    );
    if let Some(previous) = &fallback_attempt {
        add_codex_attempt(ctx.stats, previous);
    }
    let (index, sessions, metadata) = result?;
    let snapshot = codex_incremental_snapshot(&index, &discovered, metadata, &sessions, speed);
    let count = save_projection(&mut state, ctx, &dir, index.generation, sessions)?;
    state.codex = Some(index);
    state.codex_incremental = snapshot;
    Ok(count)
}

fn reduce_codex_full(
    config: StreamingRefreshConfig<'_>,
    discovered: &[PathBuf],
    stats: &mut ProviderCollectStats,
    shared: &SharedArgs,
    pricing: &PricingMap,
    speed: ccusage_adapter_codex::CodexSpeedPolicy,
    raw_ids: &HashMap<String, String>,
) -> Result<CodexReduction, &'static str> {
    let dir = config.parent_dir;
    let shard_dir = dir.join(CACHE_DIR_NAME);
    let parser_version = config.parser_version;
    // Unknown file identities cannot safely be assumed distinct from any
    // already reduced file. Hash and length match the reducer's Usage key.
    let all_ids_known = discovered
        .iter()
        .all(|path| raw_ids.contains_key(&path_cache_key(path)));
    let mut counts = HashMap::<(u64, usize), usize>::new();
    if all_ids_known {
        for path in discovered {
            let id = &raw_ids[&path_cache_key(path)];
            *counts
                .entry((ccusage_adapter_codex::session_dedupe_hash(id), id.len()))
                .or_default() += 1;
        }
    }
    let isolated = |key: &str| {
        all_ids_known
            && raw_ids.get(key).is_some_and(|id| {
                counts.get(&(ccusage_adapter_codex::session_dedupe_hash(id), id.len())) == Some(&1)
            })
    };
    let mut metadata = HashMap::new();
    let mut reducer = CodexStreamReducer::new(shared, AgentReportKind::Session);
    let mut overlay = HashMap::new();
    let mut locations = HashMap::<String, Vec<(usize, usize, String)>>::new();
    let mut needed = BTreeSet::new();
    let mut children = BTreeMap::<usize, Vec<_>>::new();
    let mut result = Ok(());
    let outcome = refresh_shards_streaming_with_meta::<FileStamp, CodexCachedFile, _, _, _>(
        config,
        discovered,
        stats,
        |path, _, _| {
            if let Some(id) = raw_ids.get(&path_cache_key(path)) {
                ccusage_adapter_codex::parse_codex_file_with_session_id(path, id)
            } else {
                ccusage_adapter_codex::parse_codex_file(path)
            }
        },
        |shard, order, key, volatile, mut file| {
            let order = order as usize;
            if let Some(expected) = raw_ids.get(key) {
                codex_set_session_id(&mut file, expected);
            }
            metadata.insert(key.to_owned(), CodexFileMeta::new(order, volatile, &file));
            if let Some(sid) = &file.meta_session_id {
                locations
                    .entry(sid.clone())
                    .or_default()
                    .push((order, shard, key.to_owned()));
            }
            if let Some(pid) = &file.parent_id {
                needed.insert(pid.clone());
                children
                    .entry(shard)
                    .or_default()
                    .push((order, key.to_owned(), pid.clone()));
            } else if result.is_ok() {
                result = if isolated(key) {
                    reducer.push_child_file_isolated_usage(order, None, &file, &raw_ids[key])
                } else {
                    reducer.push_root_file(order, &file)
                };
            }
            if volatile {
                overlay.insert(key.to_owned(), file);
            }
        },
    )
    .map_err(|_| "ccusage cache could not be recorded")?;
    result.map_err(|_| "ccusage adapter failed")?;
    let started = Instant::now();
    let load = |shard| {
        let mut entries = load_shard_entries::<FileStamp, CodexCachedFile>(
            &shard_dir,
            shard,
            CACHE_SCHEMA_VERSION,
            parser_version,
        );
        for (key, entry) in &mut entries {
            if let Some(expected) = raw_ids.get(key) {
                codex_set_session_id(&mut entry.value, expected);
            }
        }
        entries
    };
    if !needed.is_empty() {
        let mut parents = BTreeMap::<usize, Vec<_>>::new();
        // Only the first two can win: a child must exclude itself.
        for pid in needed {
            if let Some(files) = locations.get_mut(&pid) {
                files.sort_unstable_by_key(|file| file.0);
                for (order, shard, key) in files.iter().take(2) {
                    parents
                        .entry(*shard)
                        .or_default()
                        .push((*order, key.clone()));
                }
            }
        }
        let empty = HashMap::new();
        for (shard, files) in parents {
            let cached = std::cell::OnceCell::new();
            for (order, key) in files {
                let shard_entries = if overlay.contains_key(&key) {
                    &empty
                } else {
                    cached.get_or_init(|| load(shard))
                };
                let file = resolve_codex_second_pass_file(
                    &key,
                    &overlay,
                    &outcome.stamp_index.stamps,
                    shard_entries,
                )?;
                reducer.register_parent_file(order, file);
                if let Some(meta) = metadata.get_mut(&key) {
                    meta.parent_digest = codex_parent_digest(file);
                }
            }
        }
        for (shard, files) in children {
            let cached = std::cell::OnceCell::new();
            for (order, key, pid) in files {
                let parent = locations.get(&pid).and_then(|files| {
                    files
                        .iter()
                        .map(|file| file.0)
                        .find(|&candidate| candidate != order)
                });
                let shard_entries = if overlay.contains_key(&key) {
                    &empty
                } else {
                    cached.get_or_init(|| load(shard))
                };
                let file = resolve_codex_second_pass_file(
                    &key,
                    &overlay,
                    &outcome.stamp_index.stamps,
                    shard_entries,
                )?;
                if isolated(&key) {
                    reducer.push_child_file_isolated_usage(order, parent, file, &raw_ids[&key])
                } else {
                    reducer.push_child_file(order, parent, file)
                }
                .map_err(|_| "ccusage adapter failed")?;
            }
        }
    }
    drop(locations);
    let mut sessions = project_codex_groups_with_speed(reducer.finish(), pricing, speed);
    codex_correct_full_order(
        dir,
        parser_version,
        &outcome.stamp_index.stamps,
        &metadata,
        &overlay,
        &mut sessions,
        (shared, pricing, speed),
    )
    .map_err(|_| "ccusage cache could not be read")?;
    stats.reduce_ms = stats.reduce_ms.saturating_add(elapsed_ms(started));
    Ok((outcome.stamp_index, sessions, metadata))
}

fn run_streaming_agy_provider(
    ctx: ProviderContext<'_>,
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<usize, &'static str> {
    let dir = ctx.home.join("telemetry").join(ctx.agent);
    let started = Instant::now();
    let discovered =
        ccusage_adapter_antigravity::discover_db_paths().map_err(|_| "ccusage adapter failed")?;
    ctx.stats.discover_ms = elapsed_ms(started);
    let home_state = home_cache(ctx.home);
    let mut state = home_state.lock().unwrap_or_else(PoisonError::into_inner);
    let previous = state.agy.as_ref();
    if let Some(index) = previous
        && state.projections.get(ctx.agent).map(|p| p.generation) == Some(index.generation)
        && index.matches_discovered(&discovered)
    {
        ctx.stats.files_discovered = discovered.len();
        ctx.stats.files_cache_hit = discovered.len();
        return restore_projection(&mut state, ctx, &dir);
    }

    let mut reducer = AntigravityStreamReducer::new();
    let outcome = refresh_shards_streaming::<SqliteStamp, AntigravityDbState, _, _, _>(
        StreamingRefreshConfig {
            parent_dir: &dir,
            schema_version: CACHE_SCHEMA_VERSION,
            parser_version: ctx.parser_version,
            prev_generation: previous.map_or(0, |index| index.generation),
            prev_projection_includes_volatile: previous
                .is_some_and(|index| index.projection_includes_volatile),
        },
        &discovered,
        ctx.stats,
        |path, prev, cur| {
            let allow_incremental =
                prev.is_some_and(|(stamp, _)| sqlite_stamp_allows_incremental(stamp, cur));
            ccusage_adapter_antigravity::parse_db_file_incremental(
                path,
                prev.map(|(_, state)| state),
                allow_incremental,
            )
            .map(Option::unwrap_or_default)
        },
        |order, db| reducer.push_db_state(u32::try_from(order).unwrap_or(u32::MAX), db),
    )
    .map_err(|_| "ccusage cache could not be recorded")?;
    debug_assert_eq!(outcome.any_volatile, ctx.stats.files_volatile > 0);

    let started = Instant::now();
    let mut grouped = BTreeMap::<String, AgySessionAccumulator>::new();
    reducer.finish_for_each(shared, pricing, |event| {
        grouped
            .entry(session_key("agy", event.session_id))
            .or_default()
            .add(event);
    });
    let sessions = grouped
        .into_iter()
        .map(|(id, session)| session.into_projected(id))
        .collect();
    ctx.stats.reduce_ms = ctx.stats.reduce_ms.saturating_add(elapsed_ms(started));
    let generation = outcome.stamp_index.generation;
    let count = save_projection(&mut state, ctx, &dir, generation, sessions)?;
    state.agy = Some(outcome.stamp_index);
    Ok(count)
}

#[derive(Default)]
struct AgySessionAccumulator {
    input: u64,
    cache_read: u64,
    cache_write: u64,
    output: u64,
    events: u64,
    model_tokens: BTreeMap<String, u64>,
    best_ms: i64,
    price_missing: bool,
    unpriced_models: BTreeSet<String>,
    cost_sum: f64,
}

impl AgySessionAccumulator {
    fn add(&mut self, event: AntigravityProjectedEvent<'_>) {
        self.input = self.input.saturating_add(event.input_tokens);
        self.cache_read = self.cache_read.saturating_add(event.cache_read_tokens);
        self.cache_write = self.cache_write.saturating_add(event.cache_creation_tokens);
        self.output = self.output.saturating_add(event.output_tokens);
        if !event.model.is_empty() {
            let row = event
                .input_tokens
                .saturating_add(event.cache_read_tokens)
                .saturating_add(event.cache_creation_tokens)
                .saturating_add(event.output_tokens);
            let tokens = self
                .model_tokens
                .entry(event.model.to_string())
                .or_default();
            *tokens = tokens.saturating_add(row);
        }
        let ms = event.timestamp.as_millis();
        if self.events == 0 || ms >= self.best_ms {
            self.best_ms = ms;
        }
        self.events = self.events.saturating_add(1);
        self.cost_sum += event.cost;
        if let Some(model) = event.missing_pricing_model {
            self.price_missing = true;
            if crate::usage::valid_model_name(&model) {
                self.unpriced_models.insert(model);
            }
        }
    }

    fn into_projected(self, id: String) -> ProjectedSession {
        let text = ccusage_core::format_rfc3339_millis(TimestampMs::from_millis(self.best_ms));
        ProjectedSession {
            id,
            model: dominant(&self.model_tokens),
            recorded_at: stamp_text(&text, self.best_ms),
            events: self.events.max(1),
            input: self.input,
            cache_read: self.cache_read,
            cache_write: self.cache_write,
            output: self.output,
            total: self
                .input
                .saturating_add(self.cache_read)
                .saturating_add(self.cache_write)
                .saturating_add(self.output),
            cost_amount: (!self.price_missing).then_some(self.cost_sum),
            cost_source: "estimated:ccusage".to_string(),
            unpriced_models: self.unpriced_models.into_iter().collect(),
        }
    }
}

fn restore_projection(
    state: &mut HomeCacheState,
    ctx: ProviderContext<'_>,
    dir: &Path,
) -> Result<usize, &'static str> {
    let projection_path = dir.join(PROJECTION_FILE);
    let Some(proj) = state.projections.get_mut(ctx.agent) else {
        return Err("ccusage projection cache inconsistent");
    };
    if let Ok(current_stamp) = FileStamp::capture(&projection_path) {
        if current_stamp == proj.disk_stamp {
            ctx.stats.sessions_written = false;
            return Ok(proj.session_count);
        }
        if fs::read(&projection_path).is_ok_and(|existing| existing == proj.bytes) {
            proj.disk_stamp = current_stamp;
            ctx.stats.sessions_written = false;
            return Ok(proj.session_count);
        }
    }
    if !write_atomic(dir, PROJECTION_FILE, &proj.bytes) {
        return Err("ccusage projection could not be recorded");
    }
    if let Ok(new_stamp) = FileStamp::capture(&projection_path) {
        proj.disk_stamp = new_stamp;
    }
    ctx.stats.sessions_written = true;
    ctx.stats.projection_bytes_written = u64::try_from(proj.bytes.len()).unwrap_or(u64::MAX);
    Ok(proj.session_count)
}

fn project_codex_groups(
    groups: BTreeMap<String, ccusage_adapter_codex::CodexGroup>,
    pricing: &PricingMap,
) -> Vec<ProjectedSession> {
    let speed = ccusage_adapter_codex::resolve_codex_speed(CodexSpeed::Auto);
    project_codex_groups_with_speed(groups, pricing, speed)
}

fn project_codex_groups_with_speed(
    groups: BTreeMap<String, ccusage_adapter_codex::CodexGroup>,
    pricing: &PricingMap,
    speed: ccusage_adapter_codex::CodexSpeedPolicy,
) -> Vec<ProjectedSession> {
    let mut merged: BTreeMap<String, CodexSessionRow> = BTreeMap::new();
    for (raw_id, group) in groups {
        let id = session_key("codex", &raw_id);
        let input = ccusage_adapter_codex::non_cached_input_tokens(
            group.input_tokens,
            group.cached_input_tokens,
            group.cache_creation_tokens,
        );
        let cache_read = group.cached_input_tokens;
        let cache_write = group.cache_creation_tokens;
        let output = group.output_tokens;
        let total = input
            .saturating_add(cache_read)
            .saturating_add(cache_write)
            .saturating_add(output);
        let mut unpriced = Vec::new();
        let mut model_tokens: BTreeMap<String, u64> = BTreeMap::new();
        for (model, usage) in &group.models {
            if ccusage_adapter_codex::codex_model_missing_pricing(model, usage, pricing) {
                unpriced.push(model.clone());
            }
            let model_input = ccusage_adapter_codex::non_cached_input_tokens(
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.cache_creation_tokens,
            );
            let tokens = model_input
                .saturating_add(usage.cached_input_tokens)
                .saturating_add(usage.cache_creation_tokens)
                .saturating_add(usage.output_tokens);
            *model_tokens.entry(model.clone()).or_default() += tokens;
        }
        let (cost_amount, cost_source) = if unpriced.is_empty() {
            (
                Some(ccusage_adapter_codex::calculate_group_cost(
                    &group, pricing, speed,
                )),
                "estimated:ccusage".to_string(),
            )
        } else {
            (None, "estimated:ccusage".to_string())
        };
        let recorded_at = group.last_activity.unwrap_or_default();
        let row = CodexSessionRow {
            projected: ProjectedSession {
                id: id.clone(),
                model: dominant(&model_tokens),
                recorded_at: stamp_text(&recorded_at, 0),
                events: CODEX_EVENTS,
                input,
                cache_read,
                cache_write,
                output,
                total,
                cost_amount,
                cost_source,
                unpriced_models: unpriced,
            },
            model_tokens,
        };
        if let Some(existing) = merged.remove(&id) {
            merged.insert(id, merge_codex_pair(existing, row));
        } else {
            merged.insert(id, row);
        }
    }
    merged.into_values().map(|row| row.projected).collect()
}

fn merge_codex_pair(mut left: CodexSessionRow, right: CodexSessionRow) -> CodexSessionRow {
    let CodexSessionRow {
        projected: right_row,
        model_tokens: right_tokens,
    } = right;
    for (model, tokens) in right_tokens {
        let total = left.model_tokens.entry(model).or_default();
        *total = total.saturating_add(tokens);
    }
    left.projected.input = left.projected.input.saturating_add(right_row.input);
    left.projected.cache_read = left
        .projected
        .cache_read
        .saturating_add(right_row.cache_read);
    left.projected.cache_write = left
        .projected
        .cache_write
        .saturating_add(right_row.cache_write);
    left.projected.output = left.projected.output.saturating_add(right_row.output);
    left.projected.total = left
        .projected
        .input
        .saturating_add(left.projected.cache_read)
        .saturating_add(left.projected.cache_write)
        .saturating_add(left.projected.output);
    left.projected.events = CODEX_EVENTS;
    left.projected.recorded_at = later_stamp(&left.projected.recorded_at, &right_row.recorded_at);
    left.projected.cost_amount = match (left.projected.cost_amount, right_row.cost_amount) {
        (Some(left_cost), Some(right_cost)) => Some(left_cost + right_cost),
        _ => None,
    };
    if left.projected.cost_source != right_row.cost_source {
        left.projected.cost_source = "estimated:ccusage".to_string();
    }
    let mut unpriced = BTreeSet::new();
    unpriced.extend(left.projected.unpriced_models.iter().cloned());
    unpriced.extend(right_row.unpriced_models);
    left.projected.unpriced_models = unpriced.into_iter().collect();
    left.projected.model = dominant(&left.model_tokens);
    left
}

fn later_stamp(left: &str, right: &str) -> String {
    match (
        DateTime::parse_from_rfc3339(left),
        DateTime::parse_from_rfc3339(right),
    ) {
        (Ok(left_at), Ok(right_at)) => {
            if right_at > left_at {
                right
            } else {
                left
            }
        }
        (Ok(_), Err(_)) => left,
        (Err(_), Ok(_)) => right,
        (Err(_), Err(_)) => {
            if right > left {
                right
            } else {
                left
            }
        }
    }
    .to_string()
}

fn sessions_from_entries(
    agent: &str,
    entries: &[LoadedEntry],
    pricing: &PricingMap,
    copilot: bool,
) -> Vec<ProjectedSession> {
    let mut grouped: BTreeMap<String, Vec<&LoadedEntry>> = BTreeMap::new();
    for entry in entries {
        let id = session_key(agent, entry.session_id.as_ref());
        grouped.entry(id).or_default().push(entry);
    }
    grouped
        .into_iter()
        .map(|(id, session_entries)| project_session(id, &session_entries, pricing, copilot))
        .collect()
}

fn project_session(
    id: String,
    entries: &[&LoadedEntry],
    pricing: &PricingMap,
    copilot: bool,
) -> ProjectedSession {
    let mut input = 0_u64;
    let mut cache_read = 0_u64;
    let mut cache_write = 0_u64;
    let mut output = 0_u64;
    let mut events = 0_u64;
    let mut model_tokens: BTreeMap<String, u64> = BTreeMap::new();
    let mut best_ms = i64::MIN;
    let mut best_text = String::new();
    for entry in entries {
        let usage = entry.data.message.usage;
        let write = usage.cache_creation_token_count();
        input = input.saturating_add(usage.input_tokens);
        cache_read = cache_read.saturating_add(usage.cache_read_input_tokens);
        cache_write = cache_write.saturating_add(write);
        output = output.saturating_add(usage.output_tokens);
        let row = usage
            .input_tokens
            .saturating_add(usage.cache_read_input_tokens)
            .saturating_add(write)
            .saturating_add(usage.output_tokens);
        if let Some(model) = entry
            .model
            .as_deref()
            .or(entry.data.message.model.as_deref())
            .filter(|model| !model.is_empty())
        {
            *model_tokens.entry(model.to_string()).or_default() += row;
        }
        let counted = entry.message_count.filter(|count| *count > 0).unwrap_or(1);
        events = events.saturating_add(counted);
        let ms = entry.timestamp.as_millis();
        if ms >= best_ms {
            best_ms = ms;
            best_text = entry.data.timestamp.clone();
        }
    }
    let (cost_amount, cost_source, unpriced_models) = session_cost(entries, pricing, copilot);
    ProjectedSession {
        id,
        model: dominant(&model_tokens),
        recorded_at: stamp_text(&best_text, best_ms),
        events: events.max(1),
        input,
        cache_read,
        cache_write,
        output,
        total: input
            .saturating_add(cache_read)
            .saturating_add(cache_write)
            .saturating_add(output),
        cost_amount,
        cost_source,
        unpriced_models,
    }
}

fn session_cost(
    entries: &[&LoadedEntry],
    pricing: &PricingMap,
    copilot: bool,
) -> (Option<f64>, String, Vec<String>) {
    let mut unpriced = BTreeSet::new();
    let mut price_missing = false;
    for entry in entries {
        if let Some(model) = &entry.missing_pricing_model {
            price_missing = true;
            if crate::usage::valid_model_name(model) {
                unpriced.insert(model.clone());
            }
        }
    }
    if price_missing {
        return (
            None,
            "estimated:ccusage".to_string(),
            unpriced.into_iter().collect(),
        );
    }
    if copilot {
        return copilot_cost(entries, pricing);
    }
    if !entries.is_empty() && entries.iter().all(|entry| entry.stored_cost.is_some()) {
        let amount = entries.iter().filter_map(|entry| entry.stored_cost).sum();
        return (Some(amount), "provider_reported".to_string(), Vec::new());
    }
    let amount = entries.iter().map(|entry| entry.cost).sum();
    (Some(amount), "estimated:ccusage".to_string(), Vec::new())
}

/// A Copilot shutdown entry is one session's sum, so the context tier must
/// not see it. Credit-gap rows keep the provider's stored amount.
fn copilot_cost(
    entries: &[&LoadedEntry],
    pricing: &PricingMap,
) -> (Option<f64>, String, Vec<String>) {
    let mut amount = 0.0;
    let mut estimated = false;
    let mut unpriced = BTreeSet::new();
    let mut unnamed = false;
    for entry in entries {
        if let Some(stored) = entry.stored_cost {
            amount += stored;
            continue;
        }
        estimated = true;
        match base_from_entry(entry, pricing) {
            Some(cost) => amount += cost,
            None => match entry_model(entry) {
                Some(model) => {
                    unpriced.insert(model);
                }
                None => unnamed = true,
            },
        }
    }
    if unnamed || !unpriced.is_empty() {
        return (
            None,
            "estimated:ccusage".to_string(),
            unpriced.into_iter().collect(),
        );
    }
    let source = if estimated {
        "estimated:ccusage"
    } else {
        "provider_reported"
    };
    (Some(amount), source.to_string(), Vec::new())
}

fn base_from_entry(entry: &LoadedEntry, pricing: &PricingMap) -> Option<f64> {
    let model = entry
        .model
        .as_deref()
        .or(entry.data.message.model.as_deref())?;
    let price = pricing
        .find_at(model, entry.timestamp)
        .or_else(|| pricing.find(model))?;
    let usage = entry.data.message.usage;
    Some(priced(
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_input_tokens,
        usage.cache_creation_token_count(),
        &price,
    ))
}

fn priced(input: u64, output: u64, cache_read: u64, cache_write: u64, price: &Pricing) -> f64 {
    input as f64 * price.input
        + output as f64 * price.output
        + cache_read as f64 * price.cache_read
        + cache_write as f64 * price.cache_creation_input_token_cost()
}

fn entry_model(entry: &LoadedEntry) -> Option<String> {
    entry
        .model
        .clone()
        .or(entry.data.message.model.clone())
        .filter(|model| crate::usage::valid_model_name(model))
}

fn dominant(tokens: &BTreeMap<String, u64>) -> String {
    tokens
        .iter()
        .filter(|(model, _)| crate::usage::valid_model_name(model))
        .max_by(|left, right| left.1.cmp(right.1).then_with(|| left.0.cmp(right.0)))
        .map(|(model, _)| model.clone())
        .unwrap_or_default()
}

fn session_key(agent: &str, raw: &str) -> String {
    let leaf = raw.rsplit(['/', '\\']).next().unwrap_or(raw);
    let leaf = leaf.strip_suffix(".jsonl").unwrap_or(leaf);
    let leaf = leaf.strip_suffix(".json").unwrap_or(leaf);
    let leaf = leaf.strip_suffix(".zst").unwrap_or(leaf);
    if agent == "codex" {
        thread_uuid(leaf).unwrap_or_else(|| leaf.to_string())
    } else {
        leaf.to_string()
    }
}

fn thread_uuid(name: &str) -> Option<String> {
    let bytes = name.as_bytes();
    if bytes.len() < 36 {
        return None;
    }
    let start = bytes.len() - 36;
    let candidate = &name[start..];
    if !is_uuid(candidate) {
        return None;
    }
    if start > 0 && bytes[start - 1] != b'-' && bytes[start - 1] != b'/' {
        return None;
    }
    Some(candidate.to_string())
}

fn is_uuid(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 36
        && bytes.iter().enumerate().all(|(index, byte)| match index {
            8 | 13 | 18 | 23 => *byte == b'-',
            _ => byte.is_ascii_hexdigit(),
        })
}

fn stamp_text(text: &str, millis: i64) -> String {
    if DateTime::parse_from_rfc3339(text).is_ok() {
        return text.to_string();
    }
    let Some(stamp) = DateTime::from_timestamp(
        millis.div_euclid(1000),
        u32::try_from(millis.rem_euclid(1000)).unwrap_or(0) * 1_000_000,
    ) else {
        return "1970-01-01T00:00:00Z".to_string();
    };
    stamp.to_rfc3339_opts(SecondsFormat::Secs, true)
}

fn elapsed_ms(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX)
}

fn install_snapshots() {
    static INSTALLED: OnceLock<()> = OnceLock::new();
    INSTALLED.get_or_init(|| {
        ccusage_core::pricing::set_embedded_snapshots(EmbeddedSnapshots {
            litellm_pricing: include_bytes!("../pricing/litellm-pricing.json.deflate"),
            models_dev_pricing: include_bytes!("../pricing/models-dev-pricing.json.deflate"),
            models_dev_catalog_rules: include_bytes!(
                "../pricing/models-dev-catalog-rules.json.deflate"
            ),
        });
    });
}

fn pricing_map() -> &'static PricingMap {
    static MAP: OnceLock<PricingMap> = OnceLock::new();
    MAP.get_or_init(|| {
        install_snapshots();
        let shared = shared_args();
        PricingMap::load_with_overrides(true, false, shared.pricing_overrides.iter())
    })
}

fn shared_args() -> SharedArgs {
    let mut shared = SharedArgs::with_defaults();
    shared.json = true;
    shared.offline = true;
    shared.single_thread = true;
    shared.mode = CostMode::Auto;
    shared.timezone = Some("UTC".to_string());
    shared.since = None;
    shared.until = None;
    let rate = k3_rate();
    // `k3` is tried after `moonshot/k3` and `kimi/k3`. An exact override on
    // each of those ids stops the fuzzy fallthrough to `kimi-k3-fast`.
    for model in ["k3", "moonshot/k3", "kimi/k3"] {
        shared
            .pricing_overrides
            .insert(model.to_string(), rate.clone());
    }
    shared
}

/// Moonshot's published k3 rates, per token: input 3, cache read 0.3, output 15
/// dollars per million. Cache creation follows the 1.25× input default.
fn k3_rate() -> PricingOverride {
    PricingOverride {
        input_cost_per_token: Some(3e-6),
        output_cost_per_token: Some(15e-6),
        cache_read_input_token_cost: Some(0.3e-6),
        cache_creation_input_token_cost: Some(3.75e-6),
        ..PricingOverride::default()
    }
}

#[must_use]
pub fn store_present(provider: Provider) -> bool {
    match provider {
        Provider::Claude => claude_store_present(),
        Provider::Codex => named_store("CODEX_HOME", ".codex"),
        Provider::Grok => named_store("GROK_HOME", ".grok"),
        Provider::Kimi => kimi_store_present(),
        Provider::Copilot => named_store("COPILOT_HOME", ".copilot"),
        Provider::Agy => agy_store_present(),
    }
}

fn claude_store_present() -> bool {
    if let Ok(raw) = std::env::var("CLAUDE_CONFIG_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .any(claude_dir_has_projects);
        }
    }
    let Some(home) = ccusage_core::home::home_dir() else {
        return false;
    };
    let xdg = std::env::var("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| home.join(".config"));
    [xdg.join("claude"), home.join(".claude")]
        .into_iter()
        .any(|path| path.join("projects").is_dir())
}

fn claude_dir_has_projects(raw: &str) -> bool {
    let path = PathBuf::from(raw);
    if path.file_name().is_some_and(|name| name == "projects") && path.is_dir() {
        return true;
    }
    path.join("projects").is_dir()
}

fn named_store(variable: &str, home_dir_name: &str) -> bool {
    if let Ok(raw) = std::env::var(variable) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .any(|path| Path::new(path).is_dir());
        }
    }
    ccusage_core::home::home_dir().is_some_and(|home| home.join(home_dir_name).is_dir())
}

fn kimi_store_present() -> bool {
    if let Ok(raw) = std::env::var("KIMI_DATA_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .any(|path| Path::new(path).is_dir());
        }
    }
    ccusage_core::home::home_dir()
        .is_some_and(|home| home.join(".kimi").is_dir() || home.join(".kimi-code").is_dir())
}

fn agy_store_present() -> bool {
    if let Ok(raw) = std::env::var("ANTIGRAVITY_DATA_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .any(|path| Path::new(path).is_dir());
        }
    }
    const ROOTS: [&str; 6] = [
        ".gemini/antigravity",
        ".gemini/antigravity-cli",
        ".gemini/antigravity-ide",
        ".gemini/antigravity-backup",
        ".gemini/antigravity-acp",
        ".config/antigravity",
    ];
    ccusage_core::home::home_dir()
        .is_some_and(|home| ROOTS.iter().any(|root| home.join(root).is_dir()))
}

#[cfg(test)]
mod tests {
    use super::*;

    use crate::usage_ccusage_cache::{shard_file_name, shard_index};
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{Duration, SystemTime};

    #[test]
    fn unchanged_cache_shards_and_projection_files_are_skipped_without_reparse_or_rewrite() {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let nonce = NEXT.fetch_add(1, Ordering::Relaxed);
        let nanos = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let base = std::env::var_os("TMPDIR")
            .or_else(|| std::env::var_os("TEMP"))
            .or_else(|| std::env::var_os("TMP"))
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        let root = base.join(format!(
            "vc-ccusage-cache-{}-{nanos}-{nonce}",
            std::process::id()
        ));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&root).expect("private temp dir");
        let dir = root.join("vc").join("telemetry").join("claude");
        let source = root.join("session.jsonl");
        fs::create_dir_all(&dir).expect("telemetry dir");
        fs::write(&source, "turn-1\n").expect("write source");
        let past = SystemTime::now() - Duration::from_secs(60);
        fs::File::options()
            .write(true)
            .open(&source)
            .expect("open source")
            .set_modified(past)
            .expect("age source");

        // 1. Sharded cache writes once, preserves shard mtime when unchanged, and picks up edits.
        let mut store: FileCacheStore<FileStamp, String> =
            FileCacheStore::new(CACHE_SCHEMA_VERSION, CACHE_PARSER_VERSION);
        let mut stats = ProviderCollectStats::default();
        let mut parses = 0_usize;
        let plan = store.refresh_in_place(
            std::slice::from_ref(&source),
            now_unix_sec(),
            false,
            |p| {
                parses += 1;
                fs::read_to_string(p)
            },
            &mut stats,
        );
        assert!(matches!(plan, RefreshPlan::Updated(_)));
        assert_eq!(parses, 1);
        let saved = store.save_dirty_shards(&dir).expect("save shard");
        assert_eq!(saved.shards_written, 1);

        let shard_key = crate::usage_ccusage_cache::path_cache_key(&source);
        let shard_path = dir
            .join(CACHE_DIR_NAME)
            .join(shard_file_name(shard_index(&shard_key)));
        assert!(shard_path.is_file());
        fs::File::options()
            .write(true)
            .open(&shard_path)
            .expect("open shard")
            .set_modified(past)
            .expect("age shard");
        let shard_mtime_before = fs::metadata(&shard_path)
            .expect("shard meta")
            .modified()
            .expect("shard mtime");

        let mut stats2 = ProviderCollectStats::default();
        let plan2 = store.refresh_in_place(
            std::slice::from_ref(&source),
            now_unix_sec(),
            true,
            |p| {
                parses += 1;
                fs::read_to_string(p)
            },
            &mut stats2,
        );
        assert!(matches!(plan2, RefreshPlan::Unchanged));
        assert_eq!(parses, 1, "unchanged source must not be re-parsed");
        assert!(!store.has_dirty_shards());
        assert_eq!(
            fs::metadata(&shard_path)
                .expect("shard meta")
                .modified()
                .expect("shard mtime"),
            shard_mtime_before,
            "unchanged shard file must not be rewritten"
        );

        // Editing the source triggers re-parse and updates the shard once settled.
        fs::write(&source, "turn-1\nturn-2\n").expect("edit source");
        fs::File::options()
            .write(true)
            .open(&source)
            .expect("open edited source")
            .set_modified(past)
            .expect("age edited source");
        let mut stats3 = ProviderCollectStats::default();
        let plan3 = store.refresh_in_place(
            std::slice::from_ref(&source),
            now_unix_sec(),
            true,
            |p| {
                parses += 1;
                fs::read_to_string(p)
            },
            &mut stats3,
        );
        match plan3 {
            RefreshPlan::Updated(refreshed) => {
                let refs = store.resolve_refs(&refreshed);
                assert_eq!(refs, vec![&"turn-1\nturn-2\n".to_string()]);
            }
            RefreshPlan::Unchanged => panic!("edited source must invalidate cache"),
        }
        assert_eq!(parses, 2);
        let saved2 = store.save_dirty_shards(&dir).expect("save updated shard");
        assert_eq!(saved2.shards_written, 1);
        assert!(
            fs::metadata(&shard_path)
                .expect("shard meta")
                .modified()
                .expect("shard mtime")
                > shard_mtime_before,
            "edited source must update its shard on disk"
        );

        // 2. Projection file skips rewrite on identical bytes (even after mtime change) and updates on edit.
        let projection_path = dir.join(PROJECTION_FILE);
        let initial_projection = serde_json::to_vec(&ProjectionFile {
            schema: SCHEMA.to_string(),
            sessions: Vec::new(),
        })
        .expect("encode projection");
        let (written, stamp, sha256) =
            write_atomic_if_changed(&dir, PROJECTION_FILE, &initial_projection, None)
                .expect("write initial projection");
        assert!(written);
        let cached = CachedProjection {
            generation: store.generation(),
            disk_stamp: stamp,
            sha256,
            bytes: initial_projection.clone(),
            session_count: 0,
        };

        fs::File::options()
            .write(true)
            .open(&projection_path)
            .expect("open projection")
            .set_modified(past)
            .expect("age projection");
        let before_mtime = fs::metadata(&projection_path)
            .expect("proj meta")
            .modified()
            .expect("proj mtime");

        let (rewritten, _, _) =
            write_atomic_if_changed(&dir, PROJECTION_FILE, &initial_projection, Some(&cached))
                .expect("check unchanged projection");
        assert!(!rewritten);
        let after_mtime = fs::metadata(&projection_path)
            .expect("proj meta")
            .modified()
            .expect("proj mtime");
        assert_eq!(before_mtime, after_mtime);

        let mut updated_projection = initial_projection;
        updated_projection.push(b'\n');
        let (updated, _, _) =
            write_atomic_if_changed(&dir, PROJECTION_FILE, &updated_projection, Some(&cached))
                .expect("write updated projection");
        assert!(updated);
        assert_eq!(
            fs::read(&projection_path).expect("read updated projection"),
            updated_projection
        );

        fs::remove_dir_all(root).ok();
    }

    #[test]
    fn codex_second_pass_rejects_mismatched_shard_stamp() {
        use crate::usage_ccusage_cache::{CacheEntry, load_shard_entries};

        static NEXT: AtomicU64 = AtomicU64::new(0);
        let nonce = NEXT.fetch_add(1, Ordering::Relaxed);
        let nanos = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let base = std::env::var_os("TMPDIR")
            .or_else(|| std::env::var_os("TEMP"))
            .or_else(|| std::env::var_os("TMP"))
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        let root = base.join(format!(
            "vc-codex-second-pass-stamp-{}-{nanos}-{nonce}",
            std::process::id()
        ));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&root).expect("private temp dir");
        let path_v1 =
            root.join("rollout-2027-01-01T10-00-00-11111111-2222-3333-4444-555555555555.jsonl");
        let path_v2 =
            root.join("rollout-2027-01-01T10-05-00-22222222-3333-4444-5555-666666666666.jsonl");
        fs::write(
            &path_v1,
            r#"{"timestamp":"2027-01-01T10:00:00.000Z","type":"session_meta","payload":{"id":"11111111-2222-3333-4444-555555555555","timestamp":"2027-01-01T10:00:00.000Z"}}"#,
        )
        .expect("write v1");
        fs::write(
            &path_v2,
            r#"{"timestamp":"2027-01-01T10:05:00.000Z","type":"session_meta","payload":{"id":"22222222-3333-4444-5555-666666666666","timestamp":"2027-01-01T10:05:00.000Z"}}
{"timestamp":"2027-01-01T10:05:01.000Z","type":"turn_context","payload":{"model":"gpt-5.2-codex"}}"#,
        )
        .expect("write v2");

        let stamp_v1 = FileStamp::capture(&path_v1).expect("stamp v1");
        let stamp_v2 = FileStamp::capture(&path_v2).expect("stamp v2");
        assert_ne!(stamp_v1, stamp_v2);

        let file_v1 = ccusage_adapter_codex::parse_codex_file(&path_v1).expect("parse v1");
        let file_v2 = ccusage_adapter_codex::parse_codex_file(&path_v2).expect("parse v2");

        let overlay = HashMap::from([("volatile-key".to_string(), file_v2.clone())]);
        let expected_stamps = HashMap::from([("stable-key".to_string(), stamp_v1.clone())]);

        // Matching on-disk stamp succeeds.
        let matching_shard = HashMap::from([(
            "stable-key".to_string(),
            CacheEntry {
                stamp: stamp_v1,
                value: file_v1.clone(),
            },
        )]);
        let ok = resolve_codex_second_pass_file(
            "stable-key",
            &overlay,
            &expected_stamps,
            &matching_shard,
        );
        assert!(ok.is_ok(), "matching shard stamp must succeed: {ok:?}");
        assert_eq!(
            ok.expect("matching entry").meta_session_id.as_deref(),
            Some("11111111-2222-3333-4444-555555555555")
        );

        // Overlay hit bypasses disk shard and expected_stamps.
        let vol_ok = resolve_codex_second_pass_file(
            "volatile-key",
            &overlay,
            &expected_stamps,
            &matching_shard,
        );
        assert_eq!(
            vol_ok
                .expect("volatile overlay hit")
                .meta_session_id
                .as_deref(),
            Some("22222222-3333-4444-5555-666666666666")
        );

        // Concurrent collector overwriting shard with a different FileStamp MUST be rejected.
        let mismatched_shard = HashMap::from([(
            "stable-key".to_string(),
            CacheEntry {
                stamp: stamp_v2,
                value: file_v2,
            },
        )]);
        let mismatch = resolve_codex_second_pass_file(
            "stable-key",
            &overlay,
            &expected_stamps,
            &mismatched_shard,
        );
        assert_eq!(
            mismatch.err(),
            Some("ccusage cache could not be read"),
            "second-pass shard entry with mismatched FileStamp must fail cleanly"
        );

        // Missing expected stamp from Pass 1 must also be rejected.
        let missing_expected = resolve_codex_second_pass_file(
            "stable-key",
            &overlay,
            &HashMap::new(),
            &matching_shard,
        );
        assert_eq!(
            missing_expected.err(),
            Some("ccusage cache could not be read")
        );

        // Exercise load_shard_entries signature against a missing shard dir cleanly.
        let empty = load_shard_entries::<FileStamp, CodexCachedFile>(
            &root.join("missing"),
            0,
            CACHE_SCHEMA_VERSION,
            CACHE_PARSER_VERSION,
        );
        assert!(empty.is_empty());

        fs::remove_dir_all(root).ok();
    }
}
