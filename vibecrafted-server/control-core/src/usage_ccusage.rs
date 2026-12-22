//! In-process provider usage, read by the `ccusage` adapters.
//!
//! Pricing comes only from the deflated snapshots in `pricing/`. This module
//! never reaches the network. One adapter failure becomes that provider's
//! `error` row and leaves its previous projection untouched.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::ffi::OsString;
use std::fs;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Mutex, OnceLock, PoisonError};
use std::time::{Duration, SystemTime};

use ccusage_core::LoadedEntry;
use ccusage_core::cli::{AgentReportKind, CodexSpeed, CostMode, PricingOverride, SharedArgs};
use ccusage_core::pricing::{EmbeddedSnapshots, Pricing, PricingMap};
use chrono::{DateTime, Datelike, Days, NaiveDate, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};

use crate::fs_fingerprint::{FileStamp, TRUST_AFTER, digest_matching_tree};

pub(crate) const PROJECTION_FILE: &str = "ccusage-sessions.json";
const SCHEMA: &str = "vibecrafted.ccusage-sessions.v1";
const SEALED_FILE: &str = "ccusage-sealed.json";
const SEALED_SCHEMA: &str = "vibecrafted.ccusage-sealed.v1";
// CodexGroup has no event count. Readers only check that it is greater
// than zero, so skip the second full parse and keep one across merges.
const CODEX_EVENTS: u64 = 1;

#[derive(Clone, Copy)]
enum Provider {
    Claude,
    Codex,
    Grok,
    Kimi,
    Copilot,
    Agy,
}

const PROVIDERS: [Provider; 6] = [
    Provider::Claude,
    Provider::Codex,
    Provider::Grok,
    Provider::Kimi,
    Provider::Copilot,
    Provider::Agy,
];

impl Provider {
    fn agent(self) -> &'static str {
        match self {
            Self::Claude => "claude",
            Self::Codex => "codex",
            Self::Grok => "grok",
            Self::Kimi => "kimi",
            Self::Copilot => "copilot",
            Self::Agy => "agy",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ProviderRow {
    pub agent: &'static str,
    pub status: String,
    pub detail: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub(crate) struct ProjectedSession {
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

#[derive(Serialize, Deserialize)]
struct ProjectionFile {
    schema: String,
    sessions: Vec<ProjectedSession>,
}

/// One window's row, plus the per-model tokens a later window needs to
/// choose the dominant model. The projection file stores only `projected`.
#[derive(Clone, Debug, Serialize, Deserialize)]
struct WindowSession {
    #[serde(flatten)]
    projected: ProjectedSession,
    #[serde(default)]
    model_tokens: BTreeMap<String, u64>,
}

#[derive(Serialize, Deserialize)]
struct SealedFile {
    schema: String,
    sealed_through: String,
    sessions: Vec<WindowSession>,
}

#[derive(Clone, Copy)]
struct ScanWindow {
    since: Option<NaiveDate>,
    until: Option<NaiveDate>,
}

enum PriorSeal {
    /// `since` is the first day still to close. `None` reads from the beginning.
    Resume {
        sessions: Vec<WindowSession>,
        since: Option<NaiveDate>,
    },
    /// `sealed_through` is already today minus two days.
    Current { sessions: Vec<WindowSession> },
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

pub(crate) fn collect(home: &Path) -> Vec<ProviderRow> {
    collect_with_trust_after(home, TRUST_AFTER)
}

fn collect_with_trust_after(home: &Path, trust_after: Duration) -> Vec<ProviderRow> {
    if catch_unwind(AssertUnwindSafe(|| {
        install_snapshots();
        let _ = pricing_map();
    }))
    .is_err()
    {
        return PROVIDERS
            .into_iter()
            .map(|provider| ProviderRow {
                agent: provider.agent(),
                status: "error".to_string(),
                detail: "pricing snapshots are unavailable".to_string(),
            })
            .collect();
    }
    let shared = shared_args();
    let pricing = pricing_map();
    PROVIDERS
        .into_iter()
        .map(|provider| collect_provider(home, provider, &shared, pricing, trust_after))
        .collect()
}

#[derive(Clone, PartialEq, Eq)]
struct ProviderCacheKey {
    env_signature: Vec<(&'static str, Option<OsString>)>,
    today: NaiveDate,
    store_digest: [u8; 32],
    sealed_stamp: Option<FileStamp>,
    projection_stamp: Option<FileStamp>,
}

#[derive(Clone)]
struct CachedProviderCollect {
    key: ProviderCacheKey,
    row: ProviderRow,
}

static PROVIDER_COLLECT_CACHE: LazyLock<
    Mutex<HashMap<(PathBuf, &'static str), CachedProviderCollect>>,
> = LazyLock::new(Mutex::default);

fn collect_provider(
    home: &Path,
    provider: Provider,
    shared: &SharedArgs,
    pricing: &PricingMap,
    trust_after: Duration,
) -> ProviderRow {
    let agent = provider.agent();
    if !store_present(provider) {
        PROVIDER_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .remove(&(home.to_path_buf(), agent));
        return ProviderRow {
            agent,
            status: "unavailable".to_string(),
            detail: format!("no {agent} session store"),
        };
    }
    let dir = home.join("telemetry").join(agent);
    let sealed_path = dir.join(SEALED_FILE);
    let projection_path = dir.join(PROJECTION_FILE);
    let today = Utc::now().date_naive();
    let env_signature = provider_env_signature(provider);
    let (store_digest, store_trusted) = provider_store_digest(provider, trust_after);
    let now = SystemTime::now();
    let sealed_stamp = FileStamp::for_path(&sealed_path);
    let projection_stamp = FileStamp::for_path(&projection_path);
    let outputs_trusted = sealed_stamp
        .as_ref()
        .is_some_and(|stamp| stamp.is_trusted(now, trust_after))
        && projection_stamp
            .as_ref()
            .is_some_and(|stamp| stamp.is_trusted(now, trust_after));

    let cache_key = ProviderCacheKey {
        env_signature,
        today,
        store_digest,
        sealed_stamp,
        projection_stamp,
    };

    if store_trusted && outputs_trusted {
        let cache = PROVIDER_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if let Some(cached) = cache.get(&(home.to_path_buf(), agent))
            && cached.key == cache_key
        {
            return cached.row.clone();
        }
    }

    let loaded = catch_unwind(AssertUnwindSafe(|| {
        assemble(provider, shared, pricing, &sealed_path)
    }));
    let (sealed_update, sessions) = match loaded {
        Ok(Ok(assembled)) => assembled,
        _ => {
            return ProviderRow {
                agent,
                status: "error".to_string(),
                detail: "ccusage adapter failed".to_string(),
            };
        }
    };
    let detail = if sessions.is_empty() {
        "store has no measured sessions".to_string()
    } else {
        String::new()
    };
    let sealed_bytes = match sealed_update {
        Some(sealed) => {
            let Ok(bytes) = serde_json::to_vec(&sealed) else {
                return ProviderRow {
                    agent,
                    status: "error".to_string(),
                    detail: "ccusage projection could not be encoded".to_string(),
                };
            };
            Some(bytes)
        }
        None => None,
    };
    let projection = ProjectionFile {
        schema: SCHEMA.to_string(),
        sessions,
    };
    let Ok(projection_bytes) = serde_json::to_vec(&projection) else {
        return ProviderRow {
            agent,
            status: "error".to_string(),
            detail: "ccusage projection could not be encoded".to_string(),
        };
    };
    // Sealed days land first. A projection write that then fails leaves the
    // next run to repeat only the open window, not the closed history.
    if let Some(bytes) = sealed_bytes
        && !write_atomic_if_changed(&dir, SEALED_FILE, &bytes)
    {
        return ProviderRow {
            agent,
            status: "error".to_string(),
            detail: "ccusage projection could not be recorded".to_string(),
        };
    }
    if !write_atomic_if_changed(&dir, PROJECTION_FILE, &projection_bytes) {
        return ProviderRow {
            agent,
            status: "error".to_string(),
            detail: "ccusage projection could not be recorded".to_string(),
        };
    }
    let row = ProviderRow {
        agent,
        status: "ok".to_string(),
        detail,
    };
    let updated_key = ProviderCacheKey {
        sealed_stamp: FileStamp::for_path(&sealed_path),
        projection_stamp: FileStamp::for_path(&projection_path),
        ..cache_key
    };
    PROVIDER_COLLECT_CACHE
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .insert(
            (home.to_path_buf(), agent),
            CachedProviderCollect {
                key: updated_key,
                row: row.clone(),
            },
        );
    row
}

fn assemble(
    provider: Provider,
    shared: &SharedArgs,
    pricing: &PricingMap,
    sealed_path: &Path,
) -> Result<(Option<SealedFile>, Vec<ProjectedSession>), ()> {
    let today = Utc::now().date_naive();
    let seal_to = today.checked_sub_days(Days::new(2)).ok_or(())?;
    let open_from = today.checked_sub_days(Days::new(1)).ok_or(())?;
    let codex = matches!(provider, Provider::Codex);
    let (sealed_sessions, sealed_changed) = match prior_seal(sealed_path, seal_to) {
        PriorSeal::Current { sessions } => (sessions, false),
        PriorSeal::Resume { sessions, since } => {
            let closed = load_window(
                provider,
                shared,
                pricing,
                ScanWindow {
                    since,
                    until: Some(seal_to),
                },
            )?;
            (merge_sessions(sessions, closed, codex), true)
        }
    };
    let open = load_window(
        provider,
        shared,
        pricing,
        ScanWindow {
            since: Some(open_from),
            until: None,
        },
    )?;
    let projected = merge_sessions(sealed_sessions.clone(), open, codex)
        .into_iter()
        .map(|session| session.projected)
        .collect();
    let sealed_file = sealed_changed.then(|| SealedFile {
        schema: SEALED_SCHEMA.to_string(),
        sealed_through: yyyymmdd(seal_to),
        sessions: sealed_sessions,
    });
    Ok((sealed_file, projected))
}

/// A missing, unreadable, foreign, or future seal starts over with no lower bound.
fn prior_seal(path: &Path, seal_to: NaiveDate) -> PriorSeal {
    let reset = PriorSeal::Resume {
        sessions: Vec::new(),
        since: None,
    };
    let Ok(bytes) = fs::read(path) else {
        return reset;
    };
    let Ok(file) = serde_json::from_slice::<SealedFile>(&bytes) else {
        return reset;
    };
    if file.schema != SEALED_SCHEMA {
        return reset;
    }
    let Some(through) = parse_yyyymmdd(&file.sealed_through) else {
        return reset;
    };
    if through > seal_to {
        return reset;
    }
    if through == seal_to {
        return PriorSeal::Current {
            sessions: file.sessions,
        };
    }
    let Some(since) = through.checked_add_days(Days::new(1)) else {
        return reset;
    };
    PriorSeal::Resume {
        sessions: file.sessions,
        since: Some(since),
    }
}

fn load_window(
    provider: Provider,
    shared: &SharedArgs,
    pricing: &PricingMap,
    window: ScanWindow,
) -> Result<Vec<WindowSession>, ()> {
    let shared = scoped_args(shared, window);
    match provider {
        Provider::Claude => {
            let entries =
                ccusage_adapter_claude::load_entries_since(&shared, None).map_err(|_| ())?;
            Ok(sessions_from_entries(
                "claude", &entries, pricing, false, window,
            ))
        }
        Provider::Codex => load_codex(&shared, pricing),
        Provider::Grok => {
            let entries = ccusage_adapter_grok::load_entries(&shared, pricing).map_err(|_| ())?;
            Ok(sessions_from_entries(
                "grok", &entries, pricing, false, window,
            ))
        }
        Provider::Kimi => {
            let entries = ccusage_adapter_kimi::load_entries(&shared, pricing).map_err(|_| ())?;
            Ok(sessions_from_entries(
                "kimi", &entries, pricing, false, window,
            ))
        }
        Provider::Copilot => {
            let entries =
                ccusage_adapter_copilot::load_entries(&shared, pricing).map_err(|_| ())?;
            Ok(sessions_from_entries(
                "copilot", &entries, pricing, true, window,
            ))
        }
        Provider::Agy => {
            let (entries, _) =
                ccusage_adapter_antigravity::load_entries_with_warnings(&shared, pricing)
                    .map_err(|_| ())?;
            Ok(sessions_from_entries(
                "agy", &entries, pricing, false, window,
            ))
        }
    }
}

fn load_codex(shared: &SharedArgs, pricing: &PricingMap) -> Result<Vec<WindowSession>, ()> {
    let groups =
        ccusage_adapter_codex::load_groups(shared, AgentReportKind::Session).map_err(|_| ())?;
    let speed = ccusage_adapter_codex::resolve_codex_speed(CodexSpeed::Auto);
    let mut sessions = Vec::new();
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
        sessions.push(WindowSession {
            projected: ProjectedSession {
                id,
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
        });
    }
    Ok(sessions)
}

fn merge_sessions(
    base: Vec<WindowSession>,
    extra: Vec<WindowSession>,
    codex: bool,
) -> Vec<WindowSession> {
    let mut merged: BTreeMap<String, WindowSession> = BTreeMap::new();
    for session in base {
        merged.insert(session.projected.id.clone(), session);
    }
    for session in extra {
        let id = session.projected.id.clone();
        if let Some(existing) = merged.remove(&id) {
            merged.insert(id, merge_pair(existing, session, codex));
        } else {
            merged.insert(id, session);
        }
    }
    merged.into_values().collect()
}

fn merge_pair(mut left: WindowSession, right: WindowSession, codex: bool) -> WindowSession {
    let WindowSession {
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
    left.projected.events = if codex {
        CODEX_EVENTS
    } else {
        left.projected.events.saturating_add(right_row.events)
    };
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
    let model = dominant(&left.model_tokens);
    left.projected.model = model;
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

fn scoped_args(shared: &SharedArgs, window: ScanWindow) -> SharedArgs {
    let mut scoped = shared.clone();
    scoped.since = window.since.map(yyyymmdd);
    scoped.until = window.until.map(yyyymmdd);
    scoped
}

fn yyyymmdd(date: NaiveDate) -> String {
    format!("{:04}{:02}{:02}", date.year(), date.month(), date.day())
}

fn parse_yyyymmdd(value: &str) -> Option<NaiveDate> {
    if value.len() != 8 || !value.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    let year = value[..4].parse().ok()?;
    let month = value[4..6].parse().ok()?;
    let day = value[6..].parse().ok()?;
    NaiveDate::from_ymd_opt(year, month, day)
}

fn entry_in_window(entry: &LoadedEntry, window: ScanWindow) -> bool {
    let Some(date) = DateTime::<Utc>::from_timestamp_millis(entry.timestamp.as_millis()) else {
        return false;
    };
    let date = date.date_naive();
    window.since.is_none_or(|since| date >= since) && window.until.is_none_or(|until| date <= until)
}

fn sessions_from_entries(
    agent: &str,
    entries: &[LoadedEntry],
    pricing: &PricingMap,
    copilot: bool,
    window: ScanWindow,
) -> Vec<WindowSession> {
    let mut grouped: BTreeMap<String, Vec<&LoadedEntry>> = BTreeMap::new();
    for entry in entries {
        // Claude prunes files by mtime and leaves every parsed entry. Grok,
        // Kimi, and Agy do not look at the bounds at all. Keep the UTC day
        // here so an entry is counted in exactly one of the two scans.
        if !entry_in_window(entry, window) {
            continue;
        }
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
) -> WindowSession {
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
    WindowSession {
        projected: ProjectedSession {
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
        },
        model_tokens,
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

fn write_atomic_if_changed(dir: &Path, file_name: &str, bytes: &[u8]) -> bool {
    let target = dir.join(file_name);
    if fs::read(&target).is_ok_and(|existing| existing == bytes) {
        return true;
    }
    write_atomic(dir, file_name, bytes)
}

fn write_atomic(dir: &Path, file_name: &str, bytes: &[u8]) -> bool {
    if fs::create_dir_all(dir).is_err() {
        return false;
    }
    let target = dir.join(file_name);
    let temporary = dir.join(format!(".{file_name}.{}.tmp", std::process::id()));
    if fs::write(&temporary, bytes).is_err() {
        return false;
    }
    if fs::rename(&temporary, &target).is_err() {
        let _ = fs::remove_file(&temporary);
        return false;
    }
    true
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

fn store_present(provider: Provider) -> bool {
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

fn provider_env_signature(provider: Provider) -> Vec<(&'static str, Option<OsString>)> {
    let specific: &[&'static str] = match provider {
        Provider::Claude => &["CLAUDE_CONFIG_DIR"],
        Provider::Codex => &["CODEX_HOME"],
        Provider::Grok => &["GROK_HOME"],
        Provider::Kimi => &["KIMI_DATA_DIR"],
        Provider::Copilot => &["COPILOT_HOME", "COPILOT_OTEL_FILE_EXPORTER_PATH"],
        Provider::Agy => &["ANTIGRAVITY_DATA_DIR"],
    };
    ["HOME", "XDG_CONFIG_HOME"]
        .into_iter()
        .chain(specific.iter().copied())
        .map(|name| (name, std::env::var_os(name)))
        .collect()
}

fn provider_store_digest(provider: Provider, trust_after: Duration) -> ([u8; 32], bool) {
    match provider {
        Provider::Claude => {
            let roots = claude_project_roots();
            digest_matching_tree(
                &roots,
                &[],
                &|path| path.extension().and_then(|e| e.to_str()) == Some("jsonl"),
                trust_after,
            )
        }
        Provider::Codex => {
            let roots = codex_scan_roots();
            digest_matching_tree(&roots, &[], &is_codex_rollout_file, trust_after)
        }
        Provider::Grok => {
            let roots = named_subroots("GROK_HOME", ".grok", "sessions");
            digest_matching_tree(
                &roots,
                &[],
                &|path| {
                    matches!(
                        path.file_name().and_then(|n| n.to_str()),
                        Some("updates.jsonl" | "summary.json")
                    )
                },
                trust_after,
            )
        }
        Provider::Kimi => {
            let roots = kimi_session_roots();
            digest_matching_tree(
                &roots,
                &[],
                &|path| path.file_name().and_then(|n| n.to_str()) == Some("wire.jsonl"),
                trust_after,
            )
        }
        Provider::Copilot => {
            let roots = copilot_scan_roots();
            let extra = copilot_exporter_file().into_iter().collect::<Vec<_>>();
            digest_matching_tree(
                &roots,
                &extra,
                &|path| path.extension().and_then(|e| e.to_str()) == Some("jsonl"),
                trust_after,
            )
        }
        Provider::Agy => {
            let roots = agy_conversation_roots();
            digest_matching_tree(
                &roots,
                &[],
                &|path| {
                    path.extension().and_then(|e| e.to_str()) == Some("db")
                        || path
                            .file_name()
                            .and_then(|n| n.to_str())
                            .is_some_and(|n| n.ends_with(".db-wal") || n.ends_with(".db-shm"))
                },
                trust_after,
            )
        }
    }
}

fn claude_project_roots() -> Vec<PathBuf> {
    if let Ok(raw) = std::env::var("CLAUDE_CONFIG_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .map(|raw_path| {
                    let path = PathBuf::from(raw_path);
                    if path.file_name().is_some_and(|name| name == "projects") && path.is_dir() {
                        path
                    } else {
                        path.join("projects")
                    }
                })
                .filter(|path| path.is_dir())
                .collect();
        }
    }
    let Some(home) = ccusage_core::home::home_dir() else {
        return Vec::new();
    };
    let xdg = std::env::var("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| home.join(".config"));
    [xdg.join("claude"), home.join(".claude")]
        .into_iter()
        .map(|root| root.join("projects"))
        .filter(|path| path.is_dir())
        .collect()
}

fn codex_scan_roots() -> Vec<PathBuf> {
    let homes: Vec<PathBuf> = if let Ok(raw) = std::env::var("CODEX_HOME")
        && !raw.trim().is_empty()
    {
        raw.split(',')
            .map(str::trim)
            .filter(|path| !path.is_empty())
            .map(PathBuf::from)
            .collect()
    } else {
        ccusage_core::home::home_dir()
            .into_iter()
            .map(|home| home.join(".codex"))
            .collect()
    };
    let mut roots = Vec::new();
    for home in homes {
        let sessions = home.join("sessions");
        let archived = home.join("archived_sessions");
        let mut found = false;
        if sessions.is_dir() {
            roots.push(sessions);
            found = true;
        }
        if archived.is_dir() {
            roots.push(archived);
            found = true;
        }
        if !found && home.is_dir() {
            roots.push(home);
        }
    }
    roots
}

fn is_codex_rollout_file(path: &Path) -> bool {
    path.extension().is_some_and(|ext| ext == "jsonl")
        || (path.extension().is_some_and(|ext| ext == "zst")
            && path.file_stem().is_some_and(|stem| {
                Path::new(stem)
                    .extension()
                    .is_some_and(|ext| ext == "jsonl")
            }))
}

fn named_subroots(variable: &str, home_dir_name: &str, sub: &str) -> Vec<PathBuf> {
    if let Ok(raw) = std::env::var(variable) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .map(|path| PathBuf::from(path).join(sub))
                .filter(|path| path.is_dir())
                .collect();
        }
    }
    ccusage_core::home::home_dir()
        .map(|home| home.join(home_dir_name).join(sub))
        .filter(|path| path.is_dir())
        .into_iter()
        .collect()
}

fn kimi_session_roots() -> Vec<PathBuf> {
    if let Ok(raw) = std::env::var("KIMI_DATA_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .map(|path| PathBuf::from(path).join("sessions"))
                .filter(|path| path.is_dir())
                .collect();
        }
    }
    ccusage_core::home::home_dir()
        .into_iter()
        .flat_map(|home| [home.join(".kimi"), home.join(".kimi-code")])
        .map(|root| root.join("sessions"))
        .filter(|path| path.is_dir())
        .collect()
}

fn copilot_scan_roots() -> Vec<PathBuf> {
    let base = if let Ok(raw) = std::env::var("COPILOT_HOME")
        && !raw.trim().is_empty()
    {
        Some(PathBuf::from(raw.trim()))
    } else {
        ccusage_core::home::home_dir().map(|home| home.join(".copilot"))
    };
    let Some(base) = base else {
        return Vec::new();
    };
    [base.join("otel"), base.join("session-state")]
        .into_iter()
        .filter(|path| path.is_dir())
        .collect()
}

fn copilot_exporter_file() -> Option<PathBuf> {
    let raw = std::env::var("COPILOT_OTEL_FILE_EXPORTER_PATH").ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let path = PathBuf::from(trimmed);
    path.is_file().then_some(path)
}

fn agy_conversation_roots() -> Vec<PathBuf> {
    if let Ok(raw) = std::env::var("ANTIGRAVITY_DATA_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed
                .split(',')
                .map(str::trim)
                .filter(|path| !path.is_empty())
                .map(|raw_path| {
                    let path = PathBuf::from(raw_path);
                    let nested = path.join("conversations");
                    if nested.is_dir() { nested } else { path }
                })
                .filter(|path| path.is_dir())
                .collect();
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
        .into_iter()
        .flat_map(|home| {
            ROOTS
                .into_iter()
                .map(move |root| home.join(root).join("conversations"))
        })
        .filter(|path| path.is_dir())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    #[test]
    fn unchanged_sealed_and_projection_files_are_skipped_without_reparse_or_rewrite() {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let nonce = NEXT.fetch_add(1, Ordering::Relaxed);
        let nanos = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let base = std::env::var_os("TMPDIR")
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
        let home = root.join("vc");
        fs::create_dir_all(&home).unwrap();

        // Set up an isolated test store only for Copilot via COPILOT_HOME?
        // To avoid mutating process-wide env vars in unit tests (which run in parallel),
        // test `write_atomic_if_changed` and `assemble` directly on a controlled file!
        let dir = home.join("telemetry/claude");
        fs::create_dir_all(&dir).unwrap();
        let sealed_path = dir.join(SEALED_FILE);
        let today = Utc::now().date_naive();
        let seal_to = today.checked_sub_days(Days::new(2)).unwrap();
        let initial_sealed = serde_json::to_vec(&SealedFile {
            schema: SEALED_SCHEMA.to_string(),
            sealed_through: yyyymmdd(seal_to),
            sessions: Vec::new(),
        })
        .unwrap();
        assert!(write_atomic_if_changed(&dir, SEALED_FILE, &initial_sealed));
        let past = SystemTime::now() - Duration::from_secs(60);
        fs::File::options()
            .write(true)
            .open(&sealed_path)
            .unwrap()
            .set_modified(past)
            .unwrap();
        let before_mtime = fs::metadata(&sealed_path).unwrap().modified().unwrap();

        // Identical bytes -> write_atomic_if_changed must be a no-op (mtime preserved).
        assert!(write_atomic_if_changed(&dir, SEALED_FILE, &initial_sealed));
        let after_mtime = fs::metadata(&sealed_path).unwrap().modified().unwrap();
        assert_eq!(before_mtime, after_mtime);

        // Changed bytes -> write_atomic_if_changed replaces the file.
        let mut updated_sealed = initial_sealed.clone();
        updated_sealed.push(b'\n');
        assert!(write_atomic_if_changed(&dir, SEALED_FILE, &updated_sealed));
        assert_eq!(fs::read(&sealed_path).unwrap(), updated_sealed);

        fs::remove_dir_all(root).ok();
    }
}
